"""Deliberate recovery from a retired Core, while HA remains a frozen writer."""
import hashlib
import json
import os
import sqlite3
import stat
import uuid
from contextlib import closing
from pathlib import Path

from .conversation import LIMIT, load_state

TABLES = {
    'entries': {'id', 'kind', 'amount_cents', 'entry_date', 'note', 'category', 'source',
                'created_at', 'updated_at', 'revision', 'voided', 'payment_method', 'memo'},
    'drafts': {'id', 'request_id', 'body', 'source', 'status', 'created_at', 'expires_at', 'entry_id'},
    'audit': {'id', 'entry_id', 'operation', 'at', 'before_json', 'after_json'},
    'budgets': {'month', 'amount_cents', 'updated_at'},
}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _private(path, *, directory=False, maximum=16 * 1024 * 1024):
    metadata = Path(path).lstat()
    valid = stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)
    if not valid or metadata.st_mode & 0o077 or (not directory and metadata.st_size > maximum):
        raise ValueError('recovery path must be private and bounded')


def _connect(path, *, immutable=False):
    query = '?mode=ro' + ('&immutable=1' if immutable else '')
    return sqlite3.connect(Path(path).resolve().as_uri() + query, uri=True)


def ledger_fingerprint(path, *, immutable=False):
    """Compare logical rows, not SQLite page counters changed by backup()."""
    with closing(_connect(path, immutable=immutable)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('invalid recovery ledger integrity')
        tables = {}
        for table, required in TABLES.items():
            columns = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
            if not required <= set(columns):
                raise ValueError('invalid recovery ledger schema')
            # Canonical rows include all columns, preserving drafts and audit.
            rows = [dict(zip(columns, row)) for row in db.execute(f'SELECT * FROM {table}')]
            tables[table] = sorted(rows, key=lambda row: json.dumps(row, sort_keys=True, ensure_ascii=False))
        return _digest(tables)


def conversation_snapshot(path):
    with closing(_connect(path, immutable=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('invalid recovery conversation integrity')
        for table, expected in (
            ('conversations', ['seq', 'id', 'body']),
            ('metadata', ['key', 'value']), ('deleted_conversations', ['id']),
        ):
            if [row[1] for row in db.execute(f'PRAGMA table_info({table})')] != expected:
                raise ValueError('invalid recovery conversation schema')
        rows = db.execute('SELECT id, body FROM conversations ORDER BY seq').fetchall()
        entries = [json.loads(body) for _, body in rows]
        if len(entries) > LIMIT or any(not isinstance(row, dict) or identity != row.get('id')
                                       for (identity, _), row in zip(rows, entries)):
            raise ValueError('invalid recovery conversation identities')
        saved = {'entries': entries,
                 'deleted_ids': [row[0] for row in db.execute('SELECT id FROM deleted_conversations ORDER BY id')]}
        load_state(saved)
        return saved


def load_bundle(directory, freeze_id):
    directory = Path(directory)
    _private(directory, directory=True)
    ready = directory / 'ready.json'
    _private(ready, maximum=65536)
    receipt = json.loads(ready.read_bytes())
    if (not isinstance(receipt, dict) or receipt.get('version') != 1 or
            receipt.get('state') != 'core_retired' or receipt.get('freeze_id') != freeze_id or
            not isinstance(receipt.get('files'), dict) or
            set(receipt['files']) != {'ledger.sqlite3', 'conversations.sqlite3'}):
        raise ValueError('invalid retired Core recovery receipt')
    for name, digest in receipt['files'].items():
        path = directory / name
        _private(path)
        # These are immutable, standalone backup files, not live WAL databases.
        if any(os.path.lexists(str(path) + suffix) for suffix in ('-wal', '-journal')):
            raise ValueError('recovery database has journal sidecars')
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('recovery database digest mismatch')
    ledger = directory / 'ledger.sqlite3'
    saved = conversation_snapshot(directory / 'conversations.sqlite3')
    return ledger, saved, {'ledger': ledger_fingerprint(ledger, immutable=True), 'conversations': _digest(saved)}


def restore_ledger(source, destination):
    # The shared ownership barrier excludes all HA ledger writes. SQLite's
    # backup transaction also preserves the live path and existing store object.
    with closing(_connect(source, immutable=True)) as original, closing(sqlite3.connect(destination)) as target:
        original.backup(target)
    if ledger_fingerprint(source, immutable=True) != ledger_fingerprint(destination):
        raise ValueError('ledger recovery verification failed')


def _identity(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError('invalid recovery identity')
    return value


class RecordsRecovery:
    def __init__(self, hass, ownership, ledger, conversations, receipt_store, root):
        self.hass, self.ownership = hass, ownership
        self.ledger, self.conversations = ledger, conversations
        self.receipt_store, self.root = receipt_store, Path(root)

    async def restore(self, recovery_id, freeze_id):
        recovery_id, freeze_id = _identity(recovery_id), _identity(freeze_id)
        async def apply():
            directory = self.root / recovery_id
            source, saved, digests = await self.hass.async_add_executor_job(load_bundle, directory, freeze_id)
            # Import validation completes before either active store is changed.
            await self.hass.async_add_executor_job(restore_ledger, source, self.ledger.path)
            await self.conversations['restore'](saved)
            receipt = {'version': 1, 'state': 'restored_frozen', 'recovery_id': recovery_id,
                       'freeze_id': freeze_id, 'digests': digests}
            await self.receipt_store.async_save(receipt)
            self.hass.bus.async_fire('mipod_ledger_updated')
            return receipt
        return await self.ownership.recover(freeze_id, apply)

    async def resume(self, recovery_id, freeze_id):
        recovery_id, freeze_id = _identity(recovery_id), _identity(freeze_id)
        async def verify():
            receipt = await self.receipt_store.async_load()
            if (not isinstance(receipt, dict) or receipt.get('version') != 1 or
                    receipt.get('state') != 'restored_frozen' or
                    receipt.get('recovery_id') != recovery_id or receipt.get('freeze_id') != freeze_id):
                raise ValueError('no matching verified records recovery')
            actual = {
                'ledger': await self.hass.async_add_executor_job(ledger_fingerprint, self.ledger.path),
                'conversations': _digest(await self.conversations['snapshot']()),
            }
            if actual != receipt.get('digests'):
                raise ValueError('HA records changed after recovery')
        await self.ownership.recover(freeze_id, verify, resume=True)


async def register_records_recovery(hass, ownership, ledger, conversations):
    from homeassistant.helpers.storage import Store
    recovery = RecordsRecovery(hass, ownership, ledger, conversations,
                               Store(hass, 1, 'mipod_records_recovery'),
                               hass.config.path('mipod-records-recovery'))

    async def restore(call):
        if set(call.data) != {'recovery_id', 'freeze_id'}:
            raise ValueError('recovery requires exact identities')
        await recovery.restore(call.data['recovery_id'], call.data['freeze_id'])

    async def resume(call):
        if set(call.data) != {'recovery_id', 'freeze_id'}:
            raise ValueError('resume requires exact recovery identities')
        await recovery.resume(call.data['recovery_id'], call.data['freeze_id'])

    hass.services.async_register('mipod_voice', 'restore_records', restore)
    hass.services.async_register('mipod_voice', 'resume_recovered_records', resume)
    return recovery

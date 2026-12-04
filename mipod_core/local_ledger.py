"""Local ledger adapter, independent of Home Assistant.

The caller chooses the owner explicitly. This module never switches ownership,
imports a snapshot, or routes production requests on its own.
"""
from pathlib import Path
from urllib.parse import parse_qs
import os
import sqlite3
from contextlib import closing

from .ledger_migration import _inspect
from .ledger_store import LedgerStore
from .records import ledger_query, normalize_ledger


class LocalLedger:
    def __init__(self, path, *, create=False):
        path = Path(path)
        if create:
            # Creation is explicit and cannot silently reuse another database.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            try:
                self.store = LedgerStore(path)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        else:
            if not path.is_file():
                raise ValueError('local ledger has not been prepared')
            with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                _inspect(db)
            self.store = LedgerStore(path)

    def web(self, payload=None, query=''):
        query = ledger_query(query)
        if payload is None:
            data = {'action': 'list', **{k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items()}}
        else:
            if query:
                raise ValueError('query not supported for writes')
            data = normalize_ledger(payload)
        return self.store.execute(data, 'ha')

    def voice(self, payload):
        if not isinstance(payload, dict) or payload.get('action') not in ('draft', 'confirm', 'cancel', 'list', 'summary'):
            raise ValueError('invalid voice request')
        return self.store.execute(payload, 'voice')

    def download(self, kind):
        if kind == 'backup':
            return self.store.backup_bytes()
        if kind == 'export':
            return self.store.csv_export()
        raise ValueError('invalid download')

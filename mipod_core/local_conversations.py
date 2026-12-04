"""Prepared local conversation history; does not change the active owner."""
import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

LIMIT = 100
STATUSES = {'processing', 'speaking', 'complete', 'error', 'interrupted'}
TERMINAL = {'complete', 'error', 'interrupted'}


def normalize_event(data):
    if not isinstance(data, dict):
        raise ValueError('invalid event')
    identity, status = data.get('id'), data.get('status')
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', identity) or not isinstance(status, str) or status not in STATUSES:
        raise ValueError('invalid event')
    result = {'id': identity, 'status': status}
    for field, limit in (('heard', 1000), ('reply', 3000), ('error', 200), ('client_time', 64)):
        value = data.get(field, '')
        if not isinstance(value, str):
            raise ValueError('invalid event')
        result[field] = value.replace('\0', '')[:limit]
    result['source'] = 'test' if data.get('source') == 'test' else 'voice'
    return result


class LocalConversations:
    """Single SQLite-backed store with ordered updates and bounded retention."""
    def __init__(self, path, *, create=False):
        self.path = Path(path)
        if create:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            try:
                with closing(self._connect()) as db, db:
                    db.execute('CREATE TABLE conversations (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, body TEXT NOT NULL)')
                    db.execute('CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
                    db.execute('CREATE TABLE deleted_conversations (id TEXT PRIMARY KEY NOT NULL)')
            except BaseException:
                self.path.unlink(missing_ok=True)
                raise
        else:
            if not self.path.is_file():
                raise ValueError('conversation database not prepared')
            with closing(self._connect()) as db:
                if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                    raise ValueError('conversation database corrupt')
                if [row[1] for row in db.execute('PRAGMA table_info(conversations)')] != ['seq', 'id', 'body']:
                    raise ValueError('invalid conversation schema')
                if [row[1] for row in db.execute('PRAGMA table_info(metadata)')] != ['key', 'value']:
                    raise ValueError('invalid conversation schema')
                deleted_schema = [row[1] for row in db.execute('PRAGMA table_info(deleted_conversations)')]
                if deleted_schema and deleted_schema != ['id']:
                    raise ValueError('invalid conversation schema')
                if not deleted_schema:
                    db.execute('CREATE TABLE deleted_conversations (id TEXT PRIMARY KEY NOT NULL)')
                    db.commit()

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def list(self):
        with closing(self._connect()) as db:
            return {'entries': [json.loads(row[0]) for row in db.execute('SELECT body FROM conversations ORDER BY seq')], 'limit': LIMIT}

    def write(self, data):
        event = normalize_event(data)
        now = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM deleted_conversations WHERE id=?', (event['id'],)).fetchone():
                db.commit()
                return {'ok': True}
            previous = db.execute('SELECT body FROM conversations WHERE id=?', (event['id'],)).fetchone()
            if previous:
                row = json.loads(previous[0])
                if all(row.get(key) == value for key, value in event.items()):
                    db.commit()
                    return {'ok': True}
                if row['status'] in TERMINAL and event['status'] not in TERMINAL:
                    db.commit()
                    return {'ok': True}
                row.update(event, updated_at=now)
                db.execute('UPDATE conversations SET body=? WHERE id=?', (json.dumps(row, ensure_ascii=False), event['id']))
            else:
                row = {**event, 'created_at': now, 'updated_at': now}
                db.execute('INSERT INTO conversations(id, body) VALUES (?, ?)', (event['id'], json.dumps(row, ensure_ascii=False)))
                db.execute('DELETE FROM conversations WHERE seq NOT IN (SELECT seq FROM conversations ORDER BY seq DESC LIMIT ?)', (LIMIT,))
            db.commit()
        return {'ok': True}

    def delete(self, identity):
        if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', identity):
            raise ValueError('invalid id')
        with closing(self._connect()) as db, db:
            db.execute('INSERT OR IGNORE INTO deleted_conversations(id) VALUES (?)', (identity,))
            db.execute('DELETE FROM conversations WHERE id=?', (identity,))
        return {'ok': True}

    def clear(self):
        """Remove current history without allowing late events to restore it."""
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT OR IGNORE INTO deleted_conversations(id) SELECT id FROM conversations')
            db.execute('DELETE FROM conversations')
            db.commit()
        return {'ok': True}

    def import_entries(self, entries):
        """Import an offline HA snapshot once into an empty store."""
        if not isinstance(entries, list) or len(entries) > LIMIT:
            raise ValueError('invalid snapshot')
        rows = []
        for source in entries:
            event = normalize_event(source)
            if not isinstance(source.get('created_at'), str) or not isinstance(source.get('updated_at'), str):
                raise ValueError('invalid snapshot timestamp')
            rows.append({**event, 'created_at': source['created_at'], 'updated_at': source['updated_at']})
        if len({row['id'] for row in rows}) != len(rows):
            raise ValueError('duplicate conversation')
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            if (db.execute('SELECT 1 FROM conversations LIMIT 1').fetchone() or
                    db.execute('SELECT 1 FROM deleted_conversations LIMIT 1').fetchone() or
                    db.execute("SELECT 1 FROM metadata WHERE key='imported'").fetchone()):
                raise ValueError('conversation database is not empty')
            db.executemany('INSERT INTO conversations(id, body) VALUES (?, ?)', [(r['id'], json.dumps(r, ensure_ascii=False)) for r in rows])
            db.execute("INSERT INTO metadata(key, value) VALUES ('imported', '1')")
            db.commit()

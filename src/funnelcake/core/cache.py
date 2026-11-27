# SPDX-License-Identifier: GPL-3.0-or-later
"""SQLite cache of expensive per-file facts.

Rows are keyed by path. A row is valid only while the file's (size, mtime_ns)
still match, so a changed file is detected without rereading it. The content
hash is stored too, so facts can be reused for identical copies anywhere
(dedupe), and duplicates can be listed.

Every expensive column (mime, hash, metadata) is filled lazily and can be
NULL.
"""

from __future__ import annotations

import json
import stat
import os
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    path      TEXT PRIMARY KEY,
    size      INTEGER NOT NULL,
    mtime_ns  INTEGER NOT NULL,
    is_dir    INTEGER NOT NULL DEFAULT 0,
    mime      TEXT,
    magic     TEXT,
    hash      TEXT
);
CREATE INDEX IF NOT EXISTS files_hash ON files(hash);

-- Handler-extracted metadata is keyed by content hash when known, so it is
-- computed once per unique file content.
CREATE TABLE IF NOT EXISTS metadata (
    hash      TEXT NOT NULL,
    handler   TEXT NOT NULL,
    version   INTEGER NOT NULL,
    data      TEXT NOT NULL,
    PRIMARY KEY (hash, handler)
);
"""


class FactCache:
    def __init__(self, db: str | os.PathLike):
        self._local = threading.local()
        self._db = str(db)
        self._conn().executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, 'conn', None)
        if c is None:
            c = sqlite3.connect(self._db)
            c.execute('PRAGMA journal_mode=WAL')
            c.row_factory = sqlite3.Row
            self._local.conn = c
        return c

    def stat_row(self, path: str) -> sqlite3.Row | None:
        """Return the cached row if it is still valid for the file on disk."""
        try:
            st = os.lstat(path)
        except OSError:
            return None
        c = self._conn()
        row = c.execute('SELECT * FROM files WHERE path=?', (path,)).fetchone()
        if row is not None and row['size'] == st.st_size and row['mtime_ns'] == st.st_mtime_ns:
            return row
        # Missing or stale: (re)insert the stat facts and clear derived columns.
        c.execute(
            'INSERT OR REPLACE INTO files(path, size, mtime_ns, is_dir) VALUES (?,?,?,?)',
            (path, st.st_size, st.st_mtime_ns, int(stat.S_ISDIR(st.st_mode))),
        )
        c.commit()
        return c.execute('SELECT * FROM files WHERE path=?', (path,)).fetchone()

    def set_columns(self, path: str, **cols):
        allowed = {'mime', 'magic', 'hash'}
        if not cols.keys() <= allowed:
            raise ValueError(cols.keys() - allowed)
        assign = ', '.join(f'{k}=?' for k in cols)
        c = self._conn()
        c.execute(f'UPDATE files SET {assign} WHERE path=?', (*cols.values(), path))
        c.commit()

    def paths_with_hash(self, digest: str) -> list[str]:
        return [r[0] for r in self._conn().execute('SELECT path FROM files WHERE hash=?', (digest,))]

    def get_metadata(self, digest: str, handler: str, version: int) -> dict | None:
        row = self._conn().execute(
            'SELECT data FROM metadata WHERE hash=? AND handler=? AND version=?',
            (digest, handler, version),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def put_metadata(self, digest: str, handler: str, version: int, data: dict):
        c = self._conn()
        c.execute('INSERT OR REPLACE INTO metadata VALUES (?,?,?,?)',
                  (digest, handler, version, json.dumps(data)))
        c.commit()


def default_cache_path(locate_db: Path) -> Path:
    return locate_db.with_suffix('.facts.sqlite')

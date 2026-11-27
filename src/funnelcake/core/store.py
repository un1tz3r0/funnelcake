# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-root fact store: an in-memory table backed by SQLite.

The in-memory table is what rule matchers read, so lookups are dict reads.
SQLite is the durable working store, updated incrementally by a writer
thread. Portable ``.fileset.xz.json`` snapshots are made from it by
:mod:`funnelcake.core.fileset`.

Concurrency: workers never touch the table. They ``submit`` results to an
inbox, and the evaluation thread calls ``drain`` while holding the
evaluator's lock, so matchers always see a consistent table. Cached rows
are trusted when loaded, then verified by a low-priority stat sweep. A
file whose size or mtime changed has its derived facts cleared.
"""

from __future__ import annotations

import collections
import sqlite3
import threading
import time
from pathlib import Path

#: Facts kept per path, in column order.
FACTS = ('size', 'mtime_ns', 'kind', 'mime', 'magic', 'hash')
DERIVED = ('mime', 'magic', 'hash')  # invalid once size/mtime change
_IDX = {f: i for i, f in enumerate(FACTS)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files (
    relpath   TEXT PRIMARY KEY,
    size      INTEGER,
    mtime_ns  INTEGER,
    kind      TEXT,      -- file | dir | link | other
    mime      TEXT,
    magic     TEXT,
    hash      TEXT
);
CREATE INDEX IF NOT EXISTS files_hash ON files(hash, size);
CREATE INDEX IF NOT EXISTS files_mime ON files(mime);
-- Extractor output, keyed by content so identical copies share it.
CREATE TABLE IF NOT EXISTS metadata (
    hash TEXT NOT NULL, size INTEGER NOT NULL,
    extractor TEXT NOT NULL, version INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (hash, size, extractor)
);
"""


class FactStore:
    def __init__(self, db_path: str | Path, root: str):
        self.db_path = str(db_path)
        self.root = root.rstrip('/')
        self.rows: dict[str, list] = {}
        self._inbox: collections.deque = collections.deque()
        self._outbox: collections.deque = collections.deque()
        self._wake = threading.Event()
        self._closed = False
        self.generation = 0  # bumped by drain() when anything changed
        conn = sqlite3.connect(self.db_path)
        conn.executescript(SCHEMA)
        conn.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', ('root', self.root))
        conn.commit()
        for relpath, *vals in conn.execute(f'SELECT relpath, {", ".join(FACTS)} FROM files'):
            self.rows[relpath] = vals
        conn.close()
        self.writes = 0
        self._writer = threading.Thread(target=self._write_loop, name='fc-writer', daemon=True)
        self._writer.start()

    # -- reading (Facts protocol) ------------------------------------------

    def get(self, relpath: str, fact: str):
        row = self.rows.get(relpath)
        return None if row is None else row[_IDX[fact]]

    def abspath(self, relpath: str) -> str:
        return self.root + relpath

    # -- writing -----------------------------------------------------------

    def submit(self, relpath: str, updates: dict):
        """Thread-safe. Queue fact updates for the next ``drain``."""
        self._inbox.append((relpath, updates))

    def drain(self, limit: int = 20000) -> tuple[set[str], set[str]]:
        """Apply queued updates; return (names of facts that changed, paths
        whose facts changed).

        Takes at most *limit* updates, counted when the call starts, so it
        always finishes even while workers keep producing; the rest waits for
        the next call. Call this only from the thread that holds the
        evaluator lock."""
        changed: set[str] = set()
        paths: set[str] = set()
        for _ in range(min(limit, len(self._inbox))):
            relpath, updates = self._inbox.popleft()
            row = self.rows.get(relpath)
            if row is None:
                row = self.rows[relpath] = [None] * len(FACTS)
            if updates.get('_stale'):
                for f in DERIVED:
                    if row[_IDX[f]] is not None:
                        row[_IDX[f]] = None
                        changed.add(f)
            for f, v in updates.items():
                if f.startswith('_'):
                    continue
                i = _IDX[f]
                if row[i] != v:
                    row[i] = v
                    changed.add(f)
            self._outbox.append((relpath, tuple(row)))
            paths.add(relpath)
        if changed:
            self.generation += 1
            self._wake.set()
        return changed, paths

    @property
    def inbox_size(self) -> int:
        return len(self._inbox)

    def _write_loop(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        sql = (f'INSERT OR REPLACE INTO files (relpath, {", ".join(FACTS)}) '
               f'VALUES ({", ".join("?" * (len(FACTS) + 1))})')
        while not self._closed or self._outbox:
            self._wake.wait(0.5)
            self._wake.clear()
            batch = []
            while self._outbox and len(batch) < 5000:
                relpath, row = self._outbox.popleft()
                batch.append((relpath, *row))
            if batch:
                conn.executemany(sql, batch)
                conn.commit()
                self.writes += len(batch)
            time.sleep(0.05)
        conn.close()

    def close(self):
        self._closed = True
        self._wake.set()
        self._writer.join(timeout=10)

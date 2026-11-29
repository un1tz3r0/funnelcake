# SPDX-License-Identifier: GPL-3.0-or-later
"""Per-root fact store: an in-memory table backed by SQLite.

The in-memory table is what rule matchers read, so lookups are dict reads.
SQLite is the durable working store, updated incrementally by a writer
thread. Portable ``.fileset.xz.json`` snapshots are made from it by
:mod:`funnelcake.core.fileset`.

Extracted metadata (see :mod:`funnelcake.core.extractors`) is kept per
path and namespace as facts named ``meta:NAMESPACE``, with the extractor
and version that produced it, so changing a plugin invalidates exactly its
own results.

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
-- Extractor output per path and namespace. extractor is NULL when none
-- applies; version is then the namespace's signature (extractors.ns_signature).
CREATE TABLE IF NOT EXISTS extracted (
    relpath   TEXT NOT NULL,
    namespace TEXT NOT NULL,
    extractor TEXT,
    version   INTEGER NOT NULL,
    data      TEXT NOT NULL,
    PRIMARY KEY (relpath, namespace)
);
"""

META = 'meta:'





class FactStore:
    def __init__(self, db_path: str | Path, root: str):
        self.db_path = str(db_path)
        self.root = root.rstrip('/')
        self.rows: dict[str, list] = {}
        self.meta: dict[str, dict[str, object]] = {}  # relpath -> namespace -> Extracted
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
        self._load_meta(conn)
        conn.close()
        self.writes = 0
        self._writer = threading.Thread(target=self._write_loop, name='fc-writer', daemon=True)
        self._writer.start()

    # -- reading (Facts protocol) ------------------------------------------

    def get(self, relpath: str, fact: str):
        if fact.startswith(META):
            m = self.meta.get(relpath)
            return None if m is None else m.get(fact[len(META):])
        row = self.rows.get(relpath)
        return None if row is None else row[_IDX[fact]]

    def _load_meta(self, conn):
        from . import extractors as X
        # Rows from older extractor versions are skipped here; they are
        # overwritten when the file is extracted again.
        valid: dict[str, int] = {}
        sigs: dict[str, int] = {}
        for relpath, ns, ext, version, data in conn.execute('SELECT * FROM extracted'):
            if ext is None:
                if ns not in sigs:
                    sigs[ns] = X.ns_signature(ns)
                ok = version == sigs[ns]
            else:
                if ext not in valid:
                    valid[ext] = X.current_version(ext)
                ok = valid[ext] in (None, version)  # keep results of uninstalled plugins
            if ok:
                try:
                    rec = X.Extracted.from_json(ns, ext, version, data)
                except ValueError:
                    continue
                self.meta.setdefault(relpath, {})[ns] = rec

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
                old = self.meta.pop(relpath, None)
                if old:
                    changed.update(META + ns for ns in old)
                    self._outbox.append((relpath, None))  # drop its extracted rows
            for f, v in updates.items():
                if f.startswith('_'):
                    continue
                if f.startswith(META):
                    m = self.meta.setdefault(relpath, {})
                    if m.get(f[len(META):]) != v:
                        m[f[len(META):]] = v
                        changed.add(f)
                        self._outbox.append((relpath, v))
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
        meta_sql = 'INSERT OR REPLACE INTO extracted VALUES (?, ?, ?, ?, ?)'
        while not self._closed or self._outbox:
            self._wake.wait(0.5)
            self._wake.clear()
            batch, meta, drop = [], [], []
            while self._outbox and len(batch) + len(meta) < 5000:
                relpath, row = self._outbox.popleft()
                if row is None:
                    drop.append((relpath,))
                elif isinstance(row, tuple):
                    batch.append((relpath, *row))
                else:  # Extracted
                    meta.append((relpath, row.namespace, row.extractor, row.version, row.to_json()))
            if batch or meta or drop:
                conn.executemany('DELETE FROM extracted WHERE relpath = ?', drop)
                conn.executemany(sql, batch)
                conn.executemany(meta_sql, meta)
                conn.commit()
                self.writes += len(batch) + len(meta)
            time.sleep(0.05)
        conn.close()

    def close(self):
        self._closed = True
        self._wake.set()
        self._writer.join(timeout=10)

# SPDX-License-Identifier: GPL-3.0-or-later
"""Background fact computation: a prioritized, instrumented worker pool.

Jobs are (priority, path, wanted facts). Lower priority numbers run first:

* ``INTERACTIVE``: facts the current rules are waiting on (pending paths)
* ``SWEEP``: the stat pass that verifies every cached row after a scan

Facts named ``meta:NAMESPACE`` run that namespace's extractors (after
detecting the mime type, which picks the extractor).

A job always starts with ``lstat``, which is cheap and needed to know
whether cached derived facts (mime, hash) are still valid. It then computes
only the wanted facts that are missing. Results go to
:meth:`FactStore.submit`. Workers never mutate shared fact state.

Every phase of every job is recorded as a span ``(worker, phase, t0, t1)``
in a ring buffer, and each worker's current state is exposed, so the
monitor can draw what each thread is doing over time.
"""

from __future__ import annotations

import collections
import heapq
import itertools
import os
import stat
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable

from . import detect, extractors, hashing
from .store import META, FactStore

INTERACTIVE = 0
SWEEP = 9

PHASES = ('stat', 'detect', 'hash', 'extract')
#: Facts each phase produces.
PRODUCES = {'stat': {'size', 'mtime_ns', 'kind'}, 'detect': {'mime', 'magic'}, 'hash': {'hash'}}
PHASE_FOR = {f: p for p, fs in PRODUCES.items() for f in fs}


@dataclass
class PhaseStats:
    count: int = 0
    errors: int = 0
    seconds: float = 0.0
    bytes: int = 0


@dataclass
class WorkerState:
    name: str
    phase: str = 'idle'
    path: str = ''
    since: float = field(default_factory=time.monotonic)
    jobs: int = 0


class Scheduler:
    def __init__(self, store: FactStore, workers: int = 0, span_log: int = 100000):
        self.store = store
        self.nworkers = workers or min(8, os.cpu_count() or 2)
        self._heap: list = []
        self._seq = itertools.count()
        self._cv = threading.Condition()
        self._wanted: dict[str, tuple[int, frozenset[str]]] = {}  # queued, best priority
        self._prio_counts: collections.Counter = collections.Counter()  # kept in step with _wanted
        self._done: dict[str, set[str]] = collections.defaultdict(set)  # computed this session
        self._paused = False
        self._stopping = False
        self.started = time.monotonic()
        self.stats = {p: PhaseStats() for p in PHASES}
        self.spans: collections.deque = collections.deque(maxlen=span_log)
        self.completed = 0
        self.workers = [WorkerState(f'worker-{i}') for i in range(self.nworkers)]
        self._threads = [threading.Thread(target=self._run, args=(i,), name=f'fc-{i}', daemon=True)
                         for i in range(self.nworkers)]
        for t in self._threads:
            t.start()

    # -- API ------------------------------------------------------------

    def request(self, paths: Iterable[str], facts: Iterable[str], priority: int = INTERACTIVE) -> int:
        """Queue work. Returns how many jobs were newly queued or promoted."""
        facts = frozenset(facts)
        n = 0
        with self._cv:
            for p in paths:
                need = facts - self._done.get(p, set())
                if not need:
                    continue
                prev = self._wanted.get(p)
                if prev is not None and prev[0] <= priority and need <= prev[1]:
                    continue  # already queued at least as urgently
                merged = need | (prev[1] if prev else frozenset())
                best = min(priority, prev[0]) if prev else priority
                if prev:
                    self._prio_counts[prev[0]] -= 1
                self._prio_counts[best] += 1
                self._wanted[p] = (best, merged)
                heapq.heappush(self._heap, (best, next(self._seq), p))
                n += 1
            if n:
                self._cv.notify_all()
        return n

    @property
    def queued(self) -> int:
        return len(self._wanted)

    def queued_by_priority(self) -> dict[int, int]:
        return dict(self._prio_counts)

    def set_paused(self, paused: bool):
        with self._cv:
            self._paused = paused
            self._cv.notify_all()

    @property
    def paused(self) -> bool:
        return self._paused

    def clear(self):
        with self._cv:
            self._heap.clear()
            self._wanted.clear()
            self._prio_counts.clear()

    def shutdown(self):
        with self._cv:
            self._stopping = True
            self._heap.clear()
            self._wanted.clear()
            self._cv.notify_all()
        for t in self._threads:
            t.join(timeout=5)

    # -- workers --------------------------------------------------------

    def _next_job(self):
        with self._cv:
            while True:
                if self._stopping:
                    return None
                if not self._paused:
                    while self._heap:
                        prio, _, path = heapq.heappop(self._heap)
                        entry = self._wanted.get(path)
                        if entry is None or entry[0] != prio:
                            continue  # stale heap entry, superseded by a promotion
                        del self._wanted[path]
                        self._prio_counts[prio] -= 1
                        return path, entry[1]
                self._cv.wait()

    def _run(self, idx: int):
        ws = self.workers[idx]
        while (job := self._next_job()) is not None:
            relpath, want = job
            try:
                self._do_job(idx, ws, relpath, want)
            finally:
                ws.phase, ws.path, ws.since = 'idle', '', time.monotonic()
                ws.jobs += 1
                self.completed += 1

    def _phase(self, idx, ws, phase, relpath):
        ws.phase, ws.path, ws.since = phase, relpath, time.monotonic()
        return ws.since

    def _end(self, idx, phase, t0, ok=True, nbytes=0):
        t1 = time.monotonic()
        st = self.stats[phase]
        st.count += 1
        st.seconds += t1 - t0
        st.bytes += nbytes
        if not ok:
            st.errors += 1
        self.spans.append((idx, phase, t0, t1))

    def _do_job(self, idx, ws, relpath, want):
        path = self.store.abspath(relpath)
        updates: dict = {}
        done = self._done[relpath]

        t0 = self._phase(idx, ws, 'stat', relpath)
        try:
            st = os.lstat(path)
        except OSError:
            self._end(idx, 'stat', t0, ok=False)
            done.update(want)
            return
        self._end(idx, 'stat', t0)
        mode = st.st_mode
        kind = ('file' if stat.S_ISREG(mode) else 'dir' if stat.S_ISDIR(mode)
                else 'link' if stat.S_ISLNK(mode) else 'other')
        old_size, old_mtime = self.store.get(relpath, 'size'), self.store.get(relpath, 'mtime_ns')
        stale = (old_size, old_mtime) != (st.st_size, st.st_mtime_ns)
        updates.update(size=st.st_size, mtime_ns=st.st_mtime_ns, kind=kind)
        if stale and old_mtime is not None:
            updates['_stale'] = True
        done.update(PRODUCES['stat'])

        def cached(f):
            return not stale and self.store.get(relpath, f) is not None

        meta = [f[len(META):] for f in want if f.startswith(META)]
        if meta and kind == 'file' and not cached('mime'):
            want = want | {'mime'}
        if 'mime' in want or 'magic' in want:
            if kind != 'file':
                updates.update(mime=f'inode/{"directory" if kind == "dir" else "symlink" if kind == "link" else "x-other"}',
                               magic=kind)
            elif not cached('mime'):
                t0 = self._phase(idx, ws, 'detect', relpath)
                try:
                    updates['mime'], updates['magic'] = detect.detect(path)
                    self._end(idx, 'detect', t0)
                except (OSError, RuntimeError):
                    self._end(idx, 'detect', t0, ok=False)
            done.update(PRODUCES['detect'])

        if 'hash' in want and kind == 'file' and not cached('hash'):
            t0 = self._phase(idx, ws, 'hash', relpath)
            try:
                updates['hash'] = hashing.hash_file(path)
                self._end(idx, 'hash', t0, nbytes=st.st_size)
            except OSError:
                self._end(idx, 'hash', t0, ok=False)
            done.add('hash')

        for ns in meta:
            if not stale and self.store.get(relpath, META + ns) is not None:
                continue
            if kind != 'file':
                updates[META + ns] = extractors.not_applicable(ns)
                continue
            mime = updates.get('mime') or self.store.get(relpath, 'mime')
            t0 = self._phase(idx, ws, 'extract', relpath)
            if mime is None:
                rec = extractors.not_applicable(ns, 'type unknown')
            else:
                rec = extractors.extract(ns, path, mime)
            self._end(idx, 'extract', t0, ok=rec.error is None, nbytes=st.st_size if rec.extractor else 0)
            updates[META + ns] = rec
        done.update(f for f in want if f.startswith(META))

        self.store.submit(relpath, updates)

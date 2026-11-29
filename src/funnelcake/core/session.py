# SPDX-License-Identifier: GPL-3.0-or-later
"""One scanned root: path universe, fact store, evaluator and scheduler.

This is the GTK-free controller the window drives, and a future CLI will too.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from . import locate
from .program import Evaluation, Evaluator, Statement
from .scheduler import INTERACTIVE, SWEEP, Scheduler
from .store import FactStore


def store_path_for(root: str) -> Path:
    return locate.db_path_for(root).with_suffix('.facts.sqlite')


@dataclass
class Result:
    current: Evaluation
    baseline: Evaluation
    facts_changed: set[str]
    newly_queued: int


class Session:
    def __init__(self, root: str, *, workers: int = 0, reindex: bool = True):
        self.root = os.path.realpath(root)
        db = locate.db_path_for(self.root)
        if reindex or not db.exists():
            locate.build_db(self.root, db)
        self.paths = sorted(locate.list_relative(db, self.root))
        self.store_path = store_path_for(self.root)
        self.store = FactStore(self.store_path, self.root)
        self.evaluator = Evaluator(self.paths, self.store)
        self.scheduler = Scheduler(self.store, workers)
        self._requested: dict[frozenset[str], set[str]] = {}
        # Verify every row (and learn size/kind) in the background.
        self.scheduler.request(self.paths, {'size'}, SWEEP)

    def evaluate(self, rules: list[Statement], baseline: list[Statement]) -> Result:
        """Evaluate *rules* and *baseline* against the same, freshly drained
        facts, so their diff reflects only the rule edits and never facts that
        arrived in between. Then queue whatever facts either is waiting on."""
        ev = self.evaluator
        with ev.lock:
            changed, changed_paths = self.store.drain()
            ev.refresh(changed, changed_paths)
            cur = ev.evaluate(rules)
            base = ev.evaluate(baseline)
        queued = 0
        for e in (cur, base):
            for needs, paths in e.pending:
                # Only ask for paths not already requested, so a big pending
                # set doesn't hold the scheduler lock on every evaluation.
                asked = self._requested.setdefault(needs, set())
                new = paths - asked
                if new:
                    asked |= new
                    queued += self.scheduler.request(new, needs, INTERACTIVE)
        return Result(cur, base, changed, queued)

    @property
    def facts_waiting(self) -> bool:
        return self.store.inbox_size > 0

    def close(self):
        self.scheduler.shutdown()
        self.store.close()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Fact providers that rule matchers query.

``LiveFacts`` answers cheap facts (size) on demand and memoizes them. It
answers expensive facts (mime) only from the persistent cache, and returns
None until a background worker has computed them, so rules stay responsive
while you type.
"""

from __future__ import annotations

import os

from .cache import FactCache


class LiveFacts:
    def __init__(self, cache: FactCache | None = None, root: str = ''):
        """*root* is prepended to the root-relative paths rules see."""
        self.cache = cache
        self.root = root.rstrip('/')
        self._mem: dict[tuple[str, str], object] = {}

    def get(self, path: str, fact: str):
        key = (path, fact)
        if key in self._mem:
            return self._mem[key]
        value = None
        path = self.root + path
        if fact == 'size':
            try:
                value = os.lstat(path).st_size
            except OSError:
                value = None
        elif self.cache is not None and fact in ('mime', 'magic', 'hash'):
            row = self.cache.stat_row(path)
            value = row[fact] if row is not None else None
            if value is None:
                return None  # not computed yet; don't memoize the miss
        self._mem[key] = value
        return value

    def forget(self, fact: str):
        self._mem = {k: v for k, v in self._mem.items() if k[1] != fact}

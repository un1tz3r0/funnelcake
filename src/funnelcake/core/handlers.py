# SPDX-License-Identifier: GPL-3.0-or-later
"""Registry of file-format metadata extractors, selected by mime type.

A handler declares the mime globs it accepts and a version number. Bump the
version to invalidate cached output. Handlers run lazily, only for files a
rule or a view actually asks about.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from typing import Callable

Extractor = Callable[[str], dict]


@dataclass(frozen=True)
class Handler:
    name: str
    mime_globs: tuple[str, ...]
    version: int
    extract: Extractor

    def accepts(self, mime: str) -> bool:
        return any(fnmatch.fnmatchcase(mime, g) for g in self.mime_globs)


_registry: list[Handler] = []


def register(name: str, *mime_globs: str, version: int = 1):
    def deco(fn: Extractor) -> Extractor:
        _registry.append(Handler(name, mime_globs, version, fn))
        return fn
    return deco


def handlers_for(mime: str) -> list[Handler]:
    return [h for h in _registry if h.accepts(mime)]


@register('text-stats', 'text/*')
def _text_stats(path: str) -> dict:
    lines = 0
    with open(path, 'rb') as f:
        for _ in f:
            lines += 1
    return {'lines': lines}

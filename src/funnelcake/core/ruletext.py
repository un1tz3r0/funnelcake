# SPDX-License-Identifier: GPL-3.0-or-later
"""A line-based text syntax for rules, so they can be edited live as text.

    # comments and blank lines are ignored
    +documents  name   *.pdf
    +documents  glob   /home/*/Documents/**
    -documents  under  /home/alice/Documents/old-tax-scans
    +media      mime   image/*
    +junk       regex  '/\\.cache/|/node_modules/'   # quote backslashes
    +junk       size<  1           # empty files
    +big        size>= 100M

Each line is ``(+|-)SET MATCHER ARG``. Several matchers on one line joined by
``&`` must all match, e.g. ``+media name *.jpg & size>= 50K``. A leading ``!``
negates a matcher.

This syntax is the first rules editor. A structured editor can produce the same
``Rule`` objects later.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

from . import rules as R

_SIZE = re.compile(r'(?i)^(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?$')
_UNITS = {'': 1, 'k': 1 << 10, 'm': 1 << 20, 'g': 1 << 30, 't': 1 << 40}

MATCHERS = {
    'glob': R.Glob,
    'name': R.Name,
    'regex': R.Regex,
    'under': R.Under,
    'mime': R.Mime,
    'size>=': lambda a: R.SizeAtLeast(parse_size(a)),
    'size<': lambda a: R.SizeBelow(parse_size(a)),
}


@dataclass
class ParseError:
    line: int
    message: str


def parse_size(text: str) -> int:
    m = _SIZE.match(text.strip())
    if not m:
        raise ValueError(f'bad size {text!r}')
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()])


def _parse_matcher(tokens: list[str]) -> R.Matcher:
    if not tokens:
        raise ValueError('missing matcher')
    kind = tokens[0]
    negate = kind.startswith('!')
    kind = kind.lstrip('!')
    if kind not in MATCHERS:
        raise ValueError(f'unknown matcher {kind!r} (expected one of {", ".join(MATCHERS)})')
    if len(tokens) != 2:
        raise ValueError(f'{kind} takes exactly one argument (quote it if it has spaces)')
    m = MATCHERS[kind](tokens[1])
    return R.Not(m) if negate else m


def parse(text: str) -> tuple[list[R.Rule], list[ParseError]]:
    """Parse rule text. Bad lines are reported and skipped, so live preview
    keeps working while a line is half-typed."""
    rules, errors = [], []
    for lineno, raw in enumerate(text.splitlines(), 1):
        try:
            tokens = shlex.split(raw, comments=True)
        except ValueError as e:
            errors.append(ParseError(lineno, str(e)))
            continue
        if not tokens:
            continue
        head = tokens[0]
        if head[0] not in '+-' or len(head) < 2:
            errors.append(ParseError(lineno, 'rule must start with +SET or -SET'))
            continue
        try:
            groups, cur = [], []
            for t in tokens[1:]:
                if t == '&':
                    groups.append(cur)
                    cur = []
                else:
                    cur.append(t)
            groups.append(cur)
            parts = tuple(_parse_matcher(g) for g in groups)
            matcher = parts[0] if len(parts) == 1 else R.All(parts)
        except (ValueError, re.error) as e:
            errors.append(ParseError(lineno, str(e)))
            continue
        rules.append(R.Rule(head[1:], matcher, remove=head[0] == '-', label=f'{lineno}: {raw.strip()}'))
    return rules, errors

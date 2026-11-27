# SPDX-License-Identifier: GPL-3.0-or-later
"""Rule model and incremental evaluator.

A ruleset is an ordered list of rules. Each rule adds paths matching its
matcher to a named set, or removes them from it. Evaluation is a fold over the
rules, so later rules override earlier ones, like a .gitignore.

Live editing depends on two properties:

* Matchers are frozen dataclasses and therefore hashable. Match results are
  memoized per matcher, so editing one rule re-matches only that rule, and the
  fold over cached match sets is cheap set algebra.
* Evaluation records, for every rule, the paths it *effectively* changed, so
  the UI can show what each rule contributes. ``diff`` compares two
  evaluations so the UI can show what an edit added or removed.

Matchers that need facts beyond the path (mime type, size, hash, ...) ask a
``Facts`` provider. When a fact is not known yet, the matcher reports the path
as *pending* rather than guessing, and the caller can compute those facts
lazily and re-evaluate.
"""

from __future__ import annotations

import fnmatch
import re
import threading
from dataclasses import dataclass, field
from typing import Iterable, Protocol


class Facts(Protocol):
    def get(self, path: str, fact: str) -> object | None:
        """Return a known fact about *path*, or None if not computed yet."""


class NoFacts:
    def get(self, path: str, fact: str) -> object | None:
        return None


# --------------------------------------------------------------------------
# Matchers


class Matcher:
    #: Facts this matcher needs beyond the path itself.
    needs: frozenset[str] = frozenset()

    def match(self, path: str, facts: Facts) -> bool | None:
        """True/False, or None if a needed fact is not known yet."""
        raise NotImplementedError


@dataclass(frozen=True)
class Glob(Matcher):
    """Shell glob against the full path. ``**`` matches across slashes."""

    pattern: str

    def __post_init__(self):
        object.__setattr__(self, '_rx', _glob_to_regex(self.pattern))

    def match(self, path, facts):
        return self._rx.fullmatch(path) is not None


@dataclass(frozen=True)
class Name(Matcher):
    """Shell glob against the basename only."""

    pattern: str

    def __post_init__(self):
        object.__setattr__(self, '_rx', re.compile(fnmatch.translate(self.pattern)))

    def match(self, path, facts):
        return self._rx.match(path[path.rfind('/') + 1:]) is not None


@dataclass(frozen=True)
class Regex(Matcher):
    pattern: str

    def __post_init__(self):
        object.__setattr__(self, '_rx', re.compile(self.pattern))

    def match(self, path, facts):
        return self._rx.search(path) is not None


@dataclass(frozen=True)
class Under(Matcher):
    """The directory itself and everything beneath it."""

    prefix: str

    def match(self, path, facts):
        p = self.prefix.rstrip('/')
        return path == p or path.startswith(p + '/')


@dataclass(frozen=True)
class Mime(Matcher):
    """Glob against the libmagic-detected mime type, e.g. ``image/*``."""

    pattern: str
    needs = frozenset({'mime'})

    def __post_init__(self):
        object.__setattr__(self, '_rx', re.compile(fnmatch.translate(self.pattern)))

    def match(self, path, facts):
        mime = facts.get(path, 'mime')
        if mime is None:
            return None
        return self._rx.match(mime) is not None


@dataclass(frozen=True)
class SizeAtLeast(Matcher):
    bytes: int
    needs = frozenset({'size'})

    def match(self, path, facts):
        size = facts.get(path, 'size')
        return None if size is None else size >= self.bytes


@dataclass(frozen=True)
class SizeBelow(Matcher):
    bytes: int
    needs = frozenset({'size'})

    def match(self, path, facts):
        size = facts.get(path, 'size')
        return None if size is None else size < self.bytes


@dataclass(frozen=True)
class Not(Matcher):
    inner: Matcher

    @property
    def needs(self):
        return self.inner.needs

    def match(self, path, facts):
        r = self.inner.match(path, facts)
        return None if r is None else not r


@dataclass(frozen=True)
class All(Matcher):
    parts: tuple[Matcher, ...]

    @property
    def needs(self):
        return frozenset().union(*(p.needs for p in self.parts))

    def match(self, path, facts):
        unknown = False
        for p in self.parts:
            r = p.match(path, facts)
            if r is False:
                return False
            unknown |= r is None
        return None if unknown else True


@dataclass(frozen=True)
class Any(Matcher):
    parts: tuple[Matcher, ...]

    @property
    def needs(self):
        return frozenset().union(*(p.needs for p in self.parts))

    def match(self, path, facts):
        unknown = False
        for p in self.parts:
            r = p.match(path, facts)
            if r is True:
                return True
            unknown |= r is None
        return None if unknown else False


def _glob_to_regex(pattern: str) -> re.Pattern:
    out, i = [], 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith('**/', i):
            out.append('(?:.*/)?')
            i += 3
            continue
        if pattern.startswith('**', i):
            out.append('.*')
            i += 2
            continue
        if c == '*':
            out.append('[^/]*')
        elif c == '?':
            out.append('[^/]')
        elif c == '[':
            j = pattern.find(']', i + 1)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:j]
                if body.startswith('!'):
                    body = '^' + body[1:]
                out.append('[' + body + ']')
                i = j
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile(''.join(out))


# --------------------------------------------------------------------------
# Rules and evaluation


@dataclass(frozen=True)
class Rule:
    set_name: str
    matcher: Matcher
    remove: bool = False
    enabled: bool = True
    #: Free-form label, e.g. the source line of the rule text.
    label: str = ''


@dataclass
class RuleEffect:
    rule: Rule
    matched: int
    added: frozenset[str]
    removed: frozenset[str]
    pending: int


@dataclass
class Evaluation:
    sets: dict[str, frozenset[str]]
    effects: list[RuleEffect]
    #: Paths that are in no set at all: still unclassified.
    unclassified: frozenset[str] = field(default_factory=frozenset)
    #: (facts needed, paths waiting on them), for the background scheduler.
    pending: list[tuple[frozenset[str], frozenset[str]]] = field(default_factory=list)


@dataclass
class SetDiff:
    added: frozenset[str]
    removed: frozenset[str]


class Evaluator:
    """Evaluates rulesets over a fixed universe of paths, memoizing matches.

    Call ``invalidate`` after new facts arrive, so matchers that need facts
    run again.
    """

    def __init__(self, paths: Iterable[str], facts: Facts | None = None):
        self.paths: tuple[str, ...] = tuple(paths)
        self.facts: Facts = facts or NoFacts()
        self._cache: dict[Matcher, tuple[frozenset[str], frozenset[str]]] = {}
        # Held while facts change and while evaluating, so the two never interleave.
        self.lock = threading.RLock()

    def invalidate(self, facts: Iterable[str] | None = None):
        """Forget memoized matches that depend on *facts* (all if None)."""
        if facts is None:
            self._cache.clear()
            return
        facts = frozenset(facts)
        if facts:
            self._cache = {m: v for m, v in self._cache.items() if not (facts & m.needs)}

    def refresh(self, facts: Iterable[str], paths: Iterable[str]):
        """Facts changed for *paths* only: re-match just those paths in every
        memoized matcher that depends on *facts*. Cost is O(changed paths)
        rather than O(all paths), which keeps live evaluation fast while
        workers stream results in."""
        facts = frozenset(facts)
        paths = list(paths)
        if not facts or not paths:
            return
        for m, (yes, pending) in list(self._cache.items()):
            if not (facts & m.needs):
                continue
            yes, pending = set(yes), set(pending)
            for p in paths:
                r = m.match(p, self.facts)
                if r:
                    yes.add(p)
                    pending.discard(p)
                elif r is None:
                    yes.discard(p)
                    pending.add(p)
                else:
                    yes.discard(p)
                    pending.discard(p)
            self._cache[m] = (frozenset(yes), frozenset(pending))

    def matches(self, matcher: Matcher) -> tuple[frozenset[str], frozenset[str]]:
        """(matching paths, paths whose outcome waits on unknown facts)."""
        hit = self._cache.get(matcher)
        if hit is not None:
            return hit
        yes, pending = [], []
        facts = self.facts
        for p in self.paths:
            r = matcher.match(p, facts)
            if r:
                yes.append(p)
            elif r is None:
                pending.append(p)
        result = (frozenset(yes), frozenset(pending))
        self._cache[matcher] = result
        return result

    def evaluate(self, rules: Iterable[Rule]) -> Evaluation:
        with self.lock:
            return self._evaluate(rules)

    def _evaluate(self, rules: Iterable[Rule]) -> Evaluation:
        sets: dict[str, set[str]] = {}
        effects = []
        pending_by_needs: dict[frozenset[str], set[str]] = {}
        for rule in rules:
            if not rule.enabled:
                continue
            matched, pending = self.matches(rule.matcher)
            target = sets.setdefault(rule.set_name, set())
            if rule.remove:
                removed = frozenset(target & matched)
                target -= removed
                added = frozenset()
            else:
                added = frozenset(matched - target)
                target |= added
                removed = frozenset()
            if pending:
                pending_by_needs.setdefault(rule.matcher.needs, set()).update(pending)
            effects.append(RuleEffect(rule, len(matched), added, removed, len(pending)))
        frozen = {k: frozenset(v) for k, v in sets.items()}
        classified = frozenset().union(*frozen.values()) if frozen else frozenset()
        return Evaluation(frozen, effects, frozenset(self.paths) - classified,
                          [(k, frozenset(v)) for k, v in pending_by_needs.items()])


def diff(old: Evaluation | None, new: Evaluation) -> dict[str, SetDiff]:
    """Per-set membership changes from *old* to *new*. Unchanged sets are omitted."""
    old_sets = old.sets if old else {}
    out = {}
    for name in old_sets.keys() | new.sets.keys():
        a = old_sets.get(name, frozenset())
        b = new.sets.get(name, frozenset())
        if a != b:
            out[name] = SetDiff(added=b - a, removed=a - b)
    return out

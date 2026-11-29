# SPDX-License-Identifier: GPL-3.0-or-later
"""Rule programs: a tree of statements that tag files, and their evaluator.

Every indexed path carries a set of tags, empty at the start of each
evaluation. A program is an ordered list of statements, run once, top to
bottom. Each statement runs over the whole set of paths in its scope before
the next one starts (set at a time, not file by file), so a condition such
as "tagged repo" sees exactly the tags that statements above it applied.

Statements:

* :class:`Rule`: conditions select paths from the scope; actions then apply
  to targets derived from each matched path (the path itself, its contents,
  or a relative path such as ``..``). A rule's children (subrules) run right
  after it, scoped to what it matched: a matched folder and everything in
  it, with anchored path patterns starting at that folder.
* :class:`Group`: a ``{ }`` block that only groups its children.
* :class:`If`: runs its children for the paths where an expression is
  true, and its else-children for the rest.

Rules can also *set fields* (``var.dest``, ``audio.artist``) to the value
of an expression, evaluated for each matched path. Later conditions and
expressions see those values, which take precedence over what extractors
read from files. Setting a field an extractor can write back is recorded
as a planned write (see the plan-and-apply step); evaluation never writes.

Conditions are frozen, hashable expression nodes. Path-only conditions are
memoized over the whole index, so live editing re-matches only the
condition that changed. Conditions that need facts (mime type, size) report
paths whose facts are unknown as *pending*, and the session asks the
background scheduler for them.
"""

from __future__ import annotations

import bisect
import posixpath
import re
import threading
import uuid
from dataclasses import dataclass, field
from typing import Iterable, Protocol, Union

from . import expr as E


class Facts(Protocol):
    def get(self, path: str, fact: str) -> object | None:
        """Return a known fact about *path*, or None if not computed yet."""


class NoFacts:
    def get(self, path: str, fact: str) -> object | None:
        return None


# --------------------------------------------------------------------------
# Glob translation


def glob_to_regex(pattern: str) -> str:
    """Translate a shell glob to a regex body (no anchors).

    ``*`` and ``?`` stay within one path component, ``**`` crosses
    slashes (``**/`` also matches nothing), ``[...]`` is a character class
    (``[!...]`` negated), ``{a,b}`` is alternation and ``\\`` escapes."""
    out: list[str] = []
    depth = 0
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == '\\' and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
            continue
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
            j = pattern.find(']', i + 2 if pattern[i + 1:i + 2] in ('!', '^') else i + 1)
            if j == -1:
                out.append(re.escape(c))
            else:
                body = pattern[i + 1:j]
                if body[:1] in ('!', '^'):
                    body = '^' + body[1:]
                out.append('[' + body.replace('\\', '\\\\') + ']')
                i = j
        elif c == '{':
            depth += 1
            out.append('(?:')
        elif c == ',' and depth:
            out.append('|')
        elif c == '}' and depth:
            depth -= 1
            out.append(')')
        else:
            out.append(re.escape(c))
        i += 1
    out.append(')' * depth)  # unbalanced '{': close it rather than fail
    return ''.join(out)


def check_pattern(syntax: str, pattern: str) -> str | None:
    """An error message if *pattern* doesn't compile, else None."""
    try:
        re.compile(glob_to_regex(pattern) if syntax == 'glob' else pattern)
    except re.error as e:
        return str(e)
    return None


# --------------------------------------------------------------------------
# Conditions


class Ctx:
    """What conditions may ask about a path besides its facts: whether it
    is a folder, and (during an evaluation) the tags and fields statements
    above have set."""

    def __init__(self, dirs: frozenset[str], facts: Facts):
        self.dirs = dirs
        self.facts = facts
        self.tags: dict[str, set[str]] = {}
        #: field key -> path -> (value, statement uid, label)
        self.assigned: dict[str, dict[str, tuple]] = {}
        self.labels: dict[str, str] = {}

    def env(self, path: str) -> 'E.Env':
        return E.Env(path, self.tags, lambda k, p: _expr_field(k, p, self),
                     lambda k, p: provenance(k, p, self))

    def is_dir(self, path: str) -> bool:
        if path in self.dirs:
            return True
        # Leaves are files unless a stat says otherwise (empty folders).
        return self.facts.get(path, 'kind') == 'dir'


class Condition:
    #: Facts this condition needs beyond the path itself.
    needs: frozenset[str] = frozenset()
    #: Whether the result depends on the scope's base path (anchored paths).
    base_dependent: bool = False
    negate: bool = False

    def test(self, path: str, sub: str, ctx: Ctx) -> bool | None:
        """True/False, or None if a needed fact is not known yet. *sub* is
        the path relative to the scope's base, with a leading slash."""
        raise NotImplementedError


@dataclass(frozen=True)
class NameMatch(Condition):
    """The last path component. Anchored: the whole name matches.
    Anywhere: the pattern occurs somewhere in the name."""

    pattern: str
    syntax: str = 'glob'        # glob | regex
    anchored: bool = True
    negate: bool = False

    def __post_init__(self):
        body = glob_to_regex(self.pattern) if self.syntax == 'glob' else self.pattern
        object.__setattr__(self, '_rx', re.compile(body))

    def test(self, path, sub, ctx):
        name = path[path.rfind('/') + 1:]
        rx = self._rx
        return (rx.fullmatch(name) if self.anchored else rx.search(name)) is not None


@dataclass(frozen=True)
class PathMatch(Condition):
    """The path relative to the scope's base: the scanned root at the top
    level, or the folder a parent rule matched.

    Globs ignore a leading slash. Anchored: the pattern matches the whole
    relative path. Anywhere: it matches the end of the path starting at any
    component (``foo/*.c`` matches ``a/b/foo/x.c``).

    Regexes see the relative path with its leading slash. Anchored: the
    pattern matches at the start (a leading ``/`` is implied). Anywhere: it
    may match anywhere.
    """

    pattern: str
    syntax: str = 'glob'
    anchored: bool = True
    negate: bool = False
    base_dependent = True

    def __post_init__(self):
        if self.syntax == 'glob':
            body = glob_to_regex(self.pattern.lstrip('/'))
            rx = re.compile(body if self.anchored else '(?:.*/)?' + body)
        else:
            p = self.pattern
            if self.anchored:
                p = p[1:] if p.startswith('^') else p
                p = p if p.startswith('/') else '/' + p
            rx = re.compile(p)
        object.__setattr__(self, '_rx', rx)

    def test(self, path, sub, ctx):
        if self.syntax == 'glob':
            return self._rx.fullmatch(sub.lstrip('/')) is not None
        return (self._rx.match(sub) if self.anchored else self._rx.search(sub)) is not None


@dataclass(frozen=True)
class KindIs(Condition):
    kind: str                    # file | dir
    negate: bool = False
    needs = frozenset({'kind'})  # for refresh only: unknown leaves count as files

    def test(self, path, sub, ctx):
        return ctx.is_dir(path) == (self.kind == 'dir')


@dataclass(frozen=True)
class MimeMatch(Condition):
    """Glob against the libmagic mime type, e.g. ``image/*`` or ``{audio,video}/*``."""

    pattern: str
    negate: bool = False
    needs = frozenset({'mime'})

    def __post_init__(self):
        object.__setattr__(self, '_rx', re.compile(glob_to_regex(self.pattern)))

    def test(self, path, sub, ctx):
        if ctx.is_dir(path):
            return self._rx.fullmatch('inode/directory') is not None
        mime = ctx.facts.get(path, 'mime')
        if mime is None:
            return None
        return self._rx.fullmatch(mime) is not None


@dataclass(frozen=True)
class SizeCompare(Condition):
    op: str                      # >= | <
    bytes: int
    negate: bool = False
    needs = frozenset({'size'})

    def test(self, path, sub, ctx):
        if ctx.is_dir(path):
            return False
        size = ctx.facts.get(path, 'size')
        if size is None:
            return None
        return size >= self.bytes if self.op == '>=' else size < self.bytes


# The "file" namespace: fields derived from facts every path gets.
FILE_FIELD_FACTS = {'name': (), 'extension': (), 'size': ('size',), 'modified': ('mtime_ns',),
                    'mime': ('mime',), 'description': ('magic',)}
META = 'meta:'
from .expr import MISSING  # noqa: E402 - a known absence, as opposed to None = not known yet


def field_needs(key: str) -> frozenset[str]:
    ns, _, name = key.partition('.')
    if ns == 'file':
        return frozenset(FILE_FIELD_FACTS.get(name, ()))
    return frozenset({META + ns})


def read_field(key: str, path: str, ctx: 'Ctx'):
    """The value of field *key* for *path*: a value, MISSING, or None if
    the facts it depends on aren't known yet."""
    hit = ctx.assigned.get(key)
    if hit is not None:
        v = hit.get(path)
        if v is not None:
            return v[0]
    ns, _, name = key.partition('.')
    if ns == 'var':
        return MISSING
    facts = ctx.facts
    if ns == 'file':
        base = path[path.rfind('/') + 1:]
        if name == 'name':
            return base
        if name == 'path':
            return path
        if name == 'extension':
            dot = base.rfind('.')
            return base[dot + 1:].lower() if dot > 0 else MISSING
        is_dir = ctx.is_dir(path)
        if name == 'size':
            if is_dir:
                return MISSING
            v = facts.get(path, 'size')
        elif name == 'modified':
            v = facts.get(path, 'mtime_ns')
            if v is not None:
                from .builtin_extractors import mtime_text
                return mtime_text(v)
        elif name == 'mime':
            v = 'inode/directory' if is_dir else facts.get(path, 'mime')
        elif name == 'description':
            v = 'directory' if is_dir else facts.get(path, 'magic')
        else:
            return MISSING
        return v
    rec = facts.get(path, META + ns)
    if rec is None:
        return MISSING if ctx.is_dir(path) else None
    v = rec.values.get(name, MISSING) if rec.values else MISSING
    return MISSING if v is None else v


def _expr_field(key, path, ctx):
    v = read_field(key, path, ctx)
    return E.PENDING if v is None else v


def provenance(key: str, path: str, ctx: Ctx) -> tuple[str, str, bool, bool]:
    """(source, backing, writable, inherited) of field *key* on *path*.

    backing is "file" (read from the file), "rule" (set by a rule, kept by
    Funnelcake), "write" (set by a rule on a field that would be written
    back to the file) or "none"."""
    ns, _, name = key.partition('.')
    rec = ctx.facts.get(path, META + ns) if ns not in ('file', 'var') else None
    can_write = bool(rec is not None and rec.extractor and name in rec.writable)
    hit = ctx.assigned.get(key, {}).get(path)
    if hit is not None:
        return (hit[2] or 'rule', 'write' if can_write else 'rule', can_write, False)
    if ns == 'file':
        v = read_field(key, path, ctx)
        return ('file system', 'file' if v not in (None, MISSING) else 'none', False, False)
    if rec is None or not rec.extractor or name not in (rec.values or {}):
        return ('', 'none', can_write, False)
    return (rec.extractor, 'file', can_write, False)


FIELD_OPS = ('exists', '==', 'contains', 'startswith', 'endswith', 'glob', 'regex',
             '<', '<=', '>', '>=')


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class FieldMatch(Condition):
    """Tests a metadata field (``audio.artist``, ``image.width``,
    ``file.modified``, ...). Text compares case-insensitively; numbers
    numerically; dates are ISO text, so ``< 2015`` means before 2015. A
    list matches if any element does. A missing field fails every test
    but ``exists`` (so negate ``exists`` to find files without it)."""

    field: str
    op: str = 'exists'
    value: str = ''
    negate: bool = False

    def __post_init__(self):
        if self.op not in FIELD_OPS:
            raise ValueError(f'unknown field test {self.op!r}')
        object.__setattr__(self, 'needs', field_needs(self.field))
        rx = None
        if self.op == 'glob':
            rx = re.compile(glob_to_regex(self.value.casefold()))
        elif self.op == 'regex':
            rx = re.compile(self.value)
        object.__setattr__(self, '_rx', rx)
        object.__setattr__(self, '_fold', self.value.casefold())
        object.__setattr__(self, '_num', _num(self.value))

    def test(self, path, sub, ctx):
        v = read_field(self.field, path, ctx)
        if v is None:
            return None
        if v is MISSING:
            return False
        if self.op == 'exists':
            return True
        values = v if isinstance(v, (list, tuple)) else (v,)
        return any(self._one(x) for x in values)

    def _one(self, v) -> bool:
        op = self.op
        if op == 'regex':
            return self._rx.search(str(v)) is not None
        if isinstance(v, bool):
            return op == '==' and self._fold in (('true', 'yes', '1') if v else ('false', 'no', '0'))
        if isinstance(v, (int, float)) and op in ('==', '<', '<=', '>', '>='):
            n = self._num
            if n is None:
                return False
            return {'==': v == n, '<': v < n, '<=': v <= n, '>': v > n, '>=': v >= n}[op]
        t = str(v).casefold()
        f = self._fold
        if op == '==':
            return t == f
        if op == 'contains':
            return f in t
        if op == 'startswith':
            return t.startswith(f)
        if op == 'endswith':
            return t.endswith(f)
        if op == 'glob':
            return self._rx.fullmatch(t) is not None
        # Text order. For ISO dates, a shorter value is a prefix: "2015" is
        # the start of 2015, so "< 2015" is before it and ">= 2015" from it on.
        return {'<': t < f, '<=': t <= f or t.startswith(f), '>': t > f and not t.startswith(f),
                '>=': t >= f}[op]


@dataclass(frozen=True)
class ExprCondition(Condition):
    """True where an expression is true (see :mod:`expr`)."""

    expr: E.Expr
    negate: bool = False

    def __post_init__(self):
        needs = frozenset()
        for k in E.fields_used(self.expr):
            needs |= field_needs(k)
        object.__setattr__(self, 'needs', needs)

    def test(self, path, sub, ctx):
        return E.truth(self.expr, ctx.env(path))


@dataclass(frozen=True)
class Tagged(Condition):
    """Has any (or all) of *tags*, as applied by the statements above."""

    tags: tuple[str, ...]
    mode: str = 'any'            # any | all
    negate: bool = False


@dataclass(frozen=True)
class AllOf(Condition):
    parts: tuple[Condition, ...]
    negate: bool = False


@dataclass(frozen=True)
class AnyOf(Condition):
    parts: tuple[Condition, ...]
    negate: bool = False


def _needs(c: Condition) -> frozenset[str]:
    if isinstance(c, (AllOf, AnyOf)):
        return frozenset().union(*(_needs(p) for p in c.parts))
    return c.needs


def _uses_tags(c: Condition) -> bool:
    if isinstance(c, (AllOf, AnyOf)):
        return any(_uses_tags(p) for p in c.parts)
    return isinstance(c, Tagged)


def _base_dependent(c: Condition) -> bool:
    if isinstance(c, (AllOf, AnyOf)):
        return any(_base_dependent(p) for p in c.parts)
    return c.base_dependent


# --------------------------------------------------------------------------
# Actions and statements

ADD, REMOVE, CLEAR, STOP, SET = 'add', 'remove', 'clear', 'stop', 'set'
SELF, CONTENTS, BOTH = 'self', 'contents', 'both'


@dataclass(frozen=True)
class Action:
    """What to do to the targets of each matched path.

    *target* is a path relative to the matched path (``.`` the path itself,
    ``..`` its folder, ``../build``, ``sub/dir``). *scope* picks the target
    itself, everything inside it, or both. ``stop`` keeps all later
    statements from matching or touching its targets. ``set`` gives field
    *field* the value of *value*, evaluated for the matched path (so a
    folder's contents can all get a value computed from the folder)."""

    op: str
    tags: tuple[str, ...] = ()
    target: str = '.'
    scope: str = SELF
    field: str = ''
    value: E.Expr | None = None


def _new_uid() -> str:
    return uuid.uuid4().hex[:12]


@dataclass(eq=False)
class Rule:
    conditions: list[Condition] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    children: list['Statement'] = field(default_factory=list)
    kinds: str = 'any'           # any | file | dir
    match: str = 'all'           # all | any (how conditions combine)
    enabled: bool = True
    note: str = ''
    uid: str = field(default_factory=_new_uid)


@dataclass(eq=False)
class Group:
    children: list['Statement'] = field(default_factory=list)
    enabled: bool = True
    note: str = ''
    uid: str = field(default_factory=_new_uid)


@dataclass(eq=False)
class If:
    cond: E.Expr = field(default_factory=lambda: E.Hole('bool'))
    children: list['Statement'] = field(default_factory=list)
    else_children: list['Statement'] = field(default_factory=list)
    has_else: bool = False
    enabled: bool = True
    note: str = ''
    uid: str = field(default_factory=_new_uid)


Statement = Union[Rule, Group, If]


def blocks(s: Statement) -> list[list[Statement]]:
    """The statement lists inside *s*: one, or two for an If with else."""
    if isinstance(s, If):
        return [s.children, s.else_children]
    return [s.children]


def walk(stmts: Iterable[Statement], depth: int = 0):
    """Yield (statement, depth, parent list) depth-first, in program order."""
    for s in stmts:
        yield s, depth, stmts
        for b in blocks(s):
            yield from walk(b, depth + 1)


def assigned_fields(stmts: Iterable[Statement]) -> set[str]:
    """Every field a Set action anywhere in the program assigns."""
    return {a.field for s, _d, _p in walk(stmts) if isinstance(s, Rule)
            for a in s.actions if a.op == SET and a.field}


def mentioned_tags(stmts: Iterable[Statement]) -> list[str]:
    """Every tag any statement adds, removes or tests, in first-mention order."""
    seen: dict[str, None] = {}

    def cond(c):
        if isinstance(c, Tagged):
            seen.update(dict.fromkeys(c.tags))
        elif isinstance(c, ExprCondition):
            seen.update(dict.fromkeys(sorted(E.tags_used(c.expr))))
        elif isinstance(c, (AllOf, AnyOf)):
            for p in c.parts:
                cond(p)

    for s, _d, _p in walk(stmts):
        if isinstance(s, If):
            seen.update(dict.fromkeys(sorted(E.tags_used(s.cond))))
        if isinstance(s, Rule):
            for c in s.conditions:
                cond(c)
            for a in s.actions:
                seen.update(dict.fromkeys(a.tags))
    return list(seen)


def resolve(path: str, rel: str) -> str | None:
    """*rel* relative to *path*. '' is the scanned root; None if *rel*
    climbs above it."""
    if rel in ('', '.'):
        return path
    if rel.startswith('/'):
        joined = rel
    else:
        joined = (path or '') + '/' + rel
    norm = posixpath.normpath('/' + joined.lstrip('/'))
    # normpath clamps '/..' to '/', so detect climbing above the root ourselves.
    depth = 0
    for part in joined.split('/'):
        if part == '..':
            depth -= 1
            if depth < 0:
                return None
        elif part not in ('', '.'):
            depth += 1
    return '' if norm == '/' else norm


# --------------------------------------------------------------------------
# Evaluation


@dataclass
class Effect:
    """What one statement did in one evaluation."""

    matched: frozenset[str]
    affected: frozenset[str]
    added: dict[str, frozenset[str]]
    removed: dict[str, frozenset[str]]
    pending: frozenset[str]
    assigned: dict[str, frozenset[str]] = field(default_factory=dict)  # field -> paths set

    @property
    def n_added(self) -> int:
        return sum(len(v) for v in self.added.values())

    @property
    def n_removed(self) -> int:
        return sum(len(v) for v in self.removed.values())


@dataclass
class Evaluation:
    tags: dict[str, frozenset[str]]
    untagged: frozenset[str]
    effects: dict[str, Effect]                 # by statement uid
    stopped: frozenset[str] = frozenset()
    #: field key -> path -> (value, statement uid, label), as set by rules
    fields: dict[str, dict[str, tuple]] = field(default_factory=dict)
    #: (facts needed, paths waiting on them), for the background scheduler.
    pending: list[tuple[frozenset[str], frozenset[str]]] = field(default_factory=list)


@dataclass
class TagDiff:
    added: frozenset[str]
    removed: frozenset[str]


def diff(old: Evaluation | None, new: Evaluation) -> dict[str, TagDiff]:
    """Per-tag membership changes from *old* to *new*. Unchanged tags are omitted."""
    old_tags = old.tags if old else {}
    out = {}
    for name in old_tags.keys() | new.tags.keys():
        a = old_tags.get(name, frozenset())
        b = new.tags.get(name, frozenset())
        if a != b:
            out[name] = TagDiff(added=b - a, removed=a - b)
    return out


class _Scope:
    """Paths a statement runs over, each with the base its relative paths
    start at. ``bases is None`` means the top level: base '' for all."""

    __slots__ = ('paths', 'bases')

    def __init__(self, paths: frozenset[str], bases: dict[str, str] | None):
        self.paths = paths
        self.bases = bases

    def sub(self, path: str) -> str:
        if self.bases is None:
            return path
        return path[len(self.bases[path]):] or '/'


class Evaluator:
    """Evaluates programs over a fixed universe of paths, memoizing the
    path-only parts of conditions.

    Call ``refresh`` after new facts arrive, so conditions that need them
    re-match the changed paths."""

    def __init__(self, paths: Iterable[str], facts: Facts | None = None):
        paths = set(paths)
        # Folders are known from the structure; an index that lists only
        # files still gets its folders.
        dirs = set()
        for p in paths:
            i = p.rfind('/')
            while i > 0:
                d = p[:i]
                if d in dirs:
                    break
                dirs.add(d)
                i = p.rfind('/', 0, i)
        paths |= dirs
        self.sorted: tuple[str, ...] = tuple(sorted(paths))
        self.paths: tuple[str, ...] = self.sorted
        self.universe = frozenset(self.sorted)
        self.facts: Facts = facts or NoFacts()
        self.dirs = frozenset(dirs)
        self.ctx = Ctx(self.dirs, self.facts)
        # condition -> (yes, pending) over the whole universe at the top level
        self._cache: dict[Condition, tuple[frozenset[str], frozenset[str]]] = {}
        # Held while facts change and while evaluating, so the two never interleave.
        self.lock = threading.RLock()

    # -- facts -----------------------------------------------------------

    def invalidate(self, facts: Iterable[str] | None = None):
        if facts is None:
            self._cache.clear()
            return
        facts = frozenset(facts)
        self._cache = {c: v for c, v in self._cache.items() if not (facts & _needs(c))}

    def refresh(self, facts: Iterable[str], paths: Iterable[str]):
        """Facts changed for *paths* only: re-test just those paths in every
        memoized condition that depends on *facts*."""
        facts = frozenset(facts)
        paths = [p for p in paths if p in self.universe]
        if not facts or not paths:
            return
        for c, (yes, pending) in list(self._cache.items()):
            if not (facts & _needs(c)):
                continue
            yes, pending = set(yes), set(pending)
            for p in paths:
                r = self._test(c, p, p)
                yes.discard(p)
                pending.discard(p)
                if r:
                    yes.add(p)
                elif r is None:
                    pending.add(p)
            self._cache[c] = (frozenset(yes), frozenset(pending))

    # -- structure -------------------------------------------------------

    def _range(self, d: str) -> tuple[int, int]:
        """Index range of everything strictly inside folder *d* ('' = root)."""
        if d == '':
            return 0, len(self.sorted)
        lo = bisect.bisect_left(self.sorted, d + '/')
        hi = bisect.bisect_left(self.sorted, d + '0')  # '0' sorts right after '/'
        return lo, hi

    def contents(self, folders: Iterable[str]) -> set[str]:
        out: set[str] = set()
        last_hi = -1
        for d in sorted(set(folders)):
            lo, hi = self._range(d)
            if hi <= last_hi:
                continue  # inside a folder already taken
            out.update(self.sorted[max(lo, last_hi):hi])
            last_hi = max(last_hi, hi)
        return out

    # -- conditions ------------------------------------------------------

    def _test(self, c: Condition, path: str, sub: str) -> bool | None:
        if isinstance(c, (AllOf, AnyOf)):
            raise TypeError('composites are evaluated as sets')
        r = c.test(path, sub, self.ctx)
        return r if r is None or not c.negate else not r

    def _select(self, c: Condition, scope: _Scope, tags: dict[str, set[str]]
                ) -> tuple[set[str] | frozenset[str], set[str] | frozenset[str]]:
        """(paths in *scope* meeting *c*, paths whose outcome waits on facts)."""
        paths = scope.paths
        if isinstance(c, Tagged):
            sets = [tags.get(t) or set() for t in c.tags]
            hit: set[str] = set()
            if sets and c.mode == 'all':
                hit = set.intersection(*(set(x) for x in sets)) & paths
            else:
                for x in sets:
                    hit |= x & paths
            return (paths - hit if c.negate else hit), frozenset()
        if isinstance(c, (AllOf, AnyOf)):
            yes, pend = _combine([self._select(p, scope, tags) for p in c.parts],
                                 isinstance(c, AllOf), paths)
            return (paths - yes - pend if c.negate else yes), pend
        if self._stateful(c):
            yes, pend = set(), set()
            for p in paths:
                r = self._test(c, p, scope.sub(p))
                if r:
                    yes.add(p)
                elif r is None:
                    pend.add(p)
            return yes, pend
        if scope.bases is None or not c.base_dependent:
            hit = self._cache.get(c)
            if hit is None:
                yes, pend = [], []
                for p in self.sorted:
                    r = self._test(c, p, p)
                    if r:
                        yes.append(p)
                    elif r is None:
                        pend.append(p)
                hit = self._cache[c] = (frozenset(yes), frozenset(pend))
            yes, pend = hit
            if paths is not self.universe:
                yes, pend = yes & paths, pend & paths
            return yes, pend
        yes, pend = set(), set()
        for p in paths:
            r = self._test(c, p, scope.sub(p))
            if r:
                yes.add(p)
            elif r is None:
                pend.add(p)
        return yes, pend

    _assigned_now: frozenset[str] = frozenset()

    def _stateful(self, c: Condition) -> bool:
        """Depends on what statements above did (fields they set, tags),
        so it can't be memoized across evaluations."""
        if isinstance(c, FieldMatch):
            return c.field in self._assigned_now or c.field.startswith('var.')
        if isinstance(c, ExprCondition):
            used = E.fields_used(c.expr)
            return bool(E.tags_used(c.expr) or used & self._assigned_now
                        or any(k.startswith('var.') for k in used))
        return False

    def _match(self, rule: Rule, scope: _Scope, tags) -> tuple[frozenset[str], frozenset[str]]:
        conds = list(rule.conditions)
        if conds:
            yes, pend = _combine([self._select(c, scope, tags) for c in conds],
                                 rule.match != 'any', scope.paths)
        else:
            yes, pend = scope.paths, frozenset()
        if rule.kinds in ('file', 'dir'):
            k, _ = self._select(KindIs(rule.kinds), scope, tags)
            yes, pend = yes & k, pend & k
        return frozenset(yes), frozenset(pend)

    # -- statements ------------------------------------------------------

    def _child_scope(self, matched: frozenset[str], live: frozenset[str]) -> _Scope:
        """A matched folder and its contents, based at that folder; a matched
        file alone, based at its folder. Nested matches use the outermost."""
        bases: dict[str, str] = {}
        last_hi = -1
        for p in sorted(matched):
            i = bisect.bisect_left(self.sorted, p)
            if i < last_hi:
                continue  # inside an outer matched folder
            if self.ctx.is_dir(p):
                bases[p] = p
                lo, hi = self._range(p)
                for q in self.sorted[lo:hi]:
                    bases[q] = p
                last_hi = max(last_hi, hi)
            else:
                bases[p] = p[:p.rfind('/')]
        bases = {p: b for p, b in bases.items() if p in live}
        return _Scope(frozenset(bases), bases)

    def _targets(self, matched: frozenset[str], action: Action, live: frozenset[str]) -> set[str]:
        if action.target in ('', '.'):
            roots = set(matched)
        else:
            roots = {r for r in (resolve(m, action.target) for m in matched) if r is not None}
        out: set[str] = set()
        if action.scope in (SELF, BOTH):
            out |= roots & live
        if action.scope in (CONTENTS, BOTH):
            out |= self.contents(roots) & live
        return out

    def evaluate(self, program: Iterable[Statement]) -> Evaluation:
        with self.lock:
            return self._evaluate(list(program))

    def _evaluate(self, program: list[Statement]) -> Evaluation:
        tags: dict[str, set[str]] = {}
        effects: dict[str, Effect] = {}
        pending: dict[frozenset[str], set[str]] = {}
        state = {'stopped': set(), 'live': self.universe}
        ctx = self.ctx
        ctx.tags, ctx.assigned = tags, {}
        self._assigned_now = frozenset(assigned_fields(program))

        def subscope(scope: _Scope, paths) -> _Scope:
            paths = frozenset(paths)
            if scope.bases is None:
                return _Scope(paths, None)
            return _Scope(paths, {p: scope.bases[p] for p in paths})

        def run(stmts, scope: _Scope):
            for s in stmts:
                if not s.enabled:
                    continue
                if state['stopped']:
                    scope = _Scope(scope.paths - state['stopped'], scope.bases)
                if isinstance(s, Group):
                    run(s.children, scope)
                    continue
                if isinstance(s, If):
                    cond = ExprCondition(s.cond)
                    yes, pend = self._select(cond, scope, tags)
                    yes, pend = frozenset(yes), frozenset(pend)
                    if pend and cond.needs - {'kind'}:
                        pending.setdefault(cond.needs, set()).update(pend)
                    effects[s.uid] = Effect(yes, frozenset(), {}, {}, pend)
                    if s.children and yes:
                        run(s.children, subscope(scope, yes))
                    if s.has_else and s.else_children:
                        no = scope.paths - yes - pend
                        if no:
                            run(s.else_children, subscope(scope, no))
                    continue
                matched, pend = self._match(s, scope, tags)
                if pend:
                    for c in s.conditions:
                        needs = _needs(c)
                        if needs - {'kind'}:
                            pending.setdefault(needs, set()).update(pend)
                added: dict[str, set[str]] = {}
                removed: dict[str, set[str]] = {}
                assigned: dict[str, set[str]] = {}
                affected: set[str] = set()
                stop_now: set[str] = set()
                live = state['live']
                for a in s.actions:
                    if a.op == SET:
                        waiting = self._set_field(s, a, matched, live, affected, assigned)
                        if waiting:
                            pend = pend | waiting
                            needs = frozenset().union(*(field_needs(k) for k in E.fields_used(a.value)))
                            if needs - {'kind'}:
                                pending.setdefault(needs, set()).update(waiting)
                        continue
                    targets = self._targets(matched, a, live) if matched else set()
                    affected |= targets
                    if a.op == ADD:
                        for t in a.tags:
                            cur = tags.setdefault(t, set())
                            new = targets - cur
                            if new:
                                cur |= new
                                added.setdefault(t, set()).update(new)
                    elif a.op in (REMOVE, CLEAR):
                        for t in (a.tags if a.op == REMOVE else list(tags)):
                            cur = tags.get(t)
                            if cur:
                                gone = cur & targets
                                if gone:
                                    cur -= gone
                                    removed.setdefault(t, set()).update(gone)
                    elif a.op == STOP:
                        stop_now |= targets
                if s.children and matched:
                    run(s.children, self._child_scope(matched, state['live']))
                if stop_now:
                    state['stopped'] |= stop_now
                    state['live'] = state['live'] - stop_now
                effects[s.uid] = Effect(matched, frozenset(affected),
                                        {k: frozenset(v) for k, v in added.items()},
                                        {k: frozenset(v) for k, v in removed.items()}, frozenset(pend),
                                        {k: frozenset(v) for k, v in assigned.items()})

        try:
            run(program, _Scope(self.universe, None))
        finally:
            fields, ctx.tags, ctx.assigned = ctx.assigned, {}, {}
            self._assigned_now = frozenset()
        frozen = {k: frozenset(v) for k, v in tags.items()}
        tagged = frozenset().union(*frozen.values()) if frozen else frozenset()
        return Evaluation(frozen, self.universe - tagged, effects, frozenset(state['stopped']), fields,
                          [(k, frozenset(v)) for k, v in pending.items()])

    def _set_field(self, rule: Rule, a: Action, matched, live, affected, assigned) -> set[str]:
        """Apply a Set action; return the matched paths whose value is pending."""
        if not a.field or a.value is None or not matched:
            return set()
        ctx = self.ctx
        store = ctx.assigned.setdefault(a.field, {})
        label = rule.note or 'rule'
        done = assigned.setdefault(a.field, set())
        simple = a.target in ('', '.') and a.scope == SELF
        waiting = set()
        for m in matched:
            v = E.evaluate(a.value, ctx.env(m))
            if v is E.PENDING:
                waiting.add(m)
                continue
            targets = ({m} & live) if simple else self._targets(frozenset((m,)), a, live)
            for t in targets:
                if v is MISSING:
                    store.pop(t, None)
                else:
                    store[t] = (v, rule.uid, label)
            affected |= targets
            done |= targets
        return waiting


def _combine(results, conj: bool, paths):
    """Combine per-condition (yes, pending) with AND or OR, three-valued.
    Every result is already within *paths*."""
    if not results:
        return paths, frozenset()
    if conj:
        # Smallest first keeps the intersections cheap.
        results = sorted(results, key=lambda r: len(r[0]) + len(r[1]))
        y0, p0 = results[0]
        yes, maybe = set(y0), set(y0) | p0
        for y, p in results[1:]:
            yes &= y
            maybe &= (y | p) if p else y
        return yes, maybe - yes
    yes, maybe = set(), set()
    for y, p in results:
        yes |= y
        maybe |= p
    return yes, maybe - yes


# --------------------------------------------------------------------------
# Tree edits, by statement uid. *where* is 'before' or 'after' the target,
# 'into' (first child) or 'end' (last child).


def find(stmts: list[Statement], uid: str) -> tuple[list[Statement], int] | None:
    for i, s in enumerate(stmts):
        if s.uid == uid:
            return stmts, i
        for b in blocks(s):
            hit = find(b, uid)
            if hit:
                return hit
    return None


def get(stmts: list[Statement], uid: str) -> Statement | None:
    hit = find(stmts, uid)
    return hit[0][hit[1]] if hit else None


def parent_of(stmts: list[Statement], uid: str) -> Statement | None:
    for s in stmts:
        for b in blocks(s):
            if any(c.uid == uid for c in b):
                return s
            hit = parent_of(b, uid)
            if hit:
                return hit
    return None


def remove(stmts: list[Statement], uid: str) -> Statement | None:
    hit = find(stmts, uid)
    if not hit:
        return None
    lst, i = hit
    return lst.pop(i)


def insert(stmts: list[Statement], stmt: Statement, target: str | None, where: str = 'after') -> bool:
    """Insert *stmt* relative to the statement *target* (None: at the end
    of the top level). *where*: before, after, into (first child), end
    (last child), else (first in an If's else branch), end-else."""
    if target is None:
        stmts.append(stmt)
        return True
    hit = find(stmts, target)
    if not hit:
        return False
    lst, i = hit
    t = lst[i]
    if where == 'before':
        lst.insert(i, stmt)
    elif where == 'after':
        lst.insert(i + 1, stmt)
    elif where == 'into':
        t.children.insert(0, stmt)
    elif where == 'end':
        t.children.append(stmt)
    elif where in ('else', 'end-else') and isinstance(t, If):
        t.has_else = True
        if where == 'else':
            t.else_children.insert(0, stmt)
        else:
            t.else_children.append(stmt)
    else:
        raise ValueError(where)
    return True


def move(stmts: list[Statement], uid: str, target: str | None, where: str) -> bool:
    """Move statement *uid* next to or into *target*. Refuses to move a
    statement into itself or its own subrules."""
    if uid == target:
        return False
    s = get(stmts, uid)
    if s is None or (target is not None and any(get(b, target) is not None for b in blocks(s))):
        return False
    remove(stmts, uid)
    if not insert(stmts, s, target, where):
        stmts.append(s)
    return True

# SPDX-License-Identifier: GPL-3.0-or-later
"""Expressions: values computed per file from fields, tags and functions.

Expressions are small frozen trees, built in the UI by picking tokens (no
text syntax to parse). They are evaluated for one path at a time:

* ``Lit``: a literal text, number or true/false.
* ``Field``: a field (``audio.artist``, ``file.name``, ``var.dest``). Rules
  can set fields with a Set action; such values take precedence over what
  extractors read from the file.
* ``TagRef``: true if the path has the tag (as of this point in the program).
* ``Call``: a function from :data:`FUNCTIONS`.
* ``Op``: ``and or not == != < <= > >= + - * /`` and ``~`` (join as text).
* ``Template``: text with fields in it, e.g. ``Music/{audio.artist}``.
* ``Var``: a value from the context the expression runs in (see
  :data:`VARS`): ``this`` is the file or folder being evaluated; an
  inheritance condition also sees ``direction``, ``depth``, ``from[n]``
  (the nodes the value passed through, nearest first, so ``from[0]`` is
  the immediate parent or child and ``from[-1]`` the origin) and
  ``origin``.
* ``At``: evaluate an expression at another file or folder, e.g.
  ``audio.album of parent(this)`` or ``tagged #repo of origin``. Inside it,
  ``this`` is that other node.
* ``Hole``: an empty slot the user hasn't filled in yet.

Paths are index paths such as ``/home/a/x.txt``; the scanned root is ``""``.

Results are a value, :data:`MISSING` (the field isn't set, or a function
had nothing to work on), or :data:`PENDING` (a fact the value depends on
isn't known yet; the background workers will provide it). ``and``/``or``
short-circuit around pending values, so ``false and <pending>`` is false.

Text compares case-insensitively. Dates are ISO text (``2015-06-30``),
compared so that ``< 2015`` means before 2015 and ``== 2015`` means within
it, as in metadata conditions.
"""

from __future__ import annotations

import datetime
import math
import posixpath
import re
from dataclasses import dataclass
from typing import Callable

class _Missing:
    def __repr__(self):
        return 'MISSING'

    def __bool__(self):
        return False


#: A known absence: the field isn't set. Shared with :mod:`program`.
MISSING = _Missing()


class _Pending:
    def __repr__(self):
        return 'PENDING'

    def __bool__(self):
        return False


PENDING = _Pending()

TYPES = ('any', 'text', 'number', 'bool', 'date', 'list', 'field')


# --------------------------------------------------------------------------
# Nodes


class Expr:
    pass


@dataclass(frozen=True)
class Hole(Expr):
    want: str = 'any'


@dataclass(frozen=True)
class Lit(Expr):
    value: object  # str | int | float | bool


@dataclass(frozen=True)
class Field(Expr):
    key: str


@dataclass(frozen=True)
class TagRef(Expr):
    tag: str


@dataclass(frozen=True)
class Call(Expr):
    fn: str
    args: tuple[Expr, ...] = ()


@dataclass(frozen=True)
class Op(Expr):
    op: str
    args: tuple[Expr, ...] = ()


@dataclass(frozen=True)
class Template(Expr):
    parts: tuple[object, ...] = ()  # str or Expr


@dataclass(frozen=True)
class Var(Expr):
    name: str
    index: int | None = None     # for list values: from[0], from[-1]


@dataclass(frozen=True)
class At(Expr):
    node: Expr
    body: Expr

    @property
    def args(self):
        return (self.body, self.node)


#: Context values: name -> (type, label, doc, inheritance only)
VARS = {
    'this': ('text', 'this', 'The file or folder this is evaluated for', False),
    'direction': ('text', 'direction', 'Which way the value is passing: “down” or “up”', True),
    'depth': ('number', 'depth', 'How many levels the value has passed from its origin', True),
    'from': ('list', 'from', 'The nodes the value passed through, nearest first; the last is the origin', True),
    'origin': ('text', 'origin', 'Where the inherited value started', True),
}


def var_type(v: 'Var') -> str:
    t = VARS.get(v.name, ('any',))[0]
    return 'text' if (v.name == 'from' and v.index is not None) else t


def var_label(v: 'Var') -> str:
    if v.index is None:
        return v.name
    return f'{v.name}[{v.index}]'


def children(e: Expr) -> tuple[Expr, ...]:
    if isinstance(e, (Call, Op, At)):
        return e.args
    if isinstance(e, Template):
        return tuple(p for p in e.parts if isinstance(p, Expr))
    return ()


def walk(e: Expr):
    yield e
    for c in children(e):
        yield from walk(c)


def fields_used(e: Expr) -> set[str]:
    out = set()
    for n in walk(e):
        if isinstance(n, Field):
            out.add(n.key)
        elif isinstance(n, Call) and FUNCTIONS.get(n.fn) and FUNCTIONS[n.fn].takes_field:
            pass  # its Field argument is already walked
    return out


def tags_used(e: Expr) -> set[str]:
    return {n.tag for n in walk(e) if isinstance(n, TagRef)}


def has_holes(e: Expr) -> bool:
    return any(isinstance(n, Hole) for n in walk(e))


def uses_context(e: Expr) -> bool:
    """Whether *e* looks at other nodes or context values, so its result
    for a path can't be cached on that path's facts alone."""
    return any(isinstance(n, (Var, At)) for n in walk(e))


# --------------------------------------------------------------------------
# Functions


@dataclass(frozen=True)
class Func:
    name: str
    params: tuple[tuple[str, str], ...]   # (name, type)
    returns: str
    category: str
    doc: str
    impl: Callable
    takes_field: bool = False   # gets the field key ('#tag' for a tag) and the env, not a value
    lazy: bool = False          # gets unevaluated args and the env


FUNCTIONS: dict[str, Func] = {}


def function(name, params, returns, category, doc, *, takes_field=False, lazy=False):
    def deco(fn):
        FUNCTIONS[name] = Func(name, tuple(params), returns, category, doc, fn, takes_field, lazy)
        return fn
    return deco


def _text(v) -> str:
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (list, tuple)):
        return ', '.join(_text(x) for x in v)
    return str(v)


def _num(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return v
    try:
        f = float(str(v).strip())
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return MISSING


def _date(v) -> str | None:
    t = _text(v).strip()
    m = re.match(r'^(\d{4})(?:[-:/](\d{1,2})(?:[-:/](\d{1,2}))?)?(.*)$', t)
    if not m:
        return None
    y, mo, d, rest = m.groups()
    out = y
    if mo:
        out += f'-{int(mo):02d}'
        if d:
            out += f'-{int(d):02d}'
    return out + (rest if rest and rest[0] in ' T' else '')


# Text
function('lower', [('text', 'text')], 'text', 'Text', 'Lowercase')(lambda s: _text(s).lower())
function('upper', [('text', 'text')], 'text', 'Text', 'Uppercase')(lambda s: _text(s).upper())
function('title', [('text', 'text')], 'text', 'Text', 'Title Case')(lambda s: _text(s).title())
function('trim', [('text', 'text')], 'text', 'Text', 'Strip surrounding spaces')(lambda s: _text(s).strip())
function('length', [('text', 'text')], 'number', 'Text', 'Number of characters')(lambda s: len(_text(s)))
function('replace', [('text', 'text'), ('find', 'text'), ('with', 'text')], 'text', 'Text',
         'Replace every occurrence')(lambda s, a, b: _text(s).replace(_text(a), _text(b)))
function('contains', [('text', 'text'), ('part', 'text')], 'bool', 'Text',
         'Contains (ignoring case)')(lambda s, p: _text(p).casefold() in _text(s).casefold())
function('starts_with', [('text', 'text'), ('start', 'text')], 'bool', 'Text',
         'Starts with (ignoring case)')(lambda s, p: _text(s).casefold().startswith(_text(p).casefold()))
function('ends_with', [('text', 'text'), ('end', 'text')], 'bool', 'Text',
         'Ends with (ignoring case)')(lambda s, p: _text(s).casefold().endswith(_text(p).casefold()))


@function('matches', [('text', 'text'), ('glob', 'text')], 'bool', 'Text', 'Matches a glob (ignoring case)')
def _matches(s, g):
    from .program import glob_to_regex
    return re.fullmatch(glob_to_regex(_text(g).casefold()), _text(s).casefold()) is not None


@function('regex_find', [('text', 'text'), ('regex', 'text'), ('group', 'number')], 'text', 'Text',
          'The first match of a regex (or one of its groups)')
def _regex_find(s, rx, group):
    m = re.search(_text(rx), _text(s))
    if not m:
        return MISSING
    g = _num(group)
    try:
        v = m.group(int(g) if g is not MISSING else 0)
    except IndexError:
        return MISSING
    return MISSING if v is None else v


function('regex_replace', [('text', 'text'), ('regex', 'text'), ('with', 'text')], 'text', 'Text',
         'Replace regex matches (\\1 refers to groups)')(
    lambda s, rx, w: re.sub(_text(rx), _text(w), _text(s)))


@function('safe_name', [('text', 'text')], 'text', 'Text',
          'Make text safe as a file name: no slashes or control characters')
def _safe_name(s):
    t = re.sub(r'[\x00-\x1f/\\:*?"<>|]+', '_', _text(s)).strip(' .')
    return t or '_'


@function('pad', [('number', 'number'), ('width', 'number')], 'text', 'Text',
          'A number with leading zeros, e.g. pad(3, 2) is 03')
def _pad(n, w):
    n, w = _num(n), _num(w)
    if n is MISSING or w is MISSING:
        return MISSING
    return str(int(n)).zfill(int(w))


@function('substring', [('text', 'text'), ('start', 'number'), ('length', 'number')], 'text', 'Text',
          'Part of the text, counting from 0')
def _substring(s, a, n):
    a, n = _num(a), _num(n)
    if a is MISSING or n is MISSING:
        return MISSING
    return _text(s)[int(a):int(a) + int(n)]


# Numbers
for _name, _fn, _doc in (('round', round, 'Round to a whole number'), ('floor', math.floor, 'Round down'),
                         ('ceil', math.ceil, 'Round up'), ('abs', abs, 'Absolute value')):
    function(_name, [('number', 'number')], 'number', 'Number', _doc)(
        lambda x, _f=_fn: MISSING if _num(x) is MISSING else _f(_num(x)))
function('min', [('a', 'number'), ('b', 'number')], 'number', 'Number', 'The smaller')(
    lambda a, b: MISSING if MISSING in (_num(a), _num(b)) else min(_num(a), _num(b)))
function('max', [('a', 'number'), ('b', 'number')], 'number', 'Number', 'The larger')(
    lambda a, b: MISSING if MISSING in (_num(a), _num(b)) else max(_num(a), _num(b)))
function('number', [('value', 'any')], 'number', 'Number', 'Read a number from text')(_num)


# Dates
def _part(v, i, n):
    d = _date(v)
    if not d or len(d) < i + n:
        return MISSING
    return int(d[i:i + n])


function('year', [('date', 'date')], 'number', 'Date', 'The year')(lambda d: _part(d, 0, 4))
function('month', [('date', 'date')], 'number', 'Date', 'The month, 1–12')(lambda d: _part(d, 5, 2))
function('day', [('date', 'date')], 'number', 'Date', 'The day of the month')(lambda d: _part(d, 8, 2))
function('date', [('text', 'text')], 'date', 'Date', 'Read a date from text such as 2015:06:30')(
    lambda t: _date(t) or MISSING)


@function('format_date', [('date', 'date'), ('format', 'text')], 'text', 'Date',
          'Format a date, e.g. %Y-%m or %B %Y')
def _format_date(d, fmt):
    t = _date(d)
    if not t:
        return MISSING
    parts = [int(x) for x in re.findall(r'\d+', t)[:6]]
    parts += [1] * (3 - min(len(parts), 3))
    try:
        return datetime.datetime(*parts[:6]).strftime(_text(fmt))
    except ValueError:
        return MISSING


# Paths ("/home/a/x.txt" style, as file.path gives them)
function('basename', [('path', 'text')], 'text', 'Path', 'The last part of a path')(
    lambda p: posixpath.basename(_text(p).rstrip('/')))
function('stem', [('path', 'text')], 'text', 'Path', 'The name without its extension')(
    lambda p: posixpath.splitext(posixpath.basename(_text(p)))[0])
function('extension', [('path', 'text')], 'text', 'Path', 'The extension, without the dot')(
    lambda p: posixpath.splitext(_text(p))[1].lstrip('.') or MISSING)
function('parent', [('path', 'text')], 'text', 'Path', 'The folder a path is in')(
    lambda p: posixpath.dirname(_text(p).rstrip('/')))
function('join_path', [('a', 'text'), ('b', 'text')], 'text', 'Path', 'Join two paths with a slash')(
    lambda a, b: posixpath.join(_text(a), _text(b).lstrip('/')))
function('depth', [('path', 'text')], 'number', 'Path', 'How many folders deep a path is')(
    lambda p: len([x for x in _text(p).split('/') if x]))


@function('common_path', [('a', 'text'), ('b', 'text')], 'text', 'Path', 'The deepest folder both are in')
def _common(a, b):
    try:
        return posixpath.commonpath(['/' + _text(a).lstrip('/'), '/' + _text(b).lstrip('/')])
    except ValueError:
        return MISSING


@function('relative_path', [('path', 'text'), ('from', 'text')], 'text', 'Path',
          'The path as seen from another folder, e.g. ../x')
def _rel(p, base):
    return posixpath.relpath('/' + _text(p).lstrip('/'), '/' + _text(base).lstrip('/'))


# Lists
function('count', [('list', 'list')], 'number', 'List', 'Number of items')(
    lambda v: 0 if v is MISSING else len(v) if isinstance(v, (list, tuple)) else 1)
function('first', [('list', 'list')], 'any', 'List', 'The first item')(
    lambda v: (v[0] if v else MISSING) if isinstance(v, (list, tuple)) else v)
function('join', [('list', 'list'), ('separator', 'text')], 'text', 'List', 'Items joined into text')(
    lambda v, sep: _text(sep).join(_text(x) for x in v) if isinstance(v, (list, tuple)) else _text(v))
function('includes', [('list', 'list'), ('item', 'any')], 'bool', 'List', 'Whether an item is in it')(
    lambda v, x: any(_equal(i, x) for i in (v if isinstance(v, (list, tuple)) else [v])))


# Logic (lazy: they handle missing and pending values themselves)
@function('if', [('condition', 'bool'), ('then', 'any'), ('else', 'any')], 'any', 'Logic',
          'One value or the other', lazy=True)
def _if(args, env):
    c = evaluate(args[0], env)
    if c is PENDING:
        return PENDING
    return evaluate(args[1] if _truthy(c) else args[2], env)


@function('default', [('value', 'any'), ('otherwise', 'any')], 'any', 'Logic',
          'The value, or a fallback if it is not set', lazy=True)
def _default(args, env):
    v = evaluate(args[0], env)
    return evaluate(args[1], env) if v is MISSING else v


# Fields and their provenance (take a field, not its value)
@function('is_set', [('field', 'field')], 'bool', 'Field', 'Whether the field has a value', takes_field=True)
def _is_set(key, env):
    v = env.field(key)
    return v if v is PENDING else v is not MISSING


@function('source', [('field', 'field')], 'text', 'Field',
          'Where the value came from: an extractor, a rule, or the file system', takes_field=True)
def _source(key, env):
    return env.provenance(key)[0]


@function('backing', [('field', 'field')], 'text', 'Field',
          '“file” if read from the file, “rule” if set by a rule, “write” if a rule set a field '
          'that would be written back to the file, “none” if unset', takes_field=True)
def _backing(key, env):
    return env.provenance(key)[1]


@function('writable', [('field', 'field')], 'bool', 'Field',
          'Whether this field could be written back to this file', takes_field=True)
def _writable(key, env):
    return env.provenance(key)[2]


@function('inherited', [('field', 'field')], 'bool', 'Field',
          'Whether the value (or tag) comes from another file or folder', takes_field=True)
def _inherited(key, env):
    return env.provenance(key)[3]


@function('origin', [('field', 'field')], 'any', 'Field',
          'Where the value (or tag) came from: this path, or the folder or file it was '
          'inherited from (a list if several)', takes_field=True)
def _origin(key, env):
    return env.origin(key)


@function('inheritable', [('field', 'field')], 'bool', 'Field',
          'Whether a rule set the value (or tag) here to be passed on to other files', takes_field=True)
def _inheritable(key, env):
    return env.inheritable(key)


@function('item', [('list', 'list'), ('index', 'number')], 'any', 'List',
          'The item at a position: 0 is the first, -1 the last')
def _item(v, i):
    i = _num(i)
    if i is MISSING:
        return MISSING
    seq = v if isinstance(v, (list, tuple)) else [v]
    try:
        return seq[int(i)]
    except IndexError:
        return MISSING


@function('type_of', [('value', 'any')], 'text', 'Field', 'text, number, bool, list or none')
def _type_of(v):
    return type_name(v)


def type_name(v) -> str:
    if v is MISSING:
        return 'none'
    if isinstance(v, bool):
        return 'bool'
    if isinstance(v, (int, float)):
        return 'number'
    if isinstance(v, (list, tuple)):
        return 'list'
    return 'text'


# --------------------------------------------------------------------------
# Operators

OPS = {
    'and': ('bool', ('bool', 'bool'), 'and'), 'or': ('bool', ('bool', 'bool'), 'or'),
    'not': ('bool', ('bool',), 'not'),
    '==': ('bool', ('any', 'any'), '='), '!=': ('bool', ('any', 'any'), '≠'),
    '<': ('bool', ('any', 'any'), '<'), '<=': ('bool', ('any', 'any'), '≤'),
    '>': ('bool', ('any', 'any'), '>'), '>=': ('bool', ('any', 'any'), '≥'),
    '+': ('number', ('number', 'number'), '+'), '-': ('number', ('number', 'number'), '−'),
    '*': ('number', ('number', 'number'), '×'), '/': ('number', ('number', 'number'), '÷'),
    '~': ('text', ('any', 'any'), '&'),
}


def _truthy(v) -> bool:
    if v is MISSING or v is PENDING:
        return False
    if isinstance(v, str):
        return v.strip().casefold() not in ('', 'false', 'no', '0')
    return bool(v)


def _equal(a, b) -> bool:
    if isinstance(a, (list, tuple)):
        return any(_equal(x, b) for x in a)
    na, nb = _num(a), _num(b)
    if not isinstance(a, str) and not isinstance(b, str) and MISSING not in (na, nb):
        return na == nb
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        if MISSING not in (na, nb):
            return na == nb
    ta, tb = _text(a).casefold(), _text(b).casefold()
    if ta == tb:
        return True
    # A date equals a shorter date it falls within: 2015-06-30 == 2015.
    return bool(_DATE_PREFIX.fullmatch(tb)) and ta.startswith(tb) and ta[len(tb):len(tb) + 1] in ('-', ' ', 'T', ':')


_DATE_PREFIX = re.compile(r'\d{4}(?:-\d\d){0,2}')


def _compare(op, a, b) -> bool:
    na, nb = _num(a), _num(b)
    if (isinstance(a, (int, float)) or isinstance(b, (int, float))) and MISSING not in (na, nb):
        return {'<': na < nb, '<=': na <= nb, '>': na > nb, '>=': na >= nb}[op]
    t, f = _text(a).casefold(), _text(b).casefold()
    return {'<': t < f, '<=': t <= f or t.startswith(f), '>': t > f and not t.startswith(f),
            '>=': t >= f}[op]


def _op(op, args, env):
    if op in ('and', 'or'):
        pend = False
        for a in args:
            v = evaluate(a, env)
            if v is PENDING:
                pend = True
                continue
            t = _truthy(v)
            if op == 'and' and not t:
                return False
            if op == 'or' and t:
                return True
        return PENDING if pend else (op == 'and')
    vals = [evaluate(a, env) for a in args]
    if any(v is PENDING for v in vals):
        return PENDING
    if op == 'not':
        return not _truthy(vals[0])
    if op == '~':
        return ''.join('' if v is MISSING else _text(v) for v in vals)
    if op in ('==', '!='):
        if MISSING in vals:
            eq = vals[0] is MISSING and vals[1] is MISSING
        else:
            eq = _equal(vals[0], vals[1])
        return eq if op == '==' else not eq
    if any(v is MISSING for v in vals):
        return False if op in ('<', '<=', '>', '>=') else MISSING
    if op in ('<', '<=', '>', '>='):
        return _compare(op, vals[0], vals[1])
    a, b = _num(vals[0]), _num(vals[1])
    if a is MISSING or b is MISSING:
        return MISSING
    if op == '+':
        return a + b
    if op == '-':
        return a - b
    if op == '*':
        return a * b
    if op == '/':
        return MISSING if b == 0 else a / b
    raise ValueError(op)


# --------------------------------------------------------------------------
# Evaluation


class Env:
    """What an expression sees for one path. *field_reader(key, path)*
    returns a value, MISSING or PENDING; *provenance_reader(key, path)*
    returns (source, backing, writable, inherited); *origin_reader(key,
    path)* returns (origin, inheritable). *tags* maps a tag to the set of
    paths that have it. *vars* holds context values (:data:`VARS`)."""

    __slots__ = ('path', 'tags', '_read', '_prov', '_origin', 'vars')

    def __init__(self, path, tags, field_reader, provenance_reader, origin_reader=None, vars=None):
        self.path, self.tags = path, tags
        self._read, self._prov, self._origin = field_reader, provenance_reader, origin_reader
        self.vars = vars or {}

    def at(self, path) -> 'Env':
        return Env(path, self.tags, self._read, self._prov, self._origin, self.vars)

    def field(self, key):
        if key.startswith('#'):
            return self.has_tag(key[1:])
        return self._read(key, self.path)

    def provenance(self, key):
        return self._prov(key, self.path)

    def origin(self, key):
        return self._origin(key, self.path)[0] if self._origin else MISSING

    def inheritable(self, key) -> bool:
        return self._origin(key, self.path)[1] if self._origin else False

    def has_tag(self, tag) -> bool:
        s = self.tags.get(tag)
        return bool(s) and self.path in s


def node_path(v) -> str | None:
    """A value used as a node, as an index path ('' is the root)."""
    if v is MISSING or v is PENDING or isinstance(v, (bool, list, tuple)):
        return None
    t = posixpath.normpath('/' + _text(v).strip().strip('/'))
    return '' if t == '/' else t


def evaluate(e: Expr, env: Env):
    if isinstance(e, Lit):
        return e.value
    if isinstance(e, Field):
        return env.field(e.key)
    if isinstance(e, Var):
        if e.name == 'this':
            return env.path
        v = env.vars.get(e.name, MISSING)
        if e.index is not None:
            if not isinstance(v, (list, tuple)):
                return MISSING
            try:
                return v[e.index]
            except IndexError:
                return MISSING
        return list(v) if isinstance(v, tuple) else v
    if isinstance(e, At):
        n = evaluate(e.node, env)
        if n is PENDING:
            return PENDING
        p = node_path(n)
        return MISSING if p is None else evaluate(e.body, env.at(p))
    if isinstance(e, TagRef):
        return env.has_tag(e.tag)
    if isinstance(e, Op):
        return _op(e.op, e.args, env)
    if isinstance(e, Call):
        f = FUNCTIONS.get(e.fn)
        if f is None:
            return MISSING
        if f.lazy:
            args = e.args + (Hole(),) * (len(f.params) - len(e.args))
            return f.impl(args, env)
        if f.takes_field:
            a = e.args[0] if e.args else None
            if isinstance(a, TagRef):
                return f.impl('#' + a.tag, env)
            return f.impl(a.key, env) if isinstance(a, Field) else MISSING
        vals = [evaluate(a, env) for a in e.args]
        if any(v is PENDING for v in vals):
            return PENDING
        # Most functions have nothing to say about missing values.
        if f.params and vals[:1] and vals[0] is MISSING and f.name not in ('count', 'type_of'):
            return MISSING
        try:
            v = f.impl(*vals)
        except (TypeError, ValueError, re.error, OverflowError):
            return MISSING
        return v
    if isinstance(e, Template):
        out = []
        for p in e.parts:
            if isinstance(p, Expr):
                v = evaluate(p, env)
                if v is PENDING:
                    return PENDING
                if v is MISSING:
                    return MISSING  # use default() for a fallback
                out.append(_text(v))
            else:
                out.append(str(p))
        return ''.join(out)
    if isinstance(e, Hole):
        return MISSING
    raise TypeError(f'not an expression: {e!r}')


def truth(e: Expr, env: Env) -> bool | None:
    """Evaluate as a condition: True/False, or None if pending."""
    v = evaluate(e, env)
    return None if v is PENDING else _truthy(v)


def type_of(e: Expr, field_type=lambda key: 'any') -> str:
    """The type an expression produces, for offering matching tokens."""
    if isinstance(e, Lit):
        return type_name(e.value)
    if isinstance(e, Field):
        return field_type(e.key)
    if isinstance(e, TagRef):
        return 'bool'
    if isinstance(e, Op):
        return OPS[e.op][0] if e.op in OPS else 'any'
    if isinstance(e, Call):
        f = FUNCTIONS.get(e.fn)
        return f.returns if f else 'any'
    if isinstance(e, Template):
        return 'text'
    if isinstance(e, Var):
        return var_type(e)
    if isinstance(e, At):
        return type_of(e.body, field_type)
    return e.want if isinstance(e, Hole) else 'any'


def compatible(have: str, want: str) -> bool:
    """Whether a value of type *have* can fill a slot wanting *want*."""
    if want in ('any', have) or have == 'any':
        return True
    if want == 'text':
        return have in ('number', 'date', 'bool')   # anything reads as text
    if want == 'date':
        return have in ('text', 'number')
    if want == 'number':
        return have == 'text'
    if want == 'bool':
        return False
    if want == 'list':
        return True                                   # single values act as one-item lists
    return False


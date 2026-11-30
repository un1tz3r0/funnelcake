# SPDX-License-Identifier: GPL-3.0-or-later
"""Saving and loading rulesets: ``.ruleset.toml`` (default), ``.json``, ``.yaml``.

On disk a ruleset is a versioned document. Statements nest through
``children``::

    format = "funnelcake-ruleset"
    version = 2
    name = "old laptops"

    [[roots]]
    path = "/mnt/oldlaptop"

    [[rules]]
    kinds = "dir"                                   # any | file | dir
    when = [{ name = ".git" }]
    do = [{ add = ["repo"], target = "..", scope = "both" }]

    [[rules]]
    type = "group"
    note = "Settings"

    [[rules.children]]
    when = [{ path = "**/.config/**" }]
    do = [{ add = ["settings"] }]

Conditions are one-key tables plus options: ``{name = P}`` and
``{path = P}`` (with ``syntax = "regex"``, ``anchored = false``),
``{mime = P}``, ``{tagged = [T, ...], mode = "all"}``,
``{size_at_least = N}``, ``{size_below = N}``,
``{field = "audio.artist", op = "contains", value = "x"}`` (ops: exists,
==, contains, startswith, endswith, glob, regex, <, <=, >, >=),
``{all = [C, ...]}``,
``{any = [C, ...]}``; any of them may say ``negate = true``. Actions are
``{add = [T, ...]}``, ``{remove = [T, ...]}``, ``{clear = true}`` or
``{stop = true}``, with optional ``target`` (default ".") and ``scope``
(self | contents | both).

An If statement is ``type = "if"`` with ``cond = EXPR``, ``children`` and
optionally ``else``. A Set action is ``{set = "var.dest", value = EXPR}``.
Expressions are one-key tables: ``{lit = V}``, ``{field = "audio.artist"}``,
``{tag = "junk"}``, ``{fn = "lower", args = [E]}``, ``{op = "and", args =
[E, E]}``, ``{template = ["Music/", {field = "audio.artist"}]}`` and
``{hole = "bool"}`` for a slot not filled in yet, ``{var = "this"}`` (or
``{var = "from", index = 0}``) for a context value and ``{at = EXPR, of =
EXPR}`` for an expression evaluated at another node. Conditions can be
``{expr = EXPR}``.

Add and Set actions can pass what they set on to other nodes:
``inherit = {direction = "down", depth = 2, when = EXPR}`` (direction
down, up or both; depth 0 or absent for no limit; ``when`` optional).

Version 1 rulesets (``+set``/``-set`` rules over flat matchers) are
converted on load.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import expr as E, program as P

FORMAT = 'funnelcake-ruleset'
VERSION = 2


@dataclass
class Ruleset:
    rules: list[P.Statement] = field(default_factory=list)
    roots: list[str] = field(default_factory=list)
    name: str = ''


# -- expressions <-> plain data ------------------------------------------------

def expr_to_data(e: E.Expr) -> dict:
    if isinstance(e, E.Lit):
        return {'lit': e.value}
    if isinstance(e, E.Field):
        return {'field': e.key}
    if isinstance(e, E.TagRef):
        return {'tag': e.tag}
    if isinstance(e, E.Call):
        return {'fn': e.fn, 'args': [expr_to_data(a) for a in e.args]}
    if isinstance(e, E.Op):
        return {'op': e.op, 'args': [expr_to_data(a) for a in e.args]}
    if isinstance(e, E.Template):
        return {'template': [p if isinstance(p, str) else expr_to_data(p) for p in e.parts]}
    if isinstance(e, E.Hole):
        return {'hole': e.want}
    if isinstance(e, E.Var):
        return {'var': e.name} if e.index is None else {'var': e.name, 'index': e.index}
    if isinstance(e, E.At):
        return {'at': expr_to_data(e.body), 'of': expr_to_data(e.node)}
    raise TypeError(f'cannot serialize {e!r}')


def expr_from_data(d) -> E.Expr:
    if not isinstance(d, dict):
        raise ValueError(f'expression must be a table, got {d!r}')
    if 'lit' in d:
        v = d['lit']
        if not isinstance(v, (str, int, float, bool)):
            raise ValueError(f'bad literal {v!r}')
        return E.Lit(v)
    if 'field' in d:
        return E.Field(str(d['field']))
    if 'tag' in d:
        return E.TagRef(str(d['tag']))
    if 'fn' in d:
        return E.Call(str(d['fn']), tuple(expr_from_data(a) for a in d.get('args', [])))
    if 'op' in d:
        if d['op'] not in E.OPS:
            raise ValueError(f'unknown operator {d["op"]!r}')
        return E.Op(d['op'], tuple(expr_from_data(a) for a in d.get('args', [])))
    if 'template' in d:
        return E.Template(tuple(p if isinstance(p, str) else expr_from_data(p) for p in d['template']))
    if 'hole' in d:
        return E.Hole(str(d['hole']))
    if 'var' in d:
        if d['var'] not in E.VARS:
            raise ValueError(f'unknown context value {d["var"]!r}')
        i = d.get('index')
        return E.Var(str(d['var']), None if i is None else int(i))
    if 'at' in d:
        return E.At(expr_from_data(d.get('of', {'hole': 'text'})), expr_from_data(d['at']))
    raise ValueError(f'unknown expression {d!r}')


# -- conditions <-> plain data -------------------------------------------------

def cond_to_data(c: P.Condition) -> dict:
    if isinstance(c, (P.NameMatch, P.PathMatch)):
        d = {'name' if isinstance(c, P.NameMatch) else 'path': c.pattern}
        if c.syntax != 'glob':
            d['syntax'] = c.syntax
        if not c.anchored:
            d['anchored'] = False
    elif isinstance(c, P.MimeMatch):
        d = {'mime': c.pattern}
    elif isinstance(c, P.SizeCompare):
        d = {'size_at_least' if c.op == '>=' else 'size_below': c.bytes}
    elif isinstance(c, P.Tagged):
        d = {'tagged': list(c.tags)}
        if c.mode != 'any':
            d['mode'] = c.mode
    elif isinstance(c, P.KindIs):
        d = {'kind': c.kind}
    elif isinstance(c, P.ExprCondition):
        d = {'expr': expr_to_data(c.expr)}
    elif isinstance(c, P.FieldMatch):
        d = {'field': c.field}
        if c.op != 'exists':
            d['op'] = c.op
            d['value'] = c.value
    elif isinstance(c, (P.AllOf, P.AnyOf)):
        d = {'all' if isinstance(c, P.AllOf) else 'any': [cond_to_data(x) for x in c.parts]}
    else:
        raise TypeError(f'cannot serialize {c!r}')
    if c.negate:
        d['negate'] = True
    return d


_COND_KEYS = ('name', 'path', 'mime', 'size_at_least', 'size_below', 'tagged', 'kind', 'field',
              'expr', 'all', 'any')


def cond_from_data(d: dict) -> P.Condition:
    if not isinstance(d, dict):
        raise ValueError(f'condition must be a table, got {d!r}')
    keys = [k for k in _COND_KEYS if k in d]
    if len(keys) != 1:
        raise ValueError(f'condition needs exactly one of {", ".join(_COND_KEYS)}: {d!r}')
    k, v, neg = keys[0], d[keys[0]], bool(d.get('negate', False))
    if k in ('name', 'path'):
        cls = P.NameMatch if k == 'name' else P.PathMatch
        syntax = d.get('syntax', 'glob')
        if syntax not in ('glob', 'regex'):
            raise ValueError(f'unknown syntax {syntax!r}')
        return cls(str(v), syntax, bool(d.get('anchored', True)), neg)
    if k == 'mime':
        return P.MimeMatch(str(v), neg)
    if k in ('size_at_least', 'size_below'):
        return P.SizeCompare('>=' if k == 'size_at_least' else '<', int(v), neg)
    if k == 'tagged':
        return P.Tagged(tuple(_str_list(v)), d.get('mode', 'any'), neg)
    if k == 'kind':
        return P.KindIs(str(v), neg)
    if k == 'expr':
        return P.ExprCondition(expr_from_data(v), neg)
    if k == 'field':
        return P.FieldMatch(str(v), str(d.get('op', 'exists')), str(d.get('value', '')), neg)
    parts = tuple(cond_from_data(x) for x in v)
    return (P.AllOf if k == 'all' else P.AnyOf)(parts, neg)


def _str_list(v) -> list[str]:
    if isinstance(v, str):
        return [v]
    return [str(x) for x in v]


def action_to_data(a: P.Action) -> dict:
    if a.op == P.SET:
        d: dict = {'set': a.field, 'value': expr_to_data(a.value or E.Hole())}
    else:
        d = {a.op: list(a.tags) if a.op in (P.ADD, P.REMOVE) else True}
    if a.target not in ('', '.'):
        d['target'] = a.target
    if a.scope != P.SELF:
        d['scope'] = a.scope
    if a.inherit is not None:
        h: dict = {'direction': a.inherit.direction}
        if a.inherit.depth:
            h['depth'] = a.inherit.depth
        if a.inherit.cond is not None:
            h['when'] = expr_to_data(a.inherit.cond)
        d['inherit'] = h
    return d


def _inherit_from_data(h) -> P.Inherit | None:
    if h is None:
        return None
    if not isinstance(h, dict):
        raise ValueError(f'inherit must be a table, got {h!r}')
    direction = h.get('direction', 'down')
    if direction not in ('down', 'up', 'both'):
        raise ValueError(f'unknown inherit direction {direction!r}')
    return P.Inherit(direction, int(h.get('depth', 0)),
                     expr_from_data(h['when']) if 'when' in h else None)


def action_from_data(d: dict) -> P.Action:
    ops = [k for k in (P.ADD, P.REMOVE, P.CLEAR, P.STOP, P.SET) if k in d]
    if len(ops) != 1:
        raise ValueError(f'action needs exactly one of add, remove, clear, stop, set: {d!r}')
    op = ops[0]
    scope = d.get('scope', P.SELF)
    if scope not in (P.SELF, P.CONTENTS, P.BOTH):
        raise ValueError(f'unknown scope {scope!r}')
    inherit = _inherit_from_data(d.get('inherit'))
    if op == P.SET:
        return P.Action(op, (), str(d.get('target', '.')), scope, str(d['set']),
                        expr_from_data(d.get('value', {'hole': 'any'})), inherit)
    tags = tuple(_str_list(d[op])) if op in (P.ADD, P.REMOVE) else ()
    return P.Action(op, tags, str(d.get('target', '.')), scope, inherit=inherit if op == P.ADD else None)


# -- statements <-> plain data -------------------------------------------------

def stmt_to_data(s: P.Statement) -> dict:
    d: dict = {}
    if isinstance(s, P.Group):
        d['type'] = 'group'
    elif isinstance(s, P.If):
        d['type'] = 'if'
    if s.note:
        d['note'] = s.note
    if not s.enabled:
        d['enabled'] = False
    if isinstance(s, P.Rule):
        if s.kinds != 'any':
            d['kinds'] = s.kinds
        if s.match != 'all':
            d['match'] = s.match
        d['when'] = [cond_to_data(c) for c in s.conditions]
        d['do'] = [action_to_data(a) for a in s.actions]
    if isinstance(s, P.If):
        d['cond'] = expr_to_data(s.cond)
    if s.children:
        d['children'] = [stmt_to_data(c) for c in s.children]
    if isinstance(s, P.If) and s.has_else:
        d['else'] = [stmt_to_data(c) for c in s.else_children]
    return d


def stmt_from_data(d: dict) -> P.Statement:
    children = [stmt_from_data(c) for c in d.get('children', [])]
    enabled, note = bool(d.get('enabled', True)), str(d.get('note', ''))
    kind = d.get('type', 'rule')
    if kind == 'group':
        return P.Group(children, enabled, note)
    if kind == 'if':
        return P.If(expr_from_data(d.get('cond', {'hole': 'bool'})), children,
                    [stmt_from_data(c) for c in d.get('else', [])], 'else' in d, enabled, note)
    if kind != 'rule':
        raise ValueError(f'unknown statement type {kind!r}')
    kinds = d.get('kinds', 'any')
    if kinds not in ('any', 'file', 'dir'):
        raise ValueError(f'unknown kinds {kinds!r}')
    return P.Rule([cond_from_data(c) for c in d.get('when', [])],
                  [action_from_data(a) for a in d.get('do', [])],
                  children, kinds, d.get('match', 'all'), enabled, note)


def to_data(rs: Ruleset) -> dict:
    out: dict = {'format': FORMAT, 'version': VERSION}
    if rs.name:
        out['name'] = rs.name
    if rs.roots:
        out['roots'] = [{'path': r} for r in rs.roots]
    out['rules'] = [stmt_to_data(s) for s in rs.rules]
    return out


def from_data(d: dict) -> Ruleset:
    if not isinstance(d, dict) or d.get('format') != FORMAT:
        raise ValueError('not a Funnelcake ruleset')
    version = d.get('version', 1)
    if version > VERSION:
        raise ValueError(f'ruleset version {version} is newer than this Funnelcake supports')
    roots = [r['path'] for r in d.get('roots', [])]
    if version == 1:
        rules = [_from_v1(r) for r in d.get('rules', [])]
    else:
        rules = [stmt_from_data(r) for r in d.get('rules', [])]
    return Ruleset(rules, roots, d.get('name', ''))


# -- version 1 -----------------------------------------------------------------
# v1 rules were ``{set, action = add|remove, match = MATCHER}``, evaluated as
# a fold over named sets. Sets become tags; matchers become conditions.

def _v1_cond(m: dict, neg: bool = False) -> P.Condition:
    if not isinstance(m, dict) or len(m) != 1:
        raise ValueError(f'v1 matcher must be a one-key table, got {m!r}')
    (k, v), = m.items()
    if k == 'name':
        return P.NameMatch(v, 'glob', True, neg)
    if k == 'glob':     # full-path glob from the root
        return P.PathMatch(v, 'glob', True, neg)
    if k == 'regex':    # searched anywhere in the path
        return P.PathMatch(v, 'regex', False, neg)
    if k == 'under':    # the folder and everything in it
        prefix = v.rstrip('/')
        return P.AnyOf((P.PathMatch(prefix), P.PathMatch(prefix + '/**')), neg)
    if k == 'mime':
        return P.MimeMatch(v, neg)
    if k == 'size_at_least':
        return P.SizeCompare('>=', int(v), neg)
    if k == 'size_below':
        return P.SizeCompare('<', int(v), neg)
    if k == 'not':
        return _v1_cond(v, not neg)
    if k in ('all', 'any'):
        return (P.AllOf if k == 'all' else P.AnyOf)(tuple(_v1_cond(x) for x in v), neg)
    raise ValueError(f'unknown v1 matcher {k!r}')


def _from_v1(r: dict) -> P.Rule:
    c = _v1_cond(r['match'])
    if isinstance(c, P.AllOf) and not c.negate:
        conds, match = list(c.parts), 'all'
    elif isinstance(c, P.AnyOf) and not c.negate:
        conds, match = list(c.parts), 'any'
    else:
        conds, match = [c], 'all'
    op = P.REMOVE if r.get('action') == 'remove' else P.ADD
    return P.Rule(conds, [P.Action(op, (r['set'],))], [], 'any', match, r.get('enabled', True))


# -- files ----------------------------------------------------------------

def _kind(path: Path) -> str:
    name = path.name.lower()
    for ext in ('toml', 'json', 'yaml', 'yml'):
        if name.endswith('.' + ext):
            return 'yaml' if ext == 'yml' else ext
    return 'toml'


def dumps(rs: Ruleset, kind: str = 'toml') -> str:
    data = to_data(rs)
    if kind == 'json':
        return json.dumps(data, indent=2, ensure_ascii=False) + '\n'
    if kind == 'yaml':
        import yaml  # optional dependency
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    return toml_dumps(data)


def loads(text: str, kind: str = 'toml') -> Ruleset:
    if kind == 'json':
        return from_data(json.loads(text))
    if kind == 'yaml':
        import yaml
        return from_data(yaml.safe_load(text))
    return from_data(tomllib.loads(text))


def save(rs: Ruleset, path: str | Path):
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(dumps(rs, _kind(path)), encoding='utf-8')
    tmp.replace(path)


def load(path: str | Path) -> Ruleset:
    path = Path(path)
    return loads(path.read_text(encoding='utf-8'), _kind(path))


# -- minimal TOML writer (tomllib only reads) --------------------------------

def _toml_str(s: str) -> str:
    out = ['"']
    for ch in s:
        if ch in '"\\':
            out.append('\\' + ch)
        elif ch == '\n':
            out.append('\\n')
        elif ch == '\t':
            out.append('\\t')
        elif ord(ch) < 0x20 or ord(ch) == 0x7f:
            out.append(f'\\u{ord(ch):04x}')
        else:
            out.append(ch)
    out.append('"')
    return ''.join(out)


def _toml_key(k: str) -> str:
    return k if k and all(c.isalnum() or c in '-_' for c in k) else _toml_str(k)


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return _toml_str(v)
    if isinstance(v, list):
        return '[' + ', '.join(_toml_value(x) for x in v) + ']'
    if isinstance(v, dict):
        return '{ ' + ', '.join(f'{_toml_key(k)} = {_toml_value(x)}' for k, x in v.items()) + ' }'
    raise TypeError(f'cannot write {type(v).__name__} to TOML')


#: Keys whose lists of tables are written as ``[[key]]`` blocks; other lists
#: of tables (conditions, actions) stay inline.
_TABLE_ARRAYS = ('roots', 'rules', 'children', 'else')


def toml_dumps(data: dict) -> str:
    """Scalars and inline values first, then ``[[...]]`` blocks, nested
    through dotted keys (``[[rules.children]]``)."""
    lines: list[str] = []

    def table(d: dict, prefix: str):
        blocks = []
        for k, v in d.items():
            if k in _TABLE_ARRAYS and isinstance(v, list) and all(isinstance(x, dict) for x in v):
                blocks.append((k, v))
            else:
                lines.append(f'{_toml_key(k)} = {_toml_value(v)}')
        for k, items in blocks:
            name = f'{prefix}.{_toml_key(k)}' if prefix else _toml_key(k)
            for item in items:
                lines.append('')
                lines.append(f'[[{name}]]')
                table(item, name)

    table(data, '')
    return '\n'.join(lines) + '\n'

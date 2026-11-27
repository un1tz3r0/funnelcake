# SPDX-License-Identifier: GPL-3.0-or-later
"""Saving and loading rulesets: ``.ruleset.toml`` (default), ``.json``, ``.yaml``.

On disk a ruleset is a versioned document::

    format = "funnelcake-ruleset"
    version = 1
    name = "old laptops"

    [[roots]]
    path = "/mnt/oldlaptop"

    [[rules]]
    set = "junk"
    action = "add"            # or "remove"
    match = { regex = "/\\\\.cache(/|$)" }

Matchers serialize as one-key tables: ``{glob = ...}``, ``{name = ...}``,
``{regex = ...}``, ``{under = ...}``, ``{mime = ...}``,
``{size_at_least = N}``, ``{size_below = N}``, ``{not = M}``,
``{all = [M, ...]}``, ``{any = [M, ...]}``.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import rules as R

FORMAT = 'funnelcake-ruleset'
VERSION = 1

_LEAVES = {
    'glob': (R.Glob, 'pattern'), 'name': (R.Name, 'pattern'), 'regex': (R.Regex, 'pattern'),
    'under': (R.Under, 'prefix'), 'mime': (R.Mime, 'pattern'),
    'size_at_least': (R.SizeAtLeast, 'bytes'), 'size_below': (R.SizeBelow, 'bytes'),
}
_LEAF_KEY = {cls: (key, attr) for key, (cls, attr) in _LEAVES.items()}


@dataclass
class Ruleset:
    rules: list[R.Rule] = field(default_factory=list)
    roots: list[str] = field(default_factory=list)
    name: str = ''


# -- matcher <-> plain data --------------------------------------------------

def matcher_to_data(m: R.Matcher) -> dict:
    if type(m) in _LEAF_KEY:
        key, attr = _LEAF_KEY[type(m)]
        return {key: getattr(m, attr)}
    if isinstance(m, R.Not):
        return {'not': matcher_to_data(m.inner)}
    if isinstance(m, R.All):
        return {'all': [matcher_to_data(p) for p in m.parts]}
    if isinstance(m, R.Any):
        return {'any': [matcher_to_data(p) for p in m.parts]}
    raise TypeError(f'cannot serialize {m!r}')


def matcher_from_data(d: dict) -> R.Matcher:
    if not isinstance(d, dict) or len(d) != 1:
        raise ValueError(f'matcher must be a one-key table, got {d!r}')
    (key, val), = d.items()
    if key in _LEAVES:
        return _LEAVES[key][0](val)
    if key == 'not':
        return R.Not(matcher_from_data(val))
    if key in ('all', 'any'):
        return (R.All if key == 'all' else R.Any)(tuple(matcher_from_data(v) for v in val))
    raise ValueError(f'unknown matcher {key!r}')


def to_data(rs: Ruleset) -> dict:
    out = {'format': FORMAT, 'version': VERSION}
    if rs.name:
        out['name'] = rs.name
    if rs.roots:
        out['roots'] = [{'path': r} for r in rs.roots]
    out['rules'] = []
    for r in rs.rules:
        d = {'set': r.set_name, 'action': 'remove' if r.remove else 'add'}
        if not r.enabled:
            d['enabled'] = False
        d['match'] = matcher_to_data(r.matcher)
        out['rules'].append(d)
    return out


def from_data(d: dict) -> Ruleset:
    if d.get('format') != FORMAT:
        raise ValueError('not a Funnelcake ruleset')
    if d.get('version', 1) > VERSION:
        raise ValueError(f'ruleset version {d["version"]} is newer than this Funnelcake supports')
    rules = [R.Rule(r['set'], matcher_from_data(r['match']), remove=r.get('action') == 'remove',
                    enabled=r.get('enabled', True)) for r in d.get('rules', [])]
    return Ruleset(rules, [r['path'] for r in d.get('roots', [])], d.get('name', ''))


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


def toml_dumps(data: dict) -> str:
    """Top-level scalars first, then arrays of tables as ``[[key]]`` blocks."""
    lines, blocks = [], []
    for k, v in data.items():
        if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            blocks.append((k, v))
        else:
            lines.append(f'{_toml_key(k)} = {_toml_value(v)}')
    for k, items in blocks:
        for item in items:
            lines.append('')
            lines.append(f'[[{_toml_key(k)}]]')
            lines.extend(f'{_toml_key(ik)} = {_toml_value(iv)}' for ik, iv in item.items())
    return '\n'.join(lines) + '\n'

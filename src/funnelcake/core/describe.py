# SPDX-License-Identifier: GPL-3.0-or-later
"""Plain-language descriptions of statements, as typed tokens.

The UI renders the tokens (tags as coloured chips, patterns in monospace,
symbols for actions), and tests and tooltips can join them as text. A
token is ``(kind, text)`` with kind one of:

    word     ordinary words
    pattern  a glob, mime type or relative path
    regex    a regular expression
    tag      a tag name
    sym      a symbol: → ＋ − ✕ ■
    field    a metadata field key (namespace.name)
    dim      secondary text
"""

from __future__ import annotations

from . import program as P

Token = tuple[str, str]

SUBJECT = {'any': 'Anything', 'file': 'Files', 'dir': 'Folders'}
SUBJECT_ALL = {'any': 'Everything', 'file': 'All files', 'dir': 'All folders'}
SCOPE_WORDS = {P.SELF: 'itself', P.CONTENTS: 'everything inside', P.BOTH: 'itself and everything inside'}


FIELD_OP_WORDS = {'==': 'is', 'contains': 'contains', 'startswith': 'starts with',
                  'endswith': 'ends with', 'glob': 'matches', 'regex': 'matches', '<': '<',
                  '<=': '≤', '>': '>', '>=': '≥'}
FIELD_OP_WORDS_NEG = {'==': 'equal', 'contains': 'contain', 'startswith': 'start with',
                      'endswith': 'end with', 'glob': 'match', 'regex': 'match', '<': 'compare <',
                      '<=': 'compare ≤', '>': 'compare >', '>=': 'compare ≥'}


def format_size(n: int) -> str:
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f'{n:g} {unit}' if unit == 'B' else f'{n:.3g} {unit}'
        n /= 1024
    return str(n)


def _tags(tags, joiner) -> list[Token]:
    out: list[Token] = []
    for i, t in enumerate(tags):
        if i:
            out.append(('word', joiner))
        out.append(('tag', t))
    return out or [('dim', '(no tags)')]


def condition(c: P.Condition) -> list[Token]:
    neg = [('word', 'not')] if c.negate else []
    if isinstance(c, P.NameMatch):
        pat = ('regex', c.pattern) if c.syntax == 'regex' else ('pattern', c.pattern)
        verb = 'named' if c.anchored else 'with name containing'
        return neg + [('word', verb), pat]
    if isinstance(c, P.PathMatch):
        if c.syntax == 'regex':
            return neg + [('word', 'with path matching' if c.anchored else 'with path containing'),
                          ('regex', c.pattern)]
        text = c.pattern.lstrip('/')
        return neg + [('word', 'at'), ('pattern', text if c.anchored else '…/' + text)]
    if isinstance(c, P.MimeMatch):
        return neg + [('word', 'of type'), ('pattern', c.pattern)]
    if isinstance(c, P.SizeCompare):
        word = 'of at least' if c.op == '>=' else 'smaller than'
        return neg + [('word', word), ('pattern', format_size(c.bytes))]
    if isinstance(c, P.Tagged):
        return neg + [('word', 'tagged')] + _tags(c.tags, 'and' if c.mode == 'all' else 'or')
    if isinstance(c, P.FieldMatch):
        if c.op == 'exists':
            return [('word', 'without' if c.negate else 'with'), ('field', c.field)]
        words = FIELD_OP_WORDS.get(c.op, c.op)
        val = ('regex', c.value) if c.op == 'regex' else ('pattern', c.value)
        return [('word', 'whose'), ('field', c.field)] + ([('word', 'does not')] if c.negate else []) + \
            [('word', words if not c.negate else FIELD_OP_WORDS_NEG.get(c.op, words)), val]
    if isinstance(c, P.KindIs):
        return neg + [('word', 'a folder' if c.kind == 'dir' else 'a file')]
    if isinstance(c, (P.AllOf, P.AnyOf)):
        joiner = 'and' if isinstance(c, P.AllOf) else 'or'
        out = neg + [('dim', '(')]
        for i, part in enumerate(c.parts):
            if i:
                out.append(('word', joiner))
            out += condition(part)
        return out + [('dim', ')')]
    return [('dim', repr(c))]


def target(a: P.Action) -> list[Token]:
    t, scope = a.target or '.', a.scope
    if t == '.':
        return [] if scope == P.SELF else [('dim', 'to'), ('word', SCOPE_WORDS[scope])]
    where = [('word', 'its folder')] if t == '..' else [('pattern', t)]
    if scope == P.SELF:
        return [('dim', 'to')] + where
    if scope == P.CONTENTS:
        return [('dim', 'to everything inside')] + where
    return [('dim', 'to')] + where + [('dim', 'and everything inside')]


def action(a: P.Action) -> list[Token]:
    if a.op == P.ADD:
        head = [('sym', '＋')] + _tags(a.tags, ',')
    elif a.op == P.REMOVE:
        head = [('sym', '−')] + _tags(a.tags, ',')
    elif a.op == P.CLEAR:
        head = [('sym', '✕'), ('word', 'clear tags')]
    else:
        head = [('sym', '■'), ('word', 'stop')]
    return head + target(a)


def rule(r: P.Rule) -> list[Token]:
    if not r.conditions:
        out: list[Token] = [('word', SUBJECT_ALL[r.kinds])]
    else:
        out = [('word', SUBJECT[r.kinds])]
        joiner = 'or' if r.match == 'any' else 'and'
        for i, c in enumerate(r.conditions):
            if i:
                out.append(('word', joiner))
            out += condition(c)
    out.append(('sym', '→'))
    if not r.actions:
        out.append(('dim', 'subrules only' if r.children else 'no action yet'))
    for i, a in enumerate(r.actions):
        if i:
            out.append(('dim', ';'))
        out += action(a)
    return out


def statement(s: P.Statement) -> list[Token]:
    if isinstance(s, P.Group):
        return [('word', 'Group')]
    return rule(s)


def as_text(tokens: list[Token]) -> str:
    parts = []
    for kind, text in tokens:
        if kind == 'tag':
            parts.append('#' + text)
        elif kind == 'pattern':
            parts.append(f'‘{text}’')
        elif kind == 'regex':
            parts.append(f'/{text}/')
        elif kind == 'field':
            parts.append(f'[{text}]')
        else:
            parts.append(text)
    return ' '.join(parts).replace(' ,', ',').replace(' ;', ';').replace('( ', '(').replace(' )', ')')

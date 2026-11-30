# SPDX-License-Identifier: GPL-3.0-or-later
"""Plain-language descriptions of statements, as typed tokens.

The UI renders the tokens (tags as coloured chips, patterns in monospace,
symbols for actions), and tests and tooltips can join them as text. A
token is ``(kind, text)`` with kind one of:

    word     ordinary words
    pattern  a glob, mime type or relative path
    regex    a regular expression
    tag      a tag name
    sym      a symbol: → ＋ − ✕ ■ ⤓ ⤒ ⇅
    var      a context value (this, origin, from[0], ...)
    field    a metadata field key (namespace.name)
    fn       a function name
    lit      a literal value in an expression
    hole     an empty slot in an expression
    dim      secondary text
"""

from __future__ import annotations

from . import expr as E, program as P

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


def expression(e: E.Expr, outer: bool = True) -> list[Token]:
    if isinstance(e, E.Lit):
        v = e.value
        if isinstance(v, bool):
            return [('lit', 'true' if v else 'false')]
        return [('lit', f'“{v}”' if isinstance(v, str) else f'{v:g}' if isinstance(v, float) else str(v))]
    if isinstance(e, E.Field):
        return [('field', e.key)]
    if isinstance(e, E.TagRef):
        return [('word', 'tagged'), ('tag', e.tag)]
    if isinstance(e, E.Hole):
        return [('hole', '…')]
    if isinstance(e, E.Var):
        return [('var', E.var_label(e))]
    if isinstance(e, E.At):
        out = expression(e.body, False) + [('word', 'of')] + expression(e.node, False)
        return out if outer else [('dim', '(')] + out + [('dim', ')')]
    if isinstance(e, E.Call):
        out: list[Token] = [('fn', e.fn), ('dim', '(')]
        f = E.FUNCTIONS.get(e.fn)
        n = max(len(e.args), len(f.params) if f else 0)
        for i in range(n):
            if i:
                out.append(('dim', ','))
            out += expression(e.args[i], True) if i < len(e.args) else [('hole', '…')]
        return out + [('dim', ')')]
    if isinstance(e, E.Op):
        sym = E.OPS.get(e.op, ('', (), e.op))[2]
        if e.op == 'not':
            out = [('word', 'not')] + expression(e.args[0] if e.args else E.Hole(), False)
        else:
            a = e.args[0] if e.args else E.Hole()
            b = e.args[1] if len(e.args) > 1 else E.Hole()
            out = expression(a, False) + [('word' if e.op in ('and', 'or') else 'sym', sym)] + expression(b, False)
        return out if outer else [('dim', '(')] + out + [('dim', ')')]
    if isinstance(e, E.Template):
        out = [('dim', '“')]
        for part in e.parts:
            out += [('pattern', part)] if isinstance(part, str) else expression(part, True)
        return out + [('dim', '”')]
    return [('dim', repr(e))]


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
    if isinstance(c, P.ExprCondition):
        return ([('word', 'not')] if c.negate else []) + [('word', 'where')] + expression(c.expr)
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


INHERIT_SYM = {'down': '⤓', 'up': '⤒', 'both': '⇅'}
INHERIT_WORDS = {'down': 'passed down', 'up': 'passed up', 'both': 'passed up and down'}


def inherit(h: P.Inherit | None) -> list[Token]:
    if h is None:
        return []
    out: list[Token] = [('sym', INHERIT_SYM.get(h.direction, '⤓')), ('word', INHERIT_WORDS.get(h.direction, ''))]
    if h.depth:
        out.append(('dim', f'{h.depth} level' + ('s' if h.depth != 1 else '')))
    if h.cond is not None:
        out += [('word', 'while')] + expression(h.cond)
    return out


def action(a: P.Action) -> list[Token]:
    if a.op == P.ADD:
        head = [('sym', '＋')] + _tags(a.tags, ',')
    elif a.op == P.REMOVE:
        head = [('sym', '−')] + _tags(a.tags, ',')
    elif a.op == P.CLEAR:
        head = [('sym', '✕'), ('word', 'clear tags')]
    elif a.op == P.SET:
        head = [('sym', '≔'), ('field', a.field or 'var.?')] + [('word', 'to')] + \
            expression(a.value or E.Hole())
    else:
        head = [('sym', '■'), ('word', 'stop')]
    return head + target(a) + inherit(a.inherit)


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
    if isinstance(s, P.If):
        return [('word', 'If')] + expression(s.cond)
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
        elif kind == 'fn':
            parts.append(text)
        else:
            parts.append(text)
    text = ' '.join(parts).replace(' ,', ',').replace(' ;', ';').replace('( ', '(').replace(' )', ')')
    return text.replace(' (', '(').replace('“ ', '“').replace(' ”', '”')

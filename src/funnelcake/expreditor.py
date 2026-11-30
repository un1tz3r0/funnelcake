# SPDX-License-Identifier: GPL-3.0-or-later
"""Inline-chip expression editor.

An expression is shown as a row of chips that wraps like text: fields,
values, function names and operators, with function arguments and nested
operations grouped in rounded boxes. Empty slots show as amber ``…`` chips.
Clicking any chip opens a searchable list of what can go there, filtered
by the type the slot needs, so only valid expressions can be built:

* a value typed in (text, number, true/false),
* fields, variables (``var.*``) and tags,
* functions, which arrive with empty slots for their arguments,
* operators, which wrap the chip clicked (``year(…)`` becomes
  ``year(…) < …``),
* "Text with fields" templates such as ``Music/{audio.artist}``,
* context values (``this``; in inheritance conditions also ``origin``,
  ``from[0]``, ``depth``, ``direction``),
* "… of another file or folder", which evaluates the chip clicked at
  another node (``audio.album of parent(this)``).
"""

from __future__ import annotations

from gi.repository import Adw, GLib, Gtk, Pango

from .core import expr as E
from .core import extractors as X
from .tokens import TAG_COLORS, tag_color  # noqa: F401

FIELD_TYPES = {'str': 'text', 'int': 'number', 'float': 'number', 'date': 'date', 'bool': 'bool',
               'list': 'list'}


def field_type(key: str) -> str:
    if key.startswith('var.'):
        return 'any'
    fi = next((f for f in X.all_fields(include_file=True) if f.key == key), None)
    if key == 'file.path':
        return 'text'
    return FIELD_TYPES.get(fi.type, 'any') if fi else 'any'


def replace_at(e: E.Expr, path: tuple, new: E.Expr) -> E.Expr:
    """*e* with the node at *path* (child indices) replaced by *new*."""
    if not path:
        return new
    i, rest = path[0], path[1:]
    if isinstance(e, (E.Call, E.Op)):
        args = list(e.args)
        while len(args) <= i:
            args.append(E.Hole())
        args[i] = replace_at(args[i], rest, new)
        return type(e)(e.fn if isinstance(e, E.Call) else e.op, tuple(args))
    if isinstance(e, E.Template):
        parts = list(e.parts)
        parts[i] = replace_at(parts[i], rest, new) if isinstance(parts[i], E.Expr) else new
        return E.Template(tuple(parts))
    if isinstance(e, E.At):
        # Child 0 is the expression, child 1 the node it is evaluated at.
        if i == 0:
            return E.At(e.node, replace_at(e.body, rest, new))
        return E.At(replace_at(e.node, rest, new), e.body)
    return e


def node_at(e: E.Expr, path: tuple):
    for i in path:
        if isinstance(e, (E.Call, E.Op, E.At)):
            e = e.args[i] if i < len(e.args) else E.Hole()
        elif isinstance(e, E.Template):
            e = e.parts[i]
    return e


def slot_type(root: E.Expr, path: tuple, want: str) -> str:
    """The type the slot at *path* needs."""
    t = want
    e = root
    for i in path:
        if isinstance(e, E.Call):
            f = E.FUNCTIONS.get(e.fn)
            t = f.params[i][1] if f and i < len(f.params) else 'any'
            e = e.args[i] if i < len(e.args) else E.Hole()
        elif isinstance(e, E.Op):
            spec = E.OPS.get(e.op)
            t = spec[1][min(i, len(spec[1]) - 1)] if spec else 'any'
            e = e.args[i] if i < len(e.args) else E.Hole()
        elif isinstance(e, E.Template):
            t = 'text'
            e = e.parts[i]
        elif isinstance(e, E.At):
            t = t if i == 0 else 'text'
            e = e.args[i]
    return t


class _Choice:
    def __init__(self, section, label, detail, make, search='', always=False):
        self.section, self.label, self.detail, self.make = section, label, detail, make
        self.always = always  # stays visible while searching (it uses the typed text)
        self.search = (search or f'{label} {detail}').casefold()


class Chooser(Gtk.Popover):
    """The list of what can fill a slot."""

    def __init__(self, choices: list[_Choice], on_pick, on_literal, want: str, current=None):
        super().__init__(has_arrow=True)
        self.add_css_class('expr-chooser')
        self.choices, self.on_pick, self.on_literal = choices, on_pick, on_literal
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6, width_request=340)
        self.set_child(box)
        lit = Gtk.Box(spacing=6)
        hint = {'number': 'Type a number', 'bool': 'true or false', 'date': 'Type a date, e.g. 2015-06'}
        self.literal = Gtk.Entry(hexpand=True, placeholder_text=hint.get(want, 'Type a value, or search below'))
        if isinstance(current, E.Lit) and not isinstance(current.value, bool):
            self.literal.set_text(str(current.value))
        self.literal.connect('activate', lambda *_: self._literal())
        self.literal.connect('changed', lambda *_: self.listbox.invalidate_filter())
        lit.append(self.literal)
        use = Gtk.Button(label='Use Value', css_classes=['suggested-action'])
        use.connect('clicked', lambda *_: self._literal())
        lit.append(use)
        box.append(lit)
        scroll = Gtk.ScrolledWindow(min_content_height=320, max_content_height=420, propagate_natural_height=True,
                                    hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=['navigation-sidebar'])
        self.listbox.set_filter_func(self._filter)
        self.listbox.set_header_func(self._header)
        self.listbox.connect('row-activated', self._activated)
        for c in choices:
            row = Gtk.ListBoxRow()
            row.choice = c
            v = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=2, margin_bottom=2)
            lab = Gtk.Label(use_markup=True, xalign=0)
            lab.set_markup(c.label)
            v.append(lab)
            if c.detail:
                d = Gtk.Label(label=c.detail, xalign=0, wrap=True, css_classes=['dim-label', 'caption'])
                v.append(d)
            row.set_child(v)
            self.listbox.append(row)
        scroll.set_child(self.listbox)
        box.append(scroll)
        self.connect('map', lambda *_: self.literal.grab_focus())

    def _filter(self, row):
        q = self.literal.get_text().strip().casefold()
        return not q or row.choice.always or all(w in row.choice.search for w in q.split())

    def _header(self, row, before):
        if before is None or before.choice.section != row.choice.section:
            h = Gtk.Label(label=row.choice.section, xalign=0, margin_start=6, margin_top=6,
                          css_classes=['heading', 'dim-label'])
            row.set_header(h)
        else:
            row.set_header(None)

    def _activated(self, _lb, row):
        text = self.literal.get_text().strip()
        self.popdown()
        self.on_pick(row.choice.make(text))

    def _literal(self):
        text = self.literal.get_text()
        self.popdown()
        self.on_literal(text)


class ExprEditor(Gtk.Box):
    """Edits one expression. *on_change(expr)* is called after each edit;
    *context()* returns (known tags, known variable keys)."""

    def __init__(self, expr: E.Expr, want: str, on_change, context=lambda: ((), ()), inheritance=False):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.add_css_class('expr-editor')
        self.expr, self.want, self.on_change, self.context = expr, want, on_change, context
        self.inheritance = inheritance  # offer direction, depth, from and origin
        self.wrap = Adw.WrapBox(child_spacing=3, line_spacing=4)
        self.append(self.wrap)
        self.status = Gtk.Label(xalign=0, wrap=True, css_classes=['caption', 'dim-label'])
        self.append(self.status)
        self._build()

    def set_expr(self, expr):
        self.expr = expr
        self._build()

    # -- rendering -------------------------------------------------------

    def _build(self):
        while (c := self.wrap.get_first_child()) is not None:
            self.wrap.remove(c)
        self._emit(self.expr, (), self.wrap, top=True)
        holes = E.has_holes(self.expr)
        t = E.type_of(self.expr, field_type)
        if holes:
            self.status.set_text('Fill in the … slots.')
        elif not E.compatible(t, self.want) and self.want != 'any':
            self.status.set_text(f'This gives {t}, but {self.want} is needed here.')
        else:
            self.status.set_text('')
        self.status.set_visible(bool(self.status.get_text()))

    def _chip(self, markup, kind, path, into):
        b = Gtk.Button(css_classes=['chip', f'chip-{kind}', 'flat'])
        lab = Gtk.Label(use_markup=True, ellipsize=Pango.EllipsizeMode.END, max_width_chars=30)
        lab.set_markup(markup)
        b.set_child(lab)
        b.connect('clicked', lambda btn: self._open(btn, path))
        into.append(b)
        return b

    def _text(self, text, into, css='expr-punct'):
        into.append(Gtk.Label(label=text, css_classes=[css], valign=Gtk.Align.CENTER))

    def _emit(self, e, path, into, top=False):
        esc = GLib.markup_escape_text
        if isinstance(e, E.Hole):
            self._chip('…', 'hole', path, into)
        elif isinstance(e, E.Lit):
            v = e.value
            text = ('true' if v else 'false') if isinstance(v, bool) else \
                f'“{v}”' if isinstance(v, str) else f'{v:g}' if isinstance(v, float) else str(v)
            self._chip(f'<tt>{esc(text)}</tt>', 'lit', path, into)
        elif isinstance(e, E.Field):
            ns, _, name = e.key.partition('.')
            self._chip(f'<span alpha="70%">{esc(ns)}.</span><b>{esc(name)}</b>', 'field', path, into)
        elif isinstance(e, E.TagRef):
            self._chip(f'<span alpha="70%">tagged</span> <b>#{esc(e.tag)}</b>', 'tag', path, into)
        elif isinstance(e, E.Var):
            self._chip(f'<i><b>{esc(E.var_label(e))}</b></i>', 'var', path, into)
        elif isinstance(e, E.At):
            group = self._group(into, 'at')
            self._emit(e.body, path + (0,), group)
            self._chip('<b>of</b>', 'op', path, group)
            self._emit(e.node, path + (1,), group)
        elif isinstance(e, E.Call):
            group = self._group(into, 'call')
            self._chip(f'<b>{esc(e.fn)}</b>', 'fn', path, group)
            self._text('(', group)
            f = E.FUNCTIONS.get(e.fn)
            n = max(len(e.args), len(f.params) if f else 0)
            for i in range(n):
                if i:
                    self._text(',', group)
                self._emit(e.args[i] if i < len(e.args) else E.Hole(), path + (i,), group)
            self._text(')', group)
        elif isinstance(e, E.Op):
            group = into if top else self._group(into, 'op')
            sym = E.OPS.get(e.op, ('', (), e.op))[2]
            if e.op == 'not':
                self._chip(f'<b>{sym}</b>', 'op', path, group)
                self._emit(e.args[0] if e.args else E.Hole(), path + (0,), group)
            else:
                self._emit(e.args[0] if e.args else E.Hole(), path + (0,), group)
                self._chip(f'<b>{esc(sym)}</b>', 'op', path, group)
                self._emit(e.args[1] if len(e.args) > 1 else E.Hole(), path + (1,), group)
        elif isinstance(e, E.Template):
            group = self._group(into, 'template')
            self._text('“', group)
            for i, part in enumerate(e.parts):
                if isinstance(part, str):
                    self._text_part(part, path + (i,), group)
                else:
                    self._emit(part, path + (i,), group)
            add = Gtk.MenuButton(icon_name='list-add-symbolic', css_classes=['flat', 'chip-add'],
                                 tooltip_text='Add Text or a Field', valign=Gtk.Align.CENTER)
            add.set_popover(self._template_add(path, e))
            group.append(add)
            self._text('”', group)

    def _group(self, into, kind):
        g = Adw.WrapBox(child_spacing=2, line_spacing=2, css_classes=['expr-group', f'expr-{kind}'])
        into.append(g)
        return g

    def _text_part(self, text, path, into):
        b = self._chip(f'<tt>{GLib.markup_escape_text(text) or "␣"}</tt>', 'text', path, into)
        b.set_tooltip_text('Edit text')

    # -- editing ---------------------------------------------------------

    def _set(self, new):
        self.expr = new
        self._build()
        self.on_change(new)

    def _put(self, path, node):
        self._set(replace_at(self.expr, path, node))

    def _open(self, button, path):
        node = node_at(self.expr, path)
        if isinstance(node, str):
            return self._edit_text(button, path, node)
        want = slot_type(self.expr, path, self.want)
        pop = Chooser(self._choices(node, want), lambda n: self._put(path, n),
                      lambda text: self._put(path, self._literal(text, want)), want, node)
        pop.set_parent(button)
        pop.connect('closed', lambda p: GLib.idle_add(p.unparent))
        self.chooser = pop  # the last one opened (tests drive it)
        pop.popup()

    def _edit_text(self, button, path, text):
        pop = Gtk.Popover()
        box = Gtk.Box(spacing=6, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        entry = Gtk.Entry(text=text, width_chars=24)
        box.append(entry)
        rm = Gtk.Button(icon_name='user-trash-symbolic', tooltip_text='Remove', css_classes=['flat'])
        box.append(rm)
        pop.set_child(box)

        def apply(*_):
            pop.popdown()
            self._put(path, entry.get_text())

        def remove(*_):
            pop.popdown()
            parent_path, i = path[:-1], path[-1]
            t = node_at(self.expr, parent_path)
            parts = list(t.parts)
            del parts[i]
            self._put(parent_path, E.Template(tuple(parts)))

        entry.connect('activate', apply)
        rm.connect('clicked', remove)
        pop.set_parent(button)
        pop.connect('closed', lambda p: (apply() if entry.get_text() != text else None,
                                         GLib.idle_add(p.unparent)))
        pop.popup()

    def _template_add(self, path, t: E.Template):
        """Popover to append text or a field to a template."""
        pop = Gtk.Popover()
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=6, margin_bottom=6,
                      margin_start=6, margin_end=6)
        for label, make in (('Text', lambda: '/'), ('Field or Value…', lambda: E.Hole('text'))):
            b = Gtk.Button(label=label, css_classes=['flat'])
            b.connect('clicked', lambda _b, m=make: (pop.popdown(), self._append_part(path, m())))
            box.append(b)
        pop.set_child(box)
        return pop

    def _append_part(self, path, part):
        t = node_at(self.expr, path)
        self._put(path, E.Template(t.parts + (part,)))

    @staticmethod
    def _literal(text, want):
        t = text.strip()
        if want in ('bool', 'any') and t.casefold() in ('true', 'false', 'yes', 'no'):
            return E.Lit(t.casefold() in ('true', 'yes'))
        if want in ('number', 'any', 'date'):
            try:
                f = float(t)
                if want != 'date' or not t.isdigit():
                    return E.Lit(int(f) if f.is_integer() and '.' not in t else f)
            except ValueError:
                pass
        return E.Lit(text)

    def _choices(self, node, want) -> list[_Choice]:
        out: list[_Choice] = []
        esc = GLib.markup_escape_text
        tags, variables = self.context()
        if want == 'field':
            for fi in X.all_fields(include_file=True):
                out.append(_Choice('Fields', f'<span alpha="70%">{esc(fi.namespace)}.</span><b>{esc(fi.name)}</b>',
                                   fi.label, lambda _t, k=fi.key: E.Field(k)))
            out.insert(0, _Choice('Variables', '<span alpha="70%">var.</span><b>…</b>',
                                  'A new variable: type its name above, then pick this',
                                  lambda _t: E.Field('var.' + _t.removeprefix('var.')) if _t else E.Hole('field'),
                                  'variable var new', always=True))
            for k in variables:
                out.append(_Choice('Variables', f'<span alpha="70%">var.</span><b>{esc(k[4:])}</b>', '',
                                   lambda _t, k=k: E.Field(k)))
            out.append(_Choice('Tags', '<span alpha="70%">tag</span> <b>#…</b>',
                               'Type the tag name above, then pick this',
                               lambda _t: E.TagRef(_t.lstrip('#')) if _t else E.Hole('field'), 'tag new',
                               always=True))
            for t in tags:
                out.append(_Choice('Tags', f'<span alpha="70%">tag</span> <b>#{esc(t)}</b>', '',
                                   lambda _t, t=t: E.TagRef(t), f'tag {t}'))
            return out
        if want in ('bool', 'any'):
            out.append(_Choice('Values', '<tt>true</tt>', '', lambda _t: E.Lit(True)))
            out.append(_Choice('Values', '<tt>false</tt>', '', lambda _t: E.Lit(False)))
        if want in ('text', 'any'):
            out.append(_Choice('Values', '<b>Text with fields</b>', 'e.g. Music/{artist}/{album}',
                               lambda _t: E.Template(('', E.Hole('text'))), 'template text fields'))
        if not isinstance(node, E.Hole):
            out.append(_Choice('Values', '<b>Clear</b>', 'Empty this slot', lambda _t: E.Hole(want), 'clear remove'))
        if isinstance(node, E.At):
            out.append(_Choice('Values', '<b>Remove “of”</b>', 'Evaluate it here again',
                               lambda _t: node.body, 'remove of unwrap'))
        # Context values: this, and for inheritance conditions the rest.
        for name, (vt, label, doc, inh) in E.VARS.items():
            if inh and not self.inheritance:
                continue
            if name == 'from':
                for idx, what in ((0, 'the node it would come from (nearest)'), (1, 'the one before that')):
                    if E.compatible('text', want):
                        out.append(_Choice('Context', f'<i><b>from[{idx}]</b></i>', f'Inheritance: {what}',
                                           lambda _t, i=idx: E.Var('from', i), f'from {idx} context'))
            if E.compatible(vt, want):
                out.append(_Choice('Context', f'<i><b>{esc(label)}</b></i>', doc,
                                   lambda _t, n=name: E.Var(n), f'{name} context {doc}'))
            elif want == 'bool':
                out.append(_Choice('Compare a value', f'<i><b>{esc(label)}</b></i> <b>=</b> …',
                                   f'{doc}; change = to <, ≥… after',
                                   lambda _t, n=name: E.Op('==', (E.Var(n), E.Hole())),
                                   f'{name} context compare {doc}'))
        cur = node if not isinstance(node, E.Hole) else E.Hole(want)
        if not isinstance(node, E.At):
            out.append(_Choice('Another file or folder', '… <b>of</b> <i>its folder</i>',
                               'Evaluate this at the folder it is in',
                               lambda _t, c=cur: E.At(E.Call('parent', (E.Var('this'),)), c),
                               'of parent folder another other'))
            if self.inheritance:
                out.append(_Choice('Another file or folder', '… <b>of</b> <i>from[0]</i>',
                                   'Evaluate this at the node the value would come from',
                                   lambda _t, c=cur: E.At(E.Var('from', 0), c), 'of from another'))
                out.append(_Choice('Another file or folder', '… <b>of</b> <i>origin</i>',
                                   'Evaluate this where the value started',
                                   lambda _t, c=cur: E.At(E.Var('origin'), c), 'of origin another'))
            out.append(_Choice('Another file or folder', '… <b>of</b> …',
                               'Evaluate this at a path you choose',
                               lambda _t, c=cur: E.At(E.Hole('text'), c), 'of another other path'))
        if isinstance(node, E.Op) and node.op != 'not':
            # Clicking an operator: swap it, keeping both sides.
            for op, (ret, params, sym) in E.OPS.items():
                if op != node.op and op != 'not' and E.compatible(ret, want):
                    out.append(_Choice('Change operator', f'… <b>{esc(sym)}</b> …', _OP_DOC.get(op, ''),
                                       lambda _t, o=op: E.Op(o, node.args), f'{op} {sym} change'))
        # Operators wrap what's in the slot.
        cur = node if not isinstance(node, E.Hole) else E.Hole()
        for op, (ret, params, sym) in E.OPS.items():
            if not E.compatible(ret, want):
                continue
            if op == 'not':
                out.append(_Choice('Operators', f'<b>not</b> …', 'The opposite', lambda _t, c=cur: E.Op('not', (c,)),
                                   'not negate'))
            else:
                out.append(_Choice('Operators', f'… <b>{esc(sym)}</b> …', _OP_DOC.get(op, ''),
                                   lambda _t, o=op, c=cur: E.Op(o, (c, E.Hole(E.OPS[o][1][1]))), f'{op} {sym}'))
        compare = want == 'bool'  # offer other values as the left side of a comparison
        for fi in X.all_fields(include_file=True):
            t = FIELD_TYPES.get(fi.type, 'any') if fi.key != 'file.path' else 'text'
            if compare and not E.compatible(t, want):
                out.append(_Choice('Compare a value', f'<span alpha="70%">{esc(fi.namespace)}.</span>'
                                   f'<b>{esc(fi.name)}</b> <b>=</b> …', f'{fi.label}; change = to <, ≥… after',
                                   lambda _t, k=fi.key: E.Op('==', (E.Field(k), E.Hole())),
                                   f'{fi.key} {fi.label} compare'))
            if E.compatible(t, want):
                out.append(_Choice(f'Fields: {fi.namespace}',
                                   f'<span alpha="70%">{esc(fi.namespace)}.</span><b>{esc(fi.name)}</b>'
                                   + ('  ✎' if fi.writable else ''),
                                   fi.label, lambda _t, k=fi.key: E.Field(k)))
        out.append(_Choice('Variables', '<span alpha="70%">var.</span><b>…</b>',
                           'A variable: type its name above, then pick this',
                           lambda _t: E.Field('var.' + _t.removeprefix('var.')) if _t else E.Hole(want),
                           'variable var new', always=True))
        for k in variables:
            out.append(_Choice('Variables', f'<span alpha="70%">var.</span><b>{esc(k[4:])}</b>', 'Set by a rule',
                               lambda _t, k=k: E.Field(k)))
        if want in ('bool', 'any'):
            out.append(_Choice('Tags', '<span alpha="70%">tagged</span> <b>#…</b>',
                               'Type the tag name above, then pick this',
                               lambda _t: E.TagRef(_t.lstrip('#')) if _t else E.Hole('bool'), 'tag new tagged',
                               always=True))
            for t in tags:
                out.append(_Choice('Tags', f'<span alpha="70%">tagged</span> <b>#{esc(t)}</b>', '',
                                   lambda _t, t=t: E.TagRef(t), f'tag {t}'))
        for name, f in sorted(E.FUNCTIONS.items(), key=lambda kv: (kv[1].category, kv[0])):
            if compare and not E.compatible(f.returns, want):
                sig = ', '.join(p for p, _t in f.params)
                out.append(_Choice('Compare a value', f'<b>{esc(name)}</b>({esc(sig)}) <b>=</b> …', f.doc,
                                   lambda _t, f=f: E.Op('==', (E.Call(f.name, tuple(E.Hole(t) for _p, t in f.params)),
                                                               E.Hole())),
                                   f'{name} {f.doc} compare'))
            if not E.compatible(f.returns, want):
                continue
            sig = ', '.join(p for p, _t in f.params)
            out.append(_Choice(f'Functions: {f.category}', f'<b>{esc(name)}</b>({esc(sig)})', f.doc,
                               lambda _t, f=f: E.Call(f.name, tuple(E.Hole(t) for _p, t in f.params)),
                               f'{name} {f.doc} {f.category}'))
        return out


_OP_DOC = {'and': 'Both are true', 'or': 'Either is true', '==': 'Equal (text ignores case)',
           '!=': 'Not equal', '<': 'Less than (dates: before)', '<=': 'At most', '>': 'More than (dates: after)',
           '>=': 'At least', '+': 'Add', '-': 'Subtract', '*': 'Multiply', '/': 'Divide',
           '~': 'Join as text'}

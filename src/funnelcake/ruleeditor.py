# SPDX-License-Identifier: GPL-3.0-or-later
"""Side panel that edits the selected statement with ordinary widgets.

Conditions and actions are frozen values, so every edit builds a new one
and puts it in place of the old in the statement's list. Then ``changed``
is emitted, and the window re-describes the row and re-evaluates.
"""

from __future__ import annotations

import re

from gi.repository import Adw, GLib, GObject, Gtk

from .core import expr as E, extractors as X, program as P
from .expreditor import ExprEditor, field_type

FIELDS = (('name', 'Name'), ('path', 'Path'), ('mime', 'Type'), ('tagged', 'Tags'), ('size', 'Size'),
          ('field', 'Metadata'), ('expr', 'Expression'))
# Tests offered per field type, as (op, label).
FIELD_TESTS = {
    'str': (('exists', 'is set'), ('==', 'is'), ('contains', 'contains'), ('startswith', 'starts with'),
            ('endswith', 'ends with'), ('glob', 'matches glob'), ('regex', 'matches regex')),
    'list': (('exists', 'is set'), ('==', 'includes'), ('contains', 'has one containing'),
             ('glob', 'has one matching')),
    'int': (('exists', 'is set'), ('==', '='), ('<', '<'), ('<=', '≤'), ('>', '>'), ('>=', '≥')),
    'date': (('exists', 'is set'), ('<', 'before'), ('<=', 'on or before'), ('>', 'after'),
             ('>=', 'on or after'), ('==', 'is exactly'), ('startswith', 'within')),
    'bool': (('exists', 'is set'), ('==', 'is')),
}
FIELD_TESTS['float'] = FIELD_TESTS['int']
VALUE_HINTS = {'date': 'e.g. 2015, 2015-06 or 2015-06-30', 'bool': 'true or false',
               'int': 'a number', 'float': 'a number'}
UNITS = (('B', 1), ('KB', 1 << 10), ('MB', 1 << 20), ('GB', 1 << 30), ('TB', 1 << 40))
OPS = ((P.ADD, 'Add Tags'), (P.REMOVE, 'Remove Tags'), (P.CLEAR, 'Clear All Tags'), (P.STOP, 'Stop'),
       (P.SET, 'Set Field'))
SCOPES = ((P.SELF, 'Itself'), (P.CONTENTS, 'Everything inside'), (P.BOTH, 'Itself and everything inside'))
TARGETS = (('.', 'The matched item'), ('..', 'Its folder'), ('', 'Another path…'))
KINDS = (('any', 'Files and folders'), ('file', 'Files only'), ('dir', 'Folders only'))
INHERIT = (('', 'Don’t pass on'), ('down', '⤓ Down, into the contents'),
           ('up', '⤒ Up, to the folders it is in'), ('both', '⇅ Both ways'))


def parse_tags(text: str) -> tuple[str, ...]:
    out: dict[str, None] = {}
    for t in re.split(r'[\s,]+', text):
        t = t.strip().lstrip('#')
        if t:
            out[t] = None
    return tuple(out)


def _dropdown(items, selected_key, on_change, tooltip=None) -> Gtk.DropDown:
    keys = [k for k, _ in items]
    dd = Gtk.DropDown(model=Gtk.StringList.new([label for _, label in items]),
                      valign=Gtk.Align.CENTER, tooltip_text=tooltip)
    dd.set_selected(keys.index(selected_key) if selected_key in keys else 0)
    dd.connect('notify::selected', lambda d, _p: on_change(keys[d.get_selected()]))
    return dd


def _remove_button(tooltip, cb) -> Gtk.Button:
    b = Gtk.Button(icon_name='user-trash-symbolic', tooltip_text=tooltip, valign=Gtk.Align.CENTER,
                   css_classes=['flat', 'circular'])
    b.connect('clicked', lambda *_: cb())
    return b


def _entry(text, placeholder, on_change, mono=False) -> Gtk.Entry:
    e = Gtk.Entry(text=text, placeholder_text=placeholder, hexpand=True)
    if mono:
        e.add_css_class('monospace')
    e.connect('changed', lambda w: on_change(w.get_text()))
    return e


def default_condition(field: str) -> P.Condition:
    return {
        'name': lambda: P.NameMatch('*'),
        'path': lambda: P.PathMatch('**'),
        'mime': lambda: P.MimeMatch('image/*'),
        'tagged': lambda: P.Tagged(()),
        'size': lambda: P.SizeCompare('>=', 1 << 20),
        'field': lambda: P.FieldMatch('audio.artist'),
        'expr': lambda: P.ExprCondition(E.Hole('bool')),
    }[field]()


def field_of(c: P.Condition) -> str | None:
    return {P.NameMatch: 'name', P.PathMatch: 'path', P.MimeMatch: 'mime',
            P.Tagged: 'tagged', P.SizeCompare: 'size', P.FieldMatch: 'field',
            P.ExprCondition: 'expr'}.get(type(c))


_catalog: list | None = None


def field_catalog():
    """Known fields for the picker: built-in file fields, then every
    extractor's, plus any key a loaded ruleset uses that no plugin knows."""
    global _catalog
    if _catalog is None:
        _catalog = X.all_fields(include_file=True)
    return _catalog


def field_info(key: str):
    return next((f for f in field_catalog() if f.key == key), None)


def _field_dropdown(selected: str, on_change) -> Gtk.DropDown:
    infos = list(field_catalog())
    if field_info(selected) is None:
        ns, _, name = selected.partition('.')
        infos.append(X.FieldInfo(selected, ns, name, 'str', f'{name} (no extractor installed)', False, ()))
    labels = [f'{fi.namespace} · {fi.label}' + ('  ✎' if fi.writable else '') for fi in infos]
    model = Gtk.StringList.new(labels)
    dd = Gtk.DropDown(model=model, enable_search=True, hexpand=True, valign=Gtk.Align.CENTER,
                      tooltip_text='Field (✎: can be written back to the file)')
    dd.set_expression(Gtk.PropertyExpression.new(Gtk.StringObject, None, 'string'))
    dd.set_search_match_mode(Gtk.StringFilterMatchMode.SUBSTRING)
    dd.set_selected(next(i for i, fi in enumerate(infos) if fi.key == selected))
    dd.connect('notify::selected', lambda d, _p: on_change(infos[d.get_selected()].key))
    return dd


class _Card(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                         margin_top=8, margin_bottom=8, margin_start=10, margin_end=6)


class ConditionEditor(_Card):
    """One condition. *put(new)* replaces it; *replace(new)* also asks the
    panel to rebuild this card (the field changed); *delete()* removes it."""

    def __init__(self, cond: P.Condition, put, replace, delete, context=lambda: ((), ())):
        super().__init__()
        self.cond, self.put = cond, put
        # Edits accumulate here and are applied once they form a valid
        # condition, so e.g. switching to regex before fixing the pattern
        # isn't lost.
        self.pending = {k: getattr(cond, k) for k in getattr(cond, '__dataclass_fields__', {})}
        field = field_of(cond)
        top = Gtk.Box(spacing=6)
        self.append(top)
        if field is None:  # composite or other conditions from older rulesets
            from .core import describe as D
            from .tokens import markup
            lab = Gtk.Label(use_markup=True, xalign=0, wrap=True, hexpand=True)
            lab.set_markup(markup(D.condition(cond)))
            top.append(lab)
            top.append(_remove_button('Remove Condition', delete))
            return
        top.append(_dropdown(FIELDS, field, lambda f: f != field and replace(default_condition(f)),
                             'What to test'))
        verb = self._verb(field)
        if verb:
            top.append(verb)
        top.append(Gtk.Box(hexpand=True))
        neg = Gtk.ToggleButton(label='Not', active=cond.negate, valign=Gtk.Align.CENTER,
                               tooltip_text='Match items that do not meet this condition')
        neg.connect('toggled', lambda b: self._set(negate=b.get_active()))
        top.append(neg)
        top.append(_remove_button('Remove Condition', delete))

        body = Gtk.Box(spacing=6)
        self.append(body)
        if field in ('name', 'path'):
            hint = ('Glob, e.g. *.{jpg,png}' if field == 'name' else
                    'Glob relative to the scope, e.g. home/*/Documents/**')
            self.entry = _entry(cond.pattern, hint, lambda t: self._set(pattern=t), mono=True)
            body.append(self.entry)
            body.append(_dropdown((('glob', 'Glob'), ('regex', 'Regex')), cond.syntax,
                                  lambda s: self._set(syntax=s), 'Pattern syntax'))
        elif field == 'mime':
            body.append(_entry(cond.pattern, 'Mime type glob, e.g. {audio,video}/*',
                               lambda t: self._set(pattern=t), mono=True))
        elif field == 'tagged':
            body.append(_entry(' '.join(cond.tags), 'Tags, separated by spaces or commas',
                               lambda t: self._set(tags=parse_tags(t))))
        elif field == 'expr':
            body.set_orientation(Gtk.Orientation.VERTICAL)
            body.append(ExprEditor(cond.expr, 'bool', lambda e: self._set(expr=e), context))
        elif field == 'field':
            fi = field_info(cond.field)
            ftype = fi.type if fi else 'str'
            tests = FIELD_TESTS.get(ftype, FIELD_TESTS['str'])
            body.set_orientation(Gtk.Orientation.VERTICAL)
            body.append(_field_dropdown(cond.field, lambda k: k != cond.field and replace(
                P.FieldMatch(k, 'exists', '', cond.negate))))
            line = Gtk.Box(spacing=6)
            body.append(line)
            op = cond.op if cond.op in dict(tests) else 'exists'
            line.append(_dropdown(tests, op, self._set_field_op, 'Test'))
            self.value = _entry(cond.value, VALUE_HINTS.get(ftype, 'value'), lambda t: self._set(value=t))
            self.value.set_visible(op != 'exists')
            line.append(self.value)
        elif field == 'size':
            unit, mult = next(((u, m) for u, m in reversed(UNITS) if cond.bytes % m == 0 and cond.bytes >= m),
                              UNITS[0])
            self.size = Gtk.SpinButton.new_with_range(0, 1 << 40, 1)
            self.size.set_digits(0)
            self.size.set_value(cond.bytes / mult)
            self.size.set_hexpand(True)
            self.unit = mult
            self.size.connect('value-changed', lambda *_: self._set_size())
            body.append(self.size)
            body.append(_dropdown(tuple((u, u) for u, _ in UNITS), unit,
                                  lambda u: self._set_unit(dict(UNITS)[u])))
        self.error = Gtk.Label(xalign=0, wrap=True, visible=False, css_classes=['error', 'caption'])
        self.append(self.error)

    def _verb(self, field):
        c = self.cond
        if field == 'name':
            return _dropdown(((True, 'is'), (False, 'contains')), c.anchored,
                             lambda a: self._set(anchored=a), 'Whole name, or anywhere in it')
        if field == 'path':
            return _dropdown(((True, 'anchored'), (False, 'anywhere')), c.anchored,
                             lambda a: self._set(anchored=a),
                             'Anchored at the start of the scope (the scanned root, or the folder a '
                             'parent rule matched), or matching at any depth')
        if field == 'tagged':
            return _dropdown((('any', 'any of'), ('all', 'all of')), c.mode,
                             lambda m: self._set(mode=m))
        if field == 'size':
            return _dropdown((('>=', 'at least'), ('<', 'less than')), c.op, lambda o: self._set(op=o))
        if field == 'field':
            return None  # the test sits after the field picker, in the body
        return None

    def _set_field_op(self, op):
        self.value.set_visible(op != 'exists')
        self._set(op=op)

    def _set_unit(self, mult):
        self.unit = mult
        self._set_size()

    def _set_size(self):
        self._set(bytes=int(self.size.get_value() * self.unit))

    def _set(self, **changes):
        c = self.cond
        self.pending.update(changes)
        fields = dict(self.pending)
        try:
            new = type(c)(**fields)
            err = None
        except (ValueError, re.error) as e:
            new, err = None, str(e)
        if hasattr(self, 'error'):
            self.error.set_visible(bool(err))
            self.error.set_text(err or '')
        if new is not None:
            self.cond = new
            self.put(new)


class ActionEditor(_Card):
    def __init__(self, action: P.Action, put, delete, rebuild, context=lambda: ((), ())):
        super().__init__()
        self.action, self.put, self.rebuild = action, put, rebuild
        top = Gtk.Box(spacing=6)
        self.append(top)
        top.append(_dropdown(OPS, action.op, self._set_op, 'What to do'))
        top.append(Gtk.Box(hexpand=True))
        top.append(_remove_button('Remove Action', delete))
        self.tags = _entry(' '.join(action.tags), 'Tags, separated by spaces or commas',
                           lambda t: self._set(tags=parse_tags(t)))
        self.append(self.tags)
        if action.op == P.SET:
            self._set_editors(action, context)

        grid = Gtk.Grid(column_spacing=6, row_spacing=6)
        self.append(grid)
        grid.attach(Gtk.Label(label='Apply to', xalign=0, css_classes=['dim-label']), 0, 0, 1, 1)
        preset = action.target if action.target in ('.', '..') else ''
        self.target_dd = _dropdown(TARGETS, preset, self._set_target_preset)
        self.target_dd.set_hexpand(True)
        grid.attach(self.target_dd, 1, 0, 1, 1)
        self.target_entry = _entry(action.target if preset == '' else '', 'Relative path, e.g. ../build',
                                   lambda t: self._set(target=t.strip() or '.'), mono=True)
        self.target_entry.set_visible(preset == '')
        grid.attach(self.target_entry, 1, 1, 1, 1)
        grid.attach(Gtk.Label(label='Scope', xalign=0, css_classes=['dim-label']), 0, 2, 1, 1)
        scope = _dropdown(SCOPES, action.scope, lambda s: self._set(scope=s))
        scope.set_hexpand(True)
        grid.attach(scope, 1, 2, 1, 1)
        if action.op in (P.ADD, P.SET):
            self._inherit_editors(grid, action, context)
        self._sync()

    def _inherit_editors(self, grid, a, context):
        h = a.inherit
        grid.attach(Gtk.Label(label='Pass on', xalign=0, css_classes=['dim-label']), 0, 3, 1, 1)
        dd = _dropdown(INHERIT, h.direction if h else '', self._set_direction,
                       'Let other files and folders inherit what this sets, when they are read')
        dd.set_hexpand(True)
        grid.attach(dd, 1, 3, 1, 1)
        if h is None:
            return
        grid.attach(Gtk.Label(label='Levels', xalign=0, css_classes=['dim-label']), 0, 4, 1, 1)
        depth = Gtk.SpinButton.new_with_range(0, 99, 1)
        depth.set_value(h.depth)
        depth.set_tooltip_text('How many folder levels it may pass; 0 for no limit')
        depth.connect('value-changed', lambda w: self._set_inherit(depth=int(w.get_value())))
        row = Gtk.Box(spacing=6)
        row.append(depth)
        self.depth_hint = Gtk.Label(xalign=0, css_classes=['dim-label', 'caption'])
        row.append(self.depth_hint)
        grid.attach(row, 1, 4, 1, 1)
        self._depth_hint(h.depth)
        self.append(Gtk.Label(label='Only while', xalign=0, css_classes=['dim-label', 'caption']))
        self.cond_ed = ExprEditor(h.cond or E.Hole('bool'), 'bool', self._set_cond, context, inheritance=True)
        self.append(self.cond_ed)
        self.append(Gtk.Label(
            label='Tested at each node it would pass to: where it’s false, that node and everything '
                  'beyond it don’t inherit. this is that node, from[0] the one it would come from, '
                  'origin where it started, depth how far it has come. Leave empty to always pass on.',
            xalign=0, wrap=True, css_classes=['caption', 'dim-label']))

    def _depth_hint(self, n):
        if getattr(self, 'depth_hint', None) is not None:
            self.depth_hint.set_text('no limit' if n == 0 else f'level{"s" if n != 1 else ""}')

    def _set_direction(self, key):
        h = self.action.inherit
        new = None if not key else P.Inherit(key, h.depth if h else 0, h.cond if h else None)
        rebuild = (h is None) != (new is None)
        self._set(inherit=new)
        if rebuild:
            GLib.idle_add(lambda: self.rebuild() and False)

    def _set_inherit(self, **changes):
        h = self.action.inherit
        if h is None:
            return
        d = {'direction': h.direction, 'depth': h.depth, 'cond': h.cond}
        d.update(changes)
        if 'depth' in changes:
            self._depth_hint(d['depth'])
        self._set(inherit=P.Inherit(**d))

    def _set_cond(self, e):
        self._set_inherit(cond=None if isinstance(e, E.Hole) else e)

    def _set_editors(self, a, context):
        self.append(Gtk.Label(label='Field', xalign=0, css_classes=['dim-label', 'caption']))
        self.field_ed = ExprEditor(E.Field(a.field) if a.field else E.Hole('field'), 'field',
                                   self._set_field, context)
        self.append(self.field_ed)
        self.append(Gtk.Label(label='Value', xalign=0, css_classes=['dim-label', 'caption']))
        want = field_type(a.field) if a.field else 'any'
        self.append(ExprEditor(a.value or E.Hole(want), 'any' if want in ('any', 'text') else want,
                               lambda e: self._set(value=e), context))
        fi = field_info(a.field) if a.field else None
        if fi is not None and fi.writable:
            warn = Gtk.Label(
                label='✎ This field can be written back to files. Setting it plans a write; '
                      'files only change when you apply the plan.',
                xalign=0, wrap=True, css_classes=['caption', 'warning'])
            self.append(warn)
        elif a.field and not a.field.startswith('var.') and fi is not None:
            self.append(Gtk.Label(label='Kept by Funnelcake only: this field can’t be written to files.',
                                  xalign=0, wrap=True, css_classes=['caption', 'dim-label']))

    def _set_field(self, e):
        key = e.key if isinstance(e, E.Field) else ''
        self._set(field=key)
        GLib.idle_add(lambda: self.rebuild() and False)  # value type and warning depend on it

    def _set_op(self, op):
        was = self.action.op
        if op == P.SET and was != P.SET:
            self._set(op=op, field='var.value', value=E.Hole('any'))
        else:
            self._set(op=op)
        if (op == P.SET) != (was == P.SET) or (op in (P.ADD, P.SET)) != (was in (P.ADD, P.SET)):
            GLib.idle_add(lambda: self.rebuild() and False)

    def _set_target_preset(self, key):
        self.target_entry.set_visible(key == '')
        if key:
            self._set(target=key)
        else:
            self.target_entry.grab_focus()
            self._set(target=self.target_entry.get_text().strip() or '.')

    def _sync(self):
        self.tags.set_visible(self.action.op in (P.ADD, P.REMOVE))

    def _set(self, **changes):
        a = self.action
        fields = {'op': a.op, 'tags': a.tags, 'target': a.target, 'scope': a.scope,
                  'field': a.field, 'value': a.value, 'inherit': a.inherit}
        fields.update(changes)
        if fields['op'] not in (P.ADD, P.SET):
            fields['inherit'] = None
        if fields['op'] != P.SET:
            fields['field'], fields['value'] = '', None
        if fields['op'] in (P.CLEAR, P.STOP, P.SET):
            fields['tags'] = ()
        elif not fields['tags']:
            fields['tags'] = parse_tags(self.tags.get_text())
        self.action = P.Action(**fields)
        self._sync()
        self.put(self.action)


class RuleEditor(Gtk.Box):
    __gtype_name__ = 'FunnelcakeRuleEditor'
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'structure-changed': (GObject.SignalFlags.RUN_FIRST, None, ()),  # rows appear or vanish
        'close': (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self):
        super().__init__()
        # Built from the window template, so constructor properties are
        # ignored: set them explicitly.
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.add_css_class('rule-editor')
        self.stmt: P.Statement | None = None
        #: () -> (known tags, known variable keys), for expression editors
        self.context = lambda: ((), ())
        header = Gtk.Box(spacing=6, margin_start=12, margin_end=6, margin_top=6, margin_bottom=6)
        self.title = Gtk.Label(xalign=0, hexpand=True, css_classes=['heading'])
        header.append(self.title)
        close = Gtk.Button(icon_name='window-close-symbolic', tooltip_text='Done (Esc)',
                           css_classes=['flat', 'circular'])
        close.connect('clicked', lambda *_: self.emit('close'))
        header.append(close)
        self.append(header)
        self.append(Gtk.Separator())
        self.scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(self.scroller)

    def set_statement(self, stmt: P.Statement | None):
        self.stmt = stmt
        if stmt is None:
            self.scroller.set_child(None)
            return
        vadj = self.scroller.get_vadjustment().get_value()
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                       margin_start=12, margin_end=12, margin_top=12, margin_bottom=18)
        self.title.set_text('Group' if isinstance(stmt, P.Group) else 'Rule')

        about = Adw.PreferencesGroup()
        note = Adw.EntryRow(title='Note', text=stmt.note)
        note.connect('changed', lambda r: self._note(r.get_text()))
        about.add(note)
        page.append(about)

        if isinstance(stmt, P.If):
            self.title.set_text('If')
            cond = Adw.PreferencesGroup(
                title='Condition',
                description='The rules inside run for the items in scope where this is true; the '
                            'else branch runs for the rest.')
            cond.add(ExprEditor(stmt.cond, 'bool', self._set_if_cond, self.context))
            page.append(cond)
            branches = Adw.PreferencesGroup()
            sw = Adw.SwitchRow(title='Else branch', subtitle='Rules for items where the condition is false',
                               active=stmt.has_else)
            sw.connect('notify::active', lambda r, _p: self._set_attr('has_else', r.get_active(), structure=True))
            branches.add(sw)
            page.append(branches)
            add = Adw.PreferencesGroup()
            add.add(self._action_row('Add Rule Inside', 'win.stmt-add-child', stmt.uid))
            page.append(add)
        elif isinstance(stmt, P.Rule):
            page.append(self._match_group(stmt))
            page.append(self._actions_group(stmt))
            sub = Adw.PreferencesGroup(
                title='Subrules',
                description='Subrules run right after this rule, only inside what it matched. '
                            'Anchored paths in them start at each matched folder.')
            sub.add(self._action_row('Add Subrule', 'win.stmt-add-child', stmt.uid))
            page.append(sub)
        else:
            grp = Adw.PreferencesGroup(description='A group runs its rules in order. Disable it to turn '
                                                   'them all off at once.')
            grp.add(self._action_row('Add Rule Inside', 'win.stmt-add-child', stmt.uid))
            page.append(grp)
        self.scroller.set_child(page)
        GLib.idle_add(lambda: self.scroller.get_vadjustment().set_value(vadj) and False)

    def _action_row(self, label, action, uid):
        b = Gtk.Button(label=label, halign=Gtk.Align.START, action_name=action,
                       action_target=GLib.Variant('s', uid))
        b.add_css_class('pill')
        return b

    def _note(self, text):
        self.stmt.note = text
        self.emit('changed')

    def _match_group(self, r: P.Rule):
        g = Adw.PreferencesGroup(title='Match', description='Which items in the scope this rule picks.')
        kinds = Adw.ComboRow(title='Applies to', model=Gtk.StringList.new([lab for _, lab in KINDS]))
        kinds.set_selected([k for k, _ in KINDS].index(r.kinds))
        kinds.connect('notify::selected', lambda row, _p: self._set_attr('kinds', KINDS[row.get_selected()][0]))
        g.add(kinds)
        if len(r.conditions) > 1:
            comb = Adw.ComboRow(title='Combine conditions',
                                model=Gtk.StringList.new(['All must match', 'Any may match']))
            comb.set_selected(1 if r.match == 'any' else 0)
            comb.connect('notify::selected',
                         lambda row, _p: self._set_attr('match', 'any' if row.get_selected() else 'all'))
            g.add(comb)
        for i, c in enumerate(r.conditions):
            g.add(ConditionEditor(c, lambda new, i=i: self._put_cond(i, new),
                                  lambda new, i=i: self._put_cond(i, new, rebuild=True),
                                  lambda i=i: self._del_cond(i), self.context))
        if not r.conditions:
            g.add(Gtk.Label(label='No conditions: matches everything in scope.', xalign=0,
                            margin_top=8, margin_bottom=8, margin_start=12, css_classes=['dim-label']))
        g.set_header_suffix(self._add_menu('Add Condition', [(lab, f) for f, lab in FIELDS], self._add_cond))
        return g

    def _actions_group(self, r: P.Rule):
        g = Adw.PreferencesGroup(title='Actions',
                                 description='What to do to each match, or to a path relative to it.')
        for i, a in enumerate(r.actions):
            g.add(ActionEditor(a, lambda new, i=i: self._put_action(i, new), lambda i=i: self._del_action(i),
                               lambda: self.set_statement(self.stmt), self.context))
        if not r.actions:
            g.add(Gtk.Label(label='No actions yet.', xalign=0, margin_top=8, margin_bottom=8,
                            margin_start=12, css_classes=['dim-label']))
        g.set_header_suffix(self._add_menu('Add Action', [(lab, op) for op, lab in OPS], self._add_action))
        return g

    def _add_menu(self, tooltip, items, cb):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        pop = Gtk.Popover(child=box)
        for label, key in items:
            b = Gtk.Button(label=label, css_classes=['flat'])
            b.get_child().set_xalign(0)
            b.connect('clicked', lambda _b, k=key: (pop.popdown(), cb(k)))
            box.append(b)
        return Gtk.MenuButton(icon_name='list-add-symbolic', tooltip_text=tooltip, popover=pop,
                              css_classes=['flat'], valign=Gtk.Align.CENTER)

    # -- edits -----------------------------------------------------------

    def _set_attr(self, name, value, structure=False):
        setattr(self.stmt, name, value)
        self.emit('structure-changed' if structure else 'changed')

    def _set_if_cond(self, e):
        self.stmt.cond = e
        self.emit('changed')

    def _put_cond(self, i, new, rebuild=False):
        self.stmt.conditions[i] = new
        self.emit('changed')
        if rebuild:
            GLib.idle_add(lambda: self.set_statement(self.stmt) and False)

    def _del_cond(self, i):
        del self.stmt.conditions[i]
        self.emit('changed')
        self.set_statement(self.stmt)

    def _add_cond(self, field):
        self.stmt.conditions.append(default_condition(field))
        self.emit('changed')
        self.set_statement(self.stmt)

    def _put_action(self, i, new):
        self.stmt.actions[i] = new
        self.emit('changed')

    def _del_action(self, i):
        del self.stmt.actions[i]
        self.emit('changed')
        self.set_statement(self.stmt)

    def _add_action(self, op):
        self.stmt.actions.append(P.Action(op, ()))
        self.emit('changed')
        self.set_statement(self.stmt)

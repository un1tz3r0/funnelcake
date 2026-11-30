# SPDX-License-Identifier: GPL-3.0-or-later
"""The rule list: the program as indented rows, with ``{ }`` around blocks.

Each statement is one row: drag handle, enable checkbox, a plain-language
sentence, and how many paths it affected. A statement with children (and
every group) also gets a closing ``}`` row. Outline guides down the left
show nesting, coloured by the kind of block.

Drag a row by its handle and drop it on another row: on the top part to
place it before, the bottom part after, and the middle to make it a
subrule. Dropping on the top half of a ``}`` row appends to that block;
on an ``} else {`` row, the top half appends to the if-branch and the
bottom half starts the else-branch.
"""

from __future__ import annotations

from gi.repository import Gdk, GLib, GObject, Gtk

from .core import describe as D, program as P
from .tokens import markup

INDENT = 18
GUIDE_RGB = {'rule': (0.21, 0.52, 0.89), 'group': (0.57, 0.34, 0.74), 'if': (0.90, 0.57, 0.04)}


def _kind(s: P.Statement) -> str:
    return 'group' if isinstance(s, P.Group) else 'if' if isinstance(s, P.If) else 'rule'


def _has_block(s: P.Statement) -> bool:
    return isinstance(s, (P.Group, P.If)) or bool(s.children)


class _Guides(Gtk.DrawingArea):
    """Vertical outline lines for each enclosing block. *ancestors* are the
    kinds of the enclosing blocks; *own* is this row's block, drawn from
    the middle down (opening row) or from the top to the middle (closing
    row)."""

    def __init__(self, ancestors: list[str], own: str | None, closing: bool):
        super().__init__()
        self.ancestors, self.own, self.closing = ancestors, own, closing
        depth = len(ancestors) + (1 if own else 0)
        self.set_content_width(max(depth * INDENT, 4))
        self.set_draw_func(self._draw)

    def _draw(self, _area, cr, w, h):
        cr.set_line_width(2)
        for i, kind in enumerate(self.ancestors):
            cr.set_source_rgba(*GUIDE_RGB[kind], 0.55)
            x = i * INDENT + INDENT / 2
            cr.move_to(x, 0)
            cr.line_to(x, h)
            cr.stroke()
        if self.own:
            cr.set_source_rgba(*GUIDE_RGB[self.own], 0.9)
            x = len(self.ancestors) * INDENT + INDENT / 2
            if self.closing == 'else':
                cr.move_to(x, 0)
                cr.line_to(x, h)
                cr.move_to(x, h / 2)
                cr.line_to(x + INDENT / 2, h / 2)
            elif self.closing:
                cr.move_to(x, 0)
                cr.line_to(x, h / 2)
                cr.line_to(x + INDENT / 2, h / 2)
            else:
                cr.move_to(x + INDENT / 2, h / 2)
                cr.line_to(x, h / 2)
                cr.line_to(x, h)
            cr.stroke()


class StatementRow(Gtk.ListBoxRow):
    def __init__(self, rl: 'RuleList', stmt: P.Statement, ancestors: list[str], closing=False):
        super().__init__()
        self.stmt, self.closing, self.ancestors = stmt, closing, ancestors
        self.add_css_class('stmt-row')
        self.add_css_class(f'stmt-{_kind(stmt)}')
        box = Gtk.Box(spacing=6, margin_end=6)
        self.set_child(box)

        handle = Gtk.Image(icon_name='list-drag-handle-symbolic', margin_start=6,
                           tooltip_text='Drag to move' if not closing else None)
        handle.add_css_class('drag-handle')
        handle.set_opacity(0 if closing else 1)
        box.append(handle)
        own = _kind(stmt) if _has_block(stmt) else None
        box.append(_Guides(ancestors, own, closing))

        if closing:
            self.set_selectable(False)
            self.set_activatable(False)
            label = Gtk.Label(label='} else {' if closing == 'else' else '}', xalign=0, hexpand=True,
                              margin_top=2, margin_bottom=2)
            label.add_css_class('brace')
            box.append(label)
            add = Gtk.Button(icon_name='list-add-symbolic',
                             tooltip_text='Add a Rule to the Else Branch' if closing == 'else' else 'Add a Rule Here',
                             valign=Gtk.Align.CENTER, css_classes=['flat', 'circular', 'add-here'])
            add.connect('clicked', lambda *_: rl.emit('add-requested', stmt.uid,
                                                      'else' if closing == 'else' else 'end'))
            box.append(add)
        else:
            check = Gtk.CheckButton(active=stmt.enabled, valign=Gtk.Align.CENTER,
                                    tooltip_text='Enabled')
            check.connect('toggled', self._on_toggled, rl)
            box.append(check)
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True,
                           margin_top=6, margin_bottom=6, valign=Gtk.Align.CENTER)
            e = GLib.markup_escape_text
            brace = ' <span font_family="monospace" weight="bold" alpha="55%">{</span>'
            if stmt.note or isinstance(stmt, P.Group):  # an If shows its note above the condition
                title = Gtk.Label(use_markup=True, xalign=0, wrap=True)
                title.set_markup(f'<b>{e(stmt.note or "Group")}</b>'
                                 + (brace if isinstance(stmt, P.Group) else ''))
                text.append(title)
            if isinstance(stmt, (P.Rule, P.If)):
                # Wrap between words only, so patterns stay in one piece.
                self.sentence = Gtk.Label(use_markup=True, xalign=0, wrap=True, wrap_mode=0)
                tail = brace if _has_block(stmt) else ''
                self.sentence.set_markup(markup(D.statement(stmt)) + tail)
                text.append(self.sentence)
            box.append(text)
            self.count = Gtk.Label(valign=Gtk.Align.CENTER)
            self.count.add_css_class('caption')
            self.count.add_css_class('numeric')
            self.count.add_css_class('dim-label')
            box.append(self.count)
            menu = Gtk.MenuButton(icon_name='view-more-symbolic', valign=Gtk.Align.CENTER,
                                  css_classes=['flat'], tooltip_text='More',
                                  menu_model=rl.row_menu(stmt))
            box.append(menu)
            if not stmt.enabled:
                text.add_css_class('disabled')

            src = Gtk.DragSource(actions=Gdk.DragAction.MOVE)
            src.connect('prepare', lambda *_: Gdk.ContentProvider.new_for_value(stmt.uid))
            src.connect('drag-begin', lambda s, _d: s.set_icon(
                Gtk.WidgetPaintable.new(self), 0, 0))
            handle.add_controller(src)

        drop = Gtk.DropTarget.new(GObject.TYPE_STRING, Gdk.DragAction.MOVE)
        drop.connect('motion', self._on_motion)
        drop.connect('leave', lambda *_: self._mark(None))
        drop.connect('drop', self._on_drop, rl)
        self.add_controller(drop)

    def _on_toggled(self, check, rl):
        self.stmt.enabled = check.get_active()
        rl.emit('changed')

    def drop_position(self, y: float) -> str:
        h = max(self.get_height(), 1)
        if self.closing == 'else':
            return 'end' if y < h / 2 else 'else'
        if self.closing:
            return 'end-else' if y < h / 2 and isinstance(self.stmt, P.If) and self.stmt.has_else \
                else 'end' if y < h / 2 else 'after'
        if y < h * 0.3:
            return 'before'
        # The bottom of a leaf is "after"; of an opening row, "first inside".
        if y > h * 0.7 and not _has_block(self.stmt):
            return 'after'
        return 'into'

    def _mark(self, where):
        for c in ('drop-before', 'drop-after', 'drop-into'):
            self.remove_css_class(c)
        if where:
            self.add_css_class({'before': 'drop-before', 'after': 'drop-after', 'into': 'drop-into',
                                'end': 'drop-before', 'end-else': 'drop-before',
                                'else': 'drop-after'}[where])

    def _on_motion(self, _t, _x, y):
        self._mark(self.drop_position(y))
        return Gdk.DragAction.MOVE

    def _on_drop(self, _t, uid, _x, y, rl):
        where = self.drop_position(y)
        self._mark(None)
        GLib.idle_add(lambda: rl.emit('move-requested', uid, self.stmt.uid, where) and False)
        return True

    def set_effect(self, eff: P.Effect | None, running: bool):
        if self.closing or isinstance(self.stmt, P.Group):
            return
        if isinstance(self.stmt, P.If):
            self.count.set_text('' if eff is None else f'{len(eff.matched):,}' + ('…' if eff.pending else ''))
            self.count.set_tooltip_text(None if eff is None else f'True for {len(eff.matched):,}')
            return
        if eff is None:
            self.count.set_text('' if running or not self.stmt.enabled else '–')
            self.count.set_tooltip_text(None)
            return
        n = len(eff.affected) if self.stmt.actions else len(eff.matched)
        sets = sum(len(v) for v in eff.assigned.values())
        inh = len(frozenset().union(*eff.inherited.values()) - eff.affected) if eff.inherited else 0
        pend = '…' if eff.pending else ''
        self.count.set_text(f'{n:,}{pend}' + (f' ⤓{inh:,}' if inh else ''))
        tip = [f'Matched {len(eff.matched):,}']
        if self.stmt.actions:
            tip.append(f'affected {len(eff.affected):,}')
        if eff.n_added or eff.n_removed:
            tip.append(f'tags +{eff.n_added:,} −{eff.n_removed:,}')
        if sets:
            tip.append(f'set {sets:,} values')
        if inh:
            tip.append(f'{inh:,} more inherit')
        if eff.pending:
            tip.append(f'{len(eff.pending):,} waiting for file details')
        self.count.set_tooltip_text(' · '.join(tip))


class RuleList(Gtk.ListBox):
    __gtype_name__ = 'FunnelcakeRuleList'
    __gsignals__ = {
        'changed': (GObject.SignalFlags.RUN_FIRST, None, ()),
        'selected': (GObject.SignalFlags.RUN_FIRST, None, (str,)),          # uid or ''
        'move-requested': (GObject.SignalFlags.RUN_FIRST, None, (str, str, str)),
        'add-requested': (GObject.SignalFlags.RUN_FIRST, None, (str, str)),  # target uid, where
    }

    def __init__(self):
        super().__init__()
        self.set_selection_mode(Gtk.SelectionMode.SINGLE)  # template-built: set, don't pass
        self.add_css_class('rule-list')
        self.program: list[P.Statement] = []
        self._rows: dict[str, StatementRow] = {}
        self._effects: dict[str, P.Effect] = {}
        self._quiet = False
        self.connect('row-selected', self._on_row_selected)
        self.set_placeholder(Gtk.Label(label='No rules yet. Add one with ＋ above.',
                                       margin_top=24, css_classes=['dim-label']))

    def row_menu(self, stmt: P.Statement):
        from gi.repository import Gio
        m = Gio.Menu()
        uid = GLib.Variant('s', stmt.uid)
        add = Gio.Menu()
        for label, action in (('Add Rule Below', 'win.stmt-add-below'),
                              ('Add Subrule', 'win.stmt-add-child'),
                              ('Add Group Below', 'win.stmt-add-group-below'),
                              ('Add If Below', 'win.stmt-add-if-below')):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value(action, uid)
            add.append_item(item)
        m.append_section(None, add)
        edit = Gio.Menu()
        for label, action in (('Wrap in Group', 'win.stmt-wrap'),
                              ('Duplicate', 'win.stmt-duplicate'),
                              ('Move Up', 'win.stmt-up'), ('Move Down', 'win.stmt-down')):
            item = Gio.MenuItem.new(label, None)
            item.set_action_and_target_value(action, uid)
            edit.append_item(item)
        m.append_section(None, edit)
        rm = Gio.Menu()
        item = Gio.MenuItem.new('Delete', None)
        item.set_action_and_target_value('win.stmt-delete', uid)
        rm.append_item(item)
        m.append_section(None, rm)
        return m

    # -- building --------------------------------------------------------

    def set_program(self, program: list[P.Statement], selected: str | None = None):
        """Rebuild the rows. Cheap: programs are tens to hundreds of rows."""
        self.program = program
        self._quiet = True
        try:
            self.remove_all()
            self._rows = {}

            def add(stmts, ancestors):
                for s in stmts:
                    row = StatementRow(self, s, ancestors)
                    self._rows[s.uid] = row
                    self.append(row)
                    if _has_block(s):
                        add(s.children, ancestors + [_kind(s)])
                        if isinstance(s, P.If) and s.has_else:
                            self.append(StatementRow(self, s, ancestors, closing='else'))
                            add(s.else_children, ancestors + [_kind(s)])
                        self.append(StatementRow(self, s, ancestors, closing=True))

            add(program, [])
            self.set_effects(self._effects, False)
            if selected and selected in self._rows:
                self.select_row(self._rows[selected])
        finally:
            self._quiet = False

    def refresh_row(self, uid: str):
        """Re-describe one statement after an edit, keeping list and scroll
        position. Its closing row, if any, is unchanged."""
        old = self._rows.get(uid)
        if old is None:
            return
        ancestors = old.ancestors
        idx = old.get_index()
        was_selected = old.is_selected()
        row = StatementRow(self, old.stmt, ancestors)
        self._quiet = True
        try:
            self.remove(old)
            self.insert(row, idx)
            self._rows[uid] = row
            row.set_effect(self._effects.get(uid), False)
            if was_selected:
                self.select_row(row)
        finally:
            self._quiet = False

    def set_effects(self, effects: dict[str, P.Effect], running: bool):
        self._effects = effects
        for uid, row in self._rows.items():
            row.set_effect(effects.get(uid), running)

    def selected_uid(self) -> str | None:
        row = self.get_selected_row()
        return row.stmt.uid if row is not None else None

    def select_uid(self, uid: str | None):
        if uid and uid in self._rows:
            self.select_row(self._rows[uid])
        else:
            self.unselect_all()

    def _on_row_selected(self, _lb, row):
        if not self._quiet:
            self.emit('selected', row.stmt.uid if row is not None else '')

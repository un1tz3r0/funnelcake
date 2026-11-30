# SPDX-License-Identifier: GPL-3.0-or-later
"""Main window: the rule list and its editor, with live results.

The program (a list of statements) is edited in place on the main thread.
Each evaluation runs on a deep copy in a worker thread, against the saved
program or the previous edit as a baseline, so the results can show what
each edit changed.
"""

from __future__ import annotations

import copy
import os
import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .core import describe as D, examples, extractors as X, fileset, program as P, ruleset as RS
from .core.session import Session, store_path_for
from .filedetails import FileDetails
from .monitor import MonitorWindow
from .ruleeditor import RuleEditor  # noqa: F401 - registers the template type
from .rulelist import RuleList  # noqa: F401 - registers the template type
from .tokens import markup, tag_chip

DEBOUNCE_MS = 200
UNDO_COALESCE_MS = 600
FACT_POLL_MS = 1000  # re-evaluate at most this often while workers deliver facts
UNTAGGED = ''        # tag-bar key for the untagged view
BASELINE_SAVED, BASELINE_LAST_EDIT = 0, 1
SHOW_ALL, SHOW_ADDED, SHOW_REMOVED = 0, 1, 2
VIEW_AFFECTED, VIEW_MATCHED = 0, 1

RULESET_FILTERS = (
    ('Rulesets and filesets', ('*.ruleset.toml', '*.ruleset.json', '*.ruleset.yaml',
                               '*.ruleset.yml', '*.fileset.xz.json')),
    ('Rulesets', ('*.ruleset.toml', '*.ruleset.json', '*.ruleset.yaml', '*.ruleset.yml')),
    ('Fileset snapshots', ('*.fileset.xz.json',)),
)


def _main(func, *args):
    """Run *func* on the main loop from a worker thread. Uses PRIORITY_DEFAULT,
    not idle_add's default IDLE priority: idle sources starve while GTK keeps
    redrawing (e.g. a spinner animating), and results would never arrive."""
    GLib.idle_add(func, *args, priority=GLib.PRIORITY_DEFAULT)


def _filters(spec):
    store = Gio.ListStore.new(Gtk.FileFilter)
    for name, patterns in spec:
        f = Gtk.FileFilter(name=name)
        for p in patterns:
            f.add_pattern(p)
        store.append(f)
    return store


def _key(program: list[P.Statement]):
    """Comparable form of a program, ignoring statement uids."""
    return RS.to_data(RS.Ruleset(program))['rules']


def _fresh_uids(s: P.Statement) -> P.Statement:
    s.uid = P._new_uid()
    for c in s.children:
        _fresh_uids(c)
    return s


def _path_tags(ev: P.Evaluation) -> dict[str, list[tuple[str, bool]]]:
    """path -> [(tag, inherited)], from an evaluation."""
    out: dict[str, list[tuple[str, bool]]] = {}
    own = ev.ctx.tags if ev.ctx is not None else {}
    for t in sorted(ev.tags):
        mine = own.get(t) or ()
        for p in ev.tags[t]:
            out.setdefault(p, []).append((t, p not in mine))
    return out


def _short(v, n=48) -> str:
    t = ', '.join(map(str, v)) if isinstance(v, (list, tuple)) else str(v)
    return t if len(t) <= n else t[:n - 1] + '…'


class _Shown:
    """What the file list currently holds, so unchanged views aren't rebuilt."""

    def __init__(self, key, paths, added=frozenset(), removed=frozenset()):
        self.key, self.paths, self.added, self.removed = key, paths, added, removed


@Gtk.Template(resource_path='/io/github/un1tz3r0/Funnelcake/ui/window.ui')
class FunnelcakeWindow(Adw.ApplicationWindow):
    __gtype_name__ = 'FunnelcakeWindow'

    toast_overlay = Gtk.Template.Child()
    window_title = Gtk.Template.Child()
    rule_list = Gtk.Template.Child()
    rule_editor = Gtk.Template.Child()
    content_stack = Gtk.Template.Child()
    busy_page = Gtk.Template.Child()
    rule_header = Gtk.Template.Child()
    rule_header_label = Gtk.Template.Child()
    rule_view_dropdown = Gtk.Template.Child()
    tag_bar = Gtk.Template.Child()
    tag_box = Gtk.Template.Child()
    filter_bar = Gtk.Template.Child()
    show_dropdown = Gtk.Template.Child()
    baseline_dropdown = Gtk.Template.Child()
    files_list = Gtk.Template.Child()
    status_label = Gtk.Template.Child()
    workers_spinner = Gtk.Template.Child()
    workers_label = Gtk.Template.Child()

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.settings = Gio.Settings.new('io.github.un1tz3r0.Funnelcake')
        for key, prop in (('window-width', 'default-width'), ('window-height', 'default-height'),
                          ('window-maximized', 'maximized')):
            self.settings.bind(key, self, prop, Gio.SettingsBindFlags.DEFAULT)

        self.session: Session | None = None
        self.ruleset_path: Path | None = None
        self.program: list[P.Statement] = examples.default_program()
        self.saved_key = _key([])
        self.saved_roots: list[str] = []
        self.previous_program: list[P.Statement] = copy.deepcopy(self.program)
        self._last_key, self._last_program = _key(self.program), copy.deepcopy(self.program)
        self.result = None
        self.path_tags: dict[str, list[tuple[str, bool]]] = {}
        self.selected_tag: str | None = None
        self._shown: _Shown | None = None
        self._tag_buttons: dict[str, Gtk.ToggleButton] = {}
        self._debounce_id = 0
        self._eval_running = False
        self._eval_dirty = False
        self._monitor: MonitorWindow | None = None
        self._closing = False
        self._undo: list[list[P.Statement]] = []
        self._redo: list[list[P.Statement]] = []
        self._undo_ref = copy.deepcopy(self.program)
        self._undo_id = 0

        self.files_list.set_factory(self._file_factory())
        self.files_list.connect('activate', self._on_file_activated)
        self.baseline_dropdown.set_model(Gtk.StringList.new(['Since saved', 'Since last edit']))
        self.baseline_dropdown.connect('notify::selected', lambda *_: self._evaluate())
        self.show_dropdown.set_model(Gtk.StringList.new(['All', 'Added', 'Removed']))
        self.show_dropdown.connect('notify::selected', lambda *_: self._refresh_views())
        self.rule_view_dropdown.set_model(Gtk.StringList.new(['Affected', 'Matched']))
        self.rule_view_dropdown.connect('notify::selected', lambda *_: self._refresh_views())

        self.rule_list.connect('selected', self._on_selected)
        self.rule_list.connect('changed', lambda _l: self._changed(structure=True))
        self.rule_list.connect('move-requested', self._on_move_requested)
        self.rule_list.connect('add-requested', lambda _l, uid, where: self._add(P.Rule(), uid, where))
        self.rule_editor.connect('changed', self._on_editor_changed)
        self.rule_editor.connect('structure-changed', lambda *_: self._changed(structure=True))
        self.rule_editor.context = self._expr_context
        self.rule_editor.connect('close', lambda *_: self.rule_list.select_uid(None))
        self.rule_list.set_program(self.program)

        for name, cb in (('scan-root', self._on_scan_root), ('open-ruleset', self._on_open),
                         ('save', self._on_save), ('save-as', self._on_save_as),
                         ('export-set', self._on_export_listed),
                         ('export-fileset', self._on_export_fileset),
                         ('show-monitor', self._on_show_monitor),
                         ('add-rule', lambda *_: self._add(P.Rule(), self.rule_list.selected_uid())),
                         ('add-group', lambda *_: self._add(P.Group(), self.rule_list.selected_uid())),
                         ('add-if', lambda *_: self._add(P.If(), self.rule_list.selected_uid())),
                         ('undo', self._on_undo), ('redo', self._on_redo),
                         ('deselect', lambda *_: self.rule_list.select_uid(None)),
                         ('delete-selected', self._on_delete_selected)):
            a = Gio.SimpleAction.new(name, None)
            a.connect('activate', cb)
            self.add_action(a)
        for name, cb in (('stmt-add-below', lambda uid: self._add(P.Rule(), uid)),
                         ('stmt-add-group-below', lambda uid: self._add(P.Group(), uid)),
                         ('stmt-add-if-below', lambda uid: self._add(P.If(), uid)),
                         ('stmt-add-child', lambda uid: self._add(P.Rule(), uid, 'end')),
                         ('stmt-wrap', self._wrap), ('stmt-duplicate', self._duplicate),
                         ('stmt-up', lambda uid: self._nudge(uid, -1)),
                         ('stmt-down', lambda uid: self._nudge(uid, 1)),
                         ('stmt-delete', self._delete)):
            a = Gio.SimpleAction.new(name, GLib.VariantType.new('s'))
            a.connect('activate', lambda _a, v, cb=cb: cb(v.get_string()))
            self.add_action(a)
        self._sync_undo_actions()

        keys = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
        for trigger, action in (('Escape', 'win.deselect'), ('<primary>z', 'win.undo'),
                                ('<primary><shift>z', 'win.redo'), ('<primary>n', 'win.add-rule')):
            keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string(trigger),
                                               Gtk.NamedAction.new(action)))
        self.add_controller(keys)
        list_keys = Gtk.ShortcutController()
        list_keys.add_shortcut(Gtk.Shortcut.new(Gtk.ShortcutTrigger.parse_string('Delete'),
                                                Gtk.NamedAction.new('win.delete-selected')))
        self.rule_list.add_controller(list_keys)

        self._update_title()
        self._refresh_tag_bar()
        for where, why in X.load_errors():
            self.toast(f'Plugin failed to load: {where}: {why}')
        GLib.timeout_add(FACT_POLL_MS, self._poll_facts)
        self.connect('close-request', self._on_close_request)

    # -- helpers ---------------------------------------------------------------

    def toast(self, message, undo=False):
        t = Adw.Toast(title=GLib.markup_escape_text(message), timeout=4)
        if undo:
            t.set_button_label('Undo')
            t.set_action_name('win.undo')
        self.toast_overlay.add_toast(t)

    def _error(self, heading, message):
        d = Adw.AlertDialog(heading=heading, body=message)
        d.add_response('ok', 'OK')
        d.present(self)

    @property
    def modified(self) -> bool:
        return _key(self.program) != self.saved_key

    def _update_title(self):
        name = self.ruleset_path.name if self.ruleset_path else 'Untitled Ruleset'
        self.window_title.set_title(('• ' if self.modified else '') + name)
        self.window_title.set_subtitle(self.session.root if self.session else 'No folder scanned')

    # -- program edits ---------------------------------------------------------

    def _changed(self, structure=False, uid=None):
        """The program changed: redraw the list, then re-evaluate shortly."""
        if structure:
            self.rule_list.set_program(self.program, self.rule_list.selected_uid())
        elif uid:
            self.rule_list.refresh_row(uid)
        self._update_title()
        self._schedule_checkpoint()
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
        self._debounce_id = GLib.timeout_add(DEBOUNCE_MS, self._debounced)

    def _on_editor_changed(self, editor):
        if editor.stmt is not None:
            self._changed(uid=editor.stmt.uid)

    def _expr_context(self):
        """Known tags and variables, offered by expression editors."""
        tags = P.mentioned_tags(self.program)
        if self.result:
            tags += sorted(set(self.result.current.tags) - set(tags))
        variables = sorted(k for k in P.assigned_fields(self.program) if k.startswith('var.'))
        return tags, variables

    def _select(self, uid):
        GLib.idle_add(lambda: self.rule_list.select_uid(uid) and False)

    def _add(self, stmt, target, where='after'):
        P.insert(self.program, stmt, target, where)
        self._changed(structure=True)
        self._select(stmt.uid)

    def _wrap(self, uid):
        hit = P.find(self.program, uid)
        if hit:
            lst, i = hit
            lst[i] = P.Group([lst[i]])
            self._changed(structure=True)
            self._select(lst[i].uid)

    def _duplicate(self, uid):
        s = P.get(self.program, uid)
        if s:
            self._add(_fresh_uids(copy.deepcopy(s)), uid)

    def _nudge(self, uid, delta):
        hit = P.find(self.program, uid)
        if hit:
            lst, i = hit
            j = i + delta
            if 0 <= j < len(lst):
                lst[i], lst[j] = lst[j], lst[i]
                self._changed(structure=True)

    def _delete(self, uid):
        s = P.remove(self.program, uid)
        if s is not None:
            if self.rule_editor.stmt is not None and P.get([s], self.rule_editor.stmt.uid):
                self.rule_list.select_uid(None)
            self._changed(structure=True)
            self.toast(f'Deleted {"group" if isinstance(s, P.Group) else "rule"}', undo=True)

    def _on_delete_selected(self, *_):
        uid = self.rule_list.selected_uid()
        if uid:
            self._delete(uid)

    def _on_move_requested(self, _list, uid, target, where):
        if P.move(self.program, uid, target, where):
            self._changed(structure=True)
            self._select(uid)

    def _on_selected(self, _list, uid):
        stmt = P.get(self.program, uid) if uid else None
        self.rule_editor.set_visible(stmt is not None)
        self.rule_editor.set_statement(stmt)
        self._shown = None
        self._refresh_views()

    # -- undo ------------------------------------------------------------------

    def _schedule_checkpoint(self):
        if self._undo_id:
            GLib.source_remove(self._undo_id)
        self._undo_id = GLib.timeout_add(UNDO_COALESCE_MS, self._checkpoint)

    def _checkpoint(self):
        """Record the state before the latest burst of edits, so typing a
        pattern undoes as one step."""
        self._undo_id = 0
        if _key(self.program) != _key(self._undo_ref):
            self._undo.append(self._undo_ref)
            del self._undo[:-200]
            self._redo.clear()
            self._undo_ref = copy.deepcopy(self.program)
        self._sync_undo_actions()
        return GLib.SOURCE_REMOVE

    def _sync_undo_actions(self):
        self.lookup_action('undo').set_enabled(bool(self._undo) or bool(self._undo_id))
        self.lookup_action('redo').set_enabled(bool(self._redo))

    def _restore(self, program):
        selected = self.rule_list.selected_uid()
        self.program = program
        self._undo_ref = copy.deepcopy(program)
        self.rule_list.set_program(self.program)
        self.rule_list.select_uid(selected if selected and P.get(program, selected) else None)
        if self.rule_editor.stmt is not None:
            self.rule_editor.set_statement(P.get(program, self.rule_editor.stmt.uid))
        self._update_title()
        self._sync_undo_actions()
        self._evaluate()

    def _on_undo(self, *_):
        if self._undo_id:
            GLib.source_remove(self._undo_id)
            self._checkpoint()
        if self._undo:
            self._redo.append(copy.deepcopy(self.program))
            self._restore(self._undo.pop())

    def _on_redo(self, *_):
        if self._redo:
            self._undo.append(copy.deepcopy(self.program))
            self._restore(self._redo.pop())

    # -- scanning --------------------------------------------------------------

    def _on_scan_root(self, *_):
        Gtk.FileDialog(title='Choose a Folder to Scan').select_folder(self, None, self._on_folder_chosen)

    def _on_folder_chosen(self, dialog, result):
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is not None and folder.get_path():
            self.scan(folder.get_path())

    def scan(self, root: str, *, before=None):
        """Index *root* and start a session for it. *before*, if given, runs in
        the worker thread first, e.g. to import a fileset snapshot's caches."""
        old, self.session, self.result, self._shown = self.session, None, None, None
        self.content_stack.set_visible_child_name('busy')
        self.busy_page.set_description(root)
        workers = self.settings.get_int('worker-threads')

        def work():
            try:
                if old:
                    old.close()
                if before:
                    before()
                session = Session(root, workers=workers)
                _main(self._on_scanned, session)
            except Exception as e:  # noqa: BLE001 - surfaced to the user
                _main(self._on_scan_failed, root, str(e))

        threading.Thread(target=work, daemon=True, name='fc-scan').start()

    def _on_scanned(self, session):
        if self._closing:
            session.close()
            return
        self.session = session
        self.content_stack.set_visible_child_name('results')
        self._update_title()
        self._evaluate()

    def _on_scan_failed(self, root, message):
        self.content_stack.set_visible_child_name('empty')
        self._update_title()
        self._error('Scan Failed', f'{root}\n\n{message}')

    # -- live evaluation -------------------------------------------------------

    def _debounced(self):
        self._debounce_id = 0
        key = _key(self.program)
        if key != self._last_key:  # "since last edit" compares with the state before this edit
            self.previous_program = self._last_program
            self._last_key, self._last_program = key, copy.deepcopy(self.program)
        self._evaluate()
        return GLib.SOURCE_REMOVE

    def _evaluate(self):
        if self.session is None:
            return
        if self._eval_running:
            self._eval_dirty = True
            return
        self._eval_running, self._eval_dirty = True, False
        session = self.session
        program = copy.deepcopy(self.program)
        baseline = (RS.from_data({'format': RS.FORMAT, 'version': RS.VERSION, 'rules': self.saved_key}).rules
                    if self.baseline_dropdown.get_selected() == BASELINE_SAVED
                    else copy.deepcopy(self.previous_program))

        def work():
            try:
                res = session.evaluate(program, baseline)
                res = (res, _path_tags(res.current))
            except Exception as e:  # noqa: BLE001
                res = e
            _main(self._on_evaluated, session, res)

        threading.Thread(target=work, daemon=True, name='fc-eval').start()

    def _on_evaluated(self, session, res):
        self._eval_running = False
        if session is not self.session:
            return
        if isinstance(res, Exception):
            self.toast(f'Evaluation failed: {res}')
        else:
            self.result, self.path_tags = res
            self.rule_list.set_effects(self.result.current.effects, self._eval_dirty)
            self._refresh_tag_bar()
            self._refresh_views()
        if self._eval_dirty:
            self._evaluate()

    def _poll_facts(self):
        s = self.session
        if s is not None:
            queued = s.scheduler.queued
            self.workers_spinner.set_visible(queued > 0 and not s.scheduler.paused)
            self.workers_label.set_text(
                f'{queued:,} queued' + (' (paused)' if s.scheduler.paused else '') if queued else 'Workers idle')
            if s.facts_waiting:
                self._evaluate()
        return GLib.SOURCE_CONTINUE

    # -- results ---------------------------------------------------------------

    def _tag_names(self) -> list[str]:
        names = P.mentioned_tags(self.program)
        if self.result:
            names += sorted((set(self.result.current.tags) | set(self.result.baseline.tags)) - set(names))
        return names + [UNTAGGED]

    def _members(self, ev, tag):
        return ev.untagged if tag == UNTAGGED else ev.tags.get(tag, frozenset())

    def _refresh_tag_bar(self):
        names = self._tag_names()
        if self.selected_tag not in names:
            self.selected_tag = names[0]
        if list(self._tag_buttons) != names:
            while (child := self.tag_box.get_first_child()) is not None:
                self.tag_box.remove(child)
            self._tag_buttons = {}
            group = None
            for name in names:
                b = Gtk.ToggleButton(css_classes=['flat', 'tag-tab'], group=group)
                b.set_child(Gtk.Label(use_markup=True))
                b.connect('toggled', self._on_tag_toggled, name)
                group = group or b
                self.tag_box.append(b)
                self._tag_buttons[name] = b
        r = self.result
        for name, b in self._tag_buttons.items():
            label = tag_chip(name) if name else '<b>Untagged</b>'
            if r is not None:
                cur, base = self._members(r.current, name), self._members(r.baseline, name)
                label += f'  <span alpha="70%">{len(cur):,}</span>'
                plus, minus = len(cur - base), len(base - cur)
                if plus:
                    label += f' <span foreground="#2ec27e">+{plus:,}</span>'
                if minus:
                    label += f' <span foreground="#e01b24">−{minus:,}</span>'
            b.get_child().set_markup(label)
            if name == self.selected_tag and not b.get_active():
                b.set_active(True)

    def _on_tag_toggled(self, button, name):
        if button.get_active() and self.selected_tag != name:
            self.selected_tag = name
            self._refresh_views()

    def _refresh_views(self):
        stmt = self.rule_editor.stmt if self.rule_editor.get_visible() else None
        self.rule_header.set_visible(stmt is not None)
        self.tag_bar.set_visible(stmt is None)
        self.filter_bar.set_visible(stmt is None)
        r = self.result
        if stmt is not None:
            desc = 'Group' if isinstance(stmt, P.Group) else markup(D.statement(stmt))
            self.rule_header_label.set_markup(f'<span alpha="60%">Files for</span>  {desc}')
        if r is None:
            self.status_label.set_text('Scan a folder to see results' if self.session is None else 'Evaluating…')
            return

        if stmt is not None:
            eff = r.current.effects.get(stmt.uid)
            matched_view = (self.rule_view_dropdown.get_selected() == VIEW_MATCHED
                            or not isinstance(stmt, P.Rule) or not stmt.actions)
            if eff is None:
                paths = frozenset()
                status = 'This statement doesn’t run (disabled, or its parent matched nothing)'
            else:
                inherited = frozenset().union(*eff.inherited.values()) if eff.inherited else frozenset()
                paths = eff.matched if matched_view else eff.affected | inherited
                pend = f' · {len(eff.pending):,} waiting for file details' if eff.pending else ''
                inh = f' · {len(inherited - eff.affected):,} inherit' if inherited else ''
                status = f'{len(eff.matched):,} matched · {len(eff.affected):,} affected{inh}{pend}'
            shown = _Shown(('rule', stmt.uid, matched_view), paths)
            shown.fields = [a.field for a in getattr(stmt, 'actions', ()) if a.op == P.SET and a.field]
        else:
            tag = self.selected_tag or UNTAGGED
            cur, base = self._members(r.current, tag), self._members(r.baseline, tag)
            added, removed = cur - base, base - cur
            mode = self.show_dropdown.get_selected()
            paths = added if mode == SHOW_ADDED else removed if mode == SHOW_REMOVED else cur
            shown = _Shown(('tag', tag, mode), paths, added, removed)
            total = len(self.session.evaluator.universe) if self.session else 0
            npend = len(frozenset().union(*(p for _, p in r.current.pending))) if r.current.pending else 0
            pend = f' · {npend:,} waiting for file details' if npend else ''
            what = 'untagged' if tag == UNTAGGED else f'tagged #{tag}'
            status = f'{len(cur):,} {what} · {len(r.current.untagged):,} of {total:,} untagged{pend}'
        self.status_label.set_text(status)

        old = self._shown
        if old is None or old.key != shown.key or old.paths != shown.paths:
            self._shown = shown
            self.files_list.set_model(Gtk.NoSelection(model=Gtk.StringList.new(sorted(shown.paths))))
        else:
            self._shown = shown

    def _file_factory(self) -> Gtk.SignalListItemFactory:
        f = Gtk.SignalListItemFactory()

        def setup(_f, item):
            box = Gtk.Box(spacing=8, margin_start=10, margin_end=10, margin_top=2, margin_bottom=2)
            box.append(Gtk.Image())
            path = Gtk.Label(xalign=0, hexpand=True, ellipsize=1, css_classes=['path'])  # START
            box.append(path)
            box.append(Gtk.Label(use_markup=True, css_classes=['caption']))
            item.set_child(box)

        def bind(_f, item):
            p = item.get_item().get_string()
            box = item.get_child()
            icon, path, tags = box.get_first_child(), box.get_first_child().get_next_sibling(), box.get_last_child()
            ev = self.session.evaluator if self.session else None
            icon.set_from_icon_name('folder-symbolic' if ev and ev.ctx.is_dir(p) else 'text-x-generic-symbolic')
            path.set_text(p)
            path.set_tooltip_text(p)
            # Style the box, never box.get_parent(): wrapping the list's row
            # widget while GTK builds it makes PyGObject free it.
            shown = self._shown
            for c in ('added', 'removed'):
                box.remove_css_class(c)
            if shown is not None and shown.key[0] == 'tag':
                if p in shown.removed:
                    box.add_css_class('removed')
                elif p in shown.added:
                    box.add_css_class('added')
            fields = getattr(shown, 'fields', None) if shown is not None else None
            if fields and self.result is not None:
                # A Set rule is selected: show the values it gives each file.
                parts = []
                cur = self.result.current
                for key in fields:
                    hit = cur.fields.get(key, {}).get(p)
                    if hit:
                        value = f'<tt>{GLib.markup_escape_text(_short(hit[0]))}</tt>'
                    else:
                        inh = cur.ctx.inherited(key, p) if cur.ctx is not None else None
                        value = (f'<tt>{GLib.markup_escape_text(_short(inh[0]))}</tt> <span alpha="60%">'
                                 f'{"⤓" if inh[2] == "down" else "⤒"}</span>') if inh else '<i>unset</i>'
                    parts.append(markup([('field', key)]) + f' <span alpha="60%">=</span> {value}')
                tags.set_markup('   '.join(parts))
            else:
                tags.set_markup(' '.join(tag_chip(t, inh) for t, inh in self.path_tags.get(p, ())))

        f.connect('setup', setup)
        f.connect('bind', bind)
        return f

    def _on_file_activated(self, view, position):
        if self.session is None:
            return
        item = view.get_model().get_item(position)
        if item is not None:
            path = item.get_string()
            FileDetails(self.session, path, self.result.current if self.result else None,
                        self.program).present(self)

    def _shown_paths(self) -> list[str]:
        return sorted(self._shown.paths) if self._shown else []

    # -- rulesets and filesets -------------------------------------------------

    def _on_open(self, *_):
        d = Gtk.FileDialog(title='Open Ruleset or Fileset', filters=_filters(RULESET_FILTERS))
        d.open(self, None, self._on_open_chosen)

    def _on_open_chosen(self, dialog, result):
        try:
            gfile = dialog.open_finish(result)
        except GLib.Error:
            return
        self.open_path(Path(gfile.get_path()))

    def open_path(self, path: Path):
        try:
            if path.name.endswith('.fileset.xz.json'):
                doc = fileset.load(path)
                rs = RS.from_data(doc['rules'])
                rs.roots = rs.roots or [r['path'] for r in doc.get('roots', [])]
            else:
                doc, rs = None, RS.load(path)
        except Exception as e:  # noqa: BLE001
            self._error('Could Not Open', f'{path}\n\n{e}')
            return
        self.ruleset_path = path if doc is None else None  # a snapshot opens as untitled
        self.saved_key = _key(rs.rules) if doc is None else _key([])
        self.saved_roots = rs.roots
        self.program = rs.rules
        self.previous_program = copy.deepcopy(rs.rules)
        self._last_key, self._last_program = _key(rs.rules), copy.deepcopy(rs.rules)
        self._undo.clear()
        self._redo.clear()
        self._undo_ref = copy.deepcopy(self.program)
        self._sync_undo_actions()
        self.rule_list.set_program(self.program)
        self.rule_list.select_uid(None)
        self._update_title()

        root = next((r for r in rs.roots if os.path.isdir(r)), None)
        if root and (self.session is None or self.session.root != os.path.realpath(root)):
            before = (lambda: fileset.import_root(doc, root, store_path_for(root))) if doc else None
            self.scan(root, before=before)
        else:
            if rs.roots and not root:
                self.toast(f'Root not mounted: {rs.roots[0]}')
            self._evaluate()

    def _on_save(self, *_):
        if self.ruleset_path is None:
            self._on_save_as()
        else:
            self._save_to(self.ruleset_path)

    def _on_save_as(self, *_):
        d = Gtk.FileDialog(title='Save Ruleset', initial_name='my.ruleset.toml',
                           filters=_filters(RULESET_FILTERS[1:2]))
        d.save(self, None, self._on_save_chosen)

    def _on_save_chosen(self, dialog, result):
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        path = Path(gfile.get_path())
        if not any(path.name.endswith(e) for e in ('.toml', '.json', '.yaml', '.yml')):
            path = path.with_name(path.name + '.ruleset.toml')
        self._save_to(path)

    def _current_roots(self):
        return [self.session.root] if self.session else self.saved_roots

    def _save_to(self, path: Path, then=None):
        try:
            RS.save(RS.Ruleset(self.program, self._current_roots(), path.name.split('.')[0]), path)
        except Exception as e:  # noqa: BLE001
            self._error('Could Not Save', f'{path}\n\n{e}')
            return
        self.ruleset_path = path
        self.saved_key = _key(self.program)
        self.saved_roots = self._current_roots()
        self._update_title()
        self._evaluate()
        self.toast(f'Saved {path.name}')
        if then:
            then()

    def _on_export_fileset(self, *_):
        if self.session is None:
            self.toast('Scan a folder first')
            return
        stem = self.ruleset_path.name.split('.')[0] if self.ruleset_path else 'funnelcake'
        d = Gtk.FileDialog(title='Export Fileset Snapshot', initial_name=f'{stem}.fileset.xz.json')
        d.save(self, None, self._on_export_fileset_chosen)

    def _on_export_fileset_chosen(self, dialog, result):
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        path = Path(gfile.get_path())
        if not path.name.endswith('.fileset.xz.json'):
            path = path.with_name(path.name + '.fileset.xz.json')
        session, program = self.session, copy.deepcopy(self.program)
        outputs = ({k: {session.root: sorted(v)} for k, v in self.result.current.tags.items()}
                   if self.result else None)
        self.toast(f'Writing {path.name}…')

        def work():
            try:
                rs = RS.Ruleset(program, [session.root])
                fileset.save(fileset.build(rs, {session.root: str(session.store_path)},
                                           outputs=outputs), path)
                _main(self.toast, f'Exported {path.name}')
            except Exception as e:  # noqa: BLE001
                _main(self._error, 'Export Failed', str(e))

        threading.Thread(target=work, daemon=True, name='fc-export').start()

    def _on_export_listed(self, *_):
        if self._shown is None:
            self.toast('Nothing listed yet')
            return
        key = self._shown.key
        stem = ('untagged' if key[1] == UNTAGGED else key[1]) if key[0] == 'tag' else 'rule'
        d = Gtk.FileDialog(title='Export Listed Files', initial_name=f'{stem}.files0')
        d.save(self, None, self._on_export_listed_chosen, self._shown_paths())

    def _on_export_listed_chosen(self, dialog, result, paths):
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        # NUL-separated and relative to the scanned root, for
        # `rsync -a --from0 --files-from=LIST /mnt/oldlaptop/ /archive/`.
        Path(gfile.get_path()).write_bytes(
            b''.join(os.fsencode(p.lstrip('/')) + b'\0' for p in paths))
        self.toast(f'Exported {len(paths):,} paths')

    # -- monitor and shutdown --------------------------------------------------

    def _on_show_monitor(self, *_):
        if self._monitor is None:
            self._monitor = MonitorWindow(lambda: self.session, self.settings, transient_for=self)
            self._monitor.connect('close-request', self._on_monitor_closed)
        self._monitor.present()

    def _on_monitor_closed(self, *_):
        self._monitor = None
        return False

    def _on_close_request(self, *_):
        if self._closing:
            return False
        if self.modified:
            d = Adw.AlertDialog(heading='Save Ruleset?',
                                body='The ruleset has unsaved changes.')
            d.add_response('cancel', '_Cancel')
            d.add_response('discard', '_Discard')
            d.add_response('save', '_Save')
            d.set_response_appearance('discard', Adw.ResponseAppearance.DESTRUCTIVE)
            d.set_response_appearance('save', Adw.ResponseAppearance.SUGGESTED)
            d.set_default_response('save')
            d.connect('response', self._on_close_response)
            d.present(self)
            return True
        self._shutdown()
        return False

    def _on_close_response(self, _d, response):
        if response == 'discard':
            self.saved_key = _key(self.program)
            self.close()
        elif response == 'save':
            if self.ruleset_path:
                self._save_to(self.ruleset_path, then=self.close)
            else:
                self._on_save_as()

    def _shutdown(self):
        self._closing = True
        if self._monitor:
            self._monitor.close()
        if self.session:
            self.session.close()  # flushes pending cache writes
            self.session = None


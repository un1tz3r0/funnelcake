# SPDX-License-Identifier: GPL-3.0-or-later
"""Main window: a rules editor with live results, diffed against the saved ruleset."""

from __future__ import annotations

import os
import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .core import fileset, ruleset as RS, ruletext
from .core.rules import Rule
from .core.session import Session, store_path_for
from .monitor import MonitorWindow

DEBOUNCE_MS = 200
FACT_POLL_MS = 1000  # re-evaluate at most this often while workers deliver facts
UNCLASSIFIED = '(unclassified)'
BASELINE_SAVED, BASELINE_LAST_EDIT = 0, 1

DEFAULT_RULES = """\
# Live rules: edit and watch the results update.
# (+|-)SET MATCHER ARG   matchers: glob name regex under mime size>= size<
# Later lines override earlier ones. Join conditions with &.

+junk      regex  '/(\\.cache|node_modules|__pycache__|\\.Trash[^/]*)(/|$)'
+junk      name   '*.tmp'
+documents name   '*.pdf'
+documents name   '*.odt'
+documents name   '*.docx'
+media     mime   'image/*'
+media     mime   'video/*'
+settings  glob   '**/.config/**'
-settings  glob   '**/.config/**/Cache/**'
"""


def _label_factory(css=None) -> Gtk.SignalListItemFactory:
    f = Gtk.SignalListItemFactory()

    def setup(_f, item):
        label = Gtk.Label(xalign=0, ellipsize=3, margin_start=12, margin_end=12,
                          margin_top=3, margin_bottom=3)
        if css:
            label.add_css_class(css)
        item.set_child(label)

    f.connect('setup', setup)
    f.connect('bind', lambda _f, item: item.get_child().set_text(item.get_item().get_string()))
    return f


def _main(func, *args):
    """Run *func* on the main loop from a worker thread. Uses PRIORITY_DEFAULT,
    not idle_add's default IDLE priority: idle sources starve while GTK keeps
    redrawing (e.g. a spinner animating), and results would never arrive."""
    GLib.idle_add(func, *args, priority=GLib.PRIORITY_DEFAULT)


def _string_model(items) -> Gtk.NoSelection:
    return Gtk.NoSelection(model=Gtk.StringList.new(list(items)))


def _rule_key(rules: list[Rule]):
    return RS.to_data(RS.Ruleset(rules))['rules']


RULESET_FILTERS = (
    ('Rulesets and filesets', ('*.ruleset.toml', '*.ruleset.json', '*.ruleset.yaml',
                               '*.ruleset.yml', '*.fileset.xz.json')),
    ('Rulesets', ('*.ruleset.toml', '*.ruleset.json', '*.ruleset.yaml', '*.ruleset.yml')),
    ('Fileset snapshots', ('*.fileset.xz.json',)),
)


def _filters(spec):
    store = Gio.ListStore.new(Gtk.FileFilter)
    for name, patterns in spec:
        f = Gtk.FileFilter(name=name)
        for p in patterns:
            f.add_pattern(p)
        store.append(f)
    return store


@Gtk.Template(resource_path='/io/github/un1tz3r0/Funnelcake/ui/window.ui')
class FunnelcakeWindow(Adw.ApplicationWindow):
    __gtype_name__ = 'FunnelcakeWindow'

    toast_overlay = Gtk.Template.Child()
    window_title = Gtk.Template.Child()
    rules_view = Gtk.Template.Child()
    errors_label = Gtk.Template.Child()
    content_stack = Gtk.Template.Child()
    busy_page = Gtk.Template.Child()
    set_dropdown = Gtk.Template.Child()
    baseline_dropdown = Gtk.Template.Child()
    added_page = Gtk.Template.Child()
    removed_page = Gtk.Template.Child()
    members_list = Gtk.Template.Child()
    added_list = Gtk.Template.Child()
    removed_list = Gtk.Template.Child()
    effects_list = Gtk.Template.Child()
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
        self.saved_rules: list[Rule] = []
        self.saved_roots: list[str] = []
        self.rules: list[Rule] = []
        self.previous_rules: list[Rule] = []
        self.result = None
        self._shown = None  # (set, members, added, removed) currently in the lists
        self._debounce_id = 0
        self._eval_running = False
        self._eval_dirty = False
        self._monitor: MonitorWindow | None = None
        self._closing = False

        self.members_list.set_factory(_label_factory())
        self.added_list.set_factory(_label_factory('success'))
        self.removed_list.set_factory(_label_factory('error'))
        self.effects_list.set_factory(_label_factory())

        self.baseline_dropdown.set_model(Gtk.StringList.new(['Since saved', 'Since last edit']))
        self.baseline_dropdown.connect('notify::selected', lambda *_: self._evaluate())
        self.set_dropdown.connect('notify::selected', lambda *_: self._refresh_views())

        buf = self.rules_view.get_buffer()
        buf.set_text(DEFAULT_RULES)
        buf.connect('changed', self._on_rules_changed)
        self._parse()
        self._update_title()

        for name, cb in (('scan-root', self._on_scan_root), ('open-ruleset', self._on_open),
                         ('save', self._on_save), ('save-as', self._on_save_as),
                         ('export-set', self._on_export_set),
                         ('export-fileset', self._on_export_fileset),
                         ('show-monitor', self._on_show_monitor)):
            a = Gio.SimpleAction.new(name, None)
            a.connect('activate', cb)
            self.add_action(a)

        GLib.timeout_add(FACT_POLL_MS, self._poll_facts)
        self.connect('close-request', self._on_close_request)

    # -- helpers ---------------------------------------------------------------

    def toast(self, message):
        self.toast_overlay.add_toast(Adw.Toast(title=GLib.markup_escape_text(message), timeout=4))

    def _error(self, heading, message):
        d = Adw.AlertDialog(heading=heading, body=message)
        d.add_response('ok', 'OK')
        d.present(self)

    @property
    def modified(self) -> bool:
        return _rule_key(self.rules) != _rule_key(self.saved_rules)

    def _update_title(self):
        name = self.ruleset_path.name if self.ruleset_path else 'Untitled Ruleset'
        self.window_title.set_title(('• ' if self.modified else '') + name)
        self.window_title.set_subtitle(self.session.root if self.session else 'No folder scanned')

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

    def _on_rules_changed(self, _buf):
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
        self._debounce_id = GLib.timeout_add(DEBOUNCE_MS, self._debounced)

    def _debounced(self):
        self._debounce_id = 0
        old = self.rules
        self._parse()
        if _rule_key(old) != _rule_key(self.rules):
            self.previous_rules = old
        self._update_title()
        self._evaluate()
        return GLib.SOURCE_REMOVE

    def _parse(self):
        buf = self.rules_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        self.rules, errors = ruletext.parse(text)
        self.errors_label.set_visible(bool(errors))
        self.errors_label.set_text('\n'.join(f'line {e.line}: {e.message}' for e in errors))

    def _evaluate(self):
        if self.session is None:
            return
        if self._eval_running:
            self._eval_dirty = True
            return
        self._eval_running, self._eval_dirty = True, False
        session, rules = self.session, self.rules
        baseline = (self.saved_rules if self.baseline_dropdown.get_selected() == BASELINE_SAVED
                    else self.previous_rules)

        def work():
            try:
                res = session.evaluate(rules, baseline)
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
            self.result = res
            self._refresh_set_names()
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

    # -- views -----------------------------------------------------------------

    def _refresh_set_names(self):
        r = self.result
        names = sorted(set(r.current.sets) | set(r.baseline.sets)) + [UNCLASSIFIED]
        model = self.set_dropdown.get_model()
        old = [model.get_string(i) for i in range(model.get_n_items())] if model else []
        if names == old:
            return
        selected = self._selected_set()
        self.set_dropdown.set_model(Gtk.StringList.new(names))
        if selected in names:
            self.set_dropdown.set_selected(names.index(selected))

    def _selected_set(self) -> str | None:
        item = self.set_dropdown.get_selected_item()
        return item.get_string() if item else None

    @staticmethod
    def _members(ev, name):
        return ev.unclassified if name == UNCLASSIFIED else ev.sets.get(name, frozenset())

    def _refresh_views(self):
        r, name = self.result, self._selected_set()
        if r is None or name is None:
            return
        members = self._members(r.current, name)
        before = self._members(r.baseline, name)
        added, removed = members - before, before - members

        # Rebuilding big list models is the slow part; skip it when nothing moved.
        shown = (name, members, added, removed)
        if self._shown != shown:
            self._shown = shown
            self.members_list.set_model(_string_model(sorted(members)))
            self.added_list.set_model(_string_model(sorted(added)))
            self.removed_list.set_model(_string_model(sorted(removed)))
            self.added_page.set_badge_number(len(added))
            self.removed_page.set_badge_number(len(removed))
            self.added_page.set_needs_attention(bool(added))
            self.removed_page.set_needs_attention(bool(removed))

        rows = []
        for eff in r.current.effects:
            if name != UNCLASSIFIED and eff.rule.set_name != name:
                continue
            pend = f', {eff.pending:,} pending' if eff.pending else ''
            rows.append(f'{eff.rule.label}   →  +{len(eff.added):,} −{len(eff.removed):,}'
                        f'  (matched {eff.matched:,}{pend})')
        self.effects_list.set_model(_string_model(rows))

        total = len(self.session.paths) if self.session else 0
        npend = len(frozenset().union(*(p for _, p in r.current.pending))) if r.current.pending else 0
        pend = f' · {npend:,} awaiting facts' if npend else ''
        self.status_label.set_text(
            f'{len(members):,} in {name} · {len(r.current.unclassified):,} of {total:,} unclassified{pend}')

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
        self.saved_rules = rs.rules if doc is None else []
        self.saved_roots = rs.roots
        self.rules = rs.rules
        self.previous_rules = rs.rules
        buf = self.rules_view.get_buffer()
        buf.handler_block_by_func(self._on_rules_changed)
        buf.set_text(ruletext.format(rs.rules))
        buf.handler_unblock_by_func(self._on_rules_changed)
        self._parse()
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
            RS.save(RS.Ruleset(self.rules, self._current_roots(), path.name.split('.')[0]), path)
        except Exception as e:  # noqa: BLE001
            self._error('Could Not Save', f'{path}\n\n{e}')
            return
        self.ruleset_path = path
        self.saved_rules = self.rules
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
        session, rules = self.session, self.rules
        outputs = ({k: {session.root: sorted(v)} for k, v in self.result.current.sets.items()}
                   if self.result else None)
        self.toast(f'Writing {path.name}…')

        def work():
            try:
                rs = RS.Ruleset(rules, [session.root])
                fileset.save(fileset.build(rs, {session.root: str(session.store_path)},
                                           outputs=outputs), path)
                _main(self.toast, f'Exported {path.name}')
            except Exception as e:  # noqa: BLE001
                _main(self._error, 'Export Failed', str(e))

        threading.Thread(target=work, daemon=True, name='fc-export').start()

    # -- file lists ------------------------------------------------------------

    def _on_export_set(self, *_):
        name = self._selected_set()
        if self.result is None or name is None:
            return
        d = Gtk.FileDialog(title=f'Export “{name}”', initial_name=f'{name}.files0')
        d.save(self, None, self._on_export_set_chosen, name)

    def _on_export_set_chosen(self, dialog, result, name):
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        paths = sorted(self._members(self.result.current, name))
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
            self.saved_rules = self.rules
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

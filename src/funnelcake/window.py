# SPDX-License-Identifier: GPL-3.0-or-later
"""Main window: a rules editor with a live result and diff view."""

from __future__ import annotations

import threading
from pathlib import Path

from gi.repository import Adw, Gio, GLib, Gtk

from .core import locate, ruletext
from .core.cache import FactCache, default_cache_path
from .core.facts import LiveFacts
from .core.rules import Evaluation, Evaluator, diff

DEBOUNCE_MS = 200
UNCLASSIFIED = '(unclassified)'

DEFAULT_RULES = """\
# Live rules: edit and watch the results update.
# (+|-)SET MATCHER ARG   matchers: glob name regex under mime size>= size<
# Later lines override earlier ones. Join conditions with &.

+junk      regex  '/(\\.cache|node_modules|__pycache__|\\.Trash[^/]*)(/|$)'
+junk      name   '*.tmp'
+documents name   '*.pdf'
+documents name   '*.odt'
+documents name   '*.docx'
+media     name   '*.jpg'
+media     name   '*.png'
+media     name   '*.mp4'
+settings  glob   '**/.config/**'
-settings  glob   '**/.config/**/Cache/**'
"""


def _label_factory(css_for_item=None) -> Gtk.SignalListItemFactory:
    f = Gtk.SignalListItemFactory()

    def setup(_f, item):
        label = Gtk.Label(xalign=0, ellipsize=3, margin_start=12, margin_end=12,
                          margin_top=3, margin_bottom=3)
        item.set_child(label)

    def bind(_f, item):
        label = item.get_child()
        label.set_text(item.get_item().get_string())
        for c in ('success', 'error'):
            label.remove_css_class(c)
        if css_for_item:
            label.add_css_class(css_for_item)

    f.connect('setup', setup)
    f.connect('bind', bind)
    return f


def _string_model(items) -> Gtk.NoSelection:
    return Gtk.NoSelection(model=Gtk.StringList.new(list(items)))


@Gtk.Template(resource_path='/io/github/un1tz3r0/Funnelcake/ui/window.ui')
class FunnelcakeWindow(Adw.ApplicationWindow):
    __gtype_name__ = 'FunnelcakeWindow'

    window_title = Gtk.Template.Child()
    rules_view = Gtk.Template.Child()
    errors_label = Gtk.Template.Child()
    content_stack = Gtk.Template.Child()
    busy_page = Gtk.Template.Child()
    set_dropdown = Gtk.Template.Child()
    baseline_dropdown = Gtk.Template.Child()
    results_stack = Gtk.Template.Child()
    added_page = Gtk.Template.Child()
    removed_page = Gtk.Template.Child()
    members_list = Gtk.Template.Child()
    added_list = Gtk.Template.Child()
    removed_list = Gtk.Template.Child()
    effects_list = Gtk.Template.Child()
    status_label = Gtk.Template.Child()

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.settings = Gio.Settings.new('io.github.un1tz3r0.Funnelcake')
        self.settings.bind('window-width', self, 'default-width', Gio.SettingsBindFlags.DEFAULT)
        self.settings.bind('window-height', self, 'default-height', Gio.SettingsBindFlags.DEFAULT)
        self.settings.bind('window-maximized', self, 'maximized', Gio.SettingsBindFlags.DEFAULT)

        self.evaluator: Evaluator | None = None
        self.current: Evaluation | None = None
        self.previous: Evaluation | None = None
        self.pinned: Evaluation | None = None
        self._generation = 0
        self._debounce_id = 0

        self.members_list.set_factory(_label_factory())
        self.added_list.set_factory(_label_factory('success'))
        self.removed_list.set_factory(_label_factory('error'))
        self.effects_list.set_factory(_label_factory())

        self.baseline_dropdown.set_model(Gtk.StringList.new(['Since last edit', 'Since pinned']))
        self.baseline_dropdown.connect('notify::selected', lambda *_: self._refresh_views())
        self.set_dropdown.connect('notify::selected', lambda *_: self._refresh_views())

        buf = self.rules_view.get_buffer()
        buf.set_text(DEFAULT_RULES)
        buf.connect('changed', self._on_rules_changed)

        for name, cb in (('open-root', self._on_open_root),
                         ('pin-baseline', self._on_pin_baseline),
                         ('export-set', self._on_export_set)):
            a = Gio.SimpleAction.new(name, None)
            a.connect('activate', cb)
            self.add_action(a)

    # -- scanning -------------------------------------------------------

    def _on_open_root(self, *_):
        dialog = Gtk.FileDialog(title='Choose a Folder to Scan')
        dialog.select_folder(self, None, self._on_folder_chosen)

    def _on_folder_chosen(self, dialog, result):
        try:
            folder = dialog.select_folder_finish(result)
        except GLib.Error:
            return
        if folder is not None and folder.get_path():
            self.scan(folder.get_path())

    def scan(self, root: str):
        self.content_stack.set_visible_child_name('busy')
        self.busy_page.set_description(root)
        self.window_title.set_subtitle(root)

        def work():
            try:
                db = locate.build_db(root)
                paths = sorted(locate.list_relative(db, root))
                cache = FactCache(default_cache_path(db))
                GLib.idle_add(self._on_scanned, root, paths, cache)
            except Exception as e:  # noqa: BLE001 - surfaced to the user
                GLib.idle_add(self._on_scan_failed, str(e))

        threading.Thread(target=work, daemon=True).start()

    def _on_scanned(self, root, paths, cache):
        self.evaluator = Evaluator(paths, LiveFacts(cache, root))
        self.current = self.previous = self.pinned = None
        self.content_stack.set_visible_child_name('results')
        self._evaluate()

    def _on_scan_failed(self, message):
        self.content_stack.set_visible_child_name('empty')
        self.add_toast_or_dialog(f'Scan failed: {message}')

    def add_toast_or_dialog(self, message):
        Adw.AlertDialog(heading='Funnelcake', body=message).present(self)

    # -- live evaluation ------------------------------------------------

    def _on_rules_changed(self, _buf):
        if self._debounce_id:
            GLib.source_remove(self._debounce_id)
        self._debounce_id = GLib.timeout_add(DEBOUNCE_MS, self._debounced)

    def _debounced(self):
        self._debounce_id = 0
        self._evaluate()
        return GLib.SOURCE_REMOVE

    def _evaluate(self):
        buf = self.rules_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        rules, errors = ruletext.parse(text)
        self.errors_label.set_visible(bool(errors))
        self.errors_label.set_text('\n'.join(f'line {e.line}: {e.message}' for e in errors))
        if self.evaluator is None:
            return

        self._generation += 1
        gen, evaluator = self._generation, self.evaluator

        def work():
            result = evaluator.evaluate(rules)
            GLib.idle_add(self._on_evaluated, gen, result)

        threading.Thread(target=work, daemon=True).start()

    def _on_evaluated(self, gen, result: Evaluation):
        if gen != self._generation:
            return  # a newer edit superseded this one
        if self.current is not None and result.sets == self.current.sets:
            self.current = result  # effects may differ; diffs don't
        else:
            self.previous, self.current = self.current, result
        if self.pinned is None:
            self.pinned = result
        self._refresh_set_names()
        self._refresh_views()

    def _on_pin_baseline(self, *_):
        self.pinned = self.current
        self._refresh_views()

    # -- views ----------------------------------------------------------

    def _set_names(self) -> list[str]:
        names = set(self.current.sets) if self.current else set()
        for ev in (self.previous, self.pinned):
            if ev:
                names |= ev.sets.keys()
        return sorted(names) + [UNCLASSIFIED]

    def _refresh_set_names(self):
        names = self._set_names()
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

    def _members(self, ev: Evaluation | None, name: str) -> frozenset[str]:
        if ev is None:
            return frozenset()
        if name == UNCLASSIFIED:
            return ev.unclassified
        return ev.sets.get(name, frozenset())

    def _refresh_views(self):
        ev = self.current
        name = self._selected_set()
        if ev is None or name is None:
            return
        base = self.pinned if self.baseline_dropdown.get_selected() == 1 else self.previous
        members = self._members(ev, name)
        before = self._members(base, name)
        added, removed = sorted(members - before), sorted(before - members)

        self.members_list.set_model(_string_model(sorted(members)))
        self.added_list.set_model(_string_model(added))
        self.removed_list.set_model(_string_model(removed))
        self.added_page.set_badge_number(len(added))
        self.removed_page.set_badge_number(len(removed))
        self.added_page.set_needs_attention(bool(added))
        self.removed_page.set_needs_attention(bool(removed))

        rows = []
        for eff in ev.effects:
            if name != UNCLASSIFIED and eff.rule.set_name != name:
                continue
            pend = f', {eff.pending} pending' if eff.pending else ''
            rows.append(f'{eff.rule.label}   →  +{len(eff.added)} −{len(eff.removed)}'
                        f'  (matched {eff.matched}{pend})')
        self.effects_list.set_model(_string_model(rows))

        total = len(self.evaluator.paths) if self.evaluator else 0
        self.status_label.set_text(
            f'{len(members):,} in {name} · {len(ev.unclassified):,} of {total:,} unclassified')

    # -- export ---------------------------------------------------------

    def _on_export_set(self, *_):
        name = self._selected_set()
        if self.current is None or name is None:
            return
        dialog = Gtk.FileDialog(title=f'Export “{name}”', initial_name=f'{name}.txt')
        dialog.save(self, None, self._on_export_chosen, name)

    def _on_export_chosen(self, dialog, result, name):
        try:
            gfile = dialog.save_finish(result)
        except GLib.Error:
            return
        paths = sorted(self._members(self.current, name))
        # NUL-separated and relative to the scanned root, for
        # `rsync -a --from0 --files-from=LIST /mnt/oldlaptop/ /archive/`.
        Path(gfile.get_path()).write_bytes(b''.join(p.encode('utf-8', 'surrogateescape') + b'\0'
                                                    for p in paths))

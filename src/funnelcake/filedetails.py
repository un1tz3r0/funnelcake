# SPDX-License-Identifier: GPL-3.0-or-later
"""File details: every field a file has, where each came from, and
whether it could be written back.

Opening the dialog asks the workers for any namespace not extracted yet,
at interactive priority, and the dialog fills in as results arrive.
"""

from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from .core import extractors as X, program as P
from .core.scheduler import INTERACTIVE
from .tokens import tag_chip

REFRESH_MS = 400


def _fmt(v) -> str:
    if isinstance(v, (list, tuple)):
        return ', '.join(_fmt(x) for x in v)
    if isinstance(v, float):
        return f'{v:g}'
    return str(v)


class FileDetails(Adw.Dialog):
    def __init__(self, session, path: str, tags: list[str], set_by_rules: dict | None = None):
        super().__init__(title=path.rsplit('/', 1)[-1] or path, content_width=520, content_height=640)
        self.session, self.path = session, path
        self.tags = tags
        self.set_by_rules = set_by_rules or {}  # key -> (value, rule uid, label)
        self.page = Adw.PreferencesPage()
        view = Adw.ToolbarView(content=self.page)
        view.add_top_bar(Adw.HeaderBar())
        self.set_child(view)
        self._signature = None
        namespaces = X.namespaces()
        session.scheduler.request([path], {'size', 'mime'} | {P.META + ns for ns in namespaces}, INTERACTIVE)
        self._timer = GLib.timeout_add(REFRESH_MS, self._refresh)
        self.connect('closed', self._on_closed)
        self._refresh()

    def _on_closed(self, *_):
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = 0

    def _records(self):
        store = self.session.store
        return {ns: store.get(self.path, P.META + ns) for ns in X.namespaces()}

    def _refresh(self):
        ev = self.session.evaluator
        ctx = ev.ctx
        records = self._records()
        file_vals = {f.key: P.read_field(f.key, self.path, ctx) for f in X.all_fields(include_file=True)
                     if f.namespace == 'file'}
        sig = (tuple(sorted((k, repr(v)) for k, v in file_vals.items())),
               tuple(sorted((ns, repr(r)) for ns, r in records.items())))
        if sig != self._signature:
            self._signature = sig
            self._rebuild(file_vals, records)
        pending = any(r is None for r in records.values()) and not ctx.is_dir(self.path)
        if not pending:
            self._timer = 0
            return GLib.SOURCE_REMOVE
        return GLib.SOURCE_CONTINUE

    def _rebuild(self, file_vals, records):
        for g in list(getattr(self, '_groups', [])):
            self.page.remove(g)
        self._groups = []

        head = Adw.PreferencesGroup(title='File', description=GLib.markup_escape_text(self.path))
        if self.tags:
            row = Adw.ActionRow(title='Tags', use_markup=True)
            lab = Gtk.Label(use_markup=True, wrap=True, xalign=1)
            lab.set_markup(' '.join(tag_chip(t) for t in self.tags))
            row.add_suffix(lab)
            head.add(row)
        for key, v in file_vals.items():
            fi = next(f for f in X.all_fields(include_file=True) if f.key == key)
            head.add(self._row(fi.label, key, '…' if v is None else '—' if v is P.MISSING else _fmt(v),
                               'stat / libmagic'))
        self._add(head)

        if self.set_by_rules:
            g = Adw.PreferencesGroup(title='Set by rules',
                                     description='Values rules gave this file. Fields that can be written '
                                                 'back are only written when you apply a plan.')
            for key, (value, _uid, label) in sorted(self.set_by_rules.items()):
                rec = records.get(key.partition('.')[0])
                g.add(self._row(key, f'by “{label}”', _fmt(value), None,
                                writable=bool(rec and rec.extractor and key.partition('.')[2] in rec.writable)))
            self._add(g)

        infos = {f.key: f for f in X.all_fields()}
        for ns, rec in sorted(records.items()):
            if rec is None:
                g = Adw.PreferencesGroup(title=ns.capitalize())
                g.add(Adw.ActionRow(title='Waiting for extraction…', css_classes=['dim-label']))
                self._add(g)
                continue
            if rec.extractor is None:
                continue  # not this kind of file
            ext = X.get(rec.extractor)
            desc = f'from {rec.extractor} v{rec.version}'
            if rec.error:
                desc += f' · {rec.error}'
            g = Adw.PreferencesGroup(title=ns.capitalize(), description=GLib.markup_escape_text(desc))
            fields = ext.fields if ext else {k: None for k in rec.values}
            for name in fields:
                if name not in rec.values:
                    continue
                key = f'{ns}.{name}'
                fi = infos.get(key)
                g.add(self._row(fi.label if fi else name, key, _fmt(rec.values[name]), None,
                                writable=name in rec.writable,
                                blocked=rec.write_blocked if (ext and ext.fields.get(name)
                                                              and ext.fields[name].writable) else ''))
            self._add(g)

    def _add(self, g):
        self.page.add(g)
        self._groups.append(g)

    def _row(self, title, key, value, source, writable=False, blocked=''):
        row = Adw.ActionRow(title=GLib.markup_escape_text(title), subtitle=GLib.markup_escape_text(key),
                            subtitle_selectable=True)
        # Short values stay on one line; long ones (descriptions) wrap.
        val = Gtk.Label(label=value, selectable=True, xalign=1, wrap=len(value) > 32,
                        wrap_mode=2, max_width_chars=40)  # WORD_CHAR
        row.add_suffix(val)
        if writable:
            row.add_suffix(Gtk.Image(icon_name='document-edit-symbolic',
                                     tooltip_text='Can be written back to the file'))
        elif blocked:
            row.add_suffix(Gtk.Image(icon_name='changes-prevent-symbolic',
                                     tooltip_text=f'Not writable here: {blocked}'))
        if source:
            row.set_tooltip_text(f'Source: {source}')
        return row

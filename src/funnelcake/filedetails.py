# SPDX-License-Identifier: GPL-3.0-or-later
"""File details: every tag and field a file has, where each came from
(an extractor, a rule, or another file or folder it was inherited from),
whether it could be written back, and the history of what each rule did to
the file in the last evaluation.

Opening the dialog asks the workers for any namespace not extracted yet,
at interactive priority, and the dialog fills in as results arrive.
"""

from __future__ import annotations

from gi.repository import Adw, GLib, Gtk

from .core import describe as D, extractors as X, program as P
from .core.scheduler import INTERACTIVE
from .tokens import markup, tag_chip

REFRESH_MS = 400


def _fmt(v) -> str:
    if isinstance(v, (list, tuple)):
        return ', '.join(_fmt(x) for x in v)
    if isinstance(v, float):
        return f'{v:g}'
    return str(v)


class FileDetails(Adw.Dialog):
    def __init__(self, session, path: str, evaluation: P.Evaluation | None = None, program=()):
        super().__init__(title=path.rsplit('/', 1)[-1] or path, content_width=560, content_height=680)
        self.session, self.path = session, path
        self.evaluation, self.program = evaluation, list(program)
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
        ev = self.evaluation
        ctx = ev.ctx if ev is not None and ev.ctx is not None else self.session.evaluator.ctx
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
        ev = self.evaluation
        ctx = ev.ctx if ev is not None else None
        for key, v in file_vals.items():
            fi = next(f for f in X.all_fields(include_file=True) if f.key == key)
            head.add(self._row(fi.label, key, '…' if v is None else '—' if v is P.MISSING else _fmt(v),
                               'stat / libmagic'))
        self._add(head)
        if ctx is None:
            return self._extracted(records)

        tags = sorted(t for t, members in ev.tags.items() if self.path in members)
        if tags:
            g = Adw.PreferencesGroup(title='Tags')
            for t in tags:
                source, backing, _w, inherited = ev.provenance('#' + t, self.path)
                where = ev.origin('#' + t, self.path)[0]
                if inherited:
                    origins = where if isinstance(where, list) else [where]
                    sub = f'⤓ inherited from {origins[0]}' + (f' and {len(origins) - 1} more'
                                                              if len(origins) > 1 else '')
                    sub += f' · added there by “{source}”'
                else:
                    sub = f'added by “{source}”'
                    if ev.origin('#' + t, self.path)[1]:
                        sub += ' · passed on'
                row = Adw.ActionRow(title=tag_chip(t, inherited), use_markup=True,
                                    subtitle=GLib.markup_escape_text(sub), subtitle_selectable=True)
                g.add(row)
            self._add(g)

        # Fields rules gave this file, or that it inherits.
        keys = sorted(set(ev.fields) | {k for k in ctx.sources if not k.startswith('#')})
        rows = []
        for key in keys:
            own = ev.fields.get(key, {}).get(self.path)
            if own is not None:
                rec = records.get(key.partition('.')[0])
                passed = ev.origin(key, self.path)[1]
                rows.append(self._row(key, f'by “{own[2]}”' + (' · passed on' if passed else ''), _fmt(own[0]),
                                      None, writable=bool(rec and rec.extractor
                                                          and key.partition('.')[2] in rec.writable)))
                continue
            inh = ctx.inherited(key, self.path) if key in ctx.sources else None
            if inh is None or P._read_own(key, self.path, ctx) is not P.MISSING:
                continue
            value, origins, direction = inh
            arrow = '⤓' if direction == 'down' else '⤒'
            sub = f'{arrow} inherited from {origins[0]}' + (f' and {len(origins) - 1} more'
                                                             if len(origins) > 1 else '')
            rows.append(self._row(key, sub, _fmt(value), None))
        if rows:
            g = Adw.PreferencesGroup(title='Set by rules',
                                     description='Values rules gave this file, or that it inherits. Fields '
                                                 'that can be written back are only written when you apply '
                                                 'a plan.')
            for r in rows:
                g.add(r)
            self._add(g)

        self._extracted(records)
        self._history()

    def _history(self):
        ev = self.evaluation
        steps = P.explain(self.program, ev, self.path) if self.program else []
        g = Adw.PreferencesGroup(title='History',
                                 description='What each rule did to this item in the last evaluation, '
                                             'top to bottom.' if steps else
                                             'No rule matched or changed this item.')
        for stmt, depth, notes in steps:
            title = markup(D.statement(stmt)) if not isinstance(stmt, P.Group) else 'Group'
            if stmt.note:
                title = f'<b>{GLib.markup_escape_text(stmt.note)}</b>  <span alpha="60%">{title}</span>'
            row = Adw.ActionRow(title=title, use_markup=True,
                                subtitle='   '.join(markup(n) for n in notes))
            row.set_title_lines(2)
            row.set_margin_start(depth * 18)
            g.add(row)
        self._add(g)

    def _extracted(self, records):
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

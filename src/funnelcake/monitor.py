# SPDX-License-Identifier: GPL-3.0-or-later
"""Worker monitor: scheduler throughput, plus a per-thread timeline in developer mode."""

from __future__ import annotations

import math
import time

from gi.repository import Adw, Gio, GLib, Gtk

from .core.scheduler import INTERACTIVE, PHASES, SWEEP

REFRESH_MS = 200
TIMELINE_SECONDS = 6.0
LANE_H = 18
LABEL_W = 78

# Readable on both light and dark backgrounds.
PHASE_RGB = {
    'stat': (0.21, 0.52, 0.89),    # blue
    'detect': (0.90, 0.57, 0.04),  # orange
    'hash': (0.57, 0.34, 0.74),    # purple
    'extract': (0.18, 0.66, 0.42),  # green
}


def _fmt_rate(n: float) -> str:
    return f'{n:,.0f}/s' if n >= 10 else f'{n:.1f}/s'


def _fmt_bytes(n: float) -> str:
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if n < 1024:
            return f'{n:.0f} {unit}'
        n /= 1024
    return f'{n:.1f} TiB'


class MonitorWindow(Adw.Window):
    def __init__(self, session_getter, settings: Gio.Settings, **kw):
        super().__init__(title='Worker Monitor', default_width=720, default_height=560, **kw)
        self._session = session_getter
        self._settings = settings
        self._prev = None  # (t, completed, {phase: count}, hashed bytes, writes)
        self._rates = {}

        header = Adw.HeaderBar()
        self.pause_button = Gtk.ToggleButton(icon_name='media-playback-pause-symbolic',
                                             tooltip_text='Pause Workers')
        self.pause_button.connect('toggled', self._on_pause)
        header.pack_start(self.pause_button)

        page = Adw.PreferencesPage()
        self.summary = Adw.PreferencesGroup(title='Scheduler')
        self.row_queue = self._row(self.summary, 'Queued')
        self.row_done = self._row(self.summary, 'Completed')
        self.row_writer = self._row(self.summary, 'Written to cache')
        page.add(self.summary)

        self.phases = Adw.PreferencesGroup(title='Phases')
        self.phase_rows = {p: self._row(self.phases, p) for p in PHASES}
        page.add(self.phases)

        # Developer mode: a per-thread timeline, then each worker's current job.
        self.timeline_group = Adw.PreferencesGroup(
            title='Timeline', description=f'What each worker thread did over the last {TIMELINE_SECONDS:.0f} s')
        self.timeline = Gtk.DrawingArea(content_height=LANE_H * 4 + 44, hexpand=True)
        self.timeline.set_draw_func(self._draw)
        self.timeline_group.add(Gtk.Frame(child=self.timeline))
        page.add(self.timeline_group)
        self.devel = Adw.PreferencesGroup(title='Threads')
        self.worker_rows: list[Adw.ActionRow] = []
        page.add(self.devel)
        for group in (self.timeline_group, self.devel):
            settings.bind('developer-mode', group, 'visible', Gio.SettingsBindFlags.GET)

        self.empty = Adw.StatusPage(icon_name='system-run-symbolic', title='No Scan Running',
                                    description='Scan a folder to start the background workers.')
        self.stack = Gtk.Stack()
        self.stack.add_named(self.empty, 'empty')
        self.stack.add_named(page, 'page')

        view = Adw.ToolbarView(content=self.stack)
        view.add_top_bar(header)
        self.set_content(view)
        self._tick_id = GLib.timeout_add(REFRESH_MS, self._tick)
        self.connect('close-request', self._on_close)

    def _row(self, group, title):
        row = Adw.ActionRow(title=title)
        label = Gtk.Label(css_classes=['numeric', 'dim-label'], xalign=1)
        row.add_suffix(label)
        row.value = label
        group.add(row)
        return row

    def _on_pause(self, button):
        s = self._session()
        if s:
            s.scheduler.set_paused(button.get_active())

    def _on_close(self, *_):
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0
        return False

    # -- refresh -----------------------------------------------------------

    def _tick(self):
        s = self._session()
        self.stack.set_visible_child_name('page' if s else 'empty')
        if not s:
            return GLib.SOURCE_CONTINUE
        sch = s.scheduler
        now = time.monotonic()
        counts = {p: sch.stats[p].count for p in PHASES}
        snap = (now, sch.completed, counts, sch.stats['hash'].bytes, s.store.writes)
        if self._prev:
            dt = now - self._prev[0]
            if dt > 0:
                inst = {'jobs': (snap[1] - self._prev[1]) / dt,
                        'hash_bytes': (snap[3] - self._prev[3]) / dt,
                        'writes': (snap[4] - self._prev[4]) / dt,
                        **{p: (counts[p] - self._prev[2][p]) / dt for p in PHASES}}
                a = 1 - math.exp(-dt / 1.0)  # ~1 s exponential smoothing
                for k, v in inst.items():
                    self._rates[k] = self._rates.get(k, v) + a * (v - self._rates.get(k, v))
        self._prev = snap
        r = self._rates

        by_prio = sch.queued_by_priority()
        state = 'paused · ' if sch.paused else ''
        self.row_queue.value.set_text(
            f'{state}{by_prio.get(INTERACTIVE, 0):,} for rules · {by_prio.get(SWEEP, 0):,} verify sweep')
        self.row_done.value.set_text(f'{sch.completed:,} jobs · {_fmt_rate(r.get("jobs", 0))}'
                                     f' · {sch.nworkers} workers')
        self.row_writer.value.set_text(f'{s.store.writes:,} rows · {_fmt_rate(r.get("writes", 0))}'
                                       f' · {s.store.inbox_size:,} waiting to apply')
        for p, row in self.phase_rows.items():
            st = sch.stats[p]
            avg = (st.seconds / st.count * 1000) if st.count else 0
            extra = f' · {_fmt_bytes(r.get("hash_bytes", 0))}/s' if p == 'hash' else ''
            err = f' · {st.errors:,} errors' if st.errors else ''
            row.value.set_text(f'{st.count:,} · {avg:.2f} ms avg · {_fmt_rate(r.get(p, 0))}{extra}{err}')

        if self.devel.get_visible():
            self._sync_worker_rows(sch)
            self.timeline.set_content_height(LANE_H * sch.nworkers + 44)
            self.timeline.queue_draw()
        return GLib.SOURCE_CONTINUE

    def _sync_worker_rows(self, sch):
        while len(self.worker_rows) < len(sch.workers):
            row = Adw.ActionRow(title_lines=1, subtitle_lines=1)
            row.add_css_class('property')
            self.devel.add(row)
            self.worker_rows.append(row)
        now = time.monotonic()
        for row, ws in zip(self.worker_rows, sch.workers):
            row.set_title(f'{ws.name} · {ws.jobs:,} jobs')
            if ws.phase == 'idle':
                row.set_subtitle(f'idle {now - ws.since:.1f} s')
            else:
                row.set_subtitle(f'{ws.phase} {(now - ws.since) * 1000:.0f} ms  {GLib.markup_escape_text(ws.path)}')

    # -- timeline ----------------------------------------------------------

    def _draw(self, area, cr, width, height):
        s = self._session()
        if not s:
            return
        sch = s.scheduler
        fg = area.get_color()
        now = time.monotonic()
        t_min = now - TIMELINE_SECONDS
        plot_w = max(1, width - LABEL_W)

        def x(t):
            return LABEL_W + (t - t_min) / TIMELINE_SECONDS * plot_w

        cr.select_font_face('monospace')
        cr.set_font_size(11)
        for i, ws in enumerate(sch.workers):
            y = i * LANE_H
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.05 if i % 2 else 0.0)
            cr.rectangle(0, y, width, LANE_H)
            cr.fill()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.7)
            cr.move_to(6, y + LANE_H - 5)
            cr.show_text(ws.name.replace('worker-', 'w'))

        # Completed spans (ring buffer is in time order, newest last). Snap them
        # to whole pixels and merge touching same-phase runs per lane, so the
        # cairo work is bounded by lanes x width, not by the job rate.
        runs: dict[tuple[int, str], list[list[int]]] = {}
        for idx, phase, t0, t1 in reversed(list(sch.spans)):  # copy: atomic under the GIL
            if t1 < t_min:
                break
            x0, x1 = int(max(LABEL_W, x(t0))), int(x(t1)) + 1
            lane = runs.setdefault((idx, phase), [])
            if lane and x1 >= lane[-1][0] - 1:  # iterating backwards in time
                lane[-1][0] = min(lane[-1][0], x0)
            else:
                lane.append([x0, x1])
        for (idx, phase), spans in runs.items():
            cr.set_source_rgb(*PHASE_RGB[phase])
            for x0, x1 in spans:
                cr.rectangle(x0, idx * LANE_H + 3, x1 - x0, LANE_H - 6)
            cr.fill()
        # In-flight phases.
        for i, ws in enumerate(sch.workers):
            if ws.phase in PHASE_RGB:
                cr.set_source_rgba(*PHASE_RGB[ws.phase], 0.6)
                x0 = max(LABEL_W, x(ws.since))
                cr.rectangle(x0, i * LANE_H + 3, max(1.0, width - x0), LANE_H - 6)
                cr.fill()

        # Axis and legend.
        base = sch.nworkers * LANE_H + 4
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.5)
        for sec in range(int(TIMELINE_SECONDS) + 1):
            tx = x(now - sec)
            cr.move_to(tx, base)
            cr.line_to(tx, base + 4)
            cr.stroke()
            label = f'-{sec}s' if sec else 'now'
            cr.move_to(min(tx - 10, width - 7 * len(label) - 2), base + 16)
            cr.show_text(label)
        lx = LABEL_W
        for phase, rgb in PHASE_RGB.items():
            cr.set_source_rgb(*rgb)
            cr.rectangle(lx, base + 26, 10, 10)
            cr.fill()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.8)
            cr.move_to(lx + 13, base + 35)
            cr.show_text(phase)
            lx += 13 + 8 * len(phase) + 10

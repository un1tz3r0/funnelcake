# SPDX-License-Identifier: GPL-3.0-or-later
import sys

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')

from gi.repository import Adw, Gio  # noqa: E402

from .window import FunnelcakeWindow  # noqa: E402


class FunnelcakeApplication(Adw.Application):
    def __init__(self, version: str, app_id: str):
        super().__init__(application_id=app_id,
                         flags=Gio.ApplicationFlags.HANDLES_OPEN,
                         resource_base_path='/io/github/un1tz3r0/Funnelcake')
        self.version = version
        self._action('quit', self._on_quit, ['<primary>q'])
        self._action('about', self._on_about)
        for action, accel in (('win.open-ruleset', '<primary>o'), ('win.scan-root', '<primary><shift>o'),
                              ('win.save', '<primary>s'), ('win.save-as', '<primary><shift>s'),
                              ('win.export-set', '<primary>e'), ('win.export-fileset', '<primary><shift>e'),
                              ('win.show-monitor', '<primary>m'), ('window.close', '<primary>w')):
            self.set_accels_for_action(action, [accel])

    def do_startup(self):
        Adw.Application.do_startup(self)
        from .core import extractors
        extractors.load_plugins()
        self.settings = Gio.Settings.new('io.github.un1tz3r0.Funnelcake')
        self.add_action(self.settings.create_action('developer-mode'))

    def _on_quit(self, *_):
        # Close windows normally, so unsaved-changes prompts and cache flushes run.
        for win in list(self.get_windows()):
            win.close()

    def do_activate(self):
        win = self.props.active_window or FunnelcakeWindow(application=self)
        win.present()

    def do_open(self, files, _n_files, _hint):
        """``funnelcake FOLDER`` (or the backup-drive agent) scans FOLDER."""
        for f in files:
            path = f.get_path()
            if not path:
                continue
            win = next((w for w in self.get_windows()
                        if isinstance(w, FunnelcakeWindow) and w.session is None), None)
            win = win or FunnelcakeWindow(application=self)
            win.present()
            win.scan(path)

    def _on_about(self, *_):
        Adw.AboutDialog(
            application_name='Funnelcake',
            application_icon=self.get_application_id(),
            developer_name='un1tz3r0',
            version=self.version,
            website='https://github.com/un1tz3r0/funnelcake',
            issue_url='https://github.com/un1tz3r0/funnelcake/issues',
            license_type='gpl-3-0',
        ).present(self.props.active_window)

    def _action(self, name, callback, accels=None):
        action = Gio.SimpleAction.new(name, None)
        action.connect('activate', callback)
        self.add_action(action)
        if accels:
            self.set_accels_for_action(f'app.{name}', accels)


def main(version: str, app_id: str) -> int:
    return FunnelcakeApplication(version, app_id).run(sys.argv)

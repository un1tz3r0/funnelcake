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
                         flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
                         resource_base_path='/io/github/un1tz3r0/Funnelcake')
        self.version = version
        self._action('quit', lambda *_: self.quit(), ['<primary>q'])
        self._action('about', self._on_about)
        self.set_accels_for_action('win.open-root', ['<primary>o'])
        self.set_accels_for_action('win.pin-baseline', ['<primary>Return'])
        self.set_accels_for_action('win.export-set', ['<primary>e'])

    def do_activate(self):
        win = self.props.active_window or FunnelcakeWindow(application=self)
        win.present()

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

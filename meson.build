project('funnelcake',
  version: '0.1.0',
  meson_version: '>= 1.0.0',
  license: 'GPL-3.0-or-later',
  default_options: ['warning_level=2'],
)

application_id = 'io.github.un1tz3r0.Funnelcake'

i18n = import('i18n')
gnome = import('gnome')
python = import('python')

py = python.find_installation('python3')
# Pure Python: we need the GI typelibs at runtime, not -dev packages.
gi_check = run_command(py, '-c', '''
import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk
assert (Gtk.MAJOR_VERSION, Gtk.MINOR_VERSION) >= (4, 14), "GTK >= 4.14 required"
assert (Adw.MAJOR_VERSION, Adw.MINOR_VERSION) >= (1, 7), "libadwaita >= 1.7 required (Adw.WrapBox)"
''', check: false)
if gi_check.returncode() != 0
  error('PyGObject with GTK 4.14+ and libadwaita 1.7+ is required:\n' + gi_check.stderr())
endif
find_program('blueprint-compiler')

pkgdatadir = get_option('prefix') / get_option('datadir') / meson.project_name()
moduledir = pkgdatadir / 'funnelcake'

subdir('data')
subdir('src')

gnome.post_install(
  glib_compile_schemas: true,
  gtk_update_icon_cache: true,
  update_desktop_database: true,
)

# `meson devenv -C _build` then `funnelcake` runs the uninstalled build.
devenv = environment()
devenv.prepend('PATH', meson.current_build_dir() / 'src')
devenv.set('GSETTINGS_SCHEMA_DIR', meson.current_build_dir() / 'data')
meson.add_devenv(devenv)

pytest = find_program('pytest', 'pytest-3', required: false)
if pytest.found()
  test('pytest', pytest, args: ['-q', meson.project_source_root() / 'tests'],
    workdir: meson.project_source_root())
endif

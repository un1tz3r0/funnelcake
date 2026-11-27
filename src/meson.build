blueprints = custom_target('blueprints',
  input: files('ui/window.blp'),
  output: '.',
  command: [find_program('blueprint-compiler'), 'batch-compile', '@OUTPUT@', '@CURRENT_SOURCE_DIR@', '@INPUT@'],
)

gnome.compile_resources('funnelcake',
  'funnelcake.gresource.xml',
  gresource_bundle: true,
  install: true,
  install_dir: pkgdatadir,
  dependencies: blueprints,
)

conf = configuration_data()
conf.set('PYTHON', py.full_path())
conf.set('VERSION', meson.project_version())
conf.set('APP_ID', application_id)
conf.set('localedir', get_option('prefix') / get_option('localedir'))
conf.set('pkgdatadir', pkgdatadir)
# Uninstalled paths, used when running via `meson devenv`.
conf.set('srcdir', meson.current_source_dir())
conf.set('builddir', meson.current_build_dir())

configure_file(
  input: 'funnelcake.in',
  output: 'funnelcake',
  configuration: conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'r-xr-xr-x',
)

install_subdir('funnelcake', install_dir: pkgdatadir, exclude_directories: ['__pycache__', 'core/__pycache__', 'mounter/__pycache__'])

configure_file(
  input: 'funnelcake-mounter.in',
  output: 'funnelcake-mounter',
  configuration: conf,
  install: true,
  install_dir: get_option('bindir'),
  install_mode: 'r-xr-xr-x',
)

conf = configuration_data()
conf.set('APP_ID', application_id)

desktop_file = configure_file(
  input: 'io.github.un1tz3r0.Funnelcake.desktop.in',
  output: application_id + '.desktop',
  configuration: conf,
  install: true,
  install_dir: get_option('datadir') / 'applications',
)

metainfo_file = configure_file(
  input: 'io.github.un1tz3r0.Funnelcake.metainfo.xml.in',
  output: application_id + '.metainfo.xml',
  configuration: conf,
  install: true,
  install_dir: get_option('datadir') / 'metainfo',
)

install_data(application_id + '.gschema.xml',
  install_dir: get_option('datadir') / 'glib-2.0' / 'schemas')

# Compiled schema in the build dir so `meson devenv` works uninstalled.
gnome.compile_schemas(build_by_default: true, depend_files: files(application_id + '.gschema.xml'))

desktop_utils = find_program('desktop-file-validate', required: false)
if desktop_utils.found()
  test('validate-desktop', desktop_utils, args: [desktop_file])
endif
appstreamcli = find_program('appstreamcli', required: false)
if appstreamcli.found()
  test('validate-metainfo', appstreamcli, args: ['validate', '--no-net', '--explain', metainfo_file])
endif
glib_compile_schemas = find_program('glib-compile-schemas', required: false)
if glib_compile_schemas.found()
  test('validate-schema', glib_compile_schemas, args: ['--strict', '--dry-run', meson.current_source_dir()])
endif

install_data('icons/' + application_id + '.svg',
  install_dir: get_option('datadir') / 'icons' / 'hicolor' / 'scalable' / 'apps')

service_conf = configuration_data()
service_conf.set('APP_ID', application_id)
service_conf.set('bindir', get_option('prefix') / get_option('bindir'))
configure_file(
  input: application_id + '.service.in',
  output: application_id + '.service',
  configuration: service_conf,
  install: true,
  install_dir: get_option('datadir') / 'dbus-1' / 'services',
)

# Backup-drive agent (user session). The root helper's system files live in
# mountd/ and are installed separately by tools/install-mountd.sh.
mounter_conf = configuration_data()
mounter_conf.set('ICON', application_id)
mounter_desktop = configure_file(
  input: 'io.github.un1tz3r0.Funnelcake.Mounter.desktop.in',
  output: application_id + '.Mounter.desktop',
  configuration: mounter_conf,
  install: true,
  install_dir: get_option('datadir') / 'applications',
)
if desktop_utils.found()
  test('validate-mounter-desktop', desktop_utils, args: [mounter_desktop])
endif
xmllint = find_program('xmllint', required: false)
if xmllint.found()
  test('validate-polkit-policy', xmllint, args: ['--noout', files('mountd/io.github.un1tz3r0.Funnelcake.MountHelper.policy')])
  test('validate-dbus-policy', xmllint, args: ['--noout', files('mountd/io.github.un1tz3r0.Funnelcake.MountHelper.conf')])
endif

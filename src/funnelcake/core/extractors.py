# SPDX-License-Identifier: GPL-3.0-or-later
"""Metadata extractors, and the plugin API for adding more.

An extractor reads fields out of files of some mime types, e.g. an audio
file's artist and album. Fields live in a *namespace* (``audio``,
``image``, ...) and rules refer to them as ``namespace.field``. Several
extractors may serve one namespace; for each file the available ones are
tried in priority order and the first that succeeds is recorded, so
provenance always names the extractor that produced a value.

Results are cached per file (validated by size and mtime) and only
recomputed when the file changes or the extractor's ``version`` goes up.

Writing a plugin
----------------

Put a ``.py`` file in ``~/.local/share/funnelcake/plugins/``, or ship a
package with an entry point in the ``funnelcake.extractors`` group that
points at an :class:`Extractor` subclass or instance::

    from funnelcake.core.extractors import Extractor, Field, register

    @register
    class Ebooks(Extractor):
        name = 'epub-meta'          # unique; shown as provenance
        namespace = 'book'          # rules use book.title, book.author
        version = 1                 # bump when extract() output changes
        mime_types = ('application/epub+zip',)
        fields = {
            'title': Field('str', 'Title', writable=True),
            'author': Field('str', 'Author', writable=True),
            'pages': Field('int', 'Pages'),
        }

        def extract(self, path):
            ...                     # return {'title': ..., 'author': ...}

        # Optional: support writing fields back into the file.
        def can_write(self, path, names):
            return os.access(path, os.W_OK), 'read-only file'

        def write(self, path, changes):
            ...

``extract`` runs in worker threads, so it must not touch GTK and must be
safe to call concurrently. Raise any exception for files it can't read;
the error is recorded and the next extractor for the namespace is tried.
Field types: ``str``, ``int``, ``float``, ``bool``, ``date`` (ISO 8601
text, compared as text so ``2015`` < ``2015-06-01``) and ``list``.
"""

from __future__ import annotations

import fnmatch
import importlib.metadata
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger('funnelcake.extractors')

TYPES = ('str', 'int', 'float', 'bool', 'date', 'list')
ENTRY_POINT_GROUP = 'funnelcake.extractors'


@dataclass(frozen=True)
class Field:
    type: str = 'str'
    label: str = ''
    writable: bool = False      # the extractor can write it back (subject to can_write)
    doc: str = ''


class Extractor:
    name: str = ''
    namespace: str = ''
    version: int = 1
    priority: int = 50           # lower runs first within a namespace
    mime_types: tuple[str, ...] = ()
    fields: dict[str, Field] = {}

    def available(self) -> bool:
        """Whether this extractor's libraries or tools are installed."""
        return True

    def accepts(self, mime: str) -> bool:
        return any(fnmatch.fnmatchcase(mime, g) for g in self.mime_types)

    def extract(self, path: str) -> dict:
        raise NotImplementedError

    @property
    def can_write_any(self) -> bool:
        return type(self).write is not Extractor.write and any(f.writable for f in self.fields.values())

    def can_write(self, path: str, names) -> tuple[bool, str]:
        """Whether *names* could be written to *path* now, and why not."""
        if not os.access(path, os.W_OK):
            return False, 'file is read-only (or on a read-only mount)'
        return True, ''

    def write(self, path: str, changes: dict) -> None:
        raise NotImplementedError(f'{self.name} cannot write metadata')


@dataclass(frozen=True)
class Extracted:
    """One namespace's fields for one file, with where they came from.

    ``extractor`` is None when no extractor applies to the file (it isn't
    that kind of file), which is a known answer, not a pending one."""

    namespace: str
    extractor: str | None = None
    version: int = 0
    values: dict = field(default_factory=dict, hash=False, compare=True)
    error: str | None = None
    writable: frozenset[str] = frozenset()
    write_blocked: str = ''      # why writable fields can't be written to this file

    def to_json(self) -> str:
        return json.dumps({'values': self.values, 'error': self.error,
                           'writable': sorted(self.writable), 'blocked': self.write_blocked},
                          ensure_ascii=False, default=str)

    @classmethod
    def from_json(cls, namespace, extractor, version, text) -> 'Extracted':
        d = json.loads(text)
        return cls(namespace, extractor, version, d.get('values') or {}, d.get('error'),
                   frozenset(d.get('writable') or ()), d.get('blocked') or '')


@dataclass(frozen=True)
class FieldInfo:
    key: str                     # namespace.field
    namespace: str
    name: str
    type: str
    label: str
    writable: bool
    extractors: tuple[str, ...]


# --------------------------------------------------------------------------
# Registry

_lock = threading.Lock()
_registry: list[Extractor] = []
_load_errors: list[tuple[str, str]] = []
_loaded = False


def register(ext):
    """Register an extractor class or instance. Usable as a decorator."""
    inst = ext() if isinstance(ext, type) else ext
    if not inst.name or not inst.namespace:
        raise ValueError(f'{ext!r} needs a name and a namespace')
    for f in inst.fields.values():
        if f.type not in TYPES:
            raise ValueError(f'{inst.name}: unknown field type {f.type!r}')
    with _lock:
        _registry[:] = [e for e in _registry if e.name != inst.name]
        _registry.append(inst)
        _registry.sort(key=lambda e: (e.namespace, e.priority, e.name))
    return ext


def plugin_dir() -> Path:
    base = os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share')
    return Path(base) / 'funnelcake' / 'plugins'


def load_plugins(directory: Path | None = None, entry_points: bool = True):
    """Load built-ins, entry-point plugins and plugin files. Safe to call
    more than once; errors are logged and kept for :func:`load_errors`."""
    global _loaded
    with _lock:
        first = not _loaded
        _loaded = True
    if first:
        from . import builtin_extractors  # noqa: F401 - registers on import
    if entry_points:
        for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
            try:
                register(ep.load())
            except Exception as e:  # noqa: BLE001 - a broken plugin mustn't stop the app
                _load_errors.append((f'entry point {ep.name}', str(e)))
                log.warning('plugin %s failed to load: %s', ep.name, e)
    d = directory or plugin_dir()
    if d.is_dir():
        for path in sorted(d.glob('*.py')):
            try:
                spec = importlib.util.spec_from_file_location(f'funnelcake_plugin_{path.stem}', path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                for ext in getattr(mod, 'EXTRACTORS', ()):
                    register(ext)
            except Exception as e:  # noqa: BLE001
                _load_errors.append((str(path), str(e)))
                log.warning('plugin %s failed to load: %s', path, e)


def load_errors() -> list[tuple[str, str]]:
    return list(_load_errors)


def extractors(namespace: str | None = None, *, only_available=True) -> list[Extractor]:
    if not _loaded:
        load_plugins()
    with _lock:
        out = list(_registry)
    return [e for e in out if (namespace is None or e.namespace == namespace)
            and (not only_available or _available(e))]


_avail_cache: dict[str, bool] = {}


def _available(e: Extractor) -> bool:
    if e.name not in _avail_cache:
        try:
            _avail_cache[e.name] = bool(e.available())
        except Exception:  # noqa: BLE001
            _avail_cache[e.name] = False
    return _avail_cache[e.name]


def get(name: str) -> Extractor | None:
    return next((e for e in extractors(only_available=False) if e.name == name), None)


def namespaces() -> list[str]:
    return sorted({e.namespace for e in extractors()})


def all_fields(include_file: bool = False) -> list[FieldInfo]:
    """Every field any available extractor declares, merged by key; with
    *include_file*, also the built-in ``file.*`` fields, first."""
    merged: dict[str, FieldInfo] = {}
    head: list[FieldInfo] = []
    if include_file:
        from .builtin_extractors import FILE_FIELDS
        head = [FieldInfo(f'file.{n}', 'file', n, f.type, f.label, False, ())
                for n, f in FILE_FIELDS.items()]
    for e in extractors():
        for name, f in e.fields.items():
            key = f'{e.namespace}.{name}'
            old = merged.get(key)
            merged[key] = FieldInfo(
                key, e.namespace, name, f.type, (old.label if old else '') or f.label or name,
                (old.writable if old else False) or (f.writable and e.can_write_any),
                (old.extractors if old else ()) + (e.name,))
    return head + sorted(merged.values(), key=lambda fi: (fi.namespace, fi.label.lower()))


def ns_signature(namespace: str) -> int:
    """Changes whenever the set of extractors (or their versions) serving
    *namespace* changes, so cached "nothing applies" answers expire."""
    import zlib
    sig = ','.join(f'{e.name}:{e.version}' for e in extractors(namespace))
    return zlib.crc32(sig.encode()) & 0x7fffffff


def not_applicable(namespace: str, error: str | None = None) -> Extracted:
    return Extracted(namespace, None, ns_signature(namespace), {}, error)


def extract(namespace: str, path: str, mime: str) -> Extracted:
    """Run the first suitable extractor of *namespace* on *path*."""
    errors = []
    for e in extractors(namespace):
        if not e.accepts(mime):
            continue
        try:
            values = e.extract(path)
        except Exception as ex:  # noqa: BLE001 - try the next one
            errors.append(f'{e.name}: {ex}')
            continue
        values = {k: v for k, v in (values or {}).items() if v not in (None, '', [])}
        writable, blocked = frozenset(), ''
        names = [n for n, f in e.fields.items() if f.writable]
        if names and e.can_write_any:
            try:
                ok, why = e.can_write(path, names)
            except Exception as ex:  # noqa: BLE001
                ok, why = False, str(ex)
            writable, blocked = (frozenset(names), '') if ok else (frozenset(), why)
        return Extracted(namespace, e.name, e.version, values, None, writable, blocked)
    return not_applicable(namespace, '; '.join(errors) if errors else None)


def current_version(name: str | None) -> int | None:
    e = get(name) if name else None
    return e.version if e else None


# Helpers for extractor authors -------------------------------------------

def run_tool(args: list[str], timeout: float = 20) -> str:
    """Run a command-line tool and return its stdout, raising on failure."""
    proc = subprocess.run(args, capture_output=True, timeout=timeout, check=False)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or b'').decode(errors='replace').strip()[:300]
                           or f'{args[0]} exited with {proc.returncode}')
    return proc.stdout.decode(errors='replace')


def have_tool(name: str) -> bool:
    return shutil.which(name) is not None


def have_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None

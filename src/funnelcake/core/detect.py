# SPDX-License-Identifier: GPL-3.0-or-later
"""libmagic content detection through ctypes.

This calls ``libmagic.so.1`` directly, which the ``file`` package installs
everywhere, so no Python binding is needed. libmagic handles are not
thread-safe, so each worker thread gets its own. ctypes releases the GIL
during the call, so detection runs truly parallel.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading

MAGIC_NONE = 0x0000000
MAGIC_SYMLINK = 0x0000002  # not used: we never follow links out of the scan root
MAGIC_MIME_TYPE = 0x0000010
MAGIC_ERROR = 0x0000200

_lib = None
_name = ctypes.util.find_library('magic') or 'libmagic.so.1'
try:
    _lib = ctypes.CDLL(_name)
    _lib.magic_open.restype = ctypes.c_void_p
    _lib.magic_open.argtypes = [ctypes.c_int]
    _lib.magic_load.restype = ctypes.c_int
    _lib.magic_load.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    _lib.magic_file.restype = ctypes.c_char_p
    _lib.magic_file.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    _lib.magic_setflags.restype = ctypes.c_int
    _lib.magic_setflags.argtypes = [ctypes.c_void_p, ctypes.c_int]
    _lib.magic_error.restype = ctypes.c_char_p
    _lib.magic_error.argtypes = [ctypes.c_void_p]
except OSError:  # pragma: no cover - depends on the system
    _lib = None

_local = threading.local()


def available() -> bool:
    return _lib is not None


def _handle():
    h = getattr(_local, 'h', None)
    if h is None:
        if _lib is None:
            raise RuntimeError('libmagic not found (install the libmagic1 / file-libs package)')
        h = _lib.magic_open(MAGIC_ERROR)
        if not h or _lib.magic_load(h, None) != 0:
            raise RuntimeError('could not load the libmagic database')
        _local.h = h
    return h


def detect(path: str) -> tuple[str, str]:
    """Return (mime type, human description) for the regular file *path*."""
    h = _handle()
    bpath = os.fsencode(path)
    _lib.magic_setflags(h, MAGIC_MIME_TYPE)
    mime = _lib.magic_file(h, bpath)
    if mime is None:
        raise OSError(_lib.magic_error(h).decode(errors='replace'))
    mime = mime.decode()
    _lib.magic_setflags(h, MAGIC_NONE)
    desc = _lib.magic_file(h, bpath)
    return mime, (desc or b'').decode(errors='replace')

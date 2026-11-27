# SPDX-License-Identifier: GPL-3.0-or-later
"""libmagic content detection.

Supports both Python bindings: ``python-magic`` (PyPI ``python-magic``) and
the binding shipped with file(1) (Debian ``python3-magic``, PyPI
``file-magic``). Both are imported as ``magic``.
"""

from __future__ import annotations

import threading

try:
    import magic as _magic
except ImportError:  # pragma: no cover - depends on the system
    _magic = None

_lock = threading.Lock()


def available() -> bool:
    return _magic is not None


def detect(path: str) -> tuple[str, str]:
    """Return (mime type, human description) for *path*."""
    if _magic is None:
        raise RuntimeError('no libmagic Python binding installed (python3-magic)')
    with _lock:  # libmagic handles are not thread-safe
        if hasattr(_magic, 'detect_from_filename'):  # file-magic
            r = _magic.detect_from_filename(path)
            return r.mime_type, r.name
        return (_magic.from_file(path, mime=True), _magic.from_file(path))  # python-magic

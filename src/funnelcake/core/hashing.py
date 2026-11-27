# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import hashlib

ALGO = 'blake2b-256'


def hash_file(path: str, chunk: int = 1 << 20) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, 'rb') as f:
        while block := f.read(chunk):
            h.update(block)
    return f'{ALGO}:{h.hexdigest()}'

# SPDX-License-Identifier: GPL-3.0-or-later
"""Builds and queries private plocate databases for a scanned root.

Each scanned root, e.g. a mounted backup of an old laptop, gets its own
database under the user cache dir. Funnelcake never touches the system
database or needs root.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import Iterator


def cache_dir() -> Path:
    base = os.environ.get('XDG_CACHE_HOME') or os.path.expanduser('~/.cache')
    d = Path(base) / 'funnelcake'
    d.mkdir(parents=True, exist_ok=True)
    return d


def db_path_for(root: str | os.PathLike) -> Path:
    root = os.path.realpath(root)
    key = hashlib.sha1(root.encode()).hexdigest()[:16]
    return cache_dir() / f'locate-{key}.db'


def require(tool: str) -> str:
    exe = shutil.which(tool)
    if not exe:
        raise FileNotFoundError(f'{tool} not found; install the plocate package')
    return exe


def build_db(root: str | os.PathLike, db: Path | None = None) -> Path:
    """Index *root* with plocate's updatedb into a private database."""
    root = os.path.realpath(root)
    db = db or db_path_for(root)
    subprocess.run(
        [
            require('updatedb'),
            '--database-root', root,
            '--output', str(db),
            # Unprivileged private db: record everything, skip visibility checks.
            '--require-visibility', 'no',
            '--prune-bind-mounts', 'no',
            '--prunepaths', '',
            '--prunenames', '',
            '--prunefs', '',
        ],
        check=True,
    )
    return db


def list_relative(db: Path, root: str | os.PathLike) -> list[str]:
    """Every indexed path under *root*, rewritten relative to it as
    ``/home/alice/...``. Rules then work unchanged on any backup, wherever it
    is mounted."""
    root = os.path.realpath(root).rstrip('/')
    n = len(root)
    return [p[n:] for p in query(db) if p.startswith(root + '/')]


def query(db: Path, pattern: str = '', *, regex: bool = False, basename: bool = False,
          ignore_case: bool = False) -> Iterator[str]:
    """Stream matching paths from *db*. An empty pattern lists everything."""
    args = [require('plocate'), '--database', str(db), '--null']
    if ignore_case:
        args.append('--ignore-case')
    if basename:
        args.append('--basename')
    if not pattern:
        args += ['--regex', '^/']
    elif regex:
        args += ['--regex', pattern]
    else:
        args.append(pattern)
    with subprocess.Popen(args, stdout=subprocess.PIPE) as proc:
        buf = b''
        assert proc.stdout is not None
        while chunk := proc.stdout.read(1 << 16):
            buf += chunk
            *items, buf = buf.split(b'\0')
            for item in items:
                yield os.fsdecode(item)
        if buf:
            yield os.fsdecode(buf)
    # plocate exits 1 when nothing matched, which is not an error here.
    if proc.returncode not in (0, 1):
        raise subprocess.CalledProcessError(proc.returncode, args)

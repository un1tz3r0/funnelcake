# SPDX-License-Identifier: GPL-3.0-or-later
"""Portable ``.fileset.xz.json`` snapshots: rules, roots, caches and outputs.

The working store is SQLite (see :mod:`store`). A snapshot is the portable,
archivable form, written on save or export and imported on open::

    {
      "format": "funnelcake-fileset", "version": 1,
      "rules":  { ...ruleset document... },
      "roots":  [ {"path": "/mnt/old", "entries": 123456, "saved_at": "..."} ],
      "fscache": {
        "by_path":    { "/mnt/old": { "/home/a/x.pdf": {"size": 1, "mtime_ns": 2,
                                                         "kind": "file", "content": "<hash>:<size>"} } },
        "by_content": { "<hash>:<size>": ["/mnt/old/home/a/x.pdf", ...] }
      },
      "mdcache": {
        "by_content": { "<hash>:<size>": {"mime": "...", "magic": "..."} },
        "by_path":    { "/mnt/old": { "/home/a/y": {"mime": "...", "magic": "...",
                          "fields": {"audio": {"extractor": "mutagen", "version": 1,
                                               "values": {...}, ...}}} } }
      },
      "outputs": { "documents": {"/mnt/old": ["/home/a/x.pdf", ...]} }
    }

Content keys are ``hash:size``. Metadata for hashed files lives under
``mdcache.by_content``, so it is shared by identical copies. Metadata for
files not hashed yet, and extracted fields (which belong to a path, since
they are validated by its size and mtime), live under ``by_path``. Caches and outputs are optional.
"""

from __future__ import annotations

import datetime
import json
import lzma
import sqlite3
from pathlib import Path

from . import ruleset as RS
from .store import FACTS, SCHEMA

FORMAT = 'funnelcake-fileset'
VERSION = 1


def _ckey(h, size):
    return f'{h}:{size}' if h else None


def build(rs: RS.Ruleset, roots: dict[str, str], *, caches=True,
          outputs: dict[str, dict[str, list[str]]] | None = None) -> dict:
    """*roots* maps each root path to its SQLite fact store."""
    now = datetime.datetime.now(datetime.UTC).isoformat(timespec='seconds')
    doc = {'format': FORMAT, 'version': VERSION, 'rules': RS.to_data(rs), 'roots': []}
    fs_path, fs_content, md_content, md_path = {}, {}, {}, {}
    for root, db in roots.items():
        conn = sqlite3.connect(db)
        n = 0
        rp_fs, rp_md = fs_path.setdefault(root, {}), md_path.setdefault(root, {})
        for relpath, size, mtime_ns, kind, mime, magic, h in conn.execute(
                f'SELECT relpath, {", ".join(FACTS)} FROM files'):
            n += 1
            if not caches:
                continue
            ck = _ckey(h, size)
            rp_fs[relpath] = {'size': size, 'mtime_ns': mtime_ns, 'kind': kind, 'content': ck}
            if ck:
                fs_content.setdefault(ck, []).append(root + relpath)
                md = md_content.setdefault(ck, {})
                if mime:
                    md.update(mime=mime, magic=magic)
            elif mime:
                rp_md[relpath] = {'mime': mime, 'magic': magic}
        if caches:
            for relpath, ns, extractor, version, data in conn.execute('SELECT * FROM extracted'):
                rp_md.setdefault(relpath, {}).setdefault('fields', {})[ns] = {
                    'extractor': extractor, 'version': version, **json.loads(data)}
        conn.close()
        doc['roots'].append({'path': root, 'entries': n, 'saved_at': now})
    if caches:
        doc['fscache'] = {'by_path': fs_path, 'by_content': fs_content}
        doc['mdcache'] = {'by_content': md_content, 'by_path': md_path}
    if outputs is not None:
        doc['outputs'] = outputs
    return doc


def save(doc: dict, path: str | Path):
    path = Path(path)
    tmp = path.with_name(path.name + '.tmp')
    with lzma.open(tmp, 'wt', encoding='utf-8', preset=6) as f:
        json.dump(doc, f, ensure_ascii=False, separators=(',', ':'))
    tmp.replace(path)


def load(path: str | Path) -> dict:
    with lzma.open(path, 'rt', encoding='utf-8') as f:
        doc = json.load(f)
    if doc.get('format') != FORMAT:
        raise ValueError('not a Funnelcake fileset')
    if doc.get('version', 1) > VERSION:
        raise ValueError('fileset is newer than this Funnelcake supports')
    return doc


def import_root(doc: dict, root: str, db: str | Path) -> int:
    """Merge cached facts for *root* into its SQLite store, without overwriting
    rows the store already has. Returns how many rows were imported."""
    by_path = doc.get('fscache', {}).get('by_path', {}).get(root, {})
    md_content = doc.get('mdcache', {}).get('by_content', {})
    md_path = doc.get('mdcache', {}).get('by_path', {}).get(root, {})
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA)
    rows = []
    for relpath, e in by_path.items():
        ck = e.get('content')
        md = md_content.get(ck, {}) if ck else md_path.get(relpath, {})
        h = ck.rsplit(':', 1)[0] if ck else None
        rows.append((relpath, e.get('size'), e.get('mtime_ns'), e.get('kind'),
                     md.get('mime'), md.get('magic'), h))
    cur = conn.executemany(
        f'INSERT OR IGNORE INTO files (relpath, {", ".join(FACTS)}) VALUES (?,?,?,?,?,?,?)', rows)
    n = cur.rowcount
    for relpath, md in md_path.items():
        for ns, rec in md.get('fields', {}).items():
            rec = dict(rec)
            extractor, version = rec.pop('extractor', None), rec.pop('version', 0)
            conn.execute('INSERT OR IGNORE INTO extracted VALUES (?,?,?,?,?)',
                         (relpath, ns, extractor, version, json.dumps(rec, ensure_ascii=False)))
    conn.commit()
    conn.close()
    return n

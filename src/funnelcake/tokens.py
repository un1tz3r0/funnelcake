# SPDX-License-Identifier: GPL-3.0-or-later
"""Rendering description tokens as Pango markup: tags as coloured chips,
patterns in monospace, symbols in accent colours."""

from __future__ import annotations

import zlib

from gi.repository import GLib

# Adwaita palette (the -3 shades). White text is readable on all of them,
# in both light and dark styles.
TAG_COLORS = ('#1c71d8', '#2190a4', '#2ec27e', '#c88800', '#e66100', '#c01c28',
              '#c061cb', '#813d9c', '#865e3c', '#5e5c64')

SYM_COLORS = {'＋': '#2ec27e', '−': '#e01b24', '✕': '#e66100', '■': '#c01c28', '≔': '#9141ac',
              '→': None}


def tag_color(tag: str) -> str:
    return TAG_COLORS[zlib.crc32(tag.encode()) % len(TAG_COLORS)]


def tag_chip(tag: str) -> str:
    e = GLib.markup_escape_text
    return (f'<span background="{tag_color(tag)}" foreground="#ffffff" weight="bold">'
            f' #{e(tag)} </span>')


def markup(tokens) -> str:
    e = GLib.markup_escape_text
    out = []
    for kind, text in tokens:
        if kind == 'tag':
            out.append(tag_chip(text))
        elif kind == 'pattern':
            out.append(f'<tt><span background="#808080" bgalpha="22%"> {e(text)} </span></tt>')
        elif kind == 'regex':
            out.append(f'<tt><span background="#808080" bgalpha="22%"> /{e(text)}/ </span></tt>')
        elif kind == 'field':
            ns, _, name = text.partition('.')
            out.append(f'<span foreground="#9141ac" weight="bold">{e(ns)}</span>'
                       f'<span alpha="60%">.</span><span weight="bold">{e(name)}</span>')
        elif kind == 'fn':
            out.append(f'<span foreground="#1c71d8" weight="bold">{e(text)}</span>')
        elif kind == 'lit':
            out.append(f'<tt><span foreground="#c64600">{e(text)}</span></tt>')
        elif kind == 'hole':
            out.append('<span background="#e5a50a" bgalpha="35%" weight="bold">\u2009…\u2009</span>')
        elif kind == 'sym':
            color = SYM_COLORS.get(text)
            out.append(f'<span foreground="{color}" weight="bold">{e(text)}</span>' if color
                       else f'<span alpha="70%">{e(text)}</span>')
        elif kind == 'dim':
            out.append(f'<span alpha="60%">{e(text)}</span>')
        else:
            out.append(e(text))
    text = ' '.join(out)
    for a, b in ((' ,', ','), (' ;', ';'), ('</span> <span alpha="60%">(</span> ', '</span><span alpha="60%">(</span>'),
                 (' <span alpha="60%">)</span>', '<span alpha="60%">)</span>')):
        text = text.replace(a, b)
    return text

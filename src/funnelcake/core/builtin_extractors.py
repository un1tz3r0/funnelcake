# SPDX-License-Identifier: GPL-3.0-or-later
"""The extractors Funnelcake ships with. Each one is also an example of the
plugin API in :mod:`funnelcake.core.extractors`."""

from __future__ import annotations

import datetime
import json
import os

from .extractors import Extractor, Field, have_module, have_tool, register, run_tool


def _exif_date(text) -> str | None:
    """EXIF '2014:07:31 18:02:11' -> '2014-07-31 18:02:11'."""
    if not text:
        return None
    text = str(text).strip().replace('\x00', '')
    if len(text) >= 10 and text[4] == ':' and text[7] == ':':
        text = text[:4] + '-' + text[5:7] + '-' + text[8:]
    return text or None


IMAGE_FIELDS = {
    'width': Field('int', 'Width (px)'),
    'height': Field('int', 'Height (px)'),
    'format': Field('str', 'Format'),
    'frames': Field('int', 'Frames'),
    'taken': Field('date', 'Date taken'),
    'camera_make': Field('str', 'Camera make'),
    'camera_model': Field('str', 'Camera model'),
    'orientation': Field('int', 'EXIF orientation'),
    'has_gps': Field('bool', 'Has GPS position'),
}


@register
class PillowImages(Extractor):
    name = 'pillow'
    namespace = 'image'
    version = 1
    priority = 10
    mime_types = ('image/*',)
    fields = IMAGE_FIELDS

    def available(self):
        return have_module('PIL')

    def extract(self, path):
        from PIL import Image
        with Image.open(path) as im:
            out = {'width': im.width, 'height': im.height, 'format': im.format,
                   'frames': getattr(im, 'n_frames', 1)}
            exif = im.getexif()
            if exif:
                out['camera_make'] = (exif.get(0x010F) or '').strip() or None
                out['camera_model'] = (exif.get(0x0110) or '').strip() or None
                out['orientation'] = exif.get(0x0112)
                sub = exif.get_ifd(0x8769)  # Exif sub-IFD
                out['taken'] = _exif_date(sub.get(0x9003) or sub.get(0x9004) or exif.get(0x0132))
                out['has_gps'] = bool(exif.get_ifd(0x8825))
        return out


@register
class IdentifyImages(Extractor):
    """ImageMagick fallback for formats Pillow can't open (PSD, XCF, many RAWs)."""

    name = 'identify'
    namespace = 'image'
    version = 1
    priority = 20
    mime_types = ('image/*', 'application/postscript', 'application/x-xcf')
    fields = IMAGE_FIELDS

    def available(self):
        return have_tool('identify')

    def extract(self, path):
        # ImageMagick 7 doesn't expand a tab escape, so fields are split on the ASCII
        # unit separator. [0]: first frame only; -ping: don't decode pixels.
        sep = '\x1f'
        fmt = sep.join(('%w', '%h', '%m', '%[EXIF:DateTimeOriginal]', '%[EXIF:Make]', '%[EXIF:Model]')) + '\\n'
        text = run_tool(['identify', '-quiet', '-ping', '-format', fmt, path + '[0]'])
        line = text.splitlines()[0].split(sep) if text.strip() else []
        if len(line) < 3:
            raise RuntimeError('identify printed nothing useful')
        line += [''] * (6 - len(line))
        return {'width': int(line[0]), 'height': int(line[1]), 'format': line[2],
                'taken': _exif_date(line[3]), 'camera_make': line[4].strip() or None,
                'camera_model': line[5].strip() or None}


# mutagen "easy" keys we expose, and their field names.
_AUDIO_TAGS = {'title': 'title', 'artist': 'artist', 'album': 'album', 'albumartist': 'albumartist',
               'genre': 'genre', 'date': 'date', 'tracknumber': 'track', 'discnumber': 'disc',
               'composer': 'composer'}


def _first_int(v) -> int | None:
    try:
        return int(str(v).split('/')[0])
    except (TypeError, ValueError):
        return None


@register
class MutagenAudio(Extractor):
    name = 'mutagen'
    namespace = 'audio'
    version = 1
    mime_types = ('audio/*', 'video/mp4', 'application/ogg', 'video/ogg')
    fields = {
        'title': Field('str', 'Title', writable=True),
        'artist': Field('str', 'Artist', writable=True),
        'album': Field('str', 'Album', writable=True),
        'albumartist': Field('str', 'Album artist', writable=True),
        'genre': Field('str', 'Genre', writable=True),
        'date': Field('date', 'Date / year', writable=True),
        'track': Field('int', 'Track number', writable=True),
        'disc': Field('int', 'Disc number', writable=True),
        'composer': Field('str', 'Composer', writable=True),
        'duration': Field('float', 'Duration (s)'),
        'bitrate': Field('int', 'Bitrate (bit/s)'),
        'sample_rate': Field('int', 'Sample rate (Hz)'),
        'channels': Field('int', 'Channels'),
        'codec': Field('str', 'Codec'),
    }

    def available(self):
        return have_module('mutagen')

    def extract(self, path):
        import mutagen
        f = mutagen.File(path, easy=True)
        if f is None:
            raise RuntimeError('not an audio file mutagen understands')
        out: dict = {}
        for key, name in _AUDIO_TAGS.items():
            try:
                vals = f.get(key)
            except Exception:  # noqa: BLE001 - some formats raise for unsupported keys
                vals = None
            if vals:
                v = vals[0] if isinstance(vals, list) else vals
                out[name] = _first_int(v) if name in ('track', 'disc') else str(v)
        info = getattr(f, 'info', None)
        if info is not None:
            out['duration'] = round(float(getattr(info, 'length', 0) or 0), 3) or None
            out['bitrate'] = getattr(info, 'bitrate', None) or None
            out['sample_rate'] = getattr(info, 'sample_rate', None)
            out['channels'] = getattr(info, 'channels', None)
            out['codec'] = getattr(info, 'codec', None) or type(f).__name__
        return out

    def can_write(self, path, names):
        if not os.access(path, os.W_OK):
            return False, 'file is read-only (or on a read-only mount)'
        return True, ''

    def write(self, path, changes):
        import mutagen
        f = mutagen.File(path, easy=True)
        if f is None:
            raise RuntimeError('not an audio file mutagen can write')
        if f.tags is None:
            f.add_tags()
        back = {name: key for key, name in _AUDIO_TAGS.items()}
        for name, value in changes.items():
            key = back.get(name)
            if key is None:
                raise KeyError(f'audio.{name} is not writable')
            if value is None:
                f.pop(key, None)
            else:
                f[key] = [str(value)]
        f.save()


@register
class FfprobeVideo(Extractor):
    name = 'ffprobe'
    namespace = 'video'
    version = 1
    mime_types = ('video/*',)
    fields = {
        'duration': Field('float', 'Duration (s)'),
        'width': Field('int', 'Width (px)'),
        'height': Field('int', 'Height (px)'),
        'video_codec': Field('str', 'Video codec'),
        'audio_codec': Field('str', 'Audio codec'),
        'frame_rate': Field('float', 'Frame rate'),
        'container': Field('str', 'Container'),
        'title': Field('str', 'Title'),
        'created': Field('date', 'Creation time'),
    }

    def available(self):
        return have_tool('ffprobe')

    def extract(self, path):
        d = json.loads(run_tool(['ffprobe', '-v', 'error', '-print_format', 'json',
                                 '-show_format', '-show_streams', path]))
        fmt = d.get('format', {})
        streams = d.get('streams', [])
        v = next((s for s in streams if s.get('codec_type') == 'video'), {})
        a = next((s for s in streams if s.get('codec_type') == 'audio'), {})
        tags = {k.lower(): val for k, val in (fmt.get('tags') or {}).items()}
        rate = None
        if v.get('avg_frame_rate') and '/' in v['avg_frame_rate']:
            n, dnm = v['avg_frame_rate'].split('/')
            rate = round(float(n) / float(dnm), 3) if float(dnm) else None
        created = tags.get('creation_time')
        return {
            'duration': round(float(fmt['duration']), 3) if fmt.get('duration') else None,
            'width': v.get('width'), 'height': v.get('height'),
            'video_codec': v.get('codec_name'), 'audio_codec': a.get('codec_name'),
            'frame_rate': rate, 'container': fmt.get('format_name'),
            'title': tags.get('title'),
            'created': created.replace('T', ' ').rstrip('Z').split('.')[0] if created else None,
        }


@register
class TextStats(Extractor):
    name = 'text-stats'
    namespace = 'text'
    version = 1
    mime_types = ('text/*',)
    fields = {
        'lines': Field('int', 'Lines'),
        'words': Field('int', 'Words'),
        'encoding': Field('str', 'Encoding'),
    }
    MAX_BYTES = 64 << 20

    def extract(self, path):
        if os.path.getsize(path) > self.MAX_BYTES:
            raise RuntimeError('too large to scan')
        with open(path, 'rb') as f:
            data = f.read()
        for enc in ('utf-8', 'utf-16'):
            try:
                text = data.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            enc, text = 'latin-1', data.decode('latin-1')
        return {'lines': text.count('\n') + (1 if text and not text.endswith('\n') else 0),
                'words': len(text.split()), 'encoding': enc}


# The built-in "file" namespace isn't an extractor: its fields come from the
# stat and libmagic facts every file gets. Listed here so the UI can offer them.
FILE_FIELDS = {
    'name': Field('str', 'Name'),
    'extension': Field('str', 'Extension'),
    'size': Field('int', 'Size (bytes)'),
    'modified': Field('date', 'Modified'),
    'mime': Field('str', 'Mime type'),
    'description': Field('str', 'Type description'),
}


def mtime_text(mtime_ns: int | None) -> str | None:
    if mtime_ns is None:
        return None
    return datetime.datetime.fromtimestamp(mtime_ns / 1e9).strftime('%Y-%m-%d %H:%M:%S')

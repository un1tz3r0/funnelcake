# SPDX-License-Identifier: GPL-3.0-or-later
import shutil
import subprocess
import time

import pytest

from funnelcake.core import extractors as X
from funnelcake.core import program as P
from funnelcake.core.session import Session

needs_ffmpeg = pytest.mark.skipif(not shutil.which('ffmpeg'), reason='ffmpeg not installed')


def ffmpeg(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', *args], check=True)


@pytest.fixture(scope='module')
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp('media')
    if shutil.which('ffmpeg'):
        ffmpeg('-f', 'lavfi', '-i', 'sine=frequency=440:duration=0.3', '-metadata', 'artist=The Testers',
               '-metadata', 'album=Unit Tests', '-metadata', 'title=Sine', '-metadata', 'track=3/9',
               '-metadata', 'date=2009', str(d / 'song.flac'))
        ffmpeg('-f', 'lavfi', '-i', 'testsrc=size=64x48:rate=10:duration=0.5', '-c:v', 'mpeg4',
               str(d / 'clip.mkv'))
    from PIL import Image
    im = Image.new('RGB', (32, 24), 'red')
    exif = Image.Exif()
    exif[0x010F] = 'Canon'
    exif[0x0110] = 'EOS 5D'
    exif.get_ifd(0x8769)[0x9003] = '2014:07:31 18:02:11'
    im.save(d / 'photo.jpg', exif=exif)
    (d / 'notes.txt').write_text('two words\nand more\n')
    return d


def test_builtins_are_registered():
    names = {e.name for e in X.extractors(only_available=False)}
    assert {'pillow', 'identify', 'mutagen', 'ffprobe', 'text-stats'} <= names
    keys = {f.key for f in X.all_fields()}
    assert {'audio.artist', 'image.taken', 'video.duration', 'text.lines'} <= keys
    artist = next(f for f in X.all_fields() if f.key == 'audio.artist')
    assert artist.writable and artist.extractors == ('mutagen',)


def test_pillow_reads_exif(media):
    rec = X.extract('image', str(media / 'photo.jpg'), 'image/jpeg')
    assert rec.extractor == 'pillow' and rec.error is None
    assert rec.values['width'] == 32 and rec.values['camera_make'] == 'Canon'
    assert rec.values['taken'] == '2014-07-31 18:02:11'
    assert not rec.writable  # Pillow can't write EXIF in place


@pytest.mark.skipif(not shutil.which('identify'), reason='ImageMagick not installed')
def test_identify_fallback(media):
    rec = X.get('identify').extract(str(media / 'photo.jpg'))
    assert rec['width'] == 32 and rec['height'] == 24 and rec['camera_model'] == 'EOS 5D'
    assert rec['taken'] == '2014-07-31 18:02:11'


@needs_ffmpeg
def test_audio_and_video(media):
    rec = X.extract('audio', str(media / 'song.flac'), 'audio/flac')
    assert rec.extractor == 'mutagen'
    v = rec.values
    assert (v['artist'], v['album'], v['track'], v['date']) == ('The Testers', 'Unit Tests', 3, '2009')
    assert 0.2 < v['duration'] < 0.4
    assert 'artist' in rec.writable
    vid = X.extract('video', str(media / 'clip.mkv'), 'video/x-matroska')
    assert vid.extractor == 'ffprobe' and vid.values['width'] == 64 and vid.values['frame_rate'] == 10


@needs_ffmpeg
def test_audio_write_back(media, tmp_path):
    song = tmp_path / 'w.flac'
    shutil.copy(media / 'song.flac', song)
    X.get('mutagen').write(str(song), {'artist': 'Renamed', 'track': 4})
    v = X.extract('audio', str(song), 'audio/flac').values
    assert v['artist'] == 'Renamed' and v['track'] == 4


def test_read_only_files_are_not_writable(media, tmp_path):
    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg not installed')
    song = tmp_path / 'ro.flac'
    shutil.copy(media / 'song.flac', song)
    song.chmod(0o444)
    rec = X.extract('audio', str(song), 'audio/flac')
    if rec.writable:  # running as root: permissions don't apply
        pytest.skip('running as root')
    assert 'read-only' in rec.write_blocked


def test_not_applicable_and_errors(media, tmp_path):
    rec = X.extract('audio', str(media / 'notes.txt'), 'text/plain')
    assert rec.extractor is None and rec.error is None and rec.version == X.ns_signature('audio')
    bad = tmp_path / 'bad.jpg'
    bad.write_bytes(b'not an image')
    rec = X.extract('image', str(bad), 'image/jpeg')
    assert rec.extractor is None and 'pillow' in rec.error


def test_plugin_files_are_loaded(tmp_path):
    (tmp_path / 'books.py').write_text('''
from funnelcake.core.extractors import Extractor, Field

class Books(Extractor):
    name = 'test-books'
    namespace = 'book'
    mime_types = ('text/plain',)
    fields = {'title': Field('str', 'Title')}

    def extract(self, path):
        return {'title': open(path).readline().strip()}

EXTRACTORS = [Books]
''')
    (tmp_path / 'broken.py').write_text('raise RuntimeError("boom")\n')
    X.load_plugins(tmp_path, entry_points=False)
    assert X.get('test-books') is not None
    assert any('broken.py' in where and 'boom' in why for where, why in X.load_errors())
    assert 'book.title' in {f.key for f in X.all_fields()}


class Facts:
    def __init__(self, d):
        self.d = d

    def get(self, path, fact):
        return self.d.get((path, fact))


def test_field_conditions():
    rec = X.Extracted('audio', 'mutagen', 1, {'artist': 'The Beatles', 'track': 7, 'date': '1969-09-26',
                                              'genre': ['Rock', 'Pop']})
    facts = Facts({('/a.mp3', 'meta:audio'): rec, ('/b.mp3', 'meta:audio'): X.not_applicable('audio'),
                   ('/a.mp3', 'size'): 10, ('/a.mp3', 'mime'): 'audio/mpeg'})
    paths = ['/a.mp3', '/b.mp3', '/c.mp3']

    def hits(**kw):
        r = P.Rule([P.FieldMatch(**kw)], [P.Action(P.ADD, ('x',))], kinds='file')
        e = P.Evaluator(paths, facts).evaluate([r])
        return e.tags.get('x', set()), e.effects[r.uid].pending

    assert hits(field='audio.artist', op='contains', value='beatles') == ({'/a.mp3'}, {'/c.mp3'})
    assert hits(field='audio.artist')[0] == {'/a.mp3'}                       # exists
    assert hits(field='audio.artist', negate=True)[0] == {'/b.mp3'}          # missing (c is pending)
    assert hits(field='audio.track', op='>=', value='7')[0] == {'/a.mp3'}
    assert not hits(field='audio.track', op='>', value='7')[0]
    assert hits(field='audio.date', op='<', value='1970')[0] == {'/a.mp3'}
    assert not hits(field='audio.date', op='<', value='1969')[0]
    assert hits(field='audio.date', op='<=', value='1969')[0] == {'/a.mp3'}  # within 1969
    assert hits(field='audio.genre', op='==', value='pop')[0] == {'/a.mp3'}  # any list element
    assert hits(field='file.extension', op='==', value='MP3')[0] == set(paths)
    assert hits(field='file.size', op='<', value='100') == ({'/a.mp3'}, {'/b.mp3', '/c.mp3'})


@pytest.mark.skipif(not shutil.which('updatedb'), reason='plocate not installed')
def test_session_extracts_and_caches(media, tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    root = tmp_path / 'root'
    shutil.copytree(media, root / 'home')
    rule = P.Rule([P.FieldMatch('image.camera_make', '==', 'canon')], [P.Action(P.ADD, ('canon',))])

    def settle(s, timeout=15):
        deadline = time.monotonic() + timeout
        while True:
            res = s.evaluate([rule], [])
            if not res.current.pending and s.scheduler.queued == 0 and not s.facts_waiting:
                return res
            assert time.monotonic() < deadline
            time.sleep(0.05)

    s = Session(str(root), workers=2)
    try:
        assert settle(s).current.tags['canon'] == {'/home/photo.jpg'}
        assert s.scheduler.stats['extract'].count >= 1
    finally:
        s.close()
    s2 = Session(str(root), workers=2, reindex=False)
    try:
        # Known straight from the cache: nothing pending, nothing extracted again.
        res = s2.evaluate([rule], [])
        assert res.current.tags['canon'] == {'/home/photo.jpg'} and not res.current.pending
        time.sleep(0.3)
        assert s2.scheduler.stats['extract'].count == 0
    finally:
        s2.close()

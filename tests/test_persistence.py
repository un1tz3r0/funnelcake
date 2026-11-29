# SPDX-License-Identifier: GPL-3.0-or-later
import tomllib

import pytest

from funnelcake.core import fileset, program as P, ruleset as RS


def sample():
    return [
        P.Rule([P.NameMatch('.git')], [P.Action(P.ADD, ('repo',), '..', P.BOTH)], kinds='dir',
               note='Repos'),
        P.Group([
            P.Rule([P.PathMatch('**/.config/**'), P.Tagged(('repo', 'x'), 'all', negate=True)],
                   [P.Action(P.ADD, ('settings',))],
                   [P.Rule([P.NameMatch('Cache')], [P.Action(P.REMOVE, ('settings',), scope=P.CONTENTS)],
                           [P.Rule([], [P.Action(P.STOP)])], kinds='dir')]),
            P.Rule([P.PathMatch(r'/\.cache(/|$)', 'regex', False), P.SizeCompare('<', 1)],
                   [P.Action(P.CLEAR)], match='any', enabled=False),
        ], note='Settings "quoted" \\ note'),
        P.Rule([P.FieldMatch('audio.date', '<', '2005'), P.FieldMatch('image.camera_make', negate=True)],
               [P.Action(P.ADD, ('old-music',))], kinds='file'),
        P.Rule([P.AnyOf((P.MimeMatch('image/*'), P.SizeCompare('>=', 10 << 20)), negate=True)],
               [P.Action(P.ADD, ('small-nonimage',))], kinds='file'),
    ]


def test_ruleset_roundtrip_all_formats(tmp_path):
    rs = RS.Ruleset(sample(), roots=['/mnt/old'], name='t "quoted" \\ name')
    for ext in ('toml', 'json', 'yaml'):
        p = tmp_path / f'r.ruleset.{ext}'
        RS.save(rs, p)
        back = RS.load(p)
        assert RS.to_data(back) == RS.to_data(rs), ext
    data = tomllib.loads((tmp_path / 'r.ruleset.toml').read_text())  # valid TOML
    # Nesting survives as [[rules.children.children]] blocks.
    assert data['rules'][1]['children'][0]['children'][0]['children'][0]['do'] == [{'stop': True}]


def test_v1_rulesets_are_converted():
    v1 = {'format': 'funnelcake-ruleset', 'version': 1, 'rules': [
        {'set': 'docs', 'action': 'add', 'match': {'name': '*.pdf'}},
        {'set': 'docs', 'action': 'remove', 'match': {'under': '/home/a/.cache'}},
        {'set': 'big', 'action': 'add', 'enabled': False,
         'match': {'all': [{'size_at_least': 10}, {'not': {'regex': 'tmp'}}]}},
    ]}
    rs = RS.from_data(v1)
    paths = ['/home/a/x.pdf', '/home/a/.cache/y.pdf', '/home/a/.cache']
    e = P.Evaluator(paths).evaluate(rs.rules)
    assert e.tags['docs'] == {'/home/a/x.pdf'}
    big = rs.rules[2]
    assert not big.enabled and big.match == 'all' and len(big.conditions) == 2
    assert big.conditions[1] == P.PathMatch('tmp', 'regex', False, negate=True)
    assert RS.to_data(RS.from_data(RS.to_data(rs)))['version'] == 2


def test_bad_ruleset_rejected():
    with pytest.raises(ValueError):
        RS.from_data({'format': 'something-else'})


def test_fileset_snapshot_roundtrip(tmp_path):
    from funnelcake.core.store import FactStore
    db = tmp_path / 'a.sqlite'
    s = FactStore(db, '/mnt/old')
    s.submit('/home/a/x.pdf', {'size': 3, 'mtime_ns': 1, 'kind': 'file', 'mime': 'application/pdf',
                               'magic': 'PDF', 'hash': 'blake2b-256:ab'})
    s.submit('/home/a/y.pdf', {'size': 3, 'mtime_ns': 2, 'kind': 'file', 'hash': 'blake2b-256:ab'})
    s.submit('/home/a/z', {'size': 9, 'mtime_ns': 2, 'kind': 'file', 'mime': 'text/plain', 'magic': 'txt'})
    s.drain()
    s.close()
    rs = RS.Ruleset([P.Rule([P.NameMatch('*.pdf')], [P.Action(P.ADD, ('docs',))])], ['/mnt/old'])
    doc = fileset.build(rs, {'/mnt/old': str(db)}, outputs={'docs': {'/mnt/old': ['/home/a/x.pdf']}})
    out = tmp_path / 'snap.fileset.xz.json'
    fileset.save(doc, out)
    back = fileset.load(out)
    assert back['fscache']['by_content']['blake2b-256:ab:3'] == ['/mnt/old/home/a/x.pdf', '/mnt/old/home/a/y.pdf']
    assert back['mdcache']['by_content']['blake2b-256:ab:3']['mime'] == 'application/pdf'
    assert back['mdcache']['by_path']['/mnt/old']['/home/a/z']['mime'] == 'text/plain'
    assert RS.to_data(RS.from_data(back['rules'])) == RS.to_data(rs)

    db2 = tmp_path / 'b.sqlite'
    assert fileset.import_root(back, '/mnt/old', db2) == 3
    s2 = FactStore(db2, '/mnt/old')
    assert s2.get('/home/a/x.pdf', 'mime') == 'application/pdf'
    assert s2.get('/home/a/z', 'mime') == 'text/plain'
    s2.close()

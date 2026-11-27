# SPDX-License-Identifier: GPL-3.0-or-later
import tomllib

import pytest

from funnelcake.core import fileset, ruleset as RS, ruletext
from funnelcake.core import rules as R

TEXT = """\
+junk regex '/(\\.cache|node_modules)(/|$)'
+docs name '*.pdf' & !under /tmp
-docs under "/home/a/with space"
+big size>= 100M
"""


def test_ruleset_roundtrip_all_formats(tmp_path):
    rules, errors = ruletext.parse(TEXT)
    assert not errors
    rs = RS.Ruleset(rules + [R.Rule('x', R.Any((R.Name('a'), R.Mime('image/*'))), enabled=False)],
                    roots=['/mnt/old'], name='t "quoted" \\ name')
    for ext in ('toml', 'json', 'yaml'):
        p = tmp_path / f'r.ruleset.{ext}'
        RS.save(rs, p)
        back = RS.load(p)
        assert RS.to_data(back) == RS.to_data(rs), ext
    tomllib.loads((tmp_path / 'r.ruleset.toml').read_text())  # valid TOML


def test_text_roundtrip():
    rules, _ = ruletext.parse(TEXT)
    again, errors = ruletext.parse(ruletext.format(rules))
    assert not errors
    assert [(r.set_name, r.remove, r.matcher) for r in again] == \
           [(r.set_name, r.remove, r.matcher) for r in rules]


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
    rs = RS.Ruleset([R.Rule('docs', R.Name('*.pdf'))], ['/mnt/old'])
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

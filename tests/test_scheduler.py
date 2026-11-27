# SPDX-License-Identifier: GPL-3.0-or-later
import base64
import shutil
import time

import pytest

from funnelcake.core import detect, ruletext
from funnelcake.core.session import Session

PNG_1PX = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')

pytestmark = pytest.mark.skipif(not shutil.which('updatedb'), reason='plocate not installed')


@pytest.fixture
def tree(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    root = tmp_path / 'root'
    (root / 'home/a/Pictures').mkdir(parents=True)
    (root / 'home/a/notes.txt').write_text('hello\n')
    (root / 'home/a/Pictures/x.png').write_bytes(base64.b64decode(PNG_1PX))
    (root / 'home/a/big.bin').write_bytes(b'\0' * 5000)
    return root


def settle(session, rules, baseline=(), timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        res = session.evaluate(rules, list(baseline))
        if not res.current.pending and session.scheduler.queued == 0 and not session.facts_waiting:
            return res
        assert time.monotonic() < deadline, 'facts never settled'
        time.sleep(0.05)


def test_pending_facts_get_computed(tree):
    s = Session(str(tree), workers=3)
    try:
        rules, _ = ruletext.parse('+media mime image/*\n+big size>= 4K\n')
        first = s.evaluate(rules, [])
        assert first.current.pending  # nothing known yet
        res = settle(s, rules)
        assert res.current.sets['big'] == {'/home/a/big.bin'}
        if detect.available():
            assert res.current.sets['media'] == {'/home/a/Pictures/x.png'}
        assert s.scheduler.stats['stat'].count >= 3
    finally:
        s.close()


def test_baseline_diff_ignores_fact_arrival(tree):
    s = Session(str(tree), workers=2)
    try:
        saved, _ = ruletext.parse('+big size>= 4K\n')
        edited, _ = ruletext.parse('+big size>= 4K\n+big name notes.txt\n')
        res = settle(s, edited, saved)
        added = res.current.sets['big'] - res.baseline.sets['big']
        assert added == {'/home/a/notes.txt'}
    finally:
        s.close()


def test_cache_persists_across_sessions(tree):
    rules, _ = ruletext.parse('+big size>= 4K\n')
    s = Session(str(tree), workers=2)
    settle(s, rules)
    s.close()
    s2 = Session(str(tree), workers=2, reindex=False)
    try:
        # Known immediately from SQLite, before any worker runs.
        assert s2.evaluate(rules, []).current.sets['big'] == {'/home/a/big.bin'}
    finally:
        s2.close()

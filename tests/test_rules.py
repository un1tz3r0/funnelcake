# SPDX-License-Identifier: GPL-3.0-or-later
from funnelcake.core import ruletext
from funnelcake.core import rules as R

PATHS = [
    '/home/a/Documents/cv.pdf',
    '/home/a/Documents/old/tax.pdf',
    '/home/a/.cache/x.pdf',
    '/home/a/Pictures/cat.jpg',
    '/home/a/notes.txt',
]


class DictFacts:
    def __init__(self, d):
        self.d = d

    def get(self, path, fact):
        return self.d.get((path, fact))


def evaluate(text, facts=None):
    rules, errors = ruletext.parse(text)
    assert not errors, errors
    return R.Evaluator(PATHS, facts).evaluate(rules)


def test_add_then_remove_overrides():
    ev = evaluate("+docs name *.pdf\n-docs under /home/a/.cache\n")
    assert ev.sets['docs'] == {'/home/a/Documents/cv.pdf', '/home/a/Documents/old/tax.pdf'}
    add, rm = ev.effects
    assert len(add.added) == 3 and len(rm.removed) == 1


def test_unclassified():
    ev = evaluate("+docs name *.pdf\n")
    assert ev.unclassified == {'/home/a/Pictures/cat.jpg', '/home/a/notes.txt'}


def test_glob_doublestar():
    m = R.Glob('/home/*/Documents/**')
    assert m.match('/home/a/Documents/old/tax.pdf', R.NoFacts())
    assert not m.match('/home/a/Pictures/cat.jpg', R.NoFacts())
    assert R.Glob('**/*.pdf').match('/x/y.pdf', R.NoFacts())


def test_diff_between_edits():
    before = evaluate("+docs name *.pdf\n")
    after = evaluate("+docs name *.pdf\n-docs under /home/a/Documents/old\n+docs name *.txt\n")
    d = R.diff(before, after)
    assert d['docs'].added == {'/home/a/notes.txt'}
    assert d['docs'].removed == {'/home/a/Documents/old/tax.pdf'}


def test_pending_facts_and_conjunction():
    facts = DictFacts({('/home/a/Pictures/cat.jpg', 'mime'): 'image/jpeg'})
    ev = evaluate("+media mime image/* & !under /home/a/.cache\n", facts)
    assert ev.sets['media'] == {'/home/a/Pictures/cat.jpg'}
    # the .cache path is decided by `!under` alone, so only 3 are pending
    assert ev.effects[0].pending == 3


def test_matches_are_memoized():
    e = R.Evaluator(PATHS)
    m = R.Name('*.pdf')
    first = e.matches(m)
    assert e.matches(R.Name('*.pdf')) is first  # equal matcher -> cache hit


def test_parse_errors_do_not_stop_other_lines():
    rules, errors = ruletext.parse("+docs name *.pdf\n+docs bogus x\nnonsense\n+big size>= 1.5M\n")
    assert [e.line for e in errors] == [2, 3]
    assert rules[-1].matcher == R.SizeAtLeast(int(1.5 * 2**20))


def test_incremental_refresh_matches_full_rematch():
    facts = DictFacts({})
    e = R.Evaluator(PATHS, facts)
    m = R.All((R.Mime('image/*'), R.Not(R.Under('/home/a/.cache'))))
    assert e.matches(m) == (frozenset(), frozenset(set(PATHS) - {'/home/a/.cache/x.pdf'}))
    facts.d[('/home/a/Pictures/cat.jpg', 'mime')] = 'image/jpeg'
    facts.d[('/home/a/notes.txt', 'mime')] = 'text/plain'
    e.refresh({'mime'}, ['/home/a/Pictures/cat.jpg', '/home/a/notes.txt'])
    assert e.matches(m) == R.Evaluator(PATHS, facts).matches(m)

# SPDX-License-Identifier: GPL-3.0-or-later
from funnelcake.core import program as P
from funnelcake.core.program import Action, Group, Rule

PATHS = [
    '/home/a/Documents/cv.pdf',
    '/home/a/Documents/old/tax.pdf',
    '/home/a/.cache/x.pdf',
    '/home/a/.cache/CACHEDIR.TAG',
    '/home/a/Pictures/cat.jpg',
    '/home/a/notes.txt',
    '/home/a/src/proj/.git/config',
    '/home/a/src/proj/main.c',
    '/home/a/src/proj/lib/util.c',
    '/home/a/.config/app/settings.ini',
    '/home/a/.config/app/Cache/blob',
]


class DictFacts:
    def __init__(self, d):
        self.d = d

    def get(self, path, fact):
        return self.d.get((path, fact))


def ev(program, facts=None, paths=PATHS):
    return P.Evaluator(paths, facts).evaluate(program)


def add(*tags, target='.', scope=P.SELF):
    return Action(P.ADD, tags, target, scope)


def name(p, **kw):
    return P.NameMatch(p, **kw)


def test_add_then_remove_and_untagged():
    r1 = Rule([name('*.pdf')], [add('docs')])
    r2 = Rule([P.PathMatch('home/a/.cache/**')], [Action(P.REMOVE, ('docs',))])
    e = ev([r1, r2])
    assert e.tags['docs'] == {'/home/a/Documents/cv.pdf', '/home/a/Documents/old/tax.pdf'}
    assert e.effects[r1.uid].n_added == 3 and e.effects[r2.uid].n_removed == 1
    assert '/home/a/notes.txt' in e.untagged and '/home/a/Documents/cv.pdf' not in e.untagged


def test_cachedir_tag_marks_its_folder_contents():
    r = Rule([name('{.CACHETAG,CACHEDIR.TAG}')], [add('cache', target='..', scope=P.BOTH)], kinds='file')
    e = ev([r])
    assert e.tags['cache'] == {'/home/a/.cache', '/home/a/.cache/x.pdf', '/home/a/.cache/CACHEDIR.TAG'}
    assert e.effects[r.uid].matched == {'/home/a/.cache/CACHEDIR.TAG'}


def test_git_folder_tags_repo_contents():
    r = Rule([name('.git')], [add('repo', target='..', scope=P.CONTENTS)], kinds='dir')
    e = ev([r])
    assert e.effects[r.uid].matched == {'/home/a/src/proj/.git'}
    assert '/home/a/src/proj/lib/util.c' in e.tags['repo']
    assert '/home/a/src/proj' not in e.tags['repo']  # contents only


def test_kinds_and_directories_are_known_from_structure():
    files = ev([Rule([name('*')], [add('f')], kinds='file')]).tags['f']
    dirs = ev([Rule([name('*')], [add('d')], kinds='dir')]).tags['d']
    assert '/home/a/Documents' in dirs and '/home/a/Documents' not in files
    assert '/home/a/notes.txt' in files and not (files & dirs)


def test_subrules_are_anchored_at_the_matched_folder():
    sub = Rule([P.PathMatch('app/Cache')], [Action(P.REMOVE, ('settings',), scope=P.BOTH)])
    parent = Rule([name('.config')], [add('settings', scope=P.CONTENTS)], [sub], kinds='dir')
    e = ev([parent])
    assert e.tags['settings'] == {'/home/a/.config/app', '/home/a/.config/app/settings.ini'}
    # Anchored at .config: "Cache" alone isn't directly inside it, so this one doesn't match.
    sub2 = Rule([P.PathMatch('app/Cache')], [add('hit')])
    e = ev([Rule([name('.config')], [], [sub2], kinds='dir')])
    assert e.tags['hit'] == {'/home/a/.config/app/Cache'}
    # Unanchored matches at any depth inside the scope.
    sub3 = Rule([P.PathMatch('Cache', anchored=False)], [add('hit')])
    assert ev([Rule([name('.config')], [], [sub3], kinds='dir')]).tags['hit'] == {'/home/a/.config/app/Cache'}


def test_subrules_only_run_inside_what_the_parent_matched():
    sub = Rule([name('*.pdf')], [add('olddoc')])
    e = ev([Rule([name('old')], [], [sub], kinds='dir')])
    assert e.tags['olddoc'] == {'/home/a/Documents/old/tax.pdf'}


def test_tag_conditions_see_only_earlier_statements():
    repo = Rule([name('.git')], [add('repo', target='..', scope=P.BOTH)], kinds='dir')
    code = Rule([name('*.c'), P.Tagged(('repo',), negate=True)], [add('loose-code')])
    e = ev([repo, code])
    assert 'loose-code' not in e.tags or not e.tags['loose-code']
    e = ev([code, repo])  # order matters: single pass
    assert e.tags['loose-code'] == {'/home/a/src/proj/main.c', '/home/a/src/proj/lib/util.c'}


def test_stop_hides_paths_from_later_statements():
    stop = Rule([name('.cache')], [Action(P.STOP, scope=P.BOTH)], kinds='dir')
    pdfs = Rule([name('*.pdf')], [add('docs')])
    e = ev([stop, pdfs])
    assert '/home/a/.cache/x.pdf' not in e.tags['docs']
    assert e.stopped >= {'/home/a/.cache', '/home/a/.cache/x.pdf'}


def test_groups_and_disabled_statements():
    inner = Rule([name('*.txt')], [add('t')])
    off = Rule([name('*.pdf')], [add('p')], enabled=False)
    e = ev([Group([inner, off])])
    assert e.tags['t'] == {'/home/a/notes.txt'} and 'p' not in e.tags
    assert ev([Group([inner], enabled=False)]).tags == {}


def test_match_any_and_negation():
    r = Rule([name('*.jpg'), name('*.txt')], [add('x')], match='any')
    assert ev([r]).tags['x'] == {'/home/a/Pictures/cat.jpg', '/home/a/notes.txt'}
    r = Rule([name('*.pdf'), P.PathMatch('**/old/**', negate=True)], [add('x')])
    assert ev([r]).tags['x'] == {'/home/a/Documents/cv.pdf', '/home/a/.cache/x.pdf'}


def test_name_anywhere_and_regex():
    assert ev([Rule([name('ach', anchored=False)], [add('x')])]).tags['x'] == {'/home/a/.cache',
                                                                              '/home/a/.config/app/Cache'}
    r = Rule([P.PathMatch(r'/\.cache(/|$)', 'regex', anchored=False)], [add('x')])
    assert len(ev([r]).tags['x']) == 3
    r = Rule([P.PathMatch(r'home/a/[^/]+\.txt$', 'regex')], [add('x')])
    assert ev([r]).tags['x'] == {'/home/a/notes.txt'}


def test_pending_facts():
    facts = DictFacts({('/home/a/Pictures/cat.jpg', 'mime'): 'image/jpeg'})
    r = Rule([P.MimeMatch('image/*'), P.PathMatch('home/a/.cache/**', negate=True)], [add('media')],
             kinds='file')
    e = ev([r], facts)
    assert e.tags['media'] == {'/home/a/Pictures/cat.jpg'}
    # .cache files are decided by the path alone; the other unknown files wait on mime.
    pend = e.effects[r.uid].pending
    assert '/home/a/.cache/x.pdf' not in pend and '/home/a/notes.txt' in pend
    assert e.pending and e.pending[0][0] == {'mime'}


def test_refresh_after_facts_arrive():
    facts = DictFacts({})
    evaluator = P.Evaluator(PATHS, facts)
    r = Rule([P.MimeMatch('text/*')], [add('text')], kinds='file')
    assert not evaluator.evaluate([r]).tags.get('text')
    facts.d[('/home/a/notes.txt', 'mime')] = 'text/plain'
    evaluator.refresh({'mime'}, ['/home/a/notes.txt'])
    assert evaluator.evaluate([r]).tags['text'] == {'/home/a/notes.txt'}


def test_diff_between_edits():
    before = ev([Rule([name('*.pdf')], [add('docs')])])
    after = ev([Rule([name('{*.pdf,*.txt}')], [add('docs')]),
                Rule([name('old')], [Action(P.REMOVE, ('docs',), scope=P.CONTENTS)], kinds='dir')])
    d = P.diff(before, after)
    assert d['docs'].added == {'/home/a/notes.txt'}
    assert d['docs'].removed == {'/home/a/Documents/old/tax.pdf'}


def test_resolve():
    assert P.resolve('/a/b', '..') == '/a'
    assert P.resolve('/a', '..') == ''
    assert P.resolve('/a', '../..') is None
    assert P.resolve('/a/b', '../c/./d') == '/a/c/d'
    assert P.resolve('/a/b', '.') == '/a/b'


def test_glob_translation():
    import re
    rx = re.compile(P.glob_to_regex('**/*.{jpg,png}'))
    assert rx.fullmatch('a/b/c.png') and rx.fullmatch('c.jpg') and not rx.fullmatch('c.gif')
    assert re.fullmatch(P.glob_to_regex('[!a]?'), 'bc') and not re.fullmatch(P.glob_to_regex('[!a]?'), 'ac')
    assert P.check_pattern('regex', '(') and P.check_pattern('glob', '*.c') is None


def test_mentioned_tags():
    prog = [Rule([P.Tagged(('a',))], [add('b')], [Rule([], [Action(P.REMOVE, ('c',))])])]
    assert P.mentioned_tags(prog) == ['a', 'b', 'c']


def test_tree_edits():
    a, b, c = Rule(note='a'), Rule(note='b'), Group(note='c')
    prog = [a, b, c]
    assert P.move(prog, a.uid, c.uid, 'end') and prog == [b, c] and c.children == [a]
    assert not P.move(prog, c.uid, a.uid, 'after')  # not into its own subtree
    assert P.move(prog, a.uid, b.uid, 'before') and prog == [a, b, c] and not c.children
    assert P.parent_of(prog, a.uid) is None
    P.insert(prog, Rule(note='d'), b.uid, 'into')
    assert P.parent_of(prog, b.children[0].uid) is b


def test_descriptions():
    from funnelcake.core import describe as D
    r = Rule([name('.git')], [add('repo', target='..', scope=P.BOTH)], kinds='dir')
    assert D.as_text(D.rule(r)) == 'Folders named ‘.git’ → ＋ #repo to its folder and everything inside'
    r = Rule([P.MimeMatch('image/*'), P.Tagged(('a', 'b'), negate=True)], [add('m'), Action(P.STOP)],
             kinds='file')
    assert D.as_text(D.rule(r)) == 'Files of type ‘image/*’ and not tagged #a or #b → ＋ #m; ■ stop'
    assert D.as_text(D.rule(Rule())) == 'Everything → no action yet'
    r = Rule([P.FieldMatch('audio.date', '<', '2005'), P.FieldMatch('image.taken', negate=True)], [add('x')])
    assert D.as_text(D.rule(r)) == "Anything whose [audio.date] < ‘2005’ and without [image.taken] → ＋ #x"


def test_default_program_runs():
    from funnelcake.core import examples
    e = ev(examples.default_program())
    assert '/home/a/src/proj/main.c' in e.tags['repo']
    assert '/home/a/.cache/x.pdf' in e.tags['cache'] and '/home/a/.cache/x.pdf' not in e.tags['documents']
    assert e.tags['settings'] == {'/home/a/.config/app', '/home/a/.config/app/settings.ini'}

# SPDX-License-Identifier: GPL-3.0-or-later
"""Inheritance of tags and fields, resolved when read."""

from funnelcake.core import expr as E, program as P
from funnelcake.core.program import Action, Inherit, Rule

PATHS = [
    '/m/Artist/Album1/01.flac',
    '/m/Artist/Album1/02.flac',
    '/m/Artist/Album2/01.flac',
    '/m/Artist/Album2/cd2/01.flac',
    '/m/Other/x.flac',
    '/src/proj/.git/config',
    '/src/proj/lib/util.c',
    '/src/proj/vendor/dep/.git/HEAD',
    '/src/proj/vendor/dep/dep.c',
]


def ev(program, paths=PATHS):
    return P.Evaluator(paths).evaluate(program)


def named(p):
    return P.NameMatch(p)


def add(*tags, inherit=None, target='.', scope=P.SELF):
    return Action(P.ADD, tags, target, scope, inherit=inherit)


def setf(key, value, inherit=None):
    return Action(P.SET, (), field=key, value=value, inherit=inherit)


def test_tag_inherited_down_without_limit():
    r = Rule([named('Artist')], [add('music', inherit=Inherit('down'))], kinds='dir')
    e = ev([r])
    assert e.tags['music'] == {'/m/Artist', '/m/Artist/Album1', '/m/Artist/Album1/01.flac',
                               '/m/Artist/Album1/02.flac', '/m/Artist/Album2', '/m/Artist/Album2/01.flac',
                               '/m/Artist/Album2/cd2', '/m/Artist/Album2/cd2/01.flac'}
    eff = e.effects[r.uid]
    assert eff.added == {'music': {'/m/Artist'}}
    assert '/m/Artist/Album2/cd2/01.flac' in eff.inherited['#music']
    assert e.origin('#music', '/m/Artist/Album1/01.flac') == ('/m/Artist', False)
    assert e.origin('#music', '/m/Artist') == ('/m/Artist', True)
    assert e.provenance('#music', '/m/Artist/Album1')[1:] == ('inherited', False, True)


def test_depth_limit():
    r = Rule([named('Artist')], [add('music', inherit=Inherit('down', depth=1))], kinds='dir')
    e = ev([r])
    assert e.tags['music'] == {'/m/Artist', '/m/Artist/Album1', '/m/Artist/Album2'}


def test_condition_blocks_a_subtree():
    # #code passes down from a repo, but not into another repo inside it.
    is_repo = Rule([named('.git')], [add('repo', target='..')], kinds='dir')
    cond = E.Op('not', (E.TagRef('repo'),))
    code = Rule([P.Tagged(('repo',))], [add('code', inherit=Inherit('down', cond=cond))])
    e = ev([is_repo, code])
    assert e.tags['repo'] == {'/src/proj', '/src/proj/vendor/dep'}
    assert '/src/proj/lib/util.c' in e.tags['code'] and '/src/proj/vendor' in e.tags['code']
    # dep is a repo itself: it keeps its own #code, but proj's doesn't pass into it.
    assert e.origin('#code', '/src/proj/vendor/dep/dep.c') == ('/src/proj/vendor/dep', False)


def test_context_values_in_condition():
    # Only pass on to nodes whose immediate parent is the origin, via from[0] == origin.
    cond = E.Op('==', (E.Var('from', 0), E.Var('origin')))
    r = Rule([named('Artist')], [add('near', inherit=Inherit('down', cond=cond))], kinds='dir')
    e = ev([r])
    assert e.tags['near'] == {'/m/Artist', '/m/Artist/Album1', '/m/Artist/Album2'}
    # depth and direction
    cond = E.Op('and', (E.Op('==', (E.Var('direction'), E.Lit('down'))),
                        E.Op('<=', (E.Var('depth'), E.Lit(2)))))
    r = Rule([named('Artist')], [add('two', inherit=Inherit('down', cond=cond))], kinds='dir')
    e = ev([r])
    assert '/m/Artist/Album2/cd2' in e.tags['two'] and '/m/Artist/Album2/cd2/01.flac' not in e.tags['two']


def test_condition_sees_the_chain_for_up():
    # Stop climbing at the folder named m.
    cond = E.Op('!=', (E.Call('basename', (E.Var('this'),)), E.Lit('m')))
    r = Rule([named('01.flac')], [add('has_track', inherit=Inherit('up', cond=cond))])
    e = ev([r])
    assert '/m/Artist/Album2/cd2' in e.tags['has_track'] and '/m/Artist' in e.tags['has_track']
    assert '/m' not in e.tags['has_track']
    assert set(e.origin('#has_track', '/m/Artist')[0]) == {
        '/m/Artist/Album1/01.flac', '/m/Artist/Album2/01.flac', '/m/Artist/Album2/cd2/01.flac'}


def test_removal_masks_inherited_tags_until_a_newer_source():
    r1 = Rule([named('Artist')], [add('music', inherit=Inherit('down'))], kinds='dir')
    r2 = Rule([named('Album2')], [Action(P.REMOVE, ('music',))], kinds='dir')
    e = ev([r1, r2])
    assert '/m/Artist/Album2' not in e.tags['music']
    assert '/m/Artist/Album2/01.flac' in e.tags['music']  # only that folder was masked
    assert e.effects[r2.uid].removed == {'music': {'/m/Artist/Album2'}}
    r3 = Rule([named('m')], [add('music', inherit=Inherit('down'))], kinds='dir')
    e = ev([r1, r2, r3])
    assert '/m/Artist/Album2' in e.tags['music']


def test_later_rules_see_inherited_tags():
    r1 = Rule([named('Artist')], [add('music', inherit=Inherit('down'))], kinds='dir')
    r2 = Rule([P.Tagged(('music',))], [add('seen')], kinds='file')
    e = ev([r1, r2])
    assert len(e.tags['seen']) == 4


def test_field_inherited_down_nearest_wins():
    r1 = Rule([named('Artist')], [setf('var.genre', E.Lit('rock'), Inherit('down'))], kinds='dir')
    r2 = Rule([named('Album2')], [setf('var.genre', E.Lit('jazz'), Inherit('down'))], kinds='dir')
    e = ev([r1, r2])
    assert e.read('var.genre', '/m/Artist/Album1/01.flac') == 'rock'
    assert e.read('var.genre', '/m/Artist/Album2/cd2/01.flac') == 'jazz'
    assert e.read('var.genre', '/m/Other/x.flac') is P.MISSING
    assert e.origin('var.genre', '/m/Artist/Album2/cd2/01.flac') == ('/m/Artist/Album2', False)
    assert e.provenance('var.genre', '/m/Artist/Album1/01.flac')[3] is True


def test_field_inherited_up_collects_distinct_values():
    album = E.Call('basename', (E.Call('parent', (E.Field('file.path'),)),))
    r = Rule([named('*.flac')], [setf('var.album', album, Inherit('up', depth=1))], kinds='file')
    e = ev([r])
    assert e.read('var.album', '/m/Artist/Album1') == 'Album1'          # two files, one value
    assert e.read('var.album', '/m/Artist/Album2/cd2') == 'cd2'
    assert e.read('var.album', '/m/Artist') is P.MISSING                # depth 1 only
    r = Rule([named('*.flac')], [setf('var.album', album, Inherit('up', depth=2))], kinds='file')
    e = ev([r])
    # Album1 and Album2 are at distance 2, cd2 at 3 is beyond the limit.
    assert sorted(e.read('var.album', '/m/Artist')) == ['Album1', 'Album2']


def test_expressions_read_other_nodes():
    r1 = Rule([named('Artist')], [setf('var.who', E.Call('basename', (E.Var('this'),)))], kinds='dir')
    # Each album reads its parent's var.who.
    of_parent = E.At(E.Call('parent', (E.Var('this'),)), E.Field('var.who'))
    r2 = Rule([named('Album*')], [setf('var.by', of_parent)], kinds='dir')
    e = ev([r1, r2])
    assert e.read('var.by', '/m/Artist/Album1') == 'Artist'
    # tagged-of in a condition
    r3 = Rule([named('Album*')], [add('a')], kinds='dir')
    r4 = Rule([P.ExprCondition(E.At(E.Call('parent', (E.Var('this'),)), E.TagRef('a')))], [add('in_album')])
    e = ev([r3, r4])
    assert '/m/Artist/Album2/cd2' in e.tags['in_album'] and '/m/Artist/Album1' not in e.tags['in_album']


def test_inherited_functions():
    r = Rule([named('Artist')], [add('music', inherit=Inherit('down'))], kinds='dir')
    probe = E.Call('inherited', (E.TagRef('music'),))
    r2 = Rule([P.ExprCondition(probe)], [add('via')])
    e = ev([r, r2])
    assert '/m/Artist/Album1' in e.tags['via'] and '/m/Artist' not in e.tags['via']
    r3 = Rule([P.ExprCondition(E.Call('inheritable', (E.TagRef('music'),)))], [add('src')])
    e = ev([r, r3])
    assert e.tags['src'] == {'/m/Artist'}


def test_inherited_values_survive_a_stop_only_for_older_sources():
    r1 = Rule([named('Other')], [Action(P.STOP, (), '.', P.BOTH)], kinds='dir')
    r2 = Rule([named('m')], [add('music', inherit=Inherit('down'))], kinds='dir')
    e = ev([r1, r2])
    assert '/m/Other/x.flac' not in e.tags['music'] and '/m/Artist' in e.tags['music']


def test_round_trip_and_description():
    from funnelcake.core import describe as D, ruleset as RS
    cond = E.Op('and', (E.Op('not', (E.At(E.Var('from', 0), E.TagRef('repo')),)),
                        E.Op('<', (E.Var('depth'), E.Lit(3)))))
    r = Rule([named('Artist')], [add('music', inherit=Inherit('both', 2, cond)),
                                 setf('var.x', E.Var('this'), Inherit('up'))], kinds='dir')
    for kind in ('toml', 'json'):
        back = RS.loads(RS.dumps(RS.Ruleset([r]), kind), kind).rules[0]
        assert back.actions == r.actions
    text = D.as_text(D.rule(r))
    assert '⇅ passed up and down 2 levels while' in text and 'from[0]' in text and 'of' in text


def test_explain_lists_what_each_rule_did():
    from funnelcake.core import describe as D
    r1 = Rule([named('Artist')], [add('music', inherit=Inherit('down'))], kinds='dir', note='artists')
    r2 = Rule([named('01.flac')], [setf('var.n', E.Lit(1)), add('first')], kinds='file')
    r3 = Rule([named('Album2')], [Action(P.REMOVE, ('music',), '.', P.BOTH)], kinds='dir')
    prog = [r1, r2, r3]
    e = ev(prog)
    got = P.explain(prog, e, '/m/Artist/Album2/01.flac')
    text = [(s.uid, [D.as_text(n) for n in notes]) for s, _d, notes in got]
    assert text[0] == (r1.uid, ['⤓ inherits #music from ‘/m/Artist’'])
    assert text[1] == (r2.uid, ['matched', '≔ [var.n] to 1', '＋ #first'])
    assert text[2] == (r3.uid, ['− #music'])
    assert '/m/Artist/Album2/01.flac' not in e.tags['music']
    top = P.explain(prog, e, '/m/Artist')
    assert top[0][2][0][0] == ('word', 'matched')
    assert D.as_text(top[0][2][2]) == '⤓ passes #music on to 3 items'  # Album2's four are masked

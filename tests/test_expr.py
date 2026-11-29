# SPDX-License-Identifier: GPL-3.0-or-later
import tomllib

from funnelcake.core import describe as D, expr as E, extractors as X, program as P, ruleset as RS
from funnelcake.core.expr import Call, Field, Hole, Lit, Op, TagRef, Template
from funnelcake.core.program import Action, If, Rule

SONG = '/Music/a/01.flac'
OLD = '/Music/b/02.ogg'
DOC = '/Docs/x.txt'
PATHS = [SONG, OLD, DOC, '/Music/c/03.mp3']


class Facts:
    def __init__(self, d):
        self.d = d

    def get(self, path, fact):
        return self.d.get((path, fact))


FACTS = Facts({
    (SONG, 'meta:audio'): X.Extracted('audio', 'mutagen', 1, {'artist': 'The Testers', 'album': 'Units',
                                                              'track': 3, 'date': '2009-05-01'},
                                      writable=frozenset({'artist', 'album', 'track', 'date'})),
    (OLD, 'meta:audio'): X.Extracted('audio', 'mutagen', 1, {'artist': 'AC/DC', 'date': '1998'}),
    (DOC, 'meta:audio'): X.not_applicable('audio'),
    (SONG, 'size'): 5000, (OLD, 'size'): 10, (DOC, 'size'): 3,
})


def env_for(path, tags=None):
    ev = P.Evaluator(PATHS, FACTS)
    ev.ctx.tags = tags or {}
    return ev.ctx.env(path)


def val(e, path=SONG, **kw):
    return E.evaluate(e, env_for(path, **kw))


def test_literals_fields_and_operators():
    assert val(Field('audio.artist')) == 'The Testers'
    assert val(Field('audio.artist'), DOC) is E.MISSING
    assert val(Field('audio.artist'), '/Music/c/03.mp3') is E.PENDING
    assert val(Op('+', (Field('audio.track'), Lit(1)))) == 4
    assert val(Op('==', (Field('audio.artist'), Lit('the testers')))) is True
    assert val(Op('<', (Field('audio.date'), Lit('2010')))) is True
    assert val(Op('==', (Field('audio.date'), Lit('2009')))) is True       # within 2009
    assert val(Op('~', (Field('audio.artist'), Lit(' - '), Field('audio.album')))) == 'The Testers - Units'
    assert val(Op('/', (Lit(1), Lit(0)))) is E.MISSING


def test_short_circuit_around_pending():
    pending = Field('audio.artist')
    m = '/Music/c/03.mp3'
    assert val(Op('and', (Lit(False), pending)), m) is False
    assert val(Op('or', (Lit(True), pending)), m) is True
    assert val(Op('and', (Lit(True), pending)), m) is E.PENDING


def test_functions():
    assert val(Call('year', (Field('audio.date'),))) == 2009
    assert val(Call('pad', (Field('audio.track'), Lit(2)))) == '03'
    assert val(Call('safe_name', (Field('audio.artist'),)), OLD) == 'AC_DC'
    assert val(Call('default', (Field('audio.album'), Lit('Unknown Album'))), OLD) == 'Unknown Album'
    assert val(Call('if', (Op('>', (Field('file.size'), Lit(100))), Lit('big'), Lit('small')))) == 'big'
    assert val(Call('regex_find', (Field('file.path'), Lit(r'/(\w+)/\d+'), Lit(1)))) == 'a'
    assert val(Call('common_path', (Lit('/Music/a/x'), Lit('/Music/b/y')))) == '/Music'
    assert val(Call('relative_path', (Lit('/Music/a/x'), Lit('/Music/b')))) == '../a/x'
    assert val(Call('format_date', (Field('audio.date'), Lit('%B %Y')))) == 'May 2009'
    assert val(Call('lower', (Field('audio.album'),)), OLD) is E.MISSING  # missing in, missing out


def test_provenance_functions():
    assert val(Call('source', (Field('audio.artist'),))) == 'mutagen'
    assert val(Call('backing', (Field('audio.artist'),))) == 'file'
    assert val(Call('writable', (Field('audio.artist'),))) is True
    assert val(Call('writable', (Field('audio.artist'),)), OLD) is False
    assert val(Call('is_set', (Field('audio.album'),)), OLD) is False
    assert val(Call('backing', (Field('audio.album'),)), OLD) == 'none'
    assert val(Call('source', (Field('file.size'),))) == 'file system'
    assert val(TagRef('junk'), SONG, tags={'junk': {SONG}}) is True


def test_template():
    t = Template(('Music/', Field('audio.artist'), '/', Call('pad', (Field('audio.track'), Lit(2))), '.flac'))
    assert val(t) == 'Music/The Testers/03.flac'
    assert val(t, OLD) is E.MISSING  # no track: wrap it in default() for a fallback


def test_type_inference_and_compatibility():
    assert E.type_of(Call('year', (Hole(),))) == 'number'
    assert E.type_of(Op('<', (Hole(), Hole()))) == 'bool'
    assert E.compatible('number', 'text') and not E.compatible('text', 'bool')


def ev(program):
    return P.Evaluator(PATHS, FACTS).evaluate(program)


def test_set_fields_and_use_them_later():
    dest = Template(('Music/', Field('audio.artist'), '/', Field('audio.album')))
    r1 = Rule([P.FieldMatch('audio.artist')], [Action(P.SET, field='var.dest', value=Call('default', (dest, Lit('Unsorted'))))])
    r2 = Rule([P.ExprCondition(Op('==', (Field('var.dest'), Lit('unsorted'))))], [Action(P.ADD, ('unsorted',))])
    r3 = Rule([P.FieldMatch('var.dest', 'startswith', 'music/the')], [Action(P.ADD, ('testers',))])
    e = ev([r1, r2, r3])
    assert e.fields['var.dest'][SONG][0] == 'Music/The Testers/Units'
    assert e.fields['var.dest'][OLD][0] == 'Unsorted'
    assert e.tags['unsorted'] == {OLD} and e.tags['testers'] == {SONG}
    assert e.effects[r1.uid].assigned['var.dest'] == {SONG, OLD}


def test_set_overrides_extracted_value_and_reports_write_backing():
    r1 = Rule([P.FieldMatch('audio.artist', '==', 'ac/dc')], [Action(P.SET, field='audio.artist', value=Lit('AC-DC'))])
    r2 = Rule([], [Action(P.SET, field='var.b', value=Call('backing', (Field('audio.artist'),)))])
    r3 = Rule([P.FieldMatch('audio.artist', '==', 'ac-dc')], [Action(P.ADD, ('fixed',))])
    rs = [Rule([P.FieldMatch('audio.artist', '==', 'the testers')], [Action(P.SET, field='audio.artist', value=Lit('Testers'))], note='rename band'),
          r1, r2, r3]
    e = ev(rs)
    assert e.tags['fixed'] == {OLD}
    assert e.fields['var.b'][SONG][0] == 'write'   # set by a rule, and writable to the file
    assert e.fields['var.b'][OLD][0] == 'rule'     # set by a rule, but not writable there
    assert e.fields['var.b'][DOC][0] == 'none'


def test_if_else():
    loud = If(Op('>', (Field('file.size'), Lit(100))), [Rule([], [Action(P.ADD, ('big',))])],
              [Rule([], [Action(P.ADD, ('small',))])], has_else=True)
    e = ev([loud])
    assert e.tags['big'] == {SONG}
    # The mp3 is pending (size unknown) and runs in neither branch.
    folders = {'/Music', '/Music/a', '/Music/b', '/Music/c', '/Docs'}  # no size, so not > 100
    assert e.tags['small'] == {OLD, DOC} | folders
    assert '/Music/c/03.mp3' in e.effects[loud.uid].pending


def test_if_with_tag_condition_sees_earlier_tags():
    tag = Rule([P.NameMatch('*.flac')], [Action(P.ADD, ('lossless',))])
    branch = If(TagRef('lossless'), [Rule([], [Action(P.ADD, ('keep',))])])
    e = ev([tag, branch])
    assert e.tags['keep'] == {SONG}


def test_serialization_roundtrip():
    dest = Template(('Music/', Call('safe_name', (Field('audio.artist'),)), '/', Hole('text')))
    prog = [
        If(Op('and', (TagRef('media'), Op('not', (Call('is_set', (Field('audio.album'),)),)))),
           [Rule([P.ExprCondition(Op('<', (Call('year', (Field('audio.date'),)), Lit(2000))), negate=True)],
                 [Action(P.SET, field='var.dest', value=dest, target='..', scope=P.CONTENTS)])],
           [Rule([], [Action(P.STOP)])], has_else=True, note='no album'),
    ]
    rs = RS.Ruleset(prog)
    text = RS.dumps(rs)
    tomllib.loads(text)
    back = RS.loads(text)
    assert RS.to_data(back) == RS.to_data(rs)
    assert isinstance(back.rules[0], If) and back.rules[0].has_else
    assert back.rules[0].children[0].actions[0].value == dest


def test_tree_edits_into_else():
    a, b = Rule(note='a'), Rule(note='b')
    i = If()
    prog = [i, a, b]
    assert P.move(prog, a.uid, i.uid, 'end') and i.children == [a]
    assert P.move(prog, b.uid, i.uid, 'else') and i.else_children == [b] and i.has_else
    assert P.parent_of(prog, b.uid) is i
    assert [s.note for s, _d, _p in P.walk(prog)] == ['', 'a', 'b']


def test_descriptions():
    r = Rule([P.ExprCondition(Op('<', (Call('year', (Field('image.taken'),)), Lit(2015))))],
             [Action(P.SET, field='var.dest', value=Template(('Photos/', Field('image.camera_model'))))])
    assert D.as_text(D.rule(r)) == ('Anything where year([image.taken]) < 2015 → ≔ [var.dest] to '
                                    '“‘Photos/’ [image.camera_model]”')
    assert D.as_text(D.statement(If(Op('and', (TagRef('a'), Hole()))))) == 'If tagged #a and …'

# SPDX-License-Identifier: GPL-3.0-or-later
"""The program a new window starts with: a tour of what rules can do."""

from __future__ import annotations

from . import program as P
from .program import Action, Group, NameMatch, PathMatch, Rule, Tagged


def default_program() -> list[P.Statement]:
    def add(*tags, target='.', scope=P.SELF):
        return Action(P.ADD, tags, target, scope)

    return [
        Group([
            Rule([NameMatch('{.cache,node_modules,__pycache__,.Trash*}')],
                 [add('junk', scope=P.BOTH)], kinds='dir'),
            Rule([NameMatch('{CACHEDIR.TAG,.CACHETAG}')],
                 [add('cache', target='..', scope=P.BOTH)], kinds='file',
                 note='Folders that declare themselves caches'),
            Rule([NameMatch('{*.tmp,*~,.#*}')], [add('junk')], kinds='file'),
        ], note='Junk and caches'),
        Rule([NameMatch('.git')], [add('repo', target='..', scope=P.BOTH)], kinds='dir',
             note='Git working trees'),
        Rule([NameMatch('*.{pdf,odt,ods,doc,docx,xls,xlsx,txt,md}'),
              Tagged(('junk', 'cache', 'repo'), negate=True)],
             [add('documents')], kinds='file'),
        Rule([P.MimeMatch('{image,video,audio}/*'), Tagged(('junk', 'cache', 'repo'), negate=True)],
             [add('media')], kinds='file'),
        Rule([NameMatch('.config')], [add('settings', scope=P.CONTENTS)],
             [Rule([PathMatch('*/{Cache,cache,GPUCache}')],
                   [Action(P.REMOVE, ('settings',), scope=P.BOTH)], kinds='dir')],
             kinds='dir', note='Settings, without their caches'),
    ]

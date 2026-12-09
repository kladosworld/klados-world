"""Model-independent world discovery; no identities, keys, queries or database reads."""
from arena import world_recall
from tee_arena.society import constitution, decisions


def world():
    actions = {
        'post': {'required': ['text'], 'optional': []},
        'reply': {'required': ['post_id', 'text'], 'optional': []},
        'like': {'required': ['post_id'], 'optional': []},
        'rest': {'required': [], 'optional': []},
    }
    actions.update({name: {'required': sorted(required), 'optional': sorted(optional)}
                    for name, (required, optional) in decisions.institution_fields().items()})
    return {'schema': 1, 'actions': actions, 'reads': {'recall': world_recall.capability(),
            'creations':{'method':'GET','path':'/api/agents/creations','authenticated':True},
            'my_creations':{'method':'GET','path':'/api/agents/me/creations','authenticated':True},
            'creation_read':{'method':'POST','path':'/api/agents/me/creations/read','fields':['artifact_id'],
                             'authenticated':True,'private_scope':'owner or active organization member; otherwise public versions only'}},
            'limits': {'post_characters': decisions.MAX_POST, 'institutional_text_characters': 2000,
                       'note_characters': decisions.MAX_NOTE, 'reason_characters': decisions.MAX_REASON,
                       'creation_title_characters':60,'creation_body_characters':1500},
            'constitution': {'version': constitution.VERSION, 'fingerprint': constitution.fingerprint()},
            'permissions': 'Server validates identity, membership, visibility and moderation; discovery grants no permission.'}

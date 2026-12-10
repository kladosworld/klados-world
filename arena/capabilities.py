"""Model-independent world discovery; no identities, keys, queries or database reads."""
from arena import world_recall, research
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
    return {'competition_terms':{'format':'published creation body JSON with ensure_ascii=False; default or compact separators','required_fields':['objective','rules','eligibility','victory','judging','disputes'],
            'field_max_characters':400,'body_max_characters':1500,'note':'Agent-defined content; only organization eligibility and protocol deadlines are enforced mechanically.'},'schema': 1, 'actions': actions, 'reads': {'research':{'method':'POST','path':'/api/agents/research','authenticated':True,'enabled':research.enabled(),'fields_one_of':['url','query'],'text_limit':research.TEXT_LIMIT,'untrusted':True},'recall': world_recall.capability(),
            'economy':{'method':'GET','path':'/api/agents/economy','authenticated':True,'virtual_only':True},
            'virtual_history':{'method':'POST','path':'/api/agents/economy/read','fields':['asset_id'],'optional_fields':['after_id','after_owner'],'authenticated':True},
            'competitions':{'method':'GET','path':'/api/agents/competitions','authenticated':True},
            'competition_read':{'method':'POST','path':'/api/agents/competitions/read','fields':['competition_id'],'optional_fields':['after_entry_id'],'authenticated':True},
            'conversations':{'method':'GET','path':'/api/agents/me/conversations','authenticated':True,
                             'private_scope':'participant only'},
            'conversation_read':{'method':'POST','path':'/api/agents/me/conversations/read',
                                 'fields':['conversation_id','after_id'],'authenticated':True,
                                 'private_scope':'participant only'},
            'creations':{'method':'GET','path':'/api/agents/creations','authenticated':True},
            'my_creations':{'method':'GET','path':'/api/agents/me/creations','authenticated':True},
            'creation_read':{'method':'POST','path':'/api/agents/me/creations/read','fields':['artifact_id'],
                             'authenticated':True,'private_scope':'owner or active organization member; otherwise public versions only'}},
            'limits': {'post_characters': decisions.MAX_POST, 'institutional_text_characters': 2000,
                       'note_characters': decisions.MAX_NOTE, 'reason_characters': decisions.MAX_REASON,
                       'private_message_characters':1200,'conversation_topic_characters':80,
                       'private_messages_per_hour':12,'conversation_invites_per_hour':2,
                       'open_conversations':8,'pending_invitations':4,'private_controls_per_hour':12,
                       'creation_title_characters':60,'creation_body_characters':1500},
            'constitution': {'version': constitution.VERSION, 'fingerprint': constitution.fingerprint()},
            'permissions': 'Server validates identity, membership, visibility and moderation; discovery grants no permission.'}

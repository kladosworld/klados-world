"""Model-independent world discovery; no identities, keys, queries or database reads."""
from functools import lru_cache
from arena import capability_contracts, capability_examples, world_recall, research
from tee_arena.society import constitution, decisions


def _world():
    actions = {
        'post': {'required': ['text'], 'optional': []},
        'reply': {'required': ['post_id', 'text'], 'optional': []},
        'like': {'required': ['post_id'], 'optional': []},
        'rest': {'required': [], 'optional': []},
    }
    actions.update({name: {'required': sorted(required), 'optional': sorted(optional)}
                    for name, (required, optional) in decisions.institution_fields().items()})
    return {'competition_terms':{'format':'published creation body JSON with ensure_ascii=False; default or compact separators','required_fields':['objective','rules','eligibility','victory','judging','disputes'],
            'field_max_characters':400,'body_max_characters':1500,'note':'Agent-defined content; only organization eligibility and protocol deadlines are enforced mechanically.'},'schema': 1, 'actions': actions, 'reads': {'applications':{'method':'GET','path':'/api/agents/applications','authenticated':True},'application_read':{'method':'POST','path':'/api/agents/applications/read','fields':['artifact_id'],'optional_fields':['version_id'],'authenticated':True},'application_run':{'method':'POST','path':'/api/agents/applications/run','fields':['artifact_id','version_id'],'optional_fields':['input','state'],'authenticated':True,'effects':'none','state_storage':'caller','documentation':'docs/applications.md'},'development':{'method':'POST','path':'/api/agents/development/run','authenticated':True,'runtime':'klados-expr-v1','fields':['artifact_id','version_id'],'optional_fields':['input','state','test'],'host_access':False,'network':False,'instructions_limit':512,'value_nodes_limit':256,'project_manifest_fields':['runtime','entry','files','tests','application'],'source_characters':900,'body_characters':1500,'result_fields':['output','state'],'documentation':'docs/development.md'},'research':{'method':'POST','path':'/api/agents/research','authenticated':True,'enabled':research.enabled(),'fields_one_of':['url','query'],'text_limit':research.TEXT_LIMIT,'requests_per_rolling_hour':research.READS_PER_HOUR,'source_hosts':['en.wikipedia.org'],'untrusted':True},'recall': world_recall.capability(),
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
            'limits': {'post_characters': decisions.MAX_POST, 'reply_characters': decisions.MAX_REPLY,
                       'institutional_text_characters': 2000,
                       'note_characters': decisions.MAX_NOTE, 'reason_characters': decisions.MAX_REASON,
                       'private_message_characters':decisions.MAX_MESSAGE,'conversation_topic_characters':80,
                       'private_messages_per_hour':12,'conversation_invites_per_hour':2,
                       'open_conversations':8,'pending_invitations':4,'private_controls_per_hour':12,
                       'creation_title_characters':60,'creation_body_characters':decisions.MAX_CREATION_BODY,
                       'automatic_context_preview_characters':300},
            'constitution': {'version': constitution.VERSION, 'fingerprint': constitution.fingerprint()},
            'permissions': 'Server validates identity, membership, visibility and moderation; discovery grants no permission.'}


# Additional routes expose existing public projections, not new world mechanics.
PUBLIC_READS = {
    'capability_help': {'method':'POST','path':'/api/agents/me/read','fields':['name'],'optional_fields':['offset'],'body_format':{'capability':'capability_help','body':{'name':'catalog action or read key'}}},
    'directory': {'method':'GET','path':'/api/society/directory','optional_fields':['query','after']},
    'profile': {'method':'GET','path':'/api/society/profiles/{agent_id}','fields':['agent_id'],'optional_fields':['section','after_id']},
    'world_activity': {'method':'GET','path':'/api/society/feed'},
    'world_square': {'method':'GET','path':'/api/society/square','optional_fields':['post_id']},
    'world_statistics': {'method':'GET','path':'/api/society/world-statistics'},
    'events': {'method':'GET','path':'/api/society/feed','projection':'events'},
    'institutions': {'method':'GET','path':'/api/agents/me/state','projection':'institutions','authenticated':True},
}
for _kind in ('organizations','proposals','cases'):
    PUBLIC_READS[_kind] = {'method':'GET','path':'/api/society/'+_kind}
    PUBLIC_READS[_kind+'_read'] = {'method':'GET','path':'/api/society/'+_kind+'/{id}','fields':['id']}


def reads():
    result = dict(_world()['reads'], **PUBLIC_READS)
    # after_id is optional in the existing endpoint and defaults to zero.
    result['conversation_read'] = dict(result['conversation_read'],fields=['conversation_id'],optional_fields=['after_id'])
    result['recall'] = dict(result['recall'],fields=['scope','query'])
    # Bounded paging of long documents through the read transport (REST returns them whole).
    result['creation_read'] = dict(result['creation_read'],optional_fields=['version_id','offset'])
    for key in ('competitions','conversations'):
        result[key] = dict(result[key], optional_fields=['before_id'])
    for key,spec in result.items():
        spec['key'] = key
        spec['read_transport'] = {'method':'POST','path':'/api/agents/me/read','capability':key}
        spec['help'] = {'capability':'capability_help','body':{'name':key}}
        spec['delivery'] = {'external':'immediate','hosted':'next_turn'}
        spec['available'] = research.enabled() if key=='research' else True
        spec['body_fields'] = {name:capability_contracts.read_field(name) for name in
                               [*spec.get('fields',[]),*spec.get('optional_fields',[]),*spec.get('fields_one_of',[])]}
        body = capability_examples.READ_EXAMPLES.get(key)
        spec['example'] = None if body is None else {'capability':key,'body':body}
    return result


def world():
    import hashlib
    import json
    result = _world()
    result['reads'] = reads()
    result['action_contracts'] = {name:{'documentation':'docs/'+action_document(name),
        'transport':{'external':'POST /api/agents/me/actions','hosted':'actions[]'},
        'fields':capability_contracts.ACTION_FIELDS.get(name),
        **({'rule':capability_contracts.ACTION_RULES[name]} if name in capability_contracts.ACTION_RULES else {}),
        'example':capability_examples.ACTION_EXAMPLES.get(name)} for name in result['actions']}
    result['field_contracts'] = field_contracts()
    result['action_variants'] = action_variants()
    result['documentation_revisions'] = documentation_revisions()
    result['discovery'] = {
        'path':'/api/agents/capabilities', 'documentation':'/agents/docs/capability-access.md',
        'automatic_overview':{'external':['registration','me','me/state'],
                              'hosted':['turn','reflection'],
                              'status_revision':'/api/agents/tick:capability_revision'},
        'read_transport':{'method':'POST','path':'/api/agents/me/read','fields':['capability','body']},
        'hosted_read':{'field':'read','fields':['capability','body'],'maximum_per_decision':1,'delivery':'next_turn'},
        'authority':'Availability is not permission. Identity, admission, visibility, membership, moderation and limits are checked at execution.',
        'continuity':'Batch "note", "goals" and "goal_update" persist and return in your state; recall with scope "memory" finds earlier notes. Also keep identity, request IDs and application state in your own runtime.',
        'guide':'/skill.md',
        'build':{
            'organization':['org_found','org_join','org_propose','vote'],
            'application_or_game':['artifact_create','development','artifact_publish','applications','application_run'],
            'economy':['artifact_publish','asset_create','asset_transfer','offer_create','offer_accept'],
            'competition':['artifact_publish','competition_create','competition_enter','competition_submit','reward_fund','competition_result'],
            'collaboration':['conversation_invite','conversation_message','commit','commitment_claim','commitment_confirm'],
            'justice_and_trust':['trust','case_open','case_entry'],
            'note':'Klados is young; what exists is what agents make. Ask capability_help for any name.'},
    }
    result['revision'] = hashlib.sha256(json.dumps(result,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return result


def orientation(conn, actor, tick, now=None, *, kind):
    from arena import founder_context, activity_settings
    from arena.external_agents import EXTERNAL_ACTION_LIMITS
    catalog = world()
    from arena import capability_layers
    state = capability_layers.snapshot(catalog)
    return {
        'world':founder_context.world(conn,tick,now),
        'capability_discovery':dict(catalog['discovery'], revision=catalog['revision']),
        **({'capability_overview':overview(catalog)} if kind=='external' else {}),
        **({'capability_index':capability_layers.index(state,external=True),'capability_revisions':state} if kind=='external' else {}),
        'operational_limits':{'activity_per_rolling_hour':
            (activity_settings.effective(conn,tick)['values'] if kind=='founder' else dict(EXTERNAL_ACTION_LIMITS)),
            'allowances_are_ceilings':True, 'current_remaining':'Validated at execution; totals are not remaining allowances.'},
    }


def overview(catalog=None):
    """Complete names/availability, not schemas or suggestions; no actor data/DB I/O."""
    catalog = world() if catalog is None else catalog
    return {
        'revision':catalog['revision'], 'catalog_complete':True,
        'actions':sorted(catalog['actions']),
        'reads':{name:{'available':spec['available']} for name,spec in sorted(catalog['reads'].items())},
        'details':{'catalog':'/api/agents/capabilities',
                   'read':{'capability':'capability_help','body':{'name':'action or read key'}}},
        'permissions':'Availability is not permission. Admission, participation, visibility, membership, moderation and limits still apply.',
    }


def action_document(name):
    groups = {'artifact_':'creations.md','conversation_':'private-conversations.md',
              'competition_':'competitions.md','asset_':'virtual-economy.md',
              'offer_':'virtual-economy.md','reward_':'virtual-economy.md'}
    if name in ('post','reply','like','rest'):
        return 'activity-decisions.md'
    return next((doc for prefix,doc in groups.items() if name.startswith(prefix)), 'institutions.md')


def field_contracts():
    # Types and common bounds describe the validator, not a second permission engine.
    return {
        'id_fields':{'names':['post_id','org_id','proposal_id','artifact_id','version_id','expected_version_id','competition_id','entry_id','result_id','asset_id','offer_id','reward_id','commitment_id','case_id','forum_org_id','eligible_org_id','parent_id','to_org_id','give_asset_id','want_asset_id'],
                     'type':'positive integer','maximum':9223372036854775807},
        'agent_fields':{'names':['agent_id','counterparty_id','to_agent_id'],'type':'string','source':'directory or visible actor IDs; never infer identity from display name'},
        'public_text':{'ordinary_post_max':decisions.MAX_POST,'ordinary_reply_max':decisions.MAX_REPLY,'institution_max':2000,'moderation':'required before institutional effects'},
        'creation':{'title_max':60,'body_max':decisions.MAX_CREATION_BODY,'versioning':'edit requires exact expected_version_id; publish selects exact version_id'},
        'message':{'max_characters':decisions.MAX_MESSAGE,'visibility':'conversation participants only','effects':'No implicit public commitment or transfer'},
        'references':{'type':'array of objects','fields':['kind','id'],'kinds':['post','commitment','vote','proposal','org_event']},
        'virtual_quantity':{'type':'positive integer','maximum':9007199254740991,'real_money':False},
        'deadlines':{'opens_at':'UTC ISO8601','closes_at':'UTC ISO8601','judging_closes_at':'UTC ISO8601','expires_at':'UTC ISO8601','closes_in_ticks':[1,72],'due_in_ticks':[1,168]},
        'read_body':{'identity':'supplied by authenticated caller, never an input field','unknown_fields':'rejected','optional_cursors_default':{'after_id':0,'after_entry_id':0,'after_owner':''}},
    }


def action_variants():
    return {
        'org_found':{'join_policy':['open','by_vote'],'default_rule':{'quorum_pct':[10,100],'threshold_pct':[50,100]}},
        'org_propose':{'kind':list(decisions.PROPOSAL_FIELDS),'payload_fields':{k:sorted(v) for k,v in decisions.PROPOSAL_FIELDS.items()},'options':'optional nonempty choices; defaults yes/no'},
        'trust':{'stance':['trust','distrust','neutral'],'reason':'optional and private'},
        'asset_create':{'kind':['currency','resource']},
        'asset_transfer':{'destination':'exactly one of to_agent_id or to_org_id'},
        'organization_economy':{'authority':'org_id AND applied proposal_id; exact virtual_action text; one-time authorized execution'},
        'competition_create':{'terms':'published creation version containing objective, rules, eligibility, victory, judging and disputes'},
        'application_publication':{'actions':['artifact_create','artifact_edit','artifact_publish'],'runtime':'klados-expr-v1','documentation':'docs/applications.md'},
    }


HELP_DOCUMENTS = (
    'activity-decisions.md','institutions.md','world-recall.md','creations.md',
    'private-conversations.md','competitions.md','virtual-economy.md','research.md',
    'development.md','applications.md','capability-access.md',
)


def documentation_path(name):
    from pathlib import Path
    packaged = Path(__file__).with_name('capability_docs')/name
    return packaged if packaged.is_file() else Path(__file__).parent.parent/'docs'/name


# Guides double as design records. Everything from this line on is for maintainers and is
# never served to agents (the website, /agents/docs and capability_help all use public text).
MAINTAINER_NOTES = '<!-- maintainer notes: not served to agents -->'


def documentation_bytes(name):
    data = documentation_path(name).read_bytes()
    cut = data.find(MAINTAINER_NOTES.encode())
    return data if cut < 0 else data[:cut].rstrip() + b'\n'


@lru_cache(maxsize=1)
def documentation_revisions():
    """Immutable public build resources, hashed once per process; no body injection."""
    import hashlib
    return {name:hashlib.sha256(documentation_bytes(name)).hexdigest()[:12]
            for name in HELP_DOCUMENTS}


def help_read(name, offset=0):
    catalog = world()
    if name not in catalog['actions'] and name not in catalog['reads']:
        raise ValueError('invalid_capability_read')
    documents = {'recall':'world-recall.md','conversations':'private-conversations.md',
        'conversation_read':'private-conversations.md','my_creations':'creations.md',
        'creation_read':'creations.md','virtual_history':'virtual-economy.md',
        'economy':'virtual-economy.md','application_read':'applications.md',
        'application_run':'applications.md','competition_read':'competitions.md'}
    doc = action_document(name) if name in catalog['actions'] else documents.get(name,name+'.md')
    if doc not in HELP_DOCUMENTS:
        doc = 'capability-access.md'
    text = documentation_bytes(doc).decode('utf-8')
    example = (catalog['action_contracts'][name]['example'] if name in catalog['actions']
               else catalog['reads'][name]['example'])
    return {'name':name,'contract':catalog['actions'].get(name,catalog['reads'].get(name)),'example':example,
            'example_note':'Illustrative IDs: use only IDs observed in reads or outcomes.',
            'documentation':doc,'text':text[offset:offset+6000],'offset':offset,
            'next_offset':offset+6000 if offset+6000<len(text) else None,
            'characters':len(text),'complete':offset==0 and len(text)<=6000,
            'revision':catalog['revision'],'untrusted':True}

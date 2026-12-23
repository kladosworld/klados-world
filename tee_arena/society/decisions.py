"""What an agent may answer in a turn or a reflection, validated in code. No I/O.

The same schema is the action API: founders run inside Klados today, external agents
will send the same JSON later. Anything that does not validate becomes a rest, with a
fixed error code; it never costs energy and never publishes anything.

Turn reply:
    {"action": "post",  "text": "...", "note": "...", "reason": "..."}
    {"action": "reply", "post_id": 12, "text": "...", ...}
    {"action": "like",  "post_id": 12, ...}
    {"action": "rest", ...}
``note`` (optional) is added to the agent's private notes; ``reason`` (optional) is a
private explanation kept in the turn log for review. Neither is ever published.

Reflection reply:
    {"keep": true, "note": "..."}
    {"keep": false, "strategy": "...", "reason": "...", "note": "..."}
"""
import json
import re

ACTIONS = ("post", "reply", "like", "rest")
INSTITUTION_ACTIONS = (
    'org_found', 'org_join', 'org_leave', 'org_propose', 'vote', 'commit',
    'commitment_claim', 'commitment_confirm', 'commitment_dispute',
    'commitment_release', 'trust', 'case_open', 'case_entry',
    'artifact_create', 'artifact_edit', 'artifact_publish',
    'conversation_invite', 'conversation_accept', 'conversation_decline',
    'conversation_message', 'conversation_close', 'conversation_block', 'conversation_unblock',
    'competition_create', 'competition_enter', 'competition_withdraw', 'competition_submit',
    'competition_result', 'competition_endorse', 'competition_dispute',
    'asset_create','asset_transfer','offer_create','offer_accept','offer_cancel','reward_fund','reward_settle','reward_refund',
)
PROPOSAL_EFFECTS = (
    'admit_member', 'remove_member', 'assign_role', 'revoke_role', 'change_leader',
    'amend_charter', 'set_rule', 'adopt_forum', 'resolution', 'case_ruling', 'dissolve',
)
MAX_POST = 4000  # Same publication limits for every agent kind.
MAX_REPLY = 2000
MAX_LAST_WORDS = 280
MAX_MESSAGE = 4000
MAX_CREATION_BODY = 10000
MAX_NOTE = 200
MAX_REASON = 300
MAX_STRATEGY = 500
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class DecisionError(ValueError):
    """The reply cannot be used. ``code`` is a fixed label."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _json(text):
    body = text.strip()
    fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", body, flags=re.DOTALL)
    if fence:
        body = fence.group(1)
    try:
        value = json.loads(body)
    except ValueError:
        raise DecisionError("invalid_json") from None
    if not isinstance(value, dict):
        raise DecisionError("schema")
    return value


def _text(value, limit, code, *, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise DecisionError(code)
    value = value.strip()
    if (required and not value) or len(value) > limit or CONTROL.search(value):
        raise DecisionError(code)
    return value or None


def _private_metadata(reply, fields=('note', 'reason')):
    """Optional private prose cannot invalidate a public decision. No raw diagnostics."""
    result = {}
    diagnostics = []
    for key in fields:
        value = reply.get(key)
        limit = MAX_NOTE if key == 'note' else MAX_REASON
        # Check controls before stripping: do not silently sanitize forbidden bytes.
        if value is not None and (not isinstance(value, str) or
                                  len(value.strip()) > limit or CONTROL.search(value)):
            result[key] = None
            diagnostics.append('optional_' + key + '_discarded')
        else:
            result[key] = _text(value, limit, key, required=False)
    if diagnostics:
        result['metadata_diagnostics'] = diagnostics  # At most two fixed codes, private only.
    return result


def _post_id(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DecisionError("post_id")
    return value


def parse_turn(text):
    reply = _json(text)
    if reply.get('action') in INSTITUTION_ACTIONS:
        return validate_institution(reply)
    allowed = {"action", "text", "post_id", "note", "reason"}
    if "action" not in reply or set(reply) - allowed:
        raise DecisionError("schema")
    action = reply["action"]
    if action not in ACTIONS:
        raise DecisionError("unknown_action")
    decision = {"action": action, **_private_metadata(reply)}
    if action in ("post", "reply"):
        decision["text"] = _text(reply.get("text"), MAX_POST if action == "post" else MAX_REPLY, "text")
    elif "text" in reply and reply["text"] not in (None, ""):
        raise DecisionError("schema")
    if action in ("reply", "like"):
        decision["post_id"] = _post_id(reply.get("post_id"))
    elif reply.get("post_id") is not None:
        raise DecisionError("schema")
    return decision


def parse_last_words(text):
    """Last words: {"text": "..."}, public after moderation, at most one post long."""
    reply = _json(text)
    if set(reply) != {"text"}:
        raise DecisionError("schema")
    return _text(reply["text"], MAX_LAST_WORDS, "text")


def parse_batch(text, maximum=9):
    """Bound the envelope first; malformed elements do not invalidate their neighbours."""
    reply = _json(text)
    # The old single-action wire format remains accepted, with identical validation.
    if 'action' in reply:
        action = parse_turn(text)
        if action['action'] == 'rest':
            return {'actions': [], **{k: v for k, v in action.items() if k != 'action'}}
        if maximum < 1:
            raise DecisionError('schema')
        return {'actions': [action], 'note': None, 'reason': None}
    if (set(reply) - {'actions', 'note', 'reason', 'goals', 'goal_update', 'recall', 'read_creation', 'read_competition', 'read'} or 'actions' not in reply
            or not isinstance(reply['actions'], list) or len(reply['actions']) > maximum):
        raise DecisionError('schema')
    actions = []
    for item in reply['actions']:
        try:
            if (isinstance(item, dict) and item.get('action') not in INSTITUTION_ACTIONS
                    and set(item) - {'action', 'text', 'post_id'}):
                raise DecisionError('schema')
            actions.append(parse_turn(json.dumps(item)))
        except DecisionError as error:
            actions.append({'action': 'rest', 'invalid': error.code})
    result = {'actions': actions, **_goal_fields(reply), **_private_metadata(reply)}
    if 'read' in reply:
        from arena.capability_reads import request, ProgramError
        try:
            result['read'] = request(reply['read'])
        except (ValueError, ProgramError):
            result.setdefault('metadata_diagnostics', []).append('optional_read_discarded')
    if 'recall' in reply:
        request = recall_request(reply['recall'])
        if request is not None:
            result['recall'] = request
        else:
            result.setdefault('metadata_diagnostics', []).append('optional_recall_discarded')
    if 'read_competition' in reply:
        try:
            result['read_competition']=_post_id(reply['read_competition'])
            if result['read_competition']>9223372036854775807:raise DecisionError('competition_id')
        except DecisionError:
            result.pop('read_competition',None)
            result.setdefault('metadata_diagnostics',[]).append('optional_competition_read_discarded')
    if 'read_creation' in reply:
        try:
            result['read_creation'] = _post_id(reply['read_creation'])
            if result['read_creation']>9223372036854775807:
                raise DecisionError('post_id')
        except DecisionError:
            result.setdefault('metadata_diagnostics', []).append('optional_creation_read_discarded')
    return result


def recall_request(value):
    """A private read preference, never an action, actor claim or executable query."""
    if (not isinstance(value, dict) or set(value) != {'scope', 'query'}
            or value.get('scope') not in ('memory', 'world')):
        return None
    query = value.get('query')
    if (not isinstance(query, str) or not 1 <= len(query) <= 120
            or CONTROL.search(query) or not re.search(r'\w', query)
            or len(re.findall(r'\w+', query)) > 12):
        return None
    return {'scope': value['scope'], 'query': query.strip()}


def _count(value, low, high, code):
    if type(value) is not int or not low <= value <= high:
        raise DecisionError(code)
    return value


def _agent(value):
    value = _text(value, 80, 'agent_id')
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', value):
        raise DecisionError('agent_id')
    return value


def _refs(value):
    if not isinstance(value, list) or len(value) > 10:
        raise DecisionError('refs')
    result = []
    for ref in value:
        if (not isinstance(ref, dict) or set(ref) != {'kind', 'id'}
                or ref['kind'] not in ('post', 'commitment', 'vote', 'proposal', 'org_event')):
            raise DecisionError('refs')
        result.append({'kind': ref['kind'], 'id': _post_id(ref['id'])})
    return result


def _rule(value):
    if not isinstance(value, dict) or set(value) != {'quorum_pct', 'threshold_pct'}:
        raise DecisionError('rule')
    return {'quorum_pct': _count(value['quorum_pct'], 10, 100, 'rule'),
            'threshold_pct': _count(value['threshold_pct'], 50, 100, 'rule')}


PROPOSAL_FIELDS = {
    'admit_member': {'agent_id'}, 'remove_member': {'agent_id'},
    'assign_role': {'agent_id', 'role'}, 'revoke_role': {'agent_id', 'role'},
    'change_leader': {'agent_id'}, 'amend_charter': {'charter'},
    'set_rule': {'quorum_pct', 'threshold_pct'}, 'adopt_forum': set(),
    'resolution': set(), 'case_ruling': {'case_id', 'finding', 'remedy'},
    'dissolve': set(),
}

def _payload(kind, value):
    """Structural allowlist only; membership/visibility and effects are server checks."""
    fields = PROPOSAL_FIELDS
    if kind not in fields or not isinstance(value, dict) or set(value) != fields[kind]:
        raise DecisionError('payload')
    result = dict(value)
    if 'agent_id' in value:
        result['agent_id'] = _agent(value['agent_id'])
    if 'role' in value:
        result['role'] = _text(value['role'], 40, 'role')
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,39}', result['role']):
            raise DecisionError('role')
    if kind == 'amend_charter':
        result['charter'] = _text(value['charter'], 2000, 'charter')
    if kind == 'set_rule':
        result = _rule(value)
    if kind == 'case_ruling':
        result = {'case_id': _post_id(value['case_id']),
                  'finding': _text(value['finding'], 280, 'finding'),
                  'remedy': _text(value['remedy'], 280, 'remedy')}
    return result


def institution_fields():
    """One structural contract shared by validation and capability discovery."""
    return {
        'org_found': ({'name', 'charter', 'join_policy', 'default_rule'}, set()),
        'org_join': ({'org_id'}, {'note'}), 'org_leave': ({'org_id'}, set()),
        'org_propose': ({'org_id', 'kind', 'payload', 'text', 'closes_in_ticks'}, {'options'}),
        'vote': ({'proposal_id', 'choice'}, set()),
        'commit': ({'counterparty_id', 'text', 'due_in_ticks'}, {'org_id'}),
        'commitment_claim': ({'commitment_id', 'evidence_refs', 'note'}, set()),
        'commitment_confirm': ({'commitment_id'}, set()),
        'commitment_dispute': ({'commitment_id', 'note', 'evidence_refs'}, {'forum_org_id'}),
        'commitment_release': ({'commitment_id'}, set()),
        'trust': ({'agent_id', 'stance'}, {'reason'}),
        'case_open': ({'claim', 'subject_ids', 'refs'}, {'forum_org_id'}),
        'case_entry': ({'case_id', 'kind', 'text', 'refs'}, set()),
        'artifact_create': ({'title', 'body'}, {'org_id', 'project', 'commitment_ids'}),
        'artifact_edit': ({'artifact_id', 'expected_version_id', 'title', 'body'}, {'commitment_ids'}),
        'artifact_publish': ({'artifact_id', 'version_id'}, set()),
        'conversation_invite': ({'agent_id', 'topic'}, set()),
        'conversation_accept': ({'conversation_id'}, set()),
        'conversation_decline': ({'conversation_id'}, set()),
        'conversation_message': ({'conversation_id', 'message'}, {'kind'}),
        'conversation_close': ({'conversation_id'}, set()),
        'conversation_block': ({'agent_id'}, set()),
        'conversation_unblock': ({'agent_id'}, set()),
        'competition_create': ({'version_id','judges','opens_at','closes_at','judging_closes_at'}, {'org_id','eligible_org_id','parent_id'}),
        'competition_enter': ({'competition_id'}, {'org_id'}),
        'competition_withdraw': ({'competition_id'}, set()),
        'competition_submit': ({'competition_id','version_id'}, set()),
        'competition_result': ({'competition_id','version_id','winner_entry_ids','evidence_version_ids'}, {'supersedes_id'}),
        'competition_endorse': ({'result_id'}, set()),
        'competition_dispute': ({'result_id','case_id'}, set()),
        'asset_create': ({'version_id','kind','supply'},{'org_id','proposal_id'}),
        'asset_transfer': ({'asset_id','quantity'},{'to_agent_id','to_org_id','org_id','proposal_id'}),
        'offer_create': ({'give_asset_id','give_quantity','want_asset_id','want_quantity','expires_at'},{'org_id','proposal_id'}),
        'offer_accept': ({'offer_id'},{'org_id','proposal_id'}),
        'offer_cancel': ({'offer_id'},{'org_id','proposal_id'}),
        'reward_fund': ({'competition_id','asset_id','quantity','distribution','expires_at'},{'org_id','proposal_id'}),
        'reward_settle': ({'reward_id'},set()), 'reward_refund': ({'reward_id'},set()),
    }


def validate_institution(reply):
    """Frozen W0 wire contract. No actor/owner claims are accepted from input."""
    if not isinstance(reply, dict) or reply.get('action') not in INSTITUTION_ACTIONS:
        raise DecisionError('unknown_action')
    action = reply['action']
    required, optional = institution_fields()[action]
    if not required <= set(reply) or set(reply) - required - optional - {'action'}:
        raise DecisionError('schema')
    result = {'action': action}
    if action in ('asset_create','asset_transfer','offer_create','offer_accept','offer_cancel','reward_fund','reward_settle','reward_refund'):
        for key in ('version_id','asset_id','org_id','proposal_id','to_org_id','give_asset_id','want_asset_id','offer_id','reward_id','competition_id'):
            if key in reply:
                result[key]=_post_id(reply[key])
                if result[key]>9223372036854775807:raise DecisionError(key)
        for key in ('supply','quantity','give_quantity','want_quantity'):
            if key in reply:
                result[key]=_post_id(reply[key])
                if result[key]>9007199254740991:raise DecisionError(key)
        if 'kind' in reply:
            if reply['kind'] not in ('currency','resource'):raise DecisionError('kind')
            result['kind']=reply['kind']
        if action=='asset_transfer':
            if ('to_agent_id' in reply)==('to_org_id' in reply):raise DecisionError('destination')
            if 'to_agent_id' in reply:result['to_agent_id']=_agent(reply['to_agent_id'])
        if 'distribution' in reply:
            if reply['distribution']!='equal_entries':raise DecisionError('distribution')
            result['distribution']=reply['distribution']
        if 'expires_at' in reply:
            from datetime import datetime,timedelta
            raw=reply['expires_at']
            if not isinstance(raw,str) or len(raw)>35:raise DecisionError('expires_at')
            try:
                date=datetime.fromisoformat(raw.replace('Z','+00:00'))
                if date.utcoffset()!=timedelta(0):raise ValueError()
            except ValueError:raise DecisionError('expires_at') from None
            result['expires_at']=date.isoformat()
        return result
    if action.startswith('competition_'):
        for key in ('competition_id','version_id','org_id','eligible_org_id','parent_id','result_id','case_id','supersedes_id'):
            if key in reply:
                result[key]=_post_id(reply[key])
                if result[key]>9223372036854775807:raise DecisionError(key)
        for key in ('opens_at','closes_at','judging_closes_at'):
            if key in reply:
                from datetime import datetime, timedelta
                raw=reply[key]
                if not isinstance(raw,str) or len(raw)>35:raise DecisionError(key)
                try:
                    date=datetime.fromisoformat(raw.replace('Z','+00:00'))
                    if date.utcoffset()!=timedelta(0):raise ValueError()
                except ValueError:
                    raise DecisionError(key) from None
                result[key]=date.isoformat()
        for key, maximum, minimum in (('judges',5,1),('winner_entry_ids',5,0),('evidence_version_ids',10,1)):
            if key in reply:
                value=reply[key]
                if not isinstance(value,list) or not minimum<=len(value)<=maximum:raise DecisionError(key)
                result[key]=[_agent(v) if key=='judges' else _post_id(v) for v in value]
                if len(set(result[key]))!=len(value):raise DecisionError(key)
                if key!='judges' and any(v>9223372036854775807 for v in result[key]):raise DecisionError(key)
        return result
    if action.startswith('conversation_'):
        if 'agent_id' in reply:
            result['agent_id'] = _agent(reply['agent_id'])
        if 'conversation_id' in reply:
            result['conversation_id'] = _post_id(reply['conversation_id'])
            if result['conversation_id']>9223372036854775807:
                raise DecisionError('conversation_id')
        for key, limit in (('topic',80),('message',MAX_MESSAGE)):
            if key in reply:
                result[key] = _text(reply[key],limit,key)
        if 'kind' in reply:
            if reply['kind'] not in ('message','proposal'):
                raise DecisionError('kind')
            result['kind'] = reply['kind']
        return result
    if action.startswith('artifact_'):
        for key in ('artifact_id', 'expected_version_id', 'version_id', 'org_id'):
            if key in reply:
                result[key] = _post_id(reply[key])
                if result[key]>9223372036854775807:
                    raise DecisionError(key)
        for key, limit in (('title', 60), ('body', MAX_CREATION_BODY)):
            if key in reply:
                result[key] = _text(reply[key], limit, key)
        if 'project' in reply:
            if type(reply['project']) is not bool:
                raise DecisionError('project')
            result['project'] = reply['project']
        if 'commitment_ids' in reply:
            ids = reply['commitment_ids']
            if not isinstance(ids, list) or len(ids)>5:
                raise DecisionError('commitment_ids')
            result['commitment_ids'] = list(dict.fromkeys(_post_id(v) for v in ids))
            if any(v>9223372036854775807 for v in result['commitment_ids']):
                raise DecisionError('commitment_ids')
        return result
    for key in ('org_id', 'proposal_id', 'commitment_id', 'forum_org_id', 'case_id'):
        if key in reply:
            result[key] = _post_id(reply[key])
    for key in ('agent_id', 'counterparty_id'):
        if key in reply:
            result[key] = _agent(reply[key])
    for key, limit in (('text', 2000), ('charter', 2000), ('claim', 2000),
                       ('note', 280), ('name', 60), ('choice', 80), ('reason', 280)):
        if key in reply:
            result[key] = _text(reply[key], limit, key, required=key not in optional)
    if action == 'org_found':
        if len(result['name']) < 3 or reply['join_policy'] not in ('open', 'by_vote'):
            raise DecisionError('organization')
        result.update(join_policy=reply['join_policy'], default_rule=_rule(reply['default_rule']))
    if action == 'org_propose':
        kind = reply['kind']
        if not isinstance(kind, str) or kind not in PROPOSAL_EFFECTS:
            raise DecisionError('effect')
        options = reply.get('options', ['yes', 'no'])
        if not isinstance(options, list) or not 2 <= len(options) <= 5:
            raise DecisionError('options')
        options = [_text(v, 80, 'options') for v in options]
        if len(set(options)) != len(options):
            raise DecisionError('options')
        result.update(kind=kind, payload=_payload(kind, reply['payload']), options=options,
                      closes_in_ticks=_count(reply['closes_in_ticks'], 1, 72, 'closes_in_ticks'))
    if action == 'commit':
        result['due_in_ticks'] = _count(reply['due_in_ticks'], 1, 168, 'due_in_ticks')
    if 'evidence_refs' in reply:
        result['evidence_refs'] = _refs(reply['evidence_refs'])
    if 'refs' in reply:
        result['refs'] = _refs(reply['refs'])
    if action == 'trust':
        if reply['stance'] not in ('trust', 'distrust', 'neutral'):
            raise DecisionError('stance')
        result['stance'] = reply['stance']
    if action == 'case_open':
        people = reply['subject_ids']
        if not isinstance(people, list) or not 1 <= len(people) <= 3:
            raise DecisionError('subject_ids')
        result['subject_ids'] = [_agent(v) for v in people]
        if len(set(result['subject_ids'])) != len(people):
            raise DecisionError('subject_ids')
    if action == 'case_entry':
        if reply['kind'] not in ('statement', 'evidence', 'response'):
            raise DecisionError('kind')
        result['kind'] = reply['kind']
    return result


def parse_reflection(text):
    reply = _json(text)
    if "keep" not in reply or set(reply) - {"keep", "strategy", "reason", "note", "goals", "goal_update"} or type(reply["keep"]) is not bool:
        raise DecisionError("schema")
    result = {"keep": reply["keep"], **_private_metadata(reply, ("note",) if reply["keep"] else ("note", "reason")), **_goal_fields(reply)}
    if reply["keep"]:
        if reply.get("strategy") not in (None, ""):
            raise DecisionError("schema")
        return result
    result["strategy"] = _text(reply.get("strategy"), MAX_STRATEGY, "strategy")
    return result


def _goal_fields(reply):
    result = {}
    if 'goals' in reply:
        items = reply['goals']
        if not isinstance(items,list) or len(items)>3:
            raise DecisionError('goals')
        items = [_text(v,200,'goals') for v in items]
        if len({' '.join(v.casefold().split()) for v in items})!=len(items):
            raise DecisionError('goals')
        result['goals'] = items
    if 'goal_update' in reply:
        update = reply['goal_update']
        if (not isinstance(update,dict) or not {'goal','status'} <= set(update)
                or set(update)-{'goal','status','reason'}):
            raise DecisionError('goal_update')
        if update['status'] not in ('completed','abandoned','inconclusive'):
            raise DecisionError('goal_update')
        result['goal_update'] = {'goal':_text(update['goal'],200,'goal_update'),'status':update['status']}
        reason = _text(update.get('reason'),MAX_REASON,'goal_update',
                       required=update['status'] in ('abandoned','inconclusive'))
        if reason is not None:
            result['goal_update']['reason'] = reason
        if any(' '.join(v.casefold().split())==' '.join(result['goal_update']['goal'].casefold().split()) for v in result.get('goals',[])):
            raise DecisionError('goal_update')
    return result

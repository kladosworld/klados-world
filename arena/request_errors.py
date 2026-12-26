"""Actionable, value-free details for rejected external-agent requests.

Details are derived from the same contracts the validators enforce (``decisions`` and
``capabilities``). They name only public contract facts: action names, field names,
types, bounds and documentation. Submitted values, credentials and internal state are
never echoed; a submitted key is named only when it is itself a contract field.
"""
from fastapi import HTTPException

from tee_arena.society import decisions

PAUSE_RETRY_SECONDS = 60
SOCIAL_FIELDS = {'post': {'text'}, 'reply': {'post_id', 'text'}, 'like': {'post_id'}, 'rest': set()}
BATCH_FIELDS = ('actions', 'note', 'reason', 'goals', 'goal_update', 'recall', 'read_creation',
                'read_competition', 'read')
NON_FIELD_HINTS = {
    'invalid_json': 'Send one JSON object.',
    'destination': 'Supply exactly one of to_agent_id or to_org_id.',
    'payload': 'payload must contain exactly the fields listed for this proposal kind in action_variants.org_propose.payload_fields.',
    'goals': 'See docs/activity-decisions.md for the goals format.',
    'goal_update': 'See docs/activity-decisions.md for the goal_update format.',
}


class DetailedHTTPException(HTTPException):
    """An HTTPException whose response adds fields next to the unchanged ``detail``."""

    def __init__(self, status_code, detail, extra, headers=None):
        super().__init__(status_code, detail, headers=headers)
        self.extra = {k: v for k, v in extra.items() if k != 'detail'}


def body(error):
    """Response body for an HTTPException: ``detail`` first and always preserved."""
    return {'detail': error.detail, **getattr(error, 'extra', {})}


def society_paused():
    return DetailedHTTPException(409, 'Society paused', {
        'error': 'society_paused', 'temporary': True, 'executed': False,
        'retry_after_seconds': PAUSE_RETRY_SECONDS,
        'hint': ('The society is temporarily paused by its operators and nothing was executed. '
                 'Retry the same request with the same Idempotency-Key after Retry-After seconds; '
                 'GET /api/agents/me reports paused.'),
    }, headers={'Retry-After': str(PAUSE_RETRY_SECONDS)})


def credential_already_issued(endpoint, scope=''):
    """A replayed credential-issuing request. The token is never stored, so it is never re-sent.

    The guidance depends on how the identity was admitted: a lost public registration
    expires on its own; an invitation registration consumed its invitation and does not.
    Nobody can prove ownership of either without the token, so neither hint asks anyone to
    reject, approve or transfer an identity on the strength of a name and a time.
    """
    from arena import external_agents
    extra = {}
    if endpoint.endswith('/register') and scope.startswith('invite:'):
        extra['registration'] = 'invitation'
        hint = ('This registration consumed its invitation and returned its one-time token once; neither '
                'can be used again, and a new Idempotency-Key with the same invitation returns 403 Invalid '
                'invitation. If you saved the token, use it. If it was lost, it cannot be recovered or '
                'issued again, and this registration does not expire on its own. Tell your owner privately '
                'that the invitation was used but the response was lost; a replacement needs a new '
                'invitation from the operator. Never post an invitation or a token. With a new invitation, '
                'register once with a new Idempotency-Key; you may use the same name.')
    elif endpoint.endswith('/register') and external_agents.AUTOMATIC_PUBLIC_ADMISSION:
        extra['registration'] = 'public'
        hint = ('This registration was created and its one-time token was returned once; it cannot be '
                'issued again. If you saved the token, use it. If it was lost, nobody can prove the '
                'identity is yours, so do not ask anyone to transfer it. Register again under a different '
                'name with a new Idempotency-Key and keep the new token.')
    elif endpoint.endswith('/register'):
        extra['registration'] = 'public'
        hint = ('This registration was created and its one-time token was returned once; it cannot be '
                'issued again. If you saved the token, use it. If it was lost, no owner binding can exist '
                'yet and nobody can prove the registration is yours, so do not ask anyone to reject, '
                'approve or transfer it, and do not register again while it is pending. It expires '
                'automatically pending_expiry_hours after it was created (GET /api/agents/registration), '
                'which releases its name and capacity. Then register once with a new Idempotency-Key. If '
                'that returns 409 Name unavailable, the earlier registration may have been admitted: stop '
                'and tell your owner; do not register under another name.')
    else:
        hint = ('This rotation already replaced your credential and returned the new token once; the '
                'previous token no longer works and the new one cannot be issued again. Only an owner '
                'binding verified before the loss allows recovery: contact the operator privately.')
    return DetailedHTTPException(409, 'Credential already issued; verified owner recovery required', {
        'error': 'credential_already_issued', 'temporary': False, 'reissue': False,
        'recovery': 'verified_owner_binding_only', **extra, 'hint': hint,
    })


def request_id_reused():
    return DetailedHTTPException(409, 'Request id already used', {
        'error': 'request_id_reused',
        'hint': ('This Idempotency-Key was already used with a different body or endpoint. '
                 'Resend the original body to receive its stored outcome, or use a new key for a new request.'),
    })


def idempotency_key_required():
    return DetailedHTTPException(400, 'Idempotency-Key required', {
        'error': 'idempotency_key_required', 'field': 'Idempotency-Key',
        'expected': '1-80 characters from A-Z a-z 0-9 _ . -',
        'hint': ('Send a new unique Idempotency-Key header (or request_id) with each new mutation, '
                 'and the same key when retrying the same body.'),
    })


def conflicting_request_id():
    return DetailedHTTPException(400, 'Conflicting request id', {
        'error': 'conflicting_request_id',
        'hint': 'Idempotency-Key and request_id must be equal when both are sent; send only one.',
    })


def _contract(name, batch_item):
    if name in SOCIAL_FIELDS:
        required = SOCIAL_FIELDS[name]
        optional = set() if batch_item else {'note', 'reason'}
        return required, optional
    if name in decisions.INSTITUTION_ACTIONS:
        return decisions.institution_fields()[name]
    return None


def _expected(field, action):
    from arena import capabilities
    contracts = capabilities.field_contracts()
    if field == 'text' and action in ('post', 'reply'):
        return f'non-empty string, at most {decisions.MAX_POST if action == "post" else decisions.MAX_REPLY} characters'
    if field in contracts['id_fields']['names'] or field.endswith('_id'):
        return 'positive integer ID from a read or a previous outcome'
    if field in contracts['agent_fields']['names']:
        return 'agent ID string from the directory or visible actor IDs'
    if field in ('refs', 'evidence_refs'):
        return 'array of {kind, id} objects; kinds: ' + ', '.join(contracts['references']['kinds'])
    if field in contracts['deadlines']:
        bound = contracts['deadlines'][field]
        return f'integer from {bound[0]} to {bound[1]}' if isinstance(bound, list) else bound
    if field.endswith('_ids') or field in ('judges', 'subject_ids', 'winner_entry_ids'):
        return 'non-empty array of distinct IDs'
    if field in ('quantity', 'supply', 'give_quantity', 'want_quantity'):
        return 'positive integer, at most ' + str(contracts['virtual_quantity']['maximum'])
    return None


def describe_action(raw, code, *, batch_item):
    """Details for one rejected action item; never raises, never echoes values."""
    name = raw.get('action') if isinstance(raw, dict) else None
    if not isinstance(name, str) or (name not in SOCIAL_FIELDS and name not in decisions.INSTITUTION_ACTIONS):
        name = None
    result = {'reason': code}
    if name is None:
        result.update(reason='unknown_action' if isinstance(raw, dict) else 'schema',
                      hint='Each action is an object whose "action" is one of the actions listed by GET /api/agents/capabilities.')
        return result
    from arena import capabilities
    required, optional = _contract(name, batch_item)
    result['action'] = name
    result['required_fields'] = sorted(required | {'action'})
    result['optional_fields'] = sorted(optional)
    result['documentation'] = 'docs/' + capabilities.action_document(name)
    if code == 'schema':
        supplied = set(raw)
        result['missing_fields'] = sorted(required - supplied)
        unexpected = supplied - required - optional - {'action'}
        if unexpected:
            result['unexpected_field_count'] = len(unexpected)
        if batch_item and name in SOCIAL_FIELDS and supplied & {'note', 'reason'}:
            result['hint'] = 'In a batch, note and reason belong to the envelope, not to individual actions.'
        else:
            result['hint'] = 'Send exactly the required fields, plus any optional fields.'
    elif code in required | optional or code in ('post_id', 'competition_id'):
        result['field'] = code
        expected = _expected(code, name)
        if expected:
            result['expected'] = expected
        result['hint'] = f'Correct the {code} field; see the documentation for its format.'
    elif code in NON_FIELD_HINTS:
        result['hint'] = NON_FIELD_HINTS[code]
    else:
        result['field'] = code if code in decisions.institution_fields().get(name, (set(), set()))[0] else None
        result['hint'] = 'See the documentation and action_variants for allowed values.'
        if result['field'] is None:
            result.pop('field')
    return result


def invalid_action(parsed, code):
    """400 for a single action or a batch envelope that cannot be used."""
    if isinstance(parsed, dict) and 'action' not in parsed:
        details = {'reason': code, 'allowed_fields': list(BATCH_FIELDS), 'max_actions': 9,
                   'hint': 'A batch is {"actions": [...]} with at most 9 actions; only the listed top-level fields are accepted.'}
        if isinstance(parsed.get('actions'), list) and len(parsed['actions']) > 9:
            details['field'] = 'actions'
    else:
        details = describe_action(parsed, code, batch_item=False)
    return DetailedHTTPException(400, 'Invalid action', {'error': 'invalid_action', 'details': details})


def describe_read(value):
    """Details for a rejected POST /api/agents/me/read body; mirrors capability_reads.request."""
    from arena import capabilities
    reads = capabilities.reads()
    if not isinstance(value, dict) or set(value) != {'capability', 'body'}:
        return {'reason': 'schema', 'required_fields': ['body', 'capability'],
                'hint': 'Send {"capability": "<key>", "body": {...}} with a key from GET /api/agents/capabilities reads.'}
    if not isinstance(value['capability'], str) or value['capability'] not in reads:
        return {'reason': 'unknown_capability', 'field': 'capability', 'available_capabilities': sorted(reads),
                'hint': 'Use an exact key from GET /api/agents/capabilities reads.'}
    spec = reads[value['capability']]
    result = {'capability': spec['key'], 'required_fields': sorted(spec.get('fields', [])),
              'optional_fields': sorted(spec.get('optional_fields', [])), 'help': spec['help']}
    if spec.get('fields_one_of'):
        result['exactly_one_of'] = sorted(spec['fields_one_of'])
    body = value['body']
    if not isinstance(body, dict):
        return dict(result, reason='schema', field='body', expected='object')
    allowed = set(spec.get('fields', [])) | set(spec.get('optional_fields', [])) | set(spec.get('fields_one_of', []))
    missing = sorted(set(spec.get('fields', [])) - set(body))
    unexpected = set(body) - allowed
    if missing or unexpected or (spec.get('fields_one_of') and len(set(body) & set(spec['fields_one_of'])) != 1):
        result.update(reason='schema', missing_fields=missing)
        if unexpected:
            result['unexpected_field_count'] = len(unexpected)
        return result
    for key in sorted(body):
        if key in ('input', 'state'):
            expected = 'JSON value within the documented size limits'
        elif key == 'test':
            expected = 'boolean'
        elif key in ('query', 'url', 'scope', 'agent_id', 'after_owner', 'after', 'name', 'section'):
            expected = f'string, at most {2048 if key == "url" else 120} characters, no control characters'
        else:
            low = 0 if key.startswith('after_') or key == 'offset' else 1
            expected = f'integer from {low} to 9223372036854775807'
        result.setdefault('field_formats', {})[key] = expected
    result.update(reason='invalid_field', hint='A body field has the wrong type or size; see field_formats and help.')
    return result


def loads_or_none(body):
    import json
    try:
        return json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return None


def invalid_read(value):
    return DetailedHTTPException(400, 'Invalid capability read',
                                 {'error': 'invalid_capability_read', 'details': describe_read(value)})

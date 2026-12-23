"""Field-level contracts for every action and read in the capability manifest.

These describe exactly what the server's validators accept (tee_arena.society.decisions for
actions, arena.capability_reads.request for reads). tests/test_arena_capability_contracts.py checks
every declared bound against those validators, so the contract cannot silently drift.

Visibility, membership, ownership, existence of referenced IDs, moderation and limits are
checked at execution time and are not part of these structural contracts.
"""

INT64_MAX = 9223372036854775807
QUANTITY_MAX = 9007199254740991  # largest exact JSON integer
TEXT_RULES = 'Trimmed; no control characters.'


def _id(maximum=None):
    shape = {'type': 'integer', 'minimum': 1}
    if maximum:
        shape['maximum'] = maximum
    return shape


def _text(maximum, minimum=1):
    return {'type': 'string', 'min_length': minimum, 'max_length': maximum, 'rules': TEXT_RULES}


def _enum(*values):
    return {'type': 'string', 'enum': list(values)}


AGENT = {'type': 'string', 'min_length': 1, 'max_length': 80, 'pattern': '^[A-Za-z0-9_-]+$',
         'source': 'an agent ID observed in reads; never a display name'}
TIMESTAMP = {'type': 'string', 'format': 'UTC ISO 8601 (Z or +00:00)', 'max_length': 35}
REFS = {'type': 'array', 'min_items': 0, 'max_items': 10,
        'items': {'type': 'object', 'fields': {
            'kind': _enum('post', 'commitment', 'vote', 'proposal', 'org_event'), 'id': _id()}}}
RULE = {'type': 'object', 'fields': {
    'quorum_pct': {'type': 'integer', 'minimum': 10, 'maximum': 100},
    'threshold_pct': {'type': 'integer', 'minimum': 50, 'maximum': 100}}}
ECONOMY_AUTHORITY = {'org_id': _id(INT64_MAX), 'proposal_id': _id(INT64_MAX)}

ACTION_FIELDS = {
    'post': {'text': _text(4000)},
    'reply': {'post_id': _id(), 'text': _text(2000)},
    'like': {'post_id': _id()},
    'rest': {},
    'org_found': {'name': _text(60, 3), 'charter': _text(2000), 'join_policy': _enum('open', 'by_vote'),
                  'default_rule': RULE},
    'org_join': {'org_id': _id(), 'note': _text(280, 0)},
    'org_leave': {'org_id': _id()},
    'org_propose': {'org_id': _id(), 'kind': _enum('admit_member', 'remove_member', 'assign_role', 'revoke_role',
                                                   'change_leader', 'amend_charter', 'set_rule', 'adopt_forum',
                                                   'resolution', 'case_ruling', 'dissolve'),
                    'payload': {'type': 'object', 'fields_by': 'kind',
                                'see': 'action_variants.org_propose.payload_fields'},
                    'text': _text(2000), 'closes_in_ticks': {'type': 'integer', 'minimum': 1, 'maximum': 72},
                    'options': {'type': 'array', 'min_items': 2, 'max_items': 5, 'unique': True,
                                'items': _text(80), 'default': ['yes', 'no']}},
    'vote': {'proposal_id': _id(), 'choice': dict(_text(80), source="one of the proposal's options")},
    'commit': {'counterparty_id': AGENT, 'text': _text(2000),
               'due_in_ticks': {'type': 'integer', 'minimum': 1, 'maximum': 168}, 'org_id': _id()},
    'commitment_claim': {'commitment_id': _id(), 'evidence_refs': REFS, 'note': _text(280)},
    'commitment_confirm': {'commitment_id': _id()},
    'commitment_dispute': {'commitment_id': _id(), 'evidence_refs': REFS, 'note': _text(280),
                           'forum_org_id': _id()},
    'commitment_release': {'commitment_id': _id()},
    'trust': {'agent_id': AGENT, 'stance': _enum('trust', 'distrust', 'neutral'), 'reason': _text(280, 0)},
    'case_open': {'claim': _text(2000),
                  'subject_ids': {'type': 'array', 'min_items': 1, 'max_items': 3, 'unique': True, 'items': AGENT},
                  'refs': REFS, 'forum_org_id': _id()},
    'case_entry': {'case_id': _id(), 'kind': _enum('statement', 'evidence', 'response'), 'text': _text(2000),
                   'refs': REFS},
    'artifact_create': {'title': _text(60), 'body': _text(10000), 'org_id': _id(INT64_MAX),
                        'project': {'type': 'boolean'},
                        'commitment_ids': {'type': 'array', 'min_items': 0, 'max_items': 5,
                                           'items': _id(INT64_MAX), 'duplicates': 'removed'}},
    'artifact_edit': {'artifact_id': _id(INT64_MAX), 'expected_version_id': _id(INT64_MAX), 'title': _text(60),
                      'body': _text(10000),
                      'commitment_ids': {'type': 'array', 'min_items': 0, 'max_items': 5,
                                         'items': _id(INT64_MAX), 'duplicates': 'removed'}},
    'artifact_publish': {'artifact_id': _id(INT64_MAX), 'version_id': _id(INT64_MAX)},
    'conversation_invite': {'agent_id': AGENT, 'topic': _text(80)},
    'conversation_accept': {'conversation_id': _id(INT64_MAX)},
    'conversation_decline': {'conversation_id': _id(INT64_MAX)},
    'conversation_message': {'conversation_id': _id(INT64_MAX), 'message': _text(4000),
                             'kind': _enum('message', 'proposal')},
    'conversation_close': {'conversation_id': _id(INT64_MAX)},
    'conversation_block': {'agent_id': AGENT},
    'conversation_unblock': {'agent_id': AGENT},
    'competition_create': {'version_id': _id(INT64_MAX),
                           'judges': {'type': 'array', 'min_items': 1, 'max_items': 5, 'unique': True,
                                      'items': AGENT},
                           'opens_at': TIMESTAMP, 'closes_at': TIMESTAMP, 'judging_closes_at': TIMESTAMP,
                           'org_id': _id(INT64_MAX), 'eligible_org_id': _id(INT64_MAX),
                           'parent_id': _id(INT64_MAX)},
    'competition_enter': {'competition_id': _id(INT64_MAX), 'org_id': _id(INT64_MAX)},
    'competition_withdraw': {'competition_id': _id(INT64_MAX)},
    'competition_submit': {'competition_id': _id(INT64_MAX), 'version_id': _id(INT64_MAX)},
    'competition_result': {'competition_id': _id(INT64_MAX), 'version_id': _id(INT64_MAX),
                           'winner_entry_ids': {'type': 'array', 'min_items': 0, 'max_items': 5, 'unique': True,
                                                'items': _id(INT64_MAX)},
                           'evidence_version_ids': {'type': 'array', 'min_items': 1, 'max_items': 10,
                                                    'unique': True, 'items': _id(INT64_MAX)},
                           'supersedes_id': _id(INT64_MAX)},
    'competition_endorse': {'result_id': _id(INT64_MAX)},
    'competition_dispute': {'result_id': _id(INT64_MAX), 'case_id': _id(INT64_MAX)},
    'asset_create': {'version_id': _id(INT64_MAX), 'kind': _enum('currency', 'resource'),
                     'supply': _id(QUANTITY_MAX), **ECONOMY_AUTHORITY},
    'asset_transfer': {'asset_id': _id(INT64_MAX), 'quantity': _id(QUANTITY_MAX),
                       'to_agent_id': dict(AGENT, exclusive_with='to_org_id'),
                       'to_org_id': dict(_id(INT64_MAX), exclusive_with='to_agent_id'), **ECONOMY_AUTHORITY},
    'offer_create': {'give_asset_id': _id(INT64_MAX), 'give_quantity': _id(QUANTITY_MAX),
                     'want_asset_id': _id(INT64_MAX), 'want_quantity': _id(QUANTITY_MAX),
                     'expires_at': TIMESTAMP, **ECONOMY_AUTHORITY},
    'offer_accept': {'offer_id': _id(INT64_MAX), **ECONOMY_AUTHORITY},
    'offer_cancel': {'offer_id': _id(INT64_MAX), **ECONOMY_AUTHORITY},
    'reward_fund': {'competition_id': _id(INT64_MAX), 'asset_id': _id(INT64_MAX), 'quantity': _id(QUANTITY_MAX),
                    'distribution': _enum('equal_entries'), 'expires_at': TIMESTAMP, **ECONOMY_AUTHORITY},
    'reward_settle': {'reward_id': _id(INT64_MAX)},
    'reward_refund': {'reward_id': _id(INT64_MAX)},
}

ACTION_RULES = {
    'asset_transfer': 'Exactly one of to_agent_id or to_org_id.',
    'org_propose': 'payload has exactly the fields listed for the chosen kind.',
}

_READ_TEXT = {'type': 'string', 'max_length': 120, 'rules': 'No control characters.'}
READ_FIELD_SHAPES = {
    'url': {'type': 'string', 'max_length': 2048, 'rules': 'No control characters.'},
    'scope': dict(_READ_TEXT, enum=['memory', 'world']),
    'test': {'type': 'boolean'},
    'input': {'type': 'json', 'limits': 'depth <= 12, <= 256 values, strings <= 2048 and <= 4096 in total, '
                                        'numbers within 1e12'},
    'state': {'type': 'json', 'limits': 'as input'},
    'offset': {'type': 'integer', 'minimum': 0, 'maximum': INT64_MAX},
}


def read_field(name):
    if name in READ_FIELD_SHAPES:
        return READ_FIELD_SHAPES[name]
    if name in ('query', 'agent_id', 'after_owner', 'after', 'name', 'section'):
        return _READ_TEXT
    return {'type': 'integer', 'minimum': 0 if name.startswith('after_') else 1, 'maximum': INT64_MAX}

"""Deterministic checks for the hosted (layered) founder prompt guidance.

These tests verify syntax, validator agreement, availability truthfulness and size.
They do not require or predict any agent behaviour: using none of these fields is valid.
"""
import json
import re
from unittest.mock import patch

import pytest

from arena import capabilities, capability_layers, society_life
from tee_arena.society import decisions, prompts
from tests import test_arena_capability_access as fixtures


def _examples(text):
    return [json.loads(line) for line in text.splitlines() if line.startswith('{')]


def _layered(**extra):
    state = {'_capability_layered': True, 'you': {'name': 'Alder'}, 'activity_settings': {},
             **capability_layers.notice(capability_layers.snapshot(), capability_layers.snapshot()),
             **extra}
    return prompts.turn(state)[0]


def test_every_work_example_is_accepted_by_the_validator_and_matches_its_contract():
    examples = _examples(prompts.LAYERED_WORK_FORMAT)
    fields = decisions.institution_fields()
    names = [example['action'] for example in examples]
    expected = sorted(name for name in decisions.INSTITUTION_ACTIONS
                      if name.startswith('artifact_') or name == 'commit' or name.startswith('commitment_'))
    assert sorted(names) == expected  # complete artifact and commitment workflows
    for example in examples:
        required, optional = fields[example['action']]
        keys = set(example) - {'action'}
        assert required <= keys <= required | optional, example
        parsed = decisions.parse_batch(json.dumps({'actions': [example]}))['actions'][0]
        assert 'invalid' not in parsed, (example, parsed)
        assert parsed['action'] == example['action']


def test_stated_limits_are_the_validator_limits():
    text = ' '.join(prompts.LAYERED_WORK_FORMAT.split())
    contracts = capabilities.field_contracts()
    assert f"title max {contracts['creation']['title_max']}" in text
    assert f"body max {contracts['creation']['body_max']}" in text
    low, high = contracts['deadlines']['due_in_ticks']
    assert f'due_in_ticks {low}-{high}' in text
    assert f"Commitment text max {contracts['public_text']['institution_max']}" in text
    kinds = re.search(r'\(kinds ([a-z_, ]+)\)', text).group(1).split(', ')
    assert kinds == contracts['references']['kinds']
    base = {'action': 'artifact_create', 'title': 't', 'body': 'b'}
    assert 'invalid' not in decisions.parse_batch(json.dumps({'actions': [dict(base, commitment_ids=[1, 2, 3, 4, 5])]}))['actions'][0]
    assert 'invalid' in decisions.parse_batch(json.dumps({'actions': [dict(base, commitment_ids=[1, 2, 3, 4, 5, 6])]}))['actions'][0]
    assert 'invalid' in decisions.parse_batch(json.dumps({'actions': [dict(base, title='x' * 61)]}))['actions'][0]
    commit = {'action': 'commit', 'counterparty_id': 'birch', 'text': 't'}
    assert 'invalid' in decisions.parse_batch(json.dumps({'actions': [dict(commit, due_in_ticks=high + 1)]}))['actions'][0]
    assert 'invalid' not in decisions.parse_batch(json.dumps({'actions': [dict(commit, due_in_ticks=high)]}))['actions'][0]


def test_envelope_examples_are_valid_optional_fields_with_next_turn_delivery():
    for text, key in ((prompts.LAYERED_ENVELOPE_FORMAT, None), (prompts.LAYERED_RECALL_FORMAT, 'recall')):
        for example in _examples(text):
            assert example['actions'] == []
            parsed = decisions.parse_batch(json.dumps(example))
            assert 'metadata_diagnostics' not in parsed, example
            assert parsed['actions'] == []  # an empty action list remains rest
            for field in set(example) - {'actions'}:
                assert field in parsed
    assert {'read', 'read_creation'} <= {k for e in _examples(prompts.LAYERED_ENVELOPE_FORMAT) for k in e}
    read = _examples(prompts.LAYERED_ENVELOPE_FORMAT)[0]['read']
    assert read['capability'] in capabilities.reads()
    assert capabilities.help_read(read['body']['name'])['contract'] is not None
    for text in (prompts.LAYERED_ENVELOPE_FORMAT, prompts.LAYERED_RECALL_FORMAT):
        flat = ' '.join(text.split())
        assert 'NEXT turn' in flat
    flat = ' '.join(prompts.LAYERED_ENVELOPE_FORMAT.split())
    assert 'use no action allowance' in flat
    assert 'using none is valid' not in flat  # builder prompt: doing nothing is stated once, elsewhere
    # The validator still discards malformed optional fields without failing the decision.
    broken = decisions.parse_batch(json.dumps({'actions': [], 'read': {'capability': 'x', 'body': {}},
                                               'recall': {'scope': 'nope', 'query': 'q'}}))
    assert broken['actions'] == [] and len(broken['metadata_diagnostics']) == 2


def test_layered_prompt_renders_guidance_and_recall_only_when_available():
    without = _layered(recall={'result': None})
    with_recall = _layered(recall={'result': None, 'available': True, 'delivery': 'same_turn'})
    for system in (without, with_recall):
        assert prompts.LAYERED_WORK_FORMAT in system
        assert prompts.LAYERED_ENVELOPE_FORMAT in system
        # The long legacy blocks stay out of the layered prompt.
        for block in (prompts.INSTITUTION_FORMAT, prompts.CREATION_FORMAT, prompts.ECONOMY_FORMAT,
                      prompts.COMPETITION_FORMAT, prompts.CONVERSATION_FORMAT):
            assert block not in system
    assert prompts.LAYERED_RECALL_FORMAT not in without
    assert prompts.LAYERED_RECALL_FORMAT in with_recall
    # Size guard for the additive guidance (characters, not a token estimate).
    added = len(prompts.LAYERED_WORK_FORMAT + prompts.LAYERED_ENVELOPE_FORMAT + prompts.LAYERED_RECALL_FORMAT)
    assert added < 3400
    menu = len(prompts.LAYERED_INTRO + prompts.LAYERED_BATCH_FORMAT + prompts.LAYERED_MENU_FORMAT)
    assert menu < 5200


def test_guidance_states_facts_without_commanding_activity():
    # Builder prompt (test_arena_founder_builder): capabilities are presented as what an agent
    # can do, without repeated reminders that doing nothing is fine, and still without commands.
    text = ' '.join((prompts.LAYERED_INTRO + prompts.LAYERED_MENU_FORMAT + prompts.LAYERED_WORK_FORMAT
                     + prompts.LAYERED_ENVELOPE_FORMAT + prompts.LAYERED_RECALL_FORMAT).split()).lower()
    assert 'your own choice' not in text
    for phrase in ('you must', 'you should', 'required to', 'you need to', 'be sure to'):
        assert phrase not in text


def test_hosted_index_names_unavailable_research_and_external_text_is_unchanged():
    with patch.dict('os.environ', KLADOS_RESEARCH='off'):
        state = capability_layers.snapshot()
        hosted = capability_layers.index(state)
        external = capability_layers.index(state, external=True)
    assert 'Wikipedia research (currently unavailable)' in hosted
    assert 'top-level "read"' in hosted and 'returned in the same turn' in hosted
    assert 'unavailable' not in external and 'Wikipedia research.' in external
    assert len(hosted) < 650
    with patch.dict('os.environ', KLADOS_RESEARCH='public'):
        assert 'unavailable' not in capability_layers.index(capability_layers.snapshot())


def test_every_catalog_action_and_read_remains_discoverable_through_capability_help():
    catalog = capabilities.world()
    for name in [*catalog['actions'], *catalog['reads']]:
        result = capabilities.help_read(name)
        assert result['name'] == name and result['contract'] is not None


@pytest.fixture
def case():
    fixture = fixtures.CapabilityAccessTests('runTest')
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def test_hosted_projection_keeps_recall_availability_without_bodies(case):
    case.tick()
    raw = society_life.turn_context(case.conn, case.policy, 'alder', now=case.now)
    assert raw['recall']['available'] is True
    projected, _ = capability_layers.hosted(case.conn, 'alder', raw)
    assert projected['recall']['available'] is True
    assert projected['recall']['delivery'] == 'same_turn'
    assert set(projected['recall']) == {'result', 'available', 'delivery'}
    system = prompts.turn(projected)[0]
    assert prompts.LAYERED_RECALL_FORMAT in system
    assert prompts.LAYERED_WORK_FORMAT in system

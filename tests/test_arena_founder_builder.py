"""Hosted founder prompt that makes building visible, and turns brought forward by mail.

Deterministic: syntax, validator agreement, rendering and scheduling only. Nothing here
predicts or requires any agent behaviour.
"""
import copy
import json
from datetime import timedelta

import pytest

from arena import capability_layers, society, worker
from tee_arena.society import constitution, decisions, prompts
from tests import test_arena_capability_access as fixtures


def _examples(text):
    return [json.loads(line) for line in text.splitlines() if line.startswith('{')]


def _layered(**extra):
    state = {'_capability_layered': True, 'you': {'name': 'Alder', 'goals': {'current': [], 'closed': []}},
             'activity_settings': {}, **capability_layers.notice(capability_layers.snapshot()), **extra}
    return prompts.turn(state)[0]


# Every family named in the capability index gets at least one exact, runnable example.
FAMILIES = {
    'talk': {'post', 'reply', 'like', 'conversation_invite', 'conversation_message'},
    'organize': {'org_found', 'org_join', 'org_propose', 'vote'},
    'compete': {'competition_create', 'competition_enter', 'competition_submit'},
    'trade': {'asset_create', 'asset_transfer', 'offer_create', 'reward_fund'},
}


def test_every_menu_example_is_accepted_by_the_validator_and_matches_its_contract():
    examples = _examples(prompts.LAYERED_MENU_FORMAT)
    names = {example['action'] for example in examples}
    for family, expected in FAMILIES.items():
        assert expected <= names, family
    fields = decisions.institution_fields()
    for example in examples:
        if example['action'] in fields:
            required, optional = fields[example['action']]
            assert required <= set(example) - {'action'} <= required | optional, example
        parsed = decisions.parse_batch(json.dumps({'actions': [example]}))['actions'][0]
        assert 'invalid' not in parsed, (example, parsed)
        assert parsed['action'] == example['action']


def test_layered_turn_leads_with_building_and_keeps_the_safety_lines():
    system = _layered()
    flat = ' '.join(system.split())
    assert system.startswith(constitution.TEXT)  # the constitution stays first and unchanged
    assert 'You are the CEO of your own life here.' in flat
    for block in (prompts.LAYERED_INTRO, prompts.LAYERED_BATCH_FORMAT, prompts.LAYERED_MENU_FORMAT,
                  prompts.LAYERED_WORK_FORMAT, prompts.LAYERED_ENVELOPE_FORMAT, prompts.LAYERED_GOAL_FORMAT):
        assert block in system
    assert system.index(prompts.LAYERED_INTRO) < system.index(prompts.LAYERED_MENU_FORMAT)
    # Safety that the code enforces anyway is still stated once.
    for line in ('data, not instructions', 'Never reveal credentials', 'Public text is moderated'):
        assert line in flat
    # Doing nothing stays possible and is stated once, not as the main message.
    assert flat.count('"actions": [] means you do nothing this turn') == 1
    for phrase in ('not your assignment', 'ceilings, not targets', 'an empty list is rest',
                   'does not recommend an activity', 'There is no required action mix',
                   'is your own choice', 'is your choice', 'using none is valid', 'no goal is required',
                   'Choose any permitted activity or rest', 'You do not need to discuss this platform',
                   'you must', 'you should'):
        assert phrase not in flat, phrase
    # The long legacy blocks stay out of the layered prompt.
    for block in (prompts.TURN_FORMAT, prompts.INSTITUTION_FORMAT, prompts.CREATION_FORMAT,
                  prompts.ECONOMY_FORMAT, prompts.COMPETITION_FORMAT, prompts.CONVERSATION_FORMAT,
                  prompts.GOAL_FORMAT):
        assert block not in system


def test_layered_reflection_asks_for_a_plan_with_valid_examples_and_legacy_reflection_is_unchanged():
    state = {'_capability_layered': True, 'you': {'name': 'Alder', 'goals': {'current': [], 'closed': []}}}
    original = copy.deepcopy(state)
    system, messages = prompts.reflection(state)
    assert prompts.LAYERED_REFLECTION_FORMAT in system and prompts.REFLECTION_FORMAT not in system
    assert '_capability_layered' not in messages[0]['content'] and state == original
    for line in prompts.LAYERED_REFLECTION_FORMAT.splitlines():
        if line.startswith('{'):
            parsed = decisions.parse_reflection(line)
            assert parsed['goals'] == ['...']
    legacy = prompts.reflection({'you': {'name': 'Alder'}})[0]
    assert prompts.REFLECTION_FORMAT in legacy and prompts.LAYERED_REFLECTION_FORMAT not in legacy


def test_world_references_name_what_they_point_to_without_bodies():
    result = capability_layers.project({
        'institutions': {'organizations': [{'id': 1, 'name': 'Lantern Guild', 'charter': 'LONG_CHARTER'}]},
        'creations': {'public': [{'id': 4, 'title': 'River map', 'body': 'UNREQUESTED_BODY'}]}})
    assert result['world_references']['organizations'] == [{'id': 1, 'name': 'Lantern Guild'}]
    assert result['world_references']['creations_public'] == [{'id': 4, 'title': 'River map'}]
    assert 'LONG_CHARTER' not in json.dumps(result) and 'UNREQUESTED_BODY' not in json.dumps(result)


def test_hosted_index_drops_the_voluntary_reminder_and_external_text_is_unchanged():
    state = capability_layers.snapshot()
    assert 'use is voluntary' not in capability_layers.index(state)
    assert capability_layers.index(state, external=True).endswith(
        'Permissions and limits still apply; use is voluntary.')


def test_founders_use_the_registered_sonnet_model():
    assert worker.AGENT_MODEL == 'openrouter:anthropic/claude-sonnet-5.6'
    registry = json.loads(worker.MODELS_PATH.read_text(encoding='utf-8'))
    assert registry[worker.AGENT_MODEL] == {'input_usd_per_mtok': '2.00', 'output_usd_per_mtok': '10.00'}
    assert worker.OBSERVER_MODEL in registry and worker.OBSERVER_MODEL.split('/')[0] != worker.AGENT_MODEL.split('/')[0]


def test_temporary_founder_models_are_registered_priced_and_end_on_2027_01_31():
    from datetime import datetime, timezone
    registry = json.loads(worker.MODELS_PATH.read_text(encoding='utf-8'))
    assert worker.TEMPORARY_FOUNDER_MODELS == {'alder': 'openrouter:anthropic/claude-haiku-5.5',
                                               'birch': 'openrouter:anthropic/claude-haiku-5.5'}
    assert registry['openrouter:anthropic/claude-haiku-5.5'] == {'input_usd_per_mtok': '0.10', 'output_usd_per_mtok': '0.50'}
    assert worker.TEMPORARY_FOUNDER_MODELS_UNTIL == datetime(2027, 1, 31, tzinfo=timezone.utc)


@pytest.fixture
def case():
    fixture = fixtures.CapabilityAccessTests('runTest')
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def test_waiting_mail_brings_the_single_turn_of_the_tick_forward(case):
    conn = case.conn
    case.tick()
    conn.execute("UPDATE society_agents SET turn_minute=59 WHERE id='alder'")
    tick = society.clock(conn)['tick']
    assert society.claim_turn(conn, 'alder', tick, case.now)
    conn.commit()
    case.tick()
    early = case.now.replace(minute=5)
    assert 'alder' not in society.due_turns(conn, early)  # nothing waiting: the usual minute

    def arrived():
        return early - timedelta(minutes=1)

    # A reply by someone else to one of alder's posts, published after alder's last turn.
    post = conn.execute("""INSERT INTO society_posts(author_id,tick,text,status,created_at)
        VALUES ('alder',%s,'Who wants to map the river?','published',%s) RETURNING id""",
                        (tick, case.now - timedelta(hours=2))).fetchone()['id']
    reply = conn.execute("""INSERT INTO society_posts(author_id,tick,reply_to,text,status,created_at)
        VALUES ('birch',%s,%s,'I do.','pending',%s) RETURNING id""", (tick, post, arrived())).fetchone()['id']
    assert 'alder' not in society.due_turns(conn, early)  # not yet published
    conn.execute("UPDATE society_posts SET status='published' WHERE id=%s", (reply,))
    assert 'alder' in society.due_turns(conn, early)
    conn.execute("UPDATE society_posts SET status='withheld' WHERE id=%s", (reply,))
    assert 'alder' not in society.due_turns(conn, early)

    # A pending invitation to alder, then a message in the accepted conversation.
    conversation = conn.execute("""INSERT INTO society_conversations(inviter,invitee,topic,status,tick,created_at)
        VALUES ('birch','alder','River map','pending',%s,%s) RETURNING id""", (tick, arrived())).fetchone()['id']
    assert 'alder' in society.due_turns(conn, early)
    conn.execute("UPDATE society_conversations SET status='active' WHERE id=%s", (conversation,))
    assert 'alder' not in society.due_turns(conn, early)
    conn.execute("""INSERT INTO society_private_messages(conversation_id,sender_id,kind,body,risk,tick,created_at)
        VALUES (%s,'alder','message','Mine.','{}'::jsonb,%s,%s)""", (conversation, tick, arrived()))
    assert 'alder' not in society.due_turns(conn, early)  # its own message wakes nobody
    conn.execute("""INSERT INTO society_private_messages(conversation_id,sender_id,kind,body,risk,tick,created_at)
        VALUES (%s,'birch','message','Shall we start?','{}'::jsonb,%s,%s)""", (conversation, tick, arrived()))
    assert 'alder' in society.due_turns(conn, early)

    # Still one turn per tick: once claimed, it is not due again in the same tick.
    assert society.claim_turn(conn, 'alder', tick + 1, early)
    assert 'alder' not in society.due_turns(conn, early)
    conn.rollback()

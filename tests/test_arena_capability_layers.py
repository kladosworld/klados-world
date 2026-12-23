"""Layered awareness, private revision continuity and optional detail access only."""
import copy
import json
from unittest.mock import patch
import pytest

from arena import capabilities, capability_layers, founder_batch, society_life, activity_settings
from tee_arena.society import prompts, decisions
from tests import test_arena_capability_access as fixtures


def test_initial_recurring_and_relevant_changes_are_factual_and_compact():
    with patch.dict('os.environ',KLADOS_RESEARCH='off'):
        catalog = capabilities.world()
        first = capability_layers.snapshot(catalog)
        initial = capability_layers.notice(first,catalog=catalog)
        assert set(initial['capability_overview']['actions']) == set(catalog['actions'])
        steady = capability_layers.notice(first,first)
        assert set(steady) == {'capability_index'}
        assert len(steady['capability_index']) < 650  # Size guard, not a token estimator.
        assert '/api/agents/capabilities' in steady['capability_index']
        assert 'capability_help' in steady['capability_index']
        assert first['revision'][:12] in steady['capability_index']
    with patch.dict('os.environ',KLADOS_RESEARCH='public'):
        current = capability_layers.snapshot()
        delta = capability_layers.notice(current,first)
        assert set(delta) == {'capability_index','capability_changes'}
        assert delta['capability_changes'] == {'availability':{'research':True}}
    modified = copy.deepcopy(first)
    modified['entries']['action:org_join'] = 'synthetic-modification'
    modified['entries']['read:synthetic_new'] = 'synthetic-addition'
    del modified['entries']['action:like']
    modified['revision'] = capability_layers.digest(modified)
    assert capability_layers.notice(modified,first)['capability_changes'] == {
        'added':['read:synthetic_new'],'removed':['action:like'],'modified':['action:org_join']}


def test_projection_preserves_identity_memory_and_requested_results_without_automatic_bodies():
    original = {'you':{'id':'alder','personality':'Unchanged','private_notes':['PRIVATE_MEMORY']},
                'institutions':{'organizations':[{'id':1,'charter':'EXTENSIVE_CHARTER'}],
                                'proposals':[{'id':2,'closes_tick':30,'text':'LONG_PROPOSAL'}]},
                'private_conversations':{'conversations':[{'id':3,'messages':[{'body':'PRIVATE_BODY'}]}]},
                'creations':{'public':[{'id':4,'body':'UNREQUESTED_SOURCE'}],
                             'requested_creation':{'id':5,'versions':[{'body':'REQUESTED_SOURCE'}]}},
                'recall':{'result':{'items':[{'text':'REQUESTED_MEMORY'}]}},
                'capabilities':capabilities.world(),'capability_discovery':{'too':'large'},
                'requested_read':{'data':{'text':'EXPLICITLY_REQUESTED'}}}
    before = copy.deepcopy(original)
    result = capability_layers.project(original)
    assert result['you'] == original['you']
    assert result['world_references']['proposals'] == [{'id':2,'closes_tick':30}]
    rendered = json.dumps(result)
    for text in ('EXTENSIVE_CHARTER','LONG_PROPOSAL','PRIVATE_BODY','UNREQUESTED_SOURCE'):
        assert text not in rendered
    for text in ('REQUESTED_SOURCE','REQUESTED_MEMORY','EXPLICITLY_REQUESTED','PRIVATE_MEMORY'):
        assert text in rendered
    assert original == before


def test_layered_prompt_uses_on_demand_schemas_without_removing_action_support():
    state = {'_capability_layered':True,'you':{'name':'Alder'},'activity_settings':{},
             **capability_layers.notice(capability_layers.snapshot())}
    original = copy.deepcopy(state)
    system,messages = prompts.turn(state)
    assert prompts.INSTITUTION_FORMAT not in system
    assert prompts.CREATION_FORMAT not in system
    assert prompts.ECONOMY_FORMAT not in system
    # Hosted founders must still see the social action syntax (regression from #90).
    for example in ('{"action":"post","text":"..."}', '{"action":"reply","post_id":12,"text":"..."}',
                    '{"action":"like","post_id":12}', 'at most 4000 characters and a reply at most 2000'):
        assert example in system
    assert '_capability_layered' not in messages[0]['content']
    assert 'org_found' in messages[0]['content']  # Initial complete overview, not a schema.
    assert 'capability_help' in messages[0]['content']
    assert state == original
    decision = decisions.parse_batch(json.dumps({'actions':[{'action':'org_join','org_id':1}]}))
    assert decision['actions'][0]['action'] == 'org_join'


@pytest.fixture
def case():
    fixture = fixtures.CapabilityAccessTests('runTest')
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def test_private_turn_snapshot_survives_new_connection_and_is_actor_bound(case):
    case.tick()
    raw = society_life.turn_context(case.conn,case.policy,'alder',now=case.now)
    first,state = capability_layers.hosted(case.conn,'alder',raw)
    assert 'capability_overview' in first
    assert state is not None
    assert case.conn.execute("SELECT private FROM society_turns WHERE agent_id='alder'").fetchone() is None
    from arena import society
    assert society.claim_turn(case.conn,'alder',1,case.now)
    founder_batch.save(case.conn,'alder',1,{'actions':[]},activity_settings.effective(case.conn,1),0,'mock',capability_state=state)
    founder_batch.execute(case.conn,case.policy,'alder',1,case.now)
    case.conn.commit()
    with case.connection() as restarted:
        assert capability_layers.previous(restarted,'alder') == state
        assert capability_layers.previous(restarted,'birch') is None
        recurring,persist = capability_layers.hosted(restarted,'alder',raw)
        assert persist is None
        assert 'capability_overview' not in recurring
        assert 'capability_changes' not in recurring
    with patch.dict('os.environ',KLADOS_RESEARCH='public' if not state['availability']['research'] else 'off'):
        changed,updated = capability_layers.hosted(case.conn,'alder',raw)
        assert 'capability_overview' not in changed
        assert 'research' in changed['capability_changes']['availability']
        assert updated is not None

def test_reflection_checkpoint_reuses_existing_private_store_without_touching_notes(case):
    raw = society_life.reflection_context(case.conn,case.policy,'alder',0,now=case.now)
    before = list(case.conn.execute('SELECT * FROM society_notes ORDER BY id'))
    _,state = capability_layers.hosted(case.conn,'alder',raw,checkpoint=True)
    society_life.record_reflection(case.conn,'alder',0,24,{'keep':True},case.now,capability_state=state)
    case.conn.commit()
    assert capability_layers.previous(case.conn,'alder') == state
    assert list(case.conn.execute('SELECT * FROM society_notes ORDER BY id')) == before

def test_external_projection_is_opt_in_and_continuity_remains_with_the_runtime(case):
    agent = case.register().json()
    raw = case.client.get('/api/agents/me/state',headers=case.headers(agent)).json()
    before = copy.deepcopy(raw)
    first,known = capability_layers.external(raw)
    assert 'capability_overview' in first
    assert 'capabilities' not in first
    assert 'POST /api/agents/me/read' in raw['capability_index']
    assert 'POST /api/agents/me/read' in first['capability_index']
    assert 'delivered next turn' not in first['capability_index']
    assert 'turn read=' not in first['capability_index']
    assert raw == before
    second,same = capability_layers.external(raw,known)
    assert same == known
    assert 'capability_overview' not in second
    assert 'capability_changes' not in second
    assert 'capabilities' in raw  # Legacy full response remains available unchanged.
    from arena.agent_client import Client
    client = Client('https://example.invalid')
    with patch.object(client,'state',return_value=raw) as fetch:
        assert client.decision_state(known)[0] == second
        fetch.assert_called_once()
    assert capability_layers.external({'legacy':'state'},known) == ({'legacy':'state'},known)

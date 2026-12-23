"""Option B: requested static capability contracts are retained for at most 24 hours.

Deterministic technical checks only. Retention never makes a read happen and never
requires an action; zero reads remain a valid choice.
"""
import json
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from arena import activity_settings, capabilities, capability_retention, founder_batch, society
from tests import test_arena_capability_access as fixtures


@pytest.fixture
def case():
    fixture = fixtures.CapabilityAccessTests('runTest')
    fixture.setUp()
    try:
        yield fixture
    finally:
        fixture.doCleanups()


def delivered(name, offset=0, revision=None):
    page = capabilities.help_read(name, offset)
    return {'capability': 'capability_help', 'status': 'delivered',
            'data': dict(page, revision=revision or page['revision'])}


def record(case, actor, tick, at, requested):
    """A completed hosted turn whose context carried ``requested`` (no inference)."""
    case.conn.execute('UPDATE society_clock SET tick=%s', (tick,))
    assert society.claim_turn(case.conn, actor, tick, at)
    founder_batch.save(case.conn, actor, tick, {'actions': []}, activity_settings.effective(case.conn, tick),
                       0, 'mock', read_delivered=capability_retention.marker(requested))
    founder_batch.execute(case.conn, case.policy, actor, tick, at)
    case.conn.commit()


def test_marker_is_metadata_for_delivered_capability_help_only():
    marker = capability_retention.marker(delivered('artifact_create'))
    assert set(marker) == {'capability', 'name', 'offset', 'revision'}
    assert marker['name'] == 'artifact_create' and marker['offset'] == 0
    for other in ('my_creations', 'recall', 'research', 'conversations', 'world_square', 'institutions'):
        assert capability_retention.marker({'capability': other, 'status': 'delivered',
                                            'data': {'name': 'x', 'offset': 0, 'revision': 'r'}}) is None
    assert capability_retention.marker({'capability': 'capability_help', 'status': 'unavailable',
                                        'error': 'capability_read_unavailable'}) is None
    assert capability_retention.marker(None) is None
    assert capability_retention.marker({'capability': 'capability_help', 'status': 'delivered',
                                        'data': {'name': 'x'}}) is None  # truncated/partial metadata


def test_read_outcome_telemetry_is_fixed_codes_only():
    from arena import capability_reads
    assert capability_reads.outcome(None) is None
    assert capability_reads.outcome(delivered('artifact_create')) == {
        'version': 1, 'status': 'delivered', 'capability': 'capability_help'}
    unavailable = {'capability': 'research', 'status': 'unavailable', 'error': 'capability_read_unavailable',
                   'retry_after_seconds': 5}
    assert capability_reads.outcome(unavailable) == {
        'version': 1, 'status': 'unavailable', 'capability': 'research', 'error': 'capability_read_unavailable'}
    odd = {'status': 'unavailable', 'capability': 'Free Text!', 'error': 'not a code'}
    assert capability_reads.outcome(odd) == {'version': 1, 'status': 'unavailable', 'capability': None}
    assert capability_reads.outcome({'status': 'other'}) is None


def test_retained_contract_is_complete_actor_bound_and_expires_after_24_hours(case):
    record(case, 'alder', 1, case.now, delivered('artifact_create'))
    later = case.now + timedelta(hours=1)
    retained = capability_retention.context(case.conn, 'alder', later)
    assert [entry['name'] for entry in retained['entries']] == ['artifact_create']
    page = capabilities.help_read('artifact_create')
    entry = retained['entries'][0]
    for key in ('contract', 'example', 'text', 'next_offset', 'complete', 'documentation'):
        assert entry[key] == page[key]  # whole page, never truncated
    assert retained['complete'] is True and retained['untrusted'] is True
    assert 'Dynamic world state is never retained' in retained['scope']
    assert capability_retention.context(case.conn, 'birch', later) is None
    # The page already present in requested_read this turn is not repeated.
    assert capability_retention.context(case.conn, 'alder', later,
                                        exclude=delivered('artifact_create')) is None
    edge = case.now + capability_retention.RETAIN_FOR
    assert capability_retention.context(case.conn, 'alder', edge - timedelta(seconds=1)) is not None
    assert capability_retention.context(case.conn, 'alder', edge) is None


def test_catalog_revision_availability_or_permission_change_invalidates_entries(case):
    with patch.dict('os.environ', KLADOS_RESEARCH='off'):
        record(case, 'alder', 1, case.now, delivered('commit'))
        assert capability_retention.context(case.conn, 'alder', case.now + timedelta(hours=1))['entries']
    with patch.dict('os.environ', KLADOS_RESEARCH='public'):  # availability changes the revision
        retained = capability_retention.context(case.conn, 'alder', case.now + timedelta(hours=1))
    assert retained['entries'] == []
    assert retained['invalidated_by_catalog_change'] == ['commit']
    catalog = dict(capabilities.world(), revision='0' * 64)  # e.g. a permission or contract change
    with patch.dict('os.environ', KLADOS_RESEARCH='off'):
        retained = capability_retention.context(case.conn, 'alder', case.now + timedelta(hours=1), catalog=catalog)
    assert retained['entries'] == [] and retained['invalidated_by_catalog_change'] == ['commit']


def test_bounds_keep_whole_entries_and_report_omissions(case):
    names = ['artifact_create', 'artifact_edit', 'commit', 'commitment_claim', 'org_propose']
    for tick, name in enumerate(names, start=1):
        record(case, 'alder', tick, case.now + timedelta(minutes=tick), delivered(name))
    retained = capability_retention.context(case.conn, 'alder', case.now + timedelta(hours=2))
    assert len(retained['entries']) <= capability_retention.MAX_ENTRIES
    size = sum(len(json.dumps(entry, ensure_ascii=False, default=str)) for entry in retained['entries'])
    assert size <= capability_retention.MAX_CHARACTERS
    for entry in retained['entries']:
        assert entry['text'] == capabilities.help_read(entry['name'])['text']
    shown = [entry['name'] for entry in retained['entries']]
    assert shown == [name for name in reversed(names) if name in shown]  # newest first
    assert sorted(shown + retained['omitted_for_size']) == sorted(names)
    assert retained['complete'] is False


def test_retained_entries_contain_no_actor_or_world_state(case):
    record(case, 'alder', 1, case.now, delivered('artifact_publish'))
    record(case, 'birch', 2, case.now, delivered('artifact_publish'))
    later = case.now + timedelta(hours=1)
    first = capability_retention.context(case.conn, 'alder', later)['entries'][0]
    second = capability_retention.context(case.conn, 'birch', later)['entries'][0]
    assert first == second
    assert set(first) == {'name', 'offset', 'contract', 'example', 'example_note', 'documentation',
                          'text', 'next_offset', 'complete', 'retained_until'}
    rendered = json.dumps(first, default=str)
    for private in ('alder', 'birch', 'PRIVATE'):
        assert private not in rendered


def test_scheduler_delivers_in_the_same_turn_then_retains_without_further_inference(case):
    from arena import scheduler, worker
    from arena.mock_provider import MockProvider
    from tee_arena import gateway, ledger
    case.tick()
    captures, follow_ups = [], []

    class Observe(MockProvider):
        def complete(inner, request):
            state = json.loads(request.messages[0]['content'].split('<klados_state>\n', 1)[1]
                               .split('\n</klados_state>', 1)[0])
            captures.append(state)
            if len(request.messages) > 1:  # the one same-session follow-up
                follow_ups.append(request.messages[-1]['content'])
            first = sum(1 for seen in captures if seen['you']['id'] == state['you']['id']) == 1
            answer = {'actions': []}
            if first:
                answer['read'] = {'capability': 'capability_help', 'body': {'name': 'artifact_create'}}
            return gateway.ProviderResponse(text=json.dumps(answer), model=request.model, stop='end',
                                            input_tokens=0, output_tokens=0)
    with tempfile.TemporaryDirectory() as directory:
        book = ledger.Ledger.create(Path(directory) / 'synthetic-ledger.json')
        for account in (worker.ACCOUNT, worker.OBSERVER_ACCOUNT):
            book.open_account(account, 0)
        models = {name: gateway.ModelPrice('0.10', '0.50') for name in (worker.AGENT_MODEL, worker.OBSERVER_MODEL)}
        fake = gateway.Gateway(ledger=book, models=models, providers={'openrouter': Observe()}, stop_file=None)
        for hour in (0, 1, 2):
            result = scheduler.step(case.conn, case.policy, fake, None, case.now + timedelta(hours=hour, minutes=59))
            assert result['turns'] == 4 and result['failed'] == 0, result
        # One follow-up for each first-hour read, none afterwards.
        assert len(captures) == 16 and len(follow_ups) == 4
        assert all('artifact_create' in text for text in follow_ups)
        by_hour = [captures[0:8], captures[8:12], captures[12:16]]
        assert not any('retained_contracts' in state or 'requested_read' in state for state in by_hour[0])
        for state in by_hour[1] + by_hour[2]:  # used in the same turn, then retained
            assert 'requested_read' not in state
            assert [entry['name'] for entry in state['retained_contracts']['entries']] == ['artifact_create']
        rows = case.conn.execute('''SELECT tick,private FROM society_turns
            WHERE agent_id=%s ORDER BY tick''', (captures[0]['you']['id'],)).fetchall()
        assert len(rows) == 3
        assert rows[0]['private']['same_session_read'] == {'status': 'completed', 'reads': {'read': 'delivered'}}
        assert rows[0]['private']['capability_read_delivered']['name'] == 'artifact_create'
        assert 'capability_read_outcome' not in rows[1]['private']  # nothing left for the next turn
        assert 'capability_read_outcome' not in rows[2]['private']
        assert book.totals() == {'charged': 0, 'reserved': 0}
        assert not society.clock(case.conn)['paused']

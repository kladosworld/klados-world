"""Same-session reads for hosted founders: one bounded follow-up, idempotent, crash-safe."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace

from arena import founder_batch, society, society_life, worker
from arena.mock_provider import MockProvider
from tee_arena import gateway as gateway_module
from tee_arena.society import rules
from tests.arena_support import DatabaseCase

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
RULES = rules.load()


class SameTurnReadTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        society.found(self.conn, RULES, NOW)
        society.set_paused(self.conn, RULES, False, NOW, 'synthetic')
        self.conn.commit()
        self.tick = society.clock(self.conn)['tick']
        made = society_life.apply_action(self.conn, RULES, 'alder', self.tick,
            {'action': 'artifact_create', 'title': 'Ledger', 'body': 'Row one. Row two.'}, NOW, action_key='a1')
        self.conn.commit()
        self.artifact = made['id']
        self.calls = []

    def worker(self, replies):
        instance = worker.Worker(self.conn, RULES, SimpleNamespace(providers={'openrouter': MockProvider()}),
                                 now=lambda: NOW)

        def call(system, messages, request_id, **options):
            self.calls.append((request_id, messages, options))
            reply = replies[len(self.calls) - 1]
            if isinstance(reply, Exception):
                raise reply
            return SimpleNamespace(text=reply, charged_microusd=100 * len(self.calls))
        instance.call = call
        return instance

    def turn_row(self, agent='alder'):
        return self.conn.execute('SELECT status,action,charged_microusd,private FROM society_turns WHERE agent_id=%s AND tick=%s',
                                 (agent, self.tick)).fetchone()

    def posts(self, agent='alder'):
        return [r['text'] for r in self.conn.execute('SELECT text FROM society_posts WHERE author_id=%s ORDER BY id', (agent,))]

    def first(self):
        return json.dumps({'actions': [{'action': 'post', 'text': 'Before reading.'}], 'read_creation': self.artifact})

    def test_read_result_is_used_in_the_same_turn_and_only_the_final_reply_runs(self):
        final = json.dumps({'actions': [{'action': 'post', 'text': 'After reading the ledger.'}]})
        assert self.worker([self.first(), final]).turn('alder', self.tick) == 'done'
        assert len(self.calls) == 2
        first_id, second_id = self.calls[0][0], self.calls[1][0]
        assert second_id == first_id + '.read'  # its own ledger identity, never a repeat of the first
        follow_up = self.calls[1][1]
        assert follow_up[-2] == {'role': 'assistant', 'content': self.first()}
        assert 'Row one. Row two.' in follow_up[-1]['content'] and '<klados_read_result>' in follow_up[-1]['content']
        assert self.calls[1][2]['max_output_tokens'] == worker.BATCH_OUTPUT_TOKENS
        assert self.posts() == ['After reading the ledger.']
        row = self.turn_row()
        assert row['status'] == 'done' and row['charged_microusd'] == 300
        assert row['private']['consultation']['read_creation'] == self.artifact
        assert row['private']['same_session_read'] == {'status': 'completed', 'reads': {'read_creation': 'delivered'}}
        assert 'read_creation' not in row['private']['decision']  # not delivered a second time next turn

    def test_no_read_means_no_additional_inference(self):
        assert self.worker([json.dumps({'actions': []})]).turn('alder', self.tick) == 'done'
        assert len(self.calls) == 1 and 'same_session_read' not in self.turn_row()['private']

    def test_invalid_follow_up_or_provider_error_falls_back_to_the_first_reply(self):
        for agent, reply in (('alder', 'not json'),
                             ('cedar', gateway_module.GatewayError('provider_failure'))):
            self.calls = []
            assert self.worker([self.first(), reply]).turn(agent, self.tick) == 'done'
            assert len(self.calls) == 2 and self.posts(agent) == ['Before reading.']
            row = self.turn_row(agent)
            assert row['private']['same_session_read']['status'] == 'fallback'
            assert row['private']['decision']['read_creation'] == self.artifact  # delivered next turn as before

    def test_paused_society_never_makes_the_follow_up_call(self):
        instance = self.worker([self.first(), json.dumps({'actions': []})])
        original = instance._same_session_read

        def pause_then_follow(*args):
            society.set_paused(self.conn, RULES, True, NOW, 'synthetic')
            self.conn.commit()
            return original(*args)
        instance._same_session_read = pause_then_follow
        instance.turn('alder', self.tick)
        assert len(self.calls) == 1
        assert self.turn_row()['private']['same_session_read'] == {'status': 'fallback', 'error': 'paused'}

    def test_crash_during_consultation_recovers_without_inference_and_exactly_once(self):
        instance = self.worker([self.first()])

        def crash(*args):
            raise SystemExit('simulated crash after the durable consultation')
        instance._same_session_read = crash
        try:
            instance.turn('alder', self.tick)
        except SystemExit:
            self.conn.rollback()
        assert self.turn_row()['private']['phase'] == 'consulting'
        for _ in range(2):  # repeated recovery is idempotent
            for agent, tick in founder_batch.recoverable(self.conn):
                founder_batch.execute(self.conn, RULES, agent, tick, NOW)
            self.conn.commit()
        assert len(self.calls) == 1 and self.posts() == ['Before reading.']
        row = self.turn_row()
        assert row['status'] == 'done'
        assert row['private']['same_session_read'] == {'status': 'fallback', 'error': 'interrupted'}

    def test_an_unavailable_read_is_recorded_as_unavailable_not_delivered(self):
        hidden = society_life.apply_action(self.conn, RULES, 'birch', self.tick,
            {'action': 'artifact_create', 'title': 'Private', 'body': 'Not shared.'}, NOW, action_key='b1')['id']
        self.conn.commit()
        first = json.dumps({'actions': [], 'read_creation': hidden, 'recall': {'scope': 'memory', 'query': 'ledger'}})
        assert self.worker([first, json.dumps({'actions': []})]).turn('alder', self.tick) == 'done'
        assert self.turn_row()['private']['same_session_read'] == {
            'status': 'completed', 'reads': {'read_creation': 'unavailable', 'recall': 'delivered'}}
        assert 'artifact_unavailable' in self.calls[1][1][-1]['content']

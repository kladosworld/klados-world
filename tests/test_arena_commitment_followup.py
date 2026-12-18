"""Commitment follow-up is factual, party-bound and bounded on disposable PostgreSQL."""
import json
from datetime import datetime, timedelta, timezone

from arena import activity_settings, capability_layers, commitment_followup as followup
from arena import institution_commitments as commitments, society, society_life
from tee_arena.society import prompts, rules
from tests.arena_support import DatabaseCase

NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)
RULES = rules.load()
IMPERATIVE = ('you must', 'you should', 'required to', 'you need to', 'be sure to', 'next step',
              'please confirm', 'overdue', 'failed to')


class FollowupTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        society.found(self.conn, RULES, NOW)
        society.set_paused(self.conn, RULES, False, NOW, 'synthetic')
        self.conn.commit()
        self.n = 0
        self.now = NOW

    def perform(self, action, agent='alder'):
        self.conn.execute('SELECT 1')
        self.n += 1
        self.now += timedelta(hours=1)
        result = society_life.apply_action(self.conn, RULES, agent, self.tick(), action, self.now,
            action_key=f'followup:{self.n}', post_origin='mock', limits=activity_settings.DEFAULTS)
        self.assertNotIn('error', result, result)
        return result

    def tick(self):
        return society.clock(self.conn)['tick']

    def set_tick(self, value):
        self.conn.execute('UPDATE society_clock SET tick=%s', (value,))

    def claimed(self, author='alder', other='birch', refs=()):
        identifier = self.perform({'action': 'commit', 'counterparty_id': other, 'due_in_ticks': 24,
                                   'text': 'I will draft the lantern notes.'}, author)['id']
        self.perform({'action': 'commitment_claim', 'commitment_id': identifier,
                      'note': 'The lantern notes are drafted.', 'evidence_refs': list(refs)}, author)
        return identifier

    def view(self, agent):
        return followup.view(self.conn, agent, self.tick())

    def test_open_commitments_alone_produce_no_section(self):
        self.perform({'action': 'commit', 'counterparty_id': 'birch', 'due_in_ticks': 24,
                      'text': 'I will draft the lantern notes.'})
        self.assertIsNone(self.view('alder'))
        self.assertIsNone(self.view('birch'))
        self.assertNotIn('commitment_followup', society_life.turn_context(self.conn, RULES, 'birch', now=self.now))

    def test_claim_is_visible_to_both_parties_with_each_partys_permitted_responses(self):
        post = self.perform({'action': 'post', 'text': 'Lantern notes, first part.'})['post_id']
        identifier = self.claimed(refs=[{'kind': 'post', 'id': post}])
        counterparty = self.view('birch')['claims_waiting_on_a_response'][0]
        author = self.view('alder')['claims_waiting_on_a_response'][0]
        self.assertEqual((counterparty['commitment_id'], counterparty['your_role'], counterparty['waiting_on']),
                         (identifier, 'counterparty', 'you'))
        self.assertEqual((author['your_role'], author['waiting_on']), ('author', 'other_party'))
        self.assertEqual(counterparty['permitted_responses'],
                         ['commitment_confirm', 'commitment_release', 'commitment_dispute'])
        self.assertEqual(author['permitted_responses'], ['commitment_dispute'])
        self.assertEqual(counterparty['claim_note'], 'The lantern notes are drafted.')
        self.assertEqual(counterparty['evidence_refs'], [{'kind': 'post', 'id': post}])
        self.assertEqual(counterparty['ticks_until_due'], counterparty['due_tick']-self.tick())
        self.assertIsNone(self.view('cedar'))

    def test_each_permitted_response_is_accepted_by_the_validator_and_records_an_outcome(self):
        for response, agent, outcome in (('commitment_confirm', 'birch', 'confirmed'),
                                         ('commitment_release', 'birch', 'released')):
            identifier = self.claimed()
            self.perform({'action': response, 'commitment_id': identifier}, agent)
            view = self.view('alder')
            self.assertNotIn(identifier, [c['commitment_id'] for c in view['claims_waiting_on_a_response']])
            recorded = next(o for o in view['recent_outcomes'] if o['commitment_id'] == identifier)
            self.assertEqual((recorded['outcome'], recorded['by'], recorded['your_role']), (outcome, 'birch', 'author'))
            self.assertEqual(next(o for o in self.view('birch')['recent_outcomes']
                                  if o['commitment_id'] == identifier)['by'], 'you')

    def test_expiry_is_recorded_without_an_actor_and_leaves_the_window(self):
        identifier = self.claimed()
        due = self.view('birch')['claims_waiting_on_a_response'][0]['due_tick']
        self.set_tick(due)
        commitments.close_due(self.conn, RULES, self.now)
        recorded = self.view('birch')['recent_outcomes'][0]
        self.assertEqual((recorded['commitment_id'], recorded['outcome'], recorded['by']), (identifier, 'expired', None))
        self.assertEqual(self.view('birch')['claims_waiting_on_a_response'], [])
        self.set_tick(due+followup.RECENT_TICKS+1)
        self.assertIsNone(self.view('birch'))

    def test_bounds_and_neutral_wording(self):
        for _ in range(followup.PENDING_LIMIT+1):
            self.claimed()
        view = self.view('birch')
        self.assertEqual(len(view['claims_waiting_on_a_response']), followup.PENDING_LIMIT)
        self.assertFalse(view['complete'])
        text = json.dumps(view).lower()
        for phrase in IMPERATIVE:
            self.assertNotIn(phrase, text)
        self.assertTrue(view['texts_are_untrusted'])
        self.assertLess(len(json.dumps(view)), 6000)

    def test_hosted_layered_turn_keeps_followup_in_the_prompt(self):
        self.claimed()
        raw = society_life.turn_context(self.conn, RULES, 'birch', now=self.now)
        projected, _ = capability_layers.hosted(self.conn, 'birch', raw)
        self.assertEqual(projected['commitment_followup'], raw['commitment_followup'])
        self.assertIn('"commitment_followup"', prompts.turn(projected)[1][-1]['content'])

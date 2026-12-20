"""Own-work continuity is factual, actor-bound and bounded on disposable PostgreSQL."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from arena import activity_settings, capability_layers, institution_commitments as commitments
from arena import institution_governance as governance, own_work, society, society_life
from tee_arena.society import prompts, rules
from tests.arena_support import DatabaseCase

NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)
RULES = rules.load()
FOUND = {'action': 'org_found', 'name': 'Commons', 'charter': 'Independent cooperation.',
         'join_policy': 'open', 'default_rule': {'quorum_pct': 100, 'threshold_pct': 100}}
IMPERATIVE = ('you must', 'you should', 'required to', 'you need to', 'be sure to', 'next step',
              'deadline for you', 'assigned')


class OwnWorkTests(DatabaseCase):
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
        tick = society.clock(self.conn)['tick']
        result = society_life.apply_action(self.conn, RULES, agent, tick, action, self.now,
            action_key=f'own-work:{self.n}', post_origin='mock', limits=activity_settings.DEFAULTS)
        self.assertNotIn('error', result, result)
        return result

    def tick(self):
        return society.clock(self.conn)['tick']

    def set_tick(self, value):
        self.conn.execute('UPDATE society_clock SET tick=%s', (value,))

    def commit(self, text='I will draft the lantern notes.', agent='alder', other='birch', due=24):
        return self.perform({'action': 'commit', 'counterparty_id': other, 'text': text,
                             'due_in_ticks': due}, agent)['id']

    def test_nothing_of_ones_own_yields_no_section(self):
        self.assertIsNone(own_work.view(self.conn, 'alder', self.tick()))
        context = society_life.turn_context(self.conn, RULES, 'alder', now=self.now)
        self.assertNotIn('your_work', context)

    def test_creation_history_and_publication_state_are_reported_for_the_creator_only(self):
        first = self.perform({'action': 'artifact_create', 'title': 'Lantern notes',
                              'body': 'A first draft.', 'project': True})
        draft = own_work.view(self.conn, 'alder', self.tick())['creations'][0]
        self.assertEqual((draft['id'], draft['latest_version_id'], draft['versions']),
                         (first['id'], first['version_id'], 1))
        self.assertEqual((draft['latest_publication'], draft['published_version_id']), ('draft', None))
        self.assertTrue(draft['project'])
        published = self.perform({'action': 'artifact_publish', 'artifact_id': first['id'],
                                  'version_id': first['version_id']})
        second = self.perform({'action': 'artifact_edit', 'artifact_id': first['id'],
                               'expected_version_id': first['version_id'],
                               'title': 'Lantern notes, revised', 'body': 'A second draft.'})
        entry = own_work.view(self.conn, 'alder', self.tick())['creations'][0]
        self.assertEqual((entry['latest_version_id'], entry['versions'], entry['title']),
                         (second['version_id'], 2, 'Lantern notes, revised'))
        self.assertEqual(entry['latest_publication'], 'draft')
        expected = first['version_id'] if published['state'] == 'cleared' else None
        self.assertEqual(entry['published_version_id'], expected)
        self.assertNotIn('body', entry)
        self.assertIsNone(own_work.view(self.conn, 'birch', self.tick()))

    def test_commitments_show_each_partys_role_and_leave_once_resolved(self):
        identifier = self.commit('I will draft the lantern notes. '*12)
        author = own_work.view(self.conn, 'alder', self.tick())['commitments'][0]
        counterparty = own_work.view(self.conn, 'birch', self.tick())['commitments'][0]
        self.assertEqual((author['your_role'], author['other_party_id']), ('author', 'birch'))
        self.assertEqual((counterparty['your_role'], counterparty['other_party_id']), ('counterparty', 'alder'))
        self.assertEqual(author['ticks_until_due'], author['due_tick']-self.tick())
        self.assertEqual((len(author['text']), author['text_truncated']), (own_work.TEXT_LIMIT, True))
        self.assertIsNone(own_work.view(self.conn, 'cedar', self.tick()))
        self.perform({'action': 'commitment_claim', 'commitment_id': identifier,
                      'note': 'Done.', 'evidence_refs': []})
        self.assertEqual(own_work.view(self.conn, 'birch', self.tick())['commitments'][0]['status'], 'claimed')
        self.perform({'action': 'commitment_confirm', 'commitment_id': identifier}, 'birch')
        self.assertIsNone(own_work.view(self.conn, 'alder', self.tick()))

    def test_expired_commitment_leaves_without_any_judgement(self):
        self.commit(due=2)
        self.set_tick(self.tick()+5)
        commitments.close_due(self.conn, RULES, self.now)
        self.assertIsNone(own_work.view(self.conn, 'alder', self.tick()))

    def test_own_open_and_recently_closed_proposals_with_their_recorded_result(self):
        org = self.perform(dict(FOUND))['id']
        proposal = self.perform({'action': 'org_propose', 'org_id': org, 'kind': 'resolution',
                                 'payload': {}, 'text': 'Keep a shared lantern log.', 'closes_in_ticks': 1})['id']
        shown = own_work.view(self.conn, 'alder', self.tick())['proposals']
        self.assertEqual([(p['id'], p['status'], p['result']) for p in shown], [(proposal, 'open', None)])
        self.assertIsNone(own_work.view(self.conn, 'birch', self.tick()))
        closes = self.conn.execute('SELECT closes_tick FROM society_proposals WHERE id=%s', (proposal,)).fetchone()['closes_tick']
        self.set_tick(closes)
        governance.close_due(self.conn, RULES, self.now)
        closed = own_work.view(self.conn, 'alder', self.tick())['proposals'][0]
        self.assertEqual(closed['status'], 'failed')
        self.assertEqual(closed['result']['votes'], 0)
        self.set_tick(closes+own_work.RECENT_TICKS+1)
        self.assertIsNone(own_work.view(self.conn, 'alder', self.tick()))

    def test_bounds_are_reported_and_erased_titles_are_not_repeated(self):
        for index in range(own_work.LIMITS['creations']+2):
            self.perform({'action': 'artifact_create', 'title': f'Piece {index}', 'body': 'Draft.'})
        view = own_work.view(self.conn, 'alder', self.tick())
        self.assertEqual(len(view['creations']), own_work.LIMITS['creations'])
        self.assertEqual(view['creations'][0]['title'], f"Piece {own_work.LIMITS['creations']+1}")
        self.assertFalse(view['complete'])
        with patch('arena.privacy_erasure.is_erased', return_value=True):
            erased = own_work.view(self.conn, 'alder', self.tick())['creations'][0]
        self.assertEqual((erased['title'], erased['erased']), (None, True))

    def test_wording_is_neutral_and_assigns_nothing(self):
        self.commit()
        self.perform({'action': 'artifact_create', 'title': 'Lantern notes', 'body': 'Draft.'})
        view = own_work.view(self.conn, 'alder', self.tick())
        text = json.dumps(view).lower()
        for phrase in IMPERATIVE:
            self.assertNotIn(phrase, text)
        self.assertTrue(view['texts_are_untrusted'])
        keys = {key for section in ('creations', 'commitments', 'proposals') for row in view[section] for key in row}
        self.assertFalse({'next_step', 'priority', 'todo', 'suggested_action', 'score'} & keys)

    def test_hosted_layered_turn_keeps_own_work_and_prompt_size_is_bounded(self):
        self.commit()
        self.perform({'action': 'artifact_create', 'title': 'Lantern notes', 'body': 'Draft.'})
        raw = society_life.turn_context(self.conn, RULES, 'alder', now=self.now)
        projected, _ = capability_layers.hosted(self.conn, 'alder', raw)
        self.assertEqual(projected['your_work'], raw['your_work'])
        self.assertIn('"your_work"', prompts.turn(projected)[1][-1]['content'])
        # Worst case is bounded: every row at its limits stays well under 6000 characters.
        self.assertLess(len(json.dumps(raw['your_work'])), 6000)

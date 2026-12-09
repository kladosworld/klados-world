"""Durable spam sanctions: action keys, independent agents, batches and expiry."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from unittest import skipUnless
from unittest.mock import patch

from arena import activity_settings, founder_batch, society, society_life, spam_control
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase

V2 = rules.load()
TEXT = 'A synthetic repeatable contribution about cooperation.'


class SpamActionsTests(InviteCase):
    def setUp(self):
        super().setUp()
        p = patch.dict('os.environ', KLADOS_RULES=str(rules.DEFAULT_PATH))
        p.start()
        self.addCleanup(p.stop)

    def seed(self, identifier='alder', text=TEXT, reply_to=None):
        row = self.conn.execute("""INSERT INTO society_posts(author_id,tick,text,status,created_at,reply_to)
            VALUES (%s,0,%s,'published',%s,%s) RETURNING id""",
            (identifier, text, self.now-timedelta(minutes=2), reply_to)).fetchone()
        self.conn.commit()
        return row['id']

    def act(self, key, identifier='alder', action='post', **fields):
        decision = {'action': action, **fields}
        if action in ('post', 'reply'):
            decision.setdefault('text', TEXT)
        result = society_life.apply_action(self.conn, V2, identifier, 1, decision, self.now,
            action_key=key, post_origin='live', limits={'post': 100, 'reply': 100, 'like': 100})
        self.conn.commit()
        return result

    def suspend(self, identifier='alder'):
        self.seed(identifier)
        self.assertEqual(self.act('one', identifier)['spam_control']['level'], 'warning')
        self.assertEqual(self.act('two', identifier)['spam_control']['level'], 'suspended')
        return self.now+timedelta(hours=6)

    def test_action_identity_warning_replay_expiry_and_fresh_cycle_preserve_history(self):
        before = dict(self.conn.execute("SELECT * FROM society_agents WHERE id='alder'").fetchone())
        until = self.suspend()
        events = [dict(r) for r in self.conn.execute("SELECT * FROM society_events WHERE kind=ANY(%s) ORDER BY id",
                                                   (list(spam_control.EVENTS),))]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[1]['data']['offense_key'], 'two')
        self.assertEqual(events[1]['data']['evidence'], TEXT)
        self.assertEqual(events[1]['data']['expires_at'], until.isoformat())
        self.assertIsNotNone(spam_control.status(self.conn, 'alder', until-timedelta(microseconds=1)))
        self.assertIsNone(spam_control.status(self.conn, 'alder', until))
        self.now = until
        self.assertEqual(self.act('one')['spam_control']['level'], 'warning')
        self.assertEqual(len(spam_control.history(self.conn, 'alder')), 2)  # old key never a new strike
        self.seed()  # A genuinely recent duplicate starts a new cycle, not old history.
        self.assertEqual(self.act('three')['spam_control']['level'], 'warning')
        self.assertEqual(self.act('four')['spam_control']['level'], 'suspended')
        self.assertEqual([dict(r) for r in self.conn.execute("SELECT * FROM society_events WHERE kind=ANY(%s) ORDER BY id",
                         (list(spam_control.EVENTS),))][:2], events)
        self.assertEqual(dict(self.conn.execute("SELECT * FROM society_agents WHERE id='alder'").fetchone()), before)
        self.assertTrue(society.clock(self.conn)['paused'])
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_posts WHERE author_id='alder'").fetchone()['n'], 2)

    def test_restriction_blocks_social_actions_not_rest_or_other_agents_and_does_not_extend(self):
        until = self.suspend()
        for action in ('post', 'reply', 'like'):
            result = self.act('blocked-'+action, action=action, post_id=999)
            self.assertEqual(result['error'], 'spam_suspended')
            self.assertEqual(result['expires_at'], until.isoformat())
        self.assertEqual(self.act('rest', action='rest', note='Own private rest note.'), {'action': 'rest'})
        self.assertEqual(self.act('other', 'birch', text='A different independent contribution.')['action'], 'post')
        self.assertEqual(len(spam_control.history(self.conn, 'alder')), 2)
        from arena import administration
        administration.change(self.conn, self.now, target_state='inactive', identifier='alder',
                              reference='synthetic admin', approved_by='test', apply=True)
        self.conn.commit()
        self.now = until
        self.assertEqual(self.act('admin-block')['error'], 'not_alive')

    def test_topic_disagreement_near_duplicate_and_cross_target_quotes_do_not_accrue_strikes(self):
        self.seed(text='I disagree with the proposal because its evidence is incomplete.')
        result = self.act('disagreement', text='I disagree with the proposal because its evidence is sufficient.')
        self.assertEqual(result['error'], 'duplicate_post')  # existing near-duplicate refusal, no sanction
        self.assertNotIn('spam_control', result)
        first = self.seed('birch', 'First conversation.')
        second = self.seed('cedar', 'Second conversation.')
        self.seed(text=TEXT, reply_to=first)
        from tests.arena_support import attest_public_fixture
        for post in (first, second):
            attest_public_fixture(self.conn, post, self.now)
        self.conn.commit()
        reply = self.act('new-context', action='reply', post_id=second)
        self.assertNotIn('spam_control', reply)
        self.assertEqual(spam_control.history(self.conn, 'alder'), [])

    def test_concurrent_same_key_is_one_offense_and_distinct_keys_are_bounded(self):
        self.seed()
        def offense(key):
            with self.connection() as conn:
                return spam_control.record_duplicate(conn, V2, 'alder', 1, TEXT, self.now,
                                                     action_key=key, reply_to=None)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(offense, ['same']*4))
        self.assertEqual([r['level'] for r in results], ['warning']*4)
        self.assertEqual(len(spam_control.history(self.conn, 'alder')), 1)
        self.conn.commit()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(offense, ['second', 'third', 'fourth', 'fifth']))
        self.assertEqual(len(spam_control.history(self.conn, 'alder')), 2)
        self.assertEqual(spam_control.status(self.conn, 'alder', self.now)['expires_at'],
                         (self.now+timedelta(hours=6)).isoformat())

    def test_external_replay_tick_feedback_http_retry_and_read_rotation_survive(self):
        agent = self.register().json()
        self.seed(agent['id'])
        society.set_paused(self.conn, V2, False, self.now, 'synthetic')
        self.conn.commit()
        headers = self.headers(agent)
        def send(key):
            return self.client.post('/api/agents/me/actions', headers=headers,
                json={'action': 'post', 'text': TEXT, 'request_id': key})
        warning = send('external-one')
        self.assertEqual(warning.json()['spam_control']['level'], 'warning')
        self.assertEqual(send('external-one').json(), warning.json())
        self.assertEqual(len(spam_control.history(self.conn, agent['id'])), 1)
        self.assertEqual(send('external-two').json()['spam_control']['level'], 'suspended')
        blocked = send('external-three')
        self.assertEqual(blocked.status_code, 403)
        self.assertEqual(blocked.headers['Retry-After'], '21600')
        tick = self.client.get('/api/agents/tick', headers=headers)
        self.assertEqual(tick.json()['reason'], 'spam_suspended')
        self.assertEqual(self.client.get('/api/agents/me', headers=headers).status_code, 200)
        self.assertEqual(self.client.post('/api/agents/me/credentials/rotate', headers=headers, json={}).status_code, 200)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_turns WHERE agent_id=%s',
                                         (agent['id'],)).fetchone()['n'], 0)
        self.assertFalse(society.clock(self.conn)['paused'])

    def test_founder_batch_item_keys_and_recovery_cannot_repeat_offenses(self):
        self.seed()
        self.conn.execute("UPDATE society_clock SET tick=1,paused=false")
        self.assertTrue(society.claim_turn(self.conn, 'alder', 1, self.now))
        settings = {'version': 0, 'values': dict(activity_settings.DEFAULTS, post=10)}
        founder_batch.save(self.conn, 'alder', 1,
            {'actions': [{'action': 'post', 'text': TEXT}, {'action': 'post', 'text': TEXT}, {'action': 'rest'}]},
            settings, 0, 'live')
        self.conn.commit()
        self.assertEqual(founder_batch.execute(self.conn, V2, 'alder', 1, self.now), 'done')
        self.conn.commit()
        self.assertEqual([r['data']['offense_key'] for r in reversed(spam_control.history(self.conn, 'alder'))],
                         ['turn:alder:1:0', 'turn:alder:1:1'])
        self.assertIsNone(founder_batch.execute(self.conn, V2, 'alder', 1, self.now))
        self.conn.commit()
        self.assertEqual(len(spam_control.history(self.conn, 'alder')), 2)
        self.assertEqual(society.clock(self.conn)['tick'], 1)

    def test_observer_labels_alone_never_create_sanctions(self):
        post = self.seed()
        from arena import society_moderation
        society_moderation.apply_verdict(self.conn, V2, post,
            {'codes': ['SPAM'], 'severity': 'light', 'evidence': 'Synthetic observer label.', 'by': 'model'}, self.now)
        self.conn.commit()
        self.assertEqual(spam_control.history(self.conn, 'alder'), [])

    @skipUnless(os.name == "posix", "Worker ledger imports require native POSIX")
    def test_suspended_founder_never_requests_inference_or_claims_a_turn(self):
        self.suspend()
        self.conn.execute("UPDATE society_clock SET tick=1,paused=false")
        self.conn.commit()
        from arena.worker import Worker
        from unittest.mock import Mock
        instance = object.__new__(Worker)
        instance.conn = self.conn
        instance.rules = V2
        instance.now = lambda: self.now
        instance.gateway = Mock()
        self.assertIsNone(instance.turn('alder', 1))
        instance.gateway.call.assert_not_called()
        self.assertIsNone(self.conn.execute("SELECT 1 FROM society_turns WHERE agent_id='alder'").fetchone())
        self.assertFalse(society.clock(self.conn)['paused'])

    def test_historical_and_rolling_boundary_exact_repeats_never_accrue_strikes(self):
        post = self.seed()
        cutoff = self.now-timedelta(hours=1)
        self.conn.execute('UPDATE society_posts SET created_at=%s WHERE id=%s', (cutoff, post))
        self.conn.commit()
        self.assertIsNone(self.act('boundary').get('spam_control'))
        self.conn.execute('UPDATE society_posts SET created_at=%s WHERE id=%s',
                          (cutoff+timedelta(microseconds=1), post))
        self.conn.commit()
        self.assertTrue(spam_control.exact_duplicate(self.conn, 'alder', TEXT, None, self.now))
        self.conn.execute('UPDATE society_posts SET created_at=%s WHERE id=%s',
                          (self.now-timedelta(minutes=2), post))
        self.conn.execute('INSERT INTO society_eras(id,started_tick,started_at) VALUES (1,0,%s)',
                          (self.now-timedelta(minutes=1),))
        self.conn.commit()
        self.assertIsNone(self.act('old-era').get('spam_control'))
        self.assertEqual(spam_control.history(self.conn, 'alder'), [])
        self.conn.execute('UPDATE society_posts SET created_at=%s WHERE id=%s', (self.now, post))
        self.conn.commit()
        self.assertEqual(self.act('current-era')['spam_control']['level'], 'warning')

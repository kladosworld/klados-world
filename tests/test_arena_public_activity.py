"""Real institutional effects reach public endpoints without private audit content."""
from datetime import datetime, timedelta, timezone
import json
import os
from unittest.mock import patch

from arena import activity_settings, public_activity, society, society_life, society_moderation
from tests.arena_support import attest_public_fixture
from tests.test_arena_external_agents import InviteCase
from tee_arena.society import rules


class PublicActivityTests(InviteCase):
    def setUp(self):
        super().setUp()
        self.policy = rules.load()
        self.now = datetime.now(timezone.utc)-timedelta(seconds=1)
        environment = patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH))
        environment.start()
        self.addCleanup(environment.stop)
        society.set_paused(self.conn, self.policy, False, self.now, 'synthetic')
        self.conn.commit()

    def action(self, actor, action, key):
        result = society_life.apply_action(self.conn, self.policy, actor, 0, action, self.now,
            action_key=key, post_origin='live', limits=activity_settings.DEFAULTS)
        self.assertNotIn('error', result)
        self.conn.commit()
        return result

    def organization(self):
        return self.action('alder', {'action': 'org_found', 'name': 'Commons',
            'charter': 'Voluntary cooperation.', 'join_policy': 'open',
            'default_rule': {'quorum_pct': 10, 'threshold_pct': 50}}, 'public:org')

    def feed(self):
        response = self.client.get('/api/society/feed')
        self.assertEqual(response.status_code, 200)
        return response.json()

    def stats(self):
        response = self.client.get('/api/society/stats')
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_real_organization_and_commitment_effects_reach_feed_and_statistics(self):
        self.organization()
        commitment = self.action('birch', {'action': 'commit', 'counterparty_id': 'cedar',
            'text': 'I will prepare a public summary.', 'due_in_ticks': 4}, 'public:commit')
        self.action('birch', {'action': 'commitment_claim', 'commitment_id': commitment['id'],
            'note': 'The summary is ready.', 'evidence_refs': []}, 'public:claim')
        self.action('cedar', {'action': 'commitment_confirm', 'commitment_id': commitment['id']}, 'public:confirm')
        society.event(self.conn, self.policy, 0, 'private_test_marker', self.now,
                      'alder', private_reason='PRIVATE_AUDIT_CANARY')
        self.conn.commit()
        feed = self.feed()
        kinds = [row['kind'] for row in feed['events']]
        self.assertCountEqual(kinds, ['organization_founded', 'commitment_created',
                                     'commitment_claimed_fulfilled', 'commitment_confirmed'])
        self.assertTrue(all(row['source']['type'] == 'post' for row in feed['events']))
        self.assertNotIn('PRIVATE_AUDIT_CANARY', json.dumps(feed))
        self.assertFalse(feed['events_scope']['has_more'])
        self.assertEqual(self.stats()['events']['organization_founded'], 1)
        self.assertEqual(self.stats()['events']['commitment_confirmed'], 1)
        with patch.object(public_activity, 'EVENT_LIMIT', 2):
            # Explicit limit is tested independently of the default argument binding.
            rows, scope = public_activity.events(self.conn, 0, limit=2)
        self.assertEqual(len(rows), 2)
        self.assertTrue(scope['has_more'])
        original = self.conn.execute("SELECT post_id FROM society_institution_texts WHERE action='commit'").fetchone()['post_id']
        society_moderation.contest(self.conn, self.policy, original, self.now)
        self.assertEqual(society_moderation.apply_verdict(self.conn, self.policy, original,
            dict(codes=['REVIEW_REQUIRED'], severity='grave', evidence='Synthetic review.', by='model'), self.now), 'withheld')
        self.conn.commit()
        self.assertEqual([row['kind'] for row in self.feed()['events']], ['organization_founded'])
        self.assertEqual(self.stats()['events'], {'organization_founded': 1})

    def test_chronicle_names_the_commitment_participants_text_and_recorded_consequences(self):
        commitment=self.action('birch',{'action':'commit','counterparty_id':'cedar',
            'text':'Prepare a lantern exhibition.','due_in_ticks':2},'chronicle:commit')
        created=next(e for e in self.feed()['events'] if e['kind']=='commitment_created')
        self.assertIn('Birch and Cedar',created['headline'])
        self.assertEqual(created['summary'],'Prepare a lantern exhibition.')
        self.assertEqual({p['id'] for p in created['participants']},{'birch','cedar'})
        self.assertEqual(created['details']['due_tick'],2)
        self.assertEqual(created['importance'],'development')
        self.assertIsNone(created['consequence'])
        self.action('birch',{'action':'commitment_claim','commitment_id':commitment['id'],
            'note':'The exhibition outline is ready.','evidence_refs':[]},'chronicle:claim')
        claimed=next(e for e in self.feed()['events'] if e['kind']=='commitment_claimed_fulfilled')
        self.assertIn('not confirmation',claimed['consequence'])
        self.assertIn('outline',claimed['details']['recorded_text'])

    def test_membership_chronicle_does_not_attribute_the_charter_to_a_joining_member(self):
        org=self.organization()['id']
        self.action('birch',{'action':'org_join','org_id':org},'chronicle:join')
        event=next(e for e in self.feed()['events'] if e['kind']=='member_joined')
        self.assertEqual(event['headline'],'Birch joined Commons')
        self.assertIsNone(event['summary'])
        self.assertNotIn('recorded_text',event['details'])
        self.assertEqual(event['references'][0]['label'],'Commons')

    def test_applied_decision_links_the_actual_public_proposal_without_invented_motives(self):
        from arena import institution_governance
        org=self.organization()['id']
        proposal=self.action('alder',{'action':'org_propose','org_id':org,'kind':'resolution',
            'payload':{},'text':'Create a public lantern exhibition.','closes_in_ticks':1},'chronicle:proposal')['id']
        self.action('alder',{'action':'vote','proposal_id':proposal,'choice':'yes'},'chronicle:vote')
        self.conn.execute('UPDATE society_clock SET tick=1')
        institution_governance.close_due(self.conn,self.policy,self.now+timedelta(hours=1))
        self.conn.commit()
        event=next(e for e in self.feed()['events'] if e['kind']=='organization_decision_applied')
        self.assertEqual(event['headline'],'Commons adopted a resolution')
        self.assertEqual(event['summary'],'Create a public lantern exhibition.')
        self.assertIn({'kind':'proposal','id':proposal,'label':'Read the proposal'},event['references'])
        self.assertNotIn('because',event['consequence'])
        post=event['source']['id']
        self.conn.execute("UPDATE society_posts SET status='withheld' WHERE id=%s",(post,))
        self.conn.commit()
        self.assertNotIn('organization_decision_applied',[e['kind'] for e in self.feed()['events']])

    def test_pending_clearance_takedown_mock_and_era_filter_milestones(self):
        with patch('arena.society_moderation.initial_gate'):
            self.organization()
        source = self.conn.execute('SELECT post_id FROM society_institution_texts').fetchone()['post_id']
        self.assertEqual(self.feed()['events'], [])
        society_moderation.apply_verdict(self.conn, self.policy, source,
            dict(codes=[], severity='none', evidence='', by='model', review_status='cleared'), self.now)
        self.conn.commit()
        self.assertEqual([row['kind'] for row in self.feed()['events']], ['organization_founded'])
        self.conn.execute("UPDATE society_posts SET flagged=true WHERE id=%s", (source,))
        self.conn.commit()
        self.assertEqual(self.feed()['events'], [])
        self.assertEqual(self.stats()['events'], {})
        self.conn.execute("UPDATE society_posts SET flagged=false WHERE id=%s", (source,))
        self.conn.execute("UPDATE society_post_origins SET origin='mock' WHERE post_id=%s", (source,))
        self.conn.commit()
        self.assertEqual(self.feed()['events'], [])
        self.conn.execute("UPDATE society_post_origins SET origin='live' WHERE post_id=%s", (source,))
        self.conn.execute("UPDATE society_institution_texts SET clearance='withheld' WHERE post_id=%s", (source,))
        self.conn.commit()
        self.assertEqual(self.feed()['events'], [])
        self.conn.execute("UPDATE society_institution_texts SET clearance='cleared' WHERE post_id=%s", (source,))
        # A newer era excludes the old source even though its effect record remains.
        self.conn.execute("""INSERT INTO society_eras(id,started_tick,started_at,purpose,purpose_sha256,
            reference,approved_by) VALUES (1,0,%s,'off',%s,'synthetic','test')""",
            (self.now+timedelta(seconds=1), '0'*64))
        self.conn.commit()
        self.assertEqual(self.feed()['events'], [])
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_org_events').fetchone()['n'], 1)

    def post(self, actor, text, when, *, reply_to=None, visible=True):
        identifier = self.conn.execute("""INSERT INTO society_posts(author_id,tick,text,status,created_at,reply_to)
            VALUES (%s,0,%s,'published',%s,%s) RETURNING id""",
            (actor, text, when, reply_to)).fetchone()['id']
        if visible:
            attest_public_fixture(self.conn, identifier, when)
        return identifier

    def test_public_utc_activity_and_interactions_exclude_hidden_context_and_private_turns(self):
        yesterday = self.now.replace(hour=0, minute=0, second=0, microsecond=0)-timedelta(seconds=1)
        root = self.post('alder', 'A visible question.', yesterday)
        self.post('birch', 'A visible response.', self.now, reply_to=root)
        hidden = self.post('cedar', 'UNVERIFIED_TEXT', self.now, visible=False)
        self.post('hazel', 'An invisible orphan.', self.now, reply_to=hidden)
        self.post('hazel', 'An older contribution.', self.now-timedelta(days=40))
        for target in [root, hidden]:
            self.conn.execute("""INSERT INTO society_likes(from_kind,from_id,post_id,target_id,
                tick,day,paid,created_at) VALUES ('agent','birch',%s,%s,0,0,false,%s)""",
                (target, 'alder' if target == root else 'cedar', self.now))
        self.conn.execute("SET TIME ZONE 'Europe/Bucharest'")
        self.conn.commit()
        stats = self.stats()
        dates = {row['date']: row for row in stats['activity_by_day']}
        self.assertEqual(dates[yesterday.date().isoformat()]['post'], 1)
        today = dates[self.now.date().isoformat()]
        self.assertEqual((today['post'], today['reply'], today['like']), (0, 1, 1))
        self.assertNotIn('rest', today)
        self.assertCountEqual(stats['interactions'], [
            {'from': 'birch', 'to': 'alder', 'type': 'reply', 'count': 1},
            {'from': 'birch', 'to': 'alder', 'type': 'like', 'count': 1}])
        self.assertNotIn('UNVERIFIED_TEXT', json.dumps(stats))
        self.assertEqual(stats['activity_scope']['visibility'], 'verified-public')
        self.assertEqual(stats['activity_scope']['window_days'], 30)
        self.assertFalse(stats['activity_scope']['interactions_truncated'])
        self.conn.execute("UPDATE society_posts SET flagged=true WHERE id=%s", (root,))
        self.conn.commit()
        self.assertEqual(self.stats()['activity_by_day'], [])
        self.assertEqual(self.stats()['interactions'], [])

    def test_interaction_result_limit_is_explicit_and_no_private_aggregate_consumer_is_used(self):
        root = self.post('alder', 'A public root.', self.now)
        self.post('birch', 'One reply.', self.now, reply_to=root)
        self.post('cedar', 'Another reply.', self.now, reply_to=root)
        self.conn.commit()
        with patch.object(public_activity, 'INTERACTION_LIMIT', 1):
            stats = public_activity.statistics(self.conn)
        self.assertEqual(len(stats['interactions']), 1)
        self.assertTrue(stats['activity_scope']['interactions_truncated'])

    def test_paid_inference_suspension_and_resumption_remain_private(self):
        self.organization()
        for kind in ('paid_inference_suspended', 'paid_inference_resumed', 'paid_inference_probe'):
            society.event(self.conn, self.policy, 0, kind, self.now, None,
                reason='provider_budget', lease_id='PRIVATE_FINANCIAL_LEASE_CANARY',
                limit_source='openrouter_key_limit')
        self.conn.commit()
        self.assertEqual(self.conn.execute("""SELECT count(*) AS n FROM society_events
            WHERE kind IN ('paid_inference_suspended','paid_inference_resumed','paid_inference_probe')""").fetchone()['n'], 3)
        feed, stats = self.feed(), self.stats()
        self.assertEqual([event['kind'] for event in feed['events']], ['organization_founded'])
        self.assertEqual(stats['events'], {'organization_founded': 1})
        for private_value in ('paid_inference_suspended', 'paid_inference_resumed', 'paid_inference_probe',
                              'PRIVATE_FINANCIAL_LEASE_CANARY', 'provider_budget', 'openrouter_key_limit'):
            self.assertNotIn(private_value, json.dumps(feed))
            self.assertNotIn(private_value, json.dumps(stats))

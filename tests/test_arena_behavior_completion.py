"""Behavior preparation is factual, bounded, private and non-destructive."""
import json
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor

from arena import founder_memory, society, society_life, activity_settings, founder_batch
from tee_arena.society import prompts, decisions, rules, constitution
from tests.test_arena_external_agents import InviteCase


class BehaviorTests(InviteCase):
    def test_factual_context_deduplicates_view_without_mutating_notes(self):
        self.tick()
        for n in range(12):
            self.conn.execute('INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES (%s,1,%s,%s)',
                ('alder','The same memory' if n>=4 else f'Older distinct {n}',self.now))
        before=list(self.conn.execute('SELECT * FROM society_notes'))
        context=society_life.turn_context(self.conn,rules.load(),'alder',now=self.now)
        self.assertEqual(context['world']['now_utc'],self.now.isoformat().replace('+00:00','Z'))
        self.assertFalse(context['world']['history_complete'])
        self.assertEqual(context['you']['id'],'alder')
        self.assertEqual(context['you']['private_notes_view']['notes_total'],12)
        self.assertEqual(len(context['you']['private_notes']),5)
        self.assertNotIn('today',context)
        self.assertNotIn('relationships',context)
        self.assertEqual(before,list(self.conn.execute('SELECT * FROM society_notes')))
        system,messages=prompts.turn(dict(context,activity_settings=activity_settings.effective(self.conn,1)))
        self.assertIn('inconclusive',system)
        self.assertNotIn('observed relationship counts',prompts.TURN_FORMAT)

    def test_goal_events_are_private_agent_authored_and_idempotent(self):
        self.tick()
        original=list(self.conn.execute('SELECT * FROM society_agents ORDER BY id'))
        decision=decisions.parse_batch(json.dumps({'actions':[],'goals':['Test an idea']}))
        self.assertIsNone(founder_memory.apply(self.conn,'alder',decision,1,self.now,'request:1'))
        self.assertEqual(len(founder_memory.goals_view(self.conn,'alder')['current']),1)
        self.assertEqual(founder_memory.goals_view(self.conn,'birch')['current'],[])
        close=decisions.parse_batch(json.dumps({'actions':[],'goal_update':{'goal':'Test an idea','status':'inconclusive','reason':'Available context cannot establish the result.'}}))
        founder_memory.apply(self.conn,'alder',close,2,self.now,'request:2')
        self.assertEqual(founder_memory.goals_view(self.conn,'alder')['current'],[])
        self.assertEqual(founder_memory.goals_view(self.conn,'alder')['closed'][0]['status'],'inconclusive')
        self.assertEqual(founder_memory.goals_view(self.conn,'alder')['closed'][0]['reason'],close['goal_update']['reason'])
        self.assertIsNone(founder_memory.apply(self.conn,'alder',close,2,self.now,'request:2'))
        self.assertIsNone(founder_memory.apply(self.conn,'alder',decision,1,self.now,'request:1'))
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_goal_events').fetchone()['n'],2)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_posts').fetchone()['n'],0)
        self.assertEqual(original,list(self.conn.execute('SELECT * FROM society_agents ORDER BY id')))

    def test_note_counts_report_only_the_bounded_scan(self):
        for _ in range(105):
            self.conn.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('alder',0,'Same observation',%s)",(self.now,))
        view=founder_memory.notes_view(self.conn,'alder')
        self.assertEqual(view['notes_total'],105)
        self.assertFalse(view['counts_complete'])
        self.assertEqual(view['notes'][0]['occurrences_in_window'],100)

    def test_empty_additive_goal_migration_preserves_existing_rows(self):
        from arena import db
        self.conn.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('alder',0,'History remains',%s)",(self.now,))
        before=list(self.conn.execute('SELECT * FROM society_notes'))
        self.conn.execute('DROP TABLE society_goal_events')
        self.conn.execute("DELETE FROM arena_migrations WHERE name='0032_private_goal_events.sql'")
        db.migrate(self.conn);db.migrate(self.conn)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_goal_events').fetchone()['n'],0)
        self.assertEqual(before,list(self.conn.execute('SELECT * FROM society_notes')))

    def test_threads_time_and_visibility_are_bounded_and_factual(self):
        from tests.arena_support import attest_public_fixture
        self.tick()
        def post(author,text,parent=None):
            row=self.conn.execute('INSERT INTO society_posts(author_id,tick,text,reply_to,status,created_at) VALUES (%s,1,%s,%s,\'published\',%s) RETURNING id',
                (author,text,parent,self.now)).fetchone()
            attest_public_fixture(self.conn,row['id'],self.now)
            return row['id']
        roots=[post('birch',f'Independent thread {n}') for n in range(13)]
        for n in range(20):post('cedar',f'Active thread contribution {n}',roots[0])
        own=post('alder','Own post belongs in recent posts')
        context=society_life.turn_context(self.conn,rules.load(),'alder',now=self.now+timedelta(minutes=25))
        self.assertEqual(len(context['public_square']),12)
        self.assertTrue(all(len(r['replies'])<=2 and r['post_id']!=own for r in context['public_square']))
        self.assertEqual(context['public_square'][0]['post_id'],roots[0])
        self.assertEqual(context['public_square'][0]['posted_at'],self.now.isoformat().replace('+00:00','Z'))
        self.assertEqual(context['public_square'][0]['author_id'],'birch')
        self.assertEqual(context['world']['tick'],1)
        self.assertTrue(context['world']['now_utc'].endswith('Z'))
        self.assertIn(own,[p['post_id'] for p in context['your_recent_posts']])

    def test_goal_limit_and_unknown_closure_preserve_existing_events(self):
        self.tick()
        founder_memory.apply(self.conn,'alder',{'goals':['A','B','C']},1,self.now,'a')
        self.assertEqual(founder_memory.apply(self.conn,'alder',{'goals':['D']},1,self.now,'b'),'goal_limit')
        self.assertEqual(founder_memory.apply(self.conn,'birch',{'goal_update':{'goal':'A','status':'completed'}},1,self.now,'c'),'goal_not_active')
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_goal_events').fetchone()['n'],3)

    def test_concurrent_goal_creation_cannot_exceed_three(self):
        self.tick();self.conn.commit()
        def add(index):
            with self.connection() as conn:
                return founder_memory.apply(conn,'alder',{'goals':[f'Idea {index}']},1,self.now,f'parallel:{index}')
        with ThreadPoolExecutor(6) as pool:
            results=list(pool.map(add,range(6)))
        self.assertEqual(results.count(None),3)
        self.assertEqual(results.count('goal_limit'),3)
        self.assertEqual(len(founder_memory.goals_view(self.conn,'alder')['current']),3)

    def test_saved_batch_goal_closure_and_reflection_do_not_repeat_events(self):
        self.tick()
        self.assertTrue(society.claim_turn(self.conn,'alder',1,self.now))
        settings=activity_settings.effective(self.conn,1)
        founder_batch.save(self.conn,'alder',1,{'actions':[],'goals':['Resolve without inventing counts']},settings,0,'mock')
        self.assertEqual(founder_batch.execute(self.conn,rules.load(),'alder',1,self.now),'done')
        self.assertIsNone(founder_batch.execute(self.conn,rules.load(),'alder',1,self.now))
        decision=decisions.parse_reflection('{"keep":true,"goal_update":{"goal":"Resolve without inventing counts","status":"abandoned","reason":"I no longer choose this aim."}}')
        society_life.record_reflection(self.conn,'alder',0,1,decision,self.now)
        self.assertIsNone(society_life.record_reflection(self.conn,'alder',0,1,decision,self.now))
        self.assertEqual(len(founder_memory.goals_view(self.conn,'alder')['closed']),1)

    def test_context_deduplicates_public_text_and_preserves_deployed_configuration(self):
        from tests.arena_support import attest_public_fixture
        from arena import founder_context
        self.tick()
        root=self.conn.execute("INSERT INTO society_posts(author_id,tick,text,status,created_at) VALUES ('birch',1,'Another conversation','published',%s) RETURNING id",(self.now,)).fetchone()['id']
        own=self.conn.execute("INSERT INTO society_posts(author_id,tick,text,reply_to,status,created_at) VALUES ('alder',1,'My response',%s,'published',%s) RETURNING id",(root,self.now)).fetchone()['id']
        reply=self.conn.execute("INSERT INTO society_posts(author_id,tick,text,reply_to,status,created_at) VALUES ('cedar',1,'An incoming reply',%s,'published',%s) RETURNING id",(own,self.now)).fetchone()['id']
        for post in (root,own,reply):attest_public_fixture(self.conn,post,self.now)
        context=society_life.turn_context(self.conn,rules.load(),'alder',now=self.now)
        posts=founder_context.flatten(context['public_square'])+context['your_recent_posts']+context['recent_replies_to_you']
        self.assertEqual(len(posts),len({post['post_id'] for post in posts}))
        self.assertIn(reply,context['recent_reply_ids'])
        self.assertTrue(all('posted_at' in post for post in posts))
        self.assertTrue(all('likes' not in post for post in posts))
        self.assertNotIn('relationships',context)
        self.assertEqual(constitution.fingerprint(),'acb461c2f03a114f56f92bb7e7544902cd6da2f2c69921b3498417b54395ab89')
        reflection=society_life.reflection_context(self.conn,rules.load(),'alder',0,now=self.now)
        self.assertNotIn('your_actions',reflection['the_day'])
        self.assertNotIn('likes_received',reflection['the_day'])

    def test_reflection_facts_and_goal_updates_never_rewrite_prior_state(self):
        from psycopg import sql
        from tee_arena.society import shared_purpose
        self.tick()
        self.conn.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('alder',1,'Private original',%s)",(self.now,))
        self.conn.execute("INSERT INTO society_strategies(agent_id,version,text,tick,created_at) VALUES ('alder',1,'Original strategy',1,%s)",(self.now,))
        tables=('society_agents','society_notes','society_strategies','energy_entries','society_clock','society_eras')
        before={table:list(self.conn.execute(sql.SQL('SELECT to_jsonb(t) AS row FROM {} t ORDER BY to_jsonb(t)::text').format(sql.Identifier(table)))) for table in tables}
        context=society_life.reflection_context(self.conn,rules.load(),'alder',0,now=self.now+timedelta(minutes=1))
        self.assertEqual(context['world']['tick'],1)
        self.assertTrue(context['world']['now_utc'].endswith('Z'))
        self.assertEqual(context['you']['private_notes'],['Private original'])
        self.assertEqual(context['you']['private_strategy'],'Original strategy')
        self.assertEqual(shared_purpose.RELAUNCH_VERSION,'building-a-society-v4')
        founder_memory.apply(self.conn,'alder',{'goals':['An optional aim']},1,self.now,'private-goal')
        after={table:list(self.conn.execute(sql.SQL('SELECT to_jsonb(t) AS row FROM {} t ORDER BY to_jsonb(t)::text').format(sql.Identifier(table)))) for table in tables}
        self.assertEqual(before,after)
        self.assertEqual(founder_memory.goals_view(self.conn,'birch')['current'],[])

    def test_goal_closure_reason_is_required_private_and_replay_stable(self):
        self.tick()
        for status in ('abandoned','inconclusive'):
            goal='An optional '+status+' aim'
            founder_memory.apply(self.conn,'alder',{'goals':[goal]},1,self.now,status+':open')
            decision=decisions.parse_batch(json.dumps({'actions':[], 'goal_update':{
                'goal':goal,'status':status,'reason':'The evidence is unavailable.'}}))
            self.assertIsNone(founder_memory.apply(self.conn,'alder',decision,1,self.now,status+':close'))
            self.assertIsNone(founder_memory.apply(self.conn,'alder',decision,1,self.now,status+':close'))
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_goal_events').fetchone()['n'],4)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_posts').fetchone()['n'],0)
        self.assertEqual(founder_memory.goals_view(self.conn,'birch')['closed'],[])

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
        self.assertTrue(all('id' in r and 'liked' not in r for r in context['relationships']))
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
        close=decisions.parse_batch(json.dumps({'actions':[],'goal_update':{'goal':'Test an idea','status':'inconclusive'}}))
        founder_memory.apply(self.conn,'alder',close,2,self.now,'request:2')
        self.assertEqual(founder_memory.goals_view(self.conn,'alder')['current'],[])
        self.assertEqual(founder_memory.goals_view(self.conn,'alder')['closed'][0]['status'],'inconclusive')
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
        self.conn.execute("DELETE FROM arena_migrations WHERE name='0031_private_goal_events.sql'")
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
        decision=decisions.parse_reflection('{"keep":true,"goal_update":{"goal":"Resolve without inventing counts","status":"abandoned"}}')
        society_life.record_reflection(self.conn,'alder',0,1,decision,self.now)
        self.assertIsNone(society_life.record_reflection(self.conn,'alder',0,1,decision,self.now))
        self.assertEqual(len(founder_memory.goals_view(self.conn,'alder')['closed']),1)

    def test_v3_adoption_is_explicit_cas_audited_and_preserves_memories(self):
        from arena import founder_status
        self.conn.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('alder',0,'PRESERVED_PRIVATE_NOTE',%s)",(self.now,))
        self.conn.execute("INSERT INTO society_strategies(agent_id,version,text,tick,created_at) VALUES ('alder',1,'PRESERVED_PRIVATE_STRATEGY',0,%s)",(self.now,))
        post=self.conn.execute("INSERT INTO society_posts(author_id,tick,text,status,created_at) VALUES ('alder',0,'Historical contribution','published',%s) RETURNING id",(self.now,)).fetchone()['id']
        self.conn.execute("INSERT INTO society_likes(from_kind,from_id,post_id,target_id,tick,day,paid,created_at) VALUES ('agent','birch',%s,'alder',0,0,false,%s)",(post,self.now))
        tables=('society_notes','society_strategies','society_posts','society_likes')
        from psycopg import sql
        before={t:list(self.conn.execute(sql.SQL('SELECT to_jsonb(t) AS row FROM {} t ORDER BY to_jsonb(t)::text').format(sql.Identifier(t)))) for t in tables}
        tick=society.clock(self.conn)['tick']
        self.conn.execute("UPDATE society_agents SET public_description='CUSTOM' WHERE id='birch'")
        founder_status.change(self.conn,self.now,target_state='retired',identifier='hazel',reference='Synthetic test',approved_by='test',apply=True)
        preview=society.refresh_founders_v3(self.conn,rules.load(),self.now)
        self.assertEqual(set(preview['eligible']),{'alder','cedar'})
        self.assertFalse(preview['applied'])
        adopted=society.refresh_founders_v3(self.conn,rules.load(),self.now,apply=True)
        self.assertEqual(set(adopted['updated']),{'alder','cedar'})
        self.assertEqual(society.refresh_founders_v3(self.conn,rules.load(),self.now,apply=True)['updated'],[])
        self.assertEqual(before,{t:list(self.conn.execute(sql.SQL('SELECT to_jsonb(t) AS row FROM {} t ORDER BY to_jsonb(t)::text').format(sql.Identifier(t)))) for t in tables})
        self.assertEqual(society.clock(self.conn)['tick'],tick)
        events=list(self.conn.execute("SELECT data FROM society_events WHERE kind='founder_identity_updated'"))
        self.assertEqual(len(events),2)
        self.assertTrue(all(e['data']['from_version']=='founders-v2' and e['data']['previous_description'] for e in events))


def test_prompt_examples_and_proposal_payloads_have_parser_parity():
    assert constitution.VERSION==7
    decoder=json.JSONDecoder();cursor=0;actions=[]
    # The action-example prefix has complete objects; later payload examples are schemas.
    source=prompts.INSTITUTION_FORMAT.split('Use only visible IDs',1)[0]
    while (start:=source.find('{',cursor))>=0:
        value,cursor=decoder.raw_decode(source,start)
        actions.append(value)
    assert {r['action'] for r in actions}==set(decisions.INSTITUTION_ACTIONS)
    for action in actions:
        assert 'invalid' not in decisions.parse_batch(json.dumps({'actions':[action]}))['actions'][0]
    assert 'no query tool' in prompts.GOAL_FORMAT
    assert 'inconclusive' in prompts.GOAL_FORMAT


def prompt_actions():
    decoder=json.JSONDecoder();cursor=0;result={}
    source=prompts.INSTITUTION_FORMAT.split('Use only visible IDs',1)[0]
    while (start:=source.find('{',cursor))>=0:
        value,cursor=decoder.raw_decode(source,start)
        result[value['action']]=value
    return result


class ExecutorParityTests(InviteCase):
    def perform(self,action,actor='alder',key='parity'):
        from arena import institutions
        return institutions.apply(self.conn,rules.load(),actor,1,decisions.validate_institution(action),
                                  self.now,action_key=key,origin='mock',limits=None)


def parity_case(name):
    def run(self):
        self.tick()
        actions=prompt_actions()
        self.conn.execute("INSERT INTO society_agents(id,name,kind,born_tick,created_at) VALUES ('agent-id','Synthetic Peer','external',1,%s)",(self.now,))
        actor='alder'
        if name in ('org_join','org_leave','org_propose','vote'):
            self.perform(actions['org_found'],key='seed:org')
        if name=='org_leave':
            self.perform(actions['org_join'],actor='birch',key='seed:join');actor='birch'
        if name=='org_join':actor='birch'
        if name=='vote':
            self.perform(actions['org_propose'],key='seed:proposal')
        if name.startswith('commitment_'):
            self.perform(actions['commit'],key='seed:commit')
            if name in ('commitment_confirm','commitment_dispute'):
                self.perform(actions['commitment_claim'],key='seed:claim');actor='agent-id'
            if name=='commitment_release':actor='agent-id'
        if name=='case_entry':
            self.perform(actions['case_open'],key='seed:case')
        result=self.perform(actions[name],actor=actor)
        self.assertNotIn('error',result,(name,result))
    return run


for action in decisions.INSTITUTION_ACTIONS:
    setattr(ExecutorParityTests,'test_prompt_'+action,parity_case(action))

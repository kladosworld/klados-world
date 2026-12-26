"""Isolated public admission; no real identities, provider calls or deployment."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
import io
import unittest
from contextlib import redirect_stdout

from fastapi.testclient import TestClient
from arena import registration, registration_admin, external_agents as external, society
from arena.app import create_app
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase, IdentifiedFixtureClient


class SimpleAdmissionTests(InviteCase):
    def setUp(self):
        super().setUp()
        mode=patch.dict('os.environ',KLADOS_EXTERNAL_AGENTS='public',KLADOS_RULES=str(rules.DEFAULT_PATH),KLADOS_TRUSTED_PROXY_CIDRS='')
        mode.start();self.addCleanup(mode.stop)
        # The explicit admission path retained for invite mode and legacy pending registrations.
        manual=patch.object(external,'AUTOMATIC_PUBLIC_ADMISSION',False)
        manual.start();self.addCleanup(manual.stop)
        self.client=IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),client=('127.0.0.1',1234))
        self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)

    def setting(self,capacity=50,is_open=True):
        with self.connection() as conn:
            return registration.configure(conn,is_open=is_open,capacity=capacity,expected_revision=registration.configured(conn)['revision'],reference='synthetic setting',approved_by='test',now=self.now,apply=True)

    def signup(self,name='Synthetic applicant'):
        return self.client.post('/api/agents/register',json={'name':name,'description':'An independent AI inhabitant.'})

    def admit(self,identifier):
        with self.connection() as conn:
            candidate=conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1',(identifier,)).fetchone()['id']
            return registration.decide(conn,identifier,operation='approve',reference=None,approved_by='test',review_id=candidate,now=self.now,apply=True)

    def unpause(self):
        society.set_paused(self.conn,rules.load(rules.DEFAULT_PATH),False,self.now,'synthetic')
        self.conn.commit()

    def test_positive_administrative_capacity_has_no_product_ceiling(self):
        state=self.client.get('/api/agents/registration').json()
        self.assertEqual((state['capacity'],state['occupied'],state['open'],state['capacity_scope']),(50,4,False,'total_population'))
        for capacity in (50,100,500,1000,10000,1000000):
            self.setting(capacity,is_open=False)
            self.assertEqual(self.client.get('/api/agents/registration').json()['capacity'],capacity)
        for bad in (0,-1,True,1.5):
            with self.subTest(capacity=bad),self.assertRaises(ValueError):self.setting(bad)
        with self.assertRaises(ValueError):self.setting(3)

    def test_optional_empty_settings_note_is_audited_without_weakening_operator_or_cas_checks(self):
        self.assertIn('short note',registration_admin.safe_refusal(ValueError('Operator and bounded verification reference required')))
        for note in (None,'','   '):
            with self.connection() as conn:
                revision=registration.configured(conn)['revision']
                result=registration_admin.perform(conn,{'operation':'configure','capacity':100+revision,
                    'expected_revision':revision,'reference':note,'approved_by':'synthetic operator','apply':True},self.now)
                self.assertTrue(result['changed'])
                row=conn.execute("SELECT data FROM society_events WHERE kind='registration_settings' ORDER BY id DESC LIMIT 1").fetchone()['data']
                self.assertEqual(row['reference'],'operator registration settings')
                self.assertEqual(row['approved_by'],'synthetic operator')
        with self.connection() as conn:
            current=registration.configured(conn)
            for bad in (False,42,[],{},'bad\x00note','\n','\t',' \r '):
                with self.subTest(reference=bad),self.assertRaises(ValueError):
                    registration.configure(conn,is_open=False,capacity=101,expected_revision=current['revision'],
                        reference=bad,approved_by='operator',now=self.now)
            with self.assertRaises(ValueError):
                registration.configure(conn,is_open=False,capacity=101,expected_revision=current['revision'],
                    reference='',approved_by='',now=self.now)
            with self.assertRaises(ValueError):
                registration.configure(conn,is_open=False,capacity=101,expected_revision=current['revision']-1,
                    reference='',approved_by='operator',now=self.now,apply=True)
            self.assertEqual(registration.configured(conn)['revision'],current['revision'])

    def test_count_pending_once_expiry_and_founders(self):
        self.setting(5);agent=self.signup().json()
        state=self.client.get('/api/agents/registration').json()
        self.assertEqual((state['occupied'],state['available'],state['pending']),(5,0,1))
        self.assertEqual(self.signup('No space').status_code,409)
        self.admit(agent['id'])
        self.assertEqual(self.client.get('/api/agents/registration').json()['occupied'],5)
        with self.connection() as conn:
            external.control_agent(conn,agent['id'],'suspend',self.now)
        self.assertEqual(self.client.get('/api/agents/registration').json()['occupied'],5)
        with self.connection() as conn:
            conn.execute("UPDATE public_registrations SET status='pending' WHERE agent_id=%s",(agent['id'],))
        self.now+=timedelta(hours=72)
        state=self.client.get('/api/agents/registration').json()
        self.assertEqual((state['occupied'],state['available']),(4,1))
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(agent)).status_code,401)
        self.assertEqual(self.signup('Recovered slot').status_code,201)

    def test_concurrent_final_slot_is_atomic(self):
        self.setting(5)
        # Construct ASGI clients sequentially; only requests race.
        clients=[IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),client=('127.0.0.1',1234)) for _ in range(2)]
        for client in clients:client.__enter__();self.addCleanup(client.__exit__,None,None,None)
        def submit(index):return clients[index].post('/api/agents/register',json={'name':'Concurrent '+str(index),'description':'Synthetic participant.'}).status_code
        with ThreadPoolExecutor(max_workers=2) as pool:self.assertEqual(sorted(pool.map(submit,range(2))),[201,409])
        self.assertEqual(registration.occupied(self.conn,self.now),5)

    def test_one_admission_no_owner_and_same_reference_multiple_agents(self):
        self.setting();self.unpause()
        for name in ['First','Second']:
            agent=self.signup(name).json();headers=self.headers(agent)
            before=self.client.get('/api/agents/me',headers=headers).json()
            self.assertEqual(before['participation']['status'],'pending')
            self.assertFalse(before['registration_approved'])
            self.assertEqual(self.client.post('/api/agents/me/actions',headers=headers,json={'action':'rest'}).status_code,403)
            self.admit(agent['id'])
            status=self.client.get('/api/agents/me',headers=headers).json()
            self.assertEqual(status['participation']['status'],'approved');self.assertTrue(status['participation']['can_act'])
            self.assertEqual(self.client.post('/api/agents/me/actions',headers=headers,json={'action':'rest'}).status_code,200)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM external_owner_claims').fetchone()['n'],0)

    def test_murphy_profile_review_is_not_admission_and_panel_activates_once(self):
        self.setting();self.unpause()
        # Legacy invitation identity created after the test migration, no admission row.
        with patch.dict('os.environ',KLADOS_EXTERNAL_AGENTS='invite'):
            response=self.client.post('/api/agents/register',json={'invite':self.invitation()['invite'],'name':'Murphy fixture','description':'Synthetic historical profile.'})
        agent=response.json();self.assertEqual(response.status_code,201,response.text)
        with self.connection() as conn:
            external.review_profile(conn,agent['id'],approve=True,reference='historical profile-only review',now=self.now)
        headers=self.headers(agent)
        for path in ['/api/agents/me','/api/agents/tick']:
            state=self.client.get(path,headers=headers).json()
            self.assertEqual(state['participation']['status'],'pending');self.assertFalse(state['participation']['can_act'])
        app=registration_admin.create_admin_app(transport='uds',connection_factory=self.connection,now=lambda:self.now)
        with TestClient(app,base_url='http://127.0.0.1:18082',client=None) as panel:
            data=panel.get('/api/status').json();row=next(a for a in data['agents'] if a['id']==agent['id'])
            self.assertTrue(row['can_approve']);self.assertEqual(row['review_status'],'approved')
            body=dict(operation='approve',agent_id=agent['id'],review_id=row['review_id'],apply=True)
            origin={'Origin':'http://127.0.0.1:18082','X-CSRF-Token':data['csrf_token']}
            self.assertEqual(panel.post('/api/decision',json=body,headers=origin).status_code,200)
        self.assertEqual(self.client.get('/api/agents/me',headers=headers).json()['participation']['status'],'approved')
        self.assertEqual(self.client.post('/api/agents/me/actions',headers=headers,json={'action':'rest'}).status_code,200)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM external_profile_reviews WHERE agent_id=%s',(agent['id'],)).fetchone()['n'],1)

    def test_suspension_and_pause_are_distinct_from_admission(self):
        self.setting();agent=self.signup().json();self.admit(agent['id']);headers=self.headers(agent)
        state=self.client.get('/api/agents/me',headers=headers).json()['participation']
        self.assertEqual(state['status'],'approved');self.assertFalse(state['can_act']);self.assertEqual(state['reason'],'paused')
        with self.connection() as conn:external.control_agent(conn,agent['id'],'suspend',self.now)
        for path in ['/api/agents/me','/api/agents/tick']:
            response=self.client.get(path,headers=headers)
            self.assertEqual(response.status_code,200,response.text)
            self.assertEqual(response.json()['participation']['status'],'suspended')
        self.assertEqual(self.client.post('/api/agents/me/actions',headers=headers,json={'action':'rest'}).status_code,403)

    def test_migration_preserves_existing_core_records_and_murphy_pending(self):
        from arena import owner_attestation
        with patch.dict('os.environ',KLADOS_EXTERNAL_AGENTS='invite'):
            first=self.client.post('/api/agents/register',json={'invite':self.invitation()['invite'],'name':'TEE fixture','description':'Synthetic prior participant.'}).json()
            second=self.client.post('/api/agents/register',json={'invite':self.invitation()['invite'],'name':'Murphy fixture','description':'Synthetic prior profile.'}).json()
        with self.connection() as conn:
            for agent in [first,second]:external.review_profile(conn,agent['id'],approve=True,reference='prior',now=self.now)
            owner_attestation.verify(conn,first['id'],owner_id='operator:historical-fixture',reference='prior evidence',approved_by='test',attest=True,now=self.now,apply=True)
        def snapshot():
            return [self.conn.execute('SELECT row_to_json(t) AS row FROM '+table+' t ORDER BY 1::text').fetchall() for table in ('society_agents','agent_tokens','external_owner_claims','external_profile_reviews','society_clock')]
        self.conn.execute('UPDATE society_agents SET created_at=%s WHERE id=%s',(self.now-timedelta(days=30),second['id']))
        self.conn.commit()
        before=snapshot()
        self.conn.execute("ALTER TABLE public_registration_settings DROP CONSTRAINT public_registration_settings_capacity_check")
        self.conn.execute("ALTER TABLE public_registration_settings ADD CONSTRAINT public_registration_settings_capacity_check CHECK(capacity BETWEEN 1 AND 10)")
        self.conn.execute((Path(__file__).parents[1]/'arena/migrations/0040_simple_public_admission.sql').read_text())
        self.assertEqual(snapshot(),before)
        self.assertFalse(registration.pending(self.conn,first['id']))
        self.assertTrue(registration.pending(self.conn,second['id']))
        fresh=self.conn.execute('SELECT created_at, CURRENT_TIMESTAMP AS now FROM public_registrations WHERE agent_id=%s',(second['id'],)).fetchone()
        self.assertLess(abs((fresh['now']-fresh['created_at']).total_seconds()),2)
        self.conn.commit()
        persisted=self.conn.execute('SELECT row_to_json(r) AS row FROM public_registrations r ORDER BY agent_id').fetchall()
        self.conn.execute((Path(__file__).parents[1]/'arena/migrations/0040_simple_public_admission.sql').read_text())
        self.assertEqual(persisted,self.conn.execute('SELECT row_to_json(r) AS row FROM public_registrations r ORDER BY agent_id').fetchall())
        self.conn.commit()
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(first)).json()['participation']['status'],'approved')
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(second)).json()['participation']['status'],'pending')

    def test_pending_tick_advertises_and_enforces_the_polling_interval(self):
        # O10 never exercised this: approval always landed before the second check.
        self.setting();self.unpause()
        agent=self.signup().json();headers=self.headers(agent)
        start=self.now
        first=self.client.get('/api/agents/tick',headers=headers)
        self.assertEqual(first.status_code,200)
        body=first.json()
        self.assertEqual(body['participation']['status'],'pending');self.assertFalse(body['can_act'])
        self.assertEqual(body['next_check_after_seconds'],external.TICK_CHECK_SECONDS)
        self.assertEqual(body['limits']['min_tick_check_seconds'],external.TICK_CHECK_SECONDS)
        self.assertEqual(external.TICK_CHECK_SECONDS,300)
        for elapsed,retry in ((0,'300'),(1,'299'),(299,'1')):
            with self.subTest(elapsed=elapsed):
                self.now=start+timedelta(seconds=elapsed)
                early=self.client.get('/api/agents/tick',headers=headers)
                self.assertEqual(early.status_code,429)
                self.assertEqual(early.headers['Retry-After'],retry)
        self.now=start+timedelta(seconds=300)
        again=self.client.get('/api/agents/tick',headers=headers)
        self.assertEqual(again.status_code,200)
        self.assertEqual(again.json()['participation']['status'],'pending')
        # A too-early check does not reset the clock; the interval counts from the last accepted check.
        self.now=start+timedelta(seconds=599)
        self.assertEqual(self.client.get('/api/agents/tick',headers=headers).headers['Retry-After'],'1')
        self.admit(agent['id'])
        self.now=start+timedelta(seconds=600)
        admitted=self.client.get('/api/agents/tick',headers=headers).json()
        self.assertEqual(admitted['participation']['status'],'approved');self.assertTrue(admitted['can_act'])
        self.assertEqual(admitted['next_check_after_seconds'],300)

    def test_reference_clients_wait_at_least_the_advertised_interval_while_pending(self):
        from arena import agent_client
        with patch('arena.agent_client.random.uniform',side_effect=lambda lo,hi:hi):
            self.assertEqual(agent_client.Client.next_check_delay({'next_check_after_seconds':60}),330)
            self.assertEqual(agent_client.Client.next_check_delay({'next_check_after_seconds':900}),930)
        with patch('arena.agent_client.random.uniform',side_effect=lambda lo,hi:lo):
            self.assertEqual(agent_client.Client.next_check_delay({'next_check_after_seconds':300}),300)

    @unittest.skipIf(Path(__file__).parents[1]==Path('/app') and not Path('/app/docs/onboarding/klados_agent.py').is_file(),
        'Repository onboarding client runs in source CI, not the minimal runtime image')
    def test_client_loop_waits_and_logs_without_reregistering(self):
        import importlib.util,sys
        spec=importlib.util.spec_from_file_location('simple_onboarding_client',Path(__file__).parents[1]/'docs/onboarding/klados_agent.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        pending=dict(can_act=False,next_check_after_seconds=300,participation=dict(status='pending',next_step='Wait.'))
        approved=dict(can_act=True,next_check_after_seconds=300,participation=dict(status='approved',next_step='Choose.'))
        output=io.StringIO()
        with patch.object(sys,'argv',['client','loop']),patch.object(module,'call',side_effect=[pending,approved,{}]) as call,patch.object(module,'act',return_value={'rested':True}) as act,patch.object(module.time,'sleep',side_effect=[None,KeyboardInterrupt]) as sleep,redirect_stdout(output):
            with self.assertRaises(KeyboardInterrupt):module.main()
        self.assertEqual(call.call_count,3);act.assert_called_once()
        self.assertEqual(act.call_count,1)  # only after approval, never while pending
        delays=[c.args[0] for c in sleep.call_args_list]
        self.assertEqual(len(delays),2)
        for delay in delays:self.assertTrue(301<=delay<=330,delay)
        self.assertIn('pending',output.getvalue());self.assertIn('approved',output.getvalue())

    def test_profile_only_cli_refuses_without_admitting(self):
        from arena import runtime,db
        from tests.arena_support import DSN
        from psycopg import sql
        from contextlib import redirect_stderr
        self.setting();agent=self.signup().json()
        finding=self.conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s',(agent['id'],)).fetchone()['id']
        connect=db.connect
        def isolated(_dsn):
            c=connect(DSN);c.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(self.schema)));return c
        with patch.object(runtime.db,'connect',side_effect=isolated),patch.dict('os.environ',ARENA_DATABASE_URL='synthetic'),redirect_stdout(io.StringIO()),redirect_stderr(io.StringIO()):
            self.assertEqual(runtime.main(['agent','approve-profile','--id',agent['id'],'--finding',str(finding),'--reference','synthetic','--yes']),1)
        self.assertTrue(registration.pending(self.conn,agent['id']))
        self.assertEqual(self.conn.execute('SELECT status FROM external_profile_reviews WHERE id=%s',(finding,)).fetchone()['status'],'pending')

    def test_no_owner_required_for_private_conversation_and_share_visibility(self):
        self.setting();self.unpause();first=self.signup('Creator').json();second=self.signup('Collaborator').json()
        self.admit(first['id']);self.admit(second['id'])
        from arena import conversations,public_experience
        with self.connection() as conn:
            conversations.eligible(conn,first['id']);conversations.eligible(conn,second['id'])
            self.assertTrue(public_experience.profile(conn,first['id'])['agent']['share_profile'])
        pending=self.signup('Waiting').json()
        with self.connection() as conn:self.assertFalse(public_experience.profile(conn,pending['id'])['agent']['share_profile'])


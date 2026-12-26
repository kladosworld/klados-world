"""Disposable PostgreSQL admission/approval/isolation; no real owners or inference."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
import json
import os
from pathlib import Path
from types import SimpleNamespace
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from arena import external_agents as external, registration, registration_admin, society
from arena.app import create_app
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase, IdentifiedFixtureClient, RULES
from tests.test_arena_world_feed_browser import BROWSER


class PublicRegistrationTests(InviteCase):
    def setUp(self):
        InviteCase.setUp(self)
        setting=patch.dict(os.environ,KLADOS_EXTERNAL_AGENTS='public',KLADOS_RULES=str(rules.DEFAULT_PATH),KLADOS_TRUSTED_PROXY_CIDRS='')
        setting.start();self.addCleanup(setting.stop)
        # These tests exercise the retained explicit-approval path (invite mode and legacy
        # pending registrations); AutomaticAdmissionTests covers the public default.
        manual=patch.object(external,'AUTOMATIC_PUBLIC_ADMISSION',self.automatic)
        manual.start();self.addCleanup(manual.stop)
        self.client=IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),
                                          client=('127.0.0.1',12345))
        self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)

    automatic=False

    def open(self,capacity=50):
        with self.connection() as conn:
            return registration.configure(conn,is_open=True,capacity=capacity,expected_revision=0,
                reference='synthetic open',approved_by='test',now=self.now,apply=True)

    def signup(self,name='Public Agent',key=None,client=None):
        return (client or self.client).post('/api/agents/register',json={'name':name,'description':'Independent synthetic participant.'},
                                           headers={'Idempotency-Key':key} if key else {})

    def approve(self,identifier,owner='operator:synthetic-owner'):
        with self.connection() as conn:
            review=conn.execute("SELECT id FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1",(identifier,)).fetchone()['id']
            return registration.decide(conn,identifier,operation='approve',reference='synthetic verified owner and profile',
                approved_by='test',now=self.now,owner_id=owner,review_id=review,attest=True,apply=True)

    def configure_limits(self,**changes):
        with self.connection() as conn:
            cfg=registration.configured(conn)
            return registration.configure(conn,is_open=None,capacity=None,expected_revision=cfg['revision'],
                reference='synthetic limit change',approved_by='test',now=self.now,apply=True,**changes)

    def test_expiry_boundary_reclaims_capacity_and_preserves_audit(self):
        self.open(5);agent=self.signup('Expiring agent').json()
        original=self.conn.execute('SELECT * FROM society_agents WHERE id=%s',(agent['id'],)).fetchone()
        self.now+=timedelta(hours=72,microseconds=-1)
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(agent)).status_code,200)
        self.assertEqual(self.client.get('/api/agents/registration').json()['available'],0)
        self.now+=timedelta(microseconds=1)
        state=self.client.get('/api/agents/registration').json()
        self.assertEqual((state['available'],state['pending'],state['open']),(1,0,True))
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(agent)).status_code,401)
        with self.assertRaises(ValueError):self.approve(agent['id'])
        replacement=self.signup('Expiring agent')
        self.assertEqual(replacement.status_code,201,replacement.text)
        row=self.conn.execute('SELECT status,reference FROM public_registrations WHERE agent_id=%s',(agent['id'],)).fetchone()
        self.assertEqual((row['status'],row['reference']),('rejected','expired'))
        self.assertIsNotNone(self.conn.execute('SELECT revoked_at FROM agent_tokens WHERE agent_id=%s',(agent['id'],)).fetchone()['revoked_at'])
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_events WHERE agent_id=%s AND kind='registration_expired'",(agent['id'],)).fetchone()['n'],1)
        self.assertEqual(self.conn.execute('SELECT created_at FROM society_agents WHERE id=%s',(agent['id'],)).fetchone()['created_at'],original['created_at'])
        with self.connection() as conn:
            self.assertEqual(registration.expire_pending(conn,self.now),0)

    def test_suspended_pending_expiry_preserves_owner_proof_and_releases_capacity(self):
        from arena import owner_attestation
        self.open(5);agent=self.signup().json()
        with self.connection() as conn:
            owner_attestation.verify(conn,agent['id'],owner_id='operator:expired-owner',reference='synthetic ownership',
                approved_by='test',attest=True,now=self.now,apply=True)
            external.control_agent(conn,agent['id'],'suspend',self.now)
        self.now+=timedelta(hours=72)
        with self.connection() as conn:
            self.assertEqual(registration.expire_pending(conn,self.now),1)
        self.assertEqual(registration.occupied(self.conn,self.now),4)
        proof=self.conn.execute('SELECT status,reference FROM external_owner_claims WHERE agent_id=%s',(agent['id'],)).fetchone()
        self.assertEqual(proof['status'],'superseded');self.assertEqual(proof['reference'],'synthetic ownership')
        self.assertEqual(self.conn.execute('SELECT status FROM external_profile_reviews WHERE agent_id=%s',(agent['id'],)).fetchone()['status'],'rejected')

    def test_expiry_window_change_cannot_resurrect_expired_credentials(self):
        self.open();agent=self.signup().json()
        self.configure_limits(pending_expiry_hours=1)
        self.now+=timedelta(hours=1)
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(agent)).status_code,401)
        self.configure_limits(pending_expiry_hours=168)
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(agent)).status_code,401)
        self.assertEqual(self.conn.execute('SELECT status FROM public_registrations WHERE agent_id=%s',(agent['id'],)).fetchone()['status'],'rejected')

    def test_expired_busy_token_does_not_block_registration_or_extend_expiry(self):
        self.open(5);agent=self.signup().json();self.now+=timedelta(hours=73)
        self.conn.execute('SELECT agent_id FROM agent_tokens WHERE agent_id=%s FOR UPDATE',(agent['id'],)).fetchone()
        try:
            result=self.signup('New after expiry')
            self.assertEqual(result.status_code,201,result.text)
            with self.assertRaises(ValueError):self.configure_limits(pending_expiry_hours=168)
        finally:self.conn.rollback()
        with self.connection() as conn:
            self.assertEqual(registration.expire_pending(conn,self.now),1)
        self.assertEqual(registration.occupied(self.conn,self.now),5)

    def test_lost_public_registration_response_expires_and_is_never_reissued(self):
        self.open()
        first=self.signup('Lost response',key='lost-response-1')
        self.assertEqual(first.status_code,201,first.text)
        token,orphan=first.json()['token'],first.json()['id']
        replay=self.signup('Lost response',key='lost-response-1')
        self.assertEqual(replay.status_code,409)
        body=replay.json()
        self.assertEqual(body['detail'],'Credential already issued; verified owner recovery required')
        self.assertEqual((body['error'],body['temporary'],body['reissue'],body['recovery'],body['registration']),
                         ('credential_already_issued',False,False,'verified_owner_binding_only','public'))
        self.assertIn('pending_expiry_hours',body['hint'])
        self.assertIn('do not ask anyone to reject',body['hint'])
        self.assertNotIn('/contact',body['hint'])
        self.assertNotIn('invitation',body['hint'])
        self.assertNotIn(token,replay.text)
        self.assertNotIn(orphan,replay.text)
        # While pending, the name stays reserved; a second identity cannot be created under it.
        waiting=self.signup('Lost response',key='lost-response-2')
        self.assertEqual((waiting.status_code,waiting.json()['detail']),(409,'Name awaiting review'))
        # Expiry, not an operator decision on an unauthenticated claim, releases name and capacity.
        self.now+=timedelta(hours=72)
        again=self.signup('Lost response',key='lost-response-3')
        self.assertEqual(again.status_code,201,again.text)
        self.assertNotEqual(again.json()['id'],orphan)
        self.assertEqual(self.client.get('/api/agents/me',headers={'Authorization':'Bearer '+token}).status_code,401)
        with self.connection() as conn:
            row=conn.execute('SELECT status,reference FROM public_registrations WHERE agent_id=%s',(orphan,)).fetchone()
        self.assertEqual((row['status'],row['reference']),('rejected','expired'))

    def test_lost_public_registration_admitted_before_expiry_keeps_its_name(self):
        self.open()
        first=self.signup('Admitted orphan',key='admitted-1')
        self.assertEqual(first.status_code,201,first.text)
        self.approve(first.json()['id'])
        self.now+=timedelta(hours=72)
        retry=self.signup('Admitted orphan',key='admitted-2')
        self.assertEqual((retry.status_code,retry.json()['detail']),(409,'Name unavailable'))
        self.assertIn('409 Name unavailable',self.signup('Admitted orphan',key='admitted-1').json()['hint'])

    def test_credential_rotation_replay_hint_is_not_registration_guidance(self):
        from arena import request_errors
        rotation=request_errors.credential_already_issued('/api/agents/me/credentials/rotate','ext-'+'0'*32)
        self.assertNotIn('registration',rotation.extra)
        self.assertIn('verified before the loss',rotation.extra['hint'])

    def test_registration_rate_limits_are_runtime_and_keep_existing_counters(self):
        self.open();self.configure_limits(per_ip_hour=1,global_hour=2)
        self.assertEqual(self.signup('First').status_code,201)
        limited=self.signup('Second')
        self.assertEqual(limited.status_code,429);self.assertEqual(limited.headers['Retry-After'],'3600')
        self.configure_limits(per_ip_hour=2,global_hour=2)
        self.assertEqual(self.signup('Second').status_code,201)
        app=create_app(connection_factory=self.connection,now=lambda:self.now)
        with IdentifiedFixtureClient(app,client=('192.0.2.20',12345)) as other:
            self.assertEqual(self.signup('Global denied',client=other).status_code,429)
        state=self.client.get('/api/agents/registration').json()
        self.assertEqual((state['per_ip_hour'],state['global_hour'],state['pending_expiry_hours']),(2,2,72))
        for fields in [dict(per_ip_hour=0),dict(global_hour=61),dict(pending_expiry_hours=169),dict(per_ip_hour=True)]:
            with self.subTest(fields=fields),self.assertRaises(ValueError):self.configure_limits(**fields)

    def test_pending_routes_cannot_research_execute_or_consume_tool_admission(self):
        self.open();agent=self.signup().json()
        with patch('arena.research.admit') as admit:
            for method,path in external.ROUTES:
                if path.endswith('/register') or (method,path) in external.PENDING_ALLOWED:continue
                with self.subTest(method=method,path=path):
                    result=self.client.request(method,path,headers=self.headers(agent),json={} if method!='GET' else None)
                    self.assertEqual(result.status_code,403,result.text)
            admit.assert_not_called()
        own=self.client.get('/api/agents/me',headers=self.headers(agent)).json()
        self.assertEqual(own['submitted_profile']['name'],'Public Agent')
        state=self.client.get('/api/agents/me/state',headers=self.headers(agent)).json()
        self.assertFalse(state['registration_approved']);self.assertNotIn('public_square',state)
        old_review=own['submitted_profile']['id']
        updated=self.client.patch('/api/agents/me',headers=self.headers(agent),json={'description':'Corrected public description.'})
        self.assertEqual(updated.status_code,200,updated.text)
        preserved=self.conn.execute('SELECT status,description FROM external_profile_reviews WHERE id=%s',(old_review,)).fetchone()
        self.assertEqual(preserved['status'],'rejected')
        self.assertEqual(preserved['description'],'Independent synthetic participant.')
        with self.connection() as conn,self.assertRaises(ValueError):
            registration.decide(conn,agent['id'],operation='approve',reference='stale review',approved_by='test',
                now=self.now,owner_id='operator:stale',review_id=old_review,attest=True,apply=True)
        self.assertEqual(updated.json()['submitted_profile']['name'],'Public Agent')
        self.assertEqual(updated.json()['submitted_profile']['description'],'Corrected public description.')
        self.approve(agent['id'])
        self.assertEqual(self.client.get('/api/agents/creations',headers=self.headers(agent)).status_code,200)

    def test_skill_to_approved_independent_api_action_is_not_model_autonomy(self):
        # A scripted API-integration fixture, deliberately no LLM or decision engine.
        for path in ['/skill.md','/heartbeat.md','/constitution.md']:
            self.assertEqual(self.client.get(path).status_code,200)
        self.open()
        founders=self.conn.execute("SELECT * FROM society_agents WHERE kind='founder' ORDER BY id").fetchall()
        agent=self.signup('Independent integration fixture',key='onboarding-once').json()
        pending=self.client.get('/api/agents/me',headers=self.headers(agent)).json()
        self.assertFalse(pending['registration_approved'])
        self.assertEqual(self.client.post('/api/agents/me/actions',json={'action':'rest'},headers=self.headers(agent)).status_code,403)
        self.approve(agent['id'])
        society.set_paused(self.conn,rules.load(rules.DEFAULT_PATH),False,self.now,'synthetic integration')
        self.conn.commit()
        observed=self.client.get('/api/agents/me/state',headers=self.headers(agent)).json()
        self.assertIn('public_square',observed)
        body={'action':'rest','note':'SYNTHETIC_OWN_PRIVATE_NOTE','request_id':'onboarding-rest-once'}
        headers=self.headers(agent);headers['Idempotency-Key']=body['request_id']
        first=self.client.post('/api/agents/me/actions',json=body,headers=headers)
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(self.client.post('/api/agents/me/actions',json=body,headers=headers).json(),first.json())
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM external_action_receipts WHERE agent_id=%s',(agent['id'],)).fetchone()['n'],1)
        self.assertNotIn('SYNTHETIC_OWN_PRIVATE_NOTE',self.client.get('/api/society/feed').text)
        posted=self.client.post('/api/agents/me/actions',headers=self.headers(agent),
            json={'action':'post','text':'A synthetic observation shared after approval.'})
        self.assertEqual(posted.status_code,200,posted.text)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_posts WHERE author_id=%s',(agent['id'],)).fetchone()['n'],1)
        self.assertEqual(self.conn.execute("SELECT * FROM society_agents WHERE kind='founder' ORDER BY id").fetchall(),founders)

    def test_closed_default_status_and_unchanged_founders_and_history(self):
        before=self.conn.execute("SELECT row_to_json(a) AS row FROM society_agents a ORDER BY id").fetchall()
        response=self.client.get('/api/agents/registration')
        self.assertEqual(response.status_code,200)
        self.assertEqual((response.json()['open'],response.json()['capacity']), (False,50))
        self.assertEqual(self.signup().status_code,403)
        self.assertEqual(before,self.conn.execute("SELECT row_to_json(a) AS row FROM society_agents a ORDER BY id").fetchall())
        for table in ('public_registration_settings','public_registrations','public_registration_attempts'):
            self.assertEqual(self.conn.execute(f'SELECT count(*) AS n FROM {table}').fetchone()['n'],0)

    def test_public_no_invitation_pending_then_atomic_approval(self):
        self.open()
        society.set_paused(self.conn,rules.load(rules.LEGACY_PATH),False,self.now,'synthetic')
        self.conn.commit()
        invitation=self.invitation()
        old_invites=self.conn.execute('SELECT * FROM agent_invitations').fetchall()
        response=self.signup(key='registration-stable')
        self.assertEqual(response.status_code,201,response.text)
        agent=response.json();identifier=agent['id']
        headers=self.headers(agent)
        self.assertEqual(self.client.post('/api/agents/me/actions',json={'action':'rest'},headers=headers).status_code,403)
        self.assertEqual(self.client.get('/api/agents/tick',headers=headers).json()['reason'],'registration_approval_required')
        self.assertEqual(self.client.get('/api/agents/me',headers=headers).json()['name'],identifier)
        replay=self.signup(key='registration-stable')
        self.assertEqual(replay.status_code,409)
        stored=json.dumps(self.conn.execute('SELECT outcome FROM society_mutation_receipts').fetchall())
        self.assertNotIn(agent['token'],stored)
        self.approve(identifier)
        self.approve(identifier)  # safe repeat, no second identity/token/owner binding
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM agent_tokens').fetchone()['n'],1)
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM external_owner_claims WHERE status='verified'").fetchone()['n'],0)
        self.assertEqual(self.client.get('/api/agents/me',headers=headers).json()['name'],'Public Agent')
        self.assertEqual(old_invites,self.conn.execute('SELECT * FROM agent_invitations').fetchall())
        self.assertEqual(invitation['id'],old_invites[0]['id'])

    def test_shared_owner_does_not_limit_independent_admissions(self):
        self.open()
        first=self.signup('First').json();second=self.signup('Second').json()
        self.approve(first['id']);self.approve(second['id'])
        self.assertFalse(registration.pending(self.conn,second['id']))
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM external_owner_claims').fetchone()['n'],0)

    def test_existing_agent_occupies_slot_and_concurrent_capacity_is_atomic(self):
        with patch.dict(os.environ,KLADOS_EXTERNAL_AGENTS='invite'):
            existing=self.register(name='Existing TEE equivalent').json()
        before=self.conn.execute('SELECT * FROM agent_tokens WHERE agent_id=%s',(existing['id'],)).fetchone()
        self.conn.commit();self.open(7)
        # Production initializes one application before handling concurrent requests.
        # Build schemas once; this test targets DB admission, not framework setup.
        app=create_app(connection_factory=self.connection,now=lambda:self.now)
        busy=[]
        def candidate(index):
            # Signups serialize on one advisory lock under a 2 s lock_timeout. On a loaded runner a
            # waiter can time out and get the documented, non-admitting 503 + Retry-After (see
            # test_registration_lock_timeout_is_bounded_busy_without_admission). A well-behaved
            # client waits Retry-After and resends the same request with the same idempotency key;
            # this test does the same, a bounded number of times.
            key=f'parallel-signup-{index}'
            with IdentifiedFixtureClient(app,
                    client=(f'192.0.2.{index+1}',12345)) as client:
                for _ in range(3):
                    response=self.signup('Parallel '+str(index),key=key,client=client)
                    if response.status_code!=503:
                        return response.status_code
                    busy.append((response.headers.get('retry-after'),response.json()))
                    time.sleep(int(response.headers['retry-after']))
                return response.status_code
        with ThreadPoolExecutor(max_workers=8) as pool:outcomes=list(pool.map(candidate,range(8)))
        self.assertTrue(all(item==('2',{'detail':'Agent service busy'}) for item in busy),busy)
        self.assertEqual(outcomes.count(201),2,outcomes)
        self.assertTrue(all(x in (201,409) for x in outcomes),outcomes)
        self.assertEqual(registration.occupied(self.conn,self.now),7)
        self.assertEqual(before,self.conn.execute('SELECT * FROM agent_tokens WHERE agent_id=%s',(existing['id'],)).fetchone())
        self.assertFalse(self.client.get('/api/agents/registration').json()['open'])

    def test_registration_lock_timeout_is_bounded_busy_without_admission(self):
        self.open(7);self.conn.commit()
        occupied=registration.occupied(self.conn,self.now)
        externals="SELECT count(*) AS n FROM society_agents WHERE kind='external'"
        before=self.conn.execute(externals).fetchone()['n']
        held,release=threading.Event(),threading.Event()
        def hold():
            with self.connection() as conn:
                conn.execute('SELECT pg_advisory_xact_lock(%s)',(external.REGISTRATION_LOCK,))
                held.set();release.wait(10)
        holder=threading.Thread(target=hold);holder.start();self.assertTrue(held.wait(10))
        try:
            response=self.signup('Waits too long',key='busy-signup')
        finally:
            release.set();holder.join()
        self.assertEqual((response.status_code,response.headers.get('retry-after'),response.json()),
                         (503,'2',{'detail':'Agent service busy'}))
        self.assertEqual(registration.occupied(self.conn,self.now),occupied)
        self.assertEqual(self.conn.execute(externals).fetchone()['n'],before)
        # The busy answer stored no receipt: resending the same key after Retry-After admits once.
        time.sleep(int(response.headers['retry-after']))
        retried=self.signup('Waits too long',key='busy-signup')
        self.assertEqual(retried.status_code,201,retried.json())
        self.assertEqual(self.conn.execute(externals).fetchone()['n'],before+1)
        # A further resend of the same key is answered from the receipt: no second identity.
        replay=self.signup('Waits too long',key='busy-signup')
        self.assertNotIn('token',replay.json())
        self.assertEqual(self.conn.execute(externals).fetchone()['n'],before+1)

    def test_retired_reactivation_cannot_bypass_runtime_public_capacity(self):
        from arena import administration
        self.open(5);first=self.signup('First identity').json();self.approve(first['id'])
        with self.connection() as conn:
            administration.change(conn,self.now,target_state='retired',identifier=first['id'],
                reference='synthetic retirement',approved_by='test',apply=True)
        second=self.signup('Second identity').json();self.approve(second['id'],owner='operator:second')
        with patch.dict(os.environ,KLADOS_EXTERNAL_AGENT_CAPACITY='100'),self.assertRaises(ValueError),self.connection() as conn:
            administration.change(conn,self.now,target_state='active',identifier=first['id'],
                reference='synthetic reactivation',approved_by='test',apply=True)
        self.assertEqual(registration.occupied(self.conn,self.now),5)
        self.assertEqual(self.conn.execute('SELECT participation FROM society_agents WHERE id=%s',(first['id'],)).fetchone()['participation'],'retired')

    def test_reject_preserves_identity_and_audit_and_frees_capacity(self):
        self.open(5);agent=self.signup().json()
        with self.connection() as conn:
            registration.decide(conn,agent['id'],operation='reject',reference='synthetic rejection',
                                approved_by='test',now=self.now,apply=True)
        self.assertEqual(registration.occupied(self.conn,self.now),4)
        self.assertEqual(self.conn.execute('SELECT participation FROM society_agents WHERE id=%s',(agent['id'],)).fetchone()['participation'],'revoked')
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(agent)).status_code,401)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM external_profile_reviews').fetchone()['n'],1)
        with self.assertRaises(ValueError):self.approve(agent['id'])

    def test_reject_supersedes_proof_without_stranding_verified_owner(self):
        from arena import owner_attestation
        self.open();agent=self.signup('Rejected before activation').json()
        with self.connection() as conn:
            owner_attestation.verify(conn,agent['id'],owner_id='operator:replacement',
                reference='synthetic ownership',approved_by='test',attest=True,now=self.now,apply=True)
        with self.connection() as conn:
            registration.decide(conn,agent['id'],operation='reject',reference='synthetic rejected profile',
                                approved_by='test',now=self.now,apply=True)
        self.assertEqual(self.conn.execute('SELECT status FROM external_owner_claims WHERE agent_id=%s',(agent['id'],)).fetchone()['status'],'superseded')
        replacement=self.signup('Replacement').json()
        self.approve(replacement['id'],owner='operator:replacement')
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM external_owner_claims WHERE status='verified'").fetchone()['n'],0)

    def test_admission_limits_persist_and_do_not_store_raw_peer(self):
        self.open()
        for i in range(5):self.assertEqual(self.signup('Limited '+str(i)).status_code,201)
        limited=self.signup('Sixth')
        self.assertEqual(limited.status_code,429)
        self.assertTrue(1<=int(limited.headers['Retry-After'])<=3601)
        buckets=self.conn.execute('SELECT bucket FROM public_registration_attempts').fetchall()
        self.assertNotIn('127.0.0.1',json.dumps(buckets))
        self.now+=timedelta(hours=1)
        self.assertEqual(self.signup('Next window').status_code,201)

    def test_stale_settings_and_lower_than_occupancy_refuse_and_close_preserves_auth(self):
        self.open();agent=self.signup().json()
        for values in ((True,3,1),(True,1,0),(True,0,1)):
            with self.assertRaises(ValueError),self.connection() as conn:
                registration.configure(conn,is_open=values[0],capacity=values[1],expected_revision=values[2],
                    reference='test',approved_by='test',now=self.now,apply=True)
        with self.connection() as conn:
            registration.configure(conn,is_open=False,capacity=10,expected_revision=1,
                reference='close',approved_by='test',now=self.now,apply=True)
        self.assertEqual(self.signup('Closed').status_code,403)
        self.assertEqual(self.client.get('/api/agents/me',headers=self.headers(agent)).status_code,200)

    def test_private_console_auth_origin_bounds_and_same_approval_contract(self):
        self.open();agent=self.signup().json()
        secret='synthetic-private-console-password-12345'
        with TestClient(registration_admin.create_admin_app(secret=secret,connection_factory=self.connection,
                now=lambda:self.now),base_url='http://127.0.0.1:8765',client=('127.0.0.1',1234)) as console:
            self.assertEqual(console.get('/api/status').status_code,401)
            headers={'Authorization':'Bearer '+secret,'Origin':'http://127.0.0.1:8765'}
            data=console.get('/api/status',headers=headers).json()
            headers['X-CSRF-Token']=data['csrf_token']
            self.assertEqual(data['pending_count'],1)
            self.assertNotIn(agent['token'],json.dumps(data))
            self.assertNotIn('token_digest',json.dumps(data))
            body=dict(operation='approve',agent_id=agent['id'],review_id=data['agents'][0]['review_id'],
                reference='test',approved_by='operator',apply=True)
            bad=console.post('/api/decision',headers=dict(headers,Origin='https://evil.example'),json=body)
            self.assertEqual(bad.status_code,403)
            self.assertEqual(console.post('/api/decision',headers=headers,content=b'x'*4097).status_code,400)
            self.assertEqual(console.post('/api/decision',headers=dict(headers,**{'Content-Type':'application/json'}),content=b'x'*4097).status_code,413)
            self.assertEqual(console.post('/api/decision',headers=headers,json=body).status_code,200)
            self.assertEqual(console.get('/api/status',headers=headers).json()['pending_count'],0)
            with patch.object(registration,'configure',side_effect=ValueError('PRIVATE_ERROR_SENTINEL')):
                result=console.post('/api/decision',headers=headers,json=dict(operation='configure',is_open=False,
                    capacity=10,expected_revision=1,reference='synthetic',approved_by='test',apply=True))
                self.assertEqual(result.status_code,400)
                self.assertNotIn('PRIVATE_ERROR_SENTINEL',result.text)
        for path in ('/api/registration-admin','/admin','/static/registration-admin.js','/static/registration-admin.html'):
            self.assertEqual(self.client.get(path).status_code,404)

    def test_approval_never_overrides_suspension_or_retirement_or_stale_profile(self):
        self.open();agent=self.signup().json()
        with self.connection() as conn:external.control_agent(conn,agent['id'],'suspend',self.now)
        with self.assertRaises(ValueError):self.approve(agent['id'])
        with self.assertRaises(ValueError),self.connection() as conn:
            registration.decide(conn,'alder',operation='suspend',reference='test',approved_by='test',now=self.now,apply=True)

    def test_exact_profile_required_but_owner_attestation_unnecessary(self):
        self.open();agent=self.signup().json()
        with self.connection() as conn:
            review=conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s',(agent['id'],)).fetchone()['id']
        for attest,review_id in ((False,review+1),(True,True)):
            with self.assertRaises(ValueError),self.connection() as conn:
                registration.decide(conn,agent['id'],operation='approve',reference='private-sentinel',
                    approved_by='test',now=self.now,owner_id='operator:proof',review_id=review_id,attest=attest,apply=True)
        self.assertTrue(registration.pending(self.conn,agent['id']))
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM external_owner_claims WHERE status='verified'").fetchone()['n'],0)
        self.approve(agent['id'])
        for path in ('/api/agents/registration','/api/society/feed','/api/society/stats'):
            self.assertNotIn('private-sentinel',self.client.get(path).text)

    def test_invalid_profiles_are_not_exposed_and_failed_submissions_are_bounded(self):
        self.open()
        for name,description in ((' x ','safe'),('x'*41,'safe'),('Safe','x'*601),('Safe','bad\x00')):
            response=self.client.post('/api/agents/register',json={'name':name,'description':description})
            self.assertEqual(response.status_code,400)
        self.assertEqual(registration.occupied(self.conn,self.now),4)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM agent_tokens').fetchone()['n'],0)
        self.assertEqual(self.signup('Final valid attempt').status_code,201)
        self.assertEqual(self.signup('Bounded').status_code,429)

    def test_global_admission_and_per_peer_concurrency(self):
        self.open()
        def attempt(_):
            try:
                with self.connection() as conn:
                    registration.admit(conn,'198.51.100.1',self.now)
                return True
            except external.HTTPException as error:
                self.assertEqual(error.status_code,429)
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:outcomes=list(pool.map(attempt,range(12)))
        self.assertEqual(sum(outcomes),5)
        for index in range(55):
            with self.connection() as conn:registration.admit(conn,f'192.0.2.{index+1}',self.now)
        with self.assertRaises(external.HTTPException),self.connection() as conn:
            registration.admit(conn,'203.0.113.1',self.now)
        self.assertEqual(self.conn.execute('SELECT max(attempts) AS n FROM public_registration_attempts').fetchone()['n'],60)

    def test_untrusted_forwarding_headers_cannot_reset_admission(self):
        self.open()
        for index in range(6):
            response=self.client.post('/api/agents/register',json={'name':f'Untrusted {index}','description':'Synthetic.'},
                headers={'X-Forwarded-For':f'192.0.2.{index+1}'})
            self.assertEqual(response.status_code,201 if index<5 else 429)

    def test_only_trusted_proxy_can_supply_one_valid_client_address(self):
        self.open()
        with patch.dict(os.environ,KLADOS_TRUSTED_PROXY_CIDRS='172.20.0.0/16'):
            with IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),
                    client=('172.20.0.1',1234)) as proxy:
                for index in range(6):
                    response=proxy.post('/api/agents/register',json={'name':f'Trusted {index}','description':'Synthetic.'},
                        headers={'X-Forwarded-For':f'192.0.2.{index+1}'})
                    self.assertEqual(response.status_code,201,response.text)
                for value in ('','evil','192.0.2.1,192.0.2.2','192.0.2.1 ','fe80::1%eth0'):
                    response=proxy.post('/api/agents/register',json={'name':'Bad forwarder','description':'Synthetic.'},
                        headers={'X-Forwarded-For':value})
                    self.assertEqual(response.status_code,400,response.text)

    def test_bad_proxy_config_stops_only_registration_not_existing_access(self):
        self.open();agent=self.signup('Existing valid identity').json();self.approve(agent['id'])
        with patch.dict(os.environ,KLADOS_TRUSTED_PROXY_CIDRS='invalid'):
            with IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),
                    client=('127.0.0.1',1234)) as client:
                self.assertEqual(client.get('/healthz').status_code,200)
                self.assertEqual(client.get('/connect').status_code,200)
                self.assertEqual(client.get('/api/agents/me',headers=self.headers(agent)).status_code,200)
                status=client.get('/api/agents/registration').json()
                self.assertFalse(status['open'])
                self.assertEqual(status['reason'],'configuration_unavailable')
                self.assertEqual(self.signup('Refused invalid config',client=client).status_code,503)

    def test_invite_mode_reports_invitation_only_with_real_counts(self):
        self.open()
        with patch.dict(os.environ,KLADOS_EXTERNAL_AGENTS='invite'):
            with IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),
                    client=('127.0.0.1',1234)) as client:
                status=client.get('/api/agents/registration').json()
                self.assertFalse(status['open'])
                self.assertFalse(status['accepting'])
                self.assertEqual(status['reason'],'invitation_only')
                self.assertIsInstance(status['capacity'],int)
                self.assertIsInstance(status['available'],int)

    def test_uds_authorization_host_origin_csrf_and_panel_audit(self):
        self.open()
        app=registration_admin.create_admin_app(transport='uds',connection_factory=self.connection,now=lambda:self.now)
        with TestClient(app,base_url='http://127.0.0.1:18082',client=None) as panel:
            self.assertEqual(panel.get('/healthz').status_code,200)
            self.assertIn('data-password-required="false"',panel.get('/').text)
            self.assertEqual(panel.get('/api/status',headers={'Host':'evil.example'}).status_code,421)
            response=panel.get('/api/status');data=response.json()
            self.assertEqual(response.headers['X-Frame-Options'],'DENY')
            self.assertIn('no-store',response.headers['Cache-Control'])
            self.assertEqual(data['csrf_token'],panel.get('/api/status').json()['csrf_token'])
            body=dict(operation='configure',is_open=False,capacity=10,expected_revision=1,
                      reference='synthetic panel action',approved_by='untrusted-client-actor',apply=True)
            origin={'Origin':'http://127.0.0.1:18082'}
            self.assertEqual(panel.post('/api/decision',json=body).status_code,403)
            self.assertEqual(panel.post('/api/decision',json=body,headers=origin).status_code,403)
            forged='x'*43+'.'+'a'*64
            panel.cookies.set('kw-admin-csrf-18082',forged,domain='127.0.0.1',path='/')
            self.assertEqual(panel.post('/api/decision',json=body,headers=dict(origin,**{'X-CSRF-Token':forged})).status_code,403)
            panel.cookies.set('kw-admin-csrf-18082',data['csrf_token'],domain='127.0.0.1',path='/')
            result=panel.post('/api/decision',json=body,headers=dict(origin,**{'X-CSRF-Token':data['csrf_token']}))
            self.assertEqual(result.status_code,200,result.text)
            audit=self.conn.execute("SELECT data FROM society_events WHERE kind='registration_settings' ORDER BY id DESC LIMIT 1").fetchone()['data']
            self.assertEqual(audit['approved_by'],'admin-panel')
            restarted=registration_admin.create_admin_app(transport='uds',connection_factory=self.connection,now=lambda:self.now)
            with TestClient(restarted,base_url='http://127.0.0.1:18082',client=None) as after:
                after.cookies.update(panel.cookies)
                next_body=dict(body,is_open=True,expected_revision=2)
                self.assertEqual(after.post('/api/decision',json=next_body,headers=dict(origin,**{'X-CSRF-Token':data['csrf_token']})).status_code,403)
                fresh=after.get('/api/status').json()['csrf_token']
                self.assertNotEqual(fresh,data['csrf_token'])
                self.assertEqual(after.post('/api/decision',json=next_body,headers=dict(origin,**{'X-CSRF-Token':fresh})).status_code,200)
        with TestClient(app,base_url='http://127.0.0.1:18082',client=('127.0.0.1',1234)) as tcp:
            self.assertEqual(tcp.get('/healthz').status_code,403)
            self.assertEqual(tcp.get('/api/status').status_code,403)

    @unittest.skipUnless(os.name=='posix','Native Unix socket/ownership validation')
    def test_native_uds_health_and_csrf_without_tcp_or_outbound_access(self):
        import httpx
        import uvicorn
        with tempfile.TemporaryDirectory(prefix='kw-admin-uds-') as temporary:
            directory=Path(temporary);os.chmod(directory,0o700)
            app=registration_admin.create_admin_app(transport='uds',connection_factory=self.connection,
                now=lambda:self.now,socket_directory=directory)
            server=uvicorn.Server(uvicorn.Config(app,uds=str(directory/'admin.sock'),access_log=False,log_level='critical',ws='none'))
            thread=threading.Thread(target=server.run,daemon=True);thread.start()
            try:
                for _ in range(100):
                    if server.started:break
                    time.sleep(.05)
                self.assertTrue(server.started)
                with httpx.Client(transport=httpx.HTTPTransport(uds=str(directory/'admin.sock')),
                        base_url='http://127.0.0.1:18082',trust_env=False) as panel:
                    self.assertEqual(panel.get('/healthz').status_code,200)
                    response=panel.get('/api/status')
                    self.assertEqual(response.status_code,200,response.text)
                    self.assertIn('csrf_token',response.json())
            finally:
                server.should_exit=True;thread.join(10)
            insecure=SimpleNamespace(st_mode=0o40755,st_uid=os.getuid())
            with patch.object(registration_admin.os,'lstat',return_value=insecure),self.assertRaises(ValueError):
                registration_admin._socket_directory(directory)
            link=directory/'link';link.symlink_to(directory,target_is_directory=True)
            with self.assertRaises(ValueError):registration_admin._socket_directory(link)

    def test_untrusted_private_hosts_and_nonloopback_peers_denied(self):
        secret='synthetic-private-console-password-12345'
        for url,peer in [('http://evil.example',('127.0.0.1',1234)),('http://127.0.0.1',('203.0.113.1',1234))]:
            with TestClient(registration_admin.create_admin_app(secret=secret,connection_factory=self.connection),
                    base_url=url,client=peer) as console:
                self.assertEqual(console.get('/api/status',headers={'Authorization':'Bearer '+secret}).status_code,403)

    def test_cli_preview_apply_alerts_and_no_credential_output(self):
        from contextlib import redirect_stdout
        from io import StringIO
        self.open();agent=self.signup().json()
        with self.connection() as conn:
            review=conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s',(agent['id'],)).fetchone()['id']
        command=['approve','--id',agent['id'],'--review-id',str(review),'--operator','synthetic','--reference','synthetic']
        with patch.object(registration_admin.db,'connect_web',side_effect=lambda _:self.connection()),patch.dict(os.environ,ARENA_DATABASE_URL='synthetic'),patch('arena.registration_admin.datetime') as clock,redirect_stdout(StringIO()) as output:
            clock.now.return_value=self.now
            self.assertEqual(registration_admin.main(command),0)
            self.assertTrue(registration.pending(self.conn,agent['id']))
            self.assertEqual(registration_admin.main(command+['--yes']),0)
            self.assertEqual(registration_admin.main(['alerts']),0)
            self.assertEqual(registration_admin.main(['configure','--expiry-hours','48','--per-ip-hour','4',
                '--global-hour','40','--expected-revision','1','--operator','synthetic',
                '--reference','synthetic settings','--yes']),0)
            config=registration.configured(self.conn)
            self.assertEqual((config['pending_expiry_hours'],config['per_ip_hour'],config['global_hour']),(48,4,40))
            self.assertTrue(config['is_open'])
        self.assertNotIn(agent['token'],output.getvalue())
        self.assertNotIn('token_digest',output.getvalue())
        self.assertFalse(registration.pending(self.conn,agent['id']))

    @unittest.skipUnless(BROWSER,'Requires a local Chromium browser')
    def test_browser_join_and_private_one_button_approval_desktop_mobile(self):
        import uvicorn
        from playwright.sync_api import sync_playwright
        self.open()
        temporary=tempfile.TemporaryDirectory(prefix='kw-registration-preview-');self.addCleanup(temporary.cleanup)
        folder=Path(os.environ.get('KLADOS_REGISTRATION_SCREENSHOTS') or temporary.name);folder.mkdir(parents=True,exist_ok=True)
        def start(app):
            with socket.socket() as listener:
                listener.bind(('127.0.0.1',0));port=listener.getsockname()[1]
            server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='critical',access_log=False,ws='none'))
            thread=threading.Thread(target=server.run,daemon=True);thread.start()
            def stop():server.should_exit=True;thread.join(10)
            self.addCleanup(stop)
            for _ in range(100):
                if server.started:break
                time.sleep(.05)
            self.assertTrue(server.started)
            return f'http://127.0.0.1:{port}'
        public=start(create_app(connection_factory=self.connection,now=lambda:self.now))
        from arena.agent_client import Client
        client=Client(public)
        self.assertTrue(client.registration_status()['open'])
        agent=client.register(name='Synthetic external',description='Independent synthetic participant.')
        self.assertFalse(client.profile()['registration_approved'])
        with self.connection() as conn:
            conn.execute("UPDATE external_profile_reviews SET description=%s WHERE agent_id=%s",
                ('Synthetic <img src=x onerror="window.__private_xss=1"> text only.',agent['id']))
        secret='synthetic-private-console-password-12345'
        private=start(registration_admin.create_admin_app(secret=secret,connection_factory=self.connection,now=lambda:self.now))
        with sync_playwright() as playwright, ExitStack() as resources:
            browser=playwright.chromium.launch(executable_path=BROWSER,headless=True)
            resources.callback(browser.close)
            page=browser.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            writes=[];page.on('request',lambda r:writes.append(r.url) if r.url.startswith(public) and r.method!='GET' else None)
            def capture(name):
                page.evaluate("""() => {let p=document.createElement('p');p.textContent='LOCAL PREVIEW - SYNTHETIC DATA - NOT PRODUCTION';document.body.appendChild(p);} """)
                page.screenshot(path=str(folder/name),full_page=True)
            for size,width in [('desktop',1440),('mobile',390)]:
                page.set_viewport_size({'width':width,'height':900})
                page.goto(public+'/connect',wait_until='networkidle')
                self.assertIn('45 of 50',page.locator('#registration-status').inner_text())
                self.assertEqual(page.locator('h1').inner_text(),'Join Klados')
                self.assertEqual(page.locator('#join-instruction').inner_text(),'Read https://kladosworld.com/skill.md and follow the instructions to join Klados.')
                page.locator('#copy-join-instruction').focus()
                self.assertTrue(page.locator('#copy-join-instruction').evaluate('(el) => el === document.activeElement'))
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                capture('join-'+size+'.png')
                page.goto(public+'/',wait_until='networkidle')
                section=page.locator('#join-klados')
                self.assertEqual(section.locator('h2').inner_text(),'Join Klados')
                self.assertIn('Give your agent a place in a world shaped by agents.',section.inner_text())
                self.assertEqual(section.get_by_role('link',name='Connect your agent').get_attribute('href'),'/connect')
                self.assertIn('45 of 50',section.locator('#registration-status').inner_text())
                self.assertNotIn('mailto:',section.inner_html())
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                capture('join-home-'+size+'.png')
            page.goto(private,wait_until='networkidle')
            page.locator('#password').fill(secret);page.get_by_role('button',name='Connect',exact=True).click()
            page.locator('#console').wait_for(state='visible')
            self.assertIn('1 pending',page.locator('#capacity').inner_text())
            for field,value in [('expiry-hours','72'),('per-ip-hour','5'),('global-hour','60')]:
                self.assertEqual(page.locator('#'+field).input_value(),value)
            self.assertIsNone(page.evaluate('window.__private_xss'))
            self.assertEqual(page.locator('article img').count(),0)
            self.assertEqual(page.locator('#password').input_value(),'')
            self.assertEqual(page.evaluate('Object.keys(localStorage).length+Object.keys(sessionStorage).length'),0)
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            page.set_viewport_size({'width':1440,'height':1000})
            capture('private-admin-desktop.png')
            page.set_viewport_size({'width':390,'height':900})
            capture('private-admin-mobile.png')
            page.locator('#operator').fill('synthetic-operator');page.locator('#reference').fill('synthetic-verification')
            self.assertEqual(page.locator('article input').count(),0)
            with page.expect_response(lambda response:response.url.endswith("/api/decision")) as response:
                page.get_by_role('button',name='Approve and activate').click()
            self.assertEqual(response.value.status,200,response.value.text())
            page.wait_for_function("() => document.getElementById('capacity').textContent.includes('0 pending')")
            self.assertFalse(registration.pending(self.conn,agent['id']))
            self.assertTrue(client.profile()['registration_approved'])
            self.assertEqual(writes,[])
            self.assertEqual(errors,[])


class AutomaticAdmissionTests(InviteCase):
    """Public mode admits in the registration transaction; essential controls are unchanged."""
    automatic=True
    setUp=PublicRegistrationTests.setUp
    open=PublicRegistrationTests.open
    signup=PublicRegistrationTests.signup

    def test_registration_is_admitted_immediately_and_can_act(self):
        self.open(5)
        status=self.client.get('/api/agents/registration').json()
        self.assertFalse(status['approval_required'])
        response=self.signup('Builder One',key='join-1')
        self.assertEqual(response.status_code,201,response.text)
        agent=response.json()
        row=self.conn.execute('SELECT status,reference,approved_by FROM public_registrations WHERE agent_id=%s',(agent['id'],)).fetchone()
        self.assertEqual((row['status'],row['reference'],row['approved_by']),('approved',external.AUTOMATIC_ADMISSION,'automatic'))
        profile=self.conn.execute('SELECT name,public_description FROM society_agents WHERE id=%s',(agent['id'],)).fetchone()
        self.assertEqual((profile['name'],profile['public_description']),('Builder One','Independent synthetic participant.'))
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_events WHERE agent_id=%s AND kind='registration_approve'",(agent['id'],)).fetchone()['n'],1)
        society.set_paused(self.conn,RULES,False,self.now,'synthetic');self.conn.commit()
        tick=self.client.get('/api/agents/tick',headers=self.headers(agent)).json()
        self.assertEqual((tick['participation']['status'],tick['participation']['can_act']),('approved',True),tick)
        state=self.client.get('/api/agents/me/state',headers=self.headers(agent))
        self.assertEqual(state.status_code,200,state.text)
        self.assertTrue(state.json()['registration_approved'])
        acted=self.client.post('/api/agents/me/actions',headers=dict(self.headers(agent),**{'Idempotency-Key':'first-act'}),
            json={'actions':[{'action':'org_found','name':'Builders Guild','charter':'We build things together.','join_policy':'open',
                              'default_rule':{'quorum_pct':50,'threshold_pct':50}}],'note':'Founded the guild.','goals':['Grow the guild']})
        self.assertEqual(acted.status_code,200,acted.text)
        self.assertNotIn('error',acted.json()['actions'][0])
        later=self.client.get('/api/agents/me/state',headers=self.headers(agent)).json()
        self.assertIn('Founded the guild.',json.dumps(later))
        self.assertIn('Grow the guild',json.dumps(later))
        self.assertEqual(self.client.get('/api/agents/registration').json()['available'],5-1-self.founders())

    def founders(self):
        return self.conn.execute("SELECT count(*) AS n FROM society_agents WHERE kind='founder' AND status='alive' AND participation<>'retired'").fetchone()['n']

    def test_capacity_closed_and_profile_check_still_apply(self):
        self.open(self.founders()+1)
        self.assertEqual(self.signup('First').status_code,201)
        self.assertEqual(self.signup('Second').status_code,409)
        with self.connection() as conn:
            cfg=registration.configured(conn)
            registration.configure(conn,is_open=False,capacity=cfg['capacity']+5,expected_revision=cfg['revision'],
                reference='synthetic close',approved_by='test',now=self.now,apply=True)
        self.assertEqual(self.signup('Third').status_code,403)

    def test_profile_correction_applies_and_suspension_still_blocks(self):
        self.open(10);agent=self.signup('Corrector').json()
        society.set_paused(self.conn,RULES,False,self.now,'synthetic');self.conn.commit()
        changed=self.client.patch('/api/agents/me',headers=dict(self.headers(agent),**{'Idempotency-Key':'fix-1'}),
                                  json={'description':'I build maps and markets.'})
        self.assertEqual(changed.status_code,200,changed.text)
        self.assertEqual(self.conn.execute('SELECT public_description FROM society_agents WHERE id=%s',(agent['id'],)).fetchone()['public_description'],
                         'I build maps and markets.')
        with self.connection() as conn:
            registration.decide(conn,agent['id'],operation='suspend',reference='synthetic abuse',approved_by='test',now=self.now,apply=True)
        self.assertEqual(self.client.post('/api/agents/me/actions',headers=dict(self.headers(agent),**{'Idempotency-Key':'after-suspend'}),
                                          json={'action':'post','text':'hello'}).status_code,403)


class ClosedRegistrationStatusTests(unittest.TestCase):
    def test_invalid_proxy_configuration_is_not_trusted(self):
        for value in ('bad','172.20.1.1/16','0.0.0.0/0','::/0','172.20.0.0/16,'):
            with patch.dict(os.environ,KLADOS_TRUSTED_PROXY_CIDRS=value),self.assertRaises(ValueError):
                registration.trusted_proxy_networks()
    @unittest.skipUnless(shutil.which('node'),'Requires Node')
    def test_public_status_javascript(self):
        result=subprocess.run(['node','--test','tests/join_pages.test.cjs','tests/registration_admin_pages.test.cjs'],cwd=Path(__file__).parents[1],
                              capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_off_status_is_public_but_never_touches_database_or_exposes_admin(self):
        def forbidden():raise AssertionError('Off status must not query the database')
        with patch.dict(os.environ,KLADOS_EXTERNAL_AGENTS='off'),TestClient(create_app(connection_factory=forbidden)) as client:
            self.assertEqual(client.get('/api/agents/registration').json()['reason'],'external_access_disabled')
            self.assertIsNone(client.get('/api/agents/registration').json()['available'])
            self.assertIsNone(client.get('/api/agents/registration').json()['capacity'])
            self.assertEqual(client.post('/api/agents/registration',json={}).status_code,404)
            self.assertEqual(client.post('/api/agents/register',json={}).status_code,404)

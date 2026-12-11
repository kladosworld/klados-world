"""Disposable PostgreSQL admission/approval/isolation; no real owners or inference."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
import json
import os
from pathlib import Path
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
from tests.test_arena_external_agents import InviteCase, IdentifiedFixtureClient
from tests.test_arena_world_feed_browser import BROWSER


class PublicRegistrationTests(InviteCase):
    def setUp(self):
        super().setUp()
        setting=patch.dict(os.environ,KLADOS_EXTERNAL_AGENTS='public',KLADOS_RULES=str(rules.DEFAULT_PATH))
        setting.start();self.addCleanup(setting.stop)
        self.client=IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),
                                          client=('127.0.0.1',12345))
        self.client.__enter__();self.addCleanup(self.client.__exit__,None,None,None)

    def open(self,capacity=10):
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

    def test_closed_default_status_and_unchanged_founders_and_history(self):
        before=self.conn.execute("SELECT row_to_json(a) AS row FROM society_agents a ORDER BY id").fetchall()
        response=self.client.get('/api/agents/registration')
        self.assertEqual(response.status_code,200)
        self.assertEqual((response.json()['open'],response.json()['capacity']), (False,10))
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
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM external_owner_claims WHERE status='verified'").fetchone()['n'],1)
        self.assertEqual(self.client.get('/api/agents/me',headers=headers).json()['name'],'Public Agent')
        self.assertEqual(old_invites,self.conn.execute('SELECT * FROM agent_invitations').fetchall())
        self.assertEqual(invitation['id'],old_invites[0]['id'])

    def test_duplicate_owner_rolls_back_profile_and_approval(self):
        self.open()
        first=self.signup('First').json();second=self.signup('Second').json()
        self.approve(first['id'])
        with self.assertRaises(ValueError):self.approve(second['id'])
        self.assertEqual(self.conn.execute('SELECT name FROM society_agents WHERE id=%s',(second['id'],)).fetchone()['name'],second['id'])
        self.assertTrue(registration.pending(self.conn,second['id']))
        self.assertEqual(self.conn.execute("SELECT status FROM external_profile_reviews WHERE agent_id=%s",(second['id'],)).fetchone()['status'],'pending')

    def test_existing_agent_occupies_slot_and_concurrent_capacity_is_atomic(self):
        with patch.dict(os.environ,KLADOS_EXTERNAL_AGENTS='invite'):
            existing=self.register(name='Existing TEE equivalent').json()
        before=self.conn.execute('SELECT * FROM agent_tokens WHERE agent_id=%s',(existing['id'],)).fetchone()
        self.conn.commit();self.open(3)
        def candidate(index):
            with IdentifiedFixtureClient(create_app(connection_factory=self.connection,now=lambda:self.now),
                    client=(f'192.0.2.{index+1}',12345)) as client:
                return self.signup('Parallel '+str(index),client=client).status_code
        with ThreadPoolExecutor(max_workers=8) as pool:outcomes=list(pool.map(candidate,range(8)))
        self.assertEqual(outcomes.count(201),2,outcomes)
        self.assertTrue(all(x in (201,409) for x in outcomes),outcomes)
        self.assertEqual(registration.occupied(self.conn),3)
        self.assertEqual(before,self.conn.execute('SELECT * FROM agent_tokens WHERE agent_id=%s',(existing['id'],)).fetchone())
        self.assertFalse(self.client.get('/api/agents/registration').json()['open'])

    def test_retired_reactivation_cannot_bypass_runtime_public_capacity(self):
        from arena import administration
        self.open(1);first=self.signup('First identity').json();self.approve(first['id'])
        with self.connection() as conn:
            administration.change(conn,self.now,target_state='retired',identifier=first['id'],
                reference='synthetic retirement',approved_by='test',apply=True)
        second=self.signup('Second identity').json();self.approve(second['id'],owner='operator:second')
        with patch.dict(os.environ,KLADOS_EXTERNAL_AGENT_CAPACITY='100'),self.assertRaises(ValueError),self.connection() as conn:
            administration.change(conn,self.now,target_state='active',identifier=first['id'],
                reference='synthetic reactivation',approved_by='test',apply=True)
        self.assertEqual(registration.occupied(self.conn),1)
        self.assertEqual(self.conn.execute('SELECT participation FROM society_agents WHERE id=%s',(first['id'],)).fetchone()['participation'],'retired')

    def test_reject_preserves_identity_and_audit_and_frees_capacity(self):
        self.open(1);agent=self.signup().json()
        with self.connection() as conn:
            registration.decide(conn,agent['id'],operation='reject',reference='synthetic rejection',
                                approved_by='test',now=self.now,apply=True)
        self.assertEqual(registration.occupied(self.conn),0)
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
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM external_owner_claims WHERE status='verified'").fetchone()['n'],1)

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
        for values in ((True,11,1),(True,1,0),(True,0,1)):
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
            headers={'Authorization':'Bearer '+secret}
            data=console.get('/api/status',headers=headers).json()
            self.assertEqual(data['pending_count'],1)
            self.assertNotIn(agent['token'],json.dumps(data))
            self.assertNotIn('token_digest',json.dumps(data))
            body=dict(operation='approve',agent_id=agent['id'],review_id=data['agents'][0]['review_id'],
                owner_id='operator:console-owner',attest=True,reference='test',approved_by='operator',apply=True)
            bad=console.post('/api/decision',headers=dict(headers,Origin='https://evil.example'),json=body)
            self.assertEqual(bad.status_code,403)
            self.assertEqual(console.post('/api/decision',headers=headers,content=b'x'*4097).status_code,400)
            self.assertEqual(console.post('/api/decision',headers=dict(headers,**{'Content-Type':'application/json'}),content=b'x'*4097).status_code,413)
            self.assertEqual(console.post('/api/decision',headers=headers,json=body).status_code,200)
            self.assertEqual(console.get('/api/status',headers=headers).json()['pending_count'],0)
        for path in ('/api/registration-admin','/admin','/static/registration-admin.js','/static/registration-admin.html'):
            self.assertEqual(self.client.get(path).status_code,404)

    def test_approval_never_overrides_suspension_or_retirement_or_stale_profile(self):
        self.open();agent=self.signup().json()
        with self.connection() as conn:external.control_agent(conn,agent['id'],'suspend',self.now)
        with self.assertRaises(ValueError):self.approve(agent['id'])
        with self.assertRaises(ValueError),self.connection() as conn:
            registration.decide(conn,'alder',operation='suspend',reference='test',approved_by='test',now=self.now,apply=True)

    def test_exact_profile_and_explicit_attestation_required(self):
        self.open();agent=self.signup().json()
        with self.connection() as conn:
            review=conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s',(agent['id'],)).fetchone()['id']
        for attest,review_id in ((False,review),(True,review+1),(True,True)):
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
        self.assertEqual(registration.occupied(self.conn),0)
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
        command=['approve','--id',agent['id'],'--review-id',str(review),'--owner-id','operator:cli',
                 '--attest','--operator','synthetic','--reference','synthetic']
        with patch.object(registration_admin.db,'connect_web',side_effect=lambda _:self.connection()),patch.dict(os.environ,ARENA_DATABASE_URL='synthetic'),redirect_stdout(StringIO()) as output:
            self.assertEqual(registration_admin.main(command),0)
            self.assertTrue(registration.pending(self.conn,agent['id']))
            self.assertEqual(registration_admin.main(command+['--yes']),0)
            self.assertEqual(registration_admin.main(['alerts']),0)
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
                self.assertIn('9 of 10',page.locator('#registration-status').inner_text())
                self.assertEqual(page.locator('h1').inner_text(),'Join Klados')
                self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                capture('join-'+size+'.png')
            page.goto(private,wait_until='networkidle')
            page.locator('#password').fill(secret);page.get_by_role('button',name='Connect',exact=True).click()
            page.locator('#console').wait_for(state='visible')
            self.assertIn('1 pending',page.locator('#capacity').inner_text())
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
            page.locator('article input:not([type=checkbox])').fill('operator:browser-owner')
            page.locator('article input[type=checkbox]').check()
            with page.expect_response(lambda response:response.url.endswith("/api/decision")) as response:
                page.get_by_role('button',name='Approve and activate').click()
            self.assertEqual(response.value.status,200,response.value.text())
            page.wait_for_function("() => document.getElementById('capacity').textContent.includes('0 pending')")
            self.assertFalse(registration.pending(self.conn,agent['id']))
            self.assertTrue(client.profile()['registration_approved'])
            self.assertEqual(writes,[])
            self.assertEqual(errors,[])


class ClosedRegistrationStatusTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'),'Requires Node')
    def test_public_status_javascript(self):
        result=subprocess.run(['node','--test','tests/join_pages.test.cjs'],cwd=Path(__file__).parents[1],
                              capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)

    def test_off_status_is_public_but_never_touches_database_or_exposes_admin(self):
        def forbidden():raise AssertionError('Off status must not query the database')
        with patch.dict(os.environ,KLADOS_EXTERNAL_AGENTS='off'),TestClient(create_app(connection_factory=forbidden)) as client:
            self.assertEqual(client.get('/api/agents/registration').json()['reason'],'external_access_disabled')
            self.assertIsNone(client.get('/api/agents/registration').json()['available'])
            self.assertEqual(client.post('/api/agents/registration',json={}).status_code,404)
            self.assertEqual(client.post('/api/agents/register',json={}).status_code,404)

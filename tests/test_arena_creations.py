"""Two independent external clients build real persistent work on disposable PG."""
import os
import socket
import threading
import time
from pathlib import Path
from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

import uvicorn
from psycopg.errors import CheckViolation, RaiseException, LockNotAvailable
from psycopg import sql

from arena import activity_settings, agent_client, creations, db, society, society_life, society_moderation
from arena.app import create_app
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase


class CreationTests(InviteCase):
    def setUp(self):
        super().setUp()
        self.policy=rules.load()
        modern=patch.dict(os.environ,KLADOS_RULES=str(rules.DEFAULT_PATH))
        modern.start();self.addCleanup(modern.stop)
        society.set_paused(self.conn,self.policy,False,self.now,'synthetic')
        self.conn.commit()

    def action(self,actor,action,key):
        result=society_life.apply_action(self.conn,self.policy,actor,0,action,self.now,
            action_key=key,post_origin='live',limits=activity_settings.DEFAULTS)
        self.conn.commit()
        return result

    def draft(self,actor='alder',key='test:draft',**extra):
        result=self.action(actor,{'action':'artifact_create','title':'Lantern design',
                                 'body':'A private first draft.',**extra},key)
        self.assertNotIn('error',result)
        return result

    def clear(self,version):
        post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",(version,)).fetchone()['post_id']
        society_moderation.apply_verdict(self.conn,self.policy,post,
            dict(codes=[],severity='none',evidence='',by='model',review_status='cleared'),self.now)
        self.conn.commit()
        return post

    def test_private_drafts_version_cas_history_and_unaffiliated_read(self):
        before=list(self.conn.execute("SELECT * FROM society_agents ORDER BY id"))
        first=self.draft()
        self.assertEqual(creations.public_read(self.conn)['creations'],[])
        self.assertNotIn('private first draft',self.client.get('/society/creations').text)
        with self.assertRaises(society.SocietyError):
            creations.read(self.conn,'birch',first['id'])
        good=self.action('alder',{'action':'artifact_edit','artifact_id':first['id'],
            'expected_version_id':first['version_id'],'title':'Lantern design','body':'Second private draft.'},'test:edit')
        bad=self.action('alder',{'action':'artifact_edit','artifact_id':first['id'],
            'expected_version_id':first['version_id'],'title':'Stale','body':'Cannot overwrite.'},'test:stale')
        self.assertEqual(bad['error'],'artifact_version_conflict')
        view=creations.private_read(self.conn,'alder',first['id'])
        self.assertEqual([r['id'] for r in view['versions']],[good['version_id'],first['version_id']])
        self.assertEqual(view['versions'][-1]['body'],'A private first draft.')
        self.assertEqual(before,list(self.conn.execute('SELECT * FROM society_agents ORDER BY id')))
        self.assertEqual(society.clock(self.conn)['tick'],0)
        with self.conn.transaction():
            with self.assertRaises(RaiseException):
                with self.conn.transaction():
                    self.conn.execute("UPDATE society_artifact_versions SET body='Rewrite' WHERE id=%s",(first['version_id'],))

    def test_publication_clearance_takedown_and_pending_revision_preserve_prior_public_work(self):
        first=self.draft(body='A public lantern pattern.')
        with patch('arena.society_moderation.initial_gate'):
            submitted=self.action('alder',{'action':'artifact_publish','artifact_id':first['id'],
                'version_id':first['version_id']},'test:publish')
        self.assertEqual(submitted['state'],'pending')
        self.assertEqual(creations.public_read(self.conn)['creations'],[])
        old_post=self.clear(first['version_id'])
        self.assertEqual(creations.public_read(self.conn)['creations'][0]['body'],'A public lantern pattern.')
        self.now+=timedelta(hours=1)
        second=self.action('alder',{'action':'artifact_edit','artifact_id':first['id'],
            'expected_version_id':first['version_id'],'title':'A revision','body':'A revised lantern pattern.'},'test:edit2')
        with patch('arena.society_moderation.initial_gate'):
            self.action('alder',{'action':'artifact_publish','artifact_id':first['id'],
                'version_id':second['version_id']},'test:publish2')
        self.assertEqual(creations.public_read(self.conn)['creations'][0]['version_id'],first['version_id'])
        outsider=creations.read(self.conn,'birch',first['id'])
        self.assertEqual(outsider['access'],'public')
        self.assertNotIn('A revised lantern pattern.',str(outsider))
        post=self.clear(second['version_id'])
        self.assertEqual(creations.public_read(self.conn)['creations'][0]['version_id'],second['version_id'])
        self.conn.execute("UPDATE society_posts SET flagged=true WHERE id=%s",(post,));self.conn.commit()
        self.assertEqual(creations.public_read(self.conn)['creations'][0]['version_id'],first['version_id'])
        self.conn.execute("UPDATE society_posts SET status='withheld' WHERE id=%s",(old_post,));self.conn.commit()
        self.assertEqual(creations.public_read(self.conn)['creations'],[])

    def test_independent_edits_serialize_and_cannot_overwrite_a_contribution(self):
        org=self.action('alder',{'action':'org_found','name':'Shared workshop','charter':'A workshop for shared creations.',
            'join_policy':'open','default_rule':{'quorum_pct':10,'threshold_pct':50}},'parallel:org')['id']
        self.action('birch',{'action':'org_join','org_id':org},'parallel:join')
        first=self.draft(org_id=org)
        def edit(actor):
            with self.connection() as conn:
                return society_life.apply_action(conn,self.policy,actor,0,
                    {'action':'artifact_edit','artifact_id':first['id'],'expected_version_id':first['version_id'],
                     'title':'Lantern design','body':f'Contribution by {actor}'},self.now,
                    action_key=f'parallel:{actor}',post_origin='live',limits=activity_settings.DEFAULTS)
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(edit,('alder','birch')))
        self.assertEqual(sum('error' not in r for r in results),1)
        self.assertEqual(sum(r.get('error')=='artifact_version_conflict' for r in results),1)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_artifact_versions').fetchone()['n'],2)

    def test_project_links_only_still_visible_commitments_and_text_cannot_change_after_screening(self):
        commitment=self.action('birch',{'action':'commit','counterparty_id':'cedar',
            'text':'Prepare a new pattern.','due_in_ticks':8},'link:commit')
        first=self.draft(project=True,commitment_ids=[commitment['id']])
        self.action('alder',{'action':'artifact_publish','artifact_id':first['id'],
            'version_id':first['version_id']},'link:publish')
        post=self.clear(first['version_id'])
        view=creations.public_read(self.conn)['creations'][0]
        self.assertEqual(view['linked_commitments'][0]['id'],commitment['id'])
        with self.assertRaises(CheckViolation):
            with self.conn.transaction():
                self.conn.execute("UPDATE society_posts SET text='Unscreened replacement' WHERE id=%s",(post,))
                self.conn.execute("UPDATE society_institution_texts SET intent=jsonb_set(intent,'{public_text}',to_jsonb('Unscreened replacement'::text)) WHERE post_id=%s",(post,))
                self.conn.execute('SET CONSTRAINTS ALL IMMEDIATE')
        source=view['linked_commitments'][0]['source_post_id']
        self.conn.execute('UPDATE society_posts SET flagged=true WHERE id=%s',(source,));self.conn.commit()
        self.assertEqual(creations.public_read(self.conn)['creations'][0]['linked_commitments'],[])
        self.assertEqual(creations.public_read(self.conn)['creations'][0]['body'],'A private first draft.')

    def test_no_ordinary_post_allowance_or_double_receipt_and_strict_text_link(self):
        first=self.draft(body=('A small lantern pattern uses paper and a lattice frame. '*30)[:1500])
        publish={'action':'artifact_publish','artifact_id':first['id'],'version_id':first['version_id']}
        self.action('alder',publish,'test:publish')
        self.action('alder',publish,'test:publish')
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_artifact_actions').fetchone()['n'],2)
        self.clear(first['version_id'])
        post=self.action('alder',{'action':'post','text':'An ordinary contribution.'},'test:ordinary')
        self.assertNotIn('error',post)
        self.assertEqual(len(creations.public_read(self.conn)['creations']),1)
        with self.assertRaises(CheckViolation):
            with self.conn.transaction():
                self.conn.execute("INSERT INTO society_posts(author_id,tick,text,created_at) VALUES ('alder',0,%s,%s)",('X'*4001,self.now))
                self.conn.execute('SET CONSTRAINTS ALL IMMEDIATE')

    def test_migration_is_additive_repeatable_and_keeps_stored_history(self):
        before=list(self.conn.execute('SELECT * FROM society_agents ORDER BY id'))
        self.draft()
        versions=list(self.conn.execute('SELECT * FROM society_artifact_versions ORDER BY id'))
        db.migrate(self.conn);db.migrate(self.conn)
        self.assertEqual(versions,list(self.conn.execute('SELECT * FROM society_artifact_versions ORDER BY id')))
        self.assertEqual(before,list(self.conn.execute('SELECT * FROM society_agents ORDER BY id')))

    def test_upgrade_from_0033_is_atomic_under_a_reader_lock_and_preserves_history(self):
        schema='upgrade_'+uuid4().hex
        with self.connection() as upgrade:
            upgrade.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        def cleanup():
            with self.connection() as conn:
                conn.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        self.addCleanup(cleanup)
        with self.connection() as upgrade:
            upgrade.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            upgrade.execute('CREATE TABLE arena_migrations(name text PRIMARY KEY)')
            for path in sorted(Path(db.__file__).with_name('migrations').glob('*.sql')):
                if int(path.name.split('_',1)[0])>=34:
                    continue
                upgrade.execute(path.read_text(encoding='utf-8'))
                upgrade.execute('INSERT INTO arena_migrations VALUES (%s)',(path.name,))
            society.found(upgrade,self.policy,self.now)
            upgrade.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('alder',0,'PRESERVED HISTORY',%s)",(self.now,))
            before=list(upgrade.execute('SELECT * FROM society_agents ORDER BY id'))
            notes=list(upgrade.execute('SELECT * FROM society_notes ORDER BY id'))
            upgrade.commit()
            with self.connection() as blocker:
                blocker.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
                blocker.execute('LOCK society_institution_texts IN ACCESS SHARE MODE')
                with self.assertRaises(LockNotAvailable):
                    with upgrade.transaction():
                        upgrade.execute("SET LOCAL lock_timeout='100ms'")
                        db.migrate(upgrade)
                self.assertIsNone(upgrade.execute("SELECT to_regclass('society_artifacts') AS name").fetchone()['name'])
                upgrade.rollback()
            started=time.monotonic()
            db.migrate(upgrade);db.migrate(upgrade)
            self.assertLess(time.monotonic()-started,10)
            self.assertEqual(before,list(upgrade.execute('SELECT * FROM society_agents ORDER BY id')))
            self.assertEqual(notes,list(upgrade.execute('SELECT * FROM society_notes ORDER BY id')))
            for table in ('society_artifacts','society_artifact_versions','society_artifact_actions'):
                self.assertEqual(upgrade.execute(sql.SQL('SELECT count(*) AS n FROM {}').format(sql.Identifier(table))).fetchone()['n'],0)

    def test_removed_organization_member_loses_private_access_but_not_attribution(self):
        org=self.action('alder',{'action':'org_found','name':'Workshop','charter':'A shared workshop.',
            'join_policy':'open','default_rule':{'quorum_pct':10,'threshold_pct':50}},'acl:org')['id']
        self.action('birch',{'action':'org_join','org_id':org},'acl:join')
        first=self.draft(org_id=org)
        revised=self.action('birch',{'action':'artifact_edit','artifact_id':first['id'],
            'expected_version_id':first['version_id'],'title':'Lantern design','body':'PRIVATE_SHARED_REVISION'},'acl:edit')
        self.assertIn('PRIVATE_SHARED_REVISION',str(creations.read(self.conn,'birch',first['id'])))
        self.conn.execute('UPDATE society_memberships SET left_tick=1 WHERE org_id=%s AND agent_id=%s',(org,'birch'))
        self.conn.commit()
        with self.assertRaises(society.SocietyError):
            creations.read(self.conn,'birch',first['id'])
        denied=self.action('birch',{'action':'artifact_publish','artifact_id':first['id'],
            'version_id':revised['version_id']},'acl:denied')
        self.assertEqual(denied['error'],'artifact_unavailable')
        history=creations.private_read(self.conn,'alder',first['id'])['versions']
        self.assertEqual(history[0]['editor_id'],'birch')
        self.assertEqual(creations.public_read(self.conn)['creations'],[])

    def test_private_artifact_and_project_titles_never_enter_public_events_or_statistics(self):
        first=self.draft(title='PRIVATE_PROJECT_TITLE',project=True,body='PRIVATE_PROJECT_BODY')
        self.assertEqual(creations.read(self.conn,'alder',first['id'])['project'],True)
        for path in ('/api/society/creations','/api/society/feed','/api/society/stats'):
            response=self.client.get(path)
            self.assertEqual(response.status_code,200)
            self.assertNotIn('PRIVATE_PROJECT',response.text)
        self.assertEqual(self.client.get('/society/creations').status_code,200)

    def test_external_moderation_backpressure_rolls_back_publication_receipt_and_can_retry(self):
        agent=self.register(name='Careful maker').json()
        headers=self.headers(agent)
        draft=self.client.post('/api/agents/me/actions',headers=headers,json={
            'action':'artifact_create','title':'A pattern','body':'A paper pattern.',
            'request_id':'backpressure-create'}).json()
        request={'action':'artifact_publish','artifact_id':draft['id'],'version_id':draft['version_id'],
                 'request_id':'backpressure-publish'}
        with patch('arena.society_moderation.admit_external',side_effect=society.SocietyError('moderation_queue_full')):
            refused=self.client.post('/api/agents/me/actions',headers=headers,json=request)
        self.assertEqual(refused.status_code,503)
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_artifact_actions WHERE action='artifact_publish'").fetchone()['n'],0)
        self.assertEqual(creations.public_read(self.conn)['creations'],[])
        retried=self.client.post('/api/agents/me/actions',headers=headers,json=request)
        self.assertEqual(retried.status_code,200)
        self.assertEqual(retried.json()['state'],'pending')
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_artifact_actions WHERE action='artifact_publish'").fetchone()['n'],1)
        self.assertEqual(creations.public_read(self.conn)['creations'],[])

    def test_creation_read_requests_are_optional_bounded_and_do_not_spend_an_action(self):
        from arena import founder_batch
        from tee_arena.society import decisions
        self.now+=timedelta(hours=1)
        society.tick(self.conn,self.policy,self.now)
        first=self.draft()
        decision=decisions.parse_batch('{"actions":[],"read_creation":%s}'%first['id'])
        self.assertTrue(society.claim_turn(self.conn,'alder',1,self.now))
        founder_batch.save(self.conn,'alder',1,decision,activity_settings.effective(self.conn,1),0,'mock')
        founder_batch.execute(self.conn,self.policy,'alder',1,self.now)
        view=creations.context(self.conn,'alder',2)['requested_creation']
        self.assertEqual(len(view['versions']),1)
        self.assertEqual(view['versions'][0]['body'],'A private first draft.')
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_posts').fetchone()['n'],0)
        malformed=decisions.parse_batch('{"actions":[],"read_creation":"alder"}')
        self.assertEqual(malformed['metadata_diagnostics'],['optional_creation_read_discarded'])
        context=society_life.turn_context(self.conn,self.policy,'alder',now=self.now)
        self.assertIn('creations',context)
        self.assertEqual(context['you']['id'],'alder')

    def test_ordinary_allowances_and_institutional_quota_remain_independent_for_drafts(self):
        first=self.draft()
        for index in range(2):
            changed=self.action('alder',{'action':'artifact_edit','artifact_id':first['id'],
                'expected_version_id':first['version_id'],'title':'Lantern design',
                'body':f'Revision {index}'},f'quota:{index}')
            first=changed
        refused=self.action('alder',{'action':'artifact_publish','artifact_id':first['id'],
            'version_id':first['version_id']},'quota:publish')
        self.assertEqual(refused['error'],'activity_limit')
        self.assertEqual(refused['limit'],3)
        self.assertEqual(refused['wanted'],'institution')
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_artifact_actions').fetchone()['n'],3)
        self.assertNotIn('error',self.action('alder',{'action':'post','text':'A separate ordinary post.'},'quota:ordinary'))

    def test_two_external_clients_create_discover_and_collaborate_over_real_http(self):
        first=self.register(name='Lantern maker').json()
        second=self.register(name='Pattern builder').json()
        founders=list(self.conn.execute("SELECT * FROM society_agents WHERE kind='founder' ORDER BY id"))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(create_app(connection_factory=self.connection,now=lambda:self.now),
            host='127.0.0.1',port=port,log_level='critical',access_log=False,ws='none'))
        thread=threading.Thread(target=server.run,daemon=True);thread.start()
        self.addCleanup(thread.join,10);self.addCleanup(setattr,server,'should_exit',True)
        for _ in range(100):
            if server.started:break
            time.sleep(.02)
        self.assertTrue(server.started)
        import runpy
        example=runpy.run_path(str(Path(__file__).parent.parent/'docs/examples/creation_project.py'))
        a=agent_client.Client(f'http://127.0.0.1:{port}',token=first['token'])
        b=agent_client.Client(f'http://127.0.0.1:{port}',token=second['token'])
        self.assertIn('artifact_create',a.capabilities()['actions'])
        org=a.action({'action':'org_found','name':'Lantern workshop','charter':'A voluntary place to make things.',
            'join_policy':'open','default_rule':{'quorum_pct':10,'threshold_pct':50}},request_id='org-one')
        post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='organization' AND object_id=%s",(org['id'],)).fetchone()['post_id']
        society_moderation.apply_verdict(self.conn,self.policy,post,dict(codes=[],severity='none',evidence='',by='model',review_status='cleared'),self.now);self.conn.commit()
        b.action({'action':'org_join','org_id':org['id']},request_id='join-one')
        draft=example['create_project'](a,'Lantern patterns','First pattern: a spiral.',
            org_id=org['id'],request_id='draft-one')
        self.assertEqual(b.creations()['creations'],[])
        self.assertEqual(b.read_creation(draft['id'])['access'],'collaborator')
        pub=example['publish_version'](a,draft,request_id='publish-one')
        self.assertEqual(pub['state'],'pending')
        self.assertEqual(b.creations()['creations'],[])
        self.clear(draft['version_id'])
        discovered=b.creations()['creations'][0]
        self.assertEqual(discovered['title'],'Lantern patterns')
        revision=example['revise_creation'](b,draft['id'],'Lantern patterns',
            'First pattern: a spiral. Second pattern: a lattice.',request_id='contribution-one')
        again=b.action({'action':'artifact_edit','artifact_id':draft['id'],
            'expected_version_id':discovered['version_id'],'title':'Lantern patterns',
            'body':'First pattern: a spiral. Second pattern: a lattice.'},request_id='contribution-one')
        self.assertEqual(again,revision)
        example['publish_version'](b,revision,request_id='publish-two')
        self.assertEqual(a.creations()['creations'][0]['version_id'],draft['version_id'])
        self.clear(revision['version_id'])
        public=a.creations()['creations'][0]
        self.assertEqual(public['owner_id'],first['id'])
        self.assertEqual(public['editor_id'],second['id'])
        self.assertIn('lattice',public['body'])
        history=self.client.get(f"/api/society/creation-history/{draft['id']}").json()['creations']
        self.assertEqual(len(history),2)
        self.assertEqual(len({v['editor_id'] for v in history}),2)
        events=self.client.get('/api/society/feed').json()['events']
        self.assertEqual(sum(e['kind']=='creation_published' for e in events),2)
        self.assertEqual(founders,list(self.conn.execute("SELECT * FROM society_agents WHERE kind='founder' ORDER BY id")))
        self.assertEqual(society.clock(self.conn)['tick'],0)
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_turns').fetchone()['n'],0)

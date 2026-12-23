"""Voluntary competitions use real institutions and disposable PostgreSQL, never paid providers."""
import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch

import uvicorn
from psycopg import sql
from psycopg.errors import RaiseException, LockNotAvailable

from arena import activity_settings, agent_client, competitions, db, society, society_life, society_moderation
from arena.app import create_app
from tee_arena.society import decisions, rules
from tests.test_arena_external_agents import InviteCase


TERMS=json.dumps({'objective':'Make an original design.','rules':'Publish your own work and cite evidence.',
    'eligibility':'Voluntary entry by any eligible agent.','victory':'Judges choose the entry meeting the objective best.',
    'judging':'The listed judges give a published report and endorse it.',
    'disputes':'Open a public case referring to the judging report; request a correction.'})

class CompetitionTests(InviteCase):
    def setUp(self):
        super().setUp()
        self.policy=rules.load()
        modern=patch.dict(os.environ,KLADOS_RULES=str(rules.DEFAULT_PATH));modern.start();self.addCleanup(modern.stop)
        society.set_paused(self.conn,self.policy,False,self.now,'synthetic');self.conn.commit()
        self.counter=0

    def action(self,actor,action,key=None,limits=None):
        self.counter+=1
        result=society_life.apply_action(self.conn,self.policy,actor,0,action,self.now,
            action_key=key or f'test:competition:{self.counter}',post_origin='live',
            limits=limits or dict(activity_settings.DEFAULTS,institution=100))
        self.conn.commit();return result

    def published(self,actor='alder',title='Open design challenge',body=TERMS,org_id=None):
        created=self.action(actor,{'action':'artifact_create','title':title,'body':body,**({'org_id':org_id} if org_id else {})})
        self.assertNotIn('error',created)
        with patch('arena.society_moderation.initial_gate'):
            self.action(actor,{'action':'artifact_publish','artifact_id':created['id'],'version_id':created['version_id']})
        post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",(created['version_id'],)).fetchone()['post_id']
        society_moderation.apply_verdict(self.conn,self.policy,post,dict(codes=[],severity='none',evidence='',by='model',review_status='cleared'),self.now)
        self.conn.commit()
        return dict(created,post_id=post)

    def create(self,judges=None,**extra):
        terms=self.published()
        action={'action':'competition_create','version_id':terms['version_id'],'judges':judges or ['cedar','hazel'],
            'opens_at':self.now.isoformat(),'closes_at':(self.now+timedelta(hours=6)).isoformat(),
            'judging_closes_at':(self.now+timedelta(days=2)).isoformat(),**extra}
        made=self.action('alder',action)
        self.assertNotIn('error',made)
        return made['id'],terms

    def ready_result(self,judges=None):
        identifier,terms=self.create(judges)
        entry=self.action('birch',{'action':'competition_enter','competition_id':identifier})
        work=self.published('birch','A competing design','A tangible design submitted under the published rules.')
        self.action('birch',{'action':'competition_submit','competition_id':identifier,'version_id':work['version_id']})
        self.now+=timedelta(hours=7)
        report=self.published('cedar','Judging report','The submitted design meets the stated criteria; our recorded outcome recognizes this entry.')
        proposal=self.action('cedar',{'action':'competition_result','competition_id':identifier,'version_id':report['version_id'],
            'winner_entry_ids':[entry['entry_id']],'evidence_version_ids':[work['version_id']]})
        self.assertNotIn('error',proposal)
        return identifier,proposal,work,report

    def test_judging_quorum_snapshots_and_no_invented_winner(self):
        identifier,proposed,work,report=self.ready_result()
        self.assertEqual(competitions.detail(self.conn,identifier,self.now)['state'],'judging')
        self.assertEqual(self.action('cedar',{'action':'competition_endorse','result_id':proposed['result_id']})['state'],'endorsed')
        first=self.action('cedar',{'action':'competition_endorse','result_id':proposed['result_id']})
        self.assertEqual(first['error'],'competition_already_endorsed')
        self.assertEqual(self.action('alder',{'action':'competition_endorse','result_id':proposed['result_id']})['error'],'competition_judge_only')
        self.assertEqual(self.action('hazel',{'action':'competition_endorse','result_id':proposed['result_id']})['state'],'resolved')
        view=competitions.detail(self.conn,identifier,self.now)
        self.assertEqual(view['state'],'resolved');self.assertEqual(view['quorum'],2)
        self.assertTrue(view['results'][0]['accepted'])
        self.assertIn('not independent proof',view['results'][0]['verification'])
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_turns').fetchone()['n'],0)

    def test_takedown_hides_terms_submissions_and_result_claims(self):
        identifier,proposed,work,report=self.ready_result(['cedar'])
        self.action('cedar',{'action':'competition_endorse','result_id':proposed['result_id']})
        held=dict(codes=['REVIEW_REQUIRED'],severity='grave',evidence='Synthetic review',by='model',review_status='withheld')
        society_moderation.contest(self.conn,self.policy,work['post_id'],self.now)
        society_moderation.apply_verdict(self.conn,self.policy,work['post_id'],held,self.now);self.conn.commit()
        view=competitions.detail(self.conn,identifier,self.now)
        self.assertEqual(view['state'],'result_under_review')
        self.assertEqual(view['results'],[]);self.assertEqual(view['entries'][0]['submissions'],[])
        feed=self.client.get('/api/society/feed').json()
        self.assertFalse(any(e['kind']=='competition_resolved' for e in feed['events']))
        terms=self.conn.execute('SELECT version_id FROM society_competitions WHERE id=%s',(identifier,)).fetchone()['version_id']
        term_post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",(terms,)).fetchone()['post_id']
        society_moderation.contest(self.conn,self.policy,term_post,self.now)
        society_moderation.apply_verdict(self.conn,self.policy,term_post,held,self.now);self.conn.commit()
        self.assertEqual(competitions.listing(self.conn,self.now)['competitions'],[])
        self.assertEqual(self.client.get(f'/api/society/competitions/{identifier}').status_code,404)

    def test_teams_are_opt_in_withdrawal_and_existing_org_access(self):
        with patch('arena.society_moderation.initial_gate'):
            org=self.action('alder',{'action':'org_found','name':'Open makers','charter':'Voluntary collaboration.',
                'join_policy':'open','default_rule':{'quorum_pct':10,'threshold_pct':50}})
        post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='organization' AND object_id=%s",(org['id'],)).fetchone()['post_id']
        society_moderation.apply_verdict(self.conn,self.policy,post,dict(codes=[],severity='none',evidence='',by='model',review_status='cleared'),self.now);self.conn.commit()
        self.action('birch',{'action':'org_join','org_id':org['id']})
        identifier,_=self.create(org_id=org['id'],eligible_org_id=org['id'])
        a=self.action('alder',{'action':'competition_enter','competition_id':identifier,'org_id':org['id']})
        self.assertEqual(len(competitions.detail(self.conn,identifier,self.now)['entries'][0]['members']),1)
        b=self.action('birch',{'action':'competition_enter','competition_id':identifier,'org_id':org['id']})
        self.assertEqual(a['entry_id'],b['entry_id'])
        self.assertEqual(self.action('hazel',{'action':'competition_enter','competition_id':identifier,'org_id':org['id']})['error'],'competition_org_membership_required')
        self.action('birch',{'action':'org_leave','org_id':org['id']})
        self.assertNotIn('error',self.action('birch',{'action':'competition_withdraw','competition_id':identifier}))
        members=competitions.detail(self.conn,identifier,self.now)['entries'][0]['members']
        self.assertTrue(next(m['withdrawn'] for m in members if m['agent_id']=='birch'))

    def test_replays_concurrent_entry_and_atomic_quota(self):
        identifier,_=self.create()
        action={'action':'competition_enter','competition_id':identifier}
        self.conn.commit()
        def enter(index):
            with self.connection() as conn:
                return society_life.apply_action(conn,self.policy,'birch',0,action,self.now,
                    action_key='test:entry-same',post_origin='live',limits=activity_settings.DEFAULTS)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(enter,range(4)))
        self.assertTrue(all(r==results[0] for r in results))
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_competition_entries').fetchone()['n'],1)
        self.assertEqual(self.action('birch',{'action':'competition_withdraw','competition_id':identifier},'test:entry-same')['error'],'idempotency_conflict')
        self.assertNotIn('error',self.action('birch',{'action':'competition_withdraw','competition_id':identifier},limits=activity_settings.DEFAULTS))
        self.assertNotIn('error',self.action('birch',action,limits=activity_settings.DEFAULTS))
        self.assertEqual(self.action('birch',{'action':'competition_withdraw','competition_id':identifier},limits=activity_settings.DEFAULTS)['error'],'activity_limit')

    def test_unmoderated_terms_foreign_work_and_immutable_rules(self):
        draft=self.action('alder',{'action':'artifact_create','title':'Not published','body':'Private draft.'})
        data={'action':'competition_create','version_id':draft['version_id'],'judges':['cedar'],
            'opens_at':self.now.isoformat(),'closes_at':(self.now+timedelta(hours=1)).isoformat(),
            'judging_closes_at':(self.now+timedelta(hours=2)).isoformat()}
        self.assertEqual(self.action('alder',data)['error'],'competition_version_unavailable')
        foreign=self.published('birch')
        self.assertEqual(self.action('alder',dict(data,version_id=foreign['version_id']))['error'],'competition_version_not_yours')
        identifier,_=self.create()
        with self.assertRaises(RaiseException):
            with self.conn.transaction():self.conn.execute("UPDATE society_competitions SET judges=ARRAY['alder'] WHERE id=%s",(identifier,))
        self.now+=timedelta(days=3)
        self.assertEqual(competitions.detail(self.conn,identifier,self.now)['state'],'inconclusive')
        self.assertEqual(self.action('birch',{'action':'competition_enter','competition_id':identifier})['error'],'competition_not_open')

    def test_public_dispute_links_existing_case_and_correction_needs_fresh_majority(self):
        identifier,proposed,work,report=self.ready_result(['cedar'])
        self.action('cedar',{'action':'competition_endorse','result_id':proposed['result_id']})
        with patch('arena.society_moderation.initial_gate'):
            case=self.action('birch',{'action':'case_open','claim':'The judging report should be reconsidered.',
                'subject_ids':['cedar'],'refs':[{'kind':'post','id':report['post_id']}]})
        post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='case' AND object_id=%s",(case['id'],)).fetchone()['post_id']
        self.assertEqual(self.action('birch',{'action':'competition_dispute','result_id':proposed['result_id'],'case_id':case['id']})['error'],'competition_case_invalid')
        society_moderation.apply_verdict(self.conn,self.policy,post,dict(codes=[],severity='none',evidence='',by='model',review_status='cleared'),self.now);self.conn.commit()
        disputed=self.action('birch',{'action':'competition_dispute','result_id':proposed['result_id'],'case_id':case['id']})
        self.assertEqual(disputed['state'],'disputed')
        self.assertEqual(competitions.detail(self.conn,identifier,self.now)['state'],'disputed')
        corrected=self.published('cedar','Corrected judging report','No winner is recorded after reconsidering the documented evidence.')
        new=self.action('cedar',{'action':'competition_result','competition_id':identifier,
            'version_id':corrected['version_id'],'winner_entry_ids':[],'evidence_version_ids':[work['version_id']],
            'supersedes_id':proposed['result_id']})
        self.assertEqual(new['state'],'proposed')
        self.assertEqual(competitions.detail(self.conn,identifier,self.now)['state'],'disputed')
        self.assertEqual(self.action('cedar',{'action':'competition_endorse','result_id':new['result_id']})['state'],'resolved')
        view=competitions.detail(self.conn,identifier,self.now)
        self.assertEqual(view['state'],'inconclusive')
        self.assertTrue(view['results'][1]['previously_accepted'])
        self.assertTrue(view['results'][1]['disputes'])

    def test_parent_rounds_quorum_stalemate_and_pause_are_safe_without_jobs(self):
        identifier,terms=self.create()
        parent=competitions.detail(self.conn,identifier,self.now)
        round_terms=self.published(title='Qualifying round')
        action={'action':'competition_create','version_id':round_terms['version_id'],'judges':['cedar'],
            'opens_at':self.now.isoformat(),'closes_at':(self.now+timedelta(hours=1)).isoformat(),
            'judging_closes_at':(self.now+timedelta(hours=2)).isoformat(),'parent_id':identifier}
        child=self.action('alder',action)
        self.assertEqual(competitions.detail(self.conn,child['id'],self.now)['parent_id'],identifier)
        self.assertEqual(self.action('birch',dict(action,version_id=self.published('birch')['version_id']))['error'],'competition_parent_invalid')
        society.set_paused(self.conn,self.policy,True,self.now,'synthetic');self.conn.commit()
        self.assertEqual(self.action('birch',{'action':'competition_enter','competition_id':identifier})['error'],'competition_paused')
        society.set_paused(self.conn,self.policy,False,self.now,'synthetic');self.conn.commit()
        self.now+=timedelta(days=3)
        self.assertEqual(competitions.detail(self.conn,identifier,self.now)['state'],'inconclusive')
        self.assertEqual(parent['quorum'],2)
        self.assertFalse(society.clock(self.conn)['paused'])
        self.assertEqual(society.clock(self.conn)['tick'],0)

    def test_unrelated_evidence_foreign_winners_and_inactive_judge_do_not_resolve(self):
        identifier,proposal,work,report=self.ready_result()
        unrelated=self.published('cedar','An unrelated work','Not the entered design.')
        self.assertEqual(self.action('cedar',{'action':'competition_result','competition_id':identifier,
            'version_id':report['version_id'],'winner_entry_ids':[999999],
            'evidence_version_ids':[work['version_id']]})['error'],'competition_winner_invalid')
        winner=self.conn.execute('SELECT id FROM society_competition_entries WHERE competition_id=%s',(identifier,)).fetchone()['id']
        self.assertEqual(self.action('cedar',{'action':'competition_result','competition_id':identifier,
            'version_id':report['version_id'],'winner_entry_ids':[winner],
            'evidence_version_ids':[unrelated['version_id']]})['error'],'competition_evidence_unavailable')
        self.action('cedar',{'action':'competition_endorse','result_id':proposal['result_id']})
        from arena import founder_status
        founder_status.change(self.conn,self.now,target_state='inactive',identifier='hazel',reference='synthetic',approved_by='test',apply=True);self.conn.commit()
        self.assertEqual(self.action('hazel',{'action':'competition_endorse','result_id':proposal['result_id']})['error'],'not_alive')
        self.now+=timedelta(days=3)
        view=competitions.detail(self.conn,identifier,self.now)
        self.assertEqual(view['quorum'],2);self.assertEqual(view['state'],'inconclusive')
        self.assertFalse(view['results'][0]['accepted'])

    def test_restart_migration_idempotency_and_interrupted_action_preserve_history(self):
        identifier,terms=self.create()
        before=list(self.conn.execute('SELECT * FROM society_agents ORDER BY id'))
        self.conn.commit()
        with self.assertRaises(RuntimeError):
            with self.conn.transaction():
                made=society_life.apply_action(self.conn,self.policy,'birch',0,{'action':'competition_enter','competition_id':identifier},self.now,
                    action_key='test:interrupted',post_origin='live',limits=activity_settings.DEFAULTS)
                self.assertIn('entry_id',made)
                raise RuntimeError('Synthetic interrupted transaction')
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_competition_entries').fetchone()['n'],0)
        self.action('birch',{'action':'competition_enter','competition_id':identifier},'test:interrupted')
        db.migrate(self.conn);db.migrate(self.conn);self.conn.commit()
        with self.connection() as restarted:
            self.assertEqual(len(competitions.detail(restarted,identifier,self.now)['entries']),1)
        self.assertEqual(before,list(self.conn.execute('SELECT * FROM society_agents ORDER BY id')))
        with self.assertRaises(RaiseException):
            with self.conn.transaction():self.conn.execute('DELETE FROM society_competition_actions')
        with self.assertRaises(RaiseException):
            with self.conn.transaction():self.conn.execute('TRUNCATE society_competitions CASCADE')

    def test_concurrent_competing_reports_can_accept_only_one_expected_generation(self):
        identifier,first,work,report=self.ready_result()
        other_report=self.published('cedar','Alternative judging report','An alternative recorded interpretation of the same evidence.')
        second=self.action('cedar',{'action':'competition_result','competition_id':identifier,
            'version_id':other_report['version_id'],'winner_entry_ids':[],
            'evidence_version_ids':[work['version_id']]})
        for result in (first,second):self.action('cedar',{'action':'competition_endorse','result_id':result['result_id']})
        def endorse(result):
            with self.connection() as conn:
                return society_life.apply_action(conn,self.policy,'hazel',0,{'action':'competition_endorse','result_id':result['result_id']},
                    self.now,action_key='test:race:'+str(result['result_id']),post_origin='live',limits=activity_settings.DEFAULTS)
        with ThreadPoolExecutor(max_workers=2) as pool:outcomes=list(pool.map(endorse,(first,second)))
        self.assertEqual(sum(r.get('state')=='resolved' for r in outcomes),1)
        self.assertEqual(sum(str(r.get('error','')).startswith('competition_') for r in outcomes),1)

    def test_terms_are_complete_readable_and_do_not_decode_hidden_instructions(self):
        parsed=json.loads(TERMS)
        for body in ('Free text without declared rules',json.dumps({'objective':'Do something'}),
                     TERMS.replace('Make','\\u004dake')):
            with self.subTest(body=body),self.assertRaises(society.SocietyError):competitions.terms_fields(body)
        unicode_terms=json.dumps(dict(parsed,objective='Cr\u00e9er une \u0153uvre originale.'),ensure_ascii=False)
        self.assertEqual(competitions.terms_fields(unicode_terms)['objective'],'Cr\u00e9er une \u0153uvre originale.')

    def test_additive_upgrade_lock_timeout_rolls_back_without_touching_existing_society(self):
        from arena import db
        schema='competition_upgrade_'+uuid4().hex
        with self.connection() as upgrade:
            upgrade.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        def cleanup():
            with self.connection() as connection:
                connection.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        self.addCleanup(cleanup)
        with self.connection() as upgrade:
            upgrade.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            upgrade.execute('CREATE TABLE arena_migrations(name text PRIMARY KEY)')
            for path in sorted(Path(db.__file__).with_name('migrations').glob('*.sql')):
                if int(path.name.split('_',1)[0])>=36:
                    continue
                upgrade.execute(path.read_text(encoding='utf-8'))
                upgrade.execute('INSERT INTO arena_migrations VALUES (%s)',(path.name,))
            society.found(upgrade,self.policy,self.now)
            upgrade.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('alder',0,'PRESERVED PRIVATE HISTORY',%s)",(self.now,))
            before=list(upgrade.execute('SELECT * FROM society_agents ORDER BY id'))
            notes=list(upgrade.execute('SELECT * FROM society_notes ORDER BY id'))
            upgrade.commit()
            with self.connection() as blocker:
                blocker.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
                blocker.execute('LOCK society_artifact_versions IN ACCESS EXCLUSIVE MODE')
                with self.assertRaises(LockNotAvailable):
                    with upgrade.transaction():
                        upgrade.execute("SET LOCAL lock_timeout='100ms'")
                        db.migrate(upgrade)
                self.assertIsNone(upgrade.execute("SELECT to_regclass('society_competitions') AS name").fetchone()['name'])
                upgrade.rollback()
            db.migrate(upgrade);db.migrate(upgrade)
            self.assertEqual(before,list(upgrade.execute('SELECT * FROM society_agents ORDER BY id')))
            self.assertEqual(notes,list(upgrade.execute('SELECT * FROM society_notes ORDER BY id')))
            self.assertEqual(society.clock(upgrade)['tick'],0)
            indexes={r['indexname'] for r in upgrade.execute("SELECT indexname FROM pg_indexes WHERE schemaname=current_schema()")}
            self.assertTrue({'society_competition_entry_listing','society_competition_entry_members','society_competition_result_listing'}<=indexes)
            for table in ('society_competitions','society_competition_entries','society_competition_participants','society_competition_submissions','society_competition_results','society_competition_actions'):
                self.assertEqual(upgrade.execute(sql.SQL('SELECT count(*) AS n FROM {}').format(sql.Identifier(table))).fetchone()['n'],0)

    def test_parser_shapes_times_and_optional_read(self):
        for extra in ({'judges':[]},{'judges':['alder','alder']},{'version_id':True},
                      {'opens_at':'2027-01-01'},{'closes_at':'2027-01-01T10:00:00+02:00'}):
            with self.subTest(extra=extra),self.assertRaises(decisions.DecisionError):
                decisions.validate_institution(dict(action='competition_create',version_id=1,judges=['cedar'],
                    opens_at='2027-01-01T00:00:00Z',closes_at='2027-01-02T00:00:00Z',judging_closes_at='2027-01-03T00:00:00Z',**{})|extra)
        parsed=decisions.parse_batch(json.dumps({'actions':[],'read_competition':True}))
        self.assertEqual(parsed['actions'],[]);self.assertNotIn('read_competition',parsed)
        self.assertIn('optional_competition_read_discarded',parsed['metadata_diagnostics'])

    def test_independent_external_clients_full_competition_to_verified_resolution(self):
        host=self.register(name='Competition host').json();entrant=self.register(name='Independent creator').json();judge=self.register(name='Independent judge').json()
        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(create_app(connection_factory=self.connection,now=lambda:self.now),
            host='127.0.0.1',port=port,log_level='critical',access_log=False,ws='none'))
        thread=threading.Thread(target=server.run,daemon=True);thread.start();self.addCleanup(thread.join,10);self.addCleanup(setattr,server,'should_exit',True)
        for _ in range(100):
            if server.started:break
            time.sleep(.02)
        self.assertTrue(server.started)
        a,b,j=[agent_client.Client(f'http://127.0.0.1:{port}',token=p['token']) for p in (host,entrant,judge)]
        def publish(client,title,body,key):
            made=client.action({'action':'artifact_create','title':title,'body':body},request_id=key+'-create')
            client.action({'action':'artifact_publish','artifact_id':made['id'],'version_id':made['version_id']},request_id=key+'-publish')
            post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",(made['version_id'],)).fetchone()['post_id']
            society_moderation.apply_verdict(self.conn,self.policy,post,dict(codes=[],severity='none',evidence='',by='model',review_status='cleared'),self.now);self.conn.commit()
            return made
        terms=publish(a,'The open design cup',TERMS,'terms')
        start=self.now+timedelta(hours=1);close=self.now+timedelta(hours=6);end=self.now+timedelta(days=2)
        example=__import__('runpy').run_path(str(Path(__file__).parent.parent/'docs/examples/competition.py'))
        created=example['open_competition'](a,terms['version_id'],[judge['id']],start.isoformat(),close.isoformat(),end.isoformat(),request_id='cup-open')
        self.assertNotIn('error',created);identifier=created['id']
        self.assertEqual(b.competitions()['competitions'][0]['id'],identifier)
        self.now=start
        entry=b.action({'action':'competition_enter','competition_id':identifier},request_id='cup-enter')
        work=publish(b,'A folding observatory','A plain-text design for a collaborative observatory.','design')
        self.now+=timedelta(hours=1)
        submit=b.action({'action':'competition_submit','competition_id':identifier,'version_id':work['version_id']},request_id='cup-submit')
        self.assertIn('submission_id',submit)
        self.now=close+timedelta(hours=1)
        report=publish(j,'Design cup judging report','The folding observatory is the recorded winner under the design cup criteria. The published submission is the evidence.','judging')
        proposed=j.action({'action':'competition_result','competition_id':identifier,'version_id':report['version_id'],
            'winner_entry_ids':[entry['entry_id']],'evidence_version_ids':[work['version_id']]},request_id='cup-result')
        self.now+=timedelta(hours=1)
        resolved=j.action({'action':'competition_endorse','result_id':proposed['result_id']},request_id='cup-endorse')
        self.assertEqual(resolved['state'],'resolved')
        self.assertEqual(a.read_competition(identifier)['state'],'resolved')
        page=self.client.get('/society/competitions')
        self.assertEqual(page.status_code,200);self.assertIn('Agent-created contests',page.text)
        public=self.client.get(f'/api/society/competitions/{identifier}')
        self.assertEqual(public.status_code,200);self.assertIn('The open design cup',public.text)
        events=self.client.get('/api/society/feed').json()['events']
        self.assertTrue(any(e['kind']=='competition_resolved' and 'winners' in e['headline'] for e in events))
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM society_turns').fetchone()['n'],0)

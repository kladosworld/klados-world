"""Operator erasure on disposable PostgreSQL; no live data or legal-text changes."""
import json
import os
from unittest.mock import patch
from psycopg.errors import RaiseException
from psycopg.types.json import Jsonb
from arena import activity_settings, creations, founder_memory, privacy_erasure, society, society_life, society_moderation
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase

SECRET='UNIQUE_PRIVATE_PERSONAL_482917'


class ErasureTests(InviteCase):
 def setUp(self):
  super().setUp();self.policy=rules.load()
  modern=patch.dict(os.environ,KLADOS_RULES=str(rules.DEFAULT_PATH));modern.start();self.addCleanup(modern.stop)
  society.set_paused(self.conn,self.policy,False,self.now,'synthetic');self.conn.commit()
  self.n=0

 def action(self,actor,data):
  self.n+=1
  result=society_life.apply_action(self.conn,self.policy,actor,0,data,self.now,
   action_key='test:erase:'+str(self.n),post_origin='live',limits=dict(activity_settings.DEFAULTS,institution=100))
  self.conn.commit();return result

 def seed(self):
  chat=self.action('alder',{'action':'conversation_invite','agent_id':'birch','topic':SECRET})['id']
  self.action('birch',{'action':'conversation_accept','conversation_id':chat})
  message=self.action('alder',{'action':'conversation_message','conversation_id':chat,'message':SECRET})['message_id']
  draft=self.action('alder',{'action':'artifact_create','title':'Private work','body':SECRET})
  self.conn.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('birch',0,%s,%s)",(SECRET,self.now))
  self.conn.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('birch',0,'UNRELATED PRIVATE MEMORY',%s)",(self.now,))
  self.conn.execute("INSERT INTO external_action_receipts VALUES ('alder','old-request',%s,%s,%s,%s)",('a'*64,Jsonb({'id':draft['id']}),Jsonb({'actions':[{'message':SECRET}],'raw':json.dumps({'body':SECRET})}),self.now))
  self.conn.execute("INSERT INTO society_turns(agent_id,tick,status,created_at,private) VALUES ('alder',0,'claimed',%s,%s)",(self.now,Jsonb({'phase':'ready','decision':{'actions':[{'action':'conversation_message','conversation_id':chat,'message':SECRET}]},'raw':SECRET})))
  self.conn.commit()
  return chat,message,draft

 def paused(self):
  society.set_paused(self.conn,self.policy,True,self.now,'synthetic maintenance');self.conn.commit()

 def apply(self,reference='request-1',terms=()):
  preview=privacy_erasure.erase(self.conn,'alder',self.now,operator='operator',reference=reference,terms=terms)
  result=privacy_erasure.erase(self.conn,'alder',self.now,operator='operator',reference=reference,terms=terms,
   apply=True,attest=True,expected_digest=preview.get('digest'))
  self.conn.commit();return result

 def test_live_erasure_masks_sources_private_copies_and_preserves_public_history(self):
  chat,message,draft=self.seed()
  public=self.action('alder',{'action':'artifact_create','title':'Public work','body':'LEGITIMATE PUBLIC HISTORY'})
  with patch('arena.society_moderation.initial_gate'):
   self.action('alder',{'action':'artifact_publish','artifact_id':public['id'],'version_id':public['version_id']})
  post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",(public['version_id'],)).fetchone()['post_id']
  society_moderation.apply_verdict(self.conn,self.policy,post,dict(codes=[],severity='none',evidence='',by='model',review_status='cleared'),self.now);self.conn.commit()
  before=list(self.conn.execute('SELECT * FROM society_agents ORDER BY id'))
  self.paused();result=self.apply()
  self.assertTrue(result['applied'])
  for table,field in [('society_private_messages','body'),('society_artifact_versions','body'),('society_conversations','topic')]:
   self.assertNotIn(SECRET,str(list(self.conn.execute('SELECT '+field+' FROM '+table))))
  for table in ('society_turns','external_action_receipts','society_notes','society_privacy_erasures'):
   self.assertNotIn(SECRET,str(list(self.conn.execute('SELECT * FROM '+table))))
  self.assertEqual(self.conn.execute("SELECT status FROM society_turns WHERE agent_id='alder'").fetchone()['status'],'failed')
  self.assertEqual(before,list(self.conn.execute('SELECT * FROM society_agents ORDER BY id')))
  self.assertEqual(creations.public_read(self.conn)['creations'][0]['body'],'LEGITIMATE PUBLIC HISTORY')
  self.assertEqual(founder_memory.notes_view(self.conn,'birch')['notes'][0]['text'],'UNRELATED PRIVATE MEMORY')
  self.assertEqual(society.clock(self.conn)['tick'],0)

 def test_immutable_guards_and_erased_draft_cannot_publish(self):
  chat,message,draft=self.seed()
  with self.assertRaises(RaiseException):
   with self.conn.transaction():self.conn.execute("UPDATE society_private_messages SET body='[erased]',risk='{}' WHERE id=%s",(message,))
  with self.assertRaises(RaiseException):
   with self.conn.transaction():self.conn.execute("UPDATE society_artifact_versions SET body='[erased]',title='[erased]' WHERE id=%s",(draft['version_id'],))
  self.paused();self.apply()
  with self.assertRaises(RaiseException):
   with self.conn.transaction():self.conn.execute("UPDATE society_private_messages SET body='Reintroduced' WHERE id=%s",(message,))
  society.set_paused(self.conn,self.policy,False,self.now,'synthetic');self.conn.commit()
  self.assertEqual(self.action('alder',{'action':'artifact_publish','artifact_id':draft['id'],'version_id':draft['version_id']})['error'],'artifact_unavailable')
  self.assertEqual(self.client.post('/api/agents/privacy/erase',json={}).status_code,404)

 def test_pause_fresh_cas_attestation_and_worker_quiescence_are_required(self):
  self.seed()
  with self.assertRaises(ValueError):privacy_erasure.erase(self.conn,'alder',self.now,operator='op',reference='one')
  self.conn.rollback();self.paused()
  p=privacy_erasure.erase(self.conn,'alder',self.now,operator='op',reference='one');self.conn.commit()
  with self.assertRaises(ValueError):privacy_erasure.erase(self.conn,'alder',self.now,operator='op',reference='one',apply=True,expected_digest=p['digest'])
  self.conn.rollback()
  with self.assertRaises(ValueError):privacy_erasure.erase(self.conn,'alder',self.now,operator='op',reference='one',apply=True,attest=True,expected_digest='0'*64)
  self.conn.rollback()
  with self.connection() as worker:
   worker.execute('SELECT pg_advisory_lock(73423189)')
   with self.assertRaises(ValueError):privacy_erasure.erase(self.conn,'alder',self.now,operator='op',reference='one')
   self.conn.rollback()

 def test_idempotency_manifest_reapplication_and_no_stale_permit(self):
  chat,message,draft=self.seed();self.paused();result=self.apply()
  manifest=self.conn.execute('SELECT manifest FROM society_privacy_erasures WHERE id=%s',(result['erasure_id'],)).fetchone()['manifest']
  self.assertNotIn(SECRET,json.dumps(manifest))
  self.assertTrue(self.apply()['replayed'])
  self.assertTrue(privacy_erasure.replay_manifest(self.conn,manifest,self.now,operator='op',reference='recovery-1',attest=True)['applied']);self.conn.commit()
  # Audit from an older transaction cannot authorize a later payload edit.
  with self.assertRaises(RaiseException):
   with self.conn.transaction():self.conn.execute("UPDATE society_artifact_versions SET body='[erased]',title='[erased]' WHERE id=%s",(draft['version_id'],))

 def test_approved_extra_terms_scrub_private_copy_without_erasing_public_record(self):
  chat,message,draft=self.seed()
  self.conn.execute("INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('cedar',0,'A separate record contains personal-reference-9921.',%s)",(self.now,));self.conn.commit()
  self.paused();self.apply(terms=['personal-reference-9921'])
  self.assertNotIn('personal-reference-9921',str(self.conn.execute("SELECT text FROM society_notes WHERE agent_id='cedar'").fetchall()))

 def test_pending_publication_erasure_cancels_queue_and_cannot_be_released(self):
  draft=self.action('alder',{'action':'artifact_create','title':'Not public yet','body':SECRET})
  with patch('arena.society_moderation.initial_gate'):
   self.action('alder',{'action':'artifact_publish','artifact_id':draft['id'],'version_id':draft['version_id']})
  post=self.conn.execute("SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",(draft['version_id'],)).fetchone()['post_id']
  society_moderation.apply_verdict(self.conn,self.policy,post,dict(codes=['REVIEW_REQUIRED'],severity='grave',evidence=SECRET,by='model',review_status='withheld'),self.now);self.conn.commit()
  self.paused();self.apply()
  self.assertNotIn(SECRET,str(self.conn.execute('SELECT * FROM society_posts WHERE id=%s',(post,)).fetchone()))
  self.assertNotIn(SECRET,str(self.conn.execute('SELECT * FROM society_institution_texts WHERE post_id=%s',(post,)).fetchone()))
  self.assertEqual(self.conn.execute('SELECT status FROM society_posts WHERE id=%s',(post,)).fetchone()['status'],'withheld')
  self.assertEqual(society_moderation.review_queue(self.conn),[])
  self.assertNotIn(SECRET,str(self.conn.execute('SELECT * FROM society_findings WHERE post_id=%s',(post,)).fetchall()))
  with self.assertRaises(RaiseException):
   with self.conn.transaction():self.conn.execute("UPDATE society_posts SET status='published',flagged=false WHERE id=%s",(post,))

 def test_manifest_wrong_world_or_public_target_refuses_atomically(self):
  chat,message,draft=self.seed();self.paused();result=self.apply()
  manifest=self.conn.execute('SELECT manifest FROM society_privacy_erasures WHERE id=%s',(result['erasure_id'],)).fetchone()['manifest']
  bad=dict(manifest,world='0'*64)
  with self.assertRaises(ValueError):privacy_erasure.replay_manifest(self.conn,bad,self.now,operator='op',reference='bad-world',attest=True)
  self.assertIsNone(self.conn.execute("SELECT 1 FROM society_privacy_erasures WHERE reference='bad-world'").fetchone())
  self.conn.commit()

 def test_targeted_erasure_preserves_other_private_messages_and_cannot_target_public_work(self):
  chat,message,draft=self.seed()
  other=self.action('alder',{'action':'conversation_message','conversation_id':chat,'message':'UNRELATED AUTHOR MESSAGE'})['message_id']
  self.paused()
  targets=[{'table':'society_private_messages','id':message}]
  preview=privacy_erasure.erase(self.conn,'alder',self.now,operator='op',reference='targeted',targets=targets)
  privacy_erasure.erase(self.conn,'alder',self.now,operator='op',reference='targeted',targets=targets,
   expected_digest=preview['digest'],apply=True,attest=True);self.conn.commit()
  self.assertEqual(self.conn.execute('SELECT body FROM society_private_messages WHERE id=%s',(other,)).fetchone()['body'],'UNRELATED AUTHOR MESSAGE')
  self.assertNotIn(SECRET,str(self.conn.execute('SELECT * FROM society_artifact_versions').fetchall()))

 def test_erased_latest_goal_never_reactivates_an_older_version(self):
  self.seed()
  for n,text in enumerate(('UNRELATED OLD GOAL',SECRET)):
   self.conn.execute("INSERT INTO society_goal_events(agent_id,goal_key,text,status,tick,created_at,event_key) VALUES ('birch','fixed-key',%s,'active',0,%s,%s)",(text,self.now,'test:goal:'+str(n)))
  self.conn.commit();self.paused();self.apply()
  self.assertEqual(founder_memory.goals_view(self.conn,'birch')['current'],[])

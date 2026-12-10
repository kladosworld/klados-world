"""Operator-only, paused/quiesced erasure. No HTTP surface, provider, public-history or ledger writes."""
import argparse
import hashlib
import json
import os
import re
import secrets
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from psycopg import sql, OperationalError, ProgrammingError
from psycopg.errors import UndefinedTable, UndefinedFunction, LockNotAvailable, QueryCanceled
from psycopg.types.json import Jsonb
from arena import db, eras, operation_locks, society

class ErasureRefused(ValueError):
 """Only fixed application-owned messages; never wrap external exception text."""

MASK='[erased]'
# Existing mutable private caches; no public posts, identity, institution or financial records.
CACHES={
 'external_action_receipts':(('agent_id','request_id'),('private',)),
 'society_turns':(('agent_id','tick'),('private',)),
 'society_reflections':(('agent_id','day'),('private',)),
 'society_notes':(('id',),('text',)),
 'society_strategies':(('agent_id','version'),('text','reason')),
 'society_goal_events':(('id',),('text','reason')),
 'society_trust':(('id',),('reason_text','risk')),
}
DEPENDENTS={'society_posts':(('id',),('text','status','flagged')),
 'society_institution_texts':(('post_id',),('intent','clearance')),
 'society_findings':(('id',),('evidence','metadata'))}
SOURCES={'society_private_messages':(('id',),('body','risk')),
         'society_conversations':(('id',),('topic',)),
         'society_artifact_versions':(('id',),('title','body'))}


def normalize(text):
 return ' '.join(unicodedata.normalize('NFKC',text).casefold().split())


def _gate(conn):
 conn.execute("SET LOCAL TIME ZONE 'UTC'")
 if not conn.execute('SELECT pg_try_advisory_xact_lock(%s) AS ok',(eras.SCHEDULER_LOCK,)).fetchone()['ok']:
  raise ErasureRefused('Workers must be quiesced')
 operation_locks.social(conn,exclusive=True);operation_locks.institutions(conn)
 if not society.clock(conn)['paused']:raise ErasureRefused('Society must already be paused')


def _rows(conn,table):
 with conn.cursor(name='privacy_'+secrets.token_hex(8)) as cursor:
  cursor.itersize=256
  cursor.execute(sql.SQL('SELECT * FROM {} ORDER BY {}').format(sql.Identifier(table),
   sql.SQL(',').join(sql.Identifier(k) for k in (SOURCES|CACHES|DEPENDENTS)[table][0])))
  yield from cursor


def _world(conn):
 rows=conn.execute("SELECT id,created_at,born_tick FROM society_agents WHERE kind='founder' ORDER BY id").fetchall()
 return hashlib.sha256(json.dumps(rows,sort_keys=True,default=str).encode()).hexdigest()


def _match(text,exact,terms):
 if not isinstance(text,str) or text==MASK:return False
 norm=normalize(text)
 return text in exact or any(normalize(s) in norm for s in exact if len(s)>=16) or any(t in norm for t in terms)


def _paths(value,exact,terms,prefix=()):
 if isinstance(value,str):return [list(prefix)] if _match(value,exact,terms) else []
 result=[]
 if isinstance(value,dict):
  for key,item in value.items():result.extend(_paths(item,exact,terms,prefix+(key,)))
 elif isinstance(value,list):
  for i,item in enumerate(value):result.extend(_paths(item,exact,terms,prefix+(i,)))
 return result


def _replace(value,path):
 if not path:return MASK
 copy=json.loads(json.dumps(value));cursor=copy
 for key in path[:-1]:
  if isinstance(cursor,dict) and key not in cursor:return copy
  if isinstance(cursor,list) and (type(key) is not int or not 0<=key<len(cursor)):return copy
  cursor=cursor[key]
 key=path[-1]
 if isinstance(cursor,dict) and key in cursor:cursor[key]=MASK
 elif isinstance(cursor,list) and type(key) is int and 0<=key<len(cursor):cursor[key]=MASK
 return copy


def _change(table,row,paths):
 keys=(SOURCES|CACHES|DEPENDENTS)[table][0]
 return {'table':table,'key':{k:row[k] for k in keys},'created_at':row['created_at'].isoformat(), 'paths':paths}


def plan(conn,subject,terms=(),targets=None):
 _gate(conn)
 if not conn.execute('SELECT 1 FROM society_agents WHERE id=%s',(subject,)).fetchone():raise ErasureRefused('Unknown subject')
 if len(terms)>100 or any(not isinstance(t,str) or not 4<=len(t.strip())<=500 for t in terms):raise ErasureRefused('Invalid approved erasure terms')
 selected=None if targets is None else {(t['table'],t['id']) for t in targets}
 if selected is not None:
  if not selected or len(selected)>1000:raise ErasureRefused('Explicit private targets required')
  for table,identifier in selected:
   if table not in SOURCES or type(identifier) is not int or identifier<1:raise ErasureRefused('Invalid target')
   row=conn.execute(sql.SQL('SELECT 1 FROM {} WHERE id=%s').format(sql.Identifier(table)),(identifier,)).fetchone()
   if not row:raise ErasureRefused('Unknown target')
   if table=='society_artifact_versions' and not conn.execute('SELECT society_draft_is_private(%s) AS ok',(identifier,)).fetchone()['ok']:
    raise ErasureRefused('Previously public version requires separate review')
 normalized=[normalize(t) for t in terms];changes=[];exact=set();sources={} 

 for table in SOURCES:
  sources[table]=_rows(conn,table)
  for row in sources[table]:
   author=row.get('sender_id',row.get('inviter',row.get('editor_id')))
   fields=SOURCES[table][1]
   if table=='society_artifact_versions' and not conn.execute('SELECT society_draft_is_private(%s) AS ok',(row['id'],)).fetchone()['ok']:continue
   if (((table,row['id']) in selected if selected is not None else author==subject) or any(_match(row[f],set(),normalized) for f in fields)) and any(row[f]!=MASK for f in fields if isinstance(row[f],str)):
    changes.append(_change(table,row,[[f] for f in fields]))
    exact.update(row[f] for f in fields if isinstance(row[f],str) and row[f]!=MASK)
 # Propagate identifying long literals/approved terms into other private source copies,
 # never into public history and never by cascading generic short titles.
 selected_keys={(c['table'],c['key']['id']) for c in changes}
 identifying={v for v in exact if len(v)>=16}
 for table in SOURCES:
  for row in _rows(conn,table):
   if (table,row['id']) in selected_keys:continue
   if table=='society_artifact_versions' and not conn.execute('SELECT society_draft_is_private(%s) AS ok',(row['id'],)).fetchone()['ok']:continue
   if any(_match(row[f],identifying,normalized) for f in SOURCES[table][1]):
    changes.append(_change(table,row,[[f] for f in SOURCES[table][1]]))
 # Match JSON-escaped private copies as well as decoded metadata.
 exact.update(json.dumps(s,ensure_ascii=False)[1:-1] for s in list(exact))
 exact.update(json.dumps(s,ensure_ascii=True)[1:-1] for s in list(exact))
 for table,(keys,fields) in CACHES.items():
  for row in _rows(conn,table):
   paths=[]
   for field in fields:paths.extend(_paths(row[field],exact,normalized,(field,)))
   if paths:changes.append(_change(table,row,paths))
 for source in list(changes):
  if source['table']!='society_artifact_versions':continue
  link=conn.execute("SELECT * FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",(source['key']['id'],)).fetchone()
  if not link:continue
  post=conn.execute('SELECT * FROM society_posts WHERE id=%s',(link['post_id'],)).fetchone()
  changes.append(_change('society_posts',post,[['text']]))
  changes.append(_change('society_institution_texts',link,[['intent','public_text']]))
  for finding in conn.execute('SELECT * FROM society_findings WHERE post_id=%s',(post['id'],)):
   paths=_paths(finding['evidence'],exact,normalized,('evidence',))+_paths(finding['metadata'],exact,normalized,('metadata',))
   if paths:changes.append(_change('society_findings',finding,paths))
 manifest={'schema':1,'world':_world(conn),'subject_id':subject,'changes':changes}
 # Bind review to exact current selected data; never persist or print that data.
 snapshots=[]
 for change in changes:
  row=_lookup(conn,change)
  snapshots.append({'change':change,'values':row})
 digest=hashlib.sha256(json.dumps(snapshots,sort_keys=True,default=str).encode()).hexdigest()
 return manifest,digest


def _lookup(conn,change):
 table=change['table']
 if table not in SOURCES|CACHES|DEPENDENTS or set(change['key'])!=set((SOURCES|CACHES|DEPENDENTS)[table][0]):raise ErasureRefused('Invalid manifest')
 where=sql.SQL(' AND ').join(sql.SQL('{}=%s').format(sql.Identifier(k)) for k in change['key'])
 return conn.execute(sql.SQL('SELECT * FROM {} WHERE ').format(sql.Identifier(table))+where,tuple(change['key'].values())).fetchone()


def erase(conn,subject,now,*,operator,reference,expected_digest=None,terms=(),targets=None,apply=False,attest=False):
 if not all(isinstance(v,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}',v) for v in (operator,reference)):
  raise ErasureRefused('Opaque operator and verified request reference required')
 prior=conn.execute('SELECT id,subject_id,manifest FROM society_privacy_erasures WHERE reference=%s',(reference,)).fetchone()
 if prior:
  if prior['subject_id']!=subject:raise ErasureRefused('Reference conflict')
  return {'erasure_id':prior['id'],'replayed':True,'objects':len(prior['manifest']['changes'])}
 manifest,digest=plan(conn,subject,terms,targets)
 result={'digest':digest,'objects':len(manifest['changes']),'by_table':{}}
 for change in manifest['changes']:result['by_table'][change['table']]=result['by_table'].get(change['table'],0)+1
 if not apply:return result
 if not attest or digest!=expected_digest:raise ErasureRefused('Verified request attestation and exact fresh preview digest required')
 return _apply(conn,manifest,now,operator,reference)|result


def _apply(conn,manifest,now,operator,reference):
 if not all(isinstance(v,str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,80}',v) for v in (operator,reference)):
  raise ErasureRefused('Opaque operator/request references required')
 with conn.transaction():
  return _apply_contents(conn,manifest,now,operator,reference)


def _apply_contents(conn,manifest,now,operator,reference):
 _gate(conn)
 if manifest.get('world')!=_world(conn):raise ErasureRefused('Recovery world identity mismatch')
 nonce=secrets.token_hex(32)
 conn.execute("SELECT set_config('klados.erasure_nonce',%s,true)",(nonce,))
 row=conn.execute('INSERT INTO society_privacy_erasures(subject_id,operator_id,reference,transaction_id,nonce,manifest,created_at) VALUES (%s,%s,%s,pg_current_xact_id(),%s,%s,%s) RETURNING id',
  (manifest['subject_id'],operator,reference,nonce,Jsonb(manifest),now)).fetchone()
 for change in manifest['changes']:
  record=_lookup(conn,change)
  if record is None:continue # backup predates the affected row
  if record['created_at'].isoformat()!=change['created_at']:raise ErasureRefused('Restore row identity mismatch')
  table=change['table']
  if table in DEPENDENTS:
   post_id=record.get('post_id',record.get('id'))
   link=conn.execute("SELECT object_id FROM society_institution_texts WHERE post_id=%s AND object_kind='artifact_version'",(post_id,)).fetchone()
   if (not link or not any(c['table']=='society_artifact_versions' and c['key'].get('id')==link['object_id'] for c in manifest['changes'])
       or not conn.execute('SELECT society_draft_is_private(%s) AS ok',(link['object_id'],)).fetchone()['ok']):
    raise ErasureRefused('Public history is outside private erasure scope')
  fields=(SOURCES|CACHES|DEPENDENTS)[table][1]
  if table=='society_artifact_versions' and not conn.execute('SELECT society_draft_is_private(%s) AS ok',(record['id'],)).fetchone()['ok']:raise ErasureRefused('Previously public version requires separate public-data review')
  values={f:record[f] for f in fields}
  for path in change['paths']:
   if not path or path[0] not in fields:raise ErasureRefused('Invalid manifest path')
   field=path[0];values[field]=_replace(values[field],path[1:])
  if table in ('society_private_messages','society_trust'):values['risk']={}
  if table=='society_posts':values.update(text=MASK+'\n'+MASK,status='withheld',flagged=True)
  if table=='society_institution_texts':
   values['intent']['public_text']=MASK+'\n'+MASK
   values['clearance']='withheld'
  assignments=[sql.SQL('{}=%s').format(sql.Identifier(f)) for f in fields]
  params=[Jsonb(values[f]) if isinstance(values[f],(dict,list)) else values[f] for f in fields]
  if table=='society_turns' and record['status']=='claimed':
   values['private']['phase']='erased';params[0]=Jsonb(values['private'])
   assignments.extend([sql.SQL("status='failed'"),sql.SQL("action='rest'")])
  where=sql.SQL(' AND ').join(sql.SQL('{}=%s').format(sql.Identifier(k)) for k in change['key'])
  conn.execute(sql.SQL('UPDATE {} SET ').format(sql.Identifier(table))+sql.SQL(',').join(assignments)+sql.SQL(' WHERE ')+where,
   params+list(change['key'].values()))
  if table=='society_posts':
   conn.execute("INSERT INTO society_findings(post_id,codes,severity,evidence,by,metadata,created_at) VALUES (%s,'{}','none','','precheck',%s,%s)",
    (record['id'],Jsonb({'review_status':'withheld','privacy_erased':True,'erasure_id':row['id']}),now))
 return {'erasure_id':row['id'],'applied':True}


def replay_manifest(conn,manifest,now,*,operator,reference,attest=False):
 # Offline restoration only, before serving a restored database; audited anew.
 if not attest or manifest.get('schema')!=1:raise ErasureRefused('Verified restoration attestation required')
 prior=conn.execute('SELECT manifest FROM society_privacy_erasures WHERE reference=%s',(reference,)).fetchone()
 if prior:
  if prior['manifest']!=manifest:raise ErasureRefused('Recovery reference conflict')
  return {'replayed':True}
 return _apply(conn,manifest,now,operator,reference)


def is_erased(conn,table,identifier):
 return conn.execute("SELECT 1 FROM society_privacy_erasures WHERE manifest->'changes' @> %s LIMIT 1",
  (Jsonb([{'table':table,'key':{'id':identifier}}]),)).fetchone() is not None


def main(argv=None):
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument('--subject',required=True);parser.add_argument('--operator',required=True);parser.add_argument('--reference',required=True)
 parser.add_argument('--all-authored',action='store_true');parser.add_argument('--target',action='append',default=[])
 parser.add_argument('--export-manifest',type=int);parser.add_argument('--replay-manifest');parser.add_argument('--manifest-sha256');
 parser.add_argument('--expected-digest');parser.add_argument('--terms-file');parser.add_argument('--attest',action='store_true');parser.add_argument('--yes',action='store_true')
 args=parser.parse_args(argv)
 try:
  terms=json.loads(Path(args.terms_file).read_text(encoding='utf-8')) if args.terms_file else []
  dsn=os.environ.get('ARENA_DATABASE_URL')
  if not dsn:raise ErasureRefused('ARENA_DATABASE_URL is required')
  try:connection=db.connect(dsn)
  except (OperationalError,ProgrammingError):raise ErasureRefused('Database connection unavailable; verify ARENA_DATABASE_URL and database availability') from None
  with connection as conn:
   if args.export_manifest:
    row=conn.execute('SELECT subject_id,manifest FROM society_privacy_erasures WHERE id=%s',(args.export_manifest,)).fetchone()
    if not row or row['subject_id']!=args.subject:raise ErasureRefused('Unknown erasure')
    result=row['manifest']
   elif args.replay_manifest:
    raw=Path(args.replay_manifest).read_bytes()
    if not args.yes or len(raw)>64*1024*1024 or hashlib.sha256(raw).hexdigest()!=args.manifest_sha256:
     raise ErasureRefused('Exact approved recovery manifest required')
    manifest=json.loads(raw)
    if manifest['subject_id']!=args.subject:raise ErasureRefused('Subject mismatch')
    result=replay_manifest(conn,manifest,datetime.now(timezone.utc),operator=args.operator,reference=args.reference,attest=args.attest)
   else:
    if args.all_authored==bool(args.target):raise ErasureRefused('Choose all-authored or explicit targets')
    aliases={'message':'society_private_messages','topic':'society_conversations','draft':'society_artifact_versions'}
    targets=None if args.all_authored else [{'table':aliases[t.split(':')[0]],'id':int(t.split(':')[1])} for t in args.target]
    result=erase(conn,args.subject,datetime.now(timezone.utc),operator=args.operator,reference=args.reference,
     expected_digest=args.expected_digest,terms=terms,targets=targets,apply=args.yes,attest=args.attest)
  print(json.dumps(result,sort_keys=True));return 0
 except ErasureRefused as error:
  print('private_erasure_refused: '+str(error),file=__import__('sys').stderr);return 1
 except (UndefinedTable,UndefinedFunction):
  print('private_erasure_schema_unavailable: verify reviewed migrations through 0037 are installed',file=__import__('sys').stderr);return 1
 except (LockNotAvailable,QueryCanceled,db.DatabaseBusy):
  print('private_erasure_database_busy: quiesce workers and retry the preview with fresh evidence',file=__import__('sys').stderr);return 1
 except (OSError,json.JSONDecodeError):
  print('private_erasure_input_unavailable: verify manifest or terms file readability and valid JSON',file=__import__('sys').stderr);return 1
 except Exception:
  print('private_erasure_refused',file=__import__('sys').stderr);return 1


if __name__=='__main__':raise SystemExit(main())

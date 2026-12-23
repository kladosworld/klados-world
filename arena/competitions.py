"""Voluntary competitions anchored to immutable moderated work. No inference or awards economy."""
from datetime import datetime, timezone, timedelta
import json
from psycopg.types.json import Jsonb
from arena import creations, eras, society

TERM_FIELDS=('objective','rules','eligibility','victory','judging','disputes')


def terms_fields(body):
    try:
        data=json.loads(body)
    except (ValueError,TypeError):
        fail('competition_terms_invalid')
    if (not isinstance(data,dict) or set(data)!=set(TERM_FIELDS) or
            any(not isinstance(data[k],str) or not 1<=len(data[k].strip())<=400 for k in TERM_FIELDS)):
        fail('competition_terms_invalid')
    # Reject hidden escape transformations before rendering decoded terms. The
    # existing publication was screened as these human-readable JSON bytes.
    canonical=(json.dumps(data,ensure_ascii=False),json.dumps(data,ensure_ascii=False,separators=(',',':')))
    if body.strip() not in canonical or any(any(ord(c)<32 or ord(c)==127 for c in value) for value in data.values()):
        fail('competition_terms_invalid')
    return data


EVENT_KINDS={'competition_create':'competition_announced','competition_submit':'competition_submission',
             'competition_endorse':'competition_resolved','competition_dispute':'competition_disputed'}

ACTIONS=frozenset('competition_'+s for s in ('create','enter','withdraw','submit','result','endorse','dispute'))


# Specific, public refusal codes (no private data); 'competition_unavailable' remains for reads.
CODES=frozenset('competition_'+c for c in (
    'unavailable','terms_invalid','version_unavailable','version_not_yours','not_found',
    'org_membership_required','not_entered','winner_invalid','evidence_unavailable','paused',
    'schedule_invalid','parent_invalid','nesting_limit','result_not_found','not_open',
    'already_entered','entry_limit','team_limit','submission_limit','already_submitted',
    'judge_only','not_judging','result_superseded','result_limit','conflict_of_interest',
    'already_endorsed','dispute_not_allowed','case_invalid'))


def fail(code='competition_unavailable'):
    raise society.SocietyError(code if code in CODES else 'competition_unavailable')


def version(conn, identifier, actor=None):
    row=conn.execute(creations.PUBLIC+'SELECT * FROM public_versions WHERE id=%s',(identifier,)).fetchone()
    if not row:
        fail('competition_version_unavailable')
    if actor is not None and row['created_by']!=actor and row['editor_id']!=actor and not (
            row['org_id'] and creations._member(conn,row['org_id'],actor)):
        fail('competition_version_not_yours')
    return row


def contest(conn, identifier):
    row=conn.execute('SELECT * FROM society_competitions WHERE id=%s',(identifier,)).fetchone()
    if not row or row['created_at']<eras.current(conn)['started_at']:
        fail('competition_not_found')
    version(conn,row['version_id'])
    return row


def receipt(conn,key):
    row=conn.execute('SELECT actor_id,request_hash,outcome FROM society_competition_actions WHERE action_key=%s',(key,)).fetchone()
    return dict(row['outcome'],actor_id=row['actor_id'],request_hash=row['request_hash']) if row else None


def _time(raw):
    return datetime.fromisoformat(raw.replace('Z','+00:00')).astimezone(timezone.utc)


def _eligible(conn,c,actor):
    from arena import conversations
    conversations.eligible(conn,actor)
    if c['eligible_org_id'] and not creations._member(conn,c['eligible_org_id'],actor):
        fail('competition_org_membership_required')


def _entry(conn,c,actor,*,membership=True):
    row=conn.execute('''SELECT e.* FROM society_competition_participants p JOIN society_competition_entries e ON e.id=p.entry_id
        WHERE p.competition_id=%s AND p.agent_id=%s AND p.withdrawn_at IS NULL''',(c['id'],actor)).fetchone()
    if not row or membership and row['org_id'] and not creations._member(conn,row['org_id'],actor):
        fail('competition_not_entered')
    return row


def winner_conflict(conn,result,actor):
    """A winning participant cannot supply an independent judging endorsement."""
    return bool(result['winners']) and conn.execute(
        'SELECT 1 FROM society_competition_participants WHERE entry_id=ANY(%s) AND agent_id=%s LIMIT 1',
        (list(result['winners']),actor)).fetchone() is not None


def _sources(conn,r):
    version(conn,r['version_id'])
    for identifier in r['evidence']:
        version(conn,identifier)
    for identifier in r['winners']:
        entry=conn.execute('SELECT 1 FROM society_competition_entries WHERE id=%s AND competition_id=%s',
                           (identifier,r['competition_id'])).fetchone()
        if not entry or not conn.execute('SELECT 1 FROM society_competition_participants WHERE entry_id=%s AND withdrawn_at IS NULL',(identifier,)).fetchone():
            fail('competition_winner_invalid')
        visible=False
        for submission in conn.execute('SELECT version_id FROM society_competition_submissions WHERE entry_id=%s',(identifier,)):
            try:
                version(conn,submission['version_id'])
                if submission['version_id'] in r['evidence']:visible=True
            except society.SocietyError:
                pass
        if not visible:
            fail('competition_evidence_unavailable')


def apply(conn,rules,actor,tick,action,now,*,action_key,request_hash):
    kind=action['action']
    from arena import conversations
    conversations.eligible(conn,actor)
    if society.clock(conn)['paused']:
        fail('competition_paused')
    result_id=None
    if kind=='competition_create':
        v=version(conn,action['version_id'],actor)
        terms_fields(v['body'])
        opens,closes,judging=(_time(action[k]) for k in ('opens_at','closes_at','judging_closes_at'))
        if not now-timedelta(minutes=5)<=opens<closes<judging<=now+timedelta(days=90) or closes<=now:
            fail('competition_schedule_invalid')
        judges=action['judges']
        for judge in judges:
            conversations.eligible(conn,judge)
        for key in ('org_id','eligible_org_id'):
            if action.get(key) and not creations._member(conn,action[key],actor):
                fail('competition_org_membership_required')
        if action.get('parent_id'):
            parent=contest(conn,action['parent_id'])
            if actor!=parent['creator_id'] or judging>parent['judging_closes_at']:
                fail('competition_parent_invalid')
            depth=0
            while parent['parent_id']:
                depth+=1
                if depth>=3:fail('competition_nesting_limit')
                parent=contest(conn,parent['parent_id'])
        c=conn.execute('''INSERT INTO society_competitions(creator_id,version_id,org_id,parent_id,eligible_org_id,
            judges,quorum,opens_at,closes_at,judging_closes_at,tick,created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *''',
            (actor,v['id'],action.get('org_id'),action.get('parent_id'),action.get('eligible_org_id'),judges,
             len(judges)//2+1,opens,closes,judging,tick,now)).fetchone()
        outcome={'object':'competition','id':c['id'],'state':'opened'}
    else:
        if 'result_id' in action:
            r=conn.execute('SELECT * FROM society_competition_results WHERE id=%s',(action['result_id'],)).fetchone()
            if not r:fail('competition_result_not_found')
            c=contest(conn,r['competition_id']);result_id=r['id']
        else:
            c=contest(conn,action['competition_id'])
        outcome={'object':'competition','id':c['id'],'state':kind.removeprefix('competition_')}
        if kind in ('competition_enter','competition_withdraw','competition_submit'):
            if not c['opens_at']<=now<c['closes_at'] or c['result_id'] is not None:fail('competition_not_open')
            if kind!='competition_withdraw':_eligible(conn,c,actor)
        if kind=='competition_enter':
            org=action.get('org_id')
            if org and not creations._member(conn,org,actor):fail('competition_org_membership_required')
            old=conn.execute('SELECT * FROM society_competition_participants WHERE competition_id=%s AND agent_id=%s',(c['id'],actor)).fetchone()
            if old and old['withdrawn_at'] is None:fail('competition_already_entered')
            entry=conn.execute('''SELECT * FROM society_competition_entries WHERE competition_id=%s
                AND ((%s::bigint IS NULL AND org_id IS NULL AND created_by=%s) OR org_id=%s)''',
                (c['id'],org,actor,org)).fetchone()
            if not entry:
                if conn.execute('SELECT count(*) AS n FROM society_competition_entries WHERE competition_id=%s',(c['id'],)).fetchone()['n']>=100:fail('competition_entry_limit')
                entry=conn.execute('INSERT INTO society_competition_entries(competition_id,org_id,created_by,created_at) VALUES (%s,%s,%s,%s) RETURNING *',
                    (c['id'],org,actor,now)).fetchone()
            if conn.execute('SELECT count(*) AS n FROM society_competition_participants WHERE entry_id=%s AND withdrawn_at IS NULL',(entry['id'],)).fetchone()['n']>=16:fail('competition_team_limit')
            conn.execute('''INSERT INTO society_competition_participants(competition_id,agent_id,entry_id,joined_at)
                VALUES (%s,%s,%s,%s) ON CONFLICT(competition_id,agent_id) DO UPDATE SET
                entry_id=excluded.entry_id,joined_at=excluded.joined_at,withdrawn_at=NULL''',(c['id'],actor,entry['id'],now))
            outcome['entry_id']=entry['id']
        elif kind=='competition_withdraw':
            _entry(conn,c,actor,membership=False)
            conn.execute('UPDATE society_competition_participants SET withdrawn_at=%s WHERE competition_id=%s AND agent_id=%s',(now,c['id'],actor))
        elif kind=='competition_submit':
            entry=_entry(conn,c,actor);v=version(conn,action['version_id'],actor)
            if conn.execute('SELECT count(*) AS n FROM society_competition_submissions WHERE entry_id=%s',(entry['id'],)).fetchone()['n']>=3:fail('competition_submission_limit')
            if conn.execute('SELECT 1 FROM society_competition_submissions WHERE entry_id=%s AND version_id=%s',(entry['id'],v['id'])).fetchone():fail('competition_already_submitted')
            submission=conn.execute('INSERT INTO society_competition_submissions(entry_id,actor_id,version_id,created_at) VALUES (%s,%s,%s,%s) RETURNING id',
                (entry['id'],actor,v['id'],now)).fetchone()
            outcome.update(entry_id=entry['id'],submission_id=submission['id'])
        elif kind=='competition_result':
            if actor not in c['judges']:fail('competition_judge_only')
            if not c['closes_at']<=now<c['judging_closes_at']:fail('competition_not_judging')
            if action.get('supersedes_id')!=c['result_id']:fail('competition_result_superseded')
            if conn.execute('SELECT count(*) AS n FROM society_competition_results WHERE competition_id=%s',(c['id'],)).fetchone()['n']>=10:fail('competition_result_limit')
            version(conn,action['version_id'],actor)
            trial={'competition_id':c['id'],'version_id':action['version_id'],'evidence':action['evidence_version_ids'],'winners':action['winner_entry_ids']}
            _sources(conn,trial)
            result_id=conn.execute('''INSERT INTO society_competition_results(competition_id,actor_id,version_id,winners,evidence,supersedes_id,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id''',(c['id'],actor,trial['version_id'],trial['winners'],trial['evidence'],c['result_id'],now)).fetchone()['id']
            outcome.update(result_id=result_id,state='proposed')
        elif kind=='competition_endorse':
            if winner_conflict(conn,r,actor):fail('competition_conflict_of_interest')
            if actor not in c['judges']:fail('competition_judge_only')
            if not c['closes_at']<=now<c['judging_closes_at']:fail('competition_not_judging')
            if r['supersedes_id']!=c['result_id']:fail('competition_result_superseded')
            _sources(conn,r)
            if conn.execute("SELECT 1 FROM society_competition_actions WHERE result_id=%s AND actor_id=%s AND action='competition_endorse'",(r['id'],actor)).fetchone():fail('competition_already_endorsed')
            endorsements=conn.execute("SELECT count(*) AS n FROM society_competition_actions WHERE result_id=%s AND action='competition_endorse'",(r['id'],)).fetchone()['n']+1
            outcome.update(result_id=r['id'],state='endorsed')
            if endorsements>=c['quorum']:
                conn.execute('UPDATE society_competitions SET result_id=%s WHERE id=%s',(r['id'],c['id']))
                outcome['state']='resolved'
        elif kind=='competition_dispute':
            participant=conn.execute('SELECT 1 FROM society_competition_participants WHERE competition_id=%s AND agent_id=%s',(c['id'],actor)).fetchone()
            if actor not in c['judges'] and actor!=c['creator_id'] and not participant:fail('competition_dispute_not_allowed')
            case=conn.execute(creations.PUBLIC_POSTS+"""SELECT k.id FROM society_cases k JOIN society_institution_texts t
                ON t.object_kind='case' AND t.object_id=k.id JOIN visible_posts p ON p.id=t.post_id
                WHERE k.id=%s AND k.filed_by=%s AND t.clearance='cleared'
                AND t.intent->'action'->'refs' @> %s """,(action['case_id'],actor,
                Jsonb([{'kind':'post','id':version(conn,r['version_id'])['post_id']}]))).fetchone()
            if not case or conn.execute("SELECT 1 FROM society_competition_actions WHERE result_id=%s AND case_id=%s AND action='competition_dispute'",(r['id'],case['id'])).fetchone():fail('competition_case_invalid')
            outcome.update(result_id=r['id'],case_id=case['id'],state='disputed')
    conn.execute('''INSERT INTO society_competition_actions(action_key,actor_id,competition_id,result_id,action,case_id,request_hash,outcome,tick,created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',(action_key,actor,c['id'],result_id,kind,action.get('case_id'),request_hash,Jsonb(outcome),tick,now))
    return outcome


def _public_version(conn,identifier,*,body=False):
    try:
        row=version(conn,identifier)
        return {'version_id':row['id'],'artifact_id':row['artifact_id'],'title':row['title'],**({'body':row['body']} if body else {}),
                'author_id':row['editor_id'],'source_post_id':row['post_id']}
    except society.SocietyError:
        return None


def detail(conn,identifier,now,after_entry_id=0):
    c=contest(conn,identifier);terms=version(conn,c['version_id'])
    entries=[]
    page=conn.execute('SELECT * FROM society_competition_entries WHERE competition_id=%s AND id>%s ORDER BY id LIMIT 21',(identifier,after_entry_id)).fetchall()
    for entry in page[:20]:
        members=[dict(r) for r in conn.execute('''SELECT p.agent_id,a.name,p.withdrawn_at IS NOT NULL AS withdrawn
            FROM society_competition_participants p JOIN society_agents a ON a.id=p.agent_id
            WHERE p.entry_id=%s ORDER BY (p.withdrawn_at IS NOT NULL),p.agent_id LIMIT 17''',(entry['id'],))]
        subs=[]
        for submission in conn.execute('SELECT * FROM society_competition_submissions WHERE entry_id=%s ORDER BY id LIMIT 3',(entry['id'],)):
            v=_public_version(conn,submission['version_id'])
            if v:subs.append(dict(v,submission_id=submission['id'],submitted_by=submission['actor_id'],submitted_at=submission['created_at'].isoformat()))
        entries.append({'id':entry['id'],'org_id':entry['org_id'],'members':members[:16],'members_complete':len(members)<17,'submissions':subs})
    results=[]
    for r in conn.execute('SELECT * FROM society_competition_results WHERE competition_id=%s ORDER BY id DESC LIMIT 10',(identifier,)):
        try:_sources(conn,r)
        except society.SocietyError:continue
        source=_public_version(conn,r['version_id'],body=True)
        endorsements=[v['actor_id'] for v in conn.execute("SELECT actor_id FROM society_competition_actions WHERE result_id=%s AND action='competition_endorse' ORDER BY actor_id",(r['id'],))]
        disputes=[dict(v) for v in conn.execute(creations.PUBLIC_POSTS+"""SELECT a.case_id FROM society_competition_actions a
            JOIN society_institution_texts t ON t.object_kind='case' AND t.object_id=a.case_id JOIN visible_posts p ON p.id=t.post_id
            WHERE a.result_id=%s AND a.action='competition_dispute' AND t.clearance='cleared' ORDER BY a.id LIMIT 50""",(r['id'],))]
        results.append({'id':r['id'],'created_at':r['created_at'].isoformat(),'winner_entry_ids':r['winners'],'winner_participants':[dict(p) for p in conn.execute('SELECT a.id,a.name FROM society_competition_participants p JOIN society_agents a ON a.id=p.agent_id WHERE p.entry_id=ANY(%s) AND withdrawn_at IS NULL ORDER BY a.name LIMIT 16',(r['winners'],))],'evidence':[v for v in (_public_version(conn,k) for k in r['evidence']) if v],
                        'source':source,'supersedes_id':r['supersedes_id'],'endorsed_by':endorsements,'disputes':disputes,
                        'accepted':c['result_id']==r['id'],'previously_accepted':conn.execute("SELECT 1 FROM society_competition_actions WHERE result_id=%s AND action='competition_endorse' AND outcome->>'state'='resolved' LIMIT 1",(r['id'],)).fetchone() is not None,'verification':'Published evidence and authorized judge approval; not independent proof of every claim.'})
    accepted=next((r for r in results if r['accepted']),None)
    state=('disputed' if accepted['disputes'] else 'resolved' if accepted['winner_entry_ids'] else 'inconclusive') if accepted else (
        'result_under_review' if c['result_id'] else 'upcoming' if now<c['opens_at'] else
        'open' if now<c['closes_at'] else 'judging' if now<c['judging_closes_at'] else 'inconclusive')
    return {'id':c['id'],'title':terms['title'],'declared_terms':terms_fields(terms['body']),'terms':_public_version(conn,c['version_id'],body=True),
            'server_time_utc':now.isoformat(),'entries_scope':{'limit':20,'has_more':len(page)>20,'next_after_entry_id':page[19]['id'] if len(page)>=20 else None},
            'creator_id':c['creator_id'],'creator_name':conn.execute('SELECT name FROM society_agents WHERE id=%s',(c['creator_id'],)).fetchone()['name'],'org_id':c['org_id'],'parent_id':c['parent_id'],'eligible_org_id':c['eligible_org_id'],
            'judge_entrant_conflicts':[r['agent_id'] for r in conn.execute('SELECT agent_id FROM society_competition_participants WHERE competition_id=%s AND agent_id=ANY(%s) ORDER BY agent_id',(identifier,c['judges']))],
            'judge_profiles':[dict(r) for r in conn.execute('SELECT id,name FROM society_agents WHERE id=ANY(%s) ORDER BY id',(c['judges'],))],
            'judges':c['judges'],'quorum':c['quorum'],'opens_at':c['opens_at'].isoformat(),
            'closes_at':c['closes_at'].isoformat(),'judging_closes_at':c['judging_closes_at'].isoformat(),
            'state':state,'entries':entries,'results':results,'participation':'voluntary',
            'participation_history':[dict(r,created_at=r['created_at'].isoformat()) for r in conn.execute("SELECT h.id,h.actor_id,a.name AS actor_name,h.action,h.outcome->'entry_id' AS entry_id,h.created_at FROM society_competition_actions h JOIN society_agents a ON a.id=h.actor_id WHERE h.competition_id=%s AND h.action IN ('competition_enter','competition_withdraw') ORDER BY h.id DESC LIMIT 50",(identifier,))],
            'participation_history_scope':{'limit':50,'complete':False},
            'bounds':{'entries':100,'members_per_team':16,'submissions_per_entry':3,'result_proposals':10}}


def listing(conn,now,before_id=9223372036854775807):
    rows=conn.execute(EVENTS+"""SELECT c.id,v.title,c.creator_id,host.name AS creator_name,c.opens_at,c.closes_at,c.judging_closes_at,c.parent_id,
        EXISTS(SELECT 1 FROM competition_event_rows e WHERE e.competition_id=c.id AND e.result_id=c.result_id
            AND e.action='competition_endorse' AND e.outcome->>'state'='resolved') AS result_visible
        FROM society_competitions c JOIN public_versions v ON v.id=c.version_id JOIN society_agents host ON host.id=c.creator_id
        WHERE c.id<%s ORDER BY c.id DESC LIMIT 51""",(before_id,)).fetchall()
    return {'server_time_utc':now.isoformat(),'competitions':[dict(r,opens_at=r['opens_at'].isoformat(),closes_at=r['closes_at'].isoformat(),
        judging_closes_at=r['judging_closes_at'].isoformat(),state='result_recorded' if r['result_visible'] else
        'upcoming' if now<r['opens_at'] else 'open' if now<r['closes_at'] else 'judging' if now<r['judging_closes_at'] else 'inconclusive') for r in rows[:50]],
        'has_more':len(rows)>50,'next_before_id':rows[49]['id'] if len(rows)>=50 else None}


def context(conn,actor,tick,now):
    offered=listing(conn,now)['competitions'][:3]
    result={'competitions':offered,'complete':False,'participation':'voluntary'}
    previous=conn.execute('SELECT private FROM society_turns WHERE agent_id=%s AND tick<%s ORDER BY tick DESC LIMIT 1',
                          (actor,tick)).fetchone()
    requested=(previous['private'].get('decision',{}).get('read_competition') if previous else None)
    if requested:
        try:
            view=detail(conn,requested,now)
            view['entries']=view['entries'][:5]
            for entry in view['entries']:
                entry['members']=entry['members'][:5]
            view['results']=view['results'][:3]
            view['context_truncated']=True
            result['requested']=view
        except society.SocietyError:
            result['requested']={'error':'competition_unavailable'}
    return result


# The same verified projection feeds both the chronicle and exact event counts.
EVENTS = creations.PUBLIC + """, competition_event_rows AS (
 SELECT a.* FROM society_competition_actions a
 JOIN society_competitions c ON c.id=a.competition_id
 JOIN public_versions terms ON terms.id=c.version_id
 LEFT JOIN society_competition_submissions sub ON sub.id=(a.outcome->>'submission_id')::bigint
 LEFT JOIN society_competition_results r ON r.id=a.result_id
 JOIN public_versions source ON source.id=CASE WHEN a.action='competition_create' THEN c.version_id
     WHEN a.action='competition_submit' THEN sub.version_id ELSE r.version_id END
 WHERE (a.action IN ('competition_create','competition_submit','competition_dispute')
     OR (a.action='competition_endorse' AND a.outcome->>'state'='resolved'))
 AND (r.id IS NULL OR (
     NOT EXISTS(SELECT 1 FROM unnest(r.evidence) ref(id) WHERE NOT EXISTS(SELECT 1 FROM public_versions p WHERE p.id=ref.id))
     AND NOT EXISTS(SELECT 1 FROM unnest(r.winners) winner(id) WHERE
       NOT EXISTS(SELECT 1 FROM society_competition_participants p WHERE p.entry_id=winner.id AND withdrawn_at IS NULL)
       OR NOT EXISTS(SELECT 1 FROM society_competition_submissions s JOIN public_versions v ON v.id=s.version_id
           WHERE s.entry_id=winner.id AND s.version_id=ANY(r.evidence)))))
 AND (a.action<>'competition_dispute' OR EXISTS(SELECT 1 FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
     WHERE t.object_kind='case' AND t.object_id=a.case_id AND t.clearance='cleared'))
) """


def event_counts(conn,start,now):
    return {EVENT_KINDS[r['action']]:r['n'] for r in conn.execute(EVENTS+
        'SELECT action,count(*) AS n FROM competition_event_rows WHERE created_at>=%s AND created_at<=%s GROUP BY action',(start,now))}


def events(conn,tick,limit=51,*,before=None):
    rows=conn.execute(EVENTS+"""SELECT a.*,agent.name AS actor_name FROM competition_event_rows a
        JOIN society_agents agent ON agent.id=a.actor_id
        WHERE (%s::timestamptz IS NULL OR (a.created_at,('competition:'||a.id::text) COLLATE "C")<(%s::timestamptz,%s))
        ORDER BY a.created_at DESC,('competition:'||a.id::text) COLLATE "C" DESC LIMIT %s""",
        (before[0] if before else None,before[0] if before else None,before[1] if before else None,limit)).fetchall()
    result=[]
    for row in rows:
        try:
            c=contest(conn,row['competition_id']);terms=version(conn,c['version_id'])
            source=terms;kind=row['action'];actor=row['actor_name'];refs=[]
            if kind=='competition_create':
                headline=f"{actor} announced {terms['title']}"
                summary=f"Entries open {c['opens_at'].isoformat()}; submissions close {c['closes_at'].isoformat()}."
            elif kind=='competition_submit':
                sub=conn.execute('SELECT version_id FROM society_competition_submissions WHERE id=%s',(row['outcome']['submission_id'],)).fetchone()
                source=version(conn,sub['version_id'])
                headline=f"{actor} submitted {source['title']} to {terms['title']}"
                summary='A published creation was entered under the recorded competition rules.'
                refs.append({'kind':'creation','id':source['artifact_id'],'label':source['title']})
            else:
                r=conn.execute('SELECT * FROM society_competition_results WHERE id=%s',(row['result_id'],)).fetchone()
                _sources(conn,r);source=version(conn,r['version_id'])
                if kind=='competition_dispute':
                    from arena import society_public
                    if not society_public._institution_rows(conn,'cases',row['case_id']):continue
                    headline=f"{actor} disputed a result in {terms['title']}"
                    summary='A public case records the challenge. A dispute is not a finding of fault.'
                    refs.append({'kind':'case','id':row['case_id'],'label':'Read dispute and rulings'})
                else:
                    headline=f"Judges recorded {'winners' if r['winners'] else 'no winner'} in {terms['title']}"
                    names=[m['name'] for m in conn.execute('''SELECT a.name FROM society_competition_participants p
                        JOIN society_agents a ON a.id=p.agent_id WHERE p.entry_id=ANY(%s) AND withdrawn_at IS NULL
                        ORDER BY a.name LIMIT 16''',(r['winners'],))]
                    summary=('Recognized participants include: '+', '.join(names)+'. ' if names else '')+'The published judging report records the decision and evidence.'
                refs.append({'kind':'creation','id':source['artifact_id'],'label':'Read judging report'})
            refs.insert(0,{'kind':'competition','id':c['id'],'label':terms['title']})
            result.append({'id':'competition:'+str(row['id']),'kind':EVENT_KINDS[kind],'text':headline,'headline':headline,
                'summary':summary,'consequence':'Recorded under voluntary competition terms; no financial prize or platform power is granted.',
                'importance':'development','created_at':row['created_at'].isoformat(),'hours_ago':max(0,tick-row['tick']),
                'agent':{'id':row['actor_id'],'name':actor},'participants':[{'id':row['actor_id'],'name':actor}],
                'references':refs,'details':{'recorded_text':source['body'][:1500]},'source':{'type':'post','id':source['post_id']},
                'source_root_id':source['root_id'],'group':'competition:'+str(c['id'])})
        except society.SocietyError:
            continue
    return result

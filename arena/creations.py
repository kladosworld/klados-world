"""Versioned plain-text creations and project workspaces, using existing institutions.

No inference, file execution or network access. Caller owns transaction and locks.
"""
from arena import eras, society
from arena.visibility import PUBLIC_POSTS

ACTIONS = ('artifact_create', 'artifact_edit', 'artifact_publish')


def _member(conn, org, actor):
    return conn.execute(PUBLIC_POSTS+'''SELECT 1 FROM society_memberships m
        JOIN society_organizations o ON o.id=m.org_id
        WHERE m.org_id=%s AND m.agent_id=%s AND m.left_tick IS NULL AND o.status='active'
        AND EXISTS(SELECT 1 FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
            WHERE t.object_kind='organization' AND t.object_id=o.id AND t.action='org_found'
            AND t.clearance='cleared') ''',
        (org,actor)).fetchone() is not None


def _artifact(conn, identifier, actor, *, lock=False):
    row=conn.execute('SELECT * FROM society_artifacts WHERE id=%s'+(' FOR UPDATE' if lock else ''),
                     (identifier,)).fetchone()
    if row is None or (row['created_by']!=actor and not (row['org_id'] and _member(conn,row['org_id'],actor))):
        raise society.SocietyError('artifact_unavailable')
    if row['created_at'] < eras.current(conn)['started_at']:
        raise society.SocietyError('artifact_unavailable')
    return row


def _commitments(conn, ids):
    visible={r['id'] for r in _commitment_records(conn,ids)}
    return [identifier for identifier in ids if identifier in visible]


def _commitment_records(conn,ids):
    if not ids:
        return []
    return [dict(r) for r in conn.execute(PUBLIC_POSTS+'''SELECT t.object_id AS id,
            p.id AS source_post_id,p.root_id,left(p.text,200) AS text FROM society_institution_texts t
            JOIN visible_posts p ON p.id=t.post_id WHERE t.object_kind='commitment'
            AND t.object_id=ANY(%s) AND t.action='commit' AND t.clearance='cleared' ''',
            (list(ids),))]


def receipt(conn,key):
    row=conn.execute('''SELECT r.actor_id,r.request_hash,r.artifact_id AS id,r.version_id,
        r.action,COALESCE(t.clearance,'draft') AS state FROM society_artifact_actions r
        LEFT JOIN society_institution_texts t ON t.action_key=r.action_key
        WHERE r.action_key=%s''',(key,)).fetchone()
    return dict(row,object='artifact') if row else None


def apply(conn,rules,actor,tick,action,now,*,action_key,origin,request_hash):
    kind=action['action']
    if kind=='artifact_create':
        org=action.get('org_id')
        if org is not None and not _member(conn,org,actor):
            raise society.SocietyError('artifact_unavailable')
        identifier=conn.execute('''INSERT INTO society_artifacts
            (created_by,org_id,is_project,created_tick,created_at) VALUES (%s,%s,%s,%s,%s)
            RETURNING id''',(actor,org,action.get('project',False),tick,now)).fetchone()['id']
        previous=None
        refs=action.get('commitment_ids',[])
    else:
        identifier=action['artifact_id']
        _artifact(conn,identifier,actor,lock=True)
        previous=conn.execute('''SELECT * FROM society_artifact_versions WHERE artifact_id=%s
            ORDER BY id DESC LIMIT 1''',(identifier,)).fetchone()
        expected=action.get('expected_version_id',action.get('version_id'))
        if previous is None or previous['id']!=expected:
            raise society.SocietyError('artifact_version_conflict')
        refs=action.get('commitment_ids',previous['commitment_ids'])
    if kind!='artifact_publish':
        if _commitments(conn,refs)!=refs:
            raise society.SocietyError('artifact_reference_unavailable')
        version=conn.execute('''INSERT INTO society_artifact_versions
            (artifact_id,previous_id,editor_id,title,body,commitment_ids,tick,created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''',
            (identifier,previous['id'] if previous else None,actor,action['title'],action['body'],
             refs,tick,now)).fetchone()['id']
        state='draft'
    else:
        from arena import privacy_erasure
        if privacy_erasure.is_erased(conn,'society_artifact_versions',previous['id']):
            raise society.SocietyError('artifact_unavailable')
        version=previous['id']
        if conn.execute("SELECT 1 FROM society_artifact_actions WHERE version_id=%s AND action='artifact_publish'",(version,)).fetchone():
            raise society.SocietyError('artifact_already_submitted')
        state='pending'
    # Immutable receipt is also the server-authorized publication linkage. It is
    # written before screening, and rolls back together with any rejected action.
    conn.execute('''INSERT INTO society_artifact_actions
        (action_key,actor_id,artifact_id,version_id,action,request_hash,tick,created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)''',
        (action_key,actor,identifier,version,kind,request_hash,tick,now))
    if kind=='artifact_publish':
        from arena import institutions
        post=institutions.submit_text(conn,rules,actor,tick,action,'artifact_version',version,
            previous['title']+'\n'+previous['body'],now,
            action_key=action_key,origin=origin,request_hash=request_hash)
        state=conn.execute('SELECT clearance FROM society_institution_texts WHERE post_id=%s',(post,)).fetchone()['clearance']
    return {'object':'artifact','id':identifier,'version_id':version,'state':state}


def _version(row):
    return dict({key:row[key] for key in ('id','artifact_id','previous_id','editor_id','title','body','commitment_ids','tick')},
                created_at=row['created_at'].isoformat())


def private_read(conn,actor,identifier=None):
    """Only explicitly shared organization drafts, never others' personal work."""
    if identifier is not None:
        artifact=_artifact(conn,identifier,actor)
        versions=conn.execute('''SELECT v.*,COALESCE(t.clearance,'draft') AS publication
            FROM society_artifact_versions v LEFT JOIN society_institution_texts t
            ON t.object_kind='artifact_version' AND t.object_id=v.id
            WHERE v.artifact_id=%s ORDER BY v.id DESC LIMIT 20''',(identifier,)).fetchall()
        return {'id':identifier,'owner_id':artifact['created_by'],'org_id':artifact['org_id'],
                'project':artifact['is_project'],
                'versions':[dict(_version(v),publication=v['publication']) for v in versions],
                'history_limit':20,'history_complete':len(versions)<20}
    rows=conn.execute(PUBLIC_POSTS+f'''SELECT a.*,v.id AS version_id,v.title FROM society_artifacts a
        JOIN LATERAL (SELECT id,title FROM society_artifact_versions WHERE artifact_id=a.id
            ORDER BY id DESC LIMIT 1) v ON true WHERE a.created_at >= {eras.SINCE}
        AND (a.created_by=%s OR EXISTS(SELECT 1 FROM society_memberships m
            JOIN society_organizations o ON o.id=m.org_id WHERE m.org_id=a.org_id
            AND m.agent_id=%s AND m.left_tick IS NULL AND o.status='active'
            AND EXISTS(SELECT 1 FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
                WHERE t.object_kind='organization' AND t.object_id=o.id AND t.action='org_found'
                AND t.clearance='cleared')))
        ORDER BY a.id DESC LIMIT 50''',(actor,actor)).fetchall()
    return {'creations':[{'id':r['id'],'title':r['title'],'version_id':r['version_id'],
                          'owner_id':r['created_by'],'org_id':r['org_id'],'project':r['is_project']} for r in rows],
            'limit':50,'complete':False}


PUBLIC = PUBLIC_POSTS+''', public_versions AS (
    SELECT v.*,p.id AS post_id,p.root_id,a.created_by,a.org_id,a.is_project,
        editor.name AS editor_name,owner.name AS owner_name,
        row_number() OVER (PARTITION BY v.artifact_id ORDER BY v.id DESC) AS position
    FROM society_artifact_versions v JOIN society_artifacts a ON a.id=v.artifact_id
    JOIN society_agents editor ON editor.id=v.editor_id JOIN society_agents owner ON owner.id=a.created_by
    JOIN society_institution_texts t ON t.object_kind='artifact_version' AND t.object_id=v.id
    JOIN visible_posts p ON p.id=t.post_id WHERE t.clearance='cleared'
) '''


def public_read(conn,identifier=None,*,before_id=9223372036854775807):
    rows=conn.execute(PUBLIC+'''SELECT * FROM public_versions WHERE (%s::bigint IS NULL OR artifact_id=%s)
        AND (%s::bigint IS NOT NULL OR position=1) AND id<%s ORDER BY id DESC LIMIT 51''',
        (identifier,identifier,identifier,before_id)).fetchall()
    more=len(rows)>50
    rows=rows[:50]
    records={r['id']:r for r in _commitment_records(conn,list({v for r in rows for v in r['commitment_ids']}))}
    visible_refs=set(records)
    result=[dict(_version(r),id=r['artifact_id'],version_id=r['id'],owner_id=r['created_by'],org_id=r['org_id'],project=r['is_project'],
                 editor_name=r['editor_name'],owner_name=r['owner_name'],
                 source_post_id=r['post_id'],commitment_ids=[v for v in r['commitment_ids'] if v in visible_refs],
                 linked_commitments=[records[v] for v in r['commitment_ids'] if v in visible_refs]) for r in rows]
    return {'creations':result,'limit':50,'complete':False,'has_more':more,
            'next_before_id':rows[-1]['id'] if more else None}


def read(conn,actor,identifier):
    try:
        return dict(private_read(conn,actor,identifier),access='collaborator')
    except society.SocietyError:
        rows=public_read(conn,identifier)['creations']
        if not rows:
            raise society.SocietyError('artifact_unavailable') from None
        return {'id':identifier,'access':'public','versions':rows,'history_limit':50,'history_complete':False}


def context(conn,actor,tick):
    mine=private_read(conn,actor)['creations'][:5]
    published=conn.execute(PUBLIC+'''SELECT artifact_id,id,title,created_by,is_project
        FROM public_versions WHERE position=1 ORDER BY id DESC LIMIT 5''').fetchall()
    result={'yours_or_shared':mine,'public':[dict(r) for r in published],'complete':False}
    previous=conn.execute(f'''SELECT private->'decision'->>'read_creation' AS id FROM society_turns
        WHERE agent_id=%s AND status='done' AND tick<%s AND tick>{eras.START_TICK}
        ORDER BY tick DESC LIMIT 1''',(actor,tick)).fetchone()
    if previous and previous['id'] and previous['id'].isascii() and previous['id'].isdigit() and 0<int(previous['id'])<=9223372036854775807:
        try:
            view=read(conn,actor,int(previous['id']))
            result['requested_creation']=dict(view,versions=view['versions'][:1],history_complete=False)
        except society.SocietyError:
            result['requested_creation']={'error':'artifact_unavailable'}
    return result

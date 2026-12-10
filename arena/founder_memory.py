"""Bounded private projections and agent-authored goal events. No inference."""
import hashlib
import unicodedata

from arena import eras

NOTE_SCAN = 100


def normalized(text):
    return ' '.join(unicodedata.normalize('NFKC',text).casefold().split())


def notes_view(conn, agent_id):
    rows = conn.execute(f'''SELECT text FROM society_notes WHERE agent_id=%s
        AND text<>'[erased]' AND created_at >= {eras.SINCE} ORDER BY id DESC LIMIT %s''',(agent_id,NOTE_SCAN)).fetchall()
    total = conn.execute(f'''SELECT count(*) AS n FROM society_notes WHERE agent_id=%s
        AND text<>'[erased]' AND created_at >= {eras.SINCE}''',(agent_id,)).fetchone()['n']
    selected, counts, texts = [], {}, {}
    recent = {normalized(r['text']) for r in rows[:6]}
    for index,row in enumerate(rows):
        key = normalized(row['text'])
        counts[key] = counts.get(key,0)+1
        texts.setdefault(key,row['text'])
        if key not in selected and (index < 6 or len([k for k in selected if k not in recent]) < 4):
            selected.append(key)
    return {'notes':[{'text':texts[key],'occurrences_in_window':counts[key]} for key in reversed(selected)],
            'notes_total':total,'scanned':len(rows),'scan_limit':NOTE_SCAN,
            'counts_complete':total<=NOTE_SCAN}


def goals_view(conn, agent_id):
    rows = conn.execute(f'''WITH latest AS (SELECT DISTINCT ON (goal_key)
        goal_key,text,status,reason,tick,id FROM society_goal_events WHERE agent_id=%s
        AND text<>'[erased]' AND created_at >= {eras.SINCE} ORDER BY goal_key,id DESC)
        (SELECT * FROM latest WHERE text<>'[erased]' AND status='active' ORDER BY id DESC LIMIT 3)
        UNION ALL (SELECT * FROM latest WHERE text<>'[erased]' AND status<>'active' ORDER BY id DESC LIMIT 3)
        ORDER BY id DESC''',(agent_id,)).fetchall()
    fields = lambda r: {k:r[k] for k in ('text','status','reason','tick')}
    return {'current':[fields(r) for r in rows if r['status']=='active'][:3],
            'closed':[fields(r) for r in rows if r['status']!='active'][:3]}


def apply(conn, agent_id, decision, tick, now, event_key):
    """Caller holds actor lock/transaction; absent fields never edit goals."""
    if not any(k in decision for k in ('goals','goal_update')):
        return None
    # Covers both turns and reflection, with the same per-agent lock as actions.
    from arena import activity_limits
    conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',(activity_limits.LOCK_NAMESPACE,agent_id))
    # Caller binds this operation key to one durable decision. Replaying a closed
    # goal is a no-op, not a new 'goal_not_active' failure or another event.
    if conn.execute('SELECT 1 FROM society_goal_events WHERE agent_id=%s AND event_key=%s',
                    (agent_id,f'{event_key}:0')).fetchone():
        return None
    current = goals_view(conn,agent_id)['current']
    active = {normalized(r['text']):r['text'] for r in current}
    update = decision.get('goal_update')
    if update:
        key = normalized(update['goal'])
        if key not in active:
            return 'goal_not_active'
        active.pop(key)
    additions = decision.get('goals',[])
    desired = dict(active)
    desired.update((normalized(text),text) for text in additions)
    if len(desired)>3:
        return 'goal_limit'
    events = ([] if update is None else [(update['goal'],update['status'],update.get('reason'))])
    events += [(text,'active',None) for text in additions if normalized(text) not in active]
    for index,(text,status,reason) in enumerate(events):
        conn.execute('''INSERT INTO society_goal_events
            (agent_id,goal_key,text,status,reason,tick,created_at,event_key) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(agent_id,event_key) DO NOTHING''',
            (agent_id,hashlib.sha256(normalized(text).encode()).hexdigest(),text,status,reason,tick,now,f'{event_key}:{index}'))
    return None

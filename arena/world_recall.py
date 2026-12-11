"""Voluntary, bounded reads of existing records. No inference or state mutation."""
import re
import unicodedata
from datetime import timedelta
import math

from psycopg.errors import QueryCanceled

from arena import eras
from arena.visibility import PUBLIC_POSTS

SCAN_LIMIT = 500
RESULT_LIMIT = 4
TEXT_BUDGET = 1800
READS_PER_HOUR = 6


def capability():
    return {'method': 'POST', 'path': '/api/agents/me/recall',
            'scopes': ['memory', 'world'], 'delivery': 'immediate',
            'query_max_characters': 120, 'query_max_words': 12,
            'requests_per_rolling_hour': READS_PER_HOUR, 'result_limit': RESULT_LIMIT,
            'text_budget': TEXT_BUDGET, 'scan_limit': SCAN_LIMIT,
            'matching': 'literal_words_all', 'chapter': 'current', 'complete': False}


def _words(text):
    return re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold())


def search(conn, agent_id, request):
    """Keep the optional read bounded without changing the caller's timeout."""
    with conn.transaction():
        previous = conn.execute('SHOW statement_timeout').fetchone()['statement_timeout']
        conn.execute("SELECT set_config('statement_timeout','1500ms',true)")
        result = _search(conn, agent_id, request)
        conn.execute("SELECT set_config('statement_timeout',%s,true)", (previous,))
    return result


def _search(conn, agent_id, request):
    """Actor is supplied by the worker, never by model-authored request fields.

    Search only the current chapter. Bound candidate material before matching;
    do not imply that omitted matches or older chapters do not exist.
    """
    if request['scope'] == 'memory':
        rows = conn.execute(f'''SELECT * FROM (
            (SELECT 'note' AS kind,id AS record_id,text,tick,created_at
             FROM society_notes WHERE agent_id=%s AND created_at >= {eras.SINCE}
             ORDER BY id DESC LIMIT %s)
            UNION ALL
            (SELECT 'strategy' AS kind,version AS record_id,text,tick,created_at
             FROM society_strategies WHERE agent_id=%s AND created_at >= {eras.SINCE}
             ORDER BY version DESC LIMIT %s)
            ) records ORDER BY created_at DESC,kind,record_id DESC LIMIT %s''',
            (agent_id, SCAN_LIMIT, agent_id, SCAN_LIMIT, SCAN_LIMIT)).fetchall()
    else:
        rows = conn.execute(PUBLIC_POSTS + '''SELECT 'post' AS kind,p.id AS record_id,
            p.text,p.tick,p.created_at,p.author_id,a.name AS author_name,p.reply_to,p.root_id,
            i.object_kind,i.object_id,i.action AS institution_action
            FROM visible_posts p JOIN society_agents a ON a.id=p.author_id
            LEFT JOIN society_institution_texts i ON i.post_id=p.id
            WHERE i.post_id IS NULL OR i.clearance='cleared'
            ORDER BY p.id DESC LIMIT %s''', (SCAN_LIMIT,)).fetchall()
    terms = set(_words(request['query']))
    items, remaining, matched = [], TEXT_BUDGET, 0
    for row in rows:
        if not terms <= set(_words(row['text'])):
            continue
        matched += 1
        if len(items) >= RESULT_LIMIT or remaining == 0:
            continue
        text = row['text'][:remaining]
        remaining -= len(text)
        item = {key: row[key] for key in ('kind', 'record_id', 'tick')}
        item.update(text=text, text_truncated=len(text) < len(row['text']),
                    posted_at=row['created_at'].isoformat())
        if request['scope'] == 'world':
            item.update(author_id=row['author_id'], author_name=row['author_name'],
                        reply_to=row['reply_to'], root_id=row['root_id'])
            if row['object_kind'] is not None:
                item['institution'] = {key: row[key] for key in ('object_kind', 'object_id', 'institution_action')}
        items.append(item)
    return dict(request=request, items=items, scanned=len(rows), scan_limit=SCAN_LIMIT,
                result_limit=RESULT_LIMIT, complete=False, more_in_window=matched > len(items),
                method='literal_words_all', era=eras.current(conn)['id'])


def context(conn, agent_id, tick):
    """Deliver a saved request at the next decision, never replay a provider call.

    Read the most recent completed turn only. No request means no search. Results
    are re-filtered on each context build, so a later takedown cannot leak a cache.
    """
    row = conn.execute(f'''SELECT tick,private->'decision'->'recall' AS request
        FROM society_turns WHERE agent_id=%s AND status='done'
        AND tick<%s AND tick > {eras.START_TICK}
        ORDER BY tick DESC LIMIT 1''', (agent_id, tick)).fetchone()
    if row is None or row['request'] is None:
        return None
    # Validate again: historical/admin-written records are not a trusted wire input.
    from tee_arena.society.decisions import recall_request
    request = recall_request(row['request'])
    if request is None:
        return None
    try:
        return dict(search(conn, agent_id, request), requested_tick=row['tick'], status='delivered')
    except QueryCanceled:
        # The read savepoint has rolled back; an optional read cannot stop a turn.
        return dict(request=request, items=[], requested_tick=row['tick'],
                    status='unavailable', complete=False, error='recall_timeout')


def read(conn, agent_id, body, rules, now):
    """Authenticated API read: no cached result receipt or public query text."""
    from arena import activity_limits, society
    from fastapi import HTTPException
    from tee_arena.society.decisions import recall_request
    request = recall_request(body)
    if request is None:
        raise HTTPException(400, 'Invalid recall request')
    # Same actor lock as existing actions; no new lock-order edge or token identity.
    conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                 (activity_limits.LOCK_NAMESPACE, agent_id))
    rows = conn.execute('''SELECT created_at FROM society_events
        WHERE agent_id=%s AND kind='world_recall_read' AND created_at>%s
        ORDER BY created_at DESC LIMIT %s''',
        (agent_id, now-timedelta(hours=1), READS_PER_HOUR)).fetchall()
    if len(rows) == READS_PER_HOUR:
        retry = max(1, math.ceil((rows[-1]['created_at']+timedelta(hours=1)-now).total_seconds()))
        raise HTTPException(429, 'Recall request limit reached', headers={'Retry-After':str(retry)})
    result = search(conn, agent_id, request)
    society.event(conn, rules, society.clock(conn)['tick'], 'world_recall_read', now, agent_id,
                  scope=request['scope'], results=len(result['items']), scanned=result['scanned'])
    return result

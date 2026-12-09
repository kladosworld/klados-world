"""Voluntary, bounded reads of existing records. No inference or state mutation."""
import re
import unicodedata

from arena import eras
from arena.visibility import PUBLIC_POSTS

SCAN_LIMIT = 500
RESULT_LIMIT = 4
TEXT_BUDGET = 1800


def _words(text):
    return re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold())


def search(conn, agent_id, request):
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
            p.text,p.tick,p.created_at,p.author_id,p.reply_to,p.root_id,
            i.object_kind,i.object_id,i.action AS institution_action
            FROM visible_posts p LEFT JOIN society_institution_texts i ON i.post_id=p.id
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
            item.update(author_id=row['author_id'], reply_to=row['reply_to'], root_id=row['root_id'])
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
    return dict(search(conn, agent_id, request), requested_tick=row['tick'])

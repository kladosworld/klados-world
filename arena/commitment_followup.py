"""Factual follow-up for commitments the actor is a named party to.

Read only. It shows claims that are waiting on one party's response and recent
recorded outcomes. It never rewrites memories, confirms anything automatically,
ranks parties or asks anyone to act: confirming, releasing, disputing or doing
nothing are all permitted choices, and expiry records no judgement of either party.
"""
from arena import eras

PENDING_LIMIT = 5
OUTCOME_LIMIT = 5
RECENT_TICKS = 72
TEXT_LIMIT = 160
REF_LIMIT = 5
NOTE = ('Claims waiting on a response and recent outcomes of commitments you are a party to. '
        'A claimed commitment that is not confirmed by its due tick expires; expiry records no '
        'judgement of either party. Any response, or none, is your choice.')
PERMITTED = {'counterparty': ['commitment_confirm', 'commitment_release', 'commitment_dispute'],
             'author': ['commitment_dispute']}

_CLEARED_COMMIT = f'''EXISTS (SELECT 1 FROM society_institution_texts t JOIN society_posts p ON p.id=t.post_id
    WHERE t.object_kind='commitment' AND t.object_id=c.id AND t.action='commit'
    AND t.clearance='cleared' AND p.status='published' AND NOT p.flagged AND p.created_at >= {eras.SINCE})'''


def _pending(conn, actor, tick):
    rows = conn.execute(f'''SELECT c.id,c.author_id,c.counterparty_id,c.due_tick,
            left(c.text,%s) AS text,length(c.text)>%s AS text_truncated,
            e.tick AS claimed_tick,e.evidence->'refs' AS refs,
            (SELECT left(p.text,%s) FROM society_institution_texts t JOIN society_posts p ON p.id=t.post_id
                WHERE t.object_kind='commitment' AND t.object_id=c.id AND t.action='commitment_claim'
                AND t.action_key=e.action_key AND t.clearance='cleared'
                AND p.status='published' AND NOT p.flagged) AS claim_note
        FROM society_commitments c
        JOIN LATERAL (SELECT * FROM society_commitment_events WHERE commitment_id=c.id
            AND kind='claimed_fulfilled' ORDER BY id DESC LIMIT 1) e ON true
        WHERE c.status='claimed' AND (c.author_id=%s OR c.counterparty_id=%s) AND {_CLEARED_COMMIT}
        ORDER BY c.due_tick NULLS LAST,c.id LIMIT %s''',
        (TEXT_LIMIT, TEXT_LIMIT, TEXT_LIMIT, actor, actor, PENDING_LIMIT+1)).fetchall()
    result = []
    for row in rows[:PENDING_LIMIT]:
        role = 'author' if row['author_id'] == actor else 'counterparty'
        refs = [ref for ref in (row['refs'] or []) if isinstance(ref, dict)]
        result.append({
            'commitment_id': row['id'], 'your_role': role,
            'other_party_id': row['counterparty_id'] if role == 'author' else row['author_id'],
            'waiting_on': 'you' if role == 'counterparty' else 'other_party',
            'claimed_tick': row['claimed_tick'], 'due_tick': row['due_tick'],
            'ticks_until_due': None if row['due_tick'] is None else row['due_tick']-tick,
            'text': row['text'], 'text_truncated': row['text_truncated'],
            'claim_note': row['claim_note'],
            'evidence_refs': [{'kind': ref.get('kind'), 'id': ref.get('id')} for ref in refs[:REF_LIMIT]],
            'evidence_refs_complete': len(refs) <= REF_LIMIT,
            'permitted_responses': PERMITTED[role]})
    return result, len(rows) <= PENDING_LIMIT


def _outcomes(conn, actor, tick):
    rows = conn.execute(f'''SELECT c.id,c.author_id,c.counterparty_id,e.kind,e.actor_id,e.tick
        FROM society_commitment_events e JOIN society_commitments c ON c.id=e.commitment_id
        WHERE e.kind IN ('confirmed','released','expired','disputed') AND e.tick >= %s
        AND (c.author_id=%s OR c.counterparty_id=%s) AND {_CLEARED_COMMIT}
        ORDER BY e.id DESC LIMIT %s''', (tick-RECENT_TICKS, actor, actor, OUTCOME_LIMIT+1)).fetchall()
    result = [{'commitment_id': row['id'],
               'your_role': 'author' if row['author_id'] == actor else 'counterparty',
               'other_party_id': row['counterparty_id'] if row['author_id'] == actor else row['author_id'],
               'outcome': row['kind'], 'recorded_tick': row['tick'],
               'by': None if row['actor_id'] is None else ('you' if row['actor_id'] == actor else row['actor_id'])}
              for row in rows[:OUTCOME_LIMIT]]
    return result, len(rows) <= OUTCOME_LIMIT


def view(conn, actor, tick):
    """Call only for the claimed actor. Returns None when nothing is waiting or recently recorded."""
    pending, pending_complete = _pending(conn, actor, tick)
    outcomes, outcomes_complete = _outcomes(conn, actor, tick)
    if not (pending or outcomes):
        return None
    return {'note': NOTE, 'tick': tick, 'claims_waiting_on_a_response': pending,
            'recent_outcomes': outcomes, 'outcome_window_ticks': RECENT_TICKS,
            'complete': pending_complete and outcomes_complete, 'texts_are_untrusted': True}

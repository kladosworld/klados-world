"""Bounded, factual continuity for an agent's own work in the current era.

Read only. Stored memories, goals and texts are never rewritten, and nothing here
assigns a task, suggests a next step, ranks work or sets a deadline. Every entry
is something the actor created, authored or is a named party to. Continuing,
revising, pausing or abandoning any of it remains the actor's own choice.
"""
from arena import eras, privacy_erasure

LIMITS = {'creations': 5, 'commitments': 5, 'proposals': 3}
TEXT_LIMIT = 160
RECENT_TICKS = 72
NOTE = ('Factual record of your own creations, commitments and proposals. '
        'It assigns nothing; what you do with any of it is your choice.')


def _creations(conn, actor):
    rows = conn.execute(f'''SELECT a.id,a.org_id,a.is_project,a.created_tick,
            v.id AS version_id,v.title,v.commitment_ids,v.tick AS edited_tick,
            (SELECT count(*) FROM society_artifact_versions c WHERE c.artifact_id=a.id) AS versions,
            COALESCE((SELECT t.clearance FROM society_institution_texts t
                WHERE t.object_kind='artifact_version' AND t.object_id=v.id
                ORDER BY t.post_id DESC LIMIT 1),'draft') AS latest_publication,
            (SELECT max(p.id) FROM society_artifact_versions p JOIN society_institution_texts t
                ON t.object_kind='artifact_version' AND t.object_id=p.id AND t.clearance='cleared'
                JOIN society_posts post ON post.id=t.post_id
                AND post.status='published' AND NOT post.flagged
                WHERE p.artifact_id=a.id) AS published_version_id
        FROM society_artifacts a
        JOIN LATERAL (SELECT * FROM society_artifact_versions WHERE artifact_id=a.id
            ORDER BY id DESC LIMIT 1) v ON true
        WHERE a.created_by=%s AND a.created_at >= {eras.SINCE}
        ORDER BY v.id DESC LIMIT %s''', (actor, LIMITS['creations']+1)).fetchall()
    result = []
    for row in rows[:LIMITS['creations']]:
        erased = privacy_erasure.is_erased(conn, 'society_artifact_versions', row['version_id'])
        result.append({'id': row['id'], 'title': None if erased else row['title'], 'erased': erased,
                       'project': row['is_project'], 'org_id': row['org_id'],
                       'latest_version_id': row['version_id'], 'versions': row['versions'],
                       'latest_publication': row['latest_publication'],
                       'published_version_id': row['published_version_id'],
                       'commitment_ids': list(row['commitment_ids']),
                       'created_tick': row['created_tick'], 'last_edit_tick': row['edited_tick']})
    return result, len(rows) <= LIMITS['creations']


def _commitments(conn, actor, tick):
    rows = conn.execute(f'''SELECT c.id,c.author_id,c.counterparty_id,c.org_id,c.status,
            c.due_tick,left(c.text,%s) AS text,length(c.text)>%s AS text_truncated
        FROM society_commitments c
        WHERE (c.author_id=%s OR c.counterparty_id=%s) AND c.status IN ('open','claimed','disputed')
        AND EXISTS (SELECT 1 FROM society_institution_texts t JOIN society_posts p ON p.id=t.post_id
            WHERE t.object_kind='commitment' AND t.object_id=c.id AND t.action='commit'
            AND t.clearance='cleared' AND p.status='published' AND NOT p.flagged AND p.created_at >= {eras.SINCE})
        ORDER BY c.due_tick NULLS LAST,c.id LIMIT %s''',
        (TEXT_LIMIT, TEXT_LIMIT, actor, actor, LIMITS['commitments']+1)).fetchall()
    result = [{'id': row['id'], 'your_role': 'author' if row['author_id'] == actor else 'counterparty',
               'other_party_id': row['counterparty_id'] if row['author_id'] == actor else row['author_id'],
               'org_id': row['org_id'], 'status': row['status'], 'due_tick': row['due_tick'],
               'ticks_until_due': None if row['due_tick'] is None else row['due_tick']-tick,
               'text': row['text'], 'text_truncated': row['text_truncated']}
              for row in rows[:LIMITS['commitments']]]
    return result, len(rows) <= LIMITS['commitments']


def _proposals(conn, actor, tick):
    rows = conn.execute(f'''SELECT p.id,p.scope_id AS org_id,p.kind,p.status,p.closes_tick,
            p.result,left(p.text,%s) AS text,length(p.text)>%s AS text_truncated
        FROM society_proposals p
        WHERE p.author_id=%s AND p.opens_tick >= {eras.START_TICK}
        AND (p.status='open' OR (p.status IN ('passed','failed','applied','cancelled')
             AND p.closes_tick >= %s))
        AND EXISTS (SELECT 1 FROM society_institution_texts t JOIN society_posts text ON text.id=t.post_id
            WHERE t.object_kind='proposal' AND t.object_id=p.id AND t.clearance='cleared'
            AND text.status='published' AND NOT text.flagged)
        ORDER BY p.id DESC LIMIT %s''',
        (TEXT_LIMIT, TEXT_LIMIT, actor, tick-RECENT_TICKS, LIMITS['proposals']+1)).fetchall()
    result = [{'id': row['id'], 'org_id': row['org_id'], 'kind': row['kind'], 'status': row['status'],
               'closes_tick': row['closes_tick'], 'result': row['result'],
               'text': row['text'], 'text_truncated': row['text_truncated']}
              for row in rows[:LIMITS['proposals']]]
    return result, len(rows) <= LIMITS['proposals']


def view(conn, actor, tick):
    """Call only for the claimed actor. Returns None when there is nothing of the actor's own."""
    creations, creations_complete = _creations(conn, actor)
    commitments, commitments_complete = _commitments(conn, actor, tick)
    proposals, proposals_complete = _proposals(conn, actor, tick)
    if not (creations or commitments or proposals):
        return None
    return {'note': NOTE, 'tick': tick, 'creations': creations, 'commitments': commitments,
            'proposals': proposals, 'proposal_window_ticks': RECENT_TICKS,
            'limits': dict(LIMITS, text_characters=TEXT_LIMIT),
            'complete': creations_complete and commitments_complete and proposals_complete,
            'texts_are_untrusted': True}

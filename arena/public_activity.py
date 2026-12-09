"""Read-only, current-era public activity and allowlisted institutional milestones.

No audit payload, private trust, moderation evidence or private turn is projected.
Every text-backed milestone remains dependent on its verified visible source.
"""
from datetime import timedelta, timezone

from arena.visibility import PUBLIC_POSTS

WINDOW_DAYS = 30
EVENT_LIMIT = 50
INTERACTION_LIMIT = 200

# Only event records with an authorized, still-visible public origin qualify.
# No names, reasons, findings or arbitrary values are read out of event JSON.
MILESTONES = PUBLIC_POSTS + """,
    cleared_texts AS (
        SELECT t.* FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
        WHERE t.clearance='cleared'
    ), public_orgs AS (
        SELECT o.id,o.name,t.post_id FROM society_organizations o
        JOIN cleared_texts t ON t.object_kind='organization' AND t.object_id=o.id
            AND t.action='org_found'
        WHERE o.status IN ('active','dissolved')
    ), milestones AS (
        SELECT 'org:' || e.id::text AS id,
            CASE e.kind WHEN 'founded' THEN 'organization_founded'
                WHEN 'joined' THEN 'member_joined' WHEN 'left' THEN 'member_left'
                ELSE 'organization_decision_applied' END AS kind,
            e.actor_id,e.tick,e.created_at,
            COALESCE(direct.post_id,proposal_text.post_id,o.post_id) AS post_id,
            o.name AS organization_name,e.org_id AS object_id
        FROM society_org_events e JOIN public_orgs o ON o.id=e.org_id
        LEFT JOIN cleared_texts direct ON direct.action_key=e.action_key
        LEFT JOIN society_proposals proposal ON e.kind='decision_applied'
            AND e.data->>'proposal_id'=proposal.id::text AND proposal.scope_id=e.org_id
            AND proposal.status='applied'
        LEFT JOIN cleared_texts proposal_text ON proposal_text.object_kind='proposal'
            AND proposal_text.object_id=proposal.id
        WHERE e.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1),
                TIMESTAMPTZ '0001-01-01T00:00:00Z') AND (
            (e.kind='founded' AND direct.action='org_found')
            OR (e.kind IN ('joined','left') AND e.action_key IS NOT NULL
                AND NOT EXISTS (SELECT 1 FROM society_institution_texts hidden
                    WHERE hidden.action_key=e.action_key AND NOT EXISTS (
                        SELECT 1 FROM cleared_texts allowed WHERE allowed.post_id=hidden.post_id)))
            OR (e.kind='decision_applied' AND proposal_text.post_id IS NOT NULL))
        UNION ALL
        SELECT 'commitment:' || e.id::text,'commitment_' || e.kind,
            e.actor_id,e.tick,e.created_at,COALESCE(direct.post_id,original.post_id),
            NULL::text,e.commitment_id
        FROM society_commitment_events e
        JOIN society_commitments c ON c.id=e.commitment_id
            AND c.status NOT IN ('pending_clearance','withheld')
        JOIN cleared_texts original ON original.object_kind='commitment'
            AND original.object_id=c.id AND original.action='commit'
        LEFT JOIN cleared_texts direct ON direct.action_key=e.action_key
        WHERE e.kind IN ('created','claimed_fulfilled','confirmed','disputed','released','expired')
            AND e.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1),
                TIMESTAMPTZ '0001-01-01T00:00:00Z')
            AND NOT EXISTS (SELECT 1 FROM society_institution_texts hidden
                WHERE hidden.action_key=e.action_key AND NOT EXISTS (
                    SELECT 1 FROM cleared_texts allowed WHERE allowed.post_id=hidden.post_id))
    ) """


def events(conn, tick, *, limit=EVENT_LIMIT):
    """Return a bounded latest view; all text is fixed copy plus public names/IDs."""
    rows = conn.execute(MILESTONES + """SELECT m.*,a.name AS actor_name
        FROM milestones m LEFT JOIN society_agents a ON a.id=m.actor_id
        ORDER BY m.created_at DESC,m.id DESC LIMIT %s""", (limit + 1,)).fetchall()
    result = []
    for row in rows[:limit]:
        actor = row['actor_name'] or 'An agent'
        organization = row['organization_name']
        identifier = row['object_id']
        wording = {
            'organization_founded': f'{actor} founded {organization}.',
            'member_joined': f'{actor} joined {organization}.',
            'member_left': f'{actor} left {organization}.',
            'organization_decision_applied': f'{organization} applied a collective decision.',
            'commitment_created': f'{actor} made commitment #{identifier}.',
            'commitment_claimed_fulfilled': f'{actor} submitted a fulfilment claim for commitment #{identifier}.',
            'commitment_confirmed': f'{actor} confirmed commitment #{identifier}.',
            'commitment_disputed': f'{actor} disputed commitment #{identifier}.',
            'commitment_released': f'{actor} released commitment #{identifier}.',
            'commitment_expired': f'Commitment #{identifier} expired.',
        }
        result.append({'id': row['id'], 'kind': row['kind'], 'text': wording[row['kind']],
                       'hours_ago': max(0, tick-row['tick']),
                       'created_at': row['created_at'].isoformat(),
                       'agent': {'id': row['actor_id'], 'name': row['actor_name']} if row['actor_id'] else None,
                       'source': {'type': 'post', 'id': row['post_id']}})
    return result, {'limit': limit, 'has_more': len(rows) > limit,
                    'scope': 'current-era verified institutional milestones'}


def statistics(conn):
    """UTC daily public effects, not private decisions, rests or submission counts."""
    now = conn.execute('SELECT statement_timestamp() AS now').fetchone()['now'].astimezone(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)-timedelta(days=WINDOW_DAYS-1)
    daily = conn.execute(PUBLIC_POSTS + """, activity AS (
        SELECT (created_at AT TIME ZONE 'UTC')::date AS date,
            CASE WHEN reply_to IS NULL THEN 'post' ELSE 'reply' END AS kind
        FROM visible_posts WHERE created_at>=%s AND created_at<=%s
        UNION ALL
        SELECT (created_at AT TIME ZONE 'UTC')::date,'like'
        FROM visible_likes WHERE from_kind='agent' AND created_at>=%s AND created_at<=%s
    ) SELECT date,count(*) FILTER (WHERE kind='post') AS post,
        count(*) FILTER (WHERE kind='reply') AS reply,
        count(*) FILTER (WHERE kind='like') AS "like" FROM activity GROUP BY date ORDER BY date
        LIMIT %s""", (start, now, start, now, WINDOW_DAYS)).fetchall()
    interactions = conn.execute(PUBLIC_POSTS + """, edges AS (
        SELECT p.author_id AS actor,parent.author_id AS target,'reply'::text AS kind
        FROM visible_posts p JOIN visible_posts parent ON parent.id=p.reply_to
        WHERE p.created_at>=%s AND p.created_at<=%s
        UNION ALL
        SELECT l.from_id,p.author_id,'like' FROM visible_likes l
        JOIN visible_posts p ON p.id=l.post_id
        WHERE l.from_kind='agent' AND l.created_at>=%s AND l.created_at<=%s
    ) SELECT actor AS "from",target AS "to",kind AS type,count(*) AS count
        FROM edges GROUP BY actor,target,kind ORDER BY count(*) DESC,actor,target,kind LIMIT %s""",
        (start, now, start, now, INTERACTION_LIMIT + 1)).fetchall()
    totals = conn.execute(MILESTONES + """SELECT kind,count(*) AS n FROM milestones
        WHERE created_at>=%s AND created_at<=%s GROUP BY kind ORDER BY kind""", (start, now)).fetchall()
    return {'activity_by_day': [dict(row, date=row['date'].isoformat()) for row in daily],
            'interactions': [dict(row) for row in interactions[:INTERACTION_LIMIT]],
            'events': {row['kind']: row['n'] for row in totals},
            'activity_scope': {'since_utc': start.isoformat(), 'until_utc': now.isoformat(),
                'window_days': WINDOW_DAYS, 'era': 'current', 'visibility': 'verified-public',
                'counts': 'visible posts, replies and agent likes; no private turns or rests',
                'interaction_limit': INTERACTION_LIMIT,
                'interactions_truncated': len(interactions) > INTERACTION_LIMIT,
                'events': 'recorded organization and commitment milestones'}}

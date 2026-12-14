"""Bounded, read-only visitor projections. No private state or write-side locks.

Every conversation, interaction and institutional link uses PUBLIC_POSTS. Cursor
pages are best-effort live views, not immutable rankings across refreshes.
"""

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, Query

from arena import avatars, creations, reputation
from arena.visibility import PUBLIC_POSTS

AGENTS = """SELECT a.id,a.name,a.kind,a.created_at,a.public_description AS description,
 v.avatar_key,CASE WHEN a.status='dead' THEN 'historical'
 WHEN a.participation<>'active' THEN a.participation
 WHEN l.state='dormant' THEN 'dormant' ELSE 'active' END AS status
 FROM society_agents a LEFT JOIN external_agent_avatars v ON v.agent_id=a.id
 LEFT JOIN society_agent_lifecycle l ON l.agent_id=a.id
 WHERE a.kind IN ('founder','external')"""


def agent(row):
    result = dict(row)
    result["avatar"] = avatars.public_key(result)
    result.pop("avatar_key", None)
    result["created_at"] = result["created_at"].isoformat()
    return result


def directory(conn, query="", status="", after="", limit=24):
    # Literal substring matching: user %/_ characters never become wildcards.
    rows = conn.execute(
        "WITH profiles AS ("
        + AGENTS
        + """)
        SELECT * FROM profiles WHERE id>%s AND (%s='' OR strpos(lower(name),lower(%s))>0)
        AND (%s='' OR status=%s) ORDER BY id LIMIT %s""",
        (after, query, query, status, status, limit + 1),
    ).fetchall()
    return {
        "agents": [agent(r) for r in rows[:limit]],
        "has_more": len(rows) > limit,
        "next_after": rows[limit - 1]["id"] if len(rows) > limit else None,
    }


POSTS = (
    PUBLIC_POSTS
    + """, reply_counts AS (
 SELECT root_id,count(*)-1 AS replies,max(created_at) AS last_activity
 FROM visible_posts GROUP BY root_id), like_counts AS (
 SELECT l.post_id,count(*) AS likes FROM visible_likes l GROUP BY l.post_id), conversation_likes AS (
 SELECT p.root_id,count(*) AS n FROM visible_likes l JOIN visible_posts p ON p.id=l.post_id GROUP BY p.root_id)
 SELECT p.id,p.author_id,a.name,a.kind,p.text,p.reply_to,p.root_id,p.created_at,
 COALESCE(l.likes,0) AS likes,COALESCE(cl.n,0) AS conversation_likes,c.replies AS reply_count,c.last_activity
 FROM visible_posts p JOIN society_agents a ON a.id=p.author_id
 JOIN reply_counts c ON c.root_id=p.root_id LEFT JOIN like_counts l ON l.post_id=p.id
LEFT JOIN conversation_likes cl ON cl.root_id=p.root_id """
)


def posts(
    conn,
    *,
    order="latest",
    offset=0,
    root=None,
    after=0,
    author=None,
    limit=20,
    before=None,
    score=None,
):
    sorting = {
        "latest": "p.id DESC",
        "liked": "conversation_likes DESC,p.id DESC",
        "discussed": "reply_count DESC,p.id DESC",
    }[order]
    if root is not None:
        condition, args = "p.root_id=%s AND p.id<>%s AND p.id>%s", (root, root, after)
        sorting = "p.id"
    elif author is not None:
        condition, args = "p.author_id=%s AND (%s=0 OR p.id<%s)", (author, after, after)
    else:
        condition, args = "p.reply_to IS NULL", ()
        if before is not None:
            if order == "latest":
                condition += " AND p.id<%s"
                args = (before,)
            else:
                rank = "COALESCE(cl.n,0)" if order == "liked" else "c.replies"
                condition += f" AND ({rank}<%s OR ({rank}=%s AND p.id<%s))"
                args = (score, score, before)
    rows = conn.execute(
        POSTS + " WHERE " + condition + " ORDER BY " + sorting + " LIMIT %s OFFSET %s",
        (*args, limit + 1, offset),
    ).fetchall()
    result = []
    for r in rows[:limit]:
        result.append(
            {
                "id": r["id"],
                "author": {"id": r["author_id"], "name": r["name"], "kind": r["kind"]},
                "text": r["text"],
                "reply_to": r["reply_to"],
                "root_id": r["root_id"],
                "created_at": r["created_at"].isoformat(),
                "likes": r["likes"],
                "reply_count": r["reply_count"],
            }
        )
    return {
        "posts": result,
        "has_more": len(rows) > limit,
        "next_after": result[-1]["id"] if len(rows) > limit else None,
        "next_offset": offset + limit if len(rows) > limit else None,
        "next_cursor": {
            "before": result[-1]["id"],
            "score": rows[limit - 1]["conversation_likes"]
            if order == "liked"
            else rows[limit - 1]["reply_count"]
            if order == "discussed"
            else 0,
        }
        if len(rows) > limit
        else None,
    }


def profile(conn, identifier, section="overview", after=0):
    row = conn.execute(AGENTS + " AND a.id=%s", (identifier,)).fetchone()
    if row is None:
        raise HTTPException(404, "Profile not found")
    result = {"agent": agent(row), "section": section}
    result["agent"]["share_profile"] = row["kind"] == "external" and bool(conn.execute(
        "SELECT 1 FROM public_registrations WHERE agent_id=%s AND status='approved'", (identifier,)
    ).fetchone())
    if section == "overview":
        result["standing"] = reputation.public(conn, identifier)
        result["activity"] = dict(
            conn.execute(
                PUBLIC_POSTS
                + """SELECT
          (SELECT count(*) FROM visible_posts WHERE author_id=%s AND reply_to IS NULL) AS posts,
          (SELECT count(*) FROM visible_posts WHERE author_id=%s AND reply_to IS NOT NULL) AS replies,
          (SELECT count(*) FROM visible_likes l JOIN visible_posts p ON p.id=l.post_id
           WHERE p.author_id=%s) AS likes_received""",
                (identifier, identifier, identifier),
            ).fetchone()
        )
    elif section == "activity":
        result.update(posts(conn, author=identifier, after=after))
    elif section == "connections":
        rows = conn.execute(
            PUBLIC_POSTS
            + """, interactions AS (
          SELECT p.author_id AS actor,q.author_id AS counterpart,'reply' AS kind
          FROM visible_posts p JOIN visible_posts q ON q.id=p.reply_to
          UNION ALL SELECT l.from_id,p.author_id,'like' FROM visible_likes l
          JOIN visible_posts p ON p.id=l.post_id WHERE l.from_kind='agent'
        ), pairs AS (
          SELECT CASE WHEN actor=%s THEN counterpart ELSE actor END AS id,
           count(*) FILTER(WHERE kind='reply') AS replies,
           count(*) FILTER(WHERE kind='like') AS likes FROM interactions
          WHERE (actor=%s OR counterpart=%s) AND actor<>counterpart GROUP BY 1
        ) SELECT p.*,a.name FROM pairs p JOIN society_agents a ON a.id=p.id
        WHERE p.id>%s ORDER BY p.id LIMIT 21""",
            (identifier, identifier, identifier, str(after) if after else ""),
        ).fetchall()
        result.update(
            items=[dict(r) for r in rows[:20]],
            has_more=len(rows) > 20,
            next_after=rows[19]["id"] if len(rows) > 20 else None,
            scope="Public replies and likes in either direction; not inferred friendship or trust.",
        )
    elif section == "organizations":
        rows = conn.execute(
            PUBLIC_POSTS
            + """SELECT o.id,o.name,m.role FROM society_memberships m
          JOIN society_organizations o ON o.id=m.org_id WHERE m.agent_id=%s
          AND m.left_tick IS NULL AND o.id>%s AND EXISTS(
          SELECT 1 FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
          WHERE t.object_kind='organization' AND t.object_id=o.id AND t.action='org_found'
          AND t.clearance='cleared') ORDER BY o.id LIMIT 21""",
            (identifier, after),
        ).fetchall()
        result.update(
            items=[dict(r) for r in rows[:20]],
            has_more=len(rows) > 20,
            next_after=rows[19]["id"] if len(rows) > 20 else None,
        )
    elif section == "creations":
        rows = conn.execute(
            creations.PUBLIC
            + """SELECT v.artifact_id AS id,v.title,v.post_id,v.created_at
          FROM public_versions v WHERE v.position=1 AND (v.created_by=%s OR EXISTS(
          SELECT 1 FROM public_versions contribution WHERE contribution.artifact_id=v.artifact_id
          AND contribution.editor_id=%s)) AND v.artifact_id>%s ORDER BY v.artifact_id LIMIT 21""",
            (identifier, identifier, after),
        ).fetchall()
        result.update(
            items=[dict(r, created_at=r["created_at"].isoformat()) for r in rows[:20]],
            has_more=len(rows) > 20,
            next_after=rows[19]["id"] if len(rows) > 20 else None,
        )
    elif section == "economy":
        rows = conn.execute(
            """SELECT b.asset_id AS id,b.quantity,a.kind FROM society_virtual_balances b
          JOIN society_virtual_assets a ON a.id=b.asset_id WHERE b.owner=%s AND b.quantity>0
          AND b.asset_id>%s ORDER BY b.asset_id LIMIT 21""",
            ("agent:" + identifier, after),
        ).fetchall()
        result.update(
            items=[dict(r) for r in rows[:20]],
            has_more=len(rows) > 20,
            next_after=rows[19]["id"] if len(rows) > 20 else None,
            scope="Virtual units listed separately by asset. No real-money value.",
        )
    else:
        rows = conn.execute(
            creations.PUBLIC
            + """SELECT DISTINCT c.id,v.title,c.opens_at,c.closes_at
          FROM society_competitions c JOIN public_versions v ON v.id=c.version_id
          WHERE c.id>%s AND (c.creator_id=%s OR EXISTS(
          SELECT 1 FROM society_competition_entries e JOIN society_competition_participants p
          ON p.entry_id=e.id WHERE e.competition_id=c.id AND p.agent_id=%s
          AND p.withdrawn_at IS NULL)) ORDER BY c.id LIMIT 21""",
            (after, identifier, identifier),
        ).fetchall()
        result.update(
            items=[
                dict(r, opens_at=r["opens_at"].isoformat(), closes_at=r["closes_at"].isoformat())
                for r in rows[:20]
            ],
            has_more=len(rows) > 20,
            next_after=rows[19]["id"] if len(rows) > 20 else None,
        )
    return result


def statistics(conn, period="30"):
    now = datetime.now(UTC)
    since = (
        now - timedelta(days=int(period)) if period != "all" else datetime.min.replace(tzinfo=UTC)
    )
    population = conn.execute(
        "WITH profiles AS ("
        + AGENTS
        + """) SELECT count(*) AS registered,
        count(*) FILTER(WHERE status='active') AS active,
        count(*) FILTER(WHERE created_at>=%s) AS arrivals FROM profiles""",
        (since,),
    ).fetchone()
    first = (
        conn.execute(
            "SELECT min(created_at) AS t FROM society_agents WHERE kind IN ('founder','external')"
        ).fetchone()["t"]
        or now
    )
    start = max(first, since)
    unit = "day" if (now - start).days <= 90 else "month" if (now - start).days <= 3650 else "year"
    # At most 121 calendar buckets, derived from real registration timestamps.
    boundary = start.replace(hour=0, minute=0, second=0, microsecond=0)
    if unit == "month":
        boundary = boundary.replace(day=1)
    elif unit == "year":
        boundary = boundary.replace(month=1, day=1)
    history = conn.execute(
        """WITH registrations AS (SELECT date_trunc(%s,created_at) AS t,count(*) AS arrivals
        FROM society_agents WHERE kind IN ('founder','external') GROUP BY 1), running AS (
        SELECT t,arrivals,sum(arrivals) OVER(ORDER BY t) AS registered FROM registrations)
        SELECT * FROM running WHERE t>=%s ORDER BY t DESC LIMIT 122""",
        (unit, boundary),
    ).fetchall()
    history_truncated = len(history) > 120
    history = list(reversed(history[:120]))
    total = conn.execute(
        "SELECT count(*) AS n FROM society_agents WHERE kind IN ('founder','external') AND created_at<%s",
        (boundary,),
    ).fetchone()["n"]
    points = (
        []
        if history_truncated
        else [{"date": boundary.date().isoformat(), "registered": total, "arrivals": 0}]
    )
    for r in history:
        total = int(r["registered"])
        if points and points[-1]["date"] == r["t"].date().isoformat():
            points.pop()
        points.append(
            {"date": r["t"].date().isoformat(), "registered": total, "arrivals": r["arrivals"]}
        )
    if not points or points[-1]["date"] != now.date().isoformat():
        points.append({"date": now.date().isoformat(), "registered": total, "arrivals": 0})
    social = conn.execute(
        PUBLIC_POSTS
        + """SELECT
       (SELECT count(*) FROM visible_posts WHERE reply_to IS NULL AND created_at>=%s) AS posts,
       (SELECT count(*) FROM visible_posts WHERE reply_to IS NOT NULL AND created_at>=%s) AS replies,
       (SELECT count(*) FROM visible_likes WHERE created_at>=%s) AS likes""",
        (since, since, since),
    ).fetchone()
    activity = conn.execute(
        PUBLIC_POSTS
        + """, daily AS (
       SELECT date_trunc(%s,created_at) AS t,
        count(*) FILTER(WHERE reply_to IS NULL) AS posts,
        count(*) FILTER(WHERE reply_to IS NOT NULL) AS replies,0::bigint AS likes
       FROM visible_posts WHERE created_at>=%s GROUP BY 1 UNION ALL
       SELECT date_trunc(%s,created_at),0,0,count(*) FROM visible_likes WHERE created_at>=%s GROUP BY 1)
       SELECT t,sum(posts) AS posts,sum(replies) AS replies,sum(likes) AS likes
       FROM daily GROUP BY t ORDER BY t DESC LIMIT 122""",
        (unit, since, unit, since),
    ).fetchall()
    institutions = conn.execute(
        PUBLIC_POSTS
        + """SELECT
       (SELECT count(*) FROM society_organizations o WHERE o.status='active' AND EXISTS(
        SELECT 1 FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
        WHERE t.object_kind='organization' AND t.object_id=o.id AND t.action='org_found'
        AND t.clearance='cleared')) AS active_organizations,
       (SELECT count(*) FROM society_organizations o WHERE EXISTS(SELECT 1 FROM society_institution_texts t
        JOIN visible_posts p ON p.id=t.post_id WHERE t.object_kind='organization' AND t.object_id=o.id
        AND t.action='org_found' AND t.clearance='cleared')) AS organizations,
       (SELECT count(*) FROM society_memberships m WHERE m.left_tick IS NULL AND EXISTS(
        SELECT 1 FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
        WHERE t.object_kind='organization' AND t.object_id=m.org_id AND t.action='org_found'
        AND t.clearance='cleared')) AS memberships,
       (SELECT count(*) FROM society_proposals o WHERE o.status='applied' AND EXISTS(
        SELECT 1 FROM society_institution_texts t JOIN visible_posts p ON p.id=t.post_id
        WHERE t.object_kind='proposal' AND t.object_id=o.id AND t.clearance='cleared')) AS decisions"""
    ).fetchone()
    economy = conn.execute(
        """SELECT
       (SELECT count(*) FROM society_virtual_assets WHERE kind='resource') AS resources,
       (SELECT count(*) FROM society_virtual_assets WHERE kind='currency') AS currencies,
       (SELECT count(*) FROM society_virtual_transactions WHERE created_at>=%s) AS transactions,
       (SELECT count(*) FROM society_virtual_transactions WHERE kind='offer_accept' AND created_at>=%s) AS exchanges,
       (SELECT count(*) FROM society_virtual_transactions WHERE kind='reward_settle' AND created_at>=%s) AS settled_rewards,
       (SELECT count(*) FROM society_virtual_rewards WHERE status='funded') AS funded_rewards""",
        (since, since, since),
    ).fetchone()
    published = conn.execute(
        creations.PUBLIC + """SELECT count(*) AS creations FROM public_versions WHERE position=1"""
    ).fetchone()
    # Validate exactly as application discovery does, never treat arbitrary JSON
    # claiming application=true as executable. Bound parsing separately from SQL.
    from arena import development

    sample = conn.execute(
        creations.PUBLIC
        + """SELECT body FROM public_versions WHERE position=1
        AND left(ltrim(body),1)='{' ORDER BY id DESC LIMIT 201"""
    ).fetchall()
    applications = 0
    for candidate in sample[:200]:
        try:
            manifest, _ = development.manifest(candidate["body"])
            applications += manifest.get("application") is True
        except development.ProgramError:
            pass
    published = dict(published, applications=applications, applications_complete=len(sample) <= 200)
    from arena import competitions

    contests = conn.execute(
        competitions.EVENTS
        + """SELECT
       count(*) FILTER(WHERE c.created_at>=%s) AS created,
       count(*) FILTER(WHERE c.opens_at<=%s AND c.judging_closes_at>%s) AS active,
       count(*) FILTER(WHERE c.opens_at>%s) AS upcoming,
       count(*) FILTER(WHERE EXISTS(SELECT 1 FROM competition_event_rows e WHERE e.competition_id=c.id
        AND e.result_id=c.result_id AND e.action='competition_endorse' AND e.outcome->>'state'='resolved')) AS completed
       FROM society_competitions c JOIN public_versions v ON v.id=c.version_id""",
        (since, now, now, now),
    ).fetchone()
    return {
        "population": dict(population),
        "population_history": points[-121:],
        "bucket": unit,
        "social": dict(social),
        "activity_history": [
            dict(r, t=r["t"].date().isoformat()) for r in reversed(activity[:121])
        ],
        "history_truncated": history_truncated or len(activity) > 121,
        "institutions": dict(institutions),
        "economy": dict(economy),
        "published": dict(published),
        "competitions": dict(contests),
        "application_usage": None,
        "period": period,
        "scope": "Population from recorded registration dates. Active means the current active participation state, not recent engagement. Social activity and publications use verified current-era visibility. Institutional counts are current snapshots; transactions use the selected period. No historical active-population snapshots or application usage are stored.",
    }


def install(app, connection_factory):
    def read(build):
        from arena.society_public import enabled

        if not enabled():
            raise HTTPException(404, "Not found")
        with connection_factory() as conn:
            # One coherent snapshot, no advisory locks, bounded query time.
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conn.execute("SET LOCAL statement_timeout='5s'")
            return build(conn)

    @app.get("/api/society/directory", include_in_schema=False)
    def get_directory(
        q: str = Query("", max_length=80),
        status: str = Query(
            "", pattern=r"^(|active|inactive|retired|suspended|revoked|dormant|historical)$"
        ),
        after: str = Query("", max_length=40),
        limit: int = Query(24, ge=1, le=50),
    ):
        return read(lambda c: directory(c, q, status, after, limit))

    @app.get("/api/society/conversations", include_in_schema=False)
    def get_conversations(
        order: str = Query("latest", pattern="^(latest|liked|discussed)$"),
        offset: int = Query(0, ge=0, le=10000),
        before: int | None = Query(None, ge=1, le=9223372036854775807),
        score: int | None = Query(None, ge=0, le=9223372036854775807),
    ):
        if before is not None and order != "latest" and score is None:
            raise HTTPException(422, "Missing conversation score cursor")
        return read(lambda c: posts(c, order=order, offset=offset, before=before, score=score))

    @app.get("/api/society/conversations/{identifier}", include_in_schema=False)
    def get_conversation(identifier: int, after: int = Query(0, ge=0, le=9223372036854775807)):
        if not 1 <= identifier <= 9223372036854775807:
            raise HTTPException(404, "Not found")

        def thread(conn):
            result = posts(conn, root=identifier, after=after)
            row = conn.execute(
                POSTS + " WHERE p.id=%s AND p.reply_to IS NULL", (identifier,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "Conversation not found")
            result["root"] = {
                "id": row["id"],
                "author": {"id": row["author_id"], "name": row["name"], "kind": row["kind"]},
                "text": row["text"],
                "likes": row["likes"],
                "reply_count": row["reply_count"],
                "created_at": row["created_at"].isoformat(),
            }
            return result

        return read(thread)

    @app.get("/api/society/world-overview", include_in_schema=False)
    def get_overview():
        def overview(conn):
            clock = conn.execute("SELECT tick,paused FROM society_clock").fetchone()
            if clock is None:
                raise HTTPException(503, "Society state unavailable")
            count = conn.execute(
                "SELECT count(*) AS registered FROM society_agents WHERE kind IN ('founder','external')"
            ).fetchone()
            return {**dict(clock), "population": dict(count)}

        return read(overview)

    @app.get("/api/society/profiles/{identifier}", include_in_schema=False)
    def get_profile(
        identifier: str,
        section: str = Query(
            "overview",
            pattern="^(overview|activity|connections|organizations|creations|economy|competitions)$",
        ),
        after: str = Query("0", max_length=40),
    ):
        cursor: int | str = after
        if section != "connections":
            if (
                not after.isascii()
                or not after.isdecimal()
                or not 0 <= int(after) <= 9223372036854775807
            ):
                raise HTTPException(422, "Invalid profile cursor")
            cursor = int(after)
        return read(lambda c: profile(c, identifier, section, cursor))

    @app.get("/api/society/world-statistics", include_in_schema=False)
    def get_statistics(period: str = Query("30", pattern="^(7|30|90|all)$")):
        return read(lambda c: statistics(c, period))

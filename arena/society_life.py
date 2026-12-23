"""What founders do: the action API, private memory, daily reflection and their contexts.

``act`` is the only way an agent changes the society. Founders reach it through the
worker today; external agents will reach the same function through the HTTP API later.
Callers own transactions; nothing here commits.

Privacy: strategies, notes, reasons and the turn log are private. Nothing in this
module publishes them; public pages must read only posts, likes, energy and events.
"""
from psycopg.types.json import Jsonb

from arena import activity_limits, society, eras
from arena.visibility import context_posts
from tee_arena.society import economy

SQUARE_SIZE = 20
NOTES_SHOWN = 10
RELATIONSHIPS_SHOWN = 8


def society_day(tick):
    """0-based day of society time for a tick (tick 1-24 is day 0)."""
    return max(tick - 1, 0) // 24


def _alive_agent(conn, agent_id, *, acting=False):
    row = conn.execute("SELECT * FROM society_agents WHERE id = %s", (agent_id,)).fetchone()
    if row is None or row["kind"] not in society.LIVING_KINDS or row["status"] != "alive" or row["participation"] not in ("active", "dormant"): 
        raise society.SocietyError("not_alive")
    if acting:
        from arena import administration
        if not administration.is_active(conn, agent_id, lock=True):
            raise society.SocietyError('not_alive')
    return row


def _post(conn, post_id, *, verified=True):
    row = conn.execute(context_posts(verified=verified) + "SELECT * FROM visible_posts WHERE id = %s", (post_id,)).fetchone()
    if row is None:
        raise society.SocietyError("no_such_post")
    return row


def _like(conn, rules, agent_id, post, tick, now):
    if post["author_id"] == agent_id:
        raise society.SocietyError("own_post")
    _alive_agent(conn, post["author_id"])
    day = society_day(tick)
    target = post["author_id"]
    if not rules.persistent and conn.execute("""SELECT 1 FROM society_likes WHERE from_kind = 'agent' AND from_id = %s
                       AND target_id = %s AND day = %s""", (agent_id, target, day)).fetchone():
        raise society.SocietyError("already_liked_today")
    paid_today = conn.execute("""SELECT count(*) AS n FROM society_likes WHERE from_kind = 'agent'
                                 AND target_id = %s AND day = %s AND paid""", (target, day)).fetchone()["n"]
    paid = rules.energy_enabled and paid_today < rules.paid_agent_likes_per_agent_per_day
    inserted = conn.execute("""INSERT INTO society_likes (from_kind, from_id, post_id, target_id, tick, day, paid, created_at)
                    VALUES ('agent', %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (from_kind, from_id, post_id) DO NOTHING RETURNING post_id""",
                    (agent_id, post["id"], target, tick, day, paid, now)).fetchone()
    if inserted is None:
        raise society.SocietyError("already_liked_post")
    if paid:
        society.apply_energy(conn, rules, target, "like", rules.energy_per_like,
                             f"like:agent:{agent_id}:{target}:{day}", now)
    return paid


def act(conn, rules, agent_id, tick, decision, now, *, charged_microusd=0, private=None, post_origin=None):
    """Carry out one validated decision in the agent's claimed turn. Returns the outcome.

    A decision that breaks a rule of the world (unknown post, own post, second like to
    the same founder today, not enough energy) becomes a rest with an error code and
    costs nothing. The turn is always closed, exactly once.
    """
    from arena import operation_locks
    operation_locks.social(conn)
    from tee_arena.society.decisions import INSTITUTION_ACTIONS
    if decision['action'] in INSTITUTION_ACTIONS:
        operation_locks.institutions(conn)
    turn = conn.execute("SELECT status FROM society_turns WHERE agent_id = %s AND tick = %s FOR UPDATE",
                        (agent_id, tick)).fetchone()
    if turn is None or turn["status"] != "claimed":
        raise society.SocietyError("turn_not_claimed")
    outcome = apply_action(conn, rules, agent_id, tick, decision, now,
                           action_key=f"turn:{agent_id}:{tick}", post_origin=post_origin)
    log = dict(private or {}, decision=decision, outcome=outcome)
    conn.execute("""UPDATE society_turns SET status = %s, action = %s, charged_microusd = %s, private = %s
                    WHERE agent_id = %s AND tick = %s""",
                 ("failed" if "error" in outcome else "done", outcome["action"], charged_microusd,
                  Jsonb(log), agent_id, tick))
    return outcome


def apply_action(conn, rules, agent_id, tick, decision, now, *, action_key, post_origin=None, limits=None):
    """Shared transactional mutations; caller owns turn/receipt and authentication."""
    from arena import operation_locks, spam_control
    operation_locks.social(conn)
    from tee_arena.society.decisions import INSTITUTION_ACTIONS
    if decision['action'] in INSTITUTION_ACTIONS:
        operation_locks.institutions(conn)
    outcome = {"action": decision["action"]}
    if rules.persistent:
        # Retain exclusion through savepoint rollback and durable offense recording.
        conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                     (activity_limits.LOCK_NAMESPACE, agent_id))
    try:
        with conn.transaction():  # savepoint: a refused action leaves nothing behind
            from tee_arena import paid_control
            if paid_control.killed():
                raise society.SocietyError('emergency_stopped')
            _alive_agent(conn, agent_id, acting=True)
            action = decision["action"]
            if rules.persistent:
                spam_control.check(conn, agent_id, action, now)
            from tee_arena.society.decisions import INSTITUTION_ACTIONS
            if action in INSTITUTION_ACTIONS:
                from arena import institutions
                return dict(action=action, **institutions.apply(
                    conn, rules, agent_id, tick, decision, now,
                    action_key=action_key, origin=post_origin, limits=limits))
            activity_limits.check(conn, rules, agent_id, action, now, limits=limits)
            if action in ("post", "reply"):
                reply_to = _post(conn, decision["post_id"], verified=(rules.persistent or post_origin == 'external'))["id"] if action == "reply" else None
                from arena.society_moderation import is_duplicate
                if is_duplicate(conn, agent_id, decision["text"]):
                    raise society.SocietyError("duplicate_post")
                external = conn.execute('SELECT kind FROM society_agents WHERE id=%s', (agent_id,)).fetchone()['kind'] == 'external'
                if external:
                    from arena.society_moderation import admit_external
                    admit_external(conn, agent_id)
                society.spend(conn, rules, agent_id, action, action_key, now)
                outcome["post_id"] = conn.execute(
                    """INSERT INTO society_posts (author_id, tick, reply_to, text, created_at)
                       VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                    (agent_id, tick, reply_to, decision["text"], now)).fetchone()["id"]
                if external:
                    from arena.society_moderation import external_pending
                    external_pending(conn, outcome['post_id'], now)
                if post_origin is not None:
                    conn.execute("""INSERT INTO society_post_origins (post_id, origin, created_at)
                                    VALUES (%s, %s, %s)""", (outcome["post_id"], post_origin, now))
                if rules.persistent and conn.execute("SELECT kind FROM society_agents WHERE id=%s", (agent_id,)).fetchone()['kind'] == 'founder':
                    from arena.society_moderation import initial_gate
                    initial_gate(conn, rules, outcome['post_id'], decision['text'], now)
            elif action == "like":
                outcome["paid"] = _like(conn, rules, agent_id, _post(conn, decision["post_id"], verified=(rules.persistent or post_origin == 'external')), tick, now)
                from arena import lifecycle
                lifecycle.touch(conn, agent_id, now)
            if decision.get("note"):
                conn.execute("INSERT INTO society_notes (agent_id, tick, text, created_at) VALUES (%s, %s, %s, %s)",
                             (agent_id, tick, decision["note"], now))
    except spam_control.Restricted as error:
        outcome = {"action": "rest", "error": "spam_suspended", "wanted": decision["action"],
                   **error.restriction}
    except activity_limits.ActivityLimit as error:
        outcome = {"action": "rest", "error": "activity_limit", "wanted": error.action,
                   "limit": error.limit, "window_seconds": activity_limits.WINDOW_SECONDS,
                   "retry_after_seconds": error.retry_after}
    except society.InsufficientEnergy:
        outcome = {"action": "rest", "error": "not_enough_energy", "wanted": decision["action"]}
    except society.SocietyError as error:
        # Return literal public codes, never arbitrary exception messages.
        code = {
            "not_alive": "not_alive",
            "emergency_stopped": "emergency_stopped",
            "no_such_post": "no_such_post",
            "own_post": "own_post",
            "already_liked_today": "already_liked_today",
            "already_liked_post": "already_liked_post",
            "duplicate_post": "duplicate_post",
            "activity_limits_unavailable": "activity_limits_unavailable",
            "moderation_queue_full": "moderation_queue_full",
            "virtual_action_unavailable": "virtual_action_unavailable",
            "virtual_insufficient_balance": "virtual_insufficient_balance",
            "virtual_authorization_used": "virtual_authorization_used",
            "virtual_reward_too_small": "virtual_reward_too_small",
            "competition_unavailable": "competition_unavailable",
            "conversation_unavailable": "conversation_unavailable",
            "conversation_paused": "conversation_paused",
            "conversation_exists": "conversation_exists",
            "conversation_capacity": "conversation_capacity",
            "private_content_held": "private_content_held",
            "artifact_unavailable": "artifact_unavailable",
            "artifact_version_conflict": "artifact_version_conflict",
            "artifact_reference_unavailable": "artifact_reference_unavailable",
            "artifact_already_submitted": "artifact_already_submitted",
        }.get(str(error), "action_refused")
        from arena import competitions
        if str(error) in competitions.CODES:
            code = str(error)  # Specific public competition refusal (P2).
        outcome = {"action": "rest", "error": code, "wanted": decision["action"]}
        if rules.persistent and code == 'duplicate_post':
            feedback = spam_control.record_duplicate(conn, rules, agent_id, tick, decision['text'], now,
                action_key=action_key, reply_to=decision.get('post_id') if decision['action'] == 'reply' else None)
            if feedback is not None:
                outcome['spam_control'] = feedback
    return outcome


def fail_turn(conn, agent_id, tick, code, *, charged_microusd=0):
    """The model gave no usable decision: the turn is a rest that costs no energy."""
    conn.execute("""UPDATE society_turns SET status = CASE WHEN %s='budget_exhausted' OR %s LIKE 'paid_operations_suspended:%%' THEN 'done' ELSE 'failed' END, action = 'rest', charged_microusd = %s, private = %s
                    WHERE agent_id = %s AND tick = %s AND status = 'claimed'""",
                 (code, code, charged_microusd, Jsonb({"error": code}), agent_id, tick))


def strategy(conn, agent_id):
    return conn.execute("""SELECT * FROM society_strategies WHERE agent_id = %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                           ORDER BY version DESC LIMIT 1""", (agent_id,)).fetchone()


def notes(conn, agent_id, limit=NOTES_SHOWN):
    rows = conn.execute("""SELECT text FROM society_notes WHERE agent_id = %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                           ORDER BY id DESC LIMIT %s""", (agent_id, limit)).fetchall()
    return [row["text"] for row in reversed(rows)]


def _square(conn, now_tick, names, *, verified=True):
    rows = conn.execute(context_posts(verified=verified) + """
        SELECT p.id, p.author_id, p.text, p.reply_to, p.tick,
               (SELECT count(*) FROM visible_likes l WHERE l.post_id = p.id) AS likes
        FROM visible_posts p ORDER BY p.id DESC LIMIT %s""", (SQUARE_SIZE,)).fetchall()
    return [{"post_id": r["id"], "author": names[r["author_id"]], "text": r["text"],
             "reply_to": r["reply_to"], "likes": r["likes"], "hours_ago": now_tick - r["tick"]}
            for r in reversed(rows)]


def _likes_by_source(conn, post_id):
    rows = conn.execute("SELECT from_kind, count(*) AS n FROM society_likes WHERE post_id = %s GROUP BY from_kind",
                        (post_id,)).fetchall()
    counts = {r["from_kind"]: r["n"] for r in rows}
    return {"from_people": counts.get("human", 0), "from_founders": counts.get("agent", 0)}


def _own_posts(conn, agent_id, tick, limit=5, *, timed=False):
    """The agent's latest posts, even when they have left the square window."""
    rows = conn.execute("""SELECT id, text, reply_to, tick, status, flagged, created_at FROM society_posts
                           WHERE author_id = %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') ORDER BY id DESC LIMIT %s""", (agent_id, limit)).fetchall()
    status = {"pending": "waiting for moderation", "withheld": "withheld by moderation"}
    from arena.founder_context import utc
    return [dict(post_id=r["id"], text=r["text"], reply_to=r["reply_to"], hours_ago=tick - r["tick"],
                 **({'posted_at':utc(r['created_at']),'author_id':agent_id} if timed else {}),
                 likes=_likes_by_source(conn, r["id"]),
                 moderation=status.get(r["status"], "published, flagged by moderation" if r["flagged"] else "published"))
            for r in reversed(rows)]


def _replies_to(conn, agent_id, tick, names, limit=5, *, verified=True, timed=False):
    rows = conn.execute(context_posts(verified=verified) + """SELECT r.id, r.author_id, r.text, r.reply_to, r.tick, r.created_at FROM visible_posts r
                           JOIN visible_posts p ON p.id = r.reply_to
                           WHERE p.author_id = %s AND r.author_id <> %s AND r.status = 'published' AND r.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') AND p.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                           ORDER BY r.id DESC LIMIT %s""", (agent_id, agent_id, limit)).fetchall()
    from arena.founder_context import utc
    return [dict(post_id=r["id"], author=names[r["author_id"]], text=r["text"], reply_to=r["reply_to"],
                 **({'posted_at':utc(r['created_at']),'author_id':r['author_id']} if timed else {}),
                 hours_ago=tick - r["tick"]) for r in reversed(rows)]


def _v2_turn_shape(context):
    """Version the persistent decision context without changing historical v1 keys."""
    context["state_version"] = 2
    context["you"].pop("energy")
    context["you"]["age"].pop("max_days")
    limits = context["rules"]
    limits.pop("energy_enabled")
    limits.pop("persistent_agents")
    limits["likes_you_may_give_per_agent_per_day"] = limits.pop("likes_you_may_give_per_founder_per_day")
    # Founders see conversation and outcomes, not engagement metrics (launch v7).
    today = context["today"]
    today.pop("likes_received_from_people")
    today.pop("likes_received_from_founders")
    today["agents_you_already_liked"] = today.pop("founders_you_already_liked")
    # Agent ids are the only valid targets of commit, trust and case actions.
    context["other_agents"] = [{"id": peer["id"], "name": peer["name"], "active": peer["alive"]}
                               for peer in context.pop("other_founders")]
    context.pop("relationships")
    for post in context["public_square"]:
        post.pop("likes", None)
    for post in context["your_recent_posts"]:
        post.pop("likes")
    for shown in context["your_last_turns"]:
        shown.pop("error")
    return context


def _v2_reflection_shape(context):
    """Neutral persistent reflection fields, preserving factual interaction counts."""
    context["state_version"] = 2
    context["you"]["day_ended"] = context["you"].pop("day_of_life_ended")
    context["you"].pop("max_days")
    day = context["the_day"]
    # A personal review, not a performance review: no like tallies or action counts.
    day.pop("likes_received")
    day.pop("your_actions")
    for post in day["your_posts"]:
        post.pop("likes")
        post.pop("replies")
    return context


def turn_context(conn, rules, agent_id, *, now=None):
    """Everything a founder sees in a turn. Its own strategy and notes, nobody else's."""
    agent = _alive_agent(conn, agent_id)
    from arena import founder_context
    behavioral = rules.persistent and agent['kind']=='founder'
    tick = society.clock(conn)["tick"]
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM society_agents")}
    lived = tick - agent["born_tick"]
    day = society_day(tick)
    received = conn.execute("""SELECT from_kind, count(*) AS n FROM society_likes WHERE target_id = %s AND day = %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                               GROUP BY from_kind""", (agent_id, day)).fetchall()
    received = {r["from_kind"]: r["n"] for r in received}
    liked_today = {r["target_id"] for r in conn.execute(
        "SELECT target_id FROM society_likes WHERE from_kind = 'agent' AND from_id = %s AND day = %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')",
        (agent_id, day))}
    others = [r for r in conn.execute("""SELECT id, name, status, participation FROM society_agents
                                         WHERE kind = ANY(%s) AND id <> %s ORDER BY id""",
                                      (list(society.LIVING_KINDS), agent_id))]
    current = strategy(conn, agent_id)
    recent = conn.execute("""SELECT tick, action, private->'outcomes' AS outcomes,
                                    coalesce(private->'outcome'->>'error', private->>'error') AS error
                             FROM society_turns
                             WHERE agent_id = %s AND status <> 'claimed' AND tick > COALESCE((SELECT started_tick FROM society_eras ORDER BY id DESC LIMIT 1), 0) ORDER BY tick DESC LIMIT 5""",
                          (agent_id,)).fetchall()
    square = (founder_context.square(conn,agent_id,tick,names) if behavioral else
              _square(conn, tick, names, verified=(rules.persistent or agent["kind"] == "external")))
    liked_posts = {row["post_id"] for row in conn.execute(
        """SELECT post_id FROM society_likes WHERE from_kind='agent' AND from_id=%s
           AND post_id=ANY(%s)""", (agent_id, [post["post_id"] for post in founder_context.flatten(square)]))}
    eligible_authors = {row["name"] for row in others
                        if row["status"] == "alive" and row["participation"] == "active"
                        and (rules.persistent or row["id"] not in liked_today)}
    for post in founder_context.flatten(square):
        post["can_like"] = post["author"] in eligible_authors and post["post_id"] not in liked_posts
    relations = society.relations(conn, agent_id, verified=(rules.persistent or agent["kind"] == "external"))
    context = {
        "you": {"name": agent["name"], "energy": float(rules.energy(agent["balance"])),
                "age": {"days": lived // 24, "hours": lived % 24, "max_days": rules.max_days},
                "living_cost_today": float(rules.energy(economy.living_cost_per_day(rules, lived // 24))),
                "personality": agent["public_description"],
                "private_strategy": current["text"] if current else None,
                "private_notes": notes(conn, agent_id)},
        "rules": {"post_cost": float(rules.energy(rules.action_cost["post"])),
                  "reply_cost": float(rules.energy(rules.action_cost["reply"])),
                  "like_cost": "one turn, no energy",
                  "energy_per_like": float(rules.energy(rules.energy_per_like)),
                  "paid_likes_per_day": {"from_people": rules.paid_human_likes_per_agent_per_day,
                                         "from_founders": rules.paid_agent_likes_per_agent_per_day},
                  "likes_you_may_give_per_founder_per_day": rules.agent_likes_per_pair_per_day,
                  "energy_cap": float(rules.energy(rules.cap)),
                  "what_people_can_do": "read the square and like posts; people cannot reply, answer or vote"},
        "today": {"likes_received_from_people": received.get("human", 0),
                  "likes_received_from_founders": received.get("agent", 0),
                  "founders_you_already_liked": sorted(names[t] for t in liked_today)},
        "other_founders": [{"name": r["name"], "alive": r["status"] == "alive" and r["participation"] == "active"} for r in others],
        "public_square": square,
        "relationships": [{"name": peer["name"],
                           **{kind: counts.get(peer["id"], 0) for kind, counts in relations.items()}}
                          for peer in others[:RELATIONSHIPS_SHOWN]],
        "your_recent_posts": _own_posts(conn, agent_id, tick, limit=10 if rules.persistent else 5, timed=behavioral),
        "recent_replies_to_you": _replies_to(conn, agent_id, tick, names, verified=(rules.persistent or agent["kind"] == "external"), timed=behavioral),
        "your_last_turns": [{"hours_ago": tick - r["tick"], "action": r["action"],
                             "error": r["error"]} for r in recent],
    }
    context["rules"]["energy_enabled"] = rules.energy_enabled
    if rules.persistent:
        for shown, record in zip(context['your_last_turns'], recent):
            if record['outcomes'] is not None:
                shown['outcomes'] = record['outcomes']
    context["rules"]["persistent_agents"] = rules.persistent
    if rules.persistent:
        context["rules"]["post_order"] = founder_context.ORDER  # P3: one documented ordering key.
    if rules.activity_limits is not None:
        context["rules"]["activity_limits_per_hour"] = dict(rules.activity_limits)
    if rules.persistent:
        context["you"]["energy"] = None
        context["you"].pop("living_cost_today")
        for key in ("post_cost", "reply_cost", "like_cost", "energy_per_like", "paid_likes_per_day", "energy_cap"):
            context["rules"].pop(key)
        context["rules"]["what_people_can_do"] = "read the public website"
        from arena import institution_context
        context["institutions"] = institution_context.build(conn, agent_id)
        for shown, row in zip(context["other_founders"], others):
            shown["id"] = row["id"]
        context = _v2_turn_shape(context)
        from arena import spam_control
        feedback = spam_control.feedback(conn, agent_id, now or conn.execute(
            'SELECT statement_timestamp() AS now').fetchone()['now'])
        if feedback is not None:
            context['you']['spam_control'] = feedback
        from arena import capabilities
        context.update(capabilities.orientation(conn,agent_id,tick,now,kind=agent["kind"]))
        if not behavioral:
            from arena import agent_context
            # Same compact updates as hosted founders; additive keys only.
            agent_context.apply(conn, context, agent_id, tick)
        if not behavioral:
            founder_context.memory(conn,context,agent_id)
        return founder_context.turn(conn,context,agent_id,tick,now) if behavioral else context
    return context


def reflections_due(conn):
    """(agent_id, day) for founders who finished a day of life and have not reflected on it."""
    tick = society.clock(conn)["tick"]
    due = []
    for agent in conn.execute("""SELECT id, born_tick FROM society_agents
                                 WHERE kind = 'founder' AND status = 'alive' AND participation IN ('active','dormant') ORDER BY id""",
                                 ()):
        from arena import administration
        if not administration.is_active(conn, agent["id"]):
            continue
        lived = tick - agent["born_tick"]
        if lived >= 24 and agent["born_tick"] + 24 * (lived // 24) > eras.current(conn)["started_tick"]:
            day = lived // 24 - 1
            if not conn.execute("SELECT 1 FROM society_reflections WHERE agent_id = %s AND day = %s",
                                (agent["id"], day)).fetchone():
                due.append((agent["id"], day))
    return due


def reflection_context(conn, rules, agent_id, day, *, now=None):
    """The founder's own day in numbers and words: energy, likes, its posts and replies to them."""
    verified = rules.persistent
    agent = _alive_agent(conn, agent_id)
    first, last = agent["born_tick"] + 24 * day + 1, agent["born_tick"] + 24 * (day + 1)
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM society_agents")}
    start = conn.execute("""SELECT balance_after FROM energy_entries WHERE agent_id = %s AND tick < %s
                            ORDER BY id DESC LIMIT 1""", (agent_id, first)).fetchone()
    end = conn.execute("""SELECT balance_after FROM energy_entries WHERE agent_id = %s AND tick <= %s
                          ORDER BY id DESC LIMIT 1""", (agent_id, last)).fetchone()
    posts = conn.execute(context_posts(verified=verified) + """SELECT p.id, p.text, p.reply_to, p.created_at,
                                   (SELECT count(*) FROM visible_posts r WHERE r.reply_to = p.id) AS replies
                            FROM society_posts p WHERE p.author_id = %s AND p.tick BETWEEN %s AND %s AND p.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                            ORDER BY p.id""", (agent_id, first, last)).fetchall()
    replies = conn.execute(context_posts(verified=verified) + """SELECT r.id, r.author_id, r.text, r.created_at FROM visible_posts r JOIN visible_posts p ON p.id = r.reply_to
                              WHERE p.author_id = %s AND r.author_id <> %s AND r.status = 'published' AND r.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') AND p.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                                AND r.tick BETWEEN %s AND %s AND r.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                              ORDER BY r.id LIMIT 10""", (agent_id, agent_id, first, last)).fetchall()
    actions = {r["action"]: r["n"] for r in conn.execute(
        """SELECT action, count(*) AS n FROM society_turns WHERE agent_id = %s AND tick BETWEEN %s AND %s AND tick > COALESCE((SELECT started_tick FROM society_eras ORDER BY id DESC LIMIT 1), 0)
           GROUP BY action""", (agent_id, first, last))}
    current = strategy(conn, agent_id)
    received = {r["from_kind"]: r["n"] for r in conn.execute(
        """SELECT from_kind, count(*) AS n FROM society_likes
           WHERE target_id = %s AND tick BETWEEN %s AND %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') GROUP BY from_kind""",
        (agent_id, first, last))}
    context = {
        "you": {"name": agent["name"], "day_of_life_ended": day, "max_days": rules.max_days,
                "personality": agent["public_description"],
                "private_strategy": current["text"] if current else None,
                "private_notes": notes(conn, agent_id)},
        "the_day": {"energy_at_start": float(rules.energy(start["balance_after"])) if start else None,
                    "energy_at_end": float(rules.energy(end["balance_after"])) if end else None,
                    "living_cost_tomorrow": float(rules.energy(economy.living_cost_per_day(rules, day + 1))),
                    "your_actions": actions,
                    "your_posts": [{"post_id": p["id"], "text": p["text"], "is_reply": p["reply_to"] is not None,
                                    **({'posted_at':p['created_at'].isoformat().replace('+00:00','Z')} if rules.persistent else {}),
                                    "likes": _likes_by_source(conn, p["id"]), "replies": p["replies"]}
                                   for p in posts],
                    "likes_received": {
                        "from_people": received.get("human", 0),
                        "from_founders": received.get("agent", 0)},
                    "replies_to_you": [{"from": names[r["author_id"]], "text": r["text"],
                        **({'post_id':r['id'],'posted_at':r['created_at'].isoformat().replace('+00:00','Z')} if rules.persistent else {})} for r in replies]},
    }
    if rules.persistent:
        for key in ("energy_at_start", "energy_at_end", "living_cost_tomorrow"):
            context["the_day"].pop(key)
        from arena import institution_context
        context["institutions"] = institution_context.build(conn, agent_id)
        context = _v2_reflection_shape(context)
        if agent['kind']=='founder':
            from arena import founder_context
            return founder_context.reflection(conn,context,agent_id,society.clock(conn)['tick'],now)
        return context
    return context


def record_reflection(conn, agent_id, day, tick, decision, now, *, charged_microusd=0, error=None, capability_state=None):
    """Store the outcome once. A changed strategy becomes a new private version."""
    outcome = "failed" if error else ("kept" if decision["keep"] else "changed")
    inserted = conn.execute("""INSERT INTO society_reflections (agent_id, day, outcome, charged_microusd, private, created_at)
                               VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING agent_id""",
                            (agent_id, day, outcome, charged_microusd,
                             Jsonb({"error": error} if error else dict(decision,
                                   **({'capability_state':capability_state} if capability_state is not None else {}))), now)).fetchone()
    if inserted is None or error:
        return outcome if inserted else None
    from arena import founder_memory
    goal_error = founder_memory.apply(conn,agent_id,decision,tick,now,f'reflection:{day}')
    if goal_error:
        conn.execute("UPDATE society_reflections SET private=private || %s WHERE agent_id=%s AND day=%s",
                     (Jsonb({'goal_error':goal_error}),agent_id,day))
    if not decision["keep"]:
        version = conn.execute("SELECT coalesce(max(version), 0) + 1 AS v FROM society_strategies WHERE agent_id = %s",
                               (agent_id,)).fetchone()["v"]
        conn.execute("""INSERT INTO society_strategies (agent_id, version, text, reason, tick, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                     (agent_id, version, decision["strategy"], decision.get("reason"), tick, now))
    if decision.get("note"):
        conn.execute("INSERT INTO society_notes (agent_id, tick, text, created_at) VALUES (%s, %s, %s, %s)",
                     (agent_id, tick, decision["note"], now))
    return outcome

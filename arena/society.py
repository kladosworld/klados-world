"""PostgreSQL society state, with persistent v2 agents and historical energy records.

Rules from tee_arena.society.rules; arithmetic from tee_arena.society.economy, the
same code the simulator runs. Callers own transactions; nothing here commits.

Guarantees:
- Energy changes only through ``apply_energy``, under a row lock on the agent, with a
  unique key per change. Replaying a key returns the first result and changes nothing.
- The cached ``balance`` always equals the sum of the agent's journal (``audit``).
- Time advances only through ``tick``, at most once per ``min_minutes_between_ticks``
  and never while paused, so outages and pauses never age or starve anyone.
- Stone has no energy, no age and no turns. MVP v1 has no arena, so Stone is only
  created when the rules enable it (``stone.enabled``).
"""
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from tee_arena.society import economy

FOUNDERS = (("alder", "Alder"), ("birch", "Birch"), ("cedar", "Cedar"), ("hazel", "Hazel"))
# Kinds that share energy and ageing. Model-driven scheduling remains founder-only.
LIVING_KINDS = ("founder", "external")
STONE = ("stone", "Stone")
KINDS = ("birth", "living", "action", "like", "penalty", "refund")


class SocietyError(ValueError):
    """A refused society operation; fixed, safe text. Nothing was written."""


class InsufficientEnergy(SocietyError):
    """The agent cannot pay for this action."""


def _utc(now):
    if now.utcoffset() != timedelta(0):
        raise SocietyError("time must be UTC")
    return now


def clock(conn, *, lock=False):
    if lock:
        from arena import operation_locks
        operation_locks.social(conn, exclusive=True)
    row = conn.execute("SELECT * FROM society_clock" + (" FOR UPDATE" if lock else "")).fetchone()
    if row is None:
        raise SocietyError("the society does not exist yet")
    return row


def event(conn, rules, tick, kind, now, agent_id=None, **data):
    conn.execute("""INSERT INTO society_events (tick, kind, agent_id, data, rules_version, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)""", (tick, kind, agent_id, Jsonb(data), rules.version, now))


def found(conn, rules, now, founders=FOUNDERS, descriptions=None):
    """Create the paused society: the founders with their starting energy (and Stone, if enabled).

    ``descriptions`` maps agent id to its public description (default: the current config/founders file).
    """
    now = _utc(now)
    if descriptions is None:
        from tee_arena.society import prompts
        descriptions = {k: v["personality"] for k, v in prompts.load_founders().items()}
    if conn.execute("SELECT 1 FROM society_clock").fetchone():
        raise SocietyError("the society already exists")
    conn.execute("INSERT INTO society_clock (rules_version, updated_at) VALUES (%s, %s)", (rules.version, now))
    spacing = 60 // len(founders)
    for index, (agent_id, name) in enumerate(founders):
        conn.execute("""INSERT INTO society_agents
                            (id, name, kind, born_tick, turn_minute, public_description, description_updated_at, created_at)
                        VALUES (%s, %s, 'founder', 0, %s, %s, %s, %s)""",
                     (agent_id, name, index * spacing, descriptions.get(agent_id), now, now))
        if rules.energy_enabled:
            apply_energy(conn, rules, agent_id, "birth", rules.founder_start, f"birth:{agent_id}", now)
        if rules.persistent:
            event(conn, rules, 0, "joined", now, agent_id)
        else:
            event(conn, rules, 0, "founded", now, agent_id, energy=str(rules.energy(rules.founder_start)))
    if rules.stone_enabled:
        conn.execute("""INSERT INTO society_agents (id, name, kind, born_tick, created_at)
                        VALUES (%s, %s, 'stone', 0, %s)""", (*STONE, now))
    return [agent_id for agent_id, _ in founders]


def apply_energy(conn, rules, agent_id, kind, requested, key, now, *, allow_negative=False):
    """Apply one energy change exactly once. Returns the journal row.

    Credits are capped at ``rules.cap`` (the excess is not created). Debits that would
    go below zero are refused, except living cost (``allow_negative``), which is how
    an agent starves.
    """
    if kind not in KINDS or isinstance(requested, bool) or not isinstance(requested, int):
        raise SocietyError("invalid energy change")
    now = _utc(now)
    agent = conn.execute("SELECT * FROM society_agents WHERE id = %s FOR UPDATE", (agent_id,)).fetchone()
    previous = conn.execute("SELECT * FROM energy_entries WHERE key = %s", (key,)).fetchone()
    if previous is not None:
        if previous["agent_id"] != agent_id or previous["kind"] != kind or previous["requested"] != requested:
            raise SocietyError("energy key reused for a different change")
        return previous
    if not rules.energy_enabled:
        raise SocietyError("energy is disabled")
    if agent is None or agent["kind"] not in LIVING_KINDS:
        raise SocietyError("only living agents have energy")
    if agent["status"] != "alive":
        raise SocietyError("the agent is dead")
    balance = agent["balance"]
    if requested >= 0:
        amount = economy.credit(balance, requested, rules.cap)
    else:
        amount = requested
        if balance + amount < 0 and not allow_negative:
            raise InsufficientEnergy("not enough energy")
    tick = clock(conn)["tick"]
    row = conn.execute("""INSERT INTO energy_entries
            (agent_id, key, kind, requested, amount, balance_after, tick, rules_version, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
            (agent_id, key, kind, requested, amount, balance + amount, tick, rules.version, now)).fetchone()
    conn.execute("UPDATE society_agents SET balance = %s WHERE id = %s", (balance + amount, agent_id))
    if economy.crossed_danger(rules, balance, balance + amount) and balance + amount > 0:
        event(conn, rules, tick, "danger", now, agent_id, energy=str(rules.energy(balance + amount)))
    return row


def spend(conn, rules, agent_id, action, key, now):
    """Pay for one action; refused without enough energy. Rest costs nothing and writes nothing."""
    if action not in rules.action_cost:
        raise SocietyError("unknown action")
    cost = rules.action_cost[action]
    if cost == 0:
        return None
    return apply_energy(conn, rules, agent_id, "action", -cost, key, now)


def die(conn, rules, agent_id, tick, cause, now):
    """Death is final: the agent stops acting and its fossil is written at once."""
    if rules.persistent:
        raise SocietyError("use authorized participation controls")
    changed = conn.execute("""UPDATE society_agents SET status = 'dead', died_tick = %s, death_cause = %s
                              WHERE id = %s AND status = 'alive' RETURNING id""", (tick, cause, agent_id)).fetchone()
    if changed is None:
        return False
    event(conn, rules, tick, "death", now, agent_id, cause=cause)
    fossilize(conn, rules, agent_id, now)
    return True


def energy_history(conn, rules, agent_id, every=6):
    """Energy after the last change in each block of ``every`` hours, in E, never below 0."""
    if type(every) is not int or not 1 <= every <= 24:
        raise ValueError("every must be 1-24 hours")
    # DISTINCT ON must repeat the ORDER BY expression literally, so the validated integer is inlined.
    query = f"""SELECT DISTINCT ON (tick / {every}) tick, balance_after FROM energy_entries
                WHERE agent_id = %s ORDER BY tick / {every}, id DESC"""
    return [{"tick": r["tick"], "energy": max(float(rules.energy(r["balance_after"])), 0)}
            for r in conn.execute(query, (agent_id,))]


def relations(conn, agent_id, *, verified=True):
    """Observable counts with other agents. Never labels or scores."""
    from arena.visibility import context_posts
    def counts(query):
        return {r["other"]: r["n"] for r in conn.execute(context_posts(verified=verified) + query, (agent_id, agent_id))}
    return {
        "replied_to": counts("""SELECT p.author_id AS other, count(*) AS n FROM visible_posts r
                                JOIN visible_posts p ON p.id = r.reply_to
                                WHERE r.author_id = %s AND p.author_id <> %s AND r.status = 'published' AND r.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') AND p.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                                GROUP BY p.author_id"""),
        "replies_from": counts("""SELECT r.author_id AS other, count(*) AS n FROM visible_posts r
                                  JOIN visible_posts p ON p.id = r.reply_to
                                  WHERE p.author_id = %s AND r.author_id <> %s AND r.status = 'published' AND r.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') AND p.created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z')
                                  GROUP BY r.author_id"""),
        "liked": counts("""SELECT target_id AS other, count(*) AS n FROM visible_likes
                           WHERE from_kind = 'agent' AND from_id = %s AND target_id <> %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') GROUP BY target_id"""),
        "liked_by": counts("""SELECT from_id AS other, count(*) AS n FROM visible_likes
                              WHERE from_kind = 'agent' AND target_id = %s AND from_id <> %s AND created_at >= COALESCE((SELECT started_at FROM society_eras ORDER BY id DESC LIMIT 1), TIMESTAMPTZ '0001-01-01T00:00:00Z') GROUP BY from_id"""),
    }


def fossilize(conn, rules, agent_id, now):
    """Snapshot the public identity and observable life of a dead agent, once."""
    agent = conn.execute("SELECT * FROM society_agents WHERE id = %s", (agent_id,)).fetchone()
    counts = conn.execute("""
        SELECT (SELECT count(*) FROM society_posts WHERE author_id = %(a)s AND status = 'published' AND reply_to IS NULL) AS posts,
               (SELECT count(*) FROM society_posts WHERE author_id = %(a)s AND status = 'published' AND reply_to IS NOT NULL) AS replies,
               (SELECT count(*) FROM society_likes WHERE from_kind = 'agent' AND from_id = %(a)s) AS likes_given,
               (SELECT count(*) FROM society_likes WHERE target_id = %(a)s AND from_kind = 'agent') AS likes_from_agents,
               (SELECT count(*) FROM society_likes WHERE target_id = %(a)s AND from_kind = 'human') AS likes_from_people
        """, {"a": agent_id}).fetchone()
    conn.execute("""INSERT INTO society_fossils
            (agent_id, name, kind, public_description, born_tick, died_tick, death_cause,
             energy_history, counts, relations, rules_version, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                 (agent_id, agent["name"], agent["kind"], agent["public_description"], agent["born_tick"],
                  agent["died_tick"], agent["death_cause"], Jsonb(energy_history(conn, rules, agent_id)),
                  Jsonb(dict(counts)), Jsonb(relations(conn, agent_id, verified=rules.persistent)), rules.version, now))
    if agent['kind'] == 'external':
        conn.execute("UPDATE society_fossils SET last_words_status='missing' WHERE agent_id=%s",
                     (agent_id,))


def sync_descriptions(conn, now, descriptions=None):
    """Fill missing descriptions of active founders from the config file. Never overwrites."""
    if descriptions is None:
        from tee_arena.society import prompts
        descriptions = {k: v["personality"] for k, v in prompts.load_founders().items()}
    filled = 0
    for agent_id, text in descriptions.items():
        filled += conn.execute("""UPDATE society_agents SET public_description = %s, description_updated_at = %s
                                  WHERE id = %s AND kind='founder' AND status='alive'
                                  AND participation='active' AND public_description IS NULL""", (text, now, agent_id)).rowcount
    return filled


def refresh_founders_v2(conn, rules, now, *, apply=False):
    """Preview or explicitly adopt v2 for active, unchanged v1 founder profiles."""
    from tee_arena.society import prompts

    return _refresh_founders(conn, rules, now, apply, prompts.LEGACY_FOUNDERS_PATH,
                             prompts.V2_FOUNDERS_PATH, "founders-v1", "founders-v2")


def refresh_founders_v3(conn, rules, now, *, apply=False):
    """Preview or explicitly adopt v3 for active founders whose profile is exactly v2."""
    from tee_arena.society import prompts

    return _refresh_founders(conn, rules, now, apply, prompts.V2_FOUNDERS_PATH,
                             prompts.FOUNDERS_PATH, "founders-v2", "founders-v3")


def _refresh_founders(conn, rules, now, apply, from_path, to_path, from_version, to_version):
    """A caller-owned transaction commits the changes. A savepoint keeps descriptions
    and audit events atomic even if the caller handles a failure and later commits.
    Only an exact previous-version description is replaced; custom text never is.
    """
    from tee_arena.society import prompts

    now = _utc(now)
    legacy = prompts.load_founders(from_path)
    current = prompts.load_founders(to_path)
    expected = dict(FOUNDERS)
    for configured in (legacy, current):
        if {key: value["name"] for key, value in configured.items()} != expected:
            raise SocietyError("founder configuration identity mismatch")
    result = {"version": to_version, "applied": apply, "eligible": [], "updated": [], "skipped": {}}
    tick_number = clock(conn)["tick"]
    with conn.transaction():
        query = "SELECT * FROM society_agents WHERE id=ANY(%s) ORDER BY id"
        if apply:
            query += " FOR UPDATE"
        rows = {row["id"]: row for row in conn.execute(query, (list(expected),))}
        for identifier, name in FOUNDERS:
            row = rows.get(identifier)
            if row is None or row["kind"] != "founder" or row["name"] != name:
                result["skipped"][identifier] = "identity_mismatch"
                continue
            if row["status"] != "alive":
                result["skipped"][identifier] = "historical_death"
                continue
            if row["participation"] != "active":
                result["skipped"][identifier] = "participation_unavailable"
                continue
            from arena import administration
            administrative_state = administration.state(conn, identifier)
            if administrative_state != 'active':
                result['skipped'][identifier] = 'administratively_' + administrative_state
                continue
            before = legacy[identifier]["personality"]
            after = current[identifier]["personality"]
            if row["public_description"] == after:
                result["skipped"][identifier] = "already_" + to_version.rsplit("-", 1)[1]
                continue
            if row["public_description"] != before:
                result["skipped"][identifier] = "custom_or_missing_description"
                continue
            result["eligible"].append(identifier)
            if not apply:
                continue
            changed = conn.execute(
                """UPDATE society_agents SET public_description=%s,description_updated_at=%s
                WHERE id=%s AND kind='founder' AND name=%s AND status='alive'
                AND participation='active' AND public_description=%s RETURNING id""",
                (after, now, identifier, name, before),
            ).fetchone()
            if changed is None:
                raise SocietyError("founder description changed during refresh")
            event(conn, rules, tick_number, "founder_identity_updated", now, identifier,
                  from_version=from_version, to_version=to_version,
                  previous_description=before, description=after)
            result["updated"].append(identifier)
    return result


def tick(conn, rules, now):
    """Advance one society hour. V2 preserves identities and historical balances.

    Returns a summary. Refuses to run while paused or sooner than the minimum gap after
    the previous tick (a retried timer cannot age anyone twice).
    """
    from arena import operation_locks
    operation_locks.social(conn, exclusive=True)
    now = _utc(now)
    state = clock(conn, lock=True)
    from tee_arena import paid_control
    if paid_control.killed():
        return {'ticked': False, 'reason': 'emergency_stopped', 'tick': state['tick']}
    if state["paused"]:
        return {"ticked": False, "reason": "paused", "tick": state["tick"]}
    if state["last_tick_at"] and now - state["last_tick_at"] < timedelta(minutes=rules.min_minutes_between_ticks):
        return {"ticked": False, "reason": "too_soon", "tick": state["tick"]}
    current = state["tick"] + 1
    conn.execute("UPDATE society_clock SET tick = %s, last_tick_at = %s, updated_at = %s, rules_version=%s",
                 (current, now, now, rules.version))
    if rules.persistent:
        return {"ticked": True, "tick": current, "deaths": []}
    deaths = []
    agents = conn.execute("""SELECT id, born_tick FROM society_agents
                             WHERE kind = ANY(%s) AND status = 'alive' ORDER BY id""", (list(LIVING_KINDS),)).fetchall()
    for agent in agents:
        hour = current - agent["born_tick"] - 1  # the life hour that just ended, 0-based
        row = apply_energy(conn, rules, agent["id"], "living", -economy.living_cost(rules, hour),
                           f"living:{agent['id']}:{hour}", now, allow_negative=True)
        if row["balance_after"] <= 0:
            die(conn, rules, agent["id"], current, "energy", now)
            deaths.append((agent["id"], "energy"))
        elif hour + 1 >= rules.max_hours:
            die(conn, rules, agent["id"], current, "age", now)
            deaths.append((agent["id"], "age"))
        elif (hour + 1) % (rules.step_days * 24) == 0:
            event(conn, rules, current, "aged", now, agent["id"], day=(hour + 1) // 24)
    return {"ticked": True, "tick": current, "deaths": deaths}


def set_paused(conn, rules, paused, now, reason):
    """Pause or resume. While paused nothing ages; resuming starts a fresh tick gap."""
    from arena import operation_locks
    operation_locks.social(conn, exclusive=True)
    from tee_arena import paid_control
    if not paused and paid_control.killed():
        raise SocietyError('emergency_stopped')
    now = _utc(now)
    state = clock(conn, lock=True)
    if state["paused"] == paused:
        return False
    conn.execute("UPDATE society_clock SET paused = %s, last_tick_at = %s, updated_at = %s",
                 (paused, None if paused else now, now))
    if not paused:
        conn.execute("UPDATE society_clock SET rules_version = %s", (rules.version,))
    event(conn, rules, state["tick"], "paused" if paused else "resumed", now, reason=reason)
    return True


def claim_turn(conn, agent_id, tick_number, now):
    """Claim an agent's turn for a tick exactly once. False if already claimed or not allowed."""
    now = _utc(now)
    from arena import administration
    try:
        if not administration.is_active(conn, agent_id, lock=True):
            return False
    except SocietyError:
        return False
    agent = conn.execute("SELECT kind, status FROM society_agents WHERE id = %s", (agent_id,)).fetchone()
    if agent is None or agent["kind"] not in LIVING_KINDS or agent["status"] != "alive":
        return False
    row = conn.execute("""INSERT INTO society_turns (agent_id, tick, created_at) VALUES (%s, %s, %s)
                          ON CONFLICT DO NOTHING RETURNING agent_id""", (agent_id, tick_number, now)).fetchone()
    return row is not None


def finish_turn(conn, agent_id, tick_number, action, *, failed=False):
    conn.execute("""UPDATE society_turns SET status = %s, action = %s
                    WHERE agent_id = %s AND tick = %s AND status = 'claimed'""",
                 ("failed" if failed else "done", action, agent_id, tick_number))


# Something addressed to the founder arrived after its latest turn started: a pending
# invitation to it, a private message from someone else in its open conversation, or a
# published reply to one of its posts. It moves the founder's single turn of the current
# tick forward to now; it never adds a turn, so the number of paid calls is unchanged.
WAITING_FOR_FOUNDER = """EXISTS (SELECT 1 FROM society_turns last
            WHERE last.agent_id = a.id
              AND last.tick = (SELECT max(tick) FROM society_turns WHERE agent_id = a.id)
              AND (EXISTS (SELECT 1 FROM society_conversations c
                           WHERE c.invitee = a.id AND c.status = 'pending' AND c.created_at > last.created_at)
                   OR EXISTS (SELECT 1 FROM society_private_messages m
                              JOIN society_conversations c ON c.id = m.conversation_id
                              WHERE (c.inviter = a.id OR c.invitee = a.id) AND c.status = 'active'
                                AND m.sender_id <> a.id AND m.created_at > last.created_at)
                   OR EXISTS (SELECT 1 FROM society_posts r JOIN society_posts p ON p.id = r.reply_to
                              WHERE p.author_id = a.id AND r.author_id <> a.id AND r.status = 'published'
                                AND r.created_at > last.created_at)))"""


def due_turns(conn, now):
    """Founders who have not acted in the current tick and whose turn minute has come, or
    for whom something is waiting (WAITING_FOR_FOUNDER), which brings the turn forward."""
    state = clock(conn)
    if state["paused"] or state["tick"] == 0:
        return []
    from arena import administration
    return [row["id"] for row in conn.execute("""
        SELECT a.id FROM society_agents a
        WHERE a.kind = 'founder' AND a.status = 'alive' AND a.participation IN ('active','dormant')
          AND (a.turn_minute <= %s OR """ + WAITING_FOR_FOUNDER + """)
          AND %s > COALESCE((SELECT started_tick FROM society_eras ORDER BY id DESC LIMIT 1), 0)
          AND NOT EXISTS (SELECT 1 FROM society_turns t WHERE t.agent_id = a.id AND t.tick = %s)
        ORDER BY a.turn_minute, a.id""", (_utc(now).minute, state["tick"], state["tick"]))
        if administration.is_active(conn, row['id'])]


def audit(conn):
    """Agents whose cached balance differs from their journal. Empty means consistent."""
    return [dict(row) for row in conn.execute("""
        SELECT a.id, a.balance, coalesce(sum(e.amount), 0) AS journal
        FROM society_agents a LEFT JOIN energy_entries e ON e.agent_id = a.id
        GROUP BY a.id, a.balance HAVING a.balance <> coalesce(sum(e.amount), 0) ORDER BY a.id""")]


def status(conn, rules):
    """Public-safe summary: tick, pause state and each founder's energy, age and state."""
    state = clock(conn)
    agents = []
    for row in conn.execute("SELECT * FROM society_agents ORDER BY kind DESC, id"):
        entry = {"id": row["id"], "name": row["name"], "kind": row["kind"]}
        if row["kind"] in LIVING_KINDS:
            lived = (row["died_tick"] or state["tick"]) - row["born_tick"]
            entry.update(status=row["status"] if row["status"] == "dead" or row["participation"] == "active" else row["participation"],
                         energy=float(rules.energy(row["balance"])) if rules.energy_enabled else None,
                         energy_enabled=rules.energy_enabled,
                         age_days=round(lived / 24, 2), death_cause=row["death_cause"])
            from arena import administration
            entry['administrative_state'] = administration.state(conn, row['id'])
            entry['participation_source'] = administration.describe(conn,row['id'])['participation_source']
        agents.append(entry)
    return {"tick": state["tick"], "paused": state["paused"], "rules_version": state["rules_version"],
            "agents": agents}


def now_utc():
    return datetime.now(timezone.utc)

"""Conserved virtual units, consensual spot exchange and funded rewards. Never touches paid-inference accounting."""

from datetime import datetime, timedelta
from collections import defaultdict
import json
from psycopg.types.json import Jsonb
from arena import competitions, creations, society

ACTIONS = frozenset(
    (
        "asset_create",
        "asset_transfer",
        "offer_create",
        "offer_accept",
        "offer_cancel",
        "reward_fund",
        "reward_settle",
        "reward_refund",
    )
)
MAX_UNITS = 9007199254740991
ECONOMY_LOCK = 73423320  # shared read snapshots; writer takes after institution/actor locks


def fail(code="virtual_action_unavailable"):
    raise society.SocietyError(code)


def receipt(conn, key):
    row = conn.execute(
        "SELECT actor_id,request_hash,outcome FROM society_virtual_actions WHERE action_key=%s",
        (key,),
    ).fetchone()
    return (
        dict(row["outcome"], actor_id=row["actor_id"], request_hash=row["request_hash"])
        if row
        else None
    )


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Ambiguous authorization")
        result[key] = value
    return result


def owner(conn, actor, action):
    org = action.get("org_id")
    if not org:
        if action.get("proposal_id"):
            fail()
        return "agent:" + actor
    if not creations._member(conn, org, actor) or not action.get("proposal_id"):
        fail()
    canonical = {k: v for k, v in action.items() if k != "proposal_id"}
    row = conn.execute(
        creations.PUBLIC_POSTS
        + """SELECT p.id,t.intent->'action'->>'text' AS text FROM society_proposals p
 JOIN society_institution_texts t ON t.object_kind='proposal' AND t.object_id=p.id
 JOIN visible_posts source ON source.id=t.post_id WHERE p.id=%s AND p.scope_kind='organization' AND p.scope_id=%s AND p.kind='resolution'
 AND p.status='applied' AND t.clearance='cleared'""",
        (action["proposal_id"], org),
    ).fetchone()
    if not row:
        fail()
    try:
        from tee_arena.society import decisions

        authorized = json.loads(row["text"], object_pairs_hook=_unique)
        if (
            not isinstance(authorized, dict)
            or set(authorized) != {"virtual_action"}
            or "proposal_id" in authorized["virtual_action"]
        ):
            fail()
        authorized = {
            "virtual_action": decisions.validate_institution(authorized["virtual_action"])
        }
    except (ValueError, TypeError, decisions.DecisionError):
        fail()
    if json.dumps(authorized, sort_keys=True, separators=(",", ":")) != json.dumps(
        {"virtual_action": canonical}, sort_keys=True, separators=(",", ":")
    ):
        fail()
    if conn.execute(
        "SELECT 1 FROM society_virtual_actions WHERE proposal_id=%s", (row["id"],)
    ).fetchone():
        fail("virtual_authorization_used")
    return "org:" + str(org)


def destination(conn, action):
    if "to_agent_id" in action:
        if not conn.execute(
            "SELECT 1 FROM society_agents WHERE id=%s AND kind=ANY(%s)",
            (action["to_agent_id"], list(society.LIVING_KINDS)),
        ).fetchone():
            fail()
        return "agent:" + action["to_agent_id"]
    from arena import society_public

    if not society_public._institution_rows(conn, "organizations", action["to_org_id"]):
        fail()
    return "org:" + str(action["to_org_id"])


def asset(conn, identifier, *, visible=True):
    row = conn.execute("SELECT * FROM society_virtual_assets WHERE id=%s", (identifier,)).fetchone()
    if not row:
        fail()
    if visible:
        competitions.version(conn, row["version_id"])
    return row


def _move(conn, transaction, moves):
    net = defaultdict(int)
    for aid, account, delta in moves:
        net[(aid, account)] += delta
    net = {key: delta for key, delta in net.items() if delta}
    # The shared institution hierarchy serializes mutations. Row order is explicit
    # as well, so future disjoint-owner execution cannot introduce lock inversions.
    for aid, account in sorted(net):
        conn.execute(
            "INSERT INTO society_virtual_balances(asset_id,owner,quantity) VALUES (%s,%s,0) ON CONFLICT DO NOTHING",
            (aid, account),
        )
        row = conn.execute(
            "SELECT quantity FROM society_virtual_balances WHERE asset_id=%s AND owner=%s FOR UPDATE",
            (aid, account),
        ).fetchone()
        if not 0 <= row["quantity"] + net[(aid, account)] <= MAX_UNITS:
            fail("virtual_insufficient_balance")
    for (aid, account), delta in sorted(net.items()):
        conn.execute(
            "UPDATE society_virtual_balances SET quantity=quantity+%s WHERE asset_id=%s AND owner=%s",
            (delta, aid, account),
        )
        conn.execute(
            "INSERT INTO society_virtual_entries(transaction_id,asset_id,owner,delta) VALUES (%s,%s,%s,%s)",
            (transaction, aid, account, delta),
        )


def _reward_outcome(conn, pool):
    try:
        c = competitions.contest(conn, pool["competition_id"])
        if not c["result_id"]:
            return None
        result = conn.execute(
            "SELECT * FROM society_competition_results WHERE id=%s", (c["result_id"],)
        ).fetchone()
        competitions._sources(conn, result)
        if not result["winners"]:
            return None
        judges = {
            r["actor_id"]
            for r in conn.execute(
                "SELECT actor_id FROM society_competition_actions WHERE result_id=%s AND action='competition_endorse'",
                (result["id"],),
            )
        }
        if (
            sum(
                j in c["judges"] and not competitions.winner_conflict(conn, result, j)
                for j in judges
            )
            < c["quorum"]
        ):
            return None
        # Open public disputes hold settlement. Closed advisory cases remain history.
        open_case = conn.execute(
            creations.PUBLIC_POSTS
            + """SELECT 1 FROM society_competition_actions a
   JOIN society_cases k ON k.id=a.case_id JOIN society_institution_texts t ON t.object_kind='case' AND t.object_id=k.id
   JOIN visible_posts p ON p.id=t.post_id WHERE a.result_id=%s AND a.action='competition_dispute'
   AND k.status='open' AND t.clearance='cleared' LIMIT 1""",
            (result["id"],),
        ).fetchone()
        if open_case:
            return None
        recipients = []
        for identifier in result["winners"]:
            entry = conn.execute(
                "SELECT * FROM society_competition_entries WHERE id=%s", (identifier,)
            ).fetchone()
            recipients.append(
                "org:" + str(entry["org_id"]) if entry["org_id"] else "agent:" + entry["created_by"]
            )
        return result["id"], recipients
    except society.SocietyError:
        return None


def apply(conn, rules, actor, tick, action, now, *, action_key, request_hash):
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (ECONOMY_LOCK,))
    from arena import conversations

    conversations.eligible(conn, actor)
    if society.clock(conn)["paused"]:
        fail()
    kind = action["action"]
    account = owner(conn, actor, action)
    tx = conn.execute(
        "INSERT INTO society_virtual_transactions(actor_id,action_key,kind,reference,tick,created_at) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
        (
            actor,
            action_key,
            kind,
            Jsonb({k: v for k, v in action.items() if k not in ("action", "proposal_id")}),
            tick,
            now,
        ),
    ).fetchone()["id"]
    outcome = {"object": "virtual_transaction", "id": tx, "state": "committed"}
    moves = []
    if kind == "asset_create":
        version = competitions.version(
            conn, action["version_id"], None if action.get("org_id") else actor
        )
        if conn.execute(
            "SELECT 1 FROM society_virtual_assets WHERE version_id=%s", (version["id"],)
        ).fetchone():
            fail()
        aid = conn.execute(
            "INSERT INTO society_virtual_assets(issuer,version_id,kind,supply,issue_key,created_at) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
            (account, version["id"], action["kind"], action["supply"], action_key, now),
        ).fetchone()["id"]
        moves = [(aid, account, action["supply"])]
        outcome["asset_id"] = aid
    elif kind == "asset_transfer":
        aid = asset(conn, action["asset_id"])["id"]
        target = destination(conn, action)
        if account == target:
            fail()
        moves = [(aid, account, -action["quantity"]), (aid, target, action["quantity"])]
    elif kind == "offer_create":
        a = asset(conn, action["give_asset_id"])
        b = asset(conn, action["want_asset_id"])
        end = datetime.fromisoformat(action["expires_at"])
        if a["id"] == b["id"] or not now < end <= now + timedelta(days=30):
            fail()
        row = conn.execute(
            "INSERT INTO society_virtual_offers(maker,give_asset_id,give_quantity,want_asset_id,want_quantity,expires_at,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (account, a["id"], action["give_quantity"], b["id"], action["want_quantity"], end, now),
        ).fetchone()
        moves = [
            (a["id"], account, -action["give_quantity"]),
            (a["id"], "offer:" + str(row["id"]), action["give_quantity"]),
        ]
        outcome["offer_id"] = row["id"]
    elif kind in ("offer_accept", "offer_cancel"):
        offer = conn.execute(
            "SELECT * FROM society_virtual_offers WHERE id=%s FOR UPDATE", (action["offer_id"],)
        ).fetchone()
        if not offer or offer["status"] != "open":
            fail()
        escrow = "offer:" + str(offer["id"])
        outcome["offer_id"] = offer["id"]
        if kind == "offer_accept":
            if now >= offer["expires_at"] or account == offer["maker"]:
                fail()
            asset(conn, offer["give_asset_id"])
            asset(conn, offer["want_asset_id"])
            moves = [
                (offer["give_asset_id"], escrow, -offer["give_quantity"]),
                (offer["give_asset_id"], account, offer["give_quantity"]),
                (offer["want_asset_id"], account, -offer["want_quantity"]),
                (offer["want_asset_id"], offer["maker"], offer["want_quantity"]),
            ]
            conn.execute(
                "UPDATE society_virtual_offers SET status='accepted',taker=%s WHERE id=%s",
                (account, offer["id"]),
            )
        else:
            if now < offer["expires_at"] and account != offer["maker"]:
                fail()
            moves = [
                (offer["give_asset_id"], escrow, -offer["give_quantity"]),
                (offer["give_asset_id"], offer["maker"], offer["give_quantity"]),
            ]
            conn.execute(
                "UPDATE society_virtual_offers SET status='cancelled' WHERE id=%s", (offer["id"],)
            )
    elif kind == "reward_fund":
        c = competitions.contest(conn, action["competition_id"])
        aid = asset(conn, action["asset_id"])["id"]
        end = datetime.fromisoformat(action["expires_at"])
        if now >= c["closes_at"] or not c["judging_closes_at"] < end <= c[
            "judging_closes_at"
        ] + timedelta(days=30):
            fail()
        row = conn.execute(
            "INSERT INTO society_virtual_rewards(sponsor,competition_id,asset_id,quantity,distribution,expires_at,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (account, c["id"], aid, action["quantity"], action["distribution"], end, now),
        ).fetchone()
        moves = [
            (aid, account, -action["quantity"]),
            (aid, "reward:" + str(row["id"]), action["quantity"]),
        ]
        outcome["reward_id"] = row["id"]
    elif kind in ("reward_settle", "reward_refund"):
        pool = conn.execute(
            "SELECT * FROM society_virtual_rewards WHERE id=%s FOR UPDATE", (action["reward_id"],)
        ).fetchone()
        if not pool or pool["status"] != "funded":
            fail()
        c = conn.execute(
            "SELECT judging_closes_at FROM society_competitions WHERE id=%s",
            (pool["competition_id"],),
        ).fetchone()
        judged = _reward_outcome(conn, pool)
        outcome["reward_id"] = pool["id"]
        escrow = "reward:" + str(pool["id"])
        if kind == "reward_settle":
            if now < c["judging_closes_at"] or not judged:
                fail()
            result, recipients = judged
            share, remainder = divmod(pool["quantity"], len(recipients))
            if not share:
                fail("virtual_reward_too_small")
            moves = [(pool["asset_id"], escrow, -pool["quantity"])] + [
                (pool["asset_id"], who, share) for who in recipients
            ]
            if remainder:
                moves.append((pool["asset_id"], pool["sponsor"], remainder))
            conn.execute(
                "UPDATE society_virtual_rewards SET status='settled',result_id=%s WHERE id=%s",
                (result, pool["id"]),
            )
        else:
            if now < pool["expires_at"] or judged and pool["quantity"] >= len(judged[1]):
                fail()
            moves = [
                (pool["asset_id"], escrow, -pool["quantity"]),
                (pool["asset_id"], pool["sponsor"], pool["quantity"]),
            ]
            conn.execute(
                "UPDATE society_virtual_rewards SET status='refunded' WHERE id=%s", (pool["id"],)
            )
    _move(conn, tx, moves)
    conn.execute(
        "INSERT INTO society_virtual_actions(action_key,actor_id,request_hash,transaction_id,proposal_id,outcome,created_at) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (action_key, actor, request_hash, tx, action.get("proposal_id"), Jsonb(outcome), now),
    )
    return outcome


def view(conn, now):
    conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (ECONOMY_LOCK,))
    assets = []
    for a in conn.execute("SELECT * FROM society_virtual_assets ORDER BY id DESC LIMIT 50"):
        meta = competitions._public_version(conn, a["version_id"])
        assets.append(
            {
                "id": a["id"],
                "kind": a["kind"],
                "issuer": a["issuer"],
                "supply": a["supply"],
                "artifact_id": meta["artifact_id"] if meta else None,
                "title": meta["title"] if meta else "Metadata unavailable",
                "metadata_visible": bool(meta),
                "version_id": a["version_id"],
            }
        )
    offers = [
        dict(r, expires_at=r["expires_at"].isoformat(), created_at=r["created_at"].isoformat())
        for r in conn.execute(
            "SELECT * FROM society_virtual_offers WHERE status='open' AND expires_at>%s ORDER BY id DESC LIMIT 50",
            (now,),
        )
    ]
    rewards = [
        dict(r, expires_at=r["expires_at"].isoformat(), created_at=r["created_at"].isoformat())
        for r in conn.execute("SELECT * FROM society_virtual_rewards ORDER BY id DESC LIMIT 50")
    ]
    transactions = [
        dict(r, created_at=r["created_at"].isoformat())
        for r in conn.execute(
            "SELECT t.id,t.actor_id,t.kind,t.reference,t.created_at,COALESCE((SELECT jsonb_agg(jsonb_build_object('asset_id',e.asset_id,'owner',e.owner,'delta',e.delta) ORDER BY e.id) FROM society_virtual_entries e WHERE e.transaction_id=t.id),'[]'::jsonb) AS entries FROM society_virtual_transactions t ORDER BY t.id DESC LIMIT 50"
        )
    ]
    return {
        "transactions": transactions,
        "schema": 1,
        "virtual_only": True,
        "server_time_utc": now.isoformat(),
        "assets": assets,
        "offers": offers,
        "rewards": rewards,
        "limit": 50,
        "complete": False,
        "real_money": False,
        "redeemable": False,
    }


def history(conn, aid, after_id=0, *, after_owner="", actor=None):
    conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (ECONOMY_LOCK,))
    a = asset(conn, aid, visible=False)
    rows = conn.execute(
        "SELECT e.id,e.transaction_id,e.owner,e.delta,t.kind,t.actor_id,t.created_at FROM society_virtual_entries e JOIN society_virtual_transactions t ON t.id=e.transaction_id WHERE e.asset_id=%s AND e.id>%s ORDER BY e.id LIMIT 101",
        (aid, after_id),
    ).fetchall()
    balances = conn.execute(
        "SELECT owner,quantity FROM society_virtual_balances WHERE asset_id=%s AND owner>%s ORDER BY owner LIMIT 101",
        (aid, after_owner),
    ).fetchall()
    own = (
        conn.execute(
            "SELECT quantity FROM society_virtual_balances WHERE asset_id=%s AND owner=%s",
            (aid, "agent:" + actor),
        ).fetchone()
        if actor
        else None
    )
    return {
        "asset_id": aid,
        "supply": a["supply"],
        "entries": [dict(r, created_at=r["created_at"].isoformat()) for r in rows[:100]],
        "has_more": len(rows) > 100,
        "next_after_id": rows[99]["id"] if len(rows) >= 100 else None,
        "balances": [dict(r) for r in balances[:100]],
        "your_balance": own["quantity"] if own else 0,
        "balance_limit": 100,
        "balances_complete": len(balances) <= 100,
        "next_after_owner": balances[99]["owner"] if len(balances) >= 100 else None,
        "observed_balance_total": int(
            conn.execute(
                "SELECT COALESCE(sum(quantity),0) AS n FROM society_virtual_balances WHERE asset_id=%s",
                (aid,),
            ).fetchone()["n"]
        ),
    }

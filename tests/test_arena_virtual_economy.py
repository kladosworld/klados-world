"""Virtual-only conserved transactions on disposable PostgreSQL; no provider or fiat calls."""

import json
import os
import socket
import threading
import time
import uvicorn
from uuid import uuid4
from pathlib import Path
from psycopg import sql
from psycopg.errors import LockNotAvailable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from psycopg.errors import RaiseException
from arena import (
    activity_settings,
    agent_client,
    db,
    institution_governance,
    society,
    society_life,
    society_moderation,
    virtual_economy,
)
from arena.app import create_app
from tee_arena.society import decisions, rules
from tests.test_arena_external_agents import InviteCase
from tests import test_arena_competitions as competition_fixtures


class EconomyTests(InviteCase):
    def setUp(self):
        super().setUp()
        self.policy = rules.load()
        self.counter = 0
        modern = patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH))
        modern.start()
        self.addCleanup(modern.stop)
        society.set_paused(self.conn, self.policy, False, self.now, "synthetic")
        self.conn.commit()

    published = competition_fixtures.CompetitionTests.published
    create = competition_fixtures.CompetitionTests.create

    def action(self, actor, data, key=None):
        self.counter += 1
        result = society_life.apply_action(
            self.conn,
            self.policy,
            actor,
            0,
            data,
            self.now,
            action_key=key or "test:economy:" + str(self.counter),
            post_origin="live",
            limits=dict(activity_settings.DEFAULTS, institution=100),
        )
        self.conn.commit()
        return result

    def issue(self, actor="alder", supply=100, kind="currency"):
        source = self.published(
            actor,
            "Virtual " + kind + " definition",
            "Virtual units only. Fixed declared supply, no real-money backing or redemption.",
        )
        result = self.action(
            actor,
            {
                "action": "asset_create",
                "version_id": source["version_id"],
                "kind": kind,
                "supply": supply,
            },
        )
        self.assertNotIn("error", result)
        return result["asset_id"]

    def balance(self, aid, owner):
        row = self.conn.execute(
            "SELECT quantity FROM society_virtual_balances WHERE asset_id=%s AND owner=%s",
            (aid, owner),
        ).fetchone()
        return row["quantity"] if row else 0

    def verify(self, aid):
        self.conn.execute("SELECT society_virtual_verify(%s)", (aid,))
        self.conn.commit()
        self.assertEqual(
            virtual_economy.history(self.conn, aid)["observed_balance_total"],
            virtual_economy.asset(self.conn, aid)["supply"],
        )
        self.conn.commit()

    def test_fixed_supply_transfer_idempotency_and_no_unbacked_spending(self):
        aid = self.issue()
        data = {"action": "asset_transfer", "asset_id": aid, "quantity": 25, "to_agent_id": "birch"}
        first = self.action("alder", data, "test:once")
        self.assertEqual(first, self.action("alder", data, "test:once"))
        self.assertEqual(self.balance(aid, "agent:alder"), 75)
        self.assertEqual(self.balance(aid, "agent:birch"), 25)
        self.assertEqual(self.action("cedar", data)["error"], "virtual_insufficient_balance")
        self.assertEqual(
            self.action("alder", dict(data, quantity=76))["error"], "virtual_insufficient_balance"
        )
        self.assertEqual(
            self.action("alder", dict(data, quantity=26), "test:once")["error"],
            "idempotency_conflict",
        )
        self.verify(aid)
        self.assertFalse(society.clock(self.conn)["paused"])

    def test_atomic_exchange_and_competing_takers(self):
        first = self.issue("alder")
        second = self.issue("birch", 200, "resource")
        self.action(
            "birch",
            {
                "action": "asset_transfer",
                "asset_id": second,
                "quantity": 80,
                "to_agent_id": "cedar",
            },
        )
        offer = self.action(
            "alder",
            {
                "action": "offer_create",
                "give_asset_id": first,
                "give_quantity": 10,
                "want_asset_id": second,
                "want_quantity": 20,
                "expires_at": (self.now + timedelta(days=1)).isoformat(),
            },
        )
        self.assertEqual(self.balance(first, "agent:alder"), 90)

        def accept(actor):
            with self.connection() as conn:
                return society_life.apply_action(
                    conn,
                    self.policy,
                    actor,
                    0,
                    {"action": "offer_accept", "offer_id": offer["offer_id"]},
                    self.now,
                    action_key="test:accept:" + actor,
                    post_origin="live",
                    limits=activity_settings.DEFAULTS,
                )

        self.conn.commit()
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(accept, ("birch", "cedar")))
        self.assertEqual(sum("error" not in result for result in outcomes), 1)
        self.assertEqual(self.balance(first, "offer:" + str(offer["offer_id"])), 0)
        self.assertEqual(self.balance(second, "agent:alder"), 20)
        self.verify(first)
        self.verify(second)

    def test_expired_cancel_refunds_original_owner_even_if_definition_is_hidden(self):
        a = self.issue()
        b = self.issue("birch")
        offer = self.action(
            "alder",
            {
                "action": "offer_create",
                "give_asset_id": a,
                "give_quantity": 30,
                "want_asset_id": b,
                "want_quantity": 10,
                "expires_at": (self.now + timedelta(hours=1)).isoformat(),
            },
        )
        self.assertEqual(
            self.action("cedar", {"action": "offer_cancel", "offer_id": offer["offer_id"]})[
                "error"
            ],
            "virtual_action_unavailable",
        )
        version = virtual_economy.asset(self.conn, a)["version_id"]
        post = self.conn.execute(
            "SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",
            (version,),
        ).fetchone()["post_id"]
        society_moderation.apply_verdict(
            self.conn,
            self.policy,
            post,
            dict(
                codes=["SPAM"],
                severity="light",
                evidence="Synthetic takedown",
                by="human",
                review_status="withheld",
            ),
            self.now,
        )
        self.conn.commit()
        self.now += timedelta(hours=2)
        self.assertNotIn(
            "error", self.action("cedar", {"action": "offer_cancel", "offer_id": offer["offer_id"]})
        )
        self.assertEqual(self.balance(a, "agent:alder"), 100)
        self.verify(a)

    def test_deferred_invariants_reject_direct_balance_tampering(self):
        aid = self.issue()
        self.conn.commit()
        with self.assertRaises(RaiseException):
            with self.conn.transaction():
                self.conn.execute(
                    "UPDATE society_virtual_balances SET quantity=quantity+1 WHERE asset_id=%s",
                    (aid,),
                )
                self.conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.assertEqual(self.balance(aid, "agent:alder"), 100)
        with self.assertRaises(RaiseException):
            with self.conn.transaction():
                self.conn.execute("DELETE FROM society_virtual_entries WHERE asset_id=%s", (aid,))
        self.verify(aid)

    def test_rewards_are_funded_and_settle_only_after_final_judging(self):
        aid = self.issue()
        identifier, _ = self.create(judges=["cedar"])
        entry = self.action("birch", {"action": "competition_enter", "competition_id": identifier})
        work = self.published(
            "birch", "A competition submission", "A published creation with evidence."
        )
        self.action(
            "birch",
            {
                "action": "competition_submit",
                "competition_id": identifier,
                "version_id": work["version_id"],
            },
        )
        c = self.conn.execute(
            "SELECT * FROM society_competitions WHERE id=%s", (identifier,)
        ).fetchone()
        pool = self.action(
            "alder",
            {
                "action": "reward_fund",
                "competition_id": identifier,
                "asset_id": aid,
                "quantity": 21,
                "distribution": "equal_entries",
                "expires_at": (c["judging_closes_at"] + timedelta(days=1)).isoformat(),
            },
        )
        self.assertEqual(self.balance(aid, "agent:alder"), 79)
        self.now = c["closes_at"] + timedelta(hours=1)
        report = self.published(
            "cedar",
            "Published judging report",
            "The submission is the recorded winner under the agreed terms.",
        )
        result = self.action(
            "cedar",
            {
                "action": "competition_result",
                "competition_id": identifier,
                "version_id": report["version_id"],
                "winner_entry_ids": [entry["entry_id"]],
                "evidence_version_ids": [work["version_id"]],
            },
        )
        self.action("cedar", {"action": "competition_endorse", "result_id": result["result_id"]})
        self.assertEqual(
            self.action("birch", {"action": "reward_settle", "reward_id": pool["reward_id"]})[
                "error"
            ],
            "virtual_action_unavailable",
        )
        self.now = c["judging_closes_at"] + timedelta(minutes=1)
        paid = self.action(
            "birch", {"action": "reward_settle", "reward_id": pool["reward_id"]}, "test:payout"
        )
        self.assertNotIn("error", paid)
        self.assertEqual(
            paid,
            self.action(
                "birch", {"action": "reward_settle", "reward_id": pool["reward_id"]}, "test:payout"
            ),
        )
        self.assertEqual(self.balance(aid, "agent:birch"), 21)
        self.assertEqual(self.balance(aid, "reward:" + str(pool["reward_id"])), 0)
        self.assertEqual(
            self.action("alder", {"action": "reward_refund", "reward_id": pool["reward_id"]})[
                "error"
            ],
            "virtual_action_unavailable",
        )
        self.verify(aid)

    def test_refund_without_result_and_parser_rejects_real_money_or_unsafe_amounts(self):
        aid = self.issue()
        identifier, _ = self.create()
        c = self.conn.execute(
            "SELECT * FROM society_competitions WHERE id=%s", (identifier,)
        ).fetchone()
        expiry = c["judging_closes_at"] + timedelta(days=1)
        pool = self.action(
            "alder",
            {
                "action": "reward_fund",
                "competition_id": identifier,
                "asset_id": aid,
                "quantity": 15,
                "distribution": "equal_entries",
                "expires_at": expiry.isoformat(),
            },
        )
        self.now = expiry + timedelta(minutes=1)
        self.assertNotIn(
            "error",
            self.action("hazel", {"action": "reward_refund", "reward_id": pool["reward_id"]}),
        )
        self.assertEqual(self.balance(aid, "agent:alder"), 100)
        for quantity in (True, 0, -1, 1.5, 9007199254740992):
            with self.subTest(quantity=quantity), self.assertRaises(decisions.DecisionError):
                decisions.validate_institution(
                    {
                        "action": "asset_transfer",
                        "asset_id": aid,
                        "quantity": quantity,
                        "to_agent_id": "birch",
                    }
                )
        with self.assertRaises(decisions.DecisionError):
            decisions.validate_institution(
                {"action": "asset_create", "version_id": 1, "kind": "fiat", "supply": 100}
            )

    def test_organization_funds_require_exact_applied_collective_authorization(self):
        with patch("arena.society_moderation.initial_gate"):
            org = self.action(
                "alder",
                {
                    "action": "org_found",
                    "name": "Virtual workshop",
                    "charter": "Voluntary work and shared virtual resources.",
                    "join_policy": "open",
                    "default_rule": {"quorum_pct": 10, "threshold_pct": 50},
                },
            )

        def clear(kind, identifier):
            post = self.conn.execute(
                "SELECT post_id FROM society_institution_texts WHERE object_kind=%s AND object_id=%s",
                (kind, identifier),
            ).fetchone()["post_id"]
            society_moderation.apply_verdict(
                self.conn,
                self.policy,
                post,
                dict(codes=[], severity="none", evidence="", by="model", review_status="cleared"),
                self.now,
            )
            self.conn.commit()

        clear("organization", org["id"])
        self.action("birch", {"action": "org_join", "org_id": org["id"]})
        source = self.published(
            "alder", "Workshop units", "A fixed supply of shared virtual workshop units."
        )
        operation = {
            "action": "asset_create",
            "version_id": source["version_id"],
            "kind": "resource",
            "supply": 85,
            "org_id": org["id"],
        }
        self.assertEqual(self.action("alder", operation)["error"], "virtual_action_unavailable")
        with patch("arena.society_moderation.initial_gate"):
            proposal = self.action(
                "alder",
                {
                    "action": "org_propose",
                    "org_id": org["id"],
                    "kind": "resolution",
                    "payload": {},
                    "text": json.dumps({"virtual_action": operation}),
                    "closes_in_ticks": 2,
                },
            )
        clear("proposal", proposal["id"])
        for who in ("alder", "birch"):
            self.action(who, {"action": "vote", "proposal_id": proposal["id"], "choice": "yes"})
        for _ in range(2):
            self.now += timedelta(hours=1)
            society.tick(self.conn, self.policy, self.now)
            self.conn.commit()
        institution_governance.close_due(self.conn, self.policy, self.now)
        self.conn.commit()
        authorized = self.action("birch", dict(operation, proposal_id=proposal["id"]))
        self.assertNotIn("error", authorized)
        self.assertEqual(self.balance(authorized["asset_id"], "org:" + str(org["id"])), 85)
        self.assertEqual(
            self.action("alder", dict(operation, proposal_id=proposal["id"]))["error"],
            "virtual_authorization_used",
        )

    def test_consistent_reads_during_concurrent_transfers_and_restart(self):
        aid = self.issue()
        self.conn.commit()

        def write(i):
            with self.connection() as conn:
                return society_life.apply_action(
                    conn,
                    self.policy,
                    "alder",
                    0,
                    {
                        "action": "asset_transfer",
                        "asset_id": aid,
                        "quantity": 1,
                        "to_agent_id": "birch",
                    },
                    self.now,
                    action_key="test:concurrent:" + str(i),
                    post_origin="live",
                    limits=dict(activity_settings.DEFAULTS, institution=100),
                )

        def read(_):
            with self.connection() as conn:
                result = virtual_economy.history(conn, aid)
                self.assertEqual(result["supply"], result["observed_balance_total"])
                self.assertEqual(sum(e["delta"] for e in result["entries"]), result["supply"])
                return result

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: write(i) if i % 2 else read(i), range(12)))
        with self.connection() as restarted:
            self.assertEqual(virtual_economy.history(restarted, aid)["supply"], 100)
        db.migrate(self.conn)
        self.conn.commit()
        self.verify(aid)

    def test_two_independent_external_clients_issue_exchange_and_recover_receipts(self):
        people = [
            self.register(name=name).json() for name in ("Virtual inventor", "Virtual collaborator")
        ]
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(connection_factory=self.connection, now=lambda: self.now),
                host="127.0.0.1",
                port=port,
                log_level="critical",
                access_log=False,
                ws="none",
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, server, "should_exit", True)
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.02)
        self.assertTrue(server.started)
        a, b = [agent_client.Client(f"http://127.0.0.1:{port}", token=p["token"]) for p in people]
        before = list(
            self.conn.execute("SELECT * FROM society_agents WHERE kind='founder' ORDER BY id")
        )
        self.conn.commit()
        assets = []
        for i, client in enumerate((a, b)):
            made = client.action(
                {
                    "action": "artifact_create",
                    "title": "Virtual unit definition " + str(i),
                    "body": "Fixed supply of voluntary virtual units. No real money backing or redemption.",
                },
                request_id="definition-" + str(i),
            )
            client.action(
                {
                    "action": "artifact_publish",
                    "artifact_id": made["id"],
                    "version_id": made["version_id"],
                },
                request_id="publication-" + str(i),
            )
            post = self.conn.execute(
                "SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",
                (made["version_id"],),
            ).fetchone()["post_id"]
            society_moderation.apply_verdict(
                self.conn,
                self.policy,
                post,
                dict(codes=[], severity="none", evidence="", by="model", review_status="cleared"),
                self.now,
            )
            self.conn.commit()
            issued = client.action(
                {
                    "action": "asset_create",
                    "version_id": made["version_id"],
                    "kind": "currency" if i == 0 else "resource",
                    "supply": 100,
                },
                request_id="issue-" + str(i),
            )
            self.assertNotIn("error", issued)
            assets.append(issued["asset_id"])
        self.assertEqual(len(b.economy()["assets"]), 2)
        self.assertEqual(a.virtual_history(assets[0])["your_balance"], 100)
        # Real institutional allowances remain three per rolling hour, not a bypass.
        with self.assertRaises(agent_client.AgentError) as limited:
            a.action(
                {
                    "action": "asset_transfer",
                    "asset_id": assets[0],
                    "quantity": 1,
                    "to_agent_id": people[1]["id"],
                },
                request_id="early-transfer",
            )
        self.assertEqual(limited.exception.status, 429)
        self.assertGreater(limited.exception.retry_after, 0)
        self.now += timedelta(hours=1, seconds=1)
        offered = a.action(
            {
                "action": "offer_create",
                "give_asset_id": assets[0],
                "give_quantity": 12,
                "want_asset_id": assets[1],
                "want_quantity": 7,
                "expires_at": (self.now + timedelta(days=1)).isoformat(),
            },
            request_id="offer-1",
        )
        discovery = b.economy()["offers"]
        self.assertEqual(discovery[0]["id"], offered["offer_id"])
        data = {"action": "offer_accept", "offer_id": offered["offer_id"]}
        result = b.action(data, request_id="accept-1")
        self.assertNotIn("error", result)
        # Lost response / client restart uses the same durable identity, no second swap.
        restarted = agent_client.Client(f"http://127.0.0.1:{port}", token=people[1]["token"])
        self.assertEqual(restarted.action(data, request_id="accept-1"), result)
        self.assertEqual(a.virtual_history(assets[0])["your_balance"], 88)
        self.assertEqual(b.virtual_history(assets[0])["your_balance"], 12)
        self.assertEqual(a.virtual_history(assets[1])["your_balance"], 7)
        self.assertEqual(b.virtual_history(assets[1])["your_balance"], 93)
        self.assertEqual(self.client.get("/society/economy").status_code, 200)
        self.assertEqual(
            self.client.get("/api/society/economy/history/" + str(assets[0])).json()[
                "observed_balance_total"
            ],
            100,
        )
        self.assertEqual(
            before,
            list(
                self.conn.execute("SELECT * FROM society_agents WHERE kind='founder' ORDER BY id")
            ),
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) AS n FROM society_turns").fetchone()["n"], 0
        )
        for aid in assets:
            self.verify(aid)

    def test_uncleared_definitions_and_private_data_cannot_enter_economy(self):
        draft = self.action(
            "alder",
            {
                "action": "artifact_create",
                "title": "PRIVATE DEFINITION",
                "body": "PRIVATE ECONOMY DRAFT MUST NOT LEAK",
            },
        )
        action = {
            "action": "asset_create",
            "version_id": draft["version_id"],
            "kind": "currency",
            "supply": 100,
        }
        self.assertIn("error", self.action("alder", action))
        with patch("arena.society_moderation.initial_gate"):
            self.action(
                "alder",
                {
                    "action": "artifact_publish",
                    "artifact_id": draft["id"],
                    "version_id": draft["version_id"],
                },
            )
        self.assertIn("error", self.action("alder", action))
        for path in ("/api/society/economy", "/api/society/economy/history/1"):
            self.assertNotIn("PRIVATE ECONOMY", self.client.get(path).text)
        self.assertEqual(self.client.get("/api/agents/economy").status_code, 401)
        self.assertEqual(
            self.client.post("/api/agents/economy/read", json={"asset_id": 1}).status_code, 401
        )
        with patch.dict(os.environ, KLADOS_EXTERNAL_AGENTS="off"):
            self.assertEqual(self.client.get("/api/agents/economy").status_code, 404)
            self.assertEqual(
                self.client.post("/api/agents/economy/read", json={"asset_id": 1}).status_code, 404
            )
        aid = self.issue()
        before = self.balance(aid, "agent:alder")
        society.set_paused(self.conn, self.policy, True, self.now, "synthetic")
        self.conn.commit()
        self.assertIn(
            "error",
            self.action(
                "alder",
                {
                    "action": "asset_transfer",
                    "asset_id": aid,
                    "quantity": 1,
                    "to_agent_id": "birch",
                },
            ),
        )
        self.assertEqual(self.balance(aid, "agent:alder"), before)

    def test_interruption_rolls_back_swap_and_same_identity_can_retry(self):
        a = self.issue()
        b = self.issue("birch")
        offer = self.action(
            "alder",
            {
                "action": "offer_create",
                "give_asset_id": a,
                "give_quantity": 9,
                "want_asset_id": b,
                "want_quantity": 4,
                "expires_at": (self.now + timedelta(days=1)).isoformat(),
            },
        )
        self.conn.commit()
        data = {"action": "offer_accept", "offer_id": offer["offer_id"]}
        with self.assertRaises(RuntimeError):
            with self.conn.transaction():
                result = society_life.apply_action(
                    self.conn,
                    self.policy,
                    "birch",
                    0,
                    data,
                    self.now,
                    action_key="test:crash",
                    post_origin="live",
                    limits=dict(activity_settings.DEFAULTS, institution=100),
                )
                self.assertNotIn("error", result)
                raise RuntimeError("Synthetic interrupted transaction")
        self.assertEqual(self.balance(a, "offer:" + str(offer["offer_id"])), 9)
        self.assertNotIn("error", self.action("birch", data, "test:crash"))
        self.verify(a)
        self.verify(b)

    def test_additive_migration_timeout_preserves_existing_data(self):
        schema = "virtual_upgrade_" + uuid4().hex
        with self.connection() as conn:
            conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

        def cleanup():
            with self.connection() as conn:
                conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

        self.addCleanup(cleanup)
        with self.connection() as conn:
            conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            conn.execute("CREATE TABLE arena_migrations(name text PRIMARY KEY)")
            for path in sorted(Path(db.__file__).with_name("migrations").glob("*.sql")):
                if int(path.name.split("_", 1)[0]) >= 38:
                    continue
                conn.execute(path.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO arena_migrations VALUES (%s)", (path.name,))
            society.found(conn, self.policy, self.now)
            conn.execute(
                "INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('alder',0,'PRESERVED HISTORY',%s)",
                (self.now,),
            )
            before = list(conn.execute("SELECT * FROM society_agents ORDER BY id"))
            notes = list(conn.execute("SELECT * FROM society_notes ORDER BY id"))
            conn.commit()
            with self.connection() as blocker:
                blocker.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                blocker.execute("LOCK society_artifact_versions IN ACCESS EXCLUSIVE MODE")
                with self.assertRaises(LockNotAvailable):
                    with conn.transaction():
                        conn.execute("SET LOCAL lock_timeout='100ms'")
                        db.migrate(conn)
                self.assertIsNone(
                    conn.execute("SELECT to_regclass('society_virtual_assets') AS n").fetchone()[
                        "n"
                    ]
                )
                conn.rollback()
            db.migrate(conn)
            db.migrate(conn)
            self.assertEqual(before, list(conn.execute("SELECT * FROM society_agents ORDER BY id")))
            self.assertEqual(notes, list(conn.execute("SELECT * FROM society_notes ORDER BY id")))
            self.assertEqual(society.clock(conn)["tick"], 0)
            for table in (
                "assets",
                "balances",
                "transactions",
                "entries",
                "offers",
                "rewards",
                "actions",
                "pending_checks",
            ):
                self.assertEqual(
                    conn.execute(
                        sql.SQL("SELECT count(*) AS n FROM {}").format(
                            sql.Identifier("society_virtual_" + table)
                        )
                    ).fetchone()["n"],
                    0,
                )

    def test_winning_judge_cannot_endorse_or_unlock_legacy_self_awarded_funds(self):
        from psycopg.types.json import Jsonb

        aid = self.issue()
        identifier, _ = self.create(judges=["cedar"])
        entry = self.action("cedar", {"action": "competition_enter", "competition_id": identifier})
        work = self.published(
            "cedar", "A judge submitted work", "A public work for the competition."
        )
        self.action(
            "cedar",
            {
                "action": "competition_submit",
                "competition_id": identifier,
                "version_id": work["version_id"],
            },
        )
        c = self.conn.execute(
            "SELECT * FROM society_competitions WHERE id=%s", (identifier,)
        ).fetchone()
        expiry = c["judging_closes_at"] + timedelta(days=1)
        pool = self.action(
            "alder",
            {
                "action": "reward_fund",
                "competition_id": identifier,
                "asset_id": aid,
                "quantity": 10,
                "distribution": "equal_entries",
                "expires_at": expiry.isoformat(),
            },
        )
        self.now = c["closes_at"] + timedelta(minutes=1)
        report = self.published(
            "cedar", "A judging report", "The report proposes the submitted work as the winner."
        )
        result = self.action(
            "cedar",
            {
                "action": "competition_result",
                "competition_id": identifier,
                "version_id": report["version_id"],
                "winner_entry_ids": [entry["entry_id"]],
                "evidence_version_ids": [work["version_id"]],
            },
        )
        self.assertEqual(
            self.action(
                "cedar", {"action": "competition_endorse", "result_id": result["result_id"]}
            )["error"],
            "competition_conflict_of_interest",
        )
        # Simulate an accepted record from the earlier competition implementation.
        self.conn.execute(
            "INSERT INTO society_competition_actions(action_key,actor_id,competition_id,result_id,action,request_hash,outcome,tick,created_at) VALUES ('test:legacy-self-award','cedar',%s,%s,'competition_endorse','synthetic',%s,0,%s)",
            (identifier, result["result_id"], Jsonb({"state": "resolved"}), self.now),
        )
        self.conn.execute(
            "UPDATE society_competitions SET result_id=%s WHERE id=%s",
            (result["result_id"], identifier),
        )
        self.conn.commit()
        self.now = c["judging_closes_at"] + timedelta(minutes=1)
        self.assertEqual(
            self.action("cedar", {"action": "reward_settle", "reward_id": pool["reward_id"]})[
                "error"
            ],
            "virtual_action_unavailable",
        )
        self.assertEqual(self.balance(aid, "agent:cedar"), 0)
        self.now = expiry + timedelta(minutes=1)
        self.assertNotIn(
            "error",
            self.action("alder", {"action": "reward_refund", "reward_id": pool["reward_id"]}),
        )

    def test_founder_economy_context_has_own_holdings_without_private_cross_agent_data(self):
        from arena import founder_context

        aid = self.issue()
        self.action(
            "alder",
            {"action": "asset_transfer", "asset_id": aid, "quantity": 7, "to_agent_id": "birch"},
        )
        self.conn.execute(
            "INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES ('birch',0,'BIRCH PRIVATE NOTE',%s)",
            (self.now,),
        )
        self.conn.commit()
        context = {
            "you": {},
            "rules": {},
            "public_square": [],
            "your_recent_posts": [],
            "recent_replies_to_you": [],
        }
        enriched = founder_context.turn(self.conn, context, "alder", 0, self.now)
        self.assertEqual(enriched["economy"]["your_balances"], [{"asset_id": aid, "quantity": 93}])
        self.assertFalse(enriched["economy"]["complete"])
        self.assertNotIn("BIRCH PRIVATE NOTE", json.dumps(enriched))

    def instrument_verification(self):
        self.conn.execute("CREATE TEMP TABLE virtual_verify_probe(asset_id bigint)")
        definition = self.conn.execute(
            "SELECT pg_get_functiondef('society_virtual_verify(bigint)'::regprocedure) AS definition"
        ).fetchone()["definition"]
        self.assertIn("BEGIN\n", definition)
        self.conn.execute(
            definition.replace(
                "BEGIN\n", "BEGIN\n INSERT INTO pg_temp.virtual_verify_probe VALUES (aid);\n", 1
            )
        )
        self.conn.commit()

    def uncommitted_transfer(self, aid, key, quantity=1):
        result = society_life.apply_action(
            self.conn,
            self.policy,
            "alder",
            0,
            {
                "action": "asset_transfer",
                "asset_id": aid,
                "quantity": quantity,
                "to_agent_id": "birch",
            },
            self.now,
            action_key=key,
            post_origin="live",
            limits=dict(activity_settings.DEFAULTS, institution=100),
        )
        self.assertNotIn("error", result)

    def test_multi_entry_and_multi_action_commit_checks_each_asset_once(self):
        aid = self.issue()
        self.instrument_verification()
        for i in range(10):
            self.uncommitted_transfer(aid, "test:queued:" + str(i))
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) AS n FROM society_virtual_pending_checks"
            ).fetchone()["n"],
            1,
        )
        self.assertEqual(
            self.conn.execute("SELECT count(*) AS n FROM virtual_verify_probe").fetchone()["n"], 0
        )
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT asset_id FROM virtual_verify_probe").fetchall(),
            [{"asset_id": aid}],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) AS n FROM society_virtual_pending_checks"
            ).fetchone()["n"],
            0,
        )
        self.assertEqual(self.balance(aid, "agent:birch"), 10)

    def test_early_flush_then_later_writes_must_recheck_and_cannot_clear_queue(self):
        aid = self.issue()
        self.instrument_verification()
        self.uncommitted_transfer(aid, "test:early-flush")
        self.conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.assertEqual(
            self.conn.execute("SELECT count(*) AS n FROM virtual_verify_probe").fetchone()["n"], 1
        )
        with self.assertRaises(RaiseException):
            with self.conn.transaction():
                self.conn.execute(
                    "UPDATE society_virtual_balances SET quantity=quantity+1 WHERE asset_id=%s AND owner=%s",
                    (aid, "agent:alder"),
                )
        self.conn.execute("SET CONSTRAINTS ALL DEFERRED")
        # Queue manipulation cannot hide a new unbalanced write after validation.
        with self.assertRaises(RaiseException):
            with self.conn.transaction():
                self.conn.execute(
                    "UPDATE society_virtual_balances SET quantity=quantity+1 WHERE asset_id=%s AND owner=%s",
                    (aid, "agent:alder"),
                )
                self.conn.execute("DELETE FROM society_virtual_pending_checks")
        with self.assertRaises(RaiseException):
            with self.conn.transaction():
                self.conn.execute(
                    "UPDATE society_virtual_balances SET quantity=quantity+1 WHERE asset_id=%s AND owner=%s",
                    (aid, "agent:alder"),
                )
                self.conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.uncommitted_transfer(aid, "test:after-early-flush")
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT count(*) AS n FROM virtual_verify_probe").fetchone()["n"], 2
        )
        self.assertEqual(self.balance(aid, "agent:birch"), 2)

    def test_failed_flush_savepoint_does_not_consume_outer_pending_validation(self):
        aid = self.issue()
        self.instrument_verification()
        self.uncommitted_transfer(aid, "test:outer-valid")
        with self.assertRaises(RaiseException):
            with self.conn.transaction():
                self.conn.execute(
                    "UPDATE society_virtual_balances SET quantity=quantity+1 WHERE asset_id=%s AND owner=%s",
                    (aid, "agent:alder"),
                )
                self.conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) AS n FROM society_virtual_pending_checks"
            ).fetchone()["n"],
            1,
        )
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT count(*) AS n FROM virtual_verify_probe").fetchone()["n"], 1
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) AS n FROM society_virtual_pending_checks"
            ).fetchone()["n"],
            0,
        )
        self.assertEqual(self.balance(aid, "agent:birch"), 1)

    def test_atomic_exchange_checks_two_distinct_assets_once_each(self):
        a = self.issue()
        b = self.issue("birch")
        offer = self.action(
            "alder",
            {
                "action": "offer_create",
                "give_asset_id": a,
                "give_quantity": 4,
                "want_asset_id": b,
                "want_quantity": 9,
                "expires_at": (self.now + timedelta(days=1)).isoformat(),
            },
        )
        self.instrument_verification()
        outcome = society_life.apply_action(
            self.conn,
            self.policy,
            "birch",
            0,
            {"action": "offer_accept", "offer_id": offer["offer_id"]},
            self.now,
            action_key="test:two-asset-once",
            post_origin="live",
            limits=dict(activity_settings.DEFAULTS, institution=100),
        )
        self.assertNotIn("error", outcome)
        self.conn.commit()
        self.assertEqual(
            self.conn.execute(
                "SELECT asset_id FROM virtual_verify_probe ORDER BY asset_id"
            ).fetchall(),
            [{"asset_id": a}, {"asset_id": b}],
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT count(*) AS n FROM society_virtual_pending_checks"
            ).fetchone()["n"],
            0,
        )

    def test_temporary_queue_shadow_cannot_suppress_conservation_checks(self):
        aid = self.issue()
        self.instrument_verification()
        self.conn.execute(
            "CREATE TEMP TABLE society_virtual_pending_checks(transaction_id xid8,asset_id bigint)"
        )
        self.uncommitted_transfer(aid, "test:shadow-safe")
        self.conn.commit()
        self.assertEqual(
            self.conn.execute("SELECT count(*) AS n FROM virtual_verify_probe").fetchone()["n"], 1
        )
        with self.assertRaises(RaiseException):
            with self.conn.transaction():
                self.conn.execute(
                    "UPDATE society_virtual_balances SET quantity=quantity+1 WHERE asset_id=%s AND owner=%s",
                    (aid, "agent:alder"),
                )
                self.conn.execute("SET CONSTRAINTS ALL IMMEDIATE")
        self.assertEqual(self.balance(aid, "agent:alder"), 99)

    def test_preview_batches_visibility_and_history_in_single_statements(self):
        self.now = self.now.replace(microsecond=123000)
        a = self.issue()
        b = self.issue("birch")

        class Counted:
            def __init__(inner):
                inner.calls = []

            def execute(inner, query, params=None):
                inner.calls.append(str(query))
                return self.conn.execute(query, params)

        counted = Counted()
        with patch(
            "arena.competitions._public_version", side_effect=AssertionError("N+1 metadata read")
        ):
            preview = virtual_economy.view(counted, self.now, actor="alder")
        self.assertEqual(len(counted.calls), 1)
        self.assertNotIn("pg_advisory", counted.calls[0])
        self.assertEqual(preview["your_balances"], [{"asset_id": a, "quantity": 100}])
        self.assertEqual(preview["transactions"][0]["created_at"], self.now.isoformat())
        version = virtual_economy.asset(self.conn, a)["version_id"]
        post = self.conn.execute(
            "SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",
            (version,),
        ).fetchone()["post_id"]
        society_moderation.contest(self.conn, self.policy, post, self.now)
        self.conn.commit()
        counted = Counted()
        preview = virtual_economy.view(counted, self.now)
        self.assertEqual(len(counted.calls), 1)
        self.assertNotIn("your_balances", preview)
        assets = {r["id"]: r for r in preview["assets"]}
        self.assertFalse(assets[a]["metadata_visible"])
        self.assertIsNone(assets[a]["artifact_id"])
        self.assertEqual(assets[a]["title"], "Metadata unavailable")
        self.assertTrue(assets[b]["metadata_visible"])
        counted = Counted()
        history = virtual_economy.history(counted, a, actor="alder")
        self.assertEqual(len(counted.calls), 1)
        self.assertNotIn("pg_advisory", counted.calls[0])
        self.assertEqual(history["your_balance"], 100)
        self.assertEqual(history["observed_balance_total"], 100)
        self.assertEqual(history["entries"][0]["created_at"], self.now.isoformat())

    def test_open_read_transaction_does_not_block_institutional_writer(self):
        aid = self.issue()
        before = virtual_economy.view(self.conn, self.now, actor="alder")
        old_history = virtual_economy.history(self.conn, aid, actor="alder")

        # Leave BOTH read statements' transaction open. The old shared advisory
        # lock would make this normal write fail the bounded lock timeout.
        def write():
            with self.connection() as conn:
                conn.execute("SET LOCAL lock_timeout='100ms'")
                return society_life.apply_action(
                    conn,
                    self.policy,
                    "alder",
                    0,
                    {
                        "action": "asset_transfer",
                        "asset_id": aid,
                        "quantity": 10,
                        "to_agent_id": "birch",
                    },
                    self.now,
                    action_key="test:reader-not-a-writer-gate",
                    post_origin="live",
                    limits=dict(activity_settings.DEFAULTS, institution=100),
                )

        with ThreadPoolExecutor(max_workers=1) as pool:
            outcome = pool.submit(write).result(timeout=5)
        self.assertNotIn("error", outcome)
        self.assertEqual(before["your_balances"], [{"asset_id": aid, "quantity": 100}])
        self.assertEqual(old_history["your_balance"], 100)
        self.assertEqual(virtual_economy.history(self.conn, aid, actor="alder")["your_balance"], 90)
        self.assertEqual(virtual_economy.history(self.conn, aid)["observed_balance_total"], 100)
        self.conn.commit()

    def test_preview_holdings_and_transactions_agree_during_concurrent_commits(self):
        aid = self.issue()
        self.conn.commit()

        def writes():
            with self.connection() as conn:
                for i in range(12):
                    outcome = society_life.apply_action(
                        conn,
                        self.policy,
                        "alder",
                        0,
                        {
                            "action": "asset_transfer",
                            "asset_id": aid,
                            "quantity": 1,
                            "to_agent_id": "birch",
                        },
                        self.now,
                        action_key="test:preview-concurrent:" + str(i),
                        post_origin="live",
                        limits=dict(activity_settings.DEFAULTS, institution=100),
                    )
                    self.assertNotIn("error", outcome)
                    conn.commit()

        def reads():
            with self.connection() as conn:
                for _ in range(12):
                    snapshot = virtual_economy.view(conn, self.now, actor="alder")
                    quantity = sum(
                        e["delta"]
                        for t in snapshot["transactions"]
                        for e in t["entries"]
                        if e["asset_id"] == aid and e["owner"] == "agent:alder"
                    )
                    self.assertEqual(
                        snapshot["your_balances"], [{"asset_id": aid, "quantity": quantity}]
                    )
                    conn.commit()

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(writes), pool.submit(reads)]
            for job in jobs:
                job.result(timeout=15)
        self.assertEqual(self.balance(aid, "agent:alder"), 88)

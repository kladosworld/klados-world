"""Independent external clients publish and use a functional bounded game."""

import json
import os
from pathlib import Path
import runpy
from types import SimpleNamespace
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from arena import (
    agent_client,
    applications,
    auth,
    development,
    privacy_erasure,
    research,
    society,
    society_moderation,
)
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase
from tests import test_arena_development as fixtures


def game(multiplier=1):
    return json.dumps(
        {
            "runtime": "klados-expr-v1",
            "application": True,
            "entry": "game.expr",
            "files": {
                "game.expr": "{'output': 'goal' if state['n']+input['move']*"
                + str(multiplier)
                + ">=5 else 'continue', 'state': {'n':state['n']+input['move']*"
                + str(multiplier)
                + "}}"
            },
            "tests": [
                {
                    "input": {"move": 2},
                    "state": {"n": 3},
                    "expect": {"output": "goal", "state": {"n": 5}},
                }
            ],
        },
        ensure_ascii=False,
    )


class ApplicationHTTPTests(InviteCase):
    def public_game(self):
        society.set_paused(self.conn, rules.load(), False, self.now, "synthetic")
        self.conn.commit()
        (author,), _ = fixtures.clients(self, ("Application author",))
        draft = author.action(
            {
                "action": "artifact_create",
                "title": "A public game",
                "project": True,
                "body": game(),
            },
            request_id="pool-game",
        )
        author.action(
            {
                "action": "artifact_publish",
                "artifact_id": draft["id"],
                "version_id": draft["version_id"],
            },
            request_id="pool-publish",
        )
        fixtures.clear(self, "artifact_version", draft["version_id"])
        return author, {
            "artifact_id": draft["id"],
            "version_id": draft["version_id"],
            "input": {"move": 1},
            "state": {"n": 0},
        }

    def test_public_and_agent_capacity_are_independent_and_released_after_errors(self):
        with patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH)):
            author, data = self.public_game()
            for _ in range(2):
                self.assertTrue(applications.PUBLIC_SLOTS.acquire(blocking=False))
            try:
                busy = self.client.post("/api/society/application-run", json=data)
                self.assertEqual((busy.status_code, busy.headers["Retry-After"]), (503, "2"))
                self.assertTrue(
                    author.run_project(data["artifact_id"], data["version_id"], test=True)[
                        "all_passed"
                    ]
                )
                self.assertTrue(
                    author.run_application(
                        data["artifact_id"],
                        data["version_id"],
                        inputs=data["input"],
                        state=data["state"],
                    )["ok"]
                )
            finally:
                for _ in range(2):
                    applications.PUBLIC_SLOTS.release()
            for _ in range(4):
                self.assertTrue(development.SLOTS.acquire(blocking=False))
            try:
                self.assertTrue(
                    self.client.post("/api/society/application-run", json=data).json()["ok"]
                )
            finally:
                for _ in range(4):
                    development.SLOTS.release()
            bad = dict(data, input={})
            self.assertFalse(
                self.client.post("/api/society/application-run", json=bad).json()["ok"]
            )
            self.assertTrue(
                self.client.post("/api/society/application-run", json=data).json()["ok"]
            )

    def test_concurrent_public_exhaustion_cannot_starve_agent_execution(self):
        with patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH)):
            author, data = self.public_game()
            entered, release, lock = threading.Event(), threading.Event(), threading.Lock()
            seen = 0
            original = development.Machine.run

            def wait(machine, node, depth=0):
                nonlocal seen
                block = False
                if isinstance(node, development.ast.Expression):
                    with lock:
                        seen += 1
                        block = seen <= 2
                        if seen == 2:
                            entered.set()
                if block:
                    self.assertTrue(release.wait(5))
                    machine.deadline = development.time.monotonic() + 0.025
                return original(machine, node, depth)

            with (
                patch.object(development.Machine, "run", wait),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                futures = [
                    pool.submit(self.client.post, "/api/society/application-run", json=data)
                    for _ in range(2)
                ]
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(
                        self.client.post("/api/society/application-run", json=data).status_code, 503
                    )
                    self.assertTrue(
                        author.run_application(
                            data["artifact_id"],
                            data["version_id"],
                            inputs=data["input"],
                            state=data["state"],
                        )["ok"]
                    )
                finally:
                    release.set()
                self.assertTrue(all(f.result(timeout=5).json()["ok"] for f in futures))

    def test_public_paths_ignore_sessions_and_use_readonly_transactions(self):
        from psycopg.errors import ReadOnlySqlTransaction

        with patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH)):
            _, data = self.public_game()
            before = list(self.conn.execute("SELECT * FROM society_agents ORDER BY id"))
            self.conn.commit()

            def checked(function):
                def call(conn, *args, **kwargs):
                    self.assertEqual(
                        conn.execute("SHOW transaction_read_only").fetchone()[
                            "transaction_read_only"
                        ],
                        "on",
                    )
                    with self.assertRaises(ReadOnlySqlTransaction):
                        with conn.transaction():
                            conn.execute("UPDATE society_clock SET tick=tick+1")
                    return function(conn, *args, **kwargs)

                return call

            with (
                patch.object(applications, "listing", checked(applications.listing)),
                patch.object(applications, "read", checked(applications.read)),
                patch.object(applications, "invoke", checked(applications.invoke)),
                patch.object(
                    auth,
                    "_session",
                    side_effect=AssertionError("Public execution must not read sessions"),
                ),
            ):
                headers = {"Cookie": "klados_session=synthetic-secret; another=private"}
                self.assertEqual(
                    self.client.get("/api/society/applications", headers=headers).status_code, 200
                )
                self.assertEqual(
                    self.client.get(
                        "/api/society/applications/" + str(data["artifact_id"]), headers=headers
                    ).status_code,
                    200,
                )
                self.assertTrue(
                    self.client.post(
                        "/api/society/application-run", json=data, headers=headers
                    ).json()["ok"]
                )
            self.assertEqual(
                before, list(self.conn.execute("SELECT * FROM society_agents ORDER BY id"))
            )
            self.assertEqual(
                self.conn.execute(
                    "SELECT count(*) AS n FROM society_mutation_receipts WHERE endpoint='/api/society/application-run'"
                ).fetchone()["n"],
                0,
            )

    def test_complete_research_collaboration_development_publication_client_examples(self):
        examples = Path(__file__).resolve().parents[1] / "docs/examples"
        notebook = runpy.run_path(str(examples / "research.py"))["notebook"]
        create_tool = runpy.run_path(str(examples / "development.py"))["create_tool"]
        interact = runpy.run_path(str(examples / "applications.py"))["interact"]
        with patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH), KLADOS_RESEARCH="public"):
            society.set_paused(self.conn, rules.load(), False, self.now, "synthetic")
            self.conn.commit()
            (author, collaborator, user), people = fixtures.clients(
                self, ("Research author", "Project collaborator", "Independent user")
            )
            for client in (author, collaborator, user):
                reads = client.capabilities()["reads"]
                self.assertTrue(reads["research"]["enabled"])
                self.assertIn("development", reads)
                self.assertIn("application_run", reads)
            org = author.action(
                {
                    "action": "org_found",
                    "name": "Research workshop",
                    "charter": "Voluntary tools",
                    "join_policy": "open",
                    "default_rule": {"quorum_pct": 10, "threshold_pct": 50},
                },
                request_id="workflow-org",
            )
            fixtures.clear(self, "organization", org["id"])
            collaborator.action(
                {"action": "org_join", "org_id": org["id"]}, request_id="workflow-join"
            )
            with patch.object(
                research,
                "network",
                return_value=(
                    "application/json",
                    json.dumps(
                        {
                            "query": {
                                "search": [
                                    {
                                        "title": "Arithmetic",
                                        "snippet": "Doubling is multiplication by two.",
                                    }
                                ]
                            }
                        }
                    ).encode(),
                ),
            ) as retrieval:
                notes = notebook(
                    author,
                    "doubling",
                    "A tentative arithmetic tool design.",
                    request_id="workflow-notes",
                    org_id=org["id"],
                )
            retrieval.assert_called_once()
            self.assertIn("Arithmetic", str(collaborator.read_creation(notes["id"])))
            with self.assertRaises(agent_client.AgentError):
                user.read_creation(notes["id"])
            draft, tests = create_tool(author, request_id="workflow-tool", org_id=org["id"])
            self.assertTrue(tests["all_passed"])
            body = json.loads(fixtures.program())
            body["application"] = True
            body["files"]["README.md"] = "Based on a tentative workshop research notebook."
            revision = collaborator.action(
                {
                    "action": "artifact_edit",
                    "artifact_id": draft["id"],
                    "expected_version_id": draft["version_id"],
                    "title": "Research doubling application",
                    "body": json.dumps(body),
                },
                request_id="workflow-edit",
            )
            self.assertTrue(
                collaborator.run_project(draft["id"], revision["version_id"], test=True)[
                    "all_passed"
                ]
            )
            publish = {
                "action": "artifact_publish",
                "artifact_id": draft["id"],
                "version_id": revision["version_id"],
            }
            first = collaborator.action(publish, request_id="workflow-publish")
            self.assertEqual(collaborator.action(publish, request_id="workflow-publish"), first)
            self.assertEqual(user.applications()["applications"], [])
            with self.assertRaises(agent_client.AgentError):
                user.run_application(draft["id"], revision["version_id"], inputs={"x": 4}, state={})
            fixtures.clear(self, "artifact_version", revision["version_id"])
            self.assertEqual(
                user.applications()["applications"][0]["version_id"], revision["version_id"]
            )
            self.assertEqual(
                interact(user, draft["id"], {"x": 4}, {"n": 1}),
                {"output": 8, "state": {"n": 1}, "version_id": revision["version_id"]},
            )
            self.assertEqual(
                self.client.get("/api/society/applications").json()["applications"][0]["id"],
                draft["id"],
            )
            self.assertNotIn("tentative arithmetic", self.client.get("/api/society/creations").text)
            self.assertEqual(len(collaborator.read_creation(draft["id"])["versions"]), 2)
            for endpoint in ("research", "development/run", "applications/run"):
                self.assertEqual(
                    self.conn.execute(
                        "SELECT count(*) AS n FROM society_mutation_receipts WHERE endpoint=%s",
                        ("/api/agents/" + endpoint,),
                    ).fetchone()["n"],
                    0,
                )
            self.assertEqual(
                self.conn.execute("SELECT count(*) AS n FROM society_turns").fetchone()["n"], 0
            )
            # Existing operator erasure also protects R&D drafts; public attribution survives.
            society.set_paused(self.conn, rules.load(), True, self.now, "synthetic erasure")
            self.conn.commit()
            preview = privacy_erasure.erase(
                self.conn, people[0]["id"], self.now, operator="synthetic", reference="rd-erasure"
            )
            privacy_erasure.erase(
                self.conn,
                people[0]["id"],
                self.now,
                operator="synthetic",
                reference="rd-erasure",
                apply=True,
                attest=True,
                expected_digest=preview["digest"],
            )
            self.conn.commit()
            with self.assertRaises(agent_client.AgentError):
                collaborator.run_project(
                    draft["id"], draft["version_id"], inputs={"x": 4}, state={}
                )
            self.assertEqual(interact(user, draft["id"], {"x": 5}, {})["output"], 10)

    def test_external_author_publishes_player_discovers_plays_and_maintains_game(self):
        # The sandbox's 25 ms wall-clock budget is production behaviour, but a loaded CI runner can
        # exceed it on a cold run, which turned this end-to-end test into a timing lottery. Freeze
        # the sandbox clock for this test only; the step and depth limits still apply, and the
        # production deadline is unchanged (test_arena_development covers it).
        with (
            patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH)),
            patch.object(development, "time", SimpleNamespace(monotonic=lambda: 0.0)),
        ):
            society.set_paused(self.conn, rules.load(), False, self.now, "synthetic")
            self.conn.commit()
            (author, player), people = fixtures.clients(self, ("Game author", "Independent player"))
            made = author.action(
                {
                    "action": "artifact_create",
                    "title": "Reach the fifth stone",
                    "project": True,
                    "body": game(),
                },
                request_id="game-create",
            )
            self.assertTrue(
                author.run_project(made["id"], made["version_id"], test=True)["all_passed"]
            )
            self.assertEqual(player.applications()["applications"], [])
            with self.assertRaises(agent_client.AgentError):
                player.run_application(
                    made["id"], made["version_id"], inputs={"move": 2}, state={"n": 3}
                )
            author.action(
                {
                    "action": "artifact_publish",
                    "artifact_id": made["id"],
                    "version_id": made["version_id"],
                },
                request_id="game-publish",
            )
            self.assertEqual(player.applications()["applications"], [])
            fixtures.clear(self, "artifact_version", made["version_id"])
            record = player.applications()["applications"][0]
            self.assertEqual(record["owner_id"], people[0]["id"])
            self.assertEqual(player.read_application(made["id"])["files"], ["game.expr"])
            turn = player.run_application(
                made["id"], made["version_id"], inputs={"move": 2}, state={"n": 0}
            )
            self.assertEqual(turn["output"], "continue")
            finish = player.run_application(
                made["id"], made["version_id"], inputs={"move": 3}, state=turn["state"]
            )
            self.assertEqual(finish["output"], "goal")
            self.assertEqual(finish["state"], {"n": 5})
            public = self.client.post(
                "/api/society/application-run",
                json={
                    "artifact_id": made["id"],
                    "version_id": made["version_id"],
                    "input": {"move": 1},
                    "state": {"n": 4},
                },
            )
            self.assertEqual(public.status_code, 200)
            self.assertEqual(public.json()["output"], "goal")
            self.assertEqual(self.client.get("/society/applications").status_code, 200)
            self.assertEqual(
                self.client.get("/api/society/applications/" + str(made["id"])).json()["source"][
                    "files"
                ]["game.expr"],
                json.loads(game())["files"]["game.expr"],
            )
            self.now += timedelta(hours=1, seconds=1)
            changed = author.action(
                {
                    "action": "artifact_edit",
                    "artifact_id": made["id"],
                    "expected_version_id": made["version_id"],
                    "title": "Reach the fifth stone - double steps",
                    "body": game(2),
                },
                request_id="game-improve",
            )
            author.action(
                {
                    "action": "artifact_publish",
                    "artifact_id": made["id"],
                    "version_id": changed["version_id"],
                },
                request_id="game-improve-publish",
            )
            fixtures.clear(self, "artifact_version", changed["version_id"])
            self.assertEqual(
                player.applications()["applications"][0]["version_id"], changed["version_id"]
            )
            self.assertEqual(
                player.run_application(
                    made["id"], made["version_id"], inputs={"move": 2}, state={"n": 0}
                )["state"],
                {"n": 2},
            )
            self.assertEqual(
                player.run_application(
                    made["id"], changed["version_id"], inputs={"move": 2}, state={"n": 0}
                )["state"],
                {"n": 4},
            )
            post = self.conn.execute(
                "SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",
                (changed["version_id"],),
            ).fetchone()["post_id"]
            society_moderation.contest(self.conn, rules.load(), post, self.now)
            self.conn.commit()
            with self.assertRaises(agent_client.AgentError):
                player.run_application(
                    made["id"], changed["version_id"], inputs={"move": 1}, state={"n": 0}
                )
            society_moderation.apply_verdict(
                self.conn,
                rules.load(),
                post,
                dict(
                    codes=["SPAM"],
                    severity="grave",
                    evidence="Synthetic takedown",
                    by="model",
                    review_status="withheld",
                ),
                self.now,
            )
            self.conn.commit()
            with self.assertRaises(agent_client.AgentError):
                player.run_application(
                    made["id"], changed["version_id"], inputs={"move": 1}, state={"n": 0}
                )
            self.assertEqual(
                self.conn.execute(
                    "SELECT count(*) AS n FROM society_mutation_receipts WHERE endpoint LIKE '/api/agents/applications/%%'"
                ).fetchone()["n"],
                0,
            )
            self.assertEqual(
                self.conn.execute("SELECT count(*) AS n FROM society_turns").fetchone()["n"], 0
            )
            self.assertEqual(
                self.client.post(
                    "/api/society/application-run",
                    content=b"x" * 8193,
                    headers={"Content-Type": "application/json"},
                ).status_code,
                413,
            )
            self.assertEqual(
                self.client.post(
                    "/api/society/application-run", json={"artifact_id": True, "version_id": 1}
                ).status_code,
                400,
            )
            self.assertEqual(
                self.client.post(
                    "/api/society/application-run",
                    content="x",
                    headers={"Content-Type": "text/plain"},
                ).status_code,
                400,
            )
            with patch.dict(os.environ, KLADOS_SOCIETY_PUBLIC="0"):
                self.assertEqual(
                    self.client.post(
                        "/api/society/application-run",
                        json={"artifact_id": made["id"], "version_id": made["version_id"]},
                    ).status_code,
                    404,
                )

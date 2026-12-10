"""Independent external clients publish and use a functional bounded game."""

import json
import os
from datetime import timedelta
from unittest.mock import patch
from arena import agent_client, society, society_moderation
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
    def test_external_author_publishes_player_discovers_plays_and_maintains_game(self):
        with patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH)):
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

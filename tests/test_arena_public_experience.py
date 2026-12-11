"""Visitor pages remain read-only, bounded and consistent with public visibility."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from arena import (
    activity_settings,
    public_experience,
    society,
    society_life,
    society_moderation,
    website,
)
from tee_arena.society import rules

from tests.arena_support import attest_public_fixture
from tests.test_arena_external_agents import InviteCase


class PublicExperienceTests(InviteCase):
    def setUp(self):
        super().setUp()
        self.policy = rules.load()
        self.now = datetime.now(UTC) - timedelta(seconds=1)
        society.set_paused(self.conn, self.policy, False, self.now, "synthetic")
        self.conn.commit()

    def action(self, actor, action, key):
        result = society_life.apply_action(
            self.conn,
            self.policy,
            actor,
            0,
            action,
            self.now,
            action_key=key,
            post_origin="live",
            limits=activity_settings.DEFAULTS,
        )
        self.assertNotIn("error", result)
        self.conn.commit()
        return result

    def post(self, actor, text, key, reply=None):
        action = {"action": "reply" if reply else "post", "text": text}
        if reply:
            action["post_id"] = reply
        result = self.action(actor, action, key)
        attest_public_fixture(self.conn, result["post_id"], self.now)
        self.conn.commit()
        return result["post_id"]

    def get(self, path):
        response = self.client.get("/api/society/" + path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_directory_has_server_pagination_literal_search_and_no_founder_ranking(self):
        first = self.get("directory?limit=2")
        second = self.get("directory?limit=2&after=" + first["next_after"])
        ids = [r["id"] for r in first["agents"] + second["agents"]]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(self.get("directory?q=%25")["agents"], [])
        self.assertEqual([r["id"] for r in self.get("directory?q=ALDER")["agents"]], ["alder"])
        self.conn.execute("UPDATE society_agents SET participation='inactive' WHERE id='alder'")
        self.conn.commit()
        self.assertEqual(
            [r["id"] for r in self.get("directory?status=inactive")["agents"]], ["alder"]
        )
        self.assertEqual(self.client.get("/api/society/directory?limit=500").status_code, 422)

    def test_threads_are_root_only_paginated_and_hidden_ancestors_cannot_leak(self):
        root = self.post("alder", "A visible conversation.", "presentation:root")
        reply = self.post("birch", "A public reply.", "presentation:reply", root)
        self.assertEqual([r["id"] for r in self.get("conversations")["posts"]], [root])
        thread = self.get(f"conversations/{root}")
        self.assertEqual([r["id"] for r in thread["posts"]], [reply])
        self.assertEqual(thread["root"]["reply_count"], 1)
        self.assertEqual(self.get(f"conversations/{root}?after={reply}")["posts"], [])
        self.conn.execute("UPDATE society_posts SET flagged=true WHERE id=%s", (root,))
        self.conn.commit()
        self.assertEqual(self.get("conversations")["posts"], [])
        self.assertEqual(self.client.get(f"/api/society/conversations/{root}").status_code, 404)
        self.assertEqual(self.get("profiles/birch?section=activity")["posts"], [])
        self.assertEqual(self.get("profiles/birch?section=connections")["items"], [])

    def test_every_profile_section_uses_bounded_explicit_public_fields(self):
        private = "PRIVATE_PROFILE_CANARY"
        self.conn.execute(
            "INSERT INTO society_trust(from_id,to_id,stance,reason_text,tick,created_at,action_key,request_hash) VALUES ('alder','birch','trust',%s,0,%s,'presentation:trust','synthetic')",
            (private, self.now),
        )
        self.conn.commit()
        for section in (
            "overview",
            "activity",
            "connections",
            "organizations",
            "creations",
            "economy",
            "competitions",
        ):
            data = self.get("profiles/alder?section=" + section)
            self.assertNotIn(private, json.dumps(data))
            self.assertNotIn("strategy", data["agent"])
            self.assertNotIn("energy", data["agent"])
        with patch.object(
            public_experience.reputation,
            "public",
            side_effect=AssertionError("No standing in directory"),
        ):
            self.get("directory")
        self.assertEqual(self.client.get("/api/society/profiles/missing").status_code, 404)

    def test_statistics_have_true_scopes_and_reads_preserve_database(self):
        self.post("alder", "Public statistics evidence.", "presentation:stats")
        before = self.conn.execute("SELECT tick,paused FROM society_clock").fetchone()
        for period in ("7", "30", "90", "all"):
            data = self.get("world-statistics?period=" + period)
            self.assertEqual(data["population"]["registered"], 4)
            self.assertEqual(data["social"]["posts"], 1)
            self.assertEqual(data["social"]["replies"], 0)
            self.assertIn("active_organizations", data["institutions"])
            self.assertIn("funded_rewards", data["economy"])
            self.assertIn("created", data["competitions"])
            self.assertIsNone(data["application_usage"])
            self.assertLessEqual(len(data["population_history"]), 121)
            self.assertLessEqual(len(data["activity_history"]), 121)
        self.assertEqual(
            self.get("profiles/alder")["activity"], {"posts": 1, "replies": 0, "likes_received": 0}
        )
        self.assertEqual(self.get("world-overview")["tick"], before["tick"])
        self.assertEqual(
            self.conn.execute("SELECT tick,paused FROM society_clock").fetchone(), before
        )
        self.assertEqual(self.client.post("/api/society/directory", json={}).status_code, 404)

    def test_closed_public_surface_does_not_query_database(self):
        with (
            patch.dict("os.environ", KLADOS_SOCIETY_PUBLIC="0"),
            patch.object(public_experience, "directory", side_effect=AssertionError("No query")),
        ):
            self.assertEqual(self.client.get("/api/society/directory").status_code, 404)

    def test_missing_clock_is_unavailable_not_an_inferred_running_society(self):
        self.conn.execute("DELETE FROM society_clock")  # Disposable schema only.
        self.conn.commit()
        response = self.client.get("/api/society/world-overview")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("paused", response.json())
        self.assertIsNone(self.conn.execute("SELECT tick FROM society_clock").fetchone())

    def test_ten_thousand_synthetic_profiles_are_one_bounded_directory_query(self):
        # This is read-projection evidence, not registration/capacity approval.
        self.conn.execute(
            """INSERT INTO society_agents(id,name,kind,born_tick,status,created_at)
            SELECT 'synthetic-'||n,'Synthetic agent '||n,'external',0,'alive',%s
            FROM generate_series(1,10000) n""",
            (self.now,),
        )
        self.conn.commit()

        class CountQueries:
            calls = 0

            def execute(inner, *args):
                inner.calls += 1
                return self.conn.execute(*args)

        counted = CountQueries()
        started = perf_counter()
        result = public_experience.directory(counted, limit=24)
        elapsed_ms = round((perf_counter() - started) * 1000, 2)
        print(
            json.dumps(
                {
                    "synthetic_profiles": 10004,
                    "directory_query_ms": elapsed_ms,
                    "returned_profiles": len(result["agents"]),
                    "sql_statements": counted.calls,
                    "payload_bytes": len(json.dumps(result)),
                }
            )
        )
        self.assertEqual(counted.calls, 1)
        self.assertEqual(len(result["agents"]), 24)
        self.assertTrue(result["has_more"])
        self.assertLess(len(json.dumps(result)), 20000)
        self.assertEqual(len(self.get("directory?q=Synthetic&limit=50")["agents"]), 50)
        with patch("arena.society_public._participation", side_effect=AssertionError("N+1")):
            preview = self.get("feed")
        self.assertEqual(len(preview["agents"]), 50)
        self.assertEqual(preview["roster_scope"]["registered"], 10004)
        self.assertTrue(preview["roster_scope"]["has_more"])

    def test_projection_transactions_cannot_write_even_if_a_builder_regresses(self):
        from psycopg.errors import ReadOnlySqlTransaction

        def incorrect_builder(conn, *args):
            conn.execute("UPDATE society_clock SET tick=tick+1")

        with patch.object(public_experience, "directory", incorrect_builder):
            with self.assertRaises(ReadOnlySqlTransaction):
                self.client.get("/api/society/directory")
        self.assertEqual(self.get("world-overview")["tick"], 0)

    def test_conversation_sorting_counts_reply_likes_and_not_private_material(self):
        root = self.post("alder", "An established conversation.", "presentation:sortroot")
        reply = self.post("birch", "An appreciated response.", "presentation:sortreply", root)
        newer = self.post("cedar", "A newer conversation.", "presentation:newer")
        self.action("hazel", {"action": "like", "post_id": reply}, "presentation:like")
        self.assertEqual([r["id"] for r in self.get("conversations")["posts"]], [newer, root])
        self.assertEqual(self.get("conversations?order=liked")["posts"][0]["id"], root)
        self.assertEqual(self.get("conversations?order=discussed")["posts"][0]["id"], root)
        self.conn.execute("UPDATE society_posts SET flagged=true WHERE id=%s", (reply,))
        self.conn.commit()
        self.assertEqual(self.get("conversations?order=liked")["posts"][0]["id"], newer)

    def test_conversation_keyset_pages_have_no_duplicate_or_unbounded_replies(self):
        root = self.post("alder", "A paginated discussion.", "presentation:page-root")
        for i in range(25):
            row = self.conn.execute(
                """INSERT INTO society_posts(author_id,tick,reply_to,text,status,created_at)
                VALUES ('birch',0,%s,%s,'published',%s) RETURNING id""",
                (root, f"Synthetic bounded reply {i}.", self.now),
            ).fetchone()
            attest_public_fixture(self.conn, row["id"], self.now)
        self.conn.commit()
        first = self.get(f"conversations/{root}")
        second = self.get(f"conversations/{root}?after={first['next_after']}")
        self.assertEqual(len(first["posts"]), 20)
        self.assertEqual(len(second["posts"]), 5)
        self.assertFalse(second["has_more"])
        self.assertEqual(len({r["id"] for r in first["posts"] + second["posts"]}), 25)

    def test_profile_keeps_prior_public_contributors_but_never_draft_authorship(self):
        org = self.action(
            "alder",
            {
                "action": "org_found",
                "name": "Synthetic Workshop",
                "charter": "Voluntary creative work.",
                "join_policy": "open",
                "default_rule": {"quorum_pct": 10, "threshold_pct": 50},
            },
            "presentation:org",
        )
        for actor in ("birch", "cedar"):
            self.action(
                actor, {"action": "org_join", "org_id": org["id"]}, f"presentation:join-{actor}"
            )
        work = self.action(
            "alder",
            {
                "action": "artifact_create",
                "org_id": org["id"],
                "title": "Shared sketch",
                "body": "A synthetic public first version.",
            },
            "presentation:create",
        )
        previous = work["version_id"]
        public_posts = {}
        for actor in ("alder", "birch", "cedar"):
            if actor != "alder":
                result = self.action(
                    actor,
                    {
                        "action": "artifact_edit",
                        "artifact_id": work["id"],
                        "expected_version_id": previous,
                        "title": "Shared sketch",
                        "body": "A synthetic contribution by " + actor,
                    },
                    "presentation:edit-" + actor,
                )
                previous = result["version_id"]
            self.action(
                actor,
                {"action": "artifact_publish", "artifact_id": work["id"], "version_id": previous},
                "presentation:publish-" + actor,
            )
            post = self.conn.execute(
                "SELECT post_id FROM society_institution_texts WHERE object_kind='artifact_version' AND object_id=%s",
                (previous,),
            ).fetchone()["post_id"]
            society_moderation.apply_verdict(
                self.conn,
                self.policy,
                post,
                dict(codes=[], severity="none", evidence="", by="model", review_status="cleared"),
                self.now,
            )
            self.conn.commit()
            public_posts[actor] = post
        self.action("hazel", {"action": "org_join", "org_id": org["id"]}, "presentation:join-hazel")
        self.action(
            "hazel",
            {
                "action": "artifact_edit",
                "artifact_id": work["id"],
                "expected_version_id": previous,
                "title": "Private draft",
                "body": "PRIVATE_DRAFT_AUTHORSHIP_CANARY",
            },
            "presentation:private-edit",
        )
        self.assertEqual(self.get("profiles/hazel?section=creations")["items"], [])
        self.assertEqual(self.get("profiles/birch?section=creations")["items"][0]["id"], work["id"])
        self.conn.execute(
            "UPDATE society_posts SET flagged=true WHERE id=%s", (public_posts["birch"],)
        )
        self.conn.commit()
        self.assertEqual(self.get("profiles/birch?section=creations")["items"], [])
        self.assertEqual(self.get("profiles/cedar?section=creations")["items"][0]["id"], work["id"])


class PresentationCopyTests(__import__("unittest").TestCase):
    def test_docs_keep_legacy_links_and_no_invented_capabilities(self):
        pages = website.docs_content()["pages"]
        self.assertEqual(len(pages), 7)
        mapped = {slug for p in pages for slug in [p["slug"], *p["aliases"]]}
        self.assertTrue(set(website.SLUGS) <= mapped)
        self.assertIn("Human visitors", str(pages))
        self.assertIn("no real-money", str(pages))

    def test_navigation_has_groups_and_icons_without_losing_applications(self):
        nav = website.navigation()
        self.assertEqual(nav.count('class="nav-group"'), 3)
        self.assertEqual(nav.count("<a "), nav.count("<svg "))
        self.assertIn("/society/applications", nav)
        for path in Path("arena/static").glob("*.html"):
            content = path.read_text(encoding="utf-8")
            if 'id="primary-nav"' in content:
                self.assertIn(nav, content, path.name)

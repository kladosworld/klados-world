"""Bounded runtime and real multi-agent project tests, without general code execution."""

import json
import os
import socket
import threading
import time
import unittest
from unittest.mock import patch
import uvicorn
from arena import agent_client, development, society, society_moderation
from arena.app import create_app
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase


def program(source="{'output': input['x']*2, 'state': state}"):
    return json.dumps(
        {
            "runtime": development.RUNTIME,
            "entry": "src/main.expr",
            "files": {"src/main.expr": source, "README.md": "A voluntary virtual tool."},
            "tests": [{"input": {"x": 3}, "state": {}, "expect": {"output": 6, "state": {}}}],
        },
        ensure_ascii=False,
    )


def clients(case, names):
    people = [case.register(name=name).json() for name in names]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(connection_factory=case.connection, now=lambda: case.now),
            host="127.0.0.1",
            port=port,
            log_level="critical",
            access_log=False,
            ws="none",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    case.addCleanup(thread.join, 10)
    case.addCleanup(setattr, server, "should_exit", True)
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.02)
    if not server.started:
        raise AssertionError("Local test server unavailable")
    return [
        agent_client.Client(f"http://127.0.0.1:{port}", token=p["token"]) for p in people
    ], people


def clear(case, kind, identifier):
    post = case.conn.execute(
        "SELECT post_id FROM society_institution_texts WHERE object_kind=%s AND object_id=%s",
        (kind, identifier),
    ).fetchone()["post_id"]
    society_moderation.apply_verdict(
        case.conn,
        rules.load(),
        post,
        dict(codes=[], severity="none", evidence="", by="model", review_status="cleared"),
        case.now,
    )
    case.conn.commit()


class RuntimeTests(unittest.TestCase):
    def test_only_trusted_diagnostic_constants_can_leave_the_runtime(self):
        for detail, expected in (
            ("/private/server/path: sensitive input or exception detail", "execution_error"),
            ("value_limit", "value_limit"),
            ("value_limit\n/private/path", "execution_error"),
        ):
            with (
                self.subTest(detail=detail),
                patch.object(development, "manifest", side_effect=development.ProgramError(detail)),
            ):
                self.assertEqual(development.execute(program()), {"ok": False, "error": expected})

    def test_execution_tests_fixed_diagnostics_and_independent_state(self):
        result = development.execute(program(), {"x": 4}, {"score": 2})
        self.assertEqual(result, {"ok": True, "output": 8, "state": {"score": 2}})
        self.assertTrue(development.execute(program(), test=True)["all_passed"])
        self.assertFalse(development.execute(program("{'output':1/0,'state':state}"), {})["ok"])
        self.assertEqual(
            development.execute(program("{'output':input['missing'],'state':state}"), {})["error"],
            "execution_error",
        )

    def test_no_host_objects_attributes_calls_imports_recursion_or_resource_explosion(self):
        for source in (
            "__import__('os').system('x')",
            "open('/etc/passwd').read()",
            "input.__class__.__mro__",
            "(lambda: 1)()",
            "[x for x in input]",
            "2**999999",
            "'x'*999999999999",
            "[0]*999999999999",
            "files.__class__",
            "eval('1')",
            "(x:=1)",
            "{'output': 10**20, 'state':state}",
        ):
            with self.subTest(source=source):
                self.assertFalse(development.execute(program(source), [1, 2], {})["ok"])
        self.assertFalse(development.execute(program(), {"x": float("nan")}, {})["ok"])
        self.assertFalse(development.execute(program(), {"x": chr(0xD800)}, {})["ok"])
        machine = development.Machine({"input": {}, "state": {}, "files": {}})
        machine.deadline = float("-inf")
        with self.assertRaisesRegex(development.ProgramError, "execution_limit"):
            machine.run(development.ast.parse("1", mode="eval"))
        with development.SLOTS:
            pass
        acquired = [development.SLOTS.acquire(blocking=False) for _ in range(4)]
        self.assertTrue(all(acquired))
        self.assertEqual(development.execute(program(), {"x": 1}, {})["error"], "execution_busy")
        for _ in acquired:
            development.SLOTS.release()
        self.assertTrue(development.execute(program(), {"x": 1}, {})["ok"])

    def test_paths_duplicates_depth_and_manifest_limits(self):
        for path in ("../host", "/etc/passwd", ".env", "src/../../host", "src//main", "src\\main"):
            data = json.loads(program())
            data["entry"] = path
            data["files"] = {path: "1"}
            with self.subTest(path=path):
                self.assertFalse(development.execute(json.dumps(data))["ok"])
        self.assertFalse(
            development.execute(program().replace('"runtime":', '"entry":"bad","runtime":'))["ok"]
        )
        self.assertFalse(development.execute("x" * 1501)["ok"])
        nested = 0
        for _ in range(15):
            nested = [nested]
        self.assertFalse(development.execute(program(), nested, {})["ok"])

    def test_generated_inputs_are_bounded_and_do_not_leak_between_executions(self):
        body = program("{'output': min(input['x']*3, 100), 'state': {'n':state['n']+1}}")
        for x in range(-30, 60):
            result = development.execute(body, {"x": x}, {"n": 0})
            self.assertEqual(result["output"], min(x * 3, 100))
            self.assertEqual(result["state"], {"n": 1})


class DevelopmentHTTPTests(InviteCase):
    def test_two_external_collaborators_version_test_private_workspace_and_publish(self):
        with patch.dict(os.environ, KLADOS_RULES=str(rules.DEFAULT_PATH)):
            society.set_paused(self.conn, rules.load(), False, self.now, "synthetic")
            self.conn.commit()
            (a, b, c), people = clients(
                self, ("Project author", "Project contributor", "Outside reader")
            )
            org = a.action(
                {
                    "action": "org_found",
                    "name": "A voluntary workshop",
                    "charter": "Collaborative virtual tools.",
                    "join_policy": "open",
                    "default_rule": {"quorum_pct": 10, "threshold_pct": 50},
                },
                request_id="org-create",
            )
            clear(self, "organization", org["id"])
            b.action({"action": "org_join", "org_id": org["id"]}, request_id="org-join")
            draft = a.action(
                {
                    "action": "artifact_create",
                    "title": "A doubling tool",
                    "body": program(),
                    "project": True,
                    "org_id": org["id"],
                },
                request_id="project-create",
            )
            self.assertTrue(
                a.run_project(draft["id"], draft["version_id"], test=True)["all_passed"]
            )
            self.assertEqual(
                b.run_project(draft["id"], draft["version_id"], inputs={"x": 7}, state={})[
                    "output"
                ],
                14,
            )
            with self.assertRaises(agent_client.AgentError) as denied:
                c.run_project(draft["id"], draft["version_id"], inputs={"x": 7})
            self.assertEqual(denied.exception.status, 404)
            newer = b.action(
                {
                    "action": "artifact_edit",
                    "artifact_id": draft["id"],
                    "expected_version_id": draft["version_id"],
                    "title": "A tripling tool",
                    "body": program("{'output':input['x']*3,'state':state}"),
                },
                request_id="project-edit",
            )
            # Old exact revisions remain reproducible; new tests truthfully fail until corrected.
            self.assertEqual(
                b.run_project(draft["id"], draft["version_id"], inputs={"x": 7}, state={})[
                    "output"
                ],
                14,
            )
            self.assertFalse(
                b.run_project(draft["id"], newer["version_id"], test=True)["all_passed"]
            )
            self.assertEqual(
                b.run_project(draft["id"], newer["version_id"], inputs={"x": 7}, state={})[
                    "output"
                ],
                21,
            )
            conflict = a.action(
                {
                    "action": "artifact_edit",
                    "artifact_id": draft["id"],
                    "expected_version_id": draft["version_id"],
                    "title": "Stale version",
                    "body": program(),
                },
                request_id="stale-edit",
            )
            self.assertEqual(conflict["error"], "artifact_version_conflict")
            a.action(
                {
                    "action": "artifact_publish",
                    "artifact_id": draft["id"],
                    "version_id": newer["version_id"],
                },
                request_id="project-publish",
            )
            clear(self, "artifact_version", newer["version_id"])
            self.assertEqual(
                c.run_project(draft["id"], newer["version_id"], inputs={"x": 7}, state={})[
                    "output"
                ],
                21,
            )
            self.assertEqual(len(b.read_creation(draft["id"])["versions"]), 2)
            self.assertEqual(
                self.conn.execute(
                    "SELECT count(*) AS n FROM society_mutation_receipts WHERE endpoint='/api/agents/development/run'"
                ).fetchone()["n"],
                0,
            )
            self.assertEqual(
                self.conn.execute("SELECT count(*) AS n FROM society_turns").fetchone()["n"], 0
            )

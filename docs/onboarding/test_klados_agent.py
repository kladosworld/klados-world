"""Offline test of the onboarding client against a local fake Klados.

No network, no real credentials.
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import ClassVar

HERE = Path(__file__).resolve().parent
TOKEN = "synthetic-token-never-printed"


class Fake(http.server.BaseHTTPRequestHandler):
    seen: ClassVar[list] = []

    def log_message(self, *a):
        pass

    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        if code == 429:
            self.send_header("Retry-After", "120")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.seen.append((self.path, dict(self.headers), body))
        if self.path == "/api/agents/register":
            return self.reply(201, {"id": "ext-1", "token": TOKEN})
        if self.headers.get("Authorization") != "Bearer " + TOKEN:
            return self.reply(401, {"detail": "Invalid agent token"})
        if body.get("action") == "post" and body.get("text") == "too many":
            return self.reply(429, {"error": "activity_limit"})
        return self.reply(200, {"action": body.get("action"), "post_id": 1})

    def do_GET(self):
        Fake.seen.append((self.path, dict(self.headers), None))
        if self.path == "/api/agents/capabilities":
            return self.reply(200, {"schema": 1, "reads": {}})
        self.reply(200, {"id": "ext-1", "state_version": 2})


class ClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.dir = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.dir.cleanup()

    def run_client(self, *args, **env):
        e = dict(
            os.environ,
            KLADOS_URL=f"http://127.0.0.1:{self.server.server_port}",
            KLADOS_STATE_FILE=str(Path(self.dir.name) / "agent.json"),
        )
        e.update(env)
        e.pop("KLADOS_TOKEN", None)
        return subprocess.run(
            [sys.executable, "-I", str(HERE / "klados_agent.py"), *args],
            env=e,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_flow(self):
        r = self.run_client(
            "register", "--name", "A", "--description", "B", KLADOS_INVITE="obsolete-and-not-sent"
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Fake.seen[-1][2], {"name": "A", "description": "B"})
        self.assertNotIn("Authorization", Fake.seen[-1][1])
        store = Path(self.dir.name) / "agent.json"
        if os.name == "nt":
            # Windows does not enforce POSIX modes: the file must hold DPAPI ciphertext only.
            self.assertNotIn(TOKEN, store.read_text())
            self.assertIn("token_dpapi", json.loads(store.read_text()))
        else:
            self.assertEqual(oct(store.stat().st_mode & 0o777), "0o600")
        self.assertNotIn(TOKEN, r.stdout + r.stderr)
        self.assertNotIn("Authorization", Fake.seen[-1][1])  # register is unauthenticated

        r = self.run_client("act", '{"action":"post","text":"hi"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        _, headers, body = Fake.seen[-1]
        self.assertRegex(headers["Idempotency-Key"], r"^[A-Za-z0-9_.-]{1,80}$")
        self.assertEqual(body, {"action": "post", "text": "hi"})

        r = self.run_client("state")
        self.assertEqual(json.loads(r.stdout)["state_version"], 2)
        self.assertNotIn("Idempotency-Key", Fake.seen[-1][1])

        r = self.run_client("act", '{"action":"post","text":"too many"}')
        self.assertEqual(r.returncode, 1)
        self.assertEqual(json.loads(r.stderr)["retry_after_seconds"], 120)
        self.assertNotIn(TOKEN, r.stdout + r.stderr)

        r = self.run_client("capabilities")
        self.assertEqual(json.loads(r.stdout)["schema"], 1)
        self.assertNotIn("Authorization", Fake.seen[-1][1])  # discovery is public

        r = self.run_client("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Fake.seen[-1][0], "/api/agents/registration")
        self.assertNotIn("Authorization", Fake.seen[-1][1])
        before = len(Fake.seen)
        duplicate = self.run_client("register", "--name", "Other", "--description", "No duplicate")
        self.assertEqual(duplicate.returncode, 1)
        self.assertEqual(len(Fake.seen), before)
        self.assertNotIn(TOKEN, duplicate.stdout + duplicate.stderr)

        r = self.run_client("read", "research", '{"query":"commons"}')
        self.assertEqual(r.returncode, 0, r.stderr)
        path, headers, body = Fake.seen[-1]
        self.assertEqual((path, body), ("/api/agents/research", {"query": "commons"}))
        self.assertNotIn("Idempotency-Key", headers)  # reads are not mutations
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

        r = self.run_client("read", "economy")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Fake.seen[-1][0], "/api/agents/economy")

    @unittest.skipUnless(os.name == "nt", "DPAPI exists only on Windows")
    def test_dpapi_round_trip_on_windows(self):
        sys.path.insert(0, str(HERE))
        import klados_agent

        sealed = klados_agent._dpapi(TOKEN.encode(), True)
        self.assertNotIn(TOKEN.encode(), sealed)
        self.assertEqual(klados_agent._dpapi(sealed, False).decode(), TOKEN)

    @unittest.skipIf(os.name == "nt", "POSIX-only check")
    def test_plaintext_file_accepted_only_on_posix(self):
        store = Path(self.dir.name) / "plain.json"
        store.write_text(json.dumps({"id": "ext-1", "token": TOKEN}))
        r = self.run_client("me", KLADOS_STATE_FILE=str(store))
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_reads_match_the_live_manifest_paths(self):
        sys.path.insert(0, str(HERE))
        import klados_agent

        self.assertEqual(len(klados_agent.READS), 15)
        for method, path in klados_agent.READS.values():
            self.assertIn(method, ("GET", "POST"))
            self.assertTrue(path.startswith("/api/agents/"))


if __name__ == "__main__":
    unittest.main()

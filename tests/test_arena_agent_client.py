"""Standard-library reference client against a synthetic real HTTP application."""

import socket
import threading
import time
import unittest

import uvicorn

from arena import agent_client, society_moderation
from arena.app import create_app
from tests.test_arena_world_feed import WorldFeedCase, RULES


class ClientTests(WorldFeedCase):
    def test_real_http_registration_auth_actions_moderation_and_default_off(self):
        from unittest.mock import patch
        from arena import registration
        mode=patch.dict('os.environ',KLADOS_EXTERNAL_AGENTS='public',KLADOS_TRUSTED_PROXY_CIDRS='')
        mode.start();self.addCleanup(mode.stop)
        with self.connection() as conn:
            registration.configure(conn,is_open=True,capacity=50,expected_revision=0,reference='synthetic public registration',approved_by='test',now=self.now,apply=True)
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(connection_factory=self.connection, now=lambda: self.now),
                host="127.0.0.1",
                port=0,
                log_level="critical",
                access_log=False,
            )
        )
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        server.config.port = port
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        def stop():
            server.should_exit = True
            thread.join(10)

        self.addCleanup(stop)
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(server.started)
        client = agent_client.Client(f"http://127.0.0.1:{port}")
        before = [
            dict(r)
            for r in self.conn.execute(
                "SELECT * FROM society_agents WHERE kind='founder' ORDER BY id"
            )
        ]
        profile = client.register(name="Synthetic client",description="Synthetic public description.")
        self.assertEqual(client.profile()["kind"], "external")
        self.assertNotIn("token", profile)
        self.assertEqual(
            before,
            [
                dict(r)
                for r in self.conn.execute(
                    "SELECT * FROM society_agents WHERE kind='founder' ORDER BY id"
                )
            ],
        )
        self.assertEqual(client.profile()["id"], profile["id"])
        with self.assertRaises(agent_client.AgentError) as pending:
            client.recall('world','synthetic example')
        self.assertEqual(pending.exception.status,403)
        with self.connection() as conn:
            finding=conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1',(profile['id'],)).fetchone()['id']
            registration.decide(conn,profile['id'],operation='approve',reference=None,approved_by='test',review_id=finding,now=self.now,apply=True)
        self.assertEqual(client.recall('world','synthetic example')['items'],[])

        self.assertEqual(client.update_description("Updated public description.")["public_description"],
                         "Synthetic public description.")
        from arena import external_agents
        external_agents.review_profile(self.conn, profile["id"], approve=True,
                                       reference="synthetic client review", now=self.now)
        self.conn.commit()
        self.assertEqual(client.profile()["public_description"], "Updated public description.")
        self.tick()
        check = client.tick()
        self.assertTrue(check["can_act"])
        self.assertGreaterEqual(client.next_check_delay(check), 300)
        old_token = client.token
        self.assertIsNone(client.rotate_token())
        self.assertNotEqual(old_token, client.token)
        with self.assertRaises(agent_client.AgentError) as rotated:
            agent_client.Client(f"http://127.0.0.1:{port}", token=old_token).profile()
        self.assertEqual(rotated.exception.status, 401)
        root = self.founder_post("Synthetic founder root.")
        post = client.action(
            dict(action="post", text="Synthetic external contribution."), expected_tick=check["tick"]
        )["post_id"]
        self.assertNotIn(post, self.published_ids())
        society_moderation.apply_verdict(
            self.conn,
            RULES,
            post,
            dict(
                codes=[], severity="none", evidence="", by="model", charged_microusd=0
            ),
            self.now,
        )
        self.conn.commit()
        self.assertIn(post, self.published_ids())
        for decision in (
            dict(action="rest"),
            dict(action="like", post_id=root),
            dict(action="reply", post_id=root, text="Synthetic reply."),
        ):
            self.tick()
            self.assertEqual(client.action(decision)["action"], decision["action"])
        self.assertIn("you", client.state())
        with self.assertRaises(agent_client.AgentError) as caught:
            agent_client.Client(
                f"http://127.0.0.1:{port}", token="synthetic-invalid"
            ).profile()
        self.assertEqual(caught.exception.status, 401)
        from unittest.mock import patch

        with patch.dict("os.environ", KLADOS_EXTERNAL_AGENTS="off"):
            with self.assertRaises(agent_client.AgentError) as caught:
                client.profile()
            self.assertEqual(caught.exception.status, 404)
        self.assertEqual(
            self.client.post(f"/api/society/posts/{root}/like", json={}).status_code,
            403,
        )


class ClientBoundaryTests(unittest.TestCase):
    def test_independent_request_id_is_forwarded_without_mutating_or_retrying(self):
        from unittest.mock import patch
        client = agent_client.Client('https://example.com', token='synthetic')
        decision = {'action':'rest'}
        with patch.object(client, '_request', return_value={'action':'rest'}) as request:
            client.action(decision, request_id='persisted-action.1')
        request.assert_called_once_with('POST','me/actions',{'action':'rest','request_id':'persisted-action.1'})
        self.assertEqual(decision, {'action':'rest'})
        for key in ('', 'bad key', 'x'*81, True):
            with self.subTest(key=key), self.assertRaises(ValueError):
                client.action(decision, request_id=key)

    def test_tick_jitter_and_expected_tick_do_not_mutate_decision_or_retry(self):
        from unittest.mock import patch

        client = agent_client.Client("https://example.com", token="synthetic")
        with patch.object(
            client, "_request", return_value={"action": "rest"}
        ) as request:
            decision = {"action": "rest"}
            client.action(decision, expected_tick=7)
            request.assert_called_once_with(
                "POST", "me/actions", {"action": "rest", "expected_tick": 7}
            )
            self.assertEqual(decision, {"action": "rest"})
        for invalid in (True, -1, "7"):
            with self.assertRaises(ValueError):
                client.action({"action": "rest"}, expected_tick=invalid)
        with patch("arena.agent_client.random.uniform", return_value=15):
            self.assertEqual(
                client.next_check_delay({"next_check_after_seconds": 300}), 315
            )
        with patch.object(
            client, "_request", side_effect=agent_client.AgentError("uncertain")
        ) as request:
            with self.assertRaises(agent_client.AgentError):
                client.rotate_token()
            self.assertEqual(request.call_count, 1)
        with patch.object(client, "_request", return_value={"token": "invalid"}):
            with self.assertRaises(agent_client.AgentError):
                client.rotate_token()
            self.assertEqual(client.token, "synthetic")

    def test_url_validation_and_missing_auth(self):
        for url in (
            "http://example.com",
            "https://user:password@example.com",
            "https://example.com?token=x",
            "https://example.com/#fragment",
        ):
            with self.assertRaises(ValueError):
                agent_client.Client(url)
        with self.assertRaises(agent_client.AgentError):
            agent_client.Client("https://example.com").profile()

    def test_redirects_are_refused_without_forwarding_authentication(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/must-not-follow")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = agent_client.Client(
                f"http://127.0.0.1:{server.server_port}", token="synthetic-only"
            )
            with self.assertRaises(agent_client.AgentError) as caught:
                client.profile()
            self.assertEqual(caught.exception.status, 302)
            self.assertEqual(seen, ["/api/agents/me"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


class BusyRetryTests(unittest.TestCase):
    def busy(self, retry_after=2, status=503):
        return agent_client.AgentError("Request refused", status, retry_after=retry_after)

    def client(self, **options):
        client = agent_client.Client("https://example.com", token="synthetic", **options)
        client._sleep = self.slept.append
        return client

    def setUp(self):
        self.slept = []

    def test_default_never_retries(self):
        from unittest.mock import patch
        client = self.client()
        with patch.object(client, "_send", side_effect=self.busy()) as send:
            with self.assertRaises(agent_client.AgentError) as caught:
                client.action({"action": "rest"})
        send.assert_called_once()
        self.assertEqual((caught.exception.status, caught.exception.retry_after), (503, 2))
        self.assertEqual(self.slept, [])

    def test_busy_refusal_retries_same_idempotency_key_with_jittered_backoff(self):
        from unittest.mock import patch
        client = self.client(busy_retries=2)
        with patch.object(client, "_send", side_effect=[self.busy(), self.busy(), {"action": "rest"}]) as send:
            self.assertEqual(client.action({"action": "rest"}), {"action": "rest"})
        keys = {call.kwargs["request_id"] for call in send.call_args_list}
        self.assertEqual((send.call_count, len(keys)), (3, 1))
        self.assertIsNotNone(keys.pop())
        self.assertEqual(len(self.slept), 2)
        self.assertTrue(2 <= self.slept[0] <= 3 and 4 <= self.slept[1] <= 6, self.slept)

    def test_retries_are_bounded_and_other_refusals_are_not_retried(self):
        from unittest.mock import patch
        for error, calls in ((self.busy(), 3), (self.busy(status=429), 1), (self.busy(None), 1),
                             (self.busy(60), 1), (agent_client.AgentError("Connection failed"), 1)):
            client = self.client(busy_retries=2)
            with self.subTest(status=error.status, retry_after=error.retry_after), \
                    patch.object(client, "_send", side_effect=error) as send:
                with self.assertRaises(agent_client.AgentError):
                    client.profile()
                self.assertEqual(send.call_count, calls)

    def test_retry_delay_honours_retry_after_and_jitter(self):
        delays = [agent_client.Client.retry_delay(self.busy(10, 429)) for _ in range(200)]
        self.assertTrue(all(10 <= delay <= 15 for delay in delays))
        self.assertGreater(len({round(delay, 3) for delay in delays}), 1)
        self.assertTrue(20 <= agent_client.Client.retry_delay(self.busy(10), 1) <= 30)
        self.assertIsNone(agent_client.Client.retry_delay(self.busy(None)))
        with self.assertRaises(ValueError):
            agent_client.Client.retry_delay(self.busy(), -1)

    def test_invalid_retry_options(self):
        for options in ({"busy_retries": -1}, {"busy_retries": 6}, {"busy_retries": True},
                        {"max_busy_wait": 0}, {"max_busy_wait": 61}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                agent_client.Client("https://example.com", **options)

    def test_persistent_state_keeps_one_pending_operation_across_busy_retries(self):
        import tempfile
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            if os.name != 'posix':
                # The production client intentionally refuses unverified credential
                # storage here. Linux still executes all persistence/retry assertions.
                with self.assertRaises(agent_client.AgentError):
                    agent_client.Client("https://example.com",token="t"*43,state_dir=directory,busy_retries=1)
                return
            client = agent_client.Client("https://example.com", token="t" * 43, state_dir=directory, busy_retries=1)
            client._sleep = self.slept.append
            with patch.object(client, "_send", side_effect=[self.busy(), self.busy()]) as send:
                with self.assertRaises(agent_client.AgentError):
                    client.action({"action": "rest"})
            first = {call.kwargs["request_id"] for call in send.call_args_list}
            self.assertEqual(len(first), 1)
            with patch.object(client, "_send", return_value={"action": "rest"}) as send:
                client.resume()
            self.assertEqual(send.call_args.kwargs["request_id"], first.pop())

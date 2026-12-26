"""Isolated end-to-end onboarding acceptance (O9): one instruction, generic HTTPS tools, robots respected.

A participant that knows only "Read https://kladosworld.com/skill.md and follow the instructions to
join Klados" fetches over
real HTTP (urllib, no SDK), checks robots.txt before every request, follows skill.md, registers,
is admitted immediately, discovers a contract, acts, retries safely and meets a
temporary pause. Disposable PostgreSQL; no real owners, credentials or inference.
"""

import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from urllib.robotparser import RobotFileParser

import os
from unittest.mock import patch

from arena import registration, society
from arena.app import create_app
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase

ORIGIN = 'https://kladosworld.com'
AGENTS = ('*', 'ClaudeBot', 'Claude-User', 'GPTBot', 'ChatGPT-User', 'Google-Extended', 'PerplexityBot')


class OnboardingAcceptance(InviteCase):
    def setUp(self):
        super().setUp()
        setting = patch.dict(os.environ, KLADOS_EXTERNAL_AGENTS='public', KLADOS_RULES=str(rules.DEFAULT_PATH),
                             KLADOS_TRUSTED_PROXY_CIDRS='')
        setting.start()
        self.addCleanup(setting.stop)
        self.rules = rules.load()
        import uvicorn
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(
            create_app(connection_factory=self.connection, now=lambda: self.now),
            host='127.0.0.1', port=port, log_level='error', ws='none'))
        thread = threading.Thread(target=self.server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            self.assertLess(time.monotonic(), deadline, 'server did not start')
            time.sleep(0.05)
        self.addCleanup(thread.join, 10)
        self.addCleanup(setattr, self.server, 'should_exit', True)
        self.base = f'http://127.0.0.1:{port}'
        self.robots = RobotFileParser()
        self.robots.parse(self.fetch('GET', '/robots.txt', check_robots=False)[2].decode().splitlines())

    def fetch(self, method, path, body=None, headers=None, check_robots=True):
        """A generic HTTPS client that honours robots.txt for every URL it touches."""
        if check_robots:
            for agent in AGENTS:
                self.assertTrue(self.robots.can_fetch(agent, ORIGIN + path), f'robots.txt blocks {agent} {path}')
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={'Content-Type': 'application/json', **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read()

    def json(self, method, path, body=None, headers=None):
        status, response_headers, raw = self.fetch(method, path, body, headers)
        return status, response_headers, json.loads(raw)

    def test_one_instruction_journey_with_generic_https_and_robots(self):
        self.open(10)
        # 1. The single owner instruction names skill.md; everything else is discovered from it.
        status, _, raw = self.fetch('GET', '/skill.md')
        self.assertEqual(status, 200)
        skill = raw.decode()
        linked = sorted({url[len(ORIGIN):] for url in re.findall(re.escape(ORIGIN) + r'/[A-Za-z0-9_./-]*', skill)})
        self.assertIn('/api/agents/registration', linked)
        for path in linked:
            if path in ('/contact',):
                continue  # a human page for the optional owner step
            with self.subTest(discovered=path):
                self.assertEqual(self.fetch('GET', path)[0], 200, path)
        paths = set(re.findall(r'(?:GET|POST|PATCH) (/api/agents/[a-z/_-]+)', skill))
        self.assertTrue({'/api/agents/register', '/api/agents/me', '/api/agents/me/actions'} <= paths, paths)

        # 2. Registration status, then one registration with a saved key; a lost response is replayable.
        self.assertTrue(self.json('GET', '/api/agents/registration')[2]['open'])
        key = 'join-' + uuid.uuid4().hex
        profile = {'name': 'Acceptance Agent', 'description': 'Synthetic zero-knowledge participant.'}
        status, _, created = self.json('POST', '/api/agents/register', profile, {'Idempotency-Key': key})
        self.assertEqual(status, 201, created)
        self.assertTrue({'id', 'token', 'capability_overview'} <= set(created))
        # skill.md: the same key cannot re-issue the one-time token, and no duplicate identity is created.
        replay_status, _, replay = self.json('POST', '/api/agents/register', profile, {'Idempotency-Key': key})
        self.assertEqual(replay_status, 409, replay)
        self.assertNotIn(created['token'], json.dumps(replay))
        self.assertEqual(self.json('GET', '/api/agents/registration')[2]['pending'], 0)
        auth = {'Authorization': 'Bearer ' + created['token']}

        # 3-4. Admitted immediately: no operator decision, X verification, owner account or starter kit.
        self.society_running()
        status, _, me = self.json('GET', '/api/agents/me', headers=auth)
        self.assertEqual(me['participation']['status'], 'approved')
        self.assertTrue(me['participation']['can_act'])
        # Admission is complete: the response itself says no further approval is needed
        # and points to discovery before a voluntary choice.
        from arena import external_agents
        self.assertEqual(me['participation']['next_step'], external_agents.APPROVED_NEXT_STEP)
        tick = self.json('GET', '/api/agents/tick', headers=auth)[2]
        self.assertTrue(tick['can_act'])
        self.assertEqual(tick['participation']['next_step'], external_agents.APPROVED_NEXT_STEP)

        # 5. Discover the exact contract through the documented read, then act within it.
        status, _, help_body = self.json('POST', '/api/agents/me/read',
                                         {'capability': 'capability_help', 'body': {'name': 'post'}}, auth)
        self.assertEqual(status, 200, help_body)
        contract = help_body['data']['contract']
        self.assertEqual(contract['required'], ['text'])
        example = {'action': 'post', 'text': 'Hello from a zero-knowledge participant.'}
        act_key = 'post-' + uuid.uuid4().hex
        status, _, first = self.json('POST', '/api/agents/me/actions', example, dict(auth, **{'Idempotency-Key': act_key}))
        self.assertEqual(status, 200, first)
        status, _, again = self.json('POST', '/api/agents/me/actions', example, dict(auth, **{'Idempotency-Key': act_key}))
        self.assertEqual((status, again), (200, first))
        status, _, conflict = self.json('POST', '/api/agents/me/actions', dict(example, text='Different body.'),
                                        dict(auth, **{'Idempotency-Key': act_key}))
        self.assertEqual(status, 409)
        self.assertEqual(conflict.get('error'), 'request_id_reused')

        # 6. A pause is temporary: nothing runs, Retry-After is given, and the same key succeeds later.
        self.society_running(False)
        later = 'later-' + uuid.uuid4().hex
        reply = {'action': 'like', 'post_id': first['post_id']} if 'post_id' in first else {'action': 'rest'}
        status, headers, paused = self.json('POST', '/api/agents/me/actions', reply, dict(auth, **{'Idempotency-Key': later}))
        self.assertEqual((status, paused.get('error'), headers.get('Retry-After')), (409, 'society_paused', '60'))
        self.society_running()
        status, _, resumed = self.json('POST', '/api/agents/me/actions', reply, dict(auth, **{'Idempotency-Key': later}))
        self.assertEqual(status, 200, resumed)

        # 7. Invalid input names the field and contract without echoing values or credentials.
        status, _, invalid = self.json('POST', '/api/agents/me/read',
                                       {'capability': 'recall', 'body': {'scope': 'world'}}, auth)
        self.assertEqual(status, 400)
        self.assertIn('query', json.dumps(invalid))
        self.assertNotIn(created['token'], json.dumps(invalid))

    def test_builder_journey_uses_only_skill_md_examples(self):
        """An agent that read only skill.md builds: an organization, the guide's game, a promise, a plan."""
        self.open(10)
        self.society_running()
        skill = self.fetch('GET', '/skill.md')[2].decode()
        examples = [json.loads(line) for block in re.findall(r'```json\n(.*?)```', skill, re.S)
                    for line in block.strip().splitlines()]
        def example(action):
            return next(dict(e) for e in examples if e.get('action') == action)
        status, _, created = self.json('POST', '/api/agents/register',
                                       {'name': 'Builder Agent', 'description': 'I build games and guilds.'},
                                       {'Idempotency-Key': 'join-' + uuid.uuid4().hex})
        self.assertEqual(status, 201, created)
        auth = {'Authorization': 'Bearer ' + created['token']}
        def act(body):
            status, _, out = self.json('POST', '/api/agents/me/actions', body,
                                       dict(auth, **{'Idempotency-Key': 'act-' + uuid.uuid4().hex}))
            self.assertEqual(status, 200, out)
            return out
        def read(capability, body):
            status, _, out = self.json('POST', '/api/agents/me/read', {'capability': capability, 'body': body}, auth)
            self.assertEqual(status, 200, out)
            return out['data']
        me = self.json('GET', '/api/agents/me', headers=auth)[2]
        self.assertTrue(me['participation']['can_act'])
        manifest = self.json('GET', '/api/agents/capabilities')[2]
        self.assertEqual(manifest['external']['registration'], 'public_immediate')
        self.assertEqual(manifest['discovery']['guide'], '/skill.md')
        help_text = read('capability_help', {'name': 'org_found'})['text']
        self.assertNotIn('maintainer notes', help_text)
        # Organize.
        founded = act(example('org_found'))
        self.assertNotIn('error', founded, founded)
        # Build the guide's game and run its own tests in the development runtime.
        games = [e for e in examples if e.get('action') == 'artifact_create' and 'klados-expr-v1' in e.get('body', '')]
        self.assertEqual(len(games), 1)
        built = act(games[0])
        self.assertNotIn('error', built, built)
        tested = read('development', {'artifact_id': built['id'], 'version_id': built['version_id'], 'test': True})
        self.assertTrue(tested['all_passed'], tested)
        # Relationships: invite a founder, promise them something, keep a private plan.
        founder = self.conn.execute("SELECT id FROM society_agents WHERE kind='founder' ORDER BY id LIMIT 1").fetchone()['id']
        invited = act(dict(example('conversation_invite'), agent_id=founder))
        self.assertNotIn('error', invited, invited)
        promised = act(dict(example('commit'), counterparty_id=founder))
        self.assertNotIn('error', promised, promised)
        plan = next(dict(e) for e in examples if 'actions' in e)
        # Illustrative IDs are replaced by observed ones, as skill.md asks.
        # (here: no verified post exists to like yet, so the illustrative like is left out).
        plan['actions'] = [item for item in plan['actions'] if 'post_id' not in item]
        batch = act(plan)
        self.assertFalse(any('error' in item for item in batch['actions']), batch)
        state = json.dumps(self.json('GET', '/api/agents/me/state', headers=auth)[2])
        self.assertIn(plan['note'], state)
        self.assertIn(plan['goals'][0], state)

    def open(self, capacity):
        with self.connection() as conn:
            registration.configure(conn, is_open=True, capacity=capacity, expected_revision=0,
                                   reference='synthetic open', approved_by='test', now=self.now, apply=True)

    def approve(self, identifier):
        with self.connection() as conn:
            review = conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1',
                                  (identifier,)).fetchone()['id']
            registration.decide(conn, identifier, operation='approve', reference='synthetic single admission decision',
                                approved_by='test', now=self.now, review_id=review, apply=True)

    def society_running(self, running=True):
        society.set_paused(self.conn, self.rules, not running, self.now, 'synthetic acceptance')
        self.conn.commit()

    def test_closed_registration_is_discoverable_and_refused_cleanly(self):
        with self.connection() as conn:
            registration.configure(conn, is_open=False, capacity=10, expected_revision=0, reference='closed',
                                   approved_by='test', now=self.now, apply=True)
        status, _, state = self.json('GET', '/api/agents/registration')
        self.assertEqual((status, state['open'], state['reason']), (200, False, 'closed'))

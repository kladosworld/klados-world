"""Synthetic non-X ownership uses existing invite/auth/owner uniqueness controls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from unittest.mock import patch

from psycopg import sql

from arena import db
from arena import administration, external_agents as external, owner_attestation, society
from tee_arena.society import rules
from tests.test_arena_external_agents import InviteCase


class OperatorOwnershipTests(InviteCase):
    def setUp(self):
        super().setUp()
        setting = patch.dict('os.environ', KLADOS_RULES=str(rules.DEFAULT_PATH))
        setting.start()
        self.addCleanup(setting.stop)
        self.rules = rules.load()

    def invited(self, name='Synthetic owner'):
        response = self.client.post('/api/agents/register', json={
            'invite': self.invitation()['invite'], 'name': name, 'description': 'A synthetic participant.'})
        self.assertEqual(response.status_code, 201)
        return response.json()

    def attest(self, registered, owner='operator:participant-1', *, apply=True, **changes):
        arguments = dict(owner_id=owner, reference='synthetic verified ownership', approved_by='test',
                         attest=True, now=self.now, apply=apply)
        arguments.update(changes)
        return owner_attestation.verify(self.conn, registered['id'], **arguments)

    def test_preview_explicit_attestation_and_unchanged_founders(self):
        registered = self.invited()
        founders = [dict(r) for r in self.conn.execute("SELECT * FROM society_agents WHERE kind='founder'")]
        self.assertTrue(self.attest(registered, apply=False)['preview'])
        self.assertEqual(self.conn.execute('SELECT count(*) AS n FROM external_owner_claims').fetchone()['n'], 0)
        for invalid in (dict(attest=False), dict(reference=''), dict(approved_by=''), dict(reference='x\nsecret')):
            with self.assertRaises(ValueError):
                self.attest(registered, **invalid)
        result = self.attest(registered)
        self.assertTrue(result['changed'])
        self.assertFalse(self.attest(registered)['changed'])
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_events WHERE kind='external_owner_verified'").fetchone()['n'], 1)
        self.assertEqual(founders, [dict(r) for r in self.conn.execute("SELECT * FROM society_agents WHERE kind='founder'")])
        row = self.conn.execute('SELECT * FROM external_owner_claims').fetchone()
        self.assertEqual(row['platform'], 'operator')
        self.assertIsNone(row['post_url'])
        self.assertIsNone(row['post_id'])
        self.assertTrue(external.owner_verified(self.conn, registered['id']))

    def test_owner_and_agent_uniqueness_and_admin_restrictions(self):
        first, second = self.invited('First'), self.invited('Second')
        self.attest(first)
        for registered, owner in ((second, 'operator:participant-1'), (first, 'operator:another-owner')):
            with self.assertRaises(ValueError), self.conn.transaction():
                self.attest(registered, owner)
        administration.change(self.conn, self.now, target_state='inactive', identifier=second['id'],
                              reference='synthetic', approved_by='test', apply=True)
        with self.assertRaises(ValueError), self.conn.transaction():
            self.attest(second, 'operator:second')

    def test_optional_x_alias_shares_existing_owner_uniqueness(self):
        first, second = self.invited('First'), self.invited('Second')
        claim = external.issue_owner_claim(self.conn, first['id'], {'handle': 'KnownOwner'}, self.now)
        external.verify_owner(self.conn, first['id'], challenge=claim['challenge'],
                              post_url='https://x.com/knownowner/status/123', reference='synthetic',
                              approved_by='test', attest=True, now=self.now)
        with self.assertRaises(ValueError), self.conn.transaction():
            self.attest(second, 'x:KnownOwner')
        self.assertFalse(self.attest(first, 'x:KnownOwner')['changed'])

    def test_concurrent_attestations_have_one_winner(self):
        registrations = [self.invited('First'), self.invited('Second')]
        self.conn.commit()
        def verify(registered):
            with self.connection() as conn:
                try:
                    return owner_attestation.verify(conn, registered['id'], owner_id='operator:shared',
                        reference='synthetic', approved_by='test', attest=True, now=self.now, apply=True)['changed']
                except ValueError:
                    return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(verify, registrations)), 1)

    def test_five_invited_agents_can_act_without_x_and_state_matches_limits(self):
        from arena import registration
        self.assertEqual(registration.configured(self.conn)['capacity'],50)
        society.set_paused(self.conn, self.rules, False, self.now, 'synthetic')
        self.conn.commit()
        founders = [dict(r) for r in self.conn.execute("SELECT * FROM society_agents WHERE kind='founder'")]
        self.conn.commit()
        for index in range(5):
            registered = self.invited('Participant ' + str(index))
            headers = self.headers(registered)
            before = self.client.post('/api/agents/me/actions', headers=headers,
                                      json={'action': 'rest', 'request_id': 'before'})
            self.assertEqual(before.status_code, 403)
            self.attest(registered, 'operator:participant-' + str(index))
            from arena import registration
            finding=self.conn.execute('SELECT id FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1',(registered['id'],)).fetchone()['id']
            registration.decide(self.conn,registered['id'],operation='approve',reference='synthetic admission',approved_by='test',review_id=finding,now=self.now,apply=True)
            self.conn.commit()
            response = self.client.post('/api/agents/me/actions', headers=headers,
                                       json={'action': 'rest', 'request_id': 'after'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.client.post('/api/agents/me/actions', headers=headers,
                             json={'action': 'rest', 'request_id': 'after'}).json(), response.json())
            state = self.client.get('/api/agents/me/state', headers=headers).json()
            self.assertTrue(state['ownership_verified'])
            self.assertNotIn('likes_you_may_give_per_agent_per_day', state['rules'])
            self.assertEqual(state['rules']['activity_limits_per_hour']['post'], 3)
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_turns t JOIN society_agents a ON a.id=t.agent_id WHERE a.kind='external'").fetchone()['n'], 0)
        self.assertEqual(founders, [dict(r) for r in self.conn.execute("SELECT * FROM society_agents WHERE kind='founder'")])

    def test_owner_identifiers_are_bounded_and_not_freeform_personal_data(self):
        for invalid in ('', 'someone@example.test', 'operator:Person Name', 'operator:' + 'x'*81,
                        'operator:user\n', 'x:bad/handle', None):
            with self.assertRaises(ValueError):
                owner_attestation.owner_key(invalid)

    def test_operator_recovery_cli_uses_existing_claim_and_token_generation_cas(self):
        from arena import runtime
        from tests.arena_support import DSN
        registered = self.invited()
        binding = self.attest(registered)
        digest = self.conn.execute('SELECT token_digest FROM agent_tokens WHERE agent_id=%s',
                                   (registered['id'],)).fetchone()['token_digest']
        self.conn.commit()
        connect = db.connect
        def isolated(_dsn):
            conn = connect(DSN)
            conn.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(self.schema)))
            return conn
        arguments = ['agent', 'recover-token', '--id', registered['id'], '--claim-id', str(binding['id']),
                     '--expected-token-digest', digest, '--operator', 'test',
                     '--reference', 'synthetic fresh ownership', '--attest', '--yes']
        output, error = io.StringIO(), io.StringIO()
        with (patch.dict('os.environ', ARENA_DATABASE_URL='synthetic-local-test'),
              patch.object(runtime.db, 'connect', side_effect=isolated),
              redirect_stdout(output), redirect_stderr(error)):
            self.assertEqual(runtime.main(arguments), 0)
        recovered = json.loads(output.getvalue())
        self.assertNotEqual(recovered['token'], registered['token'])
        self.assertEqual(error.getvalue(), '')
        self.assertEqual(self.client.get('/api/agents/me', headers=self.headers(registered)).status_code, 401)
        self.assertEqual(self.client.get('/api/agents/me', headers=self.headers(recovered)).status_code, 200)
        replay_output, replay_error = io.StringIO(), io.StringIO()
        with (patch.dict('os.environ', ARENA_DATABASE_URL='synthetic-local-test'),
              patch.object(runtime.db, 'connect', side_effect=isolated),
              redirect_stdout(replay_output), redirect_stderr(replay_error)):
            self.assertEqual(runtime.main(arguments), 1)
        self.assertEqual(replay_output.getvalue(), '')
        self.assertNotIn(recovered['token'], replay_error.getvalue())
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM society_events WHERE kind='external_credential_recovered'").fetchone()['n'], 1)

    def test_operator_binding_prevents_later_x_verification_for_same_owner(self):
        first, second = self.invited('First'), self.invited('Second')
        self.attest(first, 'x:knownowner')
        claim = external.issue_owner_claim(self.conn, second['id'], {'handle': 'KnownOwner'}, self.now)
        with self.assertRaises(ValueError), self.conn.transaction():
            external.verify_owner(self.conn, second['id'], challenge=claim['challenge'],
                                  post_url='https://x.com/knownowner/status/123', reference='synthetic',
                                  approved_by='test', attest=True, now=self.now)

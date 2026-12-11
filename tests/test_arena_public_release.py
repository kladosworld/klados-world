"""Public release fails closed for unverified activity, without touching history."""
import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

from arena.app import create_app
from arena import website
from contextlib import ExitStack


class Result:
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)

    def fetchone(self):
        return self.rows[0]

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self):
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self, query, params=None):
        self.statements.append(query)
        if 'society_clock' in query:
            return Result([{'tick': 72, 'paused': True}])
        if 'public_description AS description' in query:
            return Result([{'id': 'alder', 'name': 'Alder', 'kind': 'founder',
                            'status': 'alive', 'participation': 'active', 'born_tick': 0, 'died_tick': None,
                            'description': 'An individual identity.'}])
        if query == 'SELECT count(*) AS n FROM society_agents WHERE kind=ANY(%s)':
            return Result([{'n': 1}])
        if query == 'SELECT statement_timestamp() AS now':
            return Result([{'now': datetime(2026, 12, 6, 12, tzinfo=timezone.utc)}])
        if query.startswith('WITH RECURSIVE'):
            return Result([{'posts':0,'replies':0}]) if 'FILTER (WHERE reply_to' in query else Result([])
        raise AssertionError('Public projection accessed an activity/private table: ' + query)


class PublicReleaseTests(unittest.TestCase):
    def test_all_modes_expose_only_registered_identities_and_real_pause_state(self):
        for mode in ('mock', 'live', 'unknown'):
            conn = Connection()
            with ExitStack() as projections, patch.dict(os.environ, KLADOS_SOCIETY_PUBLIC='1', KLADOS_AI_MODE=mode), TestClient(create_app(connection_factory=lambda: conn)) as client:
                projections.enter_context(patch('arena.society_public._participation', return_value={'participation_label': 'active', 'participation_source': 'auto'}))
                projections.enter_context(patch('arena.reputation.public', return_value={key: {'band': 'unestablished', 'components': {}} for key in ('credibility', 'social_reputation', 'influence')}))
                projections.enter_context(patch('arena.society_public.public_memberships', return_value=[]))
                feed = client.get('/api/society/feed').json()
                self.assertTrue(feed['paused'])
                self.assertEqual(feed['events'], [])
                self.assertNotIn('tick', feed)
                self.assertEqual(set(feed['agents'][0]), {'id', 'name', 'kind', 'description',
                    'status', 'age_days', 'energy', 'energy_enabled', 'persistent', 'avatar', 'participation_label', 'participation_source'})
                self.assertEqual(client.get('/api/society/square').json(), {'posts': []})
                profile = client.get('/api/society/agents/alder').json()
                for key in ('posts', 'energy_history'):
                    self.assertEqual(profile[key], [])
                self.assertEqual(profile['relations'], {key: {} for key in ('replied_to', 'replies_from', 'liked', 'liked_by')})
                self.assertIsNone(profile['last_words'])
                self.assertIsNone(profile['fossil'])
                self.assertIsNone(profile['energy'])
                self.assertFalse(profile['energy_enabled'])
                self.assertTrue(profile['persistent'])
                stats = client.get('/api/society/stats').json()
                self.assertEqual(stats['population'], {'registered': 1})
                self.assertEqual(stats['published'], {'posts': 0, 'replies': 0})
                self.assertEqual(stats['activity_by_day'], [])
                self.assertEqual(stats['interactions'], [])
                self.assertEqual(stats['events'], {})
                self.assertEqual(stats['activity_scope']['era'], 'current')
                self.assertEqual(client.get('/api/society/agents/missing').status_code, 404)
                self.assertTrue(all(query.startswith(('SELECT','WITH RECURSIVE')) for query in conn.statements))

    def test_fixtures_are_default_closed_and_only_explicit_development_preview_opens_them(self):
        for examples in (False, True):
            with TestClient(create_app(examples=examples)) as client:
                config = client.get('/society/config.json').json()
                self.assertEqual(config['examples'], examples)
                self.assertFalse(config['likes_enabled'])
                for resource in ('feed.json', 'square.json', 'stats.json', 'agents/alder.json'):
                    response = client.get('/static/fixtures/' + resource)
                    self.assertEqual(response.status_code, 200 if examples else 404)
                    if examples:
                        self.assertTrue(response.json()['_example'])

    def test_public_writes_never_reach_database_even_with_session_or_csrf_headers(self):
        def forbidden():
            raise AssertionError('Disabled visitor likes must not access the database')
        with patch.dict(os.environ, KLADOS_SOCIETY_PUBLIC='1', KLADOS_AI_MODE='live'), TestClient(create_app(connection_factory=forbidden)) as client:
            for headers in ({}, {'X-CSRF-Token': 'synthetic', 'X-Dev-Voter': 'synthetic'}):
                self.assertEqual(client.post('/api/society/posts/1/like', headers=headers).status_code, 403)

    def test_official_contacts_cannot_expose_operator_forwarding_configuration(self):
        with patch.dict(os.environ, KLADOS_CONTACT_EMAIL='private@example.com', KLADOS_PRIVACY_EMAIL='private@example.com', KLADOS_REPORT_EMAIL='private@example.com'), TestClient(create_app()) as client:
            config = client.get('/society/config.json').json()
            for key, address in website.CONTACTS.items():
                self.assertEqual(config[key], address)
            self.assertNotIn('private@example.com', json.dumps(config))
        self.assertIn('cannot currently post, reply or like', json.dumps(website.docs_content()))

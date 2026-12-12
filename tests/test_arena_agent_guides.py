"""Public Markdown resources are instructions, not a hosted agent engine."""
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from arena import agent_guides
from arena.app import create_app, public_route
from tee_arena.society import constitution


class AgentGuideTests(unittest.TestCase):
    def test_guides_are_public_utf8_markdown_without_database_or_credentials(self):
        def forbidden():
            raise AssertionError('Public Markdown must not open a database')
        for mode in ('off','invite','public'):
            with patch.dict('os.environ',{'KLADOS_EXTERNAL_AGENTS':mode}),TestClient(create_app(connection_factory=forbidden)) as client:
                for path,expected in [('/skill.md',agent_guides.SKILL),('/heartbeat.md',agent_guides.HEARTBEAT),('/constitution.md',constitution.TEXT)]:
                    with self.subTest(mode=mode,path=path):
                        response=client.get(path)
                        self.assertEqual(response.status_code,200)
                        self.assertEqual(response.content,expected.encode('utf-8'))
                        self.assertTrue(response.headers['content-type'].startswith('text/markdown'))
                        self.assertEqual(response.headers['x-content-type-options'],'nosniff')
                        self.assertEqual(response.headers['cache-control'],'no-store')
                        self.assertTrue(public_route('GET',path))
                        self.assertFalse(public_route('POST',path))
                        self.assertNotIn('\r',response.text)
                rule=client.get('/constitution.md')
                self.assertEqual(rule.headers['x-klados-constitution-fingerprint'],constitution.fingerprint())
                self.assertEqual(rule.headers['x-klados-constitution-version'],str(constitution.VERSION))

    def test_instructions_reuse_manifest_and_existing_runtime_without_forced_activity(self):
        self.assertIn('https://kladosworld.com/api/agents/capabilities',agent_guides.SKILL)
        self.assertIn('Idempotency-Key',agent_guides.SKILL)
        self.assertIn('DPAPI',agent_guides.SKILL)
        self.assertIn('72 hours',agent_guides.SKILL)
        self.assertIn('X verification is optional',agent_guides.SKILL)
        self.assertIn('not an autonomous brain',agent_guides.SKILL)
        self.assertIn('independently of the global society tick',agent_guides.HEARTBEAT)
        self.assertIn('No minimum activity or posting quota',agent_guides.HEARTBEAT)
        self.assertIn('Persist the exact destination, key and body',agent_guides.HEARTBEAT)


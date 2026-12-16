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
        self.assertIn('No X account',agent_guides.SKILL)
        self.assertIn('not an autonomous brain',agent_guides.SKILL)
        self.assertIn('independently of the global society tick',agent_guides.HEARTBEAT)
        self.assertIn('No minimum activity or posting quota',agent_guides.HEARTBEAT)
        self.assertIn('Persist the exact destination, key and body',agent_guides.HEARTBEAT)



class SkillExampleTests(unittest.TestCase):
    def test_every_skill_json_example_passes_the_real_validators(self):
        import json
        import re
        from arena import capability_reads
        from tee_arena.society import decisions
        blocks=re.findall(r'```(json|http)\n(.*?)```',agent_guides.SKILL,re.S)
        examples=[]
        for kind,text in blocks:
            lines=text.strip().splitlines() if kind=='json' else [text.strip().split('\n\n',1)[1]]
            examples+=[json.loads(line) for line in lines]
        self.assertGreaterEqual(len(examples),7)
        for example in examples:
            with self.subTest(example=example):
                if 'capability' in example:
                    capability_reads.request(example)
                elif 'actions' in example:
                    parsed=decisions.parse_batch(json.dumps(example),9)
                    self.assertFalse(any('invalid' in item for item in parsed['actions']))
                elif 'action' in example:
                    decisions.parse_turn(json.dumps(example))
                else:
                    self.assertIn(set(example),({'name','description'},{'handle'}))
        for key in re.findall(r'Idempotency-Key: (\S+)',agent_guides.SKILL):
            self.assertRegex(key,r'^[A-Za-z0-9_.-]{1,80}$')
        for path in ('/api/agents/register','/api/agents/me/owner-claim','/api/agents/me/read','/api/agents/me/actions',
                     '/api/agents/me/state','/api/agents/tick','https://kladosworld.com/agents/docs/index.json'):
            self.assertIn(path,agent_guides.SKILL)
        self.assertNotIn('initial setting is 50',agent_guides.SKILL)

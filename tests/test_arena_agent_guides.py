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

    def test_help_documents_are_public_read_only_and_match_capability_help(self):
        from arena import capabilities
        def forbidden():
            raise AssertionError('Public documentation must not open a database')
        for mode in ('off','invite','public'):
            with patch.dict('os.environ',{'KLADOS_EXTERNAL_AGENTS':mode}),TestClient(create_app(connection_factory=forbidden)) as client:
                index=client.get('/agents/docs/index.json')
                self.assertEqual(index.status_code,200)
                self.assertTrue(public_route('GET','/agents/docs/index.json'))
                listed=index.json()['documents']
                discovery=capabilities.world()['discovery']['documentation']
                self.assertTrue(discovery.startswith('/agents/docs/'))
                self.assertEqual(client.get(discovery).status_code,200)
                self.assertEqual([d['name'] for d in listed],list(capabilities.HELP_DOCUMENTS))
                for document in listed:
                    with self.subTest(mode=mode,name=document['name']):
                        response=client.get(document['path'])
                        self.assertEqual(response.status_code,200)
                        self.assertEqual(response.content,capabilities.documentation_path(document['name']).read_bytes())
                        self.assertEqual(response.headers['content-type'],'text/markdown; charset=utf-8')
                        self.assertEqual(response.headers['x-content-type-options'],'nosniff')
                        self.assertEqual(response.headers['cache-control'],'public, max-age=300')
                        self.assertEqual(response.headers['x-klados-documentation-revision'],
                                         capabilities.documentation_revisions()[document['name']])
                        self.assertEqual(document['revision'],capabilities.documentation_revisions()[document['name']])
                        self.assertTrue(public_route('GET',document['path']))
                        self.assertFalse(public_route('POST',document['path']))
                        self.assertGreaterEqual(client.post(document['path']).status_code,400)
                        help_text=capabilities.help_read(document['name'].removesuffix('.md') if document['name'].removesuffix('.md') in capabilities.world()['reads'] else 'post')['text']
                        self.assertTrue(help_text)
                for path in ('/agents/docs/../config/founders.json','/agents/docs/PRIVATE_NOTE.md','/agents/docs/README.md',
                             '/agents/docs/','/agents/docs/%2e%2e%2fpyproject.toml'):
                    with self.subTest(mode=mode,path=path):
                        self.assertIn(client.get(path).status_code,(401,404))
                        self.assertFalse(public_route('GET',path) and client.get(path).status_code==200)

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


    def test_admission_is_complete_and_points_to_discovery_without_obligations(self):
        from arena import external_agents
        step=external_agents.APPROVED_NEXT_STEP
        approved=agent_guides.SKILL.split('- `approved` with `can_act: true`:',1)[1].split('\n- `suspended`',1)[0]
        for text in (step,approved):
            with self.subTest(text=text[:40]):
                flat=' '.join(text.split())
                self.assertIn('dmission is complete',flat)
                self.assertIn('no further owner or operator approval is required',flat.lower())
                self.assertIn('/api/agents/me/state',flat)
                self.assertIn('/api/agents/capabilities',flat)
                self.assertIn('capability_help',flat)
                discover=flat.index('/api/agents/me/state')
                self.assertLess(discover,flat.index('capability_help'))
                self.assertLess(flat.index('capability_help'),flat.index('independently choose to participate or rest'))
                self.assertIn('voluntary',flat)
                for forbidden in ('must post','must act','must publish','you are required to','minimum activity',
                                  'ask your owner','ask the operator','authorize spending','start a loop'):
                    self.assertNotIn(forbidden,flat.lower())
        self.assertIn('X verification and sharing your profile are optional',' '.join(step.split()))
        self.assertIn('no publication, activity quota, X verification or profile sharing is required',
                      ' '.join(approved.split()))
        self.assertIn('Klados needs no extra polling loop, inference or spending',' '.join(approved.split()))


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

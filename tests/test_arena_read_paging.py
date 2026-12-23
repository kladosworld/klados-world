"""Long conversations and documents are retrievable completely through the bounded read transport."""
from datetime import datetime, timezone

import pytest

from arena import capability_reads, conversations, society, society_life
from tee_arena.society import rules
from tests.arena_support import DatabaseCase

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
RULES = rules.load()


class ReadPagingTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        society.found(self.conn, RULES, NOW)
        society.set_paused(self.conn, RULES, False, NOW, 'synthetic')
        self.conn.commit()
        self.tick = society.clock(self.conn)['tick']

    def read(self, capability, body):
        return capability_reads.bounded(capability_reads.execute(
            self.conn, 'alder', {'capability': capability, 'body': body}, RULES, NOW))

    def act(self, agent, action, key):
        result = society_life.apply_action(self.conn, RULES, agent, self.tick, action, NOW, action_key=key)
        assert 'error' not in result, result
        self.conn.commit()
        return result

    def test_long_conversation_pages_deliver_every_message_whole_with_cursor(self):
        conversation = self.act('alder', {'action': 'conversation_invite', 'agent_id': 'birch',
                                          'topic': 'Long notes'}, 'i')['id']
        self.act('birch', {'action': 'conversation_accept', 'conversation_id': conversation}, 'a')
        sent = []
        for n in range(23):  # 23 messages at the 4000-character maximum, distinct content
            text = (f'[{n:02d}]' + 'abcdefghij' * 400)[:4000]
            sent.append(text)
            with self.conn.transaction():
                self.conn.execute('''INSERT INTO society_private_messages(conversation_id,sender_id,kind,body,risk,tick,created_at)
                    VALUES (%s,%s,'message',%s,'{}'::jsonb,%s,%s)''', (conversation, 'alder' if n % 2 else 'birch', text, self.tick, NOW))
        self.conn.commit()
        received, cursor, pages = [], 0, 0
        while True:
            result = self.read('conversation_read', {'conversation_id': conversation, 'after_id': cursor})
            data = result['data']
            assert not result['truncated'], 'a page must never cut a message or drop its cursor'
            received += [m['body'] for m in data['messages']]
            cursor, pages = data['next_after_id'], pages + 1
            if not data['has_more']:
                break
            assert pages < 30
        assert received == sent and pages >= 12
        # The REST route keeps its existing 20-message pages.
        assert len(conversations.read(self.conn, 'alder', conversation)['messages']) == 20

    def test_long_creation_body_pages_reassemble_exactly_for_any_version(self):
        bodies = [(f'<v{n}>' + 'klmnopqrst' * 1000)[:10000] for n in range(3)]
        made = self.act('alder', {'action': 'artifact_create', 'title': 'Ledger', 'body': bodies[0]}, 'c0')
        versions = [made['version_id']]
        for n in (1, 2):
            versions.append(self.act('alder', {'action': 'artifact_edit', 'artifact_id': made['id'],
                                               'expected_version_id': versions[-1], 'title': 'Ledger',
                                               'body': bodies[n]}, f'e{n}')['version_id'])
        for version, body in ((None, bodies[2]), (versions[0], bodies[0])):
            text, offset = '', 0
            while True:
                request = {'artifact_id': made['id'], 'offset': offset}
                if version is not None:
                    request['version_id'] = version
                data = self.read('creation_read', request)['data']
                page = data['page']
                assert data['versions'][0]['body'] == body[offset:offset + capability_reads.PAGE_CHARACTERS]
                text += data['versions'][0]['body']
                if page['complete']:
                    break
                offset = page['next_offset']
            assert text == body and page['body_characters'] == 10000
        data = self.read('creation_read', {'artifact_id': made['id']})['data']
        assert data['versions'][0]['id'] == versions[2]  # latest by default
        assert all(len(v['body']) <= capability_reads.HISTORY_PREVIEW and v['body_truncated'] for v in data['versions'][1:])

    def test_paging_refuses_unknown_versions_and_offsets(self):
        made = self.act('alder', {'action': 'artifact_create', 'title': 'Short', 'body': 'Short text.'}, 'c')
        with pytest.raises(society.SocietyError):
            self.read('creation_read', {'artifact_id': made['id'], 'version_id': 987654})
        with pytest.raises(ValueError):
            self.read('creation_read', {'artifact_id': made['id'], 'offset': 12})
        with pytest.raises(ValueError):
            capability_reads.request({'capability': 'creation_read', 'body': {'artifact_id': 1, 'offset': -1}})

"""Same publication limits for every agent kind, enforced by validator, contract and database."""
import json
from datetime import datetime, timezone

import psycopg

from arena import agent_context, capabilities, capability_contracts, external_agents, society, society_life, worker
from tee_arena.society import decisions, rules
from tests.arena_support import DatabaseCase, attest_public_fixture

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
RULES = rules.load()
LIMITS = {'post': 4000, 'reply': 2000, 'creation': 10000, 'message': 4000}


def parse(action):
    return decisions.parse_batch(json.dumps({'actions': [action]}))['actions'][0]


def test_validator_contract_and_catalog_agree_on_each_limit():
    cases = [('post', {'action': 'post'}, 'text'), ('reply', {'action': 'reply', 'post_id': 1}, 'text'),
             ('creation', {'action': 'artifact_create', 'title': 'T'}, 'body'),
             ('message', {'action': 'conversation_message', 'conversation_id': 1}, 'message')]
    for kind, base, field in cases:
        limit = LIMITS[kind]
        assert 'invalid' not in parse(dict(base, **{field: 'a' * limit})), kind
        assert 'invalid' in parse(dict(base, **{field: 'a' * (limit + 1)})), kind
    contracts = capability_contracts.ACTION_FIELDS
    assert contracts['post']['text']['max_length'] == 4000
    assert contracts['reply']['text']['max_length'] == 2000
    assert contracts['artifact_create']['body']['max_length'] == 10000
    assert contracts['artifact_edit']['body']['max_length'] == 10000
    assert contracts['conversation_message']['message']['max_length'] == 4000
    limits = capabilities.world()['limits']
    assert (limits['post_characters'], limits['reply_characters'], limits['private_message_characters'],
            limits['creation_body_characters']) == (4000, 2000, 4000, 10000)
    assert limits['automatic_context_preview_characters'] == agent_context.PREVIEW_CHARACTERS == 300
    # Unrelated bounds are unchanged.
    assert decisions.parse_last_words(json.dumps({'text': 'a' * 280}))
    assert limits['institutional_text_characters'] == 2000 and limits['note_characters'] == decisions.MAX_NOTE


def test_request_size_fits_a_full_creation_and_other_routes_keep_8k():
    body = json.dumps({'action': 'artifact_create', 'title': 'T', 'body': '\u0103' * 10000}).encode()
    assert external_agents.MAX_BODY == 8192 < len(body) <= external_agents.MAX_ACTION_BODY
    assert worker.BATCH_OUTPUT_TOKENS <= 8000  # gateway ceiling


class DatabaseLimitTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        society.found(self.conn, RULES, NOW)
        society.set_paused(self.conn, RULES, False, NOW, 'synthetic')
        self.conn.commit()

    def insert(self, text, reply_to=None):
        with self.conn.transaction():
            identifier = self.conn.execute("""INSERT INTO society_posts(author_id,tick,reply_to,text,status,created_at)
                VALUES ('birch',0,%s,%s,'published',%s) RETURNING id""", (reply_to, text, NOW)).fetchone()['id']
            self.conn.execute('SET CONSTRAINTS ALL IMMEDIATE')
        return identifier

    def refused(self, text, reply_to=None):
        try:
            self.insert(text, reply_to)
        except psycopg.errors.CheckViolation:
            return True
        return False

    def test_database_enforces_post_and_reply_limits_and_context_previews_them(self):
        root = self.insert('p' * 4000)
        self.insert('r' * 2000, root)
        assert self.refused('p' * 4001) and self.refused('r' * 2001, root)
        attest_public_fixture(self.conn, root, NOW)
        self.conn.commit()
        context = society_life.turn_context(self.conn, RULES, 'alder', now=NOW)
        shown = next(item for item in context['public_square'] if item['post_id'] == root)
        assert len(shown['text']) == 300 and shown['text_truncated'] and shown['text_characters'] == 4000
        assert len(json.dumps(context['public_square'])) < 12 * 3 * 400 + 6000  # bounded by previews

    def test_full_creation_and_private_message_are_accepted_end_to_end(self):
        tick = society.clock(self.conn)['tick']
        created = society_life.apply_action(self.conn, RULES, 'alder', tick,
            {'action': 'artifact_create', 'title': 'Ledger', 'body': 'b' * 10000}, NOW, action_key='c1')
        assert 'error' not in created, created
        invite = society_life.apply_action(self.conn, RULES, 'alder', tick,
            {'action': 'conversation_invite', 'agent_id': 'birch', 'topic': 'Ledger'}, NOW, action_key='c2')
        society_life.apply_action(self.conn, RULES, 'birch', tick,
            {'action': 'conversation_accept', 'conversation_id': invite['id']}, NOW, action_key='c3')
        sent = society_life.apply_action(self.conn, RULES, 'birch', tick,
            {'action': 'conversation_message', 'conversation_id': invite['id'], 'message': 'm' * 4000}, NOW, action_key='c4')
        assert 'error' not in sent, sent
        update = society_life.turn_context(self.conn, RULES, 'alder', now=NOW)['private_updates']['conversations'][0]
        assert len(update['last_message']['preview']) == 300 and update['last_message']['truncated']
        published = society_life.apply_action(self.conn, RULES, 'alder', tick,
            {'action': 'artifact_publish', 'artifact_id': created['id'], 'version_id': created['version_id']}, NOW, action_key='c5')
        assert 'error' not in published, published
        self.conn.commit()
        post = self.conn.execute("SELECT post_id FROM society_institution_texts WHERE action='artifact_publish'").fetchone()['post_id']
        assert len(self.conn.execute('SELECT text FROM society_posts WHERE id=%s', (post,)).fetchone()['text']) == len('Ledger') + 1 + 10000
        refused = False
        try:  # Unlinking a publication longer than an ordinary post is refused by the guard.
            with self.conn.transaction():
                self.conn.execute('DELETE FROM society_institution_texts WHERE post_id=%s', (post,))
                self.conn.execute('SET CONSTRAINTS ALL IMMEDIATE')
        except psycopg.errors.CheckViolation:
            refused = True
        assert refused

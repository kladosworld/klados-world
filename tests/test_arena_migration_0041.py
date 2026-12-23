"""0041 upgrade on a populated pre-0041 database: widen only, keep every row, apply once."""
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest

from arena import db, society, society_life
from tee_arena.society import rules
from tests.arena_support import DatabaseCase

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
RULES = rules.load()
MIGRATION = '0041_content_limits.sql'


class Migration0041Tests(DatabaseCase):
    def setUp(self):
        super().setUp()
        # Rebuild this schema as it was before 0041: every earlier migration, nothing later.
        self.conn.execute('DROP SCHEMA {} CASCADE'.format(psycopg.sql.Identifier(self.schema).as_string(self.conn)))
        self.conn.execute('CREATE SCHEMA {}'.format(psycopg.sql.Identifier(self.schema).as_string(self.conn)))
        self.conn.execute('CREATE TABLE arena_migrations (name text PRIMARY KEY)')
        for path in sorted(Path(db.__file__).with_name('migrations').glob('*.sql')):
            if path.name >= MIGRATION:
                break
            self.conn.execute(path.read_text(encoding='utf-8'))
            self.conn.execute('INSERT INTO arena_migrations VALUES (%s)', (path.name,))
        self.conn.commit()
        society.found(self.conn, RULES, NOW)
        society.set_paused(self.conn, RULES, False, NOW, 'synthetic')
        self.conn.commit()
        self.tick = society.clock(self.conn)['tick']

    def act(self, agent, action, key):
        result = society_life.apply_action(self.conn, RULES, agent, self.tick, action, NOW, action_key=key)
        self.conn.commit()
        return result

    def snapshot(self):
        return {table: [tuple(row.values()) for row in self.conn.execute(
                    f'SELECT * FROM {table} ORDER BY id')]
                for table in ('society_posts', 'society_artifact_versions', 'society_private_messages')}

    def test_upgrade_keeps_old_rows_widens_limits_and_applies_once(self):
        # Content at the old maxima, through the normal action path.
        assert 'post_id' in self.act('alder', {'action': 'post', 'text': 'o' * 280}, 'p')
        made = self.act('alder', {'action': 'artifact_create', 'title': 'Old', 'body': 'b' * 1500}, 'c')
        assert 'error' not in self.act('alder', {'action': 'artifact_publish', 'artifact_id': made['id'],
                                                 'version_id': made['version_id']}, 'pub')
        conversation = self.act('alder', {'action': 'conversation_invite', 'agent_id': 'birch', 'topic': 'Old'}, 'i')['id']
        self.act('birch', {'action': 'conversation_accept', 'conversation_id': conversation}, 'a')
        assert 'error' not in self.act('alder', {'action': 'conversation_message', 'conversation_id': conversation,
                                                 'message': 'm' * 1200}, 'm')
        # Before 0041 the database still refuses the new lengths.
        with pytest.raises(psycopg.errors.CheckViolation), self.conn.transaction():
            self.conn.execute("INSERT INTO society_posts(author_id,tick,text,created_at) VALUES ('alder',0,%s,%s)",
                              ('x' * 4000, NOW))
            self.conn.execute('SET CONSTRAINTS ALL IMMEDIATE')
        self.conn.rollback()
        before = self.snapshot()

        db.migrate(self.conn)
        self.conn.commit()
        assert self.snapshot() == before  # no row rewritten or lost
        assert self.conn.execute('SELECT count(*) AS n FROM arena_migrations WHERE name=%s',
                                 (MIGRATION,)).fetchone()['n'] == 1

        # New limits accepted end to end after the upgrade.
        assert 'post_id' in self.act('cedar', {'action': 'post', 'text': 'n' * 4000}, 'p2')
        big = self.act('hazel', {'action': 'artifact_create', 'title': 'New', 'body': 'B' * 10000}, 'c2')
        assert 'error' not in self.act('hazel', {'action': 'artifact_publish', 'artifact_id': big['id'],
                                                 'version_id': big['version_id']}, 'pub2')
        assert 'error' not in self.act('birch', {'action': 'conversation_message', 'conversation_id': conversation,
                                                 'message': 'M' * 4000}, 'm2')
        after = self.snapshot()

        db.migrate(self.conn)  # re-running is a no-op, also with new-length content present
        self.conn.commit()
        assert self.snapshot() == after
        for name in ('society_posts_text_check', 'society_artifact_versions_body_check',
                     'society_private_messages_body_check'):
            assert self.conn.execute('SELECT convalidated FROM pg_constraint WHERE conname=%s',
                                     (name,)).fetchone()['convalidated']

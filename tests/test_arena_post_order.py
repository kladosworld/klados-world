"""P3: post order is deterministic by post_id, even when posts share a timestamp."""
from datetime import datetime, timezone

from arena import founder_context, society, society_life
from tee_arena.society import prompts, rules
from tests.arena_support import DatabaseCase, attest_public_fixture

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
RULES = rules.load()


class PostOrderTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        society.found(self.conn, RULES, NOW)
        society.set_paused(self.conn, RULES, False, NOW, 'synthetic')
        self.conn.commit()

    def post(self, author, text, reply_to=None):
        # Same created_at and tick for every post, as in one execution batch.
        identifier = self.conn.execute(
            """INSERT INTO society_posts(author_id,tick,reply_to,text,status,created_at)
               VALUES (%s,0,%s,%s,'published',%s) RETURNING id""",
            (author, reply_to, text, NOW)).fetchone()['id']
        attest_public_fixture(self.conn, identifier, NOW)
        return identifier

    def test_shared_timestamps_are_ordered_by_post_id_and_rule_is_stated(self):
        root = self.post('birch', 'root')
        replies = [self.post(author, 'reply %d' % n, root)
                   for n, author in enumerate(('cedar', 'hazel', 'cedar'))]
        other = self.post('hazel', 'second root')
        self.conn.commit()
        context = society_life.turn_context(self.conn, RULES, 'alder', now=NOW)
        square = context['public_square']
        # Threads by latest activity: the root with the newest post_id first.
        self.assertEqual([thread['post_id'] for thread in square], [other, root])
        shown = [reply['post_id'] for reply in square[1]['replies']]
        self.assertEqual(shown, sorted(shown))
        self.assertEqual(shown, replies[-2:])
        self.assertEqual({item['posted_at'] for item in founder_context.flatten(square)}, {square[0]['posted_at']})
        self.assertEqual(context['rules']['post_order'], founder_context.ORDER)
        self.assertIn('post_id', founder_context.ORDER)
        repeated = society_life.turn_context(self.conn, RULES, 'alder', now=NOW)['public_square']
        self.assertEqual(repeated, square)
        system, _ = prompts.turn(context)
        self.assertIn('Order is given by post_id alone', system)

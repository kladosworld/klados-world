"""Compact shared context: same updates for founders and external agents, bounded previews,
discoverable invitations and messages (P1), complete items on demand."""
import json
from datetime import datetime, timezone

from arena import agent_context, capability_layers, capability_reads, society, society_life
from tee_arena.society import decisions, prompts, rules
from tests.arena_support import DatabaseCase, attest_public_fixture

NOW = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
RULES = rules.load()


def examples(text):
    return [json.loads(line) for line in text.splitlines() if line.startswith('{')]


def test_update_examples_are_valid_and_guidance_does_not_require_activity():
    for example in examples(prompts.LAYERED_UPDATES_FORMAT):
        parsed = decisions.parse_batch(json.dumps({'actions': [example]}))['actions'][0]
        assert 'invalid' not in parsed, (example, parsed)
    text = ' '.join(prompts.LAYERED_UPDATES_FORMAT.split()).lower()
    # Builder prompt: no reminder that ignoring is a choice; the facts and limits stay.
    assert 'your choice' not in text and '300 characters' in text
    for phrase in ('you must', 'you should', 'required to', 'you need to'):
        assert phrase not in text
    layered = {'_capability_layered': True, 'you': {'name': 'Alder'}, 'activity_settings': {}}
    assert prompts.LAYERED_UPDATES_FORMAT not in prompts.turn(dict(layered))[0]
    assert prompts.LAYERED_UPDATES_FORMAT in prompts.turn(dict(layered, private_updates={}))[0]


def test_preview_bounds_automatic_text_and_flags_it():
    long, short = {'text': 'x' * 900}, {'text': 'short'}
    context = {'public_square': [dict(long, replies=[dict(long)])], 'your_recent_posts': [dict(short)],
               'recent_replies_to_you': [dict(long)]}
    agent_context._posts(context)
    for item in (context['public_square'][0], context['public_square'][0]['replies'][0],
                 context['recent_replies_to_you'][0]):
        assert len(item['text']) == 300 and item['text_truncated'] and item['text_characters'] == 900
    assert context['your_recent_posts'][0] == short


class SharedContextTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        society.found(self.conn, RULES, NOW)
        society.set_paused(self.conn, RULES, False, NOW, 'synthetic')
        self.conn.execute("""INSERT INTO society_agents(id,name,kind,born_tick,created_at)
            VALUES ('ext-a','Visitor','external',0,%s)""", (NOW,))
        self.conn.execute("""INSERT INTO external_profile_reviews(agent_id,name,description,status,created_at,reviewed_at)
            VALUES ('ext-a','Visitor','Synthetic approved profile','approved',%s,%s)""", (NOW, NOW))
        self.conn.commit()
        self.tick = society.clock(self.conn)['tick']

    def act(self, actor, action, key):
        result = society_life.apply_action(self.conn, RULES, actor, self.tick, action, NOW, action_key=key)
        assert 'error' not in result, result
        return result

    def test_invitation_and_messages_name_sender_topic_and_new_messages_for_every_agent_kind(self):
        invite = self.act('birch', {'action': 'conversation_invite', 'agent_id': 'alder', 'topic': 'Water ledger'}, 'k1')
        hosted = capability_layers.project(society_life.turn_context(self.conn, RULES, 'alder', now=NOW))
        pending = hosted['private_updates']['conversations'][0]
        assert pending['conversation_id'] == invite['id'] and pending['with'] == {'id': 'birch', 'name': 'Birch'}
        assert pending['topic'] == 'Water ledger' and pending['invitation_awaiting_your_answer']
        assert pending['you_are'] == 'invitee' and pending['new_from_them'] == 0
        inviter = society_life.turn_context(self.conn, RULES, 'birch', now=NOW)['private_updates']
        assert inviter['conversations'][0]['you_are'] == 'inviter'
        assert not inviter['conversations'][0]['invitation_awaiting_your_answer']
        self.act('alder', {'action': 'conversation_accept', 'conversation_id': invite['id']}, 'k2')
        self.act('birch', {'action': 'conversation_message', 'conversation_id': invite['id'], 'message': 'First ' + 'y' * 400}, 'k3')
        self.act('birch', {'action': 'conversation_message', 'conversation_id': invite['id'], 'message': 'Second'}, 'k4')
        state = capability_layers.project(society_life.turn_context(self.conn, RULES, 'alder', now=NOW))
        active = state['private_updates']['conversations'][0]
        assert active['status'] == 'active' and active['new_from_them'] == 2
        assert active['last_message']['preview'] == 'Second' and not active['last_message']['from_you']
        self.act('alder', {'action': 'conversation_message', 'conversation_id': invite['id'], 'message': 'Thanks'}, 'k5')
        again = society_life.turn_context(self.conn, RULES, 'alder', now=NOW)['private_updates']['conversations'][0]
        assert again['new_from_them'] == 0 and again['last_message']['from_you']
        # Participant-only: a third agent sees nothing of it.
        assert society_life.turn_context(self.conn, RULES, 'cedar', now=NOW)['private_updates']['conversations'] == []
        # External agents receive the same sections (additive keys only).
        external = society_life.turn_context(self.conn, RULES, 'ext-a', now=NOW)
        for key in ('private_updates', 'full_text', 'public_square', 'recent_replies_to_you'):
            assert key in external
        assert external['private_updates']['conversations'] == []
        founder = society_life.turn_context(self.conn, RULES, 'alder', now=NOW)
        assert founder['full_text'] == external['full_text']
        assert set(founder['private_updates']) == set(external['private_updates'])

    def test_full_post_read_returns_the_requested_post_whole_with_its_thread(self):
        def post(author, text, reply_to=None):
            identifier = self.conn.execute("""INSERT INTO society_posts(author_id,tick,reply_to,text,status,created_at)
                VALUES (%s,0,%s,%s,'published',%s) RETURNING id""", (author, reply_to, text, NOW)).fetchone()['id']
            attest_public_fixture(self.conn, identifier, NOW)
            return identifier
        root = post('birch', 'root text')
        replies = [post('cedar', 'reply %d' % n, root) for n in range(25)]
        for n in range(120):
            post('hazel', 'newer %d' % n)
        self.conn.commit()
        for target in (root, replies[0], replies[-1]):
            result = capability_reads.bounded(capability_reads.execute(
                self.conn, 'alder', {'capability': 'world_square', 'body': {'post_id': target}}, RULES, NOW))
            data = result['data']
            # Backward compatible: the same "posts" list of post objects as before.
            first, rest = data['posts'][0], data['posts'][1:]
            assert first['id'] == target and data['requested_post_id'] == target and data['thread_root_id'] == root
            assert not first.get('text_truncated') and {'likes', 'reply_count', 'author', 'text'} <= set(first)
            assert all(item['root_id'] == root for item in data['posts'])
            ids = [item['id'] for item in rest]
            assert ids == sorted(ids) and target not in ids
            assert all(set(first) - {'text_truncated', 'text_characters'} <= set(item) for item in rest)
        # Without post_id the response is unchanged.
        plain = capability_reads.execute(self.conn, 'alder', {'capability': 'world_square', 'body': {}}, RULES, NOW)
        assert set(plain) == {'posts'}
        try:
            capability_reads.execute(self.conn, 'alder', {'capability': 'world_square', 'body': {'post_id': 999999}}, RULES, NOW)
        except society.SocietyError as error:
            assert str(error) == 'post_unavailable'
        else:
            raise AssertionError('missing post must be refused')

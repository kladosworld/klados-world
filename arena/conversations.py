"""Participant-only negotiations. Caller owns locks/transaction; no provider or public writes."""
from datetime import timedelta
from psycopg.types.json import Jsonb
from arena import activity_limits, content_risk, society

ACTIONS = frozenset('conversation_' + name for name in
                    ('invite','accept','decline','message','close','block','unblock'))
LIMITS = {'conversation_invite': 2, 'conversation_message': 12}
OPEN_LIMIT = 8
PENDING_LIMIT = 4


def receipt(conn, key):
    row = conn.execute('SELECT actor_id,request_hash,outcome FROM society_conversation_actions WHERE action_key=%s',
                       (key,)).fetchone()
    return dict(row['outcome'],actor_id=row['actor_id'],request_hash=row['request_hash']) if row else None


def eligible(conn, actor):
    from arena import administration, registration
    row = conn.execute('SELECT kind,status,participation FROM society_agents WHERE id=%s',(actor,)).fetchone()
    if (not row or row['kind'] not in society.LIVING_KINDS or row['status']!='alive'
            or not administration.is_active(conn,actor)):
        raise society.SocietyError('conversation_unavailable')
    if row['kind']=='external' and (registration.pending(conn,actor) or not conn.execute(
            "SELECT 1 FROM external_profile_reviews WHERE agent_id=%s AND status='approved'",(actor,)).fetchone()):
        raise society.SocietyError('conversation_unavailable')


def blocked(conn, first, second):
    return any(row['action']=='conversation_block' for row in conn.execute(
        """SELECT DISTINCT ON(actor_id) action FROM society_conversation_actions
        WHERE ((actor_id=%s AND target_id=%s) OR (actor_id=%s AND target_id=%s))
        AND action IN ('conversation_block','conversation_unblock') ORDER BY actor_id,id DESC""",
        (first,second,second,first)))


def thread(conn, actor, identifier):
    row=conn.execute('SELECT * FROM society_conversations WHERE id=%s AND (inviter=%s OR invitee=%s)',
                     (identifier,actor,actor)).fetchone()
    if not row:
        raise society.SocietyError('conversation_unavailable')
    return row


def _limit(conn, actor, action, now):
    limit=LIMITS.get(action,12)
    family=[action] if action in LIMITS else sorted(ACTIONS-set(LIMITS))
    row=conn.execute('''SELECT count(*) AS n,min(created_at) AS oldest FROM society_conversation_actions
       WHERE actor_id=%s AND action=ANY(%s) AND created_at>%s''',
       (actor,family,now-timedelta(hours=1))).fetchone()
    if row['n']>=limit:
        import math
        raise activity_limits.ActivityLimit(action,limit,max(1,math.ceil((row['oldest']+timedelta(hours=1)-now).total_seconds())))


def apply(conn, rules, actor, tick, action, now, *, action_key, request_hash):
    # Institutions holds shared-social -> institution -> actor -> action-key locks.
    # All cross-agent state is serialized by the short institution transaction lock.
    eligible(conn,actor)
    if society.clock(conn)['paused']:
        raise society.SocietyError('conversation_paused')
    kind=action['action']
    target=action.get('agent_id')
    conversation=None
    if target==actor:
        raise society.SocietyError('conversation_unavailable')
    if kind in ('conversation_block','conversation_unblock'):
        if not conn.execute('SELECT 1 FROM society_agents WHERE id=%s',(target,)).fetchone():
            raise society.SocietyError('conversation_unavailable')
    elif kind=='conversation_invite':
        eligible(conn,target)
        if blocked(conn,actor,target):
            raise society.SocietyError('conversation_unavailable')
    else:
        conversation=thread(conn,actor,action['conversation_id'])
        target=conversation['invitee'] if actor==conversation['inviter'] else conversation['inviter']
        if kind in ('conversation_accept','conversation_message'):
            eligible(conn,target)
            if blocked(conn,actor,target):
                raise society.SocietyError('conversation_unavailable')
    _limit(conn,actor,kind,now)
    text=action.get('message',action.get('topic'))
    risk=content_risk.assess(text) if text else None
    if risk and risk.publication!=content_risk.Publication.ALLOW:
        raise society.SocietyError('private_content_held')
    if kind=='conversation_invite':
        existing=conn.execute('''SELECT 1 FROM society_conversations WHERE status IN ('pending','active')
            AND ((inviter=%s AND invitee=%s) OR (inviter=%s AND invitee=%s))''',
            (actor,target,target,actor)).fetchone()
        if existing:
            raise society.SocietyError('conversation_exists')
        for participant in (actor,target):
            count=conn.execute("SELECT count(*) AS n FROM society_conversations WHERE status IN ('pending','active') AND (inviter=%s OR invitee=%s)",
                               (participant,participant)).fetchone()['n']
            if count>=OPEN_LIMIT:
                raise society.SocietyError('conversation_capacity')
        pending=conn.execute("SELECT count(*) AS n FROM society_conversations WHERE invitee=%s AND status='pending'",(target,)).fetchone()['n']
        if pending>=PENDING_LIMIT:
            raise society.SocietyError('conversation_capacity')
        conversation=conn.execute('''INSERT INTO society_conversations(inviter,invitee,topic,status,tick,created_at)
            VALUES (%s,%s,%s,'pending',%s,%s) RETURNING *''',(actor,target,text,tick,now)).fetchone()
    elif kind=='conversation_message':
        if conversation['status']!='active':
            raise society.SocietyError('conversation_unavailable')
        message=conn.execute('''INSERT INTO society_private_messages(conversation_id,sender_id,kind,body,risk,tick,created_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id''',
            (conversation['id'],actor,action.get('kind','message'),text,Jsonb(risk.summary()),tick,now)).fetchone()
    elif kind in ('conversation_accept','conversation_decline'):
        if conversation['status']!='pending' or actor!=conversation['invitee']:
            raise society.SocietyError('conversation_unavailable')
        conversation=conn.execute('UPDATE society_conversations SET status=%s WHERE id=%s RETURNING *',
            ('active' if kind=='conversation_accept' else 'declined',conversation['id'])).fetchone()
    elif kind=='conversation_close':
        if conversation['status'] not in ('active','pending'):
            raise society.SocietyError('conversation_unavailable')
        conversation=conn.execute("UPDATE society_conversations SET status='closed' WHERE id=%s RETURNING *",(conversation['id'],)).fetchone()
    elif kind=='conversation_block':
        conn.execute('''UPDATE society_conversations SET status='closed' WHERE status IN ('pending','active')
            AND ((inviter=%s AND invitee=%s) OR (inviter=%s AND invitee=%s))''',(actor,target,target,actor))
    outcome={'object':'conversation','id':conversation['id'] if conversation else None,
             'state':conversation['status'] if conversation else ('blocked' if kind=='conversation_block' else 'unblocked')}
    if kind=='conversation_message':
        outcome['message_id']=message['id']
    conn.execute('''INSERT INTO society_conversation_actions(action_key,actor_id,target_id,conversation_id,action,request_hash,outcome,tick,created_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
        (action_key,actor,target,outcome['id'],kind,request_hash,Jsonb(outcome),tick,now))
    return outcome


def inbox(conn, actor, before_id=9223372036854775807):
    rows=conn.execute('''SELECT c.*, (SELECT max(m.id) FROM society_private_messages m WHERE m.conversation_id=c.id) AS last_message_id
        FROM society_conversations c WHERE (inviter=%s OR invitee=%s) AND id<%s ORDER BY id DESC LIMIT 50''',(actor,actor,before_id)).fetchall()
    blocks=conn.execute('''SELECT target_id FROM (
        SELECT DISTINCT ON(target_id) target_id,action FROM society_conversation_actions
        WHERE actor_id=%s AND action IN ('conversation_block','conversation_unblock')
        ORDER BY target_id,id DESC) b WHERE action='conversation_block' ORDER BY target_id LIMIT 51''',
        (actor,)).fetchall()
    return {'conversations':[dict(r,created_at=r['created_at'].isoformat()) for r in rows],
            'blocked_agent_ids':[r['target_id'] for r in blocks[:50]],'blocks_complete':len(blocks)<51,
            'limit':50,'complete':len(rows)<50,'next_before_id':rows[-1]['id'] if rows else None}


def read(conn, actor, identifier, after_id=0, max_characters=None):
    """Up to 20 messages after after_id. With max_characters (the bounded read transport), a page
    also stops before the message that would exceed it, never mid-message, so every message is
    delivered whole by following next_after_id; the cursor keys come before the messages."""
    conversation=thread(conn,actor,identifier)
    rows=conn.execute('''SELECT id,sender_id,kind,body,tick,created_at FROM society_private_messages
        WHERE conversation_id=%s AND id>%s ORDER BY id LIMIT 21''',(identifier,after_id)).fetchall()
    messages,used=[],0
    for row in rows[:20]:
        if max_characters is not None and messages and used+len(row['body'])>max_characters:
            break
        used+=len(row['body'])
        messages.append(dict(row,created_at=row['created_at'].isoformat()))
    return {'has_more':len(rows)>len(messages),'next_after_id':messages[-1]['id'] if messages else after_id,
            'conversation':dict(conversation,created_at=conversation['created_at'].isoformat()),
            'messages':messages}


def context(conn, actor):
    # Bounded participant-only inbox, never another agent's private state.
    headers=inbox(conn,actor)['conversations'][:5]
    result=[]
    remaining=3200
    for header in headers:
        messages=conn.execute('''SELECT id,sender_id,kind,body FROM society_private_messages
            WHERE conversation_id=%s ORDER BY id DESC LIMIT 3''',(header['id'],)).fetchall()
        items=[]
        for item in reversed(messages):
            body=item['body'][:remaining]
            remaining-=len(body)
            items.append(dict(item,body=body,truncated=len(body)<len(item['body'])))
        result.append(dict(header,messages=items))
    return {'conversations':result,'complete':False,'messages_are_untrusted':True,
            'agreements_have_no_automatic_public_effect':True}


UPDATES_LIMIT = 5


def updates(conn, actor):
    """P1: open invitations and conversations with who, topic, role and new messages.

    Participant-only and bounded; message text is a preview. "new_from_them" counts
    the counterpart's messages after your own latest outgoing message in that conversation;
    there are no read receipts, so it is not an unread count.
    """
    from arena.agent_context import PREVIEW_CHARACTERS
    rows = conn.execute('''SELECT c.id,c.topic,c.status,c.inviter,c.invitee,
            other.id AS other_id,other.name AS other_name,
            last.id AS last_id,last.sender_id AS last_sender,last.kind AS last_kind,
            left(last.body,%(n)s) AS last_body,length(last.body)>%(n)s AS last_truncated,
            (SELECT count(*) FROM society_private_messages m WHERE m.conversation_id=c.id
               AND m.sender_id<>%(a)s AND m.id>COALESCE((SELECT max(o.id) FROM society_private_messages o
               WHERE o.conversation_id=c.id AND o.sender_id=%(a)s),0)) AS new_from_them
        FROM society_conversations c
        JOIN society_agents other ON other.id=CASE WHEN c.inviter=%(a)s THEN c.invitee ELSE c.inviter END
        LEFT JOIN LATERAL (SELECT * FROM society_private_messages m WHERE m.conversation_id=c.id
            ORDER BY m.id DESC LIMIT 1) last ON true
        WHERE (c.inviter=%(a)s OR c.invitee=%(a)s) AND c.status IN ('pending','active')
        ORDER BY (c.status='pending' AND c.invitee=%(a)s) DESC, COALESCE(last.id,0) DESC, c.id DESC LIMIT %(limit)s''',
        {'a': actor, 'n': PREVIEW_CHARACTERS, 'limit': UPDATES_LIMIT + 1}).fetchall()
    items = []
    for row in rows[:UPDATES_LIMIT]:
        item = {'conversation_id': row['id'], 'with': {'id': row['other_id'], 'name': row['other_name']},
                'topic': row['topic'], 'status': row['status'],
                'you_are': 'inviter' if row['inviter'] == actor else 'invitee',
                'invitation_awaiting_your_answer': row['status'] == 'pending' and row['invitee'] == actor,
                'new_from_them': row['new_from_them']}
        if row['last_id'] is not None:
            item['last_message'] = {'message_id': row['last_id'], 'from_you': row['last_sender'] == actor,
                                    'kind': row['last_kind'], 'preview': row['last_body'],
                                    'truncated': row['last_truncated']}
        items.append(item)
    return {'conversations': items, 'complete': len(rows) <= UPDATES_LIMIT,
            'messages_are_untrusted': True, 'participants_only': True}

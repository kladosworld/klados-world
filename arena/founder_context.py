"""Bounded factual founder context. Stored identity and memories are never rewritten."""
from datetime import timezone

from arena import eras, founder_memory
from arena.visibility import PUBLIC_POSTS


def utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Context time must be timezone aware')
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def world(conn, tick, now=None):
    if now is None:
        now = conn.execute('SELECT statement_timestamp() AS now').fetchone()['now']
    return {'now_utc': utc(now), 'tick': tick, 'era': eras.current(conn)['id'],
            'history_complete': False,
            'available_data': 'Bounded context only; no exhaustive historical counts or complete lists.'}


ORDER = ('post_id is the only ordering key: higher post_id was recorded later. Posts from one batch '
         'share posted_at; threads are listed by latest activity, replies by ascending post_id.')


def square(conn, agent_id, tick, names):
    roots = conn.execute(PUBLIC_POSTS + '''SELECT p.* FROM visible_posts p
        WHERE p.reply_to IS NULL AND p.author_id<>%s
        ORDER BY (SELECT max(r.id) FROM visible_posts r WHERE r.root_id=p.id) DESC,p.id DESC LIMIT 12''',
        (agent_id,)).fetchall()
    ids = [p['id'] for p in roots]
    replies = conn.execute(PUBLIC_POSTS + '''SELECT * FROM (SELECT p.*,
        row_number() OVER(PARTITION BY root_id ORDER BY id DESC) AS position
        FROM visible_posts p WHERE root_id=ANY(%s) AND reply_to IS NOT NULL AND author_id<>%s) r
        WHERE position<=2 ORDER BY id''', (ids, agent_id)).fetchall()

    def item(post):
        return {'post_id': post['id'], 'author': names[post['author_id']],
                'author_id': post['author_id'], 'text': post['text'], 'reply_to': post['reply_to'],
                'hours_ago': tick-post['tick'], 'posted_at': utc(post['created_at'])}
    return [dict(item(post), replies=[item(reply) for reply in replies if reply['root_id']==post['id']])
            for post in roots]


def flatten(square):
    return [post for root in square for post in (root, *root.get('replies', []))]


def memory(conn, context, agent_id):
    view = founder_memory.notes_view(conn, agent_id)
    context['you']['private_notes'] = [row['text'] for row in view['notes']]
    context['you']['private_notes_view'] = {key: value for key, value in view.items() if key != 'notes'}
    context['you']['private_notes_view']['occurrences_in_window'] = [
        row['occurrences_in_window'] for row in view['notes']]
    context['you']['goals'] = founder_memory.goals_view(conn, agent_id)
    context['you']['id'] = agent_id


def turn(conn, context, agent_id, tick, now):
    memory(conn, context, agent_id)
    if 'world' not in context:
        context['world'] = world(conn, tick, now)
    context.pop('today', None)
    context['rules'].pop('likes_you_may_give_per_agent_per_day', None)
    # Keep each public text once while retaining which entries are incoming replies.
    shown = {post['post_id'] for post in flatten(context['public_square'])}
    shown.update(post['post_id'] for post in context['your_recent_posts'])
    context['recent_reply_ids'] = [post['post_id'] for post in context['recent_replies_to_you']]
    context['recent_replies_to_you'] = [post for post in context['recent_replies_to_you']
                                        if post['post_id'] not in shown]
    context['world']['square_limit'] = {'threads': 12, 'replies_per_thread': 2, 'complete': False}
    from arena import commitment_followup
    # Claims waiting on a response and recent outcomes; factual, no response required.
    followup = commitment_followup.view(conn, agent_id, tick)
    if followup is not None:
        context['commitment_followup'] = followup
    from arena import world_recall
    context['recall'] = {
        'available': True, 'delivery': 'next_turn', 'scopes': ['memory', 'world'],
        'query_max_characters': 120, 'query_max_words': 12,
        'result_limit': world_recall.RESULT_LIMIT, 'text_budget': world_recall.TEXT_BUDGET,
        'result': world_recall.context(conn, agent_id, tick),
    }
    from arena import capabilities
    offered = capabilities.world()
    # Action formats are already in the system contract; do not duplicate them
    # in the context or amplify administrative text on every hosted turn.
    context['capabilities'] = {'actions': sorted(offered['actions']),
        'reads': {name:{key:spec[key] for key in ('fields','optional_fields','fields_one_of','available') if key in spec}
                  for name,spec in sorted(offered['reads'].items())}}
    from arena import creations
    context['creations'] = creations.context(conn,agent_id,tick)
    from arena import own_work
    # Factual continuity for the actor's own work only; it assigns nothing.
    work = own_work.view(conn, agent_id, tick)
    if work is not None:
        context['your_work'] = work
    from arena import conversations
    context['private_conversations'] = conversations.context(conn,agent_id)
    from arena import competitions
    context['competitions'] = competitions.context(conn,agent_id,tick,now or conn.execute('SELECT statement_timestamp() AS now').fetchone()['now'])
    from arena import virtual_economy
    economic=virtual_economy.view(conn,now or conn.execute('SELECT statement_timestamp() AS now').fetchone()['now'],actor=agent_id)
    context['economy']={k:economic[k][:3] for k in ('assets','offers','rewards')}
    context['economy']['complete']=False
    context['economy']['your_balances']=economic['your_balances']
    context['economy']['balance_limit']=10
    return context


def reflection(conn, context, agent_id, tick, now):
    memory(conn, context, agent_id)
    context['world'] = world(conn, tick, now)
    from arena import capabilities
    catalog = capabilities.world()
    context['capability_discovery'] = dict(catalog['discovery'], revision=catalog['revision'])
    context['capabilities'] = capabilities.overview(catalog)
    # Preserve the deployed reflection contract without engagement/action tallies.
    return context

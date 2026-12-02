"""Bounded factual founder views. No new tools, permissions or inferred memories."""
from datetime import timezone

from arena import eras, founder_memory
from arena.visibility import PUBLIC_POSTS


def utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('Context time must be timezone aware')
    return value.astimezone(timezone.utc).isoformat().replace('+00:00','Z')


def world(conn,tick,now=None):
    if now is None:
        now=conn.execute('SELECT statement_timestamp() AS now').fetchone()['now']
    return {'now_utc':utc(now),'tick':tick,'era':eras.current(conn)['id'],
            'history_complete':False,
            'available_data':'Bounded context only; no historical count or complete-list query tool.'}


def square(conn,agent_id,tick,names):
    roots=conn.execute(PUBLIC_POSTS+'''SELECT p.*,
        (SELECT count(*) FROM visible_likes l WHERE l.post_id=p.id) AS likes
        FROM visible_posts p WHERE p.reply_to IS NULL AND p.author_id<>%s
        ORDER BY (SELECT max(r.id) FROM visible_posts r WHERE r.root_id=p.id) DESC,p.id DESC LIMIT 12''',
        (agent_id,)).fetchall()
    ids=[p['id'] for p in roots]
    replies=conn.execute(PUBLIC_POSTS+'''SELECT * FROM (SELECT p.*,
        row_number() OVER(PARTITION BY root_id ORDER BY id DESC) AS position,
        (SELECT count(*) FROM visible_likes l WHERE l.post_id=p.id) AS likes
        FROM visible_posts p WHERE root_id=ANY(%s) AND reply_to IS NOT NULL AND author_id<>%s) r
        WHERE position<=2 ORDER BY id''',(ids,agent_id)).fetchall()
    def item(p):
        return {'post_id':p['id'],'author':names[p['author_id']],'author_id':p['author_id'],
                'text':p['text'],'reply_to':p['reply_to'],'likes':p['likes'],
                'hours_ago':tick-p['tick'],'posted_at':utc(p['created_at'])}
    return [dict(item(p),replies=[item(r) for r in replies if r['root_id']==p['id']]) for p in roots]


def flatten(square):
    return [p for root in square for p in (root,*root.get('replies',[]))]


def memory(conn,context,agent_id):
    view=founder_memory.notes_view(conn,agent_id)
    context['you']['private_notes']=[r['text'] for r in view['notes']]
    context['you']['private_notes_view']={k:v for k,v in view.items() if k!='notes'}
    context['you']['private_notes_view']['occurrences_in_window']=[r['occurrences_in_window'] for r in view['notes']]
    context['you']['goals']=founder_memory.goals_view(conn,agent_id)
    context['you']['id']=agent_id


def turn(conn,context,agent_id,tick,others,now):
    memory(conn,context,agent_id)
    context['world']=world(conn,tick,now)
    context.pop('today',None)
    context['other_agents']=[{'id':r['id'],'name':r['name'],
        'active':r['status']=='alive' and r['participation']=='active'} for r in others]
    for peer,row in zip(context['relationships'],others):
        peer['id']=row['id']
        peer.pop('liked',None);peer.pop('liked_by',None)
    for p in context['your_recent_posts']:
        p['likes']=sum(p['likes'].values())
    context['world']['square_limit']={'threads':12,'replies_per_thread':2,'complete':False}
    return context


def reflection(conn,context,agent_id,tick,first,last,now):
    memory(conn,context,agent_id)
    context['world']=world(conn,tick,now)
    rows=conn.execute(f'''SELECT action,status,private FROM society_turns WHERE agent_id=%s
        AND tick BETWEEN %s AND %s AND tick>{eras.START_TICK} ORDER BY tick LIMIT 24''',
        (agent_id,first,last)).fetchall()
    counts={};refused=0;unknown=0;pending=0
    for r in rows:
        if r['action']=='batch':
            outcomes=r['private'].get('outcomes')
            if not isinstance(outcomes,list):
                unknown+=1;continue
        elif r['status']=='done':
            outcomes=[{'action':r['action']}]
        else:
            refused+=1;continue
        for outcome in outcomes:
            if 'error' in outcome:
                refused+=1
            elif outcome.get('state') in ('pending','pending_clearance','withheld'):
                pending+=1
            else:
                action=outcome['action'];counts[action]=counts.get(action,0)+1
    context['the_day']['your_actions']=counts
    context['the_day']['action_outcome_coverage']={'unknown_turns':unknown,'refused':refused,'pending_clearance':pending}
    context['the_day']['likes_received'].pop('from_people',None)
    for p in context['the_day']['your_posts']:
        p['likes']=sum(p['likes'].values())
    return context

"""Durable founder decisions. One paid decision, one atomic batch with per-item savepoints."""
from psycopg.types.json import Jsonb

from arena import society, society_life


def save(conn, agent_id, tick, decision, settings, charged, origin, *, recall=None, capability_state=None,
         read_delivered=None, read_outcome=None):
    private = {'batch_version': 1, 'phase': 'ready', 'decision': decision,
               'settings': settings, 'origin': origin}
    if recall is not None:
        private['recall'] = recall  # Count-only read evidence, never retrieved content.
    if capability_state is not None:
        private['capability_state'] = capability_state  # Trusted transport metadata, not agent-authored memory.
    if read_delivered is not None:
        # Name/offset/revision of a delivered static capability_help page; never its content.
        private['capability_read_delivered'] = read_delivered
    if read_outcome is not None:
        # Fixed status/capability/error codes of this turn's hosted read delivery.
        private['capability_read_outcome'] = read_outcome
    changed = conn.execute('''UPDATE society_turns SET private=private || %s::jsonb, charged_microusd=%s
        WHERE agent_id=%s AND tick=%s AND status='claimed'
        AND private IN ('{}'::jsonb, '{"capability_read_attempted":true}'::jsonb)
        RETURNING agent_id''', (Jsonb(private), charged, agent_id, tick)).fetchone()
    if changed is None:
        raise society.SocietyError('turn_not_claimed')


def execute(conn, rules, agent_id, tick, now):
    """Caller commits outcomes and effects together. Never calls an inference provider."""
    from arena import operation_locks
    operation_locks.social(conn)
    # Inspect the durable decision without locking rows, then take hierarchy locks.
    pending = conn.execute('SELECT private FROM society_turns WHERE agent_id=%s AND tick=%s',
                           (agent_id, tick)).fetchone()
    from tee_arena.society.decisions import INSTITUTION_ACTIONS
    if pending and any(a.get('action') in INSTITUTION_ACTIONS
                       for a in pending['private'].get('decision', {}).get('actions', [])):
        operation_locks.institutions(conn)
    clock = society.clock(conn)
    turn = conn.execute('''SELECT * FROM society_turns WHERE agent_id=%s AND tick=%s
        FOR UPDATE''', (agent_id, tick)).fetchone()
    if turn is None or turn['status'] != 'claimed' or turn['private'].get('phase') != 'ready':
        return None
    private = dict(turn['private'])
    from tee_arena import paid_control
    if clock['paused'] or paid_control.killed():
        return None
    if clock['tick'] != tick:
        private.update(phase='expired', error='tick_expired')
        conn.execute('''UPDATE society_turns SET status='failed', action='rest', private=%s
            WHERE agent_id=%s AND tick=%s''', (Jsonb(private), agent_id, tick))
        return 'failed'
    limits = private['settings']['values']
    try:
        society_life._alive_agent(conn, agent_id, acting=True)
    except society.SocietyError:
        private.update(phase='expired', error='participation_unavailable')
        conn.execute('''UPDATE society_turns SET status='failed', action='rest', private=%s
            WHERE agent_id=%s AND tick=%s''', (Jsonb(private), agent_id, tick))
        return 'failed'
    outcomes = []
    for index, action in enumerate(private['decision']['actions']):
        if 'invalid' in action:
            outcomes.append({'action': 'rest', 'error': 'reply_' + action['invalid']})
        else:
            outcomes.append(society_life.apply_action(conn, rules, agent_id, tick, action, now,
                action_key=f'turn:{agent_id}:{tick}:{index}', post_origin=private['origin'],
                limits={name: limits[name] for name in ('post', 'reply', 'like', 'institution', 'vote')
                        if name in limits}))
    # A single envelope note, not one copy for each action. Verify participation even for []/notes.
    note = private['decision'].get('note')
    if note:
        conn.execute('INSERT INTO society_notes (agent_id,tick,text,created_at) VALUES (%s,%s,%s,%s)',
                     (agent_id, tick, note, now))
    from arena import founder_memory
    goal_error = founder_memory.apply(conn,agent_id,private['decision'],tick,now,f'turn:{tick}')
    if goal_error:
        private['goal_error'] = goal_error
    private.update(phase='done', outcomes=outcomes)
    conn.execute('''UPDATE society_turns SET status='done', action=%s, private=%s
        WHERE agent_id=%s AND tick=%s''',
        ('batch' if outcomes else 'rest', Jsonb(private), agent_id, tick))
    return 'done'


def recoverable(conn):
    return [(row['agent_id'], row['tick']) for row in conn.execute('''SELECT agent_id,tick
        FROM society_turns WHERE status='claimed' AND private->>'phase'='ready'
        ORDER BY tick,agent_id''')]

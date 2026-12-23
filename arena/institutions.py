"""Institution contract boundary. Caller owns the transaction; no paid calls.

W0 implements initial charter intake/clearance and private trust. W1/W2 supply the
other executors. Unsupported effects/actions fail closed, never pretend success.
"""
import hashlib
import json

from psycopg.types.json import Jsonb

from arena import activity_limits, activity_settings, society
from arena import institution_governance, institution_commitments
from tee_arena.society import decisions

EFFECT_ALLOWLIST = frozenset(decisions.PROPOSAL_EFFECTS)
ACTIONS = frozenset(decisions.INSTITUTION_ACTIONS)


def require_effect(kind):
    """Scope gate for W1: never dynamically dispatch arbitrary names or payload SQL."""
    if kind not in EFFECT_ALLOWLIST:
        raise society.SocietyError('institution_effect_forbidden')
    return kind


def _hash(action):
    return hashlib.sha256(json.dumps(action, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _active(conn, agent_id):
    from arena import administration
    row = conn.execute('SELECT kind,status,participation FROM society_agents WHERE id=%s',
                       (agent_id,)).fetchone()
    if row is None or row['kind'] not in society.LIVING_KINDS or row['status'] != 'alive':
        raise society.SocietyError('not_alive')
    if not administration.is_active(conn, agent_id, lock=True):
        raise society.SocietyError('not_alive')


def _receipt(conn, action_key):
    from arena import virtual_economy
    economic=virtual_economy.receipt(conn,action_key)
    if economic:return economic
    from arena import competitions
    competition=competitions.receipt(conn,action_key)
    if competition:
        return competition
    from arena import conversations
    private = conversations.receipt(conn, action_key)
    if private:
        return private
    from arena import creations
    artifact = creations.receipt(conn, action_key)
    if artifact:
        return artifact
    row = conn.execute('''SELECT i.actor_id,i.request_hash,i.object_kind AS object,i.object_id AS id,
        CASE WHEN i.object_kind='organization' AND i.action='org_found' THEN o.status
             WHEN i.object_kind='proposal' THEN p.status
             WHEN i.object_kind='commitment' THEN c.status
             WHEN i.object_kind='case' THEN k.status
             WHEN i.object_kind='case_entry' THEN e.clearance
             WHEN i.clearance='cleared' THEN 'joined'
             WHEN i.clearance='pending' THEN 'pending_clearance' ELSE i.clearance END AS state
        FROM society_institution_texts i LEFT JOIN society_organizations o
        ON i.object_kind='organization' AND o.id=i.object_id
        LEFT JOIN society_proposals p ON i.object_kind='proposal' AND p.id=i.object_id
        LEFT JOIN society_commitments c ON i.object_kind='commitment' AND c.id=i.object_id
        LEFT JOIN society_cases k ON i.object_kind='case' AND k.id=i.object_id
        LEFT JOIN society_case_entries e ON i.object_kind='case_entry' AND e.id=i.object_id
        WHERE i.action_key=%s
        UNION ALL SELECT from_id,request_hash,'trust',id,'private'
        FROM society_trust WHERE action_key=%s''', (action_key, action_key)).fetchone()
    return row or institution_governance.receipt(conn, action_key) or institution_commitments.receipt(conn, action_key)


def apply(conn, rules, agent_id, tick, action, now, *, action_key, origin, limits):
    """Validated, per-agent serialized, idempotent executor contract for all streams."""
    from arena import operation_locks
    operation_locks.institutions(conn)
    try:
        action = decisions.validate_institution(action)
    except decisions.DecisionError:
        return {'error': 'invalid_institution_action'}
    if not rules.persistent:
        return {'error': 'institutions_require_rules_v2'}
    if not isinstance(action_key, str) or not 1 <= len(action_key) <= 200:
        return {'error': 'invalid_action_key'}
    # Same ordering as ordinary actions. Explicit action identity lock also prevents
    # cross-agent reuse of one key racing across the two receipt tables.
    conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                 (activity_limits.LOCK_NAMESPACE, agent_id))
    conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))', (73423209, action_key))
    _active(conn, agent_id)
    previous = _receipt(conn, action_key)
    request_hash = _hash(action)
    if previous:
        if previous['actor_id'] != agent_id or previous['request_hash'] != request_hash:
            return {'error': 'idempotency_conflict'}
        return {key: previous[key] for key in ('object', 'id', 'state', 'version_id', 'message_id', 'entry_id', 'submission_id', 'result_id', 'case_id', 'asset_id', 'offer_id', 'reward_id') if key in previous}
    from arena import conversations
    if action['action'] in conversations.ACTIONS:
        return conversations.apply(conn,rules,agent_id,tick,action,now,
                                   action_key=action_key,request_hash=request_hash)
    from arena import competitions
    selected = (activity_settings.effective(conn, tick)['values'] if limits is None
                else dict(activity_settings.DEFAULTS, **limits))
    activity_limits.check(conn, rules, agent_id, 'vote' if action['action']=='vote' else 'institution', now, limits=selected)
    from arena import virtual_economy
    if action['action'] in virtual_economy.ACTIONS:
        result=virtual_economy.apply(conn,rules,agent_id,tick,action,now,action_key=action_key,request_hash=request_hash)
    elif action['action'] in competitions.ACTIONS:
        result=competitions.apply(conn,rules,agent_id,tick,action,now,action_key=action_key,request_hash=request_hash)
    elif action['action'].startswith('artifact_'):
        from arena import creations
        result = creations.apply(conn,rules,agent_id,tick,action,now,action_key=action_key,
                                 origin=origin,request_hash=request_hash)
    elif action['action'] == 'trust':
        result = _trust(conn, agent_id, tick, action, now, action_key, request_hash)
    elif action['action'] == 'org_found':
        result = _found(conn, rules, agent_id, tick, action, now, action_key, request_hash, origin)
    else:
        executor = institution_governance if action['action'] in institution_governance.ACTIONS else institution_commitments
        result = executor.apply(conn, rules, agent_id, tick, action, now,
            action_key=action_key, origin=origin, request_hash=request_hash)
    if 'error' not in result and result.get('state') not in ('pending', 'pending_clearance', 'withheld'):
        from arena import lifecycle
        lifecycle.touch(conn, agent_id, now)
    return result


def _trust(conn, agent, tick, action, now, key, request_hash):
    from arena import content_risk
    if action['agent_id'] == agent:
        return {'error': 'own_trust'}
    target = conn.execute('SELECT kind FROM society_agents WHERE id=%s', (action['agent_id'],)).fetchone()
    if target is None or target['kind'] not in society.LIVING_KINDS:
        return {'error': 'no_such_agent'}
    # Risk classification is private metadata. It NEVER inserts a post, finding,
    # public event or provider request, and cannot leak through review_queue.
    reason = action.get('reason')
    risk = content_risk.assess(reason or '').summary()
    row = conn.execute('''INSERT INTO society_trust
        (from_id,to_id,stance,reason_text,risk,tick,created_at,action_key,request_hash)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id''',
        (agent, action['agent_id'], action['stance'], reason, Jsonb(risk), tick, now, key, request_hash)).fetchone()
    return {'object': 'trust', 'id': row['id'], 'state': 'private'}


def _found(conn, rules, agent, tick, action, now, key, request_hash, origin):
    text = action['name'] + '\n' + action['charter']
    row = conn.execute('''INSERT INTO society_organizations
        (name,charter_text,join_policy,default_rule,created_by,created_tick)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING id''',
        (action['name'], action['charter'], action['join_policy'], Jsonb(action['default_rule']), agent, tick)).fetchone()
    object_id = row['id']
    submit_text(conn, rules, agent, tick, action, 'organization', object_id, text, now,
                action_key=key, origin=origin, request_hash=request_hash)
    state = conn.execute('SELECT status FROM society_organizations WHERE id=%s', (object_id,)).fetchone()['status']
    return {'object': 'organization', 'id': object_id, 'state': state}


def submit_text(conn, rules, agent, tick, action, object_kind, object_id, text, now, *,
                action_key, origin, request_hash):
    """Shared W1/W2 text intake; authorizing executor creates its object first.

    Full text, provenance, object linkage, quota identity and initial moderation
    share the caller's transaction. Deferred DB guards verify owner/link integrity.
    """
    from arena import society_moderation
    action = decisions.validate_institution(action)
    _active(conn, agent)
    # A publication carries its creation title, a newline and the body.
    maximum = {'org_found': 2061, 'artifact_publish': 60 + 1 + decisions.MAX_CREATION_BODY}.get(action['action'], 2000)
    if not isinstance(text, str) or not 1 <= len(text) <= maximum:
        raise society.SocietyError('institution_text_limit')
    external = conn.execute('SELECT kind FROM society_agents WHERE id=%s', (agent,)).fetchone()['kind'] == 'external'
    if external:
        society_moderation.admit_external(conn, agent)
    post = conn.execute('''INSERT INTO society_posts(author_id,tick,text,created_at)
        VALUES (%s,%s,%s,%s) RETURNING id''', (agent, tick, text, now)).fetchone()['id']
    if external:
        society_moderation.external_pending(conn, post, now)
    conn.execute('''INSERT INTO society_institution_texts
        (post_id,object_kind,object_id,actor_id,action,action_key,request_hash,tick,created_at,intent)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
        (post, object_kind, object_id, agent, action['action'], action_key, request_hash, tick, now,
         Jsonb({'public_text': text, 'action': action})))
    # Check now as well as at commit: a programming error cannot spend moderation
    # budget or expose a text before its author/object association is verified.
    conn.execute('SELECT society_check_institution_text(%s)', (post,))
    if origin is not None:
        conn.execute('INSERT INTO society_post_origins(post_id,origin,created_at) VALUES (%s,%s,%s)',
                     (post, origin, now))
    # Founders use existing publish/selective-review policy. Externals retain
    # prepublication screening; the existing worker processes the pending row.
    kind = conn.execute('SELECT kind FROM society_agents WHERE id=%s', (agent,)).fetchone()['kind']
    if kind == 'founder':
        society_moderation.initial_gate(conn, rules, post, text, now)
        # Institutional effects/public text require clearance, not merely an
        # optional publish-first selection. Keep the existing reviewer/queue.
        conn.execute('''UPDATE society_posts SET status='pending' WHERE id=%s AND status='published'
            AND EXISTS (SELECT 1 FROM society_institution_texts WHERE post_id=%s AND clearance<>'cleared')''',
            (post, post))
    return post


def on_text_status(conn, rules, post_id, status, now):
    """Transactional clearance callback. Review-pending/flagged is not clearance.

    W1/W2 must extend by explicit object_kind branches, never user-provided SQL.
    Reopening a held object after review retains its history and stable identity.
    """
    from arena import operation_locks
    operation_locks.post_review(conn, post_id)
    link = conn.execute('SELECT * FROM society_institution_texts WHERE post_id=%s FOR UPDATE',
                        (post_id,)).fetchone()
    post = conn.execute('SELECT author_id,status,flagged FROM society_posts WHERE id=%s', (post_id,)).fetchone()
    latest = conn.execute('SELECT metadata,severity,decision FROM society_findings WHERE post_id=%s ORDER BY id DESC LIMIT 1',
                          (post_id,)).fetchone()
    metadata = latest['metadata'] if latest else {}
    cleared = (status == 'published' and post['status'] == 'published' and not post['flagged']
               and latest is not None and (latest['decision'] == 'released' or
                   (latest['severity'] == 'none' and metadata.get('review_status') in ('not_required', 'cleared'))))
    if cleared:
        from arena import lifecycle
        lifecycle.touch(conn, post['author_id'], now)
    if link is None:
        return
    clearance = 'cleared' if cleared else 'withheld' if status == 'withheld' else 'pending'
    if link['clearance'] == clearance:
        return
    if link['object_kind'] != 'organization' or link['action'] != 'org_found':
        handled = institution_governance.on_text_status(conn, rules, link, status, cleared, now)
        if not handled and link['action'] in institution_commitments.ACTIONS:
            institution_commitments.on_text_status(conn, rules, link, status, cleared, now)
            handled = True
        if link['object_kind'] == 'artifact_version' and link['action'] == 'artifact_publish':
            handled = True  # Visibility is the existing clearance+verified-post projection.
            if cleared and not conn.execute("SELECT 1 FROM society_events WHERE kind='creation_published' AND data->>'version_id'=%s",
                                             (str(link['object_id']),)).fetchone():
                version=conn.execute('SELECT artifact_id FROM society_artifact_versions WHERE id=%s',
                                     (link['object_id'],)).fetchone()
                society.event(conn,rules,society.clock(conn)['tick'],'creation_published',now,link['actor_id'],
                              artifact_id=version['artifact_id'],version_id=link['object_id'])
        if not handled and cleared:
            raise society.SocietyError('institution_clearance_not_implemented')
    else:
        org = conn.execute('SELECT status FROM society_organizations WHERE id=%s FOR UPDATE',
                           (link['object_id'],)).fetchone()
        if org is None:
            raise society.SocietyError('institution_missing_object')
        founded = conn.execute("SELECT 1 FROM society_org_events WHERE org_id=%s AND kind='founded'",
                               (link['object_id'],)).fetchone()
        if cleared and not founded:
            actor = conn.execute('SELECT status,participation FROM society_agents WHERE id=%s',
                                 (link['actor_id'],)).fetchone()
            from arena import administration
            if (org['status'] == 'dissolved' or actor['status'] != 'alive'
                    or not administration.is_active(conn, link['actor_id'], lock=True)):
                cleared = False
                clearance = 'withheld'
        state = 'active' if cleared else 'withheld' if clearance == 'withheld' else 'pending_clearance'
        tick = society.clock(conn)['tick']
        conn.execute('''UPDATE society_organizations SET status=%s,
            activated_tick=CASE WHEN %s THEN %s ELSE activated_tick END WHERE id=%s
            AND status <> 'dissolved' ''', (state, cleared, tick, link['object_id']))
        if cleared:
            # Only the originating charter creates the initial membership. Later
            # review/takedown changes availability, never re-grants a revoked role.
            if not founded:
                conn.execute('''INSERT INTO society_memberships(org_id,agent_id,role,joined_tick)
                    VALUES (%s,%s,'leader',%s)''', (link['object_id'], link['actor_id'], tick))
                conn.execute('''INSERT INTO society_org_events
                    (org_id,kind,actor_id,subject_id,tick,created_at,action_key)
                    VALUES (%s,'founded',%s,%s,%s,%s,%s)''',
                    (link['object_id'], link['actor_id'], link['actor_id'], tick, now, link['action_key']))
    conn.execute('UPDATE society_institution_texts SET clearance=%s WHERE post_id=%s', (clearance, post_id))


def close_due(conn, rules, now):
    """Deterministic, transaction-owned expiry/closure; never inference."""
    from arena import operation_locks
    operation_locks.institutions(conn)
    if society.clock(conn)['paused']:
        return {'closed': 0, 'expired': 0}
    return dict(institution_governance.close_due(conn, rules, now),
                **institution_commitments.close_due(conn, rules, now))

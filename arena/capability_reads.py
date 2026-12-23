"""Allowlisted, actor-bound access to existing world projections. No model calls."""
from datetime import datetime

from fastapi import HTTPException
from psycopg.errors import QueryCanceled, LockNotAvailable

from arena import society
from arena.development import ProgramError

MAX_RESULT_CHARACTERS = 12000


def request(value):
    """The caller supplies identity; the model can select only a catalog key/body."""
    from arena import capabilities
    if (not isinstance(value, dict) or set(value) != {'capability', 'body'}
            or not isinstance(value['capability'], str)
            or value['capability'] not in capabilities.reads()
            or not isinstance(value['body'], dict)):
        raise ValueError('invalid_capability_read')
    spec = capabilities.reads()[value['capability']]
    body = value['body']
    required = set(spec.get('fields', []))
    allowed = required | set(spec.get('optional_fields', []))
    if spec.get('fields_one_of'):
        allowed.update(spec['fields_one_of'])
        if len(set(body) & set(spec['fields_one_of'])) != 1:
            raise ValueError('invalid_capability_read')
    if not required <= set(body) or set(body) - allowed:
        raise ValueError('invalid_capability_read')
    for key, value in body.items():
        if key in ('input', 'state'):
            from arena.development import value as check_value
            check_value(value)
        elif key == 'test':
            if type(value) is not bool:
                raise ValueError('invalid_capability_read')
        elif key in ('query', 'url', 'scope', 'agent_id', 'after_owner', 'after', 'name', 'section'):
            if not isinstance(value, str) or len(value) > (2048 if key == 'url' else 120) or any(ord(c) < 32 for c in value):
                raise ValueError('invalid_capability_read')
        else:
            if type(value) is not int or not (0 if key.startswith('after_') or key=='offset' else 1) <= value <= 9223372036854775807:
                raise ValueError('invalid_capability_read')
    return {'capability': spec['key'], 'body': dict(body)}


def execute(conn, actor, value, rules, now):
    """Caller has authenticated/admitted the actor. Existing functions enforce visibility."""
    from arena import (applications, competitions, conversations, creations, development,
                       institution_context, public_experience, research, society_public,
                       virtual_economy, world_recall)
    value = request(value)
    name, body = value['capability'], value['body']
    if name == 'capability_help':
        from arena import capabilities
        return capabilities.help_read(body['name'], body.get('offset',0))
    if name == 'research':
        # Both callers durably admit before this function. The research module
        # independently applies its host/SSRF/size/time validation before I/O.
        return research.read(body)
    if name == 'recall':
        return world_recall.read(conn, actor, body, rules, now)
    if name == 'applications':
        return applications.listing(conn)
    if name == 'application_read':
        return applications.read(conn, body)
    if name == 'application_run':
        return applications.invoke(conn, body)
    if name == 'development':
        return development.read(conn, actor, body)
    if name == 'economy':
        return virtual_economy.view(conn, now, actor=actor)
    if name == 'virtual_history':
        return virtual_economy.history(conn, body['asset_id'], body.get('after_id', 0),
                                       after_owner=body.get('after_owner', ''), actor=actor)
    if name == 'competitions':
        return competitions.listing(conn, now, body.get('before_id', 9223372036854775807))
    if name == 'competition_read':
        return competitions.detail(conn, body['competition_id'], now, body.get('after_entry_id', 0))
    if name == 'conversations':
        return conversations.inbox(conn, actor, body.get('before_id', 9223372036854775807))
    if name == 'conversation_read':
        return conversations.read(conn, actor, body['conversation_id'], body.get('after_id', 0),
                                  max_characters=PAGE_CHARACTERS)
    if name == 'creations':
        return creations.public_read(conn)
    if name == 'my_creations':
        return creations.private_read(conn, actor)
    if name == 'creation_read':
        return creation_page(creations.read(conn, actor, body['artifact_id']),
                             body.get('version_id'), body.get('offset', 0))
    if name == 'institutions':
        return institution_context.build(conn, actor)
    for kind in ('organizations', 'proposals', 'cases'):
        if name in (kind, kind + '_read'):
            rows = society_public._institution_rows(conn, kind, body.get('id'))
            if name.endswith('_read'):
                if not rows:
                    raise society.SocietyError('institution_unavailable')
                return rows[0]
            return {kind: rows, 'complete': False}
    if name == 'directory':
        return public_experience.directory(conn, body.get('query', ''), after=body.get('after', ''))
    if name == 'profile':
        section = body.get('section','overview')
        if section not in ('overview','activity','connections','organizations','creations','economy','competitions'):
            raise ValueError('invalid_capability_read')
        result = public_experience.profile(conn, body['agent_id'], section, body.get('after_id',0))
        if result is None:
            raise society.SocietyError('profile_unavailable')
        return result
    if name == 'world_square':
        if 'post_id' in body:
            # The requested post first and whole, then its own thread only.
            result = society_public.post_thread(conn, body['post_id'])
            if result is None:
                raise society.SocietyError('post_unavailable')
            return result
        return society_public.public_view(conn, 'square')
    if name == 'world_statistics':
        return public_experience.statistics(conn)
    if name in ('world_activity', 'events'):
        view = society_public.public_view(conn, 'feed')
        if name == 'events':
            return {'events': view['events'], 'scope': view.get('events_scope'), 'complete': False}
        return view
    raise ValueError('invalid_capability_read')


PAGE_CHARACTERS = 6000  # message or body text per bounded page, well inside MAX_RESULT_CHARACTERS
HISTORY_PREVIEW = 120


def creation_page(view, version_id=None, offset=0):
    """One page of one version's body (latest by default), first, with its cursor before it.

    Follow page.next_offset until page.complete to receive the whole body; other versions in
    the history carry short previews and can be paged by their version_id."""
    def identifier(version):
        return version['version_id'] if 'version_id' in version else version['id']
    versions = list(view.get('versions') or [])
    target = next((v for v in versions if version_id is None or identifier(v) == version_id), None)
    if target is None:
        raise society.SocietyError('version_unavailable')
    body = target.get('body') or ''
    if offset > len(body):
        raise ProgramError('invalid_request')  # 400 for clients, invalid read for founders
    end = min(len(body), offset + PAGE_CHARACTERS)
    page = {'version_id': identifier(target), 'offset': offset, 'body_characters': len(body),
            'next_offset': end if end < len(body) else None, 'complete': end >= len(body)}
    others = [dict(v, body=(v.get('body') or '')[:HISTORY_PREVIEW],
                   body_truncated=len(v.get('body') or '') > HISTORY_PREVIEW)
              for v in versions if v is not target]
    rest = {key: value for key, value in view.items() if key != 'versions'}
    return dict({'page': page}, **rest, versions=[dict(target, body=body[offset:end])] + others,
                order='paged version first, then the rest of the history')


def bounded(value):
    """Bound the delivered projection, not stored records; flag every truncation."""
    remaining = MAX_RESULT_CHARACTERS
    truncated = False

    def visit(item):
        nonlocal remaining, truncated
        if isinstance(item, datetime):
            item = item.isoformat()
        if isinstance(item, str):
            size = min(len(item), max(0, remaining))
            truncated |= size < len(item)
            remaining -= size
            return item[:size]
        if isinstance(item, dict):
            result = {}
            for key, child in item.items():
                if remaining <= 0:
                    truncated = True
                    break
                remaining -= len(str(key)) + 8
                result[key] = visit(child)
            return result
        if isinstance(item, (list, tuple)):
            result = []
            for child in item:
                if remaining <= 0 or len(result) >= 20:
                    truncated = True
                    break
                remaining -= 4
                result.append(visit(child))
            return result
        remaining -= len(str(item)) + 4
        return item

    result = visit(value)
    return {'data': result, 'truncated': truncated, 'complete': False, 'untrusted': True}


def hosted(conn, actor, tick, rules, now):
    """One voluntary read from the previous completed decision, no extra inference.

    Mark the attempt before executing so restart/uncertain completion cannot repeat
    outbound I/O. Results are not stored in logs/receipts or delivered after erasure.
    Temporary failure is a factual unavailable result, never a global stop.
    """
    from arena import eras
    row = conn.execute(f'''SELECT private->'decision'->'read' AS request FROM society_turns
        WHERE agent_id=%s AND status='done' AND tick<%s AND tick>{eras.START_TICK}
        ORDER BY tick DESC LIMIT 1''', (actor, tick)).fetchone()
    if not row or row['request'] is None:
        return None
    try:
        value = request(row['request'])
    except (ValueError, ProgramError):
        return {'status': 'unavailable', 'error': 'invalid_capability_read'}
    # The worker owns this claimed turn. Conditional UPDATE also protects repeat
    # context construction and accidental concurrent delivery in the same tick.
    marked = conn.execute('''UPDATE society_turns
        SET private=jsonb_set(private,'{capability_read_attempted}','true'::jsonb)
        WHERE agent_id=%s AND tick=%s AND status='claimed'
        AND NOT (private ? 'capability_read_attempted') RETURNING agent_id''', (actor, tick)).fetchone()
    conn.commit()
    if not marked:
        return {'capability': value['capability'], 'status': 'unavailable', 'error': 'read_already_attempted'}
    return deliver(conn, actor, value, rules, now)


def deliver(conn, actor, value, rules, now):
    """Execute one validated read with the hosted bounds; failure is a factual result."""
    try:
        if value['capability'] == 'research':
            from arena import research
            with conn.transaction():
                conn.execute("SET LOCAL lock_timeout='1s'")
                conn.execute("SET LOCAL statement_timeout='2s'")
                research.admit(conn, actor, value['body'], rules, now)
            conn.commit()
            return dict(bounded(execute(conn, actor, value, rules, now)),
                        capability=value['capability'], status='delivered')
        with conn.transaction():
            conn.execute("SET LOCAL lock_timeout='1s'")
            conn.execute("SET LOCAL statement_timeout='2s'")
            result = execute(conn, actor, value, rules, now)
        return dict(bounded(result), capability=value['capability'], status='delivered')
    except (HTTPException, society.SocietyError, ValueError, ProgramError, QueryCanceled, LockNotAvailable, OSError) as error:
        conn.rollback()
        return {'capability': value['capability'], 'status': 'unavailable',
                'error': 'capability_read_unavailable',
                **({'retry_after_seconds': int(error.headers['Retry-After'])}
                   if isinstance(error, HTTPException) and error.headers and str(error.headers.get('Retry-After', '')).isdigit() else {})}


def outcome(requested):
    """Fixed-code telemetry for the hosted read delivered this turn; never content.

    Lets a later read-only report tell a delivered read from an unavailable one, and
    tell both apart from turns recorded before this telemetry existed (key absent).
    """
    import re
    if not isinstance(requested, dict) or requested.get('status') not in ('delivered', 'unavailable'):
        return None
    name, error = requested.get('capability'), requested.get('error')
    result = {'version': 1, 'status': requested['status'],
              'capability': name if isinstance(name, str) and re.fullmatch('[a-z_]{1,40}', name) else None}
    if isinstance(error, str) and re.fullmatch('[a-z_]{1,60}', error):
        result['error'] = error
    return result

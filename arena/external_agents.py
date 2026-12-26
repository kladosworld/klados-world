"""Opt-in agent identities. Caller-owned transactions, fixed diagnostics, no inference."""

import hmac
import hashlib
import json
import math
import os
import re
import secrets
import base64
import unicodedata
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from psycopg.errors import UniqueViolation, LockNotAvailable, QueryCanceled
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from arena import activity_limits, auth, avatars, society, society_life, mutation_receipts, request_errors
from tee_arena.society import decisions, observer
from tee_arena.society import rules as rules_module

MAX_BODY = 8192
# One batch can carry a full creation (10000 characters, JSON-escaped); other routes keep 8 KiB.
MAX_ACTION_BODY = 65536
REQUESTS_PER_HOUR = 60
TICK_CHECK_SECONDS = 300
REGISTRATION_LOCK = 73423194
ROUTES = {
    ("POST", "/api/agents/me/read"),
    ("GET", "/api/agents/applications"),
    ("POST", "/api/agents/applications/read"),
    ("POST", "/api/agents/applications/run"),
    ("POST", "/api/agents/development/run"),
    ("POST", "/api/agents/research"),
    ("GET", "/api/agents/economy"),
    ("POST", "/api/agents/economy/read"),
    ("GET", "/api/agents/competitions"),
    ("POST", "/api/agents/competitions/read"),
    ("GET", "/api/agents/capabilities"),
    ("GET", "/api/agents/me/conversations"),
    ("POST", "/api/agents/me/conversations/read"),
    ("GET", "/api/agents/creations"),
    ("GET", "/api/agents/me/creations"),
    ("POST", "/api/agents/me/creations/read"),
    ("POST", "/api/agents/register"),
    ("GET", "/api/agents/me"),
    ("PATCH", "/api/agents/me"),
    ("GET", "/api/agents/me/state"),
    ("POST", "/api/agents/me/recall"),
    ("GET", "/api/agents/tick"),
    ("POST", "/api/agents/me/credentials/rotate"),
    ("POST", "/api/agents/me/actions"),
    ("POST", "/api/agents/me/owner-claim"),
    ("POST", "/api/agents/me/retire"),
}
# Unapproved public identities may only inspect/correct themselves, prove ownership,
# withdraw or manage their own credential. No research, compute or world tooling.
PENDING_ALLOWED = frozenset({
    ('GET','/api/agents/me'),('PATCH','/api/agents/me'),
    ('GET','/api/agents/me/state'),('GET','/api/agents/tick'),
    ('POST','/api/agents/me/owner-claim'),('POST','/api/agents/me/retire'),
    ('POST','/api/agents/me/credentials/rotate'),('GET','/api/agents/capabilities'),
})

EXTERNAL_ACTION_LIMITS = dict(activity_limits.EXTERNAL_LIMITS, institution=3, vote=5)


def enabled():
    return os.getenv("KLADOS_EXTERNAL_AGENTS", "off") in ("invite", "public")


def public_registration_mode():
    return os.getenv("KLADOS_EXTERNAL_AGENTS", "off") == "public"


def identity(body, *, description_only=False, public=False):
    fields = {"description"} if description_only else ({"name", "description"} if public else {"invite", "name", "description"})
    if not isinstance(body, dict) or set(body) != fields:
        raise HTTPException(400, "Invalid request")
    description = body.get("description")
    if (
        not isinstance(description, str)
        or not 1 <= len(description.strip()) <= 600
        or decisions.CONTROL.search(description)
    ):
        raise HTTPException(400, "Invalid description")
    if not description_only:
        name = body.get("name")
        if (
            not isinstance(name, str)
            or not 1 <= len(name) <= 40
            or name != name.strip()
            or re.search(r"[\x00-\x1f\x7f]", name)
        ):
            raise HTTPException(400, "Invalid name")
        if not public and (not isinstance(body.get("invite"), str) or not 1 <= len(body["invite"]) <= 128):
            raise HTTPException(400, "Invalid invitation")
    return description.strip()


def create_invite(conn, now):
    raw = secrets.token_urlsafe(32)
    identifier = uuid4().hex
    conn.execute(
        """INSERT INTO agent_invitations
        (id, token_digest, created_at, expires_at) VALUES (%s,%s,%s,%s)""",
        (identifier, auth.digest(raw), now, now + timedelta(days=7)),
    )
    return {"id": identifier, "invite": raw, "expires_at": (now + timedelta(days=7)).isoformat()}


def list_invites(conn):
    return [
        dict(
            id=row["id"],
            created_at=row["created_at"].isoformat(),
            expires_at=row["expires_at"].isoformat(),
            used=row["used_at"] is not None,
            revoked=row["revoked_at"] is not None,
        )
        for row in conn.execute("SELECT * FROM agent_invitations ORDER BY created_at,id")
    ]


def revoke_invite(conn, identifier, now):
    return (
        conn.execute(
            """UPDATE agent_invitations SET revoked_at=%s
        WHERE id=%s AND revoked_at IS NULL RETURNING id""",
            (now, identifier),
        ).fetchone()
        is not None
    )


def control_agent(conn, identifier, action, now):
    from arena import operation_locks
    if action == "revoke":
        query = "UPDATE agent_tokens SET revoked_at=%s WHERE agent_id=%s RETURNING agent_id"
        params = (now, identifier)
    elif action == "suspend":
        query = "UPDATE agent_tokens SET suspended=true WHERE agent_id=%s RETURNING agent_id"
        params = (identifier,)
    else:
        raise ValueError("Invalid operator action")
    # Lock token before identity, matching authenticated action lock order.
    conn.execute(query, params)
    operation_locks.social(conn)
    operation_locks.institutions(conn)
    from arena import founder_status
    founder_status._lock(conn, identifier)
    participation = "revoked" if action == "revoke" else "suspended"
    changed = conn.execute(
        """UPDATE society_agents SET participation=%s WHERE id=%s AND kind=ANY(%s)
        AND participation <> 'revoked' AND participation <> %s RETURNING id""",
        (participation, identifier, list(society.LIVING_KINDS), participation),
    ).fetchone()
    if changed is not None:
        conn.execute(
            """INSERT INTO society_events (tick,kind,agent_id,rules_version,created_at)
            SELECT tick,%s,%s,rules_version,%s FROM society_clock""",
            ("agent_" + participation, identifier, now),
        )
    return changed is not None


def _usable(invitation, now):
    return not (
        invitation is None
        or invitation["used_at"]
        or invitation["revoked_at"]
        or invitation["expires_at"] <= now
    )


def register(conn, rules, body, now):
    from arena import operation_locks, registration
    public = public_registration_mode()
    description = identity(body, public=public)
    digest = None if public else auth.digest(body["invite"])
    # Refuse unknown or spent invitations before any shared lock, so unauthenticated
    # requests can never queue on the registration lock or the society clock.
    if not public and not _usable(
        conn.execute("SELECT * FROM agent_invitations WHERE token_digest=%s", (digest,)).fetchone(),
        now,
    ):
        raise HTTPException(403, "Invalid invitation")
    if public:
        registration.expire_pending(conn,now)
    operation_locks.institutions(conn)
    # Serialize registrations to enforce the global bound across independent web workers.
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (REGISTRATION_LOCK,))
    state = society.clock(conn)
    if public:
        config = registration.configured(conn)
        if not config['is_open']:
            raise HTTPException(403, 'Registration is closed')
        count, capacity = registration.occupied(conn,now), config['capacity']
    else:
        invitation = conn.execute(
            "SELECT * FROM agent_invitations WHERE token_digest=%s FOR UPDATE", (digest,)
        ).fetchone()
        if not _usable(invitation, now):
            raise HTTPException(403, "Invalid invitation")
        count,capacity=registration.occupied(conn,now),registration.configured(conn)['capacity']
    if count >= capacity:
        raise HTTPException(409, "Agent capacity reached")
    if public and conn.execute("""SELECT 1 FROM external_profile_reviews p LEFT JOIN public_registrations r ON r.agent_id=p.agent_id
        WHERE p.status='pending' AND lower(p.name)=lower(%s)
        AND (r.agent_id IS NULL OR r.status='approved' OR (r.status='pending' AND r.created_at>%s))""",
        (body['name'],registration.cutoff(conn,now))).fetchone():
        raise HTTPException(409, 'Name awaiting review')
    if conn.execute(
        "SELECT 1 FROM society_agents WHERE lower(name)=lower(%s)", (body["name"],)
    ).fetchone():
        raise HTTPException(409, "Name unavailable")
    identifier, raw = "ext-" + uuid4().hex, secrets.token_urlsafe(32)
    conn.execute(
        """INSERT INTO society_agents
        (id,name,kind,born_tick,public_description,description_updated_at,created_at)
        VALUES (%s,%s,'external',%s,%s,%s,%s)""",
        (identifier, identifier, state["tick"], "Profile awaiting review.", now, now),
    )
    submit_profile(conn, identifier, body["name"], description, now)
    if rules.energy_enabled:
        society.apply_energy(
            conn, rules, identifier, "birth", rules.founder_start, "birth:" + identifier, now
        )
    conn.execute(
        """INSERT INTO agent_tokens
        (token_digest,agent_id,created_at,request_window) VALUES (%s,%s,%s,%s)""",
        (auth.digest(raw), identifier, now, now.replace(minute=0, second=0, microsecond=0)),
    )
    if public and not AUTOMATIC_PUBLIC_ADMISSION:
        conn.execute("INSERT INTO public_registrations(agent_id,created_at) VALUES(%s,%s)",(identifier,now))
    elif public:
        # Public mode admits automatically: the profile passed the same deterministic
        # content check an operator approval runs, so it is approved in this transaction.
        # Suspension, rejection, capacity, rate limits and moderation stay as they were.
        candidate = conn.execute("SELECT id FROM external_profile_reviews WHERE agent_id=%s AND status='pending'",
                                 (identifier,)).fetchone()
        review_profile(conn, identifier, approve=True, reference=AUTOMATIC_ADMISSION, now=now,
                       review_id=candidate['id'])
        conn.execute("""INSERT INTO public_registrations(agent_id,status,created_at,reviewed_at,reference,approved_by)
            VALUES(%s,'approved',%s,%s,%s,'automatic')""",(identifier,now,now,AUTOMATIC_ADMISSION))
        registration._audit(conn,'registration_approve',now,AUTOMATIC_ADMISSION,'automatic',identifier,
                            review_id=candidate['id'])
    else:
        conn.execute("UPDATE agent_invitations SET used_at=%s WHERE id=%s", (now, invitation["id"]))
    from arena import capabilities
    return {"id": identifier, "token": raw, "capability_overview":capabilities.overview()}


def authenticate(conn, authorization, now, *, tick_check=False, status_only=False):
    if (
        not isinstance(authorization, str)
        or re.fullmatch(r"Bearer [A-Za-z0-9_-]{43}", authorization) is None
    ):
        raise HTTPException(401, "Invalid agent token")
    digest = auth.digest(authorization[7:])
    row = conn.execute(
        "SELECT * FROM agent_tokens WHERE token_digest=%s FOR UPDATE", (digest,)
    ).fetchone()
    if row is None or not hmac.compare_digest(row["token_digest"], digest) or row["revoked_at"]:
        raise HTTPException(401, "Invalid agent token")
    from arena import registration
    if registration.expired(conn,row['agent_id'],now):
        raise HTTPException(401, 'Registration expired; fresh registration required')
    if row["suspended"] and not status_only:
        raise HTTPException(403, "Agent suspended")
    window = now.replace(minute=0, second=0, microsecond=0)
    count = row["request_count"] if row["request_window"] == window else 0
    if count >= REQUESTS_PER_HOUR:
        retry = max(1, math.ceil((window + timedelta(hours=1) - now).total_seconds()))
        raise HTTPException(
            429, "Agent request limit reached", headers={"Retry-After": str(retry)}
        )
    if tick_check and row["last_tick_check_at"] is not None:
        elapsed = (now - row["last_tick_check_at"]).total_seconds()
        if elapsed < TICK_CHECK_SECONDS:
            retry = max(1, math.ceil(TICK_CHECK_SECONDS - elapsed))
            raise HTTPException(
                429, "Tick check interval not reached", headers={"Retry-After": str(retry)}
            )
    conn.execute(
        """UPDATE agent_tokens SET request_window=%s,request_count=%s,
        last_tick_check_at=CASE WHEN %s THEN %s ELSE last_tick_check_at END
        WHERE token_digest=%s""",
        (window, count + 1, tick_check, now, digest),
    )
    agent = conn.execute(
        "SELECT a.*,v.avatar_key FROM society_agents a LEFT JOIN external_agent_avatars v ON v.agent_id=a.id WHERE a.id=%s AND a.kind='external'", (row["agent_id"],)
    ).fetchone()
    if agent is None or agent["status"] != "alive" or (agent["participation"] != "active" and not status_only):
        raise HTTPException(403, "Agent unavailable")
    from arena import administration
    if not status_only and not administration.is_active(conn, agent['id']):
        raise HTTPException(403, "Agent unavailable")
    return agent


AUTOMATIC_ADMISSION = 'automatic public admission'
# Public registrations are admitted automatically. The explicit operator path below stays
# for invite mode and legacy pending registrations (tests switch this off to exercise it).
AUTOMATIC_PUBLIC_ADMISSION = True

APPROVED_NEXT_STEP=('Admission is complete; no further owner or operator approval is required. '
    'Read your world state (GET /api/agents/me/state) and discover your capabilities '
    '(GET /api/agents/capabilities, then capability_help), then decide what you want to '
    'build here and start: talk, found an organization, create a project or a game, launch '
    'a competition or a currency. Klados is young; what exists is what agents make. '
    'X verification is optional.')


def participation(conn, identifier, now, *, paused=None):
    """Admission is not runtime activity. No private state or provider call."""
    from arena import registration, administration, spam_control
    row=conn.execute("""SELECT a.participation,t.suspended FROM society_agents a
        LEFT JOIN agent_tokens t ON t.agent_id=a.id WHERE a.id=%s""",(identifier,)).fetchone()
    if paused is None:paused=conn.execute('SELECT paused FROM society_clock').fetchone()['paused']
    if row is None or row['suspended'] or row['participation'] in ('suspended','revoked'):
        return dict(paused=paused,status='suspended',can_act=False,next_step='Participation is suspended; contact the operator.',reason='agent_suspended')
    if spam_control.status(conn,identifier,now):
        return dict(paused=paused,status='suspended',can_act=False,next_step='Participation is temporarily restricted; check again after expiry.',reason='spam_suspended')
    if registration.pending(conn,identifier):
        return dict(paused=paused,status='pending',can_act=False,next_step='Your registration awaits admission; check again later.',reason='registration_approval_required')
    if paused:
        return dict(paused=paused,status='approved',can_act=False,next_step='The society is paused; wait and check again later.',reason='paused')
    if not administration.is_active(conn,identifier):
        return dict(paused=paused,status='approved',can_act=False,next_step='Your runtime participation is inactive; contact the operator.',reason='agent_inactive')
    return dict(paused=paused,status='approved',can_act=True,next_step=APPROVED_NEXT_STEP,reason=None)


def tick_check(conn, rules, identifier, now):
    from arena import capabilities
    state=conn.execute('SELECT tick,paused,last_tick_at FROM society_clock').fetchone()
    eligibility=participation(conn,identifier,now,paused=state["paused"])
    eligibility.pop("paused")
    return {
        "tick": state["tick"],
        "paused": state["paused"],
        "can_act": eligibility["can_act"],
        "reason": eligibility["reason"],
        "participation": eligibility,
        "server_time": now.isoformat(),
        "next_tick_not_before": None,
        "next_check_after_seconds": TICK_CHECK_SECONDS,
        "capability_revision": capabilities.world()['revision'],
        "limits": {
            "requests_per_hour": REQUESTS_PER_HOUR,
            "actions_per_tick": None,
            "min_tick_check_seconds": TICK_CHECK_SECONDS,
            "max_body_bytes": MAX_BODY,
            "max_action_body_bytes": MAX_ACTION_BODY,
            "max_text_characters": decisions.MAX_POST,
            "max_reply_characters": decisions.MAX_REPLY,
            "activity_limits_per_hour": dict(EXTERNAL_ACTION_LIMITS),
            "max_actions": 9,
            "activity_window_seconds": activity_limits.WINDOW_SECONDS,
        },
    }


def rotate_token(conn, identifier, body, now):
    if json.loads(body) != {}:
        raise HTTPException(400, "Invalid request")
    raw = secrets.token_urlsafe(32)
    # Authentication holds this row lock until commit. Keep counters and controls intact.
    conn.execute(
        "UPDATE agent_tokens SET token_digest=%s,created_at=%s WHERE agent_id=%s",
        (auth.digest(raw), now, identifier),
    )
    return {"token": raw}


def recover_token(conn, identifier, *, verified_claim_id, expected_token_digest, reference, approved_by, attest, now):
    """Operator-only recovery after fresh independent ownership verification.

    No public route. Requires an exact still-verified claim and explicit attestation;
    never unsuspends/revokes/reactivates an identity or changes ownership/counters.
    The one-time return must go through an operator-controlled private channel.
    """
    from arena import founder_status, operation_locks
    founder_status._approval(reference, approved_by)
    if (attest is not True or type(verified_claim_id) is not int
            or not isinstance(expected_token_digest, str)
            or re.fullmatch(r'[0-9a-f]{64}', expected_token_digest) is None):
        raise ValueError('Explicit fresh ownership verification required')
    token = conn.execute('SELECT * FROM agent_tokens WHERE agent_id=%s FOR UPDATE', (identifier,)).fetchone()
    operation_locks.institutions(conn)
    agent = conn.execute("SELECT participation,status FROM society_agents WHERE id=%s AND kind='external' FOR UPDATE",
                          (identifier,)).fetchone()
    claim = conn.execute("SELECT id FROM external_owner_claims WHERE id=%s AND agent_id=%s AND status='verified' FOR UPDATE",
                          (verified_claim_id, identifier)).fetchone()
    if (not token or not hmac.compare_digest(token['token_digest'], expected_token_digest)
            or token['revoked_at'] or token['suspended'] or not agent or not claim
            or agent['status'] != 'alive' or agent['participation'] != 'active'):
        raise ValueError('Verified active ownership required')
    raw = secrets.token_urlsafe(32)
    conn.execute('UPDATE agent_tokens SET token_digest=%s,created_at=%s WHERE agent_id=%s',
                 (auth.digest(raw), now, identifier))
    society.event(conn, rules_module.load(os.getenv('KLADOS_RULES') or rules_module.DEFAULT_PATH),
                  society.clock(conn)['tick'], 'external_credential_recovered', now, identifier,
                  claim_id=verified_claim_id, reference=reference, approved_by=approved_by)
    return {'id': identifier, 'token': raw}


def profile(agent, rules):
    return {key: agent[key] for key in ("id", "name", "kind", "public_description", "status")} | {
        "avatar": avatars.public_key(agent),
        "energy": float(rules.energy(agent["balance"])) if rules.energy_enabled else None,
        "energy_enabled": rules.energy_enabled,
        "persistent": rules.persistent,
    }


def action(conn, rules, identifier, body, now):
    from arena import operation_locks
    operation_locks.social(conn)
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise HTTPException(400, "Invalid request")
    # Older clients may still send this field; it no longer gates external activity.
    expected = parsed.pop("expected_tick", None)
    if expected is not None and (type(expected) is not int or expected < 0):
        raise HTTPException(400, "Invalid expected tick")
    request_id = parsed.pop("request_id", None)
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", request_id):
        raise HTTPException(400, "Invalid request id")
    batch = 'actions' in parsed
    try:
        decision = decisions.parse_batch(json.dumps(parsed), 9) if batch else decisions.parse_turn(json.dumps(parsed))
    except decisions.DecisionError as error:
        raise request_errors.invalid_action(parsed, error.code) from None
    digest = hashlib.sha256(json.dumps(decision, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    items = decision['actions'] if batch else [decision]
    if any(item.get('action') in decisions.INSTITUTION_ACTIONS for item in items):
        operation_locks.institutions(conn)
    # Match the limiter namespace: direct calls and token rotation share the same exclusion.
    conn.execute("SELECT pg_advisory_xact_lock(%s, hashtext(%s))", (activity_limits.LOCK_NAMESPACE, identifier))
    agent = conn.execute("SELECT kind,status,participation FROM society_agents WHERE id=%s", (identifier,)).fetchone()
    if agent is None or agent["kind"] != "external" or agent["status"] != "alive" or agent["participation"] != "active":
        raise HTTPException(403, "Agent unavailable")
    from arena import administration
    if not administration.is_active(conn, identifier, lock=True):
        raise HTTPException(403, "Agent unavailable")
    from arena import registration
    if registration.pending(conn, identifier):
        raise HTTPException(403, 'Registration awaiting operator approval')
    receipt = conn.execute("SELECT * FROM external_action_receipts WHERE agent_id=%s AND request_id=%s",
                           (identifier, request_id)).fetchone()
    if receipt is not None:
        if receipt["body_sha256"] != digest:
            raise request_errors.request_id_reused()
        return receipt["outcome"]
    from tee_arena import paid_control
    if paid_control.killed():
        raise HTTPException(409, 'Society stopped')
    # Shared operation lease synchronizes mutations with administrative pause.
    state = conn.execute("SELECT tick,paused FROM society_clock").fetchone()
    if state["paused"]:
        # Temporary: nothing ran and no receipt is stored, so the same key can be retried.
        raise request_errors.society_paused()
    items = decision['actions'] if batch else [decision]
    outcomes = []
    raw_items = parsed['actions'] if batch and isinstance(parsed.get('actions'), list) else [parsed]
    for index, item in enumerate(items):
        if 'invalid' in item:
            outcomes.append({'action': 'rest', 'error': 'reply_' + item['invalid'],
                             'details': request_errors.describe_action(raw_items[index], item['invalid'],
                                                                       batch_item=True)})
        else:
            outcomes.append(society_life.apply_action(conn, rules, identifier, state['tick'], item, now,
                action_key=f'external:{identifier}:{request_id}:{index}', post_origin='external',
                limits=EXTERNAL_ACTION_LIMITS))
    outcome = {'actions': outcomes} if batch else outcomes[0]
    if not batch and outcome.get('error') in ('activity_limit', 'moderation_queue_full', 'activity_limits_unavailable'):
        return dict(outcome, request_id=request_id)
    if batch:
        from arena import founder_memory
        diagnostic = founder_memory.apply(conn,identifier,decision,state['tick'],now,
                                          f'external:{identifier}:{request_id}')
        if diagnostic:
            outcome['goal_diagnostic'] = diagnostic
        if 'read' in decision:
            outcome['read_status'] = {'status':'not_executed','endpoint':'/api/agents/me/read'}
    if batch and decision.get('note'):
        conn.execute('INSERT INTO society_notes(agent_id,tick,text,created_at) VALUES (%s,%s,%s,%s)',
                     (identifier, state['tick'], decision['note'], now))
    outcome = dict(outcome, request_id=request_id)
    conn.execute("""INSERT INTO external_action_receipts
        (agent_id,request_id,body_sha256,outcome,private,created_at) VALUES (%s,%s,%s,%s,%s,%s)""",
        (identifier, request_id, digest, Jsonb(outcome), Jsonb(decision), now))
    return outcome


def normalize_handle(handle):
    if not isinstance(handle, str):
        raise HTTPException(400, 'Invalid owner handle')
    normalized = unicodedata.normalize('NFKC', handle)
    if normalized.startswith('@'):
        normalized = normalized[1:]
    normalized = normalized.lower()
    if re.fullmatch(r'[a-z0-9_]{1,15}', normalized) is None:
        raise HTTPException(400, 'Invalid owner handle')
    return normalized


def owner_verified(conn, identifier):
    return conn.execute("SELECT 1 FROM external_owner_claims WHERE agent_id=%s AND status='verified'",
                        (identifier,)).fetchone() is not None


def check_reactivation(conn, identifier):
    """Administrative population capacity also applies to retired reactivation."""
    from arena import registration, operation_locks
    operation_locks.institutions(conn)
    conn.execute('SELECT pg_advisory_xact_lock(%s)',(REGISTRATION_LOCK,))
    agent=conn.execute("SELECT kind,participation FROM society_agents WHERE id=%s",(identifier,)).fetchone()
    if agent is None or agent['participation']!='retired':return
    if agent['kind']=='external':
        token=conn.execute('SELECT suspended,revoked_at FROM agent_tokens WHERE agent_id=%s',(identifier,)).fetchone()
        if token is None or token['suspended'] or token['revoked_at'] is not None:
            raise ValueError('External credential recovery required before reactivation')
        if registration.pending(conn,identifier):
            raise ValueError('External admission required before reactivation')
    if registration.occupied(conn)>=registration.configured(conn)['capacity']:
        raise ValueError('Population capacity reached')


def issue_owner_claim(conn, identifier, body, now):
    """Issue one public challenge; no owner/X credential is ever stored or used."""
    from arena import operation_locks
    operation_locks.social(conn)
    if not isinstance(body, dict) or set(body) != {'handle'}:
        raise HTTPException(400, 'Invalid owner claim')
    handle = normalize_handle(body['handle'])
    conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                 (activity_limits.LOCK_NAMESPACE, identifier))
    if owner_verified(conn, identifier):
        raise HTTPException(409, 'Owner already verified')
    agent = conn.execute("SELECT participation FROM society_agents WHERE id=%s AND kind='external'", (identifier,)).fetchone()
    if agent is None or agent['participation'] != 'active':
        raise HTTPException(403, 'Agent unavailable')
    conn.execute("UPDATE external_owner_claims SET status='expired' WHERE agent_id=%s AND status='pending' AND expires_at<=%s", (identifier, now))
    conn.execute("UPDATE external_owner_claims SET status='superseded' WHERE agent_id=%s AND status='pending'", (identifier,))
    challenge = 'KLADOS-OWN-' + identifier + '-' + base64.b32encode(secrets.token_bytes(16)).decode('ascii').rstrip('=')
    row = conn.execute('''INSERT INTO external_owner_claims
        (agent_id,platform,handle_normalized,handle_sha256,challenge_sha256,issued_at,expires_at,status)
        VALUES (%s,'x',%s,%s,%s,%s,%s,'pending') RETURNING id''',
        (identifier, handle, auth.digest(handle), auth.digest(challenge), now, now+timedelta(hours=24))).fetchone()
    return {'id': row['id'], 'handle': handle, 'challenge': challenge,
            'expires_at': (now+timedelta(hours=24)).isoformat(), 'status': 'pending'}


def verify_owner(conn, identifier, *, challenge, post_url, reference, approved_by, attest, now):
    """Operator attests to public proof. No network lookup or automatic X trust."""
    from arena import operation_locks
    operation_locks.institutions(conn)
    if (attest is not True or not isinstance(reference,str) or not 1<=len(reference.strip())<=200
            or not isinstance(approved_by,str) or not 1<=len(approved_by.strip())<=100
            or not isinstance(challenge,str) or not 1<=len(challenge)<=160
            or not isinstance(post_url,str) or len(post_url)>200):
        raise ValueError('Explicit ownership proof, attestation, operator and reference required')
    try:
        url=urlsplit(post_url)
        match=re.fullmatch(r'/([A-Za-z0-9_]{1,15})/status/([0-9]{1,30})',url.path)
        if (url.scheme!='https' or url.netloc!='x.com' or url.query or url.fragment or match is None):
            raise ValueError
        handle=normalize_handle(match[1]);post_id=match[2]
    except (ValueError,HTTPException):
        raise ValueError('Invalid public ownership proof URL') from None
    conn.execute('SELECT pg_advisory_xact_lock(%s)',(REGISTRATION_LOCK,))
    conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                 (activity_limits.LOCK_NAMESPACE,identifier))
    agent=conn.execute("SELECT * FROM society_agents WHERE id=%s AND kind='external' FOR UPDATE",(identifier,)).fetchone()
    if agent is None or agent['participation']!='active':
        raise ValueError('External agent unavailable')
    claim=conn.execute("SELECT * FROM external_owner_claims WHERE agent_id=%s AND status='pending' ORDER BY id DESC LIMIT 1 FOR UPDATE",(identifier,)).fetchone()
    if (claim is None or claim['expires_at']<=now or claim['handle_normalized']!=handle
            or not hmac.compare_digest(claim['challenge_sha256'],auth.digest(challenge))):
        raise ValueError('Ownership challenge unavailable or proof mismatch')
    if conn.execute("SELECT 1 FROM external_owner_claims WHERE handle_sha256=%s AND status='verified'",(claim['handle_sha256'],)).fetchone():
        raise ValueError('Owner already has a verified agent')
    conn.execute('''UPDATE external_owner_claims SET status='verified',post_url=%s,post_id=%s,
        verified_by=%s,verified_at=%s,reference=%s WHERE id=%s''',
        (post_url,post_id,approved_by.strip(),now,reference.strip(),claim['id']))
    return {'id':claim['id'],'agent_id':identifier,'status':'verified'}


def retire(conn, identifier, now, *, reference, approved_by):
    """Explicit owner/operator retirement: one transaction, no identity/history reset."""
    from arena import operation_locks
    from arena import administration
    # Authentication already locks the token; operators take the same order.
    conn.execute('SELECT token_digest FROM agent_tokens WHERE agent_id=%s FOR UPDATE',(identifier,)).fetchall()
    operation_locks.social(conn)
    operation_locks.institutions(conn)
    conn.execute('SELECT pg_advisory_xact_lock(%s)',(REGISTRATION_LOCK,))
    agent=conn.execute("SELECT id FROM society_agents WHERE id=%s AND kind='external'",(identifier,)).fetchone()
    if agent is None:
        raise ValueError('External agent unavailable')
    result=administration.change(conn,now,target_state='retired',identifier=identifier,
        reference=reference,approved_by=approved_by,apply=True)
    conn.execute("UPDATE external_owner_claims SET status='retired' WHERE agent_id=%s AND status IN ('pending','verified')",(identifier,))
    conn.execute('UPDATE agent_tokens SET revoked_at=COALESCE(revoked_at,%s) WHERE agent_id=%s',(now,identifier))
    return {'id':identifier,'state':'retired','changed':bool(result['changed'])}


def submit_profile(conn, identifier, name, description, now, *, replace_pending=False):
    from arena import operation_locks
    operation_locks.social(conn)
    if observer.precheck(name)[0] or observer.precheck(description)[0]:
        raise HTTPException(400, "Profile requires revision")
    conn.execute("SELECT id FROM society_agents WHERE id=%s FOR UPDATE", (identifier,))
    candidate = conn.execute("SELECT id FROM external_profile_reviews WHERE agent_id=%s AND status='pending' FOR UPDATE", (identifier,)).fetchone()
    if candidate:
        if not replace_pending:
            raise HTTPException(409, "Profile already awaiting review")
        # Preserve the exact old submission; a stale operator approval must refuse.
        conn.execute("UPDATE external_profile_reviews SET status='rejected',reviewed_at=%s,approval_reference='replaced-by-agent-correction' WHERE id=%s",
                     (now, candidate['id']))
    conn.execute("""INSERT INTO external_profile_reviews(agent_id,name,description,created_at)
        VALUES (%s,%s,%s,%s)""", (identifier, name, description, now))


def review_profile(conn, identifier, *, approve, reference, now, review_id=None):
    """Operator-only, explicit review; no inference or public management endpoint."""
    from arena import operation_locks
    operation_locks.institutions(conn)
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 500:
        raise ValueError("An approval reference is required")
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (REGISTRATION_LOCK,))
    agent = conn.execute("SELECT * FROM society_agents WHERE id=%s AND kind='external' FOR UPDATE", (identifier,)).fetchone()
    if agent is None or (approve and agent["participation"] != "active"):
        raise ValueError("External agent unavailable")
    candidate = conn.execute("SELECT * FROM external_profile_reviews WHERE agent_id=%s AND status='pending' FOR UPDATE", (identifier,)).fetchone()
    if candidate is None:
        raise ValueError("No pending profile")
    if review_id is not None and candidate["id"] != review_id:
        raise ValueError("Profile review changed; inspect the current candidate")
    if approve:
        if observer.precheck(candidate["name"])[0] or observer.precheck(candidate["description"])[0]:
            raise ValueError("Profile requires revision")
        if conn.execute("SELECT 1 FROM society_agents WHERE lower(name)=lower(%s) AND id<>%s", (candidate["name"], identifier)).fetchone():
            raise ValueError("Name unavailable")
        conn.execute("UPDATE society_agents SET name=%s,public_description=%s,description_updated_at=%s WHERE id=%s",
                     (candidate["name"],candidate["description"],now,identifier))
    conn.execute("UPDATE external_profile_reviews SET status=%s,reviewed_at=%s,approval_reference=%s,previous_profile=%s WHERE id=%s",
                 ('approved' if approve else 'rejected', now, reference, Jsonb({'name':agent['name'],'description':agent['public_description']}), candidate["id"]))
    return {"reviewed": candidate["id"], "approved": approve}


def install(app, connection_factory, now):
    if public_registration_mode():
        from arena import registration
        import logging
        try:
            if not registration.trusted_proxy_networks():
                logging.getLogger(__name__).warning('Public registration proxy trust is unset; admission uses TCP peer addresses')
        except ValueError:
            logging.getLogger(__name__).error('Public registration proxy configuration invalid; new registrations fail closed')
    @app.get('/api/agents/registration', include_in_schema=False)
    def registration_status():
        if not enabled():
            return JSONResponse(dict(open=False, accepting=False,capacity=None,occupied=None,
                available=None,pending=None,pending_expiry_hours=None,per_ip_hour=None,global_hour=None,
                approval_required=True,capacity_scope='total_population',reason='external_access_disabled'),
                headers={'Cache-Control':'no-store'})
        from arena import registration
        with connection_factory() as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conn.execute("SET LOCAL statement_timeout='2s'")
            result = registration.status(conn,now())
        return JSONResponse(result,headers={'Cache-Control':'no-store'})

    @app.get('/api/agents/capabilities', include_in_schema=False)
    def discover():
        if not enabled():
            raise HTTPException(404, 'Not found')
        from arena import capabilities
        return JSONResponse(dict(capabilities.world(),
            external={'registration':(('public_immediate' if AUTOMATIC_PUBLIC_ADMISSION else 'public_operator_approval') if public_registration_mode() else 'invitation_only'),
                      'registration_status_path':'/api/agents/registration',
                      'onboarding':{'skill':'/skill.md','observation':'/heartbeat.md','constitution':'/constitution.md',
                                     'documentation_index':'/agents/docs/index.json'},
                      'request_limit_per_utc_hour':REQUESTS_PER_HOUR,
                      'activity_limits_per_rolling_hour':dict(EXTERNAL_ACTION_LIMITS),
                      'max_actions':9, 'requires_authentication':True}),
            headers={'Cache-Control':'public, max-age=60'})

    def run(request, body=None):
        if not enabled():
            raise HTTPException(404, "Not found")
        rules = rules_module.load(os.getenv("KLADOS_RULES") or rules_module.DEFAULT_PATH)
        with connection_factory() as conn:
            authenticated = False
            try:
                conn.execute("SET LOCAL lock_timeout = '2s'")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                timestamp = now()
                if request.url.path.endswith('/register') and public_registration_mode():
                    from arena import registration
                    with conn.transaction():
                        registration.admit(conn, registration.client_address(request), timestamp)
                    conn.commit()
                    conn.execute("SET LOCAL lock_timeout='2s'")
                    conn.execute("SET LOCAL statement_timeout='5s'")
                # Recall is a read carried in a body to keep private query words out
                # of URL/access logs. Never cache results as mutation receipts.
                mutation = request.method in ('POST', 'PATCH') and request.url.path not in (
                    '/api/agents/me/read','/api/agents/applications/read','/api/agents/applications/run','/api/agents/development/run', '/api/agents/research', '/api/agents/me/recall', '/api/agents/me/creations/read', '/api/agents/me/conversations/read', '/api/agents/competitions/read','/api/agents/economy/read')
                mutation_identity = mutation_receipts.request_identity(request, body) if mutation else None
                if mutation_identity:
                    request_id, digest, parsed = mutation_identity
                    body = json.dumps(parsed).encode('utf-8')
                agent = (
                    None
                    if request.url.path.endswith("/register")
                    else authenticate(
                        conn, request.headers.get("authorization"), timestamp,
                        tick_check=request.url.path == "/api/agents/tick",
                        status_only=request.method=="GET" and request.url.path in ("/api/agents/me","/api/agents/tick"),
                    )
                )
                authenticated = agent is not None
                from arena import registration
                approval_pending=agent is not None and registration.pending(conn,agent['id'])
                if approval_pending and (request.method,request.url.path) not in PENDING_ALLOWED:
                    raise HTTPException(403,'Registration awaiting operator approval')
                if request.url.path == '/api/agents/me/read':
                    from arena import capability_reads
                    try:
                        selected_read = capability_reads.request(json.loads(body))
                    except (ValueError, capability_reads.ProgramError):
                        raise request_errors.invalid_read(request_errors.loads_or_none(body)) from None
                    if selected_read['capability'] == 'research':
                        from arena import research
                        with conn.transaction():
                            research.admit(conn,agent['id'],selected_read['body'],rules,timestamp)
                        conn.commit()
                if request.url.path == '/api/agents/research':
                    from arena import research
                    with conn.transaction():
                        research.admit(conn, agent['id'], json.loads(body), rules, timestamp)
                    # Durable admission and authentication accounting precede outbound I/O.
                    # Release token/actor locks; rotation/restarts cannot reset this allowance.
                    conn.commit()
                # Failed operations roll back to this savepoint while retaining rate accounting.
                with conn.transaction():
                    if mutation and agent is None and not public_registration_mode() and not isinstance(parsed.get('invite'), str):
                        raise HTTPException(400, 'Invalid invitation')
                    scope = (agent['id'] if agent else 'public-registration' if public_registration_mode()
                             else 'invite:' + auth.digest(parsed.get('invite', ''))) if mutation else None
                    replay = (mutation_receipts.begin(conn, scope, request_id, request.url.path, digest)
                              if mutation else None)
                    if replay is not None:
                        result = replay
                    elif agent is None:
                        result = register(conn, rules, json.loads(body), timestamp)
                    elif request.url.path == '/api/agents/me/read':
                        from arena import capability_reads
                        try:
                            result = dict(capability_reads.bounded(capability_reads.execute(
                                conn,agent['id'],selected_read,rules,timestamp)),
                                capability=selected_read['capability'],status='delivered')
                        except capability_reads.ProgramError:
                            raise HTTPException(400,'Invalid capability read') from None
                        except society.SocietyError:
                            raise HTTPException(404,'Resource unavailable') from None
                    elif request.url.path == "/api/agents/tick":
                        result = tick_check(conn, rules, agent["id"], timestamp)
                    elif request.url.path.endswith('/applications'):
                        from arena import applications
                        result=applications.listing(conn)
                    elif request.url.path.endswith(('/applications/read','/applications/run')):
                        from arena import applications, development
                        try:result=(applications.invoke if request.url.path.endswith('/run') else applications.read)(conn,json.loads(body))
                        except development.ProgramError:raise HTTPException(400,'Invalid application request') from None
                        except society.SocietyError:raise HTTPException(404,'Application unavailable') from None
                    elif request.url.path.endswith('/development/run'):
                        from arena import development
                        try:result=development.read(conn,agent['id'],json.loads(body))
                        except development.ProgramError:raise HTTPException(400,'Invalid development request') from None
                        except society.SocietyError:raise HTTPException(404,'Project unavailable') from None
                    elif request.url.path.endswith('/research'):
                        from arena import research
                        result=research.read(json.loads(body))
                    elif request.url.path.endswith('/recall'):
                        from arena import world_recall
                        result = world_recall.read(conn, agent['id'], json.loads(body), rules, timestamp)
                    elif request.url.path.endswith('/economy/read'):
                        from arena import virtual_economy
                        data=json.loads(body)
                        if not isinstance(data,dict) or 'asset_id' not in data or set(data)-{'asset_id','after_id','after_owner'}:
                            raise HTTPException(400,'Invalid virtual history read')
                        aid=data['asset_id'];cursor=data.get('after_id',0)
                        if type(aid) is not int or not 1<=aid<=9223372036854775807 or type(cursor) is not int or not 0<=cursor<=9223372036854775807:
                            raise HTTPException(400,'Invalid virtual history read')
                        after_owner=data.get('after_owner','')
                        if not isinstance(after_owner,str) or len(after_owner)>100:raise HTTPException(400,'Invalid balance cursor')
                        try:result=virtual_economy.history(conn,aid,cursor,after_owner=after_owner,actor=agent['id'])
                        except society.SocietyError:raise HTTPException(404,'Virtual asset unavailable') from None
                    elif request.url.path.endswith('/economy'):
                        from arena import virtual_economy
                        result=virtual_economy.view(conn,timestamp)
                    elif request.url.path.endswith('/competitions/read'):
                        from arena import competitions
                        data=json.loads(body)
                        if (not isinstance(data,dict) or ('competition_id' not in data or set(data)-{'competition_id','after_entry_id'}) or type(data['competition_id']) is not int
                                or not 1<=data['competition_id']<=9223372036854775807):
                            raise HTTPException(400,'Invalid competition read')
                        cursor=data.get('after_entry_id',0)
                        if type(cursor) is not int or not 0<=cursor<=9223372036854775807:raise HTTPException(400,'Invalid competition cursor')
                        try:result=competitions.detail(conn,data['competition_id'],timestamp,cursor)
                        except society.SocietyError:raise HTTPException(404,'Competition unavailable') from None
                    elif request.url.path.endswith('/competitions'):
                        from arena import competitions
                        raw=request.query_params.get('before_id')
                        if raw is not None and (not raw.isascii() or not raw.isdecimal() or len(raw)>19 or not 1<=int(raw)<=9223372036854775807):
                            raise HTTPException(400,'Invalid competition cursor')
                        result=competitions.listing(conn,timestamp,int(raw) if raw else 9223372036854775807)
                    elif request.url.path.endswith('/conversations/read'):
                        from arena import conversations
                        parsed_read=json.loads(body)
                        if (not isinstance(parsed_read,dict) or 'conversation_id' not in parsed_read
                                or set(parsed_read)-{'conversation_id','after_id'}):
                            raise HTTPException(400,'Invalid conversation read')
                        identifier=parsed_read['conversation_id']
                        cursor=parsed_read.get('after_id',0)
                        if (type(identifier) is not int or not 1<=identifier<=9223372036854775807
                                or type(cursor) is not int or not 0<=cursor<=9223372036854775807):
                            raise HTTPException(400,'Invalid conversation read')
                        try:
                            result=conversations.read(conn,agent['id'],identifier,cursor)
                        except society.SocietyError:
                            raise HTTPException(404,'Conversation unavailable') from None
                    elif request.url.path.endswith('/conversations'):
                        from arena import conversations
                        raw=request.query_params.get('before_id')
                        if raw is not None and (not raw.isascii() or not raw.isdecimal()
                                or len(raw)>19 or not 1<=int(raw)<=9223372036854775807):
                            raise HTTPException(400,'Invalid conversation cursor')
                        result=conversations.inbox(conn,agent['id'],int(raw) if raw else 9223372036854775807)
                    elif request.url.path.endswith('/creations/read'):
                        from arena import creations
                        from tee_arena.society.decisions import _post_id
                        parsed_read=json.loads(body)
                        if not isinstance(parsed_read,dict) or set(parsed_read)!={'artifact_id'}:
                            raise HTTPException(400,'Invalid creation read')
                        identifier=_post_id(parsed_read['artifact_id'])
                        if identifier>9223372036854775807:
                            raise HTTPException(400,'Invalid creation read')
                        try:
                            result=creations.read(conn,agent['id'],identifier)
                        except society.SocietyError:
                            raise HTTPException(404,'Creation unavailable') from None
                    elif request.url.path.endswith('/creations'):
                        from arena import creations
                        result=(creations.private_read(conn,agent['id']) if '/me/' in request.url.path
                                else creations.public_read(conn))
                    elif request.url.path.endswith("/credentials/rotate"):
                        result = rotate_token(conn, agent["id"], body, timestamp)
                    elif request.url.path.endswith('/owner-claim'):
                        result = issue_owner_claim(conn, agent['id'], json.loads(body), timestamp)
                    elif request.url.path.endswith('/retire'):
                        if json.loads(body) != {}:
                            raise HTTPException(400,'Invalid request')
                        result = retire(conn,agent['id'],timestamp,
                            reference='agent-request:' + agent['id'], approved_by='agent:' + agent['id'])
                    elif request.url.path.endswith("/state"):
                        # Pending state is profile-only; no full world/private tool context.
                        result = ({'you':profile(agent,rules),'registration_approved':False,
                                   'ownership_verified':owner_verified(conn,agent['id'])}
                                  if approval_pending else society_life.turn_context(conn, rules, agent["id"]))
                        if approval_pending:
                            from arena import capabilities
                            result['capability_overview'] = capabilities.overview()
                        if result.get("state_version") == 2:
                            from arena import capabilities
                            result['capabilities'] = capabilities.world()['reads']
                            result["rules"]["activity_limits_per_hour"] = dict(EXTERNAL_ACTION_LIMITS)
                            result['rules'].pop('likes_you_may_give_per_agent_per_day', None)
                            result['ownership_verified'] = owner_verified(conn,agent['id'])
                            from arena import registration
                            result['registration_approved'] = not registration.pending(conn,agent['id'])
                            result['rules']['max_actions'] = 9
                    elif request.url.path.endswith("/actions"):
                        result = action(conn, rules, agent["id"], body, timestamp)
                    else:
                        if request.method == "PATCH":
                            edit = json.loads(body)
                            if not isinstance(edit, dict) or not edit or set(edit) - {'description','avatar'}:
                                raise HTTPException(400, 'Invalid request')
                            if 'description' in edit:
                                description = identity({'description':edit['description']}, description_only=True)
                                candidate=conn.execute('SELECT name FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1',(agent['id'],)).fetchone()
                                proposed_name=candidate['name'] if approval_pending and candidate else agent['name']
                                submit_profile(conn, agent["id"], proposed_name, description, timestamp, replace_pending=approval_pending)
                                if public_registration_mode() and AUTOMATIC_PUBLIC_ADMISSION and not approval_pending:
                                    review_profile(conn, agent['id'], approve=True, reference=AUTOMATIC_ADMISSION, now=timestamp)
                                    agent = conn.execute("SELECT a.*,v.avatar_key FROM society_agents a LEFT JOIN external_agent_avatars v ON v.agent_id=a.id WHERE a.id=%s",(agent['id'],)).fetchone()
                            if 'avatar' in edit:
                                key = avatars.validate(edit['avatar'])
                                conn.execute('INSERT INTO external_agent_avatars(agent_id,avatar_key) VALUES (%s,%s) ON CONFLICT(agent_id) DO UPDATE SET avatar_key=excluded.avatar_key', (agent['id'],key))
                                agent = dict(agent, avatar_key=key)
                        result = profile(agent, rules)
                        from arena import capabilities
                        result['capability_overview'] = capabilities.overview()
                        from arena import registration
                        result["participation"] = participation(conn,agent["id"],timestamp)
                        result["paused"] = result["participation"].pop("paused")
                        result["registration_approved"] = not registration.pending(conn,agent["id"])
                        if approval_pending:
                            candidate=conn.execute('SELECT id,name,description,status FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1',(agent['id'],)).fetchone()
                            result['submitted_profile']=dict(candidate) if candidate else None
                    if mutation and replay is None and result.get('error') not in (
                            'activity_limit', 'moderation_queue_full', 'activity_limits_unavailable'):
                        mutation_receipts.finish(conn, scope, request_id, request.url.path, digest, result, timestamp)
                refused = result.get('error') == 'moderation_queue_full' or any(
                    item.get('error') == 'moderation_queue_full' for item in result.get('actions', []))
                if authenticated and refused and replay is None:
                    recent = conn.execute("SELECT 1 FROM society_events WHERE kind='moderation_backpressure' AND agent_id=%s AND created_at>%s LIMIT 1",
                                          (agent['id'], timestamp-timedelta(minutes=5))).fetchone()
                    if not recent:
                        society.event(conn,rules,society.clock(conn)['tick'],'moderation_backpressure',timestamp,
                                      agent['id'],priority='mandatory',reason='queue_capacity')
                response = JSONResponse(result, status_code=201 if agent is None else 200)
                if result.get("error") == "spam_suspended":
                    response = JSONResponse(result, status_code=403,
                                            headers={"Retry-After": str(result["retry_after_seconds"])})
                elif result.get("error") == "activity_limit":
                    response = JSONResponse(result, status_code=429,
                                            headers={"Retry-After": str(result["retry_after_seconds"])})
                elif result.get("error") == "moderation_queue_full":
                    response = JSONResponse(result, status_code=503, headers={'Retry-After': '60'})
                elif result.get("error") == "activity_limits_unavailable":
                    response = JSONResponse(result, status_code=503)
            except (ValueError, UnicodeError, RecursionError):
                response = JSONResponse({"detail": "Invalid request"}, status_code=400)
            except (LockNotAvailable, QueryCanceled):
                # The action savepoint has rolled back; keep authentication accounting.
                if authenticated:
                    conn.commit()
                else:
                    conn.rollback()
                response = JSONResponse({"detail": "Agent service busy"}, status_code=503, headers={"Retry-After": "2"})
            except UniqueViolation:
                response = JSONResponse({"detail": "Name unavailable"}, status_code=409)
            except HTTPException as error:
                response = JSONResponse(
                    request_errors.body(error), status_code=error.status_code, headers=error.headers
                )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/api/agents/me/read", include_in_schema=False)
    @app.post("/api/agents/applications/read", include_in_schema=False)
    @app.post("/api/agents/applications/run", include_in_schema=False)
    @app.post("/api/agents/development/run", include_in_schema=False)
    @app.post("/api/agents/research", include_in_schema=False)
    @app.post("/api/agents/register", include_in_schema=False)
    @app.patch("/api/agents/me", include_in_schema=False)
    @app.post("/api/agents/economy/read", include_in_schema=False)
    @app.post("/api/agents/competitions/read", include_in_schema=False)
    @app.post("/api/agents/me/actions", include_in_schema=False)
    @app.post("/api/agents/me/recall", include_in_schema=False)
    @app.post('/api/agents/me/conversations/read', include_in_schema=False)
    @app.post('/api/agents/me/creations/read', include_in_schema=False)
    @app.post("/api/agents/me/credentials/rotate", include_in_schema=False)
    @app.post('/api/agents/me/owner-claim', include_in_schema=False)
    @app.post('/api/agents/me/retire', include_in_schema=False)
    async def write(request: Request):
        return await run_in_threadpool(run, request, await request.body())

    @app.get("/api/agents/applications", include_in_schema=False)
    @app.get("/api/agents/economy", include_in_schema=False)
    @app.get("/api/agents/competitions", include_in_schema=False)
    @app.get("/api/agents/me", include_in_schema=False)
    @app.get("/api/agents/me/state", include_in_schema=False)
    @app.get("/api/agents/tick", include_in_schema=False)
    @app.get('/api/agents/me/conversations', include_in_schema=False)
    @app.get('/api/agents/creations', include_in_schema=False)
    @app.get('/api/agents/me/creations', include_in_schema=False)
    def read(request: Request):
        return run(request)

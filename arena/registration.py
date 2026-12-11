"""Bounded public admission and private, transactional operator decisions.

No public administration endpoint, inference, credential reissuance or society control.
Existing external identities without a registration row retain their prior permissions.
"""
import hashlib
import hmac
import ipaddress
import math
import secrets
import os
from datetime import timedelta

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from arena import activity_limits, external_agents, operation_locks, owner_attestation

MAX_CAPACITY = 10


def configured(conn):
    row = conn.execute('SELECT * FROM public_registration_settings WHERE id=1').fetchone()
    return row or dict(revision=0, is_open=False, capacity=MAX_CAPACITY, abuse_secret=None)


def occupied(conn):
    return conn.execute("""SELECT count(*) AS n FROM society_agents a
        LEFT JOIN public_registrations r ON r.agent_id=a.id
        WHERE a.kind='external' AND a.status='alive' AND a.participation<>'retired'
        AND (r.status IS NULL OR r.status<>'rejected')""").fetchone()['n']


def status(conn):
    config = configured(conn)
    used = occupied(conn)
    public = external_agents.public_registration_mode()
    try:
        trusted_proxy_networks()
        admission_available=True
    except ValueError:
        admission_available=False
    return dict(open=public and admission_available and config['is_open'] and used < config['capacity'],
                accepting=public and admission_available and config['is_open'], capacity=config['capacity'],
                occupied=used, available=max(0, config['capacity']-used),
                revision=config['revision'], approval_required=True,
                pending=conn.execute("SELECT count(*) AS n FROM public_registrations WHERE status='pending'").fetchone()['n'],
                reason=('external_access_disabled' if not public else
                        'configuration_unavailable' if not admission_available else
                        'closed' if not config['is_open'] else
                        'full' if used >= config['capacity'] else 'open'))


def _lock(conn):
    operation_locks.institutions(conn)
    conn.execute('SELECT pg_advisory_xact_lock(%s)', (external_agents.REGISTRATION_LOCK,))


def _evidence(reference, approved_by):
    for value, maximum in ((reference, 200), (approved_by, 100)):
        if (not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum
                or any(ord(c)<32 or ord(c)==127 for c in value)):
            raise ValueError('Operator and bounded verification reference required')


def _audit(conn, kind, now, reference, approved_by, agent_id=None, **data):
    recorded = conn.execute("""INSERT INTO society_events(tick,kind,agent_id,data,rules_version,created_at)
        SELECT tick,%s,%s,%s,rules_version,%s FROM society_clock""",
        (kind, agent_id, Jsonb(dict(reference=reference, approved_by=approved_by, **data)), now))
    if recorded.rowcount != 1:
        raise ValueError('Society audit clock unavailable')


def configure(conn, *, is_open, capacity, expected_revision, reference, approved_by, now, apply=False):
    _evidence(reference, approved_by)
    if type(is_open) is not bool or type(capacity) is not int or not 1 <= capacity <= MAX_CAPACITY:
        raise ValueError('Registration capacity must be between 1 and 10')
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('Expected settings revision required')
    if is_open and external_agents.public_registration_mode():
        trusted_proxy_networks()
    if apply:
        _lock(conn)
    current = configured(conn)
    if current['revision'] != expected_revision:
        raise ValueError('Registration settings changed; inspect current revision')
    if capacity < occupied(conn):
        raise ValueError('Capacity cannot be below occupied slots, including pending registrations')
    changed = current['is_open'] != is_open or current['capacity'] != capacity
    if apply and changed:
        conn.execute("""INSERT INTO public_registration_settings
            (id,revision,is_open,capacity,abuse_secret) VALUES(1,%s,%s,%s,%s)
            ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,
            is_open=excluded.is_open,capacity=excluded.capacity""",
            (current['revision']+1,is_open,capacity,current['abuse_secret'] or secrets.token_hex(32)))
        _audit(conn,'registration_settings',now,reference,approved_by,
               revision=current['revision']+1,is_open=is_open,capacity=capacity)
    return dict(preview=not apply, changed=changed, revision=current['revision']+int(apply and changed),
                is_open=is_open,capacity=capacity)


def admit(conn, peer, now):
    """Commit before registration, independently of rejected content or lost responses.

    Use only the server's trusted peer, never caller-supplied forwarding headers.
    The proxy must be configured by ops to preserve the trusted client address.
    Bucket identifiers rotate hourly and never contain raw IPs.
    """
    try:
        peer = str(ipaddress.ip_address(peer))
    except ValueError:
        raise HTTPException(503,'Registration admission unavailable') from None
    config = configured(conn)
    if not external_agents.public_registration_mode() or not config['is_open'] or not config['abuse_secret']:
        raise HTTPException(403,'Registration is closed')
    window = now.replace(minute=0,second=0,microsecond=0)
    retry = max(1,math.ceil((window+timedelta(hours=1)-now).total_seconds()))
    conn.execute('''DELETE FROM public_registration_attempts WHERE (bucket,window_start) IN
        (SELECT bucket,window_start FROM public_registration_attempts WHERE window_start<%s
         ORDER BY window_start,bucket LIMIT 64 FOR UPDATE SKIP LOCKED)''',
                 (window-timedelta(hours=1),))
    for subject, limit in (('global',60),(peer,5)):
        bucket = hmac.new(config['abuse_secret'].encode(),
                          (window.isoformat()+':'+subject).encode(),hashlib.sha256).hexdigest()
        row = conn.execute("""INSERT INTO public_registration_attempts(bucket,window_start,attempts)
            VALUES(%s,%s,1) ON CONFLICT(bucket,window_start) DO UPDATE
            SET attempts=public_registration_attempts.attempts+1
            WHERE public_registration_attempts.attempts<%s RETURNING attempts""",
            (bucket,window,limit)).fetchone()
        if row is None:
            raise HTTPException(429,'Registration request limit reached',headers={'Retry-After':str(retry)})


def trusted_proxy_networks():
    raw=os.getenv('KLADOS_TRUSTED_PROXY_CIDRS','').strip()
    if not raw:
        return []
    try:
        networks=[ipaddress.ip_network(value.strip(),strict=True) for value in raw.split(',')]
        if len(networks)>16 or any(network.prefixlen==0 for network in networks):
            raise ValueError()
        return networks
    except ValueError:
        raise ValueError('Trusted registration proxy configuration unavailable') from None


def client_address(request):
    """Trust a single overwritten forwarding value only from explicitly trusted peers."""
    try:
        peer=ipaddress.ip_address(request.client.host if request.client else '')
        networks=trusted_proxy_networks()
    except ValueError:
        raise HTTPException(503,'Registration client address unavailable') from None
    if not any(peer in network for network in networks):
        return str(peer)
    forwarded=request.headers.get('x-forwarded-for','')
    try:
        if not forwarded or forwarded!=forwarded.strip() or ',' in forwarded or '%' in forwarded:
            raise ValueError()
        return str(ipaddress.ip_address(forwarded))
    except ValueError:
        raise HTTPException(400,'Invalid proxy client address') from None


def pending(conn, identifier):
    row = conn.execute('SELECT status FROM public_registrations WHERE agent_id=%s',(identifier,)).fetchone()
    return row is not None and row['status'] != 'approved'


def listing(conn):
    # Private operator projection only: no memory, strategy, credentials or bearer digests.
    rows = conn.execute("""SELECT a.id,a.name,a.participation,a.created_at,
        r.status AS registration_status,p.id AS review_id,p.name AS proposed_name,
        p.description AS proposed_description,
        CASE WHEN o.platform='x' THEN 'x:'||o.handle_normalized ELSE o.handle_normalized END AS owner_id,
        EXISTS(SELECT 1 FROM external_owner_claims v WHERE v.agent_id=a.id AND v.status='verified')
            AS ownership_verified
        FROM society_agents a LEFT JOIN public_registrations r ON r.agent_id=a.id
        LEFT JOIN external_profile_reviews p ON p.agent_id=a.id AND p.status='pending'
        LEFT JOIN external_owner_claims o ON o.agent_id=a.id AND o.status='verified'
        WHERE a.kind='external' ORDER BY CASE WHEN r.status='pending' OR p.id IS NOT NULL THEN 0
        WHEN a.participation='active' THEN 1 ELSE 2 END,a.created_at DESC,a.id LIMIT 200""").fetchall()
    count = conn.execute("SELECT count(*) AS n FROM public_registrations WHERE status='pending'").fetchone()['n']
    return dict(registration=status(conn),pending_count=count,attention_required=count>0,
                agents=[dict(r,created_at=r['created_at'].isoformat()) for r in rows])


def decide(conn, identifier, *, operation, reference, approved_by, now,
           owner_id=None, attest=False, review_id=None, apply=False):
    _evidence(reference,approved_by)
    if operation not in ('approve','reject','suspend'):
        raise ValueError('Unknown registration decision')
    if operation == 'approve' and (attest is not True or not owner_id or type(review_id) is not int):
        raise ValueError('Exact reviewed profile, verified owner and explicit attestation required')
    if apply:
        # Match authentication: token before society/institution/agent locks.
        token = conn.execute('SELECT agent_id,suspended,revoked_at FROM agent_tokens WHERE agent_id=%s FOR UPDATE',(identifier,)).fetchone()
        if operation=='approve' and (token is None or token['suspended'] or token['revoked_at'] is not None):
            raise ValueError('Approval cannot override credential suspension or revocation')
        _lock(conn)
        conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                     (activity_limits.LOCK_NAMESPACE,identifier))
    agent = conn.execute("SELECT * FROM society_agents WHERE id=%s AND kind='external'"+
                         (' FOR UPDATE' if apply else ''),(identifier,)).fetchone()
    if agent is None:
        raise ValueError('External agent unavailable')
    record = conn.execute('SELECT status FROM public_registrations WHERE agent_id=%s',(identifier,)).fetchone()
    candidate = conn.execute("SELECT id,status FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1",
                             (identifier,)).fetchone()
    if operation == 'approve':
        if (record and record['status']=='rejected') or agent['participation']!='active':
            raise ValueError('Approval cannot override a rejection or participation restriction')
        if candidate is None or candidate['id'] != review_id:
            raise ValueError('Profile review changed; inspect the current candidate')
        if candidate['status'] not in ('pending','approved'):
            raise ValueError('Profile requires revision')
        if not apply:
            owner_attestation.verify(conn,identifier,owner_id=owner_id,reference=reference,
                approved_by=approved_by,attest=attest,now=now,apply=False)
        else:
            if candidate['status']=='pending':
                external_agents.review_profile(conn,identifier,approve=True,reference=reference,
                    now=now,review_id=review_id)
            owner_attestation.verify(conn,identifier,owner_id=owner_id,reference=reference,
                approved_by=approved_by,attest=attest,now=now,apply=True)
    elif operation == 'reject':
        if record is None or record['status'] not in ('pending','rejected'):
            raise ValueError('Only a pending public registration can be rejected; use suspend for active agents')
        if apply and record['status']=='pending':
            if candidate and candidate['status']=='pending':
                external_agents.review_profile(conn,identifier,approve=False,reference=reference,
                    now=now,review_id=candidate['id'])
            external_agents.control_agent(conn,identifier,'revoke',now)
            # A never-approved registration must not strand its verified owner.
            # Preserve the proof rows as superseded evidence, not an active binding.
            conn.execute("UPDATE external_owner_claims SET status='superseded' WHERE agent_id=%s AND status IN ('pending','verified')",(identifier,))
    elif apply:
        external_agents.control_agent(conn,identifier,'suspend',now)
    target = 'approved' if operation=='approve' else 'rejected' if operation=='reject' else None
    changed = record is not None and target is not None and record['status'] != target
    if apply:
        if changed:
            conn.execute('UPDATE public_registrations SET status=%s,reviewed_at=%s,reference=%s,approved_by=%s WHERE agent_id=%s',
                         (target,now,reference,approved_by,identifier))
        _audit(conn,'registration_'+operation,now,reference,approved_by,identifier,
               review_id=review_id)
    return dict(agent_id=identifier,operation=operation,preview=not apply)

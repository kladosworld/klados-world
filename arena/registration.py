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
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from psycopg.types.json import Jsonb

from arena import activity_limits, external_agents, operation_locks

DEFAULT_CAPACITY = 50


def configured(conn):
    row = conn.execute('SELECT * FROM public_registration_settings WHERE id=1').fetchone()
    return row or dict(revision=0, is_open=False, capacity=DEFAULT_CAPACITY, abuse_secret=None,
                       pending_expiry_hours=72,per_ip_hour=5,global_hour=60)


def _now(value=None):
    return value if value is not None else datetime.now(timezone.utc)


def cutoff(conn, now=None, *, expiry_hours=None):
    hours=configured(conn)['pending_expiry_hours'] if expiry_hours is None else expiry_hours
    return _now(now)-timedelta(hours=hours)


def expired(conn, identifier, now=None):
    row=conn.execute("SELECT 1 FROM public_registrations WHERE agent_id=%s AND status='pending' AND created_at<=%s",
                     (identifier,cutoff(conn,now))).fetchone()
    return row is not None


def occupied(conn, now=None, *, expiry_hours=None):
    return conn.execute("""SELECT count(*) AS n FROM society_agents a
        LEFT JOIN public_registrations r ON r.agent_id=a.id
        WHERE a.kind IN ('founder','external') AND a.status='alive' AND a.participation<>'retired'
        AND (r.status IS NULL OR r.status='approved' OR (r.status='pending' AND r.created_at>%s))""",
        (cutoff(conn,now,expiry_hours=expiry_hours),)).fetchone()['n']


def status(conn, now=None):
    config = configured(conn)
    used = occupied(conn,now)
    public = external_agents.public_registration_mode()
    try:
        trusted_proxy_networks()
        admission_available=True
    except ValueError:
        admission_available=False
    return dict(open=public and admission_available and config['is_open'] and used < config['capacity'],
                is_open=config['is_open'],
                accepting=public and admission_available and config['is_open'], capacity=config['capacity'],
                occupied=used, available=max(0, config['capacity']-used),
                revision=config['revision'], approval_required=not (public and external_agents.AUTOMATIC_PUBLIC_ADMISSION), capacity_scope='total_population',
                pending_expiry_hours=config['pending_expiry_hours'],
                per_ip_hour=config['per_ip_hour'],global_hour=config['global_hour'],
                pending=conn.execute("SELECT count(*) AS n FROM public_registrations WHERE status='pending' AND created_at>%s",
                                     (cutoff(conn,now),)).fetchone()['n'],
                reason=('invitation_only' if not public else
                        'configuration_unavailable' if not admission_available else
                        'closed' if not config['is_open'] else
                        'full' if used >= config['capacity'] else 'open'))


def expire_pending(conn, now):
    """Bounded lazy cleanup; logical expiry never depends on winning these locks.

    Token rows precede the society/institution/registration leases. SKIP LOCKED
    avoids waiting for an authentication/approval that already owns a token.
    Recheck settings/deadlines under the leases; preserve every historical row.
    Call only at transaction entry, before taking any shared society/actor lease.
    """
    candidates=conn.execute("""SELECT t.agent_id FROM agent_tokens t
        JOIN public_registrations r ON r.agent_id=t.agent_id
        WHERE r.status='pending' AND r.created_at<=%s
        ORDER BY t.agent_id LIMIT 64 FOR UPDATE OF t SKIP LOCKED""",(cutoff(conn,now),)).fetchall()
    if not candidates:return 0
    _lock(conn)
    count=0
    for item in candidates:
        identifier=item['agent_id']
        if not expired(conn,identifier,now):continue
        conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                     (activity_limits.LOCK_NAMESPACE,identifier))
        candidate=conn.execute("SELECT id,status FROM external_profile_reviews WHERE agent_id=%s ORDER BY id DESC LIMIT 1",
                               (identifier,)).fetchone()
        if candidate and candidate['status']=='pending':
            external_agents.review_profile(conn,identifier,approve=False,reference='expired',now=now,review_id=candidate['id'])
        external_agents.control_agent(conn,identifier,'revoke',now)
        conn.execute("UPDATE external_owner_claims SET status='superseded' WHERE agent_id=%s AND status IN ('pending','verified')",(identifier,))
        conn.execute("UPDATE public_registrations SET status='rejected',reviewed_at=%s,reference='expired',approved_by='registration-expiry' WHERE agent_id=%s",
                     (now,identifier))
        _audit(conn,'registration_expired',now,'expired','registration-expiry',identifier)
        count+=1
    return count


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


def configure(conn, *, is_open, capacity, expected_revision, reference, approved_by, now, apply=False,
              pending_expiry_hours=None, per_ip_hour=None, global_hour=None):
    if reference is None or (isinstance(reference,str) and not reference.strip()
                             and not any(ord(c)<32 or ord(c)==127 for c in reference)):
        reference = 'operator registration settings'
    _evidence(reference, approved_by)
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError('Expected settings revision required')
    if apply:
        expire_pending(conn,now)
        _lock(conn)
    current = configured(conn)
    if current['revision'] != expected_revision:
        raise ValueError('Registration settings changed; inspect current revision')
    is_open=current['is_open'] if is_open is None else is_open
    capacity=current['capacity'] if capacity is None else capacity
    if type(is_open) is not bool or type(capacity) is not int or capacity<1:
        raise ValueError('Population capacity must be a positive integer')
    values={}
    for key,value,maximum in [('pending_expiry_hours',pending_expiry_hours,168),
                              ('per_ip_hour',per_ip_hour,60),('global_hour',global_hour,60)]:
        value=current[key] if value is None else value
        if type(value) is not int or not 1<=value<=maximum:
            raise ValueError('Registration expiry or rate limit is outside its permitted range')
        values[key]=value
    # Increasing the window must not resurrect a logically expired credential.
    # Token cleanup is SKIP LOCKED; refuse this change until busy expirations drain.
    if apply and values['pending_expiry_hours']>current['pending_expiry_hours'] and conn.execute(
            "SELECT 1 FROM public_registrations WHERE status='pending' AND created_at<=%s LIMIT 1",
            (cutoff(conn,now),)).fetchone():
        raise ValueError('Expired registrations are being finalized; retry after refresh')
    if is_open and external_agents.public_registration_mode():trusted_proxy_networks()
    if capacity<occupied(conn,now,expiry_hours=values['pending_expiry_hours']):
        raise ValueError('Capacity cannot be below occupied slots, including pending registrations')
    values.update(is_open=is_open,capacity=capacity)
    changed=any(current[key]!=value for key,value in values.items())
    if apply and changed:
        conn.execute("""INSERT INTO public_registration_settings
            (id,revision,is_open,capacity,abuse_secret,pending_expiry_hours,per_ip_hour,global_hour)
            VALUES(1,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,is_open=excluded.is_open,
            capacity=excluded.capacity,pending_expiry_hours=excluded.pending_expiry_hours,
            per_ip_hour=excluded.per_ip_hour,global_hour=excluded.global_hour""",
            (current['revision']+1,is_open,capacity,current['abuse_secret'] or secrets.token_hex(32),
             values['pending_expiry_hours'],values['per_ip_hour'],values['global_hour']))
        _audit(conn,'registration_settings',now,reference,approved_by,
               revision=current['revision']+1,**values)
    return dict(preview=not apply,changed=changed,revision=current['revision']+int(apply and changed),**values)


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
    for subject, limit in (('global',config['global_hour']),(peer,config['per_ip_hour'])):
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
    return row is None or row['status'] != 'approved'


def listing(conn, now=None):
    now=_now(now)
    expire_pending(conn,now)
    # Latest immutable profile candidate, including an already-approved Murphy
    # profile. Admission is a separate explicit decision; never infer it here.
    rows=conn.execute("""SELECT a.id,a.name,a.participation,a.created_at,
        r.status AS registration_status,p.id AS review_id,p.status AS review_status,
        p.name AS proposed_name,p.description AS proposed_description,
        t.suspended,t.revoked_at
        FROM society_agents a LEFT JOIN public_registrations r ON r.agent_id=a.id
        LEFT JOIN LATERAL (SELECT id,status,name,description FROM external_profile_reviews
            WHERE agent_id=a.id ORDER BY id DESC LIMIT 1) p ON true
        LEFT JOIN agent_tokens t ON t.agent_id=a.id
        WHERE a.kind='external' ORDER BY CASE WHEN r.status='pending' OR p.status='pending' THEN 0
        ELSE 1 END,a.created_at DESC,a.id LIMIT 200""").fetchall()
    agents=[]
    from arena import external_agents
    for row in rows:
        item=dict(row,created_at=row['created_at'].isoformat())
        item.pop('revoked_at',None)
        item['admission']=external_agents.participation(conn,row['id'],now)
        item['can_approve']=(row['participation']=='active' and not row['suspended'] and row['revoked_at'] is None
            and row['review_status'] in ('pending','approved')
            and (pending(conn,row['id']) or row['review_status']=='pending')
            and not expired(conn,row['id'],now) and row['registration_status']!='rejected')
        agents.append(item)
    count=sum(a['can_approve'] for a in agents)
    return dict(registration=status(conn,now),pending_count=count,attention_required=count>0,agents=agents)


def decide(conn, identifier, *, operation, reference, approved_by, now,
           owner_id=None, attest=False, review_id=None, apply=False):
    if reference is None or reference=='':reference='operator '+operation
    _evidence(reference,approved_by)
    if operation not in ('approve','reject','suspend'):
        raise ValueError('Unknown registration decision')
    if operation == 'approve' and type(review_id) is not int:
        raise ValueError('Exact reviewed profile required')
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
        if expired(conn,identifier,now):
            raise ValueError('Registration expired; a fresh registration is required')
        if (record and record['status']=='rejected') or agent['participation']!='active':
            raise ValueError('Approval cannot override a rejection or participation restriction')
        if candidate is None or candidate['id'] != review_id:
            raise ValueError('Profile review changed; inspect the current candidate')
        if candidate['status'] not in ('pending','approved'):
            raise ValueError('Profile requires revision')
        if apply and candidate['status']=='pending':
            external_agents.review_profile(conn,identifier,approve=True,reference=reference,
                now=now,review_id=review_id)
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
    changed = target is not None and (record is None or record['status'] != target)
    if apply:
        if changed:
            conn.execute('''INSERT INTO public_registrations(agent_id,status,created_at,reviewed_at,reference,approved_by)
                VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(agent_id) DO UPDATE SET status=excluded.status,
                reviewed_at=excluded.reviewed_at,reference=excluded.reference,approved_by=excluded.approved_by''',
                (identifier,target,agent['created_at'],now,reference,approved_by))
        _audit(conn,'registration_'+operation,now,reference,approved_by,identifier,
               review_id=review_id)
    return dict(agent_id=identifier,operation=operation,preview=not apply)

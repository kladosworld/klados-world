"""Private operator attestation for invited owners; never a public recovery bypass."""
import re
from datetime import timedelta
from uuid import uuid4

from psycopg.types.json import Jsonb

from arena import activity_limits, administration, auth, external_agents, operation_locks


def owner_key(owner_id):
    """Use one stable private identity across proofs; X aliases share existing keys."""
    if not isinstance(owner_id, str):
        raise ValueError('A stable operator:owner-id or x:handle is required')
    if owner_id.startswith('x:'):
        try:
            handle = external_agents.normalize_handle(owner_id[2:])
        except external_agents.HTTPException:
            raise ValueError('Invalid X owner alias') from None
        return 'x:' + handle, auth.digest(handle)
    if re.fullmatch(r'operator:[a-z0-9][a-z0-9_.-]{0,79}', owner_id) is None:
        raise ValueError('A stable operator:owner-id or x:handle is required')
    return owner_id, auth.digest(owner_id)


def verify(conn, identifier, *, owner_id, reference, approved_by, attest, now, apply=False):
    """Caller commits proof and audit together. Preview is read-only; apply is explicit.

    The operator verifies ownership privately and reuses the same canonical owner
    ID on replacement or later proof. If an X identity is already known, use its
    x:handle alias, not a second operator ID. No network request or token issuance.
    """
    canonical, digest = owner_key(owner_id)
    for value, maximum in ((reference, 200), (approved_by, 100)):
        if (not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum
                or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError('Bounded ownership evidence reference and operator are required')
    if attest is not True:
        raise ValueError('Explicit verified-ownership attestation is required')
    if apply:
        operation_locks.institutions(conn)
        conn.execute('SELECT pg_advisory_xact_lock(%s)', (external_agents.REGISTRATION_LOCK,))
        conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                     (activity_limits.LOCK_NAMESPACE, identifier))
    agent = conn.execute("SELECT * FROM society_agents WHERE id=%s AND kind='external'" +
                         (' FOR UPDATE' if apply else ''), (identifier,)).fetchone()
    if (agent is None or agent['status'] != 'alive' or agent['participation'] != 'active'
            or not administration.is_active(conn, identifier, lock=apply)):
        raise ValueError('External agent unavailable')
    verified = conn.execute("SELECT * FROM external_owner_claims WHERE status='verified' "
                            'AND (agent_id=%s OR handle_sha256=%s)', (identifier, digest)).fetchall()
    if verified:
        if len(verified) == 1 and verified[0]['agent_id'] == identifier and verified[0]['handle_sha256'] == digest:
            return {'agent_id': identifier, 'id': verified[0]['id'], 'status': 'verified',
                    'changed': False, 'preview': not apply}
        raise ValueError('Owner or agent already has a verified binding')
    if not apply:
        return {'agent_id': identifier, 'status': 'unverified', 'changed': False, 'preview': True}
    conn.execute("UPDATE external_owner_claims SET status='superseded' "
                 "WHERE agent_id=%s AND status='pending'", (identifier,))
    claim = conn.execute('''INSERT INTO external_owner_claims
        (agent_id,platform,handle_normalized,handle_sha256,challenge_sha256,
         issued_at,expires_at,status,verified_by,verified_at,reference)
        VALUES (%s,'operator',%s,%s,%s,%s,%s,'verified',%s,%s,%s) RETURNING id''',
        (identifier, canonical, digest, auth.digest('operator-attestation:' + uuid4().hex),
         now, now + timedelta(hours=24), approved_by.strip(), now, reference.strip())).fetchone()
    conn.execute('''INSERT INTO society_events(tick,kind,agent_id,data,rules_version,created_at)
        SELECT tick,'external_owner_verified',%s,%s,rules_version,%s FROM society_clock''',
        (identifier, Jsonb(dict(claim_id=claim['id'], method='operator', owner_sha256=digest)), now))
    return {'agent_id': identifier, 'id': claim['id'], 'status': 'verified',
            'changed': True, 'preview': False}

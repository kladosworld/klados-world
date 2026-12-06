"""Deterministic agent-scoped spam controls over durable action identities.

Only exact repeated submissions in the same post/reply context accrue strikes.
Topic similarity, disagreement and Observer labels never authorize a sanction.
Callers hold the activity advisory lock and commit audit with the action receipt.
"""
from datetime import datetime, timedelta, timezone
import math
import unicodedata

from arena import activity_limits, society, eras

DURATION = timedelta(hours=6)
POLICY = 'spam-v2-action'
EVENTS = ('spam_warning', 'spam_suspension')


def normalized(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


def exact_duplicate(conn, agent_id, text, reply_to, now):
    """Only recent current-era exact submissions; old greetings are not offenses."""
    now = society._utc(now)
    rows = conn.execute(f'''SELECT text,reply_to FROM society_posts WHERE author_id=%s
        AND created_at>%s AND created_at<=%s AND created_at>={eras.SINCE}
        ORDER BY id DESC LIMIT 5''', (agent_id, now-timedelta(hours=1), now)).fetchall()
    return any(row['reply_to'] == reply_to and normalized(row['text']) == normalized(text) for row in rows)


def status(conn, agent_id, now):
    row = conn.execute("""SELECT data FROM society_events WHERE agent_id=%s
        AND kind='spam_suspension' ORDER BY id DESC LIMIT 1""", (agent_id,)).fetchone()
    if row is None:
        return None
    until = datetime.fromisoformat(row['data']['expires_at']).astimezone(timezone.utc)
    now = society._utc(now)
    if until <= now:
        return None
    return {'reason': 'repeated_spam', 'expires_at': until.isoformat(),
            'retry_after_seconds': max(1, math.ceil((until - now).total_seconds()))}


def check(conn, agent_id, action, now):
    if action not in ('post', 'reply', 'like'):
        return
    restriction = status(conn, agent_id, now)
    if restriction is not None:
        raise Restricted(restriction)


class Restricted(society.SocietyError):
    def __init__(self, restriction):
        super().__init__('spam_suspended')
        self.restriction = restriction


def record_duplicate(conn, rules, agent_id, tick, text, now, *, action_key, reply_to):
    """The caller's validated duplicate refusal is audited outside its savepoint.

    Durable per-item keys work for independent external requests and founder
    batches. A replay cannot multiply strikes or extend an active restriction.
    No claimed founder turn is required and no moderation label is consulted.
    """
    if not isinstance(action_key, str) or not action_key:
        raise society.SocietyError('spam_action_identity_required')
    conn.execute('SELECT pg_advisory_xact_lock(%s,hashtext(%s))',
                 (activity_limits.LOCK_NAMESPACE, agent_id))
    previous = conn.execute("""SELECT kind,data FROM society_events WHERE agent_id=%s
        AND kind=ANY(%s) AND data->>'offense_key'=%s ORDER BY id DESC LIMIT 1""",
        (agent_id, list(EVENTS), action_key)).fetchone()
    if previous:
        return {'level': 'warning' if previous['kind'] == 'spam_warning' else 'suspended',
                'expires_at': previous['data'].get('expires_at')}
    if not exact_duplicate(conn, agent_id, text, reply_to, now):
        return None
    restriction = status(conn, agent_id, now)
    if restriction is not None:
        return dict(restriction, level='suspended')
    last = conn.execute("""SELECT kind,data FROM society_events WHERE agent_id=%s
        AND kind=ANY(%s) ORDER BY id DESC LIMIT 1""", (agent_id, list(EVENTS))).fetchone()
    repeated = last is not None and last['kind'] == 'spam_warning'
    now = society._utc(now)
    until = now + DURATION if repeated else None
    society.event(conn, rules, tick, 'spam_suspension' if repeated else 'spam_warning', now, agent_id,
                  policy_version=POLICY, reason='duplicate_post', evidence=text[:280],
                  offense_key=action_key, source='deterministic_exact_duplicate', reply_to=reply_to,
                  started_at=now.isoformat(), expires_at=until.isoformat() if until else None)
    return {'level': 'suspended' if repeated else 'warning',
            'expires_at': until.isoformat() if until else None}


def feedback(conn, agent_id, now):
    last = conn.execute("SELECT kind,data FROM society_events WHERE agent_id=%s AND kind=ANY(%s) ORDER BY id DESC LIMIT 1",
                        (agent_id, list(EVENTS))).fetchone()
    if last is None:
        return None
    if last['kind'] == 'spam_warning':
        return {'level': 'warning', 'reason': 'duplicate_post', 'started_at': last['data']['started_at']}
    restriction = status(conn, agent_id, now)
    return dict(restriction, level='suspended') if restriction else None


def history(conn, agent_id):
    """Operator-only bounded evidence; the complete append-only stream is retained."""
    return [dict(row, created_at=row['created_at'].isoformat()) for row in conn.execute(
        "SELECT id,kind,created_at,data FROM society_events WHERE agent_id=%s AND kind=ANY(%s) ORDER BY id DESC LIMIT 20",
        (agent_id, list(EVENTS)))]

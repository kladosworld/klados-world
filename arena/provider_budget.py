"""Shared paid-only provider hold. State is append-only private society events."""
from datetime import timedelta
import re

from psycopg.types.json import Jsonb

from arena import operation_locks
from tee_arena import gateway as gateway_module

STATE_LOCK = 73423212
PROBE_LOCK = 73423213
EVENTS = ('paid_inference_suspended', 'paid_inference_resumed')


class ManagedGateway:
    """Keep the existing gateway and accounting; observe only its paid outcome."""
    def __init__(self, gateway, worker):
        object.__setattr__(self, 'gateway', gateway)
        object.__setattr__(self, 'worker', worker)

    def __getattr__(self, name):
        return getattr(self.gateway, name)

    def __setattr__(self, name, value):
        setattr(self.gateway, name, value)

    def call(self, **kwargs):
        return self.worker._managed_paid_call(self.gateway, **kwargs)


class ProviderBudget:
    def __init__(self, conn, now):
        self.conn, self.now = conn, now
        self.probe = False
        self.suspension = None
        self.lease_id = None

    def state(self):
        row = self.conn.execute("SELECT id,kind,data,created_at FROM society_events "
                                "WHERE kind=ANY(%s) ORDER BY id DESC LIMIT 1", (list(EVENTS),)).fetchone()
        if row is None or row['kind'] == 'paid_inference_resumed':
            return None
        data = row['data']
        if (data.get('reason') != 'provider_budget' or type(data.get('backoff_seconds')) is not int
                or not 300 <= data['backoff_seconds'] <= 3600
                or (data.get('retry_after') is not None and
                    (type(data['retry_after']) is not int or not 1 <= data['retry_after'] <= 3600))):
            raise gateway_module.GatewayError('accounting_unavailable')
        return row

    def admit(self):
        """Inside the social reservation transaction, before the ledger reserve.

        Only a recovery probe takes a session lock across provider IO. It is not a
        database transaction/row lock, does not block free activity and is released
        automatically if this physical session dies.
        """
        self.conn.execute('SELECT pg_advisory_xact_lock(%s)', (STATE_LOCK,))
        state = self.state()
        if state is None:
            return
        until = state['created_at'] + timedelta(seconds=max(
            state['data']['backoff_seconds'], state['data'].get('retry_after') or 0))
        previous = self.conn.execute("SELECT created_at FROM society_events "
            "WHERE kind='paid_inference_probe' AND data->>'suspension_id'=%s ORDER BY id DESC LIMIT 1",
            (str(state['id']),)).fetchone()
        if previous is not None:
            until = max(until, previous['created_at'] + timedelta(seconds=state['data']['backoff_seconds']))
        if self.now() < until:
            raise gateway_module.GatewayError('paid_operations_suspended', reason='provider_budget')
        if not self.conn.execute('SELECT pg_try_advisory_lock(%s) AS ok', (PROBE_LOCK,)).fetchone()['ok']:
            raise gateway_module.GatewayError('paid_operations_suspended', reason='provider_budget')
        self.probe, self.suspension = True, state
        # Committed with the reservation transaction before any provider IO.
        # Survives session loss/worker death; no immediate probe after uncertain IO.
        self.event('paid_inference_probe', dict(suspension_id=state['id'],
                                               backoff_seconds=state['data']['backoff_seconds']))

    def event(self, kind, data):
        self.conn.execute('''INSERT INTO society_events(tick,kind,data,rules_version,created_at)
            SELECT tick,%s,%s,rules_version,%s FROM society_clock''', (kind, Jsonb(data), self.now()))

    def refused(self, error):
        self.conn.rollback()
        with self.conn.transaction():
            operation_locks.social(self.conn)
            self.conn.execute('SELECT pg_advisory_xact_lock(%s)', (STATE_LOCK,))
            state = self.state()
            if state is not None and not self.probe:
                return  # Concurrent initial refusals do not multiply transitions.
            backoff = min(3600, state['data']['backoff_seconds'] * 2) if state else 300
            lease_id = self.lease_id
            if not isinstance(lease_id, str) or re.fullmatch('[0-9a-f]{32}', lease_id) is None:
                lease_id = None
            self.event('paid_inference_suspended', dict(reason='provider_budget', status=error.status,
                limit_source=error.limit_source, lease_id=lease_id, retry_after=error.retry_after,
                backoff_seconds=backoff))

    def succeeded(self):
        if not self.probe:
            return
        self.conn.rollback()
        with self.conn.transaction():
            operation_locks.social(self.conn)
            self.conn.execute('SELECT pg_advisory_xact_lock(%s)', (STATE_LOCK,))
            state = self.state()
            if state is not None and state['id'] == self.suspension['id']:
                self.event('paid_inference_resumed', dict(reason='provider_budget'))

    def finish(self):
        try:
            if self.probe:
                self.conn.rollback()
                with self.conn.transaction():
                    self.conn.execute('SELECT pg_advisory_unlock(%s)', (PROBE_LOCK,))
        except Exception:
            self.conn.close()  # A failed unlock must not leave a live session holding the probe.
            raise
        finally:
            self.probe, self.suspension, self.lease_id = False, None, None

"""Synthetic provider credit recovery; no real service, credential or live ledger."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from datetime import timedelta
import io
from pathlib import Path
import tempfile
import threading

from psycopg import sql, Error as DatabaseError

from arena import db, society, worker
from tee_arena import gateway, paid_control, store
from tests.arena_support import DSN
from tests.test_arena_society_life import MODEL, OBSERVER, RULES, WorkerCase


REST = '{"action":"rest"}'


def exhausted(_request):
    class BudgetRefusal(Exception):
        status_code = 402
        body = {'metadata': {'limit_source': 'openrouter_credits'}}
    raise BudgetRefusal('Never retain this PRIVATE_PROVIDER_MESSAGE')


class ProviderBudgetTests(WorkerCase):
    def make_budget(self, script=None, authorizer=None):
        original = self.make(script or {name: REST for name in ('Alder', 'Birch', 'Cedar', 'Hazel')})
        actual = original.gateway.gateway
        actual.paid_authorizer = authorizer
        return worker.Worker(self.conn, RULES, actual, observer_gateway=actual,
                             now=lambda: self.now.replace(minute=59), paid_now=lambda: self.now,
                             sleep=lambda _delay: None)

    def invoke(self, run, key, *, observer=False):
        content = '<post>synthetic</post>' if observer else '<klados_state>\n{"you":{"name":"Alder"}}\n</klados_state>'
        target = run.observer_gateway if observer else run.gateway
        return target.call(account=worker.OBSERVER_ACCOUNT if observer else worker.ACCOUNT,
            role='observer' if observer else 'agent', model_id=OBSERVER if observer else MODEL,
            system='Synthetic test', messages=[{'role': 'user', 'content': content}],
            max_output_tokens=100, request_id=key)

    def events(self, kind):
        return self.conn.execute('SELECT * FROM society_events WHERE kind=%s ORDER BY id', (kind,)).fetchall()

    def test_one_refusal_financial_rests_restart_and_free_clock_continuity(self):
        run = self.make_budget({'Alder': exhausted, 'Birch': REST, 'Cedar': REST, 'Hazel': REST})
        summary = run.run(screening=False)
        self.assertEqual(summary.get('financial_rests'), 4)
        self.assertFalse(summary['stopped'])
        self.assertEqual(summary['failed'], 0)
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(len(self.events('paid_inference_suspended')), 1)
        self.assertEqual(run.gateway.ledger.totals()['charged'], 0)
        before = run.gateway.ledger.path.read_bytes()
        restarted = worker.Worker(self.conn, RULES, run.gateway.gateway,
            observer_gateway=run.gateway.gateway, now=lambda: self.now, paid_now=lambda: self.now)
        for index in range(3):
            with self.assertRaises(gateway.GatewayError) as caught:
                self.invoke(restarted, 'blocked:' + str(index), observer=index == 2)
            self.assertEqual(caught.exception.reason, 'provider_budget')
        self.assertEqual(before, run.gateway.ledger.path.read_bytes())
        self.assertEqual(len(self.provider.requests), 1)
        tick = society.clock(self.conn)['tick']
        self.hours(1)
        self.assertGreater(society.clock(self.conn)['tick'], tick)
        self.assertFalse(society.clock(self.conn)['paused'])

    def test_fresh_lease_elapsed_backoff_repeat_and_success_reset(self):
        verified = [self.now - timedelta(seconds=1)]
        def authorize(**kwargs):
            bound = kwargs.get('verified_after')
            return (paid_control.Decision(False, 'provider_budget') if bound and verified[0] <= bound
                    else paid_control.Decision(True, lease_id='a'*32))
        run = self.make_budget({'Alder': exhausted}, authorize)
        with self.assertRaises(gateway.GatewayError):
            self.invoke(run, 'first')
        first = self.events('paid_inference_suspended')[0]
        self.assertEqual(first['data']['backoff_seconds'], 300)
        self.assertEqual(first['data']['lease_id'], 'a'*32)
        self.now += timedelta(seconds=299)
        with self.assertRaises(gateway.GatewayError):
            self.invoke(run, 'too-soon')
        self.now += timedelta(seconds=1)
        before = run.gateway.ledger.path.read_bytes()
        with self.assertRaises(gateway.GatewayError) as caught:
            self.invoke(run, 'old-lease')
        self.assertEqual(caught.exception.reason, 'provider_budget')
        self.assertEqual(before, run.gateway.ledger.path.read_bytes())
        verified[0] = self.now
        with self.assertRaises(gateway.GatewayError):
            self.invoke(run, 'repeat')
        self.assertEqual(len(self.provider.requests), 2)
        self.assertEqual(self.events('paid_inference_suspended')[-1]['data']['backoff_seconds'], 600)
        self.now += timedelta(seconds=600)
        verified[0] = self.now
        self.provider.script['Alder'] = REST
        self.invoke(run, 'success')
        self.assertEqual(len(self.events('paid_inference_resumed')), 1)
        self.provider.script['Alder'] = exhausted
        with self.assertRaises(gateway.GatewayError):
            self.invoke(run, 'new-cycle')
        self.assertEqual(self.events('paid_inference_suspended')[-1]['data']['backoff_seconds'], 300)

    def test_only_one_probe_across_connections_and_no_transaction_lock_during_io(self):
        run = self.make_budget({'Alder': exhausted})
        with self.assertRaises(gateway.GatewayError):
            self.invoke(run, 'seed')
        self.now += timedelta(seconds=300)
        started, release = threading.Event(), threading.Event()
        def wait(_request):
            started.set()
            if not release.wait(5):
                raise AssertionError('Synthetic probe timed out')
            return REST
        self.provider.script['Alder'] = wait
        def probe():
            with db.connect(DSN) as conn:
                conn.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(self.schema)))
                actual = run.gateway.gateway
                other = worker.Worker(conn, RULES, actual, now=lambda: self.now, paid_now=lambda: self.now)
                return self.invoke(other, 'probe')
        self.conn.commit()
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(probe)
            try:
                self.assertTrue(started.wait(5))
                with self.assertRaises(gateway.GatewayError) as caught:
                    self.invoke(run, 'competing')
                self.assertEqual(caught.exception.reason, 'provider_budget')
                self.hours(1)  # Free exclusive tick lease must not wait on provider IO.
                self.assertFalse(society.clock(self.conn)['paused'])
                self.conn.commit()
            finally:
                release.set()
            result.result(timeout=5)
        self.assertEqual(len(self.provider.requests), 2)

    def test_observer_budget_outage_keeps_post_pending_without_retry_penalty(self):
        run = self.make_budget({'Alder': REST, 'observer': exhausted})
        self.conn.execute("INSERT INTO society_posts(author_id,tick,text,status,created_at) VALUES ('alder',1,'Synthetic pending content.','pending',%s)", (self.now,))
        self.conn.commit()
        from unittest.mock import patch
        with patch.dict('os.environ', KLADOS_MODERATION_MODE='observer-only'):
            run.screen()
            run.screen()
        row = self.conn.execute('SELECT status,screen_failures FROM society_posts').fetchone()
        self.assertEqual((row['status'], row['screen_failures']), ('pending', 0))
        self.assertEqual(len(self.provider.requests), 1)
        self.assertEqual(len(self.events('paid_inference_suspended')), 1)
        self.assertFalse(society.clock(self.conn)['paused'])

    def test_database_session_loss_during_probe_does_not_authorize_another_probe(self):
        run = self.make_budget({'Alder': exhausted})
        with self.assertRaises(gateway.GatewayError):
            self.invoke(run, 'initial-refusal')
        self.now += timedelta(seconds=300)
        started, release = threading.Event(), threading.Event()
        backend = []
        def wait(_request):
            started.set()
            if not release.wait(5):
                raise AssertionError('Synthetic probe timed out')
            return REST
        self.provider.script['Alder'] = wait
        def probe():
            with db.connect(DSN) as conn:
                conn.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(self.schema)))
                backend.append(conn.execute('SELECT pg_backend_pid() AS pid').fetchone()['pid'])
                other = worker.Worker(conn, RULES, run.gateway.gateway,
                    now=lambda: self.now, paid_now=lambda: self.now)
                return self.invoke(other, 'uncertain-probe')
        self.conn.commit()
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(probe)
            try:
                self.assertTrue(started.wait(5))
                self.assertTrue(self.conn.execute('SELECT pg_terminate_backend(%s) AS stopped',
                                                 (backend[0],)).fetchone()['stopped'])
                self.conn.commit()
                before = run.gateway.ledger.path.read_bytes()
                with self.assertRaises(gateway.GatewayError) as caught:
                    self.invoke(run, 'must-not-overlap')
                self.assertEqual(caught.exception.reason, 'provider_budget')
                self.assertEqual(before, run.gateway.ledger.path.read_bytes())
            finally:
                release.set()
            with self.assertRaises(DatabaseError):  # The terminated physical session cannot record resume.
                result.result(timeout=5)
        self.assertEqual(len(self.provider.requests), 2)
        self.assertEqual(len(self.events('paid_inference_probe')), 1)
        self.assertEqual(self.events('paid_inference_resumed'), [])
        self.assertFalse(society.clock(self.conn)['paused'])

    def test_nonbudget_probe_failure_is_charged_but_remains_backed_off(self):
        run = self.make_budget({'Alder': exhausted})
        with self.assertRaises(gateway.GatewayError):
            self.invoke(run, 'initial')
        self.now += timedelta(seconds=300)
        def outage(_request):
            raise RuntimeError('Synthetic provider outage')
        self.provider.script['Alder'] = outage
        with self.assertRaises(gateway.GatewayError) as caught:
            self.invoke(run, 'failed-probe')
        self.assertEqual(caught.exception.category, 'provider_failure')
        self.assertGreater(caught.exception.charged_microusd, 0)
        with self.assertRaises(gateway.GatewayError) as blocked:
            self.invoke(run, 'early-retry')
        self.assertEqual(blocked.exception.reason, 'provider_budget')
        self.assertEqual(len(self.provider.requests), 2)
        self.assertEqual(self.events('paid_inference_resumed'), [])

    def test_freshness_predicate_preserves_lease_wire_contract_and_stop_checks(self):
        def raw(verified):
            return ('contract=1\nlease_id='+'b'*32+'\nverified_at='+verified.strftime('%Y-%m-%dT%H:%M:%SZ')+
                    '\nvalid_until='+(self.now+timedelta(minutes=10)).strftime('%Y-%m-%dT%H:%M:%SZ')+'\nhistory_n=1\n').encode()
        old = self.now-timedelta(seconds=1)
        self.assertTrue(paid_control.parse_lease(raw(old), now=self.now).allowed)
        self.assertEqual(paid_control.parse_lease(raw(old), now=self.now, verified_after=old).reason, 'provider_budget')
        self.assertTrue(paid_control.parse_lease(raw(self.now), now=self.now, verified_after=old).allowed)

    def test_repeated_budget_refusals_backoff_is_bounded_to_one_hour(self):
        run = self.make_budget({'Alder': exhausted})
        for index, expected in enumerate((300, 600, 1200, 2400, 3600, 3600)):
            with self.assertRaises(gateway.GatewayError):
                self.invoke(run, 'refusal:' + str(index))
            state = self.events('paid_inference_suspended')[-1]
            self.assertEqual(state['data']['backoff_seconds'], expected)
            self.now += timedelta(seconds=expected)
        self.assertEqual(run.gateway.ledger.totals()['charged'], 0)
        self.assertEqual(len(self.provider.requests), 6)

    def test_accounting_initialization_and_retired_limit_cli_do_not_reset_history(self):
        from arena import runtime, scheduler
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'ledger.json'
            with self.assertRaises(SystemExit):
                worker.open_ledger(path)
            self.assertFalse(path.exists())
            self.assertEqual(scheduler.main(['--ledger', str(path), '--init-ledger']), 0)
            document = store.read(path)[1]
            self.assertIsNone(document['global_cap'])
            self.assertEqual([e['microusd'] for e in document['events']], [0, 0])
            before = path.read_bytes()
            for arguments in (['budget', 'set'], ['cap', 'raise'], ['cap', 'lower']):
                error = io.StringIO()
                with redirect_stderr(error):
                    self.assertEqual(runtime.main(arguments+['--ledger', str(path), '--usd', '999', '--yes']), 1)
                self.assertIn('spending limits are managed at OpenRouter', error.getvalue())
            self.assertEqual(path.read_bytes(), before)

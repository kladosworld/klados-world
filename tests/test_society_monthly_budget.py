"""Provider-owned limits preserve monthly accounting and historical ledger evidence."""
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from multiprocessing import get_context
from contextlib import redirect_stdout, redirect_stderr
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch, Mock

from tee_arena import ledger, store
from tee_arena.gateway import Gateway, GatewayError, ModelPrice, ProviderResponse

NOVEMBER = '2026-11-30T23:59:00+00:00'
DECEMBER = '2026-12-01T00:00:00+00:00'


def reserve_process(path, index):
    with patch.object(ledger, '_now', return_value=NOVEMBER):
        return ledger.Ledger(path).reserve('society-agents',300,'process.'+str(index))


def historical_document():
    """Synthetic live-shaped history; no production records or credentials."""
    stamp='2026-11-21T12:00:00+00:00'
    events=[]
    def add(kind,**values):
        events.append(dict(id='historical:'+str(len(events)),kind=kind,at=stamp,**values))
    for account in ('society-agents','society-observer'):
        add('open',account=account,microusd=1_000_000,note='historical synthetic account')
    for account,amount in [('global',10_000_000),('society-agents',8_000_000),('society-observer',2_000_000)]:
        add('cap',account=account,microusd=amount,month='2026-11',
            reference='historical synthetic approval',approved_by='synthetic operator')
    add('budget',microusd=10_000_000,warning_microusd=7_000_000,month='2026-11',
        reference='historical synthetic monthly approval',approved_by='synthetic operator')
    return dict(format=ledger.FORMAT,global_cap=10_000_000,events=events)


class MonthlyTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path=Path(self.directory.name)/'ledger.json'
        self.time=patch.object(ledger,'_now',return_value=NOVEMBER)
        self.clock=self.time.start();self.addCleanup(self.time.stop)
        store.create(self.path,historical_document(),validate=ledger.validate)
        self.book=ledger.Ledger(self.path)

    def test_existing_history_is_unchanged_and_every_old_cap_is_inert(self):
        first=self.book.reserve('society-agents',600,'already-recorded')
        self.book.settle(first,500)
        original=copy.deepcopy(store.read(self.path)[1])
        for account in ('society-agents','society-observer'):
            self.book.reserve(account,12_000_000,'above-all-old-caps:'+account)
        after=store.read(self.path)[1]
        self.assertEqual(after['events'][:len(original['events'])],original['events'])
        self.assertEqual(after['global_cap'],10_000_000)
        ledger.validate(original);ledger.validate(after)
        self.assertEqual(self.book.totals(),{'charged':500,'reserved':24_000_000})

    def test_schema_two_aggregates_have_no_internal_limit_keys(self):
        hold=self.book.reserve('society-agents',600,'paid')
        self.book.settle(hold,400)
        self.book.reserve('society-observer',100,'pending')
        before=self.path.read_bytes();status=self.book.budget_status()
        self.assertEqual(status['schema'],2)
        self.assertEqual(status['spending_limits'],'provider')
        self.assertEqual(status['accounts'],{
            'society-agents':{'charged_microusd':400,'reserved_microusd':0},
            'society-observer':{'charged_microusd':0,'reserved_microusd':100}})
        self.assertEqual((status['charged_microusd'],status['reserved_microusd']),(400,100))
        self.assertEqual(status['events'],len(store.read(self.path)[1]['events']))
        self.assertEqual(status['last_event_id'],store.read(self.path)[1]['events'][-1]['id'])
        def keys(value):
            if isinstance(value,dict):
                for key,child in value.items():yield key;yield from keys(child)
        self.assertFalse(any(any(term in key for term in ('cap','warning','available')) for key in keys(status)))
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(self.book.balance('society-agents'),{'charged':400,'reserved':0})

    def test_empty_new_ledger_reports_no_cap_and_zero_record_accounts(self):
        book=ledger.Ledger.create(Path(self.directory.name)/'new.json')
        status=book.budget_status()
        self.assertEqual((status['events'],status['last_event_id'],status['accounts']),(0,None,{}))
        self.assertIsNone(store.read(book.path)[1]['global_cap'])
        book.open_account('society-agents')
        self.assertEqual(store.read(book.path)[1]['events'][0]['microusd'],0)
        book.reserve('society-agents',50_000_000,'zero-metadata-is-not-a-limit')

    def test_limit_write_apis_always_refuse_without_any_history_change(self):
        before=self.path.read_bytes()
        for name in ('set_budget','raise_cap','lower_cap'):
            for apply in (False,True):
                with self.subTest(name=name,apply=apply),self.assertRaisesRegex(ledger.LedgerError,'spending limits are managed at OpenRouter'):
                    getattr(self.book,name)(20_000_000,reference='synthetic',approved_by='test',apply=apply,approved=True)
                self.assertEqual(self.path.read_bytes(),before)

    def test_rollover_keeps_reservations_in_original_month(self):
        hold=self.book.reserve('society-agents',600,'november-late')
        self.book.reserve('society-agents',200,'november-pending')
        self.clock.return_value=DECEMBER
        self.book.settle(hold,400)
        december=self.book.reserve('society-observer',100,'december-paid')
        self.book.settle(december,80)
        self.book.reserve('society-observer',120,'december-pending')
        status=self.book.budget_status()
        self.assertEqual(status['month'],'2026-12')
        self.assertEqual((status['charged_microusd'],status['reserved_microusd']),(80,120))
        self.assertEqual(status['pending_by_month'],{'2026-11':200,'2026-12':120})
        self.assertEqual((status['lifetime_charged_microusd'],status['lifetime_reserved_microusd']),(480,320))
        self.assertEqual(status['accounts']['society-agents'],{'charged_microusd':400,'reserved_microusd':200})
        before=self.path.read_bytes();self.clock.return_value='2026-12-01T00:05:00+00:00'
        newer=self.book.budget_status()
        self.assertEqual({k:v for k,v in newer.items() if k!='as_of'},{k:v for k,v in status.items() if k!='as_of'})
        self.assertEqual(self.path.read_bytes(),before)

    def test_year_rollover_leap_day_unknown_usage_and_release(self):
        for stamp in ('2026-12-31T23:59:59+00:00','2027-01-01T00:00:00+00:00',
                      '2028-02-29T23:59:59+00:00','2028-03-01T00:00:00+00:00'):
            self.clock.return_value=stamp
            hold=self.book.reserve('society-agents',100,stamp.replace('+','Z'))
            self.book.settle(hold,None)
            self.book.release(self.book.reserve('society-observer',50,'release.'+stamp.replace('+','Z')))
            self.assertEqual(self.book.budget_status()['charged_microusd'],100)
            self.assertEqual(self.book.budget_status()['reserved_microusd'],0)

    def test_duplicate_ids_unknown_accounts_and_settlement_integrity_remain(self):
        hold=self.book.reserve('society-agents',100,'one-request')
        self.book.settle(hold,200)
        before=self.path.read_bytes()
        with self.assertRaises(ledger.DuplicateRequest):self.book.reserve('society-observer',1,'one-request')
        with self.assertRaises(ledger.UnknownAccount):self.book.reserve('missing',1,'unknown')
        with self.assertRaises(ledger.LedgerError):self.book.settle(hold,0)
        with self.assertRaises(ledger.LedgerError):self.book.release(hold)
        self.assertEqual(self.path.read_bytes(),before)

    def test_backward_clock_and_corruption_fail_closed(self):
        self.book.reserve('society-agents',1,'latest')
        before=self.path.read_bytes();self.clock.return_value='2026-11-30T23:58:59+00:00'
        for action in (lambda:self.book.reserve('society-agents',1,'backward'),self.book.budget_status):
            with self.assertRaises(ledger.LedgerError):action()
            self.assertEqual(self.path.read_bytes(),before)
        self.clock.return_value=NOVEMBER
        original=store.read(self.path)[1]
        for changes in ({'microusd':-1},{'month':'2026-13'},{'reference':''},
                        {'warning_microusd':10_000_001},{'at':'invalid'},{'approved_by':None}):
            corrupt=copy.deepcopy(original);corrupt['events'][5].update(changes)
            with self.assertRaises(ledger.LedgerError):ledger.validate(corrupt)
        for content in (b'{broken',b'{"format":"unknown","events":[]}'):
            self.path.write_bytes(content)
            with self.assertRaises((ledger.LedgerError,json.JSONDecodeError)):self.book.budget_status()
            self.assertEqual(self.path.read_bytes(),content)

    def test_authorization_and_evidence_remain_under_permanent_writer_lock(self):
        from tee_arena import store as ledger_store
        original=ledger_store.lock;inside=[]
        from contextlib import contextmanager
        @contextmanager
        def tracked(path,timeout=10):
            with original(path,timeout):
                inside.append(True)
                try:yield
                finally:inside.pop()
        def authorize():
            self.assertTrue(inside)
            return 'a'*32
        with patch.object(ledger_store,'lock',tracked):
            self.book.reserve('society-agents',20_000_000,'leased',authorization=authorize)
        self.assertEqual(store.read(self.path)[1]['events'][-1]['lease'],'a'*32)
        self.book.reserve('society-observer',1,'mock',mock=True)
        self.assertTrue(store.read(self.path)[1]['events'][-1]['mock'])
        before=self.path.read_bytes()
        with self.assertRaises(ledger.LedgerError):
            self.book.reserve('society-agents',1,'bad-lease',authorization=lambda:'not-a-lease')
        self.assertEqual(self.path.read_bytes(),before)

    def test_concurrent_reservations_are_all_recorded_above_old_caps(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results=list(pool.map(lambda index:self.book.reserve(
                'society-agents' if index%2 else 'society-observer',1_000_000,'concurrent.'+str(index)),range(20)))
        self.assertEqual(len(set(results)),20)
        self.assertEqual(self.book.totals()['reserved'],20_000_000)
        ledger.validate(store.read(self.path)[1])

    @unittest.skipUnless(os.name=='posix','native process locks require Linux')
    def test_process_reservations_remain_serialized_without_internal_ceiling(self):
        with ProcessPoolExecutor(max_workers=4,mp_context=get_context('spawn')) as pool:
            results=list(pool.map(reserve_process,[str(self.path)]*12,range(12)))
        self.assertEqual(len(set(results)),12)
        self.assertEqual(self.book.budget_status()['reserved_microusd'],3600)

    def test_settlement_write_failure_retains_reservation_and_sanitized_error(self):
        provider=Mock()
        provider.complete.return_value=ProviderResponse(text='{}',model='synthetic',stop='end',input_tokens=1,output_tokens=1)
        gateway=Gateway(ledger=self.book,models={'openai:synthetic':ModelPrice('1','1')},providers={'openai':provider},stop_file=None)
        with patch.object(self.book,'settle',side_effect=OSError('sensitive-path')):
            with self.assertRaises(GatewayError) as caught:
                gateway.call(account='society-agents',role='agent',model_id='openai:synthetic',system='',
                    messages=[{'role':'user','content':'synthetic'}],max_output_tokens=100,request_id='held')
        self.assertEqual(caught.exception.category,'accounting_unavailable')
        self.assertTrue(caught.exception.sent)
        self.assertNotIn('sensitive-path',str(caught.exception))
        self.assertGreater(self.book.budget_status()['reserved_microusd'],0)

    def test_bad_accounting_never_reaches_provider(self):
        self.path.write_bytes(b'{broken');provider=Mock()
        gateway=Gateway(ledger=self.book,models={'openai:synthetic':ModelPrice('1','1')},providers={'openai':provider},stop_file=None)
        with self.assertRaises(GatewayError) as caught:
            gateway.call(account='society-agents',role='agent',model_id='openai:synthetic',system='',
                messages=[{'role':'user','content':'synthetic'}],max_output_tokens=100,request_id='bad-book')
        self.assertEqual(caught.exception.category,'accounting_unavailable')
        provider.complete.assert_not_called()

    def test_corrupt_cli_report_emits_no_sensitive_details(self):
        from arena import runtime
        self.path.write_bytes(b'{PRIVATE_CONTENT_CANARY')
        with patch.object(runtime.db,'connect',side_effect=AssertionError('no database')),redirect_stdout(io.StringIO()) as out,redirect_stderr(io.StringIO()) as err:
            self.assertEqual(runtime.main(['budget','show','--ledger',str(self.path)]),1)
        self.assertEqual(out.getvalue(),'')
        self.assertNotIn('PRIVATE_CONTENT_CANARY',err.getvalue())
        self.assertNotIn(str(self.path),err.getvalue())

    def test_new_events_validate_with_exact_rollback_source(self):
        fixture=Path(__file__).with_name('fixtures')/'ledger_b74712c.py.txt'
        source=fixture.read_text(encoding='utf-8')
        self.assertEqual(hashlib.sha256(source.encode()).hexdigest(),'7617f49ccfc3b7293f597968a1049684c8f725722c0b34b8fa0110d573b53a74')
        rollback=runpy.run_path(str(fixture))
        self.book.settle(self.book.reserve('society-agents',12_000_000,'new-paid'),12_000_000)
        self.book.reserve('society-observer',12_000_000,'new-pending',authorization=lambda:'b'*32)
        self.book.release(self.book.reserve('society-observer',100,'new-released'))
        self.book.settle(self.book.reserve('society-agents',100,'new-mock',mock=True),0)
        document=store.read(self.path)[1]
        rollback['validate'](document)
        self.assertEqual(rollback['summarize'](document)['charged'],12_000_000)
        fresh=ledger.Ledger.create(Path(self.directory.name)/'new-rollback.json')
        fresh.open_account('society-agents')
        fresh.reserve('society-agents',1,'record-account')
        rollback['validate'](store.read(fresh.path)[1])

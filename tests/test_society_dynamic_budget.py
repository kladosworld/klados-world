"""Former dynamic limits are immutable history; record accounts remain auditable."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tee_arena import ledger, store
from tests.test_arena_society_life import WorkerCase


class BudgetChangesTests(unittest.TestCase):
    def test_limit_writes_are_refused_without_changing_existing_history(self):
        with tempfile.TemporaryDirectory() as directory:
            book=ledger.Ledger.create(Path(directory)/'ledger.json',global_cap=10_000_000)
            book.open_account('founders',2000)
            first=book.reserve('founders',200,'paid');book.settle(first,150)
            held=book.reserve('founders',300,'pending')
            before=book.path.read_bytes()
            for method in ('set_budget','raise_cap','lower_cap'):
                for amount in (0,449,450,20_000_000):
                    for apply in (False,True):
                        with self.subTest(method=method,amount=amount,apply=apply),self.assertRaisesRegex(
                                ledger.LedgerError,'spending limits are managed at OpenRouter'):
                            getattr(book,method)(amount,reference='test',approved_by='test',apply=apply,approved=True)
                        self.assertEqual(book.path.read_bytes(),before)
            book.reserve('founders',20_000_000,'above-former-limits')
            book.release(held)
            with self.assertRaises(ledger.DuplicateRequest):book.reserve('founders',1,'paid')

    def test_open_zero_record_account_is_explicit_audited_and_not_a_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            book=ledger.Ledger.create(Path(directory)/'ledger.json')
            before=book.path.read_bytes()
            self.assertTrue(book.approved_open_account('new',reference='test',approved_by='test')['preview'])
            self.assertEqual(book.path.read_bytes(),before)
            for kwargs in ({'apply':True},{'microusd':100,'apply':True,'approved':True}):
                with self.assertRaises(ledger.LedgerError):
                    book.approved_open_account('new',reference='test',approved_by='test',**kwargs)
            event=book.approved_open_account('new',reference='test',approved_by='test',apply=True,approved=True)
            self.assertEqual((event['reference'],event['microusd']),('test',0))
            for name in ('new','global'):
                with self.assertRaises(ledger.LedgerError):
                    book.approved_open_account(name,reference='test',approved_by='test',apply=True,approved=True)
            book.reserve('new',20_000_000,'record-only')
            self.assertIsNone(store.read(book.path)[1]['global_cap'])

    def test_concurrent_limit_changes_cannot_interfere_with_accounting(self):
        with tempfile.TemporaryDirectory() as directory:
            book=ledger.Ledger.create(Path(directory)/'ledger.json',global_cap=10)
            book.open_account('founders',10)
            def operation(index):
                if index%2:
                    with self.assertRaises(ledger.LedgerError):
                        book.lower_cap(1,reference='test',approved_by='test',apply=True,approved=True)
                    return None
                return book.reserve('founders',400,'race-'+str(index))
            with ThreadPoolExecutor(max_workers=8) as pool:
                results=list(pool.map(operation,range(20)))
            self.assertEqual(len([value for value in results if value]),10)
            self.assertEqual(book.balance('founders'),{'charged':0,'reserved':4000})
            ledger.validate(store.read(book.path)[1])


class AccountingOnlyWorkerTests(WorkerCase):
    def test_tiny_historical_caps_do_not_pause_or_require_cap_changes(self):
        run=self.make({name:'{"action":"rest"}' for name in ('Alder','Birch','Cedar','Hazel')},cap=10)
        # Explicit synthetic authorization; no lease, network or live provider.
        with patch('tee_arena.paid_control.authorize',return_value=None):
            summary=run.run()
            self.assertFalse(summary['stopped'])
            self.assertEqual(summary['failed'],0)
            self.assertEqual(len(self.provider.requests),4)
            self.assertEqual(run.failures,0)
            self.hours(1)
            self.assertFalse(run.run()['stopped'])
        self.assertEqual(len(self.provider.requests),8)
        self.assertFalse(__import__('arena.society',fromlist=['clock']).clock(self.conn)['paused'])

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from tee_arena import ledger, store


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "ledger.json"
        self.ledger = ledger.Ledger.create(self.path, global_cap=10_000)
        self.ledger.open_account("agent-1", 5_000)
        self.ledger.open_account("agent-2", 5_000)

    def tearDown(self):
        self.directory.cleanup()

    def test_reserve_then_settle_charges_actual_cost(self):
        reservation = self.ledger.reserve("agent-1", 1_000, "req-1")
        self.assertEqual(self.ledger.balance("agent-1")["reserved"], 1_000)
        self.assertEqual(self.ledger.settle(reservation, 300), 300)
        self.assertEqual(self.ledger.balance("agent-1"),
                         {"charged": 300, "reserved": 0})

    def test_unknown_usage_keeps_full_reservation(self):
        reservation = self.ledger.reserve("agent-1", 1_000, "req-1")
        self.assertEqual(self.ledger.settle(reservation, None), 1_000)
        self.assertEqual(self.ledger.balance("agent-1")["charged"], 1_000)

    def test_release_returns_everything(self):
        reservation = self.ledger.reserve("agent-1", 1_000, "req-1")
        self.ledger.release(reservation)
        self.assertEqual(self.ledger.balance("agent-1"), {"charged": 0, "reserved": 0})

    def test_overrun_is_charged_and_flagged(self):
        reservation = self.ledger.reserve("agent-1", 100, "req-1")
        self.assertEqual(self.ledger.settle(reservation, 250), 250)
        _, document = store.read(self.path)
        self.assertTrue(document["events"][-1]["overrun"])

    def test_historical_account_cap_does_not_limit_accounting(self):
        self.ledger.reserve("agent-1", 5_001, "req-1")
        self.assertEqual(self.ledger.balance("agent-1")["reserved"], 5_001)

    def test_historical_global_cap_does_not_limit_accounting(self):
        ledger_path = Path(self.directory.name) / "tight.json"
        book = ledger.Ledger.create(ledger_path, global_cap=1_500)
        book.open_account("agent-1", 1_000)
        book.open_account("agent-2", 1_000)
        book.reserve("agent-1", 2_000, "req-1")
        book.reserve("agent-2", 2_000, "req-2")
        self.assertEqual(book.totals()["reserved"], 4_000)

    def test_request_id_is_reserved_only_once(self):
        reservation = self.ledger.reserve("agent-1", 100, "req-1")
        self.ledger.release(reservation)
        with self.assertRaises(ledger.DuplicateRequest):
            self.ledger.reserve("agent-1", 100, "req-1")
        with self.assertRaises(ledger.DuplicateRequest):
            self.ledger.reserve("agent-2", 100, "req-1")

    def test_reservation_closes_only_once(self):
        reservation = self.ledger.reserve("agent-1", 100, "req-1")
        self.ledger.settle(reservation, 50)
        with self.assertRaises(ledger.LedgerError):
            self.ledger.settle(reservation, 50)
        with self.assertRaises(ledger.LedgerError):
            self.ledger.release(reservation)

    def test_invalid_amounts_and_names_are_refused(self):
        for amount in (0, -1, 1.5, "100", True):
            with self.subTest(amount=amount), self.assertRaises(ledger.LedgerError):
                self.ledger.reserve("agent-1", amount, f"req-{amount}")
        with self.assertRaises(ledger.LedgerError):
            self.ledger.open_account("Agent With Spaces", 100)
        with self.assertRaises(ledger.LedgerError):
            self.ledger.reserve("unknown", 100, "req-x")
        with self.assertRaises(ledger.LedgerError):
            self.ledger.open_account("agent-1", 100)

    def test_tampered_event_stream_is_rejected(self):
        reservation = self.ledger.reserve("agent-1", 100, "req-1")
        self.ledger.settle(reservation, 50)
        _, document = store.read(self.path)
        document["events"].append(dict(document["events"][-1], id="event:copy"))  # Second settlement.
        with self.assertRaises(ledger.LedgerError):
            ledger.validate(document)

    def test_concurrent_reservations_account_for_every_request(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            reservations=list(pool.map(
                lambda index:self.ledger.reserve("agent-1",700,f"req-{index}"),range(20)))
        self.assertEqual(len(set(reservations)),20)
        self.assertEqual(self.ledger.balance("agent-1")["reserved"],14_000)

    def test_new_zero_metadata_accounts_and_optional_global_header(self):
        book=ledger.Ledger.create(Path(self.directory.name)/'new.json')
        book.open_account('society-agents')
        book.reserve('society-agents',9_000_000,'record-only')
        self.assertIsNone(store.read(book.path)[1]['global_cap'])
        self.assertEqual(book.balance('society-agents'),{'charged':0,'reserved':9_000_000})

    def test_totals(self):
        self.ledger.settle(self.ledger.reserve("agent-1", 100, "req-1"), 40)
        self.ledger.reserve("agent-2", 200, "req-2")
        self.assertEqual(self.ledger.totals(), {"charged": 40, "reserved": 200})


if __name__ == "__main__":
    unittest.main()

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from wardrobetrim import reservations
from wardrobetrim.conservation_gate.contracts import Reader
from wardrobetrim.desk import SearchDesk
from wardrobetrim.settings import default_sample, read
from wardrobetrim.storage import Fault


class ReservationLedgerTest(TestCase):
    def setUp(self):
        self.dir = TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / 'register.sqlite3'
        self.source = read(default_sample())
        self.clock = 1790003900
        self.desk = SearchDesk(self.path, clock=lambda: self.clock)
        self.desk.seed()
        self.actor = Reader.decode(self.source['reader'])
        self.base = dict(self.source['query'])

    def capacity(self, roll):
        with self.desk.repository.transaction(read=True) as ledger:
            return reservations.capacities(ledger, reservations.live_rows(ledger))[roll]

    def issue(self, number, *, length=90, layup=None, urgent=False, cuts=None):
        filters = dict(self.base['filters'], length_cm=length)
        if layup is not None:
            filters['layup'] = layup
        if cuts is not None:
            filters['cuts'] = cuts
        if urgent:
            filters['urgent'] = True
        return self.desk.query(dict(self.base, id=f'order-{number}', filters=filters), self.actor)

    def test_issuing_a_slip_books_and_reduces_available_remainder(self):
        before = self.capacity('HT-A101')
        result = self.issue(1)
        self.assertTrue(result['reservation'])
        after = self.capacity('HT-A101')
        booked = sum(line['issue_cm'] for line in result['reservation']
                     if line['roll_key'] == 'HT-A101')
        self.assertEqual(after.held_cm, before.held_cm + booked)
        self.assertEqual(after.available_cm, before.available_cm - booked)

    def test_retry_same_request_reuses_slip_without_double_hold(self):
        first = self.issue(2)
        held_after_first = self.capacity('HT-A101').held_cm
        second = self.issue(2)
        self.assertEqual(second['id'], first['id'])
        self.assertEqual(second['reservation'], first['reservation'])
        self.assertEqual(self.capacity('HT-A101').held_cm, held_after_first)

    def test_request_id_conflict_still_rejected(self):
        self.issue(3, length=90)
        with self.assertRaises(Fault) as error:
            self.desk.query(dict(self.base, id='order-3',
                                 filters=dict(self.base['filters'], length_cm=60)), self.actor)
        self.assertEqual(error.exception.reason, 'REQUEST_ID_CONFLICT')

    def test_overflow_roll_is_dropped_from_recall_and_ranking(self):
        # HT-L219 has only 38 cm physical remainder; a 90 cm request must never offer it.
        result = self.issue(4, length=90)
        offered = {item['key'] for item in result['trim_lots']}
        self.assertNotIn('HT-L219', offered)

    def test_release_returns_remainder_and_is_idempotent(self):
        result = self.issue(5)
        booked = sum(line['issue_cm'] for line in result['reservation'])
        released = self.desk.release_slip('order-5', self.actor)
        self.assertEqual(released['released_cm'], booked)
        self.assertEqual(released['released_lines'], len(result['reservation']))
        again = self.desk.release_slip('order-5', self.actor)
        self.assertEqual(again['released_lines'], 0)
        self.assertEqual(again['state'], 'released')

    def test_recall_reflects_remainder_after_release(self):
        first = self.issue(6, length=90, layup=1, cuts=1)
        roll = first['reservation'][0]['roll_key']
        held_before = self.capacity(roll).held_cm
        self.desk.release_slip('order-6', self.actor)
        self.assertEqual(self.capacity(roll).held_cm, held_before - first['reservation'][0]['issue_cm'])
        # A later slip can now claim the freed remainder.
        follow = self.issue(7, length=90, layup=1, cuts=1)
        self.assertTrue(follow['reservation'])

    def test_release_unknown_slip_is_a_missing_receipt(self):
        with self.assertRaises(Fault) as error:
            self.desk.release_slip('never-issued', self.actor)
        self.assertEqual(error.exception.reason, 'RECEIPT_MISSING')
        self.assertEqual(error.exception.status, 404)

    def test_concurrent_issues_never_overbook_a_roll(self):
        def fire(index):
            try:
                result = self.issue(index, length=90, layup=1, cuts=1)
                return sum(line['issue_cm'] for line in result['reservation'])
            except Fault as error:
                return error.reason

        with ThreadPoolExecutor(12) as pool:
            outcomes = list(pool.map(fire, range(20)))
        with self.desk.repository.transaction(read=True) as ledger:
            caps = reservations.capacities(ledger, reservations.live_rows(ledger))
        for cap in caps.values():
            self.assertLessEqual(cap.held_cm, cap.physical_cm)
        booked = sum(value for value in outcomes if isinstance(value, int))
        self.assertEqual(sum(cap.held_cm for cap in caps.values()), booked)

    def test_urgent_order_receives_same_lot_single_roll_plan(self):
        result = self.issue(8, length=90, layup=4, urgent=True)
        scheduling = result['scheduling']
        self.assertTrue(scheduling['urgent'])
        self.assertTrue(scheduling['same_dye_lot'])
        self.assertEqual(len({line['dye_lot'] for line in result['reservation']}), 1)
        self.assertEqual(sum(line['cuts'] for line in result['reservation']), 4)

    def test_exhausted_inventory_returns_empty_decision_without_raising(self):
        # Fill every roll that matches the query until none has 90 cm left.
        for number in range(40):
            try:
                self.issue(number, length=90, layup=6)
            except Fault:
                break
        # Every roll that actually received a hold has less than a full cut left.
        with self.desk.repository.transaction(read=True) as ledger:
            caps = reservations.capacities(ledger, reservations.live_rows(ledger))
        used_rolls = [cap for cap in caps.values() if cap.held_cm > 0]
        self.assertTrue(used_rolls)
        self.assertTrue(all(cap.available_cm < 90 for cap in used_rolls))
        result = self.issue(99, length=90)
        self.assertEqual(result['trim_lots'], [])
        self.assertEqual(result['reservation'], [])
        self.assertFalse(result['scheduling']['complete'])

    def test_concurrent_release_and_issue_never_overbooks(self):
        slips = []
        for number in range(6):
            slips.append(self.issue(number, length=90, layup=2)['id'])

        def mixed(index):
            if index % 2 == 0:
                return self.desk.release_slip(slips[index % len(slips)], self.actor)
            return self.issue(100 + index, length=90, layup=1, cuts=1)

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(mixed, range(16)))
        with self.desk.repository.transaction(read=True) as ledger:
            caps = reservations.capacities(ledger, reservations.live_rows(ledger))
        for cap in caps.values():
            self.assertLessEqual(cap.held_cm, cap.physical_cm)
            self.assertGreaterEqual(cap.available_cm, 0)

    def test_roll_reposting_expands_available_remainder(self):
        # Issue enough to consume HT-A101, then post additional stock through the catalog channel.
        for number in range(10, 14):
            self.issue(number, length=90, layup=2)
        tight = self.capacity('HT-A101')
        payload = {
            'ticket': 'restock-a101', 'channel': 'catalog', 'base': 1,
            'operations': [{
                'key': 'HT-A101', 'title': '炭黑马尾衬甲批', 'content': '马尾衬 包边 连缀 均可领用。',
                'aliases': ['马尾衬'], 'region': 'east', 'family': 'find-trim', 'source': 'municipal',
                'starts': 1790000000, 'ends': 4000000000, 'roles': ['public'],
                'attrs': {'stock_cm': 1200, 'sealed_cm': 30, 'dye_lot': 'blk-16a', 'fiber': 'linen',
                          'stitches': ['binding', 'chain'], 'declared_delta': 120,
                          'needle_max': 90, 'width_mm': 16}}]}
        self.desk.apply('stage', payload)
        self.desk.apply('publish', {'ticket': 'restock-a101', 'effective': self.clock + 60})
        refreshed = self.capacity('HT-A101')
        self.assertEqual(refreshed.physical_cm, 1170)
        self.assertEqual(refreshed.held_cm, tight.held_cm)
        self.assertGreater(refreshed.available_cm, tight.available_cm)

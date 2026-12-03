from types import MappingProxyType
from unittest import TestCase

from wardrobetrim.allotment.contracts import Offer
from wardrobetrim.atelier_terms.contracts import Demand
from wardrobetrim.reservations.contracts import HoldLine, RollCapacity
from wardrobetrim.reservations.scheduler import build_plans, schedule


def candidate(key, dye_lot):
    card = {'title': key, 'attrs': {'dye_lot': dye_lot}}
    return type('Cand', (), {'key': key, 'card': card, 'ranks': (), 'strength': 0.1,
                             'lexical_matches': ()})()


def offer(key, dye_lot, remaining, value=0.5, wanted=90):
    detail = {'dye_lot': dye_lot, 'issue_cm': wanted, 'remaining_cm': remaining,
              'colour': {'value': 40}, 'controls': {}, 'corroboration': {}, 'placement': {}}
    return Offer(candidate(key, dye_lot), value, 'DYE_AND_STITCH', detail)


def demand(request_id='req-1', *, length=90, layup=2, urgent=False, limit=4):
    facets = {'length_cm': length, 'layup': layup}
    return Demand('text', 'text', ('term',), (), '', 'find-trim', 100, 100, 200,
                  limit, MappingProxyType(facets), 'none', request_id=request_id, urgent=urgent)


class TestBuildPlans(TestCase):
    def test_urgent_order_prefers_one_large_roll_of_same_dye_lot(self):
        offers = [offer('R1', 'blk-16a', 600, value=0.9),
                  offer('R2', 'blk-16a', 300, value=0.8),
                  offer('G1', 'gry-28c', 600, value=0.7)]
        plans = build_plans(offers, demand('main', layup=4, urgent=True))
        top = plans[0]
        self.assertTrue(top.complete)
        self.assertTrue(top.same_lot)
        self.assertEqual(top.roll_keys(), ('R1',))
        self.assertEqual(top.total_cm(), 360)

    def test_split_plan_keeps_one_dye_lot_when_no_single_roll_suffices(self):
        offers = [offer('R1', 'blk-16a', 200, value=0.9),
                  offer('R2', 'blk-16a', 200, value=0.8)]
        plans = build_plans(offers, demand('main', layup=4))
        complete = [p for p in plans if p.complete]
        self.assertTrue(complete)
        plan = complete[0]
        self.assertTrue(plan.same_lot)
        self.assertEqual(len(plan.lines), 2)
        self.assertEqual(plan.total_cm(), 360)
        self.assertEqual(sum(line.cuts for line in plan.lines), 4)

    def test_partial_fallback_when_nothing_covers_full_layup(self):
        offers = [offer('R1', 'blk-16a', 50, value=0.9)]  # only one cut fits
        plans = build_plans(offers, demand('small', layup=4))
        self.assertTrue(plans)
        top = plans[0]
        self.assertFalse(top.complete)
        self.assertEqual(top.shortage, 270)
        self.assertEqual(top.total_cm(), 90)

    def test_deterministic_tie_break_by_value_and_key(self):
        offers = [offer('R2', 'blk-16a', 600, value=0.7),
                  offer('R1', 'blk-16a', 600, value=0.9)]
        plans = build_plans(offers, demand('main', layup=2))
        self.assertEqual(plans[0].roll_keys(), ('R1',))


class TestSchedule(TestCase):
    def caps(self, table):
        return {key: RollCapacity(key, lot, physical, 0) for key, (lot, physical) in table.items()}

    def plan(self, request_id, rolls, *, urgent=False, complete=True, same_lot=True, large=False, value=0.5):
        from wardrobetrim.reservations.contracts import Claim
        lines = tuple(HoldLine(key, f'lot-{key}', cm, 1) for key, cm in rolls.items())
        return Claim(request_id, urgent, complete, same_lot, large, 0, value, lines)

    def test_urgent_same_lot_plan_admitted_before_scattered_orders(self):
        caps = self.caps({'BIG': ('blk', 400), 'SMALL': ('gry', 200)})
        urgent = self.plan('urgent', {'BIG': 360}, urgent=True, large=True)
        scattered = self.plan('scattered', {'BIG': 200})
        chosen, _ = schedule(caps, {'urgent': [urgent], 'scattered': [scattered]})
        self.assertEqual(chosen['urgent'].roll_keys(), ('BIG',))
        # The scattered order can no longer take BIG; with no alternative it gets nothing.
        self.assertIsNone(chosen['scattered'])

    def test_scattered_order_keeps_its_only_usable_roll(self):
        # Urgent order has an alternative; scattered order can only use SMALL.
        caps = self.caps({'BIG': ('blk', 400), 'SMALL': ('gry', 120)})
        urgent_big = self.plan('urgent', {'BIG': 360}, urgent=True, large=True)
        urgent_small = self.plan('urgent', {'SMALL': 90}, urgent=True, same_lot=False, large=False, value=0.4)
        scattered = self.plan('scattered', {'SMALL': 90})
        chosen, final = schedule(caps, {'urgent': [urgent_big, urgent_small], 'scattered': [scattered]})
        self.assertEqual(chosen['urgent'].roll_keys(), ('BIG',))
        self.assertEqual(chosen['scattered'].roll_keys(), ('SMALL',))
        self.assertEqual(final['BIG'].available_cm, 40)
        self.assertEqual(final['SMALL'].available_cm, 30)

    def test_cumulative_hold_never_exceeds_available_remainder(self):
        caps = self.caps({'BIG': ('blk', 200)})
        first = self.plan('a', {'BIG': 120})
        second = self.plan('b', {'BIG': 120})
        chosen, final = schedule(caps, {'a': [first], 'b': [second]})
        self.assertIsNotNone(chosen['a'])
        self.assertIsNone(chosen['b'])
        self.assertGreaterEqual(final['BIG'].available_cm, 0)

    def test_released_capacity_is_visible_to_later_admission(self):
        caps = self.caps({'BIG': ('blk', 200)})
        first = self.plan('a', {'BIG': 120})
        chosen, final = schedule(caps, {'a': [first]})
        # Simulate release: rebuild capacities with the hold removed.
        rebuilt = {'BIG': RollCapacity('BIG', 'blk', 200, 0)}
        second = self.plan('b', {'BIG': 180})
        chosen_b, final_b = schedule(rebuilt, {'b': [second]})
        self.assertIsNotNone(chosen_b['b'])
        self.assertEqual(final_b['BIG'].available_cm, 20)

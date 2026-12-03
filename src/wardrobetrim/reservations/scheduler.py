"""Cross-requisition scheduling.

Several costume requisitions pass the same find-trim entry at once. The ranking
trades two goals against each other:

* a main-stage urgent order prefers a single large roll of one dye lot so the
  layup can be cut together without a colour-matching round trip;
* scattered small orders should be completed whenever possible, even when the
  large roll is the only roll they can use.

Plans are therefore produced per requisition and then admitted in a fixed
precedence order against the *live* remaining capacity, so a roll can never be
promised beyond its available remainder.
"""
from collections import defaultdict

from .contracts import Claim, HoldLine


def _offer_view(offer):
    detail = offer.detail
    return {
        'key': offer.candidate.key,
        'dye_lot': detail['dye_lot'],
        'issue_cm': detail['issue_cm'],
        'value': offer.value,
        'remaining_cm': detail['remaining_cm'],
    }


def build_plans(offers, demand, *, urgent=False, large_roll_cm=600):
    """Return every feasible issue plan for one requisition, best first."""
    wanted = demand.facets.get('length_cm', 20)
    layup = max(1, demand.facets.get('layup', demand.facets.get('cuts', 2)))
    required_total = wanted * layup
    views = [_offer_view(offer) for offer in offers]
    lot_rolls = defaultdict(list)
    for view in views:
        lot_rolls[view['dye_lot']].append(view)

    plans = []
    for dye_lot, group in lot_rolls.items():
        group = sorted(group, key=lambda row: (-row['value'], row['key']))
        # One roll carries the whole layup: the preferred same-lot large-roll plan.
        # Every roll that fits yields a plan, so ranking (not input order) picks the best.
        for row in group:
            capacity_cuts = (row['remaining_cm'] + wanted) // wanted
            if capacity_cuts >= layup:
                lines = (HoldLine(row['key'], dye_lot, required_total, layup),)
                plans.append(_claim(demand, urgent, lines, True,
                                    row['remaining_cm'] + wanted >= large_roll_cm,
                                    0, row['value']))
        # Same dye lot split across two rolls: still avoids colour re-matching.
        if len(group) >= 2:
            first, second = group[0], group[1]
            first_cuts = min((first['remaining_cm'] + wanted) // wanted, layup - 1)
            second_cuts = layup - first_cuts
            if first_cuts >= 1 and (second['remaining_cm'] + wanted) // wanted >= second_cuts:
                lines = (HoldLine(first['key'], dye_lot, wanted * first_cuts, first_cuts),
                         HoldLine(second['key'], dye_lot, wanted * second_cuts, second_cuts))
                large = (first['remaining_cm'] + wanted >= large_roll_cm or
                         second['remaining_cm'] + wanted >= large_roll_cm)
                value = (first['value'] + second['value']) / 2
                plans.append(_claim(demand, urgent, lines, True, large, 0, value))

    # Fallback: take as many cuts as the best rolls can give, possibly mixed lots.
    if not any(plan.complete for plan in plans):
        lines, covered = [], 0
        for row in views:
            cuts = min(layup - covered, (row['remaining_cm'] + wanted) // wanted)
            if cuts <= 0:
                continue
            lines.append(HoldLine(row['key'], row['dye_lot'], wanted * cuts, cuts))
            covered += cuts
            if covered == layup:
                break
        if lines:
            value = sum(row['value'] for row in views[:len(lines)]) / len(lines)
            plans.append(_claim(demand, urgent, tuple(lines), covered == layup, False,
                                required_total - covered * wanted, value))
    plans.sort(key=_plan_order)
    return plans


def _claim(demand, urgent, lines, same_lot, large_roll, shortage, value):
    return Claim(request_id=demand_summary_id(demand), urgent=urgent,
                 complete=shortage <= 0, same_lot=same_lot, large_roll=large_roll,
                 shortage=max(0, shortage), value=value, lines=lines)


def demand_summary_id(demand):
    return getattr(demand, 'request_id', '') or ''


def _plan_order(claim):
    # Higher urgency, complete plans, same lot, large rolls, less shortage first;
    # value then a stable roll key break the remaining ties deterministically.
    return (0 if claim.urgent else 1, 0 if claim.complete else 1,
            0 if claim.same_lot else 1, 0 if claim.large_roll else 1,
            claim.shortage, -claim.value,
            tuple(line.roll_key for line in claim.lines), claim.request_id)


def schedule(capacities, candidates):
    """Admit plans against live capacities.

    ``candidates`` maps request id to an ordered list of Claim plans.
    Returns the chosen claim per request (or None when nothing fits) and the
    final capacity view after every admission.
    """
    pool = {key: cap.available_cm for key, cap in capacities.items()}
    order = sorted(candidates, key=lambda request_id: _request_order(request_id, candidates[request_id]))
    chosen = {}
    for request_id in order:
        selected = None
        for claim in candidates[request_id]:
            need = defaultdict(int)
            for line in claim.lines:
                need[line.roll_key] += line.issue_cm
            if all(pool.get(roll, 0) >= amount for roll, amount in need.items()):
                selected = claim
                break
        if selected is None:
            chosen[request_id] = None
            continue
        for line in selected.lines:
            pool[line.roll_key] -= line.issue_cm
        chosen[request_id] = selected
    final = {key: type(capacities[key])(
        capacities[key].roll_key, capacities[key].dye_lot,
        capacities[key].physical_cm,
        capacities[key].physical_cm - remaining)
        for key, remaining in pool.items()}
    return chosen, final


def _request_order(request_id, plans):
    head = plans[0]
    # Urgent requests whose top plan is complete and same-lot lead, then every
    # other complete request, so scattered small orders keep their sole roll.
    tier = 0 if (head.urgent and head.complete and head.same_lot) else (1 if head.complete else 2)
    return (tier, 0 if head.urgent else 1, request_id)

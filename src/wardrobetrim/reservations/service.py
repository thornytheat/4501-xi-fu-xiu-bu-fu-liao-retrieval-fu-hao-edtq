"""Reservation ledger: live available remainder, holds and releases."""
from ..storage import Fault, fingerprint
from .contracts import RollCapacity
from .scheduler import build_plans


def physical_remainder(attrs):
    return attrs['stock_cm'] - attrs['sealed_cm']


def live_rows(ledger):
    edition = ledger.edition('catalog')
    if edition is None:
        raise Fault('NO_ACTIVE_EDITION', '布卷登记册尚未生效', 409)
    retired = set(edition.data.get('retired', ()))
    return {key: card for key, card in edition.data['rows'].items() if key not in retired}


def capacities(ledger, rows):
    """RollCapacity per catalog row, subtracting every still-held slip."""
    keys = tuple(rows)
    loads = ledger.reservation_loads(keys)
    result = {}
    for key, card in rows.items():
        attrs = card['attrs']
        result[key] = RollCapacity(key, attrs['dye_lot'], physical_remainder(attrs),
                                   loads[key]['held_cm'])
    return result


def available_cards(rows, ledger):
    """Catalog rows projected onto the live available remainder.

    Recall and ranking read this view so released slips and roll re-postings are
    reflected immediately. ``stock_cm`` becomes the currently claimable length
    while ``sealed_cm`` keeps the original sealed portion for the audit trail.
    """
    caps = capacities(ledger, rows)
    projected = {}
    for key, card in rows.items():
        cap = caps[key]
        if cap.available_cm <= 0:
            continue
        view = dict(card)
        attrs = dict(card['attrs'])
        attrs['stock_cm'] = cap.available_cm
        attrs['sealed_cm'] = 0
        view['attrs'] = attrs
        projected[key] = view
    return projected, caps


def plan_for(decision, demand):
    plans = build_plans(decision.offers, demand, urgent=demand.urgent)
    return plans[0] if plans else None


def reserve(ledger, identifier, audience, raw, claim, clock):
    """Atomically verify remainder and book the slip's hold lines.

    Runs inside the caller's write transaction (BEGIN IMMEDIATE), so concurrent
    slips serialize here and cumulative holds can never exceed the remainder.
    """
    caps = capacities(ledger, live_rows(ledger))
    need = {}
    for line in claim.lines:
        need[line.roll_key] = need.get(line.roll_key, 0) + line.issue_cm
    over = [roll_key for roll_key, amount in need.items()
            if roll_key not in caps or caps[roll_key].available_cm < amount]
    if over:
        raise Fault('ROLL_REMAINDER_EXHAUSTED',
                    '布卷可领余量不足：' + '、'.join(sorted(over)), 409)
    ledger.hold_reservation(identifier, audience, fingerprint(raw),
                            [line.summary() for line in claim.lines], clock)
    return [line.summary() for line in claim.lines]


def release(ledger, identifier, reader, clock):
    """Release a slip's holds. Idempotent: a second call reports zero lines."""
    from ..pickup_slip.audit import owner_hash
    document = ledger.receipt(identifier)
    if document is None:
        raise Fault('RECEIPT_MISSING', '找不到指定取料签', 404)
    if document['audience'] != owner_hash(reader):
        raise Fault('RECEIPT_MISSING', '访问凭据对当前回执无效', 404)
    lines = ledger.receipt_reservation(identifier)
    freed = ledger.release_reservation(identifier, clock)
    return {'id': identifier, 'state': 'released', 'released_lines': freed,
            'released_cm': sum(line['issue_cm'] for line in lines if line['status'] == 'held'),
            'remaining_lines': sum(1 for line in lines if line['status'] != 'held')}


def hold_summary(ledger, identifier):
    lines = ledger.receipt_reservation(identifier)
    return [{'roll_key': line['roll_key'], 'dye_lot': line['dye_lot'],
             'issue_cm': line['issue_cm'], 'cuts': line['cuts'], 'status': line['status']}
            for line in lines]


__all__ = ['HoldLine', 'RollCapacity', 'available_cards', 'build_plans', 'capacities',
           'hold_summary', 'live_rows', 'plan_for', 'release', 'reserve', 'schedule']

"""Corroborate reciprocal exact matches with capture order or equivalent occurrence groups."""
from collections import defaultdict
from ..validation import canonical_merchant
from .reconciliation import MatchDecision


def supplement(decisions, transactions, financial_order, reward_order, rewards, financial_refs):
    available = {t.id: t for t in transactions if t.kind in {"purchase", "refund"}}
    unmatched = {e.id: e for e, d in decisions.items() if not d.transaction}
    anchors = {e.id: d.transaction.id for e, d in decisions.items() if d.transaction}
    anchors.update({r.id: r.match.transaction_id for r in rewards.rows.values() if r.match and r.match.method != "equivalent_group"})
    for key in anchors.values():
        available.pop(key, None)

    by_day = defaultdict(set)
    for t in available.values():
        for day in {t.transaction_date, t.post_date} - {None}:
            by_day[t.card_id, t.kind, day, abs(t.original_amount)].add(t.id)
    candidates = {k: by_day[e.card_id, e.kind, e.activity_date, e.amount] for k, e in unmatched.items()}
    claims = defaultdict(set)
    for k, ids in candidates.items():
        for t in ids:
            claims[t].add(k)

    # A carrier-only display can identify a ticket if the purchase is unique
    # on both sides. Two different ticket endings are never interchangeable.
    for key, ids in candidates.items():
        evidence = unmatched[key]
        if len(ids) != 1 or evidence.requires_manual_match:
            continue
        txn_id = next(iter(ids))
        if claims[txn_id] != {key}:
            continue
        txn = available[txn_id]
        names = {canonical_merchant(row.description) for row in (evidence, txn)}
        if any(name.split(" TICKET ")[0] + " AIRLINES" in names for name in names if " TICKET " in name):
            decisions[evidence] = MatchDecision(txn, "carrier_ticket")
            anchors[key] = txn_id

    # Source order applies only within a particular pair of displayed lists.
    # Two established anchors must enclose the same single eligible occurrence.
    fpos = {key: i for i, key in enumerate(financial_order)}
    for order in reward_order:
        for left, middle, right in zip(order, order[1:], order[2:]):
            if middle not in unmatched or middle in anchors:
                continue
            statuses = {rewards.rows[k].posting_status for k in (left, middle, right)}
            if len(statuses) != 1:
                continue
            a, c = fpos.get(anchors.get(left)), fpos.get(anchors.get(right))
            if a is None or c is None or abs(a - c) != 2:
                continue
            key = financial_order[(a + c) // 2]
            if candidates[middle] != {key} or claims[key] != {middle}:
                continue
            e, t = unmatched[middle], available[key]
            if e.requires_manual_match:
                continue
            names = [canonical_merchant(row.description) for row in (e, t)]
            if any(" TICKET " in name for name in names) and names[0] != names[1]:
                continue
            decisions[e] = MatchDecision(t, "sequence_anchors")
            anchors[middle] = key

    groups = defaultdict(list)
    for key, evidence in unmatched.items():
        if key not in anchors:
            groups[evidence.kind, evidence.activity_date, evidence.amount, canonical_merchant(evidence.description)].append(evidence)
    for (_, day, _, merchant), group in groups.items():
        indexes = {e.id for e in group}
        ids = {i for e in group for i in candidates[e.id]
               if canonical_merchant(available[i].description) == merchant}
        if len(group) < 2 or len(group) != len(ids) or any(e.requires_manual_match for e in group):
            continue
        # Every edge must fit, and an exact candidate outside this group must
        # never lose its claim as a consequence of the group assignment.
        if any(not ids.issubset(candidates[e.id]) for e in group) or any(
                canonical_merchant(unmatched[r].description) == merchant for i in ids for r in claims[i] - indexes):
            continue
        txns = [available[i] for i in sorted(ids)]
        if any(t.transaction_date != day for t in txns):
            continue
        if ids & financial_refs or indexes & rewards.bound:
            continue
        financial_values = {(t.description.casefold().strip(), t.post_date, t.issuer_category, t.source_type,
                             t.calculation.total if t.calculation else None) for t in txns}
        reward_values = {(e.description.casefold().strip(), e.points, e.multiplier, e.posting_status,
                          str(rewards.components.get(e.id, []))) for e in group}
        if len(financial_values) == len(reward_values) == 1:
            for evidence, transaction in zip(sorted(group, key=lambda e: e.id), txns, strict=True):
                decisions[evidence] = MatchDecision(transaction, "equivalent_group")

"""Fold successive rewards observations into the identities used by Chase paste."""
from collections import Counter, defaultdict
from datetime import timezone

from ..importers.chase_rewards import _classify
from ..models import ObservedReward
from ..validation import InputError, canonical_merchant, possible_display_change, validate_reward_evidence
from .reconciliation import _evidence_key


def normalized(row, unit):
    if row["reward_unit"] != unit:
        raise InputError("Missing reward unit or unit conflicts with the mapped card.")
    if row["total_rewards"] is None:
        raise InputError("Issuer reward amount is missing.")
    merchant = canonical_merchant(row["description"] or "")
    kind = {"internal_transfer": "transfer", "bonus": "unclassified", "unknown": "unclassified"}.get(
        row["kind"], row["kind"])
    kind = _classify(merchant, kind, row["amount"], row["total_rewards"])
    return validate_reward_evidence(row["transaction_date"], row["description"], kind, row["amount"],
                                    row["total_rewards"], row["earn_rate"], require_amount=True, unit=unit, posting_status=row["status"])


def natural(row):
    return row.activity_date, canonical_merchant(row.description), row.kind, row.amount


class RewardIndex:
    def __init__(self, existing, card_id, refs, components):
        self.card_id = card_id
        self.max_occurrence = Counter()
        self.components = dict(components)
        self.claimed = set()
        self.similar = defaultdict(list)
        self.names = defaultdict(set)
        self.rows = {}
        self.references = dict(refs)
        self.bound = set(refs.values())
        self.matched = {r.id for r in existing if r.match}
        self.next_id = -1
        for item in existing:
            self.index(item)

    def index(self, item):
        self.rows[item.id] = item
        self.max_occurrence[item.fingerprint] = max(self.max_occurrence[item.fingerprint], item.occurrence)
        day, merchant, kind, amount = natural(item)
        self.similar[day, merchant, kind, amount].append(item)
        self.names[day, kind, amount].add(merchant)

    def capture_order(self, rows, unit):
        """Reserve known references and same-status observations before considering transitions."""
        self.claimed.clear()
        self.prior = set(self.rows)
        self.remaining = Counter()
        self.incoming_refs = Counter(row.get("reference") for row in rows)
        def priority(entry):
            index, raw = entry
            try:
                probe = ObservedReward(**normalized(raw, unit))
            except (InputError, KeyError):
                return 3, index
            self.remaining[natural(probe), probe.points, probe.posting_status] += 1
            peers = self.similar.get(natural(probe), ())
            if raw.get("reference") in self.references:
                return 0, index
            fits = any(p.posting_status == probe.posting_status and p.points == probe.points
                       and p.multiplier == probe.multiplier for p in peers)
            component_match = raw.get("components") and any(self.components.get(p.id) == raw["components"] for p in peers)
            return (1 if fits and component_match else 2 if fits else 3), index
        return sorted(enumerate(rows), key=priority)

    def has_possible_duplicate(self, probe):
        day, merchant, kind, amount = natural(probe)
        for other in self.names[day, kind, amount] - {merchant}:
            truncated = possible_display_change(merchant, other)
            for peer in self.similar[day, other, kind, amount]:
                if peer.id not in self.prior or peer.id in self.claimed:
                    continue
                if truncated or (peer.source and peer.source != "connect_json" and peer.points == probe.points):
                    return True
        return False

    def compare(self, raw, unit, counts, stale, stamp):
        fields = normalized(raw, unit)
        key = _evidence_key(fields)
        counts[key, fields["posting_status"]] += 1
        probe = ObservedReward(card_id=self.card_id, fingerprint=key, **fields)
        self.remaining[natural(probe), probe.points, probe.posting_status] -= 1
        peers = self.similar[natural(probe)]
        reference = raw["reference"]
        components = raw.get("components") or []
        target = self.rows.get(self.references.get(reference)) if reference else None
        if reference and self.incoming_refs[reference] > 1:
            return "ambiguous", None, {}, "Order reference appears on several observations."
        if target and natural(target) != natural(probe):
            return "ambiguous", target, {}, "Order reference conflicts with other evidence."
        if not target:
            available = [p for p in peers if p.id not in self.claimed and p.id in self.prior
                         and (not reference or p.id not in self.bound)]
            fits = [p for p in available if p.points == probe.points and
                    (p.multiplier is None or probe.multiplier is None or p.multiplier == probe.multiplier)
                    and (not components or not self.components.get(p.id) or self.components[p.id] == components)]
            same = [p for p in fits if p.posting_status == probe.posting_status]
            pool = same or fits
            exact_components = [p for p in pool if (self.components.get(p.id) or []) == components]
            pool = exact_components or pool
            if pool:
                signatures = {(p.points, p.multiplier, p.posting_status, str(self.components.get(p.id) or []),
                               p.id if p.id in self.bound else None) for p in pool}
                partial_transition = (not same and probe.posting_status == "posted"
                    and len(pool) > 1 + self.remaining[natural(probe), probe.points, probe.posting_status]
                    and any(p.id in self.matched for p in pool))
                if partial_transition or len(signatures) > 1 or (len(pool) > 1 and (reference or components and not exact_components)):
                    return "ambiguous", None, {}, "Several reward occurrences could receive this evidence."
                target = min(pool, key=lambda p: (p.occurrence, p.id))
            elif available:
                return "ambiguous", None, {}, "Reward values or components differ for a possible existing occurrence."
        changes = {}
        if target is None:
            if not reference and self.has_possible_duplicate(probe):
                return "ambiguous", None, {}, "A same-date reward has different merchant or ticket evidence."
            probe.occurrence = self.max_occurrence[key] + 1
            probe.id = self.next_id
            self.next_id -= 1
            self.index(probe)
            self.claimed.add(probe.id)
            if reference:
                self.references[reference] = probe.id
                self.bound.add(probe.id)
            if components:
                self.components[probe.id] = components
            return "new", probe, fields, ""
        self.claimed.add(target.id)
        if components and self.components.get(target.id) not in (None, components):
            return "ambiguous", target, {}, "Reported reward components disagree."
        if target.withdrawn_at:
            return "unchanged", target, {}, "Previously withdrawn evidence."
        if target.source and target.source != "connect_json" and target.created_at:
            stale = stale or stamp < target.created_at.replace(tzinfo=timezone.utc).isoformat()
        if target.points != probe.points:
            if self.references.get(reference) != target.id or target.id in self.matched or stale:
                return "ambiguous", target, {}, "Conflicting reward total requires review."
            changes["points"] = probe.points
        if target.multiplier is None and probe.multiplier is not None:
            changes["multiplier"] = probe.multiplier
        elif target.multiplier is not None and probe.multiplier is not None and probe.multiplier != target.multiplier:
            return "ambiguous", target, {}, "Reported multipliers disagree."
        if target.posting_status != "posted" and probe.posting_status == "posted":
            changes["posting_status"] = "posted"
        if changes and stale:
            return "ambiguous", target, {}, "An older observation cannot change confirmed evidence."
        if reference:
            self.references[reference] = target.id
            self.bound.add(target.id)
        added_components = bool(components and not stale and not self.components.get(target.id))
        if added_components:
            self.components[target.id] = components
        if not changes:
            return "updated" if added_components else "unchanged", target, {}, ""
        # The durable fingerprint is the original observation. Natural comparison
        # recognizes richer evidence without changing historical occurrence slots.
        # Keep the session's persistent instance untouched during preview.
        updated = ObservedReward(**{c.name: getattr(target, c.name) for c in ObservedReward.__table__.columns})
        for k, v in changes.items():
            setattr(updated, k, v)
        peers.remove(target)
        self.index(updated)
        return "updated", updated, changes, ""

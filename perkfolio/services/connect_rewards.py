"""Fold successive rewards observations into the identities used by Chase paste."""
from collections import defaultdict
from datetime import timezone

from ..importers.chase_rewards import _classify
from ..models import ObservedReward
from ..validation import InputError, canonical_merchant, validate_reward_evidence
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
    def __init__(self, existing, card_id, refs):
        self.card_id = card_id
        self.exact = {}
        self.similar = defaultdict(list)
        self.rows = {}
        self.references = dict(refs)
        self.bound = set(refs.values())
        self.matched = {r.id for r in existing if r.match}
        self.next_id = -1
        for item in existing:
            self.index(item)

    def index(self, item):
        self.rows[item.id] = item
        self.exact[item.fingerprint, item.occurrence] = item
        self.similar[natural(item)].append(item)

    def compare(self, raw, unit, counts, stale, stamp):
        fields = normalized(raw, unit)
        key = _evidence_key(fields)
        counts[key, fields["posting_status"]] += 1
        occurrence = counts[key, fields["posting_status"]]
        probe = ObservedReward(card_id=self.card_id, fingerprint=key, occurrence=occurrence, **fields)
        target = self.exact.get((key, occurrence))
        peers = self.similar[natural(probe)]
        reference = raw["reference"]
        referenced = self.rows.get(self.references.get(reference)) if reference else None
        if referenced and (natural(referenced) != natural(probe) or target and target.id != referenced.id):
            return "ambiguous", referenced, {}, "Order reference conflicts with other evidence."
        if reference and not referenced and target and target.id in self.bound:
            return "ambiguous", target, {}, "Different order references identify similar reward activity."
        target = target or referenced
        changes = {}
        if target is None and any(p.fingerprint != key for p in peers):
            # The issuer frequently omits a multiplier on its condensed list.
            fits = [p for p in peers if p.points == probe.points and
                    (p.multiplier is None or probe.multiplier is None or p.multiplier == probe.multiplier)]
            if len(peers) == len(fits) == occurrence == 1:
                target = fits[0]
            else:
                return "ambiguous", None, {}, "Reward values differ for a possible existing occurrence."
        if target is None:
            probe.id = self.next_id
            self.next_id -= 1
            self.index(probe)
            if reference:
                self.references[reference] = probe.id
                self.bound.add(probe.id)
            return "new", probe, fields, ""
        if target.withdrawn_at:
            return "unchanged", target, {}, "Previously withdrawn evidence."
        if target.source and target.source != "connect_json" and target.created_at:
            stale = stale or stamp < target.created_at.replace(tzinfo=timezone.utc).isoformat()
        if target.points != probe.points:
            if not referenced or target.id in self.matched or stale:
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
        if not changes:
            return "unchanged", target, {}, ""
        if "points" in changes or "multiplier" in changes:
            merged = {**fields, "multiplier": changes.get("multiplier", target.multiplier)}
            changes["fingerprint"] = _evidence_key(merged)
            if (changes["fingerprint"], target.occurrence) in self.exact:
                return "ambiguous", target, {}, "Corrected reward overlaps another occurrence."
        # Keep the session's persistent instance untouched during preview.
        updated = ObservedReward(**{c.name: getattr(target, c.name) for c in ObservedReward.__table__.columns})
        for k, v in changes.items():
            setattr(updated, k, v)
        self.exact.pop((target.fingerprint, target.occurrence))
        peers.remove(target)
        self.index(updated)
        return "updated", updated, changes, ""

"""Assess each card and dataset from compact evidence retained on confirmed batches."""
from datetime import date, timedelta

from ..models import RewardActivityCoverage

DAY = timedelta(days=1)


def interval(start, end):
    return [date.fromisoformat(start), date.fromisoformat(end)]


def union(intervals):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + DAY:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def uncovered(gaps, verified):
    remaining = union(gaps)
    for start, end in union(verified):
        next_gaps = []
        for left, right in remaining:
            if end < left or start > right:
                next_gaps.append([left, right])
            else:
                if left < start:
                    next_gaps.append([left, start - DAY])
                if right > end:
                    next_gaps.append([end + DAY, right])
        remaining = next_gaps
    return remaining


def coverage_entry(dataset, valid):
    entry = {k: v for k, v in dataset.items() if k != "records"}
    selected = entry.get("selected_range")
    verified = None
    if valid:
        if entry["dataset"] == "financial":
            complete = (entry["completeness"] == "complete_displayed_selection"
                        and entry["record_count"] == entry["loaded_count"] == entry["available_count"])
        else:
            complete = (entry["completeness"] == "complete_available_history" and entry["end_marker"]
                        and entry["more_available"] is False and (entry["activity_filter"] or "").lower() == "all activity")
        if complete and selected and selected["unfiltered"]:
            verified = [selected["start"], selected["end"]]
        elif (complete and not selected and entry["dataset"] == "rewards" and entry["oldest_date"]
              and entry["newest_date"] <= entry["captured_at"][:10]):
            verified = [entry["oldest_date"], entry["captured_at"][:10]]
    return dict(entry, verified=verified)


def assess(dataset, history, added, account):
    prior = [e for record in history for e in record["observations"] if e["dataset"] == dataset]
    current = [e for e in added if e["dataset"] == dataset]
    entries = prior + current
    verified = [interval(*e["verified"]) for e in entries if e["verified"]]
    if dataset == "rewards":
        verified.extend([r.starts_on, r.ends_on] for r in RewardActivityCoverage.query.filter_by(
            account_id=account.id, revoked_at=None, scope="available"))
    # Gaps arise between observed windows; activity endpoints alone never verify a window.
    windows = union([interval(e["oldest_date"], e["newest_date"]) for e in entries if e["oldest_date"]] + verified)
    gaps = [[a[1] + DAY, b[0] - DAY] for a, b in zip(windows, windows[1:])]
    gaps.extend(interval(*g) for record in history for g in record["coverage"][dataset]["gaps"])
    def strings(ranges):
        return [[a.isoformat(), b.isoformat()] for a, b in ranges]
    gaps = strings(uncovered(gaps, verified))
    status = "potential_gap" if gaps else "verified_interval" if verified else "partial" if entries else "unobserved"
    observed = union([interval(e["oldest_date"], e["newest_date"]) for e in entries if e["oldest_date"]])
    return dict(status=status, gaps=gaps, observed=strings(observed), verified=strings(union(verified)),
                captured_through=max((e["captured_at"][:10] for e in entries), default=None))


def overlap(financial, rewards):
    return [[max(a, c), min(b, d)] for a, b in financial.get("observed", [])
            for c, d in rewards.get("observed", []) if max(a, c) <= min(b, d)]


LABELS = {"issuer_matched": "Issuer rewards matched", "issuer_pending": "Issuer rewards pending",
          "outside_rewards": "Calculated only · outside available rewards history",
          "awaiting_rewards": "Awaiting issuer rewards", "unexplained_purchase": "Unexplained in-window purchase",
          "ambiguous_identity": "Ambiguous transaction identity", "potential_gap": "Potential coverage gap"}


def purchase_status(transaction, coverage):
    if transaction.match:
        return "issuer_pending" if transaction.match.evidence.posting_status == "pending" else "issuer_matched"
    day = str(transaction.post_date or transaction.transaction_date)
    def contains(intervals):
        return any(start <= day <= end for start, end in intervals)
    if contains(coverage.get("gaps", [])):
        return "potential_gap"
    if contains(coverage.get("verified", [])):
        end = coverage.get("captured_through")
        if end and (date.fromisoformat(end) - date.fromisoformat(day)).days > 3:
            return "unexplained_purchase"
    windows = coverage.get("observed", [])
    if windows and day < windows[0][0] and not contains(coverage.get("verified", [])):
        return "outside_rewards"
    return "awaiting_rewards"

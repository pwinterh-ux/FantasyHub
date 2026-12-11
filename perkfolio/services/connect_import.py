"""Household-authorized, transactional Connect preview and confirmation service."""
from collections import Counter, defaultdict
from datetime import date, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re
import unicodedata


from flask import current_app

from app import db
from ..importers.connect import parse_capture, timestamp, utc_stamp
from ..models import (CardTransaction, HouseholdCard, HouseholdUser, ImportBatch, ObservedReward, ReviewItem,
                      RewardBalance, RewardEvidenceDecision, utcnow)
from ..validation import InputError, fingerprint, redact_airline_ticket
from . import connect_matching, household_reset, connect_financial, reconciliation, reward_accounts
from .connect_coverage import LABELS, assess, coverage_entry, overlap, purchase_status
from .connect_rewards import RewardIndex
from .imports import PREVIEW_LIFETIME, cycle_close
from .reward_engine import CalculationRules, calculate, recalculate

VERSION = "perkfolio-connect-v1"
DRAFT = "connect_preview"


class StalePreview(InputError):
    pass


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def household_cards(household_id, actor_id):
    return HouseholdCard.query.join(HouseholdUser, HouseholdUser.household_id == HouseholdCard.household_id).filter(
        HouseholdCard.household_id == household_id, HouseholdUser.user_id == actor_id
    ).order_by(HouseholdCard.id).all()


def product_key(name):
    name = unicodedata.normalize("NFKC", name.replace("℠", "").replace("®", "").replace("™", "")).casefold()
    return re.sub(r" (?:credit )?card$", "", name.removeprefix("chase ").replace("unitedsm ", "united ")).strip()


def resolve(incoming, cards, mappings):
    results = []
    used = set()
    if mappings.keys() - {c["local_id"] for c in incoming}:
        raise InputError("Unknown card mapping.")
    for source in incoming:
        key, ident = source["local_id"], source["identity"]
        stable = ident.get("perkfolio_card_id")
        program = {"united_mileageplus": "united-mileageplus", "ultimate_rewards": "chase-ur"}.get(ident["reward_program"])
        candidates = [c for c in cards if (stable is None or stable == c.id)
                      and c.product.issuer.casefold() == ident["issuer"]
                      and (not ident["last_four"] or c.last_four == ident["last_four"])
                      and (not program or c.product.program.code == program)
                      and (not ident["reward_unit"] or c.product.program.unit == ident["reward_unit"])
                      and (not ident["product_name"] or product_key(c.product.name) == product_key(ident["product_name"]))
                      and (not ident.get("household_member") or c.owner.name.casefold() == ident["household_member"].casefold())]
        if not candidates:
            raise InputError("Capture identity conflicts with the available household cards.")
        card = None
        attribution = None
        if key in mappings:
            card = next((c for c in candidates if c.id == mappings[key]), None)
            if not card:
                raise InputError("Card mapping conflicts with the household or issuer identity.")
            attribution = "manual"
        elif len(candidates) == 1 and (stable or ident["last_four"]):
            card = candidates[0]
            attribution = "automatic" if stable else "inferred"
        if card:
            if card.id in used:
                raise InputError("Two captured cards resolve to the same household card.")
            used.add(card.id)
        results.append((source, card, attribution, candidates))
    return results


def create_preview(household_id, actor_id, raw):
    cards = household_cards(household_id, actor_id)
    if not cards:
        raise InputError("Choose a household with an existing card.")
    source = parse_capture(raw)
    resolve(source["cards"], cards, {})
    ImportBatch.query.filter(ImportBatch.state == DRAFT, ImportBatch.card_id.in_([c.id for c in cards]),
                             ImportBatch.created_at <= utcnow() - PREVIEW_LIFETIME).update(
                                 {"state": "expired", "preview": None}, synchronize_session=False)
    batch = ImportBatch(card_id=cards[0].id, uploaded_by=actor_id, filename="Perkfolio Connect JSON",
                        file_hash=sha256(raw).hexdigest(), mapping_version=VERSION, state=DRAFT, row_count=0,
                        preview=dict(source=source, digest=digest(source), mappings={}, household_id=household_id))
    db.session.add(batch)
    db.session.flush()
    return batch


def load_batch(household_id, actor_id, batch_id, lock=False):
    query = ImportBatch.query.join(HouseholdCard).join(HouseholdUser, HouseholdUser.household_id == HouseholdCard.household_id).filter(
        ImportBatch.id == batch_id, ImportBatch.mapping_version == VERSION, ImportBatch.uploaded_by == actor_id,
        HouseholdCard.household_id == household_id, HouseholdUser.user_id == actor_id)
    if lock:
        # All writers start a fresh transaction. Lock the preview and membership before consistent reads.
        household_reset.lock_household(household_id)
        query = query.with_for_update()
    batch = query.first()
    if not batch:
        raise InputError("Connect import unavailable for this household.")
    if batch.state != "confirmed":
        if batch.state != DRAFT or batch.created_at <= utcnow() - PREVIEW_LIFETIME:
            raise InputError("This Connect preview expired. Upload the capture again.")
        if digest(batch.preview["source"]) != batch.preview["digest"] or batch.preview["household_id"] != household_id:
            raise InputError("Preview payload changed. Upload the capture again.")
    return batch


def record_op(plan, dataset, status, target, fields, reason, observation, index, unit):
    plan["counts"][dataset + "_" + status] += 1
    plan["counts"][dataset] += 1
    plan["counts"][status] += 1
    if status == "unchanged":
        plan["unchanged"].append(dict(dataset=dataset, label=observation.get("description"), date=observation.get("transaction_date")))
    else:
        plan["details"].append(dict(dataset=dataset, status=status, label=observation.get("description") or f"Row {index + 1}",
                                    date=observation.get("transaction_date"),
                                    value=observation.get("original_amount" if dataset == "financial" else "total_rewards"),
                                    unit=unit, reason=reason))
    if status in {"new", "updated", "enriched"}:
        plan["ops"].append(dict(dataset=dataset, status=status, target=target, fields=fields))


def plan_card(source, card, attribution):
    account = reward_accounts.account_for_card(card)
    history = [p["card_evidence"] for (p,) in db.session.query(ImportBatch.preview).filter_by(
        card_id=card.id, mapping_version=VERSION, state="confirmed").order_by(ImportBatch.id) if p and "card_evidence" in p]
    refs, financial_refs, components = {}, {}, {}
    for h in history:
        refs.update(h.get("references", {}))
        components.update({int(k): v for k, v in h.get("components", {}).items()})
        financial_refs.update(h.get("financial_references", {}))
    previous_stamps = {name: max((utc_stamp(e["captured_at"]) for h in history for e in h["observations"]
                                  if e["dataset"] == name), default="") for name in ("financial", "rewards")}
    plan = dict(card_id=card.id, account_id=account.id, owner_id=card.owner_id, product_id=card.product_id,
                last_four=card.last_four, closing_day=card.closing_day, opened_on=str(card.opened_on),
                attribution=attribution, counts=Counter(), financial_references={}, details=[], unchanged=[], ops=[], observations=[], matches=[],
                snapshot_evidence=source["snapshot"], snapshots=[], balance_conflicts=[], proposals=source["proposals"], summaries={}, warnings=[], accepted_datasets=[])
    has_rewards = any(s["dataset"] == "rewards" for s in source["sets"])
    existing_rewards = reconciliation._observed_rewards(card.id)
    rewards = RewardIndex(existing_rewards, card.id, refs, components)
    matched = {r.id for r in existing_rewards if r.match}
    observed_ids = set()
    financial_order, reward_orders = [], []
    local_financial, local_rewards = {}, {}
    for ds in sorted(source["sets"], key=lambda d: utc_stamp(d["captured_at"])):
        name = ds["dataset"]
        stamp = utc_stamp(ds["captured_at"])
        stale = stamp < previous_stamps[name]
        previous_stamps[name] = max(stamp, previous_stamps[name])
        before = plan["counts"]["rejected"] + plan["counts"]["ambiguous"]
        rows = ds["records"]
        if name == "financial":
            existing = connect_financial.ledger_rows(card.id, rows, financial_refs)
            decisions = connect_financial.compare(rows, existing, references=financial_refs)
            for i, row in enumerate(rows):
                status, txn, changes, reason = decisions[i]
                if status == "new" and row["transaction_date"] < str(card.opened_on):
                    status, reason = "rejected", "Transaction predates the mapped card."
                if stale and changes:
                    status, reason = "ambiguous", "An older capture cannot change existing transaction evidence."
                ref = row.get("issuer_reference")
                if ref and ref not in financial_refs and status in {"new", "unchanged", "enriched"}:
                    plan["financial_references"][ref] = txn.id if txn else -(i + 1)
                if status in {"new", "enriched", "unchanged", "updated"} and row["kind"] in {"purchase", "refund"}:
                    financial_order.append(txn.id if txn else -(i + 1))
                    if row.get("local_id"):
                        local_financial[row["local_id"]] = financial_order[-1]
                fields = row if status == "new" else changes
                record_op(plan, name, status, txn.id if txn else -(i + 1), fields, reason, row, i, "USD")
        else:
            counts = Counter()
            new_entries = []
            reward_order = {}
            for i, row in rewards.capture_order(rows, account.program.unit):
                try:
                    if "error" in row:
                        raise InputError(row["error"])
                    status, reward, fields, reason = rewards.compare(row, account.program.unit, counts, stale, stamp)
                    if status == "new":
                        fields = dict(fields, fingerprint=reward.fingerprint, occurrence=reward.occurrence)
                        new_entries.append(fields)
                except InputError as error:
                    status, reward, fields, reason = "rejected", None, {}, str(error)
                if reward and status in {"new", "unchanged", "updated"} and not reward.withdrawn_at and reward.kind in {"purchase", "refund"}:
                    observed_ids.add(reward.id)
                    reward_order[i] = reward.id
                    if row.get("local_id"):
                        local_rewards[row["local_id"]] = reward.id
                record_op(plan, name, status, reward.id if reward else None, fields, reason, row, i, account.program.unit)
            reward_orders.append([reward_order[i] for i in sorted(reward_order)])
            repeated = {key for (key, _), count in counts.items() if count > 1}
            for fields in new_entries:
                if fields["fingerprint"] in repeated and fields["kind"] not in {"purchase", "refund"}:
                    fields["duplicate_review"] = "required"
        after = plan["counts"]["ambiguous"] + plan["counts"]["rejected"]
        plan["observations"].append(coverage_entry(ds, before == after))
        if (not rows or after - before < len(rows)) and name not in plan["accepted_datasets"]:
            plan["accepted_datasets"].append(name)
    plan["components"] = {k: v for k, v in rewards.components.items() if components.get(k) != v}
    plan["references"] = {k: v for k, v in rewards.references.items() if refs.get(k) != v}
    plan["coverage"] = {n: assess(n, history, plan["observations"], account) for n in ("financial", "rewards")}
    plan["overlap"] = overlap(plan["coverage"]["financial"], plan["coverage"]["rewards"])
    plan["purchase_statuses"] = Counter()
    if plan["ops"] or observed_ids or financial_order or has_rewards:
        plan_matches(card, plan, rewards, matched, observed_ids, financial_order, reward_orders,
                     set(financial_refs.values()) | set(plan["financial_references"].values()))
    if isinstance(source["proposals"], list):
        assignments = {r.id: r.match.transaction_id for r in existing_rewards if r.match}
        assignments.update({r: t for r, t, method in plan["matches"] if method != "equivalent_group"})
        plan["counts"]["validated_proposals"] = sum(
            local_financial.get(p["financial_record_id"]) is not None and
            assignments.get(local_rewards.get(p["reward_record_id"])) == local_financial[p["financial_record_id"]]
            for p in source["proposals"])
    for name, assessment in plan["coverage"].items():
        for start, end in assessment["gaps"]:
            plan["warnings"].append(f"Potential {name} coverage gap from {start} through {end}.")
    if source["unresolved"]:
        plan["details"].append(dict(dataset="rewards", status="ambiguous", label="Unassigned issuer details",
                                    reason=f'{source["unresolved"]} unresolved extension enrichments.'))
        plan["counts"]["ambiguous"] += source["unresolved"]
    for key in ("earnings_summary", "redemption_summary"):
        if source[key]:
            plan["summaries"][key] = source[key]
            plan["accepted_datasets"].append(key)
    plan["net_spending"] = str(sum((-Decimal(op["fields"]["original_amount"]) for op in plan["ops"]
        if op["dataset"] == "financial" and op["status"] == "new" and op["fields"]["kind"] in {"purchase", "refund"}), Decimal(0)))
    return plan


def plan_balances(plans):
    groups = defaultdict(list)
    for plan in plans:
        snapshot = plan["snapshot_evidence"]
        if not snapshot:
            continue
        plan["counts"]["balance_snapshots"] = 1
        instant = timestamp(snapshot["captured_at"]).astimezone(timezone.utc).replace(tzinfo=None)
        for scope in ("available", "pending"):
            value = snapshot[f"{scope}_rewards"]
            if value is not None:
                groups[plan["account_id"], instant, scope].append((plan, Decimal(value)))
    for (account_id, instant, scope), observations in groups.items():
        stored = {v for (v,) in db.session.query(RewardBalance.balance).filter_by(
            account_id=account_id, observed_at=instant, scope=scope)}
        values = stored.union(amount for _, amount in observations)
        if len(values) > 1:
            for plan, _ in observations:
                plan["counts"]["ambiguous"] += 1
                plan["balance_conflicts"].append([instant.isoformat(), scope])
                plan["details"].append(dict(dataset="balance", status="ambiguous", label=f"{scope.title()} balance",
                                            reason=f"Conflicting account balances observed at {instant.isoformat()} UTC."))
            continue
        for plan, _ in observations:
            if "account_snapshot" not in plan["accepted_datasets"]:
                plan["accepted_datasets"].append("account_snapshot")
        if not stored:
            first, amount = observations[0]
            first["snapshots"].append(dict(scope=scope, value=str(amount),
                                           captured_at=first["snapshot_evidence"]["captured_at"]))


def plan_matches(card, plan, rewards, matched, touched_rewards, financial_order, reward_orders, financial_refs):
    ledger = {t.id: t for t in reconciliation._transactions(card.id)}
    txns = {key: t for key, t in ledger.items() if not t.match}
    touched_txns = set(financial_order)
    rules = None
    for op in plan["ops"]:
        fields, key = op["fields"], op["target"]
        if op["dataset"] == "rewards":
            touched_rewards.add(key)
        elif key < 0:
            txns[key] = CardTransaction(id=key, card_id=card.id, description=fields["description"], kind=fields["kind"],
                                        issuer_category=fields["issuer_category"], merchant=fields["merchant"],
                                        transaction_date=date.fromisoformat(fields["transaction_date"]),
                                        post_date=date.fromisoformat(fields["post_date"]) if fields["post_date"] else None,
                                        original_amount=Decimal(fields["original_amount"]))
            touched_txns.add(key)
        elif key in txns:
            txn = txns[key]
            txns[key] = CardTransaction(id=key, card_id=card.id, description=txn.description, merchant=txn.merchant,
                                        issuer_category=fields.get("issuer_category", txn.issuer_category),
                                        source_type=fields.get("source_type", txn.source_type),
                                        transaction_date=txn.transaction_date, original_amount=fields.get("original_amount", txn.original_amount),
                                        kind=fields.get("kind", txn.kind), post_date=fields.get("post_date", txn.post_date))
            touched_txns.add(key)
        if op["dataset"] == "financial" and key in txns:
            rules = rules or CalculationRules.for_card(card)
            txns[key].calculation = calculate(card, txns[key], rules=rules)
    observed = [r for r in rewards.rows.values() if r.id not in matched]
    decisions = reconciliation._plan_matches(observed, txns.values(), Decimal(0), compare_rewards=False)
    connect_matching.supplement(decisions, txns.values(), financial_order,
                                [] if plan["counts"]["ambiguous"] or plan["counts"]["rejected"] else reward_orders,
                                rewards, financial_refs)
    tolerance = Decimal(str(current_app.config["PERKFOLIO_REWARD_TOLERANCE"]))
    confirmed = {}
    uncertain = set()
    for evidence, decision in decisions.items():
        if decision.transaction and (evidence.id in touched_rewards or decision.transaction.id in touched_txns):
            confirmed[decision.transaction.id] = evidence
            plan["matches"].append([evidence.id, decision.transaction.id, decision.method])
            issue = reconciliation._comparison_issue(evidence, decision.transaction, tolerance)
            if issue:
                plan["details"].append(dict(dataset="earnings", status="review", date=str(evidence.activity_date),
                    label=redact_airline_ticket(evidence.description), reason=issue[1], value=str(evidence.points), unit=card.product.program.unit))
        elif decision.issue and decision.issue[0] in {"ambiguous_match", "potential_match", "missing_transaction"} and (
                evidence.id in touched_rewards or any(c.transaction.id in touched_txns for c in decision.alternatives)):
            uncertain.update(c.transaction.id for c in decision.alternatives)
            plan["counts"]["unmatched_rewards" if decision.issue[0] == "missing_transaction" else "ambiguous_matches"] += 1
            plan["details"].append(dict(dataset="match", status="ambiguous", label=redact_airline_ticket(evidence.description),
                                        reason=decision.issue[1]))

    for t in txns.values():
        if t.kind not in {"purchase", "refund"} or (t.calculation and t.calculation.total == 0):
            continue
        status = purchase_status(t, plan["coverage"]["rewards"])
        if t.id in confirmed:
            status = "issuer_pending" if confirmed[t.id].posting_status == "pending" else "issuer_matched"
        elif t.id in uncertain:
            status = "ambiguous_identity"
        if t.id in touched_txns or status == "unexplained_purchase":
            plan["purchase_statuses"][status] += 1
        if status == "unexplained_purchase":
            plan["details"].append(dict(dataset="coverage", status="review", label=redact_airline_ticket(t.description), date=str(t.transaction_date),
                                        reason=LABELS[status]))
    plan["counts"]["equivalent_group_matches"] = sum(method == "equivalent_group" for _, _, method in plan["matches"])
    for key in financial_order:
        if key not in txns and key > 0:
            txn = ledger.get(key)
            if txn and txn.match:
                evidence = rewards.rows[txn.match.evidence_id]
                status = "issuer_pending" if evidence.posting_status == "pending" else "issuer_matched"
                plan["purchase_statuses"][status] += 1


def balance_summary(cards, plans):
    by_account = defaultdict(list)
    for plan in plans:
        by_account[plan["account_id"]].append(plan)
    summaries = {}
    for card in cards:
        account = reward_accounts.account_for_card(card)
        account_id = account.id
        if account_id in summaries:
            continue
        group = by_account[account_id]
        scopes = {}
        for scope in ("available", "pending"):
            latest = reward_accounts.latest_balance(account, scope=scope)
            value = latest.balance if latest else None
            as_of = latest.observed_on if latest else None
            incoming = [p["snapshot_evidence"] for p in group if p["snapshot_evidence"]
                        and p["snapshot_evidence"][scope + "_rewards"] is not None]
            stamp = max((utc_stamp(item["captured_at"]) for item in incoming), default=None)
            values = {Decimal(item[scope + "_rewards"]) for item in incoming if utc_stamp(item["captured_at"]) == stamp}
            instant = timestamp(stamp).replace(tzinfo=None) if stamp else None
            conflict = len(values) > 1 or bool(instant and any(
                [instant.isoformat(), scope] in p["balance_conflicts"] for p in group))
            after = value
            if stamp and not conflict:
                if not as_of or instant.date() > as_of or (instant.date() == as_of and latest and
                        not latest.day_end and (not latest.observed_at or instant >= latest.observed_at)):
                    after = next(iter(values))
            scopes[scope] = dict(current=value, incoming=next(iter(values)) if len(values) == 1 else None,
                                 projected=after, conflict=conflict)
        summaries[account_id] = dict(account_id=account_id, program=account.program.name, unit=account.program.unit,
                                     cards=[p["last_four"] for p in group], **scopes)
    return summaries


def program_projections(accounts):
    by_program = defaultdict(list)
    for account in accounts:
        by_program[account["program"]].append(account)
    totals = []
    for name, group in sorted(by_program.items()):
        if not any(a["available"]["incoming"] is not None or a["pending"]["incoming"] is not None for a in group):
            continue
        def amount(field):
            amounts = [a["available"][field] for a in group]
            return str(sum(amounts)) if None not in amounts else None
        totals.append(dict(program=name, unit=group[0]["unit"], current=amount("current"),
                           projected=amount("projected"), accounts=len(group)))
    return totals


def preview(batch, cards, mappings=None):
    data = batch.preview
    mappings = data["mappings"] if mappings is None else mappings
    resolved = resolve(data["source"]["cards"], cards, mappings)
    if any(not card for _, card, _, _ in resolved):
        return resolved, [], None
    plans = [plan_card(src, card, method) for src, card, method, _ in resolved]
    plan_balances(plans)
    summaries = balance_summary(cards, plans)
    plans[0]["program_balances"] = program_projections(summaries.values())
    for p in plans:
        p["balance_summary"] = summaries[p["account_id"]]
    return resolved, plans, digest([household_reset.generation(data["household_id"]), batch.id, batch.file_hash, data["digest"], plans])


def apply_card(card, batch, plan, actor_id, tolerance):
    account = reward_accounts.account_for_card(card, lock=True)
    rewards, transactions, cycles = {}, {}, set()
    financial_inserts = any(op["dataset"] == "financial" and op["status"] == "new" for op in plan["ops"])
    rules = CalculationRules.for_card(card) if financial_inserts else None
    occurrences = Counter()
    if financial_inserts:
        occurrences.update(dict(db.session.query(CardTransaction.fingerprint, db.func.max(CardTransaction.occurrence))
                                .filter_by(card_id=card.id).group_by(CardTransaction.fingerprint).all()))
    for op in plan["ops"]:
        key, f = op["target"], op["fields"]
        if op["dataset"] == "financial":
            if op["status"] == "new":
                posted = date.fromisoformat(f["post_date"]) if f["post_date"] else None
                amount = Decimal(f["original_amount"])
                fp = fingerprint("connect", card.id, f["transaction_date"], f["merchant"], str(amount), f["kind"])
                # Batch-local row IDs distinguish new occurrences. Ledger uniqueness uses a per-fingerprint count.
                txn = CardTransaction(card_id=card.id, batch_id=batch.id, source_row=-key,
                                      transaction_date=date.fromisoformat(f["transaction_date"]), post_date=posted,
                                      cycle_close=cycle_close(posted, card.closing_day) if posted else None,
                                      merchant=f["merchant"], description=f["description"], issuer_category=f["issuer_category"],
                                      kind=f["kind"], original_amount=amount, eligible_spend=-amount if f["kind"] == "purchase" else Decimal(0),
                                      fingerprint=fp, occurrence=occurrences[fp] + 1)
                occurrences[fp] += 1
                txn.calculation = calculate(card, txn, rules=rules)
                db.session.add(txn)
            else:
                txn = db.session.get(CardTransaction, key)
                for field, value in f.items():
                    setattr(txn, field, value)
                if "post_date" in f:
                    txn.cycle_close = cycle_close(txn.post_date, card.closing_day)
                    if txn.match:
                        txn.match.post_date_difference = (txn.match.evidence.activity_date - txn.post_date).days
                if f.keys() & {"issuer_category", "kind", "original_amount"}:
                    recalculate(card, txn, actor_id)
            transactions[key] = txn
            if txn.cycle_close:
                cycles.add(txn.cycle_close)
        elif op["status"] == "new":
            reward = ObservedReward(card_id=card.id, reward_account_id=account.id, entered_by=actor_id,
                                    source="connect_json", **f)
            db.session.add(reward)
            rewards[key] = reward
        else:
            reward = rewards.get(key) or db.session.get(ObservedReward, key)
            tracked = [field for field in f if field != "fingerprint"]
            if key > 0 and tracked:
                db.session.add(RewardEvidenceDecision(evidence_id=key, actor_id=actor_id,
                    before={k: str(getattr(reward, k)) for k in tracked},
                    after={k: str(f[k]) for k in tracked}, notes=f"Connect import #{batch.id}"))
            for field, value in f.items():
                setattr(reward, field, value)
    db.session.flush()
    for r, t, method in plan["matches"]:
        reward = rewards.get(r) or db.session.get(ObservedReward, r)
        txn = transactions.get(t) or db.session.get(CardTransaction, t)
        db.session.add(reconciliation._match_details(reward, txn, method))
    for item in plan["snapshots"]:
        when = timestamp(item["captured_at"])
        reward_accounts.record_balance(account, Decimal(item["value"]), when.date(), item["scope"], actor_id,
                                       observed_at=when, source="connect_json")
    if plan["ops"] or plan["matches"]:
        db.session.flush()
        reconciliation.reconcile_matches(card, tolerance, assign=False)
        if cycles:
            reconciliation.refresh_cycles(card, cycles)
    if plan["observations"] and (plan["coverage"]["rewards"]["verified"] or plan["counts"]["rewards"]):
        desired = {}
        for txn in reconciliation._transactions(card.id):
            if (txn.kind in {"purchase", "refund"} and txn.calculation.total != 0 and not txn.match
                    and purchase_status(txn, plan["coverage"]["rewards"]) == "unexplained_purchase"):
                desired[f"coverage:txn:{txn.id}"] = ("unexplained", f"{txn.transaction_date} · {redact_airline_ticket(txn.description)} · Awaiting issuer evidence."[:255])
        reconciliation._save_reviews(card.id, desired, "coverage:")
    # Unresolved import conflicts survive a later partial capture.
    existing_reviews = {r.reference: r for r in ReviewItem.query.filter(
        ReviewItem.card_id == card.id, ReviewItem.reference.startswith("connect:"))}
    for d in plan["details"]:
        if d["status"] == "ambiguous" and d["dataset"] != "match":
            ref = "connect:" + digest(d)[:54]
            if ref not in existing_reviews:
                item = ReviewItem(card_id=card.id, reference=ref)
                item.cause, item.detail, item.resolved_at = "import_conflict", (d["label"] + " · " + d["reason"])[:255], None
                db.session.add(item)
                existing_reviews[ref] = item
    refs = {k: rewards[v].id if v < 0 else v for k, v in plan["references"].items()}
    financial_refs = {k: transactions[v].id if v < 0 else v for k, v in plan["financial_references"].items()}
    return dict(components={str(rewards[k].id if k < 0 else k): v for k, v in plan["components"].items()},
                financial_references=financial_refs, observations=plan["observations"], coverage=plan["coverage"], summaries=plan["summaries"],
                snapshot=plan["snapshot_evidence"], references=refs)


def confirm(household_id, actor_id, batch_id, signature, acknowledge=False, *, tolerance=Decimal("0.01")):
    """Run in a fresh session transaction. All cards and the receipt commit together."""
    with db.session.begin():
        return _confirm(household_id, actor_id, batch_id, signature, acknowledge, tolerance)


def _confirm(household_id, actor_id, batch_id, signature, acknowledge, tolerance):
    batch = load_batch(household_id, actor_id, batch_id, lock=True)
    if batch.state == "confirmed":
        if batch.preview.get("signature") != signature:
            raise StalePreview("This confirmation does not match the confirmed preview.")
        return batch.preview["receipt"]
    # Match the CSV/rewards writers' card locks before reading their ledger state.
    cards = HouseholdCard.query.filter_by(household_id=household_id).order_by(HouseholdCard.id).with_for_update().all()
    if not db.session.get(HouseholdUser, (household_id, actor_id)):
        raise InputError("Household membership changed.")
    resolved, plans, current = preview(batch, cards)
    if not plans or current != signature:
        raise StalePreview("The import changed. Review the refreshed preview before confirming.")
    if any(p["warnings"] for p in plans) and not acknowledge:
        raise InputError("Acknowledge the potential coverage gaps to confirm.")
    data = batch.preview
    now = utcnow()
    receipt = dict(activity_generation=household_reset.generation(household_id), import_id=batch.id, imported_at=now.isoformat() + "Z", captured_at=data["source"]["captured_at"],
                   schema_version=data["source"]["version"], program_balances=plans[0]["program_balances"], cards=[])
    by_id = {c.id: c for c in cards}
    for index, plan in enumerate(plans):
        card = by_id[plan["card_id"]]
        target = batch if index == 0 else ImportBatch(uploaded_by=actor_id, filename=batch.filename,
                                                       file_hash=batch.file_hash, mapping_version=VERSION)
        target.card_id, target.state, target.confirmed_at = card.id, "confirmed", now
        counts = plan["counts"]
        target.row_count = counts["financial"] + counts["rewards"]
        target.imported_count, target.duplicate_count = counts["new"], counts["unchanged"]
        db.session.add(target)
        db.session.flush()
        evidence = apply_card(card, target, plan, actor_id, tolerance)
        target.preview = dict(card_evidence=evidence, import_id=batch.id)
        receipt["cards"].append(dict(card_id=card.id, local_id=resolved[index][0]["local_id"], product=card.product.name, last_four=card.last_four, attribution=plan["attribution"], counts=dict(counts),
                                     datasets=plan["accepted_datasets"], observations=plan["observations"],
                                     coverage=plan["coverage"], overlap=plan["overlap"], net_spending=plan["net_spending"],
                                     balances=json.loads(json.dumps(plan["balance_summary"], default=str)),
                                     purchase_statuses=dict(plan["purchase_statuses"]), warnings=plan["warnings"], matches=len(plan["matches"]),
                                     review=[d for d in plan["details"] if d["status"] in {"ambiguous", "rejected", "review"}]))
    batch.preview = dict(batch.preview, receipt=receipt, signature=signature)
    db.session.flush()
    return receipt

import { exceeds, sum, multiply } from "./decimal.js";
function count(values) {
  const counts = Object.create(null);
  for (const v of values) counts[v ?? "unknown"] = (counts[v ?? "unknown"] ?? 0) + 1;
  return counts;
}
export function validate(card) {
  const warnings = [],
    errors = [];
  const c = card.activity_capture,
    rows = c?.records ?? [],
    identity = card.card_identity;
  if (!identity.last_four) warnings.push("Card ending unavailable. Verify the selected session card.");
  if (!identity.product_name) warnings.push("Card product unavailable.");
  if (!identity.reward_unit) errors.push("Reward currency unavailable.");
  if (!c || c.completeness !== "complete_available_history")
    warnings.push("Available history is incomplete or unverified.");
  if (c?.end_marker && c?.more_available) warnings.push("Both Load more and the end marker are present.");
  if (c && !rows.length) warnings.push("No activity rows recognized. Check the supplied layout.");
  if (card.previous_activity_captures.length)
    warnings.push("Earlier activity snapshots retained in JSON. Totals use the current capture.");
  if (card.unresolved_enrichments.length)
    warnings.push("Unmatched or ambiguous detail retained for review.");
  for (const [label, summary] of [
    ["Earnings", card.earnings_summary],
    ["Redemptions", card.redemption_summary],
  ]) {
    if (!summary) continue;
    if (summary.categories.some((c) => c.rewards == null))
      warnings.push(label + " category value unavailable.");
    if (summary.total_rewards == null) warnings.push(label + " total unavailable.");
    else if (
      summary.categories.length &&
      exceeds(sum(summary.categories.map((r) => r.rewards)), summary.total_rewards)
    )
      warnings.push(label + " category sum differs from the reported total.");
  }
  const signatures = new Set();
  let similar = false;
  for (const [index, r] of rows.entries()) {
    const label = "Row " + (index + 1) + " · ";
    if (!r.transaction_date) warnings.push(label + "missing transaction date.");
    if (!r.description || r.activity_type === "unknown") warnings.push(label + "unrecognized activity.");
    if (!r.reward_unit || r.total_rewards == null)
      errors.push(label + "missing rewards value or currency.");
    else if (identity.reward_unit && r.reward_unit !== identity.reward_unit)
      errors.push(label + "reward currency differs from the card.");
    if (r.activity_type === "purchase") {
      if (r.amount == null) warnings.push(label + "purchase amount unavailable.");
      if (r.earn_rate == null) warnings.push(label + "earn rate unavailable.");
      if (
        r.amount != null &&
        r.earn_rate != null &&
        r.total_rewards != null &&
        exceeds(multiply(r.amount, r.earn_rate), r.total_rewards, "0.02")
      )
        warnings.push(label + "amount × earn rate differs by more than 0.02.");
    }
    if (r.detail) {
      if (r.activity_type === "purchase" && !r.detail.post_date)
        warnings.push(label + "detail post date unavailable.");
      if (r.detail.components.some((c) => c.rewards == null))
        warnings.push(label + "component value unavailable.");
      if (
        r.detail.components.length &&
        r.detail.total_rewards != null &&
        exceeds(sum(r.detail.components.map((c) => c.rewards)), r.detail.total_rewards, "0.02")
      )
        warnings.push(label + "reward component sum differs by more than 0.02.");
    }
    const signature = JSON.stringify([r.transaction_date, r.amount, r.total_rewards, r.earn_rate]);
    if (signatures.has(signature)) similar = true;
    signatures.add(signature);
  }
  if (similar) warnings.push("Similar financial rows retained as separate occurrences.");
  const purchases = rows.filter((r) => r.activity_type === "purchase");
  const totals = {};
  for (const unit of ["points", "miles"]) {
    const scoped = rows.filter((r) => r.reward_unit === unit);
    if (!scoped.length && identity.reward_unit !== unit) continue;
    const total = (types) =>
      sum(scoped.filter((r) => types.includes(r.activity_type)).map((r) => r.total_rewards));
    totals[unit] = {
      purchase_rewards: total(["purchase"]),
      internal_transfers: total(["internal_transfer"]),
      external_transfers: total(["partner_transfer"]),
      other_movements: total(["bonus", "adjustment", "refund", "redemption", "unknown"]),
      net_movement: sum(scoped.map((r) => r.total_rewards)),
    };
  }
  return {
    warnings,
    errors,
    record_count: rows.length,
    enriched_count: rows.filter((r) => r.detail).length,
    by_activity_type: count(rows.map((r) => r.activity_type)),
    by_activity_group: count(rows.map((r) => r.activity_group)),
    purchase_amount_usd: sum(purchases.map((r) => r.amount)),
    totals,
  };
}

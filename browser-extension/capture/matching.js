// Proposals only. Preserve both source datasets and never merge records here.
import patterns from "./merchant-aliases.json" with { type: "json" };

const aliases = patterns.map(([pattern, name]) => [new RegExp(pattern), name]);

export function merchant(value) {
  const raw = String(value ?? "").normalize("NFKC").toUpperCase();
  const ticket = raw.match(/^(UNITED|AMERICAN|SOUTHWEST)(?: AIR(?:LINES)?)?(?: TICKET)?\s*(?:[X•●*]{2,})\s*(\d{4})$/u);
  if (ticket) return ticket[1] + " TICKET " + ticket[2];
  const name = raw.replace(/['’]/g, "").replace(/\+/g, " PLUS ")
    .replace(/[^\p{L}\p{N}]+/gu, " ").trim()
    .replace(/^(?:SQ|TST|PAYPAL) (?=\S)/, "")
    .replace(/(?: (?:INC|LLC|INCORPORATED))+$/, "")
    .replace(/^(.{3,}) \1$/, "$1");
  return aliases.find(([pattern]) => pattern.test(name))?.[1] ?? name;
}
function purchaseKey(date, amount) {
  if (!date || !/^-?\d+(?:\.\d{1,2})?$/.test(amount ?? "")) return null;
  const [whole, fraction = ""] = amount.replace(/^-/, "").split(".");
  return date + "|" + BigInt(whole + fraction.padEnd(2, "0"));
}

export function proposeMatches(card) {
  const financial = (card.financial_capture?.records ?? []).filter(
    (record) => record.kind === "purchase",
  );
  const rewards = (card.activity_capture?.records ?? []).filter(
    (record) => record.activity_type === "purchase",
  );
  const financialByDateAmount = new Map();
  for (const record of financial) {
    const key = purchaseKey(record.transaction_date, record.original_amount);
    if (!key) continue;
    if (!financialByDateAmount.has(key)) financialByDateAmount.set(key, []);
    financialByDateAmount.get(key).push(record);
  }

  const rewardCandidates = new Map();
  const rewardsPerFinancialRecord = new Map();
  for (const reward of rewards) {
    const key = purchaseKey(reward.transaction_date, reward.amount);
    const possible = financialByDateAmount.get(key) ?? [];
    const name = merchant(reward.description);
    const exact = name
      ? possible.filter((record) => merchant(record.description) === name)
      : [];
    rewardCandidates.set(reward.record_id, { possible, exact });
    for (const record of exact) {
      const id = record.record_id;
      rewardsPerFinancialRecord.set(
        id,
        (rewardsPerFinancialRecord.get(id) ?? 0) + 1,
      );
    }
  }

  const matched = [];
  const potential = [];
  for (const reward of rewards) {
    const { possible, exact } = rewardCandidates.get(reward.record_id);
    if (
      exact.length === 1 &&
      rewardsPerFinancialRecord.get(exact[0].record_id) === 1
    ) {
      matched.push({
        reward_record_id: reward.record_id,
        financial_record_id: exact[0].record_id,
        method: "unique_date_amount_merchant",
      });
    } else if (possible.length) {
      potential.push({
        reward_record_id: reward.record_id,
        candidate_financial_record_ids: possible.map(
          (record) => record.record_id,
        ),
        reason: exact.length ? "ambiguous" : "merchant_not_confirmed",
      });
    }
  }
  const r = card.activity_capture?.records ?? [];
  const a = card.activity_capture,
    matchedT = new Set(matched.map((x) => x.financial_record_id)),
    matchedR = new Set(matched.map((x) => x.reward_record_id)),
    potentialR = new Set(potential.map((x) => x.reward_record_id));
  const potentialT = new Set(
    potential.flatMap((x) => x.candidate_financial_record_ids),
  );
  const outside = (x) =>
    !!(
      a?.oldest_date &&
      a?.newest_date &&
      (x.transaction_date < a.oldest_date || x.transaction_date > a.newest_date)
    );
  const remaining = financial.filter(
    (x) => !matchedT.has(x.record_id) && !potentialT.has(x.record_id),
  );
  const financial_purchase_status = {
    matched: financial.filter((x) => matchedT.has(x.record_id)).length,
    potential: financial.filter(
      (x) => !matchedT.has(x.record_id) && potentialT.has(x.record_id),
    ).length,
    outside_reward_dates: remaining.filter(outside).length,
    no_candidate_within_dates:
      a?.oldest_date && a?.newest_date
        ? remaining.filter((x) => !outside(x)).length
        : 0,
    coverage_unknown: a?.oldest_date && a?.newest_date ? 0 : remaining.length,
  };
  return {
    matched,
    potential,
    financial_purchase_status,
    unmatched_reward_record_ids: rewards
      .filter((x) => !matchedR.has(x.record_id) && !potentialR.has(x.record_id))
      .map((x) => x.record_id),
    financial_purchases_outside_reward_dates: financial.filter(
      (x) =>
        a?.oldest_date &&
        a?.newest_date &&
        (x.transaction_date < a.oldest_date ||
          x.transaction_date > a.newest_date),
    ).length,
    unmatched_financial_purchases: financial.filter(
      (x) => !matchedT.has(x.record_id),
    ).length,
    non_purchase_rewards: r.length - rewards.length,
  };
}

// Proposals only. Preserve both source datasets and never merge records here.
const canon = (s) =>
  String(s ?? "")
    .normalize("NFKC")
    .toUpperCase()
    .replace(/['’]/g, "")
    .replace(/\+/g, " PLUS ")
    .replace(/[^A-Z0-9 ]/g, " ")
    .replace(/\s+/g, " ")
    .trim();
const aliases = [
  [/^CHIPOTLE\b/, "CHIPOTLE"],
  [/^DOMINOS\b/, "DOMINOS"],
  [/^LOVES\b/, "LOVES"],
  [/^COOPERS HAWK\b/, "COOPERS HAWK"],
  [/^MCDONALDS\b/, "MCDONALDS"],
  [/^WENDYS\b/, "WENDYS"],
  [/^SHELL\b/, "SHELL"],
  [/^DISNEY PLUS\b/, "DISNEY PLUS"],
  [/^LYFT\b/, "LYFT"],
  [/^COMCAST\b|^XFINITY\b/, "COMCAST"],
  [/^DUNKIN\b/, "DUNKIN"],
  [/^TACO BELL\b/, "TACO BELL"],
  [/^CULVERS\b/, "CULVERS"],
  [/^SPEEDWAY\b/, "SPEEDWAY"],
  [/^SUNOCO\b/, "SUNOCO"],
  [/^(?:\d+ )?GREAT CLIPS\b/, "GREAT CLIPS"],
  [/^EXXON\b/, "EXXON"],
  [/^UNITED (?:TICKET|AIRLINES)\b/, "UNITED AIRLINES"],
  [/^AMERICAN (?:TICKET|AIRLINES|AIR(?:[0-9]+)?)\b/, "AMERICAN AIRLINES"],
  [/^CASEYS\b/, "CASEYS"],
  [/^UBER EATS\b/, "UBER EATS"],
  [/^LAZY DOG RESTAURANT\b/, "LAZY DOG RESTAURANT"],
  [/^ANSWERS IN GENESIS\b/, "ANSWERS IN GENESIS"],
  [/^(?:TST )?BANDANAS MARYLAND\b/, "BANDANAS MARYLAND"],
  [/^(?:TST )?NAYA MONTVALE NORT\b/, "NAYA MONTVALE NORT"],
  [/^(?:SQ )?PARKER SHAVED ICE\b/, "PARKER SHAVED ICE"],
  [/^(?:SQ )?LEVY(?: AT| NORTHWESTERN|$| )/, "LEVY"],
  [/^(?:\d+ )?HILL COUNTRY\b/, "HILL COUNTRY"],
  [/^ELIS CHEESECK B(?:\d+)?(?: |$)/, "ELIS CHEESECK B"],
];
const merchant = (s) => {
  const n = canon(s);
  return aliases.find(([re]) => re.test(n))?.[1] ?? n;
};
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

// Only masked identity and user-entered labels persist across capture sessions.
import { compatible } from "./session.js";
export function automaticTarget(cards, observed) {
  if (observed.ambiguous) return null;
  if (!/^\d{4}$/.test(observed.last_four ?? "")) return null;
  if (!observed.reward_program || !observed.reward_unit) {
    const matches = cards.filter(
      (c) =>
        c.card_identity.issuer === observed.issuer &&
        c.card_identity.last_four === observed.last_four &&
        compatible(c.card_identity, observed),
    );
    return matches.length === 1 ? matches[0].card_id : null;
  }
  // An existing card with the same ending and program but conflicting product
  // requires review, as does a compatible card with missing identity.
  const possible = cards.filter((c) => {
    const x = c.card_identity;
    return (
      x.last_four === observed.last_four &&
      (!x.reward_program || x.reward_program === observed.reward_program)
    );
  });
  if (!possible.length) {
    // An unbound inventory entry is never auto-assigned by product alone.
    if (
      cards.some(
        (c) =>
          !c.card_identity.last_four && compatible(c.card_identity, observed),
      )
    )
      return null;
    return "new";
  }
  if (possible.length !== 1) return null;
  const c = possible[0];
  return c.card_identity.last_four === observed.last_four &&
    c.card_identity.reward_program === observed.reward_program &&
    compatible(c.card_identity, observed)
    ? c.card_id
    : null;
}
export function combineCards(session, registry) {
  const entries = new Map(registry.map((c) => [c.card_id, c]));
  for (const c of session.cards)
    entries.set(c.card_id, { ...entries.get(c.card_id), ...c });
  return [...entries.values()];
}
export function remember(registry, session) {
  const entries = new Map(registry.map((c) => [c.card_id, c]));
  for (const c of session.cards) {
    const x = c.card_identity;
    if (
      !/^\d{4}$/.test(x.last_four ?? "") ||
      !x.reward_program ||
      !x.reward_unit
    )
      continue;
    const prior = entries.get(c.card_id) ?? {};
    const history = { ...prior.history };
    for (const key of [
      "account_snapshot",
      "earnings_summary",
      "redemption_summary",
      "activity_capture",
      "financial_capture",
    ]) {
      const d = c[key];
      if (!d?.captured_at) continue;
      history[key] = {
        captured_at: d.captured_at,
        ...(["activity_capture", "financial_capture"].includes(key)
          ? {
              record_count: d.record_count,
              completeness: d.completeness,
              oldest_date: d.oldest_date,
              newest_date: d.newest_date,
            }
          : {}),
      };
    }
    entries.set(c.card_id, {
      ...prior,
      card_id: c.card_id,
      card_identity: { ...x },
      nickname: prior.nickname ?? "",
      history,
    });
  }
  return [...entries.values()];
}

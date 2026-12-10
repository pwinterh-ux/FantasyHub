import {proposeMatches} from "../capture/matching.js";
import { validate } from "../core/validate.js";
export function report(session, cardId) {
  const { confirmed_card_id, live_card_by_tab, ...publicSession } = session;
  const cards = session.cards.filter((c) => !cardId || c.card_id === cardId);
  return { ...publicSession, cards: cards.map((card) => ({ ...card, ...(card.financial_capture ? { proposed_matches: proposeMatches(card) } : {}), validation: validate(card) })) };
}
// Allowlisted counts only. Never copy strings, IDs, row text, dates or values from a capture.
export function diagnostic(session) {
  return {
    extension_version: session.extension_version,
    schema_version: session.schema_version,
    cards: session.cards.map((c) => {
      const v = validate(c);
      return {
        program: c.card_identity.reward_program,
        records: v.record_count,
        enriched: v.enriched_count,
        unresolved: c.unresolved_enrichments.length,
        completeness: c.activity_capture?.completeness ?? null,
        warnings: v.warnings.length,
        errors: v.errors.length,
        by_activity_type: v.by_activity_type,
      };
    }),
  };
}
const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
export function rewardsText(card) {
  const rows = card?.activity_capture?.records ?? [];
  if (!rows.length || rows.length > 100)
    throw Error("Perkfolio text requires 1–100 rows on one card. Use JSON for this capture.");
  const output = [];
  let lastGroup;
  for (const [i, r] of rows.entries()) {
    const problem = () => {
      throw Error(
        "Row " + (i + 1) + " cannot be represented safely by the Perkfolio clipboard parser. Use JSON.",
      );
    };
    const valid = (s, scale) => new RegExp("^[+-]?\\d{1,11}(?:\\.\\d{1," + scale + "})?$").test(s);
    const purchase = ["purchase", "refund"].includes(r.activity_type);
    if (
      !r.transaction_date ||
      !r.description ||
      r.description.length > 255 ||
      !r.reward_unit ||
      !valid(r.total_rewards, 2) ||
      !(r.reward_unit === card.card_identity.reward_unit) ||
      Number(r.transaction_date.slice(0, 4)) < 1900 ||
      (purchase && !valid(r.amount, 2)) ||
      (!purchase && (r.amount != null || r.earn_rate != null)) ||
      (r.earn_rate != null && (!valid(r.earn_rate, 4) || Number(r.earn_rate) > 100)) ||
      (["refund", "redemption", "partner_transfer"].includes(r.activity_type) &&
        Number(r.total_rewards) > 0) ||
      (r.activity_type === "purchase" && Number(r.total_rewards) < 0)
    )
      problem();
    if (r.activity_group !== lastGroup) {
      if (r.activity_group)
        output.push(
          /^current (and|&) pending activity$/i.test(r.activity_group)
            ? "Current & pending activity"
            : "Posted activity",
        );
      else if (lastGroup) problem();
      lastGroup = r.activity_group;
    }
    const [y, m, d] = r.transaction_date.split("-");
    output.push(r.description, months[Number(m) - 1] + " " + Number(d) + ", " + y);
    const label =
      {
        internal_transfer: "Transfer",
        partner_transfer: "Transfer",
        bonus: "Bonus",
        unknown: "Other activity",
      }[r.activity_type] ?? r.activity_type;
    output.push(label);
    if (r.earn_rate != null) output.push(r.earn_rate + "x earn");
    output.push(r.total_rewards + " " + (r.reward_unit === "points" ? "pts" : "miles"));
    if (r.amount != null) output.push("$" + r.amount);
  }
  const text = output.join("\n");
  if (text.length > 32000)
    throw Error("This capture exceeds Perkfolio’s 32,000-character paste limit. Use JSON.");
  return text;
}

import { exceeds } from "../core/decimal.js";

const id = () => crypto.randomUUID();
const now = () => new Date().toISOString();
export function newSession() {
  return {
    schema_version: "1.1",
    extension_version: "0.1.11",
    issuer: "chase",
    capture_session_id: id(),
    captured_at: now(),
    confirmed_card_id: null,
    cards: [],
  };
}
function productKey(s){return s.normalize('NFKC').toLowerCase().replace(/(?:®|™|℠)/g,'').replace(/unitedsm\s+explorer/,'united explorer').replace(/^chase\s+/,'').replace(/\s+(?:credit )?card$/,'').trim();}
export function compatible(existing, observed) {
  return (
    !observed.ambiguous &&
    ["issuer", "last_four", "reward_program", "reward_unit", "product_name"].every(
      (k) => !existing[k] || !observed[k] || (k==='product_name'?productKey(existing[k])===productKey(observed[k]):existing[k].toLowerCase() === observed[k].toLowerCase()),
    )
  );
}
export function createCard(identity) {
  const { ambiguous, ...card_identity } = identity;
  return {
    card_id: id(),
    card_identity,
    account_snapshot: null,
    earnings_summary: null,
    redemption_summary: null,
    activity_capture: null,
    previous_activity_captures: [],
    unresolved_enrichments: [],
  };
}
function rowKey(record) {
  const { detail, record_id, ...fields } = record;
  return JSON.stringify(fields);
}
function groupByKey(records) {
  const index = new Map();
  for (const record of records) {
    const key = rowKey(record);
    if (!index.has(key)) index.set(key, []);
    index.get(key).push(record);
  }
  return index;
}
function replaceActivity(card, dataset, meta) {
  const old = card.activity_capture;
  // A preview or incomplete recapture must not replace a complete list.
  if (old && (dataset.completeness === "preview_only" && old.completeness !== "preview_only" ||
      old.completeness === "complete_available_history" && dataset.completeness !== "complete_available_history")) {
    card.previous_activity_captures.push({...dataset, ...meta, records: dataset.records.map(r => ({...r, record_id:id(), detail:null}))});
    return;
  }
  const prior = groupByKey(old?.records ?? []);
  const next = groupByKey(dataset.records);
  const same =
    old &&
    old.records.length === dataset.records.length &&
    old.records.every((r, i) => rowKey(r) === rowKey(dataset.records[i]));
  // Preserve identical captures positionally. Across changed lists, carry detail only on a unique exact row.
  const records = dataset.records.map((r, i) => {
    const key = rowKey(r),
      candidates = prior.get(key);
    const original = same
      ? old.records[i]
      : candidates?.length === 1 && next.get(key).length === 1
        ? candidates[0]
        : null;
    return { ...r, record_id: original?.record_id ?? id(), detail: original?.detail ?? null };
  });
  if (
    old &&
    !same &&
    [...prior].some(
      ([key, rs]) =>
        (next.get(key)?.length ?? 0) < rs.length ||
        (rs.some((r) => r.detail) && (rs.length !== 1 || next.get(key)?.length !== 1)),
    )
  ) {
    card.previous_activity_captures.push(old);
  }
  card.activity_capture = { ...dataset, ...meta, records };
}
function matches(row, detail) {
  if (
    row.activity_type !== "unknown" &&
    detail.activity_type !== "unknown" &&
    row.activity_type !== detail.activity_type
  )
    return false;
  const keys = ["description", "transaction_date", "reward_unit", "total_rewards", "amount", "earn_rate"];
  const shared = keys.filter((k) => row[k] != null && detail[k] != null);
  if (
    !shared.includes("description") ||
    !shared.includes("transaction_date") ||
    !shared.includes("total_rewards")
  )
    return false;
  return shared.every((k) =>
    ["total_rewards", "amount", "earn_rate"].includes(k)
      ? !exceeds(row[k], detail[k])
      : String(row[k]).toLowerCase() === String(detail[k]).toLowerCase(),
  );
}
function sameDetail(a, b) {
  return a && Object.keys(b).every((k) => JSON.stringify(a[k]) === JSON.stringify(b[k]));
}
function enrich(card, detail, meta) {
  const rows = (card.activity_capture?.records ?? []).filter((r) => matches(r, detail));
  const priorAmbiguity = card.previous_activity_captures.some(
    snapshot => snapshot.records.filter(row => matches(row, detail)).length > 1
  );
  if (!priorAmbiguity && rows.length === 1 && (!rows[0].detail || sameDetail(rows[0].detail, detail))) {
    rows[0].detail = { ...detail, ...meta };
    card.unresolved_enrichments = card.unresolved_enrichments.filter(
      (item) => !sameDetail(item.detail, detail),
    );
    return;
  }
  if (!card.unresolved_enrichments.some((d) => sameDetail(d.detail, detail))) {
    card.unresolved_enrichments.push({
      detail: { ...detail, ...meta },
      reason: rows.length ? "ambiguous_or_conflicting_match" : "no_confident_match",
    });
  }
}
// Return a new session only when the whole batch succeeds, including all card choices.
export function capture(session, preview, targets) {
  if (!preview.inputs.length || targets.length !== preview.inputs.length)
    throw Error("Preview a supported dataset and confirm each card.");
  const result = structuredClone(session);
  const meta = {
    captured_at: now(),
    page_type: preview.page_type,
    capture_source: preview.source,
    parser_version: preview.parser_version,
  };
  const touched = new Set();
  for (const [i, input] of preview.inputs.entries()) {
    const choice = targets[i];
    if (!choice || input.identity.ambiguous) throw Error("Supply one unambiguous card section at a time.");
    const card =
      choice === "new" ? createCard(input.identity) : result.cards.find((c) => c.card_id === choice);
    if (!card || !compatible(card.card_identity, input.identity) || touched.has(card.card_id))
      throw Error("Confirm a distinct, compatible card for each dataset.");
    if (choice === "new") result.cards.push(card);
    touched.add(card.card_id);
    for (const key of Object.keys(card.card_identity)) card.card_identity[key] ??= input.identity[key];
    for (const [name, data] of Object.entries(input.datasets)) {
      if (name === "financial_capture") {
        const old=card.financial_capture;
        if(old && old.completeness==='complete_displayed_selection' && data.completeness!=='complete_displayed_selection') throw Error('A partial financial capture cannot replace the complete capture. Load all records first.');
        const same=old && JSON.stringify(old.records.map(({record_id,...r})=>r))===JSON.stringify(data.records);
        card.financial_capture={...data,...meta,records:data.records.map((r,i)=>({...r,record_id:same?old.records[i].record_id:id()}))};
      } else if (name === "activity_capture") replaceActivity(card, data, meta);
      else if (name === "detail") enrich(card, data, meta);
      else {
        const old=card[name];
        // Preserve known values when a subsequent read omits them; preserve
        // the old summary in full if it has a total and the new one does not.
        if(old && name!=='account_snapshot' && old.total_rewards!=null && data.total_rewards==null) continue;
        if(old && name==='account_snapshot' && (data.available_rewards==null || data.pending_rewards==null)) {
          // A partial new snapshot cannot make an older value look freshly observed.
          if(old.available_rewards!=null && old.pending_rewards!=null)continue;
        }
        card[name] = { ...data, ...meta };
      }
    }
    result.confirmed_card_id = card.card_id;
  }
  result.extension_version = "0.1.11";
  result.schema_version = "1.1";
  result.captured_at = meta.captured_at;
  return result;
}

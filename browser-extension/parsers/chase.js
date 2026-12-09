import { field, lines, inertContent } from "../capture/input.js";
import { amount, date, decimal, kind, numeric, program, rate, rewards } from "./values.js";

const group = /^(?:current (?:&|and) pending activity|posted activity)$/i;
const end = /^you['’]ve reached the end of your transaction details[.!]?$/i;
const more = /^(?:see more transactions|load more(?: transactions)?|show more transactions)$/i;
const recent = /^recent (?:points|miles|rewards) activity$/i;
const full = /^(?:all transactions|transaction details)$/i;
const cardEnding = /(?:ending (?:in |with )?|last four(?: digits)?[: ]+|[•*x]{2,}\s*)(\d{4})\b/i;
const knownCard =
  /^(?:Chase )?(?:Ink Business Preferred|Sapphire Preferred|United(?:℠|®)? Explorer)(?:®|℠)?(?: Credit Card| Card)?$/i;
const rowSelector = 'li,[role="listitem"],tbody tr,[role="row"]';
const titleSelector = 'h1,h2,h3,h4,[role="heading"]';
const first = (data, fn) => data.map(fn).find((v) => v != null) ?? null;
const quantity = (s) => rewards(s)?.value ?? decimal(s);
const has = (data, pattern) => data.some((s) => pattern.test(s));

function identity(data) {
  const units = new Set();
  for (const s of data) {
    const r = rewards(s);
    if (r) units.add(r.unit);
    if (/^(?:available|pending|recent) miles\b|^united mileageplus$|^united(?:®|℠)? explorer/i.test(s))
      units.add("miles");
    if (/^(?:available|pending|recent) points\b|^(?:chase )?ultimate rewards$/i.test(s))
      units.add("points");
  }
  const ends = new Set(
    data
      .filter((s) => !/^(?:to|from|destination|source)\b/i.test(s) && !/\bTICKET\b/i.test(s))
      .map((s) => cardEnding.exec(s)?.[1])
      .filter(Boolean),
  );
  const explicit = field(data, "card last four", "last four digits");
  if (/^\d{4}$/.test(explicit)) ends.add(explicit);
  const unit = units.size === 1 ? [...units][0] : null;
  return {
    issuer: "chase",
    product_name:
      field(data, "card product", "card product name") ?? data.find((s) => knownCard.test(s)) ?? null,
    last_four: ends.size === 1 ? [...ends][0] : null,
    reward_unit: unit,
    reward_program: program(unit),
    ambiguous: ends.size > 1 || units.size > 1,
  };
}
function snapshot(data) {
  const available = field(data, "available points", "available miles", "available rewards");
  const pending = field(data, "pending points", "pending miles", "pending rewards");
  return available || pending
    ? {
        available_rewards: quantity(available),
        pending_rewards: quantity(pending),
        balance_scope: "issuer_reported",
      }
    : null;
}
function entries(section, headings) {
  if (!section) return [];
  const pairs = [];
  for (const dt of section.querySelectorAll("dt,tbody tr")) {
    const row =
      dt.tagName === "DT" ? [lines(dt).join(" "), ...lines(dt.nextElementSibling ?? dt)] : lines(dt);
    if (headings.test(row[0]) || !row[0] || row.length < 2) continue;
    const valueIndex = row.map((s, i) => i > 0 && quantity(s) != null).lastIndexOf(true);
    pairs.push({
      label: row[0],
      description:
        row
          .slice(1)
          .filter((_, i) => i + 1 !== valueIndex)
          .join(" ") || null,
      rewards: valueIndex >= 0 ? quantity(row[valueIndex]) : null,
    });
  }
  return pairs;
}
function summary(root, name) {
  const heading = [...root.querySelectorAll(titleSelector)].find(
    (el) => lines(el).join(" ").toLowerCase() === "your " + name,
  );
  if (!heading) return null;
  // Stop at the next peer heading even when both datasets share a container.
  const scope = document.createDocumentFragment();
  for (let el = heading.nextElementSibling; el && !el.matches(titleSelector); el = el.nextElementSibling)
    scope.append(el.cloneNode(true));
  const data = lines(scope);
  const total = field(data, "total " + name, "total");
  const period =
    field(data, "reporting period") ??
    data.find((s) => /^(since|year to date|this year)\b/i.test(s)) ??
    null;
  return {
    period_label: period,
    period_start_date: date(period?.replace(/^since /i, "")),
    total_rewards: total ? quantity(total) : quantity(data[0]),
    categories: entries(scope, /^(?:total\b|reporting period)/i),
  };
}
function row(original, grouping) {
  const data = original.flatMap(expandLine);
  const findLabel =
    field(data, "type", "transaction type", "activity type") ??
    data.find(
      (s) =>
        /^(purchase|refund|return|redemption|adjustment|bonus|welcome bonus|promotion)$/i.test(s) &&
        s !== data[0],
    ) ??
    null;
  const reward = first(data, rewards);
  const dollars = first(data, amount);
  const description =
    field(data, "merchant", "activity description") ??
    data.find((s) => !date(s) && !rate(s) && !rewards(s) && amount(s) == null) ??
    null;
  return {
    description,
    transaction_date: first(data, date),
    amount: dollars,
    total_rewards: reward?.value ?? null,
    reward_unit: reward?.unit ?? null,
    earn_rate: first(data, rate),
    activity_group: grouping,
    activity_type_label: findLabel,
    activity_type: kind(description, findLabel, dollars, reward?.value),
    issuer_text: original.join("\n"),
  };
}
// Chase clipboard summaries may concatenate the date and multiplier, or put all fields on one line.
const inlineDate = /\b([a-z]{3,9} \d{1,2}, *\d{4})/i;
const inlineValue = new RegExp(
  "^(?:" +
    numeric +
    "\\s*[x×]\\s*earn|" +
    numeric +
    "\\s*(?:points?|pts?|miles?)|[+−-]?\\$" +
    numeric +
    ")",
  "i",
);
function expandLine(line) {
  const match = inlineDate.exec(line);
  const parts = [];
  let rest = line;
  if (match && date(match[1])) {
    const name = line.slice(0, match.index).replace(/[ ,;|•]+$/, "");
    if (name) parts.push(name);
    parts.push(match[1]);
    rest = line.slice(match.index + match[0].length);
  }
  while (rest) {
    rest = rest.replace(/^[ ,;|•]+/, "");
    if (!rest) break;
    const value = inlineValue.exec(rest);
    if (!value) {
      parts.push(rest);
      break;
    }
    parts.push(value[0]);
    rest = rest.slice(value[0].length);
  }
  return parts;
}
function textRecords(data) {
  let grouping = null,
    parts = [];
  const records = [];
  function flush() {
    if (parts.length) records.push(row(parts, grouping));
    parts = [];
  }
  for (const [i, s] of data.entries()) {
    if (group.test(s)) {
      flush();
      grouping = s;
      continue;
    }
    if (/^show more transaction details$/i.test(s)) {
      flush();
      continue;
    }
    if (end.test(s) || more.test(s)) {
      flush();
      continue;
    }
    if (full.test(s) || recent.test(s) || /^(?:filter by|all activity|sort|rewards activity)$/i.test(s))
      continue;
    if (!grouping && !parts.length && !date(data[i + 1])) continue;
    if (
      parts.length &&
      !date(s) &&
      !rewards(s) &&
      amount(s) == null &&
      rate(s) == null &&
      (date(data[i + 1]) || parts.some((line) => rewards(line)))
    )
      flush();
    parts.push(s);
  }
  flush();
  return records;
}
function activity(root, data, preview, plain) {
  let grouping = null;
  const records = [];
  const elements = root.querySelectorAll(titleSelector + "," + rowSelector + ",p,div,span");
  for (const el of elements) {
    if (el.parentElement?.closest(rowSelector)) continue;
    if (el.matches(rowSelector)) {
      const cells = lines(el);
      if (cells.length) records.push(row(cells, grouping));
    } else if (el.childElementCount === 0 || el.matches(titleSelector)) {
      const label = el.textContent.trim();
      if (group.test(label)) grouping = label;
    }
  }
  if (plain) records.push(...textRecords(data));
  const displayed = field(data, "filter by", "activity filter");
  const filter =
    displayed &&
    !group.test(displayed) &&
    !full.test(displayed) &&
    !/^(?:sort|see more transactions)$/i.test(displayed)
      ? displayed
      : has(data, /^all activity$/i)
        ? "All activity"
        : null;
  const ended = has(data, end),
    loadMore = has(data, more);
  const filtered = filter && !/^all activity$/i.test(filter);
  const completeness = preview
    ? "preview_only"
    : filtered
      ? "filtered_history"
      : loadMore
        ? "more_records_available"
        : ended &&
            filter &&
            !filtered &&
            (records.length || has(data, /^(?:no transactions|no activity)(?: found)?[.!]?$/i))
          ? "complete_available_history"
          : "completeness_unknown";
  const dates = records
    .map((r) => r.transaction_date)
    .filter(Boolean)
    .sort();
  return {
    completeness,
    activity_filter: filter,
    end_marker: ended,
    more_available: loadMore ? true : ended ? false : null,
    oldest_date: dates[0] ?? null,
    newest_date: dates.at(-1) ?? null,
    record_count: records.length,
    records,
  };
}
function details(root, data) {
  const type = field(data, "transaction type", "type");
  const issuer = field(data, "description", "issuer description");
  const description =
    field(data, "merchant", "activity description", "merchant or activity") ??
    data.find(
      (s, i) =>
        i > 0 &&
        full.test(data[i - 1]) &&
        !/^(?:transaction|total|post|type|earn|merchant|order|description)\b/i.test(s),
    ) ??
    issuer;
  const total = rewards(field(data, "total rewards", "total points", "total miles"));
  const dollars = amount(field(data, "total purchase amount", "purchase amount", "amount"));
  const componentHeading = [...root.querySelectorAll(titleSelector)].find((el) =>
    /^(?:reward components|rewards breakdown|earnings breakdown)$/i.test(el.textContent.trim()),
  );
  const ending = (s) => cardEnding.exec(s)?.[1] ?? (/^\d{4}$/.test(s) ? s : null);
  const source = ending(field(data, "source card", "from card", "from account"));
  const destination = ending(field(data, "destination card", "to card", "to account"));
  const activityType = kind(description, type, dollars, total?.value);
  return {
    description,
    issuer_description: issuer ?? description,
    transaction_type: type,
    activity_type: activityType,
    transaction_date: date(field(data, "transaction date")),
    post_date: date(field(data, "post date")),
    amount: dollars,
    total_rewards: total?.value ?? null,
    reward_unit: total?.unit ?? null,
    earn_rate: rate(field(data, "earn rate")),
    components: entries(componentHeading?.nextElementSibling, /^total\b/i),
    order_reference: field(data, "order number", "order reference"),
    issuer_status: field(data, "status", "issuer status"),
    source_last_four: source,
    destination_last_four: destination,
    transfer_direction:
      activityType === "internal_transfer" && total
        ? total.value.startsWith("-")
          ? "outgoing"
          : /^[+]?0(?:\.0+)?$/.test(total.value)
            ? null
            : "incoming"
        : null,
    partner_program:
      /\bunited mileageplus\b/i.test(issuer ?? "") && activityType === "partner_transfer"
        ? "united_mileageplus"
        : null,
  };
}
const balanceLabel = /^(available|pending) (?:points|miles|rewards)[:]?$/i;
export function parse(input, source = "supplied") {
  const plain = !/<[a-z][^>]*>/i.test(input);
  const root = inertContent(plain ? input.replaceAll("&", "&amp;").replaceAll("<", "&lt;") : input);
  const modal = root.querySelector('dialog,[role="dialog"]');
  const visible = lines(modal ?? root, { keepBoundaries: plain });
  const data = plain ? visible.flatMap(expandLine) : visible;
  const headings = [...(modal ?? root).querySelectorAll(titleSelector)].map((el) => lines(el).join(" "));
  const titles = headings.length ? headings : data;
  const base = { page_type: "unsupported", source, parser_version: "0.1.0", inputs: [] };
  let datasets = {},
    card = identity(data);
  if (
    (modal && has(data, /transaction details/i)) ||
    (has(titles, full) && field(data, "transaction date") && field(data, "total rewards"))
  ) {
    base.page_type = "transaction_detail";
    datasets.detail = details(modal ?? root, data);
    // Counterparty cards in a transfer are never the attribution context.
    card = identity(
      data.filter(
        (s, i) =>
          !/^(?:source|destination|from|to) (?:card|account)/i.test(data[i - 1] ?? "") &&
          !/^(?:source|destination|from|to) (?:card|account)/i.test(s),
      ),
    );
  } else if (has(titles, /^(rewards activity|your earnings|your redemptions)$/i) || has(titles, recent)) {
    base.page_type = "rewards_summary";
    datasets.earnings_summary = summary(root, "earnings");
    datasets.redemption_summary = summary(root, "redemptions");
    datasets.account_snapshot = snapshot(data);
    if (has(data, recent) || root.querySelector(rowSelector))
      datasets.activity_capture = activity(root, data, true, plain);
  } else if (
    has(titles, full) ||
    has(data, group) ||
    ((plain || root.querySelector(rowSelector)) &&
      data.some((s, i) => date(s) && i > 0) &&
      data.some((s) => rewards(s)))
  ) {
    base.page_type = "transaction_list";
    datasets.activity_capture = activity(root, data, false, plain);
    if (!has(titles, full)) datasets.activity_capture.completeness = "completeness_unknown";
  } else if (has(data, balanceLabel)) {
    base.page_type = "rewards_home";
    const scopes = [...root.querySelectorAll('article,section,[role="region"],li')].filter((el) =>
      has(lines(el), balanceLabel),
    );
    const leaves = scopes.filter((el) => !scopes.some((child) => child !== el && el.contains(child)));
    // Only split where each region carries its own card context. Never assign a page total to every card.
    const independent =
      leaves.length > 1 &&
      leaves.every((el) => {
        const candidate = identity(lines(el));
        return candidate.last_four || candidate.product_name;
      });
    if (independent) {
      for (const el of leaves) {
        const fields = lines(el);
        base.inputs.push({ identity: identity(fields), datasets: { account_snapshot: snapshot(fields) } });
      }
      return base;
    }
    const balances = data.filter((s) => balanceLabel.test(s)).map((s) => s.toLowerCase());
    if (new Set(balances).size < balances.length) card.ambiguous = true;
    datasets.account_snapshot = snapshot(data);
  }
  datasets = Object.fromEntries(Object.entries(datasets).filter(([, v]) => v != null));
  if (Object.keys(datasets).length) base.inputs.push({ identity: card, datasets });
  return base;
}

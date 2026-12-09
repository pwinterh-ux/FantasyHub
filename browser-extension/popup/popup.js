import { acquire, enabledSources, fixtures } from "../capture/adapters.js";
import { activeRewards, unsupported } from "../capture/live.js";
import { parse, identity } from "../parsers/chase.js";
import { capture, compatible, newSession } from "../capture/session.js";
import { validate } from "../core/validate.js";
import { diagnostic, report, rewardsText } from "../export/formats.js";

const $ = (id) => document.getElementById(id);
const names = {
  card_identity: "Card identity",
  rewards_home: "Rewards homepage",
  rewards_summary: "Rewards Activity summary",
  transaction_list: "All transactions",
  transaction_detail: "Transaction details",
  unsupported: "Unrecognized content",
  account_snapshot: "Account snapshot",
  earnings_summary: "Earnings summary",
  redemption_summary: "Redemption summary",
  activity_capture: "Rewards activity",
  detail: "Transaction detail",
};
const displayNames = {
  ultimate_rewards: "Chase Ultimate Rewards",
  united_mileageplus: "United MileagePlus",
  complete_available_history: "Complete available history",
  more_records_available: "More records available",
  preview_only: "Preview only",
  filtered_history: "Filtered history",
  completeness_unknown: "Completeness unknown",
  purchase_rewards: "Purchase rewards",
  internal_transfers: "Internal transfers",
  external_transfers: "Partner transfers",
  other_movements: "Other rewards movements",
  net_movement: "Net rewards movement",
};
const pretty = (s) => displayNames[s] ?? (s ?? "unknown").replaceAll("_", " ");
const node = (tag, text, cls) => {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (cls) el.className = cls;
  return el;
};
let session,
  preview,
  liveContext,
  liveDraft,
  revision = 0;
function message(text, error = false) {
  $("status").textContent = text;
  $("status").dataset.error = error;
}
function action(id, event, fn) {
  $(id).addEventListener(event, async () => {
    try {
      await fn();
    } catch (e) {
      message(e.message, true);
    }
  });
}
async function change(fn) {
  // Coordinates concurrent popup/tab writers, including quota errors and stale card choices.
  await navigator.locks.request("perkfolio-session", async () => {
    const { session: current } = await chrome.storage.session.get("session");
    const updated = await fn(current ?? newSession());
    await chrome.storage.session.set({ session: updated });
    session = updated;
  });
  render();
}
function label(card) {
  const c = card.card_identity;
  return (
    (c.product_name ?? "Unnamed card") +
    " · " +
    (c.last_four ? "••" + c.last_four : "ending unknown") +
    " · " +
    card.card_id.slice(0, 8)
  );
}
function datasets(c) {
  return ["account_snapshot", "earnings_summary", "redemption_summary", "activity_capture"]
    .filter((k) => c[k])
    .map((k) => names[k]);
}
function cardChoice(input, i) {
  const box = node("article", null, "card"),
    id = input.identity;
  box.append(
    node("h3", (id.product_name ?? "Unidentified product") + (id.last_four ? " · ••" + id.last_four : "")),
    node("p", pretty(id.reward_program) + " · " + pretty(id.reward_unit), "muted"),
  );
  Object.keys(input.datasets).forEach((k) => box.append(node("span", names[k], "pill")));
  const select = node("select");
  select.id = "target" + i;
  select.add(new Option("Choose a card…", ""));
  const candidates = session.cards.filter((c) => compatible(c.card_identity, id));
  candidates.forEach((c) => select.add(new Option(label(c), c.card_id)));
  select.add(new Option("Create a separate session card", "new"));
  const unambiguous = !id.ambiguous && id.last_four && id.reward_program;
  if (unambiguous && !candidates.length) select.value = "new";
  else if (
    unambiguous &&
    candidates.length === 1 &&
    candidates[0].card_identity.last_four === id.last_four &&
    candidates[0].card_identity.reward_program === id.reward_program
  )
    select.value = candidates[0].card_id;
  else {
    const hint = liveDraft ? session.live_card_by_tab?.[liveDraft.tabId] : session.confirmed_card_id;
    const previous = candidates.find((c) => c.card_id === hint);
    if (previous) select.options[0].text = "Confirm card · previous " + label(previous);
  }
  const title = node("label", "Confirm card for capture");
  title.htmlFor = select.id;
  box.append(title, select);
  const prior = node("p", null, "small muted");
  const setPrior = () => {
    const c = session.cards.find((c) => c.card_id === select.value);
    prior.textContent = c ? "Captured here · " + (datasets(c).join(", ") || "No datasets") : "";
  };
  select.addEventListener("change", setPrior);
  setPrior();
  box.append(prior);
  if (!id.last_four || candidates.length > 1 || !id.reward_program)
    box.append(
      node(
        "p",
        "Check the card context before capturing. This content does not uniquely identify a session card.",
        "warn",
      ),
    );
  if (id.ambiguous)
    box.append(
      node("p", "Conflicting card endings or currencies. Supply one card section at a time.", "error"),
    );
  const data = input.datasets.activity_capture;
  if (data) box.append(node("p", data.record_count + " records · " + pretty(data.completeness), "small"));
  if (data && liveDraft) {
    const groups = Object.entries(
      validate({
        card_identity: id,
        ...input.datasets,
        previous_activity_captures: [],
        unresolved_enrichments: [],
      }).by_activity_group,
    );
    box.append(
      node("p", groups.map(([g, n]) => g + " · " + n).join(" / "), "small"),
      node(
        "p",
        (data.oldest_date ?? "Unknown date") +
          " – " +
          (data.newest_date ?? "unknown date") +
          " · Filter: " +
          (data.activity_filter ?? "unknown"),
        "small",
      ),
      node(
        "p",
        "End marker: " +
          (data.end_marker ? "present" : "absent") +
          " · More records: " +
          (data.more_available ?? "unknown"),
        "small",
      ),
    );
    if (data.more_available)
      box.append(
        node(
          "p",
          "For complete available history, manually load more transactions and preview again. You can save this partial capture.",
          "warn",
        ),
      );
  }
  if (liveDraft) {
    const {
      account_snapshot: balance,
      earnings_summary: earn,
      redemption_summary: redeem,
      detail,
    } = input.datasets;
    const unit = id.reward_unit ?? "";
    if (balance)
      box.append(
        node(
          "p",
          "Available: " +
            (balance.available_rewards ?? "unknown") +
            " · Pending: " +
            (balance.pending_rewards ?? "unknown") +
            " " +
            unit,
          "small",
        ),
      );
    for (const [name, summary] of [
      ["Earnings", earn],
      ["Redemptions", redeem],
    ]) {
      if (summary)
        box.append(
          node(
            "p",
            name +
              ": " +
              (summary.total_rewards ?? "unknown") +
              " " +
              unit +
              " · " +
              summary.categories.length +
              " categories" +
              (summary.period_label ? " · " + summary.period_label : ""),
            "small",
          ),
        );
    }
    if (detail) {
      box.append(
        node(
          "p",
          [
            detail.description,
            detail.transaction_date,
            detail.amount != null ? "$" + detail.amount : null,
            detail.total_rewards != null ? detail.total_rewards + " " + unit : null,
            detail.issuer_status,
          ]
            .filter(Boolean)
            .join(" · "),
          "small",
        ),
      );
      box.append(
        node(
          "p",
          "Reward components: " +
            detail.components.length +
            (detail.post_date ? " · Posted " + detail.post_date : ""),
          "small",
        ),
      );
    }
  }
  if (data) {
    const check = validate({
      card_identity: id,
      ...input.datasets,
      previous_activity_captures: [],
      unresolved_enrichments: [],
    });
    for (const item of [...check.errors, ...check.warnings].slice(0, 3))
      box.append(node("p", item, "warn"));
  }
  return box;
}
function classify(text, source) {
  preview = parse(text, source);
  renderPreview();
  message(
    preview.inputs.length ? "" : "No supported dataset found. Check the layout or choose a sample.",
    !preview.inputs.length,
  );
}
function resetPreview() {
  revision++;
  preview = null;
  liveDraft = null;
  renderPreview();
  message("");
}
function renderPreview() {
  $("classification").hidden = !preview;
  if (!preview) return;
  $("pageName").textContent = names[preview.page_type];
  $("contexts").replaceChildren(...preview.inputs.map(cardChoice));
  $("save").disabled = !preview.inputs.length || preview.inputs.some((x) => x.identity.ambiguous);
  $("save").textContent =
    {
      rewards_home: "Capture account snapshots",
      rewards_summary: "Capture rewards summary",
      transaction_list: "Capture rewards activity",
      transaction_detail: "Capture transaction detail",
    }[preview.page_type] ?? "Capture";
  if (liveDraft) $("save").textContent = "Confirm card and save capture";
}
function reviewCard(card) {
  const box = node("article", null, "card"),
    v = validate(card),
    a = card.activity_capture,
    bal = card.account_snapshot;
  box.append(node("h3", label(card)), node("p", pretty(card.card_identity.reward_program), "muted"));
  for (const name of datasets(card)) box.append(node("span", name, "pill"));
  const stats = node("dl", null, "stats"),
    metric = (k, value) => stats.append(node("dt", k), node("dd", value));
  metric("Activity / enriched", v.record_count + " / " + v.enriched_count);
  metric("Coverage", pretty(a?.completeness));
  metric("Date range", [a?.oldest_date, a?.newest_date].filter(Boolean).join(" – ") || "Unavailable");
  metric(
    "Available / pending",
    (bal?.available_rewards ?? "—") +
      " / " +
      (bal?.pending_rewards ?? "—") +
      " " +
      pretty(card.card_identity.reward_unit),
  );
  metric("Purchase spending", "$" + v.purchase_amount_usd);
  for (const [unit, totals] of Object.entries(v.totals))
    for (const [key, value] of Object.entries(totals)) metric(pretty(key), value + " " + unit);
  for (const counts of [v.by_activity_type, v.by_activity_group])
    for (const [k, n] of Object.entries(counts)) metric(pretty(k), String(n));
  box.append(stats);
  for (const w of v.warnings) box.append(node("p", w, "warn"));
  for (const e of v.errors) box.append(node("p", e, "error"));
  const detail = node("details");
  detail.append(node("summary", "Review captured fields"));
  detail.addEventListener("toggle", () => {
    if (detail.open && !detail.querySelector("pre"))
      detail.append(node("pre", JSON.stringify(card, null, 2)));
  });
  const remove = node("button", "Remove card", "danger");
  remove.onclick = async () => {
    if (!confirm("Remove this card and its capture history?")) return;
    try {
      await change((s) => ({
        ...s,
        captured_at: new Date().toISOString(),
        confirmed_card_id: s.confirmed_card_id === card.card_id ? null : s.confirmed_card_id,
        cards: s.cards.filter((c) => c.card_id !== card.card_id),
      }));
      message("Card removed.");
    } catch (e) {
      message(e.message, true);
    }
  };
  box.append(detail, remove);
  return box;
}
function render() {
  $("count").textContent = session.cards.length;
  $("sessionInfo").textContent = session.cards.length
    ? session.cards.length + " captured card" + (session.cards.length === 1 ? "" : "s")
    : "Capture a dataset to start reviewing your session.";
  $("cardReview").replaceChildren(...session.cards.map(reviewCard));
  const old = $("scope").value;
  $("scope").replaceChildren(
    new Option("Entire session", ""),
    ...session.cards.map((c) => new Option(label(c), c.card_id)),
  );
  if (session.cards.some((c) => c.card_id === old)) $("scope").value = old;
  $("exportPanel").hidden = !session.cards.length;
  scopeButtons();
  renderPreview();
}
function scopeButtons() {
  for (const k of ["copyText", "downloadText"]) {
    $(k).disabled = !$("scope").value;
    $(k).title = "Select one card for Perkfolio rewards text.";
  }
}
function tab(review) {
  $("intake").hidden = review;
  $("review").hidden = !review;
  $("captureTab").setAttribute("aria-pressed", String(!review));
  $("reviewTab").setAttribute("aria-pressed", String(review));
  message("");
  window.scrollTo(0, 0);
}
function download(text, name, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = node("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}
async function output(format, copy) {
  const selected = $("scope").value;
  const value =
    format === "text"
      ? rewardsText(session.cards.find((c) => c.card_id === selected))
      : JSON.stringify(format === "diagnostic" ? diagnostic(session) : report(session, selected), null, 2);
  if (copy) await navigator.clipboard.writeText(value);
  else
    download(
      value,
      "perkfolio-" +
        (selected && format !== "diagnostic" ? "card" : "session") +
        { json: ".capture.json", text: ".rewards.txt", diagnostic: ".diagnostic.json" }[format],
      format === "text" ? "text/plain" : "application/json",
    );
  message(copy ? "Copied to clipboard." : "Download started.");
}
$("sample").disabled = !enabledSources.fixture;
$("raw").disabled = $("preview").disabled = !enabledSources.paste;
$("file").disabled = !enabledSources.supplied_file;
for (const [value, label] of Object.entries(fixtures)) $("sample").add(new Option(label, value));
async function detectPage() {
  resetPreview();
  const ticket = revision;
  liveContext = null;
  $("livePreview").hidden = true;
  $("opportunities").textContent = "";
  $("livePage").textContent = "Checking the active tab…";
  try {
    const context = chrome.tabs && chrome.scripting ? await activeRewards("detect") : null;
    if (ticket !== revision) return;
    liveContext = context;
    $("livePage").textContent = context ? names[context.page_type] : unsupported;
    $("opportunities").textContent = context ? context.available.map((k) => names[k]).join(" · ") : "";
    if (context) {
      for (const hint of context.cardHints) {
        const observed = identity(hint);
        if (!observed.last_four) continue;
        const matches = session.cards.filter(
          (c) => c.card_identity.last_four === observed.last_four && compatible(c.card_identity, observed),
        );
        let text = (observed.product_name ?? "Card") + " · ••" + observed.last_four;
        if (matches.length === 1) text += " · Captured: " + datasets(matches[0]).join(", ");
        $("opportunities").append(node("p", text, "small"));
      }
      if (context.available.includes("activity_capture"))
        $("opportunities").append(node("p", context.count + " displayed records", "small"));
      if (!context.cardHints.length) {
        const previous = session.cards.find((c) => c.card_id === session.live_card_by_tab?.[context.tabId]);
        if (previous)
          $("opportunities").append(
            node("p", "Previously confirmed in this tab · " + label(previous), "small"),
          );
      }
    }
    $("livePreview").hidden = !context;
  } catch {
    if (ticket === revision)
      $("livePage").textContent =
        "The browser could not inspect this page. Reopen the toolbar popup on an approved rewards page.";
  }
}
action("refresh", "click", detectPage);
action("livePreview", "click", async () => {
  resetPreview();
  $("sample").value = "";
  $("raw").value = "";
  $("file").value = "";
  const ticket = revision;
  const result = await activeRewards("capture", liveContext);
  if (ticket !== revision) return;
  if (!result || result.page_type !== liveContext?.page_type)
    throw Error("The rewards view changed. Refresh page detection.");
  liveDraft = {
    tabId: result.tabId,
    documentId: result.documentId,
    url: result.url,
    sessionId: session.capture_session_id,
  };
  classify(result.html, "live_dom");
});
action("captureTab", "click", () => {
  tab(false);
  return detectPage();
});
action("reviewTab", "click", () => tab(true));
action("sample", "change", async () => {
  resetPreview();
  const ticket = revision,
    key = $("sample").value;
  $("raw").value = "";
  $("file").value = "";
  if (!Object.hasOwn(fixtures, key)) return;
  const text = await acquire("fixture", key);
  if (ticket === revision) classify(text, "fixture");
});
action("raw", "input", () => {
  $("sample").value = "";
  $("file").value = "";
  resetPreview();
});
action("file", "change", async () => {
  resetPreview();
  $("sample").value = "";
  $("raw").value = "";
  const file = $("file").files[0],
    ticket = revision;
  if (!file) return;
  const text = await acquire("supplied_file", file);
  if (ticket === revision) classify(text, "supplied_file");
});
action("preview", "click", async () => {
  resetPreview();
  classify(await acquire("paste", $("raw").value), "paste");
});
action("save", "click", async () => {
  const p = preview,
    choices = p.inputs.map((_, i) => $("target" + i).value);
  if (choices.some((x) => !x)) throw Error("Choose a session card for every dataset.");
  $("save").disabled = true;
  try {
    const draft = liveDraft,
      ticket = revision;
    await change(async (current) => {
      if (!draft) return capture(current, p, choices);
      if (draft.sessionId !== current.capture_session_id)
        throw Error("Session changed. Preview the page again.");
      const result = await activeRewards("capture", draft);
      const fresh = result && parse(result.html, "live_dom");
      if (revision !== ticket || !fresh || JSON.stringify(fresh) !== JSON.stringify(p)) {
        resetPreview();
        throw Error("Displayed rewards changed. Refresh page detection and preview again.");
      }
      const saved = capture(current, fresh, choices);
      saved.live_card_by_tab = {
        ...current.live_card_by_tab,
        [draft.tabId]: choices.length === 1 ? saved.confirmed_card_id : null,
      };
      return saved;
    });
    tab(true);
    message("Capture saved.");
  } finally {
    renderPreview();
  }
});
for (const [key, format, copy] of [
  ["copyJson", "json", true],
  ["downloadJson", "json", false],
  ["copyText", "text", true],
  ["downloadText", "text", false],
  ["diagnostic", "diagnostic", false],
])
  action(key, "click", () => output(format, copy));
action("scope", "change", scopeButtons);
for (const key of ["clear", "new"])
  action(key, "click", async () => {
    if (session.cards.length && !confirm("Discard this session and all captured cards?")) return;
    await change(() => newSession());
    $("sample").value = "";
    $("raw").value = "";
    $("file").value = "";
    resetPreview();
    tab(key === "clear");
    message(key === "clear" ? "Session cleared." : "New session started.");
  });
await change((s) => s);
await detectPage();
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "session" && changes.session?.newValue) {
    session = changes.session.newValue;
    render();
  }
});

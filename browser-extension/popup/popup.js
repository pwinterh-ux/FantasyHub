import {activeProfile, api, assertActive, guidance, read, refresh, stage} from "../connect/state.js";
import {proposeMatches} from "../capture/matching.js";
import { acquire, enabledSources, fixtures } from "../capture/adapters.js";
import { activeRewards, unsupported } from "../capture/live.js";
import { parse, identity } from "../parsers/chase.js";
import { capture, compatible, newSession, createCard } from "../capture/session.js";
import { automaticTarget, combineCards, remember } from "../capture/registry.js";
import { validate } from "../core/validate.js";
import { diagnostic, report, rewardsText } from "../export/formats.js";

const profileKey = await activeProfile();
let profile = profileKey && await read(profileKey);
const registryKey = profileKey ? profileKey + ":registry" : "cardRegistry";
const sessionKey = profileKey ? profileKey + ":session" : "session";
const sessionStorage = profileKey ? chrome.storage.local : chrome.storage.session;
async function readSession() {
  await assertActive(profileKey);
  return (await sessionStorage.get(sessionKey))[sessionKey];
}
async function saveSession(value) {
  await sessionStorage.set({[sessionKey]: value});
}

const $ = (id) => document.getElementById(id);
const names = {
  financial_transactions: "Card transaction activity",
  financial_capture: "Financial transactions",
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
let registry = [],
  session,
  preview,
  liveContext,
  liveDraft,
  liveReady,
  liveTargets = [],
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
    const current = await readSession();
    const updated = await fn(current ?? newSession());
    await saveSession(updated);
    session = updated;
  });
  render();
}
function label(card) {
  const c = card.card_identity;
  return (
    (registry.find(r => r.card_id === card.card_id)?.nickname || c.product_name || "Chase card") +
    (c.household_member ? " · " + c.household_member : "") +
    " · " +
    (c.last_four ? "••" + c.last_four : "ending unknown") +
    (registry.filter(r => r.card_identity.last_four === c.last_four && r.card_identity.reward_program === c.reward_program).length > 1 ? " · " + card.card_id.slice(0,8) : "")
  );
}
function datasets(c) {
  return ["account_snapshot", "earnings_summary", "redemption_summary", "activity_capture", "financial_capture"]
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
  const candidates = ((liveDraft || profile) ? combineCards(session, registry) : session.cards).filter((c) => compatible(c.card_identity, id) && (!input.datasets.financial_capture || c.card_identity.last_four || id.last_four));
  candidates.forEach((c) => select.add(new Option(label(c), c.card_id)));
  if(id.reward_program && (!input.datasets.financial_capture || id.last_four)) select.add(new Option("Create a separate session card", "new"));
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
    const c = combineCards(session, registry).find((c) => c.card_id === select.value);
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
  if(input.datasets.financial_capture)box.append(node('p',input.datasets.financial_capture.record_count+' financial transactions','small'));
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
async function readRegistry() {
  await assertActive(profileKey);
  return (await read(registryKey)) ?? [];
}
async function saveRegistry(next) {
  await chrome.storage.local.set({[registryKey]: next});
  registry = next;
}
function withRegistryCards(current, choices, known) {
  const next = structuredClone(current);
  for (const choice of choices) {
    if (choice === 'new') continue;
    const existing = next.cards.find(c => c.card_id === choice);
    if (existing) {
      const linked = known.find(c => c.card_id === choice)?.card_identity;
      if (!existing.card_identity.perkfolio_card_id && linked?.perkfolio_card_id &&
          compatible(linked, existing.card_identity)) existing.card_identity = {...linked};
      continue;
    }
    const r = known.find(c => c.card_id === choice);
    if (!r) throw Error('The selected card no longer exists. Refresh detection.');
    next.cards.push({...createCard(r.card_identity), card_id:r.card_id});
  }
  return next;
}
async function persistLive(current, fresh, choices, draft, known) {
  const saved = capture(withRegistryCards(current, choices, known), fresh, choices);
  saved.live_card_by_tab = {...current.live_card_by_tab, [draft.tabId]:choices.length === 1 ? saved.confirmed_card_id : null};
  await saveRegistry(remember(known, saved));
  return saved;
}
function completion(card){
 const v=validate(card),a=card.activity_capture,b=card.account_snapshot,e=card.earnings_summary,r=card.redemption_summary,f=card.financial_capture;
 return [
  ['Financial transactions',f,f?.completeness==='complete_displayed_selection',f?f.available_count==null?`${f.record_count} records · End reached`:`${f.record_count} of ${f.available_count} records`:'Not captured'],
  ['Rewards activity',a,a?.completeness==='complete_available_history'&&!v.errors.length&&a.records.every(x=>x.transaction_date&&x.activity_group),a?`${a.record_count} records · ${pretty(a.completeness)}`:'Not captured'],
  ['Balances',b,b?.available_rewards!=null&&b?.pending_rewards!=null,b?`${b.available_rewards??'Unknown'} / ${b.pending_rewards??'Unknown'}`:'Not captured'],
  ['Earnings',e,e?.total_rewards!=null&&!!e?.period_label&&e.categories.length>0&&!v.warnings.some(w=>w.startsWith('Earnings')),e?`${e.total_rewards??'Unknown'} · ${e.categories.length} categories`:'Not captured'],
  ['Redemptions',r,r?.total_rewards!=null&&!v.warnings.some(w=>w.startsWith('Redemptions')),r?`${r.total_rewards??'Unknown'}`:'Not captured']
 ];
}
function reviewCard(card) {
  const box = node("article", null, "card"),
    v = validate(card),
    a = card.activity_capture,
    bal = card.account_snapshot;
  box.append(node("h3", label(card)), node("p", pretty(card.card_identity.reward_program), "muted"));
  const checklist=completion(card);
  box.append(node('p',checklist.filter(x=>x[2]).length+' / '+checklist.length+' complete','small muted'));
  for(const [title,dataset,ok,caption] of checklist) {
    const row=node('div',null,'readyrow');row.append(node('span',(ok?'✓ ':dataset?'! ':'○ ')+title,ok?'good':dataset?'partial':''),node('strong',caption));box.append(row);
  }
  const known = registry.find(r => r.card_id === card.card_id);
  const last = Object.values(known?.history??{}).map(x=>x.captured_at).filter(Boolean).sort().at(-1);
  if(last) box.append(node('p','Last capture: '+new Date(last).toLocaleString(),'small muted'));
  if(card.financial_capture && a){const m=proposeMatches(card);box.append(node('p',`Rewards matches: ${m.matched.length} proposed · ${m.potential.length} potential · ${m.unmatched_reward_record_ids.length} without candidates`,'small muted'));const f=m.financial_purchase_status;box.append(node('p',`Financial purchases: ${f.matched} matched · ${f.potential} potential · ${f.outside_reward_dates} outside reward dates · ${f.no_candidate_within_dates} without candidates in range${f.coverage_unknown?' · '+f.coverage_unknown+' coverage unknown':''}`,'small muted'));}
  const detailsPanel=node('details');detailsPanel.append(node('summary','Details & capture history'));for(const [k,v] of Object.entries(known?.history??{}))detailsPanel.append(node('p',`${names[k]??k}: ${new Date(v.captured_at).toLocaleString()}`,'small muted'));
  if (known) {
    const nameInput=node('input');nameInput.type='text';nameInput.maxLength=80;nameInput.placeholder='Friendly card name';nameInput.value=known.nickname||card.card_identity.product_name||'';
    nameInput.setAttribute('aria-label','Friendly card name for '+(card.card_identity.last_four??'card'));
    const rename=node('button','Save name','secondary');
    rename.onclick=async()=>{try{await navigator.locks.request('perkfolio-session',async()=>{const latest=await readRegistry();await saveRegistry(latest.map(r=>r.card_id===card.card_id?{...r,nickname:nameInput.value.trim().slice(0,80)}:r));});render();message('Card name saved locally.');}catch(e){message(e.message,true);}};
    const naming=node('div',null,'actions');naming.append(nameInput,rename);detailsPanel.append(naming);
  }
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
  if(card.financial_capture){const f=card.financial_capture;metric('Card transaction coverage',f.available_count==null?`${f.record_count} records · End reached (issuer count unavailable)`:`${f.record_count} of ${f.available_count} · selected view`);metric('Card transaction date range',[f.oldest_date,f.newest_date].filter(Boolean).join(' – ')||'Unavailable');metric('Card transaction types need review',String(f.records.filter(x=>x.kind.startsWith('unknown')).length));}
  metric("Purchase spending", a ? "$" + v.purchase_amount_usd : "Not captured");
  for (const [unit, totals] of Object.entries(a ? v.totals : {}))
    for (const [key, value] of Object.entries(totals)) metric(pretty(key), value + " " + unit);
  for (const counts of [v.by_activity_type, v.by_activity_group])
    for (const [k, n] of Object.entries(counts)) metric(pretty(k), String(n));
  detailsPanel.append(stats);
  for (const w of v.warnings) detailsPanel.append(node("p", w, "warn"));
  for (const e of v.errors) detailsPanel.append(node("p", e, "error"));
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
  detailsPanel.append(detail, remove);box.append(detailsPanel);
  return box;
}
function renderInventory(){
 const root=$('inventory');root.replaceChildren();
 const apply=async(fn)=>{await navigator.locks.request('perkfolio-session',async()=>{const current=await readRegistry();await saveRegistry(fn(current));});render();};
 for(const c of registry){
  const box=node('div',null,'inventoryrow');const heading=node('strong',label(c));box.append(heading);
  const nickname=node('input');nickname.type='text';nickname.value=c.nickname||c.card_identity.product_name||'';nickname.maxLength=80;nickname.setAttribute('aria-label','Card label');
  const ending=node('input');ending.type='text';ending.inputMode='numeric';ending.maxLength=4;ending.placeholder='Last four';ending.value=c.card_identity.last_four??'';ending.disabled=!!c.card_identity.last_four;ending.setAttribute('aria-label','Last four digits');
  const save=node('button','Save');save.onclick=async()=>{try{const value=ending.value.trim();if(value&&!/^\d{4}$/.test(value))throw Error('Enter exactly four digits.');await apply(current=>{if(value&&current.some(r=>r.card_id!==c.card_id&&r.card_identity.last_four===value&&r.card_identity.reward_program===c.card_identity.reward_program))throw Error('This ending is already linked. Verify the card before creating a duplicate mapping.');return current.map(r=>r.card_id===c.card_id?{...r,nickname:nickname.value.trim(),card_identity:{...r.card_identity,last_four:r.card_identity.last_four??(value||null)}}:r);});message('Inventory updated.');}catch(e){message(e.message,true);}};
  const remove=node('button','Remove','danger');remove.onclick=async()=>{try{if(session.cards.some(x=>x.card_id===c.card_id))throw Error('Remove the current session capture first.');if(!confirm('Remove this local card mapping and its capture history?'))return;await apply(current=>current.filter(r=>r.card_id!==c.card_id));message('Inventory card removed.');}catch(e){message(e.message,true);}};
  const controls=node('div',null,'inventorycontrols');controls.append(nickname,ending,save,remove);box.append(controls);root.append(box);
 }
 const add=node('button','Add card','secondary');add.onclick=async()=>{try{const name=prompt('Card name');if(!name?.trim())return;const last=prompt('Last four digits (leave blank to link later)','');if(last===null)return;if(last&&!/^\d{4}$/.test(last))throw Error('Enter four digits.');const miles=confirm('Is this a United MileagePlus card? Cancel for Ultimate Rewards.');const program=miles?'united_mileageplus':'ultimate_rewards';await apply(current=>[...current,{card_id:crypto.randomUUID(),card_identity:{issuer:'chase',product_name:null,last_four:last||null,reward_program:program,reward_unit:miles?'miles':'points'},nickname:name.trim().slice(0,80),perkfolio_card_id:null,history:{}}]);message('Inventory card added.');}catch(e){message(e.message,true);}};root.append(add);
}
function repairMapping(box, card) {
  const identity = card.card_identity.perkfolio_card_id ? card.card_identity :
    registry.find(c => c.card_id === card.card_id)?.card_identity || card.card_identity;
  const mapped = profile.cards.find(c => c.id === identity.perkfolio_card_id);
  if (mapped && compatible(mapped.identity, identity) &&
      mapped.identity.household_member === identity.household_member) return;
  const choices = profile.cards.filter(c => compatible(c.identity, identity));
  if (!choices.length) {
    box.append(node("p", "No compatible household card. Check the household inventory in Perkfolio, then sync cards.", "warn"));
    return;
  }
  const select = node("select");
  select.setAttribute("aria-label", "Map captured card to household card");
  select.add(new Option("Choose household card…", ""));
  for (const c of choices) select.add(new Option(
    c.identity.product_name + " · " + c.identity.household_member + " · " + c.identity.last_four, c.id));
  select.onchange = async () => {
    if (!select.value) return;
    try {
      await change(async current => {
        const known = await readRegistry();
        const target = known.find(r => r.card_identity.perkfolio_card_id === Number(select.value));
        const captured = current.cards.find(c => c.card_id === card.card_id);
        if (!target || !captured || !compatible(target.card_identity, captured.card_identity))
          throw Error("Card mapping changed. Sync cards and review the capture.");
        if (current.cards.some(c => c !== captured && c.card_id === target.card_id))
          throw Error("This household card already has a separate capture in this session.");
        for (const tab of Object.keys(current.live_card_by_tab || {})) {
          if (current.live_card_by_tab[tab] === captured.card_id) current.live_card_by_tab[tab] = target.card_id;
        }
        if (current.confirmed_card_id === captured.card_id) current.confirmed_card_id = target.card_id;
        captured.card_id = target.card_id;
        captured.card_identity = {...target.card_identity};
        await saveRegistry(remember(known, current));
        return current;
      });
      message("Household card mapping updated.");
    } catch (error) {message(error.message, true);}
  };
  box.append(select);
}
function render() {
  $("connection").textContent = profile ? "Staging · " + profile.name : "Disconnected · JSON export available";
  $("connectionActions").hidden = !profile;
  $("send").disabled = !session.cards.length;
  if (profile) {
    $("overlap").value = profile.overlap ?? 14;
    $("lastTransfer").textContent = [
      profile.pending?.length > 0 && "Awaiting import confirmation",
      profile.submitted && "Last sent " + profile.submitted,
      profile.exported && "Last JSON export " + profile.exported,
      profile.confirmed && "Last confirmed " + profile.confirmed
    ].filter(Boolean).join(" · ");
  }
  $("count").textContent = session.cards.length;
  const all=combineCards(session,registry).sort((a,b)=>{const rank=c=>!session.cards.some(x=>x.card_id===c.card_id)?2:completion(c).every(x=>x[2])?1:0;return rank(a)-rank(b);});
  const complete=session.cards.filter(c=>completion(c).every(x=>x[2])).length;
  const total=session.cards.reduce((n,c)=>n+(c.activity_capture?.record_count??0),0);
  const financialTotal=session.cards.reduce((n,c)=>n+(c.financial_capture?.record_count??0),0);
  $('sessionInfo').textContent=`${complete} of ${all.length} cards complete · ${financialTotal} transactions · ${total} reward records`;
  $('cardReview').replaceChildren(...all.map(c=>{
    const actual=session.cards.find(x=>x.card_id===c.card_id);
    const hints = [];
    if (profile) {
      const stableId = c.card_identity.perkfolio_card_id ??
        registry.find(r => r.card_id === c.card_id)?.card_identity.perkfolio_card_id;
      const remote = profile.cards.find(r => r.id === stableId);
      for (const [dataset, field] of [["financial","financial_capture"],["rewards","activity_capture"]]) {
        const transfer = profile.transfers?.[c.card_id]?.[field];
        if (transfer?.exported || transfer?.submitted) hints.push(node("p", [
          pretty(dataset), transfer.exported && "Exported " + transfer.exported,
          transfer.submitted && "Sent " + transfer.submitted].filter(Boolean).join(" · "), "small muted"));
        hints.push(node("p", pretty(dataset) + " · " + guidance(remote?.checkpoints[dataset], actual?.[field], profile.overlap ?? 14), "small"));
      }
    }
    if(actual) {
      const box = reviewCard(actual);
      if (profile) repairMapping(box, actual);
      box.append(...hints);
      return box;
    }
    const box=node('article',null,'card');box.append(node('h3',label(c)),node('p',c.card_identity.last_four?'Not captured this session':'Card ending not yet linked','small muted'));

    const history=c.history?.activity_capture;if(history)box.append(node('p',`Previous activity: ${new Date(history.captured_at).toLocaleString()} · ${history.record_count} records · ${pretty(history.completeness)}`,'small muted'));const previous=node('details');previous.append(node('summary','Previous capture history'));for(const [k,v] of Object.entries(c.history??{}))previous.append(node('p',`${names[k]??k}: ${new Date(v.captured_at).toLocaleString()}`,'small muted'));if(Object.keys(c.history??{}).length)box.append(previous);
    box.append(...hints);
    return box;
  }));
  renderInventory();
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
function transferHistory(current, cards, field, stamp) {
  const transfers = structuredClone(current.transfers || {});
  for (const card of cards) {
    const history = transfers[card.card_id] ||= {};
    for (const dataset of ["financial_capture", "activity_capture"]) {
      if (card[dataset]) (history[dataset] ||= {})[field] = stamp;
    }
  }
  return transfers;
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
  if (profile && format === "json") {
    const stamp = new Date().toISOString();
    const exportedCards = session.cards.filter(c => !selected || c.card_id === selected);
    await editProfile(current => ({exported:stamp, transfers:transferHistory(current, exportedCards, "exported", stamp)}));
  }
  message(copy ? "Copied to clipboard." : "Download started.");
}
$("sample").disabled = !enabledSources.fixture;
$("raw").disabled = $("preview").disabled = !enabledSources.paste;
$("file").disabled = !enabledSources.supplied_file;
for (const [value, label] of Object.entries(fixtures)) $("sample").add(new Option(label, value));
// Toolbar invocation prepares an in-memory preview immediately. Only clicking
// Capture persists financial data. Re-read the same document before saving.
function parseLive(result) {
  if(result.page_type==='financial_transactions'){
    const {header,last_four,...data}=result.financial;
    const observed=identity([header??'',last_four?'Card ending in '+last_four:''].filter(Boolean));
    if(header)observed.product_name ??= identity([header]).product_name;
    const pool=combineCards(session,registry);
    const candidates=pool.filter(c=>last_four&&c.card_identity.issuer==='chase'&&c.card_identity.last_four===last_four&&compatible(c.card_identity,observed));
    if(candidates.length===1){const x=candidates[0].card_identity;observed.reward_program=x.reward_program;observed.reward_unit=x.reward_unit;observed.product_name??=x.product_name;}
    else if(!candidates.length && /^(?:Chase )?(?:Ink Business (?:Preferred|Unlimited|Cash)|Sapphire (?:Preferred|Reserve)|Freedom (?:Unlimited|Flex))$/i.test(header)){observed.reward_program='ultimate_rewards';observed.reward_unit='points';}
    return {page_type:'financial_transactions',source:'live_dom',parser_version:'0.1.11',inputs:[{identity:observed,datasets:{financial_capture:data}}]};
  }
  if(result.page_type==='rewards_home')return {page_type:'rewards_home',inputs:[],source:'live_dom'};
  const p=parse(result.html,'live_dom');
  if (p.inputs.length===1 && result.cardHints?.length) {
    const hint=identity(result.cardHints.flat());
    const id=p.inputs[0].identity;
    if (!compatible(id, hint)) id.ambiguous = true;
    else if (!id.ambiguous) {
      id.last_four ??= hint.last_four;
      id.product_name ??= hint.product_name;
    }
  }
  return p;
}
function renderLiveReady(p) {
  const area=$('opportunities'); area.replaceChildren();
  const pool=combineCards(session,registry);
  liveTargets = p.inputs.map(input => automaticTarget(pool, input.identity));
  p.inputs.forEach((input,i)=>{
    const id=input.identity, d=input.datasets, choice=liveTargets[i];
    const known=pool.find(c=>c.card_id===choice);
    const card=node('div',null,'detected');
    card.append(node('p','Detected card','small muted'), node('h3',known ? label(known) : (id.product_name || 'Chase card')+' · '+(id.last_four?'••'+id.last_four:'ending not detected')),node('p',pretty(id.reward_program),'small muted'));
    if (choice) card.append(node('p',choice==='new'?'New card · will be remembered':'Recognized · will save to this card','small good'));
    else {
      card.append(node('p',id.ambiguous?'Conflicting card identifiers. Do not capture until resolved.':d.financial_capture&&!id.last_four?'Transactions detected. Verify the account and choose its card, then click Capture once.':'Choose the card here, then click Capture once.','warn'));
      const sel=node('select');sel.id='liveTarget'+i;sel.setAttribute('aria-label','Card for this capture');sel.add(new Option('Choose a card…',''));
      pool.filter(c=>compatible(c.card_identity,id) && (c.card_identity.last_four || id.last_four)).forEach(c=>sel.add(new Option(label(c),c.card_id)));
      if (id.last_four && id.reward_program && !id.ambiguous) sel.add(new Option('Register a separate card','new'));
      card.append(sel);sel.onchange=()=>updateLiveButton();
    }
    const item=(name,value)=>{const r=node('div',null,'readyrow');r.append(node('span',name),node('strong',value));card.append(r);};
    if(d.financial_capture){const f=d.financial_capture;item('Card transactions',f.available_count==null?`${f.record_count} records`:`${f.record_count} of ${f.available_count}`);item('Coverage',f.completeness==='complete_displayed_selection'?(f.available_count==null?'End of account activity · issuer count unavailable':'All available in selected view'):'Load more for complete selected view');if(f.oldest_date)item('Dates',f.oldest_date+' – '+f.newest_date);const unknown=f.records.filter(x=>x.kind.startsWith('unknown')).length;if(unknown)item('Types need review',String(unknown));}
    if(d.activity_capture) {const x=d.activity_capture;item('Rewards activity',x.record_count+' records');item('History',pretty(x.completeness));if(x.oldest_date)item('Dates',x.oldest_date+' – '+x.newest_date);item('Filter',x.activity_filter??'Unknown');const counts={};for(const r of x.records)counts[r.activity_group??'Unknown']=(counts[r.activity_group??'Unknown']??0)+1;for(const [g,n] of Object.entries(counts))item(g,String(n));}
    if(d.account_snapshot) {item('Available',d.account_snapshot.available_rewards??'Unknown');item('Pending',d.account_snapshot.pending_rewards??'Unknown');}
    if(d.earnings_summary) item('Earnings',(d.earnings_summary.total_rewards??'Unknown')+' · '+d.earnings_summary.categories.length+' categories');
    if(d.redemption_summary) item('Redemptions',d.redemption_summary.total_rewards??'Unknown');
    if(d.detail) item('Transaction detail',d.detail.description??'Unknown');
    if (profile && (d.activity_capture || d.financial_capture)) {
      const hint = node("p", null, "small");
      const select = card.querySelector("select");
      const showGuidance = () => {
        const target = pool.find(c => c.card_id === (choice || select?.value));
        const remote = profile.cards.find(c => c.id === target?.card_identity.perkfolio_card_id);
        const dataset = d.financial_capture ? "financial" : "rewards";
        hint.textContent = guidance(remote?.checkpoints[dataset], d.financial_capture || d.activity_capture, profile.overlap ?? 14);
      };
      select?.addEventListener("change", showGuidance);
      showGuidance();
      card.append(hint);
    }
    area.append(card);
  });
  if(!p.inputs.length) area.append(node('p',p.page_type==='rewards_home'?'Open See rewards activity in Chase. The homepage is not needed for capture.':'No usable rewards datasets recognized.',p.page_type==='rewards_home'?'muted':'warn'));
  updateLiveButton();
}
function liveChoices() {
  return liveTargets.map((target, i) => target ?? $('liveTarget' + i)?.value ?? '');
}
function updateLiveButton() {
  const p=liveReady;
  $('liveCapture').hidden=!p?.inputs.length;
  $('liveCapture').disabled=!p?.inputs.length||p.inputs.some(x=>x.identity.ambiguous)||liveChoices().some(x=>!x);
  $('livePreview').hidden=!p?.inputs.length;
}
function showLiveDiagnostics(result) {
  if(!result?.diagnostics)return;
  const d=result.diagnostics, box=node('details');box.append(node('summary','Capture diagnostics'));
  const pre=node('pre',JSON.stringify(d,null,2));pre.style.whiteSpace='pre-wrap';box.append(pre);
  const copy=node('button','Copy sanitized diagnostics','secondary');copy.onclick=async()=>{try{await navigator.clipboard.writeText(JSON.stringify(d,null,2));message('Diagnostics copied.');}catch{message('Select the diagnostic text to copy it.',true);}};box.append(copy);$('opportunities').append(box);
}
async function detectPage() {
  resetPreview();const ticket=revision;
  liveContext=null;liveReady=null;
  $('livePreview').hidden=true;$('liveCapture').hidden=true;$('opportunities').replaceChildren();
  $('livePage').textContent='Reading displayed rewards…';
  try {
    const result=chrome.tabs&&chrome.scripting?await activeRewards('capture'):null;
    if(ticket!==revision)return;
    liveContext=result;
    if(!result){$('livePage').textContent=unsupported;return;}
    if(result.issue){$('livePage').textContent=result.issue;showLiveDiagnostics(result);return;}
    liveReady=parseLive(result);
    $('livePage').textContent=names[liveReady.page_type]??names[result.page_type];
    renderLiveReady(liveReady);showLiveDiagnostics(result);
  } catch(e) {if(ticket===revision){$('livePage').textContent='Could not read the rewards page. Reopen the extension or refresh detection.';message(e.message,true);}}
}
action('refresh','click',detectPage);
action("livePreview", "click", async () => {
  resetPreview();
  $("sample").value = "";
  $("raw").value = "";
  $("file").value = "";
  const ticket = revision;
  const result = await activeRewards("capture", liveContext);
  if (ticket !== revision) return;
  if (!result || result.issue || result.page_type !== liveContext?.page_type)
    throw Error("The rewards view changed. Refresh page detection.");
  liveDraft = {
    tabId: result.tabId,
    documentId: result.documentId,
    url: result.url,
    sessionId: session.capture_session_id,
  };
  preview = parseLive(result); renderPreview();
});
action('liveCapture','click',async()=>{
  const context=liveContext,p=liveReady,ticket=revision;
  if(!context||!p)throw Error('Refresh page detection first.');
  const choices=liveChoices(), displayedTargets=liveTargets;
  if(choices.some(x=>!x)||p.inputs.some(x=>x.identity.ambiguous))throw Error('Identify the card before capture.');
  $('liveCapture').disabled=true;
  try {
    await navigator.locks.request('perkfolio-session',async()=>{
      const current = await readSession();
      if(!current||current.capture_session_id!==session.capture_session_id)throw Error('Session changed. Refresh detection.');
      const known=await readRegistry();
      const pool=combineCards(current,known);
      const result=await activeRewards('capture',context);
      const fresh=result&&!result.issue&&parseLive(result);
      if(ticket!==revision||!fresh||JSON.stringify(fresh)!==JSON.stringify(p))throw Error('Displayed rewards changed. Refresh detection.');
      for(const [i,input] of fresh.inputs.entries()) {
        const auto=automaticTarget(pool,input.identity);
        if (auto !== displayedTargets[i]) throw Error('Card mapping changed. Refresh detection.');
        if(choices[i]!=='new'&&!pool.some(c=>c.card_id===choices[i]&&compatible(c.card_identity,input.identity)))throw Error('Card mapping changed. Refresh detection.');
      }
      const saved=await persistLive(current,fresh,choices,context,known);
      await saveSession(saved);session=saved;
    });
    render();renderLiveReady(p);message('Captured and saved. Continue to the next rewards page.');$('opportunities').prepend(node('p','✓ Capture saved to session','small good'));
  }finally{updateLiveButton();}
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
      if (!draft) {
        if (!profile) return capture(current, p, choices);
        const known = await readRegistry();
        const saved = capture(withRegistryCards(current, choices, known), p, choices);
        await saveRegistry(remember(known, saved));
        return saved;
      }
      if (draft.sessionId !== current.capture_session_id)
        throw Error("Session changed. Preview the page again.");
      const result = await activeRewards("capture", draft);
      const fresh = result && !result.issue && parseLive(result);
      if (revision !== ticket || !fresh || JSON.stringify(fresh) !== JSON.stringify(p)) {
        resetPreview();
        throw Error("Displayed rewards changed. Refresh page detection and preview again.");
      }
      return persistLive(current, fresh, choices, draft, await readRegistry());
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
async function editProfile(fields) {
  await navigator.locks.request("perkfolio-session", async () => {
    await assertActive(profileKey);
    const current = await read(profileKey);
    profile = {...current, ...(typeof fields === "function" ? fields(current) : fields)};
    await chrome.storage.local.set({[profileKey]:profile});
  });
  render();
}
action("sync", "click", async () => {
  await navigator.locks.request("perkfolio-session", async () => {
    await assertActive(profileKey);
    profile = await refresh(profile.origin, profile.id);
    registry = await readRegistry();
  });
  render();
  message("Household directory refreshed.");
});
action("overlap", "change", async () => {
  const days = $("overlap").valueAsNumber;
  if (!Number.isInteger(days) || days < 0 || days > 365) throw Error("Choose 0–365 days.");
  await editProfile({overlap:days});
});
action("disconnect", "click", async () => {
  await navigator.locks.request("perkfolio-session", async () => {
    await assertActive(profileKey);
    await chrome.storage.local.remove("connectedProfile");
  });
  location.reload();
});
action("send", "click", async () => {
  $("send").disabled = true;
  try {
    const path = await navigator.locks.request("perkfolio-session", async () => {
      const current = await readSession();
      profile = await read(profileKey);
      const {csrf} = await api(profile, "session");
      const result = await api(profile, "preview", {method:"POST", headers:{
        "Content-Type":"application/json", "X-CSRF-Token":csrf,
        "X-Connect-Generation":String(profile.generation)
      }, body:JSON.stringify(report(current))});
      const prefix = "/perkfolio/households/" + profile.id + "/connect/";
      if (!result.preview?.startsWith(prefix) || !/^\d+$/.test(result.preview.slice(prefix.length)))
        throw Error("Perkfolio returned an invalid preview destination.");
      const submitted = new Date().toISOString();
      profile = {...profile, pending:[...new Set([...(profile.pending || []), result.preview])], submitted,
        transfers:transferHistory(profile, current.cards, "submitted", submitted)};
      await chrome.storage.local.set({[profileKey]:profile});
      return result.preview;
    });
    await chrome.tabs.create({url:stage + path});
  } finally {render();}
});
registry = await readRegistry();
await change((s) => s);
await detectPage();
chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.connectedProfile) {location.reload(); return;}
  if (area === "local" && changes[registryKey]) registry = changes[registryKey].newValue || [];
  if (profileKey && area === "local" && changes[profileKey]) profile = changes[profileKey].newValue;
  if (area === (profileKey ? "local" : "session") && changes[sessionKey]?.newValue) session = changes[sessionKey].newValue;
  render();
});

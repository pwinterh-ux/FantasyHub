import {readFinancialActivity} from "./financial.js";
const harness = "http://127.0.0.1:8765";
const approvedPages = new Map([
  ["/home.html", "Rewards homepage"],
  ["/ink.html", "Rewards Activity"],
  ["/ink-list.html", "Transaction details"],
  ["/sapphire.html", "Transaction details"],
  ["/united.html", "Transaction details"],
]);
export const unsupported = "No supported rewards information detected on this page.";
export function approvedTitle(href) {
  try {
    const url = new URL(href);
    if (url.username || url.password) return null;
    if (url.origin === harness)
      return url.href === harness + url.pathname ? (approvedPages.get(url.pathname) ?? null) : null;
    if (!["https://secure.chase.com", "https://ultimaterewardspoints.chase.com", "https://chaseloyalty.chase.com"].includes(url.origin))
      return null;
    const route = decodeURIComponent(url.pathname + "/" + url.hash)
      .replace(/([a-z])([A-Z])/g, "$1-$2")
      .toLowerCase();
    const intent =
      route +
      " " +
      ["action", "flow", "screen", "view"]
        .map((key) => url.searchParams.get(key) ?? "")
        .join(" ")
        .toLowerCase();
    if (
      /log[- ]?(?:in|on|out)|sign[- ]?(?:in|on|out)|enroll|authenticate|challenge|mfa|verification|payment|checkout|transfer|redeem|redemption|book[- ]?travel|profile|settings|\/(?:api|services?)\//.test(
        intent,
      )
    )
      return null;
    if (url.origin === "https://secure.chase.com") return "Chase financial activity";
    if (
      !/^[/#]*$/.test(route) &&
      !/(?:^|[\/#-])(?:home|dashboard|landing|rewards?|activity|transactions?|points|miles|summary)(?:$|[\/?#;._-])/.test(
        route,
      )
    )
      return null;
    // Dedicated portals also use a root route. The rendered rewards markers below
    // are required even there. Never treat the hostname as evidence of a dataset.
    return "Chase rewards";
  } catch {
    return null;
  }
}

// Chrome serializes this function into the isolated world. All its dependencies
// are local to the function. Only sanitized, detached fragments cross that boundary.
export function readRenderedRewards(expectedURL, expectedTitle, mode) {
  if (location.href !== expectedURL || window !== window.top) return null;
  const skip =
    'script,style,template,noscript,iframe,object,embed,svg,form,input,textarea,select,canvas,nav,aside,footer,[hidden],[inert],[aria-hidden="true"],[contenteditable]:not([contenteditable="false"]),dialog:not([open])';
  const heading = 'h1,h2,h3,h4,[role="heading"]';
  const regions = 'section,article,[role="region"]';
  function visible(el) {
    if (!el || el.closest(skip)) return false;
    for (let ancestor = el; ancestor; ancestor = ancestor.parentElement) {
      const css = getComputedStyle(ancestor);
      if (
        css.display === "none" ||
        css.visibility !== "visible" ||
        css.opacity === "0" ||
        css.contentVisibility === "hidden" ||
        (css.clipPath && css.clipPath !== "none") ||
        (css.clip && css.clip !== "auto")
      )
        return false;
      if (
        ancestor.matches("details:not([open])") &&
        !ancestor.querySelector(":scope > summary")?.contains(el)
      )
        return false;
    }
    return el.getClientRects().length > 0 || getComputedStyle(el).display === "contents";
  }
  const label = (el) => el?.innerText?.trim().replace(/\s+/g, " ") ?? "";
  const main = [...document.querySelectorAll('main,[role="main"]')].find(visible) ?? document.body;
  if (!main) return null;
  const title = [...main.querySelectorAll('h1,[role="heading"][aria-level="1"]')].find(visible);
  const issuer = expectedTitle === "Chase rewards";
  if (!issuer && label(title).toLowerCase() !== expectedTitle.toLowerCase()) return null;
  // An unrelated dialog or an interactive form can supersede the rewards view on the same route.
  const rendered = (el) => el.getClientRects().length && getComputedStyle(el).visibility === "visible";
  if (
    [
      ...document.querySelectorAll(
        'input[type="password"],input[autocomplete="one-time-code"],input[autocomplete="cc-number"]',
      ),
    ].some(rendered)
  )
    return null;
  const sensitiveAction =
    /sign in|log in|verify (?:your |identity)|make a payment|pay (?:bill|now)|send money|(?:transfer|redeem) (?:points|miles|money)|confirm (?:transfer|payment|redemption)/i;
  if (
    [...document.querySelectorAll("form")]
      .filter(rendered)
      .some((form) =>
        [...form.querySelectorAll("button,legend,h1,h2,h3")]
          .filter(rendered)
          .some((el) => sensitiveAction.test(label(el))),
      )
  )
    return null;
  const dialogs = [...document.querySelectorAll('dialog[open],[role="dialog"],[aria-modal="true"]')].filter(
    visible,
  );
  if (dialogs.length > 1) return null;
  const dialog = dialogs[0];
  if (dialog && !/^transaction details$/i.test(label([...dialog.querySelectorAll(heading)].find(visible))))
    return null;

  // United uses the MDS web-component list rather than the light-DOM list
  // in Ultimate Rewards. Only read visually rendered list content; never
  // use hidden component state or the clipped accessibility duplicate.
  function renderedComponent(el, visualRegion = null) {
    if (!el || (!el.getClientRects().length && getComputedStyle(el).display !== 'contents')) return false;
    for (let n = el; n; n = n.parentElement || n.getRootNode()?.host || null) {
      const css = getComputedStyle(n);
      if (n.matches('script,style,template,[hidden],[inert],.accessible-text,input,textarea,iframe') ||
          (n.getAttribute('aria-hidden') === 'true' && !(visualRegion && (n === visualRegion || visualRegion.contains(n)))) ||
          css.display === 'none' || css.visibility !== 'visible' || css.opacity === '0' ||
          css.contentVisibility === 'hidden' || (css.clipPath && css.clipPath !== 'none') ||
          (css.clip && css.clip !== 'auto')) return false;
    }
    return true;
  }
  const textOf = el => (el?.innerText || '').replace(/\s+/g, ' ').trim();
  const sanitizeDisplayed = text => text
    .replace(/\b(UNITED(?: AIRLINES)?|AMERICAN(?: AIRLINES?| AIR)?|SOUTHWES(?:T)?)\s*((?:016|001|526)(?: *\d){10})(?!\d)/gi,
      (_, carrier, ticket) => carrier + ' TICKET ••••' + ticket.replaceAll(' ', '').slice(-4))
    .replace(/https?:\/\/\S+/gi, '[URL removed]')
    .replace(/\b(?:\d[ -]?){12,18}\d\b/g, '[identifier removed]')
    .replace(/\b[A-Z]{2}\d{6}\b/gi, '[identifier removed]');
  const mdsHosts = [...document.querySelectorAll('mds-list')].filter(el => el.shadowRoot && renderedComponent(el));
  const groupPattern = /^(?:posted activity|current (?:&|and) pending activity)$/i;
  const datePattern = /\b([a-z]{3,9} \d{1,2},\s*\d{4})/i;
  // Read known rendered fields, not the clipped accessible-text duplicate.
  // The actual United merchant LABEL is itself aria-hidden, as is its parent.
  function displayedRow(li) {
    const visual = li.querySelector('.list-item__text-container');
    if (!visual || !renderedComponent(visual, visual)) return {error:'presentation_container'};
    const primary=visual.querySelector('.list-item__text--primary');
    const secondary=visual.querySelector('.list-item__text--secondary');
    if(primary && secondary) {
      const field=(region,selector)=>{
        const el=region.querySelector(selector);
        return renderedComponent(el,visual) ? textOf(el) : '';
      };
      const merchant=field(primary,'.list-item__label');
      const desc=field(primary,'.list-item__description');
      const reward=field(secondary,'.list-item__label');
      const money=field(secondary,'.list-item__description');
      if(!merchant) return {error:'merchant'};
      const d=datePattern.exec(desc); if(!d)return {error:'date'};
      if(!/^[+−-]?[\d,]+(?:\.\d+)?\s+(?:miles?|pts?|points?)$/i.test(reward))return {error:'reward'};
      if(money && !/^[+−-]?\$\s*[+−-]?[\d,]+(?:\.\d+)?$/.test(money))return {error:'amount'};
      if(/\b(?:password|access token|membership number|account number)\b/i.test(merchant))return {error:'merchant'};
      const rate=/(\d+(?:\.\d+)?)\s*[x×]\s*earn\b/i.exec(desc);
      const fields=[sanitizeDisplayed(merchant),d[1]];
      if(rate)fields.push(rate[1]+'x earn');
      else if(/\bredemption\b/i.test(desc))fields.push('Redemption');
      if(rate&&!money)return {error:'amount'};
      fields.push(reward); if(money)fields.push(money);
      return {fields};
    }
    // Compatibility for older layouts where the known presentation container
    // contains direct text blocks. Never read the accessibility duplicate.
    const tokens=[];
    const walk=n=>{
      if(n.nodeType===Node.TEXT_NODE){if(n.data.trim())tokens.push(n.data.trim());return;}
      if(n.nodeType!==Node.ELEMENT_NODE||!renderedComponent(n,visual))return;
      for(const child of n.localName==='slot'?n.assignedNodes({flatten:true}):n.childNodes)walk(child);
    };
    walk(visual);
    const text=tokens.join(' ').replace(/\s+/g,' ').trim();
    const d=datePattern.exec(text);if(!d)return {error:'date'};
    const merchant=text.slice(0,d.index).trim().replace(/[,;]+$/,'');
    const tail=text.slice(d.index+d[0].length).trim();
    const value=/([+−-]?[\d,]+(?:\.\d+)?)\s+(miles?|pts?|points?)\b/i.exec(tail);
    if(!merchant||/\b(?:password|access token|membership number|account number)\b/i.test(merchant))return {error:'merchant'};
    if(!value)return {error:'reward'};
    const rate=/(\d+(?:\.\d+)?)\s*[x×]\s*earn\b/i.exec(tail);
    const money=/[+−-]?\$\s*[+−-]?[\d,]+(?:\.\d+)?/.exec(tail);
    if(rate&&!money)return {error:'amount'};
    const fields=[sanitizeDisplayed(merchant),d[1]];
    if(rate)fields.push(rate[1]+'x earn');else if(/\bredemption\b/i.test(tail))fields.push('Redemption');
    fields.push(value[1]+' '+value[2]);if(money)fields.push(money[0]);
    return {fields};
  }
  function componentTransactionPage() {
    if(!issuer || dialog || !mdsHosts.length)return null;
    // Summary screens also contain a short activity list. Never treat those
    // as full transaction history. The navigation title is visible UI text.
    const navNames=[...document.querySelectorAll('mds-navigation-bar[page-name]')]
      .filter(n=>renderedComponent(n)).map(n=>n.getAttribute('page-name'));
    const lightTitles=[...document.querySelectorAll('h1,[role="heading"][aria-level="1"]')].filter(n=>renderedComponent(n)).map(textOf);
    const back=[...document.querySelectorAll('a,button,span')].some(n=>renderedComponent(n)&&/^back to rewards activity$/i.test(textOf(n)));
    if([...navNames,...lightTitles].some(t=>/^rewards activity$/i.test(t)))return null;
    if(!back && ![...navNames,...lightTitles].some(t=>/^(?:transaction details|all transactions)$/i.test(t)))return null;
    const hosts=mdsHosts.filter(host=>{
      const h=host.shadowRoot.querySelector('.list__header');
      return renderedComponent(h)&&groupPattern.test(textOf(h));
    });
    if(!hosts.length)return null;
    const result=document.createElement('div');
    const append=(parent,tag,text)=>{const n=document.createElement(tag);n.textContent=text;parent.append(n);return n;};
    append(result,'h1','Transaction details');
    const hints=[];
    for(const el of document.querySelectorAll('.card-art-nav-bar')){
      if(!renderedComponent(el))continue;
      const endings=[...textOf(el).matchAll(/(?:\.{3}|…)\s*(\d{4})\b/g)];
      for(const m of endings){const t='Card ending in '+m[1];hints.push([t]);append(result,'p',t);}
    }
    // Exact displayed selected filter and history markers only. No control
    // actions or arbitrary form values. Include open custom-control roots.
    const controlRoots=[document,...[...document.querySelectorAll('mds-select,mds-dropdown,mds-button,mds-combobox')].filter(n=>n.shadowRoot&&renderedComponent(n)).map(n=>n.shadowRoot)];
    const filterNames=/^(?:all activity|purchases|transfers|redemptions|adjustments|bonuses|refunds)$/i;
    const filters=new Set(),markers=new Set();
    for(const root of controlRoots)for(const el of root.querySelectorAll('span,div,p,button,label,[role="combobox"],select')){
      if(!renderedComponent(el)||el.closest('li,[role="listitem"],[role="option"],[role="listbox"],ul,ol'))continue;
      const t=el.matches('select')?el.selectedOptions[0]?.textContent.trim():textOf(el);
      if(!t)continue;
      if(filterNames.test(t))filters.add(t);
      if(/^(?:see more transactions|load more(?: transactions)?|show more transactions|you['’]ve reached the end of your transaction details[.!]?)$/i.test(t))markers.add(t);
    }
    if(filters.size===1){append(result,'p','Filter by');append(result,'p',[...filters][0]).setAttribute('data-perkfolio-selected-filter','true');}
    let count=0, missed=0, detected=0; const failures=[];
    for(const host of hosts){
      const group=textOf(host.shadowRoot.querySelector('.list__header'));
      append(result,'p',group);
      const list=document.createElement('ul');result.append(list);
      for(const li of host.shadowRoot.querySelectorAll('ul > li')){
        if(!renderedComponent(li))continue;
        detected++; const {fields,error}=displayedRow(li);
        if(!fields){missed++; failures.push({row:detected,field:error});continue;}
        const row=document.createElement('li');list.append(row);
        for(const field of fields)append(row,'div',field);
        count++;
      }
    }
    // A partially understood list must not appear complete. Fail closed so
    // a bad capture cannot replace correct history or silently lose rows.
    if(missed || !count)return {page_type:'transaction_list',available:[],cardHints:hints,html:'',diagnostics:{transaction_rows_detected:detected,transaction_rows_parsed:count,failures},issue:'Some displayed United transaction rows could not be read. No activity was saved.'};
    for(const marker of markers)append(result,'p',marker);
    return {page_type:'transaction_list',available:['activity_capture'],cardHints:hints,count,diagnostics:{transaction_rows_detected:detected,transaction_rows_parsed:count,failures},html:result.innerHTML};
  }
  const componentPage=componentTransactionPage();
  if(componentPage)return componentPage;

  function regionName(el) {
    return (
      el.getAttribute("aria-label")?.trim() ||
      label([...el.querySelectorAll(heading)].find((h) => h.closest(regions) === el && visible(h)))
    );
  }
  function dataset(name) {
    if (/^(?:card identity|card details)$/i.test(name)) return "card_identity";
    if (/^(?:account balances|rewards balances)$/i.test(name)) return "account_snapshot";
    if (/^your earnings$/i.test(name)) return "earnings_summary";
    if (/^your redemptions$/i.test(name)) return "redemption_summary";
    if (/^(?:all transactions|transaction details|recent (?:points|miles|rewards) activity)$/i.test(name))
      return "activity_capture";
    return null;
  }
  const blocks = dialog
    ? [dialog]
    : [...main.querySelectorAll(regions)].filter((el) => {
        if (!visible(el) || !dataset(regionName(el))) return false;
        // On issuer pages a "Transaction details" heading may title the whole
        // account display. Collect its activity rows separately below.
        return !issuer || (el.hasAttribute("aria-label") && dataset(regionName(el)) !== "activity_capture");
      });
  const kinds = new Map(blocks.map((el) => [el, dialog ? "detail" : dataset(regionName(el))]));
  const headings = [...main.querySelectorAll(heading)].filter(visible);
  const hasTitle = (pattern) => headings.some((h) => pattern.test(label(h)));
  const group = /^(?:posted activity|current (?:&|and) pending activity)$/i;
  const recentTitle = /^recent (?:points|miles|rewards) activity$/i;
  const balanceTitle = /^(?:available|pending) (?:points|miles|rewards)$/i;
  const numeric = /^[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:\s*(?:points?|pts?|miles?))?$/i;
  const maskedCard = /(?:\.{3}|…|ending in\s+|[•*]{2,}\s*)\s*\d{4}\b/i;
  function add(el, kind) {
    if (el && !kinds.has(el) && !blocks.some((block) => block.contains(el))) {
      blocks.push(el);
      kinds.set(el, kind);
    }
  }
  // On issuer pages the same widgets can be divs with visible headings instead
  // of named regions. Select individual tiles, following lists and field rows.
  // Never widen an unsuccessful lookup to an entire authenticated container.
  if (issuer && !dialog) {
    const leaves = [...main.querySelectorAll("div,span,p,dt,dd,strong,small,label")].filter(
      (el) => !el.children.length && !el.closest('nav,aside,footer,form,[role="dialog"]') && visible(el),
    );
    for (const el of leaves) {
      if (
        !el.closest(heading) &&
        /^(?:your earnings|your redemptions|rewards activity|all transactions|transaction details|recent (?:miles|points|rewards) activity)$/i.test(
          label(el),
        )
      )
        headings.push(el);
    }
    const balances = leaves.filter((el) => balanceTitle.test(label(el)));
    const groupLabels = [...main.querySelectorAll("div,span,p,h2,h3,h4")].filter(el => visible(el) && group.test(label(el)) && ![...el.children].some(c => label(c) === label(el)));
    const lists = [...main.querySelectorAll('ul,ol,[role="list"],table')].filter(
      (el) =>
        visible(el) &&
        !el.closest("nav,aside,footer,form") &&
        el.querySelector('li,[role="listitem"],tbody tr'),
    );
    const listPage =
      lists.length &&
      (hasTitle(/^(?:transaction details|all transactions)$/i) || hasTitle(group) || groupLabels.length || lists.some(list => [...list.querySelectorAll('li,[role="listitem"],tbody tr')].some(row=>visible(row) && /\b[a-z]{3,9} \d{1,2}, \d{4}\b/i.test(label(row)) && /\b(?:pts?|points?|miles?)\b/i.test(label(row)))));
    if (
      !balances.length &&
      !listPage &&
      !hasTitle(
        /^(?:your earnings|your redemptions|rewards activity|recent (?:points|miles|rewards) activity)$/i,
      )
    )
      return null;
    for (const tile of balances) {
      // Retain the smallest labelled pair. A multi-card page must retain each
      // card's grouping; unidentified independent tiles are never merged.
      for (
        let box = tile.parentElement;
        box && box !== main && !box.matches("body");
        box = box.parentElement
      ) {
        if (box.querySelector("form,nav,aside") || box.querySelectorAll("*").length > 18) break;
        const parts = [...box.querySelectorAll("*")]
          .filter((el) => !el.children.length && visible(el))
          .map(label);
        if (parts.filter((s) => balanceTitle.test(s)).length > 1) break;
        if (parts.some((s) => numeric.test(s))) {
          add(box, "account_snapshot");
          break;
        }
      }
    }
    for (const el of leaves) {
      if (el.closest('li,tbody,[role="listitem"]')) continue;
      const text = label(el);
      if (text.length < 100 && maskedCard.test(text)) add(el, "card_identity");
    }
    for (const h of headings) {
      const name = label(h);
      if (/^your (earnings|redemptions)$/i.test(name)) {
        const kind = dataset(name);
        add(h, kind);
        // Only walk sibling rewards blocks; unrelated landmarks end the section.
        let marker = h;
        while (
          !marker.nextElementSibling &&
          marker.parentElement !== main &&
          marker.parentElement?.childElementCount === 1
        )
          marker = marker.parentElement;
        for (
          let el = marker.nextElementSibling;
          el && !el.matches(heading + "," + regions + ",main,nav,aside,form,footer");
          el = el.nextElementSibling
        ) {
          if (el.querySelector(heading + ",nav,aside,form") || !visible(el)) break;
          if (
            el.matches("dl,table") ||
            [...el.querySelectorAll("span,div,p,strong")].some(
              (n) => !n.children.length && visible(n) && numeric.test(label(n)),
            ) ||
            numeric.test(label(el)) ||
            /^(?:since |year to date)/i.test(label(el))
          )
            add(el, kind);
        }
      }
      if (recentTitle.test(name) || group.test(name)) {
        add(h, "activity_capture");
        let el = h.nextElementSibling;
        if (el && !el.matches('ul,ol,table,[role="list"]'))
          el = el.querySelector('ul,ol,table,[role="list"]');
        if (el && visible(el)) add(el, "activity_capture");
      }
    }
    if (listPage) {
      for (const el of groupLabels) add(el, "activity_capture");
      for (const list of lists) {
        const firstRow = list.querySelector('li,[role="listitem"],tbody tr');
        const sample = [...firstRow.querySelectorAll("span,div,p,td,strong")].filter(
          (n) => !n.children.length && visible(n),
        );
        if (sample.some((n) => /^[+−-]?[\d,.]+\s*(?:pts?|points?|miles?)$/i.test(label(n))))
          add(list, "activity_capture");
      }
      for (const el of [...leaves, ...main.querySelectorAll("button")]) {
        if (
          visible(el) &&
          /^(?:filter by|all activity|activity filter|see more transactions|load more(?: transactions)?|you['’]ve reached the end of your transaction details[.!]?)$/i.test(
            label(el),
          )
        ) {
          add(el, "activity_capture");
          if (
            /^(?:filter by|activity filter)$/i.test(label(el)) &&
            el.nextElementSibling &&
            visible(el.nextElementSibling) &&
            /^(?:all activity|purchases|transfers|redemptions|adjustments|bonuses|refunds)$/i.test(
              label(el.nextElementSibling),
            )
          )
            add(el.nextElementSibling, "activity_capture");
        }
      }
    }
    // Exact visible group/filter text can be inside buttons or nested wrappers.
    // Preserve the labels even if they are not leaf nodes.
    if (listPage) {
      for (const el of main.querySelectorAll('div,span,p,h2,h3,h4,button,[role="combobox"]')) {
        const t=label(el);
        if (visible(el) && !el.closest('li,[role="listitem"],tbody') &&
            /^(?:posted activity|current (?:&|and) pending activity|all activity|filter by|see more transactions|load more(?: transactions)?|you['’]ve reached the end of your transaction details[.!]?)$/i.test(t) &&
            ![...el.children].some(c=>label(c)===t)) add(el,'activity_capture');
      }
    }
    blocks.sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
  }
  // Card context belongs to the page header, not the activity list. Search
  // the rendered header before the first actual transaction row, including
  // headers outside main and text split across spans. Emit only masked endings
  // and recognized product labels, never the account holder or header text.
  const canonicalBalances = [];
  if (issuer && !dialog) {
    for (const el of main.querySelectorAll('span,div,p,dt,dd,label')) {
      const raw = label(el).replace(/\s*[?]$/, '');
      if (!visible(el) || !balanceTitle.test(raw) || [...el.children].some(c=>visible(c)&&balanceTitle.test(label(c)))) continue;
      for(let box=el.parentElement;box&&box!==main;box=box.parentElement){
        if(box.querySelectorAll('*').length>40 || box.querySelector('form,nav,aside')) break;
        const text=label(box);
        if ((text.match(/(?:available|pending) (?:points|miles|rewards)/gi)||[]).length!==1) break;
        const values=[...box.querySelectorAll('span,div,p,strong,dd')].filter(n=>visible(n)&&numeric.test(label(n))&&![...n.children].some(c=>visible(c)&&numeric.test(label(c)))).map(label);
        if(values.length===1){canonicalBalances.push([raw,values[0]]);break;}
        if(values.length>1)break;
      }
    }
  }
  const headerHints = [];
  if (issuer && !dialog) {
    const product = /\b(Ink Business Preferred|Ink Business Unlimited|Ink Business Cash|Sapphire Preferred|Sapphire Reserve|Freedom Unlimited|Freedom Flex|United(?:℠|®)? Explorer)(?: Card)?\b/i;
    const mask = /(?:\.\s*\.\s*\.|…|ending\s+in\s+|[•*]{2,}\s*)\s*(\d{4})\b/gi;
    const found = new Map();
    const firstRow = blocks.filter(b => kinds.get(b) === "activity_capture")
      .flatMap(b => [...b.querySelectorAll('li,[role="listitem"],tbody tr')])
      .find(el => visible(el) && /\b(?:pts?|points?|miles?)\b/i.test(label(el)));
    const renderedHeader = el => {
      if (!el || el.closest('li,[role="listitem"],tbody,footer,aside,form,[role="dialog"],[role="listbox"],[role="option"],[hidden],[aria-hidden="true"]')) return false;
      // Header/toolbar components can be inside nav. Only allow visible,
      // bounded masked identity text; never project the navigation itself.
      if (el.getClientRects().length === 0 && getComputedStyle(el).display !== 'contents') return false;
      for (let n=el; n; n=n.parentElement) {
        const css=getComputedStyle(n);
        if (css.display==='none'||css.visibility!=='visible'||css.opacity==='0'||css.contentVisibility==='hidden'||n.matches('[hidden],[inert],[aria-hidden="true"]')) return false;
      }
      return true;
    };
    // Chase Angular header lives outside octagon-root/main. Prefer its dedicated masked card region.
    const dedicated = [...document.querySelectorAll('nav-bar .card-art-nav-bar, .card-art-nav-bar')].filter(renderedHeader);
    // The masked identity may be a sibling of the main content, or inside an
    // open navigation component. Read only visible identity-specific regions.
    const navRoots = [...document.querySelectorAll('nav-bar,mds-navigation-bar')]
      .filter(el=>el.shadowRoot && renderedComponent(el));
    for(const host of navRoots)for(const el of host.shadowRoot.querySelectorAll('.card-art-nav-bar,.navigation-bar__page-name,[role="heading"]')) {
      if(renderedComponent(el))dedicated.push(el);
    }
    for (const el of dedicated) {
      const text = (el.innerText || '').normalize('NFKC').replace(/\s+/g,' ').trim();
      if (text.length > 160) continue;
      for (const m of text.matchAll(mask)) found.set(m[1], product.exec(text)?.[1] ?? found.get(m[1]) ?? null);
    }
    for (const el of found.size ? [] : document.querySelectorAll('header,h1,h2,h3,h4,[role="heading"],div,span,p,small,strong,button')) {
      if (!renderedHeader(el) || (firstRow && (el.contains(firstRow) || (!el.closest('header,[role="banner"]') && !(el.compareDocumentPosition(firstRow) & Node.DOCUMENT_POSITION_FOLLOWING))))) continue;
      const text=(el.innerText ?? '').normalize('NFKC').replace(/\s+/g,' ').trim();
      if (!text || text.length > 160 || /^(?:to|from|destination|source)\b/i.test(text) || /\bTICKET\b/i.test(text)) continue;
      for (const m of text.matchAll(mask)) {
        const name=product.exec(text)?.[1] ?? null;
        found.set(m[1], name ?? found.get(m[1]) ?? null);
      }
    }
    for (const [ending,name] of found) {
      const hints=['Card ending in '+ending];
      if(name) hints.push(name);
      headerHints.push(hints);
    }
  }
  // United renders the earnings chart legend as a table inside a web
  // component. Read only displayed row header/value pairs in the relevant
  // summary region, including open shadow roots and slotted text. Never use
  // data-values attributes (which can contain undisplayed component data).
  const chartRows = new Map();
  const chartDiagnostics={chart_rows_detected:0,chart_rows_parsed:0,chart_failures:[]};
  // Both approved Chase origins can host the miles UI. Do not key parsing
  // to one hostname. Anchor chart rows to the displayed summary headings.
  if (issuer && !dialog && canonicalBalances.some(([name])=>/miles/i.test(name))) {
    const chartRowSelector='tr.data-table-for-chart__row';
    const summaryHeading=/^(?:your earnings|your redemptions|transaction details|recent (?:points|miles|rewards) activity)$/i;
    // Layout-only check for chart components: aria-hidden can mark a visual
    // presentation table, and display:contents hosts have no client rectangle.
    function chartVisible(el,requireBox=false) {
      if(!el || (requireBox && !el.getClientRects().length))return false;
      for(let n=el;n;n=n.parentElement||n.getRootNode()?.host||null){
        const css=getComputedStyle(n);
        if(n.matches('script,style,template,[hidden],[inert],.accessible-text,input,textarea,iframe')||css.display==='none'||css.visibility!=='visible'||css.opacity==='0'||css.contentVisibility==='hidden'||(css.clipPath&&css.clipPath!=='none')||(css.clip&&css.clip!=='auto'))return false;
      }
      return true;
    }
    function scanChart(container){
      const rows=[],seen=new Set();
      function walk(el){
        if(seen.has(el)||!chartVisible(el))return;
        seen.add(el);
        if(el.matches(chartRowSelector)){if(chartVisible(el,true))rows.push(el);return;}
        if(el.matches('mds-list,ul,ol,form,nav,aside,footer,[role="dialog"]'))return;
        const children=el.localName==='slot'?el.assignedElements({flatten:true}):el.shadowRoot?el.shadowRoot.children:el.children;
        for(const child of children)walk(child);
      }
      walk(container);return rows;
    }
    const usedRows=new Set();
    chartDiagnostics.visible_chart_rows_on_page=scanChart(main).length;
    for(const h of [...new Set(headings)]) {
      const kind=dataset(label(h));if(!['earnings_summary','redemption_summary'].includes(kind))continue;
      // Search the smallest containing summary panel. The heading may be
      // in a wrapper with other children; don't require sibling adjacency.
      let found=[];
      for(let panel=h.parentElement;panel && panel!==document.body;panel=panel.parentElement){
        if(headings.some(other=>other!==h && panel.contains(other) && summaryHeading.test(label(other)) && label(other)!==label(h)))break;
        found=scanChart(panel);if(found.length)break;
        if(panel===main)break;
      }
      if(!found.length)continue;
      const rows=[];
      for(const tr of found){
        if(usedRows.has(tr))continue;usedRows.add(tr);chartDiagnostics.chart_rows_detected++;
        const th=tr.querySelector('th[scope="row"],th'),td=tr.querySelector('td');
        const name=chartVisible(th,true)?textOf(th):'',value=chartVisible(td,true)?textOf(td):'';
        if(name&&name.length<=500&&/^[+−-]?[\d,]+(?:\.\d+)?\s+miles?$/i.test(value)&&! /\b(?:password|access token|membership number|account number)\b/i.test(name)){
          rows.push([sanitizeDisplayed(name),value]);chartDiagnostics.chart_rows_parsed++;
        }else chartDiagnostics.chart_failures.push({section:kind,row:chartDiagnostics.chart_rows_detected,field:!name?'label':'reward'});
      }
      if(rows.length && rows.length===found.length)chartRows.set(kind,rows);
    }
  }
  const available = [...new Set(kinds.values())];
  if (!available.some((k) => k !== "card_identity")) return null;
  const explicitHeader=[...document.querySelectorAll('nav-bar mds-navigation-bar[page-name]')].map(e=>e.getAttribute('page-name')).filter(Boolean);
  const routeHome=issuer && /\/home\/?$/i.test(location.pathname);
  const page = dialog
    ? "transaction_detail"
    : issuer
      ? routeHome ? "rewards_home" : explicitHeader.some(t=>/^rewards activity$/i.test(t)) || hasTitle(/^rewards activity$/i) || (available.includes("earnings_summary") && !hasTitle(recentTitle))
        ? "rewards_summary"
        : hasTitle(/^(?:all transactions|transaction details)$/i) && !hasTitle(recentTitle)
          ? "transaction_list"
          : available.includes("account_snapshot")
            ? "rewards_home"
            : "transaction_list"
      : /homepage/i.test(expectedTitle)
        ? "rewards_home"
        : /rewards activity/i.test(expectedTitle)
          ? "rewards_summary"
          : "transaction_list";
  const info = { page_type: page, available };
  if(page==='rewards_home')return {...info,available:[],cardHints:[],html:''};
  if (mode === "detect") {
    // On opening, return only card endings, program cues and the number of visible rows.
    const identityBlocks = dialog
      ? []
      : blocks.filter((el) => ["card_identity", "account_snapshot"].includes(kinds.get(el)));
    const cardHints = identityBlocks.map((block) => {
      const hints = [];
      for (const el of [block, ...block.querySelectorAll("p,span,dt,div")]) {
        if (el.children.length || !visible(el)) continue;
        const text = label(el),
          ending = text.match(/(?:\.{3}|…|ending in\s+|[•*]{2,}\s*)(\d{4})\b/i);
        if (ending) hints.push("Card ending in " + ending[1]);
        if (/^(?:available|pending) (?:points|miles)$/i.test(text)) hints.push(text);
        if (ending && /^(?:Ink Business Preferred|Sapphire Preferred|United Explorer)\s*\(/i.test(text))
          hints.push(text.split("(")[0].trim());
      }
      return hints;
    });
    const count = blocks
      .filter((el) => kinds.get(el) === "activity_capture")
      .reduce(
        (n, el) => n + [...el.querySelectorAll('li,[role="listitem"],tbody tr')].filter(visible).length,
        0,
      );
    return { ...info, cardHints: [...headerHints, ...cardHints], count };
  }
  if (mode !== "capture") return null;

  const privateLabel =
    /\b(?:member(?:ship)?|mileageplus|loyalty|account|credit card|card)(?:®)?\s*(?:number\b|no\b|#|id\b)|\b(?:password|passcode|MFA code|access token|cookie)\b/i;
  const allowedTags = new Set(
    "article section h1 h2 h3 h4 div span p li ul ol table tbody tr td th dl dt dd".split(" "),
  );
  let length = 0,
    skipValue = false;
  const privateNodes = new Set();
  for (const block of blocks) {
    for (const field of block.querySelectorAll("span,dt,th,label,p,div")) {
      if (field.children.length || !visible(field) || !privateLabel.test(label(field))) continue;
      privateNodes.add(field);
      // Label-only fields may wrap the value in several spans. Skip the whole
      // sibling value, even where the label itself is nested in a wrapper.
      if (!/(?:number|no\.?|#|id|token|password|passcode|code|cookie)\s*:?$/i.test(label(field))) continue;
      let wrapper = field;
      while (
        wrapper !== block &&
        !wrapper.nextElementSibling &&
        wrapper.parentElement?.childElementCount === 1
      )
        wrapper = wrapper.parentElement;
      if (wrapper !== block && wrapper.nextElementSibling) privateNodes.add(wrapper.nextElementSibling);
      else privateNodes.delete(field); // streaming label/value fallback below
    }
  }
  // A balance panel can also contain unrelated financial figures. Project only
  // card context and adjacent balance values, preserving their displayed order.
  function cardText(block) {
    const allowed = new Set();
    const items = [block, ...block.querySelectorAll("*")].filter(
      (el) => !el.children.length && visible(el) && !privateNodes.has(el),
    );
    for (const [i, el] of items.entries()) {
      const value = label(el);
      if (
        maskedCard.test(value) ||
        /^(?:chase )?ultimate rewards$|^united mileageplus$|^(?:ink business preferred|sapphire preferred|united explorer)(?: card)?$/i.test(
          value,
        )
      )
        allowed.add(el);
      if (/^card product(?: name)?:?$/i.test(value) && items[i + 1] && label(items[i + 1]).length < 90) {
        allowed.add(el);
        allowed.add(items[i + 1]);
      }
      if (!balanceTitle.test(value)) continue;
      allowed.add(el);
      for (const neighbor of [el.previousElementSibling, el.nextElementSibling]) {
        if (!neighbor || !visible(neighbor) || !numeric.test(label(neighbor))) continue;
        for (const leaf of items) if (neighbor.contains(leaf)) allowed.add(leaf);
      }
      // A value and a label can each have their own anonymous wrapper.
      const wrapper = el.parentElement;
      if (wrapper && wrapper !== block && wrapper.childElementCount === 1) {
        for (const neighbor of [wrapper.previousElementSibling, wrapper.nextElementSibling]) {
          if (neighbor && visible(neighbor) && numeric.test(label(neighbor))) {
            for (const leaf of items) if (neighbor.contains(leaf)) allowed.add(leaf);
          }
        }
      }
    }
    return allowed;
  }
  function project(el, permittedText) {
    if (privateNodes.has(el) || !visible(el)) return null;
    if (
      el.matches(regions) &&
      !blocks.includes(el) &&
      (el.hasAttribute("aria-label") || el.querySelector(heading))
    )
      return null;
    // Nested named regions are projected independently and never copied twice.
    if (el.matches('[data-list-header-type]') && group.test(label(el))) { const p=document.createElement('p');p.textContent=label(el);return p; }
    const tag = el.localName;
    const copy = document.createElement(allowedTags.has(tag) ? tag : "span");
    const role = el.getAttribute("role");
    if (["dialog", "list", "listitem", "heading", "row"].includes(role)) copy.setAttribute("role", role);
    if (el === dialog) copy.setAttribute("role", "dialog");
    for (const child of el.childNodes) {
      if (child.nodeType === Node.ELEMENT_NODE) {
        if (blocks.includes(child) && !(kinds.get(el)==='activity_capture' || el.closest('ul,ol,[role="list"]'))) continue;
        const item = project(child, permittedText);
        if (item) copy.append(item);
      } else if (child.nodeType === Node.TEXT_NODE) {
        if (permittedText && !permittedText.has(el)) continue;
        const text = child.data.trim();
        if (!text) continue;
        if (skipValue) {
          skipValue = false;
          continue;
        }
        if (privateLabel.test(text)) {
          skipValue = /(?:number|no\.?|#|id|token|password|passcode|code|cookie)\s*:?$/i.test(text);
          continue;
        }
        const safe = text
          .replace(
            /\b(UNITED(?: AIRLINES)?|AMERICAN(?: AIRLINES)?|SOUTHWEST?)\s*((?:016|001|526)(?: *\d){10})(?!\d)/gi,
            (_, carrier, ticket) => carrier + " TICKET ••••" + ticket.replaceAll(" ", "").slice(-4),
          )
          .replace(/https?:\/\/\S+/gi, "[URL removed]")
          .replace(/\b(?:\d[ -]?){12,18}\d\b/g, "[identifier removed]")
          .replace(/\b[A-Z]{2}\d{6}\b/gi, "[identifier removed]");
        length += safe.length;
        if (length > 500000) throw Error("Rewards capture exceeds the local size limit.");
        copy.append(document.createTextNode(safe));
      }
    }
    return copy.hasChildNodes() ? copy : null;
  }
  const result = document.createElement("div");
  if (!dialog) {
    const h = document.createElement("h1");
    h.textContent = {
      rewards_home: "Rewards homepage",
      rewards_summary: "Rewards Activity",
      transaction_list: "Transaction details",
    }[page];
    result.append(h);
  }
  if (!dialog) {
    for (const hints of headerHints) for (const text of hints) {
      const p = document.createElement("p"); p.textContent = text; result.append(p);
    }
  }
  const cardRegions = new Map();
  const summarySections = new Map();
  if (canonicalBalances.length && page==='rewards_summary') {
    const unique = new Map();
    for (const [name,value] of canonicalBalances) {
      if (!unique.has(name)) unique.set(name,new Set());
      unique.get(name).add(value);
    }
    // Only use canonical projection if both independent values are unambiguous.
    if (unique.size===2 && [...unique.values()].every(v=>v.size===1)) {
      const section=document.createElement('section');
      for(const [name,values] of unique){const tile=document.createElement('div');for(const text of [name,[...values][0]]){const p=document.createElement('p');p.textContent=text;tile.append(p);}section.append(tile);}
      result.append(section);
    } else canonicalBalances.length=0;
  } else canonicalBalances.length=0;
  const activityLists = blocks.filter(b=>kinds.get(b)==='activity_capture' && b.matches('ul,ol,table,[role="list"]'));
  // Filter control can live inside a form or custom widget; acquire only its displayed, allowlisted selected label, never form data.
  let canonicalFilter=false;
  if(page==='transaction_list') {
    const filterNames=/^(?:all activity|purchases|transfers|redemptions|adjustments|bonuses|refunds)$/i;
    const selections=new Set();
    for(const el of main.querySelectorAll('span,div,p,button,[role="combobox"],select')) {
      if(!rendered(el)||el.closest('li,[role="listitem"],[role="option"],[role="listbox"],[hidden],[aria-hidden="true"]'))continue;
      if(el.matches('select')) {const selected=el.selectedOptions[0];if(selected&&filterNames.test(selected.textContent.trim()))selections.add(selected.textContent.trim());continue;}
      const t=label(el);if(filterNames.test(t))selections.add(t);
    }
    if(selections.size===1){canonicalFilter=true;const p=document.createElement('p');p.textContent='Filter by';result.append(p);const q=document.createElement('p');q.setAttribute('data-perkfolio-selected-filter','true');q.textContent=[...selections][0];result.append(q);}
  }
  for (const block of blocks) {
    const kind=kinds.get(block);
    if(canonicalBalances.length && kind==='account_snapshot') continue;
    if(page==='rewards_summary' && kind==='activity_capture') continue;
    if(kind==='activity_capture' && activityLists.some(l=>l!==block&&l.contains(block)))continue;
    if(kind==='activity_capture' && canonicalFilter && /^(?:filter by|activity filter|all activity|purchases|transfers|redemptions|adjustments|bonuses|refunds)$/i.test(label(block)))continue;
    if(kind==='redemption_summary'||kind==='earnings_summary') {
      // Never let adjacent transaction containers become category rows.
      if(block.querySelector('ul[data-mds-list], [role="listitem"], li') && [...block.querySelectorAll('li,[role="listitem"]')].some(r=>/\b[a-z]{3,9} \d{1,2}, \d{4}\b/i.test(label(r))))continue;
    }
    skipValue = false;
    const limited = ["card_identity", "account_snapshot"].includes(kinds.get(block));
    const marker = kinds.get(block)==='activity_capture' && /^(?:posted activity|current (?:&|and) pending activity|all activity|filter by|see more transactions|load more(?: transactions)?|you['’]ve reached the end of your transaction details[.!]?)$/i.test(label(block));
    const copy = marker ? document.createElement('p') : project(block, limited ? cardText(block) : null);
    if (marker) copy.textContent=label(block);
    if (!copy) continue;
    if(kind==='earnings_summary'||kind==='redemption_summary') {
      if(!summarySections.has(kind)){const section=document.createElement('section');result.append(section);summarySections.set(kind,section);}
      summarySections.get(kind).append(copy);continue;
    }
    // Keep card tiles together when their native article/region supplies the
    // card ending. Emit only the individually selected pieces of that region.
    const owner = issuer && page === "rewards_home" && block.parentElement?.closest(regions);
    if (
      owner &&
      !blocks.includes(owner) &&
      blocks.some((b) => kinds.get(b) === "card_identity" && owner.contains(b)) &&
      blocks.some((b) => kinds.get(b) === "account_snapshot" && owner.contains(b))
    ) {
      if (!cardRegions.has(owner)) {
        const article = document.createElement("article");
        result.append(article);
        cardRegions.set(owner, article);
      }
      cardRegions.get(owner).append(copy);
    } else result.append(copy);
  }
  // United summary labels may live in sibling wrappers outside the generic
  // projection. Anchor each supplemental field to its own heading and stop
  // before another summary or activity panel. Read only explicit displayed fields.
  if(page==='rewards_summary' && canonicalBalances.some(([name])=>/miles/i.test(name))) {
    for(const h of [...new Set(headings)]) {
      const kind=dataset(label(h));if(!['earnings_summary','redemption_summary'].includes(kind))continue;
      let panel=h.parentElement, found=[];
      if(kind==='redemption_summary') {
        // Require an explicit numeric value directly after the heading, not
        // a value inferred from one of the redemption category rows.
        let marker=h;
        for(let depth=0;depth<3 && marker && !marker.nextElementSibling;depth++){if(marker.parentElement?.childElementCount!==1)break;marker=marker.parentElement;}
        const value=marker?.nextElementSibling;
        if(value && visible(value) && /^[+−-]?[\d,]+(?:\.\d+)? miles?$/i.test(label(value)))found=[label(value)];
        panel=null;
      }
      while(panel && panel!==document.body){
        if(headings.some(other=>other!==h&&panel.contains(other)&&/^(?:your earnings|your redemptions|transaction details)$/i.test(label(other))&&label(other)!==label(h)))break;
        const candidates=[...panel.querySelectorAll('span,div,p,strong')].filter(el=>visible(el)&&![...el.children].some(ch=>visible(ch)&&label(ch)===label(el)));
        const values=[...new Set(candidates.map(label).filter(t=>kind==='earnings_summary'?/^Since [A-Za-z]{3,9} \d{4} statement cycle$/i.test(t):/^[+−-]?[\d,]+(?:\.\d+)? miles?$/i.test(t)))];
        if(values.length===1){found=values;break;}if(values.length>1)break;
        if(panel===main)break;panel=panel.parentElement;
      }
      if(found.length!==1)continue;
      let section=summarySections.get(kind);
      if(!section && kind==='redemption_summary') {section=document.createElement('section');const heading=document.createElement('h2');heading.textContent='Your redemptions';section.append(heading);result.append(section);summarySections.set(kind,section);}
      if(section && !section.textContent.includes(found[0])){const p=document.createElement('p');p.textContent=found[0];section.append(p);}
    }
  }
  // Replace any duplicate chart-category projections with one canonical
  // table. Keep displayed total/period fields in their original section.
  if(page==='rewards_summary') for(const [kind,rows] of chartRows) {
    const section=summarySections.get(kind);
    if(!section) {chartDiagnostics.chart_failures.push({section:kind,field:'summary_section'});continue;}
    // Existing projection may already contain the same table in light DOM.
    // Drop that table only if its displayed labels match the chart rows.
    const names=new Set(rows.map(([name])=>name));
    for(const table of section.querySelectorAll('table')) {
      if([...table.querySelectorAll('th')].some(th=>names.has(th.textContent.replace(/\s+/g,' ').trim()))) table.remove();
    }
    const table=document.createElement('table'), body=document.createElement('tbody');
    for(const [name,value] of rows){const tr=document.createElement('tr'),th=document.createElement('th'),td=document.createElement('td');th.textContent=name;td.textContent=value;tr.append(th,td);body.append(tr);}
    table.append(body);section.append(table);
  }
  return { ...info, cardHints: headerHints, html: result.innerHTML, ...(page==='rewards_summary' && canonicalBalances.some(([name])=>/miles/i.test(name)) ? {diagnostics:chartDiagnostics}: {}) };
}

export async function activeRewards(mode, expected) {
  const current = async () => (await chrome.tabs.query({ active: true, lastFocusedWindow: true }))[0];
  const tab = await current();
  const title = approvedTitle(tab?.url);
  if (!title || !Number.isInteger(tab?.id)) return null;
  if (expected && (expected.tabId !== tab.id || expected.url !== tab.url))
    throw Error("The active page changed. Refresh the page preview.");
  const target = expected
    ? { tabId: tab.id, documentIds: [expected.documentId] }
    : { tabId: tab.id, frameIds: [0] };
  let frame;
  try {
    [frame] = await chrome.scripting.executeScript({
      target,
      world: "ISOLATED",
      func: title === "Chase financial activity" ? readFinancialActivity : readRenderedRewards,
      args: [tab.url, title, mode],
    });
  } catch {
    throw Error(
      "The browser could not read the selected rewards document. Reopen the toolbar popup and preview the page again.",
    );
  }
  const after = await current();
  if (
    !frame?.result ||
    frame.frameId !== 0 ||
    !frame.documentId ||
    (expected && expected.documentId !== frame.documentId) ||
    after?.id !== tab.id ||
    after.url !== tab.url
  )
    return null;
  return { ...frame.result, tabId: tab.id, url: tab.url, documentId: frame.documentId };
}

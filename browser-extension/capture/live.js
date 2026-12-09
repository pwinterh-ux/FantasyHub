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
    if (!["https://ultimaterewardspoints.chase.com", "https://chaseloyalty.chase.com"].includes(url.origin))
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
  const maskedCard = /(?:\(\s*(?:\.{3}|…)|ending in\s+|[•*]{2,}\s*)\d{4}\b/i;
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
    const groupLabels = leaves.filter((el) => group.test(label(el)));
    const lists = [...main.querySelectorAll('ul,ol,[role="list"],table')].filter(
      (el) =>
        visible(el) &&
        !el.closest("nav,aside,footer,form") &&
        el.querySelector('li,[role="listitem"],tbody tr'),
    );
    const listPage =
      lists.length &&
      (hasTitle(/^(?:transaction details|all transactions)$/i) || hasTitle(group) || groupLabels.length);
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
    blocks.sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
  }
  const available = [...new Set(kinds.values())];
  if (!available.some((k) => k !== "card_identity")) return null;
  const page = dialog
    ? "transaction_detail"
    : issuer
      ? hasTitle(/^(?:all transactions|transaction details)$/i) && !hasTitle(recentTitle)
        ? "transaction_list"
        : hasTitle(/^rewards activity$/i) ||
            (available.includes("earnings_summary") && !available.includes("account_snapshot"))
          ? "rewards_summary"
          : available.includes("account_snapshot")
            ? "rewards_home"
            : "transaction_list"
      : /homepage/i.test(expectedTitle)
        ? "rewards_home"
        : /rewards activity/i.test(expectedTitle)
          ? "rewards_summary"
          : "transaction_list";
  const info = { page_type: page, available };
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
    return { ...info, cardHints, count };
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
    const tag = el.localName;
    const copy = document.createElement(allowedTags.has(tag) ? tag : "span");
    const role = el.getAttribute("role");
    if (["dialog", "list", "listitem", "heading", "row"].includes(role)) copy.setAttribute("role", role);
    if (el === dialog) copy.setAttribute("role", "dialog");
    for (const child of el.childNodes) {
      if (child.nodeType === Node.ELEMENT_NODE) {
        if (blocks.includes(child)) continue;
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
  const cardRegions = new Map();
  for (const block of blocks) {
    skipValue = false;
    const limited = ["card_identity", "account_snapshot"].includes(kinds.get(block));
    const copy = project(block, limited ? cardText(block) : null);
    if (!copy) continue;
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
  return { ...info, html: result.innerHTML };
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
      func: readRenderedRewards,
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

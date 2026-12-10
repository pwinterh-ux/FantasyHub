// Read only rendered fields on the user's open card activity screen.
// Serialized into an isolated world; no issuer network calls or navigation.
export function readFinancialActivity(expectedURL) {
  if (location.href !== expectedURL || window !== window.top) return null;
  const origin = location.origin;
  if (
    origin !== "https://secure.chase.com" &&
    origin !== "http://127.0.0.1:8765"
  )
    return null;
  const visible = (el, box = true) => {
    if (!el || (box && !el.getClientRects().length)) return false;
    for (let n = el; n; n = n.parentElement || n.getRootNode()?.host || null) {
      const c = getComputedStyle(n);
      if (
        n.matches(
          '[hidden],[inert],script,style,template,iframe,.accessible-text,[role="listbox"],[role="option"]',
        ) ||
        c.display === "none" ||
        c.visibility !== "visible" ||
        c.opacity === "0" ||
        c.contentVisibility === "hidden" ||
        (c.clip && c.clip !== "auto") ||
        (c.clipPath && c.clipPath !== "none")
      )
        return false;
    }
    return true;
  };
  const text = (el) => (el?.innerText ?? "").replace(/\s+/g, " ").trim();
  if (
    [
      ...document.querySelectorAll(
        "input[type=password],input[autocomplete=one-time-code],input[autocomplete=cc-number],dialog[open],[role=dialog],[aria-modal=true]",
      ),
    ].some((e) => visible(e))
  )
    return null;
  const route = location.pathname + " " + location.hash;
  if (
    /(?:log[- ]?(?:in|on|out)|sign[- ]?(?:in|on|out)|checkout|authenticate|challenge|verification|transfermoney|makepayment|paymentconfirmation|profile|settings)/i.test(
      route,
    )
  )
    return null;
  const all = (root, selector) => {
    const found = [],
      seen = new Set();
    function walk(el) {
      if (seen.has(el) || !visible(el, false)) return;
      seen.add(el);
      if (el.matches(selector) && visible(el)) found.push(el);
      const children =
        el.localName === "slot"
          ? el.assignedElements({ flatten: true })
          : el.shadowRoot
            ? el.shadowRoot.children
            : el.children;
      for (const ch of children) walk(ch);
    }
    walk(root);
    return found;
  };
  // Require the narrow activity tile and either the displayed count or an explicit end marker.
  const tiles = [
    ...document.querySelectorAll(
      'mds-tile#ACTIVITY_Id,[data-testid="ACTIVITY_Id"],#ACTIVITY_Id',
    ),
  ].filter((e) => visible(e, false));
  if (tiles.length !== 1) return null;
  const tile = tiles[0];
  const counts = all(tile, '[data-testid="transactionCountMessage"]');
  const footers = all(
    tile,
    "#activity_messages_id,.activity-tile__footer-container",
  );
  const scopes = footers.length ? footers : [tile];
  const endPattern =
    /^you['’]ve reached the end of your account activity[.!]?$/i;
  const morePattern =
    /^(?:load|show|see|view) more(?: (?:transactions|activity))?$/i;
  const endMarker = scopes.some((root) =>
    all(root, "p,span,div").some((e) => endPattern.test(text(e))),
  );
  const moreVisible = scopes.some((root) =>
    all(root, 'button,a,[role="button"],mds-button').some((e) =>
      morePattern.test(text(e)),
    ),
  );
  const count =
    counts.length === 1
      ? /^(\d[\d,]*)\s+of\s+(\d[\d,]*)\s+transactions$/i.exec(text(counts[0]))
      : null;
  const loaded = count ? Number(count[1].replaceAll(",", "")) : null,
    total = count ? Number(count[2].replaceAll(",", "")) : null;
  const coverageDiagnostics = {
    loaded_count: loaded,
    available_count: total,
    end_marker: endMarker,
    more_available: moreVisible,
  };
  if (
    counts.length > 1 ||
    (!count && !endMarker) ||
    (!count && counts.length === 1 && !endPattern.test(text(counts[0]))) ||
    (count &&
      (!Number.isSafeInteger(loaded) ||
        !Number.isSafeInteger(total) ||
        loaded > total ||
        loaded > 5000)) ||
    (endMarker && (moreVisible || (count && loaded !== total))) ||
    (count && loaded === total && moreVisible)
  )
    return {
      page_type: "financial_transactions",
      issue:
        "Could not verify displayed transaction coverage. Nothing saved. Open diagnostics.",
      diagnostics: coverageDiagnostics,
    };
  // Personal cards use a navigation heading; business cards use a slotted
  // breadcrumb. Treat repeated instances of the same masked identity as one.
  const headers = all(
    document.body,
    'mds-navigation-bar#summary-navigation-bar .navigation-bar__page-name, #mds-navigation-bar-exp-heading, mds-navigation-bar#summary-navigation-bar, .breadcrumb mds-breadcrumb .breadcrumb-label, mds-breadcrumb#breadcrumb span[slot="select-slot"]',
  );
  const headerPattern = /^(.{1,100}?)\s*\((?:\.{3}|…|[•*]{2,})\s*(\d{4})\)$/;
  const headerCandidates = [];
  for (const h of headers) {
    const inner = h.shadowRoot?.querySelector(".navigation-bar__page-name");
    const t = (inner && visible(inner) ? text(inner) : text(h)).replace(
      /^Account:\s*/i,
      "",
    );
    const m = headerPattern.exec(t);
    if (m) {
      const name = m[1]
        .trim()
        .replace(
          /^(?:Chase )?Ink (Preferred|Unlimited|Cash)$/i,
          (_, type) => "Ink Business " + type,
        );
      headerCandidates.push({ name, last_four: m[2] });
    }
  }
  const distinct = [
    ...new Map(
      headerCandidates.map((x) => [
        x.name.toLowerCase() + "|" + x.last_four,
        x,
      ]),
    ).values(),
  ];
  // No header is not a parsing failure; the user can attribute validated rows.
  // Contradictory displayed account identities are not safe to override.
  if (distinct.length > 1)
    return {
      page_type: "financial_transactions",
      issue:
        "Conflicting displayed card headers. Open one card account before capture.",
      diagnostics: { card_headers: distinct.length },
    };
  const header = distinct[0] ?? null;
  const safe = (s) =>
    s
      .replace(
        /\b(UNITED(?: AIRLINES)?|AMERICAN(?: AIRLINES?)?|SOUTHWES(?:T)?)\s*((?:016|001|526)(?: *\d){10})(?!\d)/gi,
        (_, a, b) => a + " TICKET ••••" + b.replaceAll(" ", "").slice(-4),
      )
      .replace(/https?:\/\/\S+/gi, "[URL removed]")
      .replace(/\b(?:\d[ -]?){12,18}\d\b/g, "[identifier removed]")
      .replace(/\b[A-Z]{2}\d{6}\b/gi, "[identifier removed]");
  const rows = all(tile, "tr.mds-activity-table__row");
  const compact = new Map(),
    wide = [];
  let failures = [];
  const val = (cell) => {
    if (!cell) return "";
    const btn = cell.querySelector('button[name="transactionCategory"]');
    if (btn && visible(btn)) return text(btn);
    const displayed = cell.querySelector(
      ".mds-activity-table__row-value--text",
    );
    if (
      displayed?.children.length === 1 &&
      displayed.firstElementChild.matches(".accessible-text")
    )
      return ""; // grouped date, inherit previous visible date
    if (displayed) {
      const visual = displayed.querySelector('.mds-pl-3 [aria-hidden="true"]');
      if (visual && visible(visual)) return text(visual);
    }
    return text(displayed || cell);
  };
  for (const r of rows) {
    const cells = [...r.children].filter((e) => e.matches("th,td"));
    const k = text(cells[0]).toLowerCase();
    if (r.classList.contains("mds-activity-table__row--compact")) {
      // Index is only a grouping key within this displayed table. Never exported as identity.
      const owner = r.closest("tbody"),
        key = r.getAttribute("data-index");
      if (!owner || key == null) {
        failures.push({ row: rows.indexOf(r) + 1, field: "row_structure" });
        continue;
      }
      if (!compact.has(owner)) compact.set(owner, new Map());
      const groups = compact.get(owner);
      if (!groups.has(key)) groups.set(key, {});
      const fields = groups.get(key);
      if (["date", "description", "category", "amount"].includes(k))
        fields[k] = val(cells[1]);
    } else if (cells.length >= 4) {
      const table = r.closest("table");
      // Actual desktop MDS rows have one date th, a merchant td, a selected
      // category td, a right-aligned amount td, and a navigation td. Headers
      // may reside in another table or component; don't require a local thead.
      if (r.classList.contains("mds-activity-table__row--relaxed")) {
        const d = cells.find((c) =>
          c.matches("th.mds-activity-table__row-header"),
        );
        const m = cells.find(
          (c) =>
            c.matches('td[lang],td[id$="-column1"]') &&
            c.querySelector(".mds-activity-table__row-value--text"),
        );
        const cat = cells.find(
          (c) =>
            c.matches(
              "td.mds-activity-table__row-value--select,td.mds-activity-table__row-value--select-empty",
            ) || c.querySelector('button[name="transactionCategory"]'),
        );
        const amt = cells.find(
          (c) =>
            c.matches(
              'td.mds-activity-table__row-value--right,td[id$="-column3"]',
            ) &&
            c !== cat &&
            /^[-−]?\$/.test(val(c)),
        );
        // Missing fields must count as failed rows, not disappear from the count.
        wide.push({
          table,
          date: val(d),
          description: val(m),
          category: val(cat),
          amount: val(amt),
        });
      } else {
        const head = [
          ...(table?.querySelectorAll(
            "thead tr:last-child th,thead tr:last-child td",
          ) ?? []),
        ].map((e) => text(e).toLowerCase());
        const index = (re) => head.findIndex((x) => re.test(x));
        const di = index(/^(?:transaction )?date$/),
          mi = index(/^description$/),
          ci = index(/^category$/),
          ai = index(/^amount$/);
        if ([di, mi, ci, ai].every((i) => i >= 0))
          wide.push({
            table,
            date: val(cells[di]),
            description: val(cells[mi]),
            category: val(cells[ci]),
            amount: val(cells[ai]),
          });
        else if (
          r.hasAttribute("data-index") ||
          r.querySelector('a[data-type="navigation"]')
        )
          failures.push({ row: rows.indexOf(r) + 1, field: "row_structure" });
      }
    } else if (
      r.classList.contains("mds-activity-table__row--relaxed") ||
      r.hasAttribute("data-index")
    )
      failures.push({ row: rows.indexOf(r) + 1, field: "row_structure" });
  }
  const fields = compact.size
    ? [...compact.values()].flatMap((g) => [...g.values()])
    : wide;
  const records = [];
  let lastDate = "",
    priorTable = null;
  for (const [i, x] of fields.entries()) {
    if (x.table !== priorTable) {
      lastDate = "";
      priorTable = x.table;
    }
    const d = x.date || (!compact.size ? lastDate : "");
    if (x.date) lastDate = x.date;
    const date = /^[A-Za-z]{3,9} \d{1,2}, \d{4}$/.test(d)
      ? new Date(d + " 00:00:00 GMT")
      : null;
    const dollars = /^([−-]?)\$\s*(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{2}))?$/.exec(
      x.amount ?? "",
    );
    if (
      !date ||
      !Number.isFinite(+date) ||
      date.getUTCDate() !== Number(d.split(" ")[1]?.replace(",", "")) ||
      !x.description ||
      !dollars
    ) {
      failures.push({
        row: i + 1,
        field:
          !date || !Number.isFinite(+date)
            ? "date"
            : !x.description
              ? "description"
              : !dollars
                ? "amount"
                : "date",
      });
      continue;
    }
    const description = safe(
      x.description.replace(/\s+Pay Over Time eligible.*$/i, ""),
    );
    const shown =
      (dollars[1] ? "-" : "") +
      dollars[2].replaceAll(",", "") +
      "." +
      (dollars[3] ?? "00");
    const category = x.category && x.category !== "—" ? safe(x.category) : null;
    const payment =
      /^(?:automatic payment|payment\b|online payment|autopay)/i.test(
        description,
      ) && shown.startsWith("-");
    const fee =
      /\b(?:annual (?:membership )?fee|interest charge|late fee|foreign transaction fee)\b/i.test(
        description,
      ) && !shown.startsWith("-");
    // A negative amount is not enough to distinguish a refund from a statement credit.
    const kind = payment
      ? "payment"
      : fee
        ? "fee"
        : shown.startsWith("-")
          ? "unknown_credit"
          : Number(shown) > 0 &&
              category &&
              !/fees & adjustments/i.test(category)
            ? "purchase"
            : "unknown";
    records.push({
      transaction_date: date.toISOString().slice(0, 10),
      post_date: null,
      description,
      issuer_category: category,
      displayed_amount: shown,
      original_amount: shown.startsWith("-")
        ? shown.slice(1)
        : Number(shown) === 0
          ? "0.00"
          : "-" + shown,
      kind,
      classification_source: "displayed_fields_inference",
    });
  }
  const diagnostics = {
    ...coverageDiagnostics,
    card_headers: distinct.length,
    rows_detected: fields.length,
    rows_parsed: records.length,
    failures: failures.slice(0, 30),
  };
  if (
    failures.length ||
    records.length > 5000 ||
    (!count && !records.length) ||
    (count && records.length !== loaded)
  )
    return {
      page_type: "financial_transactions",
      issue:
        "Displayed transaction count did not match parsed records. Nothing saved. Open diagnostics.",
      diagnostics,
    };
  return {
    page_type: "financial_transactions",
    financial: {
      header:
        /^(?:Chase )?(?:Ink Business (?:Preferred|Unlimited|Cash)|Sapphire (?:Preferred|Reserve)|Freedom (?:Unlimited|Flex)|United(?:℠|®|SM)? Explorer(?: Card)?)$/i.test(
          header?.name ?? "",
        )
          ? header.name
          : "",
      last_four: header?.last_four ?? null,
      record_count: records.length,
      loaded_count: loaded,
      available_count: total,
      completeness:
        endMarker || (count && loaded === total)
          ? "complete_displayed_selection"
          : "more_records_available",
      oldest_date: records.map((r) => r.transaction_date).sort()[0] ?? null,
      newest_date:
        records
          .map((r) => r.transaction_date)
          .sort()
          .at(-1) ?? null,
      records,
    },
    diagnostics,
  };
}

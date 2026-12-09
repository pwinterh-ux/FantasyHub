# Perkfolio Connect

A private Chrome and Edge extension for reviewing rewards information supplied by a household member. Version 0.1 reads local samples, pasted content, and selected text or HTML files. It supports Chase Ultimate Rewards points and Chase issuer-reported United MileagePlus miles.

## Install and try it

1. Check out the PR branch. Open `chrome://extensions` in Chrome or `edge://extensions` in Edge. Enable **Developer mode**, choose **Load unpacked**, and select this `browser-extension` directory containing `manifest.json`. Use Chromium 102 or later. No build is required.
2. Pin **Perkfolio Connect** and open it. Under **Sample dataset**, choose **Household · Account balances**. Check all three card choices and select **Capture account snapshots**.
3. Return to **Capture** and choose a card's activity sample. The preview shows the detected program, ending, record count, completeness and destination card. Check the selection before saving. Choose **Create a separate session card** for another household card with the same identifying fields. The suffix in the card selector identifies that local session card.
4. For your own authorized material, open **Paste content or open a file**. Paste sanitized HTML or English activity text and choose **Preview content**, or select a local file. Supply only the rewards fragment, with visible field labels. For activity text, include one merchant and its displayed fields per entry, and keep section headings on separate lines. Manually load any additional records before supplying a full list.
5. In **Session**, inspect the per-card totals, date coverage and validation messages. Expand **Review captured fields** for the exact observations, timestamps and unresolved details. Choose a card or the entire session for JSON. Select one card for compatible rewards text. **Download session diagnostics** exports counts for the whole session.
6. **Remove card** discards one card. **Clear session** and **New session** discard all captures after confirmation. Export first if you need a copy. Browser restart, extension reload, disable or removal clears Chrome session storage. Previously downloaded files and clipboard contents are controlled by the user.

![Preview of a synthetic Ink Preferred capture](docs/capture.png)
![Review of a synthetic United Explorer capture](docs/session.png)

## Architecture and input boundary

| Area | Responsibility |
| --- | --- |
| `popup/` | Input selection, contextual actions, review, copy and download. Reuses the Perkfolio mark and palette. |
| `capture/adapters.js` | Per-source enable flags and local acquisition for bundled fixtures, user-selected files and paste. |
| `capture/input.js` | Parses supplied markup into an inert template. Extracts visible text nodes, excludes scripts, forms' input values and explicitly hidden content, and masks recognizable private identifiers. Never renders supplied HTML. |
| `parsers/` | Classifies supplied content and reads shared Chase list, summary, balance and detail layouts using roles, headings, labels and relative structure. No Chrome API dependency. |
| `capture/session.js` | Atomic card selection, snapshot replacement, row identity, enrichment and local session state. The popup serializes storage updates with a Web Lock. |
| `core/` | Decimal-string arithmetic with scaled integers and capture-level validation. |
| `export/` | Versioned JSON schema, rich export, legacy text projection and count-only diagnostic. |

The manifest requests only `storage`. The popup fetches packaged fixture files from its own origin. Data stays in `chrome.storage.session` until explicitly copied or downloaded. Files in `local-captures/` and `downloads/`, and the default export filenames, are gitignored. Keep other personal inputs outside the repository. The diagnostics omit descriptions, references, card endings, account values, dates and session identifiers. Treat normal JSON and text downloads as financial records.

The parser's entry point accepts content and a source label. A future authorized input adapter can call the same interface. v0.1 has no host permissions, active-tab permission, content scripts, background worker, bank requests, or live-page adapter.

### Issuer access

Chase's public Terms of Use were reviewed December 9, 2026. They prohibit unauthorized use, including software or manual processes designed to circumvent access controls or use limits. Their copyright provision permits personal downloads and printouts subject to retaining applicable notices and otherwise restricts copying, storage and distribution. Other agreements can also apply. The public terms do not establish permission for extension-based extraction from authenticated rewards pages. Account-specific and program agreements, the permissible access method, and any required issuer approval remain unresolved. [Chase Terms of Use](https://www.chase.com/digital/resources/terms-of-use)

## JSON contract and validation

The authoritative contract is [session.schema.json](export/session.schema.json), JSON Schema Draft 2020-12, version `1.0`. Whole-session and single-card exports share the same envelope. Monetary and reward values use decimal strings, including negatives and fractions. Null means the displayed value was unavailable. A missing dataset is null, while a captured empty list has a record count of zero.

- **Identity.** Each session and card has its own UUID. The card carries issuer, product, last four, program and unit. The confirmed session card supplies attribution when a modal is unlabelled. Cross-card conflicts block capture. A business cardholder's name is insufficient evidence for a product. Unknown fields stay null.
- **Snapshots and summaries.** Each dataset records source, page type, parser version and capture time. Balances use issuer-reported scope, including on United cards. Earnings and redemptions retain their own totals, categories, descriptions and period labels. A month-level statement-cycle label has no exact start date. The parent card identifies the currency. Zero categories and reported totals are retained.
- **Activity.** Each supplied row is an occurrence with its own ID, sanitized issuer text, amount, unit, multiplier, date, normalized type, original type label and issuer group. Signed internal transfers, partner transfers and other movements have separate totals. No household points-and-miles aggregate is calculated. Net movement includes all known signed rewards in that currency.
- **History.** Complete available history requires a full list, All activity, the end marker, and no Load More control. Recent lists are previews, and filtered lists report filtered coverage. Dates are the oldest and newest observed dates. Neither an approximately 100-day window nor lifetime coverage is assumed.
- **Recapture.** The newest activity capture is the current dataset. An identical recapture preserves row IDs and detail. Appended lists retain unique exact row matches. If replacing a list would drop an occurrence or lose an enriched ambiguous match, the previous capture is retained in `previous_activity_captures`. Earlier snapshots are excluded from current totals. Balances and period summaries use latest-capture replacement.
- **Detail.** Matching is card-scoped and requires description, date and rewards, with agreement on other shared financial fields. A unique match receives the issuer's detail and components. A detail with no confident match, several candidates or a conflicting prior detail stays in `unresolved_enrichments`. Review those in JSON. To retry a detail acquired before its list, supply the detail again after capturing the list. No transfer pairing, household balance change, inferred partner miles, or bonus classification is performed.
- **Validation.** Counts, spending and rewards include only the displayed values. Missing amounts can make totals partial. Missing rewards values/currency are errors. Warnings identify missing dates or context, incomplete history, similar rows, unmatched details, and discrepancies. Category sums are compared exactly. Component sums and amount × reported rate allow an absolute difference of 0.02 reward units. Differences support review. No equality is expected between annual earnings, a balance snapshot and activity-window totals. Rich JSON remains available for investigating captures with errors.

### Existing Perkfolio text import

Select one card and use **Copy text** or **Download rewards text**. In Perkfolio choose that card's **Match rewards → Preview matches** flow. Review the preview before importing. The extension uses the English merchant, date, optional earn rate, signed rewards with currency and dollar-amount layout read by the existing Chase importer. The browser acceptance suite sends exported text through the actual Python parser.

Text expresses one current activity list. Card identity, snapshots, categories, completeness, historical captures, occurrence IDs, post dates, component splits, issuer statuses, order references, counterparties, exact partner information and unresolved enrichments are carried by JSON. The existing app interprets Current & pending as pending evidence. JSON preserves the original group separately from any explicit modal status. Known airline ticket descriptions are masked while row occurrences remain separate. The clipboard importer may further normalize descriptions, classify bonuses, and require confirmation for similar observations.

The existing parser limits a paste to 100 rows / 32,000 characters, two decimal places for amounts and rewards, and four for earn rate. The extension refuses text export for out-of-contract data such as missing dates, required amounts or unsupported precision. Keep the JSON in those cases. Production import and reconciliation remain owned by Perkfolio. [Existing accounting and import behavior](../docs/perkfolio-rewards-accounting.md)

## Run the tests

From the repository root, use the application's Python environment. Extension test dependencies are development-only. Install Chromium and set `CHROMIUM` to the executable if it is outside PATH.

```sh
python -m pip install -r requirements.txt
python -m pip install pytest playwright jsonschema
python -m pytest -q browser-extension/tests/acceptance.py
python -m pytest -q tests/test_perkfolio*.py
python -m pytest -q
```

The default extension suite runs the actual popup and modules in Chromium on a temporary loopback origin with a test storage substitute. For a separate unpacked-extension run on a machine that allows developer extensions, use the following command with an extension-capable Chromium build. It uses a temporary profile and the real Chrome storage API.

```sh
CONNECT_UNPACKED=1 python -m pytest -q browser-extension/tests/acceptance.py
```

## Owner validation checklist

- [ ] Load the multi-card balance sample. Confirm three separate cards, Ink pending **0** and United pending **973 miles**. Close and reopen the toolbar popup. Check session persistence.
- [ ] Capture **Ink Preferred · Earnings summary**. Verify six categories including both zeros, **116,128 points**, and a preview-only list. Capture **Ink Preferred · Activity** twice. Expect eight rows, **$842.27**, **3,551.35 purchase points**, **−4,852 transfer points**, and **−1,300.65 net points**. Check the full-list coverage.
- [ ] Capture Ink's purchase and internal-transfer details. Verify two Comcast components, separate transaction/post dates and the synthetic transfer's Complete status and destination ending. Recapture the list and check that the enriched count stays two.
- [ ] Capture Sapphire activity and both of its details. Verify one **207.42-point** dining component, the incoming **4,852** transfer under Current & pending, and the outgoing **257,000** partner transfer. Check the United partner description and reference in JSON.
- [ ] Capture United activity and its purchase detail. Verify fifteen rows, twelve distinct sample United descriptions, **$838.92**, **973.32 purchase miles**, one Shutterfly component and the separate **973-mile** pending balance. Review the similar-record warning.
- [ ] On a temporary copy of an activity fixture, replace the end marker with **See more transactions**, then change **All activity** to **Purchases**. Verify the two different completeness results. Restore the full fixture. Remove a card heading from a modal and confirm that a card must be selected. Duplicate a matching row and verify unresolved detail.
- [ ] Export one card and the entire session. Check per-card units, JSON fields, text in the existing Perkfolio preview, and the count-only diagnostic. Remove one card, start a new session, then verify clearing and reopening the popup.

## Limits and next milestone

The fixtures model reported English layouts. External styles, generated visual ordering, shadow DOM and alternate issuer markup may need additional sanitized examples. For HTML, prefer semantic card regions, headings, definition lists or tables for summaries and list items for activity. Supply explicit summary fields and use one complete modal at a time. Mask private identifiers before supplying a fragment. Full-page HTML, sign-in forms and saved application state are unsuitable inputs. Activity captures with identical rows intentionally retain all occurrences. Pending-to-posted changes, internal-transfer pairing, and household-level attribution require later review. Session storage has a browser quota. A failed write leaves the previously stored session available for export.

The next milestone is owner validation of these fixtures and additional sanitized layouts from all three products, followed by a separately reviewed JSON-to-Perkfolio preview that reuses the existing evidence, matching, and reconciliation services. No migration is required.

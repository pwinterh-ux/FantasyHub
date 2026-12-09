# Perkfolio Connect

Perkfolio Connect 0.1.1 is a private Chrome/Edge extension for capturing Chase Ultimate Rewards points and Chase issuer-reported United MileagePlus miles. Open the toolbar popup on a supported rewards page, preview the displayed information, confirm the card and save it to a local multi-card session.

## Install and capture from Chase

1. Check out `feature/perkfolio-connect-v01`. In Chrome 106+ open `chrome://extensions`, or in Edge open `edge://extensions`. Enable **Developer mode**, select **Load unpacked**, and choose the repository's `browser-extension/` directory. If you previously loaded v0.1.0, export that session before reloading the extension. Pin **Perkfolio Connect**.
2. Sign in yourself and navigate to your card's rewards homepage. The supported HTTPS hosts are `ultimaterewardspoints.chase.com` for Ultimate Rewards and `chaseloyalty.chase.com` for United. Open the extension **from the toolbar while that rewards tab is active**.
3. Under **Current page**, check the detected view and datasets. Choose **Preview all available data**. Check balances, reporting periods, record counts, coverage and warnings. Choose the destination for each card, then **Confirm card and save capture**. A business card may show only an ending. If two cards share an ending, use their distinct session card entries.
4. Manually open **Rewards Activity**, then **See all transactions**. Use **See more transactions** yourself as desired. Reopen the popup after navigation. For complete available history, verify the full list, **All activity**, and the end marker. You can also save a partial list. Preview and save again to refresh it.
5. Open an individual purchase or transfer detail yourself and repeat the toolbar capture. Confirm the card when the modal omits its identity. Check the enriched count or the unresolved detail in **Session**. Repeat on your other cards. A tab change, document replacement or changed parsed evidence requires a fresh preview.
6. In **Session**, choose **Entire session → Download JSON**. To export Perkfolio clipboard text, select an individual card. **Download session diagnostics** emits counts. **Remove card**, **New session** and **Clear session** are available after review. Browser restart, extension reload or removal clears Chrome session storage. Downloaded files and clipboard contents remain under your control.

A recognized host still needs a readable rewards view. **No supported rewards information detected on this page.** means the current route or displayed layout did not qualify. The popup also reports when Chrome denies temporary tab access. The fixture selector, paste field and file input remain available for troubleshooting.

![Live capture preview on a synthetic rewards page](docs/capture.png)
![Synthetic session review](docs/session.png)

## Architecture and input boundary

| Area | Responsibility |
| --- | --- |
| `popup/` | Input selection, contextual actions, review, copy and download. Reuses the Perkfolio mark and palette. |
| `capture/live.js` | Exact HTTPS origin and route checks, contextual detection, and a read-only projection of rendered rewards regions. The top frame runs in an isolated world. |
| `capture/adapters.js` | Per-source enable flags and local acquisition for bundled fixtures, user-selected files and paste. |
| `capture/input.js` | Parses supplied markup into an inert template. Extracts visible text nodes, excludes scripts, forms' input values and explicitly hidden content, and masks recognizable private identifiers. Never renders supplied HTML. |
| `parsers/` | Classifies supplied content and reads shared Chase list, summary, balance and detail layouts using roles, headings, labels and relative structure. No Chrome API dependency. |
| `capture/session.js` | Atomic card selection, snapshot replacement, row identity, enrichment and local session state. The popup serializes storage updates with a Web Lock. |
| `core/` | Decimal-string arithmetic with scaled integers and capture-level validation. |
| `export/` | Versioned JSON schema, rich export, legacy text projection and count-only diagnostic. |

The manifest requests **activeTab**, **scripting** and **storage**. The toolbar action grants temporary access to the active tab. Opening the popup checks for supported regions. Preview reads those regions; saving repeats acquisition against the same tab and document and compares the evidence. Only the user's confirmed capture enters session storage. Private tab-context hints are omitted from exports. There are no persistent host grants, content scripts or background workers.

The collector uses rendered headings, labelled regions, balance tiles, lists, and open transaction dialogs. It builds detached fragments from selected text and structural tags. It excludes forms, input values, hidden content, links, scripts, private labelled fields and unrelated landmarks. The shared parser then processes the fragments. The extension performs no issuer network requests or financial actions. Keep financial downloads in the ignored `local-captures/` or `downloads/` directories or outside the checkout.

### Issuer access

Reviewed December 9, 2026. Chase's published website terms prohibit unauthorized use and tools or manual processes designed to circumvent access restrictions or use limits. They restrict copying and redistribution of website works and expressly allow personal downloads and printouts subject to retaining applicable notices. The extension takes locally stored financial observations from the owner's displayed view. It stops if the browser blocks access. [Chase Terms of Use](https://www.chase.com/digital/resources/terms-of-use)

The published Ink Business Preferred, Sapphire Preferred and United Explorer rewards agreements discuss owner access, program misuse and restrictions on points transactions. We found no provision in those reviewed documents that specifically prohibits this owner-invoked, local reading of displayed rewards. This review covers the public documents; individual agreements and issuer changes can add conditions. Chase's account-linking service for sharing data with external apps is a separate workflow. [Ink agreement](https://www.chase.com/inkbusinesspreferred/rewardsagreement) · [Sapphire agreement](https://www.chase.com/sapphirepreferred/rewardsagreement) · [United agreement](https://www.chase.com/unitedexplorercard/rewardsagreement) · [Chase data sharing](https://www.chase.com/digital/data-sharing)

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
python -m pytest -q browser-extension/tests/acceptance.py browser-extension/tests/live_pages.py
python -m pytest -q tests/test_perkfolio*.py
python -m pytest -q
```

The parser tests use the actual Python text importer. Live tests open synthetic pages in Chromium and run the production acquisition function in a real isolated world. The harness substitutes Chrome's active-tab, scripting-dispatch and session-storage APIs. Issuer-host test URLs are fulfilled locally with synthetic content. These tests exercise the popup and rendered DOM. They do not establish authenticated Chase compatibility or verify a native toolbar permission grant. The managed browser blocked the unpacked extension. To verify native extension storage on a browser permitting developer extensions, run:

```sh
CONNECT_UNPACKED=1 python -m pytest -q browser-extension/tests/acceptance.py
```

## Try the native toolbar on a local rewards page

1. From the repository root run `python -m http.server 8765 --bind 127.0.0.1 --directory browser-extension/harness`. Open `http://127.0.0.1:8765/home.html`. Use this exact loopback origin. Stop the server with Ctrl+C before running the automated live suite.
2. Open the pinned extension, choose **Preview all available data**, confirm three separate cards and save. On **Ink summary**, check **116,128 points** and the recent preview. Open **Ink activity** or **Sapphire activity**, save the list, manually open **Show more transaction details**, and save the detail.
3. On **United activity**, preview the three displayed rows, confirm the United card and save. Close the popup, click **See more transactions**, and reopen it. Verify **15 rows**, **973.32 miles**, **All activity**, and the end marker. Open the Shutterfly detail manually and verify one enriched record.
4. Open **Payments** to verify the unsupported-page message. Reopen the popup on a rewards page, download the entire JSON session and then clear it.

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

Owner verification on the two authenticated portals remains pending. English top-frame layouts with visible, recognizable markers are supported. Closed shadow roots, embedded frames and unrecognized widgets can leave a dataset unavailable. The next milestone is an owner-validated JSON import preview. A future importer must match overlapping evidence using card, unit, issuer descriptions, dates, grouping, amounts, occurrence multiplicity and available detail/reference evidence. Capture UUIDs are local identifiers. Missing rows in a later window must never delete earlier imported evidence. Production upserts, integrations and migrations are outside this extension.

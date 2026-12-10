# Perkfolio Connect

Perkfolio Connect 0.1.11 captures displayed Chase financial activity, Ultimate Rewards points, and Chase issuer-reported United MileagePlus miles into a local multi-card session. The toolbar popup lets you review each capture and confirm the card.

## Install and capture from Chase

1. Check out the PR branch `feature/perkfolio-connect-v01`. In Chrome 106+ or a compatible Edge version, open `chrome://extensions` or `edge://extensions`, enable **Developer mode**, select **Load unpacked**, and choose `browser-extension/`. Pin **Perkfolio Connect**.
2. To upgrade, export any current session first. Update the files at the existing unpacked extension path and select **Reload**. Mappings saved to the extension's local storage stay with that browser profile and installation. A fresh installation starts with an empty card inventory.
3. Sign in to Chase yourself and open the card's **Rewards Activity**, **See all transactions**, or regular card transaction activity. The supported hosts are `ultimaterewardspoints.chase.com`, `chaseloyalty.chase.com`, and `secure.chase.com`.
4. Open the toolbar popup on the active tab. Review the displayed card, datasets and coverage in **Current page**. Click **Capture** for a recognized card. For a valid page without a visible identity, choose the correct linked inventory card before capturing. Conflicting visible identities block capture. Use **Manage card inventory** to add or edit a mapping.
5. Load additional rows yourself when more activity is needed. For rewards, check **All activity** and the end marker. For regular financial activity, the displayed count must match the rows, or Chase must show a valid end-of-activity marker. A complete result covers the selected issuer view. A partial read cannot replace a complete capture in the session.
6. In **Session**, use **Entire session → Download JSON**. Choose an individual card for Perkfolio rewards clipboard text. Export before browser restart or extension reload because the capture session uses `chrome.storage.session`. Card mappings and lightweight capture history use `chrome.storage.local`.

The popup can also read bundled synthetic samples, pasted text and user-selected files. Use **Capture diagnostics** for count and coverage information when a live view fails validation.

## Architecture and input boundary

| Area | Responsibility |
| --- | --- |
| `popup/` | Input selection, contextual actions, review, copy and download. Reuses the Perkfolio mark and palette. |
| `capture/live.js` | Exact HTTPS origin and route checks, contextual detection, and a read-only projection of rendered rewards regions. The top frame runs in an isolated world. |
| `capture/financial.js` | Reads rendered financial activity and validates desktop and compact rows, card context and coverage. |
| `capture/registry.js` and `capture/matching.js` | Resolve local card mappings and propose combinations of financial and rewards records for review. |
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

The authoritative contract is [session.schema.json](export/session.schema.json), JSON Schema Draft 2020-12, version `1.1`. The schema also accepts earlier 1.0 rewards exports. Whole-session and single-card exports share the same envelope. Monetary and reward values use decimal strings, including negatives and fractions. Null means the displayed value was unavailable. A missing dataset is null, while a captured empty list has a record count of zero.

- **Identity.** Each session and card has its own UUID. The card carries issuer, product, last four, program and unit. The confirmed session card supplies attribution when a modal is unlabelled. Cross-card conflicts block capture. A business cardholder's name is insufficient evidence for a product. Unknown fields stay null.
- **Snapshots and summaries.** Each dataset records source, page type, parser version and capture time. Balances use issuer-reported scope, including on United cards. Earnings and redemptions retain their own totals, categories, descriptions and period labels. A month-level statement-cycle label has no exact start date. The parent card identifies the currency. Zero categories and reported totals are retained.
- **Activity.** Each supplied row is an occurrence with its own ID, sanitized issuer text, amount, unit, multiplier, date, normalized type, original type label and issuer group. Signed internal transfers, partner transfers and other movements have separate totals. No household points-and-miles aggregate is calculated. Net movement includes all known signed rewards in that currency.
- **History.** Complete available history requires a full list, All activity, the end marker, and no Load More control. Recent lists are previews, and filtered lists report filtered coverage. Dates are the oldest and newest observed dates. Neither an approximately 100-day window nor lifetime coverage is assumed.
- **Recapture.** The newest activity capture is the current dataset. An identical recapture preserves row IDs and detail. Appended lists retain unique exact row matches. If replacing a list would drop an occurrence or lose an enriched ambiguous match, the previous capture is retained in `previous_activity_captures`. Earlier snapshots are excluded from current totals. Balances and period summaries use latest-capture replacement.
- **Detail.** Matching is card-scoped and requires description, date and rewards, with agreement on other shared financial fields. A unique match receives the issuer's detail and components. A detail with no confident match, several candidates or a conflicting prior detail stays in `unresolved_enrichments`. Review those in JSON. To retry a detail acquired before its list, supply the detail again after capturing the list. No transfer pairing, household balance change, inferred partner miles, or bonus classification is performed.
- **Validation.** Counts, spending and rewards include only the displayed values. Missing amounts can make totals partial. Missing rewards values/currency are errors. Warnings identify missing dates or context, incomplete history, similar rows, unmatched details, and discrepancies. Category sums are compared exactly. Component sums and amount × reported rate allow an absolute difference of 0.02 reward units. Differences support review. No equality is expected between annual earnings, a balance snapshot and activity-window totals. Rich JSON remains available for investigating captures with errors.

- **Financial transactions.** `financial_capture` preserves each displayed occurrence and both the displayed and normalized CSV-sign amounts. Posting dates are null. Negative amounts without clear payment evidence remain `unknown_credit`. A valid end marker can establish selected-view completeness with null issuer counts. A partial read cannot overwrite a complete financial capture.
- **Proposed matches.** `proposed_matches` uses mutually unique exact dates, normalized merchants, and amounts. Ambiguous or unconfirmed candidates are available for review. Both source datasets and repeated purchases remain in the export.

### Existing Perkfolio text import

Select one card and use **Copy text** or **Download rewards text**. In Perkfolio choose that card's **Match rewards → Preview matches** flow. Review the preview before importing. The extension uses the English merchant, date, optional earn rate, signed rewards with currency and dollar-amount layout read by the existing Chase importer. The browser acceptance suite sends exported text through the actual Python parser.

Text expresses one current activity list. Card identity, snapshots, categories, completeness, historical captures, occurrence IDs, post dates, component splits, issuer statuses, order references, counterparties, exact partner information and unresolved enrichments are carried by JSON. The existing app interprets Current & pending as pending evidence. JSON preserves the original group separately from any explicit modal status. Known airline ticket descriptions are masked while row occurrences remain separate. The clipboard importer may further normalize descriptions, classify bonuses, and require confirmation for similar observations.

The existing parser limits a paste to 100 rows / 32,000 characters, two decimal places for amounts and rewards, and four for earn rate. The extension refuses text export for out-of-contract data such as missing dates, required amounts or unsupported precision. Keep the JSON in those cases. Production import and reconciliation remain owned by Perkfolio. [Existing accounting and import behavior](../docs/perkfolio-rewards-accounting.md)

## Run the tests

From the repository root, use the application's Python environment. Set `CHROMIUM` to a compatible Chromium executable if it is outside PATH.

```sh
python -m pip install -r requirements.txt
python -m pip install pytest playwright jsonschema
python -m pytest -q browser-extension/tests
python -m pytest -q tests/test_perkfolio*.py
python -m pytest -q
```

The extension suite exercises rendered Chromium fixtures, simulated Chrome toolbar and storage APIs, JSON Schema Draft 2020-12 validation, and the existing Python rewards text importer. Issuer URLs in live tests are fulfilled locally with synthetic markup. On a browser that permits unpacked extensions, run `CONNECT_UNPACKED=1 python -m pytest -q browser-extension/tests/test_acceptance.py browser-extension/tests/test_inventory.py` for installed-extension storage and parser checks.

## Verify the native toolbar

1. Run `python -m http.server 8765 --bind 127.0.0.1 --directory browser-extension/harness` from the repository root. Open `http://127.0.0.1:8765/ink.html`, invoke the pinned toolbar popup and capture the synthetic summary. Open **Ink activity**, capture the list and open a detail yourself before testing enrichment.
2. On **United activity**, choose the card explicitly if the page omits its ending. Capture the partial list, manually select **See more transactions**, and capture the full list. Check that all 15 rows survive, including twelve similar purchases. Open **Payments** and confirm that capture is unavailable.
3. Export JSON, close Chromium, reopen the same profile, and verify the saved inventory and previous capture history. Confirm that the capture session starts empty.
4. In an authorized signed-in Chase browser, verify the native toolbar grant on both rewards hosts and verify personal and business financial activity, including wide and compact views. Check that missing identity requires manual selection and conflicts block capture.

## Known limits and future integration

The current readers use rendered English top-frame layouts and open shadow roots. Closed components, embedded frames and issuer markup changes can leave fields unavailable. CSV remains useful for posted dates and historical backfills. The extension [backlog](docs/backlog.md) records unresolved layouts and matching work. The [integration architecture](../docs/perkfolio-connect-architecture.md) describes the future importer, card directory and synchronization checkpoints.

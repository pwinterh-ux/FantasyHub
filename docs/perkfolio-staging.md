# Perkfolio Phase 1.2.1

For Connect JSON upload, nullable posting fields, PythonAnywhere migration and the owner acceptance checks, see the [Connect importer guide](perkfolio-connect-import.md).

See [Rewards accounting and staging migration](perkfolio-rewards-accounting.md) for the backend contracts, new migration, and validation checklist.

Perkfolio is a Flask blueprint at `/perkfolio`. It uses the RosterDash sign-in and authorizes every request through its own household memberships. A household member can own cards without a login. Use **Household settings → Shared access** to grant an existing RosterDash login access to the household.

## Supported products

| Chase card | Reward program | Unit | Earliest catalog version |
| --- | --- | --- | --- |
| Ink Business Preferred | Chase Ultimate Rewards | points | November 1, 2016 |
| Ink Business Unlimited | Chase Ultimate Rewards | points | January 1, 2026 |
| Sapphire Preferred | Chase Ultimate Rewards | points | January 1, 2026 |
| Freedom Unlimited | Chase Ultimate Rewards | points | January 1, 2026 |
| United Explorer | United MileagePlus | miles | April 2, 2026 |

Each card has its own owner, last four digits, dates, reward account, balance and merchant overrides. The same owner/product/last-four combination can appear only once in a household. Different household members can each add their own Sapphire Preferred or Freedom Unlimited. The same catalog terms apply to each instance unless it has an applicable account-specific override.

On **Add a card**, select a product to see its issuer, reward program and unit, product version, suggested earning rules, and import formats. Confirm the catalog terms and enter the account details. The rules display additive components and source notes. For example, United Explorer's United purchases earn 1× base plus a 2× category bonus. Perkfolio snapshots the components and rounds each component to hundredths when it imports a transaction. **Card rules** supports dated merchant overrides, and an explicit recalculation in a transaction’s details applies the rules for that transaction date.

## Catalog sync on staging

Phase 1.2 reuses the Phase 1 and 1.1 schema. After the approved Phase 1.2 revision is available on the staging checkout, run the catalog sync from that checkout using the staging virtualenv and existing staging configuration. Supply the exact configured staging database name, or the resolved SQLite database path for a local copy.

```bash
"$ROSTERDASH_STAGE_VENV/bin/python" -m scripts.migrate_perkfolio --database "$ROSTERDASH_STAGE_DATABASE"
```

The command creates missing Perkfolio tables on a fresh database. It upserts catalog programs and products by code, versions by product and start date, and rules by version and code. Existing Ink Preferred catalog IDs and validated rule definitions stay intact, including the November 16–21, 2026 Lyft window. Sync preserves household cards, reward accounts, overrides, imports, calculations, evidence, and matches. It can be rerun with the same result. Keep the existing staging `PERKFOLIO_ENABLED` setting in place.

Before syncing, record the existing Ink Preferred ending in **9639** household, owner, selected-card totals and recent import. After syncing, open the same household and card, then compare the following.

- **Recent imports** shows the existing confirmed CSV batch. **All activity** contains the same 33 transactions, excluding any additional account reward activity when counting the CSV transactions. The default purchase and refund view shows the original expected amounts and rule components.
- **Match rewards** shows the existing eight observed rewards and seven transaction matches. The selected-card **Matched variance** remains 0.00.
- The same card retains its account dates, balance and overrides. Keep the existing card and imports for this check.

## Manage household cards

Choose **Manage cards** from household Activity to open `/perkfolio/cards`. Cards are listed for the selected household independently of the Activity filters. Each card shows its owner, last four, reward program and unit, any saved balance and date, supported import formats, and most recent confirmed transaction import. The list links directly to **View activity**, **Import transactions**, **Match rewards**, **Card rules**, and **Edit card details**. Use **Add a card** or **Household settings** for household-level changes.

On **Edit card details**, update the account's owner, digits, dates, balance, and welcome-offer text. An owner must belong to the household and the owner/product/last-four combination must stay unique. The product and catalog terms are selected when the card is added. Editing keeps the same card and reward account and preserves saved transactions, calculations, matches, and imports. Changing the last four on a card with a confirmed import requires explicit acknowledgment. Future uploads use the new digits for validation, and open previews must be uploaded again if the owner or digits change.

Changing the statement closing day applies to future imports. Existing transactions keep their original cycle close. In **Match rewards → Statement reconciliation**, you can enter or update evidence for a historical close already recorded on that card's transactions or saved reconciliation. You can also enter evidence for a valid close under the card's current closing day.

## Import Chase transactions

All five Chase products accept both export headers. Column order is flexible. Chase CSVs can have a UTF-8 BOM and contain up to 2,000 rows or 512 KB. **Card** and **Memo** are optional. Memo is ignored.

```csv
Card,Transaction Date,Post Date,Description,Category,Type,Amount,Memo
Transaction Date,Post Date,Description,Category,Type,Amount,Memo
```

Open **Import transactions** from the card list or the selected-card Activity action bar. Use the Chase export for that account. The canonical filename begins with `Chase`, then exactly four digits, optional spaces, underscores or hyphens, and `Activity`. It can end with one or more date parts in `YYYYMMDD` or `YYYY-MM-DD` form, then `.csv`. The pattern is case-insensitive. Examples include `Chase1234_Activity.csv`, `Chase1234_Activity_20261208.csv`, and `Chase1234_Activity20240702_20260702_20260702.CSV`. Other numbers in the filename do not identify the card.

| Export | Verification |
| --- | --- |
| Card column with a matching canonical filename | Every row and the filename must match the selected card. |
| Card column with a noncanonical filename | Every row must match. The preview shows **Card verified from CSV rows**. |
| Card omitted with a matching canonical filename | The preview shows **Card verified from Chase filename**. Use the normal **Confirm import** button. |
| Card omitted with a noncanonical filename | Review the named product, last four, and owner, then check **I confirm this single-card Chase export belongs to this card** before confirming. |
| Any export with a canonical filename for a different card | Upload is rejected. Select the correct card or choose another file. |

Review the normalized rows and duplicate candidates, then select **Confirm import**. File hashes and normalized fingerprints are scoped to the card. A repeated confirmed file is idempotent, and overlapping exports in either format are flagged by their normalized rows. An upload error stays on the same card's import page with **Try another file**, **Return to card activity**, **Match rewards**, **Card rules**, and **Manage card**. A correctable confirmation error keeps the preview open. Uploaded bytes and Memo values are discarded. New imports use `chase-activity-v3`. Re-upload any pending preview created under an older mapping. Confirmed imports retain their descriptions, calculations, and matches. This change requires no schema migration.

Perkfolio masks 13-digit ticket numbers when the description pairs a recognized carrier with its ticket-stock prefix. United uses `016`, American (including American Air and American Airlines) uses `001`, and Southwest (including Chase's `SOUTHWES` abbreviation) uses `526`. The same ticket produces the same merchant across CSV imports, pasted Chase rewards, and structured reward evidence. For example, `AMERICAN AIR TICKET XXXXXXXXX0239` keeps the carrier and last four digits. Masking happens before sensitive-number validation, merchant normalization, and fingerprinting, so previews and new ledger entries contain only the masked reference. Possible full card or account numbers elsewhere in the description still cause validation to fail. Duplicate checks also compare masked ticket references against confirmed imports from the older mapping.

## Match issuer rewards

1. First confirm the CSV for the same card.
2. Open **Match rewards** on the same card. Copy the posted or pending entries from Chase Rewards Activity, paste them into the form, and choose **Preview matches**. For Ultimate Rewards cards, use text with `pt`, `pts`, `point`, or `points`. For United Explorer, use `mile` or `miles`.
3. Review the exact, potential, missing, duplicate, and account-activity results. For each **Potential match**, choose a suggested transaction or **Leave unmatched for review**. The preview starts with every choice blank. A selected suggestion is recorded as a manual match with the confirming user and a reason. Review expected rewards and any separate reward-value variance before confirming.
4. Select **Import and match rewards**. If the available transactions changed, review the refreshed preview and make your choices again. Open **Needs review** for unmatched activity, potential or ambiguous matches, missing rules, and reward differences. The manual review page uses the same scoring, including for evidence saved before the transaction CSV was imported. A row left unmatched remains eligible for reconciliation when later imports add an exact match. **Advanced** retains structured reward and statement entry in the card’s program unit.

### Chase clipboard formats and diagnostics

Paste expanded details, compact single-line summaries, or a mix of these layouts. Fields may share a line or span lines, with whitespace, commas, semicolons, pipes or bullet separators. Merchant punctuation such as the comma in `PAPERCRAFT, INC.` is preserved. Dates use English month names and four-digit years. A multiplier may follow the year directly, as in `Dec 7, 20261.5x earn`. The parser accepts `x`, `X` and `×`, signed points or miles with thousands separators and decimals, and signed US dollar amounts for purchases and refunds. Recognized transfers, redemptions, bonuses and adjustments can omit the multiplier and dollar amount.

`Current & pending activity` and `Posted activity` set the status for the following entries. Separate section headings keep their own clipboard pairing context. Known Chase interface labels and blank lines are skipped. A compact summary and expanded details consolidate when their fields agree and they have one unambiguous pairing within neighboring groups of the two layouts. The preview reports clipboard consolidation separately from evidence already imported. Identical rows in the same layout retain their separate occurrences for the existing review workflow. Full airline references are used in memory to distinguish clipboard representations that would share a mask. The preview and ledger use masked references.

An incomplete, unsupported or conflicting entry blocks the preview. Errors identify the entry and input line or range, show a masked description when available, and explain the missing or conflicting field. If there are conflicting or ambiguous summary/detail pairs, check the activity in Chase and paste one display format for the affected entries. If the selected card expects a different rewards unit, use the correct card or paste the correct issuer activity. Use structured evidence for verified events that require manual classification or transcription.

Rewards paste preview is read-only. Its signed confirmation covers the evidence fields and the offered matches, expires after 15 minutes, and is bound to the user and card. Confirmation recalculates matches under the card lock and revalidates the card’s points or miles unit. CSV confirmation also uses a signed preview bound to the user, card and batch. CSV previews expire after one hour. Confirmation checks the original filename result, destination card, any required acknowledgment, and current duplicate candidates. Mutations require a CSRF token and household membership, and private pages disable caching.

Perkfolio links rewards automatically only when exactly one unmatched transaction on the same card has the same purchase or refund type, absolute amount, and canonical merchant, and its transaction or post date equals the evidence date. Canonical comparison applies the same airline mask and merchant normalization to both descriptions. Multiple exact candidates or competing evidence for one transaction require confirmation. **Approximate matches are never linked automatically.**

Potential matches use the nearer of the transaction and post dates, up to seven calendar days away. The amount can differ by up to the greater of $1 or 2% of the evidence amount, capped at $25. Description similarity and shared merchant tokens contribute up to 45 points, amount proximity up to 35, and date proximity up to 20. Exact amounts receive the full amount score. A suggestion requires at least 72% string similarity or 50% token overlap and a score of at least 55. Perkfolio shows the three highest-scoring candidates and breaks score ties by transaction ID.

Statement reconciliation compares totals and any supplied buckets by posted-date cycle, using the configured tolerance in the card’s program unit.

## Household Activity

`/perkfolio` shows purchases and refunds from all cards in the selected household. The feed orders rows by newest activity date, with a stable tie-breaker. Matched issuer evidence appears on the corresponding purchase or refund. Select **Payments**, **Fees**, or **Reward transfers and adjustments** to see those records, or choose **All activity**. Reward transfers and adjustments appear as account rows, while unmatched purchase evidence stays in **Match rewards**.

When a single card is selected, **Import transactions**, **Match rewards**, **Card rules**, **Edit card**, and **Back to all household activity** remain visible, including when the filters return no rows. Each feed row links to its card. Filter by household member, card, reward program, activity type and status. Pagination retains every filter, and applying the filter form starts at page 1. Each selected program has its own summary. Expected rewards cover all purchases and refunds for the selected cards. Issuer-reported rewards and variance cover matched purchases and refunds, and open reviews include unresolved items on the selected cards. Activity-type and status filters narrow the rows while the summary continues to cover the selected cards’ eligible ledger across pages. Payments, fees, transfers and adjustments are excluded from these totals.

## Local verification

Run the targeted Perkfolio suite and full regression suite with the project requirements and pytest installed.

```bash
python -m pytest -q tests/test_perkfolio.py tests/test_perkfolio_accounting.py tests/test_perkfolio_chase_clipboard.py
python -m pytest -q
```

The tests create their own SQLite database and configuration. The migration checks exercise fresh install, rerun, refusal to drop a populated database, and preservation of a synthetic 33-transaction Phase 1 ledger. The tests also compile the existing Perkfolio schema for MySQL. For live browser checks, use a local development database with Perkfolio enabled.

The synthetic fixtures are in `tests/fixtures/perkfolio`. Keep any private exports outside the repository. The optional private validation test reads the paths in `PERKFOLIO_VALIDATION_CSV` and `PERKFOLIO_VALIDATION_EVIDENCE`. Structured evidence uses six columns in order: ISO date, description, type, absolute amount, rewards, and optional multiplier. Leave amount and multiplier blank for a transfer or adjustment.

## Manual staging checklist

1. Verify that the existing Ink Preferred ending in 9639 still has the original import batch, 33 transactions, eight observed rewards, seven matches, and 0.00 matched variance. Compare its expected totals and account details with the values recorded before the sync.
2. In a test household, add Ink Business Unlimited. Check the displayed 1.5× base and Lyft components.
3. Add Sapphire Preferred for two different household members. Verify both instances appear with their respective owner and last four.
4. Add Freedom Unlimited for both members. Verify each account’s balance and dates are independent.
5. Add United Explorer ending in 4567. Verify United MileagePlus, miles, and the version effective April 2, 2026.
6. Import one Chase CSV per card. Confirm the correct account is selected and a CSV with different last four is rejected. Use `united_rewards_transactions.csv` for United. For the points fixture, add a separate test Ink Preferred ending in 1234 and import `chase_rewards_transactions.csv`. The existing 9639 account is only for the preservation check.
7. On the test Ink Preferred, paste `chase_rewards.txt`. Verify the read-only preview proposes seven zero-variance matches and one Combine points transfer. Confirm, then repeat the paste and verify zero added rows.
8. On United Explorer, paste `united_rewards.txt`. Verify four zero-variance matches totaling 788.52 miles, including 16.80 miles on the $5.60 United purchase. Confirm and reimport to verify zero added rows.
9. Paste the United text into the test Ink Preferred and the points text into United Explorer. Verify each shows the card’s required unit and creates no evidence.
10. Visit **Activity** with **All household cards**. Verify payments, fees, transfers and adjustments are hidden by default. Use a synthetic CSV with a payment and fee, such as `chase_activity.csv`, to check those filters. Use the Combine points evidence and a structured adjustment to check the account activity filter.
11. Combine member, card, program, activity-type and status filters. Verify the card dropdown includes the product, last four, and owner. With more than 40 qualifying rows, verify page 2 retains every filter and reapplying filters returns to page 1. Use a second login without household access to confirm the direct card and evidence URLs return 404.
12. Verify Ultimate Rewards and United MileagePlus remain separate and that paging and the account activity filter leave the purchase totals intact. Verify matched evidence enriches the purchase row without adding a second row.
13. Check Activity, Add a card, the CSV flow and rewards preview on desktop and at 390px. Verify the filter fields and buttons are reachable, the Activity ledger fits the mobile viewport, and the import and evidence tables can scroll within their panels.

### Phase 1.2.1 import and management checks

1. From household Activity, open **Manage cards**. Verify both owners' cards are distinct, including cards without imports. Check each card's direct links and importer labels.
2. On a test card ending in 1234, upload `chase_single_card_activity.csv` as `Chase1234_Activity_20261208.csv`. Verify four purchases, the **Card verified from Chase filename** message, and successful confirmation with the standard button. Reupload and verify the transaction count is unchanged.
3. On a fresh test card ending in 1234, upload the same fixture as `export_1234.csv`. Confirm without the checkbox and check that the warning and rows remain visible. Check the box and confirm successfully.
4. Upload the fixture as `Chase7416_Activity_20261208.csv` to a 1234 test card. Verify the two suffixes appear in the error and the page still links to card activity, matching, rules, and edit. Retry using the correct file.
5. Apply filters that produce no rows for a single card. Verify the contextual action bar remains available.
6. On a synthetic card with a confirmed import, attempt to change its last four without checking the confirmation box. Confirm the change, verify saved ledger results and past import metadata, and test old-versus-new suffix handling. Repeat an owner or balance edit and check the card's management entry.
7. On a synthetic card with closing day 25, import activity covering two cycles. Save statement evidence for one cycle ending on the 25th, then edit the closing day to 19. Update the saved statement and create a statement for the other historical cycle ending on the 25th. Verify that a new cycle ending on the 19th is accepted, an unrelated date is rejected, and the imported transactions still show the 25th.

### Airline ticket masking checks

1. On a test Ink Preferred ending in 1234, upload `Chase1234_Activity.csv` with synthetic sales such as the following. Check that the preview and confirmed Activity show `UNITED TICKET XXXXXXXXX0240`, `AMERICAN AIR TICKET XXXXXXXXX0239`, and `SOUTHWEST TICKET XXXXXXXXX0002`. Search both pages for the full synthetic numbers and verify they are absent.

   ```csv
   Transaction Date,Post Date,Description,Category,Type,Amount
   12/06/2026,12/07/2026,UNITED 0160000000240,Travel,Sale,-10.00
   12/06/2026,12/07/2026,AMERICAN AIR0010000000239,Travel,Sale,-20.00
   12/06/2026,12/07/2026,SOUTHWES 5260000000002,Travel,Sale,-30.00
   ```

2. Paste a rewards entry with the description `United 016 0000000240`, the date `Dec 6, 2026`, `3x earn`, `30 pts`, and `$10.00`, each on a separate line. Verify the same mask and an exact transaction-date match in the preview, then confirm. In **Advanced**, submit `2026-12-06,American Airlines 001 0000000239,purchase,20.00,60,3` and check the American mask and match in the saved evidence.
3. Re-upload the original CSV and verify it is already imported. Change only the carrier spacing in the file and re-upload. Verify the rows are marked as duplicate candidates and are unselected.
4. Replace the United description with `United 4111111111111111` and upload again. Verify that the upload is rejected with the full-card-number error and that the error omits the number.
5. If an unexpired v2 preview was prepared on a test card before updating, try its saved confirmation page. Verify it asks for re-upload, then upload the file to open a new preview. Compare an existing confirmed batch and its ledger with the values recorded before the update.

### Exact and potential reward matches

Run the following checks on desktop and at 390 px using a fresh test card for each run.

1. Import the airline fixture above. Add three purchases named `Riverside Coffee`, `Riverside Coffee Co`, and `Riverside Coffee` priced at $10.00, $10.00, and $10.25 respectively. Use December 5 for the first purchase and December 6 for the other two. Set both dates to the stated day for each purchase.
2. Paste the December 6 United rewards entry from the airline check, a December 6 `Riverside Coffee` entry for 10 points and $10.00, and a December 8 `American Airlines 001 0000000239` entry for 60 points and $20.00. Verify the United row is **Exact match** with the mask, and the other rows are **Potential match**. Check that the three coffee choices show dates, amounts, expected rewards, differences, similarity and score in descending order.
3. Submit with the candidate choices blank and verify the error stays on the preview. Choose a coffee transaction and **Leave unmatched for review** for the American ticket. Confirm and verify one automatic match, one manual match with a reason, and one open potential-match review.
4. From **Needs review**, open the American evidence. Verify the masked suggestion and its score, then select it, enter a reason, and confirm. To test after-the-fact suggestions separately, enter unmatched evidence first and import a nearby same-merchant transaction afterward. Confirm the evidence receives a potential-match review and remains unlinked until a user chooses a transaction.
8. At desktop and 390px, verify the card list, edit form, import recovery actions, and preview checkbox. Check that the CSV preview table scrolls within its panel.

## Staging release and rollback

After the Phase 1.2.1 PR is approved and merged to `stage`, run these commands in the existing staging checkout.

```bash
test "$(git branch --show-current)" = stage &&
  git fetch origin stage &&
  git merge --ff-only origin/stage
```

Reload the staging web app from the PythonAnywhere Web tab, open `/perkfolio`, and run the staging checklist. A database already synchronized for Phase 1.2 needs only the application code update. Reupload any CSV in a pending preview created under the prior mapping.

For rollback, revert the Phase 1.2.1 application changes through a staging PR, fast-forward the staging checkout, and reload the staging web app. Both releases use the same schema. Keep the catalog and confirmed ledger data in place. Pending Phase 1.2.1 previews must be uploaded again under the restored version, which accepts the Card-column format. Reserve `--downgrade` for an unused, offline test database whose Perkfolio tables can be removed. It refuses to remove tables containing household or ledger data.

### Chase clipboard parser release

After the parser PR is approved and merged to `stage`, run the following in a PythonAnywhere Bash console. Use the source checkout and virtualenv shown in the **Web** tab for the staging app. This update uses the existing PR #54 schema and has no migration or catalog step.

```bash
(
  set -euo pipefail
  read -r -p 'Staging source directory: ' ROSTERDASH_STAGE_SOURCE
  read -r -p 'Staging virtualenv directory: ' ROSTERDASH_STAGE_VENV
  cd "$ROSTERDASH_STAGE_SOURCE"
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only origin/stage
  "$ROSTERDASH_STAGE_VENV/bin/python" -m pytest -q tests/test_perkfolio.py tests/test_perkfolio_accounting.py tests/test_perkfolio_chase_clipboard.py
  "$ROSTERDASH_STAGE_VENV/bin/python" -m pytest -q
)
```

In the **Web** tab, reload the staging app after the tests pass. On a fresh United Explorer test card ending in **4567**, import `tests/fixtures/perkfolio/chase_pending_clipboard_transactions.csv` and paste `tests/fixtures/perkfolio/chase_pending_clipboard.txt` in **Match rewards**. Check for 30 representations, 15 consolidated pairs, 15 pending exact matches, $838.92 in purchases, and 973.32 observed miles. Confirm, paste again and verify the preview shows 15 already-imported entries. Confirm again and verify that the totals stay the same. Append an incomplete entry and verify that the error identifies its input lines and that confirmation is unavailable.

## Known limitations and assumptions

- The Ink Unlimited and Freedom Unlimited Lyft promotions start with their January 1, 2026 versions as an initial assumption. The screenshot shows the rates and supplies no exact promotion dates. Sapphire Lyft and Peloton start on the supplied screenshot date, December 8, 2026. For earlier Sapphire transactions from those merchants, the calculation shows the applicable base/category components and flags the promotion for review. The four new Lyft/Peloton rules are open-ended pending verified end dates, which can be set on the relevant catalog rules. Ink Preferred retains its existing validated range.
- United Explorer calculations before April 2, 2026 require review. The United category uses a United merchant prefix. A generic Travel category, including the supplied Southwest and Hertz examples, earns the base rate on United Explorer. Explicit hotel and restaurant categories qualify for their respective bonuses. Unknown categories use an estimated base rate, and a card-specific merchant override can supply better evidence.
- The Chase text parser is limited to English month names, four-digit years, US dollar amount formats, and known Chase headings and activity types. Each paste is limited to 100 issuer observations and 32,000 characters. Identical or conflicting mixed-layout copies may require a new paste of one layout to establish which records are separate occurrences.
- The issuer may use category spending caps and rounding that the available evidence cannot establish. Statement comparisons depend on CSV coverage and the supplied buckets. Household Activity currently reads the selected cards’ ledger in batches to calculate totals and reconcile statuses before slicing the page.

## Standalone Perkfolio shell and overview

The RosterDash header still opens `/perkfolio` using the same signed-in session. The overview provides a household and member filter at `/perkfolio/overview`. **Cards**, **Activity**, and **Rewards** are in the main navigation. **Imports & review** opens the card-specific upload, reward matching and rule workflows. The account menu links to household settings and back to RosterDash. Existing card and import URLs continue to work. Saved activity URLs such as `/perkfolio?household=1&card=2` still open Activity, which also has a dedicated `/perkfolio/activity` URL.

All Perkfolio pages use `templates/perkfolio/base.html` with scoped local assets and shared Jinja components. The destination registry in `perkfolio/navigation.py` defines active sections by Flask endpoint. Welcome offer progress has a reusable component in `_ui.html` for use once structured offer data is available. The existing free-text welcome offer field is still editable on the card form.

### How the overview calculates its figures

- Rewards use the latest recorded issuer observation or saved legacy balance for each effective rewards account. An explicit issuer observation takes precedence over a legacy balance on the same date. Shared entries count once per program. A superseded observation is excluded. If an account has no recorded balance, Perkfolio reports it as missing. Balances older than 30 days are flagged, and posted, available, or legacy scope is identified on the Rewards page. A program total can include different recorded scopes for its constituent accounts.
- Net purchase spending reverses the issuer transaction sign so purchases add to spend and refunds reduce it. It uses transaction dates from the first day of the application server's calendar month through today, inclusive. Payments, fees and reward account movements are excluded. Imports can be incomplete, so there is no prior-month comparison. Import dates use stored successful confirmation timestamps in UTC.
- Purchase rewards use the same transaction period as spending. Per program, matched issuer observations and expected rewards on other transactions appear separately. Matched pending issuer evidence has its own amount. Unmatched purchase and refund evidence appears as a separate review count and is excluded from earnings, along with transfers, redemptions, bonuses and other account activity.
- The overview uses read-only ledger queries. Missing imports leave spending and earnings unreported, and balances come from recorded snapshots. Card links open existing management forms, and **Record balance** writes through the existing balance observation service for the selected account.
- Structured welcome tracking, benefit alerts, a full spending analysis page, owned-card recommendations, transfer and redemption tools, and additional issuer import adapters are deferred.

### PythonAnywhere staging

After review and merge to `stage`, use the existing source checkout and the staging virtualenv shown in PythonAnywhere’s **Web** tab. The release uses the existing schema, catalog and deployment configuration.

```bash
(
  set -euo pipefail
  cd ~/rosterdash-stage
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only origin/stage

  read -r -p 'Staging virtualenv directory: ' PERKFOLIO_STAGE_VENV
  PERKFOLIO_TEST_DIR=$(mktemp -d "${TMPDIR:-/tmp}/perkfolio-pytest.XXXXXXXX")
  trap 'rm -rf -- "$PERKFOLIO_TEST_DIR"' EXIT
  "$PERKFOLIO_STAGE_VENV/bin/python" -m pytest -q -p no:cacheprovider \
    -o tmp_path_retention_count=0 -o tmp_path_retention_policy=none \
    --basetemp "$PERKFOLIO_TEST_DIR/targeted" tests/test_perkfolio.py \
    tests/test_perkfolio_accounting.py tests/test_perkfolio_chase_clipboard.py tests/test_perkfolio_overview.py
  rm -rf -- "$PERKFOLIO_TEST_DIR/targeted"
  "$PERKFOLIO_STAGE_VENV/bin/python" -m pytest -q -p no:cacheprovider \
    -o tmp_path_retention_count=0 -o tmp_path_retention_policy=none \
    --basetemp "$PERKFOLIO_TEST_DIR/full"
)
```

After the suites pass, reload the staging app from the **Web** tab. Open Perkfolio from the signed-in RosterDash header, check both member scopes and distinct points and miles balances, and verify an existing card deep link. Upload a CSV and test its preview and confirmation. Paste rewards, check the proposed matches, confirm them, and check that a repeat paste reports duplicates. On mobile, verify the navigation and scroll the preview table within its own region. Use synthetic data for browser captures.

To roll back, revert the shell PR through a staging PR and reload the existing app. Keep confirmed transactions, evidence and balance observations in the existing database.

### Browser captures

The review captures use a separate synthetic household with two owners, multiple Chase products, a shared points account, and a separate United MileagePlus account. [Desktop overview](perkfolio-review/overview-desktop.webp) · [Mobile overview](perkfolio-review/overview-mobile.webp) · [Card inventory](perkfolio-review/cards.webp) · [Activity](perkfolio-review/activity.webp) · [Rewards preview](perkfolio-review/rewards-preview.webp)

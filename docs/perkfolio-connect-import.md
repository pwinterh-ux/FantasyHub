# Import a Perkfolio Connect capture

Open **Imports & review** for the destination household. Choose a UTF-8 Connect JSON export up to 6 MiB and select **Preview JSON import**. Review the product, masked ending, owner and attribution for every card. If the export lacks a usable ending, choose the corresponding existing card. Conflicting identity evidence blocks that mapping.

The preview shows household and card counts. Expand the changes to inspect dates, descriptions, values and validation problems. Financial amounts are USD. Rewards use the card’s points or miles. The server independently proposes matches. Ambiguous reward matches stay on the card’s **Match rewards** page. Rejected records do not enter the ledger. Confirming after a potential-gap warning requires acknowledgment.

After confirmation, **View JSON receipt** returns the import ID, successful UTC import time, capture time, card IDs, accepted datasets, counts, observation windows, verified intervals, potential gaps and remaining review items. Retrying a confirmation returns the same receipt. Uploading a fresh or overlapping export creates a separate observation in import history and compares occurrences against existing records.

## Identity and historical evidence

- The financial capture’s displayed amount and normalized original amount must have opposite signs. A displayed USD 10 purchase enters the ledger as an original amount of −10 and eligible spend of 10. The importer preserves the normalized sign supplied by the issuer adapter.
- Matching uses card, transaction date, canonical merchant, signed amount, compatible inferred type, available posting evidence and occurrence multiplicity. Optional genuine issuer transaction references can support corrections. Local UUIDs and row position are ignored for cross-capture identity.
- A later CSV can supply the posting date, issuer transaction type and category for a uniquely identified Connect purchase. Existing dates, assigned statement cycles and reward links retain their identity. A conflicting assignment goes to review. A newer capture with missing fields cannot erase existing values.
- Reward observations use the Chase paste fingerprint and occurrence model. A pending observation can become posted. An explicit order reference and corroborating fields can establish a correction. Contradictions involving an already-matched reward require review. The reconciliation service checks unique assignments across both sides before creating a match.
- Prior activity captures are compared in observation-time order. The newest confirmed dataset timestamp on the card is a conservative cutoff for changes to existing rows. An older partial capture can still supply new activity. Ambiguous rows may need owner review even when they would have filled a missing field.
- A shared account stores an available or pending balance once per observation time and scope. Zero is an observed amount. A disagreement at the same instant goes to review. Pending balances stay separate from the overview balance. Earnings and redemption summaries remain dated batch evidence.
- Upload bytes and raw issuer text are discarded after parsing. An unconfirmed batch temporarily stores normalized capture data. Confirmation replaces it with import evidence and the receipt. Expired preview payloads are cleared on the next Connect upload for the household. Treat private captures and receipts as financial records.

## Posting dates, spending and coverage

| Consumer | Behavior when posting evidence is missing |
| --- | --- |
| Activity and overview | Activity ordering, monthly spend, purchase counts, eligible spend and expected rewards use the transaction date. A purchase remains visible. Payments contribute zero eligible spend. |
| Welcome offers | This release stores the accepted offer and gross eligible spend. Perkfolio has no offer-specific spend threshold, deadline or qualification calculator. |
| Statements | A transaction awaits an issuer posting date before assignment to a cycle or inclusion in a posted-date range. Statement validation returns the IDs of transactions transacted in the requested interval that still lack a posting date in `unassigned_posting_ids`. CSV enrichment assigns the cycle if it was missing. An existing cycle survives a later change to the card’s closing day. |
| Rewards and balances | A unique transaction-date match can exist before posting. The post-date difference stays null until posting evidence arrives. Posted-date balance estimates exclude unposted transactions. |
| Import coverage | Financial and rewards windows are assessed separately. An observed oldest/newest date describes activity. Verification needs completeness evidence and an identified unfiltered interval. A financial capture with only “complete displayed selection” cannot establish an unfiltered date interval on its own. |
| Statement coverage | Existing owner attestations continue to govern account-wide statement and balance checks. A complete capture from a single card does not automatically attest to every card feeding its rewards account. |

Preview can flag the days between prior and incoming windows as a potential gap. The receipt retains unresolved gaps across partial imports. A complete, unfiltered selected range with consistent counts can close a financial gap, including a zero-record range. Complete unfiltered reward history with the issuer end marker, or appropriate account coverage evidence, can close a rewards gap. Acknowledgment records acceptance of the import and leaves the coverage assessment intact.

## PythonAnywhere staging migration and deployment

Use these steps after the change has been approved and incorporated into `stage`. Use the **staging** Web tab’s source path, virtualenv and existing configuration. Leave the live application and its database separate.

1. Record the staging revision and current counts for transactions, reward observations, matches, balances and import batches. Record a sample of historical transaction IDs, post dates, cycle closes and match IDs. Arrange a staging write pause while backing up and applying DDL.
2. Back up the staging database to a private file and verify that the backup is readable and restorable. For MySQL, use the exact hostname, username and database name from PythonAnywhere’s **Databases** tab. Supply the password at the prompt.

   ```bash
   set -eu
   umask 077
   read -r -p 'Staging MySQL host: ' PF_STAGE_HOST
   read -r -p 'Staging MySQL user: ' PF_STAGE_USER
   read -r -p 'Exact staging database name: ' PF_STAGE_DB
   read -r -p 'New private backup file path: ' PF_STAGE_BACKUP
   test ! -e "$PF_STAGE_BACKUP"
   mysqldump --single-transaction --no-tablespaces -h "$PF_STAGE_HOST" -u "$PF_STAGE_USER" -p "$PF_STAGE_DB" > "$PF_STAGE_BACKUP"
   test -s "$PF_STAGE_BACKUP"
   ```

3. In the staging Bash console, use the repository and Python interpreter configured for that Web app. Check the displayed revision against the approved staging revision. The migration checks the exact configured database name before writing. For a SQLite staging copy, use a consistent SQLite backup and supply the resolved database file path.

   ```bash
   set -eu
   read -r -p 'Staging checkout directory: ' PF_STAGE_SOURCE
   read -r -p 'Staging virtualenv directory: ' PF_STAGE_VENV
   cd "$PF_STAGE_SOURCE"
   test "$(git branch --show-current)" = stage
   test -z "$(git status --porcelain)"
   git fetch origin stage
   git merge --ff-only origin/stage
   git rev-parse HEAD
   "$PF_STAGE_VENV/bin/python" -m pip install -r requirements.txt
   "$PF_STAGE_VENV/bin/python" -m scripts.migrate_perkfolio --database "$PF_STAGE_DB"
   "$PF_STAGE_VENV/bin/python" -m pytest -q tests/test_perkfolio*.py
   ```

4. Inspect the migrated tables. The migration permits nulls in four columns, `perkfolio_transactions.post_date`, `cycle_close`, `source_type`, and `perkfolio_reward_matches.post_date_difference`. On MySQL it modifies the affected columns in place. On SQLite it rebuilds the two tables in a transaction, copies their rows, restores indexes and triggers, and checks foreign keys before committing. The command is rerunnable. Compare the counts and historical sample with the backup before importing.
5. Reload **only the staging Web app** from the PythonAnywhere Web tab. Sign in, open **Imports & review**, run the checklist below, and inspect the staging error log if a request fails.

Existing CSV writers can still provide all four fields after migration. Before any Connect import creates null values, the previous app can read the existing data. After nullable rows exist, use the updated reader or a forward fix. For a full rollback, pause staging writes, preserve subsequent activity and restore the matching application revision and verified pre-import database backup together. The Perkfolio `--downgrade` command is for removing an unused installation.

## Owner checklist for a private export

- [ ] Record the starting household/card counts, a known CSV posting date and cycle, an existing matched reward, and a balance for any shared account.
- [ ] Upload the private file to the intended staging household. Check automatic, inferred and manual mappings against the owner, ending and rewards program.
- [ ] Compare one displayed purchase and one payment or credit with the preview. Check the sign, card, unit and number of repeated airline purchases. Confirm that a missing post date is shown as unknown.
- [ ] Before confirming, revisit Activity and Match rewards in another tab. Check that the ledger, balances and match counts still equal the baseline.
- [ ] Review rejected rows, ambiguous matches and each potential gap. Confirm once and retain the receipt privately. Compare each card’s changes and the available/pending balances with Chase, including explicit zeros.
- [ ] Re-upload the same export and an overlapping export. Verify unchanged counts, the stable match IDs, all legitimate repeated purchases, and the absence of changes on unrelated cards.
- [ ] Import a narrower or older capture. Check a purchase whose reward has fallen outside Chase’s rolling window and confirm its original match and reward amount. Check that any outstanding gap persists until sufficient coverage arrives.
- [ ] Import an overlapping Chase CSV. Verify the enriched transaction ID, post date, cycle, expected rewards, and the retained historical CSV values. Verify posted-date statement totals and purchase-date spending independently.
- [ ] Review unresolved items on the card. Keep the export, receipts, credentials and identifying screenshots out of the repository and PR.

## Connect-first reconciliation release

Choose **Import transactions with Connect** from a card, or **Imports & review** for a household. Upload the JSON once. The household preview separates new transactions, net new purchase spending, recognized transactions, issuer observations, automatic matches and outstanding exceptions. Account balances show the current, incoming and projected amounts in each program's currency. Cards that share an account contribute one balance. Expand a card's changes or coverage to inspect the source evidence. CSV and issuer text paste remain under **Advanced imports**.

The backend and extension use the same merchant alias list. Matching compares historical descriptions at read time, preserving stored fingerprints, display descriptions, posting dates, rule selectors and confirmed links. It validates proposals against its own assignments. Repeated rows consume separate occurrences in each snapshot. Same-status and reference-backed observations take precedence over pending-to-posted updates. Component evidence is kept in the card's confirmed import metadata.

The backend can use two neighboring matches when one purchase between them has a reciprocal, unique card/type/date/amount correspondence. Payments and account-only rewards are excluded. A complete equivalent group with equal counts, posting states, reward values and components can reconcile at group level. The database keeps one link per occurrence and identifies the method as **Equivalent purchase group**. The links do not establish individual issuer attribution. Conflicting totals, components or references, incomplete groups, unconfirmed truncations, and unresolved dates may need review. Use **Match rewards** to select a ranked candidate, search the card's transactions or leave the observation unmatched. Clear a confirmed match explicitly before reassigning it.

Observed date ranges and their overlap describe captured activity. Verified coverage needs the issuer completeness checks or a valid account attestation. A covered purchase still missing issuer evidence more than three days after its posting or transaction date can appear as an unexplained purchase. That waiting period is a review heuristic. Partial ranges may leave a purchase awaiting evidence. A purchase before rewards history retains its calculated amount. Neither an absent observation nor a balance change counts as an observed earning.

### Reset household activity

In **Household settings**, expand **Reset household activity**. Check the household name and affected counts, type `RESET`, then submit. This clears the household's ledger, calculations and audits, observations and components, balances, coverage, receipts and previews, reconciliations, review items and transfer matches. Applied rules retain their proposal terms and decisions with obsolete evidence detached. Cards, account links, members, catalog, benefits, offers and dates survive.

New household creators can reset their household. A RosterDash administrator also needs membership in the selected household. On upgrade, a legacy household with a single login can reset immediately. For an existing shared household with no recorded administrator, a RosterDash administrator who belongs to it can perform the reset. Other shared logins retain their existing everyday editing permissions.

### Deploy this release to staging after review and merge

For a staging database already on PR #58, the only new schema object is `perkfolio_household_activity_controls`. The rerunnable project migration creates it without rewriting historical activity. Both administrator identity and reset generation must outlive the batches and receipts deleted by reset.

In the PythonAnywhere staging Bash console, use the source and virtualenv listed on the staging Web tab, with its usual staging database configuration loaded.

```bash
(
  set -eu
  read -r -p 'Staging checkout directory: ' PF_STAGE_SOURCE
  read -r -p 'Staging virtualenv directory: ' PF_STAGE_VENV
  read -r -p 'Exact staging database name: ' PF_STAGE_DB
  cd "$PF_STAGE_SOURCE"
  test "$(git branch --show-current)" = stage
  test -z "$(git status --porcelain)"
  git fetch origin stage
  git merge --ff-only origin/stage
  "$PF_STAGE_VENV/bin/python" -m pip install -r requirements.txt
  "$PF_STAGE_VENV/bin/python" -m scripts.migrate_perkfolio --database "$PF_STAGE_DB"
  "$PF_STAGE_VENV/bin/python" -m pytest -q tests/test_perkfolio*.py
)
```

Run the browser tests on a validation host with Playwright and Chromium installed. Reload the staging app from the Web tab after the migration and regressions succeed. The migration also supports a fresh installation. A code rollback can retain the additive table. A reset permanently removes the selected household's activity.

### Owner verification on a disposable staging household

- [ ] Import the synthetic multi-card capture. Compare new net spending, recognized transactions, shared account balances, separate miles/points and pending amounts. Verify Activity is unchanged until confirmation.
- [ ] Confirm once, inspect the JSON receipt and repeat the import. Both financial and rewards new counts should be zero. Repeat with changed local UUIDs, punctuation and equivalent ticket masks.
- [ ] Check repeated airline purchases and mixed pending/posted activity. Confirm that all occurrences remain and pending transitions retain existing links. Check differently valued groups stay in review.
- [ ] Compare historical calculated-only purchases with an unexplained purchase inside verified rewards coverage. Open an unmatched observation, search the card's transactions, select a candidate and confirm.
- [ ] Open a preview in a second tab. Reset the disposable household after checking its name. Verify the old preview fails, the card IDs, approved rules and shared accounts survive, and a second household is untouched.
- [ ] Import the full capture into the reset household and repeat it. Check initial counts and idempotency at desktop and mobile widths.

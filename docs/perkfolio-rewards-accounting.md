# Perkfolio rewards accounting

For Connect JSON upload, nullable posting fields, PythonAnywhere migration and the owner acceptance checks, see the [Connect importer guide](perkfolio-connect-import.md).

Perkfolio calculates expected purchase rewards from catalog versions and card rules. It stores issuer observations in the existing `ObservedReward` table and links purchases and refunds through the existing `RewardMatch` records. Rewards-account balances are observations with their own history. Balance creation, coverage attestation, and reconciliation create no rewards evidence.

## Release scope

The release prioritizes a reliable ledger of card transactions, merchants, spending categories, issuer-reported rewards, and expected rewards. Manage balances and import timing manually. Balance and statement validation are available as backend workflows for separate follow-up.

### Known deferred limitations

- **Pending rewards crossing an available-balance checkpoint.** When the opening available balance already includes a pending earning and the issuer posts it after the checkpoint with a different activity date, validation can count the same earning again without a warning. Use the issuer balance for manual tracking. [PR #54 review finding](https://github.com/pwinterh-ux/FantasyHub/pull/54#discussion_r4847594833)
- **Previous statement close after a short month.** Without a saved prior close, validation can infer January 28 as the previous close for a February 28 statement on a card configured to close on day 31. This can include earlier unmatched evidence and request coverage for extra days. Supply the known start and end dates to the validation endpoint when checking that period. [PR #54 review finding](https://github.com/pwinterh-ux/FantasyHub/pull/54#discussion_r4847594844)

### Data for upcoming features

| Feature | Available data | Fields or service interfaces to add when needed |
| --- | --- | --- |
| Spending totals | Each transaction has a card ID, normalized merchant, issuer category, transaction and post dates, signed amount, and type. The card provides its household and current owner. | Add a household-scoped aggregation service with an explicit date basis and common spending categories. Historical owner reporting would require effective-dated ownership or saved attribution because card ownership is editable. |
| Welcome bonus eligible spending | Transaction type, dates, amount, and `eligible_spend` provide a starting point. `eligible_spend` records gross purchases. | Add an offer-specific eligibility service with issuer exclusions, the applicable date basis, and refund treatment. Track import coverage if the service reports progress as complete. |
| Card opening dates and bonus deadlines | `HouseholdCard.opened_on` is required. `welcome_offer` stores a free-text note. | Store structured offer terms such as the spending threshold and deadline or qualification window. |
| Refund-adjusted spending | `kind` and signed `original_amount` support period net purchases by subtracting refunds, with payments and fees excluded. | For allocating refunds back to the original purchase or bonus window, add a reliable purchase-to-refund association and handling for partial refunds. |
| Historical earning rates | Effective-dated catalog versions, card rules, calculation snapshots, components, recalculation history, and matched issuer observations capture configured and observed rates. | Provide a date-scoped comparison service that reports provenance and keeps reward programs and units explicit. |
| Best-card recommendations | The merchant and issuer category can be classified for each product. The catalog and approved rules supply product and owned-card rates. | Provide a read-only quote and ranking interface. Comparing programs needs reward valuations, and some offers need inputs such as purchase channel and cap usage. |
| Historical spending simulations | Saved amount, type, dates, merchant, and issuer category can be replayed against a different catalog. | Add a side-effect-free quote interface that accepts a candidate product or card and an explicit date policy, and reports assumptions about caps, promotions, and missing issuer details. The current calculator is tied to a household card. |

## Chase rewards imports

Use **Match rewards → Preview matches** on the card. The parser accepts signed and comma-separated rewards, the Chase `Redemption` label, and mixed posted and current/pending sections. Every response identifies the failed entry by position. The current/pending section records pending observations. Entries without a heading retain unknown posting status. Purchases and refunds require the dollar amount in pasted Chase activity. The advanced structured input accepts six columns with an optional seventh posting-status column.

```text
Posted activity
Transfer points to partners
Dec 5, 2026
Redemption
-24,000 pts
Show more transaction details
Transfer points to partners
Nov 30, 2026
Redemption
-257,000 pts
Show more transaction details
Combine points
Nov 30, 2026
143,223 pts
Show more transaction details
```

A generic partner transfer keeps the issuer description and signed movement. The destination is unknown. Combine points uses the sign to distinguish incoming from outgoing movement. Purchase and refund evidence uses the exact and potential matching flow from PR #53. Pending purchase evidence may link to a transaction for review. It contributes to an explicitly available rewards balance, and it is excluded from posted statement earnings and rule discovery.

An exact observation moving to posted updates the evidence in place. The preview keeps multiple identical account occurrences when they appear together and flags them for review. When the issuer provides a separate identical movement in a later paste, confirm **Import as a separate issuer activity occurrence** for that row. Identical uncertain rows remain outside the balance calculation until investigated. If a pending row and posted row have different dates or amounts, the available calculation holds the potentially superseded pending row for review when it finds a nearby same-description posting. Withdraw a known duplicate from **Match rewards** with a reason. Airline ticket masking, unit checks, and confirmation ownership continue to apply. Refresh any saved rewards paste preview from before the release.

## Accounting formulas and evidence

- **Actual movement** adds signed purchase earnings, refund reversals, welcome bonuses, promotional bonuses, internal incoming and outgoing transfers, partner transfers, other redemptions, and miscellaneous adjustments. It reads eligible issuer observations, including unmatched purchases. A reward match contributes only its evidence row. Pending movements are eligible in available scope. Unknown posting status, ambiguous identical evidence, and ambiguous date boundaries produce warnings.
- **Balance validation** uses `calculated = verified opening + actual movement` and `variance = issuer closing − calculated`. A coverage assertion records the days for which the reviewer has the complete issuer activity. The service lists uncovered spans, even when the variance is zero. It distinguishes reconciled, within tolerance, unexplained variance, missing opening or closing, incomplete coverage, ambiguous ordering, and pending activity. Declare end-of-day explicitly when the issuer provides that basis. For timed snapshots, the issuer activity still has day precision and a boundary-day row may remain ambiguous.
- **Estimated balance** adds expected rewards for unmatched transactions to opening plus observed movement. It holds out estimates near unmatched purchase evidence on the same card because the rows may refer to the same earning. The response identifies every included transaction. The estimate is always labeled `estimated`.
- **Statement validation** reports expected from eligible transactions, the matched expected subset, matched actual, unmatched actual, and account activity independently. `matched_variance = matched observed − matched expected`. The issuer-entered total remains independent. `unaccounted_earnings = issuer total − matched observed − unmatched observed`. Account activity has its own breakdown so transfers and redemptions never enter purchase earnings. Statement issuers can include bonuses in their total. Inspect the displayed account activity before interpreting the remainder. Historical closing dates remain attached to their original records.
- **Household portfolio** reports each distinct issuer account once per program and unit. Its total uses the latest snapshot per account in the selected scope. Each account reports its own snapshot date, and missing balances are counted. Dated portfolio movement can display posted net purchase rewards separately from transfers. A candidate transfer requires opposite signs, equal magnitudes, distinct accounts in the same program, and dates within three days. It remains unconfirmed until a reviewer confirms the two posted observations. Pairing does not alter balances or count transfers as earnings.

## Backend contracts

All JSON paths below are relative to `/perkfolio/api`. Authenticate using the existing RosterDash session. Send `X-CSRF-Token` from `GET /session` for POST requests. Dates are ISO strings. Monetary and rewards decimals use strings. A validation failure returns 400, a missing or out-of-household record returns 404, a missing CSRF token returns 403, and a stale impact or conflicting write returns 409. Successful balance creation returns 201.

| Method and path | Input and result |
| --- | --- |
| `GET /cards/{card}/balances?scope=posted` | Account ID, latest active snapshot, and history including superseded observations. Omit scope to include legacy saved balances. |
| `POST /cards/{card}/balances` | `balance`, `observed_on`, `scope`, optional `observed_at` with UTC offset, `day_end`, and `notes`. Set `checkpoint: true` and `confirm: true` for a verified opening. Use `supersedes_id` and `confirm: true` to replace a snapshot in its existing scope. |
| `GET /cards/{card}/balance-validation?opening_id=1&closing_id=2` | Status, balances, variance and movement detail. Optional `tolerance` is an absolute tolerance in the account unit. Replace `closing_id` with `through=2026-12-31` for an estimate. |
| `GET /cards/{card}/movement?start=2026-11-01&end=2026-12-31&scope=posted` | Inclusive dated movement breakdown, source evidence IDs and transaction links, excluded entries, pending IDs, coverage gaps and warnings. |
| `GET /cards/{card}/coverage` and `POST /cards/{card}/coverage` | List attestations. POST accepts `start`, `end`, `scope`, and `confirm: true`. Use `revoke_id` with confirmation to invalidate an attestation. |
| `POST /cards/{card}/share-account` | `destination_card_id` and `confirm: true`. The additional card must have no rewards-account history. The destination must share the household, member owner and rewards program. |
| `GET /households/{household}/portfolio?scope=posted` | Latest account snapshots grouped by program and unit. Optional `start` and `end` add dated movement. |
| `GET /households/{household}/transfer-candidates?start=2026-11-01&end=2026-12-31` | Potential outgoing/incoming evidence ID pairs and date differences. |
| `POST /households/{household}/transfer-candidates` | Confirm both posted observations with `outgoing_id`, `incoming_id`, `notes`, and `confirm: true`. |
| `POST /cards/{card}/evidence/{evidence}/account-review` | Confirm an identical occurrence with `confirm: true` and `notes`. To classify an unclassified account occurrence, supply `kind`, `notes`, and `confirm: true`. |
| `GET /cards/{card}/statement-validation?closing_on=2026-12-25` | Statement validation and coverage. Alternatively give `start` and `end` for an arbitrary posted-date range. |
| `GET /cards/{card}/discrepancies` | Transaction and evidence IDs, amount, merchant, card and product, category, effective rates, rule IDs, variance and possible cause. Optional `start` and `end` filter the transaction dates. |
| `GET /cards/{card}/proposals` and `POST /cards/{card}/proposals` | List stored proposals or refresh them with existing evidence. Repeat scans reuse the same issue identity. |
| `GET /cards/{card}/proposals/{proposal}` and `POST /cards/{card}/proposals/{proposal}` | Read terms, support, conflicts and decision history. POST accepts `action`, reviewer notes, and the fields required for that action. |
| `GET /cards/{card}/proposals/{proposal}/impact` | Read-only impact for `operation=apply` (default), `reverse` or `recalculate`. Recalculation accepts `transaction_id`, `merchant`, `category`, `start` and `end` within the approved rule's applicability. Omit the filters for the entire card rule. |
| `GET /cards/{card}/transactions/{transaction}/calculation-history` | Before/after component snapshots with reviewer, proposal, operation and timestamp. |

For example, record a posted end-of-day opening using this JSON body.

```json
{
  "balance": "250000.00",
  "observed_on": "2026-11-29",
  "scope": "posted",
  "day_end": true,
  "checkpoint": true,
  "confirm": true
}
```

The response includes `id`, `account_id`, `program_id`, `unit`, `checkpoint`, `scope`, the captured date and balance, and audit metadata. Record the closing observation with the same scope and call the validation endpoint using both IDs. A partial validation can return `"status": "incomplete_activity_coverage"` together with the calculated balance, variance, and `movement.coverage_gaps`.

### Review and recalculation lifecycle

1. Scan a card after confirming its matches. A review item can identify a single material discrepancy. A proposal requires recurring support. The discovery service groups by card, merchant or category, configured rules and effective multiplier. Multiple supporting merchants are required for a category proposal. Contradictory matched observations within its observed window appear in the evidence and lower its strength. An observed window does not supply effective dates.
2. POST `action: "edit"` and a `terms` object. Fields are `scope` (`merchant`, `category`, or `promotion`), `selector`, `mode` (`total`, `bonus`, or `classification`), `multiplier`, `effective_from`, `effective_through`, and `category` for classification corrections. Use ISO dates for both effective boundaries. A card-specific multiplier can replace the total rate or add an explicitly sized bonus. A 3× total on a 1× base uses 1× base and 2× difference.
3. GET the impact. It includes affected transactions and date range, before and after expected totals and components, observed values, variances, discrepancy counts, overlap conflicts, and a signed preview token. The token belongs to the reviewer, card and proposal and expires in 15 minutes.
4. POST `{"action":"approve","confirm":true,"preview_token":"…"}`. Open a fresh impact and POST the same fields with `"action":"apply"`. Approval records a decision. Application installs the card rule and recalculates within a single transaction. If the approved impact changes, POST `return_to_review`, refresh the impact and approve the revised result.
5. Reviewers can choose `review`, `reject`, `dismiss`, `rounding`, `leave_unresolved`, `match_correction`, or `catalog_correction`. A match correction also requires confirmation and the evidence and transaction IDs. A catalog correction records the independent evidence requested for a separate catalog change. Household reviewers do not have global catalog write access.
6. Preview `operation=reverse` and confirm `action: "reverse"` to disable an applied rule and recalculate its range. The prior rule, audit entries, matches, and issuer evidence remain available. An applied rule can also be recalculated with a fresh scoped `recalculate` preview. Exact operation replays are idempotent.

Discrepancy tolerances default to an absolute 0.02 program units and a relative 0.005 of expected rewards. Override them using `PERKFOLIO_DISCREPANCY_ABSOLUTE` and `PERKFOLIO_DISCREPANCY_RELATIVE`. The configured comparison uses the greater tolerance.

The rule engine retains dated catalog selection, merchant/category classification and component rounding to hundredths. Existing legacy merchant overrides retain precedence. The approved adjustment then applies a replacement rate, additive bonus, or merchant classification correction. Overlap checks use the calculation engine's product-specific classifier for the shared effective dates and consider all supported issuer categories, including for purchases that have yet to be imported. Preview and application revalidate the impact under the card write lock. If stored rules conflict at calculation time, the transaction and actual evidence remain available and Perkfolio flags the expected reward calculation for review. The engine also suppresses a card bonus when a catalog promotion applies.

Service modules are `services/reward_accounts.py` for issuer accounts and balances, `services/reconciliation.py` for evidence matching and statement validation, `services/discrepancies.py` for analysis and proposal generation, and `services/rule_review.py` for decisions, impact and application. `accounting_routes.py` binds these services to authenticated requests.

## PythonAnywhere staging

After the PR is approved and merged into `stage`, copy the staging source checkout, virtualenv and exact database name from the **Web** tab and staging configuration. Use the existing staging config, including the staging WSGI `PERKFOLIO_ENABLED` setting, and take a staging database backup before running the migration. Run the following in a PythonAnywhere Bash console.

```bash
(
  set -euo pipefail
  read -r -p 'Staging source directory: ' ROSTERDASH_STAGE_SOURCE
  read -r -p 'Staging virtualenv directory: ' ROSTERDASH_STAGE_VENV
  read -r -p 'Staging MySQL database name: ' ROSTERDASH_STAGE_DATABASE
  export ROSTERDASH_STAGE_DATABASE
  cd "$ROSTERDASH_STAGE_SOURCE"
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only FETCH_HEAD
  "$ROSTERDASH_STAGE_VENV/bin/python" - <<'PY'
import os
from app import create_app, db

with create_app().app_context():
    if db.engine.dialect.name != "mysql" or db.engine.url.database != os.environ["ROSTERDASH_STAGE_DATABASE"]:
        raise SystemExit("Configured database is not the expected staging MySQL database")
PY
  "$ROSTERDASH_STAGE_VENV/bin/python" -m scripts.migrate_perkfolio --database "$ROSTERDASH_STAGE_DATABASE"
)
```

Reload the staging web app in the **Web** tab after the migration succeeds. The migration extends the existing Perkfolio migration, creates the rewards balance, coverage, account-link, evidence review, confirmed transfer, rule and audit tables, and adds posting and duplicate-review fields plus a range index to issuer evidence. Legacy balance/date values are copied into unverified, unscoped observations. The existing catalog, transactions, reward matches, and statement records are retained. The command is rerunnable. MySQL DDL can commit independently of data updates. If schema creation is interrupted, rerun on the same verified database.

For rollback, reverse any newly applied card rule whose recalculation needs to be undone before restoring the previous application. Merge a staging revert through the normal PR process, then run the fetch and fast-forward commands above and reload the staging web app. Keep the additive schema and confirmed evidence in place. The migration's `--downgrade` remains for unused databases and rejects populated installations. Any confirmed issuer evidence imported during the release stays available when the accounting version is redeployed.

### Local verification

```bash
python -m pytest -q tests/test_perkfolio.py tests/test_perkfolio_accounting.py
python -m pytest -q tests/test_perkfolio.py tests/test_perkfolio_accounting.py -k 'mysql or migration or catalog'
python -m pytest -q
```

### Manual staging verification

1. Check the existing preservation account before and after migration. Confirm its prior transactions, matches, and totals, and find its legacy snapshot through `GET /cards/{card}/balances`. [Staging checklist](perkfolio-staging.md#manual-staging-checklist)
2. Run the Chase CSV and reward matching checks on test cards. Confirm card-scoped deduplication, household attribution, preserved merchant and issuer category, and exact and potential matches. [Staging checklist](perkfolio-staging.md#manual-staging-checklist)
3. On a fresh Ultimate Rewards card, paste the partner redemptions and Combine points example above. Verify the signed account movements, then repeat the paste and check the evidence count. Verify that the United card rejects points evidence.
4. Record a balance and observation date for a test card. Verify that the saved manual observation is visible after reloading the card or fetching its balance history.
5. On a test card with recurring confirmed discrepancies, refresh the proposals, set explicit dates, preview, approve, and apply. Check the transaction audit history and existing matches. Verify that an overlapping proposal is blocked and that reversing the applied rule restores the prior expected calculation.
6. Access the same account, balance, and proposal URLs using a second RosterDash user without household access. Verify the requests return 404.

For balance reconciliation follow-up, a posted end-of-day opening of `500000` on November 29 and closing of `362223` on December 6 reconcile the example account activity with coverage for November 30 through December 6. Revoke coverage to check the incomplete-coverage status. For statement validation follow-up, verify the historical close, expected and observed earnings, and separate account movements through the statement endpoint.

The next UI PR can use these contracts for the portfolio, balance history and validation, statement detail, review inbox, and a dedicated proposal and impact flow. Current limitations include English Chase paste layouts, date-level issuer movement precision, account coverage based on reviewer attestations, and no automatic cap modeling, partner identification, or currency conversion. Card sharing applies prospectively. Existing rewards histories need issuer evidence and a reviewed migration before any historical account consolidation.

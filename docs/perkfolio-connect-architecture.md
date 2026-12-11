# Perkfolio Connect integration architecture

Perkfolio is the permanent system of record. An extension capture is a time-stamped observation of what the issuer displayed, with per-dataset coverage. A capture may contain financial transactions, rewards, or both. A complete issuer view describes the selected account window at capture time.

## Shared import service

The Imports & review page accepts Chase Connect 1.1 sessions and 1.0 rewards captures. The Flask routes handle multipart upload, CSRF, form choices and receipt rendering. The service in `perkfolio/services/connect_import.py` takes the authenticated actor and household, creates the preview, plans each card and owns the confirmation transaction. Direct submissions call the same preview service under the household lock.

The JSON adapter validates the versioned extension schema and normalizes only the fields used by Perkfolio. The source-local card and row UUIDs have no ledger identity. An optional `card_identity.perkfolio_card_id` is checked against household membership and supplied issuer, program, unit, product, member and ending. Manual choice is limited to compatible household cards.

A preview uses an existing `ImportBatch` with a one-hour confirmation lifetime. Confirmation rechecks its payload digest, authorization, card mappings and a digest of the newly computed plan while holding database locks. SQLite reserves the writer transaction and MySQL locks the batch and household cards before ledger comparison. A stale plan receives a refreshed preview. Confirming the same preview returns its original receipt. A failed multi-card confirmation rolls back every card.

Confirmed imports retain one batch per card. The first carries the session receipt. Per-card metadata retains dated summaries, snapshot provenance, coverage evidence and hashed issuer references. Transactions, calculations, reward observations, matches, balances and review items use the existing accounting tables. The owner guide describes posting-date semantics, migration and private validation. [Connect importer guide](perkfolio-connect-import.md)

- Resolve captures to stable household card IDs and accept each valid financial or rewards dataset independently. Accept full and partial snapshots, and report potential coverage gaps without blocking otherwise valid observations.
- Upsert incrementally and account for occurrence multiplicity when comparing overlaps across CSV, rewards paste, and extension JSON. Preserve distinct repeated purchases. Extension-generated capture and row IDs describe local observations and should never serve as permanent transaction identities.
- Skip unchanged records efficiently. Preserve historical transactions, reward observations, and confirmed matches. A row missing from a subsequent capture cannot trigger deletion or unlinking. Missing incoming fields cannot overwrite richer data, and stale observations cannot displace newer confirmed evidence.
- Treat extension-proposed matches as candidates. Validate the evidence independently using card, date, amount, merchant, occurrence count, and other available corroboration. Preserve ambiguous candidates for review.

## Read-only card directory

The staging extension reads `/perkfolio/api/households/<id>/connect/directory` after a trusted click on **Start Connect session**, or **Sync cards** in the popup. The endpoint checks membership and returns masked card identities, names, stable IDs, activity generation and compact checkpoints derived from confirmed Connect receipts. The card model has an opening date and no closure field. Listed cards are active once their opening date is reached.

The browser supplies the existing Flask login cookie. The sender must be the extension's own top-frame script on the exact staging origin. No transferable connection token or permanent credential is issued. The extension obtains the existing session CSRF value from the household-scoped session endpoint immediately before posting JSON. It keeps the value in memory for that request. No extension messaging interface is exposed to the page.

## Captures, previews and confirmation

Connected state is keyed by origin and household ID. Normal capture reads cached data locally. The disconnect action deselects the profile and preserves its captures for reconnection. Legacy standalone inventory stays separate. The registry retains a local UUID for each stable server card ID. Connected sessions, capture dates, record counts, export and submission times persist across restarts.

The preview endpoint validates CSRF, membership, generation and the existing schema. A household lock serializes duplicate checks and preview creation. The same actor sending identical bytes reopens the same live preview or confirmed import. An expired draft can be replaced. The extension constructs the destination from a checked household-relative preview path. Confirmation remains the existing form action.

A receipt-page notification triggers one authenticated GET for the pending import's compact receipt. The extension checks household, import ID and generation. It advances only accepted dataset checkpoints. A rejected or ambiguous row holds that dataset's date checkpoint until a clean capture is confirmed. Coverage and outstanding gaps come from the backend. The recommended overlap defaults to 14 days and is adjustable per connected household. Capture, export and submission each leave confirmed dates intact. A changed reset generation replaces prior checkpoints on refresh.

See the [staging release guide](perkfolio-connect-staging.md) for installation, isolated tests, deployment and acceptance.

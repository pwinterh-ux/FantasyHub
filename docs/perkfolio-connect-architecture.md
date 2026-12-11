# Perkfolio Connect integration architecture

Perkfolio is the permanent system of record. An extension capture is a time-stamped observation of what the issuer displayed, with per-dataset coverage. A capture may contain financial transactions, rewards, or both. A complete issuer view describes the selected account window at capture time.

## Shared import service

The Imports & review page accepts Chase Connect 1.1 sessions and 1.0 rewards captures. The Flask routes handle multipart upload, CSRF, form choices and receipt rendering. The service in `perkfolio/services/connect_import.py` takes the authenticated actor and household, creates the preview, plans each card and owns the confirmation transaction. A future authenticated transport can use the same service.

The JSON adapter validates the versioned extension schema and normalizes only the fields used by Perkfolio. The source-local card and row UUIDs have no ledger identity. An optional `card_identity.perkfolio_card_id` is checked against household membership and supplied issuer, program, unit, product, member and ending. Manual choice is limited to compatible household cards.

A preview uses an existing `ImportBatch` with a one-hour confirmation lifetime. Confirmation rechecks its payload digest, authorization, card mappings and a digest of the newly computed plan while holding database locks. SQLite reserves the writer transaction and MySQL locks the batch and household cards before ledger comparison. A stale plan receives a refreshed preview. Confirming the same preview returns its original receipt. A failed multi-card confirmation rolls back every card.

Confirmed imports retain one batch per card. The first carries the session receipt. Per-card metadata retains dated summaries, snapshot provenance, coverage evidence and hashed issuer references. Transactions, calculations, reward observations, matches, balances and review items use the existing accounting tables. The owner guide describes posting-date semantics, migration and private validation. [Connect importer guide](perkfolio-connect-import.md)

- Resolve captures to stable household card IDs and accept each valid financial or rewards dataset independently. Accept full and partial snapshots, and report potential coverage gaps without blocking otherwise valid observations.
- Upsert incrementally and account for occurrence multiplicity when comparing overlaps across CSV, rewards paste, and extension JSON. Preserve distinct repeated purchases. Extension-generated capture and row IDs describe local observations and should never serve as permanent transaction identities.
- Skip unchanged records efficiently. Preserve historical transactions, reward observations, and confirmed matches. A row missing from a subsequent capture cannot trigger deletion or unlinking. Missing incoming fields cannot overwrite richer data, and stale observations cannot displace newer confirmed evidence.
- Treat extension-proposed matches as candidates. Validate the evidence independently using card, date, amount, merchant, occurrence count, and other available corroboration. Preserve ambiguous candidates for review.

## Read-only card directory

A future authenticated Perkfolio endpoint will return only the household card metadata needed for attribution. Include the stable Perkfolio card ID, issuer, product, masked ending, household member, and rewards program. Keep the stable Perkfolio ID separate from the extension's local card ID.

Cache the directory in `chrome.storage.local` and retain existing local mappings through upgrades. Refresh is user-initiated. Capture can use the cached directory without requesting a refresh. Conflicting mappings require explicit resolution.

## Capture and import checkpoints

Track these fields separately for each card's financial activity and rewards activity.

| Field | When it advances |
| --- | --- |
| Last capture timestamp | After local capture succeeds |
| Oldest and newest observed transaction dates | From the captured dataset and its observed coverage |
| Last export timestamp | After a successful export |
| Last confirmed import timestamp and coverage checkpoint | After the backend confirms the corresponding import |

Exporting JSON never advances the confirmed import checkpoint. A future direct import response can return confirmed checkpoints for the affected card and dataset. Manual upload should eventually return the same confirmation to the extension through a lightweight handoff. The server owns authoritative coverage assessment. Local checkpoints guide what a user captures next.

Version 0.1.11 stores card mappings and capture history locally. Manual confirmation now produces the server receipt. The directory endpoint, direct API submission and extension checkpoint handoff remain future work.

## Household sessions and resets in the next release

**Start Connect session** will return the authenticated household's card directory, activity generation and confirmed financial/rewards checkpoints. The extension will persist them in `chrome.storage.local`, keyed by household, stable card ID and dataset. At session start or manual refresh, a changed generation invalidates every cached checkpoint for that household and restores the full initial capture checklist. Card mappings can survive the reset. Capture and export times remain informational. Only a successful confirmation receipt for the current generation advances the confirmed checkpoint.

The owner will sign in to the issuer normally, navigate to each financial and rewards screen, capture each displayed page once, and review the per-card completion checklist. **Send to Perkfolio** will use the existing preview service and open its household review URL. One confirmation will commit the reconciled ledger and return that receipt. The design needs no issuer credentials, private issuer API or automated navigation.

The current release serializes Connect confirmation and reset on the household before taking card locks. CSV and rewards paste confirmations already serialize on each card. The additive household activity control stores reset authority and a generation independent of deletable batches. The generation participates in Connect signatures, signed CSV preview payloads and rewards paste confirmations, including previews whose ledger would otherwise still appear empty.

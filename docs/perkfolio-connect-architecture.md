# Perkfolio Connect integration architecture

Perkfolio is the permanent system of record. An extension capture is a time-stamped observation of what the issuer displayed, with per-dataset coverage. A capture may contain financial transactions, rewards, or both. A complete issuer view describes the selected account window at capture time.

## Shared import service

Manual schema 1.1 JSON upload and future direct API submission will use the same authorized backend import service. Reuse the existing [CSV, Chase rewards import, and reconciliation infrastructure](perkfolio-rewards-accounting.md) where practical.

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

Prefer extending existing import history and reconciliation infrastructure for this work. Version 0.1.11 stores local card mappings and capture history. The import service, directory endpoint, checkpoint handoff, migrations, and API submission belong to future integration work.

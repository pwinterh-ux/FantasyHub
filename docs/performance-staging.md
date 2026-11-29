# Performance on PythonAnywhere staging

Performance reads season-to-date matchup history for each user's connected leagues. It imports from Week 1 through the completed NFL week, calculates actual and strategy-adjusted records separately, and retains valid results through failed refreshes. Use the Performance tab to set strategy, inspect matchups, and retry imports. The dashboard reads the database for ordinary views and strategy changes.

## Staging deployment

1. Review the feature branch and merge it into `stage` through the repository's normal review workflow. The commands below assume the staging web app already serves a `stage` checkout. In PythonAnywhere's **Web** tab, select the staging hostname. Copy its **Source code** path, **Virtualenv** path and staging MySQL database name. Confirm the WSGI configuration uses that checkout and the staging environment's `config.py` or environment variables. [PythonAnywhere Flask setup](https://help.pythonanywhere.com/pages/Flask/)
2. Open a PythonAnywhere Bash console for the staging app's virtualenv. Set the three values below from the staging configuration, then run the block. Use the existing staging settings for both the Bash console and WSGI. The guard compares the configured database name to the exact staging database name before running the migration.

```bash
export ROSTERDASH_STAGE_SOURCE='/home/YOUR_ACCOUNT/PATH_TO_STAGE_CHECKOUT'
export ROSTERDASH_STAGE_VENV='/home/YOUR_ACCOUNT/.virtualenvs/STAGE_VIRTUALENV'
export ROSTERDASH_STAGE_DB='YOUR_ACCOUNT$STAGE_DATABASE'

(
  set -eu
  cd "$ROSTERDASH_STAGE_SOURCE"
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only origin/stage
  "$ROSTERDASH_STAGE_VENV/bin/python" - <<'PY'
import os
from app import create_app, db
from scripts.migrate_weekly_results import migrate

with create_app().app_context():
    if db.engine.dialect.name != 'mysql' or db.engine.url.database != os.environ['ROSTERDASH_STAGE_DB']:
        raise SystemExit('Staging migration stopped because the configured MySQL database differs.')
    migrate()
    print('Performance tables are ready in the staging database.')
PY
)
```

3. Confirm the console reported success, then use **Reload** for the staging site in the **Web** tab. Open `/performance` on the staging hostname and inspect the staging error log while running the checklist. No new settings, package installs, workers, task schedules, or routing changes are required. The feature uses the existing Flask secret, MySQL configuration, connected accounts, and MFL API settings. [PythonAnywhere web app reload](https://help.pythonanywhere.com/pages/ReloadWebApp/)

The standalone migration command is `python scripts/migrate_weekly_results.py`. It runs against the app's configured database and can be repeated. It creates the five tables below.

| Table | Stored data |
| --- | --- |
| `league_performance_preferences` | Strategy and provider sync metadata, unique by user-owned league connection and season |
| `performance_seasons` | Latest verified completed NFL week by season |
| `performance_weeks` | Data coverage, availability, team count and sync timestamps by connection/week |
| `weekly_team_scores` | One decimal score per team/week, with nullable optimal points reserved for future use |
| `weekly_matchup_results` | Official or verified W/L/T per contest, with a stable key and optional opponent |

All tables are additive. The owned league foreign keys cascade to its history when the connection is deleted. To roll back the staging application, redeploy its previous known-good commit and reload the staging web app. The old version can run with the additive tables in place.

## Manual staging validation

- Sign in with MFL and Sleeper connections for the current season. Confirm the Performance tab is reachable on desktop and mobile, and that another signed-in user's connections and details remain inaccessible.
- Initialize results on an account with historical games. Check Week 1 and the most recently completed week against each provider. Confirm the current in-progress week is absent. Close and reopen the page during a large import, then use Refresh Results to resume.
- Compare a private MFL league, a doubleheader, a bye, a zero-point game, and an MFL all-play league against the provider's commissioner view. Confirm each scheduled contest counts once.
- Compare Sleeper's median result, custom score overrides, and at least one playoff or consolation pairing against the provider. Include a score exactly at the median if available. Check a league with no verified owned roster and confirm the diagnostic.
- Set a losing league to Tanking and confirm the actual result remains `L` while the strategy result counts as a success. Switch it to Contending and Neutral. Check both result-color modes, sorting, platform/strategy/week filters, and the detail dialog.
- Check rank, all-play and schedule luck for a league with full scoring coverage. With missing data, verify the coverage warning and confirm the week is ineligible for a perfect-strategy designation where configured leagues lack result coverage.
- Refresh twice and confirm records remain stable. Check that a disconnected or expired provider connection leaves other leagues refreshable and that previously imported results remain available. Re-run the staging migration and verify the results persist.
- Smoke-test Leagues, Matchups and Tools after the reload, and review staging error logs. Check progress and responsiveness on an account with approximately 50 leagues.

## Coverage and follow-up

- Weekly finality is based on Sleeper's NFL state. The import starts with completed NFL weeks and skips the current leg. The week boundary is conservative while the provider has yet to advance. The page shows the most recently verified boundary after a refresh. If later state checks fail, Refresh Results uses the last verified cutoff. A first-time refresh requires access to the Sleeper NFL state endpoint even for an MFL-only account.
- MFL's documented full-season `schedule` and `weeklyResults` `W=YTD` XML shapes were verified against public historical exports. The supplemental call is conditional. All-play standings require explicit franchise results in a field matchup. The field parser has fixture coverage, and live all-play payloads still need staging validation. Repeated same-opponent MFL matchups require a distinct provider identifier or home/away marker to count separately.
- Sleeper's median is regular season only. Single-week postseason outcomes use official brackets when those resolve the pairing. Multi-week rounds and unresolved playoff ties are marked unsupported. Missing league-wide scoring coverage leaves rank, all-play, and schedule luck blank. MFL league phases are taken from explicit export markers when available.
- Imported history is owned by its RosterDash connection. Two users in a shared league have separate preferences and their own authorized snapshots. Large refreshes run as sequential, resumable requests in the browser. Keep the page open to complete a pass.
- Useful follow-up work is to capture anonymized live fixtures for MFL all-play variants and Sleeper multi-week playoffs, then add support only for shapes with verified official outcomes.

Provider references. [MFL API exports](https://api.myfantasyleague.com/2026/api_info?STATE=details) · [Sleeper API and brackets](https://docs.sleeper.com/) · [Sleeper median game rules](https://support.sleeper.com/en/articles/3971690-extra-game-each-week-against-league-median)

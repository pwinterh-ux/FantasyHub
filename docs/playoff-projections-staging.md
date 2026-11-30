# Playoff projections on PythonAnywhere staging

My Leagues reads cached projections and shows coverage across current-season connections. **Refresh Playoff Odds** fetches verified league inputs, fills missing Performance scoring and calculates each league independently. Refresh Assets and Refresh Results follow up with projection refreshes for the leagues they processed. Keep the browser page open during a refresh. Completed steps are persisted and a retry can reuse recently saved work.

## Deploy to staging

Land the reviewed change on `stage` through the repository’s normal PR workflow. On the PythonAnywhere **Web** tab for the staging hostname, confirm that the source directory is `~/rosterdash-stage`. Copy the staging virtualenv path and the exact staging MySQL database name. Use the staging app’s existing configuration in the console.

```bash
export ROSTERDASH_STAGE_VENV='/home/YOUR_ACCOUNT/.virtualenvs/STAGE_VIRTUALENV'
export ROSTERDASH_STAGE_DB='YOUR_ACCOUNT$STAGE_DATABASE'

(
  set -eu
  cd "$HOME/rosterdash-stage"
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only origin/stage
  "$ROSTERDASH_STAGE_VENV/bin/python" - <<'PY'
import os
from app import create_app, db
from scripts.migrate_weekly_results import migrate as migrate_performance
from scripts.migrate_playoff_projections import migrate

with create_app().app_context():
    url = db.engine.url
    if url.get_backend_name() != "mysql" or url.database != os.environ["ROSTERDASH_STAGE_DB"]:
        raise SystemExit("Migration stopped because the app is pointed at a different database.")
    migrate_performance()
    migrate()
    print("Playoff projection tables are ready in the staging database.")
PY
)
```

Reload the staging web app from the **Web** tab after migration succeeds. Open `/leagues` and run the checklist below. The standalone command is `python scripts/migrate_playoff_projections.py`, run from the checkout with its configured environment. The production checkout is `~/fantasyhub`. For a staging rollback, restore the previous reviewed app revision and reload the staging web app. The additive tables can stay in place.

| Table | Stored data |
| --- | --- |
| `league_playoff_configurations` | Provider settings, verification state, precise standings, standings sync inputs, and latest refresh status for each owned connection and season |
| `playoff_future_matchups` | Stable matchups and byes by connection, season and week |
| `playoff_projection_snapshots` | Latest successful calculation or official result, including team, cutoff, model version, input fingerprint, freshness, and result details |

The migration is idempotent. The new rows cascade when an owned league connection is deleted. Historical scoring stays in `weekly_team_scores` and related Performance tables. The MFL projection standings snapshot stores decimal values without changing the existing My Leagues standings columns.

## Supported rules and source limitations

- **Sleeper** supports standard head-to-head leagues with 4, 6 or 8 playoff spots, including the regular-season median game. Standard six-team playoffs with two divisions put the division winners in the top two seeds and nominate wild cards by overall standing. Tiebreakers are overall record, points for and higher points against. The default documented coin toss is represented as an even allocation for exact ties. Exact division-leader ties are unresolved for the simulation. If more than 1% of draws are unresolved, the projection is unavailable. Commissioner seeding can still change the field. [Playoff qualification](https://support.sleeper.com/en/articles/2203518-how-do-playoff-teams-get-determined) · [Tiebreakers](https://support.sleeper.com/en/articles/4238872-can-i-set-tiebreakers) · [Median games](https://support.sleeper.com/en/articles/3971690-extra-game-each-week-against-league-median) · [Commissioner seeding](https://support.sleeper.com/en/articles/2528718-can-i-customize-my-league-s-playoff-seeding)
- **MFL** shows a directional estimate. The detected championship bracket sets the number of playoff spots. The model ranks all teams by overall winning percentage, with ties counted as half a win, then cumulative points for. It splits exact ties evenly in the estimate. Division qualification, special wild cards and custom seeding can change the actual playoff field. The model requires precise standings, a complete remaining schedule and sufficient finalized scores. It reuses stored Performance scores and fills gaps from the schedule export when reliable. Identifiable doubleheaders and explicit byes are supported. A complete published championship bracket supplies official qualification and seeds after the regular season. [MFL exports](https://api.myfantasyleague.com/2026/api_info?STATE=details) · [MFL fantasy playoff configuration](https://home.myfantasyleague.com/features)
- **Unsupported or unavailable** includes missing championship field size, incomplete schedules and inadequate completed scoring. Sleeper also checks for unknown seeding or unsupported division settings. The default Sleeper seed setting was verified with a public league. Other exported seed values are gated until their meaning is verified. Official Sleeper bracket membership is shown once the whole field is published. The official endpoint does not supply explicit seed numbers. [Sleeper API](https://docs.sleeper.com/)
- A live Sleeper sample returned every team for future weeks with zero-point placeholders. Its roster records agreed with the finalized cutoff, with small differences between official points totals and the weekly scoring exports. Refresh rechecks cached weeks when it detects this difference. When there is still a difference with a verified cutoff, the details disclose it and seeding uses the authoritative totals.

## Model and runtime

The model uses four or more league-wide covered, completed regular-season scoring weeks per team by default. Scores have a four-week exponential half-life. Small samples are shrunk toward the league mean and variance, and a league-relative variance floor limits overconfidence. Each team receives one normally distributed score per simulated week, rounded to the provider’s scoring precision. The same score is used for all of that week’s games. Points for are added once. The median adds a game result and leaves points against based on head-to-head opponents.

The default is `PLAYOFF_SIMULATIONS=10000` in Flask config. `PLAYOFF_MIN_HISTORY` defaults to four. A stable seed is derived from the versioned normalized inputs. The portfolio bubble range is 20–80%, inclusive. Stale results remain visible and are excluded from current coverage and the expected team count. Simulated 0% and 100% appear as less than 0.1% and greater than 99.9%. Clinched and eliminated labels require a complete published bracket. The model has no player, injury, trade, live-scoring or NFL bye-week inputs.

Local Python 3.12 benchmarks with ten remaining weeks, 10,000 draws, three runs per scenario, and no database or network time:

| Teams | Head-to-head | With median |
| --- | --- | --- |
| 12 | 0.68 s | 0.89 s |
| 24 | 1.33 s | 1.67 s |

These timings were recorded in the development container. Time a representative full refresh on PythonAnywhere separately.

## Manual staging validation

- Sign in with current-season MFL and Sleeper leagues. Confirm My Leagues loads cached data and the network panel shows no projection or provider request during the normal page load.
- Try a Sleeper league without existing Performance results. Refresh odds, compare the finalized cutoff, points and at least one remaining opponent against Sleeper, and verify seed distribution, matchup odds and expected record. Repeat with a median league and a supported two-division league.
- Refresh an in-season MFL league and confirm the **MFL estimate** label, the bracket size, and the note about winning percentage, points for and league-specific rules. Verify both matchups in a doubleheader. Check that missing or inconsistent inputs prevent a new estimate and that extreme simulated odds are displayed as estimates. After the regular season, verify qualification and seed against the published championship bracket.
- Check odds, seed and projected-finish sorting on desktop and mobile. Open an odds dialog and verify the roster details and refresh controls still work. Verify the strategy breakdown changes with the existing Performance preference and leaves individual odds unchanged.
- Interrupt a refresh and retry. Simulate a provider failure or expire one MFL connection and verify the remaining leagues continue. Check retained stale projections and the coverage count. Exercise both Refresh Assets and Refresh Results to confirm their projection follow-up.
- Use a second sign-in to check ownership enforcement. Remove a connection and verify its projection and future matchups are deleted. Run the migration a second time and verify retained projections are intact.
- Review staging error logs and time a refresh for a portfolio of about 50 leagues. Check that existing My Leagues and Performance views still load and respond as expected.

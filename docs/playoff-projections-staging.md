# Standings projections on PythonAnywhere staging

My Leagues reads saved projections on page load. **Refresh Projections** verifies league records and schedules, reuses Performance scoring, and calculates leagues independently. Refresh Assets and Refresh Results also refresh the projections for the leagues they processed. Keep the page open during refresh. A retry can reuse recently saved inputs.

## Update staging

After the PR lands on `stage`, confirm the staging source directory, virtualenv and database name in PythonAnywhere. Use the staging app's existing configuration and run the following in a Bash console.

```bash
export ROSTERDASH_STAGE_VENV='/home/YOUR_ACCOUNT/.virtualenvs/STAGE_VIRTUALENV'
export ROSTERDASH_STAGE_DB='YOUR_ACCOUNT$STAGE_DATABASE'
export ROSTERDASH_STAGE_USERNAME='YOUR_ROSTERDASH_USERNAME'

(
  set -eu
  cd "$HOME/rosterdash-stage"
  test "$(git branch --show-current)" = stage
  git fetch origin stage
  git merge --ff-only origin/stage
  "$ROSTERDASH_STAGE_VENV/bin/python" -m scripts.diagnose_playoff_projections \
    --database "$ROSTERDASH_STAGE_DB" --username "$ROSTERDASH_STAGE_USERNAME"
)
```

This release requires no schema migration on staging. It reuses `league_playoff_configurations`, `playoff_future_matchups`, and `playoff_projection_snapshots`. Version 1 snapshots show **Refresh required** until recalculated. Reload the staging web app from the PythonAnywhere **Web** tab, sign in, open `/leagues`, and click **Refresh Projections**. Rerun the diagnostic afterward to measure coverage.

```bash
cd "$HOME/rosterdash-stage"
"$ROSTERDASH_STAGE_VENV/bin/python" -m scripts.diagnose_playoff_projections \
  --database "$ROSTERDASH_STAGE_DB" --username "$ROSTERDASH_STAGE_USERNAME"
```

The diagnostic reads the saved statuses and freshness checks used by My Leagues. Its output contains league names, platforms, statuses, and reasons. It does not refresh providers, print credentials, or change database records.

## Model and provider coverage

- The same 10,000 simulated seasons produce Top 2, Top 6, expected final record, overall standings distribution, and remaining matchup win probabilities. Rankings use overall winning percentage, with ties counting as half a win, then precise cumulative points for. Exact ties share the tied positions evenly.
- The model uses at least four completed scoring weeks per team by default and weights recent scores with a four-week half-life. Each team draws one score per week. That score contributes once to points for and is reused for doubleheaders and median games. Official point totals initialize the projection.
- **MFL** uses league settings, standings, and the regular-season schedule. An explicitly marked schedule can establish the boundary when league dates are absent. Standings can supply team identities when franchise metadata is absent. Missing scoring precision is derived from available scores. Championship bracket data is optional and is displayed where it can be identified reliably.
- **Sleeper** supports verified regular-season matchups, explicit byes, and known median settings regardless of division count, playoff field size, seed type, or tournament format. The winners bracket can confirm official qualification after the regular season. The endpoint does not publish explicit seeds.
- At season end, the saved standings determine overall finish and threshold outcomes. Official bracket qualification and seed are supplemental fields. Stale projections remain visible and are excluded from current totals. Top 6 totals exclude leagues with six or fewer teams.
- Missing or inconsistent standings, unverifiable season boundaries, missing matchup data, insufficient scores, and provider connection failures can still prevent a projection. The model uses finalized inputs and has no live scoring or player-level forecasts.

## Manual staging validation

- Compare before and after coverage for the staging account. Record the applicable current-season league count, the number with up-to-date projections, and each remaining reason. Review whether leagues with sufficient data reach the 90–95% coverage target.
- Open My Leagues with the browser network panel visible. Confirm the page loads without a projection refresh or provider request. Refresh projections and confirm MFL and Sleeper leagues with nonstandard postseason settings get results when their regular-season data is complete.
- Compare records, official points, and at least one remaining opponent with each provider. Check an MFL doubleheader, a scheduled bye, and a Sleeper median league. Verify both thresholds come from the standings distribution and the three outcome buckets total approximately 100%.
- Check both probability buttons, all three sort controls, expanded rosters, and compact layouts. Verify the six-or-fewer-team Top 6 explanation and that stale or inapplicable results are excluded from the relevant portfolio totals.
- For a completed regular season, compare overall rank with final standings and compare official field membership and seed with the bracket where available. Check a league where official seeding differs from overall rank.
- Interrupt a refresh and retry. Confirm a failed league leaves a diagnostic while other leagues finish. Exercise Refresh Assets and Refresh Results, verify existing Performance scores and strategy labels, and check that another account cannot refresh the league.
- Note refresh duration and check staging logs for errors or rate limiting.

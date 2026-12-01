"""Persist bounded refresh steps and calculate projections from verified inputs."""
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json

from flask import current_app
from sqlalchemy import or_

from app import db
from models import (
    LeaguePerformancePreference as Preference, LeaguePlayoffConfiguration as Configuration,
    PerformanceSeason, PerformanceWeek, PlayoffFutureMatchup as FutureMatchup,
    PlayoffProjectionSnapshot as Snapshot, WeeklyTeamScore,
)
from services import performance_sync as perf
from services.mfl_client import MFLClient
from services.mfl_results import parse_schedule
from services.performance_results import COMPLETE, ProviderError, positive_int
from services.playoff_rules import (
    HISTORY, SCHEDULE, SETTINGS, STANDINGS, UNSUPPORTED, ProjectionError,
    mfl_bracket_settings, mfl_official_seeds, mfl_settings, mfl_standings,
    sleeper_official_field, sleeper_rules, sleeper_settings_subset, sleeper_standings,
    validate_sleeper_boundary,
)
from services.playoff_schedule import mfl_regular_season, mfl_schedule, sleeper_schedule
from services.playoff_simulation import (
    DEFAULT_SIMULATIONS, MIN_HISTORY, MODEL_VERSION, Game, Rules, Standing,
    estimate_strength, final_outcomes, simulate, standing_key,
)
from services.sleeper_results import parse_matchups

RESUME_FOR = timedelta(minutes=15)
STALE_AFTER = timedelta(hours=24)


def _connection_filter(model, leagues):
    return or_(
        model.mfl_league_id.in_([league.id for league in leagues if league.platform == "mfl"]),
        model.sleeper_league_id.in_([league.id for league in leagues if league.platform == "sleeper"]),
    )


def _identity(league):
    return {f"{league.platform}_league_id": league.id, "season": league.season}


def _lock_configuration(user, league, create=False):
    parent = perf.PLATFORMS[league.platform]
    owned = parent.query.filter_by(id=league.id, user_id=user.id, year=league.season)
    if owned.with_for_update().populate_existing().one_or_none() is None:
        raise ProjectionError(STANDINGS, "This league is no longer connected.")
    latest = perf.connections(user, league.season, league.platform, league.id)
    if not latest or latest[0].team_id != league.team_id:
        raise ProjectionError(STANDINGS, "The connected team changed. Refresh the league again.")
    config = Configuration.query.filter_by(**_identity(league)).with_for_update().populate_existing().one_or_none()
    if config is None and create:
        config = Configuration(**_identity(league), team_id=league.team_id)
        db.session.add(config)
        db.session.flush()
    return config


def _require_batch(user, league, batch, status="refreshing"):
    config = _lock_configuration(user, league)
    if config is None or config.generation != batch["generation"] or config.status != status:
        raise ProjectionError(SETTINGS, "This league's refresh has been replaced or completed.")
    return config


def _encode_standings(standings):
    return {team: {**asdict(row), "points_for": str(row.points_for), "points_against": str(row.points_against)}
            for team, row in standings.items()}


def _decode_standings(rows):
    return {team: Standing(**{**row, "points_for": Decimal(row["points_for"]),
                             "points_against": Decimal(row["points_against"])})
            for team, row in rows.items()}


def save_sleeper_asset_inputs(league, user, payload, rosters, matchups):
    """Reuse the settings and exact roster data already fetched by the asset refresh."""
    if league.year != perf.current_season():
        return
    # The asset sync has already loaded the roster rows it is updating. Avoid a
    # second provider call and keep the data captured here limited to projection inputs.
    settings = sleeper_settings_subset(payload)
    inputs = []
    for row in rosters:
        if not isinstance(row, dict) or not isinstance(row.get("settings"), dict):
            return
        keys = ("wins", "losses", "ties", "fpts", "fpts_decimal", "fpts_against", "fpts_against_decimal", "division")
        inputs.append({
            "roster_id": row.get("roster_id"), "owner_id": row.get("owner_id"), "co_owners": row.get("co_owners"),
            "settings": {key: str(row["settings"][key]) for key in keys if row["settings"].get(key) is not None},
        })
    config = Configuration.query.filter_by(sleeper_league_id=league.id, season=league.year).one_or_none()
    if config is None:
        # Creating a projection is handled by the next refresh under the same
        # parent row lock used for the prior asset update.
        connection = next(iter(perf.connections(user, league.year, "sleeper", league.id)), None)
        if connection is None:
            return
        config = _lock_configuration(user, connection, create=True)
    config.asset_inputs = {
        "league": settings, "rosters": inputs,
        "week": positive_int((payload.get("settings") or {}).get("current_week")),
        "matchups": [{"roster_id": row.get("roster_id"), "matchup_id": row.get("matchup_id")}
                     for row in matchups if isinstance(row, dict)],
    }
    config.asset_inputs_at = perf.now_utc()


def _save_games(configuration_id, games, timestamp, week=None):
    query = FutureMatchup.query.filter_by(configuration_id=configuration_id)
    if week is not None:
        query = query.filter_by(week=week)
    query.delete(synchronize_session=False)
    db.session.add_all(FutureMatchup(configuration_id=configuration_id, week=game.week, matchup_key=game.key,
                                    home_team_id=game.home, away_team_id=game.away,
                                    matchup_type="h2h" if game.away else "bye", refreshed_at=timestamp)
                       for game in games)


def _provider_data(user, league, batch, asset_inputs, saved_settings):
    cutoff = batch["completed"]
    if league.platform == "sleeper":
        client = perf.sleeper_client()
        cached_settings = (saved_settings.get("league")
                           if batch.get("performance_generation") == saved_settings.get("generation") else None)
        payload = asset_inputs["league"] if asset_inputs else cached_settings or client.get_league(league.external_id)
        rules, provider = sleeper_rules(payload, league.season)
        rosters = asset_inputs["rosters"] if asset_inputs else client.get_league_rosters(league.external_id)
        standings = sleeper_standings(rosters, provider, league.team_id, user.sleeper_user_id)
        completed = min(cutoff, rules.last_week)
        validate_sleeper_boundary(standings, rules, provider, completed)
        if completed == rules.last_week:
            field = None
            if rules.spots:
                try:
                    field = sleeper_official_field(client.get_playoff_bracket(league.external_id),
                                                   standings.keys(), rules.spots)
                except perf.PROVIDER_FAILURES:
                    pass  # The winners bracket is supplemental.
            return rules, provider, standings, [], field, {}
        games = []
        if asset_inputs and completed < (asset_inputs["week"] or 0) <= rules.last_week:
            try:
                games = sleeper_schedule(asset_inputs["matchups"], asset_inputs["week"], standings.keys())
            except ProjectionError:
                pass  # Fetch and validate this week in its own request.
        return rules, provider, standings, games, None, {}

    host, cookie = perf._mfl_credentials(league, user)
    client = MFLClient(league.season, f"https://{host}/{league.season}/", timeout=6)
    external = league.external_id
    settings = mfl_settings(client.get_league_info(external, cookie, bounded=True), external)
    standings = mfl_standings(client.get_standings(external, cookie, bounded=True, all_columns=True),
                              settings, league.team_id)
    teams = standings.keys()
    provider = {"source": "MFL league and leagueStandings", "teams": len(teams),
                "divisions": settings.divisions, "standings_sort": settings.sort}
    xml = client.get_schedule(external, cookie, bounded=True)
    start, end = mfl_regular_season(xml, settings.start, settings.end)
    rules = Rules(start, end, precision=settings.precision)
    completed = min(cutoff, end)
    games, records = mfl_schedule(xml, teams, range(start, end + 1), completed)
    if any([records[team][outcome] for outcome in "WLT"] != team_row.record
           for team, team_row in standings.items()):
        raise ProjectionError(STANDINGS, "MFL standings and finalized schedule results use different cutoffs.")
    field = None
    try:
        bracket, spots = mfl_bracket_settings(client.get_playoff_brackets(external, cookie), end + 1, len(teams))
        rules = replace(rules, spots=spots)
        if completed == end:
            field = mfl_official_seeds(client.get_playoff_brackets(external, cookie, bracket_id=bracket),
                                       bracket, teams, spots)
    except perf.PROVIDER_FAILURES:
        pass  # The championship bracket is supplemental.
    history = {} if completed == end else parse_schedule(xml, completed, league.team_id, teams)
    return rules, provider, standings, games, field, history


def _failure(config, exc, fallback=SETTINGS):
    if isinstance(exc, ProjectionError):
        config.status, config.error = exc.status, str(exc)
    else:
        http_status = getattr(getattr(exc, "response", None), "status_code", None)
        config.status = fallback
        if http_status in (401, 403):
            config.error = "The provider rejected this connection. Reconnect the league and refresh."
        elif http_status == 429:
            config.error = "The provider rate limited this league. Try again shortly."
        elif isinstance(exc, ProviderError):
            config.error = str(exc)
        else:
            config.error = "The league provider could not be reached or returned incomplete data. Try again."
    db.session.commit()
    return {"ok": False, "message": config.error}


def _snapshot(config, result, input_key, history_at, status):
    snapshot = db.session.get(Snapshot, config.id)
    if snapshot is None:
        snapshot = Snapshot(configuration_id=config.id)
        db.session.add(snapshot)
    snapshot.team_id = config.team_id
    snapshot.completed_week = config.completed_week
    snapshot.model_version = MODEL_VERSION
    snapshot.input_key = input_key
    snapshot.input_freshness = {
        "provider": config.refreshed_at.isoformat(),
        "history": history_at.isoformat() if history_at else None,
    }
    snapshot.calculated_at = perf.now_utc()
    snapshot.status = config.status = status
    snapshot.result = {**result, "rules": config.rules}
    config.error = None


def _final(config, standings, field):
    own = config.team_id
    result = final_outcomes(standings, own)
    if field is not None:
        result.update(official_qualified=own in field, official_seed=field.get(own))
    data = [MODEL_VERSION, config.rules, config.standings, field]
    key = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    _snapshot(config, result, key, None, "final")


def mark_cutoff_unavailable(leagues, season, message):
    Configuration.query.filter(
        Configuration.season == season, _connection_filter(Configuration, leagues),
        Configuration.status.in_(("ready", "final")),
    ).update({Configuration.status: SETTINGS, Configuration.error: message}, synchronize_session=False)
    db.session.commit()


def setup(user, league, batch):
    state = db.session.get(PerformanceSeason, league.season)
    if state and state.completed_week > batch["completed"]:
        raise ProjectionError(SETTINGS, "A newer finalized NFL cutoff is available. Start another refresh.")
    now = perf.now_utc()
    config = _lock_configuration(user, league, create=True)
    previous = (config.status, config.completed_week, config.rules, config.standings, config.refreshed_at)
    if config.team_id != league.team_id:
        FutureMatchup.query.filter_by(configuration_id=config.id).delete(synchronize_session=False)
        Snapshot.query.filter_by(configuration_id=config.id).delete(synchronize_session=False)
        config.team_id = league.team_id
        previous = (None, None, None, None, None)
    assets_at = config.asset_inputs_at
    asset_inputs = config.asset_inputs if (batch["source"] == "assets" and assets_at
                                           and now - assets_at <= RESUME_FOR) else None
    preference = Preference.query.filter_by(**_identity(league)).one_or_none()
    settings = (preference.provider_settings or {}) if preference and preference.team_id == league.team_id else {}
    config.generation = batch["generation"]
    config.attempted_at = now
    config.status = "checking"
    config.error = None
    db.session.commit()
    try:
        if not league.team_id or not positive_int(league.external_id):
            raise ProjectionError(STANDINGS, "The connected team or league ID could not be identified.")
        rules, provider, standings, games, field, schedule_history = _provider_data(
            user, league, batch, asset_inputs, settings
        )
        error = None
    except perf.PROVIDER_FAILURES as exc:
        error = exc
    config = _require_batch(user, league, batch, "checking")
    if config.asset_inputs_at != assets_at:
        db.session.rollback()
        raise ProjectionError(SETTINGS, "New standings arrived during this refresh. Try again.")
    if error is not None:
        config.verified = False
        return _failure(config, error)
    completed = min(batch["completed"], rules.last_week)
    encoded = _encode_standings(standings)
    previous_status, previous_cutoff, previous_rules, previous_standings, refreshed = previous
    resume = (previous_status == "refreshing" and previous_cutoff == completed and previous_rules == asdict(rules)
              and previous_standings == encoded and refreshed and now - refreshed <= RESUME_FOR)
    config.status = "refreshing"
    config.completed_week, config.rules, config.provider_settings = completed, asdict(rules), provider
    config.standings, config.verified, config.refreshed_at = encoded, True, now
    if league.platform == "mfl" or not resume:
        _save_games(config.id, games, now)
    if completed == rules.last_week:
        _final(config, standings, field)
        db.session.commit()
        return {"ok": True, "done": True}
    if completed - rules.start_week + 1 < current_app.config.get("PLAYOFF_MIN_HISTORY", MIN_HISTORY):
        return _failure(config, ProjectionError(HISTORY, "There are too few finalized regular-season weeks for a projection."))
    preference = perf.lock_preference(league, user.id)
    if preference.team_id != league.team_id:
        PerformanceWeek.query.filter_by(preference_id=preference.id).delete(synchronize_session=False)
        preference.team_id, preference.last_success_at, preference.provider_settings = league.team_id, None, None
    old_weeks = {row.week: row for row in PerformanceWeek.query.filter_by(preference_id=preference.id)}
    if league.platform == "mfl":
        saved = False
        for week in range(rules.start_week, completed + 1):
            prior = old_weeks.get(week)
            data = schedule_history[week]
            if (prior is None or not prior.scores_complete) and data.scores_complete and data.status in COMPLETE:
                saved = perf._store_week(preference, week, data, now) or saved
        if saved:
            preference.last_success_at = max(preference.last_success_at or now, now)
        db.session.commit()
        return {"ok": True, "weeks": []}
    historical = [week for week in range(rules.start_week, completed + 1)
                  if not (week in old_weeks and old_weeks[week].scores_complete and old_weeks[week].synced_at and
                          (week < completed - 1 or (batch["source"] == "performance" or resume)
                           and now - old_weeks[week].synced_at <= RESUME_FOR))]
    saved = {row.week for row in FutureMatchup.query.filter_by(configuration_id=config.id)
             if now - row.refreshed_at <= RESUME_FOR}
    future = [week for week in range(completed + 1, rules.last_week + 1) if week not in saved]
    db.session.commit()
    return {"ok": True, "weeks": historical + future}


def refresh_week(user, league, batch, week):
    config = _require_batch(user, league, batch)
    rules = Rules(**config.rules)
    completed, known = config.completed_week, set(config.standings)
    if not rules.start_week <= week <= rules.last_week or league.platform != "sleeper":
        db.session.rollback()
        raise ProjectionError(SCHEDULE, "This week is outside the refresh's regular-season schedule.")
    db.session.commit()
    now = perf.now_utc()
    try:
        payload = perf.sleeper_client().get_matchups(league.external_id, week)
        if week > completed:
            games = sleeper_schedule(payload, week, known)
        else:
            data = parse_matchups(payload, week, league.team_id, known,
                                  {"teams": len(known), "median": rules.median, "playoff_start": rules.last_week + 1,
                                   "regular_season_byes": True})
    except perf.PROVIDER_FAILURES as exc:
        # A failed history week can still leave sufficient verified scoring.
        db.session.rollback()
        message = str(exc) if isinstance(exc, ProviderError) else "This week's provider data could not be retrieved."
        return {"ok": False, "message": message}
    config = _require_batch(user, league, batch)
    if week > completed:
        _save_games(config.id, games, now, week)
    else:
        preference = perf.lock_preference(league, user.id)
        if preference.team_id != league.team_id:
            db.session.rollback()
            raise ProjectionError(STANDINGS, "The linked roster changed during this refresh.")
        if perf._store_week(preference, week, data, now):
            preference.last_success_at = max(preference.last_success_at or now, now)
    db.session.commit()
    return {"ok": True}


def _history(league, rules, completed, standings):
    history = {team: {} for team in standings}
    preference = Preference.query.filter_by(**_identity(league), team_id=league.team_id).one_or_none()
    if preference is None:
        return history, {}
    coverage = {row.week: row.synced_at for row in PerformanceWeek.query.filter(
        PerformanceWeek.preference_id == preference.id, PerformanceWeek.week.between(rules.start_week, completed),
        PerformanceWeek.scores_complete.is_(True), PerformanceWeek.synced_at.is_not(None),
    )}
    for row in WeeklyTeamScore.query.filter_by(preference_id=preference.id).filter(WeeklyTeamScore.week.in_(coverage)):
        if row.external_team_id in history:
            history[row.external_team_id][row.week] = row.points
    return history, coverage


def _input_key(rules, standings, games, history, completed, count, minimum):
    scoring = (rules.start_week, rules.last_week, rules.precision, rules.median)
    team_inputs = {team: [row.record, str(row.points_for)] for team, row in standings.items()}
    data = [MODEL_VERSION, scoring, team_inputs,
            [asdict(game) for game in games], {team: {week: str(points) for week, points in weeks.items()}
                                              for team, weeks in history.items()}, completed, count, minimum]
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def finish(user, league, batch):
    config = _require_batch(user, league, batch)
    rules = Rules(**config.rules)
    completed = config.completed_week
    standings = _decode_standings(config.standings)
    games = [Game(row.week, row.matchup_key, row.home_team_id, row.away_team_id)
             for row in FutureMatchup.query.filter_by(configuration_id=config.id)
             .order_by(FutureMatchup.week, FutureMatchup.matchup_key)]
    if {game.week for game in games} != set(range(completed + 1, rules.last_week + 1)):
        return _failure(config, ProjectionError(SCHEDULE, "One or more remaining regular-season weeks are missing a complete schedule."))
    history, coverage = _history(league, rules, completed, standings)
    if rules.precision is None:
        scores = [row.points_for for row in standings.values()]
        scores.extend(value for weeks in history.values() for value in weeks.values())
        precision = max(0, *(-value.normalize().as_tuple().exponent for value in scores))
        rules = replace(rules, precision=precision)
    history_at = max(coverage.values(), default=None)
    total_weeks = completed - rules.start_week + 1
    points_differ = all(len(weeks) == total_weeks for weeks in history.values()) and any(
        abs(sum(history[team].values()) - row.points_for) > Decimal("0.01") * total_weeks
        for team, row in standings.items()
    )
    if points_differ and league.platform == "sleeper":
        older_weeks = sorted(week for week, stamp in coverage.items() if stamp < config.attempted_at)
        if older_weeks and not config.provider_settings.get("history_rechecked"):
            config.provider_settings = {**config.provider_settings, "history_rechecked": True}
            db.session.commit()
            return {"ok": True, "recheck_weeks": older_weeks}
    minimum = current_app.config.get("PLAYOFF_MIN_HISTORY", MIN_HISTORY)
    count = current_app.config.get("PLAYOFF_SIMULATIONS", DEFAULT_SIMULATIONS)
    key = _input_key(rules, standings, games, history, completed, count, minimum)
    existing = db.session.get(Snapshot, config.id)
    if (existing and existing.team_id == league.team_id and existing.input_key == key
            and existing.model_version == MODEL_VERSION and "top2" in (existing.result or {})):
        _snapshot(config, existing.result, key, history_at, "ready")
        db.session.commit()
        return {"ok": True}
    assets_at = config.asset_inputs_at
    db.session.commit()
    try:
        strengths = estimate_strength(history, completed, minimum)
    except ValueError as exc:
        return _failure(_require_batch(user, league, batch), ProjectionError(HISTORY, str(exc)))
    try:
        result = simulate(standings, strengths, games, rules, league.team_id, count=count, seed=int(key[:16], 16))
    except ValueError as exc:
        return _failure(_require_batch(user, league, batch), ProjectionError(UNSUPPORTED, str(exc)))
    config = _require_batch(user, league, batch)
    latest, latest_coverage = _history(league, rules, completed, standings)
    if latest_coverage != coverage or latest != history or config.asset_inputs_at != assets_at:
        return _failure(config, ProjectionError(SETTINGS, "League inputs changed during calculation. Refresh again."))
    own_key = standing_key(standings[league.team_id])
    result.update(
        current_record=standings[league.team_id].record,
        current_rank=1 + sum(standing_key(row) > own_key for row in standings.values()),
        history_weeks=strengths[league.team_id].weeks,
        points_differ=points_differ,
    )
    _snapshot(config, result, key, history_at, "ready")
    db.session.commit()
    return {"ok": True}


def cached_projections(leagues, season):
    """One batch query for snapshots, plus one for the latest relevant historical update."""
    configurations = db.session.query(Configuration, Snapshot).outerjoin(Snapshot).filter(
        Configuration.season == season, _connection_filter(Configuration, leagues),
    ).all()
    preferences = perf.get_preferences(leagues, season)
    state = db.session.get(PerformanceSeason, season)
    pref_ids = [pref.id for pref in preferences.values()]
    last_history = {}
    for row in PerformanceWeek.query.filter(PerformanceWeek.preference_id.in_(pref_ids),
                                            PerformanceWeek.scores_complete.is_(True),
                                            PerformanceWeek.synced_at.is_not(None)):
        last_history.setdefault(row.preference_id, {})[row.week] = row.synced_at
    now = perf.now_utc()
    by_connection = {("mfl", row.mfl_league_id) if row.mfl_league_id else ("sleeper", row.sleeper_league_id):
                     (row, snap) for row, snap in configurations}
    result = {}
    for league in leagues:
        key = (league.platform, league.id)
        if not league.team_id:
            result[f"{league.platform}-{league.id}"] = {
                "status": STANDINGS, "message": "The connected team could not be identified. Reconnect the league.",
            }
            continue
        if key not in by_connection:
            continue
        row, snap = by_connection[key]
        if row.team_id != league.team_id:
            continue
        preference = preferences.get(key)
        entry = {"status": row.status, "message": row.error, "strategy": preference.strategy if preference else "neutral"}
        if snap and snap.team_id == league.team_id and (
            snap.model_version != MODEL_VERSION or "top2" not in (snap.result or {})
        ):
            if row.status in ("ready", "final", "clinched", "eliminated"):
                entry.update(status="recalculate", message="Refresh projections to calculate overall standings.")
        elif snap and snap.team_id == league.team_id:
            ready = snap.status == "ready"
            history_at = snap.input_freshness["history"]
            rules = snap.result["rules"]
            updates = last_history.get(preference.id, {}) if preference and preference.team_id == league.team_id else {}
            latest = max((stamp for week, stamp in updates.items() if rules["start_week"] <= week <= snap.completed_week),
                         default=None)
            last_week = rules["last_week"]
            stale = (row.status != snap.status
                     or (row.asset_inputs_at and row.asset_inputs_at > snap.calculated_at)
                     or (league.synced_at and league.synced_at > snap.calculated_at)
                     or (ready and (now - snap.calculated_at > STALE_AFTER
                                    or state and min(state.completed_week, last_week) > snap.completed_week
                                    or latest and latest.isoformat() > (history_at or ""))))
            games = [{**game, "name": league.names.get(game["opponent"])} for game in snap.result["games"]]
            entry.update(result={**snap.result, "games": games}, stale=bool(stale), calculated=snap.calculated_at,
                         cutoff=snap.completed_week, final=snap.status == "final",
                         rules=rules)
        result[f"{league.platform}-{league.id}"] = entry
    return result

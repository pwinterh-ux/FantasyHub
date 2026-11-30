"""Refresh bounded units of historical data for an explicitly connected league."""
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

import requests
from sqlalchemy import or_
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import selectinload

from app import db
from models import (
    League, LeaguePerformancePreference as Preference, PerformanceSeason, PerformanceWeek,
    SleeperLeague, WeeklyMatchupResult, WeeklyTeamScore,
)
from services.mfl_client import MFLClient
from services.mfl_results import franchise_id, parse_schedule, parse_weekly_results
from services.performance_results import (
    COMPLETE, LAST_WEEK, PARTIAL, READY, UNAVAILABLE, ProviderError, Week, positive_int,
)
from services.playoff_rules import sleeper_settings_subset
from services.sleeper_client import SleeperClient, season_default
from services.sleeper_results import parse_matchups, parse_settings

PLATFORMS = {"mfl": League, "sleeper": SleeperLeague}
STRATEGIES = ("neutral", "contending", "tanking")
PROVIDER_FAILURES = (ProviderError, requests.RequestException, RuntimeError, ValueError)


@dataclass(frozen=True)
class Connection:
    platform: str
    id: int
    season: int
    external_id: str
    name: str
    team_id: str | None
    names: dict
    host: str | None = None
    synced_at: datetime | None = None


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def current_season(now=None):
    today = now or now_utc()
    year = today.year if now is not None else season_default()
    # NFL Week 18 of the preceding season can finish in early January.
    return year - 1 if today.month == 1 and today.day <= 11 else year


def sleeper_client():
    return SleeperClient(timeout=6, max_attempts=2, precise_points=True)


def get_completed_week(payload, season):
    if not isinstance(payload, dict):
        raise ProviderError("The NFL week could not be verified with Sleeper. Try again shortly.")
    nfl_season = positive_int(payload.get("season"))
    if payload.get("season_type") == "regular" and nfl_season == season:
        leg = positive_int(payload.get("leg"))
        if leg and leg <= LAST_WEEK:
            return leg - 1
    if nfl_season == season and payload.get("season_type") == "post":
        return LAST_WEEK
    if nfl_season == season and payload.get("season_type") == "pre":
        return 0
    if nfl_season == season and payload.get("season_type") == "off":
        return LAST_WEEK if payload.get("season_has_scores") is True else 0
    if nfl_season == season - 1 and positive_int(payload.get("league_season")) == season:
        return 0
    raise ProviderError("The NFL week could not be verified for this season. Try again shortly.")


def refresh_completed_week(season):
    try:
        completed = get_completed_week(sleeper_client().get_nfl_season_state(), season)
    except PROVIDER_FAILURES:
        return None
    table = PerformanceSeason.__table__
    values = {"season": season, "completed_week": completed, "checked_at": now_utc()}
    if db.engine.dialect.name in {"mysql", "mariadb"}:
        statement = mysql_insert(table).values(**values).on_duplicate_key_update(
            completed_week=db.func.greatest(table.c.completed_week, completed), checked_at=values["checked_at"],
        )
    else:
        statement = sqlite_insert(table).values(**values).on_conflict_do_update(
            index_elements=[table.c.season], set_={
                "completed_week": db.func.max(table.c.completed_week, completed), "checked_at": values["checked_at"],
            },
        )
    db.session.execute(statement)
    db.session.commit()
    return db.session.get(PerformanceSeason, season).completed_week


def connections(user, season, platform=None, league_id=None):
    """Load only the authenticated user's connected leagues and team associations."""
    items = []
    for name, model in PLATFORMS.items():
        if platform and name != platform:
            continue
        query = model.query.filter_by(user_id=user.id, year=season).options(selectinload(model.teams))
        if league_id is not None:
            query = query.filter_by(id=league_id)
        for league in query.all():
            if name == "mfl":
                teams = {franchise_id(t.mfl_id): t.name for t in league.teams if franchise_id(t.mfl_id)}
                items.append(Connection(name, league.id, season, league.mfl_id, league.name,
                                        franchise_id(league.franchise_id), teams, league.league_host, league.synced_at))
            else:
                teams = {str(t.sleeper_roster_id): t.name or t.owner_name for t in league.teams}
                local = {str(t.sleeper_roster_id) for t in league.teams if t.user_id == user.id}
                owner = {str(t.sleeper_roster_id) for t in league.teams
                         if user.sleeper_user_id and t.owner_user_id == user.sleeper_user_id}
                candidates = local | owner
                own = next(iter(candidates)) if len(candidates) == 1 else None
                items.append(Connection(name, league.id, season, league.sleeper_id,
                                        league.name or "Sleeper league", own, teams, synced_at=league.synced_at))
    return sorted(items, key=lambda league: (league.name.casefold(), league.platform, league.id))


def get_preferences(leagues, season):
    mfl = [league.id for league in leagues if league.platform == "mfl"]
    sleeper = [league.id for league in leagues if league.platform == "sleeper"]
    return {("mfl", row.mfl_league_id) if row.mfl_league_id else ("sleeper", row.sleeper_league_id): row
            for row in Preference.query.filter(Preference.season == season, or_(
                Preference.mfl_league_id.in_(mfl), Preference.sleeper_league_id.in_(sleeper)
            )).all()}


def lock_preference(league, user_id):
    # Serialize first-create and strategy changes on the owned league row across WSGI workers.
    parent = PLATFORMS[league.platform].query.filter_by(id=league.id, user_id=user_id, year=league.season)
    if parent.with_for_update().one_or_none() is None:
        return None
    row = Preference.query.filter_by(**{
        f"{league.platform}_league_id": league.id, "season": league.season,
    }).with_for_update().populate_existing().one_or_none()
    if row is None:
        row = Preference(**{f"{league.platform}_league_id": league.id}, season=league.season)
        db.session.add(row)
        db.session.flush()
    return row


def sleeper_week_needs_refresh(state, week, completed, settings):
    if week >= completed - 1 or state is None or state.status not in COMPLETE:
        return True
    playoff_start = (settings or {}).get("playoff_start")
    return state.status == READY and not state.scores_complete and (not playoff_start or week < playoff_start)


def _store_week(preference, week, data, started):
    """Replace a complete snapshot atomically. Keep usable data on a degraded response."""
    identity = (preference.id, week)
    row = db.session.get(PerformanceWeek, identity)
    if row is not None and row.attempted_at > started:
        return False
    if row is None:
        row = PerformanceWeek(preference_id=preference.id, week=week)
        db.session.add(row)
    incomplete = data.status not in COMPLETE
    if incomplete and data.results and row.synced_at and not row.scores_complete and row.status not in COMPLETE:
        previous = {key for (key,) in db.session.query(WeeklyMatchupResult.matchup_key).filter_by(
            preference_id=preference.id, week=week
        )}
        incomplete = not previous < {result.key for result in data.results}
    preserve = row.synced_at is not None and (incomplete or (row.scores_complete and not data.scores_complete))
    row.attempted_at = started
    row.status = PARTIAL if preserve else data.status
    row.note = (data.note or "Latest refresh did not return complete scoring coverage.") if preserve else data.note
    if preserve:
        return False
    if data.status in COMPLETE or data.results or data.scores:
        row.synced_at = started
    row.league_size = data.league_size
    row.scores_complete = data.scores_complete
    db.session.flush()
    WeeklyTeamScore.query.filter_by(preference_id=preference.id, week=week).delete(synchronize_session="evaluate")
    WeeklyMatchupResult.query.filter_by(preference_id=preference.id, week=week).delete(synchronize_session="evaluate")
    db.session.add_all(WeeklyTeamScore(preference_id=preference.id, week=week, external_team_id=fid, points=points)
                       for fid, points in data.scores.items())
    db.session.add_all(WeeklyMatchupResult(preference_id=preference.id, week=week, matchup_key=result.key,
                                         external_team_id=preference.team_id, opponent_team_id=result.opponent,
                                         matchup_type=result.kind, result=result.result) for result in data.results)
    return data.status in COMPLETE or bool(data.results)


def _mfl_credentials(league, user):
    raw = str(league.host or "api.myfantasyleague.com")
    try:
        host = urlsplit(raw if "://" in raw else f"https://{raw}").hostname or ""
    except ValueError:
        raise ProviderError("The saved MFL host is invalid. Reconnect this league.") from None
    if not re.fullmatch(r"(?:www\d+|api)\.myfantasyleague\.com", host):
        raise ProviderError("The saved MFL host is invalid. Reconnect this league.")
    cookies = {key.lower(): value for key, value in user.get_mfl_host_cookies().items()}
    return host, cookies.get(host) or user.mfl_cookie_api or user.session_key


def _mfl_weeks(league, auth, completed):
    host, cookie = auth
    client = MFLClient(league.season, f"https://{host}/{league.season}/", timeout=6)
    known = set(league.names)
    schedule = parse_schedule(client.get_schedule(league.external_id, cookie, bounded=True),
                              completed, league.team_id, known)
    if all(data.status in COMPLETE and data.scores_complete for data in schedule.values()):
        return schedule, None
    try:
        fallback = parse_weekly_results(client.get_historical_weekly_results(league.external_id, cookie),
                                        completed, league.team_id, known)
    except PROVIDER_FAILURES:
        return schedule, "MFL's supplemental results were unavailable. Some weeks may have limited coverage."
    for week, extra in fallback.items():
        primary = schedule[week]
        if primary.status in COMPLETE and primary.scores_complete:
            continue
        if extra.status in COMPLETE and len(extra.results) >= len(primary.results):
            schedule[week] = extra
        elif primary.status not in COMPLETE and len(extra.results) > len(primary.results):
            schedule[week] = extra
    return schedule, None


def _sleeper_settings(client, league, completed):
    payload = client.get_league(league.external_id)
    settings = parse_settings(payload, league.season)
    settings["league"] = sleeper_settings_subset(payload)
    start = settings["playoff_start"]
    if start and start <= completed and settings["playoff_round"] == 0:
        # Brackets give official playoff and consolation outcomes, including tiebreakers.
        for kind in ("playoff", "consolation"):
            try:
                payload = client.get_playoff_bracket(league.external_id, consolation=kind == "consolation")
            except PROVIDER_FAILURES:
                continue
            if isinstance(payload, list):
                settings[kind] = [{key: positive_int(row.get(key)) for key in ("r", "t1", "t2", "w", "l")}
                                  for row in payload if isinstance(row, dict)]
    return settings


def _failure_message(league, error):
    if isinstance(error, ProviderError):
        return str(error)
    status = getattr(getattr(error, "response", None), "status_code", None)
    if status == 429:
        return "The provider rate limited this league. Retry Results later."
    if status in {401, 403}:
        return "The provider rejected access. Check the linked account and try again."
    return f"{league.platform.upper() if league.platform == 'mfl' else 'Sleeper'} could not be reached. Retry Results later."


def run_job(user, league, action, completed, week=None, generation=None):
    """Each call fetches one league or one Sleeper week. Commit independently."""
    started = now_utc()
    preference = lock_preference(league, user.id)
    if preference is None:
        db.session.rollback()
        return "This league is no longer connected."
    if preference.team_id != league.team_id:
        # Team ownership changed. Do not retain snapshots labeled for the previous team.
        PerformanceWeek.query.filter_by(preference_id=preference.id).delete(synchronize_session="evaluate")
        preference.team_id = league.team_id
        preference.last_success_at = None
        preference.provider_settings = None
    settings = preference.provider_settings or {}
    user_id = user.id
    auth = None
    error = None
    if not league.team_id:
        error = "Unable to identify your team. Reconnect the league and refresh its teams."
    elif not positive_int(league.external_id):
        error = "The connected league has an invalid provider ID."
    elif action == "mfl":
        try:
            auth = _mfl_credentials(league, user)
        except ProviderError as exc:
            error = str(exc)
    # End the transaction before API calls so database locks are never held across HTTP.
    db.session.commit()

    weeks = {}
    new_settings = None
    try:
        if not error and action == "mfl":
            weeks, error = _mfl_weeks(league, auth, completed)
            if not error and any(data.status not in COMPLETE for data in weeks.values()):
                error = "Some MFL weeks could not be verified. Check the affected week details."
        elif not error and action == "setup":
            new_settings = _sleeper_settings(sleeper_client(), league, completed)
            new_settings["generation"] = generation
        elif not error and action == "week":
            if settings.get("generation") != generation:
                raise ProviderError("Sleeper settings could not be verified for this refresh. Restart Refresh Results.")
            rows = sleeper_client().get_matchups(league.external_id, week)
            data = parse_matchups(rows, week, league.team_id, set(league.names), settings)
            weeks[week] = data
            if data.status not in COMPLETE:
                error = data.note
    except PROVIDER_FAILURES as exc:
        error = _failure_message(league, exc)

    if error and action == "week":
        weeks.setdefault(week, Week(UNAVAILABLE, error, league_size=settings.get("teams", 0)))

    preference = lock_preference(league, user_id)
    if preference is None or preference.team_id != league.team_id:
        db.session.rollback()
        return "The connected team changed during this refresh. Try again."
    if preference.last_attempt_at is None or preference.last_attempt_at <= started:
        preference.last_attempt_at = started
        if error or action != "week":
            preference.last_error = error
        if new_settings is not None:
            preference.provider_settings = new_settings
    if action == "week" and (preference.provider_settings or {}).get("generation") != generation:
        db.session.rollback()
        return error or "A newer refresh has started for this league."
    saved = [_store_week(preference, number, data, started) for number, data in weeks.items()]
    if any(saved):
        preference.last_success_at = max(started, preference.last_success_at or started)
    db.session.commit()
    return error

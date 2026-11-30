"""Authenticated Performance dashboard and explicit refresh endpoints."""
from collections import defaultdict
from hmac import compare_digest
from secrets import token_hex

from flask import abort, current_app, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app import db
from models import PerformanceSeason, PerformanceWeek, WeeklyMatchupResult, WeeklyTeamScore
from services.performance_metrics import Metrics, best_week, build_cell, summarize
from services.performance_results import LAST_WEEK, positive_int
from services.performance_sync import (
    PLATFORMS, STRATEGIES, connections, current_season, get_preferences,
    lock_preference, now_utc, refresh_completed_week, run_job, sleeper_week_needs_refresh,
)
from . import performance_bp


@performance_bp.after_request
def _private_response(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _csrf_token():
    if "performance_csrf" not in session:
        session["performance_csrf"] = token_hex(32)
    return session["performance_csrf"]


def _protect_write():
    expected = session.get("performance_csrf", "")
    submitted = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if not expected or not submitted.isascii() or not compare_digest(expected, submitted):
        abort(403)


def _signed_refresh():
    return URLSafeTimedSerializer(current_app.secret_key, salt="performance-refresh")


def _get_filters(values, completed):
    platform = values.get("platform", "all")
    strategy = values.get("strategy", "all")
    week = values.get("week", "all")
    if platform not in (*PLATFORMS, "all") or strategy not in (*STRATEGIES, "all"):
        abort(400)
    if week == "all":
        return platform, strategy, None
    week = positive_int(week)
    if week is None or week > completed:
        abort(400)
    return platform, strategy, week


def _refresh_state(season):
    state = db.session.get(PerformanceSeason, season)
    return state.completed_week if state else 0


def _history(preferences, completed):
    identifiers = [pref.id for pref in preferences.values()]
    states, scores, results = {}, defaultdict(dict), defaultdict(list)
    if not identifiers or not completed:
        return states, scores, results
    for model, group in ((PerformanceWeek, states), (WeeklyTeamScore, scores), (WeeklyMatchupResult, results)):
        values = model.query.filter(model.preference_id.in_(identifiers), model.week <= completed)
        if model is WeeklyMatchupResult:
            values = values.order_by(model.matchup_key)
        for row in values:
            key = (row.preference_id, row.week)
            if model is PerformanceWeek:
                group[key] = row
            elif model is WeeklyTeamScore:
                group[key][row.external_team_id] = row.points
            else:
                group[key].append(row)
    return states, scores, results


@performance_bp.get("", strict_slashes=False)
@login_required
def index():
    season = current_season()
    completed = _refresh_state(season)
    platform, strategy, selected = _get_filters(request.args, completed)
    connected = connections(current_user, season)
    preferences = get_preferences(connected, season)
    leagues = [league for league in connected if platform in {"all", league.platform}]
    relevant = {(league.platform, league.id) for league in leagues}
    states, scores, results = _history({key: pref for key, pref in preferences.items() if key in relevant}, completed)
    weeks = list(range(1, completed + 1))
    visible = [selected] if selected else weeks
    rows = []
    for league in leagues:
        pref = preferences.get((league.platform, league.id))
        league_strategy = pref.strategy if pref else "neutral"
        if strategy != "all" and league_strategy != strategy:
            continue
        cells, totals = {}, Metrics()
        for week in weeks:
            key = (pref.id, week) if pref and pref.team_id == league.team_id else (None, week)
            cells[week] = build_cell(league, league_strategy, states.get(key), scores.get(key, {}), results.get(key, []))
            if week in visible:
                totals.add(cells[week].totals)
        rows.append({"league": league, "strategy": league_strategy, "cells": cells, "totals": totals,
                     "synced_at": pref.last_success_at if pref and pref.team_id == league.team_id else None,
                     "error": pref.last_error if pref else None})
    totals, weekly = summarize(rows, visible)
    _, trend = summarize(rows, weeks) if selected else (totals, weekly)
    configured = sum(row["strategy"] != "neutral" for row in rows)
    syncs = (preferences.get((league.platform, league.id)) for league in connected)
    latest = max((pref.last_success_at for pref in syncs if pref and pref.last_success_at), default=None)
    return render_template(
        "performance/index.html", rows=rows, totals=totals, weeks=weeks, visible=visible, trend=trend,
        weekly=weekly, season=season, platform=platform, strategy=strategy, selected=selected,
        strategies=STRATEGIES, configured=configured, latest=latest, has_connections=bool(connected),
        token=_csrf_token(),
        best_actual=best_week(weekly, "actual", "complete"),
        best_strategy=best_week(weekly, "strategic", "strategic_complete"),
        perfect=[item["week"] for item in weekly if item["perfect"]],
    )


def _owned_league(platform, league_id, season):
    leagues = connections(current_user, season, platform, league_id)
    if not leagues:
        abort(404)
    return leagues[0]


@performance_bp.post("/strategy/<any(mfl,sleeper):platform>/<int:league_id>")
@login_required
def set_strategy(platform, league_id):
    _protect_write()
    season = current_season()
    value = request.form.get("strategy")
    if value not in STRATEGIES or positive_int(request.form.get("season")) != season:
        abort(400)
    filters = {name: request.form.get(f"filter_{name}", "all") for name in ("platform", "strategy", "week")}
    _get_filters(filters, _refresh_state(season))
    league = _owned_league(platform, league_id, season)
    preference = lock_preference(league, current_user.id)
    if preference is None:
        abort(404)
    preference.strategy = value
    preference.updated_at = now_utc()
    db.session.commit()
    return redirect(url_for("performance.index", **filters), code=303)


@performance_bp.post("/refresh")
@login_required
def start_refresh():
    _protect_write()
    season = current_season()
    leagues = connections(current_user, season)
    if not leagues:
        return {"jobs": [], "message": "Connect a league to import performance results."}
    user_id = current_user.id
    db.session.rollback()
    completed = refresh_completed_week(season)
    message = None
    if completed is None:
        completed = _refresh_state(season)
        if not completed:
            return {"jobs": [], "message": "The latest completed NFL week could not be verified. Try again shortly."}, 503
        message = f"Using the last verified NFL cutoff, Week {completed}."
    if completed == 0:
        return {"jobs": [], "message": "There are no completed fantasy weeks to import this season."}
    preferences = get_preferences(leagues, season)
    states = {}
    identifiers = [pref.id for pref in preferences.values()]
    if identifiers:
        states = {(row.preference_id, row.week): row for row in PerformanceWeek.query.filter(
            PerformanceWeek.preference_id.in_(identifiers), PerformanceWeek.week <= completed
        )}
    jobs = []
    for league in leagues:
        url = url_for("performance.refresh_league", platform=league.platform, league_id=league.id)
        if league.platform == "mfl":
            jobs.append({"url": url, "name": league.name, "key": f"{league.platform}-{league.id}", "week": None})
            continue
        pref = preferences.get((league.platform, league.id))
        key = pref.id if pref and pref.team_id == league.team_id else None
        settings = pref.provider_settings if key is not None else None
        missing = [week for week in range(1, completed + 1)
                   if sleeper_week_needs_refresh(states.get((key, week)), week, completed, settings)]
        jobs.append({"url": url, "name": league.name, "key": f"{league.platform}-{league.id}",
                     "week": None, "weeks": missing if league.team_id else []})
    generation = token_hex(12)
    token = _signed_refresh().dumps({"user": user_id, "season": season, "completed": completed,
                                    "generation": generation})
    return {"jobs": jobs, "refresh_token": token, "message": message, "generation": generation}


@performance_bp.post("/refresh/<any(mfl,sleeper):platform>/<int:league_id>")
@login_required
def refresh_league(platform, league_id):
    _protect_write()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("refresh_token"), str):
        abort(400)
    try:
        batch = _signed_refresh().loads(payload["refresh_token"], max_age=4 * 60 * 60)
    except BadSignature:
        abort(400)
    season = current_season()
    completed = batch["completed"]
    if batch["user"] != current_user.id or batch["season"] != season:
        abort(403)
    if not 1 <= completed <= LAST_WEEK:
        abort(400)
    week = payload.get("week")
    if week is not None and (type(week) is not int or platform != "sleeper" or not 1 <= week <= completed):
        abort(400)
    league = _owned_league(platform, league_id, season)
    if week is not None and week < completed - 1:
        preference = get_preferences([league], season).get((platform, league_id))
        if preference and preference.team_id == league.team_id:
            state = db.session.get(PerformanceWeek, (preference.id, week))
            if not sleeper_week_needs_refresh(state, week, completed, preference.provider_settings):
                return {"ok": True, "message": None}
    action = "mfl" if platform == "mfl" else "setup" if week is None else "week"
    error = run_job(current_user, league, action, completed, week, batch["generation"])
    return {"ok": error is None, "message": error}


@performance_bp.get("/detail/<any(mfl,sleeper):platform>/<int:league_id>/<int:week>")
@login_required
def detail(platform, league_id, week):
    season = current_season()
    if not 1 <= week <= _refresh_state(season):
        abort(404)
    league = _owned_league(platform, league_id, season)
    preference = get_preferences([league], season).get((platform, league_id))
    state, scores, results = None, {}, []
    if preference and preference.team_id == league.team_id:
        scope = {"preference_id": preference.id, "week": week}
        state = db.session.get(PerformanceWeek, (preference.id, week))
        scores = {row.external_team_id: row.points for row in WeeklyTeamScore.query.filter_by(**scope)}
        results = WeeklyMatchupResult.query.filter_by(**scope).order_by(WeeklyMatchupResult.matchup_key).all()
    strategy = preference.strategy if preference else "neutral"
    template = "detail.html" if request.headers.get("X-Performance-Fragment") == "1" else "detail_page.html"
    return render_template(f"performance/{template}", league=league, week=week, strategy=strategy,
                           cell=build_cell(league, strategy, state, scores, results))

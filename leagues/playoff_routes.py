"""Owned My Leagues playoff refresh endpoints."""
from secrets import token_hex

from flask import abort, current_app, request, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer

from app import db
from models import PerformanceSeason
from performance.routes import _protect_write
from services import performance_sync as perf
from services import playoff_sync
from services.performance_results import LAST_WEEK
from services.playoff_rules import ProjectionError

from .routes import leagues_bp


def _signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt=f"playoff-refresh-{playoff_sync.MODEL_VERSION}")


@leagues_bp.post("/playoffs/refresh")
@login_required
def start_playoff_refresh():
    _protect_write()
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict) or body.get("source", "manual") not in ("manual", "assets", "performance"):
        abort(400)
    source = body.get("source", "manual")
    season = perf.current_season()
    leagues = perf.connections(current_user, season)
    if source != "manual":
        targets = body.get("leagues")
        if not isinstance(targets, list) or not all(isinstance(target, str) for target in targets):
            abort(400)
        keys = set(targets)
        leagues = [league for league in leagues if f"{league.platform}-{league.id}" in keys]
    if not leagues:
        return {"jobs": [], "message": "No current-season leagues to refresh."}
    user_id = current_user.id
    performance_generation = body.get("performance_generation")
    if performance_generation is not None and not isinstance(performance_generation, str):
        abort(400)
    db.session.rollback()
    state = db.session.get(PerformanceSeason, season) if source == "performance" else None
    completed = state.completed_week if state else perf.refresh_completed_week(season)
    if completed is None:
        message = "The latest finalized NFL week could not be verified. Try again shortly."
        playoff_sync.mark_cutoff_unavailable(leagues, season, message)
        return {"message": message}, 503
    batch = {"user": user_id, "season": season, "completed": completed, "generation": token_hex(12),
             "source": source, "performance_generation": performance_generation}
    response = current_app.json.response(
        jobs=[{"url": url_for("leagues.playoff_refresh_step", platform=league.platform, league_id=league.id),
               "key": f"{league.platform}-{league.id}", "name": league.name} for league in leagues],
        refresh_token=_signer().dumps(batch),
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@leagues_bp.post("/playoffs/refresh/<any(mfl,sleeper):platform>/<int:league_id>")
@login_required
def playoff_refresh_step(platform, league_id):
    _protect_write()
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("refresh_token"), str):
        abort(400)
    try:
        batch = _signer().loads(body["refresh_token"], max_age=4 * 60 * 60)
    except BadSignature:
        abort(400)
    season = perf.current_season()
    if batch["user"] != current_user.id or batch["season"] != season:
        abort(403)
    leagues = perf.connections(current_user, season, platform, league_id)
    if not leagues:
        abort(404)
    if not 0 <= batch["completed"] <= LAST_WEEK:
        abort(400)
    league = leagues[0]
    step, week = body.get("step"), body.get("week")
    try:
        if step == "setup":
            result = playoff_sync.setup(current_user, league, batch)
        elif step == "week" and type(week) is int and 1 <= week <= LAST_WEEK:
            result = playoff_sync.refresh_week(current_user, league, batch, week)
        elif step == "finish":
            result = playoff_sync.finish(current_user, league, batch)
        else:
            abort(400)
    except ProjectionError as exc:
        db.session.rollback()
        return {"ok": False, "message": str(exc)}, 409
    response = current_app.json.response(result)
    response.headers["Cache-Control"] = "private, no-store"
    return response

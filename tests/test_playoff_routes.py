from datetime import timedelta
import re
from unittest.mock import Mock

import pytest
import requests
from sqlalchemy import inspect

from app import db
from models import (
    LeaguePerformancePreference, LeaguePlayoffConfiguration, PerformanceWeek,
    PlayoffFutureMatchup, PlayoffProjectionSnapshot, SleeperLeague, SleeperTeam, WeeklyTeamScore,
)
from scripts.migrate_playoff_projections import TABLES, migrate
from services import performance_sync as perf
from test_performance_routes import add_leagues, dashboard
from test_playoff_providers import (
    MFL_BRACKET, MFL_BRACKETS, MFL_LEAGUE, MFL_SCHEDULE, MFL_STANDINGS, SEASON, sleeper_league,
)


FIXED_SCORES = {1: 100, 2: 90, 3: 80, 4: 70, 5: 60, 6: 50}


def sleeper_matchups(week):
    return [
        {"roster_id": team, "matchup_id": (team + 1) // 2,
         "points": FIXED_SCORES[team] + week if week <= 4 else 0}
        for team in FIXED_SCORES
    ]


def sleeper_rosters():
    return [{"roster_id": team, "owner_id": "sleeper-owner" if team == 1 else None,
             "settings": {"wins": 4 if team % 2 else 0, "losses": 0 if team % 2 else 4, "ties": 0,
                          "fpts": points * 4 + 10, "fpts_decimal": 0,
                          "fpts_against": FIXED_SCORES[team + (1 if team % 2 else -1)] * 4 + 10,
                          "fpts_against_decimal": 0}}
            for team, points in FIXED_SCORES.items()]


@pytest.fixture
def feature(dashboard, monkeypatch):
    first, second, mfl, sleeper, other, previous = add_leagues(dashboard)
    monkeypatch.setattr(perf, "current_season", lambda: SEASON)
    dashboard.config["PLAYOFF_SIMULATIONS"] = 100
    provider = Mock()
    provider.get_nfl_season_state.return_value = {"season": str(SEASON), "season_type": "regular", "leg": 5}
    provider.get_league.return_value = sleeper_league()
    provider.get_league_rosters.return_value = sleeper_rosters()
    provider.get_matchups.side_effect = lambda _, week: sleeper_matchups(week)
    monkeypatch.setattr(perf, "sleeper_client", lambda: provider)
    with dashboard.app_context():
        db.session.add_all([SleeperTeam(league_id=sleeper, sleeper_roster_id=5, name="Roster 5"),
                            SleeperTeam(league_id=sleeper, sleeper_roster_id=6, name="Roster 6")])
        db.session.commit()
    return dashboard, provider, first, sleeper, mfl, other, previous


def sign_in(app, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    return client


def csrf(client):
    page = client.get("/leagues")
    assert page.status_code == 200
    return {"X-CSRF-Token": re.search(r'data-csrf="([0-9a-f]+)"', page.get_data(as_text=True))[1]}


def start(client, headers, payload=None):
    response = client.post("/leagues/playoffs/refresh", headers=headers, json=payload)
    assert response.status_code == 200
    return response.json


def request_step(client, headers, plan, url, step, week=None):
    return client.post(url, headers=headers, json={"refresh_token": plan["refresh_token"], "step": step, "week": week})


def prepare(client, headers, plan, platform, identifier):
    job = next(job for job in plan["jobs"] if job["key"] == f"{platform}-{identifier}")
    url = job["url"]
    response = request_step(client, headers, plan, url, "setup")
    assert response.status_code == 200
    return url, response.json


def run(client, headers, plan, platform, identifier):
    url, result = prepare(client, headers, plan, platform, identifier)
    if not result["ok"] or result.get("done"):
        return result
    for week in result["weeks"]:
        request_step(client, headers, plan, url, "week", week)
    response = request_step(client, headers, plan, url, "finish")
    assert response.status_code == 200
    return response.json


def test_manual_refresh_initializes_performance_and_persists_ui_without_fetching_on_get(feature):
    app, provider, user, league, *_ = feature
    client = sign_in(app, user)
    headers = csrf(client)
    assert provider.mock_calls == []
    plan = start(client, headers)
    url, prepared = prepare(client, headers, plan, "sleeper", league)
    assert prepared["weeks"] == list(range(1, 8))
    for week in prepared["weeks"]:
        assert request_step(client, headers, plan, url, "week", week).json["ok"]
    assert request_step(client, headers, plan, url, "finish").json["ok"]
    calls = list(provider.mock_calls)
    page = client.get("/leagues").get_data(as_text=True)
    assert provider.mock_calls == calls
    assert "Playoff Odds" in page and "Seed distribution" in page and "100 simulated regular seasons" in page
    assert "&gt;99.9%" in page and "<strong>1.0 expected playoff teams</strong>" in page
    assert "Roster 2" in page and "Clinched</button>" not in page
    with app.app_context():
        assert WeeklyTeamScore.query.count() == 24
        assert PlayoffFutureMatchup.query.count() == 9
        snapshot = PlayoffProjectionSnapshot.query.one()
        assert snapshot.completed_week == 4 and snapshot.result["simulations"] == 100
        assert snapshot.result["current_record"] == [4, 0, 0]
        assert snapshot.result["display_record"][0] > 6
        assert sum(snapshot.result["display_record"]) == pytest.approx(7)
        assert snapshot.result["history_weeks"] == 4


def test_refresh_resumes_and_fails_one_league_without_losing_success(feature):
    app, provider, user, league, *_ = feature
    client = sign_in(app, user)
    headers = csrf(client)
    first = start(client, headers)
    url, result = prepare(client, headers, first, "sleeper", league)
    assert request_step(client, headers, first, url, "week", 1).json["ok"]
    assert request_step(client, headers, first, url, "week", 5).json["ok"]
    second = start(client, headers)
    url, result = prepare(client, headers, second, "sleeper", league)
    assert result["weeks"] == [2, 3, 4, 6, 7]
    assert request_step(client, headers, first, url, "week", 6).status_code == 409
    for week in result["weeks"]:
        assert request_step(client, headers, second, url, "week", week).json["ok"]
    assert request_step(client, headers, second, url, "finish").json["ok"]

    provider.get_matchups.side_effect = lambda _, week: sleeper_matchups(week)[:-1] if week == 7 else sleeper_matchups(week)
    third = start(client, headers)
    failed = run(client, headers, third, "sleeper", league)
    assert not failed["ok"] and "complete schedule" in failed["message"]
    assert "Stale projection" in client.get("/leagues").get_data(as_text=True)
    with app.app_context():
        assert PlayoffProjectionSnapshot.query.count() == 1
        assert LeaguePlayoffConfiguration.query.one().status == "schedule_unavailable"


def test_access_ownership_cascades_and_idempotent_migration(feature):
    app, provider, user, league, _, other_league, previous = feature
    anonymous = app.test_client()
    assert anonymous.post("/leagues/playoffs/refresh").status_code == 302
    browser = sign_in(app, user)
    assert browser.post("/leagues/playoffs/refresh").status_code == 403
    headers = csrf(browser)
    plan = start(browser, headers)
    assert request_step(browser, headers, plan, f"/leagues/playoffs/refresh/mfl/{other_league}", "setup").status_code == 404
    assert request_step(browser, headers, plan, f"/leagues/playoffs/refresh/mfl/{previous}", "setup").status_code == 404
    assert run(browser, headers, plan, "sleeper", league)["ok"]

    with app.app_context():
        migrate()
        migrate()
        assert {table.name for table in TABLES} <= set(inspect(db.engine).get_table_names())
        assert PlayoffProjectionSnapshot.query.count() == 1
        # Change to a different linked roster. Old odds are hidden immediately.
        team = SleeperTeam.query.filter_by(league_id=league, sleeper_roster_id=1).one()
        team.owner_user_id = None
        db.session.commit()
    assert "1.0 expected playoff teams" not in browser.get("/leagues").get_data(as_text=True)
    with app.app_context():
        db.session.delete(db.session.get(SleeperLeague, league))
        db.session.commit()
        assert PlayoffProjectionSnapshot.query.count() == 0
        assert PlayoffFutureMatchup.query.count() == 0


def test_existing_asset_and_performance_inputs_are_reused_and_history_invalidates(feature):
    from services.playoff_sync import save_sleeper_asset_inputs

    app, provider, user, league, *_ = feature
    browser = sign_in(app, user)
    headers = csrf(browser)
    assert run(browser, headers, start(browser, headers), "sleeper", league)["ok"]
    with app.app_context():
        owned = db.session.get(SleeperLeague, league)
        payload = sleeper_league()
        payload["settings"]["current_week"] = 5
        save_sleeper_asset_inputs(owned, owned.user, payload, sleeper_rosters(), sleeper_matchups(5))
        db.session.commit()
    assert "Stale projection" in browser.get("/leagues").get_data(as_text=True)
    provider.reset_mock()
    plan = start(browser, headers, {"source": "assets", "leagues": [f"sleeper-{league}"]})
    assert run(browser, headers, plan, "sleeper", league)["ok"]
    provider.get_league.assert_not_called()
    provider.get_league_rosters.assert_not_called()
    assert all(call.args[-1] != 5 for call in provider.get_matchups.call_args_list)
    with app.app_context():
        pref = LeaguePerformancePreference.query.filter_by(sleeper_league_id=league).one()
        early = PerformanceWeek.query.filter_by(preference_id=pref.id, week=1).one()
        early.synced_at = perf.now_utc() + timedelta(seconds=1)
        db.session.commit()
    assert "Stale projection" in browser.get("/leagues").get_data(as_text=True)


def test_mfl_preserves_precise_settings_and_publishes_only_official_qualification(feature, monkeypatch):
    app, sleeper, user, _, league, *_ = feature
    mfl = Mock()
    mfl.get_league_info.return_value = MFL_LEAGUE.replace(b'id="100"', b'id="123"')
    mfl.get_standings.return_value = MFL_STANDINGS
    mfl.get_schedule.return_value = MFL_SCHEDULE
    mfl.get_playoff_brackets.side_effect = lambda *_, bracket_id=None: MFL_BRACKET if bracket_id else MFL_BRACKETS
    monkeypatch.setattr("services.playoff_sync.MFLClient", lambda *_, **__: mfl)
    sleeper.get_nfl_season_state.return_value = {"season": str(SEASON), "season_type": "regular", "leg": 2}
    browser = sign_in(app, user)
    headers = csrf(browser)
    assert not run(browser, headers, start(browser, headers), "mfl", league)["ok"]
    with app.app_context():
        config = LeaguePlayoffConfiguration.query.one()
        assert config.status == "unsupported"
        assert config.standings["0001"]["points_for"] == "55.123"
        assert PlayoffFutureMatchup.query.count() == 3
        assert PlayoffProjectionSnapshot.query.count() == 0
    sleeper.get_nfl_season_state.return_value["leg"] = 3
    assert run(browser, headers, start(browser, headers), "mfl", league)["ok"]
    with app.app_context():
        snapshot = PlayoffProjectionSnapshot.query.one()
        assert snapshot.status == "clinched" and snapshot.result["seed"] == 1
    mfl.get_playoff_brackets.side_effect = requests.Timeout
    assert not run(browser, headers, start(browser, headers), "mfl", league)["ok"]
    assert "Stale projection" in browser.get("/leagues").get_data(as_text=True)


def test_refresh_checks_older_scores_and_discloses_official_points_adjustments(feature):
    app, provider, user, league, *_ = feature
    browser = sign_in(app, user)
    headers = csrf(browser)
    assert run(browser, headers, start(browser, headers), "sleeper", league)["ok"]
    provider.get_league_rosters.return_value[0]["settings"]["fpts"] += 5
    plan = start(browser, headers)
    url, prepared = prepare(browser, headers, plan, "sleeper", league)
    assert prepared["weeks"] == [3, 4, 5, 6, 7]
    for week in prepared["weeks"]:
        assert request_step(browser, headers, plan, url, "week", week).json["ok"]
    assert request_step(browser, headers, plan, url, "finish").json["recheck_weeks"] == [1, 2]
    for week in (1, 2):
        assert request_step(browser, headers, plan, url, "week", week).json["ok"]
    assert request_step(browser, headers, plan, url, "finish").json["ok"]
    page = browser.get("/leagues").get_data(as_text=True)
    assert "Seeding uses the official totals." in page


def test_sleeper_official_bracket_uses_published_membership_and_never_simulates(feature):
    app, provider, user, league, *_ = feature
    provider.get_nfl_season_state.return_value["leg"] = 5
    provider.get_league.return_value["settings"]["playoff_week_start"] = 5
    provider.get_playoff_bracket.return_value = [{"r": 1, "t1": 2, "t2": 3}, {"r": 1, "t1": 4, "t2": 5}]
    browser = sign_in(app, user)
    headers = csrf(browser)
    result = run(browser, headers, start(browser, headers), "sleeper", league)
    assert result == {"ok": True, "done": True}
    provider.get_matchups.assert_not_called()
    with app.app_context():
        snapshot = PlayoffProjectionSnapshot.query.one()
        assert (snapshot.status, snapshot.result["simulations"], snapshot.result["probability"]) == ("eliminated", 0, 0.0)

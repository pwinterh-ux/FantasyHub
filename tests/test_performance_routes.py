from decimal import Decimal
import re
import sys
from types import ModuleType
from unittest.mock import Mock

import pytest
import requests
from sqlalchemy import event, inspect

from app import create_app, db
from models import (
    League, LeaguePerformancePreference, PerformanceSeason, PerformanceWeek, SleeperLeague, SleeperTeam,
    Team, User, WeeklyMatchupResult, WeeklyTeamScore,
)
from scripts.migrate_weekly_results import TABLES, migrate
from services import performance_sync as sync
from test_performance_sync import sleeper_rows, sleeper_settings

SEASON = 2050


@pytest.fixture
def dashboard(monkeypatch, tmp_path):
    config = ModuleType("config")
    config.TESTING = True
    config.SECRET_KEY = "performance-test-session"
    config.SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'performance.sqlite'}"
    monkeypatch.setitem(sys.modules, "config", config)
    monkeypatch.setattr("performance.routes.current_season", lambda: SEASON)
    app = create_app()
    with app.app_context():
        @event.listens_for(db.engine, "connect")
        def foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

        db.engine.dispose()
        db.metadata.create_all(bind=db.engine, tables=[table for table in db.metadata.sorted_tables if table not in TABLES])
        migrate()
    return app


def signed_in(app, user_id):
    browser = app.test_client()
    with browser.session_transaction() as state:
        state["_user_id"] = str(user_id)
        state["_fresh"] = True
    page = browser.get("/performance")
    assert page.status_code == 200
    token = re.search(r'data-csrf="([0-9a-f]+)"', page.get_data(as_text=True))[1]
    return browser, token


def add_leagues(app):
    with app.app_context():
        first = User(username="first", email="first@example.test", sleeper_user_id="sleeper-owner")
        second = User(username="second", email="second@example.test")
        db.session.add_all([first, second])
        db.session.flush()
        mfl = League(user_id=first.id, name="Alpha <League>", year=SEASON, mfl_id="123", franchise_id="0001",
                     league_host="www43.myfantasyleague.com")
        sleeper = SleeperLeague(user_id=first.id, name="Bravo League", year=SEASON, sleeper_id="123")
        shared = League(user_id=second.id, name="Same external league", year=SEASON, mfl_id="123", franchise_id="0002")
        previous = League(user_id=first.id, name="Prior season", year=SEASON - 1, mfl_id="123", franchise_id="0001")
        unidentified = SleeperLeague(user_id=first.id, name="Unidentified team", year=SEASON, sleeper_id="999")
        db.session.add_all([mfl, sleeper, shared, previous, unidentified])
        db.session.flush()
        for lid in (mfl.id, shared.id):
            db.session.add_all([Team(league_id=lid, mfl_id=f"000{team}", name=f"Franchise {team}") for team in (1, 2)])
        db.session.add_all(SleeperTeam(league_id=sleeper.id, sleeper_roster_id=rid, name=f"Roster {rid}",
                                       owner_user_id="sleeper-owner" if rid == 1 else None) for rid in range(1, 5))
        db.session.add(SleeperTeam(league_id=unidentified.id, sleeper_roster_id=1, name="Unrelated roster"))
        identifiers = (first.id, second.id, mfl.id, sleeper.id, shared.id, previous.id)
        db.session.commit()
        return identifiers


def refresh(browser, token):
    headers = {"X-CSRF-Token": token}
    response = browser.post("/performance/refresh", headers=headers)
    assert response.status_code == 200
    return response.json


def run(browser, csrf, plan, job, week=None):
    return browser.post(job["url"], headers={"X-CSRF-Token": csrf},
                        json={"refresh_token": plan["refresh_token"], "week": week})


def set_strategy(browser, csrf, platform, league_id, value, season=SEASON):
    return browser.post(f"/performance/strategy/{platform}/{league_id}", data={
        "csrf_token": csrf, "season": season, "strategy": value,
    })


def mfl_schedule(win=False):
    first, second = ('130.155515125', '120') if win else ('100.155515125', '120')
    return ('<schedule>' + ''.join(f'<weeklySchedule week="{week}"><matchup><franchise id="0001" score="{first}"/>'
            f'<franchise id="0002" score="{second}"/></matchup></weeklySchedule>' for week in range(1, 6))
            + '</schedule>').encode()


@pytest.fixture
def providers(monkeypatch):
    sleeper = Mock()
    sleeper.get_nfl_season_state.return_value = {"season": str(SEASON), "season_type": "regular", "leg": 5}
    sleeper.get_league.return_value = sleeper_settings()
    sleeper.get_matchups.return_value = sleeper_rows()
    mfl = Mock(return_value=mfl_schedule())
    monkeypatch.setattr(sync, "sleeper_client", lambda: sleeper)
    monkeypatch.setattr(sync.MFLClient, "get_schedule", mfl)
    return sleeper, mfl


def test_unauthenticated_empty_and_csrf(dashboard):
    browser = dashboard.test_client()
    assert browser.get("/performance").status_code == 302
    assert browser.get("/performance/detail/mfl/1/1").status_code == 302
    assert browser.post("/performance/refresh").status_code == 302
    assert browser.post("/performance/strategy/mfl/1").status_code == 302
    with dashboard.app_context():
        user = User(username="new", email="new@example.test")
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    browser, token = signed_in(dashboard, user_id)
    assert b"Connect a league to get started" in browser.get("/performance").data
    assert browser.post("/performance/refresh").status_code == 403
    assert browser.post("/performance/strategy/mfl/1", data={"csrf_token": "é"}).status_code == 403
    assert refresh(browser, token)["jobs"] == []


def test_backfill_persistence_refresh_corrections_and_partial_failure(dashboard, providers):
    sleeper, mfl = providers
    user, _, mid, sid, _, _ = add_leagues(dashboard)
    browser, token = signed_in(dashboard, user)
    assert b"Initialize Results" in browser.get("/performance").data
    sleeper.get_nfl_season_state.assert_not_called()
    plan = refresh(browser, token)
    mfl_job, sleeper_job, unidentified = plan["jobs"]
    assert sleeper_job["weeks"] == [1, 2, 3, 4]
    assert run(browser, token, plan, mfl_job).json["ok"]
    assert mfl.call_count == 1
    assert run(browser, token, plan, sleeper_job).json["ok"]
    for week in (1, 3, 4):
        assert run(browser, token, plan, sleeper_job, week).json["ok"]
    sleeper.get_matchups.side_effect = requests.ConnectionError("provider secret")
    failure = run(browser, token, plan, sleeper_job, 2).json
    assert not failure["ok"] and "provider secret" not in failure["message"]
    assert not run(browser, token, plan, unidentified).json["ok"]
    assert browser.get(f"/performance/detail/mfl/{mid}/5").status_code == 404
    assert run(browser, token, plan, sleeper_job, 5).status_code == 400
    assert "Coverage · 7 of 12 league-weeks verified".encode() in browser.get("/performance").data
    assert b"0-4" in browser.get("/performance?platform=mfl").data
    with dashboard.app_context():
        assert WeeklyTeamScore.query.count() == 20
        assert WeeklyMatchupResult.query.count() == 10
        row = WeeklyTeamScore.query.filter_by(week=1, external_team_id="0001").one()
        assert row.points == Decimal("100.1555151250")
        db.engine.dispose()
    assert b"Roster 2" in browser.get(f"/performance/detail/sleeper/{sid}/1").data
    second = refresh(browser, token)
    assert second["jobs"][1]["weeks"] == [2, 3, 4]
    mfl.return_value = mfl_schedule(win=True)
    assert run(browser, token, second, mfl_job).json["ok"]
    sleeper.get_matchups.side_effect = None
    assert run(browser, token, second, sleeper_job).json["ok"]
    for week in second["jobs"][1]["weeks"]:
        assert run(browser, token, second, sleeper_job, week).json["ok"]
    assert b"4-0" in browser.get("/performance?platform=mfl").data
    with dashboard.app_context():
        assert WeeklyTeamScore.query.count() == 24
        assert WeeklyMatchupResult.query.count() == 12
    mfl.side_effect = requests.HTTPError("private payload", response=Mock(status_code=401))
    third = refresh(browser, token)
    assert "rejected access" in run(browser, token, third, mfl_job).json["message"]
    assert b"4-0" in browser.get("/performance?platform=mfl").data


def test_strategy_retroactive_private_and_filtered(dashboard, providers):
    sleeper, mfl = providers
    first, second, mid, _, shared, prior = add_leagues(dashboard)
    browser, token = signed_in(dashboard, first)
    other_browser, other_token = signed_in(dashboard, second)
    plan = refresh(browser, token)
    assert run(browser, token, plan, plan["jobs"][0]).json["ok"]
    assert b'Contending or Tanking' in browser.get("/performance?platform=mfl").data
    assert b"Alpha &lt;League&gt;" in browser.get("/performance").data
    assert b"Prior season" not in browser.get("/performance").data
    assert set_strategy(browser, token, "mfl", mid, "tanking").status_code == 303
    assert set_strategy(other_browser, other_token, "mfl", mid, "contending").status_code == 404
    assert set_strategy(other_browser, other_token, "mfl", shared, "contending").status_code == 303
    assert set_strategy(browser, token, "mfl", prior, "contending").status_code == 404
    assert set_strategy(browser, token, "mfl", mid, "contending", season=SEASON-1).status_code == 400
    assert set_strategy(browser, token, "mfl", mid, "invalid").status_code == 400
    assert other_browser.get(f"/performance/detail/mfl/{mid}/1").status_code == 404
    assert run(other_browser, other_token, plan, {"url": f"/performance/refresh/mfl/{shared}"}).status_code == 403
    scoped = browser.get("/performance?platform=mfl&strategy=tanking&week=1").data
    assert b'data-actual="L" data-strategic="W">L</span>' in scoped
    assert b"Perfect strategy weeks" in scoped and b"100.0%" in scoped
    assert b"Success" in browser.get(f"/performance/detail/mfl/{mid}/1").data
    assert b"Bravo League" not in scoped
    assert b"No connected leagues match" in browser.get("/performance?strategy=contending").data
    assert browser.get("/performance?week=5").status_code == 400
    assert set_strategy(browser, token, "mfl", mid, "contending").status_code == 303
    assert b'data-actual="L" data-strategic="L">L</span>' in browser.get("/performance?platform=mfl").data
    assert mfl.call_count == 1
    sleeper.get_matchups.assert_not_called()
    with dashboard.app_context():
        assert WeeklyMatchupResult.query.count() == 4
        assert {row.result for row in WeeklyMatchupResult.query} == {"L"}
        assert LeaguePerformancePreference.query.count() == 2


def test_additive_migration_and_disconnection_cascade(dashboard, providers):
    user, _, mid, _, _, _ = add_leagues(dashboard)
    browser, token = signed_in(dashboard, user)
    plan = refresh(browser, token)
    assert run(browser, token, plan, plan["jobs"][0]).json["ok"]
    with dashboard.app_context():
        migrate()
        migrate()
        assert {table.name for table in TABLES} <= set(inspect(db.engine).get_table_names())
        assert WeeklyMatchupResult.query.count() == 4
        db.session.delete(db.session.get(League, mid))
        db.session.commit()
        assert LeaguePerformancePreference.query.count() == 0
        assert PerformanceWeek.query.count() == 0
        assert WeeklyTeamScore.query.count() == 0
        assert WeeklyMatchupResult.query.count() == 0
        assert db.session.get(PerformanceSeason, SEASON) is not None
    assert browser.get(f"/performance/detail/mfl/{mid}/1").status_code == 404



def test_unavailable_nfl_state_reuses_verified_cutoff(dashboard, providers):
    sleeper, _ = providers
    user, _, _, _, _, _ = add_leagues(dashboard)
    browser, token = signed_in(dashboard, user)
    sleeper.get_nfl_season_state.side_effect = requests.ConnectionError("private payload")
    response = browser.post("/performance/refresh", headers={"X-CSRF-Token": token})
    assert response.status_code == 503
    assert "private payload" not in response.json["message"]
    sleeper.get_nfl_season_state.side_effect = None
    refresh(browser, token)
    sleeper.get_nfl_season_state.side_effect = requests.ConnectionError("private payload")
    plan = refresh(browser, token)
    assert plan["jobs"][1]["weeks"] == [1, 2, 3, 4]
    assert plan["message"] == "Using the last verified NFL cutoff, Week 4."

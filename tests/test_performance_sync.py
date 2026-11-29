from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from services import performance_sync as sync
from services.mfl_client import MFLClient
from services.mfl_results import parse_schedule, parse_weekly_results
from services.performance_results import ProviderError
from services.sleeper_results import parse_matchups, parse_settings

MFL_TEAMS = {"0001", "0002", "0003", "0004"}
SLEEPER_TEAMS = {"1", "2", "3", "4"}
MFL_SCHEDULE = b'''<schedule>
  <weeklySchedule week="1">
    <matchup><franchise id="0001" score="0" result="L"/><franchise id="0002" score="0" result="W"/></matchup>
    <matchup><franchise id="0001" score="0" result="L"/><franchise id="0002" score="0" result="W"/></matchup>
    <matchup><franchise id="0003" score="-0.005125"/><franchise id="0001" score="0"/></matchup>
    <matchup><franchise id="0004" score="0.12345"/><franchise id="0002" score="0"/></matchup>
  </weeklySchedule>
  <weeklySchedule week="2">
    <matchup><franchise id="0001"/><franchise id="0002"/></matchup>
  </weeklySchedule>
  <weeklySchedule week="3">
    <matchup><franchise id="0001" result="W" score="5"/><franchise id="0002" result="L" score="0"/></matchup>
  </weeklySchedule>
</schedule>'''


def test_mfl_full_schedule_doubleheader_official_zero_and_future():
    results = parse_schedule(MFL_SCHEDULE, 2, "0001", MFL_TEAMS)
    first, pending = results.values()
    assert first.status == "ready"
    assert first.scores_complete
    assert len(first.scores) == 4
    assert first.scores["0001"] == Decimal(0)
    assert first.scores["0003"] == Decimal("-0.005125")
    assert [(match.opponent, match.result) for match in first.results] == [("0002", "L"), ("0003", "W")]
    assert pending.status == "unavailable"
    assert not pending.results
    assert 3 not in results


def test_mfl_all_play_missing_opponent_and_postseason_bye():
    broad = '''<franchise id="0001" score="5" result="W"/><franchise id="0002" score="3" result="L"/>
               <franchise id="0003" score="2" result="L"/><franchise id="0004" score="4" result="W"/>'''
    schedule = f'''<allWeeklyResults>
        <weeklyResults week="1">{broad}</weeklyResults>
        <weeklyResults week="2">{broad.replace('result="W"', '')}</weeklyResults>
        <weeklyResults week="3"><matchup><franchise id="0001"/><franchise id="BYE"/></matchup></weeklyResults>
        <weeklyResults week="4"><matchup regularSeason="0"><franchise id="0002" score="0" result="L"/>
        <franchise id="0003" score="1" result="W"/></matchup></weeklyResults>
        <weeklyResults week="5"><matchup><franchise id="0001" score="30"/></matchup></weeklyResults>
    </allWeeklyResults>'''
    results = parse_weekly_results(schedule, 5, "0001", MFL_TEAMS)
    assert [(item.kind, item.result) for item in results[1].results] == [("all_play", "W")]
    assert results[2].status == "unsupported"
    assert results[3].status == results[4].status == "bye"
    assert results[5].status == "unavailable"
    with pytest.raises(ProviderError, match="sign-in"):
        parse_schedule(b"<error>private</error>", 2, "0001", MFL_TEAMS)


def sleeper_rows(own=100, opponent=120):
    return [{"roster_id": 1, "matchup_id": 1, "points": own},
            {"roster_id": 2, "matchup_id": 1, "points": opponent},
            {"roster_id": 3, "matchup_id": 2, "points": 100},
            {"roster_id": 4, "matchup_id": 2, "points": 80}]


def sleeper_settings(week_start=15, median=1, round_type=0):
    return {"season": "2050", "total_rosters": 4, "settings": {"playoff_week_start": week_start,
            "league_average_match": median, "playoff_round_type": round_type}}


def test_sleeper_median_override_precision_missing_scores_and_ties():
    settings = parse_settings(sleeper_settings(), 2050)
    rows = sleeper_rows()
    first = parse_matchups(rows + [rows[0]], 1, "1", SLEEPER_TEAMS, settings)
    assert [entry.result for entry in first.results] == ["L", "T"]
    assert first.scores_complete
    assert len(first.scores) == 4
    rows[0]["custom_points"] = Decimal("100.00000125")
    corrected = parse_matchups(rows, 1, "1", SLEEPER_TEAMS, settings)
    assert corrected.scores["1"] == Decimal("100.00000125")
    assert [entry.result for entry in corrected.results] == ["L", "W"]
    rows[0]["custom_points"] = 0
    assert parse_matchups(rows, 1, "1", SLEEPER_TEAMS, settings).scores["1"] == 0
    partial = parse_matchups(rows[:-1], 1, "1", SLEEPER_TEAMS, settings)
    assert partial.status == "partial"
    assert [(entry.kind, entry.result) for entry in partial.results] == [("h2h", "L")]
    assert not partial.scores_complete
    assert parse_matchups(rows[1:], 1, "1", SLEEPER_TEAMS, settings).status == "unavailable"


def test_sleeper_playoffs_consolation_byes_and_unusual_shapes():
    settings = parse_settings(sleeper_settings(), 2050)
    rows = sleeper_rows(100, 100)
    settings["consolation"] = [{"r": 1, "t1": 1, "t2": 2, "w": 1, "l": 2}]
    playoff = parse_matchups(rows, 15, "1", SLEEPER_TEAMS, settings)
    assert [(entry.kind, entry.result) for entry in playoff.results] == [("consolation", "W")]
    assert parse_matchups(rows, 16, "1", SLEEPER_TEAMS, settings).status == "unsupported"
    settings["playoff_round"] = 1
    assert parse_matchups(rows, 15, "1", SLEEPER_TEAMS, settings).status == "unsupported"
    rows[0]["matchup_id"] = None
    assert parse_matchups(rows, 15, "1", SLEEPER_TEAMS, settings).status == "bye"
    assert parse_matchups(rows, 14, "1", SLEEPER_TEAMS, settings).status == "partial"
    rows[0]["matchup_id"] = rows[1]["matchup_id"] = 2
    assert parse_matchups(rows, 15, "1", SLEEPER_TEAMS, settings).status == "unsupported"


@pytest.mark.parametrize(("state", "expected"), [
    ({"season": "2050", "season_type": "regular", "leg": 13, "display_week": 15}, 12),
    ({"season": "2050", "season_type": "regular", "leg": 1}, 0),
    ({"season": "2050", "season_type": "post"}, 18),
    ({"season": "2049", "season_type": "off", "league_season": "2050"}, 0),
])
def test_completed_week_uses_provider_nfl_progress(state, expected):
    assert sync.get_completed_week(state, 2050) == expected


def test_mfl_private_export_avoids_logging_credentials_and_long_rate_limit_sleep(monkeypatch, caplog):
    response = requests.Response()
    response.status_code = 429
    response.url = "https://www43.myfantasyleague.com/2050/export?MFL_USER_ID=private-cookie"
    response.request = SimpleNamespace(url=response.url, method="GET")
    response.headers["Retry-After"] = "300"
    response._content = b"private-cookie"
    monkeypatch.setattr("services.mfl_client._rl.wait", Mock())
    get = Mock(return_value=response)
    monkeypatch.setattr("services.mfl_client.requests.get", get)
    client = MFLClient(2050, "https://www43.myfantasyleague.com/2050/", timeout=6)
    with pytest.raises(requests.HTTPError) as error:
        client.get_schedule("123", "MFL_USER_ID=private-cookie", bounded=True)
    assert sync._failure_message(SimpleNamespace(platform="mfl"), error.value).startswith("The provider rate limited")
    assert get.call_count == 1
    assert get.call_args.kwargs["allow_redirects"] is False
    assert "private-cookie" not in caplog.text



def test_sleeper_refresh_keeps_missing_regular_season_scores_retryable():
    complete = SimpleNamespace(status="ready", scores_complete=True)
    missing = SimpleNamespace(status="ready", scores_complete=False)
    bye = SimpleNamespace(status="bye", scores_complete=False)
    settings = {"playoff_start": 15}
    assert sync.sleeper_week_needs_refresh(missing, 1, 18, settings)
    assert not sync.sleeper_week_needs_refresh(missing, 15, 18, settings)
    assert not sync.sleeper_week_needs_refresh(bye, 16, 18, settings)
    assert not sync.sleeper_week_needs_refresh(complete, 5, 18, settings)
    assert sync.sleeper_week_needs_refresh(complete, 17, 18, settings)

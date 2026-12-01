from decimal import Decimal

import pytest

from services.playoff_rules import (
    ProjectionError, mfl_bracket_settings, mfl_official_seeds, mfl_settings, mfl_standings,
    sleeper_official_field, sleeper_rules, sleeper_standings, validate_sleeper_boundary,
)
from services.playoff_schedule import mfl_regular_season, mfl_schedule, sleeper_schedule

SEASON = 2050


def sleeper_league(*, start=1, playoff_start=8, completed=4, median=0, divisions=0, spots=4):
    return {"season": str(SEASON), "total_rosters": 6, "settings": {
        "start_week": start, "playoff_week_start": playoff_start, "last_scored_leg": completed,
        "league_average_match": median, "divisions": divisions, "playoff_teams": spots,
        "playoff_seed_type": 0, "playoff_type": 0,
    }}


def test_sleeper_rules_allow_nonstandard_postseason_and_odd_league_size():
    payload = sleeper_league(divisions=3, spots=5, median=1)
    payload["total_rosters"] = 7
    payload["settings"].update(playoff_type=9, playoff_seed_type=9)
    rules, provider = sleeper_rules(payload, SEASON)
    assert (rules.last_week, rules.spots, rules.byes, rules.median) == (7, 5, None, True)
    assert provider["teams"] == 7
    del payload["settings"]["league_average_match"]
    with pytest.raises(ProjectionError, match="median scoring"):
        sleeper_rules(payload, SEASON)


def test_sleeper_standings_require_precise_points_and_finalized_boundary():
    rules, provider = sleeper_rules(sleeper_league(), SEASON)
    standings = sleeper_standings([
        {"roster_id": team, "settings": {"wins": 2, "losses": 2, "ties": 0,
                                        "fpts": 550, "fpts_decimal": team,
                                        "fpts_against": 575, "fpts_against_decimal": 2}}
        for team in range(1, 7)
    ], provider, "1", None)
    assert standings["1"].points_for == Decimal("550.01")
    validate_sleeper_boundary(standings, rules, provider, 4)
    with pytest.raises(ProjectionError, match="different week cutoffs"):
        validate_sleeper_boundary(standings, rules, provider, 3)


def test_sleeper_future_zeros_missing_and_duplicate_roster():
    scores = [{"roster_id": team, "matchup_id": (team + 1) // 2, "points": 0} for team in range(1, 7)]
    teams = set(map(str, range(1, 7)))
    games = sleeper_schedule(scores, 6, teams)
    assert [(game.home, game.away) for game in games] == [("1", "2"), ("3", "4"), ("5", "6")]
    for invalid in (scores[:-1], scores + scores[:1], [{**scores[0], "matchup_id": 2}, *scores[1:]]):
        with pytest.raises(ProjectionError, match="complete, unambiguous schedule"):
            sleeper_schedule(invalid, 6, teams)


def test_official_bracket_membership_distinguishes_byes_from_later_round_winners():
    bracket = [{"r": 1, "t1": 3, "t2": 6}, {"r": 1, "t1": 4, "t2": 5},
               {"r": 2, "t1": 1, "t2": 4, "t2_from": {"w": 2}},
               {"r": 2, "t1": 2, "t2": 3, "t2_from": {"w": 1}}]
    assert set(sleeper_official_field(bracket, set("12345678"), 6)) == set("123456")
    with pytest.raises(ProjectionError, match="complete winners bracket"):
        sleeper_official_field(bracket[:-1], set("12345678"), 6)


MFL_LEAGUE = b'''<league id="100" startWeek="1" lastRegularSeasonWeek="2" precision="3" standingsSort="PCT,PTS,">
  <franchises count="3"><franchise id="0001"/><franchise id="0002"/><franchise id="0003"/></franchises>
</league>'''
MFL_BRACKETS = b'''<playoffBrackets><playoffBracket id="1" startWeek="3" teamsInvolved="2" bracketWinnerTitle="Champion"/>
  <playoffBracket id="2" startWeek="3" teamsInvolved="2" bracketWinnerTitle="Toilet Bowl Winner"/></playoffBrackets>'''
MFL_BRACKET = b'''<playoffBracket bracket_id="1"><playoffRound week="3"><playoffGame>
    <away seed="2" franchise_id="0002"/><home seed="1" franchise_id="0001"/>
  </playoffGame></playoffRound></playoffBracket>'''
MFL_STANDINGS = b'''<leagueStandings>
  <franchise id="0001" h2hwlt="1-0-0" pf="55.123" pa="54.999"/>
  <franchise id="0002" h2hwlt="0-1-0" pf="54.999" pa="55.123"/>
  <franchise id="0003" h2hwlt="0-0-0" pf="0" pa="0"/>
</leagueStandings>'''
MFL_SCHEDULE = b'''<schedule><weeklySchedule week="1"><matchup>
  <franchise id="0001" result="W"/><franchise id="0002" result="L"/></matchup>
  <matchup><franchise id="0003"/><franchise id="BYE"/></matchup></weeklySchedule>
  <weeklySchedule week="2">
    <matchup id="100"><franchise id="0001"/><franchise id="0002"/></matchup>
    <matchup id="101"><franchise id="0001"/><franchise id="0002"/></matchup>
    <matchup><franchise id="0003"/><franchise id="BYE"/></matchup>
    <matchup regularSeason="0"><franchise id="9999"/></matchup>
  </weeklySchedule></schedule>'''


def test_mfl_leading_zeros_precise_standings_schedule_byed_and_doubleheaders():
    settings = mfl_settings(MFL_LEAGUE, "100")
    standings = mfl_standings(MFL_STANDINGS, settings, "0001")
    assert standings["0001"].points_for == Decimal("55.123")
    games, results = mfl_schedule(MFL_SCHEDULE, settings.teams, range(1, 3), 1)
    assert len(games) == 3 and sum(game.away is None for game in games) == 1
    assert all(game.week == 2 for game in games)
    assert results["0001"]["W"] == 1 and results["0002"]["L"] == 1
    with pytest.raises(ProjectionError, match="unambiguous schedule"):
        mfl_schedule(MFL_SCHEDULE.replace(b'id="101"', b'id="100"'), settings.teams, range(1, 3), 1)
    bracket, spots = mfl_bracket_settings(MFL_BRACKETS, 3, 3)
    assert mfl_official_seeds(MFL_BRACKET, bracket, settings.teams, spots) == {"0001": 1, "0002": 2}
    with pytest.raises(ProjectionError, match="complete championship"):
        mfl_official_seeds(MFL_BRACKET.replace(b'franchise_id="0001"', b''), bracket, settings.teams, spots)

def test_explicit_sleeper_bye():
    rows = [{"roster_id": 1, "matchup_id": None},
            {"roster_id": 2, "matchup_id": 1}, {"roster_id": 3, "matchup_id": 1}]
    games = sleeper_schedule(rows, 6, set("123"))
    assert [(game.home, game.away) for game in games] == [("2", "3"), ("1", None)]
    del rows[0]["matchup_id"]
    with pytest.raises(ProjectionError, match="unambiguous schedule"):
        sleeper_schedule(rows, 6, set("123"))


def test_mfl_dates_can_be_inferred_from_explicit_schedule_boundary():
    schedule = b"""<schedule>
        <weeklySchedule week="1"><matchup regularSeason="1"/></weeklySchedule>
        <weeklySchedule week="2"><matchup regularSeason="0"/></weeklySchedule>
    </schedule>"""
    assert mfl_regular_season(schedule, None, None) == (1, 1)
    with pytest.raises(ProjectionError, match="regular-season boundary"):
        mfl_regular_season(schedule.replace(b'regularSeason="0"', b''), None, None)

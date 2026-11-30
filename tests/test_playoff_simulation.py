from decimal import Decimal

import pytest

from services.playoff_simulation import Game, Rules, Standing, Strength, estimate_strength, simulate, standing_key


def team(wins=0, losses=0, ties=0, pf="0", pa="0", division=None):
    return Standing(wins, losses, ties, Decimal(pf), Decimal(pa), division)


def predicted(mean, deviation=0):
    return Strength(mean, deviation, mean, mean, 4)


def test_doubleheader_uses_one_weekly_score_and_one_points_for_total():
    standings = {"a": team(pf="0.06"), "b": team(pf="0.05"), "c": team(pf="0.04"), "d": team(pf="0.03")}
    strengths = dict(zip(standings, map(predicted, (110, 95, 80, 75))))
    games = [Game(6, "ab", "a", "b"), Game(6, "ac", "a", "c"), Game(6, "bd", "b", "d")]
    result = simulate(standings, strengths, games, Rules(1, 6, 2), "a", count=20, seed=10)
    assert result["record"] == [2, 0, 0]
    assert result["rank"] == 1
    assert [game["probability"] for game in result["games"]] == [1, 1]
    # B has two games and C has one. PF is used for equal winning percentages,
    # with a bye entry for A and regular contests on the following week.
    standings = {"a": team(0, 1, pf="100.01"), "b": team(0, 1, pf="100.00"),
                 "c": team(1, 0), "d": team(1, 0, pf="1")}
    strengths = dict(zip(standings, map(predicted, (80, 90, 100, 100))))
    result = simulate(standings, strengths, [Game(6, "ac", "a", "c"), Game(6, "ad", "a", "d"),
                                               Game(6, "bc", "b", "c")],
                      Rules(1, 6, 4), "b", count=10)
    assert result["rank"] == 3  # B places above A only when A's weekly score is counted once.


def test_median_ties_and_probability_distributions():
    standings = dict.fromkeys("abcd", team())
    strengths = dict(zip(standings, map(predicted, (120, 100, 100, 90))))
    rules = Rules(1, 5, 2, median=True, coin_toss=True)
    games = [Game(5, "ab", "a", "b"), Game(5, "cd", "c", "d")]
    result = simulate(standings, strengths, games, rules, "b", count=25, seed=5)
    assert result["record"] == [0, 1, 1]
    assert result["display_record"] == [0, 1, 1]
    assert result["games"][0]["probability"] == 0
    assert result["distribution"] == [1, 0, 0]
    assert sum(result["distribution"]) == pytest.approx(1)


def test_percentages_precise_points_and_points_against_tiebreakers():
    rules = Rules(1, 6, 2)
    assert standing_key(team(3, 1, pf="10"), rules) > standing_key(team(4, 2, pf="999"), rules)
    assert standing_key(team(4, 2, pf="200.02"), rules) > standing_key(team(4, 2, pf="200.01", pa="500"), rules)
    assert standing_key(team(4, 2, pf="200.01", pa="600.02"), rules) > standing_key(
        team(4, 2, pf="200.01", pa="600.01"), rules
    )


def test_division_winners_precede_stronger_wild_cards():
    standings = {
        "a": team(8, 0, division="1"), "b": team(7, 1, division="1"),
        "c": team(4, 4, division="2"), "d": team(1, 7, division="2"),
    }
    strengths = dict(zip(standings, map(predicted, (120, 110, 100, 90))))
    games = [Game(9, "ac", "a", "c"), Game(9, "bd", "b", "d")]
    result = simulate(standings, strengths, games, Rules(1, 9, 3, byes=2, division_winners=True), "c", count=8)
    assert (result["rank"], result["seed"], result["bye_probability"]) == (3, 2, 1)


def test_reproducible_odds_league_relative_scoring_and_minimum_coverage():
    standings = dict.fromkeys("abcd", team(2, 2))
    history = {name: dict(enumerate(scores, 1)) for name, scores in zip(
        standings, ((160, 161, 170, 180), (70, 72, 71, 50), (96, 95, 118, 90), (130, 90, 99, 105))
    )}
    strengths = estimate_strength(history, 4)
    assert strengths["a"].mean > strengths["b"].mean
    assert strengths["a"].deviation > 0 and strengths["a"].weeks == 4
    games = [Game(5, "ab", "a", "b"), Game(5, "cd", "c", "d")]
    rules = Rules(1, 5, 2)
    result = simulate(standings, strengths, games, rules, "a", count=300, seed=42)
    assert result == simulate(standings, strengths, games, rules, "a", count=300, seed=42)
    assert 0 <= result["probability"] <= 1
    assert result["probability"] > simulate(standings, strengths, games, rules, "b", count=300, seed=42)["probability"]
    assert sum(result["display_record"]) == pytest.approx(5)
    with pytest.raises(ValueError, match="at least 5"):
        estimate_strength(history, 4, minimum=5)


def test_exact_rank_tie_shares_sleeper_default_coin_flip():
    standings = dict.fromkeys("ab", team())
    strengths = dict.fromkeys("ab", predicted(100))
    result = simulate(standings, strengths, [Game(6, "ab", "a", "b")],
                      Rules(1, 6, 1, coin_toss=True), "a", count=5)
    assert result["distribution"] == [0.5, 0.5]
    assert result["rank"] == 1.5
    with pytest.raises(ValueError, match="unresolved"):
        simulate(standings, strengths, [Game(6, "ab", "a", "b")], Rules(1, 6, 1), "a", count=5)

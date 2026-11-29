from decimal import Decimal
from types import SimpleNamespace

import pytest

from services.performance_metrics import Cell, build_cell, strategy_result, summarize


def contest(value, opponent, kind="h2h"):
    return SimpleNamespace(result=value, opponent_team_id=opponent, matchup_type=kind)


def league_week(strategy, results, scores=None, status="ready", complete=False):
    league = SimpleNamespace(team_id="1", names={"2": "Opponent"})
    week = SimpleNamespace(status=status, note=None, league_size=len(scores or {}), scores_complete=complete)
    return build_cell(league, strategy, week, scores or {}, results)


@pytest.mark.parametrize(("strategy", "outcome", "expected"), [
    ("contending", "W", "W"), ("contending", "L", "L"), ("contending", "T", "T"),
    ("tanking", "W", "L"), ("tanking", "L", "W"), ("tanking", "T", "T"),
    ("neutral", "W", None), ("neutral", "L", None), ("neutral", "T", None),
])
def test_strategy_rules(strategy, outcome, expected):
    assert strategy_result(strategy, outcome) == expected


def test_portfolio_example_and_neutral():
    rows = []
    for strategy, outcomes in (("contending", "WWWWWWWLL"), ("tanking", "WLLLLL")):
        rows.append({"strategy": strategy, "cells": {1: league_week(strategy, [contest(r, "2") for r in outcomes])}})
    metrics, _ = summarize(rows, [1])
    assert metrics.actual.label == "8-7"
    assert float(metrics.actual.rate) == pytest.approx(0.53333, abs=0.00001)
    assert metrics.strategic.label == "12-3"
    assert metrics.strategic.rate == Decimal("0.8")
    rows.append({"strategy": "neutral", "cells": {1: league_week("neutral", [contest("T", "2")])}})
    metrics, _ = summarize(rows, [1])
    assert metrics.actual.label == "8-7-1"
    assert metrics.actual.credits == Decimal("8.5")
    assert metrics.strategic.label == "12-3"


def test_rank_all_play_and_expected_win_probabilities_avoid_double_counting_scores():
    scores = {"1": Decimal("100.125"), "2": Decimal("150"),
              "3": Decimal("100.125"), "4": Decimal("80")}
    games = [contest("L", "2"), contest("T", "3"), contest("W", None, "median")]
    tank = league_week("tanking", games, scores, complete=True)
    metrics = tank.totals
    assert tank.rank == 2
    assert metrics.actual.label == "1-1-1"
    assert metrics.strategic.credits == Decimal("1.5")
    assert metrics.all_play.label == "1-1-1"
    assert metrics.all_play.rate == Decimal("0.5")
    assert metrics.expected == Decimal("1.0")
    assert metrics.luck == Decimal("-0.5")
    assert metrics.strategic_expected == Decimal("1.0")
    assert metrics.strategy_luck == Decimal("0.5")
    assert tank.details[0]["margin"] == Decimal("-49.875")
    contending = league_week("contending", games, scores, complete=True).totals
    assert contending.strategy_luck == Decimal("-0.5")
    assert league_week("contending", games, scores).totals.luck is None


def test_perfect_week_requires_coverage_and_a_successful_contest():
    win = league_week("contending", [contest("W", "2")])
    partial = league_week("tanking", [contest("L", "2")], status="partial")
    bye = Cell("bye")
    rows = [
        {"strategy": "contending", "cells": {1: win, 2: win, 3: bye}},
        {"strategy": "tanking", "cells": {1: bye, 2: partial, 3: bye}},
        {"strategy": "neutral", "cells": {1: Cell(), 2: Cell(), 3: Cell()}},
    ]
    _, weekly = summarize(rows, [1, 2, 3])
    assert [week["perfect"] for week in weekly] == [True, False, False]

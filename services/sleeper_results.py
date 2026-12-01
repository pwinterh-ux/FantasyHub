"""Normalize completed Sleeper matchups and regular-season median games."""
from collections import defaultdict
from statistics import median

from services.performance_results import (
    BYE, PARTIAL, READY, UNAVAILABLE, UNSUPPORTED,
    ProviderError, Result, Week, compare, positive_int, score,
)


def parse_settings(payload, season):
    if not isinstance(payload, dict) or positive_int(payload.get("season")) != season:
        raise ProviderError("Sleeper could not verify the connected league for this season.")
    settings = payload.get("settings")
    if not isinstance(settings, dict):
        raise ProviderError("Sleeper did not return league settings.")
    start = 0 if str(settings.get("playoff_teams")) == "0" else settings.get("playoff_week_start")
    teams = positive_int(payload.get("total_rosters"))
    median_setting = settings.get("league_average_match", 0)
    playoff_round = settings.get("playoff_round_type", 0)
    if (str(start) not in {str(week) for week in range(0, 19)} or not teams
            or str(median_setting) not in {"0", "1"} or not str(playoff_round).isdigit()):
        raise ProviderError("Sleeper returned league settings that Performance cannot verify.")
    return {"playoff_start": int(start), "median": int(median_setting) == 1,
            "teams": teams, "playoff_round": int(playoff_round)}


def _row_points(row):
    override = row.get("custom_points")
    return score(override if override is not None else row.get("points"))


def _bracket_result(settings, week, own_id, opponent):
    current_round = week - settings["playoff_start"] + 1
    teams = {int(own_id), int(opponent)}
    outcomes = set()
    for kind in ("playoff", "consolation"):
        for row in settings.get(kind, []):
            if (row["r"] == current_round and {row["t1"], row["t2"]} == teams
                    and {row["w"], row["l"]} == teams):
                outcomes.add((kind, "W" if row["w"] == int(own_id) else "L"))
    return next(iter(outcomes)) if len(outcomes) == 1 else None


def parse_matchups(payload, week, own_id, known_ids, settings):
    size = settings["teams"]
    if not isinstance(payload, list) or not payload:
        return Week(UNAVAILABLE, "Sleeper returned no matchups for this week.", league_size=size)
    rows = {}
    for row in payload:
        rid = positive_int(row.get("roster_id")) if isinstance(row, dict) else None
        if rid is None:
            return Week(UNAVAILABLE, "Sleeper returned an invalid roster in the matchup data.", league_size=size)
        rid = str(rid)
        if rid in rows and (rows[rid].get("matchup_id"), _row_points(rows[rid])) != (
            row.get("matchup_id"), _row_points(row)
        ):
            return Week(UNAVAILABLE, "Sleeper returned conflicting rows for a roster.", league_size=size)
        rows[rid] = row
    scores = {rid: points for rid, row in rows.items() if (points := _row_points(row)) is not None}
    scores_complete = len(known_ids) == size and set(scores) == known_ids
    weeks_start = settings["playoff_start"]
    postseason = bool(weeks_start and week >= weeks_start)
    own = rows.get(own_id)
    result = Week(READY, scores=scores, scores_complete=scores_complete, league_size=size)
    if own is None:
        result.status, result.note = UNAVAILABLE, "The linked Sleeper roster is absent from the matchup response."
        return result

    mid = own.get("matchup_id")
    opponents = [rid for rid, row in rows.items()
                 if rid != own_id and positive_int(row.get("matchup_id")) == positive_int(mid)]
    if mid is None and postseason:
        result.status, result.note = BYE, "No scheduled postseason contest."
    elif settings.get("regular_season_byes") and "matchup_id" in own and mid is None:
        result.status, result.note = BYE, "Scheduled bye."
    elif mid is None:
        result.status, result.note = UNAVAILABLE, "Sleeper did not identify a regular-season opponent."
    elif len(opponents) > 1 or not positive_int(mid):
        result.status, result.note = UNSUPPORTED, "Sleeper matchup has an unsupported grouping."
    elif not opponents:
        result.status, result.note = UNAVAILABLE, "Sleeper is missing an opponent or a finalized matchup score."
    elif postseason and settings["playoff_round"] != 0:
        result.status, result.note = UNSUPPORTED, "Multi-week Sleeper playoff rounds are unavailable."
    else:
        opponent = opponents[0]
        actual = compare(scores[own_id], scores[opponent]) if own_id in scores and opponent in scores else None
        official = _bracket_result(settings, week, own_id, opponent) if postseason else None
        if official:
            kind, actual = official
            result.results.append(Result(f"matchup:{mid}", kind, actual, opponent))
        elif actual is None:
            result.status, result.note = UNAVAILABLE, "Sleeper is missing a finalized matchup score."
        elif postseason and actual == "T":
            result.status, result.note = UNSUPPORTED, "Sleeper playoff tiebreaker could not be verified."
        else:
            kind = "postseason" if postseason else "h2h"
            result.results.append(Result(f"matchup:{mid}", kind, actual, opponent))

    if settings["median"] and not postseason:
        if scores_complete:
            result.results.append(Result("median", "median", compare(scores[own_id], median(scores.values()))))
        elif result.status == READY:
            result.status, result.note = PARTIAL, "The median game requires a score for every Sleeper roster."
    if result.results and result.status not in {READY, BYE}:
        result.status = PARTIAL
    return result

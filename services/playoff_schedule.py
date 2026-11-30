"""Validate full-league schedules independently of future score placeholders."""
from collections import Counter, defaultdict
from hashlib import sha256

from services.mfl_results import franchise_id
from services.performance_results import positive_int
from services.playoff_rules import ProjectionError, SCHEDULE, STANDINGS, xml_export
from services.playoff_simulation import Game


def _incomplete(week):
    return ProjectionError(SCHEDULE, f"The provider did not return a complete, unambiguous schedule for Week {week}.")


def sleeper_schedule(payload, week, teams):
    groups = defaultdict(list)
    seen = set()
    if not isinstance(payload, list):
        raise _incomplete(week)
    for row in payload:
        team = positive_int(row.get("roster_id")) if isinstance(row, dict) else None
        matchup = positive_int(row.get("matchup_id")) if team else None
        team = str(team)
        if team not in teams or team in seen or matchup is None:
            raise _incomplete(week)
        seen.add(team)
        groups[matchup].append(team)
    if seen != teams or any(len(group) != 2 for group in groups.values()):
        raise _incomplete(week)
    return [Game(week, f"matchup:{key}", *sorted(group)) for key, group in sorted(groups.items())]


def mfl_schedule(payload, teams, weeks, completed):
    root = xml_export(payload, "schedule", SCHEDULE)
    weeks = set(weeks)
    games = {}
    records = {team: Counter() for team in teams}
    for weekly in root.findall("weeklySchedule"):
        week = positive_int(weekly.get("week"))
        if week not in weeks:
            continue
        if week in games:
            raise _incomplete(week)
        matches = {}
        byes = set()
        active = Counter()
        for node in weekly.findall("matchup"):
            if node.get("regularSeason") == "0":
                continue
            sides = [(row.get("id") or row.get("franchise"), row.get("isHome"), row.get("result"))
                     for row in node.findall("franchise")]
            if not sides:
                sides = [(node.get("home"), "1", None), (node.get("away"), "0", None)]
            ids = [franchise_id(raw) for raw, _, _ in sides]
            if len(sides) != 2 or any(team not in teams for team in ids if team is not None):
                raise _incomplete(week)
            if None in ids:
                team = next((team for team in ids if team), None)
                if (not team or team in byes or any(str(raw).upper() not in {"BYE", "0", "0000"}
                                                   for (raw, _, _), fid in zip(sides, ids) if fid is None)):
                    raise _incomplete(week)
                byes.add(team)
                matches[f"bye:{team}"] = Game(week, f"bye:{team}", team, None)
                continue
            if ids[0] == ids[1]:
                raise _incomplete(week)
            home_flags = [side[1] for side in sides]
            if "1" in home_flags and "0" in home_flags:
                home, away = ids[home_flags.index("1")], ids[home_flags.index("0")]
            else:
                home, away = sorted(ids)
            provider_id = node.get("id") or node.get("matchupId")
            key = ("matchup:" + sha256(provider_id.encode()).hexdigest()
                   if provider_id else f"{home}:{away}")
            if key in matches:
                raise _incomplete(week)
            matches[key] = Game(week, key, home, away)
            active.update(ids)
            if week <= completed:
                outcomes = tuple(side[2] for side in sides)
                if outcomes not in {("W", "L"), ("L", "W"), ("T", "T")}:
                    raise ProjectionError(STANDINGS, f"MFL did not verify finalized matchup results for Week {week}.")
                for team, outcome in zip(ids, outcomes):
                    records[team][outcome] += 1
        if set(active) | byes != teams or byes.intersection(active) or max(active.values(), default=0) > 2:
            raise _incomplete(week)
        games[week] = sorted(matches.values(), key=lambda game: game.key)
    if missing := weeks - games.keys():
        raise _incomplete(min(missing))
    return [game for week in sorted(games) for game in games[week] if week > completed], records

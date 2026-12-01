"""Validate full-league schedules independently of future score placeholders."""
from collections import Counter, defaultdict
from hashlib import sha256

from services.mfl_results import franchise_id
from services.performance_results import LAST_WEEK, compare, positive_int, score
from services.playoff_rules import ProjectionError, SCHEDULE, SETTINGS, STANDINGS, xml_export
from services.playoff_simulation import Game


OPPOSITE = {"W": "L", "L": "W", "T": "T"}


def _incomplete(week):
    return ProjectionError(SCHEDULE, f"The provider did not return a complete, unambiguous schedule for Week {week}.")


def sleeper_schedule(payload, week, teams):
    groups = defaultdict(list)
    seen = set()
    byes = []
    if not isinstance(payload, list):
        raise _incomplete(week)
    for row in payload:
        team = positive_int(row.get("roster_id")) if isinstance(row, dict) else None
        matchup = positive_int(row.get("matchup_id")) if team else None
        team = str(team)
        if team not in teams or team in seen:
            raise _incomplete(week)
        seen.add(team)
        if matchup is not None:
            groups[matchup].append(team)
        elif "matchup_id" in row and row["matchup_id"] is None:
            byes.append(Game(week, f"bye:{team}", team, None))
        else:
            raise _incomplete(week)
    if seen != teams or any(len(group) != 2 for group in groups.values()):
        raise _incomplete(week)
    return [Game(week, f"matchup:{key}", *sorted(group)) for key, group in sorted(groups.items())] + byes


def mfl_regular_season(payload, start, end):
    if start is not None and end is not None:
        return start, end
    root = xml_export(payload, "schedule", SCHEDULE)
    classified = {}
    for node in root.findall("weeklySchedule"):
        week = positive_int(node.get("week"))
        flags = {match.get("regularSeason") for match in node.findall("matchup")}
        if week and flags == {"1"}:
            classified[week] = True
        elif week and flags == {"0"}:
            classified[week] = False
    regular = [week for week, is_regular in classified.items() if is_regular]
    if regular:
        first, last = min(regular), max(regular)
        inferred_start = first if first == 1 or classified.get(first - 1) is False else None
        inferred_end = last if last == LAST_WEEK or classified.get(last + 1) is False else None
        start, end = start or inferred_start, end or inferred_end
        if (start is not None and end is not None and start <= first <= last <= end <= LAST_WEEK
                and all(classified.get(week) is True for week in range(start, end + 1))):
            return start, end
    raise ProjectionError(SETTINGS, "MFL did not identify the regular-season boundary in league settings or the schedule.")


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
            rows = node.findall("franchise")
            sides = [(row.get("id") or row.get("franchise"), row.get("isHome"), row.get("result"))
                     for row in rows]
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
                left, right = ((side[2] or "").strip().upper() for side in sides)
                if left in OPPOSITE and not right:
                    right = OPPOSITE[left]
                elif right in OPPOSITE and not left:
                    left = OPPOSITE[right]
                elif not left and not right and len(rows) == 2:
                    first, second = (score(row.get("score")) for row in rows)
                    if first is not None and second is not None:
                        left = compare(first, second)
                        right = OPPOSITE[left]
                if left not in OPPOSITE or right != OPPOSITE[left]:
                    raise ProjectionError(STANDINGS, f"MFL did not verify finalized matchup results for Week {week}.")
                for team, outcome in zip(ids, (left, right)):
                    records[team][outcome] += 1
        if set(active) | byes != teams or byes.intersection(active) or max(active.values(), default=0) > 2:
            raise _incomplete(week)
        games[week] = sorted(matches.values(), key=lambda game: game.key)
    if missing := weeks - games.keys():
        raise _incomplete(min(missing))
    return [game for week in sorted(games) for game in games[week] if week > completed], records

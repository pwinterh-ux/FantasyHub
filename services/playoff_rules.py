"""Conservative translations of provider playoff settings and standings."""
from dataclasses import dataclass
from decimal import Decimal
import re
from xml.etree import ElementTree as ET

from services.mfl_results import franchise_id
from services.performance_results import LAST_WEEK, ProviderError, positive_int, score
from services.playoff_simulation import Rules, Standing

SETTINGS = "settings_unavailable"
UNSUPPORTED = "unsupported"
SCHEDULE = "schedule_unavailable"
HISTORY = "insufficient_history"
STANDINGS = "standings_unavailable"
BRACKET = "bracket_unavailable"


class ProjectionError(ProviderError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class MFLSettings:
    start: int
    end: int
    precision: int
    divisions: dict
    sort: tuple
    teams: set


def nonnegative(value):
    return 0 if str(value) == "0" else positive_int(value)


def sleeper_rules(payload, season):
    if not isinstance(payload, dict) or positive_int(payload.get("season")) != season:
        raise ProjectionError(SETTINGS, "Sleeper did not confirm the connected league season.")
    settings = payload.get("settings")
    if not isinstance(settings, dict):
        raise ProjectionError(SETTINGS, "Sleeper did not return playoff settings.")
    size = positive_int(payload.get("total_rosters"))
    spots = nonnegative(settings.get("playoff_teams"))
    start = positive_int(settings.get("start_week"))
    postseason = positive_int(settings.get("playoff_week_start"))
    median = nonnegative(settings.get("league_average_match"))
    divisions = nonnegative(settings.get("divisions", 0))
    scored_week = nonnegative(settings.get("last_scored_leg"))
    if spots == 0:
        raise ProjectionError(UNSUPPORTED, "This Sleeper league has no playoffs configured.")
    if (size is None or spots is None or start is None or postseason is None
            or not 1 <= start < postseason <= LAST_WEEK or median not in (0, 1)
            or divisions is None or scored_week is None or scored_week > LAST_WEEK):
        raise ProjectionError(SETTINGS, "Sleeper's export is missing settings needed to verify playoff odds.")
    byes = {4: 0, 6: 2, 8: 0}.get(spots)
    provider_settings = {
        "source": "Sleeper league and rosters", "teams": size, "divisions": divisions,
        "last_scored_leg": scored_week, "playoff_seed_type": settings.get("playoff_seed_type"),
        "playoff_type": settings.get("playoff_type"),
    }
    rules = Rules(start, postseason - 1, spots, median=bool(median), byes=byes,
                  division_winners=divisions == 2 and spots == 6, coin_toss=True)
    return rules, provider_settings


def validate_sleeper_rules(rules, settings):
    divisions, size = settings["divisions"], settings["teams"]
    if (rules.byes is None or rules.spots > size or size % 2 or divisions not in (0, 1, 2)
            or (divisions == 2 and not rules.division_winners)
            or str(settings["playoff_seed_type"]) not in {"None", "0"}
            or str(settings["playoff_type"]) != "0"):
        raise ProjectionError(UNSUPPORTED, "This Sleeper playoff format or seeding configuration could not be verified.")


def _split_points(settings, field):
    whole = score(settings.get(field))
    cents = nonnegative(settings.get(f"{field}_decimal"))
    if whole is None or whole != int(whole) or cents is None or cents > 99:
        return None
    return whole + Decimal(cents).scaleb(-2)


def sleeper_standings(rosters, provider, own, owner_id):
    results = {}
    if not isinstance(rosters, list):
        raise ProjectionError(STANDINGS, "Sleeper did not return league rosters.")
    for row in rosters:
        rid = positive_int(row.get("roster_id")) if isinstance(row, dict) else None
        settings = row.get("settings") if rid else None
        if not rid or not isinstance(settings, dict) or str(rid) in results:
            raise ProjectionError(STANDINGS, "Sleeper returned incomplete or duplicate roster standings.")
        if str(rid) == own and owner_id and str(row.get("owner_id")) != str(owner_id):
            co_owners = row.get("co_owners") or []
            if str(owner_id) not in {str(value) for value in co_owners}:
                raise ProjectionError(STANDINGS, "The linked team no longer matches Sleeper roster ownership.")
        record = [nonnegative(settings.get(key)) for key in ("wins", "losses", "ties")]
        points_for = _split_points(settings, "fpts")
        points_against = _split_points(settings, "fpts_against")
        division = positive_int(settings.get("division"))
        if None in (*record, points_for, points_against):
            raise ProjectionError(STANDINGS, "Sleeper standings are missing a record or precise point totals.")
        results[str(rid)] = Standing(*record, points_for, points_against, str(division) if division else None)
    if len(results) != provider["teams"] or own not in results:
        raise ProjectionError(STANDINGS, "Sleeper standings are missing a roster or the linked team.")
    return results


def validate_sleeper_boundary(standings, rules, provider, completed):
    number = max(0, completed - rules.start_week + 1) * (2 if rules.median else 1)
    scored = provider["last_scored_leg"]
    if (min(scored, rules.last_week) != completed or any(team.games != number for team in standings.values())
            or sum(team.wins for team in standings.values()) != sum(team.losses for team in standings.values())):
        raise ProjectionError(STANDINGS, "Sleeper standings and finalized scoring use different week cutoffs. Try again after results settle.")
    divisions = {team.division for team in standings.values()}
    if (rules.division_winners and divisions != {"1", "2"}
            or provider["divisions"] <= 1 and len(divisions - {None}) > provider["divisions"]):
        raise ProjectionError(SETTINGS, "Sleeper did not verify both division assignments.")


def xml_export(payload, tag, status):
    try:
        root = ET.fromstring(payload)
    except (ET.ParseError, TypeError):
        root = None
    if root is None or root.tag != tag:
        raise ProjectionError(status, "MFL did not return the expected export. Check the connection and MFL sign-in.")
    return root


def mfl_settings(payload, external_id):
    root = xml_export(payload, "league", SETTINGS)
    start = positive_int(root.get("startWeek"))
    end = positive_int(root.get("lastRegularSeasonWeek"))
    precision = nonnegative(root.get("precision"))
    franchises = root.find("franchises")
    rows = root.findall("./franchises/franchise")
    divisions = {franchise_id(row.get("id")): row.get("division") for row in rows}
    if (positive_int(root.get("id")) != positive_int(external_id) or start is None or end is None
            or not start <= end <= LAST_WEEK or precision not in range(11)
            or franchises is None or positive_int(franchises.get("count")) != len(divisions)
            or len(rows) != len(divisions) or None in divisions):
        raise ProjectionError(SETTINGS, "MFL did not verify the regular-season dates, franchises or scoring precision.")
    sort = tuple(token for token in (root.get("standingsSort") or "").split(",") if token)
    return MFLSettings(start, end, precision, divisions, sort, set(divisions))


def mfl_standings(payload, settings, own):
    root = xml_export(payload, "leagueStandings", STANDINGS)
    results = {}
    for row in root.findall("franchise"):
        team = franchise_id(row.get("id"))
        record = (row.get("h2hwlt") or "").strip()
        pf, pa = score(row.get("pf")), score(row.get("pa"))
        if (team in results or team not in settings.teams or not re.fullmatch(r"[0-9]+-[0-9]+-[0-9]+", record)
                or pf is None or pa is None):
            raise ProjectionError(STANDINGS, "MFL did not return a complete, precise standings row for every franchise.")
        results[team] = Standing(*map(int, record.split("-")), pf, pa, settings.divisions[team])
    if results.keys() != settings.teams or own not in results:
        raise ProjectionError(STANDINGS, "MFL standings are missing a franchise or the linked team.")
    return results


def mfl_bracket_settings(payload, first_week, teams):
    root = xml_export(payload, "playoffBrackets", BRACKET)
    # A bracket ID is not the championship discriminator. Use an unambiguous
    # provider-published title and require its entry week to match league settings.
    candidates = [row for row in root.findall("playoffBracket")
                  if re.search(r"\bchampion(?:ship)?\b", row.get("bracketWinnerTitle", ""), re.I)
                  and positive_int(row.get("startWeek")) == first_week]
    if len(candidates) != 1:
        raise ProjectionError(SETTINGS, "MFL did not identify a single championship bracket.")
    row = candidates[0]
    identifier, spots = positive_int(row.get("id")), positive_int(row.get("teamsInvolved"))
    if not identifier or spots is None or not 2 <= spots <= teams:
        raise ProjectionError(SETTINGS, "MFL did not verify the number of championship entrants.")
    return str(identifier), spots


def mfl_official_seeds(payload, identifier, teams, spots):
    root = xml_export(payload, "playoffBracket", BRACKET)
    seeds = {}
    if root.get("bracket_id") == identifier:
        for side in root.findall("./playoffRound/playoffGame/*"):
            number = positive_int(side.get("seed"))
            if number is None:
                continue
            team = franchise_id(side.get("franchise_id"))
            if team not in teams or (team in seeds and seeds[team] != number):
                break
            seeds[team] = number
        else:
            if len(seeds) == spots and set(seeds.values()) == set(range(1, spots + 1)):
                return seeds
    raise ProjectionError(BRACKET, "MFL has not published the complete championship field and seeds.")


def sleeper_official_field(payload, teams, spots):
    if isinstance(payload, list):
        entrants = set()
        for game in payload:
            if not isinstance(game, dict) or not positive_int(game.get("r")):
                break
            for side in ("t1", "t2"):
                team = positive_int(game.get(side))
                if team and not game.get(f"{side}_from"):
                    entrants.add(str(team))
        else:
            if len(entrants) == spots and entrants <= teams:
                return dict.fromkeys(entrants)
    raise ProjectionError(BRACKET, "Sleeper has not published the complete winners bracket.")


def sleeper_settings_subset(payload):
    """Keep only non-sensitive fields needed to reuse settings from another refresh."""
    fields = (
        "playoff_teams", "start_week", "playoff_week_start", "league_average_match",
        "divisions", "last_scored_leg", "playoff_seed_type", "playoff_type", "playoff_round_type",
    )
    settings = payload.get("settings") or {}
    return {**{key: payload.get(key) for key in ("season", "total_rosters")},
            "settings": {key: settings[key] for key in fields if key in settings}}

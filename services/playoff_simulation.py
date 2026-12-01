"""League-level scoring estimates and regular-season Monte Carlo projections."""
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import floor, lcm, sqrt
from random import Random
from statistics import fmean

MODEL_VERSION = "2"
DEFAULT_SIMULATIONS = 10_000
MIN_HISTORY = 4
HALF_LIFE = 4


@dataclass(frozen=True)
class Rules:
    start_week: int
    last_week: int
    spots: int | None = None
    precision: int | None = 2
    median: bool = False
    byes: int | None = None


@dataclass(frozen=True)
class Standing:
    wins: int
    losses: int
    ties: int
    points_for: Decimal
    points_against: Decimal
    division: str | None = None

    @property
    def games(self):
        return self.wins + self.losses + self.ties

    @property
    def record(self):
        return [self.wins, self.losses, self.ties]


@dataclass(frozen=True)
class Game:
    week: int
    key: str
    home: str
    away: str | None


@dataclass(frozen=True)
class Strength:
    mean: float
    deviation: float
    season_average: float
    recent_average: float
    weeks: int


def estimate_strength(history, cutoff, minimum=MIN_HISTORY, half_life=HALF_LIFE):
    """Fit scores in league units, with small samples shrunk toward the league."""
    if not history or any(len(weeks) < minimum for weeks in history.values()):
        raise ValueError(f"Each team needs at least {minimum} usable regular-season scoring weeks.")
    estimates = {}
    for team, weeks in history.items():
        samples = [(week, float(value)) for week, value in sorted(weeks.items())]
        weights = [2 ** ((week - cutoff) / half_life) for week, _ in samples]
        total = sum(weights)
        mean = sum(weight * points for weight, (_, points) in zip(weights, samples)) / total
        variance = sum(weight * (points - mean) ** 2 for weight, (_, points) in zip(weights, samples)) / total
        estimates[team] = (mean, variance, [points for _, points in samples])
    league_mean = fmean(mean for mean, _, _ in estimates.values())
    typical_score = fmean(abs(mean) for mean, _, _ in estimates.values())
    league_variance = fmean(variance for _, variance, _ in estimates.values())
    variance_floor = max(league_variance * 0.16, (typical_score * 0.03) ** 2)
    if variance_floor == 0:
        raise ValueError("Historical scoring does not provide a usable league scoring scale.")
    strengths = {}
    for team, (mean, variance, points) in estimates.items():
        reliability = len(points) / (len(points) + 3)
        strengths[team] = Strength(
            reliability * mean + (1 - reliability) * league_mean,
            sqrt(max(variance_floor, reliability * variance + (1 - reliability) * league_variance)),
            fmean(points), fmean(points[-4:]), len(points),
        )
    return strengths


def standing_key(standing):
    return (
        Fraction(2 * standing.wins + standing.ties, 2 * max(standing.games, 1)),
        standing.points_for,
    )


def _record_tenths(record, games):
    tenths = [value * 10 for value in record]
    units = [floor(value) for value in tenths]
    remainders = sorted(range(len(record)), key=lambda index: tenths[index] - units[index], reverse=True)
    for index in remainders[:games * 10 - sum(units)]:
        units[index] += 1
    return [value / 10 for value in units]


def rank_outcomes(distribution):
    top2 = 1.0 if len(distribution) <= 2 else min(1.0, sum(distribution[:2]))
    top6 = 1.0 if len(distribution) <= 6 else min(1.0, sum(distribution[:6]))
    return {
        "distribution": distribution,
        "rank": sum(rank * chance for rank, chance in enumerate(distribution, 1)),
        "top2": top2,
        "top6": top6,
        "third_to_sixth": top6 - top2,
        "outside_top6": 1 - top6,
        "top6_applicable": len(distribution) > 6,
    }


def final_outcomes(standings, own):
    keys = [standing_key(row) for row in standings.values()]
    own_key = standing_key(standings[own])
    better = sum(key > own_key for key in keys)
    equal = keys.count(own_key)
    distribution = [0.0] * len(keys)
    distribution[better:better + equal] = [1 / equal] * equal
    record = standings[own].record
    return {
        **rank_outcomes(distribution), "record": record, "current_record": record,
        "current_rank": better + 1, "games": [], "simulations": 0,
    }


def simulate(standings, strengths, games, rules, own, *, count=DEFAULT_SIMULATIONS, seed=None):
    """Return expected outcomes for one team using shared weekly scores for all teams."""
    if count < 1 or not games or own not in standings or strengths.keys() != standings.keys():
        raise ValueError("The simulation requires standings, scoring estimates and a remaining schedule.")
    teams = sorted(standings)
    own_index = teams.index(own)
    indexes = {team: index for index, team in enumerate(teams)}
    scale = 10 ** max(rules.precision, *(-row.points_for.as_tuple().exponent for row in standings.values()))
    scoring_scale = 10 ** rules.precision
    score_unit = scale // scoring_scale
    parameters = [(strengths[team].mean * scoring_scale, strengths[team].deviation * scoring_scale)
                  for team in teams]
    wins = [standings[team].wins for team in teams]
    ties = [standings[team].ties for team in teams]
    points = [int(standings[team].points_for * scale) for team in teams]
    contests = [standings[team].games for team in teams]
    by_week = {}
    own_games = []
    own_byes = []
    for game in games:
        matches = by_week.setdefault(game.week, [])
        if game.away is None:
            if game.home == own:
                own_byes.append({"week": game.week, "opponent": None, "probability": None})
            continue
        home, away = indexes[game.home], indexes[game.away]
        position = None
        if own_index in (home, away):
            position = len(own_games)
            own_games.append((game, game.away if home == own_index else game.home))
        contests[home] += 1
        contests[away] += 1
        matches.append((home, away, position))
    if rules.median:
        contests = [total + len(by_week) for total in contests]
    denominators = [max(total, 1) for total in contests]
    common = lcm(*denominators)
    factors = [common // total for total in denominators]
    indices = range(len(teams))
    score_week = Random(seed).gauss
    rank_counts = [0.0] * len(teams)
    matchup_wins = [0] * len(own_games)
    win_total = tie_total = 0
    for _ in range(count):
        w, t, pf = wins.copy(), ties.copy(), points.copy()
        win_positions = []
        for matches in by_week.values():
            scores = [round(score_week(mean, stdev)) for mean, stdev in parameters]
            for index, value in enumerate(scores):
                pf[index] += value * score_unit
            for home, away, position in matches:
                left, right = scores[home], scores[away]
                if left == right:
                    t[home] += 1
                    t[away] += 1
                else:
                    winner = home if left > right else away
                    w[winner] += 1
                    if position is not None and winner == own_index:
                        win_positions.append(position)
            if rules.median:
                ordered = sorted(scores)
                middle = ordered[(len(scores) - 1) // 2] + ordered[len(scores) // 2]
                for index, value in enumerate(scores):
                    w[index] += 2 * value > middle
                    t[index] += 2 * value == middle
        keys = [((2 * w[i] + t[i]) * factors[i], pf[i]) for i in indices]
        own_key = keys[own_index]
        better = sum(key > own_key for key in keys)
        equal = keys.count(own_key)
        for position in range(better, better + equal):
            rank_counts[position] += 1 / equal
        win_total += w[own_index]
        tie_total += t[own_index]
        for position in win_positions:
            matchup_wins[position] += 1
    total = contests[own_index]
    expected_record = [win_total / count, (total * count - win_total - tie_total) / count, tie_total / count]
    matchup_outcomes = [
        {"week": game.week, "opponent": opponent, "record": standings[opponent].record,
         "probability": outcome / count}
        for (game, opponent), outcome in zip(own_games, matchup_wins)
    ]
    return {
        **rank_outcomes([number / count for number in rank_counts]),
        "record": expected_record,
        "display_record": _record_tenths(expected_record, total),
        "games": sorted(matchup_outcomes + own_byes, key=lambda game: game["week"]),
        "simulations": count,
        "valid_simulations": count,
    }

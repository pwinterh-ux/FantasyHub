"""League-level scoring estimates and regular-season Monte Carlo projections."""
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import floor, lcm, sqrt
from random import Random
from statistics import fmean

MODEL_VERSION = "1"
DEFAULT_SIMULATIONS = 10_000
MIN_HISTORY = 4
HALF_LIFE = 4


@dataclass(frozen=True)
class Rules:
    start_week: int
    last_week: int
    spots: int
    precision: int = 2
    median: bool = False
    byes: int | None = None
    points_against: bool = True
    division_winners: bool = False
    coin_toss: bool = False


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


def standing_key(standing, rules):
    return (
        Fraction(2 * standing.wins + standing.ties, 2 * max(standing.games, 1)),
        standing.points_for,
        standing.points_against if rules.points_against else 0,
    )


def _record_tenths(record, games):
    tenths = [value * 10 for value in record]
    units = [floor(value) for value in tenths]
    remainders = sorted(range(len(record)), key=lambda index: tenths[index] - units[index], reverse=True)
    for index in remainders[:games * 10 - sum(units)]:
        units[index] += 1
    return [value / 10 for value in units]


def _division_seeds(order, keys, divisions, own_index):
    winners = {}
    for index in order:
        division = divisions[index]
        leader = winners.setdefault(division, index)
        if leader != index and keys[leader] == keys[index]:
            return None
    division_winners = set(winners.values())
    ordered = [i for i in order if i in division_winners] + [i for i in order if i not in division_winners]
    own_is_winner = own_index in division_winners
    tied = [position for position, index in enumerate(ordered)
            if keys[index] == keys[own_index] and (index in division_winners) == own_is_winner]
    return tied[0], len(tied)


def simulate(standings, strengths, games, rules, own, *, count=DEFAULT_SIMULATIONS, seed=None):
    """Return expected outcomes for one team using shared weekly scores for all teams."""
    if count < 1 or not games or own not in standings or strengths.keys() != standings.keys():
        raise ValueError("The simulation requires standings, scoring estimates and a remaining schedule.")
    teams = sorted(standings)
    own_index = teams.index(own)
    indexes = {team: index for index, team in enumerate(teams)}
    scale = 10 ** rules.precision
    parameters = [(strengths[team].mean * scale, strengths[team].deviation * scale) for team in teams]
    wins = [standings[team].wins for team in teams]
    ties = [standings[team].ties for team in teams]
    points = [int(standings[team].points_for * scale) for team in teams]
    against = [int(standings[team].points_against * scale) for team in teams]
    contests = [standings[team].games for team in teams]
    divisions = [standings[team].division for team in teams]
    by_week = {}
    own_games = []
    for game in games:
        matches = by_week.setdefault(game.week, [])
        if game.away is None:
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
    seed_counts = [0.0] * (rules.spots + 1)
    matchup_wins = [0] * len(own_games)
    win_total = tie_total = rank_total = valid = 0
    for _ in range(count):
        w, t, pf, pa = wins.copy(), ties.copy(), points.copy(), against.copy()
        win_positions = []
        for matches in by_week.values():
            scores = [round(score_week(mean, stdev)) for mean, stdev in parameters]
            for index, value in enumerate(scores):
                pf[index] += value
            for home, away, position in matches:
                left, right = scores[home], scores[away]
                pa[home] += right
                pa[away] += left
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
        keys = [((2 * w[i] + t[i]) * factors[i], pf[i], pa[i] if rules.points_against else 0) for i in indices]
        own_key = keys[own_index]
        better = sum(key > own_key for key in keys)
        equal = keys.count(own_key)
        if rules.division_winners:
            order = sorted(indices, key=keys.__getitem__, reverse=True)
            seed_range = _division_seeds(order, keys, divisions, own_index)
            if seed_range is None:
                continue
            better_seed, equal_seeds = seed_range
        else:
            better_seed, equal_seeds = better, equal
        if equal > 1 and not rules.coin_toss:
            continue
        first_seed = better_seed + 1
        last_seed = min(better_seed + equal_seeds, rules.spots)
        share = 1 / equal_seeds
        for place in range(first_seed, last_seed + 1):
            seed_counts[place] += share
        seed_counts[0] += 1 - max(0, last_seed - first_seed + 1) * share
        valid += 1
        rank_total += better + (equal + 1) / 2
        win_total += w[own_index]
        tie_total += t[own_index]
        for position in win_positions:
            matchup_wins[position] += 1
    if not valid or valid < count * 0.99:
        raise ValueError("Too many simulations ended in unresolved standings or division ties.")
    distribution = [number / valid for number in seed_counts]
    likely_seed = max(range(1, rules.spots + 1), key=distribution.__getitem__)
    total = contests[own_index]
    expected_record = [win_total / valid, (total * valid - win_total - tie_total) / valid, tie_total / valid]
    return {
        "probability": min(1.0, max(0.0, 1 - distribution[0])),
        "seed": likely_seed if distribution[likely_seed] else None,
        "distribution": distribution,
        "record": expected_record,
        "display_record": _record_tenths(expected_record, total),
        "rank": rank_total / valid,
        "bye_probability": sum(distribution[1:rules.byes + 1]) if rules.byes is not None else None,
        "games": [
            {"week": game.week, "opponent": opponent, "record": standings[opponent].record,
             "probability": outcome / valid}
            for (game, opponent), outcome in zip(own_games, matchup_wins)
        ],
        "simulations": count,
        "valid_simulations": valid,
    }

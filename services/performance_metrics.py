"""Calculate records and analytics from finalized league snapshots."""
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal

from services.performance_results import COMPLETE, OPPOSITE, PENDING, compare

HALF = Decimal("0.5")


@dataclass(frozen=True)
class Record:
    wins: int = 0
    losses: int = 0
    ties: int = 0

    @classmethod
    def from_results(cls, results):
        counts = Counter(results)
        return cls(counts["W"], counts["L"], counts["T"])

    @property
    def games(self):
        return self.wins + self.losses + self.ties

    @property
    def credits(self):
        return self.wins + HALF * self.ties

    @property
    def rate(self):
        return self.credits / self.games if self.games else None

    @property
    def label(self):
        return f"{self.wins}-{self.losses}-{self.ties}" if self.ties else f"{self.wins}-{self.losses}"

    def __add__(self, other):
        return Record(self.wins + other.wins, self.losses + other.losses, self.ties + other.ties)


def strategy_result(strategy, result):
    if strategy == "contending":
        return result
    if strategy == "tanking":
        return OPPOSITE[result]
    return None


@dataclass
class Metrics:
    actual: Record = field(default_factory=Record)
    strategic: Record = field(default_factory=Record)
    contender: Record = field(default_factory=Record)
    tanking: Record = field(default_factory=Record)
    all_play: Record = field(default_factory=Record)
    eligible: Record = field(default_factory=Record)
    strategic_eligible: Record = field(default_factory=Record)
    expected: Decimal = Decimal(0)
    strategic_expected: Decimal = Decimal(0)

    def add(self, other):
        self.actual += other.actual
        self.strategic += other.strategic
        self.contender += other.contender
        self.tanking += other.tanking
        self.all_play += other.all_play
        self.eligible += other.eligible
        self.strategic_eligible += other.strategic_eligible
        self.expected += other.expected
        self.strategic_expected += other.strategic_expected

    @property
    def luck(self):
        return self.eligible.credits - self.expected if self.eligible.games else None

    @property
    def strategy_luck(self):
        return (self.strategic_eligible.credits - self.strategic_expected
                if self.strategic_eligible.games else None)


@dataclass
class Cell:
    status: str = PENDING
    note: str | None = None
    league_size: int = 0
    team_points: Decimal | None = None
    rank: int | None = None
    details: list[dict] = field(default_factory=list)
    totals: Metrics = field(default_factory=Metrics)


def build_cell(league, strategy, week_state, scores, results):
    if not league.team_id:
        return Cell("unavailable", "Unable to identify your team. Reconnect the league and refresh its teams.")
    if week_state is None:
        return Cell()
    own = scores.get(league.team_id)
    cell = Cell(week_state.status, week_state.note, week_state.league_size, own)
    if not week_state.scores_complete and cell.note is None:
        cell.note = "Full league scoring coverage is unavailable."
    metrics = cell.totals
    metrics.actual = Record.from_results(result.result for result in results)
    metrics.strategic = Record.from_results(strategy_result(strategy, result.result) for result in results)
    if strategy == "contending":
        metrics.contender = metrics.strategic
    elif strategy == "tanking":
        metrics.tanking = metrics.strategic
    if own is not None and week_state.scores_complete:
        metrics.all_play = Record.from_results(compare(own, points) for team, points in scores.items()
                                              if team != league.team_id)
        cell.rank = metrics.all_play.losses + 1
    chance = metrics.all_play.rate
    for result in results:
        opponent = result.opponent_team_id
        opposing = scores.get(opponent)
        kind = result.matchup_type
        actual = result.result
        strategic = strategy_result(strategy, actual)
        margin = own - opposing if own is not None and opposing is not None else None
        cell.details.append({"kind": kind, "actual": actual, "strategic": strategic, "margin": margin,
                             "opponent": league.names.get(opponent) or opponent, "opposing_points": opposing})
        if (kind == "h2h" and chance is not None and opposing is not None
                and compare(own, opposing) == actual):
            metrics.eligible += Record.from_results([actual])
            metrics.expected += chance
            if strategic is not None:
                metrics.strategic_eligible += Record.from_results([strategic])
                metrics.strategic_expected += chance if strategy == "contending" else 1 - chance
    return cell


def summarize(rows, weeks):
    metrics = Metrics()
    weekly = []
    for number in weeks:
        totals = Metrics()
        ready = strategy_ready = configured = 0
        for row in rows:
            cell = row["cells"][number]
            totals.add(cell.totals)
            complete = cell.status in COMPLETE
            ready += complete
            if row["strategy"] != "neutral":
                configured += 1
                strategy_ready += complete
        real = ready == len(rows)
        strategic = configured > 0 and strategy_ready == configured
        perfect = strategic and totals.strategic.games > 0 and totals.strategic.games == totals.strategic.wins
        weekly.append({"week": number, "totals": totals, "ready": ready, "strategy_ready": strategy_ready,
                       "configured": configured, "complete": real, "strategic_complete": strategic,
                       "perfect": perfect})
        metrics.add(totals)
    return metrics, weekly


def best_week(weekly, metric, coverage_field):
    eligible = [row for row in weekly if row[coverage_field] and getattr(row["totals"], metric).rate is not None]
    return max(eligible, key=lambda row: getattr(row["totals"], metric).rate, default=None)

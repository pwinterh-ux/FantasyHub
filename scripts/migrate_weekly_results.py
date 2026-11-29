"""Create the Performance tables in the database configured for this checkout."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app, db
from models import (
    LeaguePerformancePreference, PerformanceSeason, PerformanceWeek,
    WeeklyMatchupResult, WeeklyTeamScore,
)

TABLES = [model.__table__ for model in (
    LeaguePerformancePreference, PerformanceSeason, PerformanceWeek,
    WeeklyTeamScore, WeeklyMatchupResult,
)]


def migrate():
    db.metadata.create_all(bind=db.engine, tables=TABLES, checkfirst=True)


if __name__ == "__main__":
    with create_app().app_context():
        migrate()
        print("Performance tables are ready.")

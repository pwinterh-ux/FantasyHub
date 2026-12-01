"""Report saved projection coverage without contacting providers or writing data."""
import argparse
import csv
import sys

from app import create_app, db
from models import User
from services.performance_sync import connections, current_season
from services.playoff_sync import cached_projections


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--username", required=True)
    parser.add_argument("--season", type=int, default=current_season())
    parser.add_argument("--database", required=True, help="Exact staging database name")
    args = parser.parse_args()
    with create_app().app_context():
        if db.engine.url.database != args.database:
            parser.error("The configured database does not match --database.")
        user = User.query.filter_by(username=args.username).one_or_none()
        if not user:
            parser.error("Username not found.")
        leagues = connections(user, args.season)
        projections = cached_projections(leagues, args.season) if leagues else {}
        writer = csv.writer(sys.stdout, delimiter="\t")
        writer.writerow(("League", "Platform", "Status", "Reason"))
        coverage = 0
        for league in leagues:
            entry = projections.get(f"{league.platform}-{league.id}", {})
            status = entry.get("status", "pending")
            reason = entry.get("message")
            if not league.team_id:
                status, reason = "standings_unavailable", "The connected team could not be identified."
            elif entry.get("stale"):
                status, reason = "stale", reason or "Refresh projections to use the latest inputs."
            elif entry.get("result"):
                coverage += 1
            writer.writerow((league.name, league.platform, status, reason or (
                "Refresh to check this league." if status == "pending" else ""
            )))
        writer.writerow(("Coverage", "", f"{coverage}/{len(leagues)}", ""))


if __name__ == "__main__":
    main()

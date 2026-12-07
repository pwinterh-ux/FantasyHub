"""Create or remove only Perkfolio tables in the configured database."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app, db
from perkfolio.models import TABLES
from perkfolio.services.reward_engine import seed_catalog


def migrate():
    db.metadata.create_all(bind=db.engine, tables=TABLES, checkfirst=True)
    seed_catalog()
    db.session.commit()


def downgrade():
    db.metadata.drop_all(bind=db.engine, tables=TABLES, checkfirst=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="Exact configured database name or SQLite file path")
    parser.add_argument("--downgrade", action="store_true", help="Drop Perkfolio tables and their data")
    args = parser.parse_args()
    with create_app().app_context():
        if db.engine.url.database != args.database:
            parser.error("Configured database does not match --database")
        if args.downgrade:
            downgrade()
            print("Perkfolio tables removed.")
        else:
            migrate()
            print("Perkfolio tables and catalog are ready.")

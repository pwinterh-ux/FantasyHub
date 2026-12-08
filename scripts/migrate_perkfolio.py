"""Create Perkfolio tables if needed and synchronize the catalog."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import inspect, select

from app import create_app, db
from perkfolio.catalog import sync_catalog
from perkfolio.models import CardProduct, EarningRule, ProductVersion, RewardProgram, TABLES

CATALOG_TABLES = {model.__table__ for model in (CardProduct, EarningRule, ProductVersion, RewardProgram)}


def migrate():
    db.metadata.create_all(bind=db.engine, tables=TABLES, checkfirst=True)
    sync_catalog()
    db.session.commit()


def downgrade():
    """Remove an unused installation. Phase 1.2 itself needs no database downgrade."""
    present = set(inspect(db.engine).get_table_names())
    if any(
        db.session.execute(select(1).select_from(table).limit(1)).first()
        for table in TABLES if table not in CATALOG_TABLES and table.name in present
    ):
        raise ValueError("Perkfolio contains household or ledger data. Roll back the application and retain the tables.")
    db.session.rollback()
    db.metadata.drop_all(bind=db.engine, tables=TABLES, checkfirst=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="Exact configured database name or SQLite file path")
    parser.add_argument("--downgrade", action="store_true", help="Remove Perkfolio tables from an unused installation")
    args = parser.parse_args()
    with create_app().app_context():
        if db.engine.url.database != args.database:
            parser.error("Configured database does not match --database")
        if args.downgrade:
            try:
                downgrade()
            except ValueError as error:
                parser.error(str(error))
            print("Perkfolio tables removed.")
        else:
            migrate()
            print("Perkfolio tables and catalog are ready.")

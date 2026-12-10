"""Relax only constraints on issuer fields that Connect can legitimately omit."""
import re

from sqlalchemy import inspect
from sqlalchemy.schema import CreateColumn

from perkfolio.models import CardTransaction, RewardMatch

OPTIONAL = {
    CardTransaction.__table__: ("post_date", "cycle_close", "source_type"),
    RewardMatch.__table__: ("post_date_difference",),
}


def migrate_optional_fields(engine):
    inspector = inspect(engine)
    changes = {}
    for table, fields in OPTIONAL.items():
        required = {c["name"] for c in inspector.get_columns(table.name) if not c["nullable"]}
        if names := required.intersection(fields):
            changes[table] = sorted(names)
    if not changes:
        return
    if engine.dialect.name == "mysql":
        with engine.begin() as connection:
            for table, names in changes.items():
                clauses = [f"MODIFY COLUMN {CreateColumn(table.c[name]).compile(dialect=engine.dialect)} NULL"
                           for name in names]
                connection.exec_driver_sql(f"ALTER TABLE {table.name} " + ", ".join(clauses))
        return
    if engine.dialect.name != "sqlite":
        raise ValueError("Perkfolio migrations support MySQL and SQLite.")
    # SQLite's table rebuild procedure. Disable FK enforcement only on this
    # connection, outside the transaction, so DROP cannot cascade to children.
    with engine.connect() as connection:
        fk = connection.exec_driver_sql("PRAGMA foreign_keys").scalar()
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()
        try:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            for table, names in changes.items():
                name = table.name
                ddl = connection.exec_driver_sql(
                    "SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (name,)).scalar_one()
                objects = connection.exec_driver_sql(
                    "SELECT sql FROM sqlite_schema WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL",
                    (name,)).scalars().all()
                ddl = ddl.replace(name, f"{name}_nullable", 1)
                for field in names:
                    ddl, count = re.subn(rf'(?im)^(\s*"?{field}"?\s+[^,\n]*?)\s+NOT NULL\b', r'\1', ddl)
                    if count != 1:
                        raise ValueError(f"Unexpected SQLite column definition for {name}.{field}")
                connection.exec_driver_sql(ddl)
                connection.exec_driver_sql(f"INSERT INTO {name}_nullable SELECT * FROM {name}")
                connection.exec_driver_sql(f"DROP TABLE {name}")
                connection.exec_driver_sql(f"ALTER TABLE {name}_nullable RENAME TO {name}")
                for sql in objects:
                    connection.exec_driver_sql(sql)
            if connection.exec_driver_sql("PRAGMA foreign_key_check").first():
                raise ValueError("SQLite foreign-key verification failed.")
            connection.commit()
        finally:
            connection.rollback()
            connection.exec_driver_sql(f"PRAGMA foreign_keys={int(fk)}")

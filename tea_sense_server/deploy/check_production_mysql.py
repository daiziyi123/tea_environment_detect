"""Inspect the production database or explicitly apply safe additive schema changes."""
import argparse
import json
import re

from sqlalchemy import ForeignKeyConstraint, UniqueConstraint, inspect, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.schema import CreateColumn

from app.config import Settings
from app.database import mysql_version, open_engine
from app.db_schema import build_tables


PRODUCTION_TARGET = ("rm-wz90qf13ikffflj3lxo.mysql.rds.aliyuncs.com", 3306,
                     "ec_tea_sensor", "a506_ecTeaSensor_db")
ADDITIVE_COLUMNS = {
    ("devices", "status"), ("gps_records", "gsmloc"), ("gps_records", "gsminfo"), ("gps_records", "raw_payload"),
}
ADDITIVE_INDEXES = {"ix_records_device_observed"}


def type_signature(data_type, dialect):
    sql = data_type.compile(dialect=dialect).lower().split(" collate ", 1)[0]
    return re.sub(r"\b(integer|int|bigint|smallint)\(\d+\)", r"\1", sql).replace("integer", "int")


def compare_schema(conn, tables):
    schema = inspect(conn)
    present = set(schema.get_table_names())
    inventory = {}
    missing_tables, add_columns, add_indexes, incompatible = [], [], [], []
    for table in tables.metadata.sorted_tables:
        label = table.name
        if label not in present:
            missing_tables.append(label)
            continue
        columns = {column["name"]: column for column in schema.get_columns(label)}
        primary_key = tuple(schema.get_pk_constraint(label).get("constrained_columns") or ())
        reflected_indexes = schema.get_indexes(label)
        index_names = {index["name"] for index in reflected_indexes}
        indexes = {(tuple(index["column_names"]), bool(index["unique"])) for index in reflected_indexes
                   if not index.get("dialect_options", {}).get("mysql_length")}
        unique = {tuple(item["column_names"]) for item in schema.get_unique_constraints(label)}
        if primary_key:
            unique.add(primary_key)
        unique.update(fields for fields, is_unique in indexes if is_unique)
        foreign_keys = {
            (tuple(item["constrained_columns"]), item["referred_table"], tuple(item["referred_columns"]))
            for item in schema.get_foreign_keys(label)
        }
        options = schema.get_table_options(label)
        engine = options.get("mysql_engine", "")
        collation = options.get("mysql_collate", "")
        charset = options.get("mysql_default charset", options.get("mysql_charset", ""))
        if engine.upper() != "INNODB" or collation.lower() != "utf8mb4_bin":
            incompatible.append(f"{label}: expected InnoDB and utf8mb4_bin")
        if primary_key != tuple(table.primary_key.columns.keys()):
            incompatible.append(f"{label}: primary key mismatch")
        for column in table.columns:
            actual = columns.get(column.name)
            if actual is None:
                if (label, column.name) in ADDITIVE_COLUMNS and column.nullable:
                    add_columns.append((label, column.name))
                else:
                    incompatible.append(f"{label}.{column.name}: missing required column")
                continue
            if (type_signature(actual["type"], conn.dialect) != type_signature(column.type, conn.dialect)
                    or bool(actual["nullable"]) != bool(column.nullable)):
                incompatible.append(f"{label}.{column.name}: type or nullability mismatch")
            column_collation = getattr(actual["type"], "collation", None)
            if column_collation and column_collation.lower() != "utf8mb4_bin":
                incompatible.append(f"{label}.{column.name}: collation mismatch")
        # Extra nullable/defaulted columns are compatible with application INSERTs.
        for name in columns.keys() - table.c.keys():
            actual = columns[name]
            if not (actual["nullable"] or actual["default"] is not None
                    or actual.get("autoincrement") or actual.get("computed")):
                incompatible.append(f"{label}.{name}: extra required column")
        expected_unique = {tuple(table.primary_key.columns.keys())}
        expected_unique.update(tuple(index.columns.keys()) for index in table.indexes if index.unique)
        for constraint in table.constraints:
            expected = tuple(constraint.columns.keys())
            if isinstance(constraint, UniqueConstraint):
                expected_unique.add(expected)
                if expected not in unique:
                    incompatible.append(f"{label}: required unique key ({', '.join(expected)})")
            if isinstance(constraint, ForeignKeyConstraint):
                target = (expected, constraint.referred_table.name, tuple(c.column.name for c in constraint.elements))
                if target not in foreign_keys:
                    incompatible.append(f"{label}: required foreign key ({', '.join(expected)})")
        for fields in sorted(unique - expected_unique):
            incompatible.append(f"{label}: additional unique key ({', '.join(fields)})")
        for index in table.indexes:
            fields = tuple(index.columns.keys())
            if (fields in unique if index.unique else any(fields == members for members, _ in indexes)):
                continue
            if index.name in ADDITIVE_INDEXES and index.name not in index_names:
                add_indexes.append((label, index.name))
            else:
                incompatible.append(f"{label}: required index {index.name}")
        inventory[label] = {
            "engine": engine, "charset": charset, "collation": collation,
            "columns": {name: type_signature(column["type"], conn.dialect) for name, column in columns.items()},
            "primary_key": primary_key, "unique_keys": sorted(unique), "indexes": sorted(indexes),
        }
    return {"tables": inventory, "other_tables": len(present - set(tables.metadata.tables)),
            "missing_tables": missing_tables, "additive_columns": add_columns,
            "additive_indexes": add_indexes, "incompatible": incompatible}


def apply_additive(engine, tables, report):
    if report["incompatible"]:
        raise ValueError("incompatible schema")
    with engine.begin() as conn:
        for label, name in report["additive_columns"]:
            table = tables.metadata.tables[label]
            column = str(CreateColumn(table.c[name]).compile(dialect=conn.dialect))
            target = conn.dialect.identifier_preparer.format_table(table)
            # All DDL identifiers originate in the checked application metadata.
            conn.exec_driver_sql(f"ALTER TABLE {target} ADD COLUMN {column}")
        tables.metadata.create_all(conn, tables=[table for table in tables.metadata.sorted_tables
                                                 if table.name in report["missing_tables"]], checkfirst=True)
        for label, name in report["additive_indexes"]:
            index = next(item for item in tables.metadata.tables[label].indexes if item.name == name)
            index.create(conn, checkfirst=True)


def summarize_grants(conn, database):
    permissions = set()
    for statement, in conn.exec_driver_sql("SHOW GRANTS FOR CURRENT_USER"):
        match = re.match(r"GRANT ([A-Z ,]+) ON (\S+) TO ", statement)
        if match and match.group(2).replace("`", "").replace("\\_", "_") in ("*.*", f"{database}.*"):
            permissions.update(privilege.strip() for privilege in match.group(1).split(","))
    return sorted(permissions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-additive", action="store_true")
    args = parser.parse_args()
    try:
        settings = Settings.from_env(load_file=False)
        target = (settings.mysql_host, settings.mysql_port, settings.mysql_database, settings.mysql_username)
        if settings.app_env != "production" or settings.db_backend != "mysql" or target != PRODUCTION_TARGET:
            parser.error("Expected the confirmed production ECS/RDS environment")
        engine = open_engine(settings)
        try:
            version = mysql_version(engine)
            tables = build_tables("mysql")
            with engine.connect() as conn:
                session = dict(conn.exec_driver_sql(
                    "SELECT DATABASE() AS db, UTC_TIMESTAMP(3) AS utc, NOW(3) AS session_time, "
                    "@@session.time_zone AS time_zone, @@character_set_database AS db_charset, "
                    "@@character_set_connection AS connection_charset").mappings().one())
                if session["db"] != settings.mysql_database or session["db_charset"] != "utf8mb4":
                    parser.error("Unexpected selected database or database charset")
                cipher = conn.exec_driver_sql("SHOW SESSION STATUS LIKE 'Ssl_cipher'").one()[1]
                report = compare_schema(conn, tables)
                grants = summarize_grants(conn, settings.mysql_database)
            print(json.dumps({"version": version, "session": session, "tls_cipher": cipher,
                              "tls_identity_verified": bool(settings.mysql_ssl_ca),
                              "direct_database_or_global_grants": grants, "schema": report}, default=str))
            if args.apply_additive:
                apply_additive(engine, tables, report)
                with engine.connect() as conn:
                    report = compare_schema(conn, tables)
            if any(report[key] for key in ("missing_tables", "additive_columns", "additive_indexes", "incompatible")):
                return 2
            with engine.connect() as conn:
                for table in tables.metadata.sorted_tables:
                    conn.execute(select(table).limit(0))
            print("Schema and application SELECT verified. Confirm write privileges and ACK using production device traffic.")
            return 0
        finally:
            engine.dispose()
    except DBAPIError as error:
        code = getattr(error.orig, "args", ())
        errno = code[0] if code and type(code[0]) is int else "unknown"
        parser.exit(1, f"MySQL check failed (driver error {errno})\n")
    except (ValueError, RuntimeError, OSError) as error:
        parser.exit(1, f"Production check failed ({type(error).__name__})\n")


if __name__ == "__main__":
    raise SystemExit(main())

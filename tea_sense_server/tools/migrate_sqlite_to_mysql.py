"""Audit a SQLite snapshot, then optionally import it into the explicitly configured MySQL DB."""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import time

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.exc import OperationalError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings
from app.database import mysql_version, open_engine, verify_schema, write_transaction
from app.db_schema import UtcTime, build_tables
from tools.backup_database import backup_database

# Copy parent tables first, keeping original primary keys and source references.
TABLE_MAP = {"devices": "devices", "device_runs": "runs", "readings": "batches",
             "measurements": "records", "locations": "gps", "location_receipts": "receipts"}
TIMES = {"received_at", "observed_at", "collected_at", "fix_time_utc", "received_at_utc",
         "last_received_at_utc", "last_seen_at", "created_at", "updated_at"}
MIGRATION_RETRY_ERRORS = {1205, 1213, 2006, 2013, 2055}


@contextmanager
def snapshot(path):
    path = path.resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


def normalize_date(value):
    if value in ("", None):
        return None
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise ValueError("SQLite timestamp is missing its UTC offset")
    return date.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def inspect_snapshot(db):
    integrity = [row[0] for row in db.execute("PRAGMA integrity_check")]
    if integrity != ["ok"] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Source SQLite integrity check failed")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
    if version < 4 or not (set(TABLE_MAP) - {"devices"}) <= names:
        raise ValueError("Source requires the Tea Sense SQLite schema 4; prepare an updated copy first")
    report = {"schema_version": version, "tables": {}}
    for name in sorted(names):
        # Identifiers here are discovered only in the read-only SQLite snapshot.
        quoted = '"' + name.replace('"', '""') + '"'
        info = db.execute(f"PRAGMA table_info({quoted})").fetchall()
        indexes = [row[1] for row in db.execute(f"PRAGMA index_list({quoted})") if row[2]]
        nulls = dict.fromkeys((column[1] for column in info), 0)
        earliest, latest = {}, {}
        storage_types = {column[1]: set() for column in info}
        count = 0
        for row in db.execute(f"SELECT * FROM {quoted}"):
            count += 1
            for key in row.keys():
                value = row[key]
                storage_types[key].add(type(value).__name__)
                if value is None:
                    nulls[key] += 1
                if name in TABLE_MAP and key in TIMES:
                    time_at = normalize_date(value)
                    if time_at is not None:
                        earliest[key] = min(earliest.get(key, time_at), time_at)
                        latest[key] = max(latest.get(key, time_at), time_at)
                if name == "readings" and key in ("payload", "raw_payload") and value is not None:
                    json.loads(value)
            if name == "readings" and "raw_payload" in row.keys() and row["raw_payload"] is not None:
                digest = hashlib.sha256(row["raw_payload"].encode("utf-8")).hexdigest()
                if digest != row["payload_hash"]:
                    raise ValueError("Source Telemetry V1.0 payload hash mismatch")
        report["tables"][name] = dict(count=count, columns={col[1]: col[2] for col in info},
                                     primary_key=[col[1] for col in info if col[5]], unique_indexes=indexes,
                                     types={key: sorted(types) for key, types in storage_types.items()},
                                     nulls=nulls, earliest=earliest, latest=latest)
    for sql in (
        "SELECT 1 FROM measurements m LEFT JOIN readings b ON m.reading_id=b.id WHERE b.id IS NULL LIMIT 1",
        "SELECT 1 FROM measurements m LEFT JOIN device_runs r ON m.run_id=r.id WHERE r.id IS NULL LIMIT 1",
        "SELECT 1 FROM readings b LEFT JOIN device_runs r ON b.run_id=r.id WHERE b.run_id IS NOT NULL AND r.id IS NULL LIMIT 1",
    ):
        if db.execute(sql).fetchone():
            raise ValueError("Source history references a missing batch or run")
    report["devices"] = len(source_devices(db, names))
    return report


def source_devices(db, names):
    existing = {}
    if "devices" in names:
        existing = {row["device_id"]: dict(row) for row in db.execute("SELECT * FROM devices")}
    by_device = defaultdict(list)
    for table, column in (("readings", "received_at"), ("locations", "received_at_utc"),
                          ("location_receipts", "last_received_at_utc")):
        for device_id, minimum, maximum in db.execute(
                f"SELECT device_id,MIN({column}),MAX({column}) FROM {table} GROUP BY device_id"):
            by_device[device_id].append((normalize_date(minimum), normalize_date(maximum), table))
    for device_id, stamps in by_device.items():
        if device_id not in existing:
            seen = max((last for _, last, table in stamps if table == "readings"), default=None)
            existing[device_id] = dict(device_id=device_id, created_at=min(first for first, _, _ in stamps),
                                       updated_at=max(last for _, last, _ in stamps), last_seen_at=seen)
    return existing


def source_rows(db, name, key, after, names):
    if name == "devices":
        devices = source_devices(db, names)
        yield from (devices[key] for key in sorted(devices) if after is None or key > after)
    else:
        conditions, args = (f"WHERE {key} > ?", (after,)) if after is not None else ("", ())
        for row in db.execute(f"SELECT * FROM {name} {conditions} ORDER BY {key}", args):
            yield dict(row)


def normalized(source, table):
    return {col.name: normalize_date(source.get(col.name)) if isinstance(col.type, UtcTime)
            else source.get(col.name) for col in table.columns}


def chunks(iterator, size):
    batch = []
    for item in iterator:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch


def retry(operation):
    for attempt in range(3):
        try:
            return operation()
        except OperationalError as error:
            code = getattr(error.orig, "args", (None,))[0]
            if attempt == 2 or not (error.connection_invalidated or code in MIGRATION_RETRY_ERRORS):
                raise
            time.sleep(0.4 * (2 ** attempt))


def compare_chunk(conn, table, key, source, allow_missing):
    target = {row[key]: dict(row) for row in conn.execute(
        select(table).where(table.c[key].in_([item[key] for item in source]))).mappings()}
    missing = []
    for item in source:
        prior = target.get(item[key])
        if prior is None and allow_missing:
            missing.append(item)
        elif prior != item:
            raise ValueError(f"Verification conflict in {table.name} at existing source key")
    return missing


def import_snapshot(db, engine, source_id, batch_size=500, verify_only=False, progress=print):
    t = build_tables("mysql" if engine.dialect.name == "mysql" else "sqlite")
    verify_schema(engine, t)
    names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    reports = {}
    for source_name, target_name in TABLE_MAP.items():
        target = getattr(t, target_name)
        key = next(iter(target.primary_key.columns)).name
        ledger = t.migrations
        where = (ledger.c.source_id == source_id, ledger.c.table_name == source_name)
        if not verify_only:
            with engine.connect() as conn:
                previous = conn.execute(select(ledger).where(*where)).mappings().first()
            done = previous["rows_copied"] if previous else 0
            after = previous["last_key"] if previous else None
            if key == "id" and after is not None:
                after = int(after)
            if not previous or not previous["finished"]:
                for source in chunks(source_rows(db, source_name, key, after, names), batch_size):
                    batch = [normalized(item, target) for item in source]
                    done += len(batch)

                    def copy_chunk():
                        with write_transaction(engine) as conn:
                            missing = compare_chunk(conn, target, key, batch, allow_missing=True)
                            if missing:
                                conn.execute(insert(target), missing)
                            values = dict(last_key=str(batch[-1][key]), rows_copied=done, finished=0)
                            existing = conn.execute(select(ledger).where(*where)).first()
                            if existing:
                                conn.execute(update(ledger).where(*where).values(**values))
                            else:
                                conn.execute(insert(ledger).values(source_id=source_id, table_name=source_name, **values))

                    retry(copy_chunk)
                    if done % (batch_size * 10) == 0:
                        progress(f"{source_name}: {done} rows committed")

        digest = hashlib.sha256()
        checked = 0
        earliest, latest = {}, {}
        with engine.connect() as conn:
            target_count = conn.scalar(select(func.count()).select_from(target))
            for source in chunks(source_rows(db, source_name, key, None, names), batch_size):
                batch = [normalized(item, target) for item in source]
                compare_chunk(conn, target, key, batch, allow_missing=False)
                for item in batch:
                    digest.update(json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n")
                    for field in TIMES & item.keys():
                        if (value := item[field]) is not None:
                            earliest[field] = min(earliest.get(field, value), value)
                            latest[field] = max(latest.get(field, value), value)
                checked += len(batch)
        if not verify_only and checked:
            with write_transaction(engine) as conn:
                conn.execute(update(ledger).where(*where).values(finished=1))
        reports[source_name] = dict(target=target.name, source_count=checked, target_total=target_count,
                                    matched_count=checked, earliest=earliest, latest=latest, content_sha256=digest.hexdigest())
        progress(f"{source_name} -> {target.name}: {checked} rows verified")
    return reports


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--backup", type=Path, help="Exclusive snapshot destination; reuse it unchanged for resume")
    parser.add_argument("--batch-size", type=int, default=500, choices=range(1, 2001), metavar="1..2000")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Read-only audit, default")
    mode.add_argument("--execute", action="store_true")
    mode.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    try:
        if not (args.execute or args.verify_only):
            with snapshot(args.source) as db:
                print(json.dumps(inspect_snapshot(db), ensure_ascii=False, indent=2))
            return
        if not args.backup or args.backup.resolve() == args.source.resolve():
            parser.error("Provide a separate --backup path for execute/verify")
        settings = Settings.from_env(load_file=False)
        if settings.db_backend != "mysql":
            parser.error("Explicitly export DB_BACKEND=mysql and the target MYSQL_* variables")
        if args.execute and not args.backup.exists():
            with snapshot(args.source) as db:
                inspect_snapshot(db)
            backup_database(args.source, args.backup)
        identity = file_hash(args.backup)
        with snapshot(args.backup) as db:
            audit = inspect_snapshot(db)
            engine = open_engine(settings)
            try:
                version = mysql_version(engine)
                result = import_snapshot(db, engine, identity, args.batch_size, args.verify_only)
            finally:
                engine.dispose()
        print(json.dumps(dict(mysql_version=version, snapshot_sha256=identity, source_devices=audit["devices"],
                              tables=result), ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError, sqlite3.Error, SQLAlchemyError) as error:
        reason = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__
        parser.exit(1, f"Migration stopped: {reason}. The snapshot and committed progress remain available.\n")


if __name__ == "__main__":
    main()

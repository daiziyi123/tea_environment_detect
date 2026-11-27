"""Shared Core schema. Physical names on SQLite preserve existing local data."""
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import (BigInteger, Column, Float, ForeignKey, Index, Integer, MetaData, SmallInteger,
                        String, Table, Text, UniqueConstraint, false)
from sqlalchemy.dialects import mysql
from sqlalchemy.types import TypeDecorator


class UtcTime(TypeDecorator):
    """Python/API values are UTC ISO strings, MySQL stores naive UTC DATETIME(3)."""
    impl = String(35)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(mysql.DATETIME(fsp=3) if dialect.name == "mysql" else self.impl)

    def process_bind_param(self, value, dialect):
        if value is None or value == "":
            return value if dialect.name == "sqlite" else None
        if dialect.name == "sqlite" and isinstance(value, str):
            return value
        date = datetime.fromisoformat(value) if isinstance(value, str) else value
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        date = date.astimezone(timezone.utc)
        return date.replace(tzinfo=None, microsecond=date.microsecond // 1000 * 1000) if dialect.name == "mysql" else date.isoformat(timespec="milliseconds")

    def process_result_value(self, value, dialect):
        if isinstance(value, datetime):
            return value.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds")
        return value


ID = BigInteger().with_variant(Integer(), "sqlite")
UINT32 = BigInteger().with_variant(mysql.INTEGER(unsigned=True), "mysql")
DOUBLE = Float().with_variant(mysql.DOUBLE(asdecimal=False), "mysql")
LONGTEXT = Text().with_variant(mysql.LONGTEXT(), "mysql")
OPTIONS = dict(mysql_engine="InnoDB", mysql_charset="utf8mb4", mysql_collate="utf8mb4_bin")


@dataclass
class Tables:
    metadata: MetaData
    devices: Table
    batches: Table
    runs: Table
    records: Table
    gps: Table
    receipts: Table
    migrations: Table


def build_tables(backend):
    metadata = MetaData()
    batches_name, records_name, gps_name = (
        ("readings", "measurements", "locations") if backend == "sqlite"
        else ("telemetry_batches", "telemetry_records", "gps_records")
    )
    devices = Table(
        "devices", metadata,
        Column("device_id", String(64), primary_key=True),
        Column("device_name", String(128)),
        Column("imei", String(15)),
        Column("last_seen_at", UtcTime()),
        Column("status", String(16)),
        Column("created_at", UtcTime(), nullable=False),
        Column("updated_at", UtcTime(), nullable=False),
        **OPTIONS,
    )
    runs = Table(
        "device_runs", metadata,
        Column("id", ID, primary_key=True, autoincrement=True),
        Column("device_id", String(64), nullable=False),
        Column("boot_id", String(64)),
        Column("last_seq", UINT32, nullable=False),
        Column("last_tick", UINT32, nullable=False),
        Column("tick_unwrapped", BigInteger, nullable=False),
        Column("reason", String(40), nullable=False),
        **OPTIONS,
    )
    Index("ix_runs_device_boot", runs.c.device_id, runs.c.boot_id, runs.c.id)
    batches = Table(
        batches_name, metadata,
        Column("id", ID, primary_key=True, autoincrement=True),
        Column("received_at", UtcTime(), nullable=False),
        Column("device_id", String(64), nullable=False),
        Column("boot_id", String(64)),
        Column("seq", UINT32, nullable=False),
        Column("t_ms", UINT32, nullable=False),
        Column("channel", String(16), nullable=False),
        Column("adc_raw", Integer),
        Column("moisture_pct", DOUBLE),
        Column("status", String(40), nullable=False),
        Column("range", String(16), quote=True),
        Column("payload", LONGTEXT, nullable=False),
        Column("schema_version", Integer, nullable=False, server_default="1"),
        Column("run_id", ID),
        Column("batch_id", String(108)),
        Column("protocol_version", String(16)),
        Column("batch_status", String(16)),
        Column("time_valid", SmallInteger),
        Column("window_start_ts", BigInteger),
        Column("window_end_ts", BigInteger),
        Column("upload_ts", BigInteger),
        Column("window_start_uptime_ms", UINT32),
        Column("upload_uptime_ms", UINT32),
        Column("payload_hash", String(64)),
        Column("raw_payload", LONGTEXT),
        UniqueConstraint("device_id", "boot_id", "seq", name="uq_batch_legacy"),
        # Created below as an index so an existing SQLite file can acquire it.
        **OPTIONS,
    )
    # Legacy packets and V1.0 are in separate identity namespaces.
    Index("ux_batches_identity", batches.c.device_id, batches.c.batch_id, unique=True)
    Index("ix_batches_device_receipt", batches.c.device_id, batches.c.received_at, batches.c.id)
    Index("ix_batches_device_status", batches.c.device_id, batches.c.status, batches.c.id)
    records = Table(
        records_name, metadata,
        Column("id", ID, primary_key=True, autoincrement=True),
        Column("reading_id", ID, ForeignKey(f"{batches_name}.id"), nullable=False),
        Column("run_id", ID, ForeignKey("device_runs.id"), nullable=False),
        Column("device_id", String(64), nullable=False),
        Column("metric", String(40), nullable=False),
        Column("value", DOUBLE),
        Column("unit", String(24), nullable=False),
        Column("status", String(40), nullable=False),
        Column("range", String(16), quote=True),
        Column("sample_seq", UINT32, nullable=False),
        Column("sample_t_ms", UINT32, nullable=False),
        Column("age_ms", UINT32, nullable=False),
        Column("received_at", UtcTime(), nullable=False),
        Column("observed_at", UtcTime(), nullable=backend == "mysql"),
        Column("source_order", BigInteger, nullable=False),
        Column("identity", String(120), nullable=False, unique=True),
        Column("result_metadata", LONGTEXT),
        Column("sensor_type", String(24)),
        Column("metric_name", String(40)),
        Column("sample_count", Integer),
        Column("valid_count", Integer),
        Column("collected_at", UtcTime()),
        **OPTIONS,
    )
    Index("ix_records_device_collected", records.c.device_id, records.c.metric, records.c.collected_at, records.c.id)
    if backend == "mysql":
        Index("ix_records_device_observed", records.c.device_id, records.c.metric, records.c.observed_at, records.c.id)
    Index("ix_records_device_received", records.c.device_id, records.c.metric, records.c.received_at, records.c.id)
    Index("ix_records_run_order", records.c.run_id, records.c.metric, records.c.source_order, records.c.id)
    Index("ix_records_history", records.c.device_id, records.c.metric, records.c.id)
    gps = Table(
        gps_name, metadata,
        Column("id", ID, primary_key=True, autoincrement=True),
        Column("device_id", String(64), nullable=False),
        Column("imei", String(15)),
        Column("longitude", DOUBLE, nullable=False),
        Column("latitude", DOUBLE, nullable=False),
        Column("source", String(12), nullable=False),
        Column("coordinate_system", String(16), nullable=False),
        Column("fix_time_utc", UtcTime(), nullable=False),
        Column("received_at_utc", UtcTime(), nullable=False),
        Column("gps_quality", String(16)),
        Column("gsmloc", Text),
        Column("gsminfo", Text),
        Column("raw_payload", LONGTEXT),
        UniqueConstraint("device_id", "fix_time_utc", name="uq_gps_fix"),
        **OPTIONS,
    )
    receipts = Table(
        "location_receipts", metadata,
        Column("device_id", String(64), primary_key=True),
        Column("last_received_at_utc", UtcTime(), nullable=False),
        Column("last_report_status", String(40), nullable=False),
        *(Column(name, BigInteger, nullable=False, server_default="0") for name in (
            "received_count", "rejected_count", "duplicate_count", "out_of_order_count")),
        **OPTIONS,
    )
    migrations = Table(
        "migration_progress", metadata,
        Column("source_id", String(64), primary_key=True),
        Column("table_name", String(40), primary_key=True),
        Column("last_key", String(128), nullable=False),
        Column("rows_copied", BigInteger, nullable=False),
        Column("finished", SmallInteger, nullable=False, server_default=false()),
        **OPTIONS,
    )
    return Tables(metadata, devices, batches, runs, records, gps, receipts, migrations)

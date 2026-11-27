"""Application storage facade for shared Core repositories."""
from contextlib import contextmanager
import csv
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
from pathlib import Path
import sqlite3

from sqlalchemy import func, select

from .database import initialize_sqlite, mysql_version, open_engine, sqlite_engine, verify_schema, write_transaction
from .db_schema import build_tables
from .protocol import BATCH_PERIODS, BATCH_WINDOW_MS, METRICS, Reading, ReadingBatch, ReadingV2, WINDOW_PUBLIC_FIELDS, no_data_result
from .repositories import BatchRepository, DeviceRepository, GpsRepository, TelemetryRepository, rows, utc_now
from .telemetry_v1 import TelemetryV1, VERSION

V1_STORAGE_VERSION = 4
BATCH_SCHEMAS = (3, VERSION)


class Store:
    def __init__(self, path: Path, settings=None):
        self.path = path
        self.backend = settings.db_backend if settings else "sqlite"
        self.engine = open_engine(settings) if settings else sqlite_engine(path)
        self.tables = build_tables(self.backend)
        t = self.tables
        self.devices = DeviceRepository(t.devices)
        self.batches = BatchRepository(t.batches)
        self.telemetry = TelemetryRepository(t.records, t.runs, self.batches)
        self.gps = GpsRepository(t.gps, t.receipts)

    @contextmanager
    def connect(self):
        """SQLite-only administrative compatibility for existing backup/fixture code."""
        if self.backend != "sqlite":
            raise ValueError("Raw SQLite connections are for local administration only")
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def initialize(self):
        if self.backend == "mysql":
            version = mysql_version(self.engine)
            logging.getLogger("tea.database").info("MySQL server version %s", version)
            verify_schema(self.engine, self.tables)
            return
        initialize_sqlite(self.engine, self.tables, self.path)
        t = self.tables.batches
        with write_transaction(self.engine) as conn:
            version = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
            if version < 2:
                existing = select(self.tables.records.c.reading_id)
                for row in rows(conn, select(t).where(t.c.schema_version == 1, t.c.id.not_in(existing)).order_by(t.c.id)):
                    payload = json.loads(row["payload"])
                    payload.pop("token", None)
                    self.telemetry.ingest(conn, Reading.model_validate(payload), row["id"], row["received_at"], legacy=True)
            if version < 4:
                conn.exec_driver_sql("PRAGMA user_version=4")

    def close(self):
        self.engine.dispose()

    def insert(self, reading, raw_frame=None):
        v1 = isinstance(reading, TelemetryV1)
        grouped = isinstance(reading, (ReadingBatch, TelemetryV1))
        legacy = isinstance(reading, Reading)
        payload = reading.model_dump(exclude_none=legacy, mode="json")
        received = utc_now()
        status = reading.status if legacy else "SNAPSHOT"
        extra = {}
        if grouped:
            status = "BATCH" if any(item["value"] is not None for _, item in reading.measurements()) else "BATCH_EMPTY"
        if v1:
            if not isinstance(raw_frame, bytes):
                raise TypeError("V1.0 insert requires original frame bytes")
            extra = dict(batch_id=reading.batch_id, protocol_version=VERSION, batch_status=reading.batch_status,
                         time_valid=int(reading.time_valid), window_start_ts=reading.window_start_ts,
                         window_end_ts=reading.window_end_ts, upload_ts=reading.upload_ts,
                         window_start_uptime_ms=reading.window_start_uptime_ms, upload_uptime_ms=reading.uptime_ms,
                         payload_hash=hashlib.sha256(raw_frame).hexdigest(), raw_payload=raw_frame.decode("utf-8"))
        with write_transaction(self.engine) as conn:
            device = self.devices.lock(conn, reading.device_id, received)
            row = self.batches.existing(conn, reading)
            if row is not None:
                if v1:
                    if row["payload_hash"] != extra["payload_hash"]:
                        raise ValueError("sequence_conflict")
                else:
                    stored = json.loads(row["payload"])
                    if isinstance(reading, ReadingBatch):
                        stored.pop("location", None)
                    elif not legacy:
                        stored = ReadingV2.model_validate(stored).model_dump(mode="json")
                    if stored != payload:
                        raise ValueError("sequence_conflict")
                result = self.public(row)
                duplicate = True
            else:
                if grouped:
                    fix = self.gps.latest(conn, reading.device_id)
                    if fix:
                        payload["location"] = {key: fix[key] for key in ("longitude", "latitude", "coordinate_system", "fix_time_utc")}
                boot_id = None if v1 else reading.boot_id
                batch_row_id = self.batches.add(conn, dict(
                    received_at=received, device_id=reading.device_id, boot_id=boot_id, seq=reading.seq, t_ms=reading.t_ms,
                    channel=reading.channel if legacy else "MULTI", adc_raw=reading.adc_raw if legacy else None,
                    moisture_pct=reading.moisture_pct if legacy else None, status=status, range=reading.range if legacy else None,
                    payload=json.dumps(payload, ensure_ascii=False),
                    schema_version=V1_STORAGE_VERSION if v1 else 1 if legacy else reading.schema_version, **extra))
                written = self.telemetry.ingest(conn, reading, batch_row_id, received, legacy)
                if v1 and written != sum(1 for _ in reading.measurements()):
                    raise RuntimeError("Incomplete telemetry transaction")
                self.devices.seen(conn, device, received)
                result = self.public(self.batches.get(conn, batch_row_id))
                duplicate = False

        # The database context has committed before the result can generate an ACK.
        return result, duplicate

    @staticmethod
    def public(row):
        value = dict(row)
        payload = json.loads(value.pop("payload", "{}"))
        for field in ("raw_payload", "payload_hash"):
            value.pop(field, None)
        schema = payload.get("schema_version")
        protocol_fields = ("batch_id", "protocol_version", "batch_status", "time_valid", "window_start_ts",
                           "window_end_ts", "upload_ts", "window_start_uptime_ms", "upload_uptime_ms")
        if schema != VERSION:
            for field in protocol_fields:
                value.pop(field, None)
        if schema == 2:
            value["data"] = {"rain_intensity_mm_min": no_data_result().model_dump(), **payload["data"]}
            value["window_ms"] = payload["window_ms"]
        if schema in BATCH_SCHEMAS:
            value["window_ms"] = BATCH_WINDOW_MS
            value["measurement_count"] = 67
            value["batch_location"] = payload.get("location")
        if schema == VERSION:
            value["schema_version"] = VERSION
            value["time_valid"] = bool(value["time_valid"])
            value["boot_id"] = payload["batch_id"].split(":")[1]
            data = payload["data"]
            value["measurement_count"] = (len(data["soil_moisture"]) + len(data["soil_ph"]) +
                2 * len(data["wind"]) + len(data["rain"]) + 6 * len(data["weather_box"]))
        for field in WINDOW_PUBLIC_FIELDS:
            if field in payload:
                value[field] = payload[field]
        return value

    def latest(self):
        with self.engine.connect() as conn:
            devices = [self.public(row) for row in self.batches.latest(conn)]
            for row in devices:
                if row["schema_version"] in BATCH_SCHEMAS:
                    row["last_valid_received_at"] = self.batches.last_valid_received(conn, row["device_id"])
        return devices

    def history(self, device_id=None, since=None, status=None, limit=100, before_id=None):
        with self.engine.connect() as conn:
            return [self.public(row) for row in self.batches.history(conn, device_id, since, status, limit, before_id)]

    def counts(self):
        with self.engine.connect() as conn:
            t = self.tables.batches
            row = conn.execute(select(func.count(), func.count(t.c.device_id.distinct())).select_from(t)).one()
            points = conn.scalar(select(func.count()).select_from(self.tables.records))
        return dict(total=row[0], devices=row[1], measurements=points)

    @staticmethod
    def measurement_public(row):
        value = dict(row)
        value.pop("identity", None)
        value.update(json.loads(value.pop("result_metadata", None) or "{}"))
        value["name"] = METRICS[value["metric"]]["name"]
        if value["sensor_type"] is None:
            for field in ("sensor_type", "metric_name", "sample_count", "valid_count", "collected_at"):
                value.pop(field)
        else:
            value["protocol_version"] = VERSION
            value["observed_at"] = value["collected_at"]
            if value["collected_at"] is None:
                value["age_ms"] = None
        return value

    def measurements(self, device_id=None, metric=None, since=None, status=None, limit=100, before_id=None):
        with self.engine.connect() as conn:
            return [self.measurement_public(row) for row in
                    self.telemetry.history(conn, device_id, metric, since, status, limit, before_id)]

    def trend(self, device_id, metric, since, bucket_ms, limit):
        with self.engine.connect() as conn:
            return [self.measurement_public(row) for row in
                    self.telemetry.trend(conn, device_id, metric, since, bucket_ms, limit)]

    def location_history(self, device_id, since, before, limit):
        with self.engine.connect() as conn:
            return self.gps.history(conn, device_id, since, before, limit)

    def current(self, device_id):
        result = {key: dict(value=None, status="NO_DATA", sample_seq=None, sample_t_ms=None, age_ms=None, unit=spec["unit"])
                  for key, spec in METRICS.items()}
        now = datetime.now(timezone.utc)
        t = self.tables.runs
        with self.engine.connect() as conn:
            latest = self.batches.current_run(conn, t, device_id)
            if latest:
                frame = self.public(latest)
                if frame["schema_version"] in BATCH_SCHEMAS:
                    return self._current_batch(conn, device_id, frame["run_id"], result, now)
                if frame.get("window_ms") == 180000:
                    elapsed = self._age(now, frame["received_at"])
                    for key, item in frame["data"].items():
                        result[key] = {**item, "unit": METRICS[key]["unit"], "quality_frozen": True, "frame_window_ms": 180000,
                                       "age_ms": None if item["age_ms"] is None else item["age_ms"] + elapsed}
                    return result
            run = conn.scalar(select(func.max(t.c.id)).where(t.c.device_id == device_id))
            if run is None:
                return result
            for key, spec in METRICS.items():
                row = self.telemetry.latest(conn, run, key)
                if row:
                    value = self.measurement_public(row)
                    value["age_ms"] = self._age(now, value["observed_at"])
                    if value["status"] == "OK" and value["age_ms"] is not None and value["age_ms"] > spec["stale_ms"]:
                        value.update(status="STALE", value=None)
                    result[key] = value
        return result

    @staticmethod
    def _age(now, observed_at):
        return max(0, int((now - datetime.fromisoformat(observed_at)).total_seconds() * 1000)) if observed_at else None

    def _current_batch(self, conn, device_id, run_id, result, now):
        for key in METRICS:
            latest = self.telemetry.latest(conn, run_id, key)
            if latest is None:
                continue
            valid = latest if latest["value"] is not None else self.telemetry.latest(conn, run_id, key, device_id, valid=True)
            value = self.measurement_public(valid or latest)
            result[key] = {**value, "age_ms": self._age(now, value["observed_at"]), "latest_status": latest["status"],
                           "frame_window_ms": BATCH_WINDOW_MS, "stale_after_ms": BATCH_WINDOW_MS + BATCH_PERIODS[key]}
        return result

    def record_location_error(self, device_id, status, received_at=None):
        now = received_at or utc_now()
        with write_transaction(self.engine) as conn:
            self.devices.lock(conn, device_id, now)
            self.gps.record_receipt(conn, device_id, now, status)

    def insert_location(self, device_id, location, received_at=None, imei=None, raw_payload=None, cell=None):
        now = received_at or utc_now()
        with write_transaction(self.engine) as conn:
            device = self.devices.lock(conn, device_id, now)
            status = self.gps.add(conn, device_id, location, now, imei, raw_payload, cell)
            self.gps.record_receipt(conn, device_id, now, status)
            if imei:
                self.devices.seen(conn, device, now, imei)
        return status

    def current_location(self, device_id, stale_seconds=540, now=None):
        now = now or datetime.now(timezone.utc)
        with self.engine.connect() as conn:
            row = self.gps.latest(conn, device_id)
            receipt = self.gps.latest_receipt(conn, device_id)
        result = dict(device_id=device_id, longitude=None, latitude=None, source="GPS",
                      coordinate_system="UNKNOWN", fix_time_utc=None, received_at_utc=None,
                      status="NO_DATA", fix_age_seconds=None, received_age_seconds=None,
                      last_received_at_utc=None, last_received_age_seconds=None,
                      last_report_status=None, latest_report_error=False,
                      received_count=0, rejected_count=0, duplicate_count=0, out_of_order_count=0)

        def age(timestamp):
            return max(0, (now - datetime.fromisoformat(timestamp)).total_seconds())

        if row:
            result.update(row)
            result["fix_age_seconds"] = age(row["fix_time_utc"])
            result["received_age_seconds"] = age(row["received_at_utc"])
            result["status"] = "STALE" if max(result["fix_age_seconds"], result["received_age_seconds"]) > stale_seconds else "FRESH"
        if receipt:
            result.update(dict(receipt))
            result["last_received_age_seconds"] = age(receipt["last_received_at_utc"])
            result["latest_report_error"] = receipt["last_report_status"] not in ("OK", "DUPLICATE", "OUT_OF_ORDER")
        return result

    def csv(self, **filters):
        output = io.StringIO(newline="")
        fields = ["id", "reading_id", "observed_at", "received_at", "device_id", "metric", "name", "value", "unit",
                  "status", "range", "sample_seq", "sample_t_ms", "age_ms", "statistics", "wind_speed_sample_max_mps",
                  "rain_sample_max_mm_min", "cached", "latest_query_status", "latest_query_seq", "latest_query_t_ms",
                  "protocol_version", "sensor_type", "metric_name", "sample_count", "valid_count", "collected_at"]
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in self.measurements(**filters):
            if row.get("statistics") is not None:
                row["statistics"] = json.dumps(row["statistics"], ensure_ascii=False, separators=(",", ":"))
            writer.writerow(row)
        return "\ufeff" + output.getvalue()

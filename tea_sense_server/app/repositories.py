"""Parameterized repositories shared by SQLite and MySQL."""
from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import BigInteger, and_, case, cast, func, insert, literal, literal_column, or_, select, update
from sqlalchemy.exc import IntegrityError

from .protocol import METRICS, ReadingBatch, ReadingV2
from .telemetry_v1 import TelemetryV1

RESULT_METADATA = ("statistics", "wind_speed_sample_max_mps", "rain_sample_max_mm_min", "cached",
                   "latest_query_status", "latest_query_seq", "latest_query_t_ms", "frame_window_ms")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def iso_epoch(epoch):
    if epoch is None:
        return None
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=epoch)).isoformat(timespec="milliseconds")


def signed_delta(new, old):
    return ((new - old + 2**31) % 2**32) - 2**31


def duplicate_key(error, dialect):
    if dialect == "mysql":
        return error.orig.args[0] == 1062
    return getattr(error.orig, "sqlite_errorcode", None) in (1555, 2067)


def rows(conn, query):
    return conn.execute(query).mappings()


class DeviceRepository:
    def __init__(self, table):
        self.table = table

    def lock(self, conn, device_id, now):
        t = self.table
        query = select(t).where(t.c.device_id == device_id).with_for_update()
        device = rows(conn, query).first()
        if device is None:
            # When two MySQL sessions see a new device, its PK elects one creator.
            try:
                with conn.begin_nested():
                    conn.execute(insert(t).values(device_id=device_id, created_at=now, updated_at=now))
            except IntegrityError as error:
                if not duplicate_key(error, conn.dialect.name):
                    raise
            device = rows(conn, query).one()
        return device

    def seen(self, conn, device, now, imei=None):
        t = self.table
        values = {"updated_at": max(device["updated_at"], now)}
        if imei is not None:
            values["imei"] = imei
        else:
            values.update(last_seen_at=max(device["last_seen_at"] or now, now), status="ACTIVE")
        conn.execute(update(t).where(t.c.device_id == device["device_id"]).values(**values))


class BatchRepository:
    def __init__(self, table):
        self.table = table

    def existing(self, conn, reading):
        t = self.table
        identity = (t.c.batch_id == reading.batch_id if isinstance(reading, TelemetryV1)
                    else and_(t.c.boot_id == reading.boot_id, t.c.seq == reading.seq, t.c.batch_id.is_(None)))
        if not isinstance(reading, TelemetryV1) and reading.boot_id is None:
            return None
        return rows(conn, select(t).where(t.c.device_id == reading.device_id, identity)).first()

    def add(self, conn, values):
        return conn.execute(insert(self.table).values(**values)).inserted_primary_key[0]

    def set_run(self, conn, batch_row_id, run_id):
        t = self.table
        conn.execute(update(t).where(t.c.id == batch_row_id).values(run_id=run_id))

    def get(self, conn, batch_row_id):
        t = self.table
        return rows(conn, select(t).where(t.c.id == batch_row_id)).one()

    def latest(self, conn):
        t = self.table
        latest = select(func.max(t.c.id).label("id")).group_by(t.c.device_id).subquery()
        return rows(conn, select(t).join(latest, t.c.id == latest.c.id).order_by(t.c.id.desc())).all()

    def current_run(self, conn, runs, device_id):
        t = self.table
        return rows(conn, select(t).join(runs, t.c.run_id == runs.c.id).where(
            t.c.device_id == device_id, t.c.seq == runs.c.last_seq, t.c.t_ms == runs.c.last_tick,
        ).order_by(runs.c.id.desc(), t.c.id.desc()).limit(1)).first()

    def last_valid_received(self, conn, device_id):
        t = self.table
        return conn.scalar(select(func.max(t.c.received_at)).where(t.c.device_id == device_id, t.c.status == "BATCH"))

    def history(self, conn, device_id, since, status, limit, before_id):
        t = self.table
        query = select(t)
        if device_id is not None:
            query = query.where(t.c.device_id == device_id)
        if since is not None:
            query = query.where(t.c.received_at >= since)
        if status is not None:
            query = query.where(t.c.status == status)
        if before_id is not None:
            query = query.where(t.c.id < before_id)
        return rows(conn, query.order_by(t.c.id.desc()).limit(limit)).all()


class TelemetryRepository:
    def __init__(self, records, runs, batches):
        self.table, self.runs, self.batches = records, runs, batches

    def open_run(self, conn, reading):
        t = self.runs
        v1 = isinstance(reading, TelemetryV1)
        boot_id = "v1_" + reading.boot_id if v1 else reading.boot_id
        query = select(t).where(t.c.device_id == reading.device_id)
        if boot_id is not None:
            query = query.where(t.c.boot_id == boot_id)
        row = rows(conn, query.order_by(t.c.id.desc()).limit(1)).first()
        reason = "boot_id" if boot_id else "initial"
        if row and boot_id is None:
            if row["boot_id"] is not None:
                row = None
            elif (reading.seq <= 3 and reading.t_ms <= max(30000, (getattr(reading, "window_ms", 0) or 0) * 3)
                  and row["last_seq"] >= 5 and row["last_tick"] >= max(60000, (getattr(reading, "window_ms", 0) or 0) * 5)
                  and signed_delta(reading.seq, row["last_seq"]) < 0 and signed_delta(reading.t_ms, row["last_tick"]) < 0):
                row = None
                reason = "inferred_counter_reset"
        if row is None:
            result = conn.execute(insert(t).values(device_id=reading.device_id, boot_id=boot_id, last_seq=reading.seq,
                                                  last_tick=reading.t_ms, tick_unwrapped=reading.t_ms, reason=reason))
            return result.inserted_primary_key[0], reading.t_ms
        seq_delta = signed_delta(reading.seq, row["last_seq"])
        delta = signed_delta(reading.t_ms, row["last_tick"])
        if v1:
            delta = seq_delta * reading.window_ms
            if (row["last_tick"] + delta) & 0xFFFFFFFF != reading.t_ms:
                raise ValueError("sequence_conflict")
        tick = row["tick_unwrapped"] + delta
        if seq_delta > 0 and delta >= 0:
            conn.execute(update(t).where(t.c.id == row["id"]).values(last_seq=reading.seq, last_tick=reading.t_ms,
                                                                    tick_unwrapped=tick))
        return row["id"], tick

    def ingest(self, conn, reading, reading_id, received_at, legacy=False):
        run, tick = self.open_run(conn, reading)
        self.batches.set_run(conn, reading_id, run)
        v1 = isinstance(reading, TelemetryV1)
        if legacy:
            data = [("soil_moisture_pct", dict(value=reading.moisture_pct, status=reading.status,
                    sample_seq=reading.seq, sample_t_ms=reading.t_ms, age_ms=0, range=reading.range))]
        elif isinstance(reading, (ReadingBatch, TelemetryV1)):
            data = reading.measurements()
        else:
            data = reading.data.model_dump().items()

        t = self.table
        modern = isinstance(reading, ReadingV2) and reading.window_ms == 180000
        measurements = []
        for metric, item in data:
            if item["status"] == "NO_DATA":
                continue
            if legacy:
                identity = f"legacy:{reading_id}"
            elif modern and (item.get("statistics") or {}).get("method") != "latest":
                identity = f'{run}:{metric}:window:{reading.seq}:{reading.t_ms}'
            else:
                identity = f'{run}:{metric}:{item["sample_seq"]}:{item["sample_t_ms"]}'
            collected = iso_epoch(item.get("collected_ts")) if v1 else None
            observed = (collected or "") if v1 else (
                datetime.fromisoformat(received_at) - timedelta(milliseconds=item["age_ms"])
            ).isoformat(timespec="milliseconds")
            if not v1 and not legacy:
                prior = rows(conn, select(t).where(t.c.identity == identity)).first()
                if prior:
                    if observed < prior["observed_at"]:
                        conn.execute(update(t).where(t.c.id == prior["id"]).values(observed_at=observed))
                    if item["status"] != "STALE" and ((not modern and prior["status"] != item["status"])
                            or prior["value"] != item["value"] or prior["range"] != item.get("range")):
                        raise ValueError("sequence_conflict")
                    continue
            measurements.append(dict(reading_id=reading_id, run_id=run, device_id=reading.device_id, metric=metric,
                value=item["value"], unit=METRICS[metric]["unit"], status=item["status"], range=item.get("range"),
                sample_seq=item["sample_seq"], sample_t_ms=item["sample_t_ms"], age_ms=item["age_ms"],
                received_at=received_at, observed_at=observed, source_order=tick + signed_delta(item["sample_t_ms"], reading.t_ms),
                identity=identity, result_metadata=json.dumps(
                    {k: item[k] for k in RESULT_METADATA if item.get(k) is not None}, ensure_ascii=False),
                sensor_type=item.get("sensor_type"), metric_name=item.get("metric_name"),
                sample_count=item.get("sample_count"), valid_count=item.get("valid_count"), collected_at=collected))
        if measurements:
            written = conn.execute(insert(t), measurements).rowcount
            if written not in (-1, len(measurements)):
                raise RuntimeError("Incomplete measurement write")
        return len(measurements)

    def _missing_utc(self, conn):
        observed = self.table.c.observed_at
        if conn.dialect.name == "sqlite":
            return or_(observed.is_(None), observed == "")
        return observed.is_(None)

    def _since(self, conn, since):
        t = self.table
        # Without device UTC, received_at selects the query range, not the chart time.
        return or_(t.c.observed_at >= since, and_(self._missing_utc(conn), t.c.received_at >= since))

    def history(self, conn, device_id, metric, since, status, limit, before_id):
        t = self.table
        query = select(t)
        if device_id is not None:
            query = query.where(t.c.device_id == device_id)
        if metric is not None:
            query = query.where(t.c.metric == metric)
        if since is not None:
            query = query.where(self._since(conn, since))
        if status is not None:
            query = query.where(t.c.status == status)
        if before_id is not None:
            query = query.where(t.c.id < before_id)
        return rows(conn, query.order_by(t.c.id.desc()).limit(limit)).all()

    def trend(self, conn, device_id, metric, since, bucket_ms, limit):
        t = self.table
        unknown = self._missing_utc(conn)
        if conn.dialect.name == "mysql":
            # TIMESTAMPDIFF works on the stored naive UTC value independently of the session time zone.
            utc_ms = func.timestampdiff(literal_column("MICROSECOND"), literal("1970-01-01 00:00:00"),
                                        t.c.observed_at) / 1000
        else:
            utc_ms = cast(func.strftime("%s", t.c.observed_at), BigInteger) * 1000 + (
                cast(func.substr(func.strftime("%f", t.c.observed_at), 4, 3), BigInteger))
        tick = case((unknown, t.c.source_order), else_=utc_ms)
        run = case((unknown, t.c.run_id), else_=0)
        bucket = func.floor(tick / bucket_ms)
        recent_id = func.max(t.c.id).label("id")
        selected = (select(recent_id).where(t.c.device_id == device_id, t.c.metric == metric, self._since(conn, since))
                    .group_by(run, bucket).order_by(recent_id.desc()).limit(limit).subquery())
        return rows(conn, select(t).join(selected, t.c.id == selected.c.id).order_by(t.c.id.desc())).all()

    def latest(self, conn, run_id, metric, device_id=None, valid=False):
        t = self.table
        query = select(t).where(t.c.metric == metric)
        if device_id is not None:
            query = query.where(t.c.device_id == device_id)
            order = (t.c.run_id.desc(), t.c.source_order.desc(), t.c.id.desc())
        else:
            query = query.where(t.c.run_id == run_id)
            order = (t.c.source_order.desc(), t.c.id.desc())
        if valid:
            query = query.where(t.c.value.is_not(None))
        return rows(conn, query.order_by(*order).limit(1)).first()


class GpsRepository:
    def __init__(self, table, receipts):
        self.table, self.receipts = table, receipts

    def record_receipt(self, conn, device_id, received, status):
        t = self.receipts
        prior = rows(conn, select(t).where(t.c.device_id == device_id)).first()
        values = dict(last_received_at_utc=received, last_report_status=status, received_count=1,
                      rejected_count=int(status not in ("OK", "DUPLICATE", "OUT_OF_ORDER")),
                      duplicate_count=int(status == "DUPLICATE"), out_of_order_count=int(status == "OUT_OF_ORDER"))
        if prior:
            if received < prior["last_received_at_utc"]:
                values.update(last_received_at_utc=prior["last_received_at_utc"], last_report_status=prior["last_report_status"])
            for key in ("received_count", "rejected_count", "duplicate_count", "out_of_order_count"):
                values[key] += prior[key]
            conn.execute(update(t).where(t.c.device_id == device_id).values(**values))
        else:
            conn.execute(insert(t).values(device_id=device_id, **values))

    def add(self, conn, device_id, location, received, imei, raw_payload=None, cell=None):
        t = self.table
        prior = rows(conn, select(t).where(t.c.device_id == device_id, t.c.fix_time_utc == location["fix_time_utc"])).first()
        if prior:
            return ("DUPLICATE" if (prior["longitude"], prior["latitude"]) ==
                    (location["longitude"], location["latitude"]) else "FIX_CONFLICT")
        latest = self.latest(conn, device_id)
        status = "OUT_OF_ORDER" if latest and location["fix_time_utc"] < latest["fix_time_utc"] else "OK"
        cell = cell or {}
        diagnostics = {key: json.dumps(cell[key], separators=(",", ":")) if cell.get(key) is not None else None
                       for key in ("gsmloc", "gsminfo")}
        conn.execute(insert(t).values(device_id=device_id, imei=imei, received_at_utc=received,
                                     gps_quality="VALID", raw_payload=raw_payload, **diagnostics, **location))
        return status

    def _public(self):
        t = self.table
        return select(t.c.id, t.c.device_id, t.c.longitude, t.c.latitude, t.c.source,
                      t.c.coordinate_system, t.c.fix_time_utc, t.c.received_at_utc)

    def latest(self, conn, device_id):
        t = self.table
        row = rows(conn, self._public().where(t.c.device_id == device_id)
                   .order_by(t.c.fix_time_utc.desc()).limit(1)).first()
        return dict(row) if row is not None else None

    def history(self, conn, device_id, since, before, limit):
        t = self.table
        query = self._public().where(t.c.device_id == device_id, t.c.fix_time_utc >= since)
        if before is not None:
            query = query.where(t.c.fix_time_utc < before)
        return [dict(item) for item in rows(conn, query.order_by(t.c.fix_time_utc.desc()).limit(limit))]

    def latest_receipt(self, conn, device_id):
        t = self.receipts
        return rows(conn, select(t).where(t.c.device_id == device_id)).first()

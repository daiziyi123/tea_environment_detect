"""Measure InnoDB table/index bytes in a disposable, loopback-only MySQL instance."""
import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import tempfile

from run_mysql_integration import DEVICE, FIXTURE, IMEI, MySQLSandbox, next_batch, wire
from app.database import open_engine
from app.protocol import parse_frame
from app.storage import Store


def measure(sandbox, settings):
    store = Store(settings.database, settings)
    raw_sizes = []
    gps_sizes = []
    try:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        for seq in range(1, 1441):
            message = next_batch(seq)
            start = int((now - timedelta(minutes=(1442 - seq) * 15)).timestamp())
            message.update(time_valid=True, window_start_ts=start, window_end_ts=start + 900, upload_ts=start + 902)
            for items in message["data"].values():
                for point in items:
                    point["ts"] = start + (point["uptime_ms"] - message["window_start_uptime_ms"]) // 1000
            packet = wire(message)
            store.insert(parse_frame(packet), packet)
            raw_sizes.append(len(packet))
        for batch in range(24):
            inserts = []
            for minute in range(batch * 600, (batch + 1) * 600):
                fix = now - timedelta(minutes=14400 - minute)
                stamp = fix.isoformat(timespec="milliseconds")
                longitude, latitude = 114.120001 + (minute % 97) * 0.000001, 30.650001
                raw = wire(dict(IMEI=IMEI, cmd="upload", time=fix.strftime("%Y-%m-%d %H:%M:%S"),
                                gps=[round(longitude, 6), latitude], gsmloc=[0, 0],
                                gsminfo=[460, 1, 13000, 40001])).decode()
                gps_sizes.append(len(raw))
                inserts.append(dict(device_id=DEVICE, imei=IMEI, longitude=round(longitude, 6), latitude=latitude,
                                    fix_time_utc=stamp, received_at_utc=stamp, source="GPS", coordinate_system="WGS84",
                                    gps_quality="VALID", gsmloc="[0,0]", gsminfo="[460,1,13000,40001]", raw_payload=raw))
            with store.engine.begin() as conn:
                conn.execute(store.tables.gps.insert(), inserts)
    finally:
        store.close()
    for table in ("telemetry_batches", "telemetry_records", "gps_records"):
        sandbox.execute(f"ANALYZE TABLE tea_storage.{table}")
    engine = open_engine(settings)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("SET SESSION information_schema_stats_expiry = 0")
            stats = conn.exec_driver_sql(
                "SELECT TABLE_NAME, DATA_LENGTH, INDEX_LENGTH FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME").all()
            counts = {}
            for table in ("telemetry_batches", "telemetry_records", "gps_records"):
                counts[table] = conn.exec_driver_sql(f"SELECT COUNT(*) FROM {table}").scalar_one()
            print(json.dumps({"mysql": conn.exec_driver_sql("SELECT VERSION()").scalar_one(),
                              "firmware_sample_bytes": len(FIXTURE),
                              "batch_mean_json_bytes": sum(raw_sizes) / len(raw_sizes),
                              "gps_mean_json_bytes": sum(gps_sizes) / len(gps_sizes),
                              "row_counts": counts, "table_data_and_index_bytes": [list(row) for row in stats]}, indent=2))
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysqld", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="tea_capacity_sandbox_") as directory:
        sandbox = MySQLSandbox(args.mysqld, Path(directory))
        try:
            sandbox.initialize()
            sandbox.start()
            password = secrets.token_hex(24)
            sandbox.execute("CREATE USER 'tea_fixture'@'127.0.0.1' IDENTIFIED BY %s", (password,))
            measure(sandbox, sandbox.setup("tea_storage", password))
        finally:
            sandbox.stop()


if __name__ == "__main__":
    main()

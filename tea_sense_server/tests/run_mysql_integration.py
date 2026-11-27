"""Run end-to-end tests on a new, loopback-only MySQL instance with fixture data."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time

import pymysql
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine, event, select

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.config import Settings
from app.database import mysql_version
from app.db_schema import build_tables
from app.main import create_app
from app.protocol import EXAMPLE, encode_frame, parse_frame
from app.storage import Store
from deploy.check_production_mysql import apply_additive, compare_schema, summarize_grants
from tools.backup_database import backup_database
from tools.migrate_sqlite_to_mysql import file_hash, import_snapshot, inspect_snapshot, snapshot
from test_telemetry_v1 import DEVICE, FIXTURE, IMEI, MESSAGE, TOKEN, next_batch, wire


class MySQLSandbox:
    def __init__(self, server, directory):
        self.directory = directory
        self.data = directory / "mysqldata"
        self.port = self.free_port()
        self.command = [str(server.resolve()), "--no-defaults", "--basedir=" + str(server.resolve().parent.parent),
                        "--datadir=" + str(self.data)]
        self.creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.process = None

    @staticmethod
    def free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def initialize(self):
        with (self.directory / "initialize.log").open("wb") as log:
            subprocess.run(self.command + ["--initialize-insecure", "--console"], check=True,
                           stdout=log, stderr=subprocess.STDOUT, creationflags=self.creation_flags, timeout=50)

    def admin(self):
        return pymysql.connect(host="127.0.0.1", port=self.port, user="root", connect_timeout=2)

    def start(self):
        with (self.directory / "mysqld.log").open("ab") as log:
            self.process = subprocess.Popen(
                self.command + ["--bind-address=127.0.0.1", f"--port={self.port}", "--mysqlx=OFF",
                                "--skip-log-bin", "--innodb-buffer-pool-size=64M", "--console"],
                stdout=log, stderr=subprocess.STDOUT, creationflags=self.creation_flags)
        for _ in range(120):
            try:
                with self.admin() as conn:
                    conn.ping()
                return
            except pymysql.Error:
                if self.process.poll() is not None:
                    raise RuntimeError((self.directory / "mysqld.log").read_text(errors="replace"))
                time.sleep(0.25)
        raise TimeoutError("MySQL sandbox did not become ready")

    def stop(self):
        if self.process is None or self.process.poll() is not None:
            return
        try:
            with self.admin() as conn:
                with conn.cursor() as cursor:
                    cursor.execute("SHUTDOWN")
        except pymysql.Error:
            pass
        try:
            self.process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=10)

    def execute(self, statement, params=None):
        with self.admin() as connection:
            with connection.cursor() as cursor:
                cursor.execute(statement, params)
            connection.commit()

    def setup(self, database, password):
        # The names are fixed synthetic test databases on this private instance.
        self.execute(f"CREATE DATABASE {database} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin")
        engine = create_engine(URL.create("mysql+pymysql", username="root", host="127.0.0.1",
                                           database=database, port=self.port))
        try:
            build_tables("mysql").metadata.create_all(engine)
        finally:
            engine.dispose()
        self.execute(f"GRANT SELECT,INSERT,UPDATE ON {database}.* TO 'tea_fixture'@'127.0.0.1'")
        return Settings(db_backend="mysql", mysql_host="127.0.0.1", mysql_port=self.port,
                        mysql_database=database, mysql_username="tea_fixture", mysql_password=password,
                        mysql_pool_size=1, mysql_max_overflow=1, mysql_query_timeout=3,
                        tcp_port=0, ingest_token=TOKEN, gps_imei_bindings={IMEI: DEVICE})


def test_live(box, settings):
    app = create_app(settings)
    with TestClient(app) as client:
        store = app.state.store
        port = app.state.receiver.server.sockets[0].getsockname()[1]

        def send(frame):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as peer, peer.makefile("rb") as stream:
                peer.sendall(frame)
                ack = stream.readline()
                assert ack.endswith(b"\r\n"), ack
                return json.loads(ack)

        assert mysql_version(store.engine).startswith(("5.7.", "8."))
        with ThreadPoolExecutor(max_workers=2) as workers:
            confirmations = list(workers.map(send, (FIXTURE, FIXTURE)))
        assert {ack["status"] for ack in confirmations} == {"accepted", "duplicate"}
        assert all(ack["batch_id"] == MESSAGE["batch_id"] for ack in confirmations)
        assert store.counts() == dict(total=1, devices=1, measurements=67)
        overview = client.get("/api/overview").json()
        assert overview["devices"][0]["schema_version"] == "1.0" and overview["ack_failures"] == 0
        now = datetime.now(timezone.utc).replace(microsecond=0)
        gps = wire(dict(IMEI=IMEI, cmd="upload", gps=[114.12, 30.65],
                        time=now.strftime("%Y-%m-%d %H:%M:%S"), gsmloc=[0, 0],
                        gsminfo=[460, 1, 13000, 40001]))
        older = wire(dict(IMEI=IMEI, cmd="upload", gps=[114.11, 30.64],
                          time=(now - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")))
        with socket.create_connection(("127.0.0.1", port), timeout=5) as peer, peer.makefile("rb") as stream:
            peer.sendall(FIXTURE + gps + older + FIXTURE)
            assert [json.loads(stream.readline())["status"] for _ in range(2)] == ["duplicate", "duplicate"]
        position = client.get("/api/location", params={"device_id": DEVICE}).json()
        assert position["status"] == "FRESH" and position["longitude"] == 114.12 and "imei" not in position
        track_params = {"device_id": DEVICE, "limit": 1, "hours": 8760}
        page = client.get("/api/location/history", params=track_params).json()
        assert page["items"][0]["longitude"] == 114.12 and page["has_more"]
        assert {"imei", "raw_payload", "gsmloc", "gsminfo"}.isdisjoint(page["items"][0])
        track_params["before_fix_time"] = page["next_before_fix_time"]
        page = client.get("/api/location/history", params=track_params).json()
        assert page["items"][0]["longitude"] == 114.11 and not page["has_more"]
        with store.engine.connect() as conn:
            report = compare_schema(conn, store.tables)
            assert not any(report[key] for key in ("incompatible", "missing_tables", "additive_columns", "additive_indexes")), report
            assert {"SELECT", "INSERT", "UPDATE"} <= set(summarize_grants(conn, settings.mysql_database))
            gps_entry = conn.execute(select(store.tables.gps).where(store.tables.gps.c.longitude == 114.12)).mappings().one()
            assert gps_entry["raw_payload"] == gps.decode() and json.loads(gps_entry["gsminfo"])[0] == 460
            assert conn.exec_driver_sql("SELECT @@session.time_zone").scalar_one() == "+00:00"
        for hours in (24, 168):
            chart = client.get("/api/measurements/trend", params={"device_id": DEVICE, "metric": "rain_intensity_mm_min",
                               "hours": hours, "points": 8})
            assert chart.status_code == 200 and 0 < len(chart.json()["items"]) <= 8, chart.text
        modified = json.loads(FIXTURE)
        modified["data"]["soil_ph"][0]["ph"] = 8.2
        assert send(wire(modified))["error"] == "sequence_conflict"

        # Fail partway through a real multi-row insert. Its batch and records must roll back.
        box.execute("""CREATE TRIGGER tea_live.reject_fixture BEFORE INSERT ON tea_live.telemetry_records
            FOR EACH ROW BEGIN IF NEW.metric='light_lux' AND NEW.sample_seq=2 THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture transaction failure'; END IF; END""")
        timed = next_batch()
        start = int((now - timedelta(days=2)).timestamp())
        timed.update(time_valid=True, window_start_ts=start, window_end_ts=start + 900, upload_ts=start + 902)
        for items in timed["data"].values():
            for item in items:
                item["ts"] = start + (item["uptime_ms"] - timed["window_start_uptime_ms"]) // 1000
        second = wire(timed)
        assert send(second)["error"] == "storage_error"
        assert store.counts() == dict(total=1, devices=1, measurements=67)
        box.execute("DROP TRIGGER tea_live.reject_fixture")
        assert send(second)["status"] == "accepted"
        period_params = {"device_id": DEVICE, "metric": "soil_ph", "limit": 1}
        assert client.get("/api/measurements", params={**period_params, "hours": 24}).json()["items"][0]["collected_at"] is None
        for hours in (720, 8760):
            page = client.get("/api/measurements", params={**period_params, "hours": hours}).json()
            assert page["has_more"] and page["items"][0]["collected_at"] is not None
            older_page = client.get("/api/measurements", params={**period_params, "hours": hours,
                                    "before_id": page["next_before_id"]}).json()
            assert older_page["items"][0]["id"] < page["items"][0]["id"]
        seven_days = client.get("/api/measurements/trend", params={"device_id": DEVICE, "metric": "soil_ph", "hours": 168}).json()
        assert any(row["collected_at"] for row in seven_days["items"])

        # An idle pooled connection terminated by the server is refreshed on checkout.
        with store.engine.connect() as conn:
            old_id = conn.exec_driver_sql("SELECT CONNECTION_ID()").scalar_one()
        box.execute("KILL CONNECTION %s", (old_id,))
        with store.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT CONNECTION_ID()").scalar_one() != old_id
        assert store.counts()["measurements"] == 134

        # Brief loss of the isolated server produces a negative ACK, then a clean retry.
        third = wire(next_batch(3, all_invalid=True))
        box.stop()
        assert send(third)["error"] == "storage_error"
        assert client.get("/api/overview").status_code == 503
        box.start()
        assert send(third)["status"] == "accepted"
        assert store.counts() == dict(total=3, devices=1, measurements=201)
        assert client.get("/api/overview").json()["devices"][0]["data"]["soil_ph"]["value"] is not None
    with TestClient(create_app(settings)) as restarted:
        assert restarted.get("/api/overview").json()["counts"]["total"] == 3
    print("PASS: real MySQL, schema and grants, year pagination, trend, GPS privacy, dedupe, rollback, ACK and reconnect")


def test_migration(settings, directory):
    source = directory / "fixture.db"
    backup = directory / "fixture-backup.db"
    sqlite = Store(source)
    sqlite.initialize()
    sqlite.insert(parse_frame(encode_frame({**EXAMPLE, "device_id": "demo_history_001"})))
    sqlite.insert(parse_frame(FIXTURE), FIXTURE)
    sqlite.insert_location(DEVICE, dict(longitude=114.123456, latitude=30.654321, source="GPS", coordinate_system="UNKNOWN",
                                       fix_time_utc="2026-11-20T08:57:21.000+00:00"))
    sqlite.close()
    backup_database(source, backup)
    identity = file_hash(backup)
    target = Store(settings.database, settings)
    target.initialize()
    insert_attempts = 0

    def interrupt_midway(conn, cursor, statement, parameters, context, executemany):
        nonlocal insert_attempts
        if statement.startswith("INSERT INTO telemetry_records"):
            insert_attempts += 1
            if insert_attempts == 2:
                raise RuntimeError("fixture interrupted after a committed chunk")

    try:
        with snapshot(backup) as db:
            assert inspect_snapshot(db)["tables"]["measurements"]["count"] == 68
            event.listen(target.engine, "before_cursor_execute", interrupt_midway)
            try:
                import_snapshot(db, target.engine, identity, batch_size=10)
            except RuntimeError as error:
                assert str(error) == "fixture interrupted after a committed chunk"
            else:
                raise AssertionError("The migration interruption did not occur")
            finally:
                event.remove(target.engine, "before_cursor_execute", interrupt_midway)
            with target.engine.connect() as conn:
                progress = target.tables.migrations
                assert conn.scalar(select(progress.c.rows_copied).where(progress.c.table_name == "measurements")) == 10
            first = import_snapshot(db, target.engine, identity, batch_size=10, progress=lambda _msg: None)
            second = import_snapshot(db, target.engine, identity, batch_size=10, progress=lambda _msg: None)
            checked = import_snapshot(db, target.engine, identity, verify_only=True, progress=lambda _msg: None)
        assert first == second == checked
        assert target.counts() == dict(total=2, devices=2, measurements=68)
        assert first["locations"]["matched_count"] == 1
        assert target.current_location(DEVICE)["longitude"] == 114.123456
        with target.engine.connect() as conn:
            batch = target.tables.batches
            assert conn.scalar(select(batch.c.raw_payload).where(batch.c.batch_id == MESSAGE["batch_id"])).encode() == FIXTURE
        assert file_hash(backup) == identity
        environment = {**os.environ, "DB_BACKEND": "mysql", "MYSQL_HOST": settings.mysql_host,
                       "MYSQL_PORT": str(settings.mysql_port), "MYSQL_DATABASE": settings.mysql_database,
                       "MYSQL_USERNAME": settings.mysql_username, "MYSQL_PASSWORD": settings.mysql_password}
        subprocess.run([sys.executable, str(ROOT / "tools/migrate_sqlite_to_mysql.py"), "--source", str(source),
                        "--backup", str(backup), "--verify-only"], env=environment, check=True, capture_output=True)
    finally:
        target.close()
    print("PASS: fixture SQLite snapshot, actual MySQL migration, interrupted/resumed, repeat and content verification")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--mysqld", type=Path, required=True)
    options = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="tea_mysql_sandbox_") as directory:
        sandbox = MySQLSandbox(options.mysqld, Path(directory))
        try:
            sandbox.initialize()
            sandbox.start()
            password = secrets.token_hex(24)
            sandbox.execute("CREATE USER 'tea_fixture'@'127.0.0.1' IDENTIFIED BY %s", (password,))
            test_live(sandbox, sandbox.setup("tea_live", password))
            sandbox.setup("tea_additive", password)
            sandbox.execute("ALTER TABLE tea_additive.devices DROP COLUMN status")
            sandbox.execute("ALTER TABLE tea_additive.gps_records DROP COLUMN gsmloc, DROP COLUMN gsminfo, DROP COLUMN raw_payload")
            sandbox.execute("ALTER TABLE tea_additive.telemetry_records DROP INDEX ix_records_device_observed")
            engine = create_engine(URL.create("mysql+pymysql", username="root", host="127.0.0.1",
                                              database="tea_additive", port=sandbox.port))
            try:
                tables = build_tables("mysql")
                with engine.connect() as conn:
                    prior = compare_schema(conn, tables)
                assert len(prior["additive_columns"]) == 4 and len(prior["additive_indexes"]) == 1, prior
                apply_additive(engine, tables, prior)
                with engine.connect() as conn:
                    post = compare_schema(conn, tables)
                assert not any(post[key] for key in ("incompatible", "missing_tables", "additive_columns", "additive_indexes")), post
                print("PASS: production schema audit and additive upgrade on an isolated MySQL database")
            finally:
                engine.dispose()
            test_migration(sandbox.setup("tea_migration", password), sandbox.directory)
        except subprocess.CalledProcessError:
            print((sandbox.directory / "initialize.log").read_text(errors="replace"))
            raise
        finally:
            sandbox.stop()


if __name__ == "__main__":
    main()

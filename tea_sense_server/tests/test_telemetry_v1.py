from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import event, select
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from app.config import ROOT, Settings
from app.db_schema import build_tables
from app.main import create_app
from app.protocol import parse_frame
from app.telemetry_v1 import METRIC_FIELDS, TelemetryV1

FIXTURE = (ROOT / "app/firmware_v1_example.json").read_bytes().rstrip(b"\r\n")
MESSAGE = json.loads(FIXTURE)
TOKEN = MESSAGE["token"]
DEVICE = MESSAGE["device_id"]
IMEI = "990000000000001"


def wire(message):
    return json.dumps(message, separators=(",", ":"), ensure_ascii=True).encode()


def next_batch(sequence=2, *, shifted=0, boot=None, all_invalid=False):
    message = deepcopy(MESSAGE)
    delta = (sequence - 1) * 900000 + shifted
    mask = 0xFFFFFFFF
    for key in ("window_start_uptime_ms", "window_end_uptime_ms", "uptime_ms"):
        message[key] = (message[key] + delta) & mask
    for group, items in message["data"].items():
        for point in items:
            point["uptime_ms"] = (point["uptime_ms"] + delta) & mask
            if "slot_uptime_ms" in point:
                point["slot_uptime_ms"] = (point["slot_uptime_ms"] + delta) & mask
            if all_invalid:
                for field in METRIC_FIELDS[group]:
                    point[field] = None
                point["quality"] = "INVALID"
                for field in ("valid_count", "speed_valid_count", "direction_valid_count"):
                    if field in point:
                        point[field] = 0
                if group == "rain":
                    point["intensity_max_mm_min"] = None
                if group == "wind":
                    point["direction_quality"] = "INVALID"
    message["seq"] = sequence
    message["batch_id"] = f'{DEVICE}:{boot or MESSAGE["batch_id"].split(":")[1]}:{sequence}'
    if all_invalid:
        message["batch_status"] = "PARTIAL"
    return message


class ProtocolTests(unittest.TestCase):
    def test_firmware_capture_and_time_semantics(self):
        frame = parse_frame(FIXTURE)
        self.assertIsInstance(frame, TelemetryV1)
        self.assertEqual([len(getattr(frame.data, key)) for key in METRIC_FIELDS], [3, 1, 15, 15, 3])
        points = list(frame.measurements())
        self.assertEqual(len(points), 67)
        self.assertTrue(all(point["collected_ts"] is None for _, point in points))
        self.assertEqual([point["rain_sample_max_mm_min"] for metric, point in points
                          if metric == "rain_intensity_mm_min"], [4.0] * 15)
        self.assertEqual(parse_frame(wire(next_batch(2, shifted=(2**32)-1000000))).window_end_uptime_ms, 800000)
        known = deepcopy(MESSAGE)
        epoch = 1795617000
        known.update(time_valid=True, window_start_ts=epoch, window_end_ts=epoch + 900, upload_ts=epoch + 902)
        for items in known["data"].values():
            for row in items:
                row["ts"] = epoch + row["uptime_ms"] // 1000
        self.assertTrue(parse_frame(wire(known)).time_valid)

    def test_validation_rejects_bad_types_slots_counts_and_labels(self):
        variations = [
            ("schema_version", 1), ("seq", True), ("batch_id", "other:" + "f" * 32 + ":1"),
            ("upload_interval_s", 300), ("window_end_ts", 100), ("window_end_uptime_ms", 10),
            ("protocol", "bad"), ("batch_status", "PARTIAL"),
        ]
        for key, value in variations:
            with self.subTest(key=key), self.assertRaises(ValidationError):
                parse_frame(wire({**MESSAGE, key: value}))
        for group, field, value in [
            ("soil_moisture", "sample_count", 9), ("wind", "speed_avg_m_s", True),
            ("wind", "direction_avg_deg", 360), ("rain", "intensity_max_mm_min", 0),
            ("weather_box", "ts", 123), ("weather_box", "slot_uptime_ms", 301000),
            ("weather_box", "temperature_c", "1.0"), ("soil_ph", "quality", "CALM"),
        ]:
            with self.subTest(field=field), self.assertRaises(ValidationError):
                modified = deepcopy(MESSAGE)
                modified["data"][group][0][field] = value
                parse_frame(wire(modified))
        with self.assertRaises(ValueError):
            parse_frame(b'{"protocol":"tea_sense.telemetry","seq":1,"seq":2}')
        with self.assertRaises(ValueError):
            parse_frame(FIXTURE.replace(b'"uptime_ms":', b'"oops":NaN,"uptime_ms":', 1))

    def test_mysql_schema_compiles(self):
        t = build_tables("mysql")
        sql = "\n".join(str(CreateTable(table).compile(dialect=mysql.dialect())) for table in t.metadata.sorted_tables)
        for part in ("telemetry_batches", "telemetry_records", "gps_records", "DATETIME(3)", "LONGTEXT", "InnoDB", "utf8mb4", "INTEGER UNSIGNED"):
            self.assertIn(part, sql)


class V1TcpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings(database=Path(self.temp.name) / "v1.db", tcp_port=0, ingest_token=TOKEN,
                                 gps_imei_bindings={IMEI: DEVICE})
        self.app = create_app(self.settings)
        self.client = self.enterContext(TestClient(self.app))
        self.store = self.app.state.store
        self.port = self.app.state.receiver.server.sockets[0].getsockname()[1]

    def connection(self):
        return socket.create_connection(("127.0.0.1", self.port), timeout=3)

    def ack(self, stream):
        data = stream.readline()
        result = json.loads(data)
        if result.get("protocol") == "tea_sense.ack":
            self.assertTrue(data.endswith(b"\r\n"))
        return result

    def test_tcp_gps_duplicate_conflict_raw_and_api(self):
        gps = wire(dict(IMEI=IMEI, cmd="upload", gps=[114.384, 30.491],
                        time=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")))
        with self.connection() as peer, peer.makefile("rb") as reader:
            for offset in range(0, len(FIXTURE)-1, 73):
                peer.sendall(FIXTURE[offset:min(offset+73,len(FIXTURE)-1)])
            peer.sendall(FIXTURE[-1:] + b"\r\n" + gps + FIXTURE + b"\r\n")
            accepted, duplicate = self.ack(reader), self.ack(reader)
            self.assertEqual(accepted, {"protocol": "tea_sense.ack", "schema_version": "1.0", "device_id": DEVICE,
                                       "seq": 1, "batch_id": MESSAGE["batch_id"], "status": "accepted"})
            self.assertEqual(duplicate["status"], "duplicate")
            conflicting = deepcopy(MESSAGE)
            conflicting["data"]["soil_ph"][0]["ph"] = 7.1
            peer.sendall(wire(conflicting))
            self.assertEqual(self.ack(reader)["error"], "sequence_conflict")
            peer.sendall(wire(next_batch(all_invalid=True)))
            self.assertEqual(self.ack(reader)["status"], "accepted")

        self.assertEqual(self.store.counts(), dict(total=2, devices=1, measurements=134))
        self.assertEqual(self.client.get("/api/location", params={"device_id":DEVICE}).json()["status"], "FRESH")
        overview = self.client.get("/api/overview").json()["devices"][0]
        self.assertEqual(overview["schema_version"], "1.0")
        self.assertEqual(overview["upload_status"], "OK")
        self.assertEqual(overview["data"]["soil_ph"]["value"], MESSAGE["data"]["soil_ph"][0]["ph"])
        self.assertEqual(overview["data"]["soil_ph"]["latest_status"], "INVALID")
        self.assertIsNone(overview["data"]["soil_ph"]["observed_at"])
        measures = self.client.get("/api/measurements", params={"metric":"rain_intensity_mm_min","limit":40}).json()["items"]
        self.assertEqual(len(measures), 30)
        self.assertTrue(all(row["collected_at"] is None and row["age_ms"] is None for row in measures))
        self.assertTrue(all(row["value"] is None for row in measures[:15]))
        self.assertEqual(measures[-1]["metric_name"], "intensity_avg_mm_min")
        self.assertEqual(measures[-1]["unit"], "mm/min")
        trend = self.client.get("/api/measurements/trend",
                                params={"device_id": DEVICE, "metric": "rain_intensity_mm_min", "points": 24})
        self.assertEqual(trend.status_code, 200)
        self.assertTrue(trend.json()["items"])
        for endpoint in ("/api/overview", "/api/readings", "/api/location?device_id=" + DEVICE, "/api/export.csv"):
            content = self.client.get(endpoint).text
            self.assertNotIn(IMEI, content)
            self.assertNotIn("raw_payload", content)
            self.assertNotIn("fixture", content)
        with self.store.engine.connect() as conn:
            entry = conn.execute(select(self.store.tables.batches).where(self.store.tables.batches.c.seq == 1)).mappings().one()
        self.assertEqual(entry["raw_payload"].encode(), FIXTURE)
        self.assertEqual(entry["payload_hash"], hashlib.sha256(FIXTURE).hexdigest())

    def test_ack_transport_failure_keeps_commit_and_counts_failure(self):
        receiver = self.app.state.receiver
        with patch.object(receiver, "reply", side_effect=ConnectionResetError), self.connection() as peer:
            peer.sendall(FIXTURE)
            self.assertEqual(peer.recv(1), b"")
        self.assertEqual(self.store.counts(), dict(total=1, devices=1, measurements=67))
        self.assertEqual(self.client.get("/api/overview").json()["ack_failures"], 1)
        with self.connection() as peer, peer.makefile("rb") as stream:
            peer.sendall(FIXTURE)
            self.assertEqual(self.ack(stream)["status"], "duplicate")

    def test_maximum_token_frame_exceeds_legacy_limit(self):
        message = deepcopy(MESSAGE)
        message["token"] = "\U0001f642" * 256
        frame = wire(message)
        self.assertTrue(8192 < len(frame) < self.settings.max_frame_bytes)
        settings = replace(self.settings, database=Path(self.temp.name) / "long.db", ingest_token=message["token"])
        application = create_app(settings)
        with TestClient(application) as client:
            port = application.state.receiver.server.sockets[0].getsockname()[1]
            with socket.create_connection(("127.0.0.1", port), timeout=3) as peer, peer.makefile("rb") as stream:
                peer.sendall(frame)
                self.assertEqual(self.ack(stream)["status"], "accepted")
            self.assertEqual(client.get("/api/overview").json()["counts"]["measurements"], 67)

    def test_shutdown_closes_device_connection(self):
        settings = replace(self.settings, database=Path(self.temp.name) / "shutdown.db")
        application = create_app(settings)
        peer = None
        try:
            with TestClient(application):
                port = application.state.receiver.server.sockets[0].getsockname()[1]
                peer = socket.create_connection(("127.0.0.1", port), timeout=3)
                with peer.makefile("rb") as stream:
                    peer.sendall(FIXTURE)
                    self.assertEqual(self.ack(stream)["status"], "accepted")
            self.assertEqual(peer.recv(1), b"")
        finally:
            if peer:
                peer.close()

    def test_failed_commit_and_abrupt_device_disconnect(self):
        def fail_commit(conn):
            raise RuntimeError("fixture commit failed")

        event.listen(self.store.engine, "commit", fail_commit)
        try:
            with self.connection() as peer, peer.makefile("rb") as reader:
                peer.sendall(FIXTURE)
                self.assertEqual(self.ack(reader)["error"], "storage_error")
        finally:
            event.remove(self.store.engine, "commit", fail_commit)
        self.assertEqual(self.store.counts()["total"], 0)
        with self.connection() as peer:
            peer.sendall(FIXTURE[:103])
        with self.connection() as peer, peer.makefile("rb") as reader:
            peer.sendall(b'{"broken":"\xff"}' + FIXTURE)
            self.assertEqual(self.ack(reader)["error"], "invalid_message")
            self.assertEqual(self.ack(reader)["status"], "accepted")


if __name__ == "__main__":
    unittest.main()

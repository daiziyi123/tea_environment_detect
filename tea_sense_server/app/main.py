import asyncio
import argparse
import hmac
import logging
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import SQLAlchemyError

from .config import ROOT, Settings
from .logging_config import configure_logging
from .protocol import BATCH_EXAMPLE, BATCH_PERIODS, BATCH_WINDOW_MS, WINDOW_EXAMPLE, V2_EXAMPLE, V2_STATISTICS_EXAMPLE, METRICS
from .storage import BATCH_SCHEMAS, Store, utc_now
from .tcp_server import TcpReceiver

V1_EXAMPLE = json.loads((ROOT / "app/firmware_v1_example.json").read_bytes())
V1_EXAMPLE["token"] = "<INGEST_TOKEN>"


def create_app(settings=None):
    settings = settings or Settings.from_env()
    store = Store(settings.database, settings)
    subscribers = set()

    def publish(event):
        for queue in tuple(subscribers):
            if queue.full():
                while not queue.empty():
                    queue.get_nowait()
                queue.put_nowait({"type": "resync"})
            else:
                queue.put_nowait(event)

    receiver = TcpReceiver(settings, store, publish)
    counts_lock = asyncio.Lock()
    published_counts = None
    counts_time = 0.0
    counts_updated_at = None

    async def overview_counts():
        nonlocal published_counts, counts_time, counts_updated_at
        if settings.app_env != "production":
            return await asyncio.to_thread(store.counts), utc_now()
        async with counts_lock:
            # Counting an entire InnoDB index on every dashboard poll is costly.
            if published_counts is None or time.monotonic() - counts_time >= 60:
                published_counts = await asyncio.to_thread(store.counts)
                counts_time, counts_updated_at = time.monotonic(), utc_now()
            return published_counts, counts_updated_at

    @asynccontextmanager
    async def lifespan(app):
        try:
            try:
                await asyncio.to_thread(store.initialize)
                await receiver.start()
            except Exception as error:
                logging.getLogger("tea.database").error("Service startup failed failure=%s", type(error).__name__)
                raise RuntimeError("Check database configuration/schema and listener availability") from None
            app.state.receiver, app.state.store = receiver, store
            yield
        finally:
            await receiver.close()
            await asyncio.to_thread(store.close)

    app = FastAPI(title="Tea Sense", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)

    @app.exception_handler(SQLAlchemyError)
    async def unavailable(request, error):
        logging.getLogger("tea.database").error("API storage unavailable failure=%s", type(error).__name__)
        return Response('{"detail":"database_unavailable"}', status_code=503, media_type="application/json")

    def valid_view_token(token):
        return not settings.view_token or (isinstance(token, str) and hmac.compare_digest(
            token.encode(), settings.view_token.encode()))

    @app.middleware("http")
    async def protect_api(request: Request, call_next):
        if request.url.path.startswith("/api/") and request.url.path != "/api/config":
            if not valid_view_token(request.headers.get("X-View-Token")):
                return Response('{"detail":"unauthorized"}', status_code=401,
                                media_type="application/json")
        response = await call_next(request)
        route = request.scope.get("route")
        logging.getLogger("tea.api").info("%s %s %s", request.method, getattr(route, "path", "<unmatched>"),
                                          response.status_code)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/healthz")
    async def health():
        return {"ok": True}

    @app.get("/api/config")
    async def config():
        return {"tcp_port": settings.tcp_port, "online_seconds": settings.online_seconds,
                "business_window_ms": BATCH_WINDOW_MS, "batch_delay_seconds": 1200,
                "batch_offline_seconds": 2700, "batch_periods": BATCH_PERIODS,
                "view_auth_required": bool(settings.view_token),
                "gps_enabled": bool(settings.ingest_token and settings.gps_imei_bindings),
                "gps_stale_seconds": settings.gps_stale_seconds,
                "gps_coordinate_system": settings.gps_coordinate_system,
                "ingest_auth_required": bool(settings.ingest_token), "example": BATCH_EXAMPLE, "legacy_statistics_example": V2_STATISTICS_EXAMPLE,
                "telemetry_v1_example": V1_EXAMPLE, "legacy_v2_example": V2_EXAMPLE, "legacy_example": WINDOW_EXAMPLE, "metrics": METRICS,
                "export_limit":10000, "run_identity":"boot_id or inferred counter reset; ambiguous replays cannot be globally deduplicated"}

    @app.get("/api/overview")
    async def overview():
        latest, (counts, count_time) = await asyncio.gather(asyncio.to_thread(store.latest), overview_counts())
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=settings.online_seconds)).isoformat()
        for row in latest:
            if row["schema_version"] in BATCH_SCHEMAS:
                received = row["last_valid_received_at"]
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(received)).total_seconds() if received else None
                row["online"] = age is not None and age <= 2700
                row["upload_status"] = ("NO_DATA" if age is None else "OFFLINE" if age > 2700
                                        else "DELAYED" if age > 1200 else "OK")
            else:
                row["online"] = row["received_at"] >= cutoff
            row["data"] = await asyncio.to_thread(store.current,row["device_id"])
            row["location"] = await asyncio.to_thread(store.current_location, row["device_id"], settings.gps_stale_seconds)
        return {"server_time": utc_now(), "counts": counts, "counts_updated_at": count_time, "devices": latest,
                "connections": len(receiver.writers), "accepted": receiver.accepted,
                "rejected": receiver.rejected, "duplicates": receiver.duplicates,
                "database_failures": receiver.database_failures, "ack_failures": receiver.ack_failures,
                "gps": dict(receiver.gps_counts)}

    @app.get("/api/location")
    async def location(device_id: str = Query(..., pattern=r"^[A-Za-z0-9_-]{1,64}$")):
        return await asyncio.to_thread(store.current_location, device_id, settings.gps_stale_seconds)

    def since_time(hours):
        return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="milliseconds")

    @app.get("/api/location/history")
    async def location_history(device_id: str = Query(..., pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                               hours: int = Query(24, ge=1, le=8760),
                               limit: int = Query(100, ge=1, le=200),
                               before_fix_time: datetime | None = Query(None)):
        if before_fix_time is not None and before_fix_time.utcoffset() is None:
            raise HTTPException(422, "The GPS cursor must include a UTC offset")
        before = before_fix_time.astimezone(timezone.utc).isoformat() if before_fix_time else None
        rows = await asyncio.to_thread(store.location_history, device_id, since_time(hours), before, limit + 1)
        more = len(rows) > limit
        rows = rows[:limit]
        return {"items": rows, "has_more": more,
                "next_before_fix_time": rows[-1]["fix_time_utc"] if more else None}

    @app.get("/api/readings")
    async def readings(device_id: str | None = Query(None, max_length=64),
                       hours: int = Query(24, ge=1, le=8760),
                       limit: int = Query(200, ge=1, le=1000),
                       before_id: int | None = Query(None, ge=1),
                       status: str | None = Query(None, max_length=40)):
        rows = await asyncio.to_thread(store.history, device_id=device_id, since=since_time(hours),
                                       status=status, limit=limit + 1, before_id=before_id)
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {"items": rows, "has_more": has_more,
                "next_before_id": rows[-1]["id"] if rows and has_more else None}

    @app.get("/api/measurements")
    async def measurements(device_id: str | None = Query(None,max_length=64),
                           metric: str | None = Query(None,max_length=40),
                           hours: int = Query(24,ge=1,le=8760),limit: int = Query(200,ge=1,le=1000),
                           before_id: int | None = Query(None,ge=1)):
        if metric is not None and metric not in METRICS: raise HTTPException(422,"Unknown metric")
        rows=await asyncio.to_thread(store.measurements,device_id=device_id,metric=metric,since=since_time(hours),limit=limit+1,before_id=before_id)
        more=len(rows)>limit
        rows=rows[:limit]
        return {"items":rows,"has_more":more,"next_before_id":rows[-1]["id"] if more and rows else None}

    @app.get("/api/measurements/trend")
    async def trend(device_id: str = Query(..., pattern=r"^[A-Za-z0-9_-]{1,64}$"),
                    metric: str = Query(..., max_length=40),
                    hours: int = Query(24, ge=1, le=168),
                    points: int = Query(800, ge=2, le=1000)):
        if metric not in METRICS:
            raise HTTPException(422, "Unknown metric")
        bucket_ms = (hours * 3600000 + points - 2) // (points - 1)
        rows = await asyncio.to_thread(store.trend, device_id, metric, since_time(hours), bucket_ms, points)
        return {"items": rows, "bucket_ms": bucket_ms, "hours": hours}

    @app.get("/api/export.csv")
    async def export(device_id: str | None = Query(None, max_length=64),
                     hours: int = Query(24, ge=1, le=8760),metric: str | None = Query(None,max_length=40)):
        if metric is not None and metric not in METRICS: raise HTTPException(422,"Unknown metric")
        data = await asyncio.to_thread(store.csv, device_id=device_id, metric=metric,since=since_time(hours), limit=10000)
        return Response(data, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="tea_sense_readings.csv"'})

    @app.websocket("/ws")
    async def websocket(websocket: WebSocket):
        # Web UI is same-origin; proxy deployments must preserve Host.
        origin = websocket.headers.get("origin")
        if origin and origin.split("://", 1)[-1] != websocket.headers.get("host"):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        queue = asyncio.Queue(maxsize=32)
        try:
            auth = await asyncio.wait_for(websocket.receive_json(), 5)
            if not isinstance(auth, dict) or not valid_view_token(auth.get("token")):
                await websocket.close(code=1008)
                return
            subscribers.add(queue)
            await websocket.send_json({"type": "ready"})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), 10)
                except asyncio.TimeoutError:
                    event = {"type": "ping", "time": utc_now()}
                await websocket.send_json(event)
        except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError, ValueError):
            pass
        finally:
            subscribers.discard(queue)

    @app.get("/")
    async def index():
        return FileResponse(ROOT / "web/index.html")

    app.mount("/assets", StaticFiles(directory=ROOT / "web"), name="assets")
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Tea Sense web and TCP receiver")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--strictPort", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    settings = Settings.from_env()
    # Preview launchers may supply their own HTTP listener; TCP is unchanged.
    if args.host is not None or args.port is not None:
        settings = replace(settings,
                           http_host=args.host if args.host is not None else settings.http_host,
                           http_port=args.port if args.port is not None else settings.http_port)
    settings.validate()
    configure_logging(settings.log_dir)
    # Exactly one process owns the TCP listener and in-process live updates.
    uvicorn.run(create_app(settings), host=settings.http_host, port=settings.http_port,
                workers=1, log_level="info", access_log=False, ws_max_size=4096, timeout_graceful_shutdown=20)

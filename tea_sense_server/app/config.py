import os
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env():
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip().strip('"\''))


@dataclass(frozen=True)
class Settings:
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    tcp_host: str = "127.0.0.1"
    tcp_port: int = 9000
    database: Path = ROOT / "data" / "tea_sense.db"
    ingest_token: str = field(default="", repr=False)
    view_token: str = field(default="", repr=False)
    db_backend: str = "sqlite"
    app_env: str = "development"
    mysql_host: str = ""
    mysql_port: int = 3306
    mysql_database: str = ""
    mysql_username: str = ""
    mysql_password: str = field(default="", repr=False)
    mysql_charset: str = "utf8mb4"
    mysql_ssl_ca: Path | None = None
    mysql_pool_size: int = 4
    mysql_max_overflow: int = 2
    mysql_pool_timeout: int = 5
    mysql_pool_recycle: int = 1500
    mysql_connect_timeout: int = 5
    mysql_query_timeout: int = 8
    log_dir: Path | None = None
    online_seconds: int = 540
    idle_seconds: int = 960
    authenticated_idle_seconds: int = 960
    frame_timeout_seconds: int = 300
    max_connections: int = 50
    max_frame_bytes: int = 12288
    gps_imei_bindings: dict[str, str] = field(default_factory=dict, repr=False)
    gps_coordinate_system: str = "UNKNOWN"
    gps_stale_seconds: int = 540
    gps_future_tolerance_seconds: int = 300

    @classmethod
    def from_env(cls, load_file=True):
        if load_file:
            load_env()
        config = cls(
            http_host=os.getenv("HTTP_HOST", "127.0.0.1"),
            http_port=int(os.getenv("PORT", os.getenv("HTTP_PORT", "8000"))),
            tcp_host=os.getenv("TCP_HOST", "127.0.0.1"),
            tcp_port=int(os.getenv("TCP_PORT", "9000")),
            database=Path(os.getenv("DATABASE_PATH", str(ROOT / "data/tea_sense.db"))),
            ingest_token=os.getenv("INGEST_TOKEN", ""),
            view_token=os.getenv("VIEW_TOKEN", ""),
            db_backend=os.getenv("DB_BACKEND", "sqlite").lower(),
            app_env=os.getenv("APP_ENV", "development").lower(),
            mysql_host=os.getenv("MYSQL_HOST", ""),
            mysql_port=int(os.getenv("MYSQL_PORT", "3306")),
            mysql_database=os.getenv("MYSQL_DATABASE", ""),
            mysql_username=os.getenv("MYSQL_USERNAME", ""),
            mysql_password=os.getenv("MYSQL_PASSWORD", ""),
            mysql_charset=os.getenv("MYSQL_CHARSET", "utf8mb4"),
            mysql_ssl_ca=Path(os.environ["MYSQL_SSL_CA"]) if os.getenv("MYSQL_SSL_CA") else None,
            mysql_pool_size=int(os.getenv("MYSQL_POOL_SIZE", "4")),
            mysql_max_overflow=int(os.getenv("MYSQL_MAX_OVERFLOW", "2")),
            mysql_pool_timeout=int(os.getenv("MYSQL_POOL_TIMEOUT", "5")),
            mysql_pool_recycle=int(os.getenv("MYSQL_POOL_RECYCLE", "1500")),
            mysql_connect_timeout=int(os.getenv("MYSQL_CONNECT_TIMEOUT", "5")),
            mysql_query_timeout=int(os.getenv("MYSQL_QUERY_TIMEOUT", "8")),
            log_dir=Path(os.environ["LOG_DIR"]) if os.getenv("LOG_DIR") else None,
            online_seconds=int(os.getenv("ONLINE_SECONDS", "540")),
            authenticated_idle_seconds=int(os.getenv("AUTHENTICATED_IDLE_SECONDS", "960")),
            gps_imei_bindings=json.loads(os.getenv("GPS_IMEI_BINDINGS", "") or "{}"),
            gps_coordinate_system=os.getenv("GPS_COORDINATE_SYSTEM", "UNKNOWN"),
            gps_stale_seconds=int(os.getenv("GPS_STALE_SECONDS", "540")),
            gps_future_tolerance_seconds=int(os.getenv("GPS_FUTURE_TOLERANCE_SECONDS", "300")),
        )
        config.validate()
        return config

    def validate(self):
        if self.db_backend not in ("sqlite", "mysql"):
            raise ValueError("DB_BACKEND must be sqlite or mysql")
        if self.app_env == "production" and self.db_backend != "mysql":
            raise ValueError("Production requires DB_BACKEND=mysql")
        if self.app_env == "production" and not self.view_token:
            raise ValueError("Production requires VIEW_TOKEN for the dashboard and GPS APIs")
        if self.db_backend == "mysql":
            if not all((self.mysql_host, self.mysql_database, self.mysql_username, self.mysql_password)):
                raise ValueError("Set MYSQL_HOST, MYSQL_DATABASE, MYSQL_USERNAME and MYSQL_PASSWORD")
            if self.mysql_username.lower() == "root":
                raise ValueError("Use a dedicated MySQL account")
            if not 1 <= self.mysql_port <= 65535 or self.mysql_charset.lower() != "utf8mb4":
                raise ValueError("Invalid MySQL port or charset; select utf8mb4")
            if self.mysql_ssl_ca and not self.mysql_ssl_ca.is_file():
                raise ValueError("MYSQL_SSL_CA must identify a readable CA file")
            if (self.mysql_pool_size < 1 or self.mysql_max_overflow < 0 or
                    min(self.mysql_pool_timeout, self.mysql_pool_recycle, self.mysql_connect_timeout, self.mysql_query_timeout) < 1):
                raise ValueError("Invalid MySQL pool or timeout configuration")
        if not 1 <= self.http_port <= 65535 or not 1 <= self.tcp_port <= 65535:
            raise ValueError("Port must be between 1 and 65535")
        if self.http_port == self.tcp_port:
            raise ValueError("HTTP_PORT and TCP_PORT must differ")
        if self.authenticated_idle_seconds < 600:
            raise ValueError("Authenticated idle timeout must allow at least 600 seconds")
        if self.online_seconds < 1:
            raise ValueError("ONLINE_SECONDS must be positive")
        if (not isinstance(self.gps_imei_bindings, dict) or
                any(not isinstance(imei, str) or not re.fullmatch(r"[0-9]{15}", imei) or
                    not isinstance(device, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", device)
                    for imei, device in self.gps_imei_bindings.items())):
            raise ValueError("GPS_IMEI_BINDINGS must map 15-digit strings to device IDs")
        if self.gps_imei_bindings and not self.ingest_token:
            raise ValueError("GPS bindings require INGEST_TOKEN authentication")
        if self.gps_coordinate_system not in ("UNKNOWN", "WGS84", "GCJ-02", "BD-09"):
            raise ValueError("Unsupported GPS_COORDINATE_SYSTEM")
        if self.gps_stale_seconds < 1 or not 0 <= self.gps_future_tolerance_seconds <= 3600:
            raise ValueError("Invalid GPS freshness or future tolerance")
        if self.tcp_host not in ("127.0.0.1", "::1", "localhost") and not self.ingest_token:
            raise ValueError("Set INGEST_TOKEN before exposing TCP outside loopback")
        if (self.http_host not in ("127.0.0.1", "::1", "localhost")
                and not self.view_token and os.getenv("LOCAL_PREVIEW") != "1"):
            raise ValueError("Set VIEW_TOKEN before exposing the dashboard outside loopback")

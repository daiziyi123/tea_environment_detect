"""The frozen Tea Sense Telemetry Protocol V1.0. Legacy protocols live in protocol.py."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PROTOCOL = "tea_sense.telemetry"
ACK_PROTOCOL = "tea_sense.ack"
VERSION = "1.0"
UPLOAD_INTERVAL = 900
MASK = 0xFFFFFFFF
MAX_EPOCH = 253402300799
GROUP_LIMITS = dict(soil_moisture=3, soil_ph=1, wind=15, rain=15, weather_box=3)
GROUP_MS = dict(soil_moisture=300000, soil_ph=900000, wind=60000, rain=60000, weather_box=300000)
METRIC_FIELDS = {
    "soil_moisture": {"moisture_pct": "soil_moisture_pct"},
    "soil_ph": {"ph": "soil_ph"},
    "wind": {"speed_avg_m_s": "wind_speed_mps", "direction_avg_deg": "wind_direction_deg"},
    "rain": {"intensity_avg_mm_min": "rain_intensity_mm_min"},
    "weather_box": {
        "temperature_c": "temperature_c", "humidity_rh_pct": "air_humidity_rh_pct", "light_lx": "light_lux",
        "pressure_kpa": "pressure_kpa", "pm25_ug_m3": "pm25_ug_m3", "pm10_ug_m3": "pm10_ug_m3",
    },
}

UInt32 = Annotated[int, Field(ge=0, le=MASK)]
Epoch = Annotated[int, Field(ge=0, le=MAX_EPOCH)]
Count = Annotated[int, Field(ge=0, le=12)]
Quality = Literal["OK", "PARTIAL", "INVALID"]
Finite = Annotated[float, Field(allow_inf_nan=False)]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Point(StrictModel):
    ts: Epoch | None
    uptime_ms: UInt32
    quality: Quality


class SlowPoint(Point):
    slot_uptime_ms: UInt32


def require_counts(count, expected, quality, valid):
    actual = "OK" if count == expected else "PARTIAL" if count else "INVALID"
    if count > expected or actual != quality or valid != (count > 0):
        raise ValueError("Quality, sample counts and measurement disagree")


class Soil(SlowPoint):
    moisture_pct: Annotated[Finite, Field(ge=0, le=100)] | None
    sample_count: Annotated[int, Field(ge=10, le=10)]
    valid_count: Annotated[int, Field(ge=0, le=10)]
    aggregation: Literal["trimmed_mean"]

    @model_validator(mode="after")
    def check_result(self):
        require_counts(self.valid_count, 10, self.quality, self.valid_count > 0)
        if (self.moisture_pct is not None) != (self.valid_count == 10):
            raise ValueError("Trimmed mean requires ten valid samples")
        return self


class Ph(SlowPoint):
    ph: Annotated[Finite, Field(ge=3, le=9)] | None

    @model_validator(mode="after")
    def check_result(self):
        if self.quality != ("OK" if self.ph is not None else "INVALID"):
            raise ValueError("pH quality disagrees with value")
        return self


class Wind(Point):
    speed_avg_m_s: Annotated[Finite, Field(ge=0, le=30)] | None
    direction_avg_deg: Annotated[Finite, Field(ge=0, lt=360)] | None
    sample_count: Annotated[int, Field(ge=12, le=12)]
    speed_valid_count: Count
    direction_valid_count: Count
    speed_aggregation: Literal["arithmetic_mean"]
    direction_aggregation: Literal["circular_mean"]
    direction_quality: Literal["OK", "PARTIAL", "INVALID", "CALM"]

    @model_validator(mode="after")
    def check_result(self):
        require_counts(self.speed_valid_count, 12, self.quality, self.speed_avg_m_s is not None)
        if self.direction_valid_count > self.speed_valid_count:
            raise ValueError("Direction count exceeds paired wind samples")
        if self.direction_quality in ("OK", "PARTIAL"):
            require_counts(self.direction_valid_count, 12, self.direction_quality, self.direction_avg_deg is not None)
            if self.direction_valid_count < 3:
                raise ValueError("Circular mean requires at least three samples")
        elif self.direction_avg_deg is not None:
            raise ValueError("Calm or invalid direction requires null")
        if self.direction_quality == "CALM" and (self.speed_avg_m_s is None or self.speed_avg_m_s > 0.30):
            raise ValueError("Calm direction requires calm wind speed")
        return self


class Rain(Point):
    intensity_avg_mm_min: Annotated[Finite, Field(ge=0, le=8)] | None
    intensity_max_mm_min: Annotated[Finite, Field(ge=0, le=8)] | None
    sample_count: Annotated[int, Field(ge=12, le=12)]
    valid_count: Count
    aggregation: Literal["arithmetic_mean"]

    @model_validator(mode="after")
    def check_result(self):
        require_counts(self.valid_count, 12, self.quality, self.intensity_avg_mm_min is not None)
        if self.valid_count:
            if self.intensity_max_mm_min is None or self.intensity_max_mm_min < self.intensity_avg_mm_min:
                raise ValueError("Rain peak must cover the valid mean")
        elif self.intensity_max_mm_min is not None:
            raise ValueError("Failed rain peak requires null")
        return self


class Weather(SlowPoint):
    temperature_c: Annotated[Finite, Field(ge=-40, le=80)] | None
    humidity_rh_pct: Annotated[Finite, Field(ge=0, le=100)] | None
    light_lx: Annotated[int, Field(ge=0, le=4294967294)] | None
    pressure_kpa: Annotated[Finite, Field(ge=30, le=110)] | None
    pm25_ug_m3: Annotated[Finite, Field(ge=0, le=65534)] | None
    pm10_ug_m3: Annotated[Finite, Field(ge=0, le=65534)] | None

    @model_validator(mode="after")
    def check_result(self):
        count = sum(getattr(self, key) is not None for key in METRIC_FIELDS["weather_box"])
        require_counts(count, 6, self.quality, count != 0)
        return self


class TelemetryData(StrictModel):
    soil_moisture: Annotated[list[Soil], Field(max_length=3)]
    soil_ph: Annotated[list[Ph], Field(max_length=1)]
    wind: Annotated[list[Wind], Field(max_length=15)]
    rain: Annotated[list[Rain], Field(max_length=15)]
    weather_box: Annotated[list[Weather], Field(max_length=3)]


class GpsSnapshot(StrictModel):
    fix_ts: Epoch
    longitude: Annotated[Finite, Field(ge=-180, le=180)]
    latitude: Annotated[Finite, Field(ge=-90, le=90)]
    quality: Literal["VALID"]


class TelemetryV1(StrictModel):
    protocol: Literal["tea_sense.telemetry"]
    schema_version: Literal["1.0"]
    device_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    seq: UInt32
    batch_id: Annotated[str, Field(max_length=108, pattern=r"^[A-Za-z0-9_-]{1,64}:[a-f0-9]{32}:(0|[1-9][0-9]{0,9})$")]
    upload_interval_s: Annotated[int, Field(ge=900, le=900)]
    window_start_ts: Epoch | None
    window_end_ts: Epoch | None
    upload_ts: Epoch | None
    time_valid: bool
    batch_status: Literal["COMPLETE", "PARTIAL"]
    window_start_uptime_ms: UInt32
    window_end_uptime_ms: UInt32
    uptime_ms: UInt32
    data: TelemetryData
    gps_snapshot: GpsSnapshot | None = None
    token: Annotated[str, Field(min_length=1, max_length=256, exclude=True)]

    @property
    def boot_id(self):
        return self.batch_id.split(":")[1]

    @property
    def t_ms(self):
        return self.window_end_uptime_ms

    @property
    def window_ms(self):
        return UPLOAD_INTERVAL * 1000

    @model_validator(mode="after")
    def check_window(self):
        if self.batch_id.split(":") != [self.device_id, self.boot_id, str(self.seq)]:
            raise ValueError("Batch identifier disagrees with device or sequence")
        if ((self.window_end_uptime_ms - self.window_start_uptime_ms) & MASK) != self.window_ms:
            raise ValueError("Uptime window must span 900 seconds")
        timestamps = (self.window_start_ts, self.window_end_ts, self.upload_ts)
        if self.time_valid:
            if None in timestamps or self.window_end_ts - self.window_start_ts != UPLOAD_INTERVAL or self.upload_ts < self.window_end_ts:
                raise ValueError("Invalid UTC batch window")
            formed_after_end = (self.uptime_ms - self.window_end_uptime_ms) & MASK
            if abs((self.upload_ts - self.window_end_ts) * 1000 - formed_after_end) >= 1000:
                raise ValueError("Upload UTC disagrees with device time")
        elif any(t is not None for t in timestamps):
            raise ValueError("Invalid UTC time must be null")

        complete = True
        for group, expected in GROUP_LIMITS.items():
            rows = getattr(self.data, group)
            complete &= len(rows) == expected
            last = 0
            for point in rows:
                slow = isinstance(point, SlowPoint)
                slot = point.slot_uptime_ms if slow else point.uptime_ms
                offset = (slot - self.window_start_uptime_ms) & MASK
                lag = (point.uptime_ms - slot) & MASK
                if not last < offset <= self.window_ms or offset % GROUP_MS[group] or lag > 6000:
                    raise ValueError("Record does not belong to a distinct scheduled slot")
                last = offset
                if self.time_valid != (point.ts is not None):
                    raise ValueError("Record UTC validity disagrees with batch")
                if self.time_valid:
                    # Slow completion can cross the last logical slot boundary.
                    if (not self.window_start_ts < point.ts <= self.upload_ts or
                        abs((point.ts - self.window_start_ts) * 1000 - (offset + lag)) >= 1000):
                        raise ValueError("Record UTC disagrees with device time")
                complete &= point.quality == "OK" and (group != "wind" or point.direction_quality == "OK")
        if (self.batch_status == "COMPLETE") != complete:
            raise ValueError("Batch status disagrees with group completeness")
        return self

    def measurements(self):
        for group, fields in METRIC_FIELDS.items():
            for point in getattr(self.data, group):
                for name, metric in fields.items():
                    quality = point.quality
                    count = getattr(point, "valid_count", None)
                    sample_count = getattr(point, "sample_count", None)
                    method = getattr(point, "aggregation", "latest")
                    value = getattr(point, name)
                    if group == "wind":
                        direction = name == "direction_avg_deg"
                        count = point.direction_valid_count if direction else point.speed_valid_count
                        quality = point.direction_quality if direction else quality
                        method = "circular_mean" if direction else "mean"
                    elif group == "weather_box" and value is None:
                        quality = "INVALID"
                    elif group == "rain":
                        method = "mean"
                    stats = dict(method=method)
                    if sample_count is not None:
                        stats.update(expected_count=sample_count, valid_count=count)
                    if group in ("wind", "rain"):
                        stats["window_ms"] = 60000
                    item = dict(value=value, status=quality, sample_seq=self.seq, sample_t_ms=point.uptime_ms,
                                age_ms=(self.uptime_ms - point.uptime_ms) & MASK, frame_window_ms=self.window_ms,
                                sensor_type=group, metric_name=name, sample_count=sample_count, valid_count=count,
                                collected_ts=point.ts, statistics=stats)
                    if group == "rain":
                        item["rain_sample_max_mm_min"] = point.intensity_max_mm_min
                    yield metric, item

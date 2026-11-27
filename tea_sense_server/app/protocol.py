from __future__ import annotations

import json
from typing import Annotated, Literal
import math

from .telemetry_v1 import TelemetryV1

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

WINDOW_FIELDS = ("window_ms", "sample_count", "valid_count", "used_count")
WINDOW_DIAGNOSTIC_FIELDS = ("sample_error_count", "cleanup_error_count", "last_sample_error")
WINDOW_PUBLIC_FIELDS = WINDOW_FIELDS + WINDOW_DIAGNOSTIC_FIELDS
ADC_ERRORS = Literal["OK", "ADC_CAL_FAILED", "ADC_START_FAILED", "ADC_POLL_FAILED",
                     "ADC_STOP_FAILED", "ADC_OUT_OF_RANGE"]

class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    device_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    seq: int = Field(ge=0, le=4294967295)
    t_ms: int = Field(ge=0, le=4294967295)
    sensor: Literal["soil_moisture"] = "soil_moisture"
    channel: Literal["AD0"] = "AD0"
    adc_raw: int | None = Field(default=None, ge=0, le=65535)
    moisture_pct: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    status: str = Field(default="OK", pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
    range: Literal["OK", "LOW", "HIGH"] | None = None
    window_ms: int | None = Field(default=None, ge=1, le=3600000)
    sample_count: int | None = Field(default=None, ge=0, le=1000000)
    valid_count: int | None = Field(default=None, ge=0, le=1000000)
    used_count: int | None = Field(default=None, ge=0, le=1000000)
    sample_error_count: int | None = Field(default=None, ge=0, le=1000000)
    cleanup_error_count: int | None = Field(default=None, ge=0, le=1000000)
    last_sample_error: ADC_ERRORS | None = None
    boot_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    token: str | None = Field(default=None, max_length=256, exclude=True)

    @model_validator(mode="after")
    def check_validity(self):
        if self.status == "OK":
            if self.adc_raw is None or self.moisture_pct is None:
                raise ValueError("OK requires adc_raw and moisture_pct")
        elif self.adc_raw is not None or self.moisture_pct is not None or self.range is not None:
            raise ValueError("Failed acquisition requires null values and no range")
        present = self.model_fields_set.intersection(WINDOW_FIELDS)
        diagnostics = self.model_fields_set.intersection(WINDOW_DIAGNOSTIC_FIELDS)
        if present:
            if len(present) != len(WINDOW_FIELDS) or any(getattr(self, key) is None for key in WINDOW_FIELDS):
                raise ValueError("Window fields must be a complete non-null group")
            if self.valid_count > self.sample_count or self.used_count > self.valid_count:
                raise ValueError("Invalid window counts")
            if self.status == "OK":
                if self.valid_count < 3 or self.used_count != self.valid_count - 2:
                    raise ValueError("Valid window removes exactly two samples")
            elif self.used_count != 0:
                raise ValueError("Invalid window requires used_count=0")
        elif self.status == "WINDOW_INSUFFICIENT":
            raise ValueError("WINDOW_INSUFFICIENT requires window metadata")
        if diagnostics:
            if not present or len(diagnostics) != len(WINDOW_DIAGNOSTIC_FIELDS) or any(getattr(self, key) is None for key in WINDOW_DIAGNOSTIC_FIELDS):
                raise ValueError("Window diagnostics require the complete window and diagnostic groups")
            if self.sample_error_count != self.sample_count - self.valid_count or self.cleanup_error_count > self.sample_error_count:
                raise ValueError("Inconsistent window error counts")
            if (self.last_sample_error == "OK") != (self.sample_error_count == 0):
                raise ValueError("Last sample error must agree with the error count")
        return self


def reject_constants(value):
    raise ValueError("Non-finite JSON number")


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def decode_frame(frame: bytes):
    value = json.loads(frame.decode("utf-8"), parse_constant=reject_constants, object_pairs_hook=unique_pairs)
    if not isinstance(value, dict):
        raise ValueError("Object required")
    return value


def parse_message(value: dict) -> Reading | ReadingV2 | ReadingBatch | TelemetryV1:
    if "protocol" in value:
        return TelemetryV1.model_validate(value)
    if "schema_version" not in value:
        return Reading.model_validate(value)
    if type(value["schema_version"]) is int:
        if value["schema_version"] == 2:
            return ReadingV2.model_validate(value)
        if value["schema_version"] == 3:
            return ReadingBatch.model_validate(value)
    raise ValueError("Unsupported schema version")


def parse_frame(frame: bytes) -> Reading | ReadingV2 | ReadingBatch | TelemetryV1:
    return parse_message(decode_frame(frame))


def encode_frame(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode("utf-8")


EXAMPLE = {
    "device_id": "tea_h743_001", "seq": 1, "t_ms": 1000,
    "channel": "AD0", "adc_raw": 15791, "moisture_pct": 50.0,
    "status": "OK"
}

WINDOW_EXAMPLE = {**EXAMPLE, "t_ms": 3000, "window_ms": 3000,
                  "sample_count": 30, "valid_count": 30, "used_count": 28,
                  "sample_error_count": 0, "cleanup_error_count": 0, "last_sample_error": "OK"}


METRICS = {
 "soil_moisture_pct":dict(name="土壤湿度",unit="%",decimals=2,period_ms=3000,stale_ms=9000,minimum=0,maximum=100,group="main"),
 "soil_ph":dict(name="土壤pH",unit="",decimals=2,period_ms=3000,stale_ms=9000,minimum=3,maximum=9,group="main"),
 "wind_speed_mps":dict(name="风速",unit="m/s",decimals=2,period_ms=3000,stale_ms=9000,minimum=0,maximum=30,group="main"),
 "wind_direction_deg":dict(name="风向角度",unit="°",decimals=2,period_ms=3000,stale_ms=9000,minimum=0,maximum=360,group="main"),
 "rain_intensity_mm_min":dict(name="降雨强度",unit="mm/min",decimals=2,period_ms=3000,stale_ms=9000,minimum=0,maximum=8,group="main"),
 "temperature_c":dict(name="气温",unit="℃",decimals=1,period_ms=10000,stale_ms=30000,minimum=-40,maximum=80,group="weather"),
 "air_humidity_rh_pct":dict(name="空气湿度",unit="%RH",decimals=1,period_ms=10000,stale_ms=30000,minimum=0,maximum=100,group="weather"),
 "light_lux":dict(name="光照",unit="lx",decimals=0,period_ms=10000,stale_ms=30000,minimum=0,maximum=4294967294,group="weather"),
 "pressure_kpa":dict(name="气压",unit="kPa",decimals=2,period_ms=60000,stale_ms=180000,minimum=30,maximum=110,group="weather"),
 "pm25_ug_m3":dict(name="PM2.5",unit="μg/m³",decimals=0,period_ms=30000,stale_ms=90000,minimum=0,maximum=65534,group="weather"),
 "pm10_ug_m3":dict(name="PM10",unit="μg/m³",decimals=0,period_ms=30000,stale_ms=90000,minimum=0,maximum=65534,group="weather"),
}
MetricStatus=Literal["OK","PARTIAL","CACHED","CALM","VARIABLE","NO_DATA","WINDOW_INSUFFICIENT","DIRECTION_UNDEFINED","WINDOW_CAPACITY","INVALID_VALUE","STALE","TIMEOUT","CRC_ERROR","FRAME_ERROR","MODBUS_EXCEPTION","UART_ERROR","UART_BUSY","UART_TIMEOUT","RX_NOT_READY","IRQ_DISABLED","RX_OVERFLOW"]
class Statistics(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    method: Literal["median","mean","circular_mean","time_weighted_mean","latest"]
    window_ms: int | None=Field(default=None,ge=1,le=180000)
    start_ms: int | None=Field(default=None,ge=0,le=4294967295)
    end_ms: int | None=Field(default=None,ge=0,le=4294967295)
    expected_count: int | None=Field(default=None,ge=1,le=1000000)
    valid_count: int | None=Field(default=None,ge=0,le=1000000)
    used_count: int | None=Field(default=None,ge=0,le=1000000)
    valid_duration_ms: int | None=Field(default=None,ge=0,le=180000)
    @model_validator(mode="after")
    def check_statistics(self):
        fields=(self.window_ms,self.start_ms,self.end_ms,self.expected_count,self.valid_count,self.used_count)
        if self.method=="latest":
            if any(v is not None for v in fields) or self.valid_duration_ms is not None: raise ValueError("Latest is not a period statistic")
        else:
            if any(v is None for v in fields): raise ValueError("Complete statistics required")
            if (self.end_ms-self.start_ms)%4294967296!=self.window_ms: raise ValueError("Window ticks disagree")
            if self.used_count>self.valid_count: raise ValueError("Used count exceeds valid count")
            if self.method!="time_weighted_mean" and self.valid_count>self.expected_count: raise ValueError("Too many slots")
            if (self.method=="time_weighted_mean") != (self.valid_duration_ms is not None): raise ValueError("Rain requires duration")
            if self.valid_duration_ms is not None and self.valid_duration_ms>self.window_ms: raise ValueError("Duration exceeds window")
        return self

class PhysicalResult(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    value: int | float | None
    status: MetricStatus
    sample_seq: int | None=Field(ge=0,le=4294967295)
    sample_t_ms: int | None=Field(ge=0,le=4294967295)
    age_ms: int | None=Field(ge=0,le=4294967295)
    range: Literal["LOW","OK","HIGH"] | None=None
    statistics: Statistics | None=None
    wind_speed_sample_max_mps: int | float | None=Field(default=None,ge=0,le=30,allow_inf_nan=False)
    cached: bool | None=None
    latest_query_status: str | None=Field(default=None,pattern=r"^[A-Z][A-Z0-9_]{0,39}$")
    latest_query_seq: int | None=Field(default=None,ge=0,le=4294967295)
    latest_query_t_ms: int | None=Field(default=None,ge=0,le=4294967295)
    @model_validator(mode="after")
    def check_result(self):
        if self.value is not None and (isinstance(self.value,bool) or not math.isfinite(self.value)): raise ValueError("Finite numeric value required")
        if (self.status in ("OK","PARTIAL","CACHED")) != (self.value is not None): raise ValueError("Valid quality carries a value")
        if self.status=="NO_DATA":
            if any(v is not None for v in (self.sample_seq,self.sample_t_ms,self.age_ms,self.range)): raise ValueError("NO_DATA has no source result")
        elif any(v is None for v in (self.sample_seq,self.sample_t_ms,self.age_ms)): raise ValueError("Completed identity and age required")
        if self.status not in ("OK","PARTIAL","CACHED") and self.range is not None: raise ValueError("Failure has no range")
        query=(self.cached,self.latest_query_status,self.latest_query_seq,self.latest_query_t_ms)
        if any(v is not None for v in query) and any(v is None for v in query): raise ValueError("Complete latest query diagnostics required")
        if self.status=="CACHED" and self.cached is not True: raise ValueError("Cached identity required")
        return self
def no_data_result():
    return PhysicalResult(value=None,status="NO_DATA",sample_seq=None,sample_t_ms=None,age_ms=None)

class PhysicalData(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    soil_moisture_pct: PhysicalResult
    wind_speed_mps: PhysicalResult
    wind_direction_deg: PhysicalResult
    soil_ph: PhysicalResult
    # V2-compatible optional addition: old ten-field devices have no source identity.
    rain_intensity_mm_min: PhysicalResult=Field(default_factory=no_data_result)
    temperature_c: PhysicalResult
    air_humidity_rh_pct: PhysicalResult
    light_lux: PhysicalResult
    pressure_kpa: PhysicalResult
    pm25_ug_m3: PhysicalResult
    pm10_ug_m3: PhysicalResult
    @model_validator(mode="after")
    def check_bounds(self):
        for key,spec in METRICS.items():
            item=getattr(self,key)
            if item.value is not None:
                if not spec["minimum"]<=item.value<=spec["maximum"] or (key=="wind_direction_deg" and item.value>=360): raise ValueError("Physical value outside bounds")
                if spec["decimals"]==0 and not float(item.value).is_integer(): raise ValueError("Integer measurement required")
            if spec["group"]=="weather" and item.range is not None: raise ValueError("Weather has no range")
        return self
STATISTICS_METHODS={"soil_moisture_pct":"median","soil_ph":"median","wind_speed_mps":"mean",
                    "wind_direction_deg":"circular_mean","rain_intensity_mm_min":"time_weighted_mean"}

class ReadingV2(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True)
    schema_version: Literal[2]
    device_id: str=Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    seq: int=Field(ge=0,le=4294967295)
    t_ms: int=Field(ge=0,le=4294967295)
    window_ms: Literal[3000,180000]
    data: PhysicalData
    boot_id: str | None=Field(default=None,pattern=r"^[A-Za-z0-9_-]{1,64}$")
    token: str | None=Field(default=None,max_length=256,exclude=True)
    @model_validator(mode="after")
    def check_three_minute(self):
        if self.window_ms!=180000: return self
        for key in METRICS:
            v=getattr(self.data,key); st=v.statistics; method=STATISTICS_METHODS.get(key,"latest")
            if st is None or st.method!=method: raise ValueError("Metric statistics method required")
            if method=="latest":
                if v.status!="NO_DATA" and v.cached is None: raise ValueError("Latest source diagnostics required")
            else:
                if st.window_ms!=(5000 if method=="median" else 180000): raise ValueError("Wrong statistics interval")
                if method!="median" and st.end_ms!=self.t_ms: raise ValueError("Period end differs from frame")
                if st.expected_count!=(5 if method=="median" else 1800): raise ValueError("Wrong planned slots")
                if v.value is not None:
                    good=st.valid_duration_ms if method=="time_weighted_mean" else st.valid_count
                    expected=st.window_ms if method=="time_weighted_mean" else st.expected_count
                    if good*100<expected*80: raise ValueError("Insufficient coverage")
                    if v.status!=("OK" if good==expected else "PARTIAL"): raise ValueError("Coverage quality mismatch")
                    if method=="median" and ((st.end_ms-v.sample_t_ms)%4294967296>2000 or st.used_count!=(1 if st.valid_count==5 else 2)): raise ValueError("Invalid median")
            if key!="wind_speed_mps" and v.wind_speed_sample_max_mps is not None: raise ValueError("Peak belongs to wind speed")
            if key=="wind_speed_mps" and ((v.value is None)!=(v.wind_speed_sample_max_mps is None)): raise ValueError("Peak follows window quality")
            if v.status in ("CALM","VARIABLE") and key!="wind_direction_deg": raise ValueError("Direction quality only")
        return self
    @field_validator("schema_version","window_ms",mode="before")
    @classmethod
    def integer_literals(cls,value):
        if type(value) is not int: raise ValueError("Integer required")
        return value
V2_EXAMPLE={"schema_version":2,"device_id":"demo_h743_001","seq":1,"t_ms":3000,"window_ms":3000,
 "data":{key:dict(value=None,status="NO_DATA",sample_seq=None,sample_t_ms=None,age_ms=None) for key in METRICS}}

# Keep V2_EXAMPLE as the historical fixture; the live guide shows the current
# contract without claiming that its illustrative empty window was measured.
V2_STATISTICS_EXAMPLE={**V2_EXAMPLE,"t_ms":180000,"window_ms":180000,"data":{}}
for _key in METRICS:
    _method=STATISTICS_METHODS.get(_key,"latest")
    _item={**V2_EXAMPLE["data"][_key],"statistics":{"method":_method}}
    if _method!="latest":
        _short=_method=="median"
        _item.update(status="WINDOW_INSUFFICIENT",sample_seq=1,sample_t_ms=180000,age_ms=0)
        _item["statistics"].update(window_ms=5000 if _short else 180000,start_ms=175000 if _short else 0,
            end_ms=180000,expected_count=5 if _short else 1800,valid_count=0,used_count=0)
        if _method=="time_weighted_mean": _item["statistics"]["valid_duration_ms"]=0
    if _key=="wind_speed_mps": _item["wind_speed_sample_max_mps"]=None
    V2_STATISTICS_EXAMPLE["data"][_key]=_item
del _key,_method,_item,_short


# Schema 3 transmits fixed-scale integers in compact groups to fit one DTU frame.
BATCH_WINDOW_MS = 900000
MINUTE_MS = 60000
SLOW_GROUP_MS = 300000
GROUP_GRACE_MS = 6000
MINUTE_SAMPLES = 12
SOIL_SAMPLES = 10
TICK_MASK = 0xFFFFFFFF
WEATHER_KEYS = ("temperature_c", "air_humidity_rh_pct", "light_lux", "pressure_kpa",
                "pm25_ug_m3", "pm10_ug_m3")
WEATHER_SCALES = (10, 10, 1, 100, 1, 1)
BATCH_PERIODS = {
    "wind_speed_mps": MINUTE_MS, "wind_direction_deg": MINUTE_MS, "rain_intensity_mm_min": MINUTE_MS,
    "soil_moisture_pct": SLOW_GROUP_MS, "soil_ph": BATCH_WINDOW_MS,
    **dict.fromkeys(WEATHER_KEYS, SLOW_GROUP_MS),
}

Tick = Annotated[int, Field(ge=0, le=TICK_MASK)]
Count = Annotated[int, Field(ge=0, le=MINUTE_SAMPLES)]
RangeCode = Annotated[int, Field(ge=0, le=3)]
WeatherStatus = Literal["OK", "INVALID_VALUE", "TIMEOUT", "CRC_ERROR", "FRAME_ERROR", "MODBUS_EXCEPTION",
                        "UART_ERROR", "UART_BUSY", "UART_TIMEOUT", "RX_NOT_READY", "IRQ_DISABLED", "RX_OVERFLOW"]
MinuteRecord = Annotated[tuple[Tick, int | None, int | None, int | None, RangeCode,
                               int | None, int | None, Count, Count, Count, Count], Field(strict=False)]
SoilRecord = Annotated[tuple[Tick, int | None, Annotated[int, Field(ge=0, le=SOIL_SAMPLES)], RangeCode],
                       Field(strict=False)]
WeatherRecord = Annotated[tuple[Tick, Annotated[list[int | None], Field(min_length=6, max_length=6)],
                                Annotated[list[WeatherStatus], Field(min_length=6, max_length=6)]],
                          Field(strict=False)]
PhRecord = Annotated[tuple[Tick, int | None, RangeCode], Field(strict=False)]


class ReadingBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[3]
    device_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    boot_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    seq: Tick
    t_ms: Tick
    sent_ms: Tick = Field(exclude=True)
    window_ms: Literal[900000]
    minute: list[MinuteRecord] = Field(min_length=15, max_length=15)
    soil: list[SoilRecord] = Field(min_length=3, max_length=3)
    weather: list[WeatherRecord] = Field(min_length=3, max_length=3)
    ph: PhRecord
    token: str | None = Field(default=None, max_length=256, exclude=True)

    @field_validator("window_ms", mode="before")
    @classmethod
    def integer_window(cls, value):
        if type(value) is not int:
            raise ValueError("Integer window required")
        return value

    @model_validator(mode="after")
    def check_batch(self):
        if ((self.sent_ms - self.t_ms) & TICK_MASK) >= 2**31:
            raise ValueError("Batch end after transmission")
        for index, row in enumerate(self.minute, 1):
            planned = (self.t_ms - BATCH_WINDOW_MS + index * MINUTE_MS) & TICK_MASK
            tick, speed, speed_peak, direction, quality, rain, rain_peak, ns, np, nd, nr = row
            if ((planned - tick) & TICK_MASK) > MINUTE_MS:
                raise ValueError("Minute sample outside its window")
            if not nd <= np <= ns or (quality == 1 and nd < 3) or (quality == 2 and not ns) or (quality == 3 and nd < 3):
                raise ValueError("Inconsistent direction sample counts")
            self.check_value("wind_speed_mps", speed, 100, ns > 0)
            self.check_value("wind_speed_mps", speed_peak, 100, ns > 0)
            self.check_value("wind_direction_deg", direction, 100, quality == 1)
            self.check_value("rain_intensity_mm_min", rain, 100, nr > 0)
            self.check_value("rain_intensity_mm_min", rain_peak, 100, nr > 0)
            if (ns and speed_peak < speed) or (nr and rain_peak < rain):
                raise ValueError("Peak below mean")
        for index, (soil, weather) in enumerate(zip(self.soil, self.weather), 1):
            planned = (self.t_ms - BATCH_WINDOW_MS + index * SLOW_GROUP_MS) & TICK_MASK
            self.check_group_tick(planned, soil[0])
            self.check_group_tick(planned, weather[0])
            valid = soil[2] == SOIL_SAMPLES
            self.check_value("soil_moisture_pct", soil[1], 100, valid)
            if bool(soil[3]) != valid:
                raise ValueError("Inconsistent moisture range")
            for key, scale, value, status in zip(WEATHER_KEYS, WEATHER_SCALES, weather[1], weather[2]):
                self.check_value(key, value, scale, status == "OK")
        self.check_group_tick(self.t_ms, self.ph[0])
        self.check_value("soil_ph", self.ph[1], 100, bool(self.ph[2]))
        return self

    def check_group_tick(self, planned, tick):
        if ((tick - planned) & TICK_MASK) > min(GROUP_GRACE_MS, (self.sent_ms - planned) & TICK_MASK):
            raise ValueError("Slow sample outside its window")

    @staticmethod
    def check_value(metric, value, scale, valid):
        spec = METRICS[metric]
        if valid != (value is not None):
            raise ValueError("Measurement disagrees with its quality")
        if valid and (not spec["minimum"] * scale <= value <= spec["maximum"] * scale or
                      (metric == "wind_direction_deg" and value == 36000)):
            raise ValueError("Physical value outside bounds")

    def measurements(self):
        def point(key, value, scale, status, observed_tick, statistics, **extra):
            return key, {
                "value": value if value is None or scale == 1 else value / scale, "status": status,
                "sample_t_ms": observed_tick, "sample_seq": self.seq,
                "age_ms": (self.sent_ms - observed_tick) & TICK_MASK,
                "statistics": statistics, "frame_window_ms": BATCH_WINDOW_MS, **extra,
            }

        def quality(count, expected):
            return ("OK" if count == expected else "PARTIAL") if count else "WINDOW_INSUFFICIENT"

        def stats(method, start, end, expected, valid, used):
            return dict(method=method, start_ms=start, end_ms=end, window_ms=(end - start) & TICK_MASK,
                        expected_count=expected, valid_count=valid, used_count=used)

        for index, row in enumerate(self.minute, 1):
            tick, speed, speed_peak, direction, code, rain, rain_peak, ns, np, nd, nr = row
            end = (self.t_ms - BATCH_WINDOW_MS + index * MINUTE_MS) & TICK_MASK
            start = (end - MINUTE_MS) & TICK_MASK
            yield point("wind_speed_mps", speed, 100, quality(ns, MINUTE_SAMPLES), tick,
                        stats("mean", start, end, MINUTE_SAMPLES, ns, ns),
                        wind_speed_sample_max_mps=None if speed_peak is None else speed_peak / 100)
            direction_status = ("WINDOW_INSUFFICIENT", quality(nd, MINUTE_SAMPLES), "CALM", "VARIABLE")[code]
            yield point("wind_direction_deg", direction, 100, direction_status, tick,
                        stats("circular_mean", start, end, MINUTE_SAMPLES, np, nd))
            yield point("rain_intensity_mm_min", rain, 100, quality(nr, MINUTE_SAMPLES), tick,
                        stats("mean", start, end, MINUTE_SAMPLES, nr, nr),
                        rain_sample_max_mm_min=None if rain_peak is None else rain_peak / 100)

        ranges = (None, "OK", "LOW", "HIGH")
        for tick, value, count, code in self.soil:
            yield point("soil_moisture_pct", value, 100, "OK" if value is not None else "WINDOW_INSUFFICIENT",
                        tick, dict(method="trimmed_mean", expected_count=SOIL_SAMPLES, valid_count=count,
                                   used_count=SOIL_SAMPLES - 2 if value is not None else 0), range=ranges[code])
        for tick, values, statuses in self.weather:
            for key, scale, value, status in zip(WEATHER_KEYS, WEATHER_SCALES, values, statuses):
                yield point(key, value, scale, status, tick, dict(method="latest"))
        tick, value, code = self.ph
        yield point("soil_ph", value, 100, "OK" if value is not None else "INVALID_VALUE",
                    tick, dict(method="latest"), range=ranges[code])


BATCH_EXAMPLE = {
    "schema_version": 3, "device_id": "demo_h743_001", "boot_id": "0123456789abcdef",
    "seq": 1, "t_ms": BATCH_WINDOW_MS, "sent_ms": BATCH_WINDOW_MS + 5000, "window_ms": BATCH_WINDOW_MS,
    "minute": [[slot * MINUTE_MS - 5000, 120, 180, 9000, 1, 0, 0, 12, 12, 12, 12]
               for slot in range(1, 16)],
    "soil": [[slot * SLOW_GROUP_MS + 1800, 5000, 10, 1] for slot in range(1, 4)],
    "weather": [[slot * SLOW_GROUP_MS, [225, 742, 20000, 10045, 8, 12], ["OK"] * 6]
                for slot in range(1, 4)],
    "ph": [BATCH_WINDOW_MS, 650, 1],
}

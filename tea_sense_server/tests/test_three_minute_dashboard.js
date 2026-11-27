"use strict";
const assert=require("node:assert/strict");
const {metricFreshness,displayReading,windowInfo,freshness,locationView,DEFAULT_METRICS,chartSegments}=require("../web/app.js");
const current={value:19.4,status:"OK",age_ms:1000,quality_frozen:true,statistics:{method:"latest"}};
assert.equal(metricFreshness(current,DEFAULT_METRICS.temperature_c,179000).valid,true);
assert.equal(metricFreshness({...current,quality_frozen:false},DEFAULT_METRICS.temperature_c,179000).valid,false);
assert.equal(metricFreshness({...current,status:"STALE",value:null},DEFAULT_METRICS.temperature_c).valid,false);
for(const status of ["OK","PARTIAL","CACHED"])assert.equal(displayReading({...current,value:0,status},"wind_speed_mps").text,"0.00");
for(const status of ["CALM","VARIABLE","WINDOW_INSUFFICIENT"])assert.equal(displayReading({...current,value:null,status},"wind_direction_deg").text,"—");
assert.ok(windowInfo({...current,value:null,status:"CALM"},"wind_direction_deg").quality.includes("静风"));
assert.ok(windowInfo({...current,value:null,status:"VARIABLE"},"wind_direction_deg").quality.includes("方向不稳定"));
assert.ok(windowInfo({...current,status:"CACHED",cached:true,latest_query_status:"CRC_ERROR"}).quality.includes("CRC_ERROR"));
assert.ok(windowInfo({...current,statistics:{method:"median"}}).quality.includes("短窗"));
assert.equal(windowInfo({value:20,status:"OK"}).quality,"测量有效"); // historical semantics
const received=new Date(0).toISOString();
assert.equal(freshness({received_at:received},540000,540).fresh,true);
assert.equal(freshness({received_at:received},540001,540).fresh,false);
const gps={longitude:114,latitude:30,fix_time_utc:received,received_at_utc:received};
assert.equal(locationView(gps,540001).status,"位置已过期");
const rows=[0,180000,360000].map((t,i)=>({id:i+1,device_id:"d",received_at:new Date(t).toISOString(),...current}));
assert.equal(chartSegments(rows,"d",30000,"temperature_c").length,1);
console.log("PASS: three-minute frame hold, frozen source quality, 540s business/GPS separation, partial/cache/zero/null, methods and historical labels");

const modern={schema_version:3,last_valid_received_at:received,received_at:new Date(1200000).toISOString()};
assert.equal(freshness(modern,1200000,540).fresh,true);
assert.equal(freshness(modern,1200001,540).text,"数据延迟");
assert.equal(freshness(modern,2700000,540).text,"数据延迟");
assert.equal(freshness(modern,2700001,540).text,"长时间未上报");
assert.equal(freshness({...modern,last_valid_received_at:null},0,540).age,null);
const minuteRows=[0,60000,120000,360000].reverse().map((t,i)=>({
 id:i+1, device_id:"d", observed_at:new Date(t).toISOString(), received_at:new Date(900000).toISOString(),
 value:0, status:"OK", frame_window_ms:900000
}));
const span=chartSegments(minuteRows,"d",9000,"rain_intensity_mm_min",60000);
assert.deepEqual(span.map(segment=>segment.map(point=>Date.parse(point.observed_at))),[[0,60000,120000],[360000]]);
assert.ok(windowInfo({...current,frame_window_ms:900000,statistics:{method:"mean",window_ms:60000,valid_count:11,expected_count:12}}).quality.includes("11/12"));
console.log("PASS: batch freshness boundaries, sample time ordering and minute quality");

const {chartTimeline,observationTime,locationMapUrl}=require("../web/app.js");
const relative=[
 {id:3,run_id:5,protocol_version:"1.0",collected_at:null,source_order:61000,received_at:new Date(900000).toISOString()},
 {id:4,run_id:4,protocol_version:"1.0",collected_at:null,source_order:1000,received_at:new Date(900000).toISOString()},
 {id:2,run_id:5,protocol_version:"1.0",collected_at:null,source_order:1000,received_at:new Date(800000).toISOString()}
];
assert.equal(observationTime(relative[0]),null);
assert.deepEqual(chartTimeline(relative).rows.map(row=>row.id),[2,3]);
assert.equal(freshness({...modern,schema_version:"1.0"},1200001,540).text,"数据延迟");
assert.equal(locationMapUrl({latitude:30.45,longitude:114.54,coordinate_system:"UNKNOWN"}),null);
assert.equal(locationMapUrl({latitude:30.45,longitude:114.54,coordinate_system:"WGS84"}),
 "https://www.openstreetmap.org/?mlat=30.45&mlon=114.54#map=16/30.45/114.54");
console.log("PASS: V1.0 uses device uptime for charts and confirmed coordinates for map links");

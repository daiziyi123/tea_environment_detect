# Tea Sense 数据库架构

## 现有项目审查

改造前，`app/main.py` 在同一个 Uvicorn 进程里启动 HTTP API 和 `TcpReceiver`。TCP 逐字节分帧由 `app/json_stream.py` 负责，`app/protocol.py` 校验并识别旧版数字版本，`app/location.py` 独立解析 DTU 定位。原 `app/storage.py` 用 SQLite 实现写入、统计和查询。页面通过 `/api/config`、`/api/overview`、`/api/measurements`、`/api/location`、`/api/export.csv` 和 `/ws` 获取数据，每 30 秒轮询。

只读检查历史文件 `tea_sense_server/data/tea_sense.db` 时，SQLite schema 为 4，完整性检查通过，含 4931 行上报、24212 行测量、18 行启动会话、1 条 GPS 定位及 1 行 GPS 接收统计。现有协议字段与实际 STM32 样例已核对。后端以[冻结的 V1.0 规范及实测样例](../tea_sense/Docs/tea_sense_telemetry_protocol_v1.md)为准。

## 新的数据流

```mermaid
flowchart LR
  A["4G DTU TCP"] --> B["JsonObjectStream"]
  B --> C{"分流"}
  C --> D["TelemetryV1 或旧协议校验"]
  C --> E["DTU 原生 GPS 校验"]
  D --> F["Store + Core Repositories"]
  E --> F
  F --> G["SQLite 或 RDS MySQL 事务"]
  G --> H["提交后向 Telemetry 回复 ACK"]
  F --> I["HTTP API 与 WebSocket"]
  I --> J["看板"]
```

本地 `DB_BACKEND=sqlite`。生产 `DB_BACKEND=mysql`。SQLAlchemy Core 的参数化语句服务于两种后端，MySQL 驱动为 PyMySQL。业务调用 `Store`，SQL 定义集中在仓储与建表模块。SQLite 保留现有物理表名及历史主键。现有 schema 4 文件在启动时幂等补充缺少的列和索引。

| 仓储 | MySQL 表 | SQLite 表 | 职责及所有权 |
| --- | --- | --- | --- |
| `DeviceRepository` | `devices` | `devices` | device_id 主键，设备名、绑定 IMEI、最近业务接收、创建和更新时间。设备行锁串行化同设备写入。 |
| `BatchRepository` | `telemetry_batches` | `readings` | 保留内部 ID、协议版本、设备序号和启动信息、窗口、组包和接收时间、批次质量、payload 和原文摘要。V1.0 唯一键为 `(device_id,batch_id)`。旧协议使用另一个唯一键，历史无 boot_id 的行允许旧行为。 |
| `TelemetryRepository` | `telemetry_records`、`device_runs` | `measurements`、`device_runs` | 测量关联批次主键，分组名称、协议字段名、看板指标别名、值、单位、质量、计数、实际采集时刻、接收时刻、设备计时和展开排序。GPS 不进入该仓储。 |
| `GpsRepository` | `gps_records`、`location_receipts` | `locations`、`location_receipts` | 写入绑到已认证设备的定位。唯一键 `(device_id,fix_time_utc)`，重复与冲突单独统计，提供最近有效定位。 |
| 迁移工具 | `migration_progress` | 本地不作为运行依赖 | 记录一致性快照摘要、源表、游标、已写条数和完成状态。 |

MySQL 表使用 InnoDB 和 utf8mb4，标识符使用区分大小写的 `utf8mb4_bin`。内部主键及展开计时使用 BIGINT，设备序号及原始 tick 使用无符号 32 位整数，测量值及坐标用 DOUBLE，缺测值写 SQL NULL。实际采集、服务器接收和定位时间为 UTC 的 DATETIME(3)；从数据库返回时补上 `+00:00`。协议的 Unix 秒保留为 BIGINT。窗口内的多条记录保留独立计时；雨强峰值和旧元数据一起保存，主记录仍为 67 条。

按设备及指标的历史分页、已知采集时间、接收时间和启动会话顺序设索引；批次有效接收按设备和状态查找，GPS 最近定位按设备和定位时间唯一索引查询。旧 API 字段保持，额外提供 `sensor_type`、`metric_name`、`collected_at` 等。

## 原文与事务

`raw_payload` 以 MySQL LONGTEXT 保留 UTF-8 JSON 对象原文，包括原始转义、键顺序和鉴权字段。MySQL 原生 JSON 会归一化空白并可能重排键，因此有限长的已校验原文采用 LONGTEXT。分帧层已经剥离 CRLF 和外层分隔空白。数据库保存 SHA-256，API、CSV、WebSocket 和日志都剔除该原文及密钥。历史库原来只有脱敏后的 payload；迁移保留已有内容。 [MySQL JSON 类型与归一化](https://dev.mysql.com/doc/refman/8.4/en/json.html)

V1.0 校验通过后开启事务。同一个设备的事务先锁设备行，再查批次唯一键。新批次写入包络、原文和全部测量，然后提交并回复 `accepted`。重复原文回复 `duplicate`，不同原文命中同一 ID 时回复 `rejected` 并保留既有行。异常路径回滚并发送失败状态。设备 RX/TX 成功与数据库提交各自独立。

默认池大小 4、溢出上限 2、等待 5 秒、回收 1500 秒。启用 `pool_pre_ping`，连接超时 5 秒，收发超时 8 秒。每次仓储操作独占一个连接，新建事务获取连接。失效连接在后续借出时重建，发生在事务中的断线交给设备重试和批次幂等来恢复。SQLite 缺省短连接、WAL 和有界等待。 [SQLAlchemy 2.0 连接池](https://docs.sqlalchemy.org/en/20/core/pooling.html)

## 时间和既有页面

`time_valid=false` 的 V1.0 行以 `collected_at=NULL` 入库。看板在同一启动会话使用设备计时绘图，采用接收时间筛选近期数据时仍清楚标示时基。最后接收显示最近批次的服务器接收时间，20／45 分钟状态则以最近含有效测量的批次接收为准。旧协议曾经估算的观测值随历史记录保留。

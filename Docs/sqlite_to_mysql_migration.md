# SQLite 到 MySQL 的历史迁移

## 源表和映射

当前 SQLite schema 4 已只读审计，源含 `readings`、`device_runs`、`measurements`、`locations`、`location_receipts`。旧库没有 `devices` 时，迁移从各设备已有历史接收时间补建基础设备信息。

| SQLite | MySQL | 映射 |
| --- | --- | --- |
| `devices` 或源记录归并 | `devices` | 设备编号为主键，复制已知元数据；旧库从事件时间提取创建时间及最近接收。 |
| `device_runs` | `device_runs` | 保留 ID、启动标识及原展开顺序。 |
| `readings` | `telemetry_batches` | 保留 ID、旧协议、payload、状态、通道及已存在的 V1.0 原文和 SHA-256。 |
| `measurements` | `telemetry_records` | 保留 ID、所属批次、会话、指标值、单位、质量及源计时。 |
| `locations`、`location_receipts` | `gps_records`、`location_receipts` | 保留定位坐标、定位和接收时间及汇总计数。 |

历史 ISO 日期转换为 UTC DATETIME(3)。缺失的 UTC 保留 NULL；此前存储的旧协议估算时刻在观测字段继续保留。值和坐标使用 DOUBLE，主键与计数使用整型。迁移依据 SQLite 原始主键对照所有行。历史库缺失的 IMEI、原始报文和设备 UTC 保持空值。

## 操作与断点续传

工具地址为 [migrate_sqlite_to_mysql.py](../tea_sense_server/tools/migrate_sqlite_to_mysql.py)。以下命令在服务端目录执行。先 dry-run，检查数据完整性、模式版本、声明类型与实际类型、NULL、主键、唯一索引、时间窗口，以及历史批次与测量的引用关系。源库用 SQLite 只读事务打开。

```sh
.venv/bin/python tools/migrate_sqlite_to_mysql.py --source /path/old.db --dry-run
```

在正式导入前完成目标备份和建表，切换窗口内暂停源接收并保持目标写入暂停。迁移工具通过显式环境变量指定目标 MySQL。选择单独备份路径，第一次执行会通过 SQLite backup API 固定读取快照并核对源。再次执行时复用同一路径下未修改的备份。

```sh
.venv/bin/python tools/migrate_sqlite_to_mysql.py --source /path/old.db \
  --backup /secure/tea-sense-snapshot.db --batch-size 500 --execute

.venv/bin/python tools/migrate_sqlite_to_mysql.py --source /path/old.db \
  --backup /secure/tea-sense-snapshot.db --verify-only
```

每个数据块和进度游标同一事务提交，按快照 SHA-256 与源表记录是否完成。短时连接异常或可重试的死锁最多重试三次。后续重跑按源主键跳过一致行，遇到不同值的现有主键停止。工具逐行对照已映射字段，并输出源数、目标总数、匹配数、时间范围和经过验证的分表 SHA-256。若目标有其他内容，目标总数可大于该次导入数据量。

验收后保留原 SQLite 与各次备份。目标切换出现问题时，在维护窗口回切到原服务配置，或在另一个 MySQL 实例恢复导入前的快照，再核对历史和增量记录。生产目标中的既有数据和备份由操作人管理。

本轮用临时 SQLite 和独立 MySQL 8.4.7 演练，验证了中断后续传、二次执行、主键／测量／GPS 数量及所有映射值。正式生产 SQLite 仅做只读审计。

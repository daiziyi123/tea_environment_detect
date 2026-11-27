# Tea Sense 本地接收服务

当前服务支持已冻结的 STM32 Telemetry V1.0、旧协议与原生 GPS，通过 `DB_BACKEND` 选择 SQLite 或 MySQL。新增依赖后，在服务端目录执行 `.\.venv\Scripts\python.exe -m pip install -r requirements.txt`，再从项目根目录用 `start_server.cmd` 启动本地 SQLite 模式。生产 MySQL 模式先由授权账号建表，应用启动会校验目标版本和结构。

[数据库与当前数据流](../Docs/database_architecture_mysql.md) · [ECS 部署](../Docs/aliyun_ecs_deployment.md) · [RDS MySQL](../Docs/aliyun_rds_mysql_deployment.md) · [迁移说明](../Docs/sqlite_to_mysql_migration.md) · [验收状态](../Docs/cloud_migration_readiness.md)

## 上一轮 15 分钟批次兼容记录


固件每 15 分钟通过原有 DTU TCP 连接提交一批，满批 67 条测量记录。接收服务支持 V3 批次以及原有 V1/V2 数据。SQLite 在同一事务中提交批次和测量明细，提交后回复 ACK。重传使用设备编号、启动标识和批次号去重。旧记录沿用原来入库时的格式。

网页由 FastAPI 提供，默认入口为 http://127.0.0.1:8000，TCP 默认端口为 9000。使用项目根目录的 `start_server.cmd` 启动，沿用本地 `.env` 的监听地址、凭据、GPS 绑定和 `DATABASE_PATH`。若已有实例，更新代码后重新启动该实例，再下载新固件。

网页每 30 秒查询服务，展示最近有效值、采集时间及数据时效。距上次有效批次接收超过 20 分钟显示“数据延迟”，超过 45 分钟显示“长时间未上报”。既有 GPS 报文通过同一已认证 TCP 连接独立接入。批次入库时保存最近一次已接收的有效定位和定位时间。

联调命令 `..\tea_sense_server\.venv\Scripts\python.exe Tests/check_server_upload.py` 从固件目录执行，使用模拟 HAL 和临时 SQLite。服务器旧协议测试可在本目录执行 `.\.venv\Scripts\python.exe -m unittest discover -s tests`。

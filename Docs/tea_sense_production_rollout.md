# Tea Sense 阿里云生产部署与验收

检查日期为 2026-11-26，北京时间。当前工作区已通过隔离环境测试，正式发布等待 ECS 登录。已从本机确认 182.92.131.140 的 TCP 22 和 9000 可建立连接，HTTP /healthz 返回 200。公开配置报告 180 秒窗口，V1.0 样例缺失，GPS 和网页访问鉴权显示关闭。该响应可能来自此前的实例。还没有确认端口归属、ECS 实际操作系统、HTTPS、RDS 或控制台设置。

## 连接和边界

| 链路 | 目标 | 说明 |
| --- | --- | --- |
| 4G DTU → ECS | 182.92.131.140:9000 | 应用监听 0.0.0.0:9000，沿用当前设备鉴权 |
| ECS → RDS MySQL | rm-wz90qf13ikffflj3lxo.mysql.rds.aliyuncs.com:3306 | 目标库 ec_tea_sensor，用户 a506_ecTeaSensor_db，连接 utf8mb4 |
| 前端 → HTTP API | ECS 的正式 HTTPS 域名 | Nginx 代理到 127.0.0.1:8000，保留同源 WebSocket |

冻结依据为 STM32 工程的 [JSON V1.0 协议](../tea_sense/Docs/tea_sense_telemetry_protocol_v1.md) 和 [固件样本](../tea_sense_server/app/firmware_v1_example.json)。五组为土壤含水率、土壤 pH、风、雨、气象盒。完整批次按 15 分钟传输 67 个物理值，GPS 按原配置每 60 秒独立发送。生产库从上线开始保存新数据，本地 SQLite 历史留在本机。

## ECS 和 RDS 上线前检查

1. 使用已核验的 ECS 主机指纹及本机已授权的 SSH 身份。执行下列只读检查，确认 9000、80、443、8000 的监听者、所有者和服务配置。记录现网服务及回退位置，保留其他服务。

       cat /etc/os-release
       lscpu
       free -h
       df -h /opt /var
       python3.12 --version
       timedatectl show -p NTPSynchronized
       sudo ss -ltnp '( sport = :22 or sport = :80 or sport = :443 or sport = :8000 or sport = :9000 )'
       systemctl list-units --type=service --state=running
       ip -br address
       ip route
       getent ahostsv4 rm-wz90qf13ikffflj3lxo.mysql.rds.aliyuncs.com

2. 在阿里云 ECS 与 RDS 控制台核对地域和 VPC，优先走私网。从 ECS 核对 RDS 端点的解析和路由。如果确认配置的端点为公网，在控制台核对 NAT/EIP 及 SNAT 对该 ECS 的规则，并从 ECS 直接探测固定出口。公网入站 IP 只用于识别目标 ECS。

       curl --noproxy '*' -4fsS --max-time 8 https://api.ipify.org

   RDS 实例进入白名单页，私网使用经核验的 ECS 私网来源或支持的安全组方式。公网只加入核验后的固定出口 /32。检查其余白名单分组是否存在全网放行。RDS 3306 仅从 ECS 接入。ECS 的安全组与系统防火墙允许授权 DTU 来源访问 9000，80/443 对实际网页受众开放，22 限运维来源，8000 保留回环监听。公网 RDS 使用实例支持的 CA 及主机名校验。 [ECS 安全组规则](https://www.alibabacloud.com/help/en/ecs/user-guide/security-group-rules) [RDS 连接方式](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/use-a-client-or-cli-to-connect-to-an-apsaradb-rds-for-mysql-instance) [RDS 白名单](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/configure-an-ip-address-whitelist-for-an-apsaradb-rds-for-mysql-instance) [RDS TLS 配置](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/configure-a-cloud-certificate-to-enable-ssl-encryption)

3. 从发布目录上传压缩包和 SHA-256 文件，先校验，再解压到一个新的版本目录。下面命令假定已在上传文件所在目录。Python 3.12 需先核对 ECS 上的安装来源和版本。

       release=/opt/tea-sense-releases/20261126
       sha256sum -c tea-sense-ecs-20261126.tar.gz.sha256
       sudo mkdir -p "$release"
       sudo tar --no-same-owner -xzf tea-sense-ecs-20261126.tar.gz -C "$release"
       sudo python3.12 -m venv "$release/.venv"
       sudo "$release/.venv/bin/python" -m pip install -r "$release/requirements.txt"
       sudo "$release/.venv/bin/python" -m pip check

4. 检查或创建 systemd 专用服务用户 tea-sense，以及 root 拥有的 /etc/tea-sense 目录。根据模板维护 /etc/tea-sense/tea-sense.env，权限为 root:root 0600。环境文件使用 systemd EnvironmentFile 格式，密码由有权限的管理员通过受保护的编辑方式配置。沿用现场 DTU 的 INGEST_TOKEN 和已核验的 GPS_IMEI_BINDINGS。为网页和 GPS API 配置 VIEW_TOKEN，通过 HTTPS 登入。GPS_COORDINATE_SYSTEM 仅按已确认的坐标基准设置，未确认使用 UNKNOWN。DB_BACKEND=mysql 与 APP_ENV=production 必须同时生效。

5. 在 ECS 上以应用身份做只读 RDS 验证。systemd 读取环境文件，运行日志只报告版本、已选库、UTC、字符集、TLS、直接库级或全局授权名及表结构。若通过角色或表级授权补充权限，应由管理员交叉核实。只读核验通过后，首次真实设备写入仍需验收。

       sudo systemd-run --wait --pipe --collect -p User=tea-sense -p Group=tea-sense -p "WorkingDirectory=$release" -p EnvironmentFile=/etc/tea-sense/tea-sense.env "$release/.venv/bin/python" -m deploy.check_production_mysql

   返回 0 表示预期字段、索引和读取验证通过。返回 2 表示需审阅结构差异。数据库不存在、连接拒绝或授权不够时，记录驱动错误号。依次确认实例状态、端点、白名单、出口、ECS 到 3306 的连通性、账号权限和密码。

6. 只有在审阅差异和可用备份之后，才对已存在的 ec_tea_sensor 执行初始化。重跑上面的命令并追加 --apply-additive。它仅创建缺失的项目表，并补齐明确列出的 4 个可空字段与 1 个索引。发现其余结构冲突时停止，交给数据库管理员处理。MySQL DDL 可逐条提交，中断后重新运行只读检查，再从剩余差异继续。应用常驻账号需要 SELECT、INSERT、UPDATE，DDL 由有权限的管理员按同一库执行。

### 目标库结构

| 表 | 数据与索引 |
| --- | --- |
| devices | device_id 主键，含名字、IMEI、状态、首次创建和最近有效上报时间 |
| telemetry_batches | device_id + batch_id 唯一，保留设备 seq、窗口和接收时间、质量状态、SHA-256 和原文 |
| telemetry_records | reading_id 引用批次主键，存储传感器类型、指标、数值、单位、质量、样本数和有效数。设备、指标、采集/收包时间及记录 ID 建索引 |
| gps_records | device_id + fix_time_utc 唯一，保存经纬度、定位质量、接收时间、IMEI、原文和蜂窝诊断数据 |
| device_runs / location_receipts | 设备启动段、GPS 收包状态与计数 |

共享结构还包含空的 migration_progress 元数据表。所有业务表使用 InnoDB 和 utf8mb4_bin。应用会话设为 UTC，时间字段使用 DATETIME(3)，V1.0 原始时间字段保留协议中的 Unix 秒。设备 UTC 无效时，保留其空值及上电计时，并以服务器接收时间筛选历史。无效数值写 SQL NULL。经验证的 GPS/传感器报文以 LONGTEXT 保留原始 JSON 文本，避免 MySQL JSON 类型规范化原文。原文可能包含设备鉴权字段或 IMEI，仅限制权限的数据库运维可读。公开接口和日志没有原文。

## 服务安装与回退

只有在确认 9000 的现网进程归属、备份原服务配置、记录回退操作，并完成 RDS 预检后才能安排切换。如果 /opt/tea-sense 已指向现有部署，先确认它属于本项目并保留原路径。如果当前是实体目录，使用核实后的新 unit 路径或经批准的维护窗口迁移，保留目录内容。新装路径示例对首次部署或已采用版本目录的场景适用。

1. 让 /opt/tea-sense 指向新的版本目录。按实际服务名安装包内的 deploy/tea-sense.service，确认只有一个服务占用 9000。模板以单个 Python worker 提供 TCP、HTTP、WebSocket，开机启动，异常自动重启，退出释放 TCP 与 MySQL 连接。核验 unit 后启用。

       sudo systemd-analyze verify /etc/systemd/system/tea-sense.service
       sudo systemctl daemon-reload
       sudo systemctl enable --now tea-sense
       sudo systemctl is-enabled tea-sense
       sudo systemctl is-active tea-sense
       sudo journalctl -u tea-sense -n 100 --no-pager
       sudo ss -ltnp '( sport = :8000 or sport = :9000 )'
       curl --fail http://127.0.0.1:8000/healthz

2. 用现网 Nginx 的配置布局放置 HTTPS 模板，填入核实的域名和证书文件。检查 80 到 443 重定向、HTTPS、反向代理及 /ws。先运行 sudo nginx -t，通过后重载现网 Nginx。使用 HTTPS 打开大屏，以受保护的 VIEW_TOKEN 调用 /api/overview 检查 MySQL 可读。/healthz 是应用存活检查。
3. 应用文件日志在 /var/log/tea-sense，分为 TCP、传感器、GPS、数据库、API 和错误。单文件上限 5 MiB，每类保留 5 个归档。journal 同时记录服务生命周期，核对主机现有 journald 保留和磁盘限额。若切换异常，按原服务记录恢复上一版 unit、发布路径和代理配置。RDS 已提交记录和现有表应保留。DTU 可按现场记录回退至原服务器地址。

## 真机验收、大屏和监控

1. 确认本项目 Python 进程、端口归属、RDS 预检和 HTTPS 大屏。云端验证后，现场记录当前 DTU 目标配置，仅核对并在需要时写入 182.92.131.140:9000，GPS 周期、STM32、接线、传感器采集周期和设备鉴权沿用现场原有配置。
2. 等待首个真实 15 分钟批次。在应用日志与 RDS 用同一个 device_id、seq、batch_id 交叉核对，完整批次检查 67 条指标、五组数据、采集时间、质量与空值。日志应先有 Telemetry committed，再有 ACK written。设备/DTU 端应收到同一 batch_id 的 V1.0 ACK。ACK written 仅表示应用已写入 TCP 传输，设备端回执另验。现场真实重传时，再核验 duplicate 与记录数量。生产库只接收真实设备报文。
3. 用后续真实 GPS 验证 gps_records 独立新增，检查经纬度、UTC 定位时间和 GPS freshness。GPS 本身无传感器 ACK。蜂窝诊断值不参与地图定位。地图入口使用已确认的 WGS84 坐标。轨迹接口按时间倒序分页。

| API 或监控项 | 检查内容 |
| --- | --- |
| /api/measurements/trend | 指定 device_id、metric、hours=24 或 168，最多 1000 点，每个时间桶取最后入库的记录。无 UTC 的 V1.0 曲线用本次设备启动段的相对计时 |
| /api/measurements、/api/readings | hours=720 或 8760，使用 next_before_id 翻页。大屏历史 100 条一页，CSV 单次上限 10000 |
| /api/location、/api/location/history | 当前位置和轨迹，使用 next_before_fix_time 继续翻页，上限 200 条每页 |
| /api/overview | 最后有效批次、最后 GPS、TCP 连接数、入库失败和 ACK 写出失败计数。总量最多缓存 60 秒，进程计数在重启后重新开始 |
| systemd + CloudMonitor | 服务存活和重启、HTTP 探测、ECS CPU/内存/磁盘、RDS 容量和连接。建议从 70% 存储预警、85% 高优告警起步，结合真实增量修订 |

无有效传感器批次超过 20 分钟标记延迟，超过 45 分钟标记长时间未上报。GPS 独立计时。外部监控通过受控的 HTTPS 凭据查询 API，告警内容只报告健康状态或脱敏计数。登录控制台后需核实 ECS 监控代理以及应用探测、服务重启和容量告警的通知对象。 [ECS 实例告警](https://www.alibabacloud.com/help/en/ecs/user-guide/configure-alerts-for-an-ecs-instance) [RDS 告警](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/configure-an-alert-rule-for-an-apsaradb-rds-for-mysql-instance)

## 365 天在线存储和容量

单台每天 96 批次、6,432 个指标、1,440 个 GPS 点。365 天分别为 35,040、2,347,680、525,600 条。原始 JSON 与附加统计字段已经计入表数据。设备标识、日志、备份、以及现有实例中其他业务的用量需另行检查。

测试使用隔离的 MySQL 8.4.7 与最终 InnoDB 表。冻结固件样本 JSON 对象是 8,098 字节，含 CRLF 网络分隔符为 8,100 字节。使用其结构补齐 UTC 和连续序号，写入 1,440 批及 96,480 个指标。用于估算 GPS 存储的 14,400 条测试报文根据现场格式构造。测量中批次平均原文 8,462 字节，GPS 平均原文约 144 字节。ANALYZE TABLE 后从 information_schema 读取 DATA_LENGTH 和 INDEX_LENGTH，按实际笔数外推。索引列包括新观察时间索引。InnoDB 页填充与行外存储包含在测量中，生产的包长、插入模式、页利用率和云盘开销可能不同。

| 表 | 实测数据字节 | 实测辅助索引字节 | 单台一年数据 GB | 单台一年辅助索引 GB |
| --- | ---: | ---: | ---: | ---: |
| telemetry_batches | 47,726,592 | 409,600 | 1.161 | 0.010 |
| telemetry_records | 33,095,680 | 44,810,240 | 0.805 | 1.090 |
| gps_records | 4,734,976 | 524,288 | 0.173 | 0.019 |

单台每年批次原文约 0.297 GB，GPS 原文约 0.076 GB，已经包含于各自表的数据容量。小表按实测页量计入总量。下表使用十进制 GB。建议可用空间按部署时已有占用、事务日志、临时操作和实例实际可选规格复核。

| 台数 | 一年数据和索引 GB | 预留 30% 后 GB | 建议初始可用空间 |
| ---: | ---: | ---: | ---: |
| 1 | 3.26 | 4.24 | 10 GB 或上一级规格 |
| 5 | 16.30 | 21.18 | 30 GB 或上一级规格 |
| 10 | 32.59 | 42.37 | 60 GB 或上一级规格 |

在线策略保留批次、测量值、GPS 与原文至少 365 天，超过 365 天继续保留。应用没有历史清理任务。按实际有效设备数、近 7 日增长率和现有占用监测容量，提前安排扩容。RDS 保存一年在线数据可以从上线后逐日累积，首次联调无法验证整年的实际留存。

## 自动备份和恢复

在目标实例的备份恢复页检查已启用自动数据备份，核对最近成功任务、备份间隔和保留天数。若实例支持，启用日志备份并确认可恢复到的最早时间及最新时间。建议先核对是否可实现每日数据备份和至少 30 天的恢复窗口，由管理人确认成本与业务要求。在线数据保留 365 天和备份可恢复窗口分别验收。 [RDS 自动数据备份](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/full-backup)

发生故障时定位北京时间和 UTC 的目标恢复时间，选用可用全量备份与日志，优先恢复到隔离目标。恢复到新实例可能产生费用，演练或故障恢复前由管理人批准。核对目标库 schema、关键时间范围、批次与明细规模、最近 GPS 和原文哈希，再由管理人批准正式接回。备份、恢复、扩容与资源购买本次均待控制台核实。 [RDS 恢复至新实例](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/restore-full-data-of-an-apsaradb-rds-for-mysql-instance)

## 2026-11-26 验收记录

| 项 | 状态 | 结果 |
| --- | --- | --- |
| 1 ECS | BLOCKED | 22 有 SSH 服务，从本机未获得已核验的登录身份 |
| 2 RDS | BLOCKED | 从 ECS 到确认端点的数据库连接待测 |
| 3 MySQL 版本 | BLOCKED | 8.4.7 是隔离测试版本，云实例实际版本待查 |
| 4 当前数据库名 | BLOCKED | 生产配置和预检固定为 ec_tea_sensor，实际 SELECT DATABASE() 待执行 |
| 5 账号权限 | BLOCKED | 隔离账号的 SELECT、INSERT、UPDATE 已验证，a506_ecTeaSensor_db 实际权限待查 |
| 6 表结构 | WARNING | 隔离库验证了完整表结构，及在兼容旧结构补 4 个可空列和 1 个索引，生产库待核验 |
| 7 Python TCP 服务 | BLOCKED | 新版本发布包和单进程模板已交付，ECS 进程待识别和部署 |
| 8 TCP 9000 | PASS | 从本机可建立 TCP 连接。服务归属和协议验收仍受 ECS 登录阻塞 |
| 9 HTTP API | WARNING | 现网 /healthz 返回 200，现网配置显示 180 秒窗口并且未显示 V1.0 样例。新版 API 已在隔离库验证 |
| 10 systemd | WARNING | unit 随包提供，ECS 的安装、运行和开机启动待验收 |
| 11 日志 | WARNING | 批次、ACK、GPS 分类日志和轮转已准备，ECS journal 和磁盘策略待核验 |
| 12 JSON V1.0 | PASS | 本地 TCP 接收冻结固件样本，完成拆包、粘包和协议校验 |
| 13 五组与空值 | PASS | 隔离 MySQL 写入五组、67 个指标，错误批次事务回滚，实际设备首包待核验 |
| 14 GPS | PASS | 隔离 MySQL 验证独立定位、原文、蜂窝诊断和分页，现场 DTU 连接待核验 |
| 15 提交后 ACK | PASS | 隔离环境验证提交、入库失败返回拒绝、ACK 写失败不回滚，设备端接收待核验 |
| 16 幂等 | PASS | 隔离 MySQL 验证并发重传仅一批、相同批次不同内容报告冲突 |
| 17 单台容量 | PASS | 实测外推每年 3.26 GB，加 30% 为 4.24 GB |
| 18 五台和十台容量 | PASS | 加 30% 分别约 21.18 和 42.37 GB |
| 19 RDS 空间 | WARNING | 建议初始可用空间为 10、30、60 GB，实际规格和已有占用待查 |
| 20 365 天保留 | WARNING | 应用保留历史且支持有界分页，生产实例容量和长期留存待核验 |
| 21 自动备份和恢复 | BLOCKED | 恢复流程已列出，自动备份、实际可恢复范围和演练待控制台核对 |

# Tea Sense 云迁移验收

PASS 表示对应的代码与测试已通过。WARNING 表示具备实施条件或本地验证，但仍需现场确认。BLOCKED 指正式上线前需要提供或处理的关键环境。

| 验收项 | 状态 | 核验结果 |
| --- | --- | --- |
| 1. Python V1.0 协议 | PASS | 用冻结的 STM32 8100 字节样例验证五组、67 个主值、峰值、空值、质量、UTC 和设备计时。 |
| 2. DTU 独立 GPS | PASS | TCP 交错接收，按同连接鉴权和 IMEI 绑定；校验定位、重复及错误；仅业务包有 ACK。 |
| TCP 分帧及异常 | PASS | 验证半包、粘包、无分隔连续对象、转义、异常断开及最大长度。 |
| 3. SQLite 模式 | PASS | 旧版与新版汇总、历史、GPS 和 API 本地回归。源生产 SQLite 执行只读检查。 |
| 4. MySQL 仓储 | PASS | 四个仓储同一套 Core 接口，InnoDB 模式、幂等约束、事务和连接池通过。 |
| 5. 真实 MySQL | PASS | 独立 MySQL Community 8.4.7 真实实例，应用账号使用所需 DML 权限。 |
| 6. MySQL 提交后 ACK | PASS | 实际写入错误时没有成功 ACK，部分写入回滚，重传可正常入库。 |
| 7. 批次幂等 | PASS | 同 ID 原文重复确认，SHA-256 不同判冲突，并发重传只提交一个批次。 |
| 8. SQLite → MySQL | PASS | 临时库执行迁移演练，验证备份、断点续传、重复执行和逐行核对。 |
| 9. ECS 部署 | WARNING | Python 3.12、systemd 环境模板、Nginx HTTPS、日志分流就绪，实际 Linux 发行版和现场网络待验。 |
| 10. RDS 连接准备 | WARNING | 私网、白名单、账号、版本门槛、证书链校验可配置，目标 RDS 未提供。 |
| 11. API 和页面兼容 | PASS | 保留设备状态、有效值、GPS、历史、导出和推送接口；30 秒轮询；无设备 UTC 时使用本次启动设备计时。确认 WGS84 时可手动打开地图。 |
| 12. ECS 公网地址变更 | PASS | DTU 指向新地址并核对监听、防火墙和安全组。若网页使用域名，同时切换其 DNS。设备 JSON 协议可沿用。 |
| 13. RDS 实例变更 | PASS | 调整 RDS 地址、凭据、TLS 与私网授权，切换前准备数据迁移。设备端继续使用原 TCP 服务接口。 |
| 异常恢复 | PASS | MySQL 被断开和重启、池回收、新进程读取历史、事务失败、设备半包断开及非法 JSON 均已演练。 |
| 数据备份 | PASS | 本机 SQLite 一致性备份和隔离迁移演练通过；RDS 的备份策略与恢复演练待实际实例。 |
| 生产上线 | BLOCKED | 待确认 ECS/RDS 实例和私网，完成 HTTPS、RDS TLS、现场 DTU 长帧／GPS／ACK 与连续运行测试。 |

验证范围为本地独立 MySQL、临时 SQLite 和历史 SQLite 副本。原 SQLite 只读审计，共 4931 批、24212 条测量。服务端 62 项 Python 测试、前端 Node 回归和依赖检查全部通过。资料可用于准备目标环境，现场切换按 [上线清单](aliyun_cloud_deployment_checklist.md) 执行。

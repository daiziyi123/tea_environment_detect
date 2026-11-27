# 阿里云正式上线清单

- [ ] 确定 ECS 地域、Linux 发行版、运维来源和业务域名。
- [ ] 确定 RDS MySQL 实际版本、规格和备份策略。
- [ ] 准备 ECS 实例，确认 Python 3.12、systemd 和 Nginx。
- [ ] 准备 RDS 实例及测试环境。
- [ ] 将 ECS 与 RDS 配入同一地域、同 VPC，确认内网地址与路由。
- [ ] 为 ECS 私网 IP 或适用的安全组配置 RDS 白名单。
- [ ] 以授权账号创建数据库和表，给独立应用账号授予必要 DML。
- [ ] 安装 TCP 接收和 V1.0 解析依赖，确认现有设备接入端口。
- [ ] 部署 HTTP API 和 WebSocket，先在回环地址验证。
- [ ] 冻结 SQLite 历史快照，做目标备份，迁移并核对数据。
- [ ] 安装 systemd 单实例服务，验证重启、停机和日志轮转。
- [ ] 配置 ECS 安全组及系统防火墙，放行设备 TCP 和网页 HTTPS，限制运维来源。
- [ ] 配置域名、HTTPS 和 RDS TLS，测试证书链与域名。
- [ ] 按现场流程调整 DTU 目标地址和端口，核对 GPS 原上报配置。
- [ ] 实测较长 V1.0 批次、提交 ACK、重传去重、GPS、接收时间及设备计时。
- [ ] 网页切换到云端域名，回归看板、历史、导出和推送。
- [ ] 持续运行，验证 20／45 分钟状态、异常恢复和重启后数据。
- [ ] 固定备份保留和恢复操作人，演练恢复至隔离目标。

关联文档 [数据库架构](database_architecture_mysql.md) · [ECS](aliyun_ecs_deployment.md) · [RDS](aliyun_rds_mysql_deployment.md) · [SQLite 迁移](sqlite_to_mysql_migration.md) · [验收状态](cloud_migration_readiness.md)。

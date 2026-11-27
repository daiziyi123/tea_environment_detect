# 阿里云 RDS MySQL 部署

## 实例、网络和账户

确认实际 MySQL 版本与实例规格。后端启动时查询 `SELECT VERSION()`，兼容基线为 MySQL 5.7.9，真实集成用 MySQL Community 8.4.7 通过。目标 RDS 的版本、账户能力与运行参数需在测试实例核对。旧版本和跨区部署按目标环境复验。

让 ECS 与 RDS 位于同地域、同 VPC，使用 RDS 内网连接地址。将 ECS 私网 IP 加入 RDS 白名单，或在实际实例支持时绑定 ECS 安全组。MySQL 端口只作为 ECS 到 RDS 的内网服务端口。 [RDS 私网连接](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/use-a-client-or-cli-to-connect-to-an-apsaradb-rds-for-mysql-instance) [RDS 白名单](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/configure-an-ip-address-whitelist-for-an-apsaradb-rds-for-mysql-instance)

预先创建 utf8mb4 数据库。建表和迁移分别使用短期的授权账号，服务运行使用独立标准账号。仓储已在只授予所选 schema 的 SELECT、INSERT、UPDATE 权限下实测。以 RDS 实际支持的账号授权方式收敛权限。 [RDS MySQL 账号权限](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/account-permissions)

## 配置和建表

需要 `DB_BACKEND=mysql`、`MYSQL_HOST`、`MYSQL_PORT`、`MYSQL_DATABASE`、`MYSQL_USERNAME`、`MYSQL_PASSWORD`、`MYSQL_CHARSET=utf8mb4`。仅给部署进程和受权运维提供私有参数。生产 app 设置详见 [环境变量样例](../tea_sense_server/deploy/tea-sense.env.example)。

使用 RDS 管理员授权的临时建表账号，从受保护的环境文件导出 `MYSQL_*` 后执行以下命令。该命令检查目标版本并创建项目表。业务进程启动只检查 schema 与 InnoDB，无需 DDL 权限。

```sh
cd /opt/tea-sense
.venv/bin/python -m app.database --init-mysql
```

连接实际目标时可人工核对 `SELECT VERSION(), @@character_set_server, @@time_zone;`，检查 InnoDB 与服务账号权限。应用代码将时间显式转换为 UTC 存入 DATETIME(3)。

## TLS 和备份

在目标 RDS 启用服务器 SSL，下载对应证书链并把其受保护的本地路径设置为 `MYSQL_SSL_CA`。PyMySQL 使用该链验证证书和连接主机名。使用证书覆盖的内网 DNS 名，切换后核对连接加密和域名匹配。 [RDS MySQL SSL 与 CA](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/configure-a-cloud-certificate-to-enable-ssl-encryption)

正式导入前做目标库快照；开启自动数据与日志备份，按保留期限演练恢复到独立实例。原始上报含鉴权字段，备份、数据库及下载物按私密数据管理。RDS 替换涉及新内网地址、账户、CA 和授权以及必要的数据迁移，设备仍使用同一 TCP 应用接口。 [RDS MySQL 备份导览](https://www.alibabacloud.com/help/en/rds/apsaradb-rds-for-mysql/backup-guide)

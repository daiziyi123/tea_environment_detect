# 阿里云 ECS 部署

## 环境与进程

目标是可运行 Python 3.12、systemd 和 Nginx 的 Linux ECS。实际发行版待确认。Ubuntu/Debian 系使用 `apt`，Alibaba Cloud Linux 或兼容的 RPM 系使用 `dnf` 或发行版提供的包管理器。核对发行版仓库是否提供 Python 3.12 与 venv 模块，凭部署机器结果选择安装方式。

保留一个 Uvicorn 进程，内含 TCP 接收、HTTP API 和进程内 WebSocket 通知。启动时只接管一个设备监听端口。继续使用单 worker，生产启动使用 systemd 自带重启机制。关闭时先停止接收并收尾连接，再释放连接池。

## 目录和启动

| 用途 | 路径 |
| --- | --- |
| 应用代码和虚拟环境 | `/opt/tea-sense`、`/opt/tea-sense/.venv` |
| 私有环境文件 | `/etc/tea-sense/tea-sense.env` |
| 本地状态目录 | `/var/lib/tea-sense` |
| 日志目录 | `/var/log/tea-sense` |

将 `tea_sense_server` 内容部署到应用目录，创建系统用户和组 `tea-sense` 并给其读取代码权限。使用 Python 3.12 安装依赖。

```sh
cd /opt/tea-sense
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

参考 [生产环境变量样例](../tea_sense_server/deploy/tea-sense.env.example) 将配置存放到受保护的环境文件，建议 `root:root`、模式 `0600`，由 systemd 读取。安装 [systemd 模板](../tea_sense_server/deploy/tea-sense.service) 到 `/etc/systemd/system/tea-sense.service`。管理员完成 RDS 初始化与导入后再启服。

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now tea-sense
sudo systemctl status tea-sense
sudo journalctl -u tea-sense -n 100 --no-pager
curl --fail http://127.0.0.1:8000/healthz
```

配置更新后使用 `sudo systemctl restart tea-sense`。部署前运行 `systemd-analyze verify /etc/systemd/system/tea-sense.service`，核对路径、进程权限、HTTP 健康检查和实际 API 数据。`/healthz` 用于检查进程，鉴权后的 `/api/overview` 用于确认数据库可读。

## 网络和日志

| 端口 | 用途与访问 |
| --- | --- |
| TCP 9000 | 当前设备接入端口，配置前核对现场 DTU 的现有映射。ECS 安全组和系统防火墙按真实接入来源放行。 |
| TCP 443／80 | Nginx HTTPS 与重定向。部署域名和证书后用 `nginx -t` 检查模板。 |
| TCP 22 | 如果采用 SSH，仅向运维来源放行。 |
| TCP 8000 | Python HTTP 仅监听 ECS 回环地址，由 Nginx 代理。 |
| TCP 3306 | ECS 到 RDS 的私网连接，仅允许授权应用节点。 |

配置 [Nginx 模板](../tea_sense_server/deploy/nginx.conf) 的域名与证书路径，保持 `/ws` 升级头。DTU 使用已冻结的普通 TCP 接口直接连接 Python，设备接入来源由安全组和现场网络约束。 [阿里云 ECS 安全组](https://www.alibabacloud.com/help/en/ecs/user-guide/start-using-security-groups) [Nginx WebSocket 代理](https://nginx.org/en/docs/http/websocket.html)

应用日志分为 `tcp_server.log`、`telemetry.log`、`gps.log`、`database.log`、`api.log` 与 `error.log`。文件达到 5 MiB 自动轮转，每类保留 5 个归档。可通过日志目录和 journal 排查。环境文件、数据库备份及原始报文仅保存在受保护位置。

正式切换之前，使用现场 DTU 验证 V1.0 TCP 长帧、ACK 回传、GPS 独立上报以及安全组来源限制。当前模板在本地审查，目标 ECS 的系统版本、域名和证书为待定项。

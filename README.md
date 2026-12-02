# Mini Program Supervisor

本机运维看板：磁盘/内存/负载、Docker 容器与镜像 SHA、三套环境 `APP_VERSION`、生产库表行数（只读），网络安全面板（SSH 登录记录、公私钥状态、可疑注入/插件启发式扫描），以及 **Test 环境压测控制台**（`/loadtest`：实时折线图 + 可控并发/RPS + 自动熔断）。

## 启动

```bash
/data/mini_program/supervisor/setup.sh
```

`setup.sh` 会：

- 从 `production.env` 同步只读库账号到 `supervisor.env`
- 用本机 Clash 代理（默认 `http://127.0.0.1:7892`）拉取 `python` 基础镜像
- Dockerfile 内 `pip` / `apt` 走腾讯云镜像加速
- 启用 `tech.ji-psy.com` nginx 反代并尽量申请 TLS

或手动：

```bash
cp supervisor.env.example supervisor.env   # 编辑 SUPERVISOR_TOKEN、DB_*
chmod 600 supervisor.env
# 慢网时：
HTTP_PROXY=http://127.0.0.1:7892 HTTPS_PROXY=http://127.0.0.1:7892 docker pull python:3.12-slim-bookworm
# 或：proxychains4 curl -I https://mirrors.cloud.tencent.com/pypi/simple/
./supervisor-compose.sh build
./supervisor-compose.sh up -d
```

## 访问

- 反代：`https://tech.ji-psy.com`
- 本机：`http://127.0.0.1:25000`
- 压测：`https://tech.ji-psy.com/loadtest` 或 `http://127.0.0.1:25000/loadtest`（仅 test：backend/admin/eap；CPU/内存/负载超阈自动停）
- 页面需填写 `SUPERVISOR_TOKEN`（请求头 `X-Supervisor-Token`）

令牌保存在 `supervisor.env`（`chmod 600`）。

## Nginx

配置：`nginx/tech.conf` → `127.0.0.1:25000`

```bash
sudo ln -sf /data/mini_program/supervisor/nginx/tech.conf /etc/nginx/sites-enabled/mini-supervisor-tech
sudo nginx -t && sudo systemctl reload nginx
```

首次 TLS：

```bash
sudo certbot certonly --webroot -w /var/www/certbot -d tech.ji-psy.com
```

## 安全说明

- 挂载 `/var/run/docker.sock` 用于列举容器/镜像，以及 Mini 栈启停
- 挂载 `/:/host:ro` 读取本机磁盘与 `/proc`（含 `auth.log`、`.ssh`、cron、systemd）
- 容器使用 `pid: host` + `privileged`，以便通过 `nsenter` 调用主机 `systemctl` 启停 corp 主机服务（local/dev/test；prod 禁止）
- 数据库连接仅执行 `SELECT`，不提供写接口
- `/api/metrics/security` 为只读启发式扫描，不会改主机配置或删文件
- 务必使用强随机 `SUPERVISOR_TOKEN`，勿提交 `supervisor.env`

## 常用命令

```bash
./supervisor-compose.sh ps
./supervisor-compose.sh logs -f supervisor
./supervisor-compose.sh restart supervisor
```

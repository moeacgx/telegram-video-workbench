# 隔离测试环境部署手册

Compose 项目固定为 `tvw-test`。默认启动 PostgreSQL、API、Agent、Bot 和 Web，另有一个成功后退出的 `migrate` 容器。`publish` 是站点、Bunny 和 R2 写入联调所需的可选发布进程。宿主机 Caddy 为测试域名签发证书，并把流量转给 Web 容器中的 Nginx。

## 部署前准备

- 准备专用 Linux 测试宿主机、Docker Engine、Compose v2 插件、BuildKit、Bash、curl、宿主机 Caddy 2。用 `docker info` 和 `docker compose version` 确认当前 Docker 上下文指向该测试机。FFmpeg 随 API 镜像安装，宿主机无需安装。
- 镜像构建和小样片冒烟可从 4 GiB 内存、20 GiB 可用磁盘起步。原片和兼容预览缓存默认分别允许 64 GiB 和 2 GiB。按拟使用的缓存配额为 `/var/lib/docker` 预留空间，另计数据库、附件和备份。测试量较小时可在环境文件里降低缓存配额。
- 宿主机需能访问 Docker Hub、Debian 软件源、npm 和 PyPI。启用外部联调后，还需能访问测试 Telegram、站点、Bunny 和 R2 服务。
- 把测试子域名 `A` 记录指向该测试宿主机的公网 IPv4。只有 IPv6 确认可达才配置 `AAAA`。开放给宿主机 Caddy 的 TCP `80` 和 `443`，供证书验证及站点访问。API 默认 `127.0.0.1:18787`，Web 默认 `127.0.0.1:18080`。PostgreSQL、Agent、Bot、发布进程和 Bot Unix 套接字只供容器使用。
- 用 `ss -ltn` 核对回环端口空闲。检查以下三条命令，确保目标主机没有另一个 `tvw-test` 项目。若用于升级，核对现有容器、卷和网络属于本套测试环境。

```sh
docker ps -a --filter label=com.docker.compose.project=tvw-test
docker volume ls --filter label=com.docker.compose.project=tvw-test
docker network ls --filter label=com.docker.compose.project=tvw-test
```

## 配置和启动

1. 进入项目根目录。执行 `umask 077`，再用 `cp -n deploy/test-env/.env.example deploy/test-env/.env` 建立环境文件。填入六个不同的随机数据库密码，核对各 DSN 用户名和密码对应。首次启动先用 `WVB_TELEGRAM_ENABLED=0`、`WVB_PUBLISH_ENABLED=0`。工作台认证只需独立随机的 `WVB_AUTH_SECRET`（至少 32 字节随机数据编码为十六进制），用于会话签名。管理员密码由站主在网页设置，禁止写入环境文件。仅当宿主代理覆盖 `X-Real-IP` 且 API 和 Web 端口只绑定回环时才设置 `WVB_AUTH_TRUST_WEB=1`，按实际客户端限流。
2. 在宿主机 Caddy 已启用的配置中导入本目录的 `Caddyfile`，或将其中站点块纳入现有管理配置。给 **Caddy 服务进程** 设置 `TVW_TEST_DOMAIN` 和与 `.env` 一致的 `WVB_WEB_PORT`。也可以直接在导入的配置中填写测试域名和回环 Web 端口。只修改测试域名的路由。Caddy 的证书存储必须可写、可持久化。
3. 从项目根目录启动。Compose 等待 PostgreSQL 最终 TCP 监听就绪，随后执行现有迁移和运行角色授权。迁移成功后启动 API，API 验证实际 schema 后再启动 Agent、Bot 和 Web。部署脚本会拉取缺失的 PostgreSQL 镜像、构建两套应用镜像、等待健康并运行验证。

   ```sh
   bash deploy/test-env/deploy.sh
   ```

4. 确认宿主机实际监听地址，再用 Caddy 管理命令校验并加载配置。以下为使用标准配置路径的示例，在与 Caddy 服务相同的环境变量下执行。`caddy reload` 面向已启动的 Caddy 服务，初装按宿主机服务管理方式启动。

   ```sh
   ss -ltn '( sport = :18787 or sport = :18080 )'
   caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
   caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
   ```

5. 用实际 `https://` 测试域名执行 `bash deploy/test-env/verify.sh deploy/test-env/.env "https://$TVW_TEST_DOMAIN"`。也可把环境文件路径和 HTTPS 地址作为 `deploy.sh` 的第一、第二个参数，在 Caddy 已配置时一起验收。验证脚本核对服务状态、应用数据库身份、迁移版本和校验、回环 HTTP、登录页和受保护的静态海报。提供 HTTPS 地址时还验证证书信任链、首页和 API 代理。

数据库初始化 SQL 只在空卷首次执行。已有测试卷的数据库密码修改需同步更新对应 PostgreSQL 角色及应用 DSN。迁移记录和 schema 由应用镜像验证。若初始化失败，先检查 `postgres` 日志和卷归属，再按下文决定保留数据还是删除测试卷重新初始化。

## 站主首次设置和在线改密

1. 升级至 `0024_admin_username` 前确认管理员表为空。迁移若发现已有管理员会停止，不能删除或覆盖已有凭据。
2. 首次设置向公网开放。打开 HTTPS 首页，填写用户名（1 至 64 个字符，区分大小写）和两次相同的密码（8 至 200 个字符），点击「创建管理员」。第一个成功提交的访客成为唯一管理员。数据库只保存用户名和 bcrypt 密码哈希。并发提交仅一个成功，此后设置永久关闭，重复提交返回 409。
3. 创建完成后使用用户名和密码登录。每个客户端在 60 秒内连续失败 5 次后须等待。登录会话有效期 12 小时，Cookie 使用 Secure、HttpOnly 和 SameSite=Strict。
4. 在顶部选择「修改密码」，输入当前密码并两次输入新密码，点击「保存新密码」。用户名不变，当前浏览器获得新会话，其他会话立即失效。「退出登录」撤销当前会话。

## 需要测试账号、权限和凭据的步骤

1. **工作台与 Telegram 用户登录。** 配置 Telegram 应用 ID/hash、Telegram 操作员令牌、API/Agent 共用的会话加密密钥和独立内部令牌，启用 Telegram 并执行部署脚本。通过 HTTPS 登录工作台，在「Telegram 账号」完成真实扫码或手机号、验证码及适用的两步验证。取得用户账号 ID 后填写 `WVB_TELEGRAM_ACCOUNT_ID`，并在 `WVB_SOURCES` 绑定实际测试来源。
2. **收片和 Bot。** 准备专用来源、论坛话题和中转频道。让测试用户可读来源、可向中转发帖。使用 BotFather 创建测试 Bot，配置独立会话密钥、内部令牌、Bot token、私聊发送者白名单和中转频道 ID，向 Bot 授予实际需要的发帖、读回和编辑权限。重跑部署脚本后，用测试视频分别验收来源收片、私聊 Bot 和直接向中转投片。用 PostgreSQL 回执核对实际中转消息，实测原片缓存与预览，检查权限拒绝和未授权发送者反馈。健康检查只验证工作进程存活及其数据库连接，Telegram 在线状态以应用的真实心跳和操作结果为准。
3. **站点、Bunny 和 R2。** 先填写隔离站点地址、目录读取令牌、受限脚本写入令牌、独立 Bunny Stream 测试库及相应权限密钥、私有 R2 原片桶和限定桶权限的密钥。需要图片路线时，另配测试图片桶与 HTTPS 展示域名。R2 账户 ID 决定 S3 端点，Bunny Stream 库 ID 决定实际视频库。站端按 [部署说明](../../docs/deploy.md) 验收草稿、逐集下载、公开、写入屏障与适用的图片路线。交付与实际目标绑定且仍有效的能力验收文件，放入 `publication-evidence/` 并允许容器 UID `10001` 读取，填写容器路径 `WVB_SITE_PUBLICATION_EVIDENCE_FILE`。
4. **开放发布验收。** 只有拿到测试目标和能力验收文件后，设置 `COMPOSE_PROFILES=publish`、`WVB_PUBLISH_ENABLED=1`，再次运行部署脚本。用专用测试素材核对原片大小和 SHA-256、发布预检、初次草稿、逐集下载、Bunny 上传和最终显式批准公开，保存实际回执。发布进程健康仅表示进程与数据库连接可用，实际能力查看 `/api/publish/capability` 与业务回执。

## 停止、卸载和回滚

以下命令在项目根目录执行。`--profile publish` 将可选服务纳入项目处理范围。若部署使用其他环境文件，显式替换 `--env-file` 路径。先核对项目标签和卷列表，确保指向该测试栈。

```sh
tvw() { docker compose -p tvw-test --env-file deploy/test-env/.env -f deploy/test-env/docker-compose.test.yml --profile publish "$@"; }

# 停止测试栈，保留容器与数据。恢复可运行 deploy.sh。
tvw stop

# 移除测试栈容器与网络，保留数据卷。
tvw down

# 仅在确认可丢弃本测试栈的数据库、附件与缓存后，移除项目卷。
tvw down --volumes

# 确认本项目范围的资源状态。
docker ps -a --filter label=com.docker.compose.project=tvw-test
docker volume ls --filter label=com.docker.compose.project=tvw-test
docker network ls --filter label=com.docker.compose.project=tvw-test
```

下线域名时，从 Caddy 移除该测试站点的导入并校验、重载配置，再按测试安排移除测试 DNS 记录。

每次升级前备份 PostgreSQL、附件、原片以及会话密钥，并把上一版同一对 API/Web 镜像另设专用标签。若数据库没有升级或已恢复到上一版备份，将 `.env` 恢复到相应配置，把 `TVW_API_IMAGE` 和 `TVW_WEB_IMAGE` 指向上一版镜像，并把 `COMPOSE_PROFILES` 恢复为该版实际启用的配置。若上一版未启用发布，先运行 `tvw stop publish` 停止可能残留的发布进程。系统没有向下迁移入口，数据库升级后应先停写并恢复与旧镜像匹配的备份，或经确认用空的测试卷重新初始化。回滚时保留待核对的原资源与回执。

```sh
docker compose -p tvw-test --env-file deploy/test-env/.env -f deploy/test-env/docker-compose.test.yml up -d --no-build --pull never --wait --wait-timeout 120
bash deploy/test-env/verify.sh
```

## 已部署实例：netcup-okamoto（2026-12-12）

- 宿主：CloudSSH 入口 41（冈本美国rs2000，152.53.53.142）。bundle 位于 `/home/docker/tvw-test`，环境文件 `/home/docker/tvw-test/deploy/test-env/.env`（`chmod 600`，全部随机生成，Telegram/站点/Bunny/R2 均未配置）。
- Compose 项目 `tvw-test`；独立网络 `backend`/`frontend`/`edge`；独立卷 `db-data`、`attachments`、`media`、`compat-previews`、`bot-socket`、`tls-data`、`tls-config`。与宿主上既有容器不共享任何网络或卷。
- 宿主没有 Caddy 二进制。HTTPS 由容器 `caddy` 以内部自签 CA（`tls internal`）提供，只绑定回环；公网入口另由宿主既有 Nginx 新增**一个** vhost 承担（见下节），未改动任何既有站点或面板配置。

### 内存上限（硬限制）

| 服务 | mem_limit | memswap_limit | 说明 |
| --- | --- | --- | --- |
| postgres | 512M | 512M | `shared_buffers=128MB`、`max_connections=25`、`work_mem=2MB`、`maintenance_work_mem=32MB` |
| api | 384M | 384M | uvicorn/ffmpeg 常驻 |
| agent | 256M | 256M | Telegram Agent（当前未配置，空闲） |
| bot | 256M | 256M | Telegram Bot（当前未配置，空闲） |
| web | 64M | 64M | Nginx 静态 SPA |
| caddy | 64M | 64M | 回环内部 TLS 入口 |
| migrate | 384M | 384M | 一次性迁移容器，成功即退出 |

常驻服务合计 1536 MiB（即 1.5 GiB，含 Caddy），迁移容器只在启动时短暂存在。宿主本身无 swap，`memswap_limit` 与 `mem_limit` 同值使容器不依赖交换区，超出即由 cgroup 终止而不是拖垮宿主。
Web 前端构建在镜像阶段固定 `NODE_OPTIONS=--max-old-space-size=768`，并把 `api` 与 `web` 分两次顺序构建，避免并行构建把宿主机内存推过上限。

### 回环端口与 SSH 隧道

宿主只监听 `127.0.0.1`：API `18787`、Web `18080`、Caddy TLS `18443`。从本机建立隧道：

```sh
ssh -N -p 22122 \
  -L 18080:127.0.0.1:18080 \
  -L 18787:127.0.0.1:18787 \
  -L 18443:127.0.0.1:18443 \
  root@152.53.53.142
```

- 工作台（经 Caddy 的内部 TLS）：<https://localhost:18443>，证书为内部自签 CA，需把 Caddy 根证书导出后 `--cacert` 或手动信任。
- 工作台（回环 HTTP）：<http://127.0.0.1:18080>
- API 健康检查：<http://127.0.0.1:18787/healthz>

### 一键卸载

```sh
cd /home/docker/tvw-test && docker compose -p tvw-test --env-file deploy/test-env/.env -f deploy/test-env/docker-compose.test.yml down --volumes --remove-orphans
```

该命令只删除 `tvw-test` 项目的容器、网络与本项目卷；宿主上既有服务不受影响。

### 实测记录

- 预部署前连续采样宿主 `MemAvailable`：3270 MiB、3257 MiB、3253 MiB（门限 2.8 GiB，通过）。部署后三次采样为 2858 MiB、2832 MiB、2829 MiB，差额主要来自构建读取的镜像层页缓存，可回收。
- 六个常驻容器实测合计约 294 MiB（caddy 20.3、web 8.2、bot 71.7、agent 72.0、api 85.2、postgres 36.3 MiB），全部低于硬上限，`OOMKilled=false`、`RestartCount=0`；cgroup v2 `memory.max` 与 `docker inspect` 的上限一致。
- 迁移：20 项迁移全部执行，`PostgreSQL 17.12 / workbench / wvb_api，33 张表，20 项迁移，最新 0021_original_recovery_evidence`。
- 部署后 `ss -ltn` 确认 18080、18787、18443 只监听 `127.0.0.1`；宿主上既有 21 个容器的 ID、启动时间与重启次数均未变化。

### 公网入口：bielaozai.boxmoe.eu.org（2026-12-12）

宿主 `80/443` 由面板 Nginx（`/www/server/nginx/sbin/nginx`，master pid 910）持有，因此公网入口采用“新增一个 vhost”的方式，不改动面板配置、不改动任何既有站点。

| 项 | 位置 |
| --- | --- |
| vhost（唯一新增文件） | `/www/server/panel/vhost/nginx/bielaozai.boxmoe.eu.org.conf` |
| 证书（Let's Encrypt） | `/home/docker/tvw-test/letsencrypt/live/bielaozai.boxmoe.eu.org/{fullchain,privkey}.pem` |
| ACME webroot | `/www/wwwroot/bielaozai.boxmoe.eu.org` |
| 续期脚本 | `/home/docker/tvw-test/renew-cert.sh`（`chmod 700`） |
| 续期 cron | `/etc/cron.d/tvw-test-cert`（每日 04:17 UTC，容器化 certbot + `nginx -s reload`） |
| 改动前快照 | `/home/docker/tvw-test/backups/nginx-20261212T092137Z/`（`nginx -T` 全文与 vhost md5） |

- 路由：`https://bielaozai.boxmoe.eu.org/` → `127.0.0.1:18080`（web 容器，由它再转发 `/api/` 到 api）；`/healthz` 直连 `127.0.0.1:18787`；`/internal*` 返回 404。`http://` 一律 301 到 https，并带 HSTS。
- 容器内 Caddy 不参与公网链路（避免重复终止 TLS），继续只服务回环 `18443` 的内部自签入口。
- 前端全部使用相对路径。管理员 Cookie 由 API 设置，测试栈固定启用 `WVB_AUTH_COOKIE_SECURE=1`。`web` 丢弃 `X-Forwarded-*` 并传递宿主代理覆盖的 `X-Real-IP`。
- 端口暴露：只复用宿主既有 `80/443`；栈自身仍是 `127.0.0.1:18080`、`127.0.0.1:18787`、`127.0.0.1:18443`。
- 卸载公网入口：删除 vhost 文件与 `/etc/cron.d/tvw-test-cert`，`nginx -t && nginx -s reload`；证书目录与 `letsencrypt` 可按需一并删除。栈本身仍用上一节的一键卸载。

首次部署实测（2026-12-12）：证书 `CN=bielaozai.boxmoe.eu.org`，签发者 `Let's Encrypt CN=YE2`，有效期 2026-12-12 → 2027-03-12，Windows 证书链校验 `ChainValid: True`。外网 `https` 200、`http` 301、`/healthz` 200。升级后通过 `/api/auth/bootstrap` 查看首次设置和会话状态。

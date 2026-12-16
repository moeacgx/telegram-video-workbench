# 冬日剪辑台 · P0 保存链路（FastAPI + 自托管 PostgreSQL）

只负责一件事：把剪辑台里保存的草稿、分集、截图和上传的海报落到自托管 PostgreSQL 与不可变附件目录，
让另一个服务实例能把同一份草稿读回来。浏览器缓存不算保存；写失败必须暴露失败原因。

## 目录

```
server/
  app/config.py       环境变量与设置（没有 SQLite 兜底）
  app/db.py           连接（autocommit + dict_row）
  app/migrate.py      独立的一次性迁移器（python -m app.migrate）
  app/drafts.py       草稿文档结构（对齐 src/model.ts）与行映射
  app/attachments.py  内容寻址的不可变附件
  app/store.py        PostgreSQL 访问，写入带乐观版本校验
  app/main.py         HTTP API 与可选静态站点挂载
  migrations/0001_init.sql
  tests/              本轮测试
  compose.yaml        db + 一次性 migrate + api
  Dockerfile
```

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `WVB_DATABASE_URL` | 必填。`postgresql://user:pass@host:5432/db`。未设置时启动直接报错，不会退回 SQLite。 |
| `WVB_ATTACHMENT_DIR` | 附件目录，默认 `./data/attachments`。 |
| `WVB_STATIC_DIR` | 可选。指向构建好的 `dist/` 时，API 顺带把离线样机作为站点提供。 |
| `WVB_DB_PASSWORD` | 仅 compose 用；不设置时使用演示口令，正式部署请自行替换。 |
| `WVB_SESSION_KEYS` | 会话密钥集，`版本:base64` 逗号分隔；只在读写 Telegram 会话时需要，缺失即明确报错。 |
| `WVB_SESSION_KEY_ACTIVE` | 可选，新写入使用的密钥版本；默认取密钥集最后一个。 |
| `WVB_SOURCES` | 服务端授权的来源列表，内联 JSON 数组。客户端只能按这里登记过的 `id` 请求，不能自己指定群或会话。 |
| `WVB_SOURCES_FILE` | 同上，改为读取一个 JSON 文件；两个都设时以 `WVB_SOURCES` 为准。 |

## 运行（Docker，需自行执行）

```bash
cd server
docker compose up -d db                      # 起 PostgreSQL，数据在自己的卷 db-data 上
docker compose run --rm migrate              # 一次性迁移，失败就不会往下走
docker compose up -d api                     # api 等到 migrate 成功后才启动
curl -s http://127.0.0.1:8787/api/health     # {"mode":"server","database":"ok","schema":"0001_init",...}
```

`api` 服务只有在 `migrate` 以 0 退出后才启动；数据库结构版本与迁移文件不一致时，
`/api/health` 返回 503，所有写入接口也返回 503 并说明“本次未执行”。

## 不用 Docker 时

```bash
export WVB_DATABASE_URL=postgresql://workbench:pw@127.0.0.1:55432/workbench
python -m app.migrate
uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8787
```

## 重启与迁移的一致性

- 迁移是一个独立步骤，不是服务启动的一部分：重启 `api` 不会重跑迁移，也不会改动数据。
- 已执行的迁移记录在 `schema_migrations(version, checksum)`。要改表结构就新增 `0002_xxx.sql`；
  改动已执行的旧文件会被拒绝（校验值不一致），避免同一版本在库里出现两种结构。
- 迁移器用 `pg_advisory_lock` 串行化，两个实例同时启动也不会重复执行。
- 重启后新实例读同一份草稿：`GET /api/drafts/collection`，返回的 `version` 是保存时的版本号。

## Telegram 会话密文存储（0002）

本工作台自己授权产生的用户与 Bot StringSession 只以密文落库（表 `account_sessions`，追加迁移 `0002_account_sessions.sql`；0001 不变）。

- 算法：`cryptography` 的 AES-256-GCM，每条 12 字节随机 nonce；身份 `user:<id>` / `bot:<id>` 作为附加认证数据，密文换到别的账号上无法解开。表上的 CHECK 也要求 `account_key = kind:telegram_id`。
- 密钥：独立注入，不进数据库、不进镜像。`WVB_SESSION_KEYS=v1:<base64 32 字节>,v2:<…>`，`WVB_SESSION_KEY_ACTIVE=v2`（不设则取最后一个）。每行记录 `key_version`，轮换时旧版本密钥保留到所有行重新加密完。
  生成：`python -c "import os,base64;print('v1:'+base64.urlsafe_b64encode(os.urandom(32)).decode())"`
- 失败一律明确：密钥未注入、长度或格式不对、缺少记录所需的版本、密钥不符、密文或 nonce 被改、身份不符，都抛出错误，不返回空值也不返回乱码；错误信息不含密钥或会话内容。
- 工作台的「Telegram 账号」使用手机号、验证码和可选的两步验证。登录成功仅返回 Telegram 账号 ID，StringSession 在服务端加密保存。会话代码见 `app/session_crypto.py`、`app/sessions.py`，部署变量和验收步骤见 [Docker 部署说明](../docs/deploy.md)。

## 论坛话题（只读）

先选超级群组、再选群内话题，取数全部在服务端完成：客户端只能按来源 `id` 请求，不能传群 ID、账号或会话。

- 来源由服务端配置决定（`WVB_SOURCES` / `WVB_SOURCES_FILE`），每项形如
  `{"id":"g-winter","kind":"group","name":"冬日外景","peer":-1001234567890,"account":"user:7200000001","forum":true}`。
  未登记的 `id` 返回 404；`kind` 为 `channel` 或该群没开论坛话题时不发任何请求，直接按「没有话题」处理。
- 话题身份是 `(群 ID, message_thread_id)`：两个群可以各有一个「雪景」，互不影响；改名不会改变 ID。
- 分页：走 `messages.getForumTopics` 的游标（`offset_date` / `offset_id` / `offset_topic`），逐页取完再按 ID 去重；同一页全是旧话题时结束遍历。Telegram Bot API 没有列话题的接口，所以必须用已授权的**用户**账号。
- 刷新与缓存：按群与绑定账号缓存，默认 300 秒内复用。`?refresh=true` 强制重新读。
- 失败分四类，前端分别显示：`no_account`（未接入账号，503）、`no_permission`（无读取权限，403）、`rate_limited`（限流，429，带 `retryAfter`）、`error`（可重试，502）。**权限丢失会立即清掉该群缓存**，绝不会拿旧列表冒充；可重试错误保留上次列表但标 `stale: true`，界面会说明「可能已过期」。
- 启用 `WVB_TELEGRAM_ENABLED=1` 后，话题接口需要工作台操作员登录，使用来源绑定的加密用户会话读取指定群组，并与采集进程共用账号访问锁。模拟分页可参考 `tests/fake_forum.py`。

## Telegram 收片任务（0008）

任务通过 `POST /api/telegram/jobs` 提交，`GET /api/telegram/jobs/{id}` 返回消息级进度和回执。PostgreSQL 保存领取令牌、租期、任务状态和回执。过期令牌无法续租、完成或开始新的投递。重新领取时，已开始的投递先查询中转频道；有回执证据才确认送达，未找到证据则保留 `needs_reconcile`。Bot 私聊使用同一素材库去重，并在结果不明时保留原素材和待对账回执。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 数据库可用且结构版本正确才返回 200 |
| GET | `/api/sources` | 已配置来源（`id` / `kind` / `name` / `topics` / `account`），不含群 ID 与会话 |
| GET | `/api/sources/{id}/topics` | 只读话题；`?refresh=true` 跳过缓存。状态见上 |
| POST | `/api/attachments` | 上传一张图片，返回 `{id, sha256, size, mediaType, url}`；内容寻址、只读、可重复上传 |
| GET | `/api/attachments/{id}.{ext}` | 不可变缓存（`immutable` + ETag） |
| GET | `/api/drafts` | 槽位与版本列表 |
| GET | `/api/drafts/{slot}` | `collection` 或 `single:<素材ID>` |
| PUT | `/api/drafts/{slot}` | 带 `baseVersion` 的乐观保存；版本不符返回 409 和 `currentVersion` |
| DELETE | `/api/drafts` | 清空草稿（样机里的“重新试用”），附件保留 |

## 测试

### 推送设置

操作员登录后，`GET /api/push/metadata` 返回站点目录。默认使用本地模拟数据；设置 `WVB_SITE_BASE_URL`（HTTPS 站点源地址）与 `WVB_SITE_SCRIPT_TOKEN` 后，服务端读取该站 `GET /api/script/meta`。目录失败返回 502；空目录仍返回 200。未修改的维度省略，取消全部选择的维度传 `[]`。

迁移 `0006_push_settings` 保存草稿勾选和路由网红，并按 Bunny 库与人物 ID 保存目录映射。`0007_bunny_directory` 保存模拟环境创建的目录。默认使用 `mock-library`；服务端可通过 `WVB_BUNNY_LIBRARY` 和 `WVB_BUNNY_ACCESS_KEY` 接入 Bunny Stream 目录接口。下列接口均需操作员登录：

| 接口 | 行为 |
| --- | --- |
| `GET /api/push/bunny/collections` | 拉取完整目录，返回名称与 UUID；失败返回 502，空目录返回 200 与空数组。 |
| `POST /api/push/bunny/collections/match/{person_id}` | 重拉并保存匹配结果。先保留仍存在的绑定；名称去掉首尾空白并做 NFC 归一化后，只有唯一的完全同名目录才自动绑定。重名需手选。 |
| `POST /api/push/bunny/collections/{person_id}` | 无可用同名匹配时按人物名建目录并绑定；多个同名时拒绝建重复目录。 |
| `PUT /api/push/bunny/collections/{person_id}` | 手动兜底，从目录列表中指定 UUID。 |
| `POST /api/push/bunny/simulate/{slot}` | 根据已保存草稿的 `version` 重新解析目录，模拟各分集上传，返回站点载荷。 |

已确认的发布任务固定使用确认时的目录；没有有效目录时不会选择默认目录。浏览器预览使用本地样例目录和本机绑定数据。真实客户端在本次验收中未连接。

### 正式发布任务

在编辑台保存作品后，从「发布任务」确认版本。`POST /api/publish/{work_id}/{version}/confirm` 将这一版的快照、媒体引用和步骤写入 PostgreSQL，重复提交返回同一个任务。`GET /api/publish/{work_id}` 返回作品最近一次确认的版本及逐集状态。`POST /api/publish/{work_id}/{version}/public` 记录对冻结版本的公开授权，要求站点确认草稿、图序和各集下载登记均已就绪。三个接口均需操作员登录。

Compose 的独立 `publish` 进程通过 `python -m app.publish_entry` 运行。API 和进程需要一致的 `WVB_PUBLISH_ENABLED=1`、站点 HTTPS 地址与脚本令牌、Bunny 库与上传密钥、`WVB_R2_ACCOUNT`、`WVB_R2_KEY_ID`、`WVB_R2_SECRET_KEY`、`WVB_R2_DOWNLOAD_BUCKET`。R2 图片另外使用 `WVB_R2_IMAGE_BUCKET` 和 `WVB_R2_IMAGE_DOMAIN`。原片从 `WVB_MEDIA_CACHE_DIR/<素材 UUID>.<视频扩展名>` 读取，站点图片从附件存储读取。系统默认和作品覆盖决定图片去向，服务端配置决定 R2 桶和域名。

部署前需核实目标站点的来源键查回、图片图序读回、分集下载登记、公开读回及适用的 URL 图路由，再为 API 与发布进程接入相同的站点能力。当前默认在站点合同未确认时保留等待状态。已开始但结果不确定的外部写入先对账，确认后续办。源内容更新日保留在发布快照和工作台。

### 运行测试

```bash
cd server
python -m pytest -q          # 无需数据库：文档结构、映射、附件、迁移发现、HTTP 拒绝语义
```

数据库用例默认跳过。要实跑，先准备一个**可丢弃的** PostgreSQL，再指向它：

```bash
WVB_TEST_DATABASE_URL=postgresql://workbench:pw@127.0.0.1:55432/workbench_test python -m pytest -q -m db
```

这些用例会清空 `drafts` 表并执行迁移，切勿指向有数据的库。

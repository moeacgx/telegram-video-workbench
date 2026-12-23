# Docker 部署与 Telegram 验收

在项目根目录运行。需要 Docker Compose v2、可访问镜像和依赖仓库的构建环境。服务仅绑定宿主机回环地址；远程操作使用受限 HTTPS 反向代理或 SSH 隧道。

## A. 构建与启动顺序

从 `server/.env.example` 创建自己的环境文件，并通过 `--env-file` 指定。`WVB_DB_PASSWORD` 只交给 PostgreSQL 初始化账号。另为迁移和四个运行进程配置独立连接串，先按下文配置角色。`WVB_WEB_PORT` 默认 8080。备份数据库卷、附件卷、原片卷与加密密钥，升级时保留这些卷。下列启动命令适用于角色和权限已配置的部署。

```sh
docker compose --env-file server/.env -f server/compose.yaml config --quiet
docker compose --env-file server/.env -f server/compose.yaml build
docker compose --env-file server/.env -f server/compose.yaml up -d
docker compose --env-file server/.env -f server/compose.yaml ps -a
```

首次部署可先单独启动 `postgres`。创建角色后运行一次 `migrate` 服务，再授予下文列出的权限，最后启动运行进程。切换旧库时先完成下文的所有权交接。后续部署中，Compose 等待迁移容器成功退出。API 的 `/healthz` 检查库结构，成功后启动 agent、bot 和 web。收片队列和投递标记要求迁移 `0008_telegram_jobs`，历史待定回执按可能已发送处理。Telegram 未启用时，Agent 和 Bot 保持空闲。启用后，两者先用各自令牌验证内部心跳，经确认才开始工作。缺失或无效配置会输出变量名或失败状态码。进入 API 容器执行 `ffmpeg -version` 核对版本。

`0009_original_cache` 在送达回执提交时为视频登记原片任务。Compose 把同一个 `media` 卷挂到 agent、API 和 publish 的 `/data/media`。Agent 下载，0034 起 API 需要读写权限以执行管理员确认的原片清理，publish 只读。卷需要支持同目录硬链接、文件锁和原子重命名。缓存核验支持 MP4、MOV、WebM 和 Matroska 容器，核验后使用素材 UUID 与视频扩展名作为最终文件名。

原片缓存默认配额为 64 GiB，可用 `WVB_ORIGINAL_CACHE_MAX_BYTES` 设置。开始下载前检查现有文件与本次完整下载的总大小。配额不足时，原片任务报错并保留已保存的原片。中转消息定位和发布回执本身无法证明副本当前可恢复，原片无自动删除入口。

`/data/compat-previews` 默认配额为 2 GiB，可用 `WVB_COMPAT_CACHE_MAX_BYTES` 设置。准备代理时才检查回收。保留近一小时用过的代理、正在取流的代理、未完成任务引用的素材对应的代理，以及无法用当前原片重新生成的代理。可重建的空闲代理优先回收最久未访问的一批，超过七天也会进入候选。受保护文件占满配额时，新的代理准备会返回空间不足。

兼容预览使用独立的 `compat-previews` 卷，只有 API 以 UID/GID `10001:10001` 读写 `/data/compat-previews`。预览通过 Web 的宿主机回环端口和工作台会话访问。Nginx 对原片和兼容视频关闭代理缓冲，转发 Range 响应。

## B. 部署环境变量

| 变量 | 用途 |
| --- | --- |
| `WVB_OPERATOR_COOKIE_SECURE` | 生产 HTTPS 设 `1`，强制操作员 Cookie 带 `Secure`。本机回环 HTTP 预览填 `0` |
| `WVB_TELEGRAM_ENABLED` | 设为 `1` 才允许 Telegram 连接 |
| `WVB_TELEGRAM_API_ID`, `WVB_TELEGRAM_API_HASH` | Telegram 应用凭据 |
| `WVB_SESSION_KEYS`, `WVB_SESSION_KEY_ACTIVE` | API 和 Agent 使用的用户会话加密钥匙串与活动版本（格式见 `app/session_crypto.py`） |
| `WVB_BOT_SESSION_KEYS`, `WVB_BOT_SESSION_KEY_ACTIVE` | Bot 独立的会话加密钥匙串与活动版本 |
| `WVB_TELEGRAM_OPERATOR_TOKEN` | 登录与任务 API 的 Bearer token |
| `WVB_OPERATOR_TOKEN` | 工作台操作员令牌，用于素材、预览及正式话题接口。浏览器通过工作台登录取得 HttpOnly Cookie |
| `WVB_TELEGRAM_AGENT_INTERNAL_TOKEN` | API 和 Agent 持有，允许 Agent 心跳及领取、续期和完成收片任务 |
| `WVB_TELEGRAM_BOT_INTERNAL_TOKEN` | API 和 Bot 持有，只允许 Bot 心跳。私聊收片和中转更新仍通过 Bot 的数据库角色写入 |
| `WVB_TELEGRAM_ACCOUNT_ID` | 中转历史核对账号，也是原片「自动」中的用户回退账号。来源采集按 `WVB_SOURCES` 的各来源绑定账号执行 |
| `WVB_TELEGRAM_RELAY` | 中转频道的 `-100…` 标记 ID |
| `WVB_SOURCES` | 来源 JSON 数组，包含 `id`、`name`、`kind`、`peer`、`account`（如 `user:<ID>`）。`peer` 须使用负数标记 ID（普通群 `-群ID`，超级群/频道 `-100…`）；论坛超级群组设 `forum:true`，可读取原片且允许复制的来源按需设 `allowCopy:true` |
| `WVB_TELEGRAM_BOT_TOKEN`, `WVB_TELEGRAM_BOT_SENDERS` | Bot token 和逗号分隔的私聊发送者 ID 白名单 |
| `WVB_SITE_METADATA_TOKEN`, `WVB_BUNNY_DIRECTORY_ACCESS_KEY` | 只交给 API，分别用于读取站点目录和管理 Bunny 目录 |
| `WVB_SITE_SCRIPT_TOKEN`, `WVB_BUNNY_ACCESS_KEY`, `WVB_R2_ACCOUNT`, `WVB_R2_KEY_ID`, `WVB_R2_SECRET_KEY` | 只交给发布进程。R2 凭据仅授予本部署使用的桶权限 |
| `WVB_SITE_PUBLICATION_EVIDENCE_FILE` | 发布容器内的站点部署验收文件路径。由部署覆盖配置将该文件只读挂载给发布进程，并允许 UID `10001` 读取 |

HTTPS 入口应在反向代理终止 TLS，并将公开的 HTTP 请求重定向到 HTTPS。外部代理指向 Compose 发布的回环端口。Nginx 去除转发头，容器中的 Uvicorn 禁用代理头，操作员 Cookie 只读取部署配置。`/internal` 路径仅在后端网络由工作进程调用。

升级时分别生成两个内部令牌，使用至少 16 个无空白的可打印 ASCII 字符，并确保两者与操作员令牌都不同。旧的 `WVB_TELEGRAM_INTERNAL_TOKEN` 已退役。Bot 密钥切换前，须另行迁移已有的 Bot 加密会话，使用原密钥解密后原位以独立密钥重新封装。也可以在确认后仅清理对应 Bot 的会话行，重启时由 Bot token 建立新会话。用户会话与其轮换版本继续由 API 和 Agent 共用。

「系统设置」保存服务器共用的中转原片读取通道，默认使用「自动」。自动优先使用配置的 Bot，读取失败时再尝试中转默认用户和该素材的来源绑定用户。每条通道都须核实当前中转消息和读取权限。指定用户或 Bot 时，失败原因会显示在预览和缓存任务中。已核验的本地缓存可继续复用。部署来源绑定、中转频道及 Bot 凭据使用上表的既有配置。

`0013_telegram_original_channel` 保存通道设置，并为 Bot 授予只读原片核验记录的列权限。Compose 通过 `bot-socket` 卷提供 Unix 套接字。`/run/wvb-bot` 由 UID `10001` 持有且权限为 `0700`。Bot 写入套接字，API 和 Agent 只读挂载。Web 和发布进程无此卷。Bot token、Bot 会话密钥及其媒体引用均留在服务端。

这里复用的是 MTProto Bot 会话。`channels.getMessages` 用于读取已有回执指定的频道消息，`upload.getFile` 用于按块读取其媒体。Bot 会话无法用 `messages.getHistory` 或 `messages.getDialogs` 补定位，`upload.getCdnFile` 仅对用户开放。Telegram 返回 CDN 重定向、当前文件引用失效、读取方法受限或无法定位消息时，指定 Bot 会展示原因。HTTP Bot API `getFile` 的公开服务下载上限为 20 MB，本实现使用 MTProto 的实际读取结果判断可用性。[频道消息](https://core.telegram.org/method/channels.getMessages) · [媒体读取](https://core.telegram.org/method/upload.getFile) · [频道历史](https://core.telegram.org/method/messages.getHistory) · [对话列表](https://core.telegram.org/method/messages.getDialogs) · [CDN 读取](https://core.telegram.org/method/upload.getCdnFile) · [HTTP Bot API](https://core.telegram.org/bots/api#getfile)

## C. PostgreSQL 角色与权限

为 `WVB_MIGRATE_DATABASE_URL`、`WVB_API_DATABASE_URL`、`WVB_AGENT_DATABASE_URL`、`WVB_BOT_DATABASE_URL` 和 `WVB_PUBLISH_DATABASE_URL` 分配不同的连接角色。下面以 `wvb_migrate`、`wvb_api`、`wvb_agent`、`wvb_bot`、`wvb_publish` 为例。每个连接串指向 `postgres:5432/workbench`，用户名与对应角色一致，密码特殊字符须按 URI 编码。通过部署凭据管理器设置各角色独立的口令。

1. 使用管理员在专用 `workbench` 数据库创建五个 `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS` 角色。运行角色之间不授予角色成员资格。撤销 `PUBLIC` 在该专用数据库的 `CONNECT`、`TEMPORARY` 及 `public` schema 的 `CREATE`，显式向五个角色授予 `CONNECT` 和 `USAGE`，向迁移角色授予 `public` schema 的 `CREATE`。
2. 新库先用迁移角色执行迁移。旧库先逐一把本项目的表（含 `schema_migrations`）及 `reject_publish_snapshot_update()`、`enqueue_telegram_original()` 函数的所有权转给迁移角色，再用迁移角色执行迁移。已有迁移的内容和校验值保持原样。
3. 迁移完成后，由表所有者或 DBA 在目标数据库执行下列权限配置，再启动 API 和工作进程。后续新增表或改变查询时，在放行 API 和工作进程前更新授权清单。

```sql
BEGIN;

REVOKE ALL ON ALL TABLES IN SCHEMA public FROM PUBLIC;

GRANT SELECT ON schema_migrations, account_sessions,
  attachments, drafts, episodes, frames, asset_field_sets, asset_fields,
  bunny_person_collections, bunny_mock_collections, intake_assets,
  intake_receipts, telegram_intake_jobs, telegram_original_jobs,
  telegram_intake_events, telegram_bot_private_gaps, telegram_relay_progress,
  telegram_agent_accounts, publish_jobs, publish_steps TO wvb_api;
REVOKE ALL ON publish_capability FROM wvb_api, wvb_agent, wvb_bot;
GRANT SELECT ON publish_capability TO wvb_api;
GRANT SELECT, INSERT ON frame_origins TO wvb_api;
GRANT SELECT, INSERT ON photo_origins TO wvb_api;
GRANT SELECT, INSERT, DELETE ON draft_photos TO wvb_api;
GRANT SELECT ON publish_original_pins TO wvb_api;
REVOKE ALL ON original_recovery_evidence FROM wvb_api, wvb_agent, wvb_bot, wvb_publish;
GRANT SELECT ON original_recovery_evidence TO wvb_api, wvb_agent, wvb_publish;
GRANT REFERENCES ON intake_bot_messages, telegram_bot_progress,
  publish_attachment_pins, publish_original_pins TO wvb_api;
GRANT INSERT ON account_sessions, attachments, drafts, episodes, frames,
  asset_field_sets, asset_fields, bunny_person_collections, bunny_mock_collections,
  telegram_intake_jobs, telegram_original_jobs, telegram_relay_progress,
  publish_jobs, publish_steps, publish_attachment_pins, publish_original_pins,
  draft_photos TO wvb_api;
GRANT UPDATE ON drafts, asset_field_sets, asset_fields TO wvb_api;
GRANT UPDATE (account_key, key_version, nonce, ciphertext, updated_at) ON account_sessions TO wvb_api;
GRANT UPDATE (sha256) ON attachments TO wvb_api;
GRANT UPDATE (collection_id) ON bunny_person_collections TO wvb_api;
GRANT UPDATE (state, lease_token, lease_until, results, error, available_at, source_snapshot) ON telegram_intake_jobs TO wvb_api;
GRANT UPDATE (state, attempts, available_at, error) ON telegram_original_jobs TO wvb_api;
GRANT UPDATE (trashed_at, cleanup_revision) ON intake_assets TO wvb_api;
GRANT UPDATE (next_check_at) ON telegram_relay_progress TO wvb_api;
GRANT UPDATE (acknowledged_at) ON telegram_bot_private_gaps TO wvb_api;
GRANT UPDATE (status, retry_at, updated_at, checkpoint) ON publish_steps TO wvb_api;
GRANT SELECT ON publish_approvals TO wvb_api;
GRANT INSERT (site, work_id, version) ON publish_approvals TO wvb_api;
GRANT SELECT ON asset_rule_catalog, publish_image_defaults TO wvb_api;
GRANT UPDATE (revision, configuration) ON asset_rule_catalog TO wvb_api;
GRANT UPDATE (revision, cover, shots) ON publish_image_defaults TO wvb_api;
GRANT DELETE ON drafts, episodes, draft_photos TO wvb_api;

-- API 读取和保存本地素材标题，或将当前修订重新入队。
GRANT SELECT ON asset_titles TO wvb_api;
GRANT INSERT (asset_id, title, revision, state, queued) ON asset_titles TO wvb_api;
GRANT UPDATE (title, revision, state, queued, error, updated_at) ON asset_titles TO wvb_api;

-- 用户会话只读，Agent 负责处理来源任务、原片和中转历史。
GRANT SELECT (account_key, kind, key_version, nonce, ciphertext) ON account_sessions TO wvb_agent;
GRANT SELECT ON telegram_intake_jobs, telegram_agent_accounts, telegram_original_jobs, telegram_relay_progress TO wvb_agent;
GRANT INSERT ON telegram_intake_jobs TO wvb_agent;
GRANT SELECT, INSERT, UPDATE ON telegram_listen_progress TO wvb_api, wvb_agent;
GRANT SELECT, INSERT, UPDATE ON telegram_flood_waits TO wvb_api, wvb_agent;
GRANT REFERENCES ON telegram_listen_progress TO wvb_publish;
GRANT REFERENCES ON telegram_flood_waits TO wvb_publish;
GRANT INSERT ON telegram_agent_accounts, telegram_relay_progress TO wvb_agent;
GRANT UPDATE (claimable_until) ON telegram_agent_accounts TO wvb_agent;
GRANT UPDATE (state, lease_token, lease_until, error, results, source_snapshot) ON telegram_intake_jobs TO wvb_agent;
GRANT UPDATE (state, lease_token, lease_until, attempts, verified, error, available_at) ON telegram_original_jobs TO wvb_agent;
GRANT UPDATE (last_message_id, checked_at, next_check_at, error) ON telegram_relay_progress TO wvb_agent;
-- Agent 从中转历史核实替换副本，重新排队等待 Bot 写入标题。
GRANT SELECT ON asset_titles TO wvb_agent;
GRANT UPDATE (state, queued, attempt, error, updated_at) ON asset_titles TO wvb_agent;

-- Bot 保存自己的会话，记录私聊缺口并投递私聊消息。
GRANT SELECT (kind, telegram_id, account_key, key_version, nonce, ciphertext) ON account_sessions TO wvb_bot;
GRANT INSERT ON account_sessions TO wvb_bot;
GRANT SELECT, INSERT ON telegram_bot_progress TO wvb_bot;
GRANT UPDATE (account_key, key_version, nonce, ciphertext, updated_at) ON account_sessions TO wvb_bot;
GRANT UPDATE (last_seen_at) ON telegram_bot_progress TO wvb_bot;
GRANT INSERT ON telegram_bot_private_gaps TO wvb_bot;
-- Bot 处理同步尝试并确认已同步修订。
GRANT SELECT ON asset_titles TO wvb_bot;
GRANT UPDATE (synced_revision, state, queued, attempt, error, updated_at) ON asset_titles TO wvb_bot;

-- 两种工作进程都登记收片并归并回执。0009 的触发器以写回执者身份加入原片队列。
GRANT SELECT, INSERT ON intake_assets, intake_receipts, telegram_intake_events TO wvb_agent, wvb_bot;
GRANT UPDATE (source_topic_id, album_group_id, album_index, album_size) ON intake_assets TO wvb_agent, wvb_bot;
GRANT UPDATE (source_account) ON intake_assets TO wvb_agent;
GRANT UPDATE (status, relay_chat_id, relay_message_id, error, ticket, updated_at, attempt_started)
  ON intake_receipts TO wvb_agent, wvb_bot;
GRANT DELETE ON intake_receipts TO wvb_agent, wvb_bot;
GRANT UPDATE (payload, document_id, media_ref, state, next_attempt_at, error)
  ON telegram_intake_events TO wvb_agent, wvb_bot;
GRANT SELECT, INSERT ON intake_bot_messages TO wvb_bot;
GRANT SELECT (asset_id) ON telegram_original_jobs TO wvb_bot;
GRANT INSERT (asset_id) ON telegram_original_jobs TO wvb_agent, wvb_bot;

-- 结构检查通过 information_schema.columns 查看列。REFERENCES 允许看到列，且不授予读取数据的权利。
-- 运行角色禁止创建或更改表，因而不能用这个权限添加外键。
GRANT SELECT ON attachments, publish_jobs, publish_steps, photo_origins, draft_photos TO wvb_publish;
GRANT SELECT ON publish_approvals TO wvb_publish;
GRANT SELECT (asset_id, verified) ON telegram_original_jobs TO wvb_publish;
GRANT REFERENCES ON asset_rule_catalog, publish_image_defaults TO wvb_publish;
GRANT SELECT, INSERT, UPDATE ON publish_capability TO wvb_publish;
GRANT REFERENCES ON asset_titles TO wvb_publish;
GRANT REFERENCES ON frame_origins TO wvb_publish;
GRANT REFERENCES ON schema_migrations, account_sessions,
  drafts, episodes, frames, asset_field_sets, asset_fields,
  bunny_person_collections, bunny_mock_collections, intake_assets,
  intake_bot_messages, intake_receipts, telegram_intake_jobs, telegram_original_jobs,
  telegram_intake_events, telegram_bot_progress, telegram_bot_private_gaps,
  telegram_relay_progress, telegram_agent_accounts, publish_attachment_pins, publish_original_pins TO wvb_publish;
GRANT UPDATE (status, token, claim_action, leased_until, updated_at, attempts,
  retry_at, checkpoint, receipt, reason) ON publish_steps TO wvb_publish;

ALTER TABLE account_sessions ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS wvb_user_sessions ON account_sessions;
CREATE POLICY wvb_user_sessions ON account_sessions TO wvb_api, wvb_agent
  USING (kind = 'user') WITH CHECK (kind = 'user');
DROP POLICY IF EXISTS wvb_bot_sessions ON account_sessions;
CREATE POLICY wvb_bot_sessions ON account_sessions TO wvb_bot
  USING (kind = 'bot') WITH CHECK (kind = 'bot');

COMMIT;
```

升级已有库时，确认 `0011_publish_capability` 和 `0017_publication_approval` 已应用，再切换 API 与发布进程。`publish_approvals` 以站点、作品 UUID 和冻结版本作为外键，由数据库记录批准时间。API 角色只能插入这三个标识列，发布角色只有查询权限。角色不得从组角色或默认授权继承该表的写权限。核对发布角色写入会被拒绝，以及 API 无权更新、删除批准或指定批准时间。升级保留历史公开回执。待公开版本需要新的操作员批准，旧 `publish_steps.checkpoint` 中的布尔标记已失效。

`0018_asset_rule_catalog` 初始化共用来源字段配置，现有素材字段及人工锁继续由原表保存。`0019_publish_image_defaults` 初始化共享封面与截图去向为站点上传，修订从 `0` 开始。两个配置表均由迁移写入初始行，API 可读并按修订更新，发布角色只通过 `REFERENCES` 查看表结构。已有草稿继续使用已保存的覆盖。历史发布版本展示冻结图片目标，早于 `0019` 的冻结版本可无共享配置修订号。

`0021_original_recovery_evidence` 提供素材的冻结身份和 `succeeded` 源回执。API、Agent 和发布进程可读视图。发布角色另可按 `asset_id` 查询 `telegram_original_jobs.verified`，用于核验缺少完整身份的旧快照。由迁移角色持有视图和底层表，Bot 不具备视图权限。升级和初装都须使用真实角色检查有效授权，确认发布角色无法写原片队列、读取其它队列列或修改视图，Bot 无法读视图，视图能读回已有快照及可信源回执。自定义角色使用上方清单中对应授权，并检查继承和默认权限。

运行 `0012_asset_titles` 后核对上述 `asset_titles` 授权。迁移会为已经存在的示例角色授予相同权限。使用自定义角色名时，将授权清单应用到对应角色。替换工作副本沿用 Agent 和 Bot 对 `intake_receipts` 的权限。API 通过已授权的 `telegram_relay_progress` 请求中转历史补查，发布进程只需查看素材标题表的结构。

为站点目录令牌仅授予目录读取权限。Bunny 若只提供同一把库级密钥用于管理目录和上传，需要代理或服务端适配器限制 API 只能调用目录操作。环境变量分别注入后，服务端仍须强制执行权限范围。

## D. 发布能力和接口

API 与发布进程共用站点地址、Bunny 库、私有原片桶、公开图片桶和展示域名。R2 凭据、站点写入令牌和 Bunny 上传密钥由发布进程使用。`publish_capability` 仅保存公开目标配置、能力标记和期限。发布进程通过 PostgreSQL 会话锁独占状态，每 5 秒续报，有效期为 45 秒。收到退出信号时撤销状态，进程意外终止时由数据库期限收回。API 入队和批准公开前读取有效状态，发布进程领取和远端写入前再核对冻结版本。站点合同不完整时，已有任务可进行只读对账，R2 条件完成请求也受完整写入门禁约束。

站点适配器使用 `workbench-publication-248` 合同创建和按版本更新草稿，逐集登记私有下载，并通过站点事务公开。正式启用前完成目标部署验收，再向发布进程提供对应文件。文件绑定站点、Bunny 库、R2 桶及展示域名、脚本令牌指纹、R2 原片端点和到期时间，引用实际验收的草稿、下载、公开及图片路线组合。缺少文件、验收过期或绑定不符时，发布能力保持关闭。站点草稿使用已保存的源更新日，清空时向站点提交空值。付费作品须在确认前保存站点价格。

发布预检和确认要求逐集原片队列为 `ready`，合并已登记与已冻结的身份，核对缓存的完整字节数与 SHA-256。确认在素材引用锁内重新检查。站点来源查无作品须有该路由的 HTTP `404`、业务码 `-1003` 和 `video not found` 回执。普通 `404` 会拦住 R2 原片、Bunny、公开 R2 图片及草稿写入。草稿写入前再次查回归属与上一版条件。R2 和 Bunny 上传从同一打开句柄核对成功 `source` 回执、冻结大小与 SHA-256，再从字节零开始处理。缓存失效时，通过素材原片缓存恢复入口获取同一份原片，再重试失败步骤。旧快照可按已成功源回执恢复原片，缺少回执时须已有可信冻结或缓存核验证据。缺少完整冻结媒体路由的旧版在恢复后需要重新保存和确认，生成带摘要的 R2 和 Bunny 路由。

站点写入丢回执后先按来源与冻结版本查回。仅在操作员请求恢复、查回与原前置条件匹配且冻结请求摘要一致时允许补发一次。公开重放还要求绑定本版的独立批准。若可核实同一托管作品已进入严格更高版本，且原下载或公开请求带有作品 ID 与版本条件，可按版本证据结案。草稿更新须有站端持久屏障。具备可信派发范围时，操作员可在发布详情选择「关闭本版写入」。站点在与实际写入相同的来源事务锁中关闭该操作和分集的提交范围，已提交时返回待查回。工作台取得与冻结范围匹配的站端证明才结束待对账。缺少托管身份、原始前置条件、版本化草稿回执或分集绑定的旧请求继续查回。空读、超时、失租和人工说明均不足以结案。

启用关闭写入前，应用站端 `20261212121000_add_workbench_write_fence`，以实际站端运行角色核对新表和审计权限。代理可达的草稿、下载及公开路由均需切到新制品，旧接收进程和队列需排空或停用，并实测 `X-Workbench-Expected-Site-Video-Id` 和业务响应封装经代理传递。隔离验证站点先提交与屏障先提交两种竞争、拒绝跨密钥及错版错集、丢失屏障回执后的幂等查回。通过后方可在部署能力文件登记验收引用 `write_fence` 及托管 `owner_key_id`。

R2 对同一冻结键和字节校验值最多补发一次带 `If-None-Match: *` 的 PUT。已知分片上传 ID 和完整 ETag 清单时可补发一次条件完成。上传创建响应丢失时，同键列表只提供候选数量，需通过远端记录对账。Bunny 可按固定视频标识和已记录的 TUS 会话查询状态。TUS 创建回执缺失时保留待对账，避免新建会话。已知会话的末块回执丢失时按偏移和视频状态查回。待人工对账的步骤可按恢复入口再次查询，无法确认时继续保留原请求。

以下接口都需要工作台操作员会话。工作 ID 为作品 UUID，版本是服务端保存草稿的整数版本。

- `GET /api/publish/capability` 返回当前配置和合同阻断原因，以及已核验且可用的 R2 图片路由组合。作品能否确认还取决于其预检结果。
- 操作员通过 `GET /api/publish/image-defaults` 读取共享配置，通过 `PUT /api/publish/image-defaults` 提交读取时的 `defaultsRevision` 及封面、截图两条路线。并发修改时返回 `409`，需重新读取。图片桶与域名来自服务器部署配置。
- `POST /api/publish/{workId}/{version}/preflight` 读取服务器共享默认值和草稿覆盖。返回 `defaultsRevision`、`canQueue`、`alreadyQueued`、`blockers`、按封面和截图顺序排列的 `images` 及 `mediaEffects`。逐图显示 R2 桶、对象键和公开 URL，或站点上传字段 `coverFile`、`screenshotFiles`。单张图无法解析时提供 `blocker`。公开图片可在作品公开前被展示。确认尚未冻结的版本时提交预检返回的 `defaultsRevision`，修订变动会返回 `409`，需要重新预检并确认。已确认版本直接使用冻结目标。
- `GET /api/publish/{workId}/versions?before=<版本>&limit=20` 按版本倒序返回已确认的历史摘要，使用 `next` 作为下一页的 `before`。逐步状态沿用 `GET /api/publish/{workId}/{version}`，发布能力失效期间仍可查看当前站点的历史。
- `POST /api/publish/{workId}/{version}/recover?kind=<步骤>&subject=<分集>&fenceSiteWrite=true` 请求站点关闭相应写入。下载步骤填写 `subject`。可操作时状态返回 `canFenceSiteWrite`，站点核验通过后返回 `evidence.site_write_fence`。公开处于待对账且满足原条件及摘要时，可通过 `/public` 独立补录本版批准，再用普通恢复请求对账。

## E. 部署后验收

1. 使用专用测试账号、来源和频道。给用户账号授予来源读取与中转发帖权限，给 Bot 授予中转频道发帖权限。关闭真实站点和 Bunny 接入变量。
2. 在工作台打开「Telegram 账号」，输入 Telegram 操作员令牌和国际格式手机号，提交验证码，按提示输入两步验证密码。预期页面显示账号 ID。也可依次调用 `POST /api/telegram/login/send`、`/code`、按需调用 `/password`，分别提交 `phone`、`{challenge,code}`、`{challenge,password}`。验证码和密码填错可重试，登录挑战过期后重新发码。API 重启会使未完成挑战失效，已保存的会话可恢复。
3. 将账号 ID 配到 `WVB_TELEGRAM_ACCOUNT_ID` 和对应来源的 `account`，重建受配置影响的 API 与 agent。登录工作台后，在「群组」选择已配置的论坛超级群组，验证话题分页、刷新、权限错误和同名话题的隔离。
4. 用 Telegram 操作员令牌提交 `POST /api/telegram/jobs`，JSON 示例为 `{"source":"来源配置ID","ids":[123,124]}`。用 `GET /api/telegram/jobs/{id}` 查看已登记的消息 ID、逐条状态和回执 UUID。验证相册顺序及允许复制时的技术性补发，确认受保护内容不会补发。
5. 从白名单用户私聊 Bot 发送测试视频，再直接向中转频道投一条测试视频。确认私聊复制和直接投片都登记，白名单之外的私聊不会复制。核对已送达回执的实际中转消息 ID。
6. 在收片中途重启 agent 和 API。任务进度、领取和回执保存在 PostgreSQL。领取租期为 90 秒，运行期间每 20 秒续租；过期后可用新令牌接手。确认已发起的投递先对账，已登记且尚未发送的条目可以继续。`needs_reconcile` 状态按 60 秒间隔尝试核对，来源历史查询未命中时保持待对账。Bot 已发起但迟迟没有回执时，收片状态会转为 `unknown`；可用 Bot 自身的中转更新或发送回执确认，缺少证据时继续保留待对账。
7. 使用工作台操作员会话调用 `GET /api/assets/{素材 UUID}/original-cache` 查看缓存状态。用同长度错误字节和恢复过的文件修改时间验证 `corrupt`，用无摘要旧副本验证 `unverified`，并验证冻结证据冲突时返回 `blocked`。对 `corrupt`、`unverified`、`missing`、`failed` 使用同路径 `POST`，由服务端回执定位中转消息。检查配置配额、素材引用锁、断点续办、正确字节原子转正与损坏旧件保留。状态恢复为 `ready` 后，验收 Range、截帧、发布预检、确认和同句柄 R2／Bunny 上传。
8. 用未缓存的中转测试素材分别检查自动、指定用户和 Bot 的完整下载与 Range。核验 Bot 当前的中转发帖权限、编辑他人帖权限，以及单条视频的实际可读权限。用无权账号、缺少回执和受保护的消息验证失败反馈。确认切换通道后，来源历史仍由绑定用户读取。
9. 使用已登记且有独立中转工作副本的测试素材保存标题。确认立即更新素材卡片，刷新后保留新标题与同步状态，源消息原文、作品标题和分集草稿标题维持原值。确认 Bot 能编辑该工作副本。发生明确的编辑权限拒绝时，使用允许复制的测试素材核对替换副本及回执重绑。回执未能核实时，刷新状态应显示「标题待对账」。

验证码挑战和话题缓存由 API 进程保管。来源账号和 Bot 的 Telethon 会话分别加密存入 PostgreSQL。部署后还需用测试账号与频道核实 Telegram 权限、搜索索引、频道更新和丢回执场景，并核实数据库角色授权、HTTPS Cookie、整栈启动和发布能力接线。

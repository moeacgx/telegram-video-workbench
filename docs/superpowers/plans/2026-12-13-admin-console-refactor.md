# 视频中转工作台后台重构实施计划

**Goal:** 按站主确认的交互原型，把单页面素材工作台重构为覆盖采集、内容、发布和系统设置的分区式后台。

**Architecture:** 保留现有 React 应用、FastAPI API 和已验证的 Telegram 收件、素材编辑、发布队列能力。用明确页面路由承载独立任务，并复用已有业务组件；补齐连接配置的安全存储与状态 API，让界面状态来自服务端。

**Tech Stack:** React 19、TypeScript、Vite、现有 CSS 与 Radix 组件；FastAPI、PostgreSQL 迁移、现有 AES-GCM 会话密钥系统。

**Approved reference:** `.tmp/263-console-demo.html`，站主确认日期为 2026-12-13。

**Spec:** `.tmp/263-console-demo.html`、`docs/plans/2026-12-10-v1-plan.md` 与 `docs/plans/2026-12-10-v1-integration.md`。

## 全局约束

- 项目目录没有 Git，所有代码变更由一个工人顺序完成，不创建并行代码工人。
- 不覆盖已完成的 Telegram 管理员会话登录、收片、编辑、发布和迁移实现。
- 所有核心页面有独立、可复制的 hash URL，刷新、前进和后退恢复当前页面与关键筛选状态。
- 服务凭据只由管理员通过后台输入。响应只返回非敏感配置与已配置标记，不回显密钥；日志、浏览器存储与请求错误不得包含凭据。
- Bunny 视频、R2 私有原片、可选公开图片桶和憋佬仔网站 API 的连接及能力状态彼此区分。模拟状态不得标为真实就绪。
- 不部署、不写入线上数据库、不执行真实外部上传，等站主另行授权部署。
- 工作区没有 Git，完成后不伪造提交记录。

## 审查重点

- 未登录、管理员会话过期和无权限时，所有页面与 API 按现有鉴权契约拒绝访问。
- 直接打开深层路由、刷新、前进/后退及窄屏导航不会丢失来源、批次或作品上下文。
- 空来源、Telegram 未配置、连接失败和过期会话有明确可操作的状态，不显示伪造数据已写入。
- 网站、Bunny、R2 的凭据不会出现在读取响应、日志、浏览器存储或错误提示中。
- 多集素材、集序、跨集截图点、图序、封面和站点字段在页面切换后保持相互独立。

---

### Task 1：统一导航、应用外壳和独立页面路由

**Files:** `src/main.tsx`、`src/style.css`，新增 `src/app-shell.tsx`、`src/app-routes.ts`、`src/pages/overview.tsx`、`src/pages/sources.tsx`、`src/pages/collection-tasks.tsx`、`src/pages/intake.tsx`、`src/pages/library.tsx`、`src/pages/drafts.tsx`、`src/pages/publish-queue.tsx`、`src/pages/publish-history.tsx`、`src/pages/connections.tsx`、`src/pages/field-rules.tsx`、`src/pages/operations.tsx`。

- [x] 先为导航渲染、页面解析及深链接恢复补充单元测试并确认失败。
- [x] 建立 `resolveRoute(hash: string): {page: PageId; query: URLSearchParams}` 与 `writeRoute(page: PageId, query?: URLSearchParams): void`；路由包括 `#/overview`、`#/telegram/accounts`、`#/sources`、`#/tasks`、`#/intake`、`#/library`、`#/drafts`、`#/publishing/queue`、`#/publishing/history`、`#/settings/connections`、`#/settings/fields`、`#/settings/operations`。
- [x] 新增测试覆盖冷启动默认页、`#/library?batch=201&source=chat-1` 筛选恢复、未知路由、hashchange、前进/后退；导航切换用 `history.pushState`，同页筛选用 `replaceState`。
- [x] 建立左侧导航分组：采集管理（Telegram 账号、频道与群组、采集任务、中转收件）、内容（素材库、作品草稿）、发布（发布队列、发布记录）、设置（服务连接、字段与规则、运行状态）。
- [x] 实现 `AppShell({page, children})` 和显式页面组件 `OverviewPage`、`TelegramAccountsPage`、`SourcesPage`、`TasksPage`、`IntakePage`、`LibraryPage`、`DraftsPage`、`PublishQueuePage`、`PublishHistoryPage`、`ConnectionsPage`、`FieldRulesPage`、`OperationsPage`。按责任复用现有组件，不复制业务逻辑。
- [x] 删除顶部堆叠的服务器状态与功能按钮，页头只显示页面上下文和个人菜单。移除「正式模式」「服务器保存」等静态环境声明。
- [x] 使用上面定义的 hash URL 实现每个页面的直达、刷新、前进和后退；移动端导航使用现有 Modal 模式。
- [x] 运行新增测试及 `npm run build`，确认通过。

### Task 2：来源管理与采集任务闭环

**Files:** `src/telegram-intake.tsx`, `src/telegram-intake-api.ts`, 新增 `src/pages/sources.tsx`、`src/pages/collection-tasks.tsx`，必要时新增 `server/app/telegram_sources_api.py` 与对应测试。

- [x] 为添加来源、来源编辑、采集范围校验、任务状态和批次跳转编写失败测试。
- [x] Telegram 账号页复用 `TelegramLogin` 与 `TelegramSettings`，并显示账号授权不等于来源绑定。
- [x] 来源管理页消费现有来源、话题和来源历史 API，从已授权账号搜索频道或群组；论坛话题按群 ID 加载。
- [x] 配置实际中转目标与历史/增量同步。日期范围和消息范围按现有接口实现；链接采集没有服务端执行端点时显示未接入并禁用启动。
- [x] 来源管理与素材库筛选分开。采集记录显示进行中、待核对、失败和可重试状态，成功结果链接到对应批次过滤的素材库。
- [x] 复用 `/api/topics`、收件历史、任务租期、回执与重试接口。Worker 未运行时显示未接入，不伪造成功。
- [x] 验证空来源、无账号、频道不显示话题、论坛群组话题状态、权限失败、限流等待、取消、重试和结果批次直达。

### Task 3：素材库、作品草稿和编辑导航

**Files:** `src/main.tsx`、`src/model.ts`、`src/asset-fields-editor.tsx`、`src/telegram-intake.tsx`、`src/persist.ts`。

- [x] 添加页面切换、查询条件保留、批次深链接、草稿恢复和排序边界测试。
- [x] 素材库只负责视频搜索、频道/群组筛选、批次筛选、播放及单条编辑入口。
- [x] 独立作品草稿路由，保留一作品多集、集序、逐集截图点、截图重排、封面选择与憋佬仔作品字段。
- [x] 分类与标签从网站元数据目录读取；保留刷新、读取失败、停用项和未映射值状态，不把本地自由文本伪装成站点选项。
- [x] 验证三集六图的排序、封面独立性、字段映射和页面切换恢复。

### Task 4：服务连接及安全凭据存储

**Files:** `src/pages/connections.tsx`、`src/connection-settings.ts`、`server/app/connection_settings.py`、`server/migrations/0025_service_connections.sql`、`server/tests/test_connection_settings.py`、`server/app/config.py`。

- [x] 为读配置脱敏、写入密钥不回显、权限隔离、并发更新及连接测试结果编写失败测试。
- [x] 连接页按憋佬仔站点 API、Bunny Stream、R2 私有原片和可选 R2 公开图片分区。网站字段遵循现有 ScriptSiteActions/站点 REST 合同；Bunny 包括 Library ID 与上传密钥；R2 包括账户、Access Key ID、Secret、私有下载桶和独立的可选公开桶/域名。
- [x] 发布凭据使用独立服务端密钥变量 `WVB_SERVICE_CONFIG_KEYS` 进行 AES-256-GCM 加密，以服务名和字段名绑定 AAD；不复用 Telegram StringSession 密钥。读取接口仅返回 configured 状态和遮罩；空输入保留已有值，清除为显式操作。
- [x] 图片目录配置 `WVB_SITE_METADATA_TOKEN`、`WVB_BUNNY_DIRECTORY_ACCESS_KEY` 与发布 worker 写凭据 `WVB_SITE_SCRIPT_TOKEN`、`WVB_BUNNY_ACCESS_KEY` 分开存储与授权。Web 不持有上传密钥或 Telegram 会话密钥。
- [x] 连接检查只读：读取站点元数据、Bunny library 信息、R2 认证与对象访问权限；不得创建媒体、上传或创建草稿。
- [x] 发布预检分别解释站点草稿、逐集私有下载登记、公开、Bunny 转码及所选图片去向的缺项。复用并扩展 `publish_runtime.missing_config` 与能力证据合同，禁止配置不完整时显示就绪。
- [x] 运行迁移测试、路由权限测试和前端 API 测试，确认无凭据泄露。

### Task 5：发布队列与能力门禁

**Files:** `src/publication.tsx`、`src/publication-api.ts`、`src/push.tsx`、`server/app/publish_runtime.py`、`server/app/publish_capability.py`、`server/app/publish_api.py`。

- [x] 为配置缺失、能力证据不匹配及过期写失败测试。site/library/buckets/domain、密钥指纹、R2 endpoint 和证据有效期必须与当前目标配置匹配。
- [x] 发布队列按作品/分集显示媒体缓存、截图、R2 私有原片、Bunny 上传与转码、站点草稿、逐集下载登记及公开回执。
- [x] 发布预检逐项指出阻断原因，并链接到对应设置页。能力未齐或证据不匹配时不得确认发布。
- [x] 使用 fake site/Bunny/R2 transport 验证结果回执，不创建外部资源或执行上传；运行发布相关测试。

### Task 6：整体状态页、回归和交付记录

**Files:** `src/pages/overview.tsx`、`src/pages/operations.tsx`、`src/app-routes.ts`、`src/main.tsx`、相关 `server/tests/*` 与 `scripts/*`。

- [x] 概览只汇总真实 API 返回的来源数、活动任务数、待处理草稿和服务状态；未知值展示为未知。
- [x] 通过左导航和直达 URL 分别进入账号、来源、任务、中转收件、素材库、草稿、发布队列/历史、服务连接、字段规则、运行状态；刷新、前进/后退保留页面上下文（离线路由/组件验证）。
- [x] 用真实业务接口走完选来源→新建采集任务→本批素材→编辑草稿→发布预检。未接入的业务端点显示明确阻断（TestClient，存储与上游模拟）。
- [x] 运行后端全套离线测试、TypeScript 检查、所有前端无浏览器脚本和生产构建。
- [x] 运行本地纯计算/组件回归，不启动 Docker、WSL、部署环境或真实外部请求。
- [x] 总结各页面目前连接到的服务、模拟项、未接入项及逐条验证结果。
- [x] 清理本次临时测试文件与测试数据，保留项目所需构建产物；在正式实施事项 267 附上变更和验证摘要（已核对 e5446）。线上部署和真实浏览器/外部服务验收需另行授权。
  - 清理已完成。所属 Bot 已将[交付摘要](../../../.tmp/267-console-delivery-b805.md)附到正式实施事项 267（记录 e5446）；事项 263 保持 Done，仅用于原型验收。

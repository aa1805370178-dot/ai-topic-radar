# 热点雷达 v3.0.0 架构与方法选择

在话题页看到一条作品时，用户需要知道它命中了什么、它在哪张榜上发生了什么变化，以及这个变化有多少条可比观测支持。v3 分别保存这些证据。模型可以帮助找相似事件，用户也可以在没有向量模型的环境中复查命中条件和原始名次。

## 采集与恢复

```mermaid
flowchart TD
    A["面板、后台、订阅与同库 CLI"] --> B["sections.bili_boards 领取本轮采集"]
    B --> C["B站访客排行榜与分区榜"]
    B --> D["登录热门与访客热门"]
    C --> E["section_samples 分榜快照"]
    D --> E
    C --> F["bili_reference 小时参照"]
    E --> G["board_flow 同榜比较"]
    F --> H["site_ranks 话题估算"]
    F --> I["board_terms 独立词库"]
    J["按 BV 补采的原生标签"] --> G
    J --> K["后续采样可用的标签"]
    K --> F
    L["订阅作品独立回访"] --> M["work_metrics 时间序列"]
    M --> N["订阅趋势与事件历史"]
```

1. **只领一次。** 同一进程用锁合并请求，同库进程在 SQLite 写事务中检查最近一次尝试并登记 `running`。网络访问在事务外完成。结果和分榜快照一起提交。缓存命中沿用原始时间。
2. **保留来源。** 官网采集在独立访客浏览器中依次读取目标分区。切换时若页面重读上一榜，只在本轮浏览器内复用上一页，采集器检查目标分区编号。浏览器启动失败时使用公开 HTTP。登录和访客的综合热门列表分开记录，只供位置对照。
3. **保留部分结果。** 某分区受限时，已经取得的榜单可以落库。后续分区保留未采状态。订阅作品仍独立回访，榜单计数不会冒充回访。最近缺采的分区优先进入下一轮。调度状态从同库记录读取，面板能看到其他采集进程的结果。
4. **按实际覆盖验收。** 在 `/api/schedule` 看 `bili_attempt` 和 `partition_attempt`，再核对 `chart_coverage` 中的时间、缺榜和每榜条数。连续两轮同榜同 BV 有有效计数才能算一段播放时速，比较两段还需要第三个观测点。若仅取得新投稿或热门列表，全站榜仍属缺采。

恢复采集是 P0。开发时可在隔离库对照官网路径和采集顺序。正式调度继续共享采集间隔与并发约束。测试批次不会填入生产历史。受限凭据只记录有无，当前后台没有人工验证接管功能。

## 为什么不再以无监督聚类决定话题范围

v2 已经有关键词查询和参照降权。它的公开榜入口主要返回语义组及分数，话题排名还同时输出单簇和多簇投影。v3 保留降权主口径，把作品明细和命中依据放在查询入口，撤下两套实验投影。无监督聚类仍用于发现相似内容、组织参照组和追踪订阅事件。

| 旧方法面临的问题 | 影响 | v3 的选择 |
| --- | --- | --- |
| 一部作品可能同时涉及模型、跑分和动画 | 只看最接近的一个簇会损失其他角度，直接相加又可能重复计数 | 标题与完整标签取并集，按 BV 去重，切面筛选取交集 |
| 一个新版本可能只有首发视频 | 单例或密度聚类中的噪声点缺少稳定分组 | 命中作品保留在列表中，样本不足时单列无法估算名次的原因 |
| 新作品加入后，层次聚类的合并顺序可能改变 | 用本轮簇编号追踪历史会把成员变动误读成流量变化 | 榜位和播放比较固定同榜同 BV。公开榜分组与订阅事件各有独立身份 |
| 标题相似、标签共现和活动报名表达不同关系 | 语义相近不足以证明作者在讨论同一事件，更无法解释点击原因 | 分开记录命中字段、话题 ID、任务 ID 和观测时间，关联词独立验证 |

### 一次旧版对照

旧版 `sample-v2` 的一次冻结复算包含 1,380 个样本、21 个命中和 131 个候选。固定同一份输入，按层抽取约 80% 的作品，重复 50 次，随机种子为 42。下表的名次越小越靠前。

| 比较方法 | 原样本名次 | 子样本最小名次 | 中位数 | 最大名次 |
| --- | ---: | ---: | ---: | ---: |
| 保留命中得分，对重叠参照降权 | 2 | 2 | 2 | 2 |
| 按最相近的单簇折算目标得分 | 7 | 2 | 5 | 9 |
| 按多个簇折算目标得分 | 2 | 2 | 2 | 4 |

单簇折算会让用户关注的作品随所属簇变化而改变权重。这个例子展示了同一批作品如何因口径选择得到不同名次。它只能说明这份样本的内部稳定性，无法证明第 2 名就是真实全站名次，也不能证明所有数据上降权都更准。原始作品和本机配置没有随源码发布。[排名复算说明](docs/RANKING.md)给出了在自有样本上复核的方法。

### 仍由模型负责的部分

- **整榜**用完全链接层次聚类组织标题。模型、成员重叠及创始成员满足条件时才沿用 `group_id`。切换关键词只筛选冻结成员，查询不会重新训练或编码。
- **订阅**继续用 EVoC 等方法发现子话题，保留 `event_id`、分裂、合并和回访证据。跨轮追踪的单位与公开榜分开。
- **排名**保留命中总分，对重叠的参照组按相似程度降权。语义边仍可影响参照分数。用户可以通过 `attachments` 检查与各参照组的关系。见[排名口径](docs/RANKING.md)和[知识工程](docs/BOARD_INDEX.md#知识工程与证据边界)。

## 从 v2 升级

升级前备份本地数据库。用新版服务打开原库时会初始化新增表并执行迁移。启动后确认 `/ping` 返回 `3.0.0`，再核对调度、样本时间和各榜覆盖。词库从首次有效新批次开始累积，初始为空是正常状态。

| 旧调用或字段 | v3 读取方式 |
| --- | --- |
| 公开榜 `current` 中的簇名与分数 | `current` 返回作品或热词。用 `rising`、`new_entries` 查看变化，`subtopics` 查看已冻结的相关视频组 |
| 公开榜自定义 `sort_by` | 公开榜用默认排序，允许 `keyword` 和 `facet`。传 `topic_id` 才能按订阅趋势排序，不能同时传公开榜筛选词 |
| `projection`、`multi_projection`、`rank_gap` | 读取 `rank`、`reason`、`coverage` 和 `attachments`。估算名次与平台实际作品名次分列 |
| `sample-v2` 排名冻结文件 | 新版采用 `board-flow-1`，重放旧快照请保留[旧版代码](https://github.com/aa1805370178-dot/ai-topic-radar/tree/9cb9498)。请勿手工改写快照版本或校验值 |

---

## 历史设计归档

下文为 v2 立项时的原始方案，保留当时的约束和取舍。当前实现、接口和部署方式以本页上半部分及 [README](README.md) 为准。

### 热点雷达 v2 设计方案

## 一、现状架构诊断（为什么旧设计跑不通）

基于现有代码（`radar.py`、`boards.py`、`sources.py`、`ranking.py`、`daily.py`、`daily_sources.py`）以及 `data/radar.sqlite` 中过去 6 天（148 轮定时运行）的真实运行数据，旧版存在五个根源性设计问题：

### 1. 被“手机免登录 + 一次性简报推送”绑死，造成两套割裂实现
- 仓库同时维护了两套互不兼容的链路：`radar.py`（PC 定时 CLI + TikHub 付费搜索 + ntfy/QQ 推送）与 `daily.py` / `daily_sources.py` + `android/`（手机端免登录抓取与企业开放平台接口）。
- 实测 `data/radar.sqlite`（148 轮运行）结果：
  - `works` 共 2269 条，其中 **B站 2007 条，微博 0 条，抖音 0 条，小红书 0 条**（除 B站外，其余三个平台几乎没有作品级数据，仅依赖第三方 GitHub Pages 公开热榜快照命中 89 条热搜词）。
  - `signals` 表记录数为 **0**——连续 6 天跑完 148 轮，**一次“多作者升温”都未触发**，`data/最新简报.md` 长期空窗。

### 2. 数据模型面向“短窗一次性快照”，无法支撑长期流量曲线
- **核心指标被丢弃**：`samples(platform, id, t, n)` 只保存单一评论数 `n`，播放量（`views`）、点赞（`likes`）、收藏、转发、弹幕以及热榜热度值（`heat`）均未入库。
- **回访池饥饿（Starvation）导致采样断裂**：`radar.py` 将 B站分区新卡片与历史回访列表合并后直接截断 `[:40]`，新卡片占满配额导致老作品迅速掉出回访队列——2007 条 B站作品平均仅采样 **2.9 次**，根本形成不了连续时间序列。
- **硬截断历史数据**：`radar.py` 30 天强制清理；`corpus()` 只加载近 48 小时作品和近 8 小时采样；`ranking.py` 写死“近 3 小时 vs 前 3 小时”短窗对比，完全看不到话题 3 天、7 天、30 天的起量、跨平台传导、波峰与衰减周期。

### 3. 缺少一等公民“追踪话题（Topic）”实体
- 旧版的 `social_queries` / `mobile_queries` 只是每次执行一次关键词搜索，结果平铺在 `works` 表中，没有建立“话题 → 长期追踪作品池 → 分级持续回访 → 按平台聚合时序曲线”的闭环。

### 4. 未充分利用 PC 本地的登录态与密钥能力
- 桌面端可以直接使用本地持久化的浏览器登录态（Playwright Persistent Profile）、读取本地 Chrome/Edge Cookie（`browser_cookie3`）以及统一管理各类平台 Cookie / API Key，但旧版未提供本地凭证库、登录状态探测、过期告警与快捷登录入口，导致微博、抖音、小红书因登录墙长期空白。

### 5. 缺少可视化分析后台
- 现有产物只有静态 Markdown 文件与字数受限的手机推送，无法交互查看多平台流量曲线、切换时间跨度、切换绝对量/增速/跨平台归一化指数，也无法点击波峰钻取对应的爆款作品。

---

## 二、新版目标与核心架构（v2）

将项目从“短窗一次性搜索 + 文本简报”升级为 **PC 本地常驻的「话题长期多平台流量追踪与分析后台」**。

### 核心设计原则
1. **话题驱动的长期追踪闭环**：用户添加关心的长期话题（关键词、别名、排除词、平台、采样周期），后台自动完成“发现新增作品 + 对已有作品池持续回访 + 聚合多平台流量曲线”。
2. **双阶段 + 分级回访机制（彻底消灭断采样）**：
   - **发现阶段（Discovery）**：按策略从各平台检索新发布的相关作品和热榜词条，挂载到 `topic_works`。
   - **分层回访阶段（Tiered Resampling）**：
     - `pinned`（手工钉选）和 `hot`（发布 72h 内或最近 6h 有明显增长的作品）：每轮必回访；
     - `warm`（3–14 天内或仍有余温的作品）：每 4–6 小时回访；
     - `cold`（14–30 天长尾作品）：每 24 小时回访；
     - 独立预算分配，不因新发现作品挤掉老作品的连续曲线采样。
3. **PC 本地凭证库 + 多通道自适应降级**：
   - 支持三种凭证来源：
     1. **Playwright 持久化浏览器登录**：一键拉起本机 Chrome（独立 profile 保存在 `data/browser_profiles/<platform>`），用户手动扫码/登录后持久复用登录态；
     2. **本地浏览器 Cookie 导入 / 手动粘贴 Cookie**：通过 `browser_cookie3` 读取本机 Chrome/Edge Cookie 或手工粘贴，统一写入本地 `data/secrets.json`；
     3. **API 密钥**：统一管理 TikHub Token、微博/抖音开放平台 AppID & Secret 等。
   - 每个平台按优先级自动降级（例如：`登录态直连/Cookie → 开放平台 API → TikHub → 公开接口/公开热榜快照`），单平台未登录不影响其他平台运行，并在 UI 中清晰展示认证健康状态与降级原因。
4. **本地 Web 可视化后台（零前端构建、离线可用）**：
   - 基于 FastAPI + Uvicorn（默认监听 `127.0.0.1:8765`），静态托管 `web/`（原生 HTML/CSS/JS + 自研高精度交互式 SVG 多平台折线图，零外部 CDN 依赖、暗色专业数据看板风格）。
5. **非破坏性兼容**：
   - 保留现有 `radar.py`、`boards.py`、`ranking.py`、`sources.py`、`daily.py`、`daily_sources.py` 及原有 23 个单元测试继续通过。
   - 启动时自动无损迁移 `data/radar.sqlite` 中现有历史数据到新表结构，不丢失已采集的 6 天数据。

---

## 三、技术栈与运行环境约束

- 历史方案在 Python 3.11.13 环境验证。
- 已确认预装依赖（无需新增必须安装的第三方包）：
  - `fastapi`, `uvicorn`, `httpx`, `requests`, `aiohttp`, `playwright`, `browser_cookie3`, `sqlite3`, `tzdata`
- 本机已安装浏览器：`C:\Program Files\Google\Chrome\Application\chrome.exe`、`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`。
- 数据库：SQLite 3（启用 `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;`）。

---

## 四、数据库 Schema 设计（在 `data/radar.sqlite` 上平滑扩展）

保留旧表（`works`, `samples`, `runs`, `signals`, `sent`, `boards`, `board_items`, `clock_state`），新增以下长期追踪表：

### 1. `topics`（长期追踪话题表）
```sql
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    keywords_json TEXT NOT NULL,          -- JSON 数组：搜索与匹配关键词
    exclude_json TEXT NOT NULL DEFAULT '[]',
    platforms_json TEXT NOT NULL,         -- JSON 数组：["B站","微博","抖音","小红书"]
    status TEXT NOT NULL DEFAULT 'active',-- active | paused | archived
    interval_minutes INTEGER NOT NULL DEFAULT 60,
    discover_every_n INTEGER NOT NULL DEFAULT 2, -- 每 N 轮执行一次发现，其余轮次专注回访
    notes TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_discovered_at INTEGER NOT NULL DEFAULT 0,
    last_sampled_at INTEGER NOT NULL DEFAULT 0
);
```

### 2. `topic_works`（话题与追踪作品关联表）
```sql
CREATE TABLE IF NOT EXISTS topic_works (
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    work_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'discovery', -- discovery | manual_pin | legacy_import
    pinned INTEGER NOT NULL DEFAULT 0,
    tracking_tier TEXT NOT NULL DEFAULT 'hot', -- hot | warm | cold | stopped
    added_at INTEGER NOT NULL,
    last_tracked_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (topic_id, platform, work_id)
);
CREATE INDEX IF NOT EXISTS idx_topic_works_tier ON topic_works(topic_id, tracking_tier, last_tracked_at);
```

### 3. `work_metrics`（作品多维长期时序表）
```sql
CREATE TABLE IF NOT EXISTS work_metrics (
    platform TEXT NOT NULL,
    work_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    views INTEGER,
    likes INTEGER,
    comments INTEGER,
    shares INTEGER,
    collects INTEGER,
    danmaku INTEGER,
    engagement REAL,
    raw_source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, work_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_work_metrics_ts ON work_metrics(ts);
CREATE INDEX IF NOT EXISTS idx_work_metrics_work ON work_metrics(platform, work_id, ts);
```
- `engagement` 综合互动分计算公式（缺失指标自动按 0 跳过，若全部为空则为 NULL）：
  `comments * 3.0 + shares * 2.0 + collects * 1.5 + likes * 1.0 + danmaku * 0.5`

### 4. `topic_timeseries`（话题 × 平台聚合时序表）
```sql
CREATE TABLE IF NOT EXISTS topic_timeseries (
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    bucket_ts INTEGER NOT NULL,           -- 对齐到小时整点（或采样时间戳）
    tracked_works INTEGER NOT NULL DEFAULT 0,
    new_works INTEGER NOT NULL DEFAULT 0,
    active_authors INTEGER NOT NULL DEFAULT 0,
    top_author_share REAL NOT NULL DEFAULT 0,
    total_views INTEGER NOT NULL DEFAULT 0,
    total_likes INTEGER NOT NULL DEFAULT 0,
    total_comments INTEGER NOT NULL DEFAULT 0,
    total_shares INTEGER NOT NULL DEFAULT 0,
    total_collects INTEGER NOT NULL DEFAULT 0,
    total_engagement REAL NOT NULL DEFAULT 0,
    delta_views REAL NOT NULL DEFAULT 0,
    delta_likes REAL NOT NULL DEFAULT 0,
    delta_comments REAL NOT NULL DEFAULT 0,
    delta_shares REAL NOT NULL DEFAULT 0,
    delta_collects REAL NOT NULL DEFAULT 0,
    delta_engagement REAL NOT NULL DEFAULT 0,
    board_best_rank INTEGER,
    board_max_heat INTEGER,
    normalized_index REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (topic_id, platform, bucket_ts)
);
CREATE INDEX IF NOT EXISTS idx_topic_ts_query ON topic_timeseries(topic_id, bucket_ts);
```

### 5. `board_snapshots`（增强版热榜时序表，补齐热度值）
```sql
CREATE TABLE IF NOT EXISTS board_snapshots (
    platform TEXT NOT NULL,
    board TEXT NOT NULL DEFAULT '主榜',
    ts INTEGER NOT NULL,
    title TEXT NOT NULL,
    rank INTEGER NOT NULL,
    heat INTEGER,
    url TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, board, ts, title)
);
CREATE INDEX IF NOT EXISTS idx_board_snapshots_ts ON board_snapshots(platform, ts);
```

### 6. `collector_runs`（采集运行审计与健康日志）
```sql
CREATE TABLE IF NOT EXISTS collector_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER,
    platform TEXT NOT NULL,
    stage TEXT NOT NULL,                  -- discover | resample | board | aggregate
    adapter TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    finished_at INTEGER NOT NULL,
    ok INTEGER NOT NULL,
    items_found INTEGER NOT NULL DEFAULT 0,
    items_sampled INTEGER NOT NULL DEFAULT 0,
    auth_status TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_collector_runs_time ON collector_runs(started_at DESC);
```

### 历史数据兼容与迁移策略
- `migrate_legacy_data(db)` 幂等执行：
  1. 将旧 `samples(platform, id, t, n)` 中尚未存在于 `work_metrics` 的记录导入 `work_metrics(comments=n, engagement=n*3.0, raw_source='legacy_samples')`；
  2. 将旧 `board_items` 导入 `board_snapshots(board='公开热榜')`；
  3. 仅在 `topics` 为空时，自动创建一个默认话题（例如“AI 综合热点”，沿用 `config.json` 中的 `board_keywords`），并关联近 7 天已有 B站作品，以便用户首次打开后台就能立即看到历史曲线。

---

## 五、核心模块设计

```
项目根目录/
├── DESIGN.md
├── radar_cli.py                   # CLI 入口：serve / run-once / migrate / add-topic / auth-status
├── start_dashboard.ps1            # Windows 启动本机面板，优先使用项目虚拟环境
├── tracker/
│   ├── __init__.py
│   ├── db.py                      # WAL 连接、Schema 初始化、旧库无损迁移、CRUD 与时序查询
│   ├── vault.py                   # 本地凭证库（data/secrets.json、脱敏输出、browser_cookie3 导入、Playwright 登录会话管理）
│   ├── analytics.py               # 单作品增量计算（过滤回退/异常间隔）、平台聚合、跨平台归一化指数、波峰识别
│   ├── scheduler.py               # 后台常驻调度器（线程安全、防重入锁、分层回访 hot/warm/cold、手动触发采样）
│   ├── server.py                  # FastAPI REST API + 静态 Web 后台托管
│   └── adapters/
│       ├── __init__.py            # 平台适配器注册表与降级调度
│       ├── base.py                # NormalizedWork, MetricPoint, BoardEntry, AuthCheckResult
│       ├── bilibili.py            # B站：Cookie/公开 Web API 搜索 + 详情 + 热榜 → TikHub 备选
│       ├── weibo.py               # 微博：Cookie Web/H5 搜索与详情 + 开放平台 + TikHub + 公开热榜
│       ├── douyin.py              # 抖音：Playwright 持久化登录态/Cookie 采集 + 开放平台 + TikHub + 公开热榜
│       ├── xiaohongshu.py         # 小红书：Playwright 持久化登录态/Cookie 采集 + TikHub + 公开热榜
│       └── public_boards.py       # 公开热榜快照采集（兼容 boards.py）
├── web/
│   ├── index.html                 # 后台主页
│   ├── styles.css                 # 深色现代化数据工作台样式
│   └── app.js                     # 话题管理、交互式多平台 SVG 流量曲线图、钻取面板、凭证与登录管理弹窗
└── tests/
    ├── test_tracker_db.py
    ├── test_tracker_analytics.py
    ├── test_tracker_vault.py
    └── test_tracker_api.py
```

### 1. 本地凭证与登录态管理 (`tracker/vault.py`)
- 存储位置：`data/secrets.json`（本地独享，并在 `.gitignore` 中明确忽略 `data/secrets.json` 和 `data/browser_profiles/`）。
- 结构示例：
  ```json
  {
    "platforms": {
      "B站": {"cookie": "", "updated_at": 0, "source": ""},
      "微博": {"cookie": "", "app_id": "", "app_secret": "", "updated_at": 0, "source": ""},
      "抖音": {"cookie": "", "app_id": "", "app_secret": "", "updated_at": 0, "source": ""},
      "小红书": {"cookie": "", "updated_at": 0, "source": ""}
    },
    "tikhub": {"token": "", "updated_at": 0}
  }
  ```
- 同时兼容读取现有环境变量（`RADAR_TIKHUB_TOKEN` 等）作为后备，但界面保存的凭证优先持久化在 `data/secrets.json`。
- **一键读取浏览器 Cookie**：调用 `browser_cookie3.chrome(domain_name=...)` / `browser_cookie3.edge(...)` 提取指定平台域名 Cookie；如遇 Windows Chrome 进程锁或 DPAPI 限制，捕获异常并返回清晰的友好提示（引导使用“一键打开浏览器登录”或手动粘贴 Cookie）。
- **一键打开浏览器登录（Playwright Persistent Context）**：使用本机 Chrome（`executable_path` 自动探测）+ `data/browser_profiles/<platform_slug>` 启动有头浏览器打开对应平台官网；用户登录后点击“保存并同步 Cookie”，自动从上下文导出 Cookie 存入 `vault` 并记录登录有效状态。
- **严格脱敏**：所有 API 返回与日志只暴露 `configured: bool`、`masked_preview`（如 `SESSDATA=***abcd`）、`source`、`updated_at`、`verified_ok`、`verified_message`，绝不泄漏明文密钥/完整 Cookie。

### 2. 跨平台流量统计与归一化 (`tracker/analytics.py`)
- **增量计算（防脏数据）**：
  - 对每条作品按 `ts` 排序，计算相邻两个有效快照的增量 `delta = max(0, cur - prev)`；
  - 若计数回退（`cur < prev`），增量记为 `0` 而非负数，不污染整条曲线；
  - 对相邻采样点按小时桶分配增量，避免不同平台采样时间偏差导致曲线错位。
- **跨平台可比归一化指数 (`normalized_index`, 0–100)**：
  - B站偏播放量/弹幕、微博偏转发/评论、小红书偏点赞/收藏、抖音偏点赞/评论，量级相差 10–100 倍；
  - 对每个平台单独计算该平台下的单位时间加权互动增量 + 播放/热度贡献，按平台基准尺度做对数压缩 `100 * (1 - exp(-scaled / k))`（或基于平台基线 `log1p(delta / baseline)` 映射到 0–100），使四条平台曲线能同屏直观对比走势、谁先起量、何时见顶。
  - 同时保留原始指标视角（`delta_engagement`、`total_engagement`、`delta_comments`、`delta_views`、`delta_likes`、`board_best_rank`），用户可随时在图表上方切换。

### 3. 后台调度器 (`tracker/scheduler.py`)
- 随 FastAPI 服务启动（通过 lifespan 管理），每分钟唤醒检查各 `active` 话题是否到达 `interval_minutes`；
- 使用进程内锁 + SQLite 乐观状态更新防止同一话题并发重入；
- 支持界面点击“立即采样”异步执行单话题完整采集（发现 + 分层回访 + 聚合），并在前端实时展示采样进度与日志；
- CLI 模式 `radar_cli.py run-once` 复用同一套采样管线，可无缝接入 Windows 计划任务。

### 4. REST API 契约 (`tracker/server.py`)
- `GET /api/overview`：全局指标、平台认证状态摘要、各话题 7 天迷你趋势数据
- `GET /api/topics` / `POST /api/topics` / `PATCH /api/topics/{topic_id}` / `DELETE /api/topics/{topic_id}`
- `POST /api/topics/{topic_id}/pin-work`：根据 URL 解析平台与作品 ID，立即加入该话题长期钉选追踪池
- `POST /api/topics/{topic_id}/sample`：手动触发单话题采样（返回 task/run 状态）
- `GET /api/topics/{topic_id}/curves`：参数 `range=24h|7d|30d|all`、`granularity=raw|hour|day`、`metric=normalized_index|delta_engagement|total_engagement|delta_comments|delta_views|delta_likes|board_rank`、`platforms=B站,微博,抖音,小红书`
- `GET /api/topics/{topic_id}/works`：参数 `platform`、`bucket_ts`（可选，按曲线时间桶钻取贡献作品）、`sort`、`limit`
- `GET /api/works/{platform}/{work_id}/history`：单作品完整多维历史曲线
- `GET /api/auth/status`
- `POST /api/auth/credentials`
- `POST /api/auth/browser-import/{platform}`
- `POST /api/auth/browser-login/{platform}`
- `POST /api/auth/verify/{platform}`
- `GET /api/runs?limit=50`
- `GET /` 及静态资源 `/assets/*`：托管 `web/`

### 5. 前端分析后台 (`web/`)
采用简洁、高信息密度的深色数据看板布局，零外部 CDN 依赖：
1. **顶部状态栏**：项目标题、后台调度器运行状态（运行中/暂停 + 下次调度倒计时）、四平台登录态指示灯（点击直达认证管理弹窗）、“立即全量采样”按钮。
2. **左侧话题栏**：
   - “+ 新建长期追踪话题”按钮（支持填写话题名、关键词、排除词、平台勾选、采样周期）；
   - 话题卡片列表：名称、状态、追踪作品数、24h 增量趋势百分比、内嵌迷你 Sparkline 曲线。
3. **主内容区（选中话题）**：
   - **KPI 概览卡**：总追踪作品数、近 24h 新增互动、当前领跑平台、最高热榜位次、活跃作者数。
   - **多平台流量曲线图（核心组件）**：
     - 纯原生高精度交互式 SVG 折线图：支持四平台独立配色（B站粉 `#FB7299`、微博橙 `#FF8200`、抖音青 `#00F2EA`、小红书红 `#FF2442`）；
     - 工具栏：时间范围（24h / 7d / 30d / 全部）、指标切换（跨平台热度指数 / 互动增速 / 累计互动 / 评论增量 / 播放增量 / 热榜排名）、粒度切换（原始 / 小时 / 天）、平台显示开关；
     - 交互：鼠标悬停显示垂直准星与所有平台同期精确数值 Tooltip；点击任意时间点锁定该时间桶，联动刷新下方作品列表。
   - **波峰/追踪作品明细区**：
     - 支持“手动添加作品链接追踪”输入框；
     - 按平台筛选、按当期增量/总互动排序；
     - 点击任意作品展开该作品的独立长期增长曲线抽屉/弹窗。
4. **凭证与登录管理弹窗（Auth & Vault）**：
   - 分平台卡片（B站、微博、抖音、小红书 + TikHub）：展示当前认证方式、状态徽章、脱敏凭证预览；
   - 操作按钮：`从浏览器导入 Cookie`、`打开浏览器扫码登录`、`手动配置 Cookie/密钥`、`测试连通性`。
5. **采集健康日志抽屉**：展示最近 50 条 `collector_runs` 记录（时间、话题、平台、适配器、成功/失败原因、采样条数）。

---

## 六、验收标准

1. **兼容旧测试**：使用 `python -m unittest test_radar.py test_daily.py` 原有 23 个单元测试全部通过。
2. **新增完整单元测试**：`python -m unittest discover -s tests` 全部通过，覆盖：
   - SQLite WAL Schema、旧库无损迁移、分层回访队列不饥饿；
   - 多维指标增量计算、计数回退保护、时间桶聚合、跨平台归一化指数；
   - 本地凭证库存储、脱敏展示、适配器降级链；
   - FastAPI 全部核心接口（总览、话题 CRUD、钉选作品、手动采样、曲线查询、作品钻取、认证状态与更新、日志）。
3. **端到端实跑验证**：
   - 成功迁移现有 `data/radar.sqlite`（不破坏原有数据）；
   - 启动 FastAPI 服务，验证 `GET /`、`GET /api/overview`、`GET /api/topics`、`GET /api/topics/{id}/curves`、`GET /api/auth/status` 均返回 HTTP 200 与正确结构；
   - 至少验证 B站 + 公开热榜真实采集可入库并产出可渲染的曲线数据点。

# AI 热点雷达

> **免责声明摘要**
>
> - **本项目仅提供本地数据可视化与统计框架，仅供个人学术与技术研究使用；**
> - **项目不内置、不提供、不存储任何第三方平台的账号凭证、绕过风控手段或原始业务数据；**
> - **使用者必须在遵守目标平台《用户服务协议》及 robots.txt 规范的前提下，使用个人合法授权凭证进行低频测试，严禁用于商业数据售卖、高频并发抓取或侵犯他人隐私；**
> - **因使用者违反上述规定引发的一切账号封禁或法律责任由使用者自行承担，收到权利人通知后作者将第一时间协助移除相关适配模块。**
>
> 权利人通知及移除请求邮箱 <aa1805370178@gmail.com> · 交流 QQ 群 `426652308`
>
> [完整免责声明](DISCLAIMER.md) · [MIT 许可证](LICENSE)

AI 热点雷达是面向 Agent 的长期流量分析工具，追踪 B站、微博、抖音和小红书的话题。它用本地 SQLite 保存作品、榜单和历次采样，让你同时查看流量曲线、波峰、贡献作品和认证覆盖。仪表盘默认打开近 24 小时，也可以切到近 7 天、近 30 天和全部历史。

- **仪表盘**支持按平台和指标查看曲线，从时间桶下钻到作品，并复制中文 Markdown 摘要。
- **定时采样**支持设置话题周期与发现频率，通过仪表盘调度、Windows 计划任务或 macOS / Linux cron 积累数据。
- **深度分析**以本地采样为线索，调用可选的本机 Agent 核验一手来源，保存报告和历史记录。

## 四阶段工作流

**① 流量采集 → ② 语义清洗 → ③ 算法分析（群体共振 vs 单作驱动 + 8 项动力学 + 总榜/分平台）→ ④ 接入任意 Agent 四层下钻**

1. **多平台采集**　把 B站、微博、抖音和小红书的观测写入本地 SQLite，也可接收外部采集工具提供的观测。
2. **本地语义清洗**　有 CUDA 和 `sentence-transformers` 时自动优先使用 `Qwen/Qwen3-Embedding-0.6B`（GPU FP16）。无 CUDA 时自动使用 `BAAI/bge-small-zh-v1.5`（CPU）。
3. **算法分析**　用作品增量集中度识别驱动结构，并按综合共振热度、原始互动增量、作者数或爆发增速查看总榜和分平台榜。整体话题和子话题均提供新增作品速度、播放增速、流量加速度、新增作者、跨平台传播、小作者超额倍数、供给增长和饱和指数，并附生命周期判定。
4. **Agent 四层下钻**　依次读取整体与平台概况、子话题榜单、簇内作品占比、单作品小时增量，最后核验一手来源。可通过 MCP、CLI、REST 或仪表盘的「复制分析 Prompt」接入。

采集和外部写入会为话题排队运行本地语义清洗。仪表盘的「自动清洗子话题与大板块」可手动启动聚类、切换总榜与平台榜、按驱动结构筛选，并展开作品查看全簇增量占比。「优先使用 Qwen GPU」默认按本机可用性勾选，手动切换会应用于后续手动运行。

子话题用距离质心最近的作品标题和至多 4 个关键词呈现。系统将少于两位已知作者或平均质心相似度低于 0.62 的簇归入噪声，以同模型余弦相似度至少 0.80 的一对一匹配延续子话题 ID。EVoC 提供多层密度聚类，关键词使用 soft-c-TF-IDF。CPU 模式由 FastEmbed 编码，无需 PyTorch。已有 PyTorch 的环境可安装 Turftopic，由其提供 soft-c-TF-IDF 计算。

```powershell
python -m pip install -r requirements-cluster.txt
python radar_cli.py cluster --topic-id 1
```

启用 GPU 自动探测前，先按显卡环境安装 CUDA 版 PyTorch，再安装 GPU 依赖。已有 CUDA 版 PyTorch 时可直接运行下列命令。也可用 `python -m pip install ".[cluster]"` 或 `python -m pip install ".[cluster,gpu]"` 安装项目和对应依赖。

```powershell
python -m pip install -r requirements-gpu.txt
python radar_cli.py cluster --topic-id 1
```

默认命令会自动选择模型。`--gpu` 显式优先尝试 Qwen，加载失败时给出提示并回退；`--cpu` 强制使用 CPU。CLI 的 JSON 和终端摘要都会显示实际模型。

首次使用会下载公开模型文件，作品文本在本机编码。模型缓存可供之后离线复用，SQLite 按平台、作品及编码模型复用向量。神经编码器不可用时会尝试轻量 TF-IDF，基础安装缺少数值依赖时会显示安装提示。默认使用近 72 小时内有跟踪活动的作品，样本稀疏时使用全部可用作品。子话题趋势按小时使用增量计算，突增倍数比较最近两个完整小时与之前六个小时的每小时平均互动增量。基线为零时，有增量则显示近期每小时增量，无增量则显示 1。

仪表盘运行采集调度期间和系统计划采样会后台检查 SQLite 维护，自动维护每 24 小时最多运行一次。可在「采集日志」中点击「清理日志与缓存」，或执行 `python radar_cli.py maintenance`。默认保留近 30 天且最多 2,000 条采集日志。更早的采样按作品和 UTC 日保留互动峰值，同值保留最新采样。空闲 SQLite 页可供后续写入复用，WAL 在没有读事务阻挡时会截断。

## 三层安装

| 层级 | 需要准备 | 可用功能 |
| --- | --- | --- |
| **L1 基础看板（0 AI 依赖）** | Python 3.11+ 和浏览器 | 通过 `install.ps1` 或 `install.sh` 安装采样、曲线、作品和中文摘要。 |
| **L2 前端一键深度分析（可选，自动探测本机 CLI）** | 已安装并登录的 Agent CLI，或自定义 stdin → stdout 命令 | 面板复用本机登录，生成 Markdown 报告。没有可用 CLI 时可一键复制分析 Prompt。 |
| **L3 Agent 生态联动（可选插件）** | 支持插件或 MCP 的 Agent 客户端 | 可接入 MCP Server、`SKILL.md`、原生 DSH 插件或 WorkBuddy 自定义连接器。 |

### L1 基础看板

在项目目录运行对应脚本。安装脚本创建 `.venv`、安装 Python 依赖并迁移现有 SQLite 数据。首次启动会创建默认的「AI 综合热点」话题。

**Windows PowerShell**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\start_dashboard.ps1
```

**macOS / Linux**

```bash
bash install.sh
bash start_dashboard.sh
```

打开 [本地仪表板](http://127.0.0.1:8765)。Windows 脚本默认会打开浏览器，macOS / Linux 脚本在当前终端运行。使用已有 Python 环境时，可通过 `RADAR_PYTHON` 指定解释器。预先安装好的 `.venv` 优先使用。

你可以先创建话题、填入关键词和排除词、选择平台，再点击「立即采样」。首次采样建立基线，后续采样形成增量。部分平台只提供公开热榜，登录、开放平台授权及备用渠道的配置步骤见[凭证指南](docs/CREDENTIALS.md)。

## 长期采样

面板运行时，调度器每分钟检查到期话题。要在关闭面板后继续积累数据，可以安装每小时的系统任务。系统任务检查各启用话题是否到期，短于一小时的采样周期由常驻面板处理。避免两套调度重复轮询时，可用 `-NoScheduler` 或 `--no-scheduler` 启动面板。

| 操作 | Windows PowerShell | macOS / Linux |
| --- | --- | --- |
| 注册或更新 | `.\setup_schedule.ps1` | `bash setup_schedule.sh` |
| 注册后立即检查 | `.\setup_schedule.ps1 -RunNow` | `bash setup_schedule.sh --run-now` |
| 查看系统状态 | `.\setup_schedule.ps1 -Status` | `bash setup_schedule.sh --status` |

Windows 任务名为 `Lux-AI-Topic-Radar-Tracker`，在当前用户已登录时运行。cron 使用当前用户的 crontab，输出写入 `data/cron.log`。在面板的「采集日志」可查看每个平台的运行情况。

## L2 前端一键深度分析

打开话题详情的「本机 Agent 深度分析」。面板自动检测 `agy`（Antigravity）、`codex`、`claude`、`dsh`（DeepSeek Harness）和 `codebuddy`（WorkBuddy / CodeBuddy）。CLI 的安装与登录在各工具内完成。选择时间范围和 Agent 后点击「深度分析」，报告和历史保存在本地 SQLite。

在「自定义命令」中可以覆盖内置参数，也可以填写自定义 CLI。模板通过 UTF-8 stdin 接收提示词，通过 stdout 返回 Markdown。配置存放在本机 `data/agent_cli.json`，留空覆盖项即可恢复默认参数。没有可用 CLI 时，点击「复制分析 Prompt」，粘贴到常用的 Agent 或聊天工具即可继续核验。

## ④ 通用 Agent 接入与四层下钻

Claude Code、OpenAI Codex、Antigravity、OpenClaw、DeepSeek Harness（DSH）、Gemini CLI、自定义 CLI 和其他 MCP 客户端可按自身支持的方式接入同一个雷达。网页 AI 可以直接使用仪表盘生成的分析 Prompt。

| 接入方式 | 快速开始 |
| --- | --- |
| MCP（stdio） | 配置客户端运行 `python -m tracker.mcp_server`。原生 DSH 插件提供同名工具。 |
| CLI | 从项目目录运行下表的命令。需要刷新聚类时运行 `python radar_cli.py cluster --topic-id 1`。标准输出为 JSON。 |
| REST API | 启动仪表盘后，以 `http://127.0.0.1:8765` 为基址调用下表的 GET 路径。 |
| 本机 Agent / 网页 AI | 在「本机 Agent 深度分析」运行已登录的 CLI，或用「复制分析 Prompt」带走四层研判简报。 |

**`radar_agent_summary` → `radar_topic_clusters` → `radar_cluster_works` → `radar_work_history`**

| 层 | MCP / DSH | CLI（以 `python radar_cli.py` 开头） | REST |
| --- | --- | --- | --- |
| 1 · 全盘与分平台总览 | `radar_agent_summary(topic_id=1, period="24h")` | `agent-summary --topic-id 1 --range 24h` | `/api/agent/summary?topic_id=1&range=24h` |
| 2 · 总榜与分平台榜 | `radar_topic_clusters(topic_id=1, period="24h", platform="微博", sort="resonance")` | `clusters --topic-id 1 --platform 微博 --sort resonance` | `/api/topics/1/clusters?range=24h&platform=微博&sort=resonance` |
| 3 · 簇内作品占比 | `radar_cluster_works(topic_id=1, cluster_id=42, range="24h", platform="微博")` | `cluster-works --topic-id 1 --cluster-id 42 --platform 微博` | `/api/topics/1/clusters/42/works?range=24h&platform=微博` |
| 4 · 作品小时增量 | `radar_work_history(platform="微博", work_id="作品ID", range="24h")` | `work-history --platform 微博 --work-id 作品ID --range 24h` | `/api/works/微博/作品ID/history?range=24h` |

从上一步结果取得真实的 `cluster_id`、`platform` 和 `work_id`。先辨别群体共振与单作驱动，再对比同一窗口的总榜和各平台榜。下钻时用 `share_of_cluster_delta` 核对单作占全簇的增量比例，再用 `hourly_deltas` 对照单作何时启动、加速或降温。最后联网核验官方发布和平台原帖。

### 榜单与窗口口径

- 榜单支持 `24h`、`7d`、`30d`、`all`。`sort` 支持 `resonance`（默认）、`total`（原始互动增量）、`cross_platform`（至少两个平台有成员作品，按全簇共振热度排序）、`spike`、`discussion`（作者数、作品数依次降序）。`drive_type` 可选 `group_resonance`、`single_hit`、`mixed`、`quiet`。`limit` 默认 20，最多 100，簇内作品可用 `offset` 翻页。
- `platform_summary` 始终返回总榜及已配置平台的共振榜首和簇数。指定 `platform` 时，一般排序及驱动筛选按该平台的 `platform_stats` 计算。各簇根字段为全簇数据，`top_works` 和簇内分页仅显示所选平台的作品。作品的 `share_of_cluster_delta` 始终使用全簇同窗口增量作分母，增量为零时返回 `null`。
- 共振热度在 0–100 之间。计算对数化的长尾增量、总增量、作者数与增长作品数，再结合跨平台互动比例与近期加速。单作驱动的分数乘以 0.55–0.65。总互动增量单独保留。SQLite 聚类时保存近 24 小时快照，查询时按选定窗口对当前簇成员的小时增量重算。
- 至少 3 件作品增长，且 Top1 低于 60%，或至少 3 件作品增长、成员覆盖两个平台且去掉 Top1 后仍有至少 100 互动增量，判为群体共振。满足跨平台规则且 Top1 达到 70% 的簇会额外标出集中度。其余有增量的簇按 Top1 达到 70% 或仅一件作品增长判为单作驱动，其余为头部带动。零增量归为存量讨论。

`clusters` 返回的 `model_name` 是最近一次聚类实际使用的模型，`gpu_available` 表示当前主机是否具备 Qwen GPU 的运行条件。话题和子话题的 `metrics` 以 `window_end` 为终点，比较最近两个完整小时和此前六小时。缺少可比观测或基线时，相关值为 `null`。

| 客户端 | 快速开始 |
| --- | --- |
| Claude Code | 激活 `.venv`，从项目目录启动 `claude`，启用项目内的 `.mcp.json` |
| Codex CLI | 在 `config.toml` 添加 `[mcp_servers.ai-topic-radar]`，指向虚拟环境的 Python |
| Antigravity | 在 MCP 管理中添加 stdio 服务，或安装预打包插件 |
| DeepSeek Harness | 使用 Node.js 22.5+，运行 `dsh plugin --profile web add <插件目录的绝对路径>` |
| OpenClaw / Gemini CLI / 其他 Agent | 在支持 stdio 的客户端配置 MCP；也可让 Agent 执行上述 CLI 命令或请求本机 REST API |
| WorkBuddy / CodeBuddy | 在桌面端添加自定义 MCP 连接器，或运行 `codebuddy --mcp-config .mcp.json` |

可复制的 MCP 配置、技能安装和 DSH 自动启动示例见 [MCP 与插件接入指南](docs/AGENT_SETUP.md)。

可用 `GET /ping` 检查服务，或用 `GET /api/schedule` 查看采样状态。安装项目后也可用 `radar-cli mcp` 启动 stdio 服务。原生 DSH 插件通过本地 HTTP 调用同一 API。

### 录屏演示

1. 打开已有连续采样的话题，选「近 24 小时」，展示各平台曲线、主要波峰和贡献作品。
2. 展开「自动清洗子话题与大板块」，展示状态栏中的模型名称，选一个子话题查看代表作、生命周期和小作者超额倍数。
3. 点击「复制分析 Prompt」并粘贴到网页 AI，或在 MCP 客户端调用上面的两个工具。可以提问「用近 24 小时的波峰、子话题和代表作解释热度从哪里来。给出一个可拍的选题，附一手链接，并说明哪些平台采样受限。」

## 架构理念：采集与分析解耦（BYOD / 标准写入接口）

AI 热点雷达把本地 SQLite 作为长期时序引擎和 Agent 的跨会话记忆。平台接口与风控策略会变动，依赖反爬对抗的采集器很容易失效。采用 BYOD 后，你可以自行选择、替换或升级有权使用的采集来源，雷达负责保存结构化观测、聚合曲线和生成摘要。

```text
[External APIs / board snapshots / local collectors / Agent tools]
                              |
                              v
[POST /api/topics/{id}/ingest or radar_ingest_metrics (MCP / DSH)]
                              |
                              v
[Local SQLite: works, counters, boards, audit log, hour/day series]
                              |
                              v
[Dashboard curves / Agent summaries and long-term history]
```

启动本地面板后，把下面的 JSON 保存为 UTF-8 的 `ingest.json`，将命令中的 `1` 替换为目标话题 ID。

```json
{
  "source": "my-collector",
  "works": [
    {"platform": "B站", "work_id": "BV1Ab411c7ZZ", "title": "AI 示例作品", "views": 1200, "likes": 80}
  ]
}
```

```bash
curl http://127.0.0.1:8765/api/topics/1/ingest -H "Content-Type: application/json" --data-binary "@ingest.json"
```

用 `works` 写入累计指标，用 `boards` 写入榜单快照，每种最多 200 条。省略 `ts` 时用接收时间，回填时传入观测时间的 Unix 秒。同一作品的首条记录建立基线，后续观测用于计算增量。要在话题曲线中查看写入的数据，请启用对应平台。榜单标题还需符合话题关键词和排除词。[写入字段与 Agent 示例](docs/AGENT_SETUP.md#写入外部观测)

## 其他可选数据与消息来源

用户可在遵守目标平台服务条款、`robots.txt` 和各项目独立许可的前提下，自行接入以下来源。

1. **官方开放平台**。使用微博开放平台获批的数据能力，或通过抖音开放平台已获授权的企业应用获取数据。抖音权限取决于应用类型与审批结果。[微博开放平台](https://open.weibo.com/) · [抖音热点视频能力](https://developer.open-douyin.com/capacity-center-page/capacity-detail/7180573594794065975)
2. **公开热榜快照与榜单聚合源**。将公开 JSON 中的标题、排名和可选热度转换为 `boards`。[hot-search-crawler](https://github.com/solarhell/hot-search-crawler)
3. **第三方数据聚合网关**。通过 TikHub 等按量计费的 API 获取获准使用的指标，再转换为 `works` 或 `boards`。[TikHub 计费说明](https://tikhub.io/pricing)
4. **本地自部署开源工具**。可单独部署 Apache-2.0 许可的 `Douyin_TikTok_Download_API` 或 `f2`，用 `POST /api/topics/{id}/ingest` 推送结构化指标。`MediaCrawler` 采用非商业学习使用许可，本 MIT 仓库不合入其代码，用户可自行按其许可使用。[Douyin_TikTok_Download_API 许可证](https://github.com/Evil0ctal/Douyin_TikTok_Download_API/blob/main/LICENSE) · [f2 许可证](https://github.com/Johnserf-Seed/f2/blob/v0.0.1.8-pw3/LICENSE) · [MediaCrawler 许可证](https://github.com/NanmiCoder/MediaCrawler/blob/main/LICENSE)
5. **上游 Agent / MCP 串联**。Claude Code、Codex、Antigravity 和 DSH 可以把其他工具返回的流量数据交给 `radar_ingest_metrics`，在雷达中形成长期曲线。[Agent 接入指南](docs/AGENT_SETUP.md)

## 数据和许可

在源码目录运行时，数据库、凭证、日志和隔离浏览器配置位于 `data/`。通过 wheel 安装的命令默认写入用户目录 `~/.ai-topic-radar/data/`。所有工具的凭证状态只返回配置情况和掩码。

原有的终端雷达和日报命令仍可使用，运行 `python radar.py --help` 查看。项目使用 [MIT 许可证](LICENSE)。

## 交流与反馈 / 权利人联系

- **社区交流与一般反馈 QQ 群** `426652308`
- **权利人通知及移除请求邮箱** <aa1805370178@gmail.com>

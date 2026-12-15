# 热点雷达 · DeepSeek Harness

用 `radar_platform_trends(platform="B站", topic_id=1, sort_by="heat")` 按任务查询。取返回的 event_id 调用 `radar_event_history`，读取事件分裂、合并、复现和每轮成员。可用 `at` 指定历史截止时间。DSH 通过 tools 和 skills 同时注册工具与技能。

> **合规提示**　通过插件触发采样时，仅使用个人合法授权的凭证进行低频测试，遵守目标平台《用户服务协议》、`robots.txt` 和适用法律。[完整免责声明](../../DISCLAIMER.md)

原生 DSH 插件，用于查询本地雷达的流量摘要、平台曲线、采样队列和认证覆盖，也可写入外部观测。需要 Node.js 24.22.3 至 24.x 或 26.13.1 及以上、DSH 0.3.0-rc.1 起和已安装的热点雷达。

**① 多平台采集 → ② 本地零成本语义清洗聚类 + 8 项算法动力学指标 → ③ 通用 Agent 接入分析**

雷达把 B站、微博、抖音、小红书和外部观测写入本地 SQLite。有 CUDA 和 `sentence-transformers` 时自动优先使用 `Qwen/Qwen3-Embedding-0.6B`（GPU FP16），无 CUDA 时自动回退到 `BAAI/bge-small-zh-v1.5`（CPU）。DSH 可读取聚类、代表作和八项指标，供 Agent 核验一手来源。

用 `radar_section_rankings(platform="")` 读独立分区总榜，选定分区后用 `radar_section_curves(section="游戏", period="24h")` 比较各平台热度。单平台查询时两次均传同一平台名。分区占比由雷达根据榜位计算，标题推断结果请结合原始链接核实。

使用 `radar_chart_samples(platform="B站", board="分区榜·游戏")` 核对近 24 小时的具体榜位。省略榜名时先读 boards 中的可用榜单，按 has_more 翻页。B站扩展分区榜参与整榜聚类，不计入综合类榜单的分区占比。区分末次名次与历史最佳名次，注意镜像更新时间和上游内容更新可能不同。

按关键词查榜请调用 `radar_topic_boards(topic_id=1)` 并分别核对每张榜的登顶记录。若需要跨站相似内容，先在面板运行「整榜语义聚类」，再调用 `radar_board_clusters()` 读取结果。两项均以已采集样本为限。

## 安装 DSH 插件

在雷达项目根目录运行以下命令。

```bash
python package_agent_plugin.py
dsh plugin --profile web add "$PWD/dist/agent-plugin/plugins/dsh-ai-topic-radar"
dsh --profile web
```

PowerShell 可用 `dsh plugin --profile web add (Resolve-Path '.\dist\agent-plugin\plugins\dsh-ai-topic-radar').Path`。如果你使用其他 profile，请把 `web` 改成对应的名称。

启动本机仪表盘后，可在 DSH 询问「先读近 24 小时的话题摘要和子话题，找出一个有代表作支撑的创作机会，附原始链接并说明平台覆盖」。插件通过 `/ping` 检查服务，默认调用 `http://127.0.0.1:8765`。

使用 `$DSH_HOME/profiles/web/cordis.patch.yml` 可以修改周期或启用自动启动。

```yaml
- id: ai-topic-radar
  config:
    url: http://127.0.0.1:8765
    startCommand:
      - "/home/you/ai-topic-radar/.venv/bin/python"
      - "radar_cli.py"
      - "serve"
    startCwd: "/home/you/ai-topic-radar"
    startSeconds: 60
    defaultRange: "24h"
```

请替换为实际项目路径。Windows 的解释器路径使用 `.venv/Scripts/python.exe`。还可以把 `startCommand` 写成由系统 shell 执行的字符串。并发工具请求共享同一次启动。插件只接受本机回环 HTTP 地址，通过面板管理平台凭证。

## 通用 Agent 接入分析（Universal Agent Connection）

DSH 可直接调用插件工具。Claude Code、OpenAI Codex、Antigravity、OpenClaw、Gemini CLI、自定义 CLI 和其他 MCP 客户端也可按支持的通道读取同一个雷达。以下以话题 ID `1` 为例。

| 通道 | 演示入口 |
| --- | --- |
| 原生 DSH / MCP | 调用下列同名工具。独立 MCP 客户端以 stdio 运行 `python -m tracker.mcp_server`。 |
| CLI | 在项目根目录执行 `python radar_cli.py agent-summary --topic-id 1`、`clusters --topic-id 1`、`cluster-works --topic-id 1 --cluster-id 42`、`work-history --platform 微博 --work-id 作品ID`。后三条也以 `python radar_cli.py` 开头。 |
| REST | 仪表盘运行时可直接访问同一 HTTP API，基址为 `http://127.0.0.1:8765`。完整路径见 [四层下钻](../../README.md#-通用-agent-接入与四层下钻)。 |
| 网页 AI | 在仪表盘选话题，点击「复制分析 Prompt」并粘贴到网页 AI，即可沿用聚类、指标、代表作和核验要求。 |

**`radar_agent_summary` → `radar_topic_clusters` → `radar_cluster_works` → `radar_work_history`**

1. `radar_agent_summary(topic_id=1, period="24h")` 返回四层简报。使用共振热点和单作驱动警示区分群体扩散与单条爆款。`radar_traffic_summary` 提供相同摘要。
2. `radar_topic_clusters(topic_id=1, period="24h", platform="微博", sort="resonance", limit=5)` 用于对照总榜与分平台。`platform=""` 选总榜。`sort` 支持 `resonance`、`total`、`cross_platform`、`spike`、`discussion`。`drive_type` 可选 `group_resonance`、`single_hit`、`mixed`、`quiet`。选定平台的指标见 `platform_stats`。
3. `radar_cluster_works(topic_id=1, cluster_id=42, range="24h", platform="微博", limit=20, offset=0)` 返回簇元数据和作品。`share_of_cluster_delta` 以全簇增量为分母。
4. `radar_work_history(platform="微博", work_id="作品ID", range="24h")` 返回累计采样和小时增量。用实际 `cluster_id` 和 `work_id` 替换示例，按同一窗口核对小时斜率，再联网核验一手信源。

`metrics.window_end` 是八项指标的窗口终点，对比最近两个完整小时和此前六小时。缺少可比观测或基线时，指标为 `null`。

其他工具包括 `radar_topic_curves`、`radar_manage_topic`、`radar_ingest_metrics`、`radar_run_sample`、`radar_schedule_status` 和 `radar_auth_status`。设置详情见 [Agent 接入指南](../../docs/AGENT_SETUP.md)。

用 `radar_ingest_metrics` 将上游工具或 MCP 的结果写入本地话题。传入 `topic_id` 和 `works` 或 `boards`，每类最多 200 条。作品指标使用累计值，时间戳使用 Unix 秒。可用 `author_id` 标识作者，用 `follower_count` 支持作者分层。可用 `source` 标注采集来源，默认为 `external`。插件调用本机 `POST /api/topics/{id}/ingest`，返回写入数量和更新的时间桶行数。[字段与调用示例](../../docs/AGENT_SETUP.md#写入外部观测)

在此目录运行 `npm test` 可执行本地 HTTP 模拟测试，无需安装 npm 依赖。

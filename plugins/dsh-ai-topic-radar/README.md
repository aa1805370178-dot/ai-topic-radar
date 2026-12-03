# AI 热点雷达 · DeepSeek Harness

> **合规提示**　通过插件触发采样时，仅使用个人合法授权的凭证进行低频测试，遵守目标平台《用户服务协议》、`robots.txt` 和适用法律。[完整免责声明](../../DISCLAIMER.md)

原生 DSH 插件，用于查询本地雷达的流量摘要、平台曲线、采样队列和认证覆盖，也可写入外部观测。需要 Node.js 22.5+、DSH 0.2.0-rc.2+ 和已安装的 AI 热点雷达。

在雷达项目根目录运行以下命令。

```bash
dsh plugin --profile web add "$PWD/plugins/dsh-ai-topic-radar"
dsh --profile web
```

PowerShell 可用 `dsh plugin --profile web add (Resolve-Path '.\plugins\dsh-ai-topic-radar').Path`。如果你使用其他 profile，请把 `web` 改成对应的名称。

启动本机仪表盘后，可以询问「汇报近 24 小时的 AI 话题流量，说明平台覆盖与主要作品」。插件通过 `/ping` 检查服务，默认调用 `http://127.0.0.1:8765`。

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

`radar_traffic_summary` 和 `radar_agent_summary` 返回话题和前五个子话题的生命周期、创作指标和中文摘要。`radar_topic_clusters(topic_id, period, limit)` 在根对象和各 `clusters[]` 项的 `metrics` 中提供八项指标，并附大板块、内聚度及代表作。指标以 `metrics.window_end` 为窗口终点，对比最近两个完整小时和此前六小时。小作者倍数的口径见 `outperformance_basis`。缺少观测或基线的指标为 `null`。

其他工具包括 `radar_topic_curves`、`radar_manage_topic`、`radar_ingest_metrics`、`radar_run_sample`、`radar_schedule_status` 和 `radar_auth_status`。设置详情见 [Agent 接入指南](../../docs/AGENT_SETUP.md)。

用 `radar_ingest_metrics` 将上游工具或 MCP 的结果写入本地话题。传入 `topic_id` 和 `works` 或 `boards`，每类最多 200 条。作品指标使用累计值，时间戳使用 Unix 秒。可用 `author_id` 标识作者，用 `follower_count` 支持作者分层。可用 `source` 标注采集来源，默认为 `external`。插件调用本机 `POST /api/topics/{id}/ingest`，返回写入数量和更新的时间桶行数。[字段与调用示例](../../docs/AGENT_SETUP.md#写入外部观测)

在此目录运行 `npm test` 可执行本地 HTTP 模拟测试，无需安装 npm 依赖。

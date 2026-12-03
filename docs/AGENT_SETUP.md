# 面向 Agent 的接入指南

先按项目首页安装雷达。下面的 `C:/tools/ai-topic-radar` 与 `/home/you/ai-topic-radar` 是示例绝对路径，请替换为实际项目位置。Windows 使用 `.venv/Scripts/python.exe`，macOS / Linux 使用 `.venv/bin/python`。

MCP 通过 stdio 访问本地 SQLite，可独立运行。DSH 通过本地 HTTP 面板访问同一数据。两种接入方式都使用本机面板配置凭证。[手动获取凭证](CREDENTIALS.md)

## Claude Code

项目的 [`.mcp.json`](../.mcp.json) 会运行 `python -m tracker.mcp_server`。在激活 `.venv` 的终端从项目目录启动 `claude`，确认本项目的 MCP 启用提示，并用 `/mcp` 查看状态。

独立配置时，可以把以下内容合并到工作区的 `.mcp.json`。使用绝对路径可以从其他目录启动 Claude Code。

```json
{
  "mcpServers": {
    "ai-topic-radar": {
      "type": "stdio",
      "command": "C:/tools/ai-topic-radar/.venv/Scripts/python.exe",
      "args": ["-m", "tracker.mcp_server"]
    }
  }
}
```

也可通过 CLI 注册。选择一种注册方式即可。

```powershell
$radarPython = (Resolve-Path '.\.venv\Scripts\python.exe').Path
claude mcp add --scope user --transport stdio ai-topic-radar -- "$radarPython" -m tracker.mcp_server
claude mcp list
```

```bash
claude mcp add --scope user --transport stdio ai-topic-radar -- "$PWD/.venv/bin/python" -m tracker.mcp_server
claude mcp list
```

要同时加载插件内的技能和 MCP，从激活了虚拟环境的终端运行 `python package_agent_plugin.py`，然后启动 `claude --plugin-dir ./dist/agent-plugin`。可查看技能 `ai-topic-radar:ai-topic-radar`。[Claude Code MCP 文档](https://code.claude.com/docs/en/mcp) · [插件清单文档](https://code.claude.com/docs/en/plugins/manifest-reference)

## Codex CLI

在 `~/.codex/config.toml` 添加以下配置，或者将其写入已信任项目的 `.codex/config.toml`。Windows 可以在 TOML 中使用正斜杠。

```toml
[mcp_servers.ai-topic-radar]
command = "C:/tools/ai-topic-radar/.venv/Scripts/python.exe"
args = ["-m", "tracker.mcp_server"]
startup_timeout_sec = 20
tool_timeout_sec = 120
```

重启 Codex 后，运行 `codex mcp list`，或在会话内查看 `/mcp`。

也可以在已激活虚拟环境的项目终端安装带技能的插件。打包命令只复制公开的清单、技能和说明。

```bash
python package_agent_plugin.py
codex plugin marketplace add ./dist/agent-plugin
codex plugin add ai-topic-radar@ai-topic-radar-local
```

使用插件提供的 MCP 时可以省略同名的手动 MCP 配置。打包时会把项目虚拟环境的绝对路径写入本地插件。如果移动项目，请重新打包并更新插件。[Codex MCP 文档](https://developers.openai.com/codex/mcp) · [Codex 本地插件和市场](https://developers.openai.com/plugins/build/plugins)

## Google Antigravity

在 MCP 管理器中打开原始配置，合并以下 `mcp_config.json`。CLI 可直接配置 `~/.gemini/config/mcp_config.json` 或项目的 `.agents/mcp_config.json`。用绝对路径启动解释器可以支持从桌面图标打开的客户端。

```json
{
  "mcpServers": {
    "ai-topic-radar": {
      "command": "C:/tools/ai-topic-radar/.venv/Scripts/python.exe",
      "args": ["-m", "tracker.mcp_server"],
      "timeoutSeconds": 120
    }
  }
}
```

要加载技能与 MCP 插件，从激活了虚拟环境的终端运行以下命令。根目录的 `plugin.json` 与 `mcp_config.json` 定义 Antigravity 插件，打包命令会把公开组件和本地解释器路径写入安装目录。

```bash
python package_agent_plugin.py
agy plugin validate ./dist/agent-plugin
agy plugin install ./dist/agent-plugin
agy plugin list
```

[Antigravity MCP 文档](https://antigravity.google/docs/mcp) · [Antigravity 插件文档](https://antigravity.google/docs/build-plugins)

## DeepSeek Harness（DSH）

使用 Node.js 22.5+ 和 DSH 0.2.0-rc.2+。把插件添加到你实际使用的 profile，下面使用 `web`。

```powershell
$radarPlugin = (Resolve-Path '.\plugins\dsh-ai-topic-radar').Path
dsh plugin --profile web add "$radarPlugin"
dsh --profile web
```

```bash
dsh plugin --profile web add "$PWD/plugins/dsh-ai-topic-radar"
dsh --profile web
```

可以先手动启动仪表盘，或在 `$DSH_HOME/profiles/web/cordis.patch.yml` 中添加自动启动配置。未设置 `DSH_HOME` 时默认使用 `~/.dsh`。把下列项目合并到文件现有的 YAML 列表，按本机路径调整。

```yaml
- id: ai-topic-radar
  config:
    url: http://127.0.0.1:8765
    startCommand:
      - "C:/tools/ai-topic-radar/.venv/Scripts/python.exe"
      - "radar_cli.py"
      - "serve"
    startCwd: "C:/tools/ai-topic-radar"
    startSeconds: 60
    defaultRange: "24h"
```

macOS / Linux 把第一个参数替换为 `/home/you/ai-topic-radar/.venv/bin/python`，再更新 `startCwd`。工具先请求 `/ping`，服务未就绪时才使用配置的命令启动。保持 `startCommand` 为空时，由你负责启动仪表盘。[DSH 插件说明](../plugins/dsh-ai-topic-radar/README.md) · [上游的 profile 与 bundle 架构](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/architecture.md)

## 工具与数据口径

| 工具 | 用途 |
| --- | --- |
| `radar_traffic_summary` | 结构化流量摘要，包含 `markdown`、阶段、波峰、平台比较、贡献作品和认证覆盖。默认 `period="24h"`。 |
| `radar_topic_curves` | 按 ID 查看日、小时或原始时间序列，可按平台与指标筛选。 |
| `radar_list_topics` | 列出话题 ID、关键词、启用状态和采样周期。DSH 可用 `radar_manage_topic(action="list")`。 |
| `radar_manage_topic` | `create` 需要 `name`、`keywords`，`update` 和 `delete` 需要 `topic_id`。 |
| `radar_pin_work` | 在 MCP 中用作品链接加入指定话题的钉选池。 |
| `radar_ingest_metrics` | 在 MCP 或 DSH 中将上游工具提供的累计作品指标或榜单快照写入指定话题，并更新曲线。 |
| `radar_run_sample` | 为指定话题或全部启用话题提交采样任务。MCP 提交的手动任务在当前 MCP 进程中执行。 |
| `radar_schedule_status` | 查看下次检查、话题周期、活跃任务、近期采集摘要及系统任务。MCP 优先读取使用同一数据库的面板调度状态。 |
| `radar_auth_status` | 查看凭证字段掩码和验证状态。 |

MCP 提供资源 `radar://overview`、`radar://summary/24h` 与提示模板 `daily_topic_briefing`。可直接提问「比较最近 24 小时各话题的波峰和领先平台，并列出主要作品链接及数据缺口」。

时间戳是 Unix 秒。摘要的 24 小时和 7 天采用小时桶，30 天和全部历史采用 UTC 日桶。平台的 `normalized_index` 是有记录时间桶的平均热度，领先平台按各桶指数之和判断。榜单排名取最好名次，热度取最高值。作者占比表示窗口内拥有最多活跃作品的作者所占份额。平台未提供的数据用 `null` 表示。新建话题需要多轮采样来形成增长序列。

需要手动控制面板的定时任务时，向 `POST /api/schedule` 发送 `{"action":"start"}`、`{"action":"stop"}` 或 `{"action":"run_now"}`。加上 `topic_id` 后，`start` 和 `stop` 切换该话题的采样状态，`run_now` 对指定话题立即排队。指定话题时可同时传 `interval_minutes`。不传话题时，`start` 和 `stop` 控制面板调度器，`run_now` 对全部启用话题排队。已开始的采样可继续完成，系统任务可在 Windows 或 cron 中管理。

## 写入外部观测

抖音开放平台的热点榜（`hotsearch`）权限通常需要企业主体认证和应用审批。个人用户可使用公开热榜、手动钉选作品 URL、使用 TikHub，或把已有观测通过 `POST /api/topics/{id}/ingest` 或 `radar_ingest_metrics` 写入。[凭证与权限说明](CREDENTIALS.md#抖音)

先用 `radar_list_topics` 查目标话题 ID，DSH 用 `radar_manage_topic(action="list")`。再把任意上游工具或 MCP 返回的观测转换为以下参数，调用 `radar_ingest_metrics`。直接调用 REST 时把 `topic_id` 放在路径里，其余字段放入请求 JSON。

```json
{
  "topic_id": 1,
  "source": "upstream-tool",
  "works": [
    {"platform": "B站", "title": "AI 示例作品", "url": "https://www.bilibili.com/video/BV1Ab411c7ZZ",
     "ts": 1785585600, "views": 1200, "likes": 80}
  ],
  "boards": [
    {"platform": "微博", "board": "实时热搜", "title": "人工智能新动态", "rank": 3, "heat": 40000,
     "ts": 1785585600}
  ]
}
```

- `source` 是最长 64 字符的来源名称。MCP 默认 `mcp_ingest`，REST 和 DSH 默认 `external`。
- `works` 与 `boards` 各最多 200 条，至少提供一条记录。平台为 `B站`、`微博`、`抖音` 或 `小红书`。
- 作品需提供 `title`，并提供 `work_id` 或可识别的作品 `url`。只提供 ID 时自动生成链接。可填写 `author`、`published` 和 `pin`，其中 `pin: true` 会保留该作品的钉选状态。
- 作品指标 `views`、`likes`、`comments`、`shares`、`collects`、`danmaku` 都是观测时的累计非负整数。上游未返回的字段直接省略。只提供作品元数据时会记录一个计数缺失的观测。
- 榜单需提供 `title` 和正整数 `rank`，可添加非负整数 `heat` 与 `url`。省略 `board` 时使用「外部热榜」。榜单按话题关键词和排除词匹配。话题曲线仅显示启用的平台。
- `ts` 与 `published` 使用 Unix 秒，`ts` 省略时用接收时间。多次上报同一作品时沿用其标识并填写各自的观测时间。入库时移除 URL 的查询参数与片段。

REST 请求校验失败返回 HTTP 422，话题不存在返回 HTTP 404。成功后返回 `topic_id`、`source`、`works_ingested`、`metrics_written`、`boards_ingested` 和 `timeseries_updated`，其中 `timeseries_updated` 是本次写入的小时和日时间桶行数。调用 `radar_topic_curves` 可查看写入后的曲线。

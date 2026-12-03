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
- **Agent 工具**通过标准 MCP 接入 Claude Code、Codex 和 Antigravity。DeepSeek Harness 可使用原生 DSH 插件。

## 一键安装

需要 Python 3.11 或更新版本。在项目目录运行对应脚本，脚本会创建 `.venv`、安装依赖并迁移现有 SQLite 数据。已有数据继续通过同一个数据库访问。首次启动会创建默认的「AI 综合热点」话题。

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

## 接入 Agent

| 客户端 | 快速开始 |
| --- | --- |
| Claude Code | 激活 `.venv`，从项目目录启动 `claude`，启用项目内的 `.mcp.json` |
| Codex CLI | 在 `config.toml` 添加 `[mcp_servers.ai-topic-radar]`，指向虚拟环境的 Python |
| Antigravity | 在 MCP 管理中添加 stdio 服务，或安装预打包插件 |
| DeepSeek Harness | 使用 Node.js 22.5+，运行 `dsh plugin --profile web add <插件目录的绝对路径>` |

[MCP 与插件接入指南](docs/AGENT_SETUP.md)提供可复制的配置、技能安装和 DSH 自动启动示例。接入后可以询问「汇报过去 24 小时的领先平台、主要波峰和贡献作品，并说明哪些平台采样受限」。

本地 API 提供 `GET /ping`、`GET /api/agent/summary?range=24h` 和 `GET /api/schedule`。MCP 使用 stdio，可直接运行 `python -m tracker.mcp_server` 或 `radar-cli mcp`。DSH 通过本地 HTTP 面板调用同一 API。

## 数据和许可

在源码目录运行时，数据库、凭证、日志和隔离浏览器配置位于 `data/`。通过 wheel 安装的命令默认写入用户目录 `~/.ai-topic-radar/data/`。所有工具的凭证状态只返回配置情况和掩码。

原有的终端雷达和日报命令仍可使用，运行 `python radar.py --help` 查看。项目使用 [MIT 许可证](LICENSE)。

## 交流与反馈 / 权利人联系

- **社区交流与一般反馈 QQ 群** `426652308`
- **权利人通知及移除请求邮箱** <aa1805370178@gmail.com>

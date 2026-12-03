# AI 热点雷达 · DeepSeek Harness

> **合规提示**　通过插件触发采样时，仅使用个人合法授权的凭证进行低频测试，遵守目标平台《用户服务协议》、`robots.txt` 和适用法律。[完整免责声明](../../DISCLAIMER.md)

原生 DSH 插件，用于查询本地雷达的流量摘要、平台曲线、采样队列和认证覆盖。需要 Node.js 22.5+、DSH 0.2.0-rc.2+ 和已安装的 AI 热点雷达。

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

注册的工具包括 `radar_traffic_summary`、`radar_topic_curves`、`radar_manage_topic`、`radar_run_sample`、`radar_schedule_status` 和 `radar_auth_status`。设置详情见 [Agent 接入指南](../../docs/AGENT_SETUP.md)。

在此目录运行 `npm test` 可执行本地 HTTP 模拟测试，无需安装 npm 依赖。

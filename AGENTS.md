# 热点雷达开发与交接

这里是后续 Agent **唯一需要持续维护的开发交接文档**。先读本页，再按任务读表中对应的代码与测试。用户用法见 [README](README.md)，架构和版本迁移见 [DESIGN](DESIGN.md)。本机旧 HANDOFF.md 只供查历史，不随源码发布。每轮改动直接更新下方对应行和「当前状态」，覆盖失效结论，不追加逐次日志、不新建平行交接或另一个 README。用户可见操作、API 或计算口径确实变化时，再同步对应的使用说明。

## 先定位一个负责层

| 要解决的问题 | 优先修改位置 | 其他模块只负责 | 先跑的 tests/test_tracker_*.py |
|---|---|---|---|
| B站榜单触发、去重、冷却、并发与快照 | tracker/sections.py 的 bili_boards、_claim_bili、cache_boards | scheduler.py 发起调度，适配器发请求 | sections、board_sources |
| 平台 URL、排行来源页、响应字段、错误码、身份选择 | tracker/adapters/bilibili.py，通用传输在 adapters/base.py | sections 保留状态、时间和来源，-352 只记录验证凭据有无 | vault、sections |
| 定时、排队、话题租约、回访、发现 | tracker/scheduler.py | db.py 保存，trend_evidence.py 按已采榜单补候选 | api、trend_evidence |
| 来源类别、哪些榜可计分 | tracker/board_sources.py | site_ranks、analytics、sections 共用 | board_sources、site_ranks |
| 全量标签、作品简介与增量补采 | tracker/board_tags.py | adapters/bilibili.py 同次读取详情，按 BV 去重 | board_tags |
| 平台话题、普通标签、活动任务及话题历史 | tracker/board_topics.py | board_flow、server 读取同一缓存 | board_topics |
| B站动态知识词库 | tracker/board_terms.py 的 collect、read，表在 db.py | sections.bili_boards 提交后由 scheduler 维护队列处理，API、MCP 与面板只读 | board_terms、mcp |
| 关键词规范化、原生标签倒排、候选并集与交集 | tracker/board_index.py 的 BoardIndex，标题匹配复用 boards.is_ai | board_flow.py 组装与分组，不在 UI、MCP 重做过滤 | board_flow |
| 榜位变化、同榜播放时速、快照覆盖 | tracker/board_flow.py，分区展示在 sections.py | server.py 传订阅词及排除词，platform_trends.py 分派全榜查询，board_stats.py 提供榜位工具 | board_flow、site_ranks、sections、platform_trends |
| 小时参照、关键词样本排名 | tracker/site_ranks.py 的 save_reference 与 site_ranks | rank_audit、source_audit 做复核 | site_ranks |
| 追踪作品时间桶、增量及订阅趋势 | tracker/analytics.py、trend_evidence.py、dynamics.py | platform_trends 组装，禁止把榜单旧计数写成新回访 | db、trend_evidence、platform_trends |
| 整榜聚类、跨轮身份、订阅事件 | tracker/board_clusters.py、board_identity.py；订阅用 clustering.py、event_history.py | 保留两套实体标识及观测时间 | clustering 及对应事件测试 |
| 表结构、迁移、事务、保留周期 | tracker/db.py | 领域模块操作本层表，旧库读取和升级需测试 | db |
| HTTP、MCP、命令行、前端 | tracker/server.py、mcp_server.py、radar_cli.py、web/app.js | 校验、调用、展示同一底层结果，避免重算分数 | api、mcp，前端再跑 node --check web/app.js |
| 凭证与脱敏 | tracker/vault.py、adapters/base.py | 日志只收白名单字段，禁止原响应、请求头和密钥 | vault |
| 运行时 Agent 用法与分发 | skills/ai-topic-radar/SKILL.md、package_agent_plugin.py、plugins/dsh-ai-topic-radar | 技能说明如何读结果，不定义采集周期或排名公式 | mcp、对应打包或插件测试 |

## 读写合并规则

1. 修改前从用户入口反查到数据来源。用 rg 搜索接口路径、表名、调用点及测试。先读 git status 和目标文件差异，保留未提交工作。表中位置是修改起点，允许同步必要的调用方、迁移和测试。
2. 一个事实只有一个写入口。面板、后台、订阅及同库 CLI 的 B站榜单请求都经过 sections.bili_boards。进程内锁合并并发；SQLite 的 bili_chart_attempts 先登记 running，网络请求在写事务外进行，结果与 section_samples 同事务发布。重读复用原 ts。禁止在发现回退、页面、MCP 或定时脚本再次请求 ranking/v2。独立旧日报 daily_sources.py 和显式诊断 source_audit.py 不接入在线调度，排查先用离线数据。
3. 先查现有字段，再按来源、对象和采样时间合并。作品按 BV，平台话题按平台 topic ID，任务按 mission_id。订阅 topic_id 独立。综合排行、分区排行、登录热门、访客热门分开，跨榜作品只算一次。旧快照和缓存命中不产生新观测。缺采、未知、计数回退不能补成零。
4. 检索先宽召回，证据分列。词库只消费启用后的真实小时参照，按 BV 和作者去重，验证使用初筛至少 24 小时后首次出现的作者。派生候选不得写回平台原生标签，也不能直接扩大订阅、删除作品或改排名。标题命中、工具使用、活动报名都不能证明观众点击原因。
5. 默认先改负责层，再让调用方复用。新建模块前明确已有位置为何容纳不了、哪个旧入口会退役。迁移后搜索旧调用，增加覆盖至少两个入口的回归测试。只保留一套有效默认值与判断逻辑。
6. 从项目根执行 `python -B -X utf8 -m unittest discover -s tests -p "test_tracker*.py"` 和 `git diff --check`。检查主题采样失败仍回访、同轮不重复拉榜、跨进程冷却、快照时间不变。
7. **恢复稳定采集是 P0。** 数据采集是平台底座，缺少连续真实样本就无法验证排名、趋势和词库。遇到风控不要把退避、延长冷却或停采当作解决方案，也不要等待定时任务代替主动排查。优先定位失败环节、验证可用采集路径、保留已成功的分区和独立回访。验收看真实入库时间、同榜覆盖、计数完整性和连续轮次，单次成功不等于稳定。
8. 线上自动调度遵守采集间隔、跨进程去重和受限冷却。明确提前一次正式重采时，通过 sections.bili_boards 的 retry_of 指定最近失败的小时轮次，由 SQLite 事务核对后替代原轮次，按实际采集时间发布。不要清空历史或改写原时间。
9. **允许自动化探索。** 开发测试、故障排查和采集方案探索允许在受限期间联网实测，不受线上自动冷却限制。先查调度状态，针对待验证的假设做有界对照，可自动化测试官网页面、诊断响应、检测验证挑战、通知用户、在用户完成验证后续采并核对入库。需人工操作的验证交给用户在原会话完成。测试和线上采集分开，避免同时争抢。实验输入和输出放在忽略的 build/ 下，不将测试数据写入正式库，不提交真实库和凭证。

## 当前状态

- v3.0.0 的发布版本由 Python 包、服务和各插件清单共同标识。样本计算口径 `board-flow-1` 独立于软件版本。公开榜按作品或热词返回，订阅事件保留无监督聚类。旧版投影字段已移除。知识工程的实体、证据和验证边界见 [BOARD_INDEX](docs/BOARD_INDEX.md)。
- 线上采集策略以 tracker/sections.py 常量为准。页面检查与 B站最早重采分开。小时批次保留综合榜和分区同步观测，最后一个短周期让给小时批次。订阅复用小时内的成功快照，到期才参与采集。GET /api/schedule 的 bili_attempt 看最后一次榜单尝试，partition_attempt 看最后一次小时轮次，board_tags 看补采。
- 数据路径为上游响应 → section_samples / bili_reference → board_flow 或 site_ranks → HTTP → 面板与 MCP。话题证据按实际采集时刻关联。榜单发现走 enroll_board_hits，后续计数走独立回访。
- 话题页的 flow 在完整同榜对照后按订阅条件过滤，再截取前列。全榜切换读 platform-trends 的公开快照。B站榜单以 bili_chart_attempts 记录为准。rank_transport=page 表示在同一个未登录浏览器上下文内按分区读取官网实际响应，每个 rid 每轮只发送一次。仅浏览器启动前不可用时使用 http。-352 的 voucher_present 只表示响应中有无验证凭据，缺字段表示未知。两轮独立测试均采到综合榜与 14 个分区，正式运行的连续性仍需按同库记录核对。
- 动态词库当前独立运行。bili_term_works 只存每个 BV 首次观测及作者摘要，bili_term_candidates 与 bili_term_verified 分表，通过验证后同事务迁移。bili_term_state 保存采集进度。不得以旧榜或手工示例预填，暂不运行额外实验。

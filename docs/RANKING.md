# 话题排名与复算

在[关键词页](http://127.0.0.1:8765/#site-ranks)先看[热榜变化和标签筛选](BOARD_INDEX.md)，下方展示当前和滚动 24 小时的关键词排名。

## 比较范围

| 样本 | 适合回答的问题 | 主要偏差 |
| --- | --- | --- |
| B站榜单 | 追踪词在全站榜与分区榜上的相对热度 | 入榜和配额偏向头部，14 天前投稿不在参照范围 |
| B站仅全站榜 | 在全站榜内独立估算，观察分区配额的影响 | 只有符合发布时间和计数要求的入榜视频参与 |
| B站新投稿 | 抽到的近一天投稿中有哪些话题 | 连续页内条目相关，页深与投稿年龄随流量变化，老视频没有入样机会 |
| 其他平台 | 公开热词里追踪主题的相对位置 | 热值缺失时整批改用榜位倒数对数 |
| 综合 | 当前有可用样本的平台等权结果 | 不同平台的观测单位不同，覆盖变化会改变名次 |

B站三行分别按 BV 去重，回访基准也分别维护。综合只用全站与分区合并行。同一视频仅出现在推荐列表的一轮不能作为下一轮榜单的增量起点。新投稿每次从 1–4800、4801–9600、9601–14400 页独立均匀抽一页，每页最多 50 条。条件页选择概率为 1/4800。每次计划记录页段、页码、返回数、合格数、空页、失败或跳过状态。只保留过去 24 小时内有计数的投稿。按实际年龄每 6 小时和返回分区 ID 交叉统计去重后观测量，未知分区另列。这里只按页深抽样，时间和分区用于检查覆盖。没有各时段和分区总体量，也没有每条视频的入样概率，不能用逆概率权重推断全站。旧样本仍为固定页。

## 来源核对与验证

- [B站全站榜](https://www.bilibili.com/v/popular/rank/all/)用公开请求 `ranking/v2`，参数为 `rid=0, type=all`。[综合热门](https://www.bilibili.com/v/popular/all/)分别用访客和带登录凭证的请求读取 `popular` 第 1、2 页，每页 20 条。两端都使用 `web_location=333.934`。参考[热门规则](https://www.bilibili.com/blackboard/activity-wKkSBkt7nB.html)和[开源接口记录](https://github.com/Janson20/bilibili-api-collect-mirror/blob/master/docs/video_ranking/popular.md)。登录请求标记请求方式，账号是否有效以认证验证为准。旧「热门榜」身份未知，只保留历史位置。分区曲线从留存原榜重建，缺少可分离的快照时留空。
- [微博热搜规则](https://kefu.weibo.com/faqdetail?id=21636)区分主榜和个性化内容。雷达按主榜、[60s 镜像](https://github.com/vikiboss/60s)、[公开快照](https://github.com/solarhell/hot-search-crawler)分别记录。移动站登录验证与网页版热搜访问各自报告。[抖音实时热点](https://open.douyin.com/platform/resource/docs/openapi/data-open-service/hot-video-data/get-current-hot-words/)有独立授权，开放平台与公开实时榜分开。小红书使用公开快照，区分[热点榜](https://fe.xiaohongshu.com/ditto/vincent/c45978d1a53d4dec963167ebd6f1802e?fullscreen=true&naviHidden=yes)与[个性化热议](https://fe.xiaohongshu.com/ditto/vincent/b9ca419956094c3aafaa7c2354aff1c8?fullscreen=true&naviHidden=yes&source=wowcard)。
- 热词榜只纳入预先列明的来源，每批至少 10 个不同词条。先比较快照是否在 3 小时内，再优先原榜，同类取较新来源。只用选中来源计算当前和日窗口，不用另一来源填补缺失小时。见 `coverage.sources`、`coverage.source_kind` 和 `coverage.timestamps`。
- 借鉴 [Hannak 等人的个性化对照研究](https://arxiv.org/abs/1706.05011)，同轮按 BV 比较两份完整列表，重复同身份请求检查短时间内的自然变化。前十重合率关注前十成员，前十相同但内部调序时仍为 100%。[Webber 等的 RBO](https://www.codalism.com/research/papers/wmz10_tois.pdf)提高前排权重，可对照[开源实现](https://github.com/dlukes/rbo)。本项目将去重后的两列截到共同深度 D，设 A(d) 为前 d 项交集大小除以 d，计算 `RBO_EXT = (1-p) Σ A(d) p^(d-1) + A(D) p^D`，取 p=0.9。少于 10 项时不报前十重合率。跨账号重合度和同账号重复性衡量不同问题，二者都不用于乘算话题热度。抽样边界参考 [AAPOR 非概率抽样报告](https://aapor.org/wp-content/uploads/2023/02/Task-Force-Report-FINAL.pdf)。
- `python -m tracker.source_audit` 只读最近 24 小时配对快照。`python -m tracker.source_audit --live --repeats 2` 先验证已保存的 B站账号，再间隔 15 秒复测两种身份的全站榜与综合热门，仅返回汇总指标，不写入主库。日常采集仅取公开全站榜。下方冻结回放独立检验话题排名对样本变化的敏感性。

## 固定参照和挂载

1. 可用本机语义模型时，对标题向量按余弦距离做完全链接层次聚类，阈值 0.80。新采样的榜单视频与新投稿分别聚类，保留首次生成的映射和相似边。旧样本可复用最近一天的榜单映射。标题没有向量时用规范化标题、同义词、标签和重复词归组。先保留多条目的语义簇，剩余条目按词分配，泛词后排。AI 与人工智能归一，AI娘、GPT 等不自动并入 AI。词表仍可能误分。B站每组至少两条，独立热词也能成组。综合按规范化簇名合并各平台分组。
2. 每条 B站视频贡献为 `log1p((小时加权互动 + 0.025 × 小时播放) / 150)`。加权互动为赞加 3 倍评论、2 倍分享、1.5 倍收藏、0.5 倍弹幕。回访间隔 0.5 至 3 小时、观测字段相同且均未回退才可算增量。每批至少半数作品可比、窗口至少半数批次达标，且日窗口的可比批次跨度至少一小时，才统一使用这些批次的可比增量。否则整个窗口统一使用发布以来均速，分母至少一小时。半数门槛是项目经验值。没有有效活动的小时不补零，增量全零不回退到累计热度。
3. 当前取最近 3 小时内最新批次。日窗口取过去 24 小时每个滚动小时最后一次采样，跨度不足一小时的平台不参与日综合。每条按该小时总得分换成占比，再按有效小时、可用平台分别等权平均。未归组作品仍算入分母。名次为 1 加严格高于目标的组数，同分并列。候选数包含成功参与比较的追踪话题。原始参照的成员与得分摘要为 `reference_id`。
4. 追踪话题 H 包含标题或完整原生标签命中且未触发排除词的作品，不自动扩词。对每个参照簇 C，共同成员每条贡献 1。余下不同标题只在有缓存相似边且余弦值 c 大于 0.80 时贡献 `(c - 0.80) / 0.20`。每对 H 和 C 内按相似度从高到低一对一配对，排除词命中项不参与。挂载系数 s 等于总贡献除以 `sqrt(|H| × |C|)`。没有相似边时等同于两个二元成员向量的余弦相似度。系数 1 的簇由追踪话题替代。挂载依据是作品命中和成员重叠，未对用户输入的关键词单独做向量推断。

保留追踪话题命中总分，其他参照簇按原分 × (1 − s) 计分。当前和 24 小时分别返回 rank、candidate_count、reason。每行附上最相似的五个簇及其原分、调整分、共有与相似条目数。调整分沿用原样本总分的尺度。完整原生标签只参与召回。词表归组只用于比较样本的得分，不会生成公开榜事件身份。

## 冻结与验证

按来源组合分层，每层无放回抽取向上取整的 80% 视频，保留入选 BV 全部时间序列，固定标题向量映射再重新归组。报告有效次数、追踪话题的名次范围和中位数、原始参照组前十重合率与共有簇 Kendall τ-b。重复抽样衡量的是同一批样本的内部稳定性。

在项目根目录执行下列命令。首次冻结路径必须不存在。冻结文件含追踪词、公开标题、处理后的样本、分组映射和相似边，仅放在本机忽略的 build 目录。命令通过只读连接读取数据库。复算使用已保存输入，检查 SHA-256 和版本。要复现旧实现还应保留对应代码版本。

```powershell
python -m tracker.rank_audit build/ranks-holdout.json --freeze 1 --repeats 50
python -m tracker.rank_audit build/ranks-holdout.json --repeats 50
```

可传 `--labels build/labels.json`，格式为 BV 号到 true 或 false 的 JSON 对象，分别统计当前和日窗口已标注条目的命中精确率与召回率。请覆盖命中与未命中项，标注时隐藏模型结果。可传 `--reference build/reference.json` 比较另一份同截止时间、关键词、计分基础及时间戳的冻结样本。需另外核实采集独立性和同口径，输出包括共有视频数。前十包含边界并列项，交集数除以较大的前十集合大小，任一侧不足十项时留空。τ-b 在同名簇上计入并列，绝对名次差用两侧完整排行。名称变动会降低可比性。正式评估应按时间留出新批次，锁定阈值后再检验。当前没有独立全站真值或人工标注集。

## 事件时间线

`topic_id` 是追踪配置，`event_id` 沿用配置内已存在的 `cluster_id`。每次刷新在同一个事务写入事件、标题、关键词、宏观分组、成员 ID 和相似度、分平台指标与关联关系。升级时仅保存最新一轮成员为 baseline。查询 `/api/topics/1/events?event_id=42&at=1797220800` 时以 Unix 秒限制快照与关系。可通过 `offset` 和 `member_limit` 翻阅成员，省略 event_id 返回截止时最新一轮的事件。整榜参照组仍按样本独立生成。

身份算法参考 [Greene、Doyle 和 Cunningham 的动态社区跟踪](https://derekgreene.com/papers/greene10tracking.pdf)。每个成员用平台和作品 ID 表示。相邻轮计算 Jaccard 交并比、交集占较小簇的比例、同模型质心余弦。共享至少两件且占较小簇至少 40% 时记录成员流向。一对多标记 split，多对一标记 merge。lineage-v2 要求至少两件共同作品，且共同作品在新旧两簇中的占比均达到 1/8。在此基础上满足以下任一条件即可参与匹配。交并比至少 0.5，或有成员流向且余弦至少 0.72，或余弦至少 0.88。全局一对一匹配最大化各边的交并比乘以（1 + 非负余弦）的总和。仅语义相似可保留关联。旧数据可通过 identity_check 查询按新规则复核的结果，weak_overlap 跨段不计算预测误差。分支只允许一个继承 ID。其他有流向或余弦达到 0.84 的边单列 related。最近 72 小时内的休眠事件需共享至少两条、交并比至少 0.6，且优先满足活跃事件匹配后才可复现。阈值由项目设定。

每轮先独立形成核心簇。对落入噪声的旧成员，检查过去 6 小时内同模型的上轮归属，要求旧相似度至少 0.8，原事件仍有至少两个相似度达标的核心成员，且该作品到延续簇的余弦至少 0.8、在本轮唯一最高。通过后重新计算质心、关键词和成员指标。其他已归组作品不参与补回。

## 同作回访与历史验证

传入 topic_id 时，以最近完整小时结束时已经保存的事件成员为准。用 `next_call` 指定的 at 复核。每件作品取最近三个连续成功回访轮次内的末次采样，发现阶段紧随回访时纳入同轮。相邻观测间隔为 0.5 到 3 小时。B站比较实际播放增量，其他平台比较字段相同的加权互动增量。遇到缺轮、来源切换、所用计数回退或过期时排除该对比。作者的每件作品均保留，作者投票前按人合计时速。基数为零时保留绝对时速差，百分比为空。

| 选题目标 | sort_by | 对照 |
| --- | --- | --- |
| 观察近期播放延续 | revisit_rate | 同批作品后一段的时速，按实际间隔换算 |
| 检查加速范围 | accelerating_authors | 同批作品中合计速度提高的已识别作者数 |
| 检查短时变化 | rate_gain | 同批作品后段与前段时速之差 |

name 仅用于识别聚类。examples 列出活动贡献最大的作品，author_group 只在同一行内比较。title_focus 先用 c-TF-IDF 取聚类前三个代表词，再从至少两条可比标题支持的词中取当前时速合计最高者。返回命中作品数、时速、时速占比和作者变化。匹配时兼容版本号与英文名连写，排除嵌在其他英文单词中的命中。标题词统计不改变聚类和排名。

若整点后新完成一轮，follow_up 只使用仍有回访的原作品，两段速率按交集重算。largest_change 返回时速变化绝对值最大的作品，comparison.follow_up_round 给出追加回访时间。不改写整点排名。

B站 event_coverage 按冻结成员统计。slower 仅使用未进入短时比较的作品，按最近三个点的两个间隔分别落入 (3, 9] 小时或 (18, 30] 小时分组。要求来源相同、播放不回退、两段时长之比不超过 1.5，末次访问未超过组内时长上限。这些组只展示各自的均速。board_gaps 展示榜单标题命中且尚未加入话题的 BV。正常发现轮次将其加入活跃话题的回访队列，排除新投稿样本。榜单计数仅供独立查询，不写入追踪计数。

用 `python -m tracker.trend_audit --events --topic-id 1 --end <Unix秒> --db <冻结库>` 对三小时后的播放时速与有新增播放的作者数做前推验证。默认在三轮可比作品中验证，加 `--outcome event` 改为全部冻结成员。每轮只用截止时刻已经存在的事件，结果只取严格晚于截止的点，单作品至少覆盖一小时，至少一半目标作品有结果才纳入。报告各窗口的平均 Kendall τ-b、Top-10 重合率与 nDCG@3，边界并列一并保留。平移结束时间检查窗口选择影响，重叠的验证批次不可累加为独立样本。重复抽样可用 `python -m tracker.event_audit --topic-id 1 --repeats 5 --keep 0.8 --seed 42 --db <冻结库>`，同时看事件和成员留存。

## Agent 按任务选择指标

在 `/api/agent/platform-trends?platform=B站&topic_id=1&hours=3&sort_by=heat` 选择一项降序。窗口为最近 1 至 12 个完整小时，默认 3 小时。相同作者的多条作品全部计入。相邻回访间隔上限 3 小时，要求来源与字段一致、计数不回退。区间按时长切分，窗口缺测返回 null。单次累计不计算速度。活动量采用本项目各平台的播放系数和互动权重。

| 指标 | 计算方式 |
| --- | --- |
| heat | 窗内每件作品的活动增量按时间指数衰减后求和，半衰期为一个窗口 |
| velocity | 每件作品的活动增量除以实际观测小时数，再对作品求和 |
| acceleration | 前后两窗覆盖各至少一半且回访口径一致的作品，速度差之和除以窗口小时数 |
| breadth | 有正增长的已识别作者数 |
| diffusion | 配对作品中从前窗未增长到本窗增长的作者数 |
| concentration | 最大作者的速度占总速度的比例，另列 top_video_share |
| novelty | 本轮新生标记，结合 state 与 links 识别分支和复现 |
| persistence | 窗内有正增长的不同小时数 |
| saturation | 窗内新发布作品数除以活动速度再乘 1000，表示相对供给密度 |

每轮冻结 3 小时指标。以本窗速度持平为下一窗基线预测，`forecast_review` 报告到期对应快照的绝对误差。分裂、合并或复现单列，缺少到期快照时跳过。历史复盘使用当时的成员，当前簇作品接口使用最新成员。

## 方法来源和复测

- [BERTopic 论文](https://arxiv.org/abs/2203.05794)和[开源实现](https://github.com/MaartenGr/BERTopic)提供嵌入、聚类和主题描述的分层思路。榜单簇采用 c-TF-IDF 选取至少两条标题共有的词。
- [HDBSCAN 固定簇预测](https://hdbscan.readthedocs.io/en/latest/prediction_tutorial.html)仅用于离线对照。安装可选依赖 hdbscan 后执行 `python -m tracker.rank_density build/ranks-holdout.json`。使用本地缓存的榜单向量，留出五分之一，用 approximate_predict 测试挂载。
- [MMR 论文](https://www.cs.cmu.edu/afs/cs/Web/People/jgc/publication/MMR_DiversityBased_Reranking_SIGIR_1998.pdf)与 [KeyBERT 实现](https://github.com/MaartenGr/KeyBERT/blob/master/keybert/_mmr.py)用于榜单示例重排，归一化热度权重 0.7，最大标题冗余惩罚权重 0.3。排名挂载公式由项目独立定义。
- `python -m tracker.event_audit --topic-id 1 --repeats 5` 固定随机种子 42，对最新轮次缓存向量无放回保留 80%，重新聚类并匹配，统计保留 ID 的成员、转为噪声的成员和分支。需要安装聚类依赖。
- `python -m tracker.trend_audit --topic-id 1 --end 1797217200 --save build/trend-eval.json` 采用[滚动时间窗口验证](https://otexts.com/fpp3/tscv.html)，前 48 窗开发、后 24 窗评估。每窗重新按当时可见作品归组，使用库中现存标题与作者元数据。比较当前各项排序与下个三小时同批作品的播放速度、活跃作者数，要求至少一半作品获得未来回访。使用 [Kendall τ-b](https://academic.oup.com/biomet/article-abstract/33/3/239/216180) 和 [nDCG@3](https://researchportal.tuni.fi/en/publications/cumulated-gain-based-evaluation-of-ir-techniques/)。这些指标分别衡量排序相关性与前三位质量，跨轮事件身份通过独立测试评估。

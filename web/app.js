const $ = (selector, root = document) => root.querySelector(selector);
const colors = {"B站": "#fb7299", "微博": "#ff8c1a", "抖音": "#2dd4bf", "小红书": "#ff3b5c"};
const names = Object.keys(colors);
const topicStates = {active: "启用", paused: "暂停", archived: "已归档"};
const tiers = {hot: "热门", warm: "温热", cold: "长尾", stopped: "已停止"};
const stageLabels = {board: "热榜", resample: "回访", discover: "发现", aggregate: "聚合", ingest: "外部写入"};
const state = {id: null, overview: null, range: "24h", visible: new Set(names), curves: null,
    bucket: null, editing: null, work: null, revision: 0, chartRequest: 0, workRequest: 0,
    providers: null, providerError: "", analysisTopicId: null, analyses: [], analysisRecord: null,
    selectedAnalysisId: null, analysisRequest: 0, analysisLoading: false,
    metrics: null, metricsRequest: 0, metricsError: false,
    clusters: null, clusterRequest: 0, clusterError: false, clusterGpuOverride: false,
    macroGroup: null, clusterLimit: 20, clusterBoard: "", clusterSort: "resonance", clusterDrive: ""};
const number = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2});
const fmt = (value) => value == null ? "—" : number.format(value);
const dayFmt = new Intl.DateTimeFormat("zh-CN", {month: "numeric", day: "numeric", timeZone: "UTC"});
const hourFmt = new Intl.DateTimeFormat("zh-CN", {hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const timeFmt = new Intl.DateTimeFormat("zh-CN", {month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
const preciseFmt = new Intl.DateTimeFormat("zh-CN", {year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false});
const date = (ts) => ts ? timeFmt.format(ts * 1000) : "—";
const selected = () => state.overview?.topics.find((topic) => topic.id === state.id);

function el(tag, text = null, className = "") {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
}

function button(text, action, className = "button") {
    const node = el("button", text, className);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
}

function swatch(platform) {
    const node = el("i", null, "swatch");
    node.style.setProperty("--swatch", colors[platform] || "var(--accent)");
    return node;
}

async function api(path, method = "GET", payload) {
    const response = await fetch(path, {
        method, headers: payload == null ? {} : {"Content-Type": "application/json"},
        body: payload == null ? undefined : JSON.stringify(payload),
    });
    if (response.status === 204) return null;
    const result = await response.json().catch(() => ({}));
    if (!response.ok) {
        const error = new Error(typeof result.detail === "string" ? result.detail : "本机服务请求失败");
        error.status = response.status;
        throw error;
    }
    return result;
}

let toastTimer;
function toast(message) {
    const node = $("#toast");
    node.textContent = message;
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, 4800);
}
const report = (error) => toast(error.message || "请求未完成");

function svgElement(tag, attrs = {}) {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    return node;
}

function sparkline(points) {
    const width = 160, height = 24;
    const max = Math.max(1, ...points.map(({value}) => value));
    const duration = points.at(-1)?.ts - points[0]?.ts;
    const coordinates = points.map(({value, ts}, index) =>
        [width * (duration > 0 ? (ts - points[0].ts) / duration : index / Math.max(1, points.length - 1)),
            height - 3 - value / max * (height - 6)]);
    const graphic = svgElement("svg", {viewBox: `0 0 ${width} ${height}`, class: "sparkline", "aria-hidden": "true", preserveAspectRatio: "none"});
    graphic.append(svgElement("polyline", {points: coordinates.map((xy) => xy.join(",")).join(" "),
        stroke: "#79a3f5", "stroke-width": 1.6, fill: "none", "vector-effect": "non-scaling-stroke"}));
    return graphic;
}

function schedulerStatus() {
    const scheduler = state.overview?.scheduler;
    if (!scheduler) return;
    const active = scheduler.active_tasks.length;
    const seconds = Math.max(0, scheduler.next_check_at - Math.floor(Date.now() / 1000));
    $("#scheduler-dot").className = `dot ${scheduler.running || active ? "good" : ""}`;
    $("#scheduler-status").textContent = active ? `${active} 个话题采样中`
        : scheduler.running ? `调度运行中 · ${seconds} 秒后检查` : "自动调度暂停";
    $("#sample-all").disabled = state.overview.metrics.active_topics === 0;
    const sampling = scheduler.active_tasks.some((task) => task.topic_id === state.id);
    $("#sample-topic").disabled = sampling;
    $("#sample-topic").textContent = sampling ? "采样中…" : "立即采样";
}

function authLights() {
    const node = $("#platform-status");
    node.replaceChildren();
    for (const platform of names) {
        const status = state.overview.auth.platforms[platform] || {};
        const light = button(platform, () => openAuth(platform).catch(report), "");
        const style = status.verified_ok === true ? "good" : status.verified_ok === false ? "bad"
            : status.configured ? "pending" : "";
        light.prepend(el("i", null, `dot ${style}`));
        light.title = status.verified_message || (status.configured ? "已配置，待验证" : "使用公开渠道");
        node.append(light);
    }
}

function renderOverview() {
    const topic = selected();
    const list = $("#topic-list");
    list.replaceChildren();
    for (const item of state.overview.topics) {
        const card = button("", () => selectTopic(item.id), "topic-card");
        card.setAttribute("aria-current", String(!showSections && item.id === state.id));
        const heading = el("span", null, "topic-card-title");
        heading.append(el("strong", item.name), el("span", topicStates[item.status], `topic-state ${item.status === "active" ? "good" : ""}`));
        const stats = el("span", null, "topic-card-meta");
        const trend = item.trend_percent == null ? "—" : `${item.trend_percent > 0 ? "+" : ""}${fmt(item.trend_percent)}%`;
        stats.append(el("span", `${fmt(item.tracked_works)} 件作品`),
            el("span", trend, item.trend_percent > 0 ? "good-text" : item.trend_percent < 0 ? "bad-text" : ""));
        stats.lastChild.title = "近 24 小时互动增量较前 24 小时变化";
        card.append(heading, stats, sparkline(item.trend));
        list.append(card);
    }
    $("#empty-topic").hidden = showSections || !!topic;
    $("#topic-detail").hidden = showSections || !topic;
    if (state.analysisTopicId !== state.id) loadAnalysisTopic(state.id);
    authLights();
    schedulerStatus();
    if (!topic) {
        if (jumpPending && !showSections) {
            jumpPending = false;
            toast("请先新建追踪话题，采样后即可查看作品排名。");
        }
        return;
    }
    $("#topic-name").textContent = topic.name;
    $("#topic-meta").textContent = `${topicStates[topic.status]} · 每 ${fmt(topic.interval_minutes)} 分钟采样 · ${topic.platforms.join(" / ")}`
        + (topic.last_sampled_at ? ` · 上次采样 ${date(topic.last_sampled_at)}` : "");
    renderBoardReport(topic, topic.board_report);
    renderTopicHeat(topic);
    if (!showSections) loadSiteRanks(topic);
    if (jumpPending && !showSections) focusRankings();
}

let siteKey = "", siteRequest = 0, siteCheck = 0;
const siteReasons = {collecting: "等待跨小时采样", no_sample: "缺少有效样本", no_match: "样本未命中",
    insufficient_matches: "命中不足", insufficient_peers: "参照话题不足", no_attachment: "未找到相近簇",
    no_activity: "样本无可计分活动"};

function siteBasis(source) {
    if (!source?.basis || source.platform !== "B站") return "";
    const mode = source.basis === "delta" ? "回访增量" :
        source.states.first === source.observations ? "首轮均速" : "发布以来均速";
    return mode + " · 增量观测 " + fmt(source.delta_ratio * 100) + "%";
}

function siteCell(row, day) {
    const cell = el("div", null, "site-cell");
    if (row.projection && row.rank != null) {
        for (const [title, item] of [["参照降权", row], ["话题折算", row.projection]]) {
            const line = el("div", null, "site-method");
            line.append(el("b", title));
            if (item.rank == null) line.append(el("span", siteReasons[item.reason] || "暂无估算"));
            else line.append(el("strong", "第 " + fmt(item.rank) + " 名"), el("span", "/ " + fmt(item.candidate_count)));
            cell.append(line);
        }
        if (row.rank_gap != null) cell.append(el("small", row.rank_gap
            ? "两种估算相差 " + Math.abs(row.rank_gap) + " 名" : "两种估算同名次", "site-gap"));
    } else if (row.rank != null) {
        cell.append(el("strong", "第 " + fmt(row.rank) + " 名"),
            el("span", " / " + fmt(row.candidate_count) + " 个话题"));
    } else cell.append(el("span", siteReasons[row.reason] || "暂无估算"));
    const combined = row.platform === "综合";
    const source = row.coverage[0];
    const hint = combined ? row.coverage.map(c => c.platform).join("、")
        : day ? row.hours + "/24 小时" : date(source?.latest);
    if (source) cell.append(el("small", hint + " · 命中 " + fmt(row.matched_count) + "/" + fmt(row.sample_count) + " 条"));
    if (!combined && siteBasis(source)) cell.append(el("small", siteBasis(source)));
    if (!combined && source?.platform === "B站" && row.sample_count && row.reference_id) {
        cell.append(el("small", "归组 " + fmt(100 * row.grouped_count / row.sample_count) + "% · 得分覆盖 "
            + fmt(row.grouped_score) + "%"));
    }
    return cell;
}

function renderSiteRanks(topic, data) {
    const results = $("#site-results");
    const header = el("div", null, "site-row site-header");
    header.append(el("span", "比较范围"), el("span", "当前估算"), el("span", "近 24 小时估算"));
    results.replaceChildren(header);
    $("#site-note").textContent = "「" + topic.name + "」与同批样本中的话题比较。"
        + (data.version ? "参照降权保留关键词总分，话题折算按最相似簇的匹配程度计分。"
            + "B站新投稿单列，不参与综合。" : "B站使用跨分区视频和新投稿。")
        + (data.current[0].coverage.map(x => x.platform).join() !== data.day[0].coverage.map(x => x.platform).join()
            ? " 两列综合排名覆盖的平台不同。" : "");
    const proof = $("#site-proof");
    const picker = el("select");
    picker.setAttribute("aria-label", "选择估算范围");
    const evidence = el("div");
    proof.replaceChildren(el("p", data.method), el("p", "追踪词  " + topic.keywords.join("、")
        + (topic.exclude.length ? "　排除  " + topic.exclude.join("、") : "")), picker, evidence);
    if (data.version) proof.insertBefore(el("p", "聚类模型  " + (data.models.join("、") || "暂无向量，仅按标题及词表归组")
        + "。挂载系数按共同条目与相似标题的折算数，除以命中数和簇大小乘积的平方根。"), picker);
    const scopes = [];
    data.current.forEach((row, i) => {
        scopes.push({label: row.platform, current: row, day: data.day[i]});
        if (row.uploads) scopes.push({label: "B站新投稿", current: row.uploads, day: data.day[i].uploads});
    });
    scopes.forEach(({label: name, current: row, day}, index) => {
        const line = el("div", null, "site-row");
        const label = el("b", name);
        if (index) label.prepend(swatch(row.platform));
        const basis = !index ? "平台等权" : name === "B站新投稿" ? "独立对照" :
            row.platform === "B站" ? (data.version ? "综合、热门及分区榜" : "视频互动与播放") : "公开热词";
        label.append(el("small", basis));
        line.append(label, siteCell(row, false), siteCell(day, true));
        results.append(line);
        picker.add(new Option(name, index));
    });
    picker.value = String(Math.max(0, data.current.findIndex(row => row.platform === "B站")));
    picker.onchange = () => {
        evidence.replaceChildren();
        for (const [period, caption] of [["current", "当前"], ["day", "近 24 小时"]]) {
            const scope = scopes[Number(picker.value)];
            const row = scope[period];
            const card = el("article");
            card.append(el("h3", caption + " · " + scope.label),
                el("p", fmt(row.sample_count) + " 条样本，" + fmt(row.grouped_count) + " 条归组，"
                    + fmt(row.matched_count) + " 条命中" + (row.score == null ? "" : "，原始得分占比 " + fmt(row.score) + "%")));
            if (row.reference_id) card.append(el("p", "固定参照 " + row.reference_count + " 簇 · 覆盖样本得分 "
                + fmt(row.grouped_score) + "% · " + row.reference_id.slice(0, 10)));
            for (const source of row.coverage) {
                const extra = source.platform === "B站"
                    ? " · " + siteBasis(source) + (row.strata ? "" : " · " + source.sources.filter(s => s.startsWith("分区榜·")).length + " 个分区")
                    : " · " + source.sources.join("、");
                card.append(el("p", source.platform + " · " + date(source.first) + (source.latest !== source.first ? " 至 " + date(source.latest) : "")
                    + " · " + source.hours + " 个有效小时" + extra));
                if (source.states && source.platform === "B站") {
                    const s = source.states;
                    card.append(el("p", "语义覆盖 " + source.semantic_count + "/" + source.sample_count
                        + " 条 · 共 " + source.observations + " 次观察，增量 " + (s.delta || 0) + "，首次 " + (s.first || 0)
                        + "，间隔异常 " + (s.gap || 0) + "，回退 " + (s.rollback || 0) + "，字段变化 " + (s.fields_changed || 0)));
                }
            }
            if (row.draws && (row.draws.length || row.sample_count)) {
                const covered = row.draws.filter(d => d.eligible && d.status === "ok").length;
                card.append(el("p", row.draws.length ? "有效抽页 " + covered + "/" + row.draws.length
                    + " · 实际覆盖 " + new Set(row.strata.map(s => s.age_start_hours)).size + "/4 个投稿年龄段，每段 6 小时。"
                    : "缺少随机抽页记录，旧样本来自固定页。"));
            }
            const multi = row.multi_projection;
            if (multi?.rank) card.append(el("h4", "多簇折算 · 第 " + multi.rank + " / " + multi.candidate_count + " 名"),
                el("p", multi.supported + " 条命中关联 " + multi.cluster_count + " 个簇 · 系数 "
                    + multi.coefficient.toFixed(3) + " · 折算得分 " + fmt(multi.score) + "%"));
            if (row.attachments?.length) {
                card.append(el("h4", "最相似的参照簇 · 系数与降权前后得分"));
                for (const a of row.attachments) card.append(el("div", a.name + " · " + a.coefficient.toFixed(3)
                    + " · 共有 " + a.shared + "/" + a.count + " 条，相似 " + a.similar_count + " 条 · "
                    + fmt(a.score) + "% → " + fmt(a.adjusted_score) + "%"
                    + (a.keywords?.length ? " · " + a.keywords.join("、") : "")));
            }
            for (const [mode, estimate] of [["参照降权", row], ["话题折算", row.projection]]) {
                if (!estimate) continue;
                if (estimate.rank == null) {
                    card.append(el("p", mode + " · " + siteReasons[estimate.reason]));
                    continue;
                }
                card.append(el("h4", mode + " · 前五及相邻话题"));
                const seen = new Set();
                for (const peer of [...estimate.leaders, ...estimate.neighbors]) {
                    const id = JSON.stringify(peer);
                    if (seen.has(id)) continue;
                    seen.add(id);
                    card.append(el("div", "第 " + peer.rank + " 名　" + peer.name + " · "
                        + peer.count + " 条 · " + fmt(peer.score) + "%", peer.target ? "site-target" : ""));
                }
            }
            if (row.titles.length) card.append(el("h4", "命中示例"), ...row.titles.map(t => el("div", "· " + t)));
            evidence.append(card);
        }
    };
    picker.onchange();
}

async function loadSiteRanks(topic, force = false) {
    const key = JSON.stringify([topic.id, topic.keywords, topic.exclude, topic.platforms]);
    if (!force && key === siteKey && Date.now() < siteCheck) return;
    const changed = key !== siteKey;
    siteKey = key;
    siteCheck = Date.now() + 300000;
    const request = ++siteRequest;
    const refresh = $("#site-refresh");
    refresh.disabled = true;
    refresh.textContent = "检查中…";
    if (changed) {
        $("#site-results").textContent = "正在读取对照样本…";
        $("#site-note").textContent = "";
        $("#site-proof").replaceChildren();
        $("#site-details").open = false;
    }
    try {
        const path = "/api/topics/" + topic.id + "/site-ranks";
        if (changed) {
            const cached = await api(path);
            if (siteRequest !== request) return;
            renderSiteRanks(topic, cached);
            const checked = cached.refresh_policy.checked_at;
            if (checked && cached.generated_at - checked < 300) return;
        }
        const result = await api(path + "?refresh=true");
        if (siteRequest !== request) return;
        renderSiteRanks(topic, result);
        if (force) toast("已重算，采样周期内复用已有数据。");
    } catch (error) {
        if (siteRequest === request) {
            siteCheck = Date.now() + 60000;
            $("#site-results").textContent = "读取估算失败，请稍后重试。";
            $("#site-proof").replaceChildren();
        }
    } finally {
        if (siteRequest === request) {
            refresh.disabled = false;
            refresh.textContent = "更新估算";
        }
    }
}
$("#site-refresh").onclick = () => loadSiteRanks(selected(), true);


function renderTopicHeat(topic) {
    const heat = topic.topic_heat;
    const kpis = [
        ["当前话题热度", fmt(heat?.current.index), heatCaption(topic, "current")],
        ["24 小时平均热度", fmt(heat?.day.index), heatCaption(topic, "day")],
        ["追踪作品", fmt(topic.tracked_works)], ["24 小时新增互动", fmt(topic.delta_engagement)],
        ["24 小时活跃作者", fmt(topic.active_authors)],
    ];
    $("#kpis").replaceChildren(...kpis.map(([label, value, note]) => {
        const card = el("div", null, "kpi");
        card.append(el("span", label), el("strong", value));
        if (note) card.append(el("small", note));
        return card;
    }));
    $("#heat-scope").textContent = "比较同一话题在哪个平台更热";
    const container = $("#heat-rankings");
    if (!heat) {
        container.textContent = "暂无话题热度数据";
        return;
    }
    container.replaceChildren(...[heat.current, heat.day].map(period => {
        const current = period.hours === 1;
        const panel = el("article", null, "rank-panel");
        const heading = el("div", null, "panel-head");
        heading.append(el("h3", current ? "当前热度排名" : "近 24 小时累计热度排名"),
            el("span", date(period.start) + " – " + (current ? hourFmt.format(period.end * 1000) : date(period.end)), "muted"));
        panel.append(heading);
        const max = Math.max(1, ...period.platforms.map(row => row.score || 0));
        for (const row of period.platforms) {
            const line = el("div", null, "heat-line");
            const meter = el("div", null, "heat-meter");
            const fill = el("i");
            fill.style.backgroundColor = colors[row.platform];
            fill.style.width = (row.score || 0) / max * 100 + "%";
            meter.append(fill);
            const name = el("span", row.platform);
            name.prepend(swatch(row.platform));
            line.append(el("b", row.rank ?? "—"), name, meter, el("strong", fmt(row.score)),
                el("small", row.rank == null ? "缺数据" : current ? "热度指数" : row.observed_hours + "/24 小时"));
            panel.append(line);
        }
        return panel;
    }));
}

function heatCaption(topic, key) {
    const window = topic.topic_heat?.[key];
    if (window?.index == null) return "暂无有效采样";
    const coverage = key === "current" ? "上个完整小时" : "近 24 个完整小时";
    const label = coverage + " · " + window.observed_platforms + "/" + topic.platforms.length + " 平台";
    if (topic.status !== "active") return label;
    // Only compare tracked topics with the same observed platforms in the same window.
    const scope = period => JSON.stringify(period.platforms.filter(p => p.observed_hours > 0).map(p => p.platform).sort());
    const observed = scope(window);
    const peers = state.overview.topics.filter(t => t.status === "active").map(t => t.topic_heat?.[key])
        .filter(p => p?.index != null && p.start === window.start && scope(p) === observed);
    if (peers.length < 2) return label;
    const rank = 1 + peers.filter(p => p.index > window.index).length;
    return label + " · 可比追踪话题中第 " + rank + "/" + peers.length + " 名";
}

function setPlatformOptions(topic) {
    const previous = $("#work-platform").value;
    $("#work-platform").replaceChildren(el("option", "全部平台"));
    $("#work-platform").firstChild.value = "";
    for (const platform of topic.platforms) $("#work-platform").add(new Option(platform, platform));
    $("#work-platform").value = topic.platforms.includes(previous) ? previous : "";
    state.visible = new Set(topic.platforms);
    renderLegend();
}

function renderLegend() {
    const topic = selected();
    const node = $("#platform-toggles");
    node.replaceChildren(...topic.platforms.map((platform) => {
        const toggle = button(platform, () => {
            if (state.visible.has(platform)) state.visible.delete(platform);
            else state.visible.add(platform);
            renderLegend();
            renderTraffic();
        }, "");
        toggle.prepend(swatch(platform));
        toggle.setAttribute("aria-pressed", String(state.visible.has(platform)));
        return toggle;
    }));
}

function selectTopic(id) {
    if (showSections || ["#rankings", "#site-ranks"].includes(location.hash)) {
        changeView(false);
        window.scrollTo(0, 0);
    }
    if (state.id === id) return;
    state.id = id;
    state.curves = null;
    state.clusters = null;
    state.clusterError = false;
    state.metrics = null;
    state.metricsError = false;
    state.macroGroup = null;
    state.clusterLimit = 20;
    state.clusterBoard = "";
    renderClusters();
    state.bucket = null;
    state.revision++;
    renderOverview();
    setPlatformOptions(selected());
    renderDiagnostics();
    refreshDetail().catch(report);
}

async function refreshOverview(force = false) {
    const revision = state.revision;
    const doc = await api("/api/overview?include_metrics=false");
    if (revision !== state.revision) return;
    const oldTopic = selected();
    state.overview = doc;
    if (!selected()) state.id = doc.topics[0]?.id ?? null;
    const topic = selected();
    renderOverview();
    if (!topic) return;
    renderDiagnostics();
    const changed = oldTopic?.id !== topic.id || oldTopic.platforms.join() !== topic.platforms.join();
    if (changed) setPlatformOptions(topic);
    if (changed || force || oldTopic.last_sampled_at !== topic.last_sampled_at) {
        await refreshDetail();
    } else {
        const updates = [];
        if (topic.clustered_at !== oldTopic.clustered_at) updates.push(loadClusters());
        const hour = Math.floor(doc.generated_at / 3600) * 3600;
        if (state.metrics?.metrics.window_end !== hour) updates.push(loadMetrics());
        await Promise.all(updates);
    }
}

async function refreshDetail() {
    const revision = state.revision;
    const results = await Promise.allSettled([loadCurves(), loadWorks(), loadClusters(), loadMetrics()]);
    if (revision !== state.revision) return;
    for (const result of results) {
        if (result.status === "rejected") report(result.reason);
    }
}

function rangeButtons() {
    for (const node of $("#ranges").querySelectorAll("button")) {
        node.setAttribute("aria-pressed", String(node.dataset.range === state.range));
    }
}

async function loadCurves() {
    const request = ++state.chartRequest;
    const query = new URLSearchParams({range: state.range, granularity: $("#granularity").value, metric: $("#metric").value});
    const result = await api(`/api/topics/${state.id}/curves?${query}`);
    if (request !== state.chartRequest) return;
    state.curves = result;
    renderTraffic();
}

async function loadClusters() {
    const request = ++state.clusterRequest;
    const crossPlatform = state.clusterBoard === "cross_platform";
    if (!crossPlatform && !selected()?.platforms.includes(state.clusterBoard)) state.clusterBoard = "";
    const query = new URLSearchParams({range: state.range, limit: 100, platform: crossPlatform ? "" : state.clusterBoard,
        sort: crossPlatform ? "cross_platform" : state.clusterSort});
    if (state.clusterDrive) query.set("drive_type", state.clusterDrive);
    try {
        const result = await api(`/api/topics/${state.id}/clusters?${query}`);
        if (request !== state.clusterRequest) return;
        state.clusters = result;
        state.clusterError = false;
        if (!state.clusterGpuOverride) $("#cluster-gpu").checked = result.prefer_gpu ?? result.gpu_available;
        if (!result.macro_groups.some((group) => group.macro_group === state.macroGroup)) state.macroGroup = null;
        renderClusters();
    } catch (error) {
        if (request !== state.clusterRequest) return;
        state.clusterError = true;
        renderClusterStatus();
    }
}

async function loadMetrics() {
    const request = ++state.metricsRequest;
    try {
        const result = await api(`/api/topics/${state.id}/metrics?range=${state.range}`);
        if (request !== state.metricsRequest) return;
        state.metrics = result;
        state.metricsError = false;
    } catch (error) {
        if (request !== state.metricsRequest) return;
        state.metricsError = true;
    }
    renderDiagnostics();
}

const unitValue = (value, unit = "") => value == null ? "—" : fmt(value) + unit;
const signedValue = (value) => value == null ? "—" : (value > 0 ? "+" : "") + fmt(value);
const percentShare = (value) => value == null ? "—" : `${(value * 100).toFixed(1)}%`;

function metricTiles(metrics, isTopic = false) {
    const grid = el("span", null, isTopic ? "diagnostic-grid" : "cluster-metrics");
    const basis = {views: "播放", engagement: "互动"}[metrics.outperformance_basis];
    const spread = [metrics.active_platforms_count, metrics.enabled_platforms_count].join("/");
    const acceleration = metrics.acceleration_ratio == null ? "—" : signedValue(metrics.acceleration_ratio * 100) + "%";
    const supplyCounts = metrics.supply_recent_works == null ? "" :
        `最近 2 小时 ${fmt(metrics.supply_recent_works)} 件，此前 6 小时 ${fmt(metrics.supply_baseline_works)} 件。`;
    const supplyGrowth = metrics.supply_growth_rate == null
        ? (metrics.supply_recent_works == null ? "基线 0 件" : `${fmt(metrics.supply_recent_works)} 件 / 基线 0 件`)
        : unitValue(metrics.supply_growth_rate, "×");
    const saturation = metrics.supply_saturation_index == null
        ? (metrics.supply_growth_rate == null ? "缺少供给基线" : "缺少可比流量")
        : fmt(metrics.supply_saturation_index);
    const items = [
        ["新增作品速度", unitValue(metrics.new_works_velocity, " 件/h"), "近期每小时新发布或首次发现的作品数。"],
        ["播放量增速", unitValue(metrics.views_per_hour, "/h"),
            "近期每小时播放增量。相对基线 " + unitValue(metrics.views_growth_ratio, "×") + "。"],
        ["流量加速度", signedValue(metrics.traffic_acceleration),
            "近期每小时标准化流量减去基线速度。相对基线 " + acceleration + "。"],
        ["独立作者增长", unitValue(metrics.new_authors_growth, " 位"),
            "近期首次出现的独立作者数。相对基线 " + unitValue(metrics.author_growth_rate, "×") + "。"],
        ["跨平台传播", spread,
            "近期活跃平台数 / 已启用平台数。活跃平台：" + (metrics.active_platforms.join("、") || "无") + "。"],
        ["小作者超额倍数", unitValue(metrics.small_creator_outperformance, "×"),
            "剔除头部账号后与平台基线相比，超过 1.5 倍表示创作红利。依据：" + (basis || "暂无可比数据") + "。"],
        ["内容供给增长", supplyGrowth, supplyCounts + "近期每小时新增作品数与基线之比，基线为 0 时无法计算倍数。"],
        ["饱和指数", saturation, "供给增长倍数减去单作品流量增长倍数，需两项数据均可比较。"],
    ];
    for (const [label, value, tooltip] of items) {
        const item = el("span", null, "cluster-metric");
        item.title = tooltip;
        item.setAttribute("aria-label", label + " " + value + "。" + tooltip);
        if (isTopic) item.tabIndex = 0;
        item.append(el("span", label, "cluster-metric-label"), el("span", value, "cluster-metric-value"));
        grid.append(item);
    }
    return grid;
}

function renderDiagnostics() {
    const payload = state.metrics;
    const metrics = (payload?.topic_id === state.id && payload.range === state.range ? payload.metrics : null)
        ?? (state.range === "24h" ? selected()?.metrics : null);
    const body = $("#diagnostic-body");
    $("#diagnostic-verdict").replaceChildren();
    body.replaceChildren();
    if (!metrics) {
        body.append(el("p", state.metricsError ? "创作指标暂不可用" : "正在读取创作指标…", "muted"));
        return;
    }
    const lifecycle = el("span", metrics.lifecycle_label, "cluster-lifecycle");
    lifecycle.title = metrics.lifecycle_reason;
    $("#diagnostic-verdict").append(lifecycle);
    body.append(metricTiles(metrics, true));
    body.append(el("p", "截至 " + date(metrics.window_end) + " · 最近 2 个完整小时与此前 6 小时对比", "diagnostic-window"));
}

function clusterCard(cluster) {
    const scope = cluster.platform_stats ?? cluster;
    const card = el("article", null, "cluster-card");
    const workList = el("div", null, "cluster-members");
    workList.id = `cluster-works-${cluster.cluster_id}`;
    workList.hidden = true;
    const heading = button(cluster.display_title, toggleWorks, "cluster-toggle");
    heading.setAttribute("aria-expanded", "false");
    heading.setAttribute("aria-controls", workList.id);
    const badges = el("span", null, "cluster-badges");
    const heat = el("span", `共振热度 ${fmt(scope.resonance_heat_score)}`, "cluster-badge cluster-heat");
    const driveShare = scope.top1_work_share >= .70 ? ` · Top1 ${percentShare(scope.top1_work_share)}` : "";
    const drive = el("span", scope.drive_label + driveShare, `cluster-badge cluster-drive ${scope.drive_type}`);
    heat.title = drive.title = scope.heat_verdict;
    const lifecycle = el("span", scope.lifecycle_label, "cluster-lifecycle");
    lifecycle.title = scope.metrics.lifecycle_reason;
    badges.append(heat, drive, lifecycle);
    const platforms = el("span", null, "cluster-platforms");
    for (const [name, item] of Object.entries(cluster.platform_breakdown).sort((a, b) => b[1].works - a[1].works)) {
        const chip = el("span", `${name} ${item.works}`, "cluster-badge");
        chip.title = `${item.authors} 位作者 · 占簇互动增量 ${percentShare(item.share_delta)}`;
        platforms.append(chip);
    }
    const keywords = el("span", null, "cluster-keywords");
    keywords.append(...cluster.keywords.map((word) => el("span", word)));
    const topicId = state.id;
    const range = state.range;
    const platform = state.clusters.platform;
    const representativeWork = cluster.representative_work;
    const actions = el("div", null, "cluster-actions");
    if (representativeWork) {
        const representative = button("代表作品曲线", () => openWork(representativeWork).catch(report), "button small");
        representative.title = representativeWork.platform + " · " + representativeWork.title;
        actions.append(representative);
    }
    actions.append(button("子话题曲线", () => openClusterChart(cluster, range, platform), "button subtle small"));
    const facts = el("span", null, "cluster-facts");
    facts.append(...[
        `Δ互动 ${fmt(scope.delta_engagement)}`, `突增 ${scope.spike_ratio == null ? "基线不足" : fmt(scope.spike_ratio) + "×"}`, `内聚 ${fmt(cluster.cohesion_score)}`,
        `${scope.growing_authors} 位作者增长 · ${scope.unique_authors} 位作者`, `${scope.work_count} 件作品`,
    ].filter(Boolean).map((fact) => el("span", fact)));
    card.append(heading, badges, platforms, keywords, actions, facts, metricTiles(scope.metrics));
    if (cluster.series.length > 1) card.append(sparkline(cluster.series));
    card.append(workList);
    let loaded = 0;
    const isRepresentative = (work) => representativeWork && work.platform === representativeWork.platform
        && work.work_id === representativeWork.work_id;
    function showWork(work, representative = false) {
        const row = el("div", null, "cluster-member");
        if (representative) row.append(el("span", "代表作品", "cluster-badge cluster-heat"));
        row.append(button(work.title || work.work_id, () => openWork(work).catch(report), "work-name"));
        if (work.delta_engagement == null) {
            row.append(el("span", work.platform, "muted"));
        } else {
            row.append(el("span", `${work.platform} · Δ互动 ${fmt(work.delta_engagement)} · Δ播放 ${fmt(work.delta_views)}`, "muted"),
                el("span", `占簇增量 ${percentShare(work.share_of_cluster_delta)}`, "cluster-badge cluster-work-share"));
        }
        workList.append(row);
    }
    function showWorks(items) {
        for (const work of items) {
            if (!isRepresentative(work)) showWork(work);
        }
    }
    const loadMore = button("查看更多作品", async () => {
        loadMore.disabled = true;
        try {
            const query = new URLSearchParams({range, platform, limit: 12, offset: loaded});
            const data = await api(`/api/topics/${topicId}/clusters/${cluster.cluster_id}/works?${query}`);
            loadMore.remove();
            showWorks(data.items);
            loaded += data.items.length;
            if (loaded < data.total && data.items.length) workList.append(loadMore);
        } catch (error) { report(error); }
        finally { loadMore.disabled = false; }
    }, "button subtle small");
    function toggleWorks() {
        const opening = workList.hidden;
        workList.hidden = !opening;
        heading.setAttribute("aria-expanded", String(opening));
        card.classList.toggle("expanded", opening);
        if (!opening || workList.childElementCount) return;
        if (representativeWork) showWork(cluster.top_works.find(isRepresentative) ?? representativeWork, true);
        showWorks(cluster.top_works);
        loaded = cluster.top_works.length;
        if (loaded < scope.work_count) workList.append(loadMore);
    }
    return card;
}

function renderClusterStatus() {
    const data = state.clusters;
    const status = $("#cluster-status");
    if ($("#cluster-run").disabled) {
        status.textContent = "正在本地编码和聚类…";
    } else if (state.clusterError) {
        status.textContent = "子话题暂不可用";
    } else if (data?.engine) {
        status.textContent = (data.model_name ? `上次聚类模型 ${data.model_name} · ` : "")
            + `${data.cluster_count} 个子话题 · ${data.total_works} 件作品 · 噪声 ${fmt(data.noise_ratio * 100)}% · ${date(data.clustered_at)}`
            + (data.guidance ? ` · ${data.guidance}` : "");
    } else {
        status.textContent = data ? "尚无聚类结果" : "正在读取聚类结果…";
    }
}

function renderClusters() {
    renderClusterStatus();
    renderClusterBoards();
    const data = state.clusters;
    const tabs = $("#cluster-groups");
    const cards = $("#cluster-cards");
    tabs.replaceChildren();
    cards.replaceChildren();
    tabs.hidden = !data?.macro_groups.length;
    if (!data?.clusters.length) {
        if (data?.engine) cards.append(el("p", "当前榜单没有符合条件的子话题。", "muted"));
        return;
    }
    for (const group of [{macro_group: null, macro_label: "全部"}, ...data.macro_groups]) {
        const label = group.cluster_count ? `${group.macro_label} · ${group.cluster_count}` : group.macro_label;
        const tab = button(label, () => {
            state.macroGroup = group.macro_group;
            state.clusterLimit = 20;
            renderClusters();
            [...tabs.children].find((node) => node.getAttribute("aria-pressed") === "true")?.focus();
        }, "button subtle small");
        tab.setAttribute("aria-pressed", String(state.macroGroup === group.macro_group));
        tabs.append(tab);
    }
    const matches = data.clusters.filter((cluster) => state.macroGroup === null || cluster.macro_group === state.macroGroup);
    cards.append(...matches.slice(0, state.clusterLimit).map(clusterCard));
    if (state.clusterLimit < matches.length) {
        cards.append(button("显示更多子话题", () => {
            state.clusterLimit += 20;
            renderClusters();
            cards.querySelectorAll(".cluster-toggle")[state.clusterLimit - 20]?.focus();
        }, "button subtle small"));
    }
}

async function selectClusterBoard(board, fromHighlight = false) {
    state.clusterBoard = board;
    if (fromHighlight) {
        state.clusterSort = "resonance";
        state.clusterDrive = "";
    }
    state.macroGroup = null;
    state.clusterLimit = 20;
    await loadClusters();
    if (state.clusterBoard === board) $("#cluster-boards button[aria-pressed='true']")?.focus();
}

function renderClusterBoards() {
    const boards = $("#cluster-boards");
    const highlights = $("#cluster-highlights");
    const configured = selected()?.platforms ?? [];
    const options = [["", "总榜"], ["cross_platform", "跨平台增长"], ...configured.map((name) => [name, name])];
    boards.replaceChildren(...options.map(([key, label]) => {
        const tab = button(label, () => selectClusterBoard(key), "button subtle small");
        tab.setAttribute("aria-pressed", String(state.clusterBoard === key));
        return tab;
    }));
    const sort = $("#cluster-sort");
    sort.options[1].textContent = `${state.range === "all" ? "全部历史" : state.range} 总互动增量`;
    sort.disabled = state.clusterBoard === "cross_platform";
    sort.value = sort.disabled ? "resonance" : state.clusterSort;
    $("#cluster-drive").value = state.clusterDrive;
    const summaries = state.clusters?.platform_summary ?? [];
    highlights.hidden = !summaries.some((item) => item.top_cluster);
    highlights.replaceChildren(...summaries.map(({platform, label, top_cluster: top}) => {
        const highlight = button("", () => selectClusterBoard(platform, true), "cluster-highlight");
        highlight.append(el("span", `${label}共振 Top1`, "muted"),
            el("strong", top?.title ?? "暂无子话题"));
        if (top) highlight.append(el("span", `共振热度 ${fmt(top.resonance_heat_score)} · ${top.drive_label}`, "muted"));
        return highlight;
    }));
}

async function runClustering() {
    const topicId = state.id;
    const control = $("#cluster-run");
    control.disabled = true;
    control.textContent = "聚类运行中…";
    renderClusterStatus();
    try {
        const preferGpu = state.clusterGpuOverride ? $("#cluster-gpu").checked : null;
        const result = await api(`/api/topics/${topicId}/cluster`, "POST", {prefer_gpu_qwen: preferGpu});
        if (topicId === state.id) await loadClusters();
        toast(`聚类完成 · ${result.cluster_count} 个子话题`);
    } catch (error) { report(error); }
    finally {
        control.disabled = false;
        control.textContent = "运行语义聚类";
        renderClusterStatus();
    }
}

function chart(container, series, options = {}) {
    const {fixed, rank, daily, choose, selectedTs, keyboardLabel, widthSeconds, range, end} = options;
    const retained = Object.entries(series).map(([key, points]) => [key, points.filter((point) =>
        point.value != null && Number.isFinite(point.value))]);
    const timestamps = [...new Set(retained.flatMap(([, points]) => points.map((point) => point.ts)))].sort((a, b) => a - b);
    if (!timestamps.length) {
        container.replaceChildren(el("div", "当前筛选范围暂无曲线数据", "chart-empty"));
        return;
    }
    const w = Math.max(280, Math.round(container.clientWidth)), h = 326;
    const pad = {left: 56, right: 20, top: 18, bottom: 40};
    const x0 = pad.left, x1 = w - pad.right, y0 = pad.top, y1 = h - pad.bottom;
    const last = Math.max(end || 0, timestamps.at(-1));
    const first = range ? Math.min(timestamps[0], last - range) : timestamps[0] === last ? last - 1 : timestamps[0];
    let high = fixed || (rank ? 5 : 1);
    for (const [, points] of retained) for (const point of points) high = Math.max(high, point.value);
    const x = (ts) => x0 + (ts - first) / (last - first) * (x1 - x0);
    const y = (value) => rank ? y0 + (value - 1) / Math.max(high - 1, 1) * (y1 - y0)
        : y1 - value / high * (y1 - y0);
    const graphic = svgElement("svg", {viewBox: `0 0 ${w} ${h}`, role: choose ? "group" : "img",
        "aria-label": keyboardLabel || "作品增长曲线", tabindex: 0});
    if (choose) graphic.dataset.interactive = "";
    for (let index = 0; index <= 4; index++) {
        const ordinate = y0 + index / 4 * (y1 - y0);
        graphic.append(svgElement("line", {x1: x0, x2: x1, y1: ordinate, y2: ordinate, stroke: "#1f2630", "stroke-dasharray": index === 4 ? "" : "3 4"}));
        const tick = svgElement("text", {x: x0 - 10, y: ordinate + 4, "text-anchor": "end", fill: "#98a2ad", "font-size": 12});
        const value = rank ? 1 + index / 4 * (high - 1) : high * (1 - index / 4);
        tick.textContent = rank ? Math.round(value) : fmt(value) + (options.unit || "");
        graphic.append(tick);
    }
    const ticks = Math.max(2, Math.min(6, Math.floor((w - x0) / 108)));
    const hourly = range === 86400 && !daily;
    const labels = Array.from({length: ticks}, (_, index) => {
        const ts = first + (last - first) * index / (ticks - 1);
        return hourly ? Math.floor(ts / 3600) * 3600 : ts;
    }).filter((ts) => ts >= first);
    for (const [index, ts] of labels.entries()) {
        const mark = svgElement("text", {x: x(ts), y: h - 12, "text-anchor": index === 0 ? "start" : index === labels.length - 1 ? "end" : "middle",
            fill: "#98a2ad", "font-size": 12});
        const interiorHour = hourly && index > 0 && index < labels.length - 1;
        mark.textContent = daily ? dayFmt.format(ts * 1000) : interiorHour ? hourFmt.format(ts * 1000) : date(ts);
        graphic.append(mark);
    }
    const lookup = new Map();
    for (const [key, points] of retained) {
        const color = colors[key] || "#5b8def";
        lookup.set(key, new Map(points.map(({ts, value}) => [ts, value])));
        let previous = null, previousLabels, path = "";
        const step = options.maxGap ?? (widthSeconds >= 3600 ? widthSeconds * 3 : Infinity);
        for (const point of series[key]) {
            if (point.value == null || !Number.isFinite(point.value)) {
                previous = null;
                continue;
            }
            path += `${previous === null || point.ts - previous > step || point.has_labels !== previousLabels ? "M" : "L"}${x(point.ts).toFixed(2)} ${y(point.value).toFixed(2)} `;
            previous = point.ts;
            previousLabels = point.has_labels;
        }
        graphic.append(svgElement("path", {d: path, stroke: color, "stroke-width": 2.1, fill: "none", "stroke-linejoin": "round", "stroke-linecap": "round"}));
        const stride = Math.max(1, Math.ceil(points.length / 100));
        for (const [index, point] of points.entries()) {
            if (index % stride !== 0) continue;
            graphic.append(svgElement("circle", {cx: x(point.ts), cy: y(point.value), r: points.length > 100 ? 1.8 : 2.6,
                fill: point.inferred ? "var(--surface)" : color, stroke: color, "stroke-dasharray": point.inferred ? "2 1" : ""}));
        }
    }
    const cursor = svgElement("line", {y1: y0, y2: y1, stroke: "#93b4f5", "stroke-dasharray": "4 4", visibility: "hidden"});
    const dots = svgElement("g");
    graphic.append(cursor, dots);
    const tooltip = el("div", null, "chart-tooltip");
    tooltip.hidden = true;
    tooltip.setAttribute("role", "tooltip");
    container.replaceChildren(graphic, tooltip);
    const selected = timestamps.indexOf(selectedTs);
    let index = Math.max(0, selected);
    function show(ts, withTooltip) {
        cursor.setAttribute("x1", x(ts));
        cursor.setAttribute("x2", x(ts));
        cursor.setAttribute("visibility", "visible");
        const label = el("time", daily ? `${dayFmt.format(ts * 1000)} UTC` : preciseFmt.format(ts * 1000));
        tooltip.replaceChildren(label);
        dots.replaceChildren();
        for (const [key, values] of lookup) {
            const value = values.get(ts);
            if (value == null) continue;
            const name = el("span", key);
            name.prepend(swatch(key));
            const line = el("div");
            line.append(name, el("strong", rank && value ? positionText(options.board, value) : fmt(value) + (options.unit || "")));
            tooltip.append(line);
            dots.append(svgElement("circle", {cx: x(ts), cy: y(value), r: 4.5, fill: colors[key] || "#5b8def", stroke: "#0c0f14", "stroke-width": 1.6}));
        }
        tooltip.hidden = !withTooltip;
        tooltip.style.left = `${Math.max(0, Math.min(x(ts) + 12, w - tooltip.offsetWidth))}px`;
        tooltip.style.top = "13px";
    }
    function reset() {
        tooltip.hidden = true;
        if (selected !== -1) show(timestamps[selected], false);
        else {
            cursor.setAttribute("visibility", "hidden");
            dots.replaceChildren();
        }
    }
    function nearest(event) {
        const bounds = graphic.getBoundingClientRect();
        const target = first + (event.clientX - bounds.left - x0) / (x1 - x0) * (last - first);
        let low = 0, high = timestamps.length - 1;
        while (low < high) {
            const middle = Math.floor((low + high) / 2);
            if (target > (timestamps[middle] + timestamps[middle + 1]) / 2) low = middle + 1;
            else high = middle;
        }
        return low;
    }
    graphic.addEventListener("pointermove", (event) => { index = nearest(event); show(timestamps[index], true); });
    graphic.addEventListener("pointerleave", reset);
    graphic.addEventListener("blur", reset);
    graphic.addEventListener("click", (event) => choose?.(timestamps[nearest(event)]));
    graphic.addEventListener("keydown", (event) => {
        if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
            event.preventDefault();
            index = Math.min(timestamps.length - 1, Math.max(0, index + (event.key === "ArrowRight" ? 1 : -1)));
            show(timestamps[index], true);
        } else if (choose && event.key === "Enter") {
            event.preventDefault();
            choose(timestamps[index]);
            $("svg", container)?.focus();
        }
    });
    reset();
}

function renderTraffic() {
    const data = state.curves;
    $("#board-source").hidden = $("#board-point").hidden = data?.metric !== "board_rank";
    if (data?.metric === "board_rank") return renderBoardChart(data);
    if (!data) {
        $("#traffic-chart").replaceChildren(el("div", "正在读取曲线", "chart-empty"));
        $("#peaks").hidden = true;
        return;
    }
    const series = Object.fromEntries(Object.entries(data.series).filter(([platform]) => state.visible.has(platform)));
    const durations = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400};
    chart($("#traffic-chart"), series, {
        fixed: data.metric === "normalized_index" ? 100 : null, rank: data.metric === "board_rank",
        daily: data.granularity === "day", range: durations[data.range], widthSeconds: data.bucket_seconds,
        end: durations[data.range] && Math.floor(state.overview.generated_at / data.bucket_seconds) * data.bucket_seconds,
        choose: drill, selectedTs: state.bucket, keyboardLabel: "流量曲线。方向键移动，回车查看该时间桶作品。",
    });
    const visiblePeaks = data.peaks.filter((peak) => state.visible.has(peak.platform)).slice(0, 5);
    const peaks = $("#peaks");
    peaks.hidden = !visiblePeaks.length;
    peaks.replaceChildren(el("span", "波峰"));
    for (const peak of visiblePeaks) {
        const label = data.metric === "board_rank" ? `第 ${peak.value} 名` : fmt(peak.value);
        const node = button(`${peak.platform} · ${data.granularity === "day" ? dayFmt.format(peak.ts * 1000) : date(peak.ts)} · ${label}`,
            () => drill(peak.ts), "button small");
        node.prepend(swatch(peak.platform));
        peaks.append(node);
    }
    $("#curve-meta").textContent = data.granularity === "day" ? "按 UTC 自然日聚合 · 点击曲线查看贡献作品"
        : data.range === "24h" ? "近 1 天 · 本地时间 · 点击曲线查看贡献作品"
            : "点击曲线查看该时间桶的贡献作品";
}

function drill(ts) {
    state.bucket = ts;
    renderTraffic();
    loadWorks().catch(report);
}

async function loadWorks() {
    const request = ++state.workRequest;
    const granularity = $("#granularity").value;
    const metric = $("#metric").value;
    const deltaLabels = {delta_comments: "评论增量", delta_views: "播放增量", delta_likes: "点赞增量"};
    const showSpecific = state.bucket !== null && !!deltaLabels[metric];
    const query = new URLSearchParams({granularity, metric, sort: $("#work-sort").value, limit: 100});
    if ($("#work-platform").value) query.set("platform", $("#work-platform").value);
    if (state.bucket !== null) query.set("bucket_ts", state.bucket);
    $("#clear-drill").hidden = state.bucket === null;
    $("#work-delta-label").textContent = showSpecific ? deltaLabels[metric] : "互动增量";
    $("#drill-time").textContent = state.bucket === null ? "近 24 小时互动增量与累计互动"
        : `${granularity === "day" ? dayFmt.format(state.bucket * 1000) + " UTC" : preciseFmt.format(state.bucket * 1000)} · 该时间桶的贡献作品`;
    const result = await api(`/api/topics/${state.id}/works?${query}`);
    if (request !== state.workRequest) return;
    const tbody = $("#work-rows");
    tbody.replaceChildren(...result.items.map((item) => {
        const row = el("tr");
        const title = el("td");
        title.append(button(item.title || item.work_id, () => openWork(item).catch(report), "work-name"));
        if (item.author) title.append(el("div", item.author, "work-author"));
        const platform = el("td", item.platform);
        platform.prepend(swatch(item.platform));
        row.append(title, platform, el("td", item.pinned ? "已钉选" : tiers[item.tracking_tier]),
            el("td", fmt(item[showSpecific ? metric : "delta_engagement"]), "numeric"), el("td", fmt(item.engagement), "numeric"),
            el("td", date(item.last_tracked_at), "numeric"));
        return row;
    }));
    if (!result.items.length) {
        const row = el("tr");
        const cell = el("td", state.bucket === null ? "暂无追踪作品。可钉选链接或发起采样。" : "该时间桶暂无作品级数据。", "empty-table");
        cell.colSpan = 6;
        row.append(cell);
        tbody.append(row);
    }
}

function openTopic(topic) {
    state.editing = topic?.id ?? null;
    const form = $("#topic-form");
    form.reset();
    $("#topic-dialog-title").textContent = topic ? "编辑话题" : "新建追踪话题";
    $("#topic-delete").hidden = !topic;
    $("#topic-error").hidden = true;
    for (const [key, value] of Object.entries({name: topic?.name || "", keywords: topic?.keywords.join("，") || "",
        exclude: topic?.exclude.join("，") || "", notes: topic?.notes || "", interval_minutes: topic?.interval_minutes ?? 60,
        discover_every_n: topic?.discover_every_n ?? 2, status: topic?.status || "active"})) form.elements[key].value = value;
    $("#topic-platforms").replaceChildren(...names.map((name) => {
        const label = el("label");
        const box = el("input");
        box.type = "checkbox";
        box.name = "platforms";
        box.value = name;
        box.checked = !topic || topic.platforms.includes(name);
        label.append(box, name);
        return label;
    }));
    $("#topic-dialog").showModal();
}

async function saveTopic(event) {
    event.preventDefault();
    const submit = event.currentTarget.querySelector("button[type=submit]");
    if (submit.disabled) return;
    const fields = new FormData(event.currentTarget);
    const body = Object.fromEntries(fields);
    for (const key of ["keywords", "exclude"]) body[key] = body[key].split(/[,，、；;\n]+/).map((part) => part.trim()).filter(Boolean);
    for (const key of ["interval_minutes", "discover_every_n"]) body[key] = Number(body[key]);
    body.platforms = fields.getAll("platforms");
    const label = submit.textContent;
    submit.disabled = true;
    submit.textContent = "正在保存…";
    $("#topic-error").hidden = true;
    try {
        if (body.platforms.length === 0 || body.keywords.length === 0) throw new Error("请填写关键词并选择至少一个平台");
        const id = state.editing;
        const topic = await api(id ? `/api/topics/${id}` : "/api/topics", id ? "PATCH" : "POST", body);
        $("#topic-dialog").close();
        if (showSections) changeView(false);
        state.id = topic.id;
        state.bucket = null;
        state.revision++;
        refreshOverview(true).catch(report);
    } catch (error) {
        $("#topic-error").textContent = error.message;
        $("#topic-error").hidden = false;
    } finally {
        submit.disabled = false;
        submit.textContent = label;
    }
}

function openClusterChart(cluster, range, platform) {
    const dialog = $("#cluster-chart-dialog");
    const metric = $("#cluster-chart-metric");
    const scope = platform || "全平台";
    const period = {"24h": "近 24 小时", "7d": "近 7 天", "30d": "近 30 天", all: "全部时间"}[range];
    $("#cluster-chart-title").textContent = cluster.display_title;
    $("#cluster-chart-scope").textContent = [scope, period, "每小时"].join(" · ");
    metric.value = "value";
    const render = () => {
        const label = metric.selectedOptions[0].textContent;
        const points = cluster.series.map((row) => ({ts: row.ts, value: row[metric.value]}));
        chart($("#cluster-chart"), {[label]: points}, {
            fixed: metric.value === "value" ? 100 : null,
            keyboardLabel: "子话题" + label + "曲线",
        });
    };
    metric.onchange = render;
    dialog.showModal();
    render();
}

async function openWork(item) {
    const dialog = $("#work-dialog");
    state.work = null;
    $("#work-chart").replaceChildren(el("div", "正在读取作品历史", "chart-empty"));
    $("#work-facts").replaceChildren();
    $("#work-title").textContent = item.title || item.work_id;
    $("#work-link").hidden = true;
    $("#work-metric").value = "engagement";
    dialog.showModal();
    state.work = await api(`/api/works/${encodeURIComponent(item.platform)}/${encodeURIComponent(item.work_id)}/history`);
    try {
        const url = new URL(item.url || state.work.work.url);
        if (["https:", "http:"].includes(url.protocol)) {
            $("#work-link").href = url;
            $("#work-link").hidden = false;
        }
    } catch { /* The original work may no longer have a recorded URL. */ }
    renderWork();
}

function renderWork() {
    if (!state.work) return;
    const field = $("#work-metric").value;
    const {work, points} = state.work;
    chart($("#work-chart"), {[work.platform]: points.map((point) => ({ts: point.ts, value: point[field]}))});
    const latest = points.at(-1);
    $("#work-facts").replaceChildren(el("div", `${work.platform} · ${points.length} 个采样点`),
        el("div", `首次采样 ${date(points[0]?.ts)} · 最近采样 ${date(latest?.ts)}`),
        el("div", `播放 ${fmt(latest?.views)} · 点赞 ${fmt(latest?.likes)} · 评论 ${fmt(latest?.comments)} · 转发 ${fmt(latest?.shares)} · 收藏 ${fmt(latest?.collects)} · 弹幕 ${fmt(latest?.danmaku)}`));
}

const credentialLabels = {cookie: "Cookie", token: "TikHub Token", app_id: "App ID", app_secret: "App Secret"};
const sourceLabels = {manual: "手动配置", chrome: "Chrome 导入", edge: "Edge 导入", playwright: "浏览器登录", environment: "环境变量"};

function authCard(platform, credential) {
    const card = el("section", null, "auth-card");
    card.dataset.platform = platform;
    const provider = platform === "tikhub" ? "TikHub" : platform;
    const heading = el("h3", provider);
    const verified = credential.verified_ok;
    heading.append(el("span", verified ? "已验证" : verified === false ? "验证失败" : credential.configured ? "待验证" : "未配置",
        `badge ${verified ? "good" : verified === false ? "bad" : ""}`));
    card.append(heading, el("p", [sourceLabels[credential.source], credential.masked_preview,
        credential.updated_at ? "更新于 " + date(credential.updated_at) : null,
        credential.verified_at ? "验证于 " + date(credential.verified_at) : null, credential.verified_message]
        .filter(Boolean).join(" · ") || (platform === "tikhub" ? "按需启用 TikHub 备用采集渠道" : "使用公开渠道")));
    const actions = el("div", null, "auth-actions");
    const message = el("p");
    message.hidden = true;
    const showMessage = (text) => { message.textContent = text; message.hidden = !text; };
    const base = "/api/auth/";
    const encoded = encodeURIComponent(platform);
    async function operate(node, run, refresh = true) {
        node.disabled = true;
        try {
            const result = await run();
            if (refresh) {
                await openAuth(platform);
                await refreshOverview();
            }
            return result;
        } catch (error) {
            showMessage(error.message);
        } finally {
            node.disabled = false;
        }
    }
    if (platform !== "tikhub") {
        const browser = el("select");
        browser.setAttribute("aria-label", `${provider} Cookie 来源`);
        browser.add(new Option("Chrome", "chrome"));
        browser.add(new Option("Edge", "edge"));
        const importButton = button("导入 Cookie", () => operate(importButton,
            () => api(base + "browser-import/" + encoded, "POST", {browser: browser.value})), "button small");
        let sessionPoll;
        const sync = button("保存并同步 Cookie", () => manage("sync"), "button small");
        sync.hidden = true;
        const login = button("打开浏览器登录", () => manage("open"), "button small");
        async function manage(action) {
            const result = await operate(action === "sync" ? sync : login,
                () => api(base + "browser-login/" + encoded, "POST", {action}), false);
            clearTimeout(sessionPoll);
            if (!result) return;
            showMessage(result.message);
            sync.hidden = result.state !== "ready";
            if (result.state === "saved") {
                await openAuth(platform);
                await refreshOverview();
            } else if (["opening", "ready", "verifying"].includes(result.state)) {
                sessionPoll = setTimeout(() => { if (card.isConnected && $("#auth-dialog").open) manage("status").catch(report); }, 1000);
            }
        }
        actions.append(browser, importButton, login, sync);
        card.resumeLogin = () => manage("status");
    }
    const form = el("form");
    form.hidden = true;
    actions.append(button("手动配置", () => { form.hidden = !form.hidden; if (!form.hidden) $("input", form).focus(); }, "button small"));
    const verify = button("测试连通性", () => operate(verify,
        () => api(base + "verify/" + encoded, "POST")), "button small");
    actions.append(verify);
    const fields = platform === "tikhub" ? ["token"] : ["微博", "抖音"].includes(platform) ? ["cookie", "app_id", "app_secret"] : ["cookie"];
    for (const key of fields) {
        const label = el("label", credentialLabels[key]);
        const input = el("input");
        input.type = "password";
        input.name = key;
        input.autocomplete = "new-password";
        input.placeholder = "输入新值，留空保留现有配置";
        label.append(input);
        form.append(label);
    }
    const footer = el("div", null, "auth-actions");
    const submit = el("button", "保存凭证", "button small primary");
    submit.type = "submit";
    footer.append(submit, button("清除已保存凭证", () => {
        if (window.confirm(`清除 ${provider} 的凭证并关闭该平台的环境变量后备？`)) {
            operate(submit, () => api(base + "credentials", "POST", {platform, ...Object.fromEntries(fields.map((key) => [key, ""]))}));
        }
    }, "button small danger"));
    form.append(footer);
    form.addEventListener("submit", (event) => {
        event.preventDefault();
        const data = Object.fromEntries([...new FormData(form)].filter(([, value]) => value.trim()));
        if (Object.keys(data).length === 0) { showMessage("请填写需要更新的凭证"); return; }
        form.reset();
        operate(submit, () => api(base + "credentials", "POST", {platform, ...data}));
    });
    card.append(actions, message, form);
    return card;
}

async function openAuth(platform) {
    const dialog = $("#auth-dialog");
    const doc = await api("/api/auth/status");
    const cards = [...names, "tikhub"].map((name) => authCard(name, doc.platforms[name] || doc.tikhub));
    $("#auth-cards").replaceChildren(...cards);
    if (!dialog.open) dialog.showModal();
    const target = cards.find((card) => card.dataset.platform === platform);
    target?.scrollIntoView({block: "nearest"});
    if (target?.resumeLogin) {
        const result = await api("/api/auth/browser-login/" + encodeURIComponent(platform), "POST", {action: "status"});
        if (["opening", "ready", "verifying"].includes(result.state)) target.resumeLogin().catch(report);
    }
}

async function loadRuns() {
    const {items} = await api("/api/runs?limit=50");
    $("#run-items").replaceChildren(...items.map((run) => {
        const card = el("article", null, "run-item");
        const header = el("header");
        header.append(el("strong", `${run.platform} · ${stageLabels[run.stage] || run.stage}`),
            el("span", run.ok ? "成功" : "未取得数据", `badge ${run.ok ? "good" : "bad"}`),
            el("time", date(run.started_at)));
        card.append(header, el("p", [run.topic_name, run.adapter, run.auth_status,
            `命中 ${run.items_found}`, `采样 ${run.items_sampled}`].filter(Boolean).join(" · ")));
        if (run.message) card.append(el("div", run.message, "muted"));
        return card;
    }));
    if (!items.length) $("#run-items").append(el("p", "尚无采集记录", "muted"));
}

let maintaining = false;
async function loadMaintenanceStatus() {
    const data = await api("/api/maintenance/status");
    if (maintaining) return;
    const status = $("#maintenance-status");
    $("#maintenance-run").disabled = data.state === "running";
    status.hidden = data.state === "idle";
    status.textContent = data.state === "running" ? "正在维护 SQLite…" : data.error ||
        (data.stats ? `上次维护 ${date(data.last_finished_at)} · 清理 ${fmt(data.stats.runs_deleted)} 条日志 · 压缩 ${fmt(data.stats.metrics_compacted)} 条采样 · WAL ${fmt(data.stats.wal_bytes_after)} 字节` : "");
}

const analysisStatuses = {running: "分析中", completed: "已完成", failed: "失败"};
const analysisRanges = {"3h": "3 小时", "24h": "24 小时", "7d": "7 天", "30d": "30 天", all: "全部历史"};
const analysisTime = new Intl.DateTimeFormat("zh-CN", {month: "numeric", day: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"});
const watchedAnalyses = new Set();
const analysisSubmissions = new Set();

function providerStatus(provider) {
    if (provider.available) return "可用";
    if (provider.installed || provider.command_template !== provider.default_template) return "命令不可用";
    return provider.id === "custom" ? "未配置" : "未检测到";
}

function setProviders(result) {
    state.providers = result.providers;
    state.providerError = result.config_error || "";
    const select = $("#agent-provider");
    const previous = select.value;
    const sorted = [...state.providers].sort((a, b) =>
        Number(b.installed) - Number(a.installed) || Number(b.available) - Number(a.available));
    select.replaceChildren(...sorted.map((provider) => {
        const option = new Option(provider.available ? provider.label : provider.label + " · " + providerStatus(provider),
            provider.id);
        option.disabled = !provider.available;
        option.title = provider.note;
        return option;
    }));
    const available = sorted.filter((provider) => provider.available);
    if (!available.length) select.prepend(new Option("选择本机 CLI", ""));
    select.value = available.find((provider) => provider.id === previous)?.id || available[0]?.id || "";
    renderAnalysis();
}

async function loadProviders() {
    try {
        setProviders(await api("/api/agent/providers"));
    } catch (error) {
        state.providerError = error.message;
        renderAnalysis();
    }
}

function appendReportInline(node, text) {
    const tokens = /\[([^\]]+)\]\((https?:\/\/(?:[^\s()]+|\([^\s()]*\))+)\)|(https?:\/\/[^\s<>]+)|\*\*([^*]+)\*\*|\x60([^\x60]+)\x60/gi;
    let offset = 0;
    for (const match of text.matchAll(tokens)) {
        node.append(text.slice(offset, match.index));
        const [raw, label, link, bare, bold, code] = match;
        if (link || bare) {
            const value = link || bare.replace(/[.,;!?，。；！？）]+$/, "");
            try {
                const url = new URL(value);
                if (url.username || url.password) throw new TypeError();
                const anchor = el("a", label || value);
                anchor.href = url.href;
                anchor.target = "_blank";
                anchor.rel = "noopener noreferrer";
                node.append(anchor, bare ? bare.slice(value.length) : "");
            } catch {
                node.append(raw);
            }
        } else {
            node.append(el(bold ? "strong" : "code", bold || code));
        }
        offset = match.index + raw.length;
    }
    node.append(text.slice(offset));
}

function renderReport(markdown) {
    const report = el("div", null, "analysis-report");
    let list, code;
    for (const line of markdown.split(/\r?\n/)) {
        if (/^\s*[\x60]{3}/.test(line)) {
            if (code) {
                code = null;
            } else {
                code = el("pre");
                report.append(code);
            }
            list = null;
        } else if (code) {
            code.append(line + "\n");
        } else if (line.trim()) {
            const heading = /^(#{1,6})\s+(.+)$/.exec(line);
            const item = /^\s*(?:([-+*])|\d+[.)])\s+(.+)$/.exec(line);
            if (item) {
                const tag = item[1] ? "ul" : "ol";
                if (list?.localName !== tag) {
                    list = el(tag);
                    report.append(list);
                }
                const entry = el("li");
                appendReportInline(entry, item[2]);
                list.append(entry);
            } else {
                list = null;
                const block = el(heading ? "h" + Math.min(5, 2 + heading[1].length) : "p");
                appendReportInline(block, heading ? heading[2] : line);
                report.append(block);
            }
        } else {
            list = null;
        }
    }
    return report;
}

function renderAnalysis() {
    const provider = state.providers?.find((item) => item.id === $("#agent-provider").value);
    const submitting = analysisSubmissions.has(state.id);
    const running = state.analyses.some((item) => item.status === "running");
    const run = $("#analysis-run");
    run.disabled = !state.id || !provider?.available || state.analysisLoading || submitting || running;
    run.setAttribute("aria-busy", String(submitting || running));
    run.textContent = submitting || running ? "分析中…" : "深度分析";
    const status = $("#analysis-status");
    const hint = submitting || running ? "本机 Agent 正在核验资料，完成后会自动更新。"
        : state.providerError || (state.providers?.some((item) => item.available) === false
            ? "本机没有可用的 Agent CLI。可以复制分析 Prompt，到常用的 AI 工具继续核验。" : "");
    if (status.textContent !== hint) status.textContent = hint;
    status.hidden = !hint;

    const body = $("#analysis-body");
    const record = state.analysisRecord;
    body.replaceChildren();
    if (record) {
        body.append(el("p", [record.command_label || record.provider, analysisRanges[record.range_key],
            date(record.created_at), analysisStatuses[record.status]].filter(Boolean).join(" · "), "analysis-report-meta"));
        if (record.status === "completed") body.append(renderReport(record.markdown || ""));
        if (record.status === "failed" && record.error) body.append(el("pre", record.error, "analysis-error"));
    } else {
        body.append(el("p", state.analysisLoading || state.selectedAnalysisId
            ? "正在读取分析记录…" : "尚无深度分析记录。", "muted"));
    }

    const history = $("#analysis-history");
    const focused = document.activeElement?.dataset.analysisId;
    history.hidden = !state.analyses.length;
    history.replaceChildren(el("span", "分析记录"));
    for (const item of state.analyses) {
        const entry = button([item.command_label || item.provider, analysisRanges[item.range_key],
            analysisTime.format(item.created_at * 1000), analysisStatuses[item.status]].join(" · "),
        () => showAnalysis(item.id).catch(report), "button subtle small");
        entry.dataset.analysisId = item.id;
        entry.setAttribute("aria-pressed", String(item.id === state.selectedAnalysisId));
        history.append(entry);
        if (entry.dataset.analysisId === focused) entry.focus({preventScroll: true});
    }
}

function updateAnalysis(record) {
    if (record.topic_id !== state.analysisTopicId) return;
    if (record.command_label === "Codex · 小时研判") showHourlyReview(record);
    const previous = state.analyses.find((item) => item.id === record.id);
    if (previous && previous.status !== "running" && record.status === "running") return;
    state.analyses = [record, ...state.analyses.filter((item) => item.id !== record.id)]
        .sort((a, b) => b.created_at - a.created_at || b.id - a.id).slice(0, 10);
    if (record.id === state.selectedAnalysisId) state.analysisRecord = record;
    renderAnalysis();
}

function showHourlyReview(record) {
    const panel = $("#hourly-review");
    if (record.topic_id !== state.id || Number(panel.dataset.id) > record.id) return;
    panel.dataset.id = String(record.id);
    panel.hidden = false;
    const head = el("div", null, "hourly-head");
    head.append(el("strong", "B站 · 小时研判"), el("small", "Codex · " + date(record.finished_at || record.created_at)));
    const history = button("查看历史", () => {
        showAnalysis(record.id).catch(report);
        $("#analysis-panel").scrollIntoView({block: "start"});
    }, "button subtle small");
    head.append(history);
    panel.replaceChildren(head, record.markdown ? renderReport(record.markdown)
        : el("p", record.error || "正在分析本轮样本…"));
}

async function checkHourlyReview() {
    if (!state.id || showSections || document.hidden) return;
    const topicId = state.id;
    try {
        const {items} = await api("/api/topics/" + topicId + "/analyses");
        if (topicId !== state.id) return;
        const item = items.find(r => r.command_label === "Codex · 小时研判");
        if (!item || $("#hourly-review").dataset.id === String(item.id)) return;
        updateAnalysis(await api("/api/analyses/" + item.id));
    } catch {
        // The next check retries without interrupting the dashboard.
    }
}

setInterval(checkHourlyReview, 60000);
document.addEventListener("visibilitychange", checkHourlyReview);

function watchAnalysis(id) {
    if (watchedAnalyses.has(id)) return;
    const deadline = Date.now() + 300_000;
    watchedAnalyses.add(id);
    const tick = async () => {
        try {
            const record = await api("/api/analyses/" + id);
            if (record.status !== "running") {
                updateAnalysis(record);
                watchedAnalyses.delete(id);
                return;
            }
        } catch (error) {
            if (error.status === 404 || Date.now() > deadline) {
                watchedAnalyses.delete(id);
                if (state.analyses.some((item) => item.id === id)) loadAnalysisTopic(state.id);
                return;
            }
        }
        setTimeout(tick, 1500);
    };
    setTimeout(tick, 800);
}

async function showAnalysis(id) {
    state.selectedAnalysisId = id;
    state.analysisRecord = state.analyses.find((item) => item.id === id) || null;
    renderAnalysis();
    const record = await api("/api/analyses/" + id);
    updateAnalysis(record);
    if (record.status === "running") watchAnalysis(id);
}

async function loadAnalysisTopic(topicId) {
    $("#hourly-review").hidden = true;
    delete $("#hourly-review").dataset.id;
    state.analysisTopicId = topicId;
    const request = ++state.analysisRequest;
    state.analyses = [];
    state.selectedAnalysisId = null;
    state.analysisRecord = null;
    state.analysisLoading = !!topicId;
    renderAnalysis();
    if (!topicId) return;
    try {
        const {items} = await api("/api/topics/" + topicId + "/analyses");
        if (request !== state.analysisRequest) return;
        state.analyses = items;
        for (const item of items) if (item.status === "running") watchAnalysis(item.id);
        if (items.length) await showAnalysis(items[0].id);
        if (request === state.analysisRequest && items.some(item => item.command_label === "Codex · 小时研判")
            && $("#hourly-review").hidden) await checkHourlyReview();
    } catch (error) {
        if (request === state.analysisRequest) report(error);
    } finally {
        if (request === state.analysisRequest) {
            state.analysisLoading = false;
            renderAnalysis();
        }
    }
}

async function startAnalysis() {
    const topicId = state.id;
    const range = state.range;
    const provider = state.providers.find((item) => item.id === $("#agent-provider").value);
    analysisSubmissions.add(topicId);
    renderAnalysis();
    try {
        const record = await api("/api/topics/" + topicId + "/analyze", "POST", {provider: provider.id, range});
        if (topicId === state.analysisTopicId) state.selectedAnalysisId = record.id;
        updateAnalysis({...record, range_key: range, command_label: provider.label});
        watchAnalysis(record.id);
    } catch (error) {
        report(error);
    } finally {
        analysisSubmissions.delete(topicId);
        renderAnalysis();
    }
}

async function copyAnalysisPrompt() {
    const query = new URLSearchParams({range: state.range});
    const {prompt} = await api("/api/topics/" + state.id + "/analysis-prompt?" + query);
    try {
        await navigator.clipboard.writeText(prompt);
        toast("已复制分析 Prompt");
    } catch {
        $("#analysis-prompt-text").textContent = prompt;
        $("#analysis-prompt-dialog").showModal();
    }
}

function renderAgentConfig() {
    const providers = state.providers || [];
    $("#agent-provider-list").replaceChildren(...providers.filter((item) => item.id !== "custom").map((provider) => {
        const row = el("label", null, "provider-item");
        const name = el("strong", provider.label + " · " + providerStatus(provider));
        const hint = el("span", provider.note, "field-hint");
        const input = el("input");
        input.name = provider.id;
        input.maxLength = 500;
        input.placeholder = provider.default_template;
        input.value = provider.command_template === provider.default_template ? "" : provider.command_template;
        row.append(name, hint, input);
        return row;
    }));
    $("#custom-agent-command").value = providers.find((item) => item.id === "custom")?.command_template || "";
    const error = $("#agent-config-error");
    error.textContent = state.providerError;
    error.hidden = !state.providerError;
}

async function openAgentConfig() {
    const dialog = $("#agent-config-dialog");
    if (dialog.open) return;
    if (!state.providers) await loadProviders();
    if (!dialog.open) {
        renderAgentConfig();
        dialog.showModal();
    }
}

async function saveAgentConfig(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const submit = $("button[type=submit]", form);
    const error = $("#agent-config-error");
    const data = new FormData(form);
    const custom_command = data.get("custom_command");
    data.delete("custom_command");
    submit.disabled = true;
    error.hidden = true;
    try {
        setProviders(await api("/api/agent/providers", "POST", {overrides: Object.fromEntries(data), custom_command}));
        $("#agent-config-dialog").close();
        toast("已保存本机 Agent 命令");
    } catch (failure) {
        error.textContent = failure.message;
        error.hidden = false;
    } finally {
        submit.disabled = false;
    }
}

const watchedTasks = new Map();
async function sample(all) {
    const path = all ? "/api/topics/sample" : `/api/topics/${state.id}/sample`;
    const result = await api(path, "POST");
    const tasks = all ? result.tasks : [result];
    for (const task of tasks) watchedTasks.set(task.task_id, task);
    toast(tasks.length ? "已提交采样，进度可在顶部和采集日志查看" : "没有启用的话题");
    await refreshOverview();
}

async function poll() {
    try {
        await refreshOverview();
        for (const key of watchedTasks.keys()) {
            const task = await api(`/api/sampling/${key}`);
            if (task.finished_at) {
                watchedTasks.delete(key);
                toast(task.message);
            }
        }
        if ($("#runs-dialog").open) await Promise.all([loadRuns(), loadMaintenanceStatus()]);
    } catch (error) {
        if (!state.overview) $("#scheduler-status").textContent = "本机服务连接失败";
    } finally {
        setTimeout(poll, watchedTasks.size || state.overview?.scheduler.active_tasks.length ? 2000 : 8000);
    }
}

for (const close of document.querySelectorAll("[data-close]")) close.onclick = () => close.closest("dialog").close();
$("#topic-new").onclick = $("#empty-new").onclick = () => openTopic(null);
$("#topic-edit").onclick = async () => {
    const id = state.id;
    try {
        const topic = await api(`/api/topics/${id}`);
        if (state.id === id) openTopic(topic);
    } catch (error) {
        report(error);
    }
};
$("#topic-form").onsubmit = saveTopic;
$("#topic-delete").onclick = async () => {
    if (!window.confirm("删除这个话题及其追踪关系？已有作品采样会保留。")) return;
    try {
        await api(`/api/topics/${state.editing}`, "DELETE");
        $("#topic-dialog").close();
        state.id = null;
        state.bucket = null;
        state.revision++;
        await refreshOverview(true);
    } catch (error) { report(error); }
};
$("#sample-all").onclick = () => sample(true).catch(report);
$("#sample-topic").onclick = () => sample(false).catch(report);
$("#agent-summary-open").onclick = async () => {
    const query = new URLSearchParams({topic_id: state.id, range: state.range});
    const dialog = $("#agent-summary-dialog");
    const preview = $("#agent-summary-text");
    const copy = $("#agent-summary-copy");
    preview.textContent = "正在读取摘要…";
    copy.disabled = true;
    dialog.showModal();
    try {
        const result = await api(`/api/agent/summary?${query}`);
        preview.textContent = result.markdown;
        copy.disabled = false;
    } catch (error) {
        preview.textContent = error.message;
    }
};
$("#agent-summary-copy").onclick = async () => {
    try {
        await navigator.clipboard.writeText($("#agent-summary-text").textContent);
        toast("已复制摘要");
    } catch {
        toast("请选中预览文本后手动复制");
    }
};
$("#agent-provider").onchange = renderAnalysis;
$("#agent-config-open").onclick = () => openAgentConfig().catch(report);
$("#agent-config-form").onsubmit = saveAgentConfig;
$("#analysis-run").onclick = startAnalysis;
$("#analysis-copy-prompt").onclick = () => copyAnalysisPrompt().catch(report);
$("#cluster-gpu").onchange = () => { state.clusterGpuOverride = true; };
$("#cluster-run").onclick = () => runClustering().catch(report);
$("#cluster-sort").onchange = (event) => {
    state.clusterSort = event.target.value;
    state.clusterLimit = 20;
    loadClusters().catch(report);
};
$("#cluster-drive").onchange = (event) => {
    state.clusterDrive = event.target.value;
    state.clusterLimit = 20;
    loadClusters().catch(report);
};
$("#pin-form").onsubmit = async (event) => {
    event.preventDefault();
    const input = $("#pin-url");
    try {
        await api(`/api/topics/${state.id}/pin-work`, "POST", {url: input.value});
        input.value = "";
        state.bucket = null;
        toast("已加入钉选池，下轮采样时回访");
        await refreshOverview(true);
    } catch (error) { report(error); }
};
$("#ranges").addEventListener("click", (event) => {
    if (!event.target.dataset.range) return;
    if (state.range === event.target.dataset.range) return;
    state.range = event.target.dataset.range;
    state.metricsError = false;
    state.clusters = null;
    state.clusterError = false;
    renderDiagnostics();
    renderClusters();
    rangeButtons();
    drill(null);
    loadCurves().catch(report);
    loadClusters().catch(report);
    loadMetrics().catch(report);
});
$("#granularity").onchange = () => { drill(null); loadCurves().catch(report); };
$("#metric").onchange = () => { if (state.bucket !== null) drill(null); loadCurves().catch(report); };
$("#clear-drill").onclick = () => drill(null);
$("#work-platform").onchange = $("#work-sort").onchange = () => loadWorks().catch(report);
$("#work-metric").onchange = renderWork;
$("#runs-open").onclick = () => {
    $("#runs-dialog").showModal();
    Promise.all([loadRuns(), loadMaintenanceStatus()]).catch(report);
};
$("#maintenance-run").onclick = async () => {
    const control = $("#maintenance-run");
    const status = $("#maintenance-status");
    maintaining = control.disabled = true;
    status.hidden = false;
    status.textContent = "正在维护 SQLite…";
    try {
        await api("/api/maintenance", "POST");
        await loadRuns();
    } catch (error) { report(error); }
    finally {
        maintaining = control.disabled = false;
        loadMaintenanceStatus().catch(report);
    }
};
function externalTitle(item) {
    const node = el(item.url ? "a" : "span", item.title);
    if (item.url) {
        node.href = item.url;
        node.target = "_blank";
        node.rel = "noopener noreferrer";
    }
    return node;
}

function durationText(seconds) {
    if (seconds == null) return "样本不足";
    if (seconds < 60) return Math.round(seconds) + " 秒";
    const minutes = Math.round(seconds / 60);
    if (minutes < 60) return minutes + " 分钟";
    const remainder = minutes % 60;
    return Math.floor(minutes / 60) + " 小时" + (remainder ? " " + remainder + " 分" : "");
}

function cycleText(seconds) {
    return seconds === 3600 ? "每小时" : "每 " + durationText(seconds);
}

function stampLabel(board) {
    if (board === "热搜榜（60s 镜像）") return "镜像读取";
    if (board === "实时热点榜") return "来源更新";
    if (board === "公开热榜") return "归档快照";
    return "最近快照";
}

function observedGap(board) {
    return board.median_snapshot_seconds == null ? "样本不足" : "约 " + durationText(board.median_snapshot_seconds);
}

function isPopular(board) {
    return board?.platform === "B站" && board.board === "热门榜";
}

function boardName(board) {
    if (isPopular(board)) return "B站 · 综合热门";
    if (board.platform === "B站" && board.board === "综合排行榜") return "B站 · 全站排行榜";
    return board.platform + " · " + board.board;
}

function positionText(board, value) {
    return "第 " + value + (isPopular(board) ? " 条" : " 名");
}

let historyRequest = 0;
async function showBiliHistory() {
    const request = ++historyRequest;
    const box = $("#bili-history");
    box.textContent = "读取采样记录中…";
    try {
        const data = await api("/api/topics/" + state.id + "/curves?range=24h&granularity=raw&metric=board_rank&platforms=B站");
        if (request !== historyRequest) return;
        const labels = ["综合排行榜", "热门榜"];
        const snapshots = new Map();
        for (const board of data.board_series) {
            if (!labels.includes(board.board)) continue;
            for (const point of board.points) {
                if (!snapshots.has(point.ts)) snapshots.set(point.ts, new Map());
                snapshots.get(point.ts).set(board.board, {board, point});
            }
        }
        const table = el("table");
        const header = table.createTHead().insertRow();
        for (const name of ["采样时间", "全站排行榜 · 名次", "综合热门 · 列表位置"]) header.append(el("th", name));
        const body = table.createTBody();
        for (const [ts, pair] of [...snapshots].sort(([a],[b]) => b - a)) {
            const row = body.insertRow();
            row.append(el("th", date(ts)));
            for (const label of labels) {
                const match = pair.get(label);
                const cell = row.insertCell();
                if (match?.point.value) {
                    cell.append(el("strong", positionText(match.board, match.point.value)),
                        el("span", match.point.titles.join(" / ")));
                } else cell.textContent = match ? "未见相关视频" : "未采到列表";
            }
        }
        if (snapshots.size) box.replaceChildren(table);
        else box.textContent = "近 24 小时还没有 B站视频快照。";
    } catch (error) {
        if (request === historyRequest) box.textContent = error.message;
    }
}
$("#bili-comparison").ontoggle = event => {
    if (event.target.open) showBiliHistory();
};

function boardOrder(a, b) {
    return Number(b.platform === "B站" && b.board === "综合排行榜")
        - Number(a.platform === "B站" && a.board === "综合排行榜");
}

function workRank(board, current) {
    const leader = current ? board.current_leader : board.peak_leader;
    const cell = el("div", null, "work-rank");
    const dateTime = leader?.ts || (current ? board.latest_ts : null);
    const label = isPopular(board) ? (current ? "当前列表位置" : "24 小时最靠前位置")
        : (current ? "当前排名" : "24 小时最高排名");
    cell.append(el("small", label + (dateTime ? " · " + date(dateTime) : "")));
    if (leader) {
        const text = externalTitle(leader);
        text.title = leader.title;
        cell.append(el("strong", positionText(board, leader.rank)), text);
    } else {
        cell.append(el("span", current && board.stale ? "快照已过期" : "未见相关内容", "muted"));
    }
    return cell;
}

$("#refresh-ranks").onclick = async () => {
    const node = $("#refresh-ranks");
    node.disabled = true;
    node.textContent = "检查榜单中…";
    try {
        const data = await api("/api/sections?refresh=true&examples=1");
        await refreshOverview();
        if ($("#metric").value === "board_rank" && selected()) await loadCurves();
        toast("最近检查 " + date(data.checked_at) + "，" + durationText(data.refresh_policy?.foreground_seconds ?? 300) + "内复用榜单快照。");
    } catch (error) { report(error); }
    finally { node.disabled = false; node.textContent = "刷新榜单"; }
};

let lastBoardKey = "";
function renderBoardReport(topic, report) {
    const {id, status, interval_minutes, last_sampled_at} = topic;
    const scheduler = state.overview.scheduler;
    const sampling = scheduler.active_tasks.some(task => task.topic_id === id);
    const due = last_sampled_at + interval_minutes * 60;
    const plan = status !== "active" ? "话题已" + topicStates[status] : sampling ? "采样中" :
        !scheduler.running ? "面板调度暂停" : due > state.overview.generated_at ? "预计 " + date(due) : "等待调度";
    $("#topic-boards-heading").textContent = topic.name + " · 作品排名与热搜词";
    $("#bili-position-note").hidden = !topic.platforms.includes("B站");
    const key = JSON.stringify([id, interval_minutes, plan, report?.boards, report?.unobserved_platforms]);
    if (key === lastBoardKey) return;
    lastBoardKey = key;
    if ($("#bili-comparison").open && !$("#bili-position-note").hidden) showBiliHistory();
    const container = $("#topic-boards");
    container.replaceChildren();
    if (!report) {
        $("#board-coverage").textContent = "请重启服务以读取榜单数据。";
        return;
    }
    for (const board of [...report.boards].sort(boardOrder)) {
        const card = el("article", null, "board-card");
        const heading = el("h3", boardName(board));
        heading.prepend(swatch(board.platform));
        const cadence = el("div", null, "topic-cadence");
        cadence.append(heading, el("small", "话题" + cycleText(interval_minutes * 60) + "采样 · " + plan));
        card.append(cadence, workRank(board, true), workRank(board, false));
        const details = el("details");
        const list = el("div", null, "board-hits");
        function appendItems(items) {
            for (const item of items) {
                const line = el("div");
                const latest = item.latest_rank ? "最近" + positionText(board, item.latest_rank) : "最近未见";
                line.append(externalTitle(item),
                    el("p", (isPopular(board) ? "最靠前" : "最高") + positionText(board, item.best_rank)
                        + " · " + date(item.best_at) + " · " + latest
                        + (item.first_place_samples && !isPopular(board) ? " · " + item.first_place_samples + " 次采到第一名" : "")));
                list.append(line);
            }
        }
        if (board.items.length) {
            const label = el("summary", "查看 " + board.matched_count + " 条记录");
            label.title = "展开近 24 小时上榜明细";
            details.append(label, list);
            appendItems(board.items);
            if (board.has_more) {
                const more = button("加载更多", async () => {
                    more.disabled = true;
                    try {
                        const query = new URLSearchParams({platform: board.platform, board: board.board, offset: list.children.length});
                        const data = await api("/api/topics/" + id + "/boards?" + query);
                        appendItems(data.boards[0]?.items || []);
                        more.hidden = !data.boards[0]?.has_more;
                    } catch (error) { toast(error.message); }
                    finally { more.disabled = false; }
                }, "button small");
                details.append(more);
            }
        }
        const meta = el("div", null, "board-meta");
        meta.append(el("span", board.snapshot_count + " 份快照 · " + (board.snapshot_count < 2 ? "间隔未知" : "间隔" + observedGap(board))));
        if (!isPopular(board) && board.first_place_count) meta.append(el("b", board.first_place_count + " 条曾排第 1 名"));
        card.append(meta);
        if (board.items.length) card.append(details);
        container.append(card);
    }
    $("#board-coverage").textContent = (report.unobserved_platforms.length ? report.unobserved_platforms.join("、") + " 暂无快照。 " : "")
        + "只展示匹配关键词的内容。当前取最近一次快照，超过 3 小时标为过期。近 24 小时最靠前的作品或热搜词可能与当前不同。";
}

function renderBoardChart(data) {
    const selector = $("#board-source");
    const previous = selector.value;
    const boards = data.board_series.filter(b => state.visible.has(b.platform) && b.matched_count).sort(boardOrder);
    selector.replaceChildren(...boards.map(b => new Option(boardName(b), JSON.stringify([b.platform,b.board]))));
    if ([...selector.options].some(option => option.value === previous)) selector.value = previous;
    selector.onchange = renderTraffic;
    const board = boards[selector.selectedIndex];
    $("#peaks").hidden = true;
    selector.hidden = !board;
    const detail = $("#board-point");
    detail.hidden = !board;
    $("#curve-meta").textContent = isPopular(board) ? "曲线显示综合热门前 40 条中的列表位置，数字越小越靠前。"
        : "仅比较同一榜单内的名次。点击曲线查看该时段达到最佳名次的标题。";
    function inspect(ts) {
        const point = board.points.find(p => p.ts === ts);
        detail.textContent = (data.granularity === "day" ? dayFmt.format(ts * 1000) + " UTC" : date(ts))
            + " · " + positionText(board, point.value) + " · " + point.titles.join(" / ");
    }
    chart($("#traffic-chart"), board ? {[board.platform]: board.points} : {}, {
        rank: true, board, daily: data.granularity === "day", widthSeconds: data.bucket_seconds,
        maxGap: data.bucket_seconds === 1 ? 10800 : data.bucket_seconds,
        range: {"24h":86400,"7d":604800,"30d":2592000}[data.range], end: state.overview.generated_at,
        choose: inspect, keyboardLabel: "作品与热搜词排名，按方向键选择时间，回车查看上榜标题",
    });
    if (board) inspect(board.points.findLast(p => p.value === board.best_rank).ts);
}

function chartRanks(item) {
    return Object.entries(item.ranks || {[item.board]: item.rank})
        .map(([name, rank]) => isPopular({platform: item.platform, board: name}) ?
            "综合热门第 " + rank + " 条" : name + " #" + rank).join(" / ");
}

let semanticMode = false, groupRequest = 0, groupTimer;
let sampleMode = false, sampleRequest = 0;
const sampleSelector = $("#sample-source");
const moreSamples = $("#sample-more");

function boardTiming(partition, policy, stamp) {
    const step = policy?.foreground_seconds ?? 300;
    const interval = partition ? policy?.partition_seconds ?? 3600 : step;
    const checked = policy?.checked_at;
    let next = checked ? checked + step : null;
    if (partition && next && stamp && stamp + interval > next) {
        next += Math.ceil((stamp + interval - next) / step) * step;
    }
    return {period: cycleText(interval), next: next ? hourFmt.format(next * 1000) : "待检查"};
}

function showSampleTiming(selected, policy) {
    const partition = selected.board.startsWith("分区榜·");
    const source = boardData?.sources.find(s => s.platform === selected.platform);
    const timing = boardTiming(partition, policy, source?.partition_ts || selected.latest_ts);
    const current = partition ? selected.latest_ts === source?.partition_ts : source?.board_counts?.[selected.board];
    const change = selected.last_position_change_at ? date(selected.last_position_change_at)
        : selected.snapshot_count < 2 ? "样本不足" : "未观察到变化";
    const facts = [
        ["页面检查周期", timing.period],
        [stampLabel(selected.board), date(selected.latest_ts)],
        ["预计下次检查", current ? timing.next : "随来源可用性"],
        ["快照间隔中位数", observedGap(selected)],
        [isPopular(selected) ? "最近位置变化" : "最近榜位变化", change],
    ];
    const node = $("#sample-timing");
    node.hidden = false;
    node.replaceChildren(...facts.map(([label, value]) => {
        const pair = el("div");
        pair.append(el("dt", label), el("dd", value));
        return pair;
    }));
}

async function loadSamples(reset = true, offset = 0, preserve = false) {
    const request = ++sampleRequest;
    const status = $("#sample-status");
    const list = $("#sample-list");
    const previous = preserve ? sampleSelector.value : "";
    const [platform, board] = reset ? [boardPlatform, ""] : JSON.parse(sampleSelector.value);
    moreSamples.disabled = true;
    if (!offset) {
        $("#sample-timing").hidden = true;
        status.textContent = "正在读取榜单…";
        list.replaceChildren();
        moreSamples.hidden = true;
    }
    try {
        const query = new URLSearchParams({platform, board, offset, limit: 30});
        const data = await api("/api/sections/samples?" + query);
        if (request !== sampleRequest || !sampleMode) return;
        if (reset) {
            sampleSelector.replaceChildren(...data.boards.map(b => new Option(
                boardName(b) + " · " + b.distinct_count + " 条", JSON.stringify([b.platform, b.board]))));
            sampleSelector.disabled = !data.boards.length;
            if (previous && previous !== sampleSelector.value && [...sampleSelector.options].some(o => o.value === previous)) {
                sampleSelector.value = previous;
                return loadSamples(false);
            }
        }
        const selected = data.boards.find(b => b.platform === data.platform && b.board === data.board);
        if (!selected) {
            status.textContent = "近 24 小时暂无该榜单快照";
            return;
        }
        showSampleTiming(selected, data.refresh_policy);
        status.textContent = [selected.snapshot_count + " 份快照", "累计去重 " + selected.distinct_count + " 条",
            "末次 " + selected.latest_count + " 条", ...(selected.stale ? ["快照已过期"] : []),
            "只记录条目或名次变化，单独的热度涨跌不计入换榜"].join(" · ");
        for (const item of data.items) {
            const row = el("div", null, "section-entry");
            const rank = item.latest_rank == null ? "末次未见" : "末次" + positionText(selected, item.latest_rank);
            const heat = item.heat == null ? "" : " · 末次观测热度 " + fmt(item.heat);
            row.append(el("div", rank + " · 最靠前" + positionText(selected, item.best_rank) + " · 最近出现 " + date(item.last_seen) + heat), externalTitle(item));
            list.append(row);
        }
        moreSamples.hidden = !data.has_more;
    } catch (error) {
        if (request === sampleRequest) status.textContent = error.message;
    } finally {
        if (request === sampleRequest) moreSamples.disabled = false;
    }
}
sampleSelector.onchange = () => loadSamples(false);
moreSamples.onclick = () => loadSamples(false, $("#sample-list").children.length);
async function loadBoardGroups() {
    clearTimeout(groupTimer);
    const request = ++groupRequest;
    const status = $("#semantic-status");
    const list = $("#semantic-groups");
    const run = $("#group-boards");
    try {
        const data = await api("/api/sections/clusters?limit=100&platform=" + encodeURIComponent(boardPlatform));
        if (request !== groupRequest || !semanticMode) return;
        list.replaceChildren();
        run.disabled = data.status === "running";
        if (run.disabled) {
            status.textContent = "正在对 " + data.input_count + " 条榜单样本编码与聚类…";
            groupTimer = setTimeout(loadBoardGroups, 2500);
            return;
        }
        if (data.status !== "ready") {
            status.textContent = data.message || (data.status === "outdated" ? "榜单已更新，请重新聚类。" : "尚未运行。首次运行可能需要下载本地向量模型。");
            return;
        }
        status.textContent = [data.model_name, date(data.clustered_at), "输入 " + data.input_count + " 条",
            (boardPlatform || "总榜") + " " + data.cluster_count + " 组", data.ungrouped + " 条未成组", ...(data.truncated ? ["展示前 " + data.clusters.length + " 组"] : [])].join(" · ");
        for (const cluster of data.clusters) {
            const group = el("details", null, "semantic-row");
            const heading = el("summary", cluster.title);
            heading.append(el("span", "占比 " + fmt(cluster.score) + "% · " + cluster.global_platforms.join(" / ")
                + " · 全组 " + cluster.global_count + " 条"));
            group.append(heading);
            for (const item of cluster.items) {
                const line = el("div");
                line.append(swatch(item.platform), item.platform + " " + chartRanks(item) + " · ", externalTitle(item));
                group.append(line);
            }
            list.append(group);
        }
    } catch (error) { if (request === groupRequest) status.textContent = error.message; }
}
$("#board-mode").onclick = event => {
    if (!event.target.dataset.view) return;
    semanticMode = event.target.dataset.view === "semantic";
    sampleMode = event.target.dataset.view === "samples";
    $("#sample-view").hidden = !sampleMode;
    if (sampleMode) loadSamples();
    for (const node of event.currentTarget.children) node.setAttribute("aria-pressed", String(node === event.target));
    $("#board-mode-note").textContent = sampleMode ? "按榜单查看，保留历史入榜条目" :
        semanticMode ? "加入 B 站分区榜，跨榜去重后聚类" : "平台标签优先，缺失时按标题推断";
    $("#category-view").hidden = semanticMode || sampleMode;
    $("#semantic-view").hidden = !semanticMode;
    if (semanticMode) loadBoardGroups();
    else { clearTimeout(groupTimer); if (!sampleMode) renderSectionChart(); }
};
$("#group-boards").onclick = async () => {
    try {
        $("#group-boards").disabled = true;
        await api("/api/sections/clusters", "POST");
        await loadBoardGroups();
    } catch (error) { $("#group-boards").disabled = false; report(error); }
};


let jumpPending = ["#rankings", "#site-ranks"].includes(location.hash);
function focusRankings() {
    jumpPending = false;
    const target = location.hash === "#site-ranks" ? $("#site-ranks") : $("#rankings");
    requestAnimationFrame(() => {
        if (showSections || !selected()) return;
        target.style.scrollMarginTop = ($(".topbar").offsetHeight + 12) + "px";
        target.focus({preventScroll: true});
        target.scrollIntoView({block: "start"});
    });
}

function openRankings(hash = "#rankings") {
    if (showSections) changeView(false);
    history.replaceState(null, "", hash);
    jumpPending = true;
    if (state.overview) renderOverview();
}
$("#rankings-open").onclick = () => openRankings();
$("#site-open").onclick = () => openRankings("#site-ranks");
window.addEventListener("hashchange", () => {
    if (["#rankings", "#site-ranks"].includes(location.hash)) openRankings(location.hash);
    else changeView(location.hash === "#sections");
});

let showSections = false;
let boardPlatform = "", boardRequest = 0, boardData = null;
const boardTabs = $("#section-tabs");
const boardStatus = $("#section-status");
const refreshBoard = $("#sections-refresh");
let sectionTimer;

function planSectionCheck(data) {
    clearTimeout(sectionTimer);
    if (!showSections || document.hidden) return;
    const interval = data?.refresh_policy?.foreground_seconds ?? 300;
    const delay = data?.checked_at ? Math.max(1, data.checked_at + interval - data.generated_at) : interval;
    sectionTimer = setTimeout(() => loadSections(true), delay * 1000);
}

function changeView(open) {
    jumpPending = false;
    showSections = open;
    window.scrollTo(0, 0);
    history.replaceState(null, "", open ? "#sections" : location.pathname);
    $("#sections-open").setAttribute("aria-pressed", String(open));
    $("#section-view").hidden = !open;
    if (state.overview) renderOverview();
    if (open) loadSections(true);
    else {
        clearTimeout(sectionTimer);
        clearTimeout(groupTimer);
        if (selected()) requestAnimationFrame(renderTraffic);
    }
}

let currentSection = "", sectionPeriod = "24h", sectionChart = null, trendRequest = 0;
const hiddenSeries = new Set();

function renderSectionChart() {
    if (!showSections || semanticMode || sampleMode || !sectionChart) return;
    const {series, duration, end, section} = sectionChart;
    const visible = {};
    $("#section-legend").replaceChildren(...Object.entries(series).map(([name, points]) => {
        const last = points.at(-1);
        const fresh = last?.value != null && end - last.ts < 4 * 3600;
        const label = name + (fresh ? " " + fmt(last.value) + "%" : " · 暂无近期值");
        const control = button(label, () => {
            if (hiddenSeries.has(name)) hiddenSeries.delete(name);
            else hiddenSeries.add(name);
            renderSectionChart();
        }, "");
        control.prepend(swatch(name));
        control.setAttribute("aria-pressed", String(!hiddenSeries.has(name)));
        if (!hiddenSeries.has(name)) visible[name] = points;
        return control;
    }));
    const samples = Object.values(visible).flat().filter(p => p.value != null);
    $("#section-hint").textContent = "每小时取最后一份样本。缺采样或分类依据切换时断线。"
        + (samples.some(p => p.inferred) ? "虚线圆点表示该小时含标题推断或未分类条目。" : "")
        + (new Set(samples.map(p => p.ts)).size === 1 ? "目前仅有一个采样时段。" : "");
    chart($("#section-chart"), visible, {widthSeconds: 3600, range: duration, end,
        maxGap: 3600, unit: "%", keyboardLabel: section + "各平台热度占比曲线"});
}

async function loadSectionChart() {
    const request = ++trendRequest;
    sectionChart = null;
    $("#section-legend").replaceChildren();
    $("#section-hint").textContent = "";
    $("#section-trend").textContent = currentSection ? currentSection + " · 热度占比" : "热度曲线";
    $("#section-chart").replaceChildren(el("div", currentSection ? "读取曲线中…" : "暂无分区数据", "chart-empty"));
    if (!currentSection) return;
    try {
        const params = new URLSearchParams({section: currentSection, platform: boardPlatform, range: sectionPeriod});
        const data = await api("/api/sections/curves?" + params);
        if (request !== trendRequest) return;
        sectionChart = data;
        renderSectionChart();
    } catch (error) {
        if (request === trendRequest) $("#section-chart").replaceChildren(el("div", "曲线暂时不可用", "chart-empty"));
    }
}

$("#section-range").onclick = event => {
    if (!event.target.dataset.range) return;
    sectionPeriod = event.target.dataset.range;
    for (const tab of event.currentTarget.children) tab.setAttribute("aria-pressed", String(tab === event.target));
    loadSectionChart();
};


function showSection(section) {
    currentSection = section.section;
    loadSectionChart();
    for (const row of $("#section-list").children) {
        row.setAttribute("aria-pressed", String(row.dataset.section === section.section));
    }
    $("#section-name").textContent = section.section + " · " + section.count + " 条";
    $("#section-items").replaceChildren(...section.items.map(item => {
        const row = el("div", null, "section-entry");
        const meta = el("div");
        meta.append(swatch(item.platform), item.platform + " " + chartRanks(item),
            el("span", [item.category, item.method, item.heat == null ? "" : "热度 " + fmt(item.heat)].filter(Boolean).join(" · ")));
        const title = el(item.url ? "a" : "span", item.title);
        if (item.url) {
            title.href = item.url;
            title.target = "_blank";
            title.rel = "noopener noreferrer";
        }
        row.append(meta, title);
        return row;
    }));
    $("#section-items").scrollTop = 0;
}

function sourceCard(source, policy, partition = false) {
    const stamp = partition ? source.partition_ts : source.ts;
    const timing = boardTiming(partition, policy, stamp);
    const card = el("article", null, "source-card");
    const heading = el("h3", partition ? "B站分区榜" : source.platform);
    heading.prepend(swatch(source.platform));
    const count = partition ? source.partition_count + "/" + source.partition_target + " 榜" :
        source.available ? fmt(source.count) + " 条" : "无有效快照";
    heading.append(el("span", count));
    const cadence = el("div", null, "source-period");
    cadence.append(el("strong", timing.period), el("span", timing.next === "待检查" ? timing.next : "下次约 " + timing.next));
    const labels = partition ? fmt(source.partition_items) + " 条分区样本" :
        Object.keys(source.board_counts || {}).map(name =>
            isPopular({platform: source.platform, board: name}) ? "综合热门" : name).join(" / ") || "等待来源返回";
    const label = partition ? "最近快照" : stampLabel(source.board);
    const stale = !partition && stamp && !source.available;
    card.append(heading, cadence, el("p", labels),
        el("p", stale ? "已过期 · " + date(stamp) : label + " " + date(stamp), stale ? "stale" : ""));
    return card;
}

function renderSections(data) {
    const samePlatform = boardData?.platform === boardPlatform;
    boardData = data;
    if (semanticMode) loadBoardGroups();
    if (sampleMode) loadSamples(true, 0, samePlatform);
    const policy = data.refresh_policy;
    boardStatus.textContent = (boardPlatform || data.platform_count + " 个平台") + " · 综合类样本 " + data.item_count + " 条"
        + (data.checked_at ? " · 上次检查 " + date(data.checked_at) : "");
    const cards = [];
    for (const source of data.sources) {
        if (boardPlatform && source.platform !== boardPlatform) continue;
        cards.push(sourceCard(source, policy));
        if (source.partition_target) cards.push(sourceCard(source, policy, true));
    }
    $("#section-sources").replaceChildren(...cards);
    const background = policy?.background_enabled ? "后台调度" + cycleText(policy.background_seconds) + "检查一次" :
        "面板后台调度暂停";
    $("#section-frequency").textContent = "以上为页面可见时的检查周期。" + background
        + "。平台可能重复返回同一份快照，实际变化见「各榜明细」。";
    const list = $("#section-list");
    list.replaceChildren(...data.sections.map(section => {
        const row = button("", () => showSection(section), "section-rank");
        row.dataset.section = section.section;
        const label = el("span", section.section);
        const meter = el("i");
        meter.style.width = section.score + "%";
        label.append(meter);
        row.append(el("strong", section.rank ?? "—"), label, el("span", section.count + " 条"), el("b", fmt(section.score) + "%"));
        return row;
    }));
    if (data.sections.length) showSection(data.sections.find(row => row.section === currentSection) || data.sections[0]);
    else {
        currentSection = "";
        loadSectionChart();
        list.append(el("p", "暂无有效榜单样本，可稍后刷新或检查平台登录。"));
        $("#section-name").textContent = "上榜内容";
        $("#section-items").replaceChildren();
    }
}

async function loadSections(refresh) {
    clearTimeout(sectionTimer);
    const request = ++boardRequest;
    let received = null;
    for (const tab of boardTabs.children) {
        tab.setAttribute("aria-pressed", String(tab.dataset.platform === boardPlatform));
    }
    refreshBoard.disabled = true;
    if (boardData?.platform !== boardPlatform) {
        currentSection = "";
        loadSectionChart();
        $("#section-list").replaceChildren();
        $("#section-sources").replaceChildren();
        $("#section-name").textContent = "上榜内容";
        $("#section-items").replaceChildren();
    }
    try {
        const path = "/api/sections?platform=" + encodeURIComponent(boardPlatform);
        const cached = await api(path);
        if (request !== boardRequest) return;
        const due = !cached.checked_at || cached.generated_at - cached.checked_at >= (cached.refresh_policy?.foreground_seconds ?? 300);
        if (due || refresh) {
            if (!boardData || boardData.platform !== boardPlatform) renderSections(cached);
            boardStatus.textContent = "正在检查榜单样本…";
            const latest = await api(path + "&refresh=true");
            if (request !== boardRequest) return;
            received = latest;
        } else {
            received = cached;
        }
        renderSections(received);
    } catch (error) {
        if (request === boardRequest) boardStatus.textContent = error.status === 404
            ? "当前服务版本较旧，请重启热点雷达。" : "榜单读取失败，请稍后重试。";
    } finally {
        if (request === boardRequest) {
            refreshBoard.disabled = false;
            planSectionCheck(received);
        }
    }
}

for (const platform of ["", ...names]) {
    const tab = button(platform || "总榜", () => {
        boardPlatform = platform;
        hiddenSeries.clear();
        loadSections(false);
    }, "");
    tab.dataset.platform = platform;
    boardTabs.append(tab);
}
$("#sections-open").onclick = () => changeView(true);
$("#sections-back").onclick = () => changeView(false);
refreshBoard.onclick = () => loadSections(true);
document.addEventListener("visibilitychange", () => {
    clearTimeout(sectionTimer);
    if (showSections && !document.hidden && !refreshBoard.disabled) loadSections(false);
});


let resizeTimer;
window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (showSections) renderSectionChart(); else if (selected()) renderTraffic(); if ($("#work-dialog").open) renderWork(); }, 90);
});
if (location.hash === "#sections") changeView(true);
rangeButtons();
setInterval(schedulerStatus, 1000);
loadProviders();
poll();

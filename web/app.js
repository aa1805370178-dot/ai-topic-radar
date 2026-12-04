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
        card.setAttribute("aria-current", String(item.id === state.id));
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
    $("#empty-topic").hidden = !!topic;
    $("#topic-detail").hidden = !topic;
    if (state.analysisTopicId !== state.id) loadAnalysisTopic(state.id);
    authLights();
    schedulerStatus();
    if (!topic) return;
    $("#topic-name").textContent = topic.name;
    $("#topic-meta").textContent = `${topicStates[topic.status]} · 每 ${fmt(topic.interval_minutes)} 分钟采样 · ${topic.platforms.join(" / ")}`
        + (topic.last_sampled_at ? ` · 上次采样 ${date(topic.last_sampled_at)}` : "");
    const rank = topic.board_best_rank ? `第 ${topic.board_best_rank} 名` : "—";
    const kpis = [
        ["追踪作品", fmt(topic.tracked_works)], ["近 24 小时新增互动", fmt(topic.delta_engagement)],
        ["当前领跑平台", topic.leading_platform || "—"], ["近 24 小时最高榜位", rank],
        ["近 24 小时活跃作者", fmt(topic.active_authors)],
    ];
    $("#kpis").replaceChildren(...kpis.map(([label, value]) => {
        const card = el("div", null, "kpi");
        card.append(el("span", label), el("strong", value));
        return card;
    }));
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
    const doc = await api("/api/overview");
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
    if (changed || force || oldTopic.last_sampled_at !== topic.last_sampled_at) await refreshDetail();
    else if (topic.clustered_at !== oldTopic.clustered_at) await loadClusters();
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
        if (!state.clusterGpuOverride) $("#cluster-gpu").checked = result.gpu_available;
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
        ["内容供给增长", unitValue(metrics.supply_growth_rate, "×"), "近期每小时新增作品数与基线之比。"],
        ["饱和指数", fmt(metrics.supply_saturation_index), "供给增长倍数减去单作品流量增长倍数，正值越大表示竞争越拥挤。"],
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
    const card = el("details", null, "cluster-card");
    const heading = el("summary");
    heading.append(el("strong", cluster.display_title));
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
    const facts = el("span", null, "cluster-facts");
    facts.append(...[
        `Δ互动 ${fmt(scope.delta_engagement)}`, `突增 ${fmt(scope.spike_ratio)}×`, `内聚 ${fmt(cluster.cohesion_score)}`,
        `${scope.unique_authors} 位作者`, `${scope.work_count} 件作品`,
    ].filter(Boolean).map((fact) => el("span", fact)));
    const workList = el("div", null, "cluster-members");
    heading.append(badges, platforms, keywords, facts, metricTiles(scope.metrics));
    if (cluster.series.length > 1) heading.append(sparkline(cluster.series));
    card.append(heading, workList);
    const topicId = state.id;
    const range = state.range;
    const platform = state.clusters.platform;
    let loaded = 0;
    function showWorks(items) {
        for (const work of items) {
            const row = el("div", null, "cluster-member");
            row.append(button(work.title || work.work_id, () => openWork(work).catch(report), "work-name"),
                el("span", `${work.platform} · Δ互动 ${fmt(work.delta_engagement)} · Δ播放 ${fmt(work.delta_views)}`, "muted"),
                el("span", `占簇增量 ${percentShare(work.share_of_cluster_delta)}`, "cluster-badge cluster-work-share"));
            workList.append(row);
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
    card.addEventListener("toggle", () => {
        if (!card.open || loaded) return;
        showWorks(cluster.top_works);
        loaded = cluster.top_works.length;
        if (loaded < scope.work_count) workList.append(loadMore);
    });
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
        status.textContent = (data.model_name ? `模型 ${data.model_name} · ` : "")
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
            cards.querySelectorAll("summary")[state.clusterLimit - 20]?.focus();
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
    const options = [["", "总榜"], ["cross_platform", "跨平台共振"], ...configured.map((name) => [name, name])];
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
        tick.textContent = rank ? Math.round(value) : fmt(value);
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
        let previous = null, path = "";
        const step = widthSeconds >= 3600 ? widthSeconds * 3 : Infinity;
        for (const point of series[key]) {
            if (point.value == null || !Number.isFinite(point.value)) {
                previous = null;
                continue;
            }
            path += `${previous === null || point.ts - previous > step ? "M" : "L"}${x(point.ts).toFixed(2)} ${y(point.value).toFixed(2)} `;
            previous = point.ts;
        }
        graphic.append(svgElement("path", {d: path, stroke: color, "stroke-width": 2.1, fill: "none", "stroke-linejoin": "round", "stroke-linecap": "round"}));
        const stride = Math.max(1, Math.ceil(points.length / 100));
        for (const [index, point] of points.entries()) {
            if (index % stride !== 0) continue;
            graphic.append(svgElement("circle", {cx: x(point.ts), cy: y(point.value), r: points.length > 100 ? 1.8 : 2.6, fill: color}));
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
            line.append(name, el("strong", rank && value ? `第 ${value} 名` : fmt(value)));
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
    const fields = new FormData(event.currentTarget);
    const body = Object.fromEntries(fields);
    for (const key of ["keywords", "exclude"]) body[key] = body[key].split(/[,，、；;\n]+/).map((part) => part.trim()).filter(Boolean);
    for (const key of ["interval_minutes", "discover_every_n"]) body[key] = Number(body[key]);
    body.platforms = fields.getAll("platforms");
    try {
        if (body.platforms.length === 0 || body.keywords.length === 0) throw new Error("请填写关键词并选择至少一个平台");
        const id = state.editing;
        const topic = await api(id ? `/api/topics/${id}` : "/api/topics", id ? "PATCH" : "POST", body);
        $("#topic-dialog").close();
        state.id = topic.id;
        state.bucket = null;
        state.revision++;
        await refreshOverview(true);
    } catch (error) {
        $("#topic-error").textContent = error.message;
        $("#topic-error").hidden = false;
    }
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
        date(credential.updated_at) === "—" ? null : date(credential.updated_at), credential.verified_message]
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
const analysisRanges = {"24h": "24 小时", "7d": "7 天", "30d": "30 天", all: "全部历史"};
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
    const previous = state.analyses.find((item) => item.id === record.id);
    if (previous && previous.status !== "running" && record.status === "running") return;
    state.analyses = [record, ...state.analyses.filter((item) => item.id !== record.id)]
        .sort((a, b) => b.created_at - a.created_at || b.id - a.id).slice(0, 10);
    if (record.id === state.selectedAnalysisId) state.analysisRecord = record;
    renderAnalysis();
}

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
$("#topic-edit").onclick = () => openTopic(selected());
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
$("#metric").onchange = () => { loadCurves().catch(report); if (state.bucket !== null) loadWorks().catch(report); };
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
let resizeTimer;
window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => { if (selected()) renderTraffic(); if ($("#work-dialog").open) renderWork(); }, 90);
});
rangeButtons();
setInterval(schedulerStatus, 1000);
loadProviders();
poll();

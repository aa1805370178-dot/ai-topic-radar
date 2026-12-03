"""Align cumulative observations and their counter increments to common time buckets."""
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import groupby
from urllib.parse import quote

from boards import is_ai

from . import METRICS, engagement
from .db import DAY, HOUR, now_ts, safe_url

MAX_GAP = 2 * DAY
WIDTHS = {"raw": 1, "hour": HOUR, "day": DAY}
RANGES = {"24h": DAY, "7d": 7 * DAY, "30d": 30 * DAY, "all": 0}
METRIC_OPTIONS = ("normalized_index", "delta_engagement", "total_engagement",
                  "delta_comments", "delta_views", "delta_likes", "board_rank")
COUNTERS = (*METRICS, "engagement")
COVERAGE = {f"{kind}_{name}": 1 << position for position, (kind, name) in
            enumerate((kind, name) for kind in ("total", "delta") for name in COUNTERS)}
STORED = ("tracked_works", "new_works", "active_authors", "top_author_share",
          "total_views", "total_likes", "total_comments", "total_shares", "total_collects", "total_engagement",
          "delta_views", "delta_likes", "delta_comments", "delta_shares", "delta_collects", "delta_engagement",
          "board_best_rank", "board_max_heat", "normalized_index", "coverage")
# Hourly topic activity scale, per-view weight, and board heat half-score.
BASELINES = {"B站": (150, .025, 100_000), "微博": (100, .005, 1_000_000),
             "抖音": (400, .005, 1_000_000), "小红书": (20, .005, 100_000)}
INDEX_HALF_SCORE = 1.5


def matches(text, topic):
    return is_ai(text, topic["keywords"]) and not is_ai(text, topic["exclude"])


def bucket_at(ts, width):
    return ts // width * width


def topic_max_gap(topic):
    return max(MAX_GAP, 2*60*topic["interval_minutes"])


def counter_deltas(points, max_gap=MAX_GAP):
    """Yield individual counter intervals, bridging missing fields and resetting after rollback."""
    previous = {}
    for point in sorted(points, key=lambda row: row["ts"]):
        ts = point["ts"]
        for key in METRICS:
            value = point[key]
            if value is None:
                continue
            if key in previous:
                start, old = previous[key]
                if 0 < ts-start <= max_gap:
                    yield key, start, ts, max(0, value-old)
            previous[key] = ts, value


def bucket_deltas(points, width, lower=0, upper=2**63-1, max_gap=MAX_GAP):
    growth = defaultdict(Counter)
    for key, start, end, delta in counter_deltas(points, max_gap):
        if not delta:
            continue
        if width == 1:
            if lower <= end < upper:
                growth[end][key] += delta
            continue
        for bucket in range(max(lower, bucket_at(start, width)), min(end, upper), width):
            seconds = min(bucket+width, end)-max(bucket, start)
            growth[bucket][key] += delta * seconds / (end-start)
    for values in growth.values():
        values["engagement"] = engagement(values) or 0.0
    return growth


def normalized_index(platform, row, width=HOUR):
    scale, views_weight, heat_scale = BASELINES[platform]
    hourly_activity = (row["delta_engagement"] + views_weight * row["delta_views"]) / max(1, width / HOUR)
    score = math.log1p(hourly_activity / scale)
    rank = row["board_best_rank"]
    if rank:
        score += 0.8 / math.sqrt(rank)
    heat = row["board_max_heat"]
    if heat:
        score += heat / (heat + heat_scale)
    return 100 * score / (score + INDEX_HALF_SCORE)


def empty_bucket(platform, ts):
    return dict.fromkeys(STORED, 0) | {"platform": platform, "bucket_ts": ts, "board_best_rank": None,
                                     "board_max_heat": None}


def work_buckets(conn, topic, platforms, width, lower=0, upper=2**63-1):
    topic_id, max_gap = topic["id"], topic_max_gap(topic)
    slots = ",".join("?" for _ in platforms)
    work_rows = conn.execute(f"""SELECT w.platform,w.work_id,w.author,w.title,w.url,w.published,
        tw.added_at,tw.source,tw.pinned,tw.tracking_tier,tw.last_tracked_at
        FROM topic_works tw JOIN tracked_works w USING(platform,work_id)
        WHERE tw.topic_id=? AND w.platform IN ({slots})""", (topic_id, *platforms))
    works = {(row["platform"], row["work_id"]): dict(row) for row in work_rows}
    points = conn.execute(f"""SELECT m.* FROM topic_works tw JOIN work_metrics m USING(platform,work_id)
        WHERE tw.topic_id=? AND m.platform IN ({slots}) AND m.ts>=? AND m.ts<?
        ORDER BY m.platform,m.work_id,m.ts""", (topic_id, *platforms, lower-max_gap,
                                                min(upper+max_gap, 2**63-1)))
    seen = set()
    for key, group in groupby(points, key=lambda row: (row["platform"], row["work_id"])):
        work = works.get(key)
        if work is None:
            continue
        seen.add(key)
        history = list(group)
        # Preserve the latest valid observation of each individual counter in the bucket.
        totals = defaultdict(dict)
        for point in history:
            ts = bucket_at(point["ts"], width)
            if lower <= ts < upper:
                totals[ts].update({name: point[name] for name in METRICS if point[name] is not None})
        for value in totals.values():
            value["engagement"] = engagement(value)
        yield work, totals, bucket_deltas(history, width, lower, upper, max_gap)
    for key in works.keys() - seen:
        yield works[key], {}, {}


def calculate_buckets(conn, topic, granularity, lower=0, upper=2**63-1, platforms=None):
    platforms = topic["platforms"] if platforms is None else platforms
    width = WIDTHS[granularity]
    buckets = {}
    authors = defaultdict(Counter)
    for work, totals, growth in work_buckets(conn, topic, platforms, width, lower, upper):
        platform = work["platform"]
        for ts in totals.keys() | growth.keys():
            key = platform, ts
            row = buckets.setdefault(key, empty_bucket(*key))
            row["tracked_works"] += 1
            observed = totals.get(ts, {})
            increments = growth.get(ts, {})
            for counter in COUNTERS:
                total_key, delta_key = f"total_{counter}", f"delta_{counter}"
                row[total_key] = row.get(total_key, 0) + (observed.get(counter) or 0)
                row[delta_key] = row.get(delta_key, 0) + increments.get(counter, 0)
                if observed.get(counter) is not None:
                    row["coverage"] |= COVERAGE[total_key] | COVERAGE[delta_key]
                if counter in increments:
                    row["coverage"] |= COVERAGE[delta_key]
            if work["author"]:
                authors[key][work["author"]] += 1
        if lower <= work["added_at"] < upper and work["source"] == "discovery":
            key = platform, bucket_at(work["added_at"], width)
            buckets.setdefault(key, empty_bucket(*key))["new_works"] += 1

    for platform in platforms:
        boards = conn.execute("""SELECT ts,title,rank,heat FROM board_snapshots WHERE platform=? AND ts>=? AND ts<?
            ORDER BY ts""", (platform, lower, upper))
        for board in boards:
            if matches(board["title"], topic):
                key = platform, bucket_at(board["ts"], width)
                row = buckets.setdefault(key, empty_bucket(*key))
                row["board_best_rank"] = min(row["board_best_rank"] or board["rank"], board["rank"])
                if board["heat"] is not None:
                    row["board_max_heat"] = max(row["board_max_heat"] or 0, board["heat"])
    for key, row in buckets.items():
        counts = authors[key]
        row["active_authors"] = len(counts)
        row["top_author_share"] = max(counts.values()) / sum(counts.values()) if counts else 0
        row["normalized_index"] = normalized_index(key[0], row, width)
    return sorted(buckets.values(), key=lambda row: (row["bucket_ts"], row["platform"]))


def ingest_work_start(conn, topic, work, ts, source):
    current = conn.execute("""SELECT w.author,tw.added_at,tw.source FROM topic_works tw
        JOIN tracked_works w USING(platform,work_id) WHERE tw.topic_id=? AND tw.platform=? AND tw.work_id=?""",
        (topic["id"], work.platform, work.work_id)).fetchone()
    # Linking a known work or changing its author can affect every historical bucket.
    lower = 0
    if current is not None and (not work.author or work.author == current["author"]):
        # A new point can change increments spread from an earlier observation.
        lower = max(0, ts - topic_max_gap(topic))
    previous_ts = conn.execute("""SELECT MIN(ts) FROM work_metrics
        WHERE platform=? AND work_id=? AND ts>=? AND ts<?""", (work.platform, work.work_id, lower, ts)).fetchone()[0]
    start = ts if previous_ts is None else previous_ts
    if current is not None and current["source"] != source and "discovery" in (current["source"], source):
        start = min(start, current["added_at"])
    return start


def aggregate_topic(conn, topic, since=0):
    columns = ",".join(STORED)
    values = ",".join("?" for _ in range(len(STORED)+4))
    count = 0
    for granularity in ("hour", "day"):
        lower = bucket_at(since, WIDTHS[granularity])
        rows = calculate_buckets(conn, topic, granularity, lower)
        conn.execute("""DELETE FROM topic_timeseries WHERE topic_id=? AND granularity=? AND bucket_ts>=?""",
                     (topic["id"], granularity, lower))
        conn.executemany(f"""INSERT INTO topic_timeseries(topic_id,platform,bucket_ts,granularity,{columns})
                         VALUES ({values})""", [(topic["id"], row["platform"], row["bucket_ts"], granularity,
                                                *(row[key] for key in STORED)) for row in rows])
        count += len(rows)
    return count


def range_start(period, width, now):
    return bucket_at(max(0, now-RANGES[period]), width) if RANGES[period] else 0


def detect_peaks(series):
    peaks = []
    for platform, points in series.items():
        values = [point["value"] for point in points]
        for index, point in enumerate(points):
            value = values[index]
            before = values[index-1] if index else None
            after = values[index+1] if index+1 < len(points) else None
            if value is not None and value > 0 and (before is None or value > before) and (after is None or value >= after):
                peaks.append({"platform": platform, **point})
    return sorted(peaks, key=lambda item: (item["value"], item["ts"]), reverse=True)[:12]


def curves(conn, topic, period, granularity, metric, platforms, now=None):
    now = now_ts() if now is None else now
    width = WIDTHS[granularity]
    lower = range_start(period, width, now)
    if granularity != "raw":
        rows = conn.execute("""SELECT * FROM topic_timeseries WHERE topic_id=? AND granularity=? AND bucket_ts>=?
            ORDER BY bucket_ts""", (topic["id"], granularity, lower))
    else:
        rows = calculate_buckets(conn, topic, granularity, lower, platforms=platforms)
    series = {platform: [] for platform in platforms}
    field = "board_best_rank" if metric == "board_rank" else metric
    for row in rows:
        if row["platform"] in series:
            bit = COVERAGE.get(field)
            value = row[field] if bit is None or row["coverage"] & bit else None
            series[row["platform"]].append({"ts": row["bucket_ts"], "value": value})
    peak_series = series if metric != "board_rank" else {
        p: [{"ts": point["ts"], "value": 1/point["value"] if point["value"] else None} for point in points]
        for p, points in series.items()
    }
    peaks = detect_peaks(peak_series)
    if metric == "board_rank":
        for peak in peaks:
            peak["value"] = round(1/peak["value"])
    return {"range": period, "granularity": granularity, "bucket_seconds": width, "metric": metric,
            "series": series, "peaks": peaks}


def list_works(conn, topic, platforms, granularity, ts, sort, limit, metric="delta_engagement"):
    width = WIDTHS[granularity]
    if ts is not None:
        lower = bucket_at(ts, width)
        rows = []
        for work, totals, growth in work_buckets(conn, topic, platforms, width, lower, lower+width):
            if lower in totals or lower in growth:
                rows.append(work | {"engagement": totals.get(lower, {}).get("engagement"),
                                    "delta_engagement": growth.get(lower, {}).get("engagement", 0),
                                    **{f"delta_{field}": growth.get(lower, {}).get(field, 0) for field in METRICS}})
    else:
        lower = bucket_at(now_ts()-DAY, HOUR)
        changes = {
            (work["platform"], work["work_id"]): sum(value["engagement"] for value in growth.values())
            for work, _, growth in work_buckets(conn, topic, platforms, HOUR, lower)
        }
        rows = [dict(row) | {"delta_engagement": changes[row["platform"], row["work_id"]]}
                for row in conn.execute("""SELECT tw.*,w.author,w.title,w.url,w.published,
                    m.engagement,m.views,m.likes,m.comments,m.shares,m.collects,m.danmaku,m.ts
                    FROM topic_works tw JOIN tracked_works w USING(platform,work_id)
                    LEFT JOIN work_metrics m ON m.platform=w.platform AND m.work_id=w.work_id AND m.ts=(
                        SELECT MAX(ts) FROM work_metrics WHERE platform=w.platform AND work_id=w.work_id)
                    WHERE tw.topic_id=?""", (topic["id"],)) if row["platform"] in platforms]
    def score(row):
        if sort == "delta" and ts is not None and metric == "normalized_index":
            scale, views_weight, _ = BASELINES[row["platform"]]
            return (row["delta_engagement"] + views_weight*row["delta_views"]) / scale
        field = {"delta": "delta_engagement", "total": "engagement", "newest": "added_at"}[sort]
        if sort == "delta" and ts is not None and metric.startswith("delta_"):
            field = metric
        return row[field] or 0

    rows.sort(key=lambda row: (score(row), row["pinned"], row["last_tracked_at"]), reverse=True)
    return rows[:limit]


def topic_summary(conn, topic, now):
    lower = bucket_at(now-DAY, HOUR)
    series = conn.execute("""SELECT * FROM topic_timeseries WHERE topic_id=? AND granularity='hour' AND bucket_ts>=?
                          ORDER BY bucket_ts""",
                          (topic["id"], lower-6*DAY)).fetchall()
    delta = sum(row["delta_engagement"] for row in series if row["bucket_ts"] >= lower)
    prior = sum(row["delta_engagement"] for row in series if lower-DAY <= row["bucket_ts"] < lower)
    index = Counter()
    trend = Counter()
    ranks = []
    for row in series:
        trend[bucket_at(row["bucket_ts"], DAY)] += row["delta_engagement"]
        if row["bucket_ts"] >= lower:
            index[row["platform"]] += row["normalized_index"]
            if row["board_best_rank"]:
                ranks.append(row["board_best_rank"])
    plats = ",".join("?" for _ in topic["platforms"])
    where = f"tw.topic_id=? AND tw.platform IN ({plats})"
    args = (topic["id"], *topic["platforms"])
    tracked = conn.execute(f"SELECT COUNT(*) FROM topic_works tw WHERE {where}", args).fetchone()[0]
    authors = conn.execute(f"""SELECT COUNT(*) FROM (SELECT DISTINCT w.platform,w.author FROM topic_works tw
        JOIN tracked_works w USING(platform,work_id) WHERE {where} AND w.author<>'' AND EXISTS(
            SELECT 1 FROM work_metrics m WHERE (m.platform,m.work_id)=(w.platform,w.work_id) AND m.ts>=?))""",
        (*args, lower)).fetchone()[0]
    return {"tracked_works": tracked, "delta_engagement": round(delta, 2),
            "trend_percent": round((delta/prior-1)*100, 1) if prior else None,
            "leading_platform": index.most_common(1)[0][0] if sum(index.values()) else None,
            "board_best_rank": min(ranks, default=None), "active_authors": authors,
            "trend": [{"ts": ts, "value": round(trend[ts], 2)}
                      for ts in range(bucket_at(now, DAY)-6*DAY, bucket_at(now, DAY)+DAY, DAY)]}


PHASE_LABELS = {"rising": "上升", "peaking": "高峰", "plateau": "平稳", "cooling": "降温", "quiet": "冷清"}
AGENT_DELTAS = ("engagement", "comments", "views", "likes")


def trend_phase(values, latest_bucket, width):
    """Compare the most recent observed buckets and account for a stale peak."""
    if not values or max(values.values()) < 1:
        return "quiet"
    timestamps = sorted(values)
    recent = [values[ts] for ts in timestamps[-3:]]
    peak = max(values.values())
    last = recent[-1]
    if latest_bucket - timestamps[-1] >= 3 * width or last < peak * .65:
        return "cooling"
    if len(recent) == 1:
        return "peaking"
    if max(recent) - min(recent) <= max(1, peak * .12):
        return "plateau"
    if last < recent[-2] * .8:
        return "cooling"
    if len(recent) == 3 and recent[0] < recent[1] < last and last > recent[1] * 1.12:
        return "rising"
    if last >= peak * .9 or recent[-2] >= peak * .9:
        return "peaking"
    return "rising" if last > recent[-2] else "plateau"


def agent_topic_summary(conn, topic, period, limit, now):
    granularity = "day" if period in ("30d", "all") else "hour"
    width = WIDTHS[granularity]
    lower, last = range_start(period, width, now), bucket_at(now, width)
    platforms = topic["platforms"]
    rows_by_platform = {platform: [] for platform in platforms}
    for row in conn.execute("""SELECT * FROM topic_timeseries
        WHERE topic_id=? AND granularity=? AND bucket_ts BETWEEN ? AND ? ORDER BY bucket_ts""",
                           (topic["id"], granularity, lower, last)):
        if row["platform"] in rows_by_platform:
            rows_by_platform[row["platform"]].append(row)
    tracked = Counter()
    authors = defaultdict(Counter)
    top = []
    for work, totals, growth in work_buckets(conn, topic, platforms, width, lower, last + width):
        platform = work["platform"]
        tracked[platform] += 1
        if (totals or growth) and work["author"]:
            authors[platform][work["author"]] += 1
        if limit and growth:
            changes = {f"delta_{key}": round(sum(values.get(key, 0) for values in growth.values()), 2)
                       for key in AGENT_DELTAS}
            if any(changes.values()):
                top.append({key: work[key] for key in ("platform", "work_id", "title", "author")}
                           | changes | {"url": safe_url(work["url"])})
    top.sort(key=lambda work: (work["delta_engagement"], work["delta_views"], work["work_id"]), reverse=True)

    comparison, series, index_sums, combined = {}, {}, {}, {}
    for platform, rows in rows_by_platform.items():
        counts = authors[platform]
        series[platform] = [{"ts": row["bucket_ts"], "value": row["normalized_index"]} for row in rows]
        for point in series[platform]:
            ts, value = point["ts"], point["value"]
            combined[ts] = max(combined.get(ts, 0), value)
        index_sums[platform] = sum(point["value"] for point in series[platform])
        comparison[platform] = {
            **{f"delta_{key}": round(sum(row[f"delta_{key}"] for row in rows), 2)
               if any(row["coverage"] & COVERAGE[f"delta_{key}"] for row in rows) else None
               for key in AGENT_DELTAS},
            "normalized_index": round(index_sums[platform] / len(rows), 3) if rows else None,
            "tracked_works": tracked[platform], "active_authors": len(counts),
            "top_author_share": round(max(counts.values()) / counts.total(), 4) if counts else None,
            "board_best_rank": min((row["board_best_rank"] for row in rows if row["board_best_rank"] is not None),
                                   default=None),
            "board_max_heat": max((row["board_max_heat"] for row in rows if row["board_max_heat"] is not None),
                                  default=None),
        }
    peak = max(((point["value"], point["ts"], platform) for platform, points in series.items()
                for point in points if point["value"] > 0), default=(None, None, None))
    return {"topic_id": topic["id"], "name": topic["name"], "status": topic["status"],
            "trend_phase": trend_phase(combined, last, width),
            "leading_platform": max(index_sums, key=index_sums.get) if any(index_sums.values()) else None,
            "peak_index": peak[0], "peak_timestamp": peak[1], "peak_platform": peak[2],
            "platform_comparison": comparison, "top_works": top[:limit],
            "curves": {"range": period, "granularity": granularity, "bucket_seconds": width,
                       "metric": "normalized_index", "series": series, "peaks": detect_peaks(series)}}


def markdown_text(value):
    return re.sub(r"([\\`*_{}\[\]()<>#!|~&])", r"\\\1", " ".join(value.split()))


def agent_digest(period, topics, warnings):
    labels = {"24h": "近 24 小时", "7d": "近 7 天", "30d": "近 30 天", "all": "全部历史"}
    lines = [f"# AI 热点雷达 · {labels[period]}"]
    if not topics:
        lines.append("\n当前没有追踪话题。")
    for topic in topics:
        lines.append(f"\n## {markdown_text(topic['name'])}")
        lines.append(f"- 阶段：{PHASE_LABELS[topic['trend_phase']]} · 领先平台：{topic['leading_platform'] or '暂无'}")
        if topic["peak_timestamp"] is not None:
            stamp = datetime.fromtimestamp(topic["peak_timestamp"], timezone.utc).strftime("%m-%d %H:%M UTC")
            lines.append(f"- 波峰：{stamp} · {topic['peak_platform']} · 指数 {topic['peak_index']:g}")
        observed = [f"{platform} {row['normalized_index']:g}" for platform, row in topic["platform_comparison"].items()
                    if row["normalized_index"] is not None]
        lines.append("- 平台平均热度：" + (" / ".join(observed) if observed else "所选窗口暂无采样"))
        for work in topic["top_works"]:
            title = markdown_text(work["title"] or work["work_id"])
            if work["url"]:
                url = quote(work["url"], safe=":/%")
                title = f"[{title}]({url})"
            label = (f"互动 +{work['delta_engagement']:g}" if work["delta_engagement"]
                     else f"播放 +{work['delta_views']:g}")
            lines.append(f"- {work['platform']} · {title} · {label}")
    if warnings:
        lines.extend(["\n### 认证覆盖", *(f"- {warning['message']}" for warning in warnings)])
    return "\n".join(lines)

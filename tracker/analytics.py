"""Align cumulative observations and their counter increments to common time buckets."""
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from itertools import chain, groupby
from urllib.parse import quote

from .board_stats import board_report, matches
from .board_sources import eligible

from . import METRICS, engagement
from .creator_metrics import TopicDynamics, creator_metrics_line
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


def bucket_deltas(points, width, lower=0, upper=2**63-1, max_gap=MAX_GAP, *, include_zero=False):
    growth = defaultdict(Counter)
    for key, start, end, delta in counter_deltas(points, max_gap):
        if not delta and not include_zero:
            continue
        if width == 1:
            if lower <= end < upper:
                growth[end][key] += delta
            continue
        for bucket in range(max(lower, bucket_at(start, width)), min(end, upper), width):
            seconds = min(bucket+width, end)-max(bucket, start)
            growth[bucket][key] += delta * seconds / (end-start)
    for values in growth.values():
        engagement_total = engagement(values)
        if engagement_total is not None:
            values["engagement"] = engagement_total
    return growth


def board_signal(rank, heat, scale):
    return (0.8 / math.sqrt(rank) if rank else 0) + (heat / (heat + scale) if heat else 0)


def normalized_index(platform, row, width=HOUR):
    scale, views_weight, heat_scale = BASELINES[platform]
    hourly_activity = (row["delta_engagement"] + views_weight * row["delta_views"]) / (width / HOUR)
    score = math.log1p(hourly_activity / scale)
    if "board_signal" in row.keys():
        score += row["board_signal"]
    else:
        score += board_signal(row["board_best_rank"], row["board_max_heat"], heat_scale)
    return 100 * score / (score + INDEX_HALF_SCORE)


def empty_bucket(platform, ts):
    return dict.fromkeys(STORED, 0) | {"platform": platform, "bucket_ts": ts, "board_best_rank": None,
                                     "board_max_heat": None}


def work_buckets(conn, topic, platforms, width, lower=0, upper=2**63-1, *, observed_through=None,
                 include_creators=False):
    topic_id, max_gap = topic["id"], topic_max_gap(topic)
    slots = ",".join("?" for _ in platforms)
    fields = ",s.author_id,s.follower_count" if include_creators else ""
    metadata = "LEFT JOIN work_semantic_metadata s USING(platform,work_id)" if include_creators else ""
    work_rows = conn.execute(f"""SELECT w.platform,w.work_id,w.author,w.title,w.url,w.published,
        tw.added_at,tw.source,tw.pinned,tw.tracking_tier,tw.last_tracked_at{fields}
        FROM topic_works tw JOIN tracked_works w USING(platform,work_id)
        {metadata}
        WHERE tw.topic_id=? AND w.platform IN ({slots}) ORDER BY w.platform,w.work_id""", (topic_id, *platforms))
    works = {(row["platform"], row["work_id"]): dict(row) for row in work_rows}
    points = conn.execute(f"""SELECT m.* FROM topic_works tw JOIN work_metrics m USING(platform,work_id)
        WHERE tw.topic_id=? AND m.platform IN ({slots}) AND m.ts>=? AND m.ts<?
        ORDER BY m.platform,m.work_id,m.ts""", (topic_id, *platforms, lower-max_gap,
                                                min(upper+max_gap, 2**63-1 if observed_through is None
                                                    else observed_through + 1)))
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
        yield work, totals, bucket_deltas(history, width, lower, upper, max_gap, include_zero=True)
    for key in works:
        if key not in seen:
            yield works[key], {}, {}


def calculate_buckets(conn, topic, granularity, lower=0, upper=2**63-1, platforms=None, *, observed_through=None):
    platforms = topic["platforms"] if platforms is None else platforms
    width = WIDTHS[granularity]
    buckets = {}
    authors = defaultdict(Counter)
    observed_until = upper if observed_through is None else min(upper, observed_through + 1)
    for work, totals, growth in work_buckets(conn, topic, platforms, width, lower, upper,
                                            observed_through=observed_through):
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
                    row["coverage"] |= COVERAGE[total_key]
                if counter in increments:
                    row["coverage"] |= COVERAGE[delta_key]
            if work["author"]:
                authors[key][work["author"]] += 1
        if lower <= work["added_at"] < observed_until and work["source"] == "discovery":
            key = platform, bucket_at(work["added_at"], width)
            buckets.setdefault(key, empty_bucket(*key))["new_works"] += 1

    add_board_signals(conn, topic, platforms, width, lower, observed_until, buckets)
    for key, row in buckets.items():
        counts = authors[key]
        row["active_authors"] = len(counts)
        row["top_author_share"] = max(counts.values()) / sum(counts.values()) if counts else 0
        row["normalized_index"] = normalized_index(key[0], row, max(HOUR, width)) if measurable_index(row) else None
    return sorted(buckets.values(), key=lambda row: (row["bucket_ts"], row["platform"]))


def add_board_signals(conn, topic, platforms, width, lower, observed_until, buckets):
    for platform in platforms:
        boards = conn.execute("""SELECT ts,title,rank,heat,board FROM board_snapshots WHERE platform=? AND ts>=? AND ts<?
            ORDER BY ts""", (platform, lower, observed_until))
        for board in boards:
            if eligible(platform, board["board"]) and matches(board["title"], topic):
                key = platform, bucket_at(board["ts"], width)
                row = buckets.setdefault(key, empty_bucket(*key))
                # Only one observed title at one timestamp can contribute the rank/heat bonus.
                signal = board_signal(board["rank"], board["heat"], BASELINES[platform][2])
                row["board_signal"] = max(row.get("board_signal", 0), signal)
                row["board_best_rank"] = min(row["board_best_rank"] or board["rank"], board["rank"])
                if board["heat"] is not None:
                    row["board_max_heat"] = max(row["board_max_heat"] or 0, board["heat"])


def remove_legacy_positions(conn, topic):
    """Refresh just the derived B站 rank fields in buckets containing old feed snapshots."""
    required = any(c[1] == "normalized_index" and c[3] for c in conn.execute("PRAGMA table_info(topic_timeseries)"))
    for granularity in ("hour", "day"):
        width = WIDTHS[granularity]
        rows = conn.execute("""SELECT * FROM topic_timeseries WHERE topic_id=? AND platform='B站'
            AND granularity=? AND bucket_ts IN (SELECT ts / ? * ? FROM board_snapshots
                WHERE platform='B站' AND board='热门榜')""", (topic["id"], granularity, width, width)).fetchall()
        if not rows:
            continue
        buckets = {}
        stamps = [row["bucket_ts"] for row in rows]
        add_board_signals(conn, topic, ["B站"], width, min(stamps), max(stamps)+width, buckets)
        for old in rows:
            ts = old["bucket_ts"]
            values = buckets.get(("B站", ts), {})
            row = dict(old, board_best_rank=values.get("board_best_rank"), board_max_heat=values.get("board_max_heat"),
                       board_signal=values.get("board_signal", 0))
            score = normalized_index("B站", row, width) if measurable_index(row) else (0.0 if required else None)
            conn.execute("""UPDATE topic_timeseries SET board_best_rank=?,board_max_heat=?,normalized_index=?
                WHERE topic_id=? AND platform='B站' AND granularity=? AND bucket_ts=?""",
                (row["board_best_rank"], row["board_max_heat"], score, topic["id"], granularity, ts))


def measurable_index(row):
    return row["coverage"] & (COVERAGE["delta_engagement"] | COVERAGE["delta_views"]) or has_board_signal(row)


def has_board_signal(row):
    return row["board_best_rank"] is not None or row["board_max_heat"] is not None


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
    index_required = any(column[1] == "normalized_index" and column[3]
                         for column in conn.execute("PRAGMA table_info(topic_timeseries)"))
    count = 0
    for granularity in ("hour", "day"):
        lower = bucket_at(since, WIDTHS[granularity])
        rows = calculate_buckets(conn, topic, granularity, lower)
        if index_required:
            # Older databases store zero for an unmeasured index.
            for row in rows:
                if row["normalized_index"] is None:
                    row["normalized_index"] = 0.0
        conn.execute("""DELETE FROM topic_timeseries WHERE topic_id=? AND granularity=? AND bucket_ts>=?""",
                     (topic["id"], granularity, lower))
        conn.executemany(f"""INSERT INTO topic_timeseries(topic_id,platform,bucket_ts,granularity,{columns})
                         VALUES ({values})""", [(topic["id"], row["platform"], row["bucket_ts"], granularity,
                                                *(row[key] for key in STORED)) for row in rows])
        count += len(rows)
    return count


def range_start(period, width, now):
    return bucket_at(max(0, now-RANGES[period]), width) if RANGES[period] else 0


def work_history(conn, platform, work_id, period=None, now=None):
    work = conn.execute("""SELECT platform,work_id,title,url,author,published FROM tracked_works
        WHERE platform=? AND work_id=?""", (platform, work_id)).fetchone()
    if platform == "B站" and period is not None:
        now = now_ts() if now is None else now
        if not conn.execute("""SELECT 1 FROM work_metrics WHERE platform=? AND work_id=?
                AND ts BETWEEN ? AND ? LIMIT 1 OFFSET 1""", (platform, work_id, range_start(period, HOUR, now), now)).fetchone():
            from .trend_evidence import chart_history
            board = chart_history(conn, work_id, period, now)
            if board and (work is None or len(board["points"]) >= 2):
                return board
    if work is None:
        if conn.execute("SELECT 1 FROM work_metrics WHERE platform=? AND work_id=? LIMIT 1",
                        (platform, work_id)).fetchone() is None:
            raise LookupError("作品不存在")
        metadata = {"platform": platform, "work_id": work_id}
    else:
        metadata = dict(work)
    if period is None:
        points = conn.execute("""SELECT ts,views,likes,comments,shares,collects,danmaku,engagement,raw_source
            FROM work_metrics WHERE platform=? AND work_id=? ORDER BY ts""", (platform, work_id))
        return {"work": metadata, "points": list(map(dict, points))}

    now = now_ts() if now is None else now
    lower = range_start(period, HOUR, now)
    max_gap = max(MAX_GAP, conn.execute("""SELECT COALESCE(MAX(t.interval_minutes),0) * 120
        FROM topics t JOIN topic_works tw ON tw.topic_id=t.id WHERE tw.platform=? AND tw.work_id=?""",
        (platform, work_id)).fetchone()[0])
    points = list(map(dict, conn.execute("""SELECT ts,views,likes,comments,shares,collects,danmaku,engagement
        FROM work_metrics WHERE platform=? AND work_id=? AND ts BETWEEN ? AND ? ORDER BY ts""",
        (platform, work_id, max(0, lower - max_gap), now))))
    raw_deltas = bucket_deltas(points, 1, lower, now + 1, max_gap, include_zero=True)
    hourly_deltas = bucket_deltas(points, HOUR, lower, now + 1, max_gap, include_zero=True)
    if "url" in metadata:
        metadata["url"] = safe_url(metadata["url"])
    return {"work": metadata, "source": "tracked", "range": period, "bucket_seconds": HOUR,
            "points": [point | {"deltas": dict(raw_deltas.get(point["ts"], {}))}
                       for point in points if point["ts"] >= lower],
            "hourly_deltas": [{"ts": ts, **{f"delta_{key}": value for key, value in values.items()}}
                              for ts, values in sorted(hourly_deltas.items())]}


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
    if metric == "board_rank":
        start = max(0, now - RANGES[period]) if RANGES[period] else 0
        report = board_report(conn, topic, start, now, platforms=platforms, limit=0, width=width)
        series = {name: [] for name in platforms}
        peaks = []
        for board in report["boards"]:
            name = board["platform"]
            points = [{"ts": p["ts"], "value": p["value"]} for p in board["points"] if p["value"] is not None]
            # Legacy clients only receive an unambiguous platform series.
            if not board["rank_eligible"]:
                continue
            if sum(b["platform"] == name and b["matched_count"] > 0 and b["rank_eligible"]
                   for b in report["boards"]) == 1 and points:
                series[name] = points
            for point in board["points"]:
                if point["value"] is not None and point["value"] == board["best_rank"]:
                    peaks.append(dict(point, platform=name, board=board["board"]))
        return {"range": period, "granularity": granularity, "bucket_seconds": width, "metric": metric,
                "series": series, "peaks": peaks, "board_series": report["boards"],
                "method": "按 board_series 中的平台和榜名分别读取。多榜命中时平台汇总曲线留空。每点为该时段命中词条的最佳名次。"}
    current = bucket_at(now, width)
    elapsed = now - current
    if granularity != "raw":
        complete = conn.execute("""SELECT * FROM topic_timeseries WHERE topic_id=? AND granularity=?
            AND bucket_ts>=? AND bucket_ts<? ORDER BY bucket_ts""", (topic["id"], granularity, lower, current))
        # Aggregates can include a later sample. Only use observations available at now for the open bucket.
        pending = calculate_buckets(conn, topic, granularity, current, current + width, platforms,
                                    observed_through=now)
        rows = chain(complete, pending)
    else:
        rows = calculate_buckets(conn, topic, granularity, lower, now + 1, platforms, observed_through=now)
    series = {platform: [] for platform in platforms}
    field = metric
    delta_metric = field.startswith("delta_")
    bit = COVERAGE.get(field)
    for row in rows:
        platform, ts = row["platform"], row["bucket_ts"]
        if platform not in series:
            continue
        value = row[field] if bit is None or row["coverage"] & bit else None
        if field == "normalized_index" and not measurable_index(row):
            value = None
        if ts == current and value is not None and (delta_metric or field == "normalized_index"):
            if granularity == "hour" and (elapsed < 600 or not (row["delta_engagement"] or has_board_signal(row))):
                value = None
            elif field == "normalized_index" and granularity != "raw":
                minimum = 600 if granularity == "hour" else HOUR
                if elapsed < minimum and not has_board_signal(row):
                    value = None
                else:
                    value = normalized_index(platform, row, max(minimum, elapsed))
        series[platform].append({"ts": ts, "value": value})
    peaks = detect_peaks(series)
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
            (work["platform"], work["work_id"]): sum(value.get("engagement", 0) for value in growth.values())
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


def topic_metrics(conn, topic, now=None):
    return TopicDynamics(conn, topic, now_ts() if now is None else now).metrics()


def lifecycle_fields(metrics):
    return {"metrics": metrics, **{key: metrics[key] for key in (
        "lifecycle_stage", "lifecycle_label", "lifecycle_reason")}}


def topic_heat(series, platforms, end):
    """Use the same completed hourly indices as the topic curve. Missing values remain unknown."""
    def window(hours):
        start = end - hours * HOUR
        values = {name: [] for name in platforms}
        for row in series:
            if (start <= row["bucket_ts"] < end and row["platform"] in values
                    and row["normalized_index"] is not None and measurable_index(row)):
                values[row["platform"]].append(row["normalized_index"])
        rows = []
        means = []
        for name, points in values.items():
            if points:
                means.append(sum(points) / len(points))
            rows.append({"platform": name, "observed_hours": len(points),
                         "score": round(sum(points), 2) if points else None, "rank": None})
        rows.sort(key=lambda row: (row["score"] is None, -(row["score"] or 0)))
        for i, row in enumerate(rows):
            if row["score"] is not None:
                row["rank"] = rows[i-1]["rank"] if i and row["score"] == rows[i-1]["score"] else i+1
        return {"start": start, "end": end, "hours": hours, "platforms": rows,
                "observed_platforms": len(means),
                "index": round(sum(means) / len(means), 2) if means else None}

    return {"current": window(1), "day": window(24),
            "method": "话题热度按平台分别计算有数据小时的平均指数，再对有效平台等权平均。"
                      "平台按窗口内小时指数之和排名。缺采样不补零，当前取上一个完整小时。"
                      "仅比较该话题在已追踪平台的热度，单条作品的榜位另列。"}


def topic_summary(conn, topic, now, *, include_metrics=True):
    end = bucket_at(now, HOUR)
    lower = end - DAY
    series = conn.execute("""SELECT * FROM topic_timeseries WHERE topic_id=? AND granularity='hour'
                          AND bucket_ts>=? AND bucket_ts<? ORDER BY bucket_ts""",
                          (topic["id"], lower-6*DAY, end)).fetchall()
    delta = sum(row["delta_engagement"] for row in series if row["bucket_ts"] >= lower)
    prior = sum(row["delta_engagement"] for row in series if lower-DAY <= row["bucket_ts"] < lower)
    index = Counter()
    trend = Counter()
    report = board_report(conn, topic, max(0, now-DAY), now)
    hits = [b for b in report["boards"] if b["matched_count"] and b["rank_eligible"]]
    for row in series:
        trend[bucket_at(row["bucket_ts"], DAY)] += row["delta_engagement"]
        if row["bucket_ts"] >= lower:
            index[row["platform"]] += row["normalized_index"] or 0
    plats = ",".join("?" for _ in topic["platforms"])
    where = f"tw.topic_id=? AND tw.platform IN ({plats})"
    args = (topic["id"], *topic["platforms"])
    tracked = conn.execute(f"SELECT COUNT(*) FROM topic_works tw WHERE {where}", args).fetchone()[0]
    authors = conn.execute(f"""SELECT COUNT(*) FROM (SELECT DISTINCT w.platform,w.author FROM topic_works tw
        JOIN tracked_works w USING(platform,work_id) WHERE {where} AND w.author<>'' AND EXISTS(
            SELECT 1 FROM work_metrics m WHERE (m.platform,m.work_id)=(w.platform,w.work_id) AND m.ts>=? AND m.ts<?))""",
        (*args, lower, end)).fetchone()[0]
    summary = {"tracked_works": tracked, "delta_engagement": round(delta, 2), "window_end": end,
               "trend_percent": round((delta/prior-1)*100, 1) if prior else None,
               "leading_platform": index.most_common(1)[0][0] if sum(index.values()) else None,
               "board_best_rank": hits[0]["best_rank"] if len(hits) == 1 and hits[0]["position_kind"] == "rank" else None,
               "topic_heat": topic_heat(series, topic["platforms"], end),
               "board_report": report, "active_authors": authors,
               "trend": [{"ts": ts, "value": round(trend[ts], 2)}
                         for ts in range(bucket_at(now, DAY)-6*DAY, bucket_at(now, DAY)+DAY, DAY)]}
    if include_metrics:
        summary.update(lifecycle_fields(topic_metrics(conn, topic, now)))
    return summary


PHASE_LABELS = {"insufficient": "观测不足", "rising": "上升", "peaking": "高峰", "plateau": "平稳", "cooling": "降温", "quiet": "冷清"}
AGENT_DELTAS = ("engagement", "comments", "views", "likes")
AGENT_DRILL_DOWN = (
    ("radar_agent_summary", "先辨别「群体共振」和「单作驱动」。单条爆款的增量即使领先，也只能证明该作品走红。"),
    ("radar_topic_clusters", "用同一时间窗口对比总榜、跨平台榜和分平台榜，检查作品分布、作者数和平台增量占比。"),
    ("radar_cluster_works", "使用 topic_id 和 cluster_id 下钻作品，核对 share_of_cluster_delta、互动与播放；按需筛选平台和翻页。"),
    ("radar_work_history", "使用 platform 和 work_id 查看单作品的小时增量与累计斜率，核对何时启动、加速或降温。"),
    (None, "最后联网核验官方发布、原帖及带时区的传播时间，标明采样和认证缺口。"),
)


def decision_brief(clusters, comparison):
    rankings = clusters["rankings"]
    metrics = clusters["metrics"]
    saturation = metrics["supply_saturation_index"]
    if saturation is None:
        supply = "可比基线不足"
    elif metrics["lifecycle_stage"] == "saturated":
        supply = "供给提速，单作品流量跟不上"
    else:
        supply = "单作品流量增长跟上供给" if saturation <= 0 else "供给增长快于单作品流量"
    return {
        "layer_1_overview": lifecycle_fields(metrics) | {"supply_status": supply,
            "platform_comparison": comparison, "platform_summary": clusters["platform_summary"]},
        "layer_2_rankings": {"group_resonance_top": rankings["group_resonance"],
                             "single_hit_alerts": rankings["single_hit"]},
        "layer_3_platform_highlights": {name: rows for name, rows in rankings["platforms"].items()
            if (comparison[name]["normalized_index"] or 0) > 0
            or any(row["delta_engagement"] > 0 or row["delta_views"] > 0 for row in rows)},
        "layer_4_drill_down": [{"tool": tool, "instruction": instruction} for tool, instruction in AGENT_DRILL_DOWN],
    }


def decision_brief_markdown(brief):
    overview = brief["layer_1_overview"]
    lines = ["### Layer 1 · 全盘与分平台总览", f"- 算法动力学 · {creator_metrics_line(overview['metrics'])}",
             f"- 生命周期依据 · {overview['lifecycle_reason']} · 供需状态 {overview['supply_status']}"]
    observed = [f"{name} {row['normalized_index']:g}" for name, row in overview["platform_comparison"].items()
                if row["normalized_index"] is not None]
    lines.append("- 平台平均热度 " + (" / ".join(observed) if observed else "所选窗口暂无采样"))

    def cluster_line(row):
        platforms = " / ".join(f"{name} {item['works']}" for name, item in row["platform_breakdown"].items())
        concentration = (f" · Top1 占 {row['top1_work_share']:.1%}，主要增量集中在单作"
                         if (row["top1_work_share"] or 0) >= .70 and row["drive_type"] == "group_resonance" else "")
        spike = f"{row['spike_ratio']:g}×" if row["spike_ratio"] is not None else "基线不足"
        return (f"「{markdown_text(row['display_title'])}」 · cluster_id `{row['cluster_id']}`"
                f" · {row['drive_label']} · 共振热度 {row['resonance_heat_score']:g}"
                f" · {platforms} · {row['unique_authors']} 位作者 · 爆发增速 {spike}"
                f" · {row['lifecycle_label']}{concentration}")

    rankings = brief["layer_2_rankings"]
    lines.extend(["", "### Layer 2 · 综合共振热点与单作驱动提醒", "#### 综合共振热点 Top 5", ""])
    lines.extend([f"- {cluster_line(row)}" for row in rankings["group_resonance_top"]] or ["暂无符合规则的群体共振。"])
    lines.extend(["", "#### 单作驱动提醒 Top 3", ""])
    lines.extend([f"- {cluster_line(row)} · Top1 占 {row['top1_work_share']:.1%} · 勿误判为全网趋势"
                  for row in rankings["single_hit_alerts"]] or ["所选窗口暂无单作驱动。"])
    lines.extend(["", "### Layer 3 · 分平台热点速览", ""])
    for platform, rows in brief["layer_3_platform_highlights"].items():
        lines.extend([f"**{platform}**", "", *(f"- {cluster_line(row)}" for row in rows), ""])
    if not brief["layer_3_platform_highlights"]:
        lines.append("暂无分平台子话题。")
    lines.extend(["", "### Layer 4 · Agent 分析方法论与下钻指南", ""])
    for index, step in enumerate(brief["layer_4_drill_down"], 1):
        tool = f"`{step['tool']}` · " if step["tool"] else ""
        lines.append(f"{index}. {tool}{step['instruction']}")
    return "\n".join(lines)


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
        return "insufficient"
    if max(recent) - min(recent) <= max(1, peak * .12):
        return "plateau"
    if last < recent[-2] * .8:
        return "cooling"
    if len(recent) == 3 and recent[0] < recent[1] < last and last > recent[1] * 1.12:
        return "rising"
    if last >= peak * .9 or recent[-2] >= peak * .9:
        return "peaking"
    return "rising" if last > recent[-2] else "plateau"


def agent_topic_summary(conn, topic, period, limit, now, *, include_clusters=True):
    granularity = "day" if period in ("30d", "all") else "hour"
    width = WIDTHS[granularity]
    lower, last = range_start(period, width, now), bucket_at(now, width)
    if period == "24h":
        from .site_ranks import site_ranks
        last -= HOUR  # Match the dashboard’s 24 completed hourly buckets.
    platforms = topic["platforms"]
    report = board_report(conn, topic, max(0, now-RANGES[period]) if RANGES[period] else 0, now)
    rows_by_platform = {platform: [] for platform in platforms}
    for row in conn.execute("""SELECT * FROM topic_timeseries
        WHERE topic_id=? AND granularity=? AND bucket_ts BETWEEN ? AND ? ORDER BY bucket_ts""",
                           (topic["id"], granularity, lower, last)):
        if row["platform"] in rows_by_platform:
            rows_by_platform[row["platform"]].append(row)
    tracked = Counter()
    authors = defaultdict(Counter)
    top = []
    for work, totals, growth in work_buckets(conn, topic, platforms, width, lower, last + width, observed_through=now):
        platform = work["platform"]
        tracked[platform] += 1
        if (totals or growth) and work["author"]:
            authors[platform][work["author"]] += 1
        if limit and growth:
            changes = {f"delta_{key}": round(sum(values.get(key, 0) for values in growth.values()), 2)
                       if any(key in values for values in growth.values()) else None for key in AGENT_DELTAS}
            if changes["delta_engagement"] or changes["delta_views"]:
                top.append({key: work[key] for key in ("platform", "work_id", "title", "author")}
                           | changes | {"url": safe_url(work["url"])})
    top.sort(key=lambda work: (work["delta_engagement"] or 0, work["delta_views"] or 0, work["work_id"]), reverse=True)

    comparison, series, index_sums, combined = {}, {}, {}, {}
    for platform, rows in rows_by_platform.items():
        counts = authors[platform]
        series[platform] = [{"ts": row["bucket_ts"], "value": row["normalized_index"]} for row in rows]
        for point in series[platform]:
            ts, value = point["ts"], point["value"]
            if value is not None:
                combined[ts] = max(combined.get(ts, 0), value)
        measured = [point["value"] for point in series[platform] if point["value"] is not None]
        index_sums[platform] = sum(measured)
        hits = [b for b in report["boards"] if b["platform"] == platform and b["matched_count"] and b["rank_eligible"]]
        comparison[platform] = {
            "observed_buckets": len(measured), "index_sum": round(index_sums[platform], 3),
            "matched_boards": len(hits), "first_place_count": sum(b["first_place_count"] for b in hits),
            **{f"delta_{key}": round(sum(row[f"delta_{key}"] for row in rows), 2)
               if any(row["coverage"] & COVERAGE[f"delta_{key}"] for row in rows) else None
               for key in AGENT_DELTAS},
            "normalized_index": round(index_sums[platform] / len(measured), 3) if measured else None,
            "tracked_works": tracked[platform], "active_authors": len(counts),
            "top_author_share": round(max(counts.values()) / counts.total(), 4) if counts else None,
            "board_best_rank": hits[0]["best_rank"] if len(hits) == 1 and hits[0]["position_kind"] == "rank" else None,
            "board_max_heat": hits[0]["max_heat"] if len(hits) == 1 else None,
        }
    peak = max(((point["value"], point["ts"], platform) for platform, points in series.items()
                for point in points if (point["value"] or 0) > 0), default=(None, None, None))
    semantic = {}
    if include_clusters:
        from .clustering import cluster_view

        clusters = cluster_view(conn, topic, period, 5, now, include_series=False, include_rankings=True)
        brief = decision_brief(clusters, comparison)
        del clusters["rankings"]
        semantic = lifecycle_fields(clusters["metrics"]) | {"semantic_clusters": clusters, "decision_brief": brief}
    return {"topic_id": topic["id"], "name": topic["name"], "status": topic["status"],
            "bucket_start": lower, "bucket_end": min(now, last + width), "current_bucket_partial": last < now < last + width,
            **({"site_ranks": site_ranks(conn, topic, now), "topic_heat": topic_heat([row for rows in rows_by_platform.values() for row in rows],
                                         platforms, last + width)} if period == "24h" else {}),
            "board_report": report, "index_method": "领先平台按有观测时间桶的指数之和，受采样覆盖影响。24h 取最近 24 个完整小时，其他窗口首桶向下对齐，末桶可能未结束。"
                "指数为相对强度，不能视作平台流量。榜单数据只按同平台同榜比较，各榜明细见 board_report。",
            "trend_phase": trend_phase(combined, last, width),
            "leading_platform": max(index_sums, key=index_sums.get) if any(index_sums.values()) else None,
            "peak_index": peak[0], "peak_timestamp": peak[1], "peak_platform": peak[2],
            "platform_comparison": comparison, **semantic, "top_works": top[:limit],
            "curves": {"range": period, "granularity": granularity, "bucket_seconds": width,
                       "metric": "normalized_index", "series": series, "peaks": detect_peaks(series)}}


def markdown_text(value):
    return re.sub(r"([\\`*_{}\[\]()<>#!|~&])", r"\\\1", " ".join(value.split()))


def agent_digest(period, topics, warnings):
    labels = {"24h": "近 24 小时", "7d": "近 7 天", "30d": "近 30 天", "all": "全部历史"}
    lines = [f"# 热点雷达 · {labels[period]}"]
    if not topics:
        lines.append("\n当前没有追踪话题。")
    for topic in topics:
        lines.append(f"\n## {markdown_text(topic['name'])}")
        lines.append(f"- 阶段：{PHASE_LABELS[topic['trend_phase']]} · 领先平台：{topic['leading_platform'] or '暂无'}")
        estimates = topic.get("site_ranks")
        if estimates:
            for current, day in zip(estimates["current"], estimates["day"]):
                def position(row):
                    def number(estimate):
                        return f"第 {estimate['rank']}/{estimate['candidate_count']}" if estimate["rank"] else "暂无估算"
                    return (f"{number(row)}"
                            f"（命中 {row['matched_count']}/{row['sample_count']}）")
                lines.append(f"- {current['platform']} · 话题样本估算 · 当前{position(current)} · 近24小时{position(day)}"
                             f"（纳入平台最少覆盖 {day['hours']} 小时）")
        for board in topic.get("board_report", {}).get("boards", []):
            if board["matched_count"]:
                feed = board["position_kind"] == "list_position"
                label = "综合热门·历史" if board["board"] == "热门榜" else markdown_text(board["board"])
                position = f"列表最靠前第 {board['best_rank']} 条" if feed else f"最佳第 {board['best_rank']} 名"
                lines.append(f"- {board['platform']} · {label} · 命中 {board['matched_count']} 条"
                             f" · {position}（{board['best_count']} 条达到）"
                             f" · 末次快照命中 {board['latest_count']} 条" + (" · 已过期" if board["stale"] else ""))
        if topic["peak_timestamp"] is not None:
            stamp = datetime.fromtimestamp(topic["peak_timestamp"], timezone.utc).strftime("%m-%d %H:%M UTC")
            lines.append(f"- 波峰：{stamp} · {topic['peak_platform']} · 指数 {topic['peak_index']:g}")
        lines.extend(["", decision_brief_markdown(topic["decision_brief"])])
        semantic = topic.get("semantic_clusters", {})
        if semantic.get("engine"):
            lines.append("\n### 大板块与细分子话题")
            lines.append(f"- 聚类覆盖 {semantic['total_works']} 件作品 · 噪声 {semantic['noise_count']} 件")
            for macro in semantic["macro_groups"][:5]:
                lines.append(f"- 大板块「{markdown_text(macro['macro_label'])}」"
                             f" · {macro['cluster_count']} 个子话题 · {macro['work_count']} 件作品")
        if topic["top_works"]:
            lines.append("\n### 贡献作品")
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

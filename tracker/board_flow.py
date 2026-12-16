"""Same-chart changes first. Tags and frozen clusters provide independent drill-downs."""
from collections import defaultdict
import json

from .board_identity import group_snapshot
from .board_index import BoardIndex, normalize, hit_groups
from .adapters.bilibili import PARTITIONS
from boards import is_ai
from .board_topics import enrich
from .board_sources import NATIONAL, TERM_BOARDS, kind, ranked_video
from .board_stats import link
from .board_tags import cached_tags, TAG_AGE, usable_description
from .db import DAY, HOUR
from .sections import MAX_AGE


def prior(times, end, width):
    tolerance = min(width / 2, HOUR)
    return min((t for t in times if abs(end - t - width) <= tolerance),
               key=lambda t: (abs(end - t - width), -t), default=None)


def read_boards(conn, platform, now, width):
    start = now - max(2 * (width + HOUR) + 2 * MAX_AGE, DAY)
    charts, views, tags = defaultdict(dict), defaultdict(dict), {}
    groups = []
    if platform == "B站":
        for stamp, raw in conn.execute("SELECT ts,items FROM bili_reference WHERE ts BETWEEN ? AND ? ORDER BY ts",
                                       (start, now)):
            data = json.loads(raw)
            videos = data if isinstance(data, list) else data["videos"]
            ranked = [r for v in videos if (r := ranked_video(v))]
            if ranked and isinstance(data, dict) and data.get("semantic", {}).get("ts", now + 1) <= now:
                groups = group_snapshot(stamp, data)
            for v in ranked:
                key = v["id"]
                if v.get("tags"):
                    tags[key] = (v.get("tags_at", stamp), v["tags"])
                value = v.get("metrics", {}).get("views")
                if value is not None:
                    for board in v["sources"]:
                        views[board, key][stamp] = value

    for board, stamp, raw in conn.execute("""SELECT board,ts,items FROM section_samples
            WHERE platform=? AND ts BETWEEN ? AND ? ORDER BY ts""", (platform, start, now)):
        if platform == "B站":
            if board != NATIONAL and not board.startswith("分区榜·"):
                continue
        elif board not in TERM_BOARDS.get(platform, ()):
            continue
        items = {}
        for row in json.loads(raw):
            key = normalize(row["title"])
            if platform == "B站":
                url = row.get("url", "")
                if "/video/" not in url:
                    continue
                key = url.split("/video/")[1].split("?")[0].strip("/")
                if not key:
                    continue
                if row.get("views") is not None:
                    views[board, key][stamp] = row["views"]
                if row.get("tags") and row.get("tags_at", stamp) >= tags.get(key, (0,))[0]:
                    tags[key] = (row.get("tags_at", stamp), row["tags"])
            if key and (key not in items or row["rank"] < items[key]["rank"]):
                items[key] = row
        if items and (platform == "B站" or len(items) >= 10):
            charts[board][stamp] = items
    if platform == "B站":
        tags = {k: pair for k, pair in tags.items() if 0 <= now - pair[0] < TAG_AGE}
        for key, record in cached_tags(conn, now).items():
            if record[0] >= tags.get(key, (0,))[0]:
                tags[key] = record
    boards = [b for b in charts if now - max(charts[b]) <= MAX_AGE]
    if platform != "B站":
        boards.sort(key=lambda b: (kind(platform, b) == "mirror", -max(charts[b]), TERM_BOARDS[platform].index(b)))
        boards = boards[:1]
    return {b: charts[b] for b in sorted(boards, key=lambda b: (b != NATIONAL, b))}, views, tags, groups


def speed(series, stamp, width):
    stamps = [t for t in series if t <= stamp]
    if not stamps or stamp - max(stamps) > min(MAX_AGE, width):
        return {}
    end = max(stamps)
    mid = prior(stamps, end, width)
    if mid is None:
        return {}

    def rate(a, b):
        points = sorted(t for t in stamps if a <= t <= b)
        if any(series[y] < series[x] for x, y in zip(points, points[1:])):
            return None
        return (series[b] - series[a]) * HOUR / (b - a)

    current = rate(mid, end)
    if current is None:
        return {}
    out = {"views_at": end, "views_from": mid, "delta_views": series[end] - series[mid],
           "views_per_hour": round(current, 2)}
    start = prior(stamps, mid, width)
    if start is not None and (before := rate(start, mid)) is not None:
        out.update(prior_views_from=start, prior_views_per_hour=round(before, 2), rate_gain=round(current-before, 2))
    return out


def chart_coverage(charts, rows):
    """Count distinct BVs on their primary chart, not repeated memberships."""
    expected = ["分区榜·" + label for label in PARTITIONS.values()]
    assigned = defaultdict(list)
    for row in rows.values():
        assigned[row["board"]].append(row)
    boards = []
    for name, lane in charts.items():
        batch = lane[max(lane)]
        primary = assigned[name]
        boards.append({"board": name, "as_of": max(lane), "size": len(batch),
                       "full": len(batch) == 100 and {x["rank"] for x in batch.values()} == set(range(1,101)),
                       "unique": len(primary), "tagged": sum(bool(r.get("tags")) for r in primary),
                       "measured": sum("views_per_hour" in r for r in primary),
                       "paired": sum("rate_gain" in r for r in primary)})
    missing = [name for name in expected if name not in charts]
    return {"national": NATIONAL in charts, "partitions": len(expected)-len(missing),
            "expected": len(expected), "missing": missing, "boards": boards,
            "same_time": len({b["as_of"] for b in boards}) == 1,
            "full": sum(b["full"] for b in boards if b["board"] == NATIONAL or b["board"] in expected)}


def descriptions(conn, keys, now):
    """Only read evidence for the current selection. Never use text to expand recall."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    found = {}
    ids = sorted(keys)
    for start in range(0, len(ids), 400):
        batch = ids[start:start+400]
        marks = ",".join("?" for _ in batch)
        if {"tracked_works", "work_semantic_metadata"} <= tables:
            for key, ts, text in conn.execute(f"""SELECT work_id,last_seen,description FROM tracked_works
                    JOIN work_semantic_metadata USING(platform,work_id)
                    WHERE platform='B站' AND work_id IN ({marks}) AND last_seen<=? AND description!=''""",
                    [*batch, now]):
                if usable_description(text):
                    found[key] = ("tracking", ts, text)
        if "bili_board_descriptions" in tables:
            for key, ts, text in conn.execute(f"""SELECT bv,ts,description FROM bili_board_descriptions
                    WHERE bv IN ({marks}) AND ts>? AND ts<=? ORDER BY ts""", [*batch, now-TAG_AGE, now]):
                if usable_description(text):
                    found[key] = ("detail", ts, text)
    return found


def board_flow(conn, platform, now, hours=3, limit=5, keyword="", facet="", *, topic=None):
    width = hours * HOUR
    charts, views, tags, groups = read_boards(conn, platform, now, width)
    rows = {}
    for board, lane in charts.items():
        stamp = max(lane)
        before = prior(lane, stamp, width)
        old = lane.get(before, {})
        complete = bool(old) and len(old) == len(lane[stamp]) and all(
            {r["rank"] for r in batch.values()} == set(range(1, len(batch)+1)) for batch in (old, lane[stamp]))
        for key, item in lane[stamp].items():
            if key in rows:
                continue
            previous = old.get(key, {}).get("rank")
            title = item["title"]
            row = rows[key] = {"title": title, "board": board, "rank": item["rank"], "as_of": stamp,
                               "previous_at": before, "prior_rank": previous, "url": link(platform, title, item.get("url", "")),
                               "up": previous - item["rank"] if previous else None,
                               "entered": complete and previous is None}
            if platform == "B站":
                row["work_id"] = key
                row["category"] = item.get("category", "")
                row.update(speed(views[board, key], stamp, width))
                if key in tags and tags[key][1] and 0 <= now - tags[key][0] <= TAG_AGE:
                    row.update(tags=tags[key][1], tags_at=tags[key][0])
    index = BoardIndex({k: v["title"] for k, v in rows.items()}, {k: v.get("tags", ()) for k, v in rows.items()})
    if topic is not None:
        # Compute movement on the complete chart, then filter before taking the top N.
        selected, title_hits, tag_hits, _ = index.select(topic["keywords"], topic["exclude"])
        if not topic["keywords"]:
            selected = set()
    else:
        selected, title_hits, tag_hits, _ = index.select([keyword] if keyword else [], facet=facet)
    extra = {}
    if topic is not None:
        extra["topic_id"] = topic["id"]
    if platform == "B站":
        extra["chart_coverage"] = chart_coverage(charts, rows)
    if platform == "B站" and keyword:
        for key, (source, ts, desc) in descriptions(conn, selected, now).items():
            rows[key].update(description=desc[:1200], description_source=source,
                             description_observed_at=ts, description_hit=is_ai(normalize(desc), [normalize(keyword)]))
    if keyword or topic is not None:
        for key in selected:
            rows[key]["matched_by"] = [src for src, keys in (("title", title_hits), ("tag", tag_hits)) if key in keys]

    def position(row):
        return row["board"] != NATIONAL, row["rank"], row["board"], row["title"]

    def movement(row):
        return -max(0, row.get("rate_gain", 0)), -max(0, row["up"] or 0), position(row)

    def stats(keys):
        measured = [rows[k] for k in sorted(keys) if "views_per_hour" in rows[k]]
        paired = [r["rate_gain"] for r in measured if "rate_gain" in r]
        return {"count": len(keys), "measured": len(measured), "paired": len(paired),
                "views_per_hour": round(sum(r["views_per_hour"] for r in measured), 2) if measured else None,
                "rate_gain": round(sum(paired), 2) if paired else None}

    if keyword and platform == "B站":
        extra["title_matches"] = stats(title_hits)
        extra["hit_groups"] = {
            label: stats(keys) | {"untagged": len(keys - index.tagged),
                                  "described": sum("description" in rows[k] for k in keys),
                                  "description_hits": sum(bool(rows[k].get("description_hit")) for k in keys)}
            for label, keys in hit_groups(title_hits, tag_hits).items()}
        gains = [rows[k]["rate_gain"] for k in selected if "rate_gain" in rows[k]]
        positives = [g for g in gains if g > 0]
        extra["positive_gain"] = round(sum(positives), 2) if gains else None
        extra["negative_gain"] = round(sum(g for g in gains if g < 0), 2) if gains else None
        extra["top_positive_share"] = round(max(positives)/sum(positives), 6) if positives else None

    subs = []
    for group in groups:
        members = selected.intersection(group["members"])
        if len(members) >= 2 and now - group["ts"] <= MAX_AGE:
            subs.append({"group_id": group["group_id"], "name": group["name"], "first_seen": group["first_seen"],
                         "as_of": group["ts"], "members": sorted(members), **stats(members)})
    subs.sort(key=lambda g: (g["rate_gain"] is None, -(g["rate_gain"] or 0), -g["count"], g["group_id"]))
    facets = [{"tag": tag, **stats(keys),
               **({"title_hits": len(keys & title_hits), "tag_only": len(keys - title_hits)} if keyword else {})}
              for tag, keys in index.facets(selected, (keyword, facet))]
    visible = sorted((rows[k] for k in selected), key=position)
    rising = [r for r in visible if (r["up"] or 0) > 0 or r.get("rate_gain", 0) > 0]
    current = visible[:limit]
    rising = sorted(rising, key=movement)[:limit]
    new_entries = [r for r in visible if r["entered"]][:limit]
    if topic is not None:
        for row in current + rising + new_entries:
            if "matched_keywords" not in row:
                key = row["work_id"] if platform == "B站" else normalize(row["title"])
                row["matched_keywords"] = index.matched_keywords(key, topic["keywords"])
    if platform == "B站":
        displayed = {r["work_id"] for r in current + rising + new_entries}
        extra.update(enrich(conn, now, rows, selected, displayed, keyword))
    return {**extra, "platform": platform, "scope": "board_videos" if platform == "B站" else "hot_terms",
            "as_of": max((max(lane) for lane in charts.values()), default=None), "hours": hours,
            "keyword": keyword, "facet": facet, "sample_count": len(rows), "tagged_count": len(index.tagged),
            "tag_only_count": len(tag_hits - title_hits), "matched": stats(selected),
            "rising": rising, "new_entries": new_entries,
            "current": current, "subtopics": subs[:limit], "facets": facets[:limit]}

"""Keyword topic comparison using a common, independently collected reference population."""
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from hashlib import sha256
from typing import NamedTuple

from . import WEIGHTS
from .board_clusters import MIN_SIMILARITY, digest, similarity_links
from .analytics import BASELINES
from .board_index import BoardIndex, hit_groups
from .board_sources import NATIONAL, TERM_BOARDS, kind, ranked_video
from .db import DAY, HOUR
from .sections import MAX_AGE, RULES, legacy_samples
from .topic_methods import cluster_keywords, diverse_examples

# Use individual terms, not the category names or the configured tracking list.
TERMS = {word for rule in RULES.values() for word in rule.split("|") if word.isalnum()}
TERMS.update("三角洲行动 鸣潮 绝区零 明日方舟 我的世界 洛克王国 穿越火线 永劫无间 "
             "第五人格 火影忍者 和平精英 英雄联盟 植物大战僵尸 迷你世界 崩坏 星穹铁道 "
             "小米 苹果 高达 奥特曼 海贼王".split())
WORDS = re.compile("|".join(re.escape(t) for t in sorted(TERMS, key=lambda t: (-len(t), t))
                            if not t.isascii()) + r"|(?<![a-z])[a-z]{2,}(?![a-z])", re.I)
LABEL = re.compile(r"[《【#＃]([^》】#＃\n]{2,18})[》】#＃]")
IGNORE = {"the", "of", "to", "my", "in", "is", "and", "for", "with", "ft", "by", "vs", "up", "no", "一个", "原创", "pv", "top", "ep", "pro", "promax", "独家稿件", "bin", "reaction"}
VERSION = "board-flow-1"
METHOD = ("按平台热榜逐小时计算样本得分，当前取最新有效批次，近24小时按有效小时平均。"
          "B站全站榜和分区榜按 BV 去重，优先回访增量，样本不足时全窗用发布以来均速，推荐位置不计分。"
          "其他平台固定一个热榜来源。标题或完整标签命中追踪词的作品只计一次，排除词优先。"
          "保留命中总分，按重合及相似程度扣减参照话题，跨平台等权。")


def save_reference(conn, now, entries, uploads, redact, draws=(), *, partition_attempt=None):
    """One BV per snapshot, retaining overlapping sources and the actual counter mask."""
    rows = {}
    for item in [*entries, *uploads]:
        if item.platform != "B站" or not item.metrics or not item.metrics.has_data():
            continue
        if not now - 14 * DAY <= item.published <= now or "/video/" not in item.url:
            continue
        key = item.url.split("/video/")[1].split("/")[0].split("?")[0]
        source = getattr(item, "board", "新投稿")
        if source not in (NATIONAL, "新投稿") and not source.startswith("分区榜·"):
            continue
        if key not in rows:
            rows[key] = {"id": key, "title": redact(item.title), "published": item.published,
                         "source": source, "sources": [], "metrics": vars(item.metrics)}
        row = rows[key]
        if source != "新投稿" and getattr(item, "tags", ()):
            row["tags"] = [redact(t) for t in item.tags]
            row["tags_at"] = item.tags_at or now
        creator = getattr(item, "author_id", "") or getattr(item, "author", "")
        if creator and creator != "0":
            row.setdefault("creator", digest("B站/" + creator)[:24])
        if source not in row["sources"]:
            row["sources"].append(source)
        if source == "新投稿":
            row.update(page=item.sample_page, category=item.sample_category)
    conn.execute("DELETE FROM bili_reference WHERE ts < ?", (now - DAY - MAX_AGE,))
    if rows or draws:
        payload = {"videos": list(rows.values()), "draws": draws}
        if partition_attempt:
            payload["partition_attempt"] = partition_attempt
        conn.execute("INSERT OR REPLACE INTO bili_reference VALUES (?,?)",
                     (now, json.dumps(payload, ensure_ascii=False)))


def counters(row):
    # Legacy snapshots have only an aggregate engagement counter. Never compare masks across formats.
    values = row.get("metrics", {k: row.get(k) for k in ("views", "engagement")})
    return {k: v for k, v in values.items() if v is not None}


def video_sample(rows, stamp, previous):
    scale, weight, _ = BASELINES["B站"]
    multipliers = WEIGHTS | {"views": weight, "engagement": 1}
    for item in rows:
        key = item["id"]
        values = counters(item)
        last, old = previous.get(key, (None, {}))
        gap = stamp - last if last is not None else None
        age = max(1, (stamp - item["published"]) / HOUR)
        mean = sum(multipliers[k] * v for k, v in values.items()) / age
        delta = None
        if gap is None:
            state = "first"
        elif not HOUR / 2 <= gap <= MAX_AGE:
            state = "gap"
        elif values.keys() != old.keys():
            state = "fields_changed"
        elif any(v < old[k] for k, v in values.items()):
            state = "rollback"
        else:
            state = "delta"
            rate = sum(multipliers[k] * (v - old[k]) for k, v in values.items()) * HOUR / gap
            delta = math.log1p(rate / scale)
        previous[key] = stamp, values
        yield item | {"signal": math.log1p(mean / scale), "delta_signal": delta, "state": state,
                      "sources": item.get("sources", [item["source"]])}


def term_sample(rows):
    heats = all((item.get("heat") or 0) > 0 for item in rows)
    for item in rows:
        yield {"id": item["title"].casefold(), "title": item["title"], "source": item["board"], "rank": item["rank"],
               "signal": item["heat"] if heats else 1 / math.log2(1 + item["rank"])}


def observations(conn, platforms, now, draws, history):
    """One latest observation per rolling hour, separately for each sampling frame."""
    batches = defaultdict(dict)
    if "B站" in platforms:
        previous = defaultdict(dict)
        for stamp, raw in conn.execute("SELECT ts,items FROM bili_reference WHERE ts>? AND ts<=? ORDER BY ts",
                                       (now - DAY - MAX_AGE, now)):
            data = json.loads(raw)
            rows = data if isinstance(data, list) else data["videos"]
            boards = [r for item in rows if (r := ranked_video(item))]
            national = [r | {"source": NATIONAL, "sources": [NATIONAL]} for r in boards if NATIONAL in r["sources"]]
            uploads = [r | {"source": "新投稿", "sources": ["新投稿"], "tags": []} for r in rows
                       if "新投稿" in r.get("sources", [r["source"]])]
            for frame, items in (("B站", boards), ("全站榜", national), ("新投稿", uploads)):
                # A feed-only or upload-only observation cannot seed a chart delta.
                videos = list(video_sample(items, stamp, previous[frame]))
                if videos and stamp > now - DAY:
                    batches[frame][(now-stamp)//HOUR] = stamp, videos
            if stamp > now - DAY and isinstance(data, dict):
                draws[stamp] = data.get("draws", [])
                if data.get("semantic", {}).get("ts", now + 1) <= now:
                    frozen = data["semantic"]
                    allowed = {digest(v["title"]) for v in boards}
                    history.append(frozen | {"mapping": {k: v for k, v in frozen["mapping"].items()
                                                          if k in allowed and digest(v) in allowed}})

    terms = defaultdict(lambda: defaultdict(dict))

    def add_terms(platform, board, stamp, items):
        hour = (now - stamp) // HOUR
        if platform not in platforms or board not in TERM_BOARDS.get(platform, ()) or not 0 <= hour < 24:
            return
        rows = {r["title"].casefold(): dict(r) for r in items}
        lane = terms[platform][board]
        if len(rows) >= 10 and stamp >= lane.get(hour, (0,))[0]:
            lane[hour] = stamp, list(term_sample(rows.values()))

    for (platform, board), prior in legacy_samples(conn, now).items():
        for stamp, rows in prior.items():
            add_terms(platform, board, stamp, rows)
    for platform, board, stamp, raw in conn.execute("""SELECT platform,board,ts,items FROM section_samples
            WHERE platform!='B站' AND ts>? AND ts<=?
            AND board IN ('公开热榜','热点榜','主榜','实时热点榜','热搜榜（60s 镜像）')
            ORDER BY ts,board""", (now - DAY, now)):
        add_terms(platform, board, stamp, json.loads(raw))
    # A fallback is a new series. Never stitch two scales into a single day.
    for platform, sources in terms.items():
        def priority(label):
            latest = max(t for t, _ in sources[label].values())
            return now-latest > MAX_AGE, kind(platform, label) == "mirror", -latest, TERM_BOARDS[platform].index(label)
        if available := [b for b, lane in sources.items() if lane]:
            batches[platform] = sources[min(available, key=priority)]
    return batches


# Only equivalences. A product, character or subtopic isn't interchangeable with its parent.
ALIASES = {"人工智能": "ai", "通义千问": "千问", "qwen": "千问", "chat gpt": "chatgpt",
           "崩铁": "星穹铁道", "崩坏:星穹铁道": "星穹铁道", "深度求索": "deepseek",
           "bilibili": "b站", "open ai": "openai"}
ENTITIES = re.compile(r"ai娘|千问大小姐|通义千问|千问|智能体|深度求索|(?<![a-z])(?:open\s*ai|chat\s*gpt|"
                      r"qwen|deepseek|gpt|claude|gemini|iphone)(?![a-z])")
BROAD = {"游戏", "音乐", "动画", "电影", "科技", "美食", "生活", "日常", "娱乐", "搞笑", "视频"}


def normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def canonical(text):
    name = normalized(text)
    return ALIASES.get(name, name)


def labels(title):
    text = normalized(title)
    entities = {canonical(m) for m in ENTITIES.findall(text)}
    words = {canonical(word) for word in WORDS.findall(ENTITIES.sub(" ", text))}
    words.update(canonical(label) for label in LABEL.findall(text))
    if not re.search(r"手机|iphone|ios|macbook|发布会|芯片|系统|数码|汽车|公司|雷军|ipad", text):
        words -= {"苹果", "小米"}
    return (entities | words) - IGNORE - {""}


def reference_groups(names, mapping):
    """Disjoint membership is determined without any query or hit flags."""
    semantic, candidates = defaultdict(set), defaultdict(set)
    for key, title in names.items():
        center = mapping.get(digest(title), title)
        semantic[canonical(center)].add(key)
        for label in labels(title):
            candidates[label].add(key)
    assigned = set()
    groups = defaultdict(set)
    for name, members in semantic.items():
        if len(members) >= 2:
            groups[name].update(members)
            assigned.update(members)
    for name in sorted(candidates, key=lambda n: (n in BROAD, -len(candidates[n]), len(n), n)):
        members = candidates[name] - assigned
        if len(members) >= 2:
            groups[name].update(members)
            assigned.update(members)
    for key in names.keys() - assigned:
        if key[0] != "B站":
            groups[canonical(names[key])].add(key)
    return groups


def load_inputs(conn, platforms, now):
    draws, history = {}, []
    batches = observations(conn, platforms, now, draws, history)
    row = conn.execute("SELECT ts,result FROM section_groups WHERE id=1").fetchone()
    if row and now - DAY < row["ts"] <= now:
        current = json.loads(row["result"])
        # Older installations stored the vectors but not the sparse similarity edges.
        if "links" not in current and current.get("model_name"):
            try:
                import numpy as np
                from .clustering import unit_vectors
                vectors = {k: np.frombuffer(v, dtype="<f4") for k, v in conn.execute(
                    "SELECT digest,vector FROM section_vectors WHERE model=?", (current["model_name"],))}
                if vectors:
                    current["links"] = similarity_links(list(vectors), unit_vectors(list(vectors.values())))
            except (ImportError, ValueError):
                pass
        # The live chart is a fallback for legacy batches and previously unseen titles.
        # Among frozen batches the most recent observation of a title takes priority.
        history.insert(0, current)
    semantic = {"mapping": {}, "upload_mapping": {}, "links": {}, "models": []}
    for snapshot in history:
        for key in ("mapping", "upload_mapping"):
            semantic[key].update(snapshot.get(key, {}))
        if "ts" in snapshot:
            for key in snapshot["mapping"].keys() | snapshot.get("upload_mapping", {}).keys():
                semantic["links"].pop(key, None)
        semantic["links"].update(snapshot.get("links", {}))
        if snapshot.get("model_name") and snapshot["model_name"] not in semantic["models"]:
            semantic["models"].append(snapshot["model_name"])
    # Never let a deleted feed-only medoid label a group on historical replay.
    for table, frames in (("mapping", set(batches)-{"新投稿"}), ("upload_mapping", {"新投稿"})):
        allowed = {digest(r["title"]) for f in frames for _, rows in batches.get(f, {}).values() for r in rows}
        semantic[table] = {k: v for k, v in semantic[table].items() if k in allowed and digest(v) in allowed}
    return {"now": now, "batches": dict(batches), "semantic": semantic, "draws": draws}


def spans_hour(samples):
    return bool(samples) and samples[-1][0] - samples[0][0] >= HOUR


class PlatformSample(NamedTuple):
    titles: dict
    weights: dict
    groups: dict
    coverage: dict
    matched_weights: dict
    excluded: set


def platform_sample(platform, samples, mapping, day, topic):
    """Compare like with like: never pool lifetime rates and changes in one window."""
    names, weights = {}, defaultdict(float)
    match_weights, by_title, by_tag, blocked, tagged = defaultdict(float), set(), set(), set(), set()
    states, delta_ids, sources = Counter(), set(), set()
    evidence = {label: {"observations": 0, "score": 0.0} for label in hit_groups(set(), set())}
    observed = []
    for stamp, items in samples:
        measured = []
        for item in items:
            sources.update(item.get("sources", [item["source"]]))
            if "state" in item:
                states[item["state"]] += 1
            if item.get("delta_signal") is not None:
                measured.append(item)
                delta_ids.add(item["id"])
        if measured and len(measured) * 2 >= len(items):
            observed.append((stamp, measured))
    use_delta = (bool(observed) and len(observed) * 2 >= len(samples)
                 and (not day or spans_hour(observed)))
    field = "delta_signal" if use_delta else "signal"
    used = observed if use_delta else samples
    valid = [(ts, items) for ts, items in used if any(item[field] > 0 for item in items)]
    for stamp, items in valid:
        # A tag added at noon must not grant the morning observations to this query.
        index = BoardIndex({(platform, x["id"]): x["title"] for x in items},
                           {(platform, x["id"]): x.get("tags", ()) for x in items})
        tagged.update(index.tagged)
        hits, title_hits, tag_hits, excluded = index.select(topic["keywords"], topic["exclude"])
        by_title.update(title_hits)
        by_tag.update(tag_hits)
        blocked.update(excluded)
        total = math.fsum(x[field] for x in items)
        groups = hit_groups(title_hits, tag_hits)
        for label, keys in groups.items():
            evidence[label]["observations"] += len(keys)
        for item in items:
            key = platform, item["id"]
            names[key] = item["title"]
            weight = item[field] / total / len(valid)
            weights[key] += weight
            if topic["keywords"] and key in hits:
                match_weights[key] += weight
                label = next(label for label, keys in groups.items() if key in keys)
                evidence[label]["score"] += weight
    coverage = {"platform": platform, "source_kind": (kind(platform, next(iter(sources)))
                if platform != "B站" and len(sources) == 1 else "sample"), "hours": len(valid), "sample_count": len(names),
                "first": valid[0][0] if valid else None, "latest": valid[-1][0] if valid else None,
                "sources": sorted(sources), "observed_hours": len(samples), "timestamps": [ts for ts, _ in valid],
                "observations": sum(len(items) for _, items in samples),
                "basis": ("delta" if use_delta else "mean") if platform == "B站" else "terms",
                "delta_count": len(delta_ids), "states": dict(states),
                "delta_ratio": round(states["delta"] / states.total(), 5) if states else None,
                "semantic_count": sum(digest(title) in mapping for title in names.values())}
    coverage["tagged_count"] = len(tagged)
    coverage["tag_only_count"] = len(by_tag - by_title)
    if platform == "B站":
        coverage["hit_groups"] = {label: stats | {"score": round(100 * stats["score"], 5)}
                                  for label, stats in evidence.items()}
    return PlatformSample(names, weights, reference_groups(names, mapping), coverage, match_weights, blocked)


def similarities(names, hits, links, blocked):
    """Sparse links from matched titles to alternatives, excluding negative keywords."""
    neighbors = defaultdict(list)
    for key, title in names.items():
        if key not in hits and key not in blocked:
            neighbors[digest(title)].append(key)
    pairs = defaultdict(list)
    for hit in sorted(hits):
        for other, cosine in links.get(digest(names[hit]), {}).items():
            if cosine > MIN_SIMILARITY:
                for key in neighbors.get(other, ()):
                    pairs[key].append((cosine, hit))
    return pairs


def paired_support(hits, members, pairs):
    """Reserve exact matches first, then allow each side of a soft pair only once."""
    common = hits & members
    used = set(common)
    support = dict.fromkeys(common, 1.)
    edges = [(-cos, key, hit) for key in members - hits for cos, hit in pairs.get(key, ()) if hit not in common]
    for neg, key, hit in sorted(edges):
        if hit in used or key in used:
            continue
        used.update((hit, key))
        support[key] = (-neg - MIN_SIMILARITY) / (1 - MIN_SIMILARITY)
    return support


def attachment(hits, members, pairs):
    """Binary membership cosine with one-to-one soft matches for different titles."""
    support = paired_support(hits, members, pairs)
    common = len(hits & members)
    coefficient = math.fsum(support.values()) / math.sqrt(len(hits) * len(members)) if hits else 0
    return round(min(1., coefficient), 8), common, len(support) - common


def order(peers, target, reason):
    rows = [p.copy() for p in peers if p["score"] > 0]
    if not reason and len(rows) < 2:
        reason = "insufficient_peers"
    if not reason:
        rows.append(target)
    rows.sort(key=lambda row: (-row["score"], not row.get("target", False), row["name"]))
    for i, row in enumerate(rows):
        row["rank"] = i + 1 if not i or row["score"] != rows[i-1]["score"] else rows[i-1]["rank"]
    rank = target.get("rank")
    return {"rank": rank, "candidate_count": len(rows), "reason": reason, "score": target["score"],
            "leaders": rows[:5], "neighbors": rows[max(0, rank-2):rank+1] if rank else []}


def compare(topic, samples, platform, links, day, *, audit=False):
    active = [s for s in samples if s.coverage["hours"] and (not platform or s.coverage["platform"] == platform)]
    def collecting(s):
        return s.coverage["latest"] - s.coverage["first"] < HOUR

    waiting = day and bool(active) and all(collecting(s) for s in active)
    if day and not platform:
        active = [s for s in active if not collecting(s)]
    names, weights, groups = {}, {}, defaultdict(set)
    matched, blocked = {}, set()
    for titles, values, clusters, _, contributions, excluded in active:
        matched.update(contributions)
        blocked.update(excluded)
        names.update(titles)
        weights.update(values)
        for label, keys in clusters.items():
            groups[label].update(keys)

    def score(keys):
        return round(100 * math.fsum(weights[k] for k in keys) / max(len(active), 1), 8)

    hits = set(matched)
    value = round(100 * math.fsum(matched.values()) / max(len(active), 1), 8)
    pairs = similarities(names, hits, links, blocked) if hits and links else {}
    discounted, attached = [], []
    grouped = set()
    for label, keys in groups.items():
        grouped.update(keys)
        base = score(keys)
        if not base:
            continue
        coefficient, overlap, soft = attachment(hits, keys, pairs)
        adjusted = round(base * (1 - coefficient), 8)
        row = {"name": label, "score": base, "count": len(keys)}
        if coefficient:
            attached.append(row | {"coefficient": coefficient, "shared": overlap,
                                   "similar_count": soft, "adjusted_score": adjusted})
        if coefficient == 1:
            continue  # Identical support replaces the cluster in the comparison.
        discounted.append(row | {"score": adjusted})
    attached.sort(key=lambda r: (-r["coefficient"], -r["score"], r["name"]))
    sufficient = len(hits) >= 2 or any(key[0] != "B站" for key in hits)
    quiet = [s.coverage for s in samples if platform == s.coverage["platform"] and s.coverage["observations"] and not s.coverage["hours"]]
    reason = ("collecting" if waiting else "no_activity" if quiet else "no_sample" if not active else "no_match" if not hits
              else "insufficient_matches" if not sufficient or not value else None)
    target = {"name": topic["name"], "score": value if hits else None, "count": len(hits), "target": True}
    primary = order(discounted, target.copy(), reason)
    if not audit:
        shown = attached[:5] + primary["leaders"]
        profiles = cluster_keywords(names, groups, {r["name"] for r in shown if not r.get("target")})
        for peer in shown:
            if not peer.get("target") and profiles.get(peer["name"]):
                peer["keywords"] = profiles[peer["name"]]
    coverage = [s.coverage for s in active] or quiet
    fingerprint = sha256(json.dumps([(name, sorted(members), score(members))
                                     for name, members in sorted(groups.items())]).encode()).hexdigest()
    result = primary | {"platform": platform or "综合", "sample_count": len(names), "matched_count": len(hits),
                        "tag_only_count": sum(c["tag_only_count"] for c in coverage),
                        "grouped_count": len(grouped), "grouped_score": score(grouped),
                        "reference_id": fingerprint, "reference_count": len(groups),
                        "platform_count": len(active), "hours": min((c["hours"] for c in coverage), default=0),
                        "coverage": coverage, "attachments": attached[:5], "attachment_count": len(attached),
                        "titles": diverse_examples(hits, names, matched, links) if not audit else []}
    if audit:
        result["raw_scores"] = {name: score(keys) for name, keys in groups.items()}
        result["hits"] = sorted(hits)
        result["scope"] = sorted(names)
    return result


def score_window(topic, batches, semantic, day, now, draws, *, audit=False):
    def window(key):
        samples = sorted(batches.get(key, {}).values())
        return samples if day else [s for s in samples[-1:] if now - s[0] <= MAX_AGE]

    samples = [platform_sample(p, window(p), semantic["mapping"], day, topic) for p in topic["platforms"]]
    rows = [compare(topic, samples, p, semantic["links"], day, audit=audit) for p in [None, *topic["platforms"]]]
    if "B站" in topic["platforms"]:
        board = next(row for row in rows if row["platform"] == "B站")
        from .adapters.bilibili import PARTITIONS
        expected = {"分区榜·" + label for label in PARTITIONS.values()}
        for source in board["coverage"]:
            counted = set(source["timestamps"])
            panels = [{b for item in items for b in item.get("sources", [item["source"]])}
                      for ts, items in window("B站") if ts in counted]
            board["chart_coverage"] = {
                "complete_hours": sum(expected | {NATIONAL} <= p for p in panels),
                "hours": len(panels), "expected": len(expected),
                "latest_partitions": len(panels[-1] & expected) if panels else 0,
                "latest_national": bool(panels and NATIONAL in panels[-1])}
        if "全站榜" in batches:
            national = platform_sample("B站", window("全站榜"), semantic["mapping"], day, topic)
            board["national"] = compare(topic, [national], "B站", semantic["links"], day, audit=audit)
        batches_upload = window("新投稿")
        sample = platform_sample("B站", batches_upload, semantic["upload_mapping"], day, topic)
        upload = compare(topic, [sample], "B站", semantic["links"], day, audit=audit)
        strata = Counter((int((ts - item["published"]) // (6 * HOUR)), item.get("category", "unknown"))
                         for ts, items in batches_upload for item in items)
        upload["strata"] = [{"age_start_hours": age * 6, "category": cat, "observations": n}
                            for (age, cat), n in sorted(strata.items())]
        last_draw = max(map(int, draws), default=0)
        upload["draws"] = [draw | {"ts": int(ts)} for ts, plan in draws.items()
                           if day or (now - int(ts) <= MAX_AGE and int(ts) == last_draw)
                           for draw in plan]
        board["uploads"] = upload
        for row in rows:
            for source in row["coverage"]:
                if source["platform"] == "B站":
                    source["upload_count"] = upload["sample_count"]
    return rows


def evaluate(topic, inputs, *, audit=False):
    return {"topic_id": topic["id"], "generated_at": inputs["now"], "estimated": True, "method": METHOD,
            "version": VERSION, "models": inputs["semantic"]["models"], "calibrated": False,
            "current": score_window(topic, **inputs, day=False, audit=audit),
            "day": score_window(topic, **inputs, day=True, audit=audit)}


def site_ranks(conn, topic, now):
    return evaluate(topic, load_inputs(conn, topic["platforms"], now))

"""Keyword topic comparison using a common, independently collected reference population."""
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from hashlib import sha256

from . import WEIGHTS
from .board_clusters import MIN_SIMILARITY, digest, similarity_links
from .analytics import BASELINES
from .board_stats import matches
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
VERSION = "sample-v2"
METHOD = ("先独立聚类，再按标题查询关键词并集、扣除排除词。按共同成员及相似标题计算挂载系数。"
          "参照降权保留命中原分，各簇乘以一减系数。话题折算保留参照原分，命中分乘以最大系数。"
          "B站榜单与新投稿各自按 BV 去重，只有榜单参与综合。按小时计算加权互动和播放，"
          "每个窗口统一用可比增量或发布以来均速。其他平台按公开热词的热值或榜位折算。"
          "先算各小时的样本得分占比，再对有效小时、平台分别等权平均。"
          "多簇折算将命中分配给多个互斥参照簇，每条命中最多贡献一次。")


def save_reference(conn, now, entries, uploads, redact, draws=()):
    """One BV per snapshot, retaining overlapping sources and the actual counter mask."""
    rows = {}
    for item in [*entries, *uploads]:
        if item.platform != "B站" or not item.metrics or not item.metrics.has_data():
            continue
        if not now - 14 * DAY <= item.published <= now or "/video/" not in item.url:
            continue
        key = item.url.split("/video/")[1].split("/")[0].split("?")[0]
        source = getattr(item, "board", "新投稿")
        if key not in rows:
            rows[key] = {"id": key, "title": redact(item.title), "published": item.published,
                         "source": source, "sources": [], "metrics": vars(item.metrics)}
        row = rows[key]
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
        previous = {}
        for stamp, raw in conn.execute("SELECT ts,items FROM bili_reference WHERE ts>? AND ts<=? ORDER BY ts",
                                       (now - DAY - MAX_AGE, now)):
            data = json.loads(raw)
            rows = data if isinstance(data, list) else data["videos"]
            videos = list(video_sample(rows, stamp, previous))
            if stamp <= now - DAY:
                continue
            hour = (now - stamp) // HOUR
            if isinstance(data, dict):
                draws[stamp] = data["draws"]
                if data.get("semantic", {}).get("ts", now + 1) <= now:
                    history.append(data["semantic"])
            boards = [v for v in videos if v["source"] != "新投稿"]
            uploads = [v for v in videos if "新投稿" in v["sources"]]
            if boards:
                batches["B站"][hour] = stamp, boards
            if uploads:
                batches["新投稿"][hour] = stamp, uploads

    def add_terms(platform, stamp, items):
        hour = (now - stamp) // HOUR
        if platform not in platforms or platform == "B站" or hour >= 24:
            return
        rows = {r["title"].casefold(): dict(r) for r in items}
        if len(rows) >= 10 and stamp >= batches[platform].get(hour, (0,))[0]:
            batches[platform][hour] = stamp, list(term_sample(rows.values()))

    for (platform, _), history in legacy_samples(conn, now).items():
        for stamp, rows in history.items():
            add_terms(platform, stamp, rows)
    for platform, stamp, raw in conn.execute("""SELECT platform,ts,items FROM section_samples
            WHERE platform!='B站' AND ts>? AND ts<=?
            AND board IN ('公开热榜','热点榜','主榜','实时热点榜','热搜榜（60s 镜像）')
            ORDER BY ts,board""", (now - DAY, now)):
        add_terms(platform, stamp, json.loads(raw))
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
    return {"now": now, "batches": dict(batches), "semantic": semantic, "draws": draws}


def spans_hour(samples):
    return bool(samples) and samples[-1][0] - samples[0][0] >= HOUR


def platform_sample(platform, samples, mapping, day):
    """Compare like with like: never pool lifetime rates and changes in one window."""
    names, weights = {}, defaultdict(float)
    states, delta_ids, sources = Counter(), set(), set()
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
        total = math.fsum(x[field] for x in items)
        for item in items:
            key = platform, item["id"]
            names[key] = item["title"]
            weights[key] += item[field] / total / len(valid)
    coverage = {"platform": platform, "hours": len(valid), "sample_count": len(names),
                "first": valid[0][0] if valid else None, "latest": valid[-1][0] if valid else None,
                "sources": sorted(sources), "observed_hours": len(samples), "timestamps": [ts for ts, _ in valid],
                "observations": sum(len(items) for _, items in samples),
                "basis": ("delta" if use_delta else "mean") if platform == "B站" else "terms",
                "delta_count": len(delta_ids), "states": dict(states),
                "delta_ratio": round(states["delta"] / states.total(), 5) if states else None,
                "semantic_count": sum(digest(title) in mapping for title in names.values())}
    return names, weights, reference_groups(names, mapping), coverage


def similarities(names, hits, links, topic):
    """Sparse links from matched titles to alternatives, excluding negative keywords."""
    neighbors = defaultdict(list)
    for key, title in names.items():
        if key not in hits and not matches(title, {"keywords": topic["exclude"], "exclude": []}):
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


def multi_attachment(hits, groups, pairs):
    """Project once onto disjoint cluster indicators. A hit cannot back several clusters."""
    if not hits or not groups:
        return 0., 0, 0
    scope = set().union(*groups)
    support = paired_support(hits, scope, pairs)
    squared = [math.fsum(support[k] for k in members if k in support) ** 2 / len(members)
               for members in groups]
    coefficient = math.sqrt(math.fsum(squared) / len(hits))
    return round(min(1., coefficient), 8), sum(v > 0 for v in squared), len(support)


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
    active = [s for s in samples if s[3]["hours"] and (not platform or s[3]["platform"] == platform)]
    def collecting(s):
        return s[3]["latest"] - s[3]["first"] < HOUR

    waiting = day and bool(active) and all(collecting(s) for s in active)
    if day and not platform:
        active = [s for s in active if not collecting(s)]
    names, weights, groups = {}, {}, defaultdict(set)
    for titles, values, clusters, _ in active:
        names.update(titles)
        weights.update(values)
        for label, keys in clusters.items():
            groups[label].update(keys)

    def score(keys):
        return round(100 * math.fsum(weights[k] for k in keys) / max(len(active), 1), 8)

    hits = {k for k, title in names.items() if matches(title, topic)}
    value = score(hits)
    pairs = similarities(names, hits, links, topic) if hits and links else {}
    raw, discounted, attached, positive_groups = [], [], [], []
    grouped = set()
    for label, keys in groups.items():
        grouped.update(keys)
        base = score(keys)
        if not base:
            continue
        positive_groups.append(keys)
        coefficient, overlap, soft = attachment(hits, keys, pairs)
        adjusted = round(base * (1 - coefficient), 8)
        row = {"name": label, "score": base, "count": len(keys)}
        if coefficient:
            attached.append(row | {"coefficient": coefficient, "shared": overlap,
                                   "similar_count": soft, "adjusted_score": adjusted})
        if coefficient == 1:
            continue  # Identical support replaces the cluster in both views.
        raw.append(row)
        discounted.append(row | {"score": adjusted})
    attached.sort(key=lambda r: (-r["coefficient"], -r["score"], r["name"]))
    anchor = attached[0] if attached else None
    sufficient = len(hits) >= 2 or any(key[0] != "B站" for key in hits)
    quiet = [s[3] for s in samples if platform == s[3]["platform"] and s[3]["observations"] and not s[3]["hours"]]
    reason = ("collecting" if waiting else "no_activity" if quiet else "no_sample" if not active else "no_match" if not hits
              else "insufficient_matches" if not sufficient or not value else None)
    target = {"name": topic["name"], "score": value if hits else None, "count": len(hits), "target": True}
    primary = order(discounted, target.copy(), reason)
    adjusted = round(value * anchor["coefficient"], 8) if anchor else None
    alternate = order(raw, target | {"score": adjusted}, reason or (None if adjusted else "no_attachment"))
    coefficient, cluster_count, supported = multi_attachment(hits, positive_groups, pairs)
    multi_score = round(value * coefficient, 8) if coefficient else None
    multi = order(raw, target | {"score": multi_score}, reason or (None if multi_score else "no_attachment"))
    multi.update(coefficient=coefficient, cluster_count=cluster_count, supported=supported)
    if not audit:
        shown = attached[:5] + primary["leaders"] + alternate["leaders"] + multi["leaders"]
        profiles = cluster_keywords(names, groups, {r["name"] for r in shown if not r.get("target")})
        for peer in shown:
            if not peer.get("target") and profiles.get(peer["name"]):
                peer["keywords"] = profiles[peer["name"]]
    coverage = [s[3] for s in active] or quiet
    fingerprint = sha256(json.dumps([(name, sorted(members), score(members))
                                     for name, members in sorted(groups.items())]).encode()).hexdigest()
    result = primary | {"platform": platform or "综合", "sample_count": len(names), "matched_count": len(hits),
                        "grouped_count": len(grouped), "grouped_score": score(grouped),
                        "reference_id": fingerprint, "reference_count": len(groups),
                        "platform_count": len(active), "hours": min((c["hours"] for c in coverage), default=0),
                        "coverage": coverage, "attachments": attached[:5], "attachment_count": len(attached),
                        "projection": alternate, "multi_projection": multi,
                        "rank_gap": (alternate["rank"] - primary["rank"]
                            if alternate["rank"] and primary["rank"] else None),
                        "titles": diverse_examples(hits, names, weights, links) if not audit else []}
    if audit:
        result["raw_scores"] = {name: score(keys) for name, keys in groups.items()}
        result["hits"] = sorted(hits)
        result["scope"] = sorted(names)
    return result


def score_window(topic, batches, semantic, day, now, draws, *, audit=False):
    def window(key):
        samples = sorted(batches.get(key, {}).values())
        return samples if day else [s for s in samples[-1:] if now - s[0] <= MAX_AGE]

    samples = [platform_sample(p, window(p), semantic["mapping"], day) for p in topic["platforms"]]
    rows = [compare(topic, samples, p, semantic["links"], day, audit=audit) for p in [None, *topic["platforms"]]]
    if "B站" in topic["platforms"]:
        board = next(row for row in rows if row["platform"] == "B站")
        batches_upload = window("新投稿")
        sample = platform_sample("B站", batches_upload, semantic["upload_mapping"], day)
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
            "version": VERSION, "experiment": "multi-v1", "models": inputs["semantic"]["models"], "calibrated": False,
            "current": score_window(topic, **inputs, day=False, audit=audit),
            "day": score_window(topic, **inputs, day=True, audit=audit)}


def site_ranks(conn, topic, now):
    return evaluate(topic, load_inputs(conn, topic["platforms"], now))

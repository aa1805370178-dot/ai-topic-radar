"""Current whole-platform boards, independent of topic membership and historical metrics."""
import json
import re
from collections import Counter, defaultdict
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from math import log2
from time import monotonic
from .board_stats import link, position_kind, snapshot_interval
from .board_tags import cached_tags
from .board_sources import ACCOUNT, GUEST, NATIONAL, eligible, policy
from .adapters.base import BoardEntry, Collection
from .adapters.bilibili import Bilibili, PARTITIONS

from . import PLATFORMS
from .db import DAY, HOUR, safe_url

CHECK_INTERVAL = 5 * 60
BILI_INTERVAL = 15 * 60
BACKGROUND_INTERVAL = HOUR
PARTITION_INTERVAL = HOUR
MAX_AGE = 3 * HOUR


def refresh_policy(scheduler):
    with scheduler.db.connect() as conn:
        last, hourly = bili_attempts(conn)
    return {"foreground_seconds": CHECK_INTERVAL, "background_seconds": BACKGROUND_INTERVAL,
            "bili_seconds": BILI_INTERVAL, "bili_attempt": last,
            "background_enabled": scheduler.status()["running"], "partition_seconds": PARTITION_INTERVAL,
            "checked_at": scheduler.sections_checked or None,
            "partition_attempt": hourly,
            "method": "雷达检查周期。上游更新时间可能不同，备用榜仅在主来源不可用时尝试。"}


# Map common platform subdivisions, then use conservative title hints for unlabeled charts.
RULES = {
    "游戏": r"游戏|电竞|王者荣耀|原神|崩铁|英雄联盟|和平精英|黑神话|无畏契约|三角洲行动|KPL|LPL",
    "体育": r"体育|足球|篮球|国足|世界杯|奥运|乒乓|羽毛球|排球|网球|全运会|NBA|CBA|中超|欧冠|英超|乒超|乒联|男单|女单|双打|总决赛|锦标赛|赛后|季后赛|半决赛|决胜局|夺冠|联赛|WTT|曼联|皇马|滑雪|马拉松|男篮|女篮|国乒|赛事",
    "数码科技": r"科技|数码|手机|电脑|机器人|人工智能|(?<![a-z])ai(?![a-z])|华为|芯片|编程|航天|大模型|iPhone|GPT|小米\d|显卡|软件|计算机|互联网|科学|极客",
    "影视综艺": r"影视|小剧场|电影|电视剧|短剧|新剧|综艺|剧场|预告片|票房|开播|大结局|定档|杀青|院线|剧集|影评|真人秀",
    "音乐舞蹈": r"音乐|手势舞|舞蹈|演唱会|翻唱|乐器|演奏|原创曲|专辑|新歌|歌手|编舞|MV|单曲|乐队|宅舞|现场演出",
    "动漫": r"动画|动漫|二次元|同人|番剧|国创|漫画|漫展|虚拟UP主|鬼畜|MAD·AMV",
    "娱乐": r"娱乐|明星|艺人|粉丝|偶像|男团|女团|红毯|超话|应援|饭圈|内娱|颁奖",
    "汽车": r"汽车|车评|试驾|新能源车|特斯拉|比亚迪|驾考|车展|摩托车|奥迪|宝马|奔驰|丰田|本田|大众汽车",
    "美食": r"美食|做饭|火锅|吃播|烘焙|菜谱|小吃|早餐|夜宵|探店|奶茶|食谱|蛋糕|烧烤|厨房|馒头|甜品|爆米花|面包|饺子|麻辣烫",
    "时尚美妆": r"时尚|美妆|穿搭|化妆|护肤|妆容|发型|美甲|围巾|淡颜|口红|妆教|妆感|彩妆|造型",
    "旅游摄影": r"旅游|旅行|出游|景区|度假|旅拍|户外潮流|摄影|拍照|风光|雪景|美景|日照金山|日落|日出|镜头|拍到|拍下|旅途|露营|徒步|航拍|打卡地",
    "动物萌宠": r"动物|宠物|萌宠|大熊猫|猫咪|狗狗|小猫|小狗|遛狗|喵星|汪星|流浪猫",
    "知识教育": r"教育|学习|高考|考研|大学|考试|校园|中学|小学|留学|教师|四六级|数学|英语|科普|知识|古诗|诗词|课本|书法|笔墨|历史|人文|公开课|考公|读书|文学",
    "财经商业": r"财经|经济|高质量发展|股市|股价|A股|美股|基金|金融|银行|央行|黄金价格|汇率|楼市|房价|商业|财报|创业|理财|电商",
    "健康": r"健康|医疗|医院|医生|患者|疾病|流感|癌症|疫苗|减肥|健身|睡眠|养生|运动健身",
    "社会时事": r"社会|时事|国际|政务|新闻|资讯|军事|外交|外长|峰会|G20|联合国|特朗普|白宫|制裁|央视|震感|核查|总统|大使|总理|通报|警方|法院|判刑|事故|地震|预警|台风|气象|天气|暴雨|寒潮|高铁|航班|回应|救援|被拘|起诉",
    "生活": r"生活|日常|家庭|情感|母婴|亲子|育儿|结婚|恋爱|离婚|婚礼|老公|老婆|老妈|爸妈|孩子|女儿|儿子|闺蜜|职场|上班|下班|打工|辞职|家居|装修|手工|拼豆|作画|绘画|窗帘|家务|家装|搞笑|小剧场|vlog|记录|三农|农村|收纳|跨年|过年|圣诞",
}
PATTERNS = [(name, re.compile(pattern, re.I)) for name, pattern in RULES.items()]


def classify(item, combined):
    label = re.split(r"[，,|/]", item["category"])[0].strip()
    if label and label not in {"综合", "主榜", "热门", "无"}:
        if combined:
            label = next((name for name, pattern in PATTERNS if pattern.search(label)), label)
        return label, "平台分区"
    for name, pattern in PATTERNS:
        if pattern.search(item["title"]):
            return name, "标题推断"
    return "未分类", "未分类"


def merge_boards(platform, rows):
    """One contribution per work in a simultaneous snapshot, retaining each source rank."""
    unique = {}
    for item in sorted(rows, key=lambda r: r["rank"]):
        url = item["url"]
        key = url if platform == "B站" and "/video/" in url else item["title"]
        entry = unique.setdefault(key, item | {"ranks": {}})
        entry["ranks"].setdefault(item["board"], item["rank"])
        if not entry["category"]:
            entry["category"] = item["category"]
    return list(unique.values())


def cache_boards(conn, entries):
    """Combine simultaneous charts only. Never mix different fetch times."""
    groups = defaultdict(list)
    for row in entries:
        if row.title and row.rank > 0:
            groups[row.platform, row.ts].append({
                "title": row.title, "rank": row.rank, "url": safe_url(row.url),
                **({"views": row.metrics.views} if row.metrics and row.metrics.views is not None else {}),
                **({"tags": row.tags, "tags_at": row.tags_at or row.ts} if getattr(row, "tags", ()) else {}),
                "heat": row.heat, "category": row.category, "board": row.board})
    by_board = defaultdict(list)
    for (platform, ts), group in groups.items():
        for item in group:
            by_board[platform, item["board"], ts].append(item)
        # Category charts have fixed quotas. Keep them out of the broad chart's denominator.
        items = merge_boards(platform, [item for item in group if not item["board"].startswith("分区榜·")
                                        and eligible(platform, item["board"])])
        if not items:
            continue
        store_history(conn, platform, ts, items)
        conn.execute("""INSERT INTO section_boards VALUES (?,?,?) ON CONFLICT(platform)
            DO UPDATE SET ts=excluded.ts,items=excluded.items WHERE excluded.ts>=section_boards.ts""",
                     (platform, ts, json.dumps(items, ensure_ascii=False)))

    if by_board:
        conn.executemany("INSERT OR REPLACE INTO section_samples VALUES(?,?,?,?)",
                         [(*key, json.dumps(rows, ensure_ascii=False)) for key, rows in by_board.items()])
        conn.execute("DELETE FROM section_samples WHERE ts < ?", (max(ts for _, _, ts in by_board) - DAY,))


def with_cached_tags(row, cache):
    if row.tags or not (row.board == NATIONAL or row.board.startswith("分区榜·")):
        return row
    key = row.url.partition("/video/")[2].split("?")[0].strip("/")
    if key in cache:
        stamp, tags = cache[key]
        if stamp <= row.ts:
            return replace(row, tags=tags, tags_at=stamp)
    return row


def _latest_primary(conn, now):
    return conn.execute("""SELECT MAX(ts) FROM section_samples
        WHERE platform='B站' AND board=? AND ts>? AND ts<=?""", (NATIONAL, now-HOUR, now)).fetchone()[0]


def _recent_primary(conn, stamp):
    # Rehydrate only the fields used for subscription matching. Never replay metrics.
    return [BoardEntry("B站", stamp, row["title"], row["rank"], heat=row.get("heat"),
                       url=row["url"], board=board, category=row.get("category", ""))
            for board, raw in conn.execute("""SELECT board,items FROM section_samples
                WHERE platform='B站' AND ts=? AND board IN (?,?,?)""", (stamp, NATIONAL, GUEST, ACCOUNT))
            for row in json.loads(raw)]


def bili_attempts(conn):
    """Dashboard and CLI share the published attempts, including partial results."""
    latest = conn.execute("SELECT result FROM bili_chart_attempts ORDER BY ts DESC LIMIT 1").fetchone()
    hourly = conn.execute("""SELECT result FROM bili_chart_attempts
        WHERE COALESCE(json_extract(result,'$.scope'),'hourly')='hourly'
        AND json_extract(result,'$.status')!='running' ORDER BY ts DESC LIMIT 1""").fetchone()
    return json.loads(latest[0]) if latest else {}, json.loads(hourly[0]) if hourly else {}


def _claim_bili(scheduler, now, subscription, retry_of=None):
    """Serialize the decision across dashboard, worker threads and one-shot CLI processes."""
    with scheduler.db.connect(write=True) as conn:
        last, previous = bili_attempts(conn)
        ref = conn.execute("SELECT MAX(ts) FROM bili_reference WHERE ts<=?", (now,)).fetchone()[0]
        stamp = max(previous.get("ts", 0), ref or 0)
        due_at = stamp + PARTITION_INTERVAL if stamp else now
        scheduler.partition_attempt = previous
        scheduler.bili_attempt = last
        last_ts = last.get("ts", 0)
        if not last:
            # Older databases may have samples but no attempt journal yet.
            last_ts = _latest_primary(conn, now) or 0
        # A crashed worker releases its claim after one foreground interval.
        blocked = last.get("status") == "blocked" or last.get("uploads_blocked")
        retry = last_ts + (HOUR if blocked else BILI_INTERVAL) if last_ts else 0
        # An operator can move one failed hourly round forward. Compare the original
        # attempt inside the claim transaction so a second process cannot replay it.
        if retry_of is not None:
            if (subscription or last_ts != retry_of or last.get("status") != "blocked"
                    or last.get("scope") != "hourly" or (ref is not None and ref >= last_ts)
                    or now < last_ts + BILI_INTERVAL):
                raise ValueError("该轮次已变化、已有参照或尚未到最短采集间隔")
            due_at = retry = now
        scheduler.next_partition_at = max(due_at, retry)
        # Reserve the final interval for the synchronized hourly observation.
        if now < retry or (now < due_at and (subscription or due_at-now < BILI_INTERVAL)):
            observed = _latest_primary(conn, now)
            rows = _recent_primary(conn, observed) if observed else []
            note = "采集冷却中" if blocked else "榜单采集中" if last.get("status") == "running" else "复用榜单"
            note += f"，原始观测 {observed}" if rows else "，暂无本轮可用快照"
            return None, Collection(rows, "cache", (note,), bool(rows))
        attempt = {"ts": now, "scope": "hourly" if now >= due_at else "primary",
                   "status": "running", "boards": {}}
        if retry_of is not None:
            attempt["retry_of"] = retry_of
        conn.execute("INSERT INTO bili_chart_attempts VALUES(?,?)", (now, json.dumps(attempt)))
        scheduler.bili_attempt = attempt.copy()
        return attempt, None


def _hourly_inputs(db, now):
    with db.connect() as conn:
        last_seen = dict(conn.execute("""SELECT board,MAX(ts) FROM section_samples
            WHERE platform='B站' AND board LIKE '分区榜·%' AND ts<=? GROUP BY board""", (now,)))
        cache = cached_tags(conn, now)
        for ts, raw in conn.execute("SELECT ts,items FROM bili_reference WHERE ts BETWEEN ? AND ? ORDER BY ts",
                                    (now - DAY, now)):
            data = json.loads(raw)
            for v in data if isinstance(data, list) else data["videos"]:
                tag_ts = v.get("tags_at", ts)
                if v.get("tags") and cache.get(v["id"], (0,))[0] < tag_ts <= now:
                    cache[v["id"]] = (tag_ts, tuple(v["tags"]))
    return last_seen, cache


def _clean_boards(rows, redact, now):
    return [replace(row, title=redact(row.title), category=redact(row.category),
                    tags=tuple(redact(t) for t in row.tags))
            for row in rows if -300 <= now - row.ts <= MAX_AGE]


def bili_boards(scheduler, adapter, now, redact, *, subscription=False, retry_of=None):
    """Single owner of Bilibili live board acquisition and snapshot publication."""
    with getattr(scheduler, "bili_lock", nullcontext()):
        attempt, cached = _claim_bili(scheduler, now, subscription, retry_of)
        if cached is not None:
            return cached
        hourly = attempt["scope"] == "hourly"
        uploads, draws, rows = [], [], []
        response = Collection([], "unavailable", (), False)
        attempt["status"] = "unavailable"
        started = monotonic()
        adapter.chart_errors = []
        try:
            attempt["rank_transport"] = adapter.open_rank_page()
            response = adapter.collect("board", now)
            rows = list(response.items)
            attempt["primary"] = dict(Counter(row.board for row in rows))
            attempt["status"] = "ok" if any(r.board == NATIONAL for r in rows) else "unavailable"
            if adapter.blocked or getattr(adapter, "board_limited", False):
                attempt["status"] = "blocked"
            elif hourly:
                last_seen, cache = _hourly_inputs(scheduler.db, now)
                try:
                    rows.extend(adapter.partition_boards(now, last_seen))
                except Exception as exc:
                    attempt["error"] = type(exc).__name__
                log = getattr(adapter, "partition_log", {})
                states = {v["status"] for v in log.values()}
                attempt.update(boards=log, status="blocked" if "blocked" in states else
                               "complete" if states == {"ok"} and len(log) == len(PARTITIONS)
                               else "partial" if any(v["count"] for v in log.values()) else "unavailable")
                if attempt["status"] != "blocked":
                    try:
                        uploads.extend(adapter.recent_uploads(now, draws))
                        if getattr(adapter, "board_limited", False):
                            attempt["uploads_blocked"] = True
                    except Exception as exc:
                        attempt["uploads_error"] = type(exc).__name__
                rows = [with_cached_tags(row, cache) for row in rows]
        except Exception as exc:
            attempt.update(error=type(exc).__name__, status="unavailable")
        finally:
            adapter.close_rank_page()
        attempt["errors"] = adapter.chart_errors
        attempt["elapsed"] = round(monotonic()-started, 3)
        items = _clean_boards(rows, redact, now)
        with scheduler.db.connect(write=True) as conn:
            cache_boards(conn, items)
            conn.execute("UPDATE bili_chart_attempts SET result=? WHERE ts=?", (json.dumps(attempt), now))
            conn.execute("DELETE FROM bili_chart_attempts WHERE ts<?", (now-7*DAY,))
            if hourly and (draws or uploads or any(eligible("B站", r.board) for r in items)):
                from .site_ranks import save_reference
                save_reference(conn, now, items, uploads, redact, draws, partition_attempt=attempt)
        if hourly and hasattr(scheduler, "queue_board_terms"):
            scheduler.queue_board_terms(now)
        scheduler.bili_attempt = attempt
        if hourly:
            scheduler.partition_attempt = attempt
        if hourly or attempt["status"] == "blocked":
            scheduler.next_partition_at = now + PARTITION_INTERVAL
        primary = [r for r in items if not r.board.startswith("分区榜·")]
        return replace(response, items=primary)


def refresh(scheduler, now):
    """Other platforms retain their own cadence and public fallback."""
    redact = scheduler.vault.redactor()
    # Do not continuously resubmit all platforms if the Bili adapter cannot start.
    if getattr(scheduler, "next_partition_at", 0) <= now:
        scheduler.next_partition_at = now + PARTITION_INTERVAL

    def platform_board(platform):
        try:
            with scheduler.adapter_factory(platform, scheduler.vault, scheduler.browser) as adapter:
                if platform == "B站" and isinstance(adapter, Bilibili):
                    result = bili_boards(scheduler, adapter, now, redact)
                    # Bili snapshots are already committed. Never cache them again with a new timestamp.
                    return None if result.items else []
                return adapter.collect("board", now).items
        except Exception:
            return []

    def archive():
        try:
            return scheduler.board_fetch(now)
        except Exception:
            return {}

    with ThreadPoolExecutor(max_workers=4) as pool:
        public = pool.submit(archive)
        direct = {name: pool.submit(platform_board, name) for name in ("B站", "微博", "抖音")}
        boards = public.result()
        items = []
        for name in PLATFORMS:
            rows = direct[name].result() if name in direct else []
            if rows is None:
                continue
            if not rows:
                rows = boards.get(name, ([], ""))[0]
            items.extend(_clean_boards(rows, redact, now))
    with scheduler.db.connect(write=True) as conn:
        cache_boards(conn, items)


def legacy_samples(conn, now, platform=""):
    # Earlier versions already captured some complete lists during topic sampling.
    old = conn.execute("""SELECT platform,board,ts,title,rank,heat,url FROM board_snapshots b
        WHERE ts BETWEEN ? AND ? AND (?='' OR platform=?)
        AND board IN ('公开热榜','热点榜','热门榜','综合排行榜','主榜','实时热点榜','热搜榜（60s 镜像）')
        AND NOT EXISTS (SELECT 1 FROM section_samples s WHERE
            (s.platform,s.board,s.ts)=(b.platform,b.board,b.ts)) ORDER BY ts, rank""",
        (now - DAY, now, platform, platform)).fetchall()
    legacy = defaultdict(list)
    for row in old:
        legacy[row["platform"], row["board"], row["ts"]].append(row)
    snapshots = defaultdict(dict)
    for (name, label, ts), items in legacy.items():
        if len(items) >= 10 and all(row["rank"] == n for n, row in enumerate(items, 1)):
            snapshots[name, label][ts] = items
    return snapshots


def sample_history(db, now, platform="", board="", limit=20, offset=0):
    """Browse one board at a time, keeping historical coverage separate from current scores."""
    with db.connect() as conn:
        rows = conn.execute("""SELECT platform,board,ts,items FROM section_samples
            WHERE ts BETWEEN ? AND ? AND (?='' OR platform=?) ORDER BY platform,board,ts""",
            (now - DAY, now, platform, platform)).fetchall()
        snapshots = legacy_samples(conn, now, platform)
    for row in rows:
        snapshots[row["platform"], row["board"]][row["ts"]] = json.loads(row["items"])
    choices = []
    candidates = {}
    for (name, label), history in sorted(snapshots.items(), key=lambda pair: (
            pair[0][0], -max(pair[1]), pair[0][1].startswith("分区榜·"), pair[0][1])):
        seen = {}
        latest = max(history)
        previous = None
        last_change = None
        for ts, items in sorted(history.items()):
            positions = set()
            for item in items:
                url = link(name, item["title"], item["url"])
                key = url if name == "B站" and "/video/" in url else item["title"]
                positions.add((key, item["rank"]))
                record = seen.setdefault(key, {"first_seen": ts, "best_rank": item["rank"], "samples": 0})
                record.update(title=item["title"], url=url, last_seen=ts, heat=item["heat"],
                              latest_rank=item["rank"] if ts == latest else None,
                              best_rank=min(record["best_rank"], item["rank"]), samples=record["samples"] + 1)
            if previous is not None and positions != previous:
                last_change = ts
            previous = positions
        choices.append({**policy(name, label), "platform": name, "board": label, "latest_ts": latest, "stale": now - latest > MAX_AGE,
                        "position_kind": position_kind(name, label),
                        "median_snapshot_seconds": snapshot_interval(history), "last_position_change_at": last_change,
                        "snapshot_count": len(history), "distinct_count": len(seen), "latest_count": len(history[latest])})
        if (not board or label == board) and not candidates:
            candidates = {"platform": name, "board": label, "entries": list(seen.values())}
    entries = candidates.pop("entries", [])
    entries.sort(key=lambda x: (x["latest_rank"] is None, x["latest_rank"] or 0, -x["last_seen"], x["best_rank"]))
    return {"boards": choices, **candidates, "items": entries[offset:offset+limit], "offset": offset,
            "has_more": offset + limit < len(entries), "start": now - DAY, "end": now,
            "method": "B站热门榜的 list_position 是综合热门列表位置。最近24小时已观测的各榜样本，按视频链接或标题在榜内去重。末次未见不能证明落榜。热度为末次见到时的值。"
                      "间隔为相邻快照时间差的中位数。名次变化按相邻快照的榜内成员与名次判断。"
                      "微博60s镜像时间为读取时间。分区榜仅供查阅和语义聚类，未用于综合榜分区占比。"}


def snapshot_data(db, now, *, expanded=False):
    with db.connect() as conn:
        snapshots = {row["platform"]: row for row in conn.execute("SELECT * FROM section_boards")}
        supplements = conn.execute("""SELECT board,ts,items FROM section_samples
            WHERE platform='B站' AND board LIKE '分区榜·%' AND ts=(
                SELECT MAX(ts) FROM section_samples WHERE platform='B站' AND board LIKE '分区榜·%'
                AND ts BETWEEN ? AND ?) ORDER BY board""", (now - MAX_AGE, now + 300)).fetchall()
    sources, entries = [], []
    for name in PLATFORMS:
        snapshot = snapshots.get(name)
        stamp = snapshot["ts"] if snapshot else None
        fresh = stamp is not None and -300 <= now - stamp <= MAX_AGE
        items = json.loads(snapshot["items"]) if fresh else []
        # Old snapshots merged popular positions into chart ranks. Expand the
        # stored provenance before selecting the best eligible position again.
        items = merge_boards(name, [dict(item, board=board, rank=rank) for item in items
                            for board, rank in item.get("ranks", {item["board"]: item["rank"]}).items()
                            if eligible(name, board)])
        coverage = {}
        if name == "B站":
            extras = [item | {"sample_ts": row["ts"]} for row in supplements for item in json.loads(row["items"])]
            coverage = {"partition_count": len(supplements), "partition_target": len(PARTITIONS),
                        "partition_ts": supplements[0]["ts"] if supplements else None,
                        "partition_items": len(extras)}
            if expanded and extras:
                primary = [item | {"board": board, "rank": rank, "sample_ts": stamp} for item in items
                           for board, rank in item.get("ranks", {item["board"]: item["rank"]}).items()]
                items = merge_boards(name, primary + extras)
                if not fresh:
                    stamp = supplements[0]["ts"]
        boards = defaultdict(int)
        for item in items:
            for board in item.get("ranks", {item["board"]: item["rank"]}):
                boards[board] += 1
        sources.append({"platform": name, "ts": stamp, "count": len(items), "board_counts": dict(boards),
                        "board": "、".join(boards), "available": bool(items), **coverage})
        for item, weight in weighted(items):
            entries.append(item | {"platform": name, "weight": weight, "ts": item.get("sample_ts", stamp),
                                   "url": link(name, item["title"], item["url"])})
    return sources, entries


def rankings(db, now, platform="", limit=100, examples=200):
    sources, entries = snapshot_data(db, now)
    groups = defaultdict(list)
    for item in entries:
        if platform and platform != item["platform"]:
            continue
        section, method = classify(item, not platform)
        groups[section].append(item | {"method": method})

    count = sum(s["available"] for s in sources if not platform or s["platform"] == platform)
    rows = []
    for section, items in groups.items():
        score = sum(item["weight"] for item in items) * 100 / count
        breakdown = {name: round(100 * sum(x["weight"] for x in items if x["platform"] == name), 3)
                     for name in PLATFORMS if any(x["platform"] == name for x in items)}
        items.sort(key=lambda item: (-item["weight"], item["rank"], item["title"]))
        for item in items:
            del item["weight"]
        rows.append({"section": section, "score": round(score, 2), "count": len(items),
                     "platforms": list(dict.fromkeys(item["platform"] for item in items)),
                     "platform_shares_pct": breakdown, "examples_truncated": len(items) > examples,
                     "inferred_count": sum(x["method"] == "标题推断" for x in items),
                     "items": items[:examples], "_score": score})
    rows.sort(key=lambda row: (row["section"] == "未分类", -row["_score"], -row["count"], row["section"]))
    for index, row in enumerate(rows, 1):
        row["rank"] = index if row["section"] != "未分类" else None
        del row["_score"]
    return {"platform": platform, "generated_at": now, "sources": sources, "platform_count": count,
            "item_count": sum(row["count"] for row in rows), "sections": rows[:limit],
            "scope": "各平台综合类榜单样本，固定名额分区榜不计入分区占比。平台标签或规则分类，不能代表全站流量。",
            "unclassified_count": len(groups.get("未分类", [])), "unit": "%", "truncated": len(rows) > limit,
            "method": "近3小时各平台最新快照，同一作品跨榜取最佳名次计一次，按名次对数折减计算占比，总榜各平台等权。缺少分区时按标题推断，未分类不参与排名。"}


def weighted(items):
    weights = [1 / log2(1 + item["rank"]) for item in items]
    total = sum(weights)
    for item, weight in zip(items, weights):
        yield item, weight / total


def history_scores(items):
    native, normalized = defaultdict(float), defaultdict(float)
    inferred = False
    for item, weight in weighted(items):
        section, method = classify(item, False)
        inferred |= method != "平台分区"
        native[section] += weight * 100
        normalized[classify(item, True)[0]] += weight * 100
    return {"policy": "ranked-v3", "native": native, "combined": normalized, "inferred": inferred,
              "has_labels": any(item["category"] for item in items)}


def store_history(conn, platform, ts, items):
    scores = history_scores(items)
    conn.execute("""INSERT INTO section_history VALUES (?,?,?,?) ON CONFLICT(platform,hour)
        DO UPDATE SET ts=excluded.ts,scores=excluded.scores WHERE excluded.ts>=section_history.ts""",
                 (platform, ts // HOUR * HOUR, ts, json.dumps(scores, ensure_ascii=False)))
    conn.execute("DELETE FROM section_history WHERE platform=? AND hour<?", (platform, ts - 31 * DAY))


def backfill(db, now):
    # Pre-upgrade full charts have no category labels. Reject sparse legacy keyword-only imports.
    with db.connect() as conn:
        rows = conn.execute("""SELECT b.platform,b.ts,b.title,b.rank,b.board,b.url FROM board_snapshots b
            JOIN (SELECT platform,board,ts FROM board_snapshots
                WHERE board IN ('综合排行榜','热门榜','公开热榜','主榜','热点榜') AND ts BETWEEN ? AND ?
                GROUP BY platform,board,ts HAVING MIN(rank)=1 AND COUNT(DISTINCT rank)=MAX(rank)
                AND MAX(rank)>=10) full_board USING(platform,board,ts)
            WHERE NOT EXISTS (SELECT 1 FROM section_history h WHERE h.platform=b.platform
                AND h.hour=b.ts/3600*3600) ORDER BY b.ts,b.rank""", (now - 30 * DAY, now)).fetchall()
    groups = defaultdict(list)
    for row in rows:
        if eligible(row["platform"], row["board"]):
            groups[row["platform"], row["ts"]].append(dict(row) | {"category": "", "url": row["url"] or ""})
    if groups:
        with db.connect(write=True) as conn:
            for (platform, ts), items in groups.items():
                store_history(conn, platform, ts, merge_boards(platform, items))


def historical_national(conn, since, end):
    """Rebuild v2 hours from the latest intact chart, without rewriting stored history."""
    latest = {}
    for ts, raw in conn.execute("""SELECT ts,items FROM section_samples WHERE platform='B站'
            AND board='综合排行榜' AND ts BETWEEN ? AND ? ORDER BY ts""", (since, end)):
        latest[ts // HOUR * HOUR] = ts, json.loads(raw)
    charts = defaultdict(list)
    for ts, title, rank in conn.execute("""SELECT ts,title,rank FROM board_snapshots
            WHERE platform='B站' AND board='综合排行榜' AND ts BETWEEN ? AND ? ORDER BY ts,rank""", (since, end)):
        charts[ts].append({"title": title, "rank": rank, "category": ""})
    for ts, items in charts.items():
        hour = ts // HOUR * HOUR
        if ts > latest.get(hour, (0,))[0] and len(items) >= 10 and all(
                r["rank"] == n for n, r in enumerate(items, 1)):
            latest[hour] = ts, items
    return {hour: history_scores(items) for hour, (_, items) in latest.items()}


def curves(db, now, section, platform, period):
    duration = {"24h": DAY, "7d": 7 * DAY, "30d": 30 * DAY}[period]
    series = {name: [] for name in PLATFORMS if not platform or platform == name}
    with db.connect() as conn:
        rows = conn.execute("""SELECT * FROM section_history WHERE hour BETWEEN ? AND ? ORDER BY hour""",
                            (now - duration, now)).fetchall()
        legacy = [r["hour"] for r in rows if "B站" in series and r["platform"] == "B站"
                  and json.loads(r["scores"]).get("policy") != "ranked-v3"]
        rebuilt = historical_national(conn, min(legacy), min(now, max(legacy)+HOUR-1)) if legacy else {}
    for row in rows:
        if row["platform"] not in series:
            continue
        data = json.loads(row["scores"])
        if row["platform"] == "B站" and data.get("policy") != "ranked-v3":
            data = rebuilt.get(row["hour"])
            if not data:
                continue  # A legacy mixed percentage cannot be decomposed on its own.
        values = data["native" if platform else "combined"]
        value = round(values.get(section, 0), 2)
        if platform and not data["has_labels"] and section not in RULES and section != "未分类":
            # Historical title hints cannot reliably reproduce platform-specific labels.
            value = None
        series[row["platform"]].append({"ts": row["hour"], "value": value, "inferred": data["inferred"],
                                       "has_labels": data["has_labels"]})
    return {"platform": platform, "section": section, "range": period, "series": series, "end": now,
            "duration": duration, "unit": "%", "method": "各平台榜位加权占比，每小时取最新快照。inferred 表示榜中存在无原生标签的条目。"}

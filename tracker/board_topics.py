"""Bilibili public topic metadata. Membership, task and current promotion are separate facts."""
import json
from urllib.parse import urlsplit

from .adapters.base import Unavailable, clean_text, normalized_tags
from .board_index import normalize
from .db import DAY, HOUR, safe_url

TOPIC_TTL = HOUR
TAG_TTL = 7 * DAY
COUNTERS = ("view", "discuss", "fav", "dynamics", "like", "share")


def number(value, *, positive=False):
    if type(value) is int and int(positive) <= value < 2**53:
        return value
    return None


def typed_tags(data):
    result = {"topics": [], "ordinary": [], "mission_id": number(data["View"].get("mission_id"), positive=True)}
    for tag in data["Tags"]:
        if not isinstance(tag, dict):
            continue
        kind = {"topic": "topics", "old_channel": "ordinary"}.get(tag.get("tag_type"))
        names = normalized_tags([tag.get("tag_name")])
        if kind and names:
            entry = {"id": number(tag.get("tag_id"), positive=True), "name": names[0]}
            if entry not in result[kind]:
                result[kind].append(entry)
    return result


def fetch_topic(adapter, tid):
    resp = adapter.http("https://app.bilibili.com/x/topic/web/details/top",
                        params={"topic_id": tid, "source": "Web"}, credential="public")
    if resp.get("code") != 0:
        raise Unavailable("话题详情不可用", blocked=resp.get("code") in (-101,-352,-412,-799))
    data = resp["data"]
    item = data["top_details"]["topic_item"]
    if number(item.get("id"), positive=True) != tid or not item.get("name"):
        raise Unavailable("话题编号或名称无效")
    card = (data.get("functional_card") or {}).get("traffic_card") or {}
    link = safe_url(card.get("jump_url"))
    if not (link.startswith("https://") and (urlsplit(link).hostname or "").endswith(".bilibili.com")):
        link = ""
    return {"name": clean_text(item["name"], 120),
            "description": clean_text(item.get("description"), 1200),
            "metrics": {k: number(item.get(k)) for k in COUNTERS},
            "card": {"name": clean_text(card.get("name"), 120), "url": link,
                     "benefit": clean_text(card.get("benefit_point")),
                     "summary": clean_text(card.get("card_desc"))} if card else None}


def store_tags(conn, key, ts, evidence, redact):
    def encode(group):
        return json.dumps([t | {"name": redact(t["name"])} for t in evidence[group]], ensure_ascii=False)

    conn.execute("INSERT OR IGNORE INTO bili_tag_evidence VALUES (?,?,?,?,?)",
                 (key, ts, encode("topics"), encode("ordinary"), evidence["mission_id"]))


def store_topic(conn, tid, ts, data, redact):
    safe = data | {"name": redact(data["name"]), "description": redact(data["description"])}
    if data["card"]:
        safe["card"] = {k: redact(v) for k, v in data["card"].items()}
        if safe["card"]["url"] != data["card"]["url"]:
            safe["card"]["url"] = ""
    conn.execute("INSERT OR IGNORE INTO bili_topic_snapshots VALUES(?,?,?)",
                 (tid, ts, json.dumps(safe, ensure_ascii=False)))


def evidence_at(conn, now, keys=None):
    if keys is not None and not keys:
        return {}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bili_tag_evidence'").fetchone():
        return {}
    out = {}
    params = [now-TAG_TTL, now]
    where = ""
    if keys is not None and 0 < len(keys) <= 400:
        where = " AND bv IN (" + ",".join("?" for _ in keys) + ")"
        params.extend(keys)
    for key, ts, topics, ordinary, mission in conn.execute(
            "SELECT bv,ts,topics,ordinary,mission_id FROM bili_tag_evidence WHERE ts>? AND ts<=?" + where + " ORDER BY ts", params):
        if keys is None or key in keys:
            out[key] = {"typed_at": ts, "platform_topics": json.loads(topics),
                        "ordinary_tags": json.loads(ordinary), "mission_id": mission}
    return out


def snapshots(conn, now, ids=None):
    if ids is not None and not ids:
        return {}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='bili_topic_snapshots'").fetchone():
        return {}
    out = {}
    params = [now-TAG_TTL, now]
    where = ""
    if ids is not None and len(ids) <= 400:
        where = " AND topic_id IN (" + ",".join("?" for _ in ids) + ")"
        params.extend(ids)
    for tid, ts, raw in conn.execute("""SELECT topic_id,ts,payload FROM bili_topic_snapshots
            WHERE ts>? AND ts<=?""" + where + " ORDER BY ts DESC", params):
        if ids is not None and tid not in ids:
            continue
        if tid not in out:
            out[tid] = json.loads(raw) | {"id": tid, "observed_at": ts, "stale": now-ts >= TOPIC_TTL}
        elif "previous_at" not in out[tid]:
            prior = json.loads(raw)["metrics"]
            current = out[tid]["metrics"]
            out[tid].update(previous_at=ts, delta={
                k: current[k]-prior[k] if current.get(k) is not None and prior.get(k) is not None
                and current[k] >= prior[k] else None for k in COUNTERS})
    return out


def enrich(conn, now, rows, selected, displayed, keyword):
    evidence = evidence_at(conn, now, selected)
    ids = set()
    for key in displayed:
        row = rows[key]
        if key not in evidence:
            row["typed_at"] = None
            continue
        e = evidence[key]
        row.update(e)
        ids.update(t["id"] for t in e["platform_topics"] if t["id"])
        if keyword:
            row["tag_match_types"] = [kind for kind, field in (("topic", "platform_topics"), ("old_channel", "ordinary_tags"))
                                      if any(normalize(t["name"]) == normalize(keyword) for t in e[field])]
    return {"evidence_coverage": {"typed": len(evidence), "unknown": len(selected)-len(evidence),
                                  "with_topic": sum(bool(e["platform_topics"]) for e in evidence.values()),
                                  "with_mission": sum(e["mission_id"] is not None for e in evidence.values())},
            "topic_cache": list(snapshots(conn, now, ids).values())}


def read_cache(conn, now, bv=None, platform_topic_id=None, limit=24):
    """A missing BV detail is different from a known detail with no platform topic."""
    record = evidence_at(conn, now, {bv}).get(bv) if bv else None
    ids = {platform_topic_id} if platform_topic_id else {
        t["id"] for t in (record or {}).get("platform_topics", []) if t["id"]}
    cache = snapshots(conn, now, ids)
    for tid, topic in cache.items():
        topic["history"] = [{"ts": ts, **json.loads(raw)["metrics"]} for ts, raw in conn.execute(
            """SELECT ts,payload FROM bili_topic_snapshots WHERE topic_id=? AND ts>? AND ts<=?
               ORDER BY ts DESC LIMIT ?""", (tid, now-TAG_TTL, now, limit))]
    return {"as_of": now, "work_id": bv, "evidence": record, "platform_topic_id": platform_topic_id,
            "topics": list(cache.values()), "uncached_ids": sorted(ids-cache.keys())}

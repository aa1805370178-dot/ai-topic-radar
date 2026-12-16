"""Collect tags after chart commits, with one serial public lookup per missing BV."""
import json
from threading import Event
from time import monotonic

import requests

from .adapters.base import Unavailable, valid_id
from .db import DAY, HOUR, now_ts
from .board_topics import TAG_TTL as TAG_AGE, TOPIC_TTL, evidence_at, fetch_topic, store_tags, store_topic


def usable_description(text):
    # The platform frequently uses a lone dash for an absent description.
    return bool(text and text.strip() not in {"", "-", "--", "—", "无"})


def cached_tags(conn, now):
    # Frozen databases from before enrichment are still readable.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bili_board_tags'").fetchone():
        return {}
    result = {}
    for key, ts, raw in conn.execute(
            "SELECT bv,ts,tags FROM bili_board_tags WHERE ts>? AND ts<=? ORDER BY ts", (now-TAG_AGE, now)):
        tags = tuple(json.loads(raw))
        if tags or now-ts < DAY:
            result[key] = ts, tags
    return result


def collect(db, adapter, redact, stop=None, progress=None):
    from .board_flow import read_boards
    stop = stop or Event()
    start = monotonic()
    now = now_ts()
    with db.connect() as conn:
        charts, _, cached, _ = read_boards(conn, "B站", now, 3*HOUR)
        ids = dict.fromkeys(key for lane in charts.values() for key in lane[max(lane)]
                            if valid_id("B站", key))
        known = evidence_at(conn, now, ids)
        fresh = {t[0] for t in conn.execute("SELECT DISTINCT topic_id FROM bili_topic_snapshots WHERE ts>? AND ts<=?",
                                            (now-TOPIC_TTL, now))}
    typed = hasattr(type(adapter), "board_detail")
    # Maintain new arrivals first. Old name-only records cannot tell us the tag type.
    pending = [key for key in ids if key not in cached]
    if typed:
        pending.extend(key for key in ids if key in cached and key not in known)
    stats = {"started_at": now, "total": len(ids), "cached": len(ids)-len(pending),
             "attempts": 0, "success": 0, "empty": 0, "failures": 0, "status": "running",
             "typed": len(known), "topic_attempts": 0, "topic_success": 0, "topic_failures": 0}
    if progress:
        progress(dict(stats))
    failures = 0
    with db.connect(write=True) as conn:
        conn.execute("DELETE FROM bili_tag_evidence WHERE ts<?", (now-TAG_AGE-DAY,))
        conn.execute("DELETE FROM bili_topic_snapshots WHERE ts<?", (now-TAG_AGE-DAY,))
        conn.execute("DELETE FROM bili_board_tags WHERE ts<?", (now-TAG_AGE-DAY,))
        conn.execute("DELETE FROM bili_board_descriptions WHERE ts<?", (now-TAG_AGE-DAY,))
        # Preserve tags previously observed in chart/detail snapshots, with their original timestamps.
        conn.executemany("INSERT OR IGNORE INTO bili_board_tags VALUES(?,?,?)",
                         [(key, stamp, json.dumps(tags, ensure_ascii=False))
                          for key, (stamp, tags) in cached.items() if key in ids and 0 <= now-stamp < TAG_AGE])
    for key in pending:
        if stop.is_set() or (stats["attempts"] and stop.wait(.35)):
            stats["status"] = "stopped"
            break
        if now_ts()-now >= HOUR:
            stats["status"] = "refresh_due"
            break
        stats["attempts"] += 1
        try:
            if typed:
                tags, description, evidence = adapter.board_detail(key)
            else:
                tags, description = adapter.board_tags(key), ""
        except (Unavailable, requests.RequestException, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
            failures += 1
            stats["failures"] += 1
            stats["last_error"] = type(exc).__name__
            if getattr(exc, "blocked", False):
                stats["status"] = "blocked"
                break
            if failures >= 3:
                stats["status"] = "unavailable"
                break
            continue
        clean = [redact(t) for t in tags]
        stamp = now_ts()
        with db.connect(write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO bili_board_tags VALUES(?,?,?)",
                         (key, stamp, json.dumps(clean, ensure_ascii=False)))
            if typed:
                store_tags(conn, key, stamp, evidence, redact)
                known[key] = {"platform_topics": evidence["topics"]}
                stats["typed"] = len(known)
            if usable_description(description):
                conn.execute("INSERT OR IGNORE INTO bili_board_descriptions VALUES(?,?,?)",
                             (key, stamp, redact(description)))
        failures = 0
        stats["success"] += 1
        stats["empty"] += int(not clean)
        if progress and stats["success"] % 25 == 0:
            progress(stats | {"elapsed": round(monotonic()-start, 2)})
    else:
        stats["status"] = "complete"

    # Refresh each distinct platform topic even on a fully cached BV round.
    if stats["status"] == "complete":
        topic_ids = dict.fromkeys(t["id"] for key in ids if key in known
                                  for t in known[key]["platform_topics"] if t["id"])
        stats["topic_count"] = len(topic_ids)
        failures = 0
        for tid in topic_ids:
            if tid in fresh:
                continue
            if stop.wait(.35):
                stats["status"] = "stopped"
                break
            if now_ts() - now >= HOUR:
                stats["status"] = "refresh_due"
                break
            stats["topic_attempts"] += 1
            try:
                data = fetch_topic(adapter, tid)
            except (Unavailable, requests.RequestException, OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                failures += 1
                stats["topic_failures"] += 1
                stats["last_error"] = type(exc).__name__
                if getattr(exc, "blocked", False) or failures >= 3:
                    stats["status"] = "blocked" if getattr(exc, "blocked", False) else "unavailable"
                    break
                continue
            with db.connect(write=True) as conn:
                store_topic(conn, tid, now_ts(), data, redact)
            failures = 0
            stats["topic_success"] += 1
            if progress and stats["topic_success"] % 10 == 0:
                progress(stats | {"elapsed": round(monotonic()-start, 2)})
    return stats | {"elapsed": round(monotonic()-start, 2)}

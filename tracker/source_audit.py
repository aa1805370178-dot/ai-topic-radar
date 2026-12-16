"""Read-only Bilibili controls. Emit aggregate similarities only, never headers, titles or identifiers."""
import argparse
import json
import sqlite3
import time
from contextlib import closing
from collections import defaultdict
from pathlib import Path
from statistics import median

from .adapters.bilibili import Bilibili, PARTITIONS
from .adapters.base import valid_id
from .board_sources import ACCOUNT, GUEST, NATIONAL, overlap, paired_feeds
from .db import DAY, HOUR, DEFAULT_DB, now_ts
from .vault import Vault


def live(adapter, repeats):
    if not adapter.cookie or not adapter.verify_cookie():
        raise ValueError("登录验证未通过")
    previous = {}
    results = []
    for i in range(repeats):
        if i:
            time.sleep(15)
        start = now_ts()
        rows = adapter.board(start, "cookie")
        lists = {label: [row.url for row in rows if row.board == label] for label in [NATIONAL, ACCOUNT, GUEST]}
        if not all(lists.values()):
            raise ValueError("同轮列表不完整")
        charts = adapter._charts(start, "cookie", [(NATIONAL, "ranking/v2",
                                  {"rid": 0, "type": "all", "web_location": "333.934"})])
        lists["全站榜·登录请求"] = [row.url for row in charts]
        if not lists["全站榜·登录请求"]:
            raise ValueError("缺少全站榜对照")
        results.append({"ts": start, "duration_seconds": now_ts()-start,
                        "popular": overlap(lists[ACCOUNT], lists[GUEST]),
                        "national": overlap(lists[NATIONAL], lists["全站榜·登录请求"]),
                        "repeat": {k: overlap(v, lists[k]) for k, v in previous.items()}})
        previous = lists
    return results


def turnover(conn, end):
    """Distinct BVs across observed charts. Compare churn only on complete synchronized rounds."""
    required = {NATIONAL, *("分区榜·"+label for label in PARTITIONS.values())}
    rounds = defaultdict(dict)
    unique = set()
    for board, ts, raw in conn.execute("""SELECT board,ts,items FROM section_samples
        WHERE platform='B站' AND ts>? AND ts<=? AND (board=? OR board LIKE '分区榜·%') ORDER BY ts""",
                                       (end-DAY, end, NATIONAL)):
        if board not in required:
            continue
        keys = {r.get("url", "").partition("/video/")[2].split("?")[0].strip("/") for r in json.loads(raw)}
        ids = {key for key in keys if valid_id("B站", key)}
        unique.update(ids)
        rounds[ts][board] = ids
    seen, last, previous = set(), set(), None
    rates, changes, panels = [], [], []
    for ts, lists in rounds.items():
        if lists.keys() != required or any(len(s) != 100 for s in lists.values()):
            continue
        panel = set.union(*lists.values())
        if previous is not None:
            new = len(panel-seen)
            gap = ts-previous
            rates.append(new*HOUR/gap)
            changes.append({"ts": ts, "seconds": gap, "new": new, "returned": len((panel-last) & seen),
                            "left": len(last-panel), "new_per_hour": round(rates[-1], 2)})
        panels.append((ts, len(panel)))
        seen.update(panel)
        last, previous = panel, ts
    return {"end": end, "observed_unique": len(unique), "complete_rounds": len(panels),
            "first_at": panels[0][0] if panels else None, "last_at": previous,
            "initial": panels[0][1] if panels else None, "complete_unique": len(seen),
            "new": sum(x["new"] for x in changes), "returned": sum(x["returned"] for x in changes),
            "median_new_per_hour": round(median(rates), 2) if rates else None,
            "peak_new_per_hour": round(max(rates), 2) if rates else None, "intervals": changes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--turnover", action="store_true", help="按完整小时榜单批次统计首次出现与回榜的 BV")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--at", type=int, help="截止时间（Unix 秒）")
    mode.add_argument("--live", action="store_true", help="使用已保存的 B站登录验证并采集同轮对照")
    parser.add_argument("--repeats", type=int, choices=range(1, 6), default=2)
    args = parser.parse_args()
    if args.live:
        try:
            with Bilibili(Vault(), None) as adapter:
                result = live(adapter, args.repeats)
        except Exception:
            parser.error("登录验证或同轮采集未完成，未写入数据。")
    else:
        now = args.at if args.at is not None else now_ts()
        with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro", uri=True)) as conn:
            result = turnover(conn, now) if args.turnover else paired_feeds(conn, now-DAY, now)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

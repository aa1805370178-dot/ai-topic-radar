"""Android bridge. All mutable files live in the application's private directory."""
import json
import sqlite3
import time
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import boards
import radar
import sources


def run(data_path, root_path, keywords, token, hourly_search, hhmm, zone_id, offset_seconds, key, group,
        manual, cancelled):
    data = Path(str(data_path))
    data.mkdir(parents=True, exist_ok=True)
    cfg = radar.config()
    try:
        zone = ZoneInfo(str(zone_id))
    except ZoneInfoNotFoundError:
        zone = timezone(timedelta(seconds=int(offset_seconds)))
    cfg.update(local_zone=zone, digest_time=str(hhmm), phone_channel="QQ" if key else "本地",
               qmsg_key=str(key), qmsg_group=str(group))
    queries = str(keywords).splitlines()
    if queries:
        cfg.update(mobile_queries=queries, board_keywords=queries, tikhub_token=str(token),
                   search_requested=manual or hourly_search, recent_only=not manual)
    handle = sources.cancel_request.set(cancelled.get)
    try:
        with ExitStack() as connections:
            db = connections.enter_context(closing(sqlite3.connect(data/"radar.sqlite", timeout=60)))
            db.executescript(radar.SCHEMA + boards.SCHEMA)
            delivery_db = db
            if data != Path(str(root_path)):
                delivery_db = connections.enter_context(closing(sqlite3.connect(Path(str(root_path))/"radar.sqlite", timeout=60)))
                delivery_db.executescript(radar.SCHEMA)
            now = int(time.time())
            if manual:
                if queries:
                    ok, snapshot = radar.search_snapshot(db, cfg, now)
                    if cancelled.get():
                        return "任务已停止"
                    radar.save_report(data/"搜索结果.json", json.dumps(snapshot, ensure_ascii=False))
                else:
                    ok = radar.collect(db, cfg, now)
                radar.save_report(data/"最新简报.md", radar.build_report(db, cfg, now, True))
            else:
                ok = radar.scheduled_step(db, data, cfg, now, delivery_db=delivery_db)
            day = datetime.now(zone).date().isoformat()
            sent = delivery_db.execute("SELECT 1 FROM sent WHERE day=? AND channel='QQ'", (day,)).fetchone()
        if manual and queries:
            if not token:
                return "热榜检查完成，可查看结果和各平台原站入口"
            return "搜索完成，可查看本轮作品和各平台状态"
        if sent:
            return "今日日报已由 QQ 推送服务受理"
        if ok == 0:
            return "本轮数据源未返回有效样本，详见最新简报"
        if not key and (data/"日报"/f"{day}.md").exists():
            return "今日日报已保存到手机"
        if key and not manual and datetime.now(zone).strftime("%H:%M") >= hhmm:
            return "今日日报待受理，将在后续调度重试"
        return "采样完成" if ok else "已检查推送时间"
    except sources.InterruptedJob:
        return "任务已停止"
    finally:
        sources.cancel_request.reset(handle)

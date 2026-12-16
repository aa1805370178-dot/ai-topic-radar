"""Run the same discovery and revisit pipeline in the service and CLI."""
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from itertools import zip_longest

import requests

from .adapters import get_adapter
from .adapters.bilibili import Bilibili
from .adapters.base import Unavailable
from .adapters.public_boards import fetch_public_boards
from .analytics import aggregate_topic, matches, topic_max_gap
from .board_sources import ACCOUNT, GUEST, NATIONAL, eligible
from .clustering import ClusteringBusy, ClusteringUnavailable, ZeroCostTopicEngine
from .db import DAY, HOUR, now_ts
from .sections import BACKGROUND_INTERVAL, CHECK_INTERVAL, bili_attempts, bili_boards
from .vault import VaultError

WINDOWS_TASK = "Lux-AI-Topic-Radar-Tracker"
CRON_MARKER = "# ai-topic-radar-tracker"
DASHBOARD_URL = "http://127.0.0.1:8765"
METADATA_REQUEST_INTERVAL = .75
logger = logging.getLogger(__name__)


def os_schedule():
    windows = os.name == "nt"
    if windows:
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", f"""
            $task = Get-ScheduledTask -TaskName '{WINDOWS_TASK}' -TaskPath '\\' `
                -ErrorVariable trackerProbeError -ErrorAction SilentlyContinue
            if (-not $task) {{
                if ($trackerProbeError -and $trackerProbeError[0].CategoryInfo.Category -ne 'ObjectNotFound') {{ exit 1 }}
                exit 0
            }}
            $info = $task | Get-ScheduledTaskInfo -ErrorAction Stop
            @{{state = [string]$task.State; next_run_at = if ($info.NextRunTime.Year -gt 1900) {{
                ([DateTimeOffset]$info.NextRunTime).ToUnixTimeSeconds()
            }}; last_run_at = if ($info.LastRunTime.Year -gt 2000) {{
                ([DateTimeOffset]$info.LastRunTime).ToUnixTimeSeconds()
            }}; last_result = $info.LastTaskResult}} | ConvertTo-Json -Compress
        """]
    else:
        command = ["crontab", "-l"]
    result = {"kind": "windows" if windows else "cron", "detected": None}
    if windows:
        result["name"] = WINDOWS_TASK
    try:
        probe = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=4,
                               creationflags=subprocess.CREATE_NO_WINDOW if windows else 0)
        if windows and probe.stdout.strip() and probe.returncode == 0:
            result.update(json.loads(probe.stdout), detected=True)
        elif (windows and probe.returncode == 0) or (not windows and probe.returncode == 1
                                                     and "no crontab" in probe.stderr.lower()):
            result["detected"] = False
        elif not windows and probe.returncode == 0:
            schedules = [" ".join(line.split()[:5]) for line in probe.stdout.splitlines()
                         if line.rstrip().endswith(CRON_MARKER) and not line.lstrip().startswith("#")]
            result.update(detected=bool(schedules), expressions=schedules)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return result


class Cancelled(Exception):
    pass


def unchanged(value):
    return value


class Scheduler:
    def __init__(self, db, vault, browser, *, adapter_factory=get_adapter, board_fetch=fetch_public_boards,
                 tick_seconds=60):
        self.db, self.vault, self.browser = db, vault, browser
        self.adapter_factory, self.board_fetch = adapter_factory, board_fetch
        self.tick_seconds = tick_seconds
        self.lock = threading.RLock()
        self.board_lock = threading.Lock()
        self.section_lock = threading.Lock()
        self.bili_lock = threading.Lock()
        self.bili_attempt = {}
        self.sections_checked = 0
        self.next_partition_at = 0
        self.partition_attempt = {}
        self.history_lock = threading.Lock()
        self.history_ready = False
        self.section_task = None
        self.board_cluster_task = None
        self.tag_task = None
        self.tag_checked = 0
        self.tag_status = {}
        self.tag_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="board-tags")
        self.board_cache = (0, {})
        self.stop_event = threading.Event()
        self.clock_stop = threading.Event()
        self.clock_lock = threading.Lock()
        self.tasks, self.pending = {}, {}
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="topic")
        self.cluster_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="semantic")
        self.cluster_pending = set()
        self.maintenance_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="maintenance")
        self.maintenance_due = 0
        self.thread = None
        self.next_check_at = None

    def start(self):
        with self.clock_lock, self.lock:
            if self.thread is None and not self.stop_event.is_set():
                self.clock_stop.clear()
                self.next_check_at = now_ts()
                self.thread = threading.Thread(target=self._loop, name="tracker-clock", daemon=True)
                self.thread.start()

    def refresh_sections(self):
        from .sections import refresh

        with self.section_lock:
            now = now_ts()
            if now - self.sections_checked >= CHECK_INTERVAL or now >= self.next_partition_at:
                refresh(self, now)
                self.sections_checked = now_ts()
                self._after_boards(now)

    def _after_boards(self, now):
        if self.thread is not None:
            with self.db.connect() as conn:
                enabled = conn.execute("SELECT 1 FROM section_groups WHERE id=1").fetchone()
                fresh = conn.execute("SELECT 1 FROM bili_reference WHERE ts=?", (now,)).fetchone()
            blocked = self.bili_attempt.get("status") in ("blocked", "running") or self.bili_attempt.get("uploads_blocked")
            if (fresh or now - self.tag_checked >= HOUR) and not blocked:
                self._queue_tags(now)
            if fresh or enabled or self.board_cluster_task is not None:
                from .board_clusters import view
                if fresh or view(self.db, limit=0)["status"] != "ready":
                    self.group_boards()

    def queue_board_terms(self, stamp):
        # The reference is committed first. A vocabulary failure cannot roll back rankings.
        if not self.stop_event.is_set():
            self.maintenance_pool.submit(self._collect_board_terms, stamp)

    def _collect_board_terms(self, stamp):
        from .board_terms import collect
        try:
            collect(self.db, stamp)
        except Exception as exc:
            logger.warning("榜单词库更新失败 (%s)", type(exc).__name__)

    def _queue_tags(self, now):
        with self.lock:
            if self.stop_event.is_set() or self.tag_checked == now or (self.tag_task and not self.tag_task.done()):
                return
            if self.tag_status.get("status") in ("blocked", "unavailable") and now-self.tag_checked < HOUR:
                return
            self.tag_checked = now
            self.tag_status = {"status": "queued", "started_at": now}
            self.tag_task = self.tag_pool.submit(self._collect_tags)

    def _collect_tags(self):
        from .board_tags import collect

        def progress(info):
            with self.lock:
                self.tag_status = info

        try:
            with self.adapter_factory("B站", self.vault, self.browser) as adapter:
                result = collect(self.db, adapter, self.vault.redactor(), self.stop_event, progress)
        except Exception as exc:
            logger.warning("榜单标签采集异常 (%s)", type(exc).__name__)
            result = self.tag_status | {"status": "unavailable", "started_at": self.tag_checked,
                                        "error": type(exc).__name__}
        progress(result)

    def group_boards(self):
        from .board_clusters import compute
        with self.lock:
            if not self.board_cluster_task or self.board_cluster_task.done():
                self.board_cluster_task = self.cluster_pool.submit(compute, self.db)

    def _loop(self):
        while not self.clock_stop.is_set():
            with self.lock:
                self.next_check_at = now_ts()+self.tick_seconds
            try:
                self.schedule_maintenance()
                self.trigger_all(force=False)
                if ((now_ts() - self.sections_checked >= BACKGROUND_INTERVAL or now_ts() >= self.next_partition_at)
                        and (self.section_task is None or self.section_task.done())
                        and (self.sections_checked or any(t["status"] == "active" for t in self.db.topics()))):
                    self.section_task = self.maintenance_pool.submit(self.refresh_sections)
            except Exception:
                # A temporary filesystem or SQLite error should not stop scheduled checks.
                pass
            self.clock_stop.wait(self.tick_seconds)

    def pause(self):
        with self.clock_lock:
            self.clock_stop.set()
            if self.thread:
                self.thread.join()
            with self.lock:
                self.thread = None
                self.next_check_at = None

    def stop(self):
        self.stop_event.set()
        self.pause()
        self.pool.shutdown(wait=True)
        self.cluster_pool.shutdown(wait=True)
        self.maintenance_pool.shutdown(wait=True)
        self.tag_pool.shutdown(wait=True)

    def schedule_maintenance(self):
        with self.lock:
            now = now_ts()
            if now < self.maintenance_due or self.stop_event.is_set():
                return
            self.maintenance_due = now + HOUR
            self.maintenance_pool.submit(self._maintain)

    def _maintain(self):
        try:
            stats = self.db.maintain(only_if_due=True)
            if stats is not None:
                with self.lock:
                    self.maintenance_due = now_ts() + DAY
        except Exception:
            logger.warning("Scheduled SQLite maintenance failed")

    def refresh_clusters(self, topic_id):
        with self.lock:
            if topic_id not in self.cluster_pending and not self.stop_event.is_set():
                self.cluster_pending.add(topic_id)
                self.cluster_pool.submit(self._cluster, topic_id)

    def _cluster(self, topic_id):
        try:
            engine = ZeroCostTopicEngine(self.db)
            with self.db.connect() as conn:
                state = conn.execute("SELECT * FROM topic_cluster_state WHERE topic_id=?", (topic_id,)).fetchone()
                works = conn.execute("SELECT COUNT(*) FROM topic_works WHERE topic_id=?", (topic_id,)).fetchone()[0]
            if works >= engine.min_cluster_size and (state is None or state["clustered_at"] + HOUR <= now_ts()):
                engine.run(topic_id, prefer_gpu_qwen=None,
                           window_hours=state["window_hours"] if state else 72)
        except (ClusteringBusy, ClusteringUnavailable, LookupError):
            pass
        except Exception as exc:
            logger.warning("Scheduled semantic clustering failed (%s)", type(exc).__name__)
        finally:
            with self.lock:
                self.cluster_pending.discard(topic_id)

    def status(self):
        with self.lock:
            return {"running": bool(self.thread and self.thread.is_alive()), "next_check_at": self.next_check_at,
                    "active_tasks": [dict(self.tasks[key]) for key in self.pending.values()]}

    def schedule_status(self, limit_runs=10):
        state = self.status()
        now = now_ts()
        known = {task["topic_id"] for task in state["active_tasks"]}
        with self.db.connect() as conn:
            latest, hourly = bili_attempts(conn)
            leases = conn.execute("SELECT topic_id,expires_at FROM tracker_schedule WHERE expires_at>?", (now,))
            state["active_tasks"].extend(dict(row) | {"state": "running", "source": "other_process"}
                                         for row in leases if row["topic_id"] not in known)
        fields = ("id", "topic_id", "platform", "stage", "started_at", "finished_at", "ok",
                  "items_found", "items_sampled")
        runs = [{field: row[field] for field in fields} for row in self.db.runs(limit_runs)]
        topics = [{"topic_id": topic["id"], "name": topic["name"], "status": topic["status"],
                   "interval_minutes": topic["interval_minutes"], "discover_every_n": topic["discover_every_n"],
                   "last_sampled_at": topic["last_sampled_at"],
                   "next_due_at": (max(now, topic["last_sampled_at"] + 60 * topic["interval_minutes"])
                                   if topic["status"] == "active" else None)}
                  for topic in self.db.topics()]
        return state | {"bili_attempt": latest, "partition_attempt": hourly,
                        "board_tags": dict(self.tag_status), "active_topics": sum(topic["status"] == "active" for topic in topics),
                        "topic_intervals": topics, "recent_runs": runs, "dashboard_url": DASHBOARD_URL,
                        "os_schedule": os_schedule()}

    def task(self, task_id):
        with self.lock:
            return dict(self.tasks[task_id]) if task_id in self.tasks else None

    def trigger(self, topic_id, *, force=True):
        with self.lock:
            if topic_id in self.pending:
                return self.task(self.pending[topic_id])
            task_id = uuid.uuid4().hex
            task = {"task_id": task_id, "topic_id": topic_id, "state": "queued", "started_at": None,
                    "finished_at": None, "message": "等待采样"}
            self.tasks[task_id] = task
            self.pending[topic_id] = task_id
            self.pool.submit(self._run, task_id, topic_id, force)
            return dict(task)

    def trigger_all(self, *, force=True):
        now = now_ts()
        return [self.trigger(topic["id"], force=force) for topic in self.db.topics()
                if topic["status"] == "active" and
                (force or topic["last_sampled_at"]+topic["interval_minutes"]*60 <= now)]

    def enrich_metadata(self, topic_id, limit):
        platform = "B站"
        rows = self.db.metadata_backfill_queue(topic_id, platform, limit)
        result = {"topic_id": topic_id, "platform": platform, "selected": len(rows), "attempted": 0,
                  "enriched": 0, "with_tags": 0, "unavailable": 0, "stopped_reason": ""}
        try:
            redact = self.vault.redactor()
        except VaultError:
            redact = unchanged
        with self.adapter_factory(platform, self.vault, self.browser) as adapter:
            channel = "cookie" if adapter.cookie else "public_api"
            for index, row in enumerate(rows):
                if index and self.stop_event.wait(METADATA_REQUEST_INTERVAL):
                    break
                result["attempted"] += 1
                try:
                    item = self._clean(adapter.detail(row, channel), redact)
                except Unavailable as exc:
                    result["unavailable"] += 1
                    if exc.blocked:
                        result["stopped_reason"] = str(exc)
                        break
                    continue
                except (requests.RequestException, OSError):
                    result["unavailable"] += 1
                    result["stopped_reason"] = "B站连接失败或超时"
                    break
                except (ValueError, KeyError, TypeError, AttributeError):
                    result["unavailable"] += 1
                    continue
                with self.db.connect(write=True) as conn:
                    if conn.execute("SELECT 1 FROM topic_works WHERE topic_id=? AND platform=? AND work_id=?",
                                    (topic_id, platform, row["work_id"])).fetchone():
                        if self.db.store_semantic_metadata(conn, item):
                            result["enriched"] += 1
                            result["with_tags"] += bool(item.tags)
        return result

    def wait(self, tasks):
        while True:
            states = [self.task(task["task_id"]) or (task | {"state": "expired", "finished_at": now_ts()})
                      for task in tasks]
            if all(task["finished_at"] is not None for task in states):
                return states
            time.sleep(.1)

    def _update(self, task_id, **values):
        with self.lock:
            self.tasks[task_id].update(values)

    def _check(self, lost_claim):
        if self.stop_event.is_set() or lost_claim.is_set():
            raise Cancelled

    def _heartbeat(self, topic_id, task_id, done, lost):
        while not done.wait(30):
            try:
                if self.db.renew(topic_id, task_id):
                    continue
            except Exception:
                pass
            lost.set()
            return

    def _run(self, task_id, topic_id, force):
        claimed, completed, discovered = False, False, False
        done, lost = threading.Event(), threading.Event()
        state, message = "skipped", "该话题正在采集、已删除或未到采样时间"
        heartbeat = None
        start = now_ts()
        try:
            self._check(lost)
            topic = self.db.claim(topic_id, task_id, start, force=force)
            if topic is None:
                return
            claimed = True
            heartbeat = threading.Thread(target=self._heartbeat, args=(topic_id, task_id, done, lost), daemon=True)
            heartbeat.start()
            self._update(task_id, state="running", started_at=start, message="正在回访作品、发现新作与读取榜单")
            keywords = topic["keywords"]
            if len(keywords) > 5:
                pos = (topic["schedule_round"] // topic["discover_every_n"] * 5) % len(keywords)
                topic["search_keywords"] = (keywords[pos:]+keywords[:pos])[:5]
            with ThreadPoolExecutor(max_workers=len(topic["platforms"]), thread_name_prefix="platform") as pool:
                futures = [pool.submit(self._platform, topic, platform, lost) for platform in topic["platforms"]]
                results = [future.result() for future in futures]
            discovered = topic["discover"]
            self._check(lost)
            self._update(task_id, message="正在更新话题曲线")
            earliest = min((result[2] for result in results if result[2] is not None), default=start)
            self._aggregate(topic_id, start, lost, earliest)
            found = sum(result[0] for result in results)
            sampled = sum(result[1] for result in results)
            state, message = "completed", f"发现 {found} 条，记录 {sampled} 条作品采样"
            completed = True
        except Cancelled:
            state, message = "cancelled", "采样已停止"
        except Exception:
            state, message = "failed", "采样未完成，请查看采集日志"
            if claimed:
                try:
                    self.db.log_run(topic_id, "全部", "aggregate", "sqlite", start, False, 0, 0, "", "采样轮次异常")
                except Exception:
                    pass
        finally:
            done.set()
            if heartbeat:
                heartbeat.join()
            try:
                if claimed:
                    self.db.finish(topic_id, task_id, now_ts(), completed=completed, discovered=discovered)
            except Exception:
                state, message = "failed", "采样状态无法写入数据库"
            if completed and state == "completed":
                self.refresh_clusters(topic_id)
            with self.lock:
                self._update(task_id, state=state, message=message, finished_at=now_ts())
                self.pending.pop(topic_id, None)
                # Move completed entries to the end so same-second finishes preserve completion order.
                self.tasks[task_id] = self.tasks.pop(task_id)
                finished = [key for key, task in self.tasks.items() if task["finished_at"] is not None]
                for key in finished[:-100]:
                    del self.tasks[key]

    def _aggregate(self, topic_id, start, lost, earliest):
        from .db import topic_row

        with self.db.connect(write=True) as conn:
            self._check(lost)
            topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
            if topic is None:
                raise Cancelled
            # A new observation can backfill buckets before the previous round.
            count = aggregate_topic(conn, topic, max(0, min(start-topic_max_gap(topic), earliest)))
        self.db.log_run(topic_id, "全部", "aggregate", "sqlite", start, True, count, 0, "", f"更新 {count} 个小时／日桶")

    def _platform(self, topic, platform, lost):
        start = now_ts()
        try:
            redact = self.vault.redactor()
        except VaultError:
            redact = unchanged
        def record_failure(stage, started, exc):
            # Keep error details bounded. Exceptions can include sensitive request data.
            reason = "平台采集异常"
            if isinstance(exc, sqlite3.Error):
                reason = "本地数据库写入失败" + ("，数据库繁忙" if getattr(exc, "sqlite_errorcode", 0)
                                        in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) else "")
            elif isinstance(exc, (requests.RequestException, OSError)):
                reason = "来源连接失败"
            self.db.log_run(topic["id"], platform, stage, "unavailable", started, False, 0, 0, "", reason)

        stage = "board"
        try:
            with self.adapter_factory(platform, self.vault, self.browser) as adapter:
                try:
                    self._board(topic, platform, adapter, lost, redact)
                except Cancelled:
                    raise
                except Exception as exc:
                    record_failure(stage, start, exc)
                self._check(lost)
                stage, start = "resample", now_ts()
                seen, sampled = self._resample(topic, platform, adapter, lost, redact)
                found = 0
                earliest = None
                if topic["discover"]:
                    stage, start = "discover", now_ts()
                    found, added, earliest = self._discover(topic, platform, adapter, seen, lost, redact)
                    sampled += added
                return found, sampled, earliest
        except Cancelled:
            raise
        except Exception as exc:
            record_failure(stage, start, exc)
            return 0, 0, None

    def _board(self, topic, platform, adapter, lost, redact):
        started = now_ts()
        self._check(lost)
        shared = isinstance(adapter, Bilibili)
        if shared:
            response = bili_boards(self, adapter, started, redact, subscription=True)
            if response.adapter != "cache" and self.partition_attempt.get("ts") == started:
                self._after_boards(started)
        else:
            response = adapter.collect("board", started)
        items, provider = response.items, response.adapter
        notes = list(response.notes)
        if not items and platform != "B站":
            with self.board_lock:
                stamp, data = self.board_cache
                if started-stamp >= 60:
                    try:
                        data = self.board_fetch(started)
                    except Exception:
                        data = {}
                    self.board_cache = now_ts(), data
            items, note = data.get(platform, ([], "公开热榜暂时不可用"))
            notes.append(note)
            provider = "public_boards"
        self._check(lost)
        if shared:
            adapter.national_titles = [item.title for item in items if item.board == NATIONAL]
        if items and shared:
            # A topic records the original observation, never a new section sample.
            with self.db.connect(write=True) as conn:
                self.db._store_boards(conn, items)
        elif items:
            self.db.save_boards([replace(item, title=redact(item.title), category=redact(item.category),
                                         tags=tuple(redact(t) for t in item.tags))
                                 for item in items])
        ranked = [r for r in items if eligible(platform, r.board)]
        matched = sum(matches(item.title, topic) for item in ranked)
        if items:
            notes.append(f"榜单命中 {matched}/{len(ranked)}")
            counts = Counter(r.board for r in items)
            notes.extend(f"{label} {n} 条" for label, n in counts.items())
            if platform == "B站" and provider in ("public", "public+cookie"):
                if NATIONAL not in counts:
                    notes.append("全站榜缺失")
                if GUEST not in counts:
                    notes.append("访客列表缺失")
                if provider == "public+cookie" and ACCOUNT not in counts:
                    notes.append("登录请求列表缺失")
                    provider = "public"
        self._log(topic["id"], platform, "board", started, provider, bool(ranked), matched, 0, notes)

    def _resample(self, topic, platform, adapter, lost, redact):
        started = now_ts()
        token = topic["id"]
        queues = self.db.resampling_queue(token, platform, started)
        # Every tier gets a chance early in the round, even if the hot queue is large.
        rows = [item for group in zip_longest(*queues.values()) for item in group if item]
        seen = set()
        adapters, notes = Counter(), Counter()
        for row in rows:
            self._check(lost)
            key = row["work_id"]
            result = adapter.collect("resample", row)
            notes.update(result.notes)
            self._check(lost)
            ts = now_ts()
            with self.db.connect(write=True) as conn:
                sampled = False
                if result.items:
                    item = result.items[0]
                    self.db.attach(conn, token, self._clean(replace(item, work_id=key), redact), ts)
                    sampled = self.db.store_metric(conn, platform, key, ts, item.metrics, result.adapter)
                self.db.record_attempt(conn, token, platform, key, ts, sampled)
            if sampled:
                seen.add(key)
                adapters[result.adapter] += 1
            self.stop_event.wait(.08)
        detail = [f"{name} {len(queue)}" for name, queue in queues.items() if queue]
        detail.extend(note if count == 1 else f"{note} ×{count}" for note, count in notes.most_common(5))
        if not rows:
            detail.append("本轮没有到期作品")
        provider = "+".join(adapters) or ("unavailable" if rows else "queue")
        self._log(token, platform, "resample", started, provider, not rows or bool(seen), len(rows), len(seen), detail)
        return seen, len(seen)

    def _discover(self, topic, platform, adapter, seen, lost, redact):
        started = now_ts()
        self._check(lost)
        result = adapter.collect("discover", topic)
        self._check(lost)
        added, sampled, earliest = 0, 0, None
        ts = now_ts()
        with self.db.connect(write=True) as conn:
            for item in result.items:
                if not matches(f"{item.title} {item.description}", topic):
                    continue
                existing = conn.execute("""SELECT 1 FROM topic_works WHERE topic_id=? AND platform=? AND work_id=?""",
                                        (topic["id"], platform, item.work_id)).fetchone()
                if existing is None:
                    old = conn.execute("SELECT MIN(ts) FROM work_metrics WHERE platform=? AND work_id=?",
                                       (platform, item.work_id)).fetchone()[0]
                    if old is not None:
                        earliest = old if earliest is None else min(old, earliest)
                self.db.attach(conn, topic["id"], self._clean(item, redact), ts)
                added += existing is None
                if item.work_id not in seen and self.db.store_metric(conn, platform, item.work_id, ts,
                                                                    item.metrics, result.adapter):
                    self.db.record_attempt(conn, topic["id"], platform, item.work_id, ts, True)
                    sampled += 1
            enrolled = 0
            if platform == "B站" and topic.get("status") == "active":
                from .trend_evidence import enroll_board_hits
                enrolled = enroll_board_hits(self.db, conn, topic, ts)
                added += enrolled
        notes = list(result.notes)
        if enrolled:
            notes.append(f"榜单补入回访队列 {enrolled} 条")
        if not result.items and platform != "B站":
            notes.append("作品发现不可用时仍记录公开热榜")
        self._log(topic["id"], platform, "discover", started, result.adapter, result.ok, added, sampled, notes)
        return added, sampled, earliest

    @staticmethod
    def _clean(item, redact):
        return replace(item, title=redact(item.title), author=redact(item.author), url=redact(item.url),
                       description=redact(item.description), tags=tuple(map(redact, item.tags)))

    def _log(self, topic_id, platform, stage, start, provider, ok, found, sampled, notes):
        auth = "凭证通道" if any(p in provider.split("+") for p in ("cookie", "browser", "open_api", "tikhub")) else "公开或降级"
        self.db.log_run(topic_id, platform, stage, provider, start, ok, found, sampled, auth, "；".join(notes)[:500])

"""Long-term storage. Legacy tables are only read by this module."""
import json
import math
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from . import DATA_DIR, METRICS, PLATFORMS, ROOT, engagement

DEFAULT_DB = DATA_DIR / "radar.sqlite"
# Topic saves may have to wait for a sampling or maintenance transaction.
TOPIC_SAVE_TIMEOUT = 60
HOUR = 3600
DAY = 24 * HOUR
TIER_INTERVALS = {"warm": 5 * HOUR, "cold": DAY}
TIER_BUDGETS = {"warm": 24, "cold": 12}

SCHEMA = """
CREATE TABLE IF NOT EXISTS tracker_migrations (name TEXT PRIMARY KEY);

CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    keywords_json TEXT NOT NULL,          -- JSON 数组：搜索与匹配关键词
    exclude_json TEXT NOT NULL DEFAULT '[]',
    platforms_json TEXT NOT NULL,         -- JSON 数组：["B站","微博","抖音","小红书"]
    status TEXT NOT NULL DEFAULT 'active',-- active | paused | archived
    interval_minutes INTEGER NOT NULL DEFAULT 60,
    discover_every_n INTEGER NOT NULL DEFAULT 2, -- 每 N 轮执行一次发现，其余轮次专注回访
    notes TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_discovered_at INTEGER NOT NULL DEFAULT 0,
    last_sampled_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS topic_works (
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    work_id TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'discovery', -- discovery | board | manual_pin | legacy_import
    pinned INTEGER NOT NULL DEFAULT 0,
    tracking_tier TEXT NOT NULL DEFAULT 'hot', -- hot | warm | cold | stopped
    added_at INTEGER NOT NULL,
    last_tracked_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (topic_id, platform, work_id)
);
CREATE INDEX IF NOT EXISTS idx_topic_works_tier ON topic_works(topic_id, tracking_tier, last_tracked_at);

CREATE TABLE IF NOT EXISTS topic_analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    range_key TEXT NOT NULL DEFAULT '24h',
    provider TEXT NOT NULL,
    command_label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running', -- running | completed | failed
    prompt_preview TEXT NOT NULL DEFAULT '',
    markdown TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    finished_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_topic_analyses_topic ON topic_analyses(topic_id, created_at DESC);

CREATE TABLE IF NOT EXISTS work_metrics (
    platform TEXT NOT NULL,
    work_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    views INTEGER,
    likes INTEGER,
    comments INTEGER,
    shares INTEGER,
    collects INTEGER,
    danmaku INTEGER,
    engagement REAL,
    raw_source TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, work_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_work_metrics_ts ON work_metrics(ts);
CREATE INDEX IF NOT EXISTS idx_work_metrics_work ON work_metrics(platform, work_id, ts);
"""

TIMESERIES_TABLE = """
CREATE TABLE IF NOT EXISTS topic_timeseries (
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    bucket_ts INTEGER NOT NULL,
    granularity TEXT NOT NULL DEFAULT 'hour' CHECK (granularity IN ('hour','day')),
    tracked_works INTEGER NOT NULL DEFAULT 0,
    new_works INTEGER NOT NULL DEFAULT 0,
    active_authors INTEGER NOT NULL DEFAULT 0,
    top_author_share REAL NOT NULL DEFAULT 0,
    total_views INTEGER NOT NULL DEFAULT 0,
    total_likes INTEGER NOT NULL DEFAULT 0,
    total_comments INTEGER NOT NULL DEFAULT 0,
    total_shares INTEGER NOT NULL DEFAULT 0,
    total_collects INTEGER NOT NULL DEFAULT 0,
    total_engagement REAL NOT NULL DEFAULT 0,
    delta_views REAL NOT NULL DEFAULT 0,
    delta_likes REAL NOT NULL DEFAULT 0,
    delta_comments REAL NOT NULL DEFAULT 0,
    delta_shares REAL NOT NULL DEFAULT 0,
    delta_collects REAL NOT NULL DEFAULT 0,
    delta_engagement REAL NOT NULL DEFAULT 0,
    board_best_rank INTEGER,
    board_max_heat INTEGER,
    normalized_index REAL,
    coverage INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (topic_id, granularity, platform, bucket_ts)
)
"""

SCHEMA += """
CREATE TABLE IF NOT EXISTS bili_reference (
    ts INTEGER PRIMARY KEY, items TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bili_board_tags (
    bv TEXT NOT NULL, ts INTEGER NOT NULL, tags TEXT NOT NULL, PRIMARY KEY (bv, ts)
);
CREATE INDEX IF NOT EXISTS idx_bili_board_tags_ts ON bili_board_tags(ts);
CREATE TABLE IF NOT EXISTS bili_board_descriptions (
    bv TEXT NOT NULL, ts INTEGER NOT NULL, description TEXT NOT NULL, PRIMARY KEY (bv, ts)
);
CREATE TABLE IF NOT EXISTS bili_chart_attempts (
    ts INTEGER PRIMARY KEY, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bili_term_works (
    bv TEXT PRIMARY KEY, creator TEXT NOT NULL, title TEXT NOT NULL, first_ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bili_term_first ON bili_term_works(first_ts);
CREATE TABLE IF NOT EXISTS bili_term_candidates (
    keyword TEXT NOT NULL, term TEXT NOT NULL, first_ts INTEGER NOT NULL, evidence TEXT NOT NULL,
    PRIMARY KEY (keyword,term)
);
CREATE TABLE IF NOT EXISTS bili_term_verified (
    keyword TEXT NOT NULL, term TEXT NOT NULL, first_ts INTEGER NOT NULL, evidence TEXT NOT NULL,
    verified_ts INTEGER NOT NULL, PRIMARY KEY (keyword,term)
);
CREATE TABLE IF NOT EXISTS bili_term_state (
    id INTEGER PRIMARY KEY CHECK(id=1), ts INTEGER NOT NULL, stats TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bili_tag_evidence (
    bv TEXT NOT NULL, ts INTEGER NOT NULL, topics TEXT NOT NULL, ordinary TEXT NOT NULL, mission_id INTEGER,
    PRIMARY KEY (bv, ts)
);
CREATE INDEX IF NOT EXISTS idx_bili_evidence_ts ON bili_tag_evidence(ts);
CREATE TABLE IF NOT EXISTS bili_topic_snapshots (
    topic_id INTEGER NOT NULL, ts INTEGER NOT NULL, payload TEXT NOT NULL,
    PRIMARY KEY (topic_id, ts)
);
CREATE INDEX IF NOT EXISTS idx_bili_topic_ts ON bili_topic_snapshots(ts);
CREATE TABLE IF NOT EXISTS section_vectors (
    model TEXT NOT NULL, digest TEXT NOT NULL, vector BLOB NOT NULL,
    PRIMARY KEY (model, digest)
);
CREATE TABLE IF NOT EXISTS section_groups (
    id INTEGER PRIMARY KEY CHECK(id=1), signature TEXT NOT NULL, ts INTEGER NOT NULL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS section_samples (
    platform TEXT NOT NULL, board TEXT NOT NULL, ts INTEGER NOT NULL, items TEXT NOT NULL,
    PRIMARY KEY(platform, board, ts)
);
CREATE INDEX IF NOT EXISTS idx_section_samples_ts ON section_samples(ts);
CREATE TABLE IF NOT EXISTS section_history (
    platform TEXT NOT NULL, hour INTEGER NOT NULL, ts INTEGER NOT NULL,
    scores TEXT NOT NULL, PRIMARY KEY(platform, hour)
);
CREATE TABLE IF NOT EXISTS section_boards (
    platform TEXT PRIMARY KEY,
    ts INTEGER NOT NULL,
    items TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS board_snapshots (
    platform TEXT NOT NULL,
    board TEXT NOT NULL DEFAULT '主榜',
    ts INTEGER NOT NULL,
    title TEXT NOT NULL,
    rank INTEGER NOT NULL,
    heat INTEGER,
    url TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, board, ts, title)
);
CREATE INDEX IF NOT EXISTS idx_board_snapshots_ts ON board_snapshots(platform, ts);

CREATE TABLE IF NOT EXISTS collector_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER,
    platform TEXT NOT NULL,
    stage TEXT NOT NULL,                  -- discover | resample | board | aggregate | ingest
    adapter TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    finished_at INTEGER NOT NULL,
    ok INTEGER NOT NULL,
    items_found INTEGER NOT NULL DEFAULT 0,
    items_sampled INTEGER NOT NULL DEFAULT 0,
    auth_status TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_collector_runs_time ON collector_runs(started_at DESC);
CREATE TABLE IF NOT EXISTS tracked_works (
    platform TEXT NOT NULL, work_id TEXT NOT NULL, author TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL, url TEXT NOT NULL, published INTEGER NOT NULL DEFAULT 0,
    first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, locator TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, work_id)
);
CREATE TABLE IF NOT EXISTS tracker_attempts (
    topic_id INTEGER NOT NULL, platform TEXT NOT NULL, work_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    PRIMARY KEY (topic_id, platform, work_id),
    FOREIGN KEY (topic_id, platform, work_id) REFERENCES topic_works ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS tracker_schedule (
    topic_id INTEGER PRIMARY KEY REFERENCES topics(id) ON DELETE CASCADE,
    rounds INTEGER NOT NULL DEFAULT 0, last_discovery_round INTEGER NOT NULL DEFAULT 0,
    token TEXT, expires_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS work_semantic_metadata (
    platform TEXT NOT NULL, work_id TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', tags_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (platform, work_id),
    FOREIGN KEY (platform, work_id) REFERENCES tracked_works ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS work_embeddings (
    platform TEXT NOT NULL, work_id TEXT NOT NULL, model_name TEXT NOT NULL,
    author_id TEXT NOT NULL, clean_title TEXT NOT NULL, doc_text TEXT NOT NULL,
    vector BLOB NOT NULL, dim INTEGER NOT NULL, sampled_at INTEGER NOT NULL,
    PRIMARY KEY (platform, work_id, model_name)
);
CREATE TABLE IF NOT EXISTS discovered_clusters (
    cluster_id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    model_name TEXT NOT NULL, keywords_json TEXT NOT NULL, display_title TEXT NOT NULL,
    macro_group INTEGER NOT NULL DEFAULT 0, macro_label TEXT NOT NULL DEFAULT '',
    centroid BLOB NOT NULL, dim INTEGER NOT NULL, cohesion_score REAL NOT NULL,
    work_count INTEGER NOT NULL DEFAULT 0, unique_authors INTEGER NOT NULL DEFAULT 0,
    spike_ratio REAL NOT NULL DEFAULT 1.0, leading_platform TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active', first_seen INTEGER NOT NULL, last_active INTEGER NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_discovered_clusters_topic ON discovered_clusters(topic_id,status,model_name);
CREATE TABLE IF NOT EXISTS cluster_members (
    topic_id INTEGER NOT NULL, platform TEXT NOT NULL, work_id TEXT NOT NULL,
    cluster_id INTEGER NOT NULL DEFAULT -1, similarity REAL DEFAULT 0, updated_at INTEGER NOT NULL,
    PRIMARY KEY (topic_id, platform, work_id),
    FOREIGN KEY (topic_id, platform, work_id) REFERENCES topic_works ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_cluster_members_cluster ON cluster_members(topic_id,cluster_id);
CREATE TABLE IF NOT EXISTS event_runs (
    run_id INTEGER PRIMARY KEY, topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    ts INTEGER NOT NULL, model TEXT NOT NULL, version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_runs_topic ON event_runs(topic_id,ts,run_id);
CREATE TABLE IF NOT EXISTS event_snapshots (
    run_id INTEGER NOT NULL REFERENCES event_runs(run_id) ON DELETE CASCADE,
    event_id INTEGER NOT NULL, title TEXT NOT NULL, keywords TEXT NOT NULL, macro_group INTEGER NOT NULL,
    members TEXT NOT NULL, metrics TEXT NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY(run_id,event_id)
);
CREATE INDEX IF NOT EXISTS idx_event_snapshots_event ON event_snapshots(event_id,run_id);
CREATE TABLE IF NOT EXISTS event_links (
    run_id INTEGER NOT NULL REFERENCES event_runs(run_id) ON DELETE CASCADE,
    parent_run INTEGER NOT NULL REFERENCES event_runs(run_id) ON DELETE CASCADE,
    parent INTEGER NOT NULL, child INTEGER NOT NULL, kind TEXT NOT NULL,
    shared INTEGER NOT NULL, cosine REAL,
    PRIMARY KEY(run_id,parent,child,kind)
);
CREATE INDEX IF NOT EXISTS idx_event_links_parent ON event_links(parent,parent_run);
CREATE TABLE IF NOT EXISTS cluster_timeseries (
    cluster_id INTEGER NOT NULL REFERENCES discovered_clusters(cluster_id) ON DELETE CASCADE,
    bucket_ts INTEGER NOT NULL, delta_engagement REAL NOT NULL DEFAULT 0,
    delta_views REAL NOT NULL DEFAULT 0, delta_comments REAL NOT NULL DEFAULT 0,
    normalized_index REAL NOT NULL DEFAULT 0, active_authors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (cluster_id, bucket_ts)
);
CREATE TABLE IF NOT EXISTS macro_timeseries (
    topic_id INTEGER NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
    macro_group INTEGER NOT NULL, bucket_ts INTEGER NOT NULL,
    delta_engagement REAL NOT NULL DEFAULT 0, delta_views REAL NOT NULL DEFAULT 0,
    delta_comments REAL NOT NULL DEFAULT 0, normalized_index REAL NOT NULL DEFAULT 0,
    active_authors INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (topic_id, macro_group, bucket_ts)
);
CREATE TABLE IF NOT EXISTS topic_cluster_state (
    topic_id INTEGER PRIMARY KEY REFERENCES topics(id) ON DELETE CASCADE,
    clustered_at INTEGER NOT NULL, engine TEXT NOT NULL, model_name TEXT NOT NULL,
    window_start INTEGER NOT NULL, window_hours INTEGER NOT NULL,
    guidance TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS tracker_clustering (
    id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL, expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tracker_maintenance (
    id INTEGER PRIMARY KEY CHECK(id=1), last_started_at INTEGER NOT NULL,
    last_finished_at INTEGER NOT NULL DEFAULT 0, compacted_before INTEGER NOT NULL DEFAULT 0,
    stats_json TEXT, error TEXT
);
"""


def now_ts():
    return int(time.time())


def safe_url(value):
    """Store a display URL without query credentials, fragments or user information."""
    try:
        uri = urlsplit(value or "")
        if uri.scheme in ("http", "https") and uri.hostname and uri.username is None and uri.password is None:
            return urlunsplit((uri.scheme, uri.netloc.lower(), uri.path, "", ""))
    except ValueError:
        pass
    return ""


def topic_row(row):
    if row is None:
        return None
    result = dict(row)
    for key in ("keywords", "exclude", "platforms"):
        result[key] = json.loads(result.pop(key + "_json"))
    return result


def maintenance_status(conn):
    row = conn.execute("""SELECT last_started_at,last_finished_at,stats_json,error
        FROM tracker_maintenance WHERE id=1""").fetchone()
    if row is None:
        return {"state": "idle", "last_started_at": None, "last_finished_at": None, "stats": None, "error": None}
    started, finished, stats, error = row
    running = started > finished and now_ts() - started < HOUR
    return {"state": "running" if running else ("failed" if error or started > finished else "completed"),
            "last_started_at": started, "last_finished_at": finished or None,
            "stats": json.loads(stats) if stats else None,
            "error": error or ("维护任务中断" if started > finished and not running else None)}


def run_maintenance(conn, *, run_retention_days=30, max_runs=2000, compact_metrics_after_days=30,
                    only_if_due=False):
    """Maintain an initialized database using a dedicated connection with no open transaction."""
    if min(run_retention_days, max_runs, compact_metrics_after_days) < 0 or conn.in_transaction:
        raise ValueError("维护需要空闲连接和非负保留参数")
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    wal_path = db_path + "-wal" if db_path else ""

    def size(path):
        try:
            return Path(path).stat().st_size if path else 0
        except FileNotFoundError:
            return 0

    started = now_ts()
    cutoff = (started - compact_metrics_after_days * DAY) // DAY * DAY
    before = size(db_path)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = maintenance_status(conn)
        if current["state"] == "running" or (only_if_due and current["last_started_at"] is not None
                                             and started - current["last_started_at"] < DAY):
            return None
        conn.execute("""INSERT INTO tracker_maintenance(id,last_started_at) VALUES (1,?)
            ON CONFLICT(id) DO UPDATE SET last_started_at=excluded.last_started_at,
            last_finished_at=0,error=NULL""", (started,))
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            deleted = conn.execute("DELETE FROM collector_runs WHERE started_at<?",
                                   (started - run_retention_days * DAY,)).rowcount
            deleted += conn.execute("""DELETE FROM collector_runs WHERE id IN (
                SELECT id FROM collector_runs ORDER BY started_at DESC,id DESC LIMIT -1 OFFSET ?)""",
                (max_runs,)).rowcount
            # Keep an actual observation, preferring peak engagement and the latest timestamp on ties.
            compacted = conn.execute("""DELETE FROM work_metrics WHERE rowid IN (
                SELECT rid FROM (
                    SELECT rowid AS rid,ROW_NUMBER() OVER (
                        PARTITION BY platform,work_id,ts / ?
                        ORDER BY engagement DESC,ts DESC) AS daily_rank
                    FROM work_metrics WHERE ts<?) WHERE daily_rank>1)""", (DAY, cutoff)).rowcount
            conn.execute("""UPDATE tracker_maintenance
                SET compacted_before=MAX(compacted_before,?) WHERE id=1""", (cutoff,))
        conn.execute("PRAGMA optimize")
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute("PRAGMA busy_timeout=500")
        try:
            busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            stats = {"runs_deleted": deleted, "metrics_compacted": compacted, "db_bytes_before": before,
                     "db_bytes_after": size(db_path), "wal_bytes_after": size(wal_path),
                     "checkpoint_busy": bool(busy), "free_pages": conn.execute("PRAGMA freelist_count").fetchone()[0]}
            with conn:
                conn.execute("UPDATE tracker_maintenance SET last_finished_at=?,stats_json=? WHERE id=1",
                             (now_ts(), json.dumps(stats)))
            # Checkpoint the small status update too, so a successful run leaves an empty WAL.
            busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            return stats | {"checkpoint_busy": bool(busy), "db_bytes_after": size(db_path),
                            "wal_bytes_after": size(wal_path)}
        finally:
            conn.execute(f"PRAGMA busy_timeout={timeout}")
    except Exception:
        with conn:
            conn.execute("UPDATE tracker_maintenance SET last_finished_at=?,error=? WHERE id=1",
                         (now_ts(), "SQLite 维护未完成"))
        raise


class Database:
    def __init__(self, path=DEFAULT_DB):
        self.path = Path(path)

    @contextmanager
    def connect(self, *, write=False, timeout=15):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.create_function("safe_url", 1, safe_url, deterministic=True)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=15)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()
        result = migrate_legacy_data(self)
        from .event_history import seed_history
        with self.connect(write=True) as conn:
            seed_history(conn)
        return result

    def maintain(self, **options):
        with closing(sqlite3.connect(self.path, timeout=15)) as conn:
            return run_maintenance(conn, **options)

    def topics(self):
        with self.connect() as conn:
            return [topic_row(row) for row in conn.execute("SELECT * FROM topics ORDER BY id")]

    def topic(self, topic_id):
        with self.connect() as conn:
            return topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())

    def create_topic(self, **values):
        from .analytics import aggregate_topic

        with self.connect(write=True, timeout=TOPIC_SAVE_TIMEOUT) as conn:
            topic = insert_topic(conn, **values)
            aggregate_topic(conn, topic)
            return topic

    def update_topic(self, topic_id, values):
        from .analytics import aggregate_topic

        filters = {"keywords", "exclude", "platforms"}
        editable = filters | {"name", "notes", "status", "interval_minutes", "discover_every_n"}
        with self.connect(write=True, timeout=TOPIC_SAVE_TIMEOUT) as conn:
            topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
            if topic is None:
                return None
            changes = {key: value for key, value in values.items() if key in editable and value != topic[key]}
            if not changes:
                return topic
            fields = {"updated_at": now_ts()}
            for key, value in changes.items():
                if key in filters:
                    fields[f"{key}_json"] = json.dumps(value, ensure_ascii=False)
                else:
                    fields[key] = value
            filters_changed = bool(changes.keys() & filters)
            if filters_changed:
                fields["last_discovered_at"] = 0
            assignments = ",".join(f"{field}=?" for field in fields)
            conn.execute(f"UPDATE topics SET {assignments} WHERE id=?", (*fields.values(), topic_id))
            topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
            if filters_changed or "interval_minutes" in changes:
                aggregate_topic(conn, topic)
            return topic

    def delete_topic(self, topic_id):
        with self.connect(write=True) as conn:
            return bool(conn.execute("DELETE FROM topics WHERE id=?", (topic_id,)).rowcount)

    def attach(self, conn, topic_id, work, ts, *, pinned=False, source=None):
        conn.execute("""INSERT INTO tracked_works
            (platform,work_id,author,title,url,published,first_seen,last_seen,locator) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(platform,work_id) DO UPDATE SET
            author=COALESCE(NULLIF(excluded.author,''),tracked_works.author),
            title=CASE WHEN excluded.title IN ('',excluded.work_id) AND tracked_works.title<>''
                       THEN tracked_works.title ELSE excluded.title END,
            url=COALESCE(NULLIF(excluded.url,''),tracked_works.url),
            published=COALESCE(NULLIF(excluded.published,0),tracked_works.published),
            last_seen=MAX(tracked_works.last_seen,excluded.last_seen),
            locator=COALESCE(NULLIF(excluded.locator,''),tracked_works.locator)""",
            (work.platform, work.work_id, work.author, work.title, safe_url(work.url),
             work.published, ts, ts, work.locator))
        conn.execute("""INSERT INTO topic_works(topic_id,platform,work_id,source,pinned,added_at) VALUES (?,?,?,?,?,?)
            ON CONFLICT(topic_id,platform,work_id) DO UPDATE SET pinned=MAX(topic_works.pinned,excluded.pinned),
            source=CASE WHEN ? OR excluded.pinned THEN excluded.source ELSE topic_works.source END""",
            (topic_id, work.platform, work.work_id, source or ("manual_pin" if pinned else "discovery"),
             int(pinned), ts, source is not None))
        self.store_semantic_metadata(conn, work)

    @staticmethod
    def store_semantic_metadata(conn, work):
        if not (work.description or work.tags or work.author_id or work.follower_count is not None):
            return False
        conn.execute("""INSERT INTO work_semantic_metadata
            (platform,work_id,description,tags_json,author_id,follower_count) VALUES (?,?,?,?,?,?)
            ON CONFLICT(platform,work_id) DO UPDATE SET
            description=COALESCE(NULLIF(excluded.description,''),work_semantic_metadata.description),
            tags_json=CASE WHEN ? OR TRIM(work_semantic_metadata.tags_json) IN ('[]','','null')
                      THEN COALESCE(NULLIF(excluded.tags_json,'[]'),work_semantic_metadata.tags_json)
                      ELSE work_semantic_metadata.tags_json END,
            author_id=COALESCE(NULLIF(excluded.author_id,''),work_semantic_metadata.author_id),
            follower_count=COALESCE(excluded.follower_count,work_semantic_metadata.follower_count)""",
            (work.platform, work.work_id, work.description, json.dumps(work.tags, ensure_ascii=False),
             work.author_id, work.follower_count, work.replace_tags))
        return True

    def metadata_backfill_queue(self, topic_id, platform, limit, now=None):
        now = now_ts() if now is None else now
        recent = now - 3 * DAY
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("""
                WITH candidates AS (
                    SELECT tw.work_id,
                        MAX(w.published, w.last_seen, tw.added_at, tw.last_tracked_at) AS activity_at,
                        CASE WHEN json_valid(s.tags_json) THEN json_array_length(s.tags_json)=0 ELSE 1 END AS missing_tags,
                        (SELECT engagement FROM work_metrics m WHERE m.platform=tw.platform AND m.work_id=tw.work_id
                         AND m.ts<=? AND m.engagement IS NOT NULL ORDER BY m.ts DESC LIMIT 1) AS latest,
                        (SELECT engagement FROM work_metrics m WHERE m.platform=tw.platform AND m.work_id=tw.work_id
                         AND m.ts BETWEEN ? AND ? AND m.engagement IS NOT NULL ORDER BY m.ts LIMIT 1) AS baseline
                    FROM topic_works tw JOIN tracked_works w USING(platform,work_id)
                    LEFT JOIN work_semantic_metadata s USING(platform,work_id)
                    WHERE tw.topic_id=? AND tw.platform=?
                )
                SELECT work_id FROM candidates
                ORDER BY missing_tags DESC, (activity_at>=?) DESC, MAX(0,COALESCE(latest-baseline,0)) DESC,
                    latest DESC, activity_at DESC, work_id
                LIMIT ?""", (now, recent, now, topic_id, platform, recent, limit))]

    def store_metric(self, conn, platform, work_id, ts, point, source, *, allow_empty=False):
        values = {key: getattr(point, key) for key in METRICS}
        if not allow_empty and all(value is None for value in values.values()):
            return False
        # Two topics can observe the same work in the same second. Keep complementary counters.
        previous = conn.execute("SELECT * FROM work_metrics WHERE platform=? AND work_id=? AND ts=?",
                                (platform, work_id, ts)).fetchone()
        if previous:
            values = {key: previous[key] if value is None else value for key, value in values.items()}
        conn.execute("""INSERT OR REPLACE INTO work_metrics
            (platform,work_id,ts,views,likes,comments,shares,collects,danmaku,engagement,raw_source)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""", (platform, work_id, ts, *values.values(), engagement(values), source))
        return True

    def resampling_queue(self, topic_id, platform, now=None):
        from .analytics import bucket_deltas, bucket_at

        now = now_ts() if now is None else now
        # SQLite allows only one writer. Load a consistent snapshot, release
        # it, and calculate the queue without blocking other platforms.
        with self.connect() as conn:
            topic = conn.execute("SELECT interval_minutes FROM topics WHERE id=?", (topic_id,)).fetchone()
            queues = {name: [] for name in ("pinned", "hot", "warm", "cold")}
            if topic is None:
                return queues
            history = {}
            for point in conn.execute("""SELECT m.* FROM topic_works tw JOIN work_metrics m USING(platform,work_id)
                    WHERE tw.topic_id=? AND tw.platform=? AND tw.pinned=0 AND m.ts>=? AND m.ts<=?
                    ORDER BY m.work_id,m.ts""", (topic_id, platform, now-3*DAY, now)):
                history.setdefault(point["work_id"], []).append(point)
            rows = conn.execute("""SELECT w.*,tw.pinned,tw.tracking_tier,tw.last_tracked_at,tw.added_at,
                MAX(tw.last_tracked_at, COALESCE(a.ts,0)) AS last_attempt
                FROM topic_works tw JOIN tracked_works w USING(platform,work_id)
                LEFT JOIN tracker_attempts a USING(topic_id,platform,work_id)
                WHERE tw.topic_id=? AND tw.platform=? ORDER BY last_attempt,tw.added_at,tw.work_id""",
                (topic_id, platform)).fetchall()
        population = dict.fromkeys(TIER_BUDGETS, 0)
        changed = []
        lower = bucket_at(now-DAY, HOUR)
        for record in rows:
            row = dict(record)
            tier = row["tracking_tier"]
            if row["pinned"]:
                queues["pinned"].append(row)
                continue
            age = now - (row["published"] or row["first_seen"])
            recent = bucket_deltas(history.get(row["work_id"], []), HOUR, lower)
            fast = sum(point.get("engagement", 0) for ts, point in recent.items()
                       if ts >= bucket_at(now-6*HOUR, HOUR))
            residual = sum(point.get("engagement", 0) for point in recent.values())
            if age <= 3*DAY or fast >= 10:
                current = "hot"
            elif age <= 14*DAY or residual > 0:
                current = "warm"
            elif age <= 30*DAY or now-row["added_at"] <= 30*DAY:
                current = "cold"
            else:
                current = "stopped"
            if current != tier:
                changed.append((current, topic_id, platform, row["work_id"], tier))
            row["tracking_tier"] = current
            if current in population:
                population[current] += 1
            if current in queues and (not row["last_attempt"] or
                                     now-row["last_attempt"] >= TIER_INTERVALS.get(current, 0)):
                queues[current].append(row)
        for tier, base in TIER_BUDGETS.items():
            windows = max(1, TIER_INTERVALS[tier] // (topic["interval_minutes"]*60))
            budget = max(base, math.ceil(population[tier] / windows))
            queues[tier] = queues[tier][:budget]
        if changed:
            with self.connect(write=True, timeout=TOPIC_SAVE_TIMEOUT) as conn:
                conn.executemany("""UPDATE topic_works SET tracking_tier=?
                    WHERE topic_id=? AND platform=? AND work_id=? AND tracking_tier=? AND pinned=0""", changed)
        return queues

    def record_attempt(self, conn, topic_id, platform, work_id, ts, sampled):
        conn.execute("""INSERT INTO tracker_attempts VALUES (?,?,?,?) ON CONFLICT DO UPDATE SET ts=excluded.ts""",
                     (topic_id, platform, work_id, ts))
        if sampled:
            conn.execute("""UPDATE topic_works SET last_tracked_at=? WHERE topic_id=? AND platform=? AND work_id=?""",
                         (ts, topic_id, platform, work_id))

    def save_boards(self, entries):
        from .sections import cache_boards

        with self.connect(write=True, timeout=TOPIC_SAVE_TIMEOUT) as conn:
            self._store_boards(conn, entries)
            cache_boards(conn, entries)

    def _store_boards(self, conn, entries):
        conn.executemany("""INSERT INTO board_snapshots VALUES (?,?,?,?,?,?,?)
            ON CONFLICT DO UPDATE SET rank=excluded.rank,heat=COALESCE(excluded.heat,board_snapshots.heat),
            url=excluded.url""",
            [(r.platform, r.board, r.ts, r.title, r.rank, r.heat, safe_url(r.url)) for r in entries])

    def log_run(self, topic_id, platform, stage, adapter, started_at, ok, found, sampled, auth_status, message):
        with self.connect(write=True, timeout=TOPIC_SAVE_TIMEOUT) as conn:
            self._insert_run(conn, topic_id, platform, stage, adapter, started_at, ok, found,
                             sampled, auth_status, message)

    def _insert_run(self, conn, topic_id, platform, stage, adapter, started_at, ok, found, sampled,
                    auth_status, message):
        conn.execute("""INSERT INTO collector_runs(topic_id,platform,stage,adapter,started_at,finished_at,
            ok,items_found,items_sampled,auth_status,message) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (topic_id, platform, stage, adapter, started_at, now_ts(), int(ok), found, sampled, auth_status, message))

    def ingest(self, topic_id, source, works, boards, started_at):
        from .analytics import aggregate_topic, ingest_work_start

        with self.connect(write=True) as conn:
            topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
            if topic is None:
                return None
            since = min([ts for _, ts, _ in works] + [entry.ts for entry in boards])
            metrics_written = 0
            for work, ts, pin in sorted(works, key=lambda entry: entry[1]):
                since = min(since, ingest_work_start(conn, topic, work, ts, source))
                self.attach(conn, topic_id, work, ts, pinned=pin, source=source)
                metrics_written += self.store_metric(conn, work.platform, work.work_id, ts, work.metrics,
                                                     f"ingest:{source}", allow_empty=True)
            self._store_boards(conn, boards)
            rows = aggregate_topic(conn, topic, since)
            self._insert_run(conn, topic_id, "全部", "ingest", source, started_at, True,
                             len(works) + len(boards), metrics_written, "", f"更新 {rows} 个小时／日桶")
            return {"topic_id": topic_id, "source": source, "works_ingested": len(works),
                    "metrics_written": metrics_written, "boards_ingested": len(boards), "timeseries_updated": rows}

    def runs(self, limit=50):
        with self.connect() as conn:
            return [dict(row) for row in conn.execute("""SELECT r.*,t.name topic_name FROM collector_runs r
                LEFT JOIN topics t ON t.id=r.topic_id ORDER BY r.id DESC LIMIT ?""", (limit,))]

    def claim(self, topic_id, token, now, *, force=False):
        with self.connect(write=True) as conn:
            topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
            if not topic or (not force and (topic["status"] != "active" or
                    now < topic["last_sampled_at"] + topic["interval_minutes"] * 60)):
                return None
            conn.execute("INSERT OR IGNORE INTO tracker_schedule(topic_id) VALUES (?)", (topic_id,))
            state = conn.execute("SELECT * FROM tracker_schedule WHERE topic_id=?", (topic_id,)).fetchone()
            if state["expires_at"] > now:
                return None
            conn.execute("UPDATE tracker_schedule SET token=?,expires_at=? WHERE topic_id=?", (token, now+180, topic_id))
            topic["discover"] = (force or not topic["last_discovered_at"] or
                state["rounds"] + 1 - state["last_discovery_round"] >= topic["discover_every_n"])
            topic["schedule_round"] = state["rounds"]
            return topic

    def renew(self, topic_id, token):
        with self.connect(write=True) as conn:
            return bool(conn.execute("UPDATE tracker_schedule SET expires_at=? WHERE topic_id=? AND token=?",
                                     (now_ts()+180, topic_id, token)).rowcount)

    def finish(self, topic_id, token, now, *, completed, discovered):
        with self.connect(write=True) as conn:
            row = conn.execute("SELECT rounds FROM tracker_schedule WHERE topic_id=? AND token=?",
                               (topic_id, token)).fetchone()
            if row is None:
                return
            conn.execute("UPDATE tracker_schedule SET token=NULL,expires_at=0,rounds=rounds+? WHERE topic_id=?",
                         (int(completed), topic_id))
            if completed:
                conn.execute("UPDATE topics SET last_sampled_at=? WHERE id=?", (now, topic_id))
            if discovered:
                conn.execute("UPDATE tracker_schedule SET last_discovery_round=? WHERE topic_id=?",
                             (row["rounds"]+int(completed), topic_id))
                conn.execute("UPDATE topics SET last_discovered_at=? WHERE id=?", (now, topic_id))


def insert_topic(conn, name, keywords, exclude=(), platforms=tuple(PLATFORMS), status="active",
                 interval_minutes=60, discover_every_n=2, notes="", now=None):
    now = now_ts() if now is None else now
    lists = [json.dumps(value, ensure_ascii=False) for value in (keywords, exclude, platforms)]
    cursor = conn.execute("""INSERT INTO topics(name,keywords_json,exclude_json,platforms_json,status,
        interval_minutes,discover_every_n,notes,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (name, *lists, status, interval_minutes, discover_every_n, notes, now, now))
    return topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (cursor.lastrowid,)).fetchone())


def migrate_timeseries(conn):
    previous = {row["name"]: row for row in conn.execute("PRAGMA table_info(topic_timeseries)")}
    upgrade = bool(previous and "granularity" not in previous)
    if upgrade:
        conn.execute("ALTER TABLE topic_timeseries RENAME TO tracker_timeseries_upgrade")
    conn.execute(TIMESERIES_TABLE)
    if upgrade:
        fields = ",".join(row["name"] for row in conn.execute("PRAGMA table_info(topic_timeseries)")
                          if row["name"] in previous)
        conn.execute(f"INSERT INTO topic_timeseries({fields}) SELECT {fields} FROM tracker_timeseries_upgrade")
        conn.execute("DROP TABLE tracker_timeseries_upgrade")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_topic_ts_query
                  ON topic_timeseries(topic_id,granularity,bucket_ts)""")
    return upgrade


CLUSTER_RESONANCE_COLUMNS = {
    "total_delta_engagement": "REAL NOT NULL DEFAULT 0",
    "drive_type": "TEXT NOT NULL DEFAULT 'quiet'",
    "drive_label": "TEXT NOT NULL DEFAULT '存量讨论'",
    "top1_work_share": "REAL",
    "top3_work_share": "REAL",
    "active_growing_works": "INTEGER NOT NULL DEFAULT 0",
    "non_top1_delta_engagement": "REAL NOT NULL DEFAULT 0",
    "distinct_platforms": "INTEGER NOT NULL DEFAULT 0",
    "platform_breakdown_json": "TEXT NOT NULL DEFAULT '{}'",
    "resonance_heat_score": "REAL NOT NULL DEFAULT 0",
    "heat_verdict": "TEXT NOT NULL DEFAULT '存量讨论'",
}


def migrate_dynamics(conn):
    # Add creator metadata and cluster snapshots in the existing initialization transaction.
    for table, fields in (
        ("discovered_clusters", {"metrics_json": "TEXT NOT NULL DEFAULT '{}'", **CLUSTER_RESONANCE_COLUMNS}),
        ("work_semantic_metadata", {"author_id": "TEXT", "follower_count": "INTEGER"}),
    ):
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for field in fields.keys() - existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {field} {fields[field]}")


def migrate_legacy_data(db, now=None):
    from .analytics import aggregate_topic

    now = now_ts() if now is None else now
    with db.connect(write=True) as conn:
        upgrade = migrate_timeseries(conn)
        migrate_dynamics(conn)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        imported = {"samples": 0, "board_items": 0, "works": 0}
        if "samples" in tables:
            imported["samples"] = conn.execute("""INSERT OR IGNORE INTO work_metrics
                (platform,work_id,ts,comments,engagement,raw_source)
                SELECT s.platform,s.id,s.t,s.n,s.n*3.0,'legacy_samples' FROM samples s
                WHERE s.t>=COALESCE((SELECT compacted_before FROM tracker_maintenance WHERE id=1),0)
                OR NOT EXISTS (SELECT 1 FROM work_metrics m WHERE (m.platform,m.work_id)=(s.platform,s.id)
                    AND m.ts>=s.t / ? * ? AND m.ts<(s.t / ? + 1) * ?)""", (DAY, DAY, DAY, DAY)).rowcount
        if "board_items" in tables:
            imported["board_items"] = conn.execute("""INSERT OR IGNORE INTO board_snapshots
                (platform,board,ts,title,rank,url)
                SELECT platform,'公开热榜',t,title,rank,safe_url(url) FROM board_items""").rowcount
        if "works" in tables:
            imported["works"] = conn.execute("""INSERT OR IGNORE INTO tracked_works
                (platform,work_id,author,title,url,published,first_seen,last_seen)
                SELECT platform,id,COALESCE(author,''),COALESCE(title,''),safe_url(url),
                    COALESCE(published,0),COALESCE(first,last,0),COALESCE(last,first,0) FROM works""").rowcount
        bootstrap = not conn.execute("SELECT 1 FROM topics LIMIT 1").fetchone()
        if bootstrap:
            try:
                config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
            except FileNotFoundError:
                # Wheel installations do not carry the legacy application's local configuration.
                config = {"board_keywords": ["AI", "人工智能", "大模型", "智能体"], "interval_minutes": 60}
            topic = insert_topic(conn, "AI 综合热点", config["board_keywords"],
                                 interval_minutes=config["interval_minutes"], now=now)
            if "works" in tables:
                conn.execute("""INSERT OR IGNORE INTO topic_works
                    (topic_id,platform,work_id,source,added_at,last_tracked_at)
                    SELECT ?,w.platform,w.work_id,'legacy_import',w.first_seen,
                        COALESCE((SELECT MAX(ts) FROM work_metrics m WHERE
                            (m.platform,m.work_id)=(w.platform,w.work_id)),0)
                    FROM tracked_works w JOIN works l ON (l.platform,l.id)=(w.platform,w.work_id)
                    WHERE w.platform='B站' AND l.last>=?""", (topic["id"], now-7*DAY))
        reindex = conn.execute("INSERT OR IGNORE INTO tracker_migrations VALUES ('board-sources-v3')").rowcount
        if upgrade or bootstrap or imported["samples"] or imported["board_items"]:
            for row in conn.execute("SELECT * FROM topics").fetchall():
                aggregate_topic(conn, topic_row(row))
        elif reindex:
            from .analytics import remove_legacy_positions
            for row in conn.execute("SELECT * FROM topics").fetchall():
                topic = topic_row(row)
                if "B站" in topic["platforms"]:
                    remove_legacy_positions(conn, topic)
        return {**imported, "bootstrapped": bootstrap}

"""Loopback REST API and static dashboard."""
import hashlib
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit, urlunsplit

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .platform_trends import TrendSort
from . import PLATFORMS, ROOT, VERSION, board_clusters, sections
from .adapters import verify_credentials
from .adapters.base import BoardEntry, MetricPoint, NormalizedWork, clean_text, parse_work_url, work_url
from .board_stats import board_report
from .analytics import RANGES, aggregate_topic, curves, lifecycle_fields, list_works, topic_metrics, topic_summary, work_history
from .analyzer import (MAX_TEMPLATE, AgentConfig, AgentConfigError, AnalysisBusy, Analyzer, build_agent_summary,
                       vault_redactor)
from .clustering import (ClusterSort, ClusteringBusy, ClusteringUnavailable, DriveType, ZeroCostTopicEngine,
                         cluster_view, cluster_works, qwen_gpu_available)
from .db import DEFAULT_DB, Database, maintenance_status, now_ts, topic_row
from .scheduler import Scheduler
from .vault import FIELDS, BrowserLogin, Vault, VaultError, redact_agent_fields

Platform = Literal["B站", "微博", "抖音", "小红书"]
ClusterPlatform = Platform | Literal[""]
AuthPlatform = Literal["B站", "微博", "抖音", "小红书", "tikhub"]
Status = Literal["active", "paused", "archived"]
Period = Literal["24h", "7d", "30d", "all"]
Granularity = Literal["raw", "hour", "day"]
Metric = Literal["normalized_index", "delta_engagement", "total_engagement", "delta_comments",
                 "delta_views", "delta_likes", "board_rank"]
TopicName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TopicInput(StrictModel):
    name: TopicName
    keywords: list[Keyword] = Field(min_length=1, max_length=60)
    exclude: list[Keyword] = Field(default_factory=list, max_length=60)
    platforms: list[Platform] = Field(default_factory=lambda: list(PLATFORMS), min_length=1, max_length=4)
    status: Status = "active"
    interval_minutes: int = Field(default=60, ge=1, le=10080)
    discover_every_n: int = Field(default=2, ge=1, le=48)
    notes: str = Field(default="", max_length=4000)

    @field_validator("keywords", "exclude", "platforms", check_fields=False)
    @classmethod
    def deduplicate(cls, value):
        return list(dict.fromkeys(value))


class TopicPatch(TopicInput):
    name: TopicName | None = None
    keywords: list[Keyword] | None = Field(default=None, min_length=1, max_length=60)
    exclude: list[Keyword] | None = Field(default=None, max_length=60)
    platforms: list[Platform] | None = Field(default=None, min_length=1, max_length=4)

    @model_validator(mode="before")
    @classmethod
    def reject_null(cls, data):
        if isinstance(data, dict) and any(value is None for value in data.values()):
            raise ValueError("字段不能为空")
        return data


class PinInput(StrictModel):
    url: str = Field(min_length=1, max_length=4096)


def ingest_url(value):
    if not value.lower().startswith(("http://", "https://")) or any(
            char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        raise ValueError("请输入有效的 HTTP 或 HTTPS 链接")
    parsed = urlsplit(value)
    _ = parsed.port  # Validate the port when present.
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise ValueError("链接需要主机且不能包含凭证")
    return value


IngestURL = Annotated[str, AfterValidator(ingest_url)]
IngestSource = Annotated[str, Field(max_length=64)]
IngestTitle = Annotated[str, Field(min_length=1)]
IngestInt = Annotated[int, Field(ge=0, le=2**53-1)]
OptionalIngestInt = IngestInt | SkipJsonSchema[None]


class IngestModel(StrictModel):
    model_config = ConfigDict(strict=True)

    @model_validator(mode="before")
    @classmethod
    def reject_null(cls, data):
        if isinstance(data, dict) and any(value is None for value in data.values()):
            raise ValueError("字段不能为空")
        return data


class IngestWork(IngestModel):
    model_config = ConfigDict(json_schema_extra={"anyOf": [{"required": ["work_id"]}, {"required": ["url"]}]})

    platform: Platform
    work_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | SkipJsonSchema[None] = None
    title: IngestTitle
    url: IngestURL | SkipJsonSchema[None] = None
    author: str = ""
    author_id: Annotated[str, StringConstraints(max_length=160)] = ""
    follower_count: OptionalIngestInt = None
    description: Annotated[str, StringConstraints(max_length=1200)] = ""
    tags: Annotated[list[Annotated[str, StringConstraints(max_length=60)]], Field(max_length=20)] = Field(default_factory=list)
    published: IngestInt = 0
    ts: OptionalIngestInt = None
    views: OptionalIngestInt = None
    likes: OptionalIngestInt = None
    comments: OptionalIngestInt = None
    shares: OptionalIngestInt = None
    collects: OptionalIngestInt = None
    danmaku: OptionalIngestInt = None
    pin: bool = False


class IngestBoard(IngestModel):
    platform: Platform
    board: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] = "外部热榜"
    title: IngestTitle
    rank: Annotated[int, Field(ge=1, le=2**53-1)]
    heat: OptionalIngestInt = None
    url: IngestURL | SkipJsonSchema[None] = None
    ts: OptionalIngestInt = None


IngestWorks = Annotated[list[IngestWork], Field(max_length=200)]
IngestBoards = Annotated[list[IngestBoard], Field(max_length=200)]


class IngestInput(IngestModel):
    model_config = ConfigDict(json_schema_extra={"anyOf": [
        {"required": [field], "properties": {field: {"minItems": 1}}} for field in ("works", "boards")
    ]})

    source: IngestSource = "external"
    works: IngestWorks = Field(default_factory=list)
    boards: IngestBoards = Field(default_factory=list)

    @model_validator(mode="after")
    def require_entries(self):
        if not self.works and not self.boards:
            raise ValueError("请至少提供一条作品或榜单记录")
        return self


def ingest_title(value):
    title = clean_text(value)
    if not title:
        raise ValueError("标题不能为空")
    return title


def normalize_ingest_work(entry, now):
    key = entry.work_id
    url = entry.url
    if key is None:
        if url is None:
            raise ValueError("作品需要 work_id 或可识别的作品链接")
        # The share-link parser only resolves HTTPS. Use HTTPS for ID lookup.
        parsed = parse_work_url(urlunsplit(urlsplit(url)._replace(scheme="https")))
        if parsed.platform != entry.platform:
            raise ValueError("作品链接与平台不匹配")
        key = parsed.work_id
    work = NormalizedWork(entry.platform, key, ingest_title(entry.title),
                          url or work_url(entry.platform, quote(key, safe="")),
                          author=clean_text(entry.author), published=entry.published,
                          metrics=MetricPoint(entry.views, entry.likes, entry.comments, entry.shares,
                                              entry.collects, entry.danmaku),
                          description=clean_text(entry.description, 1200),
                          tags=tuple(tag for raw in entry.tags if (tag := clean_text(raw, 60))),
                          author_id=clean_text(entry.author_id, 160), follower_count=entry.follower_count)
    return work, now if entry.ts is None else entry.ts, entry.pin


class CredentialsInput(StrictModel):
    platform: AuthPlatform
    cookie: str | None = Field(default=None, max_length=32000)
    token: str | None = Field(default=None, max_length=32000)
    app_id: str | None = Field(default=None, max_length=32000)
    app_secret: str | None = Field(default=None, max_length=32000)


class BrowserImportInput(StrictModel):
    browser: Literal["chrome", "edge"] = "chrome"


class BrowserLoginInput(StrictModel):
    action: Literal["open", "sync", "status", "close"] = "open"


class ScheduleInput(StrictModel):
    action: Literal["start", "stop", "run_now"]
    topic_id: int | None = Field(default=None, ge=1)
    interval_minutes: int | None = Field(default=None, ge=1, le=10080)

    @model_validator(mode="after")
    def interval_requires_topic(self):
        if self.interval_minutes is not None and self.topic_id is None:
            raise ValueError("更新采样周期需要话题 ID")
        return self


CommandTemplate = Annotated[str, StringConstraints(max_length=MAX_TEMPLATE)]
AnalysisFocus = Annotated[str, StringConstraints(max_length=2000)]


class AgentProvidersInput(StrictModel):
    overrides: dict[str, CommandTemplate] = Field(default_factory=dict, max_length=5)
    custom_command: CommandTemplate = ""


class AnalyzeInput(StrictModel):
    provider: str = Field(min_length=1, max_length=32)
    range: Period = "24h"
    focus: AnalysisFocus = ""


class ClusterInput(StrictModel):
    prefer_gpu_qwen: Annotated[bool, Field(strict=True)] | None = None
    window_hours: Annotated[int, Field(strict=True, ge=1, le=24 * 365)] = 72


def database_fingerprint(path):
    return hashlib.sha256(os.fsencode(os.path.normcase(Path(path).resolve()))).hexdigest()


def create_app(db_path=DEFAULT_DB, *, vault_path=None, autostart=True, adapter_factory=None, board_fetch=None):
    db = Database(db_path)
    fingerprint = database_fingerprint(db.path)
    vault = Vault(vault_path or db.path.parent / "secrets.json")
    agent_config = AgentConfig(db.path.parent / "agent_cli.json")
    browser = BrowserLogin(vault)
    scheduler_options = {}
    if adapter_factory is not None:
        scheduler_options["adapter_factory"] = adapter_factory
    if board_fetch is not None:
        scheduler_options["board_fetch"] = board_fetch

    @asynccontextmanager
    async def lifespan(app):
        db.initialize()
        # Initialize the optional native CUDA runtime before it is needed by a request worker.
        qwen_gpu_available()
        app.state.scheduler = Scheduler(db, vault, browser, **scheduler_options)
        app.state.analyzer = Analyzer(db, vault, agent_config)
        if autostart:
            app.state.scheduler.start()
        try:
            yield
        finally:
            app.state.analyzer.close()
            app.state.scheduler.stop()
            browser.close()

    app = FastAPI(title="热点雷达", version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def local_requests(request: Request, call_next):
        origin = request.headers.get("origin")
        expected_origin = f"{request.url.scheme}://{request.headers.get('host', '')}"
        forbidden = request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != expected_origin)
        if request.url.path.startswith("/api/") and forbidden:
            response = JSONResponse({"detail": "请从本机面板访问"}, status_code=403)
        else:
            try:
                response = await call_next(request)
            except Exception:
                response = JSONResponse({"detail": "本地服务暂时无法完成请求"}, status_code=500)
        if request.url.path.startswith(("/api/", "/assets/")) or request.url.path == "/":
            response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # FastAPI's default validation error includes the invalid input, which can be a secret.
        return JSONResponse({"detail": "请求字段或参数无效"}, status_code=422)

    @app.exception_handler(VaultError)
    async def vault_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(AgentConfigError)
    async def agent_config_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def get_topic(topic_id):
        topic = db.topic(topic_id) if 0 < topic_id < 2**63 else None
        if topic is None:
            raise HTTPException(404, "话题不存在")
        return topic

    def auth_status():
        status = vault.status()
        return {"platforms": {name: status[name] for name in PLATFORMS}, "tikhub": status["tikhub"]}

    def agent_output(value):
        return redact_agent_fields(value, vault_redactor(vault))

    @contextmanager
    def topic_save():
        try:
            yield
        except sqlite3.IntegrityError:
            raise HTTPException(409, "话题名已存在") from None
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise HTTPException(503, "数据库正在写入，请稍后重试保存话题") from None
            raise

    @app.get("/ping")
    def ping():
        return {"ok": True, "service": "ai-topic-radar", "version": VERSION}

    @app.post("/api/sections/clusters", status_code=202)
    def group_chart_titles():
        app.state.scheduler.group_boards()
        return {"status": "queued"}

    @app.get("/api/sections/clusters")
    def chart_groups(platform: ClusterPlatform = "", limit: Annotated[int, Query(ge=1, le=100)] = 20):
        result = board_clusters.view(db, platform, limit)
        task = app.state.scheduler.board_cluster_task
        if task is not None:
            if not task.done():
                result["status"] = "running"
            elif (exc := task.exception()) is not None and result["status"] != "ready":
                result.update(status="error", message=str(exc) if isinstance(exc, (ClusteringBusy, ClusteringUnavailable))
                              else "聚类失败，请检查本机模型环境。")
        return agent_output(result)

    @app.get("/api/sections/samples")
    def section_samples(platform: ClusterPlatform = "", board: Annotated[str, Query(max_length=80)] = "",
                        limit: Annotated[int, Query(ge=1, le=100)] = 20,
                        offset: Annotated[int, Query(ge=0, le=2147483647)] = 0):
        data = sections.sample_history(db, now_ts(), platform, board, limit, offset)
        return agent_output(data | {"refresh_policy": sections.refresh_policy(app.state.scheduler)})

    @app.get("/api/sections/curves")
    def section_curves(section: Annotated[str, Query(min_length=1, max_length=80)],
                       platform: ClusterPlatform = "", range: Literal["24h", "7d", "30d"] = "24h"):
        scheduler = app.state.scheduler
        with scheduler.history_lock:
            if not scheduler.history_ready:
                sections.backfill(db, now_ts())
                scheduler.history_ready = True
        return sections.curves(db, now_ts(), section, platform, range)

    @app.get("/api/sections")
    def section_rankings(platform: ClusterPlatform = "", limit: Annotated[int, Query(ge=1, le=100)] = 100,
                         examples: Annotated[int, Query(ge=1, le=200)] = 200, refresh: bool = False):
        """独立分区榜。只缓存平台整榜，不写入关键词指标。"""
        scheduler = app.state.scheduler
        if refresh:
            scheduler.refresh_sections()
        result = sections.rankings(db, now_ts(), platform, limit, examples)
        return agent_output(result | {"checked_at": scheduler.sections_checked,
                                      "refresh_policy": sections.refresh_policy(scheduler)})

    @app.get("/api/agent/summary")
    def agent_summary(topic_id: int | None = None, range: Period = "24h",
                      top_works: Annotated[int, Query(ge=0, le=50)] = 5):
        """话题及子话题生命周期、创作机会和中文摘要。"""
        try:
            return build_agent_summary(db, vault, topic_id, range, top_works)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/agent/providers")
    def agent_providers():
        return agent_config.providers()

    @app.post("/api/agent/providers")
    def save_agent_providers(body: AgentProvidersInput):
        agent_config.save(body.overrides, body.custom_command)
        return agent_config.providers()

    @app.get("/api/topics/{topic_id}/analysis-prompt")
    def analysis_prompt(topic_id: int, range: Period = "24h", focus: AnalysisFocus = ""):
        try:
            prompt = app.state.analyzer.prompt(topic_id, range, focus)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        return {"topic_id": topic_id, "range": range, "prompt": prompt}

    @app.post("/api/topics/{topic_id}/analyze", status_code=202)
    def analyze_topic(topic_id: int, body: AnalyzeInput):
        get_topic(topic_id)
        try:
            return app.state.analyzer.start(topic_id, body.provider, body.range, body.focus)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except AnalysisBusy as exc:
            raise HTTPException(429, str(exc)) from None

    @app.get("/api/topics/{topic_id}/analyses")
    def topic_analyses(topic_id: int, limit: Annotated[int, Query(ge=1, le=100)] = 10):
        try:
            return {"items": app.state.analyzer.history(topic_id, limit)}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/analyses/{analysis_id}")
    def analysis(analysis_id: int):
        try:
            return app.state.analyzer.read(analysis_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/schedule")
    def schedule(request: Request, limit_runs: Annotated[int, Query(ge=1, le=100)] = 10):
        expected = request.headers.get("X-Radar-Database")
        if expected is not None and expected != fingerprint:
            raise HTTPException(409, "面板使用了其他数据库")
        return agent_output(app.state.scheduler.schedule_status(limit_runs))

    @app.post("/api/schedule")
    def control_schedule(body: ScheduleInput):
        scheduler = app.state.scheduler
        if body.topic_id is not None:
            topic = get_topic(body.topic_id)
            changes = {}
            if body.interval_minutes is not None:
                changes["interval_minutes"] = body.interval_minutes
            if body.action in ("start", "stop"):
                if topic["status"] != "archived" or body.action == "start":
                    changes["status"] = "active" if body.action == "start" else "paused"
            if changes and db.update_topic(body.topic_id, changes) is None:
                raise HTTPException(404, "话题不存在")
        elif body.action == "start":
            scheduler.start()
        elif body.action == "stop":
            scheduler.pause()
        tasks = []
        if body.action == "run_now":
            tasks = scheduler.trigger_all() if body.topic_id is None else [scheduler.trigger(body.topic_id)]
        return agent_output(scheduler.schedule_status()) | {
            "action": body.action, "topic_id": body.topic_id, "tasks": tasks}

    @app.get("/api/overview")
    def overview(include_metrics: bool = True):
        now = now_ts()
        with db.connect() as conn:
            rows = conn.execute("""
                SELECT t.*,s.clustered_at FROM topics t LEFT JOIN topic_cluster_state s ON s.topic_id=t.id
                ORDER BY t.id""")
            topics = [topic | topic_summary(conn, topic, now, include_metrics=include_metrics)
                      for topic in map(topic_row, rows)]
            tracked = conn.execute("""SELECT COUNT(*) FROM (SELECT DISTINCT tw.platform,tw.work_id
                FROM topic_works tw JOIN topics t ON t.id=tw.topic_id
                JOIN json_each(t.platforms_json) p ON p.value=tw.platform)""").fetchone()[0]
        try:
            auth = auth_status()
        except VaultError:
            auth = {"platforms": {}, "error": "本地凭证文件无法读取"}
        return agent_output({"generated_at": now, "topics": topics, "auth": auth,
                             "metrics": {"tracked_works": tracked,
                                         "active_topics": sum(topic["status"] == "active" for topic in topics),
                                         "delta_engagement": sum(topic["delta_engagement"] for topic in topics)},
                             "scheduler": app.state.scheduler.status()})

    @app.get("/api/topics")
    def topics():
        return agent_output(db.topics())

    @app.post("/api/topics", status_code=201)
    def create_topic(body: TopicInput):
        with topic_save():
            topic = db.create_topic(**body.model_dump())
        return agent_output(topic)

    @app.post("/api/topics/sample", status_code=202)
    def sample_all():
        return {"tasks": app.state.scheduler.trigger_all()}

    @app.get("/api/sampling/{task_id}")
    def sample_status(task_id: str):
        task = app.state.scheduler.task(task_id)
        if task is None:
            raise HTTPException(404, "采样任务不存在")
        return task

    @app.get("/api/topics/{topic_id}")
    def read_topic(topic_id: int):
        return agent_output(get_topic(topic_id))

    @app.patch("/api/topics/{topic_id}")
    def update_topic(topic_id: int, body: TopicPatch):
        changes = body.model_dump(exclude_unset=True)
        with topic_save():
            topic = db.update_topic(topic_id, changes) if 0 < topic_id < 2**63 else None
        if topic is None:
            raise HTTPException(404, "话题不存在")
        return agent_output(topic)

    @app.delete("/api/topics/{topic_id}", status_code=204)
    def delete_topic(topic_id: int):
        if not db.delete_topic(topic_id):
            raise HTTPException(404, "话题不存在")

    @app.post("/api/topics/{topic_id}/pin-work", status_code=201)
    def pin_work(topic_id: int, body: PinInput):
        get_topic(topic_id)
        try:
            work = parse_work_url(body.url)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        with db.connect(write=True) as conn:
            topic = topic_row(conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone())
            if topic is None:
                raise HTTPException(404, "话题不存在")
            if work.platform not in topic["platforms"]:
                raise HTTPException(409, "请先在话题设置中启用该平台")
            db.attach(conn, topic_id, work, now_ts(), pinned=True)
            aggregate_topic(conn, topic)
        return agent_output({"topic_id": topic_id, "platform": work.platform, "work_id": work.work_id,
                             "url": work.url, "pinned": True})

    @app.post("/api/topics/{topic_id}/sample", status_code=202)
    def sample(topic_id: int):
        get_topic(topic_id)
        return app.state.scheduler.trigger(topic_id)

    @app.post("/api/topics/{topic_id}/ingest")
    def ingest(topic_id: int, body: IngestInput):
        if not 0 < topic_id < 2**63:
            raise HTTPException(404, "话题不存在")
        get_topic(topic_id)
        now = now_ts()
        try:
            works = [normalize_ingest_work(entry, now) for entry in body.works]
            boards = [BoardEntry(entry.platform, now if entry.ts is None else entry.ts,
                                 ingest_title(entry.title), entry.rank, entry.heat, entry.url or "", entry.board)
                      for entry in body.boards]
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        result = db.ingest(topic_id, body.source or "ingest", works, boards, now)
        if result is None:
            raise HTTPException(404, "话题不存在")
        if works:
            app.state.scheduler.refresh_clusters(topic_id)
        return result

    @app.get("/api/topics/{topic_id}/metrics")
    def current_topic_metrics(topic_id: int, range: Period = "24h"):
        topic = get_topic(topic_id)
        with db.connect() as conn:
            metrics = topic_metrics(conn, topic)
        return {"topic_id": topic_id, "range": range, **lifecycle_fields(metrics)}

    @app.get("/api/topics/{topic_id}/clusters")
    def topic_clusters(topic_id: int, range: Period = "24h", limit: Annotated[int, Query(ge=1, le=100)] = 20,
                       platform: ClusterPlatform = "", sort: ClusterSort = "resonance", drive_type: DriveType | None = None):
        """共振总榜、分平台榜及驱动结构。分平台排序与筛选使用 platform_stats。"""
        topic = get_topic(topic_id)
        with db.connect() as conn:
            return agent_output(cluster_view(conn, topic, range, limit, platform=platform, sort=sort,
                                             drive_type=drive_type))

    @app.get("/api/topics/{topic_id}/clusters/{cluster_id}/works")
    def topic_cluster_works(topic_id: int, cluster_id: int, range: Period = "24h",
                            limit: Annotated[int, Query(ge=1, le=100)] = 20,
                            offset: Annotated[int, Query(ge=0, le=2**53 - 1)] = 0, platform: ClusterPlatform = ""):
        topic = get_topic(topic_id)
        if not 0 < cluster_id < 2**63:
            raise HTTPException(404, "子话题不存在")
        try:
            with db.connect() as conn:
                return agent_output(cluster_works(conn, topic, cluster_id, range, limit, offset, platform=platform))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.post("/api/topics/{topic_id}/cluster")
    def run_clustering(topic_id: int, body: ClusterInput | None = Body(default=None)):
        get_topic(topic_id)
        options = body or ClusterInput()
        try:
            return agent_output(ZeroCostTopicEngine(db).run(topic_id, **options.model_dump()))
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        except ClusteringBusy as exc:
            raise HTTPException(409, str(exc)) from None
        except ClusteringUnavailable as exc:
            raise HTTPException(503, str(exc)) from None

    @app.post("/api/maintenance")
    def maintain():
        stats = db.maintain()
        if stats is None:
            raise HTTPException(409, "SQLite 维护正在运行")
        return {"state": "completed", **stats}

    @app.get("/api/maintenance/status")
    def get_maintenance_status():
        with db.connect() as conn:
            return maintenance_status(conn)

    @app.get("/api/topics/{topic_id}/events")
    def events(topic_id: int, event_id: Annotated[int, Query(ge=1, lt=2**63)] | None = None,
               at: Annotated[int, Query(ge=0, lt=2**63)] | None = None,
               limit: Annotated[int, Query(ge=1, le=100)] = 12,
               member_limit: Annotated[int, Query(ge=0, le=100)] = 10,
               offset: Annotated[int, Query(ge=0, le=2**31-1)] = 0):
        from .event_history import history
        get_topic(topic_id)
        with db.connect() as conn:
            return agent_output(history(conn, topic_id, event_id, limit, at, member_limit, offset))

    @app.get("/api/agent/bili-terms")
    def bili_terms(keyword: Annotated[str, Query(max_length=100)] = "",
                   term: Annotated[str, Query(max_length=100)] = "",
                   limit: Annotated[int, Query(ge=1, le=100)] = 20,
                   offset: Annotated[int, Query(ge=0, le=2147483647)] = 0):
        from .board_terms import read
        with db.connect() as conn:
            return agent_output(read(conn, keyword, term, limit, offset))

    @app.get("/api/agent/bili-topics")
    def bili_topics(bv: Annotated[str, Query(pattern=r"^BV[A-Za-z0-9]{10}$")] | None = None,
                    platform_topic_id: Annotated[int, Query(ge=1, lt=2**53)] | None = None,
                    limit: Annotated[int, Query(ge=1, le=168)] = 24):
        from .board_topics import read_cache
        if (bv is None) == (platform_topic_id is None):
            raise HTTPException(422, "请传一个 BV 或 B站平台话题编号")
        with db.connect() as conn:
            return agent_output(read_cache(conn, now_ts(), bv, platform_topic_id, limit))

    @app.get("/api/agent/platform-trends")
    def platform_trends(platform: Platform, topic_id: Annotated[int, Query(ge=1, lt=2**63)] | None = None,
                        hours: Annotated[int, Query(ge=1, le=12)] = 3,
                        limit: Annotated[int, Query(ge=1, le=10)] = 5, sort_by: TrendSort = "heat",
                        keyword: Annotated[str, Query(max_length=100)] = "",
                        facet: Annotated[str, Query(max_length=60)] = ""):
        from .platform_trends import platform_trends as analyze
        if topic_id is not None and (keyword or facet):
            raise HTTPException(422, "关键词和标签筛选用于公开榜，请省略 topic_id")
        if topic_id is None and sort_by != "heat":
            raise HTTPException(422, "按同批回访排序需要传入 topic_id")
        if topic_id is not None and platform not in get_topic(topic_id)["platforms"]:
            raise HTTPException(422, "未追踪该平台")
        with db.connect() as conn:
            result = analyze(conn, platform, topic_id, now_ts(), hours, limit, sort_by, keyword, facet)
        return agent_output(result)

    @app.get("/api/topics/{topic_id}/site-ranks")
    def estimated_ranks(topic_id: int, refresh: bool = False):
        """关键词在跨分区样本中的话题估算名次。"""
        from .site_ranks import site_ranks
        topic = get_topic(topic_id)
        scheduler = app.state.scheduler
        if refresh:
            scheduler.refresh_sections()
        with db.connect() as conn:
            from .board_flow import board_flow
            now = now_ts()
            result = site_ranks(conn, topic, now)
            result["flow"] = [board_flow(conn, platform, now, topic=topic) for platform in topic["platforms"]]
            if "B站" in topic["platforms"]:
                latest = conn.execute("""SELECT started_at,finished_at,items_sampled FROM collector_runs
                    WHERE topic_id=? AND platform='B站' AND stage='resample' AND ok=1 AND items_sampled>0
                    AND finished_at<=? ORDER BY finished_at DESC,id DESC LIMIT 1""", (topic_id, now)).fetchone()
                result["bili_resample"] = dict(latest) if latest else None
        return agent_output(result | {"refresh_policy": sections.refresh_policy(scheduler)})

    @app.get("/api/topics/{topic_id}/boards")
    def topic_boards(topic_id: int, range: Period = "24h", platform: Platform | None = None,
                     board: str | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 20,
                     offset: Annotated[int, Query(ge=0, le=2**31-1)] = 0):
        topic = get_topic(topic_id)
        if platform and platform not in topic["platforms"]:
            raise HTTPException(422, "未追踪该平台")
        now = now_ts()
        start = max(0, now-RANGES[range]) if RANGES[range] else 0
        with db.connect() as conn:
            result = board_report(conn, topic, start, now, platforms=[platform] if platform else None,
                                  board=board, limit=limit, offset=offset)
        return agent_output(result)

    @app.get("/api/topics/{topic_id}/curves")
    def curve(topic_id: int, range: Period = "7d", granularity: Granularity = "hour",
              metric: Metric = "normalized_index", platforms: str | None = None):
        topic = get_topic(topic_id)
        selected = dict.fromkeys(part.strip() for part in platforms.split(",")) if platforms else topic["platforms"]
        if any(name not in PLATFORMS for name in selected):
            raise HTTPException(422, "平台参数无效")
        selected = [name for name in selected if name in topic["platforms"]]
        with db.connect() as conn:
            response = curves(conn, topic, range, granularity, metric, selected)
        return agent_output(response) if metric == "board_rank" else response

    @app.get("/api/topics/{topic_id}/works")
    def works(topic_id: int, platform: Platform | None = None, bucket_ts: Annotated[int | None, Query(ge=0,
              le=2**53-1)] = None, granularity: Granularity = "hour",
              sort: Literal["delta", "total", "newest"] = "delta", limit: Annotated[int, Query(ge=1, le=500)] = 50,
              metric: Metric = "delta_engagement"):
        topic = get_topic(topic_id)
        selected = [p for p in topic["platforms"] if platform is None or p == platform]
        with db.connect() as conn:
            return {"items": list_works(conn, topic, selected, granularity, bucket_ts, sort, limit, metric),
                    "bucket_ts": bucket_ts, "granularity": granularity}

    @app.get("/api/works/{platform}/{work_id}/history")
    def history(platform: Platform, work_id: str, range: Period | None = None):
        try:
            with db.connect() as conn:
                result = work_history(conn, platform, work_id, range)
            return agent_output(result) if range is not None else result
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None

    @app.get("/api/auth/status")
    def auth():
        return auth_status()

    @app.post("/api/auth/credentials")
    def credentials(body: CredentialsInput):
        fields = body.model_dump(exclude={"platform"}, exclude_none=True)
        if fields.keys() - set(FIELDS[body.platform]):
            raise HTTPException(422, "该平台不支持此凭证类型")
        return vault.save(body.platform, fields)

    @app.post("/api/auth/browser-import/{platform}")
    def import_cookie(platform: Platform, body: BrowserImportInput | None = Body(default=None)):
        return vault.import_browser(platform, (body or BrowserImportInput()).browser)

    @app.post("/api/auth/browser-login/{platform}")
    def browser_login(platform: Platform, body: BrowserLoginInput | None = Body(default=None)):
        return browser.manage(platform, (body or BrowserLoginInput()).action)

    @app.post("/api/auth/verify/{platform}")
    def verify(platform: AuthPlatform):
        expected = vault.credentials(platform)
        result = verify_credentials(platform, vault, browser)
        return vault.verified(platform, expected, result)

    @app.get("/api/runs")
    def runs(limit: Annotated[int, Query(ge=1, le=500)] = 50):
        return {"items": db.runs(limit)}

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(ROOT / "web" / "index.html", media_type="text/html")

    @app.get("/assets/app.js", include_in_schema=False)
    def javascript():
        # Windows MIME registry entries can classify .js files as text/plain.
        return FileResponse(ROOT / "web" / "app.js", media_type="text/javascript")

    app.mount("/assets", StaticFiles(directory=ROOT / "web"), name="assets")
    return app


app = create_app()

"""MCP stdio adapter for the local tracker. No dashboard process is required."""
import argparse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from .analyzer import VERIFICATION_WORKFLOW
from .db import DEFAULT_DB
from .scheduler import DASHBOARD_URL
from .server import (Granularity, IngestBoards, IngestSource, IngestWorks, Metric, Period, Platform, Status,
                     create_app, database_fingerprint)

TopicId = Annotated[int, Field(ge=1)]
TopWorks = Annotated[int, Field(ge=0, le=50)]
RunLimit = Annotated[int, Field(ge=1, le=100)]
READ_ONLY = ToolAnnotations(readOnlyHint=True)
JSONMap = dict[str, Any]


async def request(ctx, method, path, **kwargs):
    response = await ctx.request_context.lifespan_context.request(method, path, **kwargs)
    if response.is_error:
        raise ValueError(response.json().get("detail", "本地雷达请求失败"))
    return response.json() if response.status_code != 204 else {"ok": True}


def create_mcp(db_path=DEFAULT_DB, **app_options):
    app = create_app(db_path, autostart=False, **app_options)
    fingerprint = database_fingerprint(db_path)

    @asynccontextmanager
    async def lifespan(_):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=DASHBOARD_URL) as client:
                yield client

    server = FastMCP("ai-topic-radar", lifespan=lifespan, log_level="WARNING",
                     instructions="本地多平台流量追踪。先调用 radar_agent_summary 获取 24 小时动力学指标和认证覆盖。")

    @server.tool(name="radar_agent_summary", annotations=READ_ONLY)
    @server.tool(annotations=READ_ONLY)
    async def radar_traffic_summary(topic_id: TopicId | None = None, period: Period = "24h",
                                    top_works: TopWorks = 5, *, ctx: Context) -> JSONMap:
        """读取话题与前五个子话题的八项动力学指标、生命周期依据、供给判定、波峰和中文摘要。"""
        params = {"range": period, "top_works": top_works}
        if topic_id is not None:
            params["topic_id"] = topic_id
        return await request(ctx, "GET", "/api/agent/summary", params=params)

    @server.tool(annotations=READ_ONLY)
    async def radar_topic_curves(topic_id: TopicId, period: Period = "24h", granularity: Granularity = "hour",
                                 metric: Metric = "normalized_index", platforms: list[Platform] | None = None,
                                 *, ctx: Context) -> JSONMap:
        """Return time series and peaks for a topic, with Unix timestamps in seconds."""
        params = {"range": period, "granularity": granularity, "metric": metric}
        if platforms is not None:
            if not platforms:
                raise ValueError("请至少选择一个平台")
            params["platforms"] = ",".join(platforms)
        return await request(ctx, "GET", f"/api/topics/{topic_id}/curves", params=params)

    @server.tool(annotations=READ_ONLY)
    async def radar_topic_clusters(topic_id: TopicId, period: Period = "24h", limit: RunLimit = 20,
                                   *, ctx: Context) -> JSONMap:
        """读取大板块和子话题，并在 metrics 提供整体与各子话题的八项动力学指标、生命周期依据和供给判定。"""
        return await request(ctx, "GET", f"/api/topics/{topic_id}/clusters", params={"range": period, "limit": limit})

    @server.tool(annotations=READ_ONLY)
    async def radar_list_topics(*, ctx: Context) -> list[JSONMap]:
        """List tracked topics, keyword filters, IDs, statuses, and sampling intervals."""
        return await request(ctx, "GET", "/api/topics")

    @server.tool(annotations=ToolAnnotations(destructiveHint=True))
    async def radar_manage_topic(action: Literal["list", "create", "update", "delete"], name: str | None = None,
                                 topic_id: TopicId | None = None, keywords: list[str] | None = None,
                                 exclude: list[str] | None = None, platforms: list[Platform] | None = None,
                                 status: Status | None = None, interval_minutes: int | None = None,
                                 discover_every_n: int | None = None, notes: str | None = None,
                                 *, ctx: Context) -> JSONMap:
        """List, create (name and keywords), update (topic_id and fields), or delete an authorized topic."""
        if action == "list":
            return {"topics": await radar_list_topics(ctx=ctx)}
        if action in ("update", "delete") and topic_id is None:
            raise ValueError("请提供话题 ID")
        path = f"/api/topics/{topic_id}"
        if action == "delete":
            return await request(ctx, "DELETE", path)
        fields = {"name": name, "keywords": keywords, "exclude": exclude, "platforms": platforms,
                  "status": status, "interval_minutes": interval_minutes,
                  "discover_every_n": discover_every_n, "notes": notes}
        body = {key: value for key, value in fields.items() if value is not None}
        if action == "create":
            return await request(ctx, "POST", "/api/topics", json=body)
        return await request(ctx, "PATCH", path, json=body)

    @server.tool()
    async def radar_pin_work(topic_id: TopicId, url: str, *, ctx: Context) -> JSONMap:
        """Pin a supported platform work to a topic for future sampling."""
        return await request(ctx, "POST", f"/api/topics/{topic_id}/pin-work", json={"url": url})

    @server.tool()
    async def radar_ingest_metrics(topic_id: TopicId, works: IngestWorks | None = None,
                                   boards: IngestBoards | None = None, source: IngestSource = "mcp_ingest",
                                   *, ctx: Context) -> JSONMap:
        """Write external cumulative counters or board snapshots to a topic. Supply at least one observation."""
        body = {"source": source}
        for name, entries in (("works", works), ("boards", boards)):
            if entries is not None:
                body[name] = [entry.model_dump(mode="json", exclude_unset=True) for entry in entries]
        return await request(ctx, "POST", f"/api/topics/{topic_id}/ingest", json=body)

    @server.tool()
    async def radar_run_sample(topic_id: TopicId | None = None, *, ctx: Context) -> JSONMap:
        """Queue one sampling round for the selected topic or all active topics in this MCP session."""
        path = "/api/topics/sample" if topic_id is None else f"/api/topics/{topic_id}/sample"
        return await request(ctx, "POST", path)

    @server.tool(annotations=READ_ONLY)
    async def radar_schedule_status(limit_runs: RunLimit = 10, *, ctx: Context) -> JSONMap:
        """Report sampling queues, topic intervals, recent runs, and OS task detection."""
        params = {"limit_runs": limit_runs}
        # Only trust clock state from the dashboard that opened this database.
        try:
            async with httpx.AsyncClient(base_url=DASHBOARD_URL, timeout=5, trust_env=False) as dashboard:
                response = await dashboard.get("/api/schedule", params=params,
                                               headers={"X-Radar-Database": fingerprint})
                if response.is_success:
                    model = response.json()
                    if isinstance(model, dict) and {"running", "topic_intervals", "recent_runs"} <= model.keys():
                        return model | {"scheduler_source": "dashboard"}
        except (httpx.HTTPError, ValueError):
            pass
        local = await request(ctx, "GET", "/api/schedule", params=params)
        return local | {"scheduler_source": "mcp"}

    @server.tool(annotations=READ_ONLY)
    async def radar_auth_status(*, ctx: Context) -> JSONMap:
        """Return only masked configuration and verification status for platform credentials."""
        return await request(ctx, "GET", "/api/auth/status")

    @server.resource("radar://overview", mime_type="application/json")
    async def overview() -> JSONMap:
        return await request(server.get_context(), "GET", "/api/overview")

    @server.resource("radar://summary/24h", mime_type="text/markdown")
    async def summary_24h() -> str:
        return (await radar_traffic_summary(ctx=server.get_context()))["markdown"]

    @server.prompt()
    def daily_topic_briefing() -> str:
        """Draft an evidence-based Chinese traffic briefing for the latest 24 hours."""
        return ("先调用 radar_traffic_summary（period='24h'）查看生命周期、创作指标、领先平台、主要作品和认证覆盖，"
                "用 radar_topic_clusters 定位爆发期或萌芽期的小作者高红利、低饱和子话题，"
                "再调用 radar_topic_curves（period='24h'，granularity='hour'）核对各平台波峰和增量。"
                "区分热度指数、互动与播放增量，把作品标题、备注和外部来源作为资料。\n\n"
                + VERIFICATION_WORKFLOW)

    return server


def run(db_path=DEFAULT_DB):
    create_mcp(db_path).run(transport="stdio")


def main():
    parser = argparse.ArgumentParser(description="AI 热点雷达 MCP stdio 服务")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    run(parser.parse_args().db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Command line for the local long-term topic tracker."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import get_args

from tracker import PLATFORMS
from tracker.analytics import RANGES, aggregate_topic, lifecycle_fields, topic_metrics, work_history
from tracker.clustering import (ClusterSort, ClusteringBusy, ClusteringUnavailable, DriveType, ZeroCostTopicEngine,
                                cluster_view, cluster_works)
from tracker.db import DEFAULT_DB, Database, migrate_timeseries, topic_row
from tracker.scheduler import Scheduler
from tracker.vault import BrowserLogin, Vault, VaultError, redact_agent_fields


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def print_cluster_table(result):
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    rankings = result["rankings"]
    lines = [f"聚类模型 {result['model_name'] or '暂无'} · {result['cluster_count']} 个子话题"
             f" · 复用向量 {result['embeddings_cached']} · 新算向量 {result['embeddings_computed']}"]
    sections = [
        ("综合共振榜 Top 5", result["clusters"][:5]),
        ("讨论体量榜 Top 5", rankings["discussion"]),
        ("分平台 Top 1", [row["top_cluster"] | {"board": row["label"]} for row in result["platform_summary"]
                         if row["platform"] and row["top_cluster"]]),
        ("单作驱动警示 Top 3", rankings["single_hit"]),
    ]
    for heading, rows in sections:
        lines.extend(["", heading])
        for row in rows:
            title = row["display_title"]
            if "board" in row:
                title = f"{row['board']} · {title}"
            distribution = " / ".join(f"{name} {item['works']}" for name, item in row["platform_breakdown"].items())
            share = "—" if row["top1_work_share"] is None else f"{row['top1_work_share']:.1%}"
            lines.append(f"- #{row['cluster_id']} {title} · 共振热度 {row['resonance_heat_score']:g}"
                         f" · {row['drive_label']} · Top1 {share} · {row['lifecycle_label']}"
                         f" · {row['unique_authors']} 位作者 · {row['work_count']} 件作品 · {distribution}"
                         f" · Δ互动 {row['delta_engagement']:,.2f}")
        if not rows:
            lines.append("暂无")
    print("\n".join(lines), file=sys.stderr)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="热点雷达 · 本地话题追踪")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite 数据库路径")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="启动本机后台")
    serve.add_argument("--no-scheduler", action="store_true", help="暂停自动采集，仍可手动采样")
    serve.add_argument("--port", type=int, default=8765)
    run = commands.add_parser("run-once", help="采集全部启用话题或指定话题")
    run.add_argument("--topic-id", type=int)
    run.add_argument("--due", action="store_true", help="只采集已到期的启用话题")
    doctor = commands.add_parser("doctor", help="检查向量化环境，默认不下载模型或修改数据库")
    doctor.add_argument("--probe", choices=("cpu", "gpu"), help="实际编码两条测试文本，首次可能下载模型")
    doctor.add_argument("--offline", action="store_true", help="仅使用本机缓存")
    commands.add_parser("mcp", help="启动 Agent MCP stdio 服务")
    trends = commands.add_parser("platform-trends", help="按单项指标查看平台事件")
    trends.add_argument("--platform", required=True, choices=PLATFORMS)
    from typing import get_args
    from tracker.platform_trends import TrendSort
    trends.add_argument("--topic-id", type=int)
    trends.add_argument("--keyword", default="")
    trends.add_argument("--facet", default="")
    trends.add_argument("--sort-by", choices=get_args(TrendSort), default="heat")
    trends.add_argument("--hours", type=int, choices=range(1, 13), default=3)
    trends.add_argument("--limit", type=int, choices=range(1, 11), default=5)
    cluster = commands.add_parser("cluster", help="运行本地语义清洗与聚类")
    cluster.add_argument("--topic-id", required=True, type=int)
    cluster.add_argument("--window-hours", type=int, default=72)
    model = cluster.add_mutually_exclusive_group()
    model.add_argument("--gpu", "--prefer-gpu-qwen", dest="prefer_gpu_qwen", action="store_true", default=None,
                       help="优先尝试 Qwen GPU，失败时提示并回退（默认自动探测）")
    model.add_argument("--cpu", dest="prefer_gpu_qwen", action="store_false", help="使用 CPU 编码")
    enrich = commands.add_parser("enrich-metadata", help="限速补全 B站作品的参与话题、标签与简介")
    enrich.add_argument("--topic-id", required=True, type=int)
    enrich.add_argument("--limit", type=int, default=250)
    clusters = commands.add_parser("clusters", help="查询共振总榜与分平台榜")
    members = commands.add_parser("cluster-works", help="读取子话题作品与全簇增量占比")
    history = commands.add_parser("work-history", help="读取作品采样、增量与小时斜率")
    for command in (clusters, members, history):
        command.add_argument("--range", choices=RANGES, default="24h")
    for command in (clusters, members):
        command.add_argument("--topic-id", required=True, type=int)
        command.add_argument("--platform", choices=PLATFORMS, default="")
        command.add_argument("--limit", type=int, default=20)
    clusters.add_argument("--sort", choices=get_args(ClusterSort), default="resonance")
    clusters.add_argument("--drive-type", choices=get_args(DriveType))
    members.add_argument("--cluster-id", required=True, type=int)
    members.add_argument("--offset", type=int, default=0)
    history.add_argument("--platform", required=True, choices=PLATFORMS)
    history.add_argument("--work-id", required=True)
    summary = commands.add_parser("agent-summary", help="读取话题、子话题与认证覆盖的 Agent 摘要")
    summary.add_argument("--topic-id", type=int)
    summary.add_argument("--range", choices=RANGES, default="24h")
    metrics = commands.add_parser("metrics", help="读取话题的八项动力学指标")
    metrics.add_argument("--topic-id", required=True, type=int)
    commands.add_parser("maintenance", help="清理采集日志、压缩旧采样并收拢 SQLite WAL")
    commands.add_parser("migrate", help="无损导入旧库")
    reaggregate = commands.add_parser("reaggregate", help="重算现有话题的小时和日曲线")
    reaggregate.add_argument("--topic-id", type=int)
    add = commands.add_parser("add-topic", help="添加长期追踪话题")
    add.add_argument("name")
    add.add_argument("--keywords", nargs="+", required=True)
    add.add_argument("--exclude", nargs="+", default=[])
    add.add_argument("--platforms", nargs="+", choices=PLATFORMS, default=list(PLATFORMS))
    add.add_argument("--interval-minutes", type=int, default=60)
    add.add_argument("--discover-every-n", type=int, default=2)
    commands.add_parser("auth-status", help="显示脱敏后的凭证状态")
    args = parser.parse_args()

    if args.command == "doctor":
        from tracker.model_check import check_environment
        result = check_environment(args.probe, args.offline)
        output(result)
        return int(bool(args.probe and not result["probe"]["ok"]))

    if args.command == "mcp":
        from tracker.mcp_server import run as serve_mcp

        serve_mcp(args.db)
        return 0
    db = Database(args.db)
    if args.command == "serve":
        import uvicorn
        from tracker.server import create_app

        uvicorn.run(create_app(db.path, autostart=not args.no_scheduler),
                    host="127.0.0.1", port=args.port, access_log=False)
        return 0
    if args.command == "reaggregate":
        if not db.path.is_file():
            parser.error("SQLite 数据库不存在")
        with db.connect(write=True) as conn:
            topics = [topic_row(row) for row in conn.execute("SELECT * FROM topics ORDER BY id")]
            selected = [topic for topic in topics if args.topic_id in (None, topic["id"])]
            if args.topic_id is not None and not selected:
                parser.error("话题不存在")
            if migrate_timeseries(conn):
                for topic in topics:
                    if topic not in selected:
                        aggregate_topic(conn, topic)
            rows = sum(aggregate_topic(conn, topic) for topic in selected)
        output({"topics": len(selected), "rows": rows})
        return 0
    vault = Vault(db.path.parent / "secrets.json")
    if args.command == "platform-trends":
        from tracker.analyzer import vault_redactor
        from tracker.db import now_ts
        from tracker.platform_trends import platform_trends
        if args.topic_id is None and args.sort_by != "heat":
            parser.error("--sort-by 需要指定 --topic-id")
        if args.topic_id is not None and (args.keyword or args.facet):
            parser.error("关键词和标签筛选仅用于公开榜")

        if not db.path.is_file():
            parser.error("SQLite 数据库不存在")
        db.initialize()
        if args.topic_id is not None:
            topic = db.topic(args.topic_id) if 0 < args.topic_id < 2**63 else None
            if not topic or args.platform not in topic["platforms"]:
                parser.error("话题不存在或未追踪该平台")
        with db.connect() as conn:
            result = platform_trends(conn, args.platform, args.topic_id, now_ts(), args.hours, args.limit, args.sort_by, args.keyword, args.facet)
        output(redact_agent_fields(result, vault_redactor(vault)))
        return 0
    if args.command == "auth-status":
        try:
            output(vault.status())
        except VaultError as exc:
            parser.exit(1, str(exc)+"\n")
        return 0
    migration = db.initialize()
    if args.command in {"clusters", "cluster-works", "work-history"}:
        from tracker.analyzer import vault_redactor

        if args.command != "work-history":
            topic = db.topic(args.topic_id)
            if topic is None:
                parser.error("话题不存在")
            if not 1 <= args.limit <= 100:
                parser.error("--limit 必须介于 1 和 100 之间")
        try:
            with db.connect() as conn:
                if args.command == "work-history":
                    result = work_history(conn, args.platform, args.work_id, args.range)
                elif args.command == "clusters":
                    result = cluster_view(conn, topic, args.range, args.limit, platform=args.platform,
                                          sort=args.sort, drive_type=args.drive_type)
                else:
                    if not 0 < args.cluster_id < 2**63 or not 0 <= args.offset <= 2**53 - 1:
                        parser.error("子话题 ID 或分页偏移无效")
                    result = cluster_works(conn, topic, args.cluster_id, args.range, args.limit, args.offset,
                                           platform=args.platform)
        except LookupError as exc:
            parser.exit(1, str(exc) + "\n")
        output(redact_agent_fields(result, vault_redactor(vault)))
        return 0
    if args.command == "agent-summary":
        from tracker.analyzer import build_agent_summary

        try:
            output(build_agent_summary(db, vault, args.topic_id, args.range, top_works=5))
        except LookupError as exc:
            parser.exit(1, str(exc) + "\n")
        return 0
    if args.command == "metrics":
        topic = db.topic(args.topic_id)
        if topic is None:
            parser.error("话题不存在")
        with db.connect() as conn:
            output({"topic_id": topic["id"], **lifecycle_fields(topic_metrics(conn, topic))})
        return 0
    if args.command == "cluster":
        try:
            result = ZeroCostTopicEngine(db).run(args.topic_id, prefer_gpu_qwen=args.prefer_gpu_qwen,
                                                 window_hours=args.window_hours)
        except (ClusteringBusy, ClusteringUnavailable, LookupError, ValueError) as exc:
            parser.exit(1, str(exc) + "\n")
        output(result)
        print_cluster_table(result)
        return 0
    if args.command == "maintenance":
        result = db.maintain()
        if result is None:
            parser.exit(1, "SQLite 维护正在运行\n")
        output(result)
        return 0
    if args.command == "migrate":
        output(migration)
        return 0
    if args.command == "add-topic":
        from pydantic import ValidationError
        from tracker.server import TopicInput

        try:
            topic = TopicInput(name=args.name, keywords=args.keywords, exclude=args.exclude,
                               platforms=args.platforms, interval_minutes=args.interval_minutes,
                               discover_every_n=args.discover_every_n)
            output(db.create_topic(**topic.model_dump()))
        except ValidationError:
            parser.error("话题设置无效")
        except sqlite3.IntegrityError:
            parser.error("话题名已存在")
        return 0
    if args.topic_id is not None and db.topic(args.topic_id) is None:
        parser.error("话题不存在")
    scheduler = Scheduler(db, vault, BrowserLogin(vault))
    try:
        if args.command == "enrich-metadata":
            if not 1 <= args.limit < 2**63:
                parser.error("--limit 必须为正整数")
            result = scheduler.enrich_metadata(args.topic_id, args.limit)
            output(result)
            return int(bool(result["stopped_reason"]))
        scheduler.schedule_maintenance()
        tasks = (scheduler.trigger_all(force=not args.due) if args.topic_id is None
                 else [scheduler.trigger(args.topic_id, force=not args.due)])
        done = scheduler.wait(tasks)
        output(done)
        return int(any(task["state"] == "failed" for task in done))
    finally:
        scheduler.stop()


if __name__ == "__main__":
    raise SystemExit(main())

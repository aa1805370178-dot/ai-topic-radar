"""Command line for the local long-term topic tracker."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from tracker import PLATFORMS
from tracker.analytics import RANGES, aggregate_topic, lifecycle_fields, topic_metrics
from tracker.clustering import ClusteringBusy, ClusteringUnavailable, ZeroCostTopicEngine
from tracker.db import DEFAULT_DB, Database, migrate_timeseries, topic_row
from tracker.scheduler import Scheduler
from tracker.vault import BrowserLogin, Vault, VaultError


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def print_cluster_table(result):
    def number(value, suffix="", spec=".4g"):
        return "—" if value is None else format(value, spec) + suffix

    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    model = result["model_name"] or "暂无"
    lines = ["子话题前 5 名（按 24 小时互动增量）",
             "| 子话题 | 生命周期 | 新作品/小时 | 播放/小时（基线倍数） | 流量加速度（基线变化） | 新作者（基线倍数） | 跨平台 | 小作者超额 | 供给倍数（饱和指数） |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for cluster in result["clusters"][:5]:
        metrics = cluster["metrics"]
        basis = {"views": "（播放）", "engagement": "（互动）", None: ""}[metrics["outperformance_basis"]]
        cells = [cluster["display_title"].replace("|", "｜"), cluster["lifecycle_label"],
                 number(metrics["new_works_velocity"]),
                 f"{number(metrics['views_per_hour'])}（{number(metrics['views_growth_ratio'], '×')}）",
                 f"{number(metrics['traffic_acceleration'], spec='+.4g')}（{number(metrics['acceleration_ratio'], spec='+.1%')}）",
                 f"{metrics['new_authors_growth']}（{number(metrics['author_growth_rate'], '×')}）",
                 f"{metrics['active_platforms_count']}/{metrics['enabled_platforms_count']}",
                 f"{number(metrics['small_creator_outperformance'], '×')}{basis}",
                 f"{number(metrics['supply_growth_rate'], '×')}（{number(metrics['supply_saturation_index'])}）"]
        lines.append("| " + " | ".join(cells) + " |")
    print(f"聚类模型：{model} · {result['cluster_count']} 个子话题", file=sys.stderr)
    print("\n".join(lines) if result["clusters"] else "暂无子话题可展示。", file=sys.stderr)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="AI 热点雷达 · 本地话题追踪")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite 数据库路径")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="启动本机后台")
    serve.add_argument("--no-scheduler", action="store_true", help="暂停自动采集，仍可手动采样")
    serve.add_argument("--port", type=int, default=8765)
    run = commands.add_parser("run-once", help="采集全部启用话题或指定话题")
    run.add_argument("--topic-id", type=int)
    run.add_argument("--due", action="store_true", help="只采集已到期的启用话题")
    commands.add_parser("mcp", help="启动 Agent MCP stdio 服务")
    cluster = commands.add_parser("cluster", help="运行本地语义清洗与聚类")
    cluster.add_argument("--topic-id", required=True, type=int)
    cluster.add_argument("--window-hours", type=int, default=72)
    model = cluster.add_mutually_exclusive_group()
    model.add_argument("--gpu", "--prefer-gpu-qwen", dest="prefer_gpu_qwen", action="store_true", default=None,
                       help="优先尝试 Qwen GPU，失败时提示并回退（默认自动探测）")
    model.add_argument("--cpu", dest="prefer_gpu_qwen", action="store_false", help="使用 CPU 编码")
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
    if args.command == "auth-status":
        try:
            output(vault.status())
        except VaultError as exc:
            parser.exit(1, str(exc)+"\n")
        return 0
    migration = db.initialize()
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

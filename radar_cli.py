"""Command line for the local long-term topic tracker."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from tracker import PLATFORMS
from tracker.analytics import aggregate_topic
from tracker.db import DEFAULT_DB, Database, topic_row
from tracker.scheduler import Scheduler
from tracker.vault import BrowserLogin, Vault, VaultError


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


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
    commands.add_parser("migrate", help="无损导入旧库")
    commands.add_parser("reaggregate", help="重算现有话题的小时和日曲线")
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
            rows = sum(aggregate_topic(conn, topic, since=0) for topic in topics)
        output({"topics": len(topics), "rows": rows})
        return 0
    vault = Vault(db.path.parent / "secrets.json")
    if args.command == "auth-status":
        try:
            output(vault.status())
        except VaultError as exc:
            parser.exit(1, str(exc)+"\n")
        return 0
    migration = db.initialize()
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
        tasks = (scheduler.trigger_all(force=not args.due) if args.topic_id is None
                 else [scheduler.trigger(args.topic_id, force=not args.due)])
        done = scheduler.wait(tasks)
        output(done)
        return int(any(task["state"] == "failed" for task in done))
    finally:
        scheduler.stop()


if __name__ == "__main__":
    raise SystemExit(main())

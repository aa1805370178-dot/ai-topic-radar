"""Launcher for the installed desktop build. No external Python or PATH required."""
import ctypes
import json
import subprocess
import sys
import time
import traceback
import webbrowser
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler

ROOT = Path(__file__).resolve().parent
HOME = ROOT.parent
PYTHON = ROOT / "runtime" / "python.exe"
URL = "http://127.0.0.1:8765"


def prepare():
    from package_agent_plugin import package
    from tracker.db import Database, DEFAULT_DB
    from tracker.mcp_server import create_mcp

    Database(DEFAULT_DB).initialize()
    create_mcp()
    package(ROOT / "agent-plugin")


def online():
    try:
        with build_opener(ProxyHandler({})).open(URL + "/ping", timeout=1) as response:
            if response.geturl() == URL + "/ping" and json.load(response).get("service") == "ai-topic-radar":
                return True
    except (HTTPError, ValueError, AttributeError):
        pass
    except OSError:
        return False
    raise RuntimeError("本机 8765 端口已被其他服务占用，请关闭占用程序后再启动。")


def launch():
    if not online():
        with (HOME / "dashboard.log").open("ab") as log:
            process = subprocess.Popen([PYTHON, ROOT / "radar_cli.py", "serve"], cwd=ROOT,
                                       creationflags=subprocess.CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=log)
        for _ in range(60):
            if online():
                break
            if process.poll() is not None:
                raise RuntimeError("启动失败，请查看安装目录下的 dashboard.log。")
            time.sleep(.5)
        else:
            raise RuntimeError("服务启动超时，请稍后再次双击桌面快捷方式。")
    webbrowser.open(URL + "/#sections")


if __name__ == "__main__":
    try:
        if "--prepare" in sys.argv:
            prepare()
        else:
            launch()
    except Exception as exc:
        log = HOME / "startup.log"
        log.write_text(traceback.format_exc(), encoding="utf-8")
        if "--prepare" not in sys.argv:
            ctypes.windll.user32.MessageBoxW(0, f"{exc}\n诊断日志保存在 {log}", "热点雷达", 16)
        sys.exit(1)

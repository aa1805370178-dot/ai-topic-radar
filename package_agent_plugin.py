"""Stage only the distributable Agent plugin files for local client installation."""
import json
import os
import sys
from zipfile import ZIP_DEFLATED, ZipFile
from pathlib import Path
from shutil import copyfile

ROOT = Path(__file__).resolve().parent
MCP_CONFIGS = {".mcp.json", "mcp_config.json"}
FILES = (".mcp.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json",
         "plugin.json", "mcp_config.json", "skills/ai-topic-radar/SKILL.md",
         "plugins/dsh-ai-topic-radar/icon.svg", "plugins/dsh-ai-topic-radar/README.md",
         "docs/AGENT_SETUP.md", "docs/CREDENTIALS.md", "docs/MODELS.md", "docs/SAMPLING.md", "docs/RANKING.md",
         "docs/BOARD_INDEX.md", "README.md", "README.zh-CN.md", "DESIGN.md", "LICENSE", "DISCLAIMER.md",
         "plugins/dsh-ai-topic-radar/lib/index.js", "plugins/dsh-ai-topic-radar/package.json",
         "plugins/dsh-ai-topic-radar/locale/en.json", "plugins/dsh-ai-topic-radar/locale/zh.json",
         "plugins/dsh-ai-topic-radar/cordis.patch.yml", "plugins/dsh-ai-topic-radar/LICENSE")
DSH_SKILL = "plugins/dsh-ai-topic-radar/skills/ai-topic-radar/SKILL.md"
EXTRAS = ("codex.toml", "安装DSH.cmd", "快速接入.txt", DSH_SKILL)


def package(destination=None):
    destination = destination or ROOT / "dist" / "agent-plugin"
    marketplace = Path(".agents/plugins/marketplace.json")
    # Make the staged directory self-contained as a local Codex marketplace.
    catalog = json.loads((ROOT / marketplace).read_text(encoding="utf-8"))
    catalog["plugins"][0]["source"]["path"] = "."
    if destination.parent.is_symlink() or destination.is_symlink() or any(
        path.is_symlink() or (path.is_file() and path.relative_to(destination).as_posix()
                              not in (*FILES, *EXTRAS, marketplace.as_posix()))
        for path in destination.rglob("*")
    ):
        raise SystemExit("dist/agent-plugin contains unexpected files. Use a clean destination.")
    venv_python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python = venv_python if venv_python.is_file() else Path(sys.executable)
    cli = ROOT / "radar_cli.py"
    def quoted(value):
        return json.dumps(str(value), ensure_ascii=False)

    for name in FILES:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name in MCP_CONFIGS:
            config = json.loads((ROOT / name).read_text(encoding="utf-8"))
            config["mcpServers"]["ai-topic-radar"].update(command=str(python), args=[str(cli), "mcp"])
            target.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        elif name.endswith("cordis.patch.yml"):
            patch = (ROOT / name).read_text(encoding="utf-8")
            patch = patch.replace('startCommand: ""', f'startCommand: [{quoted(python)}, {quoted(cli)}, "serve"]')
            target.write_text(patch.replace('startCwd: ""', f'startCwd: {quoted(ROOT)}'), encoding="utf-8")
        else:
            copyfile(ROOT / name, target)
    (destination / DSH_SKILL).parent.mkdir(parents=True, exist_ok=True)
    copyfile(ROOT / "skills/ai-topic-radar/SKILL.md", destination / DSH_SKILL)
    (destination / marketplace).parent.mkdir(parents=True, exist_ok=True)
    (destination / marketplace).write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    (destination / "codex.toml").write_text(
        f'[mcp_servers.ai-topic-radar]\ncommand = {quoted(python)}\nargs = [{quoted(cli)}, "mcp"]\n',
        encoding="utf-8")
    (destination / "安装DSH.cmd").write_text(
        '@echo off\ncd /d "%~dp0"\nwhere dsh >nul 2>&1 || (echo Please install DSH first. & pause & exit /b 1)\n'
        'call dsh plugin --profile web add "%~dp0plugins\\dsh-ai-topic-radar"\n'
        'if errorlevel 1 (echo DSH installation failed. & pause & exit /b 1)\necho Restart DSH web.\npause\n',
        encoding="ascii")
    (destination / "快速接入.txt").write_text(
        "热点雷达 · 本机插件配置\n\nDSH 已安装的用户双击「安装DSH.cmd」，然后重启 web 配置。\n"
        "通用 MCP 客户端导入 mcp_config.json，已有其他服务时合并 mcpServers 节点。\n"
        "Codex 可将 codex.toml 的配置段合并到用户配置。以上方式选一种，避免重复注册。\n"
        "可直接问 Agent「用 radar_section_rankings 查总榜，再用 radar_section_curves 对比第一名近 24 小时的四站曲线」。\n"
        "这些路径对应当前电脑。换电脑后请在新机安装雷达并使用安装时生成的新配置。\n",
        encoding="utf-8-sig")
    return destination


def antigravity(folder):
    """Antigravity has a separate manifest and a hard limit on prefixed tool names."""
    target = folder.parent / "agy-plugin"
    files = ("plugin.json", "skills/ai-topic-radar/SKILL.md", "plugins/dsh-ai-topic-radar/icon.svg",
             "LICENSE", "mcp_config.json")
    if target.is_symlink() or any(p.is_symlink() or (p.is_file() and p.relative_to(target).as_posix() not in files)
                                  for p in target.rglob("*")):
        raise SystemExit("dist/agy-plugin contains unexpected files. Use a clean destination.")
    for name in files:
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if name == "mcp_config.json":
            config = json.loads((folder / name).read_text(encoding="utf-8"))
            servers = config["mcpServers"]
            servers["local"] = servers.pop("ai-topic-radar")
            dest.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            copyfile(folder / name, dest)
    return target


if __name__ == "__main__":
    folder = package()
    antigravity(folder)
    with ZipFile(folder.parent / "热点雷达-Agent本机配置.zip", "w", ZIP_DEFLATED) as archive:
        for name in (*FILES, *EXTRAS, ".agents/plugins/marketplace.json"):
            archive.write(folder / name, "agent-plugin/" + name)
    # The standalone DSH plugin calls a running dashboard, with no machine-specific paths.
    with ZipFile(folder.parent / "热点雷达-DSH插件.zip", "w", ZIP_DEFLATED) as archive:
        archive.write(folder / DSH_SKILL, DSH_SKILL.removeprefix("plugins/"))
        for name in FILES:
            if name.startswith("plugins/dsh-ai-topic-radar/"):
                archive.write(ROOT / name, name.removeprefix("plugins/"))
    print(folder)

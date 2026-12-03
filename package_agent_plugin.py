"""Stage only the distributable Agent plugin files for local client installation."""
import json
import os
import sys
from pathlib import Path
from shutil import copyfile

ROOT = Path(__file__).resolve().parent
MCP_CONFIGS = {".mcp.json", "mcp_config.json"}
FILES = (".mcp.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json",
         "plugin.json", "mcp_config.json", "skills/ai-topic-radar/SKILL.md",
         "plugins/dsh-ai-topic-radar/icon.svg", "plugins/dsh-ai-topic-radar/README.md",
         "docs/AGENT_SETUP.md", "docs/CREDENTIALS.md", "README.md", "LICENSE")


def package():
    destination = ROOT / "dist" / "agent-plugin"
    marketplace = Path(".agents/plugins/marketplace.json")
    # Make the staged directory self-contained as a local Codex marketplace.
    catalog = json.loads((ROOT / marketplace).read_text(encoding="utf-8"))
    catalog["plugins"][0]["source"]["path"] = "."
    if destination.parent.is_symlink() or destination.is_symlink() or any(
        path.is_symlink() or (path.is_file() and path.relative_to(destination).as_posix()
                              not in (*FILES, marketplace.as_posix()))
        for path in destination.rglob("*")
    ):
        raise SystemExit("dist/agent-plugin contains unexpected files. Use a clean destination.")
    venv_python = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python = venv_python if venv_python.is_file() else Path(sys.executable)
    for name in FILES:
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if name in MCP_CONFIGS:
            config = json.loads((ROOT / name).read_text(encoding="utf-8"))
            config["mcpServers"]["ai-topic-radar"]["command"] = str(python)
            target.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        else:
            copyfile(ROOT / name, target)
    (destination / marketplace).parent.mkdir(parents=True, exist_ok=True)
    (destination / marketplace).write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    print(destination)


if __name__ == "__main__":
    package()

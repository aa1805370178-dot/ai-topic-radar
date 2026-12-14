"""Build the offline x64 desktop installer with 64-bit CPython 3.13 on Windows."""
import hashlib
import os
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile

from package_agent_plugin import FILES

ROOT = Path(__file__).resolve().parent
BUILD = ROOT / "build"
RUNTIME = BUILD / "portable" / "runtime"
EMBED = "python-3.13.17-embed-amd64.zip"
DIGEST = "9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38"
PROJECT = (*FILES, ".agents/plugins/marketplace.json", "package_agent_plugin.py", "radar_cli.py",
           "daily.py", "daily_sources.py", "ranking.py", "boards.py", "sources.py", "radar.py",
           "web/app.js", "web/index.html", "web/styles.css")


def runtime():
    RUNTIME.mkdir(parents=True, exist_ok=True)
    archive = BUILD / EMBED
    if not archive.exists():
        with urlopen("https://www.python.org/ftp/python/3.13.17/" + EMBED, timeout=90) as response:
            content = response.read()
        if hashlib.sha256(content).hexdigest() != DIGEST:
            raise ValueError("Unexpected Windows runtime digest")
        archive.write_bytes(content)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != DIGEST:
        raise ValueError("Unexpected Windows runtime digest")
    with ZipFile(archive) as embedded:
        embedded.extractall(RUNTIME)
    (RUNTIME / "python313._pth").write_text("python313.zip\n.\n..\nLib/site-packages\nimport site\n", encoding="ascii")
    packages = RUNTIME / "Lib" / "site-packages"
    deps = ROOT / "requirements.txt"
    installed = RUNTIME / ".requirements"
    if not installed.exists() or installed.read_bytes() != deps.read_bytes():
        if packages.exists():
            raise SystemExit("Use a clean build/portable/runtime/Lib for changed dependencies.")
        subprocess.run([sys.executable, "-m", "pip", "install", "--no-compile", "--only-binary=:all:",
                        "--target", packages, "-r", deps], check=True)
        installed.write_bytes(deps.read_bytes())
    subprocess.run([RUNTIME / "python.exe", "-c",
                    "import fastapi,uvicorn,browser_cookie3,playwright,mcp,win32api,sqlite3"], check=True)


def build():
    if sys.platform != "win32" or sys.version_info[:2] != (3, 13) or sys.maxsize < 2**32:
        raise SystemExit("Build with py -3.13 package_windows.py on Windows x64.")
    runtime()
    payload = BUILD / "payload.zip"
    with ZipFile(payload, "w", ZIP_DEFLATED, compresslevel=5) as package:
        for name in PROJECT:
            package.write(ROOT / name, name)
        for path in (ROOT / "tracker").rglob("*.py"):
            package.write(path, path.relative_to(ROOT))
        package.write(ROOT / "windows/desktop.py", "desktop.py")
        for path in RUNTIME.rglob("*"):
            if path.is_relative_to(RUNTIME / "Lib/site-packages/bin"):
                continue  # pip console launchers contain paths to the build interpreter.
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                package.write(path, path.relative_to(RUNTIME.parent))
    code = (ROOT / "windows/Setup.cs").read_text(encoding="utf-8")
    source = BUILD / "Setup.cs"
    source.write_text(code.replace("BUILD_ID", hashlib.sha256(payload.read_bytes()).hexdigest()[:12]),
                      encoding="utf-8-sig")
    compiler = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    output = dist / "热点雷达-一键安装-x64.exe"
    subprocess.run([compiler, "/nologo", "/platform:x64", "/optimize+", "/target:exe", "/out:" + str(output),
                    "/reference:System.IO.Compression.dll,System.IO.Compression.FileSystem.dll,System.Windows.Forms.dll",
                    f"/resource:{payload},payload", source], check=True)
    print(output)


if __name__ == "__main__":
    build()

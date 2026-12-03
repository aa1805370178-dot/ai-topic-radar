"""Build the phone source bundle from an explicit allowlist and a pinned PyPI wheel."""
import argparse
import hashlib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
TZDATA_SHA256 = "0a10eec6e13ef16b627fabed9a5f2ba61a62b1c67f327305f4e7e412a70b4aec"
FILES = ("radar.py", "boards.py", "ranking.py", "sources.py", "config.json",
         "termux-start.sh", "Android部署.md", "README.md")


def main():
    parser = argparse.ArgumentParser(description="打包 Termux 手机部署包")
    parser.add_argument("wheel", type=Path, help="PyPI 官方 tzdata 2026.6 通用 wheel")
    wheel = parser.parse_args().wheel
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != TZDATA_SHA256:
        parser.error("tzdata wheel 的 SHA-256 与固定版本不一致")
    out = ROOT/"dist"/"ai-radar-termux.zip"
    out.parent.mkdir(exist_ok=True)
    with ZipFile(out.with_suffix(".tmp"), "w", ZIP_DEFLATED) as bundle, ZipFile(wheel) as zone:
        for name in FILES:
            content = (ROOT/name).read_bytes()
            if name.endswith(".sh"):
                content = content.replace(b"\r\n", b"\n")
            bundle.writestr(name, content)
        for name in zone.namelist():
            bundle.writestr(name, zone.read(name))
    out.with_suffix(".tmp").replace(out)
    print(out)


if __name__ == "__main__":
    main()

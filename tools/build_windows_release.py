"""Build a fresh Windows folder or a legacy-compatible, configuration-free update payload."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = "Windows文件整理助手"
COMPANIONS = (
    "file_helper.py", "config_manager.py", "updater.py", "VERSION.txt",
    "README.md", "user_config.example.yaml",
)
# Whitelist distributable files. Never walk the user's installation or copy active settings.
PAYLOAD = (f"{APP}.exe", "_internal", "engine", "updater.exe", *COMPANIONS)
DEFAULTS = "config.default.yaml"


def build(stage: Path) -> Path:
    dist = stage / "dist"
    specs = stage / "spec"
    specs.mkdir()

    def freeze(name: str, entry: str, *options: str) -> None:
        subprocess.run([
            sys.executable, "-m", "PyInstaller", "--noconfirm", "--noupx", "--log-level", "WARN",
            "--specpath", str(specs), "--distpath", str(dist), "--workpath", str(stage / "work"),
            "--paths", str(ROOT), "--name", name, *options, str(ROOT / entry),
        ], check=True, cwd=ROOT)

    freeze(APP, "launcher_gui.py", "--onedir", "--windowed", "--collect-all", "customtkinter",
           "--collect-all", "certifi")
    # The updater is copied out of the install directory before it starts.
    freeze("updater", "updater.py", "--onefile", "--windowed", "--collect-all", "customtkinter")
    freeze("OrganizerRuntime", "tools/organizer_runtime.py", "--onedir", "--console",
           "--hidden-import", "file_helper", "--hidden-import", "yaml")
    app = dist / APP
    (dist / "OrganizerRuntime").rename(app / "engine")
    (dist / "updater.exe").rename(app / "updater.exe")
    for name in COMPANIONS:
        shutil.copy2(ROOT / name, app / name)
    factory = app / "_internal" / "factory"
    factory.mkdir()
    shutil.copy2(ROOT / DEFAULTS, factory / DEFAULTS)
    return app


def assemble(built: Path, target: Path, *, update_only: bool) -> None:
    """Use the same pristine build for fresh installs and updates. Never overlay a directory."""
    target.mkdir()
    for name in PAYLOAD:
        if update_only and Path(name).suffix.casefold() in {".yaml", ".yml"}:
            continue
        source = built / name
        if source.is_dir():
            shutil.copytree(source, target / name)
        else:
            shutil.copy2(source, target / name)
    factory = target / "_internal" / "factory" / DEFAULTS
    if not factory.is_file():
        raise ValueError("缺少出厂规则模板。")
    if not update_only:
        shutil.copy2(factory, target / DEFAULTS)
        (target / "config.default.sha256").write_text(
            hashlib.sha256(factory.read_bytes()).hexdigest() + "\n", encoding="ascii",
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="构建 Windows 文件整理助手到全新目录。")
    parser.add_argument("--output", type=Path, required=True, help="新的输出文件夹，不能已存在")
    parser.add_argument("--update-only", action="store_true",
                        help="生成旧版本也能安全安装的升级目录，根目录不携带正在使用的规则文件")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("请在 Windows 系统中构建。")
    output = args.output.resolve()
    if output.exists():
        parser.error("输出目录已存在，请使用新的目录。")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="organizer-build-") as temp, \
            tempfile.TemporaryDirectory(prefix="organizer-publish-", dir=output.parent) as publish:
        candidate = Path(publish) / "app"
        assemble(build(Path(temp)), candidate, update_only=args.update_only)
        candidate.rename(output)
    print(f"已生成 {output}")


if __name__ == "__main__":
    main()

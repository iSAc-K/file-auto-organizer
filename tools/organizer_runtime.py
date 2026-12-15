"""Console companion for the Windows release. Keep using the adjacent editable engine."""

from __future__ import annotations

import importlib.util
import runpy
import sys
from pathlib import Path


def main() -> None:
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        if stream is not None:
            stream.reconfigure(encoding="utf-8", errors="replace")
    sys.dont_write_bytecode = True
    if len(sys.argv) < 2:
        raise SystemExit("用法：OrganizerRuntime.exe file_helper.py [整理参数]")
    script = Path(sys.argv[1]).resolve()
    if not script.is_file() or script.suffix.casefold() != ".py":
        raise SystemExit(f"找不到整理脚本 {script}")
    config = script.with_name("config_manager.py")
    if not config.is_file():
        raise SystemExit(f"缺少配套配置模块 {config}")
    # The PyInstaller import graph provides all dependencies. Prefer the module next
    # to the selected script over any older copy bundled into the executable.
    sys.path.insert(0, str(script.parent))
    spec = importlib.util.spec_from_file_location("config_manager", config)
    if spec is None or spec.loader is None:
        raise SystemExit(f"无法读取配置模块 {config}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    sys.argv = [str(script), *sys.argv[2:]]
    runpy.run_path(str(script), run_name="__main__")


if __name__ == "__main__":
    main()

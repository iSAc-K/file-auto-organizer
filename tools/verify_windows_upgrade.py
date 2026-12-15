"""Validate a real Windows release and a local upgrade, entirely on disposable copies."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import replace
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import launcher_core as launcher
import file_helper
import updater
from tools.build_windows_release import APP, DEFAULTS, PAYLOAD, assemble


def require(condition: bool, detail: str) -> None:
    if not condition:
        raise RuntimeError(detail)


def hashes(paths: list[Path]) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}


def execute(exe: Path, *args: object, answer: str = "") -> str:
    result = subprocess.run(
        [str(exe), *map(str, args)], input=answer, cwd=exe.parent,
        text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1", "PYTHONUTF8": "1"},
    )
    require(result.returncode == 0, f"{exe.name} failed ({result.returncode})\n{result.stdout[-1400:]}")
    return result.stdout


def exercise(app: Path, orders: Path) -> None:
    execute(app / f"{APP}.exe", "--check-install")
    # Also load the actual one-file updater and its dependencies, without an online request.
    execute(app / "updater.exe", "--help")
    settings = replace(launcher.default_settings(app), root_path=str(orders), open_result_folder=False)
    runtime = app / "engine" / "OrganizerRuntime.exe"
    script = app / "file_helper.py"
    require(settings.python_command == str(runtime), "未选择内置运行环境")
    execute(runtime, script, "check-config", "--config", app / DEFAULTS)
    orders.mkdir()
    names = ["0507-工坊章-1单-2个", "0508-工坊章-2单-3个", "0509-自选餐具-1单-1001个",
             "0510-旧别名-1单-1个", "0511-手工餐具-1单-1个", "0512-军牌钥匙扣-1单-1个"]
    for i, name in enumerate(names):
        folder = orders / name
        folder.mkdir()
        (folder / f"{i}.txt").write_bytes(name.encode())
    before = hashes(list(orders.glob("*/*.txt")))
    plan = launcher.run_preview(settings)
    rows = {row.original_name: row for row in plan.rows}
    require(set(list(rows)[:2]) == set(names[:2]), "自定义排序失效")
    require(rows[names[0]].detected_category == "用户定制", "自定义品类失效")
    require(rows[names[0]].target_name == rows[names[1]].target_name, "自定义品类未合并")
    require("3单-5个" in rows[names[0]].target_name, "合计错误")
    require(rows[names[2]].detected_date == "0509", "数量被误判为日期")
    for name in (names[2], names[4]):
        require(rows[name].detected_category == "刀叉" and rows[name].action == "重命名",
                f"别名或合并开关失效 {rows[name]}")
    require(not rows[names[3]].matched_keyword, "已停用的新增别名被启用")
    require(not rows[names[5]].matched_keyword, "已停用品类被启用")
    require(plan.report is not None and plan.report.is_file(), "预览报告缺失")
    execute(runtime, script, "--root", orders, "--apply", "--archive", "--expect-plan", plan.token,
            answer="YES\n")
    actual = launcher.find_latest_report(str(orders))
    require(actual is not None and actual != plan.report and actual.is_file(), "未找到执行报告")
    merged = orders / rows[names[0]].target_name
    require(len(list(merged.glob("*/*.txt"))) == 2, "合并数量错误")
    zips = list(orders.glob("*.zip"))
    require(len(zips) == len(names) - 1, "生成的压缩包数量错误")
    for path in zips:
        with zipfile.ZipFile(path) as archive:
            require(archive.testzip() is None, "压缩包校验失败")
            require(all(n.startswith(path.stem + "/") for n in archive.namelist()), "压缩包层级错误")
    zipped = hashes(zips)
    undo = launcher.run_preview(replace(settings, mode="undo-last"))
    require(undo.moves == len(names), "撤销记录数量错误")
    execute(runtime, script, "--root", orders, "--undo-last", "--expect-plan", undo.token,
            answer="YES\n")
    require(set(p.name for p in orders.iterdir() if p.is_dir()) == set(names), "目录未全部恢复")
    require(hashes(list(orders.glob("*/*.txt"))) == before, "撤销后内容不同")
    require(hashes(zips) == zipped, "撤销改变了 ZIP")
    print(f"PASS  界面与更新器启动、内置环境、PowerShell 预览、整理、报告、{len(zips)} 个 ZIP、撤销", flush=True)


def exercise_archives(app: Path, orders: Path) -> None:
    if not file_helper.find_winrar():
        print("SKIP  本机未安装 WinRAR，未验证发布版解压。")
        return
    orders.mkdir()
    outer = "0601-工坊章-2单-3个"
    flat = "0608-手工餐具-1单-2个"
    previous = "1~2-0505-用户定制-6单-10个"
    for label in ("A", "B"):
        with zipfile.ZipFile(orders / (label + ".zip"), "x") as archive:
            archive.writestr(f"{outer}/marker.txt", label)
    with zipfile.ZipFile(orders / (flat + ".zip"), "x") as archive:
        archive.writestr("List.xlsx", b"flat")
    with zipfile.ZipFile(orders / (previous + ".zip"), "x") as archive:
        archive.writestr(f"{previous}/marker.txt", "old")
    original_paths = list(orders.glob("*.zip"))
    before = hashes(original_paths)
    settings = replace(launcher.default_settings(app), root_path=str(orders), open_result_folder=False)
    plan = launcher.run_preview(settings)
    require(sorted(row.action for row in plan.rows) == sorted(["合并", "合并", "重命名", "跳过"]),
            "压缩包预览与实际来源不符")
    require(not any(p.is_dir() for p in orders.iterdir()), "预览时发生解压")
    runtime = app / "engine" / "OrganizerRuntime.exe"
    script = app / "file_helper.py"
    execute(runtime, script, "--root", orders, "--apply", "--archive", "--expect-plan", plan.token,
            answer="YES\n")
    merged = orders / "1~2-0601-用户定制-4单-6个"
    markers = sorted(p.read_bytes() for p in merged.rglob("marker.txt"))
    require(markers == [b"A", b"B"], "合并缺少来源")
    require((orders / ("3-" + flat) / "List.xlsx").read_bytes() == b"flat", "单文件包外层错误")
    require(not (orders / previous).exists(), "历史压缩包被重复整理")
    require(hashes(original_paths) == before, "原始压缩包已改变")
    all_zips = list(orders.glob("*.zip"))
    saved = hashes(all_zips)
    require(len(saved) == 6, "最终压缩包数量错误")
    undo = launcher.run_preview(replace(settings, mode="undo-last"))
    execute(runtime, script, "--root", orders, "--undo-last", "--expect-plan", undo.token,
            answer="YES\n")
    restored = sorted((orders / name / "marker.txt").read_bytes() for name in (outer, outer + " (1)"))
    require(restored == markers and hashes(all_zips) == saved, "撤销时丢失或覆盖文件")
    print("PASS  发布版使用 WinRAR 处理同名来源、单文件包、历史包，撤销保留全部 6 个 ZIP", flush=True)


def verify(legacy: Path, release: Path, temp: Path) -> None:
    legacy, release = legacy.resolve(), release.resolve()
    require((legacy / "VERSION.txt").read_text(encoding="utf-8-sig").splitlines()[0] == "v2.6.0",
            "需要提供 v2.6.0 发布目录")
    spec = importlib.util.spec_from_file_location("previous_organizer_updater", legacy / "updater.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("旧更新器无法读取")
    previous = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = previous
    spec.loader.exec_module(previous)
    app = temp / "客户 O'Neil 的工具"
    app.mkdir()
    for name in (*PAYLOAD, DEFAULTS):
        source = legacy / name
        if source.is_dir():
            shutil.copytree(source, app / name)
        elif source.is_file():
            shutil.copy2(source, app / name)
    official = app / DEFAULTS
    raw = yaml.safe_load(official.read_text(encoding="utf-8-sig"))
    raw["categories"]["刀叉"]["keywords"].append("手工餐具")
    official.write_text(yaml.safe_dump(raw, allow_unicode=True, sort_keys=False), encoding="utf-8")
    user = app / "user_config.yaml"
    user.write_text(yaml.safe_dump({
        "version": 1, "category_order": ["用户定制", "刀叉", "军牌钥匙扣"],
        "categories": {
            "用户定制": {"custom": True, "enabled": True, "keywords": ["工坊章"], "merge_enabled": True},
            "刀叉": {"enabled": True, "merge_enabled": False, "added_keywords": ["自选餐具", "旧别名"],
                   "disabled_keywords": ["旧别名"]},
            "军牌钥匙扣": {"enabled": False},
        },
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")
    old = app / "config.yaml"
    old.write_bytes(official.read_bytes() + b"\n# legacy\n")
    custom = app / "独立规则.yml"
    custom.write_bytes(official.read_bytes())
    settings = app / "launcher_settings.json"
    settings.write_text(json.dumps({"config_path": str(official), "script_path": str(app / "file_helper.py")}),
                        encoding="utf-8")
    protected = [official, user, old, custom, settings]
    originals = hashes(protected)
    payload = temp / "升级用"
    assemble(release, payload, update_only=True)
    package = temp / "upgrade-test.zip"
    with zipfile.ZipFile(package, "x", compression=zipfile.ZIP_STORED) as zf:
        for file in payload.rglob("*"):
            if file.is_file():
                zf.write(file, "update/" + file.relative_to(payload).as_posix())
    previous.apply_update_package(package, app)
    require((app / "VERSION.txt").read_bytes() == (release / "VERSION.txt").read_bytes(), "程序未升级")
    require(hashes(protected) == originals, "旧版更新器修改了规则或设置")
    print("PASS  v2.6.0 更新器安装新版，5 个本地文件的 SHA-256 不变", flush=True)
    exercise(app, temp / "订单 A")
    updater.apply_update_package(package, app)
    require(hashes(protected) == originals, "新版更新器修改了规则或设置")
    require(any(p.read_bytes() == user.read_bytes()
                for p in (app / updater.RULE_BACKUPS).glob("*/user_config.yaml")), "缺少规则备份")
    print("PASS  新版更新器再次安装，原配置和备份均与初始字节相同", flush=True)
    exercise(app, temp / "订单 B")
    exercise_archives(app, temp / "压缩包订单")
    require(hashes(protected) == originals, "二次运行后配置或设置被改写")


def main() -> None:
    parser = argparse.ArgumentParser(description="在一次性副本中测试实际 Windows 升级与文件操作。")
    parser.add_argument("--legacy", type=Path, required=True)
    parser.add_argument("--release", type=Path, required=True)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("请在 Windows 上验证。")
    with tempfile.TemporaryDirectory(prefix="organizer-upgrade-test-") as directory:
        verify(args.legacy, args.release, Path(directory).resolve())


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows file organizer MVP.

Default mode is dry-run. Real filesystem changes require --apply and a final
uppercase YES confirmation.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import string
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape

from config_manager import (
    exclusive_file_lock, load_user_config, merge_user_config, parse_rule_document, validate_rule_types,
)

ARCHIVE_EXTENSIONS = {".zip", ".rar", ".7z"}
RUN_LOG_NAME = "organizer_run_log.json"
RUN_LOG_TMP_NAME = "organizer_run_log.json.tmp"
HISTORY_SCHEMA_VERSION = 1
MAX_APPLY_RUNS = 100
REPORT_NAME = "整理报告.xlsx"
PROGRESS_ENV_NAME = "FILE_ORGANIZER_PROGRESS"
PROGRESS_LINE_PREFIX = "@@FILE_ORGANIZER_PROGRESS@@ "
PREVIEW_LINE_PREFIX = "@@FILE_ORGANIZER_PREVIEW@@ "
UNDOABLE_RUN_STATUSES = {"success", "partial"}
WINDOWS_ILLEGAL_CHARS = r'\/:*?"<>|'
SYSTEM_FOLDER_NAMES = {"__pycache__", ".git", ".hg", ".svn", ".venv", "venv", "env"}
QUANTITY_SOURCE_LABELS = {
    "outer_folder_name_only": "outer_folder_name_only",
    "fallback": "fallback",
}
GENERATED_MERGE_FOLDER_PATTERNS = [
    re.compile(r"^\d+(?:[~～]\d+|\+\d+(?:\+\d+)*)-(?:\d{4}|未知日期|\d{4}-\d{4})-.+-\d+单-\d+个$"),
    re.compile(r"^\d+(?:[~～]\d+|\+\d+(?:\+\d+)*)-.+-\d+单-\d+个$"),
]
LOG_FIELDS = [
    "time",
    "mode",
    "action",
    "sequence_number",
    "sequence_range",
    "source_path",
    "target_path",
    "detected_date",
    "detected_category",
    "detected_orders",
    "detected_quantity",
    "source_name",
    "naming_template",
    "merge_enabled",
    "status",
    "error_message",
]
REPORT_FIELDS = [
    "原始路径",
    "目标路径",
    "识别日期",
    "识别品类",
    "命中关键词",
    "单量",
    "数量",
    "是否合并",
    "是否跳过",
    "跳过原因",
    "是否压缩",
    "压缩状态",
    "undo支持",
    "备注",
]

DEFAULT_CONFIG: Dict[str, Any] = {
    "category_priority": [],
    "categories": {},
    "do_not_merge_keywords": [],
    "naming": {
        "single_keep_original": True,
        "single_template": "{seq}-{clean_original_name}",
        "merged_template": "{seq_range}-{date}-{category}-{orders}单-{quantity}个",
        "custom_text": "",
        "merge_name": "",
    },
    "inner_folder_naming": {"template": "{seq}-{original_name}"},
    "sequence": {
        "enabled": True,
        "scope": "all_extracted_folders",
        "sort_by": "name",
        "merged_range_style": "min_max",
        "priority_keywords": [],
        "include_keywords": [],
        "exclude_keywords": [],
    },
    "quantity_detection": {
        "source": "outer_folder_name_only",
    },
    "conflict": {"target_exists": "skip"},
    "already_processed": {
        "enabled": True,
        "action": "skip",
        "patterns": [
            r"^\d+~\d+-(?:\d{4}|未知日期|\d{4}-\d{4})-.+-\d+单-\d+个$",
            r"^\d+~\d+-.+-\d+单-\d+个$",
        ],
    },
    "fallback": {
        "unknown_date": "未知日期",
        "unknown_category": "未知产品",
        "default_orders_per_folder": 1,
        "default_quantity_per_order": 1,
    },
}


class ConfigError(Exception):
    """Configuration is invalid."""


ProgressCallback = Callable[[Dict[str, object]], None]


def emit_progress(
    callback: Optional[ProgressCallback],
    phase: str,
    *,
    current: Optional[int] = None,
    total: Optional[int] = None,
    message: str = "",
    status: str = "running",
    report_path: Optional[str] = None,
) -> None:
    if callback is None:
        return
    event: Dict[str, object] = {
        "phase": phase,
        "message": message,
        "status": status,
    }
    if current is not None:
        event["current"] = max(0, int(current))
    if total is not None:
        event["total"] = max(0, int(total))
    if report_path is not None:
        event["report_path"] = report_path
    callback(event)


def cli_progress_callback() -> Optional[ProgressCallback]:
    if os.environ.get(PROGRESS_ENV_NAME, "").strip().casefold() != "jsonl":
        return None

    def write_event(event: Dict[str, object]) -> None:
        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
        print(f"{PROGRESS_LINE_PREFIX}{payload}", flush=True)

    return write_event


class RunLogWriteError(RuntimeError):
    """The machine-readable run log could not be safely persisted."""


@dataclass
class ScanEntry:
    name: str
    rel_path: str
    is_dir: bool
    suffix: str = ""


@dataclass
class Detection:
    dates: List[str] = field(default_factory=list)
    date_label: str = ""
    category: str = ""
    matched_keyword: str = ""
    merge_enabled: bool = False
    orders: int = 0
    quantity: int = 0
    quantity_source_label: str = ""
    quantity_sources: List[str] = field(default_factory=list)
    ignored_quantity_sources: List[str] = field(default_factory=list)
    date_sources: List[str] = field(default_factory=list)
    category_sources: List[str] = field(default_factory=list)
    do_not_merge_hits: List[str] = field(default_factory=list)
    category_priority_index: Optional[int] = None


@dataclass
class WorkItem:
    source_type: str
    original_name: str
    current_path: Path
    root: Path
    archive_path: Optional[Path] = None
    archive_tool: Optional[Path] = None
    archive_entries: List[str] = field(default_factory=list)
    extract_destination: Optional[Path] = None
    created_time: float = 0
    modified_time: float = 0
    scan_entries: List[ScanEntry] = field(default_factory=list)
    sequence_number: Optional[int] = None
    clean_original_name: str = ""
    removed_windows_duplicate_suffix: bool = False
    skip_reason: str = ""
    detection: Detection = field(default_factory=Detection)
    final_path: Optional[Path] = None
    naming_template: str = ""
    inner_name: str = ""
    applied: bool = False
    plan_failed: bool = False


@dataclass
class PlanGroup:
    items: List[WorkItem]
    is_merge: bool
    sequence_range: str
    date_label: str
    category: str
    orders: int
    quantity: int
    final_name: str
    target_path: Path
    naming_template: str
    reason: str
    apply_error: str = ""


@dataclass
class CategoryExplanation:
    category: str
    matched_keyword: str
    matched_keywords: List[str]
    match_strategy: str
    priority: Optional[int]
    merge_enabled: bool
    reason: str


def now_text() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_id_text() -> str:
    return dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def absolute_text(path: Path) -> str:
    return str(path.expanduser().resolve())


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(config_path: Path) -> Dict[str, Any]:
    # Missing / damaged rules must never silently switch a real run to generic naming.
    loaded = load_raw_config(config_path)
    effective = deep_merge(DEFAULT_CONFIG, loaded)
    if config_path.name.casefold() == "config.default.yaml":
        user_path = config_path.with_name("user_config.yaml")
        try:
            effective = merge_user_config(effective, load_user_config(user_path))
        except ValueError as exc:
            raise ConfigError(f"user_config.yaml 读取失败：{exc}") from exc
    return effective


def placeholders(template: str) -> List[str]:
    found: List[str] = []
    for _, field_name, _, _ in string.Formatter().parse(template):
        if field_name:
            found.append(field_name.split(".")[0].split("[")[0])
    return found


def validate_template(name: str, template: str, allowed: Iterable[str]) -> None:
    unknown = sorted(set(placeholders(template)) - set(allowed))
    if unknown:
        raise ConfigError(f"{name} 包含未知占位符：{', '.join(unknown)}")


def validate_config(config: Dict[str, Any]) -> None:
    if not isinstance(config.get("category_priority", []), list):
        raise ConfigError("category_priority 必须是列表。")
    if not isinstance(config.get("categories"), dict):
        raise ConfigError("categories 必须是字典。")
    for category, data in config["categories"].items():
        if not isinstance(data, dict):
            raise ConfigError(f"categories.{category} 必须是字典。")
        if not isinstance(data.get("keywords", []), list):
            raise ConfigError(f"categories.{category}.keywords 必须是列表。")
        if not isinstance(data.get("merge_enabled", False), bool):
            raise ConfigError(f"categories.{category}.merge_enabled 必须是 true/false。")

    seq = config.get("sequence", {})
    if seq.get("sort_by") not in {"name", "created_time", "modified_time", "custom_priority"}:
        raise ConfigError("sequence.sort_by 只支持 name、created_time、modified_time、custom_priority。")
    if seq.get("merged_range_style") not in {"min_max", "list"}:
        raise ConfigError("sequence.merged_range_style 只支持 min_max 或 list。")
    if config.get("conflict", {}).get("target_exists") != "skip":
        raise ConfigError("第一版 conflict.target_exists 只支持 skip。")
    quantity_detection = config.get("quantity_detection", {})
    if not isinstance(quantity_detection, dict):
        raise ConfigError("quantity_detection 必须是字典。")
    source = quantity_detection.get("source", "outer_folder_name_only")
    if source != "outer_folder_name_only":
        raise ConfigError("quantity_detection.source 只支持 outer_folder_name_only。")

    naming_allowed = {
        "seq",
        "seq_range",
        "date",
        "category",
        "orders",
        "quantity",
        "original_name",
        "clean_original_name",
        "custom_text",
        "merge_name",
    }
    inner_allowed = {"seq", "original_name", "clean_original_name", "category", "date", "orders", "quantity"}
    validate_template("naming.single_template", config["naming"]["single_template"], naming_allowed)
    validate_template("naming.merged_template", config["naming"]["merged_template"], naming_allowed)
    if "date" not in placeholders(config["naming"]["merged_template"]):
        raise ConfigError("naming.merged_template 必须包含 {date}，合并文件夹最终名称必须带日期。")
    validate_template("inner_folder_naming.template", config["inner_folder_naming"]["template"], inner_allowed)


def loaded_config_text(config_path: Path) -> str:
    if not config_path.exists():
        raise ConfigError(f"config.yaml 不存在：{config_path}")
    return config_path.read_text(encoding="utf-8").lstrip("\ufeff")


def load_raw_config(config_path: Path) -> Dict[str, Any]:
    text = loaded_config_text(config_path)
    try:
        loaded = parse_rule_document(text)
        validate_rule_types(loaded)
    except Exception as exc:
        raise ConfigError(f"配置 {config_path.name} 读取失败：{exc}") from exc
    return loaded


def duplicate_category_names_from_text(text: str) -> List[str]:
    in_categories = False
    category_indent: Optional[int] = None
    seen: Dict[str, int] = {}
    duplicates: List[str] = []
    for original in text.splitlines():
        stripped = original.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(original) - len(original.lstrip(" "))
        if indent == 0:
            in_categories = stripped == "categories:"
            category_indent = None
            continue
        if not in_categories or ":" not in stripped:
            continue
        if category_indent is None:
            category_indent = indent
        if indent != category_indent:
            continue
        name = stripped.split(":", 1)[0].strip().strip('"').strip("'")
        seen[name] = seen.get(name, 0) + 1
        if seen[name] == 2:
            duplicates.append(name)
    return duplicates


def keyword_entries(config: Dict[str, Any]) -> List[Tuple[str, str, int]]:
    entries: List[Tuple[str, str, int]] = []
    categories = config.get("categories", {})
    if not isinstance(categories, dict):
        return entries
    for category, data in categories.items():
        if not isinstance(data, dict):
            continue
        for index, keyword in enumerate(data.get("keywords", []) or []):
            entries.append((str(category), str(keyword), index))
    return entries


def analyze_keyword_conflicts(config: Dict[str, Any]) -> List[Tuple[str, str]]:
    diagnostics: List[Tuple[str, str]] = []
    entries = keyword_entries(config)
    by_keyword: Dict[str, List[Tuple[str, str, int]]] = {}
    by_category_keyword: Dict[Tuple[str, str], int] = {}
    for category, keyword, index in entries:
        folded = keyword.casefold()
        by_keyword.setdefault(folded, []).append((category, keyword, index))
        key = (category, folded)
        by_category_keyword[key] = by_category_keyword.get(key, 0) + 1

    for (category, folded), count in sorted(by_category_keyword.items()):
        if count > 1:
            keyword = next(keyword for cat, keyword, _ in entries if cat == category and keyword.casefold() == folded)
            diagnostics.append(("WARN", f"同一分类内部重复关键词：{category} / {keyword}"))

    for matches in by_keyword.values():
        categories = sorted({category for category, _keyword, _index in matches})
        if len(categories) > 1:
            keyword = matches[0][1]
            diagnostics.append(("ERROR", f"重复关键词：{keyword} 同时出现在 {', '.join(categories)}"))

    unique_keywords = sorted({keyword for _category, keyword, _index in entries}, key=lambda value: (len(value), value.casefold()))
    for short in unique_keywords:
        if not short:
            continue
        for long in unique_keywords:
            if short == long or len(short) >= len(long):
                continue
            if short.casefold() in long.casefold():
                diagnostics.append(("WARN", f"关键词包含关系：{short} 被 {long} 包含"))
                diagnostics.append(("INFO", f"当前策略：最长关键词优先，因此将优先匹配 {long}"))
    return diagnostics


def check_config_diagnostics(config_path: Path) -> Tuple[int, List[Tuple[str, str]]]:
    diagnostics: List[Tuple[str, str]] = []
    try:
        text = loaded_config_text(config_path)
        raw = load_raw_config(config_path)
        config = load_config(config_path)
    except Exception as exc:
        return 1, [("ERROR", str(exc))]

    required = [
        "category_priority",
        "categories",
        "do_not_merge_keywords",
        "naming",
        "inner_folder_naming",
        "sequence",
        "quantity_detection",
        "conflict",
        "already_processed",
        "fallback",
    ]
    for key in required:
        if key not in raw:
            diagnostics.append(("ERROR", f"缺少必需配置项：{key}"))

    duplicates = duplicate_category_names_from_text(text)
    for category in duplicates:
        diagnostics.append(("ERROR", f"重复品类名：{category}"))

    try:
        validate_config(config)
        diagnostics.append(("OK", f"{config_path.name} 可以正常读取并通过基础校验"))
    except Exception as exc:
        diagnostics.append(("ERROR", str(exc)))

    categories = config.get("categories", {})
    if not isinstance(categories, dict):
        diagnostics.append(("ERROR", "categories 必须是字典。"))
        categories = {}
    if not categories:
        diagnostics.append(("ERROR", "categories 为空，无法识别任何品类"))
    priority = [str(item) for item in config.get("category_priority", []) or []]
    category_names = [str(item) for item in categories.keys()]
    missing_priority = sorted(set(category_names) - set(priority))
    for category in missing_priority:
        diagnostics.append(("WARN", f"category_priority 缺失已配置品类：{category}"))
    unknown_priority = sorted(set(priority) - set(category_names))
    for category in unknown_priority:
        diagnostics.append(("WARN", f"category_priority 包含不存在的品类：{category}"))
    if not config.get("do_not_merge_keywords", []):
        diagnostics.append(("WARN", "do_not_merge_keywords 为空，当前没有强制不合并关键词"))

    diagnostics.extend(analyze_keyword_conflicts(config))
    return 1 if any(level == "ERROR" for level, _message in diagnostics) else 0, diagnostics


def command_check_config(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="检查 config.yaml 规则配置")
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.default.yaml")), help="配置文件路径")
    args = parser.parse_args(argv)
    exit_code, diagnostics = check_config_diagnostics(Path(args.config).expanduser().resolve())
    print("========== 配置检查 ==========")
    for level, message in diagnostics:
        print(f"[{level}] {message}")
    print("检查结果：存在错误。" if exit_code else "检查结果：没有错误。")
    return exit_code


def write_log(log_path: Path, row: Dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    exists = log_path.exists()
    with log_path.open("a", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow({field: row.get(field, "") for field in LOG_FIELDS})


class RunLog(dict):
    """A loaded log also remembers which revision was read, outside the JSON."""
    revision: Optional[Tuple[int, int, int]] = None


def log_revision(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def unique_log_fields(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"撤销记录包含重复字段 {key}，请核对原始日志。")
        result[key] = value
    return result


def load_run_log(run_log_path: Path) -> Dict[str, Any]:
    revision = log_revision(run_log_path)
    if revision is None:
        return RunLog(runs=[])
    with run_log_path.open("r", encoding="utf-8-sig") as f:
        data = json.load(f, object_pairs_hook=unique_log_fields)
    if not isinstance(data, dict):
        raise ValueError("organizer_run_log.json 顶层必须是对象。")
    runs = data.get("runs")
    if not isinstance(runs, list):
        raise ValueError("organizer_run_log.json 中 runs 必须是列表。")
    result = RunLog(data)
    result.revision = revision
    return result


def is_apply_run(run: Any) -> bool:
    return isinstance(run, dict) and run.get("mode", "apply") == "apply"


def prune_apply_runs(data: Dict[str, Any], limit: int = MAX_APPLY_RUNS) -> None:
    runs = data.get("runs", [])
    apply_indexes = [index for index, run in enumerate(runs) if is_apply_run(run)]
    remove_count = max(0, len(apply_indexes) - limit)
    remove_indexes = set(apply_indexes[:remove_count])
    data["runs"] = [run for index, run in enumerate(runs) if index not in remove_indexes]


def safe_write_run_log(run_log_path: Path, data: Dict[str, Any]) -> None:
    prune_apply_runs(data)
    tmp_path = None
    try:
        run_log_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", delete=False,
            dir=run_log_path.parent, prefix=RUN_LOG_NAME + ".", suffix=".tmp",
        ) as f:
            tmp_path = Path(f.name)
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        if isinstance(data, RunLog) and log_revision(run_log_path) != data.revision:
            raise OSError("运行日志已被其他进程修改，拒绝覆盖。")
        next_revision = log_revision(tmp_path)
        os.replace(tmp_path, run_log_path)
        if isinstance(data, RunLog):
            data.revision = next_revision
    except OSError as exc:
        raise RunLogWriteError(f"无法安全写入运行日志：{exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def history_result_id(index: int) -> str:
    return f"result-{index + 1}"


def build_history_source_item(item: WorkItem) -> Dict[str, Any]:
    source_path = item.archive_path if item.source_type == "archive" and item.archive_path else item.current_path
    return {
        "original_name": item.original_name,
        "source_path": absolute_text(source_path),
        "source_type": item.source_type,
    }


def build_history_snapshot(groups: List[PlanGroup]) -> Dict[str, Any]:
    results = []
    for index, group in enumerate(groups):
        matched_keywords = []
        for item in group.items:
            keyword = item.detection.matched_keyword
            if keyword and keyword not in matched_keywords:
                matched_keywords.append(keyword)
        results.append(
            {
                "result_id": history_result_id(index),
                "final_name": group.final_name,
                "target_path": absolute_text(group.target_path),
                "source_items": [build_history_source_item(item) for item in group.items],
                "merged": group.is_merge and len(group.items) > 1,
                "date": group.date_label,
                "category": group.category,
                "orders": group.orders,
                "quantity": group.quantity,
                "matched_keywords": matched_keywords,
                "status": "pending",
                "error_reason": "",
            }
        )
    return {"schema_version": HISTORY_SCHEMA_VERSION, "results": results}


def find_history_result(run: Dict[str, Any], result_id: str) -> Dict[str, Any]:
    snapshot = run.get("history_snapshot", {})
    results = snapshot.get("results", []) if isinstance(snapshot, dict) else []
    for result in results:
        if isinstance(result, dict) and result.get("result_id") == result_id:
            return result
    raise ValueError(f"历史结果不存在：{result_id}")


def create_apply_run(
    root: Path,
    run_log_path: Path,
    groups: List[PlanGroup],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    data = load_run_log(run_log_path)
    run = {
        "run_id": run_id_text(),
        "mode": "apply",
        "root": absolute_text(root),
        "time": now_text(),
        "status": "running",
        "undone": False,
        "undo_time": "",
        "undo_status": "",
        "operations": [],
        "history_snapshot": build_history_snapshot(groups),
    }
    data["runs"].append(run)
    safe_write_run_log(run_log_path, data)
    return data, run


def update_history_result(
    run_log_path: Path,
    data: Dict[str, Any],
    run: Dict[str, Any],
    result_id: str,
    status: str,
    error_reason: str = "",
) -> None:
    set_history_result(run, result_id, status, error_reason)
    safe_write_run_log(run_log_path, data)


def set_history_result(
    run: Dict[str, Any],
    result_id: str,
    status: str,
    error_reason: str = "",
) -> None:
    result = find_history_result(run, result_id)
    result["status"] = status
    result["error_reason"] = error_reason


def append_run_operation(
    run_log_path: Path,
    data: Dict[str, Any],
    run: Dict[str, Any],
    operation: Dict[str, Any],
) -> None:
    operations = run.setdefault("operations", [])
    previous_status = run.get("status")
    operations.append(operation)
    run["status"] = "partial"
    try:
        safe_write_run_log(run_log_path, data)
    except RunLogWriteError:
        operations.pop()
        if previous_status is None:
            run.pop("status", None)
        else:
            run["status"] = previous_status
        raise


def update_run_status(run_log_path: Path, data: Dict[str, Any], run: Dict[str, Any], status: str) -> None:
    run["status"] = status
    safe_write_run_log(run_log_path, data)


def update_run_undo_status(
    run_log_path: Path,
    data: Dict[str, Any],
    run: Dict[str, Any],
    undone: bool,
    undo_status: str,
) -> None:
    run["undone"] = undone
    run["undo_time"] = now_text()
    run["undo_status"] = undo_status
    safe_write_run_log(run_log_path, data)


def make_operation(action: str, source_before: Optional[Path] = None, target_after: Optional[Path] = None) -> Dict[str, Any]:
    operation: Dict[str, Any] = {"action": action}
    if source_before is not None:
        operation["source_before"] = absolute_text(source_before)
    if target_after is not None:
        operation["target_after"] = absolute_text(target_after)
    return operation


def log_item(
    log_path: Path,
    mode: str,
    action: str,
    item: Optional[WorkItem] = None,
    group: Optional[PlanGroup] = None,
    status: str = "success",
    error_message: str = "",
    source_path: Optional[Path] = None,
    target_path: Optional[Path] = None,
) -> None:
    det = item.detection if item else Detection()
    source_detail = "; ".join(det.quantity_sources or det.category_sources or det.date_sources)
    if item:
        source_detail = "; ".join(part for part in [source_detail, f"matched_keyword={det.matched_keyword}" if det.matched_keyword else ""] if part)
    write_log(
        log_path,
        {
            "time": now_text(),
            "mode": mode,
            "action": action,
            "sequence_number": item.sequence_number if item and item.sequence_number else "",
            "sequence_range": group.sequence_range if group else "",
            "source_path": str(source_path or (item.current_path if item else "")),
            "target_path": str(target_path or (group.target_path if group else (item.final_path if item else ""))),
            "detected_date": det.date_label,
            "detected_category": det.category,
            "detected_orders": det.orders,
            "detected_quantity": det.quantity,
            "source_name": source_detail,
            "naming_template": group.naming_template if group else (item.naming_template if item else ""),
            "merge_enabled": str(det.merge_enabled).lower() if item else "",
            "status": status,
            "error_message": error_message,
        },
    )


def log_undo(
    log_path: Path,
    action: str,
    status: str = "success",
    error_message: str = "",
    source_path: Optional[Path] = None,
    target_path: Optional[Path] = None,
) -> None:
    write_log(
        log_path,
        {
            "time": now_text(),
            "mode": "undo-last",
            "action": action,
            "source_path": str(source_path or ""),
            "target_path": str(target_path or ""),
            "status": status,
            "error_message": error_message,
        },
    )


def log_confirmation(log_path: Path, mode: str, method: str) -> None:
    write_log(
        log_path,
        {
            "time": now_text(),
            "mode": mode,
            "action": "confirm",
            "status": "success",
            "error_message": f"confirmation_method={method}",
        },
    )


def zip_path_for_folder(folder: Path) -> Path:
    return folder.parent / f"{folder.name}.zip"


def log_group_zip(
    log_path: Path,
    mode: str,
    action: str,
    group: PlanGroup,
    status: str = "success",
    error_message: str = "",
) -> None:
    for item in group.items:
        log_item(
            log_path,
            mode,
            action,
            item,
            group=group,
            status=status,
            error_message=error_message,
            source_path=group.target_path,
            target_path=zip_path_for_folder(group.target_path),
        )


def detail_reason(message: str) -> str:
    if not message:
        return ""
    checks = [
        ("目标目录已存在", "目标冲突"),
        ("解压目标文件夹已存在", "目标冲突"),
        ("同名 zip 已存在", "压缩包冲突"),
        ("可能已经整理过", "已处理格式"),
        ("已生成的合并目标目录", "已处理格式"),
        ("回退目标已存在", "undo源路径已存在"),
        ("撤销来源不存在", "undo目标路径不存在"),
        ("config.yaml", "配置错误"),
        ("配置", "配置错误"),
    ]
    for needle, reason in checks:
        if needle in message:
            return reason
    return message


def recognition_reasons(item: WorkItem, config: Dict[str, Any]) -> List[str]:
    reasons: List[str] = []
    unknown_category = config["fallback"]["unknown_category"]
    if item.detection.category == unknown_category:
        reasons.append("未识别品类")
    if not item.detection.dates:
        reasons.append("未识别日期")
    if item.detection.quantity_source_label == "fallback":
        reasons.extend(["未识别单量", "未识别数量"])
    if item.detection.do_not_merge_hits:
        reasons.append(f"命中禁止合并关键词：{', '.join(item.detection.do_not_merge_hits)}")
    return reasons


def group_target_conflicts(group: PlanGroup) -> bool:
    if not group.target_path.exists():
        return False
    return not any(item.current_path == group.target_path for item in group.items)


def report_cell_ref(column_index: int, row_index: int) -> str:
    letters = ""
    value = column_index
    while value:
        value, remainder = divmod(value - 1, 26)
        letters = chr(65 + remainder) + letters
    return f"{letters}{row_index}"


def xlsx_sheet_xml(rows: List[List[Any]]) -> str:
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>']
    lines.append('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">')
    lines.append("<sheetData>")
    for row_index, row in enumerate(rows, start=1):
        lines.append(f'<row r="{row_index}">')
        for column_index, value in enumerate(row, start=1):
            cell_ref = report_cell_ref(column_index, row_index)
            text = escape(str(value if value is not None else ""))
            lines.append(f'<c r="{cell_ref}" t="inlineStr"><is><t>{text}</t></is></c>')
        lines.append("</row>")
    lines.append("</sheetData>")
    lines.append("</worksheet>")
    return "\n".join(lines)


def write_xlsx(path: Path, rows: List[List[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "x", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>""",
        )
        zf.writestr(
            "_rels/.rels",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>""",
        )
        zf.writestr(
            "xl/workbook.xml",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="整理报告" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>""",
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>""",
        )
        zf.writestr("xl/worksheets/sheet1.xml", xlsx_sheet_xml(rows))


def next_report_path(root: Path) -> Path:
    base = root / REPORT_NAME
    if not base.exists():
        return base
    stem = base.stem
    suffix = base.suffix
    for index in range(1, 1000):
        candidate = root / f"{stem}-{index:03d}{suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"无法生成不冲突的整理报告路径：{base}")


def compression_plan_status(group: PlanGroup, archive_enabled: bool, mode: str, compression_status: Dict[str, str]) -> Tuple[str, str]:
    if not archive_enabled:
        return "否", "未启用"
    key = absolute_text(group.target_path)
    if key in compression_status:
        status = compression_status[key]
        return ("是" if status == "已压缩" else "否"), status
    zip_path = zip_path_for_folder(group.target_path)
    if mode == "apply":
        return "否", "未压缩：" + (detail_reason(group.apply_error) or "未执行")
    if group_target_conflicts(group):
        return "否", "未压缩：目标冲突"
    if zip_path.exists():
        return "否", "压缩包冲突"
    if mode == "dry-run":
        return "是", "计划压缩"
    return "是", "未执行"


def build_report_rows(
    root: Path,
    items: List[WorkItem],
    groups: List[PlanGroup],
    mode: str,
    archive_enabled: bool,
    config: Optional[Dict[str, Any]] = None,
    completed_groups: Optional[List[PlanGroup]] = None,
    compression_status: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    config = config or DEFAULT_CONFIG
    compression_status = compression_status or {}
    completed_group_ids = {id(group) for group in completed_groups or []}
    group_by_item = {id(item): group for group in groups for item in group.items}
    rows: List[Dict[str, Any]] = []
    for item in sorted(items, key=lambda it: (it.sequence_number is None, it.sequence_number or 999999, it.original_name.casefold())):
        group = group_by_item.get(id(item))
        target_path = group.target_path if group else item.final_path
        reason_parts = recognition_reasons(item, config)
        is_skip = bool(item.skip_reason)
        if item.skip_reason:
            reason_parts.append(detail_reason(item.skip_reason))
        if group and mode == "dry-run" and group_target_conflicts(group):
            is_skip = True
            reason_parts.append("目标冲突")
        if group and mode == "apply" and completed_groups is not None and id(group) not in completed_group_ids:
            is_skip = not item.applied
            reason_parts.append(detail_reason(group.apply_error) or "执行未完成或已跳过")
        if item.skip_reason and not reason_parts:
            reason_parts.append(item.skip_reason)
        compressed, compress_status = compression_plan_status(group, archive_enabled, mode, compression_status) if group else ("否", "未生成整理计划")
        undo_supported = "是" if mode == "apply" and item.applied else ("计划支持" if mode == "dry-run" and group and not is_skip else "否")
        rows.append(
            {
                "原始路径": absolute_text(item.archive_path or item.current_path),
                "目标路径": absolute_text(target_path) if target_path else "",
                "识别日期": item.detection.date_label,
                "识别品类": item.detection.category,
                "命中关键词": item.detection.matched_keyword,
                "单量": item.detection.orders,
                "数量": item.detection.quantity,
                "是否合并": "是" if group and group.is_merge else "否",
                "是否跳过": "是" if is_skip else "否",
                "跳过原因": "；".join(dict.fromkeys(part for part in reason_parts if part)) if is_skip else "",
                "是否压缩": compressed,
                "压缩状态": compress_status,
                "undo支持": undo_supported,
                "备注": "；".join(["计划执行" if mode == "dry-run" else "实际结果"] + ([] if is_skip else reason_parts)),
            }
        )
    return rows


def write_organize_report(
    root: Path,
    items: List[WorkItem],
    groups: List[PlanGroup],
    mode: str,
    archive_enabled: bool = False,
    config: Optional[Dict[str, Any]] = None,
    completed_groups: Optional[List[PlanGroup]] = None,
    compression_status: Optional[Dict[str, str]] = None,
) -> Path:
    report_path = next_report_path(root)
    report_rows = build_report_rows(root, items, groups, mode, archive_enabled, config, completed_groups, compression_status)
    rows = [REPORT_FIELDS]
    rows.extend([[row.get(field, "") for field in REPORT_FIELDS] for row in report_rows])
    write_xlsx(report_path, rows)
    return report_path


def safe_write_organize_report(
    root: Path,
    items: List[WorkItem],
    groups: List[PlanGroup],
    mode: str,
    log_path: Path,
    archive_enabled: bool = False,
    config: Optional[Dict[str, Any]] = None,
    completed_groups: Optional[List[PlanGroup]] = None,
    compression_status: Optional[Dict[str, str]] = None,
) -> Optional[Path]:
    try:
        report_path = write_organize_report(root, items, groups, mode, archive_enabled, config, completed_groups, compression_status)
        print(f"整理报告已写入：{report_path}")
        return report_path
    except Exception as exc:
        message = f"整理报告生成失败：{exc}"
        print(f"警告：{message}")
        write_log(log_path, {"time": now_text(), "mode": mode, "action": "report", "status": "failed", "error_message": message})
        return None


def print_item_diagnostic(item: WorkItem, config: Dict[str, Any]) -> None:
    if item.skip_reason:
        print(f"[跳过] {item.original_name}")
        print(f"  原因={detail_reason(item.skip_reason)}")
        return
    explanation = explain_category(item.original_name, config)
    det = item.detection
    print(f"[识别] {item.original_name}")
    print(f"  品类={det.category}")
    print(f"  关键词={det.matched_keyword or '未命中'}")
    print(f"  日期={det.date_label}")
    print(f"  单量={det.orders}")
    print(f"  数量={det.quantity}")
    print(f"  策略={explanation.match_strategy}")
    if det.do_not_merge_hits:
        print(f"[警告] {item.original_name}")
        print(f"  原因=命中禁止合并关键词：{', '.join(det.do_not_merge_hits)}")
        print("  行为=识别、排序、编号，但不进入自动合并")


def find_executable(names: Sequence[str], extra_paths: Sequence[Path]) -> Optional[Path]:
    for path in extra_paths:
        if path.exists():
            return path
    for name in names:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def find_winrar() -> Optional[Path]:
    return find_executable(
        ["WinRAR.exe", "WinRAR"],
        [Path(r"C:\Program Files\WinRAR\WinRAR.exe"), Path(r"C:\Program Files (x86)\WinRAR\WinRAR.exe")],
    )


def find_unrar() -> Optional[Path]:
    return find_executable(
        ["UnRAR.exe", "UnRAR"],
        [Path(r"C:\Program Files\WinRAR\UnRAR.exe"), Path(r"C:\Program Files (x86)\WinRAR\UnRAR.exe")],
    )


def choose_archive_tool(archive: Path, winrar: Optional[Path], unrar: Optional[Path]) -> Tuple[Optional[Path], str]:
    if winrar:
        return winrar, ""
    if archive.suffix.lower() == ".rar" and unrar:
        return unrar, ""
    if archive.suffix.lower() in {".zip", ".7z"}:
        return None, "找不到 WinRAR.exe，zip/7z 第一版不使用 UnRAR.exe 处理。"
    return None, "找不到 WinRAR.exe；rar 文件也找不到可用的 UnRAR.exe。"


def list_zip_with_stdlib(archive: Path) -> Tuple[bool, List[str], str]:
    try:
        with zipfile.ZipFile(archive) as zf:
            return True, zf.namelist(), ""
    except Exception as exc:
        return False, [], f"zip 清单读取失败：{exc}"


def find_windows_tar() -> Optional[Path]:
    # Use the Windows libarchive tool, not an unrelated tar from the order directory or PATH.
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        return None
    tar = Path(system_root) / "System32" / "tar.exe"
    return tar if tar.is_file() else None


def run_archive_list(tool: Path, archive: Path) -> Tuple[bool, List[str], str]:
    """List without extracting. The preferred extractor WinRAR.exe has no lb command."""
    suffix = archive.suffix.lower()
    if suffix == ".zip":
        return list_zip_with_stdlib(archive)
    if suffix not in {".rar", ".7z"}:
        return False, [], "不支持的压缩包格式。"

    # UnRAR is selected by choose_archive_tool only if WinRAR is unavailable.
    console = tool if tool.name.casefold() in {"unrar.exe", "unrar"} else tool.with_name("Rar.exe")
    if suffix == ".rar" and console.is_file():
        # -scfr makes redirected output UTF-8 regardless of the user's Windows code page.
        command = [str(console), "lb", "-cfg-", "-p-", "-scfr", str(archive)]
        encoding = "utf-8"
    else:
        tar = find_windows_tar()
        if tar is None:
            if suffix == ".rar":
                return False, [], "缺少 Rar.exe 和 Windows tar.exe，请安装完整的 WinRAR。"
            return False, [], "读取 7z 清单需要 Windows 自带的 tar.exe，请检查系统组件。"
        command = [str(tar), "-tf", str(archive)]
        # Windows tar writes in the system code page, even with PYTHONUTF8=1.
        encoding = "mbcs" if os.name == "nt" else "utf-8"

    reader = Path(command[0]).name
    try:
        proc = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            detail = proc.stderr.decode(encoding, errors="replace").strip()
            return False, [], detail or f"{reader} 读取失败，退出码 {proc.returncode}。"
        # Diagnostics must never become file names or change the detected outer directory.
        names = [line for line in proc.stdout.decode(encoding).splitlines() if line.strip()]
    except subprocess.TimeoutExpired:
        return False, [], f"{reader} 读取清单超时，请检查压缩包和所在磁盘。"
    except UnicodeDecodeError:
        return False, [], f"{reader} 无法正确读取文件名编码，已跳过。"
    except OSError as exc:
        return False, [], f"无法运行 {reader}：{exc}"
    if not names:
        return False, [], "压缩包清单为空或读取失败。"
    return True, names, ""


def top_component(name: str) -> str:
    clean = name.replace("\\", "/").strip("/")
    return clean.split("/", 1)[0] if clean else ""


def archive_outer_name(archive: Path, entries: List[str]) -> Tuple[str, Path]:
    tops = {top_component(name) for name in entries if top_component(name)}
    # A single ordinary file is not a directory. Its name must not affect detection.
    if len(tops) == 1 and any("/" in name.replace("\\", "/") for name in entries):
        return next(iter(tops)), archive.parent
    return archive.stem, archive.parent / archive.stem


def processed_reason(name: str, config: Dict[str, Any]) -> str:
    if is_generated_merge_folder_name(name):
        return "识别为已生成的合并目标目录，跳过，避免作为来源重复统计。"
    if is_already_processed(name, config):
        return "可能已经整理过，默认跳过。"
    return ""


def is_already_processed(name: str, config: Dict[str, Any]) -> bool:
    settings = config.get("already_processed", {})
    if not settings.get("enabled", True):
        return False
    for pattern in settings.get("patterns", []):
        try:
            if re.match(pattern, name):
                return True
        except re.error:
            continue
    return False


def is_generated_merge_folder_name(name: str) -> bool:
    return any(pattern.match(name) for pattern in GENERATED_MERGE_FOLDER_PATTERNS)


def list_root_archives(root: Path) -> List[Path]:
    return sorted(
        [p for p in root.iterdir() if p.is_file() and p.suffix.lower() in ARCHIVE_EXTENSIONS],
        key=lambda p: p.name.casefold(),
    )


def existing_root_folders(root: Path, config: Dict[str, Any]) -> List[WorkItem]:
    items: List[WorkItem] = []
    for path in sorted([p for p in root.iterdir() if p.is_dir()], key=lambda p: p.name.casefold()):
        if path.name in SYSTEM_FOLDER_NAMES or path.name.startswith("."):
            continue
        stat = path.stat()
        item = WorkItem(
            source_type="folder",
            original_name=path.name,
            current_path=path,
            root=root,
            created_time=stat.st_ctime,
            modified_time=stat.st_mtime,
        )
        item.skip_reason = processed_reason(path.name, config)
        if path.is_symlink() or path.resolve() != path.absolute():
            item.skip_reason = "跳过链接或重定向目录。"
        items.append(item)
    return items


def archive_entries_to_scan(entries: List[str], outer_name: str) -> List[ScanEntry]:
    result: Dict[str, ScanEntry] = {}
    for raw in entries:
        clean = raw.replace("\\", "/").strip("/")
        if not clean:
            continue
        parts = clean.split("/")
        if parts and parts[0] == outer_name:
            parts = parts[1:]
        if not parts:
            continue
        rel = "/".join(parts)
        result[rel] = ScanEntry(name=parts[-1], rel_path=rel, is_dir=raw.endswith(("/", "\\")), suffix=Path(parts[-1]).suffix.lower())
        for idx in range(1, len(parts)):
            folder_rel = "/".join(parts[:idx])
            result.setdefault(folder_rel, ScanEntry(name=parts[idx - 1], rel_path=folder_rel, is_dir=True))
    return list(result.values())


def folder_entries_to_scan(folder: Path) -> List[ScanEntry]:
    entries: List[ScanEntry] = []
    try:
        for child in folder.rglob("*"):
            try:
                rel = str(child.relative_to(folder))
                entries.append(ScanEntry(name=child.name, rel_path=rel, is_dir=child.is_dir(), suffix=child.suffix.lower()))
            except OSError:
                continue
    except OSError:
        pass
    return entries


def combined_text(item: WorkItem) -> str:
    return item.original_name.casefold()


def keyword_hit(text: str, keywords: Sequence[str]) -> bool:
    folded = text.casefold()
    return any(str(keyword).casefold() in folded for keyword in keywords)


def priority_index(text: str, keywords: Sequence[str]) -> int:
    folded = text.casefold()
    for idx, keyword in enumerate(keywords):
        if str(keyword).casefold() in folded:
            return idx
    return len(keywords) + 1


def clean_windows_duplicate_suffix(name: str) -> Tuple[str, bool]:
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", name).rstrip()
    return cleaned or name, cleaned != name


def category_priority_index(category: str, config: Dict[str, Any]) -> Optional[int]:
    for idx, configured in enumerate(config.get("category_priority", []) or []):
        if str(configured) == category:
            return idx
    return None


def secondary_sequence_key(item: WorkItem, config: Dict[str, Any]) -> Tuple[Any, ...]:
    seq = config.get("sequence", {})
    sort_by = seq.get("sort_by", "name")
    name_key = item.original_name.casefold()
    if sort_by == "created_time":
        return (item.created_time, name_key)
    if sort_by == "modified_time":
        return (item.modified_time, name_key)
    if sort_by == "custom_priority":
        priorities = seq.get("priority_keywords", []) or []
        return (priority_index(combined_text(item), priorities), name_key)
    return (name_key,)


def category_sequence_key(item: WorkItem, config: Dict[str, Any]) -> Tuple[Any, ...]:
    unknown = config["fallback"]["unknown_category"]
    priority = item.detection.category_priority_index
    if priority is not None:
        category_rank = (0, priority)
    elif item.detection.category == unknown:
        category_rank = (2, item.detection.category.casefold())
    else:
        category_rank = (1, item.detection.category.casefold())
    return (*category_rank, *secondary_sequence_key(item, config))


def assign_sequence_numbers(items: List[WorkItem], config: Dict[str, Any]) -> None:
    seq = config.get("sequence", {})
    if not seq.get("enabled", True):
        return
    candidates: List[WorkItem] = []
    include_keywords = seq.get("include_keywords", []) or []
    for item in items:
        if item.skip_reason:
            continue
        text = combined_text(item)
        if include_keywords and not keyword_hit(text, include_keywords):
            item.skip_reason = "未命中 sequence.include_keywords，不参与序号。"
            continue
        candidates.append(item)
    for idx, item in enumerate(sorted(candidates, key=lambda it: category_sequence_key(it, config)), start=1):
        item.sequence_number = idx


def normalize_date(month: int, day: int) -> Optional[str]:
    if 1 <= month <= 12 and 1 <= day <= 31:
        return f"{month:02d}{day:02d}"
    return None


def detect_dates(original_name: str, unknown: str) -> Tuple[List[str], str, List[str]]:
    sources: List[str] = []
    found: List[str] = []
    # Exclude explicit quantities before trying date formats (e.g. 4单-1001个).
    text = re.sub(r"\d+\s*(?:订单|单|个|件)", " ", original_name)
    # A sequence prefix can look like the month in "1-05-07". Only drop it when
    # a complete separated date follows, never from bare "05-07" or a date range.
    text = re.sub(
        r"^(?!20\d{2}-)\d+-(?=(?:0?[1-9]|1[0-2])[-.](?:0?[1-9]|[12]\d|3[01])(?!\d|[-.]\d{1,2}(?!\d)))",
        "", text,
    )
    date_pattern = re.compile(
        r"(?<!\d)(?:"
        r"20\d{2}[-.]?(0[1-9]|1[0-2])[-.]?([0-2]\d|3[01])"
        r"|(0?[1-9]|1[0-2])[-.](0?[1-9]|[12]\d|3[01])"
        r"|(0[1-9]|1[0-2])([0-2]\d|3[01])"
        r")(?!\d)"
    )
    for match in date_pattern.finditer(text):
        month, day = [int(part) for part in match.groups() if part is not None]
        date_text = normalize_date(month, day)
        if date_text:
            found.append(date_text)
            sources.append("outer_folder_name_only")
    unique = sorted(set(found), key=lambda d: (int(d[:2]), int(d[2:])))
    if not unique:
        return [], unknown, []
    if len(unique) == 1:
        return unique, unique[0], sources
    return unique, f"{unique[0]}-{unique[-1]}", sources


def explain_category(original_name: str, config: Dict[str, Any]) -> CategoryExplanation:
    matches: List[Tuple[int, str, str, bool]] = []
    for category, data in config.get("categories", {}).items():
        for keyword in data.get("keywords", []) or []:
            kw = str(keyword)
            if kw.casefold() in original_name.casefold():
                matches.append((len(kw), category, kw, bool(data.get("merge_enabled", False))))
    if matches:
        _length, category, keyword, merge_enabled = sorted(matches, key=lambda item: (-item[0], item[2].casefold()))[0]
        priority = category_priority_index(category, config)
        return CategoryExplanation(
            category=category,
            matched_keyword=keyword,
            matched_keywords=[match[2] for match in sorted(matches, key=lambda item: (-item[0], item[2].casefold()))],
            match_strategy="longest_keyword_first",
            priority=priority,
            merge_enabled=merge_enabled,
            reason=f"命中关键词：{keyword}；采用最长关键词优先",
        )
    unknown = config["fallback"]["unknown_category"]
    return CategoryExplanation(
        category=unknown,
        matched_keyword="",
        matched_keywords=[],
        match_strategy="longest_keyword_first",
        priority=category_priority_index(unknown, config),
        merge_enabled=False,
        reason="未命中任何品类关键词",
    )


def detect_category(original_name: str, config: Dict[str, Any]) -> Tuple[str, str, bool, List[str]]:
    explanation = explain_category(original_name, config)
    sources = ["outer_folder_name_only"] if explanation.matched_keyword else []
    return explanation.category, explanation.matched_keyword, explanation.merge_enabled, sources


def detect_orders_quantity(
    original_name: str,
    config: Dict[str, Any],
) -> Tuple[int, int, str, List[str], List[str]]:
    pattern = re.compile(r"(\d+)\s*(?:单|订单)\s*[-_,，\s]*\s*(\d+)\s*(?:个|件)")
    match = pattern.search(original_name)
    if match:
        orders = int(match.group(1))
        quantity = int(match.group(2))
        return orders, quantity, QUANTITY_SOURCE_LABELS["outer_folder_name_only"], [], []

    default_orders = int(config["fallback"].get("default_orders_per_folder", 1))
    default_qty = int(config["fallback"].get("default_quantity_per_order", 1))
    orders = max(default_orders, 1)
    quantity = max(orders * default_qty, 1)
    return orders, quantity, QUANTITY_SOURCE_LABELS["fallback"], ["外层文件夹名未识别到数量，使用 fallback"], []


def detect_do_not_merge(original_name: str, config: Dict[str, Any]) -> List[str]:
    text = original_name.casefold()
    return [str(keyword) for keyword in config.get("do_not_merge_keywords", []) or [] if str(keyword).casefold() in text]


def scan_and_detect(item: WorkItem, config: Dict[str, Any]) -> None:
    item.scan_entries = []
    item.clean_original_name, item.removed_windows_duplicate_suffix = clean_windows_duplicate_suffix(item.original_name)
    detection = Detection()
    dates, label, date_sources = detect_dates(item.original_name, config["fallback"]["unknown_date"])
    detection.dates = dates
    detection.date_label = label
    detection.date_sources = date_sources
    category, keyword, merge_enabled, category_sources = detect_category(item.original_name, config)
    detection.category = category
    detection.matched_keyword = keyword
    detection.merge_enabled = merge_enabled
    detection.category_sources = category_sources
    detection.category_priority_index = category_priority_index(category, config)
    orders, quantity, quantity_source_label, quantity_sources, ignored_quantity_sources = detect_orders_quantity(item.original_name, config)
    detection.orders = orders
    detection.quantity = quantity
    detection.quantity_source_label = quantity_source_label
    detection.quantity_sources = quantity_sources
    detection.ignored_quantity_sources = ignored_quantity_sources
    detection.do_not_merge_hits = detect_do_not_merge(item.original_name, config)
    item.detection = detection


def analyze_name(name: str, config: Dict[str, Any]) -> Tuple[WorkItem, CategoryExplanation]:
    item = WorkItem("name", name, Path(name), Path("."))
    scan_and_detect(item, config)
    return item, explain_category(name, config)


def command_test_name(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="测试单个文件夹名的识别结果")
    parser.add_argument("name", help="要测试的文件夹名或压缩包外层名")
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.default.yaml")), help="配置文件路径")
    args = parser.parse_args(argv)
    try:
        config = load_config(Path(args.config).expanduser().resolve())
        validate_config(config)
        item, explanation = analyze_name(args.name, config)
    except Exception as exc:
        print(f"[ERROR] 配置错误：{exc}")
        return 1

    det = item.detection
    already_processed = is_generated_merge_folder_name(args.name) or is_already_processed(args.name, config)
    priority_text = "未配置" if explanation.priority is None else str(explanation.priority + 1)
    print(f"输入名称：{args.name}")
    print("\n识别结果：")
    print(f"  日期：{det.date_label}")
    print(f"  品类：{det.category}")
    print(f"  命中关键词：{det.matched_keyword or '未命中'}")
    print(f"  单量：{det.orders}")
    print(f"  数量：{det.quantity}")
    print(f"  禁止合并：{'是' if det.do_not_merge_hits else '否'}")
    print(f"  禁止合并关键词：{', '.join(det.do_not_merge_hits) if det.do_not_merge_hits else '无'}")
    print(f"  排序优先级：{priority_text}")
    print(f"  已处理格式：{'是' if already_processed else '否'}")
    print(f"  建议输出名：{render_group([item], False, config, Path('.'), '测试名称').final_name if item.sequence_number is not None else render_template(config['naming']['single_template'], {'seq': 1, 'seq_range': '1', 'date': det.date_label, 'category': det.category, 'orders': det.orders, 'quantity': det.quantity, 'original_name': item.original_name, 'clean_original_name': item.clean_original_name or item.original_name, 'custom_text': config.get('naming', {}).get('custom_text', ''), 'merge_name': config.get('naming', {}).get('merge_name', det.category)})}")
    print("\n识别来源：")
    print(f"  日期来源：{'输入名称' if det.date_sources else 'fallback'}")
    print(f"  品类来源：{'输入名称' if det.category_sources else '未命中'}")
    print(f"  单量来源：{'输入名称' if det.quantity_source_label != 'fallback' else 'fallback'}")
    print(f"  数量来源：{'输入名称' if det.quantity_source_label != 'fallback' else 'fallback'}")
    print("\n诊断：")
    print(f"  {explanation.reason}")
    print(f"  策略：{explanation.match_strategy}")
    if explanation.matched_keywords:
        print(f"  所有命中关键词：{', '.join(explanation.matched_keywords)}")
    if det.do_not_merge_hits:
        print(f"  命中禁止合并关键词：{', '.join(det.do_not_merge_hits)}；行为=识别、排序、编号，但不进入自动合并")
    else:
        print("  未发现禁止合并关键词")
    if already_processed:
        print("  已处理格式：将被整理流程跳过")
    return 0


def safe_folder_name(name: str) -> str:
    cleaned = name.translate(str.maketrans({char: "-" for char in WINDOWS_ILLEGAL_CHARS})).strip().rstrip(".")
    return cleaned or "未命名"


def render_template(template: str, values: Dict[str, Any]) -> str:
    unknown = sorted(set(placeholders(template)) - set(values.keys()))
    if unknown:
        raise ConfigError(f"模板包含未知占位符：{', '.join(unknown)}")
    return safe_folder_name(template.format(**values))


def sequence_range(items: List[WorkItem], config: Dict[str, Any]) -> str:
    numbers = sorted(item.sequence_number for item in items if item.sequence_number is not None)
    if not numbers:
        return ""
    if len(numbers) == 1:
        return str(numbers[0])
    if config.get("sequence", {}).get("merged_range_style") == "list":
        return "+".join(str(number) for number in numbers)
    return f"{numbers[0]}~{numbers[-1]}"


def group_date_label(items: List[WorkItem], unknown: str) -> str:
    dates = sorted({date for item in items for date in item.detection.dates}, key=lambda d: (int(d[:2]), int(d[2:])))
    if not dates:
        return unknown
    if len(dates) == 1:
        return dates[0]
    return f"{dates[0]}-{dates[-1]}"


def render_inner_folder_name(item: WorkItem, config: Dict[str, Any]) -> str:
    return render_template(
        config["inner_folder_naming"]["template"],
        {
            "seq": item.sequence_number or "",
            "original_name": item.original_name,
            "clean_original_name": item.clean_original_name or item.original_name,
            "category": item.detection.category,
            "date": item.detection.date_label,
            "orders": item.detection.orders,
            "quantity": item.detection.quantity,
        },
    )


def render_group(items: List[WorkItem], is_merge: bool, config: Dict[str, Any], root: Path, reason: str) -> PlanGroup:
    seq_range = sequence_range(items, config)
    date_label = group_date_label(items, config["fallback"]["unknown_date"])
    category = items[0].detection.category
    orders = sum(item.detection.orders for item in items)
    quantity = sum(item.detection.quantity for item in items)
    template = config["naming"]["merged_template"] if is_merge else config["naming"]["single_template"]
    first = sorted(items, key=lambda item: item.sequence_number or 999999)[0]
    final_name = render_template(
        template,
        {
            "seq": first.sequence_number or "",
            "seq_range": seq_range,
            "date": date_label,
            "category": category,
            "orders": orders,
            "quantity": quantity,
            "original_name": first.original_name,
            "clean_original_name": first.clean_original_name or first.original_name,
            "custom_text": config.get("naming", {}).get("custom_text", ""),
            "merge_name": config.get("naming", {}).get("merge_name", category),
        },
    )
    group = PlanGroup(
        items=sorted(items, key=lambda item: item.sequence_number or 999999),
        is_merge=is_merge,
        sequence_range=seq_range,
        date_label=date_label,
        category=category,
        orders=orders,
        quantity=quantity,
        final_name=final_name,
        target_path=root / final_name,
        naming_template=template,
        reason=reason,
    )
    for item in group.items:
        item.final_path = group.target_path
        item.naming_template = template
        item.inner_name = render_inner_folder_name(item, config) if is_merge else ""
    return group


def build_merge_groups(items: List[WorkItem], config: Dict[str, Any], root: Path) -> List[PlanGroup]:
    active = [item for item in items if not item.skip_reason and item.sequence_number is not None]
    buckets: Dict[str, List[WorkItem]] = {}
    groups: List[PlanGroup] = []
    unknown = config["fallback"]["unknown_category"]
    for item in active:
        force_single = bool(item.detection.do_not_merge_hits)
        if item.detection.category == unknown or not item.detection.merge_enabled or force_single:
            groups.append(render_group([item], False, config, root, "不合并"))
        else:
            buckets.setdefault(item.detection.category, []).append(item)
    for category_items in buckets.values():
        if len(category_items) > 1:
            groups.append(render_group(category_items, True, config, root, "merge_enabled: true"))
        else:
            groups.append(render_group(category_items, False, config, root, "只有一个同类项目"))
    return sorted(groups, key=lambda group: min(item.sequence_number or 999999 for item in group.items))


def build_plan(
    root: Path,
    config: Dict[str, Any],
    mode: str,
    log_path: Path,
    archive_enabled: bool = False,
    progress_callback: Optional[ProgressCallback] = None,
) -> Tuple[List[WorkItem], List[PlanGroup]]:
    log_dry_run = mode == "dry-run"
    winrar = find_winrar()
    unrar = find_unrar()
    items: List[WorkItem] = []
    root_archives = list_root_archives(root)
    root_folders = existing_root_folders(root, config)
    scan_total = len(root_archives) * 2 + len(root_folders)
    scan_current = 0
    emit_progress(
        progress_callback,
        "scan",
        current=0,
        total=scan_total,
        message=f"发现 {len(root_archives) + len(root_folders)} 个顶层项目",
    )
    reserved = set()
    for archive in root_archives:
        scan_current += 1
        emit_progress(
            progress_callback,
            "scan",
            current=scan_current,
            total=scan_total,
            message=f"正在读取压缩包：{archive.name}",
        )
        tool, error = choose_archive_tool(archive, winrar, unrar)
        temp = WorkItem("archive", archive.stem, root / archive.stem, root, archive_path=archive)
        if not tool:
            temp.skip_reason = error
            temp.plan_failed = True
            if log_dry_run:
                log_item(log_path, mode, "plan_extract", temp, status="failed", error_message=error, source_path=archive)
            items.append(temp)
            continue
        ok, entries, list_error = run_archive_list(tool, archive)
        if not ok:
            temp.skip_reason = f"压缩包列表读取失败：{list_error}"
            temp.plan_failed = True
            if log_dry_run:
                log_item(log_path, mode, "plan_extract", temp, status="failed", error_message=temp.skip_reason, source_path=archive)
            items.append(temp)
            continue
        outer, extract_destination = archive_outer_name(archive, entries)
        stat = archive.stat()
        item = WorkItem(
            source_type="archive",
            original_name=outer,
            current_path=root / outer,
            root=root,
            archive_path=archive,
            archive_tool=tool,
            archive_entries=entries,
            extract_destination=extract_destination,
            created_time=stat.st_ctime,
            modified_time=stat.st_mtime,
        )
        item.skip_reason = processed_reason(outer, config)
        if not entries or not outer or outer in (".", "..") or Path(outer).name != outer:
            item.skip_reason = "压缩包为空或外层目录名无效。"
            item.plan_failed = True
        elif not item.skip_reason and item.current_path.exists():
            item.skip_reason = "解压目标文件夹已存在，跳过该压缩包；如需处理，会作为现有文件夹单独扫描。"
        if not item.skip_reason:
            # Keep detection based on the original outer name, even for repeated names.
            copy_index = 0
            while item.current_path in reserved or item.current_path.exists():
                copy_index += 1
                item.current_path = root / f"{outer} ({copy_index})"
            reserved.add(item.current_path)
        items.append(item)
        if log_dry_run:
            log_item(log_path, mode, "plan_extract", item, status="success" if not item.skip_reason else "skipped", error_message=item.skip_reason, source_path=archive, target_path=item.current_path)

    items.extend(root_folders)
    for item in items:
        scan_current += 1
        emit_progress(
            progress_callback,
            "scan",
            current=scan_current,
            total=scan_total,
            message=f"正在识别：{item.original_name}",
        )
        if not item.skip_reason:
            try:
                scan_and_detect(item, config)
            except Exception as exc:
                item.skip_reason = f"扫描识别失败：{exc}"
                item.plan_failed = True
        print_item_diagnostic(item, config)
        if log_dry_run:
            log_item(log_path, mode, "plan_scan", item, status="skipped" if item.skip_reason else "success", error_message=item.skip_reason)

    assign_sequence_numbers(items, config)
    if log_dry_run:
        for item in items:
            if item.skip_reason:
                log_item(log_path, mode, "plan_skip", item, status="skipped", error_message=item.skip_reason)
    groups = build_merge_groups(items, config, root)
    emit_progress(
        progress_callback,
        "plan",
        current=len(groups),
        total=len(groups),
        message=f"已生成 {len(groups)} 个整理计划",
    )
    if log_dry_run:
        for group in groups:
            for item in group.items:
                if group.target_path.exists():
                    log_item(log_path, mode, "plan_skip", item, group=group, status="skipped", error_message="目标目录已存在，apply 会按 skip 处理。")
                else:
                    log_item(log_path, mode, "plan_merge" if group.is_merge else "plan_rename", item, group=group)
            if archive_enabled:
                zip_path = zip_path_for_folder(group.target_path)
                if group.target_path.exists() and not any(item.current_path == group.target_path for item in group.items):
                    log_group_zip(log_path, mode, "plan_zip", group, status="skipped", error_message="整理目标目录已存在，apply 会跳过该整理项，因此不压缩。")
                elif zip_path.exists():
                    log_group_zip(log_path, mode, "plan_zip", group, status="skipped", error_message="同名 zip 已存在，压缩阶段会跳过。")
                else:
                    log_group_zip(log_path, mode, "plan_zip", group)
    return items, groups


def category_priority_label(item: WorkItem, config: Dict[str, Any]) -> str:
    if item.detection.category_priority_index is not None:
        return f"第 {item.detection.category_priority_index + 1} 类"
    if item.detection.category == config["fallback"]["unknown_category"]:
        return "未识别，排在最后"
    return "未在 category_priority 中，排在最后"


def print_plan(root: Path, config: Dict[str, Any], items: List[WorkItem], groups: List[PlanGroup], mode: str, archive_enabled: bool = False) -> None:
    archives = [item for item in items if item.source_type == "archive"]
    group_by_item = {id(item): group for group in groups for item in group.items}
    print("\n========== 文件整理计划 ==========")
    print(f"模式：{mode}")
    print(f"根目录：{root}")
    print("\n当前命名模板：")
    print(f"- 单个文件夹：{config['naming']['single_template']}")
    print(f"- 合并文件夹：{config['naming']['merged_template']}")
    print(f"- 内部来源文件夹：{config['inner_folder_naming']['template']}")
    print("\n发现压缩包：")
    if archives:
        for item in archives:
            print(f"- {item.archive_path.name if item.archive_path else item.original_name} -> {item.current_path.name}")
            if item.skip_reason:
                print(f"  跳过原因：{item.skip_reason}")
    else:
        print("- 未发现 zip/rar/7z 压缩包")
    assigned = [item for item in items if item.sequence_number is not None]
    print("\n分配序号：")
    if assigned:
        for item in sorted(assigned, key=lambda it: it.sequence_number or 999999):
            print(f"{item.sequence_number} = {item.original_name}")
    else:
        print("- 没有可分配序号的项目")
    skipped = [item for item in items if item.skip_reason]
    if skipped:
        print("\n跳过项目：")
        for item in skipped:
            print(f"- {item.original_name}: {item.skip_reason}")
    print("\n识别结果：")
    for item in sorted(assigned, key=lambda it: it.sequence_number or 999999):
        det = item.detection
        group = group_by_item.get(id(item))
        if group and group.is_merge:
            merge_decision = f"有同品类文件夹，合并为：{group.final_name}"
        elif group:
            merge_decision = "不合并" if group.reason == "不合并" else f"{group.reason}，不合并"
        else:
            merge_decision = "未生成整理计划"
        print(f"[{item.sequence_number}-{item.original_name}]")
        print(f"  外层文件夹名：{item.original_name}")
        print("  识别来源：outer_folder_name_only")
        print(f"  清理名称：{item.clean_original_name or item.original_name}")
        print(f"  删除末尾括号编号：{'是' if item.removed_windows_duplicate_suffix else '否'}")
        print(f"  日期：{det.date_label}")
        print(f"  识别品类：{det.category}")
        print(f"  识别数量：{det.orders}单{det.quantity}个")
        print(f"  命中关键词：{det.matched_keyword or '未命中'}")
        print(f"  品类排序：{category_priority_label(item, config)}")
        print(f"  分配序号：{item.sequence_number}")
        print(f"  merge_enabled: {str(det.merge_enabled).lower()}")
        specific_reasons = recognition_reasons(item, config)
        if specific_reasons:
            print(f"  识别/处理原因：{'；'.join(specific_reasons)}")
        if det.do_not_merge_hits:
            print(f"  强制不合并命中：{', '.join(det.do_not_merge_hits)}")
        if det.quantity_source_label == "fallback":
            print("  说明：外层文件夹名未识别到数量，使用 fallback；未扫描内层文件名和内层文件夹名")
        else:
            print("  说明：未扫描内层文件名和内层文件夹名")
        print(f"  合并判断：{merge_decision}")
        print(f"  最终名称：{group.final_name if group else '无'}")
    print("\n整理计划：")
    if not groups:
        print("- 没有可执行的合并或重命名计划")
    for group in groups:
        label = "合并" if group.is_merge else "重命名"
        if group.target_path.exists():
            label = f"跳过({label})"
        source_label = " + ".join(f"{item.sequence_number}-{item.original_name}" for item in group.items)
        print(f"- {label}: {source_label}")
        print(f"  原因：{group.reason}")
        if group.target_path.exists():
            print("  跳过原因：目标目录已存在，按 conflict.target_exists=skip 处理")
        print(f"  使用模板：{group.naming_template}")
        print(f"  最终名称：{group.final_name}")
        if group.is_merge:
            print(f"  合并组：{group.category}")
            print(f"  来源数量：{len(group.items)} 个")
            print("  来源：")
            for item in group.items:
                seq_label = item.sequence_number if item.sequence_number is not None else "未分配"
                print(f"  {seq_label}：{item.original_name}，日期：{item.detection.date_label}")
            print(f"  合并日期：{group.date_label}")
            print(f"  最终合并名称：{group.final_name}")
            print("  来源明细：")
            for item in group.items:
                seq_label = item.sequence_number if item.sequence_number is not None else "未分配"
                print(f"  - {seq_label}：{item.detection.orders}单{item.detection.quantity}个")
            print(f"  合计：{group.orders}单{group.quantity}个")
        else:
            item = group.items[0]
            print(f"  原始名称：{item.original_name}")
            print(f"  最终名称：{group.final_name}")
            print("  说明：未合并，仅添加序号，保留原始名称。")
        if group.is_merge:
            print("  合并后内部结构计划：")
            print(f"  {group.final_name}\\")
            for item in group.items:
                print(f"      {item.inner_name}\\")
    print("\n压缩计划：")
    if not archive_enabled:
        print("- 未启用 --archive，本次不会压缩最终文件夹")
        print("==================================\n")
        return
    if not groups:
        print("- 没有需要压缩的最终文件夹")
    for group in groups:
        zip_path = zip_path_for_folder(group.target_path)
        source_is_already_target = any(item.current_path == group.target_path for item in group.items)
        if group.target_path.exists() and not source_is_already_target:
            print(f"- 跳过压缩: {group.final_name}")
            print("  跳过原因：整理目标目录已存在，apply 会跳过该整理项")
        elif zip_path.exists():
            print(f"- 跳过压缩: {group.final_name} -> {zip_path.name}")
            print("  跳过原因：同名 zip 已存在")
        else:
            print(f"- 压缩: {group.final_name}\\ -> {zip_path.name}")
    print("==================================\n")


def run_extract(item: WorkItem) -> Tuple[bool, str]:
    if not item.archive_path or not item.archive_tool or not item.extract_destination:
        return False, "缺少压缩包或解压工具信息。"
    if item.current_path.exists() or item.current_path.parent != item.root:
        return False, "解压目标路径无效或已存在。"
    try:
        with tempfile.TemporaryDirectory(dir=item.root, prefix=".organizer-extract-") as temp:
            staging = Path(temp)
            contains_outer = item.extract_destination == item.archive_path.parent
            payload = staging / item.original_name if contains_outer else staging / "payload"
            destination = staging if contains_outer else payload
            destination.mkdir(exist_ok=True)
            command = [
                str(item.archive_tool), "x", "-ibck", "-o-", "-p-",
                str(item.archive_path), str(destination) + os.sep,
            ]
            proc = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800)
            if proc.returncode != 0:
                error = ((proc.stdout or "") + (proc.stderr or "")).strip()
                return False, error or f"解压工具退出码 {proc.returncode}"
            if not payload.is_dir() or payload.resolve() != payload or list(staging.iterdir()) != [payload]:
                return False, "解压结果与预览中的外层目录不一致。"
            if item.current_path.exists():
                return False, "解压目标在执行期间出现，已停止处理该压缩包。"
            payload.rename(item.current_path)
    except Exception as exc:
        return False, str(exc)
    return True, ""


def ensure_archive_extracted(item: WorkItem, log_path: Path) -> bool:
    if item.source_type != "archive":
        return item.current_path.is_dir() and item.current_path.resolve() == item.current_path.absolute()
    ok, error = run_extract(item)
    if not ok:
        item.skip_reason = error
    log_item(log_path, "apply", "extract", item, status="success" if ok else "failed", error_message=error, source_path=item.archive_path, target_path=item.current_path)
    return ok


def next_available_path(path: Path) -> Path:
    if not path.exists():
        return path
    for idx in range(1, 1000):
        candidate = path.with_name(f"{path.name}_{idx:03d}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"无法生成不冲突的路径：{path}")


def add_folder_to_zip(folder: Path, zip_path: Path) -> Tuple[int, int, int]:
    # Only remove our own staging area. Never unlink a competing publisher's file.
    with tempfile.TemporaryDirectory(dir=zip_path.parent, prefix=".organizer-zip-") as temp:
        staged = Path(temp) / "output.zip"
        write_folder_zip(folder, staged)
        revision = log_revision(staged)
        if revision is None:
            raise OSError("未能生成临时压缩包。")
        if os.name == "nt":
            staged.rename(zip_path)  # Windows refuses to replace an existing name.
        else:
            os.link(staged, zip_path)
        return revision


def write_folder_zip(folder: Path, zip_path: Path) -> None:
    with zipfile.ZipFile(zip_path, "x", compression=zipfile.ZIP_DEFLATED) as zf:
        has_entries = False
        for path in sorted(folder.rglob("*"), key=lambda p: str(p).casefold()):
            arcname = path.relative_to(folder.parent)
            if path.is_dir():
                children = list(path.iterdir())
                if not children:
                    zf.write(path, str(arcname).replace("\\", "/") + "/")
                    has_entries = True
                continue
            zf.write(path, str(arcname).replace("\\", "/"))
            has_entries = True
        if not has_entries:
            zf.write(folder, f"{folder.name}/")


def compress_groups(
    groups: List[PlanGroup],
    log_path: Path,
    run_log_path: Path,
    run_log_data: Dict[str, Any],
    run: Dict[str, Any],
    compression_status: Optional[Dict[str, str]] = None,
    progress_callback: Optional[ProgressCallback] = None,
) -> int:
    failed_count = 0
    print("\n开始压缩最终文件夹：")
    if not groups:
        print("- 没有需要压缩的最终文件夹")
        return failed_count
    emit_progress(progress_callback, "compress", current=0, total=len(groups), message="准备压缩最终文件夹")
    for index, group in enumerate(groups):
        key = absolute_text(group.target_path)
        zip_path = zip_path_for_folder(group.target_path)
        if not group.target_path.exists() or not group.target_path.is_dir():
            log_group_zip(log_path, "apply", "zip", group, status="skipped", error_message="最终文件夹不存在，跳过压缩。")
            if compression_status is not None:
                compression_status[key] = "未压缩：最终文件夹不存在"
            print(f"跳过压缩：最终文件夹不存在 -> {group.target_path}")
            emit_progress(progress_callback, "compress", current=index + 1, total=len(groups), message=group.final_name)
            continue
        if zip_path.exists():
            log_group_zip(log_path, "apply", "zip", group, status="skipped", error_message="同名 zip 已存在，未覆盖。")
            if compression_status is not None:
                compression_status[key] = "压缩包冲突"
            print(f"跳过压缩：同名 zip 已存在 -> {zip_path}")
            emit_progress(progress_callback, "compress", current=index + 1, total=len(groups), message=group.final_name)
            continue
        try:
            published = add_folder_to_zip(group.target_path, zip_path)
            try:
                append_run_operation(run_log_path, run_log_data, run, make_operation("archive_create", target_after=zip_path))
            except RunLogWriteError as save_exc:
                try:
                    if published is None or log_revision(zip_path) != published:
                        raise OSError("压缩包已变化，保留现场。")
                    zip_path.unlink()
                except OSError as rollback_exc:
                    message = f"{save_exc}；删除未记录 zip 失败：{rollback_exc}"
                    log_group_zip(log_path, "apply", "zip", group, status="failed", error_message=message)
                    raise RunLogWriteError(message) from save_exc
                raise
            log_group_zip(log_path, "apply", "zip", group)
            if compression_status is not None:
                compression_status[key] = "已压缩"
            print(f"完成压缩：{zip_path.name}")
        except RunLogWriteError:
            raise
        except FileExistsError:
            log_group_zip(log_path, "apply", "zip", group, status="skipped", error_message="同名 zip 已存在，未覆盖。")
            if compression_status is not None:
                compression_status[key] = "压缩包冲突"
            print(f"跳过压缩：同名 zip 已存在 -> {zip_path}")
        except Exception as exc:
            log_group_zip(log_path, "apply", "zip", group, status="failed", error_message=str(exc))
            if compression_status is not None:
                compression_status[key] = f"压缩失败：{exc}"
            print(f"错误：{group.final_name} 压缩失败，已跳过。原因：{exc}")
            failed_count += 1
        emit_progress(progress_callback, "compress", current=index + 1, total=len(groups), message=group.final_name)
    return failed_count


def move_without_overwrite(source: Path, target: Path) -> None:
    """All organizer moves are within one root. Do not fall back to copy/delete or nesting."""
    if os.path.lexists(target):
        raise FileExistsError(f"目标路径已存在，未覆盖：{target}")
    # Windows rename fails even if a directory appears between the check and the move.
    source.rename(target)


def apply_plan(
    groups: List[PlanGroup],
    log_path: Path,
    run_log_path: Path,
    run_log_data: Dict[str, Any],
    run: Dict[str, Any],
    progress_callback: Optional[ProgressCallback] = None,
) -> Tuple[List[PlanGroup], int]:
    completed_groups: List[PlanGroup] = []
    failed_count = 0
    emit_progress(progress_callback, "apply", current=0, total=len(groups), message="准备执行整理计划")
    for index, group in enumerate(groups):
        result_id = history_result_id(index)
        try:
            if group_target_conflicts(group):
                reason = "目标目录已存在，按 conflict.target_exists=skip 跳过。"
                group.apply_error = reason
                for item in group.items:
                    log_item(log_path, "apply", "skip", item, group=group, status="skipped", error_message=reason)
                update_history_result(run_log_path, run_log_data, run, result_id, "skipped", reason)
                print(f"跳过：目标目录已存在 -> {group.target_path}")
                continue
            for item in group.items:
                if not ensure_archive_extracted(item, log_path):
                    raise RuntimeError(f"来源准备失败：{item.original_name} {item.skip_reason}")
            if group.is_merge:
                group.target_path.mkdir(parents=False, exist_ok=False)
                try:
                    append_run_operation(run_log_path, run_log_data, run, make_operation("create_dir", target_after=group.target_path))
                except RunLogWriteError as save_exc:
                    try:
                        group.target_path.rmdir()
                    except OSError as rollback_exc:
                        message = f"{save_exc}；删除未记录空目录失败：{rollback_exc}"
                        for item in group.items:
                            log_item(log_path, "apply", "skip", item, group=group, status="failed", error_message=message)
                        raise RunLogWriteError(message) from save_exc
                    raise
                for item_index, item in enumerate(group.items):
                    destination = next_available_path(group.target_path / item.inner_name)
                    source_before = item.current_path
                    move_without_overwrite(item.current_path, destination)
                    is_last_operation = item_index == len(group.items) - 1
                    previous_result = None
                    if is_last_operation:
                        result = find_history_result(run, result_id)
                        previous_result = (result.get("status", ""), result.get("error_reason", ""))
                        set_history_result(run, result_id, "success")
                    try:
                        append_run_operation(
                            run_log_path,
                            run_log_data,
                            run,
                            make_operation("move", source_before=source_before, target_after=destination),
                        )
                    except RunLogWriteError as save_exc:
                        if previous_result is not None:
                            set_history_result(run, result_id, previous_result[0], previous_result[1])
                        try:
                            move_without_overwrite(destination, source_before)
                        except Exception as rollback_exc:
                            message = f"{save_exc}；回滚移动失败：{rollback_exc}"
                            log_item(
                                log_path,
                                "apply",
                                "skip",
                                item,
                                group=group,
                                status="failed",
                                error_message=message,
                                source_path=destination,
                                target_path=source_before,
                            )
                            raise RunLogWriteError(message) from save_exc
                        raise
                    item.applied = True
                    log_item(log_path, "apply", "move", item, group=group, source_path=source_before, target_path=destination)
                    log_item(log_path, "apply", "merge", item, group=group, source_path=destination, target_path=group.target_path)
                print(f"完成合并：{group.final_name}")
                completed_groups.append(group)
            else:
                item = group.items[0]
                if item.current_path == group.target_path:
                    log_item(log_path, "apply", "rename", item, group=group, status="skipped", error_message="来源名称已经等于目标名称。")
                    print(f"跳过重命名：{item.current_path.name}")
                    completed_groups.append(group)
                    update_history_result(run_log_path, run_log_data, run, result_id, "success")
                    continue
                source_before = item.current_path
                move_without_overwrite(item.current_path, group.target_path)
                result = find_history_result(run, result_id)
                previous_result = (result.get("status", ""), result.get("error_reason", ""))
                set_history_result(run, result_id, "success")
                try:
                    append_run_operation(
                        run_log_path,
                        run_log_data,
                        run,
                        make_operation("move", source_before=source_before, target_after=group.target_path),
                    )
                except RunLogWriteError as save_exc:
                    set_history_result(run, result_id, previous_result[0], previous_result[1])
                    try:
                        move_without_overwrite(group.target_path, source_before)
                    except Exception as rollback_exc:
                        message = f"{save_exc}；回滚移动失败：{rollback_exc}"
                        log_item(
                            log_path,
                            "apply",
                            "skip",
                            item,
                            group=group,
                            status="failed",
                            error_message=message,
                            source_path=group.target_path,
                            target_path=source_before,
                        )
                        raise RunLogWriteError(message) from save_exc
                    raise
                item.applied = True
                log_item(log_path, "apply", "rename", item, group=group, source_path=source_before, target_path=group.target_path)
                print(f"完成重命名：{item.original_name} -> {group.final_name}")
                completed_groups.append(group)
        except RunLogWriteError:
            raise
        except Exception as exc:
            failed_count += 1
            reason = str(exc)
            group.apply_error = reason
            for item in group.items:
                if not item.applied:
                    log_item(log_path, "apply", "skip", item, group=group, status="failed", error_message=reason)
            update_history_result(run_log_path, run_log_data, run, result_id, "failed", reason)
            print(f"错误：{group.final_name} 执行失败，已跳过。原因：{reason}")
        finally:
            emit_progress(
                progress_callback,
                "apply",
                current=index + 1,
                total=len(groups),
                message=group.final_name,
            )
    return completed_groups, failed_count


def find_last_undoable_run(data: Dict[str, Any], root: Path) -> Optional[Dict[str, Any]]:
    root = root.resolve()
    for run in reversed(data.get("runs", [])):
        if not isinstance(run, dict) or run.get("mode", "apply") not in ("apply", "dry-run", "undo-last"):
            raise ValueError("日志中有无法识别的批次，不能安全选择撤销目标。")
        if not is_apply_run(run):
            continue
        if not isinstance(run.get("root"), str) or not Path(run["root"]).is_absolute():
            raise ValueError("日志中的根目录无效。")
        if Path(run["root"]).resolve() != root:
            raise ValueError("记录的根目录与当前目录不一致，已停止撤销。")
        if not isinstance(run.get("undone", False), bool) or run.get("status") not in (
            "running", "failed", "partial", "success"
        ):
            raise ValueError("批次状态无效。")
        if run.get("undo_status", "") not in ("", "failed", "partial", "success"):
            raise ValueError("撤销状态无效，不能跳过该批次。")
        if run.get("undone") is True:
            # v2.6.0 consumed failed attempts. A partial legacy attempt lacks checkpoints.
            if run.get("undo_status") == "partial":
                raise ValueError("旧版记录存在未完成的部分撤销，缺少逐步进度，请先核对日志。")
            if run.get("undo_status") != "failed":
                if run.get("undo_status") != "success":
                    raise ValueError("已撤销批次缺少成功状态，请核对日志。")
                continue
        if run.get("status") not in UNDOABLE_RUN_STATUSES:
            if run.get("operations"):
                raise ValueError("不完整的批次含有已执行操作，请先核对日志。")
            continue
        if not isinstance(run.get("operations"), list) or not run["operations"]:
            raise ValueError("可撤销批次缺少操作记录。")
        return run
    return None


def validate_undo_operations(run: Dict[str, Any], root: Path) -> None:
    """Validate the entire batch before printing the plan or moving anything."""
    root = root.resolve()
    if not isinstance(run.get("run_id"), str) or not run["run_id"].strip():
        raise ValueError("批次标识缺失。")
    created = set()
    targets = set()
    sources = set()

    def checked_path(value: Any, field_name: str) -> Path:
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(f"{field_name} 必须是绝对路径。")
        path = Path(value)
        if ".." in path.parts or path.resolve() != path or root not in path.parents:
            raise ValueError(f"{field_name} 不属于当前根目录或包含重定向路径。")
        if path.name.casefold() in {RUN_LOG_NAME, "rename_log.csv", ".organizer.lock"}:
            raise ValueError(f"{field_name} 指向运行日志或锁文件。")
        return path

    for index, operation in enumerate(run["operations"], 1):
        if not isinstance(operation, dict) or not isinstance(operation.get("undo_completed", False), bool):
            raise ValueError(f"第 {index} 项操作格式无效。")
        action = operation.get("action")
        if action != "move" and "source_before" in operation:
            raise ValueError(f"第 {index} 项含有不适用的移回路径。")
        target = checked_path(operation.get("target_after"), "target_after")
        if target in targets:
            raise ValueError(f"第 {index} 项操作目标重复。")
        targets.add(target)
        if action == "move":
            source = checked_path(operation.get("source_before"), "source_before")
            if source.parent != root or source == target or source in sources:
                raise ValueError(f"第 {index} 项移回路径不合法。")
            if target.parent != root and target.parent not in created:
                raise ValueError(f"第 {index} 项没有对应的合并目录创建记录。")
            sources.add(source)
        elif action == "create_dir" and target.parent == root:
            created.add(target)
        elif action == "archive_create" and target.parent == root and target.suffix.lower() == ".zip":
            continue
        else:
            raise ValueError(f"第 {index} 项操作未知或路径不完整。")


def pending_undo_operations(run: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [op for op in reversed(run["operations"]) if not op.get("undo_completed")]


def plan_digest(payload: Any) -> str:
    engine = Path(__file__).resolve()
    scripts = [engine, engine.with_name("config_manager.py")]
    identity = [str(engine), sys.executable, sys.version, [
        hashlib.sha256(path.read_bytes()).hexdigest() for path in scripts if path.is_file()
    ]]
    encoded = json.dumps([identity, payload], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def undo_preview(root: Path, run: Dict[str, Any]) -> Dict[str, Any]:
    operations = pending_undo_operations(run)
    return {
        "root": str(root), "run_id": run["run_id"], "time": run.get("time", ""),
        "moves": sum(op["action"] == "move" for op in operations),
        "directories": sum(op["action"] == "create_dir" for op in operations),
        "token": plan_digest(["undo", root, run]),
    }


def print_undo_plan(run: Dict[str, Any], log_path: Path) -> None:
    print("\n========== 撤销上次整理计划 ==========")
    print(f"run_id：{run.get('run_id', '')}")
    print(f"运行时间：{run.get('time', '')}")
    print(f"原始状态：{run.get('status', '')}")
    print(f"根目录：{run.get('root', '')}")
    print("\n将按记录倒序处理：")
    for operation in pending_undo_operations(run):
        action = operation.get("action", "")
        source = Path(operation["source_before"]) if operation.get("source_before") else None
        target = Path(operation["target_after"]) if operation.get("target_after") else None
        if action == "move":
            print(f"- 移回: {target} -> {source}")
            log_undo(log_path, "plan_undo", source_path=target, target_path=source)
        elif action == "create_dir":
            print(f"- 删除空目录: {target}")
            log_undo(log_path, "plan_undo", source_path=target, target_path=target)
        elif action == "archive_create":
            print(f"- 本次生成 zip，不自动删除: {target}")
            log_undo(log_path, "plan_undo", status="skipped", error_message="archive_create 第一版撤销不删除 zip。", source_path=target, target_path=target)
        else:
            print(f"- 跳过未知操作: {action}")
            log_undo(log_path, "plan_undo", status="skipped", error_message=f"未知操作：{action}", source_path=target, target_path=source)
    print("====================================\n")


def undo_move(source_before: Path, target_after: Path, log_path: Path) -> Tuple[int, int]:
    if not target_after.exists():
        message = "撤销来源不存在，跳过。"
        log_undo(log_path, "undo_skip", status="skipped", error_message=message, source_path=target_after, target_path=source_before)
        print(f"跳过移回：{message} {target_after}")
        return 0, 1
    if source_before.exists():
        message = "回退目标已存在，跳过，避免覆盖。"
        log_undo(log_path, "undo_skip", status="skipped", error_message=message, source_path=target_after, target_path=source_before)
        print(f"跳过移回：{message} {source_before}")
        return 0, 1
    if not source_before.parent.exists():
        message = "回退目标父目录不存在，跳过。"
        log_undo(log_path, "undo_skip", status="skipped", error_message=message, source_path=target_after, target_path=source_before)
        print(f"跳过移回：{message} {source_before.parent}")
        return 0, 1
    try:
        move_without_overwrite(target_after, source_before)
        log_undo(log_path, "undo_move", source_path=target_after, target_path=source_before)
        print(f"完成移回：{target_after} -> {source_before}")
        return 1, 0
    except Exception as exc:
        log_undo(log_path, "undo_error", status="failed", error_message=str(exc), source_path=target_after, target_path=source_before)
        print(f"错误：移回失败 {target_after} -> {source_before}，原因：{exc}")
        return 0, 1


def undo_created_dir(target_after: Path, log_path: Path) -> Tuple[int, int]:
    if not target_after.exists():
        message = "本次创建目录已不存在，跳过。"
        log_undo(log_path, "undo_skip", status="skipped", error_message=message, source_path=target_after, target_path=target_after)
        print(f"跳过删除空目录：{message} {target_after}")
        return 0, 1
    if not target_after.is_dir():
        message = "记录目标不是目录，跳过。"
        log_undo(log_path, "undo_skip", status="skipped", error_message=message, source_path=target_after, target_path=target_after)
        print(f"跳过删除空目录：{message} {target_after}")
        return 0, 1
    try:
        next(target_after.iterdir())
    except StopIteration:
        try:
            target_after.rmdir()
            log_undo(log_path, "undo_remove_empty_dir", source_path=target_after, target_path=target_after)
            print(f"完成删除空目录：{target_after}")
            return 1, 0
        except Exception as exc:
            log_undo(log_path, "undo_error", status="failed", error_message=str(exc), source_path=target_after, target_path=target_after)
            print(f"错误：删除空目录失败 {target_after}，原因：{exc}")
            return 0, 1
    except Exception as exc:
        log_undo(log_path, "undo_error", status="failed", error_message=str(exc), source_path=target_after, target_path=target_after)
        print(f"错误：检查目录失败 {target_after}，原因：{exc}")
        return 0, 1
    message = "目录非空，跳过，避免删除未知文件。"
    log_undo(log_path, "undo_skip", status="skipped", error_message=message, source_path=target_after, target_path=target_after)
    print(f"跳过删除空目录：{message} {target_after}")
    return 0, 1


def undo_last(
    root: Path,
    log_path: Path,
    run_log_path: Path,
    confirmed: bool = False,
    progress_callback: Optional[ProgressCallback] = None,
    expected_plan: Optional[str] = None,
    preview_only: bool = False,
) -> int:
    try:
        data = load_run_log(run_log_path)
        run = find_last_undoable_run(data, root)
        if run is not None:
            validate_undo_operations(run, root)
    except Exception as exc:
        message = f"organizer_run_log.json 损坏或无法读取：{exc}"
        log_undo(log_path, "undo_error", status="failed", error_message=message)
        print(f"错误：{message}")
        print("未执行任何撤销移动。")
        emit_progress(progress_callback, "complete", message=message, status="failed")
        return 1

    if preview_only:
        print(PREVIEW_LINE_PREFIX + json.dumps(undo_preview(root, run) if run else {}, ensure_ascii=False))
        return 0
    if expected_plan is not None and (not run or undo_preview(root, run)["token"] != expected_plan):
        message = "撤销批次或操作已变化，请重新核对后再撤销。"
        print(message)
        emit_progress(progress_callback, "complete", message=message, status="failed")
        return 1
    if run is None:
        log_undo(log_path, "undo_skip", status="skipped", error_message="没有找到可撤销的最近一次 apply run。")
        print("没有找到可撤销的最近一次 apply run。")
        emit_progress(progress_callback, "complete", current=0, total=0, message="没有可撤销的整理记录", status="success")
        return 0

    print_undo_plan(run, log_path)
    if confirmed:
        print("已通过 --yes 确认，开始执行 undo-last")
        log_confirmation(log_path, "undo-last", "arg_yes")
    else:
        answer = input("即将执行以上撤销计划，是否继续？输入 YES 后继续：").strip()
        if answer != "YES":
            log_undo(log_path, "undo_skip", status="cancelled", error_message="用户未输入 YES，取消撤销。")
            print("已取消：未输入大写 YES，没有执行任何撤销。")
            emit_progress(progress_callback, "complete", message="用户取消撤销", status="cancelled")
            return 0
        log_confirmation(log_path, "undo-last", "cli_yes")

    if isinstance(data, RunLog) and log_revision(run_log_path) != data.revision:
        message = "确认期间撤销记录已改变，请重新核对批次。"
        log_undo(log_path, "undo_error", status="failed", error_message=message)
        print(message)
        emit_progress(progress_callback, "complete", message=message, status="failed")
        return 1
    success_count = 0
    issue_count = 0
    operations = pending_undo_operations(run)
    emit_progress(progress_callback, "undo", current=0, total=len(operations), message="准备撤销已记录操作")
    for index, operation in enumerate(operations):
        action = operation.get("action", "")
        target_after = Path(operation["target_after"]) if operation.get("target_after") else None
        source_before = Path(operation["source_before"]) if operation.get("source_before") else None
        if action == "move" and source_before is not None and target_after is not None:
            moved_revision = log_revision(target_after)
            successes, issues = undo_move(source_before, target_after, log_path)
            success_count += successes
            issue_count += issues
        elif action == "create_dir" and target_after is not None:
            successes, issues = undo_created_dir(target_after, log_path)
            success_count += successes
            issue_count += issues
        elif action == "archive_create" and target_after is not None:
            message = "archive_create 第一版撤销不删除 zip；该文件是本次生成产物。"
            log_undo(log_path, "undo_skip", status="skipped", error_message=message, source_path=target_after, target_path=target_after)
            print(f"提示：{message} {target_after}")
            successes = 0
        else:
            raise ValueError("未通过撤销操作校验。")
        if successes or action == "archive_create":
            operation["undo_completed"] = True
            run["undone"] = False
            try:
                safe_write_run_log(run_log_path, data)
            except RunLogWriteError as exc:
                message = f"无法记录本步撤销进度，已停止，请核对日志：{exc}"
                try:
                    if action == "move":
                        if moved_revision is None or log_revision(source_before) != moved_revision:
                            raise OSError("已移回项目又发生变化，未再次移动")
                        move_without_overwrite(source_before, target_after)
                        message += "。本步移动已回滚，可重试。"
                    elif action == "create_dir":
                        target_after.mkdir(exist_ok=False)
                        message += "。本步空目录已恢复，可重试。"
                except OSError as rollback_exc:
                    message += f"。本步回滚未完成，请人工核对 {target_after} 和 {source_before}，原因 {rollback_exc}"
                log_undo(log_path, "undo_error", status="failed", error_message=message)
                print(message)
                emit_progress(progress_callback, "complete", message=message, status="failed")
                return 1
        emit_progress(
            progress_callback,
            "undo",
            current=index + 1,
            total=len(operations),
            message=action or "未知操作",
        )

    if issue_count == 0:
        undo_status = "success"
    elif success_count > 0:
        undo_status = "partial"
    else:
        undo_status = "failed"
    try:
        update_run_undo_status(run_log_path, data, run, issue_count == 0, undo_status)
    except RunLogWriteError as exc:
        message = f"无法保存 undo 最终状态：{exc}"
        log_undo(log_path, "undo_error", status="failed", error_message=message)
        print(f"错误：{message}")
        emit_progress(progress_callback, "complete", message=message, status="failed")
        return 1
    print(f"undo-last 完成，状态：{undo_status}。日志已写入：{log_path}")
    emit_progress(
        progress_callback,
        "complete",
        current=len(operations),
        total=len(operations),
        message=f"撤销完成：{undo_status}",
        status=undo_status,
    )
    return 1 if undo_status == "failed" else 0


def preview_rows(items: List[WorkItem], groups: List[PlanGroup]) -> List[Dict[str, str]]:
    group_by_item = {id(item): group for group in groups for item in group.items}
    rows = []
    for item in sorted(items, key=lambda current: current.sequence_number or 999999):
        det = item.detection
        group = group_by_item.get(id(item))
        reason = item.skip_reason
        status = "skipped" if reason or not group else "planned"
        if group and group_target_conflicts(group):
            status = "conflict"
            reason = "目标目录已存在，执行时跳过。"
        if status != "planned":
            action = "跳过"
        elif group.is_merge:
            action = "合并"
        elif item.current_path == group.target_path:
            action = "保持"
        else:
            action = "重命名"
        rows.append({
            "sequence": str(item.sequence_number or ""),
            "original_name": item.original_name,
            "detected_date": det.date_label,
            "detected_category": det.category,
            "matched_keyword": det.matched_keyword,
            "orders": str(det.orders or ""),
            "quantity": str(det.quantity or ""),
            "action": action,
            "target_name": group.final_name if group else "",
            "status": status,
            "reason": reason,
        })
    return rows


def apply_plan_digest(
    root: Path, config_path: Path, config: Dict[str, Any], items: List[WorkItem], groups: List[PlanGroup]
) -> str:
    # Only top-level sources and the effective plan participate. A preview's own
    # logs and report must not invalidate it, nor may internal names affect detection.
    sources = []
    for item in items:
        source = item.archive_path or item.current_path
        sources.append((
            source, log_revision(source), item.current_path, item.inner_name, item.archive_tool,
            item.sequence_number, item.final_path, item.skip_reason,
        ))
    targets = [(group.target_path, group_target_conflicts(group)) for group in groups]
    return plan_digest(["apply", root, config_path, config, sources, targets])


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Windows 文件整理自动化脚本 MVP")
    parser.add_argument("--root", required=True, help="需要处理的根目录")
    parser.add_argument("--config", default=str(Path(__file__).with_name("config.default.yaml")), help="配置文件路径")
    parser.add_argument("--dry-run", action="store_true", help="只预览计划，不执行真实修改")
    parser.add_argument("--apply", action="store_true", help="执行真实整理，执行前仍需输入 YES")
    parser.add_argument("--undo-last", action="store_true", help="撤销最近一次成功或部分成功的 apply 运行")
    parser.add_argument("--archive", action="store_true", help="apply 成功后压缩最终文件夹")
    parser.add_argument("--yes", action="store_true", help="已确认执行 apply 或 undo-last，跳过命令行 YES 输入")
    parser.add_argument("--preview-json", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--preview-undo", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--expect-plan", help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "check-config":
        return command_check_config(argv[1:])
    if argv and argv[0] == "test-name":
        return command_test_name(argv[1:])
    args = parse_args(argv)
    progress_callback = cli_progress_callback()
    emit_progress(progress_callback, "validate", message="正在验证路径、模式与配置")
    root = Path(args.root).expanduser().resolve()
    config_path = Path(args.config).expanduser().resolve()
    mode_count = sum(1 for enabled in (args.dry_run, args.apply, args.undo_last, args.preview_undo) if enabled)
    if (args.preview_json and not args.dry_run) or (args.expect_plan is not None and not (args.apply or args.undo_last)):
        print("错误：预览或执行校验参数与当前操作不匹配。")
        return 2
    if mode_count > 1:
        print("错误：--dry-run、--apply 和 --undo-last 不能同时使用。")
        emit_progress(progress_callback, "complete", message="运行模式冲突", status="failed")
        return 2
    if args.archive and args.undo_last:
        print("错误：--undo-last 模式不支持 --archive")
        emit_progress(progress_callback, "complete", message="撤销模式不支持压缩", status="failed")
        return 2
    if args.archive and not args.apply:
        print("错误：--archive 只在 --apply 模式下生效")
        emit_progress(progress_callback, "complete", message="压缩只在 apply 模式生效", status="failed")
        return 2
    if args.yes and args.dry_run:
        print("错误：--yes 不能用于 --dry-run")
        emit_progress(progress_callback, "complete", message="dry-run 不接受 --yes", status="failed")
        return 2
    if args.yes and not (args.apply or args.undo_last):
        print("错误：--yes 只能与 --apply 或 --undo-last 一起使用")
        emit_progress(progress_callback, "complete", message="--yes 缺少 apply 或 undo-last", status="failed")
        return 2
    if not root.exists() or not root.is_dir():
        print(f"错误：root 不是有效目录：{root}")
        emit_progress(progress_callback, "complete", message=f"root 不是有效目录：{root}", status="failed")
        return 2
    try:
        with exclusive_file_lock(root / ".organizer.lock"):
            if args.preview_undo:
                return undo_last(root, root / "rename_log.csv", root / RUN_LOG_NAME, preview_only=True)
            return execute_root(args, root, config_path, progress_callback)
    except OSError as exc:
        print(f"错误：{exc}")
        emit_progress(progress_callback, "complete", message=str(exc), status="failed")
        return 1


def execute_root(
    args: argparse.Namespace, root: Path, config_path: Path, progress_callback: Optional[ProgressCallback]
) -> int:
    mode = "undo-last" if args.undo_last else ("apply" if args.apply else "dry-run")
    log_path = root / "rename_log.csv"
    run_log_path = root / RUN_LOG_NAME
    if args.undo_last:
        return undo_last(
            root,
            log_path,
            run_log_path,
            confirmed=args.yes,
            expected_plan=args.expect_plan,
            progress_callback=progress_callback,
        )
    try:
        config = load_config(config_path)
        validate_config(config)
    except Exception as exc:
        write_log(log_path, {"time": now_text(), "mode": mode, "action": "plan_skip" if mode == "dry-run" else "skip", "status": "failed", "error_message": str(exc)})
        print(f"配置错误：{exc}")
        emit_progress(progress_callback, "complete", message=f"配置错误：{exc}", status="failed")
        return 1
    try:
        items, groups = build_plan(
            root,
            config,
            mode,
            log_path,
            archive_enabled=args.archive,
            progress_callback=progress_callback,
        )
        print_plan(root, config, items, groups, mode, archive_enabled=args.archive)
        if args.preview_json or args.expect_plan is not None:
            token = apply_plan_digest(root, config_path, config, items, groups)
            if args.expect_plan is not None and args.expect_plan != token:
                raise ValueError("目录、规则或整理计划已经变化，请重新扫描预览。")
    except Exception as exc:
        write_log(log_path, {"time": now_text(), "mode": mode, "action": "plan_skip" if mode == "dry-run" else "skip", "status": "failed", "error_message": str(exc)})
        print(f"生成计划失败：{exc}")
        emit_progress(progress_callback, "complete", message=f"生成计划失败：{exc}", status="failed")
        return 1
    if mode == "dry-run":
        emit_progress(progress_callback, "report", message="正在生成 dry-run 报告")
        report = safe_write_organize_report(root, items, groups, mode, log_path, archive_enabled=args.archive, config=config)
        if args.preview_json:
            print(PREVIEW_LINE_PREFIX + json.dumps({
                "token": token, "root": str(root), "rows": preview_rows(items, groups),
                "report": str(report or ""),
            }, ensure_ascii=False), flush=True)
        print("dry-run 完成：没有解压、移动、重命名、合并或压缩任何文件夹。")
        print(f"日志已写入：{log_path}")
        emit_progress(
            progress_callback,
            "complete",
            current=len(items),
            total=len(items),
            message=f"dry-run 完成，共 {len(items)} 项",
            status="success",
        )
        return 0
    if args.yes:
        print("已通过 --yes 确认，开始执行 apply")
        log_confirmation(log_path, "apply", "arg_yes")
    else:
        answer = input("即将执行以上整理计划，是否继续？输入 YES 后继续：").strip()
        if answer != "YES":
            write_log(log_path, {"time": now_text(), "mode": "apply", "action": "skip", "status": "cancelled", "error_message": "用户未输入 YES，取消执行。"})
            print("已取消：未输入大写 YES，没有执行任何真实修改。")
            emit_progress(progress_callback, "complete", message="用户取消执行", status="cancelled")
            return 0
        log_confirmation(log_path, "apply", "cli_yes")
    if not groups and not any(item.plan_failed for item in items):
        for item in items:
            log_item(log_path, "apply", "skip", item, status="skipped", error_message=item.skip_reason)
        report = safe_write_organize_report(
            root, items, groups, mode, log_path, archive_enabled=args.archive, config=config,
        )
        print("没有待整理项目，未创建新批次。")
        emit_progress(progress_callback, "complete", message="没有待整理项目",
                      status="no_changes", report_path=str(report or ""))
        return 0
    try:
        run_log_data, run = create_apply_run(root, run_log_path, groups)
    except Exception as exc:
        write_log(log_path, {"time": now_text(), "mode": "apply", "action": "skip", "status": "failed", "error_message": f"无法创建 organizer_run_log.json：{exc}"})
        print(f"错误：无法创建 organizer_run_log.json：{exc}")
        print("未执行任何真实整理。")
        emit_progress(progress_callback, "complete", message=f"无法创建撤销日志：{exc}", status="failed")
        return 1
    for item in items:
        if item.skip_reason:
            log_item(log_path, "apply", "skip", item, status="skipped", error_message=item.skip_reason)
    try:
        completed_groups, failed_count = apply_plan(
            groups,
            log_path,
            run_log_path,
            run_log_data,
            run,
            progress_callback=progress_callback,
        )
        compression_status: Dict[str, str] = {}
        if args.archive:
            failed_count += compress_groups(
                completed_groups,
                log_path,
                run_log_path,
                run_log_data,
                run,
                compression_status,
                progress_callback=progress_callback,
            )
    except RunLogWriteError as exc:
        write_log(
            log_path,
            {
                "time": now_text(),
                "mode": "apply",
                "action": "skip",
                "status": "failed",
                "error_message": str(exc),
            },
        )
        print(f"错误：{exc}")
        print("已停止后续整理，避免产生无法记录撤销信息的操作。")
        emit_progress(progress_callback, "complete", message=str(exc), status="failed")
        return 1
    emit_progress(progress_callback, "report", message="正在生成整理报告")
    report = safe_write_organize_report(
        root,
        items,
        groups,
        mode,
        log_path,
        archive_enabled=args.archive,
        config=config,
        completed_groups=completed_groups,
        compression_status=compression_status,
    )
    operation_count = len(run.get("operations", []))
    if operation_count == 0:
        run_status = "failed"
    elif failed_count or any(item.plan_failed for item in items):
        run_status = "partial"
    else:
        run_status = "success"
    try:
        update_run_status(run_log_path, run_log_data, run, run_status)
    except RunLogWriteError as exc:
        write_log(
            log_path,
            {
                "time": now_text(),
                "mode": "apply",
                "action": "skip",
                "status": "failed",
                "error_message": str(exc),
            },
        )
        print(f"错误：{exc}")
        print("无法保存 apply 最终状态。")
        emit_progress(progress_callback, "complete", message=str(exc), status="failed")
        return 1
    print(f"apply 完成，状态：{run_status}。日志已写入：{log_path}")
    print(f"可撤销操作日志已写入：{run_log_path}")
    emit_progress(
        progress_callback,
        "complete",
        current=len(groups),
        total=len(groups),
        message=f"整理完成：{run_status}",
        status=run_status,
        report_path=str(report or ""),
    )
    return 1 if run_status == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())

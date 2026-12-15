from __future__ import annotations

from dataclasses import dataclass, replace
from collections import deque
import json
import math
import os
import re
import shutil
import subprocess
from pathlib import Path
import sys
import threading
from typing import Any, Callable, Literal, cast

from update_manager import DownloadProgress


SETTINGS_NAME = "launcher_settings.json"
PROGRESS_LINE_PREFIX = "@@FILE_ORGANIZER_PROGRESS@@ "
PREVIEW_LINE_PREFIX = "@@FILE_ORGANIZER_PREVIEW@@ "
Mode = Literal["dry-run", "apply", "undo-last"]
UpdateStatus = Literal[
    "checking",
    "latest",
    "available",
    "downloading",
    "verifying",
    "cancelled",
    "failed",
    "preparing_install",
    "updater_started",
    "downloaded",
]
VALID_MODES: set[str] = {"dry-run", "apply", "undo-last"}
VALID_HISTORY_MODES: set[str] = {"apply", "dry-run", "undo-last"}
PREVIEW_COLUMN_WIDTHS = {
    "序号": 48,
    "原文件夹": 210,
    "识别日期": 82,
    "识别品类": 118,
    "命中关键词": 130,
    "单量": 60,
    "数量": 60,
    "动作": 72,
    "目标名称": 220,
    "状态": 78,
    "原因": 240,
}
PREVIEW_COLUMN_MAX_WIDTH = 600
PREVIEW_COLUMN_PADDING = 24
RUN_STATUS_TEXT = {
    "success": "成功",
    "partial": "部分成功",
    "failed": "失败",
    "running": "执行中断",
}
RESULT_STATUS_TEXT = {
    "success": "成功",
    "skipped": "跳过",
    "failed": "失败",
    "pending": "执行中断",
}
VALID_RUN_STATUSES = frozenset(RUN_STATUS_TEXT)
VALID_RESULT_STATUSES = frozenset(RESULT_STATUS_TEXT)
EMPTY_HISTORY_TEXT = "暂无执行历史，完成一次执行整理后会显示在这里"
LEGACY_HISTORY_TEXT = "旧版记录，详情不完整"
LEGACY_HISTORY_PARTIAL_TEXT = "旧版记录，详情不完整；以下仅显示日志里已记录的操作路径"
LEGACY_OPERATION_TEXT = {
    "move": "移动/重命名",
    "create_dir": "创建目录",
    "archive_create": "创建压缩包",
}


class OperationGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._task_running = False
        self._update_running = False

    def begin_task(self) -> bool:
        with self._lock:
            if self._task_running or self._update_running:
                return False
            self._task_running = True
            return True

    def end_task(self) -> None:
        with self._lock:
            self._task_running = False

    def begin_update(self) -> bool:
        with self._lock:
            if self._task_running or self._update_running:
                return False
            self._update_running = True
            return True

    def end_update(self) -> None:
        with self._lock:
            self._update_running = False


@dataclass(frozen=True)
class LauncherSettings:
    python_command: str
    script_path: str
    root_path: str
    config_path: str
    mode: Mode
    archive_enabled: bool
    open_result_folder: bool
    last_output_dir: str = ""
    workers: int = 4


@dataclass(frozen=True)
class PreviewRow:
    sequence: str
    original_name: str
    detected_date: str
    detected_category: str
    matched_keyword: str
    orders: str
    quantity: str
    action: str
    target_name: str
    status: str
    reason: str


@dataclass(frozen=True)
class PreviewPlan:
    root: Path
    token: str
    rows: tuple[PreviewRow, ...] = ()
    report: Path | None = None
    run_id: str = ""
    time: str = ""
    moves: int = 0
    directories: int = 0


@dataclass(frozen=True)
class ValidationResult:
    script_path: Path
    root_path: Path
    config_path: Path | None


@dataclass(frozen=True)
class UpdateProgressText:
    downloaded: str
    speed: str
    remaining: str
    percent: str
    value: float
    indeterminate: bool


@dataclass(frozen=True)
class OperationProgress:
    phase: str
    current: int | None = None
    total: int | None = None
    message: str = ""
    status: str = "running"
    report_path: str | None = None


@dataclass(frozen=True)
class OperationProgressView:
    phase_label: str
    count_text: str
    message: str
    value: float
    indeterminate: bool


@dataclass(frozen=True)
class ResponsiveLayout:
    sidebar_width: int
    outer_padding: int
    page_padding: int
    feedback_wraplength: int


@dataclass(frozen=True)
class HistorySourceItem:
    original_name: str
    source_type: str
    source_path: str


@dataclass(frozen=True)
class HistoryResult:
    result_id: str
    final_name: str
    target_path: str
    source_items: tuple[HistorySourceItem, ...]
    merged: bool
    date: str
    category: str
    orders: int
    quantity: int
    matched_keywords: tuple[str, ...]
    status: str
    status_text: str
    error_reason: str


@dataclass(frozen=True)
class LegacyHistoryOperation:
    action: str
    action_text: str
    source_before: str
    target_after: str


@dataclass(frozen=True)
class HistoryRun:
    run_id: str
    time: str
    root: str
    status: str
    status_text: str
    has_complete_details: bool
    results: tuple[HistoryResult, ...]
    legacy_operations: tuple[LegacyHistoryOperation, ...] = ()


@dataclass(frozen=True)
class ApplyHistoryState:
    runs: tuple[HistoryRun, ...]
    error: str = ""


def app_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def ps_quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def clean_path_value(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
        return cleaned[1:-1].strip()
    return cleaned


def format_python_command(command: str) -> str:
    value = clean_path_value(command)
    lower_value = value.lower()
    looks_like_path = (
        "\\" in value
        or "/" in value
        or ":" in value
        or lower_value.endswith(".exe")
    )
    if looks_like_path:
        return f"& {ps_quote(Path(value).expanduser().resolve())}"
    if not re.fullmatch(r"[\w.-]+(?:\s+-[\w.-]+)*", value):
        raise ValueError("请输入 Python 程序路径或命令，如 py -3。")
    return value


def coerce_mode(value: object) -> Mode:
    if value in VALID_MODES:
        return cast(Mode, value)
    return "dry-run"


def default_settings(base_dir: Path | None = None) -> LauncherSettings:
    resolved_base = base_dir if base_dir is not None else app_base_dir()
    default_script = resolved_base / "file_helper.py"
    default_config = resolved_base / "config.default.yaml"
    bundled = resolved_base / "engine" / "OrganizerRuntime.exe"
    interpreter = "py" if getattr(sys, "frozen", False) else sys.executable
    if bundled.is_file():
        interpreter = str(bundled)
    return LauncherSettings(
        python_command=interpreter,
        script_path=str(default_script) if default_script.exists() else "",
        root_path="",
        config_path=str(default_config) if default_config.exists() else "",
        mode="dry-run",
        archive_enabled=False,
        open_result_folder=True,
        last_output_dir="",
        workers=4,
    )


def settings_to_dict(settings: LauncherSettings) -> dict[str, object]:
    return {
        "python_command": settings.python_command.strip(),
        "script_path": clean_path_value(settings.script_path),
        "root_path": clean_path_value(settings.root_path),
        "config_path": clean_path_value(settings.config_path),
        "mode": settings.mode,
        "archive_enabled": bool(settings.archive_enabled),
        "open_result_folder": bool(settings.open_result_folder),
        "last_output_dir": clean_path_value(settings.last_output_dir),
        "last_root_dir": clean_path_value(settings.root_path),
        "last_config_path": clean_path_value(settings.config_path),
        "last_python_path": settings.python_command.strip(),
        "workers": int(settings.workers),
    }


def settings_from_dict(data: dict[str, Any], defaults: LauncherSettings) -> LauncherSettings:
    merged = settings_to_dict(defaults)
    for key in merged:
        if key in data:
            merged[key] = data[key]
    if data.get("last_root_dir") and not data.get("root_path"):
        merged["root_path"] = data["last_root_dir"]
    if data.get("last_config_path") and not data.get("config_path"):
        merged["config_path"] = data["last_config_path"]
    if data.get("last_python_path") and not data.get("python_command"):
        merged["python_command"] = data["last_python_path"]

    python_command = str(merged["python_command"]).strip()
    if python_command.lower() in ("py", "py.exe") and not shutil.which(python_command):
        python_command = defaults.python_command
    return LauncherSettings(
        python_command=python_command,
        script_path=clean_path_value(str(merged["script_path"])),
        root_path=clean_path_value(str(merged["root_path"])),
        config_path=clean_path_value(str(merged["config_path"])),
        mode=coerce_mode(merged["mode"]),
        archive_enabled=bool(merged["archive_enabled"]),
        open_result_folder=bool(merged["open_result_folder"]),
        last_output_dir=clean_path_value(str(merged.get("last_output_dir", ""))),
        workers=int(merged.get("workers", 4) or 4),
    )


def load_settings(settings_path: Path, defaults: LauncherSettings) -> LauncherSettings:
    if not settings_path.exists():
        return defaults
    try:
        with settings_path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("launcher_settings.json 顶层必须是对象。")
        return settings_from_dict(loaded, defaults)
    except Exception:
        return defaults


def save_settings(settings_path: Path, settings: LauncherSettings) -> None:
    with settings_path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(settings_to_dict(settings), f, ensure_ascii=False, indent=2)
        f.write("\n")


def build_safety_status_text(mode: str, archive_enabled: bool) -> str:
    normalized = coerce_mode(mode)
    if normalized == "apply":
        text = "当前模式：Apply｜需要确认｜冲突跳过｜不会覆盖已有目标"
        if archive_enabled:
            text += "｜压缩：开启｜同名压缩包存在时跳过"
        return text
    if normalized == "undo-last":
        return "当前模式：Undo｜撤销：仅根据日志执行｜不会猜测路径｜不会覆盖已有路径"
    return "当前模式：Dry Run｜不会修改文件｜不会压缩｜不会删除原件"


def build_update_status_text(
    status: UpdateStatus,
    current_version: str,
    latest_version: str = "",
    notes: list[str] | None = None,
    error: str = "",
) -> str:
    if status == "downloaded":
        return "已下载并校验。源码目录保持不变。"
    if status == "verifying":
        return (
            f"正在校验更新文件...\n\n当前版本：{current_version}\n"
            f"目标版本：{latest_version}"
        )
    if status == "cancelled":
        return (
            f"更新已取消。\n\n当前版本：{current_version}\n"
            f"目标版本：{latest_version}"
        )
    if status == "preparing_install":
        return (
            f"正在准备安装更新...\n\n当前版本：{current_version}\n"
            f"目标版本：{latest_version}"
        )
    if status == "updater_started":
        return (
            f"更新程序已启动。\n\n当前版本：{current_version}\n"
            f"目标版本：{latest_version}"
        )
    if status == "checking":
        return f"正在检查更新…\n\n当前版本：{current_version}"
    if status == "latest":
        version = latest_version or current_version
        return f"已是最新版本。\n\n当前版本：{current_version}\n线上版本：{version}"
    if status == "available":
        note_text = "\n".join(f"• {note}" for note in (notes or [])) or "• 未提供更新说明"
        return (
            f"发现新版本。\n\n当前版本：{current_version}\n"
            f"最新版本：{latest_version}\n\n更新内容：\n{note_text}"
        )
    if status == "downloading":
        return (
            f"正在下载并校验更新…\n\n当前版本：{current_version}\n"
            f"目标版本：{latest_version}\n\n完成后软件将自动关闭、安装并重新启动。"
        )
    return (
        f"检查更新失败。\n\n当前版本：{current_version}\n"
        f"失败原因：{error or '未知错误'}\n\n可以点击“重新检查”再次尝试。"
    )


def format_byte_count(byte_count: int | float) -> str:
    value = max(0.0, float(byte_count))
    if value < 1024:
        return f"{int(value)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024
        displayed_value = float(f"{value:.1f}")
        if displayed_value < 1024 or unit == "TB":
            return f"{displayed_value:.1f} {unit}"
    raise AssertionError("unreachable")


def format_download_speed(bytes_per_second: int | float) -> str:
    return f"{format_byte_count(bytes_per_second)}/s"


def format_remaining_time(seconds: int | float | None) -> str:
    if seconds is None:
        return "计算中"
    rounded_seconds = max(0, math.ceil(seconds))
    if rounded_seconds < 60:
        return f"约 {rounded_seconds} 秒"
    return f"约 {math.ceil(rounded_seconds / 60)} 分钟"


def build_update_progress_text(progress: DownloadProgress) -> UpdateProgressText:
    downloaded = format_byte_count(progress.downloaded_bytes)
    speed = format_download_speed(progress.average_bytes_per_second)
    if progress.total_bytes is None or progress.total_bytes <= 0:
        return UpdateProgressText(
            downloaded=downloaded,
            speed=speed,
            remaining="计算中",
            percent="下载中",
            value=0,
            indeterminate=True,
        )
    remaining = format_remaining_time(progress.estimated_seconds_remaining)
    value = min(1.0, max(0.0, progress.downloaded_bytes / progress.total_bytes))
    return UpdateProgressText(
        downloaded=f"{downloaded} / {format_byte_count(progress.total_bytes)}",
        speed=speed,
        remaining=remaining,
        percent=f"{round(value * 100)}%",
        value=value,
        indeterminate=False,
    )


OPERATION_PHASE_LABELS = {
    "validate": "验证路径与配置",
    "scan": "扫描文件夹",
    "plan": "生成整理计划",
    "apply": "执行整理",
    "compress": "压缩最终文件夹",
    "report": "生成整理报告",
    "undo": "撤销上次整理",
    "complete": "任务完成",
}


def parse_operation_progress_line(line: str) -> OperationProgress | None:
    if not line.startswith(PROGRESS_LINE_PREFIX):
        return None
    payload_text = line[len(PROGRESS_LINE_PREFIX) :].strip()
    try:
        payload = json.loads(payload_text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    phase = payload.get("phase")
    if not isinstance(phase, str) or not phase.strip():
        return None

    def optional_nonnegative_int(name: str) -> int | None:
        value = payload.get(name)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(name)
        return value

    try:
        current = optional_nonnegative_int("current")
        total = optional_nonnegative_int("total")
    except ValueError:
        return None
    message = payload.get("message", "")
    status = payload.get("status", "running")
    if not isinstance(message, str) or not isinstance(status, str):
        return None
    return OperationProgress(
        phase=phase.strip(),
        current=current,
        total=total,
        message=message,
        status=status,
        report_path=payload.get("report_path") if isinstance(payload.get("report_path"), str) else None,
    )


def build_operation_progress_view(progress: OperationProgress) -> OperationProgressView:
    phase_label = OPERATION_PHASE_LABELS.get(progress.phase, progress.phase)
    has_total = progress.total is not None and progress.total > 0
    has_current = progress.current is not None
    if has_total and has_current:
        current = min(progress.current or 0, progress.total or 0)
        count_text = f"{current}/{progress.total}"
        value = current / (progress.total or 1)
        indeterminate = False
    elif progress.phase == "complete":
        count_text = "100%"
        value = 1.0
        indeterminate = False
    else:
        count_text = "进行中"
        value = 0.0
        indeterminate = True
    return OperationProgressView(
        phase_label=phase_label,
        count_text=count_text,
        message=progress.message,
        value=value,
        indeterminate=indeterminate,
    )


def can_cancel_update(status: UpdateStatus) -> bool:
    return status in {"downloading", "verifying"}


def can_close_update_window(status: UpdateStatus) -> bool:
    return status in {"checking", "available", "latest", "failed", "cancelled"}


def wheel_delta_to_units(delta: int) -> int:
    if delta == 0:
        return 0
    return int(-1 * (delta / 120))


def preview_expanded_width(default_width: int, measured_widths: list[int]) -> int:
    if not measured_widths:
        return default_width
    return min(
        PREVIEW_COLUMN_MAX_WIDTH,
        max(default_width, max(measured_widths) + PREVIEW_COLUMN_PADDING),
    )


def toggle_preview_column(expanded_columns: set[str], column: str) -> set[str]:
    updated = set(expanded_columns)
    if column in updated:
        updated.remove(column)
    else:
        updated.add(column)
    return updated


def default_window_geometry(screen_width: int, screen_height: int) -> str:
    width = min(1440, max(1120, screen_width - 80))
    height = min(900, max(600, screen_height - 80))
    if screen_width >= 1280 and width < 1440:
        width = 1280
    if screen_height >= 720 and height < 900:
        height = 720
    return f"{width}x{height}"


def ease_out_cubic(progress: float) -> float:
    """Return a clamped ease-out curve suitable for short UI transitions."""
    value = min(1.0, max(0.0, float(progress)))
    return 1.0 - ((1.0 - value) ** 3)


def responsive_layout_for_width(width: int) -> ResponsiveLayout:
    """Choose compact launcher dimensions without changing organizer behavior."""
    if width < 1340:
        return ResponsiveLayout(218, 12, 18, 720)
    if width < 1420:
        return ResponsiveLayout(238, 16, 24, 820)
    return ResponsiveLayout(252, 18, 28, 900)


def find_latest_report(root_path: str | Path, output_dir: str | Path | None = None) -> Path | None:
    candidates: list[Path] = []
    roots = [Path(root_path)]
    if output_dir:
        roots.append(Path(output_dir))
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        try:
            for pattern in ("整理报告*.xlsx", "*/整理报告*.xlsx"):
                candidates.extend(
                    path for path in root.glob(pattern)
                    if re.fullmatch(r"整理报告(?:-\d{3,})?\.xlsx", path.name) and path.is_file()
                )
        except OSError:
            continue
    return max(candidates, key=lambda p: (p.stat().st_mtime_ns, p.stem), default=None)


def undo_log_status(root_path: str | Path) -> tuple[bool, str]:
    root = Path(root_path)
    run_log = root / "organizer_run_log.json"
    if not run_log.exists():
        return False, f"未找到 organizer_run_log.json：{run_log}"
    try:
        with run_log.open("r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as exc:
        return False, f"organizer_run_log.json 无法读取：{exc}"
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, list) or not runs:
        return False, "organizer_run_log.json 中没有可检查的运行记录。"
    return True, f"已找到 organizer_run_log.json，共 {len(runs)} 条运行记录。"


def _history_object(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} 必须是对象。")
    return value


def _history_text(data: dict[str, Any], field: str) -> str:
    if field not in data or type(data[field]) is not str:
        raise ValueError(f"{field} 必须是字符串。")
    return data[field]


def _history_int(data: dict[str, Any], field: str) -> int:
    if field not in data or type(data[field]) is not int:
        raise ValueError(f"{field} 必须是整数。")
    return data[field]


def _history_bool(data: dict[str, Any], field: str) -> bool:
    if field not in data or type(data[field]) is not bool:
        raise ValueError(f"{field} 必须是布尔值。")
    return data[field]


def _history_status_text(status: str, mapping: dict[str, str]) -> str:
    return mapping.get(status, status or "未知")


def _validate_history_run_fields(run: dict[str, Any]) -> None:
    for field in ("run_id", "time", "root", "status"):
        _history_text(run, field)


def parse_history_source_item(value: object) -> HistorySourceItem:
    item = _history_object(value, "source_item")
    return HistorySourceItem(
        original_name=_history_text(item, "original_name"),
        source_type=_history_text(item, "source_type"),
        source_path=_history_text(item, "source_path"),
    )


def parse_history_result(value: object) -> HistoryResult:
    result = _history_object(value, "result")
    source_items = result.get("source_items")
    if not isinstance(source_items, list):
        raise ValueError("source_items 必须是列表。")
    matched_keywords = result.get("matched_keywords")
    if not isinstance(matched_keywords, list):
        raise ValueError("matched_keywords 必须是列表。")
    parsed_keywords = []
    for keyword in matched_keywords:
        if type(keyword) is not str:
            raise ValueError("matched_keywords 每项必须是字符串。")
        parsed_keywords.append(keyword)
    status = _history_text(result, "status")
    if status not in VALID_RESULT_STATUSES:
        raise ValueError(f"result.status 不受支持：{status}")
    return HistoryResult(
        result_id=_history_text(result, "result_id"),
        final_name=_history_text(result, "final_name"),
        target_path=_history_text(result, "target_path"),
        source_items=tuple(parse_history_source_item(item) for item in source_items),
        merged=_history_bool(result, "merged"),
        date=_history_text(result, "date"),
        category=_history_text(result, "category"),
        orders=_history_int(result, "orders"),
        quantity=_history_int(result, "quantity"),
        matched_keywords=tuple(parsed_keywords),
        status=status,
        status_text=_history_status_text(status, RESULT_STATUS_TEXT),
        error_reason=_history_text(result, "error_reason"),
    )


def parse_legacy_history_operations(run: dict[str, object]) -> tuple[LegacyHistoryOperation, ...]:
    raw_operations = run.get("operations", [])
    if not isinstance(raw_operations, list):
        return ()
    operations: list[LegacyHistoryOperation] = []
    for raw_operation in raw_operations:
        if not isinstance(raw_operation, dict):
            continue
        action = raw_operation.get("action")
        if type(action) is not str or not action:
            continue
        source_before = raw_operation.get("source_before")
        target_after = raw_operation.get("target_after")
        source_text = source_before if type(source_before) is str else ""
        target_text = target_after if type(target_after) is str else ""
        if not source_text and not target_text:
            continue
        operations.append(
            LegacyHistoryOperation(
                action=action,
                action_text=LEGACY_OPERATION_TEXT.get(action, f"旧版操作：{action}"),
                source_before=source_text,
                target_after=target_text,
            )
        )
    return tuple(operations)


def parse_history_run(value: object) -> HistoryRun:
    run = _history_object(value, "run")
    _validate_history_run_fields(run)
    status = _history_text(run, "status")
    if status not in VALID_RUN_STATUSES:
        raise ValueError(f"run.status 不受支持：{status}")
    snapshot = run.get("history_snapshot")
    has_complete_details = False
    results: tuple[HistoryResult, ...] = ()
    schema_version = snapshot.get("schema_version") if isinstance(snapshot, dict) else None
    if type(schema_version) is int and schema_version == 1:
        raw_results = snapshot.get("results")
        if not isinstance(raw_results, list):
            raise ValueError("history_snapshot.results 必须是列表。")
        results = tuple(parse_history_result(result) for result in raw_results)
        has_complete_details = True
    legacy_operations = () if has_complete_details else parse_legacy_history_operations(run)
    return HistoryRun(
        run_id=_history_text(run, "run_id"),
        time=_history_text(run, "time"),
        root=_history_text(run, "root"),
        status=status,
        status_text=_history_status_text(status, RUN_STATUS_TEXT),
        has_complete_details=has_complete_details,
        results=results,
        legacy_operations=legacy_operations,
    )


def load_apply_history(root_path: str | Path) -> ApplyHistoryState:
    run_log_path = Path(root_path).expanduser().resolve() / "organizer_run_log.json"
    if not run_log_path.exists():
        return ApplyHistoryState(runs=())
    try:
        with run_log_path.open("r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("organizer_run_log.json 顶层必须是对象。")
        raw_runs = data.get("runs")
        if not isinstance(raw_runs, list):
            raise ValueError("organizer_run_log.json 中 runs 必须是列表。")
        parsed_runs = []
        for raw_run in reversed(raw_runs):
            run = _history_object(raw_run, "run")
            _validate_history_run_fields(run)
            mode = run.get("mode", "apply")
            if type(mode) is not str:
                raise ValueError("mode 必须是字符串。")
            if mode not in VALID_HISTORY_MODES:
                raise ValueError(f"mode 不受支持：{mode}")
            if mode == "apply":
                parsed_runs.append(parse_history_run(run))
        runs = tuple(parsed_runs)
        return ApplyHistoryState(runs=runs)
    except Exception as exc:
        return ApplyHistoryState(
            runs=(),
            error=f"organizer_run_log.json 无法读取：{run_log_path}：{exc}",
        )


def read_version(base_dir: str | Path | None = None) -> str:
    root = Path(base_dir) if base_dir is not None else app_base_dir()
    version_path = root / "VERSION.txt"
    if not version_path.exists():
        return ""
    for line in version_path.read_text(encoding="utf-8").splitlines():
        value = line.strip()
        if value:
            return value[1:] if value.lower().startswith("v") else value
    return ""


def start_engine(command: str, base_dir: Path) -> subprocess.Popen[str]:
    """Use exactly the same PowerShell, cwd and encoding for both sides of a preview."""
    powershell_command = (
        "$ErrorActionPreference='Stop'; "
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
        "$OutputEncoding = [Console]::OutputEncoding; "
        f"{command}; exit $LASTEXITCODE"
    )
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYINSTALLER_RESET_ENVIRONMENT": "1",
        "FILE_ORGANIZER_PROGRESS": "jsonl",
    }
    return subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-Command", powershell_command],
        cwd=base_dir, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )


def run_preview(
    settings: LauncherSettings, progress_callback: Callable[[OperationProgress], None] | None = None
) -> PreviewPlan:
    """Read the selected engine's plan. Never execute an unverified apply as a preview."""
    undo = settings.mode == "undo-last"
    settings = replace(settings, mode="undo-last" if undo else "dry-run",
                       archive_enabled=False, open_result_folder=False)
    command = build_command(settings, preview_only=True)
    tail: deque[str] = deque(maxlen=4)
    payload = None
    with start_engine(command, app_base_dir()) as process:
        assert process.stdout is not None
        for line in process.stdout:
            if line.startswith(PREVIEW_LINE_PREFIX):
                payload = json.loads(line[len(PREVIEW_LINE_PREFIX):])
            elif (event := parse_operation_progress_line(line)) is not None:
                if progress_callback:
                    progress_callback(event)
            elif line.strip():
                tail.append(line.strip())
        code = process.wait()
    if code != 0 or not isinstance(payload, dict):
        detail = " ".join(tail)[-480:]
        raise ValueError(f"无法取得预览，请检查 Python、脚本版本和配置。{detail}")
    if undo and not payload:
        raise ValueError("没有可撤销的整理记录。")
    root = Path(clean_path_value(settings.root_path)).expanduser().resolve()
    if Path(payload.get("root", "")) != root or not re.fullmatch(r"[0-9a-f]{64}", payload.get("token", "")):
        raise ValueError("预览返回的目录或校验信息不匹配。")
    if undo:
        return PreviewPlan(root, payload["token"], run_id=payload["run_id"], time=payload["time"],
                           moves=payload["moves"], directories=payload["directories"])
    report = Path(payload["report"]) if payload.get("report") else None
    return PreviewPlan(root, payload["token"], tuple(PreviewRow(**row) for row in payload["rows"]), report)


def build_preview_rows(
    root_path: str | Path,
    config_path: str | Path | None = None,
    progress_callback: Callable[[dict[str, object]], None] | None = None,
) -> list[PreviewRow]:
    settings = replace(default_settings(), root_path=str(root_path), config_path=str(config_path or ""))
    callback = (lambda event: progress_callback(vars(event))) if progress_callback else None
    return list(run_preview(settings, callback).rows)


def validate_paths(settings: LauncherSettings) -> tuple[ValidationResult | None, str | None]:
    if not settings.python_command.strip():
        return None, "Python 命令不能为空。"

    script_value = clean_path_value(settings.script_path)
    if not script_value:
        return None, "file_helper.py 路径不能为空。"
    script_path = Path(script_value).expanduser().resolve()
    if not script_path.exists() or not script_path.is_file():
        return None, f"file_helper.py 不存在：\n{script_path}"

    root_value = clean_path_value(settings.root_path)
    if not root_value:
        return None, "要处理的文件夹路径不能为空。"
    root_path = Path(root_value).expanduser().resolve()
    if not root_path.exists() or not root_path.is_dir():
        return None, f"要处理的文件夹不存在：\n{root_path}"

    if settings.mode == "undo-last":
        return ValidationResult(script_path=script_path, root_path=root_path, config_path=None), None

    config_value = clean_path_value(settings.config_path)
    config_path = Path(config_value).expanduser().resolve() if config_value else None
    if config_path is not None and (not config_path.exists() or not config_path.is_file()):
        return None, f"config.yaml 不存在：\n{config_path}"

    return ValidationResult(script_path=script_path, root_path=root_path, config_path=config_path), None


def build_command(
    settings: LauncherSettings, include_yes: bool = False, *,
    preview_only: bool = False, expected_plan: str | None = None,
) -> str:
    mode = coerce_mode(settings.mode)
    normalized = LauncherSettings(
        python_command=settings.python_command,
        script_path=settings.script_path,
        root_path=settings.root_path,
        config_path=settings.config_path,
        mode=mode,
        archive_enabled=settings.archive_enabled,
        open_result_folder=settings.open_result_folder,
        last_output_dir=settings.last_output_dir,
        workers=settings.workers,
    )
    validated, error = validate_paths(normalized)
    if validated is None:
        raise ValueError(error or "启动器设置无效。")

    parts = [
        format_python_command(normalized.python_command),
        ps_quote(validated.script_path),
        "--root",
        ps_quote(validated.root_path),
    ]

    if preview_only and (include_yes or mode == "apply"):
        raise ValueError("预览不能包含确认或真实整理参数。")
    if mode == "apply":
        if validated.config_path is not None:
            parts.extend(["--config", ps_quote(validated.config_path)])
        parts.append("--apply")
        if normalized.archive_enabled:
            parts.append("--archive")
    elif mode == "undo-last":
        parts.append("--preview-undo" if preview_only else "--undo-last")
    else:
        if validated.config_path is not None:
            parts.extend(["--config", ps_quote(validated.config_path)])
        parts.append("--dry-run")
        if preview_only:
            parts.append("--preview-json")

    if include_yes and mode in {"apply", "undo-last"}:
        parts.append("--yes")

    if expected_plan is not None:
        if not include_yes or mode not in {"apply", "undo-last"} or not re.fullmatch(r"[0-9a-f]{64}", expected_plan):
            raise ValueError("整理计划校验信息无效，请重新预览。")
        parts.extend(["--expect-plan", expected_plan])

    command = " ".join(parts)
    if normalized.open_result_folder and not preview_only:
        command += f"; if ($LASTEXITCODE -eq 0) {{ Start-Process -FilePath {ps_quote(validated.root_path)} }}"
    return command

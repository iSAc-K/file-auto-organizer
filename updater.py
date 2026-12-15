from __future__ import annotations

import argparse
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

import customtkinter as ctk

from config_manager import (
    CONFIG_LOCK, FACTORY_RULES, config_revision, exclusive_file_lock,
    load_user_config, merge_user_config, parse_rule_document,
)


COLOR_CANVAS = "#F2F0E9"
COLOR_SURFACE_ALT = "#E9E6DD"
COLOR_INK = "#202822"
COLOR_MUTED = "#6B746D"
COLOR_ACCENT = "#B96848"
COLOR_ACCENT_SOFT = "#F0DDD3"
COLOR_SUCCESS = "#3F6952"
COLOR_SUCCESS_SOFT = "#DFEAE2"
COLOR_DANGER = "#984D42"
COLOR_DANGER_SOFT = "#F1DFDB"
ANIMATION_FRAME_MS = 16


RULE_BACKUPS = ".organizer-rule-backups"
DEFAULT_RULES = "config.default.yaml"
DEFAULT_HASH = "config.default.sha256"
PRESERVED_NAMES = {
    CONFIG_LOCK,
    RULE_BACKUPS,
    "config.yaml",
    "config.yml",
    "user_config.yml",
    "user_config.yaml",
    "launcher_settings.json",
    "rename_log.csv",
    "organizer_run_log.json",
    "launcher_run_output.log",
}

InstallPhase = Literal["waiting", "backing_up", "installing", "rolling_back", "complete"]


@dataclass(frozen=True)
class InstallProgress:
    phase: InstallPhase
    completed_files: int
    total_files: int
    current_file: str = ""


class UpdateInstallError(Exception):
    def __init__(
        self,
        install_error: Exception,
        backup_dir: Path,
        rollback_error: Exception | None = None,
    ) -> None:
        super().__init__(str(install_error))
        self.install_error = install_error
        self.backup_dir = backup_dir
        self.rollback_error = rollback_error


def _safe_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    members = archive.infolist()
    for member in members:
        path = Path(member.filename.replace("\\", "/"))
        if path.anchor or ".." in path.parts or any(part.endswith((" ", ".")) for part in path.parts):
            raise ValueError(f"更新包包含不安全路径：{member.filename}")
    return members


def _backup_rules(install_dir: Path) -> None:
    rules = [
        path for path in install_dir.iterdir()
        if path.is_file() and (path.suffix.lower() in (".yaml", ".yml") or path.name == "launcher_settings.json")
    ]
    if not rules:
        return
    parent = install_dir / RULE_BACKUPS
    parent.mkdir(exist_ok=True)
    snapshot = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=parent))
    for path in rules:
        shutil.copy2(path, snapshot / path.name)


def _can_replace_defaults(install_dir: Path, incoming: Path) -> bool:
    current = install_dir / DEFAULT_RULES
    if current.exists():
        old_hash = hashlib.sha256(current.read_bytes()).hexdigest()
        if old_hash == hashlib.sha256(incoming.read_bytes()).hexdigest():
            return False
        # A missing baseline may mean a legacy installation with hand-edited rules.
        baseline = install_dir / DEFAULT_HASH
        if baseline.is_file():
            if baseline.read_bytes().strip() != old_hash.encode("ascii"):
                return False
        else:
            # Old installers only copy the factory template, never active YAML files.
            previous_template = install_dir / FACTORY_RULES
            if not previous_template.is_file() or previous_template.read_bytes() != current.read_bytes():
                return False
    official = parse_rule_document(incoming.read_text(encoding="utf-8-sig"))
    user = load_user_config(install_dir / "user_config.yaml")
    candidate = merge_user_config(official, user)
    if current.is_file():
        previous = merge_user_config(parse_rule_document(current.read_text(encoding="utf-8-sig")), user)
        for name, rule in user["categories"].items():
            if not rule.get("enabled", True):
                continue
            old = previous["categories"].get(name, {})
            new = candidate["categories"].get(name, {})
            if old and (not new or old["merge_enabled"] != new["merge_enabled"]):
                raise ValueError(f"新规则会改变用户品类 {name} 的合并设置，已停止更新。")
            if old and name not in official.get("categories", {}) and not rule.get("custom", False):
                raise ValueError(f"新版缺少已自定义的官方品类 {name}，已停止更新。")
    return True


def _update_sources(source_root: Path, install_dir: Path) -> list[Path]:
    settings = install_dir / "launcher_settings.json"
    selected = None
    if settings.is_file():
        try:
            data = json.loads(settings.read_text(encoding="utf-8-sig"))
            value = data.get("config_path") or data.get("last_config_path")
            if isinstance(value, str) and value:
                selected = (install_dir / value).resolve()
        except (ValueError, OSError, AttributeError):
            pass  # Preserve unreadable settings and all existing custom rule files.
    incoming = source_root / DEFAULT_RULES
    factory = source_root / FACTORY_RULES
    if not incoming.exists() and factory.is_file():
        incoming.write_bytes(factory.read_bytes())
    # Generate the baseline ourselves. Never trust a digest supplied by a package.
    refresh_hash = False
    if incoming.is_file():
        current = install_dir / DEFAULT_RULES
        refresh_hash = current.is_file() and current.read_bytes() == incoming.read_bytes()
        if not refresh_hash:
            refresh_hash = _can_replace_defaults(install_dir, incoming)
        if refresh_hash:
            (source_root / DEFAULT_HASH).write_text(
                hashlib.sha256(incoming.read_bytes()).hexdigest() + "\n", encoding="ascii",
            )
    sources = []
    for source in sorted(source_root.rglob("*")):
        relative = source.relative_to(source_root)
        if not source.is_file() or relative.parts[0].casefold() in PRESERVED_NAMES:
            continue
        target = install_dir / relative
        if target.resolve() != target.absolute():
            raise ValueError(f"拒绝更新重定向路径：{relative}")
        if relative == Path(DEFAULT_HASH):
            if not refresh_hash:
                continue
        elif relative == Path(DEFAULT_RULES):
            if not refresh_hash or (target.is_file() and target.read_bytes() == source.read_bytes()):
                continue
        elif target.exists() and (
            target.resolve() == selected or
            (relative != FACTORY_RULES and target.suffix.casefold() in {".yaml", ".yml"})
        ):
            continue
        sources.append(source)
    return sources


def apply_update_package(
    package: Path,
    install_dir: Path,
    progress_callback: Callable[[InstallProgress], None] | None = None,
) -> None:
    install_dir = install_dir.resolve()
    if (install_dir / ".git").exists() or (install_dir / "launcher_gui.py").is_file():
        raise ValueError("不能在源码目录内安装发布包，请将新版解压到独立目录。")
    install_dir.mkdir(parents=True, exist_ok=True)
    with exclusive_file_lock(install_dir / CONFIG_LOCK):
        _install_package(package, install_dir, progress_callback)


def _install_package(
    package: Path,
    install_dir: Path,
    progress_callback: Callable[[InstallProgress], None] | None = None,
) -> None:
    install_dir.mkdir(parents=True, exist_ok=True)
    backup_dir = Path(tempfile.mkdtemp(prefix="file-organizer-backup-"))
    extract_dir = Path(tempfile.mkdtemp(prefix="file-organizer-extract-"))
    replaced: list[Path] = []
    cleanup_backup = False

    def report(phase: InstallPhase, done: int, total: int, current: Path | None = None) -> None:
        if progress_callback is not None:
            progress_callback(
                InstallProgress(
                    phase=phase,
                    completed_files=done,
                    total_files=total,
                    current_file=str(current or ""),
                )
            )

    try:
        with zipfile.ZipFile(package) as archive:
            members = _safe_members(archive)
            archive.extractall(extract_dir, members)
        children = list(extract_dir.iterdir())
        source_root = children[0] if len(children) == 1 and children[0].is_dir() else extract_dir
        original_rules = config_revision(install_dir)
        sources = _update_sources(source_root, install_dir)
        _backup_rules(install_dir)
        total = len(sources)
        for index, source in enumerate(sources, start=1):
            relative = source.relative_to(source_root)
            target = install_dir / relative
            if target.exists():
                backup = backup_dir / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
            report("backing_up", index, total, relative)
        for index, source in enumerate(sources, start=1):
            relative = source.relative_to(source_root)
            target = install_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if relative == Path(DEFAULT_RULES) and config_revision(install_dir) != original_rules:
                raise ValueError("安装期间规则已被修改，已停止替换并保留本地规则。")
            replaced.append(relative)
            shutil.copy2(source, target)
            report("installing", index, total, relative)
        report("complete", total, total)
        cleanup_backup = True
    except Exception as install_error:
        if isinstance(install_error, ValueError) and not replaced:
            cleanup_backup = True
            raise
        errors = []
        rollback_total = len(replaced)
        for index, relative in enumerate(reversed(replaced), start=1):
            try:
                report("rolling_back", index - 1, rollback_total, relative)
            except Exception:
                pass  # UI feedback cannot prevent restoring files.
            try:
                target = install_dir / relative
                backup = backup_dir / relative
                if backup.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(backup, target)
                elif target.exists():
                    target.unlink()
            except Exception as error:
                errors.append(f"{relative}：{error}")
            try:
                report("rolling_back", index, rollback_total, relative)
            except Exception:
                pass
        cleanup_backup = not errors
        rollback_error = OSError("、".join(errors)) if errors else None
        raise UpdateInstallError(install_error, backup_dir, rollback_error) from install_error
    finally:
        shutil.rmtree(extract_dir, ignore_errors=True)
        if cleanup_backup:
            shutil.rmtree(backup_dir, ignore_errors=True)


def wait_for_process(pid: int, timeout: float = 30.0) -> None:
    if pid <= 0 or timeout < 0:
        raise ValueError("主进程编号或超时时间无效。")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: the process is already gone.
                return
            raise ctypes.WinError(error)
        try:
            result = kernel.WaitForSingleObject(handle, int(timeout * 1000))
            if result == 0:  # WAIT_OBJECT_0
                return
            if result != 258:  # WAIT_TIMEOUT
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)
    else:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.1)
    raise TimeoutError("等待主程序退出超时。")


class UpdaterWindow:
    POLL_MS = 100

    def __init__(
        self,
        root: ctk.CTk,
        package: Path,
        install_dir: Path,
        parent_pid: int,
        restart: Path,
    ) -> None:
        self.root = root
        self.package = package
        self.install_dir = install_dir
        self.parent_pid = parent_pid
        self.restart = restart
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self.active = True
        self.progress_animation_id: str | None = None
        self.stage_labels: list[ctk.CTkLabel] = []
        ctk.set_appearance_mode("light")
        self.root.title("正在更新 Windows 文件整理助手")
        self.root.geometry("540x390")
        self.root.resizable(False, False)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._build_ui()
        self.root.after(self.POLL_MS, self._poll_events)
        threading.Thread(target=self._worker, daemon=True).start()

    def _build_ui(self) -> None:
        container = ctk.CTkFrame(self.root, fg_color=COLOR_CANVAS, corner_radius=0)
        container.pack(fill="both", expand=True)
        self.stage_label = ctk.CTkLabel(
            container,
            text="正在等待主程序关闭",
            text_color=COLOR_INK,
            font=ctk.CTkFont(size=22, weight="bold"),
        )
        self.stage_label.pack(pady=(30, 10))
        self.description_label = ctk.CTkLabel(
            container,
            text="请勿关闭此窗口或电脑。",
            text_color=COLOR_MUTED,
            font=ctk.CTkFont(size=14),
        )
        self.description_label.pack(pady=(0, 16))
        stages = ctk.CTkFrame(container, fg_color="transparent")
        stages.pack(fill="x", padx=28, pady=(0, 18))
        for column in range(4):
            stages.grid_columnconfigure(column, weight=1)
        for column, title in enumerate(("等待关闭", "备份", "安装", "完成")):
            label = ctk.CTkLabel(
                stages,
                text=f"○  {title}",
                height=28,
                corner_radius=8,
                fg_color=COLOR_SURFACE_ALT,
                text_color=COLOR_MUTED,
                font=ctk.CTkFont(size=12, weight="bold"),
            )
            label.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 4, 0))
            self.stage_labels.append(label)
        self.progress_bar = ctk.CTkProgressBar(
            container,
            width=380,
            height=14,
            progress_color=COLOR_ACCENT,
            fg_color=COLOR_SURFACE_ALT,
        )
        self.progress_bar.pack()
        self.progress_bar.set(0)
        self.counter_label = ctk.CTkLabel(
            container,
            text="准备中",
            text_color=COLOR_MUTED,
            font=ctk.CTkFont(size=13),
        )
        self.counter_label.pack(pady=(12, 18))
        self.close_button = ctk.CTkButton(
            container,
            text="关闭",
            width=120,
            state="disabled",
            command=self.root.destroy,
        )
        self.close_button.pack()
        self.close_button.configure(
            fg_color=COLOR_SURFACE_ALT,
            hover_color=COLOR_SURFACE_ALT,
            text_color_disabled=COLOR_MUTED,
        )

    def _worker(self) -> None:
        try:
            self.events.put(("progress", InstallProgress("waiting", 0, 0)))
            wait_for_process(self.parent_pid)
            apply_update_package(
                self.package,
                self.install_dir,
                progress_callback=lambda event: self.events.put(("progress", event)),
            )
            self.events.put(("success", None))
        except UpdateInstallError as error:
            self.events.put(("install_error", error))
        except Exception as error:
            self.events.put(("error", error))

    def _poll_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "progress":
                    self._render_progress(payload)
                elif kind == "success":
                    self._render_success()
                elif kind == "install_error":
                    self._render_install_error(payload)
                elif kind == "error":
                    self._render_error(str(payload))
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            self.root.after(self.POLL_MS, self._poll_events)

    def _render_progress(self, payload: object) -> None:
        if not isinstance(payload, InstallProgress):
            return
        titles = {
            "waiting": "正在等待主程序关闭",
            "backing_up": "正在备份当前版本",
            "installing": "正在安装新版本",
            "rolling_back": "安装失败，正在恢复原版本",
            "complete": "更新安装完成",
        }
        self.stage_label.configure(text=titles[payload.phase])
        value = payload.completed_files / payload.total_files if payload.total_files > 0 else 0
        self._animate_progress(min(1.0, max(0.0, value)))
        self._render_stage_state(payload.phase)
        if payload.total_files > 0:
            self.counter_label.configure(
                text=f"{payload.completed_files} / {payload.total_files}  {payload.current_file}"
            )
        else:
            self.counter_label.configure(text="准备中")

    def _render_stage_state(self, phase: InstallPhase) -> None:
        titles = ("等待关闭", "备份", "安装", "完成")
        current = {
            "waiting": 0,
            "backing_up": 1,
            "installing": 2,
            "rolling_back": 2,
            "complete": 3,
        }[phase]
        for index, label in enumerate(self.stage_labels):
            if index < current:
                prefix, foreground, background = "✓", COLOR_SUCCESS, COLOR_SUCCESS_SOFT
            elif index == current:
                prefix = "!" if phase == "rolling_back" else "●"
                foreground = COLOR_DANGER if phase == "rolling_back" else COLOR_ACCENT
                background = COLOR_DANGER_SOFT if phase == "rolling_back" else COLOR_ACCENT_SOFT
            else:
                prefix, foreground, background = "○", COLOR_MUTED, COLOR_SURFACE_ALT
            label.configure(
                text=f"{prefix}  {titles[index]}",
                text_color=foreground,
                fg_color=background,
            )

    def _animate_progress(self, target: float) -> None:
        if self.progress_animation_id is not None:
            self.root.after_cancel(self.progress_animation_id)
            self.progress_animation_id = None
        try:
            start = float(self.progress_bar.get())
        except (AttributeError, TypeError, ValueError):
            start = 0.0
        steps = 9

        def tick(step: int = 0) -> None:
            progress = min(1.0, max(0.0, step / steps))
            eased = 1.0 - ((1.0 - progress) ** 3)
            self.progress_bar.set(start + ((target - start) * eased))
            if step < steps and self.root.winfo_exists():
                self.progress_animation_id = self.root.after(
                    ANIMATION_FRAME_MS,
                    lambda: tick(step + 1),
                )
            else:
                self.progress_animation_id = None

        tick()

    def _render_success(self) -> None:
        self.active = False
        self.stage_label.configure(text="更新完成，即将重新启动")
        self.description_label.configure(text="新版本已经安装完成。")
        self._animate_progress(1)
        self._render_stage_state("complete")
        self.counter_label.configure(text="100%")
        self.root.after(1000, self._restart_and_close)

    def _restart_and_close(self) -> None:
        try:
            subprocess.Popen([str(self.restart)], cwd=self.install_dir,
                             env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
        except Exception as error:
            self._render_error(f"更新已完成，但重新启动失败：{error}")
            return
        self.root.destroy()

    def _render_install_error(self, payload: object) -> None:
        if not isinstance(payload, UpdateInstallError):
            self._render_error(str(payload))
            return
        if payload.rollback_error is None:
            message = f"安装失败，已恢复原版本。\n{payload.install_error}"
        else:
            message = (
                "安装和自动恢复均失败。\n"
                f"安装错误：{payload.install_error}\n"
                f"恢复错误：{payload.rollback_error}\n"
                f"备份目录：{payload.backup_dir}"
            )
        self._render_error(message)

    def _render_error(self, message: str) -> None:
        self.active = False
        self.stage_label.configure(text="更新失败")
        self.description_label.configure(text=message, wraplength=410)
        self.counter_label.configure(text="")
        self.close_button.configure(
            state="normal",
            fg_color=COLOR_DANGER_SOFT,
            hover_color="#E8CBC5",
            text_color=COLOR_DANGER,
        )

    def _on_close(self) -> None:
        if not self.active:
            self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Windows 文件整理助手更新器")
    parser.add_argument("--package", required=True)
    parser.add_argument("--install-dir", required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--restart", required=True)
    args = parser.parse_args(argv)
    root = ctk.CTk()
    UpdaterWindow(
        root=root,
        package=Path(args.package),
        install_dir=Path(args.install_dir),
        parent_pid=args.parent_pid,
        restart=Path(args.restart),
    )
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())

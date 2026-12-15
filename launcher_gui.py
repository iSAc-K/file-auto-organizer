from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox
from tkinter import ttk
from typing import Callable

import customtkinter as ctk

from config_manager import (
    config_revision,
    editable_categories,
    initialize_default_rules,
    load_user_config,
    merge_user_config,
    parse_batch_keywords,
    save_user_config,
)
from file_helper import ConfigError, load_raw_config, validate_config
from update_manager import (
    DownloadProgress,
    UpdateCancelled,
    download_update,
    fetch_update_info_with_retry,
    is_newer_version,
)
from launcher_core import (
    EMPTY_HISTORY_TEXT,
    LEGACY_HISTORY_PARTIAL_TEXT,
    LEGACY_HISTORY_TEXT,
    OperationProgress,
    PREVIEW_COLUMN_WIDTHS,
    SETTINGS_NAME,
    ApplyHistoryState,
    HistoryResult,
    HistoryRun,
    HistorySourceItem,
    LegacyHistoryOperation,
    LauncherSettings,
    OperationGate,
    app_base_dir,
    build_command,
    build_operation_progress_view,
    PreviewPlan,
    run_preview,
    start_engine,
    build_safety_status_text,
    build_update_progress_text,
    build_update_status_text,
    can_close_update_window,
    clean_path_value,
    default_window_geometry,
    default_settings,
    ease_out_cubic,
    find_latest_report,
    load_apply_history,
    load_settings as core_load_settings,
    preview_expanded_width,
    parse_operation_progress_line,
    read_version,
    responsive_layout_for_width,
    save_settings as core_save_settings,
    toggle_preview_column,
    validate_paths,
    wheel_delta_to_units,
)


VERSION_FALLBACK = "2.6.1"
APP_TITLE = f"Windows 文件整理助手 v{VERSION_FALLBACK}"
LAUNCHER_OUTPUT_LOG = "launcher_run_output.log"
UPDATE_CHECK_LOG = "update_check.log"

# Editorial utility palette: warm paper surfaces, deep olive navigation, and
# one restrained terracotta accent.  Keeping these values centralized makes
# every launcher page feel like one product instead of separate Tk screens.
COLOR_CANVAS = "#F2F0E9"
COLOR_SURFACE = "#FCFBF7"
COLOR_SURFACE_ALT = "#E9E6DD"
COLOR_SURFACE_MUTED = "#F6F4EE"
COLOR_INK = "#202822"
COLOR_INK_SOFT = "#465149"
COLOR_MUTED = "#6B746D"
COLOR_MUTED_LIGHT = "#9BA49D"
COLOR_NAV = "#18221D"
COLOR_NAV_ITEM = "#233029"
COLOR_NAV_HOVER = "#2D3C33"
COLOR_NAV_TEXT = "#E8ECE8"
COLOR_OUTLINE = "#D8D4CA"
COLOR_OUTLINE_STRONG = "#C8C2B6"
COLOR_ACCENT = "#B96848"
COLOR_ACCENT_HOVER = "#9E5338"
COLOR_ACCENT_SOFT = "#F0DDD3"
COLOR_SUCCESS = "#3F6952"
COLOR_SUCCESS_SOFT = "#DFEAE2"
COLOR_DANGER = "#984D42"
COLOR_DANGER_SOFT = "#F1DFDB"
COLOR_CODE = "#141D18"

ANIMATION_FRAME_MS = 16
ACCORDION_ANIMATION_MS = 190
LAYOUT_ANIMATION_MS = 180
PREVIEW_BATCH_SIZE = 28
PREVIEW_BATCH_DELAY_MS = 18
TOAST_VISIBLE_MS = 3400
SPINNER_FRAME_MS = 70

MODE_LABELS = {
    "dry-run": "预览模式",
    "apply": "执行整理",
    "undo-last": "撤销上次",
}
UPDATING = {"downloading", "verifying", "preparing_install", "updater_started"}


def display_version(base_dir: Path) -> str:
    return read_version(base_dir) or VERSION_FALLBACK


class LauncherGui:
    def __init__(self, root: ctk.CTk, *, check_updates: bool = True) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.minsize(1280, 720)
        self.root.geometry(default_window_geometry(self.root.winfo_screenwidth(), self.root.winfo_screenheight()))
        ctk.set_appearance_mode("light")
        ctk.set_default_color_theme("green")

        available_fonts = set(tkfont.families(self.root))
        self.display_font_family = "Outfit" if "Outfit" in available_fonts else "Microsoft YaHei UI"
        self.body_font_family = "Microsoft YaHei UI"
        self.mono_font_family = "Cascadia Mono" if "Cascadia Mono" in available_fonts else "Consolas"

        self.base_dir = app_base_dir()
        self.settings_path = self.base_dir / SETTINGS_NAME
        self.defaults = default_settings(self.base_dir)
        self.version = display_version(self.base_dir)
        settings = self.load_settings()
        self._initializing = True

        self.python_command = ctk.StringVar(value=settings.python_command)
        self.script_path = ctk.StringVar(value=settings.script_path)
        self.root_path = ctk.StringVar(value=settings.root_path)
        self.config_path = ctk.StringVar(value=settings.config_path)
        initial_mode = "dry-run"
        self.run_mode = ctk.StringVar(value=initial_mode)
        self.workspace_mode = ctk.StringVar(value="整理" if initial_mode == "apply" else "预览")
        self.use_archive = ctk.BooleanVar(value=bool(settings.archive_enabled))
        self.open_result_folder = ctk.BooleanVar(value=bool(settings.open_result_folder))
        self.preview_acknowledged = ctk.BooleanVar(value=False)
        self.undo_acknowledged = ctk.BooleanVar(value=False)
        self.preview_plan: PreviewPlan | None = None
        self.preview_generation = 0
        self.last_report_path: Path | None = None
        self.report_attempted = False

        self.mode_buttons: dict[str, ctk.CTkButton] = {}
        self.task_nav_button: ctk.CTkButton | None = None
        self.path_status_labels: dict[str, ctk.CTkLabel] = {}
        self.archive_check: ctk.CTkCheckBox | None = None
        self.preview_table: ttk.Treeview | None = None
        self.preview_expanded_columns: set[str] = set()
        self.main_canvas: tk.Canvas | None = None
        self.scroll_container: tk.Frame | None = None
        self.scroll_window_id: int | None = None
        self.main_scroll_active = False
        self.active_page = "tasks"
        self.history_state = ApplyHistoryState(runs=())
        self.history_runs_by_item: dict[str, HistoryRun] = {}
        self.config_dirty = False
        self.loaded_revision: tuple[str, str] | None = None
        self.loaded_user_config: dict[str, object] = {}
        self.config_entries: dict[str, dict[str, object]] = {}
        self.config_order: list[str] = []
        self.selected_config_category = ""
        self.config_keyword_widgets: list[ctk.CTkFrame] = []
        self.operation_gate = OperationGate()
        self.operation_controls: list[ctk.CTkBaseClass] = []
        self.operation_progress_bar: ctk.CTkProgressBar | None = None
        self.operation_phase_label: ctk.CTkLabel | None = None
        self.operation_count_label: ctk.CTkLabel | None = None
        self.operation_message_label: ctk.CTkLabel | None = None
        self.operation_output: ctk.CTkTextbox | None = None
        self.feedback_label: ctk.CTkLabel | None = None
        self.primary_action_button: ctk.CTkButton | None = None
        self.mode_selector: ctk.CTkSegmentedButton | None = None
        self.preview_ack_check: ctk.CTkCheckBox | None = None
        self.accordion_contents: dict[str, ctk.CTkFrame] = {}
        self.accordion_buttons: dict[str, ctk.CTkButton] = {}
        self.accordion_open_title: str | None = None
        self.accordion_after_ids: dict[str, str] = {}
        self.preview_batch_after_id: str | None = None
        self.preview_pending_rows: list[object] = []
        self.preview_render_index = 0
        self.operation_spinner: tk.Canvas | None = None
        self.operation_spinner_arc: int | None = None
        self.operation_spinner_after_id: str | None = None
        self.operation_spinner_angle = 0
        self.toast_frame: ctk.CTkFrame | None = None
        self.toast_icon_label: ctk.CTkLabel | None = None
        self.toast_message_label: ctk.CTkLabel | None = None
        self.toast_after_id: str | None = None
        self.toast_animation_after_id: str | None = None
        self.button_motion_bound: set[ctk.CTkButton] = set()
        self.button_disabled_styles: dict[ctk.CTkButton, tuple[object, object, object]] = {}
        self.button_pressed_colors: dict[ctk.CTkButton, object] = {}
        self.resize_after_id: str | None = None
        self.layout_animation_after_id: str | None = None
        self.current_sidebar_width = 252
        self.current_outer_padding = 18
        self.current_page_padding = 28
        self.pending_navigation: Callable[[], None] | None = None
        self.config_guard_frame: ctk.CTkFrame | None = None
        self.config_new_category_frame: ctk.CTkFrame | None = None
        self.config_new_category_entry: ctk.CTkEntry | None = None
        self.update_window: ctk.CTkFrame | None = None
        self.update_status_label: ctk.CTkLabel | None = None
        self.update_action_button: ctk.CTkButton | None = None
        self.update_progress_bar: ctk.CTkProgressBar | None = None
        self.update_percent_label: ctk.CTkLabel | None = None
        self.update_downloaded_label: ctk.CTkLabel | None = None
        self.update_speed_label: ctk.CTkLabel | None = None
        self.update_remaining_label: ctk.CTkLabel | None = None
        self.update_stage_labels: list[ctk.CTkLabel] = []
        self.update_stage_titles = ("下载更新", "校验文件", "准备安装", "安装更新")
        self.update_stage_pulse_after_id: str | None = None
        self.update_stage_pulse_on = False
        self.update_state_lock = threading.Lock()
        self.update_status = "latest"
        self.update_latest_version = ""
        self.update_cancel_event: threading.Event | None = None
        self.ui_event_queue: queue.Queue[tuple[str, tuple[object, ...]]] = queue.Queue()
        self.ui_poll_after_id: str | None = None
        self.app_closing = False
        self.update_check_generation = 0
        self.last_progress_phase = ""
        self.last_progress_refresh = 0.0
        self.update_overlay: ctk.CTkFrame | None = None
        self.manual_update_info: object | None = None
        self.manual_update_check_running = False
        self.manual_update_check_token: int | None = None

        self._build_ui()
        self._register_buttons_in(self.root)
        self.root.bind("<Configure>", self._on_root_configure, add="+")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.run_mode.trace_add("write", self.on_mode_changed)
        self.use_archive.trace_add("write", self.on_option_changed)
        self.open_result_folder.trace_add("write", self.on_option_changed)
        for variable in (
            self.python_command,
            self.script_path,
            self.root_path,
            self.config_path,
        ):
            variable.trace_add("write", self.on_path_changed)
        self.on_mode_changed()
        self.update_path_status()
        self._initializing = False
        self._ensure_ui_poll()
        if check_updates:
            self.root.after(1200, self.check_for_updates_async)

    def _font(
        self,
        size: int,
        *,
        weight: str = "normal",
        family: str | None = None,
    ) -> ctk.CTkFont:
        return ctk.CTkFont(
            family=family or self.body_font_family,
            size=size,
            weight=weight,
        )

    def _configure_ttk_styles(self) -> None:
        style = ttk.Style(self.root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(
            "Treeview",
            background=COLOR_SURFACE,
            fieldbackground=COLOR_SURFACE,
            foreground=COLOR_INK_SOFT,
            borderwidth=0,
            relief="flat",
            rowheight=32,
            font=(self.body_font_family, 10),
        )
        style.map(
            "Treeview",
            background=[("selected", COLOR_ACCENT_SOFT)],
            foreground=[("selected", COLOR_INK)],
        )
        style.configure(
            "Treeview.Heading",
            background=COLOR_SURFACE_ALT,
            foreground=COLOR_INK,
            borderwidth=0,
            relief="flat",
            padding=(9, 8),
            font=(self.body_font_family, 10, "bold"),
        )
        style.map("Treeview.Heading", background=[("active", COLOR_OUTLINE)])
        style.configure(
            "Vertical.TScrollbar",
            background=COLOR_OUTLINE_STRONG,
            troughcolor=COLOR_SURFACE_MUTED,
            borderwidth=0,
            arrowsize=12,
        )
        style.configure(
            "Horizontal.TScrollbar",
            background=COLOR_OUTLINE_STRONG,
            troughcolor=COLOR_SURFACE_MUTED,
            borderwidth=0,
            arrowsize=12,
        )

    def load_settings(self) -> LauncherSettings:
        return core_load_settings(self.settings_path, self.defaults)

    def current_settings(self) -> LauncherSettings:
        mode = self.run_mode.get()
        if mode not in {"dry-run", "apply", "undo-last"}:
            mode = "dry-run"
        return LauncherSettings(
            python_command=self.python_command.get().strip(),
            script_path=clean_path_value(self.script_path.get()),
            root_path=clean_path_value(self.root_path.get()),
            config_path=clean_path_value(self.config_path.get()),
            mode=mode,  # type: ignore[arg-type]
            archive_enabled=bool(self.use_archive.get()),
            open_result_folder=bool(self.open_result_folder.get()),
        )

    def save_settings(self, show_message: bool = True) -> None:
        try:
            core_save_settings(self.settings_path, self.current_settings())
        except OSError as exc:
            self.show_feedback(f"保存设置失败：{exc}", "error")
            return
        if show_message:
            self.show_feedback("设置已保存。", "success")

    def clear_settings(self) -> None:
        try:
            if self.settings_path.exists():
                self.settings_path.unlink()
        except OSError as exc:
            self.show_feedback(f"清空设置失败：{exc}", "error")
            return
        self.apply_settings(self.defaults)
        self.show_feedback("已清空保存的路径和选项。", "success")

    def apply_settings(self, settings: LauncherSettings) -> None:
        self.python_command.set(settings.python_command)
        self.script_path.set(settings.script_path)
        self.root_path.set(settings.root_path)
        self.config_path.set(settings.config_path)
        mode = settings.mode if settings.mode in {"dry-run", "apply"} else "dry-run"
        self.run_mode.set(mode)
        self.workspace_mode.set("整理" if mode == "apply" else "预览")
        self.use_archive.set(bool(settings.archive_enabled))
        self.open_result_folder.set(bool(settings.open_result_folder))
        self.set_preview("")
        self.clear_preview_table()
        self.update_path_status()

    def show_feedback(self, message: str, level: str = "info") -> None:
        if self.feedback_label is None:
            return
        palette = {
            "success": (COLOR_SUCCESS_SOFT, COLOR_SUCCESS),
            "warning": (COLOR_ACCENT_SOFT, COLOR_DANGER),
            "error": (COLOR_DANGER_SOFT, COLOR_DANGER),
            "info": (COLOR_SURFACE_ALT, COLOR_INK_SOFT),
        }
        background, foreground = palette.get(level, palette["info"])
        self.feedback_label.configure(
            text=message,
            fg_color=background,
            text_color=foreground,
        )
        if level in {"success", "warning", "error"}:
            self._show_toast(message, level)

    def _show_toast(self, message: str, level: str) -> None:
        palette = {
            "success": (COLOR_SUCCESS_SOFT, COLOR_SUCCESS, "✓"),
            "warning": (COLOR_ACCENT_SOFT, COLOR_DANGER, "!"),
            "error": (COLOR_DANGER_SOFT, COLOR_DANGER, "×"),
        }
        background, foreground, icon = palette[level]
        if self.toast_frame is None or not self.toast_frame.winfo_exists():
            self.toast_frame = ctk.CTkFrame(
                self.root,
                width=410,
                fg_color=background,
                border_color=foreground,
                border_width=1,
                corner_radius=14,
            )
            self.toast_frame.grid_columnconfigure(1, weight=1)
            self.toast_icon_label = ctk.CTkLabel(
                self.toast_frame,
                text=icon,
                width=30,
                height=30,
                corner_radius=15,
                fg_color=foreground,
                text_color=COLOR_SURFACE,
                font=self._font(15, weight="bold"),
            )
            self.toast_icon_label.grid(row=0, column=0, padx=(14, 10), pady=14)
            self.toast_message_label = ctk.CTkLabel(
                self.toast_frame,
                text=message,
                text_color=foreground,
                justify="left",
                anchor="w",
                wraplength=330,
                font=self._font(12, weight="bold"),
            )
            self.toast_message_label.grid(row=0, column=1, sticky="ew", padx=(0, 16), pady=14)
        else:
            self.toast_frame.configure(fg_color=background, border_color=foreground)
            if self.toast_icon_label is not None:
                self.toast_icon_label.configure(text=icon, fg_color=foreground)
            if self.toast_message_label is not None:
                self.toast_message_label.configure(text=message, text_color=foreground)

        if self.toast_after_id is not None:
            self.root.after_cancel(self.toast_after_id)
            self.toast_after_id = None
        if self.toast_animation_after_id is not None:
            self.root.after_cancel(self.toast_animation_after_id)
            self.toast_animation_after_id = None
        self.toast_frame.place(relx=1.0, rely=1.0, x=450, y=-28, anchor="se")
        self.toast_frame.lift()
        self._animate_toast(450, -28, showing=True)

    def _animate_toast(self, start_x: int, end_x: int, *, showing: bool) -> None:
        steps = max(1, 210 // ANIMATION_FRAME_MS)

        def tick(step: int = 0) -> None:
            if self.toast_frame is None or not self.toast_frame.winfo_exists() or self.app_closing:
                return
            eased = ease_out_cubic(step / steps)
            x = round(start_x + ((end_x - start_x) * eased))
            self.toast_frame.place_configure(x=x)
            if step < steps:
                self.toast_animation_after_id = self.root.after(
                    ANIMATION_FRAME_MS,
                    lambda: tick(step + 1),
                )
                return
            self.toast_animation_after_id = None
            if showing:
                self.toast_after_id = self.root.after(TOAST_VISIBLE_MS, self._hide_toast)
            else:
                self.toast_frame.place_forget()

        tick()

    def _hide_toast(self) -> None:
        self.toast_after_id = None
        if self.toast_frame is None or not self.toast_frame.winfo_ismapped():
            return
        self._animate_toast(-28, 450, showing=False)

    def _register_buttons_in(self, parent: tk.Misc) -> None:
        for child in parent.winfo_children():
            if isinstance(child, ctk.CTkButton):
                self._register_button_motion(child)
            self._register_buttons_in(child)

    def _register_button_motion(self, button: ctk.CTkButton) -> None:
        if button in self.button_motion_bound:
            return
        self.button_motion_bound.add(button)
        button.configure(text_color_disabled=COLOR_MUTED)
        button.bind("<ButtonPress-1>", lambda _event, item=button: self._button_pressed(item), add="+")
        button.bind("<ButtonRelease-1>", lambda _event, item=button: self._button_released(item), add="+")
        button.bind("<Leave>", lambda _event, item=button: self._button_released(item), add="+")

    def _button_pressed(self, button: ctk.CTkButton) -> None:
        if str(button.cget("state")) == "disabled":
            return
        original = button.cget("fg_color")
        self.button_pressed_colors[button] = original
        button.configure(fg_color=self._pressed_button_color(original))

    def _button_released(self, button: ctk.CTkButton) -> None:
        original = self.button_pressed_colors.pop(button, None)
        if original is None or not button.winfo_exists():
            return
        button.configure(fg_color=original)

    @staticmethod
    def _pressed_button_color(color: object) -> str:
        if color in {COLOR_ACCENT, COLOR_ACCENT_HOVER}:
            return "#86442F"
        if color in {COLOR_DANGER, COLOR_DANGER_SOFT}:
            return "#783D35"
        if color in {COLOR_NAV, COLOR_NAV_ITEM, COLOR_INK, COLOR_NAV_HOVER}:
            return "#101712"
        return COLOR_OUTLINE_STRONG

    def _set_button_state(self, button: ctk.CTkButton, state: str) -> None:
        if state == "disabled":
            if button not in self.button_disabled_styles:
                self.button_disabled_styles[button] = (
                    button.cget("fg_color"),
                    button.cget("hover_color"),
                    button.cget("text_color"),
                )
            button.configure(
                state="disabled",
                fg_color=COLOR_SURFACE_ALT,
                hover_color=COLOR_SURFACE_ALT,
                text_color=COLOR_MUTED,
            )
            return
        style = self.button_disabled_styles.pop(button, None)
        if style is not None:
            button.configure(
                fg_color=style[0],
                hover_color=style[1],
                text_color=style[2],
            )
        button.configure(state="normal")

    def _build_ui(self) -> None:
        self.root.configure(fg_color=COLOR_CANVAS)
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(0, weight=1)
        self._configure_ttk_styles()

        body = ctk.CTkFrame(self.root, fg_color=COLOR_CANVAS, corner_radius=0)
        self.body = body
        body.grid(row=0, column=0, sticky="nsew", padx=18, pady=18)
        body.grid_columnconfigure(0, weight=0)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        sidebar = ctk.CTkFrame(body, fg_color=COLOR_NAV, corner_radius=24, width=252)
        self.sidebar = sidebar
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        sidebar.grid_rowconfigure(5, weight=1)

        ctk.CTkLabel(
            sidebar,
            text="Windows\n文件整理助手",
            text_color=COLOR_NAV_TEXT,
            font=self._font(24, weight="bold", family=self.display_font_family),
            justify="left",
        ).grid(row=0, column=0, sticky="w", padx=22, pady=(28, 6))
        ctk.CTkLabel(
            sidebar,
            text=f"v{self.version}  ·  本地处理  ·  原文件保留",
            text_color=COLOR_MUTED_LIGHT,
            font=self._font(11),
        ).grid(row=1, column=0, sticky="w", padx=22, pady=(0, 28))

        self.task_nav_button = ctk.CTkButton(
            sidebar,
            text="整理工作台\n预览与整理一体化",
            command=lambda: self.show_task_page(),
            anchor="w",
            height=58,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            text_color=COLOR_SURFACE,
            corner_radius=14,
            font=self._font(13, weight="bold"),
        )
        self.task_nav_button.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 10))
        self.config_nav_button = ctk.CTkButton(
            sidebar,
            text="配置管理\n品类、关键词与排序",
            command=self.show_config_page,
            anchor="w",
            height=58,
            fg_color=COLOR_NAV_ITEM,
            hover_color=COLOR_NAV_HOVER,
            text_color=COLOR_NAV_TEXT,
            corner_radius=14,
            font=self._font(13, weight="bold"),
        )
        self.config_nav_button.grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 10))
        self.history_nav_button = ctk.CTkButton(
            sidebar,
            text="执行历史\n查看实际整理结果",
            command=self.show_history_page,
            anchor="w",
            height=58,
            fg_color=COLOR_NAV_ITEM,
            hover_color=COLOR_NAV_HOVER,
            text_color=COLOR_NAV_TEXT,
            corner_radius=14,
            font=self._font(13, weight="bold"),
        )
        self.history_nav_button.grid(row=4, column=0, sticky="ew", padx=16, pady=(0, 10))

        self.safety_status = ctk.CTkLabel(
            sidebar,
            text=build_safety_status_text("dry-run", False),
            text_color="#DCE8DF",
            anchor="w",
            font=self._font(12, weight="bold"),
            wraplength=190,
            justify="left",
        )
        self.safety_status.grid(row=5, column=0, sticky="sew", padx=22, pady=(0, 26))
        self.update_nav_button = ctk.CTkButton(
            sidebar,
            text="检查更新\n查看版本与更新状态",
            command=self.open_update_window,
            anchor="w",
            height=58,
            fg_color=COLOR_NAV_ITEM,
            hover_color=COLOR_NAV_HOVER,
            text_color=COLOR_NAV_TEXT,
            corner_radius=14,
            font=self._font(13, weight="bold"),
        )
        self.update_nav_button.grid(row=6, column=0, sticky="ew", padx=16, pady=(0, 18))

        center_shell = ctk.CTkFrame(body, fg_color=COLOR_CANVAS, corner_radius=0)
        self.task_center = center_shell
        center_shell.grid(row=0, column=1, sticky="nsew", padx=(28, 0), pady=(10, 0))
        center_shell.grid_columnconfigure(0, weight=1)
        center_shell.grid_rowconfigure(0, weight=0)
        center_shell.grid_rowconfigure(1, weight=1)

        self._build_header(center_shell)
        self._build_task_workspace(center_shell)
        self.task_right = ctk.CTkFrame(body)
        self.action_bar = ctk.CTkFrame(self.root)
        self._build_config_page(body)
        self._build_history_page(body)

    def _on_root_configure(self, event: tk.Event) -> None:
        if event.widget is not self.root or self.app_closing or int(event.width) < 400:
            return
        if self.resize_after_id is not None:
            try:
                self.root.after_cancel(self.resize_after_id)
            except tk.TclError:
                pass
        self.resize_after_id = self.root.after(80, self._apply_responsive_layout)

    def _apply_responsive_layout(self) -> None:
        self.resize_after_id = None
        width = self.root.winfo_width()
        if width < 400:
            return
        target = responsive_layout_for_width(width)
        if self.feedback_label is not None:
            self.feedback_label.configure(wraplength=target.feedback_wraplength)
        if (
            target.sidebar_width == self.current_sidebar_width
            and target.outer_padding == self.current_outer_padding
            and target.page_padding == self.current_page_padding
        ):
            return
        if self.layout_animation_after_id is not None:
            try:
                self.root.after_cancel(self.layout_animation_after_id)
            except tk.TclError:
                pass
            self.layout_animation_after_id = None
        start_sidebar = self.current_sidebar_width
        start_outer = self.current_outer_padding
        start_page = self.current_page_padding
        steps = max(1, LAYOUT_ANIMATION_MS // ANIMATION_FRAME_MS)

        def tick(step: int = 0) -> None:
            if self.app_closing:
                self.layout_animation_after_id = None
                return
            eased = ease_out_cubic(step / steps)
            sidebar_width = round(start_sidebar + ((target.sidebar_width - start_sidebar) * eased))
            outer_padding = round(start_outer + ((target.outer_padding - start_outer) * eased))
            page_padding = round(start_page + ((target.page_padding - start_page) * eased))
            self.sidebar.configure(width=sidebar_width)
            self.body.grid_configure(padx=outer_padding, pady=outer_padding)
            pages = [self.task_center, self.config_page, self.history_page]
            if self.update_window is not None and self.update_window.winfo_exists():
                pages.append(self.update_window)
            for page in pages:
                page.grid_configure(padx=(page_padding, 0))
            self.current_sidebar_width = sidebar_width
            self.current_outer_padding = outer_padding
            self.current_page_padding = page_padding
            if step < steps:
                self.layout_animation_after_id = self.root.after(
                    ANIMATION_FRAME_MS,
                    lambda: tick(step + 1),
                )
            else:
                self.layout_animation_after_id = None

        tick()

    def _build_task_workspace(self, parent: ctk.CTkFrame) -> None:
        scroll_container = tk.Frame(parent, bg=COLOR_CANVAS)
        self.scroll_container = scroll_container
        scroll_container.grid(row=1, column=0, sticky="nsew", pady=(18, 0))
        scroll_container.grid_columnconfigure(0, weight=1)
        scroll_container.grid_rowconfigure(0, weight=1)
        scroll_container.bind("<Enter>", lambda _event: self.set_main_scroll_active(True))
        scroll_container.bind("<Leave>", lambda _event: self.set_main_scroll_active(False))

        self.main_canvas = tk.Canvas(
            scroll_container,
            bg=COLOR_CANVAS,
            highlightthickness=0,
            borderwidth=0,
            yscrollincrement=24,
        )
        main_scrollbar = ttk.Scrollbar(scroll_container, orient="vertical", command=self.main_canvas.yview)
        self.main_canvas.configure(yscrollcommand=main_scrollbar.set)
        self.main_canvas.grid(row=0, column=0, sticky="nsew")
        main_scrollbar.grid(row=0, column=1, sticky="ns")

        workspace = ctk.CTkFrame(self.main_canvas, fg_color=COLOR_CANVAS, corner_radius=0)
        self.scroll_window_id = self.main_canvas.create_window((0, 0), window=workspace, anchor="nw")
        workspace.bind("<Configure>", self.on_scroll_frame_configure)
        workspace.bind("<Enter>", lambda _event: self.set_main_scroll_active(True))
        workspace.bind("<Leave>", lambda _event: self.set_main_scroll_active(False))
        self.main_canvas.bind("<Configure>", self.on_main_canvas_configure)
        self.main_canvas.bind_all("<MouseWheel>", self.on_main_mousewheel)
        self.main_canvas.bind_all("<Button-4>", self.on_linux_scroll_up)
        self.main_canvas.bind_all("<Button-5>", self.on_linux_scroll_down)
        workspace.grid_columnconfigure(0, weight=1)

        self._build_primary_root_area(workspace, 0)
        self._build_preview_workspace(workspace, 1)
        self._build_operation_status(workspace, 2)
        self._build_accordion_sections(workspace, 3)

    def _surface_card(self, parent: ctk.CTkFrame, row: int) -> ctk.CTkFrame:
        shell = ctk.CTkFrame(parent, fg_color=COLOR_OUTLINE, corner_radius=22)
        shell.grid(row=row, column=0, sticky="ew", pady=(0, 14))
        shell.grid_columnconfigure(0, weight=1)
        card = ctk.CTkFrame(shell, fg_color=COLOR_SURFACE, corner_radius=18)
        card.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        card.grid_columnconfigure(0, weight=1)
        return card

    def _build_primary_root_area(self, parent: ctk.CTkFrame, row: int) -> None:
        card = self._surface_card(parent, row)
        heading = ctk.CTkFrame(card, fg_color="transparent")
        heading.grid(row=0, column=0, columnspan=3, sticky="ew", padx=18, pady=(16, 8))
        heading.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            heading,
            text="1  要处理的文件夹",
            text_color=COLOR_INK,
            font=self._font(18, weight="bold", family=self.display_font_family),
        ).grid(row=0, column=0, sticky="w")
        status = ctk.CTkLabel(heading, text="", text_color=COLOR_MUTED, font=self._font(11))
        status.grid(row=0, column=1, sticky="e")
        self.path_status_labels["要处理的文件夹路径"] = status

        root_entry = ctk.CTkEntry(
            card,
            textvariable=self.root_path,
            height=44,
            border_color=COLOR_OUTLINE,
            fg_color=COLOR_SURFACE_MUTED,
            text_color=COLOR_INK,
            corner_radius=11,
            font=self._font(13),
        )
        root_entry.grid(row=1, column=0, sticky="ew", padx=(18, 8), pady=(0, 16))
        root_button = ctk.CTkButton(
            card,
            text="选择文件夹",
            command=self.select_root_folder,
            width=104,
            height=42,
            fg_color=COLOR_INK,
            hover_color=COLOR_NAV_HOVER,
            corner_radius=11,
            font=self._font(12, weight="bold"),
        )
        root_button.grid(row=1, column=1, padx=(0, 14), pady=(0, 16))
        self.operation_controls.extend([root_entry, root_button])

    def _build_preview_workspace(self, parent: ctk.CTkFrame, row: int) -> None:
        card = self._surface_card(parent, row)
        card.grid_rowconfigure(2, weight=1)
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=18, pady=(16, 10))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            top,
            text="2  扫描预览",
            text_color=COLOR_INK,
            font=self._font(18, weight="bold", family=self.display_font_family),
        ).grid(row=0, column=0, sticky="w")
        self.preview_summary_label = ctk.CTkLabel(
            top,
            text="尚未扫描",
            text_color=COLOR_MUTED,
            font=self._font(11),
        )
        self.preview_summary_label.grid(row=0, column=1, padx=(8, 14))
        self.mode_selector = ctk.CTkSegmentedButton(
            top,
            values=["预览", "整理"],
            variable=self.workspace_mode,
            command=self._on_workspace_mode_selected,
            selected_color=COLOR_ACCENT,
            selected_hover_color=COLOR_ACCENT_HOVER,
            unselected_color=COLOR_SURFACE_ALT,
            unselected_hover_color=COLOR_OUTLINE,
            text_color=COLOR_INK,
            height=36,
        )
        self.mode_selector.grid(row=0, column=2, padx=(0, 10))
        self.primary_action_button = ctk.CTkButton(
            top,
            text="扫描预览",
            command=self.run_primary_action,
            fg_color=COLOR_INK,
            hover_color=COLOR_NAV_HOVER,
            corner_radius=10,
            height=38,
            width=118,
            font=self._font(12, weight="bold"),
        )
        self.primary_action_button.grid(row=0, column=3)
        self.operation_controls.extend([self.mode_selector, self.primary_action_button])

        hint = ctk.CTkLabel(
            card,
            text="预览只生成计划和报告；切换到整理后，按钮会执行真实移动、合并和重命名。",
            text_color=COLOR_MUTED,
            font=self._font(11),
            anchor="w",
        )
        hint.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 8))

        table_frame = tk.Frame(card, bg=COLOR_SURFACE)
        table_frame.grid(row=2, column=0, sticky="nsew", padx=18, pady=(0, 18))
        columns = tuple(PREVIEW_COLUMN_WIDTHS)
        self.preview_table = ttk.Treeview(table_frame, columns=columns, show="headings", height=12)
        y_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.preview_table.yview)
        x_scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.preview_table.xview)
        self.preview_table.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.preview_table.bind("<MouseWheel>", self.on_preview_table_mousewheel)
        self.preview_table.bind("<Button-4>", self.on_preview_table_scroll_up)
        self.preview_table.bind("<Button-5>", self.on_preview_table_scroll_down)
        self.preview_table.bind("<Button-1>", self.on_preview_table_click, add="+")
        for column in columns:
            self.preview_table.heading(column, text=column)
            self.preview_table.column(column, width=PREVIEW_COLUMN_WIDTHS[column], minwidth=45, stretch=False)
        self.preview_table.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        table_frame.grid_columnconfigure(0, weight=1)
        table_frame.grid_rowconfigure(0, weight=1)

    def _build_operation_status(self, parent: ctk.CTkFrame, row: int) -> None:
        card = self._surface_card(parent, row)
        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=18, pady=(15, 8))
        top.grid_columnconfigure(2, weight=1)
        self.operation_spinner = tk.Canvas(
            top,
            width=24,
            height=24,
            bg=COLOR_SURFACE,
            highlightthickness=0,
        )
        self.operation_spinner_arc = self.operation_spinner.create_arc(
            4,
            4,
            20,
            20,
            start=90,
            extent=250,
            style="arc",
            outline=COLOR_OUTLINE_STRONG,
            width=3,
        )
        self.operation_spinner.grid(row=0, column=0, padx=(0, 9))
        self.operation_phase_label = ctk.CTkLabel(
            top, text="3  等待运行", text_color=COLOR_INK,
            font=self._font(15, weight="bold"),
        )
        self.operation_phase_label.grid(row=0, column=1, sticky="w")
        self.operation_message_label = ctk.CTkLabel(
            top, text="选择文件夹后开始扫描预览", text_color=COLOR_MUTED,
            font=self._font(11), anchor="w",
        )
        self.operation_message_label.grid(row=0, column=2, sticky="ew", padx=14)
        self.operation_count_label = ctk.CTkLabel(
            top, text="0/0", text_color=COLOR_INK_SOFT,
            font=self._font(12, weight="bold"),
        )
        self.operation_count_label.grid(row=0, column=3, sticky="e")
        self.operation_progress_bar = ctk.CTkProgressBar(
            card,
            height=12,
            progress_color=COLOR_ACCENT,
            fg_color=COLOR_SURFACE_ALT,
        )
        self.operation_progress_bar.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 10))
        self.operation_progress_bar.set(0)
        self.feedback_label = ctk.CTkLabel(
            card,
            text="准备就绪",
            fg_color=COLOR_SURFACE_ALT,
            text_color=COLOR_INK_SOFT,
            corner_radius=10,
            anchor="w",
            justify="left",
            wraplength=900,
            font=self._font(11),
        )
        self.feedback_label.grid(row=2, column=0, sticky="ew", padx=18, pady=(0, 16), ipady=8)

    def _build_accordion_sections(self, parent: ctk.CTkFrame, row: int) -> None:
        container = ctk.CTkFrame(parent, fg_color="transparent")
        container.grid(row=row, column=0, sticky="ew", pady=(0, 8))
        container.grid_columnconfigure(0, weight=1)
        run_content = self._create_accordion(container, 0, "运行选项")
        advanced_content = self._create_accordion(container, 1, "高级路径")
        command_content = self._create_accordion(container, 2, "命令与运行详情")
        more_content = self._create_accordion(container, 3, "更多操作")
        self._populate_run_options(run_content)
        self._populate_advanced_paths(advanced_content)
        self._populate_command_details(command_content)
        self._populate_more_actions(more_content)

    def _create_accordion(self, parent: ctk.CTkFrame, row: int, title: str) -> ctk.CTkFrame:
        button = ctk.CTkButton(
            parent,
            text=f"▸  {title}",
            command=lambda name=title: self.toggle_accordion(name),
            anchor="w",
            fg_color=COLOR_SURFACE,
            hover_color=COLOR_SURFACE_ALT,
            text_color=COLOR_INK,
            border_color=COLOR_OUTLINE,
            border_width=1,
            corner_radius=12,
            height=44,
            font=self._font(13, weight="bold"),
        )
        button.grid(row=row * 2, column=0, sticky="ew", pady=(0, 6))
        content = ctk.CTkFrame(parent, fg_color=COLOR_SURFACE, corner_radius=14)
        content.grid(row=row * 2 + 1, column=0, sticky="ew", pady=(0, 10))
        content.grid_columnconfigure(0, weight=1)
        content.grid_remove()
        self.accordion_buttons[title] = button
        self.accordion_contents[title] = content
        return content

    def toggle_accordion(self, title: str) -> None:
        opening = self.accordion_open_title != title
        for name, content in self.accordion_contents.items():
            should_open = opening and name == title
            if name == title or content.winfo_manager():
                self._animate_accordion(name, should_open)
            self.accordion_buttons[name].configure(
                text=f"{'▾' if should_open else '▸'}  {name}"
            )
        self.accordion_open_title = title if opening else None

    def _animate_accordion(self, title: str, opening: bool) -> None:
        content = self.accordion_contents[title]
        prior_id = self.accordion_after_ids.pop(title, None)
        if prior_id is not None:
            try:
                self.root.after_cancel(prior_id)
            except tk.TclError:
                pass
        if opening:
            content.grid()
            self.root.update_idletasks()
            start_height = max(1, content.winfo_height() if content.winfo_ismapped() else 1)
            target_height = max(48, content.winfo_reqheight())
            if start_height >= target_height:
                start_height = 1
        else:
            if not content.winfo_manager():
                return
            self.root.update_idletasks()
            start_height = max(1, content.winfo_height(), content.winfo_reqheight())
            target_height = 1
        content.grid_propagate(False)
        content.configure(height=start_height)
        steps = max(1, ACCORDION_ANIMATION_MS // ANIMATION_FRAME_MS)

        def tick(step: int = 0) -> None:
            if self.app_closing or not content.winfo_exists():
                self.accordion_after_ids.pop(title, None)
                return
            eased = ease_out_cubic(step / steps)
            height = round(start_height + ((target_height - start_height) * eased))
            content.configure(height=max(1, height))
            if step < steps:
                self.accordion_after_ids[title] = self.root.after(
                    ANIMATION_FRAME_MS,
                    lambda: tick(step + 1),
                )
                return
            self.accordion_after_ids.pop(title, None)
            if opening:
                content.grid_propagate(True)
            else:
                content.grid_remove()
                content.grid_propagate(True)
            if self.main_canvas is not None:
                self.root.after_idle(
                    lambda: self.main_canvas is not None
                    and self.main_canvas.configure(scrollregion=self.main_canvas.bbox("all"))
                )

        tick()

    def _populate_run_options(self, parent: ctk.CTkFrame) -> None:
        self.preview_ack_check = ctk.CTkCheckBox(
            parent,
            text="已查看本次扫描预览，开始整理时再次确认",
            variable=self.preview_acknowledged,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
        )
        self.preview_ack_check.grid(row=0, column=0, sticky="w", padx=18, pady=(16, 10))
        self.archive_check = ctk.CTkCheckBox(
            parent,
            text="整理完成后压缩最终文件夹",
            variable=self.use_archive,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
        )
        self.archive_check.grid(row=1, column=0, sticky="w", padx=18, pady=(0, 10))
        open_check = ctk.CTkCheckBox(
            parent,
            text="处理完成后打开结果目录",
            variable=self.open_result_folder,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
        )
        open_check.grid(row=2, column=0, sticky="w", padx=18, pady=(0, 16))
        self.operation_controls.extend([self.preview_ack_check, self.archive_check, open_check])

    def _populate_advanced_paths(self, parent: ctk.CTkFrame) -> None:
        self._add_path_card(parent, 0, "Python 命令", self.python_command, None, r"示例：py、python、C:\Program Files\Python\python.exe")
        self._add_path_card(parent, 1, "file_helper.py 路径", self.script_path, self.select_script, "启动器只调用这个脚本，不在界面里实现整理逻辑。")
        self._add_path_card(parent, 2, "config.yaml 路径", self.config_path, self.select_config, "可留空；撤销上次不使用 config.yaml。")

    def _populate_command_details(self, parent: ctk.CTkFrame) -> None:
        ctk.CTkLabel(parent, text="命令预览", text_color=COLOR_INK, font=self._font(13, weight="bold")).grid(
            row=0, column=0, sticky="w", padx=18, pady=(16, 6)
        )
        self.command_preview = ctk.CTkTextbox(
            parent, height=90, wrap="word", fg_color=COLOR_CODE, text_color=COLOR_NAV_TEXT,
            corner_radius=10, font=self._font(11, family=self.mono_font_family),
        )
        self.command_preview.grid(row=1, column=0, sticky="ew", padx=18)
        self.bind_textbox_mousewheel(self.command_preview)
        command_buttons = ctk.CTkFrame(parent, fg_color="transparent")
        command_buttons.grid(row=2, column=0, sticky="ew", padx=18, pady=8)
        for text, command in (("生成命令", self.generate_command), ("复制命令", self.copy_command), ("打开报告", self.open_report), ("打开日志", self.open_operation_log)):
            button = ctk.CTkButton(command_buttons, text=text, command=command, width=96, fg_color=COLOR_SURFACE_ALT, text_color=COLOR_INK, hover_color=COLOR_OUTLINE)
            button.pack(side="left", padx=(0, 8))
            self.operation_controls.append(button)
        ctk.CTkLabel(parent, text="运行输出", text_color=COLOR_INK, font=self._font(13, weight="bold")).grid(
            row=3, column=0, sticky="w", padx=18, pady=(4, 6)
        )
        self.operation_output = ctk.CTkTextbox(
            parent, height=150, wrap="word", fg_color=COLOR_CODE, text_color=COLOR_NAV_TEXT,
            corner_radius=10, font=self._font(11, family=self.mono_font_family),
        )
        self.operation_output.grid(row=4, column=0, sticky="ew", padx=18, pady=(0, 16))
        self.operation_output.configure(state="disabled")
        self.bind_textbox_mousewheel(self.operation_output)

    def _populate_more_actions(self, parent: ctk.CTkFrame) -> None:
        undo_check = ctk.CTkCheckBox(
            parent,
            text="已了解撤销只根据 organizer_run_log.json 执行",
            variable=self.undo_acknowledged,
            fg_color=COLOR_DANGER,
            hover_color=COLOR_DANGER,
        )
        undo_check.grid(row=0, column=0, sticky="w", padx=18, pady=(16, 10))
        buttons = ctk.CTkFrame(parent, fg_color="transparent")
        buttons.grid(row=1, column=0, sticky="w", padx=18, pady=(0, 16))
        preview_button = ctk.CTkButton(buttons, text="预览撤销", command=self.preview_undo, width=110, fg_color=COLOR_SURFACE_ALT, text_color=COLOR_INK, hover_color=COLOR_OUTLINE)
        preview_button.pack(side="left")
        undo_button = ctk.CTkButton(buttons, text="撤销上次整理", command=self.run_undo_last, width=132, fg_color=COLOR_DANGER_SOFT, text_color=COLOR_DANGER, hover_color="#E8CBC5")
        undo_button.pack(side="left", padx=8)
        self.operation_controls.extend([undo_check, preview_button, undo_button])

    def _build_header(self, parent: ctk.CTkFrame) -> None:
        header = ctk.CTkFrame(parent, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkFrame(
            header,
            width=46,
            height=4,
            fg_color=COLOR_ACCENT,
            corner_radius=2,
        ).grid(row=0, column=0, sticky="nw", pady=(0, 12))
        ctk.CTkLabel(
            header,
            text="文件整理工作台",
            text_color=COLOR_INK,
            font=self._font(31, weight="bold", family=self.display_font_family),
        ).grid(row=1, column=0, sticky="w")
        self.mode_badge = ctk.CTkLabel(
            header,
            text="安全预览",
            fg_color=COLOR_SUCCESS_SOFT,
            text_color=COLOR_SUCCESS,
            corner_radius=9,
            height=32,
            width=104,
            font=self._font(12, weight="bold"),
        )
        self.mode_badge.grid(row=1, column=1, sticky="e")
        self.mode_description = ctk.CTkLabel(
            header,
            text=f"v{self.version}  ·  先看清计划，再决定是否执行真实整理",
            text_color=COLOR_MUTED,
            font=self._font(13),
        )
        self.mode_description.grid(row=2, column=0, columnspan=2, sticky="w", pady=(7, 0))

    def _add_mode_button(
        self,
        parent: ctk.CTkFrame,
        value: str,
        title: str,
        subtitle: str,
        row: int,
    ) -> None:
        button = ctk.CTkButton(
            parent,
            text=f"{title}\n{subtitle}",
            command=lambda: self.show_task_page(value),
            anchor="w",
            height=58,
            fg_color=COLOR_NAV_ITEM,
            hover_color=COLOR_NAV_HOVER,
            text_color=COLOR_NAV_TEXT,
            corner_radius=14,
            font=self._font(13, weight="bold"),
        )
        button.grid(row=row, column=0, sticky="ew", padx=16, pady=(0, 10))
        self.mode_buttons[value] = button

    def _set_navigation_colors(self, active_page: str) -> None:
        if self.task_nav_button is not None:
            self.task_nav_button.configure(
                fg_color=COLOR_ACCENT if active_page == "tasks" else COLOR_NAV_ITEM,
                text_color=COLOR_SURFACE if active_page == "tasks" else COLOR_NAV_TEXT,
            )

        self.config_nav_button.configure(
            fg_color=COLOR_ACCENT if active_page == "config" else COLOR_NAV_ITEM,
            text_color=COLOR_SURFACE if active_page == "config" else COLOR_NAV_TEXT,
        )
        self.history_nav_button.configure(
            fg_color=COLOR_ACCENT if active_page == "history" else COLOR_NAV_ITEM,
            text_color=COLOR_SURFACE if active_page == "history" else COLOR_NAV_TEXT,
        )
        self.update_nav_button.configure(
            fg_color=COLOR_ACCENT if active_page == "update" else COLOR_NAV_ITEM,
            text_color=COLOR_SURFACE if active_page == "update" else COLOR_NAV_TEXT,
        )

    def show_task_page(self, mode: str | None = None) -> None:
        if self.active_page == "config" and self.config_dirty:
            self.request_config_navigation(lambda: self.show_task_page(mode))
            return
        if mode in {"dry-run", "apply"}:
            self.run_mode.set(mode)
            self.workspace_mode.set("整理" if mode == "apply" else "预览")
        self.active_page = "tasks"
        self.config_page.grid_remove()
        self.history_page.grid_remove()
        if self.update_window is not None:
            self.update_window.grid_remove()
        self.task_center.grid()
        self._set_navigation_colors("tasks")

    def show_config_page(self) -> None:
        if self.update_status in UPDATING:
            self._raise_update_window()
            return
        if self.active_page == "config":
            return
        self.active_page = "config"
        self.task_center.grid_remove()
        self.history_page.grid_remove()
        if self.update_window is not None:
            self.update_window.grid_remove()
        self.config_page.grid()
        self._set_navigation_colors("config")
        self.load_config_editor()

    def show_history_page(self) -> None:
        if self.active_page == "config" and self.config_dirty:
            self.request_config_navigation(self.show_history_page)
            return
        self.active_page = "history"
        self.task_center.grid_remove()
        self.config_page.grid_remove()
        if self.update_window is not None:
            self.update_window.grid_remove()
        self.history_page.grid()
        self._set_navigation_colors("history")
        self.reload_history_page()

    def reload_history_page(self) -> None:
        root_path = clean_path_value(self.root_path.get())
        if root_path:
            state = load_apply_history(root_path)
        else:
            state = ApplyHistoryState(runs=())
        self.render_history_state(state)

    def render_history_state(self, state: ApplyHistoryState) -> None:
        self.history_state = state
        self.history_runs_by_item.clear()
        for item in self.history_list.get_children():
            self.history_list.delete(item)
        self.history_list.selection_remove(self.history_list.selection())
        self._clear_history_results()

        if state.error:
            self.history_detail_message.configure(text=state.error)
            return
        if not state.runs:
            self.history_detail_message.configure(text=EMPTY_HISTORY_TEXT)
            return

        for run in state.runs:
            item = self.history_list.insert(
                "",
                "end",
                values=(run.time, run.root, run.status_text),
            )
            self.history_runs_by_item[item] = run
        self.history_detail_message.configure(text="请选择一条执行记录")

    def _clear_history_results(self) -> None:
        for item in self.history_result_table.get_children():
            self.history_result_table.delete(item)

    @staticmethod
    def _history_result_values(result: HistoryResult) -> tuple[object, ...]:
        return (
            result.final_name,
            result.target_path,
            len(result.source_items),
            "是" if result.merged else "否",
            result.status_text,
            result.date,
            result.category,
            result.orders,
            result.quantity,
            "、".join(result.matched_keywords),
        )

    @staticmethod
    def _history_source_values(source: HistorySourceItem) -> tuple[str, ...]:
        return (
            "",
            source.source_path,
            "",
            "",
            "",
            "",
            f"来源类型：{source.source_type}",
            "",
            "",
            "",
        )

    @staticmethod
    def _history_legacy_operation_values(operation: LegacyHistoryOperation) -> tuple[object, ...]:
        target = operation.target_after or operation.source_before
        return (
            Path(target).name if target else "",
            operation.target_after,
            1 if operation.source_before else "",
            "",
            operation.action_text,
            "",
            "",
            "",
            "",
            "",
        )

    @staticmethod
    def _history_legacy_source_values(operation: LegacyHistoryOperation) -> tuple[str, ...]:
        return (
            "",
            operation.source_before,
            "",
            "",
            "",
            "",
            "旧版来源路径",
            "",
            "",
            "",
        )

    def on_history_run_selected(self, _event: object | None = None) -> None:
        selection = self.history_list.selection()
        if not selection:
            return
        run = self.history_runs_by_item.get(selection[0])
        if run is None:
            return

        self._clear_history_results()
        if not run.has_complete_details:
            if not run.legacy_operations:
                self.history_detail_message.configure(text=LEGACY_HISTORY_TEXT)
                return
            self.history_detail_message.configure(text=LEGACY_HISTORY_PARTIAL_TEXT)
            for operation in run.legacy_operations:
                parent = self.history_result_table.insert(
                    "",
                    "end",
                    values=self._history_legacy_operation_values(operation),
                    open=False,
                )
                if operation.source_before:
                    self.history_result_table.insert(
                        parent,
                        "end",
                        text="来源：旧版日志路径",
                        values=self._history_legacy_source_values(operation),
                    )
            return

        self.history_detail_message.configure(text="")
        for result in run.results:
            parent = self.history_result_table.insert(
                "",
                "end",
                values=self._history_result_values(result),
                open=False,
            )
            for source in result.source_items:
                self.history_result_table.insert(
                    parent,
                    "end",
                    text=f"来源：{source.original_name}",
                    values=self._history_source_values(source),
                )
            if result.error_reason:
                self.history_result_table.insert(
                    parent,
                    "end",
                    text=f"原因：{result.error_reason}",
                    values=("", "", "", "", "", "", "", "", "", ""),
                )

    def _build_history_page(self, parent: ctk.CTkFrame) -> None:
        page = ctk.CTkFrame(parent, fg_color=COLOR_CANVAS, corner_radius=0)
        self.history_page = page
        page.grid(row=0, column=1, columnspan=2, sticky="nsew", padx=(28, 0), pady=(10, 16))
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(2, weight=1)
        page.grid_remove()

        ctk.CTkLabel(
            page,
            text="执行历史与结果",
            text_color=COLOR_INK,
            font=self._font(30, weight="bold", family=self.display_font_family),
        ).grid(row=0, column=0, sticky="w", pady=(0, 14))

        content = ctk.CTkFrame(page, fg_color="transparent")
        content.grid(row=1, column=0, sticky="nsew")
        content.grid_columnconfigure(0, weight=1)
        content.grid_columnconfigure(1, weight=1)
        content.grid_rowconfigure(0, weight=1)

        list_card = ctk.CTkFrame(
            content,
            fg_color=COLOR_SURFACE,
            border_width=4,
            border_color=COLOR_OUTLINE,
            corner_radius=22,
        )
        list_card.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        list_card.grid_columnconfigure(0, weight=1)
        list_card.grid_rowconfigure(0, weight=1)

        history_list_frame = ctk.CTkFrame(list_card, fg_color="transparent")
        history_list_frame.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        history_list_frame.grid_columnconfigure(0, weight=1)
        history_list_frame.grid_rowconfigure(0, weight=1)

        self.history_list = ttk.Treeview(
            history_list_frame,
            columns=("time", "root", "status"),
            show="headings",
            selectmode="browse",
        )
        self.history_list.heading("time", text="时间")
        self.history_list.heading("root", text="根目录")
        self.history_list.heading("status", text="状态")
        self.history_list.column("time", width=150, minwidth=120, stretch=False)
        self.history_list.column("root", width=280, minwidth=160, stretch=False)
        self.history_list.column("status", width=90, minwidth=70, stretch=False)
        history_list_y = ttk.Scrollbar(
            history_list_frame,
            orient="vertical",
            command=self.history_list.yview,
        )
        history_list_x = ttk.Scrollbar(
            history_list_frame,
            orient="horizontal",
            command=self.history_list.xview,
        )
        self.history_list.configure(
            yscrollcommand=history_list_y.set,
            xscrollcommand=history_list_x.set,
        )
        self.history_list.grid(row=0, column=0, sticky="nsew")
        history_list_y.grid(row=0, column=1, sticky="ns")
        history_list_x.grid(row=1, column=0, sticky="ew")
        self.history_list.bind("<<TreeviewSelect>>", self.on_history_run_selected)

        detail_card = ctk.CTkFrame(
            content,
            fg_color=COLOR_SURFACE,
            border_width=4,
            border_color=COLOR_OUTLINE,
            corner_radius=22,
        )
        detail_card.grid(row=0, column=1, sticky="nsew")
        detail_card.grid_columnconfigure(0, weight=1)
        detail_card.grid_rowconfigure(1, weight=1)
        self.history_detail_message = ctk.CTkLabel(
            detail_card,
            text=EMPTY_HISTORY_TEXT,
            text_color=COLOR_MUTED,
            justify="left",
            anchor="nw",
            wraplength=430,
        )
        self.history_detail_message.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 4))

        result_frame = ctk.CTkFrame(detail_card, fg_color="transparent")
        result_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(4, 12))
        result_frame.grid_columnconfigure(0, weight=1)
        result_frame.grid_rowconfigure(0, weight=1)

        result_columns = (
            "final_name",
            "target_path",
            "source_count",
            "merged",
            "status",
            "date",
            "category",
            "orders",
            "quantity",
            "matched_keywords",
        )
        self.history_result_table = ttk.Treeview(
            result_frame,
            columns=result_columns,
            show="tree headings",
            selectmode="browse",
        )
        result_headings = (
            "最终文件夹",
            "目标路径",
            "来源数",
            "合并",
            "状态",
            "日期",
            "品类",
            "单量",
            "数量",
            "命中关键词",
        )
        result_widths = (170, 220, 58, 52, 72, 62, 78, 52, 52, 120)
        self.history_result_table.heading("#0", text="")
        self.history_result_table.column("#0", width=190, minwidth=120, stretch=False)
        for column, heading, width in zip(result_columns, result_headings, result_widths):
            self.history_result_table.heading(column, text=heading)
            self.history_result_table.column(
                column,
                width=width,
                minwidth=width,
                stretch=False,
            )

        history_result_y = ttk.Scrollbar(
            result_frame,
            orient="vertical",
            command=self.history_result_table.yview,
        )
        history_result_x = ttk.Scrollbar(
            result_frame,
            orient="horizontal",
            command=self.history_result_table.xview,
        )
        self.history_result_table.configure(
            yscrollcommand=history_result_y.set,
            xscrollcommand=history_result_x.set,
        )
        self.history_result_table.grid(row=0, column=0, sticky="nsew")
        history_result_y.grid(row=0, column=1, sticky="ns")
        history_result_x.grid(row=1, column=0, sticky="ew")

    def _build_config_page(self, parent: ctk.CTkFrame) -> None:
        page = ctk.CTkFrame(parent, fg_color=COLOR_CANVAS, corner_radius=0)
        self.config_page = page
        page.grid(row=0, column=1, columnspan=2, sticky="nsew", padx=(28, 0), pady=(10, 16))
        page.grid_columnconfigure(0, weight=1)
        page.grid_rowconfigure(1, weight=1)
        page.grid_remove()

        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        header.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header, text="品类与关键词", text_color=COLOR_INK,
            font=self._font(30, weight="bold", family=self.display_font_family),
        ).grid(row=0, column=0, sticky="w")
        self.config_status = ctk.CTkLabel(header, text="未修改", text_color=COLOR_MUTED)
        self.config_status.grid(row=0, column=1, padx=12)
        self.config_save_button = ctk.CTkButton(
            header,
            text="保存配置",
            command=self.save_config_editor,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            corner_radius=11,
            height=40,
        )
        self.config_save_button.grid(row=0, column=2)
        ctk.CTkButton(
            header, text="重新加载", command=self.reload_config_editor,
            fg_color=COLOR_SURFACE_ALT, text_color=COLOR_INK, hover_color=COLOR_OUTLINE,
            width=96, height=40,
        ).grid(row=0, column=3, padx=(8, 0))

        self.config_guard_frame = ctk.CTkFrame(
            page, fg_color=COLOR_ACCENT_SOFT, corner_radius=12,
        )
        self.config_guard_frame.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        self.config_guard_frame.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            self.config_guard_frame,
            text="配置有未保存修改，请选择如何处理后再离开。",
            text_color=COLOR_DANGER,
            anchor="w",
            font=self._font(12, weight="bold"),
        ).grid(row=0, column=0, sticky="ew", padx=14, pady=10)
        ctk.CTkButton(self.config_guard_frame, text="保存并继续", width=100, command=lambda: self.resolve_config_navigation("save"), fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER).grid(row=0, column=1, padx=4)
        ctk.CTkButton(self.config_guard_frame, text="放弃修改", width=90, command=lambda: self.resolve_config_navigation("discard"), fg_color=COLOR_DANGER_SOFT, text_color=COLOR_DANGER, hover_color="#E8CBC5").grid(row=0, column=2, padx=4)
        ctk.CTkButton(self.config_guard_frame, text="继续编辑", width=90, command=lambda: self.resolve_config_navigation("cancel"), fg_color=COLOR_SURFACE, text_color=COLOR_INK, hover_color=COLOR_SURFACE_ALT).grid(row=0, column=3, padx=(4, 12))
        self.config_guard_frame.grid_remove()

        content = ctk.CTkFrame(page, fg_color="transparent")
        content.grid(row=2, column=0, sticky="nsew")
        content.grid_columnconfigure(0, weight=0, minsize=330)
        content.grid_columnconfigure(1, weight=1)
        content.grid_rowconfigure(0, weight=1)

        left = ctk.CTkFrame(
            content,
            fg_color=COLOR_SURFACE,
            border_width=4,
            border_color=COLOR_OUTLINE,
            corner_radius=22,
        )
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 14))
        left.grid_rowconfigure(2, weight=1)
        left.grid_columnconfigure(0, weight=1)
        ctk.CTkButton(
            left,
            text="新增品类",
            command=self.add_config_category,
            fg_color=COLOR_INK,
            hover_color=COLOR_NAV_HOVER,
            corner_radius=11,
            height=40,
        ).grid(
            row=0, column=0, sticky="ew", padx=12, pady=12
        )
        self.config_new_category_frame = ctk.CTkFrame(left, fg_color=COLOR_SURFACE_MUTED, corner_radius=10)
        self.config_new_category_frame.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))
        self.config_new_category_frame.grid_columnconfigure(0, weight=1)
        self.config_new_category_entry = ctk.CTkEntry(self.config_new_category_frame, placeholder_text="输入新品类名称")
        self.config_new_category_entry.grid(row=0, column=0, sticky="ew", padx=(8, 6), pady=8)
        ctk.CTkButton(self.config_new_category_frame, text="创建", width=64, command=self.commit_new_config_category, fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER).grid(row=0, column=1, padx=(0, 4))
        ctk.CTkButton(self.config_new_category_frame, text="取消", width=64, command=self.hide_new_config_category, fg_color=COLOR_SURFACE_ALT, text_color=COLOR_INK, hover_color=COLOR_OUTLINE).grid(row=0, column=2, padx=(0, 8))
        self.config_new_category_frame.grid_remove()
        self.config_category_list = tk.Listbox(
            left,
            font=(self.body_font_family, 12),
            activestyle="none",
            background=COLOR_SURFACE,
            foreground=COLOR_INK_SOFT,
            selectbackground=COLOR_ACCENT,
            selectforeground=COLOR_SURFACE,
            borderwidth=0,
            highlightthickness=0,
        )
        self.config_category_list.grid(row=2, column=0, sticky="nsew", padx=12)
        self.config_category_list.bind("<<ListboxSelect>>", self.on_config_category_selected)
        self.config_category_list.bind("<ButtonPress-1>", self.on_category_drag_start)
        self.config_category_list.bind("<B1-Motion>", self.on_category_drag_motion)
        order_buttons = ctk.CTkFrame(left, fg_color="transparent")
        order_buttons.grid(row=3, column=0, sticky="ew", padx=12, pady=12)
        ctk.CTkButton(order_buttons, text="上移", width=88, command=lambda: self.move_config_category(-1)).pack(side="left")
        ctk.CTkButton(order_buttons, text="下移", width=88, command=lambda: self.move_config_category(1)).pack(side="left", padx=8)
        ctk.CTkButton(
            order_buttons,
            text="删除",
            width=88,
            fg_color=COLOR_DANGER_SOFT,
            text_color=COLOR_DANGER,
            hover_color="#E8CBC5",
            command=self.delete_config_category,
        ).pack(side="right")

        detail = ctk.CTkFrame(
            content,
            fg_color=COLOR_SURFACE,
            border_width=4,
            border_color=COLOR_OUTLINE,
            corner_radius=22,
        )
        detail.grid(row=0, column=1, sticky="nsew")
        detail.grid_columnconfigure(0, weight=1)
        detail.grid_rowconfigure(4, weight=1)
        self.config_category_title = ctk.CTkLabel(
            detail,
            text="请选择品类",
            text_color=COLOR_INK,
            font=self._font(21, weight="bold", family=self.display_font_family),
        )
        self.config_category_title.grid(row=0, column=0, sticky="w", padx=18, pady=(18, 8))
        switches = ctk.CTkFrame(detail, fg_color="transparent")
        switches.grid(row=1, column=0, sticky="ew", padx=18)
        self.config_enabled_var = ctk.BooleanVar(value=True)
        self.config_merge_var = ctk.BooleanVar(value=True)
        self.config_enabled_switch = ctk.CTkSwitch(
            switches, text="启用品类", variable=self.config_enabled_var, command=self.update_selected_category_flags,
            progress_color=COLOR_SUCCESS,
        )
        self.config_enabled_switch.pack(side="left")
        self.config_merge_switch = ctk.CTkSwitch(
            switches, text="允许同品类合并", variable=self.config_merge_var, command=self.update_selected_category_flags,
            progress_color=COLOR_SUCCESS,
        )
        self.config_merge_switch.pack(side="left", padx=28)

        add_row = ctk.CTkFrame(detail, fg_color="transparent")
        add_row.grid(row=2, column=0, sticky="ew", padx=18, pady=(16, 8))
        add_row.grid_columnconfigure(0, weight=1)
        self.keyword_entry = ctk.CTkEntry(add_row, placeholder_text="输入一个关键词")
        self.keyword_entry.grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(add_row, text="添加关键词", width=110, command=self.add_single_keyword).grid(row=0, column=1, padx=(8, 0))

        batch = ctk.CTkFrame(detail, fg_color="transparent")
        batch.grid(row=3, column=0, sticky="ew", padx=18, pady=(0, 8))
        batch.grid_columnconfigure(0, weight=1)
        self.keyword_batch = ctk.CTkTextbox(batch, height=72)
        self.keyword_batch.grid(row=0, column=0, sticky="ew")
        ctk.CTkButton(batch, text="批量导入", width=110, command=self.add_batch_keywords).grid(row=0, column=1, padx=(8, 0))

        self.keyword_scroll = ctk.CTkScrollableFrame(detail, label_text="关键词（绿色启用，灰色停用）")
        self.keyword_scroll.grid(row=4, column=0, sticky="nsew", padx=18, pady=(8, 18))
        self.keyword_scroll.grid_columnconfigure(0, weight=1)

    def reload_config_editor(self) -> None:
        if self.update_status in UPDATING:
            return
        if self.config_dirty and not messagebox.askyesno(
            "重新加载配置", "重新加载将放弃尚未保存的修改。继续吗？", parent=self.root, default="no"
        ):
            return
        self.load_config_editor()

    def load_config_editor(self) -> None:
        official_path = self.base_dir / "config.default.yaml"
        user_path = self.base_dir / "user_config.yaml"
        self.loaded_revision = None
        self.config_save_button.configure(state="disabled")
        try:
            revision = config_revision(self.base_dir)
            official = load_raw_config(official_path)
            user = load_user_config(user_path)
            entries = editable_categories(official, user)
            if revision != config_revision(self.base_dir):
                raise ValueError("配置已更改，请重新加载。")
        except Exception as exc:
            self.config_status.configure(text=f"读取失败，已禁止保存。{str(exc)[:105]}", text_color=COLOR_DANGER, wraplength=390)
            return
        self.loaded_user_config = user
        self.loaded_revision = revision
        self.config_save_button.configure(state="normal")
        self.config_entries = entries
        requested = [str(name) for name in user.get("category_order", []) or []]
        defaults = [str(name) for name in official.get("category_priority", []) or []]
        self.config_order = []
        for name in requested + defaults + list(self.config_entries):
            if name in self.config_entries and name not in self.config_order:
                self.config_order.append(name)
        self.config_dirty = False
        self.config_status.configure(text="未修改", text_color=COLOR_MUTED)
        self.refresh_config_category_list(select_name=self.config_order[0] if self.config_order else "")

    def mark_config_dirty(self) -> None:
        self.config_dirty = True
        self.config_status.configure(text="有未保存修改", text_color=COLOR_DANGER)

    def refresh_config_category_list(self, select_name: str = "") -> None:
        self.config_category_list.delete(0, "end")
        for index, name in enumerate(self.config_order):
            entry = self.config_entries[name]
            source = "官方" if entry["official"] else "自定义"
            state = "" if entry["enabled"] else "（已停用）"
            self.config_category_list.insert("end", f"{name}  [{source}]{state}")
            if not entry["enabled"]:
                self.config_category_list.itemconfig(index, fg=COLOR_MUTED_LIGHT)
        if select_name in self.config_order:
            index = self.config_order.index(select_name)
            self.config_category_list.selection_set(index)
            self.config_category_list.activate(index)
            self.selected_config_category = select_name
            self.refresh_config_detail()

    def on_config_category_selected(self, _event: object = None) -> None:
        selection = self.config_category_list.curselection()
        if not selection:
            return
        self.selected_config_category = self.config_order[int(selection[0])]
        self.refresh_config_detail()

    def refresh_config_detail(self) -> None:
        name = self.selected_config_category
        if name not in self.config_entries:
            return
        entry = self.config_entries[name]
        self.config_category_title.configure(text=f"{name}  ·  {'官方' if entry['official'] else '自定义'}")
        self.config_enabled_var.set(bool(entry["enabled"]))
        self.config_merge_var.set(bool(entry["merge_enabled"]))
        for widget in self.config_keyword_widgets:
            widget.destroy()
        self.config_keyword_widgets.clear()
        for index, keyword in enumerate(entry["keywords"]):  # type: ignore[union-attr]
            row = ctk.CTkFrame(
                self.keyword_scroll,
                fg_color=COLOR_SURFACE_MUTED if keyword["enabled"] else COLOR_SURFACE_ALT,
                corner_radius=12,
            )
            row.grid(row=index, column=0, sticky="ew", pady=(0, 6))
            row.grid_columnconfigure(0, weight=1)
            label = ctk.CTkLabel(
                row, text=str(keyword["text"]), anchor="w",
                text_color=COLOR_INK if keyword["enabled"] else COLOR_MUTED_LIGHT,
            )
            label.grid(row=0, column=0, sticky="ew", padx=10, pady=8)
            var = ctk.BooleanVar(value=bool(keyword["enabled"]))
            ctk.CTkSwitch(
                row, text="", width=46, variable=var, progress_color=COLOR_SUCCESS,
                command=lambda i=index, v=var: self.toggle_keyword(i, v.get()),
            ).grid(row=0, column=1, padx=8)
            if not keyword["official"]:
                ctk.CTkButton(
                    row,
                    text="删除",
                    width=58,
                    fg_color=COLOR_DANGER_SOFT,
                    text_color=COLOR_DANGER,
                    hover_color="#E8CBC5",
                    command=lambda i=index: self.delete_keyword(i),
                ).grid(row=0, column=2, padx=(0, 8))
            self.config_keyword_widgets.append(row)
        self._register_buttons_in(self.keyword_scroll)

    def update_selected_category_flags(self) -> None:
        if self.selected_config_category not in self.config_entries:
            return
        entry = self.config_entries[self.selected_config_category]
        entry["enabled"] = bool(self.config_enabled_var.get())
        entry["merge_enabled"] = bool(self.config_merge_var.get())
        self.mark_config_dirty()
        self.refresh_config_category_list(self.selected_config_category)

    def add_config_category(self) -> None:
        if self.config_new_category_frame is None or self.config_new_category_entry is None:
            return
        self.config_new_category_entry.delete(0, "end")
        self.config_new_category_frame.grid()
        self.config_new_category_entry.focus_set()

    def hide_new_config_category(self) -> None:
        if self.config_new_category_frame is not None:
            self.config_new_category_frame.grid_remove()

    def commit_new_config_category(self) -> None:
        if self.config_new_category_entry is None:
            return
        name = self.config_new_category_entry.get().strip()
        if not name or name in self.config_entries:
            self.config_status.configure(text="品类名称为空或已经存在", text_color=COLOR_DANGER)
            return
        self.config_entries[name] = {
            "official": False, "enabled": True, "merge_enabled": True, "keywords": []
        }
        self.config_order.append(name)
        self.mark_config_dirty()
        self.refresh_config_category_list(name)
        self.hide_new_config_category()

    def delete_config_category(self) -> None:
        name = self.selected_config_category
        if not name:
            return
        if bool(self.config_entries[name]["official"]):
            self.config_status.configure(text="官方品类不能删除，可使用启用开关停用", text_color=COLOR_DANGER)
            return
        del self.config_entries[name]
        self.config_order.remove(name)
        self.selected_config_category = ""
        self.mark_config_dirty()
        self.refresh_config_category_list(self.config_order[0] if self.config_order else "")

    def move_config_category(self, offset: int) -> None:
        name = self.selected_config_category
        if name not in self.config_order:
            return
        old = self.config_order.index(name)
        new = max(0, min(len(self.config_order) - 1, old + offset))
        if new == old:
            return
        self.config_order.insert(new, self.config_order.pop(old))
        self.mark_config_dirty()
        self.refresh_config_category_list(name)

    def on_category_drag_start(self, event: tk.Event) -> None:
        self.category_drag_index = self.config_category_list.nearest(event.y)

    def on_category_drag_motion(self, event: tk.Event) -> None:
        if not hasattr(self, "category_drag_index") or not self.config_order:
            return
        target = self.config_category_list.nearest(event.y)
        source = int(self.category_drag_index)
        if target == source or target < 0 or target >= len(self.config_order):
            return
        name = self.config_order.pop(source)
        self.config_order.insert(target, name)
        self.category_drag_index = target
        self.mark_config_dirty()
        self.refresh_config_category_list(name)

    def _append_keywords(self, keywords: list[str]) -> None:
        name = self.selected_config_category
        if name not in self.config_entries:
            return
        rows = self.config_entries[name]["keywords"]  # type: ignore[index]
        existing = {str(item["text"]).casefold() for item in rows}
        for keyword in keywords:
            if keyword.casefold() not in existing:
                rows.append({"text": keyword, "official": False, "enabled": True})
                existing.add(keyword.casefold())
        self.mark_config_dirty()
        self.refresh_config_detail()

    def add_single_keyword(self) -> None:
        value = self.keyword_entry.get().strip()
        if value:
            self._append_keywords([value])
            self.keyword_entry.delete(0, "end")

    def add_batch_keywords(self) -> None:
        values = parse_batch_keywords(self.keyword_batch.get("1.0", "end"))
        if values:
            self._append_keywords(values)
            self.keyword_batch.delete("1.0", "end")

    def toggle_keyword(self, index: int, enabled: bool) -> None:
        rows = self.config_entries[self.selected_config_category]["keywords"]  # type: ignore[index]
        rows[index]["enabled"] = bool(enabled)
        self.mark_config_dirty()
        self.refresh_config_detail()

    def delete_keyword(self, index: int) -> None:
        rows = self.config_entries[self.selected_config_category]["keywords"]  # type: ignore[index]
        if rows[index]["official"]:
            return
        rows.pop(index)
        self.mark_config_dirty()
        self.refresh_config_detail()

    def build_user_config_from_editor(self) -> dict[str, object]:
        categories: dict[str, object] = {}
        for name in self.config_order:
            entry = self.config_entries[name]
            keywords = entry["keywords"]  # type: ignore[assignment]
            # Retain extension fields from imported rules that the editor does not expose.
            original = self.loaded_user_config.get("categories", {}).get(name, {})
            extra = {
                key: value for key, value in original.items()
                if key not in {"enabled", "merge_enabled", "custom", "keywords", "added_keywords", "disabled_keywords"}
            }
            if entry["official"]:
                categories[name] = {
                    **extra,
                    "enabled": bool(entry["enabled"]),
                    "merge_enabled": bool(entry["merge_enabled"]),
                    "added_keywords": [item["text"] for item in keywords if not item["official"]],
                    "disabled_keywords": [item["text"] for item in keywords if not item["enabled"]] + entry.get("inactive_words", []),
                }
            else:
                categories[name] = {
                    **extra,
                    "custom": True,
                    "enabled": bool(entry["enabled"]),
                    "merge_enabled": bool(entry["merge_enabled"]),
                    "keywords": [item["text"] for item in keywords],
                    "disabled_keywords": [item["text"] for item in keywords if not item["enabled"]] + entry.get("inactive_words", []),
                }
        return {**self.loaded_user_config, "version": 1, "category_order": list(self.config_order), "categories": categories}

    def save_config_editor(self) -> bool:
        if self.loaded_revision is None or self.update_status in UPDATING:
            self.config_status.configure(text="请在更新结束后成功加载配置再保存。", text_color=COLOR_DANGER)
            return False
        official_path = self.base_dir / "config.default.yaml"
        user_path = self.base_dir / "user_config.yaml"
        try:
            official = load_raw_config(official_path)
            user = self.build_user_config_from_editor()
            effective = merge_user_config(official, user)
            validate_config(effective)
            save_user_config(user_path, user, expected_revision=self.loaded_revision)
            self.loaded_revision = config_revision(self.base_dir)
            self.loaded_user_config = user
        except (OSError, ValueError, KeyError, TypeError, ConfigError) as exc:
            self.config_status.configure(text=f"无法保存：{exc}", text_color=COLOR_DANGER)
            return False
        self.invalidate_preview()
        self.config_dirty = False
        self.config_status.configure(text=f"已保存：{user_path.name}", text_color=COLOR_SUCCESS)
        return True

    def request_config_navigation(self, callback: Callable[[], None]) -> None:
        self.pending_navigation = callback
        if self.config_guard_frame is not None:
            self.config_guard_frame.grid()
        self.config_status.configure(text="有未保存修改", text_color=COLOR_DANGER)

    def resolve_config_navigation(self, action: str) -> None:
        callback = self.pending_navigation
        if action == "save" and not self.save_config_editor():
            return
        if action == "discard":
            self.config_dirty = False
            self.config_status.configure(text="已放弃未保存修改", text_color=COLOR_MUTED)
        if action == "cancel":
            callback = None
        self.pending_navigation = None
        if self.config_guard_frame is not None:
            self.config_guard_frame.grid_remove()
        if callback is not None:
            callback()

    def confirm_discard_config_changes(self) -> bool:
        return not self.config_dirty

    def on_close(self) -> None:
        if self.update_status in {"downloading", "verifying", "preparing_install", "updater_started"}:
            self._raise_update_window()
            return
        if self.active_page == "config" and self.config_dirty:
            self.request_config_navigation(self._close_after_config_resolution)
            return
        self._close_after_config_resolution()

    def _close_after_config_resolution(self) -> None:
        self._prepare_app_close()
        self.root.destroy()

    def check_for_updates_async(self) -> None:
        if self.app_closing:
            return
        token = self._next_update_check_generation()
        threading.Thread(
            target=self._check_for_updates_worker,
            args=(token,),
            daemon=True,
        ).start()

    def _log_update_check_failure(self, exc: Exception) -> None:
        log_path = self.base_dir / UPDATE_CHECK_LOG
        checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            with log_path.open("a", encoding="utf-8") as log_file:
                log_file.write(f"[{checked_at}] 检查更新失败：{type(exc).__name__}: {exc}\n")
        except OSError:
            pass

    def _check_for_updates_worker(self, token: int) -> None:
        try:
            info = fetch_update_info_with_retry()
            self._enqueue_ui_event("check_success", token, info, False)
        except Exception as exc:
            self._log_update_check_failure(exc)
            self._enqueue_ui_event(
                "check_failure",
                token,
                f"{type(exc).__name__}: {exc}",
                False,
            )

    def open_update_window(self, start_check: bool = True) -> None:
        if self.active_page == "config" and self.config_dirty:
            self.request_config_navigation(lambda: self.open_update_window(start_check=start_check))
            return
        if self.update_window is not None and self.update_window.winfo_exists():
            self.active_page = "update"
            self.task_center.grid_remove()
            self.config_page.grid_remove()
            self.history_page.grid_remove()
            self.update_window.grid()
            self._set_navigation_colors("update")
            if self.manual_update_info is not None and self.update_status not in {
                "downloading", "verifying", "preparing_install", "updater_started"
            }:
                self._set_update_window_state(
                    "available",
                    str(getattr(self.manual_update_info, "version")),
                    list(getattr(self.manual_update_info, "notes")),
                )
            elif start_check:
                self.start_manual_update_check()
            return

        window = ctk.CTkFrame(self.body, fg_color=COLOR_CANVAS, corner_radius=0)
        self.update_window = window
        window.grid(
            row=0,
            column=1,
            sticky="nsew",
            padx=(self.current_page_padding, 0),
            pady=(10, 0),
        )
        window.grid_columnconfigure(0, weight=1)
        window.grid_rowconfigure(2, weight=1)
        self.active_page = "update"
        self.task_center.grid_remove()
        self.config_page.grid_remove()
        self.history_page.grid_remove()
        self._set_navigation_colors("update")

        heading = ctk.CTkFrame(window, fg_color="transparent")
        heading.grid(row=0, column=0, sticky="ew", padx=28, pady=(24, 12))
        heading.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            heading, text="软件更新", text_color=COLOR_INK,
            font=self._font(25, weight="bold", family=self.display_font_family),
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            heading, text=f"当前版本  v{self.version}", text_color=COLOR_MUTED,
            font=self._font(12),
        ).grid(row=0, column=1, sticky="e")

        stages = ctk.CTkFrame(window, fg_color="transparent")
        stages.grid(row=1, column=0, sticky="ew", padx=28, pady=(0, 12))
        for column in range(4):
            stages.grid_columnconfigure(column, weight=1)
        self.update_stage_labels = []
        for column, text in enumerate(self.update_stage_titles):
            label = ctk.CTkLabel(
                stages,
                text=text,
                text_color=COLOR_MUTED,
                fg_color=COLOR_SURFACE_ALT,
                corner_radius=8,
                height=28,
                font=ctk.CTkFont(size=12, weight="bold"),
            )
            label.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 4, 0))
            self.update_stage_labels.append(label)

        status_card = ctk.CTkFrame(
            window,
            fg_color=COLOR_SURFACE,
            border_color=COLOR_OUTLINE,
            border_width=4,
            corner_radius=20,
        )
        status_card.grid(row=2, column=0, sticky="nsew", padx=28, pady=(0, 16))
        status_card.grid_columnconfigure(0, weight=1)
        status_card.grid_columnconfigure(1, weight=0)
        self.update_status_label = ctk.CTkLabel(
            status_card,
            text="",
            text_color=COLOR_INK_SOFT,
            justify="left",
            anchor="nw",
            wraplength=440,
            font=ctk.CTkFont(size=13),
        )
        self.update_status_label.grid(row=0, column=0, columnspan=2, sticky="ew", padx=22, pady=(18, 10))
        self.update_progress_bar = ctk.CTkProgressBar(
            status_card,
            height=12,
            progress_color=COLOR_ACCENT,
            fg_color=COLOR_SURFACE_ALT,
        )
        self.update_progress_bar.grid(row=1, column=0, sticky="ew", padx=(22, 10), pady=(0, 8))
        self.update_progress_bar.set(0)
        self.update_percent_label = ctk.CTkLabel(
            status_card, text="0%", width=54, anchor="e",
            text_color=COLOR_INK, font=self._font(13, weight="bold"),
        )
        self.update_percent_label.grid(row=1, column=1, sticky="e", padx=(0, 22), pady=(0, 8))

        metrics = ctk.CTkFrame(status_card, fg_color=COLOR_SURFACE_MUTED, corner_radius=12)
        metrics.grid(row=2, column=0, columnspan=2, sticky="ew", padx=22, pady=(0, 16))
        for column in range(3):
            metrics.grid_columnconfigure(column, weight=1)
        self.update_downloaded_label = self._build_update_metric(metrics, 0, "已下载", "0 B")
        self.update_speed_label = self._build_update_metric(metrics, 1, "平均速度", "0 B/s")
        self.update_remaining_label = self._build_update_metric(metrics, 2, "剩余时间", "计算中")

        self.update_action_button = ctk.CTkButton(
            window,
            text="正在检查…",
            state="disabled",
            command=self.start_manual_update_check,
            height=42,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            corner_radius=11,
            font=self._font(14, weight="bold"),
        )
        self.update_action_button.grid(row=3, column=0, sticky="ew", padx=28, pady=(0, 26))
        self._register_button_motion(self.update_action_button)
        if self.manual_update_info is not None:
            self._set_update_window_state(
                "available",
                str(getattr(self.manual_update_info, "version")),
                list(getattr(self.manual_update_info, "notes")),
            )
        elif start_check:
            self.start_manual_update_check()

    def _build_update_metric(
        self,
        parent: ctk.CTkFrame,
        column: int,
        title: str,
        value: str,
    ) -> ctk.CTkLabel:
        cell = ctk.CTkFrame(parent, fg_color="transparent")
        cell.grid(row=0, column=column, sticky="ew", padx=10, pady=10)
        ctk.CTkLabel(
            cell, text=title, text_color=COLOR_MUTED, font=self._font(11),
        ).pack(anchor="w")
        label = ctk.CTkLabel(
            cell, text=value, text_color=COLOR_INK_SOFT,
            font=ctk.CTkFont(size=12, weight="bold"),
        )
        label.pack(anchor="w", pady=(2, 0))
        return label

    def _raise_update_window(self) -> None:
        if self._update_window_is_open():
            self.open_update_window(start_check=False)

    def close_update_window(self) -> None:
        if not can_close_update_window(self.update_status):  # type: ignore[arg-type]
            self._raise_update_window()
            return
        self.show_task_page()

    def _update_window_is_open(self) -> bool:
        return self.update_window is not None and bool(self.update_window.winfo_exists())

    def _set_update_window_state(
        self,
        status: str,
        latest_version: str = "",
        notes: list[str] | None = None,
        error: str = "",
    ) -> None:
        self._set_update_status(status)
        self._set_button_state(self.config_nav_button, "disabled" if status in UPDATING else "normal")
        if latest_version:
            self.update_latest_version = latest_version
        if not self._update_window_is_open() or self.update_status_label is None or self.update_action_button is None:
            return
        self.update_status_label.configure(
            text=build_update_status_text(  # type: ignore[arg-type]
                status,
                self.version,
                latest_version,
                notes,
                error,
            )
        )
        self._update_stage_colors(status)
        if status == "checking":
            self._configure_update_action("正在检查…", False, lambda: None)
        elif status == "available":
            label = "立即更新" if getattr(sys, "frozen", False) else "仅下载新版"
            self._configure_update_action(label, True, self.start_update_download)
        elif status in {"downloading", "verifying"}:
            self._configure_update_action("停止更新", True, self.stop_update_download)
        elif status in {"preparing_install", "updater_started"}:
            self._configure_update_action("正在安装…", False, lambda: None)
        elif status in {"cancelled", "failed"}:
            self._configure_update_action("重新开始更新", True, self.start_update_download)
        else:
            self._configure_update_action("重新检查", True, self.start_manual_update_check)

    def _configure_update_action(
        self,
        text: str,
        enabled: bool,
        command: Callable[[], None],
    ) -> None:
        if self.update_action_button is None:
            return
        if enabled:
            self._set_button_state(self.update_action_button, "normal")
            self.update_action_button.configure(text=text, command=command)
        else:
            self.update_action_button.configure(text=text, command=command)
            self._set_button_state(self.update_action_button, "disabled")

    def _update_stage_colors(self, status: str) -> None:
        current_by_status = {
            "checking": 0,
            "downloading": 0,
            "verifying": 1,
            "preparing_install": 2,
            "updater_started": 3,
        }
        current = current_by_status.get(status)
        for index, label in enumerate(self.update_stage_labels):
            if current is not None and index < current:
                prefix = "✓"
                color = COLOR_SUCCESS
                background = COLOR_SUCCESS_SOFT
            elif current is not None and index == current:
                prefix = "●"
                color = COLOR_ACCENT
                background = COLOR_ACCENT_SOFT
            else:
                prefix = "○"
                color = COLOR_MUTED
                background = COLOR_SURFACE_ALT
            label.configure(
                text=f"{prefix}  {self.update_stage_titles[index]}",
                text_color=color,
                fg_color=background,
            )
        self._start_update_stage_pulse(current)

    def _start_update_stage_pulse(self, current: int | None) -> None:
        if self.update_stage_pulse_after_id is not None:
            try:
                self.root.after_cancel(self.update_stage_pulse_after_id)
            except tk.TclError:
                pass
            self.update_stage_pulse_after_id = None
        self.update_stage_pulse_on = False
        if current is None or current >= len(self.update_stage_labels):
            return

        def pulse() -> None:
            if self.app_closing or current >= len(self.update_stage_labels):
                self.update_stage_pulse_after_id = None
                return
            self.update_stage_pulse_on = not self.update_stage_pulse_on
            self.update_stage_labels[current].configure(
                fg_color=COLOR_SURFACE_ALT if self.update_stage_pulse_on else COLOR_ACCENT_SOFT
            )
            self.update_stage_pulse_after_id = self.root.after(560, pulse)

        self.update_stage_pulse_after_id = self.root.after(560, pulse)

    def _receive_update_progress(self, progress: DownloadProgress) -> None:
        self._enqueue_ui_event("download_progress", progress)

    def _enqueue_ui_event(self, kind: str, *payload: object) -> None:
        if not self.app_closing:
            self.ui_event_queue.put((kind, payload))

    def _ensure_ui_poll(self) -> None:
        if self.app_closing or self.ui_poll_after_id is not None:
            return
        self.ui_poll_after_id = self.root.after(250, self._poll_ui_events)

    def _poll_ui_events(self) -> None:
        scheduled_id = self.ui_poll_after_id
        self.ui_poll_after_id = None
        if scheduled_id is not None:
            try:
                self.root.after_cancel(scheduled_id)
            except tk.TclError:
                pass
        if self.app_closing:
            self._discard_ui_events()
            return
        while True:
            try:
                kind, payload = self.ui_event_queue.get_nowait()
            except queue.Empty:
                break
            self._handle_ui_event(kind, payload)
            if self.app_closing:
                self._discard_ui_events()
                return
        self._ensure_ui_poll()

    def _discard_ui_events(self) -> None:
        while True:
            try:
                self.ui_event_queue.get_nowait()
            except queue.Empty:
                return

    def _handle_ui_event(self, kind: str, payload: tuple[object, ...]) -> None:
        if kind == "check_success":
            token, info, manual = payload
            self._handle_check_success(int(token), info, bool(manual))
        elif kind == "check_failure":
            token, message, manual = payload
            self._handle_check_failure(int(token), str(message), bool(manual))
        elif kind == "download_progress":
            self._handle_download_progress(payload[0])  # type: ignore[arg-type]
        elif kind == "render_preparing":
            self._set_update_window_state("preparing_install", str(payload[0]))
        elif kind == "download_cancelled":
            self._finish_update_cancelled()
        elif kind == "download_failed":
            self._finish_update_failed(str(payload[0]))
        elif kind == "source_downloaded":
            package = Path(str(payload[0]))
            self._release_update_lock()
            self._set_update_window_state("downloaded", str(payload[1]))
            if self.update_status_label is not None:
                self.update_status_label.configure(text=f"已下载并校验。源码模式不替换当前文件。\n{package}")
                self._configure_update_action("打开下载目录", True, lambda: os.startfile(package.parent))
        elif kind == "updater_started":
            self._finish_updater_started(str(payload[0]))
        elif kind == "operation_progress":
            raw = payload[0]
            if isinstance(raw, OperationProgress):
                progress = raw
            elif isinstance(raw, dict):
                progress = OperationProgress(
                    phase=str(raw.get("phase", "")),
                    current=raw.get("current") if isinstance(raw.get("current"), int) else None,
                    total=raw.get("total") if isinstance(raw.get("total"), int) else None,
                    message=str(raw.get("message", "")),
                    status=str(raw.get("status", "running")),
                )
            else:
                return
            if progress.report_path is not None:
                self.report_attempted = True
                self.last_report_path = Path(progress.report_path) if progress.report_path else None
            self.render_operation_progress(progress)
        elif kind == "operation_output":
            self.append_operation_output(str(payload[0]))
        elif kind == "plan_ready":
            generation, settings, plan, confirm_undo = payload
            self._accept_plan(generation, settings, plan, confirm_undo)
        elif kind == "preview_failure":
            self._finish_preview_failure(str(payload[0]))
        elif kind == "operation_finished":
            return_code = int(payload[0])
            structured_status = str(payload[1]) if len(payload) > 1 else ""
            self._finish_background_operation(return_code, structured_status)

    def _handle_download_progress(self, progress: DownloadProgress) -> None:
        now = time.monotonic()
        phase_changed = progress.phase != self.last_progress_phase
        if phase_changed or now - self.last_progress_refresh >= 1.0:
            self._render_update_progress(progress)
            self.last_progress_phase = progress.phase
            self.last_progress_refresh = now

    def _render_update_progress(self, progress: DownloadProgress) -> None:
        if progress.phase == "downloading" and self.update_status != "downloading":
            self._set_update_window_state("downloading", self.update_latest_version)
        elif progress.phase in {"verifying", "verified"} and self.update_status == "downloading":
            self._set_update_window_state("verifying", self.update_latest_version)
        text = build_update_progress_text(progress)
        if self.update_progress_bar is not None:
            self.update_progress_bar.stop()
            self.update_progress_bar.configure(mode="indeterminate" if text.indeterminate else "determinate")
            if text.indeterminate:
                self.update_progress_bar.start()
            else:
                self._animate_progress_value(
                    self.update_progress_bar,
                    text.value,
                    "update_progress_animation",
                )
        if self.update_percent_label is not None:
            self.update_percent_label.configure(text=text.percent)
        if self.update_downloaded_label is not None:
            self.update_downloaded_label.configure(text=text.downloaded)
        if self.update_speed_label is not None:
            self.update_speed_label.configure(text=text.speed)
        if self.update_remaining_label is not None:
            self.update_remaining_label.configure(text=text.remaining)

    def start_manual_update_check(self) -> None:
        if self.app_closing:
            return
        if self.update_status in {"downloading", "verifying", "preparing_install", "updater_started"}:
            return
        if self.manual_update_check_running:
            return
        self.manual_update_check_running = True
        self.manual_update_info = None
        self._set_update_window_state("checking")
        token = self._next_update_check_generation()
        self.manual_update_check_token = token
        threading.Thread(
            target=self._manual_update_check_worker,
            args=(token,),
            daemon=True,
        ).start()

    def _manual_update_check_worker(self, token: int) -> None:
        try:
            info = fetch_update_info_with_retry()
            self._enqueue_ui_event("check_success", token, info, True)
        except Exception as exc:
            self._log_update_check_failure(exc)
            message = f"{type(exc).__name__}: {exc}"
            self._enqueue_ui_event("check_failure", token, message, True)

    def _next_update_check_generation(self) -> int:
        with self.update_state_lock:
            self.update_check_generation += 1
            return self.update_check_generation

    def _check_result_is_current(self, token: int) -> bool:
        with self.update_state_lock:
            return (
                token == self.update_check_generation
                and self.update_status
                not in {"downloading", "verifying", "preparing_install", "updater_started"}
            )

    def _handle_check_success(self, token: int, info: object, manual: bool) -> None:
        superseded_manual = self._complete_manual_check_request(token)
        if not self._check_result_is_current(token):
            return
        if manual and not self._update_window_is_open():
            return
        if manual:
            self._finish_manual_update_check(info)
        elif is_newer_version(str(getattr(info, "version")), self.version):
            self.offer_update(info)
        elif (
            self._update_window_is_open()
            and (superseded_manual or self.update_status == "checking")
        ):
            self._finish_manual_update_check(info)

    def _handle_check_failure(self, token: int, message: str, manual: bool) -> None:
        superseded_manual = self._complete_manual_check_request(token)
        if not self._check_result_is_current(token):
            return
        if manual and not self._update_window_is_open():
            return
        self.manual_update_info = None
        if manual:
            self._finish_manual_update_check_failure(message)
        elif (
            self._update_window_is_open()
            and (superseded_manual or self.update_status == "checking")
        ):
            self._finish_manual_update_check_failure(message)

    def _complete_manual_check_request(self, completed_token: int) -> bool:
        with self.update_state_lock:
            manual_token = self.manual_update_check_token
            if manual_token is None or completed_token < manual_token:
                return False
            self.manual_update_check_token = None
            self.manual_update_check_running = False
            return True

    def _finish_manual_update_check(self, info: object) -> None:
        self.manual_update_check_running = False
        if self.update_status in {"downloading", "verifying", "preparing_install", "updater_started"}:
            return
        latest_version = str(getattr(info, "version"))
        if is_newer_version(latest_version, self.version):
            self.manual_update_info = info
            self._set_update_window_state(
                "available",
                latest_version,
                list(getattr(info, "notes")),
            )
        else:
            self._set_update_window_state("latest", latest_version)

    def _finish_manual_update_check_failure(self, message: str) -> None:
        self.manual_update_check_running = False
        if self.update_status in {"downloading", "verifying", "preparing_install", "updater_started"}:
            return
        self._set_update_window_state("failed", error=message)

    def start_manual_update(self) -> None:
        self.start_update_download()

    def start_update_download(self) -> None:
        if self.config_dirty:
            self.request_config_navigation(self.start_update_download)
            return
        info = self.manual_update_info
        if info is None:
            self.start_manual_update_check()
            return
        if not self.operation_gate.begin_update():
            self._set_update_window_state(
                "failed",
                error="整理任务或其他更新正在运行，请等待完成后再试。",
            )
            return
        self._next_update_check_generation()
        self.manual_update_check_running = False
        self.manual_update_check_token = None
        self.update_cancel_event = threading.Event()
        self._discard_ui_events()
        self.last_progress_phase = ""
        self.last_progress_refresh = 0.0
        self._reset_update_progress_display()
        self._set_update_window_state("downloading", str(getattr(info, "version")))
        self._raise_update_window()
        threading.Thread(
            target=self._download_and_start_update,
            args=(info,),
            daemon=True,
        ).start()

    def stop_update_download(self) -> None:
        with self.update_state_lock:
            cancellable = self.update_status in {"downloading", "verifying"}
            cancel_event = self.update_cancel_event
        if cancellable and cancel_event is not None:
            cancel_event.set()
        if cancellable and self.update_action_button is not None:
            self.update_action_button.configure(text="正在停止…", state="disabled")

    def offer_update(self, info: object) -> None:
        if self.update_status in {"downloading", "verifying", "preparing_install", "updater_started"}:
            return
        self.manual_update_check_running = False
        self.manual_update_info = info
        self.update_latest_version = str(getattr(info, "version"))
        self._set_update_status("available")
        self.update_nav_button.configure(text=f"软件更新\n发现 v{self.update_latest_version}")
        if self._update_window_is_open():
            self._set_update_window_state(
                "available",
                self.update_latest_version,
                list(getattr(info, "notes")),
            )
        if self.active_page == "tasks":
            self.show_feedback(f"发现新版本 v{self.update_latest_version}，可在“软件更新”页面查看。", "info")

    def _reset_update_progress_display(self) -> None:
        animation_id = getattr(self, "update_progress_animation", None)
        if animation_id is not None:
            try:
                self.root.after_cancel(animation_id)
            except tk.TclError:
                pass
            self.update_progress_animation = None
        if self.update_progress_bar is not None:
            self.update_progress_bar.stop()
            self.update_progress_bar.configure(mode="determinate")
            self.update_progress_bar.set(0)
        if self.update_percent_label is not None:
            self.update_percent_label.configure(text="0%")
        if self.update_downloaded_label is not None:
            self.update_downloaded_label.configure(text="0 B")
        if self.update_speed_label is not None:
            self.update_speed_label.configure(text="0 B/s")
        if self.update_remaining_label is not None:
            self.update_remaining_label.configure(text="计算中")

    def _show_update_overlay(self) -> None:
        self._raise_update_window()

    def _release_update_lock(self) -> None:
        self.update_cancel_event = None
        self.operation_gate.end_update()

    def _acquire_update_modal(self) -> None:
        self._raise_update_window()

    def _release_update_modal(self) -> None:
        return

    def _set_update_status(self, status: str) -> None:
        with self.update_state_lock:
            self.update_status = status

    def _download_and_start_update(self, info: object) -> None:
        try:
            package = download_update(  # type: ignore[arg-type]
                info,
                cancel_event=self.update_cancel_event,
                progress_callback=self._receive_update_progress,
            )
            latest_version = str(getattr(info, "version"))
            if not getattr(sys, "frozen", False):
                self._enqueue_ui_event("source_downloaded", package, latest_version)
                return
            self._set_update_status("preparing_install")
            self._enqueue_ui_event("render_preparing", latest_version)
            if not os.access(self.base_dir, os.W_OK):
                raise PermissionError(f"安装目录不可写：{self.base_dir}")
            updater_exe = self.base_dir / "updater.exe"
            if not updater_exe.is_file():
                raise FileNotFoundError("缺少更新器 updater.exe，未安装更新。")
            restart = Path(sys.executable)
            temporary_updater = package.parent / "updater.exe"
            shutil.copy2(updater_exe, temporary_updater)
            command = [str(temporary_updater)]
            command.extend([
                "--package", str(package),
                "--install-dir", str(self.base_dir),
                "--parent-pid", str(os.getpid()),
                "--restart", str(restart),
            ])
            # The copied updater must not inherit the running one-file app's extraction directory.
            subprocess.Popen(command, cwd=package.parent, env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self._enqueue_ui_event("updater_started", latest_version)
        except UpdateCancelled:
            self._enqueue_ui_event("download_cancelled")
        except Exception as exc:
            self._enqueue_ui_event("download_failed", str(exc))

    def _finish_update_cancelled(self) -> None:
        self._release_update_lock()
        self._set_update_window_state("cancelled", self.update_latest_version)
        if self.update_status_label is not None:
            self.update_status_label.configure(text="更新已停止，未修改任何程序文件")

    def _finish_update_failed(self, message: str) -> None:
        self._release_update_lock()
        self._set_update_window_state(
            "failed",
            self.update_latest_version,
            error=f"更新失败：{message}",
        )

    def _finish_updater_started(self, latest_version: str) -> None:
        self._set_update_window_state("updater_started", latest_version)
        if self.config_dirty:
            self._set_update_window_state("failed", error="仍有未保存的配置，请处理后重新更新。")
            self._release_update_lock()
            return
        self._prepare_app_close()
        self.root.after(100, self.root.destroy)

    def _prepare_app_close(self) -> None:
        self.app_closing = True
        self._next_update_check_generation()
        if self.ui_poll_after_id is not None:
            try:
                self.root.after_cancel(self.ui_poll_after_id)
            except tk.TclError:
                pass
            self.ui_poll_after_id = None
        animation_ids = [
            self.preview_batch_after_id,
            self.operation_spinner_after_id,
            self.toast_after_id,
            self.toast_animation_after_id,
            self.resize_after_id,
            self.layout_animation_after_id,
            self.update_stage_pulse_after_id,
            getattr(self, "operation_progress_animation", None),
            getattr(self, "update_progress_animation", None),
            *self.accordion_after_ids.values(),
        ]
        for after_id in animation_ids:
            if after_id is None:
                continue
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
        self.preview_batch_after_id = None
        self.operation_spinner_after_id = None
        self.toast_after_id = None
        self.toast_animation_after_id = None
        self.resize_after_id = None
        self.layout_animation_after_id = None
        self.update_stage_pulse_after_id = None
        self.accordion_after_ids.clear()
        self._discard_ui_events()

    def _add_path_card(
        self,
        parent: ctk.CTkFrame,
        row: int,
        label: str,
        variable: ctk.StringVar,
        browse_command: object,
        hint: str,
    ) -> None:
        shell = ctk.CTkFrame(
            parent,
            fg_color=COLOR_OUTLINE,
            corner_radius=20,
        )
        shell.grid(row=row, column=0, sticky="ew", pady=(0, 14))
        shell.grid_columnconfigure(0, weight=1)
        card = ctk.CTkFrame(
            shell,
            fg_color=COLOR_SURFACE,
            corner_radius=16,
        )
        card.grid(row=0, column=0, sticky="ew", padx=4, pady=4)
        card.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(12, 6))
        top.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            top,
            text=label,
            text_color=COLOR_INK_SOFT,
            font=self._font(12, weight="bold"),
        ).grid(row=0, column=0, sticky="w")
        status = ctk.CTkLabel(top, text="", text_color=COLOR_MUTED, font=self._font(11))
        status.grid(row=0, column=1, sticky="e")
        self.path_status_labels[label] = status

        entry = ctk.CTkEntry(
            card,
            textvariable=variable,
            height=40,
            border_color=COLOR_OUTLINE,
            fg_color=COLOR_SURFACE_MUTED,
            text_color=COLOR_INK,
            corner_radius=10,
            font=self._font(12),
        )
        entry.grid(row=1, column=0, sticky="ew", padx=(14, 8), pady=(0, 10))
        self.operation_controls.append(entry)
        if browse_command is not None:
            browse_button = ctk.CTkButton(
                card,
                text="选择",
                command=browse_command,
                width=74,
                height=38,
                fg_color=COLOR_INK,
                hover_color=COLOR_NAV_HOVER,
                corner_radius=10,
                font=self._font(12, weight="bold"),
            )
            browse_button.grid(row=1, column=1, sticky="e", padx=(0, 14), pady=(0, 10))
            self.operation_controls.append(browse_button)
        ctk.CTkLabel(
            card,
            text=hint,
            text_color=COLOR_MUTED,
            font=self._font(11),
        ).grid(row=2, column=0, columnspan=2, sticky="w", padx=14, pady=(0, 12))

    def _build_options_area(self, parent: ctk.CTkFrame) -> None:
        ctk.CTkLabel(
            parent,
            text="模式说明",
            text_color=COLOR_INK,
            font=self._font(17, weight="bold", family=self.display_font_family),
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(18, 8))
        self.mode_help = ctk.CTkLabel(
            parent,
            text="",
            text_color=COLOR_INK_SOFT,
            justify="left",
            wraplength=260,
        )
        self.mode_help.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 18))

        ctk.CTkLabel(
            parent,
            text="选项",
            text_color=COLOR_INK,
            font=self._font(15, weight="bold"),
        ).grid(row=2, column=0, sticky="w", padx=16, pady=(0, 8))
        self.archive_check = ctk.CTkCheckBox(
            parent,
            text="整理完成后压缩最终文件夹",
            variable=self.use_archive,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
        )
        self.archive_check.grid(row=3, column=0, sticky="w", padx=16, pady=(0, 10))
        ctk.CTkCheckBox(
            parent,
            text="处理完成后打开结果目录",
            variable=self.open_result_folder,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
        ).grid(row=4, column=0, sticky="w", padx=16, pady=(0, 18))

        ctk.CTkLabel(
            parent,
            text="设置",
            text_color=COLOR_INK,
            font=self._font(15, weight="bold"),
        ).grid(row=5, column=0, sticky="w", padx=16, pady=(0, 8))
        ctk.CTkLabel(
            parent,
            text="保存设置只记录路径和启动选项，不保存客户文件内容。",
            text_color=COLOR_MUTED,
            justify="left",
            wraplength=260,
        ).grid(row=6, column=0, sticky="ew", padx=16, pady=(0, 12))
        ctk.CTkButton(
            parent,
            text="保存设置",
            command=self.save_settings,
            fg_color=COLOR_INK,
            hover_color=COLOR_NAV_HOVER,
            corner_radius=10,
        ).grid(row=7, column=0, sticky="ew", padx=16, pady=(0, 8))
        ctk.CTkButton(
            parent,
            text="清空设置",
            command=self.clear_settings,
            fg_color=COLOR_SURFACE_MUTED,
            text_color=COLOR_INK,
            border_width=0,
            hover_color=COLOR_SURFACE_ALT,
            corner_radius=10,
        ).grid(row=8, column=0, sticky="ew", padx=16)

    def _build_command_area(self, parent: ctk.CTkFrame) -> None:
        shell = ctk.CTkFrame(
            parent,
            fg_color=COLOR_OUTLINE,
            corner_radius=22,
        )
        shell.grid(row=4, column=0, sticky="nsew")
        shell.grid_columnconfigure(0, weight=1)
        shell.grid_rowconfigure(0, weight=1)
        card = ctk.CTkFrame(
            shell,
            fg_color=COLOR_SURFACE,
            corner_radius=18,
        )
        card.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        card.grid_columnconfigure(0, weight=1)
        card.grid_rowconfigure(1, weight=0)
        card.grid_rowconfigure(4, weight=1)
        parent.grid_rowconfigure(4, weight=1)
        ctk.CTkLabel(
            card,
            text="命令与扫描预览",
            text_color=COLOR_INK,
            font=self._font(17, weight="bold", family=self.display_font_family),
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(14, 8))
        self.command_preview = ctk.CTkTextbox(
            card,
            height=140,
            wrap="word",
            fg_color=COLOR_CODE,
            text_color=COLOR_NAV_TEXT,
            border_width=0,
            corner_radius=12,
            font=self._font(12, family=self.mono_font_family),
        )
        self.command_preview.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 8))
        self.bind_textbox_mousewheel(self.command_preview)
        ctk.CTkLabel(
            card,
            text="普通预览和复制命令不带 --yes；只有确认执行或撤销后才追加。",
            text_color=COLOR_MUTED,
            font=self._font(11),
        ).grid(row=2, column=0, sticky="w", padx=14, pady=(0, 8))

        ctk.CTkLabel(
            card,
            text="文件夹计划",
            text_color=COLOR_INK,
            font=self._font(14, weight="bold"),
        ).grid(row=3, column=0, sticky="w", padx=14, pady=(0, 8))
        table_frame = tk.Frame(card, bg=COLOR_SURFACE)
        table_frame.grid(row=4, column=0, sticky="nsew", padx=14, pady=(0, 14))
        columns = (
            "序号",
            "原文件夹",
            "识别日期",
            "识别品类",
            "命中关键词",
            "单量",
            "数量",
            "动作",
            "目标名称",
            "状态",
            "原因",
        )
        self.preview_table = ttk.Treeview(table_frame, columns=columns, show="headings", height=10)
        y_scroll = ttk.Scrollbar(table_frame, orient="vertical", command=self.preview_table.yview)
        x_scroll = ttk.Scrollbar(table_frame, orient="horizontal", command=self.preview_table.xview)
        self.preview_table.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.preview_table.bind("<MouseWheel>", self.on_preview_table_mousewheel)
        self.preview_table.bind("<Button-4>", self.on_preview_table_scroll_up)
        self.preview_table.bind("<Button-5>", self.on_preview_table_scroll_down)
        self.preview_table.bind("<Button-1>", self.on_preview_table_click, add="+")
        for column in columns:
            self.preview_table.heading(column, text=column)
            self.preview_table.column(
                column,
                width=PREVIEW_COLUMN_WIDTHS[column],
                minwidth=45,
                stretch=False,
            )
        self.preview_table.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        table_frame.grid_columnconfigure(0, weight=1)
        table_frame.grid_rowconfigure(0, weight=1)

    def on_scroll_frame_configure(self, _event: tk.Event) -> None:
        if self.main_canvas is not None:
            self.main_canvas.configure(scrollregion=self.main_canvas.bbox("all"))

    def on_main_canvas_configure(self, event: tk.Event) -> None:
        if self.main_canvas is not None and self.scroll_window_id is not None:
            self.main_canvas.itemconfigure(self.scroll_window_id, width=event.width)

    def set_main_scroll_active(self, active: bool) -> None:
        self.main_scroll_active = active

    def is_pointer_in_main_scroll(self) -> bool:
        if self.scroll_container is None:
            return False
        pointer_x = self.scroll_container.winfo_pointerx()
        pointer_y = self.scroll_container.winfo_pointery()
        left = self.scroll_container.winfo_rootx()
        top = self.scroll_container.winfo_rooty()
        right = left + self.scroll_container.winfo_width()
        bottom = top + self.scroll_container.winfo_height()
        return left <= pointer_x <= right and top <= pointer_y <= bottom

    def on_main_mousewheel(self, event: tk.Event) -> None:
        if self.main_canvas is None or not self.is_pointer_in_main_scroll():
            return
        units = wheel_delta_to_units(int(event.delta))
        if units:
            self.main_canvas.yview_scroll(units, "units")

    def on_linux_scroll_up(self, _event: tk.Event) -> None:
        if self.main_canvas is not None and self.is_pointer_in_main_scroll():
            self.main_canvas.yview_scroll(-1, "units")

    def on_linux_scroll_down(self, _event: tk.Event) -> None:
        if self.main_canvas is not None and self.is_pointer_in_main_scroll():
            self.main_canvas.yview_scroll(1, "units")

    def on_preview_table_mousewheel(self, event: tk.Event) -> str:
        if self.preview_table is not None:
            units = wheel_delta_to_units(int(event.delta))
            if units:
                self.preview_table.yview_scroll(units, "units")
        return "break"

    def on_preview_table_scroll_up(self, _event: tk.Event) -> str:
        if self.preview_table is not None:
            self.preview_table.yview_scroll(-1, "units")
        return "break"

    def on_preview_table_scroll_down(self, _event: tk.Event) -> str:
        if self.preview_table is not None:
            self.preview_table.yview_scroll(1, "units")
        return "break"

    def on_preview_table_click(self, event: tk.Event) -> None:
        if self.preview_table is None:
            return
        if self.preview_table.identify_region(event.x, event.y) != "cell":
            return
        column_id = self.preview_table.identify_column(event.x)
        if not column_id:
            return
        try:
            column_index = int(column_id.removeprefix("#")) - 1
            if column_index < 0:
                return
            column = str(self.preview_table["columns"][column_index])
        except (ValueError, IndexError):
            return
        self.toggle_preview_column_width(column)

    def preview_table_font(self) -> tkfont.Font:
        font_spec = ttk.Style(self.root).lookup("Treeview", "font") or "TkDefaultFont"
        if isinstance(font_spec, str):
            try:
                return tkfont.nametofont(font_spec)
            except tk.TclError:
                pass
        return tkfont.Font(root=self.root, font=font_spec)

    def preview_column_measured_widths(self, column: str) -> list[int]:
        if self.preview_table is None:
            return []
        try:
            column_index = list(self.preview_table["columns"]).index(column)
        except ValueError:
            return []
        heading_text = str(self.preview_table.heading(column, "text"))
        texts = [heading_text]
        for item_id in self.preview_table.get_children():
            values = self.preview_table.item(item_id, "values")
            if column_index < len(values):
                texts.append(str(values[column_index]))
        font = self.preview_table_font()
        return [font.measure(text) for text in texts]

    def toggle_preview_column_width(self, column: str) -> None:
        if self.preview_table is None or column not in PREVIEW_COLUMN_WIDTHS:
            return
        self.preview_expanded_columns = toggle_preview_column(
            self.preview_expanded_columns,
            column,
        )
        if column in self.preview_expanded_columns:
            width = preview_expanded_width(
                PREVIEW_COLUMN_WIDTHS[column],
                self.preview_column_measured_widths(column),
            )
        else:
            width = PREVIEW_COLUMN_WIDTHS[column]
        self.preview_table.column(column, width=width, stretch=False)

    def reset_preview_column_widths(self) -> None:
        self.preview_expanded_columns.clear()
        if self.preview_table is None:
            return
        for column, width in PREVIEW_COLUMN_WIDTHS.items():
            self.preview_table.column(column, width=width, stretch=False)

    def bind_textbox_mousewheel(self, textbox: ctk.CTkTextbox) -> None:
        inner = getattr(textbox, "_textbox", None)
        target = inner if inner is not None else textbox
        target.bind("<MouseWheel>", lambda event: self.on_textbox_mousewheel(textbox, event))
        target.bind("<Button-4>", lambda _event: self.on_textbox_scroll(textbox, -1))
        target.bind("<Button-5>", lambda _event: self.on_textbox_scroll(textbox, 1))

    def on_textbox_mousewheel(self, textbox: ctk.CTkTextbox, event: tk.Event) -> str:
        units = wheel_delta_to_units(int(event.delta))
        if units:
            textbox.yview_scroll(units, "units")
        return "break"

    def on_textbox_scroll(self, textbox: ctk.CTkTextbox, units: int) -> str:
        textbox.yview_scroll(units, "units")
        return "break"

    def _build_action_bar(self, parent: ctk.CTkFrame) -> None:
        bar = ctk.CTkFrame(
            parent,
            fg_color=COLOR_SURFACE,
            corner_radius=22,
            border_color=COLOR_OUTLINE,
            border_width=4,
        )
        self.action_bar = bar
        bar.grid(row=1, column=0, sticky="ew", padx=18, pady=(0, 18))
        bar.grid_columnconfigure(0, weight=1)
        bar.grid_columnconfigure(8, weight=1)
        ctk.CTkButton(
            bar,
            text="扫描预览",
            command=self.scan_preview,
            fg_color=COLOR_INK,
            hover_color=COLOR_NAV_HOVER,
            corner_radius=11,
            height=40,
            width=112,
        ).grid(row=0, column=1, padx=(0, 10), pady=14)
        ctk.CTkButton(
            bar,
            text="打开报告",
            command=self.open_report,
            fg_color=COLOR_SURFACE_MUTED,
            text_color=COLOR_INK,
            border_width=0,
            hover_color=COLOR_SURFACE_ALT,
            corner_radius=11,
            height=40,
            width=104,
        ).grid(row=0, column=2, padx=(0, 10), pady=12)
        ctk.CTkButton(
            bar,
            text="预览撤销",
            command=self.preview_undo,
            fg_color=COLOR_SURFACE_MUTED,
            text_color=COLOR_INK,
            border_width=0,
            hover_color=COLOR_SURFACE_ALT,
            corner_radius=11,
            height=40,
            width=104,
        ).grid(row=0, column=3, padx=(0, 10), pady=12)
        ctk.CTkButton(
            bar,
            text="撤销上次整理",
            command=self.run_undo_last,
            fg_color=COLOR_DANGER_SOFT,
            text_color=COLOR_DANGER,
            border_width=0,
            hover_color="#E8CBC5",
            corner_radius=11,
            height=40,
            width=132,
        ).grid(row=0, column=4, padx=(0, 10), pady=12)
        ctk.CTkButton(
            bar,
            text="生成命令",
            command=self.generate_command,
            fg_color=COLOR_SURFACE_MUTED,
            text_color=COLOR_INK,
            border_width=0,
            hover_color=COLOR_SURFACE_ALT,
            corner_radius=11,
            height=40,
            width=104,
        ).grid(row=0, column=5, padx=(0, 10), pady=12)
        ctk.CTkButton(
            bar,
            text="复制命令",
            command=self.copy_command,
            fg_color=COLOR_SURFACE_MUTED,
            text_color=COLOR_INK,
            border_width=0,
            hover_color=COLOR_SURFACE_ALT,
            corner_radius=11,
            height=40,
            width=104,
        ).grid(row=0, column=6, padx=(0, 10), pady=12)
        ctk.CTkButton(
            bar,
            text="确认并运行",
            command=self.run_in_powershell,
            fg_color=COLOR_ACCENT,
            hover_color=COLOR_ACCENT_HOVER,
            corner_radius=11,
            height=40,
            font=self._font(13, weight="bold"),
            width=136,
        ).grid(row=0, column=7, pady=12)

    def on_mode_changed(self, *_args: object) -> None:
        mode = self.run_mode.get()
        self._set_navigation_colors(self.active_page)

        if mode == "apply":
            self.workspace_mode.set("整理")
            self.mode_badge.configure(text="执行整理", fg_color=COLOR_ACCENT_SOFT, text_color=COLOR_DANGER)
            self.safety_status.configure(
                text=build_safety_status_text(mode, self.use_archive.get()),
                text_color=COLOR_ACCENT_SOFT,
            )
            self.mode_description.configure(text="请先扫描，在运行选项中勾选已查看预览，再确认本次整理。")
            if self.archive_check is not None:
                self.archive_check.configure(state="normal")
        elif mode == "undo-last":
            self.use_archive.set(False)
            self.mode_badge.configure(text="撤销上次", fg_color=COLOR_DANGER_SOFT, text_color=COLOR_DANGER)
            self.safety_status.configure(text=build_safety_status_text(mode, False), text_color=COLOR_ACCENT_SOFT)
            self.mode_description.configure(text="撤销只根据 organizer_run_log.json 记录执行，不根据文件名猜测。")
            if self.archive_check is not None:
                self.archive_check.configure(state="disabled")
        else:
            self.workspace_mode.set("预览")
            self.mode_badge.configure(text="安全预览", fg_color=COLOR_SUCCESS_SOFT, text_color=COLOR_SUCCESS)
            self.safety_status.configure(text=build_safety_status_text(mode, False), text_color="#DCE8DF")
            self.mode_description.configure(text="扫描并输出整理计划和报告，不移动、不合并、不压缩任何文件。")
            if self.archive_check is not None:
                self.archive_check.configure(state="disabled")
        if self.primary_action_button is not None:
            self.primary_action_button.configure(
                text="开始整理" if mode == "apply" else "扫描预览",
                fg_color=COLOR_ACCENT if mode == "apply" else COLOR_INK,
                hover_color=COLOR_ACCENT_HOVER if mode == "apply" else COLOR_NAV_HOVER,
            )
        if self.preview_ack_check is not None:
            self.preview_ack_check.configure(state="normal" if mode == "apply" and self.preview_plan else "disabled")
        self.update_path_status()
        self.auto_save_settings()

    def _on_workspace_mode_selected(self, selected: str) -> None:
        self.run_mode.set("apply" if selected == "整理" else "dry-run")

    def run_primary_action(self) -> None:
        self.run_in_powershell()

    def set_operation_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        for widget in self.operation_controls:
            try:
                if isinstance(widget, ctk.CTkButton):
                    self._set_button_state(widget, state)
                else:
                    widget.configure(state=state)
            except (tk.TclError, AttributeError):
                continue
        if running:
            self._start_operation_spinner()
        else:
            self._stop_operation_spinner()
        if not running:
            self.on_mode_changed()

    def _start_operation_spinner(self) -> None:
        if self.operation_spinner is None or self.operation_spinner_arc is None:
            return
        if self.operation_spinner_after_id is not None:
            return
        self.operation_spinner.itemconfigure(self.operation_spinner_arc, outline=COLOR_ACCENT)

        def rotate() -> None:
            if self.operation_spinner is None or self.operation_spinner_arc is None or self.app_closing:
                self.operation_spinner_after_id = None
                return
            self.operation_spinner_angle = (self.operation_spinner_angle - 24) % 360
            self.operation_spinner.itemconfigure(self.operation_spinner_arc, start=self.operation_spinner_angle)
            self.operation_spinner_after_id = self.root.after(SPINNER_FRAME_MS, rotate)

        rotate()

    def _stop_operation_spinner(self, color: str = COLOR_OUTLINE_STRONG) -> None:
        if self.operation_spinner_after_id is not None:
            try:
                self.root.after_cancel(self.operation_spinner_after_id)
            except tk.TclError:
                pass
            self.operation_spinner_after_id = None
        if self.operation_spinner is not None and self.operation_spinner_arc is not None:
            self.operation_spinner.itemconfigure(
                self.operation_spinner_arc,
                start=90,
                extent=250,
                outline=color,
            )

    def render_operation_progress(self, progress: OperationProgress) -> None:
        view = build_operation_progress_view(progress)
        if self.operation_phase_label is not None:
            self.operation_phase_label.configure(text=f"3  {view.phase_label}")
        if self.operation_count_label is not None:
            self.operation_count_label.configure(text=view.count_text)
        if self.operation_message_label is not None:
            self.operation_message_label.configure(text=view.message or view.phase_label)
        if self.operation_progress_bar is not None:
            self.operation_progress_bar.stop()
            self.operation_progress_bar.configure(mode="indeterminate" if view.indeterminate else "determinate")
            if view.indeterminate:
                self.operation_progress_bar.start()
            else:
                self._animate_progress_value(
                    self.operation_progress_bar,
                    view.value,
                    "operation_progress_animation",
                )
        if progress.phase == "complete":
            color = COLOR_SUCCESS if progress.status == "success" else COLOR_DANGER
            if progress.status == "partial":
                color = COLOR_ACCENT
            self._stop_operation_spinner(color)

    def _animate_progress_value(
        self,
        progress_bar: ctk.CTkProgressBar,
        target: float,
        after_attribute: str,
    ) -> None:
        previous_id = getattr(self, after_attribute, None)
        if previous_id is not None:
            try:
                self.root.after_cancel(previous_id)
            except tk.TclError:
                pass
        try:
            start = float(progress_bar.get())
        except (AttributeError, TypeError, ValueError):
            start = 0.0
        target = min(1.0, max(0.0, target))
        steps = max(1, 150 // ANIMATION_FRAME_MS)

        def tick(step: int = 0) -> None:
            if self.app_closing or not progress_bar.winfo_exists():
                setattr(self, after_attribute, None)
                return
            eased = ease_out_cubic(step / steps)
            progress_bar.set(start + ((target - start) * eased))
            if step < steps:
                after_id = self.root.after(ANIMATION_FRAME_MS, lambda: tick(step + 1))
                setattr(self, after_attribute, after_id)
            else:
                setattr(self, after_attribute, None)

        tick()

    def append_operation_output(self, line: str) -> None:
        if self.operation_output is None or not line:
            return
        self.operation_output.configure(state="normal")
        self.operation_output.insert("end", line.rstrip("\r\n") + "\n")
        line_count = int(self.operation_output.index("end-1c").split(".")[0])
        if line_count > 500:
            self.operation_output.delete("1.0", f"{line_count - 500}.0")
        self.operation_output.see("end")
        self.operation_output.configure(state="disabled")

    def open_operation_log(self) -> None:
        log_path = self.base_dir / LAUNCHER_OUTPUT_LOG
        if not log_path.is_file():
            self.show_feedback("尚未生成运行日志。", "info")
            return
        try:
            os.startfile(log_path)  # type: ignore[attr-defined]
        except OSError as exc:
            self.show_feedback(f"无法打开运行日志：{exc}", "error")

    def on_option_changed(self, *_args: object) -> None:
        self.on_mode_changed()

    def on_path_changed(self, *_args: object) -> None:
        if not self._initializing:
            self.invalidate_preview()
        self.update_path_status()
        self.auto_save_settings()

    def auto_save_settings(self) -> None:
        if getattr(self, "_initializing", False):
            return
        try:
            core_save_settings(self.settings_path, self.current_settings())
        except OSError:
            pass

    def update_path_status(self, *_args: object) -> None:
        statuses = {
            "Python 命令": (
                "已填写" if self.python_command.get().strip() else "未填写",
                COLOR_SUCCESS if self.python_command.get().strip() else COLOR_DANGER,
            ),
            "file_helper.py 路径": self._path_status(
                self.script_path.get(),
                expect_file=True,
                empty_text="未选择",
            ),
            "要处理的文件夹路径": self._path_status(
                self.root_path.get(),
                expect_file=False,
                empty_text="未选择",
            ),
            "config.yaml 路径": (
                ("不使用", COLOR_MUTED)
                if self.run_mode.get() == "undo-last"
                else self._path_status(self.config_path.get(), expect_file=True, empty_text="可留空")
            ),
        }
        for label, (text, color) in statuses.items():
            widget = self.path_status_labels.get(label)
            if widget is not None:
                widget.configure(text=text, text_color=color)

    def _path_status(self, value: str, expect_file: bool, empty_text: str) -> tuple[str, str]:
        cleaned = clean_path_value(value)
        if not cleaned:
            color = COLOR_DANGER if empty_text == "未选择" else COLOR_MUTED
            return empty_text, color
        path = Path(cleaned)
        exists = path.is_file() if expect_file else path.is_dir()
        if exists:
            return "已找到", COLOR_SUCCESS
        return "路径不存在", COLOR_DANGER

    def select_script(self) -> None:
        path = filedialog.askopenfilename(
            title="选择整理脚本 file_helper.py",
            filetypes=[("Python 脚本文件", "*.py"), ("所有文件", "*.*")],
        )
        if path:
            self.script_path.set(path)

    def select_root_folder(self) -> None:
        path = filedialog.askdirectory(title="选择要处理的文件夹")
        if path:
            self.root_path.set(path)

    def select_config(self) -> None:
        path = filedialog.askopenfilename(
            title="选择配置文件 config.yaml",
            filetypes=[("YAML 配置文件", "*.yaml *.yml"), ("所有文件", "*.*")],
        )
        if path:
            self.config_path.set(path)

    def clear_preview_table(self) -> None:
        self.reset_preview_column_widths()
        if self.preview_table is None:
            return
        for row_id in self.preview_table.get_children():
            self.preview_table.delete(row_id)

    def invalidate_preview(self) -> None:
        self.preview_generation += 1
        self.preview_plan = None
        self.preview_acknowledged.set(False)
        self.undo_acknowledged.set(False)
        self.report_attempted = False
        self.last_report_path = None
        if self.preview_batch_after_id is not None:
            self.root.after_cancel(self.preview_batch_after_id)
            self.preview_batch_after_id = None
            self.preview_pending_rows = []
            self.operation_gate.end_task()
            self.set_operation_running(False)
        self.clear_preview_table()
        self.preview_summary_label.configure(text="待扫描")
        if self.preview_ack_check is not None:
            self.preview_ack_check.configure(state="disabled")
        self.set_preview("")

    def scan_preview(self) -> None:
        self._request_plan("dry-run")

    def _request_plan(self, mode: str, confirm_undo: bool = False) -> None:
        if not self.operation_gate.begin_task():
            self.show_feedback("更新或其他整理任务正在运行，请等待完成后再试。", "warning")
            return
        if mode == "dry-run":
            self.invalidate_preview()
        settings = self.settings_for_mode(mode)
        self.set_operation_running(True)
        self.show_feedback("正在读取撤销记录。" if mode == "undo-last" else "正在后台扫描，窗口可以继续查看。", "info")
        self.render_operation_progress(OperationProgress("validate", message="正在核对目录与配置"))
        threading.Thread(
            target=self._scan_preview_worker,
            args=(settings, self.preview_generation, confirm_undo),
            daemon=True,
        ).start()

    def _scan_preview_worker(self, settings: LauncherSettings, generation: int, confirm_undo: bool) -> None:
        try:
            plan = run_preview(settings, lambda event: self._enqueue_ui_event("operation_progress", event))
            self._enqueue_ui_event("plan_ready", generation, settings, plan, confirm_undo)
        except Exception as exc:
            self._enqueue_ui_event("preview_failure", str(exc))

    def _accept_plan(
        self, generation: int, settings: LauncherSettings, plan: PreviewPlan, confirm_undo: bool,
    ) -> None:
        if generation != self.preview_generation or settings != self.settings_for_mode(settings.mode):
            self._finish_preview_failure("路径或配置已变化，请重新预览。")
            return
        if settings.mode == "undo-last":
            self.operation_gate.end_task()
            self.set_operation_running(False)
            self._confirm_undo(plan, settings, confirm_undo)
            return
        self.preview_plan = plan
        self.last_report_path = plan.report
        self.report_attempted = True
        self._finish_preview_success(list(plan.rows))

    def _finish_preview_success(self, rows: list[object]) -> None:
        self.clear_preview_table()
        if self.preview_batch_after_id is not None:
            try:
                self.root.after_cancel(self.preview_batch_after_id)
            except tk.TclError:
                pass
            self.preview_batch_after_id = None
        self.preview_pending_rows = list(rows)
        self.preview_render_index = 0
        self.preview_summary_label.configure(text=f"正在显示 0/{len(rows)} 项")
        self.render_operation_progress(
            OperationProgress(
                "scan",
                current=0,
                total=max(1, len(rows)),
                message="正在分批显示扫描结果",
            )
        )
        self._render_preview_batch()

    def _render_preview_batch(self) -> None:
        self.preview_batch_after_id = None
        total = len(self.preview_pending_rows)
        if self.preview_table is not None:
            end = min(total, self.preview_render_index + PREVIEW_BATCH_SIZE)
            for row in self.preview_pending_rows[self.preview_render_index:end]:
                self.preview_table.insert("", "end", values=self._preview_row_values(row))
            self.preview_render_index = end
        else:
            self.preview_render_index = total
        self.preview_summary_label.configure(
            text=f"正在显示 {self.preview_render_index}/{total} 项" if self.preview_render_index < total else f"共 {total} 项"
        )
        if self.preview_render_index < total:
            self.render_operation_progress(
                OperationProgress(
                    "scan",
                    current=self.preview_render_index,
                    total=total,
                    message="正在分批显示扫描结果",
                )
            )
            self.preview_batch_after_id = self.root.after(
                PREVIEW_BATCH_DELAY_MS,
                self._render_preview_batch,
            )
            return
        self._complete_preview_render()

    @staticmethod
    def _preview_row_values(row: object) -> tuple[object, ...]:
        return (
            getattr(row, "sequence", ""),
            getattr(row, "original_name", ""),
            getattr(row, "detected_date", ""),
            getattr(row, "detected_category", ""),
            getattr(row, "matched_keyword", ""),
            getattr(row, "orders", ""),
            getattr(row, "quantity", ""),
            getattr(row, "action", ""),
            getattr(row, "target_name", ""),
            getattr(row, "status", ""),
            getattr(row, "reason", ""),
        )

    def _complete_preview_render(self) -> None:
        rows = self.preview_pending_rows
        self.preview_pending_rows = []
        self.operation_gate.end_task()
        self.set_operation_running(False)
        command = self.build_command_for_mode("dry-run")
        if command:
            self.set_preview(command)
        self.save_settings(show_message=False)
        self.preview_summary_label.configure(text=f"共 {len(rows)} 项")
        self.render_operation_progress(
            OperationProgress(
                "complete",
                current=len(rows),
                total=len(rows),
                message="扫描预览完成",
                status="success",
            )
        )
        report_error = self.report_attempted and not self.last_report_path
        self.show_feedback(
            f"扫描预览完成，共 {len(rows)} 项。" + ("报告写入失败，请查看日志。" if report_error else "未移动或重命名文件。"),
            "warning" if report_error else "success",
        )

    def _finish_preview_failure(self, message: str) -> None:
        self.invalidate_preview()
        self.report_attempted = True
        self.operation_gate.end_task()
        self.set_operation_running(False)
        self.render_operation_progress(OperationProgress("complete", message="扫描预览失败", status="failed"))
        self.show_feedback(f"扫描预览失败：{message}", "error")

    def open_report(self) -> None:
        root_value = clean_path_value(self.root_path.get())
        if not root_value:
            self.show_feedback("请先选择要处理的文件夹。", "warning")
            return
        report = self.last_report_path if self.report_attempted else find_latest_report(root_value)
        if self.report_attempted and (
            not report or report.parent.resolve() != Path(root_value).expanduser().resolve()
            or report.suffix.casefold() != ".xlsx" or not report.is_file()
        ):
            self.show_feedback("本次报告生成失败或已被移走，请查看日志。", "warning")
            return
        if report is None:
            self.show_feedback("未找到整理报告，请先执行扫描预览或整理。", "info")
            return
        try:
            os.startfile(report)  # type: ignore[attr-defined]
        except OSError as exc:
            self.show_feedback(f"无法打开整理报告：{exc}", "error")

    def preview_undo(self) -> None:
        self._request_plan("undo-last")

    def run_undo_last(self) -> None:
        if not self.undo_acknowledged.get():
            self.show_feedback("请先勾选撤销说明，再执行真实撤销。", "warning")
            return
        self._request_plan("undo-last", confirm_undo=True)

    def _confirm_undo(self, plan: PreviewPlan, settings: LauncherSettings, confirm: bool) -> None:
        summary = (
            f"目录：{plan.root}\n批次：{plan.run_id}\n时间：{plan.time}\n"
            f"待移回 {plan.moves} 项，检查 {plan.directories} 个已创建目录。"
        )
        try:
            self.set_preview(build_command(settings))
        except ValueError as exc:
            self.invalidate_preview()
            self.show_feedback(str(exc), "error")
            return
        self.render_operation_progress(OperationProgress("complete", message="撤销记录已核对", status="success"))
        if not confirm:
            self.show_feedback("撤销预览\n" + summary, "info")
            return
        if not self.undo_acknowledged.get():
            return
        self.undo_acknowledged.set(False)
        if messagebox.askyesno(
            "确认撤销上次整理", summary + "\n只移除记录中的空目录，保留压缩包。确定撤销吗？",
            parent=self.root, default="no", icon="warning",
        ):
            self._start_confirmed(settings, plan)

    def _start_confirmed(self, settings: LauncherSettings, plan: PreviewPlan) -> None:
        if settings != self.settings_for_mode(settings.mode):
            self.invalidate_preview()
            self.show_feedback("操作参数已改变，请重新核对。", "warning")
            return
        try:
            command = build_command(settings, include_yes=True, expected_plan=plan.token)
            ordinary = build_command(settings)
        except ValueError as exc:
            self.show_feedback(str(exc), "error")
            return
        self.invalidate_preview()
        self.report_attempted = settings.mode == "apply"
        self.set_preview(ordinary)
        self.save_settings(show_message=False)
        self.start_background_command(command)

    def validate_inputs(self) -> bool:
        _validated, error_message = validate_paths(self.current_settings())
        if error_message:
            self.show_feedback(error_message.replace("\n", " "), "error")
            return False
        return True

    def settings_for_mode(self, mode: str) -> LauncherSettings:
        current = self.current_settings()
        return LauncherSettings(
            python_command=current.python_command,
            script_path=current.script_path,
            root_path=current.root_path,
            config_path=current.config_path,
            mode=mode,  # type: ignore[arg-type]
            archive_enabled=current.archive_enabled if mode == "apply" else False,
            open_result_folder=current.open_result_folder,
        )

    def build_command_for_mode(self, mode: str, include_yes: bool = False) -> str | None:
        try:
            return build_command(self.settings_for_mode(mode), include_yes=include_yes)
        except ValueError as exc:
            self.show_feedback(str(exc).replace("\n", " "), "error")
            return None

    def build_command(self, include_yes: bool = False) -> str | None:
        try:
            return build_command(self.current_settings(), include_yes=include_yes)
        except ValueError as exc:
            self.show_feedback(str(exc).replace("\n", " "), "error")
            return None

    def set_preview(self, command: str) -> None:
        self.command_preview.delete("1.0", "end")
        self.command_preview.insert("1.0", command)

    def get_preview(self) -> str:
        return self.command_preview.get("1.0", "end").strip()

    def generate_command(self) -> str | None:
        command = self.build_command()
        if command is None:
            return None
        self.set_preview(command)
        self.save_settings(show_message=False)
        return command

    def copy_command(self) -> None:
        command = self.generate_command()
        if not command:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(command)
        self.root.update()
        self.show_feedback("命令已复制。", "success")

    def run_in_powershell(self) -> None:
        if self.run_mode.get() != "apply":
            self.scan_preview()
            return
        plan = self.preview_plan
        if plan is None or self.preview_batch_after_id is not None:
            self.show_feedback("请切换到预览并先扫描当前目录。", "warning")
            return
        planned = [row for row in plan.rows if row.status == "planned"]
        if not planned:
            self.show_feedback("本次没有可整理的项目，请核对跳过和冲突原因。", "warning")
            return
        if not self.preview_acknowledged.get():
            if self.accordion_open_title != "运行选项":
                self.toggle_accordion("运行选项")
            self.show_feedback("请在运行选项中勾选“已查看本次扫描预览”。", "warning")
            return
        settings = self.settings_for_mode("apply")
        compression = "整理后压缩，各目标目录分别生成 ZIP。" if settings.archive_enabled else "不压缩。"
        self.preview_acknowledged.set(False)
        if messagebox.askyesno(
            "确认开始整理",
            f"目录：{plan.root}\n计划处理 {len(planned)} 个来源，生成 {len({r.target_name for r in planned})} 个目标。"
            f"\n跳过或冲突 {len(plan.rows) - len(planned)} 项。{compression}\n"
            "将按预览移动、重命名或合并文件夹。确定执行吗？",
            parent=self.root, default="no", icon="warning",
        ):
            self._start_confirmed(settings, plan)

    def start_background_command(self, command: str) -> None:
        log_path = self.base_dir / LAUNCHER_OUTPUT_LOG
        if not self.operation_gate.begin_task():
            self.show_feedback("更新或其他整理任务正在运行，请等待完成后再试。", "warning")
            return
        try:
            if self.operation_output is not None:
                self.operation_output.configure(state="normal")
                self.operation_output.delete("1.0", "end")
                self.operation_output.configure(state="disabled")
            self.set_operation_running(True)
            self.render_operation_progress(OperationProgress("validate", message="正在启动后台任务"))
            self.show_feedback(f"后台任务已启动；完整输出写入 {log_path}", "info")
            thread = threading.Thread(
                target=self.run_hidden_powershell,
                args=(command, log_path),
                daemon=True,
            )
            thread.start()
        except Exception as exc:
            self.operation_gate.end_task()
            self.set_operation_running(False)
            self.show_feedback(f"无法启动后台任务：{exc}", "error")

    def run_hidden_powershell(self, command: str, log_path: Path) -> None:
        started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        structured_status = ""
        try:
            with log_path.open("a", encoding="utf-8", errors="replace") as log_file:
                log_file.write(f"\n[{started_at}] 启动后台 PowerShell\n")
                log_file.write(f"命令：{command}\n")
                log_file.flush()
                proc = start_engine(command, self.base_dir)
                if proc.stdout is not None:
                    for line in proc.stdout:
                        progress = parse_operation_progress_line(line)
                        if progress is not None:
                            if progress.phase == "complete":
                                structured_status = progress.status
                            self._enqueue_ui_event("operation_progress", progress)
                            continue
                        log_file.write(line)
                        log_file.flush()
                        self._enqueue_ui_event("operation_output", line)
                    proc.stdout.close()
                return_code = proc.wait()
                finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                log_file.write(f"\n[{finished_at}] 后台任务结束，退出码：{return_code}\n")
        except Exception as exc:
            self._enqueue_ui_event("operation_output", f"后台任务运行失败：{exc}")
            self._enqueue_ui_event("operation_finished", -1, "failed")
            return
        self._enqueue_ui_event("operation_finished", return_code, structured_status)

    def _finish_background_operation(self, return_code: int, structured_status: str) -> None:
        self.operation_gate.end_task()
        self.set_operation_running(False)
        log_path = self.base_dir / LAUNCHER_OUTPUT_LOG
        if return_code != 0 or structured_status in {"failed", "cancelled"}:
            self.render_operation_progress(OperationProgress("complete", message="后台任务未完成", status="failed"))
            self.show_feedback(f"后台任务未完成，请查看输出与日志：{log_path}", "error")
        elif structured_status == "no_changes":
            self._stop_operation_spinner(COLOR_MUTED)
            self.show_feedback("没有待整理项目，未移动任何文件。", "info")
        elif structured_status == "partial":
            self.render_operation_progress(OperationProgress("complete", message="任务部分成功", status="partial"))
            self.show_feedback(f"任务部分成功，请查看报告和日志：{log_path}", "warning")
        elif self.report_attempted and not self.last_report_path:
            self.show_feedback("整理已完成，但本次报告生成失败，请查看日志。", "warning")
        else:
            if structured_status != "success":
                self.render_operation_progress(OperationProgress("complete", message="后台任务已完成", status="success"))
            else:
                self._stop_operation_spinner(COLOR_SUCCESS)
            self.show_feedback(f"后台任务已完成；输出日志：{log_path}", "success")


def main() -> None:
    checking = sys.argv[1:] == ["--check-install"]
    if getattr(sys, "frozen", False):
        initialize_default_rules(app_base_dir())
    root = ctk.CTk()
    if checking:
        # Exercise the actual packaged UI, without network checks or opening a user directory.
        root.withdraw()
        LauncherGui(root, check_updates=False)
        root.update()
        root.destroy()
        return
    LauncherGui(root)
    root.mainloop()


if __name__ == "__main__":
    main()

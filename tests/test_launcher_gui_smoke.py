from __future__ import annotations

import gc
import tempfile
import threading
import unittest
from queue import Empty
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import customtkinter as ctk

import launcher_gui
from launcher_core import (
    ApplyHistoryState,
    EMPTY_HISTORY_TEXT,
    HistoryResult,
    HistoryRun,
    HistorySourceItem,
    LegacyHistoryOperation,
    LEGACY_HISTORY_PARTIAL_TEXT,
    LEGACY_HISTORY_TEXT,
    SETTINGS_NAME,
    PreviewPlan,
    PreviewRow,
    app_base_dir,
)
from launcher_gui import COLOR_ACCENT, COLOR_NAV_ITEM, LauncherGui
from update_manager import DownloadProgress, UpdateCancelled


class LauncherGuiSmokeTests(unittest.TestCase):
    TIMEOUT_MS = 12000

    @classmethod
    def setUpClass(cls) -> None:
        cls.settings_temp_dir = tempfile.TemporaryDirectory()
        cls.app_settings_path = app_base_dir() / SETTINGS_NAME
        cls.app_settings_snapshot = cls._read_settings_snapshot(cls.app_settings_path)
        cls.root = ctk.CTk()
        cls.root.withdraw()
        with patch.object(LauncherGui, "check_for_updates_async"), patch.object(
            LauncherGui, "load_settings", lambda gui: gui.defaults
        ):
            cls.gui = LauncherGui(cls.root)
        # Flush CustomTkinter's first Windows titlebar update before scheduling quit.
        cls.root.update()
        cls.gui.settings_path = Path(cls.settings_temp_dir.name) / SETTINGS_NAME
        cls.root.after(0, lambda: cls.root.after(10, cls.root.quit))
        cls.root.mainloop()

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.root.winfo_exists():
            cls.root.after(300, cls.root.destroy)
            cls.root.mainloop()
        cls.settings_temp_dir.cleanup()

    @staticmethod
    def _read_settings_snapshot(path: Path) -> tuple[bool, bytes]:
        return path.exists(), path.read_bytes() if path.exists() else b""

    def test_missing_version_file_uses_current_fallback_in_gui(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(launcher_gui.display_version(Path(tmp)), "2.6.2")
            self.assertIn("v2.6.2", launcher_gui.APP_TITLE)

    def setUp(self) -> None:
        self.saved_gui_state = {
            "python_command": self.gui.python_command.get(),
            "script_path": self.gui.script_path.get(),
            "root_path": self.gui.root_path.get(),
            "config_path": self.gui.config_path.get(),
            "run_mode": self.gui.run_mode.get(),
            "use_archive": bool(self.gui.use_archive.get()),
            "open_result_folder": bool(self.gui.open_result_folder.get()),
            "active_page": self.gui.active_page,
        }
        self.info = SimpleNamespace(version="9.9.9", notes=["测试更新"])
        self.gui.app_closing = False
        self.gui._ensure_ui_poll()

    def tearDown(self) -> None:
        def cleanup() -> None:
            self.gui.config_dirty = False
            self.gui.python_command.set(self.saved_gui_state["python_command"])
            self.gui.script_path.set(self.saved_gui_state["script_path"])
            self.gui.root_path.set(self.saved_gui_state["root_path"])
            self.gui.config_path.set(self.saved_gui_state["config_path"])
            self.gui.use_archive.set(self.saved_gui_state["use_archive"])
            self.gui.open_result_folder.set(self.saved_gui_state["open_result_folder"])
            if self.saved_gui_state["active_page"] == "config":
                self.gui.show_config_page()
            elif self.saved_gui_state["active_page"] == "history":
                with patch(
                    "launcher_gui.load_apply_history",
                    return_value=self.gui.history_state,
                ):
                    self.gui.show_history_page()
            else:
                self.gui.show_task_page(self.saved_gui_state["run_mode"])
            self.gui._release_update_lock()
            self.gui._set_update_window_state("latest")
            self.gui.manual_update_info = None
            while True:
                try:
                    self.gui.ui_event_queue.get_nowait()
                except Empty:
                    break

        self.run_action(cleanup)

    def _run_mainloop_with_timeout(self) -> None:
        timed_out = False

        def fail_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            self.root.quit()

        timeout_id = self.root.after(self.TIMEOUT_MS, fail_timeout)
        self.root.mainloop()
        try:
            self.root.after_cancel(timeout_id)
        except Exception:
            pass
        if timed_out:
            self.fail("Tk mainloop smoke test timed out")

    def run_until(self, predicate) -> None:
        poll_id = None

        def poll() -> None:
            nonlocal poll_id
            poll_id = None
            if predicate():
                self.root.quit()
            else:
                poll_id = self.root.after(10, poll)

        poll_id = self.root.after(0, poll)
        try:
            self._run_mainloop_with_timeout()
        finally:
            if poll_id is not None:
                self.root.after_cancel(poll_id)

    def run_action(self, action) -> None:
        error: BaseException | None = None
        invoked = False

        def invoke() -> None:
            nonlocal error, invoked
            invoked = True
            try:
                action()
            except BaseException as exc:
                error = exc
            finally:
                # Do not leave a delayed quit behind if a busy Tk loop times out.
                self.root.quit()

        invoke_id = self.root.after(0, invoke)
        try:
            self._run_mainloop_with_timeout()
        finally:
            if not invoked:
                self.root.after_cancel(invoke_id)
        self.assertTrue(invoked, "Tk loop exited before the requested action")
        if error is not None:
            raise error

    def open_window(self) -> None:
        with patch.object(self.gui, "start_manual_update_check"):
            self.run_action(self.gui.open_update_window)

    def assert_app_settings_unchanged(self) -> None:
        self.assertEqual(
            self._read_settings_snapshot(self.app_settings_path),
            self.app_settings_snapshot,
        )

    @staticmethod
    def make_history_result(
        result_id: str = "result-1",
        final_name: str = "01-0615-mouse-2-3",
        *,
        merged: bool = True,
        matched_keywords: tuple[str, ...] = ("mouse", "wireless"),
        error_reason: str = "",
    ) -> HistoryResult:
        return HistoryResult(
            result_id=result_id,
            final_name=final_name,
            target_path=f"C:/history-root/{final_name}",
            source_items=(
                HistorySourceItem(
                    original_name="0615 mouse source",
                    source_type="folder",
                    source_path="C:/history-root/0615 mouse source",
                ),
            ),
            merged=merged,
            date="0615",
            category="mouse",
            orders=2,
            quantity=3,
            matched_keywords=matched_keywords,
            status="success",
            status_text="SUCCESS_FROM_CORE",
            error_reason=error_reason,
        )

    @staticmethod
    def make_history_run(
        run_id: str = "run-1",
        *,
        complete: bool = True,
        results: tuple[HistoryResult, ...] = (),
        legacy_operations: tuple[LegacyHistoryOperation, ...] = (),
    ) -> HistoryRun:
        return HistoryRun(
            run_id=run_id,
            time="2026-06-15 10:30:00",
            root="C:/history-root",
            status="success",
            status_text="RUN_STATUS_FROM_CORE",
            has_complete_details=complete,
            results=results,
            legacy_operations=legacy_operations,
        )

    def select_history_run(self, index: int = 0) -> None:
        item = self.gui.history_list.get_children()[index]
        self.gui.history_list.selection_set(item)
        self.gui.history_list.event_generate("<<TreeviewSelect>>")

    def test_history_navigation_does_not_write_app_base_settings(self):
        self.gui.root_path.set("C:/history-root")

        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=()),
        ):
            self.run_action(self.gui.show_history_page)
            self.run_action(lambda: self.gui.show_task_page("dry-run"))

        self.assert_app_settings_unchanged()
        self.assertTrue(
            self.gui.settings_path.is_relative_to(Path(self.settings_temp_dir.name))
        )
        self.assertTrue(self.gui.settings_path.exists())

    def test_navigation_color_helper_sets_only_requested_page_active(self):
        self.gui._set_navigation_colors("history")

        self.assertEqual(self.gui.history_nav_button.cget("fg_color"), COLOR_ACCENT)
        self.assertEqual(self.gui.config_nav_button.cget("fg_color"), COLOR_NAV_ITEM)
        for button in self.gui.mode_buttons.values():
            self.assertEqual(button.cget("fg_color"), COLOR_NAV_ITEM)

    def test_history_page_starts_hidden_and_entering_without_root_shows_empty_state(self):
        self.gui.root_path.set("")
        self.assertEqual(self.gui.history_page.winfo_manager(), "")

        with patch("launcher_gui.load_apply_history") as loader:
            self.run_action(self.gui.show_history_page)

        loader.assert_not_called()
        self.assertEqual(self.gui.active_page, "history")
        self.assertEqual(self.gui.history_page.winfo_manager(), "grid")
        self.assertEqual(self.gui.task_center.winfo_manager(), "")
        self.assertEqual(self.gui.history_detail_message.cget("text"), EMPTY_HISTORY_TEXT)

    def test_history_page_reloads_every_time_it_is_entered(self):
        self.gui.root_path.set("C:/history-root")

        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=()),
        ) as loader:
            self.run_action(self.gui.show_history_page)
            self.run_action(lambda: self.gui.show_task_page("dry-run"))
            self.run_action(self.gui.show_history_page)

        self.assertEqual(loader.call_count, 2)
        self.assertEqual(
            [args.args for args in loader.call_args_list],
            [("C:/history-root",), ("C:/history-root",)],
        )

    def test_history_empty_state_uses_exact_message(self):
        self.gui.root_path.set("C:/history-root")

        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=()),
        ):
            self.run_action(self.gui.show_history_page)

        self.assertEqual(self.gui.history_detail_message.cget("text"), EMPTY_HISTORY_TEXT)
        self.assertEqual(self.gui.history_list.get_children(), ())

    def test_history_error_state_shows_complete_error(self):
        self.gui.root_path.set("C:/history-root")
        error = "organizer_run_log.json 无法读取：C:/history-root/organizer_run_log.json：bad json"

        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=(), error=error),
        ):
            self.run_action(self.gui.show_history_page)

        self.assertEqual(self.gui.history_detail_message.cget("text"), error)

    def test_history_runs_show_summary_without_default_selection(self):
        self.gui.root_path.set("C:/history-root")
        run = HistoryRun(
            run_id="run-1",
            time="2026-06-15 10:30:00",
            root="C:/history-root",
            status="success",
            status_text="成功",
            has_complete_details=True,
            results=(),
        )

        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=(run,)),
        ):
            self.run_action(self.gui.show_history_page)

        items = self.gui.history_list.get_children()
        self.assertEqual(len(items), 1)
        self.assertEqual(
            self.gui.history_list.item(items[0], "values"),
            ("2026-06-15 10:30:00", "C:/history-root", "成功"),
        )
        self.assertEqual(self.gui.history_list.selection(), ())
        self.assertIs(self.gui.history_runs_by_item[items[0]], run)
        self.assertEqual(self.gui.history_detail_message.cget("text"), "请选择一条执行记录")

    def test_selecting_complete_history_run_shows_all_result_fields_and_children(self):
        result = self.make_history_result(error_reason="target exists")
        run = self.make_history_run(results=(result,))
        self.gui.render_history_state(ApplyHistoryState(runs=(run,)))

        self.run_action(self.select_history_run)

        parents = self.gui.history_result_table.get_children()
        self.assertEqual(len(parents), 1)
        parent = parents[0]
        self.assertEqual(
            self.gui.history_result_table.item(parent, "values"),
            (
                result.final_name,
                result.target_path,
                "1",
                "是",
                "SUCCESS_FROM_CORE",
                "0615",
                "mouse",
                "2",
                "3",
                "mouse、wireless",
            ),
        )
        self.assertFalse(self.gui.history_result_table.item(parent, "open"))
        children = self.gui.history_result_table.get_children(parent)
        self.assertEqual(len(children), 2)
        source_item = self.gui.history_result_table.item(children[0])
        self.assertEqual(source_item["text"], "来源：0615 mouse source")
        self.assertEqual(source_item["values"][1], "C:/history-root/0615 mouse source")
        self.assertEqual(source_item["values"][4], "")
        self.assertEqual(source_item["values"][6], "来源类型：folder")
        reason_item = self.gui.history_result_table.item(children[1])
        self.assertEqual(reason_item["text"], "原因：target exists")
        self.assertEqual(len(reason_item["values"]), 10)
        self.assertTrue(all(value == "" for value in reason_item["values"]))
        self.assertEqual(self.gui.history_detail_message.cget("text"), "")

    def test_history_result_without_error_has_no_reason_child(self):
        run = self.make_history_run(results=(self.make_history_result(),))
        self.gui.render_history_state(ApplyHistoryState(runs=(run,)))

        self.run_action(self.select_history_run)

        parent = self.gui.history_result_table.get_children()[0]
        children = self.gui.history_result_table.get_children(parent)
        self.assertEqual(len(children), 1)
        self.assertEqual(
            self.gui.history_result_table.item(children[0], "text"),
            "来源：0615 mouse source",
        )

    def test_history_tables_have_horizontal_and_vertical_scroll_commands(self):
        for table in (self.gui.history_list, self.gui.history_result_table):
            self.assertTrue(table.cget("xscrollcommand"))
            self.assertTrue(table.cget("yscrollcommand"))

    def test_legacy_history_run_uses_exact_message_and_empty_table(self):
        run = self.make_history_run(complete=False)
        self.gui.render_history_state(ApplyHistoryState(runs=(run,)))

        self.run_action(self.select_history_run)

        self.assertEqual(self.gui.history_detail_message.cget("text"), LEGACY_HISTORY_TEXT)
        self.assertEqual(self.gui.history_result_table.get_children(), ())

    def test_legacy_history_run_with_operations_shows_partial_path_summary(self):
        run = self.make_history_run(
            complete=False,
            legacy_operations=(
                LegacyHistoryOperation(
                    action="move",
                    action_text="移动/重命名",
                    source_before="C:/history-root/0615 mouse",
                    target_after="C:/history-root/1-0615 mouse",
                ),
            ),
        )
        self.gui.render_history_state(ApplyHistoryState(runs=(run,)))

        self.run_action(self.select_history_run)

        self.assertEqual(self.gui.history_detail_message.cget("text"), LEGACY_HISTORY_PARTIAL_TEXT)
        parents = self.gui.history_result_table.get_children()
        self.assertEqual(len(parents), 1)
        self.assertEqual(
            self.gui.history_result_table.item(parents[0], "values"),
            ("1-0615 mouse", "C:/history-root/1-0615 mouse", "1", "", "移动/重命名", "", "", "", "", ""),
        )
        children = self.gui.history_result_table.get_children(parents[0])
        self.assertEqual(len(children), 1)
        self.assertEqual(self.gui.history_result_table.item(children[0], "text"), "来源：旧版日志路径")
        self.assertEqual(
            self.gui.history_result_table.item(children[0], "values"),
            ("", "C:/history-root/0615 mouse", "", "", "", "", "旧版来源路径", "", "", ""),
        )

    def test_switching_history_runs_clears_old_rows_and_supports_multiple_results(self):
        first = self.make_history_run(
            "run-1",
            results=(self.make_history_result(error_reason="old reason"),),
        )
        second_results = (
            self.make_history_result(
                "result-2",
                "02-0616-keyboard-1-1",
                merged=False,
                matched_keywords=(),
            ),
            self.make_history_result("result-3", "03-0617-mouse-4-8"),
        )
        second = self.make_history_run("run-2", results=second_results)
        self.gui.render_history_state(ApplyHistoryState(runs=(first, second)))
        self.run_action(self.select_history_run)

        self.run_action(lambda: self.select_history_run(1))

        parents = self.gui.history_result_table.get_children()
        self.assertEqual(len(parents), 2)
        self.assertEqual(
            self.gui.history_result_table.item(parents[0], "values")[3:10],
            ("否", "SUCCESS_FROM_CORE", "0615", "mouse", "2", "3", ""),
        )
        all_values = [
            self.gui.history_result_table.item(item, "values")
            for parent in parents
            for item in self.gui.history_result_table.get_children(parent)
        ]
        self.assertFalse(
            any("old reason" in value for values in all_values for value in values)
        )

    def test_history_selection_event_invokes_detail_handler(self):
        run = self.make_history_run(results=(self.make_history_result(),))
        self.gui.render_history_state(ApplyHistoryState(runs=(run,)))

        self.run_action(self.select_history_run)

        self.assertEqual(len(self.gui.history_result_table.get_children()), 1)

    def test_history_reload_clears_selection_and_returns_to_prompt(self):
        run = self.make_history_run(results=(self.make_history_result(),))
        self.gui.render_history_state(ApplyHistoryState(runs=(run,)))
        self.run_action(self.select_history_run)
        self.assertEqual(len(self.gui.history_result_table.get_children()), 1)

        self.gui.render_history_state(ApplyHistoryState(runs=(run,)))

        self.assertEqual(self.gui.history_list.selection(), ())
        self.assertEqual(self.gui.history_result_table.get_children(), ())
        self.assertEqual(
            self.gui.history_detail_message.cget("text"),
            "请选择一条执行记录",
        )

    def test_dirty_config_uses_inline_navigation_guard(self):
        self.run_action(self.gui.show_config_page)
        self.gui.config_dirty = True

        with patch("launcher_gui.load_apply_history") as loader:
            self.run_action(self.gui.show_history_page)

        loader.assert_not_called()
        self.assertEqual(self.gui.active_page, "config")
        self.assertEqual(self.gui.config_page.winfo_manager(), "grid")
        self.assertEqual(self.gui.history_page.winfo_manager(), "")
        self.assertEqual(self.gui.config_guard_frame.winfo_manager(), "grid")

        with patch("launcher_gui.load_apply_history", return_value=ApplyHistoryState(runs=())):
            self.run_action(lambda: self.gui.resolve_config_navigation("discard"))
        self.assertEqual(self.gui.active_page, "history")

    def test_task_and_config_pages_hide_history(self):
        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=()),
        ):
            self.run_action(self.gui.show_history_page)
        self.run_action(lambda: self.gui.show_task_page("apply"))
        self.assertEqual(self.gui.history_page.winfo_manager(), "")
        self.assertEqual(self.gui.task_center.winfo_manager(), "grid")

        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=()),
        ):
            self.run_action(self.gui.show_history_page)
        self.run_action(self.gui.show_config_page)
        self.assertEqual(self.gui.history_page.winfo_manager(), "")
        self.assertEqual(self.gui.config_page.winfo_manager(), "grid")

    def test_history_navigation_colors_are_mutually_exclusive(self):
        with patch(
            "launcher_gui.load_apply_history",
            return_value=ApplyHistoryState(runs=()),
        ):
            self.run_action(self.gui.show_history_page)

        self.assertEqual(self.gui.history_nav_button.cget("fg_color"), COLOR_ACCENT)
        self.assertEqual(self.gui.config_nav_button.cget("fg_color"), COLOR_NAV_ITEM)
        for button in self.gui.mode_buttons.values():
            self.assertEqual(button.cget("fg_color"), COLOR_NAV_ITEM)

        self.run_action(self.gui.show_config_page)
        self.assertEqual(self.gui.config_nav_button.cget("fg_color"), COLOR_ACCENT)
        self.assertEqual(self.gui.history_nav_button.cget("fg_color"), COLOR_NAV_ITEM)

        self.run_action(lambda: self.gui.show_task_page("undo-last"))
        self.assertEqual(self.gui.history_nav_button.cget("fg_color"), COLOR_NAV_ITEM)
        self.assertEqual(self.gui.config_nav_button.cget("fg_color"), COLOR_NAV_ITEM)
        self.assertEqual(self.gui.task_nav_button.cget("fg_color"), COLOR_ACCENT)

    def test_update_window_is_single_instance(self):
        self.open_window()
        first = self.gui.update_window

        self.run_action(self.gui.open_update_window)

        self.assertIs(self.gui.update_window, first)

    def test_workspace_uses_single_preview_apply_switch(self):
        self.run_action(lambda: self.gui._on_workspace_mode_selected("整理"))

        self.assertEqual(self.gui.run_mode.get(), "apply")
        self.assertEqual(self.gui.primary_action_button.cget("text"), "开始整理")
        self.assertFalse(self.gui.preview_acknowledged.get())

        self.run_action(lambda: self.gui._on_workspace_mode_selected("预览"))
        self.assertEqual(self.gui.run_mode.get(), "dry-run")
        self.assertEqual(self.gui.primary_action_button.cget("text"), "扫描预览")

    def test_workspace_accordions_start_collapsed_and_open_one_at_a_time(self):
        self.assertTrue(all(frame.winfo_manager() == "" for frame in self.gui.accordion_contents.values()))

        self.run_action(lambda: self.gui.toggle_accordion("运行选项"))
        self.assertEqual(self.gui.accordion_contents["运行选项"].winfo_manager(), "grid")
        self.run_action(lambda: self.gui.toggle_accordion("高级路径"))
        self.run_until(lambda: self.gui.accordion_contents["运行选项"].winfo_manager() == "")
        self.assertEqual(self.gui.accordion_contents["高级路径"].winfo_manager(), "grid")

    def test_success_feedback_places_bottom_right_toast(self):
        self.run_action(lambda: self.gui.show_feedback("扫描完成", "success"))

        self.assertEqual(self.gui.toast_frame.winfo_manager(), "place")
        self.assertEqual(self.gui.toast_icon_label.cget("text"), "✓")
        self.assertEqual(self.gui.toast_message_label.cget("text"), "扫描完成")

    def test_operation_spinner_rotates_and_stops(self):
        start_angle = self.gui.operation_spinner_angle
        self.run_action(lambda: self.gui.set_operation_running(True))
        self.run_until(lambda: self.gui.operation_spinner_angle != start_angle)

        self.run_action(lambda: self.gui.set_operation_running(False))

        self.assertIsNone(self.gui.operation_spinner_after_id)

    def test_disabled_primary_button_has_distinct_visual_state(self):
        self.run_action(lambda: self.gui._set_button_state(self.gui.primary_action_button, "disabled"))

        self.assertEqual(self.gui.primary_action_button.cget("state"), "disabled")
        self.assertEqual(self.gui.primary_action_button.cget("fg_color"), launcher_gui.COLOR_SURFACE_ALT)

        self.run_action(lambda: self.gui._set_button_state(self.gui.primary_action_button, "normal"))
        self.assertEqual(self.gui.primary_action_button.cget("state"), "normal")

    def test_preview_rows_are_rendered_in_multiple_batches(self):
        rows = [
            SimpleNamespace(
                sequence=str(index),
                original_name=f"folder-{index}",
                detected_date="0804",
                detected_category="sample",
                matched_keyword="sample",
                orders="1",
                quantity="1",
                action="rename",
                target_name=f"{index}-folder",
                status="planned",
                reason="",
            )
            for index in range(70)
        ]
        self.gui.operation_gate.begin_task()
        self.run_action(lambda: self.gui._finish_preview_success(rows))
        first_batch_count = len(self.gui.preview_table.get_children())
        self.assertGreater(first_batch_count, 0)
        self.assertLess(first_batch_count, len(rows))

        self.run_until(lambda: len(self.gui.preview_table.get_children()) == len(rows))

        self.assertEqual(self.gui.preview_summary_label.cget("text"), "共 70 项")

    def test_update_verifying_stage_marks_download_complete_and_verify_active(self):
        self.open_window()
        self.run_action(lambda: self.gui._set_update_window_state("verifying", "9.9.9"))

        self.assertTrue(self.gui.update_stage_labels[0].cget("text").startswith("✓"))
        self.assertTrue(self.gui.update_stage_labels[1].cget("text").startswith("●"))
        self.assertTrue(self.gui.update_stage_labels[2].cget("text").startswith("○"))

    def _sample_preview(self, root):
        row = PreviewRow("1", "x", "0501", "A", "x", "1", "1", "重命名", "1-x", "planned", "")
        return PreviewPlan(Path(root), "a" * 64, (row,))

    def test_apply_requires_current_preview_and_dialog(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.gui, "start_background_command"
        ) as start, patch("launcher_gui.messagebox.askyesno", side_effect=[False, True]) as question:
            self.gui.root_path.set(tmp)
            self.gui.run_mode.set("apply")
            self.assertFalse(self.gui.preview_acknowledged.get())
            self.gui.preview_acknowledged.set(True)
            self.run_action(self.gui.run_in_powershell)
            question.assert_not_called()
            self.gui.preview_plan = self._sample_preview(tmp)
            self.run_action(self.gui.run_in_powershell)
            start.assert_not_called()
            self.assertFalse(self.gui.preview_acknowledged.get())
            self.gui.preview_acknowledged.set(True)
            self.run_action(self.gui.run_in_powershell)
            self.assertIn(tmp, question.call_args.args[1])
            self.assertIn("--apply --yes --expect-plan " + "a" * 64, start.call_args.args[0])
            self.assertNotIn("--yes", self.gui.get_preview())
            self.assertIsNone(self.gui.preview_plan)

    def test_path_change_and_failed_rescan_remove_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.gui.root_path.set(tmp)
            plan = self._sample_preview(tmp)
            for change in [lambda: self.gui.config_path.set("changed.yaml"),
                           lambda: self.gui.root_path.set(tmp + "-b"),
                           lambda: self.gui._finish_preview_failure("read failed")]:
                self.gui.preview_plan = plan
                self.gui.preview_acknowledged.set(True)
                self.gui.preview_table.insert("", "end", values=("old",))
                self.run_action(change)
                self.assertFalse(self.gui.preview_table.get_children())
                self.assertIsNone(self.gui.preview_plan)
                self.assertFalse(self.gui.preview_acknowledged.get())

    def test_failed_current_report_never_opens_an_earlier_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch("launcher_gui.os.startfile", create=True) as opened:
            self.gui.root_path.set(tmp)
            older = Path(tmp) / "整理报告.xlsx"
            older.write_bytes(b"old")
            current = Path(tmp) / "整理报告-001.xlsx"
            current.write_bytes(b"new")
            for path in (current, None):
                event = launcher_gui.OperationProgress("complete", status="success", report_path=str(path or ""))
                self.gui._handle_ui_event("operation_progress", (event,))
                self.gui.open_report()
                opened.assert_called_once_with(current)
            self.gui._finish_preview_failure("retry")
            self.gui.open_report()
            opened.assert_called_once_with(current)

    def test_undo_confirms_correct_batch_without_exposing_yes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            self.gui, "start_background_command"
        ) as start, patch("launcher_gui.messagebox.askyesno", side_effect=[False, True]) as question:
            self.gui.root_path.set(tmp)
            plan = PreviewPlan(Path(tmp), "b" * 64, run_id="batch-85", time="today", moves=3)
            settings = self.gui.settings_for_mode("undo-last")
            self.assertFalse(self.gui.undo_acknowledged.get())
            self.gui.undo_acknowledged.set(True)
            self.run_action(lambda: self.gui._confirm_undo(plan, settings, True))
            start.assert_not_called()
            self.assertIn("batch-85", question.call_args.args[1])
            self.gui.undo_acknowledged.set(True)
            self.run_action(lambda: self.gui._confirm_undo(plan, settings, True))
            self.assertIn("--undo-last --yes --expect-plan " + "b" * 64, start.call_args.args[0])
            self.assertNotIn("--yes", self.gui.get_preview())

    def test_structured_failure_never_replaced_by_green_success(self):
        with patch.object(self.gui, "show_feedback") as show:
            self.run_action(lambda: self.gui._finish_background_operation(0, "failed"))
            self.assertEqual(show.call_args.args[1], "error")

    def test_no_changes_does_not_show_a_failed_or_completed_batch(self):
        with patch.object(self.gui, "show_feedback") as show:
            self.run_action(lambda: self.gui._finish_background_operation(0, "no_changes"))
            self.assertEqual(show.call_args.args[1], "info")
            self.assertIn("没有待整理项目", show.call_args.args[0])

    def test_background_scan_reports_progress_without_blocking_tk(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.gui.root_path.set(tmp)

            def fake_preview(_settings, progress_callback):
                progress_callback({"phase": "scan", "current": 1, "total": 1, "message": "sample"})
                progress_callback({"phase": "complete", "current": 0, "total": 0, "message": "done", "status": "success"})
                return PreviewPlan(Path(tmp), "a" * 64)

            with patch("launcher_gui.run_preview", side_effect=fake_preview):
                self.run_action(self.gui.scan_preview)
                self.run_until(lambda: "扫描预览完成" in self.gui.feedback_label.cget("text"))

        self.assertEqual(self.gui.preview_summary_label.cget("text"), "共 0 项")
        self.assertEqual(self.gui.operation_phase_label.cget("text"), "3  任务完成")

    def test_legacy_script_without_progress_events_falls_back_to_exit_code(self):
        self.run_action(lambda: self.gui._finish_background_operation(0, ""))

        self.assertIn("后台任务已完成", self.gui.feedback_label.cget("text"))
        self.assertEqual(self.gui.operation_phase_label.cget("text"), "3  任务完成")

    def test_structured_partial_result_stays_inline(self):
        self.run_action(lambda: self.gui._finish_background_operation(0, "partial"))

        self.assertIn("任务部分成功", self.gui.feedback_label.cget("text"))
        self.assertEqual(self.gui.operation_phase_label.cget("text"), "3  任务完成")

    def test_restart_resets_progress_display_to_zero(self):
        self.open_window()
        self.gui.manual_update_info = self.info
        self.gui.update_downloaded_label.configure(text="5.0 MB / 20.0 MB")
        self.gui.update_percent_label.configure(text="25%")

        with patch("launcher_gui.threading.Thread"):
            self.run_action(self.gui.start_update_download)

        self.assertEqual(self.gui.update_downloaded_label.cget("text"), "0 B")
        self.assertEqual(self.gui.update_percent_label.cget("text"), "0%")
        self.gui._release_update_lock()

    def test_automatic_check_does_not_replace_active_download(self):
        self.open_window()
        active_info = SimpleNamespace(version="8.8.8", notes=["active"])
        self.gui.manual_update_info = active_info
        self.gui._set_update_window_state("downloading", "8.8.8")

        self.run_action(lambda: self.gui.offer_update(self.info))

        self.assertIs(self.gui.manual_update_info, active_info)
        self.assertEqual(self.gui.update_latest_version, "8.8.8")

    def test_main_close_during_download_only_raises_update_window(self):
        self.open_window()
        self.gui._set_update_window_state("downloading", "9.9.9")

        with patch.object(self.gui, "_raise_update_window") as raised:
            self.run_action(self.gui.on_close)

        raised.assert_called_once_with()
        self.assertTrue(bool(self.root.winfo_exists()))

    def test_start_update_stays_in_main_page_and_cancel_releases_gate(self):
        self.open_window()
        cancelled = threading.Event()

        def fake_download(_info, cancel_event, progress_callback):
            progress_callback(
                DownloadProgress("downloading", 1024, 4096, 1.0, 1024.0, 3.0)
            )
            if not cancel_event.wait(2.0):
                raise TimeoutError("cancel event was not set")
            cancelled.set()
            raise UpdateCancelled(Path("unused.zip"))

        with patch("launcher_gui.download_update", side_effect=fake_download):
            self.gui.manual_update_info = self.info
            self.run_action(self.gui.start_update_download)
            self.run_until(lambda: self.gui.update_status == "downloading")
            self.assertFalse(self.gui.operation_gate.begin_task())
            self.assertEqual(self.gui.active_page, "update")
            self.assertIsNone(self.root.grab_current())
            self.run_action(self.gui.stop_update_download)
            self.run_until(lambda: self.gui.update_status == "cancelled")

        self.assertTrue(cancelled.is_set())
        self.assertIsNone(self.gui.update_overlay)
        self.assertIsNone(self.root.grab_current())
        self.assertTrue(self.gui.operation_gate.begin_task())
        self.gui.operation_gate.end_task()

    def test_completed_download_and_stop_interleave_at_uncancellable_boundary(self):
        self.open_window()
        reached_install = threading.Event()
        finish_install = threading.Event()

        def wait_at_install(*_args):
            # Keep the worker at the exact boundary under test. Otherwise its immediate
            # PermissionError and the preparing event can arrive in the same Tk poll.
            reached_install.set()
            if not finish_install.wait(self.TIMEOUT_MS / 1000):
                raise TimeoutError("installation check was not released")
            return False

        with (
            patch("launcher_gui.download_update", return_value=Path("update.zip")),
            patch.object(launcher_gui.sys, "frozen", True, create=True),
            patch("launcher_gui.os.access", side_effect=wait_at_install),
        ):
            self.gui.manual_update_info = self.info
            try:
                self.run_action(self.gui.start_update_download)
                self.run_until(lambda: reached_install.is_set() and self.gui.update_status == "preparing_install")
                cancel_event = self.gui.update_cancel_event
                self.run_action(self.gui.stop_update_download)
                self.assertEqual(self.gui.update_status, "preparing_install")
                self.assertFalse(cancel_event.is_set())
                self.assertIsNone(self.root.grab_current())
            finally:
                finish_install.set()
            self.run_until(lambda: self.gui.update_status == "failed")

    def test_preparing_install_disables_action_button(self):
        self.open_window()

        self.run_action(
            lambda: self.gui._set_update_window_state("preparing_install", "9.9.9")
        )

        self.assertEqual(self.gui.update_action_button.cget("text"), "正在安装…")
        self.assertEqual(self.gui.update_action_button.cget("state"), "disabled")

    def test_failed_update_button_says_restart_update(self):
        self.open_window()

        self.run_action(lambda: self.gui._set_update_window_state("failed"))

        self.assertEqual(self.gui.update_action_button.cget("text"), "重新开始更新")

    def test_update_overlay_redirects_to_main_window_update_page(self):
        self.run_action(self.gui._show_update_overlay)

        self.assertIsNone(self.gui.update_overlay)
        self.assertEqual(self.gui.active_page, "update")

    def test_close_protocol_keeps_window_open_while_downloading(self):
        self.open_window()
        window = self.gui.update_window
        self.gui._set_update_window_state("downloading", "9.9.9")

        self.run_action(self.gui.close_update_window)

        self.assertIs(self.gui.update_window, window)
        self.assertTrue(bool(window.winfo_exists()))

    def test_automatic_and_manual_discovery_share_download_entry(self):
        self.open_window()

        with patch.object(self.gui, "start_update_download") as start:
            self.run_action(lambda: self.gui.offer_update(self.info))
            self.assertEqual(self.gui.update_status, "available")
            self.run_action(self.gui.update_action_button.invoke)
            self.assertEqual(start.call_count, 1)

        with patch.object(self.gui, "start_update_download") as start:
            self.run_action(lambda: self.gui._finish_manual_update_check(self.info))
            self.run_action(self.gui.update_action_button.invoke)
            self.assertEqual(start.call_count, 1)

    def test_background_check_workers_never_call_tk(self):
        auto_token = self.gui._next_update_check_generation()
        manual_token = self.gui._next_update_check_generation()

        with (
            patch("launcher_gui.fetch_update_info_with_retry", return_value=self.info),
            patch.object(self.root, "after", side_effect=AssertionError("Tk API from worker")),
        ):
            auto = threading.Thread(
                target=self.gui._check_for_updates_worker,
                args=(auto_token,),
            )
            manual = threading.Thread(
                target=self.gui._manual_update_check_worker,
                args=(manual_token,),
            )
            auto.start()
            manual.start()
            auto.join(2.0)
            manual.join(2.0)

        self.assertFalse(auto.is_alive())
        self.assertFalse(manual.is_alive())

    def test_background_check_failures_never_call_tk(self):
        auto_token = self.gui._next_update_check_generation()
        manual_token = self.gui._next_update_check_generation()

        with (
            patch(
                "launcher_gui.fetch_update_info_with_retry",
                side_effect=OSError("network failed"),
            ),
            patch.object(self.gui, "_log_update_check_failure"),
            patch.object(self.root, "after", side_effect=AssertionError("Tk API from worker")),
        ):
            auto = threading.Thread(
                target=self.gui._check_for_updates_worker,
                args=(auto_token,),
            )
            manual = threading.Thread(
                target=self.gui._manual_update_check_worker,
                args=(manual_token,),
            )
            auto.start()
            manual.start()
            auto.join(2.0)
            manual.join(2.0)

        self.assertFalse(auto.is_alive())
        self.assertFalse(manual.is_alive())

    def test_source_download_never_starts_installer_or_overwrites_source(self):
        with patch("launcher_gui.download_update", return_value=Path("downloaded.zip")), patch(
            "launcher_gui.subprocess.Popen"
        ) as process, patch("launcher_gui.shutil.copy2") as replace_file, patch.object(
            self.gui, "_enqueue_ui_event"
        ) as enqueue:
            self.gui._download_and_start_update(self.info)
        enqueue.assert_called_once_with("source_downloaded", Path("downloaded.zip"), self.info.version)
        process.assert_not_called()
        replace_file.assert_not_called()

    def test_config_page_cannot_be_entered_during_update(self):
        self.open_window()
        for phase in launcher_gui.UPDATING:
            self.gui._set_update_window_state(phase)
            self.run_action(self.gui.show_config_page)
            self.assertNotEqual(self.gui.active_page, "config")
            self.assertEqual(self.gui.config_nav_button.cget("state"), "disabled")
        self.gui._finish_update_cancelled()
        self.run_action(self.gui.show_config_page)
        self.assertEqual(self.gui.active_page, "config")
        self.assertEqual(self.gui.config_nav_button.cget("state"), "normal")

    def test_config_editor_blocks_corrupt_and_changed_user_config(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.gui, "base_dir", Path(tmp)):
            base = Path(tmp)
            (base / "config.default.yaml").write_bytes((app_base_dir() / "config.default.yaml").read_bytes())
            user = base / "user_config.yaml"
            user.write_bytes(b"categories: [")
            self.run_action(self.gui.load_config_editor)
            self.assertFalse(self.gui.save_config_editor())
            self.assertEqual(user.read_bytes(), b"categories: [")
            user.write_bytes(b"{}")
            self.run_action(self.gui.load_config_editor)
            user.write_bytes(b'{"categories":{"New":{"custom":true,"keywords":["keep"]}}}')
            self.assertFalse(self.gui.save_config_editor())
            self.assertIn(b"keep", user.read_bytes())

    def test_config_editor_roundtrip_preserves_disabled_custom_alias_and_invalidates_plan(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(self.gui, "base_dir", Path(tmp)):
            base = Path(tmp)
            (base / "config.default.yaml").write_bytes((app_base_dir() / "config.default.yaml").read_bytes())
            (base / "user_config.yaml").write_text(
                '{"categories":{"刀叉":{"notes":"自定义说明"}}}', encoding="utf-8",
            )
            self.run_action(self.gui.load_config_editor)
            entry = self.gui.config_entries["刀叉"]
            entry["keywords"].append({"text": "餐具", "official": False, "enabled": False})
            self.gui.preview_plan = self._sample_preview(tmp)
            self.assertTrue(self.gui.save_config_editor())
            self.assertIsNone(self.gui.preview_plan)
            self.run_action(self.gui.load_config_editor)
            alias = next(x for x in self.gui.config_entries["刀叉"]["keywords"] if x["text"] == "餐具")
            self.assertFalse(alias["enabled"])
            self.assertFalse(alias["official"])
            self.assertEqual(self.gui.loaded_user_config["categories"]["刀叉"]["notes"], "自定义说明")

    def test_download_worker_failure_never_calls_tk(self):
        self.open_window()
        self.gui.update_cancel_event = threading.Event()
        # Reclaim fonts from earlier windows on the Tk thread. During join() this
        # thread cannot service a Tk destructor triggered by GC in the worker.
        gc.collect()

        with (
            patch("launcher_gui.download_update", return_value=Path("update.zip")),
            patch("launcher_gui.os.access", return_value=True),
            patch.object(launcher_gui.sys, "frozen", True, create=True),
            patch("launcher_gui.Path.is_file", return_value=True),
            patch("launcher_gui.shutil.copy2", return_value=Path("updater.exe")),
            patch("launcher_gui.subprocess.Popen", side_effect=OSError("launch failed")),
            patch.object(self.root, "after", side_effect=AssertionError("Tk API from worker")),
        ):
            worker = threading.Thread(
                target=self.gui._download_and_start_update,
                args=(self.info,),
            )
            worker.start()
            worker.join(2.0)

        self.assertFalse(worker.is_alive())
        self.assertEqual(self.gui.ui_event_queue.get_nowait(), ("render_preparing", ("9.9.9",)))
        self.assertEqual(self.gui.ui_event_queue.get_nowait(), ("download_failed", ("launch failed",)))

    def test_old_success_and_failure_check_results_are_ignored(self):
        self.open_window()
        old_token = self.gui._next_update_check_generation()
        latest_token = self.gui._next_update_check_generation()
        latest_info = SimpleNamespace(version="9.9.8", notes=["latest"])
        old_info = SimpleNamespace(version="9.9.7", notes=["old"])

        self.gui._enqueue_ui_event("check_success", latest_token, latest_info, True)
        self.gui._enqueue_ui_event("check_success", old_token, old_info, True)
        self.gui._enqueue_ui_event("check_failure", old_token, "old failure", True)
        self.run_until(lambda: self.gui.manual_update_info is latest_info)

        self.assertIs(self.gui.manual_update_info, latest_info)
        self.assertEqual(self.gui.update_status, "available")

    def test_newer_auto_check_clears_superseded_manual_check_latch(self):
        self.open_window()
        manual_started = threading.Event()
        release_manual = threading.Event()
        auto_started = threading.Event()
        release_auto = threading.Event()
        latest_info = SimpleNamespace(version=self.gui.version, notes=[])
        stale_manual_info = SimpleNamespace(version="9.9.9", notes=["stale manual"])

        def fetch():
            if not manual_started.is_set():
                manual_started.set()
                if not release_manual.wait(2.0):
                    raise TimeoutError("manual check was not released")
                return stale_manual_info
            auto_started.set()
            if not release_auto.wait(2.0):
                raise TimeoutError("auto check was not released")
            return latest_info

        with patch("launcher_gui.fetch_update_info_with_retry", side_effect=fetch):
            self.run_action(self.gui.start_manual_update_check)
            self.assertTrue(manual_started.wait(2.0))
            self.run_action(self.gui.check_for_updates_async)
            self.assertTrue(auto_started.wait(2.0))
            release_manual.set()
            self.run_until(lambda: not self.gui.manual_update_check_running)
            self.assertEqual(self.gui.update_status, "checking")
            release_auto.set()
            self.run_until(lambda: self.gui.update_status == "latest")

        self.assertFalse(self.gui.manual_update_check_running)
        self.assertIsNone(self.gui.manual_update_info)
        self.assertEqual(self.gui.update_status, "latest")

    def test_failed_latest_check_clears_stale_download_info(self):
        self.open_window()
        token = self.gui._next_update_check_generation()
        self.gui.manual_update_info = self.info

        self.gui._enqueue_ui_event("check_failure", token, "network failed", True)
        self.run_until(lambda: self.gui.update_status == "failed")

        self.assertIsNone(self.gui.manual_update_info)

    def test_manual_check_result_updates_hidden_update_page(self):
        self.open_window()
        token = self.gui._next_update_check_generation()
        self.gui._set_update_window_state("checking")
        self.run_action(self.gui.close_update_window)

        self.gui._enqueue_ui_event("check_success", token, self.info, True)
        self.run_action(self.gui._poll_ui_events)

        self.assertIs(self.gui.manual_update_info, self.info)
        self.assertTrue(self.gui._update_window_is_open())
        self.assertEqual(self.gui.active_page, "tasks")

    def test_check_result_after_download_start_is_ignored(self):
        self.open_window()
        token = self.gui._next_update_check_generation()
        stale_info = SimpleNamespace(version="9.9.7", notes=["stale"])
        self.gui.manual_update_info = self.info

        with patch("launcher_gui.threading.Thread"):
            self.run_action(self.gui.start_update_download)
        self.gui._enqueue_ui_event("check_success", token, stale_info, True)
        self.run_action(self.gui._poll_ui_events)

        self.assertEqual(self.gui.update_status, "downloading")
        self.assertIs(self.gui.manual_update_info, self.info)
        self.gui._release_update_lock()

    def test_ui_events_are_dropped_after_app_closing(self):
        self.run_action(self.gui._prepare_app_close)
        self.gui._enqueue_ui_event("check_success", 999, self.info, True)

        self.gui._poll_ui_events()

        self.assertTrue(self.gui.ui_event_queue.empty())
        self.assertIsNone(self.gui.manual_update_info)
        self.assertIsNone(self.gui.ui_poll_after_id)
        self.gui.app_closing = False

    def test_ui_poll_is_scheduled_once_and_not_rescheduled_after_close(self):
        self.assertIsNotNone(self.gui.ui_poll_after_id)
        current_id = self.gui.ui_poll_after_id

        self.gui._ensure_ui_poll()
        self.assertEqual(self.gui.ui_poll_after_id, current_id)

        self.gui.app_closing = True
        self.gui._poll_ui_events()
        self.assertIsNone(self.gui.ui_poll_after_id)
        self.gui.app_closing = False
        self.gui._ensure_ui_poll()

    def test_ui_poll_uses_approved_250ms_interval(self):
        if self.gui.ui_poll_after_id is not None:
            self.root.after_cancel(self.gui.ui_poll_after_id)
            self.gui.ui_poll_after_id = None

        with patch.object(self.root, "after", return_value="poll-id") as after:
            self.gui._ensure_ui_poll()

        after.assert_called_once_with(250, self.gui._poll_ui_events)
        self.gui.ui_poll_after_id = None


if __name__ == "__main__":
    unittest.main()

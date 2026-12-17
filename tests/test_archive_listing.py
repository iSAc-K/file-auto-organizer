"""Archive planning never passes a console-only command to the GUI extractor."""
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import file_helper as core


class ArchiveListingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="organizer-list-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.root = base / "订单 1217"
        self.root.mkdir()
        self.winrar = base / "WinRAR.exe"
        self.rar = base / "Rar.exe"
        self.unrar = base / "UnRAR.exe"
        self.tar = base / "System32" / "tar.exe"
        self.tar.parent.mkdir()
        for tool in (self.winrar, self.rar, self.unrar, self.tar):
            tool.touch()
        self.path = self.root / "原始 A.RAR"
        self.path.touch()
        self.outer = "1216-刀叉-2单-3个"
        self.member = self.outer + "\\内层-军牌项链-88单-99个.txt"

    def test_plan_lists_with_console_and_keeps_winrar_for_extraction(self):
        result = subprocess.CompletedProcess([], 0, (self.member + "\r\n").encode(), b"warning\n")
        with patch.object(core, "find_winrar", return_value=self.winrar), \
                patch.object(core, "find_unrar", return_value=self.unrar), \
                patch.object(subprocess, "run", return_value=result) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            items, groups = core.build_plan(self.root, core.DEFAULT_CONFIG, "dry-run", self.root / "run.csv")
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[:2], [str(self.rar), "lb"])
        self.assertIn("-p-", command)
        self.assertIn("-scfr", command)
        self.assertEqual(command[-1], str(self.path))
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(items[0].archive_tool, self.winrar)
        self.assertEqual(items[0].archive_entries, [self.member])
        self.assertEqual(items[0].original_name, self.outer)
        self.assertEqual(groups[0].final_name, "1-" + self.outer)
        self.assertFalse(any(p.is_dir() for p in self.root.iterdir()))

    def test_unrar_is_only_a_fallback_for_rar(self):
        tool, _ = core.choose_archive_tool(self.path, None, self.unrar)
        self.assertEqual(tool, self.unrar)
        result = subprocess.CompletedProcess([], 0, self.member.encode(), b"")
        with patch.object(subprocess, "run", return_value=result) as run:
            self.assertEqual(core.run_archive_list(tool, self.path), (True, [self.member], ""))
        self.assertEqual(run.call_args.args[0][:2], [str(self.unrar), "lb"])
        for suffix in (".7z", ".zip"):
            self.assertIsNone(core.choose_archive_tool(self.path.with_suffix(suffix), None, self.unrar)[0])

    def test_7z_and_rar_without_console_use_windows_tar_list_only(self):
        encoded = b"order/sample.txt\r\norder/\r\n"
        result = subprocess.CompletedProcess([], 0, encoded, b"")
        with patch.dict(os.environ, {"SystemRoot": str(self.tar.parent.parent)}), \
                patch.object(subprocess, "run", return_value=result) as run:
            for path in (self.path.with_suffix(".7Z"), self.path):
                if path == self.path:
                    self.rar.unlink()
                self.assertEqual(core.run_archive_list(self.winrar, path),
                                 (True, ["order/sample.txt", "order/"], ""))
                self.assertEqual(run.call_args.args[0], [str(self.tar), "-tf", str(path)])

    def test_missing_console_never_retries_lb_on_winrar(self):
        self.rar.unlink()
        with patch.object(core, "find_windows_tar", return_value=None), patch.object(subprocess, "run") as run:
            for suffix in (".rar", ".7z"):
                ok, entries, message = core.run_archive_list(self.winrar, self.path.with_suffix(suffix))
                self.assertFalse(ok)
                self.assertEqual(entries, [])
                self.assertIn("tar.exe", message)
            run.assert_not_called()

    def test_zip_stays_on_stdlib(self):
        path = self.path.with_suffix(".ZIP")
        with zipfile.ZipFile(path, "x") as zf:
            zf.writestr(self.outer + "/文件.txt", b"payload")
        with patch.object(subprocess, "run") as run:
            self.assertEqual(core.run_archive_list(self.winrar, path), (True, [self.outer + "/文件.txt"], ""))
            run.assert_not_called()

    def test_no_partial_or_garbled_names_on_failure(self):
        for result, reason in (
            (subprocess.CompletedProcess([], 11, b"partial", "密码不正确".encode()), "密码"),
            (subprocess.CompletedProcess([], 0, b"", b"diagnostic"), "空"),
            (subprocess.CompletedProcess([], 0, b"bad\xffname", b""), "编码"),
            (subprocess.TimeoutExpired("Rar.exe", 15), "超时"),
            (OSError("not available"), "无法运行"),
        ):
            with self.subTest(reason=reason), patch.object(subprocess, "run", side_effect=[result]):
                ok, entries, error = core.run_archive_list(self.winrar, self.path)
                self.assertFalse(ok)
                self.assertEqual(entries, [])
                self.assertIn(reason, error)

    def test_broken_rar_does_not_exclude_other_sources(self):
        (self.root / self.outer).mkdir()
        with patch.object(core, "find_winrar", return_value=self.winrar), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("Rar.exe", 15)), \
                contextlib.redirect_stdout(io.StringIO()):
            log = self.root / "run.csv"
            items, groups = core.build_plan(self.root, core.DEFAULT_CONFIG, "dry-run", log)
        self.assertTrue(items[0].plan_failed)
        self.assertIn("超时", items[0].skip_reason)
        self.assertEqual([g.final_name for g in groups], ["1-" + self.outer])
        self.assertIn("plan_extract", log.read_text(encoding="utf-8-sig"))
        self.assertFalse((self.root / core.RUN_LOG_NAME).exists())

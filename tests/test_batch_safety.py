"""Regression tests use only disposable roots, never the user's saved launcher paths."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from unittest.mock import patch

import file_helper as core
from config_manager import exclusive_file_lock


class BatchSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="organizer-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.log = self.root / core.RUN_LOG_NAME

    def cli(self, *args, code=0, answer="YES"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch("builtins.input", return_value=answer):
            result = core.main(["--root", str(self.root), *args])
        self.assertEqual(result, code, out.getvalue())
        return out.getvalue()

    def inspect(self, undo=False):
        output = self.cli("--preview-undo") if undo else self.cli("--dry-run", "--preview-json")
        return next(json.loads(line[len(core.PREVIEW_LINE_PREFIX):])
                    for line in output.splitlines() if line.startswith(core.PREVIEW_LINE_PREFIX))

    def apply(self, *args):
        preview = self.inspect()
        return self.cli("--apply", "--expect-plan", preview["token"], *args)

    def runs(self):
        return core.load_run_log(self.log)["runs"]

    def folder(self, name):
        folder = self.root / name
        folder.mkdir()
        (folder / "marker.txt").write_text(name, encoding="utf-8")
        return folder

    def test_empty_apply_is_distinct_from_a_failed_archive(self):
        with patch.dict(os.environ, {core.PROGRESS_ENV_NAME: "jsonl"}):
            empty = self.cli("--apply")
            self.assertIn('"no_changes"', empty)
            self.assertFalse(self.log.exists())
            (self.root / "bad.zip").write_bytes(b"not a real archive")
            bad = self.cli("--apply", code=1)
            self.assertIn('"failed"', bad)
            self.assertEqual(self.runs()[-1]["status"], "failed")

    def test_failed_undo_retries_same_run_and_never_touches_older_run(self):
        self.folder("0507-刀叉-1单-2个")
        self.folder("0507-刀叉-2单-2个")
        self.apply()
        older = self.root / "1~2-0507-刀叉-3单-4个"
        self.folder("photo")
        self.apply()
        before = self.inspect(undo=True)
        conflict = self.folder("photo")
        self.cli("--undo-last", "--expect-plan", before["token"], code=1)
        self.assertFalse(self.runs()[-1]["undone"])
        self.assertEqual(before["run_id"], self.inspect(undo=True)["run_id"])
        conflict.rename(self.root / "spare")
        self.cli("--undo-last")
        self.assertTrue((self.root / "photo/marker.txt").exists())
        self.assertTrue(older.is_dir())
        self.assertEqual([r["undone"] for r in self.runs()], [False, True])

    def test_partial_undo_retries_only_incomplete_operations(self):
        self.folder("a")
        self.folder("b")
        self.apply()
        conflict = self.folder("a")
        self.cli("--undo-last")
        self.assertEqual(self.runs()[-1]["undo_status"], "partial")
        self.assertEqual(self.inspect(undo=True)["moves"], 1)
        conflict.rename(self.root / "hold")
        # An unrelated new object at the old target must not be moved on retry.
        self.folder("2-b")
        (self.root / "b").rename(self.root / "already-restored")
        self.cli("--undo-last")
        self.assertTrue((self.root / "2-b").exists())
        self.assertTrue((self.root / "a").exists())
        self.assertTrue(self.runs()[-1]["undone"])

    def test_undo_checkpoint_failure_rolls_back_current_move_for_retry(self):
        self.folder("a")
        self.apply()
        with patch.object(core, "safe_write_run_log", side_effect=core.RunLogWriteError("disk busy")):
            output = self.cli("--undo-last", code=1)
        self.assertIn("已回滚", output)
        self.assertTrue((self.root / "1-a" / "marker.txt").exists())
        self.assertFalse((self.root / "a").exists())
        self.assertFalse(self.runs()[-1]["undone"])
        self.cli("--undo-last")
        self.assertTrue((self.root / "a" / "marker.txt").exists())
        self.assertTrue(self.runs()[-1]["undone"])

    def test_undo_checkpoint_failure_never_overwrites_a_newly_occupied_target(self):
        self.folder("a")
        self.apply()

        def occupied(*_args):
            self.folder("1-a")
            raise core.RunLogWriteError("disk busy")

        with patch.object(core, "safe_write_run_log", side_effect=occupied):
            output = self.cli("--undo-last", code=1)
        self.assertIn("回滚未完成", output)
        for name in ("a", "1-a"):
            directory = self.root / name
            self.assertEqual((directory / "marker.txt").read_text(encoding="utf-8"), name)
            self.assertEqual(len(list(directory.iterdir())), 1)
        self.assertFalse(self.runs()[-1]["undone"])

    def test_checkpoint_failure_on_removing_empty_directory_is_retryable(self):
        self.folder("0507-刀叉-1单-1个")
        self.folder("0508-刀叉-1单-2个")
        self.apply()
        original = core.safe_write_run_log

        def fail_on_empty_directory(path, log):
            if log["runs"][-1]["operations"][0].get("undo_completed"):
                raise core.RunLogWriteError("disk busy")
            original(path, log)

        with patch.object(core, "safe_write_run_log", side_effect=fail_on_empty_directory):
            self.cli("--undo-last", code=1)
        self.assertEqual(self.inspect(undo=True)["moves"], 0)
        self.assertEqual(self.inspect(undo=True)["directories"], 1)
        self.cli("--undo-last")
        self.assertTrue(self.runs()[-1]["undone"])
        self.assertEqual(len([p for p in self.root.iterdir() if p.is_dir()]), 2)

    def test_duplicate_log_keys_stop_preview_and_real_undo(self):
        self.folder("a")
        self.apply()
        raw = self.log.read_text(encoding="utf-8")
        raw = raw.replace('"source_before":', '"source_before": "broken", "source_before":', 1)
        self.log.write_text(raw, encoding="utf-8")
        for mode in ("--preview-undo", "--undo-last"):
            self.assertIn("重复字段", self.cli(mode, code=1))
            self.assertTrue((self.root / "1-a").exists())
            self.assertFalse((self.root / "a").exists())
        self.assertIn("undo_error", (self.root / "rename_log.csv").read_text(encoding="utf-8-sig"))

    def test_log_change_while_waiting_for_yes_stops_before_first_move(self):
        self.folder("a")
        self.apply()
        raw = self.log.read_bytes()

        def change_log(_prompt):
            self.log.write_bytes(raw + b"\n")
            return "YES"

        with patch("builtins.input", side_effect=change_log), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(core.main(["--root", str(self.root), "--undo-last"]), 1)
        self.assertEqual(self.log.read_bytes(), raw + b"\n")
        self.assertTrue((self.root / "1-a").is_dir())
        self.assertFalse((self.root / "a").exists())

    def test_invalid_operations_stop_whole_undo_before_first_move(self):
        self.folder("a")
        self.folder("b")
        self.apply()
        initial = self.log.read_text(encoding="utf-8")
        for invalid in [None, [], {"action": "move"}, {"action": "oops", "target_after": str(self.root / "x")},
                        {"action": "create_dir", "target_after": str(self.root.parent)},
                        {"action": "create_dir", "target_after": str(self.root / "x"), "source_before": 4},
                        {"action": "move", "source_before": "abc", "target_after": str(self.root / "1-a")},
                        {"action": "move", "source_before": str(self.root), "target_after": str(self.root / "1-a")}]:
            with self.subTest(invalid=invalid):
                data = json.loads(initial)
                data["runs"][-1]["operations"][0] = invalid
                self.log.write_text(json.dumps(data), encoding="utf-8")
                self.cli("--undo-last", code=1)
                self.assertTrue((self.root / "2-b").exists())
                self.assertTrue((self.root / "1-a").exists())
        self.assertIn("undo_error", (self.root / "rename_log.csv").read_text(encoding="utf-8-sig"))

    def test_invalid_latest_run_does_not_fall_back(self):
        self.folder("a")
        self.apply()
        data = core.load_run_log(self.log)
        data["runs"].append(dict(data["runs"][0], run_id="new", operations=[]))
        core.safe_write_run_log(self.log, data)
        self.cli("--undo-last", code=1)
        self.assertTrue((self.root / "1-a").is_dir())

    def test_apply_rejects_changed_source_or_rules(self):
        self.folder("a")
        rules = self.root / "rules.yaml"
        rules.write_text("categories: {}\n", encoding="utf-8")
        args = ["--config", str(rules)]
        preview = self.cli("--dry-run", "--preview-json", *args)
        token = json.loads(preview.split(core.PREVIEW_LINE_PREFIX)[1].splitlines()[0])["token"]
        rules.write_text("sequence:\n  sort_by: modified_time\n", encoding="utf-8")
        self.cli("--apply", "--expect-plan", token, *args, code=1)
        token = self.inspect()["token"]
        self.folder("b")
        self.cli("--apply", "--expect-plan", token, code=1)
        self.assertFalse(self.log.exists())
        self.assertTrue((self.root / "a").exists())

    def test_undo_rejects_changed_run_after_confirmation(self):
        self.folder("a")
        self.apply()
        token = self.inspect(undo=True)["token"]
        self.apply()
        self.cli("--undo-last", "--expect-plan", token, code=1)
        self.assertFalse(any(r["undone"] for r in self.runs()))

    def test_concurrent_process_cannot_enter_confirmed_batch(self):
        self.folder("a")
        self.inspect()
        with exclusive_file_lock(self.root / ".organizer.lock"):
            result = subprocess.run(
                [sys.executable, "-B", core.__file__, "--root", str(self.root), "--apply"],
                input="YES\n", text=True, encoding="utf-8", capture_output=True, timeout=15,
                env={**os.environ, "PYTHONUTF8": "1"},
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("加锁", result.stdout)
            self.assertFalse(self.log.exists())
        self.apply()
        self.assertTrue(self.log.is_file())

    def test_stale_log_snapshot_cannot_erase_other_run(self):
        a, first = core.create_apply_run(self.root, self.log, [])
        core.create_apply_run(self.root, self.log, [])
        with self.assertRaises(core.RunLogWriteError):
            core.append_run_operation(self.log, a, first, {"action": "move"})
        self.assertEqual(len(self.runs()), 2)

    def test_zip_published_by_another_writer_is_preserved(self):
        self.folder("a")
        original = core.write_folder_zip
        competing = self.root / "1-a.zip"

        def race(folder, staged):
            original(folder, staged)
            with zipfile.ZipFile(competing, "x") as zf:
                zf.writestr("other.txt", b"unchanged")

        with patch("file_helper.write_folder_zip", side_effect=race):
            self.apply("--archive")
        with zipfile.ZipFile(competing) as zf:
            self.assertEqual(zf.read("other.txt"), b"unchanged")
        self.assertEqual([op["action"] for op in self.runs()[-1]["operations"]], ["move"])
        self.assertFalse(list(self.root.glob(".organizer-zip-*")))

    def test_unexpected_zip_failure_cannot_delete_other_output(self):
        self.folder("a")
        competing = self.root / "1-a.zip"

        def fail(_folder, _staged):
            competing.write_bytes(b"independent")
            raise OSError("write failed")

        with patch("file_helper.write_folder_zip", side_effect=fail):
            self.apply("--archive")
        self.assertEqual(competing.read_bytes(), b"independent")
        self.assertEqual(self.runs()[-1]["status"], "partial")

    def test_report_matches_real_operations(self):
        self.folder("a")
        self.folder("0507-刀叉-1单-2个")
        self.folder("0507-刀叉-2单-2个")
        self.apply()
        with zipfile.ZipFile(self.root / "整理报告-001.xlsx") as zf:
            sheet = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        rows = [[c.text or "" for c in row.findall(".//{*}t")] for row in sheet.findall(".//{*}row")]
        self.assertEqual(len(rows), 4)
        for row in rows[1:]:
            record = dict(zip(rows[0], row))
            self.assertEqual(record["是否跳过"], "否")
            self.assertEqual(record["跳过原因"], "")
            self.assertEqual(record["undo支持"], "是")

    def test_conflict_in_apply_report_matches_skipped_operations(self):
        a = self.folder("0507-刀叉-1单-2个")
        b = self.folder("0507-刀叉-2单-2个")
        conflict = self.folder("1~2-0507-刀叉-3单-4个")
        self.cli("--apply", code=1)
        with zipfile.ZipFile(self.root / core.REPORT_NAME) as zf:
            sheet = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        rows = [[c.text or "" for c in row.findall(".//{*}t")] for row in sheet.findall(".//{*}row")]
        records = {record["原始路径"]: record for record in (dict(zip(rows[0], row)) for row in rows[1:])}
        for source in (a, b):
            record = records[str(source)]
            self.assertEqual(record["是否跳过"], "是")
            self.assertIn("目标冲突", record["跳过原因"])
            self.assertEqual(record["undo支持"], "否")
            self.assertTrue(source.exists())
        self.assertEqual(list(conflict.iterdir()), [conflict / "marker.txt"])

    def test_report_failure_sends_empty_path_instead_of_previous_preview(self):
        self.folder("a")
        plan = self.inspect()
        old_report = Path(plan["report"])
        original = old_report.read_bytes()
        with patch.object(core, "write_organize_report", side_effect=PermissionError("file busy")), \
                patch.dict(os.environ, {core.PROGRESS_ENV_NAME: "jsonl"}):
            out = self.cli("--apply", "--expect-plan", plan["token"])
        events = [json.loads(line[len(core.PROGRESS_LINE_PREFIX):])
                  for line in out.splitlines() if line.startswith(core.PROGRESS_LINE_PREFIX)]
        self.assertEqual(events[-1]["status"], "success")
        self.assertEqual(events[-1]["report_path"], "")
        self.assertEqual(old_report.read_bytes(), original)
        self.assertTrue((self.root / "1-a").exists())
        self.assertIn("file busy", (self.root / "rename_log.csv").read_text(encoding="utf-8-sig"))

    def test_confirmations_and_incompatible_flags(self):
        self.folder("a")
        for args in [("--dry-run", "--yes"), ("--dry-run", "--archive"), ("--undo-last", "--archive"),
                     ("--preview-undo", "--yes"), ("--preview-undo", "--apply"), ("--apply", "--preview-json")]:
            self.cli(*args, code=2)
        self.cli("--dry-run")
        self.cli("--apply", answer="yes")
        self.assertFalse(self.log.exists())
        self.apply()
        self.cli("--undo-last", answer="yes")
        self.assertFalse(self.runs()[-1]["undone"])

    @unittest.skipUnless(core.find_winrar(), "需要本机 WinRAR")
    def test_same_outer_archives_preserve_both_sources_through_undo(self):
        outer = "0507-刀叉-1单-2个"
        originals = {}
        for label in ("A", "B"):
            path = self.root / (label + ".zip")
            with zipfile.ZipFile(path, "x") as zf:
                zf.writestr(f"{outer}/marker.txt", label)
            originals[path] = path.read_bytes()
        self.apply("--archive")
        output = self.root / "1~2-0507-刀叉-2单-4个"
        self.assertEqual(sorted(p.read_text() for p in output.rglob("marker.txt")), ["A", "B"])
        with zipfile.ZipFile(str(output) + ".zip") as zf:
            self.assertEqual(sorted(zf.read(p) for p in zf.namelist() if p.endswith("marker.txt")), [b"A", b"B"])
        self.assertEqual(self.runs()[-1]["status"], "success")
        self.cli("--undo-last")
        self.assertEqual((self.root / outer / "marker.txt").read_text(), "A")
        self.assertEqual((self.root / (outer + " (1)") / "marker.txt").read_text(), "B")
        self.assertTrue(Path(str(output) + ".zip").exists())
        for path, original in originals.items():
            self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(core.find_winrar(), "需要本机 WinRAR")
    def test_generated_zip_skipped_and_file_only_archive_uses_stem(self):
        old = "1~2-0507-刀叉-3单-4个"
        with zipfile.ZipFile(self.root / (old + ".zip"), "x") as zf:
            zf.writestr(old + "/old.txt", "old")
        with zipfile.ZipFile(self.root / "0508-刀叉-1单-2个.zip", "x") as zf:
            zf.writestr("List.xlsx", b"payload")
        plan = self.inspect()
        self.assertEqual(sorted(row["action"] for row in plan["rows"]), ["跳过", "重命名"])
        self.apply("--archive")
        target = "1-0508-刀叉-1单-2个"
        self.assertFalse((self.root / old).exists())
        self.assertEqual((self.root / target / "List.xlsx").read_bytes(), b"payload")
        with zipfile.ZipFile(self.root / (target + ".zip")) as zf:
            self.assertEqual(zf.read(target + "/List.xlsx"), b"payload")


if __name__ == "__main__":
    unittest.main()

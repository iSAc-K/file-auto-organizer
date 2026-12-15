import tempfile
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

import file_helper
import updater
from config_manager import save_user_config, exclusive_file_lock, CONFIG_LOCK
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from updater import InstallProgress, UpdateInstallError, apply_update_package


class UpdaterTests(unittest.TestCase):
    def test_reports_backup_install_and_complete_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            install.mkdir()
            (install / "program.txt").write_text("old", encoding="utf-8")
            package = root / "update.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("program.txt", "new")
                archive.writestr("extra.txt", "extra")
            events: list[InstallProgress] = []

            apply_update_package(package, install, progress_callback=events.append)

            phases = [event.phase for event in events]
            self.assertIn("backing_up", phases)
            self.assertIn("installing", phases)
            self.assertLess(
                max(index for index, phase in enumerate(phases) if phase == "backing_up"),
                min(index for index, phase in enumerate(phases) if phase == "installing"),
            )
            self.assertEqual(phases[-1], "complete")
            self.assertEqual(events[-1].completed_files, events[-1].total_files)

    def test_replaces_program_files_and_preserves_user_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            install.mkdir()
            (install / "file_helper.py").write_text("old", encoding="utf-8")
            (install / "user_config.yaml").write_text("mine", encoding="utf-8")
            package = root / "update.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("file_helper.py", "new")
                archive.writestr("user_config.yaml", "overwrite")

            apply_update_package(package, install)

            self.assertEqual((install / "file_helper.py").read_text(encoding="utf-8"), "new")
            self.assertEqual((install / "user_config.yaml").read_text(encoding="utf-8"), "mine")

    def test_rejects_zip_slip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            package = root / "update.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("../outside.txt", "bad")
            with self.assertRaises(ValueError):
                apply_update_package(package, root / "install")
            self.assertFalse((root / "outside.txt").exists())

    def test_restores_current_file_when_copy_fails_after_partial_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            install.mkdir()
            target = install / "file_helper.py"
            target.write_text("old-complete-content", encoding="utf-8")
            package = root / "update.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("file_helper.py", "new-content")

            real_copy2 = __import__("shutil").copy2
            failed_once = False

            def failing_copy(source, destination, *args, **kwargs):
                nonlocal failed_once
                source_path = Path(source)
                destination_path = Path(destination)
                if not failed_once and source_path.name == "file_helper.py" and destination_path == target:
                    failed_once = True
                    destination_path.write_text("partial", encoding="utf-8")
                    raise OSError("simulated interrupted copy")
                return real_copy2(source, destination, *args, **kwargs)

            with patch("updater.shutil.copy2", side_effect=failing_copy):
                with self.assertRaises(UpdateInstallError) as caught:
                    apply_update_package(package, install)

            self.assertIn("simulated interrupted copy", str(caught.exception.install_error))
            self.assertIsNone(caught.exception.rollback_error)
            self.assertFalse(caught.exception.backup_dir.exists())
            self.assertEqual(target.read_text(encoding="utf-8"), "old-complete-content")

    def test_failed_rollback_reports_error_and_preserves_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = root / "install"
            install.mkdir()
            target = install / "program.txt"
            target.write_text("old", encoding="utf-8")
            package = root / "update.zip"
            with zipfile.ZipFile(package, "w") as archive:
                archive.writestr("program.txt", "new")
            events: list[InstallProgress] = []
            real_copy2 = __import__("shutil").copy2
            install_failed = False

            def failing_install_and_restore(source, destination, *args, **kwargs):
                nonlocal install_failed
                source_path = Path(source)
                destination_path = Path(destination)
                if source_path.name == "program.txt" and destination_path == target:
                    if not install_failed:
                        install_failed = True
                        target.write_text("partial", encoding="utf-8")
                        raise OSError("install copy failed")
                    raise OSError("rollback copy failed")
                return real_copy2(source, destination, *args, **kwargs)

            with patch("updater.shutil.copy2", side_effect=failing_install_and_restore):
                with self.assertRaises(UpdateInstallError) as caught:
                    apply_update_package(package, install, progress_callback=events.append)

            error = caught.exception
            self.assertIn("rolling_back", [event.phase for event in events])
            self.assertTrue(error.backup_dir.exists())
            self.assertIsNotNone(error.rollback_error)
            self.assertEqual(target.read_text(encoding="utf-8"), "partial")
            __import__("shutil").rmtree(error.backup_dir, ignore_errors=True)


    def test_wait_for_live_process_and_exited_process(self):
        with subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.6)"],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as child:
            with self.assertRaises(TimeoutError):
                updater.wait_for_process(child.pid, 0.05)
            self.assertIsNone(child.poll())
            if os.name == "nt":
                start = time.monotonic()
                updater.wait_for_process(child.pid, 5.0)
                self.assertIsNotNone(child.poll())
                self.assertGreater(time.monotonic() - start, 0.1)
            child.wait(timeout=5)
        updater.wait_for_process(child.pid, 1)
        with self.assertRaises(ValueError):
            updater.wait_for_process(0)

    def test_one_rollback_error_does_not_prevent_earlier_restores(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "install"
            dest.mkdir()
            package = base / "update.zip"
            with zipfile.ZipFile(package, "x") as zf:
                for label in ("A", "B", "C"):
                    (dest / label).write_bytes(b"old")
                    zf.writestr(label, b"new")
            real_copy = shutil.copy2
            calls = []

            def copy(source, target, *args, **kwargs):
                if target.parent == dest:
                    calls.append(target.name)
                    if target.name == "C":
                        raise PermissionError("busy")
                return real_copy(source, target, *args, **kwargs)

            with patch("updater.shutil.copy2", side_effect=copy), patch.object(
                tempfile, "tempdir", str(base)
            ), self.assertRaises(UpdateInstallError) as caught:
                apply_update_package(package, dest)
            self.assertIn("C", str(caught.exception.rollback_error))
            self.assertEqual(calls, ["A", "B", "C", "C", "B", "A"])
            self.assertTrue(caught.exception.backup_dir.exists())
            for label in ("A", "B", "C"):
                self.assertEqual((dest / label).read_bytes(), b"old")

    def test_upgrade_keeps_user_aliases_sort_order_flags_and_custom_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "install"
            dest.mkdir()
            config = dest / "config.default.yaml"
            official = {
                "category_priority": ["标准", "停用品类"],
                "categories": {
                    "标准": {"keywords": ["常规", "旧名"], "merge_enabled": True},
                    "停用品类": {"keywords": ["停用"], "merge_enabled": True},
                },
            }
            config.write_text(json.dumps(official), encoding="utf-8")
            (dest / updater.DEFAULT_HASH).write_text(hashlib.sha256(config.read_bytes()).hexdigest())
            user = dest / "user_config.yaml"
            save_user_config(user, {
                "category_order": ["用户品类", "标准", "停用品类"],
                "categories": {
                    "用户品类": {"custom": True, "keywords": ["定制款"], "merge_enabled": True},
                    "标准": {"added_keywords": ["自定义叫法", "不再识别"], "merge_enabled": False,
                           "disabled_keywords": ["旧名", "不再识别"]},
                    "停用品类": {"enabled": False},
                },
            })
            raw_user = user.read_bytes()
            legacy = dest / "config.yaml"
            legacy.write_bytes(b"legacy")
            custom_path = dest / "shop.yaml"
            custom_path.write_bytes(b"custom")
            (dest / "launcher_settings.json").write_text(json.dumps({"config_path": str(custom_path)}))
            official["categories"].update({
                "新增": {"keywords": ["新词"], "merge_enabled": False},
                "用户品类": {"keywords": ["厂商别名"], "merge_enabled": False},
            })
            package = base / "update.zip"
            with zipfile.ZipFile(package, "x") as zf:
                zf.writestr("app/config.default.yaml", json.dumps(official))
                zf.writestr("app/USER_CONFIG.YAML", "replace")
                zf.writestr("app/config.yaml", "replace")
                zf.writestr("app/shop.yaml", "replace")
                zf.writestr("app/launcher_settings.json", "replace")
                zf.writestr("app/program.txt", "new")
            apply_update_package(package, dest)
            self.assertEqual((dest / "program.txt").read_text(), "new")
            self.assertEqual(user.read_bytes(), raw_user)
            self.assertEqual(legacy.read_bytes(), b"legacy")
            self.assertEqual(custom_path.read_bytes(), b"custom")
            self.assertEqual(json.loads((dest / "launcher_settings.json").read_text())["config_path"], str(custom_path))
            backup = next((dest / updater.RULE_BACKUPS).glob("*/user_config.yaml"))
            self.assertEqual(backup.read_bytes(), raw_user)
            effective = file_helper.load_config(config)
            self.assertEqual(effective["category_priority"], ["用户品类", "标准", "新增"])
            self.assertEqual(file_helper.detect_category("定制款", effective)[:3], ("用户品类", "定制款", True))
            self.assertEqual(file_helper.detect_category("自定义叫法", effective)[:3], ("标准", "自定义叫法", False))
            for word in ["旧名", "停用", "不再识别"]:
                self.assertFalse(file_helper.detect_category(word, effective)[1])

    def test_factory_payload_authorizes_only_pristine_defaults_across_two_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "app"
            dest.mkdir()
            local = dest / updater.DEFAULT_RULES
            user = dest / "user_config.yaml"
            user.write_text('{"categories":{"A":{"added_keywords":["mine"]}}}', encoding="utf-8")
            before = user.read_bytes()
            previous_hash = ""
            for index in range(3):
                package = root / f"update-{index}.zip"
                official = json.dumps({"categories": {"A": {"keywords": [f"word{index}"]}}}).encode()
                with zipfile.ZipFile(package, "x") as zf:
                    zf.writestr("App/" + updater.FACTORY_RULES.as_posix(), official)
                    zf.writestr("App/" + updater.DEFAULT_HASH, "wrong-digest")
                    zf.writestr("App/program.txt", str(index))
                if index == 2:
                    local.write_bytes(b'{"categories":{"A":{"keywords":["manual"]}}}')
                apply_update_package(package, dest)
                self.assertEqual(user.read_bytes(), before)
                self.assertEqual((dest / "program.txt").read_text(), str(index))
                self.assertEqual((dest / updater.FACTORY_RULES).read_bytes(), official)
                if index == 2:
                    self.assertIn(b"manual", local.read_bytes())
                    self.assertEqual((dest / updater.DEFAULT_HASH).read_text().strip(), previous_hash)
                else:
                    self.assertEqual(local.read_bytes(), official)
                    previous_hash = hashlib.sha256(official).hexdigest()
                    self.assertEqual((dest / updater.DEFAULT_HASH).read_text().strip(), previous_hash)
                self.assertIn("mine", file_helper.load_config(local)["categories"]["A"]["keywords"])

    def test_local_edit_during_backup_aborts_before_touching_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest = root / "app"
            dest.mkdir()
            rules = dest / updater.DEFAULT_RULES
            rules.write_bytes(b'{"categories":{}}')
            (dest / updater.DEFAULT_HASH).write_text(hashlib.sha256(rules.read_bytes()).hexdigest())
            package = root / "new.zip"
            with zipfile.ZipFile(package, "x") as zf:
                zf.writestr("app/config.default.yaml", '{"categories":{"A":{"keywords":["new"]}}}')
                zf.writestr("app/app.txt", "new")

            def external_edit(event):
                if event.phase == "backing_up" and event.completed_files == event.total_files:
                    rules.write_bytes(b'{"categories":{"B":{"keywords":["mine"]}}}')

            with self.assertRaises((UpdateInstallError, ValueError)):
                apply_update_package(package, dest, external_edit)
            self.assertIn(b"mine", rules.read_bytes())
            self.assertFalse((dest / "app.txt").exists())

    def test_conflicting_official_upgrade_stops_before_replacing_any_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "install"
            dest.mkdir()
            rules = dest / "config.default.yaml"
            rules.write_text('{"categories":{"A":{"keywords":["one"]}}}', encoding="utf-8")
            (dest / updater.DEFAULT_HASH).write_text(hashlib.sha256(rules.read_bytes()).hexdigest())
            user = dest / "user_config.yaml"
            save_user_config(user, {"categories": {"A": {"added_keywords": ["two"]}}})
            program = dest / "A.py"
            program.write_bytes(b"old")
            initial = {f: f.read_bytes() for f in (program, user, rules)}
            package = base / "update.zip"
            with zipfile.ZipFile(package, "x") as zf:
                zf.writestr("A.py", b"new")
                zf.writestr("config.default.yaml", '{"categories":{"A":{},"B":{"keywords":["two"]}}}')
            with self.assertRaisesRegex(ValueError, "关键词冲突"):
                apply_update_package(package, dest)
            for path, content in initial.items():
                self.assertEqual(path.read_bytes(), content)

    def test_modified_or_unverified_defaults_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dest = base / "install"
            dest.mkdir()
            rules = dest / "config.default.yaml"
            rules.write_text("categories:\n  A:\n    keywords:\n      - 手工添加\n", encoding="utf-8")
            original = rules.read_bytes()
            package = base / "update.zip"
            with zipfile.ZipFile(package, "x") as zf:
                zf.writestr("program.txt", "new")
                zf.writestr("config.default.yaml", '{"categories":{}}')
            apply_update_package(package, dest)
            self.assertEqual(rules.read_bytes(), original)
            (dest / updater.DEFAULT_HASH).write_text("0" * 64)
            apply_update_package(package, dest)
            self.assertEqual(rules.read_bytes(), original)
            self.assertEqual(file_helper.detect_category("手工添加", file_helper.load_config(rules))[0], "A")

    def test_updater_refuses_checkout_and_concurrent_config_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            package = base / "update.zip"
            with zipfile.ZipFile(package, "x") as zf:
                zf.writestr("program.txt", "new")
            with exclusive_file_lock(base / CONFIG_LOCK), self.assertRaises(OSError):
                apply_update_package(package, base)
            (base / ".git").mkdir()
            with self.assertRaisesRegex(ValueError, "源码目录"):
                apply_update_package(package, base)
            self.assertFalse((base / "program.txt").exists())


if __name__ == "__main__":
    unittest.main()

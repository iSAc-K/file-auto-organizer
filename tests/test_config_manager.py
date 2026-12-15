import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config_manager
import file_helper

from config_manager import (
    ConfigConflictError,
    merge_user_config,
    parse_batch_keywords,
    save_user_config,
)


OFFICIAL = {
    "category_priority": ["A", "B"],
    "categories": {
        "A": {"keywords": ["alpha", "shared-old"], "merge_enabled": True},
        "B": {"keywords": ["beta"], "merge_enabled": False},
    },
}


class ConfigManagerTests(unittest.TestCase):
    def test_merges_user_categories_official_overrides_and_order(self):
        user = {
            "category_order": ["C", "A", "B"],
            "categories": {
                "A": {
                    "added_keywords": ["extra"],
                    "disabled_keywords": ["shared-old"],
                    "merge_enabled": False,
                },
                "B": {"enabled": False},
                "C": {
                    "custom": True,
                    "enabled": True,
                    "merge_enabled": True,
                    "keywords": ["custom"],
                    "disabled_keywords": [],
                },
            },
        }

        merged = merge_user_config(OFFICIAL, user)

        self.assertEqual(merged["category_priority"], ["C", "A"])
        self.assertEqual(merged["categories"]["A"]["keywords"], ["alpha", "extra"])
        self.assertFalse(merged["categories"]["A"]["merge_enabled"])
        self.assertNotIn("B", merged["categories"])
        self.assertEqual(merged["categories"]["C"]["keywords"], ["custom"])

    def test_new_official_category_is_appended_to_saved_order(self):
        official = {
            **OFFICIAL,
            "category_priority": ["A", "B", "D"],
            "categories": {
                **OFFICIAL["categories"],
                "D": {"keywords": ["delta"], "merge_enabled": True},
            },
        }
        merged = merge_user_config(official, {"category_order": ["B", "A"]})
        self.assertEqual(merged["category_priority"], ["B", "A", "D"])

    def test_duplicate_enabled_keyword_across_categories_blocks_merge(self):
        user = {
            "categories": {
                "C": {
                    "custom": True,
                    "enabled": True,
                    "merge_enabled": True,
                    "keywords": ["alpha"],
                }
            }
        }
        with self.assertRaises(ConfigConflictError) as caught:
            merge_user_config(OFFICIAL, user)
        self.assertIn("alpha", str(caught.exception))
        self.assertIn("A", str(caught.exception))
        self.assertIn("C", str(caught.exception))

    def test_disabled_keyword_can_be_reused(self):
        user = {
            "categories": {
                "A": {"disabled_keywords": ["alpha"]},
                "C": {
                    "custom": True,
                    "enabled": True,
                    "merge_enabled": True,
                    "keywords": ["alpha"],
                },
            }
        }
        merged = merge_user_config(OFFICIAL, user)
        self.assertEqual(merged["categories"]["C"]["keywords"], ["alpha"])

    def test_disabled_custom_keyword_is_removed_from_effective_config(self):
        user = {
            "category_order": ["C"],
            "categories": {
                "C": {
                    "custom": True,
                    "enabled": True,
                    "merge_enabled": True,
                    "keywords": ["active", "disabled"],
                    "disabled_keywords": ["disabled"],
                }
            },
        }

        merged = merge_user_config({"category_priority": [], "categories": {}}, user)

        self.assertEqual(merged["categories"]["C"]["keywords"], ["active"])

    def test_batch_keywords_support_commas_chinese_commas_and_lines(self):
        self.assertEqual(
            parse_batch_keywords(" alpha, beta，gamma\nalpha \n"),
            ["alpha", "beta", "gamma"],
        )

    def test_valid_user_config_replaces_only_readable_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "user_config.yaml"
            path.write_text("broken: [", encoding="utf-8")
            data = {"version": 1, "category_order": ["A"], "categories": {}}
            with self.assertRaises(ValueError):
                save_user_config(path, data)
            self.assertEqual(path.read_bytes(), b"broken: [")
            path.write_text("{}", encoding="utf-8")
            save_user_config(path, data)
            self.assertEqual(config_manager.load_user_config(path), data)

    def test_official_alias_toggle_survives_reload_in_both_environments(self):
        user = {"version": 1, "category_order": ["B", "A"], "categories": {
            "A": {"added_keywords": ["餐具", "a:b"], "disabled_keywords": ["餐具"]},
        }}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "user_config.yaml"
            save_user_config(path, user)
            with patch.object(config_manager, "yaml", None):
                restored = config_manager.load_user_config(path)
                save_user_config(path, restored)
            self.assertEqual(config_manager.load_user_config(path), user)
        actual = merge_user_config(OFFICIAL, restored)
        self.assertNotIn("餐具", actual["categories"]["A"]["keywords"])
        self.assertIn("a:b", actual["categories"]["A"]["keywords"])

    def test_legacy_yaml_indentation_loads_without_pyyaml(self):
        legacy = """version: 1
category_order:
- 临时
- A
categories:
  A:
    enabled: true
    merge_enabled: false
    added_keywords:
    - '新词: 别名'
    - 隐藏
    disabled_keywords:
    - 隐藏
  临时:
    custom: true
    keywords:
    - '1234'
    - "另一关键词"
    disabled_keywords: []
"""
        with tempfile.TemporaryDirectory() as tmp, patch.object(config_manager, "yaml", None):
            path = Path(tmp) / "user_config.yaml"
            path.write_text(legacy, encoding="utf-8")
            merged = merge_user_config(OFFICIAL, config_manager.load_user_config(path))
            self.assertEqual(merged["category_priority"], ["临时", "A", "B"])
            self.assertIn("新词: 别名", merged["categories"]["A"]["keywords"])
            self.assertNotIn("隐藏", merged["categories"]["A"]["keywords"])
            self.assertEqual(merged["categories"]["临时"]["keywords"], ["1234", "另一关键词"])
            self.assertFalse(merged["categories"]["A"]["merge_enabled"])

    @unittest.skipUnless(config_manager.yaml, "需要 PyYAML 生成旧编辑器输出")
    def test_real_external_python_without_site_packages_reads_old_and_new_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rules = root / "config.default.yaml"
            rules.write_text(json.dumps(OFFICIAL), encoding="utf-8")
            user = root / "user_config.yaml"
            overlay = {
                "version": 1, "category_order": ["印章", "A"],
                "categories": {
                    "印章": {"custom": True, "keywords": ["定制章", "有: 冒号", "off"], "merge_enabled": True},
                    "A": {"added_keywords": ["新词", "停用词"], "disabled_keywords": ["停用词"]},
                },
            }
            legacy = config_manager.yaml.safe_dump(overlay, allow_unicode=True, sort_keys=False)
            user.write_text(legacy, encoding="utf-8")
            expected = file_helper.load_config(rules)
            script = (
                "import sys, json, config_manager, file_helper; from pathlib import Path; "
                "assert config_manager.yaml is None; "
                "print(json.dumps(file_helper.load_config(Path(sys.argv[1]))))"
            )
            for serialized in ("legacy", "new"):
                if serialized == "new":
                    save_user_config(user, overlay)
                before = user.read_bytes()
                result = subprocess.run(
                    [sys.executable, "-B", "-S", "-c", script, str(rules)],
                    cwd=Path(file_helper.__file__).resolve().parent, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env={**os.environ, "PYTHONPATH": "", "PYTHONUTF8": "1"}, timeout=90,
                    text=True, encoding="utf-8", errors="replace",
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), expected, serialized)
                self.assertEqual(user.read_bytes(), before)

    def test_rule_types_checked_before_coercion_or_merging(self):
        for invalid in [{"keywords": "军牌钥匙扣"}, {"merge_enabled": "false"},
                        {"added_keywords": "abc"}, {"disabled_keywords": 10}, {"enabled": 0},
                        {"keywords": [10]}, {"keywords": [""]}]:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    merge_user_config(OFFICIAL, {"categories": {"A": invalid}})
                with self.assertRaises(ValueError):
                    merge_user_config({"categories": {"A": invalid}}, {})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.default.yaml"
            for invalid in [{"keywords": "军牌钥匙扣"}, {"merge_enabled": "false"}]:
                raw = dict(file_helper.DEFAULT_CONFIG, categories={"A": invalid})
                path.write_text(json.dumps(raw), encoding="utf-8")
                self.assertEqual(file_helper.check_config_diagnostics(path)[0], 1)
                with self.assertRaises(file_helper.ConfigError):
                    file_helper.load_config(path)

    def test_bad_documents_are_never_interpreted_as_empty_rules(self):
        for content in ("", "categories: [", "version: 9", "categories: {}\ncategories: {}",
                        '{"categories":{},"categories":{}}', 'category_order: "AB"'):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "user_config.yaml"
                path.write_text(content, encoding="utf-8")
                original = path.read_bytes()
                with self.assertRaises(ValueError):
                    save_user_config(path, {"categories": {}})
                self.assertEqual(path.read_bytes(), original)

    def test_save_uses_revision_and_refuses_external_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / "user_config.yaml"
            old = config_manager.config_revision(base)
            saved = {"category_order": ["A"], "categories": {"A": {"added_keywords": ["user alias"]}}}
            save_user_config(path, saved, expected_revision=old)
            original = path.read_bytes()
            with self.assertRaises(ConfigConflictError):
                save_user_config(path, {}, expected_revision=old)
            with patch("config_manager.os.replace", side_effect=PermissionError("busy")):
                with self.assertRaises(OSError):
                    save_user_config(path, {})
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(list(base.glob("*.tmp")))

    def test_custom_name_stays_user_owned_and_orphaned_alias_is_retained(self):
        data = {"categories": {
            "A": {"custom": True, "keywords": ["my own"], "merge_enabled": False},
            "removed": {"added_keywords": ["old alias"], "disabled_keywords": ["future"]},
        }}
        merged = merge_user_config(OFFICIAL, data)
        self.assertEqual(merged["categories"]["A"], {"keywords": ["my own"], "merge_enabled": False})
        self.assertEqual(merged["categories"]["removed"]["keywords"], ["old alias"])
        rows = config_manager.editable_categories(OFFICIAL, data)
        self.assertFalse(rows["A"]["official"])
        self.assertEqual(rows["removed"]["inactive_words"], ["future"])


if __name__ == "__main__":
    unittest.main()

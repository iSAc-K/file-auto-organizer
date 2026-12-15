"""No user settings or live rule files may be written into an update payload."""
import hashlib
import tempfile
import unittest
from pathlib import Path

from config_manager import FACTORY_RULES, initialize_default_rules
from tools.build_windows_release import DEFAULTS, PAYLOAD, assemble


class ReleaseAssemblyTests(unittest.TestCase):
    def test_upgrade_payload_excludes_active_rules_and_bootstraps_only_if_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            built, fresh, upgrade = root / "built", root / "fresh", root / "upgrade"
            (built / FACTORY_RULES).parent.mkdir(parents=True)
            factory = b'{"categories":{"A":{"keywords":["official"]}}}'
            (built / FACTORY_RULES).write_bytes(factory)
            for name in PAYLOAD:
                if name == "_internal":
                    continue
                if name == "engine":
                    (built / name).mkdir()
                    continue
                (built / name).write_bytes(b"app")
            excluded = [DEFAULTS, "config.default.sha256", "user_config.yaml", "config.yaml",
                        "custom.yaml", "launcher_settings.json", "organizer_run_log.json", "rename_log.csv"]
            for name in excluded:
                (built / name).write_bytes(b"local")
            assemble(built, upgrade, update_only=True)
            self.assertTrue(all(not (upgrade / name).exists() for name in excluded))
            self.assertEqual(list(upgrade.glob("*.yaml")), [])
            self.assertEqual((upgrade / FACTORY_RULES).read_bytes(), factory)
            initialize_default_rules(upgrade)
            self.assertEqual((upgrade / DEFAULTS).read_bytes(), factory)
            (upgrade / DEFAULTS).write_bytes(b"manual")
            initialize_default_rules(upgrade)
            self.assertEqual((upgrade / DEFAULTS).read_bytes(), b"manual")
            assemble(built, fresh, update_only=False)
            self.assertEqual((fresh / DEFAULTS).read_bytes(), factory)
            self.assertEqual((fresh / "config.default.sha256").read_text().strip(),
                             hashlib.sha256(factory).hexdigest())
            self.assertTrue(all(not (fresh / name).exists() for name in excluded[2:]))
            with self.assertRaises(FileExistsError):
                assemble(built, upgrade, update_only=False)
            self.assertEqual((upgrade / DEFAULTS).read_bytes(), b"manual")

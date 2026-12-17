"""Offline smoke tests for the command center (standard library only)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import db  # noqa: E402
import memos  # noqa: E402


class DemoSeedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old = {k: os.environ.get(k) for k in ("COMMAND_CENTER_DB", "COMMAND_CENTER_KNOWLEDGE_DIR")}
        os.environ["COMMAND_CENTER_DB"] = str(Path(self.tmp.name) / "demo.sqlite")
        os.environ["COMMAND_CENTER_KNOWLEDGE_DIR"] = str(Path(self.tmp.name) / "knowledge")

    def tearDown(self):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_demo_seed_creates_two_examples_once(self):
        db.init_db()
        with closing(db.connect()) as conn:
            self.assertTrue(db.seed_demo(conn))
            tasks = {t["id"]: t for t in db.list_tasks(conn)}
            self.assertEqual(set(tasks), {"DEMO-1", "DEMO-2"})
            self.assertEqual(tasks["DEMO-1"]["status"], "pending_approval")
            self.assertTrue(tasks["DEMO-1"]["choices"])
            self.assertEqual(tasks["DEMO-2"]["status"], "in_progress")
            # Running again on a non-empty workspace must not touch existing cards.
            self.assertFalse(db.seed_demo(conn))
        memo = Path(self.tmp.name) / "knowledge" / "memos" / "chief.md"
        self.assertTrue(memo.is_file())
        self.assertIn("DEMO-1", memo.read_text(encoding="utf-8"))

    def test_exec_mode_normalization(self):
        self.assertEqual(db.normalize_exec_mode("claude_only", "local"), "claude_only")
        self.assertEqual(db.normalize_exec_mode("claude_only", "gpu-node-1"), "agy_codex")
        self.assertEqual(db.normalize_exec_mode("bogus", "local"), "agy_claude")


class StaticAssetTests(unittest.TestCase):
    def test_vendored_assets_present(self):
        for rel in (
            "web/index.html",
            "web/assets/theme-copy.js",
            "web/vendor/marked.min.js",
            "web/vendor/purify.min.js",
            "web/vendor/xterm.min.js",
            "web/vendor/pdf.min.js",
            "web/vendor/pdf.worker.min.js",
        ):
            self.assertTrue((ROOT / rel).is_file(), rel)

    def test_default_theme_assets_present(self):
        self.assertTrue((ROOT / "web/assets/banner-warm-paper.png").is_file())
        self.assertTrue((ROOT / "web/assets/mascot-maltese-white.png").is_file())

    def test_runtime_data_is_ignored(self):
        ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        self.assertIn("data/", ignored)
        self.assertIn("knowledge/", ignored)


if __name__ == "__main__":
    unittest.main()

"""Tests for switching the commander (upper-layer) harness between agy and opencode."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import commander_harness as ch  # noqa: E402
import live_codex  # noqa: E402
import sessions  # noqa: E402


class HarnessEnvTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.envp = Path(self.tmp.name) / "command-center.env"

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_is_agy_when_file_missing(self):
        self.assertEqual(ch.read_harness(self.envp), "agy")

    def test_read_handles_quotes_export_and_spaces(self):
        self.envp.write_text(
            "# comment\nCC_HOME=/x\nexport CC_COMMANDER_HARNESS = \"opencode\"\n",
            encoding="utf-8",
        )
        self.assertEqual(ch.parse_env_file(self.envp)["CC_COMMANDER_HARNESS"], "opencode")
        self.assertEqual(ch.read_harness(self.envp), "opencode")

    def test_unknown_value_falls_back_to_agy(self):
        self.envp.write_text("CC_COMMANDER_HARNESS=claude\n", encoding="utf-8")
        self.assertEqual(ch.read_harness(self.envp), "agy")

    def test_set_harness_preserves_other_lines_and_sets_mode_0600(self):
        self.envp.write_text(
            'CC_HOME=/repo\nCC_AGY_ARGS="--dangerously-skip-permissions"\nCC_COMMANDER_HARNESS=agy\n',
            encoding="utf-8",
        )
        self.assertEqual(ch.set_harness("opencode", self.envp), "opencode")
        text = self.envp.read_text(encoding="utf-8")
        self.assertIn("CC_HOME=/repo", text)
        self.assertIn('CC_AGY_ARGS="--dangerously-skip-permissions"', text)
        self.assertEqual(ch.read_harness(self.envp), "opencode")
        lines = [ln for ln in text.splitlines() if ln.strip().startswith("CC_COMMANDER_HARNESS=")]
        self.assertEqual(lines, ["CC_COMMANDER_HARNESS=opencode"])
        self.assertEqual(stat.S_IMODE(self.envp.stat().st_mode), 0o600)

    def test_set_harness_appends_and_creates_missing_parents(self):
        path = Path(self.tmp.name) / "nested" / "command-center.env"
        ch.set_harness("opencode", path)
        self.assertEqual(ch.read_harness(path), "opencode")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_set_invalid_harness_raises(self):
        with self.assertRaises(ValueError):
            ch.set_harness("nope", self.envp)

    def test_env_path_override_via_environment(self):
        old = os.environ.get("COMMAND_CENTER_ENV")
        os.environ["COMMAND_CENTER_ENV"] = str(self.envp)
        try:
            ch.set_harness("opencode")
            self.assertEqual(ch.read_harness(), "opencode")
        finally:
            if old is None:
                os.environ.pop("COMMAND_CENTER_ENV", None)
            else:
                os.environ["COMMAND_CENTER_ENV"] = old


class OpencodeConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = Path(self.tmp.name) / "opencode.json"
        self.cfg.write_text(json.dumps({
            "model": "company/gemini-4-neon",
            "providers": {"company": {"name": "Company Gemini"}},
        }), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_config_content_roundtrip(self):
        raw = ch.build_opencode_config_content("你是总管\n第二行", "company/gemini-4-carbon")
        data = json.loads(raw)
        self.assertEqual(data["model"], "company/gemini-4-carbon")
        self.assertEqual(data["agent"]["build"]["prompt"], "你是总管\n第二行")
        # Empty prompt keeps only the model override.
        self.assertNotIn("agent", json.loads(ch.build_opencode_config_content("", "company/gemini-4-carbon")))

    def test_model_comes_from_env_then_opencode_json(self):
        old = os.environ.get("OPENCODE_CONFIG")
        os.environ["OPENCODE_CONFIG"] = str(self.cfg)
        try:
            self.assertEqual(ch.opencode_model({}), "company/gemini-4-neon")
            self.assertEqual(ch.opencode_model({"CC_OPENCODE_MODEL": "company/gemini-4-argon"}),
                             "company/gemini-4-argon")
            self.assertEqual(ch.opencode_model({}), "company/gemini-4-neon")
        finally:
            if old is None:
                os.environ.pop("OPENCODE_CONFIG", None)
            else:
                os.environ["OPENCODE_CONFIG"] = old

    def test_status_reports_configured_provider(self):
        old = os.environ.get("OPENCODE_CONFIG")
        os.environ["OPENCODE_CONFIG"] = str(self.cfg)
        try:
            st = ch.opencode_status({})
            self.assertTrue(st["configured"])
            self.assertEqual(st["model"], "company/gemini-4-neon")
        finally:
            if old is None:
                os.environ.pop("OPENCODE_CONFIG", None)
            else:
                os.environ["OPENCODE_CONFIG"] = old


class SessionsGroupingTest(unittest.TestCase):
    def test_opencode_commander_is_grouped_as_commander(self):
        items = [
            {"session": "Acmd_ask-999", "kind": "opencode", "state": "Working", "model": "opencode"},
            {"session": "opencode-dev", "kind": "opencode", "state": "Idle", "model": "opencode"},
            {"session": "Aagy_dev", "kind": "agy", "state": "Active"},
            {"session": "write-paper", "kind": "agy", "state": "Active"},
            {"session": "claude-x", "kind": "claude", "state": "Idle"},
        ]
        out = {x["session"]: x for x in sessions.describe(items, {}, {"ASK-999": "card"})}
        self.assertEqual(out["Acmd_ask-999"]["group"], "commander")
        self.assertEqual(out["Acmd_ask-999"]["task_id"], "ASK-999")
        self.assertEqual(out["opencode-dev"]["group"], "opencode")
        self.assertEqual(out["Aagy_dev"]["group"], "commander")
        self.assertEqual(out["write-paper"]["group"], "writer")
        self.assertEqual(out["claude-x"]["group"], "claude")


class LiveKindTest(unittest.TestCase):
    def test_session_kind_detects_opencode_by_cmd_and_kind(self):
        self.assertEqual(live_codex.session_kind({"kind": "other", "cmd": "opencode"}, "Acmd_ask-1"), "opencode")
        self.assertEqual(live_codex.session_kind({"kind": "opencode", "cmd": "node"}, "x"), "opencode")
        self.assertEqual(live_codex.session_kind({"kind": "agy", "cmd": "agy"}, "Aagy_dev"), "agy")
        self.assertEqual(live_codex.session_kind({"kind": "claude", "cmd": "claude"}, "claude-x"), "claude")
        self.assertEqual(live_codex.session_kind({"kind": "other", "cmd": "opencode2"}, "foo"), "opencode")

    def test_commander_session_names(self):
        self.assertTrue(live_codex.is_commander_session("Acmd_ask-1"))
        self.assertTrue(live_codex.is_commander_session("Aagy_dev"))
        self.assertFalse(live_codex.is_commander_session("opencode-dev"))
        self.assertFalse(live_codex.is_commander_session("write-paper"))


class LaunchScriptTest(unittest.TestCase):
    def test_shell_syntax_and_opencode_branch_present(self):
        for rel in ("kit/bin/launch_commander.sh", "kit/bin/launch_l2.sh"):
            path = ROOT / rel
            proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"{rel}: {proc.stderr}")
            text = path.read_text(encoding="utf-8")
            self.assertIn("CC_COMMANDER_HARNESS", text, rel)
            self.assertIn("OPENCODE_CONFIG_CONTENT", text, rel)


if __name__ == "__main__":
    unittest.main()

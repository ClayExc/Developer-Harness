import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from harness.hosts import (
    BLOCK_BEGIN,
    BLOCK_END,
    HOST_ORDER,
    detect_hosts,
    format_status,
    hosts_status,
    install_hosts,
    uninstall_hosts,
)


class MultiHostSetupTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.project = base / "project"
        self.home = base / "home"
        self.project.mkdir()
        self.home.mkdir()

    def test_install_all_project_scope_with_pointers_idempotent_and_uninstall(self):
        # Pre-existing CLAUDE.md should preserve user prose and append marked block.
        claude_md = self.project / "CLAUDE.md"
        claude_md.write_text("# My Team Notes\nKeep it simple.\n", encoding="utf8")

        res = install_hosts(
            ["all"], scope="project", project=self.project, home=self.home,
            env={}, pointer=True, which_fn=lambda _: None,
        )
        self.assertEqual(res["hosts"], list(HOST_ORDER))
        skill_results = [r for r in res["results"] if r["kind"] == "skill"]
        self.assertEqual(len(skill_results), len(HOST_ORDER))
        self.assertTrue(all(r["action"] == "installed" for r in skill_results))
        for r in skill_results:
            self.assertTrue(Path(r["path"]).is_file())
            self.assertIn("name: developer-harness", Path(r["path"]).read_text(encoding="utf8"))

        # Check thin pointers created/appended cleanly.
        self.assertIn("# My Team Notes", claude_md.read_text(encoding="utf8"))
        self.assertIn(BLOCK_BEGIN, claude_md.read_text(encoding="utf8"))
        self.assertIn("@AGENTS.md", claude_md.read_text(encoding="utf8"))
        self.assertTrue((self.project / "GEMINI.md").is_file())
        self.assertTrue((self.project / ".cursor/rules/developer-harness.mdc").is_file())
        self.assertTrue((self.project / ".github/copilot-instructions.md").is_file())

        # Re-run is completely idempotent.
        again = install_hosts(
            ["all"], scope="project", project=self.project, home=self.home,
            env={}, pointer=True, which_fn=lambda _: None,
        )
        self.assertTrue(all(r["action"] == "unchanged" for r in again["results"]))

        # Status shows installed across all 7 hosts in project scope, not_installed in global scope.
        st = hosts_status(project=self.project, home=self.home, env={}, which_fn=lambda _: None)
        self.assertTrue(all(row["project"]["status"] == "installed" for row in st["hosts"]))
        self.assertTrue(all(row["global"]["status"] == "not_installed" for row in st["hosts"]))
        self.assertIn("Developer Harness 多宿主接入状态", format_status(st))

        # Uninstall restores CLAUDE.md user content byte-for-byte and removes all installed files.
        rem = uninstall_hosts(["all"], scope="project", project=self.project, home=self.home, env={})
        self.assertTrue(all(r["action"] == "removed" for r in rem["results"]))
        self.assertEqual(claude_md.read_text(encoding="utf8"), "# My Team Notes\nKeep it simple.\n")
        self.assertFalse((self.project / "GEMINI.md").exists())
        self.assertFalse((self.project / ".cursor/rules/developer-harness.mdc").exists())
        self.assertFalse((self.project / ".agents/skills/developer-harness/SKILL.md").exists())
        self.assertFalse((self.project / ".harness/hosts-ledger.json").exists())

    def test_global_scope_respects_codex_home_and_preserves_user_edits(self):
        custom_codex = self.home / "custom-codex"
        env = {"CODEX_HOME": str(custom_codex)}
        res = install_hosts(
            ["all"], scope="global", project=self.project, home=self.home,
            env=env, which_fn=lambda _: None,
        )
        codex_skill = custom_codex / "skills/developer-harness/SKILL.md"
        agy_skill = self.home / ".gemini/config/skills/developer-harness/SKILL.md"
        claude_skill = self.home / ".claude/skills/developer-harness/SKILL.md"
        self.assertTrue(codex_skill.is_file())
        self.assertTrue(agy_skill.is_file())
        self.assertTrue(claude_skill.is_file())
        self.assertTrue((self.home / ".harness/hosts-ledger.json").is_file())

        # User edits codex SKILL.md -> uninstall must preserve it, never delete user edits.
        codex_skill.write_text("my custom skill edits\n", encoding="utf8")
        rem = uninstall_hosts(["all"], scope="global", project=self.project, home=self.home, env=env)
        actions = {r["host"]: r["action"] for r in rem["results"]}
        self.assertEqual(actions["codex"], "preserved_modified")
        self.assertEqual(actions["antigravity"], "removed")
        self.assertEqual(actions["claude"], "removed")
        self.assertTrue(codex_skill.is_file())
        self.assertFalse(agy_skill.exists())

    def test_unowned_file_refused_without_force_and_auto_detection(self):
        # Pre-existing unowned skill file must not be overwritten unless --force.
        existing = self.project / ".codex/skills/developer-harness/SKILL.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("handcrafted skill\n", encoding="utf8")
        res = install_hosts(["codex"], scope="project", project=self.project, home=self.home, env={}, which_fn=lambda _: None)
        self.assertEqual(res["results"][0]["action"], "skipped_unowned")
        self.assertEqual(existing.read_text(encoding="utf8"), "handcrafted skill\n")

        # --force overwrites and records in ledger.
        forced = install_hosts(
            ["codex"], scope="project", project=self.project, home=self.home,
            env={}, force=True, which_fn=lambda _: None,
        )
        self.assertEqual(forced["results"][0]["action"], "updated")
        self.assertIn("name: developer-harness", existing.read_text(encoding="utf8"))

        # Auto-detection finds hosts by CLI, env, and home markers.
        (self.home / ".gemini/antigravity").mkdir(parents=True)
        (self.home / ".cursor").mkdir(parents=True)
        detected = detect_hosts(
            home=self.home,
            env={"CLAUDECODE": "1"},
            which_fn=lambda b: "/usr/bin/codex" if b == "codex" else None,
        )
        for name in ("antigravity", "codex", "claude", "cursor"):
            self.assertTrue(detected[name]["detected"], name)
        self.assertFalse(detected["opencode"]["detected"])

        # Dry-run writes nothing.
        dry = install_hosts(
            ["auto"], scope="project", project=self.project, home=self.home,
            env={"CLAUDECODE": "1"}, dry_run=True, which_fn=lambda b: "/usr/bin/codex" if b == "codex" else None,
        )
        self.assertEqual(set(dry["hosts"]), {"antigravity", "codex", "claude", "cursor"})
        self.assertFalse((self.project / ".claude/skills/developer-harness/SKILL.md").exists())

    def test_cli_setup_project_scope_roundtrip(self):
        def cli(*args):
            return subprocess.run(
                [sys.executable, "-m", "harness", "setup", "--project", str(self.project), *args],
                capture_output=True, text=True, encoding="utf8", errors="replace",
            )

        ins = cli("--host", "all", "--scope", "project", "--pointer", "--json")
        self.assertEqual(ins.returncode, 0, ins.stderr)
        data = json.loads(ins.stdout)
        self.assertEqual(len(data["hosts"]), len(HOST_ORDER))

        st = cli("--status", "--json")
        self.assertEqual(st.returncode, 0, st.stderr)
        st_data = json.loads(st.stdout)
        self.assertTrue(all(r["project"]["status"] == "installed" for r in st_data["hosts"]))

        un = cli("--uninstall", "--scope", "project", "--json")
        self.assertEqual(un.returncode, 0, un.stderr)
        self.assertFalse((self.project / ".agents/skills/developer-harness/SKILL.md").exists())


if __name__ == "__main__":
    unittest.main()

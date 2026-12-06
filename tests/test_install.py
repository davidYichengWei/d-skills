import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_PY = REPO_ROOT / "scripts" / "install.py"
CATALOG_JSON = REPO_ROOT / "catalog.json"


class TestInstaller(unittest.TestCase):
    def run_install(
        self, home: Path, *args: str, script: Path = INSTALL_PY
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(home)
        env.pop("_D_SKILLS_POST_UPDATE", None)
        return subprocess.run(
            [sys.executable, str(script), *args],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_catalog_matches_skills_directory(self) -> None:
        catalog = json.loads(CATALOG_JSON.read_text(encoding="utf-8"))
        disk_skills = sorted(
            p.name
            for p in (REPO_ROOT / "skills").iterdir()
            if p.is_dir() and not p.name.startswith(".") and (p / "SKILL.md").is_file()
        )
        seen_groups: set[str] = set()
        catalog_skills: list[str] = []
        for g in catalog["groups"]:
            gid = g["id"]
            self.assertNotIn(gid, seen_groups, f"duplicate group id: {gid}")
            seen_groups.add(gid)
            self.assertTrue(g["title"].strip())
            self.assertTrue(g["description"].strip())
            for item in g["skills"]:
                catalog_skills.append(item["name"])
                self.assertTrue(item["summary"].strip())

        # Every skill on disk must appear in catalog.json exactly once
        self.assertEqual(len(catalog_skills), len(set(catalog_skills)), "duplicate skill in catalog.json")
        self.assertEqual(sorted(catalog_skills), disk_skills)

        # Every soft dependency group and skill must exist
        for gid, deps in catalog.get("soft_dependencies", {}).items():
            self.assertIn(gid, seen_groups)
            for dep in deps:
                self.assertIn(dep, set(disk_skills))

    def test_list_output_and_group_filter(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            r_all = self.run_install(home, "--list")
            self.assertEqual(r_all.returncode, 0, r_all.stderr)
            self.assertIn("34 skills across 7 group(s)", r_all.stdout)
            self.assertIn("[core]", r_all.stdout)
            self.assertIn("[research]", r_all.stdout)

            r_ui = self.run_install(home, "--list", "--group", "ui")
            self.assertEqual(r_ui.returncode, 0, r_ui.stderr)
            self.assertIn("2 skills across 1 group(s)", r_ui.stdout)
            self.assertIn("uiux-taste", r_ui.stdout)
            self.assertIn("ui-verify", r_ui.stdout)
            self.assertNotIn("social-intel", r_ui.stdout)

    def test_install_all_four_agents_and_safe_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            third_party = home / ".claude" / "skills" / "my-external-skill"
            third_party.mkdir(parents=True)
            (third_party / "SKILL.md").write_text("external\n", encoding="utf-8")

            r1 = self.run_install(home, "--only", "align,go")
            self.assertEqual(r1.returncode, 0, r1.stderr)

            targets = [
                home / ".claude" / "skills",
                home / ".codex" / "skills",
                home / ".gemini" / "config" / "skills",
                home / ".cursor" / "skills",
            ]
            for t in targets:
                self.assertTrue((t / "align" / "SKILL.md").is_file())
                self.assertTrue((t / "go" / "SKILL.md").is_file())
                mf = json.loads((t / ".d-skills-manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(mf["skills"], ["align", "go"])

            # Re-install with only 'align' -> 'go' pruned, third-party untouched
            r2 = self.run_install(home, "--only", "align")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertTrue((home / ".claude" / "skills" / "align").is_dir())
            self.assertFalse((home / ".claude" / "skills" / "go").exists())
            self.assertTrue((third_party / "SKILL.md").is_file())

            # Uninstall removes managed skills and leaves third-party intact
            r3 = self.run_install(home, "--uninstall")
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertFalse((home / ".claude" / "skills" / "align").exists())
            self.assertFalse((home / ".claude" / "skills" / ".d-skills-manifest.json").exists())
            self.assertTrue((third_party / "SKILL.md").is_file())

    def test_group_include_exclude_and_soft_dep_note(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            r = self.run_install(
                home,
                "--agents",
                "claude",
                "--group",
                "ui,t3",
                "--include",
                "why",
                "--exclude",
                "t3-setup",
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            mf = json.loads((home / ".claude" / "skills" / ".d-skills-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                mf["skills"],
                ["d-mode", "dispatch", "t3-council", "t3-impl", "t3-verify", "ui-verify", "uiux-taste", "why"],
            )
            # Soft dependency hint printed without silently installing missing core skills
            self.assertIn("note: group 't3' works best with:", r.stdout)
            self.assertIn("t-mode", r.stdout)
            self.assertFalse((home / ".claude" / "skills" / "t-mode").exists())

    def test_config_save_auto_replay_override_and_no_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg_path = home / ".config" / "d-skills" / "config.json"

            # Save config during install
            r1 = self.run_install(
                home,
                "--agents",
                "claude,cursor",
                "--group",
                "ui",
                "--include",
                "align",
                "--exclude",
                "ui-verify",
                "--save-config",
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertTrue(cfg_path.is_file())
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(
                saved,
                {
                    "agents": ["claude", "cursor"],
                    "groups": ["ui"],
                    "include": ["align"],
                    "exclude": ["ui-verify"],
                },
            )
            self.assertTrue((home / ".claude" / "skills" / "uiux-taste").is_dir())
            self.assertTrue((home / ".claude" / "skills" / "align").is_dir())
            self.assertFalse((home / ".claude" / "skills" / "ui-verify").exists())
            self.assertFalse((home / ".codex" / "skills").exists())

            # Re-run with no args -> automatically replays ~/.config/d-skills/config.json
            r2 = self.run_install(home)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("using config:", r2.stdout)
            mf_claude = json.loads(
                (home / ".claude" / "skills" / ".d-skills-manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(mf_claude["skills"], ["align", "uiux-taste"])

            # One-shot CLI --group override must not leak previous config's include/exclude
            r3 = self.run_install(home, "--group", "research")
            self.assertEqual(r3.returncode, 0, r3.stderr)
            mf_claude = json.loads(
                (home / ".claude" / "skills" / ".d-skills-manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(mf_claude["skills"], ["social-intel"])
            self.assertFalse((home / ".claude" / "skills" / "align").exists())

            # --no-config ignores saved agents and installs to all 4 agents
            r4 = self.run_install(home, "--no-config", "--only", "go")
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertNotIn("using config:", r4.stdout)
            self.assertTrue((home / ".codex" / "skills" / "go" / "SKILL.md").is_file())
            self.assertTrue((home / ".gemini" / "config" / "skills" / "go" / "SKILL.md").is_file())

    def test_refuses_unmanaged_conflict_and_does_not_save_config_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            existing = home / ".cursor" / "skills" / "align"
            existing.mkdir(parents=True)
            (existing / "SKILL.md").write_text("custom\n", encoding="utf-8")

            r1 = self.run_install(home, "--only", "align", "--agents", "cursor", "--save-config")
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("--force", r1.stderr)
            self.assertEqual((existing / "SKILL.md").read_text(encoding="utf-8"), "custom\n")
            self.assertFalse((home / ".config" / "d-skills" / "config.json").exists())

            r2 = self.run_install(home, "--only", "align", "--agents", "cursor", "--force", "--save-config")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertNotEqual((existing / "SKILL.md").read_text(encoding="utf-8"), "custom\n")
            self.assertTrue((home / ".config" / "d-skills" / "config.json").is_file())

    def test_invalid_configs_and_flag_combinations_fail_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)

            bad_key_cfg = home / "bad_key.json"
            bad_key_cfg.write_text(json.dumps({"group": ["core"]}), encoding="utf-8")
            r1 = self.run_install(home, "--config", str(bad_key_cfg))
            self.assertEqual(r1.returncode, 2)
            self.assertIn("unknown key", r1.stderr)

            empty_sel_cfg = home / "empty.json"
            empty_sel_cfg.write_text(json.dumps({"groups": [], "include": []}), encoding="utf-8")
            r2 = self.run_install(home, "--config", str(empty_sel_cfg))
            self.assertEqual(r2.returncode, 2)
            self.assertIn("0 skills", r2.stderr)

            r3 = self.run_install(home, "--only", "align", "--group", "core")
            self.assertEqual(r3.returncode, 2)

            r4 = self.run_install(home, "--uninstall", "--only", "align")
            self.assertEqual(r4.returncode, 2)

            r5 = self.run_install(home, "--config", str(bad_key_cfg), "--no-config")
            self.assertEqual(r5.returncode, 2)

    def test_update_pulls_remote_commit_and_blocks_on_dirty_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            home.mkdir()
            bare = base / "remote.git"
            seed = base / "seed"
            clone = base / "clone"

            # Create minimal self-contained d-skills git repo + bare remote
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            seed.mkdir()
            (seed / "scripts").mkdir()
            shutil.copy2(INSTALL_PY, seed / "scripts" / "install.py")
            (seed / "catalog.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "groups": [
                            {
                                "id": "shortcuts",
                                "title": "Shortcuts",
                                "description": "test",
                                "skills": [{"name": "align", "summary": "v1"}],
                            }
                        ],
                        "soft_dependencies": {},
                    }
                ),
                encoding="utf-8",
            )
            (seed / "skills" / "align").mkdir(parents=True)
            (seed / "skills" / "align" / "SKILL.md").write_text("version-1\n", encoding="utf-8")

            git_env = os.environ.copy()
            git_env.update(
                {
                    "GIT_AUTHOR_NAME": "Test",
                    "GIT_AUTHOR_EMAIL": "test@example.com",
                    "GIT_COMMITTER_NAME": "Test",
                    "GIT_COMMITTER_EMAIL": "test@example.com",
                }
            )
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "add", "."],
                ["git", "commit", "-m", "init"],
                ["git", "remote", "add", "origin", str(bare)],
                ["git", "push", "-u", "origin", "main"],
            ):
                subprocess.run(cmd, cwd=seed, env=git_env, check=True, capture_output=True)

            subprocess.run(["git", "clone", str(bare), str(clone)], check=True, capture_output=True)

            # Push v2 to remote from seed
            (seed / "skills" / "align" / "SKILL.md").write_text("version-2\n", encoding="utf-8")
            for cmd in (
                ["git", "add", "."],
                ["git", "commit", "-m", "bump to v2"],
                ["git", "push", "origin", "main"],
            ):
                subprocess.run(cmd, cwd=seed, env=git_env, check=True, capture_output=True)

            # Dirty tracked file must block --update cleanly
            (clone / "skills" / "align" / "SKILL.md").write_text("local-dirty\n", encoding="utf-8")
            r_dirty = self.run_install(
                home, "--update", "--agents", "claude", "--group", "shortcuts", script=clone / "scripts" / "install.py"
            )
            self.assertNotEqual(r_dirty.returncode, 0)
            self.assertIn("uncommitted tracked changes", r_dirty.stderr)

            # Clean tree -> --update pulls v2 and installs updated skill content
            subprocess.run(["git", "checkout", "--", "."], cwd=clone, check=True, capture_output=True)
            r_ok = self.run_install(
                home, "--update", "--agents", "claude", "--group", "shortcuts", script=clone / "scripts" / "install.py"
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            installed_md = home / ".claude" / "skills" / "align" / "SKILL.md"
            self.assertEqual(installed_md.read_text(encoding="utf-8"), "version-2\n")


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import fcntl
import json
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
INSTALL_PY = SCRIPTS_DIR / "install.py"
CLI_UI_PY = SCRIPTS_DIR / "cli_ui.py"
CATALOG_JSON = REPO_ROOT / "catalog.json"

sys.path.insert(0, str(SCRIPTS_DIR))
import cli_ui  # noqa: E402

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def run_in_pty(
    cmd: list[str],
    env: dict[str, str],
    steps: list[tuple[str, bytes]],
    cols: int = 80,
    rows: int = 24,
    timeout: float = 15.0,
) -> tuple[int, str]:
    """Drive an interactive CLI inside a real 80x24 POSIX PTY."""
    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    proc = subprocess.Popen(
        cmd,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)

    buf = bytearray()
    step_idx = 0
    search_offset = 0
    deadline = time.monotonic() + timeout

    try:
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master_fd], [], [], 0.1)
            if rlist:
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)

            plain = strip_ansi(buf.decode("utf-8", errors="replace"))
            while step_idx < len(steps):
                needle, payload = steps[step_idx]
                pos = plain.find(needle, search_offset)
                if pos == -1:
                    break
                search_offset = pos + len(needle)
                os.write(master_fd, payload)
                step_idx += 1
                time.sleep(0.05)

            if proc.poll() is not None:
                # Drain any remaining output
                while True:
                    r2, _, _ = select.select([master_fd], [], [], 0.05)
                    if not r2:
                        break
                    try:
                        chunk = os.read(master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                break
        else:
            proc.kill()
            raise TimeoutError(
                f"PTY timed out at step {step_idx}/{len(steps)}; output so far:\n"
                + strip_ansi(buf.decode("utf-8", errors="replace"))
            )
    finally:
        os.close(master_fd)
        proc.wait(timeout=5)

    return proc.returncode, buf.decode("utf-8", errors="replace")


class TestCliUi(unittest.TestCase):
    def test_cjk_display_width_and_wrap_stay_within_80_cols(self) -> None:
        self.assertEqual(cli_ui.display_width("abc"), 3)
        self.assertEqual(cli_ui.display_width("中文"), 4)
        self.assertEqual(cli_ui.display_width("t-mode 工程品味"), 15)

        long_line = "用 TLA+（TLC）穷举并发/分布式协议交错找反例；自带跨平台 scripts/fv.py 与多语言函数指纹防漂移"
        prefix = "  - formal-verification         "
        wrapped = cli_ui.wrap_cjk(long_line, 79, initial_indent=prefix, subsequent_indent=" " * len(prefix))
        self.assertGreater(len(wrapped), 1)
        self.assertTrue(wrapped[0].startswith("  - formal-verification"))
        self.assertTrue(wrapped[1].startswith(" " * len(prefix)))
        for line in wrapped:
            self.assertLessEqual(cli_ui.display_width(line), 79, f"line overflowed 79 cols: {line!r}")

        trunc = cli_ui.truncate_width("这是一个很长的中文菜单标题用于测试截断逻辑", 16)
        self.assertLessEqual(cli_ui.display_width(trunc), 16)
        self.assertTrue(trunc.endswith("…"))


class TestInstaller(unittest.TestCase):
    def run_install(
        self,
        home: Path,
        *args: str,
        script: Path = INSTALL_PY,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(home)
        env["D_SKILLS_SKIP_HOST_APPS"] = "1"
        env.pop("_D_SKILLS_POST_UPDATE", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(script), *args],
            input=stdin_text,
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

        self.assertEqual(len(catalog_skills), len(set(catalog_skills)), "duplicate skill in catalog.json")
        self.assertEqual(sorted(catalog_skills), disk_skills)

        for gid, deps in catalog.get("soft_dependencies", {}).items():
            self.assertIn(gid, seen_groups)
            for dep in deps:
                self.assertIn(dep, set(disk_skills))

    def test_list_output_and_group_filter_fit_80_cols(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            r_all = self.run_install(home, "--list", extra_env={"COLUMNS": "80"})
            self.assertEqual(r_all.returncode, 0, r_all.stderr)
            self.assertIn("35 skills across 7 group(s)", r_all.stdout)
            self.assertIn("[core]", r_all.stdout)
            self.assertIn("[research]", r_all.stdout)
            for line in r_all.stdout.splitlines():
                self.assertLessEqual(cli_ui.display_width(line), 80, f"list line overflowed 80 cols: {line!r}")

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

            r2 = self.run_install(home, "--only", "align")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertTrue((home / ".claude" / "skills" / "align").is_dir())
            self.assertFalse((home / ".claude" / "skills" / "go").exists())
            self.assertTrue((third_party / "SKILL.md").is_file())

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
                ["d-mode", "project-manager", "t3-council", "t3-impl", "t3-verify", "ui-verify", "uiux-taste", "why"],
            )
            self.assertIn("note: group 't3' works best with:", r.stdout)
            self.assertIn("t-mode", r.stdout)
            self.assertFalse((home / ".claude" / "skills" / "t-mode").exists())

    def test_config_save_auto_replay_override_and_no_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg_path = home / ".config" / "d-skills" / "config.json"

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

            r2 = self.run_install(home)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("using config:", r2.stdout)
            mf_claude = json.loads(
                (home / ".claude" / "skills" / ".d-skills-manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(mf_claude["skills"], ["align", "uiux-taste"])

            r3 = self.run_install(home, "--group", "research")
            self.assertEqual(r3.returncode, 0, r3.stderr)
            mf_claude = json.loads(
                (home / ".claude" / "skills" / ".d-skills-manifest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(mf_claude["skills"], ["social-intel"])
            self.assertFalse((home / ".claude" / "skills" / "align").exists())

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

            self.assertEqual(self.run_install(home, "--only", "align", "--group", "core").returncode, 2)
            self.assertEqual(self.run_install(home, "--uninstall", "--only", "align").returncode, 2)
            self.assertEqual(self.run_install(home, "--config", str(bad_key_cfg), "--no-config").returncode, 2)
            self.assertEqual(self.run_install(home, "-i", "-y").returncode, 2)

    def test_non_tty_never_prompts_and_prints_interactive_tip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            r = self.run_install(home)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("installed 35 skills for claude", r.stdout)
            self.assertIn("./install.sh -i", r.stdout)

    def test_interactive_line_mode_custom_groups_and_reconfig(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Only Claude and T3 detected in home
            (home / ".claude").mkdir()
            (home / ".t3").mkdir()

            # Step 1: Enter (accept detected Claude only)
            # Step 2: '3' (custom groups) -> 'none' -> '4' (ui) -> Enter -> 'n' (skip fine-tune)
            # Step 3: Enter (confirm Y)
            stdin_flow = "\n3\nnone\n4\n\nn\n\n"
            r = self.run_install(
                home,
                "-i",
                stdin_text=stdin_flow,
                extra_env={"PATH": "", "D_SKILLS_LINE_MODE": "1"},
            )
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            self.assertTrue((home / ".claude" / "skills" / "uiux-taste" / "SKILL.md").is_file())
            self.assertTrue((home / ".claude" / "skills" / "ui-verify" / "SKILL.md").is_file())
            self.assertFalse((home / ".codex").exists())
            self.assertFalse((home / ".cursor").exists())

            cfg = json.loads((home / ".config" / "d-skills" / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg, {"agents": ["claude"], "groups": ["ui"], "include": [], "exclude": []})

            # Subsequent plain run replays saved config silently without prompting
            r2 = self.run_install(home, extra_env={"PATH": ""})
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("using config:", r2.stdout)

    def test_pty_auto_wizard_arrow_keys_and_second_run_replays(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Simulate a machine with Claude + Cursor + T3 Code installed (no Codex, no Antigravity)
            (home / ".claude").mkdir()
            (home / ".cursor").mkdir()
            (home / ".t3").mkdir()

            env = os.environ.copy()
            env["HOME"] = str(home)
            env["PATH"] = ""
            env["TERM"] = "xterm-256color"
            env["D_SKILLS_SKIP_HOST_APPS"] = "1"
            env.pop("_D_SKILLS_POST_UPDATE", None)

            # First run in 80x24 PTY with NO flags -> auto-enters 3-step wizard:
            # Step 1: Enter (accept detected Claude + Cursor)
            # Step 2: Enter (accept recommended preset = core + t3 + code-intel + shortcuts = 28 skills)
            # Step 3: Enter (confirm Y)
            rc, raw_out = run_in_pty(
                [sys.executable, str(INSTALL_PY)],
                env=env,
                steps=[
                    ("步骤 1/3", b"\r"),
                    ("步骤 2/3", b"\r"),
                    ("确认开始安装？", b"\r"),
                ],
                cols=80,
                rows=24,
            )
            plain = strip_ansi(raw_out)
            self.assertEqual(rc, 0, plain)
            self.assertIn("已检测到 T3 Code", plain)
            self.assertIn("28 个 · core/t3/code-intel/shortcuts（含 T3）", plain)
            self.assertIn("同步完成", plain)
            self.assertIn("$t3-setup", plain)
            # No silent truncation on any primary menu item or next-step line at 80 cols
            self.assertNotIn("（检测到…", plain)
            for line in plain.splitlines():
                self.assertLessEqual(cli_ui.display_width(line.strip("\r")), 80, f"PTY line > 80 cols: {line!r}")

            # Only Claude & Cursor were created; Codex & Antigravity were NOT polluted
            self.assertTrue((home / ".claude" / "skills" / "t-mode" / "references" / "principles.md").is_file())
            self.assertTrue((home / ".cursor" / "skills" / "d-mode" / "SKILL.md").is_file())
            self.assertFalse((home / ".codex").exists())
            self.assertFalse((home / ".gemini").exists())

            cfg = json.loads((home / ".config" / "d-skills" / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["agents"], ["claude", "cursor"])
            self.assertEqual(cfg["groups"], ["core", "t3", "code-intel", "shortcuts"])

            # Second run in PTY with NO flags -> does NOT prompt, silently replays saved config
            rc2, raw_out2 = run_in_pty(
                [sys.executable, str(INSTALL_PY)],
                env=env,
                steps=[],
                cols=80,
                rows=24,
            )
            plain2 = strip_ansi(raw_out2)
            self.assertEqual(rc2, 0, plain2)
            self.assertIn("using config:", plain2)
            self.assertNotIn("步骤 1/3", plain2)

            # Explicit -i in PTY -> arrow down to '全部 7 组' (option index 2 when saved config exists) & confirm
            rc3, raw_out3 = run_in_pty(
                [sys.executable, str(INSTALL_PY), "-i"],
                env=env,
                steps=[
                    ("步骤 1/3", b"\r"),
                    ("步骤 2/3", b"\x1b[B\x1b[B\r"),  # Down x2 -> "全部 7 组"
                    ("确认开始安装？", b"\r"),
                ],
                cols=80,
                rows=24,
            )
            plain3 = strip_ansi(raw_out3)
            self.assertEqual(rc3, 0, plain3)
            mf = json.loads((home / ".claude" / "skills" / ".d-skills-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(mf["skills"]), 35)

    def test_pty_ctrl_c_cancels_cleanly_and_restores_cursor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude").mkdir()
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["PATH"] = ""
            env["TERM"] = "xterm-256color"
            env["D_SKILLS_SKIP_HOST_APPS"] = "1"
            env.pop("_D_SKILLS_POST_UPDATE", None)

            rc, raw_out = run_in_pty(
                [sys.executable, str(INSTALL_PY)],
                env=env,
                steps=[("步骤 1/3", b"\x03")],
                cols=80,
                rows=24,
            )
            self.assertEqual(rc, 130)
            self.assertIn("\033[?25h", raw_out)
            self.assertFalse((home / ".config" / "d-skills" / "config.json").exists())
            self.assertFalse((home / ".claude" / "skills").exists())

    def test_interactive_fine_tune_saves_minimal_include_exclude_diff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude").mkdir()

            # Step 1: Enter (Claude)
            # Step 2: '3' (custom) -> 'none' -> '4' (ui = uiux-taste, ui-verify) -> Enter
            # Fine-tune: 'y' -> toggle #1 (t-mode, adds to include) and #21 (ui-verify, removes -> exclude) -> Enter
            # Wait: find exact 1-based positions dynamically from catalog.json
            catalog = json.loads(CATALOG_JSON.read_text(encoding="utf-8"))
            ordered_skills = [s["name"] for g in catalog["groups"] for s in g["skills"]]
            idx_tmode = ordered_skills.index("t-mode") + 1
            idx_uiverify = ordered_skills.index("ui-verify") + 1

            stdin_flow = f"\n3\nnone\n4\n\ny\n{idx_tmode},{idx_uiverify}\n\n\n"
            r = self.run_install(
                home,
                "-i",
                stdin_text=stdin_flow,
                extra_env={"PATH": "", "D_SKILLS_LINE_MODE": "1"},
            )
            self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
            cfg = json.loads((home / ".config" / "d-skills" / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(
                cfg,
                {
                    "agents": ["claude"],
                    "groups": ["ui"],
                    "include": ["t-mode"],
                    "exclude": ["ui-verify"],
                },
            )
            mf = json.loads((home / ".claude" / "skills" / ".d-skills-manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(mf["skills"], ["t-mode", "uiux-taste"])

    def test_update_pulls_remote_commit_and_blocks_on_dirty_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / "home"
            home.mkdir()
            bare = base / "remote.git"
            seed = base / "seed"
            clone = base / "clone"

            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            seed.mkdir()
            (seed / "scripts").mkdir()
            shutil.copy2(INSTALL_PY, seed / "scripts" / "install.py")
            shutil.copy2(CLI_UI_PY, seed / "scripts" / "cli_ui.py")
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

            (seed / "skills" / "align" / "SKILL.md").write_text("version-2\n", encoding="utf-8")
            for cmd in (
                ["git", "add", "."],
                ["git", "commit", "-m", "bump to v2"],
                ["git", "push", "origin", "main"],
            ):
                subprocess.run(cmd, cwd=seed, env=git_env, check=True, capture_output=True)

            (clone / "skills" / "align" / "SKILL.md").write_text("local-dirty\n", encoding="utf-8")
            r_dirty = self.run_install(
                home, "--update", "--agents", "claude", "--group", "shortcuts", script=clone / "scripts" / "install.py"
            )
            self.assertNotEqual(r_dirty.returncode, 0)
            self.assertIn("uncommitted tracked changes", r_dirty.stderr)

            subprocess.run(["git", "checkout", "--", "."], cwd=clone, check=True, capture_output=True)
            r_ok = self.run_install(
                home, "--update", "--agents", "claude", "--group", "shortcuts", script=clone / "scripts" / "install.py"
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            installed_md = home / ".claude" / "skills" / "align" / "SKILL.md"
            self.assertEqual(installed_md.read_text(encoding="utf-8"), "version-2\n")


if __name__ == "__main__":
    unittest.main()

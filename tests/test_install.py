import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_PY = REPO_ROOT / "scripts" / "install.py"


class TestInstaller(unittest.TestCase):
    def run_install(self, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["HOME"] = str(home)
        return subprocess.run(
            [sys.executable, str(INSTALL_PY), *args],
            env=env,
            capture_output=True,
            text=True,
        )

    def test_install_all_four_agents_and_safe_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            # Pre-existing third-party skill must never be touched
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

    def test_refuses_unmanaged_conflict_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            existing = home / ".cursor" / "skills" / "align"
            existing.mkdir(parents=True)
            (existing / "SKILL.md").write_text("custom\n", encoding="utf-8")

            r1 = self.run_install(home, "--only", "align", "--agents", "cursor")
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("--force", r1.stderr)
            self.assertEqual((existing / "SKILL.md").read_text(encoding="utf-8"), "custom\n")

            r2 = self.run_install(home, "--only", "align", "--agents", "cursor", "--force")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertNotEqual((existing / "SKILL.md").read_text(encoding="utf-8"), "custom\n")


if __name__ == "__main__":
    unittest.main()

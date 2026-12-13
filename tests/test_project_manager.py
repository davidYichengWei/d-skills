#!/usr/bin/env python3

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
ORCH_CTL = PROJECT_ROOT / "skills" / "project-manager" / "scripts" / "pm_ctl.py"
ORCH_UI = PROJECT_ROOT / "skills" / "project-manager" / "scripts" / "pm_ui.py"


def load_ui():
    module = sys.modules.get("pm_ui")
    if module is None:
        spec = importlib.util.spec_from_file_location("pm_ui", str(ORCH_UI))
        module = importlib.util.module_from_spec(spec)
        sys.modules["pm_ui"] = module
        spec.loader.exec_module(module)
    return module


def http_get(url: str):
    """GET without the session's http_proxy; returns (status, body_text)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=5) as res:
            return res.status, res.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def http_post(url: str, body, headers=None):
    """POST without the session's http_proxy; `body` is JSON-encoded unless already bytes."""
    data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as res:
            return res.status, json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def git(repo: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Tester")
    env.setdefault("GIT_AUTHOR_EMAIL", "tester@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Tester")
    env.setdefault("GIT_COMMITTER_EMAIL", "tester@example.com")
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return proc


def orch(repo: pathlib.Path, *args: str, check: bool = True, env=None):
    run_env = os.environ.copy()
    if env:
        run_env.update(env)
    proc = subprocess.run(
        [sys.executable, str(ORCH_CTL), "--repo", str(repo), "--json", *args],
        cwd=str(repo),
        env=run_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"pm_ctl {' '.join(args)} returned non-JSON (rc={proc.returncode}):\n"
            f"stdout={proc.stdout}\nstderr={proc.stderr}"
        ) from exc
    if check and (proc.returncode != 0 or not data.get("ok")):
        raise AssertionError(f"pm_ctl {' '.join(args)} failed (rc={proc.returncode}): {data}")
    return proc.returncode, data


class ProjectManagerTest(unittest.TestCase):
    def setUp(self):
        self.sandbox = pathlib.Path(tempfile.mkdtemp(prefix="pm-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.sandbox)
        home = patch.dict(os.environ, HOME=str(self.sandbox))
        home.start()
        self.addCleanup(home.stop)
        self.repo = self.sandbox / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "master")
        git(self.repo, "config", "user.name", "Tester")
        git(self.repo, "config", "user.email", "tester@example.com")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
        (self.repo / "src" / "b.py").write_text("b = 1\n", encoding="utf-8")
        (self.repo / "shared.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
        (self.repo / "obsolete.txt").write_text("to delete\n", encoding="utf-8")
        (self.repo / "oldname.txt").write_text("rename me\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "initial")

    def _ledger_path(self) -> pathlib.Path:
        return self.repo / ".git" / "pm" / "ledger.json"

    def test_project_plan_and_risk_updates_are_atomic_and_partial(self):
        ui = load_ui()
        orch(self.repo, "init")
        orch(self.repo, "task-add", "--title", "准备灰度", "--write-set", "src/a.py")
        orch(self.repo, "goal-set", "--title", "平稳发布", "--summary", "先验证回退")
        orch(self.repo, "goal-set", "--summary", "验证流量切换")
        orch(self.repo, "milestone-add", "--title", "预演", "--track", "发布", "--task-ids", "T1", "T1")
        orch(self.repo, "milestone-update", "M1", "--status", "in_progress", "--note", "已排期")
        orch(self.repo, "risk-add", "--id", "R1", "--title", "低峰期样本少", "--task-id", "T1",
             "--severity", "high", "--kind", "escalation", "--detail", "可能漏报")
        orch(self.repo, "risk-update", "R1", "--status", "deferred", "--disposal", "补充回放")
        before = self._ledger_path().read_bytes()
        for args in (("milestone-update", "M1", "--task-ids", "missing"), ("risk-update", "R1", "--task-id", "T9"),
                     ("risk-add", "--id", "R1", "--title", "重复"), ("pulse-set",), ("goal-set", "--title", " ")):
            self.assertNotEqual(0, orch(self.repo, *args, check=False)[0])
            self.assertEqual(before, self._ledger_path().read_bytes())
        state = ui.build_state(self.repo / ".git")
        self.assertEqual(("平稳发布", "验证流量切换"), (state["goal"]["title"], state["goal"]["summary"]))
        m, risk = state["milestones"][0], state["risks"][0]
        self.assertEqual(("发布", "in_progress", "已排期", 0, 1), tuple(m[k] for k in ("track", "status", "note", "completed", "total")))
        self.assertEqual(("high", "T1", "deferred", "补充回放"), tuple(risk[k] for k in ("severity", "task_id", "status", "disposal")))
        orch(self.repo, "task-update", "T1", "--phase", "done")
        self.assertEqual(1, ui.build_state(self.repo / ".git")["milestones"][0]["completed"])
        _, result = orch(self.repo, "risk-resolve", "R1", "--disposal", "回放通过")
        self.assertEqual(("resolved", "回放通过", risk["created_at"]), tuple(result["risk"][k] for k in ("status", "disposal", "created_at")))
        orch(self.repo, "milestone-remove", "M1")
        self.assertEqual([], orch(self.repo, "status")[1]["milestones"])

    def test_pulse_legacy_ledger_real_activity_and_stall_boundary(self):
        ui = load_ui()
        common = self.repo / ".git"
        orch(self.repo, "init")
        orch(self.repo, "task-add", "--title", "准备灰度", "--write-set", "src/a.py", "--worktree", str(self.repo))
        old = json.loads(self._ledger_path().read_bytes())
        for key in ("pulse", "goal", "risks", "milestones", "health_probe"):
            old.pop(key)
        old["updated_at"] = "2023-01-01T01:00:00Z"
        self._ledger_path().write_text(json.dumps(old))
        with patch.object(ui.ctl, "utc_now", return_value="2023-01-01T01:30:00Z"):
            self.assertEqual("自主推进中", ui.build_state(common)["pulse"]["label"])
        with patch.object(ui.ctl, "utc_now", return_value="2023-01-01T01:30:01Z"):
            state = ui.build_state(common)
        self.assertEqual(("疑似停滞", [], None), (state["pulse"]["label"], state["workers"], state["health"]))
        self.assertNotIn("pulse", json.loads(self._ledger_path().read_bytes()))
        (self.repo / "src/a.py").write_text("x = 10\n")
        state = ui.build_state(common)
        self.assertEqual("疑似停滞", state["pulse"]["label"])
        self.assertEqual(1, state["unstaffed"][0]["diff"]["file_count"])
        git(self.repo, "restore", "src/a.py")
        orch(self.repo, "pulse-set", "--mode", "advancing", "--headline", "核对限流", "--next-step", "回放",
             "--runway-until", "完成预演", "--next-human-gate", "确认放量")
        for args, event in [
            (("step", "T1", "--note", "完成采样"), "完成采样"),
            (("agent-add", "T1", "--agent-id", "a", "--model", "gpt-6", "--role", "implement",
              "--thread-link", "t3-thread://a"), "派出成员"),
            (("ask", "--title", "是否继续", "--allow-note"), "提交拍板"),
            (("attention-answer", "A1", "--note", "继续"), "已答复"),
            (("agent-update", "T1", "--agent-id", "a", "--status", "done"), "执行完成"),
            (("task-update", "T1", "--phase", "queued"), "更新任务"),
        ]:
            raw = json.loads(self._ledger_path().read_bytes())
            raw["pulse"]["last_activity_at"] = old["updated_at"]
            self._ledger_path().write_text(json.dumps(raw))
            orch(self.repo, *args)
            state = ui.build_state(common)
            pulse = state["pulse"]
            self.assertIn(event, pulse["last_event"])
            self.assertNotEqual(old["updated_at"], pulse["last_activity_at"])
            self.assertEqual("完成预演", pulse["runway_until"])
            if args[0] == "ask":
                self.assertEqual("等你拍板", pulse["label"])
            if args[0] == "attention-answer":
                self.assertEqual("自主推进中", pulse["label"])
                self.assertEqual("t3-thread://a", state["workers"][0]["thread_link"])
        with patch.object(ui.ctl, "utc_now", return_value="2099-01-01T00:00:00Z"):
            self.assertEqual("疑似停滞", ui.build_state(common)["pulse"]["label"])
        for mode, label in (("paused", "已暂停"), ("milestone_done", "阶段完成")):
            orch(self.repo, "pulse-set", "--mode", mode)
            self.assertEqual(label, ui.build_state(common)["pulse"]["label"])

    def test_explicit_pulse_modes_outrank_dirty_worktree_and_running_worker(self):
        ui = load_ui()
        now = "2026-01-01T03:00:00Z"
        for mode, label in (("paused", "已暂停"), ("milestone_done", "阶段完成"), ("waiting_user", "等你拍板")):
            ledger = {"pulse": dict(mode=mode, last_activity_at=now)}
            for workers in ([], [{}]):
                pulse = ui._pulse(ledger, now, [], [{}], [], workers, True, now)
                self.assertEqual(label, pulse["label"])
            self.assertEqual("等你拍板", ui._pulse(ledger, now, [{}], [{}], [], [{}], True)["label"])

    def test_static_dirty_checkout_does_not_renew_pulse(self):
        ui = load_ui()
        orch(self.repo, "init")
        path = str(self.repo)
        orch(self.repo, "task-add", "--title", "准备灰度", "--write-set", "src/a.py", "--worktree", path)
        raw = json.loads(self._ledger_path().read_bytes())
        raw["pulse"].update(mode="advancing", last_activity_at="2026-01-01T00:00:00Z")
        self._ledger_path().write_text(json.dumps(raw))

        def check(now, stats, label):
            with patch.object(ui.ctl, "utc_now", return_value=now):
                state = ui.build_state(self.repo / ".git", diffs={path: stats})
            self.assertEqual([], state["workers"])
            self.assertTrue(state["pulse"]["dirty"])
            self.assertEqual(label, state["pulse"]["label"])

        source = self.repo / "src/a.py"
        source.write_text("x = 10\n")
        baseline = ui._observe_worktree(path, None)
        self.assertIsNone(baseline["last_changed_at"])
        check("2026-01-01T03:00:00Z", baseline, "疑似停滞")
        source.write_text("x = 10\ny = 11\n")
        change = "2026-01-01T03:01:00Z"
        with patch.object(ui.ctl, "utc_now", return_value=change):
            self.assertIsNone(ui._observe_worktree(path, baseline, resuming=True)["last_changed_at"])
            updated = ui._observe_worktree(path, baseline)
        self.assertEqual(change, updated["last_changed_at"])
        check("2026-01-01T03:31:00Z", updated, "自主推进中")
        unchanged = ui._observe_worktree(path, updated)
        self.assertEqual(change, unchanged["last_changed_at"])
        check("2026-01-01T03:31:01Z", unchanged, "疑似停滞")

    def test_efficiency_counts_reviews_by_task_and_interceptions_by_round(self):
        ui = load_ui()
        base = dict(profile="worker", model="codex/gpt-6", tier="mid", phase="done", created_at="2026-01-01T00:00:00Z")
        review = dict(role="verify", status="approved", model="claude-opus-4-6", round=1)
        reject = dict(review, status="changes_requested", findings=["甲", "乙"])
        tasks = [
            dict(base, agents=[review], finished_at="2026-01-01T01:00:00Z", updated_at="2026-03-01T01:00:00Z"),
            dict(base, phase="merged", tier="heavy", agents=[review, reject, dict(reject, round=2), dict(review, round=3)],
                 merged_at="2026-01-01T02:00:00Z"),
            dict(base, phase="verify", agents=[dict(review, model="gpt-6")]),
            dict(base, phase="verify", agents=[dict(review, round=2)]),
            dict(base, phase="verify", agents=[dict(review, status="running")]),
            dict(base, phase="queued"),
        ]
        e = ui._efficiency(tasks, [{}, {"deployed": True}])
        self.assertEqual({"light": 0, "mid": 4, "standard": 0, "heavy": 1}, e["tiers"])
        self.assertEqual((1, 1, 2, 2, 4), tuple(e[k] for k in ("first_pass", "reworked", "reviewed", "changes_requested", "findings")))
        self.assertEqual((5400, 2, 1), (e["median_seconds"], e["delivered"], e["deployed"]))
        self.assertIsNone(ui._efficiency([], [])["median_seconds"])
        team = dict(base, model="codex/gpt-6 + Gemini 4")
        mixed = dict(team, agents=[dict(reject, model="Opus 5.5 + GPT-6")])
        distinct = dict(team, agents=[dict(review, model="Opus 5.5 + Gemini 3")])
        e = ui._efficiency([mixed, distinct], [])
        self.assertEqual((1, 1, 0, 0), (e["reviewed"], e["first_pass"], e["changes_requested"], e["findings"]))

    def test_board_sleeps_until_viewed_and_detail_restarts_sampling(self):
        ui = load_ui()
        orch(self.repo, "init")
        orch(self.repo, "task-add", "--title", "改动", "--write-set", "src/a.py", "--worktree", str(self.repo))
        sampled, built = threading.Event(), threading.Event()
        with patch.object(ui, "_workspace_stats", side_effect=lambda path: sampled.set()), \
                patch.object(ui, "build_state", side_effect=lambda *a, **kw: built.set() or {}), \
                patch.object(ui, "build_task_detail", return_value={}), \
                patch.object(ui, "POLL_INTERVAL_MS", 20), patch.object(ui, "WORKTREE_SAMPLE_SECONDS", .05), \
                patch.object(ui, "VIEWER_IDLE_SECONDS", .2), ui.make_server(self.repo / ".git", self.repo) as server:
            self.assertFalse(sampled.wait(.1))
            self.assertFalse(built.is_set())
            self.assertIsNotNone(server.snapshot())
            self.assertTrue(sampled.wait(1))
            self.assertTrue(built.is_set())
            sampled.clear()
            self.assertTrue(sampled.wait(1))  # periodic while viewed
            time.sleep(.3)
            sampled.clear()
            built.clear()
            self.assertFalse(sampled.wait(.15))
            self.assertFalse(built.is_set())
            self.assertEqual(200, server.task_bytes("T1")[0])
            self.assertTrue(sampled.wait(1))
            self.assertTrue(built.wait(1))

    def test_slow_refresh_preserves_last_body_and_etag_after_write(self):
        ui = load_ui()
        orch(self.repo, "init")
        gate = threading.Event()
        with ui.make_server(self.repo / ".git", self.repo) as server:
            before = server.snapshot()
            self.assertIsNotNone(before)
            with patch.object(ui, "build_state", side_effect=lambda *a, **kw: gate.wait(5) and {"updated": True}):
                try:
                    orch(self.repo, "goal-set", "--title", "更新目标")
                    server.forget_cached()
                    self.assertEqual(before, server.snapshot())
                finally:
                    gate.set()
                after = server.snapshot()
                self.assertNotEqual(before[0], after[0])
                self.assertTrue(json.loads(after[1])["updated"])

    def test_health_probe_formats_timeout_and_failure_isolation(self):
        ui = load_ui()
        legacy = ui._health_result({"at": "2026-01-01T10:00:00Z", "alerts": ["漏报"], "daily": {"发布": 3, "候选": ["A"]}})
        self.assertEqual(("warn", "2026-01-01T10:00:00Z", [3, "1 条"]),
                         (legacy["status"], legacy["updated_at"], [m["value"] for m in legacy["metrics"]]))
        self.assertEqual("ok", ui._health_result({"alerts": [], "daily": None})["status"])
        for command, reason in (("sleep 4", "超时"), ("exit 3", "执行失败"), ("echo broken", "格式有误"),
                                ("echo '{}'", "格式有误"), ("echo '{\"status\":\"ok\",\"metrics\":[1]}'", "格式有误")):
            result = ui._sample_health(dict(cmd=command, cwd=str(self.repo), timeout=0.1))
            self.assertEqual("error", result["status"])
            self.assertIn(reason, result["headline"])

    def test_health_timer_repeats_and_reconfiguration_discards_old_sample(self):
        ui = load_ui()
        changed = threading.Event()
        sampler = ui.HealthSampler(changed)
        self.addCleanup(sampler.close)
        first = dict(cmd="echo started > signal; sleep 20", cwd=str(self.repo), timeout=30, interval=60)
        sampler.configure(first)
        deadline = time.monotonic() + 5
        while not (self.repo / "signal").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((self.repo / "signal").exists())
        config = dict(first, cmd="echo ok >> done; echo '{\"status\":\"ok\"}'", interval=1)
        sampler.configure(config)
        while time.monotonic() < deadline:
            changed.wait(.2)
            changed.clear()
            current = sampler.configure(config)
            self.assertNotEqual("error", current.get("status"))
            if current.get("status") == "ok" and (self.repo / "done").read_text().count("ok") >= 2:
                break
        else:
            self.fail("replacement probe did not run on its interval")
        self.assertIsNone(sampler.configure(None))
        self.assertFalse(sampler.refresh())

    def test_health_http_cache_refresh_and_conditional_state(self):
        ui = load_ui()
        common = self.repo / ".git"
        orch(self.repo, "init")
        orch(self.repo, "task-add", "--title", "改动", "--write-set", "src/a.py", "--worktree", str(self.repo))
        script = self.repo / "report.py"
        script.write_text("from pathlib import Path\nimport time, json\n"
                          "p=Path('calls')\nn=1+int(p.read_text()) if p.exists() else 1\np.write_text(str(n))\n"
                          "while not Path('ready').exists(): time.sleep(.02)\n"
                          "print(json.dumps(dict(status='ok',metrics=[dict(label='n',value=n)])))\n")
        for arg in ("--interval", "--timeout"):
            self.assertNotEqual(0, orch(self.repo, "health-config", "--cmd", "true", arg, "0", check=False)[0])
        _, result = orch(self.repo, "health-config", "--cmd", sys.executable + " report.py", "--cwd", str(self.repo),
                         "--label", "业务巡检", "--interval", "60", "--timeout", "10")
        self.assertEqual(60, result["health_probe"]["interval"])
        gate = threading.Event()
        with patch.object(ui, "_worktree_diff", side_effect=lambda *_: gate.wait(6)):
            server = ui.make_server(common, self.repo)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=5)))
            self.addCleanup(gate.set)
            base = "http://127.0.0.1:%d" % server.server_address[1]
            refresh = base + "/api/health/refresh"
            headers = {"X-Dispatch-Request": "1", "Origin": base}
            url = base + "/api/state"

            def wait_for(predicate):
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    status, body = http_get(url)
                    if status == 200 and predicate(json.loads(body)):
                        return json.loads(body)
                    time.sleep(.03)
                self.fail("missing state: " + body[:500])

            state = wait_for(lambda s: (self.repo / "calls").exists() and s["health"]["refreshing"])
            self.assertNotIn("report.py", json.dumps(state))
            self.assertEqual(403, http_post(refresh, {})[0])
            self.assertEqual(202, http_post(refresh, {}, headers)[0])
            (self.repo / "ready").touch()
            settled = wait_for(lambda s: s["health"].get("metrics"))
            self.assertEqual("业务巡检", settled["health"]["label"])
            self.assertEqual(1, settled["health"]["metrics"][0]["value"])
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=2) as response:
                tag = response.headers["ETag"]
            req = urllib.request.Request(url, headers={"If-None-Match": tag})
            self.assertEqual(304, http_get(req)[0])
            self.assertEqual(202, http_post(refresh, {}, headers)[0])
            wait_for(lambda s: s["health"].get("metrics", [{}])[0].get("value") == 2)
            self.assertEqual("2", (self.repo / "calls").read_text())
            gate.set()
            orch(self.repo, "health-config", "--clear")
            wait_for(lambda s: s["health"] is None)
            self.assertEqual(404, http_post(refresh, {}, headers)[0])
            self.assertIsNone(json.loads(self._ledger_path().read_bytes())["health_probe"])


if __name__ == "__main__":
    unittest.main()

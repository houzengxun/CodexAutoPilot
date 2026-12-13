"""发布版回归检查。所有会话、账号与额度均来自本地夹具。"""
import argparse
import importlib.util
import json
import pathlib
import subprocess
from unittest.mock import patch

from cap import config, codex_adapter, quota
from cap.api import Api
from cap.runtime import Runtime
from cap.scheduler import DONE, FAILED, RUNNING
from tests import fakeenv
from tests.test_scheduler import Base


class ReleaseTests(Base):
    def test_health_probes_executors_once(self):
        runtime = self.runtime()
        with patch.object(runtime, "chain_status", return_value={"codex_bin": "test"}) as probe:
            self.assertEqual(runtime.health()["codex_bin"], "test")
            probe.assert_called_once_with()

    def test_local_limits_in_tail_and_before_long_output(self):
        folder = config.CODEX_HOME / "sessions"
        folder.mkdir(exist_ok=True)
        path = folder / "rollout-test.jsonl"
        def snapshot(used):
            limits = {"primary": {"used_percent": used, "window_minutes": 300}}
            return json.dumps({"payload": {"rate_limits": limits}}) + "\n"

        output = json.dumps({"payload": "x" * 70000}) + "\n"
        path.write_text(snapshot(10) + output + snapshot(80) +
                        '{"payload":{"rate_limits":{"primary":null}}}\n'
                        '{"payload":"rate_limits"}\n{"rate_limits":', encoding="utf-8")
        self.assertEqual(quota.from_local_rollout()["primary"]["used_percent"], 80)
        path.write_text(snapshot(10) + output, encoding="utf-8")
        self.assertEqual(quota.from_local_rollout()["primary"]["used_percent"], 10)

    def runtime(self, dry=False):
        with patch.object(Runtime, "_refresh_quota_bg"), patch.object(codex_adapter, "find_codex", return_value=None):
            runtime = Runtime(self.store, dry_run=dry)
        self.addCleanup(runtime.stop)
        return runtime

    def test_paused_start_stop_survives_restart(self):
        runtime = self.runtime()
        self.assertFalse(runtime.enabled)
        api = Api(runtime, self.store)
        with patch.object(runtime, "health", return_value={}):
            api.control({"action": "start"})
            self.assertTrue(self.runtime().enabled)
            api.control({"action": "stop"})
            self.assertFalse(self.runtime().enabled)

    def test_old_default_enabled_migrates_to_paused(self):
        config.save({"version": "0.1.0", "enabled": True})
        self.assertFalse(self.runtime().enabled)
        config.set_value("enabled", True)
        self.assertTrue(self.runtime().enabled)

    def test_reenroll_only_new_failure_after_automatic_completion(self):
        old = self.add_task(state=DONE, note="最新 turn 已完成，无需续跑")
        candidate = dict(thread_id=self.tid, turn_id="new", failed_at=old["updated_at"] + 1)
        self.assertTrue(self.store.enroll_interruption(candidate, "acct-A", 5, 12))
        self.assertFalse(self.store.enroll_interruption(candidate, "acct-A", 5, 12))
        self.store.update_task(old["id"], state=DONE, note="已取消")
        candidate["turn_id"] = "later"
        self.assertFalse(self.store.enroll_interruption(candidate, "acct-A", 5, 12))

    def test_busy_does_not_consume_budget(self):
        self.restored()
        self.add_task(max_rounds=1)
        with patch.object(self.chain, "resume", return_value=codex_adapter.Result(False, "cli", detail={"busy": True})):
            self.tick()
        self.assertEqual(self.task()["attempts"], 0)
        self.assertEqual(self.store.resumes_today(), 0)

    def test_cli_dry_run_uses_snapshot(self):
        self.restored()
        task = self.add_task()
        spec = importlib.util.spec_from_file_location("cap_cli", pathlib.Path(__file__).resolve().parents[1] / "bin/cap-cli.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        with patch.object(Runtime, "_refresh_quota_bg"), patch.object(cli, "store", return_value=self.store), patch.object(self.store, "close"), patch.object(codex_adapter, "find_codex", return_value=None), patch.object(codex_adapter.ExecutorChain, "resume", side_effect=AssertionError("live dispatch")), patch("builtins.print"):
            self.assertEqual(cli.cmd_once(argparse.Namespace(dry_run=True)), 0)
        plan = json.loads((config.SUPPORT_DIR / "dry_run_sent.jsonl").read_text())
        self.assertEqual(plan["thread_id"], self.tid)
        self.assertEqual(self.task(), task)
        self.assertFalse(self.store.attempts_of(task["id"]))
        self.assertIsNone(self.store.claim_result(self.tid, self.turn))

    def test_account_missing_stops_dispatch(self):
        self.restored()
        self.add_task()
        self.auth.unlink()
        self.tick()
        self.assertFalse(self.chain.calls)

    def test_unconfirmed_quota_stops_dispatch(self):
        self.add_task()
        for source in ("none", "cache", "local_rollout"):
            with patch.object(self.sched.quota, "fetch", return_value={"source": source, "exhausted": False}):
                self.tick()
        self.assertFalse(self.chain.calls)

    def test_retry_claim_has_one_owner(self):
        task = self.add_task()
        args = (self.tid, self.turn, task["id"], "fake")
        self.assertTrue(self.store.claim_resume(*args))
        self.store.finish_claim(self.tid, self.turn, "retry")
        self.assertTrue(self.store.claim_resume(*args))
        self.assertFalse(self.store.claim_resume(*args))

    def test_timeout_stops_cli_fallback(self):
        cli = codex_adapter.CliExecutor("/fake/codex")
        with patch.object(cli, "available", return_value=True), patch("subprocess.run", side_effect=subprocess.TimeoutExpired("codex", 180)) as run:
            result = cli.resume(self.tid, "继续")
        self.assertTrue(result.detail["uncertain"])
        self.assertEqual(run.call_count, 1)

    def test_app_server_timeout_sends_only_once(self):
        app = codex_adapter.AppServerExecutor("/fake/codex")
        with patch.object(app, "available", return_value=True), patch.object(app, "_try_methods"), patch.object(app, "_rpc", side_effect=TimeoutError) as rpc:
            result = app.resume(self.tid, "继续")
        self.assertTrue(result.detail["uncertain"])
        self.assertEqual(rpc.call_count, 1)

    def test_uncertain_delivery_verified_once(self):
        self.restored()
        self.add_task()
        uncertain = codex_adapter.Result(False, "cli", detail={"uncertain": True})
        with patch.object(self.chain, "resume", return_value=uncertain) as send:
            self.tick()
            self.assertEqual(self.task()["state"], RUNNING)
            self.tick(200)
            self.assertEqual(self.task()["state"], FAILED)
            self.tick(400)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(self.store.claim_result(self.tid, self.turn), "uncertain")

    def test_verify_before_scheduling_higher_priority(self):
        self.restored()
        self.add_task(priority=0)
        self.tick()
        fakeenv.add_turn(self.paths["codex"], self.tid, "finished", "completed", ts=int(self.now)+1)
        tid = "higher"
        fakeenv.add_thread(self.paths["codex"], tid)
        fakeenv.add_turn(self.paths["codex"], tid, "source", "failed", fakeenv.QUOTA_ERR)
        self.store.upsert_task(tid, last_turn_id="source", priority=99, state="pending", account_id="acct-A")
        self.tick(120)
        self.assertEqual(self.task()["state"], DONE)
        self.assertEqual(self.store.task_by_thread(tid)["state"], RUNNING)

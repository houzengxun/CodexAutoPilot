import unittest
from unittest.mock import patch

from cap import codex_adapter, config
from cap.api import Api
from cap.scheduler import DONE, PAUSED, QUEUED, RUNNING, Scheduler
from tests import fakeenv
from tests.test_scheduler import Base


class QueueLifecycle(Base):
    def test_interrupted_turn_releases_slot_after_restart(self):
        self.restored()
        self.add_task()
        receipt = codex_adapter.Result(True, "cli_queue", detail={"queued": True})
        with patch.object(self.chain, "resume", return_value=receipt) as send:
            self.tick()
            fakeenv.add_turn(self.paths["codex"], self.tid, "next", "inProgress",
                             ts=int(self.now) + 1)
            self.tick(offset=60)
            self.assertEqual(self.task()["state"], RUNNING)
            other = "another-thread"
            fakeenv.add_thread(self.paths["codex"], other, cwd="/tmp/work")
            fakeenv.add_turn(self.paths["codex"], other, "blocked", "failed", fakeenv.QUOTA_ERR)
            self.store.upsert_task(other, account_id="acct-A", last_turn_id="blocked")
            fakeenv.add_turn(self.paths["codex"], self.tid, "next", "interrupted",
                             ts=int(self.now) + 90)
            self.sched = Scheduler(self.store, chain=self.chain)
            self.tick(offset=300)
            self.assertEqual(self.task()["state"], PAUSED)
            self.assertEqual(self.store.claim_result(self.tid, self.turn), "ok")
            self.assertEqual([call.args[0] for call in send.call_args_list], [self.tid, other])

    def test_queue_receipt_survives_restart_and_delayed_delivery(self):
        self.restored()
        task = self.add_task(max_rounds=1)
        receipt = codex_adapter.Result(True, "cli_queue", message="已排入 Codex",
                                      detail={"queued": True})
        with patch.object(self.chain, "resume", return_value=receipt) as send:
            self.tick()
            self.assertEqual(self.task()["state"], QUEUED)
            self.assertEqual(self.store.last_attempt(task["id"])["executor"], "cli_queue")
            self.sched = Scheduler(self.store, chain=self.chain)
            self.sched.nudge(task["id"])
            self.tick(offset=1800)
            self.assertEqual(self.task()["state"], QUEUED)
            fakeenv.add_turn(self.paths["codex"], self.tid, "new-turn", "completed",
                             ts=int(self.now) + 1801)
            self.tick(offset=1900)
            self.assertEqual(self.task()["state"], DONE)
            self.tick(offset=2000)
            send.assert_called_once()

    def test_auto_import_switch_is_independent_of_scheduler(self):
        api = Api(unittest.mock.Mock(), self.store)
        for value in (True, False):
            status, _ = api.control({"action": "auto_import", "enabled": value})
            self.assertEqual(status, 200)
            self.assertIs(config.get("auto_import"), value)
            self.assertFalse(config.get("enabled"))
        self.assertEqual(api.control({"action": "auto_import", "enabled": "false"})[0], 400)


class QueueCommand(unittest.TestCase):
    def setUp(self):
        from uuid import uuid4
        self.thread = str(uuid4())
        self.cli = codex_adapter.CliExecutor("codex")
        self.help = self.result(0, "--thread --message --resume")

    @staticmethod
    def result(code, stdout="", stderr=""):
        from subprocess import CompletedProcess
        return CompletedProcess([], code, stdout, stderr)

    def test_queue_receipt_and_resume_warning(self):
        from uuid import uuid4
        message = str(uuid4())
        receipt = self.result(0, f"Queued message {message} for thread {self.thread}.",
                              "Warning: message was queued, but could not resume thread")
        with patch.object(codex_adapter.subprocess, "run", side_effect=[self.help, receipt]) as launch:
            outcome = self.cli.queue_if_supported(self.thread, "继续")
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.detail["queue_message_id"], message)
        self.assertEqual(launch.call_args.args[0],
                         ["codex", "queue", "--thread", self.thread, "--message=继续", "--resume"])

    def test_old_cli_and_uncertain_delivery(self):
        with patch.object(codex_adapter.subprocess, "run", return_value=self.result(2)) as launch:
            self.assertIsNone(self.cli.queue_if_supported(self.thread, "继续"))
            launch.assert_called_once()
        with patch.object(codex_adapter.subprocess, "run",
                          side_effect=[self.help, self.result(1)]) as launch:
            self.assertTrue(self.cli.queue_if_supported(self.thread, "继续").detail["uncertain"])
            self.assertEqual(launch.call_count, 2)

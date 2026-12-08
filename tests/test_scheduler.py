"""调度器可靠性测试：额度耗尽、恢复、重启、排队、幂等、多轮、各类护栏。

运行： python3 -m unittest discover -s tests -v
只使用临时目录与假状态库，不触碰真实 Codex 数据。
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import unittest
import uuid

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tests import fakeenv  # noqa: E402
from cap import config  # noqa: E402
from cap.scheduler import (BLOCKED_ACCOUNT, BLOCKED_CAP, DONE, FAILED, PENDING,  # noqa: E402
                           RESUMING, RUNNING, WAITING, Scheduler)
from cap.store import Store  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="cap-test-"))
        self.paths = fakeenv.isolate(self.tmp)
        self.auth = self.paths["codex"] / "auth.json"
        self.auth.write_text(json.dumps({
            "auth_mode": "chatgpt",
            "tokens": {"access_token": "x", "account_id": "acct-A"},
        }), "utf-8")
        self.store = Store(str(self.paths["support"] / "state.db"))
        self.chain = fakeenv.FakeChain()
        self.sched = Scheduler(self.store, chain=self.chain)
        self.tid = str(uuid.uuid4())
        fakeenv.add_thread(self.paths["codex"], self.tid, title="fixture", cwd="/tmp/work")
        self.turn = "turn-failed-1"
        fakeenv.add_turn(self.paths["codex"], self.tid, self.turn, "failed",
                         error=fakeenv.QUOTA_ERR)
        self.now = time.time()

    def tearDown(self) -> None:
        try:
            self.store.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def task(self):
        return self.store.task_by_thread(self.tid)

    def add_task(self, **kw):
        base = {"state": PENDING, "last_turn_id": self.turn, "max_rounds": 6,
                "cwd": "/tmp/work", "account_id": "acct-A"}
        base.update(kw)
        return self.store.upsert_task(self.tid, **base)

    def tick(self, offset: float = 0.0):
        return self.sched.tick(now=self.now + offset)

    def exhausted(self) -> None:
        fakeenv.set_quota(self.paths["fixture"], primary_used=100.0,
                          secondary_used=20.0, primary_reset_in=3600,
                          limit_reached=True)

    def restored(self) -> None:
        fakeenv.set_quota(self.paths["fixture"], primary_used=8.0,
                          secondary_used=20.0, primary_reset_in=1200)


class TestQuotaGate(Base):
    def test_fresh_quota_can_recover_earlier_than_estimated_reset(self):
        self.exhausted()
        self.add_task()
        self.tick()
        self.assertGreater(self.task()["next_action_at"], self.now + 3000)
        self.restored()
        self.tick(offset=5)
        self.assertEqual(len(self.chain.calls), 1)

    def test_waits_when_exhausted_and_never_sends(self):
        self.exhausted()
        self.add_task()
        self.tick()
        t = self.task()
        self.assertEqual(t["state"], WAITING)
        self.assertEqual(self.chain.calls, [])
        self.assertGreaterEqual(t["next_action_at"], int(self.now) + 3000)
        self.assertTrue(any(e["kind"] == "quota" for e in self.store.events_tail(20)))

    def test_sends_after_quota_restored(self):
        self.exhausted()
        self.add_task()
        self.tick()
        self.assertEqual(self.chain.calls, [])
        self.restored()
        self.tick(offset=3700)
        self.assertEqual(len(self.chain.calls), 1)
        self.assertEqual(self.chain.calls[0]["thread_id"], self.tid)
        self.assertEqual(self.task()["state"], RUNNING)

    def test_stale_reset_time_keeps_waiting_then_sends(self):
        """恢复时间已过但接口仍报耗尽：不硬发，继续小步轮询。"""
        fakeenv.set_quota(self.paths["fixture"], primary_used=100.0,
                          primary_reset_in=0, limit_reached=True)
        self.add_task()
        self.tick()
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.task()["state"], WAITING)
        self.assertLessEqual(self.task()["next_action_at"], int(self.now) + 200)


class TestResumeLifecycle(Base):
    def test_resume_then_completed_turn_finishes(self):
        self.restored()
        self.add_task()
        self.tick()
        self.assertEqual(len(self.chain.calls), 1)
        fakeenv.add_turn(self.paths["codex"], self.tid, "turn-after-resume", "completed",
                         ts=int(time.time()) + 1)
        self.tick(offset=60)
        self.assertEqual(self.task()["state"], DONE)
        # 再跑也不会重复发送
        self.tick(offset=120)
        self.assertEqual(len(self.chain.calls), 1)

    def test_double_tick_does_not_double_send(self):
        self.restored()
        self.add_task()
        self.tick()
        self.assertEqual(len(self.chain.calls), 1)
        # 模拟重新评估同一中断点（把状态拨回 pending）
        self.store.update_task(self.task()["id"], state=PENDING, next_action_at=0)
        self.tick(offset=5)
        self.assertEqual(len(self.chain.calls), 1, "同一 turn 不允许重复发送")
        self.assertEqual(self.task()["state"], RUNNING, "应转入观察态而不是重发")
        fakeenv.add_turn(self.paths["codex"], self.tid, "turn-after-resume", "completed",
                         ts=int(time.time()) + 1)
        self.tick(offset=60)
        self.assertEqual(self.task()["state"], DONE)
        self.assertEqual(len(self.chain.calls), 1)

    def test_manual_completion_is_not_resumed(self):
        """人已经手动续过并完成：最新 turn 已完成，直接收敛。"""
        self.restored()
        self.add_task()
        fakeenv.add_turn(self.paths["codex"], self.tid, "turn-human", "completed",
                         ts=int(time.time()) + 1)
        self.tick()
        self.assertEqual(self.chain.calls, [])
        self.assertEqual(self.task()["state"], DONE)

    def test_multi_round_exhaustion(self):
        self.restored()
        self.add_task(max_rounds=5)
        self.tick()
        self.assertEqual(len(self.chain.calls), 1)
        # 续跑后又一次额度耗尽
        fakeenv.add_turn(self.paths["codex"], self.tid, "turn-failed-2", "failed",
                         error=fakeenv.QUOTA_ERR, ts=int(time.time()) + 1)
        self.tick(offset=60)
        t = self.task()
        self.assertEqual(t["state"], WAITING)
        self.assertEqual(t["last_turn_id"], "turn-failed-2")
        self.assertEqual(len(self.chain.calls), 1, "额度未恢复前不能再发")
        # 额度恢复 → 第二轮
        self.tick(offset=60 + 4000)
        self.assertEqual(len(self.chain.calls), 2)
        self.assertEqual(self.task()["attempts"], 2)

    def test_needs_wait_keeps_task_queued(self):
        self.restored()
        self.chain.needs_wait = True
        self.add_task()
        self.tick()
        t = self.task()
        self.assertEqual(t["state"], WAITING)
        self.assertEqual(len(self.chain.calls), 1)
        self.assertEqual(self.store.claim_result(self.tid, self.turn), "retry")


class TestRestart(Base):
    def test_restart_while_waiting_continues(self):
        self.exhausted()
        self.add_task()
        self.tick()
        self.assertEqual(self.task()["state"], WAITING)
        # 模拟进程重启
        chain2 = fakeenv.FakeChain()
        sched2 = Scheduler(self.store, chain=chain2)
        sched2.tick(now=self.now + 10)
        self.assertEqual(chain2.calls, [])
        self.assertEqual(self.task()["state"], WAITING)
        self.restored()
        sched2.tick(now=self.now + 3700)
        self.assertEqual(len(chain2.calls), 1)
        self.assertEqual(self.task()["state"], RUNNING)

    def test_restart_mid_send_does_not_resend(self):
        self.restored()
        self.add_task()
        # 上次进程在发送瞬间挂掉：状态停在 resuming，且没有任何新 turn
        t = self.task()
        self.store.update_task(t["id"], state=RESUMING, attempts=1)
        self.store.start_attempt(t["id"], 1, "fake_ok", 10, 20)
        self.store.claim_resume(self.tid, self.turn, t["id"], "fake_ok")
        sched2 = Scheduler(self.store, chain=fakeenv.FakeChain())
        sched2.tick(now=self.now + 3000)
        self.assertEqual(self.task()["state"], FAILED)
        self.assertEqual(self.store.claim_result(self.tid, self.turn), "uncertain")
        self.assertEqual(len(sched2.chain.calls), 0, "结果未知时不得重发")

    def test_restart_mid_send_recognizes_delivered_turn(self):
        self.restored()
        self.add_task()
        t = self.task()
        self.store.update_task(t["id"], state=RESUMING, attempts=1)
        started = int(time.time())
        self.store.start_attempt(t["id"], 1, "fake_ok", 10, 20)
        self.store.claim_resume(self.tid, self.turn, t["id"], "fake_ok")
        fakeenv.add_turn(self.paths["codex"], self.tid, "turn-delivered", "completed",
                         ts=started + 2)
        sched2 = Scheduler(self.store, chain=fakeenv.FakeChain())
        sched2.tick(now=self.now + 3000)
        self.assertEqual(self.task()["state"], DONE)
        self.assertEqual(len(sched2.chain.calls), 0)


class TestQueuePriority(Base):
    def test_priority_order_with_single_slot(self):
        self.restored()
        ids = []
        for i, prio in enumerate((3, 9, 5)):
            tid = str(uuid.uuid4())
            fakeenv.add_thread(self.paths["codex"], tid, title=f"t{i}", cwd="/tmp/work")
            fakeenv.add_turn(self.paths["codex"], tid, f"turn-{i}", "failed",
                             error=fakeenv.QUOTA_ERR, ts=int(time.time()) - 10 - i)
            self.store.upsert_task(tid, state=PENDING, last_turn_id=f"turn-{i}",
                                   priority=prio, max_rounds=4, account_id="acct-A")
            ids.append((prio, tid))
        self.chain.executor = "dry_run"
        order = []
        for step in range(8):
            before = len(self.chain.calls)
            self.sched.tick(now=self.now + step * 60)
            for c in self.chain.calls[before:]:
                order.append(c["thread_id"])
        expected = [tid for prio, tid in sorted(ids, key=lambda x: -x[0])]
        self.assertEqual(order, expected)
        self.assertTrue(all(self.store.task_by_thread(t)["state"] == DONE for _, t in ids))


class TestGuards(Base):
    def test_account_mismatch_blocks(self):
        self.restored()
        self.add_task(account_id="acct-B")
        self.tick()
        self.assertEqual(self.task()["state"], BLOCKED_ACCOUNT)
        self.assertEqual(self.chain.calls, [])

    def test_missing_fingerprint_blocks(self):
        """既没有指纹、检测也找不到中断 turn → 拒绝发送。"""
        self.restored()
        bare = str(uuid.uuid4())
        fakeenv.add_thread(self.paths["codex"], bare, title="no-turns", cwd="/tmp")
        self.store.upsert_task(bare, state=PENDING, last_turn_id="", max_rounds=3,
                               account_id="acct-A")
        self.sched.tick(now=self.now)
        self.assertEqual(self.store.task_by_thread(bare)["state"], FAILED)
        self.assertEqual(self.chain.calls, [])

    def test_thread_missing_blocks(self):
        self.restored()
        ghost = str(uuid.uuid4())
        self.store.upsert_task(ghost, state=PENDING, last_turn_id="t", max_rounds=3,
                               account_id="acct-A")
        self.sched.tick(now=self.now)
        self.assertEqual(self.store.task_by_thread(ghost)["state"], FAILED)
        self.assertEqual(self.chain.calls, [])

    def test_max_rounds_blocks(self):
        self.restored()
        self.add_task(attempts=3, max_rounds=3)
        self.tick()
        self.assertEqual(self.task()["state"], BLOCKED_CAP)
        self.assertEqual(self.chain.calls, [])

    def test_daily_budget_blocks(self):
        self.restored()
        config.save({**config.load(), "daily_resume_limit": 1})
        self.add_task()
        t = self.task()
        aid = self.store.start_attempt(t["id"], 1, "fake_ok", 1, 1)
        self.store.finish_attempt(aid, "ok", "", "")
        self.tick()
        self.assertEqual(self.task()["state"], WAITING)
        self.assertEqual(self.chain.calls, [])
        self.assertIn("今日", self.task()["note"])

    def test_verify_without_new_turn_marks_unknown(self):
        self.restored()
        self.add_task()
        self.tick()
        self.assertEqual(self.task()["state"], RUNNING)
        self.tick(offset=200)
        self.assertEqual(self.task()["state"], FAILED)
        self.assertIn("未观察到", self.task()["last_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

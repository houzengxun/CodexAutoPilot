"""调度器：把「额度状态」和「任务状态」合成一个可恢复的状态机。

设计铁律（对应需求的第 3/4/6/10 条）：
  1. 只续跑「最近一个 turn 因额度不足而中断」的会话；判定依据是官方本地状态库
     里的 codexErrorInfo == usageLimitExceeded，而不是猜文本。
  2. 发送前做二次确认：如果这期间已经有新 turn（人手动续过了 / 我们上次已经发过），
     就地收敛，绝不重复发送。
  3. 幂等表 resume_claims 以 (thread_id, source_turn_id) 为主键，
     INSERT 撞唯一约束即说明「同一中断点已续过」，直接视为完成。
  4. 发送失败只退避重试，不放大轮次；达到 max_rounds 或日预算即停机等人工。
  5. 进程重启时，进行中的发送按「是否出现了新 turn」判定结果；无法判定就标记
     failed 让人确认，不盲目重发。
  6. 账号变化、线程消失、缺少 turn 指纹 —— 一律拒绝发送。
"""
from __future__ import annotations

import random
import time
from typing import Any, Dict, Optional

from . import codex_adapter, config, detect, quota
from .store import Store

# 任务状态
PENDING = "pending"          # 待判定/待重试
WAITING = "waiting_quota"    # 额度耗尽，排队等恢复
RESUMING = "resuming"        # 正在发送（短驻留状态，兼作互斥标记）
RUNNING = "running"          # 已发送，等待观察结果
QUEUED = "queued"            # Codex 已接收消息，等待原会话处理
DONE = "done"
PAUSED = "paused"
FAILED = "failed"
BLOCKED_ACCOUNT = "blocked_account"
BLOCKED_CAP = "blocked_cap"

ACTIVE = [PENDING, WAITING, RESUMING, RUNNING, QUEUED]


class Scheduler:
    """单线程 tick 驱动；daemon 每 2 秒调一次 tick()。"""

    def __init__(self, store: Store, quota_client: Optional[quota.QuotaClient] = None,
                 chain: Optional[codex_adapter.ExecutorChain] = None):
        self.store = store
        self.quota = quota_client or quota.QuotaClient(store)
        self.chain = chain or codex_adapter.ExecutorChain()
        self.last_quota: Dict[str, Any] = {}
        self._recovered = False

    # ------------------------------------------------------------------ 小工具
    def _log(self, level: str, kind: str, msg: str, task_id: Optional[int] = None,
             thread_id: str = "") -> None:
        self.store.event(msg, kind=kind, level=level, task_id=task_id, thread_id=thread_id)

    def _verify_window(self) -> float:
        return float(config.get("verify_window_s") or 45)

    # ------------------------------------------------------------------ 主循环
    def tick(self, now: Optional[float] = None) -> Dict[str, Any]:
        now = now or time.time()
        if not self._recovered:
            self._recover(now)

        snap = self.quota.fetch()
        self.last_quota = snap
        blocked = quota.QuotaClient.blocked_until(snap)
        # 恢复时间已过但接口仍报耗尽：服务端还没结算，小幅轮询而不是硬发
        if blocked and blocked <= now and snap.get("exhausted"):
            blocked = now + 90

        account = (quota.auth_account() or {}).get("account_id", "")
        cfg_max = max(1, int(config.get("max_concurrent") or 1))
        for task in self.store.tasks([RUNNING, QUEUED]):
            self._verify(task, now)
        running = self.store.tasks([RUNNING, RESUMING, QUEUED])
        free = max(0, cfg_max - len(running))

        for t in self.store.tasks([PENDING, WAITING]):
            try:
                if free <= 0:
                    break
                if self._maybe_resume(t, now, blocked, account):
                    free -= 1
            except Exception as e:  # noqa: BLE001 — 单任务异常不能拖垮守护进程
                self._log("error", "scheduler",
                          f"任务 {t.get('id')} 调度异常: {type(e).__name__}: {e}",
                          t.get("id"), t.get("thread_id") or "")
        return snap

    # ------------------------------------------------------------------ 恢复
    def _recover(self, now: float) -> None:
        """进程重启后的对账：绝不假设「上次发送成功」或「失败」。"""
        self._recovered = True

        for t in self.store.tasks([RESUMING]):
            att = self.store.last_attempt(t["id"]) or {}
            started = float(att.get("started_at") or now)
            latest = detect.latest_turn(t["thread_id"])
            if (latest and latest.get("turn_id") != (t.get("last_turn_id") or "")
                    and float(latest.get("ts") or 0) >= started - 10):
                self._on_new_turn(t, latest, now)
                self._log("info", "recover",
                          f"任务 {t['id']} 重启后确认上次发送已生效", t["id"], t["thread_id"])
                continue
            self.store.finish_claim(t["thread_id"], t.get("last_turn_id") or "", "uncertain")
            if att.get("id"):
                self.store.finish_attempt(int(att["id"]), "unknown", "",
                                          "进程重启，结果未知")
            self.store.update_task(t["id"], state=FAILED,
                                   last_error="进程重启时续跑结果未知，请人工确认后再恢复")
            self._log("warn", "recover",
                      f"任务 {t['id']} 重启时正在发送，结果未知，已置为 failed",
                      t["id"], t["thread_id"])

        for t in self.store.tasks([RUNNING]):
            if float(t.get("next_action_at") or 0) < now - self._verify_window() * 4:
                self._verify(t, now)

    # ------------------------------------------------------------------ 发送前判定
    def _maybe_resume(self, task: Dict[str, Any], now: float,
                      blocked: Optional[float], account: str) -> bool:
        tid = task["thread_id"]
        grace = float(config.get("resume_grace_s") or 25)
        jitter = float(config.get("resume_jitter_s") or 40)
        verify = self._verify_window()

        if self.store.claim_result(tid, task.get("last_turn_id") or "") == "queued":
            self.store.update_task(task["id"], state=QUEUED, next_action_at=int(now),
                                   note="已排入 Codex，等待原会话处理")
            self._verify(self.store.task(task["id"]), now)
            return True

        # 1) 账号一致性：任务绑定账号后不允许漂移
        acc_task = (task.get("account_id") or "").strip()
        if acc_task and account and acc_task != account:
            if task["state"] != BLOCKED_ACCOUNT:
                self.store.update_task(task["id"], state=BLOCKED_ACCOUNT,
                                       note="本机登录账号与任务记录不一致")
                self._log("error", "guard",
                          "登录账号已变化，为避免错发已停止该任务", task["id"], tid)
            return False
        if not account or not acc_task:
            self.store.update_task(task["id"], state=WAITING, note="等待确认任务与登录账号")
            return False

        # 2) 轮次上限
        if int(task.get("attempts") or 0) >= int(task.get("max_rounds") or 0):
            if task["state"] != BLOCKED_CAP:
                self.store.update_task(task["id"], state=BLOCKED_CAP,
                                       note=f"已续跑 {task['attempts']} 轮，达到上限")
                self._log("warn", "guard",
                          f"达到最大续跑轮次 {task['max_rounds']}，停机等人工", task["id"], tid)
            return False

        # 3) 日预算
        limit = int(config.get("daily_resume_limit") or 0)
        if limit and self.store.resumes_today() >= limit:
            nxt = _next_day_start(now) + 300
            if float(task.get("next_action_at") or 0) < nxt:
                self.store.update_task(task["id"], state=WAITING, next_action_at=int(nxt),
                                       note=f"今日续跑已达 {limit} 次上限")
                self._log("warn", "guard", f"今日续跑次数已达 {limit}，明日再试",
                          task["id"], tid)
            return False

        # 4) 二次确认：最近 turn 是否仍是「额度中断」
        latest = detect.latest_turn(tid)
        if latest:
            new_turn = latest.get("turn_id") != (task.get("last_turn_id") or "")
            status = latest.get("status") or ""
            reason = latest.get("reason") or ""
            if new_turn or status in ("completed", "inProgress"):
                if reason == detect.QUOTA_ERR_CODE:
                    self.store.update_task(task["id"], last_turn_id=latest["turn_id"],
                                           state=WAITING, resumed_turn_id="")
                    self._log("info", "detect",
                              f"发现新的额度中断 turn {latest['turn_id'][:8]}，重新排队",
                              task["id"], tid)
                    task = self.store.task(task["id"]) or task
                elif status == "completed":
                    self._mark_done(task, "最新 turn 已完成，无需续跑")
                    return False
                elif status == "inProgress":
                    self.store.update_task(task["id"], resumed_turn_id=latest["turn_id"],
                                           state=RUNNING, next_action_at=int(now + verify),
                                           last_error="", note="原会话已有新一轮，正在观察")
                    return False
                elif status == "failed" and reason:
                    self.store.update_task(task["id"], state=FAILED,
                                           last_error=f"最近 turn 失败（{reason}），非额度原因")
                    self._log("warn", "detect",
                              f"最近 turn 因 {reason} 失败，不是额度问题，不续跑",
                              task["id"], tid)
                    return False

        quota_wait_note = "额度耗尽，等待自然恢复"
        # 5) 额度闸门：耗尽就排队，等到恢复时间 + 缓冲 + 抖动
        if blocked and now < blocked:
            base = blocked + grace
            cur = float(task.get("next_action_at") or 0)
            # 已经在等、且等待点仍落在「恢复时间 + 缓冲(+抖动)」区间内就沿用它。
            # 否则每个 tick 都会重新抖动 → 队列时间乱跳、事件日志被同一条消息刷屏。
            if task["state"] == WAITING and base - 1 <= cur <= base + jitter + 5:
                return False
            nxt = int(base + random.uniform(0, jitter))
            self.store.update_task(task["id"], state=WAITING, next_action_at=nxt, note=quota_wait_note)
            self._log("info", "quota",
                      "额度不足，已排队至 "
                      + time.strftime("%m-%d %H:%M:%S", time.localtime(nxt)),
                      task["id"], tid)
            return False

        # Only the estimated quota-reset timer can be bypassed by a fresh online
        # confirmation below. Keep the retry cooldowns and daily budget intact.
        quota_wait = task["state"] == WAITING and task.get("note") == quota_wait_note
        if not quota_wait and now < float(task.get("next_action_at") or 0):
            return False

        # 7) 指纹缺失 → 拒绝发送（防错发）
        src = (task.get("last_turn_id") or "").strip()
        if not src:
            self.store.update_task(task["id"], state=FAILED,
                                   last_error="缺少中断 turn 指纹，拒绝发送")
            self._log("error", "guard", "任务缺少 turn 指纹，已拒绝发送", task["id"], tid)
            return False

        # 8) 线程必须真实存在
        exists = detect.thread_exists(tid)
        if exists is False:
            self.store.update_task(task["id"], state=FAILED,
                                   last_error="会话已不在本地目录，可能已被删除")
            self._log("error", "guard", "会话不存在，已拒绝发送", task["id"], tid)
            return False

        snap = self.last_quota
        if not latest or latest["reason"] != detect.QUOTA_ERR_CODE or latest["status"] != "failed":
            self.store.update_task(task["id"], state=WAITING, note="等待确认最新 turn 的额度中断记录")
            return False
        confirmed = (snap.get("source") in ("official", "app_server") and not snap.get("stale")
                     and (snap.get("primary") or snap.get("secondary") or snap.get("ordinary_usage_allowed") is True)
                     and (not snap.get("account_id") or snap["account_id"] == account))
        if not confirmed:
            if not quota_wait:
                self.store.update_task(task["id"], state=WAITING, note="等待当前账号的在线额度确认")
            return False

        # 8.5) 执行器可用性：没有任何可用通道时只观察，不消耗轮次、不写占位
        try:
            avail = (self.chain.status() or {}).get("executors") or {}
        except Exception:  # noqa: BLE001
            avail = {}
        if avail and not any(bool(v) for v in avail.values()):
            if task["state"] != WAITING or int(task.get("next_action_at") or 0) < now + 240:
                self.store.update_task(
                    task["id"], state=WAITING, next_action_at=int(now + 300),
                    note="无可用执行器（未检测到 Codex 桌面端或 CLI），仅观察额度")
                self._log("warn", "executor",
                          "未检测到可用的 Codex 执行通道，暂停发送", task["id"], tid)
            return False

        # 9) 幂等占位
        prev = self.store.claim_result(tid, src)
        if prev in ("ok", "done"):
            self._mark_done(task, "该中断点已有续跑记录")
            return False
        if prev == "uncertain":
            self.store.update_task(task["id"], state=FAILED, note="送达情况未知，需人工核对")
            return False
        if prev == "inflight":
            self.store.update_task(task["id"], state=RUNNING, next_action_at=int(now + verify))
            return False

        try:
            names = self.chain.order()
        except Exception:  # noqa: BLE001
            names = ["auto"]
        executor_name = names[0] if names else "auto"
        if quota.auth_account().get("account_id") != account:
            return False
        if not self.store.claim_resume(tid, src, task["id"], executor_name):
            return False

        # 10) 发送
        round_no = int(task.get("attempts") or 0) + 1
        self.store.update_task(task["id"], state=RESUMING, attempts=round_no,
                               note="正在续跑", last_error="")
        snap = self.last_quota or {}
        att_id = self.store.start_attempt(
            task["id"], round_no, executor_name,
            (snap.get("primary") or {}).get("used_percent"),
            (snap.get("secondary") or {}).get("used_percent"))
        prompt = task.get("prompt") or config.get("resume_prompt") or "Continue."
        result = self.chain.resume(tid, prompt, cwd=task.get("cwd") or "")

        if result.ok and result.detail.get("queued"):
            self.store.record_queued(task, att_id, result, int(now + verify))
            self._log("info", "resume", result.message, task["id"], tid)
            return True

        if result.detail.get("uncertain"):
            self.store.finish_attempt(att_id, "unknown", "", result.message, result.executor)
            self.store.update_task(task["id"], state=RUNNING, next_action_at=int(now + verify),
                                   note="送达情况未知，正在核对原会话")
            return True

        if result.ok:
            self.store.finish_attempt(att_id, "ok", result.turn_id or "", result.message, result.executor)
            self.store.update_task(task["id"], state=RUNNING,
                                   resumed_turn_id=result.turn_id or "",
                                   next_action_at=int(now + verify), last_error="",
                                   note=f"已通过 {result.executor} 续跑")
            self._log("info", "resume",
                      f"已续跑（{result.executor}）：{result.message or 'ok'}",
                      task["id"], tid)
            return True

        if (result.detail or {}).get("needs_wait"):
            self.store.finish_claim(tid, src, "retry")
            self.store.finish_attempt(att_id, "needs_wait", "", result.message)
            base = blocked or (now + 300)
            nxt = int(base + grace + random.uniform(0, jitter))
            self.store.update_task(task["id"], state=WAITING, attempts=round_no - 1, next_action_at=nxt,
                                   last_error=result.message[:300],
                                   note="发送时仍报额度不足，继续等待")
            self._log("warn", "resume",
                      f"续跑被额度拦下：{result.message[:160]}", task["id"], tid)
            return False

        # 10.4) 多代理子会话：协议不允许，重试一万次也不会成功
        if (result.detail or {}).get("unsupported"):
            self.store.finish_claim(tid, src, "failed")
            self.store.finish_attempt(att_id, "unsupported", "", result.message)
            self.store.update_task(task["id"], state=FAILED, note=result.message,
                                   last_error=result.message[:300])
            self._log("warn", "resume", f"跳过：{result.message}", task["id"], tid)
            return False

        # 10.5) 会话被 ChatGPT 桌面端占着：等它松手，别把退避拉长
        if (result.detail or {}).get("busy"):
            self.store.finish_claim(tid, src, "retry")
            self.store.finish_attempt(att_id, "busy", "", result.message)
            self.store.update_task(task["id"], state=PENDING, attempts=round_no - 1, next_action_at=int(now + 90),
                                   last_error=result.message[:300],
                                   note="会话正被 ChatGPT 占用，90s 后再试")
            self._log("info", "resume",
                      f"会话正被 ChatGPT 占用，稍后重试：{result.message[:120]}",
                      task["id"], tid)
            return False

        # 11) 失败退避
        self.store.finish_claim(tid, src, "retry")
        self.store.finish_attempt(att_id, "error", "", result.message)
        base = float(config.get("backoff_base_s") or 120)
        cap = float(config.get("backoff_cap_s") or 1800)
        delay = min(cap, base * (2 ** max(0, round_no - 1)))
        self.store.update_task(task["id"], state=PENDING, next_action_at=int(now + delay),
                               last_error=result.message[:300],
                               note=f"发送失败，{int(delay)}s 后重试")
        self._log("warn", "resume",
                  f"续跑失败（{result.executor}）：{result.message[:160]}，{int(delay)}s 后重试",
                  task["id"], tid)
        return False

    # ------------------------------------------------------------------ 结果确认
    def _verify(self, task: Dict[str, Any], now: float) -> None:
        if now < float(task.get("next_action_at") or 0):
            return
        att = self.store.last_attempt(task["id"]) or {}
        started = float(att.get("started_at") or 0) or self.store.claim_created_at(task["thread_id"], task.get("last_turn_id") or "") or now
        executor = (att.get("executor") or "")
        latest = detect.latest_turn(task["thread_id"])

        if (latest and latest.get("turn_id") != (task.get("last_turn_id") or "")
                and float(latest.get("ts") or 0) >= started - 10):
            self._on_new_turn(task, latest, now)
            return

        if task["state"] == QUEUED:
            # Codex owns the durable message. A closed or offline client may open it later.
            self.store.update_task(task["id"], next_action_at=int(now + self._verify_window()))
            return

        # dry-run 或没有本地状态库可读：按成功收敛，避免无限 running
        if executor == "dry_run":
            self._mark_done(task, "已发送（dry-run/无本地状态库，按成功收敛）")
            return

        if now > started + self._verify_window() + 60:
            self.store.finish_claim(task["thread_id"], task.get("last_turn_id") or "",
                                    "uncertain")
            self.store.update_task(task["id"], state=FAILED,
                                   last_error="发送后未观察到新 turn，结果未知")
            self._log("warn", "verify",
                      "发送后没有观察到新 turn，已标记 failed 供人工确认",
                      task["id"], task["thread_id"])
        else:
            self.store.update_task(task["id"], next_action_at=int(now + 15))

    def _on_new_turn(self, task: Dict[str, Any], latest: Dict[str, Any], now: float) -> None:
        """出现新 turn：按它的结果决定收敛方向（支持多轮耗尽）。"""
        reason = latest.get("reason") or ""
        status = latest.get("status") or ""
        verify = self._verify_window()
        src = task.get("last_turn_id") or ""
        if reason == detect.QUOTA_ERR_CODE:
            blocked = quota.QuotaClient.blocked_until(self.last_quota or {}) or (now + 300)
            nxt = int(max(blocked, now + 120) + float(config.get("resume_grace_s") or 25))
            self.store.finish_claim(task["thread_id"], src, "ok")
            self.store.update_task(task["id"], state=WAITING, last_turn_id=latest["turn_id"],
                                   resumed_turn_id="", next_action_at=nxt,
                                   note="新 turn 再次额度耗尽，进入下一轮等待")
            self._log("info", "resume", "续跑后再次额度耗尽，进入下一轮等待",
                      task["id"], task["thread_id"])
            return
        if status == "completed":
            last = self.store.last_attempt(task["id"]) or {}
            delivered = last.get("outcome") in ("ok", "queued")
            self._mark_done(task, "续跑后的 turn 已完成" if delivered else "最新 turn 已完成，无需续跑")
            return
        if status == "inProgress":
            self.store.update_task(task["id"], state=RUNNING,
                                   resumed_turn_id=latest["turn_id"],
                                   note="原会话已有新一轮，正在观察", last_error="",
                                   next_action_at=int(now + verify))
            return
        if status == "interrupted":
            # Delivery is confirmed, but Codex stopped the turn. Never resend it.
            note = "原会话已中止，自动续跑已暂停"
            self.store.finish_claim(task["thread_id"], src, "ok")
            self.store.update_task(task["id"], state=PAUSED, resumed_turn_id=latest["turn_id"],
                                   next_action_at=0, last_error="", note=note)
            self._log("info", "verify", note, task["id"], task["thread_id"])
            return
        if status == "failed":
            self.store.finish_claim(task["thread_id"], src, "ok")
            self.store.update_task(task["id"], state=FAILED,
                                   last_turn_id=latest["turn_id"],
                                   last_error=f"续跑后 turn 失败：{reason or '未知原因'}")
            self._log("warn", "verify", f"续跑后 turn 失败（{reason or '未知'}）",
                      task["id"], task["thread_id"])
            return
        self.store.update_task(task["id"], state=RUNNING, resumed_turn_id=latest["turn_id"],
                               next_action_at=int(now + 20))

    def _mark_done(self, task: Dict[str, Any], note: str) -> None:
        self.store.update_task(task["id"], state=DONE, note=note, next_action_at=0, last_error="")
        self.store.finish_claim(task["thread_id"], task.get("last_turn_id") or "", "ok")
        self._log("info", "done", note, task["id"], task["thread_id"])

    # ------------------------------------------------------------------ 外部动作
    def nudge(self, task_id: int) -> None:
        """人工点「立即重试」：清状态、清占位、允许再发。"""
        t = self.store.task(task_id)
        if not t or t["state"] in (RUNNING, RESUMING, QUEUED) or self.store.claim_result(
                t["thread_id"], t.get("last_turn_id") or "") == "queued":
            return
        self.store.finish_claim(t["thread_id"], t.get("last_turn_id") or "", "retry")
        patch: Dict[str, Any] = {"state": PENDING, "next_action_at": 0, "last_error": "",
                                 "note": "人工触发重试"}
        if int(t.get("attempts") or 0) >= int(t.get("max_rounds") or 0):
            patch["max_rounds"] = int(t["attempts"]) + 2
        self.store.update_task(task_id, **patch)
        self._log("info", "manual", "人工触发立即重试", task_id, t["thread_id"])


def _next_day_start(now: Optional[float] = None) -> float:
    t = time.localtime(now or time.time())
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)) + 86400

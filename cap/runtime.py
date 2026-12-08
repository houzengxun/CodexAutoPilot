"""运行时：把调度器放进一个可启停的循环里，供守护进程和网页端共用。"""
from __future__ import annotations

from .locking import try_lock
import threading
import re
import time
from typing import Any, Dict, Optional

from . import codex_adapter, config, quota
from .scheduler import Scheduler
from .store import Store


class Runtime:
    def __init__(self, store: Store, dry_run: bool = False, *, warm: bool = True) -> None:
        self.store = store
        self.started_at = time.time()
        self._force_dry = dry_run
        self._previewed = set()
        self.running = False
        self.chain = codex_adapter.ExecutorChain()
        self._last_probe = time.monotonic()
        # 额度首选读官方 app-server（account/rateLimits/read）：毫秒级、带
        # ordinaryUsageAllowed 这个后端权威开关，比 HTTP 与 rollout 都可靠。
        quota_client = quota.QuotaClient(store, rate_limits_reader=self._read_rate_limits)
        self.scheduler = Scheduler(store, quota_client, self.chain)
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._refreshing = threading.Event()
        # 后台预热额度：HTTP 抓取可能要 10s，绝不阻塞 HTTP 接口/界面首屏
        if warm:
            self._refresh_quota_bg(force=True)
        self.last_tick_at = 0.0
        self.tick_count = 0

    # ------------------------------------------------------------------
    def _read_rate_limits(self):
        """给 QuotaClient 用的读取器；没有可用 CLI 时返回 None 让它走 HTTP。"""
        ex = self.chain.app_server
        if ex is None or not ex.available():
            return None
        # 一次性读取：读完立即退出，避免常驻进程长期占用会话锁
        reader = codex_adapter.AppServerExecutor(ex.bin)
        return reader.read_rate_limits_once()

    def _reap_idle_executors(self) -> None:
        """app-server 只在真正要发续跑时才需要活着；闲置就收掉，别占会话锁。"""
        ex = self.chain.app_server
        if ex is None or not ex.is_running():
            return
        now = time.time()
        # 10 分钟还没再被用到就收掉（正常续跑是 CLI 一次性进程，这里只兜底）
        if now - getattr(ex, "_started_at", now) > 600:
            ex.stop()
            self.store.event("已回收闲置的 app-server（释放会话锁）",
                             kind="executor", level="info")

    def _warn_no_executor(self, snap: Optional[Dict[str, Any]] = None) -> None:
        """额度已经可用、却没有任何执行器时，每小时提醒一次（不刷屏）。"""
        ex = self.chain.status().get("executors") or {}
        usable = any(bool(v) for k, v in ex.items() if k != "dry_run")
        if usable or (snap and snap.get("exhausted")):
            return
        last = float(self.store.meta_get("no_executor_warned_at") or 0)
        if time.time() - last < 3600:
            return
        self.store.meta_set("no_executor_warned_at", int(time.time()))
        self.store.event(
            "额度已可用，但没找到可用的 Codex 执行通道（ChatGPT 桌面端内置 CLI / codex 命令）；"
            "装上或修好后会自动接管（无需改配置）",
            kind="executor", level="warn")

    @property
    def enabled(self) -> bool:
        return config.get("enabled") is True

    @property
    def dry_run(self) -> bool:
        return self._force_dry or config.get("dry_run") is True

    def dispatch_tick(self):
        if self.dry_run:
            shadow = self.store.snapshot()
            try:
                for task in shadow.tasks():
                    key = (task["thread_id"], task["last_turn_id"])
                    if key in self._previewed:
                        shadow.update_task(task["id"], state="paused")
                preview = Scheduler(shadow, self.scheduler.quota, codex_adapter.DryRunExecutor())
                self.scheduler.last_quota = preview.tick()
                for task in shadow.tasks(["running"]):
                    attempt = shadow.last_attempt(task["id"])
                    if attempt and attempt["executor"] == "dry_run":
                        self._previewed.add((task["thread_id"], task["last_turn_id"]))
            finally:
                shadow.close()
            return
        self._previewed.clear()
        with (config.SUPPORT_DIR / "scheduler.lock").open("a") as lock:
            if not try_lock(lock):
                return
            self.scheduler.tick()

    def loop(self) -> None:
        self.running = True
        interval = float(config.get("tick_interval_s") or 2)
        self.store.event("调度循环启动", kind="daemon", level="info")
        while not self._stop.is_set():
            self.one_tick()
            self._stop.wait(interval)
        self.running = False
        self.chain.stop()

    def one_tick(self) -> None:
        with self._lock:
            if time.monotonic() - self._last_probe >= 60:
                self._last_probe = time.monotonic()
                if not self.chain.cli or not self.chain.cli.available():
                    # Installer upgrades can move the CLI while a turn is in progress.
                    if not self.chain.app_server or not self.chain.app_server.is_running():
                        self.chain.refresh()
            if not self.enabled:
                self._refresh_quota_bg()
                return
            try:
                self.dispatch_tick()
                self._warn_no_executor(self.scheduler.last_quota)
                self.tick_count += 1
                self.last_tick_at = time.time()
                self.store.meta_set("heartbeat", str(int(self.last_tick_at)))
            except Exception as e:  # noqa: BLE001 —— 调度异常绝不能杀死守护进程
                self.store.event(f"调度异常: {type(e).__name__}: {e}",
                                 kind="scheduler", level="error")
            finally:
                self._reap_idle_executors()

    def stop(self) -> None:
        self._stop.set()
        try:
            self.chain.stop()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    def health(self) -> Dict[str, Any]:
        acc = quota.auth_account()
        snap = self.scheduler.last_quota or {}
        return {
            "ok": True,
            "app": config.APP_NAME,
            "version": config.APP_VERSION,
            "pid": __import__("os").getpid(),
            "started_at": int(self.started_at),
            "uptime_s": int(time.time() - self.started_at),
            "running": self.running,
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "tick_count": self.tick_count,
            "last_tick_ago_s": round(time.time() - self.last_tick_at, 1) if self.last_tick_at else None,
            "codex_home": str(config.CODEX_HOME),
            "support_dir": str(config.SUPPORT_DIR),
            "account": acc,
            "account_id": acc.get("account_id", ""),
            "email": acc.get("email", ""),
            "plan": snap.get("plan_type") or "",
            "hard_rules": dict(config.HARD_RULES),
            "executors": (self.chain_status() or {}).get("executors", {}),
            "codex_bin": (self.chain_status() or {}).get("codex_bin", ""),
            "executor_order": (self.chain_status() or {}).get("order", []),
            "config": {k: config.get(k) for k in (
                "auto_import", "resume_grace_s", "max_concurrent", "max_rounds_default",
                "daily_resume_limit", "ui_automation", "prevent_sleep", "dry_run",
                "quota_poll_s", "host", "port")},
        }

    def chain_status(self) -> Any:
        try:
            return self.chain.status()
        except Exception as e:  # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}

    def _refresh_quota_bg(self, force: bool = False) -> None:
        """后台刷新额度；同一时刻只跑一个，失败静默（下一轮再试）。"""
        if self._refreshing.is_set():
            return
        self._refreshing.set()

        def run() -> None:
            try:
                self.scheduler.last_quota = self.scheduler.quota.fetch(force=force)
            except Exception as e:  # noqa: BLE001
                self.store.event(f"额度刷新失败: {type(e).__name__}: {e}",
                                 kind="quota", level="warn")
            finally:
                self._refreshing.clear()

        threading.Thread(target=run, name="cap-quota", daemon=True).start()

    def quota_view(self, force: bool = False) -> Dict[str, Any]:
        """永远不阻塞：返回最近一次快照；force 只是把刷新丢到后台。"""
        if force or self.scheduler.last_quota is None:
            self._refresh_quota_bg(force=True)
        snap = dict(self.scheduler.last_quota or {})
        now = int(time.time())
        if not snap:
            snap = {"fetched_at": now, "source": "warming", "stale": True,
                    "primary": None, "secondary": None, "exhausted": False,
                    "blocking_window": "", "plan_type": "", "credits": {}}
        out = dict(snap)
        for w in ("primary", "secondary"):
            win = out.get(w) or None
            if win:
                win = dict(win)
                win["reset_in_s"] = max(0, int(win.get("reset_at") or 0) - now)
                win["label"] = "5h" if int(win.get("window_seconds") or 0) < 86400 else "weekly"
                out[w] = win
        out["fetched_ago_s"] = max(0, now - int(out.get("fetched_at") or now))
        out["blocked_until"] = quota.QuotaClient.blocked_until(snap)
        out["resume_at"] = out["blocked_until"]
        out["account"] = quota.auth_account()
        return out

    def task_view(self, row: Dict[str, Any]) -> Dict[str, Any]:
        t = dict(row)
        now = int(time.time())
        # 队列里的标题可能是很早以前导入的（甚至是附件清单那种垃圾串），
        # 每次渲染时用 Codex 自己的标题兜一下，保持和 App 里看到的一致。
        from . import detect as _detect
        tid = str(t.get("thread_id") or "")
        live = _detect.thread_titles().get(tid)
        if live:
            t["title"] = live
        elif not t.get("title") or str(t.get("title")).startswith(tid[:8]) \
                or str(t.get("title")) == tid or re.match(r"^[0-9a-f]{8}-", str(t.get("title") or "")):
            # 没有可用标题就别硬塞一串 uuid，前端会显示「会话 xxxxxxxx」
            t["title"] = ""
        t["wait_s"] = max(0, int(t.get("next_action_at") or 0) - now)
        t["updated_ago_s"] = max(0, now - int(t.get("updated_at") or now))
        att = self.store.last_attempt(int(t["id"])) or {}
        t["last_executor"] = att.get("executor") or ""
        t["last_outcome"] = att.get("outcome") or ""
        return t

    def tasks_view(self, states: Optional[list] = None) -> list:
        return [self.task_view(t) for t in self.store.tasks(states)]

    def stop_all(self) -> None:
        self.stop()

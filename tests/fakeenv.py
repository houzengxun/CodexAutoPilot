"""测试用最小 Codex 状态库与可控额度夹具。

只写临时目录，绝不碰真实的 ~/.codex。
"""
from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import time
from typing import Any, Dict, Optional

QUOTA_ERR = json.dumps({
    "message": ("You\u2019ve hit your usage limit. Upgrade to Pro "
                "(https://chatgpt.com/explore/pro), visit "
                "https://chatgpt.com/settings/usage to purchase more credits "
                "or try again at 7:22 PM."),
    "codexErrorInfo": "usageLimitExceeded",
}, ensure_ascii=False)


def make_codex_home(root: pathlib.Path) -> pathlib.Path:
    root.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(root / "thread_history_1.sqlite")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS thread_turns (
          thread_id TEXT, turn_id TEXT, status TEXT, error_json TEXT,
          started_at INTEGER, completed_at INTEGER
        );
    """)
    conn.commit()
    conn.close()

    st = sqlite3.connect(root / "state_5.sqlite")
    st.executescript("""
        CREATE TABLE IF NOT EXISTS threads (
          id TEXT PRIMARY KEY, title TEXT, cwd TEXT, rollout_path TEXT,
          model TEXT, created_at INTEGER, updated_at INTEGER, archived INTEGER DEFAULT 0
        );
    """)
    st.commit()
    st.close()
    (root / "sessions").mkdir(exist_ok=True)
    return root


def add_thread(root: pathlib.Path, thread_id: str, title: str = "", cwd: str = "/tmp") -> None:
    st = sqlite3.connect(root / "state_5.sqlite")
    st.execute("INSERT OR REPLACE INTO threads(id,title,cwd,created_at,updated_at) "
               "VALUES(?,?,?,?,?)", (thread_id, title, cwd, int(time.time()), int(time.time())))
    st.commit()
    st.close()


def add_turn(root: pathlib.Path, thread_id: str, turn_id: str, status: str,
             error: Optional[str] = None, ts: Optional[int] = None) -> None:
    ts = int(ts if ts is not None else time.time())
    conn = sqlite3.connect(root / "thread_history_1.sqlite")
    conn.execute("INSERT INTO thread_turns(thread_id,turn_id,status,error_json,"
                 "started_at,completed_at) VALUES(?,?,?,?,?,?)",
                 (thread_id, turn_id, status, error, ts - 1, ts))
    conn.commit()
    conn.close()


def set_quota(path: pathlib.Path, primary_used: float = 10.0,
              secondary_used: float = 5.0, primary_reset_in: int = 3600,
              secondary_reset_in: int = 86400 * 3, limit_reached: bool = False) -> None:
    payload = {
        "plan_type": "plus",
        "email": "fixture@example.com",
        "rate_limit": {
            "allowed": not limit_reached,
            "limit_reached": limit_reached,
            "primary_window": {"used_percent": primary_used,
                               "limit_window_seconds": 18000,
                               "reset_in_s": primary_reset_in},
            "secondary_window": {"used_percent": secondary_used,
                                 "limit_window_seconds": 604800,
                                 "reset_in_s": secondary_reset_in},
        },
        "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), "utf-8")


class FakeChain:
    """替代真实的 app-server/IPC/CLI：记录发送，由测试决定响应。"""

    def __init__(self, ok: bool = True, executor: str = "fake_ok",
                 needs_wait: bool = False, fail: str = "") -> None:
        self.calls: list[Dict[str, Any]] = []
        self.ok = ok
        self.executor = executor
        self.needs_wait = needs_wait
        self.fail = fail

    def order(self):
        return [self.executor]

    def resume(self, thread_id: str, prompt: str, cwd: str = ""):
        from cap.codex_adapter import Result
        self.calls.append({"thread_id": thread_id, "prompt": prompt, "cwd": cwd})
        if self.needs_wait:
            return Result(False, self.executor, message="usage limit still active",
                          detail={"needs_wait": True})
        if not self.ok:
            return Result(False, self.executor, message=self.fail or "boom")
        return Result(True, self.executor, turn_id=f"resumed-{len(self.calls)}",
                      message="sent")


def isolate(tmp: pathlib.Path) -> Dict[str, pathlib.Path]:
    """把 cap.* 的路径全部指向临时目录。"""
    from cap import config
    codex_home = make_codex_home(tmp / "codex")
    support = tmp / "support"
    support.mkdir(parents=True, exist_ok=True)
    fixture = tmp / "quota.json"
    os.environ["CODEX_HOME"] = str(codex_home)
    os.environ["CODEXAUTOPILOT_QUOTA_FIXTURE"] = str(fixture)
    config.CODEX_HOME = codex_home
    config.SUPPORT_DIR = support
    config.DB_PATH = support / "state.db"
    config.LOG_PATH = support / "daemon.log"
    config.PID_PATH = support / "daemon.pid"
    config.invalidate()
    return {"codex": codex_home, "support": support, "fixture": fixture}

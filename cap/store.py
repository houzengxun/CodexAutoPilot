"""SQLite 存储层：任务、尝试记录、额度采样、事件流、续跑占用声明。

幂等性的核心是 `resume_claims` 表：
  UNIQUE(thread_id, source_turn_id)
一次「对某个失败 turn 发起续跑」只能成功插入一次，从数据库层面阻断重复执行。
"""
from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional

from . import config

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  thread_id TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL DEFAULT '',
  cwd TEXT NOT NULL DEFAULT '',
  priority INTEGER NOT NULL DEFAULT 5,
  state TEXT NOT NULL DEFAULT 'pending',
  attempts INTEGER NOT NULL DEFAULT 0,
  max_rounds INTEGER NOT NULL DEFAULT 12,
  last_turn_id TEXT,             -- 最近一次被认定为「额度中断」的 turn
  resumed_turn_id TEXT,          -- 我们发起续跑后观察到的新 turn（用于判重）
  next_action_at INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  account_id TEXT NOT NULL DEFAULT '',
  lease_owner TEXT NOT NULL DEFAULT '',
  lease_until INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state, priority DESC, next_action_at ASC);

CREATE TABLE IF NOT EXISTS attempts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id INTEGER NOT NULL,
  round INTEGER NOT NULL,
  started_at INTEGER NOT NULL,
  ended_at INTEGER,
  outcome TEXT NOT NULL DEFAULT '',
  executor TEXT NOT NULL DEFAULT '',
  turn_id TEXT NOT NULL DEFAULT '',
  quota_primary_used REAL,
  quota_secondary_used REAL,
  message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts(task_id, id DESC);

-- 续跑占用声明：同一 (thread, 失败 turn) 只允许一次
CREATE TABLE IF NOT EXISTS resume_claims (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  thread_id TEXT NOT NULL,
  source_turn_id TEXT NOT NULL,
  task_id INTEGER NOT NULL,
  claimed_at INTEGER NOT NULL,
  executor TEXT NOT NULL DEFAULT '',
  result TEXT NOT NULL DEFAULT 'inflight',
  UNIQUE(thread_id, source_turn_id)
);

CREATE TABLE IF NOT EXISTS quota_samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  primary_used REAL,
  secondary_used REAL,
  primary_reset_at INTEGER,
  secondary_reset_at INTEGER,
  exhausted INTEGER NOT NULL DEFAULT 0,
  blocking TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT '',
  raw TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_quota_ts ON quota_samples(ts DESC);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  level TEXT NOT NULL DEFAULT 'info',
  kind TEXT NOT NULL DEFAULT '',
  task_id INTEGER,
  thread_id TEXT NOT NULL DEFAULT '',
  message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(id DESC);

CREATE TABLE IF NOT EXISTS import_seen (
  thread_id TEXT NOT NULL,
  turn_id TEXT NOT NULL,
  imported_at INTEGER NOT NULL,
  PRIMARY KEY (thread_id, turn_id)
);
"""


class Store:
    """线程安全的轻量封装。写操作串行化，读操作各自连接。"""

    def __init__(self, path: Optional[str] = None) -> None:
        config.ensure_dirs()
        self.path = str(path or config.DB_PATH)
        self._lock = threading.RLock()
        self._conn = self._open()
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=8000")
        return conn

    # ── 基础 ────────────────────────────────────────────────
    def q(self, sql: str, args: Iterable[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def exec(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, tuple(args))
            self._conn.commit()
            return cur.rowcount if cur.rowcount is not None else 0

    def snapshot(self) -> Store:
        copy = Store(":memory:")
        with self._lock:
            self._conn.backup(copy._conn)
        return copy

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── meta ────────────────────────────────────────────────
    def meta_get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def meta_set(self, key: str, value: str) -> None:
        self.exec(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # ── 事件 ────────────────────────────────────────────────
    def event(
        self,
        message: str,
        kind: str = "",
        level: str = "info",
        task_id: Optional[int] = None,
        thread_id: str = "",
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events(ts,level,kind,task_id,thread_id,message) VALUES(?,?,?,?,?,?)",
                (int(time.time()), level, kind, task_id, thread_id or "", message),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def events_since(self, after: int = 0, limit: int = 200) -> List[Dict[str, Any]]:
        rows = self.q(
            "SELECT * FROM events WHERE id>? ORDER BY id ASC LIMIT ?", (after, limit)
        )
        return [dict(r) for r in rows]

    def events_tail(self, limit: int = 200) -> List[Dict[str, Any]]:
        rows = self.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in reversed(rows)]

    # ── 任务 ────────────────────────────────────────────────
    TASK_FIELDS = (
        "thread_id", "title", "cwd", "priority", "state", "attempts", "max_rounds",
        "last_turn_id", "resumed_turn_id", "next_action_at", "last_error", "note",
        "account_id",
    )

    def upsert_task(self, thread_id: str, **kw: Any) -> Dict[str, Any]:
        now = int(time.time())
        row = self.one("SELECT * FROM tasks WHERE thread_id=?", (thread_id,))
        if row is None:
            fields = {k: kw[k] for k in kw if k in self.TASK_FIELDS}
            fields["thread_id"] = thread_id
            fields.setdefault("priority", 5)
            fields.setdefault("state", "pending")
            fields.setdefault("max_rounds", config.DEFAULTS["max_rounds_default"])
            fields.setdefault("next_action_at", 0)
            cols = list(fields.keys())
            self.exec(
                f"INSERT INTO tasks({','.join(cols)},created_at,updated_at) "
                f"VALUES({','.join('?' * len(cols))},?,?)",
                [fields[c] for c in cols] + [now, now],
            )
        else:
            upd = {k: v for k, v in kw.items() if k in self.TASK_FIELDS}
            if upd:
                sets = ",".join(f"{k}=?" for k in upd)
                self.exec(
                    f"UPDATE tasks SET {sets},updated_at=? WHERE thread_id=?",
                    list(upd.values()) + [now, thread_id],
                )
        return dict(self.one("SELECT * FROM tasks WHERE thread_id=?", (thread_id,)))

    def enroll_interruption(self, candidate, account, priority, max_rounds):
        """Enroll once, or re-arm a previously auto-completed task for a newer failure."""
        if not account or not candidate.get("turn_id"):
            return False
        now = int(time.time())
        return self.exec(
            "INSERT INTO tasks(thread_id,title,cwd,priority,max_rounds,last_turn_id,state,"
            "next_action_at,note,account_id,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,'pending',0,'检测到额度中断',?,?,?) "
            "ON CONFLICT(thread_id) DO UPDATE SET state='pending', last_turn_id=excluded.last_turn_id,"
            "next_action_at=0, resumed_turn_id='', last_error='', note='检测到新的额度中断',"
            "updated_at=excluded.updated_at WHERE tasks.state='done' AND tasks.account_id=excluded.account_id "
            "AND tasks.note IN ('最新 turn 已完成，无需续跑','续跑后的 turn 已完成') "
            "AND tasks.last_turn_id<>excluded.last_turn_id AND tasks.updated_at<=?",
            (candidate["thread_id"], candidate.get("title", ""), candidate.get("cwd", ""),
             priority, max_rounds, candidate["turn_id"], account, now, now, candidate["failed_at"]),
        ) == 1

    def update_task(self, task_id: int, **kw: Any) -> None:
        upd = {k: v for k, v in kw.items() if k in self.TASK_FIELDS}
        if not upd:
            return
        sets = ",".join(f"{k}=?" for k in upd)
        self.exec(f"UPDATE tasks SET {sets},updated_at=? WHERE id=?",
                  list(upd.values()) + [int(time.time()), task_id])

    def delete_task(self, task_id: int) -> bool:
        # 已发送或送达未知的中断点必须跨删除/重新导入保留。
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM attempts WHERE task_id=?", (task_id,))
            return self._conn.execute("DELETE FROM tasks WHERE id=?", (task_id,)).rowcount == 1

    def task(self, task_id: int) -> Optional[Dict[str, Any]]:
        row = self.one("SELECT * FROM tasks WHERE id=?", (task_id,))
        return dict(row) if row else None

    def task_by_thread(self, thread_id: str) -> Optional[Dict[str, Any]]:
        row = self.one("SELECT * FROM tasks WHERE thread_id=?", (thread_id,))
        return dict(row) if row else None

    def tasks(self, states: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
        if states:
            st = list(states)
            rows = self.q(
                f"SELECT * FROM tasks WHERE state IN ({','.join('?' * len(st))}) "
                "ORDER BY priority DESC, next_action_at ASC, id ASC",
                st,
            )
        else:
            rows = self.q(
                "SELECT * FROM tasks ORDER BY "
                "CASE state WHEN 'running' THEN 0 WHEN 'resuming' THEN 1 "
                "WHEN 'waiting_quota' THEN 2 WHEN 'pending' THEN 3 ELSE 4 END, "
                "priority DESC, id ASC"
            )
        return [dict(r) for r in rows]

    # ── 续跑占用（幂等） ────────────────────────────────────
    def claim_resume(self, thread_id: str, source_turn_id: str, task_id: int,
                     executor: str) -> bool:
        """原子占用。返回 True 表示本次拿到执行权。"""
        return self.exec(
            "INSERT INTO resume_claims(thread_id,source_turn_id,task_id,claimed_at,executor) "
            "VALUES(?,?,?,?,?) ON CONFLICT(thread_id,source_turn_id) DO UPDATE SET "
            "task_id=excluded.task_id, claimed_at=excluded.claimed_at, executor=excluded.executor, "
            "result='inflight' WHERE resume_claims.result='retry'",
            (thread_id, source_turn_id, task_id, int(time.time()), executor),
        ) == 1

    def finish_claim(self, thread_id: str, source_turn_id: str, result: str) -> None:
        self.exec(
            "UPDATE resume_claims SET result=? WHERE thread_id=? AND source_turn_id=?",
            (result, thread_id, source_turn_id or ""),
        )

    def last_attempt(self, task_id: int) -> Optional[Dict[str, Any]]:
        row = self.one("SELECT * FROM attempts WHERE task_id=? ORDER BY id DESC LIMIT 1",
                       (task_id,))
        return dict(row) if row else None

    def inflight_claims(self, older_than: float) -> List[Dict[str, Any]]:
        rows = self.q("SELECT * FROM resume_claims WHERE result='inflight' AND claimed_at<?",
                      (int(older_than),))
        return [dict(r) for r in rows]

    def claim_created_at(self, thread_id: str, source_turn_id: str) -> Optional[int]:
        row = self.one("SELECT claimed_at FROM resume_claims WHERE thread_id=? AND source_turn_id=?",
                       (thread_id, source_turn_id or ""))
        return int(row["claimed_at"]) if row else None

    def claim_result(self, thread_id: str, source_turn_id: str) -> Optional[str]:
        row = self.one(
            "SELECT result FROM resume_claims WHERE thread_id=? AND source_turn_id=?",
            (thread_id, source_turn_id or ""),
        )
        return row["result"] if row else None

    # ── 尝试 ────────────────────────────────────────────────
    def start_attempt(self, task_id: int, round_no: int, executor: str,
                      primary_used: Optional[float], secondary_used: Optional[float]) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO attempts(task_id,round,started_at,executor,quota_primary_used,"
                "quota_secondary_used) VALUES(?,?,?,?,?,?)",
                (task_id, round_no, int(time.time()), executor, primary_used, secondary_used),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def finish_attempt(self, attempt_id: int, outcome: str, turn_id: str = "",
                       message: str = "", executor: Optional[str] = None) -> None:
        self.exec(
            "UPDATE attempts SET ended_at=?,outcome=?,turn_id=?,message=?,"
            "executor=COALESCE(?,executor) WHERE id=?",
            (int(time.time()), outcome, turn_id, message[:2000], executor, attempt_id),
        )

    def record_queued(self, task, attempt_id, result, check_at: int) -> None:
        """Commit the acknowledged Codex queue receipt before polling for a new turn."""
        now = int(time.time())
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE attempts SET ended_at=?,outcome='queued',executor=?,message=? WHERE id=?",
                (now, result.executor, result.message[:2000], attempt_id))
            self._conn.execute(
                "UPDATE resume_claims SET result='queued',executor=? WHERE thread_id=? AND source_turn_id=?",
                (result.executor, task["thread_id"], task["last_turn_id"]))
            self._conn.execute(
                "UPDATE tasks SET state='queued',note=?,last_error='',resumed_turn_id='',"
                "next_action_at=?,updated_at=? WHERE id=?",
                (result.message, check_at, now, task["id"]))

    def attempts_of(self, task_id: int, limit: int = 20) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.q(
            "SELECT * FROM attempts WHERE task_id=? ORDER BY id DESC LIMIT ?",
            (task_id, limit))]

    def resumes_today(self) -> int:
        midnight = int(time.time()) - (int(time.time()) % 86400) - time.timezone
        # 用本地零点更精确
        lt = time.localtime()
        import datetime as _dt
        midnight = int(_dt.datetime(lt.tm_year, lt.tm_mon, lt.tm_mday).timestamp())
        row = self.one(
            "SELECT COUNT(*) AS n FROM attempts WHERE started_at>=? AND outcome NOT IN ('','busy','needs_wait')",
            (midnight,),
        )
        return int(row["n"]) if row else 0

    # ── 额度采样 ────────────────────────────────────────────
    def add_quota_sample(self, q: Dict[str, Any]) -> None:
        prim = q.get("primary") or {}
        sec = q.get("secondary") or {}
        self.exec(
            "INSERT INTO quota_samples(ts,primary_used,secondary_used,primary_reset_at,"
            "secondary_reset_at,exhausted,blocking,source,raw) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                int(q.get("fetched_at") or time.time()),
                prim.get("used_percent"), sec.get("used_percent"),
                prim.get("reset_at"), sec.get("reset_at"),
                1 if q.get("exhausted") else 0,
                q.get("blocking_window") or "", q.get("source") or "",
                q.get("raw") or "",
            ),
        )

    def quota_history(self, limit: int = 200) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.q(
            "SELECT * FROM quota_samples ORDER BY id DESC LIMIT ?", (limit,))]


def _ev_dict(row: Any) -> Dict[str, Any]:
    d = dict(row)
    if d.get("data"):
        try:
            d["data"] = json.loads(d["data"])
        except Exception:  # noqa: BLE001
            pass
    return d


def _day_start() -> float:
    t = time.localtime()
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))

"""中断检测：找出「因额度不足而中断」的 Codex 会话。

数据源优先级：
  1. 官方本地状态库 ~/.codex/thread_history_1.sqlite 的 thread_turns.error_json
     其中 codexErrorInfo == "usageLimitExceeded" 是机器可读的权威标记。
  2. 没有该库时，读取会话 rollout JSONL 中有会话 ID、turn ID 和错误码的生命周期事件。

全部以只读方式打开（sqlite URI mode=ro），不改动 Codex 的任何数据。
"""
from __future__ import annotations

from functools import lru_cache
import json
import os
import re
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List, Optional

from . import config

QUOTA_ERR_CODE = "usageLimitExceeded"
ROLLOUT_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$")


# 这些前缀是 Codex 把「附件清单」当成首条消息写进 title 的产物，对用户毫无意义
_JUNK_TITLE_PREFIXES = (
    "# Files mentioned by the user",
    "Files mentioned by the user",
    "## My request for Codex",
    "<environment_context>",
    "<user_instructions>",
)


def clean_title(raw: Any, fallback: str = "") -> str:
    """把会话标题压成一行短文本，尽量贴近 ChatGPT 侧边栏看到的名字。

    state_5.sqlite 的 title 有时是用户首条消息（多行、带 markdown、带附件清单），
    直接塞进队列列表既撑爆表格又让人看不懂 —— 折叠空白、去掉标题符号、
    砍掉无意义前缀，超长截断。
    """
    t = str(raw or "").strip()
    if not t:
        return fallback
    # 多行只取第一段有意义的文字
    lines = [" ".join(ln.split()) for ln in t.splitlines()]
    lines = [ln for ln in lines if ln]
    t = lines[0] if lines else ""
    for p in _JUNK_TITLE_PREFIXES:
        if t.startswith(p):
            # 附件清单后面通常跟着真正的话题：优先取小标题，其次取第一句非链接文字
            cand = [ln for ln in lines[1:] if ln]
            heads = [ln.lstrip("# ").strip() for ln in cand if ln.startswith("#")]
            nonurl = [ln for ln in cand
                      if not ln.startswith(("http://", "https://")) and not ln.startswith("#")]
            t = (heads or nonurl or [""])[0]
            break
    t = t.lstrip("#> ").strip()
    if t.startswith("##"):
        t = t[2:].strip()
    # 去掉 markdown 链接与行内代码标记
    t = re.sub(r"\(([^)]+)\)\[([^\]]+)\]", r"\2", t)
    t = t.replace("`", "")
    if not t:
        return fallback
    # "xxx.pdf: /Users/..." 这种把附件绝对路径塞进标题的，砍掉路径部分
    if re.search(r":\s*/", t):
        t = t.split(":", 1)[0].strip()
    # 环境块（<cwd>…</cwd>、<environment_context>…）不是标题
    if re.match(r"^</?[a-z_][a-z0-9_-]*>", t, re.I):
        return fallback
    # 纯路径 / 纯文件名不是标题（"xxx.pdf: /Users/..." 这种在列表里毫无意义）
    if re.match(r"^(/|~|\w+: /)", t) or re.match(r"^[\w .\-()]+\.[A-Za-z0-9]{2,5}(: )?$", t):
        return fallback
    return t[:42] + ("…" if len(t) > 42 else "")

# 兜底正则：覆盖官方英文文案（含 U+2019 弯引号与直引号）与常见中文文案
QUOTA_PATTERNS = [
    r"usageLimitExceeded",
    r"hit your usage limit",
    r"you[’'`]?ve\s+reached\s+your\s+usage\s+limit",
    r"usage\s+limit\s+reached",
    r"rate[_ ]?limit[_ ]?exceeded",
    r"quota\s+exceeded",
    r"额度(?:已)?(?:用尽|耗尽|不足)",
    r"用量(?:已)?(?:达上限|超出)",
]
QUOTA_RE = re.compile("|".join(QUOTA_PATTERNS), re.I)

# 「不是额度问题」的排除词，避免把网络错误误判
NOT_QUOTA_RE = re.compile(r"stream disconnected|request timed out|ECONNRESET|network", re.I)


def _ro(path: str) -> Optional[sqlite3.Connection]:
    if not os.path.exists(path):
        return None
    try:
        return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None


def _thread_meta() -> Dict[str, Dict[str, str]]:
    """thread_id → {title, cwd}，来自 state_5.sqlite。"""
    out: Dict[str, Dict[str, str]] = {}
    conn = _ro(str(config.CODEX_HOME / "state_5.sqlite"))
    if not conn:
        return out
    try:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
        first_message = "first_user_message" if "first_user_message" in columns else "''"
        for tid, title, first, cwd, rp in conn.execute(
            f"SELECT id, title, {first_message}, cwd, rollout_path FROM threads"
        ):
            # title 为空或明显是附件清单时，用首条用户消息兜底
            out[str(tid)] = {"title": title or "", "first": first or "",
                             "cwd": cwd or "", "rollout_path": rp or ""}
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def _catalog_meta() -> Dict[str, Dict[str, str]]:
    """补充标题来源：sqlite/codex.db 的 local_thread_catalog。"""
    out: Dict[str, Dict[str, str]] = {}
    conn = _ro(str(config.CODEX_HOME / "sqlite" / "codex.db"))
    if not conn:
        return out
    try:
        for tid, title, cwd in conn.execute(
            "SELECT thread_id, display_title, cwd FROM local_thread_catalog"
        ):
            out[str(tid)] = {"title": title or "", "cwd": cwd or ""}
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def _title_from_rollout(path: str) -> str:
    """从会话 JSONL 里捞第一条用户消息当标题（Codex 自己的边栏也是这么来的）。"""
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for _ in range(400):
                line = fh.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = d.get("payload") or {}
                if not isinstance(payload, dict):
                    continue
                if payload.get("type") in ("user_message",) or payload.get("role") == "user":
                    text = payload.get("message") or ""
                    if not text:
                        # 新版 rollout：正文在 content 数组里
                        parts = payload.get("content") or []
                        if isinstance(parts, list):
                            text = " ".join(str(x.get("text", "")) for x in parts
                                            if isinstance(x, dict) and x.get("text"))
                    if isinstance(text, list):
                        text = " ".join(str(x.get("text", "")) for x in text if isinstance(x, dict))
                    t = clean_title(text, "")
                    if t:
                        return t
    except OSError:
        pass
    return ""


_TITLE_CACHE: Dict[str, Any] = {"at": 0.0, "data": {}}


def thread_titles(refresh: bool = False) -> Dict[str, str]:
    """thread_id → 可直接展示的标题（30s 缓存，避免每次渲染都读库）。"""
    now = time.time()
    if not refresh and now - float(_TITLE_CACHE.get("at") or 0) < 30:
        return _TITLE_CACHE["data"]  # type: ignore[return-value]
    meta = _thread_meta()
    cat = _catalog_meta()
    out: Dict[str, str] = {}
    for tid, m in meta.items():
        title = clean_title(m.get("title", ""), "")
        if not title:
            title = clean_title(m.get("first", ""), "")
        if not title:
            title = clean_title((cat.get(tid) or {}).get("title", ""), "")
        if not title:
            title = _title_from_rollout(m.get("rollout_path", ""))
        if title:
            out[tid] = title
    for tid, m in cat.items():
        if tid not in out:
            t = clean_title(m.get("title", ""), "")
            if t:
                out[tid] = t
    _TITLE_CACHE["at"] = now
    _TITLE_CACHE["data"] = out
    return out


def is_quota_error(text: str) -> bool:
    if not text:
        return False
    if QUOTA_ERR_CODE in text:
        return True
    if NOT_QUOTA_RE.search(text) and not QUOTA_RE.search(text):
        return False
    return bool(QUOTA_RE.search(text))


def _reason_from_error_json(ej: str) -> str:
    try:
        d = json.loads(ej)
    except Exception:
        return QUOTA_ERR_CODE if is_quota_error(ej) else ""
    if not isinstance(d, dict):
        return ""
    code = d.get("codexErrorInfo")
    if isinstance(code, dict):
        code = json.dumps(code)
    if code and QUOTA_ERR_CODE in str(code):
        return QUOTA_ERR_CODE
    msg = str(d.get("message") or "")
    if is_quota_error(msg) or is_quota_error(ej):
        return QUOTA_ERR_CODE
    return ""


def detect_from_sqlite(limit: int = 200) -> List[Dict[str, Any]]:
    """官方本地库检测。返回按 thread 去重后的「最新失败 turn」。"""
    conn = _ro(str(config.CODEX_HOME / "thread_history_1.sqlite"))
    if not conn:
        return []
    rows: List[tuple] = []
    try:
        conn.create_function("is_quota", 1, lambda value: bool(_reason_from_error_json(value or "")))
        rows = conn.execute(
            "SELECT thread_id, turn_id, status, error_json, completed_at, started_at "
            "FROM thread_turns "
            "WHERE status='failed' AND error_json IS NOT NULL AND is_quota(error_json) "
            "ORDER BY COALESCE(completed_at, started_at) DESC LIMIT ?",
            (limit,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    finally:
        conn.close()

    meta = _thread_meta()
    cat = _catalog_meta()
    best: Dict[str, Dict[str, Any]] = {}
    for tid, turn_id, status, ej, done_at, started_at in rows:
        reason = _reason_from_error_json(ej or "")
        if not reason:
            continue
        ts = int(done_at or started_at or 0)
        cur = best.get(str(tid))
        if cur and cur["failed_at"] >= ts:
            continue
        m = meta.get(str(tid), {})
        c = cat.get(str(tid), {})
        best[str(tid)] = {
            "thread_id": str(tid),
            "turn_id": str(turn_id),
            "status": status or "",
            "failed_at": ts,
            "reason": reason,
            "title": clean_title(m.get("title") or c.get("title") or "", ""),
            "cwd": m.get("cwd") or c.get("cwd") or "",
            "message": _short_msg(ej or ""),
            "source": "thread_history",
        }
    return sorted(best.values(), key=lambda d: d["failed_at"], reverse=True)


def _short_msg(ej: str) -> str:
    try:
        d = json.loads(ej)
        return str(d.get("message") or "")[:300]
    except Exception:
        return ej[:300]


@lru_cache(maxsize=512)
def _read_rollout(path: Path, thread_id: str, size: int, mtime_ns: int):
    # Size and mtime invalidate the cache even when a new turn has no terminal event yet.
    current = None
    owner = None
    cwd = ""
    with path.open("rb") as stream:
        for line in stream:
            if not any(tag in line for tag in (b'"session_meta"', b'"task_started"',
                                                b'"turn_aborted"', b'"task_complete"')):
                continue
            try:
                record = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                return None
            if not isinstance(record, dict) or not isinstance(record.get("payload"), dict):
                continue
            payload = record["payload"]
            if record.get("type") == "session_meta":
                owner = payload.get("id")
                cwd = str(payload.get("cwd") or "")
                current = None
                continue
            if owner != thread_id or record.get("type") != "event_msg":
                continue
            event = payload.get("type")
            turn = payload.get("turn_id")
            if event == "task_started":
                started = payload.get("started_at")
                current = (dict(turn_id=turn, started_at=started, ts=started, status="inProgress",
                                reason="", cwd=cwd) if isinstance(turn, str) and turn and
                           isinstance(started, int) and started > 0 else None)
            elif event in ("task_complete", "turn_aborted"):
                if not current or turn != current["turn_id"]:
                    current = None
                    continue
                error = payload.get("error")
                code = error.get("codex_error_info") if isinstance(error, dict) else None
                status = "failed" if error or event == "turn_aborted" else "completed"
                completed = payload.get("completed_at")
                if not isinstance(completed, int):
                    completed = current["started_at"]
                reason = QUOTA_ERR_CODE if code in ("usage_limit_exceeded", QUOTA_ERR_CODE) else ""
                current.update(status=status, reason=reason, ts=completed)
    return current


def _rollout_turn(path: Path, thread_id: str):
    try:
        info = path.stat()
        return _read_rollout(path, thread_id, info.st_size, info.st_mtime_ns)
    except OSError:
        return None


def _rollout_files(thread_id: str = ""):
    sessions = config.CODEX_HOME / "sessions"
    if thread_id:
        # Only canonical IDs are allowed in the filename glob.
        if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", thread_id):
            return []
        return list(sessions.rglob(f"rollout-*-{thread_id}.jsonl"))
    files = []
    for path in sessions.rglob("rollout-*.jsonl"):
        try:
            files.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    return [path for _, path in sorted(files, reverse=True)[:400]]


def detect_from_rollouts() -> List[Dict[str, Any]]:
    items = []
    for path in _rollout_files():
        match = ROLLOUT_UUID_RE.search(path.name)
        if not match:
            continue
        tid = match.group(1)
        turn = _rollout_turn(path, tid)
        if turn and turn["status"] == "failed" and turn["reason"] == QUOTA_ERR_CODE:
            items.append(dict(thread_id=tid, turn_id=turn["turn_id"], status="failed",
                              reason=QUOTA_ERR_CODE, failed_at=turn["ts"], cwd=turn["cwd"],
                              title="", message="Codex 记录了额度中断", source="rollout"))
    return items


def detect_all() -> List[Dict[str, Any]]:
    """Enroll only the latest confirmed quota interruption in a thread."""
    history = config.CODEX_HOME / "thread_history_1.sqlite"
    items = detect_from_sqlite() if history.exists() else detect_from_rollouts()
    merged = {}
    for item in items:
        tid = item["thread_id"]
        latest = latest_turn(tid)
        if (not latest or not latest["turn_id"] or latest["status"] != "failed"
                or latest["reason"] != QUOTA_ERR_CODE or thread_exists(tid) is False):
            continue
        item.update(turn_id=latest["turn_id"], failed_at=latest["ts"])
        merged[tid] = item
    titles = thread_titles()
    for _c in merged.values():
        tid = str(_c.get("thread_id") or "")
        cur = str(_c.get("title") or "")
        # 早前几源用 thread_id 前缀当标题，这里统一换成真标题
        if not cur or len(cur) <= 8 or cur == tid[:8]:
            _c["title"] = titles.get(tid, "")
    return sorted(merged.values(), key=lambda d: d["failed_at"], reverse=True)


def latest_turn(thread_id: str) -> Optional[Dict[str, Any]]:
    """读某会话最新 turn 的状态，用于续跑前确认「当前是否仍处于中断态」。"""
    history = config.CODEX_HOME / "thread_history_1.sqlite"
    if not history.exists():
        paths = _rollout_files(thread_id)
        return _rollout_turn(paths[0], thread_id) if len(paths) == 1 else None
    conn = _ro(str(history))
    if not conn:
        return None
    try:
        row = conn.execute(
            "SELECT turn_id, status, error_json, COALESCE(completed_at,started_at) AS ts, "
            "started_at FROM thread_turns WHERE thread_id=? "
            "ORDER BY COALESCE(completed_at,started_at) DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
    except sqlite3.Error:
        row = None
    finally:
        conn.close()
    if not row:
        return None
    turn_id, status, ej, ts, started = row
    return {
        "turn_id": str(turn_id), "status": status or "", "ts": int(ts or 0),
        "started_at": int(started or 0),
        "reason": _reason_from_error_json(ej or "") if ej else "",
    }

def available() -> bool:
    """Check for readable structured turn history on this installation."""
    history = config.CODEX_HOME / "thread_history_1.sqlite"
    if not history.exists():
        for path in _rollout_files():
            match = ROLLOUT_UUID_RE.search(path.name)
            if match and _rollout_turn(path, match.group(1)):
                return True
        return False
    conn = _ro(str(history))
    if conn is None:
        return False
    try:
        conn.execute("SELECT thread_id,turn_id,error_json,status FROM thread_turns LIMIT 0")
        return True
    except sqlite3.Error:
        return False
    finally:
        conn.close()


def thread_exists(thread_id: str) -> Optional[bool]:
    """线程是否还在本地目录里。None = 无法判断（没有 catalog 库）。"""
    tid = (thread_id or "").strip()
    if not tid:
        return False
    checked = False
    for rel, col in (("state_5.sqlite", "id"), ("sqlite/codex.db", "thread_id")):
        conn = _ro(str(config.CODEX_HOME / rel))
        if not conn:
            continue
        try:
            table = "threads" if col == "id" else "local_thread_catalog"
            row = conn.execute(f"SELECT 1 FROM {table} WHERE {col}=? LIMIT 1", (tid,)).fetchone()
            checked = True
            if row:
                return True
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    if not checked:
        return None
    return False

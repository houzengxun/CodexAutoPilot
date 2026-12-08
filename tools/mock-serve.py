#!/usr/bin/env python3
"""CodexAutoPilot 本地 mock 服务器：静态资源 + 全部 API + SSE 心跳。
用法：python3 tools/mock-serve.py [--port 8787]
"""
import argparse
import json
import os
import re
import time
import sys
from pathlib import Path
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from cap.config import APP_VERSION

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cap", "web"))
NOW = time.time()
STATE = {"enabled": True, "auto_import": False, "dry_run": False, "seq": 200, "started": NOW}
EVENTS = [
    {"id": 101, "ts": NOW - 420, "level": "info", "kind": "quota_wait", "task_id": 7,
     "thread_id": "01a2c9f4b0e34d51", "message": "5h 窗口已耗尽，等待 1h34m"},
    {"id": 102, "ts": NOW - 360, "level": "debug", "kind": "poll", "task_id": None,
     "thread_id": None, "message": "quota refresh ok · source=official"},
    {"id": 103, "ts": NOW - 300, "level": "warn", "kind": "quota_stale", "task_id": None,
     "thread_id": None, "message": "额度数据超过 10 分钟未更新"},
    {"id": 104, "ts": NOW - 240, "level": "info", "kind": "task_pause", "task_id": 7,
     "thread_id": "01a2c9f4b0e34d51", "message": "任务已挂起，等待额度恢复"},
    {"id": 105, "ts": NOW - 120, "level": "error", "kind": "resume_failed", "task_id": 9,
     "thread_id": "01a2e77d4c9a8b02", "message": "resume 失败：session not found"},
    {"id": 106, "ts": NOW - 30, "level": "info", "kind": "quota_wait", "task_id": 7,
     "thread_id": "01a2c9f4b0e34d51", "message": "剩余 0%，下一次探测 5m 后"},
]
TASKS = [
    {"id": 7, "thread_id": "01a2c9f4b0e34d51", "title": "重构 runner 的调度循环", "cwd": "/demo/runner",
     "priority": 5, "state": "waiting_quota", "attempts": 2, "max_rounds": 12,
     "last_turn_id": "01a2c9f4b0e34d99", "next_action_at": NOW + 5688, "next_action_in_s": 5688,
     "last_error": "You've hit your usage limit.", "created_at": NOW - 36000,
     "updated_at": NOW - 600, "note": ""},
    {"id": 8, "thread_id": "01a2d3aa77f14e60", "title": "修复 SSE 重连丢事件", "cwd": "/demo/web",
     "priority": 8, "state": "queued", "last_executor": "cli_queue", "last_outcome": "queued", "attempts": 1, "max_rounds": 8,
     "last_turn_id": "01a2d3aa77f146a1", "next_action_at": 0, "next_action_in_s": 0,
     "last_error": "", "created_at": NOW - 7200, "updated_at": NOW - 20, "note": "续跑消息已加入原会话队列，等待执行"},
    {"id": 9, "thread_id": "01a2e77d4c9a8b02", "title": "迁移额度探测到官方接口", "cwd": "/demo/quota",
     "priority": 3, "state": "failed", "attempts": 3, "max_rounds": 3,
     "last_turn_id": "01a2e77d4c9a8b55", "next_action_at": 0, "next_action_in_s": 0,
     "last_error": "session not found: 01a2e77d4c9a8b55", "created_at": NOW - 90000,
     "updated_at": NOW - 120, "note": ""},
    {"id": 10, "thread_id": "01a2f01c5d7b2290", "title": "给 tasks 表补索引", "cwd": "/demo/db",
     "priority": 6, "state": "paused", "attempts": 0, "max_rounds": 6,
     "last_turn_id": "", "next_action_at": 0, "next_action_in_s": 0,
     "last_error": "", "created_at": NOW - 1800, "updated_at": NOW - 900, "note": ""},
    {"id": 11, "thread_id": "01a2f44e11c03d17", "title": "清理 5h 窗口边界用例", "cwd": "/demo/tests",
     "priority": 1, "state": "done", "attempts": 1, "max_rounds": 4,
     "last_turn_id": "", "next_action_at": 0, "next_action_in_s": 0,
     "last_error": "", "created_at": NOW - 200000, "updated_at": NOW - 5000, "note": ""},
]
CANDIDATES = [
    {"thread_id": "01a2b8c7d6e5f401", "title": "重构 quota 解析器", "cwd": "/demo/quota",
     "turn_id": "01a2b8c7d6e5f499", "failed_at": NOW - 3200, "reason": "usageLimitExceeded", "imported": False},
    {"thread_id": "01a2a1b2c3d4e506", "title": "补 SSE 断线重连测试", "cwd": "/demo/web",
     "turn_id": "01a2a1b2c3d4e588", "failed_at": NOW - 5400, "reason": "usageLimitExceeded", "imported": False},
]


def quota():
    return {"fetched_at": time.time(), "source": "official", "stale": False, "plan_type": "plus",
            "email": "demo@example.org",
            "primary": {"used_percent": 100.0, "remaining_percent": 0.0, "window_seconds": 18000,
                        "reset_at": time.time() + 5688, "reset_in_s": 5688},
            "secondary": {"used_percent": 15.0, "remaining_percent": 85.0, "window_seconds": 604800,
                          "reset_at": time.time() + 592488, "reset_in_s": 592488},
            "exhausted": True, "blocking_window": "primary"}


def health():
    return {"ok": True, "version": APP_VERSION, "pid": 12345, "uptime_s": int(time.time() - STATE["started"]),
            "codex_cli": "/opt/homebrew/bin/codex", "enabled": STATE["enabled"],
            "account_id": "demo-account", "email": "demo@example.org",
            "config": {"auto_import": STATE["auto_import"]}, "dry_run": STATE["dry_run"]}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kw):
        super().__init__(*args, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/api/health":
            return self._json(health())
        if url.path == "/api/quota":
            return self._json(quota())
        if url.path == "/api/tasks":
            return self._json({"tasks": TASKS})
        if url.path == "/api/detect":
            return self._json({"candidates": CANDIDATES})
        if url.path == "/api/events":
            after = int(parse_qs(url.query).get("after", ["0"])[0])
            limit = int(parse_qs(url.query).get("limit", ["200"])[0])
            return self._json({"events": [e for e in EVENTS if e["id"] > after][:limit]})
        if url.path == "/api/events/stream":
            return self._stream()
        return super().do_GET()

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        last_ping = last_event = time.time()
        try:
            while True:
                now = time.time()
                if now - last_event > 20:
                    STATE["seq"] += 1
                    KIND = [("info", "heartbeat", "守护进程在线 · 等待额度恢复"),
                            ("debug", "scan", "扫描候选会话 2 个"),
                            ("warn", "quota_wait", "5h 窗口剩余 0%，继续等待")]
                    level, kind, msg = KIND[STATE["seq"] % len(KIND)]
                    ev = {"id": STATE["seq"], "ts": now, "level": level, "kind": kind,
                          "task_id": 7, "thread_id": "01a2c9f4b0e34d51", "message": msg}
                    EVENTS.append(ev)
                    if len(EVENTS) > 400:  # 防止长时间运行无限增长
                        del EVENTS[:-400]
                    self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode())
                    last_event = now
                if now - last_ping > 15:
                    self.wfile.write(b": ping\n\n")
                    last_ping = now
                self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self):
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"ok": False, "error": "bad json"}, 400)

        m = re.match(r"^/api/tasks/(\d+)/(pause|resume|cancel|retry|done|priority)$", url.path)
        if m:
            tid, action = int(m.group(1)), m.group(2)
            task = next((t for t in TASKS if t["id"] == tid), None)
            if not task:
                return self._json({"ok": False, "error": f"task {tid} not found"}, 404)
            if action == "priority":
                task["priority"] = int(body.get("priority", task["priority"]))
            else:
                task["state"] = {"pause": "paused", "resume": "running", "cancel": "done",
                                 "retry": "resuming", "done": "done"}[action]
            task["updated_at"] = time.time()
            return self._json({"ok": True})

        if url.path == "/api/tasks":
            return self._json({"ok": True})
        if url.path == "/api/detect/import":
            ids = set(body.get("thread_ids", []))
            for c in CANDIDATES:
                if c["thread_id"] in ids:
                    c["imported"] = True
            return self._json({"ok": True})
        if url.path == "/api/control":
            action = body.get("action")
            if action in ("start", "stop"):
                STATE["enabled"] = action == "start"
            elif action == "auto_import":
                STATE["auto_import"] = body.get("enabled") is True
            return self._json({"ok": True, "health": health()})
        return self._json({"ok": False, "error": "not found"}, 404)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    args = ap.parse_args()
    print(f"CodexAutoPilot mock · http://127.0.0.1:{args.port}/  (root={ROOT})")
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()

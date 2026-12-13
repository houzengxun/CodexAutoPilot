"""本地 Web 控制台 + JSON API。

安全边界（对应需求第 9/11 条）：
  * 只绑定 127.0.0.1（默认端口 8787），不对局域网暴露；
  * 校验 Host 头，挡掉 DNS rebinding；
  * 所有写操作必须带 `X-CodexAutoPilot: 1` 头，浏览器跨站表单无法伪造；
  * 不提供任何「买额度 / 换账号 / 提权审批」的入口，HardRules 在配置层是常量；
  * 静态资源只从 cap/web 目录读，禁止路径穿越。
"""
from __future__ import annotations

import json
import os
import pathlib
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from . import config, detect, quota
from .runtime import Runtime
from .store import Store

MAX_BODY = 256 * 1024


class Api:
    def __init__(self, runtime: Runtime, store: Store) -> None:
        self.runtime = runtime
        self.store = store

    # ------------------------------------------------------------------ 视图
    def health(self) -> Dict[str, Any]:
        return self.runtime.health()

    def quota_view(self, force: bool = False) -> Dict[str, Any]:
        return self.runtime.quota_view(force=force)

    def tasks(self, params: Dict[str, List[str]]) -> Dict[str, Any]:
        states = params.get("state") or []
        rows = self.runtime.tasks_view(states or None)
        counts: Dict[str, int] = {}
        for t in rows:
            counts[t["state"]] = counts.get(t["state"], 0) + 1
        return {"tasks": rows, "counts": counts, "now": int(time.time())}

    def detect_view(self) -> Dict[str, Any]:
        # 扫 sessions/**/rollout-*.jsonl 本机实测约 2s；界面按 60s 轮询，
        # 45s 内直接复用上次结果，导入动作会主动作废缓存。
        now = time.time()
        cached = getattr(self, "_detect_cache", None)
        if cached and now - cached[0] < 45:
            return cached[1]
        cands = detect.detect_all()
        out = []
        for c in cands:
            t = self.store.task_by_thread(c["thread_id"])
            c = dict(c)
            c["imported"] = bool(t)
            c["task_state"] = (t or {}).get("state") or ""
            out.append(c)
        payload = {"candidates": out, "count": len(out)}
        self._detect_cache = (now, payload)
        return payload

    def events(self, params: Dict[str, List[str]]) -> Dict[str, Any]:
        after = int((params.get("after") or ["0"])[0] or 0)
        limit = min(500, int((params.get("limit") or ["200"])[0] or 200))
        rows = self.store.events_since(after, limit)
        return {"events": rows, "last_id": rows[-1]["id"] if rows else after}

    # ------------------------------------------------------------------ 写操作
    def add_task(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        tid = str(body.get("thread_id") or "").strip()
        if not tid:
            return 400, {"error": "缺少 thread_id"}
        latest = detect.latest_turn(tid)
        exists = detect.thread_exists(tid)
        if exists is False:
            return 404, {"error": "本地没有这个会话"}
        if not latest:
            return 400, {"error": "该会话没有可续跑的 turn"}
        acc = quota.auth_account().get("account_id", "")
        if not acc:
            return 409, {"error": "请先确认 Codex 登录账号"}
        row = self.store.upsert_task(
            tid,
            title=str(body.get("title") or ""),
            cwd=str(body.get("cwd") or ""),
            priority=int(body.get("priority") or config.get("default_priority") or 5),
            max_rounds=int(body.get("max_rounds") or config.get("max_rounds_default") or 12),
            last_turn_id=latest["turn_id"],
            state="pending",
            next_action_at=0,
            last_error="",
            note="手动加入队列",
            account_id=acc,
        )
        self.store.event(f"加入队列：{tid[:8]}", kind="task_add", level="info",
                         task_id=row["id"], thread_id=tid)
        return 200, {"task": self.runtime.task_view(row)}

    def task_action(self, task_id: int, action: str, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        t = self.store.task(task_id)
        if not t:
            return 404, {"error": "任务不存在"}
        if action == "pause":
            self.store.update_task(task_id, state="paused", note="已暂停")
            self.store.event("任务已暂停", kind="task_pause", level="info",
                             task_id=task_id, thread_id=t["thread_id"])
        elif action == "resume":
            self.store.update_task(task_id, state="pending", next_action_at=0,
                                   note="已恢复调度")
            self.store.event("任务恢复调度", kind="task_resume", level="info",
                             task_id=task_id, thread_id=t["thread_id"])
        elif action == "cancel":
            self.store.update_task(task_id, state="done", next_action_at=0, note="已取消")
            self.store.event("任务已取消", kind="task_cancel", level="info",
                             task_id=task_id, thread_id=t["thread_id"])
        elif action == "done":
            self.store.update_task(task_id, state="done", next_action_at=0, note="人工标记完成")
            self.store.event("人工标记完成", kind="task_done", level="info",
                             task_id=task_id, thread_id=t["thread_id"])
        elif action == "retry":
            self.runtime.scheduler.nudge(task_id)
        elif action == "delete":
            # 删除不可撤销：只清掉本工具的排队记录，绝不动 Codex 的会话本身
            self.store.event("任务已删除", kind="task_delete", level="warn",
                             thread_id=t["thread_id"])
            self.store.delete_task(task_id)
            return 200, {"deleted": task_id, "thread_id": t["thread_id"]}
        elif action == "priority":
            pr = int(body.get("priority") or 5)
            self.store.update_task(task_id, priority=max(0, min(100, pr)))
            self.store.event(f"优先级调整为 {pr}", kind="task_priority", level="info",
                             task_id=task_id, thread_id=t["thread_id"])
        else:
            return 400, {"error": f"未知操作 {action}"}
        return 200, {"task": self.runtime.task_view(self.store.task(task_id) or t)}

    def import_detect(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        cands = detect.detect_all()
        wanted = set(body.get("thread_ids") or [])
        acc = quota.auth_account().get("account_id", "")
        added: List[Dict[str, Any]] = []
        lookback = 0 if body.get("force") else int(config.get("import_lookback_s") or 0)
        now = time.time()
        for c in cands:
            if wanted and c["thread_id"] not in wanted:
                continue
            if lookback and (now - float(c.get("failed_at") or 0)) > lookback:
                continue
            if self.store.enroll_interruption(c, acc, int(body.get("priority") or 5),
                                              int(config.get("max_rounds_default") or 12)):
                row = self.store.task_by_thread(c["thread_id"])
                added.append(self.runtime.task_view(row))
        self.store.event(f"导入 {len(added)} 个额度中断任务", kind="task_import",
                         level="info")
        self._detect_cache = None
        return 200, {"imported": added, "count": len(added)}

    def control(self, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        action = str(body.get("action") or "")
        if action == "start":
            config.set_value("enabled", True)
            self.store.event("调度已启用", kind="control", level="info")
        elif action == "stop":
            config.set_value("enabled", False)
            self.store.event("调度已暂停（不会发送任何续跑）", kind="control", level="warn")
        elif action == "auto_import":
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                return 400, {"error": "enabled 必须是布尔值"}
            config.set_value("auto_import", enabled)
            self.store.event("已开启自动导入" if enabled else "已关闭自动导入", kind="control")
        elif action == "refresh_quota":
            snap = self.runtime.quota_view(force=True)
            return 200, {"quota": snap}
        elif action == "tick":
            self.runtime.one_tick()
        else:
            return 400, {"error": f"未知操作 {action}"}
        return 200, {"health": self.runtime.health()}


class Handler(BaseHTTPRequestHandler):
    server_version = f"{config.APP_NAME}/{config.APP_VERSION}"
    api: Api
    web_dir: pathlib.Path

    # ── 基础工具 ─────────────────────────────────────────────────────
    def log_message(self, fmt: str, *args: Any) -> None:  # 静音：日志进 DB/文件
        return

    def _allowed_host(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost", "::1", "[::1]")

    def _json(self, code: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > MAX_BODY:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8")) or {}
        except Exception:  # noqa: BLE001
            return {}

    # ── 路由 ─────────────────────────────────────────────────────────
    def do_GET(self) -> None:  # noqa: N802
        if not self._allowed_host():
            self._json(403, {"error": "host not allowed"})
            return
        u = urlparse(self.path)
        path, params = u.path, parse_qs(u.query)
        try:
            if path == "/api/health":
                self._json(200, self.api.health())
            elif path == "/api/quota":
                self._json(200, self.api.quota_view())
            elif path == "/api/tasks":
                self._json(200, self.api.tasks(params))
            elif path == "/api/detect":
                self._json(200, self.api.detect_view())
            elif path == "/api/events":
                self._json(200, self.api.events(params))
            elif path == "/api/events/stream":
                self._sse(params)
            elif path == "/api/control":
                self._json(200, self.api.health())
            elif path.startswith("/api/"):
                self._json(404, {"error": "not found"})
            else:
                self._static(path)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": f"{type(e).__name__}: {e}"})

    def do_POST(self) -> None:  # noqa: N802
        if not self._allowed_host():
            self._json(403, {"error": "host not allowed"})
            return
        if (self.headers.get("X-CodexAutoPilot") or "") != "1":
            self._json(403, {"error": "missing X-CodexAutoPilot header"})
            return
        u = urlparse(self.path)
        path = u.path
        body = self._read_json()
        try:
            if path == "/api/tasks":
                code, payload = self.api.add_task(body)
            elif path.startswith("/api/tasks/"):
                parts = [p for p in path.split("/") if p]
                # /api/tasks/<id>/<action>
                if len(parts) >= 4:
                    code, payload = self.api.task_action(int(parts[2]), parts[3], body)
                else:
                    code, payload = 400, {"error": "bad task path"}
            elif path == "/api/detect/import":
                code, payload = self.api.import_detect(body)
            elif path == "/api/control":
                code, payload = self.api.control(body)
            else:
                code, payload = 404, {"error": "not found"}
            self._json(code, payload)
        except BrokenPipeError:
            return
        except Exception as e:  # noqa: BLE001
            self._json(500, {"error": f"{type(e).__name__}: {e}"})

    # ── 静态资源 ─────────────────────────────────────────────────────
    def _static(self, path: str) -> None:
        rel = unquote(path).lstrip("/") or "index.html"
        if rel.startswith("api/"):
            self._json(404, {"error": "not found"})
            return
        target = (self.web_dir / rel).resolve()
        try:
            target.relative_to(self.web_dir.resolve())
        except ValueError:
            self._json(403, {"error": "forbidden"})
            return
        if not target.is_file():
            target = self.web_dir / "index.html"
        ctype = {".html": "text/html; charset=utf-8",
                 ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8",
                 ".svg": "image/svg+xml",
                 ".png": "image/png",
                 ".ico": "image/x-icon"}.get(target.suffix, "application/octet-stream")
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    # ── SSE ──────────────────────────────────────────────────────────
    def _sse(self, params: Dict[str, List[str]]) -> None:
        after = int((params.get("after") or ["0"])[0] or 0)
        cursor = self.headers.get("Last-Event-ID", "")
        if cursor.isascii() and cursor.isdigit() and len(cursor) <= 19:
            if int(cursor) <= 2**63 - 1:
                after = max(after, int(cursor))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        # End the unframed response at EOF so EventSource can reconnect.
        self.send_header("Connection", "close")
        self.end_headers()
        deadline = time.time() + 25
        last_ping = 0.0
        while time.time() < deadline:
            rows = self.api.store.events_since(after, 100)
            for ev in rows:
                after = max(after, int(ev["id"]))
                chunk = f"id: {after}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                self.wfile.write(chunk.encode("utf-8"))
            if time.time() - last_ping > 10:
                snap = self.api.quota_view()
                self.wfile.write(
                    f"event: quota\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
                last_ping = time.time()
            else:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
            time.sleep(1.0)
        self.wfile.write(b"event: bye\ndata: {}\n\n")
        self.wfile.flush()


def build_server(host: str, port: int, runtime: Runtime, store: Store,
                 web_dir: Optional[pathlib.Path] = None) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {
        "api": Api(runtime, store),
        "web_dir": pathlib.Path(web_dir or config.WEB_DIR),
    })
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def serve(runtime: Runtime, store: Store, host: Optional[str] = None,
          port: Optional[int] = None) -> Tuple[ThreadingHTTPServer, int]:
    host = host or str(config.get("host") or "127.0.0.1")
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("控制台仅支持本机回环地址")
    want = int(config.get("port") or 8787) if port is None else int(port)
    last_err: Optional[Exception] = None
    for p in range(want, want + 12):
        try:
            srv = build_server(host, p, runtime, store)
            return srv, srv.server_port
        except OSError as e:
            last_err = e
            continue
    raise RuntimeError(f"端口 {want}-{want + 11} 均被占用：{last_err}")

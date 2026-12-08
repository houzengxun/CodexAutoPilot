#!/usr/bin/env python3
"""测试用假 codex 可执行文件：只实现 app-server 的 stdio JSON-RPC 子集。

用来在「本机没装 Codex」的情况下验证真实的 AppServerExecutor 协议跑通：
  python3 tests/stub_codex.py app-server --listen stdio://

行为：
  * initialize → 返回能力对象
  * thread/resume / thread/open / thread/read → 返回会话骨架
  * turn/start / turn/create → 把收到的参数追加写入 $STUB_SEND_LOG，返回新 turnId
  * 其它方法 → JSON-RPC -32601（让客户端按「方法不存在」换下一个候选）
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
import uuid

STUB_HOME = Path(os.environ.get("CODEX_HOME", "."))
SEND_LOG = Path(os.environ.get("STUB_SEND_LOG") or STUB_HOME / "stub-sends.jsonl")
COUNTER = {"n": 0}


def respond(rid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result or {}
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def thread_obj(tid: str):
    return {"thread": {"id": tid, "cwd": os.environ.get("STUB_CWD", os.getcwd()),
                       "title": "stub thread", "status": "idle", "turns": []}}


def main() -> int:
    if sys.argv[1:3] == ["exec", "resume"]:
        from fakeenv import add_turn
        _, _, thread_id, prompt, *options = sys.argv[1:]
        assert "--json" in options and prompt
        with SEND_LOG.open("a", encoding="utf-8") as out:
            out.write(json.dumps({"method": "exec resume", "thread_id": thread_id}) + "\n")
        turn_id = str(uuid.uuid4())
        add_turn(STUB_HOME, thread_id, turn_id, "completed")
        print(json.dumps({"type": "turn.completed", "turn_id": turn_id}))
        return 0
    if len(sys.argv) < 2 or sys.argv[1] != "app-server":
        sys.stderr.write("stub: only 'app-server' is implemented\n")
        return 2
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        rid = req.get("id")
        method = req.get("method") or ""
        params = req.get("params") or {}
        if rid is None:          # 通知（initialized 等）
            continue
        if method == "initialize":
            respond(rid, {"userAgent": "stub-codex/0.1.0",
                          "codexHome": os.environ.get("CODEX_HOME", ""),
                          "platformFamily": "unix", "platformOs": "macos"})
        elif method in ("thread/resume", "thread/open", "thread/read"):
            respond(rid, thread_obj(params.get("threadId") or ""))
        elif method in ("turn/start", "turn/create", "thread/turn/create"):
            COUNTER["n"] += 1
            rec = {"ts": time.time(), "method": method, "params": params,
                   "pid": os.getpid()}
            with open(SEND_LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            tid = f"turn-stub-{COUNTER['n']}-{uuid.uuid4().hex[:6]}"
            respond(rid, {"turn": {"id": tid, "status": "inProgress"},
                          "turnId": tid})
        elif method == "account/rateLimits/read":
            snapshot = STUB_HOME / "stub-rate-limits.json"
            if snapshot.is_file():
                respond(rid, json.loads(snapshot.read_text("utf-8")))
                continue
            respond(rid, {"rateLimits": {
                "primary": {"usedPercent": 100.0, "windowMinutes": 300,
                            "resetsAt": int(time.time()) + 60},
                "secondary": {"usedPercent": 10.0, "windowMinutes": 10080,
                              "resetsAt": int(time.time()) + 86400},
                "planType": "plus"}})
        elif method == "thread/turns/list":
            respond(rid, {"turns": [], "data": []})
        else:
            respond(rid, error={"code": -32601,
                                "message": f"Method not found: {method}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

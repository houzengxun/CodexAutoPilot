#!/usr/bin/env python3
"""端到端联调：真实子进程 app-server + 真实 HTTP 服务 + 真实 SQLite 状态机。

覆盖需求里的四类场景（不依赖本机装没装 Codex）：
  1. 额度耗尽 → 任务排队等待，不发任何请求；
  2. 额度恢复 → 用官方 app-server 协议发出「继续」（空 input = Continue）；
  3. 发送后验证到新 turn 完成 → 任务收敛为 done，且只发过一次（幂等）；
  4. 期间通过 HTTP API 读额度/队列，验证图形界面用的接口是活的。

跑法：python3 tests/integration_live.py
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="cap-itg-"))
CODEX_HOME = TMP / "codex"
SUPPORT = TMP / "support"
QUOTA = TMP / "quota.json"
SENDS = TMP / "sends.jsonl"
PORT = 0

os.environ["CODEX_HOME"] = str(CODEX_HOME)
os.environ["CODEXAUTOPILOT_HOME"] = str(SUPPORT)
os.environ["CODEXAUTOPILOT_QUOTA_FIXTURE"] = str(QUOTA)
os.environ["STUB_SEND_LOG"] = str(SENDS)

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import fakeenv  # noqa: E402
from cap import api, config  # noqa: E402
from cap.runtime import Runtime  # noqa: E402
from cap.store import Store  # noqa: E402

THREAD = "01a23781-aaaa-bbbb-cccc-000000000001"
TURN_FAILED = "turn-failed-1"
TURN_RESUMED = "turn-resumed-1"

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def wait_for(pred, timeout: float, label: str, interval: float = 0.3):
    end = time.time() + timeout
    while time.time() < end:
        val = pred()
        if val:
            return val
        time.sleep(interval)
    print(f"  ⚠ 超时未满足：{label}")
    return None


def api_get(path: str):
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=5) as r:
        return json.loads(r.read().decode())


def main() -> int:
    global PORT
    SUPPORT.mkdir(parents=True, exist_ok=True)
    fakeenv.make_codex_home(CODEX_HOME)
    fakeenv.add_thread(CODEX_HOME, THREAD, title="集成测试会话", cwd=str(TMP))
    fakeenv.add_turn(CODEX_HOME, THREAD, TURN_FAILED, "failed", fakeenv.QUOTA_ERR)
    # 额度：5h 窗口耗尽，60 秒后恢复（测试里会在 6 秒后直接改夹具模拟恢复）
    fakeenv.set_quota(QUOTA, primary_used=100.0, primary_reset_in=6,
                      secondary_used=12.0, limit_reached=True)
    (CODEX_HOME / "auth.json").write_text(json.dumps({"tokens": {"account_id": "acct-test"}}))
    stub = ROOT / "tests" / "stub_codex.py"
    if os.name == "nt":
        shim = TMP / "stub.cmd"
        shim.write_text(f'@"{sys.executable}" "{stub}" %*\n', encoding="utf-8")
        stub = shim
    cfg = dict(config.DEFAULTS)
    cfg.update({"enabled": True, "codex_bin": str(stub), "executor": "app_server", "port": PORT,
                "resume_grace_s": 1, "resume_jitter_s": 1, "verify_window_s": 2,
                "tick_interval_s": 0.5, "quota_poll_s": 1, "quota_poll_fast_s": 1,
                "max_concurrent": 1, "auto_import": False, "dry_run": False,
                "daily_resume_limit": 40, "resume_grace_s": 1})
    (SUPPORT / "config.json").write_text(json.dumps(cfg), "utf-8")

    store = Store(config.DB_PATH)
    store.upsert_task(THREAD, title="集成测试会话", cwd=str(TMP), priority=5,
                      max_rounds=6, last_turn_id=TURN_FAILED, state="pending",
                      next_action_at=0, note="integration", account_id="acct-test")
    rt = Runtime(store, dry_run=False)
    srv, PORT = api.serve(rt, store, port=PORT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=rt.loop, daemon=True).start()
    time.sleep(1.0)

    # ── 1. 额度耗尽：排队，不发请求
    st = wait_for(lambda: (store.task_by_thread(THREAD) or {}).get("state")
                  in ("waiting_quota",), 12, "任务进入等待额度")
    task = store.task_by_thread(THREAD) or {}
    check("耗尽时进入 waiting_quota", task.get("state") == "waiting_quota",
          f"state={task.get('state')} note={task.get('note')}")
    check("耗尽时未发送任何续跑", not SENDS.exists(),
          f"sends_exists={SENDS.exists()}")

    q = api_get("/api/quota")
    check("API 返回 5h 窗口倒计时", (q.get("primary") or {}).get("reset_in_s", 0) > 0,
          f"primary.reset_in_s={(q.get('primary') or {}).get('reset_in_s')}")
    check("API 标记额度耗尽", q.get("exhausted") is True,
          f"exhausted={q.get('exhausted')} source={q.get('source')}")

    # ── 2. 模拟额度恢复
    fakeenv.set_quota(QUOTA, primary_used=4.0, primary_reset_in=18000,
                      secondary_used=12.0, limit_reached=False)
    sent = wait_for(lambda: SENDS.exists() and SENDS.read_text().strip(), 25, "发出续跑")
    check("额度恢复后自动续跑", bool(sent))
    frames = [json.loads(l) for l in SENDS.read_text().splitlines() if l.strip()]
    check("只发送一次", len(frames) == 1, f"count={len(frames)}")
    if frames:
        p = frames[0]["params"]
        check("续跑发往原会话", p.get("threadId") == THREAD, f"threadId={p.get('threadId')}")
        check("使用空 input（等价 Continue，扰动最小）", p.get("input") == [],
              f"input={p.get('input')}")
        check("带 clientUserMessageId（可回溯）", bool(p.get("clientUserMessageId")))

    # ── 3. 模拟 Codex 跑完这一轮 → 本地出现新 turn（completed）
    fakeenv.add_turn(CODEX_HOME, THREAD, TURN_RESUMED, "completed")
    done = wait_for(lambda: (store.task_by_thread(THREAD) or {}).get("state") == "done",
                    20, "任务收敛为 done")
    task = store.task_by_thread(THREAD) or {}
    check("新 turn 完成后任务 done", done is not None,
          f"state={task.get('state')} note={task.get('note')}")
    check("幂等：仍然只发过一条", len(
        [l for l in SENDS.read_text().splitlines() if l.strip()]) == 1)

    # ── 4. 接口层：任务列表 / 事件流 / 检测
    tasks = api_get("/api/tasks")
    check("API 任务列表可用", isinstance(tasks.get("tasks"), list) and tasks["tasks"],
          f"count={len(tasks.get('tasks') or [])}")
    evs = api_get("/api/events?after=0&limit=50")
    check("API 事件日志可用", len(evs.get("events") or []) > 0,
          f"count={len(evs.get('events') or [])}")
    previous = store.event("previous")
    current = store.event("current")
    request = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/events/stream",
                                     headers={"Last-Event-ID": str(previous)})
    with urllib.request.urlopen(request, timeout=5) as stream:
        check("事件流重连从下一条开始", stream.readline().strip() == f"id: {current}".encode())
        check("事件编号与内容一致", json.loads(stream.readline()[6:])["id"] == current)
        check("事件流按期结束并允许重连", stream.read().endswith(b"event: bye\ndata: {}\n\n"))
    h = api_get("/api/health")
    check("API 健康检查", h.get("ok") is True, f"version={h.get('version')}")

    rt.stop()
    srv.shutdown()
    store.close()

    print("\n" + "=" * 60)
    bad = [r for r in results if not r[1]]
    print(f"共 {len(results)} 项，通过 {len(results) - len(bad)}，失败 {len(bad)}")
    if bad:
        for n, _, d in bad:
            print(f"  ✗ {n} {d}")
        return 1
    shutil.rmtree(TMP, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

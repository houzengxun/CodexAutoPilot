#!/usr/bin/env python3
"""CodexAutoPilot 命令行（与守护进程共享同一个 SQLite 状态库）。

常用：
  bin/cap status                 一眼看额度、队列、守护进程
  bin/cap quota --json           只读额度原始 JSON
  bin/cap detect                 列出本机「因额度中断」的会话
  bin/cap import --all           全部导入队列
  bin/cap add <thread_id> -p 9   手动加入（优先级越大越先跑）
  bin/cap install                安装 launchd 开机自启并立即启动
  bin/cap logs -n 50             看最近日志
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cap import config, daemon, detect, quota  # noqa: E402
from cap.store import Store  # noqa: E402

PLIST = pathlib.Path.home() / "Library" / "LaunchAgents" / f"{config.BUNDLE_ID}.plist"
PY = sys.executable


# ------------------------------------------------------------------ 小工具
def store() -> Store:
    return Store(config.DB_PATH)


def fmt_ts(ts) -> str:
    if not ts:
        return "-"
    try:
        return time.strftime("%m-%d %H:%M:%S", time.localtime(int(ts)))
    except (ValueError, OSError):
        return str(ts)


def fmt_left(sec) -> str:
    sec = max(0, int(sec or 0))
    if sec <= 0:
        return "已恢复"
    h, m = sec // 3600, (sec % 3600) // 60
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m{sec % 60:02d}s"


def table(rows, headers) -> str:
    if not rows:
        return "（空）"
    widths = [len(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], len(str(cell)))
    line = "  ".join(str(h).ljust(widths[i]) for i, h in enumerate(headers))
    out = [line, "-" * len(line)]
    for r in rows:
        out.append("  ".join(str(c).ljust(widths[i]) for i, c in enumerate(r)))
    return "\n".join(out)


def launchd_loaded() -> bool:
    if os.name == "nt":
        return False
    try:
        return subprocess.run(
            ["launchctl", "print", f"gui/{os.getuid()}/{config.BUNDLE_ID}"],
            capture_output=True).returncode == 0
    except OSError:
        return False


# ------------------------------------------------------------------ 命令
def cmd_status(args) -> int:
    st = store()
    cfg = config.cached()
    pid = daemon.read_pid()
    running = daemon.is_running()
    print(f"{config.APP_NAME} {config.APP_VERSION}")
    print(f"  守护进程 : {'运行中 pid=' + str(pid) if running else '未运行'}"
          f"{'（launchd 托管）' if launchd_loaded() else ''}")
    print(f"  数据目录 : {config.SUPPORT_DIR}")
    print(f"  控制台   : http://{cfg.get('host')}:{st.meta_get('web_port') or cfg.get('port')}")
    print(f"  模式     : {'演练 dry-run' if cfg.get('dry_run') else '实弹'}"
          f" | 自动导入 {'开' if cfg.get('auto_import') else '关'}"
          f" | 并发 {cfg.get('max_concurrent')}")
    acc = quota.auth_account()
    print(f"  账号     : {acc.get('email') or '?'} ({acc.get('account_id', '')[:12]}…)")

    q = quota.QuotaClient(store=st).fetch()
    print("\n额度")
    if q.get("error") and not q.get("primary"):
        print(f"  ⚠ {q['error']}")
    for key, label in (("primary", "5 小时窗口"), ("secondary", "每周窗口")):
        w = q.get(key) or {}
        if not w:
            continue
        left = 100 - float(w.get("used_percent") or 0)
        reset = int(w.get("reset_at") or 0)
        print(f"  {label}: 已用 {w.get('used_percent')}% 剩余 {left:.0f}% "
              f"| 恢复 {fmt_ts(reset)}（{fmt_left(reset - time.time())}）")
    blocked = quota.QuotaClient.blocked_until(q)
    print(f"  状态     : {'额度耗尽，等待中' if blocked > time.time() else '可用'}"
          f" | 来源 {q.get('source')}")

    rows = st.tasks()
    counts = {}
    for t in rows:
        counts[t["state"]] = counts.get(t["state"], 0) + 1
    print(f"\n任务队列（{len(rows)}）: " +
          ("  ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "空"))
    if rows:
        print(table([[t["id"], t["state"], t["priority"], t["attempts"],
                      (t.get("title") or t["thread_id"])[:34],
                      fmt_left(int(t["next_action_at"]) - time.time())
                      if t["state"] in ("waiting_quota", "pending") else "-"]
                     for t in rows[:15]],
                    ["ID", "状态", "优先", "轮次", "会话", "倒计时"]))
    st.close()
    return 0


def cmd_quota(args) -> int:
    st = store()
    q = quota.QuotaClient(store=st).fetch(force=args.force)
    if args.json:
        print(json.dumps(q, ensure_ascii=False, indent=2))
    else:
        now = int(time.time())
        print(f"来源 {q.get('source')}  抓取 {fmt_ts(q.get('fetched_at'))} "
              f"套餐 {q.get('plan_type')}")
        for key, label in (("primary", "5h"), ("secondary", "weekly")):
            w = q.get(key) or {}
            if w:
                print(f"  {label:6s} used={w.get('used_percent')}% "
                      f"window={w.get('window_seconds')}s "
                      f"reset_at={fmt_ts(w.get('reset_at'))} "
                      f"({fmt_left(int(w.get('reset_at') or now) - now)})")
        print(f"  exhausted={q.get('exhausted')} "
              f"blocking={q.get('blocking_window')} "
              f"credits={q.get('credits')}")
    st.close()
    return 0


def cmd_tasks(args) -> int:
    st = store()
    rows = st.tasks([args.state] if args.state else None)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        from cap import detect as _d
        titles = _d.thread_titles()
        def _label(t):
            tid = str(t.get("thread_id") or "")
            ti = str(t.get("title") or "") or titles.get(tid, "")
            if not ti or ti.startswith(tid[:8]) or ti == tid:
                return "会话 " + tid[:8]
            return ti
        print(table([[t["id"], t["state"], t["priority"], f"{t['attempts']}/{t['max_rounds']}",
                      _label(t)[:36],
                      (t.get("note") or "")[:24], fmt_ts(t.get("updated_at"))]
                     for t in rows],
                    ["ID", "状态", "优先", "轮次", "会话", "备注", "更新"]))
    st.close()
    return 0


def cmd_detect(args) -> int:
    st = store()
    cands = detect.detect_all()
    if args.json:
        print(json.dumps(cands, ensure_ascii=False, indent=2))
    else:
        rows = []
        for c in cands:
            t = st.task_by_thread(c["thread_id"])
            rows.append([c["thread_id"][:8], c["source"], c["turn_id"][:8],
                         (t or {}).get("state") or "-",
                         (c.get("title") or "")[:34],
                         fmt_ts(c.get("failed_at"))])
        print(f"检测到 {len(cands)} 个额度中断会话")
        print(table(rows, ["线程", "来源", "Turn", "队列", "标题", "中断时间"]))
    st.close()
    return 0


def cmd_import(args) -> int:
    st = store()
    acc = quota.auth_account().get("account_id", "")
    cands = detect.detect_all()
    if args.thread:
        cands = [c for c in cands if c["thread_id"].startswith(args.thread)]
    elif not args.all:
        lookback = int(config.get("import_lookback_s") or 0)
        cands = [c for c in cands
                 if not lookback or time.time() - float(c.get("failed_at") or 0) <= lookback]
    added, skipped = 0, 0
    for c in cands:
        if st.enroll_interruption(c, acc, args.priority, args.max_rounds):
            added += 1
        else:
            skipped += 1
    st.event(f"导入 {added} 个任务，跳过 {skipped} 个", kind="task_import", level="info")
    print(f"已导入 {added} 个，跳过 {skipped} 个（已在队列中）")
    st.close()
    return 0


def cmd_add(args) -> int:
    st = store()
    tid = args.thread_id
    latest = detect.latest_turn(tid)
    if not latest:
        print("找不到该会话的 turn", file=sys.stderr)
        return 1
    acc = quota.auth_account().get("account_id", "")
    row = st.upsert_task(tid, title=args.title or "", priority=args.priority,
                         max_rounds=args.max_rounds, last_turn_id=latest["turn_id"],
                         state="pending", next_action_at=0, note="手动加入",
                         account_id=acc)
    st.event("手动加入队列", kind="task_add", level="info", task_id=row["id"],
             thread_id=tid)
    print(f"已加入任务 #{row['id']}（{tid[:8]}，待续 turn {latest['turn_id'][:8]}）")
    st.close()
    return 0


def cmd_action(args, action: str) -> int:
    st = store()
    t = st.task(int(args.task_id))
    if not t:
        print("任务不存在", file=sys.stderr)
        return 1
    if action == "retry":
        from cap.scheduler import Scheduler
        Scheduler(st).nudge(t["id"])
        print(f"任务 #{t['id']} → {st.task(t['id'])['state']}")
        st.close()
        return 0
    patch = {"pause": {"state": "paused", "note": "已暂停"},
             "resume": {"state": "pending", "next_action_at": 0, "note": "已恢复调度"},
             "cancel": {"state": "done", "next_action_at": 0, "note": "已取消"},
             "done": {"state": "done", "next_action_at": 0, "note": "人工标记完成"},
             }[action]
    st.update_task(t["id"], **patch)
    st.event(f"CLI {action}", kind=f"task_{action}", level="info",
             task_id=t["id"], thread_id=t["thread_id"])
    print(f"任务 #{t['id']} → {patch['state']}")
    st.close()
    return 0


def cmd_priority(args) -> int:
    st = store()
    st.update_task(int(args.task_id), priority=args.value)
    st.event(f"优先级 {args.value}", kind="task_priority", level="info",
             task_id=int(args.task_id))
    print(f"任务 #{args.task_id} 优先级 → {args.value}")
    st.close()
    return 0


def cmd_once(args) -> int:
    from cap.runtime import Runtime
    st = store()
    rt = Runtime(st, dry_run=args.dry_run, warm=False)
    rt.dispatch_tick()
    print(json.dumps({"quota": rt.quota_view(), "tasks": rt.tasks_view()},
                     ensure_ascii=False, indent=2))
    rt.stop()
    st.close()
    return 0


# ------------------------------------------------------------------ launchd
def plist_content() -> str:
    import plistlib
    env = {"PYTHONPATH": str(ROOT)}
    try:
        previous = plistlib.loads(PLIST.read_bytes()).get("EnvironmentVariables", {})
    except (OSError, ValueError, plistlib.InvalidFileException):
        previous = {}
    for key in ("CODEX_HOME", "CODEX_BIN"):
        if os.environ.get(key):
            env[key] = str(pathlib.Path(os.environ[key]).expanduser().resolve())
        elif isinstance(previous.get(key), str) and previous[key]:
            # Finder upgrades have no shell environment.
            env[key] = previous[key]
    plist = {
        "Label": config.BUNDLE_ID,
        "ProgramArguments": [PY, "-m", "cap.daemon"],
        "WorkingDirectory": str(ROOT),
        "EnvironmentVariables": env,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ProcessType": "Background",
        "StandardOutPath": str(config.SUPPORT_DIR / "launchd.out.log"),
        "StandardErrorPath": str(config.SUPPORT_DIR / "launchd.err.log"),
    }
    return plistlib.dumps(plist).decode("utf-8")


def cmd_install(args) -> int:
    config.ensure_dirs()
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    label = f"{domain}/{config.BUNDLE_ID}"
    if launchd_loaded():
        subprocess.run(["launchctl", "bootout", label], capture_output=True)
        for _ in range(100):
            if not launchd_loaded() and not daemon.is_running():
                break
            time.sleep(.2)
    temp = PLIST.with_suffix(".new")
    temp.write_text(plist_content(), "utf-8")
    temp.replace(PLIST)
    subprocess.run(["launchctl", "enable", label], capture_output=True)
    # launchd can acknowledge bootout before releasing its service registration.
    for _ in range(20):
        r = subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)],
                           capture_output=True, text=True)
        if r.returncode == 0:
            break
        time.sleep(.5)
    if r.returncode != 0:
        print(f"bootstrap 失败：{r.stderr.strip()}", file=sys.stderr)
        return 1
    subprocess.run(["launchctl", "enable", f"gui/{os.getuid()}/{config.BUNDLE_ID}"],
                   capture_output=True)
    print("已加载 LaunchAgent（开机自启 + 崩溃自动重启）")
    time.sleep(1.5)
    print(f"进程状态：{'运行中 pid=' + str(daemon.read_pid()) if daemon.is_running() else '未运行，查看 logs'}")
    port = store().meta_get("web_port") or config.get("port")
    print(f"控制台：http://127.0.0.1:{port}")
    return 0


def cmd_setup(args) -> int:
    """首次适配：把「这台电脑」的实际情况写进配置，装 LaunchAgent，能建 App 就建。"""
    import platform
    ok = True
    if sys.platform == "darwin" and subprocess.run(
        ["/usr/sbin/sysctl", "-in", "hw.optional.arm64"], capture_output=True, text=True
    ).stdout.strip() != "1":
        print("此版本需要搭载 Apple 芯片（M 系列）的 Mac。", file=sys.stderr)
        return 1
    print("CodexAutoPilot 首次适配\n" + "─" * 46)

    def row(label, value, good=True):
        nonlocal ok
        if not good:
            ok = False
        print(f"  {'✔' if good else '✘'} {label:<14} {value}")

    row("系统", f"{platform.system()} {platform.mac_ver()[0]} / {platform.machine()}",
        platform.system() == "Darwin")
    row("Python", platform.python_version(), sys.version_info >= (3, 10))
    row("项目目录", str(ROOT), ROOT.exists())

    # Codex 在哪
    import importlib
    adapter = importlib.import_module("cap.codex_adapter")
    codex_bin = adapter.find_codex()
    if codex_bin:
        if "/ChatGPT.app/" in codex_bin or "/Codex.app/" in codex_bin:
            row("Codex", "ChatGPT 桌面端内置 CLI")
        else:
            row("Codex", codex_bin)
    else:
        row("Codex", "未找到（装 ChatGPT 桌面端或 codex CLI 后自动接管）", False)
    cfg = config.load()
    if codex_bin and cfg.get("codex_bin") != codex_bin:
        config.set_value("codex_bin", codex_bin)

    # 登录凭证
    auth = config.CODEX_HOME / "auth.json"
    row("CODEX_HOME", str(config.CODEX_HOME), config.CODEX_HOME.exists())
    row("登录凭证", "auth.json 可读" if auth.is_file() else "缺少 auth.json（先在 ChatGPT/codex 里登录）",
        auth.is_file())

    # 额度能不能读到
    snap = quota.QuotaClient().fetch()
    src = snap.get("source") or "-"
    if snap.get("primary"):
        pct = (snap["primary"] or {}).get("used_percent")
        row("额度接口", f"可用（{src}）5h 已用 {pct}%", True)
    else:
        row("额度接口", f"读不到（{src}）", False)

    # 端口：守护进程已经在跑就用它实际的端口，否则挑一个空闲的
    live_port = store().meta_get("web_port") if daemon.is_running() else None
    want = int(live_port or cfg.get("port") or 8787)
    import socket as _s
    port = want
    if live_port:
        row("控制台端口", f"127.0.0.1:{port}（守护进程正在使用）")
        want = -1
    for cand in range(want, want + 12) if not live_port else ():
        with _s.socket(_s.AF_INET, _s.SOCK_STREAM) as sk:
            sk.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
            try:
                sk.bind(("127.0.0.1", cand))
                port = cand
                break
            except OSError:
                continue
    if want > 0:
        if port != want:
            config.set_value("port", port)
        row("控制台端口", f"127.0.0.1:{port}")

    # 桌面 App
    swiftc = "/usr/bin/swiftc"
    if os.path.exists(swiftc):
        print("  · 正在构建桌面 App（首次约 20s）…")
        r = subprocess.run([str(ROOT / "app" / "build-app.sh")], capture_output=True, text=True)
        app = pathlib.Path.home() / "Desktop" / "CodexAutoPilot.app"
        row("桌面 App", str(app) if app.exists() else "构建失败，可用浏览器打开控制台",
            app.exists())
        if r.returncode != 0:
            print("    " + (r.stderr or r.stdout).strip().splitlines()[-1][:120])
    else:
        row("桌面 App", "缺 Xcode 命令行工具，跳过（用浏览器打开控制台）", True)

    # LaunchAgent
    cmd_install(argparse.Namespace())
    loaded = launchd_loaded()
    row("开机自启", "LaunchAgent 已加载（登录即启动）" if loaded else "加载失败，可重试 ./bin/cap install",
        loaded)
    row("守护进程", f"运行中 pid={daemon.read_pid()}" if daemon.is_running() else "未运行",
        daemon.is_running())

    print("─" * 46)
    print("接下来：")
    print(f"  1. 打开控制台：open http://127.0.0.1:{port}  或双击桌面 CodexAutoPilot.app")
    print("  2. 点右上「开始」开启自动续跑；不想自动就保持停止，用 ./bin/cap once 手动跑一轮")
    print("  3. 只想让某些会话被接管：./bin/cap add <thread_id>，其余不要导入")
    print("\n配置写在：" + str(config.CONFIG_PATH) + "（改完 ./bin/cap daemon restart）")
    return 0 if ok else 1


def cmd_uninstall(args) -> int:
    if launchd_loaded():
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{config.BUNDLE_ID}"],
                       capture_output=True)
    if PLIST.exists():
        PLIST.unlink()
    print("已卸载 LaunchAgent（数据保留在数据目录）")
    return 0


def cmd_daemon(args) -> int:
    act = args.action
    if act == "status":
        print(f"{'运行中' if daemon.is_running() else '未运行'} pid={daemon.read_pid()} "
              f"launchd={'已加载' if launchd_loaded() else '未加载'}")
        return 0
    if act in ("start", "restart"):
        if daemon.is_running() and act == "start":
            print(f"已在运行 pid={daemon.read_pid()}")
            return 0
        if act == "restart" and daemon.is_running():
            cmd_daemon(argparse.Namespace(action="stop"))
        if PLIST.exists():
            if launchd_loaded():
                # timeout：launchctl 在服务状态异常时会挂住，不能把调用方一起拖死
                try:
                    subprocess.run(["launchctl", "kickstart", "-k",
                                    f"gui/{os.getuid()}/{config.BUNDLE_ID}"],
                                   capture_output=True, timeout=15)
                except subprocess.TimeoutExpired:
                    print("launchctl kickstart 超时，改为直接拉起")
            if not daemon.is_running() and not launchd_loaded():
                cmd_install(argparse.Namespace())
        else:
            config.ensure_dirs()
            with open(config.LOG_PATH, "ab") as lf:
                subprocess.Popen([PY, "-m", "cap.daemon"], cwd=str(ROOT),
                                 stdout=lf, stderr=lf, start_new_session=True,
                                 env={**os.environ, "PYTHONPATH": str(ROOT)})
        # 轮询而不是死等固定时长：进程真起来了立刻返回（也给 App 端调用留出余地）
        for _ in range(24):
            if daemon.is_running():
                break
            time.sleep(0.25)
        ok = daemon.is_running()
        print(f"{'启动成功 pid=' + str(daemon.read_pid()) if ok else '启动失败，运行 bin/cap logs 看原因'}")
        return 0 if ok else 1
    if act == "ui":
        app = pathlib.Path.home() / "Desktop" / "CodexAutoPilot.app"
        if not app.exists():
            print("没找到桌面 App，先构建：./app/build-app.sh")
            return 1
        subprocess.run(["open", str(app)], check=False)
        print(f"已打开 {app}")
        return 0
    if act == "stop":
        if launchd_loaded():
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{config.BUNDLE_ID}"],
                           capture_output=True)
        pid = daemon.read_pid()
        if pid and daemon.is_running():
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            for _ in range(40):
                if not daemon.is_running():
                    break
                time.sleep(0.2)
            if daemon.is_running():
                print(f"优雅退出超时，强制结束 pid={pid}")
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                time.sleep(0.5)
        print("已停止" if not daemon.is_running() else f"仍在运行，可 kill -9 {pid}")
        return 0
    return 1


def cmd_logs(args) -> int:
    if not config.LOG_PATH.exists():
        print("暂无日志")
        return 0
    lines = config.LOG_PATH.read_text("utf-8", errors="replace").splitlines()
    print("\n".join(lines[-args.n:]))
    return 0


def cmd_doctor(args) -> int:
    checks = []
    checks.append(("Python ≥ 3.10", sys.version_info >= (3, 10), sys.version.split()[0]))
    checks.append(("CODEX_HOME 存在", config.CODEX_HOME.exists(), str(config.CODEX_HOME)))
    auth = config.CODEX_HOME / "auth.json"
    checks.append(("auth.json 可读", auth.is_file(), str(auth)))
    if auth.is_file():
        import base64
        try:
            payload = json.loads(auth.read_text("utf-8"))
            tok = (payload.get("tokens") or {})
            claims = json.loads(base64.urlsafe_b64decode(tok["access_token"].split(".")[1] + "=="))
            left = int(claims.get("exp", 0) - time.time())
            checks.append(("access_token 有效", left > 0, f"{left // 3600}h{left % 3600 // 60}m 剩余"))
            # 有的 token 把 scopes 放在 scp/scopes/scope 里（字符串或数组），
            # 直接全量匹配最稳，别只认一个字段名。
            has_offline = "offline_access" in json.dumps(claims, ensure_ascii=False)
            checks.append(("含 offline_access", has_offline,
                           "可自动刷新" if has_offline else "需手动重新登录"))
        except Exception as e:  # noqa: BLE001
            checks.append(("token 解析", False, f"{type(e).__name__}: {e}"))
    checks.append(("会话历史可读", detect.available(), "Codex 状态库或带轮次标识的会话记录"))
    checks.append(("额度接口", bool(quota.QuotaClient().fetch().get("primary")), "官方 wham/usage"))
    codex_bin = __import__("cap.codex_adapter", fromlist=["x"]).find_codex()
    checks.append(("codex 可执行", bool(codex_bin),
                   codex_bin or "未安装：装 Codex 桌面端/CLI 后自动接管续跑"))
    if os.name != "nt":
        checks.append(("LaunchAgent", PLIST.exists(), str(PLIST)))
    checks.append(("守护进程", daemon.is_running(), f"pid={daemon.read_pid()}"))
    for name, ok, detail in checks:
        print(f"{'✓' if ok else '✗'} {name:22s} {detail}")
    return 0 if all(c[1] for c in checks[:6]) else 0


def cmd_config(args) -> int:
    cfg = config.load()
    if args.action == "set":
        if args.key not in config.DEFAULTS:
            print(f"未知键 {args.key}；可用：{', '.join(sorted(config.DEFAULTS))}",
                  file=sys.stderr)
            return 1
        if args.key in config.HARD_RULES:
            print("该键是硬性红线，不可修改", file=sys.stderr)
            return 1
        cur = config.DEFAULTS[args.key]
        val = args.value
        if isinstance(cur, bool):
            val = str(val).lower() in ("1", "true", "yes", "on")
        elif isinstance(cur, int):
            val = int(val)
        elif isinstance(cur, float):
            val = float(val)
        cfg[args.key] = val
        config.save(cfg)
        print(f"{args.key} = {val}")
        return 0
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def cmd_serve(args) -> int:
    return daemon.main(["--port", str(args.port)] if args.port else [])


# ------------------------------------------------------------------ main
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cap", description="CodexAutoPilot 控制台")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="总览").set_defaults(func=cmd_status)

    p = sub.add_parser("quota", help="额度")
    p.add_argument("--json", action="store_true")
    p.add_argument("--force", action="store_true", help="绕过缓存")
    p.set_defaults(func=cmd_quota)

    p = sub.add_parser("tasks", help="任务队列")
    p.add_argument("--state")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_tasks)

    p = sub.add_parser("detect", help="检测额度中断会话")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_detect)

    p = sub.add_parser("import", help="导入额度中断会话")
    p.add_argument("--all", action="store_true")
    p.add_argument("--thread")
    p.add_argument("-p", "--priority", type=int, default=5)
    p.add_argument("--max-rounds", type=int, default=config.DEFAULTS["max_rounds_default"])
    p.set_defaults(func=cmd_import)

    p = sub.add_parser("add", help="手动加入会话")
    p.add_argument("thread_id")
    p.add_argument("-p", "--priority", type=int, default=5)
    p.add_argument("--max-rounds", type=int, default=config.DEFAULTS["max_rounds_default"])
    p.add_argument("--title", default="")
    p.set_defaults(func=cmd_add)

    for name, helptext in (("pause", "暂停"), ("resume", "恢复调度"),
                           ("cancel", "取消"), ("done", "标记完成"),
                           ("retry", "立即重试")):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("task_id")
        p.set_defaults(func=lambda a, _n=name: cmd_action(a, _n))

    p = sub.add_parser("priority", help="调整优先级")
    p.add_argument("task_id")
    p.add_argument("value", type=int)
    p.set_defaults(func=cmd_priority)

    p = sub.add_parser("once", help="前台跑一轮调度")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_once)

    p = sub.add_parser("daemon", help="守护进程")
    p.add_argument("action", choices=["start", "stop", "restart", "status", "ui"])
    p.set_defaults(func=cmd_daemon)

    p = sub.add_parser("ui", help="打开桌面 App（等于 open ~/Desktop/CodexAutoPilot.app）")
    p.set_defaults(func=lambda a: cmd_daemon(argparse.Namespace(action="ui")))
    p = sub.add_parser("setup", help="首次适配：探测 Codex/Python/端口，装自启，建桌面 App")
    p.set_defaults(func=cmd_setup)
    p = sub.add_parser("rm", help="从队列删除任务（可 --done 批量清）")
    p.add_argument("ids", nargs="*", type=int)
    p.add_argument("--done", dest="all_done", action="store_true", help="清掉所有已完成/失败的")
    p.set_defaults(func=cmd_rm)
    p = sub.add_parser("install", help="安装 launchd 开机自启")
    p.set_defaults(func=cmd_install)
    p = sub.add_parser("uninstall", help="卸载 launchd")
    p.set_defaults(func=cmd_uninstall)

    p = sub.add_parser("serve", help="前台运行守护进程 + 控制台")
    p.add_argument("--port", type=int)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("logs", help="看日志")
    p.add_argument("-n", type=int, default=40)
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("doctor", help="自检")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("config", help="读/改配置")
    p.add_argument("action", nargs="?", default="show", choices=["show", "set"])
    p.add_argument("key", nargs="?")
    p.add_argument("value", nargs="?")
    p.set_defaults(func=cmd_config)
    return ap


def cmd_rm(args) -> int:
    """从队列里彻底删掉任务（不动 Codex 会话本身）。"""
    st = store()
    ids = [int(x) for x in (args.ids or [])]
    if args.all_done:
        ids += [int(t["id"]) for t in st.tasks(["done", "failed"])]
    if not ids:
        print("用法：./bin/cap rm <ID> [ID...]   或   ./bin/cap rm --done   （清掉已完成/失败的）",
              file=sys.stderr)
        return 2
    n = 0
    for tid in ids:
        t = st.task(tid)
        if not t:
            print(f"#{tid} 不存在，跳过")
            continue
        st.delete_task(tid)
        print(f"已删除 #{tid} {(t.get('title') or '')[:40]}")
        n += 1
    print(f"共删除 {n} 个任务（Codex 里的会话没有动）")
    return 0


def main(argv=None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if os.name == "nt" and args.cmd in {"setup", "install", "uninstall", "daemon", "ui"}:
        entry = ROOT / "desktop.py"
        if not entry.is_file():
            print("请先使用 Windows 安装包中的 Install.cmd。", file=sys.stderr)
            return 1
        action = getattr(args, "action", args.cmd)
        if action == "status":
            print("运行中" if daemon.is_running() else "已停止")
            return 0
        if action == "restart":
            subprocess.run([PY, str(entry), "stop"], check=True)
            action = "start"
        action = {"setup": "install", "ui": "open"}.get(action, action)
        return subprocess.call([PY, str(entry), action])
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

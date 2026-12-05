"""守护进程主体：单实例锁、日志、防休眠、内嵌 Web 控制台、调度循环。

启动：python3 -m cap.daemon [--no-web] [--dry-run]
停止：kill $(cat "$SUPPORT_DIR/daemon.pid")   或  bin/cap daemon stop
"""
from __future__ import annotations

import argparse
from .locking import try_lock
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Optional

from . import api, config, detect, quota
from .runtime import Runtime
from .store import Store

log = logging.getLogger("cap.daemon")


# ---------------------------------------------------------------- 基础设施
def setup_logging(verbose: bool = False) -> None:
    config.ensure_dirs()
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(
        config.LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stderr and (sys.stderr.isatty() or verbose):
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        root.addHandler(sh)


class PidLock:
    """单实例：flock 一个 pid 文件，进程退出自动释放。"""

    def __init__(self, path=None) -> None:
        self.path = path or config.PID_PATH
        self.fh = None

    def acquire(self) -> bool:
        config.ensure_dirs()
        self.fh = open(self.path, "a+")
        if not try_lock(self.fh):
            self.fh.close()
            self.fh = None
            return False
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(str(os.getpid()))
        self.fh.flush()
        return True

    def release(self) -> None:
        if not self.fh:
            return
        try:
            self.fh.seek(0)
            self.fh.truncate()
        finally:
            self.fh.close()
            self.fh = None


def read_pid() -> Optional[int]:
    try:
        raw = config.PID_PATH.read_text("utf-8").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


def is_running() -> bool:
    pid = read_pid()
    if not pid:
        return False
    if os.name == "nt":
        with config.PID_PATH.open("r+b") as handle:
            return not try_lock(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class Sleeper:
    """caffeinate 守着本进程 PID，进程退出即自动结束；不改系统电源设置。"""

    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None

    def start(self) -> None:
        if sys.platform != "darwin" or not config.get("prevent_sleep"):
            return
        try:
            self.proc = subprocess.Popen(
                ["/usr/bin/caffeinate", "-dims", "-w", str(os.getpid())],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log.info("已启用防休眠（caffeinate pid=%s）", self.proc.pid)
        except OSError as e:
            log.warning("caffeinate 启动失败：%s", e)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass
        self.proc = None


# ---------------------------------------------------------------- 自动导入
def auto_import_loop(store: Store, stop: threading.Event) -> None:
    """按 detect_interval_s 扫描本机额度中断记录，自动入队（默认关闭）。"""
    while True:
        # 先扫一次再睡：否则首次自动导入要等满 detect_interval_s（默认 120s），
        # 用户会以为「自动识别」没生效。
        scan_once_immediately = True
        if not config.get("auto_import"):
            if stop.wait(float(config.get("detect_interval_s") or 120)):
                return
            continue
        try:
            acc = quota.auth_account().get("account_id", "")
            added = 0
            lookback = int(config.get("import_lookback_s") or 0)
            now = time.time()
            for c in detect.detect_all():
                if lookback and (now - float(c.get("failed_at") or 0)) > lookback:
                    continue  # 陈旧中断不自动唤醒
                if store.task_by_thread(c["thread_id"]):
                    continue
                store.upsert_task(
                    c["thread_id"], title=c.get("title") or "", cwd=c.get("cwd") or "",
                    priority=int(config.get("default_priority") or 5),
                    max_rounds=int(config.get("max_rounds_default") or 12),
                    last_turn_id=c["turn_id"], state="pending", next_action_at=0,
                    note="自动导入（检测到额度中断）", account_id=acc)
                added += 1
            if added:
                store.event(f"自动导入 {added} 个额度中断任务", kind="task_import",
                            level="info")
        except Exception as e:  # noqa: BLE001
            log.warning("自动导入失败：%s: %s", type(e).__name__, e)
        finally:
            scan_once_immediately = False
        if stop.wait(float(config.get("detect_interval_s") or 120)):
            return


# ---------------------------------------------------------------- 主流程
def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="capd", description="CodexAutoPilot 守护进程")
    ap.add_argument("--no-web", action="store_true", help="不启动 Web 控制台")
    ap.add_argument("--dry-run", action="store_true", help="演练模式：绝不真正发送续跑")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    setup_logging(args.verbose)
    lock = PidLock()
    if not lock.acquire():
        log.error("已有实例在运行（pid=%s），本次退出", read_pid())
        return 2

    store = Store(config.DB_PATH)
    runtime = Runtime(store, dry_run=args.dry_run)
    if args.dry_run:
        store.event("守护进程以演练模式启动（不发送任何续跑）", kind="daemon", level="warn")
    store.meta_set("last_start", str(int(time.time())))
    store.meta_set("pid", str(os.getpid()))
    store.event(f"守护进程启动 pid={os.getpid()} dry_run={args.dry_run}",
                kind="daemon", level="info")
    log.info("CodexAutoPilot %s 启动，数据目录 %s", config.APP_VERSION, config.SUPPORT_DIR)

    sleeper = Sleeper()
    sleeper.start()

    stop_evt = threading.Event()
    httpd = None
    threads: list = []

    if not args.no_web:
        try:
            httpd, port = api.serve(runtime, store, port=args.port)
            t = threading.Thread(target=httpd.serve_forever, name="cap-web", daemon=True)
            t.start()
            threads.append(t)
            store.meta_set("web_port", str(port))
            port_file = config.SUPPORT_DIR / "web-port"
            tmp = port_file.with_suffix(".tmp")
            tmp.write_text(str(port), encoding="ascii")
            os.replace(tmp, port_file)
            store.event(f"Web 控制台 http://127.0.0.1:{port}", kind="daemon", level="info")
            if sys.stdout:
                print(f"控制台: http://127.0.0.1:{port}", flush=True)
        except Exception as e:  # noqa: BLE001
            # 端口被占通常是上一个实例还没退干净：这里必须退出，否则会留下
            # 一个「进程活着但没界面」的僵尸，App 端探活永远失败。
            log.error("Web 控制台启动失败：%s", e)
            log.error("端口 %s 可能被其他进程占用，本次退出以便重启", args.port or config.get("port"))
            store.event(f"Web 控制台启动失败，退出：{e}", kind="daemon", level="error")
            sleeper.stop()
            store.close()
            lock.release()
            return 2

    t_import = threading.Thread(target=auto_import_loop, args=(store, stop_evt),
                                name="cap-import", daemon=True)
    t_import.start()
    threads.append(t_import)

    stopping = threading.Event()

    def _shutdown(signum, _frame) -> None:
        # 信号处理里只做「打旗标」这类最轻的动作：真正收尾放到主流程，
        # 否则一旦某处（DB 锁 / 子进程 / socket）阻塞，进程就永久卡住。
        if stopping.is_set():
            return
        stopping.set()
        log.info("收到信号 %s，准备退出", signum)
        stop_evt.set()
        # 兜底：8s 内没退干净就硬退，绝不把端口和 pid 锁留给下一个实例
        watchdog = threading.Timer(8.0, lambda: os._exit(0))
        watchdog.daemon = True
        watchdog.start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):
            pass

    t_sched = threading.Thread(target=runtime.loop, name="cap-scheduler", daemon=True)
    t_sched.start()
    threads.append(t_sched)

    try:
        while t_sched.is_alive() and not stopping.is_set():
            stop_file = config.SUPPORT_DIR / "stop-request"
            try:
                if stop_file.read_text(encoding="ascii") == str(os.getpid()):
                    stop_file.unlink()
                    _shutdown(None, None)
            except FileNotFoundError:
                pass
            t_sched.join(timeout=1.0)
    except KeyboardInterrupt:
        _shutdown(signal.SIGINT, None)

    # 收尾：每一步都带超时，任何一步卡住都不会拖死进程
    try:
        runtime.stop()
    except Exception as e:  # noqa: BLE001
        log.warning("停止运行时出错：%s: %s", type(e).__name__, e)
    sleeper.stop()
    if httpd:
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
    store.event("守护进程退出", kind="daemon", level="info")
    store.meta_set("last_exit", str(int(time.time())))
    store.close()
    lock.release()
    log.info("已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

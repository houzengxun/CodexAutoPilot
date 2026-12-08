"""使用指定会话 ID，通过 Codex CLI、app-server 或本地 IPC 续跑。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import platform
import queue
import re
import shutil
import socket
import stat
import sys
import subprocess
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from . import config

APP_NAMES = ("ChatGPT.app", "Codex.app")
APP_SEARCH_ROOTS = (
    Path("/Applications"),
    config.HOME / "Applications",
    config.HOME / "Desktop",
    config.HOME / "Downloads",
)
MAC_CLI_PATHS = (
    "Contents/Resources/codex-cli/bin/codex",
    "Contents/Resources/codex",
)
CANDIDATE_BIN = (
    Path("/opt/homebrew/bin/codex"),
    Path("/usr/local/bin/codex"),
    config.HOME / ".local/bin/codex",
    config.HOME / ".bun/bin/codex",
)

_app_bin_cache: Dict[str, Any] = {"path": None, "at": 0.0}


def _executable(path) -> bool:
    return bool(path and os.path.isfile(path) and os.access(path, os.X_OK))


def _mac_bundles():
    for root in APP_SEARCH_ROOTS:
        for name in APP_NAMES:
            yield Path(root) / name
    # Spotlight can find apps installed outside the standard locations.
    for name in APP_NAMES:
        try:
            result = subprocess.run(["/usr/bin/mdfind", "-name", name],
                                    capture_output=True, encoding="utf-8", errors="replace",
                                    timeout=8)
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in result.stdout.splitlines():
            app = Path(line)
            if app.name == name:
                yield app


def find_bundled_codex() -> Optional[str]:
    now = time.monotonic()
    cached = _app_bin_cache["path"]
    if now - _app_bin_cache["at"] < 60 and _app_bin_cache["at"] and (not cached or _executable(cached)):
        return cached
    for app in _mac_bundles():
        for relative in MAC_CLI_PATHS:
            candidate = app / relative
            if _executable(candidate):
                _app_bin_cache.update(path=str(candidate), at=now)
                return str(candidate)
    _app_bin_cache.update(path=None, at=now)
    return None


BUSY_RE = re.compile(r"already has an active writer|thread-store conflict|already open in another", re.I)
# 多代理 v2 的子会话：协议层明确禁止借父会话 resume，重试没有意义
SUBAGENT_RE = re.compile(r"multi-agent v2 sub-agent|resume the parent first", re.I)


def is_subagent_thread(text: str) -> bool:
    return bool(text and SUBAGENT_RE.search(text))


def is_busy_error(text: str) -> bool:
    """会话正被 ChatGPT 桌面端/另一个 codex 进程占用 —— 不是失败，是排队。"""
    return bool(text and BUSY_RE.search(text))


class Result:
    __slots__ = ("ok", "executor", "turn_id", "message", "detail")

    def __init__(self, ok: bool, executor: str, turn_id: str = "",
                 message: str = "", detail: Optional[Dict[str, Any]] = None) -> None:
        self.ok = ok
        self.executor = executor
        self.turn_id = turn_id
        self.message = message
        self.detail = detail or {}

    def as_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "executor": self.executor, "turn_id": self.turn_id,
                "message": self.message, "detail": self.detail}


def _npm_binary(package: Path, windows: bool) -> Optional[str]:
    # npm may nest its platform-specific optional dependency or hoist it next
    # to @openai/codex. Older releases put the executable in codex/ instead of bin/.
    arch = platform.machine().lower()
    if arch not in ("amd64", "x86_64", "arm64", "aarch64"):
        return None
    targets = ("arm64", "x64") if arch in ("arm64", "aarch64") else ("x64",)
    os_name, triple_suffix, filename = (("win32", "pc-windows-msvc", "codex.exe") if windows
                                        else ("darwin", "apple-darwin", "codex"))
    for target in targets:
        platform_package = f"codex-{os_name}-{target}"
        triple = ("aarch64" if target == "arm64" else "x86_64") + "-" + triple_suffix
        for root in (package / "node_modules/@openai" / platform_package,
                     package.parent / platform_package, package):
            for layout in ("bin", "codex"):
                candidate = root / "vendor" / triple / layout / filename
                if _executable(candidate):
                    return str(candidate)
    return None


def _windows_codex() -> Optional[str]:
    found = shutil.which("codex.exe")
    if found:
        return found
    # Resolve the native binary behind npm's .cmd shim. Prefixes need not be
    # in %APPDATA%, and commands sent to Codex must not go through cmd.exe.
    shim = shutil.which("codex.cmd")
    prefixes = []
    if shim:
        prefixes.append(Path(shim).parent)
    if os.environ.get("NPM_CONFIG_PREFIX"):
        prefixes.append(Path(os.environ["NPM_CONFIG_PREFIX"]))
    prefixes.append(Path(os.environ.get("APPDATA", config.HOME)) / "npm")
    for prefix in dict.fromkeys(prefixes):
        found = _npm_binary(prefix / "node_modules/@openai/codex", windows=True)
        if found:
            return found
    aliases = Path(os.environ.get("LOCALAPPDATA", config.HOME)) / "Microsoft/WindowsApps"
    for candidate in aliases.glob("OpenAI.Codex*/codex.exe"):
        if _executable(candidate):
            return str(candidate)
    # Ask for the registered package so upgrades and custom Store volumes work.
    try:
        query = subprocess.run(["powershell.exe", "-NoProfile", "-Command",
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
            "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation"], capture_output=True,
            encoding="utf-8", errors="replace", timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for location in query.stdout.splitlines():
            if not location.strip():
                continue
            for rel in ("app/resources/codex.exe", "resources/codex.exe"):
                candidate = Path(location.strip()) / rel
                if _executable(candidate):
                    return str(candidate)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _mac_entry(candidate: str) -> str:
    # launchd may have no node on PATH even when a global npm shim exists.
    resolved = Path(candidate).resolve()
    if resolved.name == "codex.js" and resolved.parent.name == "bin":
        native = _npm_binary(resolved.parent.parent, windows=False)
        if native:
            return native
    return candidate


def find_codex() -> Optional[str]:
    for override in (config.get("codex_bin", "auto"), os.environ.get("CODEX_BIN")):
        if override and override != "auto" and _executable(override):
            return str(Path(override).absolute())
    if os.name == "nt":
        return _windows_codex()
    found = shutil.which("codex")
    if found:
        return _mac_entry(found) if sys.platform == "darwin" else found
    if sys.platform == "darwin":
        bundled = find_bundled_codex()
        if bundled:
            return bundled
    for candidate in CANDIDATE_BIN:
        if _executable(candidate):
            return _mac_entry(str(candidate)) if sys.platform == "darwin" else str(candidate)
    return None


# ── 1. app-server（官方） ───────────────────────────────────────
class AppServerExecutor:
    name = "app_server"

    def __init__(self, bin_path: str, startup_timeout: float = 25.0) -> None:
        self.bin = bin_path
        self.startup_timeout = startup_timeout
        self._proc: Optional[subprocess.Popen] = None
        self._lines: "queue.Queue[Optional[str]]" = queue.Queue()
        self._lock = threading.RLock()
        self._next_id = 0
        self._started_at = 0.0
        self.methods: Dict[str, str] = {}   # 能力名 → 实际方法名（探测后缓存）

    # -- 生命周期 --
    def available(self) -> bool:
        return _executable(self.bin)

    def _start(self) -> None:
        if self._proc and self._proc.poll() is None:
            return
        self._proc = subprocess.Popen(
            [self.bin, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            encoding="utf-8", errors="replace", bufsize=1, cwd=str(config.HOME),
        )
        self._lines = queue.Queue()

        def pump() -> None:
            assert self._proc and self._proc.stdout
            for line in self._proc.stdout:
                self._lines.put(line)
            self._lines.put(None)

        self._started_at = time.time()
        threading.Thread(target=pump, daemon=True).start()
        self._rpc("initialize", {
            "clientInfo": {"name": config.APP_NAME, "version": config.APP_VERSION,
                           "title": config.APP_NAME},
        }, timeout=self.startup_timeout, probe=False)
        try:
            self._notify("initialized", {})
        except Exception:
            pass

    def read_rate_limits_once(self, timeout: float = 12.0):
        """读一次额度就收摊：常驻 app-server 会一直占着会话锁，
        用户那边就提示「已在另一个应用中打开」。"""
        try:
            return self.read_rate_limits(timeout=timeout)
        finally:
            self.stop()

    def stop(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=5)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None

    def is_running(self) -> bool:
        return bool(self._proc and self._proc.poll() is None)

    # -- RPC 原语 --
    def _write(self, obj: Dict[str, Any]) -> None:
        if not self._proc or not self._proc.stdin:
            raise RuntimeError("app-server 未启动")
        self._proc.stdin.write(json.dumps(obj) + "\n")
        self._proc.stdin.flush()

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _rpc(self, method: str, params: Dict[str, Any], timeout: float = 30.0,
             probe: bool = True) -> Dict[str, Any]:
        with self._lock:
            self._start_if_needed(probe)
            self._next_id += 1
            rid = self._next_id
            self._write({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    line = self._lines.get(timeout=max(0.05, deadline - time.time()))
                except queue.Empty:
                    raise TimeoutError(f"{method} 超时 {timeout}s") from None
                if line is None:
                    raise RuntimeError("app-server 进程已退出")
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "id" in msg and msg["id"] == rid:
                    if "error" in msg:
                        err = msg["error"] or {}
                        code = err.get("code")
                        raise MethodError(code, str(err.get("message") or err))
                    return msg.get("result") or {}
                # 服务端通知直接丢弃（额度更新由 QuotaClient 轮询负责）
            raise TimeoutError(f"{method} 超时 {timeout}s")

    _starting = False

    def _start_if_needed(self, probe: bool) -> None:
        if self._proc and self._proc.poll() is None:
            return
        self._starting = True
        self._start()
        self._starting = False

    # -- 能力探测 --
    def _try_methods(self, capability: str, candidates: List[tuple], timeout: float = 20.0
                     ) -> Optional[Dict[str, Any]]:
        """按候选顺序试探方法名，命中后缓存。返回首次成功的 result。"""
        if capability in self.methods:
            name, params_fn = next(
                (n, p) for n, p in candidates if n == self.methods[capability])
            return self._rpc(name, params_fn, timeout=timeout)
        errors = []
        for name, params_fn in candidates:
            try:
                res = self._rpc(name, params_fn, timeout=timeout)
                self.methods[capability] = name
                return res
            except MethodError as e:
                errors.append(f"{name}: {e}")
                if not e.is_method_missing:
                    raise
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {e}")
        raise RuntimeError(f"{capability} 无可用方法：{'; '.join(errors)[:400]}")

    # -- 业务 --
    def read_rate_limits(self, timeout: float = 12.0) -> Optional[Dict[str, Any]]:
        try:
            return self._try_methods("rate_limits", [
                ("account/rateLimits/read", {}),
                ("account/rateLimits", {}),
                ("account/usage/read", {}),
            ], timeout=timeout)
        except Exception:
            return None

    def resume(self, thread_id: str, prompt: str, cwd: str = "") -> Result:
        """在原会话里追加一轮输入。绝不提升审批级别、绝不改 sandbox 策略。"""
        if not self.available():
            return Result(False, self.name, message="codex 可执行文件不存在")
        opens = [
            ("thread/resume", {"threadId": thread_id}),
            ("thread/open", {"threadId": thread_id}),
            ("thread/read", {"threadId": thread_id}),
        ]
        try:
            self._try_methods("thread_open", opens, timeout=30)
        except Exception as e:  # noqa: BLE001
            return Result(False, self.name, message=f"打开会话失败：{e}",
                          detail={"busy": isinstance(e, MethodError) and is_busy_error(str(e))})

        params = {"threadId": thread_id, "input": [], "clientUserMessageId": str(uuid.uuid4())}
        try:
            res = self._rpc("turn/start", params, timeout=30)
        except MethodError as e:
            return Result(False, self.name, message=str(e),
                          detail={"uncertain": not e.is_method_missing and e.code != -32602})
        except Exception as e:
            return Result(False, self.name, message=f"未确认送达：{e}", detail={"uncertain": True})
        turn_id = ""
        if isinstance(res, dict):
            turn_id = str(res.get("turnId") or (res.get("turn") or {}).get("id") or "")
        return Result(True, self.name, turn_id=turn_id, message="app-server 已接受续跑",
                      detail={"method": self.methods.get("turn_send", "")})


class MethodError(RuntimeError):
    def __init__(self, code: Any, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.is_method_missing = code in (-32601, "METHOD_NOT_FOUND", 404)

    @property
    def is_method_missing_flag(self) -> bool:
        return self.is_method_missing


# ── 1b. 桌面应用 IPC（官方 app 的本地套接字） ────────────────────
class IpcExecutor:
    """连接 ~/.codex/ipc/ipc.sock，向运行中的 Codex 桌面应用投递「继续本轮」。

    这是 Codex 应用自己的进程间协议，属于官方接口；但字段随版本变化，
    因此失败时静默降级到其他执行器，并把原始响应留给 doctor 诊断。
    """
    name = "ipc"

    def __init__(self) -> None:
        self.sock_path = config.CODEX_HOME / "ipc" / "ipc.sock"
        self.enabled = bool(config.get("ipc_executor", True))

    def available(self) -> bool:
        if os.name == "nt" or not self.enabled:
            return False
        try:
            st = os.stat(self.sock_path)
        except OSError:
            return False
        if st.st_uid != os.getuid():
            return False
        if not stat.S_ISSOCK(st.st_mode):
            return False
        # 存活探测：socket 文件存在 ≠ 应用在跑（退出后常留下陈旧的 socket）
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(0.4)
            s.connect(str(self.sock_path))
            s.close()
            return True
        except OSError:
            return False

    def resume(self, thread_id: str, prompt: str, cwd: str = "") -> Result:
        if not self.available():
            return Result(False, self.name, message="Codex 桌面应用未运行")
        msg_id = str(uuid.uuid4())
        frame = {"conversationId": thread_id, "turnStart": {"request": {
            "threadId": thread_id, "clientUserMessageId": msg_id, "input": []}}}
        sending = False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(8)
                sock.connect(str(self.sock_path))
                sending = True
                sock.sendall((json.dumps(frame) + "\n").encode())
        except OSError as e:
            return Result(False, self.name, message=str(e), detail={"uncertain": sending})
        return Result(True, self.name, message="已投递，等待本地 turn 确认")


# ── 2. CLI（官方） ──────────────────────────────────────────────
class CliExecutor:
    name = "cli"

    def __init__(self, bin_path: str) -> None:
        self.bin = bin_path

    def available(self) -> bool:
        return _executable(self.bin)

    def resume(self, thread_id: str, prompt: str, cwd: str = "") -> Result:
        if not self.available():
            return Result(False, self.name, message="codex 可执行文件不存在")
        cmd = [self.bin, "exec", "resume", thread_id, prompt, "--json", "--skip-git-repo-check"]
        try:
            p = subprocess.run(
                cmd, cwd=cwd or str(config.HOME), capture_output=True, encoding="utf-8", errors="replace",
                timeout=180, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            return Result(False, self.name, message="CLI 超时，等待核对", detail={"uncertain": True})
        except OSError as e:
            return Result(False, self.name, message=f"启动失败：{e}")
        if p.returncode == 0:
            turn_id = self._extract_turn(p.stdout)
            return Result(True, self.name, turn_id=turn_id,
                          message="CLI 已接受续跑",
                          detail={"cmd": " ".join(cmd[:4])})
        last = (p.stderr or p.stdout or "")[-400:]
        # 命令形态不对时才换下一种；额度错误说明命令是对的，直接返回
        if is_subagent_thread(last):
            return Result(False, "cli", message="这是多代理子会话，需先续它的父会话",
                          detail={"unsupported": True, "raw": last[-400:]})
        errors = last
        started = False
        for line in p.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind in ("turn.started", "turn.completed", "item.started", "item.completed"):
                started = True
            if kind in ("error", "turn.failed"):
                errors += "\n" + str(event.get("error") or event.get("message") or "")[-500:]
        if is_busy_error(errors) and not started:
            return Result(False, "cli", message="会话正被 ChatGPT 占用，稍后重试",
                          detail={"busy": True, "raw": last[-400:]})
        if "usage limit" in last.lower() or "usageLimitExceeded" in last:
            return Result(False, self.name, message=f"仍受限：{last}",
                          detail={"needs_wait": True})
        syntax_error = p.returncode == 2 and "Usage: " in p.stderr
        return Result(False, self.name, message=f"CLI 失败：{last}", detail={"uncertain": not syntax_error})

    def queue_if_supported(self, thread_id: str, prompt: str, cwd: str = "") -> Optional[Result]:
        """Queue only on a named UUID after an explicit, pre-delivery writer conflict."""
        try:
            if str(uuid.UUID(thread_id)) != thread_id.lower():
                return None
        except (ValueError, AttributeError):
            return None
        run_args = dict(cwd=cwd or str(config.HOME), capture_output=True, encoding="utf-8",
                        errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            help_result = subprocess.run([self.bin, "queue", "--help"], timeout=8, **run_args)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if help_result.returncode or not all(re.search(r"(?<![\w-])" + flag + r"\b", help_result.stdout)
                                             for flag in ("--thread", "--message", "--resume")):
            return None
        try:
            queued = subprocess.run([self.bin, "queue", "--thread", thread_id,
                                     "--message=" + prompt, "--resume"], timeout=30, **run_args)
        except OSError:
            return None  # Process creation failed before delivery.
        except subprocess.TimeoutExpired:
            return Result(False, "cli_queue", message="Codex 消息入队超时，等待核对",
                          detail={"uncertain": True})
        if queued.returncode:
            return Result(False, "cli_queue", message="Codex 消息入队结果未知，等待核对",
                          detail={"uncertain": True})
        detail = {"queued": True}
        confirmation = re.search(r"Queued message ([0-9a-f-]{36}) for thread ([0-9a-f-]{36})",
                                 queued.stdout, flags=re.IGNORECASE)
        if confirmation:
            if confirmation.group(2).lower() != thread_id.lower():
                return Result(False, "cli_queue", message="Codex 返回的队列会话不一致，等待核对",
                              detail={"uncertain": True})
            detail["queue_message_id"] = confirmation.group(1)
        # --resume is best effort. Even if there is no shared daemon, the
        # owning client may consume the message later. Never send a second copy.
        return Result(True, "cli_queue", message="续跑消息已加入原会话队列，等待执行", detail=detail)

    @staticmethod
    def _extract_turn(stdout: str) -> str:
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            for key in ("turn_id", "turnId", "id"):
                if isinstance(d.get(key), str) and len(d[key]) > 8:
                    return d[key]
            if isinstance(d.get("msg"), dict):
                for key in ("turn_id", "turnId"):
                    v = d["msg"].get(key)
                    if isinstance(v, str):
                        return v
        return ""


# ── 3. UI 自动化（兜底，默认关闭） ──────────────────────────────
class DryRunExecutor:
    name = "dry_run"

    def order(self):
        return [self.name]

    def available(self) -> bool:
        return True

    def resume(self, thread_id: str, prompt: str, cwd: str = "") -> Result:
        path = config.SUPPORT_DIR / "dry_run_sent.jsonl"
        rec = {"ts": int(time.time()), "thread_id": thread_id, "prompt": prompt, "cwd": cwd}
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            return Result(False, self.name, message=str(e))
        return Result(True, self.name, message="dry-run：已记录，未真正发送")


# ── 编排 ────────────────────────────────────────────────────────
class ExecutorChain:
    def __init__(self) -> None:
        self.app_server: Optional[AppServerExecutor] = None
        self.cli: Optional[CliExecutor] = None
        self.ipc = IpcExecutor()
        self.refresh()

    def refresh(self) -> None:
        binp = find_codex()
        self.bin = binp
        self.app_server = AppServerExecutor(binp) if binp else None
        self.cli = CliExecutor(binp) if binp else None

    def order(self) -> List[str]:
        prefer = str(config.get("executor", "auto")).lower()
        if prefer == "app_server":
            return ["app_server", "cli", "ipc"]
        if prefer == "cli":
            return ["cli", "app_server", "ipc"]
        return ["cli", "app_server", "ipc"]

    def resume(self, thread_id: str, prompt: str, cwd: str = "") -> Result:
        """按顺序尝试；只要有一个成功就返回。失败的会记录到 detail 里。"""
        tried: List[Dict[str, Any]] = []
        for name in self.order():
            ex = {"app_server": self.app_server, "ipc": self.ipc, "cli": self.cli}[name]
            if ex is None or not ex.available():
                tried.append({"executor": name, "skipped": "unavailable"})
                continue
            try:
                res = ex.resume(thread_id, prompt, cwd)
            except Exception as e:  # noqa: BLE001
                return Result(False, name, message=str(e), detail={"uncertain": True})
            if res.detail.get("uncertain"):
                return res
            if res.ok:
                res.detail["chain"] = tried
                if name != "app_server" and self.app_server:
                    # 别的执行器干完了，常驻进程立刻收掉，别占着会话锁
                    self.app_server.stop()
                return res
            tried.append({"executor": name, "error": res.message})
            if res.detail.get("unsupported") or is_subagent_thread(res.message):
                return Result(False, name, message="这是多代理子会话，需先续它的父会话",
                              detail={"unsupported": True, "chain": tried})
            if res.detail.get("busy") or is_busy_error(res.message):
                if res.detail.get("busy") and self.cli and self.cli.available():
                    queued = self.cli.queue_if_supported(thread_id, prompt, cwd)
                    if queued is not None:
                        queued.detail["chain"] = tried
                        return queued
                return Result(False, name, message="会话正被 ChatGPT 占用，稍后重试",
                              detail={"busy": True, "chain": tried})
            if res.detail.get("needs_wait"):
                # 官方接口明确告知仍受限 → 不再尝试其他执行器
                return Result(False, name, message=res.message,
                              detail={"needs_wait": True, "chain": tried})
        if self.app_server and self.app_server.is_running():
            # 失败路径也不留常驻进程
            self.app_server.stop()
        return Result(False, "chain", message="所有执行器均失败", detail={"chain": tried})

    def status(self) -> Dict[str, Any]:
        return {
            "codex_bin": self.bin or "",
            "executors": {
                "app_server": bool(self.app_server and self.app_server.available()),
                "ipc": self.ipc.available(),
                "cli": bool(self.cli and self.cli.available()),
                "ui": False,
                "dry_run": config.get("dry_run", False),
            },
            "order": self.order(),
        }

    def stop(self) -> None:
        if self.app_server:
            self.app_server.stop()

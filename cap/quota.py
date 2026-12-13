"""额度客户端。认证由 Codex 管理，本工具只读取现有凭证。"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import math
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from . import config

# 两个官方路径都验证可用；wham/usage 是 Codex 桌面端当前使用的路径，放前面
USAGE_URLS = [
    "https://chatgpt.com/backend-api/wham/usage",
    "https://chatgpt.com/backend-api/codex/usage",
]
USAGE_URL = USAGE_URLS[0]
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

USER_AGENT = f"{config.APP_NAME}/{config.APP_VERSION} (macOS)"

# 官方窗口定义
WINDOW_5H = 18000
WINDOW_7D = 604800


# ── 凭证 ────────────────────────────────────────────────────────
def auth_path() -> pathlib.Path:
    return config.CODEX_HOME / "auth.json"


def read_auth() -> Dict[str, Any]:
    p = auth_path()
    if not p.exists():
        raise FileNotFoundError(f"未找到 Codex 凭证：{p}")
    return json.loads(p.read_text("utf-8"))


def auth_account() -> Dict[str, str]:
    """返回 {account_id, email}；email 从 id_token 里解出来（仅本地展示）。"""
    try:
        d = read_auth()
    except Exception:
        return {"account_id": "", "email": ""}
    tok = d.get("tokens") or {}
    acc = tok.get("account_id") or ""
    email = ""
    idt = tok.get("id_token") or ""
    claims = _jwt_claims(idt)
    if claims:
        email = claims.get("email") or ""
        # OpenAI 的 id_token 里账号在 https://api.openai.com/auth
        authn = claims.get("https://api.openai.com/auth") or {}
        if not acc:
            acc = authn.get("chatgpt_account_id") or ""
    return {"account_id": acc, "email": email}


def _b64url_json(seg: str) -> Optional[Dict[str, Any]]:
    try:
        pad = "=" * (-len(seg) % 4)
        raw = base64.urlsafe_b64decode(seg + pad)
        out = json.loads(raw)
        return out if isinstance(out, dict) else None
    except Exception:
        return None


def _jwt_claims(token: str) -> Optional[Dict[str, Any]]:
    parts = token.split(".")
    if len(parts) < 2:
        return None
    return _b64url_json(parts[1])


def _window(raw: Optional[Dict[str, Any]], now: int) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    used = raw.get("used_percent")
    try:
        used_f = float(used)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(used_f) or used_f < 0:
        return None
    win = raw.get("limit_window_seconds")
    try:
        win_i = int(win) if win is not None else 0
    except (TypeError, ValueError):
        win_i = 0
    if not win_i and raw.get("window_minutes") is not None:
        # 本地 rollout 用的是 window_minutes（300 / 10080）
        try:
            win_i = int(raw["window_minutes"]) * 60
        except (TypeError, ValueError):
            win_i = 0
    reset_at = raw.get("reset_at")
    try:
        reset_i = int(reset_at) if reset_at is not None else 0
    except (TypeError, ValueError):
        reset_i = 0
    if not reset_i:
        ra = raw.get("reset_after_seconds")
        if ra is not None:
            try:
                reset_i = now + int(ra)
            except (TypeError, ValueError):
                reset_i = 0
    return {
        "used_percent": round(min(used_f, 100.0), 1),
        "remaining_percent": round(max(0.0, 100.0 - used_f), 1),
        "window_seconds": win_i,
        "reset_at": reset_i,
        "reset_in_s": max(0, reset_i - now) if reset_i else 0,
    }


def parse_usage(payload: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    """把官方响应规范化为内部结构。窗口按 limit_window_seconds 归类，不靠字段名猜。"""
    now = int(now if now is not None else time.time())
    rl = payload.get("rate_limit") or {}
    prim = _window(rl.get("primary_window"), now)
    sec = _window(rl.get("secondary_window"), now)

    # 顺序兜底：万一官方把两个窗口对调，用 window_seconds 校正
    if prim and sec and prim["window_seconds"] and sec["window_seconds"]:
        if prim["window_seconds"] > sec["window_seconds"]:
            prim, sec = sec, prim

    blocking = ""
    exhausted = False
    if rl.get("limit_reached") is True or rl.get("allowed") is False:
        exhausted = True
    for name, w in (("primary", prim), ("secondary", sec)):
        if w and w["used_percent"] >= 100.0:
            exhausted = True
            blocking = blocking or name
    if exhausted and not blocking:
        # limit_reached 但两个窗口都没到 100%，取恢复更晚的那个
        cands = [(n, w) for n, w in (("primary", prim), ("secondary", sec)) if w]
        if cands:
            blocking = max(cands, key=lambda kv: kv[1]["reset_at"])[0]

    credits = payload.get("credits") or {}
    return {
        "fetched_at": now,
        "source": "official",
        "stale": False,
        "plan_type": payload.get("plan_type") or "",
        "email": payload.get("email") or "",
        "account_id": payload.get("account_id") or "",
        "primary": prim,
        "secondary": sec,
        "exhausted": exhausted,
        "blocking_window": blocking,
        "credits": {
            "has_credits": bool(credits.get("has_credits")),
            "unlimited": bool(credits.get("unlimited")),
            "balance": credits.get("balance"),
        },
    }


def parse_app_server(payload: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    """解析官方 app-server 的 account/rateLimits/read（v2 协议）。

    与 HTTP 版的差别：
      - 字段是 camelCase，窗口用 windowDurationMins
      - 多一个后端权威开关 ordinaryUsageAllowed（协议注释明确说：
        客户端不得用百分比或重置时间推断「能不能用」，只认这个字段）
    """
    now = int(now if now is not None else time.time())
    snap = payload.get("rateLimits")
    if not isinstance(snap, dict) or not snap:
        by_id = payload.get("rateLimitsByLimitId") or {}
        snap = by_id.get("codex") or next(
            (v for v in by_id.values() if isinstance(v, dict)), {}) or {}

    def win(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        used = raw.get("usedPercent")
        try:
            used_f = float(used)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(used_f) or used_f < 0:
            return None
        mins = raw.get("windowDurationMins")
        try:
            win_i = int(mins) * 60 if mins is not None else 0
        except (TypeError, ValueError):
            win_i = 0
        reset_at = raw.get("resetsAt")
        try:
            reset_i = int(reset_at) if reset_at is not None else 0
        except (TypeError, ValueError):
            reset_i = 0
        return {
            "used_percent": round(min(used_f, 100.0), 1),
            "remaining_percent": round(max(0.0, 100.0 - used_f), 1),
            "window_seconds": win_i,
            "reset_at": reset_i,
            "reset_in_s": max(0, reset_i - now) if reset_i else 0,
        }

    prim = win(snap.get("primary"))
    sec = win(snap.get("secondary"))
    if prim and sec and prim["window_seconds"] and sec["window_seconds"]:
        if prim["window_seconds"] > sec["window_seconds"]:
            prim, sec = sec, prim

    allowed = payload.get("ordinaryUsageAllowed")
    reached = snap.get("rateLimitReachedType")
    exhausted = allowed is False or bool(reached)
    blocking = ""
    for name, w in (("primary", prim), ("secondary", sec)):
        if w and w["used_percent"] >= 100.0:
            exhausted = True
            blocking = blocking or name
    if exhausted and not blocking:
        cands = [(n, w) for n, w in (("primary", prim), ("secondary", sec)) if w]
        if cands:
            blocking = max(cands, key=lambda kv: kv[1]["reset_at"])[0]

    credits = snap.get("credits") or {}
    return {
        "fetched_at": now,
        "source": "app_server",
        "stale": False,
        "plan_type": snap.get("planType") or "",
        "email": "",
        "account_id": payload.get("accountId") or "",
        "primary": prim,
        "secondary": sec,
        "exhausted": exhausted,
        "blocking_window": blocking,
        "ordinary_usage_allowed": allowed,
        "rate_limit_reached_type": reached or "",
        "credits": {
            "has_credits": bool(credits.get("hasCredits")),
            "unlimited": bool(credits.get("unlimited")),
            "balance": credits.get("balance"),
        },
    }


def _is_network_error(e: BaseException) -> bool:
    """区分「网络到不了」与「服务端明确报错」：只有前者才熔断。"""
    text = f"{type(e).__name__}: {e}".lower()
    if isinstance(e, (urllib.error.URLError, TimeoutError, OSError)):
        return True
    return any(k in text for k in ("timed out", "timeout", "connection", "network",
                                   "unreachable", "temporary failure", "getaddrinfo"))


# ── 客户端 ──────────────────────────────────────────────────────
class QuotaClient:
    def __init__(self, store=None, rate_limits_reader=None) -> None:
        # rate_limits_reader：指向 app-server 的 account/rateLimits/read。
        # 它是官方进程内读数——比 HTTP 快、比 rollout 新，作为首选来源。
        self.rate_limits_reader = rate_limits_reader
        self._lock = threading.RLock()
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_at = 0.0
        self.store = store
        self.last_error = ""
        self._http_down_until = 0.0

    # 测试/演示用：固定返回值（含相对重置时间）
    def _fixture(self) -> Optional[Dict[str, Any]]:
        path = os.environ.get("CODEXAUTOPILOT_QUOTA_FIXTURE")
        if not path:
            return None
        try:
            raw = json.loads(pathlib.Path(path).read_text("utf-8"))
        except Exception:
            return None
        now = int(time.time())
        windows = [raw.get("primary"), raw.get("secondary")]
        rl = raw.get("rate_limit") if isinstance(raw.get("rate_limit"), dict) else {}
        windows += [rl.get("primary_window"), rl.get("secondary_window")]
        for d in windows:
            if isinstance(d, dict) and "reset_in_s" in d:
                d["reset_at"] = now + int(d["reset_in_s"])
        if "rate_limit" in raw:
            return parse_usage(raw, now)
        return parse_usage({"rate_limit": raw.get("rate_limit", raw)}, now)

    def fetch(self, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            fx = self._fixture()
            if fx is not None:
                self._cache, self._cache_at = fx, time.time()
                if self.store:
                    self.store.add_quota_sample(fx)
                return fx

            ttl = self._cache_ttl()
            if not force and self._cache and time.time() - self._cache_at < ttl:
                return self._cache

            reading_account = auth_account()["account_id"]
            out = None
            # 首选：本机 app-server（官方进程内读数，毫秒级、带 ordinaryUsageAllowed）
            if self.rate_limits_reader is not None:
                try:
                    raw = self.rate_limits_reader()
                    if isinstance(raw, dict) and raw:
                        out = parse_app_server(raw)
                        self.last_error = ""
                except Exception as e:  # noqa: BLE001 — 失败就退回 HTTP
                    self.last_error = f"app_server: {type(e).__name__}: {e}"

            # 断网熔断：120s 内不再重试 HTTP，避免每轮调度都卡在超时上
            if out is None and time.time() >= self._http_down_until:
                try:
                    data = self._http_fetch_deadline()
                    out = parse_usage(data)
                    out["raw"] = json.dumps(data)[:4000]
                    self.last_error = ""
                    self._http_down_until = 0.0
                except Exception as e:  # noqa: BLE001 — 网络失败先降级到本地信号
                    self.last_error = f"{type(e).__name__}: {e}"
                    if _is_network_error(e):
                        self._http_down_until = time.time() + 120
            if out is None:
                local = from_local_rollout()
                if local:
                    local["source"] = "local_rollout"
                    local["note"] = (self.last_error or "HTTP 暂不可用")[:200]
                    out = local

            if out is None:
                if self._cache:
                    stale = dict(self._cache)
                    stale["stale"] = True
                    stale["source"] = "cache"
                    stale["error"] = self.last_error
                    return stale
                return {
                    "fetched_at": int(time.time()), "source": "none", "stale": True,
                    "error": self.last_error, "primary": None, "secondary": None,
                    "exhausted": False, "blocking_window": "", "plan_type": "", "email": "",
                }
            if out.get("source") in ("official", "app_server"):
                if not reading_account or auth_account()["account_id"] != reading_account:
                    out["stale"] = True
                out["account_id"] = out.get("account_id") or reading_account
            self._cache, self._cache_at = out, time.time()
            if self.store:
                self.store.add_quota_sample(out)
            return out

    def _http_fetch_deadline(self, deadline: float = 8.0) -> Dict[str, Any]:
        """带硬超时的抓取。

        为什么需要它：socket 超时管不住 DNS 解析，本机实测 urlopen 的 timeout
        在域名解析阶段可以挂很久，把整个调度循环拖死。这里把抓取丢进工作线程，
        到点就放弃（线程是 daemon，不会阻止退出），改用本地 rollout 兜底。
        """
        box: Dict[str, Any] = {}

        def run() -> None:
            try:
                box["data"] = self._http_fetch()
            except BaseException as e:  # noqa: BLE001
                box["err"] = e

        t = threading.Thread(target=run, name="cap-http", daemon=True)
        t.start()
        t.join(deadline)
        if t.is_alive():
            raise TimeoutError(f"HTTP 抓取超过 {deadline:.0f}s（DNS/连接挂起）")
        if "err" in box:
            raise box["err"]
        return box.get("data") or {}

    def _http_fetch(self) -> Dict[str, Any]:
        tokens = read_auth().get("tokens") or {}
        token = tokens.get("access_token")
        if not token:
            raise RuntimeError("请在 Codex 中登录后刷新额度")
        acc = tokens.get("account_id")
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "originator": "codex-autopilot",
        }
        if acc:
            headers["ChatGPT-Account-Id"] = acc
        opener = urllib.request.build_opener(_NoRedirect)
        last: Optional[Exception] = None
        for url in USAGE_URLS:
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with opener.open(req, timeout=10) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                last = RuntimeError(f"额度接口返回 HTTP {e.code}")
                continue
            except Exception as e:  # noqa: BLE001 — 网络层失败，换端点也没用
                last = e
                break
        raise RuntimeError(str(last))

    def _cache_ttl(self) -> float:
        """平时 60s 一刷；已耗尽且接近恢复时间时 15s，兼顾实时性与请求量。"""
        slow = float(config.get("quota_poll_s") or 60)
        fast = float(config.get("quota_poll_fast_s") or 15)
        near = float(config.get("quota_fast_window_s") or 300)
        q = self._cache or {}
        if q.get("exhausted"):
            resets = [int(w.get("reset_at") or 0)
                      for w in (q.get("primary"), q.get("secondary")) if w]
            resets = [r for r in resets if r]
            if resets and min(resets) - time.time() <= near:
                return fast
            return min(slow, 30.0)
        return slow

    # ── 派生判断 ────────────────────────────────────────────
    @staticmethod
    def blocked_until(q: Dict[str, Any], now: Optional[int] = None) -> int:
        """返回额度恢复到可用的时间点（0 表示当前可用）。"""
        now = int(now if now is not None else time.time())
        if not q.get("exhausted"):
            return 0
        name = q.get("blocking_window") or ""
        win = q.get(name) if name else None
        if not win:
            cands = [w for w in (q.get("primary"), q.get("secondary")) if w]
            win = max(cands, key=lambda w: w["reset_at"]) if cands else None
        if not win or not win.get("reset_at"):
            return now + 300  # 信息不足，保守等 5 分钟再看
        return max(now, int(win["reset_at"]))


def _latest_limits(lines):
    best = None
    for line in lines:
        if b"rate_limits" not in line:
            continue
        try:
            record = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        payload = record.get("payload") if isinstance(record, dict) else None
        limits = payload.get("rate_limits") if isinstance(payload, dict) else None
        if isinstance(limits, dict) and (limits.get("primary") or limits.get("secondary")):
            best = limits
    return best


def from_local_rollout(limit_files: int = 12) -> Optional[Dict[str, Any]]:
    """从会话 rollout 的 event_msg/token_count 里取最近一次 rate_limits。

    完全离线的兜底：Codex 每次调用模型都会把额度快照写进本地会话文件。
    注意两个坑（本机实测）：
      * 同一台机器会有 `limit_id="premium"` 且 primary/secondary 全为 null 的记录，
        无脑取「最后一条」会得到空窗口，必须跳过没有窗口数据的记录；
      * 新文件不一定含窗口数据，要按 mtime 从新到旧继续找，直到拿到真实窗口。
    """
    files = []
    for path in (config.CODEX_HOME / "sessions").rglob("rollout-*.jsonl"):
        try:
            files.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue  # A session may be archived while listing it.
    files.sort(key=lambda entry: entry[0], reverse=True)
    for _, path in files[:limit_files]:
        try:
            with path.open("rb") as fh:
                # Try the tail first. If the newest snapshot straddles the cut,
                # or lies further back, fall back to the original full scan.
                offset = max(0, fh.seek(0, os.SEEK_END) - 65536)
                fh.seek(offset)
                if offset:
                    fh.readline()
                best = _latest_limits(fh)
                if offset and not best:
                    fh.seek(0)
                    best = _latest_limits(fh)
        except OSError:
            continue
        if not best:
            continue
        rl = best
        reached = rl.get("rate_limit_reached_type")
        payload = {
            "plan_type": rl.get("plan_type") or "",
            "rate_limit": {
                "allowed": not bool(reached),
                "limit_reached": bool(reached),
                "primary_window": _local_window(rl.get("primary")),
                "secondary_window": _local_window(rl.get("secondary")),
            },
            "credits": rl.get("credits") or {},
        }
        return parse_usage(payload)


def _local_window(w: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(w, dict):
        return None
    return {
        "used_percent": w.get("used_percent"),
        "window_minutes": w.get("window_minutes"),
        "reset_at": w.get("resets_at"),
    }

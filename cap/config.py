"""全局配置：路径、默认值、读取/写入。

设计原则
- 所有落盘数据都在 ~/Library/Application Support/CodexAutoPilot（0700），不写 ~/.codex。
- 配置文件是可读 JSON，便于人工修正；缺字段自动补默认值。
- 硬性红线（禁止自动购买额度、禁止切号、禁止自动批准危险操作）在这里是常量，
  不接受配置覆盖，避免被误改后静默放开。
"""
from __future__ import annotations

import json
import os
import time
import pathlib
import stat
from typing import Any, Dict

APP_NAME = "CodexAutoPilot"
APP_VERSION = "0.2.0"
BUNDLE_ID = "dev.local.codexautopilot"

# ── 不可配置的红线 ────────────────────────────────────────────────
HARD_RULES: Dict[str, Any] = {
    "ui_automation": False,
    "allow_token_refresh": False,
    "allow_purchase": False,        # 永不自动购买额度 / 升级套餐
    "allow_account_switch": False,  # 永不切换账号
    "allow_approval_escalation": False,  # 永不提升审批级别或自动批准命令
    "allow_token_upload": False,    # 凭证永不离开本机
}

HOME = pathlib.Path.home()
CODEX_HOME = pathlib.Path(os.environ.get("CODEX_HOME") or (HOME / ".codex"))

# 允许用环境变量改数据目录（测试用临时目录，生产用默认路径）
DEFAULT_SUPPORT = (pathlib.Path(os.environ.get("LOCALAPPDATA") or HOME / "AppData/Local") / APP_NAME
                   if os.name == "nt" else HOME / "Library" / "Application Support" / APP_NAME)
_SUPPORT_ENV = os.environ.get("CODEXAUTOPILOT_HOME")
SUPPORT_DIR = (pathlib.Path(_SUPPORT_ENV) if _SUPPORT_ENV
               else DEFAULT_SUPPORT)
CONFIG_PATH = SUPPORT_DIR / "config.json"
DB_PATH = SUPPORT_DIR / "state.db"
LOG_PATH = SUPPORT_DIR / "daemon.log"
PID_PATH = SUPPORT_DIR / "daemon.pid"
WEB_DIR = pathlib.Path(__file__).resolve().parent / "web"

DEFAULTS: Dict[str, Any] = {
    "version": APP_VERSION,
    # 服务
    "host": "127.0.0.1",
    "port": 8787,
    "enabled": False,
    "dry_run": False,
    # 额度轮询
    "quota_poll_s": 60,
    "quota_poll_fast_s": 15,
    "quota_fast_window_s": 300,
    # 中断检测
    "detect_interval_s": 120,
    "auto_import": False,
    # 自动导入只看最近这段时间内中断的任务，避免把陈年旧账一次性全部唤醒
    "import_lookback_s": 86400,
    # 续跑策略
    "resume_grace_s": 25,
    "resume_jitter_s": 40,
    "max_rounds_default": 12,
    "max_concurrent": 1,
    "daily_resume_limit": 40,
    "resume_prompt": (
        "Continue the previous task from exactly where it stopped. "
        "Do not restart from scratch, do not re-run completed steps, "
        "and do not repeat earlier analysis."
    ),
    # 执行器：auto → app_server → cli → ui
    "executor": "auto",

    "ipc_executor": True,
    "codex_bin": "auto",
    # 系统
    "prevent_sleep": True,
    "launch_at_login": True,
    "ui_refresh_task_s": 5,
    "verify_window_s": 45,
    "backoff_base_s": 120,
    "backoff_cap_s": 1800,
    "lease_ttl_s": 600,
}

# 配置里绝不允许出现的键（防止被写进 config.json 后放开）
FORBIDDEN_KEYS = set(HARD_RULES) | {"dangerously_bypass_approvals", "yolo", "force"}


def ensure_dirs() -> None:
    SUPPORT_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(SUPPORT_DIR, stat.S_IRWXU)  # 0700
    except OSError:
        pass


def config_path() -> pathlib.Path:
    return SUPPORT_DIR / "config.json"


def load() -> Dict[str, Any]:
    """读配置，缺失字段用默认值补齐；剔除被禁键。"""
    ensure_dirs()
    cfg = dict(DEFAULTS)
    cpath = config_path()
    if cpath.exists():
        try:
            raw = json.loads(cpath.read_text("utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k in FORBIDDEN_KEYS:
                        continue
                    cfg[k] = v
        except (json.JSONDecodeError, OSError):
            pass  # 坏配置不阻塞启动，回落默认
    if cfg.get("version") == "0.1.0":
        cfg["enabled"] = False
        cfg["version"] = APP_VERSION
    for k, v in HARD_RULES.items():
        cfg[k] = v
    return cfg


def save(cfg: Dict[str, Any]) -> None:
    ensure_dirs()
    clean = {k: v for k, v in cfg.items() if k not in HARD_RULES}
    cpath = config_path()
    tmp = cpath.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(clean, indent=2, ensure_ascii=False), "utf-8")
    os.replace(tmp, cpath)
    invalidate()


_cache: Dict[str, Any] = {}
_cache_at = 0.0
_CACHE_TTL = 3.0


def cached() -> Dict[str, Any]:
    """3 秒内复用，避免调度循环里反复读盘解析。"""
    global _cache, _cache_at
    now = time.time()
    if _cache and now - _cache_at < _CACHE_TTL:
        return _cache
    _cache, _cache_at = load(), now
    return _cache


def invalidate() -> None:
    global _cache_at
    _cache_at = 0.0


def set_value(key: str, value: Any) -> Dict[str, Any]:
    """写单个配置项（硬性红线不可改）。返回最新配置。"""
    cfg = load()
    if key in HARD_RULES:
        raise ValueError(f"{key} 是硬性红线，不可修改")
    cfg[key] = value
    save(cfg)
    invalidate()
    return cfg


def get(key: str, default: Any = None) -> Any:
    return cached().get(key, DEFAULTS.get(key, default))

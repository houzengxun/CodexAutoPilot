"""Exercise the release ZIP on a disposable desktop runner, with a simulated account."""
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

import fakeenv

WIN = os.name == "nt"
SUPPORT = (Path(os.environ["LOCALAPPDATA"]) if WIN else Path.home() / "Library/Application Support") / "CodexAutoPilot"
ACTIVE = SUPPORT / "installed-version"
THREAD = "01a23781-aaaa-bbbb-cccc-000000000001"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def request(path, body=None):
    port = (SUPPORT / "web-port").read_text().strip()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    if body is not None:
        req.add_header("Content-Type", "application/json")
        req.add_header("X-CodexAutoPilot", "1")
        req.data = json.dumps(body).encode()
    with HTTP.open(req, timeout=5) as r:
        return json.load(r) if path.startswith("/api/") else r.read()


def wait_for(read, matches, label):
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        value = read()
        if matches(value):
            return value
        time.sleep(.5)
    raise AssertionError(f"{label} timed out, last response: {value!r}")


def check_entries(root):
    if WIN:
        import winreg
        shortcut = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/CodexAutoPilot.lnk"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run") as key:
            try:
                command = winreg.QueryValueEx(key, "CodexAutoPilot")[0]
            except FileNotFoundError:
                command = ""
        if root:
            assert str(root) in command and shortcut.is_file(), (command, shortcut)
        else:
            assert not command and not shortcut.exists()
    else:
        plist = Path.home() / "Library/LaunchAgents/dev.local.codexautopilot.plist"
        app = Path.home() / "Applications/CodexAutoPilot.app"
        if root:
            assert plistlib.loads(plist.read_bytes())["WorkingDirectory"] == str(root)
            assert app.resolve() == root / "CodexAutoPilot.app" and app.is_dir()
        else:
            assert not plist.exists() and not app.is_symlink()


def quota(codex, used, reset):
    path = codex / "stub-rate-limits.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"rateLimits": {"primary": {
        "usedPercent": used, "windowMinutes": 300, "resetsAt": int(time.time()) + reset,
    }, "planType": "plus"}}), encoding="utf-8")
    tmp.replace(path)


def run(archive, base, expected_arch):
    src = base / "安装 Test"
    src.mkdir()
    if WIN:
        with zipfile.ZipFile(archive) as package:
            package.extractall(src)
    else:
        subprocess.run(["unzip", "-q", str(archive.resolve()), "-d", str(src)], check=True)
    src /= "CodexAutoPilot"
    # Check the extracted files, including relative links in the offline README.
    for name in ("README.md", "START-HERE.txt", "LICENSE", "docs/guide.md"):
        assert (src / name).stat().st_size > 0, name
    readme = (src / "README.md").read_text(encoding="utf-8")
    for ref in re.findall(r'(?:src="|\]\()(docs/[^")]+)', readme):
        original = Path(__file__).resolve().parents[1] / ref
        assert (src / ref).read_bytes() == original.read_bytes(), ref
    codex = fakeenv.make_codex_home(base / "Codex Home")
    env = dict(os.environ, CODEX_HOME=str(codex))
    install = ["cmd", "/d", "/c", "Install.cmd"] if WIN else ["./install.command"]
    cli = ["cmd", "/d", "/c", "cap.cmd"] if WIN else ["./cap"]

    def invoke(args):
        subprocess.run(args, cwd=src, env=env, check=True, timeout=180)

    def installation():
        invoke([*install, "--no-open"])
        root = Path(ACTIVE.read_text(encoding="utf-8"))
        py = root / ("python/python.exe" if WIN else "python/bin/python3")
        arch = subprocess.check_output([py, "-I", "-c", "import platform; print(platform.machine().lower())"], text=True).strip()
        assert arch == expected_arch, (arch, expected_arch)
        health = request("/api/health")
        assert health["running"] and not health["enabled"] and Path(health["codex_home"]).resolve() == codex.resolve(), health
        assert f"-{health['version']}-" in archive.name
        check_entries(root)
        return root, py, health

    root, py, health = installation()
    if WIN:
        # No login or model request. Use the packaged adapter to initialize the official binary.
        binary = Path(health["codex_bin"])
        assert binary.name.lower() == "codex.exe" and binary.is_file(), binary
        version = subprocess.check_output([binary, "--version"], text=True, timeout=30).strip()
        assert os.environ.get("CAP_TEST_CLI_VERSION", "0.120.0") in version.split(), version
        probe = ("from cap.codex_adapter import AppServerExecutor, find_codex\n"
                 "app = AppServerExecutor(find_codex())\n"
                 "try:\n app._start()\nfinally:\n app.stop()\n")
        # Official CLI migrations require their own schema, separate from fakeenv.
        native_home = base / "Native Codex Home"
        native_home.mkdir()
        subprocess.run([py, "-c", probe], cwd=root, env=dict(env, CODEX_HOME=str(native_home)),
                       check=True, timeout=45)
        print("Official Codex initialized:", binary, version, flush=True)
    for resource in ("/", "/app.js", "/styles.css"):
        assert request(resource)
    fakeenv.add_thread(codex, THREAD, cwd=str(base))
    fakeenv.add_turn(codex, THREAD, "initial-turn", "failed", fakeenv.QUOTA_ERR)
    (codex / "auth.json").write_text('{"tokens":{"account_id":"test-only"}}', encoding="utf-8")
    assert request("/api/detect/import", {"thread_ids": [THREAD]})["count"] == 1
    stub = Path(__file__).with_name("stub_codex.py").resolve()
    if WIN:
        shim = base / "codex-stub.cmd"
        shim.write_text(f'@"{sys.executable}" "{stub}" %*\n', encoding="utf-8")
        stub = shim
    cfg = SUPPORT / "config.json"
    settings = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
    settings.update(codex_bin=str(stub), tick_interval_s=1, quota_poll_s=1, quota_poll_fast_s=1,
                    verify_window_s=1, resume_grace_s=1, resume_jitter_s=1)
    cfg.write_text(json.dumps(settings), encoding="utf-8")
    quota(codex, 100, 6)
    new_root, _, upgraded = installation()
    assert new_root != root and upgraded["pid"] != health["pid"]
    assert Path(upgraded["codex_bin"]) == stub
    def task():
        saved, = request("/api/tasks")["tasks"]
        assert saved["thread_id"] == THREAD
        return saved
    assert task()["state"] == "pending"
    assert request("/api/control", {"action": "start"})["health"]["enabled"]
    send_log = codex / "stub-sends.jsonl"
    wait_for(task, lambda t: t["state"] == "waiting_quota", "quota wait")
    assert request("/api/quota")["source"] == "app_server" and not send_log.exists()
    quota(codex, 3, 18000)
    done = wait_for(task, lambda t: t["state"] == "done", "resume completion")
    assert done["attempts"] == 1 and done["last_executor"] == "cli", done
    assert [json.loads(line) for line in send_log.read_text().splitlines()] == [
        {"method": "exec resume", "thread_id": THREAD}]
    invoke([*cli, "tasks", "--json"])
    assert not request("/api/control", {"action": "stop"})["health"]["enabled"]
    invoke([*cli, "uninstall"])
    assert not ACTIVE.exists()
    check_entries(None)
    print(f"{archive.name}: {expected_arch}, installed, preserved queue on upgrade, resumed once, uninstalled.", flush=True)


if __name__ == "__main__":
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        raise SystemExit("Run on a disposable GitHub-hosted runner.")
    archive, = Path("dist").glob("*.zip")
    with tempfile.TemporaryDirectory() as tmp:
        run(archive, Path(tmp), sys.argv[1])

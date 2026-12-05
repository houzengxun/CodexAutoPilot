"""Exercise the shipped installer on a disposable desktop CI runner only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

if os.environ.get("GITHUB_ACTIONS") != "true":
    raise SystemExit("Run on a disposable GitHub Actions runner.")
win = os.name == "nt"
with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp)
    src = base / "安装 Test"
    src.mkdir()
    archive, = Path("dist").glob("*.zip")
    if win:
        with zipfile.ZipFile(archive) as package:
            package.extractall(src)
    else:
        subprocess.run(["unzip", "-q", str(archive.resolve()), "-d", str(src)], check=True)
    src /= "CodexAutoPilot"
    env = dict(os.environ, CODEX_HOME=str(base / "fake-codex"))
    support = (Path(os.environ["LOCALAPPDATA"]) if win else Path.home() / "Library/Application Support") / "CodexAutoPilot"
    def check():
        port = (support / "web-port").read_text()
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as r:
            data = json.load(r)
        assert data["running"] and not data["enabled"], data
        return data["pid"]
    for attempt in range(2):
        cmd = ["cmd", "/d", "/c", "Install.cmd"] if win else ["/bin/bash", "install.command"]
        subprocess.run([*cmd, "--no-open"], cwd=src, env=env, check=True, timeout=180)
        pid = check()
        if attempt:
            assert pid != old_pid
        old_pid = pid
    root = Path((support / "installed-version").read_text(encoding="utf-8"))
    executable = root / ("python/python.exe" if win else "python/bin/python3")
    subprocess.run([str(executable), str(root / "desktop.py"), "uninstall"], check=True, env=env)
    assert not (support / "installed-version").exists()

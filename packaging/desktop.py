"""Manage the per-user installation from its permanent release directory."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from cap import config, daemon

WIN = os.name == "nt"
LABEL = config.BUNDLE_ID
SUPPORT = config.SUPPORT_DIR
ACTIVE = SUPPORT / "installed-version"
PLIST = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
APP = Path.home() / "Applications/CodexAutoPilot.app"

def windows_codex_paths():
    """Keep the two install-time paths available when Explorer starts a fresh session."""
    path = SUPPORT / "codex-paths.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        saved = {}
    paths = {}
    for name in ("CODEX_HOME", "CODEX_BIN"):
        value = os.environ.get(name, saved.get(name))
        if isinstance(value, str) and value:
            paths[name] = os.path.abspath(os.path.expanduser(value))
    return paths


def health():
    try:
        port = int((SUPPORT / "web-port").read_text())
        url = f"http://127.0.0.1:{port}"
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url + "/api/health", timeout=1) as r:
            data = json.load(r)
        if data.get("app") == config.APP_NAME and Path(data["support_dir"]).resolve() == SUPPORT.resolve():
            return url, data
    except (OSError, ValueError, KeyError):
        pass
    return None


def stop():
    current = health()
    if current:
        (SUPPORT / "stop-request").write_text(str(current[1]["pid"]), encoding="ascii")
        for _ in range(75):
            if not health() and not daemon.is_running():
                return
            time.sleep(.2)
        raise RuntimeError("后台服务仍在运行，请关闭后重试")


def windowless_python():
    return str(Path(sys.executable).with_name("pythonw.exe"))


def background():
    if health():
        return
    with (SUPPORT / "startup.log").open("ab") as log:
        subprocess.Popen([windowless_python(), "-E", "-s", "-X", "utf8", "-m", "cap.daemon"], cwd=ROOT,
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         creationflags=subprocess.CREATE_NO_WINDOW)


def wait_ready():
    for _ in range(100):
        current = health()
        if current and current[1]["version"] == config.APP_VERSION and current[1]["running"]:
            return current[0]
        time.sleep(.2)
    raise RuntimeError(f"服务启动超时，请查看 {SUPPORT / 'daemon.log'}")


def windows_entries(remove=False):
    import winreg
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        if remove:
            try:
                winreg.DeleteValue(key, "CodexAutoPilot")
            except FileNotFoundError:
                pass
        else:
            cmd = subprocess.list2cmdline([windowless_python(), "-I", str(ROOT / "desktop.py"), "start"])
            winreg.SetValueEx(key, "CodexAutoPilot", 0, winreg.REG_SZ, cmd)
    script = """$ErrorActionPreference='Stop'
$dir=[Environment]::GetFolderPath('Programs')
$menu=Join-Path $dir 'CodexAutoPilot.lnk'
if ($env:CAP_REMOVE -eq '1') {
    if (Test-Path -LiteralPath $menu) { Remove-Item -LiteralPath $menu }
    return
}
[IO.Directory]::CreateDirectory($dir) | Out-Null
$s=(New-Object -ComObject WScript.Shell).CreateShortcut($menu)
$s.TargetPath=$env:CAP_EXE
$s.Arguments=$env:CAP_ARGS
$s.WorkingDirectory=$env:CAP_ROOT
$s.Save()"""
    env = dict(os.environ, CAP_REMOVE="1" if remove else "0", CAP_EXE=windowless_python(), CAP_ROOT=str(ROOT),
               CAP_ARGS=subprocess.list2cmdline(["-I", str(ROOT / "desktop.py"), "open"]))
    subprocess.run(["powershell.exe", "-NoProfile", "-Command", script], env=env, check=True)


def register():
    if WIN:
        background()
    else:
        subprocess.run([sys.executable, str(ROOT / "bin/cap-cli.py"), "install"], check=True)
    url = wait_ready()
    if WIN:
        windows_entries()
        path = SUPPORT / "codex-paths.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(windows_codex_paths(), ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    else:
        APP.parent.mkdir(exist_ok=True)
        if not APP.exists() or APP.is_symlink():
            link = APP.with_name(".CodexAutoPilot.new")
            link.unlink(missing_ok=True)
            link.symlink_to(ROOT / "CodexAutoPilot.app")
            link.replace(APP)
    tmp = ACTIVE.with_suffix(".tmp")
    tmp.write_text(str(ROOT), encoding="utf-8")
    tmp.replace(ACTIVE)
    return url


def open_console(url):
    if WIN:
        webbrowser.open(url)
    else:
        subprocess.run(["open", str(ROOT / "CodexAutoPilot.app")], check=True)


def main():
    if WIN:
        os.environ.update(windows_codex_paths())
        if sys.argv[1:2] == ["cli"]:
            return subprocess.call([sys.executable, str(ROOT / "bin/cap-cli.py"), *sys.argv[2:]])
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("install", "start", "open", "stop", "uninstall"))
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()
    config.ensure_dirs()
    if args.action == "install":
        previous = Path(ACTIVE.read_text(encoding="utf-8")) if ACTIVE.exists() else None
        if WIN:
            stop()
        try:
            url = register()
        except Exception:
            if previous and previous != ROOT and (previous / "desktop.py").is_file():
                py = previous / ("python/python.exe" if WIN else "python/bin/python3")
                subprocess.run([str(py), str(previous / "desktop.py"), "install", "--no-open"], check=False)
            raise
        if not args.no_open:
            open_console(url)
        print("CodexAutoPilot", config.APP_VERSION, url)
    elif args.action == "uninstall":
        if WIN:
            windows_entries(remove=True)
            stop()
        else:
            subprocess.run([sys.executable, str(ROOT / "bin/cap-cli.py"), "uninstall"], check=True)
            if APP.is_symlink() and APP.resolve() == ROOT / "CodexAutoPilot.app":
                APP.unlink()
        ACTIVE.unlink(missing_ok=True)
    elif args.action == "stop":
        stop()
    else:
        if WIN:
            background()
        url = wait_ready()
        if args.action == "open":
            open_console(url)


if __name__ == "__main__":
    sys.exit(main())

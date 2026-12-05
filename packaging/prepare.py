"""Run with the extracted platform runtime. Copy first, then switch the service."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

base = Path(__file__).resolve().parent
sys.path.insert(0, str(base / "payload"))
from cap import config
from cap.locking import try_lock


def install():
    config.ensure_dirs()
    with (config.SUPPORT_DIR / "installer.lock").open("a+b") as lock:
        if not try_lock(lock):
            raise SystemExit("Another installer is running.")
        versions = config.SUPPORT_DIR / "versions"
        versions.mkdir(exist_ok=True)
        dest = Path(tempfile.mkdtemp(prefix=config.APP_VERSION + "-", dir=versions))
        try:
            shutil.copytree(base / "payload", dest, dirs_exist_ok=True, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(sys.base_prefix, dest / "python", symlinks=os.name != "nt")
            py = dest / ("python/python.exe" if os.name == "nt" else "python/bin/python3")
            subprocess.run([str(py), str(dest / "desktop.py"), "install", *sys.argv[1:]], check=True)
        except Exception:
            print("Installation files and logs:", dest, file=sys.stderr)
            raise


if __name__ == "__main__":
    install()

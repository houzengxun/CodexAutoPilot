"""Published entry points must keep using the selected installation and Codex profile."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("release_desktop", ROOT / "packaging/desktop.py")
desktop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(desktop)


class DesktopTests(unittest.TestCase):
    def test_windows_login_reuses_only_recorded_codex_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            support = Path(folder)
            home, binary = str(support / "档案"), str(support / "bin" / "codex.exe")
            name = support / "codex-paths.json"
            env = {"CODEX_HOME": home, "CODEX_BIN": binary, "SECRET_TEST": "sentinel"}
            with patch.object(desktop, "SUPPORT", support), patch.object(desktop, "ACTIVE", support / "active"), \
                 patch.object(desktop, "WIN", True), patch.object(desktop, "windows_entries"), \
                 patch.object(desktop, "background"), patch.object(desktop, "wait_ready", return_value="ready"):
                with patch.dict(os.environ, env, clear=True):
                    desktop.register()
                saved = {"CODEX_HOME": home, "CODEX_BIN": binary}
                self.assertEqual(json.loads(name.read_text(encoding="utf-8")), saved)
                with patch.dict(os.environ, {}, clear=True):
                    self.assertEqual(desktop.windows_codex_paths(), saved)
                other = str(support / "第二个账号")
                with patch.dict(os.environ, {"CODEX_HOME": other}, clear=True):
                    self.assertEqual(desktop.windows_codex_paths(), dict(saved, CODEX_HOME=other))
                self.assertEqual(json.loads(name.read_text(encoding="utf-8")), saved)

    @unittest.skipIf(os.name == "nt", "POSIX release wrapper")
    def test_mac_uninstall_calls_package_manager(self):
        with tempfile.TemporaryDirectory() as folder:
            support = Path(folder)
            active = support / "安装 Test"
            interpreter = active / "python/bin/python3"
            interpreter.parent.mkdir(parents=True)
            interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
            interpreter.chmod(0o755)
            (support / "installed-version").write_text(str(active), encoding="utf-8")
            env = dict(os.environ, CODEXAUTOPILOT_HOME=str(support))
            result = subprocess.run([str(ROOT / "packaging/cap"), "uninstall"], env=env,
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.splitlines(), ["-I", str(active / "desktop.py"), "uninstall"])

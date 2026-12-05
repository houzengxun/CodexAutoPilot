"""Build the offline installer. Use --cache to reuse verified upstream downloads."""
import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from cap.config import APP_VERSION

BUILD = "20261201"
DIGEST = {
    "macOS": {"aarch64": "268742d897c489ab565f7d6d00079ddf27cf5960abae4901dfb9abe51a774474",
              "x86_64": "da5273ffab2c8ea9dcade58c3f9fbf9df8cc43c7838b7d1e65b0a00b8c2e4e06"},
    "Windows": {"aarch64": "bd6bf7cf6b5f7761336a0ea42cd7c054fe305932a0b0d9a3395d71c08817b145",
                "x86_64": "cf57a88854708ab4db73fbc025cad94bc690edf199302e64c6dcad5723417382"},
}


def build(platform, cache, dest):
    cache.mkdir(exist_ok=True, parents=True)
    dest.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory() as temp:
        stage = Path(temp) / "CodexAutoPilot"
        payload = stage / "payload"
        payload.mkdir(parents=True)
        for name in ("bin", "cap"):
            shutil.copytree(ROOT / name, payload / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "LICENSE", payload)
        shutil.copy(ROOT / "packaging/desktop.py", payload)
        shutil.copy(ROOT / "packaging/prepare.py", stage)
        shutil.copy(ROOT / "README.md", stage)
        windows = platform == "Windows"
        entry = "Install.cmd" if windows else "install.command"
        shutil.copy(ROOT / "packaging" / entry, stage)
        shutil.copy(ROOT / "packaging" / ("cap.cmd" if windows else "cap"), stage)
        if not windows:
            subprocess.run([str(ROOT / "app/build-app.sh"), str(payload)], check=True)
            shell = payload / "CodexAutoPilot.app/Contents/MacOS/CodexAutoPilot"
            native = subprocess.check_output(["uname", "-m"], text=True).strip()
            other = "x86_64" if native == "arm64" else "arm64"
            thin = Path(temp) / other
            subprocess.run(["swiftc", "-O", "-swift-version", "5", "-target", other + "-apple-macos13.0",
                            "-framework", "Cocoa", "-framework", "WebKit", "-o", str(thin),
                            str(ROOT / "app/CodexAutoPilotWindow.swift")], check=True)
            fat = Path(temp) / "universal"
            subprocess.run(["lipo", "-create", str(shell), str(thin), "-output", str(fat)], check=True)
            shutil.copy2(fat, shell)
            subprocess.run(["codesign", "--force", "--sign", "-", str(payload / "CodexAutoPilot.app")], check=True)
        target = "pc-windows-msvc" if windows else "apple-darwin"
        runtimes = stage / "runtime"
        runtimes.mkdir()
        for arch, digest in DIGEST[platform].items():
            asset = f"cpython-3.13.18+{BUILD}-{arch}-{target}-install_only_stripped.tar.gz"
            archive = cache / asset
            if not archive.is_file():
                url = f"https://github.com/astral-sh/python-build-standalone/releases/download/{BUILD}/{asset}"
                with urllib.request.urlopen(url, timeout=120) as src, archive.open("wb") as out:
                    shutil.copyfileobj(src, out)
            if hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
                raise ValueError(f"SHA256 mismatch: {archive}")
            shutil.copyfile(archive, runtimes / (arch + ".tar.gz"))
            (runtimes / (arch + ".sha256")).write_text(f"{digest}  runtime/{arch}.tar.gz\n", encoding="ascii")
        output = dest / f"CodexAutoPilot-{APP_VERSION}-{platform}.zip"
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as package:
            for path in sorted(stage.rglob("*")):
                if path.is_file():
                    package.write(path, path.relative_to(stage.parent),
                                  compress_type=zipfile.ZIP_STORED if path.suffix == ".gz" else zipfile.ZIP_DEFLATED)
        print(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", choices=DIGEST)
    parser.add_argument("--cache", type=Path, default=ROOT / "dist/cache")
    parser.add_argument("--dest", type=Path, default=ROOT / "dist")
    options = parser.parse_args()
    build(options.platform, options.cache, options.dest)

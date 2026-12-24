"""Build LeadPulse binaries from a clean checkout.

    python build_exe.py --server              # onedir console, no GUI libs
    python build_exe.py --server-standalone   # onefile console, no GUI libs
    python build_exe.py --gui                 # onedir windowed desktop
    python build_exe.py --query-generator     # onefile windowed tool
    python build_exe.py --all                 # server + gui (+ standalone)

Install the matching requirements first:
    server: pip install -r requirements-server.txt pyinstaller
    gui:    pip install -r requirements-gui.txt pyinstaller
    python -m playwright install chromium   # with PLAYWRIGHT_BROWSERS_PATH=ms-playwright to bundle it

Exit code is non-zero if any build fails (CI depends on this).
"""
import argparse
import os
import shutil
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
SPEC = os.path.join(BASE, "packaging", "leadpulse.spec")


def package_macos_gui_browser(target):
    """Copy Chromium into the macOS app without routing it through PyInstaller."""
    if sys.platform != "darwin" or target != "gui":
        return True

    source = os.path.join(BASE, "ms-playwright")
    app_dir = os.path.join(BASE, "dist", "LeadPulse.app")
    destination = os.path.join(app_dir, "Contents", "Resources", "ms-playwright")
    if not os.path.isdir(source) or not os.listdir(source):
        print("ERROR: macOS GUI build requires ms-playwright; run "
              "'python -m playwright install chromium'")
        return False
    if not os.path.isdir(app_dir):
        print("ERROR: macOS GUI app bundle was not produced: dist/LeadPulse.app")
        return False

    shutil.rmtree(destination, ignore_errors=True)
    shutil.copytree(source, destination, symlinks=True)
    print("OK: Packaged macOS Chromium -> dist/LeadPulse.app/Contents/Resources/ms-playwright")
    return True


def build(target):
    print(f"\nBuilding LeadPulse target: {target}")
    env = dict(os.environ, LEADPULSE_TARGET=target)
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", SPEC]
    result = subprocess.run(cmd, cwd=BASE, env=env)
    if result.returncode != 0:
        print(f"ERROR: Build failed: {target} (exit {result.returncode})")
        return False
    if not package_macos_gui_browser(target):
        return False
    print(f"OK: Built: {target} -> dist/")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="LeadPulse binary builder")
    parser.add_argument("--server", action="store_true", help="Headless server (onedir, console, no GUI)")
    parser.add_argument("--server-standalone", action="store_true", help="Headless server single file (onefile)")
    parser.add_argument("--gui", action="store_true", help="Desktop GUI (onedir, windowed)")
    parser.add_argument("--query-generator", action="store_true", help="Maps query generator GUI (onefile)")
    parser.add_argument("--all", action="store_true", help="Server + standalone + GUI")
    args = parser.parse_args(argv)

    targets = []
    if args.all:
        targets = ["server", "server-standalone", "gui"]
    else:
        if args.server:
            targets.append("server")
        if args.server_standalone:
            targets.append("server-standalone")
        if args.gui:
            targets.append("gui")
        if args.query_generator:
            targets.append("query-generator")
    if not targets:
        # Default: server always; GUI only if PySide6 is available.
        targets = ["server"]
        try:
            import PySide6  # noqa: F401
            targets.append("gui")
        except ImportError:
            print("PySide6 not installed, skipping GUI build "
                  "(pip install -r requirements-gui.txt).")

    ok = all([build(t) for t in targets])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

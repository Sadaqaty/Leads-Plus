# -*- mode: python ; coding: utf-8 -*-
"""Single parameterized PyInstaller spec for every LeadPulse binary.

Target via LEADPULSE_TARGET env var (build_exe.py sets it):
  gui               LeadPulse            onedir,  windowed (Win/Linux/macOS)
  server            LeadPulse-Server     onedir,  console, NO GUI libs
  server-standalone LeadPulse-Server-standalone  onefile, console, NO GUI libs
  query-generator   MapsQueryGenerator   onefile, windowed

onedir is the default: faster start, no temp extraction, and the
bundled Chromium in ms-playwright/ stays on disk next to the exe.
standalone is onefile for single-file VPS drops; it still bundles
Chromium (extracted to temp at runtime) so it works with no install.
"""
import os
import sys

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
TARGET = os.environ.get("LEADPULSE_TARGET", "server")

TARGETS = {
    "gui": dict(entry="main.py", name="LeadPulse", console=False, onefile=False),
    "server": dict(entry="server_main.py", name="LeadPulse-Server",
                   console=True, onefile=False),
    "server-standalone": dict(entry="server_main.py",
                              name="LeadPulse-Server-standalone",
                              console=True, onefile=True),
    "query-generator": dict(entry="maps_query_generator_gui.py",
                            name="MapsQueryGenerator", console=False, onefile=True),
}
if TARGET not in TARGETS:
    raise SystemExit(f"Unknown LEADPULSE_TARGET={TARGET!r}; choose {sorted(TARGETS)}")
cfg = TARGETS[TARGET]
is_server = TARGET.startswith("server")

datas = []
def add_data(src, dest="."):
    path = os.path.join(ROOT, src)
    if os.path.exists(path):
        datas.append((path, dest))

add_data("assets", "assets")
add_data("config.env.example")
add_data("config.env")          # shipped anon config, if CI created it
add_data("icon.png")
add_data("icon.ico")
# Bundled Chromium for every target that scrapes, standalone included.
# On macOS the GUI Chromium bundle must stay outside PyInstaller's
# binary-processing/signing stage: PyInstaller cannot ad-hoc sign Chromium's
# nested Chromium.app/framework layout.
if not TARGET == "query-generator" and not (sys.platform == "darwin" and TARGET == "gui"):
    add_data("ms-playwright", "ms-playwright")

try:
    from PyInstaller.utils.hooks import collect_data_files
    datas += collect_data_files("playwright")
except Exception:
    pass

hiddenimports = ["app_paths", "reliability", "database", "scraper",
                 "country_data", "playwright", "playwright.async_api"]
excludes = ["dashboard", "flask", "geopy"]
if is_server:
    # The whole point of the server binary: no GUI stack at all.
    excludes += ["PySide6", "shiboken6", "tkinter", "gui", "wakepy", "PIL"]
    hiddenimports = [h for h in hiddenimports if h != "gui"]

icon = None
for candidate in (("icon.ico",) if sys.platform == "win32"
                  else ("icon.icns", "icon.png") if sys.platform == "darwin"
                  else ("icon.png",)):
    if os.path.exists(os.path.join(ROOT, candidate)):
        icon = os.path.join(ROOT, candidate)
        break

a = Analysis(
    [os.path.join(ROOT, cfg["entry"])],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)

if cfg["onefile"]:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name=cfg["name"],
              debug=False, strip=False, upx=False, console=cfg["console"],
              icon=icon, disable_windowed_traceback=False)
else:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=cfg["name"],
              debug=False, strip=False, upx=False, console=cfg["console"],
              icon=icon, disable_windowed_traceback=False)
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
                   name=cfg["name"])
    if sys.platform == "darwin" and TARGET == "gui":
        app = BUNDLE(coll, name="LeadPulse.app", icon=icon,
                     bundle_identifier="studio.fixare.leadpulse")

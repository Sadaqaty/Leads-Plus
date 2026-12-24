# Building LeadPulse binaries

| Binary | Entry | Mode | GUI libs | Use |
|---|---|---|---|---|
| `LeadPulse` (Windows/Linux/macOS) | `main.py` | onedir, windowed | PySide6 | Desktop GUI |
| `LeadPulse-Server` | `server_main.py` | onedir, console | **none** | VPS / systemd / tmux workers |
| `LeadPulse-Server-standalone` | `server_main.py` | onefile, console | **none** | Single-file VPS drop |
| `MapsQueryGenerator` | `maps_query_generator_gui.py` | onefile, windowed | PySide6 | Query tool |

All targets share `packaging/leadpulse.spec` (selected by
`LEADPULSE_TARGET`); `build_exe.py` is the only build entry point, local
and CI alike.

## Local build

```bash
# Server (no GUI deps installed at all)
pip install -r requirements-server.txt pyinstaller
PLAYWRIGHT_BROWSERS_PATH=ms-playwright python -m playwright install chromium
python build_exe.py --server --server-standalone

# Desktop GUI
pip install -r requirements-gui.txt pyinstaller
PLAYWRIGHT_BROWSERS_PATH=ms-playwright python -m playwright install chromium
python build_exe.py --gui --query-generator
```

Installing Chromium into `./ms-playwright` bundles it into every
scraping binary (standalone included), so targets need no browser
install. Without it, binaries fall back to `--install-browsers`.

Windows binaries must be built on Windows, macOS on macOS — CI
(`.github/workflows/release.yml`) does all three plus Linux, smoke-tests
the server binaries, and publishes a release only on `v*` tags or
manual dispatch.

## Runtime layout

- Bundled read-only resources: assets, icons, `config.env.example`, and
  the shipped `config.env` (anon insert-only key only — CI refuses to
  build if the secret classifies as `service_role`).
- Writable state (`leads.db`, `logs/`, CSV) never goes in the bundle:
  `$LEADPULSE_DATA_DIR`, else the working directory, else `~/.leadpulse`.
  Per-worker state = per-worker cwd or `LEADPULSE_DATA_DIR`/`--db-path`.
- Config override order: `$LEADPULSE_CONFIG`, `./config.env`, next to
  the exe, data dir, `~/config.env`, bundled `config.env`.
- Server exits when the batch finishes (systemd/CI friendly);
  `--idle` keeps it alive for tmux log viewing. Exit codes: 0 done,
  1 error, 130 interrupted (Ctrl-C/SIGTERM).

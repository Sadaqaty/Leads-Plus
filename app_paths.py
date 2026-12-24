"""Filesystem layout for LeadPulse, dev and PyInstaller-frozen.

Rules:
- Bundled read-only resources (assets, icons, config.env.example, and a
  config.env shipped inside the bundle) live under ``sys._MEIPASS`` when
  frozen, else next to the source files.
- Writable state (leads.db, logs, CSV exports) must NEVER live under
  ``_MEIPASS``: in onefile mode that is a temp dir deleted on exit (the
  old default silently lost the local DB), and in onedir mode it may be
  a read-only install dir (e.g. Program Files). Writable state goes to
  ``$LEADPULSE_DATA_DIR``, else the current working directory when it is
  writable (server workers keep per-worker state by running in their
  own cwd / setting the env var), else ``~/.leadpulse``.
"""
import os
import sys


def is_frozen():
    return bool(getattr(sys, "frozen", False))


def bundle_dir():
    """Directory holding bundled read-only resources."""
    if hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def exe_dir():
    """Directory of the running executable (frozen) or source tree."""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def resource_path(relative_path):
    candidate = os.path.join(bundle_dir(), relative_path)
    if os.path.exists(candidate) or not is_frozen() or sys.platform != "darwin":
        return candidate

    macos_dir = os.path.dirname(os.path.abspath(sys.executable))
    resources_dir = os.path.abspath(os.path.join(macos_dir, "..", "Resources"))
    resources_candidate = os.path.join(resources_dir, relative_path)
    if os.path.exists(resources_candidate):
        return resources_candidate
    return candidate


def _writable(directory):
    try:
        os.makedirs(directory, exist_ok=True)
        probe = os.path.join(directory, ".leadpulse-write-probe")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("")
        os.remove(probe)
        return True
    except OSError:
        return False


def data_dir():
    """Writable directory for leads.db / logs / exports."""
    override = os.getenv("LEADPULSE_DATA_DIR", "").strip()
    if override:
        os.makedirs(override, exist_ok=True)
        return os.path.abspath(override)
    cwd = os.getcwd()
    # Never write into the PyInstaller temp extraction dir.
    if os.path.abspath(cwd) != os.path.abspath(bundle_dir()) and _writable(cwd):
        return cwd
    fallback = os.path.join(os.path.expanduser("~"), ".leadpulse")
    os.makedirs(fallback, exist_ok=True)
    return fallback


def default_db_path():
    override = os.getenv("LEADPULSE_DB_PATH", "").strip()
    if override:
        return os.path.abspath(override)
    return os.path.join(data_dir(), "leads.db")


def config_search_paths():
    """config.env locations, most specific first.

    An operator-provided config (env var, cwd, next to the exe, data
    dir) always wins over one baked into the bundle, so a shipped anon
    key can be overridden without rebuilding.
    """
    paths = []
    env_file = os.getenv("LEADPULSE_CONFIG", "").strip()
    if env_file:
        paths.append(os.path.abspath(env_file))
    paths.append(os.path.join(os.getcwd(), "config.env"))
    paths.append(os.path.join(exe_dir(), "config.env"))
    paths.append(os.path.join(data_dir(), "config.env"))
    paths.append(os.path.join(os.path.expanduser("~"), "config.env"))
    paths.append(os.path.join(bundle_dir(), "config.env"))
    # Dedupe keeping the LAST occurrence so the bundled config stays last
    # even in dev mode where exe dir == bundle dir.
    unique = []
    for p in reversed(paths):
        if p not in unique:
            unique.append(p)
    return list(reversed(unique))


def bundled_browsers_path():
    """Bundled Playwright browsers dir, or None if absent/empty."""
    candidate = resource_path("ms-playwright")
    if os.path.isdir(candidate):
        try:
            if any("chromium" in d for d in os.listdir(candidate)):
                return candidate
        except OSError:
            pass
    return None


def configure_bundled_browsers():
    """Point Playwright at bundled Chromium unless operator already set it."""
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return os.environ["PLAYWRIGHT_BROWSERS_PATH"]
    bundled = bundled_browsers_path()
    if bundled:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = bundled
    return bundled

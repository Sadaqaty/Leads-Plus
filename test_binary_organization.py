"""Offline tests for binary organization: server must not need GUI libs,
writable state must not live in the PyInstaller bundle, config discovery
order, CLI parsing/exit codes, packaging files stay consistent.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import app_paths  # noqa: E402
import main as main_mod  # noqa: E402


class TestServerNoGui(unittest.TestCase):
    def test_server_entry_imports_with_gui_blocked(self):
        code = (
            "import sys\n"
            "for m in ('PySide6','shiboken6','tkinter','gui','wakepy'):\n"
            "    sys.modules[m]=None\n"  # import raises ImportError
            "import server_main, main\n"
            "assert 'gui' not in [m for m in sys.modules if sys.modules[m] is not None and m=='gui']\n"
            "print('server import ok')\n"
        )
        r = subprocess.run([sys.executable, "-c", code], cwd=HERE,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("server import ok", r.stdout)

    def test_cli_help_and_bad_file_exit_codes(self):
        r = subprocess.run([sys.executable, "server_main.py", "--help"],
                           cwd=HERE, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn("--max-results", r.stdout)
        r = subprocess.run([sys.executable, "server_main.py", "--file", "/nonexistent.txt"],
                           cwd=HERE, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 1)  # exits, does not idle forever

    def test_cli_gui_mutually_exclusive_and_negative_max(self):
        for argv in (["--cli", "--gui"], ["--max-results", "-1", "--query", "x"]):
            with self.assertRaises(SystemExit) as cm:
                main_mod.build_parser().parse_args(argv)
            self.assertEqual(cm.exception.code, 2)

    def test_no_deep_crawl_flag_defaults_on(self):
        p = main_mod.build_parser()
        self.assertFalse(p.parse_args(["--query", "x"]).no_deep_crawl)
        self.assertTrue(
            p.parse_args(["--query", "x", "--no-deep-crawl"]).no_deep_crawl)

    def test_decide_mode(self):
        p = main_mod.build_parser()
        self.assertEqual(main_mod.decide_mode(p.parse_args(["--gui"]),
                                              environ={}, platform="linux"), "gui")
        self.assertEqual(main_mod.decide_mode(p.parse_args(["--query", "x"]),
                                              environ={"DISPLAY": ":0"}, platform="linux"), "cli")
        self.assertEqual(main_mod.decide_mode(p.parse_args([]),
                                              environ={}, platform="linux"), "cli")
        self.assertEqual(main_mod.decide_mode(p.parse_args([]),
                                              environ={"DISPLAY": ":0"}, platform="linux"), "gui")
        self.assertEqual(main_mod.decide_mode(p.parse_args([]),
                                              environ={}, platform="win32"), "gui")


class TestPaths(unittest.TestCase):
    def test_data_dir_env_override(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"LEADPULSE_DATA_DIR": d}):
                self.assertEqual(app_paths.data_dir(), os.path.abspath(d))
                self.assertEqual(app_paths.default_db_path(),
                                 os.path.join(os.path.abspath(d), "leads.db"))

    def test_db_path_env_override(self):
        with mock.patch.dict(os.environ, {"LEADPULSE_DB_PATH": "/tmp/x/leads.db"}):
            self.assertEqual(app_paths.default_db_path(), "/tmp/x/leads.db")

    def test_frozen_bundle_never_writable_target(self):
        with tempfile.TemporaryDirectory() as bundle, \
                tempfile.TemporaryDirectory() as cwd:
            with mock.patch.object(sys, "_MEIPASS", bundle, create=True), \
                    mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch("os.getcwd", return_value=cwd), \
                    mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LEADPULSE_DATA_DIR", None)
                os.environ.pop("LEADPULSE_DB_PATH", None)
                self.assertEqual(app_paths.bundle_dir(), bundle)
                self.assertNotEqual(os.path.dirname(app_paths.default_db_path()), bundle)

    def test_config_order_operator_beats_bundle(self):
        with tempfile.TemporaryDirectory() as cwd:
            with mock.patch("os.getcwd", return_value=cwd):
                paths = app_paths.config_search_paths()
        bundle_cfg = os.path.join(app_paths.bundle_dir(), "config.env")
        self.assertEqual(paths[-1], bundle_cfg)
        self.assertLess(paths.index(os.path.join(cwd, "config.env")),
                        paths.index(bundle_cfg))

    def test_bundled_browsers_respects_operator_env(self):
        with mock.patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "/custom"}):
            self.assertEqual(app_paths.configure_bundled_browsers(), "/custom")


class TestPackagingFiles(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(HERE, name), encoding="utf-8") as f:
            return f.read()

    def test_server_requirements_have_no_gui(self):
        req = self.read("requirements-server.txt").lower()
        for gui_pkg in ("pyside6", "wakepy", "pillow", "pefile"):
            self.assertNotIn(gui_pkg, req)
        self.assertIn("playwright", req)

    def test_spec_server_excludes_gui_and_bundles_chromium(self):
        spec = self.read(os.path.join("packaging", "leadpulse.spec"))
        self.assertIn('"server_main.py"', spec)
        self.assertIn('"PySide6"', spec)          # in excludes
        self.assertIn('add_data("ms-playwright"', spec)
        self.assertIn("server-standalone", spec)
        self.assertIn('not (sys.platform == "darwin" and TARGET == "gui")', spec)

    def test_macos_gui_packages_browser_after_pyinstaller(self):
        builder = self.read("build_exe.py")
        self.assertIn("package_macos_gui_browser", builder)
        self.assertIn("Contents", builder)
        self.assertIn("Resources", builder)
        builder_bytes = builder.encode("ascii", "strict")
        self.assertIn(b"Building LeadPulse target", builder_bytes)
        app_paths = self.read("app_paths.py")
        self.assertIn("resources_dir", app_paths)

    def test_workflow_builds_all_and_smokes_server(self):
        wf = self.read(os.path.join(".github", "workflows", "release.yml"))
        for token in ("windows-latest", "ubuntu-latest", "build_exe.py --server",
                      "LeadPulse-Server-standalone --help",
                      "requirements-server.txt", "requirements-gui.txt"):
            self.assertIn(token, wf)
        try:
            import yaml
        except ImportError:
            self.skipTest("pyyaml not installed")
        doc = yaml.safe_load(wf)
        self.assertIn("build-linux", doc["jobs"])
        self.assertIn("release", doc["jobs"])

    def test_build_exe_propagates_failure(self):
        import build_exe
        with mock.patch("build_exe.subprocess.run",
                        return_value=mock.Mock(returncode=3)):
            self.assertFalse(build_exe.build("server"))
            self.assertEqual(build_exe.main(["--server"]), 1)


if __name__ == "__main__":
    unittest.main()

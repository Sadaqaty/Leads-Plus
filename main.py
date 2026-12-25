"""LeadPulse entry point: GUI (desktop) and headless CLI (server).

The server binary uses server_main.py, which forces CLI mode and never
imports PySide6. This module also stays importable without GUI libs:
PySide6/gui are only imported inside run_gui_mode().
"""
import argparse
import asyncio
import logging
import os
import signal
import sys
from datetime import datetime

import app_paths

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

# Bundled Chromium, unless the operator already pointed Playwright elsewhere.
app_paths.configure_bundled_browsers()


def get_resource_path(relative_path):
    return app_paths.resource_path(relative_path)


def _non_negative_int(value):
    ivalue = int(value)
    if ivalue < 0:
        raise argparse.ArgumentTypeError(
            "must be >= 0 (0 = unlimited, scrape until end of list)")
    return ivalue


def build_parser():
    parser = argparse.ArgumentParser(
        description="LeadPulse Enterprise Extractor - Headless CLI & Server Lead Generation Tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Extract a single query on Ubuntu VPS:
  LeadPulse-Server --query "dentists in manchester" --max-results 50

  # Extract batch queries from a file headlessly:
  LeadPulse-Server --file queries.txt --max-results 0 --output leads.csv

  # Install Playwright browser binaries on server:
  LeadPulse-Server --install-browsers
""",
    )
    parser.add_argument("-q", "--query", type=str, help="Single Google Maps search query")
    parser.add_argument("-f", "--file", type=str, help="Path to text file containing queries (1 per line)")
    parser.add_argument("-m", "--max-results", type=_non_negative_int, default=0,
                        help="Max leads per query (default: 0 = UNLIMITED)")
    parser.add_argument("-o", "--output", type=str, help="Output CSV export path")
    parser.add_argument("-p", "--proxy", type=str,
                        help="Proxy URL (http://user:pass@ip:port or ip:port:user:pass)")
    parser.add_argument("--proxy-file", type=str, help="Path to file containing proxies (1 per line)")
    parser.add_argument("--no-proxy", "--direct", action="store_true",
                        help="Disable proxies, connect directly")
    parser.add_argument("--db-path", type=str,
                        help="Local SQLite path (default: $LEADPULSE_DB_PATH or <data-dir>/leads.db)")
    parser.add_argument("--no-deep-crawl", action="store_true",
                        help="Never visit lead websites: Google Maps extraction "
                             "+ Supabase sync only (emails/socials come from a "
                             "separate enrichment run). Default: deep-crawl on.")
    parser.add_argument("--idle", action="store_true",
                        help="Stay running after the batch finishes (tmux log viewing). "
                             "Default: exit when done, for systemd/CI/automation.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cli", action="store_true", help="Force CLI mode")
    mode.add_argument("--gui", action="store_true", help="Force GUI mode")
    parser.add_argument("--install-browsers", action="store_true",
                        help="Install Playwright Chromium browser binaries")
    return parser


def _read_queries(path):
    queries = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            q = line.strip()
            if q and not q.startswith("#"):
                queries.append(q)
    return queries


def run_cli_mode(args):
    """Headless CLI/server mode. Returns a process exit code."""
    if args.install_browsers:
        from scraper import ensure_playwright_browsers
        print("Installing Playwright Chromium browser binaries...")
        return 0 if ensure_playwright_browsers() else 1

    queries = []
    if args.query:
        queries.append(args.query.strip())
    target_query_file = None
    if args.file:
        if not os.path.exists(args.file):
            print(f"❌ Error: Queries file not found at path: {args.file}")
            return 1
        queries.extend(_read_queries(args.file))
        target_query_file = args.file
    if not queries and os.path.exists("queries.txt"):
        print("ℹ️  No --query or --file specified. Reading queries from 'queries.txt'...")
        queries = _read_queries("queries.txt")
        target_query_file = "queries.txt"
    if not queries:
        print("\n❌ Error: No search queries provided!")
        print("Usage examples:")
        print("  LeadPulse-Server --query 'dentists in manchester'")
        print("  LeadPulse-Server --file queries.txt --max-results 50 --output results.csv\n")
        return 1

    from scraper import MapsScraper
    from database import DatabaseManager

    output_path = args.output or os.path.join(app_paths.data_dir(), "google_maps_leads.csv")
    parent = os.path.dirname(os.path.abspath(output_path))
    os.makedirs(parent, exist_ok=True)

    max_res_display = "UNLIMITED (Scrape until end of list)" if args.max_results <= 0 else args.max_results
    print("\n" + "=" * 75)
    print(" 🚀 LeadPulse Enterprise Extractor - Headless Server Mode")
    print("=" * 75)
    print(f" 📌 Total Queries to Extract : {len(queries)}")
    print(f" 🎯 Max Results per Query   : {max_res_display}")
    print(f" 💾 CSV Export Path         : {os.path.abspath(output_path)}")
    print(f" 🕷️ Deep Crawl              : {'OFF (--no-deep-crawl)' if args.no_deep_crawl else 'ON'}")
    print("=" * 75 + "\n")

    logs_dir = os.path.join(app_paths.data_dir(), "logs")
    os.makedirs(logs_dir, exist_ok=True)
    log_name = "scraper.log"
    if args.file:
        log_name = "worker_" + os.path.basename(args.file).replace(".", "_") + ".log"
    log_file_path = os.path.join(logs_dir, log_name)
    file_handler = logging.FileHandler(log_file_path, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
    logging.getLogger().addHandler(file_handler)
    logging.info("Logging activity to persistent disk log file: %s", log_file_path)

    db = DatabaseManager(db_path=args.db_path)
    scraper = MapsScraper(proxy_list=args.proxy, proxy_file=args.proxy_file,
                          no_proxy=args.no_proxy, db=db,
                          deep_crawl=not args.no_deep_crawl)
    total_extracted = 0

    async def cli_callback(item, meta):
        nonlocal total_extracted
        total_extracted += 1
        social_count = sum(1 for p in ("facebook", "instagram", "linkedin", "twitter", "youtube")
                           if item.get(p, "N/A") != "N/A")
        print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] "
              f"[{meta['current_count']}/{meta['max_results']}] Extracted: "
              f"{item.get('name', 'N/A')} | 📞 {item.get('phone', 'N/A')} | "
              f"✉️ {item.get('email', 'N/A')}"
              + (f" | 📲 {social_count} socials" if social_count else "")
              + f" | ⭐ {item.get('rating', '0.0')} ({item.get('reviews', '0')} rev)")

    async def main_async():
        retry_count = 0
        while True:
            try:
                await scraper.scrape_maps(
                    queries, total_results=args.max_results, callback=cli_callback,
                    headless=True, proxy_list=args.proxy, proxy_file=args.proxy_file,
                    no_proxy=args.no_proxy, query_file=target_query_file)
                return True
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception as exc:
                retry_count += 1
                logging.error("Uncaught exception in scraper loop (Attempt %d): %s",
                              retry_count, exc, exc_info=True)
                if retry_count >= 10:
                    logging.critical("Max auto-restarts exceeded. Stopping worker loop.")
                    return False
                print(f"\n⚠️ Unexpected error: {exc}. Auto-restarting engine in 5 seconds...")
                await asyncio.sleep(5)

    exit_code = 0
    # SIGTERM (systemd/docker stop) should behave like Ctrl-C, not a hard kill
    # mid-write.
    def _sigterm(signum, frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _sigterm)
    except (ValueError, OSError, AttributeError):
        pass  # not main thread / unsupported platform

    try:
        if not asyncio.run(main_async()):
            exit_code = 1
    except (KeyboardInterrupt, asyncio.CancelledError):
        print("\n⚠️ Extraction stopped by user.")
        exit_code = 130
    except Exception as e:
        print(f"\n⚠️ Extraction process finished with error: {e}")
        exit_code = 1
    finally:
        logging.getLogger().removeHandler(file_handler)
        file_handler.close()

    print("\n" + "=" * 75)
    print(f" ✅ Extraction Batch Completed! Total leads processed: {total_extracted}")
    if db.export_to_csv(output_path):
        print(f" 📁 All leads saved to CSV: {os.path.abspath(output_path)}")
    print("=" * 75 + "\n")
    print(f" 📌 Worker log file saved at: {log_file_path}")

    if args.idle:
        print(" ℹ️ Idle mode (--idle): staying alive for log viewing. Ctrl-C to exit.")
        try:
            import time
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    return exit_code


def run_gui_mode():
    from gui import ModernMapsExtractor
    from PySide6.QtWidgets import QApplication
    from PySide6.QtGui import QIcon

    app = QApplication(sys.argv)
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "FixareStudio.LeadPulse.Extractor.1.0")
        except Exception:
            pass
    for icon_file in ("icon.png", "icon.ico", "icon.icns"):
        icon_path = get_resource_path(icon_file)
        if os.path.exists(icon_path):
            app.setWindowIcon(QIcon(icon_path))
            break
    window = ModernMapsExtractor()
    window.show()
    return app.exec()


def decide_mode(args, environ=None, platform=None):
    """'gui' or 'cli'. Explicit flags win; CLI work flags imply CLI."""
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    if args.gui:
        return "gui"
    if args.cli or args.query or args.file or args.install_browsers:
        return "cli"
    if platform.startswith("linux") and not (environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")):
        return "cli"
    return "gui"


def main(argv=None, force_cli=False):
    args = build_parser().parse_args(argv)
    if force_cli:
        args.cli, args.gui = True, False
    if decide_mode(args) == "cli":
        return run_cli_mode(args)
    try:
        return run_gui_mode()
    except Exception as gui_err:
        # No display / PySide6 missing in a desktop build: fall back to CLI
        # only if the user actually gave us work; otherwise report clearly.
        print(f"⚠️ Unable to initialize GUI ({gui_err}).")
        if args.query or args.file or os.path.exists("queries.txt"):
            print("Falling back to Headless CLI Mode...")
            return run_cli_mode(args)
        print("Run with --cli --query '...' or install a display/PySide6 for GUI mode.")
        return 1


if __name__ == "__main__":
    sys.exit(main())

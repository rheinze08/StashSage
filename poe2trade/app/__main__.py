"""
Unified launcher for StashSage.

- Loads config from disk.
- Starts background services.
- Launches the Tkinter GUI in the main thread.
"""

from pathlib import Path
import argparse
import json
import logging
import multiprocessing
import os
import sys
from logging.handlers import RotatingFileHandler

from poe2trade import __build_commit__, __build_date__, __version__, use_dev


def _user_log_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.getenv("APPDATA", Path.home() / "AppData" / "Roaming"))
    else:
        base = Path.home() / ".StashSage"
    return base / "StashSage" / "logs" if sys.platform == "win32" else base / "logs"


def _configure_startup_logging() -> Path | None:
    """Best-effort file logging before the heavy GUI imports run."""
    try:
        log_dir = _user_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "app.log"
        handler = RotatingFileHandler(
            log_path,
            maxBytes=1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
        root_logger = logging.getLogger()
        root_logger.setLevel(logging.INFO)
        if not any(
            isinstance(existing, RotatingFileHandler)
            and getattr(existing, "baseFilename", None) == str(log_path)
            for existing in root_logger.handlers
        ):
            root_logger.addHandler(handler)
        return log_path
    except Exception:
        return None


def _show_startup_error(message: str) -> None:
    try:
        from tkinter import messagebox

        messagebox.showerror("StashSage Startup Error", message)
    except Exception:
        pass


def _handle_version_probe(argv: list[str]) -> bool:
    """Return the runtime version without starting the GUI."""
    if "--version" in argv:
        print(__version__)
        return True

    try:
        idx = argv.index("--write-version")
    except ValueError:
        return False

    if idx + 1 >= len(argv):
        raise SystemExit("--write-version requires an output path")

    Path(argv[idx + 1]).write_text(
        f"{__version__}\n{__build_date__}\n{__build_commit__}\n",
        encoding="utf-8",
    )
    return True


def _claim_single_instance() -> bool:
    """Return ``True`` when this launch should start the GUI.

    A second launch hands off to the copy already running (which brings its
    window forward) instead of starting another one alongside it.
    """
    from poe2trade.app import single_instance

    try:
        if single_instance.acquire():
            return True
    except Exception:
        logging.warning("Single-instance check failed; starting anyway", exc_info=True)
        return True
    if single_instance.request_show_existing():
        logging.info("StashSage is already running; asked it to show its window")
        return False
    logging.warning("StashSage is already running but did not answer a show request")
    _show_startup_error(
        "StashSage is already running but isn't responding.\n\n"
        "Exit it from the system tray (or end StashSage in Task Manager), "
        "then start it again."
    )
    return False


def _is_self_test_update(argv: list[str]) -> bool:
    return "--self-test-update" in argv


def _run_update_self_test(argv: list[str]) -> int:
    """Headless update against a local manifest (see ``update_self_test``)."""
    parser = argparse.ArgumentParser(prog="StashSage --self-test-update")
    parser.add_argument("--self-test-update", dest="manifest", required=True, metavar="MANIFEST")
    parser.add_argument("--self-test-stage-dir", dest="stage_dir", metavar="DIR")
    parser.add_argument(
        "--relaunch-write-version",
        dest="relaunch_write_version",
        metavar="PATH",
        help="have the relaunched exe write its version to PATH and exit",
    )
    ns = parser.parse_args(argv)
    relaunch_args = (
        ["--write-version", ns.relaunch_write_version] if ns.relaunch_write_version else []
    )
    from poe2trade.app import update_self_test

    return update_self_test.run_self_test_update(
        Path(ns.manifest),
        stage_dir=Path(ns.stage_dir) if ns.stage_dir else None,
        relaunch_args=relaunch_args,
    )


def _is_stash_scrape_cli(argv: list[str]) -> bool:
    return bool(argv) and (argv[0] == "stash-scrape" or "--stash-scrape" in argv)


def _category_args(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    categories: list[str] = []
    for raw in values:
        for part in str(raw).split(","):
            value = part.strip()
            if value:
                categories.append(value)
    if len(categories) == 1 and categories[0].lower() == "all":
        return None
    return categories or None


def _run_stash_scrape_cli(argv: list[str]) -> int:
    args = list(argv)
    if args and args[0] == "stash-scrape":
        args = args[1:]
    args = [arg for arg in args if arg != "--stash-scrape"]

    parser = argparse.ArgumentParser(
        prog="StashSage stash-scrape",
        description="Run Stash Scrape without launching the Tk UI.",
    )
    parser.add_argument(
        "--username",
        default=None,
        help="Path of Exile account name for the Trade API user agent and account filter.",
    )
    parser.add_argument(
        "--output",
        "--save-dir",
        dest="output",
        help="Directory where scrape outputs should be written.",
    )
    parser.add_argument(
        "--categories",
        nargs="*",
        default=None,
        help="Categories to scrape, comma-separated or space-separated. Use 'all' or omit to scrape all.",
    )
    parser.add_argument(
        "--listing-type",
        choices=("merchant", "all"),
        default="merchant",
        help="Use merchant tabs only or all available listings.",
    )
    parser.add_argument(
        "--search-wait",
        type=int,
        default=None,
        help="Seconds to wait between category searches.",
    )
    parser.add_argument(
        "--json-summary",
        action="store_true",
        help="Print the final summary as JSON.",
    )
    parser.add_argument(
        "--list-categories",
        action="store_true",
        help="Print available stash scrape categories and exit.",
    )
    ns = parser.parse_args(args)

    from poe2trade.utils import scrape_stash_utils

    if ns.list_categories:
        print("\n".join(entry["name"] for entry in scrape_stash_utils.STASH_SCRAPE_SELECTIONS))
        return 0

    if not ns.output:
        parser.error("--output is required unless --list-categories is used")

    categories = _category_args(ns.categories)

    # A CLI invocation has no long-lived GUI startup phase, so refresh once
    # here. The scrape itself still performs only local validation.
    registry = scrape_stash_utils.refresh_trade_category_registry(ns.username or None)
    if registry.warning:
        print(
            f"[stash] trade category registry: {registry.source} ({registry.warning})",
            file=sys.stderr,
        )

    def _progress(event: str, payload: dict[str, object]) -> None:
        if event == "start":
            selections = ", ".join(map(str, payload.get("selections") or []))
            print(f"[stash] starting: {selections}")
        elif event == "selection_result":
            print(f"[stash] {payload.get('selection')}: {payload.get('items', 0)} items")
        elif event == "stage":
            print(f"[stash] {payload.get('selection')}: {payload.get('stage')}")
        elif event in {"completed", "stopped", "error"}:
            message = payload.get("message") or event
            print(f"[stash] {message}")

    try:
        summary = scrape_stash_utils.run_stash_scrape(
            ns.username or None,
            ns.output,
            item_categories=categories,
            listing_type=ns.listing_type,
            prompt_before_clear=False,
            progress_callback=_progress,
            search_wait=ns.search_wait,
        )
    except Exception as exc:
        print(f"[stash] failed: {exc}", file=sys.stderr)
        return 1

    if ns.json_summary:
        print(json.dumps(summary, indent=2, default=str))
    else:
        print(f"[stash] league: {summary.get('league') or 'Unknown'}")
        print(
            "[stash] done: "
            f"{summary.get('processed_categories', 0)} categories, "
            f"{summary.get('items', 0)} items, "
            f"{summary.get('errors', 0)} errors"
        )
        final_csv = summary.get("final_csv")
        if final_csv:
            print(f"[stash] final csv: {final_csv}")
    return 0 if not summary.get("errors") else 1


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if _handle_version_probe(argv):
        return
    no_update = "--no-update" in argv
    if no_update:
        argv = [arg for arg in argv if arg != "--no-update"]

    if _is_stash_scrape_cli(argv):
        raise SystemExit(_run_stash_scrape_cli(argv))

    log_path = _configure_startup_logging()
    if _is_self_test_update(argv):
        raise SystemExit(_run_update_self_test(argv))
    if not _claim_single_instance():
        return
    from poe2trade.app.config_manager import load_config

    if use_dev:
        from poe2trade.app.gui_tk_dev import run_tkinter_app
    else:
        from poe2trade.app.gui_tk import run_tkinter_app

    cfg = load_config()
    if no_update:
        cfg = dict(cfg)
        cfg["auto_update"] = False
        logging.info("Update checks disabled for this launch via --no-update")
    run_tkinter_app(cfg)


if __name__ == "__main__":
    # PyInstaller worker processes re-enter this executable. Without the
    # standard multiprocessing handoff, each worker starts another GUI.
    multiprocessing.freeze_support()
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        log_path = _configure_startup_logging()
        logging.exception("StashSage startup failed")
        suffix = f"\n\nA log was written to:\n{log_path}" if log_path else ""
        _show_startup_error(f"StashSage could not start:\n{exc}{suffix}")
        raise

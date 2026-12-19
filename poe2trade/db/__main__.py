import argparse
from contextlib import contextmanager
from datetime import datetime
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, List

from poe2trade import (
    poe2trade_root,
    jewel_list,
)

_ENV_CHECK_LABEL = "release environment check"
_ENV_CHECK_COMMAND = [sys.executable, "tools/check_release_env.py"]
_release_environment_checked = False


def _check_release_environment_first(argv: list[str]) -> None:
    """Run the release environment check before the pipeline imports below.

    Those imports load pyautogui, selenium, pandas, xgboost and the rest at
    module level. An interpreter missing any one of them died here with a
    ModuleNotFoundError naming only that one, so ``test`` never reached the
    check that names every gap. The check uses the stdlib only, so it can run
    first. Only an explicit ``test`` runs it here. Training runs do not import
    the release-only pins (boto3, dnspython, psycopg) and keep their
    behaviour, and ``all`` still runs the check at its test stage.
    """
    global _release_environment_checked
    if "test" not in (arg.lower() for arg in argv):
        return
    print(f"[test] {_ENV_CHECK_LABEL} (before the pipeline imports)")
    print(f"$ {' '.join(_ENV_CHECK_COMMAND)}", flush=True)
    result = subprocess.run(_ENV_CHECK_COMMAND, cwd=Path(poe2trade_root).parent, check=False)
    if result.returncode != 0:
        raise SystemExit(result.returncode)
    _release_environment_checked = True


if __name__ == "__main__":
    _check_release_environment_first(sys.argv[1:])

from poe2trade.db.combine_file_sets import main as combine_main
from poe2trade.db.categories import RAW_CATEGORY_FOLDERS
from poe2trade.db.league_paths import (
    available_leagues,
    configure_training_league,
    files_root,
    league_name,
    training_conversions_path,
)
from poe2trade.db.scrape_selenium_cat import main as scrape_selenium_main
from poe2trade.db.parse_cat import main as parse_main
from poe2trade.db.matrix_cat import main as matrix_main
from poe2trade.db.train_super_cat import main as train_super_main, _prompt_for_currency_check
from poe2trade.db.score_super_cat import main as score_super_main
from poe2trade.db.train_unsuper_cat import main as train_unsuper_main
from poe2trade.db.validate_cat import main as validate_main

ALL_ACTION_SEQUENCE = ["parse", "matrix", "train_super", "score_super", "train_unsuper", "validate", "test"]
ALL_CATEGORY_PRESET = list(RAW_CATEGORY_FOLDERS)

_PIPELINE_LOG_ROOT = Path(poe2trade_root) / "logs" / "db_pipeline_runs"
_PYTEST_VALIDATION_SCOPES = {
    "merge": [
        "tests/test_runtime_asset_resolution.py",
        "tests/test_updater.py",
        "tests/test_ml_super_utils.py",
        "tests/test_db_main.py",
    ],
    "all": ["tests"],
}

_RELEASE_TEST_COMMANDS = [
    # First, so an interpreter whose environment lacks a pinned distribution
    # fails in seconds with the package named instead of dying inside pytest
    # collection (the builds sync requirements.txt, but this gate runs first).
    # An explicit `test` has already run it before the pipeline imports.
    (_ENV_CHECK_LABEL, _ENV_CHECK_COMMAND),
    # Before pytest for the same reason: it takes seconds. The model sets are
    # git-ignored, so in a fresh clone this used to halt only after the full
    # suite. It now halts first and names every missing file.
    (
        "league model artifact validation",
        [sys.executable, "tools/validate_model_sets.py"],
    ),
    (
        "pytest",
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--ignore=tests/test_serve_asset_parity.py",
        ],
    ),
    (
        "base image/icon freshness check",
        [sys.executable, "-m", "poe2trade.utils.get_icon_utils", "--check"],
    ),
]


class _TeeStream:
    def __init__(self, *streams):
        self._streams = streams

    def write(self, data):
        for stream in self._streams:
            stream.write(data)
        if "\n" in data:
            self.flush()
        return len(data)

    def flush(self):
        for stream in self._streams:
            stream.flush()


def _new_pipeline_log_dir() -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    league = os.environ.get("POE2TRADE_TRAINING_LEAGUE", "").strip()
    path = _PIPELINE_LOG_ROOT / league / stamp if league else _PIPELINE_LOG_ROOT / stamp
    path.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _tee_output(log_path: Path):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", newline="") as log_file:
        original_stdout = sys.stdout
        original_stderr = sys.stderr
        sys.stdout = _TeeStream(original_stdout, log_file)
        sys.stderr = _TeeStream(original_stderr, log_file)
        try:
            yield
        finally:
            try:
                sys.stdout.flush()
            except Exception:
                pass
            try:
                sys.stderr.flush()
            except Exception:
                pass
            sys.stdout = original_stdout
            sys.stderr = original_stderr


def _run_logged_stage(stage_name: str, categories: list[str], message: str, func) -> Any:
    if _current_pipeline_log_dir is None:
        raise RuntimeError("pipeline log directory has not been initialized")
    log_path = _current_pipeline_log_dir / f"{stage_name}.txt"
    with _tee_output(log_path):
        print(f"[LOG] Writing {stage_name} output to {log_path}")
        print(message)
        return func(categories)


_current_pipeline_log_dir: Path | None = None


def _run_all_leagues(args: argparse.Namespace) -> int:
    """Run each league in an isolated interpreter and report every result."""
    leagues = available_leagues()
    if not leagues:
        print("No league input directories found under db/files.")
        return 2
    forwarded = list(args.actions)
    if args.tests is not None:
        forwarded.extend(["--tests", args.tests])
    if args.include_runeforged:
        forwarded.append("--include-runeforged")
    if args.clean_raw:
        forwarded.append("--clean-raw")
    results: list[tuple[str, int]] = []
    for league_id in leagues:
        print(f"\n[LEAGUE] Starting {league_id} ({league_name(league_id)})")
        completed = subprocess.run(
            [sys.executable, "-m", "poe2trade.db", *forwarded, "--league", league_id],
            cwd=Path(poe2trade_root).parent,
            check=False,
        )
        results.append((league_id, completed.returncode))
    print("\nMulti-league training summary:")
    for league_id, returncode in results:
        print(f"  {league_id}: {'OK' if returncode == 0 else f'FAILED ({returncode})'}")
    return 1 if any(returncode for _, returncode in results) else 0


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _existing_path(path: Path) -> Path:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def _preflight_disk_space(actions: list[str], categories: list[str]) -> None:
    heavy_actions = {
        "combine",
        "parse",
        "matrix",
        "train_super",
        "train_unsuper",
        "score_super",
        "validate",
    }
    if not any(action in heavy_actions for action in actions):
        return

    required_gb = _env_float("STASHSAGE_MIN_FREE_GB", 15.0)
    paths = [
        Path(poe2trade_root).parent,
        Path(os.environ.get("TEMP", Path.home())),
    ]
    if any(action in {"combine", "parse", "matrix"} for action in actions):
        paths.extend([
            files_root(package_root=poe2trade_root),
            Path(poe2trade_root) / "db" / "file_sets_to_combine",
        ])
    if any(action in {"score_super", "validate"} for action in actions):
        try:
            from poe2trade.utils.score_super_utils import get_scoring_output_dir

            paths.append(get_scoring_output_dir())
        except Exception:
            paths.append(Path(poe2trade_root) / "generated" / "super_models")

    checked: dict[str, float] = {}
    for path in paths:
        probe = _existing_path(path)
        key = probe.anchor or str(probe)
        if key in checked:
            continue
        usage = shutil.disk_usage(probe)
        checked[key] = usage.free / (1024 ** 3)

    too_low = {key: free for key, free in checked.items() if free < required_gb}
    if not too_low:
        return

    free_text = ", ".join(f"{key} {free:.1f} GB free" for key, free in sorted(checked.items()))
    cats = f"{len(categories)} categor{'y' if len(categories) == 1 else 'ies'}"
    raise SystemExit(
        "[DISK] Refusing to start heavy db pipeline stages "
        f"({', '.join(actions)} for {cats}). "
        f"Need at least {required_gb:.1f} GB free on every involved drive; found {free_text}. "
        "Free space first, run fewer categories, or set STASHSAGE_MIN_FREE_GB to override intentionally."
    )


def _train_super_stage(categories: list[str]) -> None:
    """Run supervised training without its own currency prompt.

    The currency-confirmation prompt is shown once at the very start of the
    pipeline (see ``main``), so we suppress train_super's built-in prompt here
    to avoid prompting twice. Direct ``train_super_cat.main`` calls still prompt.
    """
    train_super_main(categories, prompt_for_currency_check=False)


def _validate_with_pdf(categories: list[str]) -> None:
    """Run the validation stage and always emit its PDF next to the
    score_super report (``poe2trade/generated/super_models/validation_report.pdf``)."""
    # Imported lazily so `python -m poe2trade.db` can be loaded in lightweight
    # contexts (e.g. tests stubbing the db submodules) without pulling the full
    # scoring/config stack at module import time.
    from poe2trade.utils.score_super_utils import get_scoring_output_dir

    pdf_path = get_scoring_output_dir() / "validation_report.pdf"
    validate_main(categories, pdf_path=pdf_path)



def _run_pytest_validation(scope: str) -> None:
    """Run the developer regression suite requested by ``validate --tests``."""
    project_root = Path(poe2trade_root).parent
    targets = _PYTEST_VALIDATION_SCOPES[scope]
    cmd = [sys.executable, "-m", "pytest", *targets]
    print(f"$ {' '.join(cmd)}")
    result = subprocess.run(
        cmd,
        cwd=project_root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.returncode != 0:
        raise SystemExit(result.returncode)


def _run_release_test_command(label: str, cmd: list[str]) -> None:
    """Run one release-readiness command and stream its captured output."""
    project_root = Path(poe2trade_root).parent
    print(f"\n[test] {label}")
    print(f"$ {' '.join(cmd)}")
    result = subprocess.run(
        cmd,
        cwd=project_root,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.returncode != 0:
        raise SystemExit(result.returncode)


def _run_release_readiness_tests(_categories: list[str]) -> None:
    """Run local CI/release-readiness checks without regenerating artifacts."""
    for label, cmd in _RELEASE_TEST_COMMANDS:
        if label == _ENV_CHECK_LABEL and _release_environment_checked:
            print(f"\n[test] {label}: passed before the pipeline imports")
            continue
        _run_release_test_command(label, cmd)


def _clean_pipeline_artifacts(include_raw: bool = False) -> None:
    """Delete pipeline-generated artifacts for a fresh rebuild.

    Removes the derived file classes enumerated in ``poe2trade.db.artifacts``
    (feature matrices, trained models, scoring/report output, old run logs).
    With ``include_raw`` it also deletes raw scraped item JSON and the scrape
    staging dirs -- an explicit opt-in, since those are expensive to reacquire.

    The active pipeline log dir is preserved so this stage's own transcript (and
    any later stages in the same invocation) survive the sweep.
    """
    from poe2trade.db.artifacts import iter_artifact_paths

    active_log_dir = (
        _current_pipeline_log_dir.resolve()
        if _current_pipeline_log_dir is not None
        else None
    )
    paths = [
        p for p in iter_artifact_paths(
            include_raw=include_raw,
            league_id=os.environ.get("POE2TRADE_TRAINING_LEAGUE") or None,
        )
        if active_log_dir is None or p.resolve() != active_log_dir
    ]

    if not paths:
        print("[clean] No generated artifacts found; nothing to delete.")
        return

    file_count = sum(1 for p in paths if p.is_file())
    dir_count = len(paths) - file_count
    print(
        f"[clean] Removing {len(paths)} path(s): "
        f"{file_count} file(s), {dir_count} director(ies)."
    )
    if include_raw:
        print("[clean] --clean-raw: also removing raw scraped JSON and scrape staging dirs.")

    for path in paths:
        try:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except Exception as exc:  # pragma: no cover - defensive
            print(f"[clean] WARN could not remove {path}: {exc}")
    print("[clean] Done.")


def _migrate_jewel_jsons() -> None:
    """Copy raw jewel JSONs into the active training tree's base folders."""
    # A league run reads db/files/<league>. Writing these derived per-base
    # inputs to the legacy flat tree makes the later Jewel expansion see no
    # sources and quietly retain stale model artifacts from another league.
    files_dir = files_root(package_root=poe2trade_root)
    jewel_dir = next(
        (path for path in (files_dir / "jewels", files_dir / "Jewel") if path.is_dir()),
        None,
    )
    if jewel_dir is None:
        return
    for src in sorted(jewel_dir.glob("*.json")):
        base = src.stem.strip()
        if not base:
            continue
        dst_dir = files_dir / base
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst_dir / src.name)
        except OSError:
            continue


def _json_head(path: Path, limit: int = 65536) -> str:
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def _copy_category_split(
    source_dir: Path,
    category_pattern: re.Pattern[str],
    destination_by_marker: dict[str, str],
) -> None:
    """Copy each raw JSON into a model folder selected from its item marker."""
    if not source_dir.is_dir():
        return
    for src in sorted(source_dir.glob("*.json")):
        match = category_pattern.search(_json_head(src))
        if match is None:
            print(f"[WARN] Could not classify category for {src}; skipping split copy.")
            continue
        destination_name = destination_by_marker.get(match.group(1).lower())
        if destination_name is None:
            print(f"[WARN] Unsupported category marker in {src}: {match.group(1)!r}")
            continue
        destination_dir = source_dir.parent / destination_name
        try:
            destination_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, destination_dir / src.name)
        except OSError as exc:
            print(f"[WARN] Could not prepare {src} for {destination_name}: {exc}")


def _migrate_mace_jsons() -> None:
    """Split combined raw ``maces`` into one-hand and two-hand model inputs."""
    files_dir = files_root(package_root=poe2trade_root)
    _copy_category_split(
        files_dir / "maces",
        re.compile(r'"name"\s*:\s*"\[Mace\|(One Hand Mace|Two Hand Mace)\]"', re.I),
        {
            "one hand mace": "Mace_One_Hand_Mace",
            "two hand mace": "Mace_Two_Hand_Mace",
        },
    )


def _migrate_sword_jsons() -> None:
    """Split combined raw ``swords`` into one-hand and two-hand model inputs.

    Swords are expected to follow the mace convention: one trade category
    whose first property is ``[Sword|One Hand Sword]`` or
    ``[Sword|Two Hand Sword]``. That marker is inferred from maces until the
    trade API lists swords; a file with any other marker is skipped with a
    warning rather than trained under a guessed model.
    """
    files_dir = files_root(package_root=poe2trade_root)
    _copy_category_split(
        files_dir / "swords",
        re.compile(r'"name"\s*:\s*"\[Sword\|(One Hand Sword|Two Hand Sword)\]"', re.I),
        {
            "one hand sword": "Sword_One_Hand_Sword",
            "two hand sword": "Sword_Two_Hand_Sword",
        },
    )


def _migrate_shield_jsons() -> None:
    """Split combined raw ``shields`` into Shield and Buckler model inputs."""
    files_dir = files_root(package_root=poe2trade_root)
    _copy_category_split(
        files_dir / "shields",
        re.compile(r'"name"\s*:\s*"\[(Shield|Buckler)\]"', re.I),
        {"shield": "Shield", "buckler": "Buckler"},
    )


def _migrate_tablet_jsons() -> None:
    """Split legacy ``db/files/Tablet/*.json`` into per-family folders.

    Tablet data was originally collected into one category folder, while
    tablet pricing models are intentionally trained per family. Keep the raw
    JSON files intact and copy each file into the folder whose
    model category is derived from its ``*_Tablet.json`` filename.
    """
    files_dir = files_root(package_root=poe2trade_root)
    tablet_dir = files_dir / "Tablet"
    if not tablet_dir.is_dir():
        return
    for src in sorted(tablet_dir.glob("*.json")):
        stem = src.stem.strip()
        if not stem.lower().endswith("_tablet"):
            continue
        family = stem[:-len("_Tablet")].strip()
        if not family:
            continue
        dst_dir = files_dir / f"Tablet_{family}"
        try:
            dst_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst_dir / src.name)
        except OSError:
            continue


def _prepare_category_sources(categories: List[str]) -> None:
    """Prepare combined raw folders that intentionally train multiple models."""
    tokens = {str(category).strip().lower() for category in categories}
    if tokens.intersection({"jewel", "jewels"}):
        _migrate_jewel_jsons()
    if any(token == "tablet" or token.startswith("tablet_") for token in tokens):
        _migrate_tablet_jsons()
    if "maces" in tokens:
        _migrate_mace_jsons()
    if "swords" in tokens:
        _migrate_sword_jsons()
    if "shields" in tokens:
        _migrate_shield_jsons()


def _expand_categories(categories: List[str]) -> List[str]:
    """Expand special category tokens into concrete categories.

    - "jewels" => individual jewel subtypes from poe2trade.__init__.jewel_list
    - "Tablet" => existing per-family Tablet_* folders
    - "maces" => separate one-hand and two-hand mace model folders
    - "swords" => separate one-hand and two-hand sword model folders
    - "shields" => separate shield and buckler model folders
    """
    out: List[str] = []
    for c in categories:
        token = str(c).strip().lower()
        if token in {"jewel", "jewels"}:
            out.extend([str(s).strip() for s in (jewel_list or []) if str(s).strip()])
        elif token in {"tablet", "tablets"}:
            files_dir = files_root(package_root=poe2trade_root)
            tablet_dirs = sorted(
                p.name for p in files_dir.glob("Tablet_*") if p.is_dir()
            )
            out.extend(tablet_dirs or [c])
        elif token == "maces":
            out.extend(["Mace_One_Hand_Mace", "Mace_Two_Hand_Mace"])
        elif token == "swords":
            out.extend(["Sword_One_Hand_Sword", "Sword_Two_Hand_Sword"])
        elif token == "shields":
            out.extend(["Shield", "Buckler"])
        else:
            out.append(c)
    return out

def main():
    """
    Run the poe2trade.db pipeline with multiple actions.

    Example usage:
      python -m poe2trade.db parse matrix train_super score_super Body_Armour Boots
      python -m poe2trade.db train_unsuper Amulet Ring
    """
    parser = argparse.ArgumentParser(
        description=(
            "Run poe2trade.db pipeline actions: clean, parse, matrix, train_super, "
            "score_super, train_unsuper, validate, test, combine"
        )
    )
    # All positional arguments are parsed; valid actions are those that appear in the known list.
    parser.add_argument(
        "actions",
        nargs="+",
        help=(
            "Actions to perform: clean, parse, matrix, train_super, score_super, "
            "train_unsuper, validate, test, combine, or 'all'. 'clean' always runs "
            "first regardless of position (e.g. 'clean combine all')."
        ),
    )
    # --model is retained for compatibility but ignored.
    parser.add_argument(
        "--model", type=str, default="all",
        help="(Ignored) All models are now run."
    )
    parser.add_argument(
        "--tests",
        nargs="?",
        const="merge",
        default=None,
        choices=sorted(_PYTEST_VALIDATION_SCOPES),
        metavar="SCOPE",
        help="After validation, run pytest regression checks. Scopes: merge (default) or all.",
    )
    parser.add_argument(
        "--include-runeforged",
        action="store_true",
        help="Include Runeforged item JSONs during parse.",
    )
    parser.add_argument(
        "--clean-raw",
        action="store_true",
        help=(
            "When the 'clean' action is requested, also delete raw scraped item "
            "JSON and scrape staging dirs (expensive to reacquire; off by default)."
        ),
    )
    league_group = parser.add_mutually_exclusive_group()
    league_group.add_argument(
        "--league",
        choices=available_leagues(),
        help="Read db/files/<league> and write db/model_sets/<league>.",
    )
    league_group.add_argument(
        "--all-leagues",
        action="store_true",
        help="Run the requested action sequence once for every configured league.",
    )

    args = parser.parse_args()

    if args.all_leagues:
        raise SystemExit(_run_all_leagues(args))
    if args.league:
        selected = configure_training_league(args.league)
        print(
            f"[LEAGUE] {selected}: inputs={files_root(package_root=poe2trade_root)} "
            f"outputs={Path(poe2trade_root) / 'db' / 'model_sets' / selected}"
        )

    valid_actions = {
        "clean",
        "combine",
        "scrape_selenium",
        "parse",
        "matrix",
        "train_super",
        "score_super",
        "train_unsuper",
        "validate",
        "test",
    }
    actions_found = []
    categories = []
    all_requested = False

    # Process all positional arguments: if the arg is a valid action, record it; otherwise, treat it as a category.
    for arg in args.actions:
        arg_low = arg.lower()
        if arg_low == "all":
            all_requested = True
            continue
        if arg_low in valid_actions:
            actions_found.append(arg_low)
        else:
            categories.append(arg)

    if all_requested:
        extra_categories = categories
        categories = list(ALL_CATEGORY_PRESET)
        for cat in extra_categories:
            if cat not in categories:
                categories.append(cat)

        extra_actions = [action for action in actions_found if action not in ALL_ACTION_SEQUENCE]
        actions_found = list(ALL_ACTION_SEQUENCE)
        for action in extra_actions:
            if action not in actions_found:
                actions_found.append(action)

    if not actions_found:
        # If no actions are provided, set defaults.
        print('No actions found...')

    if not categories and not {"validate", "test", "combine", "clean"}.intersection(actions_found):
        print("No categories provided.")
        return

    if args.league and any(action not in ("test", "clean") for action in actions_found):
        from poe2trade.utils.pricing_conversions import (
            read_conversion_manifest,
            training_manifest_from_scrape_snapshots,
            write_conversion_manifest,
        )

        expected = league_name(args.league)
        manifest_path = write_conversion_manifest(
            training_conversions_path(args.league),
            training_manifest_from_scrape_snapshots(files_root(), categories),
        )
        snapshot = read_conversion_manifest(manifest_path)
        if str(snapshot.get("league") or "").casefold() != expected.casefold():
            raise RuntimeError(f"scrape snapshots are for {snapshot.get('league')!r}, expected {expected!r}")
        print(
            f"[LEAGUE] Scrape-time rates for {snapshot['league']}: "
            f"1d={snapshot['divine_to_exalt']:g}e 1c={snapshot['chaos_to_exalt']:g}e "
            f"({manifest_path})"
        )

    global _current_pipeline_log_dir
    _current_pipeline_log_dir = _new_pipeline_log_dir()
    print(f"[LOG] Pipeline stage transcripts will be written to {_current_pipeline_log_dir}")

    # Prepare combined raw folders before expanding into model categories.
    _prepare_category_sources(categories)

    # Expand special categories (e.g., Jewel -> [Sapphire, Emerald, Ruby])
    categories = _expand_categories(categories)

    # Clean runs first (before the disk gate, so freeing space can let heavy
    # stages proceed, and before any stage regenerates artifacts). Chained runs
    # like `clean combine all` therefore start from a clean slate regardless of
    # where `clean` appears in the argument list.
    if "clean" in actions_found:
        _run_logged_stage(
            "clean",
            categories,
            "Cleaning generated pipeline artifacts...",
            lambda _categories: _clean_pipeline_artifacts(include_raw=args.clean_raw),
        )

    _preflight_disk_space(actions_found, categories)

    # Confirm currency conversion ratios once, up front, before ANY stage runs
    # (regardless of which stages were requested). Per-stage prompts (e.g. in
    # train_super) are suppressed so this fires exactly once per invocation.
    if any(action not in ("test", "clean") for action in actions_found):
        _prompt_for_currency_check()

    # Run each action as requested.
    if "combine" in actions_found:
        combined_categories = _run_logged_stage(
            "combine",
            categories,
            "Combining db file sets into db/files...",
            lambda cats: combine_main(cats, skip_runeforged=not args.include_runeforged),
        )
        _prepare_category_sources(combined_categories or [])
        if not categories:
            categories = _expand_categories(combined_categories or [])

    if "scrape_selenium" in actions_found:
        print(f"\nRunning scrape selenium for categories: {categories}")
        scrape_selenium_main(categories)

    if "parse" in actions_found:
        _run_logged_stage(
            "parse",
            categories,
            f"Running parse for categories: {categories}",
            lambda cats: parse_main(cats, skip_runeforged=not args.include_runeforged),
        )

    if "matrix" in actions_found:
        _run_logged_stage("matrix", categories, f"Creating feature matrix for categories: {categories}", matrix_main)

    if "train_super" in actions_found:
        _run_logged_stage(
            "train_super",
            categories,
            f"Training supervised models for categories: {categories}",
            _train_super_stage,
        )

    if "train_unsuper" in actions_found:
        _run_logged_stage(
            "train_unsuper",
            categories,
            f"Training unsupervised models for categories: {categories}",
            train_unsuper_main,
        )

    if "score_super" in actions_found:
        _run_logged_stage(
            "score_super",
            categories,
            f"Scoring supervised models for categories: {categories}",
            score_super_main,
        )

    if "validate" in actions_found:
        _run_logged_stage(
            "validate",
            categories,
            "Validating inference pipeline against sample items...",
            _validate_with_pdf,
        )

    if args.tests is not None:
        _run_logged_stage(
            "pytest",
            categories,
            f"Running pytest validation scope: {args.tests}",
            lambda _categories: _run_pytest_validation(args.tests),
        )

    if "test" in actions_found:
        _run_logged_stage(
            "test",
            categories,
            "Running local release-readiness checks...",
            _run_release_readiness_tests,
        )

if __name__ == "__main__":
    main()

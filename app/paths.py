"""Project layout: shareable code in ``app/``, user artifacts in ``user_workbooks/``."""

from __future__ import annotations

import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
USER_WORKBOOKS_DIR = PROJECT_ROOT / "user_workbooks"
ACTIVE_WORKBOOK_FILE = USER_WORKBOOKS_DIR / "active_workbook.json"
SHARED_IMAGES_DIR = USER_WORKBOOKS_DIR / "shared_images"
SAMPLES_DIR = USER_WORKBOOKS_DIR / "samples"
SCRIPT_RUNS_DIR = USER_WORKBOOKS_DIR / "script_runs"


def ensure_user_workbooks_dir() -> Path:
    """Create the user workbooks folder (and standard subfolders) on first run."""
    USER_WORKBOOKS_DIR.mkdir(parents=True, exist_ok=True)
    SHARED_IMAGES_DIR.mkdir(parents=True, exist_ok=True)
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    SCRIPT_RUNS_DIR.mkdir(parents=True, exist_ok=True)
    return USER_WORKBOOKS_DIR


def safe_workbook_stem(name: str) -> str:
    stem = Path(name).stem.strip() or "workbook"
    cleaned = re.sub(r"[^\w.\- ]+", "_", stem).strip(" ._")
    return cleaned or "workbook"


def workbook_session_dir(stem: str) -> Path:
    """Return a stable session folder per workbook; re-uploads overwrite the same directory."""
    ensure_user_workbooks_dir()
    dest = USER_WORKBOOKS_DIR / safe_workbook_stem(stem)
    dest.mkdir(parents=True, exist_ok=True)
    return dest


def new_workbook_session_dir(stem: str) -> Path:
    """Backward-compatible alias for :func:`workbook_session_dir`."""
    return workbook_session_dir(stem)


def parsed_output_path(filename: str, *, session_dir: Path | None = None) -> Path:
    """Path for a parser output file inside the user workbooks tree."""
    ensure_user_workbooks_dir()
    directory = session_dir if session_dir is not None else SCRIPT_RUNS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    return directory / filename


def resolve_source_workbook(name: str) -> Path:
    """Resolve a .twb/.twbx/.xml path, preferring files already in user_workbooks."""
    ensure_user_workbooks_dir()
    given = Path(name)
    names = [given.name]
    stem = given.stem or given.name
    for suffix in (".twb", ".twbx", ".xml"):
        names.append(f"{stem}{suffix}")
    unique_names: list[str] = []
    for item in names:
        if item not in unique_names:
            unique_names.append(item)

    search_roots = [SAMPLES_DIR, USER_WORKBOOKS_DIR, PROJECT_ROOT, APP_DIR]
    for filename in unique_names:
        direct = Path(filename)
        if direct.is_file():
            return direct.resolve()
        for root in search_roots:
            candidate = root / filename
            if candidate.is_file():
                return candidate.resolve()

    for filename in unique_names:
        matches = [path for path in USER_WORKBOOKS_DIR.rglob(filename) if path.is_file()]
        if matches:
            return matches[0].resolve()
    return given

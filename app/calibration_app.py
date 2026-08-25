"""Glass-morphism studio for workbook upload and per-dashboard calibration."""

from __future__ import annotations

import json
import shutil
import threading
import webbrowser
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template, request

from parse_tableau_pipeline import (
    build_calibration_plan,
    build_calibrated_layouts,
    launch_streamlit_viewer,
    load_workbook_name_catalog_csv,
    run_pipeline,
    save_active_workbook,
    save_calibration_file,
)
from paths import (
    APP_DIR,
    SHARED_IMAGES_DIR,
    ensure_user_workbooks_dir,
    new_workbook_session_dir,
    safe_workbook_stem,
)

UI_DIR = APP_DIR / "calibration_ui"
CALIBRATION_PORT = 8765

app = Flask(
    __name__,
    template_folder=str(UI_DIR / "templates"),
    static_folder=str(UI_DIR / "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024 * 1024

_lock = threading.Lock()


@dataclass
class StudioState:
    phase: str = "upload"
    error: str | None = None
    display_name: str = ""
    stem: str = ""
    xml_path: Path | None = None
    workbook_dir: Path | None = None
    session_dir: Path | None = None
    image_dir: Path | None = None
    image_dirs: list[Path] = field(default_factory=list)
    combined_path: Path | None = None
    names_csv: Path | None = None
    plan: list[dict[str, Any]] = field(default_factory=list)
    submitted: dict[str, dict[str, Any]] = field(default_factory=dict)
    submitted_order: list[str] = field(default_factory=list)
    editing: str | None = None
    launched: bool = False


STATE = StudioState()


def _find_workbook_xml(root: Path) -> Path:
    twb = sorted(root.rglob("*.twb"))
    if twb:
        return twb[0]
    xml_files = [
        path
        for path in sorted(root.rglob("*.xml"))
        if path.name.lower() not in {"manifest.xml"}
    ]
    if xml_files:
        return xml_files[0]
    raise ValueError("No .twb workbook was found inside the uploaded .twbx.")


def _find_image_dirs(root: Path) -> list[Path]:
    names = {"image", "images"}
    found: list[Path] = []
    seen: set[Path] = set()
    for path in root.rglob("*"):
        if not path.is_dir() or path.name.lower() not in names:
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        found.append(path)
    return found


def _safe_extract_zip(zip_path: Path, dest: Path) -> None:
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            target = (dest / info.filename).resolve()
            if not str(target).startswith(str(dest)):
                continue
            archive.extract(info, dest)


def ingest_uploaded_workbook(upload) -> dict[str, Any]:
    original_name = upload.filename or "workbook.twb"
    suffix = Path(original_name).suffix.lower()
    if suffix not in {".twb", ".twbx", ".xml"}:
        raise ValueError("Please upload a .twb or .twbx file.")

    stem = safe_workbook_stem(original_name)
    session_dir = new_workbook_session_dir(stem)

    upload_path = session_dir / f"upload{suffix}"
    upload.save(str(upload_path))

    if suffix == ".twbx":
        extract_dir = session_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(upload_path, extract_dir)
        xml_path = _find_workbook_xml(extract_dir)
        image_dirs = _find_image_dirs(extract_dir)
        workbook_dir = extract_dir
    else:
        xml_path = session_dir / f"{stem}{suffix}"
        shutil.copy2(upload_path, xml_path)
        image_dirs = _find_image_dirs(session_dir)
        workbook_dir = session_dir

    image_dir = image_dirs[0] if image_dirs else workbook_dir / "Image"
    return {
        "display_name": Path(original_name).name,
        "stem": xml_path.stem,
        "xml_path": xml_path,
        "workbook_dir": workbook_dir,
        "session_dir": session_dir,
        "image_dir": image_dir,
        "image_dirs": image_dirs,
    }


def _plan_by_name() -> dict[str, dict[str, Any]]:
    return {item["dashboard_name"]: item for item in STATE.plan}


def _current_dashboard_name() -> str | None:
    if STATE.editing and STATE.editing in _plan_by_name():
        return STATE.editing
    for item in STATE.plan:
        name = item["dashboard_name"]
        if name not in STATE.submitted:
            return name
    return None


def public_state() -> dict[str, Any]:
    plan_map = _plan_by_name()
    completed = []
    for name in STATE.submitted_order:
        item = plan_map.get(name, {})
        record = STATE.submitted.get(name, {})
        completed.append(
            {
                "dashboard_name": name,
                "worksheet_name": item.get("worksheet_name") or record.get("reference_viewpoint"),
                "editing": STATE.editing == name,
            }
        )

    current_name = _current_dashboard_name()
    current = None
    if current_name and STATE.phase in {"calibrating", "launching"}:
        item = plan_map[current_name]
        saved = STATE.submitted.get(current_name)
        current = {
            "dashboard_name": item["dashboard_name"],
            "worksheet_name": item["worksheet_name"],
            "xml_x": item["xml_x"],
            "xml_y": item["xml_y"],
            "xml_w": item["xml_w"],
            "xml_h": item["xml_h"],
            "is_editing": STATE.editing == current_name,
            "values": (
                {
                    "x": saved["actual_x"],
                    "y": saved["actual_y"],
                    "w": saved["actual_w"],
                    "h": saved["actual_h"],
                }
                if saved
                else None
            ),
        }

    remaining = sum(1 for item in STATE.plan if item["dashboard_name"] not in STATE.submitted)
    return {
        "phase": STATE.phase,
        "error": STATE.error,
        "filename": STATE.display_name,
        "image_count": sum(1 for path in STATE.image_dirs if path.exists()),
        "completed": completed,
        "current": current,
        "remaining": remaining,
        "total": len(STATE.plan),
        "launched": STATE.launched,
        "streamlit_url": "http://localhost:8501",
    }


def _parse_bounds(payload: dict[str, Any]) -> dict[str, float]:
    bounds: dict[str, float] = {}
    aliases = {"x": "actual_x", "y": "actual_y", "w": "actual_w", "h": "actual_h"}
    for short, key in aliases.items():
        raw = payload.get(key, payload.get(short))
        if raw is None or str(raw).strip() == "":
            raise ValueError(f"Missing {short.upper()} value.")
        try:
            bounds[key] = float(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{short.upper()} must be a number.") from exc
    return bounds


def _finalize_and_launch() -> None:
    if STATE.combined_path is None or STATE.workbook_dir is None:
        raise RuntimeError("Workbook is not ready to calibrate.")

    combined = json.loads(STATE.combined_path.read_text(encoding="utf-8"))
    catalog: list[dict[str, Any]] = []
    if STATE.names_csv and STATE.names_csv.exists():
        catalog = load_workbook_name_catalog_csv(STATE.names_csv)

    calibrations_by_dashboard: dict[str, dict[str, Any]] = {}
    ordered: list[dict[str, Any]] = []
    for item in STATE.plan:
        name = item["dashboard_name"]
        record = STATE.submitted[name]
        calibrations_by_dashboard[name] = record
        ordered.append(record)

    calibrated = build_calibrated_layouts(
        combined,
        calibrations_by_dashboard,
        name_catalog=catalog,
    )
    stem = STATE.stem or STATE.combined_path.stem.replace("_combined_dashboards", "")
    calibration_path = STATE.workbook_dir / f"{stem}_calibration.json"
    layouts_path = STATE.workbook_dir / f"{stem}_calibrated_layouts.json"
    save_calibration_file(calibration_path, ordered)
    layouts_path.write_text(json.dumps(calibrated, indent=2, ensure_ascii=False), encoding="utf-8")

    image_dirs = [str(path) for path in STATE.image_dirs]
    for extra in (SHARED_IMAGES_DIR, SHARED_IMAGES_DIR / "Image"):
        if extra.exists() and str(extra) not in image_dirs:
            image_dirs.append(str(extra))

    save_active_workbook(
        {
            "xml_path": str(STATE.xml_path) if STATE.xml_path else None,
            "workbook_dir": str(STATE.workbook_dir),
            "image_dir": str(STATE.image_dir) if STATE.image_dir else None,
            "image_dirs": image_dirs,
            "calibrated_path": str(layouts_path),
            "names_csv": str(STATE.names_csv) if STATE.names_csv else None,
            "display_name": STATE.display_name,
        }
    )
    launch_streamlit_viewer(detached=True)
    STATE.launched = True
    STATE.phase = "launching"
    STATE.editing = None


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/state")
def api_state():
    with _lock:
        return jsonify(public_state())


@app.post("/api/upload")
def api_upload():
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify({"error": "Choose a .twb or .twbx file to begin."}), 400

    try:
        ingested = ingest_uploaded_workbook(upload)
        pipeline_result = run_pipeline(
            ingested["xml_path"],
            save_intermediates=True,
            output_dir=ingested["session_dir"],
        )
        plan = build_calibration_plan(pipeline_result["combined_dashboards"])
        combined_path = ingested["session_dir"] / f"{ingested['stem']}_combined_dashboards.json"
        names_csv = ingested["session_dir"] / f"{ingested['stem']}_names.csv"
        with _lock:
            STATE.phase = "calibrating"
            STATE.error = None
            STATE.display_name = ingested["display_name"]
            STATE.stem = ingested["stem"]
            STATE.xml_path = ingested["xml_path"]
            STATE.workbook_dir = ingested["session_dir"]
            STATE.session_dir = ingested["session_dir"]
            STATE.image_dir = ingested["image_dir"]
            STATE.image_dirs = ingested["image_dirs"]
            STATE.combined_path = combined_path
            STATE.names_csv = names_csv if names_csv.exists() else None
            STATE.plan = plan
            STATE.submitted = {}
            STATE.submitted_order = []
            STATE.editing = None
            STATE.launched = False
        return jsonify(public_state())
    except Exception as exc:
        with _lock:
            STATE.phase = "upload"
            STATE.error = str(exc)
        return jsonify({"error": str(exc)}), 400


@app.post("/api/submit")
def api_submit():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    if not dashboard_name:
        return jsonify({"error": "Dashboard name is required."}), 400

    with _lock:
        plan_map = _plan_by_name()
        if dashboard_name not in plan_map:
            return jsonify({"error": "Unknown dashboard."}), 400
        try:
            bounds = _parse_bounds(payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        item = plan_map[dashboard_name]
        STATE.submitted[dashboard_name] = {
            "dashboard_name": dashboard_name,
            "reference_viewpoint": item["worksheet_name"],
            **bounds,
        }
        if dashboard_name not in STATE.submitted_order:
            STATE.submitted_order.append(dashboard_name)
        if STATE.editing == dashboard_name:
            STATE.editing = None

        if len(STATE.submitted) == len(STATE.plan) and STATE.plan:
            try:
                _finalize_and_launch()
            except Exception as exc:
                STATE.error = str(exc)
                return jsonify({"error": str(exc)}), 500

        return jsonify(public_state())


@app.post("/api/edit")
def api_edit():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    with _lock:
        if dashboard_name not in STATE.submitted:
            return jsonify({"error": "Submit this dashboard before changing it."}), 400
        if STATE.launched:
            return jsonify({"error": "Calibration is locked after the viewer launches."}), 400
        STATE.editing = dashboard_name
        STATE.phase = "calibrating"
        return jsonify(public_state())


def run_calibration_ui(host: str = "127.0.0.1", port: int = CALIBRATION_PORT) -> None:
    ensure_user_workbooks_dir()
    url = f"http://{host}:{port}"
    print(f"Calibration studio: {url}")
    threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    run_calibration_ui()

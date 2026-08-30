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

from json_utils import sanitize_for_json
from parse_tableau_pipeline import (
    build_calibration_plan,
    build_calibrated_layouts,
    launch_streamlit_viewer,
    load_datasource_catalog,
    load_workbook_name_catalog_csv,
    load_worksheet_summary,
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
from status_log import begin_session, end_session, get_status_snapshot, log_status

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
    catalog_path: Path | None = None
    datasource_catalog: dict[str, Any] | None = None
    dataset_excel_path: Path | None = None
    worksheets_parsed_path: Path | None = None
    worksheet_tags_csv: Path | None = None
    worksheet_summary: dict[str, Any] | None = None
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

    log_status("Preparing workbook session folder (reuses the same folder on re-upload)...")
    stem = safe_workbook_stem(original_name)
    session_dir = new_workbook_session_dir(stem)

    log_status("Saving uploaded workbook file...")
    upload_path = session_dir / f"upload{suffix}"
    upload.save(str(upload_path))

    if suffix == ".twbx":
        log_status("Extracting .twbx package contents...")
        extract_dir = session_dir / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(upload_path, extract_dir)
        log_status("Locating workbook XML inside extracted package...")
        xml_path = _find_workbook_xml(extract_dir)
        log_status("Scanning packaged image asset folders...")
        image_dirs = _find_image_dirs(extract_dir)
        workbook_dir = extract_dir
    else:
        log_status("Copying standalone workbook XML into session folder...")
        xml_path = session_dir / f"{stem}{suffix}"
        shutil.copy2(upload_path, xml_path)
        log_status("Scanning session folder for image assets...")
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


def _datasource_public_summary() -> dict[str, Any] | None:
    catalog = STATE.datasource_catalog
    if not catalog:
        return None
    summary = catalog.get("summary") or {}
    datasource_rows = []
    for item in catalog.get("datasources", []):
        counts = item.get("counts") or {}
        datasource_rows.append({
            "datasource_name": item.get("datasource_name"),
            "connection_class": item.get("connection_class"),
            "dataset_types": item.get("dataset_types") or [],
            "requires_tableau_server": item.get("requires_tableau_server"),
            "counts": counts,
            "datasets": item.get("datasets") or [],
            "calculations": item.get("calculations") or [],
            "fields": item.get("fields") or [],
            "aliases": item.get("aliases") or [],
            "queries": item.get("queries") or [],
            "local_assets": item.get("local_assets") or [],
        })
    return sanitize_for_json({
        "summary": summary,
        "datasources": datasource_rows,
        "excel_path": str(STATE.dataset_excel_path) if STATE.dataset_excel_path else None,
        "catalog_path": str(STATE.catalog_path) if STATE.catalog_path else None,
    })


def _worksheets_public_summary() -> dict[str, Any] | None:
    if STATE.worksheet_summary:
        return sanitize_for_json(STATE.worksheet_summary)
    if STATE.worksheets_parsed_path and STATE.worksheet_tags_csv:
        if STATE.worksheets_parsed_path.exists() and STATE.worksheet_tags_csv.exists():
            return sanitize_for_json(
                load_worksheet_summary(STATE.worksheets_parsed_path, STATE.worksheet_tags_csv)
            )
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
        "datasources": _datasource_public_summary(),
        "worksheets": _worksheets_public_summary(),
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
        xml_path=STATE.xml_path,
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
            "catalog_path": str(STATE.catalog_path) if STATE.catalog_path else None,
            "dataset_excel_path": str(STATE.dataset_excel_path) if STATE.dataset_excel_path else None,
            "worksheets_parsed_path": str(STATE.worksheets_parsed_path) if STATE.worksheets_parsed_path else None,
            "worksheet_tags_csv": str(STATE.worksheet_tags_csv) if STATE.worksheet_tags_csv else None,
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


@app.get("/api/progress")
def api_progress():
    return jsonify(get_status_snapshot())


@app.get("/api/state")
def api_state():
    with _lock:
        return jsonify(public_state())


@app.post("/api/upload")
def api_upload():
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify({"error": "Choose a .twb or .twbx file to begin."}), 400

    begin_session()
    try:
        log_status("Receiving uploaded workbook file...")
        ingested = ingest_uploaded_workbook(upload)
        log_status("Running dashboard, layout, and datasource parsers...")
        pipeline_result = run_pipeline(
            ingested["xml_path"],
            save_intermediates=True,
            output_dir=ingested["session_dir"],
        )
        log_status("Building dashboard calibration plan...")
        plan = build_calibration_plan(pipeline_result["combined_dashboards"])
        combined_path = ingested["session_dir"] / f"{ingested['stem']}_combined_dashboards.json"
        names_csv = ingested["session_dir"] / f"{ingested['stem']}_names.csv"
        catalog_path = ingested["session_dir"] / f"{ingested['stem']}_datasource_catalog.json"
        dataset_excel = ingested["session_dir"] / f"{ingested['stem']}_tableau_parser_output.xlsx"
        worksheets_parsed = ingested["session_dir"] / f"{ingested['stem']}_worksheets_parsed.json"
        worksheet_tags_csv = ingested["session_dir"] / f"{ingested['stem']}_worksheet_tags.csv"
        datasource_catalog = pipeline_result.get("datasource_catalog")
        worksheet_summary = pipeline_result.get("worksheet_summary")
        if datasource_catalog is None and catalog_path.exists():
            datasource_catalog = load_datasource_catalog(catalog_path)
        if worksheet_summary is None and worksheets_parsed.exists() and worksheet_tags_csv.exists():
            worksheet_summary = load_worksheet_summary(worksheets_parsed, worksheet_tags_csv)
        if datasource_catalog is not None:
            datasource_catalog = sanitize_for_json(datasource_catalog)
        if worksheet_summary is not None:
            worksheet_summary = sanitize_for_json(worksheet_summary)
        log_status("Workbook parsing complete. Loading Data Sources review page...")
        with _lock:
            STATE.phase = "datasources"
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
            STATE.catalog_path = catalog_path if catalog_path.exists() else None
            STATE.datasource_catalog = datasource_catalog
            STATE.dataset_excel_path = dataset_excel if dataset_excel.exists() else None
            STATE.worksheets_parsed_path = worksheets_parsed if worksheets_parsed.exists() else None
            STATE.worksheet_tags_csv = worksheet_tags_csv if worksheet_tags_csv.exists() else None
            STATE.worksheet_summary = worksheet_summary
            STATE.plan = plan
            STATE.submitted = {}
            STATE.submitted_order = []
            STATE.editing = None
            STATE.launched = False
        return jsonify(sanitize_for_json(public_state()))
    except Exception as exc:
        log_status(f"Upload failed: {exc}")
        with _lock:
            STATE.phase = "upload"
            STATE.error = str(exc)
        return jsonify({"error": str(exc)}), 400
    finally:
        end_session()


@app.post("/api/datasources/continue")
def api_datasources_continue():
    with _lock:
        if STATE.phase not in {"datasources", "worksheets", "calibrating", "launching"}:
            return jsonify({"error": "Upload a workbook before continuing."}), 400
        STATE.phase = "worksheets"
        STATE.error = None
        return jsonify(sanitize_for_json(public_state()))


@app.post("/api/worksheets/continue")
def api_worksheets_continue():
    with _lock:
        if STATE.phase not in {"worksheets", "calibrating", "launching"}:
            return jsonify({"error": "Review worksheet info before continuing."}), 400
        STATE.phase = "calibrating"
        STATE.error = None
        return jsonify(sanitize_for_json(public_state()))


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

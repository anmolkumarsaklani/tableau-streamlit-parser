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
from werkzeug.exceptions import HTTPException

from json_utils import sanitize_for_json
from parse_tableau_pipeline import (
    build_calibration_plan,
    build_calibrated_layouts,
    build_filter_value_index,
    build_worksheet_filter_index,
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
from sheet_inspect_service import (
    accept_sheet_view,
    build_inspect_context,
    execute_sheet_preview,
    execute_sheet_preview_with_repair,
    list_dashboard_sheets,
    list_inspect_dashboards,
    load_accepted_registry,
    load_sheet_render_package,
    refine_sheet_code_via_zllama,
    reset_accepted_sheet_views,
    sheet_session_key,
)
from sheet_render_spec import generate_sheet_code_via_zllama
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


@app.errorhandler(HTTPException)
def _api_http_errors(exc: HTTPException):
    if request.path.startswith("/api/"):
        return jsonify({"error": exc.description or str(exc)}), exc.code
    return exc


@app.errorhandler(Exception)
def _api_uncaught_errors(exc: Exception):
    if request.path.startswith("/api/"):
        return jsonify({"error": str(exc) or "Server error."}), 500
    raise exc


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
    sheet_render_specs_path: Path | None = None
    sheet_render_package: dict[str, Any] | None = None
    inspect_sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    calibration_ready: bool = False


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
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise ValueError(
            "The uploaded .twbx file is not a valid Tableau package archive."
        ) from exc
    with archive:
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
        "package_path": upload_path if suffix == ".twbx" else None,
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


def _combined_dashboards() -> list[dict[str, Any]]:
    if STATE.combined_path and STATE.combined_path.exists():
        return json.loads(STATE.combined_path.read_text(encoding="utf-8"))
    return []


def _filter_value_index():
    if STATE.datasource_catalog:
        return build_filter_value_index(STATE.datasource_catalog)
    return None


def _worksheets_parsed() -> list[dict[str, Any]]:
    if not STATE.worksheets_parsed_path or not STATE.worksheets_parsed_path.exists():
        return []
    return json.loads(STATE.worksheets_parsed_path.read_text(encoding="utf-8"))


def _worksheet_filter_index():
    if not STATE.worksheets_parsed_path or not STATE.worksheets_parsed_path.exists():
        return {}
    worksheets = json.loads(STATE.worksheets_parsed_path.read_text(encoding="utf-8"))
    return build_worksheet_filter_index(worksheets)


def _session_accepted_keys() -> set[str]:
    return {
        key
        for key, session in STATE.inspect_sessions.items()
        if session.get("accepted")
    }


def _inspect_public_summary() -> dict[str, Any]:
    combined = _combined_dashboards()
    package = STATE.sheet_render_package or {"sheets": []}
    accepted_keys = _session_accepted_keys()
    dashboards = []
    for dashboard_name in list_inspect_dashboards(combined):
        sheets = list_dashboard_sheets(dashboard_name, package, combined)
        dashboards.append(
            {
                "dashboard_name": dashboard_name,
                "sheet_count": len(sheets),
                "accepted_count": sum(
                    1
                    for sheet in sheets
                    if sheet_session_key(dashboard_name, str(sheet.get("sheet_name"))) in accepted_keys
                ),
            }
        )
    return sanitize_for_json(
        {
            "ready": STATE.phase in {"inspect_sheets", "launching"} or STATE.calibration_ready,
            "dashboards": dashboards,
            "accepted_count": len(accepted_keys),
            "sheet_count": len(package.get("sheets") or []),
        }
    )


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
    if current_name and STATE.phase in {"calibrating", "inspect_sheets", "launching"}:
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
        "calibration_ready": STATE.calibration_ready,
        "image_count": sum(1 for path in STATE.image_dirs if path.exists()),
        "completed": completed,
        "current": current,
        "remaining": remaining,
        "total": len(STATE.plan),
        "launched": STATE.launched,
        "streamlit_url": "http://localhost:8501",
        "datasources": _datasource_public_summary(),
        "worksheets": _worksheets_public_summary(),
        "inspect": _inspect_public_summary(),
    }


def _public_state_response(status: int = 200):
    return jsonify(sanitize_for_json(public_state())), status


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


def _artifact_root() -> Path:
    if STATE.session_dir is not None:
        return STATE.session_dir
    if STATE.workbook_dir is None:
        raise RuntimeError("Workbook is not ready to calibrate.")
    return STATE.workbook_dir


def _inspect_workbook_refs() -> dict[str, Any]:
    return {
        "workbook_dir": _artifact_root(),
        "stem": STATE.stem,
    }


def _resolve_existing_artifact(
    current: Path | None,
    *,
    artifact_root: Path,
    glob_pattern: str,
) -> Path | None:
    if current is not None and current.exists():
        return current
    matches = sorted(artifact_root.glob(glob_pattern))
    return matches[0] if matches else None


def _persist_calibrated_workbook() -> Path:
    """Write calibration artifacts and point the Streamlit viewer at the active workbook."""
    if STATE.combined_path is None or STATE.workbook_dir is None:
        raise RuntimeError("Workbook is not ready to calibrate.")

    artifact_root = _artifact_root()
    combined = json.loads(STATE.combined_path.read_text(encoding="utf-8"))
    catalog_rows: list[dict[str, Any]] = []
    names_csv = _resolve_existing_artifact(STATE.names_csv, artifact_root=artifact_root, glob_pattern="*_names.csv")
    if names_csv is not None:
        catalog_rows = load_workbook_name_catalog_csv(names_csv)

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
        name_catalog=catalog_rows,
        xml_path=STATE.xml_path,
    )
    stem = STATE.stem or STATE.combined_path.stem.replace("_combined_dashboards", "")
    calibration_path = artifact_root / f"{stem}_calibration.json"
    layouts_path = artifact_root / f"{stem}_calibrated_layouts.json"
    save_calibration_file(calibration_path, ordered)
    layouts_path.write_text(json.dumps(calibrated, indent=2, ensure_ascii=False), encoding="utf-8")

    catalog_path = _resolve_existing_artifact(
        STATE.catalog_path,
        artifact_root=artifact_root,
        glob_pattern="*_datasource_catalog.json",
    )
    combined_path = _resolve_existing_artifact(
        STATE.combined_path,
        artifact_root=artifact_root,
        glob_pattern="*_combined_dashboards.json",
    )
    worksheets_parsed_path = _resolve_existing_artifact(
        STATE.worksheets_parsed_path,
        artifact_root=artifact_root,
        glob_pattern="*_worksheets_parsed.json",
    )
    worksheet_tags_csv = _resolve_existing_artifact(
        STATE.worksheet_tags_csv,
        artifact_root=artifact_root,
        glob_pattern="*_worksheet_tags.csv",
    )
    dataset_excel_path = _resolve_existing_artifact(
        STATE.dataset_excel_path,
        artifact_root=artifact_root,
        glob_pattern="*_tableau_parser_output.xlsx",
    )
    sheet_render_specs_path = _resolve_existing_artifact(
        STATE.sheet_render_specs_path,
        artifact_root=artifact_root,
        glob_pattern="*_sheet_render_specs.json",
    )

    image_dirs = [str(path) for path in STATE.image_dirs]
    for extra in (SHARED_IMAGES_DIR, SHARED_IMAGES_DIR / "Image"):
        if extra.exists() and str(extra) not in image_dirs:
            image_dirs.append(str(extra))

    save_active_workbook(
        {
            "xml_path": str(STATE.xml_path) if STATE.xml_path else None,
            "session_dir": str(artifact_root),
            "workbook_dir": str(STATE.workbook_dir),
            "image_dir": str(STATE.image_dir) if STATE.image_dir else None,
            "image_dirs": image_dirs,
            "calibrated_path": str(layouts_path),
            "combined_path": str(combined_path) if combined_path else None,
            "names_csv": str(names_csv) if names_csv else None,
            "catalog_path": str(catalog_path) if catalog_path else None,
            "dataset_excel_path": str(dataset_excel_path) if dataset_excel_path else None,
            "worksheets_parsed_path": str(worksheets_parsed_path) if worksheets_parsed_path else None,
            "worksheet_tags_csv": str(worksheet_tags_csv) if worksheet_tags_csv else None,
            "sheet_render_specs_path": str(sheet_render_specs_path) if sheet_render_specs_path else None,
            "accepted_sheet_views_path": str(
                artifact_root / f"{stem}_accepted_sheet_views.json"
            ),
            "display_name": STATE.display_name,
            "stem": stem,
        }
    )
    return layouts_path


def _ensure_streamlit_viewer_launched() -> None:
    if STATE.launched:
        return
    launch_streamlit_viewer(detached=True)
    STATE.launched = True


def _finalize_and_launch() -> None:
    _persist_calibrated_workbook()
    _ensure_streamlit_viewer_launched()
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
        return _public_state_response()


@app.post("/api/upload")
def api_upload():
    upload = request.files.get("file")
    if upload is None or not upload.filename:
        return jsonify({"error": "Choose a .twb or .twbx file to begin."}), 400

    try:
        begin_session()
        log_status("Receiving uploaded workbook file...")
        ingested = ingest_uploaded_workbook(upload)
        reset_accepted_sheet_views(ingested["workbook_dir"], ingested["stem"])
        log_status("Starting a fresh inspect session (cleared prior accepted sheet views)...")
        log_status("Running dashboard, layout, and datasource parsers...")
        pipeline_result = run_pipeline(
            ingested["xml_path"],
            save_intermediates=True,
            output_dir=ingested["session_dir"],
            package_workbook_path=ingested.get("package_path"),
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
            STATE.workbook_dir = ingested["workbook_dir"]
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
            STATE.sheet_render_specs_path = ingested["session_dir"] / f"{ingested['stem']}_sheet_render_specs.json"
            STATE.sheet_render_package = pipeline_result.get("sheet_render_specs")
            if STATE.sheet_render_package is None and STATE.sheet_render_specs_path.exists():
                STATE.sheet_render_package = load_sheet_render_package(
                    ingested["session_dir"],
                    ingested["stem"],
                )
            STATE.inspect_sessions = {}
            STATE.calibration_ready = False
        return _public_state_response()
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
        if STATE.phase not in {"datasources", "worksheets", "calibrating", "launching", "inspect_sheets"}:
            return jsonify({"error": "Upload a workbook before continuing."}), 400
        STATE.phase = "worksheets"
        STATE.error = None
        return _public_state_response()


@app.post("/api/worksheets/continue")
def api_worksheets_continue():
    with _lock:
        if STATE.phase not in {"worksheets", "calibrating", "launching", "inspect_sheets"}:
            return jsonify({"error": "Review worksheet info before continuing."}), 400
        STATE.phase = "calibrating"
        STATE.error = None
        return _public_state_response()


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
            STATE.calibration_ready = True
            STATE.phase = "inspect_sheets"
            STATE.error = None

        return _public_state_response()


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
        STATE.calibration_ready = False
        return _public_state_response()


@app.get("/api/inspect/dashboards/<dashboard_name>/sheets")
def api_inspect_dashboard_sheets(dashboard_name: str):
    with _lock:
        if not STATE.sheet_render_package:
            return jsonify({"error": "Sheet render specs are not loaded."}), 400
        sheets = list_dashboard_sheets(
            dashboard_name,
            STATE.sheet_render_package,
            _combined_dashboards(),
        )
        return jsonify({"dashboard_name": dashboard_name, "sheets": sheets})


@app.get("/api/inspect/context")
def api_inspect_context():
    dashboard_name = str(request.args.get("dashboard") or "").strip()
    sheet_name = str(request.args.get("sheet") or "").strip()
    with _lock:
        if not dashboard_name or not sheet_name:
            return jsonify({"error": "Dashboard and sheet are required."}), 400
        if not STATE.sheet_render_package or not STATE.workbook_dir or not STATE.stem:
            return jsonify({"error": "Sheet render specs are not loaded."}), 400
        session_key = sheet_session_key(dashboard_name, sheet_name)
        session = STATE.inspect_sessions.get(session_key) or {}
        try:
            context = build_inspect_context(
                dashboard_name=dashboard_name,
                sheet_name=sheet_name,
                sheet_package=STATE.sheet_render_package,
                accepted_registry=load_accepted_registry(STATE.workbook_dir, STATE.stem),
                inspect_sessions=STATE.inspect_sessions,
                combined_dashboards=_combined_dashboards(),
                datasource_catalog=STATE.datasource_catalog,
                filter_value_index=_filter_value_index(),
                worksheet_filter_index=_worksheet_filter_index(),
                worksheets_parsed=_worksheets_parsed(),
                applied_filters=session.get("applied_filters"),
                applied_parameters=session.get("applied_parameters"),
                prompt_override=session.get("prompt"),
                **_inspect_workbook_refs(),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 404
        return jsonify(context)


@app.put("/api/inspect/prompt")
def api_inspect_prompt():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    sheet_name = str(payload.get("sheet_name") or "").strip()
    prompt = str(payload.get("prompt") or "")
    view_description = str(payload.get("view_description") or "")
    with _lock:
        session_key = sheet_session_key(dashboard_name, sheet_name)
        session = STATE.inspect_sessions.setdefault(session_key, {})
        session["prompt"] = prompt
        session["view_description"] = view_description
        return jsonify({"ok": True, "session_key": session_key})


@app.post("/api/inspect/interpret-view")
def api_inspect_interpret_view():
    """Interpret view description into compact directives (intent agent)."""
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    sheet_name = str(payload.get("sheet_name") or "").strip()
    view_description = str(payload.get("view_description") or "").strip()
    if not dashboard_name or not sheet_name:
        return jsonify({"error": "Dashboard and sheet are required."}), 400
    if not view_description:
        return jsonify({"user_directive": None, "ok": True})

    with _lock:
        if not STATE.sheet_render_package:
            return jsonify({"error": "Sheet render specs are not loaded."}), 400
        sheet = next(
            (
                item
                for item in STATE.sheet_render_package.get("sheets") or []
                if item.get("sheet_name") == sheet_name
            ),
            None,
        )
        if sheet is None:
            return jsonify({"error": "Unknown sheet."}), 404
        from sheet_render_spec import enrich_sheet_spec_for_inspect
        from sheet_inspect_agents import interpret_view_directive

        enriched = enrich_sheet_spec_for_inspect(
            sheet,
            dashboard_name=dashboard_name,
            sheet_name=sheet_name,
            datasource_catalog=STATE.datasource_catalog,
            combined_dashboards=_combined_dashboards(),
            worksheets_parsed=_worksheets_parsed(),
            **_inspect_workbook_refs(),
        )
        session_key = sheet_session_key(dashboard_name, sheet_name)

    try:
        user_directive = interpret_view_directive(
            view_description,
            sheet_spec=enriched,
            env_path=APP_DIR / ".env",
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    with _lock:
        session = STATE.inspect_sessions.setdefault(session_key, {})
        session["view_description"] = view_description
        if user_directive:
            session["user_directive"] = user_directive
        return jsonify(sanitize_for_json({"ok": True, "user_directive": user_directive}))


@app.post("/api/inspect/generate-prompt")
def api_inspect_generate_prompt():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    sheet_name = str(payload.get("sheet_name") or "").strip()
    if not dashboard_name or not sheet_name:
        return jsonify({"error": "Dashboard and sheet are required."}), 400

    with _lock:
        if not STATE.sheet_render_package:
            return jsonify({"error": "Sheet render specs are not loaded."}), 400
        sheet = next(
            (
                item
                for item in STATE.sheet_render_package.get("sheets") or []
                if item.get("sheet_name") == sheet_name
            ),
            None,
        )
        if sheet is None:
            return jsonify({"error": "Unknown sheet."}), 404
        from sheet_render_spec import enrich_sheet_spec_for_inspect, generate_render_prompt_via_zllama

        enriched = enrich_sheet_spec_for_inspect(
            sheet,
            dashboard_name=dashboard_name,
            sheet_name=sheet_name,
            datasource_catalog=STATE.datasource_catalog,
            combined_dashboards=_combined_dashboards(),
            worksheets_parsed=_worksheets_parsed(),
            **_inspect_workbook_refs(),
        )
        session_key = sheet_session_key(dashboard_name, sheet_name)
        session = STATE.inspect_sessions.get(session_key) or {}
        view_description = str(payload.get("view_description") or session.get("view_description") or "")
        base_prompt = str(
            payload.get("base_prompt")
            or session.get("prompt")
            or enriched.get("render_prompt")
            or ""
        )
        parser_base_prompt = str(enriched.get("render_prompt") or "")

    priority_directive = None
    if view_description.strip():
        from sheet_inspect_agents import interpret_view_directive

        priority_directive = interpret_view_directive(
            view_description,
            sheet_spec=enriched,
            env_path=APP_DIR / ".env",
        )

    prompt, source, warning = generate_render_prompt_via_zllama(
        enriched_spec=enriched,
        base_prompt=base_prompt,
        view_description=view_description or None,
        priority_directive=priority_directive,
        env_path=APP_DIR / ".env",
    )
    prompt_changed = prompt.strip() != base_prompt.strip()

    with _lock:
        session = STATE.inspect_sessions.setdefault(session_key, {})
        session["prompt"] = prompt
        if view_description:
            session["view_description"] = view_description
        if priority_directive:
            session["user_directive"] = priority_directive
        return jsonify(
            sanitize_for_json(
                {
                    "session_key": session_key,
                    "prompt": prompt,
                    "base_prompt": parser_base_prompt,
                    "source": source,
                    "warning": warning,
                    "prompt_changed": prompt_changed,
                    "user_directive": priority_directive,
                }
            )
        )


@app.post("/api/inspect/generate")
def api_inspect_generate():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    sheet_name = str(payload.get("sheet_name") or "").strip()
    with _lock:
        if not STATE.sheet_render_package:
            return jsonify({"error": "Sheet render specs are not loaded."}), 400
        session_key = sheet_session_key(dashboard_name, sheet_name)
        session = STATE.inspect_sessions.get(session_key) or {}
        view_description = str(
            payload.get("view_description")
            if "view_description" in payload
            else session.get("view_description") or ""
        )
        if payload.get("prompt") is not None:
            prompt = str(payload.get("prompt") or "")
        else:
            prompt = str(session.get("prompt") or "")
        sheet = next(
            (
                item
                for item in STATE.sheet_render_package.get("sheets") or []
                if item.get("sheet_name") == sheet_name
            ),
            None,
        )
        if not prompt and sheet:
            prompt = str(sheet.get("render_prompt") or "")
        datasource_catalog = STATE.datasource_catalog
        combined_dashboards = _combined_dashboards()
        worksheets_parsed = _worksheets_parsed()
        cached_directive = str(session.get("user_directive") or "")

    from sheet_inspect_agents import build_priority_codegen_prompt, interpret_view_directive
    from sheet_render_spec import enrich_sheet_spec_for_inspect, generate_sheet_code_via_zllama

    user_directive = None
    if view_description.strip() and sheet:
        try:
            enriched_for_agent = enrich_sheet_spec_for_inspect(
                sheet,
                dashboard_name=dashboard_name,
                sheet_name=sheet_name,
                datasource_catalog=datasource_catalog,
                combined_dashboards=combined_dashboards,
                worksheets_parsed=worksheets_parsed,
                **_inspect_workbook_refs(),
            )
            user_directive = interpret_view_directive(
                view_description,
                sheet_spec=enriched_for_agent,
                env_path=APP_DIR / ".env",
            )
        except Exception as exc:
            return jsonify({"error": f"View description interpretation failed: {exc}"}), 500
    elif cached_directive:
        user_directive = cached_directive

    if not prompt and sheet:
        try:
            enriched = enrich_sheet_spec_for_inspect(
                sheet,
                dashboard_name=dashboard_name,
                sheet_name=sheet_name,
                datasource_catalog=datasource_catalog,
                combined_dashboards=combined_dashboards,
                worksheets_parsed=worksheets_parsed,
                **_inspect_workbook_refs(),
            )
            prompt = str(enriched.get("render_prompt") or prompt)
        except Exception as exc:
            return jsonify({"error": f"Could not load sheet render prompt: {exc}"}), 500

    llm_prompt = build_priority_codegen_prompt(
        compact_directive=user_directive,
        technical_prompt=prompt,
    )

    try:
        code = generate_sheet_code_via_zllama(llm_prompt, env_path=APP_DIR / ".env")
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    with _lock:
        session = STATE.inspect_sessions.setdefault(session_key, {})
        if view_description:
            session["view_description"] = view_description
        if user_directive:
            session["user_directive"] = user_directive
        session["prompt"] = prompt
        session["code"] = code
        session["iteration"] = int(session.get("iteration") or 0) + 1
        session.pop("preview_html", None)
        session.pop("preview_error", None)
        return jsonify(
            sanitize_for_json(
                {
                    "session_key": session_key,
                    "generated_code": code,
                    "iteration": session["iteration"],
                    "user_directive": user_directive,
                }
            )
        )


@app.post("/api/inspect/preview")
def api_inspect_preview():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    sheet_name = str(payload.get("sheet_name") or "").strip()
    applied_filters = payload.get("applied_filters") or {}
    applied_parameters = payload.get("applied_parameters") or {}
    code = str(payload.get("code") or "")
    with _lock:
        if not STATE.sheet_render_package:
            return jsonify({"error": "Sheet render specs are not loaded."}), 400
        from sheet_inspect_service import get_sheet_spec
        from sheet_render_spec import enrich_sheet_spec_for_inspect

        sheet_spec = get_sheet_spec(STATE.sheet_render_package, sheet_name)
        if sheet_spec is None:
            return jsonify({"error": "Unknown sheet."}), 404
        enriched_spec = enrich_sheet_spec_for_inspect(
            sheet_spec,
            dashboard_name=dashboard_name,
            sheet_name=sheet_name,
            datasource_catalog=STATE.datasource_catalog,
            combined_dashboards=_combined_dashboards(),
            worksheets_parsed=_worksheets_parsed(),
            **_inspect_workbook_refs(),
        )
        session_key = sheet_session_key(dashboard_name, sheet_name)
        session = STATE.inspect_sessions.setdefault(session_key, {})
        if not code:
            code = str(session.get("code") or "")
        session["applied_filters"] = applied_filters
        session["applied_parameters"] = applied_parameters
        auto_repair = bool(payload.get("auto_repair", True))
        max_repairs = int(payload.get("max_repairs") or 1)
        if auto_repair and code:
            preview = execute_sheet_preview_with_repair(
                code,
                sheet_spec=enriched_spec,
                datasource_catalog=STATE.datasource_catalog,
                applied_filters=applied_filters,
                applied_parameters=applied_parameters,
                max_repairs=max_repairs,
                env_path=APP_DIR / ".env",
            )
            if preview.get("generated_code"):
                code = str(preview.get("generated_code") or code)
        else:
            preview = execute_sheet_preview(
                code,
                sheet_spec=enriched_spec,
                datasource_catalog=STATE.datasource_catalog,
                applied_filters=applied_filters,
                applied_parameters=applied_parameters,
            )
        session["preview_html"] = preview.get("html")
        session["preview_error"] = preview.get("error")
        if preview.get("agent_notes"):
            session["agent_notes"] = preview.get("agent_notes")
        if code:
            session["code"] = code
        return jsonify(sanitize_for_json(preview))


@app.post("/api/inspect/refine")
def api_inspect_refine():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    sheet_name = str(payload.get("sheet_name") or "").strip()
    feedback = str(payload.get("feedback") or "").strip()
    applied_filters = payload.get("applied_filters") or {}
    applied_parameters = payload.get("applied_parameters") or {}
    if not feedback:
        return jsonify({"error": "Feedback is required."}), 400
    with _lock:
        if not STATE.sheet_render_package:
            return jsonify({"error": "Sheet render specs are not loaded."}), 400
        from sheet_inspect_service import get_sheet_spec
        from sheet_render_spec import enrich_sheet_spec_for_inspect

        sheet_spec = get_sheet_spec(STATE.sheet_render_package, sheet_name)
        if sheet_spec is None:
            return jsonify({"error": "Unknown sheet."}), 404
        enriched_spec = enrich_sheet_spec_for_inspect(
            sheet_spec,
            dashboard_name=dashboard_name,
            sheet_name=sheet_name,
            datasource_catalog=STATE.datasource_catalog,
            combined_dashboards=_combined_dashboards(),
            worksheets_parsed=_worksheets_parsed(),
            **_inspect_workbook_refs(),
        )
        session_key = sheet_session_key(dashboard_name, sheet_name)
        session = STATE.inspect_sessions.get(session_key) or {}
        current_code = str(session.get("code") or payload.get("code") or "")

    try:
        code, refine_directive = refine_sheet_code_via_zllama(
            sheet_spec=enriched_spec,
            current_code=current_code,
            feedback=feedback,
            env_path=APP_DIR / ".env",
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    with _lock:
        session = STATE.inspect_sessions.setdefault(session_key, {})
        session["code"] = code
        session["iteration"] = int(session.get("iteration") or 0) + 1
        session["applied_filters"] = applied_filters
        session["applied_parameters"] = applied_parameters
        if refine_directive:
            session["refine_directive"] = refine_directive
        preview = execute_sheet_preview_with_repair(
            code,
            sheet_spec=enriched_spec,
            datasource_catalog=STATE.datasource_catalog,
            applied_filters=applied_filters,
            applied_parameters=applied_parameters,
            max_repairs=1,
            env_path=APP_DIR / ".env",
        )
        if preview.get("generated_code"):
            code = str(preview.get("generated_code") or code)
            session["code"] = code
        session["preview_html"] = preview.get("html")
        session["preview_error"] = preview.get("error")
        if preview.get("agent_notes"):
            session["agent_notes"] = preview.get("agent_notes")
        return jsonify(
            sanitize_for_json(
                {
                    "generated_code": code,
                    "iteration": session["iteration"],
                    "preview_html": preview.get("html"),
                    "preview_error": preview.get("error"),
                    "refine_directive": refine_directive,
                    "repair_attempts": preview.get("repair_attempts"),
                    "agent_note": preview.get("agent_note"),
                    "agent_notes": preview.get("agent_notes"),
                }
            )
        )


@app.post("/api/inspect/accept")
def api_inspect_accept():
    payload = request.get_json(silent=True) or {}
    dashboard_name = str(payload.get("dashboard_name") or "").strip()
    sheet_name = str(payload.get("sheet_name") or "").strip()
    with _lock:
        if not STATE.workbook_dir or not STATE.stem:
            return jsonify({"error": "Workbook session is not ready."}), 400
        session_key = sheet_session_key(dashboard_name, sheet_name)
        session = STATE.inspect_sessions.get(session_key) or {}
        code = str(payload.get("code") or session.get("code") or "")
        if not code.strip():
            return jsonify({"error": "Generate sheet code before accepting."}), 400
        try:
            entry = accept_sheet_view(
                workbook_dir=STATE.workbook_dir,
                stem=STATE.stem,
                dashboard_name=dashboard_name,
                sheet_name=sheet_name,
                code=code,
            )
        except Exception as exc:
            return jsonify({"error": str(exc)}), 500
        session["code"] = code
        session["accepted"] = True
        if len(STATE.submitted) == len(STATE.plan) and STATE.plan:
            try:
                _persist_calibrated_workbook()
            except Exception:
                pass
        return jsonify(sanitize_for_json({"accepted": entry}))


@app.post("/api/inspect/finalize")
def api_inspect_finalize():
    with _lock:
        if not STATE.calibration_ready and len(STATE.submitted) != len(STATE.plan):
            return jsonify({"error": "Complete coordinate calibration first."}), 400
        try:
            _finalize_and_launch()
        except Exception as exc:
            STATE.error = str(exc)
            return jsonify({"error": str(exc)}), 500
        return _public_state_response()


@app.post("/api/calibration/view-dashboard")
def api_calibration_view_dashboard():
    with _lock:
        if len(STATE.submitted) != len(STATE.plan) or not STATE.plan:
            return jsonify({"error": "Submit all dashboard coordinates first."}), 400
        try:
            _persist_calibrated_workbook()
            _ensure_streamlit_viewer_launched()
            STATE.calibration_ready = True
            STATE.error = None
        except Exception as exc:
            STATE.error = str(exc)
            return jsonify({"error": str(exc)}), 500
        return _public_state_response()


@app.post("/api/calibration/continue")
def api_calibration_continue():
    with _lock:
        if len(STATE.submitted) == len(STATE.plan) and STATE.plan:
            STATE.calibration_ready = True
            STATE.phase = "inspect_sheets"
            STATE.error = None
            return _public_state_response()
        if not STATE.calibration_ready:
            return jsonify({"error": "Submit all dashboard coordinates first."}), 400
        STATE.phase = "inspect_sheets"
        STATE.error = None
        return _public_state_response()


def run_calibration_ui(host: str = "127.0.0.1", port: int = CALIBRATION_PORT) -> None:
    ensure_user_workbooks_dir()
    url = f"http://{host}:{port}"
    print(f"Calibration studio: {url}")
    threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    app.run(host=host, port=port, debug=False, threaded=True)


if __name__ == "__main__":
    run_calibration_ui()

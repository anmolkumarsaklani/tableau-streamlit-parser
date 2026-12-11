"""
Unified Tableau dashboard parsing pipeline.

Step 1  (1a_parse_db_components)      -> full dashboard component hierarchy from XML
Step 2  (1b_parse_db_device_layout)   -> standard/device-layout-only hierarchy from step 1
Step 3  (1a_parse_viewpoints_v1)      -> per-dashboard sheet/viewpoint definitions from XML
Step 4  (1a_fetch_worksheets)         -> raw worksheets metadata blocks from XML
Step 5  (1a_parse_datasets)         -> datasource inventory, calculations, Snowflake parquet extracts
Step 6  (1a_parse_worksheets)       -> standardized worksheet JSON and tag presence CSV

The pipeline joins steps 2 and 3 by dashboard name, calibrates XML bounds to actual pixels,
and renders the result in a Streamlit layout viewer.

Code lives in ``app/``. Parsed workbooks are stored in ``user_workbooks/`` (created on first run).

Run from the project root:
    python parse_tableau_pipeline.py          # glass UI: upload .twb/.twbx, calibrate, then Streamlit
    python run.py                             # same as above
    streamlit run app/parse_tableau_pipeline.py   # viewer only (after calibration exists)
"""

from __future__ import annotations

import base64
import copy
import csv
import html
import json
import mimetypes
import re
import shlex
import subprocess
import sys
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Iterable

from importlib import import_module

from paths import (
    ACTIVE_WORKBOOK_FILE,
    APP_DIR,
    PROJECT_ROOT,
    SHARED_IMAGES_DIR,
    USER_WORKBOOKS_DIR,
    ensure_user_workbooks_dir,
    new_workbook_session_dir,
)
from json_utils import (
    DASHBOARD_FILTER_ALL_VALUES,
    DASHBOARD_FILTER_ALL_VALUES_LABEL,
    dashboard_filter_option_label,
    dropdown_filter_ui_values,
    normalize_dashboard_filter_applied_values,
)
from status_log import log_status

# Re-use tested logic from the standalone scripts.
_db_components = import_module("1a_parse_db_components")
_device_layout = import_module("1b_parse_db_device_layout")
_viewpoints = import_module("1a_parse_viewpoints_v1")
_worksheets = import_module("1a_fetch_worksheets")
_parse_worksheet_json = import_module("1a_parse_worksheets")
_parse_datasets = import_module("1a_parse_datasets")

parse_tableau_dashboards = _db_components.parse_tableau_dashboards
prune_standard_layout = _device_layout.prune_standard_layout
extract_dashboard_windows = _viewpoints.extract_dashboard_windows
extract_worksheets_content = _worksheets.extract_worksheets_content
run_worksheet_parse = _parse_worksheet_json.run_worksheet_parse
load_worksheet_summary = _parse_worksheet_json.load_worksheet_summary
build_quick_filter_display_names = _parse_worksheet_json.build_quick_filter_display_names
build_worksheet_filter_index = _parse_worksheet_json.build_worksheet_filter_index
build_filter_group_index = _parse_worksheet_json.build_filter_group_index
_sheet_render_spec = import_module("sheet_render_spec")
build_workbook_sheet_render_package = _sheet_render_spec.build_workbook_sheet_render_package
save_sheet_render_package = _sheet_render_spec.save_sheet_render_package
generate_sheet_code_via_llm = _sheet_render_spec.generate_sheet_code_via_llm
run_dataset_extraction = _parse_datasets.run_dataset_extraction
load_datasource_catalog = _parse_datasets.load_datasource_catalog
get_datasource_from_catalog = _parse_datasets.get_datasource_from_catalog
resolve_column_alias = _parse_datasets.resolve_column_alias
list_fields = _parse_datasets.list_fields
list_calculations = _parse_datasets.list_calculations
list_metrics = _parse_datasets.list_metrics
list_dimensions = _parse_datasets.list_dimensions


def index_device_layouts(dashboards_hierarchy: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map dashboard name -> full device-layout record from step 2."""
    return {record["dashboard_name"]: record for record in dashboards_hierarchy}


def index_viewpoints(windows_data: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """
    Flatten step-3 output into dashboard name -> window record (viewpoints, active, etc.).
    """
    by_name: dict[str, dict[str, Any]] = {}

    for windows_block in windows_data:
        for window in windows_block.get("dashboard_windows", []):
            name = window.get("name")
            if name:
                by_name[name] = window

    return by_name


def combine_dashboards(
    device_layout_by_name: dict[str, dict[str, Any]],
    viewpoints_by_name: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Join device-layout hierarchy (step 2) with viewpoints (step 3) per dashboard.

    Dashboard names present in only one source are still included; the missing side
    is stored as an empty dict so callers can detect gaps explicitly.
    """
    all_names = sorted(set(device_layout_by_name) | set(viewpoints_by_name))
    combined: list[dict[str, Any]] = []

    for name in all_names:
        layout_record = device_layout_by_name.get(name, {})
        window_record = viewpoints_by_name.get(name, {})

        combined.append(
            {
                "dashboard_name": name,
                "dashboard_uuid": extract_dashboard_uuid(layout_record.get("hierarchy", {})),
                "device_layout": {
                    "dashboard_attributes": layout_record.get("dashboard_attributes", {}),
                    "hierarchy": layout_record.get("hierarchy", {}),
                },
                "viewpoints": window_record.get("viewpoints", {}),
                "active_viewpoint": (window_record.get("active") or {}).get("viewpoint"),
                "window_attrs": window_record.get("attrs", {}),
            }
        )

    return combined


LAYOUT_KEYS = ("x", "y", "w", "h")
SIZE_WIDTH_KEYS = ("maxwidth", "minwidth")
SIZE_HEIGHT_KEYS = ("maxheight", "minheight")


def _first_attr(attrs: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = attrs.get(key)
        if value is not None:
            return str(value)
    return None


def extract_dashboard_size(hierarchy: dict[str, Any]) -> dict[str, Any]:
    """
    Read dashboard canvas size from the first ``tag: size`` node in the layout tree.
    """
    size_node = _find_first_by_tag(hierarchy, "size")
    if not size_node:
        return {"w": None, "h": None, "attributes": {}}

    attrs = size_node.get("attributes") or {}
    return {
        "w": _first_attr(attrs, SIZE_WIDTH_KEYS),
        "h": _first_attr(attrs, SIZE_HEIGHT_KEYS),
        "attributes": attrs,
    }


def extract_dashboard_uuid(hierarchy: dict[str, Any]) -> str | None:
    """Read dashboard UUID from the ``simple-id`` node in the layout tree."""
    simple_id_node = _find_first_by_tag(hierarchy, "simple-id")
    if not simple_id_node:
        return None

    attrs = simple_id_node.get("attributes") or {}
    uuid = attrs.get("uuid")
    return str(uuid) if uuid is not None else None


_WORKSHEET_BLOCK_RE = re.compile(
    r"<worksheet\b([^>]*)>(.*?)</worksheet>",
    re.DOTALL | re.IGNORECASE,
)
_XML_NAME_ATTR_RE = re.compile(r"\bname=(['\"])(.*?)\1", re.DOTALL)
_XML_SIMPLE_ID_UUID_RE = re.compile(
    r"<simple-id\b[^>]*\buuid=(['\"])(\{?[^{}'\"]+\}?)\1",
    re.IGNORECASE,
)


def extract_dashboard_name_records(
    dashboards_layout: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """
    Collect dashboard_name + simple-id uuid from layout JSON records.

    UUID is read from ``tag: simple-id`` -> ``attributes.uuid``.
    """
    records: list[dict[str, Any]] = []
    for item in dashboards_layout or []:
        hierarchy = item.get("hierarchy") or {}
        records.append(
            {
                "type": "dashboard",
                "name": item.get("dashboard_name"),
                "uuid": extract_dashboard_uuid(hierarchy),
            }
        )
    return records


def extract_worksheet_name_records(
    worksheets: list[str] | str | None,
) -> list[dict[str, Any]]:
    """
    Collect worksheet name + simple-id uuid from raw ``<worksheets>`` XML blocks.

    Each worksheet is expected to contain ``<simple-id uuid='{...}' />``.
    """
    if worksheets is None:
        blocks: list[str] = []
    elif isinstance(worksheets, str):
        blocks = [worksheets]
    else:
        blocks = list(worksheets)

    records: list[dict[str, Any]] = []
    seen: set[tuple[str | None, str | None]] = set()

    for block in blocks:
        if not block:
            continue
        for attrs, body in _WORKSHEET_BLOCK_RE.findall(block):
            name_match = _XML_NAME_ATTR_RE.search(attrs)
            name = html.unescape(name_match.group(2)) if name_match else None
            uuid_match = _XML_SIMPLE_ID_UUID_RE.search(body)
            uuid = uuid_match.group(2) if uuid_match else None
            key = (name, uuid)
            if key in seen:
                continue
            seen.add(key)
            records.append(
                {
                    "type": "worksheet",
                    "name": name,
                    "uuid": uuid,
                }
            )

    return records


def extract_workbook_name_catalog(
    dashboards_layout: list[dict[str, Any]] | None,
    worksheets: list[str] | str | None,
    window_records: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return dashboards then worksheets, each with type/name/uuid/window_uuid."""
    catalog = extract_dashboard_name_records(dashboards_layout) + extract_worksheet_name_records(
        worksheets
    )
    return merge_window_uuids_into_catalog(catalog, window_records)


def extract_window_navigation_records(xml_path: str | Path) -> list[dict[str, Any]]:
    """
    Read ``<window>`` simple-id UUIDs used by button ``action`` window-id values.

    Tableau navigation targets the window UUID, which is distinct from the
    dashboard/worksheet definition UUID stored in layout/worksheets JSON.
    """
    root = _viewpoints.parse_xml_root(xml_path)
    records: list[dict[str, Any]] = []
    seen: set[tuple[str | None, str | None, str | None]] = set()

    for elem in root.iter():
        if _viewpoints.strip_ns(elem.tag) != "window":
            continue
        cls = elem.attrib.get("class")
        name = elem.attrib.get("name")
        if not name:
            continue
        uuid = None
        for child in list(elem):
            if _viewpoints.strip_ns(child.tag) == "simple-id":
                uuid = child.attrib.get("uuid")
                break
        rec_type = "dashboard" if cls == "dashboard" else "worksheet" if cls == "worksheet" else cls
        key = (rec_type, name, uuid)
        if key in seen:
            continue
        seen.add(key)
        records.append(
            {
                "type": rec_type,
                "name": name,
                "window_uuid": str(uuid) if uuid is not None else None,
            }
        )
    return records


def merge_window_uuids_into_catalog(
    catalog: list[dict[str, Any]],
    window_records: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Attach window UUIDs onto matching catalog rows so button actions can resolve."""
    by_key = {(row.get("type"), row.get("name")): row for row in catalog}
    for win in window_records or []:
        key = (win.get("type"), win.get("name"))
        window_uuid = win.get("window_uuid") or win.get("uuid")
        if key in by_key:
            by_key[key]["window_uuid"] = window_uuid
        else:
            catalog.append(
                {
                    "type": win.get("type"),
                    "name": win.get("name"),
                    "uuid": None,
                    "window_uuid": window_uuid,
                }
            )
    for row in catalog:
        row.setdefault("window_uuid", None)
    return catalog


def save_workbook_name_catalog_csv(
    records: list[dict[str, Any]],
    path: str | Path,
) -> Path:
    """Write a local CSV of dashboard/worksheet names with a type column."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["type", "name", "uuid", "window_uuid"])
        writer.writeheader()
        for row in records:
            writer.writerow(
                {
                    "type": row.get("type") or "",
                    "name": row.get("name") or "",
                    "uuid": row.get("uuid") or "",
                    "window_uuid": row.get("window_uuid") or "",
                }
            )
    return path


LAYOUT_FLOW_TYPE = "layout-flow"


def _is_layout_flow_zone(node: dict[str, Any]) -> bool:
    if node.get("tag") != "zone":
        return False
    attrs = node.get("attributes") or {}
    return attrs.get("type-v2") == LAYOUT_FLOW_TYPE


def _layout_flow_zone_id(node: dict[str, Any]) -> str | None:
    attrs = node.get("attributes") or {}
    zone_id = attrs.get("id")
    return str(zone_id) if zone_id is not None else None


def _generate_layout_flow_container_uuid(
    dashboard_name: str,
    zone_id: str,
    param: str,
) -> str:
    """Stable container UUID from dashboard name and layout-flow zone identity."""
    seed = f"tableau-layout-flow:{dashboard_name}:{zone_id}:{param}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, seed))


def extract_viewpoint_layout_flow_containers(
    hierarchy: dict[str, Any],
    viewpoint_names: set[str] | list[str],
    *,
    dashboard_name: str,
) -> list[dict[str, Any]]:
    """
    Map each dashboard viewpoint to its nearest ``layout-flow`` ancestor.

    Sheets sharing the same nearest layout-flow container receive the same
    ``container_uuid``. ``container_type`` is the container's ``param`` value
    (``vert`` = vertical stack, ``horz`` = horizontal stack).
    """
    known_viewpoints = set(viewpoint_names)
    records: list[dict[str, Any]] = []
    container_uuids: dict[tuple[str, str], str] = {}

    def record_for_viewpoint(
        vp_name: str,
        nearest_layout_flow: dict[str, Any] | None,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "sheet_name": vp_name,
            "sheet_uuid": "",
            "container_type": "",
            "container_uuid": "",
        }
        if nearest_layout_flow is None:
            return row

        zone_id = _layout_flow_zone_id(nearest_layout_flow)
        if zone_id is None:
            return row

        attrs = nearest_layout_flow.get("attributes") or {}
        param = str(attrs.get("param") or "")
        container_key = (zone_id, param)
        if container_key not in container_uuids:
            container_uuids[container_key] = _generate_layout_flow_container_uuid(
                dashboard_name,
                zone_id,
                param,
            )

        row["container_type"] = param
        row["container_uuid"] = container_uuids[container_key]
        return row

    def walk(node: dict[str, Any], zone_ancestors: list[dict[str, Any]]) -> None:
        if not isinstance(node, dict):
            return

        if node.get("tag") == "zone":
            attrs = node.get("attributes") or {}
            vp_name = attrs.get("name")
            if vp_name in known_viewpoints and _is_viewpoint_zone(node, vp_name):
                layout_flow_ancestors = [
                    ancestor for ancestor in zone_ancestors if _is_layout_flow_zone(ancestor)
                ]
                records.append(
                    record_for_viewpoint(
                        vp_name,
                        layout_flow_ancestors[-1] if layout_flow_ancestors else None,
                    )
                )
            zone_ancestors = zone_ancestors + [node]

        for child in node.get("children") or []:
            walk(child, zone_ancestors)

    walk(hierarchy, [])
    return records


def extract_workbook_viewpoint_container_catalog(
    combined_dashboards: list[dict[str, Any]] | None,
    name_catalog: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Collect layout-flow container assignments for all dashboard viewpoints."""
    worksheet_uuids = {
        row["name"]: row.get("uuid") or ""
        for row in name_catalog or []
        if row.get("type") == "worksheet" and row.get("name")
    }

    catalog: list[dict[str, Any]] = []
    for dashboard in combined_dashboards or []:
        hierarchy = dashboard.get("device_layout", {}).get("hierarchy", {})
        viewpoint_names = set(dashboard.get("viewpoints", {}).keys())
        for row in extract_viewpoint_layout_flow_containers(
            hierarchy,
            viewpoint_names,
            dashboard_name=dashboard["dashboard_name"],
        ):
            row["sheet_uuid"] = worksheet_uuids.get(row["sheet_name"], "")
            catalog.append(row)
    return catalog


def save_viewpoint_container_catalog_csv(
    records: list[dict[str, Any]],
    path: str | Path,
) -> Path:
    """Write viewpoint-to-layout-flow-container assignments."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["sheet_name", "sheet_uuid", "container_type", "container_uuid"]
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in records:
            writer.writerow({field: row.get(field) or "" for field in fieldnames})
    return path


def index_viewpoint_containers_by_name(
    container_catalog: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    """Index container catalog rows by sheet name (first match wins)."""
    index: dict[str, dict[str, Any]] = {}
    for row in container_catalog or []:
        name = row.get("sheet_name")
        if name and name not in index:
            index[name] = row
    return index


def annotate_viewpoint_container_metadata(
    components: list[dict[str, Any]] | None,
    container_catalog: list[dict[str, Any]] | None,
) -> None:
    """Attach layout-flow container fields onto extracted viewpoint components."""
    by_name = index_viewpoint_containers_by_name(container_catalog)
    for component in components or []:
        if component.get("component_type") != "viewpoint":
            continue
        row = by_name.get(component.get("name") or "")
        if not row:
            component["container_type"] = ""
            component["container_uuid"] = ""
            component["container_expand_axis"] = None
            continue
        container_type = row.get("container_type") or ""
        component["container_type"] = container_type
        component["container_uuid"] = row.get("container_uuid") or ""
        if container_type == "vert":
            component["container_expand_axis"] = "vertical"
        elif container_type == "horz":
            component["container_expand_axis"] = "horizontal"
        else:
            component["container_expand_axis"] = None


_PARAM_REF_RE = re.compile(r"^\[Parameters\]\.\[(.+)\]$")
PARAMETERS_DATASOURCE = "Parameters"


def _parse_parameter_reference(param: str | None) -> str | None:
    """Return column name like ``[Parameter 1]`` from ``[Parameters].[Parameter 1]``."""
    if not param:
        return None
    match = _PARAM_REF_RE.match(str(param).strip())
    if not match:
        return None
    return f"[{match.group(1)}]"


def _parameter_record_from_column_hierarchy(column_node: dict[str, Any]) -> dict[str, Any]:
    attrs = column_node.get("attributes") or {}
    aliases: dict[str, str] = {}
    members: list[dict[str, Any]] = []
    range_info: dict[str, Any] = {}

    for child in column_node.get("children") or []:
        tag = child.get("tag")
        if tag == "aliases":
            for alias_node in child.get("children") or []:
                if alias_node.get("tag") != "alias":
                    continue
                alias_attrs = alias_node.get("attributes") or {}
                key = alias_attrs.get("key")
                if key is not None:
                    aliases[str(key)] = "" if alias_attrs.get("value") is None else str(alias_attrs["value"])
        elif tag == "members":
            for member_node in child.get("children") or []:
                if member_node.get("tag") != "member":
                    continue
                member_attrs = member_node.get("attributes") or {}
                members.append(
                    {
                        "value": member_attrs.get("value"),
                        "alias": member_attrs.get("alias"),
                    }
                )
        elif tag == "range":
            range_info = dict(child.get("attributes") or {})

    column_name = attrs.get("name")
    column_name = str(column_name) if column_name is not None else ""
    parameter_name = column_name.strip("[]") if column_name else ""

    return {
        "column_name": column_name,
        "parameter_name": parameter_name,
        "caption": attrs.get("caption") or attrs.get("alias"),
        "alias": attrs.get("alias"),
        "datatype": attrs.get("datatype"),
        "param_domain_type": attrs.get("param-domain-type"),
        "type": attrs.get("type"),
        "role": attrs.get("role"),
        "value": attrs.get("value"),
        "aliases": aliases,
        "members": members,
        "range_min": range_info.get("min"),
        "range_max": range_info.get("max"),
        "range_granularity": range_info.get("granularity"),
    }


def _parameter_record_from_column_xml(column_elem: Any) -> dict[str, Any]:
    attrs = dict(column_elem.attrib)
    aliases: dict[str, str] = {}
    members: list[dict[str, Any]] = []
    range_info: dict[str, Any] = {}

    for child in list(column_elem):
        tag = _viewpoints.strip_ns(child.tag)
        if tag == "aliases":
            for alias_node in list(child):
                if _viewpoints.strip_ns(alias_node.tag) != "alias":
                    continue
                alias_attrs = alias_node.attrib
                key = alias_attrs.get("key")
                if key is not None:
                    aliases[str(key)] = "" if alias_attrs.get("value") is None else str(alias_attrs["value"])
        elif tag == "members":
            for member_node in list(child):
                if _viewpoints.strip_ns(member_node.tag) != "member":
                    continue
                member_attrs = member_node.attrib
                members.append(
                    {
                        "value": member_attrs.get("value"),
                        "alias": member_attrs.get("alias"),
                    }
                )
        elif tag == "range":
            range_info = dict(child.attrib)

    column_name = attrs.get("name", "")
    column_name = str(column_name)
    parameter_name = column_name.strip("[]") if column_name else ""

    return {
        "column_name": column_name,
        "parameter_name": parameter_name,
        "caption": attrs.get("caption") or attrs.get("alias"),
        "alias": attrs.get("alias"),
        "datatype": attrs.get("datatype"),
        "param_domain_type": attrs.get("param-domain-type"),
        "type": attrs.get("type"),
        "role": attrs.get("role"),
        "value": attrs.get("value"),
        "aliases": aliases,
        "members": members,
        "range_min": range_info.get("min"),
        "range_max": range_info.get("max"),
        "range_granularity": range_info.get("granularity"),
    }


def extract_parameters_from_hierarchy(hierarchy: dict[str, Any]) -> list[dict[str, Any]]:
    """Read parameter column definitions from dashboard ``datasource-dependencies``."""
    records: list[dict[str, Any]] = []
    seen: set[str] = set()

    def walk(node: dict[str, Any]) -> None:
        if not isinstance(node, dict):
            return
        if node.get("tag") == "datasource-dependencies":
            attrs = node.get("attributes") or {}
            if attrs.get("datasource") == PARAMETERS_DATASOURCE:
                for child in node.get("children") or []:
                    if child.get("tag") != "column":
                        continue
                    record = _parameter_record_from_column_hierarchy(child)
                    key = record.get("column_name") or ""
                    if key and key not in seen:
                        seen.add(key)
                        records.append(record)
        for child in node.get("children") or []:
            walk(child)

    walk(hierarchy)
    return records


def extract_workbook_parameters_from_xml(xml_path: str | Path) -> list[dict[str, Any]]:
    """Read all workbook-level Parameters datasource columns from the .twb/.xml file."""
    root = _viewpoints.parse_xml_root(xml_path)
    records: list[dict[str, Any]] = []
    seen: set[str] = set()

    for elem in root.iter():
        if _viewpoints.strip_ns(elem.tag) != "datasource":
            continue
        if elem.attrib.get("name") != PARAMETERS_DATASOURCE:
            continue
        for child in list(elem):
            if _viewpoints.strip_ns(child.tag) != "column":
                continue
            record = _parameter_record_from_column_xml(child)
            key = record.get("column_name") or ""
            if key and key not in seen:
                seen.add(key)
                records.append(record)
    return records


def merge_parameter_catalogs(*catalogs: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Merge parameter records by ``column_name``; later catalogs override earlier ones."""
    merged: dict[str, dict[str, Any]] = {}
    for catalog in catalogs:
        for row in catalog or []:
            key = row.get("column_name") or ""
            if not key:
                continue
            if key in merged:
                merged[key] = {**merged[key], **row}
            else:
                merged[key] = dict(row)
    return list(merged.values())


def index_parameters_by_column(
    parameter_catalog: list[dict[str, Any]] | None,
) -> dict[str, dict[str, Any]]:
    return {
        row["column_name"]: row
        for row in parameter_catalog or []
        if row.get("column_name")
    }


def infer_paramctrl_render_as(mode: str | None, parameter: dict[str, Any] | None) -> str:
    domain = (parameter or {}).get("param_domain_type")
    control_mode = str(mode or "").lower()
    if control_mode == "slider" or domain == "range":
        return "slider"
    if domain == "list":
        return "select"
    if control_mode == "compact":
        return "compact"
    return "compact"


def annotate_paramctrl_metadata(
    components: list[dict[str, Any]] | None,
    parameter_catalog: list[dict[str, Any]] | None,
) -> None:
    """Attach parameter definition metadata onto extracted paramctrl components."""
    by_column = index_parameters_by_column(parameter_catalog)
    for component in components or []:
        if component.get("component_type") != "paramctrl":
            continue
        parameter = by_column.get(component.get("column_name") or "")
        if not parameter:
            component["param_domain_type"] = None
            component["render_as"] = infer_paramctrl_render_as(component.get("mode"), None)
            continue

        component["parameter"] = parameter
        component["param_domain_type"] = parameter.get("param_domain_type")
        component["datatype"] = parameter.get("datatype")
        component["caption"] = parameter.get("caption")
        component["display_alias"] = parameter.get("alias")
        component["aliases"] = parameter.get("aliases") or {}
        component["members"] = parameter.get("members") or []
        component["range_min"] = parameter.get("range_min")
        component["range_max"] = parameter.get("range_max")
        component["range_granularity"] = parameter.get("range_granularity")
        component["current_value"] = parameter.get("value")
        component["render_as"] = infer_paramctrl_render_as(component.get("mode"), parameter)
        if not component.get("name"):
            component["name"] = parameter.get("caption") or parameter.get("parameter_name")


def extract_workbook_parameter_controls(
    combined_dashboards: list[dict[str, Any]] | None,
    parameter_catalog: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Collect all paramctrl zone placements across dashboards."""
    rows: list[dict[str, Any]] = []

    for dashboard in combined_dashboards or []:
        hierarchy = dashboard.get("device_layout", {}).get("hierarchy", {})
        dashboard_name = dashboard.get("dashboard_name") or ""
        merged_parameters = merge_parameter_catalogs(
            parameter_catalog,
            extract_parameters_from_hierarchy(hierarchy),
        )
        by_column = index_parameters_by_column(merged_parameters)

        def walk(node: dict[str, Any]) -> None:
            if not isinstance(node, dict):
                return
            if node.get("tag") == "zone":
                attrs = node.get("attributes") or {}
                if attrs.get("type-v2") == "paramctrl" and _has_layout_bounds(attrs):
                    param = attrs.get("param")
                    column_name = _parse_parameter_reference(None if param is None else str(param))
                    parameter = by_column.get(column_name or "", {})
                    rows.append(
                        {
                            "dashboard_name": dashboard_name,
                            "param": "" if param is None else str(param),
                            "column_name": column_name or "",
                            "parameter_name": parameter.get("parameter_name") or "",
                            "caption": parameter.get("caption") or "",
                            "mode": attrs.get("mode") or "",
                            "param_domain_type": parameter.get("param_domain_type") or "",
                            "render_as": infer_paramctrl_render_as(
                                None if attrs.get("mode") is None else str(attrs.get("mode")),
                                parameter,
                            ),
                            "xml_x": attrs.get("x") or "",
                            "xml_y": attrs.get("y") or "",
                            "xml_w": attrs.get("w") or "",
                            "xml_h": attrs.get("h") or "",
                            "zone_id": attrs.get("id") or "",
                            "hide_readout": attrs.get("hide-readout") or "",
                            "custom_title": attrs.get("custom-title") or "",
                        }
                    )
            for child in node.get("children") or []:
                walk(child)

        walk(hierarchy)
    return rows


_FIELD_REF_RE = re.compile(r"^\[(?P<datasource>[^\]]+)\]\.\[(?P<field>[^\]]+)\]$")
_NONE_FIELD_RE = re.compile(r"^none:(?P<name>[^:]+):")


def _parse_field_reference(param: str | None) -> dict[str, str] | None:
    """Parse ``[sqlproxy.id].[none:FIELD:nk]`` into datasource and field parts."""
    if not param:
        return None
    match = _FIELD_REF_RE.match(str(param).strip())
    if not match:
        return None
    field_token = match.group("field")
    none_match = _NONE_FIELD_RE.match(field_token)
    field_name = none_match.group("name") if none_match else field_token.strip("[]")
    return {
        "param": str(param).strip(),
        "datasource_internal_name": match.group("datasource"),
        "field_token": field_token,
        "field_name": field_name,
    }


def infer_filter_render_as(mode: str | None) -> str:
    control_mode = str(mode or "").lower()
    if control_mode == "checkdropdown":
        return "multiselect"
    return "select"


def layout_layer_z_index(component: dict[str, Any], fallback_index: int) -> int:
    """Map a component to CSS z-index using its source JSON walk order."""
    return int(component.get("order", fallback_index)) + 1


def _field_matches_catalog_field(field_name: str, field_row: dict[str, Any]) -> bool:
    internal = str(field_row.get("field_internal_name") or "").strip("[]")
    return field_row.get("field_name") == field_name or internal == field_name


def _resolve_dataset_columns(
    dataset: dict[str, Any],
    queries: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Resolve column names for a catalog dataset, even when preview loading failed."""
    columns = [str(column) for column in (dataset.get("columns") or []) if column]
    if columns:
        return columns

    for query in queries or []:
        raw_columns = query.get("snowflake_result_columns")
        if not raw_columns:
            continue
        parsed = [item.strip() for item in str(raw_columns).split(",") if item.strip()]
        if parsed:
            return parsed

    for parquet_path in _iter_dataset_parquet_paths(dataset):
        schema_columns = _read_parquet_schema_columns(parquet_path)
        if schema_columns:
            return schema_columns
    return []


def _read_parquet_schema_columns(parquet_path: Path) -> list[str]:
    if not parquet_path.exists() or not parquet_path.is_file():
        return []
    try:
        import pyarrow.parquet as pq

        return [str(name) for name in pq.read_schema(parquet_path).names]
    except Exception:
        try:
            import pandas as pd

            return [str(name) for name in pd.read_parquet(parquet_path).columns]
        except Exception:
            return []


def _iter_dataset_parquet_paths(dataset: dict[str, Any]) -> list[Path]:
    """Return concrete parquet files for a catalog dataset, expanding chunk directories."""
    candidates: list[Path] = []
    files_raw = dataset.get("parquet_files")
    if files_raw:
        for item in str(files_raw).splitlines():
            item = item.strip()
            if item:
                candidates.append(Path(item))
    for key in ("parquet_path", "path"):
        raw = dataset.get(key)
        if raw:
            candidates.append(Path(str(raw)))

    files: list[Path] = []
    seen: set[str] = set()
    scanned_directories: set[str] = set()

    for path in candidates:
        if path.is_dir():
            dir_key = str(path.resolve())
            if dir_key in scanned_directories:
                continue
            scanned_directories.add(dir_key)
            for parquet_file in sorted(path.glob("*.parquet")):
                file_key = str(parquet_file.resolve())
                if file_key in seen:
                    continue
                seen.add(file_key)
                files.append(parquet_file)
            continue

        if path.suffix.lower() != ".parquet":
            continue
        if not path.exists():
            parent = path.parent
            if parent.exists() and parent.is_dir():
                for parquet_file in sorted(parent.glob("*.parquet")):
                    file_key = str(parquet_file.resolve())
                    if file_key in seen:
                        continue
                    seen.add(file_key)
                    files.append(parquet_file)
            continue
        file_key = str(path.resolve())
        if file_key in seen:
            continue
        seen.add(file_key)
        files.append(path)
    return files


def _dataset_parquet_paths(dataset: dict[str, Any]) -> list[Path]:
    return _iter_dataset_parquet_paths(dataset)


def _normalize_distinct_values(raw_values: Any) -> set[str]:
    values: set[str] = set()
    if raw_values is None:
        return values
    if isinstance(raw_values, (list, tuple, set)):
        items = raw_values
    else:
        try:
            items = raw_values.to_pylist()  # type: ignore[attr-defined]
        except Exception:
            items = [raw_values]
    for item in items:
        if item is None:
            continue
        text = str(item).strip()
        if text:
            values.add(text)
    return values


def _distinct_values_from_parquet_files(
    parquet_files: list[Path],
    field_name: str,
    constraints: dict[str, list[str]] | None = None,
    *,
    columns_by_field: dict[str, set[str]] | None = None,
) -> set[str]:
    """Read distinct values for one field across parquet chunks, optionally constrained."""
    if not parquet_files:
        return set()

    columns_by_field = columns_by_field or {}
    constraints = {
        key: [str(item) for item in values if str(item).strip()]
        for key, values in (constraints or {}).items()
        if values
    }

    def _candidate_columns(target_field: str) -> list[str]:
        names = sorted(set(columns_by_field.get(target_field) or set()) | {target_field})
        return names

    values: set[str] = set()
    files_by_directory: dict[str, list[Path]] = {}

    for parquet_file in parquet_files:
        if not parquet_file.exists() or not parquet_file.is_file():
            continue
        parent_key = str(parquet_file.parent.resolve())
        files_by_directory.setdefault(parent_key, []).append(parquet_file)

    target_columns = _candidate_columns(field_name)
    if not target_columns:
        return values

    constraint_fields = list(constraints.keys())
    read_columns: list[str] = []
    for column_name in [*target_columns, *constraint_fields]:
        if column_name not in read_columns:
            read_columns.append(column_name)

    try:
        import pandas as pd

        for directory_files in files_by_directory.values():
            frames: list[Any] = []
            for parquet_file in sorted(directory_files):
                try:
                    frames.append(pd.read_parquet(parquet_file, columns=read_columns))
                except Exception:
                    try:
                        frames.append(pd.read_parquet(parquet_file))
                    except Exception:
                        continue
            if not frames:
                continue
            frame = pd.concat(frames, ignore_index=True)
            resolved_target = next(
                (column for column in target_columns if column in frame.columns),
                None,
            )
            if resolved_target is None:
                continue
            filtered = frame
            for constraint_field, allowed in constraints.items():
                allowed_set = {str(item) for item in allowed}
                resolved_constraint = next(
                    (
                        column
                        for column in _candidate_columns(constraint_field)
                        if column in filtered.columns
                    ),
                    constraint_field if constraint_field in filtered.columns else None,
                )
                if resolved_constraint is None:
                    continue
                series = filtered[resolved_constraint].astype(str).str.strip()
                filtered = filtered[series.isin(allowed_set)]
            series = filtered[resolved_target].dropna().astype(str).str.strip()
            values.update(item for item in series.unique().tolist() if item)
        if values:
            return values
    except Exception:
        pass

    if constraints:
        return values

    try:
        import pyarrow.dataset as pds

        for directory_key, directory_files in files_by_directory.items():
            try:
                dataset = pds.dataset(
                    [str(path) for path in sorted(directory_files)],
                    format="parquet",
                )
            except Exception:
                continue
            resolved_target = next(
                (column for column in target_columns if column in dataset.schema.names),
                None,
            )
            if resolved_target is None:
                continue
            table = dataset.to_table(columns=[resolved_target])
            values.update(_normalize_distinct_values(table[resolved_target]))
        if values:
            return values
    except Exception:
        pass

    try:
        import pandas as pd

        for parquet_file in sorted(
            path for paths in files_by_directory.values() for path in paths
        ):
            try:
                frame = pd.read_parquet(parquet_file, columns=read_columns)
            except Exception:
                continue
            resolved_target = next(
                (column for column in target_columns if column in frame.columns),
                None,
            )
            if resolved_target is None:
                continue
            series = frame[resolved_target].dropna().astype(str).str.strip()
            values.update(item for item in series.unique().tolist() if item)
    except Exception:
        pass

    return values


# Bump when FilterValueIndex behavior changes so Streamlit cache_resource rebuilds instances.
_FILTER_VALUE_INDEX_IMPL_VERSION = 2


class FilterValueIndex:
    """
    Lazy cache of distinct filter values keyed by ``(datasource_internal_name, field_name)``.

    Values are aggregated across every Snowflake parquet chunk saved for the datasource,
    so hundreds of worksheets sharing one datasource reuse the same lookup.
    """

    def __init__(self, catalog: dict[str, Any] | None):
        self._catalog = catalog or {}
        self._value_cache: dict[tuple[str, str], tuple[list[str], str | None]] = {}
        self._datasource_meta = self._build_datasource_meta()

    def _build_datasource_meta(self) -> dict[str, dict[str, Any]]:
        meta: dict[str, dict[str, Any]] = {}
        for datasource in self._catalog.get("datasources") or []:
            internal_name = datasource.get("datasource_internal_name")
            if not internal_name:
                continue

            queries = datasource.get("queries") or []
            datasets = datasource.get("datasets") or []
            parquet_files: list[Path] = []
            columns_by_field: dict[str, set[str]] = {}
            seen_files: set[str] = set()

            for dataset in datasets:
                for parquet_file in _iter_dataset_parquet_paths(dataset):
                    file_key = str(parquet_file.resolve())
                    if file_key in seen_files:
                        continue
                    seen_files.add(file_key)
                    parquet_files.append(parquet_file)

                for column in _resolve_dataset_columns(dataset, queries):
                    for field_row in datasource.get("fields") or []:
                        field_label = field_row.get("field_name")
                        if not field_label:
                            continue
                        if _field_matches_catalog_field(column, field_row) or column == field_label:
                            columns_by_field.setdefault(str(field_label), set()).add(column)
                    columns_by_field.setdefault(column, set()).add(column)

            meta[str(internal_name)] = {
                "datasource_name": datasource.get("datasource_name"),
                "fields": datasource.get("fields") or [],
                "datasets": datasets,
                "queries": queries,
                "parquet_files": parquet_files,
                "columns_by_field": columns_by_field,
            }
        return meta

    def _field_known(self, meta: dict[str, Any], field_name: str) -> bool:
        return any(
            _field_matches_catalog_field(field_name, field_row)
            for field_row in meta.get("fields") or []
        )

    def _preview_fallback_values(self, meta: dict[str, Any], field_name: str) -> set[str]:
        values: set[str] = set()
        candidate_columns = set(meta.get("columns_by_field", {}).get(field_name) or [])
        candidate_columns.add(field_name)
        for dataset in meta.get("datasets") or []:
            for row in dataset.get("preview_rows") or []:
                for column in candidate_columns:
                    raw = row.get(column)
                    if raw is None:
                        continue
                    text = str(raw).strip()
                    if text:
                        values.add(text)
        return values

    def get_values(
        self,
        datasource_internal_name: str,
        field_name: str,
        constraints: dict[str, list[str]] | None = None,
    ) -> tuple[list[str], str | None]:
        if constraints:
            return self.get_values_with_constraints(
                datasource_internal_name,
                field_name,
                constraints,
            )

        cache_key = (datasource_internal_name, field_name)
        if cache_key in self._value_cache:
            return self._value_cache[cache_key]

        meta = self._datasource_meta.get(datasource_internal_name)
        if not meta or not self._field_known(meta, field_name):
            result: tuple[list[str], str | None] = ([], None)
            self._value_cache[cache_key] = result
            return result

        candidate_columns = sorted(set(meta.get("columns_by_field", {}).get(field_name) or []) | {field_name})
        value_source_dataset: str | None = None
        for dataset in meta.get("datasets") or []:
            value_source_dataset = (
                dataset.get("dataset_name")
                or dataset.get("dataset_original_name")
                or dataset.get("dataset_id")
                or dataset.get("relation_name")
                or dataset.get("query_or_relation")
                or meta.get("datasource_name")
            )
            if value_source_dataset is not None:
                value_source_dataset = str(value_source_dataset).strip("[]")
                break

        values: set[str] = set()
        parquet_files = meta.get("parquet_files") or []
        for column in candidate_columns:
            values.update(
                _distinct_values_from_parquet_files(
                    parquet_files,
                    column,
                    columns_by_field=meta.get("columns_by_field"),
                )
            )
            if values:
                break

        if not values:
            values.update(self._preview_fallback_values(meta, field_name))

        result = (sorted(values), value_source_dataset)
        self._value_cache[cache_key] = result
        return result

    def get_values_with_constraints(
        self,
        datasource_internal_name: str,
        field_name: str,
        constraints: dict[str, list[str]] | None = None,
    ) -> tuple[list[str], str | None]:
        normalized_constraints = {
            key: [str(item) for item in values if str(item).strip()]
            for key, values in (constraints or {}).items()
            if values
        }
        cache_key = (
            datasource_internal_name,
            field_name,
            tuple(sorted((key, tuple(sorted(values))) for key, values in normalized_constraints.items())),
        )
        if cache_key in self._value_cache:
            return self._value_cache[cache_key]

        meta = self._datasource_meta.get(datasource_internal_name)
        if not meta or not self._field_known(meta, field_name):
            result: tuple[list[str], str | None] = ([], None)
            self._value_cache[cache_key] = result
            return result

        value_source_dataset: str | None = None
        for dataset in meta.get("datasets") or []:
            value_source_dataset = (
                dataset.get("dataset_name")
                or dataset.get("dataset_original_name")
                or dataset.get("dataset_id")
                or dataset.get("relation_name")
                or dataset.get("query_or_relation")
                or meta.get("datasource_name")
            )
            if value_source_dataset is not None:
                value_source_dataset = str(value_source_dataset).strip("[]")
                break

        candidate_columns = sorted(set(meta.get("columns_by_field", {}).get(field_name) or []) | {field_name})
        values: set[str] = set()
        parquet_files = meta.get("parquet_files") or []
        for column in candidate_columns:
            values.update(
                _distinct_values_from_parquet_files(
                    parquet_files,
                    column,
                    normalized_constraints,
                    columns_by_field=meta.get("columns_by_field"),
                )
            )
            if values:
                break

        if not values and not normalized_constraints:
            return self.get_values(datasource_internal_name, field_name)

        result = (sorted(values), value_source_dataset)
        self._value_cache[cache_key] = result
        return result


def build_filter_value_index(catalog: dict[str, Any] | None) -> FilterValueIndex:
    return FilterValueIndex(catalog)


def fetch_filter_values_for_field(
    datasource_internal_name: str,
    field_name: str,
    datasource_catalog: dict[str, Any] | None,
    *,
    filter_value_index: FilterValueIndex | None = None,
    constraints: dict[str, list[str]] | None = None,
) -> tuple[list[str], str | None]:
    """Load distinct filter values from all parquet chunks for the datasource in ``param``."""
    if filter_value_index is not None:
        if constraints:
            return filter_value_index.get_values_with_constraints(
                datasource_internal_name,
                field_name,
                constraints,
            )
        return filter_value_index.get_values(datasource_internal_name, field_name)
    index = build_filter_value_index(datasource_catalog)
    if constraints:
        return index.get_values_with_constraints(
            datasource_internal_name,
            field_name,
            constraints,
        )
    return index.get_values(datasource_internal_name, field_name)


def _filter_scope_group(component: dict[str, Any]) -> tuple[str, str]:
    return (
        str(component.get("zone_name") or component.get("name") or ""),
        str(component.get("datasource_internal_name") or ""),
    )


def _worksheet_context_constraints(
    worksheet_defs: dict[str, dict[str, Any]],
    applied_filters: dict[str, list[str]],
) -> dict[str, list[str]]:
    constraints: dict[str, list[str]] = {}
    for definition in worksheet_defs.values():
        if not definition.get("is_context"):
            continue
        field_name = definition.get("field_name")
        param = definition.get("param")
        if not field_name or not param:
            continue
        if applied_filters.get(param):
            applied = list(applied_filters[param])
            if applied and not (
                len(applied) == 1 and str(applied[0]) == DASHBOARD_FILTER_ALL_VALUES
            ):
                constraints[str(field_name)] = applied
            continue
        default_member = definition.get("default_member")
        if default_member is not None and str(default_member).strip() != "":
            constraints[str(field_name)] = [str(default_member)]
    return constraints


def _default_filter_applied_values(
    component: dict[str, Any],
    filter_values: list[str],
    worksheet_field_def: dict[str, Any] | None,
) -> list[str]:
    if not filter_values:
        return [DASHBOARD_FILTER_ALL_VALUES]

    render_as = component.get("render_as") or infer_filter_render_as(component.get("mode"))
    if render_as == "multiselect":
        return [DASHBOARD_FILTER_ALL_VALUES]

    default_member = (
        worksheet_field_def.get("default_member")
        if worksheet_field_def
        else None
    )
    if default_member is not None and str(default_member).strip() != "":
        default_text = str(default_member)
        if default_text == "All":
            return [DASHBOARD_FILTER_ALL_VALUES]
        if default_text in filter_values:
            return [default_text]

    values_scope = str(component.get("values_scope") or "").lower()
    if values_scope == "context" and default_member is not None and str(default_member).strip() != "":
        default_text = str(default_member)
        if default_text == "All":
            return [DASHBOARD_FILTER_ALL_VALUES]
        return [default_text]

    return [DASHBOARD_FILTER_ALL_VALUES]


def _normalize_applied_filter_values(
    applied_values: list[str] | None,
    filter_values: list[str],
    component: dict[str, Any],
    worksheet_field_def: dict[str, Any] | None,
) -> list[str]:
    allowed = set(filter_values) | {DASHBOARD_FILTER_ALL_VALUES}
    cleaned = [value for value in (applied_values or []) if value in allowed]
    if cleaned:
        render_as = component.get("render_as") or infer_filter_render_as(component.get("mode"))
        return normalize_dashboard_filter_applied_values(
            cleaned,
            filter_values,
            render_as=render_as,
        )
    return _default_filter_applied_values(component, filter_values, worksheet_field_def)


def resolve_dashboard_filter_values(
    components: list[dict[str, Any]] | None,
    *,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    filter_value_index: FilterValueIndex | None = None,
    applied_filters: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """
    Resolve dashboard filter option lists and applied selections.

    Honors device-layout ``values`` scope:

    * ``database`` — all datasource values (after worksheet context filters)
    * ``relevant`` — values constrained by other filters in the same zone/datasource
    * ``context`` — same value resolution as database, with worksheet ``member`` defaults
    """
    worksheet_filter_index = worksheet_filter_index or {}
    resolved_applied = dict(applied_filters or {})
    filters = [
        component
        for component in components or []
        if component.get("component_type") == "filter"
    ]
    if not filters or filter_value_index is None:
        return resolved_applied

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for component in filters:
        grouped.setdefault(_filter_scope_group(component), []).append(component)

    for (zone_name, datasource), group_filters in grouped.items():
        worksheet_defs = worksheet_filter_index.get(zone_name, {})
        context_constraints = _worksheet_context_constraints(worksheet_defs, resolved_applied)
        group_filters.sort(key=lambda item: int(item.get("order") or 0))
        group_applied: dict[str, list[str]] = {}

        for component in group_filters:
            param = str(component.get("param") or "")
            field_name = str(component.get("field_name") or "")
            if not param or not field_name or not datasource:
                component["filter_values"] = []
                continue

            values_scope = str(component.get("values_scope") or "database").lower()
            worksheet_field_def = worksheet_defs.get(param)
            query_constraints = dict(context_constraints)

            if values_scope == "relevant":
                for peer in group_filters:
                    if peer is component:
                        continue
                    if str(peer.get("datasource_internal_name") or "") != datasource:
                        continue
                    peer_field = str(peer.get("field_name") or "")
                    peer_param = str(peer.get("param") or "")
                    if not peer_field or not peer_param:
                        continue
                    peer_applied = group_applied.get(peer_param) or resolved_applied.get(peer_param)
                    if peer_applied and not (
                        len(peer_applied) == 1
                        and str(peer_applied[0]) == DASHBOARD_FILTER_ALL_VALUES
                    ):
                        query_constraints[peer_field] = list(peer_applied)
                        continue
                    peer_render = peer.get("render_as") or infer_filter_render_as(peer.get("mode"))
                    peer_values = peer.get("filter_values") or []
                    if peer_render == "multiselect" and peer_values:
                        query_constraints[peer_field] = list(peer_values)
                        continue
                    peer_def = worksheet_defs.get(peer_param)
                    peer_default = peer_def.get("default_member") if peer_def else None
                    if peer_default is not None and str(peer_default).strip() != "":
                        query_constraints[peer_field] = [str(peer_default)]

            filter_values, value_source_dataset = filter_value_index.get_values_with_constraints(
                datasource,
                field_name,
                query_constraints,
            )
            component["filter_values"] = filter_values
            if value_source_dataset:
                component["value_source_dataset"] = value_source_dataset

            applied_values = _normalize_applied_filter_values(
                resolved_applied.get(param),
                filter_values,
                component,
                worksheet_field_def,
            )
            component["applied_values"] = applied_values
            group_applied[param] = applied_values
            resolved_applied[param] = applied_values

    return resolved_applied


def annotate_filter_metadata(
    components: list[dict[str, Any]] | None,
    *,
    quick_filter_names: dict[str, str] | None = None,
    datasource_catalog: dict[str, Any] | None = None,
    filter_value_index: FilterValueIndex | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    applied_filters: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """Attach display labels, scoped filter values, and applied selections to filter components."""
    quick_filter_names = quick_filter_names or {}
    for component in components or []:
        if component.get("component_type") != "filter":
            continue

        param = component.get("param") or ""
        parsed = _parse_field_reference(param)
        if parsed:
            component.update(parsed)

        display_name = quick_filter_names.get(param) or component.get("zone_name") or component.get("name")
        if display_name:
            component["display_name"] = str(display_name).strip()
            component["name"] = component["display_name"]

        mode = str(component.get("mode") or "dropdown")
        component["render_as"] = infer_filter_render_as(mode)

    return resolve_dashboard_filter_values(
        components,
        worksheet_filter_index=worksheet_filter_index,
        filter_value_index=filter_value_index,
        applied_filters=applied_filters,
    )


def save_workbook_parameters_csv(
    records: list[dict[str, Any]],
    path: str | Path,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "column_name",
        "parameter_name",
        "caption",
        "alias",
        "datatype",
        "param_domain_type",
        "value",
        "range_min",
        "range_max",
        "range_granularity",
        "aliases_json",
        "members_json",
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in records:
            writer.writerow(
                {
                    "column_name": row.get("column_name") or "",
                    "parameter_name": row.get("parameter_name") or "",
                    "caption": row.get("caption") or "",
                    "alias": row.get("alias") or "",
                    "datatype": row.get("datatype") or "",
                    "param_domain_type": row.get("param_domain_type") or "",
                    "value": row.get("value") or "",
                    "range_min": row.get("range_min") or "",
                    "range_max": row.get("range_max") or "",
                    "range_granularity": row.get("range_granularity") or "",
                    "aliases_json": json.dumps(row.get("aliases") or {}, ensure_ascii=False),
                    "members_json": json.dumps(row.get("members") or [], ensure_ascii=False),
                }
            )
    return path


def save_parameter_controls_csv(
    records: list[dict[str, Any]],
    path: str | Path,
) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "dashboard_name",
        "param",
        "column_name",
        "parameter_name",
        "caption",
        "mode",
        "param_domain_type",
        "render_as",
        "xml_x",
        "xml_y",
        "xml_w",
        "xml_h",
        "zone_id",
        "hide_readout",
        "custom_title",
    ]
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in records:
            writer.writerow({field: row.get(field) or "" for field in fieldnames})
    return path


def load_workbook_name_catalog_csv(path: str | Path) -> list[dict[str, Any]]:
    path = Path(path)
    with path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _normalize_uuid_key(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text.strip("{}").upper()


def index_catalog_by_uuid(catalog: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    """Index catalog rows by window UUID first, then definition UUID."""
    index: dict[str, dict[str, Any]] = {}
    for row in catalog or []:
        for field in ("window_uuid", "uuid"):
            key = _normalize_uuid_key(row.get(field))
            if key and key not in index:
                index[key] = row
    return index


def annotate_button_navigation(
    components: list[dict[str, Any]] | None,
    catalog: list[dict[str, Any]] | None,
    *,
    dashboard_names: set[str] | list[str] | None = None,
) -> None:
    """Map each button target_id to a catalog name and mark dashboard hops as navigable."""
    index = index_catalog_by_uuid(catalog)
    available = set(dashboard_names) if dashboard_names is not None else {
        row.get("name")
        for row in catalog or []
        if row.get("type") == "dashboard" and row.get("name")
    }

    for component in components or []:
        if component.get("component_type") != "button":
            continue
        row = index.get(_normalize_uuid_key(component.get("target_id")))
        if not row:
            component["target_name"] = None
            component["target_type"] = None
            component["target_navigable"] = False
            continue
        target_name = row.get("name")
        target_type = row.get("type")
        component["target_name"] = target_name
        component["target_type"] = target_type
        component["target_navigable"] = bool(
            target_type == "dashboard" and target_name in available
        )


def _find_first_by_tag(node: dict[str, Any], tag: str) -> dict[str, Any] | None:
    if not isinstance(node, dict):
        return None

    if node.get("tag") == tag:
        return node

    for child in node.get("children") or []:
        found = _find_first_by_tag(child, tag)
        if found is not None:
            return found

    return None


def _extract_zone_bounds(attrs: dict[str, Any]) -> dict[str, str | None]:
    return {key: attrs.get(key) for key in LAYOUT_KEYS}


def _parent_zone_bounds(parent: dict[str, Any] | None) -> dict[str, str | None] | None:
    if not isinstance(parent, dict) or parent.get("tag") != "zone":
        return None

    attrs = parent.get("attributes")
    if not isinstance(attrs, dict) or not _has_layout_bounds(attrs):
        return None

    return _extract_zone_bounds(attrs)


def _extract_zone_style_background_color(
    parent: dict[str, Any] | None,
    formatted_text_node: dict[str, Any],
) -> str | None:
    """Read background-color from the zone-style block immediately after formatted-text."""
    if not isinstance(parent, dict):
        return None

    children = parent.get("children") or []
    try:
        formatted_text_index = children.index(formatted_text_node)
    except ValueError:
        return None

    if formatted_text_index + 1 >= len(children):
        return None

    next_block = children[formatted_text_index + 1]
    if next_block.get("tag") != "zone-style":
        return None

    for child in next_block.get("children") or []:
        if child.get("tag") != "format":
            continue
        attrs = child.get("attributes") or {}
        if attrs.get("attr") == "background-color":
            value = attrs.get("value")
            return str(value) if value is not None else None

    return None


def _extract_zone_style_format_attrs(node: dict[str, Any]) -> dict[str, str]:
    """
    Collect visual format attributes from ``zone-style`` children of a node.

    Tableau stores these as ``<format attr="..." value="...">``. All attr/value
    pairs are returned so new visual properties flow through without a hardcoded list.
    """
    styles: dict[str, str] = {}
    for child in node.get("children") or []:
        if child.get("tag") != "zone-style":
            continue
        for fmt in child.get("children") or []:
            if fmt.get("tag") != "format":
                continue
            fmt_attrs = fmt.get("attributes") or {}
            attr_name = fmt_attrs.get("attr")
            if not attr_name:
                continue
            value = fmt_attrs.get("value")
            styles[str(attr_name)] = "" if value is None else str(value)
    return styles


_ACTION_TARGET_ID_RE = re.compile(r"\{([^{}]+)\}")


def _iter_descendants(node: dict[str, Any]):
    for child in node.get("children") or []:
        if isinstance(child, dict):
            yield child
            yield from _iter_descendants(child)


def _first_descendant_by_tag(node: dict[str, Any], tag: str) -> dict[str, Any] | None:
    for descendant in _iter_descendants(node):
        if descendant.get("tag") == tag:
            return descendant
    return None


def _descendant_text(node: dict[str, Any], tag: str) -> str | None:
    found = _first_descendant_by_tag(node, tag)
    if not found:
        return None
    text = found.get("text")
    if text is None:
        return None
    value = str(text).strip()
    return value or None


def _extract_action_target_id(action: Any) -> str | None:
    """Return the unique window/dashboard id stored inside `{...}` on a button action."""
    if action is None:
        return None
    match = _ACTION_TARGET_ID_RE.search(str(action))
    if not match:
        return None
    return match.group(1)


def _collect_format_attr_values(node: dict[str, Any]) -> dict[str, str]:
    """Collect descendant ``format attr= / value=`` pairs, e.g. button background-color."""
    styles: dict[str, str] = {}
    for descendant in _iter_descendants(node):
        if descendant.get("tag") != "format":
            continue
        fmt_attrs = descendant.get("attributes") or {}
        attr_name = fmt_attrs.get("attr")
        if not attr_name:
            continue
        value = fmt_attrs.get("value")
        styles[str(attr_name)] = "" if value is None else str(value)
    return styles


def _text_alignment_from_fontalignment(fontalignment: Any) -> str:
    return "center" if str(fontalignment) == "1" else "left"


TABLEAU_LINE_BREAK_CHAR = "Æ"
FORMATTED_TEXT_SCROLL_MIN_CHARS = 100
WHITESPACE_CHARS = frozenset(" \t\n\r")
HORIZONTAL_WHITESPACE_CHARS = frozenset(" \t")


def _tableau_ae_spacer_size_px(run: dict[str, Any]) -> int:
    fontsize = run.get("fontsize")
    try:
        return max(1, int(float(fontsize))) if fontsize is not None else 8
    except (TypeError, ValueError):
        return 8


def _is_inline_tableau_ae_spacer(
    runs: list[dict[str, Any]],
    index: int,
) -> bool:
    """Horizontal Æ spacer sits between normal text runs; vertical ones sit near line breaks."""
    run = runs[index]
    if not run.get("is_space"):
        return False

    previous = runs[index - 1] if index > 0 else None
    next_run = runs[index + 1] if index + 1 < len(runs) else None

    if previous and previous.get("is_line_break"):
        return False
    if next_run and next_run.get("is_line_break"):
        return False

    if previous and previous.get("is_space"):
        return False
    if next_run and next_run.get("is_space"):
        return False

    return (
        previous is not None
        and next_run is not None
        and previous.get("text")
        and next_run.get("text")
    )


def _render_height_spacer_div_html(run: dict[str, Any]) -> str:
    """Attributed Æ: vertical gap is only height:Xpx — no standard line break before/after."""
    size_px = html.escape(str(_tableau_ae_spacer_size_px(run)))
    return (
        f'<div class="tableau-ae-spacer" style="'
        f"height: {size_px}px; "
        f"line-height: 0; "
        f"font-size: 0; "
        f"margin: 0; "
        f"padding: 0; "
        f"display: block; "
        f"width: 100%;"
        f'"></div>'
    )


def _render_inline_ae_spacer_html(run: dict[str, Any]) -> str:
    """Same-line attributed Æ (e.g. tooltip label/value gap)."""
    size_px = html.escape(str(_tableau_ae_spacer_size_px(run)))
    return (
        f'<span class="tableau-ae-spacer-inline" style="'
        f"display: inline-block; "
        f"width: {size_px}px; "
        f"height: 1px; "
        f"line-height: 0; "
        f"font-size: 0; "
        f"margin: 0; "
        f"padding: 0; "
        f"vertical-align: baseline;"
        f'"></span>'
    )


def _attr_is_true(value: Any) -> bool:
    return str(value).lower() == "true" if value is not None else False


def _is_whitespace_char(ch: str) -> bool:
    return ch in WHITESPACE_CHARS


def _leading_horizontal_whitespace_len(text: str) -> int:
    count = 0
    for ch in text:
        if ch in HORIZONTAL_WHITESPACE_CHARS:
            count += 1
        else:
            break
    return count


def _trailing_horizontal_whitespace_len(text: str) -> int:
    count = 0
    for ch in reversed(text):
        if ch in HORIZONTAL_WHITESPACE_CHARS:
            count += 1
        else:
            break
    return count


def _is_tableau_ae_run(text: str | None) -> bool:
    """True when run text is Tableau's Æ marker, optionally surrounded by whitespace."""
    if text is None or text == "":
        return False

    content = str(text)
    index = 0
    while index < len(content) and _is_whitespace_char(content[index]):
        index += 1

    if index >= len(content) or content[index] != TABLEAU_LINE_BREAK_CHAR:
        return False

    index += 1
    while index < len(content):
        if not _is_whitespace_char(content[index]):
            return False
        index += 1

    return True


def _run_has_attributes(run_attrs: dict[str, Any]) -> bool:
    """Non-empty run attributes distinguish Æ space runs from plain Æ line breaks."""
    return bool(run_attrs)


def _ae_line_break_repeat(raw_text: str) -> int:
    """Count newline repeats encoded after a plain Æ marker (e.g. Æ\\n\\n)."""
    text = str(raw_text)
    marker_index = text.find(TABLEAU_LINE_BREAK_CHAR)
    if marker_index < 0:
        return 1

    suffix = text[marker_index + 1 :]
    if suffix and not all(_is_whitespace_char(ch) for ch in suffix):
        return 1

    return max(1, suffix.count("\n"))


def _normalize_tableau_text(text: str) -> str:
    """Remove Tableau Æ markers from run text while preserving edge whitespace."""
    return str(text).replace(TABLEAU_LINE_BREAK_CHAR, "")


def _split_run_text_edges(text: str) -> tuple[str, str, str]:
    """Split leading/trailing whitespace from styled run core text."""
    if not text:
        return "", "", ""

    leading_len = _leading_horizontal_whitespace_len(text)
    trailing_len = _trailing_horizontal_whitespace_len(text)
    core = text[leading_len : len(text) - trailing_len if trailing_len else len(text)]
    return text[:leading_len], core, text[len(text) - trailing_len :] if trailing_len else ""


def _normalize_persisted_run_flags(run: dict[str, Any]) -> None:
    """Upgrade run flags when loading older JSON from disk."""
    if run.get("is_short_spacer"):
        run["is_space"] = True
        run.pop("is_short_spacer", None)

    text = run.get("text")
    if text is not None and _is_tableau_ae_run(text):
        run["text"] = None
        styled = any(
            run.get(key)
            for key in ("font", "fontcolor", "fontsize", "bold", "italic", "underline")
        )
        run["is_space"] = styled
        run["is_line_break"] = not styled
        return

    if text is not None:
        if text in {" ", "\t"}:
            run["text"] = None
            run["is_space"] = True
            run["is_line_break"] = False
            return

        if text and all(_is_whitespace_char(ch) for ch in text) and "\n" in text:
            run["text"] = None
            run["is_line_break"] = True
            run["is_space"] = False
            run["line_break_repeat"] = text.count("\n")
            return

        return

    if run.get("is_space"):
        run["is_line_break"] = False
        return

    if run.get("is_line_break") and any(
        run.get(key) for key in ("font", "fontcolor", "fontsize", "bold", "italic", "underline")
    ):
        run["is_space"] = True
        run["is_line_break"] = False


def _rebuild_formatted_text_from_runs(runs: list[dict[str, Any]]) -> str:
    combined_text_parts: list[str] = []
    for run in runs:
        if run.get("is_line_break"):
            combined_text_parts.append("\n" * int(run.get("line_break_repeat") or 1))
            continue
        if run.get("is_space"):
            combined_text_parts.append("\n")
            continue
        if run.get("text"):
            combined_text_parts.append(run["text"])
    return "".join(combined_text_parts)


def normalize_formatted_text_component(component: dict[str, Any]) -> None:
    """Upgrade legacy run flags and rebuild combined text before render."""
    if component.get("component_type") != "formatted-text":
        return

    runs = component.get("runs")
    if not runs:
        return

    for run in runs:
        _normalize_persisted_run_flags(run)
        run.pop("leading_implicit_space", None)

    component["text"] = _rebuild_formatted_text_from_runs(runs) or None


def _extract_run_record(run: dict[str, Any], block_attrs: dict[str, Any]) -> dict[str, Any]:
    run_attrs = run.get("attributes") or {}
    raw_text = run.get("text")
    raw_text = "" if raw_text is None else str(raw_text)
    is_ae_char = _is_tableau_ae_run(raw_text)
    is_space = is_ae_char and _run_has_attributes(run_attrs)
    is_line_break = is_ae_char and not is_space

    fontalignment = (
        run_attrs.get("fontalignment")
        or block_attrs.get("fontalignment")
    )

    return {
        "text": None if is_ae_char else _normalize_tableau_text(raw_text),
        "is_line_break": is_line_break,
        "is_space": is_space,
        "line_break_repeat": _ae_line_break_repeat(raw_text) if is_line_break else None,
        "font": (
            block_attrs.get("font")
            or block_attrs.get("fontname")
            or run_attrs.get("fontname")
            or run_attrs.get("font")
        ),
        "fontcolor": block_attrs.get("fontcolor") or run_attrs.get("fontcolor"),
        "fontsize": block_attrs.get("fontsize") or run_attrs.get("fontsize"),
        "fontalignment": fontalignment,
        "bold": _attr_is_true(run_attrs.get("bold")),
        "italic": _attr_is_true(run_attrs.get("italic")),
        "underline": _attr_is_true(run_attrs.get("underline")),
    }


def _extract_formatted_text_attributes(node: dict[str, Any]) -> dict[str, Any]:
    """
    Pull block-level metadata and one record per ``run`` child in document order.
    """
    block_attrs = node.get("attributes") or {}
    run_nodes = [child for child in node.get("children") or [] if child.get("tag") == "run"]
    runs = [_extract_run_record(run, block_attrs) for run in run_nodes]

    fontalignment = block_attrs.get("fontalignment")
    name = block_attrs.get("name")

    for run in runs:
        if fontalignment is None and run.get("fontalignment") is not None:
            fontalignment = run.get("fontalignment")
        if not name and run.get("text"):
            name = run["text"][:120]

    combined_text = _rebuild_formatted_text_from_runs(runs)
    first_text_run = next((run for run in runs if run.get("text")), None)

    return {
        "font": first_text_run.get("font") if first_text_run else None,
        "name": name or combined_text[:120] if combined_text else None,
        "fontcolor": first_text_run.get("fontcolor") if first_text_run else None,
        "fontsize": first_text_run.get("fontsize") if first_text_run else None,
        "fontalignment": fontalignment,
        "text_align": _text_alignment_from_fontalignment(fontalignment),
        "text": combined_text or None,
        "runs": runs,
    }


def _render_formatted_text_run_html(run: dict[str, Any]) -> str:
    text = run.get("text") or ""
    if not text:
        return ""

    leading, core, trailing = _split_run_text_edges(text)
    parts: list[str] = []

    if leading:
        parts.append(html.escape(leading))

    if core:
        escaped_core = html.escape(core)
        styles: list[str] = []
        if run.get("fontcolor"):
            styles.append(f"color: {html.escape(str(run['fontcolor']))}")
        if run.get("fontsize"):
            styles.append(f"font-size: {html.escape(str(run['fontsize']))}px")
        if run.get("font"):
            styles.append(f"font-family: '{html.escape(str(run['font']))}', sans-serif")
        if run.get("bold"):
            styles.append("font-weight: bold")
        if run.get("italic"):
            styles.append("font-style: italic")
        if run.get("underline"):
            styles.append("text-decoration: underline")

        style_attr = f' style="{"; ".join(styles)}"' if styles else ""
        parts.append(f"<span{style_attr}>{escaped_core}</span>")

    if trailing:
        parts.append(html.escape(trailing))

    return "".join(parts)


def _line_break_html_for_group(consecutive_break_count: int) -> str:
    if consecutive_break_count <= 0:
        return ""
    if consecutive_break_count == 1:
        return "<br>"
    return "<br><br>"


def _render_formatted_text_content_html(component: dict[str, Any]) -> str:
    runs = component.get("runs") or []
    if runs:
        parts: list[str] = []
        consecutive_breaks = 0
        skip_next_plain_line_break = False

        for idx, run in enumerate(runs):
            if run.get("is_space"):
                inline = _is_inline_tableau_ae_spacer(runs, idx)
                if inline:
                    if consecutive_breaks:
                        parts.append(_line_break_html_for_group(consecutive_breaks))
                        consecutive_breaks = 0
                    parts.append(_render_inline_ae_spacer_html(run))
                else:
                    # Fontsize Æ defines the full vertical gap — drop adjacent plain Æ breaks.
                    consecutive_breaks = 0
                    skip_next_plain_line_break = True
                    parts.append(_render_height_spacer_div_html(run))
                continue

            if run.get("is_line_break"):
                if skip_next_plain_line_break:
                    skip_next_plain_line_break = False
                    continue
                consecutive_breaks += int(run.get("line_break_repeat") or 1)
                continue

            if consecutive_breaks:
                parts.append(_line_break_html_for_group(consecutive_breaks))
                consecutive_breaks = 0

            part = _render_formatted_text_run_html(run)
            if part:
                parts.append(part)

        if consecutive_breaks:
            parts.append(_line_break_html_for_group(consecutive_breaks))

        return "".join(parts)

    fallback = html.escape(component.get("text") or component.get("name") or "")
    return f"<span>{fallback}</span>"


def _component_rect(component: dict[str, Any]) -> tuple[int, int, int, int] | None:
    if any(component.get(key) is None for key in ("actual_x", "actual_y", "actual_w", "actual_h")):
        return None

    x1 = int(component["actual_x"])
    y1 = int(component["actual_y"])
    x2 = x1 + int(component["actual_w"])
    y2 = y1 + int(component["actual_h"])
    return x1, y1, x2, y2


def _rects_overlap(
    rect_a: tuple[int, int, int, int],
    rect_b: tuple[int, int, int, int],
) -> bool:
    ax1, ay1, ax2, ay2 = rect_a
    bx1, by1, bx2, by2 = rect_b
    return not (ax2 <= bx1 or bx2 <= ax1 or ay2 <= by1 or by2 <= ay1)


def _formatted_text_character_count(component: dict[str, Any]) -> int:
    """Count visible characters in a formatted-text component (excluding line-break markers)."""
    runs = component.get("runs") or []
    if runs:
        total = 0
        for run in runs:
            if run.get("is_line_break"):
                continue
            if run.get("is_space"):
                continue
            total += len(run.get("text") or "")
        return total

    return len(component.get("text") or component.get("name") or "")


def should_enable_text_scroll(component: dict[str, Any]) -> bool:
    """
    Enable in-box scroll only for long text that both clips and overlaps another box.
    """
    if component.get("component_type") != "formatted-text":
        return False

    char_count = int(component.get("text_char_count") or _formatted_text_character_count(component))
    if char_count < FORMATTED_TEXT_SCROLL_MIN_CHARS:
        return False

    if not component.get("overflow_risk"):
        return False

    if not component.get("overlaps_with"):
        return False

    return True


def estimate_formatted_text_overflow(component: dict[str, Any]) -> bool:
    """Heuristic: estimated rendered text height exceeds the calibrated box height."""
    box_h = int(component.get("actual_h") or 0)
    box_w = int(component.get("actual_w") or 0)
    if box_h <= 0 or box_w <= 0:
        return False

    estimated_height = 4
    default_line_px = 12

    for run in component.get("runs") or []:
        if run.get("is_line_break"):
            estimated_height += default_line_px
            continue
        if run.get("is_space"):
            estimated_height += _tableau_ae_spacer_size_px(run)
            continue

        text = run.get("text") or ""
        if not text:
            continue

        font_size = int(float(run.get("fontsize") or 10))
        chars_per_line = max(1, box_w // max(4, int(font_size * 0.55)))
        line_count = max(1, (len(text) + chars_per_line - 1) // chars_per_line)
        estimated_height += int(line_count * font_size * 1.2)

    return estimated_height > box_h


def annotate_text_layout_issues(components: list[dict[str, Any]]) -> None:
    """Flag text overflow risk and formatted-text box overlaps for Streamlit rendering."""
    text_components = [
        component
        for component in components
        if component.get("component_type") == "formatted-text" and _component_rect(component)
    ]

    for component in text_components:
        component["text_char_count"] = _formatted_text_character_count(component)
        component["overflow_risk"] = estimate_formatted_text_overflow(component)
        component["overlaps_with"] = []

    for idx, left in enumerate(text_components):
        left_rect = _component_rect(left)
        assert left_rect is not None

        for right in text_components[idx + 1 :]:
            right_rect = _component_rect(right)
            assert right_rect is not None

            if _rects_overlap(left_rect, right_rect):
                left["overlaps_with"].append(right.get("name"))
                right["overlaps_with"].append(left.get("name"))

    for component in text_components:
        component["scroll_enabled"] = should_enable_text_scroll(component)


def enrich_dashboard_with_accepted_sheet_views(
    dashboard: dict[str, Any],
    *,
    workbook_dir: Path | None = None,
    stem: str | None = None,
    datasource_catalog: dict[str, Any] | None = None,
    applied_filters: dict[str, list[str]] | None = None,
    applied_parameters: dict[str, Any] | None = None,
    combined_dashboards: list[dict[str, Any]] | None = None,
) -> None:
    if not workbook_dir or not stem:
        return
    try:
        from sheet_inspect_service import render_accepted_sheet_html
    except Exception:
        return

    dashboard_name = str(dashboard.get("dashboard_name") or "")
    for component in dashboard.get("components") or []:
        if component.get("component_type") != "viewpoint":
            continue
        sheet_name = str(component.get("name") or "")
        accepted_html = render_accepted_sheet_html(
            dashboard_name=dashboard_name,
            sheet_name=sheet_name,
            workbook_dir=Path(workbook_dir),
            stem=str(stem),
            datasource_catalog=datasource_catalog,
            applied_filters=applied_filters,
            applied_parameters=applied_parameters,
            combined_dashboards=combined_dashboards,
        )
        if not accepted_html:
            continue
        component["accepted_sheet_html"] = accepted_html
        zoom_type = "entire-view"
        for placement in component.get("dashboard_placements") or []:
            if placement.get("dashboard_name") != dashboard_name:
                continue
            placement_zoom = str((placement.get("zoom") or {}).get("type") or "entire-view").lower()
            zoom_type = placement_zoom
            break
        component["accepted_sheet_zoom"] = zoom_type
        if zoom_type == "fit-width":
            component["accepted_sheet_scroll"] = True


def enrich_dashboard_layout_metadata(
    dashboard: dict[str, Any],
    name_catalog: list[dict[str, Any]] | None = None,
    *,
    dashboard_names: set[str] | list[str] | None = None,
    quick_filter_names: dict[str, str] | None = None,
    datasource_catalog: dict[str, Any] | None = None,
    filter_value_index: FilterValueIndex | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    applied_filters: dict[str, list[str]] | None = None,
    workbook_dir: Path | None = None,
    workbook_stem: str | None = None,
    combined_dashboards: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    components = dashboard.get("components") or []
    for component in components:
        normalize_formatted_text_component(component)
    resolved_applied = applied_filters
    if components:
        annotate_text_layout_issues(components)
        resolved_applied = annotate_filter_metadata(
            components,
            quick_filter_names=quick_filter_names,
            datasource_catalog=datasource_catalog,
            filter_value_index=filter_value_index,
            worksheet_filter_index=worksheet_filter_index,
            applied_filters=applied_filters,
        )
        enrich_dashboard_with_accepted_sheet_views(
            dashboard,
            workbook_dir=workbook_dir,
            stem=workbook_stem,
            datasource_catalog=datasource_catalog,
            applied_filters=resolved_applied,
            combined_dashboards=combined_dashboards,
        )
        if name_catalog:
            annotate_button_navigation(
                components,
                name_catalog,
                dashboard_names=dashboard_names,
            )
    if resolved_applied is not None:
        dashboard["applied_filters"] = resolved_applied
    return dashboard


def _try_extract_viewpoint_component(
    node: dict[str, Any],
    parent: dict[str, Any] | None,
    known_viewpoints: set[str],
) -> dict[str, Any] | None:
    del parent
    if node.get("tag") != "zone":
        return None

    attrs = node.get("attributes") or {}
    vp_name = attrs.get("name")
    if vp_name not in known_viewpoints or not _is_viewpoint_zone(node, vp_name):
        return None

    return {
        "component_type": "viewpoint",
        "name": vp_name,
        "found": True,
        "xml": _extract_zone_bounds(attrs),
    }


def _try_extract_formatted_text_component(
    node: dict[str, Any],
    parent: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if node.get("tag") != "formatted-text":
        return None

    if isinstance(parent, dict) and parent.get("tag") == "zone":
        parent_attrs = parent.get("attributes") or {}
        if parent_attrs.get("type-v2") == "paramctrl":
            return None

    bounds = _parent_zone_bounds(parent)
    if not bounds:
        return None

    text_attrs = _extract_formatted_text_attributes(node)
    return {
        "component_type": "formatted-text",
        "name": text_attrs.get("name"),
        "found": True,
        "xml": bounds,
        "font": text_attrs.get("font"),
        "fontcolor": text_attrs.get("fontcolor"),
        "fontsize": text_attrs.get("fontsize"),
        "fontalignment": text_attrs.get("fontalignment"),
        "text_align": text_attrs.get("text_align"),
        "background_color": _extract_zone_style_background_color(parent, node),
        "text": text_attrs.get("text"),
        "runs": text_attrs.get("runs", []),
    }


def _try_extract_bitmap_component(
    node: dict[str, Any],
    parent: dict[str, Any] | None,
) -> dict[str, Any] | None:
    del parent
    if node.get("tag") != "zone":
        return None

    attrs = node.get("attributes") or {}
    if attrs.get("type-v2") != "bitmap":
        return None
    if not _has_layout_bounds(attrs):
        return None

    param = attrs.get("param")
    attr = _extract_zone_style_format_attrs(node)
    name = Path(str(param)).name if param else None

    return {
        "component_type": "bitmap",
        "name": name,
        "found": True,
        "xml": _extract_zone_bounds(attrs),
        "param": None if param is None else str(param),
        "attr": attr,
        "border_color": attr.get("border-color"),
        "border_style": attr.get("border-style"),
        "border_width": attr.get("border-width"),
        "background_color": attr.get("background-color"),
        "alt_text": attrs.get("alt-text"),
        "url": attrs.get("url"),
        "is_scaled": attrs.get("is-scaled"),
    }


def _try_extract_button_component(
    node: dict[str, Any],
    parent: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if node.get("tag") != "button":
        return None

    bounds = _parent_zone_bounds(parent)
    if not bounds:
        return None

    attrs = node.get("attributes") or {}
    action = attrs.get("action")
    target_id = _extract_action_target_id(action)
    tooltip = _descendant_text(node, "tooltip-text")
    image_path = _descendant_text(node, "image-path")
    caption = _descendant_text(node, "caption")
    format_attrs = _collect_format_attr_values(node)

    if image_path:
        return {
            "component_type": "button",
            "button_type": "image",
            "name": caption or Path(image_path).name,
            "found": True,
            "xml": bounds,
            "action": None if action is None else str(action),
            "target_id": target_id,
            "image_path": image_path,
            "tooltip": tooltip,
        }

    font_style = _first_descendant_by_tag(node, "button-caption-font-style")
    font_attrs = (font_style.get("attributes") if font_style else None) or {}

    return {
        "component_type": "button",
        "button_type": str(attrs.get("button-type") or "text"),
        "name": caption,
        "found": True,
        "xml": bounds,
        "action": None if action is None else str(action),
        "target_id": target_id,
        "caption": caption,
        "tooltip": tooltip,
        "bold": _attr_is_true(font_attrs.get("bold")),
        "fontcolor": font_attrs.get("fontcolor"),
        "fontname": font_attrs.get("fontname"),
        "fontsize": font_attrs.get("fontsize"),
        "background_color": format_attrs.get("background-color"),
        "attr": format_attrs,
    }


def _extract_paramctrl_title(node: dict[str, Any]) -> tuple[str | None, str | None]:
    for child in node.get("children") or []:
        if child.get("tag") != "formatted-text":
            continue
        text_attrs = _extract_formatted_text_attributes(child)
        text = text_attrs.get("text") or text_attrs.get("name")
        align = text_attrs.get("text_align") or text_attrs.get("fontalignment")
        if align is not None:
            align = str(align)
        return text, align
    return None, None


def _try_extract_paramctrl_component(
    node: dict[str, Any],
    parent: dict[str, Any] | None,
) -> dict[str, Any] | None:
    del parent
    if node.get("tag") != "zone":
        return None

    attrs = node.get("attributes") or {}
    if attrs.get("type-v2") != "paramctrl":
        return None
    if not _has_layout_bounds(attrs):
        return None

    param = attrs.get("param")
    column_name = _parse_parameter_reference(None if param is None else str(param))
    mode = str(attrs.get("mode") or "")
    title_text, title_align = _extract_paramctrl_title(node)
    fallback_name = column_name.strip("[]") if column_name else (str(param) if param else "paramctrl")

    return {
        "component_type": "paramctrl",
        "name": title_text or fallback_name,
        "found": True,
        "xml": _extract_zone_bounds(attrs),
        "param": None if param is None else str(param),
        "column_name": column_name,
        "mode": mode,
        "hide_readout": attrs.get("hide-readout") == "true",
        "custom_title": attrs.get("custom-title") == "true",
        "title_text": title_text,
        "title_align": title_align,
        "zone_id": attrs.get("id"),
    }


def _try_extract_filter_component(
    node: dict[str, Any],
    parent: dict[str, Any] | None,
) -> dict[str, Any] | None:
    del parent
    if node.get("tag") != "zone":
        return None

    attrs = node.get("attributes") or {}
    if attrs.get("type-v2") != "filter":
        return None
    if not _has_layout_bounds(attrs):
        return None

    param = attrs.get("param")
    parsed = _parse_field_reference(None if param is None else str(param))
    mode = str(attrs.get("mode") or "dropdown")
    zone_name = attrs.get("name")
    fallback_name = (
        parsed["field_name"]
        if parsed
        else (str(zone_name) if zone_name else (str(param) if param else "filter"))
    )

    return {
        "component_type": "filter",
        "name": str(zone_name or fallback_name),
        "zone_name": None if zone_name is None else str(zone_name),
        "found": True,
        "xml": _extract_zone_bounds(attrs),
        "param": None if param is None else str(param),
        "mode": mode,
        "values_scope": attrs.get("values"),
        "show_all": attrs.get("show-all") == "true",
        "show_apply": attrs.get("show-apply") == "true",
        "show_filter_state": attrs.get("show-filter-state") == "true",
        "zone_id": attrs.get("id"),
        "datasource_internal_name": parsed["datasource_internal_name"] if parsed else None,
        "field_name": parsed["field_name"] if parsed else None,
        "field_token": parsed["field_token"] if parsed else None,
        "render_as": infer_filter_render_as(mode),
    }


def _dashboard_component_extractors(
    known_viewpoints: set[str],
) -> tuple[Callable[..., dict[str, Any] | None], ...]:
    """
    Extractors tried in registration order for a single node.

    Walk order — not this tuple — determines the output sequence. Adding a new
    component type later only requires appending another extractor here.
    """
    return (
        lambda node, parent: _try_extract_viewpoint_component(node, parent, known_viewpoints),
        _try_extract_paramctrl_component,
        _try_extract_filter_component,
        _try_extract_formatted_text_component,
        _try_extract_bitmap_component,
        _try_extract_button_component,
    )


def extract_ordered_dashboard_components(
    hierarchy: dict[str, Any],
    viewpoint_names: set[str] | list[str],
) -> list[dict[str, Any]]:
    """
    Walk the dashboard hierarchy in source JSON/XML document order and collect
    renderable components as they appear.

    Component types currently extracted in hierarchy walk order: viewpoint, paramctrl,
    filter, formatted-text, bitmap, button. Each node is visited once in JSON document
    order; the ``order`` field records that sequence for z-index stacking during render.
    """
    known_viewpoints = set(viewpoint_names)
    extractors = _dashboard_component_extractors(known_viewpoints)
    components: list[dict[str, Any]] = []
    order = 0

    def append_component(component: dict[str, Any]) -> None:
        nonlocal order
        component["order"] = order
        if not component.get("name"):
            component["name"] = f"{component.get('component_type') or 'component'}-{order}"
        components.append(component)
        order += 1

    def walk(node: dict[str, Any], parent: dict[str, Any] | None = None) -> None:
        if not isinstance(node, dict):
            return

        for extractor in extractors:
            component = extractor(node, parent)
            if component:
                append_component(component)
                break

        for child in node.get("children") or []:
            walk(child, node)

    walk(hierarchy)
    return components


def _has_layout_bounds(attrs: dict[str, Any]) -> bool:
    return all(attrs.get(key) is not None for key in LAYOUT_KEYS)


def _is_viewpoint_zone(node: dict[str, Any], viewpoint_name: str) -> bool:
    """
    A valid viewpoint placement must be a ``zone`` node with the viewpoint name
    stored in ``attributes``, layout bounds on that same attributes block, and
    no ``type-v2`` on the zone itself.
    """
    if not isinstance(node, dict):
        return False

    if node.get("tag") != "zone":
        return False

    attrs = node.get("attributes")
    if not isinstance(attrs, dict):
        return False

    if attrs.get("name") != viewpoint_name:
        return False

    if "type-v2" in attrs:
        return False

    return _has_layout_bounds(attrs)


def _zone_match_from_node(node: dict[str, Any]) -> dict[str, Any]:
    attrs = node.get("attributes") or {}
    return {
        "tag": node.get("tag"),
        "name": attrs.get("name"),
        "type": attrs.get("type-v2"),
        "zone_id": attrs.get("id"),
        **_extract_zone_bounds(attrs),
        "attributes": attrs,
    }


def find_zones_by_name(node: dict[str, Any], viewpoint_name: str) -> list[dict[str, Any]]:
    """
    Walk the layout tree and return zone blocks where:
      - ``tag`` is ``zone``
      - ``attributes.name`` equals the viewpoint name
      - ``attributes`` also contains ``x``, ``y``, ``w``, and ``h``
      - ``attributes`` does not contain ``type-v2``
    """
    matches: list[dict[str, Any]] = []

    def walk(current: dict[str, Any]) -> None:
        if not isinstance(current, dict):
            return

        if _is_viewpoint_zone(current, viewpoint_name):
            matches.append(_zone_match_from_node(current))

        for child in current.get("children") or []:
            walk(child)

    walk(node)
    return matches


def extract_viewpoint_layout(hierarchy: dict[str, Any], viewpoint_name: str) -> list[dict[str, Any]]:
    """
    Lookup x/y/w/h for a viewpoint name inside a dashboard layout hierarchy.

    Only returns nodes that pass ``_is_viewpoint_zone`` (tag=zone, name in
    attributes, bounds present on the same attributes block, no type-v2).
    """
    return find_zones_by_name(hierarchy, viewpoint_name)


def build_dashboard_layout_tree(
    combined_dashboard: dict[str, Any],
    *,
    container_catalog: list[dict[str, Any]] | None = None,
    parameter_catalog: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Build a layout record with document-ordered dashboard components.
    """
    hierarchy = combined_dashboard.get("device_layout", {}).get("hierarchy", {})
    viewpoint_names = list(combined_dashboard.get("viewpoints", {}).keys())
    components = extract_ordered_dashboard_components(hierarchy, viewpoint_names)
    if container_catalog is None:
        container_catalog = extract_viewpoint_layout_flow_containers(
            hierarchy,
            set(viewpoint_names),
            dashboard_name=combined_dashboard["dashboard_name"],
        )
    annotate_viewpoint_container_metadata(components, container_catalog)

    dashboard_parameters = extract_parameters_from_hierarchy(hierarchy)
    merged_parameters = merge_parameter_catalogs(parameter_catalog, dashboard_parameters)
    annotate_paramctrl_metadata(components, merged_parameters)

    viewpoints_tree = []
    for component in components:
        if component["component_type"] != "viewpoint":
            continue
        xml_bounds = component.get("xml") or {}
        viewpoints_tree.append(
            {
                "name": component["name"],
                "order": component["order"],
                "placements": [
                    {
                        "tag": "zone",
                        "name": component["name"],
                        **xml_bounds,
                    }
                ]
                if xml_bounds
                else [],
                "found": bool(xml_bounds),
            }
        )

    return {
        "dashboard_name": combined_dashboard["dashboard_name"],
        "dashboard_uuid": combined_dashboard.get("dashboard_uuid")
        or extract_dashboard_uuid(hierarchy),
        "size": extract_dashboard_size(hierarchy),
        "components": components,
        "viewpoints": viewpoints_tree,
        "parameters": merged_parameters,
    }


def print_dashboard_layout_tree(layout_tree: dict[str, Any], *, max_viewpoints: int | None = None) -> None:
    """Pretty-print dashboard size and viewpoint bounds in tree form."""
    name = layout_tree["dashboard_name"]
    size = layout_tree["size"]
    print(f"{name}")
    print(f"├── size: w={size['w']}, h={size['h']}")
    print("└── viewpoints")

    viewpoints = layout_tree["viewpoints"]
    if max_viewpoints is not None:
        viewpoints = viewpoints[:max_viewpoints]

    for idx, vp in enumerate(viewpoints):
        branch = "└──" if idx == len(viewpoints) - 1 else "├──"
        print(f"    {branch} {vp['name']}")

        if not vp["found"]:
            print("    │     (not found in device layout)")
            continue

        for p_idx, placement in enumerate(vp["placements"]):
            p_branch = "└──" if p_idx == len(vp["placements"]) - 1 else "├──"
            type_hint = f", type={placement['type']}" if placement.get("type") else ""
            print(
                f"    │   {p_branch} x={placement['x']}, y={placement['y']}, "
                f"w={placement['w']}, h={placement['h']}{type_hint}"
            )


def _to_number(value: str | int | float | None) -> float:
    if value is None:
        raise ValueError("missing numeric layout value")
    return float(value)


def _calibrate_xml_bounds(
    xml_bounds: dict[str, Any],
    factor_x: float,
    factor_y: float,
) -> dict[str, int]:
    return {
        "actual_x": int(round(_to_number(xml_bounds["x"]) * factor_x)),
        "actual_y": int(round(_to_number(xml_bounds["y"]) * factor_y)),
        "actual_w": int(round(_to_number(xml_bounds["w"]) * factor_x)),
        "actual_h": int(round(_to_number(xml_bounds["h"]) * factor_y)),
    }


def validate_component_calibration(
    component: dict[str, Any],
    factor_x: float,
    factor_y: float,
) -> list[str]:
    """Return human-readable mismatches when actual bounds diverge from scale factors."""
    xml_bounds = component.get("xml") or {}
    if not xml_bounds or component.get("actual_x") is None:
        return []

    expected = _calibrate_xml_bounds(xml_bounds, factor_x, factor_y)
    issues: list[str] = []
    for key in ("actual_x", "actual_y", "actual_w", "actual_h"):
        actual = component.get(key)
        exp = expected[key]
        if actual != exp:
            issues.append(f"{key}: stored={actual} expected={exp}")
    return issues


def _primary_placement(viewpoint: dict[str, Any]) -> dict[str, Any]:
    placements = viewpoint.get("placements") or []
    if not placements:
        raise ValueError(f"viewpoint {viewpoint['name']!r} has no layout placement")
    return placements[0]


def suggest_calibration_viewpoint(layout_tree: dict[str, Any]) -> dict[str, Any]:
    """
    Pick a medium-to-large reference worksheet for calibration.

    Skips utility/title sheets when possible, prefers substantive chart areas,
    then chooses a sheet from the upper-middle of the remaining size range.
    """
    skip_names = {"welcome", "refresh", "filters", "info"}
    min_xml_height = 2000
    candidates = [vp for vp in layout_tree["viewpoints"] if vp.get("found")]

    def area(viewpoint: dict[str, Any]) -> float:
        placement = _primary_placement(viewpoint)
        return _to_number(placement["w"]) * _to_number(placement["h"])

    def xml_height(viewpoint: dict[str, Any]) -> float:
        placement = _primary_placement(viewpoint)
        return _to_number(placement["h"])

    def is_title_like(viewpoint: dict[str, Any]) -> bool:
        name = viewpoint["name"].lower()
        return "title" in name or name.startswith("edd - title")

    preferred = [
        vp
        for vp in candidates
        if vp["name"] not in skip_names and not is_title_like(vp) and xml_height(vp) >= min_xml_height
    ]
    fallback = [vp for vp in candidates if vp["name"] not in skip_names and not is_title_like(vp)]
    pool = preferred or fallback or candidates
    if not pool:
        raise ValueError(f"no calibratable viewpoints for dashboard {layout_tree['dashboard_name']!r}")

    sorted_pool = sorted(pool, key=area, reverse=True)

    if len(sorted_pool) == 1:
        return sorted_pool[0]

    # Bias toward bigger sheets, but avoid always using the single largest.
    pick_index = max(0, min(len(sorted_pool) - 1, len(sorted_pool) // 3))
    return sorted_pool[pick_index]


def _prompt_float(label: str) -> float:
    while True:
        raw = input(f"  {label}: ")
        try:
            return float(raw)
        except ValueError:
            print("  Please enter a numeric value.")


def collect_calibration_from_user(layout_tree: dict[str, Any]) -> dict[str, Any]:
    """Interactively ask for actual pixel bounds of one auto-selected reference viewpoint."""
    dashboard_name = layout_tree["dashboard_name"]
    reference = suggest_calibration_viewpoint(layout_tree)
    sheet_name = reference["name"]
    placement = _primary_placement(reference)

    print()
    print("=" * 80)
    print(
        f"For '{dashboard_name}' dashboard's sheet named '{sheet_name}' - "
        "enter the exact co-ordinates."
    )
    print(
        f"(XML extracted bounds for reference: x={placement['x']}, y={placement['y']}, "
        f"w={placement['w']}, h={placement['h']})"
    )
    print("=" * 80)

    return {
        "dashboard_name": dashboard_name,
        "reference_viewpoint": sheet_name,
        "actual_x": _prompt_float("actual_x"),
        "actual_y": _prompt_float("actual_y"),
        "actual_w": _prompt_float("actual_w"),
        "actual_h": _prompt_float("actual_h"),
    }


def load_calibration_file(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load per-dashboard calibration records keyed by dashboard name."""
    path = Path(path)
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    if isinstance(data, list):
        return {item["dashboard_name"]: item for item in data}
    if isinstance(data, dict) and "dashboards" in data:
        dashboards = data["dashboards"]
        if isinstance(dashboards, list):
            return {item["dashboard_name"]: item for item in dashboards}
    raise ValueError("calibration file must be a list of dashboard records or {'dashboards': [...]}")


def save_calibration_file(path: str | Path, calibrations: list[dict[str, Any]]) -> None:
    path = Path(path)
    with path.open("w", encoding="utf-8") as f:
        json.dump({"dashboards": calibrations}, f, indent=2, ensure_ascii=False)


def compute_calibration_factors(
    layout_tree: dict[str, Any],
    calibration: dict[str, Any],
) -> dict[str, Any]:
    """Compute scale factors from one known sheet's XML vs actual pixel bounds."""
    reference_name = calibration["reference_viewpoint"]
    reference_vp = next(vp for vp in layout_tree["viewpoints"] if vp["name"] == reference_name)
    placement = _primary_placement(reference_vp)

    xml_w = _to_number(placement["w"])
    xml_h = _to_number(placement["h"])
    actual_w = _to_number(calibration["actual_w"])
    actual_h = _to_number(calibration["actual_h"])

    if xml_w == 0 or xml_h == 0:
        raise ValueError(
            f"reference viewpoint {reference_name!r} on {layout_tree['dashboard_name']!r} "
            "has zero XML width/height"
        )

    return {
        "dashboard_name": layout_tree["dashboard_name"],
        "reference_viewpoint": reference_name,
        "actual_x": int(round(_to_number(calibration["actual_x"]))),
        "actual_y": int(round(_to_number(calibration["actual_y"]))),
        "actual_w": int(round(actual_w)),
        "actual_h": int(round(actual_h)),
        "xml_x": placement["x"],
        "xml_y": placement["y"],
        "xml_w": placement["w"],
        "xml_h": placement["h"],
        "factor_x": actual_w / xml_w,
        "factor_y": actual_h / xml_h,
    }


def apply_pixel_calibration(
    layout_tree: dict[str, Any],
    calibration: dict[str, Any],
) -> dict[str, Any]:
    """
    Convert XML component bounds to actual pixel bounds using one calibrated sheet.

    Components are returned in document order so overlapping layers can be rendered
    with the same stacking sequence in Streamlit.
    """
    factors = compute_calibration_factors(layout_tree, calibration)
    reference_name = factors["reference_viewpoint"]
    factor_x = factors["factor_x"]
    factor_y = factors["factor_y"]

    calibrated_components: list[dict[str, Any]] = []
    calibrated_viewpoints: list[dict[str, Any]] = []

    for component in layout_tree.get("components") or []:
        if not component.get("found") or not component.get("xml"):
            calibrated_components.append(
                {
                    **component,
                    "actual_x": None,
                    "actual_y": None,
                    "actual_w": None,
                    "actual_h": None,
                }
            )
            continue

        is_reference = (
            component["component_type"] == "viewpoint" and component["name"] == reference_name
        )

        if is_reference:
            actual_bounds = {
                "actual_x": factors["actual_x"],
                "actual_y": factors["actual_y"],
                "actual_w": factors["actual_w"],
                "actual_h": factors["actual_h"],
            }
        else:
            actual_bounds = _calibrate_xml_bounds(component["xml"], factor_x, factor_y)

        calibrated_component = {
            **component,
            **actual_bounds,
        }

        if component["component_type"] == "viewpoint":
            calibrated_component["is_calibration_reference"] = is_reference
            calibrated_viewpoints.append(calibrated_component)

        calibrated_components.append(calibrated_component)

    annotate_text_layout_issues(calibrated_components)

    size_w = int(_to_number(layout_tree["size"]["w"])) if layout_tree["size"]["w"] else None
    size_h = int(_to_number(layout_tree["size"]["h"])) if layout_tree["size"]["h"] else None
    if size_w is None or size_h is None:
        # Automatic/range-sized dashboards have no fixed size in the XML:
        # derive the canvas from the furthest calibrated component edge.
        placed = [c for c in calibrated_components if c.get("actual_x") is not None]
        if size_w is None and placed:
            size_w = int(round(max(_to_number(c["actual_x"]) + _to_number(c["actual_w"]) for c in placed)))
        if size_h is None and placed:
            size_h = int(round(max(_to_number(c["actual_y"]) + _to_number(c["actual_h"]) for c in placed)))

    return {
        "dashboard_name": layout_tree["dashboard_name"],
        "dashboard_uuid": layout_tree.get("dashboard_uuid"),
        "dashboard_size_pixels": {
            "w": size_w,
            "h": size_h,
        },
        "calibration": factors,
        "components": calibrated_components,
        "viewpoints": calibrated_viewpoints,
    }


def build_calibrated_layouts(
    combined_dashboards: list[dict[str, Any]],
    calibrations_by_dashboard: dict[str, dict[str, Any]],
    name_catalog: list[dict[str, Any]] | None = None,
    parameter_catalog: list[dict[str, Any]] | None = None,
    xml_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    dashboard_names = {item["dashboard_name"] for item in combined_dashboards}
    if parameter_catalog is None and xml_path is not None:
        parameter_catalog = extract_workbook_parameters_from_xml(xml_path)
    calibrated = []
    for dashboard in combined_dashboards:
        dash_name = dashboard["dashboard_name"]
        if dash_name not in calibrations_by_dashboard:
            raise KeyError(f"missing calibration for dashboard {dash_name!r}")

        layout_tree = build_dashboard_layout_tree(
            dashboard,
            parameter_catalog=parameter_catalog,
        )
        calibrated_dashboard = apply_pixel_calibration(
            layout_tree, calibrations_by_dashboard[dash_name]
        )
        calibrated_dashboard["parameters"] = layout_tree.get("parameters") or []
        if name_catalog:
            annotate_button_navigation(
                calibrated_dashboard.get("components") or [],
                name_catalog,
                dashboard_names=dashboard_names,
            )
        calibrated.append(calibrated_dashboard)
    return calibrated


def print_calibrated_samples(
    calibrated_layouts: list[dict[str, Any]],
    *,
    dashboards: list[str] | None = None,
    max_viewpoints: int = 5,
) -> None:
    print("=" * 80)
    print("Calibrated pixel bounds (sample)")
    print("=" * 80)

    for layout in calibrated_layouts:
        if dashboards and layout["dashboard_name"] not in dashboards:
            continue

        cal = layout["calibration"]
        print()
        print(f"Dashboard: {layout['dashboard_name']}")
        print(f"  dashboard_uuid: {layout.get('dashboard_uuid')}")
        print(
            f"  dashboard pixel size: w={layout['dashboard_size_pixels']['w']}, "
            f"h={layout['dashboard_size_pixels']['h']}"
        )
        print(
            f"  calibration sheet: {cal['reference_viewpoint']} "
            f"(factor_x={cal['factor_x']:.6f}, factor_y={cal['factor_y']:.6f})"
        )
        print(
            f"  reference actual: x={cal['actual_x']}, y={cal['actual_y']}, "
            f"w={cal['actual_w']}, h={cal['actual_h']}"
        )
        print("  sample viewpoints:")

        shown = 0
        for vp in layout["viewpoints"]:
            if not vp.get("found"):
                continue
            marker = " [reference]" if vp.get("is_calibration_reference") else ""
            print(
                f"    - {vp['name']}{marker}: "
                f"actual_x={vp['actual_x']}, actual_y={vp['actual_y']}, "
                f"actual_w={vp['actual_w']}, actual_h={vp['actual_h']} "
                f"(xml: x={vp['xml']['x']}, y={vp['xml']['y']}, "
                f"w={vp['xml']['w']}, h={vp['xml']['h']})"
            )
            shown += 1
            if shown >= max_viewpoints:
                break


def build_calibration_plan(combined_dashboards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return dashboard/worksheet pairs and XML bounds for the calibration UI."""
    plan: list[dict[str, Any]] = []
    for dashboard in combined_dashboards:
        layout_tree = build_dashboard_layout_tree(dashboard)
        reference = suggest_calibration_viewpoint(layout_tree)
        placement = _primary_placement(reference)
        plan.append(
            {
                "dashboard_name": layout_tree["dashboard_name"],
                "worksheet_name": reference["name"],
                "xml_x": _to_number(placement["x"]),
                "xml_y": _to_number(placement["y"]),
                "xml_w": _to_number(placement["w"]),
                "xml_h": _to_number(placement["h"]),
            }
        )
    return plan


def print_calibration_plan(layout_trees: list[dict[str, Any]]) -> None:
    """Show which sheet was auto-selected per dashboard before prompting."""
    print("=" * 80)
    print("Calibration plan (one medium/large sheet per dashboard)")
    print("=" * 80)
    for layout_tree in layout_trees:
        reference = suggest_calibration_viewpoint(layout_tree)
        placement = _primary_placement(reference)
        print(
            f"- {layout_tree['dashboard_name']}: sheet '{reference['name']}' "
            f"(xml x={placement['x']}, y={placement['y']}, "
            f"w={placement['w']}, h={placement['h']})"
        )
    print()


def run_calibration_flow(
    combined_dashboards: list[dict[str, Any]],
    *,
    calibration_file: str | Path | None = None,
    save_to: str | Path | None = None,
    interactive: bool = True,
    name_catalog: list[dict[str, Any]] | None = None,
    parameter_catalog: list[dict[str, Any]] | None = None,
    xml_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Collect one reference sheet's actual bounds per dashboard and compute pixel layouts.
    """
    layout_trees = [build_dashboard_layout_tree(d) for d in combined_dashboards]
    calibrations_by_dashboard: dict[str, dict[str, Any]] = {}

    if calibration_file:
        calibrations_by_dashboard = load_calibration_file(calibration_file)
    elif interactive and sys.stdin.isatty():
        print_calibration_plan(layout_trees)
        collected = []
        for layout_tree in layout_trees:
            calibration = collect_calibration_from_user(layout_tree)
            collected.append(calibration)
            calibrations_by_dashboard[layout_tree["dashboard_name"]] = calibration
        if save_to:
            save_calibration_file(save_to, collected)
    else:
        raise RuntimeError(
            "No calibration input available. Run interactively or pass --calibration-file."
        )

    calibrated = build_calibrated_layouts(
        combined_dashboards,
        calibrations_by_dashboard,
        name_catalog=name_catalog,
        parameter_catalog=parameter_catalog,
        xml_path=xml_path,
    )
    return calibrated


def iter_dashboard_viewpoints(
    combined_dashboards: list[dict[str, Any]],
):
    """
    Yield (dashboard_record, viewpoint_name, viewpoint_data) for downstream extraction.

    Example follow-up (to be implemented later):
        for dashboard, vp_name, vp_data in iter_dashboard_viewpoints(combined):
            layout = dashboard["device_layout"]["hierarchy"]
            ... extract from layout using vp_name / vp_data ...
    """
    for dashboard in combined_dashboards:
        for vp_name, vp_data in dashboard.get("viewpoints", {}).items():
            yield dashboard, vp_name, vp_data


def run_pipeline(
    xml_path: str | Path,
    *,
    save_intermediates: bool = False,
    output_dir: str | Path | None = None,
    extract_datasets: bool = False,
    env_path: str | Path | None = None,
    package_workbook_path: str | Path | None = None,
) -> dict[str, Any]:
    """
    Run steps 1-4 and return joined dashboard records plus worksheet metadata.

    Returns:
        {
            "xml_path": str,
            "dashboard_count": int,
            "dashboards_hierarchy": [...],           # step 1
            "dashboards_device_layout": [...],         # step 2
            "dashboard_windows": [...],                # step 3
            "worksheets": [...],                       # step 4
            "name_catalog": [...],                     # dashboards + worksheets (type, name, uuid)
            "combined_dashboards": [...],              # step 2 + 3 joined
        }
    """
    xml_path = Path(xml_path)
    if output_dir:
        out_dir = Path(output_dir)
    else:
        out_dir = new_workbook_session_dir(xml_path.stem)
    out_dir.mkdir(parents=True, exist_ok=True)

    log_status("Parsing dashboard component hierarchy from workbook XML...")
    dashboards_hierarchy = parse_tableau_dashboards(xml_path)

    log_status("Pruning standard device layout hierarchy...")
    dashboards_device_layout = prune_standard_layout(copy.deepcopy(dashboards_hierarchy))

    log_status("Extracting dashboard viewpoints and window metadata...")
    dashboard_windows = extract_dashboard_windows(xml_path)

    log_status("Fetching worksheet metadata blocks from workbook XML...")
    worksheets = extract_worksheets_content(xml_path)
    log_status("Extracting dashboard window navigation records...")
    window_records = extract_window_navigation_records(xml_path)

    log_status("Combining device layouts with dashboard viewpoints...")
    device_layout_by_name = index_device_layouts(dashboards_device_layout)
    viewpoints_by_name = index_viewpoints(dashboard_windows)
    combined_dashboards = combine_dashboards(device_layout_by_name, viewpoints_by_name)
    log_status("Building workbook name catalog...")
    name_catalog = extract_workbook_name_catalog(
        dashboards_device_layout,
        worksheets,
        window_records,
    )
    log_status("Extracting viewpoint container catalog...")
    viewpoint_container_catalog = extract_workbook_viewpoint_container_catalog(
        combined_dashboards,
        name_catalog,
    )
    log_status("Parsing workbook parameters from XML...")
    parameter_catalog = extract_workbook_parameters_from_xml(xml_path)
    log_status("Mapping parameter controls to dashboards...")
    parameter_controls_catalog = extract_workbook_parameter_controls(
        combined_dashboards,
        parameter_catalog,
    )

    result = {
        "xml_path": str(xml_path),
        "dashboard_count": len(combined_dashboards),
        "dashboards_hierarchy": dashboards_hierarchy,
        "dashboards_device_layout": dashboards_device_layout,
        "dashboard_windows": dashboard_windows,
        "worksheets": worksheets,
        "name_catalog": name_catalog,
        "viewpoint_container_catalog": viewpoint_container_catalog,
        "parameter_catalog": parameter_catalog,
        "parameter_controls_catalog": parameter_controls_catalog,
        "combined_dashboards": combined_dashboards,
    }

    if extract_datasets or save_intermediates:
        log_status("Running datasource inventory and dataset extraction...")
        dataset_workbook_path = Path(package_workbook_path) if package_workbook_path else xml_path
        dataset_result = run_dataset_extraction(
            dataset_workbook_path,
            out_dir,
            env_path=env_path or APP_DIR / ".env",
        )
        result["dataset_extraction"] = {
            "excel_path": dataset_result["excel_path"],
            "catalog_path": dataset_result["catalog_path"],
            "query_output_dir": dataset_result["query_output_dir"],
        }
        result["datasource_catalog"] = dataset_result["catalog"]

    if save_intermediates:
        worksheet_parse_result = run_worksheet_parse(xml_path, out_dir, stem=xml_path.stem)
        result["worksheet_parse"] = {
            "parsed_json_path": worksheet_parse_result["parsed_json_path"],
            "tags_csv_path": worksheet_parse_result["tags_csv_path"],
        }
        result["worksheet_summary"] = worksheet_parse_result["summary"]
        result["worksheets_parsed"] = worksheet_parse_result["worksheets_parsed"]

        log_status("Saving intermediate parser artifacts to session folder...")
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = xml_path.stem

        with (out_dir / f"{stem}_dashboards_hierarchy.json").open("w", encoding="utf-8") as f:
            json.dump(dashboards_hierarchy, f, indent=2, ensure_ascii=False)

        with (out_dir / f"{stem}_dashboards_device_layout.json").open("w", encoding="utf-8") as f:
            json.dump(dashboards_device_layout, f, indent=2, ensure_ascii=False)

        with (out_dir / f"{stem}_dashboard_windows.pydata").open("w", encoding="utf-8") as f:
            f.write("dashboard_windows = ")
            f.write(repr(dashboard_windows))

        with (out_dir / f"{stem}_combined_dashboards.json").open("w", encoding="utf-8") as f:
            json.dump(combined_dashboards, f, indent=2, ensure_ascii=False)

        with (out_dir / f"{stem}_worksheets.json").open("w", encoding="utf-8") as f:
            json.dump(worksheets, f, indent=2, ensure_ascii=False)

        save_workbook_name_catalog_csv(name_catalog, out_dir / f"{stem}_names.csv")
        save_viewpoint_container_catalog_csv(
            viewpoint_container_catalog,
            out_dir / f"{stem}_viewpoint_containers.csv",
        )
        save_workbook_parameters_csv(parameter_catalog, out_dir / f"{stem}_parameters.csv")
        save_parameter_controls_csv(
            parameter_controls_catalog,
            out_dir / f"{stem}_parameter_controls.csv",
        )
        log_status("Building sheet render specs and LLM prompts...")
        sheet_render_package = build_workbook_sheet_render_package(
            worksheets_parsed=result.get("worksheets_parsed"),
            combined_dashboards=combined_dashboards,
            datasource_catalog=result.get("datasource_catalog"),
            parameter_controls_catalog=parameter_controls_catalog,
        )
        sheet_render_paths = save_sheet_render_package(
            sheet_render_package,
            out_dir,
            stem=stem,
        )
        result["sheet_render_specs"] = sheet_render_package
        result["sheet_render_paths"] = sheet_render_paths
        log_status("Intermediate parser artifacts saved.")

    return result


def print_pipeline_summary(result: dict[str, Any]) -> None:
    catalog = result.get("name_catalog") or []
    dashboard_names = [row for row in catalog if row.get("type") == "dashboard"]
    worksheet_names = [row for row in catalog if row.get("type") == "worksheet"]
    print(f"XML: {result['xml_path']}")
    print(f"Dashboards: {len(dashboard_names)}")
    print(f"Worksheets: {len(worksheet_names)}")
    print(f"Worksheet blocks: {len(result.get('worksheets') or [])}\n")

    for dashboard in result["combined_dashboards"]:
        vp_names = list(dashboard.get("viewpoints", {}).keys())
        active = dashboard.get("active_viewpoint")
        print(f"- {dashboard['dashboard_name']}")
        print(f"    dashboard_uuid: {dashboard.get('dashboard_uuid')}")
        print(f"    viewpoints: {len(vp_names)}")
        print(f"    active: {active}")
        if vp_names:
            preview = ", ".join(vp_names[:4])
            suffix = " ..." if len(vp_names) > 4 else ""
            print(f"    sheets: {preview}{suffix}")
        print()


def _running_in_streamlit() -> bool:
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        return get_script_run_ctx() is not None
    except Exception:
        return False


def save_active_workbook(payload: dict[str, Any]) -> None:
    ensure_user_workbooks_dir()
    ACTIVE_WORKBOOK_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def load_active_workbook() -> dict[str, Any] | None:
    if not ACTIVE_WORKBOOK_FILE.exists():
        return None
    try:
        data = json.loads(ACTIVE_WORKBOOK_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def discover_calibrated_files(base_dir: Path | None = None) -> list[Path]:
    ensure_user_workbooks_dir()
    search_root = Path(base_dir) if base_dir else USER_WORKBOOKS_DIR
    files = sorted(search_root.rglob("*_calibrated_layouts.json"))
    active = load_active_workbook() or {}

    ordered: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path | None) -> None:
        if path is None or not path.exists():
            return
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        ordered.append(path)

    active_calibrated = active.get("calibrated_path")
    if active_calibrated:
        add(Path(str(active_calibrated)))

    session_dir = active.get("session_dir")
    if session_dir:
        session_root = Path(str(session_dir))
        if session_root.exists():
            for path in sorted(session_root.rglob("*_calibrated_layouts.json")):
                add(path)

    for path in files:
        add(path)

    return ordered


def calibrated_layout_option_label(path: Path) -> str:
    try:
        return str(path.relative_to(USER_WORKBOOKS_DIR))
    except ValueError:
        return str(path)


def _artifact_search_dirs(
    calibrated_path: Path,
    active_workbook: dict[str, Any] | None = None,
) -> list[Path]:
    active_workbook = active_workbook or {}
    dirs: list[Path] = []
    seen: set[Path] = set()

    def add(candidate: Path | None) -> None:
        if candidate is None:
            return
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        if not candidate.exists() or not candidate.is_dir() or resolved in seen:
            return
        seen.add(resolved)
        dirs.append(candidate)

    for key in ("session_dir", "workbook_dir"):
        value = active_workbook.get(key)
        if value:
            add(Path(str(value)))

    add(calibrated_path.parent)
    if calibrated_path.parent.parent:
        add(calibrated_path.parent.parent)
    return dirs


def _find_artifact_in_dirs(search_dirs: Iterable[Path], glob_pattern: str) -> Path | None:
    for directory in search_dirs:
        matches = sorted(directory.glob(glob_pattern))
        if matches:
            return matches[0]
    return None


def resolve_workbook_artifact_paths(
    calibrated_path: Path,
    active_workbook: dict[str, Any] | None = None,
) -> dict[str, Path | None]:
    """Resolve sibling parser artifacts for a calibrated layouts file."""
    active_workbook = active_workbook or {}
    calibrated_path = Path(calibrated_path)
    search_dirs = _artifact_search_dirs(calibrated_path, active_workbook)
    active_cal = active_workbook.get("calibrated_path")
    use_active = bool(active_cal and Path(str(active_cal)).resolve() == calibrated_path.resolve())

    def pick(active_key: str, glob_pattern: str, discover_fn) -> Path | None:
        if use_active:
            active_value = active_workbook.get(active_key)
            if active_value:
                candidate = Path(str(active_value))
                if candidate.exists():
                    return candidate
        found = _find_artifact_in_dirs(search_dirs, glob_pattern)
        if found is not None:
            return found
        return discover_fn(calibrated_path)

    return {
        "catalog_path": pick("catalog_path", "*_datasource_catalog.json", discover_datasource_catalog_file),
        "worksheets_parsed_path": pick(
            "worksheets_parsed_path",
            "*_worksheets_parsed.json",
            discover_worksheets_parsed_file,
        ),
        "names_csv": pick("names_csv", "*_names.csv", discover_name_catalog_file),
        "combined_path": pick(
            "combined_path",
            "*_combined_dashboards.json",
            discover_combined_dashboards_file,
        ),
    }


def load_calibrated_layouts_file(path: str | Path) -> list[dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8") as f:
        return json.load(f)


def discover_combined_dashboards_file(calibrated_path: Path) -> Path | None:
    calibrated_path = Path(calibrated_path)
    sibling = calibrated_path.with_name(
        calibrated_path.name.replace("_calibrated_layouts.json", "_combined_dashboards.json")
    )
    if sibling.exists():
        return sibling
    matches = sorted(calibrated_path.parent.glob("*_combined_dashboards.json"))
    return matches[0] if matches else None


def discover_workbook_xml_for_calibrated(calibrated_path: Path) -> Path | None:
    calibrated_path = Path(calibrated_path)
    parent = calibrated_path.parent
    extracted = sorted(parent.glob("extracted/*.twb"))
    if extracted:
        return extracted[0]
    twbs = sorted(parent.rglob("*.twb"))
    return twbs[0] if twbs else None


def discover_datasource_catalog_file(calibrated_path: Path) -> Path | None:
    calibrated_path = Path(calibrated_path)
    sibling = calibrated_path.with_name(
        calibrated_path.name.replace("_calibrated_layouts.json", "_datasource_catalog.json")
    )
    if sibling.exists():
        return sibling
    matches = sorted(calibrated_path.parent.glob("*_datasource_catalog.json"))
    return matches[0] if matches else None


def discover_worksheets_parsed_file(calibrated_path: Path) -> Path | None:
    calibrated_path = Path(calibrated_path)
    sibling = calibrated_path.with_name(
        calibrated_path.name.replace("_calibrated_layouts.json", "_worksheets_parsed.json")
    )
    if sibling.exists():
        return sibling
    matches = sorted(calibrated_path.parent.glob("*_worksheets_parsed.json"))
    return matches[0] if matches else None


def load_dashboard_filter_context(
    calibrated_path: Path,
    active_workbook: dict[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, Any] | None, Path | None, list[dict[str, Any]]]:
    quick_filter_names: dict[str, str] = {}
    datasource_catalog: dict[str, Any] | None = None
    catalog_path: Path | None = None
    worksheets: list[dict[str, Any]] = []
    active_workbook = active_workbook or {}
    artifacts = resolve_workbook_artifact_paths(calibrated_path, active_workbook)

    worksheets_path = artifacts.get("worksheets_parsed_path")
    if worksheets_path and worksheets_path.exists():
        worksheets = json.loads(worksheets_path.read_text(encoding="utf-8"))
        quick_filter_names = build_quick_filter_display_names(worksheets)

    catalog_path = artifacts.get("catalog_path")
    if catalog_path and catalog_path.exists():
        datasource_catalog = load_datasource_catalog(catalog_path)

    return quick_filter_names, datasource_catalog, catalog_path, worksheets


def rehydrate_calibrated_layouts(
    layouts: list[dict[str, Any]],
    calibrated_path: Path,
    *,
    name_catalog: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """
    Rebuild calibrated component lists from sibling combined-dashboard JSON.

    Older ``*_calibrated_layouts.json`` files may omit paramctrl components that
    were added after calibration; this keeps the viewer in sync without rerunning
    the full calibration UI.
    """
    calibrated_path = Path(calibrated_path)
    combined_path = discover_combined_dashboards_file(calibrated_path)
    xml_path = discover_workbook_xml_for_calibrated(calibrated_path)
    if combined_path is None or xml_path is None:
        return layouts

    with combined_path.open("r", encoding="utf-8") as f:
        combined_dashboards = json.load(f)
    combined_by_name = {item["dashboard_name"]: item for item in combined_dashboards}
    dashboard_names = set(combined_by_name)
    parameter_catalog = extract_workbook_parameters_from_xml(xml_path)
    if name_catalog is None:
        name_catalog = _load_name_catalog_for_layouts(calibrated_path)

    rehydrated: list[dict[str, Any]] = []
    for dashboard in layouts:
        name = dashboard["dashboard_name"]
        calibration = dashboard.get("calibration")
        if name not in combined_by_name or not calibration:
            rehydrated.append(dashboard)
            continue

        cal_record = {
            "dashboard_name": name,
            "reference_viewpoint": calibration["reference_viewpoint"],
            "actual_x": calibration["actual_x"],
            "actual_y": calibration["actual_y"],
            "actual_w": calibration["actual_w"],
            "actual_h": calibration["actual_h"],
        }
        layout_tree = build_dashboard_layout_tree(
            combined_by_name[name],
            parameter_catalog=parameter_catalog,
        )
        fresh = apply_pixel_calibration(layout_tree, cal_record)
        fresh["parameters"] = layout_tree.get("parameters") or []
        if name_catalog:
            annotate_button_navigation(
                fresh.get("components") or [],
                name_catalog,
                dashboard_names=dashboard_names,
            )
        rehydrated.append(fresh)
    return rehydrated


def discover_name_catalog_file(calibrated_path: Path) -> Path | None:
    calibrated_path = Path(calibrated_path)
    sibling = calibrated_path.with_name(
        calibrated_path.name.replace("_calibrated_layouts.json", "_names.csv")
    )
    if sibling.exists():
        return sibling
    matches = sorted(calibrated_path.parent.glob("*_names.csv"))
    return matches[0] if matches else None


def _load_name_catalog_for_layouts(calibrated_path: Path) -> list[dict[str, Any]]:
    catalog_path = discover_name_catalog_file(calibrated_path)
    if catalog_path is None:
        return []
    return load_workbook_name_catalog_csv(catalog_path)


def dashboard_components_in_source_order(dashboard: dict[str, Any]) -> list[dict[str, Any]]:
    """Return components in stored JSON sequence; never regroup by type."""
    components = dashboard.get("components")
    if components:
        return sorted(
            list(components),
            key=lambda item: int(item.get("order", 0)),
        )

    return [
        {**vp, "component_type": "viewpoint", "order": idx}
        for idx, vp in enumerate(dashboard.get("viewpoints") or [])
        if vp.get("found")
    ]


def _css_escape(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _zone_style_css_declarations(attr: dict[str, Any] | None) -> list[str]:
    """
    Convert Tableau zone-style ``attr`` values into CSS declarations.

    Known visual keys get explicit mapping; remaining attr pairs that already look
    like CSS properties are passed through so new styles render without code changes.
    """
    attr = attr or {}
    declarations: list[str] = []
    handled = {"border-color", "border-style", "border-width"}

    background = attr.get("background-color")
    if background:
        declarations.append(f"background-color: {_css_escape(background)}")
        handled.add("background-color")

    border_style = attr.get("border-style")
    border_width = attr.get("border-width")
    border_color = attr.get("border-color")
    has_visible_border = (
        border_style not in (None, "", "none")
        and border_width not in (None, "", "0")
    )
    if has_visible_border:
        width_css = f"{_css_escape(border_width)}px"
        style_css = _css_escape(border_style)
        color_css = _css_escape(border_color or "#000000")
        declarations.append(f"border: {width_css} {style_css} {color_css}")
    elif any(attr.get(key) is not None for key in ("border-style", "border-width", "border-color")):
        declarations.append("border: none")

    for box_key in ("margin", "padding"):
        value = attr.get(box_key)
        if value not in (None, ""):
            declarations.append(f"{box_key}: {_css_escape(value)}px")
            handled.add(box_key)

    for key, value in attr.items():
        if key in handled or value in (None, ""):
            continue
        if key.startswith("border-") or key.endswith("-color") or key in {"opacity"}:
            declarations.append(f"{key}: {_css_escape(value)}")

    return declarations


_BITMAP_DATA_URI_CACHE: dict[str, str | None] = {}


def _bitmap_search_directories() -> list[Path]:
    ensure_user_workbooks_dir()
    dirs: list[Path] = [
        USER_WORKBOOKS_DIR,
        SHARED_IMAGES_DIR,
        SHARED_IMAGES_DIR / "Image",
        SHARED_IMAGES_DIR / "Images",
    ]
    active = load_active_workbook() or {}
    image_dirs = list(active.get("image_dirs") or [])
    if active.get("image_dir"):
        image_dirs.insert(0, active["image_dir"])
    if active.get("workbook_dir"):
        workbook_dir = Path(active["workbook_dir"])
        dirs.insert(0, workbook_dir)
        dirs.insert(1, workbook_dir / "Image")
        dirs.insert(2, workbook_dir / "Images")
        dirs.insert(3, workbook_dir / "extracted")
        dirs.insert(4, workbook_dir / "extracted" / "Image")
    for raw in image_dirs:
        path = Path(raw)
        dirs.insert(0, path)
        dirs.insert(1, path / "Image")

    unique: list[Path] = []
    seen: set[str] = set()
    for directory in dirs:
        key = str(directory)
        if key in seen:
            continue
        seen.add(key)
        unique.append(directory)
    return unique


def resolve_bitmap_data_uri(param: str | None) -> str | None:
    """Embed a local image as a data URI when the file referenced by ``param`` exists."""
    if not param:
        return None
    if param in _BITMAP_DATA_URI_CACHE:
        return _BITMAP_DATA_URI_CACHE[param]

    rel = Path(str(param))
    candidates: list[Path] = []
    for base in _bitmap_search_directories():
        candidates.extend(
            [
                base / param,
                base / rel,
                base / rel.name,
                base / "Image" / rel.name,
            ]
        )

    data_uri: str | None = None
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            if not path.is_file():
                continue
            mime, _ = mimetypes.guess_type(path.name)
            encoded = base64.b64encode(path.read_bytes()).decode("ascii")
            data_uri = f"data:{mime or 'image/png'};base64,{encoded}"
            break
        except OSError:
            continue

    _BITMAP_DATA_URI_CACHE[param] = data_uri
    return data_uri


def _positioned_zone_style(x: float, y: float, w: float, h: float, z_index: int, extra: list[str] | None = None) -> str:
    parts = [
        f"left: {x:.0f}px",
        f"top: {y:.0f}px",
        f"width: {w:.0f}px",
        f"height: {h:.0f}px",
        f"z-index: {z_index}",
    ]
    if extra:
        parts.extend(extra)
    return "; ".join(parts)


def _render_viewpoint_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    name = html.escape(component.get("name") or "viewpoint")
    style = _positioned_zone_style(x, y, w, h, z_index)
    accepted_html = component.get("accepted_sheet_html")
    if accepted_html:
        zoom_type = str(component.get("accepted_sheet_zoom") or "entire-view").lower()
        is_fit_width = zoom_type == "fit-width"
        overflow = "auto" if is_fit_width or component.get("accepted_sheet_scroll") else "hidden"
        compact_class = " viewpoint-slot-compact" if h < 40 and not is_fit_width else ""
        zoom_class = " viewpoint-zoom-fit-width" if is_fit_width else " viewpoint-zoom-entire-view"
        return f"""
                <div class="viewpoint-zone viewpoint-zone-rendered{compact_class}{zoom_class}" title="{name}" style="{style}; overflow:{overflow};">
                  <div class="viewpoint-sheet-content">
                    {accepted_html}
                  </div>
                </div>
                """
    return f"""
                <div class="viewpoint-zone" title="{name}" style="{style}"></div>
                """


def _render_formatted_text_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    label = html.escape(component.get("name") or component.get("text") or "formatted-text")
    text_align = html.escape(str(component.get("text_align") or "left"))
    background_color = html.escape(str(component.get("background_color") or "transparent"))
    content_html = _render_formatted_text_content_html(component)

    zone_classes = ["formatted-text-zone", f"formatted-text-align-{text_align}"]
    if component.get("overflow_risk"):
        zone_classes.append("overflow-risk")
    if component.get("overlaps_with"):
        zone_classes.append("overlap-risk")
    if component.get("scroll_enabled"):
        zone_classes.append("scroll-enabled")
    class_attr = html.escape(" ".join(zone_classes))

    tooltip_bits = [label]
    if component.get("overflow_risk"):
        tooltip_bits.append("overflow risk")
    if component.get("overlaps_with"):
        tooltip_bits.append(f"overlaps: {', '.join(component['overlaps_with'][:3])}")
    if component.get("scroll_enabled"):
        tooltip_bits.append("scroll enabled")
    title = html.escape(" | ".join(tooltip_bits))
    style = _positioned_zone_style(
        x, y, w, h, z_index, [f"background-color: {background_color}"]
    )

    return f"""
                <div class="{class_attr}" title="{title}" style="{style}">
                  <div class="formatted-text-content">{content_html}</div>
                </div>
                """


def _render_bitmap_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    param = component.get("param")
    attr = component.get("attr") or {}
    name = html.escape(
        component.get("name")
        or (Path(str(param)).name if param else None)
        or "bitmap"
    )
    alt = html.escape(str(component.get("alt_text") or name))
    url = component.get("url")
    data_uri = resolve_bitmap_data_uri(param)
    object_fit = "fill" if str(component.get("is_scaled")) == "1" else "contain"

    tooltip_bits = [name]
    if param:
        tooltip_bits.append(str(param))
    if url:
        tooltip_bits.append(str(url))
    title = html.escape(" | ".join(tooltip_bits))

    style = _positioned_zone_style(x, y, w, h, z_index, _zone_style_css_declarations(attr))

    if data_uri:
        inner_html = (
            f'<img src="{html.escape(data_uri, quote=True)}" alt="{alt}" '
            f'style="width: 100%; height: 100%; object-fit: {object_fit}; display: block;" />'
        )
    else:
        inner_html = f'<div class="bitmap-fallback">{name}</div>'

    if url:
        href = html.escape(str(url), quote=True)
        inner_html = f'<a class="bitmap-link" href="{href}" target="_blank" rel="noopener noreferrer">{inner_html}</a>'

    return f"""
                <div class="bitmap-zone" title="{title}" style="{style}">
                  {inner_html}
                </div>
                """


def _render_button_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    caption = component.get("caption") or component.get("name") or "button"
    tooltip = component.get("tooltip") or caption
    target_id = component.get("target_id")
    target_name = component.get("target_name")
    target_type = component.get("target_type")
    navigable = bool(component.get("target_navigable") and target_name)
    tooltip_bits = [str(tooltip)]
    if target_name:
        tooltip_bits.append(f"opens {target_type or 'target'}: {target_name}")
    elif target_id:
        tooltip_bits.append(f"target: {{{target_id}}}")
    title = html.escape(" | ".join(tooltip_bits))
    extra_style = _zone_style_css_declarations(component.get("attr") or {})
    zone_classes = ["button-zone"]
    if component.get("button_type") == "image" or component.get("image_path"):
        zone_classes.append("button-image")
        image_path = component.get("image_path")
        data_uri = resolve_bitmap_data_uri(image_path)
        name = html.escape(
            str(component.get("name") or (Path(str(image_path)).name if image_path else "button"))
        )
        if data_uri:
            inner_html = (
                f'<img src="{html.escape(data_uri, quote=True)}" alt="{name}" '
                f'style="width: 100%; height: 100%; object-fit: contain; display: block;" />'
            )
        else:
            inner_html = f'<div class="bitmap-fallback">{name}</div>'
    else:
        zone_classes.append("button-text")
        if component.get("background_color") and not any(
            decl.startswith("background-color:") for decl in extra_style
        ):
            extra_style.append(f"background-color: {_css_escape(component['background_color'])}")
        if component.get("fontcolor"):
            extra_style.append(f"color: {_css_escape(component['fontcolor'])}")
        if component.get("fontsize"):
            extra_style.append(f"font-size: {_css_escape(component['fontsize'])}px")
        if component.get("fontname"):
            extra_style.append(f"font-family: '{_css_escape(component['fontname'])}', sans-serif")
        if component.get("bold"):
            extra_style.append("font-weight: bold")
        inner_html = f'<span class="button-caption">{html.escape(str(caption))}</span>'

    if navigable:
        zone_classes.append("button-navigable")
    class_attr = html.escape(" ".join(zone_classes))
    style = _positioned_zone_style(x, y, w, h, z_index, extra_style)
    nav_attr = (
        f' data-nav-dashboard="{html.escape(str(target_name), quote=True)}" role="button" tabindex="0"'
        if navigable
        else ""
    )

    return f"""
                <div class="{class_attr}" title="{title}" style="{style}"{nav_attr}>
                  {inner_html}
                </div>
                """


def _strip_tableau_literal(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return text[1:-1]
    return text


def streamlit_slider_args(component: dict[str, Any]) -> dict[str, Any]:
    """Build kwargs for ``st.slider`` from a calibrated paramctrl component."""
    min_v = _parse_numeric(component.get("range_min") or 0)
    max_v = _parse_numeric(component.get("range_max") or 100)
    step = _parse_numeric(component.get("range_granularity") or 1) or 1.0
    if step <= 0:
        step = 1.0

    value = _parse_numeric(component.get("current_value") or min_v)
    value = max(min_v, min(max_v, value))
    steps_from_min = round((value - min_v) / step)
    value = min_v + steps_from_min * step
    value = max(min_v, min(max_v, value))

    label = _paramctrl_label_text(component)
    datatype = str(component.get("datatype") or "").lower()
    use_int = datatype == "integer" or (
        abs(step - round(step)) < 1e-9
        and abs(min_v - round(min_v)) < 1e-9
        and abs(max_v - round(max_v)) < 1e-9
    )

    if use_int:
        return {
            "label": label,
            "min_value": int(round(min_v)),
            "max_value": int(round(max_v)),
            "value": int(round(value)),
            "step": max(1, int(round(step))),
        }

    return {
        "label": label,
        "min_value": float(min_v),
        "max_value": float(max_v),
        "value": float(value),
        "step": float(step),
    }


def paramctrl_slider_components(components: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return paramctrl components that should render as Streamlit sliders."""
    return [
        component
        for component in components or []
        if component.get("component_type") == "paramctrl" and component.get("render_as") == "slider"
    ]


def render_streamlit_paramctrl_sliders(
    components: list[dict[str, Any]] | None,
    *,
    dashboard_name: str,
) -> None:
    """Render range parameter controls with native ``st.slider`` widgets."""
    import streamlit as st

    sliders = paramctrl_slider_components(components)
    if not sliders:
        return

    st.markdown("**Range parameters**")
    if len(sliders) == 1:
        component = sliders[0]
        slider_key = (
            f"param-slider::{dashboard_name}::"
            f"{component.get('param') or component.get('column_name') or 0}"
        )
        st.slider(key=slider_key, **streamlit_slider_args(component))
        return

    columns = st.columns(len(sliders))
    for idx, component in enumerate(sliders):
        with columns[idx]:
            slider_key = (
                f"param-slider::{dashboard_name}::"
                f"{component.get('param') or component.get('column_name') or idx}"
            )
            st.slider(key=slider_key, **streamlit_slider_args(component))


def _parse_numeric(value: Any) -> float:
    try:
        return float(_strip_tableau_literal(value))
    except (TypeError, ValueError):
        return 0.0


def _paramctrl_label_text(component: dict[str, Any]) -> str:
    title = str(component.get("title_text") or "").strip()
    caption = str(component.get("caption") or "").strip()
    if title:
        return title
    if caption:
        return caption
    return str(component.get("name") or "Parameter").strip()


def _infer_paramctrl_label_position(component: dict[str, Any], w: float, h: float) -> str:
    """
    Infer whether the label sits to the left or above the control.

    Tableau compact paramctrl zones are wide and shallow when the label is inline
    on the left; taller zones stack the label above the dropdown or slider.
    """
    xml = component.get("xml") or {}
    try:
        xml_w = float(xml.get("w") or w)
        xml_h = float(xml.get("h") or h)
    except (TypeError, ValueError):
        xml_w, xml_h = w, h
    aspect = xml_w / max(xml_h, 1.0)
    if aspect >= 9.0 or h <= 30:
        return "left"
    return "top"


def _paramctrl_label_align_class(component: dict[str, Any]) -> str:
    align = str(component.get("title_align") or "").strip().lower()
    if align in {"1", "center", "centre"}:
        return "paramctrl-label-align-center"
    if align in {"2", "right"}:
        return "paramctrl-label-align-right"
    return "paramctrl-label-align-left"


def _paramctrl_show_slider_readout(component: dict[str, Any], h: float, label_position: str) -> bool:
    if component.get("hide_readout"):
        return False
    if label_position == "left":
        return False
    return h >= 36


def _paramctrl_show_slider_bounds(h: float, label_position: str) -> bool:
    if label_position == "left":
        return False
    return h >= 48


def _render_paramctrl_control_html(
    component: dict[str, Any],
    *,
    render_as: str,
    caption: str,
    param: str,
    h: float,
    label_position: str,
) -> str:
    if render_as == "slider":
        slider_args = streamlit_slider_args(component)
        min_val = slider_args["min_value"]
        max_val = slider_args["max_value"]
        step = slider_args["step"]
        value = slider_args["value"]
        parts: list[str] = []
        if _paramctrl_show_slider_readout(component, h, label_position):
            parts.append(
                f'<div class="paramctrl-slider-readout" data-for="{param}">{html.escape(str(value))}</div>'
            )
        parts.append(
            f'<input type="range" class="paramctrl-slider" data-param="{param}" '
            f'min="{html.escape(str(min_val))}" max="{html.escape(str(max_val))}" '
            f'step="{html.escape(str(step))}" value="{html.escape(str(value))}" '
            f'aria-label="{caption}" />'
        )
        if _paramctrl_show_slider_bounds(h, label_position):
            parts.append(
                f'<div class="paramctrl-slider-bounds">'
                f"<span>{html.escape(str(min_val))}</span>"
                f"<span>{html.escape(str(max_val))}</span>"
                f"</div>"
            )
        return "".join(parts)

    if render_as == "select":
        options: list[str] = []
        members = component.get("members") or []
        aliases = component.get("aliases") or {}
        current_value = _strip_tableau_literal(component.get("current_value") or "")
        trigger_text = caption
        if members:
            for member in members:
                raw_value = _strip_tableau_literal(member.get("value"))
                label = member.get("alias") or aliases.get(member.get("value") or "") or raw_value
                if raw_value == current_value:
                    trigger_text = str(label)
                options.append(
                    f'<button type="button" class="paramctrl-menu-option" '
                    f'data-value="{html.escape(raw_value)}">'
                    f"{html.escape(str(label))}</button>"
                )
        elif aliases:
            for key, label in aliases.items():
                raw_value = _strip_tableau_literal(key)
                if raw_value == current_value:
                    trigger_text = str(label)
                options.append(
                    f'<button type="button" class="paramctrl-menu-option" '
                    f'data-value="{html.escape(raw_value)}">'
                    f"{html.escape(str(label))}</button>"
                )
        if not options:
            options.append(f'<div class="filter-popover-empty">{html.escape(caption)}</div>')
        return (
            f'<div class="paramctrl-dropdown floating-menu-host" data-param="{param}">'
            f'<button type="button" class="paramctrl-dropdown-trigger" aria-label="{caption}" '
            f'aria-haspopup="listbox" aria-expanded="false">'
            f'<span class="paramctrl-trigger-text">{html.escape(str(trigger_text))}</span>'
            f'<span class="filter-trigger-caret" aria-hidden="true">▾</span>'
            f"</button>"
            f'<div class="paramctrl-menu-panel floating-menu-panel" hidden>'
            f'<div class="filter-popover-options filter-menu-options">{"".join(options)}</div>'
            f"</div>"
            f"</div>"
        )

    return f'<div class="paramctrl-compact">{caption}</div>'


def _render_filter_control_html(
    component: dict[str, Any],
    *,
    caption: str,
    param: str,
    datasource: str,
    field_name: str,
) -> str:
    render_as = component.get("render_as") or infer_filter_render_as(component.get("mode"))
    values = component.get("filter_values") or []
    applied_values = component.get("applied_values") or []
    if render_as == "multiselect" and values and not applied_values:
        applied_values = list(values)
    applied_json = html.escape(json.dumps(applied_values, ensure_ascii=False))
    values_scope = html.escape(str(component.get("values_scope") or "database"))

    data_attrs = (
        f'data-param="{param}" '
        f'data-datasource="{datasource}" '
        f'data-field="{field_name}" '
        f'data-values-scope="{values_scope}" '
        f'data-applied-values="{applied_json}"'
    )

    if render_as == "multiselect":
        applied_set = set(str(value) for value in applied_values)
        checkbox_html: list[str] = []
        for value in values:
            escaped_value = html.escape(str(value))
            checked = " checked" if not applied_set or str(value) in applied_set else ""
            checkbox_html.append(
                f'<label class="filter-popover-option">'
                f'<input type="checkbox" class="filter-option-checkbox" '
                f'value="{escaped_value}"{checked}>'
                f"<span>{escaped_value}</span>"
                f"</label>"
            )
        if not checkbox_html:
            checkbox_html.append(
                '<div class="filter-popover-empty">No values loaded</div>'
            )
        trigger_text = (
            DASHBOARD_FILTER_ALL_VALUES_LABEL
            if len(applied_values) >= len(values) and values
            else f"({len(applied_values)})"
        )
        return (
            f'<div class="filter-checkdropdown floating-menu-host" {data_attrs} '
            f'data-filter-mode="checkdropdown">'
            f'<button type="button" class="filter-dropdown-trigger" '
            f'aria-label="{caption}" aria-haspopup="listbox" aria-expanded="false">'
            f'<span class="filter-trigger-text">{html.escape(trigger_text)}</span>'
            f'<span class="filter-trigger-caret" aria-hidden="true">▾</span>'
            f"</button>"
            f'<div class="filter-popover-panel floating-menu-panel" hidden>'
            f'<div class="filter-popover-options">{"".join(checkbox_html)}</div>'
            f'<button type="button" class="filter-apply-btn">Apply</button>'
            f"</div>"
            f"</div>"
        )

    ui_values = dropdown_filter_ui_values(values)
    option_buttons: list[str] = []
    selected_value = str(applied_values[0]) if applied_values else DASHBOARD_FILTER_ALL_VALUES
    if selected_value not in ui_values:
        selected_value = DASHBOARD_FILTER_ALL_VALUES
    for value in ui_values:
        escaped_value = html.escape(str(value))
        selected_class = " is-selected" if str(value) == selected_value else ""
        option_label = html.escape(dashboard_filter_option_label(value))
        option_buttons.append(
            f'<button type="button" class="filter-menu-option{selected_class}" data-value="{escaped_value}">'
            f"{option_label}</button>"
        )
    if not option_buttons:
        option_buttons.append('<div class="filter-popover-empty">No values loaded</div>')

    first_value = html.escape(dashboard_filter_option_label(selected_value))
    return (
        f'<div class="filter-dropdown floating-menu-host" {data_attrs} data-filter-mode="dropdown">'
        f'<button type="button" class="filter-dropdown-trigger" '
        f'aria-label="{caption}" aria-haspopup="listbox" aria-expanded="false">'
        f'<span class="filter-trigger-text">{first_value}</span>'
        f'<span class="filter-trigger-caret" aria-hidden="true">▾</span>'
        f"</button>"
        f'<div class="filter-popover-panel floating-menu-panel" hidden>'
        f'<div class="filter-popover-options filter-menu-options">{"".join(option_buttons)}</div>'
        f"</div>"
        f"</div>"
    )


def _render_filter_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    caption = html.escape(
        str(component.get("display_name") or component.get("name") or "Filter")
    )
    param = html.escape(str(component.get("param") or ""))
    mode = html.escape(str(component.get("mode") or "dropdown"))
    render_as = component.get("render_as") or infer_filter_render_as(component.get("mode"))
    datasource = html.escape(str(component.get("datasource_internal_name") or ""))
    field_name = html.escape(str(component.get("field_name") or ""))

    tooltip_bits = [caption, param]
    if datasource:
        tooltip_bits.append(datasource)
    if field_name:
        tooltip_bits.append(field_name)
    tooltip_bits.append(f"mode: {mode}")
    title_attr = html.escape(" | ".join(bit for bit in tooltip_bits if bit))

    control_html = _render_filter_control_html(
        component,
        caption=caption,
        param=param,
        datasource=datasource,
        field_name=field_name,
    )
    zone_classes = [
        "filter-zone",
        f"filter-{render_as}",
        f"filter-mode-{mode}",
    ]
    body_html = (
        f'<div class="filter-body">'
        f'<div class="filter-label">{caption}</div>'
        f'<div class="filter-control">{control_html}</div>'
        f"</div>"
    )
    style = _positioned_zone_style(x, y, w, h, z_index)
    class_attr = html.escape(" ".join(zone_classes))
    zone_data_attrs = (
        f'data-param="{param}" data-datasource="{datasource}" data-field="{field_name}"'
    )
    return f"""
                <div class="{class_attr}" {zone_data_attrs} title="{title_attr}" style="{style}">
                  {body_html}
                </div>
                """


def _render_paramctrl_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    render_as = component.get("render_as") or "compact"
    caption = html.escape(str(component.get("caption") or component.get("name") or "Parameter"))
    label_text = html.escape(_paramctrl_label_text(component))
    mode = html.escape(str(component.get("mode") or ""))
    param = html.escape(str(component.get("param") or ""))

    tooltip_bits = [label_text]
    if param:
        tooltip_bits.append(param)
    if mode:
        tooltip_bits.append(f"mode: {mode}")
    if component.get("param_domain_type"):
        tooltip_bits.append(f"domain: {component['param_domain_type']}")
    title_attr = html.escape(" | ".join(tooltip_bits))

    label_position = _infer_paramctrl_label_position(component, w, h)
    raw_label = _paramctrl_label_text(component)
    label_text = html.escape(raw_label)

    zone_classes = [
        "paramctrl-zone",
        f"paramctrl-{render_as}",
        f"paramctrl-label-{label_position}",
    ]

    control_html = _render_paramctrl_control_html(
        component,
        render_as=render_as,
        caption=caption,
        param=param,
        h=h,
        label_position=label_position,
    )

    if raw_label:
        label_classes = ["paramctrl-label", _paramctrl_label_align_class(component)]
        body_html = (
            f'<div class="paramctrl-body">'
            f'<div class="{" ".join(label_classes)}">{label_text}</div>'
            f'<div class="paramctrl-control">{control_html}</div>'
            f"</div>"
        )
    else:
        body_html = f'<div class="paramctrl-body paramctrl-body-control-only">{control_html}</div>'

    style = _positioned_zone_style(x, y, w, h, z_index)
    class_attr = html.escape(" ".join(zone_classes))
    return f"""
                <div class="{class_attr}" title="{title_attr}" style="{style}">
                  {body_html}
                </div>
                """


def _render_generic_component_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    component_type = html.escape(str(component.get("component_type") or "component"))
    name = html.escape(str(component.get("name") or component_type))
    attr = component.get("attr") or {}
    extra = _zone_style_css_declarations(attr)
    if component.get("background_color") and "background-color" not in attr:
        extra.append(f"background-color: {_css_escape(component['background_color'])}")
    style = _positioned_zone_style(x, y, w, h, z_index, extra)
    return f"""
                <div class="generic-zone" title="{component_type}: {name}" style="{style}"></div>
                """


COMPONENT_LAYER_RENDERERS: dict[str, Callable[..., str]] = {
    "viewpoint": _render_viewpoint_layer_html,
    "formatted-text": _render_formatted_text_layer_html,
    "bitmap": _render_bitmap_layer_html,
    "button": _render_button_layer_html,
    "paramctrl": _render_paramctrl_layer_html,
    "filter": _render_filter_layer_html,
}


def _render_component_layer_html(
    component: dict[str, Any],
    *,
    x: float,
    y: float,
    w: float,
    h: float,
    z_index: int,
) -> str:
    renderer = COMPONENT_LAYER_RENDERERS.get(
        component.get("component_type") or "",
        _render_generic_component_layer_html,
    )
    return renderer(component, x=x, y=y, w=w, h=h, z_index=z_index)


_tableau_canvas_component = None


def _get_tableau_canvas_component():
    """Lazy custom component so the CLI pipeline can run without Streamlit installed."""
    global _tableau_canvas_component
    if _tableau_canvas_component is None:
        import streamlit.components.v1 as components

        _tableau_canvas_component = components.declare_component(
            "tableau_dashboard_canvas",
            path=str(APP_DIR / "tableau_dashboard_canvas"),
        )
    return _tableau_canvas_component


def render_dashboard_canvas(
    dashboard_html: str,
    *,
    height: int,
    key: str,
) -> Any:
    """Render the dashboard HTML and return a navigation event from button clicks."""
    component = _get_tableau_canvas_component()
    return component(html=dashboard_html, height=int(height), key=key, default=None)


def _parse_canvas_event(event: Any) -> dict[str, Any] | None:
    if not event:
        return None
    payload: Any = event
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    return payload if isinstance(payload, dict) else None


def _clicked_dashboard_name(event: Any, dashboard_names: list[str]) -> str | None:
    payload = _parse_canvas_event(event)
    if not payload:
        return None
    name = payload.get("dashboard")
    if isinstance(name, dict):
        name = name.get("dashboard")
    if name in dashboard_names:
        return str(name)
    return None


def _filter_apply_event(event: Any) -> dict[str, Any] | None:
    payload = _parse_canvas_event(event)
    if not payload or payload.get("type") != "filter_apply":
        return None
    return payload


def render_dashboard_html(
    dashboard: dict[str, Any],
    *,
    max_canvas_width: int = 1200,
) -> str:
    size = dashboard["dashboard_size_pixels"]
    dash_w = int(size["w"])
    dash_h = int(size["h"])
    scale = min(max_canvas_width / dash_w, 1.0)

    canvas_w = int(round(dash_w * scale))
    canvas_h = int(round(dash_h * scale))

    components = dashboard_components_in_source_order(dashboard)

    layers_html = []
    for index, component in enumerate(components):
        if component.get("actual_x") is None:
            continue

        x = int(component["actual_x"]) * scale
        y = int(component["actual_y"]) * scale
        w = max(int(component["actual_w"]) * scale, 1)
        h = max(int(component["actual_h"]) * scale, 1)
        z_index = layout_layer_z_index(component, index)
        layers_html.append(
            _render_component_layer_html(
                component, x=x, y=y, w=w, h=h, z_index=z_index
            )
        )

    return f"""
    <!DOCTYPE html>
    <html>
      <head>
        <meta charset="utf-8" />
        <style>
          body {{
            margin: 0;
            padding: 0;
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            background: transparent;
          }}
          .dashboard-shell {{
            position: relative;
            width: {canvas_w}px;
            height: {canvas_h}px;
            background: #ffffff;
            border: 2px solid #1f2937;
            box-shadow: 0 8px 24px rgba(15, 23, 42, 0.12);
            overflow: hidden;
          }}
          .viewpoint-zone {{
            position: absolute;
            box-sizing: border-box;
            border: 1.5px solid #2563eb;
            background: transparent;
            cursor: help;
          }}
          .viewpoint-zone-rendered {{
            background: #ffffff;
            cursor: default;
            padding: 0;
            border-color: #d1d5db;
          }}
          .viewpoint-sheet-content {{
            width: 100%;
            height: 100%;
            overflow: hidden;
            box-sizing: border-box;
          }}
          .viewpoint-zoom-entire-view .viewpoint-sheet-content {{
            contain: layout size;
          }}
          .viewpoint-zoom-fit-width .viewpoint-sheet-content {{
            contain: layout;
            height: auto;
            min-height: 100%;
            overflow: visible;
          }}
          .viewpoint-sheet-content .sheet-preview-root {{
            width: 100%;
            margin: 0;
            padding: 0;
            box-sizing: border-box;
          }}
          .viewpoint-zoom-entire-view .viewpoint-sheet-content .sheet-preview-root {{
            height: 100%;
            min-height: 0;
            max-width: 100%;
            max-height: 100%;
            overflow: hidden;
          }}
          .viewpoint-zoom-fit-width .viewpoint-sheet-content .sheet-preview-root {{
            height: auto;
            min-height: 0;
            max-width: 100%;
            max-height: none;
            overflow: visible;
          }}
          .viewpoint-sheet-content .sheet-preview-root * {{
            max-width: 100%;
            box-sizing: border-box;
          }}
          .viewpoint-zoom-entire-view .viewpoint-sheet-content .js-plotly-plot,
          .viewpoint-zoom-entire-view .viewpoint-sheet-content .plot-container,
          .viewpoint-zoom-entire-view .viewpoint-sheet-content .svg-container,
          .viewpoint-zoom-entire-view .viewpoint-sheet-content .main-svg {{
            width: 100% !important;
            height: 100% !important;
          }}
          .viewpoint-zoom-fit-width .viewpoint-sheet-content .js-plotly-plot,
          .viewpoint-zoom-fit-width .viewpoint-sheet-content .plot-container {{
            width: 100% !important;
            max-width: 100% !important;
            height: auto !important;
          }}
          .viewpoint-sheet-content .plotly .main-svg {{
            position: absolute;
            top: 0;
            left: 0;
          }}
          .viewpoint-zone-rendered.viewpoint-zoom-fit-width {{
            overflow-x: hidden;
            overflow-y: auto;
          }}
          .viewpoint-zone-rendered.viewpoint-zoom-entire-view {{
            overflow: hidden;
          }}
          .viewpoint-zone-rendered.viewpoint-slot-compact .viewpoint-sheet-content {{
            overflow: hidden;
          }}
          .viewpoint-zone-rendered.viewpoint-slot-compact .viewpoint-sheet-content .sheet-preview-root {{
            height: 100%;
            min-height: 0;
          }}
          .viewpoint-zone-rendered.viewpoint-slot-compact .viewpoint-sheet-content div[style] {{
            width: 100% !important;
            height: 100% !important;
            max-height: 100% !important;
            min-height: 0 !important;
            font-size: 10px !important;
            line-height: 1.1 !important;
          }}
          .sheet-preview-table {{
            width: 100%;
            border-collapse: collapse;
            font-size: 11px;
          }}
          .sheet-render-error {{
            color: #b91c1c;
            font-size: 12px;
            padding: 8px;
          }}
          .formatted-text-zone {{
            position: absolute;
            box-sizing: border-box;
            border: 1px dashed #9ca3af;
            padding: 2px 4px;
            overflow: hidden;
            cursor: help;
            display: flex;
            flex-direction: column;
            justify-content: center;
            align-items: stretch;
          }}
          .formatted-text-zone.scroll-enabled {{
            overflow-x: hidden;
            overflow-y: auto;
            justify-content: flex-start;
          }}
          .formatted-text-content {{
            width: 100%;
            line-height: 1.2;
            overflow-wrap: anywhere;
            word-break: break-word;
            white-space: normal;
          }}
          .formatted-text-align-left .formatted-text-content {{
            text-align: left;
          }}
          .formatted-text-align-center .formatted-text-content {{
            text-align: center;
          }}
          .formatted-text-zone.overflow-risk {{
            border-color: #f59e0b;
            box-shadow: inset 0 0 0 1px #f59e0b;
          }}
          .formatted-text-zone.overlap-risk {{
            border-color: #dc2626;
          }}
          .tableau-ae-spacer,
          .tableau-ae-spacer-inline {{
            flex-shrink: 0;
            overflow: hidden;
          }}
          .bitmap-zone {{
            position: absolute;
            box-sizing: border-box;
            overflow: hidden;
            cursor: help;
            display: flex;
            align-items: center;
            justify-content: center;
          }}
          .bitmap-zone img {{
            width: 100%;
            height: 100%;
            display: block;
          }}
          .bitmap-link {{
            display: block;
            width: 100%;
            height: 100%;
          }}
          .bitmap-fallback {{
            width: 100%;
            height: 100%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 10px;
            color: #4b5563;
            text-align: center;
            padding: 2px;
            word-break: break-word;
          }}
          .generic-zone {{
            position: absolute;
            box-sizing: border-box;
            border: 1px dashed #9ca3af;
            cursor: help;
          }}
          .button-zone {{
            position: absolute;
            box-sizing: border-box;
            overflow: hidden;
            cursor: default;
            text-decoration: none;
            color: inherit;
          }}
          .button-zone.button-navigable {{
            cursor: pointer;
          }}
          .button-zone.button-text {{
            display: flex;
            align-items: center;
            justify-content: center;
            text-align: center;
            padding: 2px 6px;
          }}
          .button-caption {{
            line-height: 1.2;
            overflow-wrap: anywhere;
            word-break: break-word;
          }}
          .button-zone.button-image {{
            display: flex;
            align-items: center;
            justify-content: center;
          }}
          .button-zone.button-image img {{
            width: 100%;
            height: 100%;
            display: block;
          }}
          .paramctrl-zone {{
            position: absolute;
            box-sizing: border-box;
            border: 1px solid #7c3aed;
            background: rgba(124, 58, 237, 0.06);
            padding: 1px 2px;
            overflow: visible;
            cursor: default;
          }}
          .paramctrl-body {{
            display: flex;
            width: 100%;
            height: 100%;
            min-width: 0;
            min-height: 0;
            gap: 3px;
          }}
          .paramctrl-body-control-only {{
            align-items: stretch;
            justify-content: stretch;
          }}
          .paramctrl-label-left .paramctrl-body {{
            flex-direction: row;
            align-items: center;
          }}
          .paramctrl-label-top .paramctrl-body {{
            flex-direction: column;
            justify-content: center;
          }}
          .paramctrl-label {{
            flex: 0 1 auto;
            font-size: 9px;
            font-weight: 600;
            color: #4c1d95;
            line-height: 1.1;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            pointer-events: none;
          }}
          .paramctrl-label-left .paramctrl-label {{
            max-width: 42%;
          }}
          .paramctrl-label-top .paramctrl-label {{
            width: 100%;
            flex: 0 0 auto;
          }}
          .paramctrl-label-align-left {{
            text-align: left;
          }}
          .paramctrl-label-align-center {{
            text-align: center;
          }}
          .paramctrl-label-align-right {{
            text-align: right;
          }}
          .paramctrl-control {{
            flex: 1 1 auto;
            min-width: 0;
            min-height: 0;
            display: flex;
            flex-direction: column;
            justify-content: center;
          }}
          .paramctrl-select {{
            width: 100%;
            max-width: 100%;
            pointer-events: auto;
            cursor: pointer;
            flex: 1 1 auto;
            min-height: 0;
            height: 100%;
            background: #ffffff;
            color: #1f2937;
            border: 1px solid #c4b5fd;
            border-radius: 2px;
            font-size: 10px;
            padding: 0 2px;
          }}
          .paramctrl-compact {{
            flex: 1 1 auto;
            min-height: 0;
            font-size: 10px;
            color: #4c1d95;
            white-space: nowrap;
            overflow: hidden;
            text-overflow: ellipsis;
            display: flex;
            align-items: center;
          }}
          .paramctrl-slider-readout {{
            flex: 0 0 auto;
            font-size: 9px;
            font-weight: 700;
            color: #1f2937;
            text-align: center;
            line-height: 1;
            pointer-events: none;
          }}
          .paramctrl-slider {{
            width: 100%;
            pointer-events: auto;
            cursor: pointer;
            flex: 1 1 auto;
            min-height: 0;
            height: 100%;
            margin: 0;
            accent-color: #7c3aed;
          }}
          .paramctrl-slider-bounds {{
            flex: 0 0 auto;
            display: flex;
            justify-content: space-between;
            font-size: 8px;
            color: #6b7280;
            line-height: 1;
            pointer-events: none;
          }}
          .viewpoint-zone:hover,
          .formatted-text-zone:hover,
          .bitmap-zone:hover,
          .button-zone:hover,
          .paramctrl-zone:hover,
          .filter-zone:hover,
          .generic-zone:hover {{
            outline: 2px solid #111827;
          }}
          .filter-zone {{
            position: absolute;
            box-sizing: border-box;
            border: 1px solid #0f766e;
            background: rgba(15, 118, 110, 0.06);
            padding: 1px 2px;
            overflow: visible;
            cursor: default;
          }}
          .filter-body {{
            display: flex;
            flex-direction: column;
            width: 100%;
            height: 100%;
            min-width: 0;
            min-height: 0;
            gap: 2px;
          }}
          .filter-label {{
            font-size: 10px;
            line-height: 1.1;
            color: #115e59;
            font-weight: 600;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
          }}
          .filter-control {{
            display: flex;
            flex: 1 1 auto;
            min-width: 0;
            min-height: 0;
            gap: 4px;
            align-items: stretch;
            position: relative;
          }}
          .filter-select {{
            flex: 1 1 auto;
            width: 100%;
            min-width: 0;
            font-size: 10px;
            border: 1px solid #94a3b8;
            border-radius: 2px;
            background: #ffffff;
            color: #111827;
          }}
          .filter-dropdown-trigger {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            width: 100%;
            height: 100%;
            min-height: 18px;
            padding: 1px 4px;
            font-size: 10px;
            border: 1px solid #94a3b8;
            border-radius: 2px;
            background: #ffffff;
            color: #111827;
            cursor: pointer;
            text-align: left;
            box-sizing: border-box;
          }}
          .filter-trigger-text {{
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            flex: 1 1 auto;
          }}
          .filter-trigger-caret {{
            flex: 0 0 auto;
            margin-left: 4px;
            color: #64748b;
            font-size: 9px;
          }}
          .filter-popover-panel {{
            position: absolute;
            left: 0;
            top: calc(100% + 2px);
            min-width: 100%;
            width: max(100%, 160px);
            max-width: 280px;
            display: flex;
            flex-direction: column;
            border: 1px solid #94a3b8;
            border-radius: 4px;
            background: #ffffff;
            box-shadow: 0 8px 24px rgba(15, 23, 42, 0.15);
            padding: 6px;
            gap: 6px;
            box-sizing: border-box;
          }}
          .floating-menu-panel.is-floating {{
            position: fixed;
            z-index: 999999;
          }}
          .filter-menu-option,
          .paramctrl-menu-option {{
            display: block;
            width: 100%;
            text-align: left;
            border: none;
            background: transparent;
            font-size: 11px;
            line-height: 1.3;
            padding: 4px 6px;
            border-radius: 2px;
            cursor: pointer;
            color: #111827;
          }}
          .filter-menu-option:hover,
          .paramctrl-menu-option:hover {{
            background: #ecfdf5;
          }}
          .paramctrl-dropdown,
          .filter-dropdown,
          .filter-checkdropdown {{
            position: relative;
            flex: 1 1 auto;
            width: 100%;
            min-width: 0;
            min-height: 0;
            height: 100%;
          }}
          .paramctrl-dropdown-trigger {{
            display: flex;
            align-items: center;
            justify-content: space-between;
            width: 100%;
            height: 100%;
            min-height: 18px;
            padding: 1px 4px;
            font-size: 10px;
            border: 1px solid #c4b5fd;
            border-radius: 2px;
            background: #ffffff;
            color: #1f2937;
            cursor: pointer;
            text-align: left;
            box-sizing: border-box;
          }}
          .paramctrl-trigger-text {{
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            flex: 1 1 auto;
          }}
          .filter-popover-panel[hidden] {{
            display: none !important;
          }}
          .filter-popover-options {{
            overflow-y: auto;
            max-height: 160px;
            display: flex;
            flex-direction: column;
            gap: 4px;
          }}
          .filter-popover-option {{
            display: flex;
            align-items: center;
            gap: 6px;
            font-size: 11px;
            line-height: 1.2;
            cursor: pointer;
            color: #111827;
          }}
          .filter-popover-option input {{
            margin: 0;
            flex: 0 0 auto;
          }}
          .filter-popover-empty {{
            font-size: 11px;
            color: #6b7280;
            padding: 4px 2px;
          }}
          .filter-apply-btn {{
            flex: 0 0 auto;
            align-self: stretch;
            font-size: 10px;
            padding: 4px 6px;
            border: 1px solid #0f766e;
            border-radius: 2px;
            background: #ecfdf5;
            color: #115e59;
            cursor: pointer;
          }}
        </style>
      </head>
      <body>
        <div class="dashboard-shell">
          {''.join(layers_html)}
        </div>
      </body>
    </html>
    """


def _component_preview_row(component: dict[str, Any]) -> dict[str, Any]:
    attr = component.get("attr")
    return {
        "order": component.get("order"),
        "type": component.get("component_type"),
        "name": component.get("name"),
        "button_type": component.get("button_type"),
        "param": component.get("param"),
        "mode": component.get("mode"),
        "field_name": component.get("field_name"),
        "datasource_internal_name": component.get("datasource_internal_name"),
        "display_name": component.get("display_name"),
        "filter_value_count": len(component.get("filter_values") or []),
        "applied_value_count": len(component.get("applied_values") or []),
        "values_scope": component.get("values_scope"),
        "zone_name": component.get("zone_name"),
        "value_source_dataset": component.get("value_source_dataset"),
        "column_name": component.get("column_name"),
        "param_domain_type": component.get("param_domain_type"),
        "render_as": component.get("render_as"),
        "caption": component.get("caption"),
        "title_text": component.get("title_text"),
        "range_min": component.get("range_min"),
        "range_max": component.get("range_max"),
        "range_granularity": component.get("range_granularity"),
        "image_path": component.get("image_path"),
        "target_id": component.get("target_id"),
        "target_name": component.get("target_name"),
        "target_type": component.get("target_type"),
        "target_navigable": component.get("target_navigable", False),
        "tooltip": component.get("tooltip"),
        "actual_x": component.get("actual_x"),
        "actual_y": component.get("actual_y"),
        "actual_w": component.get("actual_w"),
        "actual_h": component.get("actual_h"),
        "border_color": component.get("border_color"),
        "border_style": component.get("border_style"),
        "border_width": component.get("border_width"),
        "background_color": component.get("background_color"),
        "bold": component.get("bold"),
        "fontname": component.get("fontname"),
        "attr": json.dumps(attr, ensure_ascii=False) if attr else None,
        "url": component.get("url"),
        "font": component.get("font"),
        "fontcolor": component.get("fontcolor"),
        "fontsize": component.get("fontsize"),
        "fontalignment": component.get("fontalignment"),
        "text_align": component.get("text_align"),
        "text": component.get("text"),
        "text_char_count": component.get("text_char_count"),
        "run_count": len(component.get("runs") or []),
        "overflow_risk": component.get("overflow_risk", False),
        "overlaps_with": ", ".join(component.get("overlaps_with") or []),
        "scroll_enabled": component.get("scroll_enabled", False),
    }


def run_streamlit_viewer(base_dir: Path | None = None) -> None:
    import streamlit as st

    ensure_user_workbooks_dir()
    app_dir = Path(base_dir) if base_dir else USER_WORKBOOKS_DIR

    st.set_page_config(
        page_title="Tableau Dashboard Layout Viewer",
        page_icon="📐",
        layout="wide",
    )

    st.title("Tableau Dashboard Layout Viewer")
    st.caption(
        "Renders calibrated dashboard layers in the same order as the source JSON. "
        "Dashboard filters load distinct values from Snowflake parquet extracts in the datasource catalog "
        "(all chunks per datasource are combined once and cached). "
        "Mapped buttons navigate to the target dashboard."
    )

    @st.cache_data
    def _load_calibrated_layouts_cached(
        path: str,
        calibrated_mtime: float,
        combined_mtime: float,
        xml_mtime: float,
    ) -> list[dict[str, Any]]:
        del calibrated_mtime, combined_mtime, xml_mtime
        layouts = load_calibrated_layouts_file(path)
        return rehydrate_calibrated_layouts(layouts, Path(path))

    @st.cache_resource
    def _load_filter_value_index(
        catalog_path: str,
        catalog_mtime: float,
        impl_version: int,
    ) -> FilterValueIndex:
        del catalog_mtime, impl_version
        return build_filter_value_index(load_datasource_catalog(catalog_path))

    discovered = discover_calibrated_files(app_dir)
    if not discovered:
        st.error(
            "No calibrated layout file found in `user_workbooks/`. "
            "Run `python parse_tableau_pipeline.py` first to upload a workbook and calibrate."
        )
        st.stop()

    active = load_active_workbook() or {}
    active_calibrated = Path(active["calibrated_path"]) if active.get("calibrated_path") else None
    default_path = discovered[0]
    if active_calibrated and active_calibrated.exists():
        for candidate in discovered:
            if candidate.resolve() == active_calibrated.resolve():
                default_path = candidate
                break

    default_index = 0
    for idx, candidate in enumerate(discovered):
        if candidate.resolve() == Path(default_path).resolve():
            default_index = idx
            break

    with st.sidebar:
        st.header("Source")
        if active.get("display_name"):
            st.caption(f"Active workbook: {active.get('display_name')}")
        calibrated_path = st.selectbox(
            "Calibrated layouts file",
            options=discovered,
            format_func=calibrated_layout_option_label,
            index=default_index,
        )

        calibrated_file = Path(calibrated_path)
        artifacts = resolve_workbook_artifact_paths(calibrated_file, active)
        combined_file = artifacts.get("combined_path") or discover_combined_dashboards_file(calibrated_file)
        xml_file = discover_workbook_xml_for_calibrated(calibrated_file)
        quick_filter_names, datasource_catalog, catalog_path, worksheets = load_dashboard_filter_context(
            calibrated_file,
            active_workbook=active,
        )
        worksheet_filter_index = build_worksheet_filter_index(worksheets)
        layouts = _load_calibrated_layouts_cached(
            str(calibrated_file),
            calibrated_file.stat().st_mtime,
            combined_file.stat().st_mtime if combined_file else 0.0,
            xml_file.stat().st_mtime if xml_file else 0.0,
        )
        dashboard_names = [item["dashboard_name"] for item in layouts]
        names_csv = artifacts.get("names_csv")
        if names_csv and names_csv.exists():
            name_catalog = load_workbook_name_catalog_csv(names_csv)
        elif active.get("names_csv") and Path(str(active["names_csv"])).exists():
            name_catalog = load_workbook_name_catalog_csv(Path(str(active["names_csv"])))
        else:
            name_catalog = _load_name_catalog_for_layouts(calibrated_file)

        if "pending_dashboard" in st.session_state:
            pending = st.session_state.pop("pending_dashboard")
            if pending in dashboard_names:
                st.session_state.selected_dashboard = pending

        if "selected_dashboard" not in st.session_state:
            st.session_state.selected_dashboard = dashboard_names[0]
        elif st.session_state.selected_dashboard not in dashboard_names:
            st.session_state.selected_dashboard = dashboard_names[0]

        selected_dashboard = st.selectbox("Dashboard", dashboard_names, key="selected_dashboard")

        max_width = st.slider("Max canvas width (px)", min_value=600, max_value=1600, value=1200, step=50)

        if catalog_path and catalog_path.exists() and datasource_catalog:
            parsed_count = (datasource_catalog.get("summary") or {}).get(
                "datasets_parsed_successfully", 0
            )
            st.caption(
                f"Filter values: Snowflake parquet via `{catalog_path.name}` "
                f"({parsed_count} dataset extract(s))."
            )
        elif catalog_path is None:
            st.warning(
                "No datasource catalog found for this calibration file. Filter dropdowns will be empty. "
                "Re-open View Dashboard from Enter Coordinates after upload so the active workbook catalog is saved."
            )

    filter_value_index = (
        _load_filter_value_index(
            str(catalog_path),
            catalog_path.stat().st_mtime,
            _FILTER_VALUE_INDEX_IMPL_VERSION,
        )
        if catalog_path and catalog_path.exists() and datasource_catalog
        else None
    )

    with st.spinner("Loading dashboard layers and filter values..."):
        applied_by_dashboard = st.session_state.setdefault("applied_dashboard_filters", {})
        pending_filter = st.session_state.pop("_canvas_filter_event", None)
        if pending_filter and pending_filter.get("dashboard") == selected_dashboard:
            pending_param = str(pending_filter.get("param") or "")
            if pending_param:
                applied_by_dashboard.setdefault(selected_dashboard, {})[pending_param] = (
                    pending_filter.get("values") or []
                )
        dashboard_applied = dict(applied_by_dashboard.get(selected_dashboard) or {})
        dashboard = enrich_dashboard_layout_metadata(
            next(item for item in layouts if item["dashboard_name"] == selected_dashboard),
            name_catalog,
            dashboard_names=dashboard_names,
            quick_filter_names=quick_filter_names,
            datasource_catalog=datasource_catalog,
            filter_value_index=filter_value_index,
            worksheet_filter_index=worksheet_filter_index,
            applied_filters=dashboard_applied,
            workbook_dir=Path(
                active.get("session_dir")
                or active.get("workbook_dir")
                or calibrated_file.parent
            ),
            workbook_stem=active.get("stem") or calibrated_file.name.replace("_calibrated_layouts.json", ""),
            combined_dashboards=json.loads(combined_file.read_text(encoding="utf-8"))
            if combined_file and combined_file.exists()
            else None,
        )
        applied_by_dashboard[selected_dashboard] = dict(dashboard.get("applied_filters") or dashboard_applied)
    size = dashboard["dashboard_size_pixels"]
    components = dashboard_components_in_source_order(dashboard)
    type_counts = Counter(item.get("component_type") or "unknown" for item in components)
    overflow_text = [
        item
        for item in components
        if item.get("component_type") == "formatted-text" and item.get("overflow_risk")
    ]
    overlap_text = [
        item
        for item in components
        if item.get("component_type") == "formatted-text" and item.get("overlaps_with")
    ]
    scroll_text = [
        item
        for item in components
        if item.get("component_type") == "formatted-text" and item.get("scroll_enabled")
    ]
    calibration = dashboard.get("calibration", {})

    metric_cols = st.columns(9)
    metric_cols[0].metric("Dashboard width", f"{size['w']} px")
    metric_cols[1].metric("Dashboard height", f"{size['h']} px")
    metric_cols[2].metric("Viewpoints", type_counts.get("viewpoint", 0))
    metric_cols[3].metric("Parameters", type_counts.get("paramctrl", 0))
    metric_cols[4].metric("Filters", type_counts.get("filter", 0))
    metric_cols[5].metric("Text blocks", type_counts.get("formatted-text", 0))
    metric_cols[6].metric("Bitmaps", type_counts.get("bitmap", 0))
    metric_cols[7].metric("Buttons", type_counts.get("button", 0))
    metric_cols[8].metric("Calibration sheet", calibration.get("reference_viewpoint", "—"))

    st.markdown(
        "Layers render in strict source JSON order for labels and control chrome. "
        "Open dropdown menus float above all layers without changing each filter's layout position."
    )

    if overflow_text:
        st.warning(
            f"{len(overflow_text)} text box(es) may clip content. "
            "These are marked with an orange border."
        )
    if overlap_text:
        st.warning(
            f"{len(overlap_text)} text box(es) overlap another text box in layout coordinates. "
            "These are marked with a red border."
        )
    if scroll_text:
        st.info(
            f"{len(scroll_text)} text box(es) have scroll enabled "
            f"(≥{FORMATTED_TEXT_SCROLL_MIN_CHARS} characters, clipping, and overlap)."
        )

    empty_filters = [
        item
        for item in components
        if item.get("component_type") == "filter" and not (item.get("filter_values") or [])
    ]
    if empty_filters:
        st.warning(
            f"{len(empty_filters)} filter(s) have no values loaded. "
            "Re-upload the workbook so dataset extraction and calibration use the same session folder, "
            "with Snowflake parquet extracts present in the datasource catalog."
        )

    accepted_viewpoints = [
        item
        for item in components
        if item.get("component_type") == "viewpoint" and item.get("accepted_sheet_html")
    ]
    if accepted_viewpoints:
        st.caption(
            f"{len(accepted_viewpoints)} accepted sheet view(s) embedded in this dashboard. "
            "Refresh this page after accepting new sheets in the studio."
        )

    dashboard_html = render_dashboard_html(dashboard, max_canvas_width=max_width)
    canvas_height = int(round(int(size["h"]) * min(max_width / int(size["w"]), 1.0))) + 20

    nav_event = render_dashboard_canvas(
        dashboard_html,
        height=canvas_height,
        key=f"dashboard-canvas::{selected_dashboard}",
    )
    filter_event = _filter_apply_event(nav_event)
    if filter_event:
        event_ts = filter_event.get("ts")
        last_ts = st.session_state.get("last_filter_apply_ts")
        if event_ts and event_ts != last_ts:
            applied_by_dashboard = st.session_state.setdefault("applied_dashboard_filters", {})
            dashboard_applied = applied_by_dashboard.setdefault(selected_dashboard, {})
            filter_param = str(filter_event.get("param") or "")
            filter_values = filter_event.get("values") or []
            if filter_param:
                dashboard_applied[filter_param] = filter_values
            st.session_state["_canvas_filter_event"] = {
                "dashboard": selected_dashboard,
                "param": filter_param,
                "values": filter_values,
                "ts": event_ts,
            }
            st.session_state["filter_processing"] = {
                "param": filter_event.get("param"),
                "field": filter_event.get("field"),
                "datasource": filter_event.get("datasource"),
                "values": filter_values,
                "dashboard": selected_dashboard,
            }
            st.session_state["last_filter_apply_ts"] = event_ts
            st.rerun()

    clicked_dashboard = _clicked_dashboard_name(nav_event, dashboard_names)
    if clicked_dashboard and clicked_dashboard != selected_dashboard:
        st.session_state.pending_dashboard = clicked_dashboard
        st.rerun()

    with st.expander("Ordered dashboard components"):
        st.dataframe(
            [_component_preview_row(component) for component in components],
            width="stretch",
            hide_index=True,
        )


def launch_streamlit_viewer(*, detached: bool = False) -> None:
    script = str(APP_DIR / "parse_tableau_pipeline.py")
    project_dir = str(PROJECT_ROOT)
    cmd = [sys.executable, "-m", "streamlit", "run", script]
    print("\nLaunching Streamlit layout viewer...")
    if not detached:
        subprocess.run(cmd, check=False, cwd=project_dir)
        return

    if sys.platform == "darwin":
        quoted = " ".join(shlex.quote(part) for part in cmd)
        shell_cmd = f"cd {shlex.quote(project_dir)} && {quoted}"
        subprocess.Popen(
            ["osascript", "-e", f'tell application "Terminal" to do script {json.dumps(shell_cmd)}'],
            start_new_session=True,
        )
        return

    subprocess.Popen(
        cmd,
        cwd=project_dir,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def run_main_pipeline() -> None:
    ensure_user_workbooks_dir()
    try:
        from calibration_app import run_calibration_ui
    except ModuleNotFoundError as exc:
        missing = str(exc)
        if "flask" in missing.lower():
            raise SystemExit(
                "Flask is required for the calibration studio.\n"
                "Install it with the same Python you use for Streamlit:\n"
                "  python -m pip install flask"
            ) from exc
        raise

    run_calibration_ui()


if __name__ == "__main__":
    if _running_in_streamlit():
        run_streamlit_viewer()
    else:
        run_main_pipeline()

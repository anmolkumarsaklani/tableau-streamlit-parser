"""Parse Tableau worksheet XML blocks into standardized JSON and tag presence CSV."""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, Iterable
from xml.etree import ElementTree as ET

from json_utils import dumps_json_safe, sanitize_for_json
from status_log import log_status


def strip_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def element_to_dict(element: ET.Element) -> dict[str, Any]:
    children = [element_to_dict(child) for child in list(element)]
    text = (element.text or "").strip()
    return {
        "tag": strip_tag(element.tag),
        "attributes": dict(element.attrib),
        "text": text or None,
        "children": children,
    }


def _iter_worksheet_elements(root: ET.Element) -> list[ET.Element]:
    worksheets: list[ET.Element] = []
    for element in root.iter():
        if strip_tag(element.tag) == "worksheet":
            worksheets.append(element)
    return worksheets


def parse_worksheets(xml_path: str | Path) -> list[dict[str, Any]]:
    xml_path = Path(xml_path)
    tree = ET.parse(xml_path)
    root = tree.getroot()

    worksheets_data: list[dict[str, Any]] = []
    for worksheet in _iter_worksheet_elements(root):
        worksheets_data.append(
            {
                "worksheet_name": worksheet.attrib.get("name"),
                "worksheet_attributes": dict(worksheet.attrib),
                "hierarchy": element_to_dict(worksheet),
            }
        )
    return worksheets_data


def collect_tags_from_node(node: dict[str, Any]) -> set[str]:
    tags = {strip_tag(str(node.get("tag") or ""))}
    tags.discard("")
    for child in node.get("children") or []:
        tags |= collect_tags_from_node(child)
    return tags


def collect_tags_from_worksheet(worksheet: dict[str, Any]) -> set[str]:
    hierarchy = worksheet.get("hierarchy") or {}
    return collect_tags_from_node(hierarchy)


def build_worksheet_tag_matrix(
    worksheets: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, str]]]:
    all_tags = sorted(
        {
            tag
            for worksheet in worksheets
            for tag in collect_tags_from_worksheet(worksheet)
        }
    )
    rows: list[dict[str, str]] = []
    for worksheet in worksheets:
        worksheet_tags = collect_tags_from_worksheet(worksheet)
        row: dict[str, str] = {
            "worksheet_name": str(worksheet.get("worksheet_name") or "Unnamed Worksheet")
        }
        for tag in all_tags:
            row[tag] = "Y" if tag in worksheet_tags else "N"
        rows.append(row)
    return all_tags, rows


def save_worksheet_tag_csv(
    rows: list[dict[str, str]],
    tags: list[str],
    output_path: str | Path,
) -> Path:
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["worksheet_name", *tags]
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return output_path


def build_worksheet_summary(
    worksheets: list[dict[str, Any]],
    tags: list[str],
    matrix: list[dict[str, str]],
) -> dict[str, Any]:
    worksheet_rows = []
    for worksheet in worksheets:
        name = str(worksheet.get("worksheet_name") or "Unnamed Worksheet")
        tag_set = collect_tags_from_worksheet(worksheet)
        worksheet_rows.append(
            {
                "worksheet_name": name,
                "tag_count": len(tag_set),
                "attribute_count": len(worksheet.get("worksheet_attributes") or {}),
            }
        )

    preview_tags = tags[:24]
    preview_matrix = []
    for row in matrix[:8]:
        preview_row = {"worksheet_name": row["worksheet_name"]}
        for tag in preview_tags:
            preview_row[tag] = row.get(tag, "N")
        preview_matrix.append(preview_row)

    return sanitize_for_json(
        {
            "summary": {
                "worksheet_count": len(worksheets),
                "tag_count": len(tags),
            },
            "worksheets": worksheet_rows,
            "tags_preview": preview_tags,
            "matrix_preview": preview_matrix,
        }
    )


def run_worksheet_parse(
    xml_path: str | Path,
    output_dir: str | Path,
    *,
    stem: str | None = None,
) -> dict[str, Any]:
    xml_path = Path(xml_path).expanduser().resolve()
    output_dir = Path(output_dir).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = stem or xml_path.stem

    log_status("Parsing worksheet XML into standardized JSON...")
    worksheets = parse_worksheets(xml_path)
    log_status("Building worksheet tag presence matrix...")
    tags, matrix = build_worksheet_tag_matrix(worksheets)

    parsed_json_path = output_dir / f"{stem}_worksheets_parsed.json"
    tags_csv_path = output_dir / f"{stem}_worksheet_tags.csv"

    log_status("Writing parsed worksheet JSON...")
    parsed_json_path.write_text(
        dumps_json_safe(worksheets, indent=2),
        encoding="utf-8",
    )
    log_status("Writing worksheet tag presence CSV...")
    save_worksheet_tag_csv(matrix, tags, tags_csv_path)

    summary = build_worksheet_summary(worksheets, tags, matrix)
    summary["parsed_json_path"] = str(parsed_json_path)
    summary["tags_csv_path"] = str(tags_csv_path)

    return {
        "worksheets_parsed": worksheets,
        "worksheet_tag_matrix": matrix,
        "worksheet_tags": tags,
        "parsed_json_path": str(parsed_json_path),
        "tags_csv_path": str(tags_csv_path),
        "summary": summary,
    }


def load_worksheet_summary(parsed_json_path: str | Path, tags_csv_path: str | Path) -> dict[str, Any]:
    worksheets = json.loads(Path(parsed_json_path).read_text(encoding="utf-8"))
    tags_csv = Path(tags_csv_path)
    matrix: list[dict[str, str]] = []
    tags: list[str] = []
    if tags_csv.exists():
        with tags_csv.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            tags = [name for name in (reader.fieldnames or []) if name != "worksheet_name"]
            matrix = list(reader)
    summary = build_worksheet_summary(worksheets, tags, matrix)
    summary["parsed_json_path"] = str(parsed_json_path)
    summary["tags_csv_path"] = str(tags_csv_path)
    return summary


_FIELD_REF_RE = re.compile(r"^\[(?P<datasource>[^\]]+)\]\.\[(?P<field>[^\]]+)\]$")
_NONE_FIELD_RE = re.compile(r"^none:(?P<name>[^:]+):")


def _strip_tableau_literal(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return text[1:-1]
    return text


def parse_worksheet_filter_column(column: str | None) -> dict[str, str] | None:
    """Parse worksheet ``filter/@column`` into datasource and field parts."""
    if not column:
        return None
    match = _FIELD_REF_RE.match(str(column).strip())
    if not match:
        return None
    field_token = match.group("field")
    none_match = _NONE_FIELD_RE.match(field_token)
    field_name = none_match.group("name") if none_match else field_token.strip("[]")
    param = str(column).strip()
    return {
        "param": param,
        "datasource_internal_name": match.group("datasource"),
        "field_token": field_token,
        "field_name": field_name,
    }


def extract_worksheet_filter_definitions(
    worksheets: list[dict[str, Any]] | None,
) -> dict[str, list[dict[str, Any]]]:
    """
    Extract ``<filter>`` definitions from parsed worksheet JSON keyed by worksheet name.

    Each definition includes ``is_context`` (sheet-level context filter) and
    ``default_member`` (Tableau launch default from ``groupfilter/@member``).
    """
    by_worksheet: dict[str, list[dict[str, Any]]] = {}
    for worksheet in worksheets or []:
        worksheet_name = str(worksheet.get("worksheet_name") or "").strip()
        if not worksheet_name:
            continue
        definitions: list[dict[str, Any]] = []
        for node in _iter_worksheet_nodes(worksheet.get("hierarchy") or {}):
            if node.get("tag") != "filter":
                continue
            attrs = node.get("attributes") or {}
            parsed = parse_worksheet_filter_column(attrs.get("column"))
            if not parsed:
                continue
            default_member: str | None = None
            group_function: str | None = None
            for child in node.get("children") or []:
                if child.get("tag") != "groupfilter":
                    continue
                group_attrs = child.get("attributes") or {}
                group_function = str(group_attrs.get("function") or "") or None
                if group_attrs.get("member") is not None:
                    default_member = _strip_tableau_literal(group_attrs.get("member"))
                break
            definitions.append(
                {
                    **parsed,
                    "is_context": str(attrs.get("context") or "").lower() == "true",
                    "default_member": default_member,
                    "group_function": group_function,
                    "filter_class": attrs.get("class"),
                    "filter_group": attrs.get("filter-group"),
                }
            )
        if definitions:
            by_worksheet[worksheet_name] = definitions
    return by_worksheet


def build_worksheet_filter_index(
    worksheets: list[dict[str, Any]] | None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Map ``worksheet_name -> {param: filter_definition}`` for dashboard filter zones."""
    index: dict[str, dict[str, dict[str, Any]]] = {}
    for worksheet_name, definitions in extract_worksheet_filter_definitions(worksheets).items():
        index[worksheet_name] = {item["param"]: item for item in definitions}
    return index


def build_filter_group_index(
    worksheets: list[dict[str, Any]] | None,
) -> dict[str, set[str]]:
    """
    Map ``\"{param}::{filter_group}\"`` -> worksheet names that share the wiring.

    Tableau dashboard filters propagate to every worksheet whose ``<filter>`` tag
    shares the same ``filter-group`` and ``column``/param as the source worksheet.
    """
    index: dict[str, set[str]] = {}
    for worksheet_name, definitions in extract_worksheet_filter_definitions(worksheets).items():
        for item in definitions:
            param = str(item.get("param") or "").strip()
            filter_group = str(item.get("filter_group") or "").strip()
            if not param or not filter_group:
                continue
            key = f"{param}::{filter_group}"
            index.setdefault(key, set()).add(worksheet_name)
    return index


def filter_group_propagation_key(param: str, filter_group: str) -> str:
    return f"{param}::{filter_group}"


def _iter_worksheet_nodes(node: dict[str, Any]) -> Iterable[dict[str, Any]]:
    yield node
    for child in node.get("children") or []:
        if isinstance(child, dict):
            yield from _iter_worksheet_nodes(child)


def build_quick_filter_display_names(worksheets: list[dict[str, Any]] | None) -> dict[str, str]:
    """
    Map Tableau field references like
    ``[sqlproxy.id].[none:DEPARTMENT:nk]`` to quick-filter display titles from
    worksheet ``style-rule`` nodes where ``element='quick-filter'``.
    """
    mapping: dict[str, str] = {}
    for worksheet in worksheets or []:
        hierarchy = worksheet.get("hierarchy") or {}
        for node in _iter_worksheet_nodes(hierarchy):
            if node.get("tag") != "style-rule":
                continue
            attrs = node.get("attributes") or {}
            if attrs.get("element") != "quick-filter":
                continue
            for child in node.get("children") or []:
                if child.get("tag") != "format":
                    continue
                fmt_attrs = child.get("attributes") or {}
                field_ref = fmt_attrs.get("field")
                if not field_ref:
                    continue
                title = str(fmt_attrs.get("value") or "").strip()
                if not title:
                    for sub in _iter_worksheet_nodes(child):
                        if sub.get("tag") == "run":
                            run_text = str(sub.get("text") or "").strip()
                            if run_text:
                                title = run_text
                                break
                if title:
                    mapping[str(field_ref)] = title
    return mapping

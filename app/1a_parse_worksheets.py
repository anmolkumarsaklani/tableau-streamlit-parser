"""Parse Tableau worksheet XML blocks into standardized JSON and tag presence CSV."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any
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

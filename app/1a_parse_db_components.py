import json
import xml.etree.ElementTree as ET
from pathlib import Path

from paths import parsed_output_path, resolve_source_workbook

def strip_ns(tag: str) -> str:
    """Remove XML namespace if present."""
    return tag.split("}", 1)[-1] if "}" in tag else tag

def clean_text(text: str):
    """Preserve XML text exactly; only drop empty nodes."""
    if text is None:
        return None
    return text if text != "" else None


def preserve_run_text(text):
    """Alias for clean_text — run text keeps leading/trailing whitespace."""
    return clean_text(text)


def elem_to_hierarchy(elem):
    """
    Convert an XML element into a chained hierarchical dict.
    Retains:
      - tag
      - attributes
      - text
      - nested children
    """
    tag = strip_ns(elem.tag)
    text = clean_text(elem.text)
    node = {
        "tag": tag,
        "attributes": dict(elem.attrib) if elem.attrib else {},
        "text": text,
        "children": [elem_to_hierarchy(child) for child in list(elem)]
    }
    return node

def parse_tableau_dashboards(xml_path):
    """
    Parse Tableau XML and extract every dashboard as a hierarchical structure.
    Handles XML fragments by wrapping them in a synthetic root if needed.
    """
    xml_text = Path(xml_path).read_text(encoding="utf-8")

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        # Some Tableau exports/fragments are not a full XML document
        root = ET.fromstring(f"<root>{xml_text}</root>")

    dashboards = []

    for elem in root.iter():
        if strip_ns(elem.tag) == "dashboard":
            dashboard_node = elem_to_hierarchy(elem)
            dashboards.append({
                "dashboard_name": elem.attrib.get("name"),
                "dashboard_attributes": dict(elem.attrib),
                "hierarchy": dashboard_node
            })

    return dashboards

def print_hierarchy(node, indent=0):
    """
    Pretty-print the hierarchy in chained tree form.
    """
    prefix = "  " * indent
    line = f"{prefix}- {node['tag']}"

    if node["attributes"]:
        attrs = ", ".join(f'{k}="{v}"' for k, v in node["attributes"].items())
        line += f" [{attrs}]"

    if node["text"]:
        line += f" -> {node['text']}"

    print(line)

    for child in node["children"]:
        print_hierarchy(child, indent + 1)

if __name__ == "__main__":
    xml_file = resolve_source_workbook("Travel & Entertainment Expense Dashboard.twb")

    dashboards = parse_tableau_dashboards(xml_file)

    print(f"Found {len(dashboards)} dashboard(s)\n")

    for i, d in enumerate(dashboards, 1):
        print("=" * 100)
        print(f"Dashboard {i}: {d['dashboard_name']}")
        print("=" * 100)
        print_hierarchy(d["hierarchy"])
        print()

    output_path = parsed_output_path("dashboards_hierarchy.json")
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(dashboards, f, indent=2, ensure_ascii=False)

    print(f"Saved hierarchical output to {output_path}")
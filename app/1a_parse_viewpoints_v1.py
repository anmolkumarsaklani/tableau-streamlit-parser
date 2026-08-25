import xml.etree.ElementTree as ET
from pathlib import Path
from pprint import pprint

from paths import parsed_output_path, resolve_source_workbook


def strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def clean_text(text: str):
    """Preserve XML text exactly; only drop empty nodes."""
    if text is None:
        return None
    return text if text != "" else None


def parse_xml_root(xml_path):
    xml_text = Path(xml_path).read_text(encoding="utf-8")
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError:
        return ET.fromstring(f"<root>{xml_text}</root>")


def compact_elem(elem):
    """
    Compact nested representation:
    {
        '_attrs': {...},
        '_text': '...',
        'child_tag': [... or dict ...]
    }
    """
    node = {}

    if elem.attrib:
        node["_attrs"] = dict(elem.attrib)

    text = clean_text(elem.text)
    if text:
        node["_text"] = text

    children = list(elem)
    if not children:
        return node

    grouped = {}
    for child in children:
        tag = strip_ns(child.tag)
        grouped.setdefault(tag, []).append(compact_elem(child))

    # if only one child of a tag, store as dict; else as list
    for tag, items in grouped.items():
        node[tag] = items[0] if len(items) == 1 else items

    return node


def extract_dashboard_windows(xml_path):
    """
    Extract only <window class='dashboard'> blocks under <windows>.
    Output is compact and nested for easier reading/parsing.
    """
    root = parse_xml_root(xml_path)
    result = []

    for windows_elem in root.iter():
        if strip_ns(windows_elem.tag) != "windows":
            continue

        windows_block = {
            "windows_attrs": dict(windows_elem.attrib),
            "dashboard_windows": []
        }

        for window_elem in list(windows_elem):
            if strip_ns(window_elem.tag) != "window":
                continue

            if window_elem.attrib.get("class") != "dashboard":
                continue

            window_data = {
                "name": window_elem.attrib.get("name"),
                "attrs": dict(window_elem.attrib)
            }

            for child in list(window_elem):
                child_tag = strip_ns(child.tag)

                if child_tag == "viewpoints":
                    view_map = {}
                    for vp in list(child):
                        if strip_ns(vp.tag) != "viewpoint":
                            continue
                        vp_name = vp.attrib.get("name", "__unnamed__")
                        view_map[vp_name] = compact_elem(vp)

                    window_data["viewpoints"] = view_map

                elif child_tag == "active":
                    window_data["active"] = dict(child.attrib)

                elif child_tag == "simple-id":
                    window_data["simple_id"] = dict(child.attrib)

                else:
                    # Keep any other tags compactly if needed
                    window_data.setdefault("other", {})[child_tag] = compact_elem(child)

            windows_block["dashboard_windows"].append(window_data)

        if windows_block["dashboard_windows"]:
            result.append(windows_block)

    return result


if __name__ == "__main__":
    xml_file = resolve_source_workbook("Travel & Entertainment Expense Dashboard.twb")

    data = extract_dashboard_windows(xml_file)

    # Pretty print to console
    pprint(data, width=140, sort_dicts=False)

    out_file = parsed_output_path("dashboard_windows_compact.pydata")
    with out_file.open("w", encoding="utf-8") as f:
        f.write("dashboard_windows = ")
        f.write(repr(data))

    print(f"\nSaved compact dashboard-only output to {out_file}")
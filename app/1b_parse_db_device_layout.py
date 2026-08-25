import json
import copy
from pathlib import Path

from paths import parsed_output_path


DEVICE_TERMS = {
    "phone", "tablet", "mobile", "android", "iphone", "ipad",
    "handset", "portrait phone", "landscape phone"
}

STANDARD_TERMS = {
    "standard", "default", "desktop", "main", "primary",
    "base", "regular", "original"
}


def normalize_text(value):
    if value is None:
        return ""
    return str(value).lower()


def collect_strings(node):
    """
    Collect likely identifying strings from a node:
    - tag
    - name
    - caption
    - label
    - role
    - type
    - class
    - device
    - attributes[*] if scalar
    """
    strings = []

    if not isinstance(node, dict):
        return strings

    for key in ["tag", "name", "caption", "label", "role", "type", "class", "device"]:
        val = node.get(key)
        if isinstance(val, (str, int, float, bool)):
            strings.append(normalize_text(val))

    attrs = node.get("attributes")
    if isinstance(attrs, dict):
        for key, val in attrs.items():
            if isinstance(val, (str, int, float, bool)):
                strings.append(normalize_text(val))

    return strings


def classify_node(node):
    """
    Classify a node as:
    - 'device'   : explicit phone/tablet/mobile branch
    - 'standard' : explicit default/desktop/main branch
    - 'unknown'  : neither
    """
    text = " | ".join(collect_strings(node))

    if any(term in text for term in DEVICE_TERMS):
        return "device"

    if any(term in text for term in STANDARD_TERMS):
        return "standard"

    return "unknown"


def is_device_container(node):
    """
    Detect containers that are specifically meant to hold device layouts.
    Example: tag/name/attribute contains 'devicelayouts' or similar.
    """
    text = " | ".join(collect_strings(node))
    return "devicelayout" in text or "device layout" in text or "devicelayouts" in text


def filter_children(children, parent=None):
    """
    Retain only standard/default side when device-specific branches are present.
    Rules:
    1. If explicit standard child exists alongside device children -> keep standard + unknown, drop device
    2. If device and unknown coexist -> keep unknown, drop device
    3. If all children are device-specific under a device-layout container -> drop all
    4. Otherwise keep children unchanged
    """
    if not isinstance(children, list) or not children:
        return children

    classified = [(child, classify_node(child)) for child in children]

    standard_children = [child for child, kind in classified if kind == "standard"]
    device_children = [child for child, kind in classified if kind == "device"]
    unknown_children = [child for child, kind in classified if kind == "unknown"]

    # Explicit standard/default/desktop branch present
    if standard_children and device_children:
        return standard_children + unknown_children

    # Common case: one default branch is unlabeled, others are Phone/Tablet
    if device_children and unknown_children:
        return unknown_children

    # Container holds only device layouts -> empty it
    if device_children and not standard_children and not unknown_children:
        if parent is not None and is_device_container(parent):
            return []

    return children


def prune_standard_layout(node, parent=None):
    """
    Recursively prune device-specific layout branches while preserving structure.
    """
    if isinstance(node, dict):
        new_node = {}
        for key, value in node.items():
            if key == "children" and isinstance(value, list):
                kept_children = filter_children(value, parent=node)
                new_node[key] = [prune_standard_layout(child, parent=node) for child in kept_children]
            else:
                new_node[key] = prune_standard_layout(value, parent=node)
        return new_node

    if isinstance(node, list):
        return [prune_standard_layout(item, parent=parent) for item in node]

    return node


def main(
    input_file=None,
    output_file=None,
):
    input_path = Path(input_file) if input_file else parsed_output_path("dashboards_hierarchy.json")
    output_path = Path(output_file) if output_file else parsed_output_path("dashboards_hierarchy_device_layout.json")

    with input_path.open("r", encoding="utf-8") as f:
        data = json.load(f)

    filtered = prune_standard_layout(copy.deepcopy(data))

    with output_path.open("w", encoding="utf-8") as f:
        json.dump(filtered, f, indent=2, ensure_ascii=False)

    print(f"Wrote filtered JSON to: {output_path}")


if __name__ == "__main__":
    main()
import json
import re
from pathlib import Path

from paths import parsed_output_path, resolve_source_workbook


xml_file_path = "Travel & Entertainment Expense Dashboard.twb"


def extract_worksheets_content(xml_file_path, output_file=None):
    """
    Extract raw ``<worksheets>...</worksheets>`` inner content from a Tableau XML file.

    Returns a list of matched inner strings (one per ``<worksheets>`` block).
    When ``output_file`` is provided, the same list is also written as JSON.
    """
    xml_path = Path(xml_file_path)
    content = xml_path.read_text(encoding="utf-8")
    matches = re.findall(r"<worksheets>(.*?)</worksheets>", content, re.DOTALL)

    if output_file is not None:
        output_path = Path(output_file)
        with output_path.open("w", encoding="utf-8") as f:
            json.dump(matches, f, ensure_ascii=False, indent=2)
        print(f"Saved worksheets content to: {output_path}")

    return matches


if __name__ == "__main__":
    source = resolve_source_workbook(xml_file_path)
    base_name = source.stem
    extract_worksheets_content(
        source,
        output_file=parsed_output_path(f"{base_name}_worksheets.json"),
    )

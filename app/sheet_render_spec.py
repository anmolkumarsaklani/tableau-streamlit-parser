"""
Build fixed-format sheet render specifications and LLM prompts from parsed workbook artifacts.

Each worksheet/viewpoint gets a structured spec describing zoom rules, datasources, filters,
slices, shelves, marks/panes, calculated fields, and dashboard filter/parameter bindings.
"""

from __future__ import annotations

import json
import html as html_module
import os
import re
import textwrap
from pathlib import Path
from typing import Any, Iterable

from json_utils import dumps_json_safe, sanitize_for_json
from paths import APP_DIR

STUDIO_RENDER_FUNCTION_CONTRACT = textwrap.dedent(
    """
    ## Mandatory Streamlit integration contract (always required)
    - Define exactly one entrypoint: `def render_sheet(container, data, filters, parameters, st, sheet_spec):`
    - The main Streamlit dashboard app imports this module and calls `render_sheet(...)` inside each calibrated viewpoint slot.
    - Do NOT use `st.set_page_config`, sidebar navigation, or standalone `if __name__ == "__main__"` blocks.
    - `container` is the embedded viewpoint slot; render charts with `(container or st).plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})`.
    - Viewpoint slots are small fixed rectangles — charts must fill the slot with minimal whitespace:
      `fig.update_layout(margin=dict(l=0, r=0, t=0, b=0), autosize=True)` and keep legends compact inside the plot area.
    - **Viewport contract (strict):** read calibrated pixel size from `sheet_spec["viewport"]` (`width_px`, `height_px`).
      All output must fit inside that box — never use `100vh`, `100vw`, or fixed sizes larger than the viewport.
      Use `fit_figure_to_viewport(fig, sheet_spec)` before `plotly_chart`; for HTML/text use `width:100%; height:100%` only.
    - **Zoom modes:** `entire-view` → lock to viewport width and height (no scroll; content scales to fit).
      `fit-width` → width matches the viewpoint slot; height follows content; vertical scroll appears when content exceeds slot height.
    - `data` is the primary pandas DataFrame (sheet/context filters already applied).
    - `filters` uses parquet field-name keys with str or list[str] values.
    - Skip filtering for the no-op sentinel `__ALL_VALUES__` (UI label `(All values)`).
    - When a filter list includes Tableau wildcard member `All`, selecting All/(All values) filters to rows where that column equals `All` (rollup bucket), not “every distinct value”.
    - Prefer `apply_field_filters(df, filters)` when available in the preview namespace.
    - `parameters` holds dashboard parameter values keyed by Tableau param/column names.
    - `sheet_spec` is the enriched sheet metadata dict from the parser.
    - Return None; produce chart output via container/st side effects only.
    - Build from the provided starting dataset columns and sheet specification — do not invent fields.
    """
).strip()

_FIELD_REF_RE = re.compile(r"\[(?P<datasource>[^\]]+)\]\.\[(?P<field>[^\]]+)\]")
_FIELD_TOKEN_RE = re.compile(r"^(?P<prefix>[A-Za-z]+):(?P<source>[^:]+):(?P<suffix>[A-Za-z]{1,3})$")
_TABLEAU_AGGREGATION_PREFIX = {
    "none": "none",
    "sum": "sum",
    "avg": "average",
    "yr": "year_date_truncation",
    "md": "month_day_date_truncation",
    "min": "minimum",
    "max": "maximum",
    "cnt": "count",
    "ctd": "count_distinct",
}
_TABLEAU_METADATA_SUFFIX = {
    "nk": "nominal_dimension",
    "ok": "ordinal_discrete",
    "qk": "quantitative_measure",
}
_ACTION_CAPTION_RE = re.compile(r"^Action\s*\((?P<target>.+)\)\s*$", re.IGNORECASE)
_SHELF_FIELD_RE = re.compile(r"\[[^\]]+\]\.\[[^\]]+\]")
_COMPACT_TAGS = (
    "aggregation",
    "breakdown",
    "calculation",
    "cols",
    "column",
    "column-instance",
    "datasource",
    "datasource-dependencies",
    "datasources",
    "encodings",
    "filter",
    "format",
    "groupfilter",
    "mark",
    "min",
    "pane",
    "panes",
    "rows",
    "slices",
    "style",
    "style-rule",
    "table",
    "view",
    "worksheet",
    "formatted-text",
    "run",
    "customized-tooltip",
    "text",
    "customized-label",
    "layout-options",
    "title",
    "color",
    "mark-sizing",
    "encoding",
    "tooltip",
    "tooltip-style",
    "computed-sort",
)


def _iter_nodes(node: dict[str, Any]) -> Iterable[dict[str, Any]]:
    yield node
    for child in node.get("children") or []:
        if isinstance(child, dict):
            yield from _iter_nodes(child)


def _strip_tableau_literal(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return text[1:-1]
    return text


def parse_tableau_field_token(field_token: str | None) -> dict[str, Any]:
    """
    Parse Tableau internal tokens like ``none:DATA_TYP:nk``.

    Pattern: ``aggregation_or_datepart:source_field_name:metadata_role``
    """
    token = str(field_token or "").strip().strip("[]")
    if not token:
        return {}
    match = _FIELD_TOKEN_RE.match(token)
    if not match:
        return sanitize_for_json(
            {
                "raw_token": token,
                "source_column": token,
                "parquet_column": token,
            }
        )
    prefix = match.group("prefix").lower()
    source = match.group("source")
    suffix = match.group("suffix").lower()
    return sanitize_for_json(
        {
            "raw_token": token,
            "aggregation_prefix": prefix,
            "aggregation_behavior": _TABLEAU_AGGREGATION_PREFIX.get(prefix, prefix),
            "source_column": source,
            "metadata_suffix": suffix,
            "metadata_role": _TABLEAU_METADATA_SUFFIX.get(suffix, suffix),
            "parquet_column": source,
        }
    )


def infer_tableau_field_semantics(
    *,
    field_name: str | None = None,
    field_token: str | None = None,
    group_function: str | None = None,
    applied_member: Any = None,
    exclude_member: Any = None,
    metadata_role: str | None = None,
    aggregation_prefix: str | None = None,
    is_calculated: bool | None = None,
    parquet_column: str | None = None,
) -> dict[str, Any]:
    """Classify Tableau fields so LLM code treats actions vs dimensions correctly."""
    label = str(field_name or parquet_column or field_token or "").strip()
    token = str(field_token or "").strip().strip("[]")
    action_match = _ACTION_CAPTION_RE.match(label) or _ACTION_CAPTION_RE.match(token)
    if action_match:
        target = str(action_match.group("target") or "").strip()
        return sanitize_for_json(
            {
                "semantic_kind": "tableau_action",
                "display_name": label,
                "parquet_column": None,
                "is_data_column": False,
                "is_filter_dimension": False,
                "apply_pandas_filter": False,
                "action_target_field": target,
                "usage_hint": (
                    "Tableau sheet-link / action field — not a parquet column. "
                    f"Do not groupby or filter on `{label}`. "
                    f"Action target hierarchy: {target or 'unknown'}."
                ),
            }
        )

    column = str(parquet_column or label).strip()
    if is_calculated:
        kind = "calculated_field"
    elif aggregation_prefix in {"sum", "avg", "min", "max", "cnt", "ctd", "usr"} or metadata_role == "quantitative_measure":
        kind = "measure"
    elif metadata_role in {"nominal_dimension", "ordinal_discrete"} or aggregation_prefix == "none":
        kind = "dimension"
    else:
        kind = "field"

    applied = applied_member
    applied_text = str(applied).strip() if applied is not None else ""
    apply_filter = True
    filter_reason = "apply filter in pandas"
    if exclude_member is not None:
        apply_filter = True
        filter_reason = f"exclude member {exclude_member}"
    elif group_function == "level-members" and applied in (None, ""):
        apply_filter = False
        filter_reason = "level-members with no applied member — keep all hierarchy levels"
    elif applied_text.lower() == "all":
        apply_filter = False
        filter_reason = "applied member is All — no row filter"
    elif applied in (None, "") and group_function in {"level-members", "member"}:
        apply_filter = False
        filter_reason = "no applied member — no row filter"

    return sanitize_for_json(
        {
            "semantic_kind": kind,
            "display_name": label,
            "parquet_column": column,
            "is_data_column": True,
            "is_filter_dimension": kind == "dimension",
            "apply_pandas_filter": apply_filter,
            "filter_reason": filter_reason,
            "usage_hint": (
                f"Use parquet column `{column}` in pandas."
                if kind in {"dimension", "measure", "calculated_field", "field"}
                else f"Field `{column}`."
            ),
        }
    )


def annotate_spec_field_semantics(spec: dict[str, Any]) -> dict[str, Any]:
    """Attach semantic metadata to filters, slices, and resolved fields."""
    index: dict[str, Any] = {}

    def _attach_semantics(field: dict[str, Any] | None, *, flt: dict[str, Any] | None = None) -> dict[str, Any]:
        field = field or {}
        semantics = infer_tableau_field_semantics(
            field_name=field.get("field_name") or field.get("source_column"),
            field_token=field.get("field_token"),
            group_function=(flt or {}).get("group_function"),
            applied_member=(flt or {}).get("applied_member"),
            exclude_member=(flt or {}).get("exclude_member"),
            metadata_role=field.get("metadata_role") or field.get("role"),
            aggregation_prefix=field.get("aggregation_prefix"),
            is_calculated=field.get("is_calculated"),
            parquet_column=field.get("parquet_column") or field.get("field_name"),
        )
        field["semantics"] = semantics
        key = str(semantics.get("display_name") or field_display_name(field) or "").strip()
        if key:
            index[key] = semantics
        return semantics

    filters = spec.get("filters") or {}
    for flt in (filters.get("context_filters") or []) + (filters.get("sheet_filters") or []):
        field = flt.get("field")
        if isinstance(field, dict):
            semantics = _attach_semantics(field, flt=flt)
            flt["semantics"] = semantics

    for sl in spec.get("slices") or []:
        field = sl.get("field")
        if isinstance(field, dict):
            semantics = _attach_semantics(field)
            sl["semantics"] = semantics

    for ref, meta in (spec.get("resolved_fields") or {}).items():
        if not isinstance(meta, dict):
            continue
        semantics = infer_tableau_field_semantics(
            field_name=meta.get("field_name") or meta.get("source_column"),
            field_token=meta.get("field_token"),
            metadata_role=meta.get("metadata_role") or meta.get("role"),
            aggregation_prefix=meta.get("aggregation_prefix"),
            is_calculated=meta.get("is_calculated"),
            parquet_column=meta.get("parquet_column") or meta.get("field_name"),
        )
        meta["semantics"] = semantics
        key = field_display_name(meta) or field_display_name(ref)
        if key:
            index[key] = semantics

    spec["field_semantics_index"] = index
    return spec


def build_field_token_index(spec: dict[str, Any]) -> dict[str, Any]:
    """Pre-parse all Tableau field tokens referenced by a sheet spec."""
    index: dict[str, Any] = {}
    refs: set[str] = set()
    shelves = spec.get("shelves") or {}
    for ref in (shelves.get("rows_field_refs") or []) + (shelves.get("cols_field_refs") or []):
        refs.add(str(ref))
    for sl in spec.get("slices") or []:
        if sl.get("column_ref"):
            refs.add(str(sl["column_ref"]))
    for flt in ((spec.get("filters") or {}).get("context_filters") or []) + (
        (spec.get("filters") or {}).get("sheet_filters") or []
    ):
        if flt.get("column"):
            refs.add(str(flt["column"]))
    for pane in spec.get("panes") or []:
        for enc in pane.get("encodings") or []:
            if enc.get("column"):
                refs.add(str(enc["column"]))
    for ref in sorted(refs):
        parsed = _parse_field_reference(ref)
        if not parsed:
            continue
        key = str(parsed.get("field_token") or ref)
        index[key] = sanitize_for_json(
            {
                "tableau_param": parsed.get("param"),
                "datasource_internal_name": parsed.get("datasource_internal_name"),
                "raw_token": parsed.get("field_token"),
                "source_column": parsed.get("source_column") or parsed.get("field_name"),
                "parquet_column": parsed.get("parquet_column") or parsed.get("field_name"),
                "aggregation_prefix": parsed.get("aggregation_prefix"),
                "aggregation_behavior": parsed.get("aggregation_behavior"),
                "metadata_suffix": parsed.get("metadata_suffix"),
                "metadata_role": parsed.get("metadata_role"),
            }
        )
    return index


def _parse_field_reference(param: str | None) -> dict[str, str] | None:
    if not param:
        return None
    match = _FIELD_REF_RE.match(str(param).strip())
    if not match:
        return None
    field_token = match.group("field")
    token_meta = parse_tableau_field_token(field_token)
    source_column = str(token_meta.get("source_column") or field_token.strip("[]"))
    return sanitize_for_json(
        {
            "param": str(param).strip(),
            "datasource_internal_name": match.group("datasource"),
            "field_token": field_token,
            "field_name": source_column,
            "source_column": source_column,
            "parquet_column": str(token_meta.get("parquet_column") or source_column),
            "aggregation_prefix": token_meta.get("aggregation_prefix"),
            "aggregation_behavior": token_meta.get("aggregation_behavior"),
            "metadata_suffix": token_meta.get("metadata_suffix"),
            "metadata_role": token_meta.get("metadata_role"),
        }
    )


def field_display_name(field: dict[str, Any] | str | None) -> str:
    """Return the parsed parquet/catalog column name without Tableau param wrappers."""
    if isinstance(field, dict):
        return str(
            field.get("parquet_column")
            or field.get("source_column")
            or field.get("field_name")
            or field.get("field_token")
            or field.get("param")
            or ""
        ).strip()
    parsed = _parse_field_reference(str(field or ""))
    if parsed:
        return str(parsed.get("parquet_column") or parsed.get("field_name") or "").strip()
    return str(field or "").strip()


def _catalog_datasource(
    datasource_catalog: dict[str, Any] | None,
    *,
    internal_name: str | None = None,
    caption: str | None = None,
) -> dict[str, Any] | None:
    for item in (datasource_catalog or {}).get("datasources") or []:
        if internal_name and str(item.get("datasource_internal_name") or "") == str(internal_name):
            return item
        if caption and str(item.get("datasource_name") or "") == str(caption):
            return item
    return None


def _collect_parquet_columns(dataset_entry: dict[str, Any]) -> list[str]:
    preview = dataset_entry.get("preview") or {}
    columns = preview.get("columns") or []
    return [str(column) for column in columns if column]


def attach_runtime_dataset_metadata(
    spec: dict[str, Any],
    datasource_catalog: dict[str, Any] | None,
) -> dict[str, Any]:
    """Attach parquet-backed runtime dataset metadata used for chart generation."""
    runtime_rows: list[dict[str, Any]] = []
    primary = (spec.get("datasources") or {}).get("primary") or {}
    primary_name = str(primary.get("name") or "")
    for source in (spec.get("datasources") or {}).get("all") or []:
        internal_name = str(source.get("name") or "")
        caption = str(source.get("caption") or "")
        catalog_ds = _catalog_datasource(
            datasource_catalog,
            internal_name=internal_name,
            caption=caption,
        )
        parquet_paths: list[str] = []
        preview_columns: list[str] = []
        for dataset in (catalog_ds or {}).get("datasets") or []:
            primary_path = dataset.get("parquet_path")
            if primary_path:
                parquet_paths.append(str(primary_path))
            for path in str(dataset.get("parquet_files") or "").splitlines():
                if path.strip():
                    parquet_paths.append(path.strip())
            preview_columns.extend(_collect_parquet_columns(dataset))
        deduped_paths = list(dict.fromkeys(parquet_paths))
        deduped_columns = list(dict.fromkeys(preview_columns))
        runtime_rows.append(
            sanitize_for_json(
                {
                    "role": "primary" if str(source.get("name") or "") == primary_name else "secondary",
                    "tableau_caption": caption or None,
                    "tableau_internal_name": internal_name or None,
                    "catalog_datasource_name": (catalog_ds or {}).get("datasource_name"),
                    "parquet_paths": deduped_paths,
                    "preview_columns": deduped_columns,
                    "python_access": {
                        "dataframe_variable": "data",
                        "load_hint": "Use pd.read_parquet on parquet_paths (concat when multiple chunks).",
                        "filter_columns": deduped_columns,
                    },
                }
            )
        )
    spec["runtime_datasets"] = runtime_rows
    return spec


def sheet_datasource_keys(
    spec: dict[str, Any],
    datasource_catalog: dict[str, Any] | None = None,
) -> set[str]:
    """All internal/catalog identifiers for datasources used by a worksheet."""
    keys: set[str] = set()
    for source in (spec.get("datasources") or {}).get("all") or []:
        internal_name = str(source.get("name") or "").strip()
        caption = str(source.get("caption") or "").strip()
        if internal_name:
            keys.add(internal_name)
        if caption:
            keys.add(caption)
        catalog_ds = _catalog_datasource(
            datasource_catalog,
            internal_name=internal_name or None,
            caption=caption or None,
        )
        if catalog_ds:
            for key in (
                catalog_ds.get("datasource_internal_name"),
                catalog_ds.get("datasource_name"),
            ):
                if key:
                    keys.add(str(key))
    return keys


def sheet_filter_shelf_keys(sheet_spec: dict[str, Any]) -> set[str]:
    """Normalized field identifiers from worksheet ``<slices>`` (Tableau filter shelf)."""
    keys: set[str] = set()
    for sl in sheet_spec.get("slices") or []:
        column_ref = str(sl.get("column_ref") or "").strip()
        if column_ref:
            keys.add(column_ref)
        field = sl.get("field") or {}
        for attr in ("param", "field_token", "field_name", "source_column", "parquet_column"):
            value = str(field.get(attr) or "").strip()
            if value:
                keys.add(value)
        parsed = _parse_field_reference(column_ref) or field
        if isinstance(parsed, dict):
            for attr in ("param", "field_token", "field_name", "source_column", "parquet_column"):
                value = str(parsed.get(attr) or "").strip()
                if value:
                    keys.add(value)
    return keys


def _filter_component_field_keys(component: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    param = str(component.get("param") or "").strip()
    if param:
        keys.add(param)
        parsed = _parse_field_reference(param)
        if parsed:
            for attr in ("param", "field_token", "field_name", "source_column", "parquet_column"):
                value = str(parsed.get(attr) or "").strip()
                if value:
                    keys.add(value)
    for attr in ("field_name", "field_token", "display_name"):
        value = str(component.get(attr) or "").strip()
        if value:
            keys.add(value)
    return keys


def _filter_component_on_filter_shelf(
    component: dict[str, Any],
    shelf_keys: set[str],
) -> bool:
    if not shelf_keys:
        return False
    return bool(_filter_component_field_keys(component) & shelf_keys)


def _sheet_receives_dashboard_filter_via_group(
    *,
    sheet_name: str,
    component: dict[str, Any],
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None,
    filter_group_index: dict[str, set[str]] | None,
) -> tuple[bool, str | None, str | None]:
    """
    Return whether ``sheet_name`` is wired to a dashboard filter via filter-group.

    Layout filter zones use ``name``/``zone_name`` as the source worksheet (e.g. ES Filters).
    The source worksheet's ``<filter>`` tag for ``param`` supplies ``filter-group``; every
    worksheet with the same ``param`` + ``filter-group`` receives the control.
    """
    if not sheet_name or not worksheet_filter_index or not filter_group_index:
        return False, None, None
    param = str(component.get("param") or "").strip()
    if not param:
        return False, None, None
    source_worksheet = str(component.get("zone_name") or component.get("name") or "").strip()
    if not source_worksheet:
        return False, None, None
    source_def = (worksheet_filter_index.get(source_worksheet) or {}).get(param)
    if not source_def:
        return False, None, None
    filter_group = str(source_def.get("filter_group") or "").strip()
    if not filter_group:
        return False, None, None
    try:
        from importlib import import_module

        propagation_key = import_module("1a_parse_worksheets").filter_group_propagation_key(
            param,
            filter_group,
        )
    except Exception:
        propagation_key = f"{param}::{filter_group}"
    linked_sheets = filter_group_index.get(propagation_key) or set()
    if sheet_name not in linked_sheets:
        return False, filter_group, source_worksheet
    return True, filter_group, source_worksheet


def _filter_component_matches_sheet(
    component: dict[str, Any],
    sheet_ds_keys: set[str],
) -> bool:
    if not sheet_ds_keys:
        return False
    component_ds = str(component.get("datasource_internal_name") or "").strip()
    if component_ds and component_ds in sheet_ds_keys:
        return True
    parsed = _parse_field_reference(str(component.get("param") or ""))
    param_ds = str((parsed or {}).get("datasource_internal_name") or "").strip()
    if param_ds and param_ds in sheet_ds_keys:
        return True
    return False


def collect_dashboard_filters_for_sheet(
    *,
    dashboard_name: str,
    sheet_name: str,
    sheet_spec: dict[str, Any],
    combined_dashboards: list[dict[str, Any]] | None,
    datasource_catalog: dict[str, Any] | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    filter_group_index: dict[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    """Dashboard filters wired to ``sheet_name`` via Tableau filter-group propagation."""
    dashboard = next(
        (item for item in combined_dashboards or [] if item.get("dashboard_name") == dashboard_name),
        None,
    )
    if dashboard is None:
        return []
    try:
        from parse_tableau_pipeline import build_dashboard_layout_tree, dashboard_components_in_source_order
    except Exception:
        return []

    worksheet_filter_index = worksheet_filter_index or {}
    filter_group_index = filter_group_index or {}

    target_sheet = str(sheet_name or sheet_spec.get("sheet_name") or "").strip()
    sheet_ds_keys = sheet_datasource_keys(sheet_spec, datasource_catalog)
    layout = build_dashboard_layout_tree(dashboard)
    rows: list[dict[str, Any]] = []
    seen_params: set[str] = set()
    for component in dashboard_components_in_source_order(layout):
        if component.get("component_type") != "filter":
            continue
        if not _filter_component_matches_sheet(component, sheet_ds_keys):
            continue
        linked, filter_group, source_worksheet = _sheet_receives_dashboard_filter_via_group(
            sheet_name=target_sheet,
            component=component,
            worksheet_filter_index=worksheet_filter_index,
            filter_group_index=filter_group_index,
        )
        if not linked:
            continue
        param = str(component.get("param") or "")
        if not param or param in seen_params:
            continue
        seen_params.add(param)
        rows.append(
            sanitize_for_json(
                {
                    "dashboard_name": dashboard_name,
                    "filter_zone": component.get("zone_name") or component.get("name"),
                    "source_worksheet": source_worksheet,
                    "filter_group": filter_group,
                    "param": param,
                    "field_name": component.get("field_name"),
                    "datasource_internal_name": component.get("datasource_internal_name"),
                    "mode": component.get("mode"),
                    "values_scope": component.get("values_scope"),
                    "display_name": component.get("display_name"),
                    "linked_via_filter_group": True,
                }
            )
        )
    return rows


def filter_dashboard_bindings_for_sheet(
    spec: dict[str, Any],
    *,
    dashboard_name: str,
    sheet_name: str,
    combined_dashboards: list[dict[str, Any]] | None = None,
    datasource_catalog: dict[str, Any] | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    filter_group_index: dict[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    """Keep dashboard filters propagated to this sheet via shared filter-group wiring."""
    return collect_dashboard_filters_for_sheet(
        dashboard_name=dashboard_name,
        sheet_name=sheet_name,
        sheet_spec=spec,
        combined_dashboards=combined_dashboards,
        datasource_catalog=datasource_catalog,
        worksheet_filter_index=worksheet_filter_index,
        filter_group_index=filter_group_index,
    )


def _attach_filter_values_to_bindings(
    enriched: dict[str, Any],
    *,
    dashboard_name: str,
    combined_dashboards: list[dict[str, Any]] | None,
    datasource_catalog: dict[str, Any] | None,
    filter_value_index: Any | None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None,
) -> None:
    """Attach live dashboard filter value lists to active bindings for wildcard resolution."""
    bindings = enriched.get("active_dashboard_filter_bindings") or []
    if not bindings or not combined_dashboards:
        return
    dashboard = next(
        (item for item in combined_dashboards if item.get("dashboard_name") == dashboard_name),
        None,
    )
    if not dashboard:
        return
    try:
        from parse_tableau_pipeline import (
            annotate_filter_metadata,
            build_dashboard_layout_tree,
            dashboard_components_in_source_order,
        )
    except Exception:
        return

    layout = build_dashboard_layout_tree(dashboard)
    filter_components = [
        dict(component)
        for component in dashboard_components_in_source_order(layout)
        if component.get("component_type") == "filter"
    ]
    binding_params = {str(binding.get("param") or "") for binding in bindings}
    scoped = [
        component
        for component in filter_components
        if str(component.get("param") or "") in binding_params
    ]
    if scoped and filter_value_index is not None:
        annotate_filter_metadata(
            scoped,
            datasource_catalog=datasource_catalog,
            filter_value_index=filter_value_index,
            worksheet_filter_index=worksheet_filter_index,
        )
    values_by_param = {
        str(component.get("param") or ""): list(component.get("filter_values") or [])
        for component in scoped
    }
    for binding in bindings:
        param = str(binding.get("param") or "")
        if param and values_by_param.get(param):
            binding["filter_values"] = values_by_param[param]


_VIEWPORT_UNIT_RE = re.compile(r"100\s*v[hw]", re.IGNORECASE)


def _viewport_int(value: Any) -> int:
    try:
        return max(int(round(float(str(value).strip()))), 0)
    except (TypeError, ValueError):
        return 0


def sheet_zoom_type(sheet_spec: dict[str, Any] | None) -> str:
    """Return normalized Tableau zoom type for the active dashboard placement."""
    spec = sheet_spec or {}
    placement = spec.get("active_placement") or {}
    zoom = placement.get("zoom") or {}
    viewport = spec.get("viewport") or {}
    zoom_type = str(
        zoom.get("type") or zoom.get("zoom_type") or viewport.get("zoom_type") or "entire-view"
    ).lower()
    return "fit-width" if zoom_type == "fit-width" else "entire-view"


def is_fit_width_view(sheet_spec: dict[str, Any] | None) -> bool:
    return sheet_zoom_type(sheet_spec) == "fit-width"


def resolve_sheet_viewport(sheet_spec: dict[str, Any] | None) -> dict[str, Any]:
    """Return calibrated viewpoint pixel size and tableau layout bounds for the active placement."""
    spec = sheet_spec or {}
    placement = spec.get("active_placement") or {}
    layout_bounds = placement.get("layout_bounds") or {}
    viewport = dict(spec.get("viewport") or {})
    dashboard_calibration = spec.get("dashboard_calibration") or {}

    tableau_w = _viewport_int(
        viewport.get("tableau_w") or layout_bounds.get("w") or placement.get("tableau_w")
    )
    tableau_h = _viewport_int(
        viewport.get("tableau_h") or layout_bounds.get("h") or placement.get("tableau_h")
    )
    width_px = _viewport_int(viewport.get("width_px") or placement.get("actual_w"))
    height_px = _viewport_int(viewport.get("height_px") or placement.get("actual_h"))

    if not width_px and tableau_w:
        factor_x = dashboard_calibration.get("factor_x")
        if factor_x:
            width_px = _viewport_int(tableau_w * float(factor_x))
    if not height_px and tableau_h:
        factor_y = dashboard_calibration.get("factor_y")
        if factor_y:
            height_px = _viewport_int(tableau_h * float(factor_y))

    zoom = placement.get("zoom") or {}
    zoom_mode = sheet_zoom_type(spec)
    return sanitize_for_json(
        {
            "width_px": width_px,
            "height_px": height_px,
            "tableau_w": tableau_w,
            "tableau_h": tableau_h,
            "zoom_type": zoom_mode,
            "zoom_mode": zoom_mode,
            "fit_content": zoom.get("fit_content"),
            "scroll_vertical": zoom_mode == "fit-width",
            "lock_height": zoom_mode != "fit-width",
        }
    )


def attach_viewport_metadata(
    enriched: dict[str, Any],
    *,
    dashboard_name: str,
    workbook_dir: Path | str | None = None,
    stem: str | None = None,
) -> None:
    """Merge calibrated layout pixel bounds onto the enriched sheet spec."""
    sheet_name = str(enriched.get("sheet_name") or "")
    placement = dict(enriched.get("active_placement") or {})
    width_px = 0
    height_px = 0

    if workbook_dir and stem:
        try:
            from sheet_inspect_service import resolve_workbook_artifact

            cal_path = resolve_workbook_artifact(Path(workbook_dir), stem, "calibrated_layouts.json")
            if cal_path is not None and cal_path.exists():
                layouts = json.loads(cal_path.read_text(encoding="utf-8"))
                dashboard = next(
                    (item for item in layouts if item.get("dashboard_name") == dashboard_name),
                    None,
                )
                if dashboard:
                    enriched["dashboard_calibration"] = dashboard.get("calibration") or {}
                    for component in dashboard.get("components") or []:
                        if (
                            component.get("component_type") == "viewpoint"
                            and str(component.get("name") or "") == sheet_name
                        ):
                            width_px = _viewport_int(component.get("actual_w"))
                            height_px = _viewport_int(component.get("actual_h"))
                            placement["actual_x"] = component.get("actual_x")
                            placement["actual_y"] = component.get("actual_y")
                            placement["actual_w"] = width_px
                            placement["actual_h"] = height_px
                            xml_bounds = component.get("xml") or {}
                            placement["tableau_w"] = _viewport_int(xml_bounds.get("w"))
                            placement["tableau_h"] = _viewport_int(xml_bounds.get("h"))
                            break
        except Exception:
            pass

    enriched["active_placement"] = placement
    enriched["viewport"] = resolve_sheet_viewport({**enriched, "active_placement": placement})


def sanitize_html_for_viewport(html: str) -> str:
    """Replace viewport-relative CSS units that break inside embedded slots."""
    return _VIEWPORT_UNIT_RE.sub("100%", str(html or ""))


def wrap_sheet_preview_html(html: str, sheet_spec: dict[str, Any]) -> str:
    """Wrap rendered sheet HTML in a size-constrained root matching the calibrated viewpoint."""
    vp = resolve_sheet_viewport(sheet_spec)
    zoom_mode = str(vp.get("zoom_mode") or sheet_zoom_type(sheet_spec))
    is_fit_width = zoom_mode == "fit-width"
    wrapper_class = "sheet-preview-fit-width" if is_fit_width else "sheet-preview-entire-view"
    width_px = _viewport_int(vp.get("width_px"))
    height_px = _viewport_int(vp.get("height_px"))
    styles = ["box-sizing:border-box", "position:relative", "margin:0", "padding:0"]
    styles.append("width:100%")
    if width_px:
        styles.append(f"max-width:{width_px}px")
    if is_fit_width:
        styles.extend(
            [
                "min-height:0",
                "height:auto",
                "max-height:none",
                "overflow-x:hidden",
                "overflow-y:visible",
            ]
        )
    else:
        styles.append("overflow:hidden")
        if height_px:
            styles.append(f"height:{height_px}px")
            styles.append("max-height:100%")
        else:
            styles.append("height:100%")
    style_attr = ";".join(styles)
    data_attrs = f" data-zoom-mode='{html_module.escape(zoom_mode)}'"
    if width_px or height_px:
        data_attrs += f" data-viewport-w='{width_px}' data-viewport-h='{height_px}'"
    body = sanitize_html_for_viewport(html)
    return (
        f"<div class='sheet-preview-root {wrapper_class}' style='{style_attr}'{data_attrs}>"
        f"{body}"
        f"</div>"
    )


def fit_figure_to_viewport(figure: Any, sheet_spec: dict[str, Any] | None = None) -> Any:
    """Tighten a Plotly figure to the calibrated viewpoint pixel bounds."""
    vp = resolve_sheet_viewport(sheet_spec or {})
    zoom_mode = str(vp.get("zoom_mode") or sheet_zoom_type(sheet_spec))
    is_fit_width = zoom_mode == "fit-width"
    layout_updates: dict[str, Any] = {
        "margin": dict(l=0, r=0, t=0, b=0),
        "autosize": True,
    }
    width_px = _viewport_int(vp.get("width_px"))
    height_px = _viewport_int(vp.get("height_px"))
    if width_px:
        layout_updates["width"] = width_px
    if not is_fit_width and height_px:
        layout_updates["height"] = height_px
    if hasattr(figure, "update_layout"):
        figure.update_layout(**layout_updates)
    return figure


def build_sheet_data_points_preview(
    spec: dict[str, Any],
    *,
    dashboard_name: str | None = None,
    dataset_starters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compact, LLM-friendly sheet data points with parsed field names and parquet metadata."""
    shelves = spec.get("shelves") or {}
    resolved_fields = {}
    for ref, meta in (spec.get("resolved_fields") or {}).items():
        label = field_display_name(meta) or field_display_name(ref)
        resolved_fields[label] = sanitize_for_json(
            {
                "parquet_column": meta.get("parquet_column") or meta.get("field_name") or label,
                "datatype": meta.get("datatype"),
                "role": meta.get("metadata_role") or meta.get("role"),
                "is_calculated": meta.get("is_calculated"),
                "resolved_formula": meta.get("resolved_formula") or meta.get("raw_formula"),
            }
        )

    filters = spec.get("filters") or {}
    return sanitize_for_json(
        {
            "sheet_name": spec.get("sheet_name"),
            "dashboard_name": dashboard_name,
            "placement": spec.get("active_placement"),
            "marks": spec.get("marks"),
            "runtime_datasets": spec.get("runtime_datasets") or [],
            "shelves": {
                "rows_fields": [field_display_name(ref) for ref in shelves.get("rows_field_refs") or []],
                "cols_fields": [field_display_name(ref) for ref in shelves.get("cols_field_refs") or []],
            },
            "slices": [
                field_display_name(sl.get("field")) or field_display_name(sl.get("column_ref"))
                for sl in spec.get("slices") or []
            ],
            "context_filters": [
                {
                    "field": field_display_name(flt.get("field")),
                    "applied_member": flt.get("applied_member"),
                    "exclude_member": flt.get("exclude_member"),
                }
                for flt in filters.get("context_filters") or []
            ],
            "sheet_filters": [
                {
                    "field": field_display_name(flt.get("field")),
                    "function": flt.get("group_function"),
                    "applied_member": flt.get("applied_member"),
                    "exclude_member": flt.get("exclude_member"),
                }
                for flt in filters.get("sheet_filters") or []
            ],
            "dashboard_filters": [
                {
                    "display_name": binding.get("display_name") or field_display_name(binding.get("field_name")),
                    "field": field_display_name(binding.get("field_name")),
                    "source_worksheet": binding.get("source_worksheet"),
                    "filter_group": binding.get("filter_group"),
                    "mode": binding.get("mode"),
                    "values_scope": binding.get("values_scope"),
                }
                for binding in spec.get("active_dashboard_filter_bindings") or []
            ],
            "dashboard_parameters": [
                {
                    "caption": binding.get("caption") or binding.get("column_name"),
                    "current_value": binding.get("current_value"),
                }
                for binding in spec.get("active_dashboard_parameter_bindings") or []
            ],
            "filter_initial_values": spec.get("filter_initial_values") or {},
            "resolved_fields": resolved_fields,
            "field_token_index": spec.get("field_token_index") or build_field_token_index(spec),
            "field_semantics_index": spec.get("field_semantics_index") or {},
            "dataset_starters": dataset_starters or spec.get("dataset_starters") or {},
            "panes": [
                {
                    "pane_id": pane.get("pane_id"),
                    "mark": ((pane.get("marks") or [{}])[0] or {}).get("class"),
                    "encodings": [
                        {
                            "encoding": enc.get("encoding"),
                            "field": field_display_name(enc.get("column")),
                        }
                        for enc in pane.get("encodings") or []
                    ],
                }
                for pane in spec.get("panes") or []
            ],
        }
    )


def enrich_sheet_spec_for_inspect(
    sheet_spec: dict[str, Any],
    *,
    dashboard_name: str,
    sheet_name: str,
    datasource_catalog: dict[str, Any] | None,
    combined_dashboards: list[dict[str, Any]] | None = None,
    worksheets_parsed: list[dict[str, Any]] | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    filter_group_index: dict[str, set[str]] | None = None,
    workbook_dir: Path | str | None = None,
    stem: str | None = None,
) -> dict[str, Any]:
    enriched = sanitize_for_json(dict(sheet_spec))
    enriched["dashboard_name"] = dashboard_name
    attach_runtime_dataset_metadata(enriched, datasource_catalog)
    if worksheet_filter_index is None or filter_group_index is None:
        try:
            from importlib import import_module

            ws_mod = import_module("1a_parse_worksheets")
            if worksheets_parsed:
                worksheet_filter_index = worksheet_filter_index or ws_mod.build_worksheet_filter_index(
                    worksheets_parsed
                )
                filter_group_index = filter_group_index or ws_mod.build_filter_group_index(worksheets_parsed)
        except Exception:
            pass
    worksheet_filter_index = worksheet_filter_index or {}
    filter_group_index = filter_group_index or {}
    worksheet_filter_index = worksheet_filter_index or {}
    filter_group_index = filter_group_index or {}
    enriched["active_dashboard_filter_bindings"] = filter_dashboard_bindings_for_sheet(
        enriched,
        dashboard_name=dashboard_name,
        sheet_name=sheet_name,
        combined_dashboards=combined_dashboards,
        datasource_catalog=datasource_catalog,
        worksheet_filter_index=worksheet_filter_index,
        filter_group_index=filter_group_index,
    )
    if not enriched.get("active_dashboard_filter_bindings"):
        enriched["active_dashboard_filter_bindings"] = [
            binding
            for binding in enriched.get("dashboard_filter_bindings") or []
            if binding.get("dashboard_name") == dashboard_name
        ]
    enriched["active_dashboard_parameter_bindings"] = [
        binding
        for binding in enriched.get("dashboard_parameter_bindings") or []
        if binding.get("dashboard_name") == dashboard_name
    ]
    placement = next(
        (
            item
            for item in enriched.get("dashboard_placements") or []
            if item.get("dashboard_name") == dashboard_name
        ),
        {},
    )
    enriched["active_placement"] = placement
    enriched["dashboard_name"] = dashboard_name
    enriched["field_token_index"] = build_field_token_index(enriched)
    annotate_spec_field_semantics(enriched)
    from sheet_inspect_service import build_sheet_dataset_starters, build_sheet_filter_initial_values

    enriched["dataset_starters"] = build_sheet_dataset_starters(enriched, datasource_catalog)
    filter_value_index = None
    if datasource_catalog:
        try:
            from parse_tableau_pipeline import build_filter_value_index

            filter_value_index = build_filter_value_index(datasource_catalog)
        except Exception:
            filter_value_index = None
    enriched["filter_initial_values"] = build_sheet_filter_initial_values(
        enriched,
        dashboard_name=dashboard_name,
        combined_dashboards=combined_dashboards,
        datasource_catalog=datasource_catalog,
        filter_value_index=filter_value_index,
        worksheet_filter_index=worksheet_filter_index,
    )
    _attach_filter_values_to_bindings(
        enriched,
        dashboard_name=dashboard_name,
        combined_dashboards=combined_dashboards,
        datasource_catalog=datasource_catalog,
        filter_value_index=filter_value_index,
        worksheet_filter_index=worksheet_filter_index,
    )
    enriched["data_points_preview"] = build_sheet_data_points_preview(
        enriched,
        dashboard_name=dashboard_name,
        dataset_starters=enriched["dataset_starters"],
    )
    attach_viewport_metadata(
        enriched,
        dashboard_name=dashboard_name,
        workbook_dir=workbook_dir,
        stem=stem,
    )
    enriched["render_prompt"] = format_sheet_render_prompt(enriched)
    return enriched


def extract_field_refs_from_text(text: str | None) -> list[str]:
    if not text:
        return []
    return [match.group(0) for match in _FIELD_REF_RE.finditer(str(text))]


def zoom_render_rules(zoom_type: str | None) -> dict[str, Any]:
    zoom = str(zoom_type or "entire-view").lower()
    if zoom == "fit-width":
        return {
            "zoom_type": zoom,
            "width_mode": "fixed_to_viewpoint",
            "height_mode": "content",
            "scrollbars": "vertical_when_needed",
            "fit_content": False,
            "text_align": "left",
            "auto_column_width": False,
        }
    return {
        "zoom_type": zoom or "entire-view",
        "width_mode": "fit_viewpoint",
        "height_mode": "fit_viewpoint",
        "scrollbars": "none",
        "fit_content": True,
        "text_align": "center_for_text_fields",
        "auto_column_width": True,
    }


def build_viewpoint_index(combined_dashboards: list[dict[str, Any]] | None) -> dict[str, list[dict[str, Any]]]:
    """Map worksheet/viewpoint name -> dashboard placements (zoom + layout bounds)."""
    index: dict[str, list[dict[str, Any]]] = {}
    for dashboard in combined_dashboards or []:
        dashboard_name = dashboard.get("dashboard_name")
        hierarchy = dashboard.get("device_layout", {}).get("hierarchy", {})
        layout_tree = None
        try:
            from parse_tableau_pipeline import build_dashboard_layout_tree

            layout_tree = build_dashboard_layout_tree(dashboard)
        except Exception:
            layout_tree = None

        bounds_by_name: dict[str, dict[str, Any]] = {}
        if layout_tree:
            for component in layout_tree.get("components") or []:
                if component.get("component_type") != "viewpoint":
                    continue
                bounds_by_name[str(component.get("name") or "")] = dict(component.get("xml") or {})

        for viewpoint_name, viewpoint_data in (dashboard.get("viewpoints") or {}).items():
            zoom_attrs = {}
            if isinstance(viewpoint_data, dict):
                zoom_node = viewpoint_data.get("zoom") or {}
                if isinstance(zoom_node, dict):
                    zoom_attrs = zoom_node.get("_attrs") or {}
            zoom_type = zoom_attrs.get("type") or "entire-view"
            placement = {
                "dashboard_name": dashboard_name,
                "viewpoint_name": viewpoint_name,
                "layout_bounds": bounds_by_name.get(viewpoint_name, {}),
                "zoom": {"type": zoom_type, **zoom_render_rules(zoom_type)},
            }
            index.setdefault(str(viewpoint_name), []).append(placement)
    return index


def _extract_groupfilter_spec(node: dict[str, Any]) -> dict[str, Any]:
    attrs = node.get("attributes") or {}
    spec: dict[str, Any] = {
        "function": attrs.get("function"),
        "level": attrs.get("level"),
        "member": _strip_tableau_literal(attrs.get("member")) if attrs.get("member") is not None else None,
        "ui_enumeration": attrs.get("{http://www.tableausoftware.com/xml/user}ui-enumeration"),
        "ui_domain": attrs.get("{http://www.tableausoftware.com/xml/user}ui-domain"),
        "children": [],
    }
    excluded_member: str | None = None
    for child in node.get("children") or []:
        if child.get("tag") != "groupfilter":
            continue
        child_spec = _extract_groupfilter_spec(child)
        spec["children"].append(child_spec)
        if attrs.get("function") == "except" and child_spec.get("function") == "member":
            excluded_member = child_spec.get("member")
    if excluded_member is not None:
        spec["exclude_member"] = excluded_member
    return spec


def _extract_filter_spec(node: dict[str, Any]) -> dict[str, Any]:
    attrs = node.get("attributes") or {}
    parsed = _parse_field_reference(attrs.get("column"))
    groupfilters = [
        _extract_groupfilter_spec(child)
        for child in node.get("children") or []
        if child.get("tag") == "groupfilter"
    ]
    applied_member = None
    exclude_member = None
    group_function = None
    for group in groupfilters:
        if group.get("function") == "except":
            exclude_member = group.get("exclude_member")
            group_function = "except"
        elif group.get("member") is not None:
            applied_member = group.get("member")
            group_function = group.get("function")
        elif group.get("function"):
            group_function = group.get("function")
    return sanitize_for_json(
        {
            "column": attrs.get("column"),
            "field": parsed,
            "filter_class": attrs.get("class"),
            "filter_group": attrs.get("filter-group"),
            "is_context": str(attrs.get("context") or "").lower() == "true",
            "group_function": group_function,
            "applied_member": applied_member,
            "exclude_member": exclude_member,
            "groupfilters": groupfilters,
        }
    )


class CalculationResolver:
    """Resolve worksheet field references to catalog fields and nested formulas."""

    def __init__(self, datasource_catalog: dict[str, Any] | None):
        self._fields_by_internal: dict[str, dict[str, dict[str, Any]]] = {}
        self._fields_by_name: dict[str, dict[str, dict[str, Any]]] = {}
        for datasource in (datasource_catalog or {}).get("datasources") or []:
            ds_internal = str(datasource.get("datasource_internal_name") or "")
            ds_name = str(datasource.get("datasource_name") or "")
            field_map: dict[str, dict[str, Any]] = {}
            name_map: dict[str, dict[str, Any]] = {}
            for field_row in datasource.get("fields") or []:
                field_map[str(field_row.get("field_internal_name") or "").strip("[]")] = field_row
                name_map[str(field_row.get("field_name") or "")] = field_row
            self._fields_by_internal[ds_internal] = field_map
            self._fields_by_name[ds_name] = name_map

    def resolve_field(self, field_ref: str | None) -> dict[str, Any]:
        parsed = _parse_field_reference(field_ref)
        if not parsed:
            return {"field_ref": field_ref, "resolved": False}
        ds_internal = parsed["datasource_internal_name"]
        field_name = parsed["field_name"]
        source_column = parsed.get("source_column") or field_name
        field_token = parsed["field_token"]
        catalog_row = (
            self._fields_by_internal.get(ds_internal, {}).get(field_name)
            or self._fields_by_internal.get(ds_internal, {}).get(source_column)
            or self._fields_by_internal.get(ds_internal, {}).get(field_token.strip("[]"))
            or self._fields_by_internal.get(ds_internal, {}).get(f"Calculation_{field_name}")
            or self._fields_by_internal.get(ds_internal, {}).get(f"Calculation_{source_column}")
        )
        if catalog_row is None:
            for candidate in self._fields_by_internal.get(ds_internal, {}).values():
                internal = str(candidate.get("field_internal_name") or "").strip("[]")
                if internal.endswith(field_name) or candidate.get("field_name") == field_name:
                    catalog_row = candidate
                    break
        formula = (catalog_row or {}).get("raw_formula")
        resolved_formula, dependencies = self._resolve_formula(formula, ds_internal) if formula else (None, [])
        return sanitize_for_json(
            {
                "field_ref": field_ref,
                "resolved": catalog_row is not None,
                "datasource_internal_name": ds_internal,
                "field_name": (catalog_row or {}).get("field_name") or source_column,
                "source_column": source_column,
                "parquet_column": parsed.get("parquet_column") or source_column,
                "field_token": field_token,
                "aggregation_prefix": parsed.get("aggregation_prefix"),
                "aggregation_behavior": parsed.get("aggregation_behavior"),
                "metadata_suffix": parsed.get("metadata_suffix"),
                "metadata_role": parsed.get("metadata_role"),
                "field_internal_name": (catalog_row or {}).get("field_internal_name"),
                "is_calculated": bool((catalog_row or {}).get("is_calculated") or formula),
                "role": (catalog_row or {}).get("role"),
                "datatype": (catalog_row or {}).get("datatype"),
                "raw_formula": formula,
                "resolved_formula": resolved_formula,
                "formula_dependencies": dependencies,
            }
        )

    def _resolve_formula(
        self,
        formula: str | None,
        datasource_internal: str,
        seen: set[str] | None = None,
    ) -> tuple[str | None, list[str]]:
        if not formula:
            return None, []
        seen = seen or set()
        dependencies: list[str] = []
        resolved = str(formula)

        for token in re.findall(r"\[([^\]]+)\]", formula):
            if token in seen:
                continue
            row = self._fields_by_internal.get(datasource_internal, {}).get(token)
            if not row or not row.get("raw_formula"):
                dependencies.append(token)
                continue
            seen.add(token)
            nested_formula, nested_deps = self._resolve_formula(row.get("raw_formula"), datasource_internal, seen)
            dependencies.extend(nested_deps)
            dependencies.append(token)
            if nested_formula:
                resolved = resolved.replace(f"[{token}]", f"({nested_formula})")
        return resolved, sorted(set(dependencies))


def _extract_compact_tags(hierarchy: dict[str, Any]) -> dict[str, Any]:
    compact: dict[str, Any] = {}
    for node in _iter_nodes(hierarchy):
        tag = node.get("tag")
        if tag not in _COMPACT_TAGS:
            continue
        bucket = compact.setdefault(str(tag), {"count": 0, "samples": []})
        bucket["count"] += 1
        if len(bucket["samples"]) >= 3:
            continue
        sample = sanitize_for_json(
            {
                "attributes": node.get("attributes") or {},
                "text": node.get("text"),
            }
        )
        bucket["samples"].append(sample)
    return compact


def _extract_panes(hierarchy: dict[str, Any]) -> list[dict[str, Any]]:
    panes: list[dict[str, Any]] = []
    for node in _iter_nodes(hierarchy):
        if node.get("tag") != "pane":
            continue
        attrs = node.get("attributes") or {}
        marks: list[dict[str, Any]] = []
        encodings: list[dict[str, Any]] = []
        breakdown = None
        for child in _iter_nodes(node):
            if child is node:
                continue
            tag = child.get("tag")
            if tag == "mark":
                marks.append({"class": (child.get("attributes") or {}).get("class")})
            elif tag in {"color", "tooltip", "text", "lod", "size", "shape", "detail", "path"}:
                encodings.append(
                    {
                        "encoding": tag,
                        "column": (child.get("attributes") or {}).get("column"),
                    }
                )
            elif tag == "encodings":
                for enc in child.get("children") or []:
                    enc_tag = enc.get("tag")
                    encodings.append(
                        {
                            "encoding": enc_tag,
                            "column": (enc.get("attributes") or {}).get("column"),
                        }
                    )
            elif tag == "breakdown":
                breakdown = (child.get("attributes") or {}).get("value")
        panes.append(
            sanitize_for_json(
                {
                    "pane_id": attrs.get("id"),
                    "selection_relaxation_option": attrs.get("selection-relaxation-option"),
                    "marks": marks,
                    "encodings": encodings,
                    "breakdown": breakdown,
                }
            )
        )
    return panes


def _extract_datasources(hierarchy: dict[str, Any]) -> dict[str, Any]:
    sources: list[dict[str, Any]] = []
    for node in _iter_nodes(hierarchy):
        if node.get("tag") != "datasources":
            continue
        for child in node.get("children") or []:
            if child.get("tag") != "datasource":
                continue
            attrs = child.get("attributes") or {}
            sources.append(
                {
                    "caption": attrs.get("caption"),
                    "name": attrs.get("name"),
                    "inline": attrs.get("inline"),
                }
            )
    primary = sources[0] if sources else None
    secondary = sources[1:] if len(sources) > 1 else []
    return {"primary": primary, "secondary": secondary, "all": sources}


def _extract_shelves(hierarchy: dict[str, Any]) -> dict[str, Any]:
    rows_text = None
    cols_text = None
    for node in _iter_nodes(hierarchy):
        tag = node.get("tag")
        if tag == "rows" and rows_text is None:
            rows_text = node.get("text")
        elif tag == "cols" and cols_text is None:
            cols_text = node.get("text")
    return {
        "rows": rows_text,
        "cols": cols_text,
        "rows_field_refs": extract_field_refs_from_text(rows_text),
        "cols_field_refs": extract_field_refs_from_text(cols_text),
    }


def _extract_slices(hierarchy: dict[str, Any]) -> list[dict[str, Any]]:
    slices: list[dict[str, Any]] = []
    for node in _iter_nodes(hierarchy):
        if node.get("tag") != "slices":
            continue
        for child in node.get("children") or []:
            if child.get("tag") != "column":
                continue
            ref = str(child.get("text") or "").strip()
            slices.append(
                {
                    "column_ref": ref,
                    "field": _parse_field_reference(ref),
                }
            )
    return slices


def _dashboard_filter_bindings(
    sheet_name: str,
    datasources: dict[str, Any],
    combined_dashboards: list[dict[str, Any]] | None,
    datasource_catalog: dict[str, Any] | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    filter_group_index: dict[str, set[str]] | None = None,
) -> list[dict[str, Any]]:
    bindings: list[dict[str, Any]] = []
    sheet_spec = {"sheet_name": sheet_name, "datasources": datasources}
    for dashboard in combined_dashboards or []:
        dashboard_name = str(dashboard.get("dashboard_name") or "")
        bindings.extend(
            collect_dashboard_filters_for_sheet(
                dashboard_name=dashboard_name,
                sheet_name=sheet_name,
                sheet_spec=sheet_spec,
                combined_dashboards=combined_dashboards,
                datasource_catalog=datasource_catalog,
                worksheet_filter_index=worksheet_filter_index,
                filter_group_index=filter_group_index,
            )
        )
    return bindings


def _dashboard_parameter_bindings(
    dashboard_names: set[str],
    parameter_controls_catalog: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    bindings: list[dict[str, Any]] = []
    for row in parameter_controls_catalog or []:
        if row.get("dashboard_name") not in dashboard_names:
            continue
        bindings.append(
            sanitize_for_json(
                {
                    "dashboard_name": row.get("dashboard_name"),
                    "param": row.get("param"),
                    "caption": row.get("caption"),
                    "mode": row.get("mode"),
                    "column_name": row.get("column_name"),
                    "current_value": row.get("current_value"),
                }
            )
        )
    return bindings


def build_sheet_render_spec(
    worksheet: dict[str, Any],
    *,
    viewpoint_index: dict[str, list[dict[str, Any]]] | None = None,
    datasource_catalog: dict[str, Any] | None = None,
    combined_dashboards: list[dict[str, Any]] | None = None,
    parameter_controls_catalog: list[dict[str, Any]] | None = None,
    calculation_resolver: CalculationResolver | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    filter_group_index: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    sheet_name = str(worksheet.get("worksheet_name") or "Unnamed Worksheet")
    hierarchy = worksheet.get("hierarchy") or {}
    resolver = calculation_resolver or CalculationResolver(datasource_catalog)

    filters = [_extract_filter_spec(node) for node in _iter_nodes(hierarchy) if node.get("tag") == "filter"]
    context_filters = [item for item in filters if item.get("is_context")]
    sheet_filters = [item for item in filters if not item.get("is_context")]
    datasources = _extract_datasources(hierarchy)
    shelves = _extract_shelves(hierarchy)
    slices = _extract_slices(hierarchy)
    panes = _extract_panes(hierarchy)
    mark_classes = sorted(
        {
            str((node.get("attributes") or {}).get("class"))
            for node in _iter_nodes(hierarchy)
            if node.get("tag") == "mark" and (node.get("attributes") or {}).get("class")
        }
    )
    placements = list((viewpoint_index or {}).get(sheet_name) or [])
    ds_names = {
        str(source.get("name"))
        for source in datasources.get("all") or []
        if source.get("name")
    }
    dashboard_names = {str(item.get("dashboard_name")) for item in placements if item.get("dashboard_name")}

    field_refs = set()
    for ref in shelves.get("rows_field_refs") or []:
        field_refs.add(ref)
    for ref in shelves.get("cols_field_refs") or []:
        field_refs.add(ref)
    for sl in slices:
        if sl.get("column_ref"):
            field_refs.add(sl["column_ref"])
    for flt in filters:
        if flt.get("column"):
            field_refs.add(str(flt["column"]))

    resolved_fields = {ref: resolver.resolve_field(ref) for ref in sorted(field_refs)}

    aggregation_pipeline = [
        "Apply worksheet context filters before any aggregation or measure calculation.",
        "Apply worksheet sheet-level filters (member / except / level-members).",
        "Apply worksheet slices to define grouping scope.",
        "Apply dashboard-level filters bound to this sheet.",
        "Apply dashboard parameters referenced by calculations or shelves.",
        "Group by rows/cols shelf fields.",
        "Aggregate measures using resolved calculated field formulas.",
    ]

    spec = sanitize_for_json(
        {
            "sheet_name": sheet_name,
            "worksheet_attributes": worksheet.get("worksheet_attributes") or {},
            "dashboard_placements": placements,
            "datasources": datasources,
            "filters": {
                "sheet_filters": sheet_filters,
                "context_filters": context_filters,
            },
            "slices": slices,
            "shelves": shelves,
            "panes": panes,
            "marks": mark_classes,
            "chart_evidence": {
                "mark_classes": mark_classes,
                "pane_count": len(panes),
                "is_dual_axis": len(
                    {
                        (pane.get("marks") or [{}])[0].get("class")
                        for pane in panes
                        if pane.get("marks")
                    }
                )
                > 1,
            },
            "resolved_fields": resolved_fields,
            "aggregation_pipeline": aggregation_pipeline,
            "dashboard_filter_bindings": _dashboard_filter_bindings(
                sheet_name,
                datasources,
                combined_dashboards,
                datasource_catalog,
                worksheet_filter_index=worksheet_filter_index,
                filter_group_index=filter_group_index,
            ),
            "dashboard_parameter_bindings": _dashboard_parameter_bindings(
                dashboard_names,
                parameter_controls_catalog,
            ),
            "compact_tags": _extract_compact_tags(hierarchy),
        }
    )
    attach_runtime_dataset_metadata(spec, datasource_catalog)
    if not spec.get("field_token_index"):
        spec["field_token_index"] = build_field_token_index(spec)
    annotate_spec_field_semantics(spec)
    spec["render_prompt"] = format_sheet_render_prompt(spec)
    return spec


def _format_filter_prompt_line(flt: dict[str, Any], *, strict: bool = False) -> str:
    field = field_display_name(flt.get("field")) or field_display_name(flt.get("column"))
    semantics = flt.get("semantics") or (flt.get("field") or {}).get("semantics") or {}
    if flt.get("group_function") == "except":
        base = f"- {field}: EXCLUDE member={flt.get('exclude_member')}"
    else:
        base = (
            f"- {field}: function={flt.get('group_function')}, applied member={flt.get('applied_member')}"
        )
    if not strict:
        return base
    kind = semantics.get("semantic_kind")
    if kind == "tableau_action":
        return (
            f"{base} [TABLEAU ACTION — NOT A DATA COLUMN; apply_pandas_filter=false] "
            f"target={semantics.get('action_target_field')}. "
            "Do NOT use this field in pandas groupby/filter code."
        )
    if semantics.get("apply_pandas_filter") is False:
        return f"{base} [NO PANDAS ROW FILTER: {semantics.get('filter_reason')}]"
    column = semantics.get("parquet_column") or field
    return (
        f"{base} [{str(kind or 'field').upper()}; apply_pandas_filter=true] "
        f"parquet_column={column}"
    )


def compact_spec_sample_rows(rows: list[dict[str, Any]] | None) -> list[Any]:
    from json_utils import compact_value_for_llm_prompt

    return compact_value_for_llm_prompt(rows or [])


def format_sheet_render_prompt(spec: dict[str, Any], *, strict: bool = False) -> str:
    """Generate a fixed-format LLM prompt for Streamlit chart/view code generation."""
    lines: list[str] = [
        "# Tableau Sheet → Streamlit Render Prompt",
        "",
        "## Sheet",
        f"- Name: {spec.get('sheet_name')}",
        f"- Mark evidence: {', '.join(spec.get('marks') or []) or 'Unknown'}",
        f"- Dual axis / multi-pane: {((spec.get('chart_evidence') or {}).get('is_dual_axis'))}",
        "",
        "## Dashboard placement & zoom rules",
    ]
    placements = spec.get("dashboard_placements") or []
    if not placements:
        lines.append("- Not placed on a parsed dashboard viewpoint (worksheet-only).")
    for placement in placements:
        bounds = placement.get("layout_bounds") or {}
        zoom = placement.get("zoom") or {}
        viewport = spec.get("viewport") or {}
        lines.extend(
            [
                f"- Dashboard: {placement.get('dashboard_name')}",
                f"  - Viewpoint: {placement.get('viewpoint_name')}",
                f"  - Bounds: x={bounds.get('x')} y={bounds.get('y')} w={bounds.get('w')} h={bounds.get('h')}",
            ]
        )
        if (
            placement.get("dashboard_name") == spec.get("dashboard_name")
            and viewport.get("width_px")
            and viewport.get("height_px")
        ):
            scroll_note = (
                "vertical scroll when content exceeds slot height"
                if viewport.get("zoom_mode") == "fit-width"
                else "fit both axes inside slot (no scroll)"
            )
            lines.append(
                f"  - Calibrated viewport: {viewport.get('width_px')}px × {viewport.get('height_px')}px "
                f"({viewport.get('zoom_mode')}: {scroll_note}; use fit_figure_to_viewport; never 100vh/100vw)."
            )
        lines.extend(
            [
                f"  - Zoom type: {zoom.get('type')}",
                f"  - Render rules: {json.dumps({k: zoom.get(k) for k in ('width_mode','height_mode','scrollbars','fit_content','text_align','auto_column_width') if zoom.get(k) is not None}, ensure_ascii=False)}",
            ]
        )
        if (zoom.get("type") or "").lower() == "entire-view":
            lines.append(
                "  - Constraint: fit entire sheet in viewpoint bounds; auto-width text columns; center text fields; NO scrollbars."
            )
        elif (zoom.get("type") or "").lower() == "fit-width":
            lines.append(
                "  - Constraint: fixed width = viewpoint width; allow vertical scroll when content exceeds height."
            )

    ds = spec.get("datasources") or {}
    lines.extend(["", "## Runtime datasets (parquet-backed)"])
    runtime_rows = spec.get("runtime_datasets") or []
    if not runtime_rows:
        lines.append("- No parquet dataset metadata was attached. Load columns from the workbook datasource catalog.")
    for row in runtime_rows:
        lines.append(
            f"- {row.get('catalog_datasource_name') or row.get('tableau_caption')} "
            f"(Tableau internal: {row.get('tableau_internal_name')}, role={row.get('role')})"
        )
        if row.get("parquet_paths"):
            lines.append(f"  - parquet_paths: {json.dumps(row.get('parquet_paths') or [], ensure_ascii=False)}")
        if row.get("preview_columns"):
            preview_cols = row.get("preview_columns") or []
            preview = ", ".join(preview_cols[:24])
            suffix = " ..." if len(preview_cols) > 24 else ""
            lines.append(f"  - parquet_columns: {preview}{suffix}")
        lines.append(
            "  - Use the `data` pandas DataFrame passed to render code (loaded from these parquet files)."
        )

    starters = spec.get("dataset_starters") or {}
    starter_datasets = starters.get("datasets") or {}
    if starter_datasets:
        lines.extend(["", "## Dataset starters (preloaded pandas frames for this sheet)"])
        lines.append(
            "- Preview/runtime loads these from parquet with sheet-level filters already applied. "
            "Dashboard UI filters are passed separately in `filters` (field-name keys)."
        )
        for var_name, meta in starter_datasets.items():
            columns = meta.get("columns") or []
            preview_cols = ", ".join(columns[:20])
            suffix = " ..." if len(columns) > 20 else ""
            lines.append(
                f"- `{var_name}`: {meta.get('datasource_caption') or meta.get('datasource_internal_name')} "
                f"({meta.get('row_count', 0)} rows)"
            )
            lines.append(f"  - columns: {preview_cols}{suffix}")
            if meta.get("sample_rows"):
                lines.append(
                    f"  - sample_rows: {json.dumps(compact_spec_sample_rows(meta.get('sample_rows') or []), ensure_ascii=False)}"
                )

    filter_init = spec.get("filter_initial_values") or {}
    if filter_init:
        lines.extend(
            [
                "",
                "## Filter initial values (from datasource + sheet definition)",
                "- Sheet-level filters below are already applied to the `data` DataFrame for preview/runtime.",
                "- Dashboard filters below define the initial runtime `filters` dict (parquet field-name keys).",
                "- Parameters below define the initial runtime `parameters` dict.",
            ]
        )
        sheet_rows = filter_init.get("sheet_level_filters") or []
        if sheet_rows:
            lines.append("")
            lines.append("### Sheet-level filters (pre-applied to `data`)")
            for row in sheet_rows:
                ds_label = row.get("datasource_caption") or row.get("datasource_internal_name") or "unknown datasource"
                lines.append(
                    f"- [{row.get('filter_type')}] {row.get('field')} "
                    f"(datasource={ds_label}, parquet_column={row.get('parquet_column')}): "
                    f"initial_value={json.dumps(row.get('initial_value'), ensure_ascii=False)}, "
                    f"apply_pandas_filter={row.get('apply_pandas_filter')}, "
                    f"group_function={row.get('group_function')}"
                )
        dashboard_rows = filter_init.get("dashboard_filters") or []
        if dashboard_rows:
            lines.append("")
            lines.append("### Dashboard filters (initial runtime `filters` dict)")
            for row in dashboard_rows:
                ds_label = row.get("datasource_caption") or row.get("datasource_internal_name") or "unknown datasource"
                available = row.get("available_values") or []
                available_note = (
                    f", available_values={json.dumps(available, ensure_ascii=False)}"
                    if available
                    else ""
                )
                if row.get("available_values_truncated"):
                    available_note += f" (+{int(row.get('available_values_total_count') or 0) - len(available)} more)"
                lines.append(
                    f"- {row.get('display_name') or row.get('field_name')} "
                    f"(field={row.get('field_name')}, datasource={ds_label}, "
                    f"source_worksheet={row.get('source_worksheet')}, filter_group={row.get('filter_group')}): "
                    f"initial_applied_values={json.dumps(row.get('initial_applied_values') or [], ensure_ascii=False)}"
                    f"{available_note}, mode={row.get('mode')}, scope={row.get('values_scope')}"
                )
        parameter_rows = filter_init.get("parameters") or []
        if parameter_rows:
            lines.append("")
            lines.append("### Dashboard parameters (initial runtime `parameters` dict)")
            for row in parameter_rows:
                lines.append(
                    f"- {row.get('caption') or row.get('param')} "
                    f"(param={row.get('param')}): initial_value={json.dumps(row.get('initial_value'), ensure_ascii=False)}, "
                    f"mode={row.get('mode')}"
                )

    lines.extend(["", "## Filter pipeline (strict order)"])
    for idx, step in enumerate(spec.get("aggregation_pipeline") or [], start=1):
        lines.append(f"{idx}. {step}")

    lines.extend(["", "### Context filters (apply first)"])
    for flt in (spec.get("filters") or {}).get("context_filters") or []:
        lines.append(_format_filter_prompt_line(flt, strict=strict))

    lines.extend(["", "### Sheet filters"])
    for flt in (spec.get("filters") or {}).get("sheet_filters") or []:
        lines.append(_format_filter_prompt_line(flt, strict=strict))

    lines.extend(["", "### Slices (worksheet filter shelf)"])
    for sl in spec.get("slices") or []:
        label = field_display_name(sl.get("field")) or field_display_name(sl.get("column_ref"))
        semantics = sl.get("semantics") or (sl.get("field") or {}).get("semantics") or {}
        if strict and semantics.get("semantic_kind") == "tableau_action":
            lines.append(
                f"- {label} [TABLEAU ACTION on filter shelf — not a data column; do not filter/group in pandas]"
            )
        elif strict:
            lines.append(
                f"- {label} [{semantics.get('semantic_kind') or 'field'}; "
                f"parquet_column={semantics.get('parquet_column') or label}]"
            )
        else:
            lines.append(f"- {label}")

    lines.extend(["", "## Rows / Columns shelves"])
    shelves = spec.get("shelves") or {}
    rows_fields = [field_display_name(ref) for ref in shelves.get("rows_field_refs") or []]
    cols_fields = [field_display_name(ref) for ref in shelves.get("cols_field_refs") or []]
    lines.append(f"- Rows fields: {', '.join(rows_fields) or 'None'}")
    lines.append(f"- Cols fields: {', '.join(cols_fields) or 'None'}")

    lines.extend(["", "## Panes / encodings"])
    for pane in spec.get("panes") or []:
        mark = (pane.get("marks") or [{}])[0].get("class") if pane.get("marks") else None
        encoding_labels = [
            f"{enc.get('encoding')}={field_display_name(enc.get('column'))}"
            for enc in pane.get("encodings") or []
        ]
        lines.append(
            f"- Pane {pane.get('pane_id')}: mark={mark}, breakdown={pane.get('breakdown')}, encodings={encoding_labels}"
        )

    lines.extend(["", "## Resolved fields (include recursive calculations)"])
    for ref, meta in (spec.get("resolved_fields") or {}).items():
        label = field_display_name(meta) or field_display_name(ref)
        lines.append(f"- {label}")
        lines.append(
            f"  - parquet_column={meta.get('parquet_column') or meta.get('field_name') or label}, "
            f"calculated={meta.get('is_calculated')}, role={meta.get('metadata_role') or meta.get('role')}"
        )
        if meta.get("raw_formula"):
            lines.append(f"  - raw_formula: {meta.get('raw_formula')}")
        if meta.get("resolved_formula") and meta.get("resolved_formula") != meta.get("raw_formula"):
            lines.append(f"  - resolved_formula: {meta.get('resolved_formula')}")

    token_index = spec.get("field_token_index") or {}
    if token_index:
        lines.extend(
            [
                "",
                "## Tableau field tokens (pre-parsed)",
                "Internal Tableau identifiers use prefix:source_column:suffix (example: none:DATA_TYP:nk).",
                "Use the parsed parquet_column / source_column below in pandas code — never the raw token.",
                "Prefix: none=raw dimension, sum/avg=aggregation, yr/md=date truncation.",
                "Suffix: nk=nominal dimension, ok=ordinal discrete, qk=quantitative measure.",
            ]
        )
        for raw_token, meta in list(token_index.items())[:24]:
            lines.append(
                f"- {raw_token} -> parquet_column={meta.get('parquet_column')} "
                f"(agg={meta.get('aggregation_behavior')}, role={meta.get('metadata_role')})"
            )
        if len(token_index) > 24:
            lines.append(f"- ... {len(token_index) - 24} more tokens in field_token_index")

    semantics_index = spec.get("field_semantics_index") or {}
    if strict and semantics_index:
        lines.extend(
            [
                "",
                "## Field semantics (strict — actions vs dimensions)",
                "Tableau action fields like `Action (DEPARTMENT)` are sheet-link controls, NOT parquet columns.",
                "Never use action fields in pandas `data[...]` filters, groupby, or chart axes.",
                "Only apply pandas row filters when `apply_pandas_filter=true`.",
            ]
        )
        for name, meta in list(semantics_index.items())[:28]:
            lines.append(
                f"- {name}: kind={meta.get('semantic_kind')}, apply_pandas_filter={meta.get('apply_pandas_filter')}, "
                f"parquet_column={meta.get('parquet_column')}, hint={meta.get('usage_hint')}"
            )
        if len(semantics_index) > 28:
            lines.append(f"- ... {len(semantics_index) - 28} more entries in field_semantics_index")

    lines.extend(["", "## Dashboard UI bindings"])
    lines.append("### Filters")
    lines.append(
        "Only dashboard filters linked to this sheet via Tableau filter-group propagation are listed."
    )
    lines.append(
        "Layout filter zones use ``name`` as the source worksheet (e.g. ES Filters). "
        "The source worksheet ``<filter filter-group=…>`` tag determines which sheets receive each control."
    )
    filter_bindings = spec.get("active_dashboard_filter_bindings") or spec.get("dashboard_filter_bindings") or []
    for binding in filter_bindings:
        lines.append(
            f"- {binding.get('display_name') or field_display_name(binding.get('field_name'))} "
            f"(field={field_display_name(binding.get('field_name'))}, "
            f"source_worksheet={binding.get('source_worksheet')}, filter_group={binding.get('filter_group')}, "
            f"scope={binding.get('values_scope')}, mode={binding.get('mode')})"
        )
    lines.append("### Parameters")
    parameter_bindings = (
        spec.get("active_dashboard_parameter_bindings") or spec.get("dashboard_parameter_bindings") or []
    )
    for binding in parameter_bindings:
        lines.append(
            f"- {binding.get('caption') or binding.get('column_name')} "
            f"current={binding.get('current_value')}"
        )

    lines.extend(
        [
            "",
            "## Dashboard filter dict at runtime",
            "- Keys are parquet **field names** (example: DEPARTMENT, DIVISION_NAME) — not Tableau parameter names.",
            "- Values are a single str for single-select, or list[str] for multi-select.",
            "- Skip filtering only for the no-op sentinel `__ALL_VALUES__` (UI label: `(All values)`).",
            "- A literal dataset value `All` is a normal member — filter rows where the column equals `All`.",
            "- Apply dashboard filters inside render_sheet after sheet-level filters:",
            "  ```python",
            "  df = apply_field_filters(df, filters)  # preferred when available",
            "  # or manually:",
            "  from json_utils import is_dashboard_filter_no_op",
            "  for field, value in (filters or {}).items():",
            "      if field not in df.columns or is_dashboard_filter_no_op(value):",
            "          continue",
            "      if isinstance(value, (list, tuple, set)):",
            "          allowed = {str(v) for v in value if not is_dashboard_filter_no_op(v)}",
            "          if allowed:",
            "              df = df[df[field].astype(str).isin(allowed)]",
            "      else:",
            "          df = df[df[field].astype(str) == str(value)]",
            "  ```",
            "- Or call `apply_field_filters(df, filters)` when available in the preview namespace.",
        ]
    )

    lines.extend(
        [
            "",
            "## Output requirements for generated Python code",
            "- Build charts from the parquet-backed `data` DataFrame (preview columns listed above).",
            "- `data` is pre-filtered for sheet/context filters only; apply dashboard `filters` in render_sheet.",
            "- Use parsed parquet_column / source_column values — never raw tokens like none:DATA_TYP:nk.",
            "- Render charts with Plotly via `(container or st).plotly_chart(fig, use_container_width=True, config={'displayModeBar': False})`.",
            "- Call `fit_figure_to_viewport(fig, sheet_spec)` before plotly_chart; content must fit `sheet_spec['viewport']` pixel bounds.",
            "- `entire-view`: lock chart/HTML to viewport width and height (no scroll).",
            "- `fit-width`: match viewport width; allow taller content; parent slot scrolls vertically when needed.",
            "- Never use CSS `100vh`/`100vw` or pixel sizes larger than the viewport; use `width:100%; height:100%` for entire-view HTML only.",
            "- Fill the calibrated viewpoint slot: `fig.update_layout(margin=dict(l=0, r=0, t=0, b=0), autosize=True)`; avoid large titles/legends that add empty padding.",
            "- Do not use `st.dataframe` as the primary sheet view unless the worksheet is a text/table sheet.",
            "- Define `render_sheet(...)`; preview passes the same object for `container` and `st` when container is used.",
            "- Apply filters/parameters in the pipeline order above before aggregations.",
            "- Apply ONLY dashboard filters listed under active_dashboard_filter_bindings / dashboard_filter_bindings.",
            "- Do NOT apply other dashboard filters even if the parquet column exists in data.",
            "- Respect zoom rules for scrollbars, sizing, and text alignment.",
            "- For dual-pane worksheets, render each pane mark type independently then compose.",
            "- Return a render function that accepts `(container, data, filters, parameters, st, sheet_spec)`.",
            "- Do not invent fields; use field_token_index, field_semantics_index, resolved_fields, and parquet preview columns only.",
            "",
            STUDIO_RENDER_FUNCTION_CONTRACT,
        ]
    )
    if strict:
        lines.extend(
            [
                "- STRICT: Skip pandas filters for fields where apply_pandas_filter=false (actions, All, level-members with no member).",
                "- STRICT: Never reference `Action (...)` fields as DataFrame columns.",
                "- STRICT: Dashboard filter dict keys apply only to dashboard-bound filters at runtime — not action fields.",
            ]
        )
    return "\n".join(lines)


def build_strict_render_prompt(spec: dict[str, Any]) -> str:
    """Full strict prompt with field semantics, token index, and explicit filter rules."""
    working = sanitize_for_json(dict(spec))
    if not working.get("field_token_index"):
        working["field_token_index"] = build_field_token_index(working)
    annotate_spec_field_semantics(working)
    return format_sheet_render_prompt(working, strict=True)


def _strip_prompt_fences(text: str) -> str:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:markdown|md|text)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def prepend_view_description_to_prompt(prompt: str, view_description: str | None) -> str:
    text = str(view_description or "").strip()
    if not text:
        return prompt
    return textwrap.dedent(
        f"""
        ## User view description
        {text}

        ---
        {prompt}
        """
    ).strip()


def generate_render_prompt_via_zllama(
    *,
    enriched_spec: dict[str, Any],
    base_prompt: str,
    view_description: str | None = None,
    priority_directive: str | None = None,
    env_path: str | Path | None = None,
) -> tuple[str, str, str | None]:
    """Use ZLLAMA to synthesize a strict render prompt. Returns (prompt, source, warning)."""
    strict_reference = build_strict_render_prompt(enriched_spec)
    local_fallback = prepend_view_description_to_prompt(strict_reference, view_description)
    directive = str(priority_directive or "").strip() or str(view_description or "").strip()
    data_points = dict(enriched_spec.get("data_points_preview") or {})
    starters = dict(data_points.get("dataset_starters") or {})
    starter_datasets = dict(starters.get("datasets") or {})
    for meta in starter_datasets.values():
        if meta.get("sample_rows"):
            meta["sample_rows"] = compact_spec_sample_rows(meta.get("sample_rows"))
    data_points["dataset_starters"] = {**starters, "datasets": starter_datasets}
    primary_block = (
        textwrap.dedent(
            f"""
            ## PRIMARY USER DIRECTIVES (highest priority — override conflicting parser metadata)
            {directive}
            """
        ).strip()
        if directive
        else "PRIMARY USER DIRECTIVES: (none provided)"
    )
    user_prompt = textwrap.dedent(
        f"""
        Create the final Tableau sheet render prompt for Streamlit code generation.

        {primary_block}

        Initial template prompt from the workbook parser:
        {base_prompt.strip()}

        Strict structured reference prompt (preserve constraints unless PRIMARY directives conflict):
        {strict_reference}

        Sheet data points JSON:
        {dumps_json_safe(data_points, indent=2)}

        Requirements for your output:
        - Output ONLY the final render prompt text (markdown), no code fences.
        - PRIMARY USER DIRECTIVES take precedence over parser metadata when they conflict.
        - Preserve strict filter order, field_semantics_index rules, and action-field handling.
        - Fields named `Action (...)` are Tableau actions — never treat them as pandas columns.
        - Include parquet columns, dataset_starters sample rows, dashboard filter bindings, zoom rules, and Python output requirements.
        - Include the filter initial values section (sheet-level pre-applied filters, dashboard filter defaults, parameter defaults) with datasource attribution.
        - Document that runtime `filters` uses field-name keys with str or list[str] values (not Tableau param names).
        - Include the mandatory Streamlit integration contract verbatim in the Python output requirements section.
        """
    ).strip()
    system_prompt = (
        "You write precise Tableau-to-Streamlit render prompts for downstream Python code generation. "
        "Follow the structured reference exactly. Never drop filter semantics or action-field rules. "
        "Always include the mandatory render_sheet(...) integration contract. Output only the final prompt text."
    )
    try:
        generated = _strip_prompt_fences(
            generate_sheet_code_via_zllama(
                user_prompt,
                env_path=env_path,
                system_prompt=system_prompt,
                temperature=0.0,
            )
        )
        if generated:
            return generated, "llm", None
        return local_fallback, "local_fallback", "LLM returned an empty prompt; using strict local prompt."
    except Exception as exc:
        return local_fallback, "local_fallback", str(exc)


def build_workbook_sheet_render_package(
    *,
    worksheets_parsed: list[dict[str, Any]] | None,
    combined_dashboards: list[dict[str, Any]] | None,
    datasource_catalog: dict[str, Any] | None,
    parameter_controls_catalog: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    viewpoint_index = build_viewpoint_index(combined_dashboards)
    resolver = CalculationResolver(datasource_catalog)
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None
    filter_group_index: dict[str, set[str]] | None = None
    if worksheets_parsed:
        try:
            from importlib import import_module

            ws_mod = import_module("1a_parse_worksheets")
            worksheet_filter_index = worksheet_filter_index or ws_mod.build_worksheet_filter_index(
                worksheets_parsed
            )
            filter_group_index = filter_group_index or ws_mod.build_filter_group_index(worksheets_parsed)
        except Exception:
            pass
    sheets = [
        build_sheet_render_spec(
            worksheet,
            viewpoint_index=viewpoint_index,
            datasource_catalog=datasource_catalog,
            combined_dashboards=combined_dashboards,
            parameter_controls_catalog=parameter_controls_catalog,
            calculation_resolver=resolver,
            worksheet_filter_index=worksheet_filter_index,
            filter_group_index=filter_group_index,
        )
        for worksheet in worksheets_parsed or []
    ]
    return sanitize_for_json(
        {
            "summary": {
                "sheet_count": len(sheets),
                "placed_sheet_count": sum(1 for sheet in sheets if sheet.get("dashboard_placements")),
            },
            "sheets": sheets,
        }
    )


def save_sheet_render_package(
    package: dict[str, Any],
    output_dir: str | Path,
    *,
    stem: str,
) -> dict[str, str]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{stem}_sheet_render_specs.json"
    prompts_dir = output_dir / f"{stem}_sheet_render_prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    json_path.write_text(dumps_json_safe(package, indent=2), encoding="utf-8")
    paths: dict[str, str] = {"json_path": str(json_path), "prompts_dir": str(prompts_dir)}
    for sheet in package.get("sheets") or []:
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(sheet.get("sheet_name") or "sheet")).strip("_")
        prompt_path = prompts_dir / f"{safe}.prompt.txt"
        prompt_path.write_text(str(sheet.get("render_prompt") or ""), encoding="utf-8")
        paths[f"prompt::{sheet.get('sheet_name')}"] = str(prompt_path)
    return paths


def load_zllama_settings(env_path: str | Path | None = None) -> dict[str, str]:
    from importlib import import_module

    datasets = import_module("1a_parse_datasets")
    path = Path(env_path) if env_path else datasets.get_default_env_path()
    datasets.TableauWorkbookParser.load_dotenv(path)
    settings = {
        "api_key": os.environ.get("ZLLAMA_API_KEY", ""),
        "base_url": os.environ.get("ZLLAMA_BASE_URL", ""),
        "model_name": os.environ.get("ZLLAMA_MODEL_NAME", ""),
        "env_path": str(path),
    }
    missing = [key for key, value in settings.items() if key != "env_path" and not value]
    if missing:
        raise RuntimeError(f"Missing ZLLAMA settings in {path}: {', '.join(missing)}")
    return settings


def generate_sheet_code_via_zllama(
    prompt: str,
    *,
    env_path: str | Path | None = None,
    system_prompt: str | None = None,
    temperature: float = 0.0,
) -> str:
    """Call ZLLAMA-compatible OpenAI API to generate Streamlit sheet render code."""
    settings = load_zllama_settings(env_path)
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("Install the openai package to use ZLLAMA code generation.") from exc

    client = OpenAI(api_key=settings["api_key"], base_url=settings["base_url"])
    response = client.chat.completions.create(
        model=settings["model_name"],
        messages=[
            {
                "role": "system",
                "content": system_prompt
                or (
                    "You generate production-ready Streamlit Python code for Tableau worksheet views. "
                    "Use parsed parquet_column names from field_token_index — never raw Tableau tokens "
                    "like none:DATA_TYP:nk. Fields named `Action (...)` are Tableau actions, not data columns — "
                    "never filter/groupby on them. Render charts with (container or st).plotly_chart(fig, use_container_width=True, config={'displayModeBar': False}) "
                    "and fig.update_layout(margin=dict(l=0,r=0,t=0,b=0), autosize=True) so charts fill the viewpoint slot. "
                    "Define render_sheet(container, data, filters, parameters, st, sheet_spec); "
                    "the main Streamlit app imports and calls this function inside calibrated viewpoint slots. "
                    "Do not use st.set_page_config or standalone if __name__ == '__main__' blocks. "
                    "Apply ONLY dashboard filters listed in active_dashboard_filter_bindings (filter-group linked to this sheet). "
                    "The `data` argument has sheet-level filters only; apply dashboard filters from the `filters` dict "
                    "using field-name keys (not Tableau param names). Support str or list[str] values; skip only the "
                    "`__ALL_VALUES__` no-op sentinel (UI label `(All values)`), not literal dataset member `All`. "
                    "Use .isin() for list values. Output only Python code."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=temperature,
    )
    return str(response.choices[0].message.content or "").strip()


def generate_workbook_sheet_codes_via_zllama(
    package: dict[str, Any],
    output_dir: str | Path,
    *,
    stem: str,
    env_path: str | Path | None = None,
    sheet_names: list[str] | None = None,
) -> dict[str, str]:
    """Generate code files for selected sheets using ZLLAMA."""
    output_dir = Path(output_dir)
    code_dir = output_dir / f"{stem}_sheet_generated_code"
    code_dir.mkdir(parents=True, exist_ok=True)
    selected = set(sheet_names or [])
    paths: dict[str, str] = {"code_dir": str(code_dir)}
    for sheet in package.get("sheets") or []:
        name = str(sheet.get("sheet_name") or "")
        if selected and name not in selected:
            continue
        code = generate_sheet_code_via_zllama(str(sheet.get("render_prompt") or ""), env_path=env_path)
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
        out_path = code_dir / f"{safe}.py"
        out_path.write_text(code, encoding="utf-8")
        paths[name] = str(out_path)
    return paths

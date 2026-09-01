"""Inspect Sheets workflow: prompt editing, LLM codegen, preview, refine, and accept registry."""

from __future__ import annotations

import html
import json
import re
import sys
import textwrap
import types
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from json_utils import (
    DASHBOARD_FILTER_ALL_VALUES,
    DASHBOARD_FILTER_ALL_VALUES_LABEL,
    compact_value_for_llm_prompt,
    dashboard_filter_option_label,
    dropdown_filter_ui_values,
    dumps_json_safe,
    is_dashboard_filter_no_op,
    normalize_dashboard_filter_applied_values,
    sanitize_for_json,
    tableau_wildcard_member,
)

_SHEET_KEY_SEP = "::"


def sheet_session_key(dashboard_name: str, sheet_name: str) -> str:
    return f"{dashboard_name}{_SHEET_KEY_SEP}{sheet_name}"


def safe_sheet_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "sheet")).strip("_") or "sheet"


def _workbook_search_dirs(workbook_dir: Path) -> list[Path]:
    dirs: list[Path] = []
    seen: set[str] = set()

    def add(candidate: Path | None) -> None:
        if candidate is None:
            return
        try:
            resolved = str(candidate.resolve())
        except OSError:
            return
        if not candidate.exists() or not candidate.is_dir() or resolved in seen:
            return
        seen.add(resolved)
        dirs.append(candidate)

    add(workbook_dir)
    add(workbook_dir / "extracted")
    if workbook_dir.name == "extracted":
        add(workbook_dir.parent)
    return dirs


def resolve_workbook_artifact(workbook_dir: Path, stem: str, suffix: str) -> Path | None:
    for directory in _workbook_search_dirs(workbook_dir):
        candidate = directory / f"{stem}_{suffix}"
        if candidate.exists():
            return candidate
    return None


def _primary_workbook_root(workbook_dir: Path) -> Path:
    if workbook_dir.name == "extracted" and workbook_dir.parent.exists():
        return workbook_dir.parent
    return workbook_dir


def accepted_registry_path(workbook_dir: Path, stem: str) -> Path:
    found = resolve_workbook_artifact(workbook_dir, stem, "accepted_sheet_views.json")
    if found is not None:
        return found
    return _primary_workbook_root(workbook_dir) / f"{stem}_accepted_sheet_views.json"


def accepted_code_dir(workbook_dir: Path, stem: str) -> Path:
    found = resolve_workbook_artifact(workbook_dir, stem, "accepted_sheet_views")
    if found is not None and found.is_dir():
        return found
    return _primary_workbook_root(workbook_dir) / f"{stem}_accepted_sheet_views"


def sheet_render_specs_path(workbook_dir: Path, stem: str) -> Path:
    found = resolve_workbook_artifact(workbook_dir, stem, "sheet_render_specs.json")
    if found is not None:
        return found
    return _primary_workbook_root(workbook_dir) / f"{stem}_sheet_render_specs.json"


def load_sheet_render_package(workbook_dir: Path, stem: str) -> dict[str, Any]:
    path = resolve_workbook_artifact(workbook_dir, stem, "sheet_render_specs.json")
    if path is None or not path.exists():
        return {"summary": {"sheet_count": 0}, "sheets": []}
    return json.loads(path.read_text(encoding="utf-8"))


def load_accepted_registry(workbook_dir: Path, stem: str) -> dict[str, Any]:
    path = resolve_workbook_artifact(workbook_dir, stem, "accepted_sheet_views.json")
    if path is None or not path.exists():
        return {"views": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_accepted_registry(workbook_dir: Path, stem: str, registry: dict[str, Any]) -> Path:
    path = _primary_workbook_root(workbook_dir) / f"{stem}_accepted_sheet_views.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dumps_json_safe(registry, indent=2), encoding="utf-8")
    return path


def reset_accepted_sheet_views(workbook_dir: Path, stem: str) -> None:
    """Remove persisted accepted views so a new studio upload starts with zero accepts."""
    import shutil

    search_dirs = _workbook_search_dirs(workbook_dir)
    for directory in search_dirs:
        registry_path = directory / f"{stem}_accepted_sheet_views.json"
        if registry_path.exists():
            registry_path.unlink()
        code_dir = directory / f"{stem}_accepted_sheet_views"
        if code_dir.exists() and code_dir.is_dir():
            shutil.rmtree(code_dir)


def _default_applied_filter_values(values: list[str], *, render_as: str) -> list[str]:
    if not values:
        return [DASHBOARD_FILTER_ALL_VALUES]
    if render_as == "multiselect":
        return [DASHBOARD_FILTER_ALL_VALUES]
    return [DASHBOARD_FILTER_ALL_VALUES]


def _compact_filter_values_preview(values: list[str] | None, *, limit: int = 12) -> dict[str, Any]:
    cleaned = [str(value) for value in (values or []) if value is not None]
    if len(cleaned) <= limit:
        return {"values": cleaned, "truncated": False, "total_count": len(cleaned)}
    return {
        "values": cleaned[:limit],
        "truncated": True,
        "total_count": len(cleaned),
    }


def build_sheet_filter_initial_values(
    sheet_spec: dict[str, Any],
    *,
    dashboard_name: str,
    combined_dashboards: list[dict[str, Any]] | None,
    datasource_catalog: dict[str, Any] | None,
    filter_value_index: Any | None = None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Collect sheet/dashboard filter definitions with initial applied values per datasource."""
    from sheet_render_spec import _catalog_datasource, field_display_name

    if filter_value_index is None and datasource_catalog:
        from parse_tableau_pipeline import build_filter_value_index

        filter_value_index = build_filter_value_index(datasource_catalog)

    sheet_level: list[dict[str, Any]] = []
    filters = sheet_spec.get("filters") or {}

    def _sheet_filter_row(flt: dict[str, Any], filter_type: str) -> dict[str, Any]:
        field_meta = flt.get("field") or {}
        field_label = field_display_name(flt.get("field")) or field_display_name(flt.get("column"))
        ds_internal = str(field_meta.get("datasource_internal_name") or "")
        catalog_ds = _catalog_datasource(
            datasource_catalog,
            internal_name=ds_internal or None,
        )
        semantics = flt.get("semantics") or field_meta.get("semantics") or {}
        if flt.get("exclude_member") is not None:
            initial_value: Any = {"exclude_member": str(flt.get("exclude_member"))}
        elif flt.get("applied_member") is not None:
            initial_value = str(flt.get("applied_member"))
        else:
            initial_value = None
        return sanitize_for_json(
            {
                "filter_type": filter_type,
                "field": field_label,
                "parquet_column": semantics.get("parquet_column") or field_label,
                "datasource_caption": (catalog_ds or {}).get("datasource_name"),
                "datasource_internal_name": ds_internal or (catalog_ds or {}).get("datasource_internal_name"),
                "apply_to": "data",
                "initial_value": initial_value,
                "apply_pandas_filter": semantics.get("apply_pandas_filter", True),
                "group_function": flt.get("group_function"),
            }
        )

    for flt in filters.get("context_filters") or []:
        sheet_level.append(_sheet_filter_row(flt, "context"))
    for flt in filters.get("sheet_filters") or []:
        sheet_level.append(_sheet_filter_row(flt, "sheet"))

    dashboard_controls = build_sheet_filter_controls(
        sheet_spec,
        dashboard_name=dashboard_name,
        combined_dashboards=combined_dashboards,
        datasource_catalog=datasource_catalog,
        filter_value_index=filter_value_index,
        worksheet_filter_index=worksheet_filter_index,
    )
    dashboard_filters: list[dict[str, Any]] = []
    for control in dashboard_controls:
        binding = next(
            (
                item
                for item in sheet_spec.get("active_dashboard_filter_bindings") or []
                if str(item.get("param") or "") == str(control.get("param") or "")
            ),
            {},
        )
        ds_internal = str(binding.get("datasource_internal_name") or "")
        catalog_ds = _catalog_datasource(
            datasource_catalog,
            internal_name=ds_internal or None,
        )
        field_name = str(control.get("field_name") or binding.get("field_name") or "")
        available_values = list(control.get("values") or [])
        applied_values = list(control.get("applied_values") or [])
        if not applied_values:
            applied_values = _default_applied_filter_values(
                available_values,
                render_as=str(control.get("render_as") or "dropdown"),
            )
        if not applied_values:
            applied_values = [DASHBOARD_FILTER_ALL_VALUES]
        available = _compact_filter_values_preview(available_values)
        dashboard_filters.append(
            sanitize_for_json(
                {
                    "display_name": control.get("display_name") or field_name,
                    "param": control.get("param"),
                    "field_name": field_name,
                    "parquet_column": field_name,
                    "datasource_caption": (catalog_ds or {}).get("datasource_name"),
                    "datasource_internal_name": ds_internal or (catalog_ds or {}).get("datasource_internal_name"),
                    "apply_to": "filters",
                    "initial_applied_values": applied_values,
                    "available_values": available.get("values") or [],
                    "available_values_truncated": available.get("truncated"),
                    "available_values_total_count": available.get("total_count"),
                    "mode": control.get("mode"),
                    "render_as": control.get("render_as"),
                    "values_scope": control.get("values_scope"),
                    "source_worksheet": binding.get("source_worksheet"),
                    "filter_group": binding.get("filter_group"),
                }
            )
        )

    parameter_controls = build_sheet_parameter_controls(
        sheet_spec,
        dashboard_name=dashboard_name,
    )
    parameters = [
        sanitize_for_json(
            {
                "caption": control.get("caption") or control.get("param"),
                "param": control.get("param"),
                "apply_to": "parameters",
                "initial_value": control.get("current_value"),
                "mode": control.get("mode"),
            }
        )
        for control in parameter_controls
    ]

    return sanitize_for_json(
        {
            "sheet_level_filters": sheet_level,
            "dashboard_filters": dashboard_filters,
            "parameters": parameters,
        }
    )


def list_inspect_dashboards(combined_dashboards: list[dict[str, Any]] | None) -> list[str]:
    return [
        str(item.get("dashboard_name"))
        for item in combined_dashboards or []
        if item.get("dashboard_name")
    ]


def list_dashboard_sheets(
    dashboard_name: str,
    sheet_package: dict[str, Any],
    combined_dashboards: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    dashboard = next(
        (item for item in combined_dashboards or [] if item.get("dashboard_name") == dashboard_name),
        None,
    )
    viewpoint_names = set((dashboard or {}).get("viewpoints") or {})
    rows: list[dict[str, Any]] = []
    for sheet in sheet_package.get("sheets") or []:
        sheet_name = str(sheet.get("sheet_name") or "")
        placements = [
            placement
            for placement in sheet.get("dashboard_placements") or []
            if placement.get("dashboard_name") == dashboard_name
        ]
        if sheet_name not in viewpoint_names and not placements:
            continue
        rows.append(
            sanitize_for_json(
                {
                    "sheet_name": sheet_name,
                    "marks": sheet.get("marks") or [],
                    "is_dual_axis": (sheet.get("chart_evidence") or {}).get("is_dual_axis"),
                    "placements": placements,
                    "has_prompt": bool(sheet.get("render_prompt")),
                }
            )
        )
    rows.sort(key=lambda item: str(item.get("sheet_name")))
    return rows


def get_sheet_spec(
    sheet_package: dict[str, Any],
    sheet_name: str,
) -> dict[str, Any] | None:
    for sheet in sheet_package.get("sheets") or []:
        if sheet.get("sheet_name") == sheet_name:
            return sheet
    return None


def build_sheet_filter_controls(
    sheet_spec: dict[str, Any],
    *,
    dashboard_name: str,
    combined_dashboards: list[dict[str, Any]] | None,
    datasource_catalog: dict[str, Any] | None,
    filter_value_index: Any | None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    applied_filters: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    from parse_tableau_pipeline import (
        annotate_filter_metadata,
        build_dashboard_layout_tree,
        dashboard_components_in_source_order,
        infer_filter_render_as,
    )

    applied_filters = applied_filters or {}
    from sheet_render_spec import collect_dashboard_filters_for_sheet

    sheet_name = str(sheet_spec.get("sheet_name") or "")
    bindings = sheet_spec.get("active_dashboard_filter_bindings")
    if not bindings:
        bindings = collect_dashboard_filters_for_sheet(
            dashboard_name=dashboard_name,
            sheet_name=sheet_name,
            sheet_spec=sheet_spec,
            combined_dashboards=combined_dashboards,
            datasource_catalog=datasource_catalog,
            worksheet_filter_index=worksheet_filter_index,
        )
    if not bindings:
        bindings = [
            binding
            for binding in sheet_spec.get("dashboard_filter_bindings") or []
            if binding.get("dashboard_name") == dashboard_name
        ]
    if not bindings:
        return []

    dashboard = next(
        (item for item in combined_dashboards or [] if item.get("dashboard_name") == dashboard_name),
        None,
    )
    binding_params = {str(binding.get("param") or "") for binding in bindings}
    filter_components: list[dict[str, Any]] = []
    if dashboard:
        layout = build_dashboard_layout_tree(dashboard)
        for component in dashboard_components_in_source_order(layout):
            if component.get("component_type") != "filter":
                continue
            param = str(component.get("param") or "")
            if param not in binding_params:
                continue
            filter_components.append(dict(component))

    if filter_components and filter_value_index is not None:
        annotate_filter_metadata(
            filter_components,
            datasource_catalog=datasource_catalog,
            filter_value_index=filter_value_index,
            worksheet_filter_index=worksheet_filter_index,
            applied_filters=applied_filters,
        )

    controls: list[dict[str, Any]] = []
    for binding in bindings:
        param = str(binding.get("param") or "")
        field_name = str(binding.get("field_name") or "")
        mode = str(binding.get("mode") or "dropdown")
        render_as = infer_filter_render_as(mode)
        component = next(
            (item for item in filter_components if str(item.get("param") or "") == param),
            None,
        )
        values = list((component or {}).get("filter_values") or [])
        applied = (component or {}).get("applied_values")
        if applied is None:
            applied = applied_filters.get(param)
        if applied is None:
            applied = _default_applied_filter_values(list(values), render_as=render_as)
        applied = normalize_dashboard_filter_applied_values(
            list(applied or []),
            values,
            render_as=render_as,
        )
        ui_values = dropdown_filter_ui_values(values) if render_as != "multiselect" else values
        controls.append(
            sanitize_for_json(
                {
                    "control_type": "filter",
                    "param": param,
                    "field_name": field_name,
                    "display_name": binding.get("display_name") or field_name,
                    "mode": mode,
                    "render_as": render_as,
                    "values_scope": binding.get("values_scope"),
                    "values": ui_values,
                    "applied_values": applied,
                    "all_values_label": DASHBOARD_FILTER_ALL_VALUES_LABEL,
                }
            )
        )
    return controls


def build_sheet_parameter_controls(
    sheet_spec: dict[str, Any],
    *,
    dashboard_name: str,
    applied_parameters: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    applied_parameters = applied_parameters or {}
    controls: list[dict[str, Any]] = []
    bindings = sheet_spec.get("active_dashboard_parameter_bindings")
    if bindings is None:
        bindings = [
            binding
            for binding in sheet_spec.get("dashboard_parameter_bindings") or []
            if binding.get("dashboard_name") == dashboard_name
        ]
    for binding in bindings:
        param = str(binding.get("param") or binding.get("column_name") or "")
        controls.append(
            sanitize_for_json(
                {
                    "control_type": "parameter",
                    "param": param,
                    "caption": binding.get("caption") or param,
                    "mode": binding.get("mode"),
                    "current_value": applied_parameters.get(param, binding.get("current_value")),
                }
            )
        )
    return controls


def augment_initial_render_prompt(prompt: str, view_description: str | None) -> str:
    """Prepend optional user view context for the first LLM generation attempt."""
    from sheet_inspect_agents import build_priority_codegen_prompt

    return build_priority_codegen_prompt(
        compact_directive=str(view_description or "").strip() or None,
        technical_prompt=prompt,
    )


def build_inspect_context(
    *,
    dashboard_name: str,
    sheet_name: str,
    sheet_package: dict[str, Any],
    accepted_registry: dict[str, Any],
    inspect_sessions: dict[str, Any],
    combined_dashboards: list[dict[str, Any]] | None,
    datasource_catalog: dict[str, Any] | None,
    filter_value_index: Any | None,
    worksheet_filter_index: dict[str, dict[str, dict[str, Any]]] | None = None,
    worksheets_parsed: list[dict[str, Any]] | None = None,
    applied_filters: dict[str, list[str]] | None = None,
    applied_parameters: dict[str, Any] | None = None,
    prompt_override: str | None = None,
    workbook_dir: Path | str | None = None,
    stem: str | None = None,
) -> dict[str, Any]:
    sheet_spec = get_sheet_spec(sheet_package, sheet_name)
    if sheet_spec is None:
        raise ValueError(f"Unknown sheet: {sheet_name}")

    from sheet_render_spec import enrich_sheet_spec_for_inspect

    enriched_spec = enrich_sheet_spec_for_inspect(
        sheet_spec,
        dashboard_name=dashboard_name,
        sheet_name=sheet_name,
        datasource_catalog=datasource_catalog,
        combined_dashboards=combined_dashboards,
        worksheets_parsed=worksheets_parsed,
        worksheet_filter_index=worksheet_filter_index,
        workbook_dir=workbook_dir,
        stem=stem,
    )

    session_key = sheet_session_key(dashboard_name, sheet_name)
    session = inspect_sessions.get(session_key) or {}
    base_prompt = str(enriched_spec.get("render_prompt") or "")
    prompt = prompt_override or session.get("prompt") or base_prompt
    code = session.get("code") or ""
    accepted_entry = (accepted_registry.get("views") or {}).get(session_key)

    filter_controls = build_sheet_filter_controls(
        enriched_spec,
        dashboard_name=dashboard_name,
        combined_dashboards=combined_dashboards,
        datasource_catalog=datasource_catalog,
        filter_value_index=filter_value_index,
        worksheet_filter_index=worksheet_filter_index,
        applied_filters=applied_filters,
    )
    parameter_controls = build_sheet_parameter_controls(
        enriched_spec,
        dashboard_name=dashboard_name,
        applied_parameters=applied_parameters,
    )

    placement = enriched_spec.get("active_placement") or {}

    return sanitize_for_json(
        {
            "dashboard_name": dashboard_name,
            "sheet_name": sheet_name,
            "session_key": session_key,
            "sheet_spec": enriched_spec,
            "data_points_preview": enriched_spec.get("data_points_preview") or {},
            "base_prompt": base_prompt,
            "prompt": prompt,
            "view_description": session.get("view_description") or "",
            "user_directive": session.get("user_directive") or "",
            "refine_directive": session.get("refine_directive") or "",
            "agent_notes": session.get("agent_notes") or [],
            "generated_code": code,
            "iteration": session.get("iteration") or 0,
            "accepted": bool(session.get("accepted")),
            "accepted_at": accepted_entry.get("accepted_at") if accepted_entry else None,
            "filter_controls": filter_controls,
            "parameter_controls": parameter_controls,
            "placement": placement,
            "viewport": enriched_spec.get("viewport") or {},
            "preview_error": session.get("preview_error"),
            "preview_html": session.get("preview_html"),
        }
    )


class _StreamlitCapture:
    """Minimal Streamlit-like API that collects HTML for preview."""

    def __init__(
        self,
        *,
        fill_viewport: bool = False,
        viewport_width: int = 0,
        viewport_height: int = 0,
        sheet_spec: dict[str, Any] | None = None,
    ) -> None:
        self.parts: list[str] = []
        self.fill_viewport = fill_viewport
        self.viewport_width = max(int(viewport_width or 0), 0)
        self.viewport_height = max(int(viewport_height or 0), 0)
        self.sheet_spec = sheet_spec or {}

    def _append(self, body: str) -> None:
        from sheet_render_spec import sanitize_html_for_viewport

        text = sanitize_html_for_viewport(str(body))
        self.parts.append(text)

    def markdown(self, text: str, unsafe_allow_html: bool = False) -> None:
        if unsafe_allow_html:
            self._append(str(text))
        else:
            self._append(f"<div class='st-md'>{html.escape(str(text))}</div>")

    def title(self, text: str) -> None:
        self._append(f"<h1 class='st-title'>{html.escape(str(text))}</h1>")

    def header(self, text: str) -> None:
        self._append(f"<h2 class='st-header'>{html.escape(str(text))}</h2>")

    def subheader(self, text: str) -> None:
        self._append(f"<h3 class='st-subheader'>{html.escape(str(text))}</h3>")

    def write(self, value: Any) -> None:
        self._append(f"<div class='st-write'>{html.escape(str(value))}</div>")

    def empty(self) -> "_StreamlitCapture":
        return self

    @contextmanager
    def container(self):
        yield self

    @contextmanager
    def columns(self, spec: Any):
        count = len(spec) if hasattr(spec, "__len__") else int(spec)
        self._append(f"<div class='st-columns' data-count='{count}'>")
        for _ in range(count):
            self._append("<div class='st-column'>")
            yield self
            self._append("</div>")
        self._append("</div>")

    def metric(self, label: str, value: Any, delta: Any = None) -> None:
        delta_html = f"<span class='st-metric-delta'>{html.escape(str(delta))}</span>" if delta is not None else ""
        self._append(
            f"<div class='st-metric'><div class='st-metric-label'>{html.escape(str(label))}</div>"
            f"<div class='st-metric-value'>{html.escape(str(value))}</div>{delta_html}</div>"
        )

    def dataframe(self, frame: Any) -> None:
        try:
            self._append(frame.to_html(classes="sheet-preview-table", index=False))
        except Exception as exc:
            self._append(f"<pre>{html.escape(str(exc))}</pre>")

    def table(self, frame: Any) -> None:
        self.dataframe(frame)

    def _chart_to_html(self, figure: Any) -> str:
        if figure is None:
            return ""
        if hasattr(figure, "to_html"):
            try:
                return str(figure.to_html(full_html=False, include_plotlyjs="cdn"))
            except TypeError:
                try:
                    return str(figure.to_html(full_html=False))
                except Exception:
                    pass
            except Exception:
                pass
            try:
                return str(figure.to_html())
            except Exception:
                pass
        return ""

    def _tighten_plotly_figure(self, figure: Any) -> None:
        if not hasattr(figure, "update_layout"):
            return
        from sheet_render_spec import fit_figure_to_viewport, is_fit_width_view

        if self.fill_viewport or self.viewport_width or self.viewport_height:
            fit_figure_to_viewport(figure, self.sheet_spec)
            return
        if is_fit_width_view(self.sheet_spec) and self.viewport_width:
            fit_figure_to_viewport(figure, self.sheet_spec)
            return
        figure.update_layout(
            margin=dict(l=0, r=0, t=0, b=0),
            autosize=True,
        )

    def plotly_chart(self, figure: Any, **kwargs: Any) -> None:
        self._tighten_plotly_figure(figure)
        rendered = self._chart_to_html(figure)
        if rendered:
            self._append(rendered)
        else:
            self._append(f"<pre>{html.escape('plotly_chart: unsupported figure type')}</pre>")

    def altair_chart(self, chart: Any, **kwargs: Any) -> None:
        rendered = self._chart_to_html(chart)
        if rendered:
            self._append(rendered)
        else:
            self._append(f"<pre>{html.escape('altair_chart: unsupported chart type')}</pre>")

    def pyplot(self, figure: Any = None, **kwargs: Any) -> None:
        try:
            import matplotlib.pyplot as plt

            target = figure or plt.gcf()
            from io import BytesIO
            import base64

            buffer = BytesIO()
            target.savefig(buffer, format="png", bbox_inches="tight")
            buffer.seek(0)
            encoded = base64.b64encode(buffer.read()).decode("ascii")
            self._append(f"<img class='st-pyplot' alt='chart' src='data:image/png;base64,{encoded}' />")
            plt.close(target)
        except Exception as exc:
            self._append(f"<pre>{html.escape(str(exc))}</pre>")

    def line_chart(self, frame: Any, **kwargs: Any) -> None:
        try:
            self._append(frame.to_html(classes="sheet-preview-table", index=False))
        except Exception as exc:
            self._append(f"<pre>{html.escape(str(exc))}</pre>")

    bar_chart = line_chart
    area_chart = line_chart

    def html(self, body: str) -> None:
        self._append(str(body))

    def as_html(self) -> str:
        return "\n".join(self.parts)


def _install_streamlit_capture(st_capture: _StreamlitCapture) -> dict[str, Any]:
    """Inject a fake streamlit module so generated code can `import streamlit as st`."""
    saved: dict[str, Any] = {}
    for module_name in (
        "streamlit",
        "streamlit.components",
        "streamlit.components.v1",
    ):
        saved[module_name] = sys.modules.get(module_name)

    st_module = types.ModuleType("streamlit")
    for name in (
        "markdown",
        "title",
        "header",
        "subheader",
        "write",
        "empty",
        "container",
        "columns",
        "metric",
        "dataframe",
        "table",
        "plotly_chart",
        "altair_chart",
        "pyplot",
        "line_chart",
        "bar_chart",
        "area_chart",
        "html",
    ):
        setattr(st_module, name, getattr(st_capture, name))

    components = types.ModuleType("streamlit.components")
    v1 = types.ModuleType("streamlit.components.v1")
    v1.html = lambda body, **kwargs: st_capture.html(body)
    components.v1 = v1
    st_module.components = components

    sys.modules["streamlit"] = st_module
    sys.modules["streamlit.components"] = components
    sys.modules["streamlit.components.v1"] = v1
    return saved


def _restore_streamlit_modules(saved: dict[str, Any]) -> None:
    for module_name, module in saved.items():
        if module is None:
            sys.modules.pop(module_name, None)
        else:
            sys.modules[module_name] = module


def _load_primary_dataframe(
    sheet_spec: dict[str, Any],
    datasource_catalog: dict[str, Any] | None,
    applied_filters: dict[str, list[str]] | None = None,
) -> Any:
    """Load primary sheet dataframe with sheet-level filters only (not dashboard UI filters)."""
    import pandas as pd

    _ = applied_filters
    datasets = load_sheet_dataset_dict(sheet_spec, datasource_catalog)
    if "data" in datasets:
        return datasets["data"]
    if datasets:
        return next(iter(datasets.values()))
    return pd.DataFrame()


def _build_preview_namespace(
    *,
    data: Any,
    datasets: dict[str, Any] | None,
    sheet_spec: dict[str, Any],
    applied_filters: dict[str, Any] | None,
    applied_parameters: dict[str, Any] | None,
    st_capture: _StreamlitCapture,
) -> dict[str, Any]:
    import pandas as pd

    namespace: dict[str, Any] = {
        "pd": pd,
        "pandas": pd,
        "data": data,
        "df": data,
        "datasets": datasets or {"data": data},
        "filters": applied_filters or {},
        "parameters": applied_parameters or {},
        "applied_filters": applied_filters or {},
        "applied_parameters": applied_parameters or {},
        "apply_field_filters": apply_field_filters_to_dataframe,
        "apply_field_filters_to_dataframe": apply_field_filters_to_dataframe,
        "sheet_spec": sheet_spec,
        "st": st_capture,
        "html": "",
    }
    try:
        from sheet_render_spec import fit_figure_to_viewport, resolve_sheet_viewport, sheet_zoom_type

        namespace["fit_figure_to_viewport"] = fit_figure_to_viewport
        namespace["resolve_sheet_viewport"] = resolve_sheet_viewport
        namespace["sheet_zoom_type"] = sheet_zoom_type
        namespace["viewport"] = resolve_sheet_viewport(sheet_spec)
    except Exception:
        pass
    try:
        import numpy as np

        namespace["np"] = np
        namespace["numpy"] = np
    except ImportError:
        pass
    try:
        import plotly.express as px
        import plotly.graph_objects as go

        namespace["px"] = px
        namespace["go"] = go
        namespace["plotly"] = __import__("plotly")
    except ImportError:
        pass
    try:
        import altair as alt

        namespace["alt"] = alt
        namespace["altair"] = alt
    except ImportError:
        pass
    return namespace


def _find_render_callable(namespace: dict[str, Any], sheet_name: str | None) -> Any | None:
    preferred = (
        "render_sheet",
        "render_sheet_view",
        f"render_sheet_{safe_sheet_filename(sheet_name or 'sheet')}",
    )
    for name in preferred:
        candidate = namespace.get(name)
        if callable(candidate):
            return candidate
    for key, candidate in namespace.items():
        if callable(candidate) and str(key).startswith("render_"):
            return candidate
    return None


def _invoke_render_callable(
    render_fn: Any,
    *,
    data: Any,
    applied_filters: dict[str, Any] | None,
    applied_parameters: dict[str, Any] | None,
    st_capture: _StreamlitCapture,
    sheet_spec: dict[str, Any],
) -> str:
    preview_container = st_capture
    attempts = [
        lambda: render_fn(
            container=preview_container,
            data=data,
            filters=applied_filters or {},
            parameters=applied_parameters or {},
            st=st_capture,
            sheet_spec=sheet_spec,
        ),
        lambda: render_fn(
            preview_container,
            data,
            applied_filters or {},
            applied_parameters or {},
            st_capture,
            sheet_spec,
        ),
        lambda: render_fn(
            container=preview_container,
            data=data,
            filters=applied_filters or {},
            parameters=applied_parameters or {},
            st=preview_container,
            sheet_spec=sheet_spec,
        ),
        lambda: render_fn(data, applied_filters or {}, applied_parameters or {}),
        lambda: render_fn(data),
        lambda: render_fn(),
    ]
    last_error: Exception | None = None
    for attempt in attempts:
        try:
            rendered = attempt()
            if isinstance(rendered, str) and rendered.strip():
                return rendered
            return ""
        except TypeError as exc:
            last_error = exc
            continue
        except Exception as exc:
            raise exc
    if last_error is not None:
        raise last_error
    return ""


def _collect_figure_html(namespace: dict[str, Any]) -> str:
    parts: list[str] = []
    for value in namespace.values():
        if value is None or isinstance(value, (str, int, float, bool)):
            continue
        if not hasattr(value, "to_html"):
            continue
        try:
            rendered = value.to_html(full_html=False, include_plotlyjs="cdn")
        except TypeError:
            try:
                rendered = value.to_html(full_html=False)
            except Exception:
                continue
        except Exception:
            try:
                rendered = value.to_html()
            except Exception:
                continue
        if rendered:
            parts.append(str(rendered))
    return "\n".join(parts)


def _strip_code_fences(code: str) -> str:
    text = str(code or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:python)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def normalize_render_filters(
    sheet_spec: dict[str, Any],
    applied_filters: dict[str, list[str]] | None,
    *,
    dashboard_name: str | None = None,
) -> dict[str, Any]:
    """Map dashboard filter params to parquet field names for render_sheet(filters=...)."""
    applied = applied_filters or {}
    bindings = sheet_spec.get("active_dashboard_filter_bindings")
    if not bindings:
        bindings = [
            binding
            for binding in (sheet_spec.get("dashboard_filter_bindings") or [])
            if not dashboard_name or binding.get("dashboard_name") == dashboard_name
        ]
    normalized: dict[str, Any] = {}
    for binding in bindings:
        param = str(binding.get("param") or "")
        field_name = str(binding.get("field_name") or "")
        if not field_name:
            continue
        raw_values: Any = None
        if param and param in applied:
            raw_values = applied[param]
        elif field_name in applied:
            raw_values = applied[field_name]
        else:
            continue
        if not isinstance(raw_values, list):
            raw_values = [raw_values]
        cleaned = [
            str(value)
            for value in raw_values
            if value is not None and str(value).strip() and not is_dashboard_filter_no_op(value)
        ]
        if not cleaned:
            if all(is_dashboard_filter_no_op(value) for value in raw_values):
                wildcard = tableau_wildcard_member(binding.get("filter_values"))
                if wildcard:
                    normalized[field_name] = wildcard
            continue
        normalized[field_name] = cleaned[0] if len(cleaned) == 1 else cleaned
    return normalized


class RenderFilters(dict):
    """Filter dict passed to generated code; unwraps single-select list values."""

    def get(self, key: Any, default: Any = None) -> Any:  # type: ignore[override]
        value = super().get(key, default)
        if isinstance(value, list):
            cleaned = [
                item
                for item in value
                if item is not None and str(item).strip() and not is_dashboard_filter_no_op(item)
            ]
            if not cleaned:
                return default
            return cleaned[0] if len(cleaned) == 1 else cleaned
        if is_dashboard_filter_no_op(value):
            return default
        return value


def apply_field_filters_to_dataframe(frame: Any, filters: dict[str, Any] | None) -> Any:
    """Apply dashboard filters keyed by parquet column / field name."""
    import pandas as pd

    result = frame.copy() if hasattr(frame, "copy") else frame
    if result is None or getattr(result, "empty", True):
        return result
    for field_name, raw_value in (filters or {}).items():
        column = str(field_name or "").strip()
        if not column or column not in result.columns:
            continue
        if is_dashboard_filter_no_op(raw_value):
            continue
        series = result[column].astype(str)
        if isinstance(raw_value, (list, tuple, set)):
            allowed = {
                str(value)
                for value in raw_value
                if value is not None and str(value).strip() and not is_dashboard_filter_no_op(value)
            }
            if not allowed:
                continue
            result = result[series.isin(allowed)]
        else:
            result = result[series == str(raw_value)]
    return result


def _load_datasource_dataframe(
    ds_internal: str,
    datasource_catalog: dict[str, Any] | None,
    sheet_spec: dict[str, Any] | None = None,
) -> Any:
    import pandas as pd

    from parse_tableau_pipeline import _iter_dataset_parquet_paths, build_filter_value_index
    from sheet_render_spec import _catalog_datasource

    if not ds_internal or not datasource_catalog:
        return pd.DataFrame()

    parquet_files: list[Any] = []
    seen: set[str] = set()
    for row in (sheet_spec or {}).get("runtime_datasets") or []:
        if str(row.get("tableau_internal_name") or "") != ds_internal:
            continue
        for raw_path in row.get("parquet_paths") or []:
            for parquet_file in _iter_dataset_parquet_paths({"parquet_path": raw_path}):
                file_key = str(parquet_file.resolve())
                if file_key in seen:
                    continue
                seen.add(file_key)
                parquet_files.append(parquet_file)

    if not parquet_files:
        index = build_filter_value_index(datasource_catalog)
        for parquet_file in (index._datasource_meta.get(ds_internal) or {}).get("parquet_files") or []:
            file_key = str(Path(parquet_file).resolve())
            if file_key in seen:
                continue
            seen.add(file_key)
            parquet_files.append(parquet_file)

    if not parquet_files:
        catalog_ds = _catalog_datasource(datasource_catalog, internal_name=ds_internal)
        for dataset in (catalog_ds or {}).get("datasets") or []:
            for parquet_file in _iter_dataset_parquet_paths(dataset):
                file_key = str(parquet_file.resolve())
                if file_key in seen:
                    continue
                seen.add(file_key)
                parquet_files.append(parquet_file)

    if not parquet_files:
        return pd.DataFrame()

    frames = []
    for parquet_file in parquet_files[:6]:
        try:
            frames.append(pd.read_parquet(parquet_file))
        except Exception:
            continue
    if not frames:
        return pd.DataFrame()
    frame = pd.concat(frames, ignore_index=True)
    return _coerce_numeric_columns(frame)


def _coerce_numeric_columns(frame: Any) -> Any:
    import pandas as pd

    if frame is None or getattr(frame, "empty", True):
        return frame
    converted = frame.copy()
    for column in converted.columns:
        if converted[column].dtype != object:
            continue
        numeric = pd.to_numeric(converted[column], errors="coerce")
        if numeric.notna().any() and numeric.notna().sum() >= max(1, int(len(numeric) * 0.5)):
            converted[column] = numeric
    return converted


def build_sheet_dataset_starters(
    sheet_spec: dict[str, Any],
    datasource_catalog: dict[str, Any] | None,
    *,
    sample_rows: int = 5,
) -> dict[str, Any]:
    """Preload sheet datasource frames and compact samples for LLM prompt/codegen."""
    import pandas as pd

    primary = (sheet_spec.get("datasources") or {}).get("primary") or {}
    primary_internal = str(primary.get("name") or "")
    datasets: dict[str, Any] = {}
    for idx, source in enumerate((sheet_spec.get("datasources") or {}).get("all") or []):
        internal_name = str(source.get("name") or "")
        caption = str(source.get("caption") or "")
        if not internal_name:
            continue
        frame = _apply_sheet_level_filters(
            _load_datasource_dataframe(internal_name, datasource_catalog, sheet_spec),
            sheet_spec,
        )
        safe = re.sub(r"[^A-Za-z0-9_]+", "_", internal_name.split(".")[0]).strip("_") or f"ds_{idx}"
        var_name = "data" if internal_name == primary_internal or idx == 0 else f"data_{safe}"
        sample = []
        if not frame.empty:
            sample = compact_value_for_llm_prompt(
                sanitize_for_json(frame.head(sample_rows).to_dict(orient="records"))
            )
        datasets[var_name] = sanitize_for_json(
            {
                "variable_name": var_name,
                "datasource_internal_name": internal_name,
                "datasource_caption": caption,
                "row_count": int(len(frame)),
                "columns": [str(column) for column in frame.columns],
                "sample_rows": sample,
                "load_hint": "Preview/runtime passes this frame as `data` (primary) in render_sheet(...).",
            }
        )
    return sanitize_for_json(
        {
            "primary_variable": "data",
            "datasets": datasets,
        }
    )


def load_sheet_dataset_dict(
    sheet_spec: dict[str, Any],
    datasource_catalog: dict[str, Any] | None,
) -> dict[str, Any]:
    """Load pandas DataFrames for each sheet datasource (sheet filters only)."""
    import pandas as pd

    primary = (sheet_spec.get("datasources") or {}).get("primary") or {}
    primary_internal = str(primary.get("name") or "")
    datasets: dict[str, Any] = {}
    for idx, source in enumerate((sheet_spec.get("datasources") or {}).get("all") or []):
        internal_name = str(source.get("name") or "")
        if not internal_name:
            continue
        frame = _apply_sheet_level_filters(
            _load_datasource_dataframe(internal_name, datasource_catalog, sheet_spec),
            sheet_spec,
        )
        safe = re.sub(r"[^A-Za-z0-9_]+", "_", internal_name.split(".")[0]).strip("_") or f"ds_{idx}"
        var_name = "data" if internal_name == primary_internal or idx == 0 else f"data_{safe}"
        datasets[var_name] = frame
    return datasets


def _apply_sheet_level_filters(frame: Any, sheet_spec: dict[str, Any]) -> Any:
    from sheet_render_spec import field_display_name

    constraints: dict[str, list[str]] = {}
    for flt in (sheet_spec.get("filters") or {}).get("context_filters") or []:
        field = field_display_name(flt.get("field")) or ((flt.get("field") or {}).get("field_name")) or ""
        member = flt.get("applied_member")
        if field and member and str(member) != "All":
            constraints[field] = [str(member)]
    for flt in (sheet_spec.get("filters") or {}).get("sheet_filters") or []:
        field = field_display_name(flt.get("field")) or ((flt.get("field") or {}).get("field_name")) or ""
        if flt.get("exclude_member") and field and field in frame.columns:
            excluded = str(flt.get("exclude_member"))
            frame = frame[frame[field].astype(str) != excluded]
        elif flt.get("applied_member") and field and str(flt.get("applied_member")) != "All":
            constraints[field] = [str(flt.get("applied_member"))]
    for field_name, allowed_values in constraints.items():
        if field_name in frame.columns:
            allowed = {str(value) for value in allowed_values}
            frame = frame[frame[field_name].astype(str).isin(allowed)]
    return frame


def execute_sheet_preview(
    code: str,
    *,
    sheet_spec: dict[str, Any],
    datasource_catalog: dict[str, Any] | None,
    applied_filters: dict[str, list[str]] | None = None,
    applied_parameters: dict[str, Any] | None = None,
    fill_viewport: bool = False,
) -> dict[str, Any]:
    code = _strip_code_fences(code)
    if not code.strip():
        return {"html": "", "error": "No generated code to preview."}

    from sheet_render_spec import resolve_sheet_viewport, wrap_sheet_preview_html, is_fit_width_view

    viewport = resolve_sheet_viewport(sheet_spec)
    viewport_width = int(viewport.get("width_px") or 0)
    viewport_height = int(viewport.get("height_px") or 0)
    fill_viewport = (
        viewport_width > 0
        and (is_fit_width_view(sheet_spec) or viewport_height > 0)
    )

    normalized_filters = RenderFilters(
        normalize_render_filters(
            sheet_spec,
            applied_filters,
            dashboard_name=str(sheet_spec.get("dashboard_name") or ""),
        )
    )
    datasets = load_sheet_dataset_dict(sheet_spec, datasource_catalog)
    data = datasets.get("data")
    if data is None and datasets:
        data = next(iter(datasets.values()))
    if data is None:
        import pandas as pd

        data = pd.DataFrame()
    st_capture = _StreamlitCapture(
        fill_viewport=fill_viewport,
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        sheet_spec=sheet_spec,
    )
    namespace = _build_preview_namespace(
        data=data,
        datasets=datasets,
        sheet_spec=sheet_spec,
        applied_filters=normalized_filters,
        applied_parameters=applied_parameters,
        st_capture=st_capture,
    )
    saved_modules = _install_streamlit_capture(st_capture)
    try:
        exec(compile(code, "<generated_sheet_code>", "exec"), namespace)
    except Exception as exc:
        return {"html": "", "error": f"Code execution failed: {exc}"}
    finally:
        _restore_streamlit_modules(saved_modules)

    result_html = ""
    render_fn = _find_render_callable(namespace, sheet_spec.get("sheet_name"))
    if render_fn is not None:
        try:
            result_html = _invoke_render_callable(
                render_fn,
                data=data,
                applied_filters=normalized_filters,
                applied_parameters=applied_parameters,
                st_capture=st_capture,
                sheet_spec=sheet_spec,
            )
        except Exception as exc:
            return {"html": "", "error": f"Render function failed: {exc}"}
    elif isinstance(namespace.get("html"), str) and namespace["html"].strip():
        result_html = namespace["html"]

    captured = st_capture.as_html()
    if captured:
        result_html = captured if not result_html else result_html + captured

    if not result_html.strip():
        result_html = _collect_figure_html(namespace)

    if not result_html.strip():
        if data.empty:
            return {"html": "", "error": "Preview produced no chart output and datasource preview is empty."}
        return {
            "html": "",
            "error": (
                "Preview produced no chart output. Generated code should call "
                "`(container or st).plotly_chart(fig, use_container_width=True)` inside `render_sheet(...)`."
            ),
        }

    zoom = {}
    for placement in sheet_spec.get("dashboard_placements") or []:
        zoom = (placement.get("zoom") or {})
        if zoom:
            break
    wrapped = wrap_sheet_preview_html(result_html, sheet_spec)
    return {"html": wrapped, "error": None, "viewport": viewport}


def execute_sheet_preview_with_repair(
    code: str,
    *,
    sheet_spec: dict[str, Any],
    datasource_catalog: dict[str, Any] | None,
    applied_filters: dict[str, list[str]] | None = None,
    applied_parameters: dict[str, Any] | None = None,
    fill_viewport: bool = False,
    max_repairs: int = 1,
    env_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run preview; on failure invoke repair agent and retry up to max_repairs times."""
    from sheet_inspect_agents import repair_code_from_preview_error

    current_code = _strip_code_fences(code)
    preview = execute_sheet_preview(
        current_code,
        sheet_spec=sheet_spec,
        datasource_catalog=datasource_catalog,
        applied_filters=applied_filters,
        applied_parameters=applied_parameters,
        fill_viewport=fill_viewport,
    )
    repair_attempts = 0
    agent_notes: list[str] = []

    while preview.get("error") and current_code and repair_attempts < max_repairs:
        agent_notes.append(f"Preview failed: {preview['error']}")
        repaired = repair_code_from_preview_error(
            error_message=str(preview.get("error") or ""),
            code=current_code,
            sheet_spec=sheet_spec,
            env_path=env_path,
        )
        if not repaired or repaired.strip() == current_code.strip():
            agent_notes.append("Repair agent could not produce a new fix.")
            break
        repair_attempts += 1
        current_code = _strip_code_fences(repaired)
        agent_notes.append(f"Repair agent attempt {repair_attempts}: regenerating view.")
        preview = execute_sheet_preview(
            current_code,
            sheet_spec=sheet_spec,
            datasource_catalog=datasource_catalog,
            applied_filters=applied_filters,
            applied_parameters=applied_parameters,
            fill_viewport=fill_viewport,
        )

    result = dict(preview)
    result["generated_code"] = current_code if current_code else code
    result["repair_attempts"] = repair_attempts
    result["agent_notes"] = agent_notes
    if repair_attempts and not preview.get("error"):
        result["agent_note"] = f"Repair agent fixed the view after {repair_attempts} attempt(s)."
    elif repair_attempts and preview.get("error"):
        result["agent_note"] = (
            f"Repair agent tried {repair_attempts} time(s); preview still failing."
        )
    return result


def refine_sheet_code_via_zllama(
    *,
    sheet_spec: dict[str, Any],
    current_code: str,
    feedback: str,
    env_path: str | Path | None = None,
) -> tuple[str, str | None]:
    from sheet_inspect_agents import build_priority_refine_prompt, interpret_refine_directive
    from sheet_render_spec import STUDIO_RENDER_FUNCTION_CONTRACT, generate_sheet_code_via_zllama

    compact_directive = interpret_refine_directive(
        feedback,
        sheet_spec=sheet_spec,
        current_code=current_code,
        env_path=env_path,
    )
    prompt = build_priority_refine_prompt(
        compact_directive=compact_directive or feedback.strip(),
        current_code=current_code,
        sheet_spec=sheet_spec,
        contract=STUDIO_RENDER_FUNCTION_CONTRACT,
    )
    code = generate_sheet_code_via_zllama(prompt, env_path=env_path)
    return code, compact_directive


def accept_sheet_view(
    *,
    workbook_dir: Path,
    stem: str,
    dashboard_name: str,
    sheet_name: str,
    code: str,
) -> dict[str, Any]:
    code = _strip_code_fences(code)
    session_key = sheet_session_key(dashboard_name, sheet_name)
    artifact_root = _primary_workbook_root(workbook_dir)
    code_root = artifact_root / f"{stem}_accepted_sheet_views"
    dashboard_dir = code_root / safe_sheet_filename(dashboard_name)
    dashboard_dir.mkdir(parents=True, exist_ok=True)
    code_path = dashboard_dir / f"{safe_sheet_filename(sheet_name)}.py"
    code_path.write_text(code, encoding="utf-8")

    registry = load_accepted_registry(workbook_dir, stem)
    views = registry.setdefault("views", {})
    entry = {
        "dashboard_name": dashboard_name,
        "sheet_name": sheet_name,
        "code_path": str(code_path),
        "accepted_at": datetime.now(timezone.utc).isoformat(),
    }
    views[session_key] = entry
    save_accepted_registry(workbook_dir, stem, registry)
    return entry


def render_accepted_sheet_html(
    *,
    dashboard_name: str,
    sheet_name: str,
    workbook_dir: Path,
    stem: str,
    datasource_catalog: dict[str, Any] | None,
    applied_filters: dict[str, list[str]] | None = None,
    applied_parameters: dict[str, Any] | None = None,
    combined_dashboards: list[dict[str, Any]] | None = None,
) -> str | None:
    registry = load_accepted_registry(workbook_dir, stem)
    session_key = sheet_session_key(dashboard_name, sheet_name)
    entry = (registry.get("views") or {}).get(session_key)
    if not entry:
        return None
    code_path = Path(entry.get("code_path") or "")
    if not code_path.exists():
        return None
    package = load_sheet_render_package(workbook_dir, stem)
    sheet_spec = get_sheet_spec(package, sheet_name)
    if sheet_spec is None:
        return None
    combined = combined_dashboards
    worksheets: list[dict[str, Any]] = []
    if combined is None:
        combined_path = resolve_workbook_artifact(workbook_dir, stem, "combined_dashboards.json")
        if combined_path is not None:
            combined = json.loads(combined_path.read_text(encoding="utf-8"))
    worksheets_path = resolve_workbook_artifact(workbook_dir, stem, "worksheets_parsed.json")
    if worksheets_path is not None:
        worksheets = json.loads(worksheets_path.read_text(encoding="utf-8"))
    from sheet_render_spec import enrich_sheet_spec_for_inspect

    enriched_spec = enrich_sheet_spec_for_inspect(
        sheet_spec,
        dashboard_name=dashboard_name,
        sheet_name=sheet_name,
        datasource_catalog=datasource_catalog,
        combined_dashboards=combined or [],
        worksheets_parsed=worksheets,
        workbook_dir=workbook_dir,
        stem=stem,
    )
    preview = execute_sheet_preview(
        code_path.read_text(encoding="utf-8"),
        sheet_spec=enriched_spec,
        datasource_catalog=datasource_catalog,
        applied_filters=applied_filters,
        applied_parameters=applied_parameters,
    )
    if preview.get("error"):
        return f"<div class='sheet-render-error'>{html.escape(str(preview['error']))}</div>"
    return str(preview.get("html") or "")

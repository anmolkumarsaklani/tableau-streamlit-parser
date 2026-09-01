"""Multi-agent helpers for Inspect Sheets: intent interpretation and preview error repair."""

from __future__ import annotations

import re
import textwrap
from pathlib import Path
from typing import Any

from json_utils import dumps_json_safe, sanitize_for_json


def _strip_llm_fences(text: str) -> str:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:markdown|md|text|python)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _chat_zllama(
    *,
    user_prompt: str,
    system_prompt: str,
    env_path: str | Path | None = None,
    temperature: float = 0.0,
) -> str:
    from sheet_render_spec import load_zllama_settings

    settings = load_zllama_settings(env_path)
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise RuntimeError("Install the openai package to use ZLLAMA agents.") from exc

    client = OpenAI(api_key=settings["api_key"], base_url=settings["base_url"])
    response = client.chat.completions.create(
        model=settings["model_name"],
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=temperature,
    )
    return _strip_llm_fences(str(response.choices[0].message.content or ""))


def compact_sheet_reference(sheet_spec: dict[str, Any]) -> dict[str, Any]:
    """Minimal sheet context for agents — not the full parser metadata blob."""
    starters = (sheet_spec.get("dataset_starters") or {}).get("datasets") or {}
    primary = starters.get("data") or next(iter(starters.values()), {})
    filter_bindings = []
    for binding in (
        sheet_spec.get("active_dashboard_filter_bindings")
        or sheet_spec.get("dashboard_filter_bindings")
        or []
    )[:12]:
        filter_bindings.append(
            {
                "field_name": binding.get("field_name"),
                "display_name": binding.get("display_name"),
            }
        )
    placement = sheet_spec.get("active_placement") or {}
    zoom = (placement.get("zoom") or {})
    viewport = sheet_spec.get("viewport") or {}
    return sanitize_for_json(
        {
            "sheet_name": sheet_spec.get("sheet_name"),
            "dashboard_name": sheet_spec.get("dashboard_name"),
            "chart_type_hint": sheet_spec.get("chart_type"),
            "preview_columns": (primary.get("columns") or [])[:24],
            "sample_rows": (primary.get("sample_rows") or [])[:2],
            "filter_bindings": filter_bindings,
            "viewport": viewport,
            "zoom": {
                "type": zoom.get("type"),
                "zoom_mode": viewport.get("zoom_mode"),
                "width_px": viewport.get("width_px"),
                "height_px": viewport.get("height_px"),
                "scroll_vertical": viewport.get("scroll_vertical"),
            },
        }
    )


def interpret_view_directive(
    user_text: str,
    *,
    sheet_spec: dict[str, Any],
    env_path: str | Path | None = None,
) -> str | None:
    """Agent 1: compress a view description into prioritized chart directives."""
    text = str(user_text or "").strip()
    if not text:
        return None
    sheet_ref = compact_sheet_reference(sheet_spec)
    user_prompt = textwrap.dedent(
        f"""
        Sheet context (for disambiguation only — do not repeat as field lists):
        {dumps_json_safe(sheet_ref, indent=2)}

        User view description:
        {text}

        Output compact actionable directives for a Python render_sheet() code generator.
        Cover chart type, series/marks, axes, colors, labels, legend, viewport fill (minimal margins),
        and any filter behavior the user implied.
        Use 3-12 bullet points. No code fences. No workbook metadata dumps.
        """
    ).strip()
    system_prompt = (
        "You interpret user intent for Tableau-to-Streamlit chart views. "
        "Output only concise bullet directives that override ambiguous parser metadata."
    )
    result = _chat_zllama(user_prompt=user_prompt, system_prompt=system_prompt, env_path=env_path)
    return result or text


def interpret_refine_directive(
    user_text: str,
    *,
    sheet_spec: dict[str, Any],
    current_code: str,
    env_path: str | Path | None = None,
) -> str | None:
    """Agent 1: compress refine feedback into prioritized change directives."""
    text = str(user_text or "").strip()
    if not text:
        return None
    sheet_ref = compact_sheet_reference(sheet_spec)
    code_snippet = str(current_code or "").strip()
    if len(code_snippet) > 4000:
        code_snippet = code_snippet[:4000] + "\n# ... truncated ..."
    user_prompt = textwrap.dedent(
        f"""
        Sheet context:
        {dumps_json_safe(sheet_ref, indent=2)}

        Current render_sheet code (reference):
        {code_snippet}

        User refinement feedback:
        {text}

        Output compact prioritized change instructions for revising the code.
        Use 3-10 bullet points. No code fences.
        """
    ).strip()
    system_prompt = (
        "You interpret chart refinement feedback for Streamlit render_sheet code. "
        "Output only concise change directives that take priority over workbook metadata."
    )
    result = _chat_zllama(user_prompt=user_prompt, system_prompt=system_prompt, env_path=env_path)
    return result or text


def build_priority_codegen_prompt(
    *,
    compact_directive: str | None,
    technical_prompt: str,
) -> str:
    """Build codegen user prompt with interpreted directives above workbook metadata."""
    from sheet_render_spec import STUDIO_RENDER_FUNCTION_CONTRACT

    sections: list[str] = []
    directive = str(compact_directive or "").strip()
    if directive:
        sections.append(
            textwrap.dedent(
                f"""
                ## PRIMARY USER DIRECTIVES (highest priority)
                These override any conflicting workbook metadata or prompt sections below.
                {directive}
                """
            ).strip()
        )
    sections.append(STUDIO_RENDER_FUNCTION_CONTRACT)
    tech = str(technical_prompt or "").strip()
    if tech:
        sections.append(
            textwrap.dedent(
                f"""
                ## Workbook technical reference (defer to PRIMARY directives on conflict)
                {tech}
                """
            ).strip()
        )
    return "\n\n---\n\n".join(sections)


def build_priority_refine_prompt(
    *,
    compact_directive: str,
    current_code: str,
    sheet_spec: dict[str, Any],
    contract: str,
) -> str:
    """Build refine prompt with interpreted feedback prioritized over full sheet spec."""
    sheet_ref = compact_sheet_reference(sheet_spec)
    code = _strip_llm_fences(current_code)
    return textwrap.dedent(
        f"""
        Revise the Streamlit worksheet render code.

        ## PRIMARY refinement directives (highest priority — override metadata below)
        {compact_directive.strip()}

        ## Mandatory integration contract
        {contract.strip()}

        ## Minimal sheet reference (do not expand beyond this)
        {dumps_json_safe(sheet_ref, indent=2)}

        Notes:
        - Use parquet column names from preview_columns.
        - Prefer apply_field_filters(df, filters) when available.
        - Skip only filter sentinel __ALL_VALUES__; literal dataset value All is valid.
        - Fill viewpoint slot: margin=dict(l=0,r=0,t=0,b=0), autosize=True, displayModeBar=False.

        Current generated code:
        {code}

        Requirements:
        - Keep render_sheet(container, data, filters, parameters, st, sheet_spec).
        - Output only Python code.
        """
    ).strip()


def repair_code_from_preview_error(
    *,
    error_message: str,
    code: str,
    sheet_spec: dict[str, Any],
    env_path: str | Path | None = None,
) -> str | None:
    """Agent 2: fix code that failed Live sheet preview execution/render."""
    error_text = str(error_message or "").strip()
    current_code = _strip_llm_fences(code)
    if not error_text or not current_code:
        return None

    from sheet_render_spec import STUDIO_RENDER_FUNCTION_CONTRACT

    sheet_ref = compact_sheet_reference(sheet_spec)
    user_prompt = textwrap.dedent(
        f"""
        Live sheet preview failed.

        Error:
        {error_text}

        Minimal sheet reference:
        {dumps_json_safe(sheet_ref, indent=2)}

        {STUDIO_RENDER_FUNCTION_CONTRACT}

        Broken code:
        {current_code}

        Fix the code so preview succeeds. Output only corrected Python.
        """
    ).strip()
    system_prompt = (
        "You repair broken Streamlit render_sheet functions for embedded dashboard viewpoints. "
        "Fix the specific error while preserving user chart intent. Output only Python code."
    )
    repaired = _chat_zllama(user_prompt=user_prompt, system_prompt=system_prompt, env_path=env_path)
    return repaired or None

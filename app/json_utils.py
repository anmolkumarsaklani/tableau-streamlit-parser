"""JSON-safe serialization helpers."""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any


def sanitize_for_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): sanitize_for_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [sanitize_for_json(item) for item in value]
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        if value.is_nan() or value.is_infinite():
            return None
        return float(value)
    try:
        import pandas as pd

        if pd.isna(value):
            return None
    except Exception:
        pass
    try:
        import numpy as np

        if isinstance(value, (np.floating, np.integer)):
            converted = value.item()
            if isinstance(converted, float) and (math.isnan(converted) or math.isinf(converted)):
                return None
            return converted
        if isinstance(value, np.ndarray):
            return sanitize_for_json(value.tolist())
    except Exception:
        pass
    return str(value)


def dumps_json_safe(payload: Any, **kwargs: Any) -> str:
    sanitized = sanitize_for_json(payload)
    return json.dumps(sanitized, ensure_ascii=False, **kwargs)


def compact_value_for_llm_prompt(value: Any, *, max_str_len: int = 80) -> Any:
    """Shorten long string cell values before sending sheet samples to an LLM."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= max_str_len:
            return value
        return f"<string, {len(value)} chars>"
    if isinstance(value, (list, tuple)):
        return [compact_value_for_llm_prompt(item, max_str_len=max_str_len) for item in value]
    if isinstance(value, dict):
        return {
            str(key): compact_value_for_llm_prompt(item, max_str_len=max_str_len)
            for key, item in value.items()
        }
    text = str(value)
    if len(text) <= max_str_len:
        return text
    return f"<{type(value).__name__}, {len(text)} chars>"


# Dashboard filter sentinel: means "do not apply a row filter" (show all values).
# Distinct from a literal dataset member whose value happens to be "All".
DASHBOARD_FILTER_ALL_VALUES = "__ALL_VALUES__"
DASHBOARD_FILTER_ALL_VALUES_LABEL = "(All values)"


def is_dashboard_filter_no_op(value: Any) -> bool:
    """Return True when a filter selection means no pandas row filter should run."""
    if value is None:
        return True
    if isinstance(value, (list, tuple, set)):
        cleaned = [item for item in value if item is not None and str(item).strip()]
        if not cleaned:
            return True
        if len(cleaned) == 1:
            return is_dashboard_filter_no_op(cleaned[0])
        return False
    text = str(value).strip()
    return text in {"", DASHBOARD_FILTER_ALL_VALUES}


def tableau_wildcard_member(filter_values: list[str] | None) -> str | None:
    """Tableau often uses a literal 'All' member as the show-everything wildcard in filter lists."""
    values = [str(value) for value in (filter_values or []) if value is not None]
    return "All" if "All" in values else None


def dashboard_filter_option_label(value: Any) -> str:
    if is_dashboard_filter_no_op(value):
        return DASHBOARD_FILTER_ALL_VALUES_LABEL
    return str(value)


def normalize_dashboard_filter_applied_values(
    applied_values: list[str] | None,
    filter_values: list[str],
    *,
    render_as: str,
) -> list[str]:
    """Collapse multiselect 'everything selected' and legacy wildcards to the no-op sentinel."""
    cleaned = [str(value) for value in (applied_values or []) if value is not None and str(value).strip()]
    if not cleaned:
        return [DASHBOARD_FILTER_ALL_VALUES]
    if render_as == "multiselect" and filter_values:
        selected = {str(value) for value in cleaned}
        available = {str(value) for value in filter_values}
        if selected >= available:
            return [DASHBOARD_FILTER_ALL_VALUES]
    if len(cleaned) == 1 and cleaned[0] == "All" and "All" not in filter_values:
        return [DASHBOARD_FILTER_ALL_VALUES]
    return cleaned


def dropdown_filter_ui_values(filter_values: list[str]) -> list[str]:
    """Prepend the no-op sentinel for single-select dashboard filter dropdowns."""
    values = [str(value) for value in filter_values if value is not None and str(value).strip()]
    if values and values[0] == DASHBOARD_FILTER_ALL_VALUES:
        return values
    return [DASHBOARD_FILTER_ALL_VALUES, *values]

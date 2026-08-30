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

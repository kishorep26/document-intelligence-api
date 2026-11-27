"""Field-level scoring of an extraction against ground truth."""

from __future__ import annotations

import re
from typing import Any

LIST_KEYS = {"line_items": "amount", "transactions": "amount", "fields": "value"}


def _norm(v: Any) -> Any:
    if isinstance(v, str):
        s = re.sub(r"\s+", " ", v).strip().casefold()
        return s.replace(" ", "") if re.fullmatch(r"[\d ]+", s) else s
    return v


def value_match(pred: Any, truth: Any) -> bool:
    if truth is None:
        return pred in (None, "")
    if isinstance(truth, int | float) and isinstance(pred, int | float):
        return abs(float(pred) - float(truth)) <= 0.01
    return bool(_norm(pred) == _norm(truth))


def list_score(pred: list[dict[str, Any]] | None, truth: list[dict[str, Any]], key: str) -> float:
    """Order-insensitive match on the list's key field; penalises extra and missing rows."""
    if not truth:
        return 1.0 if not pred else 0.0
    remaining = list(pred or [])
    hits = 0
    for t in truth:
        for i, p in enumerate(remaining):
            if value_match(p.get(key), t.get(key)):
                hits += 1
                remaining.pop(i)
                break
    return hits / max(len(truth), len(pred or []))


def score_fields(pred: dict[str, Any], truth: dict[str, Any]) -> dict[str, float]:
    """Per-field score in [0, 1]. Every ground-truth field counts, including nulls."""
    out: dict[str, float] = {}
    for k, t in truth.items():
        p = pred.get(k)
        if k in LIST_KEYS:
            out[k] = list_score(p, t, LIST_KEYS[k])
        else:
            out[k] = 1.0 if value_match(p, t) else 0.0
    return out

"""Explainable confidence scoring.

The score is a weighted mean of four observable signals rather than a single opaque number
from the model, so a reviewer (or a dashboard) can see *why* a document was routed:

* classification - classifier confidence in the doc type (1.0 when the caller supplied it)
* coverage       - fraction of the doc type's required fields that are present
* certainty      - 1 - (fields the model flagged as uncertain / fields present)
* validation     - 1.0 minus 0.25 per business-rule error and 0.05 per warning

Any business-rule *error* routes to review regardless of the score.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from docai.pipeline.validators import ValidationIssue
from docai.schemas.documents import REQUIRED_FIELDS, DocType

WEIGHTS = {"classification": 0.2, "coverage": 0.3, "certainty": 0.2, "validation": 0.3}


class ConfidenceReport(BaseModel):
    score: float
    components: dict[str, float]
    needs_review: bool
    reasons: list[str]


def _present(value: Any) -> bool:
    return value not in (None, "", [])


def score(
    doc_type: DocType,
    data: dict[str, Any],
    classification_confidence: float,
    uncertain_fields: list[str],
    issues: list[ValidationIssue],
    threshold: float,
) -> ConfidenceReport:
    required = REQUIRED_FIELDS[doc_type]
    coverage = sum(_present(data.get(f)) for f in required) / len(required)
    present = [k for k, v in data.items() if _present(v)]
    flagged = {f for f in uncertain_fields if f in data}
    certainty = 1.0 - (len(flagged) / len(present)) if present else 0.0
    errors = sum(i.severity == "error" for i in issues)
    warnings = sum(i.severity == "warning" for i in issues)
    validation = max(0.0, 1.0 - 0.25 * errors - 0.05 * warnings)
    components = {
        "classification": round(max(0.0, min(1.0, classification_confidence)), 4),
        "coverage": round(coverage, 4),
        "certainty": round(max(0.0, certainty), 4),
        "validation": round(validation, 4),
    }
    total = round(sum(WEIGHTS[k] * v for k, v in components.items()), 4)

    reasons: list[str] = []
    if total < threshold:
        reasons.append(f"score {total:.2f} below threshold {threshold:.2f}")
    if errors:
        reasons.append(f"{errors} business-rule error(s)")
    if flagged:
        reasons.append(f"model flagged uncertain: {', '.join(sorted(flagged))}")
    needs_review = total < threshold or errors > 0
    return ConfidenceReport(
        score=total, components=components, needs_review=needs_review, reasons=reasons
    )

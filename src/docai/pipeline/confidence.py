"""Explainable confidence heuristic.

The score is a hand-weighted mean of four observable signals rather than a single opaque
number from the model, so a reviewer (or a dashboard) can see *why* a document was routed.
It is a heuristic, not a calibrated probability: the weights and threshold have not been
fitted to labelled data (the eval report shows how routing lines up with accuracy).

* classification - classifier confidence in the doc type (1.0 when the caller supplied it)
* coverage       - fraction of the doc type's required fields that are present
* certainty      - 1 - (fields the model flagged as uncertain / fields present)
* validation     - 1.0 minus 0.25 per business-rule error and 0.05 per warning

Hard rules route to review regardless of the score: any business-rule *error*, and any
*critical* field (required for the doc type, or a money field) that the model flagged as
uncertain.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel

from docai.pipeline.validators import ValidationIssue
from docai.schemas.documents import MONEY_FIELDS, REQUIRED_FIELDS, DocType

WEIGHTS = {"classification": 0.2, "coverage": 0.3, "certainty": 0.2, "validation": 0.3}


class ConfidenceReport(BaseModel):
    score: float
    components: dict[str, float]
    needs_review: bool
    reasons: list[str]


def top_level(path: str) -> str:
    return re.split(r"[.\[]", path.strip(), maxsplit=1)[0]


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
    # Models may flag nested paths ("line_items[0].amount"); count them against the
    # top-level field they belong to.
    flagged = {top_level(f) for f in uncertain_fields} & set(data)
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

    critical = flagged & (set(REQUIRED_FIELDS[doc_type]) | MONEY_FIELDS)
    reasons: list[str] = []
    if critical:
        reasons.append(f"uncertain critical field(s): {', '.join(sorted(critical))}")
    if total < threshold:
        reasons.append(f"score {total:.2f} below threshold {threshold:.2f}")
    if errors:
        reasons.append(f"{errors} business-rule error(s)")
    if flagged:
        reasons.append(f"model flagged uncertain: {', '.join(sorted(flagged))}")
    needs_review = total < threshold or errors > 0 or bool(critical)
    return ConfidenceReport(
        score=total, components=components, needs_review=needs_review, reasons=reasons
    )

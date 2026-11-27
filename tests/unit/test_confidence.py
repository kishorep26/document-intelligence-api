from __future__ import annotations

from docai.pipeline.confidence import score
from docai.pipeline.validators import ValidationIssue
from docai.schemas.documents import DocType

FULL = {"invoice_number": "1", "invoice_date": "2026-01-01", "vendor_name": "V", "total": 1.0}


def test_perfect_extraction_scores_one() -> None:
    r = score(DocType.invoice, FULL, 1.0, [], [], 0.8)
    assert r.score == 1.0
    assert not r.needs_review


def test_missing_fields_and_uncertainty_lower_score() -> None:
    partial = {**FULL, "total": None}
    r = score(DocType.invoice, partial, 0.9, ["vendor_name"], [], 0.8)
    assert r.components["coverage"] == 0.75
    assert r.components["certainty"] < 1
    assert r.score < 0.95
    assert any("uncertain" in reason for reason in r.reasons)


def test_any_error_forces_review_even_with_high_score() -> None:
    issue = ValidationIssue(rule="totals_add_up", severity="error", message="x")
    r = score(DocType.invoice, FULL, 1.0, [], [issue], 0.5)
    assert r.score >= 0.5
    assert r.needs_review


def test_warnings_only_penalise_slightly() -> None:
    w = ValidationIssue(rule="not_expired", severity="warning", message="x")
    r = score(DocType.invoice, FULL, 1.0, [], [w], 0.8)
    assert r.components["validation"] == 0.95
    assert not r.needs_review

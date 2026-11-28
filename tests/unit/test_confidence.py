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


def test_uncertain_critical_field_forces_review() -> None:
    """Regression: a clean invoice whose total the model flagged as uncertain auto-completed."""
    data = {**FULL, "tax": 0.0, "subtotal": 1.0}
    r = score(DocType.invoice, data, 1.0, ["total"], [], 0.8)
    assert r.score > 0.8
    assert r.needs_review
    assert any("critical" in reason for reason in r.reasons)
    r = score(DocType.invoice, data, 1.0, ["customer_name"], [], 0.8)
    assert not r.needs_review  # non-critical uncertainty only lowers the score


def test_nested_uncertain_paths_count_against_their_top_level_field() -> None:
    data = {**FULL, "line_items": [{"description": "a", "amount": 1.0}]}
    r = score(DocType.invoice, data, 1.0, ["line_items[0].amount"], [], 0.8)
    assert r.needs_review  # line_items is a money field
    assert r.components["certainty"] < 1.0

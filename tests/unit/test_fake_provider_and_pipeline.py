from __future__ import annotations

from typing import Any

from evals.scoring import score_fields

from docai.llm.fake import FakeProvider
from docai.pipeline.service import run_pipeline
from docai.schemas.documents import DocType


async def test_pdf_invoice_end_to_end(dataset: dict[str, Any]) -> None:
    s = dataset["invoice_01"]
    out = await run_pipeline(FakeProvider(), s.render(), s.filename)
    assert out.doc_type == DocType.invoice
    assert out.issues == []
    assert not out.confidence.needs_review
    assert all(v == 1.0 for v in score_fields(out.result["data"], s.truth).values())
    assert set(out.result["timings_ms"]) == {"prepare", "classify", "extract", "validate"}


async def test_planted_errors_route_to_review(dataset: dict[str, Any]) -> None:
    for sid, rule in (("invoice_05", "totals_add_up"), ("id_card_04", "aadhaar_checksum")):
        s = dataset[sid]
        out = await run_pipeline(FakeProvider(), s.render(), s.filename)
        assert out.confidence.needs_review, sid
        assert rule in {i.rule for i in out.issues}


async def test_image_without_text_layer_goes_to_review(dataset: dict[str, Any]) -> None:
    s = dataset["receipt_02"]
    out = await run_pipeline(FakeProvider(), s.render(), s.filename)
    assert out.confidence.needs_review
    assert out.result["notes"]


async def test_doc_type_hint_skips_classification(dataset: dict[str, Any]) -> None:
    s = dataset["receipt_01"]
    out = await run_pipeline(FakeProvider(), s.render(), s.filename, doc_type_hint=DocType.receipt)
    assert out.result["classification"]["reason"] == "provided by caller"


def test_scoring_partial_credit() -> None:
    truth = {
        "a": "INV-1",
        "n": 10.0,
        "items": None,
        "line_items": [{"amount": 1.0}, {"amount": 2.0}],
    }
    pred = {"a": " inv-1 ", "n": 10.004, "items": "", "line_items": [{"amount": 2.0}]}
    assert score_fields(pred, truth) == {"a": 1.0, "n": 1.0, "items": 1.0, "line_items": 0.5}

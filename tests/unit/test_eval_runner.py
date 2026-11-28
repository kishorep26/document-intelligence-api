from __future__ import annotations

from typing import Any

import pytest
from evals import run_eval

from docai.llm.base import LLMRefusal
from docai.llm.fake import FakeProvider


class FailsOnInvoices(FakeProvider):
    async def extract(self, doc: Any, doc_type: Any) -> Any:
        if doc_type.value == "invoice":
            raise LLMRefusal("declined")
        return await super().extract(doc, doc_type)


async def test_errored_documents_count_as_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_eval, "build_provider", lambda settings: FailsOnInvoices())
    result = await run_eval.evaluate("fake", concurrency=2, limit=None)
    s = result["summary"]
    assert s["errors"] == 3  # the three PDF invoices (PNG invoices are not classified as such)
    assert s["documents"] == 18
    # The two planted errors: the invoice errored (not caught); the ID card is caught.
    assert s["planted_errors_caught"] == "1/2"
    assert s["field_accuracy_by_type"]["invoice"] == 0.0

"""Deterministic, offline provider for tests and no-API-key demo mode.

It is *not* a model. It classifies by keywords and extracts with label regexes over the
PDF text layer only (it has no OCR, so images come back nearly empty and land in the
review queue). It doubles as the rule-based baseline in the eval report, which makes the
value the LLM adds measurable rather than asserted.
"""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Any

from docai.llm.base import ClassifyResult, Extraction, ExtractResult, Usage
from docai.pipeline.preprocess import PreparedDocument
from docai.schemas.documents import REQUIRED_FIELDS, SCHEMAS, Classification, DocType

_KEYWORDS: list[tuple[DocType, tuple[str, ...]]] = [
    (DocType.bank_statement, ("statement period", "opening balance", "account statement")),
    (DocType.invoice, ("invoice",)),
    (DocType.receipt, ("receipt", "thank you for shopping", "cashier")),
    (DocType.id_card, ("identity card", "date of birth", "permanent account number")),
]
_NUM = r"-?[\d,]+(?:\.\d+)?"


def _money(s: str | None) -> float | None:
    if s is None:
        return None
    try:
        return float(s.replace(",", "").replace("$", "").strip())
    except ValueError:
        return None


def _date(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None  # ambiguous numeric formats (03/04/2026) are deliberately not guessed


def _label(text: str, *labels: str) -> str | None:
    for label in labels:
        m = re.search(rf"^\s*{label}\s*[:#]?\s*(.+?)\s*$", text, re.IGNORECASE | re.MULTILINE)
        if m:
            return m.group(1).strip()
    return None


def _amount(text: str, *labels: str) -> float | None:
    for label in labels:
        pattern = rf"^\s*{label}\b[^\n:]*:\s*[$]?\s*({_NUM})"
        m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        if m:
            return _money(m.group(1))
    return None


def _line_after(text: str, label: str) -> str | None:
    """The line following a "Label: value" line (e.g. the address under "From: <vendor>")."""
    lines = [ln.strip() for ln in text.splitlines()]
    for i, ln in enumerate(lines[:-1]):
        if (
            re.match(rf"{label}\s*:", ln, re.IGNORECASE)
            and lines[i + 1]
            and ":" not in lines[i + 1]
        ):
            return lines[i + 1]
    return None


def _currency(text: str) -> str | None:
    m = re.search(r"\b(USD|EUR|GBP|INR|CAD|AUD)\b", text)
    if m:
        return m.group(1)
    for sym, code in (("$", "USD"), ("€", "EUR"), ("£", "GBP"), ("₹", "INR")):
        if sym in text:
            return code
    return None


_LINE = re.compile(rf"^\s*(.+?)\s+(\d+)\s*x\s*\$?({_NUM})\s+\$?({_NUM})\s*$", re.MULTILINE)


def _line_items(text: str) -> list[dict[str, Any]]:
    return [
        {
            "description": m.group(1).strip(),
            "quantity": float(m.group(2)),
            "unit_price": _money(m.group(3)),
            "amount": _money(m.group(4)) or 0.0,
        }
        for m in _LINE.finditer(text)
    ]


def _id_type(t: str) -> str:
    if "aadhaar" in t:
        return "aadhaar"
    if "permanent account number" in t:
        return "pan"
    if "motor vehicles" in t or "driver" in t:
        return "drivers_license"
    return "national_id"


def _empty(doc_type: DocType) -> dict[str, Any]:
    if doc_type == DocType.id_card:
        return SCHEMAS[doc_type](id_type="other").model_dump()
    return SCHEMAS[doc_type]().model_dump()


def _extract(doc_type: DocType, t: str) -> dict[str, Any]:
    if doc_type == DocType.invoice:
        return {
            "invoice_number": _label(t, "invoice (?:no|number)"),
            "invoice_date": _date(_label(t, "invoice date", "date")),
            "due_date": _date(_label(t, "due date", "payment due")),
            "vendor_name": _label(t, "from", "vendor", "seller"),
            "vendor_address": _line_after(t, "from"),
            "customer_name": _label(t, "bill to", "customer"),
            "currency": _currency(t),
            "line_items": _line_items(t),
            "subtotal": _amount(t, "subtotal"),
            "tax": _amount(t, "tax", "vat", "gst"),
            "total": _amount(t, "total due", "amount due", "total"),
        }
    if doc_type == DocType.receipt:
        return {
            "merchant_name": next((ln.strip() for ln in t.splitlines() if ln.strip()), None),
            "transaction_date": _date(_label(t, "date")),
            "transaction_time": _label(t, "time"),
            "currency": _currency(t),
            "line_items": _line_items(t),
            "subtotal": _amount(t, "subtotal"),
            "tax": _amount(t, "tax"),
            "tip": _amount(t, "tip"),
            "total": _amount(t, "total"),
            "payment_method": (_label(t, "paid by", "payment") or "").lower() or None,
        }
    if doc_type == DocType.bank_statement:
        txns = []
        row = re.compile(rf"^(\d{{4}}-\d{{2}}-\d{{2}})\s+(.+?)\s+({_NUM})\s+({_NUM})\s*$", re.M)
        for m in row.finditer(t):
            txns.append(
                {
                    "date": m.group(1),
                    "description": m.group(2).strip(),
                    "amount": _money(m.group(3)) or 0.0,
                    "balance": _money(m.group(4)),
                }
            )
        period = re.search(r"(\d{4}-\d{2}-\d{2})\s*(?:to|-)\s*(\d{4}-\d{2}-\d{2})", t)
        acct = _label(t, "account (?:no|number)")
        return {
            "bank_name": next((ln.strip() for ln in t.splitlines() if ln.strip()), None),
            "account_holder": _label(t, "account holder", "name"),
            "account_number_last4": acct[-4:] if acct else None,
            "currency": _currency(t),
            "period_start": period.group(1) if period else None,
            "period_end": period.group(2) if period else None,
            "opening_balance": _amount(t, "opening balance"),
            "closing_balance": _amount(t, "closing balance"),
            "transactions": txns,
        }
    if doc_type == DocType.id_card:
        number = _label(t, "id (?:no|number)", "number")
        return {
            "id_type": _id_type(t.lower()),
            "id_number": re.sub(r"\s", "", number) if number else None,
            "full_name": _label(t, "name"),
            "date_of_birth": _date(_label(t, "date of birth", "dob")),
            "expiry_date": _date(_label(t, "expiry", "expires", "valid until")),
            "issuing_authority": None,
            "address": None,
        }
    pairs = re.findall(r"^\s*([A-Za-z][\w /&()-]{1,40}?)\s*:\s*(.+?)\s*$", t, re.MULTILINE)
    title = next((ln.strip() for ln in t.splitlines() if ln.strip()), None)
    return {"form_title": title, "fields": [{"key": k, "value": v} for k, v in pairs]}


class FakeProvider:
    name = "fake"
    model = "rule-based-v1"

    def _usage(self, started: float) -> Usage:
        return Usage(
            provider=self.name,
            model=self.model,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            cost_usd=0.0,
        )

    async def classify(self, doc: PreparedDocument) -> ClassifyResult:
        started = time.perf_counter()
        text = (doc.text_layer or "").lower()
        for doc_type, words in _KEYWORDS:
            if any(w in text for w in words):
                out = Classification(doc_type=doc_type, confidence=0.9, reason="keyword match")
                return ClassifyResult(out, self._usage(started))
        reason = "no keyword match" if text else "no text layer (fake provider has no OCR)"
        out = Classification(doc_type=DocType.generic_form, confidence=0.3, reason=reason)
        return ClassifyResult(out, self._usage(started))

    async def extract(self, doc: PreparedDocument, doc_type: DocType) -> ExtractResult:
        started = time.perf_counter()
        text = doc.text_layer or ""
        data = _extract(doc_type, text) if text else _empty(doc_type)
        data = SCHEMAS[doc_type].model_validate(data).model_dump(mode="json")
        # Only required fields it could not find count as "uncertain"; optional fields that
        # are simply absent from the document (e.g. no discount) are not.
        missing = [k for k in REQUIRED_FIELDS[doc_type] if data.get(k) in (None, "", [])]
        notes = None if text else "No text layer; the fake provider cannot read images."
        return ExtractResult(Extraction(data, missing, notes), self._usage(started))

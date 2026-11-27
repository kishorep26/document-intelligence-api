"""Deterministic business-rule validation of extracted data.

The LLM is good at reading; it is not a calculator and it does not know checksums. Every
rule here runs on the model's output and produces machine-readable issues that feed the
confidence score and the human review queue.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel

from docai.schemas.documents import REQUIRED_FIELDS, DocType

Severity = Literal["error", "warning"]
MONEY_TOLERANCE = 0.02


class ValidationIssue(BaseModel):
    rule: str
    severity: Severity
    message: str
    field: str | None = None


# ---------------------------------------------------------------- helpers


def parse_iso_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def money_eq(a: float, b: float, tol: float = MONEY_TOLERANCE) -> bool:
    return abs(round(a - b, 4)) <= tol


# Verhoeff checksum tables (used by Aadhaar numbers).
_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 2, 3, 4, 0, 6, 7, 8, 9, 5],
    [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7],
    [4, 0, 1, 2, 3, 9, 5, 6, 7, 8],
    [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2],
    [7, 6, 5, 9, 8, 2, 1, 0, 4, 3],
    [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]
_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9],
    [1, 5, 7, 6, 2, 8, 3, 0, 9, 4],
    [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7],
    [9, 4, 5, 3, 1, 2, 6, 8, 7, 0],
    [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5],
    [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]
_INV = [0, 4, 3, 2, 1, 5, 6, 7, 8, 9]


def verhoeff_valid(number: str) -> bool:
    if not number.isdigit():
        return False
    c = 0
    for i, ch in enumerate(reversed(number)):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


def verhoeff_check_digit(number: str) -> str:
    c = 0
    for i, ch in enumerate(reversed(number)):
        c = _D[c][_P[(i + 1) % 8][int(ch)]]
    return str(_INV[c])


AADHAAR_RE = re.compile(r"^[2-9]\d{11}$")
# 4th character encodes holder type: P person, C company, H HUF, F firm, A AOP, T trust,
# B BOI, L local authority, J artificial juridical person, G government.
PAN_RE = re.compile(r"^[A-Z]{3}[ABCFGHLJPT][A-Z]\d{4}[A-Z]$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


# ---------------------------------------------------------------- rules


def _required(doc_type: DocType, data: dict[str, Any]) -> Iterable[ValidationIssue]:
    for name in REQUIRED_FIELDS[doc_type]:
        value = data.get(name)
        if value is None or value == "" or value == []:
            yield ValidationIssue(
                rule="required_field",
                severity="error",
                field=name,
                message=f"{name} is required for {doc_type.value}",
            )


def _dates(data: dict[str, Any], fields: Iterable[str]) -> Iterable[ValidationIssue]:
    for name in fields:
        raw = data.get(name)
        if raw and parse_iso_date(raw) is None:
            yield ValidationIssue(
                rule="date_format",
                severity="error",
                field=name,
                message=f"{name}={raw!r} is not a valid ISO-8601 date",
            )


def _currency(data: dict[str, Any]) -> Iterable[ValidationIssue]:
    cur = data.get("currency")
    if cur and not CURRENCY_RE.match(cur):
        yield ValidationIssue(
            rule="currency_code",
            severity="warning",
            field="currency",
            message=f"currency={cur!r} is not an ISO 4217 code",
        )


def _line_items(data: dict[str, Any]) -> Iterable[ValidationIssue]:
    for i, item in enumerate(data.get("line_items") or []):
        q, p, amt = item.get("quantity"), item.get("unit_price"), item.get("amount")
        if q is not None and p is not None and amt is not None and not money_eq(q * p, amt):
            yield ValidationIssue(
                rule="line_item_math",
                severity="warning",
                field=f"line_items[{i}]",
                message=f"quantity x unit_price = {q * p:.2f} but amount = {amt:.2f}",
            )


def _sum_lines_vs(data: dict[str, Any], target: str) -> Iterable[ValidationIssue]:
    items = data.get("line_items") or []
    value = data.get(target)
    if items and value is not None:
        s = sum(i["amount"] for i in items)
        if not money_eq(s, value):
            yield ValidationIssue(
                rule="line_items_sum",
                severity="error",
                field=target,
                message=f"line items sum to {s:.2f} but {target} = {value:.2f}",
            )


def validate_invoice(data: dict[str, Any]) -> Iterable[ValidationIssue]:
    yield from _dates(data, ("invoice_date", "due_date"))
    yield from _currency(data)
    yield from _line_items(data)
    sub, tax, total = data.get("subtotal"), data.get("tax"), data.get("total")
    yield from _sum_lines_vs(data, "subtotal" if sub is not None else "total")
    if sub is not None and total is not None and not money_eq(sub + (tax or 0), total):
        yield ValidationIssue(
            rule="totals_add_up",
            severity="error",
            field="total",
            message=f"subtotal {sub:.2f} + tax {tax or 0:.2f} != total {total:.2f}",
        )
    issued, due = parse_iso_date(data.get("invoice_date")), parse_iso_date(data.get("due_date"))
    if issued and due and due < issued:
        yield ValidationIssue(
            rule="due_after_issue",
            severity="error",
            field="due_date",
            message="due_date is before invoice_date",
        )
    if total is not None and total < 0:
        yield ValidationIssue(
            rule="non_negative", severity="warning", field="total", message="negative total"
        )


def validate_receipt(data: dict[str, Any]) -> Iterable[ValidationIssue]:
    yield from _dates(data, ("transaction_date",))
    yield from _currency(data)
    yield from _line_items(data)
    sub, tax, tip, total = (data.get(k) for k in ("subtotal", "tax", "tip", "total"))
    yield from _sum_lines_vs(data, "subtotal" if sub is not None else "total")
    if sub is not None and total is not None and not money_eq(sub + (tax or 0) + (tip or 0), total):
        yield ValidationIssue(
            rule="totals_add_up",
            severity="error",
            field="total",
            message=f"subtotal + tax + tip = {sub + (tax or 0) + (tip or 0):.2f} != {total:.2f}",
        )
    when = parse_iso_date(data.get("transaction_date"))
    if when and when > date.today():
        yield ValidationIssue(
            rule="date_not_future",
            severity="warning",
            field="transaction_date",
            message="transaction_date is in the future",
        )


def validate_id_card(data: dict[str, Any]) -> Iterable[ValidationIssue]:
    yield from _dates(data, ("date_of_birth", "expiry_date"))
    raw = data.get("id_number")
    number = re.sub(r"[\s-]", "", raw).upper() if raw else None
    id_type = data.get("id_type")
    if number and id_type == "aadhaar":
        if not AADHAAR_RE.match(number):
            yield ValidationIssue(
                rule="aadhaar_format",
                severity="error",
                field="id_number",
                message="Aadhaar must be 12 digits and not start with 0 or 1",
            )
        elif not verhoeff_valid(number):
            yield ValidationIssue(
                rule="aadhaar_checksum",
                severity="error",
                field="id_number",
                message="Aadhaar number fails the Verhoeff checksum",
            )
    if number and id_type == "pan" and not PAN_RE.match(number):
        yield ValidationIssue(
            rule="pan_format",
            severity="error",
            field="id_number",
            message="PAN must match AAAAA9999A with a valid holder-type letter",
        )
    dob, exp = parse_iso_date(data.get("date_of_birth")), parse_iso_date(data.get("expiry_date"))
    if dob and dob > date.today():
        yield ValidationIssue(
            rule="dob_in_past", severity="error", field="date_of_birth", message="DOB in future"
        )
    if dob and exp and exp <= dob:
        yield ValidationIssue(
            rule="expiry_after_dob",
            severity="error",
            field="expiry_date",
            message="expiry_date is not after date_of_birth",
        )
    if exp and exp < date.today():
        yield ValidationIssue(
            rule="not_expired", severity="warning", field="expiry_date", message="document expired"
        )


def validate_bank_statement(data: dict[str, Any]) -> Iterable[ValidationIssue]:
    yield from _dates(data, ("period_start", "period_end"))
    yield from _currency(data)
    start, end = parse_iso_date(data.get("period_start")), parse_iso_date(data.get("period_end"))
    if start and end and end < start:
        yield ValidationIssue(
            rule="period_order",
            severity="error",
            field="period_end",
            message="period_end is before period_start",
        )
    txns = data.get("transactions") or []
    opening, closing = data.get("opening_balance"), data.get("closing_balance")
    if opening is not None and closing is not None and txns:
        net = sum(t["amount"] for t in txns)
        if not money_eq(opening + net, closing):
            yield ValidationIssue(
                rule="balance_reconciles",
                severity="error",
                field="closing_balance",
                message=f"opening {opening:.2f} + net {net:.2f} != closing {closing:.2f}",
            )
    running = opening
    for i, t in enumerate(txns):
        d = parse_iso_date(t.get("date"))
        if t.get("date") and d is None:
            yield ValidationIssue(
                rule="date_format",
                severity="error",
                field=f"transactions[{i}].date",
                message=f"invalid date {t.get('date')!r}",
            )
        if d and start and end and not (start <= d <= end):
            yield ValidationIssue(
                rule="txn_in_period",
                severity="warning",
                field=f"transactions[{i}].date",
                message="transaction date outside statement period",
            )
        if running is not None:
            running += t["amount"]
            bal = t.get("balance")
            if bal is not None and not money_eq(running, bal):
                yield ValidationIssue(
                    rule="running_balance",
                    severity="warning",
                    field=f"transactions[{i}].balance",
                    message=f"expected running balance {running:.2f}, document shows {bal:.2f}",
                )
                running = bal  # resync so one bad line doesn't cascade


def validate_generic_form(data: dict[str, Any]) -> Iterable[ValidationIssue]:
    keys = [f["key"].strip().lower() for f in data.get("fields") or []]
    dupes = {k for k in keys if keys.count(k) > 1}
    for k in sorted(dupes):
        yield ValidationIssue(
            rule="duplicate_key", severity="warning", field="fields", message=f"duplicate key {k!r}"
        )


_RULES: dict[DocType, Callable[[dict[str, Any]], Iterable[ValidationIssue]]] = {
    DocType.invoice: validate_invoice,
    DocType.receipt: validate_receipt,
    DocType.id_card: validate_id_card,
    DocType.bank_statement: validate_bank_statement,
    DocType.generic_form: validate_generic_form,
}


def validate(doc_type: DocType, data: dict[str, Any]) -> list[ValidationIssue]:
    return [*_required(doc_type, data), *_RULES[doc_type](data)]

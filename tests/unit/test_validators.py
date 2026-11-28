from __future__ import annotations

from typing import Any

from docai.pipeline.validators import (
    PAN_RE,
    validate,
    verhoeff_check_digit,
    verhoeff_valid,
)
from docai.schemas.documents import DocType


def rules(doc_type: DocType, data: dict[str, Any]) -> set[str]:
    return {i.rule for i in validate(doc_type, data)}


def invoice(**over: Any) -> dict[str, Any]:
    data = {
        "invoice_number": "INV-1",
        "invoice_date": "2026-03-01",
        "due_date": "2026-03-31",
        "vendor_name": "Northwind",
        "vendor_address": None,
        "customer_name": "Acme",
        "currency": "USD",
        "line_items": [
            {"description": "a", "quantity": 2, "unit_price": 10.0, "amount": 20.0},
            {"description": "b", "quantity": 1, "unit_price": 5.5, "amount": 5.5},
        ],
        "subtotal": 25.5,
        "tax": 2.04,
        "total": 27.54,
    }
    return {**data, **over}


def test_clean_invoice_has_no_issues() -> None:
    assert validate(DocType.invoice, invoice()) == []


def test_invoice_totals_mismatch_is_error() -> None:
    issues = validate(DocType.invoice, invoice(total=99.0))
    assert [(i.rule, i.severity) for i in issues] == [("totals_add_up", "error")]


def test_invoice_line_sum_and_line_math() -> None:
    bad = invoice()
    bad["line_items"][0]["amount"] = 30.0
    assert {"line_item_math", "line_items_sum"} <= rules(DocType.invoice, bad)


def test_invoice_dates_and_required() -> None:
    assert "date_format" in rules(DocType.invoice, invoice(invoice_date="31/02/2026"))
    assert "due_after_issue" in rules(DocType.invoice, invoice(due_date="2026-01-01"))
    assert "required_field" in rules(DocType.invoice, invoice(invoice_number=None))
    assert "currency_code" in rules(DocType.invoice, invoice(currency="dollars"))


def test_receipt_with_tip() -> None:
    data = {
        "merchant_name": "Cafe",
        "transaction_date": "2026-02-02",
        "transaction_time": "09:30",
        "currency": "USD",
        "line_items": [{"description": "x", "quantity": 1, "unit_price": 10.0, "amount": 10.0}],
        "subtotal": 10.0,
        "tax": 0.7,
        "tip": 1.0,
        "total": 11.7,
        "payment_method": "visa",
    }
    assert validate(DocType.receipt, data) == []
    assert "totals_add_up" in rules(DocType.receipt, {**data, "tip": None})
    assert "date_not_future" in rules(DocType.receipt, {**data, "transaction_date": "2999-01-01"})


def test_verhoeff_roundtrip() -> None:
    body = "23456789012"
    number = body + verhoeff_check_digit(body)
    assert verhoeff_valid(number)
    wrong = body + str((int(number[-1]) + 1) % 10)
    assert not verhoeff_valid(wrong)
    assert not verhoeff_valid("12ab")


def test_id_card_rules() -> None:
    body = "98765432109"
    good = body + verhoeff_check_digit(body)
    base = {
        "id_type": "aadhaar",
        "id_number": f"{good[:4]} {good[4:8]} {good[8:]}",
        "full_name": "Test Person",
        "date_of_birth": "1990-05-01",
        "expiry_date": None,
        "issuing_authority": None,
        "address": None,
    }
    assert validate(DocType.id_card, base) == []
    bad_sum = {**base, "id_number": good[:-1] + str((int(good[-1]) + 1) % 10)}
    assert rules(DocType.id_card, bad_sum) == {"aadhaar_checksum"}
    assert rules(DocType.id_card, {**base, "id_number": "123456789012"}) == {"aadhaar_format"}
    pan = {**base, "id_type": "pan", "id_number": "ABCPX1234Z"}
    assert validate(DocType.id_card, pan) == []
    assert "pan_format" in rules(DocType.id_card, {**pan, "id_number": "ABCQX1234Z"})
    assert PAN_RE.match("AAACB1234C")
    assert "expiry_after_dob" in rules(DocType.id_card, {**base, "expiry_date": "1980-01-01"})


def test_bank_statement_reconciliation() -> None:
    data = {
        "bank_name": "B",
        "account_holder": "H",
        "account_number_last4": "1234",
        "currency": "USD",
        "period_start": "2026-01-01",
        "period_end": "2026-01-31",
        "opening_balance": 100.0,
        "closing_balance": 150.0,
        "transactions": [
            {"date": "2026-01-02", "description": "in", "amount": 80.0, "balance": 180.0},
            {"date": "2026-01-05", "description": "out", "amount": -30.0, "balance": 150.0},
        ],
    }
    assert validate(DocType.bank_statement, data) == []
    assert "balance_reconciles" in rules(DocType.bank_statement, {**data, "closing_balance": 1.0})
    data["transactions"][0]["date"] = "2026-03-01"
    assert "txn_in_period" in rules(DocType.bank_statement, data)


def test_generic_form_duplicates() -> None:
    data = {"form_title": "F", "fields": [{"key": "A", "value": "1"}, {"key": "a ", "value": "2"}]}
    assert rules(DocType.generic_form, data) == {"duplicate_key"}
    assert rules(DocType.generic_form, {"form_title": None, "fields": []}) == {"required_field"}


def test_synthetic_ground_truth_is_internally_consistent(dataset: dict[str, Any]) -> None:
    """Every clean synthetic doc must pass validation; planted errors must not."""
    for sample in dataset.values():
        issues = [i for i in validate(sample.doc_type, sample.truth) if i.severity == "error"]
        if sample.tags:
            assert issues, sample.id
        else:
            assert not issues, (sample.id, issues)


def receipt_data(**over: Any) -> dict[str, Any]:
    data = {
        "merchant_name": "Cafe",
        "transaction_date": "2026-02-02",
        "transaction_time": None,
        "currency": "USD",
        "line_items": [{"description": "x", "quantity": 1, "unit_price": 10.0, "amount": 10.0}],
        "subtotal": None,
        "tax": 1.0,
        "tip": None,
        "total": 11.0,
        "payment_method": None,
    }
    return {**data, **over}


def test_receipt_without_subtotal_compares_lines_to_total_minus_tax() -> None:
    """Regression: items 10.00 + tax 1.00 = total 11.00 with no subtotal is consistent."""
    assert validate(DocType.receipt, receipt_data()) == []
    assert "line_items_sum" in rules(DocType.receipt, receipt_data(total=15.0))


def test_discount_and_shipping_are_part_of_the_arithmetic() -> None:
    inv = invoice(discount=5.5, shipping=3.0, total=25.04)  # 25.50 - 5.50 + 3.00 + 2.04
    assert validate(DocType.invoice, inv) == []
    r = receipt_data(discount=1.0, total=10.0)
    assert validate(DocType.receipt, r) == []


def test_money_math_uses_decimal() -> None:
    # 0.1 + 0.2 style float error must not matter; a one-cent difference must.
    items = [
        {"description": str(i), "quantity": 1, "unit_price": 0.1, "amount": 0.1} for i in range(3)
    ]
    ok = receipt_data(line_items=items, subtotal=0.3, tax=0.0, total=0.3)
    assert validate(DocType.receipt, ok) == []
    assert "totals_add_up" in rules(DocType.receipt, {**ok, "total": 0.31})


def test_implausible_numbers_are_issues_not_crashes() -> None:
    for bad in (1e30, float("nan"), float("inf")):
        issues = validate(DocType.receipt, receipt_data(total=bad, subtotal=bad))
        assert "number_out_of_range" in {i.rule for i in issues}
    huge_line = receipt_data(
        line_items=[{"description": "a", "quantity": 1e20, "unit_price": 1e20, "amount": 1.0}]
    )
    assert "number_out_of_range" in rules(DocType.receipt, huge_line)

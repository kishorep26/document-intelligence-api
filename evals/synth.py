"""Synthetic labelled documents for evals and tests.

Everything here is fictional: company names, people, addresses and ID numbers are generated
from a seeded RNG and every ID card is stamped SPECIMEN. ID numbers use the real *formats*
(so the checksum/format validators have something to check) but are random.

Each sample renders the same content to either a PDF (with a text layer, via fpdf2) or a PNG
(pixels only, via Pillow), and carries its ground truth as the doc type's Pydantic data.
"""

from __future__ import annotations

import io
import random
import string
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont

from docai.pipeline.validators import verhoeff_check_digit
from docai.schemas.documents import SCHEMAS, DocType

Fmt = Literal["pdf", "png"]

COMPANIES = ["Northwind Traders", "Bluefin Analytics", "Cedar & Pine Studio", "Orbital Parts Co"]
CUSTOMERS = ["Acme Robotics LLC", "Lumen Health Inc", "Greywater Labs", "Harbor Freight Hub"]
MERCHANTS = ["CORNER GROCER", "BEAN THERE CAFE", "METRO HARDWARE", "PAGE TURNER BOOKS"]
PRODUCTS = [
    "Consulting hours",
    "Cloud hosting (monthly)",
    "USB-C dock",
    "Design review",
    "Support plan",
    "Data migration",
    "Ergonomic chair",
    "Training workshop",
]
GROCERIES = ["Oat milk", "Sourdough loaf", "Espresso", "Croissant", "AA batteries", "Notebook"]
FIRST = ["Asha", "Daniel", "Mei", "Tomas", "Priya", "Jonah", "Lena", "Omar"]
LAST = ["Verma", "Okafor", "Lindqvist", "Tanaka", "Moreau", "Castillo", "Reyes", "Novak"]
BANKS = ["Riverside Federal Bank", "Summit Savings Bank", "Lakeshore Credit Union"]


@dataclass
class Sample:
    id: str
    doc_type: DocType
    fmt: Fmt
    truth: dict[str, Any]
    lines: list[str]
    tags: list[str] = field(default_factory=list)

    @property
    def filename(self) -> str:
        return f"{self.id}.{self.fmt}"

    def render(self) -> bytes:
        return render_pdf(self.lines) if self.fmt == "pdf" else render_png(self.lines)


def _fmt_date(d: date, style: int) -> str:
    return [d.isoformat(), d.strftime("%B %d, %Y").replace(" 0", " "), d.strftime("%d %b %Y")][
        style % 3
    ]


def _money(x: float) -> str:
    return f"${x:,.2f}"


def _line_items(rng: random.Random, names: list[str], n: int) -> list[dict[str, Any]]:
    items = []
    for name in rng.sample(names, n):
        q = rng.randint(1, 5)
        p = round(rng.uniform(3, 400), 2)
        items.append(
            {"description": name, "quantity": float(q), "unit_price": p, "amount": round(q * p, 2)}
        )
    return items


def invoice(rng: random.Random, idx: int, fmt: Fmt, broken_total: bool = False) -> Sample:
    issued = date(2026, 1, 5) + timedelta(days=rng.randint(0, 250))
    due = issued + timedelta(days=rng.choice([15, 30, 45]))
    items = _line_items(rng, PRODUCTS, rng.randint(2, 4))
    subtotal = round(sum(i["amount"] for i in items), 2)
    tax = round(subtotal * 0.08, 2)
    total = round(subtotal + tax, 2)
    printed_total = round(total + 100, 2) if broken_total else total
    vendor, customer = rng.choice(COMPANIES), rng.choice(CUSTOMERS)
    number = f"INV-{rng.randint(1000, 9999)}"
    # The address line is printed under the vendor name, so it is part of the ground truth.
    address = f"{rng.randint(10, 999)} Market Street, Springfield"
    style = idx
    lines = [
        "INVOICE",
        f"From: {vendor}",
        address,
        f"Bill To: {customer}",
        f"Invoice Number: {number}",
        f"Invoice Date: {_fmt_date(issued, style)}",
        f"Due Date: {_fmt_date(due, style)}",
        "Currency: USD",
        "",
        "Item    Qty x Unit    Amount",
        *[
            f"{i['description']}    {int(i['quantity'])} x {_money(i['unit_price'])}    "
            f"{_money(i['amount'])}"
            for i in items
        ],
        "",
        f"Subtotal: {_money(subtotal)}",
        f"Tax (8%): {_money(tax)}",
        f"Total Due: {_money(printed_total)}",
    ]
    truth = {
        "invoice_number": number,
        "invoice_date": issued.isoformat(),
        "due_date": due.isoformat(),
        "vendor_name": vendor,
        "vendor_address": address,
        "customer_name": customer,
        "currency": "USD",
        "line_items": items,
        "subtotal": subtotal,
        "tax": tax,
        "total": printed_total,
    }
    tags = ["inconsistent_total"] if broken_total else []
    return Sample(f"invoice_{idx:02d}", DocType.invoice, fmt, truth, lines, tags)


def receipt(rng: random.Random, idx: int, fmt: Fmt) -> Sample:
    when = date(2026, 2, 1) + timedelta(days=rng.randint(0, 200))
    hh, mm = rng.randint(7, 21), rng.randint(0, 59)
    items = _line_items(rng, GROCERIES, rng.randint(2, 4))
    subtotal = round(sum(i["amount"] for i in items), 2)
    tax = round(subtotal * 0.07, 2)
    tip = round(subtotal * 0.1, 2) if idx % 2 == 0 else None
    total = round(subtotal + tax + (tip or 0), 2)
    merchant = rng.choice(MERCHANTS)
    method = rng.choice(["visa", "mastercard", "cash"])
    lines = [
        merchant,
        "RECEIPT",
        f"Date: {_fmt_date(when, 0)}",
        f"Time: {hh:02d}:{mm:02d}",
        "Cashier: 07",
        *[
            f"{i['description']}  {int(i['quantity'])} x {_money(i['unit_price'])}  "
            f"{_money(i['amount'])}"
            for i in items
        ],
        f"Subtotal: {_money(subtotal)}",
        f"Tax: {_money(tax)}",
        *([f"Tip: {_money(tip)}"] if tip is not None else []),
        f"Total: {_money(total)}",
        f"Paid by: {method.upper()}",
        "Thank you for shopping with us!",
    ]
    truth = {
        "merchant_name": merchant,
        "transaction_date": when.isoformat(),
        "transaction_time": f"{hh:02d}:{mm:02d}",
        "currency": "USD",
        "line_items": items,
        "subtotal": subtotal,
        "tax": tax,
        "tip": tip,
        "total": total,
        "payment_method": method,
    }
    return Sample(f"receipt_{idx:02d}", DocType.receipt, fmt, truth, lines)


def bank_statement(rng: random.Random, idx: int, fmt: Fmt) -> Sample:
    start = date(2026, rng.randint(1, 9), 1)
    end = start + timedelta(days=29)
    opening = round(rng.uniform(500, 9000), 2)
    bal = opening
    txns = []
    descs = ["PAYROLL DEPOSIT", "RENT PAYMENT", "GROCERY STORE", "UTILITY BILL", "ATM WITHDRAWAL"]
    for k in range(rng.randint(4, 6)):
        d = start + timedelta(days=4 * k + 1)
        desc = rng.choice(descs)
        amt = (
            round(rng.uniform(800, 3000), 2)
            if desc == "PAYROLL DEPOSIT"
            else -round(rng.uniform(15, 900), 2)
        )
        bal = round(bal + amt, 2)
        txns.append({"date": d.isoformat(), "description": desc, "amount": amt, "balance": bal})
    holder = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
    acct = "".join(rng.choices(string.digits, k=10))
    bank = rng.choice(BANKS)
    lines = [
        bank,
        "ACCOUNT STATEMENT",
        f"Account Holder: {holder}",
        f"Account Number: XXXXXX{acct[-4:]}",
        f"Statement Period: {start.isoformat()} to {end.isoformat()}",
        "Currency: USD",
        f"Opening Balance: {opening:,.2f}",
        "Date        Description        Amount        Balance",
        *[f"{t['date']}  {t['description']}  {t['amount']:.2f}  {t['balance']:.2f}" for t in txns],
        f"Closing Balance: {bal:,.2f}",
    ]
    truth = {
        "bank_name": bank,
        "account_holder": holder,
        "account_number_last4": acct[-4:],
        "currency": "USD",
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "opening_balance": opening,
        "closing_balance": bal,
        "transactions": txns,
    }
    return Sample(f"bank_statement_{idx:02d}", DocType.bank_statement, fmt, truth, lines)


def id_card(
    rng: random.Random, idx: int, fmt: Fmt, kind: str, bad_checksum: bool = False
) -> Sample:
    name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
    dob = date(1970, 1, 1) + timedelta(days=rng.randint(0, 12000))
    expiry: date | None = None
    if kind == "aadhaar":
        body = str(rng.randint(2, 9)) + "".join(rng.choices(string.digits, k=10))
        check = verhoeff_check_digit(body)
        if bad_checksum:
            check = str((int(check) + 1) % 10)
        number = body + check
        printed = f"{number[:4]} {number[4:8]} {number[8:]}"
        title, authority = "SPECIMEN - NATIONAL IDENTITY CARD (Aadhaar format)", None
    elif kind == "pan":
        number = (
            "".join(rng.choices(string.ascii_uppercase, k=3))
            + "P"
            + name.split()[-1][0].upper()
            + "".join(rng.choices(string.digits, k=4))
            + rng.choice(string.ascii_uppercase)
        )
        printed = number
        title, authority = "SPECIMEN - PERMANENT ACCOUNT NUMBER CARD (PAN format)", None
    else:
        number = "D" + "".join(rng.choices(string.digits, k=8))
        printed = number
        expiry = date(2030, rng.randint(1, 12), rng.randint(1, 28))
        title, authority = "SPECIMEN - IDENTITY CARD", "Department of Motor Vehicles"
    lines = [
        title,
        f"Name: {name}",
        f"Date of Birth: {dob.isoformat()}",
        f"ID Number: {printed}",
        *([f"Expiry: {expiry.isoformat()}"] if expiry else []),
        *([f"Issued by: {authority}"] if authority else []),
        "SPECIMEN - NOT A REAL DOCUMENT",
    ]
    truth = {
        "id_type": {"aadhaar": "aadhaar", "pan": "pan"}.get(kind, "drivers_license"),
        "id_number": number,
        "full_name": name,
        "date_of_birth": dob.isoformat(),
        "expiry_date": expiry.isoformat() if expiry else None,
        "issuing_authority": authority,
        "address": None,
    }
    tags = ["bad_checksum"] if bad_checksum else []
    return Sample(f"id_card_{idx:02d}", DocType.id_card, fmt, truth, lines, tags)


def generic_form(rng: random.Random, idx: int, fmt: Fmt) -> Sample:
    name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
    fields = [
        ("Full Name", name),
        ("Email", f"{name.split()[0].lower()}@example.com"),
        ("Department", rng.choice(["Finance", "Engineering", "Operations"])),
        ("Request Type", rng.choice(["Laptop", "Parking Permit", "Badge Replacement"])),
        ("Needed By", (date(2026, 6, 1) + timedelta(days=rng.randint(0, 90))).isoformat()),
    ]
    lines = ["EQUIPMENT REQUEST FORM", *[f"{k}: {v}" for k, v in fields]]
    truth = {
        "form_title": "EQUIPMENT REQUEST FORM",
        "fields": [{"key": k, "value": v} for k, v in fields],
    }
    return Sample(f"generic_form_{idx:02d}", DocType.generic_form, fmt, truth, lines)


def build_dataset(seed: int = 7) -> list[Sample]:
    rng = random.Random(seed)
    samples = [
        invoice(rng, 1, "pdf"),
        invoice(rng, 2, "pdf"),
        invoice(rng, 3, "png"),
        invoice(rng, 4, "png"),
        invoice(rng, 5, "pdf", broken_total=True),
        receipt(rng, 1, "pdf"),
        receipt(rng, 2, "png"),
        receipt(rng, 3, "png"),
        receipt(rng, 4, "pdf"),
        bank_statement(rng, 1, "pdf"),
        bank_statement(rng, 2, "pdf"),
        bank_statement(rng, 3, "png"),
        id_card(rng, 1, "png", "aadhaar"),
        id_card(rng, 2, "png", "pan"),
        id_card(rng, 3, "pdf", "dl"),
        id_card(rng, 4, "pdf", "aadhaar", bad_checksum=True),
        generic_form(rng, 1, "pdf"),
        generic_form(rng, 2, "png"),
    ]
    for s in samples:  # ground truth must satisfy the public schema
        SCHEMAS[s.doc_type].model_validate(s.truth)
    return samples


# ------------------------------------------------------------------ renderers


def render_pdf(lines: list[str]) -> bytes:
    from fpdf import FPDF

    pdf = FPDF(format="Letter")
    pdf.set_creator("docai-synth")
    pdf.set_creation_date(datetime(2026, 1, 1, tzinfo=UTC))  # deterministic bytes
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    for i, line in enumerate(lines):
        pdf.set_font("Helvetica", style="B" if i == 0 else "", size=14 if i == 0 else 11)
        pdf.cell(0, 7, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def render_png(lines: list[str]) -> bytes:
    font = ImageFont.load_default(size=22)
    title = ImageFont.load_default(size=28)
    width, height = 1100, 70 + 34 * len(lines)
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    y = 30
    for i, line in enumerate(lines):
        draw.text((40, y), line, fill=(20, 20, 20), font=title if i == 0 else font)
        y += 34
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()

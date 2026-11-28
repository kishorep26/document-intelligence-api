"""Per-document-type extraction schemas.

These Pydantic models are the contract with the LLM (sent as JSON Schema via structured
outputs) *and* the public API's ``result.data`` shape. Dates are ISO-8601 strings rather than
``date`` objects so a model that reads a malformed date produces a validation issue we can
report, instead of a hard parse failure that loses the rest of the document.
"""

from __future__ import annotations

import enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, create_model


class DocType(enum.StrEnum):
    invoice = "invoice"
    receipt = "receipt"
    id_card = "id_card"
    bank_statement = "bank_statement"
    generic_form = "generic_form"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


ISO_DATE = "ISO-8601 date YYYY-MM-DD, or null if absent/illegible"


class LineItem(_Strict):
    description: str
    quantity: float | None = Field(None, description="Units; null if not printed")
    unit_price: float | None = Field(None, description="Price per unit; null if not printed")
    amount: float = Field(description="Line total as printed")


class Invoice(_Strict):
    invoice_number: str | None = None
    invoice_date: str | None = Field(None, description=ISO_DATE)
    due_date: str | None = Field(None, description=ISO_DATE)
    vendor_name: str | None = None
    vendor_address: str | None = None
    customer_name: str | None = None
    currency: str | None = Field(None, description="ISO 4217 code, e.g. USD, EUR, INR")
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: float | None = Field(None, description="Sum of line items before adjustments")
    discount: float | None = Field(None, description="Total discount as a positive number")
    shipping: float | None = Field(None, description="Shipping / delivery / handling charges")
    tax: float | None = None
    total: float | None = None


class Receipt(_Strict):
    merchant_name: str | None = None
    transaction_date: str | None = Field(None, description=ISO_DATE)
    transaction_time: str | None = Field(None, description="24h HH:MM, or null")
    currency: str | None = Field(None, description="ISO 4217 code")
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: float | None = Field(None, description="Sum of line items before adjustments")
    discount: float | None = Field(None, description="Total discount as a positive number")
    tax: float | None = None
    tip: float | None = None
    total: float | None = None
    payment_method: str | None = Field(None, description="e.g. cash, visa, mastercard, upi")


class IdCard(_Strict):
    id_type: Literal["aadhaar", "pan", "passport", "drivers_license", "national_id", "other"]
    id_number: str | None = Field(None, description="Exactly as printed, spaces removed")
    full_name: str | None = None
    date_of_birth: str | None = Field(None, description=ISO_DATE)
    expiry_date: str | None = Field(None, description=ISO_DATE)
    issuing_authority: str | None = None
    address: str | None = None


class Transaction(_Strict):
    date: str | None = Field(None, description=ISO_DATE)
    description: str
    amount: float = Field(description="Signed: credits/deposits positive, debits negative")
    balance: float | None = Field(None, description="Running balance after this line, if shown")


class BankStatement(_Strict):
    bank_name: str | None = None
    account_holder: str | None = None
    account_number_last4: str | None = Field(None, description="Last 4 digits only")
    currency: str | None = Field(None, description="ISO 4217 code")
    period_start: str | None = Field(None, description=ISO_DATE)
    period_end: str | None = Field(None, description=ISO_DATE)
    opening_balance: float | None = None
    closing_balance: float | None = None
    transactions: list[Transaction] = Field(default_factory=list)


class FormField(_Strict):
    key: str
    value: str | None


class GenericForm(_Strict):
    form_title: str | None = None
    fields: list[FormField] = Field(default_factory=list)


SCHEMAS: dict[DocType, type[BaseModel]] = {
    DocType.invoice: Invoice,
    DocType.receipt: Receipt,
    DocType.id_card: IdCard,
    DocType.bank_statement: BankStatement,
    DocType.generic_form: GenericForm,
}

MONEY_FIELDS = frozenset(
    {
        "subtotal",
        "discount",
        "shipping",
        "tax",
        "tip",
        "total",
        "opening_balance",
        "closing_balance",
        "line_items",
        "transactions",
    }
)

REQUIRED_FIELDS: dict[DocType, tuple[str, ...]] = {
    DocType.invoice: ("invoice_number", "invoice_date", "vendor_name", "total"),
    DocType.receipt: ("merchant_name", "transaction_date", "total"),
    DocType.id_card: ("id_type", "id_number", "full_name"),
    DocType.bank_statement: (
        "bank_name",
        "period_start",
        "period_end",
        "opening_balance",
        "closing_balance",
    ),
    DocType.generic_form: ("fields",),
}


class Classification(_Strict):
    doc_type: DocType
    confidence: float = Field(description="0.0-1.0: how sure you are of doc_type")
    reason: str = Field(description="One short sentence")


def _envelope(model: type[BaseModel]) -> type[BaseModel]:
    return create_model(
        f"{model.__name__}Extraction",
        __config__=ConfigDict(extra="forbid"),
        data=(model, ...),
        uncertain_fields=(
            list[str],
            Field(
                description="Top-level field names that were illegible, ambiguous or guessed",
            ),
        ),
        notes=(str | None, Field(None, description="Anything a human reviewer should know")),
    )


EXTRACTION_ENVELOPES: dict[DocType, type[BaseModel]] = {t: _envelope(m) for t, m in SCHEMAS.items()}

import re
from datetime import date
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field


def iso_date(value: str) -> str:
    date.fromisoformat(value)
    return value


Amount = Annotated[str, Field(pattern=r"^\d{1,12}(\.\d{1,4})?$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class Line(StrictModel):
    description: str = Field(min_length=1, max_length=160)
    quantity: Amount
    unit_price: Amount
    tax_rate: Amount
    taxable: Amount
    cgst: Amount
    sgst: Amount
    igst: Amount
    total: Amount


class Invoice(StrictModel):
    invoice_number: str = Field(pattern=r"^[A-Za-z0-9/-]{1,16}$")
    invoice_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(iso_date)]
    supplier_gstin: str = Field(min_length=1, max_length=40)
    supplier_state: str = Field(pattern=r"^\d{2}$")
    pos_code: str = Field(pattern=r"^\d{2}$")
    pos_name: str = Field(min_length=1, max_length=80)
    taxable: Amount
    cgst: Amount
    sgst: Amount
    igst: Amount
    rounding: str = Field(pattern=r"^-?\d{1,6}(\.\d{1,4})?$")
    grand_total: Amount
    lines: list[Line] = Field(min_length=1, max_length=100)


class DraftLine(StrictModel):
    description: str | None = Field(default=None, min_length=1, max_length=160)
    quantity: Amount | None = None
    unit_price: Amount | None = None
    tax_rate: Amount | None = None
    taxable: Amount | None = None
    cgst: Amount | None = None
    sgst: Amount | None = None
    igst: Amount | None = None
    total: Amount | None = None


class DraftInvoice(StrictModel):
    invoice_number: str | None = Field(default=None, pattern=r"^[A-Za-z0-9/-]{1,16}$")
    invoice_date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$"), AfterValidator(iso_date)] | None = None
    supplier_gstin: str | None = Field(default=None, min_length=1, max_length=40)
    supplier_state: str | None = Field(default=None, pattern=r"^\d{2}$")
    pos_code: str | None = Field(default=None, pattern=r"^\d{2}$")
    pos_name: str | None = Field(default=None, min_length=1, max_length=80)
    taxable: Amount | None = None
    cgst: Amount | None = None
    sgst: Amount | None = None
    igst: Amount | None = None
    rounding: str | None = Field(default=None, pattern=r"^-?\d{1,6}(\.\d{1,4})?$")
    grand_total: Amount | None = None
    lines: list[DraftLine] = Field(default_factory=list, max_length=100)
    uncertain_fields: list[str] = Field(default_factory=list, max_length=200)


def draft_to_form(draft: DraftInvoice) -> dict:
    """Convert a DraftInvoice into form-ready dict keeping None as empty string."""
    data = {
        key: "" if getattr(draft, key) is None else getattr(draft, key)
        for key in Invoice.model_fields if key != "lines"
    }
    data["lines"] = [
        {key: "" if getattr(line, key) is None else getattr(line, key) for key in Line.model_fields}
        for line in draft.lines
    ]
    return data


def missing_draft_fields(draft: DraftInvoice) -> list[str]:
    missing = [
        key for key in Invoice.model_fields if key != "lines" and getattr(draft, key) is None
    ]
    if not draft.lines:
        missing.append("lines")
    for idx, line in enumerate(draft.lines, 1):
        for key in Line.model_fields:
            if getattr(line, key) is None:
                missing.append(f"line {idx}.{key}")
    return missing


def identity(invoice: Invoice) -> tuple[str, str]:
    return re.sub(r"\s+", "", invoice.supplier_gstin).upper(), invoice.invoice_number.upper()


import re
from decimal import Decimal, ROUND_HALF_UP

from .schema import Invoice, identity

DIGITS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
STATES = dict(item.split(":", 1) for item in (
    "01:Jammu and Kashmir|02:Himachal Pradesh|03:Punjab|04:Chandigarh|05:Uttarakhand|"
    "06:Haryana|07:Delhi|08:Rajasthan|09:Uttar Pradesh|10:Bihar|11:Sikkim|12:Arunachal Pradesh|"
    "13:Nagaland|14:Manipur|15:Mizoram|16:Tripura|17:Meghalaya|18:Assam|19:West Bengal|"
    "20:Jharkhand|21:Odisha|22:Chhattisgarh|23:Madhya Pradesh|24:Gujarat|"
    "26:Dadra and Nagar Haveli and Daman and Diu|27:Maharashtra|29:Karnataka|30:Goa|31:Lakshadweep|"
    "32:Kerala|33:Tamil Nadu|34:Puducherry|35:Andaman and Nicobar Islands|36:Telangana|"
    "37:Andhra Pradesh|38:Ladakh"
).split("|"))
GSTIN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
COMPONENTS = ("cgst", "sgst", "igst")
AMOUNTS = ("taxable", *COMPONENTS)


def checksum(body: str) -> str:
    total = 0
    for index, char in enumerate(reversed(body)):
        high, low = divmod(DIGITS.index(char) * (2 if index % 2 == 0 else 1), 36)
        total += high + low
    return DIGITS[-total % 36]


def paise(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validate(invoice: Invoice) -> list[tuple[str, str]]:
    errors = []
    gstin, _ = identity(invoice)
    gst_state = gstin[:2]
    if not GSTIN.fullmatch(gstin):
        errors.append(("GSTIN_FORMAT", "Supplier GSTIN must match the 15-character GSTIN format."))
    elif checksum(gstin[:-1]) != gstin[-1]:
        errors.append(("GSTIN_CHECKSUM", f"Supplier GSTIN checksum should end in {checksum(gstin[:-1])}."))
    if gst_state not in STATES or invoice.supplier_state not in STATES:
        errors.append(("SUPPLIER_STATE_CODE", "Use a supported state code for both the GSTIN and supplier state."))
    elif gst_state != invoice.supplier_state:
        errors.append(("SUPPLIER_STATE_MISMATCH", f"Supplier state {invoice.supplier_state} differs from GSTIN state {gst_state}."))
    pos_state = STATES.get(invoice.pos_code)
    if not pos_state:
        errors.append(("POS_CODE", f"Place-of-supply code {invoice.pos_code} is unsupported."))
    elif " ".join(invoice.pos_name.lower().split()) != pos_state.lower():
        errors.append(("POS_NAME", f"Place-of-supply code {invoice.pos_code} should be paired with {pos_state}."))
    intra = gst_state == invoice.pos_code
    can_check_split = gst_state in STATES and pos_state is not None

    for index, line in enumerate(invoice.lines, 1):
        amounts = {field: Decimal(getattr(line, field)) for field in AMOUNTS}
        taxable = amounts["taxable"]
        rate = Decimal(line.tax_rate)
        quantity = Decimal(line.quantity)
        if quantity <= 0:
            errors.append(("LINE_QUANTITY", f"Line {index} quantity must be positive."))
        if rate > 100:
            errors.append(("LINE_RATE", f"Line {index} GST rate must be between 0 and 100 percent."))
        expected_taxable = paise(quantity * Decimal(line.unit_price))
        if taxable != expected_taxable:
            errors.append(("LINE_TAXABLE", f"Line {index} taxable value should be {expected_taxable}."))
        tax = tuple(amounts[key] for key in COMPONENTS)
        if can_check_split and (tax[2] != 0 if intra else any(tax[:2])):
            expected = "CGST and SGST only" if intra else "IGST only"
            errors.append(("LINE_TAX_SPLIT", f"Line {index} should use {expected}."))
        elif can_check_split and rate <= 100:
            full = taxable * rate / 100
            expected_tax = (paise(full / 2), paise(full / 2), Decimal(0)) if intra else (Decimal(0), Decimal(0), paise(full))
            for field, actual, expected in zip(COMPONENTS, tax, expected_tax):
                if actual != expected:
                    errors.append(("LINE_TAX_AMOUNT", f"Line {index} {field.upper()} should be {expected:.2f}."))
        expected_total = paise(sum(amounts.values()))
        if Decimal(line.total) != expected_total:
            errors.append(("LINE_TOTAL", f"Line {index} total should be {expected_total}."))
        for field in (*AMOUNTS, "total"):
            amount = Decimal(getattr(line, field))
            if amount != paise(amount):
                errors.append(("MONEY_PRECISION", f"Line {index} {field} must be in whole paise."))

    for field in AMOUNTS:
        expected = sum(Decimal(getattr(line, field)) for line in invoice.lines)
        if Decimal(getattr(invoice, field)) != expected:
            errors.append(("INVOICE_COMPONENT", f"Invoice {field} should equal the line sum of {expected:.2f}."))
    if can_check_split and (Decimal(invoice.igst) != 0 if intra else any(
        Decimal(getattr(invoice, key)) for key in COMPONENTS[:2]
    )):
        expected = "CGST and SGST only" if intra else "IGST only"
        errors.append(("INVOICE_TAX_SPLIT", f"Invoice should use {expected}."))
    subtotal = sum(Decimal(getattr(invoice, field)) for field in AMOUNTS)
    rounding = Decimal(invoice.rounding)
    nearest_rupee = subtotal.quantize(Decimal(1), rounding=ROUND_HALF_UP)
    if rounding not in (0, nearest_rupee - subtotal) or rounding != paise(rounding):
        errors.append(("ROUNDING", f"Rounding must be zero or the nearest-rupee adjustment of {nearest_rupee - subtotal:.2f}."))
    expected_grand = paise(subtotal + rounding)
    if Decimal(invoice.grand_total) != expected_grand:
        errors.append(("GRAND_TOTAL", f"Grand total should be {expected_grand}."))
    for field in (*AMOUNTS, "grand_total"):
        amount = Decimal(getattr(invoice, field))
        if amount != paise(amount):
            errors.append(("MONEY_PRECISION", f"Invoice {field} must be in whole paise."))
    return errors


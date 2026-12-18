import argparse
import json
import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.validation import checksum, paise


def sample(number: int) -> dict:
    interstate = number % 2 == 0
    qty = Decimal(number % 5 + 1)
    unit_price = Decimal(100 + number) + Decimal("0.23")
    taxable = qty * unit_price
    half = paise(taxable * Decimal("0.09"))
    cgst, sgst, igst = (0, 0, paise(taxable * Decimal("0.18"))) if interstate else (half, half, 0)
    total = taxable + cgst + sgst + igst
    amounts = {name: f"{value:.2f}" for name, value in
               zip(("taxable", "cgst", "sgst", "igst"), (taxable, cgst, sgst, igst))}
    body = "27FICPN0123Q1Z"
    return {
        "invoice_number": f"INV-{number:04d}", "invoice_date": (date(2026, 4, 1) + timedelta(days=number - 1)).isoformat(),
        "supplier_gstin": body + checksum(body), "supplier_state": "27",
        "pos_code": "29" if interstate else "27", "pos_name": "Karnataka" if interstate else "Maharashtra",
        **amounts, "rounding": "0.00", "grand_total": f"{total:.2f}",
        "lines": [{"description": "Office Paper", "quantity": str(qty), "unit_price": str(unit_price),
                   "tax_rate": "18", **amounts, "total": f"{total:.2f}"}],
    }


def cases():
    for number in range(1, 151):
        invoice = sample(number)
        label, errors = "CLEAN", []
        if 111 <= number <= 120:
            label, errors = "BAD CHECKSUM", ["GSTIN_CHECKSUM"]
            gstin = invoice["supplier_gstin"]
            invoice["supplier_gstin"] = gstin[:-1] + ("A" if gstin[-1] != "A" else "B")
        elif 121 <= number <= 130:
            label, errors = "WRONG TAX SPLIT", ["LINE_TAX_SPLIT", "INVOICE_TAX_SPLIT"]
            line = invoice["lines"][0]
            if invoice["pos_code"] == "27":
                igst = Decimal(line["cgst"]) + Decimal(line["sgst"])
                taxes = {"cgst": "0.00", "sgst": "0.00", "igst": f"{igst:.2f}"}
            else:
                taxes = {"cgst": line["igst"], "sgst": "0.00", "igst": "0.00"}
            line.update(taxes)
            invoice.update(taxes)
        elif 131 <= number <= 140:
            label, errors = "INCORRECT TOTAL", ["GRAND_TOTAL"]
            invoice["grand_total"] = f"{Decimal(invoice['grand_total']) + 1:.2f}"
        elif number >= 141:
            label, errors = "DUPLICATE", ["DUPLICATE"]
            invoice = sample(number - 140)
        yield number, label, invoice, errors


def invoice_rows(invoice: dict, label: str) -> list[str]:
    rows = ["SYNTHETIC GST INVOICE", f"Test Case: {label}", ""]
    for field, value in invoice.items():
        if field != "lines":
            title = {
                "pos_code": "Place of Supply Code", "pos_name": "Place of Supply Name",
                "supplier_state": "Supplier State Code", "taxable": "Taxable Value",
            }.get(field, field.replace("_", " ").title().replace("Gstin", "GSTIN"))
            rows.append(f"{title}: {value}")
    rows.append("")
    for index, line in enumerate(invoice["lines"], 1):
        rows.append(f"Line {index}: " + " | ".join(line.values()))
    return rows


def write_text_pdf(target: Path, rows: list[str]):
    # A single-page PDF using standard Courier and a selectable content stream.
    def literal(row: str) -> str:
        return row.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    commands = "\n".join(f"({literal(row)}) Tj T*" for row in rows).encode("ascii")
    stream = b"BT /F1 10 Tf 16 TL 44 780 Td\n" + commands + b"\nET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
    ]
    data = bytearray(b"%PDF-1.4\n")
    positions = []
    for index, obj in enumerate(objects, 1):
        positions.append(len(data))
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    locator = len(data)
    data.extend(b"xref\n0 6\n0000000000 65535 f \n")
    data.extend(b"".join(b"%010d 00000 n \n" % offset for offset in positions))
    data.extend(b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % locator)
    target.write_bytes(data)


def font_pair():
    windows = Path(os.getenv("WINDIR", "C:/Windows")) / "Fonts" / "georgia.ttf"
    try:
        return ImageFont.truetype(str(windows if windows.exists() else "DejaVuSans.ttf"), 32)
    except OSError:
        return ImageFont.load_default(size=32)


def photograph(rows: list[str], font: ImageFont.ImageFont) -> Image.Image:
    page = Image.new("RGB", (1450, 830), (252, 249, 239))
    draw = ImageDraw.Draw(page)
    for index, row in enumerate(rows):
        draw.text((65, 58 + index * 39), row, font=font, fill=(20, 34, 31))
    return page.rotate(0.65, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=(100, 105, 101))


def generate(output: Path):
    output.mkdir(parents=True, exist_ok=True)
    font = font_pair()
    records = []
    for number, label, invoice, errors in cases():
        stem = f"{number:03d}-{label.lower().replace(' ', '-')}"
        rows = invoice_rows(invoice, label)
        pdf, photo = f"{stem}.pdf", f"{stem}.jpg"
        write_text_pdf(output / pdf, rows)
        image = photograph(rows, font)
        image.save(output / photo, quality=92)
        record = {"case": label, "pdf": pdf, "photo": photo, "client_id": 1, "year_id": 2,
                  "expected": invoice, "expected_errors": errors}
        if number == 2:
            record["scan"] = f"{stem}-scan.pdf"
            image.save(output / record["scan"], "PDF", resolution=160.0)
        records.append(record)
    (output / "manifest.json").write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("samples"))
    args = parser.parse_args()
    generate(args.output)
    print(f"Generated 150 invoice records, 150 text PDFs, 150 JPGs, and one scanned PDF in {args.output}.")


"""Measure the invoice fields emitted by the app on its synthetic fixtures."""

import argparse
import json
import os
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

from app.extraction import ReadError, ocr_command, read_document, structure

FORMATS = (
    ("pdf", "Selectable-text PDF"),
    ("photo", "Photo-style JPEG"),
    ("scan", "Image-only PDF"),
)
AMOUNTS = {
    "taxable", "cgst", "sgst", "igst", "rounding", "grand_total",
    "quantity", "unit_price", "tax_rate", "total",
}


def ocr_unavailable() -> str | None:
    try:
        method, command = ocr_command()
    except ReadError as exc:
        return str(exc)
    if method in {"Windows OCR", "RapidOCR"}:
        return None
    try:
        result = subprocess.run(
            [command, "--list-langs"], check=True, capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return "Tesseract could not list installed languages"
    if "eng" not in result.stdout.splitlines():
        return "Tesseract English language data unavailable"
    return None


def fields(invoice):
    """Yield one observation per expected header or line field."""
    for key, value in invoice.items():
        if key != "lines":
            yield ("Invoice", key, None), value
    for index, line in enumerate(invoice["lines"]):
        for key, value in line.items():
            yield ("Line item", key, index), value


def equal_field(key, actual, expected) -> bool:
    if actual is None:
        return False
    if key in AMOUNTS:
        return Decimal(actual) == Decimal(expected)
    return actual == expected


def extract_fixture(row, group, sample_dir):
    path = sample_dir / row[group]
    try:
        text, _ = read_document(path.read_bytes(), path.suffix.lower())
    except (OSError, ReadError):
        return row, None, {"Read error"}
    invoice, errors, _ = structure(text)
    return row, invoice, {code for code, _ in errors}


def measure(group, manifest, sample_dir, unavailable, workers):
    fixtures = [row for row in manifest if row.get(group)]
    expected = Counter((section, key) for row in fixtures
                       for (section, key, _), _value in fields(row["expected"]))
    matched = Counter()
    issues = Counter()
    complete_invoices = valid_invoices = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        extracted = pool.map(lambda row: extract_fixture(row, group, sample_dir), fixtures if not unavailable else ())
        for row, invoice, codes in extracted:
            if invoice is None:
                issues.update(codes)
                continue
            observations = dict(fields(row["expected"]))
            valid_invoices += 1
            actual = dict(fields(invoice.model_dump()))
            correct = 0
            for (section, key, index), value in observations.items():
                if equal_field(key, actual.get((section, key, index)), value):
                    matched[section, key] += 1
                    correct += 1
            if correct == len(observations) == len(actual):
                complete_invoices += 1
    return {
        "fixtures": len(fixtures),
        "attempted": 0 if unavailable else len(fixtures),
        "complete": complete_invoices,
        "schema_valid": valid_invoices,
        "expected": expected,
        "matched": matched,
        "issues": issues,
        "unavailable": unavailable,
    }


def score(result):
    if result["unavailable"]:
        return "Not measured"
    matched, expected = sum(result["matched"].values()), sum(result["expected"].values())
    return f"{matched:,}/{expected:,} ({matched / expected:.1%})" if expected else "No fixtures"


def report(results, mode, ocr_method):
    lines = [
        "# Extraction Accuracy on Synthetic GST Invoices",
        "",
        f"Extraction mode **{mode}**. The benchmark uses the repository manifest and the same "
        "document reader and strict invoice schema that the app uses.",
        f"OCR engine **{ocr_method}**.",
        "",
        "| Input | Fixtures | Attempted | Schema valid | Fully matched invoices | Matched fields |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for name, result in results:
        ran = result["attempted"]
        valid = result["schema_valid"] if ran else "-"
        complete = result["complete"] if ran else "-"
        lines.append(f"| {name} | {result['fixtures']} | {ran} | {valid} | {complete} | {score(result)} |")
    for name, result in results:
        lines.extend(("", f"## {name}", ""))
        if result["unavailable"]:
            lines.append(result["unavailable"] + ". Configure it using the setup instructions, then rerun this benchmark.")
            continue
        lines.extend(("| Section | Field | Matched | Expected |", "| --- | --- | ---: | ---: |"))
        for (section, key), total in result["expected"].items():
            lines.append(f"| {section} | {key} | {result['matched'][section, key]} | {total} |")
        if result["issues"]:
            counts = ", ".join(f"{key} {value}" for key, value in result["issues"].items())
            lines.extend(("", f"Extraction errors by code were {counts}."))
    lines.extend((
        "",
        "## How the score is calculated",
        "",
        "Each expected invoice header and line-item value counts once. Text fields use exact "
        "equality. Numeric fields use Decimal equality, allowing differences in trailing zeros. "
        "Line items are matched by their order in the invoice. Read and schema failures count as "
        "missed fields for every expected value on that file. A fully matched invoice also has "
        "the expected number of fields and line items.",
        "",
        "The fixtures share one synthetic layout. The expected values include the planted invoice "
        "errors exactly as printed. The automated test suite covers invoice validation. "
        "The sample-mode result measures the built-in parser. "
        "This report records one extraction mode at a time. Use the model command below to "
        "measure a real model after configuring its endpoint and name.",
        "",
        "## Reproduce",
        "",
        chr(96) * 3 + "powershell",
        r"& .\.venv\Scripts\python.exe -m scripts.measure_accuracy --output EXTRACTION_ACCURACY.md",
        r"& .\.venv\Scripts\python.exe -m scripts.measure_accuracy --mode model --output MODEL_ACCURACY.md",
        chr(96) * 3,
        "",
    ))
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=Path, default=Path("samples"))
    parser.add_argument("--mode", choices=("sample", "model"), default="sample")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 9), default=1)
    args = parser.parse_args()

    load_dotenv()
    os.environ["EXTRACTION_MODE"] = args.mode
    manifest = json.loads((args.samples / "manifest.json").read_text(encoding="utf-8"))
    if not manifest:
        parser.error("the synthetic fixture manifest is empty")
    model_ready = args.mode != "model" or (os.getenv("LLM_BASE_URL") and os.getenv("LLM_MODEL"))
    model_blocker = None if model_ready else "Model endpoint or name unavailable"
    ocr_blocker = ocr_unavailable()
    results = [
        (label, measure(group, manifest, args.samples, model_blocker or (ocr_blocker if group != "pdf" else None), args.workers))
        for group, label in FORMATS
    ]
    markdown = report(results, args.mode, ocr_command()[0] if not ocr_blocker else "Unavailable")
    if args.output:
        args.output.write_text(markdown, encoding="utf-8")
    print(markdown)


if __name__ == "__main__":
    main()

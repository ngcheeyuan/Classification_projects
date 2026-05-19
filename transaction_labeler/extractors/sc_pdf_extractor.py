"""Parse Standard Chartered Singapore credit card statement PDFs."""

import argparse
import json
import re
import uuid
from pathlib import Path

import pdfplumber
from dateutil import parser as dateutil_parser

STATEMENTS_DIR = Path(__file__).parent.parent / "data" / "raw" / "statements"
OUTPUT_PATH = Path(__file__).parent.parent / "data" / "extracted" / "sc_transactions.json"

_TABLE_SETTINGS = {
    "vertical_strategy": "lines",
    "horizontal_strategy": "lines",
    "snap_tolerance": 3,
    "join_tolerance": 3,
    "edge_min_length": 3,
}

# Rows whose description matches these are informational — not real transactions
_SKIP_RE = re.compile(
    r"^\s*(BALANCE FROM PREVIOUS STATEMENT|NEW BALANCE|MINIMUM PAYMENT DUE)\s*$",
    re.IGNORECASE,
)

# Strip "Transaction Ref XXXXXXX" (and anything after) from description
_REF_RE = re.compile(r"\s*Transaction Ref\s+\S+.*$", re.IGNORECASE | re.DOTALL)

# Foreign currency note appended to amount cell, e.g. "345.25\nHKD 2,047.88"
_FOREIGN_CCY_RE = re.compile(r"\n?[A-Z]{3}\s+[\d,]+\.?\d*\s*$")


def _parse_amount(raw: str | None, cr_flag: str | None = None) -> tuple[float, str] | None:
    """
    Parse an SC credit card amount string.
    Returns (amount_float, direction) or None if the cell is empty.

    SC puts "CR" in a separate 5th column (cr_flag), but some PDFs may append it
    directly to the amount string — both forms are handled.
    """
    if not raw or not raw.strip():
        return None
    # Strip any foreign-currency footnote that pdfplumber may merge into the cell
    cleaned = _FOREIGN_CCY_RE.sub("", raw).strip()
    # CR may be in the amount string itself or in the adjacent cr_flag column
    is_credit = cleaned.upper().endswith("CR") or (cr_flag or "").strip().upper() == "CR"
    if cleaned.upper().endswith("CR"):
        cleaned = cleaned[:-2].strip()
    try:
        return float(cleaned.replace(",", "")), "credit" if is_credit else "debit"
    except ValueError:
        return None


def _clean_description(raw: str | None) -> str:
    """Remove Transaction Ref suffix; collapse whitespace."""
    if not raw:
        return ""
    return re.sub(r"\s+", " ", _REF_RE.sub("", raw)).strip()


def _detect_header_row(row: list) -> dict | None:
    """
    Return a col_map dict if this row is the SC transaction table header, else None.

    The SC PDF renders "Transaction Date" as a None cell in pdfplumber (the text
    is split visually from the rest of the header). Detection therefore only requires
    "Posting Date" and "Description" to be present in the row.

    Observed layout: [None/txn_date, 'Posting\\nDate', 'Description', None/amount, ...]
    """
    cells = [str(c or "").strip().lower() for c in row]
    has_posting     = any("posting" in c for c in cells)
    has_description = any("description" in c for c in cells)

    if not (has_posting and has_description):
        return None

    col_map: dict[str, int] = {}
    col_map["txn_date"] = 0  # always the first column

    for i, c in enumerate(cells):
        if "posting" in c:
            col_map.setdefault("posting_date", i)
        if "description" in c:
            col_map["description"] = i
        if "amount" in c or "sgd" in c:
            col_map.setdefault("amount", i)

    # Amount header is also None in this PDF — fall back to col after description
    if "amount" not in col_map and "description" in col_map:
        col_map["amount"] = col_map["description"] + 1

    # SC puts "CR" in its own column immediately after the amount
    if "amount" in col_map:
        col_map["cr_flag"] = col_map["amount"] + 1

    return col_map if "description" in col_map and "amount" in col_map else None


def _infer_statement_year_and_month(pdf) -> tuple[int, int]:
    """
    Read the first page text to find "Statement Date : DD MMM YYYY".
    Falls back to current year if not found.
    Returns (year, month).
    """
    try:
        text = pdf.pages[0].extract_text() or ""
        m = re.search(r"Statement Date\s*:\s*(\d{1,2}\s+\w+\s+\d{4})", text, re.IGNORECASE)
        if m:
            dt = dateutil_parser.parse(m.group(1))
            return dt.year, dt.month
    except Exception:
        pass
    from datetime import date
    today = date.today()
    return today.year, today.month


def _parse_txn_date(raw: str, stmt_year: int, stmt_month: int) -> str | None:
    """
    Parse a date like "13 Apr" using the statement year.
    If the transaction month is later than the statement month, it belongs to
    the prior year (handles Dec transactions in a Jan statement).
    """
    raw = raw.strip()
    if not raw:
        return None
    for fmt in ("%d %b %Y", "%d %b", "%d/%m/%Y", "%d/%m"):
        try:
            from datetime import datetime
            if "%Y" not in fmt:
                dt = datetime.strptime(raw, fmt)
                year = stmt_year - 1 if dt.month > stmt_month else stmt_year
                dt = dt.replace(year=year)
            else:
                dt = datetime.strptime(raw, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    try:
        dt = dateutil_parser.parse(f"{raw} {stmt_year}")
        if dt.month > stmt_month:
            dt = dt.replace(year=stmt_year - 1)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return None


def _cell(row: list, col_map: dict, key: str) -> str:
    idx = col_map.get(key)
    if idx is None or idx >= len(row) or row[idx] is None:
        return ""
    return str(row[idx]).strip()


def extract_sc_transactions(
    pdf_path: Path,
    output_path: Path | None = None,
    password: str | None = None,
) -> list[dict]:
    """Extract transactions from a single SC credit card PDF statement."""
    try:
        pdf = pdfplumber.open(str(pdf_path), **({"password": password} if password else {}))
    except Exception as e:
        if "password" in str(e).lower():
            pwd = input(f"PDF {pdf_path.name} is password-protected. Enter password: ")
            pdf = pdfplumber.open(str(pdf_path), password=pwd)
        else:
            raise

    transactions = []
    prev_txn = None     # for multi-line description continuation rows
    col_map = None

    with pdf:
        stmt_year, stmt_month = _infer_statement_year_and_month(pdf)

        for page in pdf.pages:
            tables = page.extract_tables(_TABLE_SETTINGS)
            for table in tables:
                for row in table:
                    if not row:
                        continue

                    # Detect (or re-detect) the header row
                    detected = _detect_header_row(row)
                    if detected:
                        col_map = detected
                        prev_txn = None
                        continue

                    if col_map is None:
                        continue

                    txn_date_raw  = _cell(row, col_map, "txn_date")
                    description   = _cell(row, col_map, "description")
                    amount_raw    = _cell(row, col_map, "amount")
                    cr_flag_raw   = _cell(row, col_map, "cr_flag")

                    # Continuation row: no date, append extra description text to previous
                    if not txn_date_raw and prev_txn and description:
                        extra = _clean_description(description)
                        if extra:
                            prev_txn["raw_description"] += " " + extra
                        continue

                    if not txn_date_raw or not description:
                        continue

                    if _SKIP_RE.match(description):
                        continue

                    date = _parse_txn_date(txn_date_raw, stmt_year, stmt_month)
                    if not date:
                        continue

                    parsed_amount = _parse_amount(amount_raw, cr_flag_raw)
                    if parsed_amount is None:
                        continue
                    amount, direction = parsed_amount

                    counterparty = _clean_description(description)
                    raw_desc = description  # keep original including Transaction Ref

                    txn = {
                        "id": str(uuid.uuid4()),
                        "source": "standard_chartered",
                        "date": date,
                        "amount": amount,
                        "direction": direction,
                        "counterparty": counterparty,
                        "raw_description": raw_desc,
                        "label": None,
                        "notes": "",
                    }
                    transactions.append(txn)
                    prev_txn = txn

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(transactions, indent=2, ensure_ascii=False))

    return transactions


def _dedup_key(txn: dict) -> str:
    return f"{txn['date']}|{txn['amount']:.2f}|{txn['direction']}|{txn['counterparty'][:30].lower()}"


def batch_extract_sc_transactions(
    statements_dir: Path = STATEMENTS_DIR,
    output_path: Path = OUTPUT_PATH,
    force: bool = False,
) -> list[dict]:
    if output_path.exists() and not force:
        ans = input(f"{output_path} already exists. Overwrite? [y/N] ")
        if ans.strip().lower() != "y":
            print("Skipping. Loading existing file.")
            return json.loads(output_path.read_text())

    pdfs = sorted(statements_dir.glob("*.pdf"))
    if not pdfs:
        print(f"No PDF files found in {statements_dir}")
        return []

    all_txns: list[dict] = []
    seen: set[str] = set()
    for pdf_path in pdfs:
        print(f"  Processing {pdf_path.name}…")
        txns = extract_sc_transactions(pdf_path)
        added = 0
        for t in txns:
            key = _dedup_key(t)
            if key not in seen:
                seen.add(key)
                all_txns.append(t)
                added += 1
        print(f"    {len(txns)} parsed, {added} new (running total: {len(all_txns)})")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(all_txns, indent=2, ensure_ascii=False))
    print(f"Written {len(all_txns)} transactions to {output_path}")
    return all_txns


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Extract Standard Chartered transactions from PDF statements")
    ap.add_argument("--force", action="store_true", help="Overwrite existing output without prompting")
    ap.add_argument("pdf", nargs="?", help="Single PDF to process (default: all PDFs in data/raw/statements/)")
    args = ap.parse_args()

    if args.pdf:
        txns = extract_sc_transactions(Path(args.pdf))
        print(f"Extracted {len(txns)} transactions:")
        for t in txns:
            print(f"  {t['date']}  {t['direction']:6}  SGD {t['amount']:8.2f}  {t['counterparty']}")
    else:
        batch_extract_sc_transactions(force=args.force)

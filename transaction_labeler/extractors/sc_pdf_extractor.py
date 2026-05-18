"""Parse Standard Chartered Singapore bank statement PDFs."""

import argparse
import json
import re
import uuid
from pathlib import Path

import pdfplumber
from dateutil import parser as dateutil_parser

STATEMENTS_DIR = Path(__file__).parent.parent / "data" / "raw" / "statements"
OUTPUT_PATH = Path(__file__).parent.parent / "data" / "extracted" / "sc_transactions.json"

_BALANCE_SKIP = re.compile(r"BALANCE\s+(B/F|C/F|BROUGHT FORWARD|CARRIED FORWARD)", re.IGNORECASE)
_TABLE_SETTINGS = {
    "vertical_strategy": "lines",
    "horizontal_strategy": "lines",
    "snap_tolerance": 3,
    "join_tolerance": 3,
    "edge_min_length": 3,
}


def _parse_amount(val: str | None) -> float | None:
    if not val or not val.strip():
        return None
    cleaned = val.replace(",", "").replace(" ", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def _detect_header_row(row: list) -> dict | None:
    """Return col_map if this row is the SC transaction table header."""
    cells = [str(c).strip().lower() if c else "" for c in row]
    joined = " ".join(cells)
    if "transaction date" not in joined and "trans date" not in joined:
        return None
    if "description" not in joined:
        return None

    col_map = {}
    for i, c in enumerate(cells):
        if "transaction date" in c or "trans date" in c:
            col_map["txn_date"] = i
        elif "value date" in c or "val date" in c:
            col_map["val_date"] = i
        elif "description" in c:
            col_map["description"] = i
        elif "withdrawal" in c:
            col_map["withdrawals"] = i
        elif "deposit" in c:
            col_map["deposits"] = i
        elif "balance" in c:
            col_map["balance"] = i
    return col_map if "txn_date" in col_map and "description" in col_map else None


def _infer_year(pdf_path: Path, pdf) -> int:
    """Infer the statement year from filename or PDF metadata."""
    name = pdf_path.stem
    m = re.search(r"(20\d{2})", name)
    if m:
        return int(m.group(1))
    creation = (pdf.metadata or {}).get("CreationDate", "")
    m2 = re.search(r"(20\d{2})", creation)
    if m2:
        return int(m2.group(1))
    from datetime import date
    return date.today().year


def _parse_date(raw: str, year: int) -> str | None:
    raw = raw.strip()
    if not raw:
        return None
    for fmt in ("%d %b %Y", "%d %b", "%d/%m/%Y", "%d/%m"):
        try:
            from datetime import datetime
            if "%Y" not in fmt:
                dt = datetime.strptime(raw, fmt).replace(year=year)
            else:
                dt = datetime.strptime(raw, fmt)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    try:
        return dateutil_parser.parse(f"{raw} {year}").strftime("%Y-%m-%d")
    except Exception:
        return None


def extract_sc_transactions(
    pdf_path: Path,
    output_path: Path | None = None,
    password: str | None = None,
) -> list[dict]:
    """Extract transactions from a single SC PDF statement."""
    try:
        open_kwargs = {"password": password} if password else {}
        pdf = pdfplumber.open(str(pdf_path), **open_kwargs)
    except Exception as e:
        if "password" in str(e).lower():
            pwd = input(f"PDF {pdf_path.name} is password-protected. Enter password: ")
            pdf = pdfplumber.open(str(pdf_path), password=pwd)
        else:
            raise

    transactions = []
    year = _infer_year(pdf_path, pdf)
    prev_txn = None
    col_map = None

    with pdf:
        for page in pdf.pages:
            tables = page.extract_tables(_TABLE_SETTINGS)
            for table in tables:
                for row in table:
                    if not row:
                        continue

                    # Try to detect the header row and update col_map
                    detected = _detect_header_row(row)
                    if detected:
                        col_map = detected
                        continue

                    if col_map is None:
                        continue

                    def cell(key):
                        idx = col_map.get(key)
                        return str(row[idx]).strip() if idx is not None and idx < len(row) and row[idx] else ""

                    txn_date_raw = cell("txn_date")
                    description = cell("description")

                    # Continuation row: no date, append description to previous
                    if not txn_date_raw and prev_txn and description:
                        prev_txn["raw_description"] += " " + description
                        prev_txn["counterparty"] += " " + description
                        continue

                    if not txn_date_raw or not description:
                        continue

                    if _BALANCE_SKIP.search(description):
                        continue

                    date = _parse_date(txn_date_raw, year)
                    if not date:
                        continue

                    withdrawal = _parse_amount(cell("withdrawals"))
                    deposit = _parse_amount(cell("deposits"))

                    if withdrawal:
                        amount, direction = withdrawal, "debit"
                    elif deposit:
                        amount, direction = deposit, "credit"
                    else:
                        continue  # balance-only row

                    txn = {
                        "id": str(uuid.uuid4()),
                        "source": "standard_chartered",
                        "date": date,
                        "amount": amount,
                        "direction": direction,
                        "counterparty": description,
                        "raw_description": description,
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

    all_txns = []
    seen = set()
    for pdf_path in pdfs:
        print(f"  Processing {pdf_path.name}…")
        txns = extract_sc_transactions(pdf_path)
        for t in txns:
            key = _dedup_key(t)
            if key not in seen:
                seen.add(key)
                all_txns.append(t)
        print(f"    {len(txns)} transactions (running unique total: {len(all_txns)})")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(all_txns, indent=2, ensure_ascii=False))
    print(f"Written {len(all_txns)} transactions to {output_path}")
    return all_txns


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Extract Standard Chartered transactions from PDF statements")
    ap.add_argument("--force", action="store_true", help="Overwrite existing output without prompting")
    args = ap.parse_args()
    batch_extract_sc_transactions(force=args.force)

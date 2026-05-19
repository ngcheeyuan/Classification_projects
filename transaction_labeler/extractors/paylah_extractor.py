"""Fetch and parse Paylah transaction notification emails from Gmail (DBS sender)."""

import argparse
import base64
import json
import re
import uuid
from pathlib import Path

from bs4 import BeautifulSoup
from dateutil import parser as dateutil_parser, tz

from gmail_auth import get_gmail_service

SGT = tz.gettz("Asia/Singapore")
OUTPUT_PATH = Path(__file__).parent.parent / "data" / "extracted" / "paylah_transactions.json"

# Split the email body into per-transaction blocks at each "Transaction Ref:" boundary.
_BLOCK_SPLIT_RE = re.compile(r"(?=Transaction Ref:\s*\S)", re.IGNORECASE)

# Field extractors applied within a single block (no cross-block ambiguity).
_REF_RE     = re.compile(r"Transaction Ref:\s*(\S+)", re.IGNORECASE)
_TYPE_RE    = re.compile(r"PayLah!\s+(.+?)\s+dated\s+\d", re.IGNORECASE)
_DATE_RE    = re.compile(r"Date\s*&\s*Time\s*[:\|]\s*(\d{1,2}\s+\w+\s+\d{1,2}:\d{2})", re.IGNORECASE)
_AMOUNT_RE  = re.compile(r"Amount\s*[:\|]\s*SGD\s*([\d,]+\.?\d*)", re.IGNORECASE)
_FROM_RE    = re.compile(r"From\s*[:\|]\s*(.+?)(?=\n|To\s*[:\|])", re.IGNORECASE | re.DOTALL)
_TO_RE      = re.compile(r"To\s*[:\|]\s*(.+?)(?=\n|$)", re.IGNORECASE)

_WALLET_RE  = re.compile(r"PayLah!\s+Wallet", re.IGNORECASE)


def _parse_amount(raw: str) -> float:
    return float(raw.replace(",", "").strip())


def decode_email_body(message: dict) -> str:
    """Walk MIME parts to find HTML (or plain text) body and base64url-decode it."""
    payload = message.get("payload", {})

    def _find(part):
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime in ("text/html", "text/plain"):
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace"), mime
        for sub in part.get("parts", []):
            result = _find(sub)
            if result:
                return result
        return None, None

    content, mime = _find(payload)
    return content or "", mime or ""


def _email_year(message: dict) -> int:
    """Extract the calendar year from the RFC 2822 Date header."""
    headers = {h["name"]: h["value"] for h in message["payload"].get("headers", [])}
    raw = headers.get("Date", "")
    try:
        return dateutil_parser.parse(raw).astimezone(SGT).year
    except Exception:
        from datetime import date
        return date.today().year


def _extract_text(message: dict) -> str:
    """Convert email body to normalised plain text (newlines preserved)."""
    content, mime = decode_email_body(message)
    if not content:
        return ""
    if "html" in mime:
        soup = BeautifulSoup(content, "lxml")
        for tag in soup.find_all(["br", "p", "tr", "td", "div"]):
            tag.insert_after("\n")
        text = soup.get_text(separator=" ")
    else:
        text = content
    return re.sub(r"[ \t]+", " ", text)


def _parse_block(block: str, year: int) -> dict | None:
    """Parse a single transaction block string into a unified transaction dict."""
    ref_m    = _REF_RE.search(block)
    type_m   = _TYPE_RE.search(block)
    date_m   = _DATE_RE.search(block)
    amount_m = _AMOUNT_RE.search(block)
    from_m   = _FROM_RE.search(block)
    to_m     = _TO_RE.search(block)

    if not (ref_m and date_m and amount_m and from_m and to_m):
        return None

    ref        = ref_m.group(1).strip()
    txn_type   = type_m.group(1).strip() if type_m else "Transfer"
    date_str   = date_m.group(1).strip()
    amount_str = amount_m.group(1).strip()
    from_val   = from_m.group(1).strip()
    to_val     = to_m.group(1).strip()

    try:
        date = dateutil_parser.parse(f"{date_str} {year}").strftime("%Y-%m-%d")
    except Exception:
        date = f"{year}-01-01"

    if _WALLET_RE.search(from_val):
        direction, counterparty = "debit", to_val
    elif _WALLET_RE.search(to_val):
        direction, counterparty = "credit", from_val
    else:
        direction, counterparty = "debit", to_val

    counterparty = counterparty.rstrip(".,!").strip()

    return {
        "id": str(uuid.uuid4()),
        "source": "paylah",
        "date": date,
        "amount": _parse_amount(amount_str),
        "direction": direction,
        "counterparty": counterparty,
        "raw_description": f"[{txn_type}] Ref:{ref} From:{from_val} To:{to_val}",
        "label": None,
        "notes": "",
    }


def parse_paylah_email(message: dict) -> list[dict]:
    """
    Parse one Gmail message into a list of transaction dicts.
    A single email may contain multiple transaction blocks.
    """
    text = _extract_text(message)
    if not text:
        return []

    year = _email_year(message)

    # Split into per-transaction blocks at each "Transaction Ref:" boundary
    blocks = _BLOCK_SPLIT_RE.split(text)
    transactions = []
    for block in blocks:
        txn = _parse_block(block, year)
        if txn:
            transactions.append(txn)

    return transactions


def fetch_paylah_emails(service, max_results: int = 500) -> list[dict]:
    """Retrieve all DBS PayLah transaction alert emails from Gmail."""
    # DBS sends from a dbs.com address; subject contains "Transaction Alerts" and "PayLah"
    query = 'subject:"Transaction Alerts" "PayLah"'
    messages = []
    page_token = None

    while True:
        kwargs = {
            "userId": "me",
            "q": query,
            "maxResults": min(max_results - len(messages), 100),
        }
        if page_token:
            kwargs["pageToken"] = page_token
        resp = service.users().messages().list(**kwargs).execute()
        batch = resp.get("messages", [])
        for meta in batch:
            msg = service.users().messages().get(
                userId="me", id=meta["id"], format="full"
            ).execute()
            messages.append(msg)
        page_token = resp.get("nextPageToken")
        if not page_token or len(messages) >= max_results:
            break

    return messages


def extract_paylah_transactions(
    service=None,
    output_path: Path = OUTPUT_PATH,
    force: bool = False,
) -> list[dict]:
    if output_path.exists() and not force:
        ans = input(f"{output_path} already exists. Overwrite? [y/N] ")
        if ans.strip().lower() != "y":
            print("Skipping. Loading existing file.")
            return json.loads(output_path.read_text())

    if service is None:
        service = get_gmail_service()

    print("Fetching PayLah transaction emails from Gmail…")
    raw_messages = fetch_paylah_emails(service)
    print(f"  {len(raw_messages)} emails fetched.")

    transactions = []
    for msg in raw_messages:
        txns = parse_paylah_email(msg)
        transactions.extend(txns)

    print(f"  {len(transactions)} transactions parsed.")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(transactions, indent=2, ensure_ascii=False))
    print(f"  Written to {output_path}")
    return transactions


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Extract Paylah transactions from Gmail")
    ap.add_argument("--force", action="store_true", help="Overwrite existing output without prompting")
    args = ap.parse_args()
    extract_paylah_transactions(force=args.force)

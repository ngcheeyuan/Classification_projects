"""Fetch and parse Paylah transaction notification emails from Gmail."""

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

# Patterns ordered by specificity
_PATTERNS = [
    # "You sent SGD 12.50 to Tan Ah Kow"
    ("debit", re.compile(
        r"You sent\s+SGD\s+([\d,]+\.?\d*)\s+to\s+(.+?)(?:[\.!]|$)", re.IGNORECASE
    )),
    # "You paid McDonald's SGD 5.00"  or  "You paid SGD 5.00 to McDonald's"
    ("debit", re.compile(
        r"You paid\s+(?:SGD\s+([\d,]+\.?\d*)\s+to\s+(.+?)|(.+?)\s+SGD\s+([\d,]+\.?\d*))(?:[\.!]|$)",
        re.IGNORECASE
    )),
    # "You received SGD 8.00 from John Lim"
    ("credit", re.compile(
        r"You received\s+SGD\s+([\d,]+\.?\d*)\s+from\s+(.+?)(?:[\.!]|$)", re.IGNORECASE
    )),
    # "top up of SGD 200.00" / "top-up of SGD 200"
    ("credit", re.compile(
        r"top[- ]up of\s+SGD\s+([\d,]+\.?\d*)", re.IGNORECASE
    )),
]


def _parse_amount(raw: str) -> float:
    return float(raw.replace(",", "").strip())


def _clean_counterparty(name: str) -> str:
    return name.strip().rstrip(".,!").strip()


def decode_email_body(message: dict) -> str:
    """Walk MIME parts to find HTML (or plain text) body; base64url-decode it."""
    payload = message.get("payload", {})

    def _find_html(part):
        mime = part.get("mimeType", "")
        if mime == "text/html" and part.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
        if mime == "text/plain" and part.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
        for sub in part.get("parts", []):
            result = _find_html(sub)
            if result:
                return result
        return None

    return _find_html(payload) or ""


def parse_paylah_email(message: dict) -> dict | None:
    """Parse a Gmail message into a unified transaction dict, or None if not a transaction."""
    headers = {h["name"]: h["value"] for h in message["payload"].get("headers", [])}

    subject = headers.get("Subject", "")
    if not re.search(r"paylah|SGD", subject, re.IGNORECASE):
        return None

    raw_date = headers.get("Date", "")
    try:
        date = dateutil_parser.parse(raw_date).astimezone(SGT).strftime("%Y-%m-%d")
    except Exception:
        date = "unknown"

    html = decode_email_body(message)
    soup = BeautifulSoup(html, "lxml")
    text = " ".join(soup.get_text(separator=" ").split())  # normalise whitespace

    for direction, pattern in _PATTERNS:
        m = pattern.search(text)
        if not m:
            continue

        groups = [g for g in m.groups() if g is not None]
        if direction == "debit" and "paid" in pattern.pattern.lower() and len(groups) == 2:
            # handles both "paid SGD X to Name" and "paid Name SGD X"
            amount_str, counterparty = groups[0], groups[1]
        elif len(groups) >= 2:
            amount_str, counterparty = groups[0], groups[1]
        elif len(groups) == 1:
            amount_str = groups[0]
            counterparty = "PayLah Top-up"
        else:
            continue

        return {
            "id": str(uuid.uuid4()),
            "source": "paylah",
            "date": date,
            "amount": _parse_amount(amount_str),
            "direction": direction,
            "counterparty": _clean_counterparty(counterparty),
            "raw_description": text[:500],
            "label": None,
            "notes": "",
        }

    return None


def fetch_paylah_emails(service, max_results: int = 500) -> list[dict]:
    """Retrieve all Paylah notification emails from Gmail."""
    query = "from:noreply@paylah.app OR from:paylah subject:SGD"
    messages = []
    page_token = None

    while True:
        kwargs = {"userId": "me", "q": query, "maxResults": min(max_results - len(messages), 100)}
        if page_token:
            kwargs["pageToken"] = page_token
        resp = service.users().messages().list(**kwargs).execute()
        batch = resp.get("messages", [])
        for meta in batch:
            msg = service.users().messages().get(userId="me", id=meta["id"], format="full").execute()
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

    print("Fetching Paylah emails from Gmail…")
    raw_messages = fetch_paylah_emails(service)
    print(f"  {len(raw_messages)} emails fetched.")

    transactions = []
    for msg in raw_messages:
        txn = parse_paylah_email(msg)
        if txn:
            transactions.append(txn)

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

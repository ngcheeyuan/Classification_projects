"""Merge, deduplicate, and sort extracted transactions into a single JSON."""

import argparse
import json
import uuid
from pathlib import Path

EXTRACTED_DIR = Path(__file__).parent / "data" / "extracted"
OUTPUT_PATH = EXTRACTED_DIR / "all_transactions.json"


def _dedup_key(txn: dict) -> str:
    return f"{txn['date']}|{txn['amount']:.2f}|{txn['direction']}|{txn['counterparty'][:20].lower()}"


def load_extracted_transactions(extracted_dir: Path = EXTRACTED_DIR) -> list[dict]:
    all_txns = []
    for f in sorted(extracted_dir.glob("*.json")):
        if f.name == "all_transactions.json":
            continue
        data = json.loads(f.read_text())
        all_txns.extend(data)
        print(f"  Loaded {len(data)} transactions from {f.name}")
    return all_txns


def backfill_existing_labels(transactions: list[dict], existing_path: Path) -> list[dict]:
    """Copy label/notes from a previous all_transactions.json into new records."""
    if not existing_path.exists():
        return transactions

    existing = json.loads(existing_path.read_text())
    label_map = {_dedup_key(t): {"label": t.get("label"), "notes": t.get("notes", "")}
                 for t in existing if t.get("label")}

    for txn in transactions:
        key = _dedup_key(txn)
        if key in label_map and txn.get("label") is None:
            txn["label"] = label_map[key]["label"]
            txn["notes"] = label_map[key]["notes"]

    recovered = sum(1 for t in transactions if t.get("label"))
    if recovered:
        print(f"  Backfilled {recovered} existing labels from {existing_path.name}")
    return transactions


def merge_transactions(
    extracted_dir: Path = EXTRACTED_DIR,
    output_path: Path = OUTPUT_PATH,
    prefer_source: str = "paylah",
    force: bool = False,
) -> list[dict]:
    if output_path.exists() and not force:
        ans = input(f"{output_path} already exists. Overwrite? [y/N] ")
        if ans.strip().lower() != "y":
            print("Skipping.")
            return json.loads(output_path.read_text())

    print("Loading extracted transactions…")
    raw = load_extracted_transactions(extracted_dir)
    print(f"  {len(raw)} total records before deduplication.")

    # Deduplicate: on collision keep preferred source
    deduped: dict[str, dict] = {}
    for txn in raw:
        key = _dedup_key(txn)
        if key not in deduped:
            deduped[key] = txn
        elif txn["source"] == prefer_source:
            # Preserve any existing label from the displaced record
            displaced = deduped[key]
            if not txn.get("label") and displaced.get("label"):
                txn["label"] = displaced["label"]
                txn["notes"] = displaced.get("notes", "")
            deduped[key] = txn

    transactions = list(deduped.values())
    print(f"  {len(transactions)} unique transactions after deduplication.")

    # Assign stable IDs for any record missing one
    for txn in transactions:
        if not txn.get("id"):
            txn["id"] = str(uuid.uuid4())

    # Backfill labels from a previous run
    transactions = backfill_existing_labels(transactions, output_path)

    # Sort most-recent first
    transactions.sort(key=lambda t: t["date"], reverse=True)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(transactions, indent=2, ensure_ascii=False))
    print(f"Written {len(transactions)} transactions to {output_path}")
    return transactions


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Merge extracted transactions into all_transactions.json")
    ap.add_argument("--force", action="store_true", help="Overwrite existing output without prompting")
    args = ap.parse_args()
    merge_transactions(force=args.force)

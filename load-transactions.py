#!/usr/bin/env python3
"""Load bank / credit-card CSV exports into a single SQLite table.

    python3 load.py out.sqlite *.csv [name=path.csv ...] [--replace]

One generic pass handles every file: the header row is found by matching
column aliases (preamble lines above it are skipped), amounts are normalized
so that POSITIVE = MONEY OUT, and every original column is kept as JSON in
`raw`. Categorizing / summarizing is left to SQL.

To support a new bank, usually just add its column names to ALIASES.
"""
import argparse
import csv
import json
import re
import sqlite3
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

# Lower-cased header names per field, in order of preference.
ALIASES = {
    "date": ["transaction date", "trans date", "trans. date", "date",
             "posted date", "post date", "posting date"],
    "description": ["description", "payee", "merchant", "name", "original description"],
    "amount": ["amount"],
    "debit": ["debit", "withdrawal", "withdrawals"],
    "credit": ["credit", "deposit", "deposits"],
    "category": ["category"],
}
DATE_FORMATS = ["%m/%d/%Y", "%Y-%m-%d", "%m/%d/%y", "%Y/%m/%d"]
HEADER_SCAN_ROWS = 20

SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    id              INTEGER PRIMARY KEY,
    account         TEXT NOT NULL,
    source_file     TEXT NOT NULL,
    date            TEXT NOT NULL,   -- ISO YYYY-MM-DD
    description     TEXT,
    amount          REAL NOT NULL,   -- positive = money out
    source_category TEXT,
    raw             TEXT             -- JSON of the original row
);
CREATE INDEX IF NOT EXISTS idx_txn_account_date ON transactions(account, date);
"""


def map_header(row):
    """Return {field: column index} if `row` looks like a header, else None."""
    cols = {c.strip().lower(): i for i, c in enumerate(row)}
    found = {}
    for field, names in ALIASES.items():
        for name in names:
            if name in cols:
                found[field] = cols[name]
                break
    has_amount = "amount" in found or ("debit" in found and "credit" in found)
    return found if "date" in found and has_amount else None


def parse_date(s):
    s = s.strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def parse_amount(s):
    """'$1,234.50' -> Decimal; '(12.00)' -> -12.00; '' -> None."""
    s = (s or "").strip().replace("$", "").replace(",", "").replace('"', "")
    if not s:
        return None
    neg = s.startswith("(") and s.endswith(")")
    try:
        v = Decimal(s.strip("()"))
    except InvalidOperation:
        return None
    return -v if neg else v


def account_name(path):
    stem = Path(path).stem.lower()
    stem = re.sub(r"[-_ ]?(tmp|activity|export|transactions|\d{4}([-_]\d{2}){0,2})\b", "", stem)
    return stem.strip("-_ ") or Path(path).stem


def read_file(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    for i, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        cols = map_header(row)
        if cols:
            return [c.strip() for c in row], cols, rows[i + 1:]
    raise ValueError(f"no recognizable header in first {HEADER_SCAN_ROWS} rows")


def get(row, cols, field):
    i = cols.get(field)
    return row[i] if i is not None and i < len(row) else ""


def load_file(path, account):
    header, cols, body = read_file(path)
    split = "amount" not in cols
    parsed, skipped = [], 0
    for row in body:
        if not any(c.strip() for c in row):
            continue
        date = parse_date(get(row, cols, "date"))
        if split:
            debit, credit = parse_amount(get(row, cols, "debit")), parse_amount(get(row, cols, "credit"))
            amount = None if debit is None and credit is None else abs(debit or 0) - abs(credit or 0)
        else:
            amount = parse_amount(get(row, cols, "amount"))
        if date is None or amount is None:
            skipped += 1
            continue
        raw = {h: v for h, v in zip(header, row) if h and v.strip()}
        parsed.append([account, str(path), date, get(row, cols, "description").strip(),
                       amount, get(row, cols, "category").strip() or None, json.dumps(raw)])

    flipped = False
    if not split:
        neg = sum(1 for p in parsed if p[4] < 0)
        pos = sum(1 for p in parsed if p[4] > 0)
        if neg > pos:  # most rows are spending, so spending is negative here
            flipped = True
            for p in parsed:
                p[4] = -p[4]
    for p in parsed:
        p[4] = float(p[4])

    used = ", ".join(f"{k}={header[i]!r}" for k, i in cols.items())
    mode = "debit/credit" if split else ("amount, flipped" if flipped else "amount")
    return parsed, skipped, f"[{mode}] {used}"


def parse_target(arg):
    if "=" in arg and not Path(arg).exists():
        name, path = arg.split("=", 1)
        return name, path
    return account_name(arg), arg


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db", help="SQLite file to create/append to")
    ap.add_argument("files", nargs="+", help="CSV paths, optionally as account=path")
    ap.add_argument("--replace", action="store_true",
                    help="delete existing rows for each loaded account first")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.executescript(SCHEMA)
    targets = [parse_target(a) for a in args.files]
    failed = False
    with con:
        if args.replace:
            for account in {a for a, _ in targets}:
                con.execute("DELETE FROM transactions WHERE account = ?", (account,))
        for account, path in targets:
            try:
                rows, skipped, info = load_file(path, account)
            except (OSError, ValueError) as e:
                print(f"ERROR {path}: {e}", file=sys.stderr)
                failed = True
                continue
            con.executemany(
                "INSERT INTO transactions (account, source_file, date, description, amount,"
                " source_category, raw) VALUES (?,?,?,?,?,?,?)", rows)
            warn = f", {skipped} SKIPPED" if skipped else ""
            print(f"{account:<14} {len(rows):>5} rows{warn}  {path}  {info}")
    total = con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    print(f"{args.db}: {total} rows total")
    con.close()
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()

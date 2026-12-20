"""Opening balance import via OUV journal entries."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path

from komptine.db import Connection
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.utils import parse_decimal


def load_opening_balances(
    conn: Connection,
    csv_path: Path,
    date: str,
) -> int:
    """Import opening balances from a CSV file as a single OUV journal entry.

    CSV format: account_code,debit,credit

    If debits != credits, the difference is posted to account 499 (Compte d'attente)
    and a warning is printed.

    Returns the journal entry ID.
    """
    lines: list[JournalEntryLine] = []
    total_debit = Decimal("0")
    total_credit = Decimal("0")

    with open(csv_path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            code = row["account_code"].strip()
            debit = parse_decimal(row.get("debit", "0"))
            credit = parse_decimal(row.get("credit", "0"))

            if debit == Decimal("0") and credit == Decimal("0"):
                continue

            lines.append(
                JournalEntryLine(
                    account_code=code,
                    debit=debit,
                    credit=credit,
                    description="Opening balance",
                )
            )
            total_debit += debit
            total_credit += credit

    if not lines:
        msg = "No opening balances found in CSV"
        raise ValidationError(msg)

    # Handle imbalance by posting difference to 499
    diff = total_debit - total_credit
    if diff != Decimal("0"):
        import sys

        if diff > Decimal("0"):
            lines.append(
                JournalEntryLine(
                    account_code="499",
                    debit=Decimal("0"),
                    credit=diff,
                    description="Opening balance adjustment (imbalance)",
                )
            )
            print(
                f"WARNING: Opening balances imbalanced by {diff}. "
                f"Difference posted to 499 (Compte d'attente) as credit.",
                file=sys.stderr,
            )
        else:
            lines.append(
                JournalEntryLine(
                    account_code="499",
                    debit=abs(diff),
                    credit=Decimal("0"),
                    description="Opening balance adjustment (imbalance)",
                )
            )
            print(
                f"WARNING: Opening balances imbalanced by {abs(diff)}. "
                f"Difference posted to 499 (Compte d'attente) as debit.",
                file=sys.stderr,
            )

    return create_journal_entry(
        conn,
        date=date,
        journal_code="OUV",
        description="Opening balances",
        lines=lines,
    )

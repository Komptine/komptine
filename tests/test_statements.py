"""CODA and statement-file imports (``komptine.statements``).

Every file here is synthetic and built in the test: the account is the IBAN of the
public ISO 13616 examples, the counterparties' accounts are computed from made-up
numbers, so no valid account number is written out.
"""

from __future__ import annotations

import csv
import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from komptine.api import create_app
from komptine.bank import _MOVEMENT_USES, import_bank_csv
from komptine.cli import main
from komptine.exceptions import ValidationError
from komptine.statements import (
    check_statements,
    iban_from_belgian_bban,
    iban_is_valid,
    parse_coda,
    parse_statement_file,
)
from tests.dbtemplate import apply_schema

IBAN = "BE68539007547034"
CUSTOMER_IBAN = iban_from_belgian_bban("123456789012")
SUPPLIER_BBAN = "210987654321"
STRUCTURED = "000000000101"  # 0000000001 modulo 97 = 01


# ---------------------------------------------------------------------------
# Synthetic CODA, record by record (positions as in the Febelfin standard)
# ---------------------------------------------------------------------------


def _record(*fields: tuple[int, str]) -> str:
    """A 128-character record; each field is (1-based position, text)."""
    line = [" "] * 128
    for start, text in fields:
        line[start - 1 : start - 1 + len(text)] = text
    return "".join(line)


def _amount(value: str) -> tuple[str, str]:
    amount = Decimal(value)
    return ("1" if amount < 0 else "0"), f"{int(abs(amount) * 1000):015d}"


def _header(version: str = "2") -> str:
    return _record((1, "0"), (6, "060125"), (128, version))


def _old_balance(balance: str, on: str, number: str, iban: str = IBAN, coded: str = "") -> str:
    """Record 1; ``coded`` is the coded statement's number (positions 126–128)."""
    sign, digits = _amount(balance)
    return _record(
        (1, "12"),
        (3, number),
        (6, iban),
        (40, "EUR"),
        (43, sign),
        (44, digits),
        (59, on),
        (126, coded),
    )


def _new_balance(balance: str, on: str, number: str, iban: str = IBAN) -> str:
    sign, digits = _amount(balance)
    return _record(
        (1, "8"), (2, number), (5, iban), (39, "EUR"), (42, sign), (43, digits), (58, on)
    )


def _movement(seq, amount, on, *, detail="0000", glob="0", structured=None, comm="") -> str:
    sign, digits = _amount(amount)
    fields = [
        (1, "21"),
        (3, seq),
        (7, detail),
        (11, f"REF{seq}{detail}"),
        (32, sign),
        (33, digits),
        (48, on),
        (54, "00150000"),
        (116, on),
        (125, glob),
    ]
    if structured:
        fields += [(62, "1"), (63, "101"), (66, structured)]
    else:
        fields += [(62, "0"), (63, comm)]
    return _record(*fields)


def _counterparty(seq: str, account: str, name: str) -> str:
    return _record((1, "23"), (3, seq), (7, "0000"), (11, account), (48, name))


def _information(seq: str, detail: str, text: str) -> str:
    return _record((1, "31"), (3, seq), (7, detail), (40, "0"), (41, text))


def _trailer() -> str:
    return _record((1, "9"))


def _coda(*lines: str) -> str:
    return "\r\n".join(lines) + "\r\n"


def _two_statements() -> str:
    return _coda(
        _header(),
        _old_balance("1000.00", "311224", "001"),
        _movement("0001", "1500.00", "020125", structured=STRUCTURED),
        _counterparty("0001", CUSTOMER_IBAN, "CAFÉ SRL"),
        _movement("0002", "-250.00", "020125", comm="Invoice 2025-001"),
        _counterparty("0002", SUPPLIER_BBAN, "SUPPLIER BV"),
        _movement("0003", "-100.00", "030125", glob="1"),
        _movement("0003", "-60.00", "030125", detail="0001"),
        _movement("0003", "-40.00", "030125", detail="0002"),
        _new_balance("2150.00", "030125", "001"),
        _old_balance("2150.00", "030125", "002"),
        _movement("0001", "-50.00", "060125", comm="Bank fees"),
        _new_balance("2100.00", "060125", "002"),
        _trailer(),
    )


def _write_coda(tmp_path, text: str, name: str = "statements.cod"):
    path = tmp_path / name
    path.write_bytes(text.encode("cp1252"))  # what the banks send
    return path


def test_coda_reads_every_statement_and_movement():
    statements = parse_coda(_two_statements())
    check_statements(statements)

    first, second = statements
    assert (first.account, first.currency, first.number) == (IBAN, "EUR", "001")
    assert (first.opening_date, first.opening_balance) == ("2024-12-31", Decimal("1000.00"))
    assert (first.closing_date, first.closing_balance) == ("2025-01-03", Decimal("2150.00"))
    assert second.opening_balance == first.closing_balance
    # The total of 100.00 is imported as its two details.
    assert [m.amount for m in first.movements] == [
        Decimal("1500.00"),
        Decimal("-250.00"),
        Decimal("-60.00"),
        Decimal("-40.00"),
    ]
    assert [m.ref for m in first.movements] == [
        "CODA-2025-01-03-001:0001",
        "CODA-2025-01-03-001:0002",
        "CODA-2025-01-03-001:0003-0001",
        "CODA-2025-01-03-001:0003-0002",
    ]
    customer, supplier = first.movements[:2]
    assert customer.structured_comm == "+++000/0000/00101+++"
    assert (customer.counterparty_name, customer.counterparty_account) == (
        "CAFÉ SRL",
        CUSTOMER_IBAN,
    )
    assert supplier.free_comm == "Invoice 2025-001"
    assert supplier.counterparty_account == iban_from_belgian_bban(SUPPLIER_BBAN)
    assert iban_is_valid(supplier.counterparty_account)


def test_coda_total_without_details_stands_for_itself():
    [statement] = parse_coda(
        _coda(
            _header(),
            _old_balance("0.00", "311224", "001"),
            _movement("0001", "-100.00", "020125", glob="1"),
            _new_balance("-100.00", "020125", "001"),
        )
    )
    assert [(m.amount, m.ref) for m in statement.movements] == [
        (Decimal("-100.00"), "CODA-2025-01-02-001:0001")
    ]


def test_coda_details_must_add_up_to_their_total():
    with pytest.raises(ValidationError, match="the details add up to -90.00"):
        parse_coda(
            _coda(
                _header(),
                _old_balance("0.00", "311224", "001"),
                _movement("0001", "-100.00", "020125", glob="1"),
                _movement("0001", "-60.00", "020125", detail="0001"),
                _movement("0001", "-30.00", "020125", detail="0002"),
                _new_balance("-100.00", "020125", "001"),
            )
        )


def _globalised(*details: str) -> str:
    return _coda(
        _header(),
        _old_balance("1000.00", "020125", "001"),
        _movement("0001", "-100.00", "030125", glob="1"),
        *details,
        _new_balance("900.00", "030125", "001"),
        _trailer(),
    )


def test_coda_globalisation_as_the_standard_lays_it_out():
    """Febelfin CODA §5.4: the globalisation code is repeated on the last detail."""
    text = _globalised(
        _movement("0001", "-60.00", "030125", detail="0001", glob="0"),
        _information("0001", "0002", "card payment one"),
        _movement("0001", "-40.00", "030125", detail="0003", glob="1"),
    )

    [statement] = parse_coda(text)
    check_statements([statement])
    assert [(m.ref, m.amount) for m in statement.movements] == [
        ("CODA-2025-01-03-001:0001-0001", Decimal("-60.00")),
        ("CODA-2025-01-03-001:0001-0003", Decimal("-40.00")),
    ]


def test_coda_globalisation_with_a_single_detail():
    [statement] = parse_coda(
        _globalised(_movement("0001", "-100.00", "030125", detail="0001", glob="1"))
    )
    assert [(m.ref, m.amount) for m in statement.movements] == [
        ("CODA-2025-01-03-001:0001-0001", Decimal("-100.00"))
    ]


def test_coda_globalisation_of_two_levels():
    """A level-2 total of two level-1 totals, each ended by its last detail."""
    [statement] = parse_coda(
        _coda(
            _header(),
            _old_balance("1000.00", "020125", "001"),
            _movement("0001", "-150.00", "030125", glob="2"),
            _movement("0001", "-100.00", "030125", detail="0001", glob="1"),
            _movement("0001", "-60.00", "030125", detail="0002", glob="0"),
            _movement("0001", "-40.00", "030125", detail="0003", glob="1"),
            _movement("0001", "-50.00", "030125", detail="0004", glob="1"),
            _movement("0001", "-20.00", "030125", detail="0005", glob="0"),
            _movement("0001", "-30.00", "030125", detail="0006", glob="2"),
            _new_balance("850.00", "030125", "001"),
            _trailer(),
        )
    )
    assert [m.amount for m in statement.movements] == [
        Decimal("-60.00"),
        Decimal("-40.00"),
        Decimal("-20.00"),
        Decimal("-30.00"),
    ]


def test_coda_standard_globalisation_whose_details_do_not_add_up_is_refused():
    with pytest.raises(ValidationError, match="the details add up to -95.00"):
        parse_coda(
            _globalised(
                _movement("0001", "-60.00", "030125", detail="0001", glob="0"),
                _movement("0001", "-35.00", "030125", detail="0002", glob="1"),
            )
        )


def test_coda_statement_that_does_not_foot_is_refused():
    statements = parse_coda(
        _coda(
            _header(),
            _old_balance("1000.00", "311224", "001"),
            _movement("0001", "-250.00", "020125"),
            _new_balance("760.00", "020125", "001"),
        )
    )
    with pytest.raises(ValidationError, match="closing balance is 760.00"):
        check_statements(statements)


def test_coda_statements_that_do_not_chain_are_refused():
    statements = parse_coda(
        _coda(
            _header(),
            _old_balance("1000.00", "311224", "001"),
            _movement("0001", "-250.00", "020125"),
            _new_balance("750.00", "020125", "001"),
            _old_balance("700.00", "020125", "002"),
            _movement("0001", "-50.00", "030125"),
            _new_balance("650.00", "030125", "002"),
        )
    )
    with pytest.raises(ValidationError, match="opens at 700.00 but statement 001 of 2025-01-02"):
        check_statements(statements)


def _missing_statement_netting_to_zero() -> str:
    """Statement 002 (06/01: +500 from a customer, -500 to a supplier) is missing."""
    return _coda(
        _header(),
        _old_balance("1000.00", "020125", "001"),
        _movement("0001", "-100.00", "030125"),
        _new_balance("900.00", "030125", "001"),
        _trailer(),
        _header(),
        _old_balance("900.00", "060125", "003"),
        _movement("0001", "-50.00", "070125"),
        _new_balance("850.00", "070125", "003"),
        _trailer(),
    )


def test_a_missing_statement_is_refused_even_when_it_nets_to_zero():
    statements = parse_coda(_missing_statement_netting_to_zero())
    with pytest.raises(ValidationError, match="a statement is missing between them"):
        check_statements(statements)
    check_statements(statements, allow_gap=True)  # the human's decision


def test_coded_statement_numbers_must_follow():
    """Same day, same balance: only the coded numbers show statement 2 is missing."""
    statements = parse_coda(
        _coda(
            _header(),
            _old_balance("1000.00", "311224", "001", coded="001"),
            _movement("0001", "-100.00", "020125"),
            _new_balance("900.00", "020125", "001"),
            _trailer(),
            _header(),
            _old_balance("900.00", "020125", "003", coded="003"),
            _movement("0001", "-50.00", "030125"),
            _new_balance("850.00", "030125", "003"),
            _trailer(),
        )
    )
    with pytest.raises(ValidationError, match="it is number 3, after number 1"):
        check_statements(statements)


def test_coded_statement_numbers_start_again_each_year():
    check_statements(
        parse_coda(
            _coda(
                _header(),
                _old_balance("1000.00", "301224", "250", coded="250"),
                _movement("0001", "-100.00", "311224"),
                _new_balance("900.00", "311224", "250"),
                _trailer(),
                _header(),
                _old_balance("900.00", "311224", "001", coded="001"),
                _movement("0001", "-50.00", "020125"),
                _new_balance("850.00", "020125", "001"),
                _trailer(),
            )
        )
    )


def test_coda_statement_opening_after_the_previous_closing_day_is_refused():
    """CODA opens on the date of the previous balance — never on the day after."""
    statements = parse_coda(
        _coda(
            _header(),
            _old_balance("1000.00", "311224", "001"),
            _movement("0001", "-100.00", "020125"),
            _new_balance("900.00", "020125", "001"),
            _old_balance("900.00", "030125", "002"),
            _movement("0001", "-50.00", "030125"),
            _new_balance("850.00", "030125", "002"),
        )
    )
    with pytest.raises(ValidationError, match="it opens on 2025-01-03, the previous one closed"):
        check_statements(statements)


def _empty_file_then_a_normal_one(empty_balance: str = "1000.00") -> str:
    """A day without movement sent as an empty file (records 0, 1 and 9), then a day
    with movements. Both open on the date of the last balance with movements."""
    return _coda(
        _header(),
        _old_balance(empty_balance, "311224", "001", coded="001"),
        _trailer(),
        _header(),
        _old_balance("1000.00", "311224", "001", coded="002"),
        _movement("0001", "-100.00", "030125"),
        _new_balance("900.00", "030125", "001"),
        _trailer(),
    )


def test_an_empty_coda_file_is_a_statement_without_movement():
    empty, normal = parse_coda(_empty_file_then_a_normal_one())

    assert empty.movements == []
    assert (empty.opening_date, empty.closing_date) == ("2024-12-31", "2024-12-31")
    assert empty.opening_balance == empty.closing_balance == Decimal("1000.00")
    assert [m.amount for m in normal.movements] == [Decimal("-100.00")]
    check_statements([empty, normal])


def test_an_empty_coda_file_must_carry_the_balance():
    with pytest.raises(ValidationError, match="opens at 1000.00 but statement 001 of 2024-12-31"):
        check_statements(parse_coda(_empty_file_then_a_normal_one(empty_balance="990.00")))


def test_an_empty_coda_file_of_another_account_in_the_bundle():
    other = iban_from_belgian_bban("111122223333")
    statements = parse_coda(
        _coda(
            _header(),
            _old_balance("50.00", "020125", "001", iban=other),
            _trailer(),
            _header(),
            _old_balance("1000.00", "020125", "001"),
            _movement("0001", "-100.00", "030125"),
            _new_balance("900.00", "030125", "001"),
            _trailer(),
        )
    )
    assert [(st.account, len(st.movements)) for st in statements] == [(other, 0), (IBAN, 1)]


def test_coda_belgian_account_number_is_read_as_its_iban():
    zero = "0" * 15
    bban = "539007547034"  # the account number inside the IBAN of the ISO examples
    [statement] = parse_coda(
        _coda(
            _header(),
            _record(
                (1, "10"), (3, "001"), (6, bban), (19, "EUR"), (43, "0"), (44, zero), (59, "311224")
            ),
            _record(
                (1, "8"), (2, "001"), (5, bban), (18, "EUR"), (42, "0"), (43, zero), (58, "020125")
            ),
        )
    )
    assert (statement.account, statement.currency) == (IBAN, "EUR")


def _with_a_third_decimal(line: str) -> str:
    return line[:46] + "5" + line[47:]  # the last digit of the amount (positions 33–47)


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ([_header("1")], "Komptine reads CODA version 2"),
        ([_header(), _movement("0001", "1.00", "020125")], "outside any statement"),
        ([_header(), _old_balance("0.00", "311224", "001")], "no record 8"),
        (
            [
                _header(),
                _old_balance("0.00", "311224", "001"),
                _with_a_third_decimal(_movement("0001", "-1.00", "020125")),
            ],
            "third decimal",
        ),
        (
            [
                _header(),
                _old_balance("0.00", "311224", "001"),
                _movement("0001", "-1.00", "020125"),
                _trailer(),
            ],
            "ends without its new balance",
        ),
    ],
)
def test_coda_that_cannot_be_trusted_is_refused(lines, message):
    with pytest.raises(ValidationError, match=message):
        parse_coda(_coda(*lines))


# ---------------------------------------------------------------------------
# Importing
# ---------------------------------------------------------------------------


@pytest.fixture
def bank_db(db_conn):
    db_conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES ('550', 'Bank', 'asset')"
    )
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (IBAN,),
    )
    return db_conn


def _rows(conn):
    return conn.execute(
        "SELECT id, tx_date, booking_date, amount, counterparty_name, counterparty_account,"
        " structured_comm, free_comm, bank_ref FROM bank_transactions ORDER BY id"
    ).fetchall()


def _amounts(conn) -> list[str]:
    return sorted(r["amount"] for r in _rows(conn))


def _records(conn):
    return conn.execute(
        "SELECT statement_key, number, sequence, opening_date, opening_balance, closing_date,"
        " closing_balance, movements FROM bank_statements ORDER BY opening_date, closing_date"
    ).fetchall()


def test_import_coda(bank_db, tmp_path):
    path = _write_coda(tmp_path, _two_statements())

    result = import_bank_csv(bank_db, path, IBAN, "coda")

    assert (result.inserted, result.skipped) == (5, 0)
    assert result.statements == (
        "statement 001 of 2025-01-03: 1000.00 → 2150.00, 4 movement(s)",
        "statement 002 of 2025-01-06: 2150.00 → 2100.00, 1 movement(s)",
    )
    rows = _rows(bank_db)
    assert [r["amount"] for r in rows] == ["1500.00", "-250.00", "-60.00", "-40.00", "-50.00"]
    assert rows[0]["counterparty_name"] == "CAFÉ SRL"
    assert rows[0]["structured_comm"] == "+++000/0000/00101+++"
    assert [(r["statement_key"], r["movements"]) for r in _records(bank_db)] == [
        ("CODA-2025-01-03-001:", 4),
        ("CODA-2025-01-06-002:", 1),
    ]

    again = import_bank_csv(bank_db, path, IBAN, "coda")
    assert (again.inserted, again.skipped) == (0, 5)
    assert again.statements[0].endswith("held already, nothing to add")


def test_import_coda_keeps_to_the_requested_account(bank_db, tmp_path):
    other = iban_from_belgian_bban("111122223333")
    bank_db.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (other,),
    )
    path = _write_coda(
        tmp_path,
        _coda(
            _header(),
            _old_balance("10.00", "311224", "001", iban=other),
            _movement("0001", "5.00", "020125"),
            _new_balance("15.00", "020125", "001", iban=other),
        ),
    )
    with pytest.raises(ValidationError, match=f"holds no statement of {IBAN}"):
        import_bank_csv(bank_db, path, IBAN, "coda")
    assert import_bank_csv(bank_db, path, other, "coda").inserted == 1


def test_import_an_empty_coda_file_before_a_normal_one(bank_db, tmp_path):
    result = import_bank_csv(
        bank_db, _write_coda(tmp_path, _empty_file_then_a_normal_one()), IBAN, "coda"
    )

    assert result.inserted == 1
    assert result.statements == (
        "statement 001 of 2024-12-31: 1000.00 → 1000.00, 0 movement(s)",
        "statement 001 of 2025-01-03: 1000.00 → 900.00, 1 movement(s)",
    )
    assert [(r["sequence"], r["movements"]) for r in _records(bank_db)] == [(1, 0), (2, 1)]


def _held(conn, on: str, amount: str = "1500.00", ref: str = "CSV-1") -> None:
    """A movement imported earlier from another export (a CSV, say)."""
    conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, currency,"
        " bank_ref, import_batch, account_code)"
        " VALUES (?, ?, ?, ?, 'EUR', ?, 'export.csv', '550')",
        (IBAN, on, on, amount, ref),
    )


def test_import_refuses_a_period_held_from_another_export(bank_db, tmp_path):
    _held(bank_db, "2025-01-02")
    path = _write_coda(tmp_path, _two_statements())

    with pytest.raises(ValidationError, match="already holds a movement of 2025-01-02"):
        import_bank_csv(bank_db, path, IBAN, "coda")
    assert len(_rows(bank_db)) == 1
    assert _records(bank_db) == []


def test_a_movement_of_the_opening_day_belongs_to_the_previous_statement(bank_db, tmp_path):
    _held(bank_db, "2024-12-31")
    path = _write_coda(tmp_path, _two_statements())

    assert import_bank_csv(bank_db, path, IBAN, "coda").inserted == 5


# --- the bank's CSV and a statement source of the same movements ------------

_BNP_FIELDS = [
    "Volgnummer",
    "Uitvoeringsdatum",
    "Valutadatum",
    "Bedrag",
    "Valuta rekening",
    "Rekeningnummer",
    "Type verrichting",
    "Tegenpartij",
    "Naam van de tegenpartij",
    "Mededeling",
    "Details",
    "Status",
    "Reden van weigering",
]


def _bnp_csv(tmp_path, *movements: tuple[str, str, str], name: str = "export.csv"):
    """A BNP Paribas Fortis CSV export: (sequence number, DD/MM/YYYY, amount) per line."""
    path = tmp_path / name
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=_BNP_FIELDS, delimiter=";")
        writer.writeheader()
        for ref, on, amount in movements:
            writer.writerow(
                {
                    "Volgnummer": ref,
                    "Uitvoeringsdatum": on,
                    "Valutadatum": on,
                    "Bedrag": amount,
                    "Valuta rekening": "EUR",
                    "Rekeningnummer": IBAN,
                    "Type verrichting": "Overschrijving",
                    "Tegenpartij": "",
                    "Naam van de tegenpartij": "Alpha NV",
                    "Mededeling": "Invoice",
                    "Details": "",
                    "Status": "Aanvaard",
                    "Reden van weigering": "",
                }
            )
    return path


def _january_coda() -> str:
    return _coda(
        _header(),
        _old_balance("1000.00", "020125", "001"),
        _movement("0001", "-100.00", "030125"),
        _movement("0002", "1500.00", "030125"),
        _new_balance("2400.00", "030125", "001"),
        _trailer(),
    )


def test_the_csv_of_movements_held_from_coda_is_refused(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_coda(tmp_path, _january_coda()), IBAN, "coda")
    csv_path = _bnp_csv(
        tmp_path, ("2025-0001", "03/01/2025", "-100,00"), ("2025-0002", "03/01/2025", "1500,00")
    )

    with pytest.raises(ValidationError, match="movements of the same day and amount") as refused:
        import_bank_csv(bank_db, csv_path, IBAN, "bnp")
    assert "2025-01-03 -100.00: held as CODA-2025-01-03-001:0001" in str(refused.value)
    assert _amounts(bank_db) == ["-100.00", "1500.00"]


def test_lookalikes_are_imported_on_the_humans_word(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_coda(tmp_path, _january_coda()), IBAN, "coda")
    csv_path = _bnp_csv(tmp_path, ("2025-0003", "03/01/2025", "-100,00"))

    result = import_bank_csv(bank_db, csv_path, IBAN, "bnp", allow_lookalikes=True)
    assert result.inserted == 1


def test_a_statement_of_movements_held_from_the_csv_is_refused(bank_db, tmp_path):
    """The other order: the CSV first, then the statement (the movement on its last day)."""
    import_bank_csv(
        bank_db, _bnp_csv(tmp_path, ("2025-0002", "03/01/2025", "1500,00")), IBAN, "bnp"
    )

    with pytest.raises(ValidationError, match="movements of the same day and amount"):
        import_bank_csv(bank_db, _write_coda(tmp_path, _january_coda()), IBAN, "coda")
    assert _amounts(bank_db) == ["1500.00"]


def test_the_same_csv_imported_twice_is_not_a_lookalike(bank_db, tmp_path):
    path = _bnp_csv(tmp_path, ("2025-0001", "03/01/2025", "-100,00"))
    import_bank_csv(bank_db, path, IBAN, "bnp")

    assert (import_bank_csv(bank_db, path, IBAN, "bnp").skipped, len(_rows(bank_db))) == (1, 1)


# --- the chain with the statements held -------------------------------------


def test_the_next_import_chains_with_the_statements_held(bank_db, tmp_path):
    """Statement 002 (+500 and -500) is missing between two imports: the balances
    chain, the dates do not."""
    first, third = parse_coda(_missing_statement_netting_to_zero())
    assert (first.closing_balance, third.opening_balance) == (Decimal("900.00"), Decimal("900.00"))
    import_bank_csv(
        bank_db,
        _write_coda(
            tmp_path,
            _coda(
                _header(),
                _old_balance("1000.00", "020125", "001"),
                _movement("0001", "-100.00", "030125"),
                _new_balance("900.00", "030125", "001"),
                _trailer(),
            ),
            "jan-03.cod",
        ),
        IBAN,
        "coda",
    )
    later = _write_coda(
        tmp_path,
        _coda(
            _header(),
            _old_balance("900.00", "060125", "003"),
            _movement("0001", "-50.00", "070125"),
            _new_balance("850.00", "070125", "003"),
            _trailer(),
        ),
        "jan-07.cod",
    )

    with pytest.raises(ValidationError, match=r"\(held, imported from jan-03.cod") as refused:
        import_bank_csv(bank_db, later, IBAN, "coda")
    assert "a statement is missing between them" in str(refused.value)
    assert len(_rows(bank_db)) == 1

    assert import_bank_csv(bank_db, later, IBAN, "coda", allow_gap=True).inserted == 1


def test_the_next_import_opens_at_the_balance_held(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_coda(tmp_path, _january_coda(), "jan.cod"), IBAN, "coda")
    misread = _write_coda(
        tmp_path,
        _coda(
            _header(),
            _old_balance("2500.00", "030125", "002"),
            _movement("0001", "-50.00", "060125"),
            _new_balance("2450.00", "060125", "002"),
            _trailer(),
        ),
        "next.cod",
    )

    with pytest.raises(ValidationError, match="opens at 2500.00 but statement 001 of 2025-01-03"):
        import_bank_csv(bank_db, misread, IBAN, "coda")


def test_an_earlier_statement_imported_later_chains_too(bank_db, tmp_path):
    data = _statement_file()
    january, february = data["statements"]
    data["statements"] = [february]
    import_bank_csv(bank_db, _write_json(tmp_path, data, "feb.json"), IBAN, "statement")

    misread = json.loads(json.dumps(january))
    misread["closing"]["balance"] = "1249.00"
    misread["transactions"][1]["amount"] = "-1251.00"
    data["statements"] = [misread]
    with pytest.raises(
        ValidationError, match=r"\(held, imported from feb.json.*\) opens at 1249.50"
    ):
        import_bank_csv(bank_db, _write_json(tmp_path, data, "jan.json"), IBAN, "statement")

    data["statements"] = [january]
    assert import_bank_csv(bank_db, _write_json(tmp_path, data, "jan.json"), IBAN, "statement")


def test_statements_imported_one_by_one_share_their_boundary_day(bank_db, tmp_path):
    """The movement of the day a statement closes stays with it: the next statement,
    which opens that day, is not taken for another export of it."""
    data = _statement_file()
    january, february = data["statements"]
    january["transactions"].append(
        {"date": "2025-01-31", "amount": "-0.50", "communication": "Fee"}
    )
    january["closing"]["balance"] = "1249.00"
    february["opening"]["balance"] = february["closing"]["balance"] = "1249.00"
    february["transactions"] = [{"date": "2025-02-03", "amount": "-0.50", "communication": "Fee"}]
    february["closing"]["balance"] = "1248.50"
    data["statements"] = [january]
    import_bank_csv(bank_db, _write_json(tmp_path, data, "jan.json"), IBAN, "statement")
    data["statements"] = [february]

    assert import_bank_csv(bank_db, _write_json(tmp_path, data, "feb.json"), IBAN, "statement")
    assert len(_rows(bank_db)) == 4


# ---------------------------------------------------------------------------
# The statement file: any bank's PDF statements, read into JSON
# ---------------------------------------------------------------------------


def _statement_file() -> dict:
    return {
        "format": "komptine-statement/1",
        "bank": "Example Bank",
        "account": {"iban": "BE68 5390 0754 7034", "currency": "EUR"},
        "statements": [
            {
                "number": "001",
                "opening": {"date": "2024-12-31", "balance": "1000.00"},
                "closing": {"date": "2025-01-31", "balance": "1249.50"},
                "transactions": [
                    {
                        "date": "2025-01-02",
                        "value_date": "2025-01-03",
                        "amount": "1500.00",
                        "counterparty_name": "Customer SRL",
                        "counterparty_iban": CUSTOMER_IBAN,
                        "structured_comm": "+++000/0000/00101+++",
                    },
                    {
                        "date": "2025-01-15",
                        "amount": -1250.5,
                        "counterparty_name": "Landlord",
                        "communication": "Rent  January",
                    },
                ],
            },
            {
                "number": "2",
                "opening": {"date": "2025-01-31", "balance": "1249.50"},
                "closing": {"date": "2025-02-28", "balance": "1249.50"},
                "transactions": [],
            },
        ],
    }


def _write_json(tmp_path, data: dict, name: str = "statements.json"):
    path = tmp_path / name
    path.write_text(json.dumps(data, indent=2), encoding="utf-8-sig")  # a BOM is harmless
    return path


def test_import_statement_file(bank_db, tmp_path):
    result = import_bank_csv(bank_db, _write_json(tmp_path, _statement_file()), IBAN, "statement")

    assert (result.inserted, result.skipped) == (2, 0)
    assert result.statements == (
        "statement 1 of 2025-01-31: 1000.00 → 1249.50, 2 movement(s)",
        "statement 2 of 2025-02-28: 1249.50 → 1249.50, 0 movement(s)",
    )
    customer, landlord = _rows(bank_db)
    assert customer["bank_ref"].startswith("STM-2025-01-31-1:")
    assert (customer["tx_date"], customer["booking_date"]) == ("2025-01-02", "2025-01-03")
    assert customer["counterparty_account"] == CUSTOMER_IBAN
    assert customer["structured_comm"] == "+++000/0000/00101+++"
    assert (landlord["amount"], landlord["free_comm"]) == ("-1250.50", "Rent January")
    assert landlord["booking_date"] == "2025-01-15"  # no value date: the date itself


def test_statement_file_refs_follow_what_a_line_says_not_where_it_is():
    data = _statement_file()
    lines = data["statements"][0]["transactions"]
    lines.append(dict(lines[1]))  # the same rent twice: told apart by their occurrence
    [first, _] = parse_statement_file(json.dumps(data))
    lines.reverse()
    [reversed_, _] = parse_statement_file(json.dumps(data))

    assert len({m.ref for m in first.movements}) == 3
    assert {m.ref for m in first.movements} == {m.ref for m in reversed_.movements}


def test_a_statement_file_read_again_does_not_double_it(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_json(tmp_path, _statement_file()), IBAN, "statement")
    reread = _statement_file()
    reread["bank"] = "Example Bank SA"
    reread["statements"][0]["number"] = "1"
    reread["statements"][0]["transactions"].reverse()

    result = import_bank_csv(bank_db, _write_json(tmp_path, reread, "b.json"), IBAN, "statement")
    assert (result.inserted, result.skipped) == (0, 2)


def _single(transactions, *, number="1", opening=("2024-12-31", "1000.00"), closing=None):
    closing = closing or ("2025-01-31", "970.00")
    return {
        "format": "komptine-statement/1",
        "account": {"iban": IBAN, "currency": "EUR"},
        "statements": [
            {
                "number": number,
                "opening": {"date": opening[0], "balance": opening[1]},
                "closing": {"date": closing[0], "balance": closing[1]},
                "transactions": transactions,
            }
        ],
    }


_GROUPED = [
    {"date": "2025-01-05", "amount": "-100.00", "communication": "Card payments (2)"},
    {"date": "2025-01-10", "amount": "50.00", "counterparty_name": "Alpha NV"},
    {"date": "2025-01-20", "amount": "20.00", "counterparty_name": "Beta SRL"},
]
_DETAILED = [
    {"date": "2025-01-05", "amount": "-60.00", "communication": "Card payment 1"},
    {"date": "2025-01-05", "amount": "-40.00", "communication": "Card payment 2"},
    *_GROUPED[1:],
]


def test_a_second_reading_with_more_lines_is_refused(bank_db, tmp_path):
    """The same PDF read once with a grouped line, once with its two details: both
    foot, so only what the account holds tells them apart."""
    import_bank_csv(bank_db, _write_json(tmp_path, _single(_GROUPED), "a.json"), IBAN, "statement")

    with pytest.raises(ValidationError, match="reads it otherwise") as refused:
        import_bank_csv(
            bank_db, _write_json(tmp_path, _single(_DETAILED), "b.json"), IBAN, "statement"
        )
    message = str(refused.value)
    assert "held:      2025-01-05 -100.00 Card payments (2)" in message
    assert "this file: 2025-01-05 -60.00 Card payment 1" in message
    assert "--replace" in message
    assert _amounts(bank_db) == ["-100.00", "20.00", "50.00"]


def test_a_corrected_reading_is_refused_not_skipped(bank_db, tmp_path):
    first = [
        {"date": "2025-01-05", "amount": "-100.00"},
        {"date": "2025-01-10", "amount": "100.00"},
        {"date": "2025-01-20", "amount": "-30.00"},
    ]
    second = [dict(first[0], amount="100.00"), dict(first[1], amount="-100.00"), first[2]]
    import_bank_csv(bank_db, _write_json(tmp_path, _single(first), "c.json"), IBAN, "statement")

    with pytest.raises(ValidationError, match="reads it otherwise"):
        import_bank_csv(
            bank_db, _write_json(tmp_path, _single(second), "d.json"), IBAN, "statement"
        )


def test_a_corrected_value_date_is_refused_not_skipped(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_json(tmp_path, _statement_file()), IBAN, "statement")
    corrected = _statement_file()
    corrected["statements"][0]["transactions"][0]["value_date"] = "2025-01-04"

    with pytest.raises(ValidationError, match="reads it otherwise"):
        import_bank_csv(bank_db, _write_json(tmp_path, corrected, "b.json"), IBAN, "statement")


def test_a_reading_with_other_balances_is_refused(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_json(tmp_path, _statement_file()), IBAN, "statement")
    other = _statement_file()
    other["statements"] = other["statements"][1:]
    other["statements"][0]["closing"]["date"] = "2025-02-28"
    other["statements"][0]["opening"]["date"] = "2025-02-01"

    with pytest.raises(ValidationError, match="held:      2025-01-31 1249.50"):
        import_bank_csv(bank_db, _write_json(tmp_path, other, "b.json"), IBAN, "statement")


def test_replace_swaps_an_unused_reading(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_json(tmp_path, _single(_GROUPED), "a.json"), IBAN, "statement")
    kept = {r["bank_ref"]: r["id"] for r in _rows(bank_db) if r["amount"] != "-100.00"}

    result = import_bank_csv(
        bank_db,
        _write_json(tmp_path, _single(_DETAILED), "b.json"),
        IBAN,
        "statement",
        replace=True,
        username="jean.exemple",
        reason="the grouped card payments are two lines on the PDF",
    )

    assert (result.inserted, result.skipped, result.replaced) == (2, 2, 1)
    assert result.statements[0].endswith("replaces the held reading (1 movement(s) removed)")
    assert _amounts(bank_db) == ["-40.00", "-60.00", "20.00", "50.00"]
    assert {r["bank_ref"]: r["id"] for r in _rows(bank_db) if r["bank_ref"] in kept} == kept
    [audit] = bank_db.execute(
        "SELECT username, action, entity_type, changes FROM audit_log WHERE action = 'replace'"
    ).fetchall()
    changes = json.loads(audit["changes"])
    assert (audit["username"], audit["entity_type"]) == ("jean.exemple", "bank_statement")
    assert changes["reason"]["new"] == "the grouped card payments are two lines on the PDF"
    assert [row["amount"] for row in changes["movements"]["old"]] == ["-100.00"]
    assert changes["file"] == {"old": f"a.json:{IBAN}", "new": f"b.json:{IBAN}"}

    again = import_bank_csv(
        bank_db, _write_json(tmp_path, _single(_DETAILED), "c.json"), IBAN, "statement"
    )
    assert (again.inserted, again.skipped) == (0, 4)


def test_replace_refuses_a_reading_in_use(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_json(tmp_path, _single(_GROUPED), "a.json"), IBAN, "statement")
    [grouped] = [r for r in _rows(bank_db) if r["amount"] == "-100.00"]
    bank_db.execute(
        "INSERT INTO journal_entries (entry_date, journal_code, description, bank_transaction_id)"
        " VALUES ('2025-01-05', 'FIN', 'Card payments', ?)",
        (grouped["id"],),
    )

    with pytest.raises(ValidationError, match="-100.00 .*: booked"):
        import_bank_csv(
            bank_db,
            _write_json(tmp_path, _single(_DETAILED), "b.json"),
            IBAN,
            "statement",
            replace=True,
            username="jean.exemple",
            reason="two lines on the PDF",
        )
    assert _amounts(bank_db) == ["-100.00", "20.00", "50.00"]


def test_replace_needs_a_reason(bank_db, tmp_path):
    with pytest.raises(ValidationError, match="requires a reason"):
        import_bank_csv(
            bank_db,
            _write_json(tmp_path, _statement_file()),
            IBAN,
            "statement",
            replace=True,
            username="jean.exemple",
            reason=" ",
        )


def test_replace_is_for_statement_sources_only(bank_db, tmp_path):
    with pytest.raises(ValidationError, match="'coda' and 'statement' imports only"):
        import_bank_csv(
            bank_db,
            _bnp_csv(tmp_path, ("2025-0001", "03/01/2025", "-100,00")),
            IBAN,
            "bnp",
            replace=True,
            username="jean.exemple",
            reason="no",
        )


def test_every_use_of_a_movement_is_checked_before_a_replacement(db_conn):
    """A movement a foreign key points at is in use: each one is in ``_MOVEMENT_USES``."""
    tables = [
        r["name"] for r in db_conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    pointing = {
        (table, fk["from"])
        for table in tables
        for fk in db_conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()
        if fk["table"] == "bank_transactions"
    }
    assert pointing
    assert pointing <= {(table, column) for table, column, _ in _MOVEMENT_USES}


def test_a_statement_file_numbered_otherwise_is_refused(bank_db, tmp_path):
    import_bank_csv(bank_db, _write_json(tmp_path, _statement_file()), IBAN, "statement")
    renumbered = _statement_file()
    renumbered["statements"][0]["number"] = "2025/1"

    with pytest.raises(ValidationError, match="cover the same days"):
        import_bank_csv(bank_db, _write_json(tmp_path, renumbered, "b.json"), IBAN, "statement")


def test_statements_without_movements_are_checked_and_recorded(bank_db, tmp_path):
    data = _statement_file()
    data["statements"] = data["statements"][1:]

    result = import_bank_csv(bank_db, _write_json(tmp_path, data), IBAN, "statement")
    assert result.inserted == 0
    assert result.statements == ("statement 2 of 2025-02-28: 1249.50 → 1249.50, 0 movement(s)",)
    assert [(r["statement_key"], r["sequence"]) for r in _records(bank_db)] == [
        ("STM-2025-02-28-2:", 2)
    ]


def test_a_statement_file_may_open_on_the_day_after(bank_db, tmp_path):
    """Many PDFs print the first day of the period as the opening date."""
    data = _statement_file()
    data["statements"][1]["opening"]["date"] = "2025-02-01"

    assert import_bank_csv(bank_db, _write_json(tmp_path, data), IBAN, "statement").inserted == 2


def test_a_statement_number_cannot_hold_the_key_separator():
    data = _statement_file()
    data["statements"][0]["number"] = "1:2"
    with pytest.raises(ValidationError, match="cannot hold ':'"):
        parse_statement_file(json.dumps(data))


def test_a_movement_on_the_opening_day_held_from_another_export_is_refused(bank_db, tmp_path):
    """The statement opens on the first day of its period, which the CSV already holds."""
    import_bank_csv(bank_db, _bnp_csv(tmp_path, ("2025-0101", "01/02/2025", "-25,00")), IBAN, "bnp")
    february = _single(
        [
            {"date": "2025-02-01", "amount": "-25.00", "communication": "Fee"},
            {"date": "2025-02-14", "amount": "10.00"},
        ],
        number="2",
        opening=("2025-02-01", "1000.00"),
        closing=("2025-02-28", "985.00"),
    )

    with pytest.raises(ValidationError, match="2025-02-01 -25.00: held as 2025-0101"):
        import_bank_csv(bank_db, _write_json(tmp_path, february, "feb.json"), IBAN, "statement")
    assert _amounts(bank_db) == ["-25.00"]


def _change(*keys, value):
    def change(data):
        target = data
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return change


def _reopen_second(data):
    data["statements"][1]["opening"]["balance"] = "1250.00"
    data["statements"][1]["closing"]["balance"] = "1250.00"


_FIRST_TX = ("statements", 0, "transactions", 0)
_RENT = ("statements", 0, "transactions", 1)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (_change("format", value="statement/2"), "Komptine reads 'komptine-statement/1'"),
        (_change("account", "iban", value="BE00539007547034"), "is not a valid IBAN"),
        (_change(*_FIRST_TX, "counterparty_iban", value="BE00123456789012"), "IBAN \\(misread"),
        (
            _change(*_FIRST_TX, "structured_comm", value="+++000/0000/00102+++"),
            "not a valid structured communication",
        ),
        (_change(*_RENT, "amount", value="-1.250,50"), "write amounts with a dot"),
        (_change(*_RENT, "amount", value="-1250.505"), "at most two decimals"),
        (_change(*_RENT, "amount", value=True), "an amount like"),
        (_change(*_RENT, "date", value="2025-02-15"), "outside the statement"),
        (_change(*_RENT, "date", value="15/01/2025"), "not a date YYYY-MM-DD"),
        (_change(*_RENT, "category", value="rent"), "unknown field\\(s\\) category"),
        (_change("statements", 0, "closing", value=None), "missing closing"),
        (
            _change("statements", 0, "closing", "balance", value="1250.50"),
            "a movement is missing or misread",
        ),
        (_reopen_second, "a statement is missing or misread"),
        (_change("statements", 1, "number", value="3"), "it is number 3, after number 1"),
        (
            _change("statements", 1, "opening", "date", value="2025-02-02"),
            "a statement is missing between them",
        ),
    ],
)
def test_statement_file_is_checked(bank_db, tmp_path, change, message):
    data = _statement_file()
    change(data)

    with pytest.raises(ValidationError, match=message):
        import_bank_csv(bank_db, _write_json(tmp_path, data), IBAN, "statement")
    assert _rows(bank_db) == []
    assert _records(bank_db) == []


# ---------------------------------------------------------------------------
# CLI and API
# ---------------------------------------------------------------------------


@pytest.fixture
def connect(tmp_path, monkeypatch):
    """A file-backed database with the account registered, as the CLI and API open it."""
    for key in ("TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN", "R2_ENDPOINT_URL", "R2_BUCKET_NAME"):
        monkeypatch.delenv(key, raising=False)
    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        # The API runs the import in a worker thread.
        conn = sqlite3.connect(
            str(db_file), detect_types=sqlite3.PARSE_DECLTYPES, check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES ('550', 'Bank', 'asset')"
    )
    seed.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (IBAN,),
    )
    seed.commit()
    seed.close()
    # komptine.db last: a module first imported by monkeypatch while komptine.db is already
    # patched would bind the fake at import, and "restore" the fake after the test.
    for target in (
        "komptine.api.get_connection",
        "komptine.dashboard.get_connection",
        "komptine.cli.get_connection",
        "komptine.db.get_connection",
    ):
        monkeypatch.setattr(target, _connect)
    return _connect


def _cli_import(path, *options):
    args = ["import", "bank", str(path), "--bank-account", IBAN, "--format", "statement"]
    return CliRunner().invoke(main, [*args, *options])


def test_cli_import_prints_each_statement_checked(connect, tmp_path):
    result = _cli_import(_write_json(tmp_path, _statement_file()))

    assert result.exit_code == 0, result.output
    assert "Bank import: 2 inserted, 0 duplicates skipped" in result.output
    assert "checked statement 1 of 2025-01-31: 1000.00 → 1249.50, 2 movement(s)" in result.output


def test_cli_refusal_says_how_to_replace_and_replace_works(connect, tmp_path):
    assert _cli_import(_write_json(tmp_path, _single(_GROUPED), "a.json")).exit_code == 0
    detailed = _write_json(tmp_path, _single(_DETAILED), "b.json")

    refused = _cli_import(detailed)
    assert refused.exit_code == 1
    assert "reads it otherwise" in refused.output
    assert '--replace --reason "<why>"' in refused.output

    replaced = _cli_import(detailed, "--replace", "--reason", "two lines", "--by", "jean")
    assert replaced.exit_code == 0, replaced.output
    assert "Replaced reading: 1 held movement(s) removed" in replaced.output


def test_api_import_coda(connect, monkeypatch):
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    with TestClient(create_app()) as client:
        response = client.post(
            "/bank/import",
            params={"bank_account": IBAN, "fmt": "coda"},
            files={"file": ("statements.cod", _two_statements().encode("cp1252"))},
        )

    assert response.status_code == 200, response.text
    assert response.json()["inserted"] == 5
    assert response.json()["statements"][1] == (
        "statement 002 of 2025-01-06: 2150.00 → 2100.00, 1 movement(s)"
    )


def test_api_replace_takes_the_reason_as_a_form_field(connect, monkeypatch):
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    grouped = json.dumps(_single(_GROUPED)).encode()
    detailed = json.dumps(_single(_DETAILED)).encode()
    with TestClient(create_app()) as client:

        def post(content, **params):
            return client.post(
                "/bank/import",
                params={"bank_account": IBAN, "fmt": "statement", **params},
                files={"file": ("statement.json", content)},
                data={"reason": "two lines on the PDF"} if params.get("replace") else None,
            )

        assert post(grouped).status_code == 200
        assert post(detailed).status_code == 400
        response = post(detailed, replace="true")

    assert response.status_code == 200, response.text
    assert response.json()["replaced"] == 1

"""Tests for bank transaction import."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

from komptine.bank import get_bank_transaction, import_bank_csv, list_bank_transactions
from komptine.exceptions import ValidationError
from tests.synthetic import fake_iban, fake_vat

# Synthetic identifiers (tests/synthetic.py): the company's own accounts, one per bank
# format, and the enterprise number the AION export repeats on every row.
BNP_IBAN_2 = fake_iban(1)
AION_IBAN = fake_iban(2)
KBC_IBAN = fake_iban(3)
IBANFIRST_IBAN = fake_iban(10)
BELFIUS_IBAN = fake_iban(13)
OWN_ENTERPRISE_NUMBER = fake_vat(1).removeprefix("BE")


def _spaced(iban: str) -> str:
    """An IBAN printed in groups of four, as on a statement."""
    return " ".join(iban[i : i + 4] for i in range(0, len(iban), 4))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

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


def _write_bnp_csv(rows: list[dict]) -> Path:
    """Write BNP-format rows to a temp file with BOM and semicolons."""
    with NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, newline="", encoding="utf-8-sig"
    ) as f:
        writer = csv.DictWriter(f, fieldnames=_BNP_FIELDS, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)
        return Path(f.name)


def _bnp_row(
    ref: str,
    date: str = "15/01/2025",
    amount: str = "-121.00",
    counterparty: str = "Acme SPRL",
    counterparty_iban: str = "BE12345678901234",
    comm: str = "Invoice 2025-001",
) -> dict:
    """Build a single BNP-format row dict."""
    return {
        "Volgnummer": ref,
        "Uitvoeringsdatum": date,
        "Valutadatum": date,
        "Bedrag": amount,
        "Valuta rekening": "EUR",
        "Rekeningnummer": "BE68123456789012",
        "Type verrichting": "Overschrijving",
        "Tegenpartij": counterparty_iban,
        "Naam van de tegenpartij": counterparty,
        "Mededeling": comm,
        "Details": "",
        "Status": "Aanvaard",
        "Reden van weigering": "",
    }


SAMPLE_ROWS = [
    _bnp_row(
        "REF001", "15/01/2025", "-121.00", "Acme SPRL", "BE12345678901234", "Invoice 2025-001"
    ),
    _bnp_row(
        "REF002", "20/01/2025", "5000.00", "Client ABC", "BE98765432109876", "+++123/4567/89002+++"
    ),
    _bnp_row("REF003", "25/01/2025", "-50.00", "Telenet", "", "Monthly subscription"),
]


_KBC_HEADER = (
    "Numéro de compte;Nom de la rubrique;Nom;Devise;"
    "Numéro de l'extrait;Date;Description;Valeur;Montant;Solde;"
    "crédit;débit;numéro de compte contrepartie;BIC contrepartie;"
    "Nom contrepartie;Adresse contrepartie;communication structurée;"
    "Communication libre"
)


def _write_kbc_csv(rows: list[list[str]]) -> Path:
    """Write KBC-format rows (semicolon-separated, latin-1) to a temp file."""
    with NamedTemporaryFile(
        mode="w",
        suffix=".csv",
        delete=False,
        newline="",
        encoding="latin-1",
    ) as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(_KBC_HEADER.split(";"))
        writer.writerows(rows)
        return Path(f.name)


def _write_aion_csv(lines: list[str]) -> Path:
    """Write raw AION lines (no header) to a temp file."""
    with NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
        for line in lines:
            f.write(line + "\n")
        return Path(f.name)


# ---------------------------------------------------------------------------
# BNP format — core tests
# ---------------------------------------------------------------------------

IBAN = "BE68123456789012"

_TEST_BANK_ACCOUNTS = [
    ("BE68123456789012", "550"),
    (BNP_IBAN_2, "550"),
    (AION_IBAN, "550"),
    (KBC_IBAN, "550"),
    (BELFIUS_IBAN, "550"),
]


@pytest.fixture(autouse=True)
def _register_test_bank_accounts(db_conn):
    db_conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('550', 'Banque compte courant', 'asset')",
    )
    for iban, code in _TEST_BANK_ACCOUNTS:
        db_conn.execute(
            "INSERT OR IGNORE INTO bank_accounts "
            "(iban, currency, account_code) VALUES (?, 'EUR', ?)",
            (iban, code),
        )


def test_import_bnp(db_conn):
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    result = import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")
    assert result.inserted == 3
    assert result.skipped == 0


def test_import_duplicate_detection(db_conn):
    """Re-importing the same file silently skips all duplicates."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    result1 = import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")
    assert result1.inserted == 3
    assert result1.skipped == 0

    result2 = import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")
    assert result2.inserted == 0
    assert result2.skipped == 3


def test_import_partial_duplicate(db_conn):
    """A file containing some already-imported rows inserts only the new ones."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS[:2])
    result1 = import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")
    assert result1.inserted == 2

    csv_path2 = _write_bnp_csv(SAMPLE_ROWS)
    result2 = import_bank_csv(db_conn, csv_path2, IBAN, fmt="bnp")
    assert result2.inserted == 1
    assert result2.skipped == 2


def test_get_bank_transaction(db_conn):
    csv_path = _write_bnp_csv(SAMPLE_ROWS[:1])
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    txns = list_bank_transactions(db_conn)
    tx = get_bank_transaction(db_conn, txns[0].id)
    assert tx is not None
    assert tx.amount == Decimal("-121.00")
    assert tx.tx_date == "2025-01-15"
    assert tx.counterparty_name == "Acme SPRL"
    assert tx.currency == "EUR"


def test_get_bank_transaction_not_found(db_conn):
    assert get_bank_transaction(db_conn, 9999) is None


def test_structured_comm_parsed(db_conn):
    """Structured communication is extracted from the communication field."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS[1:2])
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    txns = list_bank_transactions(db_conn)
    assert txns[0].structured_comm == "+++123/4567/89002+++"
    assert txns[0].free_comm is None


def test_free_comm_when_no_structured(db_conn):
    """Free communication is stored when no structured comm is found."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS[2:3])
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    txns = list_bank_transactions(db_conn)
    assert txns[0].structured_comm is None
    assert txns[0].free_comm == "Monthly subscription"


def test_list_bank_transactions_date_filter(db_conn):
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    jan_20_plus = list_bank_transactions(db_conn, from_date="2025-01-20")
    assert len(jan_20_plus) == 2

    jan_20_only = list_bank_transactions(
        db_conn,
        from_date="2025-01-20",
        to_date="2025-01-20",
    )
    assert len(jan_20_only) == 1


def test_list_bank_transactions_unmatched(db_conn):
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    unmatched = list_bank_transactions(db_conn, unmatched_only=True)
    assert len(unmatched) == 3


def test_list_bank_transactions_entity_id_filter(db_conn):
    """Filter bank transactions by entity_id."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    db_conn.execute("INSERT INTO entities (id, name) VALUES (1, 'Acme')")
    db_conn.execute("UPDATE bank_transactions SET entity_id = 1 WHERE id = 1")
    db_conn.commit()

    filtered = list_bank_transactions(db_conn, entity_id=1)
    assert len(filtered) == 1
    assert filtered[0].id == 1

    none_match = list_bank_transactions(db_conn, entity_id=999)
    assert len(none_match) == 0


def test_list_bank_transactions_bank_account_filter(db_conn):
    """Filter bank transactions by bank_account IBAN."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    iban2 = BNP_IBAN_2
    rows2 = [_bnp_row("X001", "15/01/2025", "-10.00", "Other")]
    csv_path2 = _write_bnp_csv(rows2)
    import_bank_csv(db_conn, csv_path2, iban2, fmt="bnp")

    all_txns = list_bank_transactions(db_conn)
    assert len(all_txns) == 4

    filtered = list_bank_transactions(db_conn, bank_account=IBAN)
    assert len(filtered) == 3
    assert all(t.bank_account == IBAN for t in filtered)

    filtered2 = list_bank_transactions(db_conn, bank_account=iban2)
    assert len(filtered2) == 1
    assert filtered2[0].bank_account == iban2


def test_list_bank_transactions_currency_filter(db_conn):
    """Filter bank transactions by currency."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    # All sample rows are EUR
    eur_txns = list_bank_transactions(db_conn, currency="EUR")
    assert len(eur_txns) == 3

    usd_txns = list_bank_transactions(db_conn, currency="USD")
    assert len(usd_txns) == 0


def test_list_bank_transactions_bank_account_and_currency_filter(db_conn):
    """Filter bank transactions by both bank_account and currency."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS)
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    filtered = list_bank_transactions(
        db_conn,
        bank_account=IBAN,
        currency="EUR",
    )
    assert len(filtered) == 3

    filtered_none = list_bank_transactions(
        db_conn,
        bank_account=IBAN,
        currency="USD",
    )
    assert len(filtered_none) == 0


def test_decimal_precision(db_conn):
    """Amounts are stored and retrieved as exact Decimals."""
    rows = [_bnp_row("PRECISE1", "01/02/2025", "1234.56", "Test")]
    csv_path = _write_bnp_csv(rows)
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    txns = list_bank_transactions(db_conn)
    assert txns[0].amount == Decimal("1234.56")
    assert isinstance(txns[0].amount, Decimal)


def test_import_unsupported_format(db_conn):
    csv_path = _write_bnp_csv([])
    with pytest.raises(ValidationError, match="Unsupported bank format"):
        import_bank_csv(db_conn, csv_path, IBAN, fmt="nonexistent")


# ---------------------------------------------------------------------------
# BNP French headers
# ---------------------------------------------------------------------------

_BNP_FR_FIELDS = [
    "Nº de séquence",
    "Date d'exécution",
    "Date valeur",
    "Montant",
    "Devise du compte",
    "Numéro de compte",
    "Type de transaction",
    "Contrepartie",
    "Nom de la contrepartie",
    "Communication",
    "Détails",
    "Statut",
    "Motif du refus",
]


def _write_bnp_fr_csv(rows: list[dict]) -> Path:
    """Write BNP French-header rows to a temp file."""
    with NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, newline="", encoding="utf-8-sig"
    ) as f:
        writer = csv.DictWriter(f, fieldnames=_BNP_FR_FIELDS, delimiter=";")
        writer.writeheader()
        writer.writerows(rows)
        return Path(f.name)


def _bnp_fr_row(
    ref: str,
    date: str = "15/01/2025",
    amount: str = "-121.00",
    counterparty: str = "Acme SPRL",
) -> dict:
    return {
        "Nº de séquence": ref,
        "Date d'exécution": date,
        "Date valeur": date,
        "Montant": amount,
        "Devise du compte": "EUR",
        "Numéro de compte": BNP_IBAN_2,
        "Type de transaction": "Virement",
        "Contrepartie": "BE12345678901234",
        "Nom de la contrepartie": counterparty,
        "Communication": "+++123/4567/89002+++",
        "Détails": "",
        "Statut": "Accepté",
        "Motif du refus": "",
    }


def test_bnp_french_headers(db_conn):
    """BNP French-language exports should parse correctly."""
    rows = [_bnp_fr_row("2021-00001"), _bnp_fr_row("2021-00002", amount="500.00")]
    csv_path = _write_bnp_fr_csv(rows)
    result = import_bank_csv(db_conn, csv_path, BNP_IBAN_2, fmt="bnp")
    assert result.inserted == 2

    txns = list_bank_transactions(db_conn)
    assert txns[0].structured_comm == "+++123/4567/89002+++"
    assert txns[0].tx_date == "2025-01-15"


def test_bnp_french_import(db_conn):
    """Import should handle French BNP headers."""
    rows = [_bnp_fr_row("AUTO-FR-1")]
    csv_path = _write_bnp_fr_csv(rows)
    result = import_bank_csv(db_conn, csv_path, BNP_IBAN_2, fmt="bnp")
    assert result.inserted == 1


# ---------------------------------------------------------------------------
# AION format
# ---------------------------------------------------------------------------


def test_aion_import(db_conn):
    """Test importing AION format bank transactions."""
    lines = [
        f"2021-03-02T10:00:00Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        "Bruxelles,EUR100000001,Bruxelles,,Exemple Rental 01,"
        "00000000-0000-4000-8000-000000000001,-80,EUR,0,EUR,0,1000.00",
        f"2021-03-01T10:00:00Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        f"Jean Exemple,{fake_iban(4)},Jean Exemple,,"
        "+++123/4567/89002+++,"
        "00000000-0000-4000-8000-000000000002,-500.00,EUR,0,EUR,0,1080.00",
    ]
    csv_path = _write_aion_csv(lines)
    result = import_bank_csv(db_conn, csv_path, AION_IBAN, fmt="aion")
    assert result.inserted == 2
    assert result.skipped == 0

    txns = list_bank_transactions(db_conn)
    assert len(txns) == 2
    comm_tx = [t for t in txns if t.structured_comm]
    assert len(comm_tx) == 1
    assert comm_tx[0].structured_comm == "+++123/4567/89002+++"
    assert comm_tx[0].counterparty_name == "Jean Exemple"
    assert comm_tx[0].amount == Decimal("-500.00")


def test_aion_card_payment_uses_merchant_as_counterparty(db_conn):
    """Card payments: col 5 `EUR…` → col 8 is the merchant, col 4 is the city."""
    line = (
        f"2021-04-01T10:00:00Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        "PARIS,EUR100000002,PARIS,,EXEMPLE EU SARL,"
        "00000000-0000-4000-8000-000000000003,60.00,EUR,0,EUR,0,1000.00"
    )
    csv_path = _write_aion_csv([line])
    import_bank_csv(db_conn, csv_path, AION_IBAN, fmt="aion")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "EXEMPLE EU SARL"
    assert tx.counterparty_account is None
    assert tx.free_comm == "PARIS"
    assert tx.structured_comm is None


def test_aion_card_payment_empty_field5(db_conn):
    """Card payments with empty field 5 (no EUR ref) still swap city/merchant."""
    line = (
        f"2021-04-02T10:00:00Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        "VILLE,,VILLE,,CCV*Exemple Rental,"
        "00000000-0000-4000-8000-000000000004,-10.00,EUR,0,EUR,0,1000.00"
    )
    csv_path = _write_aion_csv([line])
    import_bank_csv(db_conn, csv_path, AION_IBAN, fmt="aion")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "CCV*Exemple Rental"
    assert tx.counterparty_account is None
    assert tx.free_comm == "VILLE"
    assert tx.structured_comm is None


def test_extract_creancier_name():
    """SEPA domiciliation: extract counterparty from description."""
    from komptine.bank import _extract_creancier_name

    desc = (
        "DOMICILIATION EUROPEENNE             22-12 "
        "CREANCIER       : ENERGIE EXEMPLE SA REF. CREANCIER  : 0600000001 "
        "REFERENCE MANDAT: 999000000001 COMMUNICATION   : X"
    )
    assert _extract_creancier_name(desc) == "ENERGIE EXEMPLE SA"


def test_extract_creancier_name_multiword_with_spaces():
    from komptine.bank import _extract_creancier_name

    desc = (
        "DOMICILIATION EUROPEENNE             06-12 "
        "CREANCIER       : DEMO 24  NV REF. CREANCIER  : 030100000001 "
        "REFERENCE MANDAT: DEMO-1"
    )
    assert _extract_creancier_name(desc) == "DEMO 24 NV"


def test_extract_creancier_name_with_slash():
    from komptine.bank import _extract_creancier_name

    desc = (
        "DOMICILIATION EUROPEENNE             06-12 "
        "CREANCIER       : ALARME EXEMPLE NV/SA REF. CREANCIER  : 0160000001 "
        "REFERENCE MANDAT: 10000001"
    )
    assert _extract_creancier_name(desc) == "ALARME EXEMPLE NV/SA"


def test_extract_creancier_name_returns_none_when_not_present():
    from komptine.bank import _extract_creancier_name

    assert _extract_creancier_name("Some random free comm") is None
    assert _extract_creancier_name("CREANCIER but no mandate") is None
    assert _extract_creancier_name(None) is None


def test_kbc_parser_fills_counterparty_from_sepa_description(db_conn):
    """KBC SEPA direct-debit: empty Nom contrepartie, extract from description."""
    from komptine.bank import _parse_kbc_row

    fields = [
        KBC_IBAN,  # 0 Numéro de compte
        "Rubrique",  # 1
        "ALPHA",  # 2 Nom
        "EUR",  # 3 Devise
        "001",  # 4 Numéro d'extrait
        "2021-12-22",  # 5 Date
        (  # 6 Description
            "DOMICILIATION EUROPEENNE             22-12 "
            "CREANCIER       : ENERGIE EXEMPLE SA REF. CREANCIER  : 0600000001 "
            "REFERENCE MANDAT: 999000000001 COMMUNICATION   : X"
        ),
        "2021-12-22",  # 7 Valeur
        "-123,45",  # 8 Montant
        "1000,00",  # 9 Solde
        "",  # 10 crédit
        "-123,45",  # 11 débit
        "",  # 12 IBAN contrepartie
        "",  # 13 BIC contrepartie
        "",  # 14 Nom contrepartie  (empty → should fallback)
        "",  # 15 Adresse contrepartie
        "",  # 16 Communication structurée
        "",  # 17 Communication libre
    ]
    parsed = _parse_kbc_row(fields, KBC_IBAN, "b", 0, "EUR")
    assert parsed["counterparty_name"] == "ENERGIE EXEMPLE SA"


def test_extract_card_merchant_from_bancontact():
    from komptine.bank import _extract_card_merchant

    desc = (
        "PAIEMENT PAR BANCONTACT              02-03 01-03-2021 "
        "A 10.00 HEURES EXEMPLE VILLE NL AVEC CARTE DE DEBIT KBC"
    )
    assert _extract_card_merchant(desc) == "EXEMPLE VILLE NL"


def test_extract_card_merchant_from_maestro():
    from komptine.bank import _extract_card_merchant

    desc = (
        "PAIEMENT PAR MAESTRO                 16-03 15-03-2021 "
        "A 09.15 HEURES CCV*EXEMPLE PNEUS SA VILLE AVEC CARTE DE DEBIT KBC"
    )
    assert _extract_card_merchant(desc) == "CCV*EXEMPLE PNEUS SA VILLE"


def test_extract_card_merchant_returns_none_when_not_a_card_line():
    from komptine.bank import _extract_card_merchant

    assert _extract_card_merchant("DOMICILIATION EUROPEENNE CREANCIER : X") is None
    assert _extract_card_merchant("") is None
    assert _extract_card_merchant(None) is None


def test_kbc_parser_fills_counterparty_from_card_payment_description(db_conn):
    """Bancontact card payment: empty Nom contrepartie → merchant from desc."""
    from komptine.bank import _parse_kbc_row

    fields = [
        KBC_IBAN,
        "Rubrique",
        "ALPHA",
        "EUR",
        "001",
        "2021-03-01",
        (
            "PAIEMENT PAR BANCONTACT              02-03 01-03-2021 "
            "A 10.00 HEURES EXEMPLE BVBA VILLE AVEC CARTE DE DEBIT KBC"
        ),
        "2021-03-01",
        "-50,00",
        "1000,00",
        "",
        "-50,00",
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    parsed = _parse_kbc_row(fields, KBC_IBAN, "b", 0, "EUR")
    assert parsed["counterparty_name"] == "EXEMPLE BVBA VILLE"


def test_kbc_semicolon_in_field(db_conn):
    """Fields containing semicolons must be quoted; naive split would shift columns."""
    row = [
        KBC_IBAN,
        "Rubrique",
        "ALPHA",
        "EUR",
        "001",
        "2021-12-22",
        "Virement; interne",
        "2021-12-22",
        "-100,00",
        "900,00",
        "",
        "-100,00",
        fake_iban(5),
        "KREDBEBB",
        "DUPONT; Jean",
        "",
        "",
        "test comm",
    ]
    csv_path = _write_kbc_csv([row])
    result = import_bank_csv(db_conn, csv_path, KBC_IBAN, fmt="kbc")
    assert result.inserted == 1

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "DUPONT; Jean"
    assert tx.amount == Decimal("-100")


def test_aion_subscription_fee_row(db_conn):
    """Aion subscription fee: col 4 empty, col 5 empty, col 8 = 'Subscription fee'.

    The parser identifies this as a bank-own fee and sets counterparty to Unicredit.
    """
    line = (
        f"2021-06-01T00:00:00Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        ",,,,Subscription fee,"
        "11111111-1111-1111-1111-111111111111,-5,EUR,0,EUR,0,100"
    )
    csv_path = _write_aion_csv([line])
    import_bank_csv(db_conn, csv_path, AION_IBAN, fmt="aion")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "Unicredit"
    assert tx.counterparty_account is None
    assert tx.free_comm == "Subscription fee"
    assert tx.structured_comm is None


def test_aion_comma_in_field(db_conn):
    """Fields containing commas must be quoted; naive split would shift columns."""
    line = (
        f"2023-02-07T10:42:15Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        f'"DUPONT, Jean",{fake_iban(5)},"DUPONT, Jean",,'
        "Geldoverschrijving,c0ffee00-0000-4000-8000-000000000001,"
        "1350,EUR,0,EUR,0,4108.37"
    )
    csv_path = _write_aion_csv([line])
    result = import_bank_csv(db_conn, csv_path, AION_IBAN, fmt="aion")
    assert result.inserted == 1

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "DUPONT, Jean"
    assert tx.amount == Decimal("1350")


def test_the_import_log_names_the_account_by_its_last_four_characters(db_conn, caplog):
    line = (
        f"2023-02-07T10:42:15Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        f"Alpha NV,{fake_iban(5)},Alpha NV,,"
        "Geldoverschrijving,c0ffee00-0000-4000-8000-000000000002,"
        "1350,EUR,0,EUR,0,4108.37"
    )
    with caplog.at_level("INFO", logger="komptine.bank"):
        import_bank_csv(db_conn, _write_aion_csv([line]), AION_IBAN, fmt="aion")

    assert f"iban=…{AION_IBAN[-4:]} " in caplog.text
    assert AION_IBAN not in caplog.text


def test_aion_unquoted_comma_in_communication(db_conn):
    """Unquoted comma in communication field (col 8) must not shift columns."""
    line = (
        f"2019-03-08T14:00:00Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        f"Marie Exemple schilderwerken,{fake_iban(6)},"
        "Marie Exemple schilderwerken,,"
        "factuur 2019-001 voorschot 1500 van 3000,00,"
        "c0ffee00-0000-4000-8000-000000000002,-1500,EUR,0,EUR,0,1000.00"
    )
    csv_path = _write_aion_csv([line])
    result = import_bank_csv(db_conn, csv_path, AION_IBAN, fmt="aion")
    assert result.inserted == 1

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "Marie Exemple schilderwerken"
    assert tx.amount == Decimal("-1500")
    assert tx.free_comm == "factuur 2019-001 voorschot 1500 van 3000,00"
    assert tx.bank_ref == "c0ffee00-0000-4000-8000-000000000002"


def test_aion_dedup(db_conn):
    """Re-importing the same AION row silently skips duplicates."""
    line = (
        f"2021-03-02T10:00:00Z,ALPHA,{OWN_ENTERPRISE_NUMBER},{AION_IBAN},"
        "Test,BE000,Test,,comm,aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee,-50,EUR,0,EUR,0,100"
    )
    csv_path = _write_aion_csv([line])
    result1 = import_bank_csv(db_conn, csv_path, AION_IBAN, fmt="aion")
    assert result1.inserted == 1

    csv_path2 = _write_aion_csv([line])
    result2 = import_bank_csv(db_conn, csv_path2, AION_IBAN, fmt="aion")
    assert result2.inserted == 0
    assert result2.skipped == 1


def test_unsupported_format_raises(db_conn):
    """Unsupported format raises ValidationError."""
    with NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
        f.write("some,random,header\n1,2,3\n")
        csv_path = Path(f.name)
    with pytest.raises(ValidationError, match="Unsupported bank format"):
        import_bank_csv(db_conn, csv_path, IBAN, fmt="unknown")


# ---------------------------------------------------------------------------
# booked_account field
# ---------------------------------------------------------------------------


def test_booked_account_null_when_unbooked(db_conn):
    """Unbooked transactions have booked_account=None."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS[:1])
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    txns = list_bank_transactions(db_conn)
    assert txns[0].booked_account is None

    tx = get_bank_transaction(db_conn, txns[0].id)
    assert tx.booked_account is None


def test_booked_account_returns_target_code(db_conn):
    """After booking, booked_account reflects the non-bank journal entry line."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS[:1])
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    tx_id = list_bank_transactions(db_conn)[0].id

    # Set up the account_code on the bank transaction (needed for booking)
    db_conn.execute("UPDATE bank_transactions SET account_code = '550' WHERE id = ?", (tx_id,))
    db_conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('6110', 'Entretien', 'expense')"
    )
    db_conn.commit()

    from komptine.matching import book_bank_transaction

    book_bank_transaction(db_conn, tx_id, "6110")

    txns = list_bank_transactions(db_conn)
    booked = next(t for t in txns if t.id == tx_id)
    assert booked.booked_account == "6110"

    tx = get_bank_transaction(db_conn, tx_id)
    assert tx.booked_account == "6110"


# ---------------------------------------------------------------------------
# Bank-own fee detection in parsers
# ---------------------------------------------------------------------------


def test_kbc_parser_detects_bank_fee_abonnement(db_conn):
    """KBC fee: description starts with ABONNEMENT → counterparty set to KBC."""
    from komptine.bank import _parse_kbc_row

    fields = [
        KBC_IBAN,
        "Rubrique",
        "ALPHA",
        "EUR",
        "02022031",
        "05/03/2022",
        "ABONNEMENT                           04-03 PACK BUSINESS KBC",
        "05/03/2022",
        "-4,15",
        "2734,61",
        "",
        "-4,15",
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    parsed = _parse_kbc_row(fields, KBC_IBAN, "b", 0, "EUR")
    assert parsed["counterparty_name"] == "KBC"


def test_kbc_parser_detects_bank_fee_forfait(db_conn):
    """KBC fee: description starts with FORFAIT → counterparty set to KBC."""
    from komptine.bank import _parse_kbc_row

    fields = [
        KBC_IBAN,
        "Rubrique",
        "ALPHA",
        "EUR",
        "02022148",
        "30/09/2022",
        "FORFAIT 01-07-2022 - 30-09-2022      30-09 PACK BUSINESS KBC",
        "30/09/2022",
        "-27,50",
        "1906,83",
        "",
        "-27,50",
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    parsed = _parse_kbc_row(fields, KBC_IBAN, "b", 0, "EUR")
    assert parsed["counterparty_name"] == "KBC"


def test_kbc_parser_detects_bank_fee_frais_de_cloture(db_conn):
    """KBC fee: description starts with FRAIS DE → counterparty set to KBC."""
    from komptine.bank import _parse_kbc_row

    fields = [
        fake_iban(7),
        "Rubrique",
        "ALPHA NV",
        "EUR",
        "02019001",
        "04/03/2019",
        "FRAIS DE CLOTURE 04-03 DECOMPTE FINAL",
        "04/03/2019",
        "-10,00",
        "0,00",
        "",
        "-10,00",
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    parsed = _parse_kbc_row(fields, fake_iban(7), "b", 0, "EUR")
    assert parsed["counterparty_name"] == "KBC"


def test_kbc_parser_detects_bank_fee_consommation(db_conn):
    """KBC fee: description starts with CONSOMMATION → counterparty = KBC."""
    from komptine.bank import _parse_kbc_row

    fields = [
        KBC_IBAN,
        "Rubrique",
        "ALPHA",
        "EUR",
        "02024087",
        "27/06/2024",
        "CONSOMMATION 01-01-2024 - 31-03-2024 27-06 PACK BUSINESS KBC",
        "27/06/2024",
        "-9,35",
        "3318,92",
        "",
        "-9,35",
        "",
        "",
        "",
        "",
        "",
        "",
    ]
    parsed = _parse_kbc_row(fields, KBC_IBAN, "b", 0, "EUR")
    assert parsed["counterparty_name"] == "KBC"


def test_kbc_parser_does_not_flag_normal_tx_as_fee(db_conn):
    """Regular KBC transaction with a real counterparty should not be overridden."""
    from komptine.bank import _parse_kbc_row

    fields = [
        KBC_IBAN,
        "Rubrique",
        "ALPHA",
        "EUR",
        "001",
        "2021-06-01",
        "VIREMENT EN EUROS",
        "2021-06-01",
        "-500,00",
        "1000,00",
        "",
        "-500,00",
        fake_iban(5),
        "KREDBEBB",
        "DUPONT Jean",
        "",
        "",
        "Payment for invoice",
    ]
    parsed = _parse_kbc_row(fields, KBC_IBAN, "b", 0, "EUR")
    assert parsed["counterparty_name"] == "DUPONT Jean"


def test_bnp_parser_detects_bank_fee_frais_lies_au_compte(db_conn):
    """BNP fee: Type verrichting = 'Frais liés au compte' → counterparty set."""
    row = {
        "Volgnummer": "2023-00014",
        "Uitvoeringsdatum": "06/04/2023",
        "Valutadatum": "01/04/2023",
        "Bedrag": "-13.40",
        "Valuta rekening": "EUR",
        "Rekeningnummer": BNP_IBAN_2,
        "Type verrichting": "Frais liés au compte",
        "Tegenpartij": "",
        "Naam van de tegenpartij": "",
        "Mededeling": "",
        "Details": "REDEVANCE TRIMESTRIELLE PACK PRO",
        "Status": "Accepté",
        "Reden van weigering": "",
    }
    csv_path = _write_bnp_csv([row])
    import_bank_csv(db_conn, csv_path, "BE68123456789012", fmt="bnp")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "BNP Paribas Fortis"
    assert tx.free_comm == "REDEVANCE TRIMESTRIELLE PACK PRO"


def test_bnp_parser_detects_bank_fee_couts_operations(db_conn):
    """BNP fee: Type verrichting = 'Coûts opérations diverses' → counterparty set."""
    row = {
        "Volgnummer": "2023-00027",
        "Uitvoeringsdatum": "06/07/2023",
        "Valutadatum": "01/07/2023",
        "Bedrag": "-1.94",
        "Valuta rekening": "EUR",
        "Rekeningnummer": BNP_IBAN_2,
        "Type verrichting": "Coûts opérations diverses",
        "Tegenpartij": "",
        "Naam van de tegenpartij": "",
        "Mededeling": "",
        "Details": "FRAIS DE PORT COMMUNICATION: 2E TRIMESTRE",
        "Status": "Accepté",
        "Reden van weigering": "",
    }
    csv_path = _write_bnp_csv([row])
    import_bank_csv(db_conn, csv_path, "BE68123456789012", fmt="bnp")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "BNP Paribas Fortis"
    assert tx.free_comm == "FRAIS DE PORT COMMUNICATION: 2E TRIMESTRE"


def test_bank_fee_import_creates_entity_and_links(db_conn):
    """Bank fee transactions get an entity auto-created and entity_id set."""
    row = {
        "Volgnummer": "2023-00099",
        "Uitvoeringsdatum": "06/04/2023",
        "Valutadatum": "01/04/2023",
        "Bedrag": "-13.40",
        "Valuta rekening": "EUR",
        "Rekeningnummer": "BE68123456789012",
        "Type verrichting": "Frais liés au compte",
        "Tegenpartij": "",
        "Naam van de tegenpartij": "",
        "Mededeling": "",
        "Details": "SOME FEE",
        "Status": "Accepté",
        "Reden van weigering": "",
    }
    csv_path = _write_bnp_csv([row])
    import_bank_csv(db_conn, csv_path, "BE68123456789012", fmt="bnp")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "BNP Paribas Fortis"
    assert tx.entity_id is not None
    entity = db_conn.execute("SELECT name FROM entities WHERE id = ?", (tx.entity_id,)).fetchone()
    assert entity["name"] == "BNP Paribas Fortis"
    alias = db_conn.execute(
        "SELECT alias FROM entity_aliases WHERE entity_id = ?", (tx.entity_id,)
    ).fetchone()
    assert alias["alias"] == "BNP Paribas Fortis"


def test_import_links_entities_by_iban(db_conn):
    """Bank import auto-links transactions to entities when IBAN is registered."""
    from komptine.entities import add_iban, create_entity

    entity = create_entity(db_conn, "Acme Corp", entity_type="supplier")
    add_iban(db_conn, entity.id, "BE12345678901234")

    row = _bnp_row("REF099", counterparty="Acme SPRL", counterparty_iban="BE12345678901234")
    csv_path = _write_bnp_csv([row])
    result = import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    assert result.entities_linked >= 1
    tx = list_bank_transactions(db_conn)[0]
    assert tx.entity_id == entity.id


def test_import_links_entities_by_alias(db_conn):
    """Bank import auto-links transactions to entities by counterparty name alias."""
    from komptine.entities import add_alias, create_entity

    entity = create_entity(db_conn, "Telenet", entity_type="supplier")
    add_alias(db_conn, entity.id, "Telenet", source="manual")

    row = _bnp_row("REF100", counterparty="Telenet", counterparty_iban="")
    csv_path = _write_bnp_csv([row])
    result = import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    assert result.entities_linked >= 1
    tx = list_bank_transactions(db_conn)[0]
    assert tx.entity_id == entity.id


def test_import_learns_iban_from_linked_tx(db_conn):
    """After IBAN-based linking, the IBAN is registered in entity_ibans."""
    from komptine.entities import add_alias, create_entity

    entity = create_entity(db_conn, "New Supplier", entity_type="supplier")
    add_alias(db_conn, entity.id, "New Supplier", source="manual")

    row = _bnp_row("REF101", counterparty="New Supplier", counterparty_iban="BE99888777666555")
    csv_path = _write_bnp_csv([row])
    import_bank_csv(db_conn, csv_path, IBAN, fmt="bnp")

    # The IBAN should be auto-learned
    learned = db_conn.execute(
        "SELECT iban FROM entity_ibans WHERE entity_id = ?", (entity.id,)
    ).fetchone()
    assert learned is not None
    assert learned["iban"] == "BE99888777666555"


def test_bnp_parser_does_not_flag_normal_tx_as_fee(db_conn):
    """Regular BNP transaction with a real counterparty should not be overridden."""
    csv_path = _write_bnp_csv(SAMPLE_ROWS[:1])
    import_bank_csv(db_conn, csv_path, "BE68123456789012", fmt="bnp")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.counterparty_name == "Acme SPRL"


# ---------------------------------------------------------------------------
# Pleo format
# ---------------------------------------------------------------------------

_PLEO_FIELDS = [
    "Date",
    "Receipt",
    "Expense Type",
    "Amount",
    "Net Amount",
    "Total FX Fee",
    "Currency",
    "Orig. amount",
    "Orig. currency",
    "Source description",
    "Category",
    "Account number",
    "Owner",
    "Note",
    "Team",
    "Team code",
    "Receipt urls",
    "Employee Code",
    "Review Status",
    "Review Note",
    "AI Review Status",
    "Tax Code",
    "Tax Rate",
    "Tax Amount",
    "CIF",
    "Document Number",
    "Attendees",
    "Merchant Country Code",
    "Reconciled Entries",
    "Expense ID",
    "Personal Expense",
    "Export Status",
]

PLEO_IBAN = fake_iban(8, "LU")


@pytest.fixture(autouse=True)
def _register_pleo_account(db_conn):
    db_conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('580', 'Virements internes', 'asset')",
    )
    db_conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', ?)",
        (PLEO_IBAN, "580"),
    )


def _write_pleo_csv(rows: list[dict]) -> Path:
    """Write Pleo-format rows to a temp CSV file."""
    with NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, newline="", encoding="utf-8"
    ) as f:
        writer = csv.DictWriter(f, fieldnames=_PLEO_FIELDS, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
        return Path(f.name)


def _pleo_row(
    expense_id: str = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    date: str = "15-06-2023",
    amount: str = "-42.50",
    source: str = "RESTAURANT LE CHAT",
    expense_type: str = "Card Purchase",
    note: str = "",
    currency: str = "EUR",
    orig_amount: str = "42.50",
    orig_currency: str = "EUR",
    country: str = "BE",
) -> dict:
    """Build a Pleo-format row dict with sensible defaults."""
    return {k: "" for k in _PLEO_FIELDS} | {
        "Date": date,
        "Receipt": "2300001",
        "Expense Type": expense_type,
        "Amount": amount,
        "Currency": currency,
        "Orig. amount": orig_amount,
        "Orig. currency": orig_currency,
        "Source description": source,
        "Owner": "Test User",
        "Note": note,
        "Review Status": "NOT_SET",
        "Tax Amount": "0.00",
        "Merchant Country Code": country,
        "Expense ID": expense_id,
        "Export Status": "EXPORTED",
    }


def test_pleo_import_card_purchase(db_conn):
    """Card Purchase rows import with merchant as counterparty_name."""
    rows = [_pleo_row()]
    csv_path = _write_pleo_csv(rows)
    result = import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")
    assert result.inserted == 1
    assert result.skipped == 0

    tx = list_bank_transactions(db_conn)[0]
    assert tx.amount == Decimal("-42.50")
    assert tx.tx_date == "2023-06-15"
    assert tx.counterparty_name == "RESTAURANT LE CHAT"
    assert tx.currency == "EUR"
    assert tx.bank_ref == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert tx.structured_comm is None


def test_pleo_import_wallet_load(db_conn):
    """Wallet Load rows import with no counterparty, 'Wallet Load' in free_comm."""
    rows = [
        _pleo_row(
            expense_id="11111111-1111-1111-1111-111111111111",
            amount="5000.00",
            source="",
            expense_type="Wallet Load",
        )
    ]
    csv_path = _write_pleo_csv(rows)
    import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.amount == Decimal("5000.00")
    assert tx.counterparty_name is None
    assert tx.free_comm == "Wallet Load"


def test_pleo_import_invoice_sets_pleo_counterparty(db_conn):
    """Pleo Invoice rows set counterparty_name to 'Pleo'."""
    rows = [
        _pleo_row(
            expense_id="22222222-2222-2222-2222-222222222222",
            amount="-45.00",
            source="PLEO",
            expense_type="Pleo Invoice",
        )
    ]
    csv_path = _write_pleo_csv(rows)
    import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.amount == Decimal("-45.00")
    assert tx.counterparty_name == "Pleo"


def test_pleo_import_note_in_free_comm(db_conn):
    """Note field is surfaced in free_comm."""
    rows = [
        _pleo_row(
            expense_id="33333333-3333-3333-3333-333333333333",
            note="Team dinner",
        )
    ]
    csv_path = _write_pleo_csv(rows)
    import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.free_comm == "Team dinner"


def test_pleo_import_dedup(db_conn):
    """Re-importing the same Pleo row silently skips duplicates."""
    rows = [_pleo_row()]
    csv_path = _write_pleo_csv(rows)
    result1 = import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")
    assert result1.inserted == 1

    csv_path2 = _write_pleo_csv(rows)
    result2 = import_bank_csv(db_conn, csv_path2, PLEO_IBAN, fmt="pleo")
    assert result2.inserted == 0
    assert result2.skipped == 1


def test_pleo_import_fx_transaction(db_conn):
    """FX transactions: Amount is in EUR, orig amount/currency in raw_data."""
    rows = [
        _pleo_row(
            expense_id="44444444-4444-4444-4444-444444444444",
            amount="-47.18",
            source="GALLERY-APP.EXAMPLE",
            orig_amount="51.20",
            orig_currency="USD",
        )
    ]
    csv_path = _write_pleo_csv(rows)
    import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.amount == Decimal("-47.18")
    assert tx.currency == "EUR"
    assert "51.20" in tx.raw_data
    assert "USD" in tx.raw_data


def test_pleo_import_multiple_types(db_conn):
    """Mixed expense types import correctly in a single file."""
    rows = [
        _pleo_row(
            expense_id="aa000000-0000-0000-0000-000000000001",
            expense_type="Card Purchase",
            amount="-50.00",
            source="SHOP",
        ),
        _pleo_row(
            expense_id="aa000000-0000-0000-0000-000000000002",
            expense_type="Wallet Load",
            amount="3000.00",
            source="",
        ),
        _pleo_row(
            expense_id="aa000000-0000-0000-0000-000000000003",
            expense_type="Pleo Invoice",
            amount="-45.00",
            source="PLEO",
        ),
    ]
    csv_path = _write_pleo_csv(rows)
    result = import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")
    assert result.inserted == 3

    txns = list_bank_transactions(db_conn)
    by_ref = {t.bank_ref: t for t in txns}
    assert by_ref["aa000000-0000-0000-0000-000000000001"].counterparty_name == "SHOP"
    assert by_ref["aa000000-0000-0000-0000-000000000002"].counterparty_name is None
    assert by_ref["aa000000-0000-0000-0000-000000000003"].counterparty_name == "Pleo"


def test_pleo_invoice_creates_entity(db_conn):
    """Pleo Invoice rows trigger entity creation for 'Pleo' counterparty."""
    rows = [
        _pleo_row(
            expense_id="55555555-5555-5555-5555-555555555555",
            expense_type="Pleo Invoice",
            amount="-45.00",
            source="PLEO",
        )
    ]
    csv_path = _write_pleo_csv(rows)
    import_bank_csv(db_conn, csv_path, PLEO_IBAN, fmt="pleo")

    tx = list_bank_transactions(db_conn)[0]
    assert tx.entity_id is not None
    entity = db_conn.execute("SELECT name FROM entities WHERE id = ?", (tx.entity_id,)).fetchone()
    assert entity["name"] == "Pleo"


# ---------------------------------------------------------------------------
# Currency mismatch validation
# ---------------------------------------------------------------------------


def test_aion_currency_mismatch_rejected(db_conn):
    """Aion row with USD currency rejected when bank account expects EUR."""
    from komptine.bank import _parse_aion_row

    fields = [
        "2023-06-15T12:00:00",  # 0 timestamp
        "Test Entity",  # 1 entity_name
        "1234567890",  # 2 enterprise_nr
        fake_iban(5),  # 3 own_iban
        "Counterparty",  # 4 counterparty_name
        "BE12345678901234",  # 5 counterparty_account
        "Counterparty",  # 6 counterparty_name2
        "",  # 7 unused
        "test payment",  # 8 communication
        "a1b2c3d4-e5f6-7890-abcd-ef1234567890",  # 9 uuid
        "100.00",  # 10 amount
        "USD",  # 11 currency — mismatch
        "0",  # 12 fee_amount
        "EUR",  # 13 fee_currency
        "",  # 14
        "1000.00",  # 15 balance
    ]
    with pytest.raises(ValidationError, match="Currency mismatch"):
        _parse_aion_row(fields, fake_iban(5), "b", "EUR")


def test_kbc_currency_mismatch_rejected():
    """KBC row with USD currency rejected when bank account expects EUR."""
    from komptine.bank import _parse_kbc_row

    fields = [
        KBC_IBAN,  # 0 Numéro de compte
        "Compte courant",  # 1 Nom rubrique
        "Test",  # 2 Nom
        "USD",  # 3 Devise — mismatch
        "001",  # 4 Numéro extrait
        "15/06/2023",  # 5 Date
        "Test payment",  # 6 Description
        "15/06/2023",  # 7 Valeur
        "-50,00",  # 8 Montant
        "1000,00",  # 9 Solde
        "",
        "",  # 10-11 crédit/débit
        "",
        "",  # 12-13 IBAN/BIC contrepartie
        "Some Name",  # 14 Nom contrepartie
        "",  # 15 Adresse contrepartie
        "",  # 16 Communication structurée
        "",  # 17 Communication libre
    ]
    with pytest.raises(ValidationError, match="Currency mismatch"):
        _parse_kbc_row(fields, KBC_IBAN, "b", 0, "EUR")


def test_bnp_currency_mismatch_rejected():
    """BNP row with USD currency rejected when bank account expects EUR."""
    from komptine.bank import _parse_bnp_row

    row = {
        "Volgnummer": "2023-00001",
        "Uitvoeringsdatum": "15/06/2023",
        "Valutadatum": "15/06/2023",
        "Bedrag": "-50.00",
        "Valuta rekening": "USD",
        "Rekeningnummer": "BE68123456789012",
        "Type verrichting": "Virement",
        "Tegenpartij": "BE12345678901234",
        "Naam van de tegenpartij": "Test",
        "Mededeling": "test",
        "Details": "",
        "Status": "Accepté",
        "Reden van weigering": "",
    }
    with pytest.raises(ValidationError, match="Currency mismatch"):
        _parse_bnp_row(row, "BE68123456789012", "b", "EUR")


# ---------------------------------------------------------------------------
# IbanFirst format
# ---------------------------------------------------------------------------

_IBANFIRST_HEADER = [
    "Account name",
    "Booking",
    "Value date",
    "Description",
    "Beneficiary communication",
    "Counterparty",
    "Debited amount",
    "Currency",
    "Credit amount",
    "Currency",
    "Account number",
    "BIC",
    "Bank name",
]


def _ibanfirst_row(
    date: str,
    amount: str,
    currency: str = "EUR",
    counterparty: str = "CAISSE EXEMPLE",
    comm: str = "Invoice 2025-001",
    cp_account: str = fake_iban(9),
) -> list[str]:
    """Build one IbanFirst positional row. Negative amount => debit side."""
    is_debit = amount.strip().startswith("-")
    debited = amount if is_debit else ""
    credited = "" if is_debit else amount
    return [
        f"COMPTE {currency}",
        date,
        date,
        "Wire transfer",
        comm,
        counterparty,
        debited,
        currency if is_debit else "",
        credited,
        "" if is_debit else currency,
        cp_account,
        "BBRUBEBBXXX",
        "ING BELGIUM",
    ]


def _write_ibanfirst_csv(rows: list[list[str]]) -> Path:
    """Write IbanFirst-format rows (semicolon, utf-8-sig, dup Currency header)."""
    with NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, newline="", encoding="utf-8-sig"
    ) as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(_IBANFIRST_HEADER)
        writer.writerows(rows)
        return Path(f.name)


@pytest.fixture
def _ibanfirst_account(db_conn):
    """Register one IBAN with EUR + GBP sub-accounts (multi-currency)."""
    db_conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('550', 'Banque', 'asset')"
    )
    for ccy in ("EUR", "GBP", "USD"):
        db_conn.execute(
            "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code) "
            "VALUES (?, ?, '550')",
            (IBANFIRST_IBAN, ccy),
        )
    return IBANFIRST_IBAN


def test_import_ibanfirst_basic(db_conn, _ibanfirst_account):
    """Debit rows stay negative; credit rows become positive."""
    rows = [
        _ibanfirst_row("2025-11-28", "-950.00", "EUR", "CAISSE EXEMPLE"),
        _ibanfirst_row("2025-11-14", "412.30", "EUR", "GAMMA", comm="FX settlement"),
    ]
    csv_path = _write_ibanfirst_csv(rows)
    result = import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst")
    assert result.inserted == 2
    txns = sorted(list_bank_transactions(db_conn), key=lambda t: t.amount)
    assert txns[0].amount == Decimal("-950.00")
    assert txns[0].counterparty_name == "CAISSE EXEMPLE"
    assert txns[0].currency == "EUR"
    assert txns[1].amount == Decimal("412.30")


def test_import_ibanfirst_multicurrency_filter(db_conn, _ibanfirst_account):
    """One mixed file imported per-currency keeps only the matching rows."""
    rows = [
        _ibanfirst_row("2025-03-01", "-100.00", "EUR"),
        _ibanfirst_row("2025-03-02", "-50.00", "GBP"),
        _ibanfirst_row("2025-03-03", "200.00", "USD", comm="inflow"),
    ]
    csv_path = _write_ibanfirst_csv(rows)
    eur = import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst", currency="EUR")
    assert eur.inserted == 1
    gbp = import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst", currency="GBP")
    assert gbp.inserted == 1
    txns = list_bank_transactions(db_conn)
    assert {t.currency for t in txns} == {"EUR", "GBP"}


def test_import_ibanfirst_structured_comm(db_conn, _ibanfirst_account):
    """A +++...+++ beneficiary communication is parsed as structured."""
    rows = [_ibanfirst_row("2025-11-21", "-150.00", "EUR", comm="+++222/3333/44400+++")]
    csv_path = _write_ibanfirst_csv(rows)
    import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst")
    tx = list_bank_transactions(db_conn)[0]
    assert tx.structured_comm == "+++222/3333/44400+++"
    assert tx.free_comm is None


def test_import_ibanfirst_dedup(db_conn, _ibanfirst_account):
    """Re-importing the same export skips every row."""
    rows = [
        _ibanfirst_row("2025-11-28", "-950.00", "EUR"),
        _ibanfirst_row("2025-11-14", "412.30", "EUR", "GAMMA"),
    ]
    csv_path = _write_ibanfirst_csv(rows)
    first = import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst")
    assert first.inserted == 2
    second = import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst")
    assert second.inserted == 0
    assert second.skipped == 2


def test_import_ibanfirst_identical_rows_kept_distinct(db_conn, _ibanfirst_account):
    """Two genuinely identical same-day rows both import (occurrence index)."""
    row = _ibanfirst_row("2025-06-01", "-25.00", "EUR", "Apple", comm="App Store")
    csv_path = _write_ibanfirst_csv([list(row), list(row)])
    result = import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst")
    assert result.inserted == 2


def test_import_ibanfirst_junk_counterparty_account_rejected(db_conn, _ibanfirst_account):
    """Non-account junk in column 10 (fee/FX-conversion rows) is not stored."""
    rows = [
        _ibanfirst_row("2026-03-31", "-12.10", "EUR", "", cp_account="FRAIS"),
        _ibanfirst_row(
            "2026-03-30", "-486.80", "EUR", "GAMMA", cp_account="Achat / vente de devises"
        ),
    ]
    csv_path = _write_ibanfirst_csv(rows)
    import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst")
    for tx in list_bank_transactions(db_conn):
        assert tx.counterparty_account is None


def test_import_ibanfirst_bare_account_number_kept(db_conn, _ibanfirst_account):
    """Non-IBAN account numbers (outside the IBAN countries) in column 10 are kept."""
    rows = [
        _ibanfirst_row("2025-05-01", "-100.00", "EUR", cp_account="10000000000000001"),
        _ibanfirst_row("2025-05-02", "-200.00", "EUR", cp_account="XXBANK000000000042"),
    ]
    csv_path = _write_ibanfirst_csv(rows)
    import_bank_csv(db_conn, csv_path, _ibanfirst_account, fmt="ibanfirst")
    accounts = {t.counterparty_account for t in list_bank_transactions(db_conn)}
    assert accounts == {"10000000000000001", "XXBANK000000000042"}


# The shape of a "justificatifs" export row: the expense-attachment
# FILENAME sits in the counterparty-account column and the IBAN is
# shifted right into the BIC column. The structured communication fails
# its modulo-97 check on purpose; the parser reads its format only.
_IBANFIRST_SHIFTED_ROW = [
    "COMPTE EUR",
    "2025-03-14",
    "2025-03-14",
    "Virement",
    "123/4567/89000-#250314-10001-001",
    "JEAN EXEMPLE",
    "-1500.00",
    "EUR",
    "",
    "",
    "Exemple, Jean_2025-03-13_expense-1000000000001-01.pdf",
    fake_iban(12),
    "GEBABEBBXXX",
]


def test_ibanfirst_attachment_filename_row_recovers_shifted_iban():
    """The filename is rejected and the IBAN recovered from the BIC column."""
    from komptine.bank import _parse_ibanfirst_row

    row = _parse_ibanfirst_row(_IBANFIRST_SHIFTED_ROW, IBANFIRST_IBAN, "batch", "EUR", 0)
    assert row["counterparty_account"] == fake_iban(12)
    assert row["counterparty_name"] == "JEAN EXEMPLE"


def test_ibanfirst_bank_ref_stable_across_junk_filtering():
    """The content-hash bank_ref still uses the RAW column-10 value.

    Rows imported before junk filtering existed have the attachment
    filename hashed into their bank_ref; re-importing the same
    export must keep deduplicating against them. This ref is pinned to the
    hash of the raw row, the attachment filename included.
    """
    from komptine.bank import _parse_ibanfirst_row

    row = _parse_ibanfirst_row(_IBANFIRST_SHIFTED_ROW, IBANFIRST_IBAN, "batch", "EUR", 0)
    assert row["bank_ref"] == "IBF-b0a427c490c382e1-0"


def test_ibanfirst_bic_never_mistaken_for_iban():
    """On junk rows the fallback must not pick up a BIC from column 11."""
    from komptine.bank import _parse_ibanfirst_row

    fields = list(_IBANFIRST_SHIFTED_ROW)
    fields[10] = "FRAIS"
    fields[11] = "GKCCBEBBXXX"  # a BIC, not an IBAN
    fields[12] = ""
    row = _parse_ibanfirst_row(fields, IBANFIRST_IBAN, "batch", "EUR", 0)
    assert row["counterparty_account"] is None


# ---------------------------------------------------------------------------
# Belfius PDF statements
# ---------------------------------------------------------------------------

from komptine.bank import _parse_belfius_text  # noqa: E402

_BELFIUS_SAMPLE = f"""\
                                                  DATE :       14-01-2025
-----------------  {_spaced(BELFIUS_IBAN)}  BIC: GKCCBEBB  ------------------
SOLDE AU   17-12-2024                    EUR                   +10.000,00

0001  07-01-2025  (VAL. 01-01-2025)                             -    7,96
  PARTICIPATION AUX FRAIS DE TENUE DE VOTRE COMPTE - VOIR ANNEXE

0002  10-01-2025  (VAL. 10-01-2025)                             -  161,54
  VOTRE DOMICILIATION EUROPEENNE AAAABBBBCCCC0001 POUR
  ExempleOnlineBE Exemple Online COMMUNICATION : 500000000001

0003  15-01-2025  (VAL. 15-01-2025)                             -   50,00
  VIREMENT INSTANTANE VERS {_spaced(fake_iban(14))} SPF FIN
  +++111/2223/33491+++

0004  20-01-2025  (VAL. 20-01-2025)                             + 1.000,00
  VIREMENT EN VOTRE FAVEUR DE BE68 5390 0754 7034 ACME SPRL

SOLDE AU   14-01-2025 20:40              EUR                   +10.780,50
"""


def _belfius_rows():
    return _parse_belfius_text(_BELFIUS_SAMPLE, BELFIUS_IBAN, "batch", "EUR")


def test_belfius_parses_all_transactions():
    rows = _belfius_rows()
    assert len(rows) == 4


def test_belfius_reconciles():
    """Opening balance + sum(amounts) must equal the closing balance."""
    rows = _belfius_rows()
    total = sum(Decimal(r["amount"]) for r in rows)
    assert total == Decimal("780.50")  # 10780.50 - 10000.00


def test_belfius_amounts_and_signs():
    rows = _belfius_rows()
    amounts = [Decimal(r["amount"]) for r in rows]
    assert amounts == [
        Decimal("-7.96"),
        Decimal("-161.54"),
        Decimal("-50.00"),
        Decimal("1000.00"),
    ]


def test_belfius_dates_iso():
    rows = _belfius_rows()
    assert rows[0]["tx_date"] == "2025-01-07"
    assert rows[0]["booking_date"] == "2025-01-01"


def test_belfius_fee_counterparty():
    rows = _belfius_rows()
    assert rows[0]["counterparty_name"] == "Belfius"


def test_belfius_sepa_creditor():
    rows = _belfius_rows()
    assert rows[1]["counterparty_name"] == "ExempleOnlineBE Exemple Online"


def test_belfius_structured_comm_and_iban():
    rows = _belfius_rows()
    assert rows[2]["structured_comm"] == "+++111/2223/33491+++"
    assert rows[2]["counterparty_account"] == fake_iban(14)


def test_belfius_incoming_counterparty_iban():
    rows = _belfius_rows()
    assert rows[3]["amount"] == "1000.00"
    assert rows[3]["counterparty_account"] == "BE68539007547034"


def test_belfius_bank_ref_unique_and_dated():
    rows = _belfius_rows()
    refs = [r["bank_ref"] for r in rows]
    assert refs[0] == "BLF-20250114-0001"
    assert len(set(refs)) == len(refs)


def test_belfius_rejects_non_eur():
    with pytest.raises(ValidationError, match="EUR-only"):
        _parse_belfius_text(_BELFIUS_SAMPLE, BELFIUS_IBAN, "batch", "USD")


_BELFIUS_NL = f"""\
                      DATUM : 23-02-2026     PAGINA : 1/2
SALDO OP   03-02-2026                     EUR                +1.000,00
0001 05-02-2026 (VAL. 04-02-2026)                            -    2,42
  AANMAAKKOSTEN CODA/XML REPORTING - ZIE BIJLAGE
0002 06-02-2026 (VAL. 06-02-2026)                            +  121,00
  STORTING VAN {_spaced(fake_iban(14))} ALPHA NV
0003 09-02-2026 (VAL. 09-02-2026)                            -    6,00
  DEELNEMING IN DE KOSTEN VAN UW REKENING
0004 12-02-2026 (VAL. 12-02-2026)                            -   12,00
  EUROPESE DOMICILIERING VOOR BETA
Belfius Bank NV
Karel Rogierplein
RPR Brussel
Verzekeringsagent
\f
                          23-02-2026         2/2
-----------------  {_spaced(BELFIUS_IBAN)}  BIC: GKCCBEBB  ------------------
  NV MEDEDELING : ABONNEMENT
SALDO OP   23-02-2026 20:53               EUR                +1.100,58
"""


def test_belfius_dutch_statement_movements_and_references():
    rows = _parse_belfius_text(_BELFIUS_NL, BELFIUS_IBAN, "batch", "EUR")
    assert [row["bank_ref"] for row in rows] == [f"BLF-20260223-{seq:04d}" for seq in range(1, 5)]
    assert rows[0]["tx_date"] == "2026-02-05"
    assert rows[0]["booking_date"] == "2026-02-04"
    assert [row["amount"] for row in rows] == ["-2.42", "121.00", "-6.00", "-12.00"]
    assert Decimal("1000.00") + sum(Decimal(row["amount"]) for row in rows) == Decimal("1100.58")
    assert rows[0]["counterparty_name"] == rows[2]["counterparty_name"] == "Belfius"
    assert rows[0]["free_comm"] == "AANMAAKKOSTEN CODA/XML REPORTING - ZIE BIJLAGE"
    assert rows[1]["counterparty_account"] == fake_iban(14)


@pytest.mark.parametrize("label", ["MEDEDELING", "REFERTE"])
def test_belfius_dutch_direct_debit_across_a_page_break(label):
    text = _BELFIUS_NL.replace("MEDEDELING", label)
    rows = _parse_belfius_text(text, BELFIUS_IBAN, "batch", "EUR")
    assert len(rows) == 4
    assert rows[-1]["free_comm"] == f"EUROPESE DOMICILIERING VOOR BETA NV {label} : ABONNEMENT"
    assert rows[-1]["counterparty_name"] == "BETA NV"


def test_belfius_dutch_pdf_import_is_idempotent(db_conn, tmp_path):
    from reportlab.pdfgen.canvas import Canvas

    path = tmp_path / "statement.pdf"
    pdf = Canvas(str(path))
    for page in _BELFIUS_NL.split("\f"):
        pdf.setFont("Courier", 9)
        for i, line in enumerate(page.splitlines()):
            pdf.drawString(25, 790 - 12 * i, line)
        pdf.showPage()
    pdf.save()

    first = import_bank_csv(db_conn, path, BELFIUS_IBAN, fmt="belfius")
    assert (first.inserted, first.skipped) == (4, 0)
    repeat = import_bank_csv(db_conn, path, BELFIUS_IBAN, fmt="belfius")
    assert (repeat.inserted, repeat.skipped) == (0, 4)
    rows = list_bank_transactions(db_conn, bank_account=BELFIUS_IBAN)
    assert sum(row.amount for row in rows) == Decimal("100.58")
    debit = next(row for row in rows if row.bank_ref == "BLF-20260223-0004")
    assert debit.counterparty_name == "BETA NV"


_BELFIUS_ATTACHMENT_SAMPLE = f"""\
                                                  DATE :       31-03-2025
-----------------  {_spaced(BELFIUS_IBAN)}  BIC: GKCCBEBB  ------------------
SOLDE AU   01-03-2025                    EUR                   +10.000,00

0001  14-03-2025  (VAL. 14-03-2025)                             - 1.500,00
  VIREMENT EUROPEEN VERS JEAN EXEMPLE COMMUNICATION :
  Exemple, Jean_2025-03-13_expense-1000000000001-01.pdf

0002  14-03-2025  (VAL. 14-03-2025)                             -   100,00
  VIREMENT VERS BE68 5390 0754 7034 ACME SPRL COMMUNICATION :
  facture_2025-02_expense-1000000000001-02.pdf

SOLDE AU   31-03-2025 20:40              EUR                    +8.400,00
"""


def test_belfius_attachment_filename_never_becomes_counterparty_account():
    """An expense-attachment filename in the narrative must not be captured
    as counterparty_account (only IBAN-shaped tokens qualify)."""
    rows = _parse_belfius_text(_BELFIUS_ATTACHMENT_SAMPLE, BELFIUS_IBAN, "batch", "EUR")
    assert len(rows) == 2
    assert rows[0]["counterparty_account"] is None
    # The filename stays available as part of the free communication.
    assert "expense-1000000000001-01.pdf" in rows[0]["free_comm"]
    # A real IBAN in the same narrative as a filename is still extracted.
    assert rows[1]["counterparty_account"] == "BE68539007547034"


# ---------------------------------------------------------------------------
# Pleo GENERIC accounting-export format
# ---------------------------------------------------------------------------

_PLEO_GENERIC_FIELDS = [
    "Date",
    "Receipt",
    "Text",
    "Amount",
    "Currency",
    "Orig. amount",
    "Orig. currency",
    "Source description",
    "Current balance",
]


def _pleo_generic_row(date, receipt, amount, source, orig_amount="", orig_cur="EUR", text=""):
    return {
        "Date": date,
        "Receipt": receipt,
        "Text": text or source,
        "Amount": amount,
        "Currency": "EUR",
        "Orig. amount": orig_amount or amount,
        "Orig. currency": orig_cur,
        # 2-decimal like the real export (also keeps CSV<->XLSX hash parity)
        "Source description": source,
        "Current balance": "0.00",
    }


def _write_pleo_generic_csv(rows):
    with NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, newline="", encoding="utf-8-sig"
    ) as f:
        w = csv.DictWriter(f, fieldnames=_PLEO_GENERIC_FIELDS)
        w.writeheader()
        w.writerows(rows)
        return Path(f.name)


@pytest.fixture
def _pleo_account(db_conn):
    db_conn.execute(
        "INSERT OR IGNORE INTO accounts (code, label, account_type) "
        "VALUES ('550', 'Banque', 'asset')"
    )
    db_conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code) "
        "VALUES ('PLEO', 'EUR', '550')"
    )
    return "PLEO"


def test_pleo_generic_purchase_is_outflow(db_conn, _pleo_account):
    """A positive Amount (card purchase) becomes a negative bank amount."""
    csv_path = _write_pleo_generic_csv(
        [
            _pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE*GSUITE"),
        ]
    )
    import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    tx = list_bank_transactions(db_conn)[0]
    assert tx.amount == Decimal("-207.00")
    assert tx.counterparty_name == "GOOGLE*GSUITE"
    assert tx.tx_date == "2025-02-02"
    # bank_ref is a content hash (Receipt is not a unique tx id) + occurrence
    assert tx.bank_ref.startswith("PLEO-")
    assert tx.bank_ref.endswith("-0")


def test_pleo_generic_wallet_load_is_inflow(db_conn, _pleo_account):
    """A negative Amount (wallet load / refund) becomes a positive bank amount."""
    csv_path = _write_pleo_generic_csv(
        [
            _pleo_generic_row("04.02.2025", "2500000", "-2000.00", "Wallet load"),
        ]
    )
    import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    tx = list_bank_transactions(db_conn)[0]
    assert tx.amount == Decimal("2000.00")


def test_pleo_generic_placeholder_receipt_keeps_all_rows(db_conn, _pleo_account):
    """Receipt-less rows all share a placeholder Receipt id, which
    must NOT collapse them — bank_ref is content-based, not Receipt-based.
    """
    csv_path = _write_pleo_generic_csv(
        [
            _pleo_generic_row("02.02.2025", "2400000", "10.00", "Slack"),
            _pleo_generic_row("03.02.2025", "2400000", "20.00", "Notion"),
            _pleo_generic_row("04.02.2025", "2400000", "30.00", "Figma"),
        ]
    )
    result = import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    assert result.inserted == 3
    txs = list_bank_transactions(db_conn)
    assert len(txs) == 3
    assert len({t.bank_ref for t in txs}) == 3


def test_pleo_generic_reimport_is_idempotent(db_conn, _pleo_account):
    """Re-importing the same GENERIC file (e.g. overlapping monthly exports)
    inserts nothing new."""
    rows = [
        _pleo_generic_row("02.02.2025", "2400000", "10.00", "Slack"),
        _pleo_generic_row("03.02.2025", "2400000", "20.00", "Notion"),
    ]
    first = import_bank_csv(db_conn, _write_pleo_generic_csv(rows), _pleo_account, fmt="pleo")
    assert first.inserted == 2
    second = import_bank_csv(db_conn, _write_pleo_generic_csv(rows), _pleo_account, fmt="pleo")
    assert second.inserted == 0
    assert second.skipped == 2


def test_pleo_generic_true_double_charge_kept(db_conn, _pleo_account):
    """Two genuinely identical same-day rows both import (occurrence index)."""
    row = _pleo_generic_row("02.02.2025", "2400000", "9.99", "OpenAI")
    csv_path = _write_pleo_generic_csv([dict(row), dict(row)])
    result = import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    assert result.inserted == 2


def test_pleo_generic_fx_note(db_conn, _pleo_account):
    csv_path = _write_pleo_generic_csv(
        [
            _pleo_generic_row(
                "04.02.2025",
                "2500019",
                "276.29",
                "ACME HOSTING",
                orig_amount="276.59",
                orig_cur="USD",
            ),
        ]
    )
    import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    tx = list_bank_transactions(db_conn)[0]
    assert "276.59 USD" in tx.free_comm


def test_pleo_generic_dedup(db_conn, _pleo_account):
    rows = [
        _pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE"),
        _pleo_generic_row("04.02.2025", "2500018", "48.00", "SUMUP"),
    ]
    csv_path = _write_pleo_generic_csv(rows)
    first = import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    assert first.inserted == 2
    second = import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    assert second.inserted == 0 and second.skipped == 2


# ---------------------------------------------------------------------------
# XLSX statements (Pleo + IbanFirst switched from CSV to XLSX in 2026)
# ---------------------------------------------------------------------------


def _pleo_xlsx_cells(row: dict) -> list:
    """Convert a `_pleo_generic_row` string dict to XLSX-native cell values
    (datetime Date, float amounts) as the real Pleo export carries them."""
    from datetime import datetime

    day, month, year = row["Date"].split(".")
    out = []
    for key in _PLEO_GENERIC_FIELDS:
        value = row[key]
        if key == "Date":
            out.append(datetime(int(year), int(month), int(day), 7, 36, 53))
        elif key in ("Amount", "Orig. amount", "Current balance"):
            out.append(float(value) if value else None)
        else:
            out.append(value or None)
    return out


def _write_pleo_xlsx(
    rows: list[dict],
    sheet_name: str = "Pleo export",
    junk_first_sheet: bool = False,
    extra_sheet_rows: list[dict] | None = None,
) -> Path:
    """Write Pleo GENERIC rows to an .xlsx with native cell types."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    if junk_first_sheet:
        ws.title = "notes"
        ws.append(["Some", "cover", "sheet"])
        ws = wb.create_sheet(sheet_name)
    else:
        ws.title = sheet_name
    ws.append(_PLEO_GENERIC_FIELDS)
    for row in rows:
        ws.append(_pleo_xlsx_cells(row))
    ws.append([])  # trailing empty row, as real exports carry
    if extra_sheet_rows is not None:
        extra = wb.create_sheet("à trouver")
        extra.append(_PLEO_GENERIC_FIELDS)
        for row in extra_sheet_rows:
            extra.append(_pleo_xlsx_cells(row))
    with NamedTemporaryFile(suffix=".xlsx", delete=False) as f:
        path = Path(f.name)
    wb.save(path)
    return path


def test_pleo_xlsx_basic(db_conn, _pleo_account):
    """A Pleo .xlsx GENERIC export imports like its CSV counterpart."""
    xlsx_path = _write_pleo_xlsx(
        [
            _pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE*GSUITE"),
            _pleo_generic_row("04.02.2025", "2500000", "-2000.00", "Wallet load"),
        ]
    )
    result = import_bank_csv(db_conn, xlsx_path, _pleo_account, fmt="pleo")
    assert result.inserted == 2
    txs = list_bank_transactions(db_conn)
    assert txs[0].tx_date == "2025-02-02"
    assert txs[0].amount == Decimal("-207.00")
    assert txs[0].counterparty_name == "GOOGLE*GSUITE"
    assert txs[1].amount == Decimal("2000.00")


def test_pleo_xlsx_refs_match_csv(db_conn, _pleo_account):
    """The same export as CSV then XLSX dedups fully: the XLSX cell values
    (datetime dates, float amounts) render to the exact CSV strings, so the
    content-hash bank_refs are identical across formats."""
    rows = [
        _pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE"),
        _pleo_generic_row(
            "04.02.2025", "2500019", "276.29", "ACME", orig_amount="276.59", orig_cur="USD"
        ),
        _pleo_generic_row("04.02.2025", "2500000", "-2000.00", "Wallet load"),
    ]
    first = import_bank_csv(db_conn, _write_pleo_generic_csv(rows), _pleo_account, fmt="pleo")
    assert first.inserted == 3
    second = import_bank_csv(db_conn, _write_pleo_xlsx(rows), _pleo_account, fmt="pleo")
    assert second.inserted == 0
    assert second.skipped == 3


def test_pleo_xlsx_header_detection_picks_data_sheet(db_conn, _pleo_account):
    """Header detection skips cover sheets and ignores hand-added extra sheets
    (e.g. a manual 'à trouver' subset duplicating rows)."""
    xlsx_path = _write_pleo_xlsx(
        [_pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE")],
        junk_first_sheet=True,
        extra_sheet_rows=[
            _pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE"),
            _pleo_generic_row("05.02.2025", "2500099", "99.00", "EXTRA"),
        ],
    )
    result = import_bank_csv(db_conn, xlsx_path, _pleo_account, fmt="pleo")
    assert result.inserted == 1  # only the "Pleo export" sheet, not "à trouver"
    assert list_bank_transactions(db_conn)[0].counterparty_name == "GOOGLE"


_MINIMAL_XLSX_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" '
    'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
    '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.'
    'openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
    "</Types>"
)


def _write_styled_pleo_xlsx() -> Path:
    """Handcraft the openpyxl-hostile Pleo export shape seen in the wild:
    a 7-char ``tabColor`` (invalid aRGB — crashes openpyxl's style parser),
    dates stored as Excel serial numbers, text in sharedStrings.

    Content = GOOGLE 207.00 on 02.02.2025 (serial 45690.4375), matching
    ``_pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE*GSUITE")``.
    """
    import zipfile

    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rns = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    shared = [
        "Date",
        "Receipt",
        "Text",
        "Amount",
        "Currency",
        "Orig. amount",
        "Orig. currency",
        "Source description",
        "Current balance",
        "2500017",
        "GOOGLE*GSUITE",
        "EUR",
    ]
    ss = "".join(f"<si><t>{s}</t></si>" for s in shared)
    header = "".join(f'<c r="{chr(65 + i)}1" t="s"><v>{i}</v></c>' for i in range(9))
    data = (
        '<c r="A2" s="8"><v>45690.4375</v></c>'  # 02.02.2025 10:30 (serial)
        '<c r="B2" t="s"><v>9</v></c>'
        '<c r="C2" t="s"><v>10</v></c>'
        '<c r="D2"><v>207</v></c>'
        '<c r="E2" t="s"><v>11</v></c>'
        '<c r="F2"><v>207</v></c>'
        '<c r="G2" t="s"><v>11</v></c>'
        '<c r="H2" t="s"><v>10</v></c>'
        '<c r="I2"><v>480.5699999999999</v></c>'
    )
    sheet1 = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f"<worksheet {ns}>"
        '<sheetPr><tabColor rgb="FD90378"/></sheetPr>'  # 7 chars: kills openpyxl
        '<dimension ref="A1:I2"/>'
        f'<sheetData><row r="1">{header}</row><row r="2">{data}</row></sheetData>'
        "</worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f"<workbook {ns} {rns}>"
        '<sheets><sheet sheetId="1" name="Pleo export" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
        '2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
        '2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst {ns} count="{len(shared)}" uniqueCount="{len(shared)}">{ss}</sst>'
    )
    with NamedTemporaryFile(suffix=".xlsx", delete=False) as f:
        path = Path(f.name)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _MINIMAL_XLSX_CONTENT_TYPES)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/sharedStrings.xml", shared_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet1)
    return path


def test_pleo_xlsx_raw_xml_fallback(db_conn, _pleo_account):
    """A styled export that crashes openpyxl is read via the raw zip/XML
    fallback — and still produces the same bank_ref as the CSV of the same
    export (Excel serial date -> DD.MM.YYYY, floats -> 2-decimal)."""
    from komptine.bank import _xlsx_sheet_rows_openpyxl

    styled = _write_styled_pleo_xlsx()
    with pytest.raises(Exception):  # noqa: B017 — precondition: openpyxl must choke
        _xlsx_sheet_rows_openpyxl(styled)

    result = import_bank_csv(db_conn, styled, _pleo_account, fmt="pleo")
    assert result.inserted == 1
    tx = list_bank_transactions(db_conn)[0]
    assert tx.tx_date == "2025-02-02"
    assert tx.amount == Decimal("-207.00")
    assert tx.counterparty_name == "GOOGLE*GSUITE"

    # Same row via CSV must hash to the same bank_ref (dup skipped)
    csv_path = _write_pleo_generic_csv(
        [
            {
                **_pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE*GSUITE"),
                "Current balance": "480.57",
            },
        ]
    )
    again = import_bank_csv(db_conn, csv_path, _pleo_account, fmt="pleo")
    assert again.inserted == 0
    assert again.skipped == 1


_IBANFIRST_XLSX_HEADER = [
    "Libellé du compte",
    "Date d'opération",
    "Date de valeur",
    "Motif",
    "Communication bénéficiaire",
    "Contre-partie",
    "Montant débité",
    "Devise",
    "Montant crédité",
    "Devise",
    "Justificatif",  # extra column, absent from the CSV layout
    "Numéro de compte",
    "BIC",
    "Nom de la banque",
]


def _write_ibanfirst_xlsx(rows: list[list]) -> Path:
    """Write IbanFirst rows to an .xlsx with the 2026 French 14-col layout."""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "2026-04-01-2026-04-30"
    ws.append(_IBANFIRST_XLSX_HEADER)
    ws.append([])  # the real export pads two empty rows after the header
    ws.append([None])
    for row in rows:
        ws.append(row)
    with NamedTemporaryFile(suffix=".xlsx", delete=False) as f:
        path = Path(f.name)
    wb.save(path)
    return path


def _ibanfirst_xlsx_row(date, debit, credit, currency="EUR", counterparty="EXEMPLE PARTNERS"):
    from datetime import datetime

    dt = datetime.strptime(date, "%Y-%m-%d")
    return [
        f"        COMPTE {currency}",  # leading spaces, as in the real export
        dt,
        dt,
        "Virement",
        "FACTURE 123",
        counterparty,
        debit,  # a string in the export
        currency if debit else None,
        credit,  # a float in the export
        currency if credit else None,
        "receipt.pdf",  # Justificatif — dropped
        fake_iban(15),
        "GKCCBEBBXXX",
        "BELFIUS BANK SA/NV ",
    ]


def test_ibanfirst_xlsx_import(db_conn, _ibanfirst_account):
    """The 2026 IbanFirst .xlsx (French headers, extra Justificatif column,
    datetime cells, string debits / float credits) maps onto the CSV parser."""
    xlsx_path = _write_ibanfirst_xlsx(
        [
            _ibanfirst_xlsx_row("2026-04-30", "-2750.40", None),
            _ibanfirst_xlsx_row("2026-04-19", None, 412.30, counterparty="GAMMA"),
            _ibanfirst_xlsx_row("2026-04-02", "-50.00", None, currency="GBP"),
        ]
    )
    result = import_bank_csv(db_conn, xlsx_path, _ibanfirst_account, fmt="ibanfirst")
    assert result.inserted == 2  # GBP row filtered out of the EUR sub-account
    txs = list_bank_transactions(db_conn)
    assert txs[0].tx_date == "2026-04-02" or txs[0].tx_date == "2026-04-19"
    by_date = {t.tx_date: t for t in txs}
    assert by_date["2026-04-30"].amount == Decimal("-2750.40")
    assert by_date["2026-04-30"].counterparty_name == "EXEMPLE PARTNERS"
    assert by_date["2026-04-30"].counterparty_account == fake_iban(15)
    assert by_date["2026-04-19"].amount == Decimal("412.30")

    gbp = import_bank_csv(db_conn, xlsx_path, _ibanfirst_account, fmt="ibanfirst", currency="GBP")
    assert gbp.inserted == 1

    again = import_bank_csv(db_conn, xlsx_path, _ibanfirst_account, fmt="ibanfirst")
    assert again.inserted == 0
    assert again.skipped == 2


def test_xlsx_rejected_for_other_formats(db_conn, _pleo_account):
    """Only 'pleo' and 'ibanfirst' have XLSX exports; other formats reject."""
    xlsx_path = _write_pleo_xlsx(
        [
            _pleo_generic_row("02.02.2025", "2500017", "207.00", "GOOGLE"),
        ]
    )
    with pytest.raises(ValidationError, match="only supported for 'pleo' and 'ibanfirst'"):
        import_bank_csv(db_conn, xlsx_path, _pleo_account, fmt="bnp")


def test_pleo_xlsx_without_header_rejected(db_conn, _pleo_account):
    """A workbook without a detectable Pleo header fails atomically."""
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["Just", "some", "cells"])
    with NamedTemporaryFile(suffix=".xlsx", delete=False) as f:
        path = Path(f.name)
    wb.save(path)
    with pytest.raises(ValidationError, match="no sheet with a Pleo export header"):
        import_bank_csv(db_conn, path, _pleo_account, fmt="pleo")


def test_the_import_binds_its_values_and_splits_a_long_file(db_conn):
    """A bank file is outside input: nothing of it is written into the SQL text, a quote
    or a NUL included, and a long file goes in several statements under SQLite's limit."""
    from komptine.bank import _INSERT_CHUNK, _INSERT_COLUMNS, _insert_statements

    rows = [
        {
            "bank_account": "BE00",
            "tx_date": "2025-01-02",
            "booking_date": "2025-01-02",
            "amount": Decimal("-1.50"),
            "currency": "EUR",
            "counterparty_name": "O'Brien'); DROP TABLE bank_transactions; --",
            "free_comm": "a\x00b",
            "bank_ref": f"ref-{i}",
            "import_batch": "t",
        }
        for i in range(_INSERT_CHUNK * 2 + 1)
    ]
    statements = _insert_statements(rows)
    assert len(statements) == 3
    for sql, values in statements:
        assert "O'Brien" not in sql and "\x00" not in sql
        assert len(values) <= 999 and len(values) % len(_INSERT_COLUMNS) == 0
        db_conn.execute(sql, values)
    stored = db_conn.execute(
        "SELECT counterparty_name, free_comm, amount, structured_comm FROM bank_transactions "
        "WHERE bank_ref = 'ref-0'"
    ).fetchone()
    assert stored["counterparty_name"].startswith("O'Brien'); DROP TABLE")
    assert stored["free_comm"] == "a\x00b"
    assert stored["amount"] == "-1.50" and stored["structured_comm"] is None
    count = db_conn.execute("SELECT COUNT(*) AS n FROM bank_transactions").fetchone()["n"]
    assert count == len(rows)

"""Tests for chart of accounts."""

from __future__ import annotations

import csv
import logging
import re
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

from komptine.accounts import (
    add_account,
    contra_account_sql,
    deactivate_account,
    default_doc_required,
    get_account,
    is_appropriation_account,
    is_contra_account,
    list_accounts,
    seed_accounts,
    set_doc_required,
    superseded_seed_labels,
)
from komptine.bnb import (
    _BS_ASSETS_PCMN,
    _BS_ASSETS_SUMS,
    _BS_PASSIVA_PCMN,
    _BS_PASSIVA_PCMN_APP,
    _BS_PASSIVA_SUMS,
    _BS_PASSIVA_SUMS_APP,
    _aggregate_bs_rows,
)
from komptine.exceptions import (
    AccountNotFoundError,
    DuplicateImportError,
    ValidationError,
)
from komptine.fixed_assets import accumulated_account_label, depreciation_accounts_for
from komptine.reports import BalanceSheetRow

# --- Helpers ---


def _write_csv(rows: list[dict], fieldnames: list[str]) -> Path:
    """Write rows to a temporary CSV file and return the path."""
    with NamedTemporaryFile(mode="w", suffix=".csv", delete=False, newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return Path(f.name)


SAMPLE_ACCOUNTS = [
    {"code": "100", "label": "Capital souscrit", "account_type": "equity", "parent_code": "10"},
    {"code": "400", "label": "Clients", "account_type": "asset", "parent_code": "40"},
    {"code": "550", "label": "Banque", "account_type": "asset", "parent_code": "55"},
    {"code": "6110", "label": "Entretien", "account_type": "expense", "parent_code": "611"},
    {"code": "700", "label": "Ventes", "account_type": "income", "parent_code": "70"},
]

FIELDS = ["code", "label", "account_type", "parent_code"]


# --- Seed ---


def test_seed_accounts(db_conn):
    csv_path = _write_csv(SAMPLE_ACCOUNTS, FIELDS)
    inserted, skipped = seed_accounts(db_conn, csv_path)
    assert inserted == 5
    assert skipped == 0


def test_seed_accounts_skips_existing(db_conn):
    csv_path = _write_csv(SAMPLE_ACCOUNTS, FIELDS)
    seed_accounts(db_conn, csv_path)
    inserted, skipped = seed_accounts(db_conn, csv_path)
    assert inserted == 0
    assert skipped == 5


def test_seed_from_bundled_pcmn(db_conn):
    """Seed from the actual bundled PCMN file."""
    csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
    inserted, skipped = seed_accounts(db_conn, csv_path)
    assert inserted > 100  # We have ~200 accounts
    # The director's remuneration account the art. 215 CIR92 test reads (biztax).
    assert get_account(db_conn, "6185").parent_code == "618"


BUNDLED_PCMN = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"


def _seeded_chart(db_conn) -> dict:
    seed_accounts(db_conn, BUNDLED_PCMN)
    return {
        r["code"]: r
        for r in db_conn.execute(
            "SELECT code, label, account_type, parent_code FROM accounts"
        ).fetchall()
    }


def test_bundled_pcmn_every_depreciable_asset_has_its_register_contra(db_conn):
    """Each seeded 3-digit asset of classes 20-27 carries the contra the register derives.

    The register books accumulated depreciation on
    ``depreciation_accounts_for(asset)``: a missing contra would be created by
    the register on first use, a different one would never be read. Land (220)
    and assets under construction (270) are not depreciated.
    """
    accounts = _seeded_chart(db_conn)
    assets = sorted(
        c for c in accounts if len(c) == 3 and "20" <= c[:2] <= "27" and not is_contra_account(c)
    )
    depreciable = [c for c in assets if c not in ("220", "270")]
    assert "240" in depreciable and "241" in depreciable
    for code in depreciable:
        expense, contra = depreciation_accounts_for(code)
        assert contra in accounts, f"{code} has no seeded contra {contra}"
        assert expense in accounts, f"{code} depreciates on {expense}, not seeded"
        assert accounts[contra]["parent_code"] == code
        assert accounts[contra]["account_type"] == "asset"
        assert is_contra_account(contra)
        # The register labels a contra it creates by the same rule.
        assert accounts[contra]["label"] == accumulated_account_label(accounts[code]["label"])
    # And no other contra in 20-27: nothing the register would not use.
    contras = sorted(c for c in accounts if "20" <= c[:2] <= "27" and is_contra_account(c))
    assert contras == sorted(depreciation_accounts_for(c)[1] for c in depreciable)


def test_bundled_pcmn_class_28_is_financial_fixed_assets(db_conn):
    """Rubric 28 files every 28x balance as a financial fixed asset (note 6.1.3)."""
    accounts = _seeded_chart(db_conn)
    assert accounts["28"]["label"] == "Immobilisations financières"
    in_28 = {c: a for c, a in accounts.items() if c.startswith("28")}
    assert [c for c, a in in_28.items() if re.search(r"amort|afschrijv", a["label"], re.I)] == []
    # Its one contra is the write-down of participations the note reads (8525).
    assert [c for c in in_28 if is_contra_account(c)] == ["2809"]


def test_bundled_pcmn_result_and_appropriation_codes(db_conn):
    """The codes whose rubric komptine reads by number carry that rubric's meaning."""
    accounts = _seeded_chart(db_conn)

    def label(code: str) -> str:
        return accounts[code]["label"].lower()

    # Rubrics 680 / 689 and 780 / 789 (bnb._aggregate_pnl_rows).
    assert "impôts différés" in label("680") and "réserves immunisées" in label("689")
    assert "impôts différés" in label("780") and "réserves immunisées" in label("789")
    # Section 5 (bnb._compute_approp_rubrics): 691 «à l'apport», 692 the reserves
    # with 6920 legal / 6921 other, 791 / 792 drawings.
    assert "apport" in label("691")
    assert accounts["6920"]["parent_code"] == "692" and "réserve légale" in label("6920")
    assert accounts["6921"]["parent_code"] == "692" and "autres réserves" in label("6921")
    assert "apport" in label("791") and "réserves" in label("792")
    # 69/79 are the appropriation; nothing else is.
    for code in accounts:
        assert is_appropriation_account(code) == code.startswith(("69", "79"))
    # 160 is pensions; the other provisions have their own rubric codes.
    assert "pensions" in label("160") and "autres risques" in label("164")
    # Not seeded: komptine does not model write-downs of fixed assets (6309).
    assert "6309" not in accounts
    # A cash account, never the associate's current account (rule 1 of
    # reports.present_balance_sheet reads «Compte courant…» on 47/48 only).
    assert not accounts["560"]["label"].startswith("Compte courant")
    assert superseded_seed_labels(db_conn) == []


@pytest.mark.parametrize(
    "code",
    [
        "2009", "2409", "2419", "24009", "241900", "229", "2290",
        "2801", "2809", "2819", "2829", "2841", "2849", "2909", "2919",
        "309", "349", "3490", "379", "409", "4090", "419",
    ],
)  # fmt: skip
def test_contra_accounts(code):
    assert is_contra_account(code)


@pytest.mark.parametrize(
    "code",
    [
        "20", "200", "240", "2400", "241000", "220", "270", "28", "280", "2800",
        "2810", "2811", "2812", "285", "288", "290", "2900", "340", "37", "400",
        "4009", "416", "4160", "499", "550", "5509", "519", "6309", "6920", "29",
    ],
)  # fmt: skip
def test_not_contra_accounts(code):
    assert not is_contra_account(code)


def test_contra_account_sql_is_the_python_rule(db_conn):
    """The SQL form the audit and the register routes use says the same thing."""
    codes = set(_seeded_chart(db_conn)) | {
        "24009", "241900", "2290", "2801", "2819", "2841", "2909", "3490", "4090",
        "4009", "5509", "241009", "2", "", "28", "2a9", "4x9",
    }  # fmt: skip
    for code in sorted(codes):
        row = db_conn.execute(
            f"SELECT {contra_account_sql('c')} AS is_contra FROM (SELECT ? AS c)", (code,)
        ).fetchone()
        assert bool(row["is_contra"]) == is_contra_account(code), code


def test_reseeding_reports_and_keeps_superseded_labels(db_conn, caplog):
    """A database seeded with an older chart learns which codes changed meaning.

    The rows are never changed: the label is the company's, and an account
    with postings keeps what its postings meant.
    """
    add_account(db_conn, "691", "Dotation à la réserve légale", "expense")
    add_account(db_conn, "2800", "Amort. frais d'établissement (-)", "asset")
    add_account(db_conn, "694", "Rémunération du capital", "expense")  # a rewording only
    add_account(db_conn, "160", "Provisions et charges diverses", "liability")  # own label

    with caplog.at_level(logging.WARNING, logger="komptine.accounts"):
        seed_accounts(db_conn, BUNDLED_PCMN)

    stale = superseded_seed_labels(db_conn)
    assert [(s.code, s.seeded_label) for s in stale] == [
        ("2800", "Participations dans des entreprises liées - valeur d'acquisition"),
        ("691", "Dotation à l'apport"),
    ]
    assert "691" in caplog.text and "2800" in caplog.text
    assert get_account(db_conn, "691").label == "Dotation à la réserve légale"
    assert get_account(db_conn, "160").label == "Provisions et charges diverses"
    # The new codes are added beside them, which is why they are named.
    assert get_account(db_conn, "6920").label == "Dotation à la réserve légale"


def test_cli_seed_lists_superseded_labels(db_conn, monkeypatch):
    from click.testing import CliRunner

    from komptine.cli import main

    add_account(db_conn, "692", "Dotation aux autres réserves", "expense")

    class _Shared:
        """The test connection, which the command must not close."""

        def __getattr__(self, name):
            return getattr(db_conn, name)

        def close(self):
            pass

    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: _Shared())
    result = CliRunner().invoke(main, ["accounts", "seed"])
    assert result.exit_code == 0, result.output
    assert "1 account(s) keep a label" in result.output
    assert "692 «Dotation aux autres réserves» (in the chart: «Dotation aux réserves»)" in (
        result.output
    )


def test_the_earlier_non_recurring_accounts_are_named_when_a_book_keeps_them(db_conn):
    """661, 662, 663 and 761, 762, 763 changed meaning with the legal chart: 663 was the
    fines account and is the losses on disposal of fixed assets."""
    add_account(db_conn, "663", "Pénalités et amendes exceptionnelles", "expense")
    add_account(db_conn, "761", "Plus-values sur réalisations d'immobilisations", "income")
    add_account(db_conn, "660", "Amortissements et réductions de valeur exceptionnels", "expense")

    seed_accounts(db_conn, BUNDLED_PCMN)

    stale = {s.code: s.seeded_label for s in superseded_seed_labels(db_conn)}
    assert stale == {
        "663": "Moins-values sur réalisation d'actifs immobilisés",
        "761": "Reprises de réductions de valeur sur immobilisations financières",
    }  # 660 only changed its wording
    assert get_account(db_conn, "6640").label == "Amendes et pénalités non récurrentes"
    assert get_account(db_conn, "663").label == "Pénalités et amendes exceptionnelles"


def test_cli_an_existing_override_outside_the_prefixes_can_be_changed(db_conn, monkeypatch):
    """An override adjusts a prefix cap, so one on an uncapped account is refused; but the
    one migration 501 leaves on the earlier 663 must be removable once the fines moved."""
    from click.testing import CliRunner

    from komptine.cli import main
    from komptine.vat import load_income_deductibility_overrides

    class _Shared:
        def __getattr__(self, name):
            return getattr(db_conn, name)

        def close(self):
            pass

    monkeypatch.setattr("komptine.cli._get_conn", lambda ctx: _Shared())
    refused = CliRunner().invoke(main, ["accounts", "set-income-deductibility", "663", "0"])
    assert refused.exit_code != 0 and "not capped by any DNA prefix" in refused.output

    db_conn.execute(
        "INSERT INTO account_income_deductibility (account_code, rate, note) "
        "VALUES ('663', '0', 'fines of the earlier chart')"
    )
    changed = CliRunner().invoke(
        main, ["accounts", "set-income-deductibility", "663", "1", "--note", "fines moved to 6640"]
    )
    assert changed.exit_code == 0, changed.output
    assert load_income_deductibility_overrides(db_conn) == {"663": Decimal("1")}


def _land(code: str, pcmn_map: dict, sum_map: dict) -> dict[str, Decimal]:
    """The BNB balance-sheet rubrics with one euro booked on ``code``."""
    return _aggregate_bs_rows([BalanceSheetRow(code, code, Decimal("1"))], pcmn_map, sum_map)


def _prefix_rubrics(landed: dict[str, Decimal], pcmn_map: dict) -> set[str]:
    """The rubrics read from account prefixes among ``landed`` (sums left out)."""
    return {r for r, value in landed.items() if value and isinstance(pcmn_map.get(r), list)}


def test_bundled_pcmn_depreciation_lands_on_its_asset_rubric(db_conn):
    """Each seeded depreciation account lands on its asset's rubric, none sits under 28.

    ``balance_sheet`` adds the register's accumulated depreciation as a negative
    row on the contra account, and ``bnb`` places every row by prefix: under 28 it
    printed as negative financial fixed assets.
    """
    seed_accounts(db_conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    depreciation = {
        r["code"]: r
        for r in db_conn.execute(
            "SELECT code, label, parent_code FROM accounts WHERE account_type = 'asset'"
        ).fetchall()
        if re.match(r"amort", r["label"], re.I)
    }

    assert [code for code in depreciation if code.startswith("28")] == []
    assert {"2009", "2119", "2219", "2309", "2409", "2419", "2609"} <= set(depreciation)
    for code, a in depreciation.items():
        landed = _land(code, _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)
        asset = _land(a["parent_code"], _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)
        assert _prefix_rubrics(landed, _BS_ASSETS_PCMN) == {code[:2]}, code
        assert _prefix_rubrics(asset, _BS_ASSETS_PCMN) == {code[:2]}, code
        assert landed["20/58"] == Decimal("1"), code


@pytest.mark.parametrize(
    ("code", "account_type", "parent_code", "rubric"),
    [
        ("288", "asset", "28", "28"),
        ("370", "asset", "37", "37"),
        ("50", "asset", "5", "50/53"),
        ("51", "asset", "5", "50/53"),
        ("52", "asset", "5", "50/53"),
        ("530", "asset", "53", "50/53"),
        ("121", "equity", "12", "12"),
        ("1311", "equity", "13", "1311"),
        ("1312", "equity", "13", "1312"),
        ("1313", "equity", "13", "1313"),
        ("1319", "equity", "13", "1319"),
        ("132", "equity", "13", "132"),
        ("150", "equity", "15", "15"),
        ("19", "equity", "1", "19"),
        ("161", "liability", "16", "161"),
        ("162", "liability", "16", "162"),
        ("163", "liability", "16", "163"),
        ("164", "liability", "16", "164/5"),
        ("172", "liability", "17", "172/3"),
        ("439", "liability", "43", "439"),
        ("460", "liability", "46", "46"),
    ],
)
def test_bundled_pcmn_carries_the_accounts_of_an_opening(
    db_conn, code, account_type, parent_code, rubric
):
    """The accounts an opening books on are seeded, each landing on its rubric alone.

    A liability or equity account lands on the same rubric for an NV (kap) and an
    SRL (app), and reaches the balance-sheet total once.
    """
    seed_accounts(db_conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    account = get_account(db_conn, code)
    assert account is not None, f"{code} is not in the seeded chart"
    assert (account.account_type, account.parent_code) == (account_type, parent_code)

    if account_type == "asset":
        models = [(_BS_ASSETS_PCMN, _BS_ASSETS_SUMS, "20/58")]
    else:
        models = [
            (_BS_PASSIVA_PCMN, _BS_PASSIVA_SUMS, "10/49"),
            (_BS_PASSIVA_PCMN_APP, _BS_PASSIVA_SUMS_APP, "10/49"),
        ]
    for pcmn_map, sum_map, total in models:
        landed = _land(code, pcmn_map, sum_map)
        assert _prefix_rubrics(landed, pcmn_map) == {rubric}
        assert landed[total] == Decimal("1")


#: Seeded balance-sheet accounts that land on no rubric, and why: a header named after a
#: sum rubric (its sub-accounts carry the balances), an SRL's 130 (it has no legal reserve:
#: rubric 130 is an NV's), and the suspense accounts, empty at the year end.
_LAND_NOWHERE = {"13", "16", "17", "43", "44", "45", "49", "499"}


def test_bundled_pcmn_has_no_account_that_falls_out_of_the_annual_accounts(db_conn):
    """A balance on a seeded account reaches the BNB balance sheet.

    The header 131 « Réserves indisponibles » was seeded, but rubric 130/1 reads 130 and
    1311–1319 only: a lump sum booked there fell out of the annual accounts.
    """
    chart = _seeded_chart(db_conn)
    assert "131" not in chart
    nowhere = set()
    for code, account in chart.items():
        if code[0] not in "12345":
            continue
        if account["account_type"] == "asset":
            models = [("assets", _BS_ASSETS_PCMN, _BS_ASSETS_SUMS)]
        else:
            models = [
                ("kap", _BS_PASSIVA_PCMN, _BS_PASSIVA_SUMS),
                ("app", _BS_PASSIVA_PCMN_APP, _BS_PASSIVA_SUMS_APP),
            ]
        for model, pcmn_map, sum_map in models:
            if not _prefix_rubrics(_land(code, pcmn_map, sum_map), pcmn_map):
                nowhere.add((model, code))
    assert {code for _, code in nowhere} == _LAND_NOWHERE | {"130"}
    assert {model for model, code in nowhere if code == "130"} == {"app"}


@pytest.mark.parametrize(
    ("pcmn_map", "sum_map", "apport"),
    [
        (_BS_PASSIVA_PCMN, _BS_PASSIVA_SUMS, "100"),
        (_BS_PASSIVA_PCMN_APP, _BS_PASSIVA_SUMS_APP, "1109"),
    ],
    ids=["kap", "app"],
)
def test_bundled_pcmn_19_is_subtracted_inside_equity(db_conn, pcmn_map, sum_map, apport):
    """19 « … (-) » in debit is a positive rubric 19 that every NBB model subtracts.

    10/15 = 10/11 + 12 + 13 + 14 + 15 − 19 (va_03.02.0_0006) and 10/49 = 10/15 + 16 +
    17/49 (va_03.02.0_0017). Read signed beside 10/15, the advance would be negative, dropped
    from the XBRL, and left in the equity.
    """
    chart = _seeded_chart(db_conn)
    assert chart["19"]["account_type"] == "equity"
    landed = _aggregate_bs_rows(
        [
            BalanceSheetRow(apport, apport, Decimal("10000")),
            BalanceSheetRow("19", "19", Decimal("-3000")),  # a debit, credit-positive side
        ],
        pcmn_map,
        sum_map,
    )
    assert landed["19"] == Decimal("3000")
    assert landed["10/15"] == Decimal("7000")
    assert landed["10/15"] == (
        landed["10/11"] + landed["12"] + landed["13"] + landed["14"] + landed["15"] - landed["19"]
    )
    assert landed["10/49"] == landed["10/15"] + landed["16"] + landed["17/49"] == Decimal("7000")


def test_reseeding_never_changes_an_existing_account(db_conn):
    """A re-seed brings the accounts the chart added; every existing one stays as it is.

    A re-seed never resets doc_required: a company that wants a pièce for purchases booked
    straight to stock (340) or for its suspense account (499) keeps it.
    """
    older_chart = _write_csv(
        [
            {"code": "340", "label": "Marchandises", "account_type": "asset", "parent_code": "34"},
            {"code": "499", "label": "Attente", "account_type": "asset", "parent_code": "49"},
            {"code": "6110", "label": "Entretien", "account_type": "expense", "parent_code": ""},
            {"code": "700", "label": "Ventes", "account_type": "income", "parent_code": "70"},
        ],
        FIELDS,
    )
    seed_accounts(db_conn, older_chart)
    for code, value in (("340", True), ("499", True), ("6110", False)):
        set_doc_required(db_conn, code, value=value, username="marie", reason="Ancien plan")
    db_conn.execute("UPDATE accounts SET label = 'Marchandises (stock direct)' WHERE code = '340'")
    db_conn.commit()
    before = {
        r["code"]: tuple(r)
        for r in db_conn.execute(
            "SELECT code, label, account_type, parent_code, doc_required FROM accounts"
        ).fetchall()
    }
    audit_rows = db_conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]

    inserted, skipped = seed_accounts(db_conn, BUNDLED_PCMN)

    after = {
        r["code"]: tuple(r)
        for r in db_conn.execute(
            "SELECT code, label, account_type, parent_code, doc_required FROM accounts"
        ).fetchall()
    }
    assert {code: after[code] for code in before} == before
    with BUNDLED_PCMN.open(encoding="utf-8", newline="") as f:
        bundled = {row["code"] for row in csv.DictReader(f)}
    assert skipped == len(bundled & before.keys())
    assert inserted == len(bundled - before.keys()) == len(after) - len(before)
    assert db_conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == audit_rows
    # The accounts it adds get their default.
    doc_required = {code: row[4] for code, row in after.items()}
    assert (doc_required["19"], doc_required["460"], doc_required["6402"]) == (0, 1, 1)
    assert doc_required["611"] == 1 and doc_required["400"] == 0


def test_seeded_advances_received_need_their_advance_invoice(db_conn):
    """A customer's advance on 460 is documented by its advance invoice, read like a sale's.

    The receipt makes the VAT chargeable (art. 17 §1 and 22 CTVA) and calls for an
    advance invoice (art. 53 §2 CTVA). Seeded doc-exempt with class 4, the receipt read
    N/A and its invoice was never asked for.
    """
    from komptine.accounts import get_doc_exempt_info
    from komptine.audit import _check_na_docs_with_vat_expansion
    from komptine.matching import book_bank_transaction
    from komptine.reports import balance_sheet
    from komptine.vat import compute_vat_return

    seed_accounts(db_conn, BUNDLED_PCMN)
    exempt = get_doc_exempt_info(db_conn)
    assert not exempt.is_exempt("46", None) and not exempt.is_exempt("460", None)

    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Beta BV', 'customer')")
    customer = db_conn.execute("SELECT id FROM entities WHERE name = 'Beta BV'").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE00X', 'EUR', '550')"
    )
    db_conn.execute(
        "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
        "counterparty_name, bank_ref, import_batch, account_code, entity_id) VALUES "
        "(1, 'BE00X', '2025-02-10', '2025-02-10', '1210.00', 'Beta BV', 'R1', 'b', '550', ?)",
        (customer,),
    )
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, entity_id) VALUES ('adv1', 'h-adv1', 'sale_invoice', 'Beta BV', 'A-1', "
        "'2025-02-05', '1000.00', '210.00', '1210.00', 'a.pdf', ?)",
        (customer,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('adv1', '0.21', '1000.00', '210.00', '03')"
    )
    db_conn.commit()
    book_bank_transaction(db_conn, 1, "460", document_id="adv1")
    db_conn.commit()

    assert _check_na_docs_with_vat_expansion(db_conn).passed
    grids = compute_vat_return(db_conn, 2025, 1).grids
    assert (grids["03"], grids["54"]) == (Decimal("1000.00"), Decimal("210.00"))
    liabilities = {
        r.account_code: r.balance for r in balance_sheet(db_conn, "2025-12-31").liabilities_equity
    }
    assert (liabilities["460"], liabilities["451"]) == (Decimal("1000.00"), Decimal("210.00"))


# --- CRUD ---


def test_add_account(db_conn):
    account = add_account(db_conn, "999", "Test Account", "asset")
    assert account.code == "999"
    assert account.label == "Test Account"
    assert account.account_type == "asset"
    assert account.is_active is True


def test_default_doc_required():
    # Balance-sheet accounts (classes 1, 3, 4, 5) are doc-exempt.
    assert default_doc_required("100") == 0  # class 1
    assert default_doc_required("4169") == 0  # class 4 (loan)
    assert default_doc_required("4895") == 0  # class 4 (compte-courant)
    assert default_doc_required("5503") == 0  # class 5 (bank)
    assert default_doc_required("400") == 0  # class 4
    # Class 2 (fixed assets) still needs the invoice.
    assert default_doc_required("230") == 1
    # Every P&L account needs a document: an exemption is the company's own
    # decision, recorded with set_doc_required, never a code komptine ships.
    assert default_doc_required("6110") == 1
    assert default_doc_required("700") == 1
    assert default_doc_required("6402") == 1
    assert default_doc_required("7440") == 1
    # An advance received on an order (46x) needs its advance invoice; 176 does not.
    assert default_doc_required("46") == 1
    assert default_doc_required("460") == 1
    assert default_doc_required("4600") == 1
    assert default_doc_required("176") == 0


def test_add_account_balance_sheet_doc_exempt(db_conn):
    # A class-4 loan account created after the seed must be created
    # doc-exempt so a loan-principal reimbursement never shows as
    # "needs a document".
    add_account(db_conn, "4169", "Prêt", "asset")
    row = db_conn.execute("SELECT doc_required FROM accounts WHERE code = '4169'").fetchone()
    assert row["doc_required"] == 0


def test_add_account_pnl_doc_required(db_conn):
    add_account(db_conn, "6110", "Entretien", "expense")
    row = db_conn.execute("SELECT doc_required FROM accounts WHERE code = '6110'").fetchone()
    assert row["doc_required"] == 1


def test_every_pnl_account_of_the_chart_needs_a_document_until_the_company_exempts_it(db_conn):
    """komptine exempts no P&L account by its code: the company records it, audited."""
    from komptine.accounts import get_doc_exempt_info

    seed_accounts(db_conn, BUNDLED_PCMN)
    pnl = db_conn.execute(
        "SELECT code, doc_required FROM accounts WHERE substr(code, 1, 1) IN ('6', '7')"
    ).fetchall()
    assert pnl and {r["doc_required"] for r in pnl} == {1}

    add_account(db_conn, "7440", "Produits d'exploitation divers", "income")
    exempt = get_doc_exempt_info(db_conn)
    assert not exempt.is_exempt("6402", None) and not exempt.is_exempt("7440", None)
    for code in ("6402", "7440"):
        assert set_doc_required(
            db_conn, code, value=False, username="tester", reason="No pièce per payment"
        )
    exempt = get_doc_exempt_info(db_conn)
    assert exempt.is_exempt("6402", None) and exempt.is_exempt("7440", None)
    audited = db_conn.execute(
        "SELECT entity_id FROM audit_log WHERE entity_type = 'account' ORDER BY entity_id"
    ).fetchall()
    assert [r["entity_id"] for r in audited] == ["6402", "7440"]


def test_add_account_class2_doc_required(db_conn):
    add_account(db_conn, "230", "Installations", "asset")
    row = db_conn.execute("SELECT doc_required FROM accounts WHERE code = '230'").fetchone()
    assert row["doc_required"] == 1


def test_add_account_duplicate(db_conn):
    add_account(db_conn, "999", "Test", "asset")
    with pytest.raises(DuplicateImportError):
        add_account(db_conn, "999", "Test Again", "asset")


def test_add_account_invalid_type(db_conn):
    with pytest.raises(ValidationError, match="Invalid account_type"):
        add_account(db_conn, "999", "Test", "invalid_type")


def test_get_account(db_conn):
    add_account(db_conn, "550", "Banque", "asset")
    account = get_account(db_conn, "550")
    assert account is not None
    assert account.label == "Banque"


def test_get_account_not_found(db_conn):
    assert get_account(db_conn, "999") is None


def test_list_accounts_active_only(db_conn):
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "200", "Immob.", "asset")
    deactivate_account(db_conn, "200")

    active = list_accounts(db_conn, active_only=True)
    assert len(active) == 1
    assert active[0].code == "100"


def test_list_accounts_all(db_conn):
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "200", "Immob.", "asset")
    deactivate_account(db_conn, "200")

    all_accts = list_accounts(db_conn, active_only=False)
    assert len(all_accts) == 2


def test_deactivate_account(db_conn):
    add_account(db_conn, "100", "Capital", "equity")
    deactivate_account(db_conn, "100")
    account = get_account(db_conn, "100")
    assert account is not None
    assert account.is_active is False


def test_deactivate_account_not_found(db_conn):
    with pytest.raises(AccountNotFoundError):
        deactivate_account(db_conn, "999")


# --- doc_required flag ---


def _doc_required(conn, code: str) -> int:
    row = conn.execute("SELECT doc_required FROM accounts WHERE code = ?", (code,)).fetchone()
    return int(row["doc_required"])


_WHO = {"username": "marie", "reason": "Paiements sans pièce"}


def _doc_required_audit(conn) -> list:
    return conn.execute(
        "SELECT username, action, entity_id, changes FROM audit_log "
        "WHERE entity_type = 'account' ORDER BY id"
    ).fetchall()


def test_set_doc_required_clears_and_restores(db_conn):
    add_account(db_conn, "7099", "Produits divers", "income")
    assert _doc_required(db_conn, "7099") == 1

    assert set_doc_required(db_conn, "7099", value=False, **_WHO) is True
    assert _doc_required(db_conn, "7099") == 0

    assert set_doc_required(db_conn, "7099", value=True, **_WHO) is True
    assert _doc_required(db_conn, "7099") == 1


def test_set_doc_required_noop_returns_false(db_conn):
    add_account(db_conn, "7099", "Produits divers", "income")
    # Already required — no write, no change, nothing audited.
    assert set_doc_required(db_conn, "7099", value=True, **_WHO) is False
    assert _doc_required(db_conn, "7099") == 1
    assert _doc_required_audit(db_conn) == []


def test_set_doc_required_unknown_account(db_conn):
    with pytest.raises(AccountNotFoundError):
        set_doc_required(db_conn, "999", value=True, **_WHO)


def test_set_doc_required_flips_exemption(db_conn):
    """A required account is not doc-exempt for the coverage status."""
    from komptine.accounts import get_doc_exempt_info

    add_account(db_conn, "7099", "Produits divers", "income")
    set_doc_required(db_conn, "7099", value=False, **_WHO)
    assert get_doc_exempt_info(db_conn).is_exempt("7099", None) is True

    set_doc_required(db_conn, "7099", value=True, **_WHO)
    assert get_doc_exempt_info(db_conn).is_exempt("7099", None) is False


def test_set_doc_required_records_who_and_why(db_conn):
    """Exempting an account puts a family of payments under N/A: who and why are audited."""
    import json

    add_account(db_conn, "7099", "Produits divers", "income")
    set_doc_required(db_conn, "7099", value=False, **_WHO)
    rows = _doc_required_audit(db_conn)
    assert [(r["username"], r["action"], r["entity_id"]) for r in rows] == [
        ("marie", "update", "7099")
    ]
    changes = json.loads(rows[0]["changes"])
    assert changes["doc_required"] == {"old": True, "new": False}
    assert changes["reason"] == "Paiements sans pièce"


@pytest.mark.parametrize(
    "who, why", [("", "Billetterie"), ("  ", "Billetterie"), ("marie", ""), ("marie", "  ")]
)
def test_set_doc_required_refuses_a_blank_author_or_reason(db_conn, who, why):
    add_account(db_conn, "7099", "Produits divers", "income")
    with pytest.raises(ValidationError):
        set_doc_required(db_conn, "7099", value=False, username=who, reason=why)
    assert _doc_required(db_conn, "7099") == 1
    assert _doc_required_audit(db_conn) == []


def test_cli_set_doc_required_takes_the_author_and_the_reason(tmp_path, monkeypatch):
    import sqlite3

    from click.testing import CliRunner

    from komptine.cli import main
    from komptine.db import init_db

    db_file = tmp_path / "cli.db"

    def connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = connect()
    init_db(seed)
    add_account(seed, "7099", "Produits divers", "income")
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", connect)

    base = ["accounts", "set-doc-required", "7099", "--not-required"]
    refused = CliRunner().invoke(main, [*base, "--username", "marie"])
    assert refused.exit_code != 0
    assert "--reason" in refused.output

    done = CliRunner().invoke(main, [*base, "--username", "marie", "--reason", "Billetterie"])
    assert done.exit_code == 0, done.output
    check = connect()
    assert _doc_required(check, "7099") == 0
    assert [r["username"] for r in _doc_required_audit(check)] == ["marie"]
    check.close()


# --- Fiscal Periods ---

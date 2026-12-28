"""A sole proprietor keeps the same books, without an ISoc estimate or return."""

from decimal import Decimal

import pytest
from openpyxl import load_workbook

from komptine import biztax, form275f, form275u
from komptine.accounts import (
    BUNDLED_PCMN_CSV,
    add_account,
    get_account,
    seed_accounts,
    set_vat_deductibility,
)
from komptine.company import set_company
from komptine.excel import write_pnl_xlsx, write_workbook_xlsx
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry, update_journal_entry
from komptine.reports import balance_sheet, profit_and_loss
from komptine.vat import (
    compute_vat_return,
    load_vat_deductibility_overrides,
    resolve_vat_deductibility,
)
from komptine.vat_filing import enable_vat_filing, prepare_return
from tests.synthetic import valid_vat


def _books(conn, form):
    set_company(
        conn,
        {"legal_form": form, "enterprise_number": valid_vat(32)[2:]},
        username="tester",
    )
    add_account(conn, "550", "Bank", "asset")
    add_account(conn, "700", "Sales", "income")
    for year in (2024, 2025):
        create_journal_entry(
            conn,
            f"{year}-03-01",
            "FIN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("12000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("12000")),
            ],
        )
    return conn


@pytest.fixture
def pp(db_conn):
    return _books(db_conn, "PP")


def test_profit_and_carry_forward_skip_the_fiscal_engine(pp, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A sole proprietor must not run the corporate tax engine")

    monkeypatch.setattr(biztax, "compute_fiscal_tax", unexpected)
    monkeypatch.setattr(biztax, "load_all_filed_provisions", unexpected)
    pnl = profit_and_loss(pp, "2024-01-01", "2025-12-31")
    assert not pnl.corporate_tax_applicable
    assert pnl.tax_provision == pnl.tax_majoration == pnl.tax_catchup == 0
    assert pnl.tax_details == ()
    assert pnl.result_before_tax == pnl.net_result == Decimal("24000")
    assert [r.account_code for r in pnl.rows] == ["700"]
    bs = balance_sheet(pp, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity == Decimal("24000")
    assert {r.account_code: r.balance for r in bs.liabilities_equity} == {"141": Decimal("24000")}


def test_partnership_still_has_corporate_tax(db_conn):
    conn = _books(db_conn, "SNC")
    pnl = profit_and_loss(conn, "2025-01-01", "2025-12-31")
    assert pnl.corporate_tax_applicable
    assert pnl.tax_provision > 0
    assert "670" in {r.account_code for r in pnl.rows}
    bs = balance_sheet(conn, "2025-12-31")
    assert "450" in {r.account_code for r in bs.liabilities_equity}


@pytest.mark.parametrize(
    "operation",
    [
        biztax.compute_fiscal_tax,
        biztax.compute_tax_return,
        form275f.compute_275f,
        form275u.compute_275u,
        form275f.mark_275f_filed,
    ],
)
def test_no_corporate_computation_or_filing(pp, operation):
    with pytest.raises(ValidationError):
        operation(pp, 2025)


def test_reject_corporate_filing_data_and_assessments(pp):
    from komptine.tax_advice import publish_advice

    with pytest.raises(ValidationError, match="sole proprietor"):
        publish_advice(pp, 2025, "Corporate advice", username="tester")
    with pytest.raises(ValidationError, match="sole proprietor"):
        biztax.post_tax_write_off(pp, 2025, username="tester", basis="Example")
    with pytest.raises(ValidationError, match="sole proprietor"):
        biztax.delete_tax_write_off(pp, 2025, username="tester", reason="Correction")
    with pytest.raises(ValidationError):
        biztax.save_biztax_filing_data(pp, 2025, "notes", {})
    with pytest.raises(ValidationError):
        biztax.save_enrolled_tax(pp, 2025, amount="1", reference="Test assessment")
    with pytest.raises(ValidationError):
        form275f.save_275f_filing_data(pp, 2025, "notes", {})
    assert not biztax.load_all_biztax_filing_data(pp, 2025)
    assert not form275f.load_all_275f_filing_data(pp, 2025)


def test_exports_show_the_books_without_a_tax_estimate(pp, tmp_path):
    pnl_file, book_file = tmp_path / "pnl.xlsx", tmp_path / "book.xlsx"
    write_pnl_xlsx(profit_and_loss(pp, "2025-01-01", "2025-12-31"), pnl_file)
    counts = write_workbook_xlsx(pp, book_file, 2025)
    for path in (pnl_file, book_file):
        rows = list(load_workbook(path)["P&L"].values)
        assert not any("tax provision" in str(label).lower() for _, label, _ in rows)
        assert rows[-1][-1] == 12000
        if path == book_file:
            assert counts["P&L"] == len(rows) - 1


@pytest.fixture
def registered(db_conn):
    from tests.test_vat_filing import Books

    set_company(
        db_conn,
        {
            "name": "Jean Exemple",
            "legal_form": "PP",
            "vat_number": valid_vat(32),
            "vat_regime": "quarterly",
        },
        username="tester",
    )
    books = Books(db_conn)
    seed_accounts(db_conn, BUNDLED_PCMN_CSV)
    add_account(db_conn, "612900", "Mixed services", "expense")
    return books


def _assert_both_vat_modes(conn, amount):
    assert compute_vat_return(conn, 2026, 3).grids["59"] == amount
    enable_vat_filing(conn, start="2026-Q3", basis="Example", username="tester")
    prepared = prepare_return(conn, 2026, 3)
    assert not prepared.blockers
    assert prepared.grids["59"] == amount
    return prepared


@pytest.mark.parametrize(
    "method", ["payment-split", "separate-od", "reverse-charge", "od-linked-split", "od-linked-rc"]
)
def test_private_share_of_a_mixed_expense_stays_gross(registered, method):
    from tests.test_vat_filing import _paid

    conn = registered.conn
    day = "2026-08-15"
    reverse = method in ("reverse-charge", "od-linked-rc")
    account = "6040" if reverse else "612900"
    line = ("0", "100", "0", "86") if reverse else ("0.21", "100", "21", "82")
    invoice = registered.doc("purchase_invoice", [line], entity=registered.supplier)
    gross = Decimal("100") if reverse else Decimal("121")
    private = JournalEntryLine("109", gross / 2, Decimal(0))
    if method in ("od-linked-split", "od-linked-rc"):
        if get_account(conn, "4400") is None:
            add_account(conn, "4400", "Suppliers", "liability")
        entry_id = create_journal_entry(
            conn,
            day,
            "OD",
            "Unpaid mixed use",
            [
                private,
                JournalEntryLine(account, gross / 2, Decimal(0)),
                JournalEntryLine("4400", Decimal(0), gross),
            ],
        )
        conn.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
            " VALUES (?, ?, ?, ?)",
            (entry_id, invoice, str(gross), day),
        )
    elif method != "separate-od":
        _paid(conn, 1, day, account, str(gross), invoice)
        entry = conn.execute(
            "SELECT journal_entry_id FROM allocations WHERE document_id = ?", (invoice,)
        ).fetchone()
        update_journal_entry(
            conn,
            entry["journal_entry_id"],
            day,
            "FIN",
            "Mixed use",
            [
                private,
                JournalEntryLine(account, gross / 2, Decimal(0)),
                JournalEntryLine("550", Decimal(0), gross),
            ],
        )
    else:
        _paid(conn, 1, day, account, str(gross), invoice)
        # A separate OD has no invoice link. Only the expense account's
        # recorded deduction tells either VAT engine about the private use.
        set_vat_deductibility(
            conn,
            account,
            Decimal("0.50"),
            effective_from=day,
            basis="Half business use",
            username="tester",
        )
        create_journal_entry(
            conn,
            day,
            "OD",
            "Private share",
            [private, JournalEntryLine(account, Decimal(0), gross / 2)],
        )
    pnl = profit_and_loss(conn, "2026-01-01", "2026-12-31")
    assert pnl.total_expenses == Decimal("50.00")
    bs = balance_sheet(conn, "2026-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    balances = {r.account_code: r.balance for r in bs.assets + bs.liabilities_equity}
    assert balances["451" if reverse else "411"] == Decimal("10.50")
    assert balances["109"] == Decimal("-60.50")
    prepared = _assert_both_vat_modes(conn, Decimal("10.50"))
    if reverse:
        # The goods leg determines the nature grid even with 109 listed first.
        assert prepared.grids["81"] == Decimal("110.50")
        assert prepared.grids["55"] == Decimal("21.00")


@pytest.mark.parametrize("via_od_link", [False, True])
def test_private_payment_never_inherits_a_supplier_deduction(registered, via_od_link):
    import datetime

    from komptine.vat import post_vat_write_off
    from tests.test_vat_filing import _paid

    conn = registered.conn
    invoice = registered.doc(
        "purchase_invoice", [("0.21", "100", "21", "82")], entity=registered.supplier
    )
    if via_od_link:
        add_account(conn, "4400", "Suppliers", "liability")
        entry_id = create_journal_entry(
            conn,
            "2026-08-15",
            "OD",
            "Unpaid private purchase",
            [
                JournalEntryLine("109", Decimal("121"), Decimal(0)),
                JournalEntryLine("4400", Decimal(0), Decimal("121")),
            ],
        )
        conn.execute(
            "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
            " VALUES (?, ?, '121.00', '2026-08-15')",
            (entry_id, invoice),
        )
    else:
        _paid(conn, 1, "2026-08-15", "109", "121", invoice)
    _assert_both_vat_modes(conn, Decimal(0))
    with pytest.raises(ValueError, match="No lost VAT"):
        post_vat_write_off(
            conn, 2029, username="tester", basis="Expired", today=datetime.date(2030, 2, 1)
        )


def test_fixed_asset_corporate_deduction_writers_refuse_sole_proprietor(pp):
    from komptine import fixed_assets

    add_account(pp, "2400", "Equipment", "asset")
    add_account(pp, "6302", "Depreciation", "expense")
    add_account(pp, "2409", "Accumulated depreciation", "asset")
    with pytest.raises(ValidationError, match="sole proprietor"):
        fixed_assets.add_asset(
            pp,
            label="Laptop",
            asset_account="2400",
            depreciation_account="6302",
            accumulated_account="2409",
            acquisition_date="2025-02-01",
            acquisition_cost=Decimal("1200.00"),
            useful_life_years=3,
            deduction_category="standard",
        )
    asset_id = fixed_assets.add_asset(
        pp,
        label="Laptop",
        asset_account="2400",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2025-02-01",
        acquisition_cost=Decimal("1200.00"),
        useful_life_years=3,
    )
    with pytest.raises(ValidationError, match="sole proprietor"):
        fixed_assets.set_deduction_category(
            pp, asset_id, "digital", username="tester", reason="Test"
        )
    with pytest.raises(ValidationError, match="sole proprietor"):
        fixed_assets.set_deduction_attestation(
            pp, asset_id, "ATT-1", username="tester", reason="Test"
        )
    with pytest.raises(ValidationError, match="sole proprietor"):
        fixed_assets.set_deduction_verdict(
            pp,
            asset_id,
            verdict="ok",
            kept_fraction=Decimal("1"),
            basis="Test",
            username="tester",
        )


@pytest.mark.parametrize(("form", "rate"), [("PP", "0"), ("SRL", "1")])
def test_private_rule_is_specific_to_the_sole_proprietors_account(db_conn, form, rate):
    conn = _books(db_conn, form)
    overrides = load_vat_deductibility_overrides(conn)
    assert resolve_vat_deductibility("109", overrides) == Decimal(rate)
    assert resolve_vat_deductibility("1090", overrides) == Decimal("1")


@pytest.mark.parametrize(("purchase_account", "grid"), [("612900", "82"), ("2400", "83")])
def test_business_purchase_paid_personally_via_109_recovers_full_vat(
    registered, purchase_account, grid
):
    """A credit to 109 funds a business purchase; it is not private consumption."""
    conn = registered.conn
    invoice = registered.doc(
        "purchase_invoice", [("0.21", "100", "21", grid)], entity=registered.supplier
    )
    entry_id = create_journal_entry(
        conn,
        "2026-08-15",
        "OD",
        "Paid personally by proprietor",
        [
            JournalEntryLine(purchase_account, Decimal("121.00"), Decimal("0")),
            JournalEntryLine("109", Decimal("0"), Decimal("121.00")),
        ],
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, '121.00', '2026-08-15')",
        (entry_id, invoice),
    )
    prepared = _assert_both_vat_modes(conn, Decimal("21.00"))
    assert prepared.grids[grid] == Decimal("100.00")
    bs = balance_sheet(conn, "2026-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    balances = {r.account_code: r.balance for r in bs.assets + bs.liabilities_equity}
    assert balances["411"] == Decimal("21.00")
    assert balances["109"] == Decimal("121.00")
    if purchase_account == "2400":
        assert balances["2400"] == Decimal("100.00")
    else:
        assert profit_and_loss(conn, "2026-01-01", "2026-12-31").total_expenses == Decimal("100.00")


def test_equipment_purchase_split_between_class_2_and_private_109(registered):
    """A mixed equipment OD booking (Dr 2400 + Dr 109 / Cr 4400) recovers half the VAT."""
    conn = registered.conn
    add_account(conn, "4400", "Suppliers", "liability")
    invoice = registered.doc(
        "purchase_invoice", [("0.21", "100", "21", "83")], entity=registered.supplier
    )
    entry_id = create_journal_entry(
        conn,
        "2026-08-15",
        "OD",
        "Mixed-use equipment",
        [
            JournalEntryLine("2400", Decimal("60.50"), Decimal("0")),
            JournalEntryLine("109", Decimal("60.50"), Decimal("0")),
            JournalEntryLine("4400", Decimal("0"), Decimal("121.00")),
        ],
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, '121.00', '2026-08-15')",
        (entry_id, invoice),
    )
    prepared = _assert_both_vat_modes(conn, Decimal("10.50"))
    assert prepared.grids["83"] == Decimal("110.50")
    bs = balance_sheet(conn, "2026-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    balances = {r.account_code: r.balance for r in bs.assets + bs.liabilities_equity}
    assert balances["2400"] == Decimal("50.00")
    assert balances["411"] == Decimal("10.50")
    assert balances["109"] == Decimal("-60.50")


def test_sale_collected_personally_on_109_declares_full_output_vat(registered):
    """A debit to 109 collecting a business sale never absorbs output VAT."""
    conn = registered.conn
    sale = registered.doc("sale_invoice", [("0.21", "100", "21", "03")])
    entry_id = create_journal_entry(
        conn,
        "2026-08-15",
        "OD",
        "Cash sale kept by proprietor",
        [
            JournalEntryLine("109", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("121.00")),
        ],
    )
    conn.execute(
        "INSERT INTO entry_document_links (entry_id, document_id, allocated_amount, vat_date)"
        " VALUES (?, ?, '121.00', '2026-08-15')",
        (entry_id, sale),
    )
    assert compute_vat_return(conn, 2026, 3).grids["54"] == Decimal("21.00")
    enable_vat_filing(conn, start="2026-Q3", basis="Example", username="tester")
    assert prepare_return(conn, 2026, 3).grids["54"] == Decimal("21.00")
    assert profit_and_loss(conn, "2026-01-01", "2026-12-31").total_income == Decimal("100.00")
    bs = balance_sheet(conn, "2026-12-31")
    balances = {r.account_code: r.balance for r in bs.assets + bs.liabilities_equity}
    assert balances["451"] == Decimal("21.00")
    assert balances["109"] == Decimal("-121.00")

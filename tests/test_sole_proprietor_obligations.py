"""A sole proprietor keeps and closes the books without a corporate filing stage."""

import datetime
from decimal import Decimal

import pytest

from komptine import biztax, bnb, open_items, year_close, year_end
from komptine.accounts import add_account
from komptine.audit import run_audit
from komptine.company import set_company
from komptine.doctor import diagnose, mark_done
from komptine.entities import ensure_own_entity
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.matching import add_rule
from tests.synthetic import valid_vat
from tests.test_vat_filing import Books


@pytest.fixture
def proprietor(db_conn):
    set_company(
        db_conn,
        {"name": "Jean Exemple", "legal_form": "PP", "enterprise_number": valid_vat(32)[2:]},
        username="tester",
    )
    add_account(db_conn, "550", "Bank", "asset")
    ensure_own_entity(db_conn, "Jean Exemple")
    add_account(db_conn, "440", "Suppliers", "liability")
    add_account(db_conn, "700", "Sales", "income")
    return db_conn


def _books(conn):
    for day, journal, code in (("2025-01-01", "OUV", "440"), ("2025-03-01", "OD", "700")):
        create_journal_entry(
            conn,
            day,
            journal,
            "Example",
            [
                JournalEntryLine("550", Decimal("300"), Decimal("0")),
                JournalEntryLine(code, Decimal("0"), Decimal("300")),
            ],
        )


def _steps(conn, year=2025):
    diagnosis = diagnose(conn, year, today=datetime.date(2026, 3, 1), linked_conn=None)
    return {s.step: s for s in diagnosis.steps}


def test_doctor_preserves_the_opening_and_year_end_but_skips_corporate_work(proprietor):
    steps = _steps(proprietor)
    assert steps["01"].status != "todo", steps["01"].findings
    assert not any(
        "constitution" in finding.message or "275F" in finding.message
        for finding in steps["01"].findings
    )
    assert steps["02"].status == "todo"
    assert any("opening load" in (f.command or "") for f in steps["02"].findings)
    assert not any("XBRL" in (f.command or "") for f in steps["02"].findings)

    _books(proprietor)
    steps = _steps(proprietor)
    assert steps["02"].status == "done"
    assert steps["07"].status == "todo"
    assert any("provisions" in f.message for f in steps["07"].findings)
    year_end.set_provisions(proprietor, 2025, items=None, basis="No risks", username="tester")
    steps = _steps(proprietor)
    assert steps["07"].status == "done"
    assert steps["08"].status == "not_applicable"
    assert steps["09"].status == "manual"
    assert steps["10"].status == "not_applicable"
    info = " ".join(f.message for f in steps["07"].findings if f.level == "info")
    assert all(label in info for label in ("BNB", "BizTax", "275F", "CSA", "not applicable"))
    assert _steps(proprietor, 2026)["08"].status == "not_applicable"


def test_audit_marks_corporate_checks_inapplicable_but_keeps_book_checks(proprietor):
    _books(proprietor)
    checks = {c.key: c for c in run_audit(proprietor, 2025).checks}
    for key in ("net_assets_alarm", "debt_maturity", "fa_note_bs_footing"):
        assert checks[key].passed and checks[key].details == "Not applicable"
    for key in ("balance_sheet_equation", "fixed_asset_coverage", "vat_expansion_consistency"):
        assert checks[key].passed and checks[key].details != "Not applicable"


def test_new_vat_registered_business_skips_the_opening_but_keeps_vat(proprietor):
    set_company(proprietor, {"vat_number": valid_vat(32)}, username="tester")
    biztax.save_constitution_date(proprietor, "2025-03-01", basis="Registration", username="tester")
    steps = _steps(proprietor)
    assert steps["02"].status == "not_applicable"
    assert steps["08"].status == "not_applicable"
    assert steps["10"].status == "check"


def test_close_and_reopen_without_either_filing_stage(proprietor):
    _books(proprietor)
    closed = year_close.close_year(proprietor, 2025, closed_by="tester")
    assert Decimal(closed["net_result"]) == Decimal("300")
    with pytest.raises(ValidationError, match="2025 is closed"):
        set_company(proprietor, {"legal_form": "SRL"}, username="tester")
    assert year_close.integrity_check(proprietor, 2025)["is_clean"]
    assert _steps(proprietor, 2026)["02"].status == "done"
    for mark in (year_close.mark_bnb_filed, year_close.mark_biztax_filed):
        with pytest.raises(ValidationError):
            mark(proprietor, 2025, filed_by="tester")
    assert year_close.get_filing_info(proprietor, 2025) is None
    year_close.reopen_year(proprietor, 2025, reopened_by="tester", reason="Review")
    assert not year_close.is_year_closed(proprietor, 2025)


def test_no_implicit_corporate_model_or_filing_data(proprietor):
    with pytest.raises(ValidationError):
        bnb.company_model(proprietor)
    for operation in (
        bnb.bnb_identification_status,
        bnb.ensure_prior_override,
        bnb.compute_annual_accounts,
    ):
        with pytest.raises(ValidationError):
            operation(proprietor, 2025)
    with pytest.raises(ValidationError):
        bnb.save_filing_data(proprietor, 2025, "identification", {})
    with pytest.raises(ValidationError):
        bnb.save_pnl_disclosure(proprietor, 2025, True)
    with pytest.raises(ValidationError):
        biztax.save_small_company(proprietor, 2025, applies=True, basis="Test")
    assert bnb.load_all_filing_data(proprietor, 2025) == {}
    assert biztax.load_small_company(proprietor, 2025) is None


def test_changing_the_tax_scope_invalidates_a_previous_handover(proprietor):
    _books(proprietor)
    year_end.set_provisions(proprietor, 2025, items=None, basis="No risks", username="tester")
    mark_done(
        proprietor,
        2025,
        "09",
        note="Books delivered",
        username="tester",
        today=datetime.date(2026, 3, 1),
    )
    assert _steps(proprietor)["09"].status == "done"
    set_company(proprietor, {"legal_form": "SRL"}, username="tester")
    assert _steps(proprietor)["09"].status == "manual"


def test_pp_provision_needs_no_tax_treatment_or_taxed_opening(proprietor):
    add_account(proprietor, "164", "Provisions", "liability")
    create_journal_entry(
        proprietor,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("80"), Decimal("0")),
            JournalEntryLine("164", Decimal("0"), Decimal("80")),
        ],
    )
    assert not any(
        "1009" in f.message or "194" in f.message for f in _steps(proprietor)["07"].findings
    )
    item = {"kind": "other", "label": "Repairs", "amount": "100"}
    with pytest.raises(ValidationError, match="Omit"):
        year_end.set_provisions(
            proprietor,
            2025,
            items=[dict(item, tax="exempt")],
            basis="Repair estimate",
            username="tester",
        )
    with pytest.raises(ValidationError, match="Omit"):
        year_end.set_provisions(
            proprietor,
            2025,
            items=[item],
            basis="Repair estimate",
            username="tester",
            opening_taxed=Decimal("10"),
        )
    answer = year_end.set_provisions(
        proprietor, 2025, items=[item], basis="Repair estimate", username="tester"
    )
    assert answer.entry_id
    assert year_end.provisions_of(answer)[0].amount == Decimal("100")
    assert not year_end.provisions_of(answer)[0].tax
    with pytest.raises(ValidationError, match="year-end clear"):
        set_company(proprietor, {"legal_form": "SRL"}, username="tester")
    year_end.clear_answer(proprietor, 2025, "provisions", username="tester", reason="Wrong form")
    set_company(proprietor, {"legal_form": "SRL"}, username="tester")
    with pytest.raises(ValidationError, match="taxed"):
        year_end.set_provisions(
            proprietor, 2025, items=[item], basis="Repair estimate", username="tester"
        )


def test_pp_write_down_needs_no_tax_decision_but_cannot_become_a_corporate_one(db_conn):
    books = Books(db_conn)
    add_account(db_conn, "400", "Customers", "asset")
    set_company(
        db_conn,
        {"name": "Jean Exemple", "legal_form": "PP", "enterprise_number": valid_vat(32)[2:]},
        username="tester",
    )
    add_rule(db_conn, entity_id=books.customer, account_code="700")
    doc = books.doc(
        "sale_invoice", [("0", "120", "0", "00")], entity=books.customer, on="2025-01-05"
    )
    open_items.book_unpaid(db_conn, 2025, username="tester")
    with pytest.raises(ValidationError, match="Omit"):
        year_end.set_write_down(
            db_conn,
            doc,
            2025,
            amount=Decimal("70"),
            reason="Overdue",
            username="tester",
            tax_treatment="taxed",
        )
    done = year_end.set_write_down(
        db_conn, doc, 2025, amount=Decimal("70"), reason="Overdue", username="tester"
    )
    assert done.entry_id and done.tax_treatment == "none"
    with pytest.raises(ValidationError, match="year-end clear"):
        set_company(db_conn, {"legal_form": "SRL"}, username="tester")
    year_end.clear_write_down(db_conn, doc, 2025, username="tester", reason="Wrong form")
    set_company(db_conn, {"legal_form": "SRL"}, username="tester")
    with pytest.raises(ValidationError, match="tax treatment"):
        year_end.set_write_down(
            db_conn, doc, 2025, amount=Decimal("70"), reason="Overdue", username="tester"
        )


@pytest.mark.parametrize("owner_first", [False, True])
def test_book_unpaid_preserves_private_share_of_a_split_later_payment(db_conn, owner_first):
    from komptine.accounts import BUNDLED_PCMN_CSV, seed_accounts
    from komptine.journal import update_journal_entry
    from komptine.reports import balance_sheet, profit_and_loss
    from komptine.vat import compute_vat_return
    from komptine.vat_filing import enable_vat_filing, prepare_return
    from tests.test_vat_filing import _paid

    books = Books(db_conn)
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
    seed_accounts(db_conn, BUNDLED_PCMN_CSV)
    doc = books.doc(
        "purchase_invoice",
        [("0.21", "100", "21", "82")],
        entity=books.supplier,
        on="2025-12-15",
    )
    _paid(db_conn, 1, "2026-01-12", "6100", "121", doc)
    je_id = db_conn.execute(
        "SELECT journal_entry_id FROM allocations WHERE document_id = ?", (doc,)
    ).fetchone()["journal_entry_id"]
    split = [
        JournalEntryLine("109", Decimal("60.50"), Decimal("0")),
        JournalEntryLine("6100", Decimal("60.50"), Decimal("0")),
    ]
    if not owner_first:
        split.reverse()
    update_journal_entry(
        db_conn,
        je_id,
        "2026-01-12",
        "FIN",
        "January mixed payment",
        [*split, JournalEntryLine("550", Decimal("0"), Decimal("121.00"))],
    )
    result = open_items.book_unpaid(db_conn, 2025, username="tester")
    assert len(result.booked) == 1 and not result.left
    assert len(result.settled) == 1
    assert open_items.inconsistencies(db_conn) == []
    assert profit_and_loss(db_conn, "2025-01-01", "2025-12-31").total_expenses == Decimal("50.00")
    bs = balance_sheet(db_conn, "2025-12-31")
    balances = {r.account_code: r.balance for r in bs.assets + bs.liabilities_equity}
    assert balances["411"] == Decimal("10.50")
    assert balances["109"] == Decimal("-60.50")
    assert balances["440"] == Decimal("121.00")
    assert compute_vat_return(db_conn, 2025, 4).grids["59"] == Decimal("10.50")
    enable_vat_filing(db_conn, start="2025-Q4", basis="Test", username="tester")
    assert prepare_return(db_conn, 2025, 4).grids["59"] == Decimal("10.50")


def test_book_unpaid_refuses_to_unlink_an_unpreservable_split_payment(db_conn):
    from komptine.accounts import BUNDLED_PCMN_CSV, seed_accounts
    from komptine.journal import update_journal_entry
    from komptine.vat import compute_vat_return
    from tests.test_vat_filing import _paid

    books = Books(db_conn)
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
    seed_accounts(db_conn, BUNDLED_PCMN_CSV)
    doc = books.doc(
        "purchase_invoice",
        [("0.21", "100", "21", "82")],
        entity=books.supplier,
        on="2025-12-15",
    )
    _paid(db_conn, 1, "2026-01-12", "6100", "121", doc)
    je_id = db_conn.execute(
        "SELECT journal_entry_id FROM allocations WHERE document_id = ?", (doc,)
    ).fetchone()["journal_entry_id"]
    update_journal_entry(
        db_conn,
        je_id,
        "2026-01-12",
        "FIN",
        "Split across asset and 109",
        [
            JournalEntryLine("2400", Decimal("60.50"), Decimal("0")),
            JournalEntryLine("109", Decimal("60.50"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00")),
        ],
    )
    result = open_items.book_unpaid(db_conn, 2025, username="tester")
    assert not result.booked and len(result.left) == 1
    assert "is split across" in result.left[0].blocker
    assert (
        db_conn.execute(
            "SELECT COUNT(*) AS n FROM allocations WHERE document_id = ?", (doc,)
        ).fetchone()["n"]
        == 1
    )
    assert compute_vat_return(db_conn, 2025, 4).grids["59"] == Decimal("10.50")


def test_changing_form_invalidates_step_06_when_owner_vat_changes_figures(db_conn):
    from komptine.accounts import BUNDLED_PCMN_CSV, seed_accounts
    from komptine.journal import update_journal_entry
    from komptine.vat import compute_vat_return
    from tests.test_vat_filing import _paid

    books = Books(db_conn)
    set_company(
        db_conn,
        {
            "name": "Exemple",
            "legal_form": "SRL",
            "vat_number": valid_vat(32),
            "vat_regime": "quarterly",
        },
        username="tester",
    )
    seed_accounts(db_conn, BUNDLED_PCMN_CSV)
    add_account(db_conn, "109", "Owner equity", "equity")
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, label, account_code, currency)"
        " VALUES ('BE00', 'Main', '550', 'EUR')"
    )
    create_journal_entry(
        db_conn,
        "2024-06-01",
        "OD",
        "Prior-year sale",
        [
            JournalEntryLine("550", Decimal("200"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("200")),
        ],
    )
    doc = books.doc(
        "purchase_invoice",
        [("0.21", "100", "21", "82")],
        entity=books.supplier,
        on="2025-08-15",
    )
    _paid(db_conn, 1, "2025-08-15", "6100", "121", doc)
    je_id = db_conn.execute(
        "SELECT journal_entry_id FROM allocations WHERE document_id = ?", (doc,)
    ).fetchone()["journal_entry_id"]
    update_journal_entry(
        db_conn,
        je_id,
        "2025-08-15",
        "FIN",
        "Mixed purchase",
        [
            JournalEntryLine("6100", Decimal("60.50"), Decimal("0")),
            JournalEntryLine("109", Decimal("60.50"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00")),
        ],
    )
    assert compute_vat_return(db_conn, 2025, 3).grids["59"] == Decimal("21.00")
    for yr in (2024, 2025):
        mark_done(
            db_conn,
            yr,
            "06",
            note="Reviewed",
            username="tester",
            today=datetime.date(2026, 3, 1),
        )
    assert _steps(db_conn, 2024)["06"].status == "done"
    assert _steps(db_conn, 2025)["06"].status == "done"

    set_company(db_conn, {"legal_form": "PP"}, username="tester")
    assert compute_vat_return(db_conn, 2025, 3).grids["59"] == Decimal("10.50")
    assert _steps(db_conn, 2024)["06"].status == "done"
    assert _steps(db_conn, 2025)["06"].status == "manual"

    mark_done(
        db_conn,
        2025,
        "06",
        note="Re-reviewed as PP",
        username="tester",
        today=datetime.date(2026, 3, 1),
    )
    assert _steps(db_conn, 2025)["06"].status == "done"
    set_company(db_conn, {"legal_form": "SRL"}, username="tester")
    assert _steps(db_conn, 2025)["06"].status == "manual"

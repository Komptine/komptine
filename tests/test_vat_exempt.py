"""Input VAT deductibility for VAT-exempt, franchise, and non-VAT-registered companies.

Under Belgian VAT law (art. 44 & art. 45 §1 CTVA for exempt entities; art. 56bis §4 CTVA,
introduced by art. 15 of the law of 10 February 2026, for small-business franchise) and
Belgian accounting law (art. 3:14 AR/CSA), non-recoverable input VAT forms part of the
expense or asset acquisition cost and must never be split onto account 411 (TVA à
récupérer). Under art. 50 §1, 1° CTVA, an art. 44 exempt company may hold an enterprise
number without a Belgian VAT number. Under art. 51 §2 CTVA, reverse-charge purchases
still generate 21% VAT due on 451 and increase the cost/asset when input VAT is not
deductible.
"""

from __future__ import annotations

import datetime
from decimal import Decimal

import pytest

from komptine.audit import (
    _check_fa_note_ties_to_balance_sheet,
    _check_fixed_asset_register_coverage,
    _check_vat_cap_inheritance,
)
from komptine.company import load_company, set_company
from komptine.doctor import diagnose
from komptine.exceptions import ValidationError
from komptine.fixed_assets import add_asset, get_asset, list_assets
from komptine.journal import (
    JournalEntryLine,
    create_journal_entry,
    expand_entry_vat,
    get_journal_entry,
)
from komptine.reports import (
    balance_sheet,
    dna_report,
    pnl_by_entity,
    profit_and_loss,
    trial_balance,
)
from komptine.vat import (
    company_input_vat_deductible,
    compute_vat_return,
    resolve_vat_deductibility,
    vat_grid_detail,
)
from komptine.workspace import create_workspace, vat_mode_text

ENTERPRISE = "0123456749"
IBAN = "BE68539007547034"


def _seed_expense_scenario(conn) -> tuple[int, int]:
    """Seed one paid 121.00 EUR purchase invoice (100 + 21 VAT) booked on 6120,
    one 121.00 EUR fuel bill on 6140 (a DNA-capped prefix), and one paid
    1210.00 EUR laptop (1000 + 210 VAT) booked on 240."""
    for code, label, acct_type in (
        ("550", "Banque", "asset"),
        ("240", "Mobilier et matériel de bureau", "asset"),
        ("2409", "Amortissements actés sur matériel de bureau", "asset"),
        ("6120", "Fournitures et services", "expense"),
        ("6140", "Carburants", "expense"),
        ("6302", "Dotations aux amortissements", "expense"),
        ("411", "TVA à récupérer", "asset"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES (?, 'EUR', '550', 'Compte courant')",
        (IBAN,),
    )
    conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Fournisseur Test SA', 'supplier')"
    )
    entity_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # 1. Expense purchase: 100.00 + 21.00 VAT = 121.00 on 6120
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-EXP-1', '2025-03-10', '2025-03-10', '-121.00', "
        "'Fournisseur Test SA', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_exp = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, source_file, "
        "entity_id) "
        "VALUES ('doc-exp-1', 'ch-exp-1', 'purchase_invoice', 'Fournisseur Test SA', 'F-2025-1', "
        "'2025-03-05', '100.00', '21.00', '121.00', 'EUR', 'f1.pdf', ?)",
        (entity_id,),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('doc-exp-1', '0.21', '100.00', '21.00', '82')"
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'doc-exp-1', '121.00')",
        (tx_exp,),
    )
    je_exp = create_journal_entry(
        conn,
        "2025-03-10",
        "FIN",
        "Fournisseur Test SA",
        [
            JournalEntryLine("6120", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00")),
        ],
        bank_transaction_id=tx_exp,
    )

    # 2. Fuel bill on 6140 (DNA prefix capped at 35% VAT for regular companies)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-FUEL-1', '2025-03-12', '2025-03-12', '-121.00', "
        "'Fournisseur Test SA', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_fuel = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, source_file, "
        "entity_id) "
        "VALUES ('doc-fuel-1', 'ch-fuel-1', 'purchase_invoice', 'Fournisseur Test SA', "
        "'F-2025-F', '2025-03-11', '100.00', '21.00', '121.00', 'EUR', 'f-fuel.pdf', ?)",
        (entity_id,),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('doc-fuel-1', '0.21', '100.00', '21.00', '82')"
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'doc-fuel-1', '121.00')",
        (tx_fuel,),
    )
    create_journal_entry(
        conn,
        "2025-03-12",
        "FIN",
        "Carburant",
        [
            JournalEntryLine("6140", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00")),
        ],
        bank_transaction_id=tx_fuel,
    )

    # 3. Capitalised laptop: 1000.00 + 210.00 VAT = 1210.00 on 240
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-FA-1', '2025-01-01', '2025-01-01', '-1210.00', "
        "'Fournisseur Test SA', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_fa = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, source_file, "
        "entity_id) "
        "VALUES ('doc-fa-1', 'ch-fa-1', 'purchase_invoice', 'Fournisseur Test SA', 'F-2025-2', "
        "'2025-01-01', '1000.00', '210.00', '1210.00', 'EUR', 'f2.pdf', ?)",
        (entity_id,),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('doc-fa-1', '0.21', '1000.00', '210.00', '83')"
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'doc-fa-1', '1210.00')",
        (tx_fa,),
    )
    create_journal_entry(
        conn,
        "2025-01-01",
        "FIN",
        "Ordinateur portable",
        [
            JournalEntryLine("240", Decimal("1210.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1210.00")),
        ],
        bank_transaction_id=tx_fa,
    )
    asset_id = add_asset(
        conn,
        label="Ordinateur portable",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2025-01-01",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=3,
        bank_transaction_id=tx_fa,
    )
    conn.commit()
    return je_exp, asset_id


def test_resolve_vat_deductibility_returns_zero_when_company_cannot_deduct():
    assert resolve_vat_deductibility("6120", company_deductible=False) == Decimal("0")
    assert resolve_vat_deductibility(
        "6120", overrides={"6120": Decimal("1")}, company_deductible=False
    ) == Decimal("0")
    assert resolve_vat_deductibility(None, company_deductible=False) == Decimal("0")


def test_exempt_regime_allowed_without_vat_number_in_company_and_setup(db_conn, tmp_path):
    """Art. 44 exempt companies may record --vat-regime exempt with an enterprise number alone."""
    set_company(
        db_conn,
        {
            "name": "Exemple Médical SRL",
            "enterprise_number": ENTERPRISE,
            "legal_form": "SRL",
            "vat_regime": "exempt",
        },
        username="agent",
    )
    recorded = load_company(db_conn)
    assert recorded["enterprise_number"] == ENTERPRISE
    assert recorded["vat_number"] is None
    assert recorded["vat_regime"] == "exempt"
    assert not company_input_vat_deductible(db_conn)

    # Doctor step 10 reports exempt regime cleanly even without a VAT number.
    doc_report = diagnose(db_conn, year=2025, today=datetime.date(2025, 6, 1), linked_conn=None)
    vat_step = next(s for s in doc_report.steps if s.step == "10")
    assert vat_step.status == "not_applicable"
    assert any("exempt" in f.message for f in vat_step.findings)

    # Periodic regimes still require a Belgian VAT number.
    for regime in ("quarterly", "monthly", "mixed"):
        with pytest.raises(ValidationError, match="goes with a VAT number"):
            set_company(db_conn, {"vat_regime": regime}, username="agent")

    # Setup also accepts --vat-regime exempt without --vat-number.
    res = create_workspace(
        "exemple-medical",
        company_name="Exemple Médical SRL",
        legal_form="SRL",
        vat_number=None,
        enterprise_number=ENTERPRISE,
        vat_regime="exempt",
        vat_filing=False,
        username="admin",
        root=tmp_path,
    )
    assert res.vat_number is None
    assert res.vat_regime == "exempt"
    assert res.vat_filing_start is None
    assert "exempt" in vat_mode_text(res)


def test_franchise_before_vat_number_flags_missing_identification(db_conn):
    with pytest.raises(ValidationError, match="enterprise number"):
        set_company(db_conn, {"vat_regime": "franchise"}, username="agent")
    set_company(db_conn, {"name": "Exemple SRL", "enterprise_number": ENTERPRISE}, username="agent")
    set_company(db_conn, {"vat_regime": "franchise"}, username="agent")
    set_company(db_conn, {"address_city": "Namur"}, username="agent")
    assert load_company(db_conn)["vat_regime"] == "franchise"
    assert load_company(db_conn)["vat_number"] is None
    assert not company_input_vat_deductible(db_conn)

    def vat_step():
        report = diagnose(db_conn, year=2025, today=datetime.date(2025, 6, 1), linked_conn=None)
        return next(s for s in report.steps if s.step == "10")

    assert vat_step().status == "todo"
    assert any("VAT identification number" in f.message for f in vat_step().findings)
    set_company(db_conn, {"vat_number": f"BE{ENTERPRISE}"}, username="agent")
    assert vat_step().status == "not_applicable"
    assert not company_input_vat_deductible(db_conn)


def test_removing_vat_number_preserves_exempt_regime(db_conn):
    set_company(
        db_conn,
        {
            "name": "Exemple Médical SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "exempt",
        },
        username="agent",
    )
    gone = set_company(
        db_conn,
        {"vat_number": None, "enterprise_number": ENTERPRISE},
        username="agent",
    )
    assert "vat_regime" not in gone
    assert load_company(db_conn)["vat_regime"] == "exempt"


@pytest.mark.parametrize(
    "identity",
    [
        {"name": "Exemple Médical SRL", "enterprise_number": ENTERPRISE, "vat_regime": "exempt"},
        {
            "name": "Exemple Médical SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "exempt",
        },
        {
            "name": "Exemple Franchise SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "franchise",
        },
        {"name": "Exemple Sans TVA SRL", "enterprise_number": ENTERPRISE},
    ],
)
def test_non_deductible_company_books_gross_and_zero_411(db_conn, identity):
    """Purchases stay gross TTC in 6x/2x and 411 stays 0.00 across every report and register."""
    set_company(db_conn, identity, username="agent")
    db_conn.commit()
    assert not company_input_vat_deductible(db_conn)

    je_exp, asset_id = _seed_expense_scenario(db_conn)

    # 1. Per-entry VAT expansion: no 411 split, 6120 stays 121.00 gross
    expanded = expand_entry_vat(db_conn, get_journal_entry(db_conn, je_exp))
    assert all(line.account_code != "411" for line in expanded.lines)
    exp_lines = [line for line in expanded.lines if line.account_code == "6120"]
    assert len(exp_lines) == 1 and exp_lines[0].debit == Decimal("121.00")

    # 2. Trial balance & balance sheet: 6120 = 121.00, 240 = 1210.00, 411 = 0.00
    tb = {r.account_code: r for r in trial_balance(db_conn, "2025-01-01", "2025-12-31")}
    assert tb["6120"].closing_debit == Decimal("121.00")
    assert tb["6140"].closing_debit == Decimal("121.00")
    assert tb["240"].closing_debit == Decimal("1210.00")
    assert "411" not in tb or tb["411"].closing_debit == Decimal("0.00")

    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    bs_assets: dict[str, Decimal] = {}
    for row in bs.assets:
        bs_assets[row.account_code] = row.balance
        for sub in row.subrows or ():
            bs_assets[sub.account_code] = sub.balance
    assert bs_assets["240"] == Decimal("1210.00")
    assert bs_assets.get("411", Decimal("0.00")) == Decimal("0.00")

    # 3. P&L and P&L by entity: 6120 = 121.00, 6140 = 121.00 gross
    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    pnl_exp = {r.account_code: r.amount for r in pnl.rows}
    assert pnl_exp["6120"] == Decimal("121.00")
    assert pnl_exp["6140"] == Decimal("121.00")

    by_ent = pnl_by_entity(db_conn, "2025-01-01", "2025-12-31")
    assert by_ent.entity_expense == Decimal("242.00")

    # 4. DNA report: 0% VAT deductibility, 121.00 gross expense on 6140
    dna = {r.account_code: r for r in dna_report(db_conn, 2025).rows}
    assert dna["6140"].expense_amount == Decimal("121.00")
    assert dna["6140"].vat_deductibility_pct == Decimal("0")

    # 5. Fixed asset register: 0.00 recoverable VAT, 1210.00 net cost
    asset = get_asset(db_conn, asset_id)
    assert asset is not None
    assert asset.recoverable_vat == Decimal("0.00")
    assert asset.net_acquisition_cost == Decimal("1210.00")
    assert list_assets(db_conn)[0].net_acquisition_cost == Decimal("1210.00")

    # 6. Payment-linked VAT return: grid 59 is 0.00
    vat_ret = compute_vat_return(db_conn, 2025, 1)
    assert vat_ret.grids["59"] == Decimal("0.00")
    assert vat_grid_detail(db_conn, 2025, 1, "59") == []

    # 7. Audit checks: FA note ties to balance sheet, coverage passes, no VAT-cap warnings
    assert _check_fa_note_ties_to_balance_sheet(db_conn, year=2025).passed
    assert _check_fixed_asset_register_coverage(db_conn, year=2025).passed
    assert _check_vat_cap_inheritance(db_conn, year=2025).passed


def test_quarterly_vat_registered_company_still_splits_411(db_conn):
    """Regression control: normal quarterly VAT-registered companies still recover 411."""
    set_company(
        db_conn,
        {
            "name": "Exemple Normal SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
        },
        username="agent",
    )
    db_conn.commit()
    assert company_input_vat_deductible(db_conn)

    je_exp, asset_id = _seed_expense_scenario(db_conn)

    expanded = expand_entry_vat(db_conn, get_journal_entry(db_conn, je_exp))
    by_acct = {line.account_code: line.debit for line in expanded.lines if line.debit > 0}
    assert by_acct["6120"] == Decimal("100.00")
    assert by_acct["411"] == Decimal("21.00")

    asset = get_asset(db_conn, asset_id)
    assert asset is not None
    assert asset.recoverable_vat == Decimal("210.00")
    assert asset.net_acquisition_cost == Decimal("1000.00")


def test_regime_change_preserves_bnb_filed_year_figures_and_asset_cost(db_conn):
    """Critical: switching to franchise/exempt after BNB-filing a prior deductible year
    must preserve that filed year's recoverable VAT (238.35) and asset net cost (1000.00)."""
    from komptine.year_close import close_year, integrity_check, mark_bnb_filed

    set_company(
        db_conn,
        {
            "name": "Exemple Transition SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="agent",
    )
    db_conn.commit()

    # Seed 2024 under quarterly regime: 6120 (+21 VAT), 6140 (+7.35 VAT @ 35%), 240 (+210 VAT)
    # Total 2024 recoverable VAT = 238.35; laptop net cost = 1000.00.
    _je_exp, asset_id = _seed_expense_scenario(db_conn)
    db_conn.execute(
        "UPDATE bank_transactions "
        "SET tx_date = replace(tx_date, '2025-', '2024-'), "
        "booking_date = replace(booking_date, '2025-', '2024-')"
    )
    db_conn.execute("UPDATE journal_entries SET entry_date = replace(entry_date, '2025-', '2024-')")
    db_conn.execute("UPDATE documents SET document_date = replace(document_date, '2025-', '2024-')")
    db_conn.execute(
        "UPDATE fixed_assets SET acquisition_date = replace(acquisition_date, '2025-', '2024-')"
    )
    db_conn.commit()

    bs_before = balance_sheet(db_conn, "2024-12-31")
    vat_before = {r.account_code: r.balance for r in bs_before.assets}["411"]
    assert vat_before == Decimal("238.35")
    assert get_asset(db_conn, asset_id).net_acquisition_cost == Decimal("1000.00")

    # Close and BNB-file 2024
    close_year(db_conn, 2024, closed_by="agent")
    mark_bnb_filed(db_conn, 2024, "agent", reference="BNB-2024")
    db_conn.commit()

    # Explicit retroactive effective_from inside the filed year is refused.
    with pytest.raises(ValidationError, match="locked period end 2024-12-31"):
        set_company(
            db_conn,
            {"vat_regime": "franchise"},
            username="agent",
            effective_from="2024-06-01",
        )

    # Switching regime without effective_from auto-anchors at 2025-01-01.
    set_company(db_conn, {"vat_regime": "franchise"}, username="agent")
    db_conn.commit()

    # 2024 figures and asset cost remain untouched and integrity_check stays clean.
    bs_after = balance_sheet(db_conn, "2024-12-31")
    vat_after = {r.account_code: r.balance for r in bs_after.assets}["411"]
    assert vat_after == Decimal("238.35")
    assert get_asset(db_conn, asset_id).net_acquisition_cost == Decimal("1000.00")
    assert integrity_check(db_conn, 2024)["is_clean"]

    # A new 2025 purchase under franchise books gross (121.00) with 0.00 new 411.
    entity_id = db_conn.execute("SELECT id FROM entities LIMIT 1").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-2025-1', '2025-02-10', '2025-02-10', '-121.00', "
        "'Fournisseur Test SA', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_2025 = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, source_file, "
        "entity_id) "
        "VALUES ('doc-2025-1', 'ch-2025-1', 'purchase_invoice', 'Fournisseur Test SA', 'F-2025-9', "
        "'2025-02-05', '100.00', '21.00', '121.00', 'EUR', 'f25.pdf', ?)",
        (entity_id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('doc-2025-1', '0.21', '100.00', '21.00', '82')"
    )
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'doc-2025-1', '121.00')",
        (tx_2025,),
    )
    je_2025 = create_journal_entry(
        db_conn,
        "2025-02-10",
        "FIN",
        "Fournisseur Test SA",
        [
            JournalEntryLine("6120", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00")),
        ],
        bank_transaction_id=tx_2025,
    )
    db_conn.commit()

    exp_2025 = expand_entry_vat(db_conn, get_journal_entry(db_conn, je_2025))
    assert all(line.account_code != "411" for line in exp_2025.lines)
    pnl_2025 = {
        r.account_code: r.amount for r in profit_and_loss(db_conn, "2025-01-01", "2025-12-31").rows
    }
    assert pnl_2025["6120"] == Decimal("121.00")


def test_expired_vat_write_off_excluded_for_exempt_company(db_conn):
    """Expired purchase invoices from an exempt period never enter the lost-VAT write-off pool."""
    from komptine.vat import lost_vat_breakdown, post_vat_write_off, vat_timebar_states

    set_company(
        db_conn,
        {"name": "Exemple Médical SRL", "enterprise_number": ENTERPRISE, "vat_regime": "exempt"},
        username="agent",
    )
    db_conn.commit()
    _seed_expense_scenario(db_conn)
    # Age doc-exp-1 back to 2021 (deduction window would have expired 2024-12-31)
    db_conn.execute("UPDATE documents SET document_date = '2021-03-05' WHERE id = 'doc-exp-1'")
    db_conn.commit()

    today = datetime.date(2025, 6, 1)
    report = vat_timebar_states(db_conn, today=today)
    assert report.documents == []
    assert lost_vat_breakdown(db_conn, today=today) == {}
    with pytest.raises(ValueError, match="No lost VAT"):
        post_vat_write_off(db_conn, 2024, username="agent", basis="expired", today=today)


def test_fixed_asset_recoverable_vat_override_cannot_bypass_exemption(db_conn):
    """A positive recoverable_vat_override is refused on an exempt acquisition date and
    cannot cause the register to diverge from the balance sheet even if pre-existing."""
    from komptine.fixed_assets import update_asset

    set_company(
        db_conn,
        {"name": "Exemple Médical SRL", "enterprise_number": ENTERPRISE, "vat_regime": "exempt"},
        username="agent",
    )
    db_conn.commit()
    _je_exp, asset_id = _seed_expense_scenario(db_conn)

    with pytest.raises(ValidationError, match="recoverable_vat_override cannot be positive"):
        update_asset(db_conn, asset_id, recoverable_vat_override=Decimal("210.00"))

    # Even if a stale positive override sits in the table, read-time honours the exemption.
    db_conn.execute(
        "UPDATE fixed_assets SET recoverable_vat_override = '210.00' WHERE id = ?",
        (asset_id,),
    )
    db_conn.commit()
    assert get_asset(db_conn, asset_id).recoverable_vat == Decimal("0.00")
    assert get_asset(db_conn, asset_id).net_acquisition_cost == Decimal("1210.00")
    assert list_assets(db_conn)[0].net_acquisition_cost == Decimal("1210.00")
    assert _check_fa_note_ties_to_balance_sheet(db_conn, year=2025).passed
    assert _check_fixed_asset_register_coverage(db_conn, year=2025).passed


def test_payroll_redistribution_refuses_411_vat_for_exempt_company(db_conn):
    """Payroll redistribution cannot post recoverable 411 VAT for a non-deductible year."""
    from komptine.year_close import create_wage_redistribution

    set_company(
        db_conn,
        {"name": "Exemple Médical SRL", "enterprise_number": ENTERPRISE, "vat_regime": "exempt"},
        username="agent",
    )
    for code, label, acct_type in (
        ("62", "Rémunérations", "expense"),
        ("6202", "Employés", "expense"),
        ("6132", "Secrétariat social", "expense"),
        ("411", "TVA à récupérer", "asset"),
    ):
        db_conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    db_conn.commit()

    with pytest.raises(ValidationError, match="0% input VAT deductibility"):
        create_wage_redistribution(
            db_conn,
            2025,
            lines=[
                {"account": "6202", "amount": "5000.00"},
                {"account": "6132", "amount": "1000.00"},
            ],
            vat_lines=[{"vat_grid_code": "82", "base_amount": "1000.00", "vat_amount": "210.00"}],
        )

    # Booking the gross management fee without vat_lines succeeds with 411 = 0.00.
    create_wage_redistribution(
        db_conn,
        2025,
        lines=[
            {"account": "6202", "amount": "5000.00"},
            {"account": "6132", "amount": "1210.00"},
        ],
    )
    db_conn.commit()
    tb = {r.account_code: r for r in trial_balance(db_conn, "2025-01-01", "2025-12-31")}
    assert "411" not in tb
    assert tb["6132"].closing_debit == Decimal("1210.00")


def test_reverse_charge_purchase_on_exempt_company_books_cost_and_451_liability(db_conn):
    """An exempt company buying an intra-EU service (grid 88, 100.00 at 0% VAT) owes 21.00
    self-assessed VAT on 451 (art. 51 §2 CTVA) and records 121.00 total cost (art. 3:14 AR/CSA)."""
    from komptine.audit import _check_ledger_trial_balance_consistency
    from komptine.reports import account_ledger

    set_company(
        db_conn,
        {"name": "Exemple Médical SRL", "enterprise_number": ENTERPRISE, "vat_regime": "exempt"},
        username="agent",
    )
    for code, label, acct_type in (
        ("550", "Banque", "asset"),
        ("6120", "Logiciels", "expense"),
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
    ):
        db_conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    db_conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES (?, 'EUR', '550', 'Compte courant')",
        (IBAN,),
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('EU SaaS Ltd', 'supplier')")
    entity_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-RC-1', '2025-04-10', '2025-04-10', '-100.00', "
        "'EU SaaS Ltd', ?, '550', 'test')",
        (IBAN, entity_id),
    )
    tx_rc = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, source_file, "
        "entity_id) "
        "VALUES ('doc-rc-1', 'ch-rc-1', 'purchase_invoice', 'EU SaaS Ltd', 'EU-1', "
        "'2025-04-05', '100.00', '0.00', '100.00', 'EUR', 'eu1.pdf', ?)",
        (entity_id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('doc-rc-1', '0', '100.00', '0.00', '88')"
    )
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'doc-rc-1', '100.00')",
        (tx_rc,),
    )
    je_rc = create_journal_entry(
        db_conn,
        "2025-04-10",
        "FIN",
        "EU SaaS Ltd",
        [
            JournalEntryLine("6120", Decimal("100.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("100.00")),
        ],
        bank_transaction_id=tx_rc,
    )
    db_conn.commit()

    # 1. VAT return: grid 88 = 100.00, 55 = 21.00, 59 = 0.00, 71 = 21.00
    vat_ret = compute_vat_return(db_conn, 2025, 2)
    assert vat_ret.grids["88"] == Decimal("100.00")
    assert vat_ret.grids["55"] == Decimal("21.00")
    assert vat_ret.grids["59"] == Decimal("0.00")
    assert vat_ret.grids["71"] == Decimal("21.00")

    # 2. Expanded entry: Dr 6120 121.00, Cr 550 100.00, Cr 451 21.00
    expanded = expand_entry_vat(db_conn, get_journal_entry(db_conn, je_rc))
    by_acct = {ln.account_code: (ln.debit, ln.credit) for ln in expanded.lines}
    assert by_acct == {
        "6120": (Decimal("121.00"), Decimal("0")),
        "550": (Decimal("0"), Decimal("100.00")),
        "451": (Decimal("0"), Decimal("21.00")),
    }

    # 3. P&L, P&L by entity, and balance sheet all reflect 121.00 cost & 21.00 451 liability
    pnl = {
        r.account_code: r.amount for r in profit_and_loss(db_conn, "2025-01-01", "2025-12-31").rows
    }
    assert pnl["6120"] == Decimal("121.00")
    assert pnl_by_entity(db_conn, "2025-01-01", "2025-12-31").entity_expense == Decimal("121.00")

    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity
    liab = {r.account_code: r.balance for r in bs.liabilities_equity}
    assert liab["451"] == Decimal("21.00")

    # 4. Unified 411 ledger shows Cr 21.00 and reconciles to trial balance
    vat_rows = account_ledger(db_conn, "411", "2025-01-01", "2025-12-31")
    assert len(vat_rows) == 1
    assert vat_rows[0].debit == Decimal("0.00")
    assert vat_rows[0].credit == Decimal("21.00")
    assert _check_ledger_trial_balance_consistency(db_conn, year=2025).passed


def test_changing_vat_eligibility_invalidates_doctor_steps_06_and_09(db_conn):
    """Changing VAT eligibility for an exercise invalidates review (06) and handover (09)
    fingerprints for that exercise, without disturbing an earlier locked exercise."""
    from komptine.doctor import books_fingerprint, mark_done

    set_company(
        db_conn,
        {
            "name": "Exemple Review SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="agent",
    )
    db_conn.commit()
    _seed_expense_scenario(db_conn)

    today = datetime.date(2026, 2, 1)
    mark_done(db_conn, 2025, "06", note="reviewed", username="agent", today=today)
    mark_done(db_conn, 2025, "09", note="handed over", username="agent", today=today)
    db_conn.commit()

    fp06_before = books_fingerprint(db_conn, 2025, "06")
    fp09_before = books_fingerprint(db_conn, 2025, "09")

    set_company(db_conn, {"vat_regime": "franchise"}, username="agent")
    db_conn.commit()

    assert books_fingerprint(db_conn, 2025, "06") != fp06_before
    assert books_fingerprint(db_conn, 2025, "09") != fp09_before
    report = diagnose(db_conn, year=2025, today=today, linked_conn=None)
    step06 = next(s for s in report.steps if s.step == "06")
    step09 = next(s for s in report.steps if s.step == "09")
    assert step06.status != "done"
    assert step09.status != "done"


def _seed_one_purchase(conn, *, doc_id: str, bank_ref: str, doc_date: str, tx_date: str) -> int:
    """Seed one paid 121.00 EUR (100 + 21 VAT) purchase invoice on 6120."""
    for code, label, acct_type in (
        ("550", "Banque", "asset"),
        ("6120", "Fournitures et services", "expense"),
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES (?, 'EUR', '550', 'Compte courant')",
        (IBAN,),
    )
    row = conn.execute("SELECT id FROM entities WHERE name = 'Fournisseur Test SA'").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO entities (name, entity_type) VALUES ('Fournisseur Test SA', 'supplier')"
        )
        entity_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    else:
        entity_id = row["id"]
    conn.execute(
        "INSERT INTO bank_transactions "
        "(bank_account, currency, bank_ref, tx_date, booking_date, amount, counterparty_name, "
        "entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', ?, ?, ?, '-121.00', 'Fournisseur Test SA', ?, '550', 'test')",
        (IBAN, bank_ref, tx_date, tx_date, entity_id),
    )
    tx_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, currency, source_file, "
        "entity_id) "
        "VALUES (?, ?, 'purchase_invoice', 'Fournisseur Test SA', ?, ?, "
        "'100.00', '21.00', '121.00', 'EUR', ?, ?)",
        (doc_id, f"ch-{doc_id}", f"F-{doc_id}", doc_date, f"{doc_id}.pdf", entity_id),
    )
    conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES (?, '0.21', '100.00', '21.00', '82')",
        (doc_id,),
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, ?, '121.00')",
        (tx_id, doc_id),
    )
    create_journal_entry(
        conn,
        tx_date,
        "FIN",
        "Fournisseur Test SA",
        [
            JournalEntryLine("6120", Decimal("121.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("121.00")),
        ],
        bank_transaction_id=tx_id,
    )
    conn.commit()
    return tx_id


@pytest.mark.parametrize("first_write", ["settings", "close"])
def test_upgraded_database_with_bnb_filed_year_preserves_filed_vat_without_history(
    db_conn, first_write
):
    """Critical 1: upgrading an existing database whose company_info already had
    vat_regime='exempt' (with no vat_deductibility_history row) and an already-closed
    BNB-filed year must keep that filed year's €21 VAT unchanged (0 integrity diffs),
    while applying 0% deductibility to open years from the next January 1 onward."""
    from komptine.year_close import close_year, integrity_check, mark_bnb_filed

    # Simulate a pre-upgrade DB: 2024 closed & BNB-filed when 411 was €21, with
    # vat_regime='exempt' written directly without vat_deductibility_history.
    _seed_one_purchase(
        db_conn, doc_id="doc-2024", bank_ref="REF-2024", doc_date="2024-06-15", tx_date="2024-06-15"
    )
    close_year(db_conn, 2024, closed_by="agent")
    mark_bnb_filed(db_conn, 2024, filed_by="agent")
    db_conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_regime', 'exempt')"
    )
    db_conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('enterprise_number', ?)",
        (ENTERPRISE,),
    )
    db_conn.commit()

    # Pre-upgrade filed 2024 stays deductible (€21 on 411, €100 on 6120, integrity clean!)
    assert compute_vat_return(db_conn, 2024, 2).grids["59"] == Decimal("21.00")
    tb_2024 = {r.account_code: r for r in trial_balance(db_conn, "2024-01-01", "2024-12-31")}
    assert tb_2024["411"].period_debit == Decimal("21.00")
    assert integrity_check(db_conn, 2024)["is_clean"]

    # Open 2025 uses exempt 0% deductibility (€121 gross on 6120, €0 on 411)
    _seed_one_purchase(
        db_conn, doc_id="doc-2025", bank_ref="REF-2025", doc_date="2025-03-10", tx_date="2025-03-10"
    )
    assert compute_vat_return(db_conn, 2025, 1).grids["59"] == Decimal("0.00")
    tb_2025 = {r.account_code: r for r in trial_balance(db_conn, "2025-01-01", "2025-12-31")}
    assert tb_2025["6120"].period_debit == Decimal("121.00")
    assert tb_2025.get("411") is None or tb_2025["411"].period_debit == Decimal("0.00")

    # Neither a routine edit nor closing the next year may move the upgrade boundary.
    if first_write == "settings":
        set_company(db_conn, {"address_city": "Bruxelles"}, username="agent")
        db_conn.commit()
        assert integrity_check(db_conn, 2024)["is_clean"]
    close_year(db_conn, 2025, closed_by="agent")
    mark_bnb_filed(db_conn, 2025, filed_by="agent")
    assert compute_vat_return(db_conn, 2024, 2).grids["59"] == Decimal("21.00")
    assert compute_vat_return(db_conn, 2025, 1).grids["59"] == Decimal("0.00")
    assert integrity_check(db_conn, 2024)["is_clean"]
    assert integrity_check(db_conn, 2025)["is_clean"]


def test_first_close_after_upgrade_preserves_an_exempt_year_without_history(db_conn):
    from komptine.year_close import close_year, integrity_check

    _seed_one_purchase(
        db_conn, doc_id="purchase", bank_ref="LEGACY", doc_date="2025-03-10", tx_date="2025-03-10"
    )
    db_conn.execute("INSERT INTO company_info (key, value) VALUES ('vat_regime', 'exempt')")
    db_conn.commit()
    assert compute_vat_return(db_conn, 2025, 1).grids["59"] == Decimal("0.00")
    close_year(db_conn, 2025)
    assert compute_vat_return(db_conn, 2025, 1).grids["59"] == Decimal("0.00")
    assert integrity_check(db_conn, 2025)["is_clean"]


def test_put_company_info_refuses_direct_overwrite_of_vat_deductibility_history(
    tmp_path, monkeypatch
):
    """Critical 2: PUT /company-info/vat_deductibility_history must be refused (400) so
    the generic settings API cannot wipe protected VAT transition history."""
    import sqlite3

    from fastapi.testclient import TestClient

    from komptine.api import create_app
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "api.db"

    def connect():
        c = sqlite3.connect(str(db_file), check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        return c

    conn = connect()
    apply_schema(conn)
    set_company(
        conn,
        {
            "name": "Exemple API SRL",
            "enterprise_number": ENTERPRISE,
            "vat_regime": "exempt",
            "legal_form": "SRL",
        },
        username="admin",
    )
    conn.commit()
    before = conn.execute(
        "SELECT value FROM company_info WHERE key = 'vat_deductibility_history'"
    ).fetchone()["value"]
    conn.close()

    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    monkeypatch.setattr("komptine.api.get_connection", connect)
    with TestClient(create_app()) as client:
        resp = client.put(
            "/company-info/vat_deductibility_history",
            json={"value": '[{"from": null, "deductible": true}]'},
        )
    assert resp.status_code == 400
    assert "vat_deductibility_history" in resp.json()["detail"]

    conn = connect()
    after = conn.execute(
        "SELECT value FROM company_info WHERE key = 'vat_deductibility_history'"
    ).fetchone()["value"]
    conn.close()
    assert after == before


def test_an_exemption_within_a_quarter_keeps_that_quarter_in_the_filing(db_conn):
    """Exempt from 1 September: July and August were taxable, so komptine files Q3, and an
    unpaid sale of August stays in its return."""
    from komptine.vat import compute_vat_return
    from komptine.vat_filing import enable_vat_filing, filing_mode

    set_company(
        db_conn,
        {
            "name": "Exemple Exempt SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="agent",
    )
    enable_vat_filing(db_conn, start="2026-Q1", basis="quarterly filer", username="agent")
    own = db_conn.execute("SELECT value FROM company_info WHERE key = 'own_entity_id'").fetchone()
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "source_file, addressee_entity_id) VALUES ('s-aug', 'h-s-aug', 'sale_invoice', "
        "'Beta SRL', 'F-8', '2026-08-10', '100.00', '21.00', '121.00', 'f.pdf', ?)",
        (int(own["value"]),),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('s-aug', '21', '100.00', '21.00', '03')"
    )
    db_conn.commit()
    assert compute_vat_return(db_conn, 2026, 3, "quarter").grids["54"] == Decimal("21.00")

    changed = set_company(
        db_conn,
        {"vat_regime": "exempt"},
        username="agent",
        effective_from="2026-09-01",
        basis="art. 44 activity only, from 1 September",
    )
    db_conn.commit()
    assert changed["vat_filing_end"] == (None, "2026-Q4")
    assert filing_mode(db_conn).end_label == "2026-Q4"
    assert compute_vat_return(db_conn, 2026, 3, "quarter").grids["54"] == Decimal("21.00")


def test_mid_year_regime_change_after_q1_filing_takes_effect_april_1(db_conn):
    """High 3: filing Q1 2026 locks only through 2026-03-31, allowing an exempt/franchise
    transition from 2026-04-01 (both explicit effective_from='2026-04-01' and auto-anchored)
    while refusing a date inside filed Q1 and ending vat_filing from 2026-Q2."""
    from komptine.vat_filing import enable_vat_filing, filing_mode

    set_company(
        db_conn,
        {
            "name": "Exemple MidYear SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="agent",
    )
    enable_vat_filing(db_conn, start="2026-Q1", basis="quarterly filer", username="agent")
    cur = db_conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2026, 1, '2026-04-20', '{\"59\": \"21.00\"}')"
    )
    db_conn.execute(
        "INSERT INTO vat_filings (submission_id, period_type, year, period, xml_sha256, "
        "restitution, client_listing_nihil, filed_on, recorded_by) "
        "VALUES (?, 'quarter', 2026, 1, 'sha-2026q1', 0, 0, '2026-04-20', 'agent')",
        (cur.lastrowid,),
    )
    db_conn.commit()

    # Date inside filed Q1 is refused
    with pytest.raises(ValidationError, match="2026-03-31"):
        set_company(
            db_conn,
            {"vat_regime": "franchise"},
            username="agent",
            effective_from="2026-03-15",
        )

    # April 1 (day after Q1 end) succeeds and ends vat_filing from 2026-Q2
    changed = set_company(
        db_conn,
        {"vat_regime": "franchise"},
        username="agent",
        effective_from="2026-04-01",
    )
    db_conn.commit()
    assert changed["vat_filing_end"] == (None, "2026-Q2")
    assert filing_mode(db_conn).end_label == "2026-Q2"

    # Q1 purchase keeps 411 = €21; Q2 purchase books gross €121 (411 = €0)
    _seed_one_purchase(
        db_conn, doc_id="doc-q1", bank_ref="REF-Q1", doc_date="2026-02-10", tx_date="2026-02-10"
    )
    _seed_one_purchase(
        db_conn, doc_id="doc-q2", bank_ref="REF-Q2", doc_date="2026-04-15", tx_date="2026-04-15"
    )
    assert compute_vat_return(db_conn, 2026, 1).grids["59"] == Decimal("21.00")
    assert compute_vat_return(db_conn, 2026, 2).grids["59"] == Decimal("0.00")
    tb = {r.account_code: r for r in trial_balance(db_conn, "2026-01-01", "2026-12-31")}
    assert tb["411"].period_debit == Decimal("21.00")
    assert tb["6120"].period_debit == Decimal("221.00")  # 100 net (Q1) + 121 gross (Q2)


def test_regime_change_refused_when_payroll_vat_or_write_off_exists_in_period(db_conn):
    """High 4: switching from deductible to non-deductible over a period containing
    existing payroll 411 VAT or an expired-VAT write-off must be refused so expenses are
    never double-counted or left with orphan 411 postings."""
    from komptine.year_close import create_wage_redistribution

    set_company(
        db_conn,
        {
            "name": "Exemple PayrollWO SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="agent",
    )
    for code, label, acct_type in (
        ("62", "Rémunérations source", "expense"),
        ("6202", "Rémunérations", "expense"),
        ("6132", "Frais secrétariat social", "expense"),
        ("411", "TVA à récupérer", "asset"),
        ("6403", "TVA forclose déductible", "expense"),
        ("6404", "TVA forclose DNA", "expense"),
    ):
        db_conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    db_conn.commit()

    # Seed a payroll redistribution posting 21.00 to 411 in 2025
    create_wage_redistribution(
        db_conn,
        2025,
        lines=[
            {"account": "6202", "amount": "5000.00"},
            {"account": "6132", "amount": "100.00"},
        ],
        vat_lines=[
            {"vat_grid_code": "82", "base_amount": "100.00", "vat_amount": "21.00"},
        ],
    )
    db_conn.commit()

    # Switching to exempt from all time or 2025-01-01 is refused due to payroll 411 VAT
    with pytest.raises(ValidationError, match="payroll redistribution"):
        set_company(db_conn, {"vat_regime": "exempt"}, username="agent")
    with pytest.raises(ValidationError, match="payroll redistribution"):
        set_company(
            db_conn,
            {"vat_regime": "exempt"},
            username="agent",
            effective_from="2025-01-01",
        )

    # Switching from 2026-01-01 (after the 2025 payroll redistribution) succeeds!
    set_company(
        db_conn,
        {"vat_regime": "exempt"},
        username="agent",
        effective_from="2026-01-01",
    )
    db_conn.commit()

    # Now test VAT write-off conflict: reset and seed a write-off on 2022 doc
    db_conn.execute("DELETE FROM company_info WHERE key = 'vat_deductibility_history'")
    db_conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_regime', 'quarterly')"
    )
    db_conn.execute("DELETE FROM wage_redistribution_vat")
    db_conn.execute("DELETE FROM wage_redistributions")
    _seed_one_purchase(
        db_conn,
        doc_id="doc-wo-22",
        bank_ref="REF-WO-22",
        doc_date="2022-06-10",
        tx_date="2022-06-10",
    )
    wo_entry = create_journal_entry(
        db_conn,
        "2025-12-31",
        "OD",
        "Write-off 2022",
        [
            JournalEntryLine("6403", Decimal("21.00"), Decimal("0")),
            JournalEntryLine("411", Decimal("0"), Decimal("21.00")),
        ],
    )
    db_conn.execute(
        "INSERT INTO vat_write_offs (expiry_year, amount, deductible_amount, dna_amount, "
        "document_count, breakdown_json, entry_id, basis, created_by) "
        "VALUES (2025, '21.00', '21.00', '0.00', 1, ?, ?, 'lapsed', 'agent')",
        ('[{"document_id": "doc-wo-22", "vat": "21.00"}]', wo_entry),
    )
    db_conn.commit()

    with pytest.raises(ValidationError, match="write-off"):
        set_company(db_conn, {"vat_regime": "exempt"}, username="agent")
    # Later effective_from (after 2022-06-10) succeeds without disturbing the 2022 write-off
    set_company(
        db_conn,
        {"vat_regime": "exempt"},
        username="agent",
        effective_from="2026-01-01",
    )
    db_conn.commit()


def test_fixed_asset_crossing_regime_change_matches_books_and_register(db_conn):
    """High 5: a fixed asset invoiced in Dec 2025 (deductible) and paid/acquired in Jan 2026
    (after switching to exempt effective 2026-01-01) must report €1,000 net cost in BOTH the
    asset register and the accounting books."""
    set_company(
        db_conn,
        {
            "name": "Exemple CrossingAsset SRL",
            "vat_number": f"BE{ENTERPRISE}",
            "vat_regime": "quarterly",
            "legal_form": "SRL",
        },
        username="agent",
    )
    db_conn.commit()
    set_company(
        db_conn,
        {"vat_regime": "exempt"},
        username="agent",
        effective_from="2026-01-01",
    )
    db_conn.commit()

    for code, label, acct_type in (
        ("550", "Banque", "asset"),
        ("411", "TVA à récupérer", "asset"),
        ("240", "Matériel de bureau", "asset"),
        ("2409", "Amortissements actés", "asset"),
        ("6302", "Dotations aux amortissements", "expense"),
    ):
        db_conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    db_conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES (?, 'EUR', '550', 'Compte courant')",
        (IBAN,),
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('Hardware SA', 'supplier')")
    sup_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id) "
        "VALUES ('fa-cross', 'ch-fac', 'purchase_invoice', 'Hardware SA', 'F-2025-99', "
        "'2025-12-20', '1000.00', '210.00', '1210.00', 'EUR', 'fa.pdf', ?)",
        (sup_id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('fa-cross', '0.21', '1000.00', '210.00', '83')"
    )
    db_conn.execute(
        "INSERT INTO bank_transactions (bank_account, currency, bank_ref, tx_date, "
        "booking_date, amount, counterparty_name, entity_id, account_code, import_batch) "
        "VALUES (?, 'EUR', 'REF-FAC', '2026-01-10', '2026-01-10', '-1210.00', "
        "'Hardware SA', ?, '550', 'b1')",
        (IBAN, sup_id),
    )
    tx_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (?, 'fa-cross', '1210.00')",
        (tx_id,),
    )
    create_journal_entry(
        db_conn,
        "2026-01-10",
        "FIN",
        "Hardware SA",
        [
            JournalEntryLine("240", Decimal("1210.00"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("1210.00")),
        ],
        bank_transaction_id=tx_id,
    )
    asset_id = add_asset(
        db_conn,
        label="Workstation",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2026-01-10",
        acquisition_cost=Decimal("1210.00"),
        useful_life_years=3,
        bank_transaction_id=tx_id,
    )
    db_conn.commit()

    # Both the asset register (get_asset and list_assets) and the balance sheet agree on €1,000
    loaded = get_asset(db_conn, asset_id)
    assert loaded.recoverable_vat == Decimal("210.00")
    assert loaded.net_acquisition_cost == Decimal("1000.00")
    listed = [a for a in list_assets(db_conn) if a.id == asset_id][0]
    assert listed.net_acquisition_cost == Decimal("1000.00")

    bs = balance_sheet(db_conn, "2026-12-31")
    fa_row = [r for r in bs.assets if r.account_code == "240"][0]
    assert fa_row.subrows[0].balance == Decimal("1000.00")
    tb = {r.account_code: r for r in trial_balance(db_conn, None, "2026-12-31")}
    assert tb["240"].closing_debit == Decimal("1000.00")
    assert _check_fixed_asset_register_coverage(db_conn, year=2026).passed
    assert _check_fa_note_ties_to_balance_sheet(db_conn, year=2026).passed


def _reverse_charge_payments(db_conn, dates, *, implied_after_first=False):
    from komptine.implied_vat import set_implied_vat

    set_company(
        db_conn,
        {
            "name": "Exemple RCRound SRL",
            "enterprise_number": ENTERPRISE,
            "vat_regime": "exempt",
            "legal_form": "SRL",
        },
        username="agent",
    )
    for code, label, acct_type in (
        ("550", "Banque", "asset"),
        ("6120", "Logiciels", "expense"),
        ("411", "TVA à récupérer", "asset"),
        ("451", "TVA à payer", "liability"),
    ):
        db_conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, acct_type),
        )
    db_conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code, label) "
        "VALUES (?, 'EUR', '550', 'Compte courant')",
        (IBAN,),
    )
    db_conn.execute("INSERT INTO entities (name, entity_type) VALUES ('EU SaaS BV', 'supplier')")
    sup_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    db_conn.execute(
        "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
        "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
        "currency, source_file, entity_id) "
        "VALUES ('rc-inst', 'ch-rci', 'purchase_invoice', 'EU SaaS BV', 'INV-RC-2', "
        "'2025-05-10', '100.06', '0.00', '100.06', 'EUR', 'rc2.pdf', ?)",
        (sup_id,),
    )
    db_conn.execute(
        "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, vat_amount, "
        "vat_grid_code) VALUES ('rc-inst', '0', '100.06', '0.00', '88')"
    )
    payments = []
    for idx, day in enumerate(dates, start=1):
        db_conn.execute(
            "INSERT INTO bank_transactions (bank_account, currency, bank_ref, tx_date, "
            "booking_date, amount, counterparty_name, entity_id, account_code, import_batch) "
            "VALUES (?, 'EUR', ?, ?, ?, '-50.03', 'EU SaaS BV', ?, '550', 'b1')",
            (IBAN, f"REF-RC-{idx}", day, day, sup_id),
        )
        tx_id = db_conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        if payments and implied_after_first:
            set_implied_vat(db_conn, tx_id, payments[0])
        else:
            db_conn.execute(
                "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
                "VALUES (?, 'rc-inst', '50.03')",
                (tx_id,),
            )
        payments.append(tx_id)
        create_journal_entry(
            db_conn,
            day,
            "FIN",
            f"EU SaaS BV instalment {idx}",
            [
                JournalEntryLine("6120", Decimal("50.03"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("50.03")),
            ],
            bank_transaction_id=tx_id,
        )
    db_conn.commit()


@pytest.mark.parametrize("second_payment", ["2025-05-20", "2025-10-12"])
def test_reverse_charge_two_instalments_reconcile_rounding_to_vat_return(db_conn, second_payment):
    """Every view of two €50.03 instalments must book the same €21.01 on 451."""
    from komptine.journal import expand_entries_vat, vat_expansion_atoms

    _reverse_charge_payments(db_conn, ("2025-05-12", second_payment))
    if second_payment >= "2025-10-01":
        # Direct payments still follow the May invoice after the company changes regime.
        set_company(
            db_conn,
            {"vat_number": "BE" + ENTERPRISE, "vat_regime": "quarterly"},
            effective_from="2025-10-01",
            username="agent",
        )
    ret = compute_vat_return(db_conn, 2025, 2)
    assert ret.grids["88"] == Decimal("100.06")
    assert ret.grids["55"] == Decimal("21.01")
    assert ret.grids["71"] == Decimal("21.01")
    assert compute_vat_return(db_conn, 2025, 4).grids["55"] == Decimal("0.00")

    entries = [
        get_journal_entry(db_conn, row[0])
        for row in db_conn.execute("SELECT id FROM journal_entries ORDER BY id")
    ]
    assert [expand_entry_vat(db_conn, e) for e in entries] == expand_entries_vat(db_conn, entries)
    atoms = vat_expansion_atoms(db_conn)
    for entry in entries:
        assert vat_expansion_atoms(db_conn, entry_id=entry.id) == [
            a for a in atoms if a.entry_id == entry.id
        ]

    tb = {r.account_code: r for r in trial_balance(db_conn, "2025-01-01", "2025-12-31")}
    assert tb["411"].period_credit == Decimal("21.01")
    assert tb["6120"].period_debit == Decimal("121.07")  # 100.06 + 21.01
    pnl = profit_and_loss(db_conn, "2025-01-01", "2025-12-31")
    assert {r.account_code: r.amount for r in pnl.rows}["6120"] == Decimal("121.07")
    assert pnl_by_entity(db_conn, "2025-01-01", "2025-12-31").entity_expense == Decimal("121.07")
    bs = balance_sheet(db_conn, "2025-12-31")
    assert bs.total_assets == bs.total_liabilities_equity


def test_reverse_charge_implied_payment_rounds_in_its_own_period(db_conn):
    """An implied payment borrows the invoice details but has its own VAT date and policy."""
    from komptine.journal import vat_expansion_atoms

    _reverse_charge_payments(
        db_conn, ("2025-05-12", "2025-07-12", "2025-10-12"), implied_after_first=True
    )
    set_company(
        db_conn,
        {"vat_number": "BE" + ENTERPRISE, "vat_regime": "quarterly"},
        effective_from="2025-10-01",
        username="agent",
    )
    atoms = vat_expansion_atoms(db_conn)
    assert {a.recognition_date: a.deductible_vat for a in atoms} == {
        "2025-05-10": Decimal("-10.51"),
        "2025-07-12": Decimal("-10.51"),
    }
    for atom in atoms:
        day = atom.recognition_date
        assert vat_expansion_atoms(db_conn, day, day) == [atom]
    assert compute_vat_return(db_conn, 2025, 4).grids["71"] == Decimal("0.00")

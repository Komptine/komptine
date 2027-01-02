"""Relevé 275 U — the codes, the invariants, and what it refuses to file."""

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.biztax import ZERO, save_small_company
from komptine.exceptions import ValidationError
from komptine.fixed_assets import add_asset, set_deduction_category, set_deduction_verdict
from komptine.form275u import check_emittable, compute_275u, investment_codes, write_form275u_pdf
from komptine.journal import JournalEntryLine, create_journal_entry


@pytest.fixture
def u_db(db_conn):
    """Accounts plus a 2025 exercise, so compute_tax_return has one to read."""
    add_account(db_conn, "240", "Mobilier", "asset")
    add_account(db_conn, "2409", "Amortissements sur mobilier", "asset")
    add_account(db_conn, "6302", "Dotations aux amortissements", "expense")
    add_account(db_conn, "100", "Capital", "equity")
    add_account(db_conn, "140", "Bénéfice reporté", "equity")
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "700", "Ventes", "income")
    create_journal_entry(
        db_conn,
        "2025-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), Decimal("0")),
            JournalEntryLine("100", Decimal("0"), Decimal("15000")),
            JournalEntryLine("140", Decimal("0"), Decimal("35000")),
        ],
    )
    create_journal_entry(
        db_conn,
        "2025-03-15",
        "VEN",
        "Revenue",
        [
            JournalEntryLine("550", Decimal("80000"), Decimal("0")),
            JournalEntryLine("700", Decimal("0"), Decimal("80000")),
        ],
    )
    return db_conn


def _asset(conn, label, *, cost="10000", date="2025-06-01", category="standard"):
    return add_asset(
        conn,
        label=label,
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date=date,
        acquisition_cost=Decimal(cost),
        useful_life_years=5,
        deduction_category=category,
    )


class _Lot:
    def __init__(self, origin_year, column, regime, amount, *, expires_after=None, reformed=False):
        self.origin_year = origin_year
        self.column = column
        self.regime = regime
        self.amount = Decimal(amount)
        self.expires_after = expires_after
        self.reformed = reformed


class _VIAsset:
    def __init__(self, deduction, acquisition_date):
        self.deduction_amount = Decimal(deduction)
        self.acquisition_date = acquisition_date


class _Stock:
    def __init__(self, lots_in=(), lots_out=()):
        self.lots_in = lots_in
        self.lots_out = lots_out


class _CadreVI:
    """Minimal stand-in: investment_codes reads a CadreVI, never a database."""

    def __init__(self, own, used, stock, *, acquired="2024-06-01"):
        self.current_year_deduction = Decimal(own)
        self.deduction_used = Decimal(used)
        self.stock = stock
        self.assets = [_VIAsset(own, acquired)] if Decimal(own) else []


def test_previous_period_stock_lands_in_8324_not_8322():
    """8324 is a *previous period* bucket; older stock falls to 8322."""
    stock = _Stock(
        lots_in=(
            _Lot(2024, "ordinaire", "ordinary", "1000"),  # previous period
            _Lot(2022, "ordinaire", "ordinary", "500"),  # older
        )
    )
    codes = investment_codes(_CadreVI("0", "0", stock), 2025, 2026)

    assert codes["8324"] == Decimal("1000.00")
    assert codes["8322"] == Decimal("500.00")
    assert codes["8330"] == Decimal("1500.00")


def test_digital_20_has_its_own_bucket_until_ei_2025():
    stock = _Stock(lots_in=(_Lot(2023, "digital", "digital20", "800"),))
    codes = investment_codes(_CadreVI("0", "0", stock), 2024, 2025)

    assert codes["8325"] == Decimal("800.00")
    assert codes["8324"] == ZERO


def test_ei_2026_no_longer_prints_8325_so_digital_20_is_autres():
    """The EI 2026 relevé carries 8321 / 8324 / 8322 only on the pre-2025 side."""
    stock = _Stock(lots_in=(_Lot(2024, "digital", "digital20", "800"),))
    codes = investment_codes(_CadreVI("0", "0", stock), 2025, 2026)

    assert "8325" not in codes and "8364" not in codes
    assert codes["8322"] == Decimal("800.00")


def test_carry_out_uses_the_present_period_axis():
    stock = _Stock(lots_out=(_Lot(2024, "ordinaire", "ordinary", "900"),))
    codes = investment_codes(_CadreVI("900", "0", stock), 2024, 2025)

    assert codes["8363"] == Decimal("900.00")
    assert codes["8370"] == Decimal("900.00")


def test_acquisitions_from_2025_are_declared_on_their_own_codes():
    """EI 2026: a 2025 acquisition is 8315 / 8382, never 8310 / 8363."""
    stock = _Stock(lots_out=(_Lot(2025, "ordinaire", "ordinary", "900", reformed=True),))
    codes = investment_codes(_CadreVI("900", "0", stock, acquired="2025-06-01"), 2025, 2026)

    assert codes["8310"] == ZERO
    assert codes["8315"] == Decimal("900.00")
    assert codes["8363"] == ZERO
    assert codes["8382"] == Decimal("900.00")
    assert codes["8340"] == codes["8370"] == Decimal("900.00")


def test_reformed_stock_carried_in_lands_in_8352():
    stock = _Stock(lots_in=(_Lot(2025, "ordinaire", "ordinary", "400", reformed=True),))
    codes = investment_codes(_CadreVI("0", "0", stock), 2026, 2027)

    assert codes["8352"] == codes["8350"] == Decimal("400.00")
    assert codes["8324"] == codes["8330"] == ZERO
    assert codes["8340"] == Decimal("400.00")


def test_a_lot_out_of_periods_is_not_declared_as_reportable():
    """EI 2026 explanations: the unused part of 8324 « ne peut plus être reportée »."""
    stock = _Stock(
        lots_in=(_Lot(2024, "ordinaire", "ordinary", "1000", expires_after=2025),),
        lots_out=(_Lot(2024, "ordinaire", "ordinary", "1000", expires_after=2025),),
    )
    codes = investment_codes(_CadreVI("0", "0", stock), 2025, 2026)

    assert codes["8324"] == codes["8340"] == Decimal("1000.00")
    assert codes["8370"] == ZERO


def test_an_old_layout_refuses_a_reformed_acquisition():
    stock = _Stock()
    with pytest.raises(ValidationError, match="predates their codes"):
        investment_codes(_CadreVI("100", "0", stock, acquired="2025-03-01"), 2025, 2025)


def test_enhanced_column_is_not_a_previous_period_bucket():
    """An energy lot of the previous period is 'autres investissements'."""
    stock = _Stock(lots_in=(_Lot(2024, "energy", "enhanced", "300"),))
    codes = investment_codes(_CadreVI("0", "0", stock), 2025, 2026)

    assert codes["8322"] == Decimal("300.00")
    assert codes["8324"] == ZERO


def test_codes_reconcile_with_the_return(u_db):
    """8340 − 1437.1 = 8370, and 1437.1 is what Cadre VIII deducts."""
    _asset(u_db, "Mobilier", cost="10000")
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)

    # A 2025 acquisition: the reformed section of the EI 2026 relevé.
    assert result.codes["8310"] == ZERO
    assert result.codes["8315"] == Decimal("1000.00")
    assert result.codes["8340"] - result.codes["1437.1"] == result.codes["8370"]
    assert result.assessment_year == 2026
    assert [c.reformed for c in result.columns] == [True]


def test_declared_investment_value_reproduces_the_deduction(u_db):
    """value × rate must give the deduction, so a ceded share is not declared."""
    asset_id = _asset(u_db, "Aménagement A", cost="30000")
    set_deduction_verdict(
        u_db,
        asset_id,
        verdict="partiel",
        kept_fraction=Decimal("0.8333333333"),
        basis="cinq sixièmes à usage professionnel",
        username="tester",
    )
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)

    column = result.columns[0]
    assert column.investment_value == Decimal("25000.00")
    assert column.deduction == Decimal("2500.00")


def test_column_grants_the_forms_rounding_not_the_sum_of_assets(u_db):
    """The site computes « En une fois » as the column value × rate, rounded once.

    Three assets of 1.000,04 each give 100,00 apiece rounded one by one, but
    the column declares 3.000,12 and the site shows 300,01 — summing the assets
    lands a cent below the site's figure. The form's figure is what the return
    grants, so it is what 8315/8382 carry and what the lots are created with.
    """
    for label in ("Châssis A", "Châssis B", "Châssis C"):
        _asset(u_db, label, cost="1000.04")
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)

    column = result.columns[0]
    assert column.investment_value == Decimal("3000.12")
    assert column.deduction == Decimal("300.01")
    assert result.codes["8315"] == Decimal("300.01")
    assert sorted(a.deduction_amount for a in result.assets) == [
        Decimal("100.00"),
        Decimal("100.00"),
        Decimal("100.01"),
    ]
    stock = result.stock
    assert sum(lot.amount for lot in (*stock.consumed, *stock.lots_out)) == Decimal("300.01")


def test_refuses_to_emit_over_an_unresolved_verdict(u_db, tmp_path):
    asset_id = _asset(u_db, "Mobilier")
    set_deduction_verdict(
        u_db,
        asset_id,
        verdict="a_verifier",
        kept_fraction=Decimal("1"),
        basis="affectation à vérifier",
        username="tester",
    )
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)
    assert not result.emittable
    assert "à vérifier" in result.blockers[0]

    with pytest.raises(ValidationError, match="ne peut pas être déposé"):
        write_form275u_pdf(result, tmp_path / "x.pdf", company={"name": "Test"}, base_url=None)

    # …but a draft may be emitted, carrying the reserve on its face.
    write_form275u_pdf(
        result, tmp_path / "draft.pdf", company={"name": "Test"}, base_url=None, force=True
    )
    assert (tmp_path / "draft.pdf").exists()


def test_refuses_while_the_petite_societe_condition_is_unrecorded(u_db):
    _asset(u_db, "Mobilier")

    blockers = check_emittable(u_db, 2025)

    assert any("petite société" in b for b in blockers)


def test_refuses_to_emit_until_the_acquisition_category_is_recorded(u_db, tmp_path):
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")
    asset_id = _asset(u_db, "Mobilier", category=None)
    out = tmp_path / "275u.pdf"

    result = compute_275u(u_db, 2025)

    assert result.codes["8315"] == Decimal("1000.00")
    assert any(f"sans catégorie de déduction (#{asset_id})" in b for b in result.blockers)
    with pytest.raises(ValidationError, match="sans catégorie de déduction"):
        write_form275u_pdf(result, out, company={"name": "Test"}, base_url=None)
    assert not out.exists()

    set_deduction_category(u_db, asset_id, "standard", username="tester", reason="Mobilier neuf")
    classified = compute_275u(u_db, 2025)

    assert classified.codes == result.codes
    assert classified.emittable
    write_form275u_pdf(classified, out, company={"name": "Test"}, base_url=None)
    assert out.exists()


def test_computation_is_never_blocked_only_the_document(u_db):
    """Blockers must not change a single figure."""
    asset_id = _asset(u_db, "Mobilier", cost="10000")
    before = compute_275u(u_db, 2025).codes
    set_deduction_verdict(
        u_db,
        asset_id,
        verdict="a_verifier",
        kept_fraction=Decimal("1"),
        basis="à trancher",
        username="tester",
    )
    after = compute_275u(u_db, 2025)

    assert after.codes == before
    assert after.blockers


def test_refuses_an_empty_return(u_db, tmp_path):
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")
    result = compute_275u(u_db, 2025)

    with pytest.raises(ValidationError, match="rien à déclarer"):
        write_form275u_pdf(result, tmp_path / "x.pdf", company={"name": "Test"}, base_url=None)


def test_pdf_is_written_when_everything_is_settled(u_db, tmp_path):
    _asset(u_db, "Mobilier", cost="10000")
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)
    assert result.emittable
    out = tmp_path / "275u.pdf"
    write_form275u_pdf(
        result, out, company={"name": "Test SA", "enterprise_number": "0123"}, base_url=None
    )

    assert out.exists() and out.stat().st_size > 1000


# ---------------------------------------------------------------------------
# The consultable surfaces: the page and the spreadsheet are
# readable exactly when the PDF refuses, and all three print the same lines.
# ---------------------------------------------------------------------------


def test_recap_rows_cover_every_code_the_form_computes():
    """A code computed but never printed is a line the reader cannot check."""
    from komptine.form275u import recap_lines

    stock = _Stock(lots_in=(_Lot(2024, "ordinaire", "ordinary", "1000"),))
    for year, ay in ((2024, 2025), (2025, 2026)):
        codes = investment_codes(_CadreVI("0", "0", stock), year, ay)
        assert {line.code for line in recap_lines(ay)} == set(codes)


def test_the_site_computes_the_formula_codes_and_nothing_else():
    """On the EI 2026 form, the formula codes show 0,00 even when
    nothing feeds them, the typed ones stay blank. 8370 is computed FROM its
    « dont » lines, so 8382 must be typed or the carryforward is declared nil."""
    from komptine.form275u import recap_lines

    computed = {line.code for line in recap_lines(2026) if line.site_computed}
    assert computed == {"8310", "8330", "8315", "8350", "8340", "8370"}
    typed = {line.code for line in recap_lines(2026) if not line.site_computed}
    assert {"1437.1", "8382", "8363", "8324"} <= typed


def test_every_column_komptine_emits_has_a_cell_on_the_ei_2026_grid():
    """The grid cells carry no code: without a placement the filer is left
    with a figure and no box to put it in."""
    from komptine.form275u import Column275U, grid_placement

    for reformed in (False, True):
        for col in ("ordinaire", "digital", "energy", "patent"):
            column = Column275U(col, col, Decimal("10"), ZERO, ZERO, reformed=reformed)
            assert grid_placement(column, 2026) is not None, (reformed, col)
            # An older relevé was never checked: no cell is claimed for it.
            assert grid_placement(column, 2025) is None

    base = grid_placement(
        Column275U("ordinaire", "", Decimal("10"), ZERO, ZERO, reformed=True), 2026
    )
    assert base.block.endswith("Déduction de base – petites sociétés")
    assert (base.value_row, base.deduction_row) == ("(a)", "(b)")


def _fill_sheet_275u(conn):
    from komptine.biztax_fillsheet import compute_fill_sheet

    sheet = compute_fill_sheet(conn, 2025)
    return sheet, [s for s in sheet.sections if s.tab == "275U"]


def test_fill_sheet_places_the_grid_value_on_its_row_letter(u_db):
    """Only (a) is typed; (b) = a × rate is the site's own figure."""
    _asset(u_db, "Mobilier", cost="10000")
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    sheet, sections = _fill_sheet_275u(u_db)

    [grid, recap] = sections
    assert "à partir du 01.01.2025" in grid.title
    assert grid.title.endswith("Déduction de base – petites sociétés")
    value, deduction = grid.lines
    assert (value.code, value.amount, value.computed) == ("(a)", Decimal("10000.00"), False)
    assert "Pourcent. : 10 %" in value.label
    assert (deduction.code, deduction.amount, deduction.computed) == (
        "(b)",
        Decimal("1000.00"),
        True,
    )
    assert recap.title.startswith("Détermination")


def test_a_company_that_is_not_small_is_never_sent_to_a_small_companies_block(u_db):
    """Its thematic deduction is at its own rate (30 % for 2025): the fill sheet names the
    figure and asks for its box by hand, never the « petites sociétés » block."""
    from komptine.form275u import grid_placement

    add_asset(
        u_db,
        label="Heat pump",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2025-06-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=5,
        deduction_category="energy",
        deduction_attestation="regional attestation of 2025-09-01",
    )
    save_small_company(u_db, 2025, applies=False, basis="two criteria exceeded two years running")

    result = compute_275u(u_db, 2025)
    (column,) = result.columns
    assert (column.column, column.rate) == ("energy", Decimal("30"))
    assert result.small_company is False
    assert grid_placement(column, result.assessment_year, small_company=False) is None

    sheet, sections = _fill_sheet_275u(u_db)
    titles = " ".join(s.title for s in sections)
    assert "petites sociétés" not in titles
    assert any("case de la grille non identifiée" in b for b in sheet.blockers)


def test_a_small_company_keeps_its_thematic_block(u_db):
    from komptine.form275u import grid_placement

    add_asset(
        u_db,
        label="Heat pump",
        asset_account="240",
        depreciation_account="6302",
        accumulated_account="2409",
        acquisition_date="2025-06-01",
        acquisition_cost=Decimal("10000"),
        useful_life_years=5,
        deduction_category="energy",
        deduction_attestation="regional attestation of 2025-09-01",
    )
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)
    (column,) = result.columns
    placement = grid_placement(column, result.assessment_year, small_company=True)
    assert placement.block.endswith("Déduction majorée thématique – petites sociétés")


def test_a_loss_year_tells_the_filer_to_type_8382(u_db):
    """8382 left blank makes the site compute 8370 = 0,00, declaring none of
    the deduction carried forward."""
    from komptine.biztax_fillsheet import fill_sheet_text

    add_account(u_db, "6100", "Services", "expense")
    create_journal_entry(
        u_db,
        "2025-06-30",
        "ACH",
        "Services",
        [
            JournalEntryLine("6100", Decimal("120000"), Decimal("0")),
            JournalEntryLine("550", Decimal("0"), Decimal("120000")),
        ],
    )
    _asset(u_db, "Mobilier", cost="10000")
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    sheet, [_grid, recap] = _fill_sheet_275u(u_db)

    lines = {line.code: line for line in recap.lines}
    assert (lines["8382"].amount, lines["8382"].computed) == (Decimal("1000.00"), False)
    assert (lines["8370"].amount, lines["8370"].computed) == (Decimal("1000.00"), True)
    assert (lines["1437.1"].amount, lines["1437.1"].computed) == (ZERO, False)
    # Nil typed codes are named once, not listed as a column of zeros.
    assert "8381" not in lines and "8381" in recap.note
    assert "8382" not in recap.note.split("Laisser vides")[1]

    text = fill_sheet_text(sheet)
    assert "SAISIR   8382" in text and "calculé  8370" in text
    assert "SAISIR   (a)" in text and "calculé  (b)" in text


def test_annex_keeps_the_excluded_assets_in_date_order(u_db):
    """An asset that claims nothing is listed with a nil amount, never dropped."""
    from komptine.form275u import annex_assets

    kept = _asset(u_db, "Mobilier", cost="10000", date="2025-06-01")
    ceded = _asset(u_db, "Aménagement A", cost="30000", date="2025-02-01")
    set_deduction_verdict(
        u_db,
        ceded,
        verdict="exclu",
        kept_fraction=ZERO,
        basis="usage cédé à un tiers",
        username="tester",
    )
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    rows = annex_assets(compute_275u(u_db, 2025))

    assert [a.asset_id for a in rows] == [ceded, kept]
    assert rows[0].deduction_amount == ZERO


def test_exclusion_reasons_ride_on_the_result(u_db):
    """The page and the spreadsheet attribute an exclusion without the Cadre VI."""
    ceded = _asset(u_db, "Aménagement A", cost="30000")
    set_deduction_verdict(
        u_db, ceded, verdict="exclu", kept_fraction=ZERO, basis="usage cédé", username="tester"
    )
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)

    assert "art. 75, 3°" in result.exclusion_reasons[ceded]


def test_xlsx_never_refuses_and_stamps_what_blocks_the_deposit(u_db, tmp_path):
    """The whole point of the spreadsheet: a blocked exercise is when the
    figures most need reading, so it prints them AND the reserve."""
    import openpyxl

    from komptine.excel import write_form275u_xlsx

    asset_id = _asset(u_db, "Mobilier", cost="10000")
    set_deduction_verdict(
        u_db,
        asset_id,
        verdict="a_verifier",
        kept_fraction=Decimal("1"),
        basis="affectation à vérifier",
        username="tester",
    )
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)
    assert not result.emittable
    out = tmp_path / "275u.xlsx"
    write_form275u_xlsx(
        result, out, company={"name": "Test SA", "enterprise_number": "0123"}, base_url=None
    )

    wb = openpyxl.load_workbook(out)
    assert wb.sheetnames == ["Relevé", "Annexe", "Report"]
    banner = wb["Relevé"].cell(row=1, column=1).value
    assert banner.startswith("PROJET — NE PAS DÉPOSER")
    assert "à vérifier" in banner
    # …and the figures are there all the same.
    sheet = "\n".join(
        str(c.value) for row in wb["Relevé"].iter_rows() for c in row if c.value is not None
    )
    assert "8310" in sheet and "1000" in sheet


def test_xlsx_of_a_settled_exercise_carries_no_banner(u_db, tmp_path):
    import openpyxl

    from komptine.excel import write_form275u_xlsx

    _asset(u_db, "Mobilier", cost="10000")
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    result = compute_275u(u_db, 2025)
    assert result.emittable
    out = tmp_path / "275u.xlsx"
    write_form275u_xlsx(result, out, company={"name": "Test SA"}, base_url=None)

    wb = openpyxl.load_workbook(out)
    assert wb["Relevé"].cell(row=1, column=1).value == (
        "Relevé 275 U — Déduction pour investissement"
    )


def test_xlsx_of_an_empty_return_still_writes(u_db, tmp_path):
    """Unlike the PDF, which refuses: nothing to declare is itself a fact to read."""
    import openpyxl

    from komptine.excel import write_form275u_xlsx

    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")
    out = tmp_path / "275u.xlsx"
    write_form275u_xlsx(compute_275u(u_db, 2025), out, company={"name": "Test SA"}, base_url=None)

    wb = openpyxl.load_workbook(out)
    text = "\n".join(
        str(c.value) for row in wb["Relevé"].iter_rows() for c in row if c.value is not None
    )
    assert "Aucun investissement ouvrant la déduction." in text


def _doc(conn, doc_id, *, is_void=0):
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file, is_void) "
        "VALUES (?, ?, 'purchase_invoice', 'Exemple', ?, '2025-06-01', "
        "'10000.00', '0.00', '10000.00', ?, ?)",
        (doc_id, f"hash-{doc_id}", f"F-{doc_id}", f"{doc_id}.pdf", is_void),
    )


def _paid_by(conn, asset_id, *doc_ids):
    """Point the asset at a bank payment allocated to ``doc_ids``."""
    tx_id = conn.execute(
        "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
        "bank_ref, import_batch) VALUES ('BE00', '2025-06-01', '2025-06-01', '-10000', ?, 't')",
        (f"ref-{asset_id}",),
    ).lastrowid
    for doc_id in doc_ids:
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (?, ?, '5000')",
            (tx_id, doc_id),
        )
    conn.execute("UPDATE fixed_assets SET bank_transaction_id = ? WHERE id = ?", (tx_id, asset_id))


def test_asset_documents_link_each_annex_line_to_its_piece(u_db):
    """The register's own document wins, the payment's lone pièce is the
    fallback, and nothing is guessed when the payment funds several — or when
    the only candidate is void."""
    for doc_id in ("own", "paid", "a", "b", "void"):
        _doc(u_db, doc_id, is_void=int(doc_id == "void"))
    own = _asset(u_db, "Cuisine", cost="10000")
    u_db.execute("UPDATE fixed_assets SET document_id = 'own' WHERE id = ?", (own,))
    paid = _asset(u_db, "Aménagement A", cost="10000")
    _paid_by(u_db, paid, "paid")
    split = _asset(u_db, "Fenêtres", cost="10000")
    _paid_by(u_db, split, "a", "b")
    voided = _asset(u_db, "Store", cost="10000")
    u_db.execute("UPDATE fixed_assets SET document_id = 'void' WHERE id = ?", (voided,))
    bare = _asset(u_db, "Tondeuse", cost="10000")
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")

    docs = compute_275u(u_db, 2025).asset_documents

    assert docs == {own: "own", paid: "paid"}
    assert split not in docs and voided not in docs and bare not in docs


def test_pdf_and_xlsx_link_the_annex_to_the_piece(u_db, tmp_path):
    import openpyxl

    from komptine.excel import write_form275u_xlsx

    _doc(u_db, "abc123")
    asset_id = _asset(u_db, "Cuisine", cost="10000")
    u_db.execute("UPDATE fixed_assets SET document_id = 'abc123' WHERE id = ?", (asset_id,))
    save_small_company(u_db, 2025, applies=True, basis="aucun critère dépassé")
    result = compute_275u(u_db, 2025)
    url = "https://compta.example.org/dashboard/document/abc123"

    pdf = tmp_path / "275u.pdf"
    write_form275u_pdf(
        result, pdf, company={"name": "Test"}, base_url="https://compta.example.org/"
    )
    assert url.encode() in pdf.read_bytes()

    xlsx = tmp_path / "275u.xlsx"
    write_form275u_xlsx(
        result, xlsx, company={"name": "Test"}, base_url="https://compta.example.org"
    )
    annex = openpyxl.load_workbook(xlsx)["Annexe"]
    [cell] = [c for row in annex.iter_rows() for c in row if c.value == "Cuisine"]
    assert cell.hyperlink.target == url


# ---------------------------------------------------------------------------
# Dashboard routes: page + .xlsx, and the fiscaliste's denial they share with the PDF
# ---------------------------------------------------------------------------


class TestForm275UDashboard:
    @pytest.fixture
    def app275u(self, tmp_path, monkeypatch):
        import sqlite3
        from pathlib import Path

        from komptine.api import create_app
        from komptine.auth import hash_password, save_users
        from komptine.db import init_db, migrate

        db_file = tmp_path / "u275.db"

        def fake(*_args, **_kwargs):
            conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            return conn

        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        init_db(conn)
        migrate(conn, Path(__file__).parent.parent / "migrations")
        for code, label, kind in (
            ("240", "Mobilier", "asset"),
            ("2409", "Amortissements sur mobilier", "asset"),
            ("6302", "Dotations aux amortissements", "expense"),
            ("100", "Capital", "equity"),
            ("140", "Bénéfice reporté", "equity"),
            ("550", "Banque", "asset"),
            ("700", "Ventes", "income"),
        ):
            add_account(conn, code, label, kind)
        conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Test SA')")
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("15000")),
                JournalEntryLine("140", Decimal("0"), Decimal("35000")),
            ],
        )
        create_journal_entry(
            conn,
            "2025-03-15",
            "VEN",
            "Revenue",
            [
                JournalEntryLine("550", Decimal("80000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("80000")),
            ],
        )
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file) VALUES ('machine', 'h-machine', 'purchase_invoice', 'Exemple', "
            "'F-1', '2025-06-01', '10000.00', '0.00', '10000.00', 'machine.pdf')"
        )
        asset_id = _asset(conn, "Machine", cost="10000")
        conn.execute("UPDATE fixed_assets SET document_id = 'machine' WHERE id = ?", (asset_id,))
        # Left undecided on purpose: the page must be readable BECAUSE of this.
        set_deduction_verdict(
            conn,
            asset_id,
            verdict="a_verifier",
            kept_fraction=Decimal("1"),
            basis="je pense",
            username="tester",
        )
        save_small_company(conn, 2025, applies=True, basis="aucun critère dépassé")
        conn.commit()
        conn.close()

        save_users(
            {
                "boss": {"password": hash_password("pw"), "role": "superuser"},
                "clerk": {"password": hash_password("pw"), "role": "user"},
                "lawyer": {"password": hash_password("pw"), "role": "fiscaliste"},
            }
        )
        return create_app()

    @pytest.fixture
    def client(self, app275u):
        from fastapi.testclient import TestClient

        with TestClient(app275u) as c:
            yield c

    def test_page_renders_the_codes_while_the_pdf_refuses(self, client):
        """The figures are hardest to consult exactly when the
        document may not be filed — so the page must show both."""
        pdf = client.get("/dashboard/form-275u.pdf?year=2025", auth=("boss", "pw"))
        assert pdf.status_code == 409

        resp = client.get("/dashboard/form-275u?year=2025", auth=("boss", "pw"))
        assert resp.status_code == 200
        assert "1437.1" in resp.text and "8370" in resp.text
        assert "cannot be filed" in resp.text
        assert "Machine" in resp.text
        assert 'href="/dashboard/document/machine"' in resp.text
        # …and it offers the draft, not a deposit link that would 409.
        assert "force=1" in resp.text

    def test_user_may_read_it(self, client):
        resp = client.get("/dashboard/form-275u?year=2025", auth=("clerk", "pw"))
        assert resp.status_code == 200

    def test_fiscaliste_denied(self, client):
        resp = client.get("/dashboard/form-275u?year=2025", auth=("lawyer", "pw"))
        assert resp.status_code == 403

    def test_xlsx_export(self, client):
        import io

        from openpyxl import load_workbook

        resp = client.get("/dashboard/form-275u.xlsx?year=2025", auth=("boss", "pw"))
        assert resp.status_code == 200
        wb = load_workbook(io.BytesIO(resp.content))
        assert wb.sheetnames == ["Relevé", "Annexe", "Report"]
        assert str(wb["Relevé"].cell(row=1, column=1).value).startswith("PROJET")
        [cell] = [c for row in wb["Annexe"].iter_rows() for c in row if c.value == "Machine"]
        assert cell.hyperlink.target == "http://testserver/dashboard/document/machine"

    def test_xlsx_fiscaliste_denied(self, client):
        resp = client.get("/dashboard/form-275u.xlsx?year=2025", auth=("lawyer", "pw"))
        assert resp.status_code == 403

    def test_fill_sheet_carries_the_275u_and_its_blocker(self, client):
        """The BizTax fill sheet shows the 275U tab on its official codes and
        says, before anything is typed, that it cannot be filed yet."""
        resp = client.get("/dashboard/biztax/fill-sheet?year=2025", auth=("boss", "pw"))
        assert resp.status_code == 200
        assert "1437.1" in resp.text and "8370" in resp.text
        assert "Resolve before filing" in resp.text
        assert "is still “to check”" in resp.text

    def test_fill_sheet_is_one_click_away(self, client):
        """Sidebar entry (lit on the sheet itself) + a primary action on the
        BizTax page + the Year End filing step: the sheet is what gets filed
        from, so it must never be a URL to remember."""
        link = 'href="/dashboard/biztax/fill-sheet?year=2025"'
        sheet = client.get("/dashboard/biztax/fill-sheet?year=2025", auth=("boss", "pw"))
        assert link in sheet.text
        assert "is-active" in sheet.text.split(link, 1)[1].split("</a>", 1)[0]
        for page in ("/dashboard/biztax?year=2025", "/dashboard/year-end?year=2025"):
            resp = client.get(page, auth=("boss", "pw"))
            assert resp.status_code == 200, page
            assert link in resp.text, page

    def test_fill_sheet_is_superuser_only_like_the_biztax_page(self, client):
        resp = client.get("/dashboard/biztax/fill-sheet?year=2025", auth=("clerk", "pw"))
        assert resp.status_code == 403

    def test_fill_sheet_fiscaliste_denied(self, client):
        resp = client.get("/dashboard/biztax/fill-sheet?year=2025", auth=("lawyer", "pw"))
        assert resp.status_code == 403

"""Tests for the ISoc computation PDF for the tax administration (komptine.biztax_pdf).

The document carries the figures of the return only — not the dashboard's working
notes (badges, recorded legal bases, warnings, the enrolled-tax register) — so beyond
"it renders", these tests PIN its content: none of the dashboard's working strings
appears in the PDF.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import add_account
from komptine.api import create_app
from komptine.biztax import (
    AdvancePayments,
    CadreI,
    CadreIII,
    CadreVI,
    CadreVII,
    CadreVIII,
    FiscalTax,
    TaxReturn,
    VaMajoration,
    clear_va_majoration,
    compute_tax_return,
    save_biztax_filing_data,
    save_loss_deduction_block,
    save_va_majoration,
)
from komptine.biztax_pdf import write_biztax_pdf, write_biztax_pdf_file
from komptine.db import init_db
from komptine.exceptions import ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry

YEAR = 2025
ZERO = Decimal("0")

# The dashboard's working notes — none of them is part of the PDF.
INTERNAL_STRINGS = (
    "bloqué",  # « déduction bloquée » pill
    "206/3",  # the loss-block pill's legal reference
    "accroissement",  # the art. 444 note / a recorded basis
    "Fondement",  # basis fields
    "AER",  # enrolled-tax register
    "enrôlé",
    "annulerait",  # VA planning figure
    "manual",  # cadre badges
    "warning",
    # Presentation rules: short dashes only, no statute
    # references on computed lines, no VA credit rates, no date footer.
    "\u2014",  # em dash
    "\u2013",  # en dash
    "\u2212",  # U+2212 minus sign
    "art. 215",
    "art. 218",
    "(crédit",
    "Document établi",
)


def _company(conn) -> None:
    for k, v in [
        ("name", "Test Société SRL"),
        ("vat_number", "BE0123456789"),
        ("address_street", "Rue du Test 1"),
        ("address_postal", "1000"),
        ("address_city", "Bruxelles"),
        ("address_country", "BE"),
    ]:
        conn.execute("INSERT INTO company_info (key, value) VALUES (?, ?)", (k, v))


def _book_year(conn) -> None:
    """Minimal 2025 books: profit 14,000 with restaurant DNA, tax due at 25%."""
    for code, label, typ in [
        ("100", "Capital", "equity"),
        ("130", "Réserve légale", "equity"),
        ("140", "Bénéfice reporté", "equity"),
        ("141", "Perte reportée", "equity"),
        ("400", "Clients", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("6130", "Frais de restaurant", "expense"),
        ("700", "Ventes", "income"),
    ]:
        add_account(conn, code, label, typ)
    create_journal_entry(
        conn,
        f"{YEAR}-01-01",
        "OUV",
        "Opening",
        [
            JournalEntryLine("550", Decimal("50000"), ZERO),
            JournalEntryLine("130", ZERO, Decimal("5000")),
            JournalEntryLine("140", ZERO, Decimal("35000")),
            JournalEntryLine("100", ZERO, Decimal("10000")),
        ],
    )
    create_journal_entry(
        conn,
        f"{YEAR}-03-15",
        "VEN",
        "Consulting revenue",
        [
            JournalEntryLine("400", Decimal("20000"), ZERO),
            JournalEntryLine("700", ZERO, Decimal("20000")),
        ],
    )
    create_journal_entry(
        conn,
        f"{YEAR}-04-01",
        "ACH",
        "Maintenance",
        [
            JournalEntryLine("6110", Decimal("5000"), ZERO),
            JournalEntryLine("440", ZERO, Decimal("5000")),
        ],
    )
    create_journal_entry(
        conn,
        f"{YEAR}-06-15",
        "ACH",
        "Business dinner",
        [
            JournalEntryLine("6130", Decimal("1000"), ZERO),
            JournalEntryLine("440", ZERO, Decimal("1000")),
        ],
    )


@pytest.fixture
def pdf_db(db_conn):
    """Books + company identity + a recorded art. 218 rate (tax is due)."""
    _book_year(db_conn)
    _company(db_conn)
    save_va_majoration(db_conn, YEAR, rate_pct="6.75", basis="taux légal année comptable 2025")
    db_conn.commit()
    return db_conn


def _pdf_text(path: Path) -> str:
    import io

    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(path.read_bytes()))
    return "\n".join(page.extract_text() for page in reader.pages)


# ---------------------------------------------------------------------------
# Wrapper — full computation from the books
# ---------------------------------------------------------------------------


def test_pdf_renders_french_computation(pdf_db, tmp_path):
    out = tmp_path / "isoc.pdf"
    write_biztax_pdf_file(pdf_db, out, YEAR)
    text = _pdf_text(out)

    ret = compute_tax_return(pdf_db, YEAR)
    assert "Détail du calcul" in text
    assert "Test Société SRL" in text
    assert "0123456789" in text
    assert f"Exercice d'imposition {YEAR + 1}" in text
    assert "Cadre I" in text
    assert "Dépenses non admises" in text
    assert "Pertes antérieures" in text
    assert "Base imposable" in text
    assert "Récapitulatif" in text
    # The figures are the engine's, French-formatted.
    from komptine.form275f import _fr_amount

    assert _fr_amount(ret.cadre_viii.taxable_base) in text
    assert _fr_amount(ret.cadre_viii.tax_amount) in text
    # Majoration computed at the recorded rate and folded into the total dû.
    assert "Majoration due" in text
    assert _fr_amount(ret.fiscal_tax.total_with_majoration) in text
    # Empty manual cadres are omitted entirely.
    assert "Cotisation distincte" not in text
    assert "Précomptes" not in text
    for needle in INTERNAL_STRINGS:
        assert needle not in text, f"internal string {needle!r} present in the PDF"


def test_blocked_loss_year_shows_figures_only(pdf_db, tmp_path):
    save_loss_deduction_block(
        pdf_db, YEAR, blocked=True, basis="accroissement_20pct", reference="AER AJ2026 test"
    )
    pdf_db.commit()
    out = tmp_path / "isoc.pdf"
    write_biztax_pdf_file(pdf_db, out, YEAR)
    text = _pdf_text(out)
    # The blocked deduction reads as a bare zero — no pill, no basis, no ref.
    assert "Pertes antérieures déduites" in text
    assert "accroissement_20pct" not in text
    assert "AER AJ2026" not in text
    for needle in INTERNAL_STRINGS:
        assert needle not in text, f"internal string {needle!r} present in the PDF"


def test_manual_cadre_rendered_when_declared(pdf_db, tmp_path):
    save_biztax_filing_data(pdf_db, YEAR, "IX", {"secret_commissions": "1500.00"})
    save_biztax_filing_data(pdf_db, YEAR, "XI", {"precompte_mobilier": "250.00"})
    pdf_db.commit()
    out = tmp_path / "isoc.pdf"
    write_biztax_pdf_file(pdf_db, out, YEAR)
    text = _pdf_text(out)
    assert "Cotisation distincte" in text
    assert "Commissions secrètes" in text
    assert "1.500,00" in text
    assert "Précomptes imputables" in text
    assert "250,00" in text


def test_missing_art218_rate_refuses(pdf_db, tmp_path):
    clear_va_majoration(pdf_db, YEAR, username="tester", reason="test correction")
    pdf_db.commit()
    with pytest.raises(ValidationError, match="art. 218"):
        write_biztax_pdf_file(pdf_db, tmp_path / "x.pdf", YEAR)


def test_missing_company_identity_refuses(db_conn, tmp_path):
    _book_year(db_conn)
    save_va_majoration(db_conn, YEAR, rate_pct="6.75", basis="taux légal")
    db_conn.commit()
    with pytest.raises(ValidationError, match="entreprise"):
        write_biztax_pdf_file(db_conn, tmp_path / "x.pdf", YEAR)


# ---------------------------------------------------------------------------
# Pure writer — hand-built returns for the refusal/exemption branches
# ---------------------------------------------------------------------------

_COMPANY = {
    "name": "Test Société SRL",
    "address": "Rue du Test 1, 1000 Bruxelles, BE",
    "enterprise_number": "0123456789",
}


def _mk_return(*, cross_check_ok=True, vam: VaMajoration | None = None) -> TaxReturn:
    tax = Decimal("2500.00")
    if vam is None:
        vam = VaMajoration(
            year=YEAR,
            base=tax,
            rate=Decimal("0.0675"),
            exempt=False,
            exempt_basis="",
            gross=Decimal("168.75"),
            advance_payments=AdvancePayments(),
            va_credit=ZERO,
            amount=Decimal("168.75"),
        )
    fiscal = FiscalTax(
        year=YEAR,
        exercise_years=(YEAR,),
        pretax_result=Decimal("10000.00"),
        non_tax_dna=ZERO,
        investment_deduction=ZERO,
        opening_fiscal_losses=ZERO,
        losses_consumed=ZERO,
        remaining_fiscal_losses=ZERO,
        taxable_base=Decimal("10000.00"),
        is_sme=False,
        computed_total=tax,
        va_majoration=vam,
    )
    return TaxReturn(
        year=YEAR,
        assessment_year=YEAR + 1,
        cadre_i=CadreI(
            reserves_end=Decimal("5000.00"),
            reserves_start=Decimal("5000.00"),
            reserves_movement=ZERO,
            carried_forward_end=Decimal("42500.00"),
            carried_forward_start=Decimal("35000.00"),
            carried_forward_movement=Decimal("7500.00"),
            result_of_period=Decimal("7500.00"),
        ),
        cadre_iii=CadreIII(total_dna=Decimal("2500.00"), tax_provision_dna=Decimal("2500.00")),
        cadre_vi=CadreVI(),
        cadre_vii=CadreVII(opening_losses=ZERO, losses_consumed=ZERO, remaining_losses=ZERO),
        cadre_viii=CadreVIII(
            profit_of_period=Decimal("7500.00"),
            dna_addback=Decimal("2500.00"),
            investment_deduction=ZERO,
            prior_losses_deducted=ZERO,
            taxable_base=Decimal("10000.00"),
            is_sme=False,
            tax_amount=tax,
        ),
        pnl_net_result=Decimal("7500.00"),
        cross_check_ok=cross_check_ok,
        cross_check_detail="Cadre I result matches P&L net result"
        if cross_check_ok
        else "Cadre I result (7500.00) differs from P&L net result (9999.99)",
        fiscal_tax=fiscal,
    )


def test_failed_cross_check_refuses(tmp_path):
    ret = _mk_return(cross_check_ok=False)
    with pytest.raises(ValidationError, match="recoupe"):
        write_biztax_pdf(ret, {}, tmp_path / "x.pdf", company=_COMPANY)


def test_exempt_majoration_shows_zero_without_basis(tmp_path):
    vam = VaMajoration(
        year=YEAR,
        base=Decimal("2500.00"),
        rate=None,
        exempt=True,
        exempt_basis="petite société art. 1:24 CSA, constituée le 03/02/2012",
        gross=ZERO,
        advance_payments=AdvancePayments(),
        va_credit=ZERO,
        amount=ZERO,
    )
    out = tmp_path / "isoc.pdf"
    write_biztax_pdf(_mk_return(vam=vam), {}, out, company=_COMPANY)
    text = _pdf_text(out)
    assert "Majoration due" in text
    assert "petite société" not in text
    assert "1:24" not in text
    assert "exonérée" not in text


def test_junk_manual_value_refuses(tmp_path):
    with pytest.raises(ValidationError, match="secret_commissions"):
        write_biztax_pdf(
            _mk_return(),
            {"IX": {"secret_commissions": "abc"}},
            tmp_path / "x.pdf",
            company=_COMPANY,
        )


# ---------------------------------------------------------------------------
# Dashboard route — superuser 200; user/fiscaliste denied
# ---------------------------------------------------------------------------


def _make_local_get_connection(db_file):
    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    return _get_connection


class TestBiztaxPdfDashboard:
    @pytest.fixture
    def app_pdf(self, tmp_path, monkeypatch):
        from komptine.auth import hash_password, save_users

        db_file = tmp_path / "biztaxpdf.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        init_db(conn)
        _book_year(conn)
        _company(conn)
        # Merged first exercise 2024–2025: ?year=2024 must redirect to 2025.
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2024, 2025]]')"
        )
        save_va_majoration(conn, YEAR, rate_pct="6.75", basis="taux légal 2025")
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
    def client(self, app_pdf):
        with TestClient(app_pdf) as c:
            yield c

    def test_superuser_gets_pdf(self, client):
        resp = client.get(f"/dashboard/biztax.pdf?year={YEAR}", auth=("boss", "pw"))
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/pdf"
        assert "Detail-calcul.pdf" in resp.headers.get("content-disposition", "")

    def test_user_role_denied(self, client):
        resp = client.get(f"/dashboard/biztax.pdf?year={YEAR}", auth=("clerk", "pw"))
        assert resp.status_code == 403

    def test_fiscaliste_denied(self, client):
        resp = client.get(f"/dashboard/biztax.pdf?year={YEAR}", auth=("lawyer", "pw"))
        assert resp.status_code == 403

    def test_year_required(self, client):
        resp = client.get("/dashboard/biztax.pdf", auth=("boss", "pw"))
        assert resp.status_code == 400

    def test_stub_year_redirects_to_exercise_end(self, client):
        resp = client.get(
            "/dashboard/biztax.pdf?year=2024", auth=("boss", "pw"), follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == f"/dashboard/biztax.pdf?year={YEAR}"

"""The commands the playbook gives an agent: the parties (step 03), matching and booking one
year (05), the small-company decision (07)."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from tests.synthetic import fake_iban


@pytest.fixture
def cli_conn(tmp_path, monkeypatch):
    """A file-backed database reachable through the CLI's get_connection."""
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    return _connect


def _run(*args: str, ok: bool = True):
    from komptine.cli import main

    result = CliRunner().invoke(main, list(args))
    if ok:
        assert result.exit_code == 0, result.output
    return result


def test_a_party_with_its_ibans_and_aliases(cli_conn):
    out = _run(
        "entity", "add", "Jean Exemple (gérant)", "--type", "other",
        "--iban", fake_iban(5), "--iban", fake_iban(6), "--alias", "EXEMPLE JEAN",
    ).output  # fmt: skip
    assert "Jean Exemple (gérant) (other)" in out
    entity_id = int(out.split()[0].lstrip("#"))
    conn = cli_conn()
    try:
        ibans = [
            r["iban"]
            for r in conn.execute(
                "SELECT iban FROM entity_ibans WHERE entity_id = ? ORDER BY iban", (entity_id,)
            )
        ]
        aliases = [
            r["alias"]
            for r in conn.execute(
                "SELECT alias FROM entity_aliases WHERE entity_id = ?", (entity_id,)
            )
        ]
    finally:
        conn.close()
    assert ibans == [fake_iban(5), fake_iban(6)]
    assert "EXEMPLE JEAN" in aliases


def test_an_iban_and_an_alias_added_later(cli_conn):
    out = _run("entity", "add", "Exemple SRL").output
    entity_id = out.split()[0].lstrip("#")
    spaced = " ".join(fake_iban(7)[i : i + 4] for i in range(0, 16, 4))
    assert fake_iban(7) in _run("entity", "add-iban", entity_id, spaced).output
    assert "EXEMPLE SRL" in _run("entity", "add-alias", entity_id, "EXEMPLE SRL").output

    missing = _run("entity", "add-iban", "999", fake_iban(8), ok=False)
    assert missing.exit_code != 0 and "Entity not found" in missing.output
    wrong_type = _run("entity", "add", "Exemple BV", "--type", "person", ok=False)
    assert wrong_type.exit_code != 0


def _parties(conn) -> list[tuple]:
    return [
        (r["name"], r["vat"], r["iban"], r["alias"])
        for r in conn.execute(
            "SELECT e.name, v.vat_number AS vat, i.iban, a.alias FROM entities e"
            " LEFT JOIN entity_vat_numbers v ON v.entity_id = e.id"
            " LEFT JOIN entity_ibans i ON i.entity_id = e.id"
            " LEFT JOIN entity_aliases a ON a.entity_id = e.id ORDER BY e.id"
        )
    ]


def test_entity_add_records_the_vat_number_or_creates_nothing(cli_conn):
    """The VAT number another party holds is recorded with it, or the party is not created."""
    from tests.synthetic import valid_vat

    alpha_vat = valid_vat(11)
    first = _run("entity", "add", "Alpha NV", "--vat-number", alpha_vat).output
    assert first.splitlines()[0].endswith("Alpha NV (supplier)")
    dotted = f"BE{alpha_vat[2:6]}.{alpha_vat[6:9]}.{alpha_vat[9:]}"
    assert f"VAT    {dotted}" in first  # shown, not only stored

    again = _run(
        "entity", "add", "Alpha NV", "--vat-number", alpha_vat, "--iban", fake_iban(3), ok=False
    )  # fmt: skip
    assert again.exit_code != 0
    assert "nothing created" in again.output
    assert f"VAT number {alpha_vat} already belongs to #1 Alpha NV" in again.output
    assert "entity add-iban 1" in again.output
    renamed = _run(
        "entity", "add", "Alpha", "--vat-number", alpha_vat, "--iban", fake_iban(3), ok=False
    )  # fmt: skip
    assert "already belongs to #1 Alpha NV" in renamed.output
    conn = cli_conn()
    try:
        assert _parties(conn) == [("Alpha NV", alpha_vat[3:], None, None)]  # stored core
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('vat_number', ?)", ("BE0123456749",)
        )
        conn.commit()
    finally:
        conn.close()
    own = _run("entity", "add", "Beta BV", "--vat-number", "BE0123456749".lower(), ok=False)
    assert "is the company's own" in own.output


def test_entity_add_refused_for_one_value_creates_nothing(cli_conn):
    """A refused IBAN or alias left the party created: the retry made a second one."""
    from komptine.entities import add_iban, create_entity

    conn = cli_conn()
    try:
        holder = create_entity(conn, "Beta BV")
        add_iban(conn, holder.id, fake_iban(3))
    finally:
        conn.close()

    refused = _run(
        "entity", "add", "Jean Exemple (gérant)", "--type", "other",
        "--iban", fake_iban(4), "--iban", fake_iban(3), "--alias", "EXEMPLE JEAN", ok=False,
    )  # fmt: skip
    assert refused.exit_code != 0
    assert f"IBAN {fake_iban(3)} already belongs to #1 Beta BV" in refused.output
    retry = _run(
        "entity", "add", "Jean Exemple (gérant)", "--type", "other",
        "--iban", fake_iban(4), "--alias", "EXEMPLE JEAN",
    ).output  # fmt: skip
    assert retry.splitlines()[0] == "#2  Jean Exemple (gérant) (other)"
    assert f"IBAN   {fake_iban(4)}" in retry and "alias  EXEMPLE JEAN" in retry
    once_more = _run("entity", "add", "jean exemple (gérant) ", "--type", "other", ok=False)
    assert "already exists (#2)" in once_more.output

    for bad, reason in (
        (["--alias", " "], "an alias is empty"),
        (["--alias", "EXEMPLE", "--alias", "exemple"], "given twice"),
        (["--iban", fake_iban(5), "--iban", fake_iban(5).lower()], "given twice"),
        (["--iban", " - "], "an IBAN is empty"),
        (["--vat-number", " "], "the VAT number is empty"),
        (["--alias", "exemple jean"], "already belongs to #2"),
    ):
        out = _run("entity", "add", "Gamma SA", *bad, ok=False).output
        assert reason in out, (bad, out)
    conn = cli_conn()
    try:
        names = [r["name"] for r in conn.execute("SELECT name FROM entities ORDER BY id")]
        ibans = [r["iban"] for r in conn.execute("SELECT iban FROM entity_ibans ORDER BY id")]
    finally:
        conn.close()
    assert names == ["Beta BV", "Jean Exemple (gérant)"]
    assert ibans == [fake_iban(3), fake_iban(4)]


def test_the_state_of_a_vat_number_a_document_gave_without_its_prefix(cli_conn):
    """The intra-Community listing blocks on a number of no known state until it is set."""
    from komptine.entities import add_vat_number, create_entity, learn_vat_number_country

    conn = cli_conn()
    try:
        customer = create_entity(conn, "Client SARL", entity_type="customer")
        add_vat_number(conn, customer.id, "12345678901")
        learn_vat_number_country(conn, "12345678901")  # no prefix: nothing to learn
        conn.commit()
        assert conn.execute("SELECT country_code FROM entity_vat_numbers").fetchone()[0] is None
    finally:
        conn.close()

    blank = _run(
        "entity", "set-vat-country", "12345678901", "FR",
        "--reason", " ", "--username", "agent", ok=False,
    )  # fmt: skip
    assert blank.exit_code != 0 and "reason" in blank.output
    clash = _run(
        "entity", "set-vat-country", "LU12345678901", "FR",
        "--reason", "invoice", "--username", "agent", ok=False,
    )  # fmt: skip
    assert clash.exit_code != 0 and "carries the prefix LU" in clash.output
    out = _run(
        "entity", "set-vat-country", "12345678901", "fr",
        "--reason", "the invoice prints FR", "--username", "agent",
    ).output  # fmt: skip
    assert f"#{customer.id}: FR12345678901" in out

    conn = cli_conn()
    try:
        learn_vat_number_country(conn, "DE12345678901")  # a recorded state is never overwritten
        conn.commit()
        state = conn.execute("SELECT country_code FROM entity_vat_numbers").fetchone()[0]
        audit = conn.execute(
            "SELECT username, changes FROM audit_log WHERE entity_type = 'entity_vat_number'"
        ).fetchall()
    finally:
        conn.close()
    assert state == "FR"
    assert [a["username"] for a in audit] == ["agent"]
    assert json.loads(audit[0]["changes"])["country_code"] == {"old": None, "new": "FR"}


def _seed_bank_and_documents(conn) -> None:
    """Two 2025 payments, each with its invoice, and one 2024 movement nobody mapped.

    The customer's payment carries a structured communication but no party, like a bank line
    whose name the parser left empty: the matcher finds it, the allocation refuses it.
    """
    from komptine.accounts import add_account

    for code, label, kind in (
        ("400", "Clients", "asset"),
        ("440", "Fournisseurs", "liability"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(conn, code, label, kind)
    conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES (?, 'EUR', '550')",
        (fake_iban(1),),
    )
    supplier = conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Alpha NV', 'supplier') RETURNING id"
    ).fetchone()[0]
    customer = conn.execute(
        "INSERT INTO entities (name, entity_type) VALUES ('Beta SRL', 'customer') RETURNING id"
    ).fetchone()[0]
    for tx_date, amount, name, comm, ref, entity in (
        ("2025-01-15", "-121.00", "Alpha NV", None, "REF001", supplier),
        ("2025-01-20", "5000.00", None, "+++123/4567/89002+++", "REF002", None),
        ("2024-06-30", "-80.00", "Gamma BV", None, "REF003", None),
    ):
        conn.execute(
            "INSERT INTO bank_transactions (bank_account, tx_date, booking_date, amount, "
            "counterparty_name, structured_comm, bank_ref, import_batch, account_code, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'b1', '550', ?)",
            (fake_iban(1), tx_date, tx_date, amount, name, comm, ref, entity),
        )
    for doc_id, doc_type, party, number, date, excl, vat, incl, comm, entity in (
        ("doc_alpha", "purchase_invoice", "Alpha NV", "INV-1", "2025-01-10",
         "100.00", "21.00", "121.00", None, supplier),
        ("doc_beta", "sale_invoice", "Beta SRL", "2025001", "2025-01-18",
         "4132.23", "867.77", "5000.00", "+++123/4567/89002+++", customer),
    ):  # fmt: skip
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            "document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            "source_file, structured_comm, entity_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'x.pdf', ?, ?)",
            (doc_id, f"h_{doc_id}", doc_type, party, number, date, excl, vat, incl, comm, entity),
        )
    conn.commit()


@pytest.fixture
def books(cli_conn):
    conn = cli_conn()
    try:
        _seed_bank_and_documents(conn)
    finally:
        conn.close()
    return cli_conn


def test_match_auto_skips_what_it_cannot_apply(books):
    """A movement without a party is reported and skipped; the other matches still go in."""
    out = _run("match", "auto", "--yes", "--year", "2025").output
    assert "Skipped: Bank transaction" in out and "has no entity" in out
    assert "1 accepted, 1 skipped" in out
    conn = books()
    try:
        linked = [r["document_id"] for r in conn.execute("SELECT document_id FROM allocations")]
    finally:
        conn.close()
    assert linked == ["doc_alpha"]


def test_match_auto_year_leaves_the_other_years(books):
    assert "No match candidates found." in _run("match", "auto", "--yes", "--year", "2024").output


def test_auto_book_year_checks_that_year_only(books):
    """The 2024 movement nobody mapped blocks a run over every year, not the run over 2025."""
    everything = _run("journal", "auto-book-bank-to-account", "--dry-run", ok=False)
    assert everything.exit_code != 0
    assert "unmapped counterparties" in everything.output
    assert "Traceback" not in everything.output
    one_year = _run("journal", "auto-book-bank-to-account", "--dry-run", "--year", "2025")
    assert "[DRY RUN] 0 booked" in one_year.output


def test_set_small_company(cli_conn):
    from komptine.biztax import load_small_company

    args = ("biztax", "set-small-company", "--year", "2025", "--basis")
    first = _run(*args, "aucun critère dépassé", "--applies", "--username", "agent")
    assert "= yes" in first.output
    _run(*args, "deux critères dépassés en 2024 et 2025", "--not-applies", "--username", "agent")
    blank = _run(*args, " ", "--applies", "--username", "agent", ok=False)
    assert blank.exit_code != 0 and "requires a basis" in blank.output
    nobody = _run(*args, "aucun critère dépassé", "--applies", "--username", " ", ok=False)
    assert nobody.exit_code != 0 and "requires a username" in nobody.output

    conn = cli_conn()
    try:
        assert load_small_company(conn, 2025) is False
        rows = conn.execute(
            "SELECT username, changes FROM audit_log "
            "WHERE entity_id = '2025:small_company' ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()
    assert [r["username"] for r in rows] == ["agent", "agent"]
    last = json.loads(rows[-1]["changes"])["small_company"]
    assert (last["old"]["applies"], last["new"]["applies"]) == ("1", "0")


def _audited(cli_conn, entity_id: str) -> list:
    conn = cli_conn()
    try:
        return [
            (r["username"], r["action"], json.loads(r["changes"]))
            for r in conn.execute(
                "SELECT username, action, changes FROM audit_log WHERE entity_id = ?"
                " ORDER BY rowid",
                (entity_id,),
            )
        ]
    finally:
        conn.close()


#: Every year-end decision with a CLI command: the command, its
#: arguments, the section it writes and a field of what it stores.
_DECISIONS = (
    (
        ("set-sme-rate", "--applies", "--basis", "quatre conditions remplies"),
        "sme_rate",
        ("applies", "1"),
    ),
    (
        ("set-va-majoration", "--rate-pct", "6.75", "--basis", "avis publié"),
        "va_majoration",
        ("rate_pct", "6.75"),
    ),
    (
        ("set-loss-deduction", "--not-blocked", "--basis", "aucun accroissement appliqué"),
        "loss_deduction",
        ("blocked", False),
    ),
    (
        ("set-opening-losses", "--amount", "1250.40", "--basis", "déclaration 2024, code 1730"),
        "opening_losses",
        ("amount", "1250.40"),
    ),
    (
        ("set-liberalites", "--amount", "300", "--basis", "attest 281.71 n°1/2025 Exemple ASBL"),
        "liberalites",
        ("amount", "300.00"),
    ),
    (
        ("set-filed-provision", "--amount", "0", "--basis", "dépôt BNB, exercice 2025"),
        "filed_provision",
        ("amount", "0.00"),
    ),
)


@pytest.mark.parametrize("args, section, stored", _DECISIONS, ids=[d[1] for d in _DECISIONS])
def test_a_year_end_decision_from_the_cli(cli_conn, args, section, stored):
    from komptine.biztax import load_biztax_filing_data

    command, *rest = args
    _run("biztax", command, "--year", "2025", *rest, "--username", "agent")
    nobody = _run("biztax", command, "--year", "2025", *rest, "--username", " ", ok=False)
    assert nobody.exit_code != 0 and "requires a username" in nobody.output
    conn = cli_conn()
    try:
        field, value = stored
        assert load_biztax_filing_data(conn, 2025, section)[field] == value
    finally:
        conn.close()
    [(who, action, changes)] = _audited(cli_conn, f"2025:{section}")
    assert (who, action, changes[section]["old"]) == ("agent", "update", None)
    assert changes[section]["new"][field] == value


@pytest.mark.parametrize(
    "command, section",
    [
        ("clear-sme-rate", "sme_rate"),
        ("clear-va-majoration", "va_majoration"),
        ("clear-loss-deduction", "loss_deduction"),
        ("clear-opening-losses", "opening_losses"),
        ("clear-liberalites", "liberalites"),
    ],
)
def test_a_year_end_decision_is_cleared_with_a_reason(cli_conn, command, section):
    from komptine.biztax import load_biztax_filing_data

    set_args = next(args for args, written, _ in _DECISIONS if written == section)
    _run("biztax", set_args[0], "--year", "2025", *set_args[1:], "--username", "agent")
    blank = _run(
        "biztax", command, "--year", "2025", "--reason", " ", "--username", "agent", ok=False
    )
    assert blank.exit_code != 0
    _run(
        "biztax",
        command,
        "--year",
        "2025",
        "--reason",
        "recorded by mistake",
        "--username",
        "agent",
    )
    conn = cli_conn()
    try:
        assert load_biztax_filing_data(conn, 2025, section) is None
        [deleted] = conn.execute(
            "SELECT username, changes FROM audit_log WHERE entity_id = ? AND action = 'delete'",
            (f"2025/{section}",),
        ).fetchall()
    finally:
        conn.close()
    assert deleted["username"] == "agent"
    assert json.loads(deleted["changes"])["reason"]["new"] == "recorded by mistake"


def test_an_enrolled_assessment_keeps_what_an_update_leaves_out(cli_conn):
    """An amount corrected alone keeps the dispatch date the réclamation delay runs from."""
    from komptine.biztax import load_enrolled_tax

    first = _run("biztax", "set-enrolled-tax", "--year", "2024", "--username", "agent", ok=False)
    assert first.exit_code != 0 and "--amount and --reference" in first.output
    _run(
        "biztax", "set-enrolled-tax", "--year", "2024", "--amount", "1500", "--reference",
        "AER-001", "--dispatch-date", "2026-03-02", "--username", "agent",
    )  # fmt: skip
    _run("biztax", "set-enrolled-tax", "--year", "2024", "--amount", "1400", "--username", "agent")
    conn = cli_conn()
    try:
        rec = load_enrolled_tax(conn, 2024)
    finally:
        conn.close()
    assert (str(rec.amount), rec.reference, rec.dispatch_date) == (
        "1400.00",
        "AER-001",
        "2026-03-02",
    )
    assert len(_audited(cli_conn, "2024:enrolled_tax")) == 2
    _run(
        "biztax", "clear-enrolled-tax", "--year", "2024", "--reason", "réclamation accueillie",
        "--username", "agent",
    )  # fmt: skip
    conn = cli_conn()
    try:
        assert load_enrolled_tax(conn, 2024) is None
    finally:
        conn.close()


def test_a_va_majoration_exemption_needs_its_basis(cli_conn):
    refused = _run(
        "biztax", "set-va-majoration", "--year", "2025", "--rate-pct", "6.75", "--basis",
        "avis publié", "--exempt", "--username", "agent", ok=False,
    )  # fmt: skip
    assert refused.exit_code != 0 and "exemption requires a basis" in refused.output
    assert _audited(cli_conn, "2025:va_majoration") == []


def test_an_art75_verdict_is_cleared_from_the_cli(cli_conn):
    from decimal import Decimal

    from komptine.accounts import add_account
    from komptine.fixed_assets import add_asset, get_deduction_verdict

    conn = cli_conn()
    try:
        add_account(conn, "240", "Mobilier", "asset")
        add_account(conn, "2409", "Amortissements sur mobilier", "asset")
        add_account(conn, "6302", "Dotations aux amortissements", "expense")
        asset_id = add_asset(
            conn,
            label="Mobilier",
            asset_account="240",
            depreciation_account="6302",
            accumulated_account="2409",
            acquisition_date="2025-06-01",
            acquisition_cost=Decimal("1000"),
            useful_life_years=5,
        )
        conn.commit()
    finally:
        conn.close()
    _run("fa", "set-art75", str(asset_id), "exclu", "--basis", "usage cédé", "--username", "agent")
    nobody = _run(
        "fa", "clear-art75", str(asset_id), "--reason", "erreur", "--username", " ", ok=False
    )
    assert nobody.exit_code != 0 and "requires a username" in nobody.output
    _run("fa", "clear-art75", str(asset_id), "--reason", "usage repris", "--username", "agent")
    conn = cli_conn()
    try:
        assert get_deduction_verdict(conn, asset_id) is None
    finally:
        conn.close()
    again = _run(
        "fa", "clear-art75", str(asset_id), "--reason", "x", "--username", "agent", ok=False
    )
    assert again.exit_code != 0 and "no art. 75, 3° verdict to clear" in again.output


def test_record_decision_leaves_the_self_audited_writers_alone(cli_conn):
    """small_company, linked_companies and car_benefit audit themselves: never twice."""
    from komptine.biztax import SMALL_COMPANY_SECTION, record_decision

    conn = cli_conn()
    try:
        with pytest.raises(ValueError, match="leaves the audit to its caller"):
            record_decision(conn, 2025, SMALL_COMPANY_SECTION, username="agent", write=dict)
    finally:
        conn.close()


def _tx_id(conn_factory, ref: str) -> int:
    conn = conn_factory()
    try:
        return conn.execute(
            "SELECT id FROM bank_transactions WHERE bank_ref = ?", (ref,)
        ).fetchone()["id"]
    finally:
        conn.close()


def test_bank_book_books_one_movement_by_hand(books):
    """Booking one movement no rule books is a CLI command."""
    tx = _tx_id(books, "REF003")  # 2024-06-30, -80.00, Gamma BV
    out = _run("bank", "book", str(tx), "6110", "--username", "agent").output
    assert f"TX #{tx} booked on 6110 Entretien" in out
    conn = books()
    try:
        lines = conn.execute(
            "SELECT jel.account_code, jel.debit, jel.credit FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id WHERE je.bank_transaction_id = ? "
            "ORDER BY jel.account_code",
            (tx,),
        ).fetchall()
        audit = conn.execute(
            "SELECT username, action FROM audit_log WHERE entity_type = 'bank_transaction' "
            "AND entity_id = ?",
            (str(tx),),
        ).fetchall()
    finally:
        conn.close()
    assert [(r["account_code"], Decimal(r["debit"]), Decimal(r["credit"])) for r in lines] == [
        ("550", Decimal("0"), Decimal("80.00")),
        ("6110", Decimal("80.00"), Decimal("0")),
    ]
    assert [(a["username"], a["action"]) for a in audit] == [("agent", "book")]
    again = _run("bank", "book", str(tx), "6110", "--username", "agent", ok=False)
    assert (
        again.exit_code != 0 and "already has" in again.output and "Traceback" not in again.output
    )


def test_bank_book_links_the_document_it_pays(books):
    tx = _tx_id(books, "REF001")  # 2025-01-15, -121.00, Alpha NV
    _run("bank", "book", str(tx), "6110", "--document", "doc_alpha", "--username", "agent")
    conn = books()
    try:
        linked = conn.execute(
            "SELECT document_id FROM allocations WHERE bank_transaction_id = ?", (tx,)
        ).fetchall()
    finally:
        conn.close()
    assert [r["document_id"] for r in linked] == ["doc_alpha"]


def test_bank_book_refuses_an_account_the_chart_lacks(books):
    tx = _tx_id(books, "REF003")
    refused = _run("bank", "book", str(tx), "9999", "--username", "agent", ok=False)
    assert refused.exit_code != 0 and "9999" in refused.output
    assert "Traceback" not in refused.output


def test_rules_add_takes_the_accounts_of_each_direction(books):
    conn = books()
    try:
        beta = conn.execute("SELECT id FROM entities WHERE name = 'Beta SRL'").fetchone()["id"]
    finally:
        conn.close()
    out = _run("rules", "add", str(beta), "700", "--outgoing", "6110").output
    assert "Beta SRL → 700, out → 6110" in out
    from komptine.matching import list_rules

    conn = books()
    try:
        (rule,) = list_rules(conn)
    finally:
        conn.close()
    assert (rule.account_code_incoming, rule.account_code_outgoing) == (None, "6110")
    unknown = _run("rules", "add", str(beta), "700", "--incoming", "9999", ok=False)
    assert unknown.exit_code != 0 and "Traceback" not in unknown.output


@pytest.mark.parametrize(("level", "shown"), [(None, False), ("INFO", True)])
def test_a_command_s_log_lines_wait_for_komptine_log_level(monkeypatch, level, shown):
    """A command prints no INFO log lines on the console."""
    import logging

    from komptine.cli import main

    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])  # basicConfig sets up a test's own root
    monkeypatch.setattr(root, "level", logging.WARNING)
    if level is None:
        monkeypatch.delenv("KOMPTINE_LOG_LEVEL", raising=False)
    else:
        monkeypatch.setenv("KOMPTINE_LOG_LEVEL", level)
    CliRunner().invoke(main, ["rules", "--help"])  # the group runs, then the help
    assert root.isEnabledFor(logging.INFO) is shown


def test_an_unknown_log_level_is_refused(monkeypatch):
    monkeypatch.setenv("KOMPTINE_LOG_LEVEL", "LOUD")
    result = _run("rules", "list", ok=False)
    assert result.exit_code != 0 and "KOMPTINE_LOG_LEVEL='LOUD'" in result.output

"""Tests for the komptine web dashboard."""

from __future__ import annotations

import re
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from komptine.accounts import seed_accounts
from komptine.api import create_app
from komptine.dashboard import _bank_opening_balances
from tests.dbtemplate import apply_schema


def _make_local_get_connection(db_file):
    """Return a get_connection replacement that opens a local SQLite file."""

    def _get_connection(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    return _get_connection


@pytest.fixture(autouse=True)
def _disable_auth(monkeypatch):
    """Disable auth for all dashboard tests."""
    monkeypatch.setenv("KOMPTINE_AUTH", "0")


@pytest.fixture
def seeded_app(tmp_path, monkeypatch):
    """An app with seeded accounts and fiscal periods."""
    db_file = tmp_path / "dashboard_test.db"

    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    apply_schema(conn)
    csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
    seed_accounts(conn, csv_path)
    conn.close()

    return create_app()


@pytest.fixture
def client(seeded_app):
    """Provide a TestClient for the dashboard."""
    with TestClient(seeded_app) as c:
        yield c


@pytest.fixture
def seeded_app_with_bank_tx(tmp_path, monkeypatch):
    """An app with a seeded bank transaction for notes testing."""
    db_file = tmp_path / "dashboard_notes_test.db"

    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    apply_schema(conn)
    csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
    seed_accounts(conn, csv_path)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
        "VALUES (1, 'BE123', '2025-01-15', '2025-01-15', '100.00', 'EUR', 'test')"
    )
    conn.commit()
    conn.close()

    return create_app()


@pytest.fixture
def notes_client(seeded_app_with_bank_tx):
    """Provide a TestClient with a bank transaction for notes tests."""
    with TestClient(seeded_app_with_bank_tx) as c:
        yield c


class TestMergedFirstExerciseNote:
    """The explications note that a long first exercise covers two calendar years
    is gated on company_info.pnl_year_groups (set only where the first exercise is
    long), so it renders only where it is true."""

    _NOTE = "form a single financial year"

    def _app(self, tmp_path, monkeypatch, pnl_year_groups):
        from komptine.auth import hash_password, save_users

        db_file = tmp_path / "merged_exercise.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Beta SRL')")
        if pnl_year_groups is not None:
            conn.execute(
                "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', ?)",
                (pnl_year_groups,),
            )
        conn.commit()
        conn.close()

        save_users(
            {
                "boss": {"password": hash_password("pw"), "role": "superuser"},
            }
        )
        return create_app()

    def test_note_present_for_long_first_exercise(self, tmp_path, monkeypatch):
        app = self._app(tmp_path, monkeypatch, "[[2020, 2021]]")
        with TestClient(app) as c:
            # the note names the company so it reads as specific to it, not a
            # general statement that could be misread as applying to another one
            boss = c.get("/dashboard/explications", auth=("boss", "pw"))
            assert boss.status_code == 200
            assert self._NOTE in boss.text
            assert "Beta SRL having been incorporated at the end of 2020" in boss.text

    def test_note_absent_without_group(self, tmp_path, monkeypatch):
        # No pnl_year_groups -> the note must not appear
        app = self._app(tmp_path, monkeypatch, None)
        with TestClient(app) as c:
            boss = c.get("/dashboard/explications", auth=("boss", "pw"))
            assert boss.status_code == 200
            assert self._NOTE not in boss.text


class TestSanityBankOpeningBalance:
    """Verify bank opening balance computation for non-base years."""

    @pytest.fixture
    def sanity_app(self, tmp_path, monkeypatch):
        """App with bank transactions across 2021 and 2022."""
        db_file = tmp_path / "sanity_test.db"
        import json

        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        # Register bank account
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00TEST', 'EUR', '550', 'Test Bank')"
        )

        # Base opening for 2021: 1000.00
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES (?, ?)",
            ("bank_opening_2021", json.dumps({"BE00TEST": "1000.00"})),
        )

        # 2021 transactions: +500, -200 => net +300
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, "
            "currency, import_batch) VALUES "
            "(1, 'BE00TEST', '2021-03-01', '2021-03-01', "
            "'500.00', 'EUR', 'b1')"
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, "
            "currency, import_batch) VALUES "
            "(2, 'BE00TEST', '2021-06-15', '2021-06-15', "
            "'-200.00', 'EUR', 'b1')"
        )

        # 2022 transactions: +100
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, "
            "currency, import_batch) VALUES "
            "(3, 'BE00TEST', '2022-02-01', '2022-02-01', "
            "'100.00', 'EUR', 'b2')"
        )
        conn.commit()
        conn.close()

        return create_app()

    def test_base_year_uses_stored_opening(self, sanity_app):
        """2021 uses the explicit bank_opening_2021 value."""
        with TestClient(sanity_app) as client:
            resp = client.get("/dashboard/sanity?year=2021")
            assert resp.status_code == 200
            # Opening 1000, net +300, closing 1300
            assert "from XBRL/OUV" in resp.text
            assert "1,300.00" in resp.text or "1 300" in resp.text or "1 300" in resp.text

    def test_subsequent_year_computes_opening(self, sanity_app):
        """2022 opening = 2021 opening (1000) + 2021 net (+300) = 1300."""
        with TestClient(sanity_app) as client:
            resp = client.get("/dashboard/sanity?year=2022")
            assert resp.status_code == 200
            # Opening should be 1300 (computed), not 0
            assert "computed from prior years" in resp.text
            # Closing: 1300 + 100 = 1400
            assert "1,400.00" in resp.text or "1 400" in resp.text or "1 400" in resp.text


class TestSanityBankGlAnchoredOpening:
    """Journal-anchored openings + the Δ vs GL cross-check on the sanity page."""

    @pytest.fixture
    def sanity_gl_app(self, tmp_path, monkeypatch):
        """App with a journal-anchored bank account + a journal-only movement.

        OUV +100 on 550 (dated 2024-01-01), one booked bank tx +40, and one
        OD -15 on the cash account with no bank tx (transit pairing).
        """
        db_file = tmp_path / "sanity_gl_test.db"

        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00TEST', 'EUR', '550', 'Test Bank')"
        )
        # OUV opening entry, dated INSIDE the first fiscal year
        conn.execute(
            "INSERT INTO journal_entries (id, entry_date, journal_code, description) "
            "VALUES (1, '2024-01-01', 'OUV', 'Opening')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '550', '100.00', '0')"
        )
        # One booked bank transaction: +40
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
            "VALUES (1, 'BE00TEST', '2024-02-01', '2024-02-01', '40.00', 'EUR', 'b1')"
        )
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (2, '2024-02-01', 'FIN', 'Booked tx', 1)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (2, '550', '40.00', '0')"
        )
        # Journal-only movement on the cash account (no bank tx): -15
        conn.execute(
            "INSERT INTO journal_entries (id, entry_date, journal_code, description) "
            "VALUES (3, '2024-06-01', 'OD', 'Transit pairing')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (3, '550', '0', '15.00')"
        )
        conn.commit()
        conn.close()

        return create_app()

    def test_journal_anchored_opening_and_gl_delta(self, sanity_gl_app):
        """Opening anchored on the GL; Δ vs GL flags the journal-only movement."""
        with TestClient(sanity_gl_app) as client:
            resp = client.get("/dashboard/sanity?year=2024")
            assert resp.status_code == 200
            # Opening comes from the journal (OUV dated inside the year counts)
            assert "GL incl. opening entry" in resp.text
            # Opening 100, net +40, computed closing 140
            assert "100.00" in resp.text
            assert "140.00" in resp.text
            # GL closing 125 (100 + 40 - 15), delta +15 rendered with warn style
            assert "Δ vs GL" in resp.text
            assert "125.00" in resp.text
            assert "15.00" in resp.text
            assert 'class="amount text-warn"' in resp.text


class TestBankOpeningBalancesHelper:
    """Unit tests for dashboard._bank_opening_balances (journal-anchored)."""

    @pytest.fixture
    def conn(self):
        conn = sqlite3.connect(":memory:", detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        apply_schema(conn)
        yield conn
        conn.close()

    @staticmethod
    def _register(conn, iban, ccy, code):
        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, 'asset')",
            (code, f"Bank {code}"),
        )
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) VALUES (?, ?, ?, ?)",
            (iban, ccy, code, f"Bank {iban} {ccy}"),
        )

    @staticmethod
    def _entry(conn, date, journal_code, account, amount):
        """Post a single-line movement on the cash account."""
        cur = conn.execute(
            "INSERT INTO journal_entries (entry_date, journal_code, description) "
            "VALUES (?, ?, 'test')",
            (date, journal_code),
        )
        amt = Decimal(amount)
        debit, credit = (str(amt), "0") if amt >= 0 else ("0", str(-amt))
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (?, ?, ?, ?)",
            (cur.lastrowid, account, debit, credit),
        )

    def test_opening_is_ouv_plus_prior_year_movements(self, conn):
        """Opening = OUV (whatever its date) + all pre-year journal movements."""
        self._register(conn, "BE26TEST", "EUR", "550500")
        self._entry(conn, "2024-01-01", "OUV", "550500", "300.00")
        self._entry(conn, "2025-03-01", "FIN", "550500", "100.00")
        self._entry(conn, "2025-08-01", "FIN", "550500", "-25.50")
        self._entry(conn, "2026-02-01", "FIN", "550500", "10.00")  # in-year: closing only

        opening, gl_closing, source = _bank_opening_balances(conn, 2026)
        assert opening[("BE26TEST", "EUR")] == Decimal("374.50")
        assert gl_closing[("BE26TEST", "EUR")] == Decimal("384.50")
        assert source == "GL incl. opening entry"

    def test_fx_account_carries_native_nominal(self, conn):
        """55x FX journal lines carry the native nominal — currency-correct rows."""
        self._register(conn, "IBANFIRSTTEST", "CHF", "550801")
        self._entry(conn, "2024-01-01", "OUV", "550801", "1500.00")

        opening, gl_closing, _source = _bank_opening_balances(conn, 2026)
        assert opening[("IBANFIRSTTEST", "CHF")] == Decimal("1500.00")
        assert gl_closing[("IBANFIRSTTEST", "CHF")] == Decimal("1500.00")

    def test_ouv_dated_inside_requested_year_counts(self, conn):
        """The OUV entry counts toward the opening even dated inside the year."""
        self._register(conn, "BE26TEST", "EUR", "550500")
        self._entry(conn, "2024-01-01", "OUV", "550500", "300.00")
        self._entry(conn, "2024-03-01", "FIN", "550500", "50.00")

        opening, gl_closing, source = _bank_opening_balances(conn, 2024)
        assert opening[("BE26TEST", "EUR")] == Decimal("300.00")
        assert gl_closing[("BE26TEST", "EUR")] == Decimal("350.00")
        assert source == "GL incl. opening entry"

    def test_seed_fallback_when_no_journal_lines(self, conn):
        """Without journal lines the legacy seed chain applies; no GL closing."""
        import json

        self._register(conn, "BE00TEST", "EUR", "550")
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES (?, ?)",
            ("bank_opening_2021", json.dumps({"BE00TEST": "1000.00"})),
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
            "VALUES (1, 'BE00TEST', '2021-03-01', '2021-03-01', '500.00', 'EUR', 'b1')"
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
            "VALUES (2, 'BE00TEST', '2021-06-15', '2021-06-15', '-200.00', 'EUR', 'b1')"
        )

        opening, gl_closing, source = _bank_opening_balances(conn, 2022)
        assert opening[("BE00TEST", "EUR")] == Decimal("1300.00")
        assert gl_closing == {}
        assert source == "computed from prior years"

        opening, gl_closing, source = _bank_opening_balances(conn, 2021)
        assert opening[("BE00TEST", "EUR")] == Decimal("1000.00")
        assert gl_closing == {}
        assert source == "from XBRL/OUV"

    def test_gl_closing_reveals_journal_only_movement(self, conn):
        """GL closing includes journal-only movements the bank txs don't carry."""
        self._register(conn, "BE00TEST", "EUR", "550")
        self._entry(conn, "2024-01-01", "OUV", "550", "100.00")
        self._entry(conn, "2024-02-01", "FIN", "550", "40.00")  # booked bank tx
        self._entry(conn, "2024-06-01", "OD", "550", "-15.00")  # journal-only
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
            "VALUES (1, 'BE00TEST', '2024-02-01', '2024-02-01', '40.00', 'EUR', 'b1')"
        )

        opening, gl_closing, _source = _bank_opening_balances(conn, 2024)
        assert opening[("BE00TEST", "EUR")] == Decimal("100.00")
        assert gl_closing[("BE00TEST", "EUR")] == Decimal("125.00")
        # Computed closing (opening + bank net) = 140.00 → Δ vs GL = +15.00
        computed_closing = opening[("BE00TEST", "EUR")] + Decimal("40.00")
        assert computed_closing - gl_closing[("BE00TEST", "EUR")] == Decimal("15.00")

    def test_seed_never_added_on_top_of_journal_opening(self, conn):
        """A journal-anchored account ignores the seed — no double-counting."""
        import json

        self._register(conn, "BE00TEST", "EUR", "550")
        self._entry(conn, "2024-01-01", "OUV", "550", "100.00")
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES (?, ?)",
            ("bank_opening_2024", json.dumps({"BE00TEST": "100.00", "BE99OTHER": "7.77"})),
        )

        opening, _gl_closing, source = _bank_opening_balances(conn, 2024)
        assert opening[("BE00TEST", "EUR")] == Decimal("100.00")  # journal, not 200
        assert opening[("BE99OTHER", "EUR")] == Decimal("7.77")  # seed for unmapped
        assert source == "GL incl. opening entry"


class TestBankTransactionNotes:
    """Verify bank transaction notes history feature."""

    def test_bank_detail_shows_empty_notes(self, notes_client):
        """Bank detail page renders with no notes."""
        resp = notes_client.get("/dashboard/bank/1?year=2025")
        assert resp.status_code == 200
        assert "Notes" in resp.text
        assert "Add a note" in resp.text or "notes-field" in resp.text

    def test_add_note(self, notes_client):
        """Adding a note returns the saved note with metadata."""
        resp = notes_client.put(
            "/dashboard/bank/1/notes",
            json={"notes": "Test comment"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["comment"] == "Test comment"
        assert data["username"] == "system"
        assert "created_at" in data
        assert "id" in data

    def test_add_multiple_notes_appear_in_history(self, notes_client):
        """Multiple notes appear on the bank detail page."""
        notes_client.put(
            "/dashboard/bank/1/notes",
            json={"notes": "First comment"},
        )
        notes_client.put(
            "/dashboard/bank/1/notes",
            json={"notes": "Second comment"},
        )
        resp = notes_client.get("/dashboard/bank/1?year=2025")
        assert resp.status_code == 200
        assert "First comment" in resp.text
        assert "Second comment" in resp.text

    def test_empty_note_rejected(self, notes_client):
        """Empty notes are not saved."""
        resp = notes_client.put(
            "/dashboard/bank/1/notes",
            json={"notes": "   "},
        )
        assert resp.status_code in (400, 200)
        if resp.status_code == 200:
            data = resp.json()
            assert "error" in data

    @pytest.mark.parametrize(
        "comment",
        [
            "Téléphonie mobile — février",
            "Café résumé naïve",
            "Ça c'est la première facture",
            "Ñoño España",
            "Böse Überraschung für Müller",
            "Привет — частичный возврат",
            "àáâãäåæçèéêëìíîïðñòóôõöøùúûüýþÿ",
            'O\'Reilly & Sons "quoted"',
            "€100 × 5 = €500",
        ],
        ids=lambda c: c[:30],
    )
    def test_accented_characters_round_trip(self, notes_client, comment):
        """Notes with accented/special characters survive the full round trip."""
        resp = notes_client.put(
            "/dashboard/bank/1/notes",
            json={"notes": comment},
        )
        assert resp.status_code == 200
        assert resp.json()["comment"] == comment

        page = notes_client.get("/dashboard/bank/1?year=2025")
        assert page.status_code == 200
        from markupsafe import escape

        assert str(escape(comment)) in page.text

    def test_html_in_note_is_escaped(self, notes_client):
        """HTML tags in notes are escaped, not rendered as markup."""
        xss = '<script>alert("xss")</script>'
        resp = notes_client.put(
            "/dashboard/bank/1/notes",
            json={"notes": xss},
        )
        assert resp.status_code == 200
        assert resp.json()["comment"] == xss

        page = notes_client.get("/dashboard/bank/1?year=2025")
        assert page.status_code == 200
        assert xss not in page.text
        assert "&lt;script&gt;" in page.text

    def test_note_on_nonexistent_tx(self, notes_client):
        """Adding a note to a non-existent transaction returns an error."""
        resp = notes_client.put(
            "/dashboard/bank/999/notes",
            json={"notes": "Should fail"},
        )
        assert resp.status_code in (400, 404, 500)


class TestBankDetailAccountDropdown:
    """The account-attribution dropdown must be populated for every role."""

    def test_normal_user_sees_account_options(self, notes_client, monkeypatch):
        """Normal (user-role) accounts get the full accounts list in the dropdown."""
        monkeypatch.setattr("komptine.auth.is_superuser", lambda _user: False)
        resp = notes_client.get("/dashboard/bank/1?year=2025")
        assert resp.status_code == 200
        # The superuser-only Lock checkbox is absent, proving the role took effect
        assert 'id="rebook-lock-cb"' not in resp.text
        # A seeded PCMN expense account must appear as a selectable option
        assert 'option value="611"' in resp.text

    def test_superuser_sees_account_options(self, notes_client):
        resp = notes_client.get("/dashboard/bank/1?year=2025")
        assert resp.status_code == 200
        assert 'option value="611"' in resp.text


class TestAttributionAuditRebookAlert:
    """The « Rebook → … » button of the bank page's attribution audit.

    Its alert counted ``data.results``, a field ``POST /bank/bulk-rebook`` does
    not answer, so it said « Rebooked 0 transactions. » after every rebook.
    """

    @pytest.fixture
    def rebook_client(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "rebook_alert.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)
        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        entity = conn.execute("INSERT INTO entities (name) VALUES ('Beta BV')").lastrowid
        for tx_id, day in ((80, "2024-06-03"), (81, "2024-07-03")):
            conn.execute(
                "INSERT INTO bank_transactions (id, bank_account, account_code, tx_date, "
                " booking_date, amount, currency, counterparty_name, import_batch, entity_id) "
                "VALUES (?, 'BE123', '550', ?, ?, '-40.00', 'EUR', 'Beta BV', 'test', ?)",
                (tx_id, day, day, entity),
            )
            create_journal_entry(
                conn,
                day,
                "FIN",
                "Bank: Beta BV",
                [
                    JournalEntryLine("613", Decimal("40"), Decimal("0")),
                    JournalEntryLine("550", Decimal("0"), Decimal("40")),
                ],
                bank_transaction_id=tx_id,
            )
        conn.commit()
        conn.close()
        with TestClient(create_app()) as c:
            yield c, entity

    def test_the_alert_reads_the_count_the_endpoint_answers(self, rebook_client):
        client, entity = rebook_client
        bank_page = (
            Path(__file__).resolve().parents[1] / "src" / "komptine" / "templates" / "bank.html"
        ).read_text(encoding="utf-8")
        start = bank_page.index("function auditRebook(")
        handler = bank_page[start : bank_page.index("\nfunction ", start)]
        read = set(re.findall(r"\bdata\.(\w+)", handler))

        # The request auditRebook sends.
        resp = client.post(
            "/bank/bulk-rebook",
            json={"source_account": "613", "target_account": "6130", "entity_id": entity},
        )
        assert resp.status_code == 200, resp.text
        answer = resp.json()
        assert answer["rebooked"] == 2
        assert read, "auditRebook reads the answer"
        assert read <= set(answer), (
            f"auditRebook reads {sorted(read)}, the endpoint answers {sorted(answer)}"
        )


class TestDashboardPages:
    """Verify all dashboard pages render successfully."""

    def test_index_renders_overview(self, client):
        resp = client.get("/dashboard/", follow_redirects=False)
        assert resp.status_code == 200
        assert "Overview" in resp.text

    def test_overview_of_empty_books_says_where_to_start(self, client):
        """Nothing imported for the year is not « all clear »."""
        resp = client.get("/dashboard/?year=2025")
        assert resp.status_code == 200
        assert "Nothing recorded for 2025 yet" in resp.text
        assert "Everything looks up to date" not in resp.text

    def test_overview_with_a_bank_line_lists_its_work(self, notes_client):
        registered = notes_client.post(
            "/bank/accounts", json={"iban": "BE123", "currency": "EUR", "label": "Current"}
        )
        assert registered.status_code == 200, registered.text
        resp = notes_client.get("/dashboard/?year=2025")
        assert resp.status_code == 200
        assert "Nothing recorded for 2025 yet" not in resp.text
        assert "1 bank transaction still needs a category" in resp.text

    def test_overview_does_not_hide_an_error(self, seeded_app, monkeypatch):
        """A failing figure is a 500, as on the page it comes from, never a blank panel."""

        def broken(*args, **kwargs):
            raise ValueError("broken on purpose")

        monkeypatch.setattr("komptine.doctor.diagnose", broken)
        with TestClient(seeded_app, raise_server_exceptions=False) as c:
            assert c.get("/dashboard/?year=2025").status_code == 500

    def test_guide_numbers_its_steps_once(self, client):
        resp = client.get("/dashboard/explications")
        assert resp.status_code == 200
        assert "<strong>Upload your invoices and receipts</strong>" in resp.text
        assert "<strong>1." not in resp.text

    def test_balance_sheet(self, client):
        resp = client.get("/dashboard/balance-sheet?year=2025")
        assert resp.status_code == 200
        assert "Balance Sheet" in resp.text
        assert "komptine" in resp.text

    def test_pnl(self, client):
        resp = client.get("/dashboard/pnl?year=2025")
        assert resp.status_code == 200
        assert "Income Statement" in resp.text

    def test_documents(self, client):
        resp = client.get("/dashboard/documents?year=2025")
        assert resp.status_code == 200
        assert "Documents" in resp.text

    def test_documents_default_filter_is_all(self, client):
        resp = client.get("/dashboard/documents?year=2025")
        assert resp.status_code == 200
        # Filtering is client-side (bank-style pills); the page opens on "All"
        # (every pill in its neutral 'both' state), not on a pre-applied filter.
        assert "{status: 'both', type: 'both', dupes: 'both'}" in resp.text
        assert "{status: 'unmatched'" not in resp.text

    def test_documents_has_bank_style_pills(self, client):
        resp = client.get("/dashboard/documents?year=2025")
        assert resp.status_code == 200
        for pill_id in ("filter-reset", "filter-status", "filter-type", "filter-dupes"):
            assert f'id="{pill_id}"' in resp.text
        assert "cycleTriState" in resp.text

    def test_documents_filter_unmatched(self, client):
        resp = client.get("/dashboard/documents?year=2025&filter=unmatched")
        assert resp.status_code == 200

    def test_documents_filter_purchase(self, client):
        resp = client.get("/dashboard/documents?year=2025&filter=purchase")
        assert resp.status_code == 200

    def test_ledger(self, client):
        resp = client.get("/dashboard/ledger/100?year=2025")
        assert resp.status_code == 200
        assert "Ledger" in resp.text

    def test_ledger_pnl_account_has_no_opening_balance(self, seeded_app, monkeypatch):
        """A result account opens each exercise at zero — never a prior-year carry.

        Class 6/7 balances are appropriated to equity at close, and the running
        balance column adds the opening to every row, so carrying prior years in
        made the page's closing figure disagree with the year's trial balance,
        P&L, ledger index and .xlsx export (all period-scoped). The balance-sheet
        account in the same DB must keep its opening.
        """
        from komptine.db import get_connection
        from komptine.journal import JournalEntryLine, create_journal_entry

        conn = get_connection()
        for year in (2024, 2025):
            create_journal_entry(
                conn,
                f"{year}-03-15",
                "ACH",
                "Maintenance",
                [
                    JournalEntryLine("611", Decimal("100"), Decimal("0")),
                    JournalEntryLine("440", Decimal("0"), Decimal("100")),
                ],
            )
        conn.commit()
        conn.close()

        with TestClient(seeded_app) as client:
            pnl = client.get("/dashboard/ledger/611?year=2025")
            assert pnl.status_code == 200
            assert "Opening balance" not in pnl.text
            assert "Prior year entries" not in pnl.text
            # The year's own movement is all the page shows.
            assert "100.00" in pnl.text

            bs = client.get("/dashboard/ledger/440?year=2025")
            assert bs.status_code == 200
            assert "Opening balance" in bs.text
            assert "Prior year entries" in bs.text

    def test_year_selector_present(self, client):
        resp = client.get("/dashboard/balance-sheet?year=2025")
        assert "year-select" in resp.text or "nav-year" in resp.text
        assert "2025" in resp.text

    def test_static_css(self, client):
        resp = client.get("/static/style.css")
        assert resp.status_code == 200
        assert "komptine" in resp.text

    def test_the_feedback_page_says_where_the_text_goes(self, client):
        page = client.get("/dashboard/feedback")
        assert page.status_code == 200
        assert "private GitHub repository" in page.text

    def test_the_fonts_are_served_from_here(self, client):
        css = client.get("/static/fonts/fonts.css")
        assert css.status_code == 200
        font = client.get("/static/fonts/inter-latin.woff2")
        assert font.status_code == 200
        assert font.content[:4] == b"wOF2"

    def test_navigation_links(self, client):
        resp = client.get("/dashboard/balance-sheet?year=2025")
        assert "/dashboard/pnl" in resp.text
        assert "/dashboard/documents" in resp.text


class TestBankSearchAndAllYearsLimit:
    """Verify bifurcated search: client-side for year, server-side for all years."""

    @pytest.fixture
    def bank_app(self, tmp_path, monkeypatch):
        """App with 60+ bank transactions across multiple years for limit testing."""
        db_file = tmp_path / "bank_search_test.db"

        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00TEST', 'EUR', '550', 'Test Bank')"
        )

        for i in range(1, 91):
            year = 2024 if i <= 60 else 2025
            month = ((i - 1) % 12) + 1
            day = min(((i - 1) % 28) + 1, 28)
            name = f"COUNTERPARTY_{i:03d}"
            if i == 62:
                name = "UNIQUE_SUPPLIER_XYZ"
            conn.execute(
                "INSERT INTO bank_transactions "
                "(id, bank_account, tx_date, booking_date, amount, currency, "
                "counterparty_name, free_comm, import_batch) VALUES "
                "(?, 'BE00TEST', ?, ?, ?, 'EUR', ?, ?, 'batch1')",
                (
                    i,
                    f"{year}-{month:02d}-{day:02d}",
                    f"{year}-{month:02d}-{day:02d}",
                    f"{100 + i}.00",
                    name,
                    f"Payment ref {i:03d}",
                ),
            )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def bank_client(self, bank_app):
        """Provide a TestClient with bank transactions."""
        with TestClient(bank_app) as c:
            yield c

    def test_specific_year_under_page_size(self, bank_client):
        """Year with fewer than 50 txs renders all without pagination info."""
        resp = bank_client.get("/dashboard/bank?year=2025")
        assert resp.status_code == 200
        assert "COUNTERPARTY_061" in resp.text
        assert "COUNTERPARTY_090" in resp.text
        assert (
            'id="search-info" style="padding: 0 32px 8px; font-size: 13px; '
            'color: var(--ink-3); display: none"' in resp.text
        )

    def test_specific_year_paginates_over_50(self, bank_client):
        """Year with >50 txs only renders first 50 and shows pagination info."""
        resp = bank_client.get("/dashboard/bank?year=2024")
        assert resp.status_code == 200
        assert "COUNTERPARTY_001" in resp.text
        assert "Showing 50 of 60" in resp.text
        assert "COUNTERPARTY_060" not in resp.text

    def test_page_endpoint_returns_json(self, bank_client):
        """The page endpoint returns a slice of bank transactions as JSON."""
        resp = bank_client.get("/dashboard/bank/page?year=2024&offset=0&limit=10")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["rows"]) == 10
        assert data["rows"][0]["id"] == 1
        assert data["total"] == 60

    def test_page_endpoint_offset(self, bank_client):
        """Offset skips the first N transactions."""
        first = bank_client.get("/dashboard/bank/page?year=2024&offset=0&limit=10").json()["rows"]
        second = bank_client.get("/dashboard/bank/page?year=2024&offset=10&limit=5").json()["rows"]
        assert len(second) == 5
        first_ids = {d["id"] for d in first}
        second_ids = {d["id"] for d in second}
        assert first_ids.isdisjoint(second_ids)

    def test_page_endpoint_iban_filter(self, bank_client):
        """Page endpoint filters by IBAN when provided."""
        resp = bank_client.get("/dashboard/bank/page?year=2024&offset=0&limit=10&iban=BE00TEST")
        data = resp.json()
        assert data["total"] == 60
        assert len(data["rows"]) == 10
        assert all(r["bank_account"] == "BE00TEST" for r in data["rows"])

        resp2 = bank_client.get("/dashboard/bank/page?year=2024&offset=0&limit=10&iban=NONEXISTENT")
        data2 = resp2.json()
        assert data2["total"] == 0
        assert len(data2["rows"]) == 0

    def test_page_endpoint_all_years_empty(self, bank_client):
        """Page endpoint returns empty for year=all (not supported)."""
        resp = bank_client.get("/dashboard/bank/page?year=all&offset=0&limit=10")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_page_endpoint_returns_all_fields(self, bank_client):
        """Page results include all fields needed for JS rendering."""
        resp = bank_client.get("/dashboard/bank/page?year=2024&offset=0&limit=1")
        data = resp.json()
        tx = data["rows"][0]
        required_fields = [
            "id",
            "tx_date",
            "booking_date",
            "amount",
            "currency",
            "bank_account",
            "bank",
            "entity_id",
            "counterparty_name",
            "counterparty_account",
            "structured_comm",
            "free_comm",
            "bank_ref",
            "doc_status",
            "account_locked",
            "target_code",
            "target_label",
            "alloc_count",
        ]
        for field in required_fields:
            assert field in tx, f"Missing field: {field}"

    def test_all_years_truncates_to_50(self, bank_client):
        """When all years is selected, only the 50 most recent are rendered."""
        resp = bank_client.get("/dashboard/bank?year=all")
        assert resp.status_code == 200
        assert "search-info" in resp.text
        assert "Showing 50 most recent of 90" in resp.text
        assert "COUNTERPARTY_090" in resp.text
        assert "COUNTERPARTY_001" not in resp.text

    def test_all_years_stats_reflect_full_dataset(self, bank_client):
        """Stats in all-years mode reflect all transactions, not just the 50 shown."""
        resp = bank_client.get("/dashboard/bank?year=all")
        assert resp.status_code == 200
        assert ">90<" in resp.text or "90" in resp.text

    def test_search_endpoint_returns_json(self, bank_client):
        """The search endpoint returns JSON results."""
        resp = bank_client.get("/dashboard/bank/search?q=UNIQUE_SUPPLIER")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["counterparty_name"] == "UNIQUE_SUPPLIER_XYZ"
        assert data[0]["id"] == 62

    def test_search_endpoint_empty_query(self, bank_client):
        """Empty search query returns empty array."""
        resp = bank_client.get("/dashboard/bank/search?q=")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_search_endpoint_amount(self, bank_client):
        """Search by amount substring."""
        resp = bank_client.get("/dashboard/bank/search?q=162")
        assert resp.status_code == 200
        data = resp.json()
        found_ids = [d["id"] for d in data]
        assert 62 in found_ids

    def test_search_endpoint_free_comm(self, bank_client):
        """Search by free communication field."""
        resp = bank_client.get("/dashboard/bank/search?q=ref+062")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["id"] == 62

    def test_search_endpoint_case_insensitive(self, bank_client):
        """Search is case-insensitive."""
        resp = bank_client.get("/dashboard/bank/search?q=unique_supplier")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1

    def test_search_respects_filter(self, bank_client):
        """Search with incoming filter excludes negative amounts."""
        resp = bank_client.get("/dashboard/bank/search?q=COUNTERPARTY&filter=outgoing")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 0

    def test_search_returns_all_fields(self, bank_client):
        """Search results include all fields needed for JS rendering."""
        resp = bank_client.get("/dashboard/bank/search?q=UNIQUE_SUPPLIER")
        data = resp.json()
        tx = data[0]
        required_fields = [
            "id",
            "tx_date",
            "booking_date",
            "amount",
            "currency",
            "bank_account",
            "bank",
            "entity_id",
            "counterparty_name",
            "counterparty_account",
            "structured_comm",
            "free_comm",
            "bank_ref",
            "doc_status",
            "account_locked",
            "target_code",
            "target_label",
            "alloc_count",
        ]
        for field in required_fields:
            assert field in tx, f"Missing field: {field}"


class TestBankDocExemptStatus:
    """580 (internal transfers) and other doc-exempt accounts show N/A, not Undocumented."""

    @pytest.fixture
    def exempt_app(self, tmp_path, monkeypatch):
        """App with a bank tx booked to doc-exempt account 580."""
        db_file = tmp_path / "doc_exempt_test.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type, doc_required) "
            "VALUES ('5500', 'Main bank', 'asset', 0)"
        )
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00MAIN', 'EUR', '5500', 'Main')"
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) VALUES "
            "(1, 'BE00MAIN', '2025-03-01', '2025-03-01', '-500.00', 'EUR', "
            "'SELF TRANSFER', 'batch1')"
        )
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (1, '2025-03-01', 'FIN', 'Internal transfer', 1)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '580', '500.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '5500', '0.00', '500.00')"
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def exempt_client(self, exempt_app):
        with TestClient(exempt_app) as c:
            yield c

    def test_bank_list_shows_na_for_580(self, exempt_client):
        """Bank list page marks 580 transactions as N/A, not Undocumented."""
        resp = exempt_client.get("/dashboard/bank?year=2025")
        assert resp.status_code == 200
        assert "status-tag-na" in resp.text
        assert "status-tag-undocumented" not in resp.text

    def test_bank_detail_shows_na_for_580(self, exempt_client):
        """Bank detail page marks 580 transactions as N/A, not Undocumented."""
        resp = exempt_client.get("/dashboard/bank/1?year=2025")
        assert resp.status_code == 200
        assert "status-tag-na" in resp.text
        assert "status-tag-undocumented" not in resp.text

    def test_api_returns_na_doc_status_for_580(self, exempt_client):
        """API GET /bank/transactions/{id} returns doc_status=N/A for 580."""
        resp = exempt_client.get("/bank/transactions/1")
        assert resp.status_code == 200
        data = resp.json()
        assert data["doc_status"] == "N/A"

    def test_api_list_returns_na_doc_status_for_580(self, exempt_client):
        """API GET /bank/transactions returns doc_status=N/A for 580 entries."""
        resp = exempt_client.get("/bank/transactions?from=2025-01-01&to=2025-12-31")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["doc_status"] == "N/A"


class TestBankStaffCost62Status:
    """Class 62 staff-cost transactions show N/A (documented via wage redistribution)."""

    @pytest.fixture
    def staff_app(self, tmp_path, monkeypatch):
        """App with an undocumented bank tx booked to a doc-requiring 62 account (620)."""
        db_file = tmp_path / "staff_cost_test.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        # 620 defaults to doc_required = 1 (class 6); prove the N/A comes from
        # the code-prefix rule, not an account-level exemption.
        row = conn.execute("SELECT doc_required FROM accounts WHERE code = '620'").fetchone()
        assert row["doc_required"] == 1

        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type, doc_required) "
            "VALUES ('5500', 'Main bank', 'asset', 0)"
        )
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00MAIN', 'EUR', '5500', 'Main')"
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) VALUES "
            "(1, 'BE00MAIN', '2025-03-01', '2025-03-01', '-2500.00', 'EUR', "
            "'NET WAGES', 'batch1')"
        )
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (1, '2025-03-01', 'FIN', 'Net wages payment', 1)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '620', '2500.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '5500', '0.00', '2500.00')"
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def staff_client(self, staff_app):
        with TestClient(staff_app) as c:
            yield c

    def test_bank_list_shows_na_for_62(self, staff_client):
        """Bank list page marks 62 transactions as N/A, not Undocumented."""
        resp = staff_client.get("/dashboard/bank?year=2025")
        assert resp.status_code == 200
        assert "status-tag-na" in resp.text
        assert "status-tag-undocumented" not in resp.text

    def test_api_returns_na_doc_status_for_62(self, staff_client):
        """API GET /bank/transactions/{id} returns doc_status=N/A for 62."""
        resp = staff_client.get("/bank/transactions/1")
        assert resp.status_code == 200
        assert resp.json()["doc_status"] == "N/A"

    def test_api_list_returns_na_doc_status_for_62(self, staff_client):
        """API GET /bank/transactions returns doc_status=N/A for 62 entries."""
        resp = staff_client.get("/bank/transactions?from=2025-01-01&to=2025-12-31")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["doc_status"] == "N/A"

    def test_coverage_lists_62_in_na_registry(self, staff_client):
        """Coverage page N/A registry includes the 62 staff-cost account."""
        resp = staff_client.get("/dashboard/coverage?year=2025")
        assert resp.status_code == 200
        assert "620" in resp.text


class TestBankDocNotRequiredFlag:
    """Per-transaction 'no documentation required' override marks a tx as N/A."""

    @pytest.fixture
    def flag_app(self, tmp_path, monkeypatch):
        """App with an undocumented bank tx booked to a doc-requiring account (610)."""
        db_file = tmp_path / "doc_not_required_test.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type, doc_required) "
            "VALUES ('5500', 'Main bank', 'asset', 0)"
        )
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00MAIN', 'EUR', '5500', 'Main')"
        )
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) VALUES "
            "(1, 'BE00MAIN', '2025-03-01', '2025-03-01', '-500.00', 'EUR', "
            "'SOME SUPPLIER', 'batch1')"
        )
        # Booked to 610 (services — doc_required = 1) with no allocation -> Undocumented.
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (1, '2025-03-01', 'FIN', 'Services', 1)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '610', '500.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '5500', '0.00', '500.00')"
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def flag_client(self, flag_app):
        with TestClient(flag_app) as c:
            yield c

    def test_starts_undocumented(self, flag_client):
        """Before toggling, the tx is Undocumented (610 requires a document)."""
        resp = flag_client.get("/bank/transactions/1")
        assert resp.status_code == 200
        assert resp.json()["doc_status"] == "Undocumented"

    def test_toggle_sets_na_then_clears(self, flag_client):
        """Setting the flag makes the doc status N/A; clearing it, Undocumented again."""
        resp = flag_client.put(
            "/dashboard/bank/1/toggle-doc-na",
            json={"doc_not_required": True, "reason": "cash withdrawal, no receipt exists"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"doc_not_required": True, "changed": True}

        resp = flag_client.get("/bank/transactions/1")
        assert resp.json()["doc_status"] == "N/A"

        # Detail page shows the N/A badge and a checked checkbox.
        resp = flag_client.get("/dashboard/bank/1?year=2025")
        assert resp.status_code == 200
        assert "status-tag-na" in resp.text
        assert 'id="doc-na-cb"' in resp.text
        assert "checked" in resp.text

        # Clear it.
        resp = flag_client.put(
            "/dashboard/bank/1/toggle-doc-na",
            json={"doc_not_required": False, "reason": "the invoice turned up"},
        )
        assert resp.json() == {"doc_not_required": False, "changed": True}
        resp = flag_client.get("/bank/transactions/1")
        assert resp.json()["doc_status"] == "Undocumented"

    def test_the_same_value_twice_never_clears_the_flag(self, flag_client):
        """The route sets the value it is given: a repeated call is no toggle."""
        body = {"doc_not_required": True, "reason": "bank fee, statement is the piece"}
        first = flag_client.put("/dashboard/bank/1/toggle-doc-na", json=body)
        again = flag_client.put("/dashboard/bank/1/toggle-doc-na", json=body)
        assert first.json() == {"doc_not_required": True, "changed": True}
        assert again.json() == {"doc_not_required": True, "changed": False}
        assert flag_client.get("/bank/transactions/1").json()["doc_status"] == "N/A"
        audit = flag_client.get("/audit-log/bank_transaction/1").json()
        assert sum("doc_not_required" in (e.get("changes") or {}) for e in audit) == 1

    @pytest.mark.parametrize("value", [{}, {"doc_not_required": "true"}, {"doc_not_required": 1}])
    def test_a_call_without_the_value_is_refused(self, flag_client, value):
        body = {"reason": "bank fee", **value}
        resp = flag_client.put("/dashboard/bank/1/toggle-doc-na", json=body)
        assert resp.status_code == 400
        assert "doc_not_required" in resp.json()["error"]
        assert flag_client.get("/bank/transactions/1").json()["doc_status"] == "Undocumented"

    def test_toggle_unknown_tx_errors(self, flag_client):
        """Setting the flag on a non-existent transaction returns an error."""
        resp = flag_client.put(
            "/dashboard/bank/999/toggle-doc-na", json={"doc_not_required": True, "reason": "n/a"}
        )
        assert resp.status_code == 400
        assert "Bank transaction 999 not found" in resp.json()["detail"]

    def test_toggle_without_reason_is_refused(self, flag_client):
        """No reason, no flag: the registry must never show a placeholder."""
        for body in ({}, {"reason": "   "}):
            resp = flag_client.put("/dashboard/bank/1/toggle-doc-na", json=body)
            assert resp.status_code == 400
            assert "reason" in resp.json()["error"].lower()

        # Missing body entirely (a call with no payload) is refused too.
        resp = flag_client.put("/dashboard/bank/1/toggle-doc-na")
        assert resp.status_code == 400

        # The flag never moved.
        resp = flag_client.get("/bank/transactions/1")
        assert resp.json()["doc_status"] == "Undocumented"

    def test_toggle_records_the_stated_reason(self, flag_client):
        """The audit entry carries the caller's own words, not boilerplate."""
        resp = flag_client.put(
            "/dashboard/bank/1/toggle-doc-na",
            json={"doc_not_required": True, "reason": "bank charge, statement is the piece"},
        )
        assert resp.status_code == 200
        audit = flag_client.get("/audit-log/bank_transaction/1").json()
        reasons = [
            (e.get("changes") or {})["reason"]["new"]
            for e in audit
            if "doc_not_required" in (e.get("changes") or {})
        ]
        assert reasons == ["bank charge, statement is the piece"]


class TestBalanceSheetDocExempt:
    """Balance sheet accounts (classes 1-5) are doc-exempt."""

    @pytest.fixture
    def bs_app(self, tmp_path, monkeypatch):
        """App with bank txs booked to BS accounts (440, 451) and P&L (6100)."""
        db_file = tmp_path / "bs_exempt_test.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type, doc_required) "
            "VALUES ('5500', 'Main bank', 'asset', 0)"
        )
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00MAIN', 'EUR', '5500', 'Main')"
        )

        # TX 1: booked to 440 (Fournisseurs) — balance sheet, should be N/A
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) VALUES "
            "(1, 'BE00MAIN', '2025-03-01', '2025-03-01', '-1000.00', 'EUR', "
            "'SUPPLIER PAYMENT', 'batch1')"
        )
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (1, '2025-03-01', 'FIN', 'Supplier payment', 1)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '440', '1000.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (1, '5500', '0.00', '1000.00')"
        )

        # TX 2: booked to 451 (TVA a payer) — balance sheet, should be N/A
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) VALUES "
            "(2, 'BE00MAIN', '2025-04-15', '2025-04-15', '-5000.00', 'EUR', "
            "'TAX PAYMENT', 'batch1')"
        )
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (2, '2025-04-15', 'FIN', 'VAT payment', 2)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (2, '451', '5000.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (2, '5500', '0.00', '5000.00')"
        )

        # TX 3: booked to 610 (expense) — P&L, should be Undocumented
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) VALUES "
            "(3, 'BE00MAIN', '2025-05-01', '2025-05-01', '-200.00', 'EUR', "
            "'OFFICE SUPPLIES', 'batch1')"
        )
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (3, '2025-05-01', 'FIN', 'Office supplies', 3)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (3, '610', '200.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (3, '5500', '0.00', '200.00')"
        )

        # TX 4: booked to 221 (fixed asset) — class 2 needs docs for VAT/net amount
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, "
            "counterparty_name, import_batch) VALUES "
            "(4, 'BE00MAIN', '2025-06-01', '2025-06-01', '-3000.00', 'EUR', "
            "'EQUIPMENT PURCHASE', 'batch1')"
        )
        conn.execute(
            "INSERT INTO journal_entries "
            "(id, entry_date, journal_code, description, bank_transaction_id) "
            "VALUES (4, '2025-06-01', 'FIN', 'Equipment purchase', 4)"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (4, '221', '3000.00', '0.00')"
        )
        conn.execute(
            "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
            "VALUES (4, '5500', '0.00', '3000.00')"
        )

        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def bs_client(self, bs_app):
        with TestClient(bs_app) as c:
            yield c

    def test_440_is_na(self, bs_client):
        """TX booked to 440 (Fournisseurs) gets N/A doc status."""
        resp = bs_client.get("/bank/transactions/1")
        assert resp.status_code == 200
        assert resp.json()["doc_status"] == "N/A"

    def test_451_is_na(self, bs_client):
        """TX booked to 451 (TVA a payer) gets N/A doc status."""
        resp = bs_client.get("/bank/transactions/2")
        assert resp.status_code == 200
        assert resp.json()["doc_status"] == "N/A"

    def test_610_is_undocumented(self, bs_client):
        """TX booked to 610 (expense) still requires documentation."""
        resp = bs_client.get("/bank/transactions/3")
        assert resp.status_code == 200
        assert resp.json()["doc_status"] == "Undocumented"

    def test_221_is_undocumented(self, bs_client):
        """TX booked to 221 (fixed asset, class 2) requires documentation."""
        resp = bs_client.get("/bank/transactions/4")
        assert resp.status_code == 200
        assert resp.json()["doc_status"] == "Undocumented"

    def test_bank_page_excludes_bs_from_coverage(self, bs_client):
        """BS txs are N/A, excluded from documented/undocumented coverage."""
        resp = bs_client.get("/dashboard/bank?year=2025")
        assert resp.status_code == 200
        html = resp.text
        # Two BS txs (440, 451) should be N/A
        assert html.count("status-tag-na") == 2
        # Two txs require docs: 610 (P&L) and 221 (fixed asset)
        assert html.count("status-tag-undocumented") == 2


class TestDocumentsSearch:
    """Verify the documents server-side search: entity= prefix and partial hash."""

    @pytest.fixture
    def docs_app(self, tmp_path, monkeypatch):
        """App with two entities and three documents."""
        db_file = tmp_path / "docs_search_test.db"

        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        # _available_years derives the search range from bank/journal data
        conn.execute(
            "INSERT INTO bank_transactions "
            "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
            "VALUES (1, 'BE123', '2025-01-15', '2025-01-15', '100.00', 'EUR', 'test')"
        )
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (1, 'Telecom Exemple', 'supplier')"
        )
        conn.execute(
            "INSERT INTO entities (id, name, entity_type) VALUES (2, 'Energie Exemple', 'supplier')"
        )
        docs = [
            ("aabbccddeeff00112233445566778899", "Telecom Exemple", "INV-001", "2025-01-10", 1),
            ("ffeeddccbbaa99887766554433221100", "Telecom Exemple", "INV-002", "2025-02-10", 1),
            ("0123456789abcdef0123456789abcdef", "Energie Exemple", "INV-003", "2025-03-10", 2),
        ]
        for doc_id, supplier, number, date, entity_id in docs:
            conn.execute(
                "INSERT INTO documents (id, composite_hash, document_type, "
                "supplier_or_customer, document_number, document_date, "
                "amount_excl_vat, vat_amount, amount_incl_vat, source_file, entity_id) "
                "VALUES (?, ?, 'purchase_invoice', ?, ?, ?, "
                "'100.00', '21.00', '121.00', 'test.csv', ?)",
                (doc_id, "ch_" + doc_id, supplier, number, date, entity_id),
            )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def docs_client(self, docs_app):
        with TestClient(docs_app) as c:
            yield c

    def test_entity_prefix_by_name(self, docs_client):
        resp = docs_client.get("/dashboard/documents/search?q=entity=teleco")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 2
        assert all(d["supplier_or_customer"] == "Telecom Exemple" for d in data)

    def test_entity_prefix_by_id(self, docs_client):
        resp = docs_client.get("/dashboard/documents/search?q=entity=2")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["supplier_or_customer"] == "Energie Exemple"
        assert data[0]["entity_id"] == 2

    def test_partial_hash_search(self, docs_client):
        resp = docs_client.get("/dashboard/documents/search?q=aabbccddee")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["id"] == "aabbccddeeff00112233445566778899"

    def test_plain_search_still_works(self, docs_client):
        resp = docs_client.get("/dashboard/documents/search?q=INV-003")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 1
        assert data[0]["document_number"] == "INV-003"

    def test_documents_page_renders_all_statuses(self, docs_client):
        """The page does not filter server-side; all docs are in the DOM."""
        resp = docs_client.get("/dashboard/documents?year=2025&filter=unmatched")
        assert resp.status_code == 200
        for number in ("INV-001", "INV-002", "INV-003"):
            assert number in resp.text


class TestBalanceSheetPresentation:
    """The rendered balance sheet applies display-time sign normalisation
    (reports.present_balance_sheet): owner current account netted into one
    rubric, result-carried labelled by sign, wrong-side balances reclassified."""

    @pytest.fixture
    def bs_client(self, tmp_path, monkeypatch):
        from decimal import Decimal

        from komptine.accounts import add_account
        from komptine.journal import JournalEntryLine, create_journal_entry

        monkeypatch.setenv("KOMPTINE_AUTH", "0")
        db_file = tmp_path / "bs_present.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        # The dashboard binds get_connection at import; patch it too so the
        # rendered page reads THIS test's seeded DB (not a suite-cached one).
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        # Owner current-account sub-accounts (not in the base PCMN chart).
        add_account(conn, "4890", "Compte courant A", "liability")
        add_account(conn, "4891", "Compte courant B", "liability")

        def je(desc, lines):
            create_journal_entry(
                conn,
                "2025-06-30",
                "OD",
                desc,
                [JournalEntryLine(c, Decimal(d), Decimal(cr)) for c, d, cr in lines],
            )

        # A profitable year → cumulative result-carried is a credit (Bénéfice).
        je("Sale", [("550", "1000", "0"), ("700", "0", "1000")])
        # Owner c/c with mixed signs across the two sub-accounts.
        je("Owner lends (c/c A)", [("550", "400", "0"), ("4890", "0", "400")])
        je("Owner borrows (c/c B)", [("4891", "120", "0"), ("550", "0", "120")])
        # An over-withholding → 453 carries a debit balance (wrong side for a debt).
        je("Précompte overpaid", [("453", "50", "0"), ("550", "0", "50")])
        conn.commit()
        conn.close()

        with TestClient(create_app()) as c:
            yield c

    def test_compte_courant_rubric_and_profit_label(self, bs_client):
        resp = bs_client.get("/dashboard/balance-sheet?year=2025")
        assert resp.status_code == 200
        # Owner current account collapsed into one netted rubric…
        assert "Compte courant associé" in resp.text
        # …and its constituents are not shown as standalone GL lines on
        # the liability side (they appear only as breakdown subrows).
        assert "Compte courant B" in resp.text  # present as a subrow
        # Positive result-carried is labelled as a retained profit, not a loss.
        assert "Bénéfice reporté" in resp.text
        # Sheet still balances after the reclassifications.
        assert "Out of balance" not in resp.text


class TestFixedAssetRename:
    """The inline 'rename asset' control on the fixed-asset register."""

    @pytest.fixture
    def fa_client(self, tmp_path, monkeypatch):
        from decimal import Decimal

        from komptine.fixed_assets import add_asset, get_asset

        db_file = tmp_path / "fa_rename.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        self.asset_id = add_asset(
            conn,
            label="Exemple BV",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2025-06-20",
            acquisition_cost=Decimal("12500"),
            useful_life_years=33,
            depreciation_rate=Decimal("3.0"),
        )
        conn.commit()
        conn.close()
        self._get = get_asset
        self._fake = fake

        with TestClient(create_app()) as c:
            yield c

    def test_rename_updates_label(self, fa_client):
        resp = fa_client.post(
            "/dashboard/fixed-assets/rename",
            data={"asset_id": str(self.asset_id), "label": "Toiture — Exemple BV"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        conn = self._fake()
        try:
            assert self._get(conn, self.asset_id).label == "Toiture — Exemple BV"
        finally:
            conn.close()

    def test_rename_rejects_empty_label(self, fa_client):
        resp = fa_client.post(
            "/dashboard/fixed-assets/rename",
            data={"asset_id": str(self.asset_id), "label": "   "},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "error=" in resp.headers["location"]
        conn = self._fake()
        try:
            assert self._get(conn, self.asset_id).label == "Exemple BV"
        finally:
            conn.close()


class TestFixedAssetsNormalUserReadOnly:
    """A normal ('user') role may *view* the fixed-asset register but never
    write to it: the three POSTs are superuser-only and their forms are not
    rendered."""

    SU = ("boss", "pw")
    CLERK = ("clerk", "pw")

    @pytest.fixture
    def client(self, tmp_path, monkeypatch):
        from decimal import Decimal

        from komptine.auth import hash_password, save_users
        from komptine.fixed_assets import add_asset

        db_file = tmp_path / "fa_readonly.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        save_users(
            {
                "boss": {"password": hash_password("pw"), "role": "superuser"},
                "clerk": {"password": hash_password("pw"), "role": "user"},
            }
        )

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        self.asset_id = add_asset(
            conn,
            label="Exemple BV",
            asset_account="221",
            depreciation_account="6302",
            accumulated_account="2219",
            acquisition_date="2025-06-20",
            acquisition_cost=Decimal("12500"),
            useful_life_years=33,
            depreciation_rate=Decimal("3.0"),
        )
        conn.commit()
        conn.close()
        self._fake = fake

        with TestClient(create_app()) as c:
            yield c

    def test_normal_user_sees_the_register(self, client):
        r = client.get("/dashboard/fixed-assets", params={"year": "2025"}, auth=self.CLERK)
        assert r.status_code == 200
        assert "Exemple BV" in r.text

    def test_normal_user_gets_no_write_controls(self, client):
        r = client.get("/dashboard/fixed-assets", params={"year": "2025"}, auth=self.CLERK)
        assert r.status_code == 200
        for form in (
            "/dashboard/fixed-assets/rename",
            "/dashboard/fixed-assets/deregister",
            "/dashboard/fixed-assets/register",
        ):
            assert form not in r.text

    def test_superuser_keeps_write_controls(self, client):
        r = client.get("/dashboard/fixed-assets", params={"year": "2025"}, auth=self.SU)
        assert r.status_code == 200
        assert "/dashboard/fixed-assets/rename" in r.text

    def test_normal_user_write_posts_are_403(self, client):
        from komptine.fixed_assets import get_asset

        for path, data in (
            ("/dashboard/fixed-assets/rename", {"asset_id": str(self.asset_id), "label": "Hack"}),
            ("/dashboard/fixed-assets/deregister", {"asset_id": str(self.asset_id)}),
            (
                "/dashboard/fixed-assets/register",
                {"bank_transaction_id": "1", "useful_life_years": "5"},
            ),
        ):
            r = client.post(path, data=data, auth=self.CLERK, follow_redirects=False)
            assert r.status_code == 403, path
        conn = self._fake()
        try:
            asset = get_asset(conn, self.asset_id)
            assert asset.label == "Exemple BV"
            assert asset.is_void == 0
        finally:
            conn.close()


class TestSanityAiCheckGating:
    """POST /dashboard/sanity/ai-check: accounting users only, never the fiscaliste."""

    def _app(self, tmp_path, monkeypatch):
        from komptine.auth import hash_password, save_users

        db_file = tmp_path / "aicheck.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Gamma SA')")
        conn.commit()
        conn.close()

        save_users(
            {
                "lawyer": {"password": hash_password("pw"), "role": "fiscaliste"},
                "boss": {"password": hash_password("pw"), "role": "superuser"},
            }
        )
        return create_app()

    def test_fiscaliste_blocked_superuser_reaches_config_check(self, tmp_path, monkeypatch):
        import komptine.ai_review as ai_review

        app = self._app(tmp_path, monkeypatch)
        # Force "not configured" so the allowed path stops deterministically at the config gate.
        monkeypatch.setattr(ai_review, "is_configured", lambda: False)
        with TestClient(app) as c:
            r = c.post(
                "/dashboard/sanity/ai-check",
                data={"year": "2024", "n": "3"},
                auth=("lawyer", "pw"),
            )
            assert r.status_code == 403
            # Superuser passes the role gate and reaches the configuration check.
            r = c.post(
                "/dashboard/sanity/ai-check",
                data={"year": "2024", "n": "3"},
                auth=("boss", "pw"),
            )
            assert r.status_code == 400
            assert "configur" in r.text.lower()


class TestCoveragePage:
    """The standing document-coverage page: tx gaps, doc gaps, N/A registry."""

    @pytest.fixture
    def coverage_app(self, tmp_path, monkeypatch):
        """Seeded app: one undocumented tx, one partial tx+doc, one unmatched doc,
        one doc_not_required tx (with an audited reason), one exempt-account tx,
        and one not_invoice_or_assimilated doc that must stay out of the gaps."""
        db_file = tmp_path / "coverage_test.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)

        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type, doc_required) "
            "VALUES ('5500', 'Main bank', 'asset', 0)"
        )
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) "
            "VALUES ('BE00MAIN', 'EUR', '5500', 'Main')"
        )

        def add_tx(tx_id, date, amount, counterparty, contra, doc_not_required=0):
            conn.execute(
                "INSERT INTO bank_transactions "
                "(id, bank_account, tx_date, booking_date, amount, currency, "
                "counterparty_name, doc_not_required, import_batch) "
                "VALUES (?, 'BE00MAIN', ?, ?, ?, 'EUR', ?, ?, 'batch1')",
                (tx_id, date, date, amount, counterparty, doc_not_required),
            )
            conn.execute(
                "INSERT INTO journal_entries "
                "(id, entry_date, journal_code, description, bank_transaction_id) "
                "VALUES (?, ?, 'FIN', ?, ?)",
                (tx_id, date, counterparty, tx_id),
            )
            conn.execute(
                "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
                "VALUES (?, ?, ?, '0.00')",
                (tx_id, contra, str(abs(float(amount)))),
            )
            conn.execute(
                "INSERT INTO journal_entry_lines (entry_id, account_code, debit, credit) "
                "VALUES (?, '5500', '0.00', ?)",
                (tx_id, str(abs(float(amount)))),
            )

        def add_doc(doc_id, date, supplier, amount, not_invoice=0):
            conn.execute(
                "INSERT INTO documents "
                "(id, composite_hash, document_type, supplier_or_customer, "
                "document_number, document_date, amount_excl_vat, vat_amount, "
                "amount_incl_vat, currency, source_file, not_invoice_or_assimilated) "
                "VALUES (?, ?, 'purchase_invoice', ?, ?, ?, ?, '0.00', ?, 'EUR', "
                "'test.pdf', ?)",
                (doc_id, doc_id, supplier, f"INV-{doc_id}", date, amount, amount, not_invoice),
            )

        # tx 1: booked to 610 (doc_required = 1), no allocation -> Undocumented.
        add_tx(1, "2025-02-01", "-500.00", "ACME CONSULTING", "610")
        # tx 2 + doc B: allocation of 50 on a 200 doc -> Partial on both sides.
        add_tx(2, "2025-03-01", "-200.00", "PAPER CO", "610")
        add_doc("DOCB", "2025-03-01", "PAPER CO", "200.00")
        conn.execute(
            "INSERT INTO allocations "
            "(bank_transaction_id, document_id, allocated_amount, journal_entry_id) "
            "VALUES (2, 'DOCB', '50.00', 2)"
        )
        # tx 3: doc_not_required override -> N/A registry, with an audited reason.
        add_tx(3, "2025-04-01", "-100.00", "CASH POINT", "610", doc_not_required=1)
        conn.execute(
            "INSERT INTO audit_log (username, action, entity_type, entity_id, changes) "
            "VALUES ('boss', 'update', 'bank_transaction', '3', "
            '\'{"doc_not_required": {"old": 0, "new": 1, '
            '"reason": "cash withdrawal, no receipt exists"}}\')'
        )
        # tx 4: booked to 440 (class 4, doc_required = 0) -> exempt-account activity.
        add_tx(4, "2025-05-01", "-300.00", "TAX OFFICE", "440")
        # doc A: unmatched invoice -> doc gap with a full remainder.
        add_doc("DOCA", "2025-06-15", "LONELY INVOICE BV", "123.45")
        # doc C: not an invoice -> must never appear in the doc gaps.
        add_doc("DOCC", "2025-07-01", "DELIVERY NOTE CO", "99.99", not_invoice=1)

        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def coverage_client(self, coverage_app):
        with TestClient(coverage_app) as c:
            yield c

    def test_sections_and_counts(self, coverage_client):
        """Each seeded item lands in the right section with the right count."""
        resp = coverage_client.get("/dashboard/coverage?year=2025")
        assert resp.status_code == 200
        # a) TX-side gaps: tx 1 (Undocumented) + tx 2 (Partial).
        assert '<span id="tx-gaps-count">2</span>' in resp.text
        assert "ACME CONSULTING" in resp.text
        assert "status-tag-undocumented" in resp.text
        assert "status-tag-partial" in resp.text
        # b) Doc-side gaps: DOCA (unmatched) + DOCB (partial); DOCC excluded.
        assert '<span id="doc-gaps-count">2</span>' in resp.text
        assert "LONELY INVOICE BV" in resp.text
        assert "DELIVERY NOTE CO" not in resp.text
        # c) N/A registry: tx 3 override + account 440 exemption.
        assert '<span id="na-tx-count">1</span>' in resp.text
        assert "CASH POINT" in resp.text
        assert '<span id="exempt-accounts-count">1</span>' in resp.text
        assert "TAX OFFICE" not in resp.text.split("N/A registry")[0]  # not a tx gap

    def test_rows_link_to_detail_pages(self, coverage_client):
        resp = coverage_client.get("/dashboard/coverage?year=2025")
        assert resp.status_code == 200
        assert "/dashboard/bank/1?year=2025" in resp.text
        assert "/dashboard/document/DOCA?year=2025" in resp.text

    def test_partial_remaining_amount(self, coverage_client):
        """DOCB shows 50 allocated and 150 remaining (Decimal-derived)."""
        resp = coverage_client.get("/dashboard/coverage?year=2025")
        assert "150.00" in resp.text
        assert "123.45" in resp.text

    def test_na_registry_shows_audit_reason(self, coverage_client):
        resp = coverage_client.get("/dashboard/coverage?year=2025")
        assert "cash withdrawal, no receipt exists" in resp.text
        assert "boss" in resp.text

    def test_exempt_account_registry_row(self, coverage_client):
        """Account 440 (doc_required = 0) with activity is listed and justified."""
        resp = coverage_client.get("/dashboard/coverage?year=2025")
        registry = resp.text.split('id="exempt-accounts-count"')[1]
        assert "440" in registry
        assert "No invoice required for this category" in registry

    def test_status_derivation_matches_bank_page(self, coverage_client):
        """The coverage page and the bank page agree on the two gap statuses."""
        bank = coverage_client.get("/dashboard/bank?year=2025")
        assert bank.status_code == 200
        # Bank stats: 1 Undocumented + 1 Partial (tx 3 is N/A, tx 4 exempt).
        cov = coverage_client.get("/dashboard/coverage?year=2025")
        assert '<span id="tx-gaps-count">2</span>' in cov.text

    def test_xlsx_export_has_three_sheets(self, coverage_client):
        import io

        from openpyxl import load_workbook

        resp = coverage_client.get("/dashboard/coverage.xlsx?year=2025")
        assert resp.status_code == 200
        wb = load_workbook(io.BytesIO(resp.content))
        assert wb.sheetnames == ["TX Gaps", "Doc Gaps", "NA Registry"]
        tx_ws = wb["TX Gaps"]
        assert tx_ws.max_row == 3  # header + 2 gaps
        counterparties = {tx_ws.cell(row=r, column=4).value for r in (2, 3)}
        assert counterparties == {"ACME CONSULTING", "PAPER CO"}
        doc_ws = wb["Doc Gaps"]
        suppliers = {doc_ws.cell(row=r, column=3).value for r in (2, 3)}
        assert suppliers == {"PAPER CO", "LONELY INVOICE BV"}
        from decimal import Decimal

        remaining = {Decimal(str(doc_ws.cell(row=r, column=7).value)) for r in (2, 3)}
        assert remaining == {Decimal("150.00"), Decimal("123.45")}
        na_ws = wb["NA Registry"]
        kinds = [na_ws.cell(row=r, column=1).value for r in range(2, na_ws.max_row + 1)]
        assert kinds == ["transaction", "account"]
        assert na_ws.cell(row=2, column=10).value == "cash withdrawal, no receipt exists"

    def test_toggle_doc_na_writes_audit_reason_source(self, coverage_client):
        """The bank-detail N/A toggle is audited so the registry can attribute it."""
        resp = coverage_client.put(
            "/dashboard/bank/1/toggle-doc-na",
            json={"doc_not_required": True, "reason": "ATM withdrawal for the market stall float"},
        )
        assert resp.status_code == 200
        audit = coverage_client.get("/audit-log/bank_transaction/1").json()
        assert any("doc_not_required" in (e.get("changes") or {}) for e in audit)


class TestCoverageRoleGating:
    """/dashboard/coverage(+.xlsx) is superuser/user only — never the fiscaliste."""

    def _app(self, tmp_path, monkeypatch):
        from komptine.auth import hash_password, save_users

        db_file = tmp_path / "coverage_roles.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setenv("KOMPTINE_AUTH", "1")
        monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        conn.execute("INSERT INTO company_info (key, value) VALUES ('name', 'Gamma SA')")
        conn.commit()
        conn.close()

        save_users(
            {
                "lawyer": {"password": hash_password("pw"), "role": "fiscaliste"},
                "clerk": {"password": hash_password("pw"), "role": "user"},
                "boss": {"password": hash_password("pw"), "role": "superuser"},
            }
        )
        return create_app()

    def test_fiscaliste_denied_coverage_page_and_export(self, tmp_path, monkeypatch):
        app = self._app(tmp_path, monkeypatch)
        with TestClient(app) as c:
            for path in ("/dashboard/coverage", "/dashboard/coverage.xlsx"):
                r = c.get(path, params={"year": "2024"}, auth=("lawyer", "pw"))
                assert r.status_code == 403, f"fiscaliste must be denied {path}"

    def test_user_and_superuser_allowed(self, tmp_path, monkeypatch):
        app = self._app(tmp_path, monkeypatch)
        with TestClient(app) as c:
            for user in ("clerk", "boss"):
                r = c.get("/dashboard/coverage", params={"year": "2024"}, auth=(user, "pw"))
                assert r.status_code == 200, f"{user} must reach the coverage page"
                r = c.get("/dashboard/coverage.xlsx", params={"year": "2024"}, auth=(user, "pw"))
                assert r.status_code == 200


class TestPnlByYearOpenYearFx:
    """P&L-by-year must not crash on an open (un-closed) fiscal year whose
    non-EUR positions can't be revalued for lack of a year-end FX rate.  The
    column is omitted and reported, never silently zeroed (fail-loud is kept:
    only the current-year column is dropped; closed years still raise)."""

    @pytest.fixture
    def conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        apply_schema(conn)

        from komptine.accounts import add_account
        from komptine.fx import set_rate
        from komptine.journal import JournalEntryLine, create_journal_entry
        from komptine.positions import create_position

        add_account(conn, "512", "Banque USD", "asset")
        add_account(conn, "700", "Ventes", "income")
        # 2025 closes (rate seeded); 2026 stays open (no rate).
        set_rate(conn, "USD", "EUR", "2025-12-31", Decimal("0.90"), "test")
        eid = create_journal_entry(
            conn,
            "2025-06-01",
            "OD",
            "USD income",
            [
                JournalEntryLine(
                    "512",
                    Decimal("1000"),
                    Decimal("0"),
                    original_currency="USD",
                    original_amount=Decimal("1000"),
                ),
                JournalEntryLine(
                    "700",
                    Decimal("0"),
                    Decimal("1000"),
                    original_currency="USD",
                    original_amount=Decimal("1000"),
                ),
            ],
        )
        create_position(
            conn,
            "512",
            "USD",
            "2025-06-01",
            Decimal("1000"),
            Decimal("0.90"),
            "mark_to_market",
            journal_entry_id=eid,
        )
        # A 2026 movement so the open year has a column of its own.
        create_journal_entry(
            conn,
            "2026-07-01",
            "OD",
            "USD accrual",
            [
                JournalEntryLine(
                    "512",
                    Decimal("100"),
                    Decimal("0"),
                    original_currency="USD",
                    original_amount=Decimal("100"),
                ),
                JournalEntryLine(
                    "700",
                    Decimal("0"),
                    Decimal("100"),
                    original_currency="USD",
                    original_amount=Decimal("100"),
                ),
            ],
        )
        conn.commit()
        yield conn
        conn.close()

    def test_open_year_column_omitted_and_reported(self, conn):
        from komptine.dashboard import _pnl_by_year_matrix

        matrix = _pnl_by_year_matrix(conn, [2026, 2025])

        rendered = {c["key"] for c in matrix["columns"]}
        assert "2025" in rendered
        assert "2026" not in rendered  # dropped, not crashed

        unavailable = matrix["unavailable_columns"]
        assert len(unavailable) == 1
        assert unavailable[0]["label"] == "2026"
        assert "2026-12-31" in unavailable[0]["reason"]

        # Nav pills point at the latest *renderable* year, never the open one.
        assert matrix["latest_year"] == 2025

    def test_missing_rate_reported_never_zeroed(self, conn):
        """A missing rate is always surfaced in the banner with the seed command,
        never silently dropped to zero (the anti-incident guarantee). Only the
        multi-year *overview* degrades gracefully; the single-year P&L / balance
        sheet pages still fail loud so the rate gets seeded."""
        conn.execute("DELETE FROM exchange_rates WHERE rate_date = '2025-12-31'")
        conn.commit()
        from komptine.dashboard import _pnl_by_year_matrix

        matrix = _pnl_by_year_matrix(conn, [2025])
        assert matrix["columns"] == []  # nothing crashed, nothing zeroed
        assert any("2025-12-31" in c["reason"] for c in matrix["unavailable_columns"])


class TestPnlByYearMatrixMergesDuplicateCodes:
    """The by-year matrix must SUM same-account-code rows, never clobber them.

    profit_and_loss() can emit several PnlRow atoms for one account_code (an EUR
    GL balance plus read-time "(derived)" position/depreciation/tax/FX legs).  It
    collapses them before returning, but the pivot in _pnl_by_year_matrix sums
    defensively too: an account 703 shows its full balance on /dashboard/pnl and on
    /dashboard/pnl-by-year, never only its small derived leg.
    """

    def _conn_with_company_info(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE company_info (key TEXT PRIMARY KEY, value TEXT)")
        return conn

    def test_pivot_sums_same_code_rows(self, monkeypatch):
        from komptine.dashboard import _pnl_by_year_matrix
        from komptine.reports import PnlReport, PnlRow

        # A report whose rows carry TWO atoms for code 703 (simulating a collapse
        # that stops merging) — the pivot must still report the sum.
        def _fake_pnl(_conn, from_date, _to_date, *, _cache=None):
            year = from_date[:4]
            gl = Decimal("500000.00") if year == "2022" else Decimal("400000.00")
            derived = Decimal("1000.00") if year == "2022" else Decimal("0")
            rows = [
                PnlRow("703", "Ventes de services", gl),
                PnlRow("703", "Ventes de services (derived)", derived),
            ]
            total_income = gl + derived
            return PnlReport(
                rows=rows,
                total_income=total_income,
                total_expenses=Decimal("0"),
                result_before_tax=total_income,
                tax_provision=Decimal("0"),
                net_result=total_income,
                carried_losses=Decimal("0"),
            )

        monkeypatch.setattr("komptine.reports.profit_and_loss", _fake_pnl)

        conn = self._conn_with_company_info()
        matrix = _pnl_by_year_matrix(conn, [2021, 2022])

        row703 = next(r for r in matrix["income_rows"] if r["account_code"] == "703")
        # The 2022 column is the FULL account balance, not the derived leg alone.
        assert row703["amounts"]["2022"] == Decimal("501000.00")
        assert row703["amounts"]["2021"] == Decimal("400000.00")
        assert row703["total"] == Decimal("901000.00")
        # Column subtotal reconciles to the single-year total_income.
        assert matrix["total_income_by_col"]["2022"] == Decimal("501000.00")


class TestBiztaxMergedExercise:
    """The BizTax dashboard page for a long first exercise (pnl_year_groups):
    a stub year redirects to the exercise end year, and the end year labels the
    merged period."""

    @pytest.fixture
    def merged_app(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "biztax_merged.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2020, 2021]]')"
        )
        create_journal_entry(
            conn,
            "2020-11-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
            ],
        )
        create_journal_entry(
            conn,
            "2020-12-01",
            "ACH",
            "Dinner 2020",
            [
                JournalEntryLine("6130", Decimal("1000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1000")),
            ],
        )
        create_journal_entry(
            conn,
            "2021-06-01",
            "VEN",
            "Sale 2021",
            [
                JournalEntryLine("550", Decimal("40000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("40000")),
            ],
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def merged_client(self, merged_app):
        with TestClient(merged_app) as c:
            yield c

    def test_stub_year_redirects_to_exercise_end(self, merged_client):
        resp = merged_client.get("/dashboard/biztax?year=2020", follow_redirects=False)
        assert resp.status_code == 303
        assert "year=2021" in resp.headers["location"]

    def test_end_year_labels_merged_exercise(self, merged_client):
        resp = merged_client.get("/dashboard/biztax?year=2021")
        assert resp.status_code == 200
        # The subtitle names the merged exercise instead of a single income year.
        assert "Exercise 2020" in resp.text
        assert "2021" in resp.text


class TestEnrolledTaxPage:
    """The enrolled-assessment (AER) panel lives on its own page, not inside
    the BizTax Cadre VIII block."""

    @pytest.fixture
    def enrolled_app(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "enrolled_tax.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        csv_path = Path(__file__).parent.parent / "data" / "pcmn_accounts.csv"
        seed_accounts(conn, csv_path)
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
            ],
        )
        create_journal_entry(
            conn,
            "2025-06-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("40000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("40000")),
            ],
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def enrolled_client(self, enrolled_app):
        with TestClient(enrolled_app) as c:
            yield c

    def test_page_lists_exercises_and_the_separation(self, enrolled_client):
        resp = enrolled_client.get("/dashboard/enrolled-tax?year=2025")
        assert resp.status_code == 200
        assert "Assessed taxes" in resp.text
        # The page states the separation: the AER is neither return data nor
        # accounting data.
        assert "This is neither return data nor accounting data." in resp.text
        # Editing form is here...
        assert 'action="/dashboard/enrolled-tax"' in resp.text

    def test_biztax_page_has_no_editing_form_but_links_here(self, enrolled_client):
        resp = enrolled_client.get("/dashboard/biztax?year=2025")
        assert resp.status_code == 200
        assert 'action="/dashboard/biztax/filing/enrolled-tax"' not in resp.text
        assert "/dashboard/enrolled-tax?year=2025" in resp.text

    def test_save_and_clear_round_trip(self, enrolled_client, tmp_path, monkeypatch):
        from komptine.biztax import load_enrolled_tax

        resp = enrolled_client.post(
            "/dashboard/enrolled-tax",
            data={"year": "2025", "amount": "12345.67", "reference": "AER AJ2026/42", "note": "TO"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/dashboard/enrolled-tax?year=2025"

        conn = _make_local_get_connection(tmp_path / "enrolled_tax.db")()
        try:
            enrolled = load_enrolled_tax(conn, 2025)
            assert enrolled.amount == Decimal("12345.67")
            assert enrolled.reference == "AER AJ2026/42"
            # Every change is audit-logged.
            row = conn.execute(
                "SELECT action, entity_type, entity_id FROM audit_log "
                "WHERE entity_type = 'biztax_filing'"
            ).fetchone()
            assert (row["action"], row["entity_id"]) == ("update", "2025:enrolled_tax")
        finally:
            conn.close()

        # The register shows the AER; the BizTax page must NOT — its provision
        # line is always komptine's own computation.
        page = enrolled_client.get("/dashboard/enrolled-tax?year=2025").text
        assert "AER AJ2026/42" in page
        biztax = enrolled_client.get("/dashboard/biztax?year=2025").text
        assert "AER AJ2026/42" not in biztax
        assert "12345.67" not in biztax
        assert "provision carried in the accounts (computed)" in biztax

        resp = enrolled_client.post(
            "/dashboard/enrolled-tax",
            data={"year": "2025", "clear": "1", "reason": "test correction"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        conn = _make_local_get_connection(tmp_path / "enrolled_tax.db")()
        try:
            assert load_enrolled_tax(conn, 2025) is None
        finally:
            conn.close()

    def test_generic_section_route_still_refuses_enrolled_tax(self, enrolled_client):
        """The generic {section} writer must keep refusing the section."""
        resp = enrolled_client.post(
            "/dashboard/biztax/filing/enrolled_tax",
            data={"year": "2025", "amount": "1"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "dedicated writer" in resp.text

    def test_the_retired_alias_stores_nothing(self, enrolled_client, tmp_path):
        """The old form address is refused, never stored as an unaudited row."""
        resp = enrolled_client.post(
            "/dashboard/biztax/filing/enrolled-tax",
            data={"year": "2025", "amount": "999.00", "reference": "AER AJ2026/9"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "dedicated writer" in resp.text
        conn = _make_local_get_connection(tmp_path / "enrolled_tax.db")()
        try:
            assert conn.execute("SELECT COUNT(*) FROM biztax_filing_data").fetchone()[0] == 0
        finally:
            conn.close()

    def test_the_read_only_role_cannot_reach_the_page(self):
        """The fiscaliste is default-denied (allowlist) — plus the in-route gate."""
        from komptine.auth import _FISCALISTE_ALLOWED_PATHS

        assert "/dashboard/enrolled-tax" not in _FISCALISTE_ALLOWED_PATHS


class TestTaxWriteOffDashboard:
    """The three-state write-off column and its register-linked writer.

    The fixture builds a 2023 exercise (computed tax 12,500) with a lapsed
    AER of 20,000 (dispatched 2013-06-05 → forclos 2014-06-10) → 7,500 due.
    """

    @pytest.fixture
    def wo_app(self, tmp_path, monkeypatch):
        from komptine.biztax import save_enrolled_tax
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "tax_write_off.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        create_journal_entry(
            conn,
            "2023-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("100000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("100000")),
            ],
        )
        create_journal_entry(
            conn,
            "2023-06-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("50000")),
            ],
        )
        save_enrolled_tax(
            conn,
            2023,
            amount="20000.00",
            reference="AER AJ2024 art. 111.222.333",
            dispatch_date="2013-06-05",
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def wo_client(self, wo_app):
        with TestClient(wo_app) as c:
            yield c

    def test_due_state_shows_amount_and_booking_form(self, wo_client):
        resp = wo_client.get("/dashboard/enrolled-tax?year=2025")
        assert resp.status_code == 200
        assert "Write-off to book" in resp.text
        assert "7 500.00" in resp.text  # the euros filter's narrow no-break space
        assert 'action="/dashboard/enrolled-tax/write-off"' in resp.text
        # Not booked yet: no entry link.
        assert "Write-off booked" not in resp.text

    def test_booking_requires_a_basis(self, wo_client):
        resp = wo_client.post(
            "/dashboard/enrolled-tax/write-off",
            data={"year": "2023", "basis": "  "},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "basis" in resp.text

    def test_book_then_page_flips_to_booked_and_entry_links_back(self, wo_client, tmp_path):
        from komptine.biztax import load_tax_write_off

        resp = wo_client.post(
            "/dashboard/enrolled-tax/write-off",
            data={"year": "2023", "basis": "forclos, non contesté"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        conn = _make_local_get_connection(tmp_path / "tax_write_off.db")()
        try:
            wo = load_tax_write_off(conn, 2023)
            assert wo.amount == Decimal("7500.00")
            assert wo.booked_year == 2014
            entry_date = conn.execute(
                "SELECT entry_date FROM journal_entries WHERE id = ?", (wo.entry_id,)
            ).fetchone()["entry_date"]
            assert entry_date == "2014-06-10"  # the forclusion day
        finally:
            conn.close()

        # The page can never keep advertising a write-off already posted:
        # the column links to the entry instead of showing an amount due.
        page = wo_client.get("/dashboard/enrolled-tax?year=2025").text
        assert "Write-off booked" in page
        assert f"/dashboard/journal/{wo.entry_id}" in page
        assert "Write-off to book" not in page

        # And the entry's own page links back to the register.
        entry_page = wo_client.get(f"/dashboard/journal/{wo.entry_id}").text
        assert "/dashboard/enrolled-tax?year=2023" in entry_page
        assert "see the register" in entry_page

    def test_delete_reverses_and_page_returns_to_due(self, wo_client, tmp_path):
        from komptine.biztax import load_tax_write_off

        wo_client.post(
            "/dashboard/enrolled-tax/write-off",
            data={"year": "2023", "basis": "forclos"},
            follow_redirects=False,
        )
        resp = wo_client.post(
            "/dashboard/enrolled-tax/write-off/delete",
            data={"year": "2023", "reason": "mal dimensionné"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        conn = _make_local_get_connection(tmp_path / "tax_write_off.db")()
        try:
            assert load_tax_write_off(conn, 2023) is None
        finally:
            conn.close()
        page = wo_client.get("/dashboard/enrolled-tax?year=2025").text
        assert "Write-off to book" in page

    def test_double_booking_is_refused(self, wo_client):
        wo_client.post(
            "/dashboard/enrolled-tax/write-off",
            data={"year": "2023", "basis": "forclos"},
            follow_redirects=False,
        )
        resp = wo_client.post(
            "/dashboard/enrolled-tax/write-off",
            data={"year": "2023", "basis": "forclos encore"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "already booked" in resp.text


class TestLossDeductionBlock:
    """Cadre VII prior-loss deduction block (art. 206/3 §1 CIR92)."""

    @pytest.fixture
    def block_app(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "loss_block.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("141", Decimal("30000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("80000")),
            ],
        )
        create_journal_entry(
            conn,
            "2025-06-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("40000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("40000")),
            ],
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def block_client(self, block_app):
        with TestClient(block_app) as c:
            yield c

    def test_tickbox_writes_the_flag_and_the_page_shows_the_badge(self, block_client, tmp_path):
        from komptine.biztax import load_loss_deduction_block

        page = block_client.get("/dashboard/biztax?year=2025").text
        assert 'action="/dashboard/biztax/filing/loss-deduction"' in page
        assert "deduction blocked" not in page

        resp = block_client.post(
            "/dashboard/biztax/filing/loss-deduction",
            data={
                "year": "2025",
                "blocked": "on",
                "basis": "accroissement_20pct",
                "reference": "AER AJ2026 art. 000.000.003",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/dashboard/biztax?year=2025"

        conn = _make_local_get_connection(tmp_path / "loss_block.db")()
        try:
            block = load_loss_deduction_block(conn, 2025)
            assert (block.blocked, block.basis) == (True, "accroissement_20pct")
            row = conn.execute(
                "SELECT action, entity_id FROM audit_log WHERE entity_type = 'biztax_filing'"
            ).fetchone()
            assert (row["action"], row["entity_id"]) == ("update", "2025:loss_deduction")
        finally:
            conn.close()

        page = block_client.get("/dashboard/biztax?year=2025").text
        assert "deduction blocked" in page
        assert "206/3" in page
        assert "AER AJ2026 art. 000.000.003" in page

    def test_untick_without_a_basis_clears_the_record(self, block_client, tmp_path):
        from komptine.biztax import load_loss_deduction_block

        block_client.post(
            "/dashboard/biztax/filing/loss-deduction",
            data={"year": "2025", "blocked": "on", "basis": "accroissement_10pct"},
            follow_redirects=False,
        )
        page = block_client.get("/dashboard/biztax?year=2025").text
        assert 'name="reason"' in page
        refused = block_client.post(
            "/dashboard/biztax/filing/loss-deduction",
            data={"year": "2025", "basis": ""},
            follow_redirects=False,
        )
        assert refused.status_code == 400
        block_client.post(
            "/dashboard/biztax/filing/loss-deduction",
            data={"year": "2025", "basis": "", "reason": "test correction"},
            follow_redirects=False,
        )
        conn = _make_local_get_connection(tmp_path / "loss_block.db")()
        try:
            assert load_loss_deduction_block(conn, 2025) is None
        finally:
            conn.close()

    @pytest.mark.parametrize(
        "route,data",
        [
            ("loss-deduction", {"basis": ""}),
            ("va-majoration", {"rate_pct": ""}),
            ("sme-rate", {"applies": "on", "basis": ""}),
        ],
    )
    def test_blank_form_with_nothing_stored_is_a_no_op(self, block_client, route, data):
        """A blank save on a year without a decision asks for no reason."""
        resp = block_client.post(
            f"/dashboard/biztax/filing/{route}",
            data={"year": "2025", **data},
            follow_redirects=False,
        )
        assert resp.status_code == 303

    def test_generic_section_route_refuses_the_section(self, block_client):
        resp = block_client.post(
            "/dashboard/biztax/filing/loss_deduction",
            data={"year": "2025", "blocked": "on"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "dedicated writer" in resp.text


class TestVaMajoration:
    """Cadre X — art. 218 CIR92 majoration for advance payments."""

    @pytest.fixture
    def va_app(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "va_majoration.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
            ],
        )
        create_journal_entry(
            conn,
            "2025-06-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("40000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("40000")),
            ],
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def va_client(self, va_app):
        with TestClient(va_app) as c:
            yield c

    def test_rate_form_writes_the_setting_and_the_page_shows_the_majoration(
        self, va_client, tmp_path
    ):
        from komptine.biztax import load_va_majoration_setting

        page = va_client.get("/dashboard/biztax?year=2025").text
        assert 'action="/dashboard/biztax/filing/va-majoration"' in page
        # No rate on file: not computed, and the return says so rather than
        # quietly assuming one.
        assert "not computed" in page

        resp = va_client.post(
            "/dashboard/biztax/filing/va-majoration",
            data={"year": "2025", "rate_pct": "6.75", "basis": "taux legal 2025"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/dashboard/biztax?year=2025"

        conn = _make_local_get_connection(tmp_path / "va_majoration.db")()
        try:
            setting = load_va_majoration_setting(conn, 2025)
            assert (setting.rate_pct, setting.exempt) == (Decimal("6.75"), False)
            row = conn.execute(
                "SELECT action, entity_id FROM audit_log WHERE entity_type = 'biztax_filing'"
            ).fetchone()
            assert (row["action"], row["entity_id"]) == ("update", "2025:va_majoration")
        finally:
            conn.close()

        # 40,000 taxed at 25% = 10,000; majoration 6.75% = 675.00.
        page = va_client.get("/dashboard/biztax?year=2025").text
        assert "675.00" in page
        assert "Advance-payment surcharge" in page

    def test_an_exemption_inside_the_window_renders_as_exempt(self, va_client, tmp_path):
        conn = _make_local_get_connection(tmp_path / "va_majoration.db")()
        try:
            conn.execute(
                "INSERT INTO company_info (key, value) VALUES ('constitution_date', '2025-02-01')"
            )
            conn.commit()
        finally:
            conn.close()

        resp = va_client.post(
            "/dashboard/biztax/filing/va-majoration",
            data={
                "year": "2025",
                "rate_pct": "6.75",
                "basis": "taux legal 2025",
                "exempt": "on",
                "exempt_basis": "petite societe art. 1:24 CSA, 1re periode",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        page = va_client.get("/dashboard/biztax?year=2025").text
        assert "exempt (art. 218 &sect;2)" in page
        assert "petite societe art. 1:24 CSA" in page
        # Exempt means zero, not "the rate applied": 10,000 x 6.75% never appears.
        assert "675.00" not in page

    def test_an_exemption_outside_the_window_is_rejected_with_400(self, va_client):
        resp = va_client.post(
            "/dashboard/biztax/filing/va-majoration",
            data={
                "year": "2025",
                "rate_pct": "6.75",
                "basis": "taux legal 2025",
                "exempt": "on",
                "exempt_basis": "petite societe",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "constitution_date" in resp.text

    def test_clearing_the_rate_drops_the_record(self, va_client, tmp_path):
        from komptine.biztax import load_va_majoration_setting

        va_client.post(
            "/dashboard/biztax/filing/va-majoration",
            data={"year": "2025", "rate_pct": "9", "basis": "taux legal"},
            follow_redirects=False,
        )
        va_client.post(
            "/dashboard/biztax/filing/va-majoration",
            data={"year": "2025", "rate_pct": "", "reason": "test correction"},
            follow_redirects=False,
        )
        conn = _make_local_get_connection(tmp_path / "va_majoration.db")()
        try:
            assert load_va_majoration_setting(conn, 2025) is None
        finally:
            conn.close()

    def test_generic_section_route_refuses_the_section(self, va_client):
        resp = va_client.post(
            "/dashboard/biztax/filing/va_majoration",
            data={"year": "2025", "rate_pct": "9"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "dedicated writer" in resp.text

    def test_junk_cadre_x_is_rejected_with_400(self, va_client):
        """Section X is validated at write — junk crashed every render."""
        resp = va_client.post(
            "/dashboard/biztax/filing/X",
            data={"year": "2025", "va1": "n/a"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "not a number" in resp.text

        # The form posts every field; blanks are absent, not junk.
        resp = va_client.post(
            "/dashboard/biztax/filing/X",
            data={"year": "2025", "va1": "1000", "va2": "", "va3": "", "va4": ""},
            follow_redirects=False,
        )
        assert resp.status_code == 303


class TestSmeRateDecision:
    """Per-year art. 215 al. 3 reduced-rate decision."""

    @pytest.fixture
    def sme_app(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "sme_rate.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        create_journal_entry(
            conn,
            "2025-01-01",
            "OUV",
            "Opening",
            [
                JournalEntryLine("550", Decimal("50000"), Decimal("0")),
                JournalEntryLine("100", Decimal("0"), Decimal("50000")),
            ],
        )
        create_journal_entry(
            conn,
            "2025-06-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("40000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("40000")),
            ],
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def sme_client(self, sme_app):
        with TestClient(sme_app) as c:
            yield c

    def test_form_writes_the_decision_and_cadre_viii_follows_it(self, sme_client, tmp_path):
        from komptine.biztax import load_sme_rate

        page = sme_client.get("/dashboard/biztax?year=2025").text
        assert 'action="/dashboard/biztax/filing/sme-rate"' in page

        resp = sme_client.post(
            "/dashboard/biztax/filing/sme-rate",
            data={
                "year": "2025",
                "applies": "on",
                "basis": "petite societe art. 1:24 CSA",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        conn = _make_local_get_connection(tmp_path / "sme_rate.db")()
        try:
            assert load_sme_rate(conn, 2025) is True
            row = conn.execute(
                "SELECT action, entity_id FROM audit_log WHERE entity_type = 'biztax_filing'"
            ).fetchone()
            assert (row["action"], row["entity_id"]) == ("update", "2025:sme_rate")
        finally:
            conn.close()

        # 40,000 at the SME rate = 8,000 (20% on the first 100k), not 10,000 —
        # and the cadre says "Yes" instead of contradicting the tax it shows.
        page = sme_client.get("/dashboard/biztax?year=2025").text
        # 8,000.00 with whatever thin space the euros filter uses.
        assert re.search(r"8\s*000\.00", page)
        assert "SME reduced rate condition not met" in page

    def test_clearing_the_basis_drops_the_record(self, sme_client, tmp_path):
        from komptine.biztax import load_sme_rate

        sme_client.post(
            "/dashboard/biztax/filing/sme-rate",
            data={"year": "2025", "applies": "on", "basis": "petite societe"},
            follow_redirects=False,
        )
        sme_client.post(
            "/dashboard/biztax/filing/sme-rate",
            data={"year": "2025", "basis": "", "reason": "test correction"},
            follow_redirects=False,
        )
        conn = _make_local_get_connection(tmp_path / "sme_rate.db")()
        try:
            assert load_sme_rate(conn, 2025) is None
        finally:
            conn.close()

    def test_generic_section_route_refuses_the_section(self, sme_client):
        resp = sme_client.post(
            "/dashboard/biztax/filing/sme_rate",
            data={"year": "2025", "note": "no applies key"},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "dedicated writer" in resp.text


@pytest.fixture(params=["", "{}"], ids=["empty", "empty-json"])
def seeded_app_with_vat_marker(request, tmp_path, monkeypatch):
    """App with a filed 2023-Q4 return, a 2024-Q1 explicitly-not-filed marker
    and a 2024-Q2 nil return."""
    db_file = tmp_path / "dashboard_vat_marker_test.db"
    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    apply_schema(conn)
    seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2023, 4, '2024-01-19', ?)",
        ('{"03": "500.00", "54": "105.00", "82": "200.00", "59": "42.00", "71": "63.00"}',),
    )
    # vat.submission_is_filed: the row with neither a submission date nor
    # grids, in either empty shape, is the deliberate not-filed marker ...
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 1, '', ?)",
        (request.param,),
    )
    # ... while a dated row without grids is a filed nil return.
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2024, 2, '2024-07-19', '{}')"
    )
    conn.execute("UPDATE vat_submissions SET notes='Receipt & copy' WHERE year=2024 AND period=2")
    conn.commit()
    conn.close()
    return create_app()


def test_vat_page_shows_the_not_filed_marker_as_never_filed(seeded_app_with_vat_marker):
    with TestClient(seeded_app_with_vat_marker) as c:
        resp = c.get("/dashboard/vat")
    assert resp.status_code == 200
    assert "Receipt &amp; copy" in resp.text
    never_filed = '<span class="text-muted">—</span>'
    amount_cells = re.compile(r'<td class="amount"(?: style="[^"]*")?>(.*?)</td>', re.S)

    def submitted(table_id, period, n):
        """The first ``n`` amount cells of ``period``'s row: its Submitted cells."""
        table = re.search(rf'id="{table_id}".*?</table>', resp.text, re.S).group(0)
        row = re.search(rf">{period}</a>\s*</td>(.*?)</tr>", table, re.S).group(1)
        return [c.strip() for c in amount_cells.findall(row)[:n]]

    # VAT amounts: Submitted 54 / 59 / Net.
    assert submitted("tbl-vat", "2023-Q4", 3) == ["105.00", "42.00", "63.00"]
    assert submitted("tbl-vat", "2024-Q1", 3) == [never_filed] * 3
    assert submitted("tbl-vat", "2024-Q2", 3) == ["0.00"] * 3
    # Base amounts: Submitted 01 / 02 / 03 / 46 / 81 / 82 / 83, the cells
    # the per-grid submitted_grids feed.
    assert submitted("tbl-bases", "2023-Q4", 7) == [
        "0.00",
        "0.00",
        "500.00",
        "0.00",
        "0.00",
        "200.00",
        "0.00",
    ]
    assert submitted("tbl-bases", "2024-Q1", 7) == [never_filed] * 7
    assert submitted("tbl-bases", "2024-Q2", 7) == ["0.00"] * 7


@pytest.fixture
def seeded_app_with_reclaim(tmp_path, monkeypatch):
    """App with a reclaimable (booked-but-never-filed) journal deduction."""
    db_file = tmp_path / "dashboard_reclaim_test.db"
    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    apply_schema(conn)
    seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    # A purchase document + its journal booking, in a period never filed.
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('recdoc', 'ch', 'purchase_invoice', 'Gaz Exemple', 'E23/00000001', "
        "'2023-02-06', '1000.00', '210.00', '1210.00', 'f.pdf')"
    )
    conn.execute(
        "INSERT INTO accountant_journal_bookings "
        "(source, year, quarter, period, booking_no, document_number, booking_date, "
        "deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', 2023, 1, '2023-Q1', '23600001', 'E23/00000001', "
        "'2023-02-06', '210.00', 'recdoc', 'document_number')"
    )
    # An unmatched (missing-from-komptine) reclaimable booking.
    conn.execute(
        "INSERT INTO accountant_journal_bookings "
        "(source, year, quarter, period, booking_no, document_number, booking_date, "
        "deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', 2023, 2, '2023-Q2', '23600002', 'GAMMA-1', "
        "'2023-05-23', '21.00', NULL, 'unmatched')"
    )
    # No vat_submissions rows for 2023-Q1/Q2 → those periods were never filed.
    conn.commit()
    conn.close()
    return create_app()


def test_vat_reclamation_page_renders_empty(client):
    """The page renders even with no journal data (empty DB)."""
    resp = client.get("/dashboard/vat/reclamation")
    assert resp.status_code == 200
    assert "VAT refund claim" in resp.text


def test_vat_reclamation_shows_recoverable(seeded_app_with_reclaim):
    with TestClient(seeded_app_with_reclaim) as c:
        resp = c.get("/dashboard/vat/reclamation?year=2023")
    assert resp.status_code == 200
    # €210.00 + €21.00 booked-but-never-filed, deadline end of 3rd year after 2023.
    assert "231.00" in resp.text  # total reclaimable open
    assert "2026-12-31" in resp.text  # deduction deadline for 2023 chargeability
    assert "E23/00000001" in resp.text  # the matched invoice
    assert "to import" in resp.text  # the unmatched (missing) invoice flag


def test_reclamation_uses_the_selected_chargeability_year(seeded_app_with_reclaim):
    """The journal amount includes missing originals, and belongs to one deadline only."""
    with TestClient(seeded_app_with_reclaim) as c:
        selected = c.get("/dashboard/vat/reclamation?year=2025&claim_year=2023")
        other = c.get("/dashboard/vat/reclamation?claim_year=2024")
        invalid = c.get("/dashboard/vat/reclamation?claim_year=9999")

    assert selected.status_code == other.status_code == 200
    assert invalid.status_code == 422
    journal = re.search(r'<section id="claim-journal".*?</section>', selected.text, re.S)[0]
    assert selected.context["year"] == 2025
    assert selected.context["claim_year"] == 2023
    assert 'id="claim-year" name="claim_year"' in selected.text
    assert "231.00 €" in journal
    assert "210.00 €" in journal
    assert "21.00 €" in journal
    assert 'href="/dashboard/document/recdoc"' in journal
    assert "GAMMA-1" in journal
    other_journal = re.search(r'<section id="claim-journal".*?</section>', other.text, re.S)[0]
    assert "No candidate entry" in other_journal
    assert "231.00" not in other_journal
    assert "2027-12-31" in other.text


def test_reclamation_counts_a_match_without_its_copy_as_missing(seeded_app_with_reclaim):
    """A journal match is not a recovered original: the copy must be stored too."""
    from komptine.db import get_connection

    conn = get_connection()
    conn.execute("UPDATE documents SET document_date = '2023-01-30' WHERE id = 'recdoc'")
    conn.commit()
    with TestClient(seeded_app_with_reclaim) as c:
        no_copy = c.get("/dashboard/vat/reclamation?year=2023")
        conn.execute("UPDATE documents SET file_key = 'recdoc' WHERE id = 'recdoc'")
        conn.commit()
        with_copy = c.get("/dashboard/vat/reclamation?year=2023")
    conn.close()

    assert no_copy.context["claim_missing_vat"] == Decimal("231.00")
    journal = re.search(r'<section id="claim-journal".*?</section>', no_copy.text, re.S)[0]
    assert "copy to find" in journal
    assert "<td>2023-01-30</td><td>2023-02-06</td>" in journal  # invoice date, then journal's
    assert with_copy.context["claim_missing_vat"] == Decimal("21.00")
    assert with_copy.context["claim_group"]["n_with_copy"] == 1


def test_reclamation_leaves_out_vat_on_monthly_returns(seeded_app_with_reclaim):
    """Q1 filed month by month is claimed; Q2 with one month filed is to reconcile."""
    import json

    from komptine.db import get_connection

    conn = get_connection()
    for month in (1, 2, 3, 5):
        conn.execute(
            "INSERT INTO vat_submissions (year, period, period_type, submission_date, grid_data) "
            "VALUES (2023, ?, 'month', ?, ?)",
            (month, f"2023-{month + 1:02d}-20", json.dumps({"59": "1.00"})),
        )
    conn.commit()
    conn.close()
    with TestClient(seeded_app_with_reclaim) as c:
        resp = c.get("/dashboard/vat/reclamation?year=2023")
    assert resp.status_code == 200
    assert [b["document_number"] for b in resp.context["claim_bookings"]] == ["GAMMA-1"]
    assert resp.context["claim_group"]["reclaimable"] == Decimal("0")
    assert resp.context["claim_missing_vat"] == Decimal("0")
    journal = re.search(r'<section id="claim-journal".*?</section>', resp.text, re.S)[0]
    assert "To reconcile · 21.00 €" in journal
    assert "2023-Q2 · to reconcile" in journal
    assert "E23/00000001" not in journal


def test_reclamation_shows_recorded_filing_evidence_for_selected_year(client, tmp_path):
    import json

    from komptine.db import get_connection
    from komptine.vat import import_submission

    conn = get_connection()
    source = tmp_path / "return.json"
    for year, period, kind, date, reference, grids in [
        (2023, 1, "quarter", "2023-04-12", "TEST-Q1", {"59": "41.37"}),
        (2023, 2, "quarter", "2023-07-13", None, {"59": "0.00"}),
        (2023, 3, "quarter", "", "TEST-MARKER", {}),
        (2023, 11, "month", "2023-12-15", "TEST-M11", {}),
        (2024, 1, "quarter", "2024-04-18", "TEST-OTHER", {}),
    ]:
        source.write_text(
            json.dumps(
                {
                    "year": year,
                    "period": period,
                    "period_type": kind,
                    "submission_date": date,
                    "reference": reference,
                    "grids": grids,
                }
            ),
            encoding="utf-8",
        )
        import_submission(conn, source)
    conn.close()
    response = client.get("/dashboard/vat/reclamation?year=2023")
    assert response.status_code == 200
    filings = re.search(r'<details id="claim-returns">.*?</details>', response.text, re.S)[0]
    assert "2023-04-12" in filings and "TEST-Q1" in filings and "41.37 €" in filings
    assert "2023-07-13" in filings and "0.00 €" in filings
    # A blank grid may be a zero an earlier CSV import dropped: never shown as "not entered".
    assert "TEST-M11" in filings and "Not recorded · to check on the acknowledgement" in filings
    assert "TEST-MARKER" not in filings and "TEST-OTHER" not in filings


def test_reclamation_compares_only_filed_periods_in_open_windows(client, monkeypatch):
    import datetime
    from types import SimpleNamespace

    year = datetime.date.today().year

    def quarter(y, q, submitted, computed):
        return SimpleNamespace(
            year=y,
            period=q,
            submitted_net=submitted,
            computed_net=computed,
            period_delta=computed - submitted if submitted is not None else computed,
        )

    rows = [
        quarter(year, 1, Decimal("50"), Decimal("30")),
        quarter(year, 2, Decimal("25"), Decimal("60")),
        quarter(year, 3, None, Decimal("900")),
        quarter(year - 5, 1, Decimal("800"), Decimal("0")),
    ]
    monkeypatch.setattr("komptine.vat.reconciliation_summary", lambda conn: rows)
    response = client.get("/dashboard/vat/reclamation")
    assert response.status_code == 200
    assert response.context["recon_decreases"] == Decimal("20")
    assert response.context["recon_increases"] == Decimal("35")
    assert "Net difference · 15.00 €" in response.text


@pytest.mark.parametrize("query", ["", "?year=all"])
def test_reclamation_defaults_to_the_deduction_window_ending_this_year(client, query):
    import datetime

    from komptine.vat import DEDUCTION_WINDOW_YEARS

    year = datetime.date.today().year
    response = client.get("/dashboard/vat/reclamation" + query)
    assert response.status_code == 200
    assert response.context["claim_year"] == year - DEDUCTION_WINDOW_YEARS
    assert response.context["claim_deadline"] == f"{year}-12-31"
    assert "No candidate entry" in response.text
    # Art. 4 AR n° 3: the return that exercises the deduction must be filed by then.
    assert "filed in January comes too late" in response.text
    assert "in a return filed before the end" in response.text
    # The default claim year must not become every dashboard page's year (its cookie).
    assert response.context["year"] != response.context["claim_year"]
    assert f"_year={year - DEDUCTION_WINDOW_YEARS};" not in response.text
    assert f'<option value="{year - DEDUCTION_WINDOW_YEARS}">' in response.text


@pytest.fixture
def seeded_app_with_timebar(tmp_path, monkeypatch):
    """App with one state-B (deducted out of time) document and a coverage gap."""
    db_file = tmp_path / "dashboard_timebar_test.db"
    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    apply_schema(conn)
    seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    # A 2020 invoice deducted on the 2023-Q4 return, which was filed 2024-01-19 —
    # after the 2023-12-31 deadline.
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('latedoc', 'ch2', 'purchase_invoice', 'Alarme Exemple nv', '1001', "
        "'2020-06-08', '1200.00', '252.00', '1452.00', 'f.pdf')"
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('latedoc', '0.21', '1200.00', '252.00', '82')"
    )
    # The return that carried it: filed late, and its grid 59 exceeds what the
    # journal archive explains → a coverage gap the page must disclose.
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2023, 4, '2024-01-19', '{\"59\": \"1000.00\"}')"
    )
    conn.execute(
        "INSERT INTO accountant_journal_bookings "
        "(source, year, quarter, period, booking_no, document_number, booking_date, "
        "deducted_vat, matched_document_id, match_method) "
        "VALUES ('accountant_journal', 2023, 4, '2023-Q4', '23600001', '1001', "
        "'2020-06-08', '252.00', 'latedoc', 'document_number')"
    )
    conn.commit()
    conn.close()
    return create_app()


def test_reclamation_page_shows_timebar_states_and_coverage(seeded_app_with_timebar):
    """The per-document time-bar states and the coverage gap must be on the page."""
    with TestClient(seeded_app_with_timebar) as c:
        resp = c.get("/dashboard/vat/reclamation")
    assert resp.status_code == 200
    # The state table, named per state.
    assert "Time-bar status by document" in resp.text
    # State B section, with the offending document and both governing dates.
    assert "filed after the deadline" in resp.text
    assert "Alarme Exemple nv" in resp.text
    assert "252.00" in resp.text
    assert "2023-12-31" in resp.text  # the deadline
    assert "2024-01-19" in resp.text  # the filing that missed it
    # Coverage: grid 59 of 1000.00 against 252.00 explained → 748.00 unexplained.
    assert "Coverage: grid 59 declared" in resp.text
    assert "748.00" in resp.text
    # The window split must be on the page: UNKNOWN/E are actionable only while open.
    assert "Time limit still open" in resp.text
    assert "Time limit expired" in resp.text


def test_reclamation_page_splits_unknown_by_window(tmp_path, monkeypatch):
    """An in-window UNKNOWN document must be listed, flagged by its own quarter."""
    db_file = tmp_path / "dashboard_unknown_window.db"
    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    apply_schema(conn)
    seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    # No journal fact at all, but dated inside the window, and its own quarter
    # was never filed → the cleanest reclaim candidate.
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('unkdoc', 'ch3', 'purchase_invoice', 'Telecom Exemple', 'P-9001', "
        "'2025-05-10', '1000.00', '210.00', '1210.00', 'f.pdf')"
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('unkdoc', '0.21', '1000.00', '210.00', '82')"
    )
    conn.execute(
        "INSERT INTO vat_submissions (period_type, year, period, submission_date, grid_data) "
        "VALUES ('quarter', 2025, 2, '', '{}')"
    )
    # Paid through the ledger: the document is bank-allocated, so it is COUNTED
    # (presence-only documents are listed but never summed — see the test below).
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, tx_date, booking_date, amount, currency, import_batch) "
        "VALUES (900, 'BE123', '2025-05-12', '2025-05-12', '-1210.00', 'EUR', 'test')"
    )
    conn.execute(
        "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
        "VALUES (900, 'unkdoc', '1210.00')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app()) as c:
        resp = c.get("/dashboard/vat/reclamation?year=2025")
    assert resp.status_code == 200
    assert [d.document_id for d in resp.context["claim_to_review"]] == ["unkdoc"]
    assert resp.context["claim_group"] is None
    assert '<details id="claim-questions">' in resp.text
    assert "Unknown state, time limit still open" in resp.text
    assert "Telecom Exemple" in resp.text
    assert "210.00" in resp.text
    assert "2028-12-31" in resp.text  # deadline from 2025 chargeability
    assert "no filing recorded" in resp.text  # own quarter has no filed return


def test_reclamation_page_keeps_presence_only_documents_out_of_the_totals(tmp_path, monkeypatch):
    """An unallocated UNKNOWN doc is listed as presence-only, never counted.

    The timebar tallies VAT only from documents matched to a bank line, never from mere
    document presence: never-paid invoices would inflate the UNKNOWN figures.
    """
    db_file = tmp_path / "dashboard_presence_only.db"
    fake = _make_local_get_connection(db_file)
    monkeypatch.setattr("komptine.db.get_connection", fake)
    monkeypatch.setattr("komptine.api.get_connection", fake)
    monkeypatch.setattr("komptine.dashboard.get_connection", fake)

    conn = fake()
    apply_schema(conn)
    seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
    conn.execute(
        "INSERT INTO documents "
        "(id, composite_hash, document_type, supplier_or_customer, document_number, "
        "document_date, amount_excl_vat, vat_amount, amount_incl_vat, source_file) "
        "VALUES ('unpaiddoc', 'ch4', 'purchase_invoice', 'Ghost Supplies', 'G-1', "
        "'2025-03-01', '1000.00', '210.00', '1210.00', 'f.pdf')"
    )
    conn.execute(
        "INSERT INTO document_vat_lines "
        "(document_id, vat_rate, base_amount, vat_amount, vat_grid_code) "
        "VALUES ('unpaiddoc', '0.21', '1000.00', '210.00', '82')"
    )
    conn.commit()
    conn.close()

    with TestClient(create_app()) as c:
        resp = c.get("/dashboard/vat/reclamation?year=2025")
    assert resp.status_code == 200
    assert resp.context["claim_to_review"] == []
    # The states-table footnote row and the per-document flag are both present…
    assert "documentary presence only" in resp.text
    assert "presence only" in resp.text
    assert "Ghost Supplies" in resp.text
    # …and the counted candidate figure stays at zero.
    import re

    assert re.search(r"Quarter without a recorded filing ·\s*0\.00\s*€", resp.text)


class TestVatWriteOffDashboard:
    """State-D booking on the réclamation page: three-state, split-aware.

    The fixture builds one lost pool (chargeability 2021 → expiry 2024):
    doc A €100 VAT on 613 (fully deductible) + doc B €40 with no allocation
    (nature unknown → DNA by prudence) → total 140, deductible 100, DNA 40.
    """

    @pytest.fixture
    def vwo_app(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "vat_write_off.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)

        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        for doc_id, vat in (("wodoc1", "100.00"), ("wodoc2", "40.00")):
            conn.execute(
                "INSERT INTO documents (id, composite_hash, document_type, "
                "supplier_or_customer, document_number, document_date, amount_excl_vat, "
                "vat_amount, amount_incl_vat, source_file) "
                "VALUES (?, ?, 'purchase_invoice', 'Acme', ?, '2021-05-10', '1000.00', ?, "
                "'1210.00', 'f.pdf')",
                (doc_id, "ch-" + doc_id, "N-" + doc_id, vat),
            )
            # Deduction fact = the archived journal booking.
            conn.execute(
                "INSERT INTO accountant_journal_bookings (source, year, quarter, period, "
                "booking_no, document_number, deducted_vat, matched_document_id, match_method) "
                "VALUES ('accountant_journal', 2021, 2, '2021-Q2', ?, ?, ?, ?, 'document_number')",
                ("bk-" + doc_id, "N-" + doc_id, vat, doc_id),
            )
            conn.execute(
                "INSERT INTO document_vat_lines (document_id, vat_rate, base_amount, "
                "vat_amount, vat_grid_code) VALUES (?, '0.21', '1000.00', ?, '82')",
                (doc_id, vat),
            )
        conn.execute(
            "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, "
            "amount, currency, import_batch) "
            "VALUES (901, 'BE1', '2021-05-12', '2021-05-12', '-1210.00', 'EUR', 't')"
        )
        create_journal_entry(
            conn,
            "2021-05-12",
            "FIN",
            "Bank booking",
            [
                JournalEntryLine("613", Decimal("1210.00"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1210.00")),
            ],
            bank_transaction_id=901,
        )
        conn.execute(
            "INSERT INTO allocations (bank_transaction_id, document_id, allocated_amount) "
            "VALUES (901, 'wodoc1', '1210.00')"
        )
        conn.commit()
        conn.close()
        return create_app()

    @pytest.fixture
    def vwo_client(self, vwo_app):
        with TestClient(vwo_app) as c:
            yield c

    def test_due_state_shows_split_and_booking_form(self, vwo_client):
        resp = vwo_client.get("/dashboard/vat/reclamation")
        assert resp.status_code == 200
        assert "Time bar 2024 — to book" in resp.text
        assert "140.00" in resp.text  # pool total
        assert "100.00" in resp.text  # deductible slice (6403)
        assert "40.00" in resp.text  # DNA slice (6404), incl. the unresolved doc
        assert "the books cannot split (no booked nature" in resp.text
        assert 'action="/dashboard/vat/write-off"' in resp.text

    def test_booking_requires_a_basis(self, vwo_client):
        resp = vwo_client.post(
            "/dashboard/vat/write-off",
            data={"expiry_year": "2024", "basis": " "},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "basis" in resp.text

    def test_book_then_page_flips_to_booked_and_entry_links_back(self, vwo_client, tmp_path):
        from komptine.vat import load_vat_write_off

        resp = vwo_client.post(
            "/dashboard/vat/write-off",
            data={"expiry_year": "2024", "basis": "délai art. 4 AR n°3 expiré"},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        conn = _make_local_get_connection(tmp_path / "vat_write_off.db")()
        try:
            wo = load_vat_write_off(conn, 2024)
            assert wo.amount == Decimal("140.00")
            assert wo.deductible_amount == Decimal("100.00")
            assert wo.dna_amount == Decimal("40.00")
            entry_date = conn.execute(
                "SELECT entry_date FROM journal_entries WHERE id = ?", (wo.entry_id,)
            ).fetchone()["entry_date"]
            assert entry_date == "2024-12-31"
        finally:
            conn.close()

        page = vwo_client.get("/dashboard/vat/reclamation").text
        assert "Time bar 2024 — booked" in page
        assert f"/dashboard/journal/{wo.entry_id}" in page
        assert "Time bar 2024 — to book" not in page

        entry_page = vwo_client.get(f"/dashboard/journal/{wo.entry_id}").text
        assert "Write-off TVA" in entry_page
        assert "/dashboard/vat/reclamation" in entry_page

    def test_delete_reverses_and_page_returns_to_due(self, vwo_client, tmp_path):
        from komptine.vat import load_vat_write_off

        vwo_client.post(
            "/dashboard/vat/write-off",
            data={"expiry_year": "2024", "basis": "forclos"},
            follow_redirects=False,
        )
        resp = vwo_client.post(
            "/dashboard/vat/write-off/delete",
            data={"expiry_year": "2024", "reason": "re-dimensionnement"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        conn = _make_local_get_connection(tmp_path / "vat_write_off.db")()
        try:
            assert load_vat_write_off(conn, 2024) is None
        finally:
            conn.close()
        page = vwo_client.get("/dashboard/vat/reclamation").text
        assert "Time bar 2024 — to book" in page

    def test_a_booked_write_off_says_what_it_would_be_today(self, vwo_client, tmp_path):
        """Also when nothing is left to lose: the page is the only place that says it."""
        vwo_client.post(
            "/dashboard/vat/write-off",
            data={"expiry_year": "2024", "basis": "expired"},
            follow_redirects=False,
        )
        assert "recomputed today" not in vwo_client.get("/dashboard/vat/reclamation").text
        conn = _make_local_get_connection(tmp_path / "vat_write_off.db")()
        try:
            conn.execute("UPDATE documents SET is_void = 1 WHERE id = 'wodoc2'")
            conn.commit()
            page = vwo_client.get("/dashboard/vat/reclamation").text
            assert "the pool recomputed today (100.00 €) differs" in page
            assert "cancel the entry and book again what is left" in page
            conn.execute("UPDATE documents SET is_void = 1 WHERE id = 'wodoc1'")
            conn.commit()
            page = vwo_client.get("/dashboard/vat/reclamation").text
            assert "nothing is left to write off today" in page
            assert "book again" not in page
            assert 'action="/dashboard/vat/write-off/delete"' in page
        finally:
            conn.close()

    def test_a_closed_year_corrects_its_write_off_in_the_open_year(self, vwo_client, tmp_path):
        """Its entry cannot be deleted: the page does not offer to cancel it."""
        from komptine.exceptions import YearClosedError
        from komptine.vat import delete_vat_write_off

        vwo_client.post(
            "/dashboard/vat/write-off",
            data={"expiry_year": "2024", "basis": "expired"},
            follow_redirects=False,
        )
        conn = _make_local_get_connection(tmp_path / "vat_write_off.db")()
        try:
            conn.execute(
                "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, "
                "pnl_json, trial_balance_json, vat_snapshots_json) "
                "VALUES (2024, '2025-04-01', 'tester', '{}', '{}', '{}', '{}')"
            )
            conn.execute("UPDATE documents SET is_void = 1 WHERE id = 'wodoc2'")
            conn.commit()
            with pytest.raises(YearClosedError):
                delete_vat_write_off(conn, 2024, username="tester", reason="resize")
            conn.rollback()
        finally:
            conn.close()
        page = vwo_client.get("/dashboard/vat/reclamation").text
        assert "the pool recomputed today (100.00 €) differs" in page
        assert "Year 2024 is closed: the entry stays as booked" in page
        assert "the difference is corrected in the open year" in page
        assert "cancel the entry" not in page
        assert 'action="/dashboard/vat/write-off/delete"' not in page


class TestFyStartValidation:
    """``fy_start`` accepts a YEAR and nothing else.

    A fiscal exercise starts on 1 January — the year-group model is
    calendar-year granular, so a mid-year start has no meaning and would
    disagree with Cadre I, the by-year matrix and the XBRL contexts. A
    parameter pasted into ``f"{fy_start}-01-01"`` would turn a full date into the
    malformed ``2020-04-23-01-01`` which, compared as TEXT against ISO dates, sorts
    just after ``2020-04-23`` and quietly starts the period a day late instead of erroring.
    """

    def test_year_opens_january_first(self, client):
        resp = client.get("/dashboard/pnl?year=2021&fy_start=2020")
        assert resp.status_code == 200
        assert "2020-01-01 to 2021-12-31" in resp.text

    @pytest.mark.parametrize(
        "bad",
        [
            "2020-04-23",  # a full date is NOT accepted — no mid-year start
            "2020-01-01",
            "2020-1234567",  # digits after the year
            "2020-04",
            "20-04-23",
            "2020/04/23",
            "avril",
            "0",
            "20200",
        ],
    )
    def test_anything_but_a_year_is_rejected(self, client, bad):
        resp = client.get(f"/dashboard/pnl?year=2021&fy_start={bad}")
        assert resp.status_code == 400, f"{bad!r} must be refused, not silently reinterpreted"

    def test_fy_start_after_the_selected_year_is_rejected(self, client):
        resp = client.get("/dashboard/pnl?year=2021&fy_start=2022")
        assert resp.status_code == 400

    def test_absent_fy_start_uses_the_calendar_year(self, client):
        assert client.get("/dashboard/pnl?year=2021").status_code == 200

    def test_pnl_by_entity_validates_identically(self, client):
        assert client.get("/dashboard/pnl-by-entity?year=2021&fy_start=2020").status_code == 200
        assert (
            client.get("/dashboard/pnl-by-entity?year=2021&fy_start=2020-04-23").status_code == 400
        )


class TestPnlExerciseAware:
    """The P&L page spans the fiscal EXERCISE, not the calendar year.

    A long first exercise is one income statement and its tax lands on the end
    year. Showing calendar-2021 revenue against the whole
    2020–2021 exercise's tax would make its net result contradict Cadre I by the
    stub year's loss.
    """

    @pytest.fixture
    def merged_client(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "pnl_merged.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)
        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('pnl_year_groups', '[[2020, 2021]]')"
        )
        create_journal_entry(
            conn,
            "2020-12-01",
            "ACH",
            "Stub-year cost",
            [
                JournalEntryLine("611", Decimal("1000"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1000")),
            ],
        )
        create_journal_entry(
            conn,
            "2021-06-01",
            "VEN",
            "Sale",
            [
                JournalEntryLine("550", Decimal("40000"), Decimal("0")),
                JournalEntryLine("700", Decimal("0"), Decimal("40000")),
            ],
        )
        conn.commit()
        conn.close()
        with TestClient(create_app()) as c:
            yield c

    def test_stub_year_redirects_to_the_exercise_end(self, merged_client):
        resp = merged_client.get("/dashboard/pnl?year=2020", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/dashboard/pnl?year=2021"

    def test_end_year_opens_on_the_exercise_start(self, merged_client):
        resp = merged_client.get("/dashboard/pnl?year=2021")
        assert resp.status_code == 200
        assert "2020-01-01 to 2021-12-31" in resp.text
        # The stub year's cost is in the statement, so it reconciles to Cadre I.
        assert "39" in resp.text  # 40,000 sale less the 1,000 stub-year cost

    def test_ungrouped_year_is_unaffected(self, client):
        resp = client.get("/dashboard/pnl?year=2021")
        assert resp.status_code == 200
        assert "2020-01-01" not in resp.text

    def test_explicit_fy_start_still_overrides(self, merged_client):
        resp = merged_client.get("/dashboard/pnl?year=2021&fy_start=2021")
        assert resp.status_code == 200
        assert "2021-01-01 to 2021-12-31" in resp.text

    def test_biztax_refuses_fy_start(self, merged_client):
        """The exercise comes from pnl_year_groups — silently ignoring the
        parameter would be the same lie as the malformed fy_start it replaced."""
        resp = merged_client.get("/dashboard/biztax?year=2021&fy_start=2020")
        assert resp.status_code == 400
        assert "pnl_year_groups" in resp.json()["detail"]

    def test_biztax_banners_a_merged_exercise(self, merged_client):
        resp = merged_client.get("/dashboard/biztax?year=2021")
        assert resp.status_code == 200
        assert 'class="bt-exercise-banner"' in resp.text
        assert "2020" in resp.text and "2021" in resp.text

    def test_biztax_has_no_banner_for_a_single_year_exercise(self, merged_client):
        resp = merged_client.get("/dashboard/biztax?year=2022")
        assert resp.status_code == 200
        assert 'class="bt-exercise-banner"' not in resp.text

    def test_by_entity_spans_the_same_exercise(self, merged_client):
        """Same income statement, cut by entity — not two pages, two answers."""
        resp = merged_client.get("/dashboard/pnl-by-entity?year=2021")
        assert resp.status_code == 200
        assert "2020-01-01 to 2021-12-31" in resp.text

    def test_by_entity_stub_year_redirects_to_the_exercise_end(self, merged_client):
        resp = merged_client.get("/dashboard/pnl-by-entity?year=2020", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/dashboard/pnl-by-entity?year=2021"

    def test_by_entity_explicit_fy_start_still_overrides(self, merged_client):
        resp = merged_client.get("/dashboard/pnl-by-entity?year=2021&fy_start=2021")
        assert resp.status_code == 200
        assert "2021-01-01 to 2021-12-31" in resp.text


class TestFyStartLinkRoundTrip:
    """Every ``fy_start`` a page EMITS must be one the app ACCEPTS.

    ``_parse_fy_start`` takes four digits only, so the templates must not re-emit
    ``ctx["fy_start"]`` — the resolved ``YYYY-01-01`` — or the P&L page's own
    "By entity" link would return 400, on a merged first exercise even with no user
    input at all, the range being auto-derived.  ``TestFyStartValidation`` pins the
    parser; this class pins the links.
    """

    @staticmethod
    def _fy_start_links(html: str) -> list[str]:
        import re as _re

        return [
            _re.sub(r"&amp;", "&", href)
            for href in _re.findall(r'href="(/dashboard/[^"]*fy_start=[^"]*)"', html)
        ]

    def test_pnl_links_are_followable(self, client):
        resp = client.get("/dashboard/pnl?year=2021&fy_start=2020")
        assert resp.status_code == 200
        links = self._fy_start_links(resp.text)
        assert links, "the page must still propagate the range to its sibling views"
        for href in links:
            assert client.get(href).status_code == 200, href

    def test_pnl_by_entity_links_are_followable(self, client):
        resp = client.get("/dashboard/pnl-by-entity?year=2021&fy_start=2020")
        assert resp.status_code == 200
        links = self._fy_start_links(resp.text)
        assert links
        for href in links:
            assert client.get(href).status_code == 200, href

    def test_links_carry_the_year_not_the_resolved_date(self, client):
        resp = client.get("/dashboard/pnl?year=2021&fy_start=2020")
        assert "fy_start=2020-01-01" not in resp.text
        assert "fy_start=2020" in resp.text

    def test_no_parameter_when_the_range_is_the_calendar_year(self, client):
        resp = client.get("/dashboard/pnl?year=2021")
        assert "fy_start=" not in resp.text


class TestXbrlExportFyStart:
    """The XBRL download routes validate ``fy_start`` too.

    They pasted it into ``f"{fy_start}-01-01"``, so ``fy_start=2020-04-23``
    became ``"2020-04-23-01-01"`` — which TEXT-compares just past the intended
    date and silently shifts the EXPORTED filing period.  Low likelihood,
    high consequence: the figure lands in a deposited filing.
    """

    @pytest.mark.parametrize(
        "path",
        [
            "/dashboard/export",
            "/dashboard/export/annual-accounts.xbrl",
            "/dashboard/export/annual-accounts.html",
        ],
    )
    def test_a_full_date_is_refused(self, client, path):
        resp = client.get(f"{path}?year=2021&fy_start=2020-04-23")
        assert resp.status_code == 400, f"{path} must refuse a mid-year start, not shift the period"

    @pytest.mark.parametrize(
        "path",
        [
            "/dashboard/export",
            "/dashboard/export/annual-accounts.xbrl",
            "/dashboard/export/annual-accounts.html",
        ],
    )
    def test_a_year_is_still_accepted(self, client, path):
        assert client.get(f"{path}?year=2021&fy_start=2020").status_code != 400


class TestXbrlDownloadSpinner:
    """Generating a filing takes seconds, so the click must show a spinner.

    A plain ``<a download>`` gives no feedback at all (the global loading
    overlay deliberately skips download links, since the browser fires no
    completion event), so both cards are fetched by JS instead.
    """

    @pytest.mark.parametrize(
        "page", ["/dashboard/export?year=2021", "/dashboard/year-end?year=2021"]
    )
    def test_the_shared_script_loads_before_the_page_calls_it(self, client, page):
        """The tabs of these two pages are set up by ``initHubTabs`` while the page loads:
        loaded after the page's own script, the function did not exist yet and no tab opened."""
        text = client.get(page).text
        assert "initHubTabs(" in text
        assert text.index("/static/app.js") < text.index("initHubTabs(")
        assert text.index("/static/app.js") < text.index("</head>")

    def test_both_cards_carry_the_fetch_hook(self, client):
        resp = client.get("/dashboard/export?year=2021")
        assert resp.status_code == 200
        for path in ("annual-accounts.xbrl", "annual-accounts.html"):
            marker = f'href="/dashboard/export/{path}?'
            idx = resp.text.index(marker)
            card = resp.text[idx : idx + 400]
            assert "js-xbrl-download" in card, path
            assert "xbrl-dl-spinner" in card, path

    def test_the_page_has_an_inline_error_box(self, client):
        """A 409 (identification incomplete) is shown in place, not navigated to."""
        resp = client.get("/dashboard/export?year=2021")
        assert 'id="xbrl-dl-error"' in resp.text


class TestNoPayrollDeclarationOnYearEnd:
    """The year-end page is where "did we pay wages this year?" gets answered.

    The books cannot show the answer — a company without staff still pays the
    social secretariat on account 62 — so deriving it would make the audit gate
    circular.
    """

    @pytest.fixture
    def payroll_client(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "no_payroll.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)
        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        create_journal_entry(
            conn,
            "2022-03-01",
            "FIN",
            "Bank: Social insurance fund",
            [
                JournalEntryLine("62", Decimal("868"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("868")),
            ],
        )
        conn.commit()
        conn.close()
        with TestClient(create_app()) as c:
            yield c

    def test_year_with_62_activity_offers_the_answer(self, payroll_client):
        resp = payroll_client.get("/dashboard/year-end?year=2022")
        assert resp.status_code == 200
        assert "No payroll in 2022" in resp.text

    def test_declaring_shows_the_reason_and_hides_the_button(self, payroll_client):
        resp = payroll_client.post(
            "/wage-reconciliation/no-payroll",
            json={"year": 2022, "reason": "Payments on 62 that are not wages; no staff"},
        )
        assert resp.status_code == 200, resp.text

        page = payroll_client.get("/dashboard/year-end?year=2022")
        assert "declared payroll-free" in page.text
        assert "no staff" in page.text
        assert "No payroll in 2022" not in page.text

    def test_withdrawal_restores_the_question(self, payroll_client):
        payroll_client.post(
            "/wage-reconciliation/no-payroll",
            json={"year": 2022, "reason": "No staff"},
        )
        resp = payroll_client.delete("/wage-reconciliation/no-payroll/2022")
        assert resp.status_code == 200, resp.text

        page = payroll_client.get("/dashboard/year-end?year=2022")
        assert "declared payroll-free" not in page.text
        assert "No payroll in 2022" in page.text

    def test_year_without_62_activity_is_not_asked(self, payroll_client):
        resp = payroll_client.get("/dashboard/year-end?year=2023")
        assert resp.status_code == 200
        assert "No payroll in 2023" not in resp.text


class TestWageReconciliationCardLinks:
    """Each item the year-end wage reconciliation card lists links to its page.

    A pay slip linked to ``/dashboard/documents/<id>``, a route that does not
    exist, so the link answered 404.
    """

    PAY_SLIP_ID = "b" * 32

    @pytest.fixture
    def wage_client(self, tmp_path, monkeypatch):
        from komptine.journal import JournalEntryLine, create_journal_entry

        db_file = tmp_path / "wage_card.db"
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.api.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)
        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        payroll = conn.execute(
            "INSERT INTO entities (name) VALUES ('Secrétariat social Exemple')"
        ).lastrowid
        conn.execute(
            "INSERT INTO company_info (key, value) VALUES ('payroll_entity_id', ?)",
            (str(payroll),),
        )
        # A pay slip no payment matches, and a payment booked outside 62.
        conn.execute(
            "INSERT INTO documents (id, composite_hash, document_type, supplier_or_customer, "
            " document_number, document_date, amount_excl_vat, vat_amount, amount_incl_vat, "
            " source_file, description, entity_id) "
            "VALUES (?, 'ch-wage-card-slip', 'purchase_invoice', 'Secrétariat social Exemple', "
            " 'SLIP-1', '2024-03-31', '1500.00', '0', '1500.00', 'x.pdf', 'Salaire mars', ?)",
            (self.PAY_SLIP_ID, payroll),
        )
        conn.execute(
            "INSERT INTO bank_transactions (id, bank_account, tx_date, booking_date, amount, "
            " currency, counterparty_name, import_batch, entity_id) "
            "VALUES (70, 'BE123', '2024-04-05', '2024-04-05', '-250.00', 'EUR', "
            " 'Secrétariat social Exemple', 'test', ?)",
            (payroll,),
        )
        create_journal_entry(
            conn,
            "2024-04-05",
            "FIN",
            "Bank: payroll",
            [
                JournalEntryLine("6130", Decimal("250"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("250")),
            ],
            bank_transaction_id=70,
        )
        conn.commit()
        conn.close()
        with TestClient(create_app()) as c:
            yield c

    def test_each_link_opens_its_page(self, wage_client):
        page = wage_client.get("/dashboard/year-end?year=2024")
        assert page.status_code == 200
        slip = re.findall(r'<a href="([^"]+)">' + self.PAY_SLIP_ID[:12] + "…</a>", page.text)
        payment = re.findall(r'<a href="([^"]+)">70</a>', page.text)
        assert len(slip) == 1, "the card lists the pay slip once"
        assert len(payment) == 1, "the card lists the payment once"

        opened = wage_client.get(slip[0])
        assert opened.status_code == 200, slip[0]
        assert "SLIP-1" in opened.text
        assert wage_client.get(payment[0]).status_code == 200, payment[0]


class TestWageDebugRedistributionChecksum:
    """The checksum compares the redistribution's NET movement on 62.

    Summing only the debit column overstated it by every credit line in the
    breakdown — the 740/744 subsidies and ONSS reductions, the 44x/45x
    provisions — so the check was red on every redistribution, each of
    which clears its theoretical 62 balance to the cent. A permanently-red
    checksum teaches the reader to ignore it.
    """

    def _conn(self, tmp_path, monkeypatch, name):
        db_file = tmp_path / name
        fake = _make_local_get_connection(db_file)
        monkeypatch.setattr("komptine.db.get_connection", fake)
        monkeypatch.setattr("komptine.dashboard.get_connection", fake)
        conn = fake()
        apply_schema(conn)
        seed_accounts(conn, Path(__file__).parent.parent / "data" / "pcmn_accounts.csv")
        return conn

    def test_credit_lines_in_the_breakdown_do_not_break_the_checksum(self, tmp_path, monkeypatch):
        from komptine.dashboard import _compute_wage_debug
        from komptine.journal import JournalEntryLine, create_journal_entry
        from komptine.year_close import get_wage_redistribution

        conn = self._conn(tmp_path, monkeypatch, "wage_debug.db")
        # Cash through 62 during the year: this is the theoretical to clear.
        create_journal_entry(
            conn,
            "2022-03-01",
            "FIN",
            "Bank: Social secretariat",
            [
                JournalEntryLine("62", Decimal("1000.00"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1000.00")),
            ],
        )
        # The ventilation: gross expense lines, a subsidy CREDIT (ONSS
        # reduction) and a VAT debit — debits sum to 1150, but only 1000
        # leaves account 62.
        entry_id = create_journal_entry(
            conn,
            "2022-12-31",
            "OD",
            "Ventilation rémunérations 2022–2022",
            [
                JournalEntryLine("620", Decimal("1100.00"), Decimal("0")),
                JournalEntryLine("411", Decimal("50.00"), Decimal("0")),
                JournalEntryLine("740", Decimal("0"), Decimal("150.00")),
                JournalEntryLine("62", Decimal("0"), Decimal("1000.00")),
            ],
        )
        conn.execute(
            "INSERT INTO wage_redistributions (year, entry_id) VALUES (2022, ?)",
            (entry_id,),
        )
        conn.commit()

        debug = _compute_wage_debug(conn, 2022, get_wage_redistribution(conn, 2022))
        assert debug["secretariat_theoretical"] == Decimal("1000.00")
        # The net cleared off 62 — not the 1150 debit column.
        assert debug["redist_total"] == Decimal("1000.00")
        assert debug["redist_matches"] is True
        conn.close()

    def test_a_genuine_shortfall_still_shows_red(self, tmp_path, monkeypatch):
        from komptine.dashboard import _compute_wage_debug
        from komptine.journal import JournalEntryLine, create_journal_entry
        from komptine.year_close import get_wage_redistribution

        conn = self._conn(tmp_path, monkeypatch, "wage_debug_bad.db")
        create_journal_entry(
            conn,
            "2022-03-01",
            "FIN",
            "Bank: Social secretariat",
            [
                JournalEntryLine("62", Decimal("1000.00"), Decimal("0")),
                JournalEntryLine("550", Decimal("0"), Decimal("1000.00")),
            ],
        )
        entry_id = create_journal_entry(
            conn,
            "2022-12-31",
            "OD",
            "Ventilation rémunérations 2022–2022",
            [
                JournalEntryLine("620", Decimal("900.00"), Decimal("0")),
                JournalEntryLine("62", Decimal("0"), Decimal("900.00")),
            ],
        )
        conn.execute(
            "INSERT INTO wage_redistributions (year, entry_id) VALUES (2022, ?)",
            (entry_id,),
        )
        conn.commit()

        debug = _compute_wage_debug(conn, 2022, get_wage_redistribution(conn, 2022))
        assert debug["secretariat_theoretical"] == Decimal("1000.00")
        assert debug["redist_total"] == Decimal("900.00")
        assert debug["redist_matches"] is False
        conn.close()

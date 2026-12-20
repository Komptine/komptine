"""Tests for the Stripe payout reconciliation."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.exceptions import ValidationError
from komptine.stripe_payouts import (
    build_payout_plan,
    id_core,
    parse_fees_csv,
    parse_reconciliation_csv,
)

RECON_HEADER = (
    '"automatic_payout_id","automatic_payout_effective_at","balance_transaction_id",'
    '"created","available_on","currency","gross","fee","net","reporting_category",'
    '"description"\n'
)
FEES_HEADER = (
    '"balance_transaction_id","amount","tax","currency","incurred_at","fee_category",'
    '"feature_name"\n'
)


def _recon_row(payout, date, txn, created, gross, fee, net, cat="charge"):
    return (
        f'"{payout}","{date} 00:00:00","{txn}","{created} 10:00:00","{date} 00:00:00",'
        f'"eur","{gross}","{fee}","{net}","{cat}","Order for Event"\n'
    )


def _fee_row(txn, amount, cat="PAYMENT_PROCESSING_FEES", feature="Card payments - Stripe fee"):
    return f'"{txn}","{amount}","0","eur","2019-06-07 00:00:00","{cat}","{feature}"\n'


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


@pytest.fixture
def bank_conn(db_conn):
    db_conn.execute(
        "INSERT INTO accounts (code, label, account_type) VALUES ('5502', 'Banque EUR', 'asset')"
    )
    db_conn.execute(
        "INSERT INTO bank_accounts (iban, currency, account_code) VALUES ('BE00', 'EUR', '5502')"
    )
    return db_conn


def _add_tx(conn, tx_id, date, amount):
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, currency, tx_date, booking_date, amount, bank_ref, import_batch) "
        "VALUES (?, 'BE00', 'EUR', ?, ?, ?, ?, 'test')",
        (tx_id, date, date, str(amount), f"ref{tx_id}"),
    )


# --- id join key ---


def test_id_core_shared_across_object_types():
    assert id_core("ch_3CCCCCCCCCCCCCC1AAAAAAAA") == "3CCCCCCCCCCCCCC1"
    assert id_core("pi_3CCCCCCCCCCCCCC1BBBBBBBB") == "3CCCCCCCCCCCCCC1"
    assert id_core("txn_3CCCCCCCCCCCCCC1CCCCCCCC") == "3CCCCCCCCCCCCCC1"


def test_id_core_rejects_junk():
    assert id_core("") is None
    assert id_core("ch_short") is None


# --- parsing ---


def test_parse_reconciliation_skips_unsettled_rows(tmp_path):
    text = RECON_HEADER
    text += _recon_row(
        "po_1", "2020-02-09", "txn_3AAAAAAAAAAAAAA1", "2020-01-12", "60.00", "1.15", "58.85"
    )
    text += _recon_row(
        "", "2020-02-09", "txn_3BBBBBBBBBBBBBB1", "2020-01-13", "10.00", "0.00", "10.00"
    )
    items = parse_reconciliation_csv(_write(tmp_path, "r.csv", text))
    assert len(items) == 1
    assert items[0].payout_id == "po_1"
    assert items[0].gross == Decimal("60.00")


def test_parse_reconciliation_rejects_empty(tmp_path):
    with pytest.raises(ValidationError, match="No settled payout rows"):
        parse_reconciliation_csv(_write(tmp_path, "r.csv", RECON_HEADER))


def test_parse_fees_flags_application_fees(tmp_path):
    text = FEES_HEADER
    text += _fee_row("txn_3AAAAAAAAAAAAAA1", "1.15")
    text += _fee_row("txn_3BBBBBBBBBBBBBB1", "1.00", cat="EXTERNAL_FEES", feature="Application fee")
    fees = parse_fees_csv(_write(tmp_path, "f.csv", text))
    assert [f.is_application_fee for f in fees] == [False, True]


# --- planning ---


def test_build_plan_reconciles_to_the_bank(bank_conn, tmp_path):
    _add_tx(bank_conn, 1, "2020-02-12", "1605.05")
    text = RECON_HEADER
    text += _recon_row(
        "po_1", "2020-02-09", "txn_3AAAAAAAAAAAAAA1", "2020-01-12", "850.00", "13.00", "837.00"
    )
    text += _recon_row(
        "po_1", "2020-02-09", "txn_3BBBBBBBBBBBBBB1", "2020-01-13", "780.00", "11.95", "768.05"
    )
    plans = build_payout_plan(bank_conn, parse_reconciliation_csv(_write(tmp_path, "r.csv", text)))
    assert len(plans) == 1
    p = plans[0]
    assert p.bank_tx_id == 1
    assert p.charges_gross == Decimal("1630.00")
    assert p.refunds_gross == Decimal("0")
    assert p.total_fee == Decimal("24.95")


def test_build_plan_handles_refunds(bank_conn, tmp_path):
    _add_tx(bank_conn, 1, "2019-07-03", "447.00")
    text = RECON_HEADER
    text += _recon_row(
        "po_1", "2019-07-01", "txn_3AAAAAAAAAAAAAA1", "2019-06-01", "500.00", "3.00", "497.00"
    )
    text += _recon_row(
        "po_1",
        "2019-07-01",
        "txn_3AAAAAAAAAAAAAA2",
        "2019-06-05",
        "-50.00",
        "0.00",
        "-50.00",
        "refund",
    )
    plans = build_payout_plan(bank_conn, parse_reconciliation_csv(_write(tmp_path, "r.csv", text)))
    p = plans[0]
    assert p.charges_gross == Decimal("500.00")
    assert p.refunds_gross == Decimal("50.00")
    assert p.total_fee == Decimal("3.00")


def test_refund_sharing_a_charge_core_does_not_double_count_the_fee(bank_conn, tmp_path):
    """A refund's balance transaction shares the charge's id core."""
    _add_tx(bank_conn, 1, "2019-07-03", "447.00")
    text = RECON_HEADER
    text += _recon_row(
        "po_1", "2019-07-01", "txn_3SAMECORESAMECO1", "2019-06-01", "500.00", "3.00", "497.00"
    )
    text += _recon_row(
        "po_1",
        "2019-07-01",
        "txn_3SAMECORESAMECO2",
        "2019-06-05",
        "-50.00",
        "0.00",
        "-50.00",
        "refund",
    )
    fees = parse_fees_csv(
        _write(tmp_path, "f.csv", FEES_HEADER + _fee_row("txn_3SAMECORESAMECO1", "3.00"))
    )
    plans = build_payout_plan(
        bank_conn, parse_reconciliation_csv(_write(tmp_path, "r.csv", text)), fees
    )
    assert plans[0].total_fee == Decimal("3.00")


def test_build_plan_splits_application_fee(bank_conn, tmp_path):
    _add_tx(bank_conn, 1, "2019-04-03", "97.00")
    text = RECON_HEADER + _recon_row(
        "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
    )
    fees_text = FEES_HEADER
    fees_text += _fee_row("txn_3AAAAAAAAAAAAAA1", "2.00")
    fees_text += _fee_row(
        "txn_3AAAAAAAAAAAAAA1", "1.00", cat="EXTERNAL_FEES", feature="Application fee"
    )
    plans = build_payout_plan(
        bank_conn,
        parse_reconciliation_csv(_write(tmp_path, "r.csv", text)),
        parse_fees_csv(_write(tmp_path, "f.csv", fees_text)),
    )
    assert plans[0].application_fee == Decimal("1.00")
    assert plans[0].stripe_fee == Decimal("2.00")


def test_build_plan_refuses_when_no_bank_transaction_matches(bank_conn, tmp_path):
    text = RECON_HEADER + _recon_row(
        "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
    )
    with pytest.raises(ValidationError, match="no bank transaction"):
        build_payout_plan(bank_conn, parse_reconciliation_csv(_write(tmp_path, "r.csv", text)))


def test_build_plan_refuses_an_ambiguous_bank_match(bank_conn, tmp_path):
    _add_tx(bank_conn, 1, "2019-04-03", "97.00")
    _add_tx(bank_conn, 2, "2019-04-04", "97.00")
    text = RECON_HEADER + _recon_row(
        "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
    )
    with pytest.raises(ValidationError, match="matches several bank transactions"):
        build_payout_plan(bank_conn, parse_reconciliation_csv(_write(tmp_path, "r.csv", text)))


def test_build_plan_refuses_application_fees_above_the_reconciled_total(bank_conn, tmp_path):
    _add_tx(bank_conn, 1, "2019-04-03", "97.00")
    text = RECON_HEADER + _recon_row(
        "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
    )
    fees_text = FEES_HEADER + _fee_row(
        "txn_3AAAAAAAAAAAAAA1", "9.00", cat="EXTERNAL_FEES", feature="Application fee"
    )
    with pytest.raises(ValidationError, match="exceed the reconciled fee total"):
        build_payout_plan(
            bank_conn,
            parse_reconciliation_csv(_write(tmp_path, "r.csv", text)),
            parse_fees_csv(_write(tmp_path, "f.csv", fees_text)),
        )


# --- VAT nature split ---


def test_classify_item_by_nature():
    from komptine.stripe_payouts import (
        DEFAULT_ITEM_WORDS,
        NATURE_ACCESS,
        NATURE_ACCOMMODATION,
        NATURE_ACTIVITY,
        NATURE_DONATION,
        classify_item,
    )

    def nature(label):
        return classify_item(label, DEFAULT_ITEM_WORDS)

    assert nature("Entrance - Day ticket") == NATURE_ACCESS
    assert nature("Entry to the event") == NATURE_ACCESS
    assert nature("Accommodation - Two nights") == NATURE_ACCOMMODATION
    assert nature("Activities - Guided tour") == NATURE_ACTIVITY
    assert nature("Voluntary donation") == NATURE_DONATION
    # Unknown -> standard rate, never a reduced one.
    assert nature("Mystery extra") == NATURE_ACTIVITY


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("Entrée journée", "access"),
        ("Droit d'accès au site", "access"),
        ("Droit d’accès au site", "access"),
        ("Toegang dagticket", "access"),
        ("Inkom volwassene", "access"),
        ("Entreeticket", "access"),
        ("Hébergement deux nuits", "accommodation"),
        ("Logement, chambre double", "accommodation"),
        ("Logies weekend", "accommodation"),
        ("Donatie", "donation"),
        ("Donation libre", "donation"),
        ("Atelier poterie", "activity"),
    ],
)
def test_the_default_words_name_the_legal_categories_in_french_and_dutch(label, expected):
    from komptine.stripe_payouts import DEFAULT_ITEM_WORDS, classify_item

    assert classify_item(label, DEFAULT_ITEM_WORDS) == expected


def test_a_label_with_words_of_several_natures_takes_the_first_of_the_order():
    """Donation, then access, then accommodation, whichever table the words come from."""
    from komptine.stripe_payouts import DEFAULT_ITEM_WORDS, classify_item

    words = {**DEFAULT_ITEM_WORDS, "package a": "accommodation", "pass b": "access"}
    assert classify_item("Entrance + Package A", words) == "access"
    assert classify_item("Package A + Pass B", words) == "access"
    assert classify_item("Pass B with a donation", words) == "donation"
    assert classify_item("Logement + Pass B", words) == "access"


def test_the_company_words_are_merged_with_the_defaults(db_conn):
    from komptine.company import set_company
    from komptine.stripe_payouts import DEFAULT_ITEM_WORDS, classify_item, item_natures

    assert item_natures(db_conn) == DEFAULT_ITEM_WORDS
    assert classify_item("Package A - two nights", item_natures(db_conn)) == "activity"
    set_company(
        db_conn,
        {"ticket_item_natures": "package a=accommodation,logies=donation"},
        username="tester",
    )
    words = item_natures(db_conn)
    assert classify_item("Package A - two nights", words) == "accommodation"
    assert classify_item("Entrance - Day ticket", words) == "access"  # the defaults stay
    assert words["logies"] == "donation"  # the company's own word wins over komptine's


def _order(core, *items, order_id="10000002"):
    from komptine.stripe_payouts import DEFAULT_ITEM_WORDS, Order, OrderItem, classify_item

    return Order(
        core=core,
        order_id=order_id,
        items=[
            OrderItem(lbl, Decimal(sub), classify_item(lbl, DEFAULT_ITEM_WORDS))
            for lbl, sub in items
        ],
    )


def test_vat_lines_access_at_six_percent():
    from komptine.stripe_payouts import vat_lines_for_charge

    lines, warn = vat_lines_for_charge(
        Decimal("50.00"), _order("c", ("Entrance - Day ticket", "50.00"))
    )
    assert warn is None
    assert lines == [(Decimal("0.06"), Decimal("47.17"), Decimal("2.83"), "01")]


def test_vat_lines_mixed_natures_readd_to_the_charge():
    from komptine.stripe_payouts import vat_lines_for_charge

    lines, warn = vat_lines_for_charge(
        Decimal("200.00"),
        _order(
            "c",
            ("Entrance - Day ticket", "100.00"),
            ("Activities - Guided tour", "60.00"),
            ("Voluntary donation", "40.00"),
        ),
    )
    assert warn is None
    assert sum(base + vat for _r, base, vat, _g in lines) == Decimal("200.00")
    by_grid = {g: (base, vat) for _r, base, vat, g in lines}
    assert by_grid["01"] == (Decimal("94.34"), Decimal("5.66"))
    assert by_grid["03"] == (Decimal("49.59"), Decimal("10.41"))
    # A donation is outside the scope: no rate, no VAT, a non-VAT grid.
    assert by_grid["OTHER"] == (Decimal("40.00"), Decimal("0"))


def test_vat_lines_without_an_order_fall_back_to_access_and_warn():
    from komptine.stripe_payouts import vat_lines_for_charge

    lines, warn = vat_lines_for_charge(Decimal("50.00"), None)
    assert warn == "no ticketing order matched; whole charge treated as event access"
    assert lines[0][3] == "01"
    _, warn = vat_lines_for_charge(Decimal("50.00"), _order("c", ("Free extra", "0.00")))
    assert warn == "order has no positive items; whole charge treated as event access"


def test_vat_lines_scale_a_partial_capture_to_the_charge():
    from komptine.stripe_payouts import vat_lines_for_charge

    lines, warn = vat_lines_for_charge(
        Decimal("32.00"),
        _order("c", ("Entrance - Day ticket", "46.00"), ("Activities - Guided tour", "46.00")),
    )
    assert warn is not None and "scaled" in warn
    assert sum(base + vat for _r, base, vat, _g in lines) == Decimal("32.00")


def test_load_orders_parses_the_item_table():
    from komptine.stripe_payouts import (
        DEFAULT_ITEM_WORDS,
        NATURE_ACCESS,
        NATURE_DONATION,
        load_orders,
    )

    text = (
        "Order details\nOrder Id\n10000001\nName\nJean Exemple\n"
        "Transaction ID ch_3CCCCCCCCCCCCCC1AAAAAAAA - View in Stripe\n"
        "Item Price Fee Quantity Subtotal\n"
        "Entrance - Day ticket 50.00 0.00 2 100.00\n"
        "Voluntary donation 100.00 0.00 1 100.00\n"
        "Total\nEUR200.00\n"
    )
    orders = load_orders([text], DEFAULT_ITEM_WORDS)
    o = orders["3CCCCCCCCCCCCCC1"]
    assert o.order_id == "10000001"
    assert o.total == Decimal("200.00")
    assert [i.nature for i in o.items] == [NATURE_ACCESS, NATURE_DONATION]


# --- booking ---

#: A synthetic prefix for the ticket documents' numbers (the company setting).
PREFIX = "EVT26"
#: An invented ticketing platform (the company setting).
PLATFORM = "Platform Example Ltd"


def _record_prefix(conn, prefix):
    from komptine.company import set_company

    set_company(
        conn,
        {"ticketing_platform": PLATFORM, "ticket_document_prefix": prefix},
        username="tester",
    )
    conn.commit()


def _booking_fixture(conn, prefix=PREFIX):
    """The accounts, the bank account and its payout credit; *prefix* None records none."""
    if prefix is not None:
        _record_prefix(conn, prefix)
    for code, label, typ in (
        ("5502", "Banque EUR", "asset"),
        ("499", "Compte d'attente", "asset"),
        ("656", "Frais de banque", "expense"),
        ("7000", "Ventes et prestations de services", "income"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO accounts (code, label, account_type) VALUES (?, ?, ?)",
            (code, label, typ),
        )
    conn.execute(
        "INSERT OR IGNORE INTO bank_accounts (iban, currency, account_code) "
        "VALUES ('BE00', 'EUR', '5502')"
    )
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, currency, tx_date, booking_date, amount, bank_ref, "
        "import_batch, account_code) "
        "VALUES (1, 'BE00', 'EUR', '2019-04-03', '2019-04-03', '97.00', 'r1', 'test', '5502')"
    )


def _one_payout(conn, tmp_path):
    from komptine.stripe_payouts import build_payout_plan

    text = RECON_HEADER + _recon_row(
        "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
    )
    return build_payout_plan(conn, parse_reconciliation_csv(_write(tmp_path, "r.csv", text)))


def test_import_dry_run_writes_nothing(db_conn, tmp_path):
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn)
    plans = _one_payout(db_conn, tmp_path)
    res = import_payouts(db_conn, plans, {}, income_account="7000", username="tester", dry_run=True)
    assert res.documents == 1
    assert db_conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    assert db_conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 0


def test_import_books_settlement_sales_and_fees(db_conn, tmp_path):
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn)
    orders = {"3AAAAAAAAAAAAAA1": _order("3AAAAAAAAAAAAAA1", ("Entrance - Day ticket", "100.00"))}
    import_payouts(
        db_conn,
        _one_payout(db_conn, tmp_path),
        orders,
        income_account="7000",
        username="tester",
        dry_run=False,
    )

    # The clearing account nets to zero: the batch is fully explained.
    row = db_conn.execute(
        "SELECT COALESCE(SUM(CAST(debit AS REAL)),0) d, COALESCE(SUM(CAST(credit AS REAL)),0) c "
        "FROM journal_entry_lines WHERE account_code = '499'"
    ).fetchone()
    assert round(row["d"] - row["c"], 2) == 0

    # Revenue is gross, not the net that hit the bank.
    rev = db_conn.execute(
        "SELECT COALESCE(SUM(CAST(credit AS REAL)),0) FROM journal_entry_lines "
        "WHERE account_code = '7000'"
    ).fetchone()[0]
    assert round(rev, 2) == 100.00

    fee = db_conn.execute(
        "SELECT COALESCE(SUM(CAST(debit AS REAL)),0) FROM journal_entry_lines "
        "WHERE account_code = '656'"
    ).fetchone()[0]
    assert round(fee, 2) == 3.00

    # The bank line became a transfer, and its document links live on the OD.
    accounts = {
        r[0]
        for r in db_conn.execute(
            "SELECT jel.account_code FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            "WHERE je.bank_transaction_id = 1"
        ).fetchall()
    }
    assert accounts == {"5502", "499"}
    assert db_conn.execute("SELECT COUNT(*) FROM entry_document_links").fetchone()[0] == 2


def test_fee_document_is_dated_when_incurred_not_when_paid_out(db_conn, tmp_path):
    """A payout early in a new quarter must not push its fee VAT into it."""
    from komptine.stripe_payouts import build_payout_plan

    _booking_fixture(db_conn)
    text = RECON_HEADER + _recon_row(
        "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
    )
    fees_text = FEES_HEADER + _fee_row("txn_3AAAAAAAAAAAAAA1", "3.00")
    plans = build_payout_plan(
        db_conn,
        parse_reconciliation_csv(_write(tmp_path, "r.csv", text)),
        parse_fees_csv(_write(tmp_path, "f.csv", fees_text)),
    )
    # _fee_row stamps incurred_at 2019-06-07; the payout is 2019-04-01.
    assert plans[0].fee_date == "2019-06-07"


def test_preflight_refuses_a_missing_account(db_conn, tmp_path):
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn)
    plans = _one_payout(db_conn, tmp_path)
    with pytest.raises(ValidationError, match="missing from the chart of accounts"):
        import_payouts(db_conn, plans, {}, income_account="7999", username="tester", dry_run=True)


def test_sale_documents_never_record_the_buyer_name(db_conn, tmp_path):
    """The counterparty is the platform, never the individual."""
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn)
    orders = {"3AAAAAAAAAAAAAA1": _order("3AAAAAAAAAAAAAA1", ("Entrance - Day ticket", "100.00"))}
    import_payouts(
        db_conn,
        _one_payout(db_conn, tmp_path),
        orders,
        income_account="7000",
        username="tester",
        dry_run=False,
    )
    rows = db_conn.execute(
        "SELECT supplier_or_customer, description FROM documents "
        "WHERE source_file = 'internal:stripe-ticket'"
    ).fetchall()
    assert rows
    for r in rows:
        assert r["supplier_or_customer"] == PLATFORM


# --- order id in the document number ---


def test_document_number_appends_the_order_id(db_conn, tmp_path):
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn)
    orders = {
        "3AAAAAAAAAAAAAA1": _order(
            "3AAAAAAAAAAAAAA1", ("Entrance - Day ticket", "100.00"), order_id="10000002"
        )
    }
    import_payouts(
        db_conn,
        _one_payout(db_conn, tmp_path),
        orders,
        income_account="7000",
        username="tester",
        dry_run=False,
    )
    num = db_conn.execute(
        "SELECT document_number FROM documents WHERE source_file = 'internal:stripe-ticket'"
    ).fetchone()["document_number"]
    assert num == "EVT26-3AAAAAAAAAAAAAA1:10000002"


def test_document_number_omits_the_suffix_when_the_order_is_unknown(db_conn, tmp_path):
    """No placeholder: a suffix present always means a resolved order."""
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn)
    import_payouts(
        db_conn,
        _one_payout(db_conn, tmp_path),
        {},
        income_account="7000",
        username="tester",
        dry_run=False,
    )
    num = db_conn.execute(
        "SELECT document_number FROM documents WHERE source_file = 'internal:stripe-ticket'"
    ).fetchone()["document_number"]
    assert num == "EVT26-3AAAAAAAAAAAAAA1"


def test_a_refund_is_numbered_with_the_prefix_and_r(db_conn, tmp_path):
    from komptine.stripe_payouts import build_payout_plan, import_payouts

    _booking_fixture(db_conn)
    _add_tx(db_conn, 2, "2019-07-03", "47.00")
    db_conn.execute("UPDATE bank_transactions SET account_code = '5502' WHERE id = 2")
    text = RECON_HEADER
    text += _recon_row(
        "po_2", "2019-07-01", "txn_3AAAAAAAAAAAAAA1", "2019-06-01", "100.00", "3.00", "97.00"
    )
    # A refund's balance transaction shares its charge's id core.
    text += _recon_row(
        "po_2",
        "2019-07-01",
        "txn_3AAAAAAAAAAAAAA1RRRRRRRR",
        "2019-06-05",
        "-50.00",
        "0.00",
        "-50.00",
        "refund",
    )
    plans = build_payout_plan(db_conn, parse_reconciliation_csv(_write(tmp_path, "r.csv", text)))
    orders = {
        "3AAAAAAAAAAAAAA1": _order(
            "3AAAAAAAAAAAAAA1", ("Entrance - Day ticket", "100.00"), order_id="10000002"
        )
    }
    import_payouts(db_conn, plans, orders, income_account="7000", username="tester", dry_run=False)
    numbers = {
        (r["document_type"], r["document_number"])
        for r in db_conn.execute(
            "SELECT document_type, document_number FROM documents "
            "WHERE source_file = 'internal:stripe-ticket'"
        )
    }
    assert numbers == {
        ("sale_invoice", "EVT26-3AAAAAAAAAAAAAA1:10000002"),
        ("credit_note_sale_reversal", "EVT26-R-3AAAAAAAAAAAAAA1:10000002"),
    }


# --- the prefix: a company setting ---


def _counts(conn) -> tuple[int, int]:
    return (
        conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0],
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_import_refuses_without_a_prefix(db_conn, tmp_path, dry_run):
    """No built-in prefix, no guess: the refusal names the command that records it."""
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn, prefix=None)
    plans = _one_payout(db_conn, tmp_path)
    with pytest.raises(ValidationError, match="komptine company set --ticket-document-prefix"):
        import_payouts(
            db_conn, plans, {}, income_account="7000", username="tester", dry_run=dry_run
        )
    assert _counts(db_conn) == (0, 0)


def test_documents_imported_before_the_setting_stay_refused_under_their_prefix(db_conn, tmp_path):
    """Documents the import wrote under a fixed prefix, before the prefix was a company setting."""
    from komptine.documents import DocumentVatLine, create_internal_document
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn, prefix=None)
    create_internal_document(
        db_conn,
        document_type="sale_invoice",
        supplier_or_customer=PLATFORM,
        document_number=f"{PREFIX}-3AAAAAAAAAAAAAA1",
        document_date="2019-03-01",
        vat_lines=[DocumentVatLine(Decimal("0.06"), Decimal("94.34"), Decimal("5.66"), "01")],
        description="A ticket sale imported before the prefix was a company setting.",
        source_tag="stripe-ticket",
    )
    plans = _one_payout(db_conn, tmp_path)
    with pytest.raises(ValidationError, match="ticket-document-prefix"):
        import_payouts(db_conn, plans, {}, income_account="7000", username="tester", dry_run=True)

    _record_prefix(db_conn, PREFIX)
    with pytest.raises(
        ValidationError,
        match=f"txn_3AAAAAAAAAAAAAA1 is already imported: document {PREFIX}-3AAAAAAAAAAAAAA1 ",
    ):
        import_payouts(db_conn, plans, {}, income_account="7000", username="tester", dry_run=False)
    assert _counts(db_conn) == (1, 0)


@pytest.mark.parametrize(
    "later_prefix, with_order",
    [(PREFIX, False), ("EVT27", False), (PREFIX, True)],
    ids=["same prefix", "another prefix", "an order id added"],
)
def test_a_payout_is_imported_once(db_conn, tmp_path, later_prefix, with_order):
    """A second import is refused before any write, whatever its documents' numbers."""
    from komptine.stripe_payouts import import_payouts

    _booking_fixture(db_conn)
    import_payouts(
        db_conn,
        _one_payout(db_conn, tmp_path),
        {},
        income_account="7000",
        username="tester",
        dry_run=False,
    )
    imported = _counts(db_conn)
    assert imported == (2, 3)  # the sale and the fee; the settlement, the sales, the fees

    _record_prefix(db_conn, later_prefix)
    orders = (
        {"3AAAAAAAAAAAAAA1": _order("3AAAAAAAAAAAAAA1", ("Entrance - Day ticket", "100.00"))}
        if with_order
        else {}
    )
    for dry_run in (True, False):
        with pytest.raises(ValidationError, match="txn_3AAAAAAAAAAAAAA1 is already imported"):
            import_payouts(
                db_conn,
                _one_payout(db_conn, tmp_path),
                orders,
                income_account="7000",
                username="tester",
                dry_run=dry_run,
            )
    assert _counts(db_conn) == imported


def test_the_cli_refuses_without_a_prefix(tmp_path, monkeypatch):
    """The command's refusal is a message naming the setting, not a traceback."""
    import sqlite3

    from click.testing import CliRunner

    from komptine.cli import main
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    _booking_fixture(seed, prefix=None)
    seed.commit()
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    recon = _write(
        tmp_path,
        "r.csv",
        RECON_HEADER
        + _recon_row(
            "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
        ),
    )
    result = CliRunner().invoke(
        main,
        [
            "import",
            "stripe-payouts",
            "--reconciliation",
            str(recon),
            "--income-account",
            "7000",
            "--by",
            "tester",
        ],
    )
    assert result.exit_code == 1
    assert "komptine company set --ticket-document-prefix" in result.output


@pytest.mark.parametrize(
    ("natures", "vat"), [(None, "grid 03: 17.36"), ("package a=accommodation", "grid 01: 5.66")]
)
def test_the_cli_reads_the_items_with_the_company_words(tmp_path, monkeypatch, natures, vat):
    """An item named by the company's own words takes their nature; unknown, 21 %."""
    import sqlite3

    from click.testing import CliRunner

    from komptine.cli import main
    from komptine.company import set_company
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "cli.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    _booking_fixture(seed)
    if natures is not None:
        set_company(seed, {"ticket_item_natures": natures}, username="tester")
    seed.commit()
    seed.close()
    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    orders_dir = tmp_path / "orders"
    orders_dir.mkdir()
    (orders_dir / "1.txt").write_text(
        "New order for Event\nOrder Id\n10000001\n"
        "Transaction ID ch_3AAAAAAAAAAAAAA1AAAAAAAA - View in Stripe\n"
        "Item Price Fee Quantity Subtotal\n"
        "Package A - two nights 100.00 0.00 1 100.00\n"
        "Total\nEUR100.00\n",
        encoding="utf-8",
    )
    recon = _write(
        tmp_path,
        "r.csv",
        RECON_HEADER
        + _recon_row(
            "po_1", "2019-04-01", "txn_3AAAAAAAAAAAAAA1", "2019-03-01", "100.00", "3.00", "97.00"
        ),
    )
    result = CliRunner().invoke(
        main,
        ["import", "stripe-payouts", "--reconciliation", str(recon),
         "--orders-dir", str(orders_dir), "--income-account", "7000", "--by", "tester"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert f"VAT: {vat}" in result.output


def test_load_order_ids_csv_maps_charge_core_to_order(tmp_path):
    from komptine.stripe_payouts import load_order_ids_csv

    text = '"Order ID","Transaction ID","Total paid"\n'
    text += '"10000002","ch_3DDDDDDDDDDDDDD1AAAAAAAA","50"\n'
    text += '"10000003","","0"\n'  # free ticket, no charge
    ids = load_order_ids_csv(_write(tmp_path, "tt.csv", text))
    assert ids == {"3DDDDDDDDDDDDDD1": "10000002"}


def test_merge_order_ids_fills_gaps_without_inventing_items():
    from komptine.stripe_payouts import merge_order_ids

    parsed = {"AAAA": _order("AAAA", ("Entrance - Day ticket", "50.00"), order_id="")}
    merged = merge_order_ids(parsed, {"AAAA": "111", "BBBB": "222"})
    assert merged["AAAA"].order_id == "111"
    assert len(merged["AAAA"].items) == 1
    # CSV-only order: id for traceability, no item breakdown claimed.
    assert merged["BBBB"].order_id == "222"
    assert merged["BBBB"].items == []


# --- the years the import writes into -------------------------


def _cross_year_payout(conn, tmp_path):
    """A charge made on 2018-12-30, paid out on 2019-01-02."""
    from komptine.stripe_payouts import build_payout_plan

    _booking_fixture(conn)
    conn.execute(
        "INSERT INTO bank_transactions "
        "(id, bank_account, currency, tx_date, booking_date, amount, bank_ref, "
        "import_batch, account_code) "
        "VALUES (2, 'BE00', 'EUR', '2019-01-02', '2019-01-02', '48.50', 'r2', 'test', '5502')"
    )
    text = RECON_HEADER + _recon_row(
        "po_9", "2019-01-02", "txn_3BBBBBBBBBBBBBB9", "2018-12-30", "50.00", "1.50", "48.50"
    )
    return build_payout_plan(conn, parse_reconciliation_csv(_write(tmp_path, "r9.csv", text)))


@pytest.mark.parametrize("lock", ["closed", "BNB-filed"])
def test_a_charge_dated_in_a_closed_or_filed_year_is_refused(db_conn, tmp_path, lock):
    from komptine.stripe_payouts import import_payouts

    plans = _cross_year_payout(db_conn, tmp_path)
    db_conn.execute(
        "INSERT INTO year_snapshots (year, closed_at, closed_by, balance_sheet_json, pnl_json, "
        "trial_balance_json, vat_snapshots_json) "
        "VALUES (2018, '2019-03-01T00:00:00', 'marie', '{}', '{}', '[]', '{}')"
    )
    if lock == "BNB-filed":
        db_conn.execute(
            "INSERT INTO annual_filings (year, bnb_filed_at, bnb_filed_by) "
            "VALUES (2018, '2019-07-01T00:00:00', 'marie')"
        )
    db_conn.commit()

    with pytest.raises(ValidationError, match=f"txn_3BBBBBBBBBBBBBB9 is dated 2018-12-30.*{lock}"):
        import_payouts(db_conn, plans, {}, income_account="7000", username="tester", dry_run=False)
    assert db_conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
    assert db_conn.execute("SELECT COUNT(*) FROM entry_document_links").fetchone()[0] == 0
    assert db_conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 0


def test_the_same_payout_imports_once_the_year_is_open(db_conn, tmp_path):
    from komptine.stripe_payouts import import_payouts

    plans = _cross_year_payout(db_conn, tmp_path)
    import_payouts(db_conn, plans, {}, income_account="7000", username="tester", dry_run=False)
    vat_dates = [
        r[0] for r in db_conn.execute("SELECT vat_date FROM entry_document_links ORDER BY id")
    ]
    assert "2018-12-30" in vat_dates

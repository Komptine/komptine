"""An SNC/VOF or SComm/CommV that owes no deposit of its annual accounts (art. 3:9 CSA).

The company's form is recorded by its name; the year records that no deposit is due, with
its ground and basis; stage 1 of the year end then records the partners' approval instead
of a deposit, and nothing asks for the XBRL export. A company of another form sees none of
it. Synthetic company; the enterprise number is the allowlisted example.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import sqlite3
from decimal import Decimal

import pytest
from click.testing import CliRunner

from komptine import bnb, year_end
from komptine.accounts import add_account
from komptine.audit import _check_net_assets_alarm
from komptine.biztax import save_small_company, save_sme_rate
from komptine.bnb_identity import update_identification
from komptine.company import is_partnership, load_company, set_company
from komptine.doctor import books_fingerprint, diagnose, mark_done
from komptine.exceptions import KomptineError, ValidationError
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.year_close import (
    close_year,
    get_filing_info,
    is_bnb_filed,
    is_year_filed,
    mark_biztax_filed,
    mark_bnb_filed,
    reopen_year,
    withdraw_biztax_filing,
    withdraw_bnb_filing,
)

ENTERPRISE = "0123456749"
AFTER_2025 = datetime.date(2026, 7, 1)
BASIS = "Les deux associés commandités sont des personnes physiques (acte constitutif)"


def _entry(conn, day: str, journal: str, *lines: tuple[str, str, str]) -> int:
    return create_journal_entry(
        conn,
        day,
        journal,
        "t",
        [JournalEntryLine(code, Decimal(d), Decimal(c)) for code, d, c in lines],
    )


def _books(conn, legal_form: str, name: str) -> None:
    """A company of ``legal_form`` with an opening on 1 January 2025, a sale and a cost."""
    set_company(
        conn,
        {"name": name, "legal_form": legal_form, "enterprise_number": ENTERPRISE},
        username="tester",
    )
    for code, label, kind in (
        ("1109", "Autres apports disponibles", "equity"),
        ("179", "Dettes diverses", "liability"),
        ("440", "Fournisseurs", "liability"),
        ("499", "Compte d'attente", "asset"),
        ("550", "Banque", "asset"),
        ("6110", "Entretien", "expense"),
        ("700", "Ventes", "income"),
    ):
        add_account(conn, code, label, kind)
    _entry(conn, "2025-01-01", "OUV", ("550", "1000", "0"), ("1109", "0", "1000"))
    _entry(conn, "2025-03-15", "OD", ("6110", "200", "0"), ("550", "0", "200"))
    _entry(conn, "2025-06-01", "OD", ("550", "900", "0"), ("700", "0", "900"))
    conn.commit()


@pytest.fixture
def scomm(db_conn):
    _books(db_conn, "SComm", "Exemple SComm")
    return db_conn


@pytest.fixture
def srl(db_conn):
    _books(db_conn, "SRL", "Exemple SRL")
    return db_conn


def _no_deposit(conn, year: int = 2025, **overrides):
    kwargs = {"ground": "natural_persons", "basis": BASIS, "username": "tester"}
    kwargs.update(overrides)
    return bnb.save_no_deposit(conn, year, **kwargs)


def _approve(conn, year: int = 2025, day: str = "2026-05-20") -> None:
    update_identification(conn, year, {"approval_date": day}, username="tester", today=AFTER_2025)


def _audit(conn, entity_type: str) -> list[tuple[str, str, str]]:
    rows = conn.execute(
        "SELECT username, action, entity_id FROM audit_log WHERE entity_type = ? ORDER BY id",
        (entity_type,),
    ).fetchall()
    return [(r["username"], r["action"], r["entity_id"]) for r in rows]


def _steps(conn, year: int = 2025) -> dict:
    return {s.step: s for s in diagnose(conn, year, today=AFTER_2025, linked_conn=None).steps}


def _messages(step, level: str | None = None) -> list[str]:
    return [f.message for f in step.findings if level is None or f.level == level]


# ---------------------------------------------------------------------------
# The company's form
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "code", "partnership"),
    [
        ("SComm", "m612", True),
        ("CommV", "m612", True),
        ("société en commandite", "m612", True),
        ("m612", "m612", True),
        ("SNC", "m011", True),
        ("vof", "m011", True),
        ("SRL", "m610", False),
        ("BV", "m610", False),
        ("SC", "m706", False),
    ],
)
def test_a_form_named_records_its_model_and_its_code(db_conn, given, code, partnership):
    changed = set_company(db_conn, {"legal_form": given}, username="tester")
    settings = load_company(db_conn)
    assert settings["legal_form"] == "app"
    assert settings["legal_form_code"] == code
    assert changed["legal_form_code"] == (None, code)
    assert is_partnership(db_conn) is partnership


def test_a_form_with_capital_named_records_the_other_model(db_conn):
    set_company(db_conn, {"legal_form": "NV"}, username="tester")
    settings = load_company(db_conn)
    assert (settings["legal_form"], settings["legal_form_code"]) == ("kap", "m014")
    assert is_partnership(db_conn) is False


def test_the_model_alone_names_no_form(db_conn):
    set_company(db_conn, {"legal_form": "app"}, username="tester")
    assert load_company(db_conn)["legal_form_code"] is None
    assert is_partnership(db_conn) is False


def test_the_same_model_given_again_keeps_the_form_and_another_model_drops_it(db_conn):
    set_company(db_conn, {"legal_form": "SComm"}, username="tester")
    set_company(db_conn, {"name": "Exemple SComm", "legal_form": "app"}, username="tester")
    assert load_company(db_conn)["legal_form_code"] == "m612"
    set_company(db_conn, {"legal_form": "kap"}, username="tester")
    settings = load_company(db_conn)
    assert (settings["legal_form"], settings["legal_form_code"]) == ("kap", None)
    assert is_partnership(db_conn) is False


def test_the_form_is_audited_with_its_model(db_conn):
    set_company(db_conn, {"legal_form": "SComm"}, username="tester")
    audited = _audit(db_conn, "company_info")
    assert [(who, key) for who, _action, key in audited] == [
        ("tester", "legal_form"),
        ("tester", "legal_form_code"),
    ]


def test_an_unknown_form_is_refused_and_told_the_choices(db_conn):
    with pytest.raises(ValidationError) as refused:
        set_company(db_conn, {"legal_form": "trust"}, username="tester")
    assert "SNC/VOF, SComm/CommV" in str(refused.value)
    assert "the form's own name" in str(refused.value)


@pytest.mark.parametrize("former", ["SPRL", "scs", "SCRL"])
def test_a_name_from_before_the_csa_is_refused(db_conn, former):
    with pytest.raises(ValidationError, match="the form's own name"):
        set_company(db_conn, {"legal_form": former}, username="tester")


def test_the_code_is_never_set_on_its_own(db_conn):
    with pytest.raises(ValidationError, match="recorded with the legal form"):
        set_company(db_conn, {"legal_form_code": "m612"}, username="tester")


def test_setup_records_a_partnership_by_its_name(tmp_path):
    from komptine.db import connect_local
    from komptine.workspace import create_workspace

    result = create_workspace(
        "exemple-commv",
        company_name="Exemple CommV",
        legal_form="CommV",
        vat_number=None,
        enterprise_number=ENTERPRISE,
        username="admin",
        root=tmp_path,
        repo_root=tmp_path / "no-checkout",
    )
    conn = connect_local(result.workspace.db_path)
    try:
        settings = load_company(conn)
        assert (settings["legal_form"], settings["legal_form_code"]) == ("app", "m612")
        assert is_partnership(conn)
    finally:
        conn.close()


def test_setup_refuses_an_unknown_form_before_creating_anything(tmp_path):
    from komptine.workspace import create_workspace

    with pytest.raises(ValidationError, match="SComm/CommV"):
        create_workspace(
            "exemple",
            company_name="Exemple",
            legal_form="partnership of sorts",
            vat_number=None,
            enterprise_number=ENTERPRISE,
            username="admin",
            root=tmp_path,
            repo_root=tmp_path / "no-checkout",
        )
    assert not (tmp_path / "exemple").exists()


# ---------------------------------------------------------------------------
# The yearly decision: no deposit due
# ---------------------------------------------------------------------------


def test_the_decision_is_recorded_with_its_ground_and_basis_and_audited(scomm):
    decision = _no_deposit(scomm)
    assert (decision.ground, decision.limb, decision.basis) == ("natural_persons", "2°", BASIS)
    loaded = bnb.load_no_deposit(scomm, 2025)
    assert loaded == decision and loaded.recorded_by == "tester"
    assert bnb.load_no_deposit(scomm, 2024) is None

    again = _no_deposit(scomm, ground="small", basis="Sous les seuils de l'art. 1:24 CSA")
    assert again.limb == "1°"
    assert [a for a in _audit(scomm, "bnb_filing_data") if a[2] == "2025/no_deposit"] == [
        ("tester", "create", "2025/no_deposit"),
        ("tester", "update", "2025/no_deposit"),
    ]


def test_the_decision_is_refused_for_a_company_that_is_not_a_partnership(srl):
    with pytest.raises(ValidationError, match="SNC/VOF or an SComm/CommV"):
        _no_deposit(srl)
    assert bnb.load_no_deposit(srl, 2025) is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"basis": "  "}, "requires a basis"),
        ({"username": ""}, "requires a username"),
        ({"ground": "tiny"}, "'small'.*'natural_persons'"),
    ],
)
def test_the_decision_needs_its_ground_its_basis_and_its_author(scomm, overrides, message):
    with pytest.raises(ValidationError, match=message):
        _no_deposit(scomm, **overrides)
    assert bnb.load_no_deposit(scomm, 2025) is None


def test_a_small_company_ground_cannot_contradict_the_years_size_decision(scomm):
    save_small_company(scomm, 2025, applies=False, basis="au-dessus de deux seuils")
    with pytest.raises(ValidationError, match=r"art\. 3:9, 1° CSA cannot be the ground"):
        _no_deposit(scomm, ground="small", basis="petite")
    # The other limb does not rest on the size.
    assert _no_deposit(scomm).limb == "2°"


def test_the_decision_has_its_own_writer_and_no_other(scomm):
    with pytest.raises(KomptineError, match="save_no_deposit"):
        bnb.save_filing_data(scomm, 2025, bnb.NO_DEPOSIT_SECTION, {"ground": "small"})
    _no_deposit(scomm)
    with pytest.raises(KomptineError, match="dedicated writer"):
        bnb.delete_filing_data(scomm, 2025, bnb.NO_DEPOSIT_SECTION)
    assert bnb.load_no_deposit(scomm, 2025) is not None


def test_clearing_the_decision_needs_a_reason_and_is_audited(scomm):
    with pytest.raises(KomptineError, match="no « no deposit » decision"):
        bnb.clear_no_deposit(scomm, 2025, username="tester", reason="x")
    _no_deposit(scomm)
    with pytest.raises(ValidationError, match="requires a reason"):
        bnb.clear_no_deposit(scomm, 2025, username="tester", reason=" ")
    bnb.clear_no_deposit(scomm, 2025, username="tester", reason="un associé est une société")
    assert bnb.load_no_deposit(scomm, 2025) is None
    assert _audit(scomm, "bnb_filing_data")[-1] == ("tester", "delete", "2025/no_deposit")


@pytest.mark.parametrize("other", ["SRL", "NV", "kap"])
def test_the_form_stays_a_partnership_while_a_year_owes_no_deposit(scomm, other):
    """The decision is a partnership's: an SRL could not keep a year that skips the deposit."""
    _no_deposit(scomm)
    with pytest.raises(ValidationError, match="2025: the year records that no deposit"):
        set_company(scomm, {"legal_form": other}, username="tester")
    assert is_partnership(scomm)
    set_company(scomm, {"legal_form": "VOF"}, username="tester")  # another partnership form
    bnb.clear_no_deposit(scomm, 2025, username="tester", reason="la société dépose")
    set_company(scomm, {"legal_form": other}, username="tester")
    assert not is_partnership(scomm)


# ---------------------------------------------------------------------------
# Stage 1: the partners' approval, then the ISoc return
# ---------------------------------------------------------------------------


def test_stage_one_records_the_approval_and_the_isoc_stage_follows(scomm):
    _no_deposit(scomm)
    close_year(scomm, 2025)
    with pytest.raises(KomptineError, match="must be recorded before the ISoc return"):
        mark_biztax_filed(scomm, 2025, filed_by="alice")
    with pytest.raises(KomptineError, match="--approval-date YYYY-MM-DD"):
        mark_bnb_filed(scomm, 2025, filed_by="alice")
    assert is_bnb_filed(scomm, 2025) is False

    _approve(scomm)
    result = mark_bnb_filed(scomm, 2025, filed_by="alice")
    assert result["status"] == "approved"
    assert (result["approved_on"], result["no_deposit"]) == ("2026-05-20", "2°")
    assert is_bnb_filed(scomm, 2025) is True
    stage = get_filing_info(scomm, 2025)["bnb"]
    assert stage["filed_by"] == "alice" and stage["reference"] is None
    assert stage["no_deposit"] == {
        "ground": "natural_persons",
        "limb": "2°",
        "basis": BASIS,
        "approved_on": "2026-05-20",
    }

    assert mark_biztax_filed(scomm, 2025, filed_by="bob", reference="ISOC-1")["status"] == "filed"
    assert is_year_filed(scomm, 2025) is True


def test_the_approval_needs_a_closed_year_and_is_recorded_once(scomm):
    _no_deposit(scomm)
    _approve(scomm)
    with pytest.raises(KomptineError, match="must be closed before the approval"):
        mark_bnb_filed(scomm, 2025, filed_by="alice")
    close_year(scomm, 2025)
    mark_bnb_filed(scomm, 2025, filed_by="alice")
    with pytest.raises(KomptineError, match="already recorded as approved"):
        mark_bnb_filed(scomm, 2025, filed_by="alice")


def test_an_approved_year_is_guarded_like_a_deposited_one(scomm):
    _no_deposit(scomm)
    _approve(scomm)
    close_year(scomm, 2025)
    mark_bnb_filed(scomm, 2025, filed_by="alice")

    with pytest.raises(KomptineError, match="approved by the partners"):
        reopen_year(scomm, 2025, reopened_by="alice", reason="Correction")
    # The decision and the approval date the stage rests on no longer change.
    with pytest.raises(KomptineError, match="withdraw that first"):
        _no_deposit(scomm, basis="autre")
    with pytest.raises(KomptineError, match="withdraw that first"):
        bnb.clear_no_deposit(scomm, 2025, username="tester", reason="x")
    with pytest.raises(KomptineError, match="approved by the partners"):
        _approve(scomm, day="2026-06-01")
    assert get_filing_info(scomm, 2025)["bnb"]["no_deposit"]["approved_on"] == "2026-05-20"


def test_the_stages_are_withdrawn_in_reverse_order(scomm):
    _no_deposit(scomm)
    _approve(scomm)
    close_year(scomm, 2025)
    mark_bnb_filed(scomm, 2025, filed_by="alice")
    mark_biztax_filed(scomm, 2025, filed_by="bob")

    with pytest.raises(KomptineError, match="before the record of the partners' approval"):
        withdraw_bnb_filing(scomm, 2025, withdrawn_by="alice")
    withdraw_biztax_filing(scomm, 2025, withdrawn_by="bob")
    withdraw_bnb_filing(scomm, 2025, withdrawn_by="alice")
    assert get_filing_info(scomm, 2025) is None
    # Open again: the decision can be withdrawn, the year reopened.
    bnb.clear_no_deposit(scomm, 2025, username="tester", reason="dépôt volontaire")
    reopen_year(scomm, 2025, reopened_by="alice", reason="Correction")


def test_a_contradicted_ground_holds_the_approval(scomm):
    _no_deposit(scomm, ground="small", basis="Sous les seuils de l'art. 1:24 CSA")
    _approve(scomm)
    close_year(scomm, 2025)
    save_small_company(scomm, 2025, applies=False, basis="au-dessus de deux seuils")
    with pytest.raises(KomptineError, match="correct one of the two decisions"):
        mark_bnb_filed(scomm, 2025, filed_by="alice")
    assert is_bnb_filed(scomm, 2025) is False


def test_the_isoc_stage_checks_the_ground_again(scomm):
    """The size decision stays open after stage 1: the ground is read again at stage 2."""
    _no_deposit(scomm, ground="small", basis="Sous les seuils de l'art. 1:24 CSA")
    _approve(scomm)
    close_year(scomm, 2025)
    mark_bnb_filed(scomm, 2025, filed_by="alice")
    save_small_company(scomm, 2025, applies=False, basis="au-dessus de deux seuils")

    with pytest.raises(KomptineError, match="art. 3:9, 1° CSA cannot be the ground") as refused:
        mark_biztax_filed(scomm, 2025, filed_by="bob")
    assert "withdraw the record of the partners' approval" in str(refused.value)
    assert is_year_filed(scomm, 2025) is False

    save_small_company(scomm, 2025, applies=True, basis="sous chaque seuil, chiffres revus")
    assert mark_biztax_filed(scomm, 2025, filed_by="bob")["status"] == "filed"


def _identify_as(conn, form: str, year: int = 2025) -> None:
    """The year's identification names ``form``, written before any writer checked it."""
    data = dict(bnb.load_filing_data(conn, year, "identification") or {})
    data["legal_form"] = bnb.resolve_legal_form(form).code
    conn.execute(
        "INSERT OR REPLACE INTO bnb_filing_data (year, section_key, data, updated_at)"
        " VALUES (?, 'identification', ?, datetime('now'))",
        (year, json.dumps(data)),
    )


def test_a_year_identified_as_another_form_takes_no_decision(scomm):
    update_identification(scomm, 2025, {"legal_form": "SRL"}, username="tester", today=AFTER_2025)
    with pytest.raises(ValidationError, match="identification of 2025 names the company a SRL/BV"):
        _no_deposit(scomm)
    assert bnb.load_no_deposit(scomm, 2025) is None


def test_a_year_that_owes_no_deposit_is_not_identified_as_another_form(scomm):
    _no_deposit(scomm)
    with pytest.raises(ValidationError, match="2025 records that no deposit is due"):
        update_identification(
            scomm, 2025, {"legal_form": "SRL"}, username="tester", today=AFTER_2025
        )
    update_identification(scomm, 2025, {"legal_form": "SNC"}, username="tester", today=AFTER_2025)
    assert bnb.load_identification(scomm, 2025)["legal_form"] == "m011"


def test_both_stages_refuse_a_year_identified_as_another_form(scomm):
    _no_deposit(scomm)
    _approve(scomm)
    close_year(scomm, 2025)

    _identify_as(scomm, "SRL")
    with pytest.raises(KomptineError, match="identification of 2025 names the company a SRL/BV"):
        mark_bnb_filed(scomm, 2025, filed_by="alice")
    assert is_bnb_filed(scomm, 2025) is False

    _identify_as(scomm, "SComm")
    mark_bnb_filed(scomm, 2025, filed_by="alice")
    _identify_as(scomm, "SRL")
    with pytest.raises(KomptineError, match="identification of 2025 names the company a SRL/BV"):
        mark_biztax_filed(scomm, 2025, filed_by="bob")
    assert is_year_filed(scomm, 2025) is False


def test_doctor_holds_a_year_identified_as_another_form(scomm):
    _decide_the_tax(scomm)
    _no_deposit(scomm)
    _identify_as(scomm, "SRL")
    todo = _messages(_steps(scomm)["07"], "todo")
    assert any("identification of 2025 names the company a SRL/BV" in m for m in todo)


# ---------------------------------------------------------------------------
# Doctor
# ---------------------------------------------------------------------------


def _decide_the_tax(conn) -> None:
    """The year-end decisions every company records, whatever its form."""
    save_sme_rate(conn, 2025, applies=True, basis="conditions de l'art. 215 remplies")
    save_small_company(conn, 2025, applies=True, basis="sous chaque seuil")
    bnb.save_debt_maturity(
        conn,
        2025,
        within_one_year="0",
        one_to_five_years="0",
        over_five_years="0",
        current_accounts_reassessed=True,
        basis="Aucun emprunt : les dettes sont à moins d'un an",
        username="tester",
    )
    year_end.set_provisions(
        conn, 2025, items=None, basis="Aucun risque ni charge à provisionner", username="tester"
    )


def test_doctor_asks_a_partnership_year_for_no_deposit(scomm):
    _decide_the_tax(scomm)
    _no_deposit(scomm)
    steps = _steps(scomm)

    assert steps["02"].status == "done"
    assert steps["07"].status == "done"
    every = [m for step in steps.values() for m in _messages(step)]
    assert not [m for m in every if "missing for the filing" in m or "comparatives" in m]
    assert not [m for m in every if "XBRL" in m]
    info = _messages(steps["07"], "info")
    assert any("no deposit with the National Bank is due (art. 3:9, 2° CSA)" in m for m in info)
    assert any("the partners approve them within six months" in m for m in info)

    _approve(scomm)
    assert any(
        "approved by the partners on 2026-05-20" in m
        for m in _messages(_steps(scomm)["07"], "info")
    )
    close_year(scomm, 2025)
    mark_bnb_filed(scomm, 2025, filed_by="alice")
    steps = _steps(scomm)
    assert steps["07"].status == "done"
    assert any("recorded" in m for m in _messages(steps["07"], "info"))


def test_doctor_tells_a_partnership_without_the_decision_both_ways(scomm):
    _decide_the_tax(scomm)
    steps = _steps(scomm)
    assert any(m.startswith("annual accounts:") for m in _messages(steps["07"], "todo"))
    hint = [f for f in steps["07"].findings if "owes none (art. 3:9 CSA" in f.message]
    assert len(hint) == 1 and "komptine bnb set-no-deposit --year 2025" in hint[0].command
    comparatives = [f for f in steps["02"].findings if "comparatives" in f.message]
    assert len(comparatives) == 1 and comparatives[0].level == "check"
    assert "set-no-deposit" in comparatives[0].command


def test_doctor_reads_the_year_after_an_approved_one_as_continuing_from_it(scomm):
    _no_deposit(scomm)
    _approve(scomm)
    close_year(scomm, 2025)
    mark_bnb_filed(scomm, 2025, filed_by="alice")
    _entry(scomm, "2026-02-01", "OD", ("550", "100", "0"), ("700", "0", "100"))
    step = {
        s.step: s
        for s in diagnose(scomm, 2026, today=datetime.date(2027, 3, 1), linked_conn=None).steps
    }["02"]
    assert step.status == "done"
    assert any("approved by the partners" in m for m in _messages(step))


def test_doctor_holds_a_contradicted_ground(scomm):
    _decide_the_tax(scomm)
    _no_deposit(scomm, ground="small", basis="Sous les seuils de l'art. 1:24 CSA")
    save_small_company(scomm, 2025, applies=False, basis="au-dessus de deux seuils")
    todo = _messages(_steps(scomm)["07"], "todo")
    assert any("art. 3:9, 1° CSA cannot be the ground" in m for m in todo)


def _hand_over(conn) -> None:
    mark_done(conn, 2025, "09", note="remis à la gérante", username="tester", today=AFTER_2025)


def test_the_handover_is_due_again_once_the_decision_is_withdrawn(scomm):
    """The handover told the human that nothing is deposited: without the decision it
    says the opposite, so the mark no longer stands."""
    _decide_the_tax(scomm)
    _no_deposit(scomm)
    _hand_over(scomm)
    assert _steps(scomm)["09"].status == "done"

    bnb.clear_no_deposit(scomm, 2025, username="tester", reason="une société commanditée")
    step = _steps(scomm)["09"]
    assert step.status == "manual"
    assert any("changed since it was marked done" in m for m in _messages(step, "todo"))


def test_the_handover_is_due_again_once_the_decision_is_recorded_or_changes_ground(scomm):
    _decide_the_tax(scomm)
    _hand_over(scomm)
    _no_deposit(scomm)
    assert _steps(scomm)["09"].status == "manual"

    _hand_over(scomm)
    assert _steps(scomm)["09"].status == "done"
    _no_deposit(scomm, basis="Acte constitutif, relu")  # the same ground, another basis
    assert _steps(scomm)["09"].status == "done"
    _no_deposit(scomm, ground="small", basis="Sous les seuils de l'art. 1:24 CSA")
    assert _steps(scomm)["09"].status == "manual"


def test_the_handover_is_due_again_once_the_company_becomes_a_partnership(srl):
    _decide_the_tax(srl)
    _hand_over(srl)
    assert _steps(srl)["09"].status == "done"
    set_company(srl, {"legal_form": "SComm"}, username="tester")
    assert _steps(srl)["09"].status == "manual"


@pytest.mark.parametrize("registered", [True, False])
def test_legacy_handover_of_a_company_that_deposits(srl, registered):
    """With no partnership or deposit decision, an old mark still stands if VAT
    eligibility is unchanged. An enterprise number alone now means gross costs."""
    from komptine.doctor import _COVERED_WHEN_PRESENT, _books_queries, _tax_input_queries
    from komptine.exercise import CALENDAR

    if registered:
        set_company(srl, {"vat_number": f"BE{ENTERPRISE}"}, username="tester")
    _decide_the_tax(srl)
    _hand_over(srl)
    before = hashlib.sha256()
    for queries in (_books_queries, _tax_input_queries):
        for table, sql, params in queries(CALENDAR, "2025-01-01", "2025-12-31"):
            rows = srl.execute(sql, params).fetchall()
            if not rows and table in _COVERED_WHEN_PRESENT:
                continue  # a year-end table nothing was recorded in writes nothing either
            before.update(f"\x1d{table}".encode())
            for row in rows:
                before.update(("\x1e" + "\x1f".join(row)).encode())
    srl.execute(
        "UPDATE playbook_steps SET books_fingerprint = ? WHERE year = 2025 AND step = '09'",
        (before.hexdigest(),),
    )
    if registered:
        assert books_fingerprint(srl, 2025, "09") == before.hexdigest()
        assert _steps(srl)["09"].status == "done"
    else:
        assert books_fingerprint(srl, 2025, "09") != before.hexdigest()
        assert _steps(srl)["09"].status == "manual"
        _hand_over(srl)
        assert _steps(srl)["09"].status == "done"


# ---------------------------------------------------------------------------
# The corporate tax return of a year that owes no deposit
# ---------------------------------------------------------------------------


def _attachments(conn, year: int = 2025) -> str:
    from komptine.biztax_fillsheet import compute_fill_sheet

    (tab,) = [t for t in compute_fill_sheet(conn, year).tabs if t.tab == "275.1.B"]
    return str(tab.detail)


def test_the_fill_sheet_has_the_accounts_attached_when_no_deposit_is_due(scomm):
    """Stage 1 of such a year is the partners' approval: it is no deposit, so the annual
    accounts still go with the return (art. 307 CIR92), before that stage and after it."""
    _no_deposit(scomm)
    before = _attachments(scomm)
    assert "aucun dépôt des comptes annuels à la BNB n'est dû (art. 3:9 CSA)" in before
    assert "à joindre" in before and "pas à joindre" not in before
    assert "art. 307 CIR92" in before

    _approve(scomm)
    close_year(scomm, 2025)
    mark_bnb_filed(scomm, 2025, filed_by="alice")
    assert is_bnb_filed(scomm, 2025)
    assert _attachments(scomm) == before


def test_the_fill_sheet_of_a_company_that_deposits_is_unchanged(srl):
    assert "comptes annuels NON déposés à la BNB" in _attachments(srl)
    _approve(srl)
    close_year(srl, 2025)
    mark_bnb_filed(srl, 2025, filed_by="alice")
    assert "comptes annuels déposés à la BNB le" in _attachments(srl)
    assert "pas à joindre" in _attachments(srl)


def test_the_fill_sheet_of_a_partnership_without_the_decision_is_unchanged(scomm):
    assert "comptes annuels NON déposés à la BNB" in _attachments(scomm)


def test_the_tax_facts_name_the_form(scomm):
    from komptine.tax_advice import tax_facts

    company = tax_facts(scomm, 2025, linked_conn=None)["company"]
    assert company["legal_form"] == "app"
    assert company["legal_form_name"] == "SComm / CommV"
    assert company["partnership"] is True


def test_the_tax_facts_of_a_company_known_by_its_model_alone(db_conn):
    from komptine.tax_advice import tax_facts

    _books(db_conn, "app", "Exemple")
    company = tax_facts(db_conn, 2025, linked_conn=None)["company"]
    assert company["legal_form"] == "app"
    assert company["legal_form_name"] is None and company["partnership"] is False


# ---------------------------------------------------------------------------
# A whole year, from the demo's books
# ---------------------------------------------------------------------------

DEMO_YEAR = 2025
#: What doctor reports for the demo company (``tests/test_demo.py``): the year a
#: partnership must reach too.
DEMO_STATES = {
    "01": "done",
    "02": "not_applicable",
    "03": "done",
    "04": "done",
    "05": "done",
    "06": "done",
    "07": "done",
    "08": "done",
    "09": "done",
    "10": "todo",  # the next year's quarters: the demo's story stops on 31 December
}


@pytest.fixture
def demo_books(tmp_path, monkeypatch):
    """The demo's year (bank, invoices, VAT returns, tax, advice), kept by its commands."""
    from komptine import demo
    from komptine.db import close_cached_connection, get_connection

    result = demo.build("demo", year=DEMO_YEAR, root=tmp_path, say=lambda _line: None)
    for key, value in result.workspace.environment().items():
        monkeypatch.setenv(key, value)
    close_cached_connection()
    conn = get_connection()
    yield conn
    conn.close()
    close_cached_connection()


def _demo_states(conn) -> dict:
    today = datetime.date(DEMO_YEAR + 1, 6, 30)
    report = diagnose(conn, DEMO_YEAR, today=today, linked_conn=None)
    return {step.step: step for step in report.steps}


def test_a_partnership_takes_the_demo_year_to_its_end_without_a_deposit(demo_books):
    conn = demo_books
    # The same books, kept for an SComm that prepared nothing for a deposit.
    set_company(conn, {"legal_form": "SComm"}, username="agent")
    bnb.delete_filing_data(conn, DEMO_YEAR, "identification")
    bnb.delete_filing_data(conn, DEMO_YEAR, "2.1")
    conn.commit()
    steps = _demo_states(conn)
    assert steps["07"].status == "todo"
    assert any("missing for the filing" in m for m in _messages(steps["07"], "todo"))

    bnb.save_no_deposit(
        conn, DEMO_YEAR, ground="small", basis="Sous les seuils de l'art. 1:24", username="agent"
    )
    conn.commit()
    # The demo handed the year over as a company that deposits: that no longer holds.
    assert _demo_states(conn)["09"].status == "manual"
    mark_done(
        conn,
        DEMO_YEAR,
        "09",
        note="handed over again: no deposit, the partners approve",
        username="agent",
        today=datetime.date(DEMO_YEAR + 1, 6, 30),
    )
    conn.commit()
    steps = _demo_states(conn)
    assert {number: step.status for number, step in steps.items()} == DEMO_STATES
    asked = [m for step in steps.values() for m in _messages(step)]
    assert not [m for m in asked if "missing for the filing" in m or "XBRL" in m]

    # After the handover: the year is closed, the partners approve, the return is filed.
    close_year(conn, DEMO_YEAR)
    update_identification(
        conn,
        DEMO_YEAR,
        {"approval_date": f"{DEMO_YEAR + 1}-05-20"},
        username="agent",
        today=datetime.date(DEMO_YEAR + 1, 6, 30),
    )
    conn.commit()
    assert mark_bnb_filed(conn, DEMO_YEAR, filed_by="agent")["status"] == "approved"
    mark_biztax_filed(conn, DEMO_YEAR, filed_by="agent", reference="ISOC-1")
    assert is_year_filed(conn, DEMO_YEAR)
    steps = _demo_states(conn)
    assert {number: step.status for number, step in steps.items()} == DEMO_STATES
    assert any("approved by the partners" in m for m in _messages(steps["07"], "info"))


# ---------------------------------------------------------------------------
# The rules written for another form
# ---------------------------------------------------------------------------


def _lose(conn, amount: str) -> None:
    _entry(conn, "2025-09-01", "OD", ("550", amount, "0"), ("179", "0", amount))
    _entry(conn, "2025-09-02", "OD", ("6110", amount, "0"), ("550", "0", amount))
    conn.commit()


def test_the_alarm_bell_of_the_srl_is_not_rung_for_a_partnership(scomm):
    _lose(scomm, "5000")
    check = _check_net_assets_alarm(scomm)
    assert check.passed and check.years == []
    assert "SNC/VOF or SComm/CommV" in check.details and "5:153" in check.details


def test_the_alarm_bell_still_rings_for_an_srl_with_the_same_books(srl):
    _lose(srl, "5000")
    check = _check_net_assets_alarm(srl)
    assert not check.passed
    assert "5:153" in check.details and check.years == ["2025"]


def _contribution_on_a_capital_account(conn) -> None:
    add_account(conn, "100", "Capital", "equity")
    _entry(conn, "2025-02-01", "OD", ("550", "500", "0"), ("100", "0", "500"))
    conn.commit()


def test_the_srl_gate_on_a_capital_account_is_not_a_partnerships(scomm):
    _contribution_on_a_capital_account(scomm)
    status = bnb.bnb_identification_status(scomm, 2025, legal_form="app")
    assert not [m for m in status.missing if "1109" in m]
    assert bnb.compute_annual_accounts(scomm, 2025, legal_form="app")["legacy_apport"] == {}


def test_the_srl_gate_on_a_capital_account_still_holds_an_srl(srl):
    _contribution_on_a_capital_account(srl)
    status = bnb.bnb_identification_status(srl, 2025, legal_form="app")
    assert [m for m in status.missing if "1109" in m]
    assert bnb.compute_annual_accounts(srl, 2025, legal_form="app")["legacy_apport"] == {
        "100": "500.00"
    }


# ---------------------------------------------------------------------------
# A company of another form is unchanged
# ---------------------------------------------------------------------------


def test_an_srl_files_its_two_stages_as_before(srl):
    _decide_the_tax(srl)
    steps = _steps(srl)
    todo = _messages(steps["07"], "todo")
    assert any(m.startswith("annual accounts:") and "missing for the filing" in m for m in todo)
    assert not [m for s in steps.values() for m in _messages(s) if "3:9" in m]
    assert [f.message for f in steps["02"].findings if "comparatives" in f.message] == [
        "no comparatives for 2024: import last year's filed accounts"
    ]
    assert bnb.bnb_identification_status(srl, 2025, legal_form="app").no_deposit is None

    close_year(srl, 2025)
    with pytest.raises(KomptineError, match="BNB annual accounts must be filed before the ISoc"):
        mark_biztax_filed(srl, 2025, filed_by="alice")
    result = mark_bnb_filed(srl, 2025, filed_by="alice", reference="BNB-1")
    assert result == {
        "year": 2025,
        "stage": "bnb",
        "status": "filed",
        "filed_at": result["filed_at"],
        "filed_by": "alice",
    }
    assert get_filing_info(srl, 2025)["bnb"] == {
        "filed_at": result["filed_at"],
        "filed_by": "alice",
        "reference": "BNB-1",
        "no_deposit": None,
    }
    with pytest.raises(KomptineError, match="BNB annual accounts are filed — withdraw the BNB"):
        reopen_year(srl, 2025, reopened_by="alice", reason="Correction")


# ---------------------------------------------------------------------------
# The commands and the pages
# ---------------------------------------------------------------------------


@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    """A file-backed database the CLI, the API and the dashboard all reach."""
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "books.db"

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(str(db_file), detect_types=sqlite3.PARSE_DECLTYPES)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    seed = _connect()
    apply_schema(seed)
    seed.close()
    monkeypatch.setenv("KOMPTINE_AUTH", "0")
    for module in ("cli", "db", "api", "dashboard"):
        monkeypatch.setattr(f"komptine.{module}.get_connection", _connect)
    return _connect


def _run(*args: str, ok: bool = True) -> str:
    from komptine.cli import main

    result = CliRunner().invoke(main, list(args))
    assert (result.exit_code == 0) is ok, result.output
    return result.output


def test_the_commands(cli_db):
    out = _run("company", "set", "--name", "Exemple SNC", "--legal-form", "SNC",
               "--enterprise-number", ENTERPRISE, "--username", "agent")  # fmt: skip
    assert "legal_form: kap → app" in out and "legal_form_code: — → m011" in out
    assert "SNC / VOF (m011)" in _run("company", "show")
    assert "SComm/CommV" in _run("company", "set", "--legal-form", "x", "--username", "a", ok=False)

    refused = _run("bnb", "set-no-deposit", "--year", "2025", "--ground", "small",
                   "--basis", " ", "--username", "agent", ok=False)  # fmt: skip
    assert "requires a basis" in refused
    out = _run("bnb", "set-no-deposit", "--year", "2025", "--ground", "natural-persons",
               "--basis", BASIS, "--username", "agent")  # fmt: skip
    assert "no deposit due (art. 3:9, 2° CSA) recorded" in out
    assert "no deposit due (art. 3:9, 2° CSA) — recorded by agent" in _run(
        "bnb", "status", "--year", "2025"
    )
    out = _run("bnb", "clear-no-deposit", "--year", "2025", "--reason", "erreur",
               "--username", "agent")  # fmt: skip
    assert "cleared" in out
    assert "no deposit due" not in _run("bnb", "status", "--year", "2025")


def test_the_year_end_page_and_the_api_say_approved_not_deposited(cli_db):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    conn = cli_db()
    _books(conn, "SComm", "Exemple SComm")
    _no_deposit(conn)
    close_year(conn, 2025)
    conn.commit()
    conn.close()

    with TestClient(create_app()) as web:
        page = web.get("/dashboard/year-end?year=2025&lang=en").text
        assert "approved by the partners, not deposited" in page
        assert "<code>komptine bnb identity set --year 2025 --approval-date" in page
        assert "Mark BNB filed" not in page and "1. BNB annual accounts" not in page
        assert web.get("/bnb/status", params={"year": 2025}).json()["no_deposit"]["ground"] == (
            "natural_persons"
        )
        refused = web.post("/fiscal-periods/bnb/mark-filed", json={"year": 2025})
        assert refused.status_code >= 400 and "--approval-date" in refused.text

        conn = cli_db()
        _approve(conn)
        conn.commit()
        conn.close()
        page = web.get("/dashboard/year-end?year=2025").text
        assert "Record the approval" in page and "approved on 2026-05-20" in page
        marked = web.post("/fiscal-periods/bnb/mark-filed", json={"year": 2025})
        assert marked.status_code == 200, marked.text
        assert marked.json()["status"] == "approved"
        status = web.get("/fiscal-periods/filing-status", params={"year": 2025}).json()
        assert status["filing"]["bnb"]["no_deposit"]["approved_on"] == "2026-05-20"
        page = web.get("/dashboard/year-end?year=2025").text
        assert "Withdraw the approval" in page and "Withdraw BNB filing" not in page
        export = web.get("/dashboard/export?year=2025").text
        assert "No deposit of this year&#39;s annual accounts is due" in export


def test_the_year_end_page_of_an_srl_is_unchanged(cli_db):
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    conn = cli_db()
    _books(conn, "SRL", "Exemple SRL")
    close_year(conn, 2025)
    conn.commit()
    conn.close()
    with TestClient(create_app()) as web:
        page = web.get("/dashboard/year-end?year=2025").text
        assert "1. BNB annual accounts" in page and "Mark BNB filed" in page
        assert "File the BNB annual accounts first" in page
        assert "partners" not in page
        assert "No deposit" not in web.get("/dashboard/export?year=2025").text
        assert web.get("/bnb/status", params={"year": 2025}).json()["no_deposit"] is None

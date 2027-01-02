"""``komptine demo``: the invented company, built by the playbook's own commands.

The demo is the one place where every step of the playbook runs in a row on the same books:
bank statements, e-invoices, matching, booking, VAT returns, year end, tax, advice. A step
that breaks, or a figure that moves, fails here.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from komptine import demo
from komptine.exceptions import ValidationError

YEAR = 2025


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """The demo company of 2025, built once for the module."""
    root = tmp_path_factory.mktemp("workspaces")
    lines: list[str] = []
    result = demo.build("demo", year=YEAR, root=root, say=lines.append)
    return result, lines


@pytest.fixture
def books(built, monkeypatch):
    """A connection to the demo's database, its environment loaded for komptine's own readers."""
    from komptine.db import close_cached_connection, get_connection

    result, _ = built
    for key, value in result.workspace.environment().items():
        monkeypatch.setenv(key, value)
    close_cached_connection()
    conn = get_connection()
    yield conn
    conn.close()
    close_cached_connection()


def test_identifiers_pass_their_checks_and_are_computed():
    vat = demo.fake_vat(1)
    assert vat.startswith("BE09999") and int(vat[2:10]) % 97 == 97 - int(vat[10:])
    iban = demo.fake_iban(201)
    assert int("".join(str(int(ch, 36)) for ch in iban[4:] + iban[:4])) % 97 == 1
    digits = demo.structured_communication(2025003).strip("+").replace("/", "")
    assert int(digits[:10]) % 97 == int(digits[10:])


def test_the_plan_is_a_year_that_foots():
    plan = demo.plan(YEAR)
    assert len(plan.invoices) == 49 and len(plan.movements) == 79
    assert plan.closing_balance == Decimal("35412.24")
    assert [invoice.number for invoice in plan.unpaid] == ["LL-2025-0493", "2025-015"]
    running = Decimal("0")
    for movement in sorted(plan.movements, key=lambda m: m.day):
        running += movement.amount
        assert running >= 0, f"the account is overdrawn on {movement.day}"
    statements = json.loads(demo.statement_file(plan))["statements"]
    assert len(statements) == 12
    assert statements[0]["opening"]["balance"] == "0.00"
    assert statements[-1]["closing"] == {"date": "2025-12-31", "balance": "35412.24"}


def test_every_playbook_step_is_done(built, books):
    from komptine import doctor

    result, _ = built
    report = doctor.diagnose(books, YEAR, today=date(YEAR + 1, 6, 30), linked_conn=None)
    states = {step.step: step.status for step in report.steps}
    assert states == {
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
    assert result.commands > 50


def test_the_audit_finds_nothing(books):
    from komptine.audit import run_audit

    report = run_audit(books)
    assert [check.name for check in report.checks if not check.passed] == []


def test_the_books_tie_to_the_plan(books):
    plan = demo.plan(YEAR)
    bank = books.execute(
        "SELECT COUNT(*) AS n, SUM(CAST(amount AS REAL)) AS total FROM bank_transactions"
    ).fetchone()
    assert bank["n"] == 79 and round(bank["total"], 2) == float(plan.closing_balance)
    assert books.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 49
    unbooked = books.execute(
        "SELECT COUNT(*) FROM bank_transactions b WHERE NOT EXISTS "
        "(SELECT 1 FROM journal_entries j WHERE j.bank_transaction_id = b.id)"
    ).fetchone()[0]
    assert unbooked == 0


def test_the_four_vat_returns_are_filed_for_what_the_plan_owes(books):
    plan = demo.plan(YEAR)
    filed = {
        row["period"]: json.loads(row["grid_data"])
        for row in books.execute(
            "SELECT period, grid_data FROM vat_submissions "
            "WHERE year = ? AND period_type = 'quarter'",
            (YEAR,),
        ).fetchall()
    }
    assert sorted(filed) == [1, 2, 3, 4]
    for quarter, grids in filed.items():
        assert Decimal(str(grids["71"])) == plan.vat_due[quarter]


def test_the_tax_facts_and_the_advice(built):
    result, _ = built
    facts = result.facts
    assert facts["final"] is True and facts["blockers"] == []
    assert facts["accounts"]["turnover"] == "77400.00"
    assert facts["accounts"]["result_before_tax"] == "27030.22"
    assert facts["corporate_tax"]["reduced_rate_applied"] is True
    assert facts["corporate_tax"]["tax"] == "5391.82"
    assert facts["director_remuneration"]["amount"] == "41400.00"
    advice = (result.workspace.path / f"conseil-fiscal-{YEAR}.md").read_text(encoding="utf-8")
    assert "5 391,82 €" in advice and "1 347,95 €" in advice
    assert "Société inventée pour la démonstration" in advice
    assert advice.rstrip().endswith(
        "Ces pistes sont à valider avec votre comptable ou conseiller fiscal avant toute décision."
    )


def test_the_run_prints_its_commands_and_leaves_no_token(built, books):
    _, lines = built
    printed = "\n".join(lines)
    assert "$ compta demo import bank inbox/extraits.json" in printed
    assert "$ compta demo match auto --year 2025 --yes" in printed
    assert "POST /journal/entries" in printed
    live = books.execute("SELECT COUNT(*) FROM api_tokens WHERE revoked_at IS NULL").fetchone()[0]
    assert live == 0


def test_an_existing_workspace_is_refused(built):
    result, _ = built
    with pytest.raises(ValidationError, match="holds the demo") as refused:
        demo.build("demo", year=YEAR, root=result.workspace.path.parent, say=lambda line: None)
    assert "remove that folder" in str(refused.value)


def test_a_company_folder_is_never_called_the_demo(tmp_path):
    """The name asked for is a company's workspace: the refusal never says to remove it."""
    from komptine.workspace import create_workspace
    from tests.synthetic import valid_vat

    create_workspace(
        "alpha-nv",
        company_name="Alpha NV",
        legal_form="app",
        vat_number=valid_vat(21),
        enterprise_number=None,
        username="owner",
        root=tmp_path,
        vat_regime="quarterly",
    )
    with pytest.raises(ValidationError, match="not the demo's") as refused:
        demo.build("alpha-nv", year=YEAR, root=tmp_path, say=lambda line: None)
    assert "remove" not in str(refused.value).lower()
    assert (tmp_path / "alpha-nv" / ".env").is_file()


def test_a_company_named_like_the_demo_is_never_called_the_demo(tmp_path):
    """The demo company's own name, and a statement file (empty) where the demo keeps its
    own: still a company's workspace. Only the marker the demo writes says it is the demo's."""
    from komptine.workspace import create_workspace

    create_workspace(
        "alpha-conseil",
        company_name=demo.COMPANY_NAME,
        legal_form="app",
        vat_number=demo.COMPANY_VAT,
        enterprise_number=None,
        username="owner",
        root=tmp_path,
        vat_regime="quarterly",
    )
    inbox = tmp_path / "alpha-conseil" / "inbox"
    inbox.mkdir(exist_ok=True)
    (inbox / "extraits.json").write_text("", encoding="utf-8")

    with pytest.raises(ValidationError, match="not the demo's") as refused:
        demo.build("alpha-conseil", year=YEAR, root=tmp_path, say=lambda line: None)
    assert "remove" not in str(refused.value).lower()
    assert not (tmp_path / "alpha-conseil" / demo.DEMO_MARKER).exists()


@pytest.mark.parametrize("text", ["", "notes for the demo on Friday\n"])
def test_a_file_named_like_the_marker_is_no_marker(tmp_path, text):
    """A company's folder with a « .demo » of its own (empty, or notes): the marker is
    read by what it says, and the refusal never says to remove the folder."""
    from komptine.workspace import create_workspace
    from tests.synthetic import valid_vat

    create_workspace(
        "alpha-nv",
        company_name="Alpha NV",
        legal_form="app",
        vat_number=valid_vat(21),
        enterprise_number=None,
        username="owner",
        root=tmp_path,
        vat_regime="quarterly",
    )
    (tmp_path / "alpha-nv" / demo.DEMO_MARKER).write_text(text, encoding="utf-8")

    with pytest.raises(ValidationError, match="not the demo's") as refused:
        demo.build("alpha-nv", year=YEAR, root=tmp_path, say=lambda line: None)
    assert "remove" not in str(refused.value).lower()


def test_a_year_that_is_not_over_is_refused(tmp_path):
    with pytest.raises(ValidationError, match="is not over"):
        demo.build("demo", year=date.today().year, root=tmp_path, say=lambda line: None)
    assert not (tmp_path / "demo").exists()


def test_the_command(tmp_path):
    from click.testing import CliRunner

    from komptine.cli import main

    done = CliRunner().invoke(
        main, ["demo", "--slug", "essai", "--year", str(YEAR), "--workspaces", str(tmp_path)]
    )
    assert done.exit_code == 0, done.output
    assert "Done:" in done.output and "compta essai serve" in done.output
    again = CliRunner().invoke(
        main, ["demo", "--slug", "essai", "--year", str(YEAR), "--workspaces", str(tmp_path)]
    )
    assert again.exit_code != 0 and "already exists" in again.output

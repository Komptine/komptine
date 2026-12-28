"""Local mode: a SQLite file, a documents folder and `komptine setup`, on one computer."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from pathlib import Path

import pytest
from click.testing import CliRunner
from dotenv import dotenv_values

from komptine import storage
from komptine.exceptions import StorageError, ValidationError

#: Synthetic enterprise numbers (valid modulo 97), never a real company.
ENTERPRISE = "0123456749"
OTHER = "0987654394"

_ENV_KEYS = (
    "TURSO_DATABASE_URL",
    "TURSO_AUTH_TOKEN",
    "R2_ENDPOINT_URL",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET_NAME",
    "KOMPTINE_DB_PATH",
    "KOMPTINE_FILES_DIR",
    "KOMPTINE_USERS_FILE",
    "KOMPTINE_LOG_FILE",
    "KOMPTINE_WORKSPACES",
    "KOMPTINE_ALLOWED_HOSTS",
    "KOMPTINE_ALLOWED_ORIGINS",
    "KOMPTINE_AUTH",
    "KOMPTINE_SERVE_HOST",
)


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    """No company of the developer's shell may carry over; every key is restored after."""
    for key in _ENV_KEYS:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


def _setup(tmp_path: Path, **overrides):
    from komptine.workspace import create_workspace

    arguments = {
        "company_name": "Exemple SRL",
        "legal_form": "app",
        "vat_number": f"BE{ENTERPRISE}",
        "enterprise_number": None,
        "username": "admin",
        "root": tmp_path,
    }
    arguments.update(overrides)
    if arguments["vat_number"] is not None:
        arguments.setdefault("vat_regime", "quarterly")  # a VAT number says its regime
    return create_workspace("demo", **arguments)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A company created by `komptine setup`, with its environment loaded."""
    ws = _setup(tmp_path).workspace
    for key, value in ws.environment().items():
        monkeypatch.setenv(key, value)
    return ws


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def test_each_call_opens_its_own_connection_and_close_really_closes(workspace):
    from komptine.db import get_connection, is_local

    assert is_local()
    first, second = get_connection(), get_connection()
    assert first is not second
    assert first.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert first.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    first.execute("INSERT INTO company_info (key, value) VALUES ('probe', 'written')")
    first.commit()
    row = second.execute("SELECT value FROM company_info WHERE key = 'probe'").fetchone()
    assert row["value"] == "written"
    first.close()
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")
    assert second.execute("SELECT 1").fetchone()[0] == 1
    second.close()


def test_a_missing_local_database_is_refused(tmp_path, monkeypatch):
    from komptine.db import get_connection

    monkeypatch.setenv("KOMPTINE_DB_PATH", str(tmp_path / "absent.db"))
    with pytest.raises(RuntimeError, match="komptine setup"):
        get_connection()
    assert not (tmp_path / "absent.db").exists()


def test_two_databases_are_refused(workspace, monkeypatch):
    from komptine.db import get_connection

    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://elsewhere.example")
    with pytest.raises(RuntimeError, match="one database"):
        get_connection()


def test_no_database_configured():
    from komptine.db import get_connection

    with pytest.raises(RuntimeError, match="KOMPTINE_DB_PATH"):
        get_connection()


# ---------------------------------------------------------------------------
# Documents folder
# ---------------------------------------------------------------------------


def test_local_folder_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPTINE_FILES_DIR", str(tmp_path / "files"))
    assert storage.backend() == "local"
    assert storage.is_configured()
    key = "0cc175b9c0f1b6a831c399e269772661"

    assert storage.upload_file(key, b"%PDF-1.4 receipt", "Ticket café.pdf") == key
    assert storage.download_file(key) == (b"%PDF-1.4 receipt", "Ticket café.pdf", "application/pdf")
    assert storage.list_keys() == {key}
    assert sorted(p.name for p in (tmp_path / "files").iterdir()) == [".meta", key]

    storage.delete_file(key)
    assert storage.list_keys() == set()
    storage.delete_file(key)  # deleting twice is harmless, as on R2
    with pytest.raises(StorageError, match="not found"):
        storage.download_file(key)


@pytest.mark.parametrize("key", ["../outside", "sub/file", ".hidden", "", "a" * 200])
def test_a_key_cannot_leave_the_folder(tmp_path, monkeypatch, key):
    monkeypatch.setenv("KOMPTINE_FILES_DIR", str(tmp_path / "files"))
    with pytest.raises(StorageError, match="Invalid storage key"):
        storage.upload_file(key, b"x", "x.pdf")


def test_one_file_store_per_company(tmp_path, monkeypatch):
    monkeypatch.setenv("KOMPTINE_FILES_DIR", str(tmp_path / "files"))
    with pytest.raises(StorageError, match="bucket"):
        storage.list_keys("another-company")
    for key in ("R2_ENDPOINT_URL", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"):
        monkeypatch.setenv(key, "set")
    with pytest.raises(StorageError, match="one file store"):
        storage.is_configured()


def test_nothing_configured(monkeypatch):
    assert storage.backend() is None
    assert not storage.is_configured()
    with pytest.raises(StorageError, match="KOMPTINE_FILES_DIR"):
        storage.upload_file("abc", b"x", "x.pdf")


# ---------------------------------------------------------------------------
# komptine setup
# ---------------------------------------------------------------------------


def test_setup_creates_a_complete_workspace(tmp_path):
    from komptine.cli import main

    result = CliRunner().invoke(
        main,
        [
            "setup",
            "demo",
            "--company-name",
            "Exemple SRL",
            "--legal-form",
            "app",
            "--vat-number",
            f"BE {ENTERPRISE[:4]}.{ENTERPRISE[4:7]}.{ENTERPRISE[7:]}",
            "--vat-regime",
            "quarterly",
            "--workspaces",
            str(tmp_path),
        ],
    )
    assert result.exit_code == 0, result.output
    # Both ways of running it: an activated environment, and uv.
    assert "\n  compta demo serve" in result.output
    assert "uv run compta demo serve" in result.output
    assert f"set KOMPTINE_WORKSPACES={tmp_path.as_posix()}" in result.output
    folder = tmp_path / "demo"
    for name in (".env", "komptine.db", "users.json", "decisions.md", "files", "logs", "backups"):
        assert (folder / name).exists(), name

    env = dotenv_values(folder / ".env")
    assert env["KOMPTINE_DB_PATH"] == (folder / "komptine.db").as_posix()
    assert env["KOMPTINE_FILES_DIR"] == (folder / "files").as_posix()
    assert env["KOMPTINE_USERS_FILE"] == (folder / "users.json").as_posix()
    assert env["KOMPTINE_LOG_FILE"] == (folder / "logs" / "komptine.log").as_posix()
    assert env["KOMPTINE_AUTH"] == "1"  # a users file gone missing refuses every request
    assert "ANTHROPIC_API_KEY" not in env  # documented, commented out

    users = json.loads((folder / "users.json").read_text(encoding="utf-8"))
    assert users["admin"]["role"] == "superuser"
    assert users["admin"]["password"].startswith("pbkdf2")

    conn = sqlite3.connect(folder / "komptine.db")
    conn.row_factory = sqlite3.Row
    info = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM company_info")}
    assert info["name"] == "Exemple SRL"
    assert info["vat_number"] == f"BE{ENTERPRISE}"
    assert info["enterprise_number"] == ENTERPRISE
    assert info["legal_form"] == "app"
    own = conn.execute(
        "SELECT e.name FROM entities e JOIN entity_vat_numbers v ON v.entity_id = e.id "
        "WHERE e.id = ?",
        (int(info["own_entity_id"]),),
    ).fetchone()
    assert own["name"] == "Exemple SRL"
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] > 100
    assert conn.execute("SELECT COUNT(*) FROM _migrations").fetchone()[0] >= 1
    # A company with a VAT number: komptine prepares its returns from the current quarter.
    assert info["vat_filing"] == "quarter"
    assert re.fullmatch(r"\d{4}-Q[1-4]", info["vat_filing_start"])
    assert "VAT returns prepared by Komptine from" in result.output
    conn.close()


def test_setup_runs_again_without_touching_what_exists(tmp_path):
    first = _setup(tmp_path)
    env_file = first.workspace.env_file
    env_file.write_text(
        env_file.read_text(encoding="utf-8") + 'ANTHROPIC_API_KEY="kept"\n', encoding="utf-8"
    )
    again = _setup(tmp_path)
    assert again.created == []
    assert again.accounts_seeded == 0
    assert again.migrations == []
    assert dotenv_values(env_file)["ANTHROPIC_API_KEY"] == "kept"


def test_setup_without_vat_number(tmp_path):
    result = _setup(tmp_path, vat_number=None, enterprise_number=ENTERPRISE[1:])
    assert (result.vat_number, result.enterprise_number) == (None, ENTERPRISE)
    conn = sqlite3.connect(result.workspace.db_path)
    keys = {r[0] for r in conn.execute("SELECT key FROM company_info")}
    conn.close()
    assert "enterprise_number" in keys and "vat_number" not in keys
    assert "vat_filing" not in keys and result.vat_filing_start is None


def test_setup_takes_the_first_vat_quarter(tmp_path):
    result = _setup(tmp_path, vat_start="2027-Q1")
    assert result.vat_filing_start == "2027-Q1"


def test_setup_when_an_accountant_keeps_filing_the_vat(tmp_path):
    result = _setup(tmp_path, vat_filing=False)
    assert result.vat_filing_start is None
    conn = sqlite3.connect(result.workspace.db_path)
    keys = {r[0] for r in conn.execute("SELECT key FROM company_info")}
    conn.close()
    assert "vat_number" in keys and "vat_filing" not in keys
    with pytest.raises(ValidationError, match="first VAT quarter"):
        _setup(tmp_path / "other", vat_filing=False, vat_start="2027-Q1")


def test_a_mistyped_first_quarter_leaves_nothing_behind(tmp_path):
    """review-1185/s5: komptine.db was created first, and the corrected re-run never enabled."""
    with pytest.raises(ValidationError, match="is not a quarter"):
        _setup(tmp_path, vat_start="2027-q1")
    assert not (tmp_path / "demo").exists()
    assert _setup(tmp_path, vat_start="2027-Q1").vat_filing_start == "2027-Q1"


def _setup_cli(tmp_path, *extra: str):
    from komptine.cli import main

    return CliRunner().invoke(
        main,
        ["setup", "demo", "--company-name", "Exemple SRL", "--legal-form", "app",
         "--workspaces", str(tmp_path), *extra],
    )  # fmt: skip


def test_a_rerun_applies_the_vat_mode_it_is_given(tmp_path):
    """review-1188/demo_setup: --no-vat-filing on a re-run left the mode on, printed off."""
    vat = ("--vat-number", f"BE{ENTERPRISE}", "--vat-regime", "quarterly")
    first = _setup_cli(tmp_path, *vat, "--vat-start", "2027-Q1")
    assert "VAT returns prepared by Komptine from 2027-Q1 (quarterly)" in first.output
    off = _setup_cli(tmp_path, *vat, "--no-vat-filing")
    assert off.exit_code == 0, off.output
    assert "quarterly VAT returns filed outside Komptine: Komptine only checks them" in off.output
    db = tmp_path / "demo" / "komptine.db"
    assert "vat_filing" not in _company_info(db)
    # Without VAT options, a re-run leaves the mode as it is.
    assert (
        "filed outside Komptine" in _setup_cli(tmp_path, "--enterprise-number", ENTERPRISE).output
    )
    on = _setup_cli(tmp_path, *vat, "--vat-start", "2027-Q2")
    assert "VAT returns prepared by Komptine from 2027-Q2" in on.output
    moved = _setup_cli(tmp_path, *vat, "--vat-start", "2027-Q3")
    assert "from 2027-Q3" in moved.output
    kept = _setup_cli(tmp_path, *vat)  # no first quarter: the recorded start stays
    assert "from 2027-Q3" in kept.output
    assert _company_info(db)["vat_filing_start"] == "2027-Q3"


def test_a_rerun_cannot_stop_returns_komptine_recorded(tmp_path):
    from decimal import Decimal

    from komptine.db import connect_local
    from komptine.vat_filing import add_regularisation

    db = _setup(tmp_path, vat_start="2027-Q1").workspace.db_path
    conn = connect_local(db)
    add_regularisation(
        conn, 2027, 1, grid="61", amount=Decimal("1.00"), basis="x", username="admin"
    )
    conn.commit()
    conn.close()
    with pytest.raises(ValidationError, match="keeps doing so"):
        _setup(tmp_path, vat_filing=False)
    assert _company_info(db)["vat_filing_start"] == "2027-Q1"


def test_setup_franchise_can_record_the_enterprise_before_the_vat_number(tmp_path):
    result = _setup_cli(tmp_path, "--enterprise-number", ENTERPRISE, "--vat-regime", "franchise")
    assert result.exit_code == 0, result.output
    assert "franchise" in result.output and "VAT identification number" in result.output
    repeat = _setup(tmp_path, vat_number=None, enterprise_number=ENTERPRISE, vat_regime="franchise")
    assert (repeat.vat_number, repeat.vat_regime, repeat.vat_filing_start) == (
        None,
        "franchise",
        None,
    )
    with pytest.raises(ValidationError, match="go with the company's VAT number"):
        _setup(
            tmp_path,
            vat_number=None,
            enterprise_number=ENTERPRISE,
            vat_regime="franchise",
            vat_start="2026-Q3",
        )


def test_setup_records_the_vat_regime_and_files_only_quarterly(tmp_path):
    with pytest.raises(ValidationError, match="--vat-regime"):
        _setup(tmp_path, vat_regime=None)
    assert not (tmp_path / "demo").exists()
    with pytest.raises(ValidationError, match="go with the company's VAT number"):
        _setup(tmp_path, vat_number=None, enterprise_number=ENTERPRISE, vat_regime="quarterly")
    with pytest.raises(ValidationError, match="go with the company's VAT number"):
        _setup(tmp_path, vat_number=None, enterprise_number=ENTERPRISE, vat_regime="mixed")
    from komptine.workspace import create_workspace

    exempt = create_workspace(
        "exempt-demo",
        company_name="Exemple SRL",
        legal_form="app",
        vat_number=None,
        enterprise_number=ENTERPRISE,
        vat_regime="exempt",
        vat_filing=False,
        username="admin",
        root=tmp_path,
    )
    assert (exempt.vat_number, exempt.vat_regime, exempt.vat_filing_start) == (None, "exempt", None)
    assert _company_info(exempt.workspace.db_path)["vat_regime"] == "exempt"
    with pytest.raises(ValidationError, match="first VAT quarter"):
        _setup(tmp_path, vat_regime="monthly", vat_start="2027-Q1")

    monthly = _setup(tmp_path, vat_regime="monthly")
    assert (monthly.vat_regime, monthly.vat_filing_start) == ("monthly", None)
    info = _company_info(monthly.workspace.db_path)
    assert info["vat_regime"] == "monthly" and "vat_filing" not in info
    printed = _setup_cli(tmp_path, "--vat-number", f"BE{ENTERPRISE}", "--vat-regime", "franchise")
    assert "no periodic VAT return (franchise" in printed.output
    quarterly = _setup(tmp_path, vat_regime="quarterly")
    assert quarterly.vat_filing_start is not None
    # The regime is a company setting, audited, and changing it stops the mode.
    from komptine.company import set_company
    from komptine.db import connect_local

    conn = connect_local(quarterly.workspace.db_path)
    changed = set_company(conn, {"vat_regime": "mixed"}, username="admin")
    conn.commit()
    audited = conn.execute(
        "SELECT action FROM audit_log WHERE entity_type = 'company_info'"
        " AND entity_id = 'vat_regime' ORDER BY id"
    ).fetchall()
    conn.close()
    assert changed["vat_filing_start"][1] is None
    assert [r[0] for r in audited] == ["create", "update", "update", "update"]


def _company_info(db_path: Path) -> dict[str, str]:
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute("SELECT key, value FROM company_info").fetchall())
    finally:
        conn.close()


def _own_vat_numbers(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [
            r[0]
            for r in conn.execute(
                "SELECT v.vat_number FROM entity_vat_numbers v JOIN company_info c "
                "ON c.key = 'own_entity_id' AND v.entity_id = CAST(c.value AS INTEGER)"
            )
        ]
    finally:
        conn.close()


def test_a_corrected_rerun_leaves_no_vat_number_of_another_company(tmp_path):
    """First run with a VAT number; the correction: no VAT number, another enterprise number."""
    db = _setup(tmp_path).workspace.db_path
    corrected = _setup(tmp_path, vat_number=None, enterprise_number=OTHER)
    assert corrected.vat_number is None
    assert corrected.corrected["vat_number"] == (f"BE{ENTERPRISE}", None)
    assert corrected.corrected["enterprise_number"] == (ENTERPRISE, OTHER)
    assert corrected.corrected["vat_filing_start"][1] is None  # no VAT number, no VAT return
    info = _company_info(db)
    assert info["enterprise_number"] == OTHER
    assert "vat_number" not in info and "vat_filing" not in info
    assert _own_vat_numbers(db) == []
    conn = sqlite3.connect(db)
    audited = conn.execute(
        "SELECT action, entity_id FROM audit_log WHERE entity_type = 'company_info'"
    ).fetchall()
    conn.close()
    assert ("delete", "vat_number") in audited and ("disable", "vat_filing") in audited


def test_a_rerun_with_a_new_vat_number_moves_the_own_entity_to_it(tmp_path):
    db = _setup(tmp_path).workspace.db_path
    again = _setup(tmp_path, vat_number=f"BE{OTHER}")
    assert again.corrected["vat_number"] == (f"BE{ENTERPRISE}", f"BE{OTHER}")
    assert _company_info(db)["enterprise_number"] == OTHER
    assert _own_vat_numbers(db) == [OTHER[1:]]


def test_a_rerun_keeps_the_vat_number_of_the_same_company(tmp_path):
    db = _setup(tmp_path).workspace.db_path
    again = _setup(tmp_path, vat_number=None, enterprise_number=ENTERPRISE)
    assert (again.vat_number, again.corrected) == (f"BE{ENTERPRISE}", {})
    assert _own_vat_numbers(db) == [ENTERPRISE[1:]]


def test_a_first_setup_corrects_nothing(tmp_path):
    """An SRL's first setup does not print « corrected legal_form: kap → app »:
    the migrations seed « kap », nobody recorded it."""
    from komptine.cli import main

    first = _setup(tmp_path, root=tmp_path / "a")
    assert first.corrected == {}
    result = CliRunner().invoke(
        main,
        ["setup", "demo", "--company-name", "Exemple SRL", "--legal-form", "app",
         "--vat-number", f"BE{ENTERPRISE}", "--vat-regime", "quarterly",
         "--workspaces", str(tmp_path / "b")],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "corrected" not in result.output


def test_setup_prints_what_a_rerun_corrected(tmp_path):
    from komptine.cli import main

    _setup(tmp_path)
    result = CliRunner().invoke(
        main,
        ["setup", "demo", "--company-name", "Exemple SRL", "--legal-form", "app",
         "--enterprise-number", OTHER, "--workspaces", str(tmp_path)],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert f"corrected vat_number: BE{ENTERPRISE} → — (removed)" in result.output


def test_a_company_name_stays_on_one_line(tmp_path):
    """The name goes in a comment of the .env: a line break must not start a variable there."""
    ws = _setup(
        tmp_path, company_name="Exemple SRL\nANTHROPIC_BASE_URL=https://x.example"
    ).workspace
    assert "ANTHROPIC_BASE_URL" not in dotenv_values(ws.env_file)
    assert _company_info(ws.db_path)["name"] == "Exemple SRL ANTHROPIC_BASE_URL=https://x.example"


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"vat_number": "BE0123456789"}, "modulo-97"),
        ({"vat_number": "FR12345678901"}, "not a Belgian VAT number"),
        ({"enterprise_number": "0987654394"}, "different companies"),
        ({"vat_number": None}, "VAT number or its enterprise number"),
        ({"legal_form": "sprl"}, "legal form"),
        ({"company_name": " "}, "company name"),
    ],
)
def test_setup_refuses_bad_identity(tmp_path, overrides, message):
    with pytest.raises(ValidationError, match=message):
        _setup(tmp_path, **overrides)
    assert not (tmp_path / "demo").exists()


def test_setup_refuses_a_slug_with_a_path(tmp_path):
    from komptine.workspace import create_workspace

    with pytest.raises(ValidationError, match="slug"):
        create_workspace(
            "../demo",
            company_name="Exemple SRL",
            legal_form="app",
            vat_number=f"BE{ENTERPRISE}",
            enterprise_number=None,
            username="admin",
            root=tmp_path,
        )


@pytest.mark.parametrize(
    ("folder", "service"),
    [
        ("OneDrive - Exemple", "OneDrive"),
        ("Dropbox (Personal)", "Dropbox"),
        ("iCloudDrive", "iCloud"),
        ("Google Drive", "Google Drive"),
        ("My Drive", "Google Drive"),
        ("Mon Drive", "Google Drive"),
        ("Mijn Drive", "Google Drive"),
        ("Meine Ablage", "Google Drive"),
        ("Drive partagés", "Google Drive"),
        ("Drive partage\u0301s", "Google Drive"),  # as macOS spells it: decomposed
        ("Gedeelde drives", "Google Drive"),
        ("Box", "Box"),
        ("Nextcloud", "Nextcloud"),
        ("ownCloud", "ownCloud"),
        ("pCloud Drive", "pCloud"),
        ("CloudStorage", "a cloud-sync service"),
    ],
)
def test_setup_refuses_a_synchronised_folder(tmp_path, folder, service):
    with pytest.raises(ValidationError, match=service):
        _setup(tmp_path / folder / "komptine")
    assert not (tmp_path / folder).exists()


@pytest.mark.parametrize("slug", ["box", "nextcloud-conseil", "dropbox"])
def test_a_slug_is_not_read_as_a_synchronised_folder(tmp_path, slug):
    """The workspace's own folder is named after the company, not after a service."""
    from komptine.workspace import create_workspace

    result = create_workspace(
        slug,
        company_name="Exemple SRL",
        legal_form="app",
        vat_number=f"BE{ENTERPRISE}",
        enterprise_number=None,
        username="admin",
        root=tmp_path,
        vat_regime="quarterly",
    )
    assert result.workspace.db_path.is_file()


@pytest.mark.skipif(os.name != "nt", reason="drive labels are a Windows notion")
def test_a_drive_a_sync_service_mounts_is_refused(tmp_path, monkeypatch):
    """Google Drive and pCloud mount a drive of their own (G:, P:), whatever its folders."""
    from komptine import workspace

    monkeypatch.setattr(workspace, "_volume_label", lambda drive: "Google Drive")
    assert workspace.synced_service(tmp_path / "komptine") == "Google Drive"
    monkeypatch.setattr(workspace, "_volume_label", lambda drive: "pCloud Drive")
    with pytest.raises(ValidationError, match="pCloud"):
        _setup(tmp_path / "komptine")


@pytest.mark.parametrize(
    ("path", "share"),
    [
        (r"\\nas\compta\komptine", r"\\nas\compta"),
        ("//nas/compta/komptine", r"\\nas\compta"),
        (r"\\?\UNC\nas\compta\komptine", r"\\nas\compta"),
        (r"Z:\komptine", "Z:"),  # a drive mapped to a share
        (r"\\?\Z:\komptine", "Z:"),
        (r"C:\Users" + r"\exemple\komptine", None),
        (r"\\?\C:\Users" + r"\exemple\komptine", None),
    ],
)
def test_the_network_share_a_windows_path_is_on(monkeypatch, path, share):
    from pathlib import PureWindowsPath

    from komptine import workspace

    remote = {"Z:": workspace._DRIVE_REMOTE}
    monkeypatch.setattr(workspace, "_drive_type", lambda drive: remote.get(drive.upper(), 3))
    assert workspace._windows_share(PureWindowsPath(path)) == share


@pytest.mark.skipif(os.name != "nt", reason="UNC paths and mapped drives are Windows notions")
def test_setup_refuses_a_network_share(monkeypatch):
    """SQLite's WAL cannot work over a network file system; nothing is touched to find out."""
    from komptine import workspace

    with pytest.raises(ValidationError, match=r"network share \\\\nas\\compta"):
        _setup(Path(r"\\nas\compta\komptine"))
    monkeypatch.setattr(workspace, "_drive_type", lambda drive: workspace._DRIVE_REMOTE)
    with pytest.raises(ValidationError, match="network share Z:"):
        _setup(Path("Z:/komptine"))


def test_setup_refuses_a_folder_inside_a_git_checkout(tmp_path):
    """komptine cloned into ~/komptine must not receive the company workspaces under it."""
    (tmp_path / "komptine" / ".git").mkdir(parents=True)
    with pytest.raises(ValidationError, match="inside the git checkout"):
        _setup(tmp_path / "komptine")
    assert not (tmp_path / "komptine" / "demo").exists()


def _setup_command(*extra: str) -> list[str]:
    return [
        "setup",
        "demo",
        "--company-name",
        "Exemple SRL",
        "--legal-form",
        "app",
        "--vat-number",
        f"BE{ENTERPRISE}",
        "--vat-regime",
        "quarterly",
        *extra,
    ]


def test_setup_refuses_workspaces_inside_a_checkout_however_named(tmp_path, monkeypatch):
    """--workspaces and KOMPTINE_WORKSPACES, in a clone or in a worktree (whose .git is a file)."""
    from komptine.cli import main

    clone = tmp_path / "clone"
    (clone / ".git").mkdir(parents=True)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")

    by_option = CliRunner().invoke(main, _setup_command("--workspaces", str(clone / "clients")))
    assert by_option.exit_code != 0
    assert "inside the git checkout" in by_option.output

    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(worktree / "clients"))
    by_variable = CliRunner().invoke(main, _setup_command())
    assert by_variable.exit_code != 0
    assert "inside the git checkout" in by_variable.output
    assert not (clone / "clients").exists() and not (worktree / "clients").exists()


def test_setup_refuses_workspaces_inside_this_repository(monkeypatch):
    from komptine.cli import main
    from komptine.workspace import REPO_ROOT, git_checkout

    if git_checkout(REPO_ROOT) is None:
        pytest.skip("this copy of komptine is not a git checkout")
    inside = REPO_ROOT / "tmp-workspaces-never-created"
    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(inside))
    for command in (_setup_command(), _setup_command("--workspaces", str(inside))):
        result = CliRunner().invoke(main, command)
        assert result.exit_code != 0
        assert "inside the git checkout" in result.output
    assert not inside.exists()


def test_a_plain_folder_is_not_synchronised(tmp_path):
    from komptine.workspace import synced_service

    assert synced_service(tmp_path / "komptine" / "demo") is None


def test_onedrive_folders_include_the_organisations_libraries():
    """OneDrive syncs a SharePoint or Teams library to
    %USERPROFILE%\\<Organisation>\\<Site> - Documents, a path that names no service."""
    from pathlib import PureWindowsPath as P

    from komptine.workspace import _onedrive_folders, _sync_root_holding

    profile = P(r"E:\Profiles\jean")  # %USERPROFILE%, here on a drive of its own
    environ = {
        "OneDrive": r"E:\Profiles\jean\OneDrive - Alpha NV",
        "OneDriveCommercial": r"E:\Profiles\jean\OneDrive - Alpha NV",
        "OneDriveConsumer": r"D:\Perso\Nuage",  # moved and renamed: only the variable tells
    }
    roots = [("OneDrive", folder) for folder in _onedrive_folders(environ, profile)]
    for synced in (
        r"E:\Profiles\jean\Alpha NV\Comptabilite - Documents",
        r"e:\profiles\JEAN\alpha nv\Direction - Gedeelde documenten",
        r"E:\Profiles\jean\OneDrive - Alpha NV\komptine",
        r"D:\Perso\Nuage\komptine",
    ):
        assert _sync_root_holding(P(synced), roots) == "OneDrive", synced
    for plain in (
        r"E:\Profiles\jean\komptine",
        r"E:\Profiles\jean\Alpha NV archives",
        r"D:\Perso",
    ):
        assert _sync_root_holding(P(plain), roots) is None, plain
    personal = _onedrive_folders({"OneDrive": r"E:\Profiles\jean\OneDrive"}, profile)
    assert personal == [P(r"E:\Profiles\jean\OneDrive")]  # no organisation, no libraries
    assert _onedrive_folders({}, profile) == []


@pytest.mark.skipif(os.name != "nt", reason="OneDrive's variables and sync roots are Windows'")
def test_setup_refuses_a_onedrive_library_and_a_registered_sync_root(tmp_path, monkeypatch):
    from pathlib import PureWindowsPath

    from komptine import workspace

    registered = workspace._registered_sync_roots()  # read from this computer's registry
    assert all(isinstance(c, str) and isinstance(f, PureWindowsPath) for c, f in registered)

    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OneDriveCommercial", str(tmp_path / "OneDrive - Alpha NV"))
    library = tmp_path / "Alpha NV" / "Comptabilite - Documents"
    library.mkdir(parents=True)
    with pytest.raises(ValidationError, match="a folder OneDrive synchronises"):
        _setup(library)
    proton = tmp_path / "PtnD" / "My files"
    monkeypatch.setattr(
        workspace, "_registered_sync_roots", lambda: [("ProtonDrive", PureWindowsPath(proton))]
    )
    with pytest.raises(ValidationError, match="a folder ProtonDrive synchronises"):
        _setup(proton)
    assert list(library.iterdir()) == [] and not proton.exists()


@pytest.mark.skipif(os.name != "nt", reason="the user folder's access list is Windows'")
def test_setup_refuses_a_folder_outside_the_user_folder_on_windows(tmp_path, monkeypatch):
    """Outside %USERPROFILE% a workspace inherits its drive's access list,
    which lets every account of the computer read the books and change users.json."""
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setenv("USERPROFILE", str(profile))
    with pytest.raises(ValidationError, match=r"outside your user folder"):
        _setup(tmp_path / "Comptabilite")
    assert not (tmp_path / "Comptabilite").exists()
    assert _setup(profile / "komptine").workspace.db_path.is_file()


# ---------------------------------------------------------------------------
# compta <slug>
# ---------------------------------------------------------------------------


def test_compta_finds_the_workspace(tmp_path, monkeypatch):
    from komptine.console import load_company

    ws = _setup(tmp_path).workspace
    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(tmp_path))
    monkeypatch.setenv("TURSO_DATABASE_URL", "libsql://previous.example")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert load_company("demo", repo) == ws.env_file
    assert os.environ["KOMPTINE_DB_PATH"] == ws.db_path.as_posix()
    assert "TURSO_DATABASE_URL" not in os.environ
    assert "KOMPTINE_WORKSPACES" not in os.environ  # a KOMPTINE_ key: purged, then reloaded


def test_compta_reads_the_api_key_of_the_workspace(tmp_path, monkeypatch):
    """Path B of step 04: the key the agent writes in the workspace's .env is the one used."""
    from komptine.console import load_company

    ws = _setup(tmp_path).workspace
    with ws.env_file.open("a", encoding="utf-8") as stream:
        stream.write("ANTHROPIC_API_KEY=workspace\n")  # short: never mistaken for a real key
    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "shell")  # restored after the test
    load_company("demo", tmp_path / "no-repo-env")
    assert os.environ["ANTHROPIC_API_KEY"] == "workspace"


def test_compta_loads_the_repository_env(tmp_path, monkeypatch):
    from komptine.console import company_env_file

    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(tmp_path / "no-workspace"))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "demo.env").write_text("TURSO_DATABASE_URL=libsql://db.example\nTURSO_AUTH_TOKEN=t\n")
    assert company_env_file("demo", repo) == repo / "demo.env"


def test_compta_refuses_a_slug_with_two_environments(tmp_path, monkeypatch):
    """A repository <slug>.env must never silently win over the workspace setup just made."""
    from komptine.console import company_env_file

    ws = _setup(tmp_path).workspace
    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "demo.env").write_text("TURSO_DATABASE_URL=libsql://db.example\nTURSO_AUTH_TOKEN=t\n")
    with pytest.raises(ValueError, match="Two environments for demo") as refused:
        company_env_file("demo", repo)
    assert str(repo / "demo.env") in str(refused.value)
    assert str(ws.env_file) in str(refused.value)


def test_setup_refuses_a_slug_the_repository_already_names(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "demo.env").write_text("TURSO_DATABASE_URL=libsql://db.example\nTURSO_AUTH_TOKEN=t\n")
    with pytest.raises(ValidationError, match="already names a company 'demo'"):
        _setup(tmp_path / "workspaces", repo_root=repo)
    assert not (tmp_path / "workspaces").exists()
    assert _setup(tmp_path / "workspaces", repo_root=tmp_path / "other-repo").created


def test_compta_without_any_env(tmp_path, monkeypatch):
    from komptine.console import company_env_file

    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(tmp_path))
    with pytest.raises(ValueError, match="komptine setup demo"):
        company_env_file("demo", tmp_path)


def test_compta_refuses_two_databases(tmp_path, monkeypatch):
    from komptine.console import load_company

    ws = _setup(tmp_path).workspace
    with ws.env_file.open("a", encoding="utf-8") as stream:
        stream.write("TURSO_DATABASE_URL=libsql://db.example\n")
    monkeypatch.setenv("KOMPTINE_WORKSPACES", str(tmp_path))
    with pytest.raises(ValueError, match="two databases"):
        load_company("demo", tmp_path / "no-repo-env")


# ---------------------------------------------------------------------------
# One-time login links
# ---------------------------------------------------------------------------


def test_a_login_link_signs_in_once(workspace):
    from komptine.auth import issue_login_link, list_sessions, sign_in_with_link, verify_session
    from komptine.db import get_connection

    conn = get_connection()
    token = issue_login_link(conn, "admin", hours=1)
    session = sign_in_with_link(conn, token, ip="127.0.0.1", user_agent="Browser")
    assert verify_session(conn, session) == "admin"
    assert sign_in_with_link(conn, token, ip="127.0.0.1", user_agent=None) is None
    assert sign_in_with_link(conn, "unknown-token", ip="127.0.0.1", user_agent=None) is None
    row = conn.execute("SELECT token_hash, used_ip FROM login_links").fetchone()
    assert token not in row["token_hash"]
    assert row["used_ip"] == "127.0.0.1"
    assert [s["user_agent"] for s in list_sessions(conn, "admin")] == ["Browser"]
    conn.close()


def test_an_expired_or_orphaned_link_signs_nobody_in(workspace):
    from komptine.auth import issue_login_link, load_users, save_users, sign_in_with_link
    from komptine.db import get_connection

    conn = get_connection()
    expired = issue_login_link(conn, "admin", hours=1)
    conn.execute("UPDATE login_links SET expires_at = datetime('now', '-1 minute')")
    conn.commit()
    assert sign_in_with_link(conn, expired, ip=None, user_agent=None) is None

    orphan = issue_login_link(conn, "admin", hours=1)
    save_users({})
    assert sign_in_with_link(conn, orphan, ip=None, user_agent=None) is None
    assert load_users() == {}
    assert conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    conn.close()


class _HookedConnection(sqlite3.Connection):
    """A connection that runs ``after_commit`` once, after its first commit."""

    after_commit = None

    def commit(self):
        super().commit()
        hook, type(self).after_commit = type(self).after_commit, None
        if hook is not None:
            hook()


def _connect_hooked(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), factory=_HookedConnection, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn


def test_a_link_used_during_a_reset_leaves_no_session(workspace):
    """The reset revokes the sessions and the links together: a link redeemed during the
    reset opens no session the reset does not revoke."""
    from komptine.auth import list_sessions, revoke_all_sessions, sign_in_with_link

    fresh_link = _link()
    opened: list[str | None] = []

    def holder_clicks():
        conn = _connect_hooked(workspace.db_path)
        opened.append(sign_in_with_link(conn, fresh_link, ip=None, user_agent=None))
        conn.close()

    _HookedConnection.after_commit = holder_clicks
    reset = _connect_hooked(workspace.db_path)
    revoke_all_sessions(reset, "admin")  # the holder clicks right after the reset's commit
    assert opened == [None]
    assert list_sessions(reset, "admin") == []
    reset.close()


def test_a_reset_during_a_link_sign_in_leaves_no_session(workspace):
    """The other side: the reset runs once the link's session is written, before the
    link is consumed — the sign-in then finds its link revoked and revokes its session."""
    from komptine.auth import list_sessions, revoke_all_sessions, sign_in_with_link

    fresh_link = _link()

    def reset():
        conn = _connect_hooked(workspace.db_path)
        revoke_all_sessions(conn, "admin")
        conn.close()

    _HookedConnection.after_commit = reset  # create_session's commit
    holder = _connect_hooked(workspace.db_path)
    assert sign_in_with_link(holder, fresh_link, ip=None, user_agent=None) is None
    assert list_sessions(holder, "admin") == []
    holder.close()


@pytest.mark.parametrize(("user", "hours"), [("nobody", 1), ("admin", 0), ("admin", 721)])
def test_login_link_refusals(workspace, user, hours):
    from komptine.auth import issue_login_link
    from komptine.db import get_connection

    conn = get_connection()
    with pytest.raises(ValueError):
        issue_login_link(conn, user, hours=hours)
    conn.close()


def _link(user: str = "admin") -> str:
    from komptine.auth import issue_login_link
    from komptine.db import get_connection

    conn = get_connection()
    try:
        return issue_login_link(conn, user, hours=1)
    finally:
        conn.close()


def _redeem(token: str) -> str | None:
    """Who the link signs in, if anyone."""
    from komptine.auth import sign_in_with_link, verify_session
    from komptine.db import get_connection

    conn = get_connection()
    try:
        session = sign_in_with_link(conn, token, ip=None, user_agent=None)
        return None if session is None else verify_session(conn, session)
    finally:
        conn.close()


def _add_user(name: str, password: str):
    from komptine.cli import main

    result = CliRunner().invoke(
        main, ["auth", "add-user", name, "--superuser"], input=f"{password}\n{password}\n"
    )
    assert result.exit_code == 0, result.output
    return result


def test_a_password_reset_revokes_the_unused_links(workspace):
    fresh_link = _link()
    reset = _add_user("admin", "a-new-password")
    assert "Signed 'admin' out everywhere" in reset.output
    assert _redeem(fresh_link) is None


def test_a_removed_user_leaves_no_credential_to_whoever_gets_the_name(workspace):
    from komptine.auth import create_session, issue_token, validate_bearer_token, verify_session
    from komptine.cli import main
    from komptine.db import get_connection

    links = [_link(), _link()]
    conn = get_connection()
    session = create_session(conn, "admin")
    _record, api_token = issue_token(conn, "admin", "agent")
    conn.close()
    removed = CliRunner().invoke(main, ["auth", "remove-user", "admin"])
    assert removed.exit_code == 0, removed.output
    assert "Revoked 1 session(s), 1 API token(s)" in removed.output
    _add_user("admin", "another-person-pw")  # someone else, under the same name
    conn = get_connection()
    assert verify_session(conn, session) is None
    assert validate_bearer_token(conn, api_token) is None
    conn.close()
    assert [_redeem(token) for token in links] == [None, None]


def test_a_name_new_to_the_users_file_revokes_nothing_and_says_what_still_signs_in(workspace):
    """A user taken out of users.json by hand: adding the name again lists what it left."""
    from komptine.auth import create_session, issue_token, save_users, verify_session
    from komptine.db import get_connection

    fresh_link = _link()
    conn = get_connection()
    session = create_session(conn, "admin")
    record, _api_token = issue_token(conn, "admin", "agent")
    conn.close()
    save_users({})
    added = _add_user("admin", "another-person-pw").output
    assert "'admin' is new in this users file: nothing was revoked" in added
    assert "1 session(s): `komptine auth add-user admin` once more" in added
    assert f"API token #{record['id']} (agent): `komptine token revoke {record['id']}`" in added
    assert "1 unused login link(s): `komptine auth revoke-links --user admin" in added
    conn = get_connection()
    assert verify_session(conn, session) == "admin"
    conn.close()
    assert _redeem(fresh_link) == "admin"
    # Nothing left under a name: nothing to say.
    quiet = _add_user("clerk", "a-clerk-password").output
    assert "nothing was revoked" not in quiet


def test_add_user_from_another_users_file_leaves_the_servers_user_alone(
    workspace, tmp_path, monkeypatch
):
    """Run where KOMPTINE_USERS_FILE is not the server's, add-user leaves the server's
    token alone."""
    from komptine.auth import issue_token, validate_bearer_token
    from komptine.db import get_connection

    conn = get_connection()
    _record, api_token = issue_token(conn, "admin", "integration")
    conn.close()
    laptop = tmp_path / "laptop" / "users.json"
    laptop.parent.mkdir()
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(laptop))  # the operator's, not the server's
    out = _add_user("admin", "a-laptop-password").output
    assert "nothing was revoked" in out and "`komptine token revoke" in out
    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(workspace.users_file))  # back on the server
    conn = get_connection()
    assert validate_bearer_token(conn, api_token) == "admin"
    conn.close()


def test_revoke_links_is_scoped_and_audited(workspace):
    from komptine.auth import hash_password, load_users, save_users
    from komptine.cli import main
    from komptine.db import get_connection

    users = load_users()
    users["clerk"] = {"password": hash_password("a-password"), "role": "user"}
    save_users(users)
    admin_link, clerk_link = _link("admin"), _link("clerk")

    blank = CliRunner().invoke(main, ["auth", "revoke-links", "--by", "operator", "--reason", " "])
    assert blank.exit_code != 0 and "reason" in blank.output
    one = CliRunner().invoke(
        main,
        ["auth", "revoke-links", "--user", "admin", "--by", "operator", "--reason", "shared"],
    )
    assert one.exit_code == 0, one.output
    assert "Revoked 1 unused login link(s) of admin" in one.output
    assert _redeem(admin_link) is None
    every = CliRunner().invoke(
        main, ["auth", "revoke-links", "--by", "operator", "--reason", "rotation"]
    )
    assert "Revoked 1 unused login link(s) of every user" in every.output
    assert _redeem(clerk_link) is None

    conn = get_connection()
    audited = conn.execute(
        "SELECT username, action, entity_id, changes FROM audit_log "
        "WHERE entity_type = 'login_links' ORDER BY id"
    ).fetchall()
    kept = conn.execute("SELECT COUNT(*) FROM login_links WHERE revoked_at IS NOT NULL").fetchone()
    conn.close()
    assert [(r["username"], r["action"], r["entity_id"]) for r in audited] == [
        ("operator", "revoke", "admin"),
        ("operator", "revoke", "*"),
    ]
    assert json.loads(audited[0]["changes"])["reason"] == "shared"
    assert kept[0] == 2  # revoked, never deleted


# ---------------------------------------------------------------------------
# The app in local mode
# ---------------------------------------------------------------------------


@pytest.fixture
def client(workspace, monkeypatch):
    """The app as `komptine serve` starts it in local mode: bound to 127.0.0.1."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_SERVE_HOST", "127.0.0.1")
    with TestClient(create_app(), base_url="http://127.0.0.1:8000") as c:
        yield c


def test_health_names_the_local_mode(client):
    assert client.get("/health").json() == {"status": "ok", "db": "sqlite", "files": "local"}


def test_login_link_route(client):
    from komptine.auth import issue_login_link
    from komptine.db import get_connection

    assert client.get("/dashboard/", follow_redirects=False).headers["location"].endswith("/login")
    conn = get_connection()
    token = issue_login_link(conn, "admin", hours=1)
    conn.close()

    signed_in = client.get(f"/login/link/{token}", follow_redirects=False)
    assert signed_in.status_code == 302
    assert signed_in.headers["location"] == "/dashboard/"
    cookie = signed_in.headers["set-cookie"]
    assert cookie.startswith("komptine_session=")
    assert "HttpOnly" in cookie and "secure" not in cookie.lower()
    page = client.get("/dashboard/")
    assert page.status_code == 200
    assert "/login" not in str(page.url)

    again = client.get(f"/login/link/{token}", follow_redirects=False)
    assert again.status_code == 401
    assert "already been used" in again.text


@pytest.mark.parametrize("serve_host", ["0.0.0.0", "192.0.2.10", None])
def test_a_server_beyond_the_loopback_sets_a_secure_cookie(workspace, monkeypatch, serve_host):
    """Bound to another address, or started otherwise than by `komptine serve`: HTTPS rules."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    if serve_host is not None:
        monkeypatch.setenv("KOMPTINE_SERVE_HOST", serve_host)
    monkeypatch.setenv("KOMPTINE_ALLOWED_HOSTS", "compta.example.test")
    with TestClient(create_app(), base_url="https://compta.example.test") as c:
        signed_in = c.get(f"/login/link/{_link()}", follow_redirects=False)
    assert signed_in.status_code == 302
    assert "secure" in signed_in.headers["set-cookie"].lower()


@pytest.mark.parametrize("admitted", ["books.example.test", "*", "192.0.2.10"])
def test_a_loopback_server_reached_under_another_name_sets_a_secure_cookie(
    workspace, monkeypatch, admitted
):
    """Behind a TLS proxy to 127.0.0.1 the cookie is Secure."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_SERVE_HOST", "127.0.0.1")
    monkeypatch.setenv("KOMPTINE_ALLOWED_HOSTS", f"127.0.0.1,localhost,{admitted}")
    with TestClient(create_app(), base_url="https://127.0.0.1") as c:
        signed_in = c.get(f"/login/link/{_link()}", follow_redirects=False)
    assert signed_in.status_code == 302
    assert "secure" in signed_in.headers["set-cookie"].lower()


def test_only_loopback_names_keep_a_server_on_this_computer():
    from komptine.auth import reachable_on_loopback_only

    assert reachable_on_loopback_only("127.0.0.1", ["127.0.0.1", "localhost", "::1"])
    assert reachable_on_loopback_only("::1", ["127.0.0.1", "localhost", "[::1]"])
    assert not reachable_on_loopback_only("127.0.0.1", ["127.0.0.1", "books.example.test"])
    assert not reachable_on_loopback_only("127.0.0.1", ["*"])
    assert not reachable_on_loopback_only("0.0.0.0", ["127.0.0.1", "localhost"])
    assert not reachable_on_loopback_only(None, ["127.0.0.1"])


def test_the_dashboard_password_change_revokes_the_unused_links(client):
    from komptine.auth import set_password

    set_password("admin", "an-old-password")
    assert client.get(f"/login/link/{_link()}", follow_redirects=False).status_code == 302
    unused = _link()
    changed = client.post(
        "/dashboard/account/change-password",
        data={
            "current_password": "an-old-password",
            "new_password": "a-brand-new-password",
            "confirm_password": "a-brand-new-password",
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303 and "msg=" in changed.headers["location"]
    assert _redeem(unused) is None


def test_signing_out_the_other_sessions_revokes_the_unused_links(client):
    assert client.get(f"/login/link/{_link()}", follow_redirects=False).status_code == 302
    unused = _link()
    signed_out = client.post("/dashboard/account/sessions/revoke-others", follow_redirects=False)
    assert signed_out.status_code == 303
    assert _redeem(unused) is None
    assert client.get("/dashboard/account").status_code == 200  # the session asking stays


def test_only_the_loopback_names_reach_the_app(client):
    assert client.get("/health", headers={"host": "rebound.example"}).status_code == 400
    assert client.get("/health", headers={"host": "localhost:8000"}).status_code == 200


def test_no_cross_origin_caller_by_default(client):
    """Only an origin KOMPTINE_ALLOWED_ORIGINS names is admitted."""
    response = client.get("/health", headers={"origin": "https://elsewhere.example"})
    assert "access-control-allow-origin" not in response.headers


def test_a_server_admits_no_cross_origin_caller_by_default(workspace, monkeypatch):
    """Outside local mode too: no origin is built in."""
    from fastapi.testclient import TestClient

    import komptine.api

    monkeypatch.setattr(komptine.api, "is_local", lambda: False)
    with TestClient(komptine.api.create_app()) as c:
        response = c.get("/health", headers={"origin": "https://elsewhere.example"})
    assert "access-control-allow-origin" not in response.headers


def test_an_origin_named_in_local_mode_is_admitted(workspace, monkeypatch):
    """The control of the test above: the request it sends is one CORS answers."""
    from fastapi.testclient import TestClient

    from komptine.api import create_app

    monkeypatch.setenv("KOMPTINE_ALLOWED_ORIGINS", "https://compta.example.test")
    with TestClient(create_app(), base_url="http://127.0.0.1:8000") as c:
        response = c.get("/health", headers={"origin": "https://compta.example.test"})
    assert response.headers["access-control-allow-origin"] == "https://compta.example.test"


def test_files_go_to_the_local_folder(client, workspace):
    from komptine.auth import create_session
    from komptine.db import get_connection

    conn = get_connection()
    client.cookies.set("komptine_session", create_session(conn, "admin"))
    conn.close()
    uploaded = client.post(
        "/files", files={"file": ("ticket.pdf", b"%PDF-1.4 x", "application/pdf")}
    )
    assert uploaded.status_code == 201, uploaded.text
    file_id = uploaded.json()["file_id"]
    assert (workspace.files_dir / file_id).read_bytes() == b"%PDF-1.4 x"
    assert client.get(f"/files/{file_id}").content == b"%PDF-1.4 x"


# ---------------------------------------------------------------------------
# komptine serve, komptine db backup
# ---------------------------------------------------------------------------


@pytest.fixture
def uvicorn_calls(monkeypatch):
    import uvicorn

    calls: list[dict] = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(kwargs))
    return calls


def test_serve_defaults_in_local_mode(workspace, uvicorn_calls):
    from komptine.cli import main
    from komptine.db import get_connection

    result = CliRunner().invoke(main, ["serve", "--port", "8765"])
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:8765/login/link/" in result.output
    (call,) = uvicorn_calls
    assert (call["host"], call["port"], call["workers"]) == ("127.0.0.1", 8765, 1)
    assert os.environ["KOMPTINE_SERVE_HOST"] == "127.0.0.1"  # what the app reads
    log_file = call["log_config"]["handlers"]["file"]["filename"]
    assert Path(log_file) == workspace.log_file
    conn = get_connection()
    assert conn.execute("SELECT COUNT(*) FROM login_links").fetchone()[0] == 1
    conn.close()


def test_serve_does_not_start_on_a_failed_migration(workspace, uvicorn_calls, monkeypatch):
    """serve does not swallow a failed migration and serve a half-migrated database."""
    from komptine.cli import main

    def failing(*_args, **_kwargs):
        raise RuntimeError("no such column: example_column")

    monkeypatch.setattr("komptine.db.migrate", failing)
    result = CliRunner().invoke(main, ["serve"])
    assert result.exit_code != 0
    assert "could not be brought up to date" in result.output
    assert "no such column: example_column" in result.output
    assert uvicorn_calls == []


def test_serve_keeps_auth_on_once_it_started_with_users(workspace, uvicorn_calls, monkeypatch):
    from komptine.cli import main

    monkeypatch.delenv("KOMPTINE_AUTH")  # a workspace created before setup wrote it
    result = CliRunner().invoke(main, ["serve"])
    assert result.exit_code == 0, result.output
    assert os.environ["KOMPTINE_AUTH"] == "1"


def test_serve_on_the_ipv6_loopback_names_the_host_in_its_link(workspace, uvicorn_calls):
    from komptine.cli import main

    result = CliRunner().invoke(main, ["serve", "--host", "::1"])
    assert result.exit_code == 0, result.output
    assert "http://localhost:8000/login/link/" in result.output


def test_serve_beyond_this_computer_needs_a_user(workspace, uvicorn_calls):
    from komptine.cli import main

    workspace.users_file.unlink()
    refused = CliRunner().invoke(main, ["serve", "--host", "0.0.0.0"])
    assert refused.exit_code != 0
    assert "create a user first" in refused.output
    assert uvicorn_calls == []


def test_serve_beyond_this_computer_is_a_server(workspace, uvicorn_calls, monkeypatch):
    """No login link on its output (a server's is kept), no host name it was not given."""
    from komptine.cli import main
    from komptine.db import get_connection

    everywhere = CliRunner().invoke(main, ["serve", "--host", "0.0.0.0"])
    assert everywhere.exit_code != 0
    assert "KOMPTINE_ALLOWED_HOSTS" in everywhere.output
    assert uvicorn_calls == []

    monkeypatch.setenv("KOMPTINE_ALLOWED_HOSTS", "compta.example.test")
    served = CliRunner().invoke(main, ["serve", "--host", "0.0.0.0"])
    assert served.exit_code == 0, served.output
    assert "/login/link/" not in served.output
    assert "komptine auth login-link <user>" in served.output
    assert os.environ["KOMPTINE_ALLOWED_HOSTS"] == "compta.example.test"
    assert os.environ["KOMPTINE_SERVE_HOST"] == "0.0.0.0"

    monkeypatch.delenv("KOMPTINE_ALLOWED_HOSTS")
    one_address = CliRunner().invoke(main, ["serve", "--host", "192.0.2.10"])
    assert one_address.exit_code == 0, one_address.output
    assert "/login/link/" not in one_address.output
    assert os.environ["KOMPTINE_ALLOWED_HOSTS"] == "127.0.0.1,localhost,192.0.2.10"
    conn = get_connection()
    assert conn.execute("SELECT COUNT(*) FROM login_links").fetchone()[0] == 0
    conn.close()


def test_serve_behind_a_proxy_prints_no_link(workspace, uvicorn_calls, monkeypatch):
    """Bound to 127.0.0.1 but admitting a public name (a reverse proxy's), serve prints no
    7-day superuser link into the service's journal."""
    from komptine.cli import main
    from komptine.db import get_connection

    monkeypatch.setenv("KOMPTINE_ALLOWED_HOSTS", "127.0.0.1,localhost,books.example.test")
    served = CliRunner().invoke(main, ["serve"])
    assert served.exit_code == 0, served.output
    assert "/login/link/" not in served.output
    assert "KOMPTINE_ALLOWED_HOSTS (books.example.test) makes the dashboard reachable" in (
        served.output
    )
    assert "komptine auth login-link <user> --base-url https://" in served.output
    (call,) = uvicorn_calls
    assert call["host"] == "127.0.0.1"
    conn = get_connection()
    assert conn.execute("SELECT COUNT(*) FROM login_links").fetchone()[0] == 0
    conn.close()

    workspace.users_file.unlink()  # no user: the dashboard would be open to the proxy's callers
    refused = CliRunner().invoke(main, ["serve"])
    assert refused.exit_code != 0
    assert "create a user first" in refused.output


def test_serve_keeps_its_defaults_on_turso(tmp_path, monkeypatch, uvicorn_calls):
    from komptine.cli import main
    from tests.dbtemplate import apply_schema

    db_file = tmp_path / "remote-stand-in.db"
    seed = sqlite3.connect(db_file)
    apply_schema(seed)
    seed.close()

    def _connect(*_args, **_kwargs):
        conn = sqlite3.connect(db_file)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setattr("komptine.cli.get_connection", _connect)
    # A server has users: without any it refuses to start.
    from komptine.auth import hash_password, save_users

    monkeypatch.setenv("KOMPTINE_USERS_FILE", str(tmp_path / "users.json"))
    save_users({"admin": {"password": hash_password("pw"), "role": "superuser"}})
    result = CliRunner().invoke(main, ["serve", "--log-file", str(tmp_path / "komptine.log")])
    assert result.exit_code == 0, result.output
    (call,) = uvicorn_calls
    assert (call["host"], call["workers"]) == ("0.0.0.0", 3)
    assert "/login/link/" not in result.output


def test_db_backup(workspace):
    from komptine.cli import main

    target = workspace.backups_dir / "copy.db"
    result = CliRunner().invoke(main, ["db", "backup", "--output", str(target)])
    assert result.exit_code == 0, result.output
    copy = sqlite3.connect(target)
    assert copy.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone() == (
        "Exemple SRL",
    )
    copy.close()
    again = CliRunner().invoke(main, ["db", "backup", "--output", str(target)])
    assert again.exit_code != 0
    assert "already exists" in again.output

    default = CliRunner().invoke(main, ["db", "backup"])
    assert default.exit_code == 0, default.output
    assert len(list(workspace.backups_dir.glob("komptine-*.db"))) == 1


def test_db_backup_is_for_local_databases():
    from komptine.cli import main

    result = CliRunner().invoke(main, ["db", "backup"])
    assert result.exit_code != 0
    assert "local database" in result.output


# ---------------------------------------------------------------------------
# The workspace is its owner's alone
# ---------------------------------------------------------------------------


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def owner_modes(tmp_path):
    """POSIX permissions under the usual umask (022: world-readable); skipped where chmod
    has no effect (Windows, where the user profile's ACL keeps other accounts out)."""
    probe = tmp_path / "probe"
    probe.write_text("x", encoding="utf-8")
    probe.chmod(0o600)
    if os.name != "posix" or _mode(probe) != 0o600:
        pytest.skip("chmod has no effect here")
    probe.unlink()
    previous = os.umask(0o022)
    yield
    os.umask(previous)


def test_the_workspace_is_created_for_its_owner_only(tmp_path, owner_modes):
    ws = _setup(tmp_path / "workspaces").workspace
    assert _mode(tmp_path / "workspaces") == 0o700  # created by setup: it lists the companies
    for folder in (ws.path, ws.files_dir, ws.log_file.parent, ws.backups_dir):
        assert _mode(folder) == 0o700, folder
    for file in (ws.env_file, ws.users_file, ws.db_path, ws.decisions_file):
        assert _mode(file) == 0o600, file

    # A workspace made before is closed again by the next run.
    ws.path.chmod(0o755)
    ws.env_file.chmod(0o644)
    ws.db_path.chmod(0o644)
    _setup(tmp_path / "workspaces")
    assert (_mode(ws.path), _mode(ws.env_file), _mode(ws.db_path)) == (0o700, 0o600, 0o600)


def test_setup_closes_every_folder_and_file_it_makes(tmp_path, monkeypatch):
    """What the POSIX test above checks, seen from any platform: which paths setup closes."""
    from komptine import workspace as module

    closed: list[Path] = []
    real = module.make_private
    monkeypatch.setattr(module, "make_private", lambda path: closed.append(path) or real(path))
    ws = _setup(tmp_path / "workspaces").workspace
    expected = {
        tmp_path / "workspaces",
        ws.path,
        ws.files_dir,
        ws.log_file.parent,
        ws.backups_dir,
        ws.env_file,
        ws.users_file,
        ws.db_path,
        ws.decisions_file,
    }
    assert expected <= set(closed)


def test_a_backup_is_for_its_owner_only(workspace, owner_modes):
    from komptine.cli import main

    result = CliRunner().invoke(main, ["db", "backup"])
    assert result.exit_code == 0, result.output
    (backup,) = workspace.backups_dir.glob("komptine-*.db")
    assert (_mode(backup), _mode(workspace.backups_dir)) == (0o600, 0o700)

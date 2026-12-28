"""Company workspaces for local mode: one folder per company, outside the repository.

``komptine setup`` creates ``<root>/<slug>/`` — root ``KOMPTINE_WORKSPACES``, else
``~/komptine`` — holding the company's ``.env``, its SQLite database, its documents
folder, its users file and its logs, then bootstraps the database (schema,
migrations, own entity, VAT and enterprise numbers, legal form, chart of
accounts) and the first user.  ``compta <slug>`` loads that ``.env`` afterwards.

A live SQLite database must never sit in a folder a cloud service syncs (iCloud,
OneDrive, Dropbox, Google Drive, Box, Nextcloud, pCloud): syncing the open file can
corrupt it, so such a folder is refused, and so is a network share, where SQLite's
WAL cannot work. Nor may a workspace sit in a git checkout — komptine cloned into
``~/komptine`` would otherwise hold the companies' files in a code repository.

The workspace is its owner's alone: its folders are created 0700 and its files 0600
(POSIX permissions). On Windows a folder inherits the access list of the one above
it, and only the user folder (``%USERPROFILE%``) keeps the computer's other accounts
out, so setup refuses a workspace outside it.
"""

from __future__ import annotations

import os
import re
import secrets
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PureWindowsPath

from komptine.branding import display_name
from komptine.company import FRANCHISE_VAT_REMINDER, VAT_REGIMES, legal_form_setting
from komptine.db import shipped_path
from komptine.exceptions import ValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = shipped_path("migrations")
PCMN_CSV = shipped_path("data", "pcmn_accounts.csv")

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")


def workspaces_root() -> Path:
    """Where company workspaces live: ``KOMPTINE_WORKSPACES``, else ``~/komptine``."""
    raw = (os.environ.get("KOMPTINE_WORKSPACES") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / "komptine"


def repository_env(slug: str, repo_root: Path | None = None) -> Path:
    """The repository's ``<slug>.env`` (a Turso company), which ``compta <slug>`` also reads."""
    return (repo_root or REPO_ROOT) / f"{slug}.env"


#: The two roots Google Drive for desktop shows, in English, French, Dutch and German.
_GOOGLE_DRIVE_ROOTS = frozenset(
    {
        "my drive",
        "shared drives",
        "mon drive",
        "drive partagés",
        "drives partagés",
        "mijn drive",
        "gedeelde drives",
        "meine ablage",
        "geteilte ablagen",
    }
)


def _service_named(name: str) -> str | None:
    """The cloud-sync service whose folder, or drive, is called ``name``, if any."""
    name = unicodedata.normalize("NFC", name).strip().lower()  # macOS names are decomposed
    if name.startswith("onedrive"):
        return "OneDrive"
    if name.startswith("dropbox"):
        return "Dropbox"
    if name.startswith(("google drive", "googledrive")) or name in _GOOGLE_DRIVE_ROOTS:
        return "Google Drive"
    if name.startswith("icloud") or name in ("mobile documents", "com~apple~clouddocs"):
        return "iCloud"
    if name.startswith("pcloud"):
        return "pCloud"
    if name == "box" or name.startswith(("box sync", "box drive", "box-box")):
        return "Box"
    if name.startswith("nextcloud"):
        return "Nextcloud"
    if name.startswith("owncloud"):
        return "ownCloud"
    if name == "cloudstorage":  # macOS: every file-provider sync lives under it
        return "a cloud-sync service"
    return None


def _volume_label(drive: str) -> str:
    """The label of a Windows drive (``C:``): Google Drive and pCloud mount one of their own."""
    import ctypes

    label = ctypes.create_unicode_buffer(261)
    found = ctypes.windll.kernel32.GetVolumeInformationW(
        f"{drive}\\", label, len(label), None, None, None, None, 0
    )
    return label.value if found else ""


#: The variables OneDrive sets to its folders, which keep their value when a folder is
#: renamed or moved. A work account's folder is called « OneDrive - <Organisation> ».
_ONEDRIVE_VARIABLES = ("OneDrive", "OneDriveCommercial", "OneDriveConsumer")
_ONEDRIVE_WORK_PREFIX = "OneDrive - "


def _onedrive_folders(
    environ: Mapping[str, str], profile: PureWindowsPath
) -> list[PureWindowsPath]:
    """OneDrive's folders, and the one where it syncs the organisation's libraries.

    OneDrive syncs a SharePoint or Teams library to ``%USERPROFILE%\\<Organisation>\\
    <Site> - <Library>`` (``Alpha NV\\Comptabilite - Documents``): no folder of that path
    names OneDrive, but the organisation is the one the work folder « OneDrive -
    <Organisation> » names.
    """
    folders: list[PureWindowsPath] = []
    for key in _ONEDRIVE_VARIABLES:
        value = (environ.get(key) or "").strip()  # each one is set only when in use
        if not value:
            continue
        folder = PureWindowsPath(value)
        folders.append(folder)
        organisation = folder.name.removeprefix(_ONEDRIVE_WORK_PREFIX).strip()
        if folder.name.startswith(_ONEDRIVE_WORK_PREFIX) and organisation:
            folders.append(profile / organisation)
    return folders


#: Where Windows lists the folders cloud clients registered with its Cloud Files API
#: (OneDrive and the libraries it syncs, Dropbox, Box, iCloud, Proton Drive…): one key per
#: client and account, its ``UserSyncRoots`` values the folders, by user.
_SYNC_ROOT_MANAGER = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\SyncRootManager"


def _registered_sync_roots() -> list[tuple[str, PureWindowsPath]]:
    """The sync roots Windows knows, as (client, folder); none when the key cannot be read."""
    import winreg

    roots: list[tuple[str, PureWindowsPath]] = []
    try:
        manager = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _SYNC_ROOT_MANAGER)
    except OSError:  # an older Windows: no Cloud Files API, nothing registered
        return roots
    with manager:
        for index in range(winreg.QueryInfoKey(manager)[0]):
            client = winreg.EnumKey(manager, index)
            try:
                folders = winreg.OpenKey(manager, client + r"\UserSyncRoots")
            except OSError:
                continue
            with folders:
                for value in range(winreg.QueryInfoKey(folders)[1]):
                    _user, folder, _kind = winreg.EnumValue(folders, value)
                    if isinstance(folder, str) and folder.strip():
                        roots.append((client.split("!")[0], PureWindowsPath(folder.strip())))
    return roots


def _sync_root_holding(
    path: PureWindowsPath, roots: list[tuple[str, PureWindowsPath]]
) -> str | None:
    """The client of the sync root ``path`` lies in (names compared ignoring case), if any."""
    return next((client for client, root in roots if path.is_relative_to(root)), None)


def synced_service(path: Path) -> str | None:
    """The cloud-sync service whose folder holds ``path``, if any.

    Every folder of the path is read and, on Windows, the folders sync clients declare —
    OneDrive's (:func:`_onedrive_folders`: a SharePoint or Teams library has no telling
    name) and every sync root registered with Windows — and the label of its drive:
    Google Drive and pCloud mount a drive of their own (``G:\\Mon Drive``, ``P:\\``).
    Not seen: macOS iCloud « Desktop & Documents », which syncs ``~/Desktop`` and
    ``~/Documents`` under their usual names.
    """
    resolved = path.expanduser().resolve()
    for part in resolved.parts:
        service = _service_named(part)
        if service is not None:
            return service
    if os.name != "nt":
        return None
    roots = [
        ("OneDrive", folder)
        for folder in _onedrive_folders(os.environ, PureWindowsPath(Path.home()))
    ]
    service = _sync_root_holding(PureWindowsPath(resolved), roots + _registered_sync_roots())
    if service is not None:
        return service
    if re.fullmatch(r"[A-Za-z]:", resolved.drive):
        return _service_named(_volume_label(resolved.drive))
    return None


#: ``GetDriveTypeW`` of a mapped network drive.
_DRIVE_REMOTE = 4


def _drive_type(drive: str) -> int:
    import ctypes

    return ctypes.windll.kernel32.GetDriveTypeW(f"{drive}\\")


def _windows_share(path: PureWindowsPath) -> str | None:
    """The network share a Windows path is on: ``\\\\server\\share``, or a mapped drive."""
    drive = path.drive
    if drive.startswith(("\\\\?\\", "\\\\.\\")):  # a device path: \\?\C:\… or \\?\UNC\server\…
        drive = drive[4:]
        if drive[:4].upper() == "UNC\\":
            return "\\\\" + drive[4:]
    if drive.startswith("\\\\"):
        return drive
    if re.fullmatch(r"[A-Za-z]:", drive) and _drive_type(drive) == _DRIVE_REMOTE:
        return drive
    return None


def network_share(path: Path) -> str | None:
    """The network share that holds ``path`` — on Windows a UNC path or a mapped drive.

    SQLite's WAL keeps its index in memory shared by the processes of one computer,
    which a network file system does not provide: two computers could write the
    database at once and corrupt it. The path is read as written, never resolved:
    resolving a UNC path would contact its server.
    """
    if os.name != "nt":
        return None
    return _windows_share(PureWindowsPath(path.expanduser().absolute()))


#: Owner-only modes of the workspace's folders and files (POSIX; see the module docstring).
_PRIVATE_FOLDER = 0o700
_PRIVATE_FILE = 0o600


def make_private(path: Path) -> None:
    """Restrict ``path`` to its owner: 0700 for a folder, 0600 for a file (POSIX only).

    On Windows the workspace takes the access list of the user folder it must lie in
    (:func:`outside_user_folder`).
    """
    if os.name == "posix":
        path.chmod(_PRIVATE_FOLDER if path.is_dir() else _PRIVATE_FILE)


def outside_user_folder(path: Path) -> Path | None:
    """On Windows, the user folder that ``path`` lies outside of; None inside it, or elsewhere.

    A Windows folder inherits the access list of the folder above it. The user folder
    (``%USERPROFILE%``) admits its owner, the system and the administrators only; by
    default a drive's root (``C:\\``, a data drive) lets every account of the computer read
    the folders below it and change them. Setup sets no list of its own, so a workspace
    there could be read, and its users file changed, by any other account.
    """
    if os.name != "nt":
        return None
    folder = Path.home().resolve()
    return None if path.expanduser().resolve().is_relative_to(folder) else folder


def create_private_file(path: Path) -> None:
    """Create ``path`` empty and private, before anything is written to it; it must not exist."""
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _PRIVATE_FILE))
    make_private(path)  # the umask may have taken more than the group and others' bits


def _write_private(path: Path, text: str) -> None:
    create_private_file(path)
    path.write_text(text, encoding="utf-8")


def git_checkout(path: Path) -> Path | None:
    """The git working tree that holds ``path``, if any: its files could end up committed."""
    resolved = path.expanduser().resolve()
    for folder in (resolved, *resolved.parents):
        if (folder / ".git").exists():
            return folder
    return None


@dataclass(frozen=True)
class Workspace:
    """The folder of one company in local mode, and the files inside it."""

    slug: str
    path: Path

    @property
    def env_file(self) -> Path:
        return self.path / ".env"

    @property
    def db_path(self) -> Path:
        return self.path / "komptine.db"

    @property
    def files_dir(self) -> Path:
        return self.path / "files"

    @property
    def users_file(self) -> Path:
        return self.path / "users.json"

    @property
    def log_file(self) -> Path:
        return self.path / "logs" / "komptine.log"

    @property
    def backups_dir(self) -> Path:
        return self.path / "backups"

    @property
    def decisions_file(self) -> Path:
        return self.path / "decisions.md"

    def environment(self) -> dict[str, str]:
        """The variables ``compta <slug>`` sets for this company."""
        return {
            "KOMPTINE_DB_PATH": self.db_path.as_posix(),
            "KOMPTINE_FILES_DIR": self.files_dir.as_posix(),
            "KOMPTINE_USERS_FILE": self.users_file.as_posix(),
            "KOMPTINE_LOG_FILE": self.log_file.as_posix(),
            # Auth stays on if the users file goes missing: every request is refused.
            "KOMPTINE_AUTH": "1",
        }


def workspace(slug: str, root: Path | None = None) -> Workspace:
    """The workspace of ``slug`` under ``root`` (default :func:`workspaces_root`)."""
    if not SLUG_RE.fullmatch(slug):
        raise ValidationError(
            f"{slug!r}: a company slug is lowercase letters, digits, '-' and '_' (e.g. my-company)"
        )
    return Workspace(slug, (root or workspaces_root()) / slug)


def _env_text(ws: Workspace, company_name: str) -> str:
    def quoted(value: str) -> str:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    lines = [
        f"# {display_name()} — workspace of {company_name}, created by `komptine setup` on"
        f" {date.today()}.",
        f"# Run every command for this company as: compta {ws.slug} <komptine command>",
        f"# (with uv, from the {display_name()} checkout: uv run compta {ws.slug} <command>)",
        *(f"{key}={quoted(value)}" for key, value in ws.environment().items()),
        "# Only needed to read more than 500 documents (docs/playbook/04-documents.md):",
        "# ANTHROPIC_API_KEY=",
    ]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class SetupResult:
    """What :func:`create_workspace` found and did."""

    workspace: Workspace
    created: list[str]
    migrations: list[str]
    accounts_seeded: int
    username: str
    vat_number: str | None
    enterprise_number: str
    #: First quarter whose VAT return komptine prepares, read back from the database once
    #: the run is committed (None: komptine does not prepare them).
    vat_filing_start: str | None = None
    #: The VAT regime recorded (``company.VAT_REGIMES``), read back the same way.
    vat_regime: str | None = None
    #: What a re-run corrected: ``{setting: (recorded before, recorded now)}``.
    corrected: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)


#: How each VAT regime's returns stand when komptine does not prepare them; ``{name}`` is
#: the display name.
_REGIME_TEXT = {
    "quarterly": "quarterly VAT returns filed outside {name}: {name} only checks them",
    "monthly": "monthly VAT returns filed outside {name} ({name} prepares quarterly returns"
    " only): {name} only checks them",
    "mixed": "VAT returns with a pro-rata deduction, filed outside {name} ({name} does not"
    " prepare them): {name} only checks them",
    "franchise": "no periodic VAT return (franchise regime for small businesses)",
    "exempt": "no periodic VAT return (exempt)",
}


def vat_mode_text(result: SetupResult) -> str:
    """The VAT mode in effect after a ``komptine setup`` run, as the database says."""
    if result.vat_filing_start is not None:
        return (
            f"VAT returns prepared by {display_name()} from {result.vat_filing_start} (quarterly)"
        )
    if result.vat_number is None:
        if result.vat_regime == "franchise":
            return f"{_REGIME_TEXT['franchise']}. {FRANCHISE_VAT_REMINDER}"
        if result.vat_regime == "exempt":
            return _REGIME_TEXT["exempt"].format(name=display_name())
        return "no VAT number: no VAT return"
    if result.vat_regime is None:
        return f"VAT returns filed outside {display_name()}: {display_name()} only checks them"
    return _REGIME_TEXT[result.vat_regime].format(name=display_name())


def _refuse_unsafe_place(ws: Workspace, repo_root: Path | None) -> None:
    """Refuse a workspace that ``compta`` would not find, or that cannot keep its files safe."""
    repo_env = repository_env(ws.slug, repo_root)
    if repo_env.is_file():
        raise ValidationError(
            f"{repo_env} already names a company {ws.slug!r}: `compta {ws.slug}` would refuse to "
            "choose between it and this workspace. Choose another slug."
        )
    share = network_share(ws.path)
    if share is not None:
        raise ValidationError(
            f"{ws.path} is on the network share {share}: SQLite cannot keep a database there "
            "safely (two computers could write it at once). Choose a folder on this computer's "
            "own disk with --workspaces or KOMPTINE_WORKSPACES (the default is ~/komptine)."
        )
    # The folder above the workspace: the slug is the company's name, not a sync service's.
    service = synced_service(ws.path.expanduser().resolve().parent)
    if service is not None:
        raise ValidationError(
            f"{ws.path} is inside a folder {service} synchronises: a database synchronised while "
            "it is open can be corrupted. Choose another place with --workspaces or "
            "KOMPTINE_WORKSPACES (the default is ~/komptine)."
        )
    checkout = git_checkout(ws.path)
    if checkout is not None:
        raise ValidationError(
            f"{ws.path} is inside the git checkout {checkout}: a company's files never sit in a "
            "code repository. Choose another place with --workspaces or KOMPTINE_WORKSPACES, or "
            "clone komptine elsewhere than ~/komptine (the default workspace root)."
        )
    user_folder = outside_user_folder(ws.path)
    if user_folder is not None:
        raise ValidationError(
            f"{ws.path} is outside your user folder {user_folder}: on Windows a folder elsewhere "
            "takes the access list of its drive, which lets the computer's other accounts read "
            "the books and change the users file. Choose a folder under it with --workspaces or "
            "KOMPTINE_WORKSPACES (the default is ~/komptine)."
        )


def _record_identity(
    conn,
    *,
    name: str,
    legal_form: str,
    vat: str | None,
    regime: str | None,
    number: str,
    username: str,
) -> dict[str, tuple[str | None, str | None]]:
    """Record the company's name, numbers, legal form and VAT regime, through ``set_company``.

    A VAT number recorded earlier stays when it is the given company's, and goes when
    it names another one: a re-run that corrects the numbers leaves nothing that
    contradicts them (``set_company`` also takes it off the own entity, removes its VAT
    regime, and stops komptine's VAT returns, which a company without a VAT number does not
    file). A regime other than quarterly stops them too.
    """
    from komptine.company import load_company, set_company
    from komptine.entities import add_vat_number, ensure_own_entity, find_entity_by_vat

    changes: dict[str, str | None] = {
        "name": name,
        "enterprise_number": number,
        "legal_form": legal_form,
    }
    recorded = load_company(conn)["vat_number"]
    if vat is not None:
        changes["vat_number"] = vat
        changes["vat_regime"] = regime
    else:
        if recorded is not None and re.sub(r"\D", "", recorded).zfill(10) != number:
            changes["vat_number"] = None
        if regime is not None:
            changes["vat_regime"] = regime
    changed = set_company(conn, changes, username=username)
    if vat is not None:  # a run interrupted earlier may have recorded it without the entity
        own_id = ensure_own_entity(conn, name)
        holder = find_entity_by_vat(conn, vat)
        if holder is None:
            add_vat_number(conn, own_id, vat)
        elif holder.id != own_id:
            raise ValidationError(f"VAT number {vat} already belongs to another entity")
    return changed


def _current_quarter() -> str:
    today = date.today()
    return f"{today.year}-Q{(today.month - 1) // 3 + 1}"


def _apply_vat_mode(
    conn,
    *,
    vat: str | None,
    regime: str | None,
    vat_filing: bool,
    first_quarter: str | None,
    username: str,
) -> None:
    """Put komptine's VAT filing mode where this run asks, through the audited writers.

    A run that gives the VAT number says how the company files (``regime``) and whether
    komptine files (``vat_filing``): komptine prepares the returns of a quarterly filer unless
    an accountant keeps filing them — from ``first_quarter``, else from the start already
    recorded, else from the current quarter. A run without the VAT number changes the
    mode only when it says an accountant files. Each writer keeps its guards
    (``enable_vat_filing``: filed returns, closed years; ``disable_vat_filing``: refused
    once a return or a regularisation is recorded).
    """
    from komptine.vat_filing import (
        disable_vat_filing,
        enable_vat_filing,
        filing_mode,
        parse_quarter,
    )

    if vat is not None:
        wanted = regime == "quarterly" and vat_filing
    elif not vat_filing:
        wanted = False
    else:
        return  # this run says nothing about the VAT returns
    mode = filing_mode(conn)
    if wanted:
        asked = None if first_quarter is None else parse_quarter(first_quarter)
        if mode is None or (asked is not None and asked != mode.start):
            enable_vat_filing(
                conn,
                start=first_quarter or _current_quarter(),
                basis="komptine setup: the company's quarterly VAT returns are prepared from its"
                " books",
                username=username,
            )
    elif mode is not None and mode.end is None:
        why = "an accountant files them" if not vat_filing else f"the VAT regime is {regime}"
        disable_vat_filing(
            conn,
            basis=f"komptine setup: {display_name()} does not prepare the VAT returns ({why})",
            username=username,
        )


def create_workspace(
    slug: str,
    *,
    company_name: str,
    legal_form: str,
    vat_number: str | None,
    enterprise_number: str | None,
    username: str,
    root: Path | None = None,
    vat_regime: str | None = None,
    vat_start: str | None = None,
    vat_filing: bool = True,
    repo_root: Path | None = None,
) -> SetupResult:
    """Create (or complete) the workspace of one company and bootstrap its database.

    Every argument is checked before anything is created: a mistyped option leaves
    nothing behind. Idempotent: a second run creates only what is missing, applies
    pending migrations and seeds missing accounts; an existing ``.env`` (which may hold
    the human's API key) and existing users are left as they are. The company's name,
    numbers, legal form and VAT regime are recorded as given, audited: a VAT number
    recorded earlier for another company than the numbers given is removed.

    A VAT number needs its ``vat_regime`` (``company.VAT_REGIMES``). komptine prepares the
    quarterly returns of a quarterly filer (``komptine.vat_filing``) from ``vat_start``
    (``YYYY-Qn``, default: the start already recorded, else the current quarter), unless
    ``vat_filing`` is False: an accountant keeps filing them and komptine only checks. Every
    run applies the mode its VAT options ask for (:func:`_apply_vat_mode`); the result
    reports the mode the database holds afterwards.

    Refused: a slug whose ``<slug>.env`` the repository (``repo_root``, default this
    checkout) already holds, and a place on a network share, in a synchronised
    folder, in a git checkout or, on Windows, outside the user folder. The folders
    are made 0700 and the files 0600 (POSIX).
    """
    from komptine.accounts import seed_accounts
    from komptine.auth import hash_password, load_users, save_users
    from komptine.company import belgian_identity, load_company
    from komptine.db import connect_local, init_db, migrate
    from komptine.entities import ensure_own_entity
    from komptine.vat_filing import filing_mode, parse_quarter

    ws = workspace(slug, root)
    # One line, as set_company records it: the name also goes in a comment of the .env.
    name = " ".join(company_name.split())
    if not name:
        raise ValidationError("the company name is required (its exact registered name)")
    legal_form_setting(legal_form)  # 'kap', 'app' or a form's name: refused here if neither
    who = username.strip()
    if not who:
        raise ValidationError("a username is required for the first dashboard user")
    vat, number = belgian_identity(vat_number, enterprise_number)
    if vat_regime is not None and vat_regime not in VAT_REGIMES:
        raise ValidationError(f"VAT regime {vat_regime!r}: one of {', '.join(VAT_REGIMES)}")
    if vat is None and (vat_start is not None or vat_regime not in (None, "exempt", "franchise")):
        raise ValidationError(
            "Periodic VAT regimes and --vat-start go with the company's VAT number (--vat-number)"
        )
    if vat is not None and vat_regime is None:
        raise ValidationError(
            f"say how the company files its VAT today (--vat-regime: {', '.join(VAT_REGIMES)})"
        )
    if vat_start is not None:
        parse_quarter(vat_start)
        if not vat_filing or vat_regime != "quarterly":
            raise ValidationError(
                f"a first VAT quarter is for a company whose quarterly VAT returns {display_name()}"
                " prepares"
            )

    _refuse_unsafe_place(ws, repo_root)
    if not MIGRATIONS_DIR.is_dir() or not PCMN_CSV.is_file():
        raise ValidationError(
            f"{display_name()}'s migrations ({MIGRATIONS_DIR}) or chart of accounts ({PCMN_CSV})"
            f" are missing: install {display_name()} again from its repository"
        )

    created: list[str] = []
    if not ws.path.parent.exists():
        ws.path.parent.mkdir(parents=True)
        make_private(ws.path.parent)  # created here: the companies' names are no one else's
    ws.path.mkdir(exist_ok=True)
    make_private(ws.path)
    for folder in (ws.files_dir, ws.log_file.parent, ws.backups_dir):
        if not folder.is_dir():
            folder.mkdir()
            created.append(f"{folder.name}/")
        make_private(folder)
    if not ws.env_file.is_file():
        _write_private(ws.env_file, _env_text(ws, name))
        created.append(".env")
    if not ws.decisions_file.is_file():
        _write_private(
            ws.decisions_file,
            f"# Decisions — {name}\n\n"
            "The judgement calls taken while keeping the books, one entry each (format in "
            "docs/playbook/README.md).\n",
        )
        created.append("decisions.md")

    new_db = not ws.db_path.is_file()
    if new_db:
        create_private_file(ws.db_path)  # SQLite gives its -wal and -shm files the same mode
    conn = connect_local(ws.db_path)
    try:
        init_db(conn)
        migrations = migrate(conn, MIGRATIONS_DIR)
        ensure_own_entity(conn, name)
        changed = _record_identity(
            conn,
            name=name,
            legal_form=legal_form,
            vat=vat,
            regime=vat_regime,
            number=number,
            username=who,
        )
        accounts_seeded, _skipped = seed_accounts(conn, PCMN_CSV)
        _apply_vat_mode(
            conn,
            vat=vat,
            regime=vat_regime,
            vat_filing=vat_filing,
            first_quarter=vat_start,
            username=who,
        )
        conn.commit()
        recorded = load_company(conn)
        mode = filing_mode(conn)
    finally:
        conn.close()
    if new_db:
        created.append("komptine.db")

    users = load_users(ws.users_file)
    if who not in users:
        # A random password nobody knows: the human signs in with one-time login
        # links, or sets a password of their own with `komptine auth add-user`.
        users[who] = {"password": hash_password(secrets.token_urlsafe(24)), "role": "superuser"}
        if not ws.users_file.exists():
            create_private_file(ws.users_file)
        save_users(users, ws.users_file)
        created.append(f"users.json ({who})")
    for path in (ws.env_file, ws.decisions_file, ws.users_file, ws.db_path):
        make_private(path)
    for suffix in ("-wal", "-shm"):
        sidecar = ws.db_path.with_name(ws.db_path.name + suffix)
        if sidecar.exists():
            make_private(sidecar)

    return SetupResult(
        workspace=ws,
        created=created,
        migrations=migrations,
        accounts_seeded=accounts_seeded,
        username=who,
        vat_number=recorded["vat_number"],
        enterprise_number=number,
        vat_filing_start=None if mode is None else mode.start_label,
        vat_regime=recorded["vat_regime"],
        # A new database holds only what the schema seeds (the legal form « kap »):
        # nothing anyone recorded was corrected.
        corrected=(
            {}
            if new_db
            else {key: change for key, change in changed.items() if change[0] is not None}
        ),
    )

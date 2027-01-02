"""CLI entry point for komptine."""

from __future__ import annotations

import datetime
import getpass
import logging
import os
import re
import sqlite3
import traceback
from decimal import Decimal
from pathlib import Path

import click

from komptine.branding import display_name
from komptine.db import (
    apply_migration,
    get_connection,
    init_db,
    migrate,
    pending_migrations,
    shipped_path,
)
from komptine.exercise import closing_label, exercise_end
from komptine.utils import utf8_output


def _get_conn(ctx: click.Context):
    """Get a DB connection via Turso."""
    return get_connection()


def _corporate_conn(ctx: click.Context):
    """Open the company's books only for an applicable corporate command."""
    from komptine.company import require_corporate
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        require_corporate(conn)
    except Exception as exc:
        conn.close()
        if isinstance(exc, ValidationError):
            raise click.ClickException(str(exc)) from exc
        raise
    return conn


# SQLite's words for a column or table the database lacks.
_MISSING_SCHEMA_RE = re.compile(r"no such (?:column|table)|has no column named")


def _missing_schema_error(exc: BaseException) -> BaseException | None:
    """The SQLite error naming a missing column or table that *exc* is, or rose from."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, sqlite3.OperationalError) and _MISSING_SCHEMA_RE.search(
            str(current)
        ):
            return current
        current = current.__cause__ or current.__context__
    return None


def _stale_schema_message(exc: BaseException) -> str | None:
    """What to do when *exc* comes from a database behind the code, else None.

    Only `komptine db init`, `komptine serve` and `komptine setup` apply migrations: any other
    command run on a database that has not had them fails on what they add, in SQLite's own
    words (« no such column: … »). The migrations are read only then, so a current database
    costs nothing, and an error whose database is up to date stays the one shown. A migration
    that fails while it is being applied is its own error, never a database behind.
    """
    error = _missing_schema_error(exc)
    if error is None:
        return None
    applying = (apply_migration.__code__, migrate.__code__)
    if any(frame.f_code in applying for frame, _ in traceback.walk_tb(error.__traceback__)):
        return None
    try:
        conn = get_connection()
        try:
            pending = pending_migrations(conn, shipped_path("migrations"))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - the command's own error stays the one shown
        return None
    if not pending:
        return None
    if len(pending) == 1:
        lag = f"1 migration is not applied ({pending[0]}), and the command needs what it adds"
        apply = "Apply it"
    else:
        lag = (
            f"{len(pending)} migrations are not applied ({pending[0]} to {pending[-1]}), and the"
            " command needs what they add"
        )
        apply = "Apply them"
    return (
        f"The database is behind this version of {display_name()}: {lag} ({error}). {apply} "
        "with `komptine db init` (`komptine serve` applies migrations when it starts)."
    )


class _KomptineGroup(click.Group):
    """The ``komptine`` command: its output in UTF-8, and a database behind the code named."""

    def main(self, *args, **kwargs):
        utf8_output()
        return super().main(*args, **kwargs)

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except Exception as exc:
            message = _stale_schema_message(exc)
            if message is None:
                raise
            raise click.ClickException(message) from exc


@click.group(cls=_KomptineGroup)
@click.pass_context
def main(ctx: click.Context) -> None:
    """komptine — Belgian double-entry accounting system."""
    from komptine.branding import check_display_name

    try:
        check_display_name()
    except ValueError as exc:  # nothing runs
        raise click.ClickException(str(exc)) from None
    # A command prints its own summary: its log lines on the console are warnings and errors
    # unless KOMPTINE_LOG_LEVEL asks for more (INFO, DEBUG). `serve` sets its own levels.
    level_name = (os.environ.get("KOMPTINE_LOG_LEVEL") or "WARNING").strip().upper()
    level = logging.getLevelName(level_name)
    if not isinstance(level, int):
        raise click.ClickException(
            f"KOMPTINE_LOG_LEVEL={level_name!r}: DEBUG, INFO, WARNING or ERROR"
        )
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=level)
    ctx.ensure_object(dict)


# --- db commands ---


@main.group()
def db() -> None:
    """Database management commands."""


@db.command("init")
@click.option("--company", default=None, help="Company name (e.g. 'Exemple SRL').")
@click.option(
    "--entity-name",
    default=None,
    help="Legal entity name (e.g. 'Exemple SRL'). Prompted if omitted.",
)
@click.option(
    "--vat-number",
    default=None,
    help="Company VAT number (e.g. 'BE0123456789').",
)
@click.pass_context
def db_init(
    ctx: click.Context,
    company: str | None,
    entity_name: str | None,
    vat_number: str | None,
) -> None:
    """Initialize the database schema and apply pending migrations."""
    conn = _get_conn(ctx)
    try:
        init_db(conn)
        applied = migrate(conn, shipped_path("migrations"))

        # Bootstrap own entity unless it already exists. Gate on the entity
        # actually existing, not merely on the ``own_entity_id`` pointer being
        # present: a stale pointer to a missing entity (e.g. seeded by an older
        # data migration on a fresh database) must not suppress creation.
        # ``ensure_own_entity`` rewrites such a dangling pointer.
        from komptine.entities import get_entity

        own_row = conn.execute(
            "SELECT value FROM company_info WHERE key = 'own_entity_id'"
        ).fetchone()
        own_entity = get_entity(conn, int(own_row["value"])) if own_row else None
        if own_entity is None:
            if not entity_name:
                entity_name = click.prompt("Entity name (exact legal name, e.g. 'Exemple SRL')")
            if not company:
                company = entity_name
            from komptine.entities import ensure_own_entity

            own_id = ensure_own_entity(conn, entity_name)
            click.echo(f"Own entity: {entity_name} (id={own_id})")

            # Seed VAT number for own entity
            if not vat_number:
                vat_number = click.prompt(
                    "Company VAT number (e.g. 'BE0123456789')",
                    default="",
                    show_default=False,
                )
            if vat_number:
                from komptine.entities import add_vat_number

                add_vat_number(conn, own_id, vat_number)
                conn.execute(
                    "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_number', ?)",
                    (vat_number,),
                )
                conn.commit()
                click.echo(f"VAT number: {vat_number}")

        if company:
            conn.execute(
                "INSERT OR REPLACE INTO company_info (key, value) VALUES ('name', ?)",
                (company,),
            )
            conn.commit()
            click.echo(f"Company: {company}")
        click.echo("Database initialized.")
        if applied:
            for name in applied:
                click.echo(f"  Applied migration: {name}")
        else:
            click.echo("  No pending migrations.")
    finally:
        conn.close()


@db.command("backup")
@click.option(
    "--output",
    default=None,
    type=click.Path(dir_okay=False),
    help="Backup file (default: backups/komptine-<timestamp>.db next to the database).",
)
def db_backup(output: str | None) -> None:
    """Copy the local database to a backup file, safely, even while it is in use."""
    import sqlite3
    from datetime import datetime

    from komptine.db import connect_local, local_db_path
    from komptine.workspace import create_private_file, make_private

    source_path = local_db_path()
    if source_path is None:
        raise click.ClickException(
            "db backup copies a local database (KOMPTINE_DB_PATH); a Turso database is "
            "backed up by Turso itself."
        )
    if not source_path.is_file():
        raise click.ClickException(f"No database at {source_path}")
    if output is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = source_path.parent / "backups" / f"komptine-{stamp}.db"
        target.parent.mkdir(exist_ok=True)
        make_private(target.parent)
    else:
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise click.ClickException(f"{target} already exists")
    create_private_file(target)  # a copy of the books: its owner's alone, like the database
    source = connect_local(source_path)
    copy = sqlite3.connect(str(target))
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    click.echo(f"Backup written: {target.as_posix()}")


@db.command("set-company")
@click.argument("name")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def db_set_company(ctx: click.Context, name: str, username: str) -> None:
    """Set or update the company name for this database (validated and audited).

    The same writer as ``komptine company set --name``.
    """
    from komptine.company import set_company
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        try:
            set_company(conn, {"name": name}, username=username)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        from komptine.entities import ensure_own_entity

        own_id = ensure_own_entity(conn, name)
        click.echo(f"Company name set to: {name} (own entity id={own_id})")
    finally:
        conn.close()


# --- accounts commands ---


@main.group()
def accounts() -> None:
    """Chart of accounts management."""


@accounts.command("seed")
@click.option(
    "--file",
    "csv_file",
    default=None,
    type=click.Path(exists=True),
    help="Path to PCMN CSV file. Defaults to bundled data/pcmn_accounts.csv.",
)
@click.pass_context
def accounts_seed(ctx: click.Context, csv_file: str | None) -> None:
    """Seed the chart of accounts from a PCMN CSV file.

    Inserts the missing codes, each with its default doc_required, and never
    changes an existing account: its label and its doc_required stay as they
    are (`komptine accounts set-doc-required` changes the flag). Lists the
    accounts that keep a label an earlier bundled chart gave a code whose
    meaning differs, so they can be relabelled (and their postings checked).
    """
    from komptine.accounts import (
        BUNDLED_PCMN_CSV,
        describe_stale_seed_label,
        seed_accounts,
        superseded_seed_labels,
    )

    csv_path = BUNDLED_PCMN_CSV if csv_file is None else Path(csv_file)

    conn = _get_conn(ctx)
    try:
        inserted, skipped = seed_accounts(conn, csv_path)
        click.echo(f"Seeded accounts: {inserted} inserted, {skipped} skipped (already exist)")
        stale = superseded_seed_labels(conn)
        if stale:
            click.echo(
                f"{len(stale)} account(s) keep a label the chart gave their code before it "
                "changed meaning — relabel them and check their postings:"
            )
            for s in stale:
                click.echo(f"  {describe_stale_seed_label(s)}")
    finally:
        conn.close()


@accounts.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include inactive accounts.")
@click.pass_context
def accounts_list(ctx: click.Context, show_all: bool) -> None:
    """List the chart of accounts."""
    from komptine.accounts import list_accounts as _list_accounts

    conn = _get_conn(ctx)
    try:
        accts = _list_accounts(conn, active_only=not show_all)
        if not accts:
            click.echo("No accounts found. Run 'komptine accounts seed' first.")
            return
        for a in accts:
            status = "" if a.is_active else " [INACTIVE]"
            indent = "  " * (len(a.code) - 1) if len(a.code) > 1 else ""
            click.echo(f"{indent}{a.code}  {a.label} ({a.account_type}){status}")
    finally:
        conn.close()


@accounts.command("add")
@click.argument("code")
@click.argument("label")
@click.argument("account_type")
@click.option("--parent", default=None, help="Parent account code.")
@click.pass_context
def accounts_add(
    ctx: click.Context, code: str, label: str, account_type: str, parent: str | None
) -> None:
    """Add a custom account to the chart of accounts."""
    from komptine.accounts import add_account as _add_account

    conn = _get_conn(ctx)
    try:
        account = _add_account(conn, code, label, account_type, parent)
        click.echo(f"Added account: {account.code} — {account.label} ({account.account_type})")
    finally:
        conn.close()


@accounts.command("set-vat-deductibility")
@click.argument("code")
@click.argument("rate")
@click.option("--effective-from", required=True, metavar="YYYY-MM-DD", help="First day covered.")
@click.option("--username", required=True, help="Who decided (audited).")
@click.option(
    "--basis", "--note", "--reason", required=True, help="Why this rate applies (audited)."
)
@click.pass_context
def accounts_set_vat_deductibility(
    ctx: click.Context, code: str, rate: str, effective_from: str, username: str, basis: str
) -> None:
    """Set the deductible share of input VAT for a purchase account.

    RATE runs from 0 to 1. For example, 0.50 records half business use.
    The decision applies to the full account code until the next decision.
    """
    from decimal import InvalidOperation

    from komptine.accounts import set_vat_deductibility
    from komptine.exceptions import ValidationError

    try:
        fraction = Decimal(rate)
    except InvalidOperation as exc:
        raise click.BadParameter("expected a number between 0 and 1", param_hint="RATE") from exc

    conn = _get_conn(ctx)
    try:
        changed = set_vat_deductibility(
            conn, code, fraction, effective_from=effective_from, username=username, basis=basis
        )
        if changed:
            click.echo(f"Set VAT deductibility for {code} to {fraction} from {effective_from}")
        else:
            click.echo(f"VAT deductibility for {code} unchanged from {effective_from}")
    except ValidationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@accounts.command("set-doc-required")
@click.argument("code")
@click.option(
    "--required/--not-required",
    "required",
    required=True,
    help="Whether bank transactions on this account need a supporting document.",
)
@click.option("--username", required=True, help="Who decides (audited).")
@click.option(
    "--reason",
    required=True,
    help="Why payments on this account do or do not need a document (audited).",
)
@click.pass_context
def accounts_set_doc_required(
    ctx: click.Context, code: str, required: bool, username: str, reason: str
) -> None:
    """Set whether payments booked to CODE need a supporting document.

    Read-time documentation policy only — no ledger, VAT or annual-accounts
    figure depends on it. Exempting an account that does receive per-payment
    invoices hides documented payments behind the coverage page's "N/A", so the
    change is audited with --username and --reason.
    """
    from komptine import accounts as accounts_mod
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        try:
            changed = accounts_mod.set_doc_required(
                conn, code, value=required, username=username, reason=reason
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        state = "required" if required else "not required"
        if changed:
            click.echo(f"Account {code}: document {state}")
        else:
            click.echo(f"Account {code}: document already {state} (no change)")
    finally:
        conn.close()


@accounts.command("list-vat-deductibility")
@click.pass_context
def accounts_list_vat_deductibility(ctx: click.Context) -> None:
    """List dated input VAT decisions and any earlier undated overrides."""
    conn = _get_conn(ctx)
    try:
        rows = conn.execute(
            "SELECT account_code, effective_from, rate, basis, username, updated_at "
            "FROM account_vat_deductibility_periods "
            "UNION ALL SELECT account_code, NULL, rate, note, NULL, updated_at "
            "FROM account_vat_deductibility ORDER BY account_code, effective_from"
        ).fetchall()
        if not rows:
            click.echo("No VAT-deductibility overrides configured.")
            return
        for r in rows:
            since = f"from {r['effective_from']}" if r["effective_from"] else "legacy baseline"
            who = f"  by {r['username']}" if r["username"] else ""
            basis = f"  — {r['basis']}" if r["basis"] else ""
            click.echo(
                f"{r['account_code']}  {r['rate']}  {since}{who}{basis}"
                f"  (updated {r['updated_at']})"
            )
    finally:
        conn.close()


@accounts.command("set-income-deductibility")
@click.argument("code")
@click.argument("rate", type=Decimal)
@click.option("--note", default=None, help="Optional reason for the override.")
@click.pass_context
def accounts_set_income_deductibility(
    ctx: click.Context, code: str, rate: Decimal, note: str | None
) -> None:
    """Set a per-account INCOME-deductibility override (wins over the prefix cap).

    Only meaningful on an account capped by a DNA_INCOME_DEDUCTIBILITY prefix —
    an override just adjusts that cap (a chart may hang honoraires under the
    "6131" réception prefix, or bank charges under the "658" fines prefix).
    RATE is 0..1. The per-vehicle CO2 mapping stays more specific and wins.
    """
    from komptine.vat import is_income_capped, load_income_deductibility_overrides

    if not (Decimal("0") <= rate <= Decimal("1")):
        raise click.ClickException(f"rate must be between 0 and 1, got {rate}")

    conn = _get_conn(ctx)
    try:
        # An override adjusts a prefix cap; one that already exists outside the prefixes
        # (migration 501 keeps the fines of the earlier 663 that way) can be changed too.
        if not is_income_capped(code) and code not in load_income_deductibility_overrides(conn):
            raise click.ClickException(
                f"account {code} is not capped by any DNA prefix; overrides only adjust "
                "the prefix cap"
            )
        from komptine.accounts import set_income_deductibility

        set_income_deductibility(conn, code, rate, note)
        conn.commit()
        click.echo(f"Set income deductibility for {code} = {rate}")
    finally:
        conn.close()


@accounts.command("list-income-deductibility")
@click.pass_context
def accounts_list_income_deductibility(ctx: click.Context) -> None:
    """List per-account income-deductibility overrides."""
    conn = _get_conn(ctx)
    try:
        rows = conn.execute(
            "SELECT account_code, rate, note, updated_at "
            "FROM account_income_deductibility ORDER BY account_code"
        ).fetchall()
        if not rows:
            click.echo("No income-deductibility overrides configured.")
            return
        for r in rows:
            note = f"  — {r['note']}" if r["note"] else ""
            click.echo(f"{r['account_code']}  {r['rate']}{note}  (updated {r['updated_at']})")
    finally:
        conn.close()


# --- Stub groups for future commands ---


@main.group("import")
def import_() -> None:
    """Data import commands."""


@import_.command("bank")
@click.argument("csv_file", type=click.Path(exists=True))
@click.option("--bank-account", required=True, help="IBAN of the bank account.")
@click.option(
    "--format",
    "fmt",
    required=True,
    type=click.Choice(["aion", "bnp", "kbc", "pleo", "ibanfirst", "belfius", "coda", "statement"]),
    help="Statement format (aion, bnp, kbc, pleo, ibanfirst, belfius [PDF], coda [CODA, "
    "every Belgian bank] or statement [komptine's statement file, for any bank's PDF "
    "statements]; pleo and ibanfirst also accept .xlsx exports).",
)
@click.option("--currency", default="EUR", help="Account currency (default: EUR).")
@click.option(
    "--allow-lookalikes",
    is_flag=True,
    help="Import although the account holds movements of the same day and amount from "
    "another export — only once you have checked they are different movements.",
)
@click.option(
    "--allow-gap",
    is_flag=True,
    help="coda/statement: accept a missing statement that cannot be had (its movements "
    "must then come from another export).",
)
@click.option(
    "--replace",
    is_flag=True,
    help="coda/statement: replace the held reading of a statement by this file's, when "
    "none of its movements is in use yet (audited; needs --reason).",
)
@click.option(
    "--allow-before-opening",
    is_flag=True,
    help="Import although every movement of the file is dated before the opening of the "
    "books (the OUV entry) — only once you have checked they belong in the books.",
)
@click.option("--reason", default=None, help="Why the held reading is replaced (with --replace).")
@click.option("--by", "username", default=None, help="Who replaces it (defaults to the OS user).")
@click.pass_context
def import_bank(
    ctx: click.Context,
    csv_file: str,
    bank_account: str,
    fmt: str,
    currency: str,
    allow_lookalikes: bool,
    allow_gap: bool,
    replace: bool,
    allow_before_opening: bool,
    reason: str | None,
    username: str | None,
) -> None:
    """Import bank transactions from a statement file (CSV/XLSX/PDF/CODA/JSON)."""
    from komptine.bank import import_bank_csv
    from komptine.exceptions import KomptineError

    conn = _get_conn(ctx)
    try:
        result = import_bank_csv(
            conn,
            Path(csv_file),
            bank_account,
            fmt,
            currency=currency,
            allow_lookalikes=allow_lookalikes,
            allow_gap=allow_gap,
            replace=replace,
            allow_before_opening=allow_before_opening,
            username=(username or getpass.getuser()) if replace else None,
            reason=reason,
        )
        click.echo(f"Bank import: {result.inserted} inserted, {result.skipped} duplicates skipped")
        if result.replaced:
            click.echo(f"Replaced reading: {result.replaced} held movement(s) removed")
        for line in result.statements:
            click.echo(f"  checked {line}")
        if result.entities_linked:
            click.echo(f"Entity backfill: linked {result.entities_linked} records.")
    except KomptineError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@import_.command("pleo-pack")
@click.option(
    "--dir",
    "directory",
    required=True,
    type=click.Path(exists=True, file_okay=False),
    help="Pack folder: Pleo export files (.xlsx/.csv) + receipt files, searched recursively.",
)
@click.option("--bank-account", required=True, help="IBAN of the Pleo bank account.")
@click.option("--currency", default="EUR", help="Account currency (default: EUR).")
@click.option(
    "--attach-receipts",
    is_flag=True,
    help="Pair each transaction's Receipt number with its receipt file, "
    "upload + LLM-parse it into a document and allocate it to the transaction.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the full plan (files, transactions, receipt pairings) "
    "with zero writes and zero LLM calls.",
)
@click.pass_context
def import_pleo_pack(
    ctx: click.Context,
    directory: str,
    bank_account: str,
    currency: str,
    attach_receipts: bool,
    dry_run: bool,
) -> None:
    """Import a folder of Pleo exports and (optionally) attach receipts.

    Export files are found recursively by header detection (both the GENERIC
    accounting export and the expenses export, .xlsx or .csv); each file is
    imported atomically with duplicates skipped. With --attach-receipts,
    receipt files named after the export's Receipt-number column are uploaded
    to R2, parsed via the LLM into documents and allocated to their
    transactions. Ambiguous cases are skipped and reported, never guessed.
    """
    from komptine.pleo_pack import run_pleo_pack

    result = run_pleo_pack(
        lambda: _get_conn(ctx),
        Path(directory),
        bank_account,
        currency=currency,
        attach_receipts=attach_receipts,
        dry_run=dry_run,
    )

    mode = "DRY-RUN — no writes, no LLM calls" if dry_run else "import"
    click.echo(f"Pleo pack {mode}: {result.directory}")
    click.echo(
        f"Found {len(result.exports)} export file(s), {result.receipt_files_found} receipt file(s)."
    )

    for report in result.exports:
        if report.error:
            click.echo(f"  [ERROR ] {report.path} — {report.error}")
        elif dry_run:
            click.echo(
                f"  [IMPORT] {report.path} — {report.rows} row(s), "
                f"{report.already_in_db} already in DB"
            )
        else:
            click.echo(
                f"  [OK    ] {report.path} — {report.inserted} inserted, "
                f"{report.dup_skipped} duplicates skipped"
            )

    if attach_receipts:
        click.echo("Receipts:")
        attached = 0
        skipped = 0
        for r in result.receipts:
            tx_info = f"tx {r.tx_id}" if r.tx_id is not None else "tx (new)"
            detail = f"{r.tx_date} {r.tx_amount} {r.merchant or ''}".strip()
            if r.action == "attached":
                attached += 1
                click.echo(
                    f"  [ATTACHED] {r.receipt_number} -> {r.receipt_file} — "
                    f"{tx_info} ({detail}) doc {r.document_id} allocated {r.allocated}"
                )
            elif r.action == "attach":
                attached += 1
                click.echo(
                    f"  [ATTACH  ] {r.receipt_number} -> {r.receipt_file} — {tx_info} ({detail})"
                )
            else:
                skipped += 1
                click.echo(f"  [SKIP    ] {r.receipt_number} — {r.reason}")
        verb = "to attach" if dry_run else "attached"
        click.echo(f"Receipts summary: {attached} {verb}, {skipped} skipped.")


@import_.command("stripe-payouts")
@click.option(
    "--reconciliation",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Stripe 'Itemized payout reconciliation' CSV export.",
)
@click.option(
    "--fees",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Stripe 'All fees itemized' CSV — splits the processor fee from the "
    "platform's application fee (different suppliers, different grids).",
)
@click.option(
    "--orders-dir",
    default=None,
    type=click.Path(exists=True, file_okay=False),
    help="A folder of the platform's order notifications, one .txt file each, read for the "
    "per-item VAT nature only: from the words of each item's label, komptine's for the legal "
    "categories and the company's own (komptine company set --ticket-item-natures). Buyer "
    "names are never recorded.",
)
@click.option(
    "--orders-csv",
    "orders_csv",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Ticketing-platform order export(s) — maps each charge to its order id, "
    "which is appended to the document number so the order is findable by an "
    "exact-match search. Repeatable.",
)
@click.option(
    "--income-account",
    required=True,
    help="The income account (70x) the ticket sales go to: the chart's 700 or the company's own.",
)
@click.option("--by", "username", required=True, help="Who is booking this (for the audit trail).")
@click.option(
    "--dry-run/--apply",
    default=True,
    help="Dry-run (default): reconcile and report with zero writes.",
)
@click.pass_context
def import_stripe_payouts(
    ctx: click.Context,
    reconciliation: str,
    fees: str | None,
    orders_dir: str | None,
    orders_csv: tuple[str, ...],
    income_account: str,
    username: str,
    dry_run: bool,
) -> None:
    """Book Stripe payouts as gross sales, refunds and fees via a clearing account.

    A payout arrives net, so the bank line alone records neither the turnover nor
    the fees and carries no pièce. This reconciles Stripe's own reports against
    the booked bank credits — refusing to proceed if any payout does not close to
    the cent — and books the settlement, the sales, the refunds and the fees
    separately, with a document per charge.

    The documents name the company's ticketing platform, and their numbers start
    with its prefix (komptine company set --ticketing-platform,
    --ticket-document-prefix): without either the import refuses. A payout already
    imported is refused, whatever the prefix its documents carry. An item's VAT
    nature comes from the words of its label: komptine's, and the company's own
    (komptine company set --ticket-item-natures).
    """
    from komptine import stripe_payouts as sp
    from komptine.exceptions import KomptineError

    items = sp.parse_reconciliation_csv(reconciliation)
    fee_items = sp.parse_fees_csv(fees) if fees else None
    texts = [
        path.read_text(encoding="utf-8")
        for path in (sorted(Path(orders_dir).glob("*.txt")) if orders_dir else ())
    ]

    conn = _get_conn(ctx)
    try:
        try:
            orders = sp.load_orders(texts, sp.item_natures(conn))
            for path in orders_csv:
                orders = sp.merge_order_ids(orders, sp.load_order_ids_csv(path))
            plans = sp.build_payout_plan(conn, items, fee_items)
            click.echo(sp.plan_summary(plans))
            click.echo("")
            result = sp.import_payouts(
                conn,
                plans,
                orders,
                income_account=income_account,
                username=username,
                dry_run=dry_run,
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(("[DRY RUN] would book: " if dry_run else "Booked: ") + result.summary())
        for w in result.warnings:
            click.echo(f"  warning: {w}")
    finally:
        conn.close()


@import_.command("ubl-batch")
@click.option(
    "--dry-run/--apply",
    default=True,
    help="Dry-run (default): print the full plan with zero writes and zero LLM "
    "calls. --apply creates the documents.",
)
@click.option("--limit", type=int, default=None, help="Process at most N files (for testing).")
@click.option(
    "--grid",
    "grid",
    default=None,
    help="Default purchase VAT grid for the base (81 goods / 82 services / "
    "83 capital). Defaults to 82; every doc is flagged.",
)
@click.option(
    "--show",
    type=click.Choice(["review", "created", "duplicate", "error", "flagged", "all"]),
    default="review",
    help="Which per-file lines to print (default: the review list).",
)
@click.option(
    "--entity-llm/--no-entity-llm",
    default=False,
    help="On --apply, fuzzy-match variant-named suppliers to EXISTING entities "
    "instead of creating new ones, with the model KOMPTINE_ENTITY_LLM names "
    "(anthropic, billed); refused while it is off, the default. Ignored in "
    "--dry-run.",
)
@click.pass_context
def import_ubl_batch(
    ctx: click.Context,
    dry_run: bool,
    limit: int | None,
    grid: str | None,
    show: str,
    entity_llm: bool,
) -> None:
    """Deterministically ingest UBL XML e-invoices (Peppol, or an accountant's export).

    Enumerates the current company's unparsed XML files (application/xml or
    text/xml, or named .xml; no documents row, skip_parse=0), parses each UBL
    invoice or credit note with the stdlib XML parser (**no LLM, zero Anthropic
    cost**), composite-pre-dedups against existing documents, and — unless
    --dry-run — creates the komptine document: a supplier's invoice or credit
    note as a purchase (a line under the reverse charge within Belgium on grid
    87), an e-invoice the company issued itself (its number or name as the
    seller) as a sale, each line on the sales grid its tax category names (01,
    02, 03 by rate, 00, 45 for a Belgian customer, 47 for an export). Stubs,
    structurally unusable pièces and documents with a line whose grid the file
    does not say (a sale's, a reverse-charged purchase's from abroad) route to
    a review list; nothing is silently discarded, and no grid is guessed.
    Entity resolution is exact VAT/alias by default; --entity-llm adds a
    fuzzy match to existing entities, with the model KOMPTINE_ENTITY_LLM
    names.
    """
    from komptine.entities import _resolve_entity_llm_backend
    from komptine.ubl import DEFAULT_PURCHASE_GRID
    from komptine.ubl import import_ubl_batch as _run

    if entity_llm and not dry_run and _resolve_entity_llm_backend(None) is None:
        raise click.ClickException(
            "--entity-llm needs a model: set KOMPTINE_ENTITY_LLM to anthropic (billed, "
            "with ANTHROPIC_API_KEY)"
        )

    from komptine.exceptions import ValidationError

    try:
        result = _run(
            lambda: _get_conn(ctx),
            dry_run=dry_run,
            limit=limit,
            default_purchase_grid=grid or DEFAULT_PURCHASE_GRID,
            use_llm_entity_match=entity_llm,
        )
    except ValidationError as exc:  # the company not recorded: a message, not a traceback
        raise click.ClickException(str(exc)) from exc

    mode = "DRY-RUN — no writes, no LLM calls" if dry_run else "APPLY"
    verb = "would create" if dry_run else "created"
    click.echo(f"UBL batch {mode}: {result.total} unparsed XML file(s)")
    click.echo(
        f"  {verb:14} {result.created} ({result.to_company} addressed to the company, "
        f"{result.created - result.to_company} left for their addressee)\n"
        f"  {'of which':14} {result.sales} sale(s), {result.credit_notes} credit note(s)\n"
        f"  duplicate      {result.duplicates}\n"
        f"  review-list    {result.review}\n"
        f"  error          {result.errors}"
    )

    def _match(o) -> bool:
        if show == "all":
            return True
        if show == "flagged":
            return bool(o.flags)
        if show == "created":
            return o.status in ("created", "planned")
        return o.status == show

    kinds = {
        "sale_invoice": " (sale)",
        "credit_note_purchase_reversal": " (credit note)",
        "credit_note_sale_reversal": " (sales credit note)",
    }
    printed = [o for o in result.outcomes if _match(o)]
    if printed:
        click.echo(f"\n--- {show} ({len(printed)}) ---")
    for o in printed:
        head = (
            f"  [{o.status:9}] {o.document_date or '????-??-??'} "
            f"{o.currency} {o.amount or '?':>10} {(o.supplier or '?')[:34]:34}"
            f"{kinds.get(o.document_type, '')}"
        )
        if o.status in ("created", "planned"):
            ent = o.entity_name or "?"
            newent = " NEW" if o.entity_created else ""
            head += f" -> {ent[:24]}{newent}"
        click.echo(head)
        for r in o.review_reasons:
            click.echo(f"             · {r}")
        if o.error:
            click.echo(f"             ! {o.error}")
        if show in ("all", "flagged"):
            for fl in o.flags:
                click.echo(f"             ~ {fl}")


# --- bank commands ---


@main.group("bank")
def bank() -> None:
    """Bank transaction commands."""


@bank.command("add-account")
@click.argument("iban")
@click.argument("account_code")
@click.option("--label", default=None, help="Human-readable label for this bank account.")
@click.option("--currency", default="EUR", help="Account currency (default: EUR).")
@click.pass_context
def bank_add_account(
    ctx: click.Context,
    iban: str,
    account_code: str,
    label: str | None,
    currency: str,
) -> None:
    """Register a bank account (IBAN + currency → PCMN account code)."""
    conn = _get_conn(ctx)
    try:
        acct = conn.execute("SELECT code FROM accounts WHERE code = ?", (account_code,)).fetchone()
        if acct is None:
            raise click.ClickException(f"Account {account_code} does not exist.")
        conn.execute(
            "INSERT INTO bank_accounts (iban, currency, account_code, label) VALUES (?, ?, ?, ?)",
            (iban, currency, account_code, label),
        )
        conn.commit()
        suffix = f" ({label})" if label else ""
        click.echo(f"Registered {iban} ({currency}) → {account_code}{suffix}")
    finally:
        conn.close()


@bank.command("list-accounts")
@click.pass_context
def bank_list_accounts(ctx: click.Context) -> None:
    """List registered bank accounts."""
    conn = _get_conn(ctx)
    try:
        rows = conn.execute(
            "SELECT iban, currency, account_code, label FROM bank_accounts ORDER BY account_code"
        ).fetchall()
        if not rows:
            click.echo("No bank accounts registered.")
            return
        for r in rows:
            lbl = f"  ({r['label']})" if r["label"] else ""
            click.echo(f"{r['iban']} {r['currency']}  → {r['account_code']}{lbl}")
    finally:
        conn.close()


@bank.command("offset")
@click.argument("tx_id", type=int)
@click.argument("offset_tx_id", type=int)
@click.option("--note", default=None, help="Reason for the offset.")
@click.pass_context
def bank_offset(ctx: click.Context, tx_id: int, offset_tx_id: int, note: str | None) -> None:
    """Link two bank transactions as an offset (deposit/refund netting)."""
    from decimal import Decimal

    from komptine.matching import create_offset

    conn = _get_conn(ctx)
    try:
        tx1 = conn.execute(
            "SELECT id, tx_date, amount, counterparty_name, entity_id "
            "FROM bank_transactions WHERE id = ?",
            (tx_id,),
        ).fetchone()
        tx2 = conn.execute(
            "SELECT id, tx_date, amount, counterparty_name, entity_id "
            "FROM bank_transactions WHERE id = ?",
            (offset_tx_id,),
        ).fetchone()
        if tx1 is None:
            raise click.ClickException(f"TX {tx_id} not found")
        if tx2 is None:
            raise click.ClickException(f"TX {offset_tx_id} not found")

        amt1 = Decimal(tx1["amount"])
        amt2 = Decimal(tx2["amount"])
        e1 = tx1["entity_id"]
        e2 = tx2["entity_id"]

        # Pre-validate before prompting
        if e1 is None or e2 is None:
            raise click.ClickException("Both transactions must have an entity assigned")
        if e1 != e2:
            raise click.ClickException(f"Transactions belong to different entities ({e1} vs {e2})")
        if (amt1 > 0) == (amt2 > 0):
            raise click.ClickException(f"Transactions must have opposite signs ({amt1} and {amt2})")

        click.echo(
            f"TX {tx_id}: {tx1['tx_date']}  {amt1:>10} EUR  {tx1['counterparty_name'] or ''}"
        )
        click.echo(
            f"TX {offset_tx_id}: {tx2['tx_date']}  {amt2:>10} EUR  {tx2['counterparty_name'] or ''}"
        )

        net = amt1 + amt2
        offset_amt = min(abs(amt1), abs(amt2))
        click.echo(f"Offset amount: {offset_amt} EUR  (net: {net} EUR)")
        if note:
            click.echo(f"Note: {note}")

        if not click.confirm("Create this offset?"):
            click.echo("Aborted.")
            return

        result = create_offset(conn, tx_id, offset_tx_id, note=note, username=getpass.getuser())
        conn.commit()
        click.echo(f"Offset created: {result['amount']} EUR")
    except Exception as e:
        raise click.ClickException(str(e)) from e
    finally:
        conn.close()


@bank.command("backfill-accounts")
@click.pass_context
def bank_backfill_accounts(ctx: click.Context) -> None:
    """Set account_code on existing bank transactions from the bank_accounts table."""
    conn = _get_conn(ctx)
    try:
        result = conn.execute(
            "UPDATE bank_transactions SET account_code = ("
            "  SELECT ba.account_code FROM bank_accounts ba "
            "  WHERE ba.iban = bank_transactions.bank_account"
            "  AND ba.currency = bank_transactions.currency"
            ") WHERE account_code IS NULL"
        )
        conn.commit()
        click.echo(f"Updated {result.rowcount} transactions.")
        missing = conn.execute(
            "SELECT DISTINCT bank_account FROM bank_transactions WHERE account_code IS NULL"
        ).fetchall()
        if missing:
            click.echo("Warning: no bank account registered for:")
            for r in missing:
                click.echo(f"  {r['bank_account']}")
    finally:
        conn.close()


@bank.command("list")
@click.option("--from", "from_date", default=None, help="Start date (YYYY-MM-DD).")
@click.option("--to", "to_date", default=None, help="End date (YYYY-MM-DD).")
@click.option("--unmatched", is_flag=True, help="Show only unmatched transactions.")
@click.pass_context
def bank_list(
    ctx: click.Context, from_date: str | None, to_date: str | None, unmatched: bool
) -> None:
    """List bank transactions."""
    from komptine.bank import list_bank_transactions

    conn = _get_conn(ctx)
    try:
        txns = list_bank_transactions(conn, from_date, to_date, unmatched)
        if not txns:
            click.echo("No bank transactions found.")
            return
        for tx in txns:
            click.echo(
                f"#{tx.id}  {tx.tx_date}  {tx.amount:>12} {tx.currency}  "
                f"{tx.counterparty_name or '—'}"
            )
    finally:
        conn.close()


@bank.command("show")
@click.argument("tx_id", type=int)
@click.pass_context
def bank_show(ctx: click.Context, tx_id: int) -> None:
    """Show a bank transaction in detail."""
    from komptine.bank import get_bank_transaction

    conn = _get_conn(ctx)
    try:
        tx = get_bank_transaction(conn, tx_id)
        if tx is None:
            click.echo(f"Bank transaction #{tx_id} not found.")
            return
        click.echo(f"Transaction #{tx.id}")
        click.echo(f"  Account:      {tx.bank_account}")
        click.echo(f"  Date:         {tx.tx_date}")
        click.echo(f"  Booking date: {tx.booking_date}")
        click.echo(f"  Amount:       {tx.amount} {tx.currency}")
        click.echo(f"  Counterparty: {tx.counterparty_name or '—'}")
        party = "—"
        if tx.entity_id is not None:
            row = conn.execute("SELECT name FROM entities WHERE id = ?", (tx.entity_id,)).fetchone()
            party = f"#{tx.entity_id} {row['name']}" if row else f"#{tx.entity_id}"
        click.echo(f"  Party:        {party}")
        click.echo(f"  IBAN:         {tx.counterparty_account or '—'}")
        click.echo(f"  Structured:   {tx.structured_comm or '—'}")
        click.echo(f"  Free comm:    {tx.free_comm or '—'}")
        click.echo(f"  Bank ref:     {tx.bank_ref or '—'}")
        click.echo(f"  Booked:       {'Yes' if tx.booked_account else 'No'}")
        click.echo(f"  No document:  {'Yes' if tx.doc_not_required else 'No'}")
    finally:
        conn.close()


@bank.command("set-entity")
@click.argument("tx_id", type=int)
@click.argument("entity_id", type=int)
@click.option("--username", required=True, help="Who gives the line its party (audited).")
@click.pass_context
def bank_set_entity(ctx: click.Context, tx_id: int, entity_id: int, username: str) -> None:
    """Give a bank line its party (counterparty entity).

    For a line no IBAN or alias links, such as a bank's own fee: auto-book then books it
    by that party's rule. The party's IBAN is learnt from the line; refused in a closed
    year. A recurring line is better linked by an alias its communication carries
    (`entity add-alias`, then `entity backfill`). The same writer as
    `PATCH /bank/transactions/{tx_id}`.
    """
    from komptine.bank import update_bank_transaction
    from komptine.exceptions import KomptineError

    conn = _get_conn(ctx)
    try:
        try:
            tx = update_bank_transaction(conn, tx_id, {"entity_id": entity_id}, username=username)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        name = conn.execute("SELECT name FROM entities WHERE id = ?", (entity_id,)).fetchone()
        click.echo(
            f"TX #{tx.id}  {tx.tx_date}  {tx.amount} {tx.currency}: party #{entity_id} "
            f"{name['name']}"
        )
    finally:
        conn.close()


@bank.command("set-doc-not-required")
@click.argument("tx_id", type=int)
@click.option(
    "--value/--clear",
    "value",
    default=True,
    help="Mark the line as needing no document (default), or withdraw the mark.",
)
@click.option(
    "--reason",
    required=True,
    help="Why no document exists or ever will (the coverage page shows it).",
)
@click.option("--username", required=True, help="Who makes the decision (audited).")
@click.pass_context
def bank_set_doc_not_required(
    ctx: click.Context, tx_id: int, value: bool, reason: str, username: str
) -> None:
    """Mark one bank line as needing no document, with the reason (or clear the mark).

    The line's document status then reads N/A, whatever its account. Audited with the
    reason: the coverage page's N/A registry shows it as the justification. Setting the
    value the line already has changes nothing.
    """
    from komptine.bank import set_doc_not_required
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        try:
            changed = set_doc_not_required(
                conn, tx_id, value=value, username=username, reason=reason
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        state = "needs no document" if value else "needs its document again"
        if not changed:
            click.echo(f"TX #{tx_id} already {state} — no change")
            return
        click.echo(f"TX #{tx_id} {state}: {reason.strip()}")
    finally:
        conn.close()


@bank.command("book")
@click.argument("tx_id", type=int)
@click.argument("account_code")
@click.option(
    "--document",
    "document_id",
    default=None,
    help="The document the movement pays or collects (its id): linked to the entry.",
)
@click.option("--username", required=True, help="Who books it (audited).")
@click.pass_context
def bank_book(
    ctx: click.Context, tx_id: int, account_code: str, document_id: str | None, username: str
) -> None:
    """Book one bank movement on ACCOUNT_CODE: its FIN entry, against the bank's account.

    For a movement no rule books: a capital contribution, a one-off purchase. With
    --document, that document is linked to the entry (and its VAT read from it).
    Refused on a locked movement, on one already booked, and in a closed year. The
    same writer as POST /bank/transactions/{tx_id}/book.
    """
    from komptine.exceptions import KomptineError
    from komptine.matching import book_by_hand

    conn = _get_conn(ctx)
    try:
        try:
            entry_id = book_by_hand(
                conn, tx_id, account_code, username=username, document_id=document_id
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        label = conn.execute(
            "SELECT label FROM accounts WHERE code = ?", (account_code,)
        ).fetchone()
        linked = f", document {document_id}" if document_id else ""
        click.echo(
            f"TX #{tx_id} booked on {account_code} {label['label'] if label else ''}"
            f" (entry #{entry_id}{linked})"
        )
    finally:
        conn.close()


@main.group()
def journal() -> None:
    """Journal entry commands."""


@journal.command("list")
@click.option(
    "--journal-code", default=None, help="Filter by journal code (ACH, VEN, FIN, OD, OUV)."
)
@click.option("--from", "from_date", default=None, help="Start date (YYYY-MM-DD).")
@click.option("--to", "to_date", default=None, help="End date (YYYY-MM-DD).")
@click.pass_context
def journal_list(
    ctx: click.Context,
    journal_code: str | None,
    from_date: str | None,
    to_date: str | None,
) -> None:
    """List journal entries."""
    from komptine.journal import list_journal_entries

    conn = _get_conn(ctx)
    try:
        entries = list_journal_entries(conn, journal_code, from_date, to_date)
        if not entries:
            click.echo("No journal entries found.")
            return
        for e in entries:
            click.echo(f"#{e.id}  {e.entry_date}  {e.journal_code}  {e.description}")
            for line in e.lines:
                d = f"  D {line.debit}" if line.debit else ""
                c = f"  C {line.credit}" if line.credit else ""
                click.echo(f"    {line.account_code}{d}{c}  {line.description or ''}")
    finally:
        conn.close()


@journal.command("show")
@click.argument("entry_id", type=int)
@click.pass_context
def journal_show(ctx: click.Context, entry_id: int) -> None:
    """Show a journal entry in detail."""
    from komptine.journal import get_journal_entry

    conn = _get_conn(ctx)
    try:
        entry = get_journal_entry(conn, entry_id)
        if entry is None:
            click.echo(f"Journal entry #{entry_id} not found.")
            return
        click.echo(f"Entry #{entry.id}")
        click.echo(f"  Date:    {entry.entry_date}")
        click.echo(f"  Journal: {entry.journal_code}")
        click.echo(f"  Desc:    {entry.description}")
        click.echo("  Lines:")
        for line in entry.lines:
            click.echo(
                f"    {line.account_code}  "
                f"D={line.debit}  C={line.credit}  "
                f"{line.description or ''}"
            )
    finally:
        conn.close()


@journal.command("delete")
@click.argument("entry_id", type=int)
@click.option("--reason", required=True, help="Reason for deletion (kept in entry_deletions log).")
@click.option("--username", required=True, help="Who deletes it (audited).")
@click.pass_context
def journal_delete(ctx: click.Context, entry_id: int, reason: str, username: str) -> None:
    """Delete a journal entry (snapshotted into the entry_deletions audit log)."""
    from komptine.exceptions import KomptineError
    from komptine.journal import delete_entry_by_hand

    conn = _get_conn(ctx)
    try:
        try:
            delete_entry_by_hand(conn, entry_id, username=username, reason=reason)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        click.echo(f"Entry #{entry_id} deleted (snapshot written to entry_deletions).")
    finally:
        conn.close()


@main.group()
def match() -> None:
    """Bank↔document matching commands."""


@match.command("auto")
@click.option("--dry-run", is_flag=True, help="Preview matches without applying.")
@click.option("--yes", "-y", is_flag=True, help="Accept all matches without prompting.")
@click.option("--year", type=int, default=None, help="Only the bank transactions of this year.")
@click.pass_context
def match_auto(ctx: click.Context, dry_run: bool, yes: bool, year: int | None) -> None:
    """Auto-match bank transactions to documents.

    A candidate that cannot be applied (a transaction or a document without a party, a
    filed year) is skipped with its reason; the others still go in.
    """
    from komptine.exceptions import ValidationError
    from komptine.matching import apply_match_candidate, find_match_candidates

    conn = _get_conn(ctx)
    try:
        candidates, _ambiguous, _ambiguous_reverse, warnings = find_match_candidates(
            conn, year=year
        )
        for w in warnings:
            click.echo(click.style(f"⚠ {w}", fg="yellow"))
        if warnings:
            click.echo()
        if not candidates:
            click.echo("No match candidates found.")
            return

        click.echo(f"Found {len(candidates)} candidate(s):\n")
        accepted = 0
        skipped = 0

        for i, m in enumerate(candidates, 1):
            tx = conn.execute(
                "SELECT tx_date, amount, counterparty_name, free_comm, structured_comm "
                "FROM bank_transactions WHERE id = ?",
                (m.bank_tx_id,),
            ).fetchone()
            doc = conn.execute(
                "SELECT document_type, supplier_or_customer, document_number, "
                "document_date, amount_incl_vat, description "
                "FROM documents WHERE id = ?",
                (m.document_id,),
            ).fetchone()

            click.echo(f"── Match {i}/{len(candidates)} ({m.strategy}) ──")
            click.echo(f"  Bank TX #{m.bank_tx_id}:")
            click.echo(f"    Date:         {tx['tx_date']}")
            click.echo(f"    Amount:       {tx['amount']}")
            click.echo(f"    Counterparty: {tx['counterparty_name'] or '—'}")
            comm = tx["structured_comm"] or tx["free_comm"] or "—"
            click.echo(f"    Communication: {comm}")
            click.echo(f"  Document {m.document_id}:")
            click.echo(f"    Type:     {doc['document_type']}")
            click.echo(f"    Supplier: {doc['supplier_or_customer']}")
            click.echo(f"    Number:   {doc['document_number']}")
            click.echo(f"    Date:     {doc['document_date']}")
            click.echo(f"    Amount:   {doc['amount_incl_vat']}")
            if doc["description"]:
                click.echo(f"    Desc:     {doc['description']}")

            if dry_run:
                click.echo("  → [DRY RUN] skipped\n")
                accepted += 1
                continue

            if yes or click.confirm("  Accept this match?", default=True):
                try:
                    apply_match_candidate(conn, m)
                except ValidationError as exc:
                    conn.rollback()
                    click.echo(f"  → Skipped: {exc}\n")
                    skipped += 1
                    continue
                click.echo("  → Matched ✓\n")
                accepted += 1
            else:
                click.echo("  → Skipped\n")
                skipped += 1

        prefix = "[DRY RUN] " if dry_run else ""
        click.echo(f"{prefix}Done: {accepted} accepted, {skipped} skipped.")
    finally:
        conn.close()


@match.command("manual")
@click.argument("bank_tx_id", type=int)
@click.argument("document_id")
@click.option(
    "--allow-filed-year",
    is_flag=True,
    default=False,
    help=(
        "Override the block on documents dated in a BNB-filed year "
        "(retroactively changes filed figures — deliberate corrections only; "
        "needs --username and --reason, audit-logged)."
    ),
)
@click.option(
    "--reopen-closed-year",
    is_flag=True,
    default=False,
    help=(
        "Reopen the closed year the match touches (and every closed year after it) "
        "first — refused when one of them, or a later year, is BNB-filed; needs "
        "--username and --reason, audited per year."
    ),
)
@click.option("--username", default=None, help="Who overrides the block or reopens the year.")
@click.option("--reason", default=None, help="Why the closed or filed year's figures may change.")
@click.pass_context
def match_manual_cmd(
    ctx: click.Context,
    bank_tx_id: int,
    document_id: str,
    allow_filed_year: bool,
    reopen_closed_year: bool,
    username: str | None,
    reason: str | None,
) -> None:
    """Manually match a bank transaction to a document (the amount is the smaller remainder)."""
    from komptine.exceptions import KomptineError
    from komptine.matching import manual_match

    conn = _get_conn(ctx)
    try:
        try:
            _, sign_warning = manual_match(
                conn,
                bank_tx_id,
                document_id,
                allow_filed_year=allow_filed_year,
                reopen_closed_year=reopen_closed_year,
                username=username,
                reason=reason,
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"Matched TX #{bank_tx_id} → Doc {document_id}")
        if sign_warning:
            click.echo(f"⚠ {sign_warning}", err=True)
    finally:
        conn.close()


@match.command("fx-proposals")
@click.option(
    "--tolerance-pct",
    type=str,
    default="2.0",
    show_default=True,
    help="Max deviation between expected and bank amount (FX card spreads ~1-2%).",
)
@click.option(
    "--window-days",
    type=int,
    default=45,
    show_default=True,
    help="Max days between document date and bank date.",
)
@click.option("--currency", default=None, help="Only documents in this currency.")
@click.option("--limit", type=int, default=None, help="Print at most N proposals.")
@click.pass_context
def match_fx_proposals(
    ctx: click.Context,
    tolerance_pct: str,
    window_days: int,
    currency: str | None,
    limit: int | None,
) -> None:
    """PROPOSE bank TXs for foreign-currency documents (read-only, never applies).

    Converts each unallocated non-EUR document to EUR at the nearest
    on-or-before ECB rate for its document date (seed daily rates first via
    `komptine fx import-ecb`), or compares directly when the bank TX shares the
    document's currency. To apply a proposal: convert the document to the
    bank's EUR amount first, then match manually.
    """
    from decimal import Decimal

    from komptine.matching import find_fx_match_proposals

    conn = _get_conn(ctx)
    try:
        props = find_fx_match_proposals(
            conn, tolerance_pct=Decimal(tolerance_pct), window_days=window_days, currency=currency
        )
    finally:
        conn.close()
    if not props:
        click.echo("No FX match proposals.")
        return
    shown = props if limit is None else props[:limit]
    for p in shown:
        exp = f" ~EUR {p.expected_eur} @{p.rate_date}" if p.expected_eur is not None else ""
        stale = (
            f" (rate {p.rate_age_days}d old)"
            if p.rate_age_days is not None and p.rate_age_days > 7
            else ""
        )
        click.echo(
            f"doc {p.document_id[:8]} {str(p.doc_supplier or '?')[:26]:26} {p.doc_date} "
            f"{p.doc_amount} {p.doc_currency}{exp}{stale}\n"
            f"  <-> tx {p.bank_tx_id:>6} {p.tx_date} {p.tx_amount} {p.tx_currency} "
            f"{str(p.tx_counterparty or '?')[:26]:26} "
            f"dev {p.deviation_pct}%  gap {p.date_gap_days}d  entity:{p.entity_agreement}"
        )
    click.echo(f"\n{len(props)} proposal(s){'' if limit is None else f' ({len(shown)} shown)'}.")


@match.command("report")
@click.pass_context
def match_report_cmd(ctx: click.Context) -> None:
    """Show matching statistics."""
    from komptine.matching import match_report

    conn = _get_conn(ctx)
    try:
        stats = match_report(conn)
        click.echo("Bank transactions:")
        click.echo(f"  Booked:    {stats.bank_booked}")
        click.echo(f"  Unbooked:  {stats.bank_unmatched} ({stats.bank_unmatched_amount} EUR)")
        click.echo("Documents:")
        click.echo(f"  Matched:   {stats.doc_matched}")
        click.echo(f"  Unmatched: {stats.doc_unmatched} ({stats.doc_unmatched_amount} EUR)")
    finally:
        conn.close()


@journal.command("auto-book-bank-to-account")
@click.option("--dry-run", is_flag=True, help="Preview bookings without applying.")
@click.option(
    "--year",
    type=int,
    default=None,
    help="Only this year's transactions; the unmapped-counterparty check then looks at it alone.",
)
@click.pass_context
def journal_auto_book_bank_to_account(ctx: click.Context, dry_run: bool, year: int | None) -> None:
    """Auto-book unbooked bank transactions using counterparty rules.

    Refused while a line of the year carries a counterparty name no entity has. A line
    without a counterparty name and without a party (a bank's own fee) is skipped and
    listed: give it its party, then run it again.
    """
    from komptine.exceptions import ValidationError
    from komptine.matching import auto_book_bank_to_account as _auto_book_bank_to_account

    conn = _get_conn(ctx)
    try:
        try:
            result = _auto_book_bank_to_account(conn, dry_run, year=year)
        except ValidationError as exc:  # unmapped counterparties: a message, not a traceback
            raise click.ClickException(str(exc)) from exc
        prefix = "[DRY RUN] " if dry_run else ""
        for _tx_id, desc in result.rebooked:
            click.echo(f"{prefix}REBOOK {desc}")
        for entry in result.booked:
            click.echo(f"{prefix}{entry.description}")
        for paid in result.settled:
            click.echo(
                f"{prefix}TX #{paid.bank_tx_id} → {paid.account_code} settles"
                f" {paid.document_number} ({paid.counterparty}), booked unpaid: {paid.amount}"
            )
        for line in result.open_item_candidates:
            open_now = ", ".join(f"{number} {left} [{doc}]" for doc, number, left in line.documents)
            click.echo(
                f"{prefix}OPEN ITEM? TX #{line.bank_tx_id}  {line.tx_date}  {line.amount}  "
                f"{line.counterparty_name or ''}: {line.reason or open_now}"
            )
        for line in result.no_party:
            text = (
                line.counterparty_name or line.communication or "no counterparty, no communication"
            )
            click.echo(
                f"{prefix}NO PARTY TX #{line.bank_tx_id}  {line.tx_date}  {line.amount}  {text}"
            )
        click.echo(
            f"{prefix}{len(result.booked)} booked, "
            f"{len(result.rebooked)} rebooked / "
            f"{result.candidates} unbooked candidates "
            f"(skipped: no party={len(result.no_party)}, no text={result.no_text}, "
            f"no rule match={result.no_rule_match})."
        )
        if result.settled or result.open_item_candidates:
            click.echo(
                f"{prefix}{len(result.settled)} settled an invoice booked unpaid at a closing"
                f" date, {len(result.open_item_candidates)} left unbooked for the same reason."
            )
        if result.open_item_candidates:
            click.echo(
                "A line of a counterparty with invoices still open is not booked from a rule: "
                "say which invoice it pays with `komptine year-end settle <tx_id> <document_id> "
                "--username <you>`, or book it by hand if it pays something else "
                "(`komptine bank book`)."
            )
        if result.no_party:
            click.echo(
                "A line without a party is never booked: give it one with "
                "`komptine bank set-entity <tx_id> <entity_id> --username <you>`, or add an alias "
                "its communication carries (`komptine entity add-alias`) and run "
                "`komptine entity backfill`; or book it by hand."
            )
    finally:
        conn.close()


@main.group()
def report() -> None:
    """Financial reporting commands."""


@report.command("trial-balance")
@click.option("--from", "from_date", default=None, help="Start date (YYYY-MM-DD).")
@click.option("--to", "to_date", default=None, help="End date (YYYY-MM-DD).")
@click.option("--xlsx", default=None, type=click.Path(), help="Export to Excel file.")
@click.pass_context
def report_trial_balance(
    ctx: click.Context, from_date: str | None, to_date: str | None, xlsx: str | None
) -> None:
    """Show trial balance."""
    from komptine.reports import trial_balance

    conn = _get_conn(ctx)
    try:
        rows = trial_balance(conn, from_date, to_date)
        if not rows:
            click.echo("No data for trial balance.")
            return
        if xlsx:
            from komptine.excel import write_trial_balance_xlsx

            write_trial_balance_xlsx(rows, Path(xlsx))
            click.echo(f"Trial balance exported to {xlsx}")
            return
        click.echo(
            f"{'Account':8} {'Label':30} {'Open D':>12} {'Open C':>12} "
            f"{'Period D':>12} {'Period C':>12} {'Close D':>12} {'Close C':>12}"
        )
        for r in rows:
            click.echo(
                f"{r.account_code:8} {r.account_label:30} "
                f"{r.opening_debit:>12.2f} {r.opening_credit:>12.2f} "
                f"{r.period_debit:>12.2f} {r.period_credit:>12.2f} "
                f"{r.closing_debit:>12.2f} {r.closing_credit:>12.2f}"
            )
    finally:
        conn.close()


@report.command("pnl")
@click.option("--from", "from_date", required=True, help="Start date (YYYY-MM-DD).")
@click.option("--to", "to_date", required=True, help="End date (YYYY-MM-DD).")
@click.option("--xlsx", default=None, type=click.Path(), help="Export to Excel file.")
@click.pass_context
def report_pnl(ctx: click.Context, from_date: str, to_date: str, xlsx: str | None) -> None:
    """Show Profit & Loss report."""
    from komptine.reports import profit_and_loss

    conn = _get_conn(ctx)
    try:
        pnl = profit_and_loss(conn, from_date, to_date)
        if not pnl.rows:
            click.echo("No P&L data for this period.")
            return
        if xlsx:
            from komptine.excel import write_pnl_xlsx

            write_pnl_xlsx(pnl, Path(xlsx))
            click.echo(f"P&L exported to {xlsx}")
            return
        for r in pnl.rows:
            click.echo(f"  {r.account_code:8} {r.account_label:40} {r.amount:>12.2f}")
        click.echo(f"\n  Total income:                {pnl.total_income:>12.2f}")
        click.echo(f"  Total expenses:              {pnl.total_expenses:>12.2f}")
        if pnl.corporate_tax_applicable:
            click.echo(f"  Result before tax provision: {pnl.result_before_tax:>12.2f}")
            click.echo(f"  Tax provision:               {pnl.tax_provision:>12.2f}")
        click.echo(f"  Net result:                  {pnl.net_result:>12.2f}")
    finally:
        conn.close()


@report.command("balance-sheet")
@click.option("--date", "as_of", required=True, help="As-of date (YYYY-MM-DD).")
@click.option("--xlsx", default=None, type=click.Path(), help="Export to Excel file.")
@click.pass_context
def report_balance_sheet(ctx: click.Context, as_of: str, xlsx: str | None) -> None:
    """Show balance sheet."""
    from komptine.reports import filed_balance_sheet

    conn = _get_conn(ctx)
    try:
        # Same presentation the dashboard uses: netted compte-courant, the
        # result carried forward labelled 140/141 by its SIGN, and wrong-side
        # rubrics reclassified.  Without it this printed an accumulated PROFIT
        # under the chart label of 141 "Perte reportée" — the raw account it
        # happens to sit on, not what it is.
        bs = filed_balance_sheet(conn, as_of)
        if xlsx:
            from komptine.excel import write_balance_sheet_xlsx

            write_balance_sheet_xlsx(bs, Path(xlsx))
            click.echo(f"Balance sheet exported to {xlsx}")
            return
        click.echo("ASSETS:")
        for r in bs.assets:
            click.echo(f"  {r.account_code:8} {r.account_label:40} {r.balance:>12.2f}")
        click.echo(f"  {'TOTAL ASSETS':49} {bs.total_assets:>12.2f}")
        click.echo("\nLIABILITIES & EQUITY:")
        for r in bs.liabilities_equity:
            click.echo(f"  {r.account_code:8} {r.account_label:40} {r.balance:>12.2f}")
        click.echo(f"  {'TOTAL LIABILITIES & EQUITY':49} {bs.total_liabilities_equity:>12.2f}")
    finally:
        conn.close()


@report.command("ledger")
@click.argument("account_code")
@click.option("--from", "from_date", default=None, help="Start date (YYYY-MM-DD).")
@click.option("--to", "to_date", default=None, help="End date (YYYY-MM-DD).")
@click.option("--xlsx", default=None, type=click.Path(), help="Export to Excel file.")
@click.pass_context
def report_ledger(
    ctx: click.Context,
    account_code: str,
    from_date: str | None,
    to_date: str | None,
    xlsx: str | None,
) -> None:
    """Show account ledger with running balance."""
    from komptine.reports import account_ledger

    conn = _get_conn(ctx)
    try:
        rows = account_ledger(conn, account_code, from_date, to_date)
        if not rows:
            click.echo(f"No entries for account {account_code}.")
            return
        if xlsx:
            from komptine.excel import write_ledger_xlsx

            write_ledger_xlsx(rows, account_code, Path(xlsx))
            click.echo(f"Ledger exported to {xlsx}")
            return
        click.echo(
            f"{'Date':12} {'Jnl':5} {'#':>5} {'Description':30} "
            f"{'Debit':>12} {'Credit':>12} {'Balance':>12}"
        )
        for r in rows:
            click.echo(
                f"{r.entry_date:12} {r.journal_code:5} {r.entry_id:>5} "
                f"{(r.description or '')[:30]:30} "
                f"{r.debit:>12.2f} {r.credit:>12.2f} {r.balance:>12.2f}"
            )
    finally:
        conn.close()


@report.command("unmatched")
@click.pass_context
def report_unmatched(ctx: click.Context) -> None:
    """Show the bank transactions not booked yet, and the documents allocated to no payment.

    Every year. A booked payment still waiting for its document is not listed: `komptine
    doctor` counts them (step 05) and the dashboard's coverage page lists them. A document
    linked to a journal entry alone (no bank payment) is listed.
    """
    from komptine.reports import unmatched_report

    conn = _get_conn(ctx)
    try:
        result = unmatched_report(conn)
        click.echo(f"Bank transactions not booked: {len(result.unmatched_bank_txns)}")
        for tx in result.unmatched_bank_txns:
            click.echo(
                f"  #{tx['id']}  {tx['tx_date']}  {tx['amount']:>10}  "
                f"{tx['counterparty_name'] or '—'}"
            )
        click.echo(f"\nDocuments allocated to no payment: {len(result.unmatched_documents)}")
        for doc in result.unmatched_documents:
            click.echo(
                f"  {doc['id'][:12]}  {doc['document_date']}  "
                f"{doc['amount_incl_vat']:>10}  {doc['supplier_or_customer']}"
            )
    finally:
        conn.close()


@main.group()
def vat() -> None:
    """VAT return and reconciliation commands."""


@vat.command("return")
@click.option("--period", "period_str", required=True, help="Period (e.g. 2025-Q1 or 2025-03).")
@click.pass_context
def vat_return(ctx: click.Context, period_str: str) -> None:
    """Compute the VAT return for a period.

    For a company whose returns komptine prepares (`vat filing-mode`), a covered quarter is
    the return `vat prepare` shows: the filed one once filed, else the return to file
    with what filed quarters left over, what blocks it (!) and what to know (·).
    """
    from komptine.vat import compute_vat_return
    from komptine.vat_filing import filing_mode, prepare_return

    year, period, period_type = _parse_period(period_str)
    conn = _get_conn(ctx)
    try:
        mode = filing_mode(conn)
        if mode is not None and mode.covers(year, period, period_type):
            prepared = prepare_return(conn, year, period)
            click.echo(_prepared_text(prepared, today=datetime.date.today()), nl=False)
            return
        grids = compute_vat_return(conn, year, period, period_type).grids
        click.echo(f"VAT Return {year}-{period_type[0].upper()}{period}:")
        for grid, amount in sorted(grids.items()):
            if amount != 0:
                click.echo(f"  Grid {grid}: {amount:>12.2f}")
    finally:
        conn.close()


def _mode_text(mode) -> str:
    """Where komptine's VAT filing stands, in one sentence."""
    if mode.end is None:
        return (
            f"{display_name()} prepares the quarterly VAT returns from {mode.start_label}, on the"
            " invoice "
            "basis; earlier quarters keep the payment-linked computation."
        )
    return (
        f"{display_name()} prepares the quarterly VAT returns from {mode.start_label} to"
        f" {mode.last_label},"
        f" on the invoice basis; from {mode.end_label} they are filed outside {display_name()}"
        " again. The"
        " other quarters keep the payment-linked computation."
    )


@vat.command("filing-mode")
@click.pass_context
def vat_filing_mode(ctx: click.Context) -> None:
    """Say whether komptine prepares the company's VAT returns, from which quarter, and to which."""
    from komptine.vat_filing import filing_mode

    conn = _get_conn(ctx)
    try:
        mode = filing_mode(conn)
    finally:
        conn.close()
    if mode is None:
        click.echo(
            f"The VAT returns are filed outside {display_name()}: {display_name()} computes them"
            " from the documents "
            "linked to payments and entries, as a check."
        )
    else:
        click.echo(_mode_text(mode))


@vat.command("enable-filing")
@click.option("--start", required=True, help="First quarter komptine prepares, e.g. 2026-Q3.")
@click.option("--basis", required=True, help="Who filed until now, and why komptine takes over.")
@click.option("--username", required=True, help="Who decides (audited).")
@click.pass_context
def vat_enable_filing(ctx: click.Context, start: str, basis: str, username: str) -> None:
    """Have komptine prepare the company's quarterly VAT returns from START on.

    From that quarter, every invoice and credit note dated in a quarter counts in its
    return, paid or not; earlier quarters are not touched. Refused for a regime other
    than quarterly, over a return filed outside komptine (START comes after the last one),
    over a closed year, and moving START past a quarter komptine filed. Once komptine's filing
    has an end (`vat end-filing`), its START again withdraws the end, while no return from
    the end on is recorded outside komptine; another START is refused.
    """
    from komptine.exceptions import ValidationError
    from komptine.vat_filing import enable_vat_filing

    conn = _get_conn(ctx)
    try:
        try:
            mode = enable_vat_filing(conn, start=start, basis=basis, username=username)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        click.echo(f"{display_name()} prepares the quarterly VAT returns from {mode.start_label}.")
    finally:
        conn.close()


@vat.command("end-filing")
@click.option(
    "--from",
    "from_quarter",
    required=True,
    help="First quarter whose return is filed outside komptine again, e.g. 2027-Q1.",
)
@click.option(
    "--basis", required=True, help="Why komptine stops (an accountant files, monthly returns…)."
)
@click.option("--username", required=True, help="Who decides (audited).")
@click.pass_context
def vat_end_filing(ctx: click.Context, from_quarter: str, basis: str, username: str) -> None:
    """End komptine's VAT filing: from that quarter on, the returns are filed outside komptine.

    komptine then computes them from the documents linked to payments and entries, as a check,
    and their returns are imported again (`vat import-submission`). The quarters komptine
    prepared stay its own, exactly as filed. Refused on or before the last quarter komptine
    exported or recorded, while a regularisation sits on a quarter from it on, and over a
    closed year. `vat enable-filing --start <the start>` withdraws the end while no return
    from it on is recorded outside komptine.
    """
    from komptine.exceptions import ValidationError
    from komptine.vat_filing import end_vat_filing

    conn = _get_conn(ctx)
    try:
        try:
            mode = end_vat_filing(conn, from_quarter=from_quarter, basis=basis, username=username)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    click.echo(_mode_text(mode))


@vat.command("repair-filing")
@click.option("--start", default=None, help="First quarter komptine prepares, e.g. 2026-Q1.")
@click.option(
    "--end", default=None, help="First quarter filed outside komptine again, if there is one."
)
@click.option(
    "--disable",
    is_flag=True,
    default=False,
    help="Remove the mode instead: nothing was recorded under it (a monthly or exempt company).",
)
@click.option("--basis", required=True, help="Who files the returns, from when.")
@click.option("--username", required=True, help="Who decides (audited).")
@click.pass_context
def vat_repair_filing(
    ctx: click.Context,
    start: str | None,
    end: str | None,
    disable: bool,
    basis: str,
    username: str,
) -> None:
    """Replace the stored quarters of komptine's VAT filing when they no longer read.

    A quarter stored before komptine checked its year (1900-Q4), or a value written as given
    through the company-info route (an end before its start), leaves the filing mode
    unreadable, and the other filing commands read it first. This one is refused while the
    mode reads, and checks the new quarters on their own: a VAT year each, the quarters
    komptine exported, filed or regularised still its own, no return filed outside komptine
    among them. --disable removes the mode instead, when nothing was recorded under it. No
    closed or deposited year may read differently afterwards. Audited with the values it
    replaces.
    """
    from komptine.exceptions import ValidationError
    from komptine.vat_filing import repair_vat_filing

    conn = _get_conn(ctx)
    try:
        try:
            mode = repair_vat_filing(
                conn, start=start, end=end, basis=basis, username=username, disable=disable
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    if mode is None:
        click.echo(
            f"The VAT filing mode that did not read is removed: {display_name()} does not"
            " prepare the VAT returns."
        )
    else:
        click.echo(_mode_text(mode))


@vat.command("disable-filing")
@click.option("--basis", required=True, help="Why komptine stops (who files from now on).")
@click.option("--username", required=True, help="Who decides (audited).")
@click.pass_context
def vat_disable_filing(ctx: click.Context, basis: str, username: str) -> None:
    """Stop komptine preparing the company's VAT returns: they are filed outside komptine.

    For a mode under which nothing was recorded. Refused once komptine has recorded a return
    or a regularisation: those returns stay komptine's, and `vat end-filing` says from which
    quarter the returns are filed outside komptine. The quarters go back to the
    payment-linked computation, as a check.
    """
    from komptine.exceptions import ValidationError
    from komptine.vat_filing import disable_vat_filing, filing_mode

    conn = _get_conn(ctx)
    try:
        try:
            ended = disable_vat_filing(conn, basis=basis, username=username)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        mode = filing_mode(conn)
    finally:
        conn.close()
    if ended is not None:
        click.echo(
            f"{display_name()} no longer prepares the VAT returns (it did from"
            f" {ended.start_label}):"
            f" they are filed outside {display_name()}."
        )
    elif mode is not None:
        click.echo(f"{_mode_text(mode)} Nothing changed.")
    else:
        click.echo(f"{display_name()} was not preparing the VAT returns: nothing changed.")


@vat.command("regularise")
@click.option("--period", "period_str", required=True, help="Quarter, e.g. 2026-Q3.")
@click.option(
    "--grid",
    required=True,
    type=click.Choice(["61", "62"]),
    help="61 = in favour of the State, 62 = in favour of the company.",
)
@click.option("--amount", required=True, help="Positive amount, e.g. 210.00.")
@click.option("--basis", required=True, help="What is regularised and why (kept with the return).")
@click.option("--document", "document_id", default=None, help="The document concerned, if any.")
@click.option(
    "--not-uploaded",
    is_flag=True,
    help="The quarter is exported but the human says its file is not uploaded to Intervat:"
    " change it anyway, then export the quarter again (the earlier file can no longer be"
    " recorded).",
)
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def vat_regularise(
    ctx: click.Context,
    period_str: str,
    grid: str,
    amount: str,
    basis: str,
    document_id: str | None,
    not_uploaded: bool,
    username: str,
) -> None:
    """Record a regularisation in grid 61 or 62 of a quarter not yet filed.

    Refused once the quarter is exported: its file declares its regularisations as they
    were. Put it on the next quarter, or, when the file is not uploaded, use
    --not-uploaded and export the quarter again.
    """
    from decimal import InvalidOperation

    from komptine.exceptions import ValidationError
    from komptine.vat_filing import add_regularisation, parse_quarter

    conn = _get_conn(ctx)
    try:
        try:
            year, quarter = parse_quarter(period_str)
            value = Decimal(amount)
            reg = add_regularisation(
                conn,
                year,
                quarter,
                grid=grid,
                amount=value,
                basis=basis,
                username=username,
                document_id=document_id,
                not_uploaded=not_uploaded,
            )
        except (ValidationError, InvalidOperation) as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        click.echo(f"Regularisation {reg.id}: {reg.amount} in grid {reg.grid} of {period_str}")
    finally:
        conn.close()


@vat.command("drop-regularisation")
@click.argument("regularisation_id", type=int)
@click.option("--reason", required=True, help="Why it is removed (audited).")
@click.option(
    "--not-uploaded",
    is_flag=True,
    help="The quarter is exported but the human says its file is not uploaded to Intervat:"
    " remove it anyway, then export the quarter again.",
)
@click.option("--username", required=True, help="Who removes it (audited).")
@click.pass_context
def vat_drop_regularisation(
    ctx: click.Context, regularisation_id: int, reason: str, not_uploaded: bool, username: str
) -> None:
    """Remove a regularisation of a quarter not yet filed, nor exported (see --not-uploaded)."""
    from komptine.exceptions import ValidationError
    from komptine.vat_filing import delete_regularisation

    conn = _get_conn(ctx)
    try:
        try:
            delete_regularisation(
                conn,
                regularisation_id,
                reason=reason,
                username=username,
                not_uploaded=not_uploaded,
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        click.echo(f"Regularisation {regularisation_id} removed.")
    finally:
        conn.close()


def _overdue_text(year: int, quarter: int, today: datetime.date) -> str | None:
    """What to say of a quarter not filed once its due date is past, or None."""
    from komptine.vat_filing import overdue_since

    since = overdue_since(year, quarter, today)
    if since is None:
        return None
    return (
        f"overdue: the return and its payment were due by {since} — file and pay as soon as"
        " possible: a late return or payment can bring a fine and interest"
    )


def _prepared_text(prepared, *, today: datetime.date) -> str:
    """A prepared (or filed) return as lines for the terminal."""
    lines = [f"VAT return {prepared.year}-Q{prepared.quarter}"]
    if prepared.filing is not None:
        f = prepared.filing
        lines[0] += f" — filed on {f.filed_on}" + (f" ({f.reference})" if f.reference else "")
    else:
        lines[0] += f" — to file by {prepared.due_date}"
    for grid, amount in sorted(prepared.grids.items(), key=lambda item: int(item[0])):
        if amount:
            lines.append(f"  Grid {grid}: {amount:>12.2f}")
    if prepared.late_documents:
        lines.append(f"  late documents declared now: {', '.join(prepared.late_documents)}")
    for doc_id, effect in prepared.corrections.items():
        lines.append(f"  correction of {doc_id}: {effect:+.2f} (61 if positive, 62 if negative)")
    for grid, amount in prepared.carried_in.items():
        lines.append(f"  credit notes carried into grid {grid}: -{amount}")
    for issue in prepared.blockers:
        where = f" ({issue.document_id})" if issue.document_id else ""
        lines.append(f"  ! {issue.code}: {issue.message}{where}")
    for issue in prepared.warnings:
        where = f" ({issue.document_id})" if issue.document_id else ""
        lines.append(f"  · {issue.code}: {issue.message}{where}")
    overdue = None if prepared.filing else _overdue_text(prepared.year, prepared.quarter, today)
    if overdue:
        lines.append(f"  · {overdue}")
    return "\n".join(lines) + "\n"


def _quarter_option(period_str: str) -> tuple[int, int]:
    from komptine.exceptions import ValidationError
    from komptine.vat_filing import parse_quarter

    try:
        return parse_quarter(period_str)
    except ValidationError as exc:
        raise click.BadParameter(str(exc)) from exc


@vat.command("prepare")
@click.option("--period", "period_str", required=True, help="Quarter, e.g. 2026-Q3.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@click.pass_context
def vat_prepare(ctx: click.Context, period_str: str, as_json: bool) -> None:
    """The quarter's return as komptine prepares it, or as it was filed.

    Grids, late documents and corrections carried from filed quarters, what blocks the
    return (!) and what to know (·), and the deadline (the 25th of the next month): past
    it, a warning says so (on stderr with --json).
    """
    import json
    from dataclasses import asdict

    from komptine.exceptions import ValidationError
    from komptine.vat_filing import prepare_return

    year, quarter = _quarter_option(period_str)
    conn = _get_conn(ctx)
    try:
        try:
            prepared = prepare_return(conn, year, quarter)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    today = datetime.date.today()
    if as_json:
        click.echo(json.dumps(asdict(prepared), default=str, ensure_ascii=False, indent=2))
        overdue = None if prepared.filing else _overdue_text(year, quarter, today)
        if overdue:
            click.echo(overdue, err=True)
    else:
        click.echo(_prepared_text(prepared, today=today), nl=False)


def _yes_no(answer: str | None) -> bool | None:
    return None if answer is None else answer == "yes"


@vat.command("export-xml")
@click.option("--period", "period_str", required=True, help="Quarter, e.g. 2026-Q3.")
@click.option("--output", required=True, type=click.Path(dir_okay=False), help="XML file.")
@click.option(
    "--refund",
    type=click.Choice(["yes", "no"]),
    default=None,
    help="When the return ends in favour of the company (72): ask for the refund, or leave it"
    " on the provision account.",
)
@click.option(
    "--client-listing-nihil",
    type=click.Choice(["yes", "no"]),
    default=None,
    help="Q4 only, when komptine prepares the returns from after the year's first quarter: is"
    " the year's client listing nil, counting the sales before?",
)
@click.option("--username", required=True, help="Who exports it (stored with the export).")
@click.pass_context
def vat_export_xml(
    ctx: click.Context,
    period_str: str,
    output: str,
    refund: str | None,
    client_listing_nihil: str | None,
    username: str,
) -> None:
    """Write the quarter's return as the Intervat XML file, checked against the official schema.

    Refused while the return has blockers. The file is stored with what it declares, so
    that its filing can be recorded from it. komptine never files: upload the file in
    Intervat, then record the filing with `vat record-filing --xml FILE`.
    """
    import datetime

    from komptine.exceptions import ValidationError
    from komptine.vat_filing import due_date, export_return

    year, quarter = _quarter_option(period_str)
    conn = _get_conn(ctx)
    try:
        try:
            xml, export = export_return(
                conn,
                year,
                quarter,
                refund=_yes_no(refund),
                client_listing_nihil=_yes_no(client_listing_nihil),
                username=username,
                today=datetime.date.today(),
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        Path(output).write_bytes(xml)
        conn.commit()
    finally:
        conn.close()
    balance_grid = "72" if "72" in export.grids else "71"
    due = due_date(year, quarter)
    click.echo(f"Intervat XML written: {output}")
    click.echo(f"  grid {balance_grid}: {export.grids[balance_grid]:.2f} · due by {due}")
    overdue = _overdue_text(year, quarter, datetime.date.today())
    if overdue:
        click.echo(f"  ! {overdue}")
    click.echo(f"  sha256 {export.xml_sha256}")
    click.echo(
        "Upload it in Intervat (MyMinfin), then: komptine vat record-filing"
        f" --period {period_str} --xml {output} --filed-on <date> --reference <Intervat ref>"
        " --username <you>"
    )


@vat.command("record-filing")
@click.option("--period", "period_str", required=True, help="Quarter, e.g. 2026-Q3.")
@click.option(
    "--xml",
    "xml_file",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="The XML file uploaded to Intervat: one `vat export-xml` wrote.",
)
@click.option(
    "--filed-on",
    required=True,
    help="Date the return was filed (YYYY-MM-DD): not before the export, not after today.",
)
@click.option("--reference", default=None, help="The reference Intervat gave the filing.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def vat_record_filing(
    ctx: click.Context,
    period_str: str,
    xml_file: str,
    filed_on: str,
    reference: str | None,
    username: str,
) -> None:
    """Record that the quarter's return was filed, as the file uploaded declared it.

    The file must be one komptine exported for the quarter: the filing is recorded from
    that export (its grids, refund and « nil » answers), whatever moved since. From then
    on the quarter never changes: a document added or corrected later is declared by the
    next return.
    """
    import hashlib

    from komptine.exceptions import ValidationError
    from komptine.vat_filing import record_filing

    year, quarter = _quarter_option(period_str)
    xml_sha256 = hashlib.sha256(Path(xml_file).read_bytes()).hexdigest()
    conn = _get_conn(ctx)
    try:
        try:
            filing = record_filing(
                conn,
                year,
                quarter,
                xml_sha256=xml_sha256,
                filed_on=filed_on,
                reference=reference,
                username=username,
                today=datetime.date.today(),
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    balance = "72" if filing.grids["72"] else "71"
    click.echo(
        f"{year}-Q{quarter} recorded as filed on {filing.filed_on}: grid {balance}"
        f" {filing.grids[balance]:.2f}"
    )


def _issues_text(listing) -> list[str]:
    lines = []
    for issue in listing.blockers:
        where = f" ({issue.document_id})" if issue.document_id else ""
        lines.append(f"  ! {issue.code}: {issue.message}{where}")
    for issue in listing.warnings:
        where = f" ({issue.document_id})" if issue.document_id else ""
        lines.append(f"  · {issue.code}: {issue.message}{where}")
    return lines


def _listing_out(listing, as_json: bool, totals: dict, lines: list[str]) -> None:
    import json
    from dataclasses import asdict

    if as_json:
        data = asdict(listing) | {k: str(v) for k, v in totals.items()}
        click.echo(json.dumps(data, default=str, ensure_ascii=False, indent=2))
    else:
        click.echo("\n".join(lines + _issues_text(listing)))


@vat.command("client-listing")
@click.option("--year", type=int, required=True, help="Calendar year, e.g. 2026.")
@click.option(
    "--output", default=None, type=click.Path(dir_okay=False), help="Write the Intervat XML."
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@click.pass_context
def vat_client_listing(ctx: click.Context, year: int, output: str | None, as_json: bool) -> None:
    """The annual listing of Belgian VAT-registered customers, due by 31 March.

    Every customer with a Belgian VAT number invoiced more than €250 excluding VAT in the
    year, credit notes netted. With --output, the Intervat XML file, once the year is
    over: refused while a blocker (!) remains — komptine never hands out a listing it knows
    incomplete (the year's sales before komptine's first quarter) — and when nobody is
    listed (the last return of the year then ticks « client listing nil »), unless
    komptine's own listing made the filed Q4 return say a listing follows: then the file
    is the empty listing.
    """
    import datetime

    from komptine.exceptions import ValidationError
    from komptine.intervat import render_client_listing
    from komptine.vat_filing import filing_mode
    from komptine.vat_listings import client_listing

    conn = _get_conn(ctx)
    try:
        try:
            mode = filing_mode(conn)
            if mode is None or not mode.covers(year, 4, "quarter"):
                raise ValidationError(
                    f"{display_name()} does not prepare the VAT listings of {year}"
                )
            listing = client_listing(conn, year)
            xml = None
            if output:
                xml = render_client_listing(conn, listing, today=datetime.date.today())
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    if xml is not None:
        Path(output).write_bytes(xml)
    lines = [f"Client listing {year} — due by {listing.due_date}"]
    for c in listing.clients:
        lines.append(
            f"  {c.vat_number}  turnover {c.turnover:>12.2f}  VAT {c.vat:>10.2f}"
            f"  ({len(c.documents)} document(s))"
        )
    lines.append(
        f"  {len(listing.clients)} client(s): turnover {listing.turnover:.2f},"
        f" VAT {listing.vat:.2f}"
    )
    if xml is not None:
        lines.append(f"Intervat XML written: {output} — upload it in Intervat (MyMinfin).")
    _listing_out(listing, as_json, {"turnover": listing.turnover, "vat": listing.vat}, lines)


@vat.command("intra-listing")
@click.option("--period", "period_str", required=True, help="Quarter, e.g. 2026-Q3.")
@click.option(
    "--output", default=None, type=click.Path(dir_okay=False), help="Write the Intervat XML."
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@click.pass_context
def vat_intra_listing(
    ctx: click.Context, period_str: str, output: str | None, as_json: bool
) -> None:
    """The quarter's intra-Community listing, due with the return (the 25th).

    Per customer identified for VAT in another member state: goods (L, grid 46) and
    services (S, grid 44), credit notes netted. With --output, the Intervat XML file,
    once the quarter is over: refused while a blocker (!) remains, and when there is no
    such supply.
    """
    import datetime

    from komptine.exceptions import ValidationError
    from komptine.intervat import render_intra_listing
    from komptine.vat_filing import filing_mode
    from komptine.vat_listings import intra_listing

    year, quarter = _quarter_option(period_str)
    conn = _get_conn(ctx)
    try:
        try:
            mode = filing_mode(conn)
            if mode is None or not mode.covers(year, quarter, "quarter"):
                raise ValidationError(
                    f"{display_name()} does not prepare the VAT listings of {period_str}"
                )
            listing = intra_listing(conn, year, quarter)
            xml = None
            if output:
                xml = render_intra_listing(conn, listing, today=datetime.date.today())
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    if xml is not None:
        Path(output).write_bytes(xml)
    lines = [f"Intra-Community listing {year}-Q{quarter} — due by {listing.due_date}"]
    for c in listing.clients:
        lines.append(
            f"  {c.country} {c.vat_number:<14} {c.code}  {c.amount:>12.2f}"
            f"  ({len(c.documents)} document(s))"
        )
    lines.append(f"  {len(listing.clients)} line(s): {listing.amount:.2f}")
    if xml is not None:
        lines.append(f"Intervat XML written: {output} — upload it in Intervat (MyMinfin).")
    _listing_out(listing, as_json, {"amount": listing.amount}, lines)


@vat.command("import-submission")
@click.argument("json_file", type=click.Path(exists=True))
@click.pass_context
def vat_import_submission(ctx: click.Context, json_file: str) -> None:
    """Import a filed VAT return from a JSON file.

    Refused for a period komptine prepares (`vat filing-mode`): komptine records those returns
    itself, from the file it exported (`vat record-filing`).
    """
    from komptine.exceptions import KomptineError
    from komptine.vat import import_submission

    conn = _get_conn(ctx)
    try:
        try:
            sub_id = import_submission(conn, Path(json_file))
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"VAT submission imported (ID: {sub_id})")
    finally:
        conn.close()


@vat.command("import-submissions-csv")
@click.argument("csv_file", type=click.Path(exists=True))
@click.option("--company", default=None, help="Filter by Société column value.")
@click.pass_context
def vat_import_submissions_csv(
    ctx: click.Context,
    csv_file: str,
    company: str | None,
) -> None:
    """Import the quarterly multi-company declarations CSV (issue #8).

    Refused, as a whole, when a row is a quarter komptine prepares (`vat filing-mode`).
    """
    from komptine.exceptions import KomptineError
    from komptine.vat import import_submissions_csv

    conn = _get_conn(ctx)
    try:
        try:
            result = import_submissions_csv(conn, Path(csv_file), company_filter=company)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(
            f"VAT submissions CSV import: {result.inserted} inserted, "
            f"{result.updated} updated, {result.skipped} skipped"
        )
        for w in result.warnings:
            click.echo(f"  WARNING: {w}")
    finally:
        conn.close()


@vat.command("import-journal-deductions")
@click.option(
    "--dir",
    "journal_dir",
    type=click.Path(exists=True, file_okay=False),
    required=True,
    help="Directory of accountant purchase-journal PDFs (Journal d'Achats).",
)
@click.option(
    "--source",
    default=None,
    help="Provenance tag of the archive (default: the company's journal_source setting, "
    "else accountant_journal).",
)
@click.option("--apply", "apply_", is_flag=True, help="Write flags (default: dry-run).")
@click.option("--show-unmatched", is_flag=True, help="List bookings not matched.")
@click.option(
    "--replace-all",
    is_flag=True,
    help=(
        "Drop this source's WHOLE archive before re-importing, instead of only "
        "the journal years present in DIR. Use when retracting a bad ingest."
    ),
)
@click.pass_context
def vat_import_journal_deductions(
    ctx: click.Context,
    journal_dir: str,
    source: str,
    apply_: bool,
    show_unmatched: bool,
    replace_all: bool,
) -> None:
    """Archive an accountant's purchase-journal bookings.

    Parses every purchase-journal PDF (filename containing 'Achat') in DIR,
    matches each booking to a komptine document, and writes the parse — deducted
    VAT (a 411 line) or not, period, matched document — to
    accountant_journal_bookings, which the deduction fact is derived from at
    read time.  Dry-run by default — pass --apply to write.

    Only the journal years actually parsed from DIR are replaced in the archive,
    so pointing this at a directory holding just the new year's exports keeps
    the earlier years' bookings (--replace-all opts out).
    """
    from komptine.accountant_journal import (
        find_purchase_journals,
        import_journal_deductions,
        reconcile_deductions_vs_submitted,
    )

    pdfs = find_purchase_journals(journal_dir)
    if not pdfs:
        raise click.ClickException(
            f"No purchase-journal PDFs found in {journal_dir} "
            "(name contains ‘achat’/‘aankopen’, or first page is ‘Dagboek: 600 - Aankopen’)"
        )

    conn = _get_conn(ctx)
    try:
        report = import_journal_deductions(
            conn,
            pdfs,
            dry_run=not apply_,
            source_prefix=source,
            replace_whole_source=replace_all,
        )
        counts = report.counts()
        deducted_docs = {i for m in report.matched if m.booking.deducted for i in m.document_ids}
        notded_docs = {i for m in report.matched for i in m.document_ids} - deducted_docs
        mode = "APPLIED" if apply_ else "DRY-RUN (no writes)"
        click.echo(f"Purchase-journal deduction import — {mode}")
        click.echo(f"  journals: {len(pdfs)}   bookings: {len(report.matches)}")
        click.echo(
            "  matched by document_number: {dn}, supplier+amount+date: {sad}, "
            "ambiguous: {amb}, unmatched: {un}".format(
                dn=counts.get("document_number", 0),
                sad=counts.get("supplier_amount_date", 0),
                amb=counts.get("ambiguous", 0),
                un=counts.get("unmatched", 0),
            )
        )
        click.echo(
            f"  documents flagged: {len(deducted_docs)} deducted, {len(notded_docs)} not deducted"
        )

        # Reconcile the journal against the *submitted* grid 59 (not computed) per
        # return period: an unfiled period means the deduction was booked but never
        # claimed (recoverable); a filed period should match the accusé to the cent.
        click.echo("  journal-deducted vs submitted grid 59 (per return period):")
        recoverable_total = Decimal("0")
        for r in reconcile_deductions_vs_submitted(conn, pdfs):
            if r.filed:
                note = "" if abs(r.diff) < Decimal("1") else f"  <-- residual {r.diff:+.2f}"
                click.echo(
                    f"    {r.year}-Q{r.quarter}: journal {r.journal_deducted:>10.2f}  "
                    f"submitted-59 {r.submitted_grid59:>10.2f}  FILED{note}"
                )
            else:
                recoverable_total += r.recoverable
                click.echo(
                    f"    {r.year}-Q{r.quarter}: journal {r.journal_deducted:>10.2f}  "
                    f"NOT FILED  <-- booked but never submitted (recoverable)"
                )
        if recoverable_total:
            click.echo(
                f"  recoverable (booked, never submitted): {recoverable_total:.2f} "
                "— subject to the deduction window (art. 4 AR n°3) and deductibility position"
            )

        if show_unmatched:
            for m in report.unmatched:
                b = m.booking
                click.echo(
                    f"    [{m.method}] {b.year} doc={b.document_number!r} "
                    f"supplier={b.supplier!r} total={b.total} deducted_vat={b.deducted_vat}"
                )
        if not apply_:
            click.echo("  (re-run with --apply to write the flags)")
    finally:
        conn.close()


@vat.command("confirm-lost")
@click.argument("document_id")
@click.option(
    "--basis",
    required=True,
    help="Why the VAT is certainly absent from the filed return of the document's own quarter.",
)
@click.option("--by", "username", default=None, help="Who states it (defaults to the OS user).")
@click.pass_context
def vat_confirm_lost(
    ctx: click.Context, document_id: str, basis: str, username: str | None
) -> None:
    """Confirm a filed-quarter document's VAT was never deducted (tier 2).

    An expired, bank-allocated document with no journal booking whose own
    quarter WAS filed joins the lost-VAT write-off pool only through this
    recorded decision — never-filed quarters join automatically.
    """
    from komptine.vat import confirm_lost_deduction

    conn = _get_conn(ctx)
    try:
        written = confirm_lost_deduction(
            conn, document_id, username=username or getpass.getuser(), basis=basis
        )
        click.echo(
            f"{document_id}: confirmed never deducted — joins its expiry year's pool"
            if written
            else f"{document_id}: already confirmed (no change)"
        )
    finally:
        conn.close()


@vat.command("clear-lost-confirmation")
@click.argument("document_id")
@click.option("--reason", required=True, help="Why the confirmation is withdrawn.")
@click.option("--by", "username", default=None, help="Who states it (defaults to the OS user).")
@click.pass_context
def vat_clear_lost_confirmation(
    ctx: click.Context, document_id: str, reason: str, username: str | None
) -> None:
    """Withdraw a 'never deducted' confirmation (audited)."""
    from komptine.vat import clear_lost_deduction_confirmation

    conn = _get_conn(ctx)
    try:
        cleared = clear_lost_deduction_confirmation(
            conn, document_id, username=username or getpass.getuser(), reason=reason
        )
        click.echo(
            f"{document_id}: confirmation withdrawn"
            if cleared
            else f"{document_id}: no confirmation to withdraw"
        )
    finally:
        conn.close()


@vat.command("set-lost-rate")
@click.argument("document_id")
@click.option(
    "--rate", required=True, help="Income-deductibility rate, 0..1 (1 = fully deductible)."
)
@click.option(
    "--basis",
    required=True,
    help="The expense's nature and why that is its deduction regime.",
)
@click.option("--by", "username", default=None, help="Who decides (defaults to the OS user).")
@click.pass_context
def vat_set_lost_rate(
    ctx: click.Context, document_id: str, rate: str, basis: str, username: str | None
) -> None:
    """Record the deduction regime of a document's lost VAT (accessory principle).

    For pièces in BNB-filed years, whose booked nature can never be derived
    from a matching — the recorded rate replaces the split's full-DNA default.
    """
    from komptine.vat import set_lost_vat_rate_override

    conn = _get_conn(ctx)
    try:
        written = set_lost_vat_rate_override(
            conn, document_id, rate=rate, username=username or getpass.getuser(), basis=basis
        )
        click.echo(
            f"{document_id}: lost-VAT rate recorded at {rate}"
            if written
            else f"{document_id}: rate {rate} already recorded (no change)"
        )
    finally:
        conn.close()


@vat.command("clear-lost-rate")
@click.argument("document_id")
@click.option("--reason", required=True, help="Why the rate decision is withdrawn.")
@click.option("--by", "username", default=None, help="Who states it (defaults to the OS user).")
@click.pass_context
def vat_clear_lost_rate(
    ctx: click.Context, document_id: str, reason: str, username: str | None
) -> None:
    """Withdraw a lost-VAT rate decision (audited)."""
    from komptine.vat import clear_lost_vat_rate_override

    conn = _get_conn(ctx)
    try:
        cleared = clear_lost_vat_rate_override(
            conn, document_id, username=username or getpass.getuser(), reason=reason
        )
        click.echo(
            f"{document_id}: rate decision withdrawn"
            if cleared
            else f"{document_id}: no rate decision to withdraw"
        )
    finally:
        conn.close()


@vat.command("reconcile-summary")
@click.option("--from-year", type=int, default=None)
@click.option("--to-year", type=int, default=None)
@click.pass_context
def vat_reconcile_summary(
    ctx: click.Context,
    from_year: int | None,
    to_year: int | None,
) -> None:
    """Show computed-vs-submitted VAT with running cumulative totals."""
    from komptine.vat import reconciliation_summary

    conn = _get_conn(ctx)
    try:
        rows = reconciliation_summary(conn, year_from=from_year, year_to=to_year)
        if not rows:
            click.echo("No submissions found.")
            return
        header = (
            f"{'Period':<10} {'Submitted':>12} {'Computed':>12} {'Δ':>10}  "
            f"{'Cum.Sub':>12} {'Cum.Comp':>12} {'CumΔ':>10}"
        )
        click.echo(header)
        click.echo("-" * len(header))
        for r in rows:
            period = f"{r.year}-Q{r.period}"
            sub = f"{r.submitted_net:>12.2f}" if r.submitted_net is not None else f"{'—':>12}"
            delta = f"{r.period_delta:>10.2f}" if r.period_delta is not None else f"{'—':>10}"
            click.echo(
                f"{period:<10} {sub} {r.computed_net:>12.2f} "
                f"{delta}  {r.cumulative_submitted:>12.2f} "
                f"{r.cumulative_computed:>12.2f} {r.cumulative_delta:>10.2f}"
            )
    finally:
        conn.close()


@vat.command("reconcile")
@click.option("--period", "period_str", required=True, help="Period (e.g. 2025-Q1 or 2025-03).")
@click.pass_context
def vat_reconcile(ctx: click.Context, period_str: str) -> None:
    """Reconcile computed VAT vs filed submission."""
    from komptine.vat import reconcile

    year, period, period_type = _parse_period(period_str)
    conn = _get_conn(ctx)
    try:
        result = reconcile(conn, year, period, period_type)
        click.echo(f"VAT Reconciliation {year}-{period_type[0].upper()}{period}:")
        click.echo(f"{'Grid':>6}  {'Computed':>12}  {'Filed':>12}  {'Delta':>12}")
        for grid in sorted(result.computed.keys()):
            comp = result.computed[grid]
            filed = result.filed[grid]
            delta = result.deltas[grid]
            flag = " !" if abs(delta) > 0.01 else ""
            click.echo(f"  {grid:>4}  {comp:>12.2f}  {filed:>12.2f}  {delta:>12.2f}{flag}")
        if result.has_significant_deltas:
            click.echo("\n  ! = significant delta (> 0.01 EUR)")
    finally:
        conn.close()


def _parse_period(period_str: str) -> tuple[int, int, str]:
    """Parse a period string like '2025-Q1' or '2025-03'."""
    import re

    m = re.match(r"^(\d{4})-Q(\d)$", period_str, re.IGNORECASE)
    if m:
        return int(m.group(1)), int(m.group(2)), "quarter"
    m = re.match(r"^(\d{4})-(\d{1,2})$", period_str)
    if m:
        return int(m.group(1)), int(m.group(2)), "month"
    msg = f"Invalid period format: {period_str!r}. Use YYYY-QN or YYYY-MM."
    raise click.BadParameter(msg)


@main.group()
def fx() -> None:
    """Foreign exchange rate commands."""


@fx.command("set")
@click.argument("from_ccy")
@click.argument("to_ccy")
@click.argument("date")
@click.argument("rate")
@click.option("--source", default=None, help="Rate source (e.g. ECB, manual).")
@click.pass_context
def fx_set(
    ctx: click.Context, from_ccy: str, to_ccy: str, date: str, rate: str, source: str | None
) -> None:
    """Set an exchange rate."""
    from decimal import Decimal

    from komptine.fx import set_rate

    conn = _get_conn(ctx)
    try:
        result = set_rate(conn, from_ccy, to_ccy, date, Decimal(rate), source)
        click.echo(f"Rate set: 1 {result.from_currency} = {result.rate} {result.to_currency}")
    finally:
        conn.close()


@fx.command("list")
@click.option("--year", default=None, type=int, help="Filter by year.")
@click.pass_context
def fx_list(ctx: click.Context, year: int | None) -> None:
    """List exchange rates."""
    from komptine.fx import list_rates

    conn = _get_conn(ctx)
    try:
        rates = list_rates(conn, year)
        if not rates:
            click.echo("No exchange rates found.")
            return
        for r in rates:
            src = f" ({r.source})" if r.source else ""
            click.echo(f"  {r.rate_date}  1 {r.from_currency} = {r.rate} {r.to_currency}{src}")
    finally:
        conn.close()


@fx.command("import-ecb")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--currency",
    "currencies",
    multiple=True,
    help="Restrict the CSV import to these currencies (repeatable, e.g. --currency USD).",
)
@click.option(
    "--since",
    default=None,
    help="Restrict the CSV import to observations on/after this date (YYYY-MM-DD). "
    "The full file reaches back to 1999; the books need nothing before the first exercise.",
)
@click.pass_context
def fx_import_ecb(
    ctx: click.Context, path: str, currencies: tuple[str, ...], since: str | None
) -> None:
    """Import an ECB daily FX history: SDMX-ML (data/usd.xml) or eurofxref-hist.csv.

    Format auto-detected. ECB quotes are CURRENCY per 1 EUR; they are inverted
    into the stored from_currency->EUR convention. Existing rows for the same
    day are updated. The CSV carries EVERY ECB currency in one file — scope it
    with --currency/--since rather than importing 27 years of every currency.
    """
    from komptine.fx import import_ecb_csv, import_ecb_sdmx

    with open(path, "rb") as fh:
        head = fh.read(64)
    is_csv = head.startswith(b"Date,")
    if not is_csv and (currencies or since):
        raise click.UsageError("--currency/--since apply to the eurofxref-hist.csv format only")
    conn = _get_conn(ctx)
    try:
        if is_csv:
            stats = import_ecb_csv(
                conn,
                path,
                currencies={c.upper() for c in currencies} or None,
                since=since,
            )
        else:
            stats = import_ecb_sdmx(conn, path)
        click.echo(
            f"Imported {stats['rows']} daily rate(s) for {', '.join(stats['currencies'])} "
            f"({stats['first']} .. {stats['last']})."
        )
        if stats["closed_year_rows"]:
            click.echo(
                f"Left out {stats['closed_year_rows']} rate(s) dated in or before a closed "
                "or filed year: such a year keeps the rates its figures were computed with."
            )
    finally:
        conn.close()


@fx.command("set-yearly")
@click.option("--year", required=True, type=int)
@click.option("--eur-usd", required=True, type=str, help="EUR/USD rate (1 EUR = X USD).")
@click.option("--btc-usd", default=None, type=str, help="BTC/USD rate (1 BTC = X USD).")
@click.option("--source", default="manual")
@click.pass_context
def fx_set_yearly(
    ctx: click.Context,
    year: int,
    eur_usd: str,
    btc_usd: str | None,
    source: str,
) -> None:
    """Set year-end FX rates for EUR/USD and optionally BTC/USD.

    Stores both the source-of-truth rates and the derived X→EUR rates so
    revaluation is a single multiplication.
    """
    from decimal import Decimal

    from komptine.fx import set_yearly_reporting_rates

    conn = _get_conn(ctx)
    try:
        set_yearly_reporting_rates(
            conn,
            year,
            Decimal(eur_usd),
            Decimal(btc_usd) if btc_usd else None,
            source=source,
        )
        click.echo(f"Year-end rates stored for {year}.")
    finally:
        conn.close()


@fx.command("seed")
@click.pass_context
def fx_seed(ctx: click.Context) -> None:
    """Seed the year-end EUR/USD reference rates of the ECB that komptine ships."""
    from komptine.fx import ECB_YEAR_END_EUR_USD, seed_known_year_end_rates

    conn = _get_conn(ctx)
    try:
        n = seed_known_year_end_rates(conn)
        click.echo(
            f"Seeded year-end rates for {n} year(s) of "
            f"{min(ECB_YEAR_END_EUR_USD)}–{max(ECB_YEAR_END_EUR_USD)}: a year whose rates "
            "the company holds, or a closed one, is left as it is."
        )
    finally:
        conn.close()


@main.group()
def export() -> None:
    """Data export commands."""


@export.command("workbook")
@click.option("--year", required=True, type=int, help="Fiscal year to export.")
@click.option("--output", required=True, type=click.Path(), help="Output .xlsx path.")
@click.pass_context
def export_workbook(ctx: click.Context, year: int, output: str) -> None:
    """Export a comprehensive multi-sheet Excel workbook for the given year.

    Sheets: Summary, Trial Balance, P&L, Balance Sheet, Journal, Documents,
    Bank, Allocations, Fixed Assets, Depreciation Schedule, VAT Reconciliation,
    VAT Submissions, Rules, Accounts, Entry Deletions, Unmatched.
    """
    from komptine.excel import write_workbook_xlsx

    conn = _get_conn(ctx)
    try:
        company = ""
        try:
            row = conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()
            company = row["value"] if row else ""
        except Exception:
            pass
        counts = write_workbook_xlsx(conn, Path(output), year, company_name=company)
        click.echo(f"Workbook written to {output}")
        for sheet, n in counts.items():
            click.echo(f"  {sheet:<25s} {n} rows")
    finally:
        conn.close()


def _iter_table_rows(conn, table: str, batch: int = 5000):
    """Yield a table's rows in rowid-keyset batches.

    A single whole-table SELECT breaks the libsql transport once a table is
    large enough (a full ECB daily history puts exchange_rates at ~222k rows), so the export
    walks the rowid instead.  Yields (rowid, row) with the rowid stripped from the row's own
    columns by the caller.
    """
    last = 0
    while True:
        rows = conn.execute(
            f"SELECT rowid AS _rid, * FROM {table} "  # noqa: S608
            "WHERE rowid > ? ORDER BY rowid LIMIT ?",
            (last, batch),
        ).fetchall()
        if not rows:
            return
        yield from rows
        last = rows[-1]["_rid"]


@export.command("csv")
@click.option("--output", required=True, type=click.Path(), help="Output directory.")
@click.pass_context
def export_csv(ctx: click.Context, output: str) -> None:
    """Export all tables as CSV files."""
    import csv as csv_mod

    output_dir = Path(output)
    output_dir.mkdir(parents=True, exist_ok=True)

    conn = _get_conn(ctx)
    try:
        tables = [
            "accounts",
            "bank_transactions",
            "documents",
            "document_vat_lines",
            "journal_entries",
            "journal_entry_lines",
            "allocations",
            "exchange_rates",
            "vat_submissions",
            "counterparty_rules",
        ]
        for table in tables:
            filepath = output_dir / f"{table}.csv"
            count = 0
            writer = None
            fh = None
            cols: list[str] = []
            try:
                for row in _iter_table_rows(conn, table):
                    if writer is None:
                        # sqlite3.Row iterates values, not keys — .keys() is the API.
                        cols = [k for k in row.keys() if k != "_rid"]  # noqa: SIM118
                        fh = open(  # noqa: SIM115 — opened lazily, closed in finally
                            filepath, "w", newline="", encoding="utf-8"
                        )
                        writer = csv_mod.writer(fh)
                        writer.writerow(cols)
                    writer.writerow(row[k] for k in cols)
                    count += 1
            finally:
                if fh is not None:
                    fh.close()
            if count:
                click.echo(f"  {table}: {count} rows → {filepath}")
    finally:
        conn.close()


@export.command("saft")
@click.option("--year", required=True, type=int, help="Fiscal year to export.")
@click.option("--output", required=True, type=click.Path(), help="Output .xml path.")
@click.pass_context
def export_saft(ctx: click.Context, year: int, output: str) -> None:
    """Export an OECD SAF-T 2.00 audit file (XML) for the given fiscal year."""
    from komptine.saft import write_saft_xml

    conn = _get_conn(ctx)
    try:
        res = write_saft_xml(conn, Path(output), year)
        click.echo(f"SAF-T written to {output}")
        click.echo(
            f"  {res.accounts} accounts, {res.customers} customers, {res.suppliers} suppliers, "
            f"{res.transactions} transactions, {res.lines} lines ({res.fx_lines} FX)"
        )
        click.echo(f"  TotalDebit={res.total_debit:.2f} TotalCredit={res.total_credit:.2f} EUR")
        for w in res.warnings:
            click.echo(f"  warning: {w}")
    finally:
        conn.close()


@export.command("fiches")
@click.option("--year", required=True, type=int, help="Income year (année de revenus).")
@click.option("--output", type=click.Path(), default=None, help="Output Belcotax .xml path.")
@click.option(
    "--reconcile-only",
    is_flag=True,
    help="Print the candidate/reconciliation report only; write no XML.",
)
@click.option(
    "--filed-xml",
    type=click.Path(exists=True),
    default=None,
    help="Previously filed Belcotax XML to reconcile against (per-beneficiary diff).",
)
@click.option(
    "--allow-filed",
    is_flag=True,
    help="Emit the deposit XML even though the income year is already marked "
    "filed (deliberate corrective re-emission only).",
)
@click.pass_context
def export_fiches(
    ctx: click.Context,
    year: int,
    output: str | None,
    reconcile_only: bool,
    filed_xml: str | None,
    allow_filed: bool,
) -> None:
    """Export the 281.50 fee-fiches / 325.50 relevé (Belcotax XML).

    Cash-paid basis from komptine's own bank data (art. 57 CIR92), excluding VAT,
    payment-date FX, the exemption of a payment linked to an EEA payee's invoice,
    EUR 250 de-minimis. With --reconcile-only the
    full candidate report (declarable / dispensed / below-threshold /
    unresolved) is printed and nothing is written. The Belcotax XML carries
    beneficiary PII — the API twins (GET /export/fiches.xml and
    /export/releve-325-50.xlsx) are refused to the fiscaliste role.
    """
    from komptine.fiches import compute_fiches, parse_belcotax_xml, write_fiches_xml

    conn = _get_conn(ctx)
    try:
        filed = parse_belcotax_xml(filed_xml) if filed_xml else None
        if reconcile_only:
            res = compute_fiches(conn, year, filed_fiches=filed)
        else:
            if not output:
                raise click.UsageError("--output is required unless --reconcile-only is set")
            res = write_fiches_xml(conn, Path(output), year, allow_filed=allow_filed)
            if filed is not None:
                from komptine.fiches import _reconcile_with_filed

                res.reconciliation = _reconcile_with_filed(res, filed)
            click.echo(f"Belcotax 281.50 XML written to {output}")

        def _fiche_line(f) -> str:
            fx = f"fx={f.fx_method}" if f.fx_method != "eur_only" else "EUR"
            return (
                f"    {f.name:<40s} {f.amount_eur:>14,.2f} EUR  {f.code}  "
                f"[{', '.join(f.accounts)}] {f.payments} payment(s), {fx}"
            )

        click.echo(f"Fiches ({len(res.fiches)}):")
        for f in res.fiches:
            click.echo(_fiche_line(f))
        if res.unresolved:
            click.echo(f"Unresolved candidates ({len(res.unresolved)}):")
            for f in res.unresolved:
                click.echo(_fiche_line(f))
                for issue in f.issues:
                    click.echo(f"        ! {issue}")
        if res.dispensed:
            click.echo(f"Dispensed (art. 57 al. 3) ({len(res.dispensed)}):")
            for dsp in res.dispensed:
                click.echo(f"    {dsp.name:<40s} {dsp.amount_eur:>14,.2f} EUR  {dsp.reason}")
        if res.below_threshold:
            click.echo(f"Below EUR 250 de-minimis ({len(res.below_threshold)}):")
            for bt in res.below_threshold:
                click.echo(f"    {bt.name:<40s} {bt.amount_eur:>14,.2f} EUR  {bt.reason}")
        click.echo(f"Total declarable: {res.total_eur:,.2f} EUR (convention {res.code_convention})")
        if res.reconciliation:
            click.echo("Reconciliation vs filed:")
            for row in res.reconciliation:
                filed_s = f"{row.filed_eur:>14,.2f}" if row.filed_eur is not None else " " * 14
                komptine_s = (
                    f"{row.komptine_eur:>14,.2f}" if row.komptine_eur is not None else " " * 14
                )
                delta_s = f"{row.delta_eur:>+14,.2f}" if row.delta_eur is not None else " " * 14
                click.echo(
                    f"    {row.name:<40s} filed {filed_s}  {display_name()} {komptine_s}  "
                    f"d {delta_s}  {row.komptine_status} {row.note}"
                )
        for w in res.warnings:
            click.echo(f"  warning: {w}")
    finally:
        conn.close()


@export.command("form-275u")
@click.option("--year", type=int, required=True, help="Income year (exercice comptable).")
@click.option("--output", required=True, help="Destination path (.pdf or .xlsx).")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["pdf", "xlsx"]),
    default="pdf",
    show_default=True,
    help="pdf = the form itself (refuses an undecided "
    "exercise); xlsx = the working spreadsheet (never refuses).",
)
@click.option(
    "--force",
    is_flag=True,
    help="Emit a DRAFT despite unresolved points, "
    "with them printed on the form. Never for a deposit. PDF only.",
)
@click.option(
    "--base-url",
    default=None,
    help="Dashboard URL (e.g. https://compta.example.com) "
    "— links each annex asset to its pièce. Omitted, the annex has no links.",
)
@click.pass_context
def export_form_275u(
    ctx: click.Context, year: int, output: str, fmt: str, force: bool, base_url: str | None
) -> None:
    """Export the Relevé 275 U (déduction pour investissement).

    The PDF refuses while the exercise still rests on an undecided question —
    an art. 75, 3° verdict left at 'a_verifier', an unrecorded petite-société
    condition, an unclassified acquisition. Use --force for an adviser draft.

    ``--format xlsx`` never refuses: a spreadsheet is a working document, and
    a blocked exercise is exactly when its figures need reading. The blockers
    are stamped on row 1 of every sheet instead.
    """
    from komptine.exceptions import ValidationError
    from komptine.form275f import company_275f_info
    from komptine.form275u import compute_275u, write_form275u_pdf_file

    conn = _corporate_conn(ctx)
    try:
        if fmt == "xlsx":
            if force:
                raise click.ClickException(
                    "--force is meaningless for --format xlsx: the spreadsheet never "
                    "refuses, it stamps the unresolved points on every sheet."
                )
            from komptine.excel import write_form275u_xlsx

            result = compute_275u(conn, year)
            write_form275u_xlsx(
                result, Path(output), company=company_275f_info(conn), base_url=base_url
            )
        else:
            result = write_form275u_pdf_file(
                conn, Path(output), year, base_url=base_url, force=force
            )
    except ValidationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    click.echo(f"Relevé 275 U (EI {result.assessment_year}) written to {output}")
    click.echo(
        f"  8310 {result.codes['8310']} · 8330 {result.codes['8330']} · "
        f"8340 {result.codes['8340']} · 1437.1 {result.codes['1437.1']} · "
        f"8370 {result.codes['8370']}"
    )
    if result.blockers:
        click.echo("  ⚠ PROJET — points non résolus :")
        for blocker in result.blockers:
            click.echo(f"    - {blocker}")


@export.command("form-275f")
@click.option("--year", required=True, type=int, help="Income year (année de revenus).")
@click.option("--output", required=True, type=click.Path(), help="Output .pdf path.")
@click.pass_context
def export_form_275f(ctx: click.Context, year: int, output: str) -> None:
    """Export the official Relevé 275F (page 1) PDF for the given income year.

    Declaration of the payments to listed tax-haven jurisdictions, due when their
    total reaches €100,000 (art. 307 §1/2 + 198 §1 10° CIR92), one row per payment. Refuses
    to emit an incomplete form: an empty declaration or a declarable beneficiary
    missing its (mandatory) address raises. Per-payment nature comes from the
    ``payment_natures`` section of ``form_275f_data``.
    """
    from komptine.form275f import compute_275f, write_form275f_pdf_file

    conn = _corporate_conn(ctx)
    try:
        result = compute_275f(conn, year)
        write_form275f_pdf_file(conn, Path(output), year)
        rows = sum(len(ln.payments) for ln in result.declarable)
        click.echo(f"Relevé 275F PDF written to {output}")
        click.echo(
            f"  {len(result.declarable)} beneficiary(ies), {rows} payment row(s), "
            f"total {result.total_declarable_eur:,.2f} EUR"
        )
        for w in result.warnings:
            click.echo(f"  warning: {w}")
    finally:
        conn.close()


@export.command("biztax-pdf")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option("--output", required=True, type=click.Path(), help="Output .pdf path.")
@click.pass_context
def export_biztax_pdf(ctx: click.Context, year: int, output: str) -> None:
    """Export the ISoc computation as a French PDF for the tax administration.

    One document per fiscal exercise: the cadres and figures of the return. The
    dashboard's working notes (badges, recorded legal bases, warnings, the
    enrolled-tax register) are not part of it (see ``komptine.biztax_pdf``).
    Refuses to emit when the company identity is incomplete, the Cadre I <-> P&L
    cross-check fails, or corporate tax is due with no art. 218 rate recorded.
    A stub year inside a merged long first exercise errors, pointing at the
    exercise end year.
    """
    from komptine.biztax_pdf import write_biztax_pdf_file

    conn = _corporate_conn(ctx)
    try:
        write_biztax_pdf_file(conn, Path(output), year)
        click.echo(f"Détail du calcul ISoc {year} (ex. imp. {year + 1}) written to {output}")
    finally:
        conn.close()


@export.command("biztax-fill-sheet")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@click.pass_context
def export_biztax_fill_sheet(ctx: click.Context, year: int, as_json: bool) -> None:
    """Print the ISoc return on the official 275.1.A / 275U codes, ready to type.

    komptine has no XBRL export: the return is typed on the BizTax website, and
    this says what goes in each code, amounts in the website's format
    (1234,56). Lines marked « = » are totals BizTax computes itself. A stub
    year inside a merged long first exercise errors, pointing at the end year.
    """
    import json

    from komptine.biztax_fillsheet import (
        compute_fill_sheet,
        fill_sheet_text,
        linked_company_connection,
    )

    conn = _corporate_conn(ctx)
    try:
        with linked_company_connection(conn, year) as linked_conn:
            sheet = compute_fill_sheet(conn, year, linked_conn=linked_conn)
        if as_json:
            click.echo(json.dumps(sheet.as_dict(), ensure_ascii=False, indent=2))
        else:
            click.echo(fill_sheet_text(sheet), nl=False)
    finally:
        conn.close()


@main.group()
def bnb() -> None:
    """BNB annual-accounts (iXBRL) filing helpers."""


@bnb.command("status")
@click.option("--year", required=True, type=int, help="Fiscal year.")
@click.option(
    "--schema",
    type=click.Choice(["micro", "abridged"]),
    default="abridged",
    help="BNB schema (default: abridged).",
)
@click.option("--fy-start", default=None, help="First-fiscal-year start (YYYY-MM-DD).")
@click.pass_context
def bnb_status(ctx: click.Context, year: int, schema: str, fy_start: str | None) -> None:
    """Report BNB filing-identity completeness for the year.

    Prints whether the year is ready to generate a valid iXBRL and, if not, the
    list of missing identification / director / prior-figure fields.
    """
    from komptine.bnb import bnb_identification_status

    conn = _corporate_conn(ctx)
    try:
        legal_form = _bnb_legal_form(conn)
        try:
            status = bnb_identification_status(
                conn, year, schema=schema, legal_form=legal_form, fy_start=fy_start
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        if status.no_deposit is not None:
            click.echo(
                f"Annual accounts {year}: no deposit due (art. 3:9,"
                f" {status.no_deposit['limb']} CSA) — recorded by"
                f" {status.no_deposit['recorded_by']}. What follows is what a voluntary"
                " deposit would need."
            )
        if status.is_complete:
            click.echo(f"BNB {year}: COMPLETE — prêt à générer l'iXBRL.")
        else:
            click.echo(f"BNB {year}: INCOMPLETE — {len(status.missing)} champ(s) manquant(s):")
            for m in status.missing:
                click.echo(f"    ! {m}")
        for w in status.warnings:
            click.echo(f"    warning: {w}")
        if not status.company_info_ok:
            click.echo("    (company_info incomplet — à corriger une seule fois, globalement)")
    finally:
        conn.close()


@bnb.command("prepare")
@click.option("--year", required=True, type=int, help="Fiscal year.")
@click.option(
    "--schema",
    type=click.Choice(["micro", "abridged"]),
    default="abridged",
    help="BNB schema (default: abridged).",
)
@click.option("--fy-start", default=None, help="First-fiscal-year start (YYYY-MM-DD).")
@click.option("--username", required=True, help="Who prepares the year (audited).")
@click.pass_context
def bnb_prepare(
    ctx: click.Context, year: int, schema: str, fy_start: str | None, username: str
) -> None:
    """One-command per-year setup: carry identity forward + derive prior figures.

    Seeds the carried identification + directors into the year, derives the
    prior_override from N-1, then prints the remaining gaps (typically just the
    annual AG approval date).
    """
    from komptine.bnb import bnb_identification_status, ensure_prior_override
    from komptine.bnb_identity import seed_identification_from_prior
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        legal_form = _bnb_legal_form(conn)
        try:
            seeded = seed_identification_from_prior(conn, year, username=username)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        try:
            prior = ensure_prior_override(
                conn, year, schema=schema, legal_form=legal_form, fy_start=fy_start
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()

        for label, action in seeded.items():
            if action == "copied":
                click.echo(f"carried {label} from a prior year")
            elif action == "already_present":
                click.echo(f"{label}: already present for {year}")
            else:
                click.echo(f"{label}: nothing to carry (no prior year data)")
        if prior["action"] == "derived":
            click.echo(f"prior_override derived from {year - 1}")
        elif prior["action"] == "already_present":
            click.echo(f"prior_override: already present for {year}")
        else:
            click.echo("prior_override: not required (first fiscal year)")
        for w in prior["warnings"]:
            click.echo(f"  warning: {w}")

        status = bnb_identification_status(
            conn, year, schema=schema, legal_form=legal_form, fy_start=fy_start
        )
        if status.is_complete:
            click.echo(f"STATUS: COMPLETE — {year} prêt à générer l'iXBRL.")
        else:
            click.echo(f"STILL MISSING ({len(status.missing)}):")
            for m in status.missing:
                click.echo(f"    ! {m}")
        for w in status.warnings:
            click.echo(f"    warning: {w}")
    finally:
        conn.close()


@bnb.command("import-prior")
@click.argument("xbrl_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--username", required=True, help="Who is importing (audited).")
@click.option(
    "--replace",
    is_flag=True,
    help="Replace what an earlier import recorded: the result is this filing's alone.",
)
@click.option("--dry-run", is_flag=True, help="Run every check and show the plan; write nothing.")
@click.pass_context
def bnb_import_prior(
    ctx: click.Context, xbrl_file: str, username: str, replace: bool, dry_run: bool
) -> None:
    """Import last year's annual accounts as filed (current CBSO XBRL format).

    For a filing of exercise Y: the comparatives of Y+1 (prior_override: every column
    the Y+1 deposit prints again as N-1) and Y's identification, directors and annex
    texts, which Y+1 inherits. Refused when the filing belongs to another enterprise
    or legal form, when its balance sheet was not read whole, when Y or Y+1 is
    BNB-filed in komptine, or when a section is already recorded (--replace). Facts
    komptine cannot place are listed, never silently dropped.
    """
    from komptine.bnb_import import import_prior_xbrl
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        try:
            result = import_prior_xbrl(
                conn, xbrl_file, username=username, replace=replace, dry_run=dry_run
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        filed = result.filed
        click.echo(
            f"{filed.source}: enterprise {filed.enterprise_number}, exercise"
            f" {filed.period_start or '?'} → {filed.period_end}, {filed.schema} model"
            f" ({filed.legal_form})"
        )
        for section, label in (
            ("assets", "assets"),
            ("passiva", "liabilities"),
            ("pnl", "income statement"),
            ("approp", "appropriation"),
        ):
            column = filed.column(section)
            click.echo(f"  {label}: {len(column)} rubric(s)")
        texts = ", ".join(sorted(filed.texts)) or "none"
        click.echo(
            f"  identification: {', '.join(sorted(filed.identification)) or 'none'};"
            f" {len(filed.directors)} director(s); texts: {texts}"
        )
        for fact in filed.unmatched:
            click.echo(f"  ! not read: {fact}")
        for note in result.notes:
            click.echo(f"  note: {note}")
        if dry_run:
            click.echo(f"Dry run — would record: {', '.join(result.sections)}")
            if result.existing:
                click.echo(
                    f"  already recorded: {', '.join(result.existing)}"
                    + ("" if replace else " (refused without --replace)")
                )
            if result.removed:
                click.echo(f"  would remove (not in this filing): {', '.join(result.removed)}")
            return
        conn.commit()
        click.echo(f"Recorded: {', '.join(result.sections)}")
        if result.removed:
            click.echo(f"Removed (not in this filing): {', '.join(result.removed)}")
        click.echo(
            f"Comparatives of {result.comparatives_year} set. Next: komptine opening draft"
            f" {xbrl_file} --output <file>.csv"
        )
    finally:
        conn.close()


@bnb.group("identity")
def bnb_identity() -> None:
    """The yearly identification of the annual accounts (legal form, office, court, dates)."""


@bnb_identity.command("show")
@click.option("--year", required=True, type=int, help="Exercise (the year it ends in).")
@click.pass_context
def bnb_identity_show(ctx: click.Context, year: int) -> None:
    """Show the year's identification and where it comes from."""
    from komptine.bnb import REQUIRED_IDENTIFICATION_FIELDS, legal_form_label
    from komptine.bnb_identity import (
        IDENTIFICATION_FIELDS,
        carried_identification,
        identification_source,
    )
    from komptine.company import enterprise_number_of, load_company

    conn = _corporate_conn(ctx)
    try:
        data = carried_identification(conn, year)
        source = identification_source(conn, year)
        settings = load_company(conn)
    finally:
        conn.close()
    click.echo(
        f"  {'name':<18} {settings['name'] or '—'}  (company settings: komptine company set)"
    )
    click.echo(f"  {'enterprise_number':<18} {enterprise_number_of(settings) or '—'}")
    if source is None:
        click.echo(f"BNB {year}: no identification recorded yet.")
    elif source != year:
        click.echo(f"BNB {year}: inherited from {source} (the approval date is never inherited).")
    for field in IDENTIFICATION_FIELDS:
        value = data.get(field)
        if field == "legal_form" and value:
            value = f"{value} ({legal_form_label(value, 'fr')} / {legal_form_label(value, 'nl')})"
        click.echo(f"  {field:<18} {value or '—'}")
    missing = [f for f in REQUIRED_IDENTIFICATION_FIELDS if not data.get(f)]
    if missing:
        click.echo(f"  ! still needed for the filing: {', '.join(missing)}")


@bnb_identity.command("set")
@click.option("--year", required=True, type=int, help="Exercise (the year it ends in).")
@click.option(
    "--legal-form",
    default=None,
    help="SA/NV, SRL/BV, SC/CV, SNC/VOF, SComm/CommV or SE (abbreviation or full name).",
)
@click.option("--street", default=None)
@click.option("--street-number", default=None)
@click.option("--postal-code", default=None)
@click.option("--city", default=None)
@click.option("--country", default=None, help="ISO code, e.g. BE.")
@click.option("--court", default=None, help="Enterprise court, as '<court>, division <division>'.")
@click.option("--deposit-date", default=None, help="Date of the last deed filed (YYYY-MM-DD).")
@click.option(
    "--approval-date",
    default=None,
    help="General meeting's approval (YYYY-MM-DD), after the exercise end.",
)
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def bnb_identity_set(ctx: click.Context, year: int, username: str, **options: str | None) -> None:
    """Record identification fields for the year; the others keep their inherited value.

    The company's name and enterprise number are its settings (komptine company set).
    """
    from komptine.bnb_identity import update_identification
    from komptine.exceptions import KomptineError

    changes = {key: value for key, value in options.items() if value is not None}
    conn = _corporate_conn(ctx)
    try:
        try:
            data = update_identification(conn, year, changes, username=username)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    recorded = ", ".join(f"{field} = {data[field]}" for field in sorted(changes))
    click.echo(f"BNB {year}: identification recorded ({recorded}).")


@bnb.group("directors")
def bnb_directors() -> None:
    """The directors listed in the annual accounts (natural persons)."""


@bnb_directors.command("list")
@click.option("--year", required=True, type=int)
@click.pass_context
def bnb_directors_list(ctx: click.Context, year: int) -> None:
    """List the year's directors (its own list, or the one it inherits)."""
    from komptine.bnb_identity import directors

    conn = _corporate_conn(ctx)
    try:
        rows = directors(conn, year)
    finally:
        conn.close()
    if not rows:
        click.echo(f"BNB {year}: no director recorded.")
    for d in rows:
        address = " ".join(
            d.get(k, "") for k in ("street", "street_number", "postal_code", "city", "country")
        )
        mandate = f" ({d.get('start', '…')} → {d.get('end', '…')})" if d.get("start") else ""
        click.echo(
            f"  {d.get('first_name', '')} {d.get('last_name', '')} — "
            f"{d.get('function', '?')}{mandate} — {' '.join(address.split())}"
        )


@bnb_directors.command("add")
@click.option("--year", required=True, type=int)
@click.option("--first-name", required=True)
@click.option("--last-name", required=True)
@click.option(
    "--function",
    default=None,
    help="bestuurder (administrateur), zaakvoerder (gérant), gedelegeerd_bestuurder, voorzitter.",
)
@click.option(
    "--start", default=None, help="Start of the mandate (YYYY-MM-DD); it must cover the year."
)
@click.option("--end", default=None, help="End of the mandate (YYYY-MM-DD).")
@click.option("--street", required=True)
@click.option("--street-number", required=True)
@click.option("--postal-code", required=True)
@click.option("--city", default=None)
@click.option("--country", required=True, help="ISO code, e.g. BE.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def bnb_directors_add(ctx: click.Context, year: int, username: str, **fields: str | None) -> None:
    """Add a director to the year's list."""
    from komptine.bnb_identity import add_director
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        try:
            add_director(conn, year, dict(fields), username=username)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    click.echo(f"BNB {year}: director {fields['first_name']} {fields['last_name']} added.")


@bnb_directors.command("remove")
@click.option("--year", required=True, type=int)
@click.option("--first-name", required=True)
@click.option("--last-name", required=True)
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def bnb_directors_remove(
    ctx: click.Context, year: int, first_name: str, last_name: str, username: str
) -> None:
    """Remove a director from the year's list."""
    from komptine.bnb_identity import remove_director
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        try:
            remove_director(conn, year, first_name, last_name, username=username)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    click.echo(f"BNB {year}: director {first_name} {last_name} removed.")


@bnb.command("set-text")
@click.option("--year", required=True, type=int)
@click.option(
    "--section",
    required=True,
    type=click.Choice(["valuation", "other_info"]),
    help="valuation = the valuation rules (mandatory); other_info = other information.",
)
@click.option("--file", "text_file", default=None, type=click.Path(exists=True, dir_okay=False))
@click.option("--clear", is_flag=True, help="Remove the recorded text (audited).")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def bnb_set_text(
    ctx: click.Context,
    year: int,
    section: str,
    text_file: str | None,
    clear: bool,
    username: str,
) -> None:
    """Record an annex text of the annual accounts from a UTF-8 text file, or --clear it."""
    from komptine.bnb_identity import clear_annex_text, set_annex_text
    from komptine.exceptions import KomptineError

    if clear == (text_file is not None):
        raise click.ClickException("give either --file or --clear")
    text = None if clear else Path(text_file).read_text(encoding="utf-8")
    conn = _corporate_conn(ctx)
    try:
        try:
            if text is None:
                clear_annex_text(conn, year, section, username=username)
            else:
                set_annex_text(conn, year, section, text, username=username)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    if text is None:
        click.echo(f"BNB {year}: {section} cleared.")
    else:
        click.echo(f"BNB {year}: {section} recorded ({len(text.strip())} characters).")


@bnb.command("set-debt-maturity")
@click.option("--year", required=True, type=int, help="Balance-sheet year (exercise END year).")
@click.option(
    "--within-one-year",
    default="0",
    show_default=True,
    help="Part of the > 1-year debts falling due within the year (rubric 42, booked on 42x).",
)
@click.option(
    "--one-to-five",
    required=True,
    help="Rubric 17 with a remaining maturity of more than 1 but at most 5 years (8912).",
)
@click.option(
    "--over-five",
    default="0",
    show_default=True,
    help="Rubric 17 with a remaining maturity of more than 5 years (8913).",
)
@click.option(
    "--current-accounts-reassessed",
    is_flag=True,
    help="Confirm the <= 1-year classification of the current accounts was reassessed.",
)
@click.option(
    "--basis",
    required=True,
    help="The written terms behind each debt's maturity, or the statement that none exist.",
)
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def bnb_set_debt_maturity(
    ctx: click.Context,
    year: int,
    within_one_year: str,
    one_to_five: str,
    over_five: str,
    current_accounts_reassessed: bool,
    basis: str,
    username: str,
) -> None:
    """Record the year-end debt-maturity reassessment.

    The balance sheet splits debts by remaining maturity at 31/12; komptine holds
    no loan terms, so the split is a recorded decision. It is checked against
    the books: --one-to-five + --over-five must equal rubric 17 and
    --within-one-year must equal rubric 42 (book the 17x → 42x reclassification
    first). Required before the year's XBRL can be exported.
    """
    from komptine.bnb import save_debt_maturity

    conn = _corporate_conn(ctx)
    try:
        decision = save_debt_maturity(
            conn,
            year,
            within_one_year=within_one_year,
            one_to_five_years=one_to_five,
            over_five_years=over_five,
            current_accounts_reassessed=current_accounts_reassessed,
            basis=basis,
            username=username,
        )
        conn.commit()
        click.echo(
            f"BNB {year}: debt maturity recorded — 42 = {decision.within_one_year}, "
            f"1–5 ans = {decision.one_to_five_years}, > 5 ans = {decision.over_five_years}"
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@bnb.command("set-no-deposit")
@click.option("--year", required=True, type=int, help="Exercise (the year it ends in).")
@click.option(
    "--ground",
    required=True,
    type=click.Choice(["small", "natural-persons"]),
    help="'small': a small company (art. 3:9, 1° CSA, the size test of art. 1:24);"
    " 'natural-persons': every partner with unlimited liability is a natural person"
    " (art. 3:9, 2° CSA).",
)
@click.option(
    "--basis",
    required=True,
    help="What it rests on: the size figures, or who the partners with unlimited liability are.",
)
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def bnb_set_no_deposit(
    ctx: click.Context, year: int, ground: str, basis: str, username: str
) -> None:
    """Record that an SNC/VOF or SComm/CommV owes no deposit of the year's annual accounts.

    Art. 3:9 CSA: the deposit with the National Bank does not apply to a small
    SNC/VOF or SComm/CommV, nor to one whose partners with unlimited liability are
    all natural persons. The accounts are still drawn up and approved by the
    partners (art. 3:1 CSA): stage 1 of the year end then records that approval
    instead of a deposit, and nothing asks for the XBRL export. For a company
    recorded as an SNC/VOF or SComm/CommV only (komptine company set --legal-form).
    """
    from komptine.bnb import save_no_deposit
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        decision = save_no_deposit(
            conn, year, ground=ground.replace("-", "_"), basis=basis, username=username
        )
        conn.commit()
        click.echo(
            f"Annual accounts {year}: no deposit due (art. 3:9, {decision.limb} CSA) recorded."
            " The partners approve them; record the date once they have: komptine bnb identity"
            f" set --year {year} --approval-date YYYY-MM-DD --username {username}"
        )
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@bnb.command("clear-no-deposit")
@click.option("--year", required=True, type=int)
@click.option("--reason", required=True)
@click.option("--username", required=True)
@click.pass_context
def bnb_clear_no_deposit(ctx: click.Context, year: int, reason: str, username: str) -> None:
    """Drop the recorded « no deposit due » decision (back to « not answered »), audited."""
    from komptine.bnb import clear_no_deposit
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        clear_no_deposit(conn, year, username=username, reason=reason)
        conn.commit()
        click.echo(f"Annual accounts {year}: « no deposit due » decision cleared.")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@bnb.command("clear-debt-maturity")
@click.option("--year", required=True, type=int)
@click.option("--reason", required=True)
@click.option("--username", required=True)
@click.pass_context
def bnb_clear_debt_maturity(ctx: click.Context, year: int, reason: str, username: str) -> None:
    """Drop the recorded debt-maturity decision (back to « not answered »), audited."""
    from komptine.bnb import clear_debt_maturity
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        clear_debt_maturity(conn, year, username=username, reason=reason)
        conn.commit()
        click.echo(f"BNB {year}: debt-maturity decision cleared.")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@bnb.command("set-turnover-disclosure")
@click.option("--year", required=True, type=int, help="Fiscal year.")
@click.option(
    "--disclose/--no-disclose",
    "disclose",
    default=None,
    help="Disclose turnover (70) + cost of sales (60/61) separately, or fold them "
    "into the confidential gross margin (9900, the default).",
)
@click.option("--clear", "clear", is_flag=True, help="Remove the override (back to fold).")
@click.pass_context
def bnb_set_turnover_disclosure(
    ctx: click.Context, year: int, disclose: bool | None, clear: bool
) -> None:
    """Choose whether the income statement discloses turnover or folds it.

    Micro (m07) and abridged (VKT) filers may either keep turnover confidential
    inside the gross margin (rubric 9900) — komptine's default — or disclose the
    turnover (70) and cost-of-sales (60/61) rubrics, as some deposited micro
    accounts do. This is a per-filing editorial choice; the setting is
    filed-lock-exempt so a deposited year can be made to reproduce exactly.
    """
    from komptine.bnb import clear_pnl_disclosure, load_pnl_disclosure, save_pnl_disclosure

    conn = _corporate_conn(ctx)
    try:
        if clear:
            clear_pnl_disclosure(conn, year)
            conn.commit()
            click.echo(f"BNB {year}: turnover-disclosure override cleared (folds into 9900).")
            return
        if disclose is None:
            click.echo(f"BNB {year}: disclose_turnover = {load_pnl_disclosure(conn, year)}")
            return
        save_pnl_disclosure(conn, year, disclose)
        conn.commit()
        state = "DISCLOSED (70 + 60/61 emitted)" if disclose else "FOLDED into 9900"
        click.echo(f"BNB {year}: turnover {state}.")
    finally:
        conn.close()


def _bnb_legal_form(conn) -> str:
    """Legal form from company_info: 'kap' (SA/NV) or 'app' (SRL/BV). Default kap."""
    try:
        row = conn.execute("SELECT value FROM company_info WHERE key = 'legal_form'").fetchone()
    except Exception:
        return "kap"
    if row and row["value"] in ("kap", "app"):
        return row["value"]
    return "kap"


# --- audit command ---


@main.command("audit")
@click.pass_context
def audit_check(ctx: click.Context) -> None:
    """Run consistency checks on the database."""
    from komptine.audit import run_audit

    conn = _get_conn(ctx)
    try:
        result = run_audit(conn)
        for check in result.checks:
            status = "PASS" if check.passed else check.severity.upper()
            click.echo(f"  [{status:7}] {check.name}: {check.details}")
        if result.passed:
            click.echo("\nAll checks passed.")
        else:
            err_count = len(result.errors)
            warn_count = len(result.warnings)
            click.echo(f"\n{err_count} error(s), {warn_count} warning(s)")
    finally:
        conn.close()


# --- doctor: the agent's compass ---


@main.group("doctor", invoke_without_command=True)
@click.option(
    "--year",
    type=int,
    default=None,
    help=(
        "Year of the books (default: the earliest year whose year end is pending, else"
        " the open year with the most bank movements)."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Emit komptine-doctor/1 JSON.")
@click.pass_context
def doctor(ctx: click.Context, year: int | None, as_json: bool) -> None:
    """Where the books stand against the playbook, and the step to work on now.

    Read-only. Each step of docs/playbook gets a status from komptine's own checks: todo
    (!) the step must change it, check (?) to examine, info (·). The review (06) and the
    handover (09) are marked done by the agent: `komptine doctor done 06 --year …`; a mark
    lasts until the year's books change.
    """
    import datetime
    import json

    from komptine.biztax_fillsheet import linked_company_connection
    from komptine.doctor import default_year, diagnose, diagnosis_text

    if ctx.invoked_subcommand is not None:
        return
    conn = _get_conn(ctx)
    try:
        today = datetime.date.today()
        kept = year or default_year(conn, today)
        with linked_company_connection(conn, kept) as linked_conn:
            diagnosis = diagnose(conn, kept, today=today, linked_conn=linked_conn)
    finally:
        conn.close()
    if as_json:
        click.echo(json.dumps(diagnosis.as_dict(), ensure_ascii=False, indent=2))
    else:
        click.echo(diagnosis_text(diagnosis), nl=False)


@doctor.command("done")
@click.argument("step", type=click.Choice(["06", "09"]))
@click.option("--year", type=int, required=True, help="Year of the books.")
@click.option("--note", required=True, help="What was done (kept with the step).")
@click.option("--username", required=True, help="Who says so (audited).")
@click.pass_context
def doctor_done(ctx: click.Context, step: str, year: int, note: str, username: str) -> None:
    """Mark a judgment step done: 06 the review, 09 the handover.

    Only once the year's exercise is over, for a year komptine keeps. The mark covers the
    books and the year's tax data as they are now: when they change, doctor asks for the
    step again.
    """
    import datetime

    from komptine.doctor import mark_done
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        try:
            mark_done(conn, year, step, note=note, username=username, today=datetime.date.today())
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    click.echo(f"Step {step} of {year} marked done.")


@doctor.command("undo")
@click.argument("step", type=click.Choice(["06", "09"]))
@click.option("--year", type=int, required=True, help="Year of the books.")
@click.option("--reason", required=True, help="Why the step is not done after all.")
@click.option("--username", required=True, help="Who withdraws it (audited).")
@click.pass_context
def doctor_undo(ctx: click.Context, step: str, year: int, reason: str, username: str) -> None:
    """Withdraw a step marked done by mistake (audited with what it held)."""
    from komptine.doctor import clear_done
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        try:
            clear_done(conn, year, step, reason=reason, username=username)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
    finally:
        conn.close()
    click.echo(f"Step {step} of {year} is no longer marked done.")


@main.group()
def doc() -> None:
    """Document management commands."""


@doc.command("repair-numbers")
@click.option("--apply", "apply_", is_flag=True, help="Write the numbers (default: dry-run).")
@click.option("--username", default=None, help="Who is repairing (required with --apply).")
@click.pass_context
def doc_repair_numbers(ctx: click.Context, apply_: bool, username: str | None) -> None:
    """Restore invoice numbers a spreadsheet turned into scientific notation.

    A long all-digit invoice number opened in Excel before export comes back as
    '2.02E+13', which no longer matches anything — not the accountant's journal,
    not a search. The true number is taken from the journal booking matched to
    the document and accepted only if it formats back to exactly the stored
    wreck. Rows nothing can prove are listed, never guessed at.
    """
    from komptine.documents import repair_mangled_document_numbers

    conn = _get_conn(ctx)
    try:
        found = repair_mangled_document_numbers(conn, dry_run=not apply_, username=username)
        fixable = [f for f in found if f["recovered"]]
        mode = "APPLIED" if apply_ else "DRY-RUN (no writes)"
        click.echo(f"Mangled invoice numbers — {mode}")
        click.echo(f"  found: {len(found)}   recoverable: {len(fixable)}")
        for f in found:
            arrow = f"-> {f['recovered']}" if f["recovered"] else "-> (unrecoverable)"
            click.echo(
                f"    {f['id'][:8]} {(f['supplier'] or '')[:26]:26} {f['document_date']} "
                f"{f['amount_incl_vat']:>10}  {f['mangled']} {arrow}"
            )
        if not apply_ and fixable:
            click.echo("  (re-run with --apply --username NAME to write)")
    finally:
        conn.close()


@doc.command("import")
@click.argument("csv_file", type=click.Path(exists=True))
@click.pass_context
def doc_import(ctx: click.Context, csv_file: str) -> None:
    """Import documents from a documents CSV file."""
    from komptine.documents import import_documents_csv

    conn = _get_conn(ctx)
    try:
        result = import_documents_csv(conn, Path(csv_file))
        click.echo(
            f"Document import: {result.inserted} inserted, "
            f"{result.skipped} skipped, "
            f"{result.duplicates_marked} duplicates detected"
        )
        for warning in result.warnings:
            click.echo(f"  WARNING: {warning}")
    finally:
        conn.close()


@doc.command("list")
@click.option("--type", "doc_type", default=None, help="Filter by document type.")
@click.option("--unmatched", is_flag=True, help="Show only unmatched documents.")
@click.option("--dupes", is_flag=True, help="Show only duplicate documents.")
@click.option("--from", "from_date", default=None, help="Start date (YYYY-MM-DD).")
@click.option("--to", "to_date", default=None, help="End date (YYYY-MM-DD).")
@click.pass_context
def doc_list(
    ctx: click.Context,
    doc_type: str | None,
    unmatched: bool,
    dupes: bool,
    from_date: str | None,
    to_date: str | None,
) -> None:
    """List imported documents."""
    from komptine.documents import list_documents

    conn = _get_conn(ctx)
    try:
        docs = list_documents(conn, doc_type, unmatched, from_date, to_date, duplicates_only=dupes)
        if not docs:
            click.echo("No documents found.")
            return
        for d in docs:
            tag = " [DUPE]" if d.duplicate_of else ""
            click.echo(
                f"{d.id[:12]}  {d.document_date}  {d.document_type:20s}  "
                f"{d.supplier_or_customer:30s}  {d.amount_incl_vat:>10} {d.currency}{tag}"
            )
    finally:
        conn.close()


@doc.command("show")
@click.argument("doc_id")
@click.pass_context
def doc_show(ctx: click.Context, doc_id: str) -> None:
    """Show a document in detail."""
    from komptine.documents import get_document, get_document_vat_lines

    conn = _get_conn(ctx)
    try:
        d = get_document(conn, doc_id)
        if d is None:
            click.echo(f"Document {doc_id} not found.")
            return
        click.echo(f"Document {d.id}")
        click.echo(f"  Type:     {d.document_type}")
        click.echo(f"  Supplier: {d.supplier_or_customer}")
        click.echo(f"  Number:   {d.document_number}")
        click.echo(f"  Date:     {d.document_date}")
        click.echo(f"  Excl VAT: {d.amount_excl_vat} {d.currency}")
        click.echo(f"  VAT:      {d.vat_amount} {d.currency}")
        click.echo(f"  Incl VAT: {d.amount_incl_vat} {d.currency}")
        click.echo(f"  Source:   {d.source_file}")
        if d.file_key:
            click.echo(f"  File:     uploaded (key: {d.file_key})")
        else:
            click.echo("  File:     not uploaded")
        if d.structured_comm:
            click.echo(f"  Struct:   {d.structured_comm}")
        if d.payment_reference:
            click.echo(f"  Pay ref:  {d.payment_reference}")
        if d.supplier_country_code:
            click.echo(f"  Country:  {d.supplier_country_code}")
        if d.duplicate_of:
            click.echo(f"  Status:   DUPLICATE of {d.duplicate_of[:12]}...")
        vat_lines = get_document_vat_lines(conn, d.id)
        if vat_lines:
            click.echo("  VAT lines:")
            for vl in vat_lines:
                click.echo(
                    f"    {vl.vat_rate * 100:.0f}%  base={vl.base_amount}  "
                    f"vat={vl.vat_amount}  grid={vl.vat_grid_code or '—'}"
                )
    finally:
        conn.close()


@doc.command("detect-dupes")
@click.pass_context
def doc_detect_dupes(ctx: click.Context) -> None:
    """Scan all documents and mark/clear duplicate flags."""
    from komptine.documents import detect_duplicates

    conn = _get_conn(ctx)
    try:
        result = detect_duplicates(conn)
        click.echo(
            f"Duplicate scan: {result.duplicates_marked} marked, "
            f"{result.duplicates_cleared} cleared"
        )
    finally:
        conn.close()


@doc.command("dedup-files")
@click.pass_context
def doc_dedup_files(ctx: click.Context) -> None:
    """Fix file links shared by multiple documents.

    Keeps the link on the non-duplicate original and clears the rest.
    """
    from komptine.documents import dedup_file_links

    conn = _get_conn(ctx)
    try:
        result = dedup_file_links(conn)
        click.echo(f"File link dedup: {result.reassigned} reassigned, {result.cleared} cleared")
    finally:
        conn.close()


@doc.command("link-files")
@click.pass_context
def doc_link_files(ctx: click.Context) -> None:
    """Link uploaded files to documents by matching filenames.

    Tries exact match, case-insensitive, then substring containment.
    Only links non-void, non-duplicate documents without a file.
    """
    from komptine.documents import link_files

    conn = _get_conn(ctx)
    try:
        result = link_files(conn)
        click.echo(
            f"Link files: {result.linked} linked, "
            f"{result.already_linked} already linked, "
            f"{result.no_match} unmatched"
        )
    finally:
        conn.close()


@doc.command("void")
@click.argument("doc_id")
@click.option("--reason", required=True, help="Reason for voiding.")
@click.pass_context
def doc_void(ctx: click.Context, doc_id: str, reason: str) -> None:
    """Void a document (mark as void, never delete)."""
    from komptine.documents import void_document

    conn = _get_conn(ctx)
    try:
        void_document(conn, doc_id, reason=reason, username="cli")
        click.echo(f"Document {doc_id} voided: {reason}")
    finally:
        conn.close()


@doc.command("clear-duplicate")
@click.argument("doc_id")
@click.option("--reason", required=True, help="Why the mark is wrong.")
@click.option("--username", default="cli", show_default=True, help="Who is making the decision.")
@click.pass_context
def doc_clear_duplicate(ctx: click.Context, doc_id: str, reason: str, username: str) -> None:
    """Clear DOC_ID's duplicate_of mark (audited undo of mark-duplicate).

    The cleared state holds across rescans only when the document carries a
    payment link or is its group's earliest live copy — an unlinked later
    copy gets re-marked by the next scan, so re-point it with mark-duplicate
    instead.
    """
    from komptine.documents import clear_duplicate_mark

    conn = _get_conn(ctx)
    try:
        changed = clear_duplicate_mark(conn, doc_id, username=username, reason=reason)
        conn.commit()
        if changed:
            click.echo(f"Duplicate mark cleared on {doc_id}: {reason}")
        else:
            click.echo(f"Document {doc_id} carries no duplicate mark — nothing to do")
    finally:
        conn.close()


@doc.command("set-not-invoice")
@click.argument("doc_id")
@click.option(
    "--value/--clear",
    "value",
    default=True,
    help="Exclude the document from matching and VAT (default), or bring it back.",
)
@click.option(
    "--reason",
    required=True,
    help="What the document actually is (delivery note, statement, quote, vorderingsstaat).",
)
@click.option("--username", default="cli", show_default=True, help="Who is making the decision.")
@click.pass_context
def doc_set_not_invoice(ctx: click.Context, doc_id: str, value: bool, reason: str, username: str):
    """Flag a document as not an invoice (or clear the flag).

    The flag excludes the document from matching and from every VAT
    computation, so the write is audited with the reason.  Excluding a
    document that still carries an allocation or an entry-document link is
    refused — release the link first, or the payment keeps a non-invoice as
    its pièce justificative.  Clearing is always allowed.
    """
    from komptine.documents import set_not_invoice_or_assimilated

    conn = _get_conn(ctx)
    try:
        changed = set_not_invoice_or_assimilated(
            conn, doc_id, value=value, username=username, reason=reason
        )
        conn.commit()
        if not changed:
            click.echo(f"Document {doc_id}: flag already {'set' if value else 'clear'} — no change")
            return
        click.echo(
            f"Document {doc_id} {'excluded from' if value else 'restored to'} "
            f"matching and VAT: {reason}"
        )
    finally:
        conn.close()


@doc.command("mark-duplicate")
@click.argument("doc_id")
@click.argument("original_id")
@click.option("--reason", required=True, help="Why the two are the same pièce.")
@click.option("--username", default="cli", show_default=True, help="Who is making the decision.")
@click.pass_context
def doc_mark_duplicate(
    ctx: click.Context, doc_id: str, original_id: str, reason: str, username: str
) -> None:
    """Mark DOC_ID as a duplicate copy of ORIGINAL_ID.

    The manual escape hatch for the case ``detect-duplicates`` structurally
    cannot see: the same pièce scanned twice whose date the parser read a day
    apart.  The copy stays live but marked — never voided — so a genuine
    second same-amount invoice remains recoverable.
    """
    from komptine.documents import mark_duplicate

    conn = _get_conn(ctx)
    try:
        changed = mark_duplicate(conn, doc_id, original_id, username=username, reason=reason)
        conn.commit()
        if not changed:
            click.echo(f"Document {doc_id} was already marked as a copy of {original_id}")
            return
        click.echo(f"Document {doc_id} marked as a duplicate of {original_id}: {reason}")
    finally:
        conn.close()


@doc.command("dedup-void")
@click.option("--dry-run", is_flag=True, help="Show what would be voided without making changes.")
@click.pass_context
def doc_dedup_void(ctx: click.Context, dry_run: bool) -> None:
    """Void duplicate documents, keeping the oldest in each group.

    Groups by supplier, date, amount and polarity (a credit note is never a copy
    of its invoice).  The earliest document (by insertion order) in each group
    survives; all others are voided, except a copy in a closed or BNB-filed year,
    which is listed and left alone.
    """
    from komptine.documents import dedup_void

    conn = _get_conn(ctx)
    try:
        result = dedup_void(conn, dry_run=dry_run, username="cli")
        prefix = "[dry run] " if dry_run else ""
        for d in result.details:
            click.echo(
                f"  {prefix}void {d['id']} ({d['voided_date']}) "
                f"(keep {d['kept']} ({d['kept_date']})  {d['supplier']}  "
                f"{d['amount']})"
            )
        for d in result.skipped:
            click.echo(f"  {prefix}leave {d['id']} ({d['date']}): {d['reason']}")
        verb = "would be voided" if dry_run else "voided"
        click.echo(f"{prefix}Dedup void: {result.voided} document(s) {verb}")
    finally:
        conn.close()


def _ingest_report_path(report: str | None) -> Path | None:
    """The report's path: as given, else the local workspace's ``ingest/`` folder.

    Never this repository: the report names the company's files. A report never replaces a
    file: a ``--report`` that exists is refused before anything runs, and a default name
    another run took is numbered when the report is written (``ingest.write_report``).
    """
    import datetime

    from komptine.db import local_db_path

    if report:
        path = Path(report)
        if path.exists():
            raise click.UsageError(
                f"{path} exists: a report never replaces a file, name another --report"
            )
        return path
    db_path = local_db_path()
    if db_path is None:
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return db_path.parent / "ingest" / f"ingest-{stamp}.csv"


@doc.command("ingest")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@click.option("--plan", is_flag=True, help="Show what would happen and the cost; store nothing.")
@click.option(
    "--merge",
    multiple=True,
    help="Merge this group of parts, as the plan names it, into one PDF (repeatable).",
)
@click.option(
    "--read",
    "read_files",
    is_flag=True,
    help="Have the Anthropic API read the stored files (needs --max-usd and the API key).",
)
@click.option("--max-usd", default=None, help="Spending cap for --read, in USD.")
@click.option(
    "--retry-failed",
    is_flag=True,
    help="With --read: read again the files whose billed reading failed (billed again).",
)
@click.option(
    "--text",
    is_flag=True,
    help="Write the text of the files that carry it, in batches beside the report, to read"
    " instead of their pages.",
)
@click.option("--price-in", default=None, help="USD per million input tokens (override).")
@click.option("--price-out", default=None, help="USD per million output tokens (override).")
@click.option(
    "--report",
    type=click.Path(dir_okay=False),
    default=None,
    help="CSV report, outside this repository (default: the local workspace's ingest/).",
)
@click.pass_context
def doc_ingest(
    ctx: click.Context,
    folder: str,
    plan: bool,
    merge: tuple[str, ...],
    read_files: bool,
    max_usd: str | None,
    retry_failed: bool,
    text: bool,
    price_in: str | None,
    price_out: str | None,
    report: str | None,
) -> None:
    """Store a folder of invoices and receipts, and have them read within a cost cap.

    Each file is stored once (a file already in komptine is skipped), so running it again is
    safe. A group of scan parts merged with --merge is kept as merged: a later run knows
    its parts without the option. With --read the Anthropic API reads the stored files
    into documents; before every call it checks that the call, at the most it can cost,
    fits under --max-usd. A file whose billed reading failed is not read again without
    --retry-failed. The agent can instead read the files itself and record them with
    `komptine doc record`. Photos to convert, files over 10 MB and other formats are listed,
    never dropped; UBL e-invoices are stored for `komptine import ubl-batch`.

    The files left to read are sorted by the way each one reads (the report's reads_as):
    text, a PDF whose pages carry their text, which can be read from that text; scan, a PDF
    of page images; mixed, a PDF with pages of both kinds; photo. The last three are looked at.
    With --text the run writes the text of the files left to read that carry it, in batches
    of about 25 documents, in a folder beside the report: each document under its file_id,
    for `komptine doc record`.
    """
    import datetime
    from decimal import Decimal, InvalidOperation

    from komptine.docparse import MAX_TOKENS, PARSE_MODEL, is_docparse_configured
    from komptine.exceptions import ValidationError
    from komptine.ingest import (
        CALLS_PER_FILE_MAX,
        left_to_read,
        prices_for,
        read,
        scan,
        store,
        write_report,
        write_texts,
    )
    from komptine.storage import NOT_CONFIGURED, is_configured

    def money(value: str | None, name: str) -> Decimal | None:
        if value is None:
            return None
        try:
            amount = Decimal(value)
        except InvalidOperation as exc:
            raise click.BadParameter(f"{name}: {value!r} is not an amount") from exc
        if amount < 0:
            raise click.BadParameter(f"{name} cannot be negative")
        return amount

    cap = money(max_usd, "--max-usd")
    if read_files and cap is None:
        raise click.UsageError("--read needs a spending cap: --max-usd")
    if retry_failed and not read_files:
        raise click.UsageError("--retry-failed goes with --read")
    if read_files and plan:
        raise click.UsageError("--plan stores and reads nothing: drop --read to see the plan")
    if text and plan:
        raise click.UsageError("--text writes the text of the stored files: --plan stores nothing")
    if text and read_files:
        raise click.UsageError("--text is for reading the files yourself, --read for the API")
    if read_files and not is_docparse_configured():
        raise click.ClickException(
            "ANTHROPIC_API_KEY is not set: the human's key goes in the workspace's .env"
            " (docs/playbook/04-documents.md)"
        )
    if not plan and not is_configured():
        raise click.ClickException(NOT_CONFIGURED)
    report_path = _ingest_report_path(report)
    if not plan and report_path is None:
        raise click.UsageError("pass --report <file outside this repository>")
    text_path = report_path.with_name(f"{report_path.stem}-text") if text else None
    if text_path is not None and report and text_path.exists():
        raise click.UsageError(
            f"{text_path} exists: a run never writes into another's, name another --report"
        )
    try:
        prices = prices_for(
            PARSE_MODEL,
            price_in=money(price_in, "--price-in"),
            price_out=money(price_out, "--price-out"),
        )
    except ValidationError as exc:
        raise click.ClickException(str(exc)) from exc

    conn = _get_conn(ctx)
    try:
        try:
            result = scan(
                conn, Path(folder), merge=set(merge), prices=prices, retry_failed=retry_failed
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        if not plan:
            store(conn, result)
            conn.commit()
    finally:
        conn.close()
    texts: list[tuple[Path, int]] = []
    if text_path is not None:
        try:
            texts = write_texts(result, text_path, next_free=report is None)
        except FileExistsError as exc:
            raise click.ClickException(
                f"{text_path} was created during the run: the text is not written into it."
                " The files are stored; --text with another --report writes it"
            ) from exc

    if read_files:
        tag = f"ingest-{datetime.date.today().isoformat()}"

        def show(f) -> None:
            click.echo(f"  {f.status:<12} {f.path}  {f.cost_usd:.4f} USD  {f.detail}")

        try:
            read(
                get_connection,
                result,
                prices=prices,
                max_usd=cap,
                import_batch=tag,
                retry_failed=retry_failed,
                progress=show,
            )
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        except BaseException:
            click.echo(f"Stopped: {result.spent_usd:.4f} USD spent (cap {cap} USD)", err=True)
            raise

    counts: dict[str, int] = {}
    for f in result.files:
        counts[f.status] = counts.get(f.status, 0) + 1
    click.echo(f"{'Plan for' if plan else 'Ingest of'} {folder}: {len(result.files)} file(s)")
    for status, n in sorted(counts.items()):
        click.echo(f"  {status:<12} {n}")
    for group in result.groups:
        click.echo(
            f"  parts of {group.name}? {len(group.paths)} files"
            + (
                f" — merged into {group.merged_into}"
                if group.merged_into
                else f" — if so: --merge {group.name}"
            )
        )
    for f in result.files:
        if f.status in (
            "convert",
            "too_large",
            "unsupported",
            "unreadable",
            "read_failed",
            "not_read",
            "changed",
        ):
            click.echo(f"  ! {f.path}: {f.detail}")

    def about(n: int) -> str:
        """An estimate, to two figures."""
        digits = len(str(n)) - 2
        return f"{round(n, -digits) if digits > 0 else n:,}"

    def how_it_reads(group) -> str:
        files, pages = f"{group.files} file(s)", f"{group.pages} page(s)"
        if group.reads_as == "text":
            return (
                f"{files}, {pages} that carry their text: about {about(group.text_tokens)}"
                f" tokens as text, up to {group.page_tokens:,} as pages"
            )
        if group.reads_as == "scan":
            return f"{files}, {pages} to look at: up to {group.page_tokens:,} tokens"
        if group.reads_as == "mixed":
            return f"{files}, {pages}, some to look at: up to {group.page_tokens:,} tokens"
        return f"{files} to look at: up to {group.page_tokens:,} tokens"

    if not read_files:
        to_read = left_to_read(result, retry_failed=True)
        if to_read:
            click.echo(f"  left to read: {sum(group.files for group in to_read)} file(s)")
        for group in to_read:
            click.echo(f"    {group.reads_as:<6} {how_it_reads(group)}")
    if read_files:
        click.echo(
            f"  spent: {result.spent_usd:.4f} USD (cap {cap} USD);"
            f" {counts.get('over_cap', 0)} file(s) left for a larger cap"
        )
    elif result.estimate_usd is None:
        click.echo(
            "  reading with the API: record the company's name first (komptine company set"
            " --name …): the reading's instructions carry it, and its price counts them"
        )
    else:
        click.echo(
            f"  reading what is left with the API ({PARSE_MODEL}): at most"
            f" {result.estimate_usd:.2f} USD, {CALLS_PER_FILE_MAX} calls a file"
            f" ({result.one_call_usd:.2f} USD for one call a file: a second reads an incomplete"
            " answer again)"
        )
        click.echo(
            f"  each call counted at its whole {MAX_TOKENS:,}-token answer: the reading"
            " usually costs far less; --max-usd is checked before every call"
        )
    if texts:
        documents = sum(n for _, n in texts)
        click.echo(f"Text: {texts[0][0].parent}: {documents} document(s) in {len(texts)} file(s)")
    elif text:
        click.echo("Text: none of the files left to read carries its text")
    if report_path is not None:
        try:
            written = write_report(result, report_path, next_free=report is None)
        except FileExistsError as exc:
            raise click.ClickException(
                f"{report_path} was created during the run: the report is not written over it."
                " Everything else is done; --plan with another --report lists the files again"
            ) from exc
        click.echo(f"Report: {written}")
    if any(f.status == "ubl" for f in result.files):
        click.echo("E-invoices: komptine import ubl-batch --dry-run, then --apply")


@doc.command("record")
@click.argument("batch", type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def doc_record(ctx: click.Context, batch: str) -> None:
    """Create the documents the agent read itself, from a JSON list.

    Each item is {"file_id": <the stored file's id, from the ingest report>,
    "document_type", "supplier_or_customer", "supplier_vat", "supplier_country_code",
    "document_number", "document_date", "due_date", "amount_incl_vat", "currency",
    "structured_comm", "payment_reference", "vat_lines": [{"vat_rate", "base_amount",
    "vat_amount", "vat_grid_code"}], "addressee": "company"}. "addressee" is optional: say
    "company" when the document names the company (and its VAT number) as buyer or seller;
    leave it out when it names someone else, and the document waits on the dashboard's
    pending-addressee queue. It is checked like the API's reading and like POST
    /documents: an ISO date (YYYY-MM-DD), a total equal to its VAT lines' total, a year
    not closed; a file marked skip_parse is refused. One bad item is reported and the
    others still go in. Work in batches of about 25.
    """
    import datetime
    import json

    from komptine.ingest import record_documents

    try:
        items = json.loads(Path(batch).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"{batch} is not valid JSON: {exc}") from exc
    if not isinstance(items, list):
        raise click.ClickException(f"{batch} must hold a JSON list of documents")
    tag = f"agent-{datetime.date.today().isoformat()}"
    outcomes = record_documents(get_connection, items, import_batch=tag)
    for outcome in outcomes:
        if outcome.error:
            click.echo(f"  ! {outcome.file_id}: {outcome.error}")
        else:
            click.echo(f"  created {outcome.document_id}")
    failed = sum(1 for o in outcomes if o.error)
    click.echo(f"{len(outcomes) - failed} created, {failed} refused")
    if failed:
        ctx.exit(1)


@main.group()
def file() -> None:
    """Document file management (R2 storage)."""


@file.command("upload")
@click.argument("file_path", type=click.Path(exists=True))
@click.pass_context
def file_upload(ctx: click.Context, file_path: str) -> None:
    """Upload a file. Auto-links to a matching document by content hash."""
    from komptine.documents import create_document_file, get_document, get_document_file
    from komptine.storage import NOT_CONFIGURED, is_configured
    from komptine.storage import upload_file as r2_upload
    from komptine.utils import compute_md5

    if not is_configured():
        raise click.ClickException(NOT_CONFIGURED)

    path = Path(file_path)
    data = path.read_bytes()
    file_id = compute_md5(data)

    conn = _get_conn(ctx)
    try:
        existing = get_document_file(conn, file_id)
        if existing:
            raise click.ClickException(f"File with hash {file_id} already exists")

        doc = get_document(conn, file_id)
        document_id = None
        if doc:
            if doc.file_key:
                raise click.ClickException(f"Document {doc.id} already has a file attached")
            document_id = doc.id

        import mimetypes

        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        r2_upload(file_id, data, path.name, content_type)
        create_document_file(
            conn, file_id, path.name, content_type, len(data), document_id, data=data
        )

        if document_id:
            click.echo(f"Uploaded and linked to document {document_id} ({len(data)} bytes)")
        else:
            click.echo(f"Uploaded as orphan {file_id} ({len(data)} bytes)")
    finally:
        conn.close()


@file.command("bulk-upload")
@click.argument("folder", type=click.Path(exists=True))
@click.option("--dry-run", is_flag=True, help="Show what would happen without uploading.")
@click.pass_context
def file_bulk_upload(ctx: click.Context, folder: str, dry_run: bool) -> None:
    """Bulk-upload files from a folder.

    Computes MD5 locally for each file. Skips upload if the MD5 already exists
    in R2. For every file (new or existing), links it to the document whose
    id matches the content hash.
    """
    import mimetypes

    from komptine.documents import create_document_file
    from komptine.storage import NOT_CONFIGURED, is_configured
    from komptine.storage import upload_file as r2_upload
    from komptine.utils import compute_md5

    if not is_configured():
        raise click.ClickException(NOT_CONFIGURED)

    from collections import Counter

    allowed_ext = {".pdf", ".jpg", ".jpeg", ".png"}
    root = Path(folder)
    all_files = sorted(p for p in root.rglob("*") if p.is_file())
    files = [p for p in all_files if p.suffix.lower() in allowed_ext]
    skipped_ext = len(all_files) - len(files)
    if not files:
        click.echo("No files found with supported extensions (pdf, jpg, jpeg, png).")
        return

    ext_counts = Counter(p.suffix.lower() for p in files)
    click.echo(f"Found {len(files)} supported files ({skipped_ext} skipped):")
    for ext, count in ext_counts.most_common():
        click.echo(f"  {ext:12s} {count}")
    click.echo()

    # Phase 1: hash all files locally, dedup by MD5
    click.echo(f"Hashing {len(files)} files...")
    hash_to_files: dict[str, list[Path]] = {}
    for path in files:
        file_id = compute_md5(path.read_bytes())
        hash_to_files.setdefault(file_id, []).append(path)

    unique = len(hash_to_files)
    dupes = len(files) - unique
    click.echo(f"  {unique} unique files, {dupes} local duplicates")

    conn = _get_conn(ctx)
    try:
        # Phase 2: check which MD5s already exist in the DB (single query)
        click.echo("Checking existing files in database...")
        all_existing = conn.execute("SELECT id FROM document_files").fetchall()
        existing_ids = {r["id"] for r in all_existing} & set(hash_to_files)
        to_upload = set(hash_to_files) - existing_ids
        click.echo(f"  {len(existing_ids)} already in R2, {len(to_upload)} to upload\n")

        # Phase 3: upload new files
        uploaded = 0
        errors = 0
        for i, file_id in enumerate(sorted(to_upload), 1):
            path = hash_to_files[file_id][0]
            filename = path.name
            content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
            if dry_run:
                click.echo(f"  [{i}/{len(to_upload)}] UPLOAD: {filename} ({file_id[:12]})")
                uploaded += 1
            else:
                try:
                    data = path.read_bytes()
                    r2_upload(file_id, data, filename, content_type)
                    create_document_file(
                        conn, file_id, filename, content_type, len(data), data=data
                    )
                    uploaded += 1
                    click.echo(f"  [{i}/{len(to_upload)}] OK: {filename} ({file_id[:12]})")
                except Exception as exc:
                    click.echo(f"  [{i}/{len(to_upload)}] ERROR: {filename} — {exc}")
                    errors += 1

        # Phase 4: link all files (new and existing) to matching documents by hash
        linked = 0
        already_linked = 0
        for file_id in hash_to_files:
            doc = conn.execute(
                "SELECT id, file_key FROM documents WHERE id = ? AND is_void = 0",
                (file_id,),
            ).fetchone()
            if not doc:
                continue
            if doc["file_key"] == file_id:
                already_linked += 1
                continue
            if dry_run:
                click.echo(f"  LINK: {file_id[:12]} -> doc {doc['id'][:12]}")
            else:
                conn.execute(
                    "UPDATE documents SET file_key = ? WHERE id = ?",
                    (file_id, doc["id"]),
                )
            linked += 1

        if not dry_run:
            conn.commit()

        click.echo(f"\n{'DRY RUN — ' if dry_run else ''}Done.")
        click.echo(f"  Uploaded: {uploaded}")
        click.echo(f"  Skipped (already in R2): {len(existing_ids)}")
        click.echo(f"  Local duplicates skipped: {dupes}")
        click.echo(f"  Documents linked: {linked}")
        click.echo(f"  Already linked: {already_linked}")
        if errors:
            click.echo(f"  Errors: {errors}")
    finally:
        conn.close()


@file.command("hash-sha256")
@click.option("--limit", default=200, show_default=True, type=int)
@click.pass_context
def file_hash_sha256(ctx: click.Context, limit: int) -> None:
    """Store SHA-256 for document files that do not have one yet.

    Downloads each object and checks it against the row's MD5 and size. A
    missing object or a mismatch stays null. This does not apply migrations.
    """
    from komptine.exceptions import ValidationError
    from komptine.file_sha256 import hash_null_document_files
    from komptine.storage import NOT_CONFIGURED, download_file, is_configured

    if not is_configured():
        raise click.ClickException(NOT_CONFIGURED)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise click.ClickException("limit must be an integer from 1 to 200")

    def read_bytes(file_id: str) -> bytes:
        data, _filename, _content_type = download_file(file_id)
        return data

    conn = _get_conn(ctx)
    try:
        try:
            counts = hash_null_document_files(conn, read_bytes, limit=limit)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    click.echo(
        f"hashed={counts['hashed']} missing={counts['missing']} "
        f"mismatch={counts['mismatch']} error={counts['error']}"
    )
    for item in counts["written"]:
        click.echo(f"sha256 {item['md5']} {item['size']} {item['sha256']}")


@file.command("list")
@click.option("--unlinked", is_flag=True, help="Show only unlinked files.")
@click.pass_context
def file_list(ctx: click.Context, unlinked: bool) -> None:
    """List uploaded files."""
    from komptine.documents import list_document_files

    conn = _get_conn(ctx)
    try:
        files = list_document_files(conn, unlinked_only=unlinked)
        if not files:
            click.echo("No files found.")
            return
        for f in files:
            linked = f"-> {f.document_id[:12]}" if f.document_id else "orphan"
            click.echo(f"{f.id[:12]}  {f.filename:40s}  {f.file_size:>10} bytes  {linked}")
    finally:
        conn.close()


@file.command("download")
@click.argument("file_id")
@click.option("--output", "-o", default=None, help="Output file path.")
@click.pass_context
def file_download(ctx: click.Context, file_id: str, output: str | None) -> None:
    """Download a file from R2."""
    from komptine.documents import get_document_file
    from komptine.storage import NOT_CONFIGURED, download_file, is_configured

    if not is_configured():
        raise click.ClickException(NOT_CONFIGURED)

    conn = _get_conn(ctx)
    try:
        df = get_document_file(conn, file_id)
        if df is None:
            raise click.ClickException(f"File {file_id} not found")

        data, _r2_filename, _content_type = download_file(file_id)
        out_path = Path(output) if output else Path(df.filename)
        out_path.write_bytes(data)
        click.echo(f"Downloaded to {out_path} ({len(data)} bytes)")
    finally:
        conn.close()


@file.command("delete")
@click.argument("file_id")
@click.option("--username", required=True, help="Who deletes it (audited).")
@click.option("--reason", required=True, help="Why the file goes (audited).")
@click.pass_context
def file_delete(ctx: click.Context, file_id: str, username: str, reason: str) -> None:
    """Delete a stored file: its record and audit rows first, then the bytes.

    Refused when a document using the file is dated in a closed or BNB-filed year.
    """
    from komptine.documents import delete_document_file, get_document_file
    from komptine.exceptions import ValidationError
    from komptine.storage import NOT_CONFIGURED, delete_file, is_configured

    if not is_configured():
        raise click.ClickException(NOT_CONFIGURED)

    conn = _get_conn(ctx)
    try:
        df = get_document_file(conn, file_id)
        if df is None:
            raise click.ClickException(f"File {file_id} not found")

        try:
            delete_document_file(conn, file_id, username=username, reason=reason)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        delete_file(file_id)
        click.echo(f"File {file_id} deleted")
    finally:
        conn.close()


@main.group()
def entity() -> None:
    """Entity (customer/supplier) management commands."""


@entity.command("backfill")
@click.pass_context
def entity_backfill(ctx: click.Context) -> None:
    """Link bank transactions and documents to entities using existing aliases and IBANs.

    A bank line without a counterparty name is linked by an alias its communication holds.
    """
    from komptine.entities import backfill_entity_links

    conn = _get_conn(ctx)
    try:
        linked = backfill_entity_links(conn)
        click.echo(f"Linked {linked} records.")
    finally:
        conn.close()


@entity.command("list")
@click.pass_context
def entity_list(ctx: click.Context) -> None:
    """List all entities."""
    from komptine.entities import list_entities

    conn = _get_conn(ctx)
    try:
        entities = list_entities(conn)
        if not entities:
            click.echo("No entities.")
            return
        from komptine.entities import list_vat_numbers

        for e in entities:
            vats = list_vat_numbers(conn, e.id)
            vat = f"  VAT {vats[0].vat_number}" if vats else ""
            click.echo(f"#{e.id}  {e.name} ({e.entity_type}){vat}")
    finally:
        conn.close()


@entity.command("add")
@click.argument("name")
@click.option(
    "--type",
    "entity_type",
    type=click.Choice(["supplier", "customer", "both", "other"]),
    default="supplier",
    show_default=True,
)
@click.option("--vat-number", default=None, help="Its VAT number, e.g. BE0123456749.")
@click.option("--iban", "ibans", multiple=True, help="One of its IBANs (repeatable).")
@click.option("--alias", "aliases", multiple=True, help="A name its bank lines carry (repeatable).")
@click.option("--notes", default=None)
@click.pass_context
def entity_add(
    ctx: click.Context,
    name: str,
    entity_type: str,
    vat_number: str | None,
    ibans: tuple[str, ...],
    aliases: tuple[str, ...],
    notes: str | None,
) -> None:
    """Create a counterparty (a supplier, a customer, the director…) with its IBANs and aliases.

    Its bank movements are then recognised by IBAN, or by an alias equal to the counterparty
    name the bank line carries (case-insensitive). A line without a counterparty name (a
    bank's own fee) is recognised by an alias its communication holds as a whole word, when
    no other party's alias occurs in it: never give an alias that other parties' lines carry.

    All or nothing: a VAT number, IBAN or alias another party holds, a name an entity
    already has, or an empty value is refused with its reason, and nothing is created.
    Add to an existing party with `entity add-iban` / `entity add-alias`.
    """
    from komptine.entities import create_party
    from komptine.exceptions import ValidationError
    from komptine.utils import VatNumber

    conn = _get_conn(ctx)
    try:
        created = create_party(
            conn,
            name,
            entity_type,
            vat_number=vat_number,
            ibans=list(ibans),
            aliases=list(aliases),
            notes=notes,
        )
    except ValidationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    entity = created.entity
    click.echo(f"#{entity.id}  {entity.name} ({entity.entity_type})")
    if created.vat_number is not None:
        click.echo(f"  VAT    {VatNumber.parse(vat_number).formatted}")
    for iban in created.ibans:
        click.echo(f"  IBAN   {iban.iban}")
    for alias in created.aliases:
        click.echo(f"  alias  {alias.alias}")


@entity.command("add-iban")
@click.argument("entity_id", type=int)
@click.argument("iban")
@click.pass_context
def entity_add_iban(ctx: click.Context, entity_id: int, iban: str) -> None:
    """Add an IBAN to a party — the company's own entity too, so that its own transfers show."""
    from komptine.entities import add_iban
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        added = add_iban(conn, entity_id, iban)
        click.echo(f"#{entity_id}: {added.iban}")
    except ValidationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@entity.command("add-alias")
@click.argument("entity_id", type=int)
@click.argument("alias")
@click.pass_context
def entity_add_alias(ctx: click.Context, entity_id: int, alias: str) -> None:
    """Add a name the party's bank lines or documents carry."""
    from komptine.entities import add_alias
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        added = add_alias(conn, entity_id, alias)
        click.echo(f"#{entity_id}: {added.alias}")
    except ValidationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@entity.command("set-vat-country")
@click.argument("vat_number")
@click.argument("country")
@click.option("--reason", required=True, help="Where the state comes from (audited).")
@click.option("--username", required=True, help="Who sets it (audited).")
@click.pass_context
def entity_set_vat_country(
    ctx: click.Context, vat_number: str, country: str, reason: str, username: str
) -> None:
    """Record the state that issued a VAT number a document gave without its prefix."""
    from komptine.entities import set_vat_number_country
    from komptine.exceptions import ValidationError

    conn = _get_conn(ctx)
    try:
        number = set_vat_number_country(conn, vat_number, country, username=username, reason=reason)
        conn.commit()
        click.echo(f"#{number.entity_id}: {number.country_code}{number.vat_number}")
    except ValidationError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@entity.command("merge")
@click.argument("source_id", type=int)
@click.argument("target_id", type=int)
@click.pass_context
def entity_merge(ctx: click.Context, source_id: int, target_id: int) -> None:
    """Merge SOURCE_ID into TARGET_ID (aliases, references moved; source deleted)."""
    from komptine.entities import get_entity, merge_entities

    conn = _get_conn(ctx)
    try:
        target = get_entity(conn, target_id)
        source = get_entity(conn, source_id)
        if target is None:
            raise click.ClickException(f"Target entity not found: {target_id}")
        if source is None:
            raise click.ClickException(f"Source entity not found: {source_id}")
        click.echo(f"Merging '{source.name}' (#{source_id}) into '{target.name}' (#{target_id})")
        if not click.confirm("Proceed?"):
            raise click.Abort()
        merge_entities(conn, target_id, source_id)
        click.echo("Done.")
    finally:
        conn.close()


@main.group()
def rules() -> None:
    """Counterparty rule commands."""


@rules.command("add")
@click.argument("entity_id", type=int)
@click.argument("account_code")
@click.option("--description", default=None, help="Description of the rule.")
@click.option(
    "--incoming",
    "account_code_incoming",
    default=None,
    help="The account for money received from the party, when it is not ACCOUNT_CODE.",
)
@click.option(
    "--outgoing",
    "account_code_outgoing",
    default=None,
    help="The account for money paid to the party, when it is not ACCOUNT_CODE.",
)
@click.pass_context
def rules_add(
    ctx: click.Context,
    entity_id: int,
    account_code: str,
    description: str | None,
    account_code_incoming: str | None,
    account_code_outgoing: str | None,
) -> None:
    """Add a counterparty rule (entity → default account).

    --incoming / --outgoing give the money received from the party, or paid to it, its
    own account (a director's contribution and their remuneration, a supplier's refund).
    """
    from komptine.exceptions import KomptineError
    from komptine.matching import add_rule

    conn = _get_conn(ctx)
    try:
        try:
            rule = add_rule(
                conn,
                entity_id,
                account_code,
                description=description,
                account_code_incoming=account_code_incoming,
                account_code_outgoing=account_code_outgoing,
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        directions = "".join(
            f", {word} → {code}"
            for word, code in (
                ("in", rule.account_code_incoming),
                ("out", rule.account_code_outgoing),
            )
            if code
        )
        click.echo(f"Rule #{rule.id}: {rule.entity_name} → {rule.default_account_code}{directions}")
    finally:
        conn.close()


@rules.command("list")
@click.pass_context
def rules_list(ctx: click.Context) -> None:
    """List all counterparty rules."""
    from komptine.matching import list_rules

    conn = _get_conn(ctx)
    try:
        all_rules = list_rules(conn)
        if not all_rules:
            click.echo("No counterparty rules defined.")
            return
        for r in all_rules:
            desc = f" — {r.description}" if r.description else ""
            click.echo(f"#{r.id}  {r.entity_name} → {r.default_account_code}{desc}")
    finally:
        conn.close()


@rules.command("remove")
@click.argument("rule_id", type=int)
@click.pass_context
def rules_remove(ctx: click.Context, rule_id: int) -> None:
    """Remove a counterparty rule."""
    from komptine.matching import remove_rule

    conn = _get_conn(ctx)
    try:
        remove_rule(conn, rule_id)
        click.echo(f"Rule #{rule_id} removed.")
    finally:
        conn.close()


@rules.command("seed-from-history")
@click.option("--year", type=int, required=True, help="Booked history year to seed from.")
@click.option(
    "--apply", "apply_", is_flag=True, help="Create the proposed rules (default: dry-run)."
)
@click.option(
    "--min-count",
    type=int,
    default=2,
    show_default=True,
    help="Minimum dominant-account tx count per direction.",
)
@click.option(
    "--min-purity",
    type=float,
    default=0.9,
    show_default=True,
    help="Minimum purity (dominant / total) per direction.",
)
@click.option(
    "--categories", is_flag=True, help="Also propose category rules from pooled member bookings."
)
@click.pass_context
def rules_seed_from_history(
    ctx: click.Context,
    year: int,
    apply_: bool,
    min_count: int,
    min_purity: float,
    categories: bool,
) -> None:
    """Propose counterparty rules from booked bank-transaction history.

    Dry-run by default: prints the proposals without creating anything.
    Existing rules are never overwritten.
    """
    from komptine.matching import seed_rules_from_history

    conn = _get_conn(ctx)
    try:
        proposals = seed_rules_from_history(
            conn,
            year,
            min_count=min_count,
            min_purity=min_purity,
            apply=apply_,
            categories=categories,
        )

        creates = [p for p in proposals if p["action"] == "create"]
        if creates:
            click.echo(f"{'Entity':<40} {'Dir':<9} {'Account':<8} {'Txs':>4} {'Purity':>7}")
            click.echo("-" * 72)
            for p in creates:
                name = p["entity_name"] if p["category"] is None else f"[cat] {p['category']}"
                click.echo(
                    f"{name[:39]:<40} {p['direction']:<9} {p['account_code']:<8} "
                    f"{p['tx_count']:>4} {p['purity']:>6.0%}"
                )
            click.echo("-" * 72)

        by_action: dict[str, int] = {}
        for p in proposals:
            by_action[p["action"]] = by_action.get(p["action"], 0) + 1
        rule_ids = {p["rule_id"] for p in proposals if "rule_id" in p}
        summary = ", ".join(f"{n} {action}" for action, n in sorted(by_action.items()))
        click.echo(f"Proposals: {summary or 'none'}")
        if apply_:
            click.echo(f"Created {len(rule_ids)} rule(s).")
        else:
            click.echo("Dry-run: no rules created. Re-run with --apply to create them.")
    finally:
        conn.close()


@rules.command("audit")
@click.option("--year", type=int, default=None, help="Restrict to one year (default: all).")
@click.pass_context
def rules_audit(ctx: click.Context, year: int | None) -> None:
    """Audit rules vs actual attribution: discrepancies, splits, unattributed."""
    from komptine.matching import attribution_audit

    conn = _get_conn(ctx)
    try:
        result = attribution_audit(conn, year=year)

        discrepancies = result["discrepancies"]
        click.echo(f"=== Discrepancies ({len(discrepancies)}) ===")
        for d in discrepancies:
            flags = []
            if d["has_rule_mismatch"]:
                flags.append("rule-mismatch")
            if d["has_split"]:
                flags.append("split")
            rule = d["rule"]
            rule_desc = (
                f"rule → {rule['default_account_code']}"
                + (f" in:{rule['account_code_incoming']}" if rule["account_code_incoming"] else "")
                + (f" out:{rule['account_code_outgoing']}" if rule["account_code_outgoing"] else "")
                if rule
                else "no rule"
            )
            click.echo(f"  #{d['entity_id']} {d['entity_name']} [{', '.join(flags)}] ({rule_desc})")
            for p in d["practice"]:
                marker = "!" if p in d["mismatches"] else " "
                click.echo(
                    f"    {marker} {p['account_code']:<8} {p['account_label'][:30]:<30} "
                    f"{p['tx_count']:>4} txs  in {p['total_incoming']:>12}  "
                    f"out {p['total_outgoing']:>12}"
                )

        splits = result["split_entities"]
        click.echo(f"=== Split entities ({len(splits)}) ===")
        for s in splits:
            click.echo(f"  #{s['entity_id']} {s['entity_name']} ({s['total_tx_count']} txs)")
            for a in s["accounts"]:
                click.echo(
                    f"      {a['account_code']:<8} {a['account_label'][:30]:<30} "
                    f"{a['tx_count']:>4} txs  total {a['total']:>12}"
                )
            if "unbooked" in s:
                u = s["unbooked"]
                click.echo(
                    f"      (unbooked)                             "
                    f"{u['tx_count']:>4} txs  in {u['total_incoming']:>12}  "
                    f"out {u['total_outgoing']:>12}"
                )

        unattributed = result["unattributed"]
        click.echo(f"=== Unattributed ({len(unattributed)}) ===")
        for u in unattributed:
            rule_note = f"rule → {u['rule_account']}" if u["has_rule"] else "no rule"
            click.echo(
                f"  #{u['entity_id']} {u['entity_name']:<40} {u['tx_count']:>4} txs  "
                f"in {u['total_incoming']:>12}  out {u['total_outgoing']:>12}  ({rule_note})"
            )
    finally:
        conn.close()


@main.group()
def opening() -> None:
    """Opening balance commands."""


@opening.command("load")
@click.argument("csv_file", type=click.Path(exists=True))
@click.option("--date", required=True, help="Opening balance date (YYYY-MM-DD).")
@click.pass_context
def opening_load(ctx: click.Context, csv_file: str, date: str) -> None:
    """Load opening balances from a CSV file (account_code, debit, credit)."""
    from komptine.opening import load_opening_balances

    conn = _get_conn(ctx)
    try:
        entry_id = load_opening_balances(conn, Path(csv_file), date)
        conn.commit()
        click.echo(f"Opening balances loaded as journal entry #{entry_id}")
    finally:
        conn.close()


@opening.command("draft")
@click.argument("xbrl_file", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--output",
    required=True,
    type=click.Path(dir_okay=False),
    help="CSV to write (account_code, debit, credit, …) for `komptine opening load`.",
)
@click.option(
    "--assumptions",
    type=click.Path(dir_okay=False),
    default=None,
    help="Markdown file listing the draft and the assumptions to confirm.",
)
@click.pass_context
def opening_draft_cmd(
    ctx: click.Context, xbrl_file: str, output: str, assumptions: str | None
) -> None:
    """Draft the opening entry from last year's filed balance sheet (CBSO XBRL).

    Each rubric of the filing is booked on one default account, checked against
    komptine's own PCMN→rubric tables; the draft reproduces every filed rubric and
    balances. Lump sums that could hide several accounts are listed as
    assumptions. Refuses what `bnb import-prior` refuses (another enterprise or
    model, a balance sheet not read whole, a year BNB-filed in komptine). Writes no
    entry: review the CSV, then `komptine opening load`.
    """
    from komptine.bnb_import import check_filing, missing_accounts, opening_draft, parse_cbso_xbrl
    from komptine.exceptions import KomptineError

    conn = _get_conn(ctx)
    try:
        try:
            filed = parse_cbso_xbrl(xbrl_file)
            check_filing(conn, filed, exercise=None)
            draft = opening_draft(filed)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        missing = missing_accounts(conn, draft)
    finally:
        conn.close()
    Path(output).write_text(draft.to_csv(), encoding="utf-8")
    if assumptions:
        Path(assumptions).write_text(draft.to_markdown(), encoding="utf-8")
    for line in draft.lines:
        click.echo(
            f"  {line.account_code:<6} {line.debit:>14,.2f} {line.credit:>14,.2f}"
            f"  {line.rubric:<6} {line.label}"
        )
    click.echo(f"  {'total':<6} {draft.total_debit:>14,.2f} {draft.total_credit:>14,.2f}")
    click.echo(f"Written: {output} — opening date {draft.opening_date}")
    click.echo(f"Assumptions to confirm ({len(draft.assumptions)}):")
    for text in draft.assumptions:
        click.echo(f"  - {text}")
    if missing:
        click.echo("Accounts to create first:")
        for line, parent in missing:
            parent_opt = f" --parent {parent}" if parent else ""
            click.echo(
                f'  komptine accounts add {line.account_code} "{line.label}" {line.account_type}'
                f"{parent_opt}"
            )
    click.echo(f"Then: komptine opening load {output} --date {draft.opening_date}")


# --- auth commands ---


@main.group()
def auth() -> None:
    """Manage authentication users."""


def _revoke_credentials(username: str, *, tokens: bool) -> tuple[int, int] | None:
    """Revoke ``username``'s sessions and unused login links, and its API tokens if ``tokens``.

    Returns ``(sessions, API tokens)`` revoked. Best-effort: the users file has
    already changed, so an unreachable database is warned about (None), never
    allowed to undo that change.
    """
    from komptine.auth import revoke_all_sessions, revoke_user_tokens
    from komptine.db import get_connection

    try:
        conn = get_connection()
        try:
            sessions = revoke_all_sessions(conn, username)
            api_tokens = revoke_user_tokens(conn, username) if tokens else 0
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- warn, do not undo the users file
        what = "sessions, login links and API tokens" if tokens else "sessions and login links"
        click.echo(
            f"Warning: could not revoke the {what} of '{username}' ({exc}): they may still "
            "work until they expire.",
            err=True,
        )
        return None
    return sessions, api_tokens


@auth.command("add-user")
@click.argument("username")
@click.option("--superuser", is_flag=True, help="Grant superuser role (default is normal user).")
@click.option(
    "--role",
    type=click.Choice(["superuser", "user", "fiscaliste", "lecteur"]),
    default=None,
    help=(
        "Role to assign. 'fiscaliste' = annual-accounts-only viewer; "
        "'lecteur' = read-only API reader "
        "(14 read routes, no dashboard). Overrides --superuser."
    ),
)
def auth_add_user(username: str, superuser: bool, role: str | None) -> None:
    """Add or update a user (prompts for password).

    Updating a user signs it out everywhere: its sessions and the login links it
    has not used yet stop working (its API tokens stay: they do not depend on the
    password). A name new to this users file revokes nothing: this file need not be
    the one the server reads, which may hold the name. The command lists what still
    signs in under that name in the database — sessions, API tokens, unused login
    links — and how to revoke each, for credentials an earlier user left.
    """
    from komptine.auth import _normalize_entry, hash_password, load_users, save_users

    password = click.prompt("Password", hide_input=True, confirmation_prompt=True)
    users = load_users()
    if role is None:
        role = "superuser" if superuser else "user"
    existing = users.get(username)
    if existing is not None:
        entry = _normalize_entry(existing)
        entry["password"] = hash_password(password)
        entry["role"] = role
        users[username] = entry
    else:
        users[username] = {"password": hash_password(password), "role": role}
    save_users(users)
    from komptine.auth import _users_file_path

    click.echo(f"User '{username}' ({role}) saved to {_users_file_path().resolve()}")

    if existing is None:
        _report_active_credentials(username)
        return
    # A password reset must cut off anyone holding the old credential, a link
    # included; API tokens do not depend on the password and stay.
    revoked = _revoke_credentials(username, tokens=False)
    if revoked is None:
        return
    sessions, _api_tokens = revoked
    click.echo(
        f"Signed '{username}' out everywhere: {sessions} session(s) revoked, and its unused "
        "login links no longer work."
    )


def _report_active_credentials(username: str) -> None:
    """List what still signs in as ``username``, a name new to this users file; revoke nothing.

    The users file written need not be the server's: on a Turso company the server reads
    its own, which may hold the name, and its user's API token is an integration's. So
    nothing is revoked; credentials an earlier user of the name left are shown with the
    command that revokes each. An unreachable database is warned about.
    """
    from komptine.auth import active_credentials
    from komptine.db import get_connection

    try:
        conn = get_connection()
        try:
            found = active_credentials(conn, username)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- the users file is written: report, do not undo
        click.echo(
            f"Warning: could not read what still signs in as '{username}' ({exc}).", err=True
        )
        return
    sessions, tokens, links = found["sessions"], found["api_tokens"], found["login_links"]
    if not (sessions or tokens or links):
        return
    click.echo(
        f"'{username}' is new in this users file: nothing was revoked. The database still holds "
        f"what signs in as '{username}' — the server's user of that name, or an earlier one's:"
    )
    if sessions:
        click.echo(
            f"  {len(sessions)} session(s): `komptine auth add-user {username}` once more signs "
            f"'{username}' out everywhere"
        )
    for t in tokens:
        click.echo(f"  API token #{t['id']} ({t['label']}): `komptine token revoke {t['id']}`")
    if links:
        click.echo(
            f"  {len(links)} unused login link(s): `komptine auth revoke-links --user {username} "
            '--by <you> --reason "<why>"`'
        )
    click.echo("Revoke them only if an earlier user of the name left them.")


@auth.command("remove-user")
@click.argument("username")
def auth_remove_user(username: str) -> None:
    """Remove a user, and revoke its sessions, unused login links and API tokens."""
    from komptine.auth import load_users, save_users

    users = load_users()
    if username not in users:
        raise click.ClickException(f"User '{username}' not found")
    del users[username]
    save_users(users)
    click.echo(f"User '{username}' removed.")
    # Refused while the user is absent, they would work again for a new user of the name.
    revoked = _revoke_credentials(username, tokens=True)
    if revoked is not None:
        sessions, api_tokens = revoked
        click.echo(
            f"Revoked {sessions} session(s), {api_tokens} API token(s) and the unused login "
            f"links of '{username}'."
        )


@auth.command("set-role")
@click.argument("username")
@click.argument("role", type=click.Choice(["superuser", "user", "fiscaliste", "lecteur"]))
def auth_set_role(username: str, role: str) -> None:
    """Change a user's role to 'superuser', 'user', 'fiscaliste' or 'lecteur'."""
    from komptine.auth import _normalize_entry, load_users, save_users

    users = load_users()
    if username not in users:
        raise click.ClickException(f"User '{username}' not found")
    entry = _normalize_entry(users[username])
    entry["role"] = role
    users[username] = entry
    save_users(users)
    click.echo(f"User '{username}' role set to '{role}'.")


@auth.command("list-users")
def auth_list_users() -> None:
    """List configured users with their roles."""
    from komptine.auth import _normalize_entry, load_users

    users = load_users()
    if not users:
        click.echo("No users configured. Auth is disabled.")
        return
    for name in sorted(users):
        role = _normalize_entry(users[name]).get("role", "superuser")
        click.echo(f"  {name}  ({role})")


_LOGIN_LINK_HOURS = 7 * 24


def _login_link_url(conn, username: str, *, base_url: str, hours: int) -> str:
    from komptine.auth import LOGIN_LINK_PATH, issue_login_link

    token = issue_login_link(conn, username, hours=hours)
    return f"{base_url.rstrip('/')}{LOGIN_LINK_PATH}{token}"


@auth.command("login-link")
@click.argument("username")
@click.option(
    "--hours",
    default=_LOGIN_LINK_HOURS,
    show_default=True,
    type=int,
    help="How long the link stays valid if unused.",
)
@click.option(
    "--base-url",
    default="http://127.0.0.1:8000",
    show_default=True,
    help="Where the dashboard answers.",
)
@click.pass_context
def auth_login_link(ctx: click.Context, username: str, hours: int, base_url: str) -> None:
    """Print a one-time link that signs USERNAME in to the dashboard, no password asked.

    The link works once. Anyone holding it can sign in as USERNAME until it is
    used or expires: give it to that person only.
    """
    conn = _get_conn(ctx)
    try:
        url = _login_link_url(conn, username, base_url=base_url, hours=hours)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    click.echo(f"One-time login link for {username} (valid {hours} h, works once):")
    click.echo(f"  {url}")


@auth.command("revoke-links")
@click.option("--user", "holder", default=None, help="Whose links (default: every user's).")
@click.option("--by", "username", required=True, help="Who revokes them (audited).")
@click.option("--reason", required=True, help="Why, e.g. 'a link was shared by mistake' (audited).")
@click.pass_context
def auth_revoke_links(ctx: click.Context, holder: str | None, username: str, reason: str) -> None:
    """Revoke the login links not used yet, of one user or of every user; audited.

    A revoked link is kept, and never signs anyone in. A session already opened
    with a link stays: `komptine auth add-user USER` signs USER out everywhere.
    """
    from komptine.auth import revoke_login_links
    from komptine.exceptions import KomptineError

    conn = _get_conn(ctx)
    try:
        try:
            links = revoke_login_links(conn, holder=holder, username=username, reason=reason)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()
    click.echo(f"Revoked {len(links)} unused login link(s) of {holder or 'every user'}.")
    for link in links:
        click.echo(
            f"  #{link['id']}  {link['username']}  issued {link['created_at']}, "
            f"valid until {link['expires_at']}"
        )


# --- local mode: setup ---


@main.command("setup")
@click.argument("slug")
@click.option("--company-name", required=True, help="Exact registered name, e.g. 'Dupont SRL'.")
@click.option(
    "--legal-form",
    required=True,
    help="'kap' = with capital (SA/NV); 'app' = without capital (SRL/BV, SC/CV, SNC/VOF,"
    " SComm/CommV). Or the form's own name (SRL, BV, SA, NV, SC, CV, SNC, VOF, SComm, CommV),"
    " which records the form too: an SNC/VOF or an SComm/CommV is named, never just 'app'."
    " PP (EI, eenmanszaak, sole-proprietor) keeps books only, without corporate or personal tax.",
)
@click.option("--vat-number", default=None, help="Belgian VAT number, e.g. BE0123456749.")
@click.option(
    "--enterprise-number",
    default=None,
    help="Enterprise number (0123456749); required when the company has no VAT number.",
)
@click.option(
    "--username",
    default="admin",
    show_default=True,
    help="First dashboard user (superuser).",
)
@click.option(
    "--workspaces",
    default=None,
    type=click.Path(file_okay=False),
    help="Folder holding company workspaces (default: $KOMPTINE_WORKSPACES or ~/komptine).",
)
@click.option(
    "--vat-regime",
    type=click.Choice(["quarterly", "monthly", "mixed", "franchise", "exempt"]),
    default=None,
    help="How the company files its VAT (required with --vat-number): quarterly or monthly"
    " returns, mixed (partly exempt, with a pro-rata deduction), franchise (small business)"
    " or exempt. komptine prepares quarterly returns only.",
)
@click.option(
    "--vat-start",
    default=None,
    help="First quarter whose VAT return komptine prepares, e.g. 2026-Q3 (default: the "
    "current quarter; a quarterly filer with a VAT number only).",
)
@click.option(
    "--no-vat-filing",
    is_flag=True,
    help="An accountant keeps filing the VAT returns: komptine only checks them.",
)
def setup(
    slug: str,
    company_name: str,
    legal_form: str,
    vat_number: str | None,
    enterprise_number: str | None,
    username: str,
    workspaces: str | None,
    vat_regime: str | None,
    vat_start: str | None,
    no_vat_filing: bool,
) -> None:
    """Create a company's local workspace: database, documents folder, first user.

    SLUG names the company in every later command: `compta SLUG …` (with uv, from the
    checkout: `uv run compta SLUG …`).
    Safe to run again: it only adds what is missing, and puts the VAT returns in the
    mode this run's VAT options ask for (give them again).
    """
    from komptine.exceptions import KomptineError
    from komptine.workspace import create_workspace, vat_mode_text, workspaces_root

    try:
        result = create_workspace(
            slug,
            company_name=company_name,
            legal_form=legal_form,
            vat_number=vat_number,
            enterprise_number=enterprise_number,
            username=username,
            root=Path(workspaces).expanduser() if workspaces else None,
            vat_regime=vat_regime,
            vat_start=vat_start,
            vat_filing=not no_vat_filing,
        )
    except KomptineError as exc:
        raise click.ClickException(str(exc)) from exc
    ws = result.workspace
    click.echo(f"Workspace: {ws.path.as_posix()}")
    click.echo(f"  created: {', '.join(result.created) or 'nothing new'}")
    if result.migrations:
        click.echo(f"  migrations applied: {len(result.migrations)}")
    click.echo(f"  accounts seeded: {result.accounts_seeded}")
    numbers = " · ".join(n for n in (result.vat_number, result.enterprise_number) if n)
    click.echo(f"  company: {company_name} · {numbers} · legal form {legal_form}")
    from komptine.company import legal_form_setting

    if legal_form_setting(legal_form)[0] == "pp":
        click.echo(
            "  Sole proprietor, books only. No corporate filings or personal tax calculation."
        )
    for key, (old, new) in result.corrected.items():
        click.echo(f"  corrected {key}: {old} → {new or '— (removed)'}")
    click.echo(f"  dashboard user: {result.username}")
    click.echo(f"  {vat_mode_text(result)}")
    click.echo("Next:")
    if ws.path.parent.resolve() != workspaces_root().resolve():
        click.echo(f"  set KOMPTINE_WORKSPACES={ws.path.parent.as_posix()} so that compta finds it")
    click.echo(f"  compta {slug} serve      # prints a one-time login link")
    click.echo(f"  (with uv, from the {display_name()} checkout: uv run compta {slug} serve)")


@main.command("demo")
@click.option("--slug", default="demo", show_default=True, help="Name of the demo's workspace.")
@click.option(
    "--year",
    type=int,
    default=None,
    help="Calendar year of the demo's books (default: last year, the one being closed).",
)
@click.option(
    "--workspaces",
    default=None,
    type=click.Path(file_okay=False),
    help="Folder holding company workspaces (default: $KOMPTINE_WORKSPACES or ~/komptine).",
)
def demo_company(slug: str, year: int | None, workspaces: str | None) -> None:
    """Create an invented company with one year of books, to look at komptine before using it.

    Alpha Conseil SRL does not exist: its statements, its invoices and its figures are made
    up. The command writes what a human would hand over (twelve bank statements, the year's
    e-invoices), then keeps the books with the playbook's own commands, printed one by one:
    bank import, invoices, matching, booking, the four VAT returns, the year end, the tax
    computation and a tax advice. No AI and no network are used.

    Refused when the workspace exists. To remove the demo, delete its folder.
    """
    from komptine import demo
    from komptine.exceptions import KomptineError
    from komptine.workspace import workspaces_root

    try:
        result = demo.build(
            slug,
            year=year,
            root=Path(workspaces).expanduser() if workspaces else None,
            say=click.echo,
        )
    except (KomptineError, demo.DemoError) as exc:
        raise click.ClickException(str(exc)) from exc
    ws = result.workspace
    accounts = result.facts["accounts"]
    click.echo("")
    click.echo(f"Done: {result.commands} commands kept the books of {result.year}.")
    click.echo(
        f"  turnover {accounts['turnover']} · result before tax {accounts['result_before_tax']}"
        f" · corporate tax {accounts['tax']} · balance sheet {accounts['balance_sheet_total']}"
    )
    click.echo(f"  workspace: {ws.path.as_posix()} (delete this folder to remove the demo)")
    click.echo("Next:")
    if ws.path.parent.resolve() != workspaces_root().resolve():
        click.echo(f"  set KOMPTINE_WORKSPACES={ws.path.parent.as_posix()} so that compta finds it")
    click.echo(f"  compta {slug} serve                # the dashboard, by a one-time login link")
    click.echo(f"  compta {slug} doctor --year {result.year}   # where the books stand")
    click.echo(f"  (with uv, from the {display_name()} checkout: uv run compta {slug} serve)")


# --- company settings ---


@main.group()
def company() -> None:
    """The company's own settings: identity, contact, and the lists it adds to komptine's."""


@company.command("show")
@click.pass_context
def company_show(ctx: click.Context) -> None:
    """Show the company's settings and what each export still misses."""
    from komptine.company import SETTINGS, load_company, missing_for_exports

    conn = _get_conn(ctx)
    try:
        settings = load_company(conn)
    finally:
        conn.close()
    width = max(len(s.shown_label) for s in SETTINGS)
    for setting in SETTINGS:
        value = settings[setting.key]
        if setting.key == "legal_form_code" and value:
            from komptine.bnb import legal_form_label

            value = f"{legal_form_label(value, 'fr')} / {legal_form_label(value, 'nl')} ({value})"
        click.echo(f"  {setting.shown_label:<{width}}  {value or '—'}")
    missing = missing_for_exports(settings)
    for export, keys in missing.items():
        click.echo(f"  ! {export} still needs: {', '.join(keys)}")


@company.command("set")
@click.option("--name", default=None, help="Exact registered name.")
@click.option(
    "--legal-form",
    default=None,
    help="'kap' (with capital: SA/NV), 'app' (without capital: SRL/BV, SC/CV, SNC/VOF,"
    " SComm/CommV), the form's own name (SRL, SComm, VOF…) or PP (sole proprietor, books only).",
)
@click.option("--vat-number", default=None, help="Belgian VAT number (BE0123456749).")
@click.option(
    "--vat-regime",
    type=click.Choice(["quarterly", "monthly", "mixed", "franchise", "exempt"]),
    default=None,
    help="How the company files its VAT; any but quarterly stops komptine's VAT returns.",
)
@click.option("--enterprise-number", default=None, help="Enterprise number (0123456749).")
@click.option("--street", "address_street", default=None, help="Street and number.")
@click.option("--postal-code", "address_postal", default=None)
@click.option("--city", "address_city", default=None)
@click.option("--region", "address_region", default=None)
@click.option("--country", "address_country", default=None, help="ISO code, e.g. BE.")
@click.option("--contact-first-name", "contact_first", default=None)
@click.option("--contact-last-name", "contact_last", default=None)
@click.option("--contact-email", "contact_email", default=None)
@click.option("--contact-phone", "contact_phone", default=None)
@click.option(
    "--no-vat-number",
    is_flag=True,
    help=(
        "The company has no VAT number: remove the recorded one (and stop komptine's VAT returns)."
    ),
)
@click.option(
    "--card-payment-ibans",
    "card_payment_ibans",
    default=None,
    help="IBANs a card-payment processor pays out from, comma-separated: never learnt as an "
    "entity's IBAN.",
)
@click.option(
    "--no-card-payment-ibans", is_flag=True, help="Remove the recorded card-payment IBANs."
)
@click.option(
    "--year-end",
    "financial_year_end",
    default=None,
    metavar="MM-DD",
    help="The day the financial year closes, as the statutes set it: the last day of a month "
    "(06-30). Without it, 12-31. Needs --basis; refused once a year is closed or filed.",
)
@click.option(
    "--basis", default=None, help="What sets the closing date: the article of the statutes."
)
@click.option(
    "--journal-source",
    "journal_source",
    default=None,
    help="Tag of the accountants' journal archive, when it is not accountant_journal.",
)
@click.option(
    "--ticketing-platform",
    "ticketing_platform",
    default=None,
    help="The platform that sells the company's tickets: the counterparty of the payout "
    "import's documents (import stripe-payouts).",
)
@click.option(
    "--ticket-document-prefix",
    "ticket_document_prefix",
    default=None,
    help="Letters and digits the payout import (import stripe-payouts) puts before its "
    "documents' numbers: PREFIX-<charge>, PREFIX-R-<charge> for a refund. A company that "
    "imported payouts before records the prefix its documents carry.",
)
@click.option(
    "--ticket-item-natures",
    "ticket_item_natures",
    default=None,
    help="WORDS=NATURE pairs, comma-separated: words of the company's ticket items and the "
    "VAT nature they give (access, accommodation or donation) in the payout import, besides "
    "komptine's own words for those categories. Replaces the recorded list.",
)
@click.option("--no-ticket-item-natures", is_flag=True, help="Remove the recorded item words.")
@click.option(
    "--place-names",
    "place_names",
    default=None,
    help="Place names, comma-separated, that grouping counterparties (POST /entities/aggregate) "
    "strips from the end of a name, besides Belgium's large towns. Replaces the recorded list.",
)
@click.option("--no-place-names", is_flag=True, help="Remove the recorded place names.")
@click.option(
    "--fiche-fee-accounts",
    "fiche_fee_accounts",
    default=None,
    help="Account codes, comma-separated, whose payments are fees for the 281.50 slips "
    "besides 603x, 615x and 618x: a chart that books fees elsewhere. Replaces the recorded "
    "list.",
)
@click.option(
    "--no-fiche-fee-accounts", is_flag=True, help="Remove the recorded 281.50 fee accounts."
)
@click.option(
    "--fiche-non-fee-accounts",
    "fiche_non_fee_accounts",
    default=None,
    help="Account codes under 603, 615 or 618, comma-separated, that hold no fees for the "
    "281.50 slips: a director's remuneration booked elsewhere than 6185, which goes on a "
    "281.20. Replaces the recorded list.",
)
@click.option(
    "--no-fiche-non-fee-accounts",
    is_flag=True,
    help="Remove the recorded 281.50 non-fee accounts.",
)
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def company_set(
    ctx: click.Context,
    username: str,
    basis: str | None,
    no_vat_number: bool,
    no_card_payment_ibans: bool,
    no_ticket_item_natures: bool,
    no_place_names: bool,
    no_fiche_fee_accounts: bool,
    no_fiche_non_fee_accounts: bool,
    **options: str | None,
) -> None:
    """Record company settings (validated and audited); only the options given change."""
    from komptine.company import FRANCHISE_VAT_REMINDER, load_company, set_company
    from komptine.exceptions import KomptineError

    changes: dict[str, str | None] = {
        key: value for key, value in options.items() if value is not None
    }
    for flag, key, option in (
        (no_vat_number, "vat_number", "--vat-number"),
        (no_card_payment_ibans, "card_payment_ibans", "--card-payment-ibans"),
        (no_ticket_item_natures, "ticket_item_natures", "--ticket-item-natures"),
        (no_place_names, "place_names", "--place-names"),
        (no_fiche_fee_accounts, "fiche_fee_accounts", "--fiche-fee-accounts"),
        (no_fiche_non_fee_accounts, "fiche_non_fee_accounts", "--fiche-non-fee-accounts"),
    ):
        if flag:
            if key in changes:
                raise click.ClickException(f"{option} and --no-{option[2:]} contradict each other")
            changes[key] = None
    conn = _get_conn(ctx)
    try:
        try:
            changed = set_company(conn, changes, username=username, basis=basis)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        company = load_company(conn)
        conn.commit()
    finally:
        conn.close()
    if company["vat_regime"] == "franchise" and not company["vat_number"]:
        click.echo(FRANCHISE_VAT_REMINDER, err=True)
    if not changed:
        click.echo("Nothing changed: the values were already recorded.")
    for key, (old, new) in changed.items():
        click.echo(f"  {key}: {old or '—'} → {new or '— (removed)'}")


# --- token commands ---


@main.group()
def token() -> None:
    """Manage API tokens."""


@token.command("issue")
@click.argument("username")
@click.argument("label")
@click.pass_context
def token_issue(ctx: click.Context, username: str, label: str) -> None:
    """Issue a new API token for a user."""
    from komptine.auth import issue_token

    conn = _get_conn(ctx)
    try:
        token_record, plaintext = issue_token(conn, username, label)
        click.echo(f"Token issued for '{username}' (label: {label})")
        click.echo(f"Token ID: {token_record['id']}")
        click.echo(f"Token value (shown once): {plaintext}")
    finally:
        conn.close()


@token.command("revoke")
@click.argument("token_id", type=int)
@click.pass_context
def token_revoke(ctx: click.Context, token_id: int) -> None:
    """Revoke an API token by ID."""
    from komptine.auth import revoke_token

    conn = _get_conn(ctx)
    try:
        revoke_token(conn, token_id)
        click.echo(f"Token {token_id} revoked.")
    finally:
        conn.close()


@token.command("list")
@click.option("--user", default=None, help="Filter by username.")
@click.pass_context
def token_list(ctx: click.Context, user: str | None) -> None:
    """List API tokens."""
    from komptine.auth import list_tokens

    conn = _get_conn(ctx)
    try:
        tokens = list_tokens(conn, username=user)
        if not tokens:
            click.echo("No tokens found.")
            return
        for t in tokens:
            status = "REVOKED" if t["revoked_at"] else "active"
            click.echo(f"  [{t['id']}] {t['username']} -- {t['label']} ({status})")
    finally:
        conn.close()


def _build_uvicorn_log_config(log_file: str) -> dict:
    """Build a uvicorn LOGGING_CONFIG with two tiers.

    stderr (journalctl): WARNING+ only — keeps the journal lean.
    log file:            DEBUG — full detail for troubleshooting.

    Survives worker forks because uvicorn applies log_config inside each worker.
    """
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "default": {
                "fmt": "%(asctime)s %(levelprefix)s %(message)s",
                "use_colors": None,
                "()": "uvicorn.logging.DefaultFormatter",
            },
            "access": {
                "fmt": (
                    "%(asctime)s %(levelprefix)s %(client_addr)s - "
                    '"%(request_line)s" %(status_code)s'
                ),
                "()": "uvicorn.logging.AccessFormatter",
            },
            "file": {
                "format": "%(asctime)s %(levelname)-7s %(name)s [%(process)d]: %(message)s",
            },
        },
        "handlers": {
            "default": {
                "formatter": "default",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stderr",
                "level": "WARNING",
            },
            "access": {
                "formatter": "access",
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
            },
            "file": {
                "formatter": "file",
                "class": "logging.handlers.RotatingFileHandler",
                "filename": log_file,
                "maxBytes": 10 * 1024 * 1024,
                "backupCount": 5,
                "level": "DEBUG",
            },
        },
        "loggers": {
            "uvicorn": {
                "handlers": ["default", "file"],
                "level": "INFO",
                "propagate": False,
            },
            "uvicorn.error": {
                "level": "INFO",
            },
            "uvicorn.access": {
                "handlers": ["access", "file"],
                "level": "INFO",
                "propagate": False,
            },
            "komptine": {
                "handlers": ["default", "file"],
                "level": "DEBUG",
                "propagate": False,
            },
        },
        "root": {
            "handlers": ["default", "file"],
            "level": "WARNING",
        },
    }


# --- entities commands ---


@main.group()
def entities() -> None:
    """Entity management commands."""


@entities.command("export")
@click.argument("output", type=click.Path())
@click.option(
    "--ids",
    default=None,
    help="Comma-separated entity IDs to export (default: all).",
)
@click.pass_context
def entities_export(ctx: click.Context, output: str, ids: str | None) -> None:
    """Export entities with aliases, VAT numbers, IBANs, and rules to JSON."""
    import json

    from komptine.entity_transfer import export_entities

    conn = _get_conn(ctx)
    try:
        entity_ids = [int(x.strip()) for x in ids.split(",") if x.strip()] if ids else None
        data = export_entities(conn, entity_ids=entity_ids)
        with open(output, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        count = len(data["entities"])
        click.echo(f"Exported {count} entities to {output}")
    finally:
        conn.close()


@entities.command("import")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--dry-run", is_flag=True, default=False, help="Preview changes without writing.")
@click.pass_context
def entities_import(ctx: click.Context, input_file: str, dry_run: bool) -> None:
    """Import entities from a JSON export file."""
    import json

    from komptine.entity_transfer import import_entities

    def _progress(current: int, total: int, label: str) -> None:
        if total:
            click.echo(f"  [{current}/{total}] {label}", err=True)
        else:
            click.echo(f"  {label}", err=True)

    conn = _get_conn(ctx)
    try:
        with open(input_file, encoding="utf-8") as f:
            data = json.load(f)
        if dry_run:
            click.echo("DRY RUN — no changes will be written", err=True)
        result = import_entities(conn, data, dry_run=dry_run, progress=_progress)
        prefix = "[dry-run] " if dry_run else ""
        click.echo(
            f"{prefix}Created {result.entities_created}, "
            f"matched {result.entities_matched}, "
            f"remapped {result.entities_remapped}"
        )
        click.echo(
            f"{prefix}Aliases: +{result.aliases_added} (skipped {result.aliases_skipped})  "
            f"VAT: +{result.vat_numbers_added} (skipped {result.vat_numbers_skipped})  "
            f"IBANs: +{result.ibans_added} (skipped {result.ibans_skipped})  "
            f"Rules: +{result.rules_added} (skipped {result.rules_skipped})"
        )
        for w in result.warnings:
            click.echo(f"  ⚠ {w}")
        if result.id_map:
            remapped = {s: t for s, t in result.id_map.items() if s != t}
            if remapped:
                click.echo(f"{prefix}ID remappings:")
                for src, tgt in remapped.items():
                    click.echo(f"  {src} → {tgt}")
    finally:
        conn.close()


# --- serve command ---


def _sole_superuser() -> str | None:
    """The users file's only superuser, if it has exactly one."""
    from komptine.auth import _normalize_entry, load_users

    names = [
        name
        for name, entry in load_users().items()
        if _normalize_entry(entry).get("role", "superuser") == "superuser"
    ]
    return names[0] if len(names) == 1 else None


@main.command()
@click.option(
    "--host",
    default=None,
    help="Bind address (default: 127.0.0.1 in local mode, all interfaces otherwise).",
)
@click.option("--port", default=8000, type=int, help="Port to listen on (default: 8000).")
@click.option(
    "--log-file",
    default=None,
    type=click.Path(),
    help=(
        "Log file path (DEBUG level). Defaults to $KOMPTINE_LOG_FILE, then the workspace's "
        "logs/ in local mode, else /var/log/komptine/<company>.log."
    ),
)
@click.option(
    "--reload", is_flag=True, default=False, help="Enable auto-reload (dev mode, single worker)."
)
@click.option(
    "--workers",
    default=None,
    type=int,
    help="Worker processes (default: 1 in local mode, else 3; ignored with --reload).",
)
@click.pass_context
def serve(
    ctx: click.Context,
    host: str | None,
    port: int,
    log_file: str | None,
    reload: bool,
    workers: int | None,
) -> None:
    """Start the REST API and web dashboard.

    In local mode it listens on 127.0.0.1 only and prints a one-time login link
    for the workspace's superuser. Bound to another address, or reached under a
    name KOMPTINE_ALLOWED_HOSTS admits beyond the loopback (a reverse proxy's), it is
    a server: the session cookie is Secure (serve it over HTTPS) and no link is
    printed.
    """
    import re

    import uvicorn

    from komptine.auth import (
        SERVE_HOST_ENV,
        auth_enabled,
        is_loopback_host,
        keep_auth_on,
        load_users,
        local_allowed_hosts,
        reachable_on_loopback_only,
    )
    from komptine.db import is_local, local_db_path
    from komptine.db import migrate as apply_migrations

    local = is_local()
    if not local and not auth_enabled() and os.environ.get("KOMPTINE_AUTH") != "0":
        # A server without users would open every page to every caller as a
        # superuser. Refuse; an open development server says so with KOMPTINE_AUTH=0.
        raise click.ClickException(
            "No user in the users file (KOMPTINE_USERS_FILE): create one with "
            "`komptine auth add-user`, or set KOMPTINE_AUTH=0 for an open development server."
        )
    if host is None:
        host = "127.0.0.1" if local else "0.0.0.0"
    if workers is None:
        workers = 1 if local else 3
    # This computer alone: bound to the loopback, and admitting loopback names only.
    allowed = local_allowed_hosts()
    alone = reachable_on_loopback_only(host, allowed)
    if is_loopback_host(host):
        public = ", ".join(name for name in allowed if not is_loopback_host(name))
        reach = f"KOMPTINE_ALLOWED_HOSTS ({public})"
    else:
        reach = f"--host {host}"
    if local and not alone and not (auth_enabled() and load_users()):
        raise click.ClickException(
            f"{reach} opens the dashboard to other computers: create a user first "
            "(komptine auth add-user) or keep the default 127.0.0.1."
        )
    if local and host in ("0.0.0.0", "::"):
        # Every address of this computer answers: only the operator knows the names the
        # dashboard is reached by, and admitting any name would let a page that rebinds
        # its own domain to this computer reach it.
        if not (os.environ.get("KOMPTINE_ALLOWED_HOSTS") or "").strip():
            raise click.ClickException(
                f"--host {host} answers on every address of this computer: name the host "
                "names the dashboard is reached by in KOMPTINE_ALLOWED_HOSTS (e.g. "
                "KOMPTINE_ALLOWED_HOSTS=compta.example.org), or bind one address."
            )
    elif local and host not in ("127.0.0.1", "localhost"):
        # The app's trusted-host guard must admit the address it is now reached by.
        os.environ.setdefault("KOMPTINE_ALLOWED_HOSTS", f"127.0.0.1,localhost,{host}")
    # The app reads the bind: the plain-http allowances of local mode hold on loopback only.
    os.environ[SERVE_HOST_ENV] = host
    # Started with users, the server keeps auth on whatever later happens to the users file
    # (its workers inherit the flag).
    keep_auth_on()

    conn = get_connection()
    try:
        # Apply pending migrations in the parent process, before workers fork. One that
        # fails stops the server: it served a database half brought up to date, each page
        # failing on what the migration left out.
        try:
            applied = apply_migrations(conn, shipped_path("migrations"))
        except Exception as exc:
            raise click.ClickException(
                f"the database could not be brought up to date, so the server does not start: {exc}"
            ) from exc
        if applied:
            click.echo(f"  Applied {len(applied)} migration(s): {', '.join(applied)}")

        row = conn.execute("SELECT value FROM company_info WHERE key = 'name'").fetchone()
        company = row["value"] if row else None
    finally:
        conn.close()

    # Default log file: $KOMPTINE_LOG_FILE, the workspace's logs/ in local mode,
    # else /var/log/komptine/<slugified-company>.log
    if log_file is None:
        log_file = os.environ.get("KOMPTINE_LOG_FILE")
    if log_file is None and local:
        log_file = str(local_db_path().parent / "logs" / "komptine.log")
    if log_file is None:
        slug = re.sub(r"[^a-z0-9]+", "-", (company or "komptine").lower()).strip("-")
        log_file = f"/var/log/komptine/{slug}.log"

    if log_file:
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # e.g. the default /var/log/komptine/, which only root can create
            raise click.ClickException(
                f"Cannot create the log folder {Path(log_file).parent} ({exc.strerror}): create"
                " it for the service's user, or name the log file with --log-file or"
                " KOMPTINE_LOG_FILE."
            ) from None

    log_config = _build_uvicorn_log_config(log_file) if log_file else None

    click.echo(f"Starting {display_name()} API server on http://{host}:{port}")
    if company:
        click.echo(f"  Company: {company}")

    click.echo(f"  API docs: http://{host}:{port}/docs")
    click.echo(f"  Dashboard: http://{host}:{port}/dashboard/")
    if log_file:
        click.echo(f"  Log file: {log_file} (DEBUG level)")
    if local and alone:
        # A login link is a credential: printed only by a server this computer alone
        # reaches, never into the journal a server's output goes to.
        user = _sole_superuser()
        if user is None:
            click.echo("  Sign in: `komptine auth login-link <user>` prints a one-time link.")
        else:
            link_host = "localhost" if ":" in host else host  # ::1 is no host name in a URL
            conn = get_connection()
            try:
                url = _login_link_url(
                    conn, user, base_url=f"http://{link_host}:{port}", hours=_LOGIN_LINK_HOURS
                )
            finally:
                conn.close()
            click.echo(f"  Sign in as {user} — one-time link, valid 7 days: {url}")
    elif local:
        click.echo(
            f"  Sign in: {reach} makes the dashboard reachable from other computers, so no "
            "login link is printed (a server's output is kept). Run `komptine auth login-link "
            "<user> --base-url https://<its address>` in your own terminal. The session "
            "cookie is Secure: serve the dashboard over HTTPS."
        )
    click.echo("  Press Ctrl+C to stop.")
    if reload:
        click.echo("  Auto-reload enabled — code changes take effect automatically.")
        uvicorn.run(
            "komptine.api:create_app",
            factory=True,
            host=host,
            port=port,
            reload=True,
            reload_dirs=[str(Path(__file__).resolve().parent)],
            log_config=log_config,
        )
    else:
        click.echo(f"  Workers: {workers}")
        uvicorn.run(
            "komptine.api:create_app",
            factory=True,
            host=host,
            port=port,
            workers=workers,
            log_config=log_config,
            timeout_keep_alive=30,
            timeout_worker_healthcheck=30,
        )


# -------------------------------------------------------------------------
# Fixed assets (issue #5)
# -------------------------------------------------------------------------


@main.group()
def fa() -> None:
    """Fixed-asset register and depreciation commands."""


@fa.command("add")
@click.option("--label", required=True)
@click.option("--asset-account", "asset_account", required=True, help="PCMN code, e.g. 221")
@click.option("--depreciation-account", "depreciation_account", required=True, help="630x")
@click.option("--accumulated-account", "accumulated_account", required=True, help="2x9")
@click.option("--acquisition-date", "acquisition_date", required=True, help="YYYY-MM-DD")
@click.option("--cost", required=True, type=str)
@click.option("--life", "life_years", required=True, type=int, help="Useful life in years")
@click.option("--residual", default="0", help="Residual value (default 0)")
@click.option(
    "--prior-accumulated",
    "prior_accumulated",
    default="0",
    help="Accumulated depreciation already booked outside this system",
)
@click.option(
    "--prior-through-year",
    "prior_through_year",
    default=0,
    type=int,
    help="Last calendar year covered by --prior-accumulated (required when "
    "--prior-accumulated is non-zero)",
)
@click.option(
    "--rate",
    "depreciation_rate",
    default=None,
    type=float,
    help="Depreciation rate in percent (e.g. 3.00 for 3%). "
    "When set, annual = cost × rate / 100 instead of cost / life.",
)
@click.option(
    "--non-depreciable",
    is_flag=True,
    default=False,
    help="Asset never depreciates (e.g. PCMN class 220 land)",
)
@click.option("--notes", default=None)
@click.option(
    "--deduction-category",
    "deduction_category",
    default=None,
    type=click.Choice(["standard", "digital", "energy", "patent", "none"]),
    help="Cadre VI investment-deduction category ('none' = excluded, e.g. "
    "passenger cars). Unclassified assets use the ordinary draft rate and block the filing 275U.",
)
@click.option(
    "--full-first-year",
    "full_first_year",
    is_flag=True,
    default=False,
    help="Whole annuities instead of the pro rata shares: one in the year of acquisition, "
    "none in the year of disposal. A sole proprietor's choice: refused for a company "
    "(art. 196 §2 CIR92) and in the year the activity started.",
)
@click.pass_context
def fa_add(
    ctx: click.Context,
    label: str,
    asset_account: str,
    depreciation_account: str,
    accumulated_account: str,
    acquisition_date: str,
    cost: str,
    life_years: int,
    residual: str,
    prior_accumulated: str,
    prior_through_year: int,
    depreciation_rate: float | None,
    non_depreciable: bool,
    notes: str | None,
    deduction_category: str | None,
    full_first_year: bool,
) -> None:
    """Register a new fixed asset."""
    from decimal import Decimal

    from komptine.fixed_assets import add_asset

    conn = _get_conn(ctx)
    try:
        asset_id = add_asset(
            conn,
            label=label,
            asset_account=asset_account,
            depreciation_account=depreciation_account,
            accumulated_account=accumulated_account,
            acquisition_date=acquisition_date,
            acquisition_cost=Decimal(cost),
            useful_life_years=life_years,
            residual_value=Decimal(residual),
            prior_accumulated_depreciation=Decimal(prior_accumulated),
            prior_accumulated_through_year=prior_through_year,
            depreciation_rate=depreciation_rate,
            is_depreciable=not non_depreciable,
            notes=notes,
            deduction_category=deduction_category,
            full_first_year=full_first_year,
        )
        click.echo(f"Fixed asset created (ID: {asset_id})")
    finally:
        conn.close()


@fa.command("set-category")
@click.argument("asset_id", type=int)
@click.argument("category", type=click.Choice(["standard", "digital", "energy", "patent", "none"]))
@click.option("--reason", required=True, help="Why — cited from the invoice. Audited.")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def fa_set_category(
    ctx: click.Context, asset_id: int, category: str, reason: str, username: str
) -> None:
    """Set the Cadre VI investment-deduction category of an asset.

    'none' excludes the asset from the deduction entirely (e.g. passenger
    cars — art. 75 CIR92 — or a capitalised repair, which is no asset
    acquired « à l'état neuf », art. 68 CIR92).
    """
    from komptine.fixed_assets import get_asset, set_deduction_category

    conn = _corporate_conn(ctx)
    try:
        set_deduction_category(conn, asset_id, category, username=username, reason=reason)
        asset = get_asset(conn, asset_id)
        click.echo(f"Asset #{asset_id} ({asset.label}): deduction_category = {category}")
    finally:
        conn.close()


@fa.command("set-disposal-proceeds")
@click.argument("asset_id", type=int)
@click.argument("proceeds")
@click.option("--basis", required=True, help="The evidence: deed, invoice, price split. Audited.")
@click.option("--username", required=True, help="Who is recording it (audited).")
@click.pass_context
def fa_set_disposal_proceeds(
    ctx: click.Context, asset_id: int, proceeds: str, basis: str, username: str
) -> None:
    """Record the price a disposed asset fetched, excluding VAT.

    A disposal entry nets everything it sells, so a car's own loss or gain
    needs its own price: art. 66 §1 CIR92 limits it in the ratio of the
    depreciation accepted to the depreciation booked (BizTax 1205).
    """
    from komptine.fixed_assets import get_asset, set_disposal_proceeds

    conn = _get_conn(ctx)
    try:
        set_disposal_proceeds(conn, asset_id, proceeds, basis=basis, username=username)
        asset = get_asset(conn, asset_id)
        click.echo(f"Asset #{asset_id} ({asset.label}): disposal proceeds = {proceeds}")
    finally:
        conn.close()


@fa.command("set-vehicle")
@click.argument("asset_id", type=int)
@click.argument("vehicle_id", required=False)
@click.option("--unlink", is_flag=True, help="Remove the asset's vehicle link.")
@click.option("--reason", required=True, help="Why the asset is (or is no longer) this car.")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def fa_set_vehicle(
    ctx: click.Context,
    asset_id: int,
    vehicle_id: str | None,
    unlink: bool,
    reason: str,
    username: str,
) -> None:
    """Say which registered vehicle a fixed asset IS (art. 66 CIR92).

    The asset's depreciation is then capped at the vehicle's art. 66 rate and
    declared in BizTax 1205, like the vehicle's mapped expense accounts.
    """
    from komptine.vehicles import set_asset_vehicle

    if unlink == (vehicle_id is not None):
        raise click.UsageError("give a VEHICLE_ID, or --unlink — exactly one")
    conn = _get_conn(ctx)
    try:
        set_asset_vehicle(conn, asset_id, vehicle_id, username=username, reason=reason)
        click.echo(f"Asset #{asset_id}: vehicle = {vehicle_id or '—'}")
    finally:
        conn.close()


@fa.command("set-art75")
@click.argument("asset_id", type=int)
@click.argument("verdict", type=click.Choice(["ok", "partiel", "exclu", "a_verifier"]))
@click.option(
    "--kept",
    default=None,
    help="Share still opening the deduction (0..1). "
    "Defaults: ok=1, exclu=0, a_verifier=1; required for 'partiel'.",
)
@click.option("--basis", required=True, help="Why — cited from the pieces. Mandatory.")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.option("--occupant", default=None, help="Who holds the use of the asset.")
@click.option(
    "--occupant-type", default=None, help="particulier / societe / vacant / the company itself."
)
@click.pass_context
def fa_set_art75(
    ctx: click.Context,
    asset_id: int,
    verdict: str,
    kept: str | None,
    basis: str,
    username: str,
    occupant: str | None,
    occupant_type: str | None,
) -> None:
    """Record an asset's art. 75, 3° CIR92 cession-of-use verdict.

    The investment deduction is refused for assets whose right of use is ceded
    to another taxpayer (letting a dwelling to a private tenant, typically). A
    mixed asset keeps the deduction on its own share, so 'partiel' takes a
    fraction: --kept 0.5 for a building half of which is office.

    'a_verifier' computes as claimed but marks the asset unfinished: the 275U
    refuses to emit while any acquisition of the exercise is unresolved.
    """
    from komptine.fixed_assets import get_asset, set_deduction_verdict

    defaults = {"ok": "1", "exclu": "0", "a_verifier": "1"}
    if kept is None:
        if verdict == "partiel":
            raise click.UsageError("verdict 'partiel' requires --kept")
        kept = defaults[verdict]

    conn = _corporate_conn(ctx)
    try:
        set_deduction_verdict(
            conn,
            asset_id,
            verdict=verdict,
            kept_fraction=kept,
            basis=basis,
            username=username,
            occupant=occupant,
            occupant_type=occupant_type,
        )
        asset = get_asset(conn, asset_id)
        click.echo(f"Asset #{asset_id} ({asset.label}): art. 75, 3° = {verdict}, kept {kept}")
    finally:
        conn.close()


@fa.command("clear-art75")
@click.argument("asset_id", type=int)
@click.option("--reason", required=True, help="Why the verdict goes (audited).")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def fa_clear_art75(ctx: click.Context, asset_id: int, reason: str, username: str) -> None:
    """Drop an asset's art. 75, 3° CIR92 verdict: back to never assessed (retained in full)."""
    from komptine.exceptions import KomptineError
    from komptine.fixed_assets import clear_deduction_verdict

    conn = _corporate_conn(ctx)
    try:
        clear_deduction_verdict(conn, asset_id, username=username, reason=reason)
        click.echo(f"Asset #{asset_id}: art. 75, 3° verdict cleared")
    except KomptineError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@fa.command("set-recoverable-vat")
@click.argument("asset_id", type=int)
@click.argument("amount")
@click.pass_context
def fa_set_recoverable_vat(ctx: click.Context, asset_id: int, amount: str) -> None:
    """Override the input VAT netted out of an asset's depreciable base.

    AMOUNT is a Decimal, or 'clear' to fall back to the derived figure.

    Use '0' when the VAT was never deductible: non-deductible VAT is part of
    the acquisition value (art. 3:13 KB WVV), so the asset must depreciate the
    GROSS. The derivation cannot know this — it reads the rate off the invoice.
    """
    from decimal import Decimal

    from komptine.fixed_assets import get_asset, update_asset

    conn = _get_conn(ctx)
    try:
        value = None if amount.lower() in ("clear", "none", "null") else str(Decimal(amount))
        update_asset(conn, asset_id, recoverable_vat_override=value)
        asset = get_asset(conn, asset_id)
        shown = "derived" if value is None else value
        click.echo(
            f"Asset #{asset_id} ({asset.label}): recoverable VAT = {shown} "
            f"-> depreciable base {asset.net_acquisition_cost} of {asset.acquisition_cost}"
        )
    finally:
        conn.close()


@fa.command("set-first-year")
@click.argument("asset_id", type=int)
@click.argument("annuity", type=click.Choice(["full", "pro-rata"]))
@click.option("--username", required=True, help="Who chooses (audited).")
@click.pass_context
def fa_set_first_year(ctx: click.Context, asset_id: int, annuity: str, username: str) -> None:
    """Choose an asset's first annuity: 'full', or 'pro-rata' from the acquisition date.

    A company depreciates pro rata temporis in the year of acquisition (art. 196 §2
    CIR92), so 'full' is a sole proprietor's choice and is refused for a company. It is
    refused too in the year the activity started, where the first annuity is limited to
    the months of activity (Com.IR 92, n° 61/88 and 61/89). With 'full' the year of
    disposal charges nothing. The whole schedule follows: refused once the acquisition
    year is closed, and audited.
    """
    from komptine.fixed_assets import depreciation_schedule, get_asset, set_full_first_year

    conn = _get_conn(ctx)
    try:
        set_full_first_year(conn, asset_id, annuity == "full", username=username)
        asset = get_asset(conn, asset_id)
        schedule = ", ".join(
            f"{row.year}: {row.annual_depreciation}" for row in depreciation_schedule(asset)
        )
        click.echo(f"Asset #{asset_id} ({asset.label}): first annuity {annuity} -> {schedule}")
    finally:
        conn.close()


@fa.command("list")
@click.pass_context
def fa_list(ctx: click.Context) -> None:
    """List fixed assets."""
    from komptine.fixed_assets import list_assets

    conn = _get_conn(ctx)
    try:
        for a in list_assets(conn):
            click.echo(
                f"  #{a.id:3d}  {a.acquisition_date}  {a.label[:40]:<40s}  "
                f"{a.asset_account}  cost={a.acquisition_cost:>10}  "
                f"life={a.useful_life_years}y"
            )
    finally:
        conn.close()


@fa.command("show")
@click.argument("asset_id", type=int)
@click.pass_context
def fa_show(ctx: click.Context, asset_id: int) -> None:
    """Show the depreciation schedule for an asset."""
    from komptine.fixed_assets import depreciation_schedule, get_asset

    conn = _get_conn(ctx)
    try:
        asset = get_asset(conn, asset_id)
        if asset is None:
            raise click.ClickException(f"Asset {asset_id} not found")
        click.echo(f"Asset #{asset.id}: {asset.label}")
        click.echo(f"  Acquired:        {asset.acquisition_date}")
        click.echo(f"  Cost:            {asset.acquisition_cost}")
        click.echo(f"  Life:            {asset.useful_life_years} years")
        if asset.depreciation_rate is not None:
            click.echo(f"  Rate:            {asset.depreciation_rate}%")
        click.echo(f"  Residual:        {asset.residual_value}")
        if asset.first_annuity is not None:
            first = "pro rata temporis"
            if asset.full_first_year:
                first = "full annuity (none in the year of disposal)"
            click.echo(f"  First year:      {first}")
        click.echo(f"  Asset account:   {asset.asset_account}")
        click.echo(f"  Amort. account:  {asset.accumulated_account}")
        click.echo(f"  Expense account: {asset.depreciation_account}")
        click.echo("\n  Depreciation schedule:")
        click.echo(f"  {'Year':<6} {'Annual':>12} {'Accumulated':>14} {'NBV':>12}")
        for r in depreciation_schedule(asset):
            click.echo(
                f"  {r.year:<6} {r.annual_depreciation:>12} "
                f"{r.accumulated:>14} {r.net_book_value:>12}"
            )
    finally:
        conn.close()


@fa.command("import-csv")
@click.argument("csv_file", type=click.Path(exists=True))
@click.pass_context
def fa_import_csv(ctx: click.Context, csv_file: str) -> None:
    """Import an opening tableau d'amortissement from CSV."""
    from komptine.fixed_assets import import_register_csv

    conn = _get_conn(ctx)
    try:
        result = import_register_csv(conn, Path(csv_file))
        click.echo(f"Fixed assets imported: {result.inserted}")
        for w in result.warnings:
            click.echo(f"  WARNING: {w}")
    finally:
        conn.close()


@main.group("year-end")
def year_end() -> None:
    """Year end: unpaid invoices, stock, provisions and doubtful customers."""


def _year_end_accounts(pairs: tuple[str, ...]) -> dict[str, str]:
    accounts = {}
    for pair in pairs:
        document_id, sep, account = pair.partition("=")
        if not sep or not document_id.strip() or not account.strip():
            raise click.ClickException(f"--account takes DOCUMENT_ID=ACCOUNT, not {pair!r}")
        accounts[document_id.strip()] = account.strip()
    return accounts


def _echo_unpaid(doc, prefix: str = "") -> None:
    target = f"→ {doc.account_code} ({doc.account_source})" if doc.account_code else "→ no account"
    click.echo(
        f"{prefix}{doc.document_date}  {doc.document_number}  {doc.counterparty}  "
        f"{doc.unpaid} unpaid of {doc.gross}  {doc.trade_account} {target}  [{doc.document_id}]"
    )
    for payment in doc.later_payments:
        click.echo(
            f"{prefix}    paid {payment.amount} on {payment.tx_date}"
            f" (movement {payment.bank_transaction_id}, matched)"
        )
    if doc.blocker:
        click.echo(f"{prefix}    ! not booked: {doc.blocker}")
    elif doc.possible_payment is not None:
        click.echo(
            f"{prefix}    ? movement {doc.possible_payment} has this amount and counterparty and"
            f" is matched to nothing: if it pays this invoice, `komptine match manual"
            f" {doc.possible_payment} {doc.document_id} --username <you>`; if not, book the"
            f" invoice as unpaid with --document {doc.document_id}"
        )


@year_end.command("unpaid")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.pass_context
def year_end_unpaid(ctx: click.Context, year: int) -> None:
    """List the invoices of YEAR not paid at its closing date and not yet booked in it.

    For each: what is unpaid, the trade account (400 customers, 440 suppliers), the
    account its closing entry would take and where that comes from, and any payment
    made after the closing date and already matched. `year-end book-unpaid` books them.
    """
    from komptine.exceptions import KomptineError
    from komptine.open_items import unpaid_at_closing

    conn = _get_conn(ctx)
    try:
        try:
            unpaid = unpaid_at_closing(conn, year)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        if not unpaid:
            click.echo(f"Every invoice of {year} is paid at its closing date, or booked in it.")
            return
        for doc in unpaid:
            _echo_unpaid(doc)
        blocked = sum(1 for doc in unpaid if doc.blocker)
        click.echo(
            f"{len(unpaid)} invoice(s) unpaid on {closing_label(conn, year)} and not booked"
            f" in the year ({blocked} to book by hand or to give an account)."
        )
    finally:
        conn.close()


@year_end.command("book-unpaid")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.option(
    "--account",
    "accounts",
    multiple=True,
    metavar="DOCUMENT_ID=ACCOUNT",
    help="The account one invoice is for, where none is found or another is right (repeatable).",
)
@click.option("--document", "documents", multiple=True, help="Only this document (repeatable).")
@click.option("--dry-run", is_flag=True, help="Show what would be booked, write nothing.")
@click.option("--username", required=True, help="Who books them (audited).")
@click.pass_context
def year_end_book_unpaid(
    ctx: click.Context,
    year: int,
    accounts: tuple[str, ...],
    documents: tuple[str, ...],
    dry_run: bool,
    username: str,
) -> None:
    """Book the invoices of YEAR unpaid at its closing date, each on its trade account.

    One entry per invoice on 31 December: 400 against the sales account for a
    customer's, the cost account against 440 for a supplier's, for the unpaid gross
    amount, linked to the invoice (its VAT is read from it, at the invoice's date). A
    payment made after the closing date and already matched is turned into the
    settlement of that entry: its match removed (audited), its own entry moved to
    400 / 440. An invoice that cannot be booked this way is listed with the reason.
    Running it again books only what is new.
    """
    from komptine.exceptions import KomptineError
    from komptine.open_items import book_unpaid

    conn = _get_conn(ctx)
    try:
        try:
            result = book_unpaid(
                conn,
                year,
                username=username,
                accounts=_year_end_accounts(accounts),
                documents=list(documents) or None,
                dry_run=dry_run,
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        prefix = "[DRY RUN] " if dry_run else ""
        for doc, entry_id in result.booked:
            entry = "" if dry_run else f"  entry #{entry_id}"
            click.echo(
                f"{prefix}{doc.document_number}  {doc.counterparty}  {doc.unpaid}  "
                f"{doc.trade_account} ↔ {doc.account_code}{entry}"
            )
        for tx_id, document_id, amount in result.settled:
            click.echo(f"{prefix}movement {tx_id} now settles {document_id}: {amount}")
        for doc in result.left:
            _echo_unpaid(doc, prefix)
        click.echo(
            f"{prefix}{len(result.booked)} invoice(s) booked on {result.closing},"
            f" {len(result.settled)} later payment(s) turned into settlements,"
            f" {len(result.left)} left."
        )
    finally:
        conn.close()


@year_end.command("open-items")
@click.option("--at", default=None, help="The position on this day (YYYY-MM-DD); default: today.")
@click.option("--settlements", is_flag=True, help="Also list each settlement, with its id.")
@click.pass_context
def year_end_open_items(ctx: click.Context, at: str | None, settlements: bool) -> None:
    """List the invoices booked unpaid and still open, oldest first, with their age.

    The age counts from the due date, or from the invoice's date when it has none.
    """
    import datetime

    from komptine.open_items import list_settlements, open_items

    conn = _get_conn(ctx)
    try:
        day = datetime.date.fromisoformat(at) if at else datetime.date.today()
        items = open_items(conn, at=at, include_settled=settlements)
        totals: dict[str, Decimal] = {}
        for item in items:
            since = datetime.date.fromisoformat((item.due_date or item.document_date)[:10])
            age = (day - since).days
            late = f"{age} days past due" if item.due_date else f"{age} days old"
            click.echo(
                f"{item.account_code}  {item.document_date}  {item.document_number}  "
                f"{item.counterparty}  open {item.open} of {item.booked}  {late}  "
                f"[{item.document_id}]"
            )
            totals[item.account_code] = totals.get(item.account_code, Decimal("0")) + item.open
            if settlements:
                for row in list_settlements(conn, item.document_id):
                    how = (
                        f"movement {row['bank_transaction_id']}"
                        if row["bank_transaction_id"] is not None
                        else f"no payment: {row['reason']}"
                    )
                    click.echo(
                        f"    settlement #{row['id']}  {row['settled_on']}  {row['amount']}  {how}"
                    )
        if not items:
            click.echo("No invoice booked unpaid is open.")
        for account in sorted(totals):
            click.echo(f"Open on {account}: {totals[account]}")
    finally:
        conn.close()


@year_end.command("settle")
@click.argument("tx_id", type=int)
@click.argument("document_id")
@click.option("--amount", default=None, help="Part of the movement, when it pays several.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def year_end_settle(
    ctx: click.Context, tx_id: int, document_id: str, amount: str | None, username: str
) -> None:
    """Record that bank movement TX_ID pays the invoice DOCUMENT_ID, booked unpaid.

    The movement is booked on the invoice's trade account (400 / 440), or moved there
    if a rule had booked it elsewhere. `journal auto-book-bank-to-account` does this by
    itself when the movement names the invoice or is the only one of that amount.
    """
    from komptine.exceptions import KomptineError
    from komptine.open_items import settle

    conn = _get_conn(ctx)
    try:
        try:
            done = settle(
                conn,
                tx_id,
                document_id,
                username=username,
                amount=Decimal(amount) if amount else None,
            )
        except (KomptineError, ArithmeticError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(
            f"TX #{tx_id} settles {document_id}: {done.amount} on {done.account_code}"
            f" (settlement #{done.id})"
        )
    finally:
        conn.close()


@year_end.command("settle-without-payment")
@click.argument("document_id")
@click.option("--on", "settled_on", required=True, help="The day it stopped being open.")
@click.option("--amount", default=None, help="Part of what is open (default: all of it).")
@click.option("--reason", required=True, help="Set off against a credit note, paid in cash…")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def year_end_settle_without_payment(
    ctx: click.Context,
    document_id: str,
    settled_on: str,
    amount: str | None,
    reason: str,
    username: str,
) -> None:
    """Close an invoice booked unpaid that no bank movement pays.

    Records that it is no longer open and why. The entry that takes it off 400 / 440
    (against the credit note's account, the cash account, a loss) is yours to book.
    """
    import datetime

    from komptine.exceptions import KomptineError
    from komptine.open_items import settle_without_payment

    conn = _get_conn(ctx)
    try:
        try:
            datetime.date.fromisoformat(settled_on)
            done = settle_without_payment(
                conn,
                document_id,
                amount=Decimal(amount) if amount else None,
                settled_on=settled_on,
                reason=reason,
                username=username,
            )
        except (KomptineError, ValueError, ArithmeticError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"{document_id}: {done.amount} closed on {settled_on} (settlement #{done.id})")
    finally:
        conn.close()


@year_end.command("unsettle")
@click.argument("settlement_id", type=int)
@click.option("--reason", required=True, help="Why the settlement was wrong.")
@click.option("--username", required=True, help="Who removes it (audited).")
@click.pass_context
def year_end_unsettle(ctx: click.Context, settlement_id: int, reason: str, username: str) -> None:
    """Remove one settlement (`year-end open-items --settlements` lists them)."""
    from komptine.exceptions import KomptineError
    from komptine.open_items import unsettle

    conn = _get_conn(ctx)
    try:
        try:
            gone = unsettle(conn, settlement_id, username=username, reason=reason)
        except (KomptineError, ValueError) as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(
            f"Settlement #{settlement_id} removed: {gone['document_id']} is open again for"
            f" {gone['amount']}."
        )
    finally:
        conn.close()


@year_end.command("set-stock")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.option("--raw-materials", default=None, help="Inventory value of raw materials (300).")
@click.option("--supplies", default=None, help="Inventory value of supplies (310).")
@click.option("--work-in-progress", default=None, help="Value of work in progress (320).")
@click.option("--finished-goods", default=None, help="Value of finished goods (330).")
@click.option("--goods", default=None, help="Inventory value of goods bought for resale (340).")
@click.option("--none", "no_stock", is_flag=True, help="The company holds no stock.")
@click.option("--basis", required=True, help="What the answer rests on (the inventory, who).")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def year_end_set_stock(
    ctx: click.Context,
    year: int,
    raw_materials: str | None,
    supplies: str | None,
    work_in_progress: str | None,
    finished_goods: str | None,
    goods: str | None,
    no_stock: bool,
    basis: str,
    username: str,
) -> None:
    """Record the stock on the closing date of YEAR and book it.

    Give the inventory value of each kind the company holds (a kind already in the
    books needs its value, 0 included), or --none. One entry on the closing date
    brings each stock account to its count: against 609 for what was bought, against
    71 for what was produced. Recording it again replaces the answer and its entry.
    """
    from komptine.exceptions import KomptineError
    from komptine.year_end import set_stock

    given = {
        "raw_materials": raw_materials,
        "supplies": supplies,
        "work_in_progress": work_in_progress,
        "finished_goods": finished_goods,
        "goods": goods,
    }
    counts = {kind: value for kind, value in given.items() if value is not None}
    if no_stock == bool(counts):
        raise click.ClickException("Give the value of each kind of stock, or --none (not both).")
    conn = _get_conn(ctx)
    try:
        try:
            answer = set_stock(conn, year, counts=counts or None, basis=basis, username=username)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        what = "no stock" if answer.none else ", ".join(f"{k} {v}" for k, v in counts.items())
        entry = f"entry #{answer.entry_id}" if answer.entry_id else "no entry needed"
        click.echo(f"Stock on {closing_label(conn, year)}: {what} ({entry}).")
    finally:
        conn.close()


@year_end.command("set-provisions")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.option(
    "--file",
    "file_path",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="JSON list with kind, label and amount, plus tax and tax_basis for companies.",
)
@click.option("--none", "no_provision", is_flag=True, help="No provision is needed.")
@click.option(
    "--opening-taxed",
    default=None,
    help="Books that open the exercise with a provision, first answer only: the part of it"
    " that stood among the taxed reserves that day (0 when it was exempt).",
)
@click.option(
    "--opening-basis",
    default=None,
    help="What --opening-taxed rests on: the code 1009 of the last return, or its form 204.3.",
)
@click.option("--basis", required=True, help="What the answer rests on (who was asked, when).")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def year_end_set_provisions(
    ctx: click.Context,
    year: int,
    file_path: str | None,
    no_provision: bool,
    opening_taxed: str | None,
    opening_basis: str | None,
    basis: str,
    username: str,
) -> None:
    """Record the provisions standing on the closing date of YEAR and book them.

    In PP books give only kind, label and amount. Omit tax, tax_basis,
    --opening-taxed and --opening-basis. The tax rules below are for companies.

    The file lists every provision still needed, the ones of earlier years included:
    `kind` (pensions, major_repairs, environmental, other), `label` (what it covers),
    `amount`, `tax` (exempt or taxed) and `tax_basis`. A taxed provision enters the
    corporate-tax base (return code 1009). A company's provision is exempt only when it
    comes from an obligation the company contracted, or from a legal or regulatory
    obligation other than accounting law (art. 194 CIR92), meets art. 48 CIR92 and art.
    24 to 27 AR/CIR92, and is listed on form 204.3: a repair that is only planned is
    not. One entry on the closing date brings 160 / 162 / 163 / 164 to the list.
    Recording again replaces it. Keep the file in the company's workspace, not in the
    komptine checkout.

    Books that already carry a provision when the exercise starts, and have no answer
    for an earlier year, need --opening-taxed and --opening-basis with their first
    answer: how much of that provision was taxed when it was booked. It is where the
    taxed reserve starts, so that nothing is taxed twice.
    """
    import json

    from komptine.exceptions import KomptineError
    from komptine.year_end import provisions_of, set_provisions

    if no_provision == bool(file_path):
        raise click.ClickException("Give --file with the provisions, or --none (not both).")
    items = None
    if file_path:
        try:
            items = json.loads(Path(file_path).read_text(encoding="utf-8"))
        except ValueError as exc:
            raise click.ClickException(f"{file_path} is not JSON: {exc}") from exc
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise click.ClickException(f"{file_path} must hold a JSON list of provisions")
    conn = _get_conn(ctx)
    try:
        try:
            answer = set_provisions(
                conn,
                year,
                items=items,
                basis=basis,
                username=username,
                opening_taxed=opening_taxed,
                opening_basis=opening_basis,
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        for item in provisions_of(answer):
            click.echo(f"  {item.kind}  {item.amount}  {item.tax or '-'}  {item.label}")
        opening = answer.answer.get("opening")
        if opening:
            click.echo(
                f"  at the start of the exercise: {opening['balance']} in the books, of which"
                f" {opening['taxed']} taxed ({opening['basis']})"
            )
        entry = f"entry #{answer.entry_id}" if answer.entry_id else "no entry needed"
        count = "none" if answer.none else str(len(provisions_of(answer)))
        click.echo(f"Provisions on {closing_label(conn, year)}: {count} ({entry}).")
    finally:
        conn.close()


@year_end.command("doubtful")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.pass_context
def year_end_doubtful(ctx: click.Context, year: int) -> None:
    """List the customer invoices to look at on the closing date of YEAR, and those decided.

    To look at: still open on that date more than 90 days after they fell due, or
    carrying a write-down from an earlier year. `year-end write-down` records the
    decision for each one.
    """
    from komptine.exceptions import KomptineError
    from komptine.year_end import receivables_to_review, write_downs_standing

    conn = _get_conn(ctx)
    try:
        try:
            due = receivables_to_review(conn, year)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        for item in due:
            click.echo(
                f"TO DECIDE  {item.document_date}  due {item.due_date or '-'}  "
                f"{item.document_number}  {item.counterparty}  open {item.open}  "
                f"[{item.document_id}]"
            )
        for row in write_downs_standing(conn, exercise_end(conn, year)):
            if row.year == year or row.amount:
                click.echo(
                    f"DECIDED {row.year}  written down {row.amount}  {row.tax_treatment}  "
                    f"{row.reason}  [{row.document_id}]"
                )
        click.echo(f"{len(due)} customer invoice(s) to decide for {closing_label(conn, year)}.")
    finally:
        conn.close()


@year_end.command("write-down")
@click.argument("document_id")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.option("--amount", required=True, help="What is judged lost at that date; 0 = nothing.")
@click.option("--reason", required=True, help="Why: what the customer said or did, or did not.")
@click.option(
    "--tax",
    "tax_treatment",
    type=click.Choice(["exempt", "taxed"]),
    default=None,
    help="How a positive amount is taxed.",
)
@click.option("--tax-basis", default=None, help="Why it is exempt, or why it is not.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def year_end_write_down(
    ctx: click.Context,
    document_id: str,
    year: int,
    amount: str,
    reason: str,
    tax_treatment: str | None,
    tax_basis: str | None,
    username: str,
) -> None:
    """Record what is judged lost on one customer invoice on the closing date of YEAR.

    In PP books omit --tax and --tax-basis. The tax rules below are for companies.

    AMOUNT is the write-down standing at that date: komptine books the change since
    the previous decision (6340 ↔ 409, a reversal 409 ↔ 6341). A taxed write-down
    enters the corporate-tax base (return code 1020); an exempt one needs every
    condition of art. 48 CIR92 and art. 22 to 27 AR/CIR92, and the form 204.3.
    """
    from komptine.exceptions import KomptineError
    from komptine.year_end import set_write_down

    conn = _get_conn(ctx)
    try:
        try:
            done = set_write_down(
                conn,
                document_id,
                year,
                amount=amount,
                reason=reason,
                tax_treatment=tax_treatment,
                tax_basis=tax_basis,
                username=username,
            )
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        entry = f"entry #{done.entry_id}" if done.entry_id else "no entry needed"
        treatment = f"{done.tax_treatment}, " if done.tax_treatment != "none" else ""
        click.echo(
            f"{document_id}: write-down of {done.amount} on {closing_label(conn, year)}"
            f" ({treatment}{entry})."
        )
    finally:
        conn.close()


@year_end.command("clear")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.option("--stock", "what", flag_value="stock", help="Withdraw the stock answer.")
@click.option("--provisions", "what", flag_value="provisions", help="Withdraw the provisions.")
@click.option("--write-down", "document_id", default=None, help="Withdraw this invoice's decision.")
@click.option("--reason", required=True, help="Why the answer is withdrawn.")
@click.option("--username", required=True, help="Who withdraws it (audited).")
@click.pass_context
def year_end_clear(
    ctx: click.Context,
    year: int,
    what: str | None,
    document_id: str | None,
    reason: str,
    username: str,
) -> None:
    """Withdraw one year-end answer of YEAR and the entry booked from it."""
    from komptine.exceptions import KomptineError
    from komptine.year_end import clear_answer, clear_write_down

    if bool(what) == bool(document_id):
        raise click.ClickException("Give one of --stock, --provisions or --write-down DOCUMENT_ID.")
    conn = _get_conn(ctx)
    try:
        try:
            if document_id:
                clear_write_down(conn, document_id, year, username=username, reason=reason)
            else:
                clear_answer(conn, year, what, username=username, reason=reason)
        except KomptineError as exc:
            raise click.ClickException(str(exc)) from exc
        click.echo(f"Withdrawn: {document_id or what} of {year}.")
    finally:
        conn.close()


@year_end.command("show")
@click.option("--year", required=True, type=int, help="The year the exercise closes in.")
@click.pass_context
def year_end_show(ctx: click.Context, year: int) -> None:
    """Show the stock and provisions answers recorded for YEAR, with their basis."""
    import json

    from komptine.year_end import get_answer

    conn = _get_conn(ctx)
    try:
        for question in ("stock", "provisions"):
            answer = get_answer(conn, year, question)
            if answer is None:
                click.echo(f"{question}: not recorded")
                continue
            click.echo(
                f"{question}: {json.dumps(answer.answer, ensure_ascii=False)}  — {answer.basis}"
                f" ({answer.recorded_by}, {answer.recorded_at[:10]})"
            )
    finally:
        conn.close()


@main.group()
def wage() -> None:
    """Payroll ventilation: redistributions and the years that need none."""


@wage.command("no-payroll")
@click.option("--year", required=True, type=int)
@click.option(
    "--reason",
    required=True,
    help="Why this year's class 62 cash is not gross payroll awaiting a split.",
)
@click.option(
    "--by",
    "validated_by",
    default=None,
    help="Who states it (defaults to the current OS user).",
)
@click.pass_context
def wage_no_payroll(ctx: click.Context, year: int, reason: str, validated_by: str | None) -> None:
    """Declare that YEAR paid no wages, so it needs no redistribution.

    The books cannot tell payments on account 62 that are not wages apart from
    real payroll — both are cash on account 62 — so the audit asks rather than
    guesses. The reason is kept with the year and shown wherever
    the check reports it.
    """
    from komptine.year_close import class62_activity, declare_no_payroll_year

    conn = _get_conn(ctx)
    try:
        activity = class62_activity(conn, year).get(year)
        waiver_id = declare_no_payroll_year(
            conn,
            year,
            explanation=reason,
            validated_by=validated_by or getpass.getuser(),
        )
        click.echo(
            f"{year} declared payroll-free (id={waiver_id}): class 62 activity of "
            f"{activity} needs no redistribution."
        )
    finally:
        conn.close()


@wage.command("clear-no-payroll")
@click.option("--year", required=True, type=int)
@click.pass_context
def wage_clear_no_payroll(ctx: click.Context, year: int) -> None:
    """Withdraw YEAR's payroll-free declaration, so the audit asks about it again."""
    from komptine.year_close import clear_no_payroll_declaration

    conn = _get_conn(ctx)
    try:
        clear_no_payroll_declaration(conn, year)
        click.echo(f"{year} is no longer declared payroll-free.")
    finally:
        conn.close()


@wage.command("status")
@click.option("--year", default=None, type=int, help="One year (default: every year).")
@click.pass_context
def wage_status(ctx: click.Context, year: int | None) -> None:
    """Show each year's class 62 activity and how it is resolved."""
    import datetime

    from komptine.exercise import exercise_of
    from komptine.year_close import class62_activity, load_no_payroll_declaration

    conn = _get_conn(ctx)
    try:
        activity = class62_activity(conn, year)
        if not activity:
            click.echo("No class 62 activity.")
            return
        current = exercise_of(conn, datetime.date.today().isoformat())
        for activity_year in sorted(activity):
            redist = conn.execute(
                "SELECT entry_id FROM wage_redistributions WHERE year = ?", (activity_year,)
            ).fetchone()
            declaration = load_no_payroll_declaration(conn, activity_year)
            if redist:
                state = f"redistributed (entry {redist['entry_id']})"
            elif activity_year >= current:
                # The audit reports this year as still running, not as a gap;
                # saying UNRESOLVED here would contradict it.
                state = "still running — the redistribution is a year-end entry"
            elif declaration:
                state = (
                    f"payroll-free per {declaration['validated_by']} "
                    f"({declaration['validated_at']}): {declaration['explanation']}"
                )
            else:
                state = "UNRESOLVED — redistribute it, or declare it payroll-free"
            click.echo(f"{activity_year}  {activity[activity_year]:>14}  {state}")
    finally:
        conn.close()


@main.group()
def biztax() -> None:
    """ISoc return decisions (recorded answers the ledger cannot derive)."""


@biztax.command("set-linked")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option(
    "--with",
    "enterprise_numbers",
    multiple=True,
    help="Enterprise number of a linked company (repeatable). Omit with --not-linked.",
)
@click.option("--not-linked", is_flag=True, help="Record 1871 = Non.")
@click.option("--basis", required=True, help="Which link under art. 1:20 CSA, on what facts.")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def biztax_set_linked(
    ctx: click.Context,
    year: int,
    enterprise_numbers: tuple[str, ...],
    not_linked: bool,
    basis: str,
    username: str,
) -> None:
    """Record code 1871 (société liée, art. 1:20 CSA) for an exercise.

    When linked, the fill sheet declares 1872–1874 as the simple sum with the
    linked company (art. 1:24 §6 CSA), read through the intercompany
    connection (INTERCOMPANY_DB_URL).
    """
    from komptine.biztax import save_linked_companies

    conn = _corporate_conn(ctx)
    try:
        decision = save_linked_companies(
            conn,
            year,
            linked=not not_linked,
            enterprise_numbers=list(enterprise_numbers),
            basis=basis,
            username=username,
        )
        conn.commit()
        if decision.linked:
            click.echo(f"{year}: 1871 = Oui, linked to {', '.join(decision.enterprise_numbers)}")
        else:
            click.echo(f"{year}: 1871 = Non")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("clear-linked")
@click.option("--year", required=True, type=int)
@click.option("--reason", required=True)
@click.option("--username", required=True)
@click.pass_context
def biztax_clear_linked(ctx: click.Context, year: int, reason: str, username: str) -> None:
    """Drop the recorded 1871 decision (back to « answer by hand »), audited."""
    from komptine.biztax import clear_linked_companies
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        clear_linked_companies(conn, year, username=username, reason=reason)
        conn.commit()
        click.echo(f"{year}: 1871 decision cleared")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-small-company")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option(
    "--applies/--not-applies",
    required=True,
    default=None,
    help="Is the company a petite société (art. 1:24 CSA) for this exercise?",
)
@click.option("--basis", required=True, help="Which criteria were exceeded, on what figures.")
@click.option("--note", default="", help="Free note kept with the decision.")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def biztax_set_small_company(
    ctx: click.Context, year: int, applies: bool, basis: str, note: str, username: str
) -> None:
    """Record the small-company decision (art. 1:24 CSA) for an exercise.

    It opens or closes the ordinary column of the investment deduction (275U).
    It is not the reduced-rate decision (art. 215 CIR92, ``sme_rate``).
    """
    from komptine.biztax import record_small_company
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        record_small_company(conn, year, applies=applies, basis=basis, note=note, username=username)
        conn.commit()
        click.echo(f"{year}: small company (art. 1:24 CSA) = {'yes' if applies else 'no'}")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-car-benefit")
@click.option("--year", required=True, type=int, help="Calendar year of the pay slips.")
@click.option(
    "--atn",
    "atn_amount",
    required=True,
    help="Total car benefit in kind of the year, as the pay slips carry it (EUR).",
)
@click.option(
    "--employer-pays-fuel/--employee-pays-fuel",
    required=True,
    help="Whether the employer bore fuel for the private use (40 % instead of 17 %).",
)
@click.option(
    "--vehicle",
    "vehicle_id",
    default=None,
    help="Registered vehicle the benefit is for (art. 66 §3 3°: it leaves that car's 1205 base).",
)
@click.option("--basis", required=True, help="The pay-slip evidence (codes, periods).")
@click.option("--username", required=True, help="Who records it (audited).")
@click.option("--note", default="", help="Free note.")
@click.pass_context
def biztax_set_car_benefit(
    ctx: click.Context,
    year: int,
    atn_amount: str,
    employer_pays_fuel: bool,
    vehicle_id: str | None,
    basis: str,
    username: str,
    note: str,
) -> None:
    """Record a year's car benefits in kind — the base of BizTax code 1206.

    17 % of the benefit (40 % when the employer pays fuel for the private use)
    is a DNA on which no deduction may be made (art. 198 §1 9° and 206/3
    CIR92): it is taxed even in a loss year. Name the car (--vehicle) and the
    benefit also leaves its art. 66 base (art. 66 §3 3°), reducing 1205.
    """
    from komptine.biztax import load_car_benefit, save_car_benefit

    conn = _corporate_conn(ctx)
    try:
        save_car_benefit(
            conn,
            year,
            atn_amount=atn_amount,
            employer_pays_fuel=employer_pays_fuel,
            basis=basis,
            username=username,
            note=note,
            vehicle_id=vehicle_id,
        )
        conn.commit()
        rec = load_car_benefit(conn, year)
        click.echo(
            f"{year}: ATN voiture {rec.atn_amount} × {rec.rate:.0%} = {rec.dna_amount} (code 1206)"
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("clear-car-benefit")
@click.option("--year", required=True, type=int)
@click.option("--reason", required=True)
@click.option("--username", required=True)
@click.pass_context
def biztax_clear_car_benefit(ctx: click.Context, year: int, reason: str, username: str) -> None:
    """Drop a year's car-benefit record (back to: no 1206), audited."""
    from komptine.biztax import clear_car_benefit
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        clear_car_benefit(conn, year, username=username, reason=reason)
        conn.commit()
        click.echo(f"{year}: car-benefit record cleared")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-constituted-before")
@click.argument("before")
@click.option("--basis", required=True, help="Where the bound comes from (KBO, statutes).")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def biztax_set_constituted_before(
    ctx: click.Context, before: str, basis: str, username: str
) -> None:
    """Record that the company was constituted before BEFORE (ISO date).

    For a company whose exact constitution date is not to hand: a bound that
    predates the books answers the first-periods questions (code 1496,
    art. 218 §2) without inventing a date.
    """
    from komptine.biztax import save_constituted_before

    conn = _corporate_conn(ctx)
    try:
        save_constituted_before(conn, before, basis=basis, username=username)
        conn.commit()
        click.echo(f"constituted before {before}")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-constitution-date")
@click.argument("date")
@click.option("--basis", required=True, help="Where the date comes from (deed, KBO).")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def biztax_set_constitution_date(ctx: click.Context, date: str, basis: str, username: str) -> None:
    """Record the exact constitution date DATE (ISO), replacing any « before » bound.

    For PP books this records the start of the business for the opening checks.
    For companies it drives the art. 218 §2 three-period window and code 1496.
    """
    from komptine.biztax import save_constitution_date

    conn = _get_conn(ctx)
    try:
        save_constitution_date(conn, date, basis=basis, username=username)
        conn.commit()
        click.echo(f"constituted {date}")
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


# The year-end decisions komptine cannot derive (docs/playbook/07-year-end.md), each through
# its dedicated writer in komptine.biztax, audited by biztax.record_decision.


@biztax.command("set-sme-rate")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option(
    "--applies/--not-applies",
    required=True,
    default=None,
    help="Does the reduced rate (art. 215 al. 3 CIR92) apply to this exercise?",
)
@click.option("--basis", required=True, help="Which conditions are met or failed, on what facts.")
@click.option("--note", default="", help="Free note kept with the decision.")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def biztax_set_sme_rate(
    ctx: click.Context, year: int, applies: bool, basis: str, note: str, username: str
) -> None:
    """Record the reduced-rate decision for an exercise (art. 215 al. 3 CIR92).

    20 % on the first €100,000, for a petite société that no exclusion of art. 215 al. 3
    reaches: among them, a director paid the year's minimum (€45,000 up to assessment year
    2026, €51,000 for 2027) or the taxable result when lower, and from 2027 flat-rate benefits
    in kind of at most 20 % of the directors' pay. It is not the small-company decision
    (art. 1:24 CSA, `komptine biztax set-small-company`).
    """
    from komptine.biztax import SME_RATE_SECTION, record_decision, save_sme_rate
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        record_decision(
            conn,
            year,
            SME_RATE_SECTION,
            username=username,
            write=lambda: save_sme_rate(conn, year, applies=applies, basis=basis, note=note),
        )
        conn.commit()
        click.echo(f"{year}: reduced rate (art. 215 CIR92) = {'yes' if applies else 'no'}")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-va-majoration")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option(
    "--rate-pct",
    required=True,
    help="The art. 218 CIR92 base rate published for the accounting year, in percent (6.75).",
)
@click.option("--basis", required=True, help="Where the rate comes from (the published notice).")
@click.option(
    "--exempt",
    is_flag=True,
    help="A small company's first three periods (art. 218 §2): no surcharge.",
)
@click.option(
    "--exempt-basis",
    default="",
    help="With --exempt: the art. 1:24 CSA size condition, on what figures.",
)
@click.option("--note", default="", help="Free note kept with the decision.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def biztax_set_va_majoration(
    ctx: click.Context,
    year: int,
    rate_pct: str,
    basis: str,
    exempt: bool,
    exempt_basis: str,
    note: str,
    username: str,
) -> None:
    """Record an exercise's surcharge rate for short advance payments (art. 218 CIR92).

    Without it komptine computes no surcharge and only warns. --exempt is refused outside the
    first three periods counted from the recorded constitution date.
    """
    from komptine.biztax import VA_MAJORATION_SECTION, record_decision, save_va_majoration
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        record_decision(
            conn,
            year,
            VA_MAJORATION_SECTION,
            username=username,
            write=lambda: save_va_majoration(
                conn,
                year,
                rate_pct=rate_pct,
                basis=basis,
                exempt=exempt,
                exempt_basis=exempt_basis,
                note=note,
            ),
        )
        conn.commit()
        exemption = " — exempt (art. 218 §2)" if exempt else ""
        click.echo(f"{year}: art. 218 surcharge rate {rate_pct} %{exemption}")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-enrolled-tax")
@click.option("--year", required=True, type=int, help="END year of the exercise assessed.")
@click.option("--amount", default=None, help="The enrolled amount (EUR).")
@click.option("--reference", default=None, help="The avertissement-extrait de rôle's reference.")
@click.option(
    "--dispatch-date",
    default=None,
    help='Its date of dispatch (ISO), from which the réclamation delay runs; "" clears it.',
)
@click.option(
    "--contested/--not-contested",
    default=None,
    help="Whether a réclamation is introduced (it suspends the forclusion).",
)
@click.option(
    "--borne-amount",
    default=None,
    help='What was definitively borne, when it differs from the amount; "" clears it.',
)
@click.option("--note", default=None, help="Free note.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def biztax_set_enrolled_tax(
    ctx: click.Context,
    year: int,
    amount: str | None,
    reference: str | None,
    dispatch_date: str | None,
    contested: bool | None,
    borne_amount: str | None,
    note: str | None,
    username: str,
) -> None:
    """Register an exercise's enrolled assessment (avertissement-extrait de rôle).

    Register data: no figure of the books reads it; once the réclamation delay has lapsed it
    sizes the write-off. An option left out keeps the registered value (a corrected amount
    keeps its dispatch date); the first registration needs --amount and --reference.
    Editable after the filing: an assessment comes after it.
    """
    from komptine.biztax import (
        ENROLLED_TAX_SECTION,
        load_enrolled_tax,
        record_decision,
        save_enrolled_tax,
    )
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        old = load_enrolled_tax(conn, year)

        def kept(given, registered):
            return registered if given is None else given

        new_amount = kept(amount, None if old is None else old.amount)
        new_reference = kept(reference, None if old is None else old.reference)
        if new_amount is None or new_reference is None:
            raise click.UsageError(
                f"no assessment is registered for {year}: give --amount and --reference"
            )
        record_decision(
            conn,
            year,
            ENROLLED_TAX_SECTION,
            username=username,
            write=lambda: save_enrolled_tax(
                conn,
                year,
                amount=new_amount,
                reference=new_reference,
                note=kept(note, "" if old is None else old.note),
                dispatch_date=kept(dispatch_date, None if old is None else old.dispatch_date),
                contested=kept(contested, False if old is None else old.contested),
                borne_amount=kept(borne_amount, None if old is None else old.borne_amount),
            ),
        )
        conn.commit()
        rec = load_enrolled_tax(conn, year)
        click.echo(f"{year}: assessment {rec.reference}, {rec.amount} EUR")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-loss-deduction")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option(
    "--blocked/--not-blocked",
    required=True,
    default=None,
    help="Is the deduction of the prior losses barred (art. 206/3 §1 CIR92)?",
)
@click.option(
    "--basis",
    required=True,
    help="The ground: an accroissement of 10 % or more effectively applied (art. 444 CIR92).",
)
@click.option("--reference", default="", help="The assessment or the decision it rests on.")
@click.option("--note", default="", help="Free note kept with the decision.")
@click.option("--username", required=True, help="Who is deciding (audited).")
@click.pass_context
def biztax_set_loss_deduction(
    ctx: click.Context,
    year: int,
    blocked: bool,
    basis: str,
    reference: str,
    note: str,
    username: str,
) -> None:
    """Record whether an exercise's prior-loss deduction is barred (art. 206/3 §1 CIR92).

    Barred, the whole fiscal result is taxed: no libéralités, no investment deduction, no
    loss deducted (each carryforward rolls on intact). --not-blocked records a finding
    checked; no record means the same.
    """
    from komptine.biztax import LOSS_DEDUCTION_SECTION, record_decision, save_loss_deduction_block
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        record_decision(
            conn,
            year,
            LOSS_DEDUCTION_SECTION,
            username=username,
            write=lambda: save_loss_deduction_block(
                conn, year, blocked=blocked, basis=basis, reference=reference, note=note
            ),
        )
        conn.commit()
        click.echo(f"{year}: prior-loss deduction {'barred' if blocked else 'not barred'}")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-opening-losses")
@click.option(
    "--year", required=True, type=int, help="END year of the first exercise komptine keeps."
)
@click.option(
    "--amount",
    required=True,
    help="The fiscal losses carried forward by the last return filed elsewhere (code 1730), EUR.",
)
@click.option("--basis", required=True, help="The return the amount comes from.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def biztax_set_opening_losses(
    ctx: click.Context, year: int, amount: str, basis: str, username: str
) -> None:
    """Record the fiscal losses carried into the first exercise komptine keeps.

    Without it the carryforward starts from the accounting loss of the opening (141), which
    leaves out the earlier years' non-deductible expenses. Refused for any year but the first
    exercise's end year.
    """
    from komptine.biztax import OPENING_LOSSES_SECTION, record_decision, save_opening_fiscal_losses
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        record_decision(
            conn,
            year,
            OPENING_LOSSES_SECTION,
            username=username,
            write=lambda: save_opening_fiscal_losses(conn, year, amount=amount, basis=basis),
        )
        conn.commit()
        click.echo(f"{year}: opening fiscal losses {amount} EUR")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-liberalites")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option("--amount", required=True, help="The certified gifts' total (EUR).")
@click.option("--basis", required=True, help="The attests 281.71 it rests on.")
@click.option("--note", default="", help="Free note kept with the decision.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def biztax_set_liberalites(
    ctx: click.Context, year: int, amount: str, basis: str, note: str, username: str
) -> None:
    """Record an exercise's certified gifts for their deduction (art. 199–200 CIR92).

    The amount is the attests' total; komptine caps the deduction itself (5 % of the result,
    €500,000).
    """
    from komptine.biztax import LIBERALITES_SECTION, record_decision, save_liberalites
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        record_decision(
            conn,
            year,
            LIBERALITES_SECTION,
            username=username,
            write=lambda: save_liberalites(conn, year, amount=amount, basis=basis, note=note),
        )
        conn.commit()
        click.echo(f"{year}: certified gifts {amount} EUR (art. 199–200 CIR92)")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


@biztax.command("set-filed-provision")
@click.option("--year", required=True, type=int, help="END year of the exercise deposited.")
@click.option("--amount", required=True, help="The 670/450 provision the deposit holds (EUR).")
@click.option("--basis", required=True, help="The deposit: its National Bank reference.")
@click.option("--username", required=True, help="Who records it (audited).")
@click.pass_context
def biztax_set_filed_provision(
    ctx: click.Context, year: int, amount: str, basis: str, username: str
) -> None:
    """Pin a deposited exercise's tax provision (670/450) to the figure it was filed with.

    The accounts of a year already at the National Bank keep the provision filed; the tax
    computation still shows komptine's own figure, and the difference goes to the first year
    not deposited.
    """
    from komptine.biztax import FILED_PROVISION_SECTION, record_decision, save_filed_provision
    from komptine.exceptions import KomptineError

    conn = _corporate_conn(ctx)
    try:
        record_decision(
            conn,
            year,
            FILED_PROVISION_SECTION,
            username=username,
            write=lambda: save_filed_provision(conn, year, amount=amount, basis=basis),
        )
        conn.commit()
        click.echo(f"{year}: tax provision pinned to {amount} EUR, as deposited")
    except (ValueError, KomptineError) as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


def _clear_decision_command(name: str, clear: str, what: str) -> None:
    """``komptine biztax <name>``: drop a recorded decision through ``biztax.<clear>``, audited."""

    @biztax.command(
        name, help=f"Drop {what} (back to no record), audited.", short_help=f"Drop {what}"
    )
    @click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
    @click.option("--reason", required=True, help="Why it goes (audited).")
    @click.option("--username", required=True, help="Who decides (audited).")
    @click.pass_context
    def command(ctx: click.Context, year: int, reason: str, username: str) -> None:
        from komptine import biztax as decisions
        from komptine.exceptions import KomptineError

        conn = _corporate_conn(ctx)
        try:
            getattr(decisions, clear)(conn, year, username=username, reason=reason)
            conn.commit()
            click.echo(f"{year}: {what} cleared")
        except (ValueError, KomptineError) as exc:
            raise click.ClickException(str(exc)) from exc
        finally:
            conn.close()


for _name, _clear, _what in (
    ("clear-sme-rate", "clear_sme_rate", "the reduced-rate decision"),
    ("clear-va-majoration", "clear_va_majoration", "the art. 218 surcharge rate"),
    ("clear-enrolled-tax", "clear_enrolled_tax", "the enrolled assessment"),
    ("clear-loss-deduction", "clear_loss_deduction_block", "the loss-deduction decision"),
    ("clear-opening-losses", "clear_opening_fiscal_losses", "the opening fiscal losses"),
    ("clear-liberalites", "clear_liberalites", "the certified gifts"),
):
    _clear_decision_command(_name, _clear, _what)


# --- tax facts and the tax advice (docs/playbook/08-tax-advice.md) ---


@main.group()
def tax() -> None:
    """The figures komptine computes for the corporate tax and the annual accounts."""


@tax.command("facts")
@click.option("--year", required=True, type=int, help="END year of the fiscal exercise.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of text.")
@click.pass_context
def tax_facts_command(ctx: click.Context, year: int, as_json: bool) -> None:
    """The figures behind the year's tax advice, in one call.

    Result, corporate tax and the rate applied, director remuneration against the
    €45,000 test, advance payments and the art. 218 surcharge, non-deductible
    expenses, investment deduction lot by lot, vehicles, equity, VAT returns filed
    against computed. Each figure is the one komptine files or publishes; while the
    BizTax fill sheet has a blocker the figures are not final (final: false). Refused
    for a year whose exercise holds no journal entry.
    """
    import json

    from komptine.biztax_fillsheet import linked_company_connection
    from komptine.exceptions import KomptineError
    from komptine.tax_advice import facts_text, tax_facts

    conn = _corporate_conn(ctx)
    try:
        try:
            with linked_company_connection(conn, year) as linked_conn:
                facts = tax_facts(conn, year, linked_conn=linked_conn)
        except (ValueError, KomptineError) as exc:
            raise click.ClickException(str(exc)) from exc
        if as_json:
            click.echo(json.dumps(facts, ensure_ascii=False, indent=2))
        else:
            click.echo(facts_text(facts), nl=False)
    finally:
        conn.close()


@main.group()
def advice() -> None:
    """The tax advice shown on the dashboard's « Conseil fiscal » page."""


@advice.command("publish")
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
@click.option("--year", required=True, type=int, help="Fiscal year the advice is for.")
@click.option("--username", required=True, help="Who publishes it (audited).")
@click.pass_context
def advice_publish(ctx: click.Context, file: str, year: int, username: str) -> None:
    """Publish FILE (Markdown) as the year's tax advice.

    Replaces the advice published before for that year; the earlier text stays in
    the audit log.
    """
    from komptine.exceptions import ValidationError
    from komptine.tax_advice import publish_advice

    text = Path(file).read_text(encoding="utf-8-sig")
    conn = _corporate_conn(ctx)
    try:
        try:
            published = publish_advice(conn, year, text, username=username)
        except ValidationError as exc:
            raise click.ClickException(str(exc)) from exc
        conn.commit()
        click.echo(
            f"Tax advice {year} published ({len(published.content)} characters): "
            f"/dashboard/tax-advice?year={year}"
        )
    finally:
        conn.close()


@advice.command("show")
@click.option("--year", required=True, type=int, help="Fiscal year.")
@click.pass_context
def advice_show(ctx: click.Context, year: int) -> None:
    """Print the year's published tax advice."""
    from komptine.tax_advice import load_advice

    conn = _corporate_conn(ctx)
    try:
        published = load_advice(conn, year)
        if published is None:
            raise click.ClickException(f"no tax advice published for {year}")
        click.echo(f"# published by {published.published_by} on {published.published_at}")
        click.echo(published.content)
    finally:
        conn.close()


@main.group()
def fiches():
    """281.50 fee slips: the beneficiaries' identities."""


@fiches.command("delete-beneficiary")
@click.argument("entity_id", type=int)
@click.option(
    "--reason", required=True, help="Why the identity goes: a mistake, a request to erase it."
)
@click.option("--username", required=True, help="Who deletes it (for the audit trail).")
@click.pass_context
def fiches_delete_beneficiary(ctx: click.Context, entity_id: int, reason: str, username: str):
    """Delete a 281.50 beneficiary's identity: name, address, national number.

    Refused while the slips of a year marked filed name the beneficiary: that filing rests
    on it. The audit trail records who deleted it, when and why, not the identity itself.
    """
    from komptine.exceptions import KomptineError
    from komptine.fiches import delete_beneficiary

    conn = _get_conn(ctx)
    try:
        delete_beneficiary(conn, entity_id, username=username, reason=reason)
        conn.commit()
        click.echo(f"Beneficiary identity of entity {entity_id} deleted: {reason}")
    except KomptineError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        conn.close()


if __name__ == "__main__":
    main()

"""The company's own settings in ``company_info``: identity, legal form, address, contact.

Several modules read these keys — the name and numbers (BNB, BizTax, VAT), the legal
form (which BNB model), the address and contact person (SAF-T header, Belcotax
envelope, Form 275F). :func:`set_company` is their one audited writer, with each value
validated, so neither an agent nor a human has to write ``company_info`` with raw SQL.

Settings that carry a recorded decision keep their own writers: the constitution date
(``biztax.save_constitution_date`` / ``komptine biztax set-constitution-date``) and the
yearly BNB identity (``bnb_identity``).

Some settings are the company's own lists, which add to komptine's: the words of its ticket
items (``stripe_payouts``), the places its statements print (``entities``), its 281.50 fee
and non-fee accounts (``fiches``). Each module parses its list, here as on reading.

The company's numbers and its legal form's model are what komptine's filings carry: once
an annual account or a VAT return is filed, or last year's comparatives were imported
under them, they no longer change (:func:`set_company` names what was filed).

The legal form records either a corporate model (``kap`` or ``app``) or ``pp`` for a sole
proprietor's books. A named corporate form (SRL, SComm…) also records its code
(``legal_form_code``, a member of ``bnb.LEGAL_FORMS``). A sole proprietor has no such code.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from komptine.branding import display_name
from komptine.db import Connection, OperationalError
from komptine.exceptions import ValidationError


@dataclass(frozen=True)
class Setting:
    key: str
    #: ``{name}`` stands for the display name (:attr:`shown_label`).
    label: str

    @property
    def shown_label(self) -> str:
        return self.label.format(name=display_name())


SETTINGS: tuple[Setting, ...] = (
    Setting("name", "Registered name"),
    Setting(
        "legal_form",
        "Legal form: kap (SA/NV), app (SRL/BV, SC/CV, SNC/VOF, SComm/CommV), pp (sole proprietor)",
    ),
    Setting("legal_form_code", "Legal form by name (--legal-form SRL, SComm…)"),
    Setting("vat_number", "VAT number"),
    Setting(
        "vat_regime",
        "VAT regime: quarterly, monthly, mixed, franchise or exempt",
    ),
    Setting("enterprise_number", "Enterprise number"),
    Setting("address_street", "Street and number"),
    Setting("address_postal", "Postal code"),
    Setting("address_city", "City"),
    Setting("address_region", "Region (optional)"),
    Setting("address_country", "Country (ISO code, e.g. BE)"),
    Setting("contact_first", "Contact person's first name"),
    Setting("contact_last", "Contact person's last name"),
    Setting("contact_email", "Contact e-mail"),
    Setting("contact_phone", "Contact phone"),
    Setting("card_payment_ibans", "Card-payment processors' IBANs (comma-separated)"),
    Setting("financial_year_end", "Closing date of the financial year (MM-DD, default 12-31)"),
    Setting(
        "journal_source", "Tag of the accountants' journal archive (default accountant_journal)"
    ),
    Setting("ticketing_platform", "Ticketing platform (counterparty of the payout import)"),
    Setting("ticket_document_prefix", "Prefix of the ticket documents' numbers (payout import)"),
    Setting("ticket_item_natures", "Ticket items' words and VAT natures, besides {name}'s"),
    Setting("place_names", "Place names stripped from counterparties, besides {name}'s"),
    Setting("fiche_fee_accounts", "281.50: fee accounts besides 603, 615 and 618"),
    Setting("fiche_non_fee_accounts", "281.50: accounts under 603, 615 or 618 holding no fees"),
)
SETTING_KEYS = tuple(s.key for s in SETTINGS)
#: The settings that may be removed: the VAT number (the company has none), the
#: card-payment processors' IBANs (the company has no processor any more) and the
#: company's own lists, each of which adds to komptine's own (words, places, accounts).
REMOVABLE = (
    "vat_number",
    "card_payment_ibans",
    "ticket_item_natures",
    "place_names",
    "fiche_fee_accounts",
    "fiche_non_fee_accounts",
)

LEGAL_FORMS = ("kap", "app", "pp")
_SOLE_PROPRIETOR_NAMES = {
    "pp",
    "ei",
    "personne physique",
    "entreprise individuelle",
    "eenmanszaak",
    "sole-proprietor",
    "sole proprietor",
}
#: Recorded with ``legal_form``, by the form's name: never set on its own.
DERIVED = ("legal_form_code",)
#: What a refused legal form is told, wherever it is typed.
LEGAL_FORM_CHOICES = (
    "'kap' (with capital: SA/NV), 'app' (without capital: SRL/BV, SC/CV, SNC/VOF,"
    " SComm/CommV), the form's own name (SRL, BV, SA, NV, SC, CV, SNC, VOF, SComm, CommV)"
    " or 'PP' (sole proprietor, books only)"
)
#: How a company files its VAT: periodic returns each quarter or each month, ``mixed``
#: (partly exempt, with a pro-rata deduction), the small-business ``franchise`` (no
#: periodic return), or ``exempt``. komptine prepares quarterly returns only.
VAT_REGIMES = ("quarterly", "monthly", "mixed", "franchise", "exempt")
FRANCHISE_VAT_REMINDER = (
    "The franchise regime requires a VAT identification number. "
    "Verify it and record it with komptine company set --vat-number."
)
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
#: Letters and digits: the payout import numbers its documents ``<prefix>-<charge>``
#: and ``<prefix>-R-<charge>``, so neither ``-`` nor the order id's ``:`` belongs in it.
_TICKET_PREFIX_RE = re.compile(r"[A-Za-z0-9]{1,20}")


def belgian_identity(
    vat_number: str | None, enterprise_number: str | None
) -> tuple[str | None, str]:
    """The canonical VAT number (``BE`` + 10 digits, if any) and the enterprise number.

    Either may be given; both must pass the modulo-97 check and name the same
    company.
    """
    from komptine.ubl import is_belgian_enterprise_number
    from komptine.utils import VatNumber

    vat = None
    from_vat = None
    if vat_number:
        parsed = VatNumber.parse(vat_number)
        digits = parsed.digits_only if parsed is not None else ""
        if len(digits) == 9:
            digits = "0" + digits
        belgian = parsed is not None and parsed.country in (None, "BE")
        if not belgian or not re.fullmatch(r"\d{10}", digits):
            raise ValidationError(f"{vat_number!r} is not a Belgian VAT number (BE0123456789)")
        vat = f"BE{digits}"
        from_vat = digits
    given = re.sub(r"\D", "", enterprise_number or "")
    if len(given) == 9:
        given = "0" + given
    if given and not is_belgian_enterprise_number(given):
        raise ValidationError(f"{enterprise_number!r} is not a valid Belgian enterprise number")
    if from_vat and given and from_vat != given:
        raise ValidationError(
            f"VAT number {vat} and enterprise number {given} name different companies"
        )
    number = given or from_vat
    if not number:
        raise ValidationError("give the company's VAT number or its enterprise number")
    if not is_belgian_enterprise_number(number):
        raise ValidationError(f"{number} fails the modulo-97 check of a Belgian enterprise number")
    return vat, number


def legal_form_setting(value: str) -> tuple[str, str | None]:
    """The corporate model and optional code, or ``pp`` for books only.

    ``kap`` and ``app`` name the model alone. A form the annual accounts' models
    cover, by its own name (``bnb.LEGAL_FORMS``: SRL, BV, SA, SComm, CommV… or the
    name in full), names both: the model is the form's. A name from before the CSA
    (SPRL, SCS) is refused: the company's form is the one it has today.
    """
    from komptine.bnb import LEGAL_FORMS as FORMS

    text = " ".join(str(value).split())
    if text in LEGAL_FORMS:
        return text, None
    key = text.casefold()
    if key in _SOLE_PROPRIETOR_NAMES:
        return "pp", None
    for form in FORMS:
        if key in {name.casefold() for name in (form.code, form.fr, form.nl, *form.aliases)}:
            return form.model, form.code
    raise ValidationError(f"legal form {text!r}: give {LEGAL_FORM_CHOICES}")


def is_sole_proprietor(conn: Connection) -> bool:
    """Only an explicit PP opts out of corporate computations, including in old books."""
    from komptine.db import OperationalError

    try:
        row = conn.execute("SELECT value FROM company_info WHERE key = 'legal_form'").fetchone()
    except OperationalError:
        return False
    return row is not None and row["value"] == "pp"


def require_corporate(conn: Connection) -> None:
    """Refuse a corporate filing or calculation for a books-only workspace."""
    if is_sole_proprietor(conn):
        raise ValidationError(
            "This operation does not apply to a sole proprietor (PP, books only)."
        )


def is_partnership(conn: Connection) -> bool:
    """Whether the company is recorded as an SNC/VOF or an SComm/CommV.

    The forms art. 3:9 CSA names: the ones that may owe no deposit of their annual
    accounts, and to which the rules written for an SRL do not apply. False while the
    form itself is not recorded (the model alone does not say).
    """
    from komptine.bnb import LEGAL_FORMS as FORMS

    row = conn.execute("SELECT value FROM company_info WHERE key = 'legal_form_code'").fetchone()
    if row is None:
        return False
    return any(form.partnership for form in FORMS if form.code == row["value"])


def _refuse_leaving_partnership(conn: Connection, before: str | None, after: str | None) -> None:
    """A recorded « no deposit » decision (art. 3:9 CSA) is a partnership's: the form
    cannot stop being one while a year still holds it."""
    from komptine.bnb import LEGAL_FORMS as FORMS
    from komptine.bnb import NO_DEPOSIT_SECTION

    partnerships = {form.code for form in FORMS if form.partnership}
    if before not in partnerships or after in partnerships:
        return
    years = [
        str(row["year"])
        for row in conn.execute(
            "SELECT year FROM bnb_filing_data WHERE section_key = ? ORDER BY year",
            (NO_DEPOSIT_SECTION,),
        )
    ]
    if years:
        raise ValidationError(
            f"{', '.join(years)}: the year records that no deposit of the annual accounts is"
            " due (art. 3:9 CSA), which only an SNC/VOF or SComm/CommV can — withdraw that"
            " first (komptine bnb clear-no-deposit --year … --reason … --username …)"
        )


def load_company(conn: Connection) -> dict[str, str | None]:
    """Every setting of :data:`SETTINGS`, ``None`` where it is not recorded."""
    rows = conn.execute(
        f"SELECT key, value FROM company_info WHERE key IN ({','.join('?' * len(SETTING_KEYS))})",
        SETTING_KEYS,
    ).fetchall()
    stored = {r["key"]: r["value"] for r in rows}
    return {key: stored.get(key) for key in SETTING_KEYS}


def _clean(key: str, value: str) -> str:
    text = " ".join(value.split())
    if not text:
        raise ValidationError(f"{key}: an empty value cannot be recorded")
    if key == "legal_form":
        return legal_form_setting(text)[0]
    if key == "vat_regime" and text not in VAT_REGIMES:
        raise ValidationError(f"vat_regime {text!r}: one of {', '.join(VAT_REGIMES)}")
    if key == "address_country":
        text = text.upper()
        if not re.fullmatch(r"[A-Z]{2}", text):
            raise ValidationError(f"address_country {value!r}: a two-letter ISO code (BE, NL…)")
    if key == "contact_email" and not _EMAIL_RE.fullmatch(text):
        raise ValidationError(f"contact_email {value!r} is not an e-mail address")
    if key == "card_payment_ibans":
        return _card_payment_ibans(value)
    if key == "financial_year_end":
        from komptine.exercise import parse_closing

        return parse_closing(text).month_day
    if key == "ticket_item_natures":
        from komptine.stripe_payouts import parse_item_natures

        return ",".join(f"{words}={nature}" for words, nature in parse_item_natures(value).items())
    if key == "place_names":
        from komptine.entities import parse_place_names

        return ",".join(parse_place_names(value))
    if key in ("fiche_fee_accounts", "fiche_non_fee_accounts"):
        from komptine.fiches import parse_fee_accounts

        return ",".join(sorted(parse_fee_accounts(key, value)))
    if key == "journal_source" and not _TAG_RE.fullmatch(text):
        raise ValidationError(
            f"journal_source {value!r}: a tag of letters, digits, '.', '_' or '-', as the "
            "import's --source writes it"
        )
    if key == "ticket_document_prefix" and not _TICKET_PREFIX_RE.fullmatch(text):
        raise ValidationError(
            f"ticket_document_prefix {value!r}: 1 to 20 letters and digits, written before "
            "each number of the payout import's documents"
        )
    return text


def _card_payment_ibans(value: str) -> str:
    """The IBANs of *value* (separated by commas), checked and stored in one spelling."""
    from komptine.entities import _normalize_iban
    from komptine.statements import iban_is_valid

    ibans = sorted({_normalize_iban(part) for part in value.split(",") if part.strip()})
    if not ibans:
        raise ValidationError("card_payment_ibans: give at least one IBAN")
    wrong = [iban for iban in ibans if not iban_is_valid(iban)]
    if wrong:
        raise ValidationError(f"card_payment_ibans: not a valid IBAN: {', '.join(wrong)}")
    return ",".join(ibans)


def enterprise_number_of(settings: dict[str, str | None]) -> str | None:
    """The company's enterprise number: its own setting, else a Belgian VAT number's digits."""
    number = settings["enterprise_number"]
    if not number:
        vat = (settings["vat_number"] or "").strip()
        if not vat.upper().startswith("BE"):
            return None
        number = vat[2:]
    digits = re.sub(r"\D", "", number)
    if len(digits) == 9:
        digits = "0" + digits
    return digits or None


def _filed_under_identity(conn: Connection) -> dict[str, list[str]]:
    """What komptine holds as filed under the company's numbers and model, by kind."""
    from komptine.vat import submission_is_filed

    def periods(rows) -> list[str]:
        return [
            f"{r['year']}-{'Q' if r['period_type'] == 'quarter' else 'M'}{r['period']}"
            for r in rows
        ]

    vat_rows = conn.execute(
        "SELECT period_type, year, period FROM vat_filings ORDER BY year, period"
    ).fetchall()
    submissions = conn.execute(
        "SELECT period_type, year, period, grid_data, submission_date FROM vat_submissions"
        " ORDER BY year, period"
    ).fetchall()
    imported = [
        f"{r['year']} ({json.loads(r['data'])['source_file']})"
        for r in conn.execute(
            "SELECT year, data FROM bnb_filing_data WHERE section_key = 'prior_override'"
            " ORDER BY year"
        ).fetchall()
        if "source_file" in json.loads(r["data"])
    ]
    return {
        "BNB-filed years": [
            str(r["year"])
            for r in conn.execute(
                "SELECT year FROM annual_filings WHERE bnb_filed_at IS NOT NULL ORDER BY year"
            ).fetchall()
        ],
        "BizTax-filed years": [
            str(r["year"])
            for r in conn.execute(
                "SELECT year FROM annual_filings WHERE biztax_filed_at IS NOT NULL ORDER BY year"
            ).fetchall()
        ],
        "VAT returns filed": sorted(
            set(periods(vat_rows))
            | set(
                periods(
                    [
                        r
                        for r in submissions
                        if submission_is_filed(r["grid_data"], submission_date=r["submission_date"])
                    ]
                )
            )
        ),
        "comparatives imported for": imported,
    }


def _refuse_if_filed(what: str, filed: dict[str, list[str]], kinds: tuple[str, ...]) -> None:
    held = [f"{kind} {', '.join(filed[kind])}" for kind in kinds if filed[kind]]
    if held:
        raise ValidationError(
            f"{what} cannot change: {display_name()} holds what was filed under it —"
            f" {'; '.join(held)}"
        )


_EVERY_FILING = (
    "BNB-filed years",
    "BizTax-filed years",
    "VAT returns filed",
    "comparatives imported for",
)


def _check_identity_changes(
    conn: Connection,
    current: dict[str, str | None],
    changed: dict[str, tuple[str | None, str | None]],
) -> None:
    """Refuse a change of the numbers or of the model that filed years carry.

    Recording a value that was empty is no change.  The enterprise number is what
    every annual account and return names; the VAT number what the VAT returns
    name (removing it, the enterprise number kept, leaves the annual accounts as
    they are); the model — with or without capital — what the annual accounts and
    the imported comparatives were drawn up in. Naming the form within the same
    model (an ``app`` company recorded as an SComm) changes no filing.
    """
    after = {key: changed[key][1] if key in changed else current[key] for key in current}
    numbers_before = enterprise_number_of(current)
    numbers_changed = numbers_before is not None and enterprise_number_of(after) != numbers_before
    vat_changed = "vat_number" in changed and changed["vat_number"][0] is not None
    # A missing form historically computed corporate tax too. Even the first explicit
    # PP selection would change the P&L and balance sheet of a closed year.
    pp_changed = (current["legal_form"] == "pp") != (after["legal_form"] == "pp")
    model_changed = pp_changed or ("legal_form" in changed and changed["legal_form"][0] is not None)
    if not (numbers_changed or vat_changed or model_changed):
        return
    filed = _filed_under_identity(conn)
    if numbers_changed:
        _refuse_if_filed(f"the enterprise number {numbers_before}", filed, _EVERY_FILING)
    if vat_changed:
        _refuse_if_filed(f"the VAT number {current['vat_number']}", filed, ("VAT returns filed",))
    if model_changed:
        _refuse_if_filed(
            f"the legal form's model ({current['legal_form']}: {display_name()} keeps one per"
            " company)",
            filed,
            ("BNB-filed years", "BizTax-filed years", "comparatives imported for"),
        )
    if pp_changed:
        _check_sole_proprietor_change(conn, filed, entering=after["legal_form"] == "pp")


def _check_sole_proprietor_change(
    conn: Connection, filed: dict[str, list[str]], *, entering: bool
) -> None:
    """A form correction must preserve the owner's postings and past results."""
    from datetime import date
    from decimal import Decimal

    from komptine.accounts import (
        SOLE_PROPRIETOR_ACCOUNT,
        _check_vat_decision_dependencies,
        get_account,
    )
    from komptine.journal import expandable_line_entry_ids, expansion_document_shares

    owner = get_account(conn, SOLE_PROPRIETOR_ACCOUNT)
    if entering and owner and owner.account_type != "equity":
        raise ValidationError(
            f"PP needs {owner.code} for owner equity. "
            f"Review the existing {owner.account_type} account first."
        )
    closed = conn.execute(
        "SELECT year FROM year_snapshots WHERE superseded_at IS NULL ORDER BY year LIMIT 1"
    ).fetchone()
    if closed:
        raise ValidationError(
            f"Year {closed['year']} is closed. Switching to or from PP would change how "
            "tax is calculated. Use a separate workspace for a different business."
        )
    if not entering:
        from komptine.fixed_assets import list_assets

        whole = [str(asset.id) for asset in list_assets(conn) if asset.full_first_year]
        if whole:
            raise ValidationError(
                f"Fixed asset(s) {', '.join(whole)} take a full first-year annuity, which a "
                "company cannot (art. 196 §2 CIR92). Set them back to pro rata first: "
                "komptine fa set-first-year <asset_id> pro-rata --username <who>."
            )
    filed_275f = conn.execute(
        "SELECT year FROM form_275f_data WHERE section_key = 'filed' ORDER BY year LIMIT 1"
    ).fetchone()
    if filed_275f:
        raise ValidationError(f"Year {filed_275f['year']} has a filed 275F. Cannot switch to PP.")
    if owner:
        # A write-off may already have consumed the old 411 balance, even
        # when this workspace has never recorded a filed VAT return.
        _check_vat_decision_dependencies(
            conn, owner.code, date.min.isoformat(), Decimal(0 if entering else 1)
        )
    if owner and filed["VAT returns filed"]:
        # Only PP assigns a private-use rule to 109. Do not reprice a linked
        # purchase on a filed return — whether recognised by its ledger VAT date,
        # dated inside a locked VAT period, or already declared in an invoice-basis
        # VAT filing (which would otherwise emit a grid 61/62 correction next quarter).
        # Plain contributions, drawings and owner-funding legs have no purchase share.
        entries = expandable_line_entry_ids(
            conn, "account_code = ?", [owner.code], owner_account=owner.code
        )
        dates: dict[tuple[int, str], str] = {}
        shares = expansion_document_shares(
            conn, entries, recognition_dates=dates, owner_account=owner.code
        )
        affected_docs = sorted(
            {
                doc_id
                for (_entry_id, doc_id), parts in shares.items()
                if any(code == owner.code for _, code in parts)
            }
        )
        if affected_docs:
            locked = _latest_locked_vat_date(conn)
            marks = ",".join("?" * len(affected_docs))
            doc_dates = {
                r["id"]: r["document_date"]
                for r in conn.execute(
                    f"SELECT id, document_date FROM documents WHERE id IN ({marks})",
                    affected_docs,
                ).fetchall()
            }
            declared_docs = {
                r["source_id"]
                for r in conn.execute(
                    "SELECT DISTINCT source_id FROM vat_filing_lines "
                    f"WHERE source = 'document' AND source_id IN ({marks})",
                    affected_docs,
                ).fetchall()
            }
            if any(
                doc_id in declared_docs
                or (
                    locked is not None
                    and (
                        dates[key] <= locked
                        or (doc_dates.get(doc_id) is not None and doc_dates[doc_id] <= locked)
                    )
                )
                for key, parts in shares.items()
                for doc_id in (key[1],)
                if any(code == owner.code for _, code in parts)
            ):
                _refuse_if_filed(
                    f"the VAT treatment of {owner.code}", filed, ("VAT returns filed",)
                )
    if not entering:
        from komptine.year_end import require_corporate_answers

        require_corporate_answers(conn)


def _period_end_date(period_type: str, year: int, period: int) -> str:
    """Last ISO calendar day (YYYY-MM-DD) of a VAT quarter or month."""
    import calendar

    month = period * 3 if period_type == "quarter" else period
    last_day = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-{last_day:02d}"


def _next_iso_day(iso_date: str) -> str:
    import datetime

    return (datetime.date.fromisoformat(iso_date) + datetime.timedelta(days=1)).isoformat()


def _latest_locked_vat_date(conn: Connection) -> str | None:
    """Latest ISO calendar date (inclusive) whose VAT treatment is locked by a close,
    BNB/BizTax filing, or filed VAT period.

    Closed and BNB/BizTax-filed years lock through their closing date; a filed VAT
    quarter or month locks only through that period's own end date (e.g. ``2026-03-31``
    for 2026-Q1), allowing mid-year regime transitions from the next quarter onward.
    """
    from komptine.exercise import exercise_end
    from komptine.vat import submission_is_filed

    dates: list[str] = []
    for sql in (
        "SELECT MAX(year) FROM year_snapshots WHERE superseded_at IS NULL",
        "SELECT MAX(year) FROM annual_filings"
        " WHERE bnb_filed_at IS NOT NULL OR biztax_filed_at IS NOT NULL",
    ):
        row = conn.execute(sql).fetchone()
        if row and row[0] is not None:
            dates.append(exercise_end(conn, int(row[0])))
    for r in conn.execute("SELECT period_type, year, period FROM vat_filings").fetchall():
        dates.append(_period_end_date(r["period_type"], int(r["year"]), int(r["period"])))
    for r in conn.execute(
        "SELECT period_type, year, period, grid_data, submission_date FROM vat_submissions"
    ).fetchall():
        if submission_is_filed(r["grid_data"], submission_date=r["submission_date"]):
            dates.append(_period_end_date(r["period_type"], int(r["year"]), int(r["period"])))
    return max(dates) if dates else None


def _check_non_deductible_transition_conflicts(
    conn: Connection,
    anchor: str | None,
) -> None:
    """Refuse switching input VAT from deductible to non-deductible over periods that
    already hold payroll 411 VAT, expired VAT write-offs, or positive fixed-asset
    recoverable-VAT overrides.

    Without this guard, switching eligibility retroactively would leave real 411
    postings on the ledger or double-count non-recoverable VAT alongside an existing
    write-off entry.
    """
    from komptine.vat import DEDUCTION_WINDOW_YEARS

    # 1. Existing payroll redistribution VAT on 411
    if anchor is None:
        payroll_row = conn.execute(
            "SELECT wr.id, je.entry_date, wrv.vat_amount "
            "FROM wage_redistribution_vat wrv "
            "JOIN wage_redistributions wr ON wr.id = wrv.redistribution_id "
            "JOIN journal_entries je ON je.id = wr.entry_id "
            "WHERE CAST(wrv.vat_amount AS REAL) != 0 "
            "ORDER BY je.entry_date LIMIT 1"
        ).fetchone()
    else:
        payroll_row = conn.execute(
            "SELECT wr.id, je.entry_date, wrv.vat_amount "
            "FROM wage_redistribution_vat wrv "
            "JOIN wage_redistributions wr ON wr.id = wrv.redistribution_id "
            "JOIN journal_entries je ON je.id = wr.entry_id "
            "WHERE CAST(wrv.vat_amount AS REAL) != 0 AND je.entry_date >= ? "
            "ORDER BY je.entry_date LIMIT 1",
            (anchor,),
        ).fetchone()
    if payroll_row is not None:
        raise ValidationError(
            f"cannot switch to non-deductible input VAT"
            f"{f' from {anchor}' if anchor else ''}: payroll redistribution #{payroll_row['id']}"
            f" on {payroll_row['entry_date']} posts recoverable VAT ({payroll_row['vat_amount']}"
            " EUR) to account 411 — delete or re-post it without 411 VAT first, or pass a"
            " later effective_from date"
        )

    # 2. Existing expired-VAT write-offs covering documents turning non-deductible
    try:
        wo_rows = conn.execute(
            "SELECT id, expiry_year, entry_id, amount, breakdown_json FROM vat_write_offs "
            "ORDER BY expiry_year"
        ).fetchall()
    except OperationalError:
        wo_rows = []
    for wo in wo_rows:
        conflict_date: str | None = None
        doc_ids: list[str] = []
        try:
            for item in json.loads(wo["breakdown_json"] or "[]"):
                if isinstance(item, dict) and item.get("document_id"):
                    doc_ids.append(str(item["document_id"]))
        except ValueError:
            pass
        if doc_ids:
            marks = ",".join("?" * len(doc_ids))
            dates = [
                r["document_date"]
                for r in conn.execute(
                    f"SELECT document_date FROM documents WHERE id IN ({marks})", doc_ids
                ).fetchall()
                if r["document_date"]
            ]
            if dates:
                latest_doc = max(dates)
                if anchor is None or latest_doc >= anchor:
                    conflict_date = latest_doc
        else:
            charge_end = f"{int(wo['expiry_year']) - DEDUCTION_WINDOW_YEARS:04d}-12-31"
            if anchor is None or charge_end >= anchor:
                conflict_date = charge_end
        if conflict_date is not None:
            raise ValidationError(
                f"cannot switch to non-deductible input VAT"
                f"{f' from {anchor}' if anchor else ''}: expired-VAT write-off for expiry year"
                f" {wo['expiry_year']} (entry #{wo['entry_id']}, {wo['amount']} EUR) covers"
                f" documents dated through {conflict_date} and would double-count expenses —"
                " delete the write-off first or pass a later effective_from date"
            )

    # 3. Positive fixed-asset recoverable_vat_override in periods turning non-deductible
    try:
        fa_rows = conn.execute(
            "SELECT fa.id, fa.acquisition_date, fa.recoverable_vat_override, "
            "fa.bank_transaction_id "
            "FROM fixed_assets fa "
            "WHERE fa.is_void = 0 AND fa.recoverable_vat_override IS NOT NULL "
            "AND CAST(fa.recoverable_vat_override AS REAL) > 0"
        ).fetchall()
    except OperationalError:
        fa_rows = []
    for fa in fa_rows:
        eff_date = fa["acquisition_date"]
        if fa["bank_transaction_id"] is not None:
            doc_row = conn.execute(
                "SELECT MAX(d.document_date) AS d FROM allocations a "
                "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
                "WHERE a.bank_transaction_id = ?",
                (fa["bank_transaction_id"],),
            ).fetchone()
            if doc_row and doc_row["d"]:
                eff_date = doc_row["d"]
        if anchor is None or (eff_date and eff_date >= anchor):
            raise ValidationError(
                f"cannot switch to non-deductible input VAT"
                f"{f' from {anchor}' if anchor else ''}: fixed asset #{fa['id']} on {eff_date}"
                f" carries a positive recoverable_vat_override ({fa['recoverable_vat_override']}"
                " EUR) — clear the override first or pass a later effective_from date"
            )


def _resolve_transition_anchor(
    conn: Connection,
    *,
    before_deductible: bool,
    after_deductible: bool,
    effective_from: str | None,
) -> tuple[bool, str | None]:
    """Validate ``effective_from`` and return ``(needs_write, anchor)``."""
    import datetime

    if effective_from is not None:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", effective_from):
            raise ValidationError(
                f"effective_from {effective_from!r}: expected an ISO date YYYY-MM-DD"
            )
        try:
            datetime.date.fromisoformat(effective_from)
        except ValueError as exc:
            raise ValidationError(
                f"effective_from {effective_from!r}: not a valid calendar date"
            ) from exc

    if before_deductible == after_deductible:
        # A routine edit on upgraded books must not replace the historical
        # treatment of closed years with the company's current eligibility.
        return False, None

    locked_through = _latest_locked_vat_date(conn)
    if effective_from is not None:
        if locked_through is not None and effective_from <= locked_through:
            raise ValidationError(
                f"effective_from {effective_from} falls on or before locked period end"
                f" {locked_through}: historical closed or filed periods keep their prior VAT"
                " eligibility"
            )
        anchor: str | None = effective_from
    elif locked_through is not None:
        anchor = _next_iso_day(locked_through)
    else:
        anchor = None
    return True, anchor


def _update_vat_deductibility_history(
    conn: Connection,
    *,
    before_policy,
    before_deductible: bool,
    after_deductible: bool,
    anchor: str | None,
    username: str,
) -> tuple[str | None, str | None] | None:
    """Persist ``vat_deductibility_history`` for an eligibility change or fresh exempt setup."""
    from komptine.audit import log_audit

    row = conn.execute(
        "SELECT value FROM company_info WHERE key = 'vat_deductibility_history'"
    ).fetchone()
    old_raw = row["value"] if row else None

    if anchor is None:
        if after_deductible:
            if old_raw is None:
                return None
            conn.execute("DELETE FROM company_info WHERE key = 'vat_deductibility_history'")
            log_audit(
                conn,
                username,
                "delete",
                "company_info",
                "vat_deductibility_history",
                {"value": {"old": old_raw, "new": None}},
            )
            return (old_raw, None)
        entries = [{"from": None, "deductible": False}]
    else:
        entries = [
            {"from": start, "deductible": flag}
            for start, flag in before_policy.periods
            if start is None or start < anchor
        ]
        if not entries:
            entries = [{"from": None, "deductible": before_deductible}]
        if entries[-1]["deductible"] != after_deductible:
            entries.append({"from": anchor, "deductible": after_deductible})

    new_raw = json.dumps(entries)
    if new_raw == old_raw:
        return None
    conn.execute(
        "INSERT OR REPLACE INTO company_info (key, value) VALUES ('vat_deductibility_history', ?)",
        (new_raw,),
    )
    log_audit(
        conn,
        username,
        "update" if old_raw is not None else "create",
        "company_info",
        "vat_deductibility_history",
        {"value": {"old": old_raw, "new": new_raw}},
    )
    return (old_raw, new_raw)


def preserve_legacy_vat_policy(conn: Connection, *, username: str) -> None:
    """Freeze the inferred policy before a new close can move the upgrade boundary.

    The first close of an upgraded exempt company is the last moment we can
    tell which years were already locked before the company-level rule existed.
    Record that distinction in the same transaction as the snapshot.
    """
    from komptine.vat import load_company_vat_policy

    if conn.execute(
        "SELECT 1 FROM company_info WHERE key = 'vat_deductibility_history'"
    ).fetchone():
        return
    policy = load_company_vat_policy(conn)
    if policy.always_deductible:
        return
    _update_vat_deductibility_history(
        conn,
        before_policy=policy,
        before_deductible=policy.periods[0][1],
        after_deductible=False,
        anchor=policy.periods[-1][0],
        username=username,
    )


#: What is recorded per exercise, or valued at its closing date: ``(what, query)``. Another
#: closing date would give it to other dates.
#: The closing entries ``open_items.book_unpaid`` wrote that still link their invoice.
_BOOKED_UNPAID_SQL = (
    "SELECT 1 FROM audit_log a "
    "JOIN entry_document_links edl ON edl.document_id = a.entity_id "
    "AND edl.entry_id = json_extract(a.changes, '$.entry_id.new') "
    "WHERE a.action = 'book_unpaid' AND a.entity_type = 'document'"
)

_HELD_PER_EXERCISE = (
    # A reopened year keeps its superseded snapshot, under the same number.
    ("closed years (reopened ones included)", "SELECT 1 FROM year_snapshots"),
    ("accepted differences with a closed year", "SELECT 1 FROM integrity_waivers"),
    ("filed years", "SELECT 1 FROM annual_filings"),
    ("data for the annual accounts", "SELECT 1 FROM bnb_filing_data"),
    ("data for the corporate tax return", "SELECT 1 FROM biztax_filing_data"),
    ("data for the 275F", "SELECT 1 FROM form_275f_data"),
    ("a corporate tax write-off", "SELECT 1 FROM tax_write_offs"),
    ("a published tax advice", "SELECT 1 FROM tax_advice"),
    ("playbook steps marked done", "SELECT 1 FROM playbook_steps"),
    ("prepaid or deferred amounts", "SELECT 1 FROM accruals"),
    ("a yearly breakdown of the wages", "SELECT 1 FROM wage_redistributions"),
    ("answers about the wages of a year", "SELECT 1 FROM wage_reconciliation_waivers"),
    ("a long first exercise", "SELECT 1 FROM company_info WHERE key = 'pnl_year_groups'"),
    (
        "assets with an earlier depreciation",
        "SELECT 1 FROM fixed_assets WHERE is_void = 0 AND prior_accumulated_through_year > 0",
    ),
    (
        "assets with a whole first annuity",
        "SELECT 1 FROM fixed_assets WHERE is_void = 0 AND full_first_year != 0",
    ),
    ("stock or provisions answered at a year end", "SELECT 1 FROM year_end_answers"),
    ("write-downs of customer invoices", "SELECT 1 FROM receivable_write_downs"),
    # The closing entry of an invoice unpaid at the closing date is dated that day: under
    # another closing date it would sit in another exercise, with its revenue or charge.
    # Read from book_unpaid's own audit rows, so a closing entry whose accounts changed since
    # still holds the date, and an invoice booked by hand on 400 / 440 does not.
    ("invoices booked unpaid at a closing date", _BOOKED_UNPAID_SQL),
    ("invoices booked unpaid and settled", "SELECT 1 FROM open_item_settlements"),
    ("vehicles", "SELECT 1 FROM vehicles"),
    ("positions in other currencies", "SELECT 1 FROM positions WHERE is_void = 0"),
)


def _check_closing_change(conn: Connection, old: str | None, new: str | None) -> None:
    """Refuse another closing date once something is recorded under the present one.

    A company that changes its closing date has one transitional exercise, shorter or
    longer than a year, which komptine does not compute yet: the setting is for a company
    that always closed on that date, recorded before its first year end.
    """
    if (old or "12-31") == (new or "12-31"):
        return
    held = [
        what
        for what, query in _HELD_PER_EXERCISE
        if conn.execute(f"{query} LIMIT 1").fetchone() is not None
    ]
    if held:
        raise ValidationError(
            f"the closing date cannot change: {display_name()} holds {', '.join(held)}, by"
            f" exercises closing on {old or '12-31'}"
        )


def _first_quarter_from(day: str) -> tuple[int, int]:
    """The first calendar quarter that starts on or after ``day`` (ISO).

    The quarter holding a regime change in its middle still has days under the former
    regime, and komptine files its return: an exemption from 1 September leaves July and
    August in the third quarter's return.
    """
    year, month = int(day[:4]), int(day[5:7])
    quarter = (month - 1) // 3 + 1
    if day[8:10] == "01" and month in (1, 4, 7, 10):
        return year, quarter
    return (year + 1, 1) if quarter == 4 else (year, quarter + 1)


def set_company(
    conn: Connection,
    changes: dict[str, str | None],
    *,
    username: str,
    effective_from: str | None = None,
    basis: str | None = None,
) -> dict[str, tuple[str | None, str | None]]:
    """Record company settings, audited; returns ``{key: (old, new)}`` for what changed.

    The VAT and enterprise numbers are checked together — including against the
    one already recorded when only one of them changes — and the company's own
    entity follows its VAT number, so that its invoices are recognised as its own:
    a new number is given to it, a former one taken off it.

    Once something was filed under them, the numbers and the legal form's model no
    longer change (:func:`_check_identity_changes`); recording one that was empty
    stays possible.

    An exempt entity can have an enterprise number alone. A franchise business can
    record its enterprise number first, with VAT identification still outstanding.
    Explicitly removing a registered number clears a non-exempt regime unless the
    caller supplies the regime again. Only quarterly filing can remain active.

    ``financial_year_end`` needs a ``basis`` (the article of the statutes), kept in the
    audit log, and is refused once something is recorded by exercise
    (:func:`_check_closing_change`).

    Every check runs before the first write, and nothing is committed here — the
    own entity and its VAT numbers included (audited too): the caller commits, so a
    refused call leaves nothing behind.
    """
    from komptine.audit import log_audit
    from komptine.entities import (
        create_own_entity,
        find_entity_by_vat,
        insert_vat_number,
        own_entity_id,
    )

    who = (username or "").strip()
    if not who:
        raise ValidationError("set_company requires a username")
    unknown = sorted(set(changes) - set(SETTING_KEYS))
    if unknown:
        raise ValidationError(f"not a company setting: {', '.join(unknown)}")
    if not changes:
        raise ValidationError("nothing to record")
    required = sorted(k for k, value in changes.items() if value is None and k not in REMOVABLE)
    if required:
        raise ValidationError(f"{', '.join(required)}: only {', '.join(REMOVABLE)} can be removed")
    derived = sorted(set(changes) & set(DERIVED))
    if derived:
        raise ValidationError(
            f"{', '.join(derived)}: recorded with the legal form — give legal_form the form's"
            " name (komptine company set --legal-form SComm)"
        )

    current = load_company(conn)
    cleaned = {key: None if value is None else _clean(key, value) for key, value in changes.items()}
    if "legal_form" in cleaned:
        # The form's code follows the legal form: recorded when the form is named, kept
        # when only its own model is given again, removed when the model changes.
        model, code = legal_form_setting(changes["legal_form"])
        if code is None and model == current["legal_form"] and model != "pp":
            code = current["legal_form_code"]
        cleaned["legal_form_code"] = code
        _refuse_leaving_partnership(conn, current["legal_form_code"], code)
    if "vat_number" in cleaned or "enterprise_number" in cleaned:
        vat_in = cleaned["vat_number"] if "vat_number" in cleaned else current["vat_number"]
        number_in = cleaned.get("enterprise_number", current["enterprise_number"])
        vat, number = belgian_identity(vat_in, number_in)
        if "vat_number" in cleaned:
            cleaned["vat_number"] = vat
        if "enterprise_number" in cleaned or current["enterprise_number"] is not None:
            cleaned["enterprise_number"] = number

    changed = {
        key: (current[key], value) for key, value in cleaned.items() if current[key] != value
    }
    vat_after = cleaned["vat_number"] if "vat_number" in cleaned else current["vat_number"]
    if vat_after is None and cleaned.get("vat_regime") not in (None, "exempt"):
        if cleaned["vat_regime"] != "franchise":
            raise ValidationError("the VAT regime goes with a VAT number: record the number first")
        if not cleaned.get("enterprise_number", current["enterprise_number"]):
            raise ValidationError("record the company's enterprise number or VAT number first")
    if (
        vat_after is None
        and "vat_number" in changed
        and "vat_regime" not in cleaned
        and current["vat_regime"] not in (None, "exempt")
    ):
        changed["vat_regime"] = (current["vat_regime"], None)
    _check_identity_changes(conn, current, changed)
    ground = (basis or "").strip()
    if "financial_year_end" in changed:
        if not ground:
            raise ValidationError(
                "the closing date needs a basis: the article of the statutes that sets it"
            )
        _check_closing_change(conn, *changed["financial_year_end"])

    from komptine.vat import deductible_for_identity, load_company_vat_policy

    before_policy = load_company_vat_policy(conn)
    after_state = {key: changed[key][1] if key in changed else current[key] for key in current}
    before_deductible = deductible_for_identity(
        current["vat_regime"], current["vat_number"], current["enterprise_number"]
    )
    after_deductible = deductible_for_identity(
        after_state["vat_regime"], after_state["vat_number"], after_state["enterprise_number"]
    )
    needs_hist_write, transition_anchor = _resolve_transition_anchor(
        conn,
        before_deductible=before_deductible,
        after_deductible=after_deductible,
        effective_from=effective_from,
    )
    if before_deductible and not after_deductible:
        _check_non_deductible_transition_conflicts(conn, transition_anchor)

    # The own entity follows the VAT number: decided here, written below.
    new_vat = changed["vat_number"][1] if "vat_number" in changed else None
    old_vat = changed["vat_number"][0] if "vat_number" in changed else None
    own_id = own_entity_id(conn)
    name = cleaned.get("name") or current["name"]
    holder = None
    if new_vat is not None:
        if not name:
            raise ValidationError("record the company's name before its VAT number")
        holder = find_entity_by_vat(conn, new_vat)
        if holder is not None and holder.id != own_id:
            raise ValidationError(
                f"VAT number {new_vat} belongs to another entity (#{holder.id} {holder.name})"
            )
    regime = changed["vat_regime"][1] if "vat_regime" in changed else None
    if "vat_number" in changed and new_vat is None:
        stop_basis = "the company has no VAT number"
    elif regime not in (None, "quarterly"):
        stop_basis = (
            f"the company's VAT regime is {regime}: {display_name()} prepares quarterly returns"
            " only"
        )
    else:
        stop_basis = None

    # Writes.  Stopping or ending vat_filing goes first: it may still refuse, before anything else.
    ended = None
    ended_from_quarter: tuple[str | None, str] | None = None
    if stop_basis is not None:
        from komptine.vat_filing import disable_vat_filing, end_vat_filing, filing_mode

        active_mode = filing_mode(conn)
        if active_mode is not None:
            # Unpaid invoices depend on the filing interval even before the first
            # export. Keep the earlier quarters and never extend an existing end.
            stop = None
            if transition_anchor is not None:
                stop = _first_quarter_from(transition_anchor)
            if stop is not None and stop > active_mode.start:
                if active_mode.end is None or stop < active_mode.end:
                    end_label = f"{stop[0]}-Q{stop[1]}"
                    end_vat_filing(conn, from_quarter=end_label, basis=stop_basis, username=who)
                    ended_from_quarter = (active_mode.end_label, end_label)
            elif active_mode.end is None or stop is not None:
                ended = disable_vat_filing(conn, basis=stop_basis, username=who)
    if new_vat is not None and holder is None:
        if own_id is None:
            own_id = create_own_entity(conn, name, username=who)
        number = insert_vat_number(conn, own_id, new_vat)
        log_audit(
            conn,
            who,
            "create",
            "entity_vat_number",
            number.id,
            {
                "entity_id": {"old": None, "new": own_id},
                "vat_number": {"old": None, "new": number.vat_number},
            },
        )
    if old_vat is not None and not _same_vat(old_vat, new_vat):
        _release_own_vat(conn, old_vat, username=who)
    for key, (old, new) in changed.items():
        if new is None:
            conn.execute("DELETE FROM company_info WHERE key = ?", (key,))
            action = "delete"
        else:
            conn.execute(
                "INSERT OR REPLACE INTO company_info (key, value) VALUES (?, ?)", (key, new)
            )
            action = "update" if old is not None else "create"
        detail = {"value": {"old": old, "new": new}}
        if key == "financial_year_end":
            detail["basis"] = {"old": None, "new": ground}
        log_audit(conn, who, action, "company_info", key, detail)
    if needs_hist_write:
        hist_change = _update_vat_deductibility_history(
            conn,
            before_policy=before_policy,
            before_deductible=before_deductible,
            after_deductible=after_deductible,
            anchor=transition_anchor,
            username=who,
        )
        if hist_change is not None:
            changed["vat_deductibility_history"] = hist_change
    if ended is not None:
        changed["vat_filing_start"] = (ended.start_label, None)
    if ended_from_quarter is not None:
        changed["vat_filing_end"] = ended_from_quarter
    return changed


def _same_vat(first: str, second: str | None) -> bool:
    from komptine.utils import VatNumber

    a, b = VatNumber.parse(first), VatNumber.parse(second)
    return a is not None and b is not None and a.core == b.core


def _release_own_vat(conn: Connection, vat: str, *, username: str) -> None:
    """Take a former VAT number of the company off its own entity, audited; never commits."""
    from komptine.audit import log_audit
    from komptine.entities import delete_vat_number, list_vat_numbers, own_entity_id
    from komptine.utils import VatNumber

    parsed = VatNumber.parse(vat)
    own_id = own_entity_id(conn)
    if parsed is None or own_id is None:
        return
    for entry in list_vat_numbers(conn, own_id):
        if entry.vat_number == parsed.core:
            delete_vat_number(conn, entry.id)
            log_audit(
                conn,
                username,
                "delete",
                "entity_vat_number",
                entry.id,
                {
                    "entity_id": {"old": own_id, "new": None},
                    "vat_number": {"old": entry.vat_number, "new": None},
                },
            )


def missing_for_exports(settings: dict[str, str | None]) -> dict[str, list[str]]:
    """``{export: [what is missing, …]}`` for the exports that read the company's settings.

    Each list is what that exporter requires: the Belcotax envelope of the 281.50
    slips needs the name, the address, a contact person (first or last name), the
    phone and e-mail, and the enterprise number — recorded, or the digits of the VAT
    number when that is all there is.
    """
    needs = {
        "SAF-T": ["address_street", "address_postal", "address_city", "contact_email"],
        "281.50 (Belcotax)": [
            "name",
            "address_street",
            "address_postal",
            "address_city",
            "contact_phone",
            "contact_email",
        ],
        "275F": ["address_street", "address_postal", "address_city"],
    }
    if settings["legal_form"] == "pp":
        del needs["275F"]
    missing = {export: [key for key in keys if not settings[key]] for export, keys in needs.items()}
    belcotax = missing["281.50 (Belcotax)"]
    if not (settings["contact_first"] or settings["contact_last"]):
        belcotax.append("contact_first or contact_last")
    if enterprise_number_of(settings) is None:
        belcotax.append("enterprise_number (or a Belgian VAT number)")
    return {export: keys for export, keys in missing.items() if keys}

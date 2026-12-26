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

The legal form is recorded as its model (``legal_form``: ``kap`` or ``app``), which every
export reads, and, when the form itself is named (SRL, SComm…), as its code
(``legal_form_code``, a member of ``bnb.LEGAL_FORMS``). :func:`is_partnership` is the
one question the form-aware surfaces ask of it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from komptine.branding import display_name
from komptine.db import Connection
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
    Setting("legal_form", "Legal form: kap (SA/NV) or app (SRL/BV, SC/CV, SNC/VOF, SComm/CommV)"),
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

LEGAL_FORMS = ("kap", "app")
#: Recorded with ``legal_form``, by the form's name: never set on its own.
DERIVED = ("legal_form_code",)
#: What a refused legal form is told, wherever it is typed.
LEGAL_FORM_CHOICES = (
    "'kap' (with capital: SA/NV), 'app' (without capital: SRL/BV, SC/CV, SNC/VOF,"
    " SComm/CommV), or the form's own name (SRL, BV, SA, NV, SC, CV, SNC, VOF, SComm, CommV)"
)
#: How a company files its VAT: periodic returns each quarter or each month, ``mixed``
#: (partly exempt, with a pro-rata deduction), the small-business ``franchise`` (no
#: periodic return), or ``exempt``. komptine prepares quarterly returns only.
VAT_REGIMES = ("quarterly", "monthly", "mixed", "franchise", "exempt")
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
    """The model (``kap`` / ``app``) and, when the form itself is named, its code.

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
    for form in FORMS:
        if key in {name.casefold() for name in (form.code, form.fr, form.nl, *form.aliases)}:
            return form.model, form.code
    raise ValidationError(f"legal form {text!r}: give {LEGAL_FORM_CHOICES}")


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
    model_changed = "legal_form" in changed and changed["legal_form"][0] is not None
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


def set_company(
    conn: Connection, changes: dict[str, str | None], *, username: str
) -> dict[str, tuple[str | None, str | None]]:
    """Record company settings, audited; returns ``{key: (old, new)}`` for what changed.

    The VAT and enterprise numbers are checked together — including against the
    one already recorded when only one of them changes — and the company's own
    entity follows its VAT number, so that its invoices are recognised as its own:
    a new number is given to it, a former one taken off it.

    Once something was filed under them, the numbers and the legal form's model no
    longer change (:func:`_check_identity_changes`); recording one that was empty
    stays possible.

    ``vat_number`` may be None: the company has no VAT number. It is removed with its
    VAT regime, and if komptine prepared the company's VAT returns it stops
    (``vat_filing_start`` in the result; refused once a return or a regularisation is
    recorded). ``vat_regime`` (:data:`VAT_REGIMES`) goes with a VAT number; a regime
    other than quarterly stops komptine's VAT returns the same way.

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
        if code is None and model == current["legal_form"]:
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
    if cleaned.get("vat_regime") is not None and vat_after is None:
        raise ValidationError("the VAT regime goes with a VAT number: record the number first")
    if vat_after is None and current["vat_regime"] is not None:
        changed["vat_regime"] = (current["vat_regime"], None)  # no VAT number, no VAT regime
    _check_identity_changes(conn, current, changed)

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

    # Writes.  disable_vat_filing goes first: it may still refuse, before anything else.
    ended = None
    if stop_basis is not None:
        from komptine.vat_filing import disable_vat_filing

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
        log_audit(conn, who, action, "company_info", key, {"value": {"old": old, "new": new}})
    if ended is not None:
        changed["vat_filing_start"] = (ended.start_label, None)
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
    missing = {export: [key for key in keys if not settings[key]] for export, keys in needs.items()}
    belcotax = missing["281.50 (Belcotax)"]
    if not (settings["contact_first"] or settings["contact_last"]):
        belcotax.append("contact_first or contact_last")
    if enterprise_number_of(settings) is None:
        belcotax.append("enterprise_number (or a Belgian VAT number)")
    return {export: keys for export, keys in missing.items() if keys}

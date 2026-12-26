"""The yearly BNB filing identity: the audited writers of the CLI and the export page.

The annual accounts carry an identification (legal form, registered office, court, the
date of the last deed and of the general meeting's approval), the directors, and annex
texts (the valuation rules, other information). Each has an audited writer here, used
by an agent, by anyone without the dashboard, and by the export page's forms.

The company's name and numbers are not part of the yearly identification: the
company's settings hold them (:func:`komptine.company.set_company`) and the deposit takes
them from there, so no yearly copy can disagree with them.

A year inherits the previous year's identification and directors
(:func:`komptine.bnb.load_identification`, :func:`komptine.bnb.load_directors`; the approval
date is annual and never inherited, a mandate is never carried into a year it does not
cover), so a change starts from that carried copy and records the year's own section.
Writing to a BNB-filed year is refused by :func:`komptine.bnb.save_filing_data`, and so is
a write that a later BNB-filed year inherits: a filed year never changes. The caller
commits.
"""

from __future__ import annotations

import re
from datetime import date

from komptine import bnb
from komptine.db import Connection
from komptine.exceptions import ValidationError

IDENTIFICATION_FIELDS = (
    "legal_form",
    "street",
    "street_number",
    "postal_code",
    "city",
    "country",
    "court",
    "deposit_date",
    "approval_date",
)
#: The company's settings, never copied into the yearly identification.
COMPANY_FIELDS = ("name", "enterprise_number")
DIRECTOR_FIELDS = (
    "first_name",
    "last_name",
    "function",
    "start",
    "end",
    "street",
    "street_number",
    "postal_code",
    "city",
    "country",
)
TEXT_SECTIONS = ("valuation", "other_info")
_DATE_FIELDS = ("deposit_date", "approval_date", "start", "end")


def _clean(field: str, value: str) -> str:
    """One field of the identification or of a director, validated and normalised."""
    text = " ".join(str(value).split())
    if not text:
        raise ValidationError(f"{field}: an empty value cannot be recorded")
    if field in _DATE_FIELDS:
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError as exc:
            raise ValidationError(f"{field} {value!r}: a date YYYY-MM-DD") from exc
    if field == "country":
        if not re.fullmatch(r"[A-Za-z]{2}", text):
            raise ValidationError(f"country {value!r}: a two-letter ISO code (BE, NL…)")
        return text.upper()
    if field == "legal_form":
        return bnb.resolve_legal_form(text).code
    if field == "function":
        return bnb._DIRECTOR_FUNCTION_ALIASES.get(text.lower(), text)
    return text


def _check_postal_code(record: dict) -> None:
    belgian = record.get("country", "BE") == "BE" and "postal_code" in record
    if belgian and not re.fullmatch(r"\d{4}", record["postal_code"]):
        raise ValidationError(f"postal_code {record['postal_code']!r}: four digits in Belgium")


def _section_label(section: str) -> str:
    return "directors" if section == "2.1" else section


def _raw_section_from(conn: Connection, section: str, year: int) -> dict | None:
    """``section`` as recorded by ``year`` or the nearest year before it, untouched."""
    for source in range(year, year - 26, -1):
        data = bnb.load_filing_data(conn, source, section)
        if data is not None:
            return data
    return None


def refuse_change_inherited_by_filed_year(
    conn: Connection, year: int, section: str, data: dict | None
) -> None:
    """Refuse recording ``data`` (None: removing it) as ``year``'s identification or
    directors when a later BNB-filed year inherits them and would change.

    A filed year has no section of its own to protect it: it shows what it inherits.
    Only what the heir actually sees counts — the approval date is never inherited.
    """
    from komptine.year_close import is_bnb_filed

    loader = {"identification": bnb.load_identification, "2.1": bnb.load_directors}[section]
    replacement = data if data is not None else _raw_section_from(conn, section, year - 1)
    if section == "identification" and replacement is not None:
        replacement = {k: v for k, v in replacement.items() if k != "approval_date"}
    for later in range(year + 1, year + 26):
        if bnb.load_filing_data(conn, later, section) is not None:
            return  # the years after `later` inherit from it, not from `year`
        if is_bnb_filed(conn, later) and loader(conn, later) != replacement:
            label = _section_label(section)
            raise ValidationError(
                f"{later} is BNB-filed and inherits the {label} of {year}: a filed year never"
                f" changes, so the {label} of {year} cannot change either"
            )


def _save(conn: Connection, year: int, section: str, data: dict, *, username: str) -> None:
    from komptine.audit import log_audit

    who = (username or "").strip()
    if not who:
        raise ValidationError("a username is required")
    if section in ("identification", "2.1"):
        refuse_change_inherited_by_filed_year(conn, year, section, data)
    previous = bnb.load_filing_data(conn, year, section)
    bnb.save_filing_data(conn, year, section, data)
    log_audit(
        conn,
        who,
        "update" if previous is not None else "create",
        "bnb_filing_data",
        f"{year}/{section}",
        {"data": {"old": previous, "new": data}},
    )


def seed_identification_from_prior(conn: Connection, year: int, *, username: str) -> dict:
    """Materialise the carried identification + directors into ``year``, audited.

    Copies what ``year`` inherits (:func:`komptine.bnb.load_identification` /
    :func:`komptine.bnb.load_directors`) into its own ``identification`` and ``2.1``
    sections, so they can be edited on the export page.  A section ``year``
    already has is left untouched (``already_present``).  The copy goes through
    the audited writer, which refuses it when a later BNB-filed year inherits the
    section and would change.  Returns ``{"identification": ...,
    "directors": ...}``, each ``"copied"``, ``"already_present"`` or ``"none"``.
    """
    result: dict[str, str] = {}
    for section, loader in (
        ("identification", bnb.load_identification),
        ("2.1", bnb.load_directors),
    ):
        label = _section_label(section)
        if bnb.load_filing_data(conn, year, section) is not None:
            result[label] = "already_present"
            continue
        carried = loader(conn, year)
        if carried is None:
            result[label] = "none"
            continue
        if section == "identification":
            # The name and the numbers are the company's settings: never copied on.
            carried = {k: v for k, v in carried.items() if k not in ("name", "enterprise_number")}
        _save(conn, year, section, carried, username=username)
        result[label] = "copied"
    return result


#: The sections the export page records through its generic form: what a filer
#: fills in, on either model, plus the micro model's administrators' relations.
#: Never what komptine derives (``prior_override``), and not the identity, which has
#: its own writers above.
PAGE_SECTIONS = (
    frozenset(
        key
        for schema in ("micro", "abridged")
        for key, _display, _nl, _fr, kind in bnb._get_sections_for_schema(schema)
        if kind != "auto"
    )
    - {"identification", "2.1"}
) | {"admin"}


def record_section(conn: Connection, year: int, section: str, data: dict, *, username: str) -> None:
    """Record one section the export page edits, audited.

    Any other key is refused, ``prior_override`` above all: stored unchecked, it
    broke the export page.  An annex text goes through :func:`set_annex_text`,
    which refuses an empty text; « sans objet » is recorded as such.  Blocked for
    a BNB-filed year, like every manual section.  The caller commits.
    """
    if section not in PAGE_SECTIONS:
        raise ValidationError(f"{section!r} is not a section the export page records")
    if section in TEXT_SECTIONS and not data.get("sans_objet"):
        set_annex_text(conn, year, section, str(data.get("text", "")), username=username)
        return
    _save(conn, year, section, data, username=username)


def identification_source(conn: Connection, year: int) -> int | None:
    """The year whose identification ``year`` uses: its own, or the one it inherits."""
    for source in range(year, year - 26, -1):
        if bnb.load_filing_data(conn, source, "identification") is not None:
            return source
    return None


def carried_identification(conn: Connection, year: int) -> dict:
    """The identification ``year`` uses (own or inherited), without the company's settings.

    A name or an enterprise number recorded in an identification before they moved to
    the company's settings is left out: it is never written again.
    """
    carried = bnb.load_identification(conn, year) or {}
    return {k: v for k, v in carried.items() if k not in COMPANY_FIELDS}


def _check_identification(
    conn: Connection, year: int, data: dict, changed: set[str], *, today: date | None
) -> None:
    """The checks of the identification fields being written (``changed``).

    ``today`` (left out: the computer's date) bounds the general meeting's approval date:
    a meeting still to come has no date to record.
    """
    if changed & {"postal_code", "country"}:
        _check_postal_code(data)
    if "legal_form" in changed:
        form = bnb.resolve_legal_form(data["legal_form"])
        model = bnb.company_model(conn)
        if form.model != model:
            kind = "with" if form.model == "kap" else "without"
            raise ValidationError(
                f"legal form {form.fr}/{form.nl} is a company {kind} capital ({form.model}), but"
                f" the company's annual accounts are the '{model}' model: correct the company's"
                " legal form first (komptine company set --legal-form)"
            )
        if not form.partnership and bnb.load_no_deposit(conn, year) is not None:
            raise ValidationError(
                f"{year} records that no deposit is due (art. 3:9 CSA), which is for an SNC/VOF"
                f" or an SComm/CommV, not a {form.fr}/{form.nl}: withdraw that decision first"
                f" (komptine bnb clear-no-deposit --year {year} --reason … --username <you>)"
            )
    if "approval_date" in changed:
        _start, end = bnb.exercise_window(conn, year)
        if data["approval_date"] <= end:
            raise ValidationError(
                f"approval_date {data['approval_date']}: the general meeting approves the"
                f" accounts after the exercise ends ({end})"
            )
        day = (date.today() if today is None else today).isoformat()
        if data["approval_date"] > day:
            raise ValidationError(
                f"approval_date {data['approval_date']}: the general meeting has not met yet —"
                " record its date once it has approved the accounts. Until then the iXBRL"
                " (annual-accounts.html) shows them for the meeting"
            )


def _refuse_company_fields(fields) -> None:
    company = sorted(set(fields) & set(COMPANY_FIELDS))
    if company:
        raise ValidationError(
            f"{', '.join(company)}: the company's settings, not the yearly identification —"
            " komptine company set --name / --enterprise-number"
        )


def update_identification(
    conn: Connection,
    year: int,
    changes: dict[str, str],
    *,
    username: str,
    today: date | None = None,
) -> dict:
    """Record fields of ``year``'s identification on top of what it inherits.

    ``today`` (left out: the computer's date) refuses a general meeting still to come.
    """
    _refuse_company_fields(changes)
    unknown = sorted(set(changes) - set(IDENTIFICATION_FIELDS))
    if unknown:
        raise ValidationError(f"not an identification field: {', '.join(unknown)}")
    if not changes:
        raise ValidationError("nothing to record")
    data = carried_identification(conn, year)
    cleaned = {field: _clean(field, value) for field, value in changes.items()}
    data.update(cleaned)
    _check_identification(conn, year, data, set(cleaned), today=today)
    _save(conn, year, "identification", data, username=username)
    return data


def replace_identification(
    conn: Connection,
    year: int,
    fields: dict[str, str],
    *,
    username: str,
    today: date | None = None,
) -> dict:
    """The export page's form: ``fields`` (every identification field) become the year's.

    A field equal to what the year uses now is kept as recorded — a spelling recorded
    before the legal-form codes stays as it is; a changed field is validated as by
    :func:`update_identification`; an empty one is left out.
    """
    _refuse_company_fields(fields)
    if set(fields) != set(IDENTIFICATION_FIELDS):
        raise ValidationError(
            "the identification form gives every field: "
            + ", ".join(sorted(set(fields) ^ set(IDENTIFICATION_FIELDS)))
        )
    current = carried_identification(conn, year)
    data: dict[str, str] = {}
    changed: set[str] = set()
    for field in IDENTIFICATION_FIELDS:
        value = " ".join(str(fields[field]).split())
        if not value:
            continue
        if field in current and value == current[field]:
            data[field] = current[field]
            continue
        data[field] = _clean(field, value)
        changed.add(field)
    _check_identification(conn, year, data, changed, today=today)
    _save(conn, year, "identification", data, username=username)
    return data


def directors(conn: Connection, year: int) -> list[dict]:
    """``year``'s directors: its own list, or the one it inherits."""
    section = bnb.load_directors(conn, year) or {}
    return [] if section.get("sans_objet") else list(section.get("directors", []))


def _same_person(director: dict, first_name: str, last_name: str) -> bool:
    return (
        director.get("first_name", "").casefold() == first_name.casefold()
        and director.get("last_name", "").casefold() == last_name.casefold()
    )


def _clean_director(conn: Connection, year: int, fields: dict, *, complete: bool) -> dict:
    """A director's fields validated for ``year``; ``complete`` asks every required one."""
    unknown = sorted(set(fields) - set(DIRECTOR_FIELDS))
    if unknown:
        raise ValidationError(f"not a director field: {', '.join(unknown)}")
    director = {field: _clean(field, value) for field, value in fields.items() if value}
    if complete:
        missing = [f for f in bnb.REQUIRED_DIRECTOR_FIELDS if f not in director]
        if missing:
            raise ValidationError(f"a director needs: {', '.join(missing)}")
    _check_postal_code(director)
    if "start" in director and "end" in director and director["end"] < director["start"]:
        raise ValidationError("the mandate ends before it starts")
    start, end = bnb.exercise_window(conn, year)
    if not bnb.mandate_covers(director, start, end):
        who = f"{director.get('first_name', '')} {director.get('last_name', '')}".strip()
        raise ValidationError(
            f"{who}: the mandate ({director.get('start', '…')} → {director.get('end', '…')})"
            f" does not cover the exercise {start} → {end}"
        )
    return director


def add_director(conn: Connection, year: int, fields: dict[str, str], *, username: str) -> dict:
    """Add a natural-person director to ``year``'s list (the inherited one, if any)."""
    director = _clean_director(conn, year, fields, complete=True)
    current = directors(conn, year)
    if any(_same_person(d, director["first_name"], director["last_name"]) for d in current):
        raise ValidationError(
            f"{director['first_name']} {director['last_name']} is already a director in {year}:"
            " remove the entry first to change it"
        )
    _save(conn, year, "2.1", {"directors": [*current, director]}, username=username)
    return director


def remove_director(
    conn: Connection, year: int, first_name: str, last_name: str, *, username: str
) -> None:
    """Remove a director from ``year``'s list (the inherited one, if any)."""
    current = directors(conn, year)
    kept = [d for d in current if not _same_person(d, first_name, last_name)]
    if len(kept) == len(current):
        raise ValidationError(f"no director {first_name} {last_name} in {year}")
    _save(conn, year, "2.1", {"directors": kept}, username=username)


def set_directors(
    conn: Connection, year: int, rows: list[dict[str, str]], *, sans_objet: bool, username: str
) -> dict:
    """The export page's form: ``rows`` become ``year``'s directors, or « sans objet ».

    A row equal to a director the year lists now is kept as recorded — a function
    typed in words stays as typed; a changed row is validated field by field (formats,
    a mandate that covers the exercise) and may still be incomplete: the readiness
    check names what a deposit needs.
    """
    if sans_objet:
        data: dict = {"sans_objet": True}
    else:
        current = directors(conn, year)
        listed: list[dict] = []
        for row in rows:
            posted = {field: value for field, value in row.items() if value}
            same = [d for d in current if {f: d[f] for f in DIRECTOR_FIELDS if d.get(f)} == posted]
            listed.append(same[0] if same else _clean_director(conn, year, posted, complete=False))
        data = {"directors": listed}
    _save(conn, year, "2.1", data, username=username)
    return data


def set_annex_text(conn: Connection, year: int, section: str, text: str, *, username: str) -> None:
    """Record one annex text of ``year``: the valuation rules or other information."""
    if section not in TEXT_SECTIONS:
        raise ValidationError(f"annex text {section!r}: one of {', '.join(TEXT_SECTIONS)}")
    body = text.strip()
    if not body:
        raise ValidationError(f"{section}: the text is empty (to remove it, clear it)")
    _save(conn, year, section, {"text": body}, username=username)


def clear_annex_text(conn: Connection, year: int, section: str, *, username: str) -> dict:
    """Remove one annex text of ``year``, audited with what it said; returns that."""
    from komptine.audit import log_audit

    if section not in TEXT_SECTIONS:
        raise ValidationError(f"annex text {section!r}: one of {', '.join(TEXT_SECTIONS)}")
    who = (username or "").strip()
    if not who:
        raise ValidationError("a username is required")
    previous = bnb.delete_filing_data(conn, year, section)
    if previous is None:
        raise ValidationError(f"{year} has no {section} text recorded")
    log_audit(
        conn,
        who,
        "delete",
        "bnb_filing_data",
        f"{year}/{section}",
        {"data": {"old": previous, "new": None}},
    )
    return previous

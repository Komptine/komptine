"""Import a filed annual-accounts XBRL in the current CBSO (dimensional) format.

A company that arrives in komptine with last year's accounts already filed needs three
things from that filing: last year's figures as this year's comparatives, the filing
identity (address, court, directors, annex texts) and an opening balance.  This
module reads the instance the National Bank's Central Balance Sheet Office publishes
and provides each of them:

* :func:`parse_cbso_xbrl` maps every numeric fact onto komptine's own rubric codes by
  inverting the emission tables of :mod:`komptine.bnb` — so the reading cannot drift
  from what komptine itself writes — and reads the identification, the directors and
  the annex texts;
* :func:`check_filing` holds the refusals every use of a filing shares (another
  company, another model, an exercise filed in komptine, a partial file);
* :func:`import_prior_xbrl` is the audited writer that records them, and
  :func:`import_prior_comparatives` the export page's upload (comparatives only);
* :func:`opening_draft` turns the filed balance sheet into a draft opening entry,
  one default account per rubric, and lists every assumption it had to make.

The old (pre-2022) "pfs" instances stay with :func:`komptine.bnb.parse_filed_xbrl`,
which dispatches here for the dimensional format.
"""

from __future__ import annotations

import csv
import io
import json
import re
import xml.etree.ElementTree as ET
from collections import namedtuple
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from komptine import bnb
from komptine.branding import display_name
from komptine.db import Connection
from komptine.exceptions import ValidationError

ZERO = Decimal("0")
_CENT = Decimal("0.01")
_XBRLI = "{http://www.xbrl.org/2003/instance}"
_XBRLDI = "{http://xbrl.org/2006/xbrldi}"
_LINK = "{http://www.xbrl.org/2003/linkbase}"
_XLINK = "{http://www.w3.org/1999/xlink}"
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_ISO4217 = "http://www.xbrl.org/2003/iso4217"

#: CBSO model codes (the ``mNN`` of the schemaRef) → (schema, legal form).
MODEL_CODES: dict[str, tuple[str, str]] = {
    "m07": ("micro", "kap"),
    "m87": ("micro", "app"),
    "m01": ("abridged", "kap"),
    "m81": ("abridged", "app"),
}

#: Members of the ``cct`` (commercial court) domain, labels fr / nl (taxonomy 26.0).
COURT_LABELS: dict[str, tuple[str, str]] = {
    "m03": ("Anvers, division Anvers", "Antwerpen, afdeling Antwerpen"),
    "m04": ("Liège, division Arlon", "Luik, afdeling Aarlen"),
    "m05": ("Gand, division Bruges", "Gent, afdeling Brugge"),
    "m06": ("Hainaut, division Charleroi", "Henegouwen, afdeling Charleroi"),
    "m07": ("Gand, division Termonde", "Gent, afdeling Dendermonde"),
    "m08": ("Liège, division Dinant", "Luik, afdeling Dinant"),
    "m09": ("Gand, division Gand", "Gent, afdeling Gent"),
    "m10": ("Anvers, division Hasselt", "Antwerpen, afdeling Hasselt"),
    "m11": ("Liège, division Huy", "Luik, afdeling Hoei"),
    "m12": ("Gand, division Ypres", "Gent, afdeling Ieper"),
    "m13": ("Gand, division Courtrai", "Gent, afdeling Kortrijk"),
    "m14": ("Louvain", "Leuven"),
    "m15": ("Liège, division Liège", "Luik, afdeling Luik"),
    "m16": ("Liège, division Marche-en-Famenne", "Luik, afdeling Marche-en-Famenne"),
    "m17": ("Anvers, division Malines", "Antwerpen, afdeling Mechelen"),
    "m18": ("Hainaut, division Mons", "Henegouwen, afdeling Bergen"),
    "m19": ("Liège, division Namur", "Luik, afdeling Namen"),
    "m20": ("Liège, division Neufchâteau", "Luik, afdeling Neufchâteau"),
    "m21": ("Brabant wallon", "Waals Brabant"),
    "m22": ("Gand, division Ostende", "Gent, afdeling Oostende"),
    "m23": ("Gand, division Audenarde", "Gent, afdeling Oudenaarde"),
    "m25": ("Anvers, division Tongres", "Antwerpen, afdeling Tongeren"),
    "m26": ("Hainaut, division Tournai", "Henegouwen, afdeling Doornik"),
    "m27": ("Anvers, division Turnhout", "Antwerpen, afdeling Turnhout"),
    "m28": ("Liège, division Verviers", "Luik, afdeling Verviers"),
    "m29": ("Gand, division Veurne", "Gent, afdeling Veurne"),
    "m30": ("Eupen", "Eupen"),
    "m31": ("Bruxelles, francophone", "Brussel, Franstalige"),
    "m32": ("Bruxelles, néerlandophone", "Brussel, Nederlandstalige"),
}

#: The sections of a filing's column N recorded as next year's comparatives: every
#: column the next deposit prints again as its N-1 column (assets … social), and
#: the fixed-asset notes its opening …P rubrics are compared with.
COMPARATIVE_SECTIONS = (
    "assets",
    "passiva",
    "pnl",
    "approp",
    "results",
    "csa",
    "social",
    "6.1.1",
    "6.1.2",
    "6.1.3",
)


@dataclass(frozen=True)
class FiledAccounts:
    """What a filed CBSO instance holds, in komptine's own vocabulary.

    ``rubrics`` maps a section (``assets``, ``passiva``, ``pnl``, ``approp``,
    ``6.1.1``/``6.1.2``/``6.1.3``, ``debts``, ``results``, ``csa``, ``related``,
    ``obs``, ``capital``, ``social``) to komptine rubric codes and their ``"N"`` /
    ``"N-1"`` values.  Facts that could not be placed anywhere are listed in
    ``unmatched`` — reported, never silently dropped.
    """

    source: str
    enterprise_number: str
    language: str
    schema: str
    legal_form: str
    period_start: str | None
    period_end: str
    prior_period_start: str | None
    prior_period_end: str | None
    rubrics: dict[str, dict[str, dict[str, Decimal]]]
    identification: dict[str, str]
    directors: list[dict[str, str]]
    texts: dict[str, str]
    unmatched: list[str]

    @property
    def year(self) -> int:
        """The filed exercise, named after the year it ends in."""
        return int(self.period_end[:4])

    def column(self, section: str, period: str = "N") -> dict[str, Decimal]:
        """One column (``"N"`` or ``"N-1"``) of one section, ``{rubric: value}``."""
        return {r: v[period] for r, v in self.rubrics.get(section, {}).items() if period in v}

    def prior_override(self) -> dict:
        """Next year's ``prior_override`` row: this filing's column N, values as strings.

        Every section of :data:`COMPARATIVE_SECTIONS` is present, empty when the
        filing has none (a micro filing has no 6.4 results note), so the next
        deposit can tell a section the filing lacks from one never recorded.
        """
        return {
            "source_year": self.year,
            "format": "cbso",
            "enterprise_number": self.enterprise_number,
            "schema": self.schema,
            "legal_form": self.legal_form,
            **{
                section: {rubric: str(value) for rubric, value in self.column(section).items()}
                for section in COMPARATIVE_SECTIONS
            },
        }


# ---------------------------------------------------------------------------
# Reading the instance
# ---------------------------------------------------------------------------


def _read_instance(path: Path) -> tuple[dict[str, str], ET.Element]:
    """The instance's ``prefix → namespace URI`` map (first declaration wins) and root.

    A file that is not well-formed XML (a truncated download, another document) is
    refused with a message, never a raw parser error.
    """
    prefixes: dict[str, str] = {}
    try:
        for _event, (prefix, uri) in ET.iterparse(str(path), events=("start-ns",)):
            prefixes.setdefault(prefix, uri)
        root = ET.parse(str(path)).getroot()
    except ET.ParseError as exc:
        raise ValidationError(f"{path.name} is not a well-formed XML file ({exc})") from exc
    return prefixes, root


def _euro_units(root: ET.Element, prefixes: dict[str, str]) -> tuple[dict[str, str], set[str]]:
    """``unit id → measure as written`` and the ids of the units that are the euro."""
    measures: dict[str, str] = {}
    euro: set[str] = set()
    for unit in root.findall(f"{_XBRLI}unit"):
        written = [(m.text or "").strip() for m in unit.iter(f"{_XBRLI}measure")]
        measures[unit.get("id")] = " / ".join(written) or "(no measure)"
        prefix, _, local = written[0].partition(":") if len(written) == 1 else ("", "", "")
        if local == "EUR" and prefixes.get(prefix) == _ISO4217:
            euro.add(unit.get("id"))
    return measures, euro


def _canonical(qname: str, prefixes: dict[str, str]) -> str:
    """Rewrite ``x:m50`` with komptine's conventional prefix (``bas:m50``).

    Producers may bind the NBB domains to any prefix; the domain is the last
    segment of its namespace URI (``…/dict/dom/bas`` → ``bas``), which is the
    prefix komptine's tables use.
    """
    prefix, _, local = qname.strip().partition(":")
    if not local:
        return qname.strip()
    uri = prefixes.get(prefix)
    if uri is None:
        return qname.strip()
    return f"{uri.rstrip('/').rsplit('/', 1)[-1]}:{local}"


def _member_code(value: str) -> str:
    """``lgf:m610`` → ``m610``; ``cty:mBE`` → ``mBE``."""
    return value.strip().partition(":")[2] or value.strip()


def _numeric_tables(legal_form: str) -> list[tuple[str, str, dict[str, dict[str, str]]]]:
    passiva = bnb._BS_PASSIVA_DIMS if legal_form == "kap" else bnb._BS_PASSIVA_DIMS_APP
    return [
        ("assets", "part:m1", bnb._BS_ASSETS_DIMS),
        ("passiva", "part:m3", passiva),
        ("pnl", "part:m4", bnb._PNL_DIMS),
        ("approp", "part:m5", bnb._APPROP_DIMS),
        ("6.1.1", "part:m6", bnb._FA_IVA_DIMS),
        ("6.1.2", "part:m6", bnb._FA_MVA_DIMS),
        ("6.1.3", "part:m6", bnb._FA_FVA_DIMS),
        ("debts", "part:m6", bnb._DEBTS_MATURITY_DIMS),
        ("debts", "part:m6", bnb._DEBTS_GUARANTEED_DIMS),
        ("results", "part:m6", bnb._RESULTS_DIMS),
        ("csa", "part:m6", bnb._CSA_DIMS),
        ("related", "part:m6", bnb._RELATED_ENTERPRISES_DIMS),
        ("obs", "part:m6", bnb._OBS_DIMS),
        ("capital", "part:m6", bnb._CAPITAL_DIMS),
        ("social", "part:m8", {key: dims for key, (_c, dims) in bnb._BS11_CELLS.items()}),
    ]


def _numeric_index(legal_form: str) -> dict[tuple[str, frozenset], list[tuple[str, str]]]:
    """``(part member, dimension set) → [(section, rubric), …]``, komptine's emission inverted.

    The part is resolved as the emitter resolves it: an override first, then the
    rubric's own ``part``, then the table's.
    """
    index: dict[tuple[str, frozenset], list[tuple[str, str]]] = {}
    for section, part, table in _numeric_tables(legal_form):
        for rubric, rubric_dims in table.items():
            dims = dict(rubric_dims)
            own_part = dims.pop("part", None)
            key = (bnb._PART_OVERRIDES.get(rubric) or own_part or part, frozenset(dims.items()))
            index.setdefault(key, []).append((section, rubric))
    return index


def _is_opening_key(section: str, rubric: str) -> bool:
    """A fixed-asset note's ``…P`` rubric: last year's closing, its own rubric of column N."""
    return section.startswith("6.1.") and rubric.endswith("P")


def _lookup(table: dict[frozenset, str], dims: dict[str, str]) -> str | None:
    """A non-numeric fact's field, with or without the period dimension."""
    key = table.get(frozenset(dims.items()))
    if key is None and "prd" in dims:
        key = table.get(frozenset((d, m) for d, m in dims.items() if d != "prd"))
    return key


_IDENTITY_FACTS: dict[frozenset, str] = {
    frozenset({("bas", "bas:m26"), ("psn", "psn:m1"), ("qlt", "qlt:m1")}): "enterprise_number",
    frozenset({("bas", "bas:m29"), ("psn", "psn:m1")}): "name",
    frozenset({("bas", "bas:m30"), ("psn", "psn:m1")}): "legal_form",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m1"), ("psn", "psn:m1")}): "street",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m2"), ("psn", "psn:m1")}): "street_number",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m4"), ("psn", "psn:m1")}): "postal_code",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m5"), ("psn", "psn:m1")}): "city",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m6"), ("psn", "psn:m1")}): "country",
    frozenset({("bas", "bas:m32")}): "court",
    frozenset({("bas", "bas:m27"), ("evt", "evt:m1")}): "approval_date",
    frozenset({("bas", "bas:m27"), ("evt", "evt:m2")}): "deposit_date",
    frozenset({("bas", "bas:m27"), ("mmt", "mmt:m1"), ("prd", "prd:m1")}): "period_start",
    frozenset({("bas", "bas:m27"), ("mmt", "mmt:m2"), ("prd", "prd:m1")}): "period_end",
    frozenset({("bas", "bas:m27"), ("mmt", "mmt:m1"), ("prd", "prd:m2")}): "prior_period_start",
    frozenset({("bas", "bas:m27"), ("mmt", "mmt:m2"), ("prd", "prd:m2")}): "prior_period_end",
}

_DIRECTOR_FACTS: dict[frozenset, str] = {
    frozenset({("bas", "bas:m28"), ("dcl", "dcl:m27")}): "function",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m1")}): "street",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m2")}): "street_number",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m4")}): "postal_code",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m5")}): "city",
    frozenset({("bas", "bas:m31"), ("ctc", "ctc:m6")}): "country",
    frozenset({("bas", "bas:m31"), ("dcl", "dcl:m7")}): "address_type",
    frozenset({("bas", "bas:m115"), ("dcl", "dcl:m6")}): "function_code",
    frozenset({("bas", "bas:m115"), ("mmt", "mmt:m1")}): "start",
    frozenset({("bas", "bas:m115"), ("mmt", "mmt:m2")}): "end",
}

_TEXT_FACTS: dict[frozenset, str] = {
    frozenset({("bas", "bas:m107")}): "valuation",
    frozenset({("bas", "bas:m108"), ("typ", "typ:m2")}): "other_info",
}

#: The deposit's own answers (prior-year amounts identical — dcl:m1, corrective
#: deposit — dcl:m2, company in liquidation — dcl:m39, verified by an accountant):
#: they describe that deposit, not the company, so they are known and deliberately
#: not carried over.
_DECLARATION_FACTS: set[frozenset] = {
    frozenset({("bas", "bas:m28"), ("dcl", "dcl:m1")}),
    frozenset({("bas", "bas:m28"), ("dcl", "dcl:m2")}),
    frozenset({("bas", "bas:m28"), ("dcl", "dcl:m39")}),
    frozenset({("bas", "bas:m28"), ("dcl", "dcl:m28"), ("psn", "psn:m16")}),
}


def _display(key: str, value: str, language: str) -> str:
    """Turn an enumeration member into the text komptine stores for that field."""
    code = _member_code(value)
    lang_index = 1 if language == "nl" else 0
    if key == "legal_form" and re.fullmatch(r"m\d{3}", code):
        return code  # the lgf member is what komptine records (bnb.LEGAL_FORMS)
    if key == "court" and code in COURT_LABELS:
        return COURT_LABELS[code][lang_index]
    if key == "country" and code.startswith("m") and len(code) == 3:
        return code[1:]
    if key == "postal_code" and code.startswith("m") and code[1:].isdigit():
        return code[1:]
    if key in ("address_type", "function_code"):
        return code
    return value.strip()


def parse_cbso_xbrl(xbrl_path: Path | str) -> FiledAccounts:
    """Read a filed CBSO annual-accounts instance (micro or abridged, kap or app).

    Raises :class:`ValidationError` when the file is not well-formed XML, not a CBSO
    model komptine knows, or carries amounts in another currency than the euro.
    """
    path = Path(xbrl_path)
    prefixes, root = _read_instance(path)
    language = (root.get(_XML_LANG) or "fr")[:2].lower()

    model = None
    for ref in root.iter(f"{_LINK}schemaRef"):
        match = re.search(r"/cbso/fws/[^/]+/mod/(m\d\d)/", ref.get(f"{_XLINK}href") or "")
        if match:
            model = match.group(1)
    if model not in MODEL_CODES:
        raise ValidationError(
            f"{path.name}: not a CBSO micro or abridged model {display_name()} supports"
            f" (schemaRef model {model or 'missing'})"
        )
    schema, legal_form = MODEL_CODES[model]

    contexts: dict[str, dict[str, str]] = {}
    entity_ids: set[str] = set()
    instants: set[str] = set()
    for ctx in root.findall(f"{_XBRLI}context"):
        dims: dict[str, str] = {}
        scenario = ctx.find(f"{_XBRLI}scenario")
        if scenario is not None:
            for member in scenario:
                dimension = (member.get("dimension") or "").partition(":")[2]
                if member.tag == f"{_XBRLDI}explicitMember":
                    dims[dimension] = _canonical(member.text or "", prefixes)
                elif member.tag == f"{_XBRLDI}typedMember":
                    inner = next(iter(member), None)
                    dims[dimension] = (inner.text or "").strip() if inner is not None else ""
        contexts[ctx.get("id")] = dims
        identifier = ctx.find(f"{_XBRLI}entity/{_XBRLI}identifier")
        if identifier is not None and identifier.text:
            entity_ids.add(identifier.text.strip())
        instant = ctx.find(f"{_XBRLI}period/{_XBRLI}instant")
        if instant is not None and instant.text:
            instants.add(instant.text.strip())

    index = _numeric_index(legal_form)
    unit_measures, euro_units = _euro_units(root, prefixes)
    rubrics: dict[str, dict[str, dict[str, Decimal]]] = {}
    identity: dict[str, str] = {}
    directors: dict[tuple[str, str], dict[str, str]] = {}
    texts: dict[str, str] = {}
    unmatched: list[str] = []

    for element in root:
        context_ref = element.get("contextRef")
        if context_ref is None:
            continue  # not a fact: the schemaRef, a context, a unit
        concept = element.tag.rpartition("}")[2]
        unit_ref = element.get("unitRef")
        if unit_ref is not None and unit_ref not in unit_measures:
            raise ValidationError(
                f"{path.name}: {concept} names the unit {unit_ref!r}, which the file does not"
                " define"
            )
        if unit_ref is not None and concept.startswith("am") and unit_ref not in euro_units:
            raise ValidationError(
                f"{path.name}: amounts in {unit_measures[unit_ref]} (unit {unit_ref!r}) —"
                f" {display_name()} reads accounts kept in euro (iso4217:EUR) only"
            )
        if context_ref not in contexts:
            written = (element.text or "").strip()
            unmatched.append(
                f"{concept} = {written}: its context {context_ref!r} is not defined in the file"
            )
            continue
        value = element.text or ""
        dims = dict(contexts[context_ref])
        part = dims.pop("part", None)

        if unit_ref is not None:
            try:
                number = Decimal(value.strip())
            except InvalidOperation:
                unmatched.append(f"{concept} {sorted(dims.items())}: not a number")
                continue
            if concept.startswith("am"):
                number = number.quantize(_CENT)
            hits = index.get((part, frozenset(dims.items())))
            period = "N"
            if hits is None:
                prd = dims.pop("prd", None)
                hits = index.get((part, frozenset(dims.items()))) or []
                opening = [hit for hit in hits if _is_opening_key(*hit)]
                if prd == "prd:m2" and opening:
                    hits = opening
                elif prd == "prd:m2":
                    period = "N-1"
                else:
                    hits = [hit for hit in hits if not _is_opening_key(*hit)]
            if not hits:
                unmatched.append(f"{concept} {part} {sorted(dims.items())} = {number}")
                continue
            for section, rubric in hits:
                rubrics.setdefault(section, {}).setdefault(rubric, {})[period] = number
            continue

        if "afnp" in dims or "annp" in dims:
            person = (dims.pop("afnp", ""), dims.pop("annp", ""))
            role = dims.pop("psn", None)
            dims.pop("open", None)
            if role != "psn:m12":
                # psn:m12 is the directors' member; another natural person (the
                # accountant of the 2.2 mission is psn:m16) is no director.
                unmatched.append(
                    f"{concept} {person[0]} {person[1]} ({role or 'no person member'})"
                    f" {sorted(dims.items())}: not a director (psn:m12), not read"
                )
                continue
            key = _lookup(_DIRECTOR_FACTS, dims)
            if key is None:
                unmatched.append(f"{concept} director {sorted(dims.items())}")
                continue
            director = directors.setdefault(
                person, {"first_name": person[0], "last_name": person[1]}
            )
            text = _display(key, value, language)
            if key == "function":
                text = bnb._DIRECTOR_FUNCTION_ALIASES.get(text.lower(), text)
            director[key] = text
            continue

        if part == "part:m6":
            key = _lookup(_TEXT_FACTS, dims)
            if key is not None and concept != "str1":
                # The page filed as a document (met:bsb1, base64): no text to read.
                unmatched.append(
                    f"{concept} {key}: the page was filed as a document, not as a text —"
                    f" record the text with `komptine bnb set-text --section {key}`"
                )
                continue
            if key is not None:
                texts[key] = value.strip()
                continue
        if part == "part:m2" and frozenset(dims.items()) in _DECLARATION_FACTS:
            continue
        key = _lookup(_IDENTITY_FACTS, dims) if part == "part:m2" else None
        if key is None:
            unmatched.append(f"{concept} {part} {sorted(dims.items())}")
            continue
        identity[key] = _display(key, value, language)

    period_end = identity.pop("period_end", None) or (max(instants) if instants else None)
    if not period_end:
        raise ValidationError(f"{path.name}: no closing date found")
    enterprise_number = identity.pop("enterprise_number", None) or next(iter(entity_ids), "")
    return FiledAccounts(
        source=path.name,
        enterprise_number=re.sub(r"\D", "", enterprise_number),
        language=language,
        schema=schema,
        legal_form=legal_form,
        period_start=identity.pop("period_start", None),
        period_end=period_end,
        prior_period_start=identity.pop("prior_period_start", None),
        prior_period_end=identity.pop("prior_period_end", None),
        rubrics=rubrics,
        identification=identity,
        directors=list(directors.values()),
        texts=texts,
        unmatched=unmatched,
    )


# ---------------------------------------------------------------------------
# The refusals every use of a filing shares
# ---------------------------------------------------------------------------


def _check_totals(source: str, assets: dict, passiva: dict, *, read: bool) -> None:
    """A balance sheet read whole: both totals present and equal; something read at all."""
    if not read:
        raise ValidationError(
            f"{source}: no amount of the balance sheet or of the income statement could be read"
        )
    for side, values, total in (("assets", assets, "20/58"), ("liabilities", passiva, "10/49")):
        if total not in values:
            raise ValidationError(f"{source}: the {side} total ({total}) was not read")
    if Decimal(str(assets["20/58"])) != Decimal(str(passiva["10/49"])):
        raise ValidationError(
            f"{source}: total assets (20/58) {assets['20/58']} but total liabilities (10/49)"
            f" {passiva['10/49']}"
        )


def _own_enterprise_number(conn: Connection) -> str:
    own = re.sub(r"\D", "", bnb._enterprise_number_from_ci(bnb._company_info_kv(conn)))
    if not own:
        raise ValidationError("the company has no enterprise or VAT number recorded")
    return own


def _check_years(conn: Connection, source: str, period_end: str, exercise: int | None) -> None:
    """The exercise a filing closes (``period_end``, ISO), against the company's own."""
    from komptine.exercise import load_closing
    from komptine.year_close import is_bnb_filed

    filed_year = int(period_end[:4])
    closing = load_closing(conn)
    if not closing.is_calendar and period_end != closing.end(filed_year):
        # Its figures cover other months than exercise ``filed_year`` of these books.
        raise ValidationError(
            f"{source} closes on {period_end}, but the company's financial year closes on"
            f" {closing.end(filed_year)}: a change of closing date is not supported"
        )
    if exercise is not None and filed_year != exercise:
        raise ValidationError(
            f"{source} is the filing of {filed_year}: the comparatives of {exercise + 1} are"
            f" those of {exercise}"
        )
    if is_bnb_filed(conn, filed_year):
        raise ValidationError(
            f"{filed_year} is BNB-filed in {display_name()}: its comparatives come from the books"
        )
    if is_bnb_filed(conn, filed_year + 1):
        raise ValidationError(
            f"{filed_year + 1} is BNB-filed in {display_name()}: its comparatives are frozen"
        )


def check_filing(conn: Connection, filed: FiledAccounts, *, exercise: int | None) -> None:
    """Refuse a filing komptine must not take for the company's last exercise.

    Shared by ``bnb import-prior``, the export page's upload and ``opening draft``:
    the balance sheet read whole (both totals 20/58 and 10/49, equal); the company's
    own enterprise number; the model (with or without capital) of
    ``company_info.legal_form``; the exercise ``exercise`` when the caller expects
    one (None: any), closing on the company's own closing date when that is not
    31 December; and neither the filed exercise nor the next one BNB-filed in komptine.
    """
    _check_totals(
        filed.source,
        filed.column("assets"),
        filed.column("passiva"),
        read=any(filed.column(s) for s in ("assets", "passiva", "pnl")),
    )
    own_number = _own_enterprise_number(conn)
    if own_number != filed.enterprise_number:
        raise ValidationError(
            f"{filed.source} belongs to enterprise {filed.enterprise_number},"
            f" not to this company ({own_number})"
        )
    legal_form = bnb.company_model(conn)
    if legal_form != filed.legal_form:
        raise ValidationError(
            f"{filed.source} is a '{filed.legal_form}' model but company_info.legal_form is"
            f" '{legal_form}': record the right legal form first"
        )
    _check_years(conn, filed.source, filed.period_end, exercise)


def _username(username: str, writer: str) -> str:
    who = (username or "").strip()
    if not who:
        raise ValidationError(f"{writer} requires a username")
    return who


# ---------------------------------------------------------------------------
# Recording the filing
# ---------------------------------------------------------------------------

#: The sections of the filed exercise the import records as filed.
_IDENTITY_SECTIONS = ("identification", "2.1", "valuation", "other_info")


@dataclass(frozen=True)
class PriorImport:
    """What :func:`import_prior_xbrl` recorded (or, in a dry run, would record).

    ``sections`` are written, ``existing`` those of them already recorded (written
    over only with ``replace``), ``removed`` the sections a previous import of the
    exercise recorded that this filing lacks, and ``notes`` what the import compared
    with the company's settings.
    """

    filed: FiledAccounts
    comparatives_year: int
    sections: list[str]
    existing: list[str]
    removed: list[str]
    notes: list[str]


def _recorded_by_import(conn: Connection, target: int, override: dict | None) -> set[str]:
    """The sections the import that wrote ``target``'s ``override`` recorded."""
    if override is None or "source_file" not in override:
        return set()
    if "recorded" in override:
        return set(override["recorded"])
    # An import that kept no list: its audit rows name the file.
    labels = [f"{target - 1}/{s}" for s in _IDENTITY_SECTIONS] + [f"{target}/valuation"]
    found = {f"{target}/prior_override"}
    rows = conn.execute(
        "SELECT entity_id, changes FROM audit_log WHERE entity_type = 'bnb_filing_data'"
        f" AND entity_id IN ({','.join('?' * len(labels))})",
        labels,
    ).fetchall()
    for row in rows:
        changes = json.loads(row["changes"]) if row["changes"] else {}
        source = changes.get("source") or {}
        if source.get("new") == override["source_file"]:
            found.add(row["entity_id"])
    return found


def import_prior_xbrl(
    conn: Connection,
    xbrl_path: Path | str,
    *,
    username: str,
    replace: bool = False,
    dry_run: bool = False,
) -> PriorImport:
    """Record a filed CBSO instance: next year's comparatives and this year's identity.

    For a filing of exercise Y (the year it ends in) this writes, audited:

    * ``prior_override`` of Y+1 — the filed column N of every section the Y+1
      deposit prints again as N-1 (balance sheet, income statement, appropriation,
      the 6.4 results and CSA notes, the social balance's totals) and of the
      fixed-asset notes, used as the comparatives of Y+1's annual accounts;
    * ``identification`` (without the name: the company's settings hold it, filled
      from the filing only when empty), ``2.1`` (directors), ``valuation`` and
      ``other_info`` of Y, as filed — later years inherit the identity and the
      directors through :func:`komptine.bnb.load_identification` /
      :func:`komptine.bnb.load_directors`;
    * ``valuation`` of Y+1 when Y+1 has none: valuation rules stay the same from
      one year to the next unless the board changes them, so the filed text is
      Y+1's starting point — never an overwrite of Y+1's own text.

    Refused by :func:`check_filing`, when a year later than Y that is BNB-filed
    inherits Y's identification or directors, or when a section is already
    recorded and ``replace`` is not set.  With ``replace`` the result is the new
    filing's alone: the sections a previous import of the exercise recorded and
    this filing lacks are removed, and Y+1's valuation follows the new filing
    while it is still the text the previous import copied.  ``dry_run`` runs every
    check and writes nothing.  Nothing is committed: the caller commits.
    """
    from komptine.audit import log_audit
    from komptine.bnb_identity import refuse_change_inherited_by_filed_year
    from komptine.company import load_company, set_company

    who = _username(username, "import_prior_xbrl")
    filed = parse_cbso_xbrl(xbrl_path)
    check_filing(conn, filed, exercise=None)
    year = filed.year
    target = year + 1

    override_before = bnb.load_filing_data(conn, target, "prior_override")
    recorded_before = _recorded_by_import(conn, target, override_before)
    plan: dict[tuple[int, str], dict | None] = {(target, "prior_override"): {}}
    plan[(year, "identification")] = {
        k: v for k, v in filed.identification.items() if k != "name"
    } or None
    plan[(year, "2.1")] = (
        {"directors": [dict(d) for d in filed.directors]} if filed.directors else None
    )
    for key in ("valuation", "other_info"):
        plan[(year, key)] = {"text": filed.texts[key]} if filed.texts.get(key) else None
    previous = {key: bnb.load_filing_data(conn, *key) for key in plan}
    previous[(target, "prior_override")] = override_before

    # Y+1's valuation: the filing's text is its starting point.  One the previous
    # import copied, still equal to the text it superseded, follows the new filing.
    target_valuation = bnb.load_filing_data(conn, target, "valuation")
    copied = (
        f"{target}/valuation" in recorded_before
        and target_valuation == previous[(year, "valuation")]
    )
    if target_valuation is None or copied:
        plan[(target, "valuation")] = plan[(year, "valuation")]
        previous[(target, "valuation")] = target_valuation

    # A section this filing lacks is removed only when a previous import recorded it.
    for key in [k for k, data in plan.items() if data is None]:
        if previous[key] is None or f"{key[0]}/{key[1]}" not in recorded_before:
            del plan[key]
    written = [f"{y}/{s}" for (y, s), data in plan.items() if data is not None]
    plan[(target, "prior_override")] = {
        **filed.prior_override(),
        "source_file": filed.source,
        "recorded": written,
    }
    for section in ("identification", "2.1"):
        if (year, section) in plan:
            refuse_change_inherited_by_filed_year(conn, year, section, plan[(year, section)])

    notes: list[str] = []
    filed_name = filed.identification.get("name")
    company_name = load_company(conn)["name"]
    if filed_name and not company_name:
        notes.append(f"the company's settings take the filing's name: {filed_name}")
    elif filed_name and filed_name != company_name:
        notes.append(
            f"the filing names the company {filed_name!r}; its settings keep {company_name!r}"
        )
    result = PriorImport(
        filed=filed,
        comparatives_year=target,
        sections=written,
        existing=[
            f"{y}/{s}" for (y, s), data in plan.items() if data is not None and previous[(y, s)]
        ],
        removed=[f"{y}/{s}" for (y, s), data in plan.items() if data is None],
        notes=notes,
    )
    if dry_run:
        return result
    if result.existing and not replace:
        raise ValidationError(
            "already recorded: " + ", ".join(result.existing) + " — pass replace to overwrite"
        )

    if filed_name and not company_name:
        set_company(conn, {"name": filed_name}, username=who)
    for (y, section), data in plan.items():
        if data is None:
            bnb.delete_filing_data(conn, y, section)
            action = "delete"
        else:
            bnb.save_filing_data(conn, y, section, data)
            action = "update" if previous[(y, section)] is not None else "create"
        log_audit(
            conn,
            who,
            action,
            "bnb_filing_data",
            f"{y}/{section}",
            {
                "data": {"old": previous[(y, section)], "new": data},
                "source": {"old": None, "new": filed.source},
            },
        )
    return result


def import_prior_comparatives(
    conn: Connection, xbrl_path: Path | str, *, year: int, source_name: str, username: str
) -> dict:
    """The export page's upload: a filed XBRL as ``year``'s comparatives, nothing else.

    The current CBSO format goes through :func:`check_filing`, with ``year - 1`` as
    the exercise the file must be; the old pfs format (pre-2022,
    :func:`komptine.bnb.parse_filed_xbrl`: balance sheet and income statement only)
    through the same enterprise, exercise and totals checks — it names no model.
    Replaces a recorded ``prior_override``, audited with the old and new rows.  The
    caller commits.
    """
    from komptine.audit import log_audit

    who = _username(username, "import_prior_comparatives")
    path = Path(xbrl_path)
    _prefixes, root = _read_instance(path)
    if bnb.pfs_namespace(root) is None:
        filed = parse_cbso_xbrl(path)
        check_filing(conn, filed, exercise=year - 1)
        data = filed.prior_override()
    else:
        data = {**bnb.parse_filed_xbrl(path), "format": "pfs"}
        period_end = data.pop("period_end")
        _check_totals(source_name, data["assets"], data["passiva"], read=True)
        numbers = {
            re.sub(r"\D", "", identifier.text)
            for identifier in root.iter(f"{_XBRLI}identifier")
            if identifier.text
        }
        own_number = _own_enterprise_number(conn)
        if numbers != {own_number}:
            raise ValidationError(
                f"{source_name} belongs to enterprise {', '.join(sorted(numbers)) or '?'},"
                f" not to this company ({own_number})"
            )
        _check_years(conn, source_name, period_end, year - 1)
    previous = bnb.load_filing_data(conn, year, "prior_override")
    kept = sorted(_recorded_by_import(conn, year, previous) - {f"{year}/prior_override"})
    data = {**data, "source_file": source_name, "recorded": [f"{year}/prior_override", *kept]}
    bnb.save_filing_data(conn, year, "prior_override", data)
    log_audit(
        conn,
        who,
        "update" if previous is not None else "create",
        "bnb_filing_data",
        f"{year}/prior_override",
        {"data": {"old": previous, "new": data}, "source": {"old": None, "new": source_name}},
    )
    return data


def clear_prior_override(conn: Connection, year: int, *, username: str) -> dict:
    """Remove ``year``'s comparatives (the export page's button), audited.

    Refused on a BNB-filed year: its deposit was made with them.  The caller commits.
    """
    from komptine.audit import log_audit

    who = _username(username, "clear_prior_override")
    previous = bnb.delete_filing_data(conn, year, "prior_override")
    if previous is None:
        raise ValidationError(f"no comparatives are recorded for {year}")
    log_audit(
        conn,
        who,
        "delete",
        "bnb_filing_data",
        f"{year}/prior_override",
        {"data": {"old": previous, "new": None}},
    )
    return previous


# ---------------------------------------------------------------------------
# Opening-balance draft
# ---------------------------------------------------------------------------

#: Default accounts per balance-sheet rubric, in order of preference.  The first one
#: that lands on the rubric — and on no other posted rubric — under komptine's own
#: PCMN→rubric tables is used, so a change of those tables cannot silently move a
#: figure.  The labels are used when the account has to be created.
_DEFAULT_ACCOUNTS: dict[str, list[tuple[str, str]]] = {
    # Assets
    "20": [("200", "Frais de constitution")],
    "21": [("211", "Concessions, brevets, licences")],
    "22": [("221", "Constructions")],
    "23": [("230", "Installations, machines et outillage")],
    "24": [("240", "Mobilier et matériel de bureau")],
    "25": [("250", "Immobilisations en location-financement")],
    "26": [("260", "Autres immobilisations corporelles")],
    "27": [("270", "Immobilisations en cours")],
    "22/27": [("260", "Autres immobilisations corporelles")],
    "28": [("288", "Cautionnements versés en numéraire")],
    "29": [("290", "Créances commerciales à plus d'un an")],
    "290": [("290", "Créances commerciales à plus d'un an")],
    "291": [("291", "Autres créances à plus d'un an")],
    "3": [("340", "Marchandises")],
    "30/36": [("340", "Marchandises")],
    "37": [("370", "Commandes en cours d'exécution")],
    "40/41": [("400", "Clients")],
    "40": [("400", "Clients")],
    "41": [("416", "Créances diverses")],
    "50/53": [("530", "Dépôts à terme")],
    "54/58": [("550", "Banque compte courant")],
    "490/1": [("490", "Charges à reporter")],
    # Equity and liabilities
    "10/11": [("100", "Capital souscrit"), ("1109", "Apport disponible - autres")],
    "10": [("100", "Capital souscrit")],
    "100": [("100", "Capital souscrit")],
    "101": [("101", "Capital non appelé")],
    "110": [("1109", "Apport disponible - autres"), ("100", "Capital souscrit")],
    "111": [("1119", "Apport indisponible - autres"), ("11", "Apport indisponible")],
    "11": [("11", "Apport hors capital")],
    "1100/10": [("1100", "Primes d'émission")],
    "1109/19": [("1119", "Autres apports hors capital")],
    "12": [("121", "Plus-values de réévaluation")],
    "13": [("133", "Réserves disponibles")],
    "130/1": [("130", "Réserve légale")],
    "130": [("130", "Réserve légale")],
    "1311": [("1311", "Réserves statutairement indisponibles")],
    "1312": [("1312", "Réserves indisponibles - acquisition d'actions propres")],
    "1313": [("1313", "Réserves indisponibles - soutien financier")],
    "1319": [("1319", "Autres réserves indisponibles")],
    "132": [("132", "Réserves immunisées")],
    "133": [("133", "Réserves disponibles")],
    "14": [("140", "Bénéfice reporté")],
    "15": [("150", "Subsides en capital")],
    "19": [("19", "Avance aux associés sur répartition de l'actif net")],
    "16": [("164", "Provisions pour autres risques et charges")],
    "160/5": [("164", "Provisions pour autres risques et charges")],
    "160": [("160", "Provisions pour pensions")],
    "161": [("161", "Provisions pour charges fiscales")],
    "162": [("162", "Provisions pour grosses réparations")],
    "163": [("163", "Provisions pour obligations environnementales")],
    "164/5": [("164", "Provisions pour autres risques et charges")],
    "168": [("168", "Impôts différés")],
    "17": [("173", "Établissements de crédit")],
    "170/4": [("173", "Établissements de crédit")],
    "172/3": [("173", "Établissements de crédit")],
    "174/0": [("174", "Autres emprunts")],
    "175": [("175", "Dettes commerciales à plus d'un an")],
    "176": [("176", "Acomptes reçus à plus d'un an")],
    "178/9": [("179", "Dettes diverses à plus d'un an")],
    "42/48": [("489", "Autres dettes diverses")],
    # 420 is subordinated loans in the PCMN: a small company's current portion is most
    # often a bank loan's, an assumption to confirm (_RUBRIC_NOTES).
    "42": [("423", "Établissements de crédit échéant dans l'année")],
    "43": [("430", "Établissements de crédit - emprunts en compte")],
    "430/8": [("430", "Établissements de crédit - emprunts en compte")],
    "439": [("439", "Autres emprunts")],
    "44": [("440", "Fournisseurs")],
    "440/4": [("440", "Fournisseurs")],
    "441": [("441", "Effets à payer")],
    "46": [("460", "Acomptes reçus sur commandes")],
    "45": [("450", "Dettes fiscales estimées")],
    "450/3": [("450", "Dettes fiscales estimées")],
    "454/9": [("454", "Office national de sécurité sociale")],
    "47/48": [("489", "Autres dettes diverses")],
    "492/3": [("492", "Charges à imputer")],
}

#: What a lump-sum rubric may hide: each becomes an assumption to confirm.
_RUBRIC_NOTES: dict[str, str] = {
    "20": "formation expenses: check their nature (200-204)",
    "21": "intangible assets: check their nature (210-213)",
    "22": "land (220) and buildings (221) are not split in the filing",
    "24": "furniture (240) or vehicles (241): check the asset register",
    "22/27": "tangible fixed assets are not split in the filing",
    "28": "financial fixed assets: check their nature (280-288)",
    "29": "receivables over one year: trade (290) or other (291)",
    "3": "stocks are not split in the filing",
    "30/36": "stocks: check their nature (30-36)",
    "40/41": "trade and other receivables are not split in the filing",
    "40": "list the open customer invoices behind the total",
    "41": (
        "other receivables: VAT to recover (411), tax prepayments (412) or sundry (416);"
        " the refunds received early in the year tell"
    ),
    "50/53": "investments: check their nature (50-53)",
    "54/58": "split per bank account from the first statements' opening balances",
    "490/1": "deferred charges (490) or accrued income (491)",
    "10/11": "contribution: capital, available or unavailable, per the statutes",
    "110": "contribution: available, per the statutes",
    "111": "contribution: unavailable, per the statutes",
    "11": "contribution outside capital: share premiums (1100) or other (1109)",
    "12": "revaluation surplus: check the asset concerned (120-124)",
    "13": "reserves are not split in the filing",
    "130/1": "legal and unavailable reserves are not split in the filing",
    "16": "provisions are not split in the filing",
    "160/5": "provisions are not split in the filing",
    "17": "debts over one year are not split in the filing: check the loan contracts",
    "170/4": "financial debts over one year: check the contracts",
    "172/3": "credit institutions (173) or leasing (172): check the contracts",
    "42/48": "debts within one year are not split in the filing",
    "42": (
        "the part of long-term debts due within the year, assumed owed to a credit institution"
        " (423); subordinated loans (420), leasing (422) or other loans (424): check the loan"
        " contracts and their repayment tables"
    ),
    "43": "financial debts are not split in the filing",
    "44": "list the unpaid supplier invoices behind the total",
    "440/4": (
        "list the unpaid supplier invoices behind the total; invoices still to receive go to 444"
    ),
    "45": "tax and social debts are not split in the filing",
    "450/3": (
        "tax debts: estimated income tax (450), VAT due (451), other taxes (452),"
        " withholding taxes (453)"
    ),
    "454/9": "social debts: ONSS (454), pay (455), holiday pay (456), other (459)",
    "47/48": (
        "other debts: dividends and directors' shares to pay (471/472) or sundry debts"
        " such as a director's current account (489); the appropriation and the first"
        " payments of the year tell"
    ),
    "492/3": "accrued charges (492) or deferred income (493)",
}

#: Rubric 14 carries a loss as a negative value; a loss is a debit on 141.
_LOSS_DEFAULT = ("141", "Perte reportée")

#: Rubrics the filing reports as a positive number that komptine's tables subtract.
_SUBTRACTED = {"101"}

_Row = namedtuple("_Row", "account_code balance")


@dataclass(frozen=True)
class DraftLine:
    account_code: str
    label: str
    account_type: str
    debit: Decimal
    credit: Decimal
    rubric: str
    note: str


@dataclass(frozen=True)
class OpeningDraft:
    """A draft opening entry built from a filed balance sheet."""

    source: str
    opening_date: str
    lines: list[DraftLine]
    assumptions: list[str]

    @property
    def total_debit(self) -> Decimal:
        return sum((line.debit for line in self.lines), ZERO)

    @property
    def total_credit(self) -> Decimal:
        return sum((line.credit for line in self.lines), ZERO)

    def to_csv(self) -> str:
        """CSV readable by ``komptine opening load`` (the extra columns are ignored)."""
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["account_code", "debit", "credit", "label", "rubric", "note"])
        for line in self.lines:
            writer.writerow(
                [
                    line.account_code,
                    f"{line.debit:.2f}",
                    f"{line.credit:.2f}",
                    line.label,
                    line.rubric,
                    line.note,
                ]
            )
        return out.getvalue()

    def to_markdown(self) -> str:
        """The assumptions to confirm, for the workspace's records."""
        lines = [
            f"# Opening balance draft — {self.opening_date}",
            "",
            f"Built from `{self.source}` (filed annual accounts, rubric level).",
            f"Total debit {self.total_debit:.2f} = total credit {self.total_credit:.2f}.",
            "",
            "| Account | Label | Debit | Credit | Rubric |",
            "|---|---|---:|---:|---|",
        ]
        for line in self.lines:
            lines.append(
                f"| {line.account_code} | {line.label} | {line.debit:.2f} | {line.credit:.2f} |"
                f" {line.rubric} |"
            )
        lines += ["", "## Assumptions to confirm", ""]
        lines += [f"- {text}" for text in self.assumptions]
        return "\n".join(lines) + "\n"


def _maps(side: str, legal_form: str) -> tuple[dict, dict, str]:
    if side == "assets":
        return bnb._BS_ASSETS_PCMN, bnb._BS_ASSETS_SUMS, "20/58"
    if legal_form == "kap":
        return bnb._BS_PASSIVA_PCMN, bnb._BS_PASSIVA_SUMS, "10/49"
    return bnb._BS_PASSIVA_PCMN_APP, bnb._BS_PASSIVA_SUMS_APP, "10/49"


def _children(rubric: str, pcmn: dict, sums: dict) -> list[str]:
    """Direct sub-rubrics: the sum's components, or the narrower prefix rubrics."""
    if rubric in sums:
        return list(sums[rubric])
    prefixes = pcmn.get(rubric)
    if not isinstance(prefixes, list):
        return []

    def within(inner: list[str], outer: list[str]) -> bool:
        return set(inner) != set(outer) and all(
            any(code.startswith(p) for p in outer) for code in inner
        )

    narrower = [
        other
        for other, other_prefixes in pcmn.items()
        if other != rubric and isinstance(other_prefixes, list) and within(other_prefixes, prefixes)
    ]
    return [
        other
        for other in narrower
        if not any(within(pcmn[other], pcmn[parent]) for parent in narrower if parent != other)
    ]


def _signed(rubric: str, values: dict[str, Decimal]) -> Decimal:
    value = values.get(rubric, ZERO)
    return -value if rubric in _SUBTRACTED else value


def _explain(
    rubric: str, values: dict[str, Decimal], pcmn: dict, sums: dict, ancestors: tuple[str, ...]
) -> list[tuple[str, Decimal, tuple[str, ...]]]:
    """Split a filed rubric into the most detailed rubrics the filing gives."""
    kids = [k for k in _children(rubric, pcmn, sums) if values.get(k, ZERO) != ZERO]
    total = _signed(rubric, values)
    if not kids:
        return [(rubric, total, ancestors)] if total != ZERO else []
    postings: list[tuple[str, Decimal, tuple[str, ...]]] = []
    for kid in kids:
        postings += _explain(kid, values, pcmn, sums, (*ancestors, rubric))
    residual = total - sum(_signed(k, values) for k in kids)
    if residual != ZERO:
        if not isinstance(pcmn.get(rubric), list):
            raise ValidationError(
                f"rubric {rubric} = {total} but its details add up to {total - residual}"
            )
        postings.append((rubric, residual, ancestors))
    return postings


def _pick_account(
    rubric: str,
    amount: Decimal,
    ancestors: tuple[str, ...],
    posted: set[str],
    pcmn: dict,
    sums: dict,
) -> tuple[str, str]:
    """The first default account that lands on ``rubric`` and on no other posted one."""
    if rubric == "14" and amount < ZERO:
        candidates = [_LOSS_DEFAULT]
    else:
        candidates = _DEFAULT_ACCOUNTS.get(rubric, [])
    others = posted - {rubric} - set(ancestors)
    for code, label in candidates:
        landed = bnb._aggregate_bs_rows([_Row(code, Decimal(1))], pcmn, sums)
        if landed.get(rubric, ZERO) == ZERO:
            continue
        if any(landed.get(other, ZERO) != ZERO for other in others):
            continue
        return code, label
    raise ValidationError(f"no default account for rubric {rubric}: book it by hand")


def opening_draft(filed: FiledAccounts) -> OpeningDraft:
    """A balanced draft opening entry reproducing the filed balance sheet.

    Each of the most detailed rubrics the filing gives is booked on one default
    account; the choice is verified against komptine's own PCMN→rubric tables, and the
    whole draft is aggregated back and compared with the filing, rubric by rubric.
    Every lump sum that hides several possible accounts becomes an assumption.
    """
    period_end = date.fromisoformat(filed.period_end)
    opening_date = (period_end + timedelta(days=1)).isoformat()
    lines: dict[str, DraftLine] = {}
    assumptions: list[str] = [
        "Each rubric of the filed balance sheet is booked on one default account; replace the"
        " draft with the accountant's closing trial balance when it is available."
    ]

    for side in ("assets", "passiva"):
        values = filed.column(side)
        pcmn, sums, root = _maps(side, filed.legal_form)
        if values.get(root, ZERO) == ZERO:
            raise ValidationError(f"{filed.source}: no {side} total ({root}) in column N")
        sign = 1 if side == "assets" else -1
        postings = _explain(root, values, pcmn, sums, ())
        posted = {rubric for rubric, _amount, _anc in postings}
        side_lines: dict[str, DraftLine] = {}
        for rubric, amount, ancestors in postings:
            code, label = _pick_account(rubric, amount, ancestors, posted, pcmn, sums)
            note = _RUBRIC_NOTES.get(rubric, "")
            # Assets are debits and liabilities credits; a negative rubric flips.
            net = amount * sign
            if code in side_lines:
                net += side_lines[code].debit - side_lines[code].credit
            if side == "assets":
                account_type = "asset"
            elif code[:2] in ("10", "11", "12", "13", "14", "15", "19"):
                account_type = "equity"
            else:
                account_type = "liability"
            side_lines[code] = DraftLine(
                code,
                label,
                account_type,
                net if net > ZERO else ZERO,
                -net if net < ZERO else ZERO,
                rubric,
                note,
            )
            if note:
                assumptions.append(f"{code} ({rubric}, {abs(amount):.2f}): {note}.")

        rows = [
            _Row(line.account_code, (line.debit - line.credit) * sign)
            for line in side_lines.values()
        ]
        rebuilt = bnb._aggregate_bs_rows(rows, pcmn, sums)
        mismatched = [
            f"{rubric}: filed {filed_value}, draft {rebuilt.get(rubric, ZERO)}"
            for rubric, filed_value in values.items()
            if rubric in rebuilt and _signed(rubric, values) != rebuilt[rubric]
        ]
        if mismatched:
            raise ValidationError(
                f"the draft does not reproduce the filing: {'; '.join(mismatched)}"
            )
        lines.update(side_lines)

    fixed = filed.column("6.1.2")
    if fixed.get("8199") or fixed.get("8329"):
        assumptions.append(
            "Tangible fixed assets are booked at their net book value per rubric. The filing gives"
            f" a gross value of {fixed.get('8199', ZERO):.2f} and accumulated depreciation of"
            f" {fixed.get('8329', ZERO):.2f} (note 6.1.2): register each asset with"
            " `komptine fa add ... --prior-accumulated` and split gross value and depreciation"
            " (2x9 accounts) once the depreciation table is known."
        )
    appropriation = filed.column("approp")
    distributed = appropriation.get("694/7", ZERO)
    if distributed:
        dividends = appropriation.get("694", ZERO)
        directors_shares = appropriation.get("695", ZERO)
        assumptions.append(
            f"The filing distributes {distributed:.2f} (dividends {dividends:.2f}, directors'"
            f" shares {directors_shares:.2f}): what was still unpaid at the closing date sits"
            " in the other debts (47/48)."
        )
    filed_14 = filed.column("passiva").get("14", ZERO)
    assumptions.append(
        f"Rubric 14 (result carried forward) is {filed_14:.2f} in the filing: the opening's 14x"
        " accounts must state exactly that, whatever replaces this draft (an accountant's"
        " closing balance included). The next annual accounts open on the filed 14 and move"
        " any difference into the tax debts (450/3); they warn when it happens."
    )
    draft = OpeningDraft(filed.source, opening_date, list(lines.values()), assumptions)
    if draft.total_debit != draft.total_credit:
        raise ValidationError(
            f"the draft does not balance: debit {draft.total_debit}, credit {draft.total_credit}"
        )
    return draft


def missing_accounts(conn: Connection, draft: OpeningDraft) -> list[tuple[DraftLine, str | None]]:
    """The draft's accounts absent from the chart, each with its nearest existing parent.

    The seeded chart is short; ``komptine opening load`` refuses an unknown account,
    so these are created first (``komptine accounts add``).
    """
    from komptine.accounts import get_account

    missing: list[tuple[DraftLine, str | None]] = []
    for line in draft.lines:
        code = line.account_code
        if get_account(conn, code) is not None:
            continue
        parent = next(
            (code[:n] for n in range(len(code) - 1, 0, -1) if get_account(conn, code[:n])),
            None,
        )
        missing.append((line, parent))
    return missing

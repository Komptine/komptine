"""``komptine demo``: an invented company with one year of books, to look at before trusting it.

The company, its director, its customers, its suppliers and every figure are made up. Its
numbers are the documentation's example numbers, or computed here from fake digits: nothing
in this file is a real company's.

The demo is built the way an agent keeps real books (``docs/playbook/``): :func:`write_inbox`
writes what a human would hand over (a year of bank statements, the e-invoices received and
sent), and :func:`build` runs the playbook's own commands on it, one after the other. So the
demo is also a complete run of the playbook, and its test fails when a step of it breaks.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import shlex
import warnings
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from xml.sax.saxutils import escape

import click

from komptine.exceptions import ValidationError
from komptine.workspace import Workspace

#: The company. Its VAT number and its IBAN are the examples of komptine's documentation.
COMPANY_NAME = "Alpha Conseil SRL"
COMPANY_VAT = "BE0123456749"
COMPANY_IBAN = "BE68539007547034"
COMPANY_STREET_NAME = "Rue de l'Exemple"
COMPANY_STREET_NUMBER = "12"
COMPANY_STREET = f"{COMPANY_STREET_NAME} {COMPANY_STREET_NUMBER}"
COMPANY_POSTAL_CODE = "1000"
COMPANY_CITY = "Bruxelles"
DIRECTOR_FIRST_NAME = "Jean"
DIRECTOR_LAST_NAME = "Exemple"
COMPANY_EMAIL = "jean@alpha-conseil.example"
COMPANY_PHONE = "+32 2 555 01 01"
COMPANY_COURT = "Tribunal de l'entreprise francophone de Bruxelles"
BANK_NAME = "Banque Exemple"

_CENT = Decimal("0.01")
_HOLIDAYS = {(1, 1), (5, 1), (7, 21), (8, 15), (11, 1), (11, 11), (12, 25)}


def fake_vat(n: int) -> str:
    """A Belgian VAT number that passes the modulo-97 check, from the fake digits 0999.9nn.n."""
    first8 = f"09999{n:03d}"
    return f"BE{first8}{97 - int(first8) % 97:02d}"


def fake_iban(n: int) -> str:
    """A Belgian IBAN that passes its checks, from the fake account number 000-00nnnnn."""
    first10 = f"{n:010d}"
    bban = f"{first10}{int(first10) % 97 or 97:02d}"
    digits = "".join(str(int(ch, 36)) for ch in bban + "BE00")
    return f"BE{98 - int(digits) % 97:02d}{bban}"


def structured_communication(n: int) -> str:
    """A Belgian structured communication (``+++ddd/dddd/ddddd+++``) with its check digits."""
    first10 = f"{n:010d}"
    digits = f"{first10}{int(first10) % 97 or 97:02d}"
    return f"+++{digits[:3]}/{digits[3:7]}/{digits[7:]}+++"


def _workday(day: date, step: int = 1) -> date:
    """*day*, moved forward (``step`` 1) or back (-1) off a weekend or a fixed public holiday."""
    while day.weekday() >= 5 or (day.month, day.day) in _HOLIDAYS:
        day += timedelta(days=step)
    return day


def _month_end(year: int, month: int) -> date:
    first_of_next = date(year + month // 12, month % 12 + 1, 1)
    return first_of_next - timedelta(days=1)


def _last_workday(year: int, month: int) -> date:
    return _workday(_month_end(year, month), -1)


def _money(value: Decimal) -> str:
    return str(value.quantize(_CENT))


@dataclass(frozen=True)
class Party:
    """A customer, a supplier or an administration of the demo."""

    name: str
    vat: str | None
    iban: str
    #: The account its payments are booked on (a rule), None when its documents decide.
    account: str | None = None
    city: str = "Bruxelles"


@dataclass(frozen=True)
class Invoice:
    """One e-invoice: a purchase the company received, or a sale it issued."""

    number: str
    day: date
    party: Party
    sale: bool
    #: (description, amount excluding VAT, VAT rate in percent)
    lines: tuple[tuple[str, Decimal, Decimal], ...]
    investment: bool = False

    @property
    def subtotals(self) -> list[tuple[Decimal, Decimal, Decimal]]:
        """(rate in percent, base, VAT) per rate, in the order the lines give them."""
        bases: dict[Decimal, Decimal] = {}
        for _text, base, rate in self.lines:
            bases[rate] = bases.get(rate, Decimal("0")) + base
        return [(rate, base, (base * rate / 100).quantize(_CENT)) for rate, base in bases.items()]

    @property
    def vat(self) -> Decimal:
        return sum((vat for _rate, _base, vat in self.subtotals), Decimal("0"))

    @property
    def net(self) -> Decimal:
        return sum((base for _rate, base, _vat in self.subtotals), Decimal("0"))

    @property
    def total(self) -> Decimal:
        return self.net + self.vat

    @property
    def filename(self) -> str:
        return f"{'vente' if self.sale else 'achat'}-{self.day.isoformat()}-{self.number}.xml"


@dataclass(frozen=True)
class Movement:
    """One line of the bank statements."""

    day: date
    amount: Decimal
    name: str | None = None
    iban: str | None = None
    communication: str | None = None
    structured: str | None = None


@dataclass(frozen=True)
class Parties:
    """Everyone the demo company deals with."""

    director: Party
    cowork: Party
    telecom: Party
    software: Party
    insurer: Party
    computers: Party
    restaurant: Party
    brewery: Party
    workshop: Party
    vat_office: Party
    withholding_office: Party


def parties() -> Parties:
    return Parties(
        director=Party("Jean Exemple", None, fake_iban(101)),
        cowork=Party("Espace Cowork Exemple SRL", fake_vat(1), fake_iban(201), "610"),
        telecom=Party("Telco Exemple SA", fake_vat(2), fake_iban(202), "6190"),
        software=Party("Logiciels Lumen SRL", fake_vat(3), fake_iban(203), "6191", "Namur"),
        insurer=Party("Assurances Horizon SA", fake_vat(4), fake_iban(204), "616"),
        computers=Party("Informatique Meuse SRL", fake_vat(5), fake_iban(205), None, "Liège"),
        restaurant=Party("Restaurant Le Quai SRL", fake_vat(6), fake_iban(206), "6130"),
        brewery=Party("Brasserie du Canal SA", fake_vat(11), fake_iban(301), "703"),
        workshop=Party("Atelier Nord SRL", fake_vat(12), fake_iban(302), "703", "Gand"),
        vat_office=Party("SPF Finances - Recette TVA", None, fake_iban(401), "451"),
        withholding_office=Party(
            "SPF Finances - Précompte professionnel", None, fake_iban(402), "6185"
        ),
    )


#: The director's monthly remuneration: what the bank pays him, and the withholding tax the
#: company pays the administration the month after.
REMUNERATION_NET = Decimal("2400.00")
REMUNERATION_WITHHOLDING = Decimal("1050.00")
CONTRIBUTION = Decimal("10000.00")
BANK_FEE = Decimal("24.50")
BANK_FEE_TEXT = "Frais de tenue de compte"

_MONTHS = (
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)

_STANDARD = Decimal("21")
_REDUCED = Decimal("12")
_NO_VAT = Decimal("0")


@dataclass(frozen=True)
class Plan:
    """The demo company's year: its invoices, its bank movements, what is open at the end."""

    year: int
    parties: Parties
    invoices: tuple[Invoice, ...]
    movements: tuple[Movement, ...]
    #: Invoices of the year not paid on 31 December.
    unpaid: tuple[Invoice, ...]
    #: The VAT each quarter's return must show as due (grid 71), by quarter 1 to 4.
    vat_due: dict[int, Decimal]

    @property
    def closing_balance(self) -> Decimal:
        return sum((movement.amount for movement in self.movements), Decimal("0"))


def plan(year: int) -> Plan:
    """The demo company's year *year*, the same on every run."""
    who = parties()
    invoices: list[Invoice] = []
    movements: list[Movement] = []
    unpaid: list[Invoice] = []
    last_day = date(year, 12, 31)

    def pay(invoice: Invoice, day: date, *, amount: Decimal | None = None, text: str = "") -> None:
        """One payment of *invoice* on *day*, if the year still holds that day."""
        day = _workday(day)
        if day > last_day:
            if invoice not in unpaid:
                unpaid.append(invoice)
            return
        sign = 1 if invoice.sale else -1
        movements.append(
            Movement(
                day,
                sign * (invoice.total if amount is None else amount),
                invoice.party.name,
                invoice.party.iban,
                text or f"Facture {invoice.number}",
            )
        )

    def issue(invoice: Invoice) -> Invoice:
        invoices.append(invoice)
        return invoice

    # The director's contribution, his remuneration, its withholding tax.
    movements.append(
        Movement(
            _workday(date(year, 1, 2)),
            CONTRIBUTION,
            who.director.name,
            who.director.iban,
            f"Apport constitution {COMPANY_NAME}",
        )
    )
    for month in range(1, 13):
        label = f"{_MONTHS[month - 1]} {year}"
        movements.append(
            Movement(
                _workday(date(year, month, 24), -1),
                -REMUNERATION_NET,
                who.director.name,
                who.director.iban,
                f"Rémunération {label}",
            )
        )
        if month < 12:  # December's is paid in January: an accrual of the year end
            movements.append(
                Movement(
                    _workday(date(year, month + 1, 15)),
                    -REMUNERATION_WITHHOLDING,
                    who.withholding_office.name,
                    who.withholding_office.iban,
                    f"Précompte professionnel {label}",
                )
            )

    # Suppliers.
    for month in range(1, 13):
        label = f"{_MONTHS[month - 1]} {year}"
        desk = issue(
            Invoice(
                f"EC-{year}-{month:02d}",
                _workday(date(year, month, 1)),
                who.cowork,
                False,
                ((f"Poste de travail, {label}", Decimal("450.00"), _STANDARD),),
            )
        )
        pay(desk, date(year, month, 5), text=f"Loyer {label} facture {desk.number}")
        phone = issue(
            Invoice(
                f"TE{year}{month:02d}0417",
                _workday(date(year, month, 10)),
                who.telecom,
                False,
                ((f"Abonnement mobile et internet, {label}", Decimal("59.00"), _STANDARD),),
            )
        )
        pay(phone, date(year, month, 20), text=f"Domiciliation {phone.number}")
    for quarter in range(1, 5):
        licence = issue(
            Invoice(
                f"LL-{year}-{quarter:02d}93",
                _last_workday(year, quarter * 3),
                who.software,
                False,
                (
                    (
                        f"Logiciel de gestion, trimestre {quarter} {year}",
                        Decimal("261.00"),
                        _STANDARD,
                    ),
                ),
            )
        )
        pay(licence, licence.day + timedelta(days=15))
    cover = issue(
        Invoice(
            f"AH-{year}-004417",
            _workday(date(year, 1, 20)),
            who.insurer,
            False,
            ((f"Responsabilité civile professionnelle {year}", Decimal("780.00"), _NO_VAT),),
        )
    )
    pay(cover, date(year, 1, 30))
    laptop = issue(
        Invoice(
            f"IM-{year}-0457",
            _workday(date(year, 2, 12)),
            who.computers,
            False,
            (("Ordinateur portable 14 pouces", Decimal("1899.00"), _STANDARD),),
            investment=True,
        )
    )
    pay(laptop, date(year, 2, 14))
    lunches = (
        (3, 14, "62.50", "15.00"),
        (6, 20, "70.00", "18.00"),
        (10, 17, "55.00", "12.00"),
        (12, 12, "80.00", "24.00"),
    )
    for index, (month, day, food, drinks) in enumerate(lunches, start=1):
        lunch = issue(
            Invoice(
                f"Q{year}-{index * 1137:05d}",
                _workday(date(year, month, day)),
                who.restaurant,
                False,
                (
                    ("Repas", Decimal(food), _REDUCED),
                    ("Boissons", Decimal(drinks), _STANDARD),
                ),
            )
        )
        pay(lunch, lunch.day, text=f"Paiement par carte {lunch.number}")

    # Customers: a monthly retainer, and three projects.
    sequence = 0

    def sale(day: date, customer: Party, text: str, amount: str) -> Invoice:
        nonlocal sequence
        sequence += 1
        return Invoice(
            f"{year}-{sequence:03d}", day, customer, True, ((text, Decimal(amount), _STANDARD),)
        )

    projects = {
        3: (14, "Audit des processus de production", "7800.00"),
        6: (20, "Plan de transformation, phase 1", "9200.00"),
        10: (17, "Plan de transformation, phase 2", "6400.00"),
    }
    for month in range(1, 13):
        label = f"{_MONTHS[month - 1]} {year}"
        if month in projects:
            day, text, amount = projects[month]
            project = issue(sale(_workday(date(year, month, day)), who.workshop, text, amount))
            if month == 6:  # paid in two halves
                half = (project.total / 2).quantize(_CENT)
                pay(project, date(year, 7, 15), amount=half)
                pay(project, date(year, 8, 14), amount=project.total - half)
            else:
                pay(project, project.day + timedelta(days=28))
        retainer = issue(
            sale(
                _last_workday(year, month),
                who.brewery,
                f"Conseil en organisation, {label}",
                "4500.00",
            )
        )
        pay(retainer, date(year + month // 12, month % 12 + 1, 20))

    # The VAT of each quarter, paid on the 20th of the month after it; the bank's own fees.
    vat_due: dict[int, Decimal] = {}
    for quarter in range(1, 5):
        months = range(quarter * 3 - 2, quarter * 3 + 1)
        due = Decimal("0")
        for invoice in invoices:
            if invoice.day.month not in months:
                continue
            if invoice.sale:
                due += invoice.vat
            elif invoice.party is not who.restaurant:  # a restaurant's VAT is never deducted
                due -= invoice.vat
        vat_due[quarter] = due
        if quarter < 4:
            movements.append(
                Movement(
                    _workday(date(year, quarter * 3 + 1, 20)),
                    -due,
                    who.vat_office.name,
                    who.vat_office.iban,
                    structured=structured_communication(1234500 + quarter),
                )
            )
        movements.append(
            Movement(
                _last_workday(year, quarter * 3),
                -BANK_FEE,
                communication=f"{BANK_FEE_TEXT} T{quarter} {year}",
            )
        )

    movements.sort(key=lambda movement: (movement.day, movement.amount))
    return Plan(year, who, tuple(invoices), tuple(movements), tuple(unpaid), vat_due)


# --- the files a human would hand over ---------------------------------------------------


def statement_file(year_plan: Plan) -> str:
    """The year's twelve bank statements, as komptine's statement file (docs/playbook/03)."""
    statements = []
    balance = Decimal("0")
    opened = date(year_plan.year, 1, 1)
    for month in range(1, 13):
        closing = _month_end(year_plan.year, month)
        lines = [m for m in year_plan.movements if m.day.month == month]
        transactions = []
        for movement in lines:
            line = {"date": movement.day.isoformat(), "amount": _money(movement.amount)}
            if movement.name:
                line["counterparty_name"] = movement.name
            if movement.iban:
                line["counterparty_iban"] = movement.iban
            if movement.structured:
                line["structured_comm"] = movement.structured
            if movement.communication:
                line["communication"] = movement.communication
            transactions.append(line)
        after = balance + sum((m.amount for m in lines), Decimal("0"))
        statements.append(
            {
                "number": f"{month:03d}",
                "opening": {"date": opened.isoformat(), "balance": _money(balance)},
                "closing": {"date": closing.isoformat(), "balance": _money(after)},
                "transactions": transactions,
            }
        )
        balance, opened = after, closing
    return json.dumps(
        {
            "format": "komptine-statement/1",
            "bank": BANK_NAME,
            "account": {"iban": COMPANY_IBAN, "currency": "EUR"},
            "statements": statements,
        },
        ensure_ascii=False,
        indent=1,
    )


_UBL_NAMESPACES = (
    'xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2" '
    'xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2" '
    'xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"'
)


def _ubl_party(role: str, name: str, vat: str | None, street: str, code: str, city: str) -> str:
    tax = (
        f"<cac:PartyTaxScheme><cbc:CompanyID>{vat}</cbc:CompanyID>"
        "<cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:PartyTaxScheme>"
        if vat
        else ""
    )
    return (
        f"<cac:{role}><cac:Party>"
        f"<cac:PartyName><cbc:Name>{escape(name)}</cbc:Name></cac:PartyName>"
        f"<cac:PostalAddress><cbc:StreetName>{escape(street)}</cbc:StreetName>"
        f"<cbc:CityName>{escape(city)}</cbc:CityName><cbc:PostalZone>{code}</cbc:PostalZone>"
        "<cac:Country><cbc:IdentificationCode>BE</cbc:IdentificationCode></cac:Country>"
        f"</cac:PostalAddress>{tax}"
        f"<cac:PartyLegalEntity><cbc:RegistrationName>{escape(name)}</cbc:RegistrationName>"
        f"</cac:PartyLegalEntity></cac:Party></cac:{role}>"
    )


def _tax_category(rate: Decimal, tag: str = "TaxCategory") -> str:
    exempt = (
        "<cbc:TaxExemptionReason>Exonération, article 44 du Code de la TVA</cbc:TaxExemptionReason>"
        if rate == 0 and tag == "TaxCategory"
        else ""
    )
    return (
        f"<cac:{tag}><cbc:ID>{'S' if rate else 'E'}</cbc:ID><cbc:Percent>{rate}</cbc:Percent>"
        f"{exempt}<cac:TaxScheme><cbc:ID>VAT</cbc:ID></cac:TaxScheme></cac:{tag}>"
    )


def ubl_invoice(invoice: Invoice) -> str:
    """*invoice* as a UBL 2.1 e-invoice, the format of the Peppol network."""
    company = _ubl_party(
        "AccountingCustomerParty" if not invoice.sale else "AccountingSupplierParty",
        COMPANY_NAME,
        COMPANY_VAT,
        COMPANY_STREET,
        COMPANY_POSTAL_CODE,
        COMPANY_CITY,
    )
    other = _ubl_party(
        "AccountingSupplierParty" if not invoice.sale else "AccountingCustomerParty",
        invoice.party.name,
        invoice.party.vat,
        "Rue du Modèle 1",
        "1000",
        invoice.party.city,
    )
    seller, buyer = (company, other) if invoice.sale else (other, company)
    payee_iban = COMPANY_IBAN if invoice.sale else invoice.party.iban
    subtotals = "".join(
        f'<cac:TaxSubtotal><cbc:TaxableAmount currencyID="EUR">{_money(base)}'
        f'</cbc:TaxableAmount><cbc:TaxAmount currencyID="EUR">{_money(vat)}</cbc:TaxAmount>'
        f"{_tax_category(rate)}</cac:TaxSubtotal>"
        for rate, base, vat in invoice.subtotals
    )
    lines = "".join(
        f"<cac:InvoiceLine><cbc:ID>{index}</cbc:ID>"
        f'<cbc:InvoicedQuantity unitCode="C62">1</cbc:InvoicedQuantity>'
        f'<cbc:LineExtensionAmount currencyID="EUR">{_money(base)}</cbc:LineExtensionAmount>'
        f"<cac:Item><cbc:Name>{escape(text)}</cbc:Name>"
        f"{_tax_category(rate, 'ClassifiedTaxCategory')}</cac:Item>"
        f'<cac:Price><cbc:PriceAmount currencyID="EUR">{_money(base)}</cbc:PriceAmount>'
        "</cac:Price></cac:InvoiceLine>"
        for index, (text, base, rate) in enumerate(invoice.lines, start=1)
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f"<Invoice {_UBL_NAMESPACES}>"
        "<cbc:CustomizationID>urn:cen.eu:en16931:2017#compliant#"
        "urn:fdc:peppol.eu:2017:poacc:billing:3.0</cbc:CustomizationID>"
        f"<cbc:ID>{invoice.number}</cbc:ID>"
        f"<cbc:IssueDate>{invoice.day.isoformat()}</cbc:IssueDate>"
        f"<cbc:DueDate>{(invoice.day + timedelta(days=30)).isoformat()}</cbc:DueDate>"
        "<cbc:InvoiceTypeCode>380</cbc:InvoiceTypeCode>"
        f"<cbc:Note>{escape(invoice.lines[0][0])} (pièce inventée pour la démonstration)"
        "</cbc:Note>"
        "<cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>"
        f"{seller}{buyer}"
        "<cac:PaymentMeans><cbc:PaymentMeansCode>30</cbc:PaymentMeansCode>"
        f"<cbc:PaymentID>{invoice.number}</cbc:PaymentID>"
        f"<cac:PayeeFinancialAccount><cbc:ID>{payee_iban}</cbc:ID></cac:PayeeFinancialAccount>"
        "</cac:PaymentMeans>"
        f'<cac:TaxTotal><cbc:TaxAmount currencyID="EUR">{_money(invoice.vat)}</cbc:TaxAmount>'
        f"{subtotals}</cac:TaxTotal>"
        "<cac:LegalMonetaryTotal>"
        f'<cbc:LineExtensionAmount currencyID="EUR">{_money(invoice.net)}'
        "</cbc:LineExtensionAmount>"
        f'<cbc:TaxExclusiveAmount currencyID="EUR">{_money(invoice.net)}'
        "</cbc:TaxExclusiveAmount>"
        f'<cbc:TaxInclusiveAmount currencyID="EUR">{_money(invoice.total)}'
        "</cbc:TaxInclusiveAmount>"
        f'<cbc:PayableAmount currencyID="EUR">{_money(invoice.total)}</cbc:PayableAmount>'
        f"</cac:LegalMonetaryTotal>{lines}</Invoice>\n"
    )


@dataclass(frozen=True)
class Inbox:
    """Where :func:`write_inbox` put the files, as the commands take them."""

    folder: Path
    statements: Path
    investments: Path
    invoices: Path


def write_inbox(folder: Path, year_plan: Plan) -> Inbox:
    """Write what the human hands over: the bank statements and the e-invoices of the year."""
    inbox = Inbox(folder, folder / "extraits.json", folder / "investissements", folder / "factures")
    for directory in (inbox.investments, inbox.invoices):
        directory.mkdir(parents=True, exist_ok=True)
    inbox.statements.write_text(statement_file(year_plan), encoding="utf-8")
    for invoice in year_plan.invoices:
        target = inbox.investments if invoice.investment else inbox.invoices
        (target / invoice.filename).write_text(ubl_invoice(invoice), encoding="utf-8")
    return inbox


# --- the run: the playbook's commands, one after the other -------------------------------


class DemoError(Exception):
    """A step of the demo failed: the command, and what it printed."""


@contextmanager
def _company_environment(ws: Workspace) -> Iterator[None]:
    """This process's environment set to the workspace's, as ``compta <slug>`` sets it."""
    from komptine.console import _PREFIXES
    from komptine.db import close_cached_connection

    saved = {key: value for key, value in os.environ.items() if key.startswith(_PREFIXES)}
    for key in saved:
        del os.environ[key]
    os.environ.update(ws.environment())
    os.environ["KOMPTINE_SERVE_HOST"] = "127.0.0.1"
    close_cached_connection()
    try:
        yield
    finally:
        close_cached_connection()
        for key in [key for key in os.environ if key.startswith(_PREFIXES)]:
            del os.environ[key]
        os.environ.update(saved)


def _quoted(argument: str) -> str:
    """*argument* as one reads it on a command line: in double quotes when it needs any."""
    if re.fullmatch(r"[\w@%+=:,./-]+", argument):
        return argument
    if not set(argument) & set('"$`\\'):
        return f'"{argument}"'
    return shlex.quote(argument)


class _Run:
    """Runs komptine's commands and API calls for the demo company, in this process."""

    def __init__(self, ws: Workspace, username: str, say: Callable[[str], None]) -> None:
        self.ws = ws
        self.slug = ws.slug
        self.username = username
        self.say = say
        self.commands = 0
        self.facts: dict = {}
        self._client = None
        self._token_id: int | None = None

    def _shown(self, argv: tuple[str, ...]) -> str:
        """The command line as printed: a path inside the workspace is shown from its root."""
        root = str(self.ws.path) + os.sep
        return " ".join(
            _quoted(arg[len(root) :].replace(os.sep, "/") if arg.startswith(root) else arg)
            for arg in argv
        )

    def title(self, text: str) -> None:
        self.say("")
        self.say(text)

    def cli(self, *argv: str) -> str:
        """Run ``compta <slug> <argv>`` and return what it printed."""
        from komptine.cli import main

        shown = f"compta {self.slug} {self._shown(argv)}"
        self.say(f"  $ {shown}")
        self.commands += 1
        printed = io.StringIO()
        try:
            with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                code = main.main(
                    args=list(argv), prog_name=f"compta {self.slug}", standalone_mode=False
                )
        except click.exceptions.Exit as exc:
            code = exc.exit_code
        except SystemExit as exc:
            code = exc.code
        except click.ClickException as exc:
            raise DemoError(f"{shown}: {exc.format_message()}") from exc
        if code not in (None, 0):
            raise DemoError(f"{shown}:\n{printed.getvalue()}")
        return printed.getvalue()

    def api(self, method: str, path: str, body: dict | None = None, *, why: str = "") -> dict:
        """Call the REST API as an agent does, with a token of the demo user."""
        if self._client is None:
            with warnings.catch_warnings():  # the test client's own notice about its transport
                warnings.simplefilter("ignore")
                from fastapi.testclient import TestClient

            from komptine.api import create_app
            from komptine.auth import issue_token
            from komptine.db import get_connection

            conn = get_connection()
            try:
                record, token = issue_token(conn, self.username, "komptine demo")
            finally:
                conn.close()
            self._token_id = record["id"]
            # The app sets the logging of a server; this command keeps the console it had.
            log = logging.getLogger("komptine")
            level, handlers = log.level, list(log.handlers)
            logging.disable(logging.INFO)
            try:
                app = create_app()
            finally:
                logging.disable(logging.NOTSET)
                log.setLevel(level)
                for handler in [h for h in log.handlers if h not in handlers]:
                    log.removeHandler(handler)
            self._client = TestClient(
                app,
                base_url="http://127.0.0.1:8000",
                headers={"Authorization": f"Bearer {token}"},
            )
        self.say(f"  {method} {path}" + (f"   ({why})" if why else ""))
        self.commands += 1
        answer = self._client.request(method, path, json=body)
        if answer.status_code >= 400:
            raise DemoError(f"{method} {path}: {answer.status_code} {answer.text}")
        return answer.json()

    def close(self) -> None:
        """Close the API client and revoke its token: the demo leaves no credential behind."""
        from komptine.auth import revoke_token
        from komptine.db import get_connection

        if self._client is not None:
            self._client.close()
            self._client = None
        if self._token_id is not None:
            conn = get_connection()
            try:
                revoke_token(conn, self._token_id)
                conn.commit()
            finally:
                conn.close()
            self._token_id = None


def _one(sql: str, *parameters: object):
    """The first column of the first row *sql* gives in the demo company's database."""
    from komptine.db import get_connection

    conn = get_connection()
    try:
        row = conn.execute(sql, parameters).fetchone()
    finally:
        conn.close()
    if row is None:
        raise DemoError(f"nothing found: {sql} {parameters}")
    return row[0]


def _entity(name: str) -> str:
    return str(_one("SELECT id FROM entities WHERE name = ?", name))


def _movement(name: str, day: date, amount: Decimal) -> str:
    return str(
        _one(
            "SELECT id FROM bank_transactions WHERE counterparty_name = ? AND tx_date = ? "
            "AND amount = ?",
            name,
            day.isoformat(),
            _money(amount),
        )
    )


def _document(number: str) -> str:
    return str(_one("SELECT id FROM documents WHERE document_number = ?", number))


@dataclass(frozen=True)
class DemoResult:
    """What :func:`build` made."""

    workspace: Workspace
    year: int
    inbox: Inbox
    #: How many komptine commands and API calls kept the books.
    commands: int
    #: ``komptine tax facts`` of the year, as the tax advice quotes them.
    facts: dict


def default_year(today: date | None = None) -> int:
    """The last complete calendar year: the one whose accounts are being closed."""
    return (today or date.today()).year - 1


#: The file :func:`build` writes into the demo's workspace first, saying whose it is.
DEMO_MARKER = ".demo"
#: How that file starts. A file of that name that says anything else is not the demo's.
DEMO_MARKER_TEXT = (
    f"Built by `komptine demo`: {COMPANY_NAME} is an invented company, and this folder"
    " holds its books of "
)


def holds_the_demo(folder: Path) -> bool:
    """Whether ``folder`` is a workspace this command built: :data:`DEMO_MARKER` says so.

    Only the marker tells, and only by what it says (:data:`DEMO_MARKER_TEXT`). A company
    may bear the demo company's name and keep a statement file at the same place (even an
    empty one), or a file named like the marker for another reason (an empty ``.demo``):
    its folder was told to be removed. A demo built before the marker is called a
    company's folder too, and the refusal then asks for another name, which never costs a
    company its books.
    """
    marker = folder / DEMO_MARKER
    if not marker.is_file():
        return False
    try:
        return marker.read_text(encoding="utf-8").startswith(DEMO_MARKER_TEXT)
    except (OSError, UnicodeDecodeError):
        return False


def build(
    slug: str = "demo",
    *,
    year: int | None = None,
    root: Path | None = None,
    username: str = "demo",
    say: Callable[[str], None] = print,
) -> DemoResult:
    """Create the demo company's workspace and keep its books of *year*, step by step.

    Refused when the workspace already exists: the demo never touches a company's books.
    """
    from komptine.workspace import create_workspace, workspace

    year = default_year() if year is None else year
    if year >= date.today().year:
        raise ValidationError(
            f"{year} is not over: the demo keeps a complete year, {default_year()} at the latest."
        )
    ws = workspace(slug, root)
    if ws.path.exists():
        if holds_the_demo(ws.path):
            raise ValidationError(
                f"{ws.path} already exists and holds the demo ({COMPANY_NAME}): remove that"
                " folder to build the demo again, or choose another name with --slug."
            )
        raise ValidationError(
            f"{ws.path} already exists, and it is not the demo's: it may hold a company's"
            " books, and the demo never writes into an existing folder. Choose another name"
            " with --slug."
        )
    year_plan = plan(year)
    constituted = _workday(date(year, 1, 2))

    run = _Run(ws, username, say)
    run.title(f"{COMPANY_NAME}, {year}: an invented company, kept by the playbook's commands")
    run.title("01 The company")
    say(
        f"  $ komptine setup {slug} --company-name {_quoted(COMPANY_NAME)} --legal-form app"
        f" --vat-number {COMPANY_VAT} --vat-regime quarterly --vat-start {year}-Q1"
    )
    create_workspace(
        slug,
        company_name=COMPANY_NAME,
        legal_form="app",
        vat_number=COMPANY_VAT,
        enterprise_number=None,
        username=username,
        root=root,
        vat_regime="quarterly",
        vat_start=f"{year}-Q1",
    )
    (ws.path / DEMO_MARKER).write_text(
        f"{DEMO_MARKER_TEXT}{year} and nothing else. Removing the folder removes the demo.\n",
        encoding="utf-8",
    )
    inbox = write_inbox(ws.path / "inbox", year_plan)
    with _company_environment(ws):
        try:
            _keep_the_books(run, year_plan, inbox, constituted)
        except DemoError as exc:
            raise DemoError(
                f"{exc}\nThe demo stopped there. Its folder is unfinished: remove {ws.path} "
                "before running the demo again."
            ) from exc
        finally:
            run.close()
    return DemoResult(ws, year, inbox, run.commands + 1, run.facts)


def _keep_the_books(run: _Run, year_plan: Plan, inbox: Inbox, constituted: date) -> None:
    year, who, user = year_plan.year, year_plan.parties, run.username
    by = ("--username", user)
    run.cli(
        "company", "set", "--street", COMPANY_STREET, "--postal-code", COMPANY_POSTAL_CODE,
        "--city", COMPANY_CITY, "--country", "BE", "--contact-first-name", DIRECTOR_FIRST_NAME,
        "--contact-last-name", DIRECTOR_LAST_NAME, "--contact-email", COMPANY_EMAIL,
        "--contact-phone", COMPANY_PHONE, *by,
    )  # fmt: skip
    run.cli(
        "biztax", "set-constitution-date", constituted.isoformat(),
        "--basis", "Acte constitutif (inventé pour la démonstration)", *by,
    )  # fmt: skip

    run.title("03 The bank statements")
    run.cli("bank", "add-account", COMPANY_IBAN, "550", "--label", f"{BANK_NAME}, compte courant")
    run.cli(
        "import", "bank", str(inbox.statements), "--bank-account", COMPANY_IBAN,
        "--format", "statement",
    )  # fmt: skip

    run.title("04 The invoices: e-invoices, read without any AI")
    run.cli("doc", "ingest", str(inbox.investments))
    run.cli("import", "ubl-batch", "--apply", "--grid", "83")
    run.cli("doc", "ingest", str(inbox.invoices))
    run.cli("import", "ubl-batch", "--apply")
    run.cli(
        "entity", "add", f"{who.director.name} (dirigeant)", "--type", "other",
        "--iban", who.director.iban, "--alias", who.director.name,
    )  # fmt: skip
    for office in (who.vat_office, who.withholding_office):
        run.cli("entity", "add", office.name, "--type", "other", "--iban", office.iban)
    run.cli("entity", "add", BANK_NAME, "--type", "supplier", "--alias", BANK_FEE_TEXT)
    run.cli("entity", "backfill")

    run.title("05 Match the payments to the invoices, and book")
    run.cli("match", "auto", "--year", str(year), "--yes")
    halves = next(i for i in year_plan.invoices if i.sale and i.day.month == 6 and i.net > 5000)
    for movement in year_plan.movements:
        if movement.communication == f"Facture {halves.number}":
            run.cli(
                "match", "manual",
                _movement(halves.party.name, movement.day, movement.amount),
                _document(halves.number),
            )  # fmt: skip
    contribution = _movement(who.director.name, constituted, CONTRIBUTION)
    run.cli("bank", "book", contribution, "1109", *by)
    laptop = next(i for i in year_plan.invoices if i.investment)
    laptop_payment = next(m for m in year_plan.movements if m.name == laptop.party.name)
    laptop_movement = _movement(laptop.party.name, laptop_payment.day, laptop_payment.amount)
    run.cli("bank", "book", laptop_movement, "240", *by)
    rules = {
        f"{who.director.name} (dirigeant)": "6185",
        BANK_NAME: "656",
        **{party.name: party.account for party in vars(who).values() if party.account is not None},
    }
    for name, account in rules.items():
        run.cli("rules", "add", _entity(name), account)
    run.cli("journal", "auto-book-bank-to-account", "--year", str(year))
    run.cli(
        "accounts", "set-doc-required", "656", "--not-required", *by,
        "--reason", "Frais bancaires : l'extrait de compte est la pièce",
    )  # fmt: skip
    run.cli(
        "accounts", "set-doc-required", "6185", "--not-required", *by,
        "--reason", "Rémunération du dirigeant : décidée par l'assemblée générale, reprise sur "
        "la fiche annuelle 281.20 ; pas de facture",
    )  # fmt: skip
    asset = run.api(
        "POST", "/fixed-assets/from-booking",
        {
            "bank_transaction_id": int(laptop_movement), "useful_life_years": 3,
            "deduction_category": "standard",
        },
        why="the laptop enters the asset register, depreciated over three years",
    )  # fmt: skip
    run.api("PATCH", f"/fixed-assets/{asset['id']}", {"label": laptop.lines[0][0]})

    run.title("10 The quarterly VAT returns (recorded as filed, as if a human had uploaded them)")
    prepared = inbox.folder.parent / "declarations"
    prepared.mkdir()
    today = date.today().isoformat()
    for quarter in range(1, 5):
        period = f"{year}-Q{quarter}"
        xml = str(prepared / f"tva-{year}-T{quarter}.xml")
        run.cli("vat", "prepare", "--period", period)
        run.cli("vat", "export-xml", "--period", period, "--output", xml, *by)
        run.cli("vat", "record-filing", "--period", period, "--xml", xml, "--filed-on", today, *by)
    listing = str(prepared / f"listing-clients-{year}.xml")
    run.cli("vat", "client-listing", "--year", str(year), "--output", listing)

    run.title("07 Year end")
    closing = date(year, 12, 31).isoformat()
    # The invoices not paid on 31 December belong to the year: booked on 400 / 440.
    run.cli("year-end", "book-unpaid", "--year", str(year), *by)
    run.cli(
        "year-end", "set-provisions", "--year", str(year), "--none", *by,
        "--basis", "Aucun litige, aucune garantie donnée, aucune grosse réparation prévue : "
        "réponse du gérant à la clôture",
    )  # fmt: skip
    run.api(
        "POST", "/journal/entries",
        {
            "date": closing, "journal_code": "OD",
            "description": "Précompte professionnel de décembre, payé en janvier",
            "lines": [
                {"account_code": "6185", "debit": _money(REMUNERATION_WITHHOLDING)},
                {"account_code": "453", "credit": _money(REMUNERATION_WITHHOLDING)},
            ],
        },
        why="December's withholding tax is a cost of the year, paid in January",
    )  # fmt: skip
    run.cli(
        "biztax", "set-small-company", "--year", str(year), "--applies", *by,
        "--basis", "Premier exercice : aucun travailleur, chiffre d'affaires et total du bilan "
        "sous les seuils de l'art. 1:24 CSA",
    )  # fmt: skip
    run.cli(
        "biztax", "set-sme-rate", "--year", str(year), "--applies", *by,
        "--basis", "Petite société (art. 1:24 CSA) dont les parts sont détenues par une personne "
        "physique ; la condition de rémunération ne joue qu'à partir de la cinquième période "
        "imposable (art. 215, al. 3, 4° CIR92)",
    )  # fmt: skip
    run.cli(
        "bnb", "prepare", "--year", str(year), "--schema", "micro",
        "--fy-start", constituted.isoformat(), *by,
    )  # fmt: skip
    run.cli(
        "bnb", "identity", "set", "--year", str(year), "--legal-form", "SRL",
        "--street", COMPANY_STREET_NAME, "--street-number", COMPANY_STREET_NUMBER,
        "--postal-code", COMPANY_POSTAL_CODE, "--city", COMPANY_CITY, "--country", "BE",
        "--court", COMPANY_COURT, "--deposit-date", constituted.isoformat(), *by,
    )  # fmt: skip
    run.cli(
        "bnb", "directors", "add", "--year", str(year), "--first-name", DIRECTOR_FIRST_NAME,
        "--last-name", DIRECTOR_LAST_NAME, "--function", "bestuurder",
        "--start", constituted.isoformat(), "--street", COMPANY_STREET_NAME,
        "--street-number", COMPANY_STREET_NUMBER, "--postal-code", COMPANY_POSTAL_CODE,
        "--city", COMPANY_CITY, "--country", "BE", *by,
    )  # fmt: skip
    run.cli(
        "bnb", "set-debt-maturity", "--year", str(year), "--one-to-five", "0",
        "--current-accounts-reassessed", *by,
        "--basis", "Aucun emprunt : les dettes sont des factures, la TVA et le précompte, "
        "toutes à moins d'un an",
    )  # fmt: skip
    rules = inbox.folder / "regles-evaluation.txt"
    rules.write_text(VALUATION_RULES, encoding="utf-8")
    run.cli("bnb", "set-text", "--year", str(year), "--section", "valuation",
            "--file", str(rules), *by)  # fmt: skip

    run.title("08 The tax advice, written from the year's own figures")
    run.facts = json.loads(run.cli("tax", "facts", "--year", str(year), "--json"))
    advice = inbox.folder.parent / f"conseil-fiscal-{year}.md"
    advice.write_text(tax_advice(run.facts), encoding="utf-8")
    run.cli("advice", "publish", str(advice), "--year", str(year), *by)

    run.title("06 and 09 The review and the handover")
    run.cli(
        "doctor", "done", "06", "--year", str(year), *by,
        "--note", "Société de démonstration : chaque écriture vient d'une pièce inventée, "
        "relue à la création de la démo",
    )  # fmt: skip
    run.cli(
        "doctor", "done", "09", "--year", str(year), *by,
        "--note", "Démonstration : le tableau de bord s'ouvre avec la commande serve",
    )  # fmt: skip


VALUATION_RULES = """\
Règles d'évaluation (société de démonstration)

Les immobilisations corporelles sont portées à l'actif à leur prix d'acquisition et amorties \
de façon linéaire : matériel informatique et de bureau, 3 ans.
Les créances et les dettes sont inscrites à leur valeur nominale. Une réduction de valeur est \
actée lorsque le remboursement d'une créance est incertain ou compromis.
La société ne détient ni stock ni avoirs en devises.
"""


def _euro(value: str | Decimal) -> str:
    """An amount the French way: ``1 234,56 €``."""
    whole, _, cents = f"{Decimal(value):,.2f}".partition(".")
    return f"{whole.replace(',', ' ')},{cents} €"


def tax_advice(facts: dict) -> str:
    """The demo company's tax advice (Markdown), every figure quoted from ``komptine tax facts``."""
    from komptine.branding import display_name

    year = facts["exercise"]["year"]
    tax = facts["corporate_tax"]
    pay = facts["director_remuneration"]
    due = facts["advance_payments"]
    restaurant = next(
        row for row in facts["non_deductible_expenses"]["rows"] if row["account"] == "6130"
    )
    asset = facts["investment_deduction"]["assets"][0]
    saving = (min(Decimal(tax["taxable_base"]), Decimal("100000")) * Decimal("0.05")).quantize(
        _CENT
    )
    return f"""\
# Conseil fiscal {year} : {facts["company"]["name"]}

> Société inventée pour la démonstration. Ces chiffres ne sont ceux de personne, et ce texte
> montre la forme d'un conseil : ce n'en est pas un.

## À faire, par ordre d'enjeu

1. **Garder le taux réduit de 20 % : {_euro(saving)} d'impôt en moins.** La base imposable de
   {_euro(tax["taxable_base"])} est taxée à 20 % au lieu de 25 % (art. 215, al. 3 CIR92) :
   impôt de {_euro(tax["tax"])}. Pendant ses quatre premières périodes imposables, une petite
   société n'a pas de rémunération minimale à verser. À partir de la cinquième, un dirigeant
   au moins doit recevoir le minimum légal ({_euro(pay["minimum"])} pour l'exercice
   d'imposition {facts["exercise"]["assessment_year"]}), ou autant que le résultat imposable
   s'il est plus bas. Rémunération de {year} : {_euro(pay["amount"])}. À décider avant le
   début de la cinquième période.
2. **Versements anticipés : aucun en {year}, et aucune majoration.** Une petite société ne
   doit pas de majoration pendant ses trois premiers exercices comptables (art. 218, § 2
   CIR92). À faire : consigner cette dispense avec le taux publié pour l'année
   (`komptine biztax set-va-majoration --exempt`), et garder {_euro(tax["total_due"])} de
   côté pour l'avertissement-extrait de rôle. Dès le quatrième exercice, verser l'impôt
   estimé aux échéances : {", ".join(due["deadlines"])}.
3. **Déduction pour investissement : {_euro(asset["deduction"])} déjà déduits.** L'ordinateur
   ({_euro(asset["cost"])} hors TVA) donne droit à la déduction de base de
   {Decimal(asset["rate_pct"]):.0f} % (art. 69 CIR92), réservée aux petites sociétés. À faire :
   joindre le relevé 275 U à la déclaration (`komptine export form-275u`).
4. **Restaurant : {_euro(restaurant["non_deductible"])} de dépenses non admises.** Les frais
   de restaurant sont déductibles à 69 % (art. 53, 8°bis CIR92) et leur TVA n'est pas
   récupérable (art. 45, § 3, 3° du Code de la TVA) : {_euro(restaurant["expense"])} de
   frais en {year}. Rien à corriger.

## À décider, et quand

- L'assemblée générale approuve les comptes dans les six mois de la clôture : sa date, et
  l'affectation du bénéfice de {_euro(facts["accounts"]["net_result"])} (réserve, report ou
  dividende).
- Le taux réduit et la qualité de petite société sont consignés comme provisoires : le
  dirigeant les confirme avant le dépôt de la déclaration.

## Hypothèses et limites

Les chiffres viennent des livres tenus par {display_name()} sur les pièces reçues : douze
extraits de compte et les factures électroniques de l'année. Ni stock, ni provision, ni
client douteux.
Les leviers qui ne s'appliquent pas ici : véhicules (aucun), pension complémentaire du
dirigeant et distribution (à examiner une fois le premier exercice approuvé).

Ces pistes sont à valider avec votre comptable ou conseiller fiscal avant toute décision.
"""

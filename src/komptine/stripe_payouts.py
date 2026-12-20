"""Stripe payout reconciliation: turn a net settlement into documented gross revenue.

A payment processor pays out **net**: the bank sees one credit per batch, already
reduced by refunds and processing fees. Booking that credit straight to an income
account — the obvious shortcut — records neither the gross turnover, nor the
refunds, nor the fee expense, and leaves the income account with no pièce at all:
the bank line is its own only evidence.

It cannot be fixed by hanging documents on the bank line either. Allocations may
never exceed the transaction amount (see ``design/bank-and-matching.md``), so a
net payout can never carry its gross sales. The settlement and the sales are two
different events and have to be booked as two:

    bank credit      55xx debit net      / 499 credit net        (a transfer)
    sales OD         499  debit gross    / 70xx credit gross     + sale documents
    refunds OD       70xx debit refunds  / 499  credit refunds   + credit notes
    fees OD          656  debit fees     / 499  credit fees      + fee document

``499 Compte d'attente`` nets to exactly zero per payout by construction, which is
the arithmetic proof that the batch is fully explained. Each OD's document links
are bounded by its own debit total (the ``entry_document_links`` ceiling), which
is why refunds and fees get their own entries rather than being folded in.

Inputs are the two reports Stripe exports for exactly this purpose:

* **Itemized payout reconciliation** — one row per balance transaction with
  ``gross``/``fee``/``net`` and the ``automatic_payout_id`` it settled in. This is
  the authority: its per-payout net must equal the bank credit to the cent, and
  :func:`build_payout_plan` refuses to proceed when it does not.
* **All fees itemized** — the same fees split by category, which separates
  Stripe's own processing fee (Irish supplier, intra-EU service, grid 88) from the
  Connect ``Application fee`` the ticketing platform takes out of the same balance
  (a different supplier, grid 87). Optional: without it the whole fee is treated
  as Stripe's.

**Buyer identity is not recorded.** Every sale document names the
ticketing platform as counterparty, never the individual who bought the ticket.
There is no invoicing obligation for B2C access to an event: the ledger holds no
personal data of the buyers, who are known to the processor and the ticketing
platform.

The platform's order notifications are still read (:func:`load_orders`), but only
for the per-item VAT nature, joined on the 16-character object core that Stripe
shares across ``ch_``/``pi_``/``txn_`` ids for one payment.
"""

from __future__ import annotations

import csv
import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from komptine.db import Connection
from komptine.exceptions import ValidationError

logger = logging.getLogger("komptine.stripe_payouts")

# The clearing account a payout passes through. Balance-sheet, doc-exempt: the
# bank leg is a transfer, the pièces sit on the sales/refund/fee entries.
CLEARING_ACCOUNT = "499"
FEE_ACCOUNT = "656"

# The generator tag of the sale documents and credit notes (``internal:`` + it is
# their ``source_file``).
TICKET_SOURCE_TAG = "stripe-ticket"

# Stripe ids for one payment share a 16-char core: ch_3AbCdEfGhIjKlMn0xYz1AbCd,
# pi_3AbCdEfGhIjKlMn0QrS2EfGh and txn_3AbCdEfGhIjKlMn0TuV3IjKl all carry
# 3AbCdEfGhIjKlMn0. That core, not the full id, is the join key between reports.
_CORE_LEN = 16
_ID_RE = re.compile(rf"\b(?:ch|pi|txn|py)_([A-Za-z0-9]{{{_CORE_LEN}}})")

# Fee rows Stripe collects on behalf of a Connect platform: a different supplier
# from Stripe itself, hence a different reverse-charge grid.
_APPLICATION_FEE_CATEGORY = "EXTERNAL_FEES"


def id_core(stripe_id: str) -> str | None:
    """The shared 16-char core of a Stripe object id, or None if unrecognisable."""
    if not stripe_id:
        return None
    _, _, body = stripe_id.partition("_")
    if len(body) < _CORE_LEN:
        return None
    return body[:_CORE_LEN]


@dataclass(frozen=True)
class ReconciliationItem:
    """One balance transaction from the itemized payout reconciliation."""

    payout_id: str
    payout_date: str
    balance_transaction_id: str
    created: str
    gross: Decimal
    fee: Decimal
    net: Decimal
    reporting_category: str
    description: str

    @property
    def core(self) -> str | None:
        return id_core(self.balance_transaction_id)

    @property
    def is_refund(self) -> bool:
        return self.reporting_category == "refund"


@dataclass(frozen=True)
class FeeItem:
    """One fee line from the all-fees-itemized report."""

    balance_transaction_id: str
    incurred_at: str
    amount: Decimal
    fee_category: str
    feature_name: str

    @property
    def is_application_fee(self) -> bool:
        return self.fee_category == _APPLICATION_FEE_CATEGORY


@dataclass(frozen=True)
class PayoutPlan:
    """Everything one payout needs booked, already reconciled to the bank."""

    payout_id: str
    payout_date: str
    bank_tx_id: int
    bank_amount: Decimal
    charges: list[ReconciliationItem]
    refunds: list[ReconciliationItem]
    stripe_fee: Decimal
    application_fee: Decimal
    fee_date: str = ""

    @property
    def charges_gross(self) -> Decimal:
        return sum((i.gross for i in self.charges), Decimal("0"))

    @property
    def refunds_gross(self) -> Decimal:
        # Refund rows carry a negative gross; the entry wants a positive debit.
        return -sum((i.gross for i in self.refunds), Decimal("0"))

    @property
    def total_fee(self) -> Decimal:
        return self.stripe_fee + self.application_fee

    def check(self) -> None:
        """Refuse a plan whose arithmetic does not close on the bank credit."""
        derived = self.charges_gross - self.refunds_gross - self.total_fee
        if derived != self.bank_amount:
            raise ValidationError(
                f"Payout {self.payout_id} ({self.payout_date}) does not reconcile: "
                f"charges {self.charges_gross} - refunds {self.refunds_gross} - fees "
                f"{self.total_fee} = {derived}, but bank transaction "
                f"{self.bank_tx_id} is {self.bank_amount}"
            )


def parse_reconciliation_csv(path: str | Path) -> list[ReconciliationItem]:
    """Parse Stripe's *Itemized payout reconciliation* export."""
    items: list[ReconciliationItem] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            payout_id = (row.get("automatic_payout_id") or "").strip()
            if not payout_id:
                # Balance activity not yet settled into a payout — out of scope.
                continue
            items.append(
                ReconciliationItem(
                    payout_id=payout_id,
                    payout_date=(row["automatic_payout_effective_at"] or "")[:10],
                    balance_transaction_id=(row.get("balance_transaction_id") or "").strip(),
                    created=(row.get("created") or "")[:10],
                    gross=Decimal(row["gross"]),
                    fee=Decimal(row["fee"]),
                    net=Decimal(row["net"]),
                    reporting_category=(row.get("reporting_category") or "").strip(),
                    description=(row.get("description") or "").strip(),
                )
            )
    if not items:
        raise ValidationError(f"No settled payout rows found in {path}")
    logger.info("parse_reconciliation_csv: %d rows from %s", len(items), path)
    return items


def parse_fees_csv(path: str | Path) -> list[FeeItem]:
    """Parse Stripe's *All fees itemized* export."""
    fees: list[FeeItem] = []
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            fees.append(
                FeeItem(
                    balance_transaction_id=(row.get("balance_transaction_id") or "").strip(),
                    incurred_at=(row.get("incurred_at") or "")[:10],
                    amount=Decimal(row["amount"]).quantize(Decimal("0.01")),
                    fee_category=(row.get("fee_category") or "").strip(),
                    feature_name=(row.get("feature_name") or "").strip(),
                )
            )
    logger.info("parse_fees_csv: %d rows from %s", len(fees), path)
    return fees


@dataclass(frozen=True)
class OrderItem:
    """One priced line of a ticketing order, with the VAT nature it falls under."""

    label: str
    subtotal: Decimal
    nature: str


@dataclass(frozen=True)
class Order:
    """A ticketing order, resolved to the Stripe charge that paid it.

    ``order_id`` is the platform's own order reference. It is appended to the
    document number after a colon because none of the ids komptine would otherwise
    hold can be *searched* for: Stripe names one payment with three different
    strings (``ch_``/``pi_``/``txn_``) that share only their first 16 characters,
    so an exact-match search — which is all a mailbox and most tools offer — bridges
    none of them. The order id is the one reference that matches exactly in the
    platform's own records, and it identifies an order, not a person.
    """

    core: str
    order_id: str
    items: list[OrderItem]

    @property
    def total(self) -> Decimal:
        return sum((i.subtotal for i in self.items), Decimal("0"))


# VAT nature per item, and the grid/rate each nature carries. Belgian statutory
# rates (AR n° 20 du 20/07/1970):
#   ACCESS        rubrique XXVIII — droit d'accéder à des installations
#                 culturelles/sportives/de divertissement → 6 %. The art. 44 §2 9°
#                 exemption is for non-profit operators and does not apply here.
#   ACCOMMODATION rubrique XXX — hébergement → 6 %.
#   ACTIVITY      no reduced rubrique fits (e.g. a workshop) → 21 %.
#   DONATION      a voluntary top-up conferring no additional benefit is not
#                 consideration (art. 2 CBTVA; CJEU Tolsma C-16/93), so it is
#                 outside the scope and takes a non-VAT grid rather than a rate.
NATURE_ACCESS = "access"
NATURE_ACCOMMODATION = "accommodation"
NATURE_ACTIVITY = "activity"
NATURE_DONATION = "donation"

NATURE_VAT = {
    NATURE_ACCESS: (Decimal("0.06"), "01"),
    NATURE_ACCOMMODATION: (Decimal("0.06"), "01"),
    NATURE_ACTIVITY: (Decimal("0.21"), "03"),
    NATURE_DONATION: (Decimal("0"), "OTHER"),
}

#: The natures a label's words can give, in the order they are tried: a label that holds
#: words of several natures takes the first. Any other label is an activity at 21 %.
NATURE_ORDER = (NATURE_DONATION, NATURE_ACCESS, NATURE_ACCOMMODATION)

#: komptine's words for the legal categories above, in English, French and Dutch: a label
#: holding one (lower case) takes its nature. A company adds the words of its own items
#: (an event's product names, say) with the setting ``ticket_item_natures``.
DEFAULT_ITEM_WORDS: dict[str, str] = {
    "donation": NATURE_DONATION,
    "donatie": NATURE_DONATION,
    "schenking": NATURE_DONATION,
    "entrance": NATURE_ACCESS,
    "entry to": NATURE_ACCESS,
    "entrée": NATURE_ACCESS,
    "entree": NATURE_ACCESS,
    "droit d'accès": NATURE_ACCESS,
    "toegang": NATURE_ACCESS,
    "inkom": NATURE_ACCESS,
    "accommodation": NATURE_ACCOMMODATION,
    "hébergement": NATURE_ACCOMMODATION,
    "logement": NATURE_ACCOMMODATION,
    "logies": NATURE_ACCOMMODATION,
}

#: A word shorter than this would match inside most labels.
_MIN_WORD_LENGTH = 3

_ITEM_RE = re.compile(
    r"^(?P<label>.*?)\s+(?P<price>-?\d+\.\d{2})\s+(?P<fee>-?\d+\.\d{2})\s+"
    r"(?P<qty>\d+)\s+(?P<subtotal>-?\d+\.\d{2})\s*$",
    re.MULTILINE,
)


def parse_item_natures(text: str) -> dict[str, str]:
    """The company's words and their natures, from ``WORDS=NATURE`` pairs separated by commas.

    The words are kept in lower case, single-spaced; the nature is one of
    :data:`NATURE_ORDER`. ``activity`` is refused: a label without any of the words is an
    activity already. The same words given twice with two natures are refused too.
    """
    natures: dict[str, str] = {}
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if not parts:
        raise ValidationError("ticket_item_natures: give at least one WORDS=NATURE pair")
    for part in parts:
        words, equals, nature = part.partition("=")
        words = " ".join(words.lower().split())
        nature = nature.strip().lower()
        if not equals or not words or not nature or "=" in nature:
            raise ValidationError(
                f"ticket_item_natures {part!r}: write WORDS=NATURE, for instance 'day pass=access'"
            )
        if nature == NATURE_ACTIVITY:
            raise ValidationError(
                f"ticket_item_natures {part!r}: a label without any of the words is an "
                "activity already (21 %)"
            )
        if nature not in NATURE_ORDER:
            raise ValidationError(
                f"ticket_item_natures {part!r}: the nature is access, accommodation or donation"
            )
        if len(words) < _MIN_WORD_LENGTH:
            raise ValidationError(
                f"ticket_item_natures {words!r}: at least {_MIN_WORD_LENGTH} characters, or the "
                "words match inside most labels"
            )
        if natures.get(words, nature) != nature:
            raise ValidationError(f"ticket_item_natures: {words!r} given twice, with two natures")
        natures[words] = nature
    return dict(sorted(natures.items()))


def item_natures(conn: Connection) -> dict[str, str]:
    """komptine's words (:data:`DEFAULT_ITEM_WORDS`) and the company's ``ticket_item_natures``.

    The company's words join komptine's; where it gives one of komptine's words, its nature wins.
    """
    row = conn.execute(
        "SELECT value FROM company_info WHERE key = 'ticket_item_natures'"
    ).fetchone()
    if row is None:
        return dict(DEFAULT_ITEM_WORDS)
    return {**DEFAULT_ITEM_WORDS, **parse_item_natures(row["value"])}


def classify_item(label: str, words: dict[str, str]) -> str:
    """Map a ticketing item label to its VAT nature, from the *words* it holds.

    *words* maps lower-case words to their nature (:func:`item_natures`). A label
    holding words of several natures takes the first of :data:`NATURE_ORDER`, whichever
    table the words come from.

    Unknown labels fall to :data:`NATURE_ACTIVITY` — the standard rate. An
    unrecognised item is more likely a one-off extra than event access, and a
    reduced rate applies only where the item is shown to qualify for it; an
    over-declaration shows up in the dry run.
    """
    low = label.lower().replace("’", "'")
    found = {nature for word, nature in words.items() if word in low}
    for nature in NATURE_ORDER:
        if nature in found:
            return nature
    return NATURE_ACTIVITY


def load_orders(texts: list[str], words: dict[str, str]) -> dict[str, Order]:
    """Parse ticketing order notifications into orders keyed by Stripe id core.

    Each notification carries a ``Name`` line, a ``Transaction ID ch_…`` line and
    an ``Item Price Fee Quantity Subtotal`` table. Orders with no charge id (free
    staff tickets) are skipped: nothing settled, so nothing to document. Each item's
    nature comes from its label's *words* (:func:`item_natures`).
    """
    orders: dict[str, Order] = {}
    for text in texts:
        m = _ID_RE.search(text)
        if not m:
            continue
        core = m.group(1)
        oid_m = re.search(r"^Order Id\s*\n(\d+)\s*$", text, re.MULTILINE)
        order_id = oid_m.group(1) if oid_m else ""
        start = text.find("Item Price Fee Quantity Subtotal")
        end = text.find("\nTotal\n", start if start >= 0 else 0)
        body = text[start:end] if start >= 0 and end > start else ""
        items = [
            OrderItem(
                label=it.group("label").strip(),
                subtotal=Decimal(it.group("subtotal")),
                nature=classify_item(it.group("label"), words),
            )
            for it in _ITEM_RE.finditer(body)
        ]
        items = [i for i in items if i.subtotal != 0]
        if items:
            orders[core] = Order(core=core, order_id=order_id, items=items)
    logger.info("load_orders: %d orders with priced items", len(orders))
    return orders


def _required_setting(conn: Connection, key: str, what: str, option: str) -> str:
    """A setting of the company the import cannot do without, or a refusal naming it."""
    row = conn.execute("SELECT value FROM company_info WHERE key = ?", (key,)).fetchone()
    if row is None or not row["value"]:
        raise ValidationError(
            f"{what} is not recorded: record it once, komptine company set {option} "
            "--username <you>."
        )
    return row["value"]


def ticketing_platform(conn: Connection) -> str:
    """The platform selling the tickets: the company's ``ticketing_platform``.

    It is the counterparty of every ticket document, never the individual buyer (see the
    module docstring), and the supplier of the application fee.
    """
    return _required_setting(
        conn, "ticketing_platform", "The ticketing platform", "--ticketing-platform <NAME>"
    )


def document_prefix(conn: Connection) -> str:
    """The prefix of the ticket documents' numbers: the company's ``ticket_document_prefix``.

    The prefix names the company's own sales (an event and its year, say), so komptine
    has none of its own: without the setting the import refuses, never inventing one.
    A sale is numbered ``<prefix>-…``, a refund ``<prefix>-R-…``.
    """
    return _required_setting(
        conn,
        "ticket_document_prefix",
        "The prefix of the ticket documents' numbers",
        "--ticket-document-prefix <PREFIX>",
    )


def _document_number(prefix: str, core: str | None, order: Order | None) -> str:
    """``<prefix>-<stripe core>[:<platform order id>]``.

    The prefix is the company's (:func:`document_prefix`), with ``-R`` for a refund.
    The core ties the document to the processor's records; the order id, when
    known, is what makes it findable by an exact-match search in the ticketing
    platform. A charge whose order could not be resolved simply carries no suffix
    rather than a placeholder, so the presence of one always means something.
    """
    base = f"{prefix}-{core}"
    if order is not None and order.order_id:
        return f"{base}:{order.order_id}"
    return base


def _numbered_core(number: str) -> str:
    """The Stripe core a document number carries, whatever its prefix and order id."""
    return number.partition(":")[0].rsplit("-", 1)[-1]


def load_order_ids_csv(path: str | Path) -> dict[str, str]:
    """Map Stripe id core -> platform order id, from a ticketing order export.

    The platform's own CSV export carries a ``Transaction ID`` (the ``ch_`` id)
    beside its ``Order ID``, and covers orders whose notification e-mail was never
    captured. Rows without a transaction id (free tickets, orders settled outside the
    processor) are skipped.
    """
    ids: dict[str, str] = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        for row in csv.DictReader(fh):
            core = id_core((row.get("Transaction ID") or "").strip())
            order_id = (row.get("Order ID") or "").strip()
            if core and order_id:
                ids.setdefault(core, order_id)
    logger.info("load_order_ids_csv: %d charge->order ids from %s", len(ids), path)
    return ids


def merge_order_ids(orders: dict[str, Order], ids: dict[str, str]) -> dict[str, Order]:
    """Fill in missing order ids on parsed orders, and add id-only entries.

    An order known only from the CSV carries no item breakdown, so its VAT falls
    back to the default nature exactly as an unmatched charge does — the id is
    added for traceability, never to imply a mix that is not known.
    """
    merged = dict(orders)
    for core, order_id in ids.items():
        existing = merged.get(core)
        if existing is None:
            merged[core] = Order(core=core, order_id=order_id, items=[])
        elif not existing.order_id:
            merged[core] = Order(core=core, order_id=order_id, items=existing.items)
    return merged


def vat_lines_for_charge(
    gross: Decimal, order: Order | None
) -> tuple[list[tuple[Decimal, Decimal, Decimal, str]], str | None]:
    """Split a charge's gross into (rate, base, vat, grid) lines by item nature.

    Prices are VAT-inclusive (a displayed B2C ticket price is), so each nature's
    share is grossed down at its own rate. When the order's items do not sum to
    what Stripe actually captured — a discount code, a partial capture — the mix
    is scaled to the charge rather than trusted blindly, and the caller gets a
    warning. With no order at all the whole charge falls to event access, the
    main item of an event ticket, and is likewise warned about.
    """
    warning: str | None = None
    if order is None or not order.items:
        buckets = {NATURE_ACCESS: gross}
        warning = "no ticketing order matched; whole charge treated as event access"
    else:
        total = order.total
        if total <= 0:
            buckets = {NATURE_ACCESS: gross}
            warning = "order has no positive items; whole charge treated as event access"
        else:
            buckets = defaultdict(Decimal)
            for item in order.items:
                buckets[item.nature] += item.subtotal
            if total != gross:
                warning = (
                    f"order items sum to {total} but the charge captured {gross}; "
                    f"the nature mix was scaled to the charge"
                )
                scaled = {n: (v * gross / total) for n, v in buckets.items()}
                buckets = scaled

    lines: list[tuple[Decimal, Decimal, Decimal, str]] = []
    allocated = Decimal("0")
    ordered = sorted(buckets.items(), key=lambda kv: (-kv[1], kv[0]))
    for idx, (nature, incl) in enumerate(ordered):
        rate, grid = NATURE_VAT[nature]
        # The last bucket absorbs the rounding so the lines always re-add to the
        # charge: a document whose VAT lines do not sum to what the bank received
        # is a reconciliation break, not a rounding detail.
        if idx == len(ordered) - 1:
            incl = gross - allocated
        else:
            incl = incl.quantize(Decimal("0.01"))
            allocated += incl
        if incl == 0:
            continue
        vat = (incl * rate / (Decimal("1") + rate)).quantize(Decimal("0.01"))
        lines.append((rate, incl - vat, vat, grid))
    return lines, warning


def _resolve_bank_transactions(
    conn: Connection, nets: dict[str, tuple[str, Decimal]]
) -> dict[str, tuple[int, Decimal]]:
    """Find the bank credit for each payout by amount, near the payout date.

    Matched on the exact net amount within a few days of the effective date —
    Stripe dates the payout when it leaves the balance, the bank credits it on
    the next working day. An ambiguous or missing match is an error, never a
    guess: booking a payout against the wrong credit would silently move revenue.
    """
    resolved: dict[str, tuple[int, Decimal]] = {}
    for payout_id, (payout_date, net) in nets.items():
        rows = conn.execute(
            "SELECT id, tx_date, amount FROM bank_transactions "
            "WHERE CAST(amount AS REAL) = CAST(? AS REAL) "
            "AND tx_date BETWEEN date(?, '-3 day') AND date(?, '+7 day')",
            (str(net), payout_date, payout_date),
        ).fetchall()
        if not rows:
            raise ValidationError(
                f"Payout {payout_id} of {net} on {payout_date}: no bank transaction "
                f"with that amount within -3/+7 days"
            )
        if len(rows) > 1:
            ids = ", ".join(str(r["id"]) for r in rows)
            raise ValidationError(
                f"Payout {payout_id} of {net} on {payout_date} matches several bank "
                f"transactions ({ids}); resolve by hand"
            )
        resolved[payout_id] = (int(rows[0]["id"]), Decimal(str(rows[0]["amount"])))
    return resolved


def build_payout_plan(
    conn: Connection,
    items: list[ReconciliationItem],
    fees: list[FeeItem] | None = None,
) -> list[PayoutPlan]:
    """Group reconciliation rows into per-payout plans, checked against the bank.

    Every plan is verified with :meth:`PayoutPlan.check` before being returned, so
    a caller that gets a list has a set of payouts whose gross, refunds and fees
    provably reconcile to the booked bank credits.
    """
    fee_by_core: dict[str, list[FeeItem]] = defaultdict(list)
    for f in fees or []:
        core = id_core(f.balance_transaction_id)
        if core:
            fee_by_core[core].append(f)

    grouped: dict[str, list[ReconciliationItem]] = defaultdict(list)
    for it in items:
        grouped[it.payout_id].append(it)

    nets = {
        pid: (rows[0].payout_date, sum((r.net for r in rows), Decimal("0")))
        for pid, rows in grouped.items()
    }
    bank = _resolve_bank_transactions(conn, nets)

    plans: list[PayoutPlan] = []
    for payout_id, rows in grouped.items():
        charges = [r for r in rows if not r.is_refund]
        refunds = [r for r in rows if r.is_refund]
        # The reconciliation is authoritative for HOW MUCH fee the payout bore;
        # the fees report only says WHOSE it was. Attributing from the fees report
        # directly would double-count: a refund's balance transaction shares the
        # original charge's id core, so the charge's fee would be picked up twice.
        total_fee = sum((r.fee for r in rows), Decimal("0"))
        application_fee = Decimal("0")
        incurred: list[str] = []
        for c in charges:
            for f in fee_by_core.get(c.core or "", []):
                incurred.append(f.incurred_at)
                if f.is_application_fee:
                    application_fee += f.amount
        if application_fee > total_fee:
            raise ValidationError(
                f"Payout {payout_id}: itemized application fees {application_fee} "
                f"exceed the reconciled fee total {total_fee}"
            )
        stripe_fee = total_fee - application_fee
        # A fee is incurred when the charge is processed, not when the balance is
        # paid out: the two straddle a quarter boundary for a payout made early in
        # a new one, and dating the fee at the payout would push its reverse-charge
        # VAT into a period that may already be filed. Fall back to the last charge
        # date, never the payout.
        fee_date = (
            max(incurred)
            if incurred
            else (max((c.created for c in charges), default=rows[0].payout_date))
        )
        tx_id, tx_amount = bank[payout_id]
        plan = PayoutPlan(
            payout_id=payout_id,
            payout_date=rows[0].payout_date,
            bank_tx_id=tx_id,
            bank_amount=tx_amount,
            charges=charges,
            refunds=refunds,
            stripe_fee=stripe_fee,
            application_fee=application_fee,
            fee_date=fee_date,
        )
        plan.check()
        plans.append(plan)

    plans.sort(key=lambda p: p.payout_date)
    return plans


def plan_summary(plans: list[PayoutPlan]) -> str:
    """Human-readable reconciliation table for a dry run."""
    out = [
        f"{'payout date':12} {'tx':>6} {'charges':>10} {'refunds':>9} "
        f"{'fees':>8} {'net':>10} {'n':>4}"
    ]
    tg = tr = tf = tn = Decimal("0")
    for p in plans:
        out.append(
            f"{p.payout_date:12} {p.bank_tx_id:>6} {p.charges_gross:>10} "
            f"{p.refunds_gross:>9} {p.total_fee:>8} {p.bank_amount:>10} "
            f"{len(p.charges):>4}"
        )
        tg += p.charges_gross
        tr += p.refunds_gross
        tf += p.total_fee
        tn += p.bank_amount
    out.append(f"{'TOTAL':12} {'':>6} {tg:>10} {tr:>9} {tf:>8} {tn:>10}")
    return "\n".join(out)


def _preflight(
    conn: Connection,
    plans: list[PayoutPlan],
    orders: dict[str, Order],
    *,
    income_account: str,
) -> None:
    """Validate everything the import will write, before it writes anything.

    A write already committed cannot be taken back: a failure half-way through
    leaves some documents created and the rest not, with entries
    referencing neither. Every account, grid and duplicate check therefore runs up
    front, on the whole batch, so the import either starts clean or does not start.

    That includes the years the import writes into: the settlement
    and the entries at the payout's date, each sale and refund document and its
    entry link (``vat_date``) at the charge's date, the fee documents at their own.
    A closed or BNB-filed year among them would see its figures move, so the import
    refuses it and names the item, as every other writer of ``entry_document_links``
    does.

    It includes the documents already held too: a charge or refund that this import
    has documented is refused whatever the prefix and the order id of its document's
    number. The prefix is a company setting (:func:`document_prefix`) that may
    change, and a payout imported a second time would book its sales twice.
    """
    from komptine.vat import check_grid_document_type_compatibility
    from komptine.year_close import year_lock

    for plan in plans:
        dated = [(plan.payout_date, f"Payout {plan.payout_id}")]
        dated += [(item.created, item.balance_transaction_id) for item in plan.charges]
        dated += [(item.created, item.balance_transaction_id) for item in plan.refunds]
        if plan.total_fee > 0:
            dated.append(
                (plan.fee_date or plan.payout_date, f"The fees of payout {plan.payout_id}")
            )
        for day, what in dated:
            lock = year_lock(conn, int(day[:4]))
            if lock is not None:
                raise ValidationError(
                    f"{what} is dated {day}, in a year that is {lock}: importing it would "
                    "change that year's figures. Reopen the year first, or leave this "
                    "payout out of the import."
                )

    needed = {CLEARING_ACCOUNT, FEE_ACCOUNT, income_account}
    for plan in plans:
        row = conn.execute(
            "SELECT account_code FROM bank_transactions WHERE id = ?", (plan.bank_tx_id,)
        ).fetchone()
        if row is None:
            raise ValidationError(f"Bank transaction {plan.bank_tx_id} not found")
        if not row["account_code"]:
            raise ValidationError(
                f"Bank transaction {plan.bank_tx_id} has no account_code; register its IBAN first"
            )
        needed.add(row["account_code"])
    for code in sorted(needed):
        if conn.execute("SELECT 1 FROM accounts WHERE code = ?", (code,)).fetchone() is None:
            raise ValidationError(f"Account {code} is missing from the chart of accounts")

    # What this import has documented, by type, Stripe core and date: the composite
    # duplicate check of create_internal_document, without the prefix and order id.
    held: dict[tuple[str, str, str], str] = {}
    for r in conn.execute(
        "SELECT document_type, document_number, document_date FROM documents "
        "WHERE source_file = ? AND is_void = 0",
        (f"internal:{TICKET_SOURCE_TAG}",),
    ).fetchall():
        number = r["document_number"]
        held[(r["document_type"], _numbered_core(number), r["document_date"])] = number
    seen: set[str] = set()
    for plan in plans:
        for item, doc_type in [(c, "sale_invoice") for c in plan.charges] + [
            (r, "credit_note_sale_reversal") for r in plan.refunds
        ]:
            number = held.get((doc_type, str(item.core), item.created))
            if number is not None:
                raise ValidationError(
                    f"{item.balance_transaction_id} is already imported: document {number} "
                    f"of {item.created}. Leave its payout out of the import."
                )
            gross = item.gross if not item.is_refund else -item.gross
            lines, _ = vat_lines_for_charge(gross, orders.get(item.core or ""))
            if not lines:
                raise ValidationError(
                    f"{item.balance_transaction_id}: no VAT lines derived from {gross}"
                )
            total = sum(base + vat for _r, base, vat, _g in lines)
            if total != gross:
                raise ValidationError(
                    f"{item.balance_transaction_id}: VAT lines sum to {total}, not {gross}"
                )
            for _rate, _base, _vat, grid in lines:
                err = check_grid_document_type_compatibility(doc_type, grid)
                if err:
                    raise ValidationError(f"{item.balance_transaction_id}: {err}")
            core = item.core or item.balance_transaction_id
            key = f"{doc_type}:{core}"
            if key in seen:
                raise ValidationError(f"Duplicate document key within the batch: {key}")
            seen.add(key)


@dataclass
class ImportResult:
    """What an import did (or, on a dry run, would do)."""

    documents: int = 0
    credit_notes: int = 0
    fee_documents: int = 0
    entries: int = 0
    rebooked: int = 0
    links: int = 0
    vat_by_grid: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        grids = ", ".join(f"grid {g}: {v}" for g, v in sorted(self.vat_by_grid.items()))
        return (
            f"{self.rebooked} bank transactions rebooked to {CLEARING_ACCOUNT}; "
            f"{self.entries} journal entries; {self.documents} sale documents, "
            f"{self.credit_notes} credit notes, {self.fee_documents} fee documents; "
            f"{self.links} document links.\nVAT: {grids or 'none'}"
        )


def _entity_id(conn: Connection, name: str) -> int | None:
    row = conn.execute(
        "SELECT entity_id FROM entity_aliases WHERE alias = ? COLLATE NOCASE LIMIT 1", (name,)
    ).fetchone()
    if row:
        return int(row["entity_id"])
    row = conn.execute("SELECT id FROM entities WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    return int(row["id"]) if row else None


def import_payouts(
    conn: Connection,
    plans: list[PayoutPlan],
    orders: dict[str, Order],
    *,
    income_account: str,
    username: str,
    dry_run: bool = True,
) -> ImportResult:
    """Book the reconciled payouts: settlement, sales, refunds and fees.

    Each payout becomes a transfer into :data:`CLEARING_ACCOUNT` plus up to three
    OD entries hung off it. The clearing account nets to zero per payout by
    construction, which is the check that the batch is fully explained; each OD's
    document links are bounded by its own debit total, which is why refunds and
    fees are separate entries rather than extra lines.

    ``dry_run`` (the default) computes and reports everything without writing. Both
    refuse when the company has not recorded its prefix (:func:`document_prefix`).
    """
    from komptine import documents as docs_mod
    from komptine import journal as journal_mod

    prefix = document_prefix(conn)
    platform = ticketing_platform(conn)
    _preflight(conn, plans, orders, income_account=income_account)

    result = ImportResult()
    for plan in plans:
        plan.check()
        tag = f"Stripe payout {plan.payout_date}"

        # --- 1. the settlement: the bank credit is a transfer, not income ---
        entry = conn.execute(
            "SELECT id FROM journal_entries WHERE bank_transaction_id = ?", (plan.bank_tx_id,)
        ).fetchone()
        bank_row = conn.execute(
            "SELECT account_code FROM bank_transactions WHERE id = ?", (plan.bank_tx_id,)
        ).fetchone()
        bank_account = bank_row["account_code"]
        settle_lines = [
            journal_mod.JournalEntryLine(bank_account, plan.bank_amount, Decimal("0"), tag),
            journal_mod.JournalEntryLine(CLEARING_ACCOUNT, Decimal("0"), plan.bank_amount, tag),
        ]
        if not dry_run:
            desc = f"{tag}: settlement to {CLEARING_ACCOUNT}"
            if entry:
                journal_mod.update_journal_entry(
                    conn,
                    int(entry["id"]),
                    plan.payout_date,
                    "FIN",
                    desc,
                    settle_lines,
                )
            else:
                journal_mod.create_journal_entry(
                    conn,
                    plan.payout_date,
                    "FIN",
                    desc,
                    settle_lines,
                    bank_transaction_id=plan.bank_tx_id,
                )
        result.rebooked += 1

        # --- 2. the sales ---
        sale_docs: list[tuple[str, Decimal, str]] = []
        for charge in plan.charges:
            order = orders.get(charge.core or "")
            lines, warning = vat_lines_for_charge(charge.gross, order)
            if warning:
                result.warnings.append(f"{charge.balance_transaction_id}: {warning}")
            for _rate, _base, vat, grid in lines:
                result.vat_by_grid[grid] += vat
            number = _document_number(prefix, charge.core, order)
            if not dry_run:
                doc_id = docs_mod.create_internal_document(
                    conn,
                    document_type="sale_invoice",
                    supplier_or_customer=platform,
                    document_number=number,
                    document_date=charge.created,
                    vat_lines=[
                        docs_mod.DocumentVatLine(rate, base, vat, grid)
                        for rate, base, vat, grid in lines
                    ],
                    description=(
                        f"{charge.description} — paid by card on {charge.created} "
                        f"(Stripe {charge.balance_transaction_id}, settled in payout "
                        f"{plan.payout_id} of {plan.payout_date}). Rates by nature per "
                        f"AR n° 20 (accès/hébergement 6 %, activités 21 %, don hors champ)."
                    ),
                    source_tag=TICKET_SOURCE_TAG,
                    addressee_entity_id=None,
                )
                sale_docs.append((doc_id, charge.gross, charge.created))
            result.documents += 1

        if plan.charges:
            sale_lines = [
                journal_mod.JournalEntryLine(
                    CLEARING_ACCOUNT, plan.charges_gross, Decimal("0"), tag
                ),
                journal_mod.JournalEntryLine(income_account, Decimal("0"), plan.charges_gross, tag),
            ]
            if not dry_run:
                desc = f"{tag}: ticket sales settled in this payout"
                eid = journal_mod.create_journal_entry(
                    conn, plan.payout_date, "OD", desc, sale_lines
                )
                for doc_id, amount, vat_date in sale_docs:
                    conn.execute(
                        "INSERT INTO entry_document_links "
                        "(entry_id, document_id, allocated_amount, vat_date) VALUES (?, ?, ?, ?)",
                        (eid, doc_id, str(amount), vat_date),
                    )
            result.entries += 1
            result.links += len(plan.charges)

        # --- 3. the refunds ---
        refund_docs: list[tuple[str, Decimal, str]] = []
        for refund in plan.refunds:
            amount = -refund.gross
            order = orders.get(refund.core or "")
            lines, warning = vat_lines_for_charge(amount, order)
            if warning:
                result.warnings.append(f"{refund.balance_transaction_id} (refund): {warning}")
            for _rate, _base, vat, grid in lines:
                result.vat_by_grid[grid] -= vat
            if not dry_run:
                doc_id = docs_mod.create_internal_document(
                    conn,
                    document_type="credit_note_sale_reversal",
                    supplier_or_customer=platform,
                    document_number=_document_number(f"{prefix}-R", refund.core, order),
                    document_date=refund.created,
                    vat_lines=[
                        docs_mod.DocumentVatLine(rate, base, vat, grid)
                        for rate, base, vat, grid in lines
                    ],
                    description=(
                        f"Remboursement — {refund.description} refunded on {refund.created} "
                        f"(Stripe {refund.balance_transaction_id}, netted in payout "
                        f"{plan.payout_id}). Mirrors the original sale's rates."
                    ),
                    source_tag=TICKET_SOURCE_TAG,
                )
                refund_docs.append((doc_id, amount, refund.created))
            result.credit_notes += 1

        if plan.refunds:
            refund_lines = [
                journal_mod.JournalEntryLine(income_account, plan.refunds_gross, Decimal("0"), tag),
                journal_mod.JournalEntryLine(
                    CLEARING_ACCOUNT, Decimal("0"), plan.refunds_gross, tag
                ),
            ]
            if not dry_run:
                desc = f"{tag}: ticket refunds netted in this payout"
                eid = journal_mod.create_journal_entry(
                    conn, plan.payout_date, "OD", desc, refund_lines
                )
                for doc_id, amount, vat_date in refund_docs:
                    conn.execute(
                        "INSERT INTO entry_document_links "
                        "(entry_id, document_id, allocated_amount, vat_date) VALUES (?, ?, ?, ?)",
                        (eid, doc_id, str(amount), vat_date),
                    )
            result.entries += 1
            result.links += len(plan.refunds)

        # --- 4. the fees: two suppliers, two reverse-charge grids ---
        fee_docs: list[tuple[str, Decimal]] = []
        for amount, supplier, grid, label in (
            (plan.stripe_fee, "Stripe Technology Europe Ltd", "88", "commissions de paiement"),
            (plan.application_fee, platform, "87", "commission de billetterie"),
        ):
            if amount <= 0:
                continue
            if not dry_run:
                doc_id = docs_mod.create_internal_document(
                    conn,
                    document_type="purchase_invoice",
                    supplier_or_customer=supplier,
                    document_number=f"{plan.payout_id}-{'STR' if grid == '88' else 'APP'}",
                    document_date=plan.fee_date,
                    vat_lines=[docs_mod.DocumentVatLine(Decimal("0"), amount, Decimal("0"), grid)],
                    description=(
                        f"{label} retenues sur le versement {plan.payout_id} du "
                        f"{plan.payout_date}. Autoliquidation (grille {grid}) — prestataire "
                        f"hors Belgique, TVA due par le preneur."
                    ),
                    source_tag="stripe-fee",
                    entity_id=_entity_id(conn, supplier),
                )
                fee_docs.append((doc_id, amount))
            result.fee_documents += 1

        if plan.total_fee > 0:
            fee_lines = [
                journal_mod.JournalEntryLine(FEE_ACCOUNT, plan.total_fee, Decimal("0"), tag),
                journal_mod.JournalEntryLine(CLEARING_ACCOUNT, Decimal("0"), plan.total_fee, tag),
            ]
            if not dry_run:
                desc = f"{tag}: processing and ticketing fees withheld"
                eid = journal_mod.create_journal_entry(
                    conn, plan.payout_date, "OD", desc, fee_lines
                )
                for doc_id, amount in fee_docs:
                    conn.execute(
                        "INSERT INTO entry_document_links "
                        "(entry_id, document_id, allocated_amount, vat_date) VALUES (?, ?, ?, ?)",
                        (eid, doc_id, str(amount), plan.fee_date),
                    )
            result.entries += 1
            result.links += len(fee_docs)

    if not dry_run:
        conn.commit()
    return result

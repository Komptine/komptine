"""Write-downs and losses by asset: shares, bonds, receivables.

The accounting result carries every write-down (réduction de valeur) and every
realised loss (moins-value) as a charge. Corporate tax treats them by the asset
they bear on:

- **Shares** (actions ou parts — financial fixed assets 280 / 282 / 284,
  investments 51): a write-down and a realised loss are never deductible (art.
  198 §1 7° CIR92), whatever the currency. They are added back as a DNA, BizTax
  code **1217**. A write-down that was added back and is later reversed is
  neutralised by **1052**, an upward adjustment of the opening reserves —
  komptine cannot prove the reversed write-down was added back, so every reversal
  on shares is a fill-sheet blocker naming 1052. The loss on the total
  liquidation of a company (partage total de l'avoir social), deductible up to
  the paid-up capital at the closing of the liquidation, is not modelled.
- **Bonds and other fixed-income securities** (52x): a write-down is never
  exempt (art. 22 §1 1° AR/CIR92 excludes « créances représentées par des
  obligations ou titres analogues »). It is a TAXED reserve, code **1020**,
  shown at the start and the end of the period like the other reserve lines;
  its change enters the taxable base. A realised loss on a bond stays
  deductible.
- **Receivables not represented by securities** (contras 409, 419, 2819, 2839,
  2859): a write-down is exempt (reserve 1101, relevé 204.3) only if art. 48
  CIR92 and art. 22 to 27 AR/CIR92 are all met, which is judged receivable by
  receivable — otherwise it is a taxed reserve (1020). Any movement on those
  contras is a fill-sheet blocker, except a write-down recorded invoice by
  invoice with the treatment the human states (:mod:`komptine.year_end`): a
  taxed one joins the 1020 reserve, an exempt one is a note.
- **Provisions** recorded at a closing date as taxed (:mod:`komptine.year_end`)
  are a taxed reserve too, code **1009**. :func:`exercise_taxed_reserve_parts`
  gives the three parts; :func:`exercise_taxed_write_downs` is their sum, the
  one figure the base reads.
- Every other non-monetary item (crypto-assets …) keeps the fill sheet's
  « à trancher » blocker — and so does every position of the register held
  under 51, where a chart may keep crypto-asset and currency trading pools
  that nothing in the register tells apart from a share holding
  (:func:`is_share_position`).

**A return filed before the rule keeps its old form** (:func:`rule_applies`,
:data:`RULE_SINCE`): none of this reaches an ISoc return filed before the rule
existed — same figures, same blockers. A return filed on or after that day was
filed with the rule and keeps it; a BNB-filed exercise whose return is not
filed gets it too.

**Additive: no movement is a strict no-op.** A company with no movement on these
accounts and no position on 280 / 282 / 284 computes exactly as before.

See ``design/biztax.md`` — « Write-downs and losses by asset ».
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from komptine.accounts import is_contra_account
from komptine.db import Connection
from komptine.exercise import load_closing
from komptine.i18n import M_

ZERO = Decimal("0")
_Q = Decimal("0.01")

#: The day these rules took effect. An exercise whose ISoc return was filed
#: before it (``annual_filings.biztax_filed_at``, its date part) was filed
#: without them and keeps the figures and blockers it was filed with; one
#: filed on or after it — or not filed — gets the rules.
RULE_SINCE = "2026-10-30"

#: Contras of the write-downs on shares (« réductions de valeur actées »),
#: six-digit sub-accounts included: 2809 / 2829 / 2849 under the financial
#: fixed assets 280 / 282 / 284, 519 under the investments 51.
SHARE_WRITE_DOWN_CONTRAS = ("2809", "2829", "2849", "519")

#: The financial fixed assets that are shares: 280 participations in
#: affiliated companies, 282 in companies linked by participating interests,
#: 284 other shares.
_FIXED_SHARE_PREFIXES = ("280", "282", "284")

#: Accounts that hold the shares themselves — the acquisition value 2800 /
#: 2820 / 2840 / 510 (their contras 28x1 and 28x9 excluded through
#: :func:`komptine.accounts.is_contra_account`; a 510 account carrying a position
#: is a trading pool, not shares). An entry crediting one disposes of shares.
SHARE_ASSET_PREFIXES = (*_FIXED_SHARE_PREFIXES, "510")

#: Loss-on-realisation accounts, sub-accounts included: 663 « Moins-values sur
#: réalisation d'actifs immobilisés » (6631 for financial fixed assets) and 652
#: « Moins-values sur réalisations d'actifs circulants » of the legal chart, and 661,
#: where an earlier chart booked the losses on fixed assets. They are read only in an
#: entry that disposes of shares, where a debit on any of them is the loss on those shares.
REALISATION_LOSS_PREFIXES = ("652", "661", "663")

#: Contras of the write-downs on bonds and fixed-income securities (52).
BOND_WRITE_DOWN_CONTRAS = ("529",)

#: Contras of the write-downs on receivables not represented by securities.
RECEIVABLE_WRITE_DOWN_CONTRAS = ("409", "419", "2819", "2839", "2859")

#: Receivable contras of the financial fixed assets, which also carry the
#: write-downs of the bonds 2812 / 2832 / 2852 (« titres à revenu fixe »).
SECURITIES_RECEIVABLE_CONTRAS = ("2819", "2839", "2859")

#: The Cadre III / DNA-report label of the 1217 row.
SHARE_DNA_LABEL = M_(
    "Write-downs and capital losses on shares (art. 198 §1 7° CIR92)",
    fr="Réductions de valeur et moins-values sur actions ou parts (art. 198 §1 7° CIR92)",
)

#: Item kinds that are a DNA (1217); a ``reversal`` is a 1052 blocker instead.
_DNA_KINDS = ("write_down", "realised_loss")


@dataclass(frozen=True)
class ShareItem:
    """One write-down, realised loss or reversal on shares in a window.

    ``kind`` is ``"write_down"`` or ``"realised_loss"`` (both a DNA, 1217) or
    ``"reversal"`` (a 1052 blocker). ``source`` says where it is: a contra
    account (``2809``), a journal entry and its loss accounts (``écriture #12
    (661)``) or a position of the register (``position #3 (651)``). ``amount``
    is positive, in euros.
    """

    kind: str
    source: str
    amount: Decimal


@dataclass(frozen=True)
class ShareLosses:
    """The share write-downs, realised losses and reversals of one window."""

    items: tuple[ShareItem, ...] = ()

    @property
    def dna(self) -> Decimal:
        """The 1217 add-back: write-downs and realised losses."""
        return sum((i.amount for i in self.items if i.kind in _DNA_KINDS), ZERO)


@dataclass(frozen=True)
class ReceivableWriteDown:
    """The movement of one receivable write-down contra over a window.

    ``charged`` is what was credited (write-downs booked, dotations);
    ``released`` what was debited (reversals, or the use of a write-down on a
    definitive loss).
    """

    account_code: str
    charged: Decimal
    released: Decimal


def rule_applies(conn: Connection, year: int, *, _cache: dict | None = None) -> bool:
    """Whether calendar ``year`` is under these rules.

    Not when ``year`` belongs to an exercise whose ISoc return was filed before
    :data:`RULE_SINCE`: that return was filed without the rules and keeps the
    figures and blockers it was filed with (exercise-aware: the member years of
    a long first exercise are filed with its end year,
    :func:`komptine.year_close.biztax_filed_calendar_years`). A return filed on or
    after that day was filed with the rules, so recomputing it without them
    would show figures it was never filed with. A BNB deposit alone does not
    stop the rules — that exercise's return is still to be filed, and must
    apply the law.
    """
    key = ("write_downs", "filed_before_rule")
    if _cache is not None and key in _cache:
        filed = _cache[key]
    else:
        from komptine.year_close import biztax_filed_calendar_years

        filed = biztax_filed_calendar_years(conn, filed_before=RULE_SINCE)
        if _cache is not None:
            _cache[key] = filed
    return year not in filed


# ---------------------------------------------------------------------------
# The position register, read once and only when a decision needs it
# ---------------------------------------------------------------------------


class _Register:
    """The non-void positions of the register, as the share rule reads them."""

    def __init__(self, conn: Connection):
        from komptine.positions import _active_positions

        positions = _active_positions(conn)
        #: Accounts carrying a position: their value is read-time, never booked.
        self.accounts = {p.account_code for p in positions}
        self.share_position_ids = {p.id for p in positions if is_share_position(p)}


def _register(conn: Connection, _cache: dict) -> _Register:
    key = ("write_downs", "register")
    if key not in _cache:
        _cache[key] = _Register(conn)
    return _cache[key]


def share_position_ids(conn: Connection) -> frozenset[int]:
    """The ids of the non-void positions that hold shares (:func:`is_share_position`)."""
    return frozenset(_Register(conn).share_position_ids)


def is_share_position(position) -> bool:
    """Whether a position of the register holds shares (actions ou parts).

    A position on 280 / 282 / 284 (not a contra) does, whatever its currency.
    A position under 51 is never read as shares: a chart may keep its
    crypto-asset and currency trading pools there, held in the register just
    as a share bought in a foreign currency would be, and nothing in the
    register tells them apart — not the currency (a crypto-asset pool reads
    as a currency until ``non_monetary_currencies`` names it), not the valuation
    rule. Such a position keeps the « à trancher » blocker, where the filer
    decides.
    """
    code = position.account_code
    return code.startswith(_FIXED_SHARE_PREFIXES) and not is_contra_account(code)


def _is_share_asset(code: str, register_of) -> bool:
    """An account holding shares at their acquisition value (not a contra).

    Under 51 only an account the register holds no position on: one that does
    is a trading pool, like the positions :func:`is_share_position` leaves out.
    """
    if not code.startswith(SHARE_ASSET_PREFIXES) or is_contra_account(code):
        return False
    if code.startswith(_FIXED_SHARE_PREFIXES):
        return True
    return code not in register_of().accounts


# ---------------------------------------------------------------------------
# Shares — BizTax 1217 and the 1052 blocker
# ---------------------------------------------------------------------------


def _share_lines(conn: Connection, _cache: dict) -> tuple:
    """Every non-OUV line, of every year, that the share rule reads.

    The lines on share contras, share accounts and loss-on-realisation
    accounts of the entries that touch a share contra or a loss account — one
    query for all the years a render replays.
    """
    key = ("write_downs", "share_lines")
    if key in _cache:
        return _cache[key]
    touched = SHARE_WRITE_DOWN_CONTRAS + REALISATION_LOSS_PREFIXES
    read = SHARE_WRITE_DOWN_CONTRAS + SHARE_ASSET_PREFIXES + REALISATION_LOSS_PREFIXES
    rows = conn.execute(
        "SELECT je.id AS entry_id, je.entry_date AS entry_date, jel.id AS line_id, "
        "jel.account_code AS code, jel.debit, jel.credit, "
        "(jel.original_currency IS NULL OR jel.original_currency = 'EUR') AS is_eur "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.journal_code != 'OUV' "
        "AND jel.entry_id IN (SELECT entry_id FROM journal_entry_lines WHERE "
        + " OR ".join("account_code LIKE ?" for _ in touched)
        + ") AND ("
        + " OR ".join("jel.account_code LIKE ?" for _ in read)
        + ") ORDER BY je.id, jel.id",
        (*(f"{p}%" for p in touched), *(f"{p}%" for p in read)),
    ).fetchall()
    lines = tuple(
        (
            r["entry_id"],
            r["entry_date"],
            r["line_id"],
            r["code"],
            Decimal(str(r["debit"] or "0")),
            Decimal(str(r["credit"] or "0")),
            bool(r["is_eur"]),
        )
        for r in rows
    )
    _cache[key] = lines
    return lines


def share_losses(conn: Connection, from_date: str, to_date: str, *, _cache: dict) -> ShareLosses:
    """The write-downs, realised losses and reversals on shares inside a window.

    **Booked.** A contra 2809 / 2829 / 2849 / 519 (sub-accounts included) that
    carries no position: its net credit over the window is a write-down
    (1217), its net debit a reversal (1052 blocker). A debit on the contra in
    an entry that credits the shares themselves is not a reversal: the
    write-down leaves the books with the shares it reduced. An entry that
    credits a share account (280 / 282 / 284 / 510, contras excluded, and a
    510 account the register holds a position on) is a disposal, and its net
    debit on a loss-on-realisation account (652, 661) is a realised loss
    (1217). EUR lines are read as booked; a non-EUR loss line takes its EUR
    anchor from the position register (full financial year only, like the P&L).

    **Read-time** (a full financial year only — the P&L carries the register's
    atoms for whole years): a position on 280 / 282 / 284
    (:func:`is_share_position`) with an impairment on 651 (1217), a reversal
    on 7562 (1052 blocker) or a realisation loss on 652 (1217).

    Whether the rule applies (:func:`rule_applies`) is the caller's question.
    """
    from komptine.positions import (
        IMPAIRMENT_EXPENSE_ACCOUNT,
        IMPAIRMENT_REVERSAL_ACCOUNT,
        REALIZATION_LOSS_ACCOUNT,
    )

    closing = load_closing(conn)
    full_year = (from_date, to_date) == closing.bounds(closing.year_of(to_date))

    def register_of() -> _Register:
        return _register(conn, _cache)

    details: tuple | None = None

    def details_of() -> tuple:
        nonlocal details
        if details is None:
            from komptine.reports import _position_pnl_details_cached

            details = _position_pnl_details_cached(conn, from_date, to_date, _cache)
        return details

    by_entry: dict[int, list[tuple]] = {}
    for line in _share_lines(conn, _cache):
        if from_date <= line[1] <= to_date:
            by_entry.setdefault(line[0], []).append(line)

    items: list[ShareItem] = []
    contra_net: dict[str, Decimal] = {}
    for entry_id, lines in by_entry.items():
        disposal = any(
            credit > debit and _is_share_asset(code, register_of)
            for _, _, _, code, debit, credit, _ in lines
        )
        entry_contra: dict[str, Decimal] = {}
        loss = ZERO
        loss_accounts: set[str] = set()
        for _, _, line_id, code, debit, credit, is_eur in lines:
            if code.startswith(SHARE_WRITE_DOWN_CONTRAS):
                if is_eur:
                    entry_contra[code] = entry_contra.get(code, ZERO) + credit - debit
            elif disposal and code.startswith(REALISATION_LOSS_PREFIXES):
                if is_eur:
                    loss += debit - credit
                else:
                    # A non-EUR line is in the result only through its EUR
                    # anchor, for a full calendar year: no anchor, nothing of
                    # it reached the result, so nothing is added back.
                    anchor = None
                    if full_year:
                        anchor = next(
                            (
                                d
                                for d in details_of()
                                if d.source == "anchor" and d.line_id == line_id
                            ),
                            None,
                        )
                    if anchor is None:
                        continue
                    loss += anchor.natural_amount
                loss_accounts.add(code)
        for code, net in entry_contra.items():
            if net < ZERO and disposal:
                continue
            contra_net[code] = contra_net.get(code, ZERO) + net
        if disposal and loss > ZERO:
            items.append(
                ShareItem(
                    "realised_loss",
                    M_(
                        "entry #{entry_id} ({accounts})",
                        fr="écriture #{entry_id} ({accounts})",
                        entry_id=entry_id,
                        accounts=", ".join(sorted(loss_accounts)),
                    ),
                    loss.quantize(_Q),
                )
            )

    for code in sorted(contra_net):
        net = contra_net[code].quantize(_Q)
        if net == ZERO or code in register_of().accounts:
            continue
        items.append(ShareItem("write_down" if net > ZERO else "reversal", code, abs(net)))

    # The register's atoms are already memoised by the P&L of the same year;
    # the positions are read only when one of them could be on shares.
    candidates = (
        [
            d
            for d in details_of()
            if d.position_id is not None and d.source in ("impairment", "realization")
        ]
        if full_year
        else []
    )
    if candidates:
        share_ids = register_of().share_position_ids
        per_position: dict[tuple[str, int, str], Decimal] = {}
        for d in candidates:
            if d.position_id not in share_ids:
                continue
            if d.source == "impairment" and d.account_code == IMPAIRMENT_EXPENSE_ACCOUNT:
                kind = "write_down"
            elif d.source == "impairment" and d.account_code == IMPAIRMENT_REVERSAL_ACCOUNT:
                kind = "reversal"
            elif d.source == "realization" and d.account_code == REALIZATION_LOSS_ACCOUNT:
                kind = "realised_loss"
            else:
                continue
            key = (kind, d.position_id, d.account_code)
            per_position[key] = per_position.get(key, ZERO) + d.natural_amount
        for (kind, position_id, account), amount in sorted(
            per_position.items(), key=lambda kv: (kv[0][1], kv[0][2])
        ):
            if amount != ZERO:
                items.append(
                    ShareItem(
                        kind,
                        M_(
                            "position #{position_id} ({account})",
                            position_id=position_id,
                            account=account,
                        ),
                        amount.quantize(_Q),
                    )
                )

    return ShareLosses(tuple(items))


# ---------------------------------------------------------------------------
# Bonds — the taxed reserve 1020
# ---------------------------------------------------------------------------


def _bond_lines(conn: Connection, _cache: dict) -> tuple:
    """Every EUR line on the bond write-down contras (529), OUV included."""
    key = ("write_downs", "bond_lines")
    if key in _cache:
        return _cache[key]
    rows = conn.execute(
        "SELECT jel.account_code AS code, je.entry_date AS entry_date, "
        "je.journal_code AS journal_code, jel.debit, jel.credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE (" + " OR ".join("jel.account_code LIKE ?" for _ in BOND_WRITE_DOWN_CONTRAS) + ") "
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR')",
        tuple(f"{p}%" for p in BOND_WRITE_DOWN_CONTRAS),
    ).fetchall()
    lines = tuple(
        (
            r["code"],
            r["entry_date"],
            r["journal_code"],
            Decimal(str(r["debit"] or "0")),
            Decimal(str(r["credit"] or "0")),
        )
        for r in rows
    )
    _cache[key] = lines
    return lines


def bond_write_down_reserve(conn: Connection, as_of: str, *, _cache: dict) -> Decimal:
    """The taxed reserve 1020 at ``as_of``: the credit balance of the bond write-downs.

    The 529 contras that carry no position (a position's value is read-time,
    never booked), with the convention of :func:`komptine.biztax._booked_balance`:
    the OUV opening always, every other movement dated on or before ``as_of``.
    """
    lines = _bond_lines(conn, _cache)
    if not lines:
        return ZERO.quantize(_Q)
    position_accounts = _register(conn, _cache).accounts
    balance = ZERO
    for code, entry_date, journal_code, debit, credit in lines:
        if code in position_accounts:
            continue
        if journal_code == "OUV" or entry_date <= as_of:
            balance += credit - debit
    return balance.quantize(_Q)


def exercise_taxed_write_downs(
    conn: Connection,
    year: int,
    exercise_years: tuple[int, ...],
    end_date: str,
    *,
    _cache: dict,
) -> tuple[Decimal, Decimal]:
    """The taxed reserve of the exercise ending in ``year``: (start, end) of the period.

    Return codes 1020 (write-downs) and 1009 (provisions) together; what it is
    made of is :func:`exercise_taxed_reserve_parts`.
    Start = the reserve the day before the exercise's first year, end = at
    ``end_date`` (an open-year estimate truncates it). Both zero for an
    exercise whose return was filed before the rule (:func:`rule_applies`). The change enters the
    taxable base: an increase is a write-down the result deducted and the law
    does not, a decrease a reversal or a disposal the result taxed.
    """
    parts = exercise_taxed_reserve_parts(conn, year, exercise_years, end_date, _cache=_cache)
    start = sum((s for s, _ in parts.values()), ZERO).quantize(_Q)
    end = sum((e for _, e in parts.values()), ZERO).quantize(_Q)
    return start, end


def exercise_taxed_reserve_parts(
    conn: Connection,
    year: int,
    exercise_years: tuple[int, ...],
    end_date: str,
    *,
    _cache: dict,
) -> dict[str, tuple[Decimal, Decimal]]:
    """What the taxed reserve of :func:`exercise_taxed_write_downs` is made of.

    ``bonds``: the write-downs booked on bonds (529). ``receivables``: the
    write-downs on customer invoices recorded as taxed. ``provisions``: the
    provisions recorded as taxed (return code 1009; the two others are 1020).
    Each a (start, end) pair; all zero for an exercise whose return was filed
    before the rule. The two recorded parts are zero without a recorded answer
    (``komptine.year_end``), so such books compute as before.
    """
    zero = (ZERO.quantize(_Q), ZERO.quantize(_Q))
    if not rule_applies(conn, year, _cache=_cache):
        return {"bonds": zero, "receivables": zero, "provisions": zero}
    eve = load_closing(conn).end(exercise_years[0] - 1)
    return {
        "bonds": (
            bond_write_down_reserve(conn, eve, _cache=_cache),
            bond_write_down_reserve(conn, end_date, _cache=_cache),
        ),
        "receivables": (
            _recorded_taxed(conn, eve, _cache, opening=True)[0],
            _recorded_taxed(conn, end_date, _cache)[0],
        ),
        "provisions": (
            _recorded_taxed(conn, eve, _cache, opening=True)[1],
            _recorded_taxed(conn, end_date, _cache)[1],
        ),
    }


def _recorded_taxed(
    conn: Connection, as_of: str, _cache: dict, *, opening: bool = False
) -> tuple[Decimal, Decimal]:
    """(write-downs on customer invoices, provisions) recorded as taxed, on ``as_of``.

    ``opening``: the day is read as the start of an exercise, where the first
    provisions answer states what the books opened with; read as the end of the
    exercise before, the same day has no record (``year_end.provisions_at``).
    """
    key = ("write_downs", "recorded_taxed", as_of, opening)
    if key not in _cache:
        from komptine import year_end

        _cache[key] = (
            year_end.taxed_receivable_write_downs(conn, as_of),
            year_end.taxed_provisions(conn, as_of, opening=opening),
        )
    return _cache[key]


# ---------------------------------------------------------------------------
# Receivables — the art. 48 blocker
# ---------------------------------------------------------------------------


def receivable_write_downs(
    conn: Connection,
    from_date: str,
    to_date: str,
    *,
    exclude_entries: frozenset[int] = frozenset(),
) -> tuple[ReceivableWriteDown, ...]:
    """Movements on the receivable write-down contras inside a window.

    409, 419, 2819, 2839, 2859 and their sub-accounts; EUR lines, OUV
    excluded. One row per account that moved. ``exclude_entries`` leaves out
    the entries booked from a recorded decision, whose tax treatment is known.
    """
    rows = conn.execute(
        "SELECT jel.account_code AS code, jel.debit, jel.credit, je.id AS entry_id "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        "WHERE je.journal_code != 'OUV' AND je.entry_date >= ? AND je.entry_date <= ? "
        "AND (jel.original_currency IS NULL OR jel.original_currency = 'EUR') AND ("
        + " OR ".join("jel.account_code LIKE ?" for _ in RECEIVABLE_WRITE_DOWN_CONTRAS)
        + ")",
        (from_date, to_date, *(f"{p}%" for p in RECEIVABLE_WRITE_DOWN_CONTRAS)),
    ).fetchall()
    charged: dict[str, Decimal] = {}
    released: dict[str, Decimal] = {}
    for r in rows:
        if r["entry_id"] in exclude_entries:
            continue
        code = r["code"]
        charged[code] = charged.get(code, ZERO) + Decimal(str(r["credit"] or "0"))
        released[code] = released.get(code, ZERO) + Decimal(str(r["debit"] or "0"))
    return tuple(
        ReceivableWriteDown(code, charged[code].quantize(_Q), released[code].quantize(_Q))
        for code in sorted(charged)
        if charged[code] or released[code]
    )

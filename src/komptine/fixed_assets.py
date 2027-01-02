"""Fixed-asset register and linear depreciation.

The register is the single source of truth for the depreciation *schedule*.
Depreciation need not be posted as a journal entry — class 630x
(dotations aux amortissements) on the P&L and 2x9 (amortissements actés) on
the balance sheet are injected as synthetic rows in :mod:`komptine.reports`.
A company may instead book the year-end dotation as a manual
63x OD for GL/SAF-T completeness, so the synthetic injection is
**shortfall-aware**: reports only top up whatever the journal does not carry
yet (:func:`depreciation_shortfall_by_account` for the P&L, and the same
amounts on the B/S, :func:`accumulated_by_account`).  Register-only books
(no ODs booked) get the full injection; fully
booked ODs inject nothing; a partial booking injects only the difference.
Over-booking never injects negatives — the "Fixed-asset depreciation booked"
audit check surfaces such mismatches instead.

**Display = export.** The same shortfall is materialised as synthetic
``AMO`` ledger/journal atoms via :func:`derived_depreciation_atoms` and
threaded through :func:`komptine.reports.account_ledger`, the trial balance,
the ledger index, the journal page and every xlsx export that reads those
paths — never only as a webapp-only side panel, which would leave the
ledger export short of the P&L figure.
"""

from __future__ import annotations

import csv
import logging
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import date as _date
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING

from komptine.accounts import contra_account_sql, is_contra_account
from komptine.company import require_corporate
from komptine.db import Connection, OperationalError, Row, sql_money_sum
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import CALENDAR, Closing, load_closing
from komptine.i18n import M_
from komptine.locked_years import FILED_PROVISION_WAY_OUT, holds

if TYPE_CHECKING:
    from komptine.vat import VatOverrides

logger = logging.getLogger("komptine.fixed_assets")

# Valid values for ``deduction_category`` (Cadre VI investment deduction).
# "none" = asset is EXCLUDED from the investment deduction entirely (e.g.
# passenger cars — art. 75, 5° CIR92 — or buildings let to third parties);
# NULL/None = unclassified. The ordinary rate is provisional until classification for filing.
DEDUCTION_CATEGORIES = ("standard", "digital", "energy", "patent", "none")


def _validate_deduction_category(value: str | None) -> None:
    if value is not None and value not in DEDUCTION_CATEGORIES:
        raise ValidationError(
            f"deduction_category must be one of {sorted(DEDUCTION_CATEGORIES)!r} or null"
        )


@dataclass(frozen=True)
class FixedAsset:
    """A capitalised fixed asset with its depreciation schedule metadata."""

    id: int
    label: str
    asset_account: str
    depreciation_account: str
    accumulated_account: str
    acquisition_date: str
    acquisition_cost: Decimal
    useful_life_years: int
    method: str
    residual_value: Decimal
    prior_accumulated_depreciation: Decimal
    prior_accumulated_through_year: int
    depreciation_rate: Decimal | None
    is_depreciable: bool
    document_id: str | None
    disposal_date: str | None
    notes: str | None
    is_void: bool
    bank_transaction_id: int | None
    deduction_category: str | None
    deduction_attestation: str | None = None
    recoverable_vat_override: Decimal | None = None
    recoverable_vat: Decimal = Decimal("0")
    #: The registered vehicle this asset IS, or None when it is
    #: not a car. Its depreciation is then capped at that vehicle's art. 66
    #: CIR92 rate (BizTax 1205) — see :func:`komptine.vehicles.set_asset_vehicle`.
    vehicle_id: str | None = None
    #: Whole annuities instead of the pro rata shares: one in the year of acquisition,
    #: none in the year of disposal. A sole proprietor's choice, refused in a company's
    #: books (art. 196 §2 CIR92). Written at registration, then by
    #: :func:`set_full_first_year` alone.
    full_first_year: bool = False
    #: The company's closing date, set when the register is read: every « year » of the
    #: schedule is an exercise, named after the year it closes in.
    closing: Closing = CALENDAR

    @property
    def net_acquisition_cost(self) -> Decimal:
        return self.acquisition_cost - self.recoverable_vat

    @property
    def first_annuity(self) -> str | None:
        """``full`` or ``pro rata``; None when the asset has no first annuity in these
        books (it does not depreciate, or it was carried over with its depreciation)."""
        if not self.is_depreciable or self.prior_accumulated_through_year > 0:
            return None
        return "full" if self.full_first_year else "pro rata"


@dataclass(frozen=True)
class DepreciationScheduleRow:
    """One year of the straight-line depreciation schedule for an asset."""

    year: int
    annual_depreciation: Decimal
    accumulated: Decimal
    net_book_value: Decimal


@dataclass(frozen=True)
class DepreciationPeriod:
    """Depreciation expense for one asset over a given date range."""

    asset_id: int
    label: str
    depreciation_account: str
    accumulated_account: str
    expense: Decimal


def _override_from_row(row: Row) -> Decimal | None:
    """Read ``recoverable_vat_override``, tolerating a pre-migration-118 row."""
    try:
        raw = row["recoverable_vat_override"]
    except (KeyError, IndexError):
        return None
    return Decimal(str(raw)) if raw is not None else None


# ---------------------------------------------------------------------------
# Art. 75, 3° CIR92 — cession of use
# ---------------------------------------------------------------------------

#: Valid ``fixed_asset_deduction_verdicts.verdict`` values.
DEDUCTION_VERDICTS = frozenset({"ok", "partiel", "exclu", "a_verifier"})

#: Verdict assumed for an asset with no row: never assessed, retained in full.
#: Zero rows therefore leave every asset retained in full.
_UNASSESSED = "unassessed"


@dataclass(frozen=True)
class DeductionVerdict:
    """One asset's art. 75, 3° assessment.

    ``kept_fraction`` is the share of the investment value that still opens the
    deduction: 1 when the company keeps the use, 0 when it is wholly ceded, and
    anything between for a mixed asset (e.g. a building partly used as an
    office and partly let). The deduction is ``net cost × rate × kept_fraction``.
    """

    asset_id: int
    verdict: str
    kept_fraction: Decimal
    occupant: str | None
    occupant_type: str | None
    basis: str
    username: str
    updated_at: str | None = None


def _validate_verdict(verdict: str, kept_fraction: Decimal) -> None:
    if verdict not in DEDUCTION_VERDICTS:
        raise ValidationError(
            f"verdict must be one of {sorted(DEDUCTION_VERDICTS)!r}, got {verdict!r}"
        )
    if kept_fraction < Decimal("0") or kept_fraction > Decimal("1"):
        raise ValidationError(f"kept_fraction must be in [0, 1], got {kept_fraction}")
    # The verdict and the fraction must tell the same story — a row reading
    # "exclu" while keeping 100 % is the kind of contradiction that survives
    # for years because every reader trusts the word and not the number.
    if verdict == "ok" and kept_fraction != Decimal("1"):
        raise ValidationError("verdict 'ok' keeps the whole asset — kept_fraction must be 1")
    if verdict == "exclu" and kept_fraction != Decimal("0"):
        raise ValidationError("verdict 'exclu' keeps nothing — kept_fraction must be 0")
    if verdict == "partiel" and not (Decimal("0") < kept_fraction < Decimal("1")):
        raise ValidationError(
            "verdict 'partiel' is a mixed asset — kept_fraction must be strictly between 0 and 1"
        )


def load_deduction_verdicts(conn: Connection) -> dict[int, DeductionVerdict]:
    """All art. 75, 3° verdicts, keyed by asset id.

    Empty when none are recorded — or when the table is absent (a hand-built
    test schema), in which case every asset retains in full.
    Mirrors ``vat.load_vat_deductibility_overrides``.
    """
    try:
        rows = conn.execute(
            "SELECT asset_id, verdict, kept_fraction, occupant, occupant_type, "
            "basis, username, updated_at FROM fixed_asset_deduction_verdicts"
        ).fetchall()
    except OperationalError:
        return {}
    return {
        row["asset_id"]: DeductionVerdict(
            asset_id=row["asset_id"],
            verdict=row["verdict"],
            kept_fraction=Decimal(str(row["kept_fraction"])),
            occupant=row["occupant"],
            occupant_type=row["occupant_type"],
            basis=row["basis"],
            username=row["username"],
            updated_at=row["updated_at"],
        )
        for row in rows
    }


def get_deduction_verdict(conn: Connection, asset_id: int) -> DeductionVerdict | None:
    return load_deduction_verdicts(conn).get(asset_id)


@holds("Changing what this asset gives in tax", filed_way_out=FILED_PROVISION_WAY_OUT)
def set_deduction_verdict(
    conn: Connection,
    asset_id: int,
    *,
    verdict: str,
    kept_fraction: Decimal | str,
    basis: str,
    username: str,
    occupant: str | None = None,
    occupant_type: str | None = None,
) -> None:
    """Record (or replace) an asset's art. 75, 3° verdict.

    ``basis`` and ``username`` are mandatory and audited. Like
    ``deduction_category``, the verdict is non-financial metadata — it touches
    no balance, depreciation charge or snapshot, only the read-time Cadre VI —
    so it is NOT gated by the closed-year guard: a réclamation reassesses
    filed-year assets, which is the whole point of recording it.
    """
    from komptine.audit import log_audit

    require_corporate(conn)
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")
    ground = str(basis).strip()
    if not ground:
        raise ValidationError(
            "an art. 75, 3° verdict requires a basis — an exclusion or a retention "
            "rests on the facts of the asset's use"
        )
    who = str(username).strip()
    if not who:
        raise ValidationError("set_deduction_verdict requires a username")
    kept = Decimal(str(kept_fraction))
    _validate_verdict(verdict, kept)

    previous = get_deduction_verdict(conn, asset_id)
    conn.execute(
        "INSERT INTO fixed_asset_deduction_verdicts "
        "(asset_id, verdict, kept_fraction, occupant, occupant_type, basis, "
        " username, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now')) "
        "ON CONFLICT (asset_id) DO UPDATE SET verdict = excluded.verdict, "
        "kept_fraction = excluded.kept_fraction, occupant = excluded.occupant, "
        "occupant_type = excluded.occupant_type, basis = excluded.basis, "
        "username = excluded.username, updated_at = excluded.updated_at",
        (asset_id, verdict, str(kept), occupant, occupant_type, ground, who),
    )
    log_audit(
        conn,
        who,
        "update",
        "fixed_asset_deduction_verdict",
        asset_id,
        {
            "verdict": {
                "old": previous.verdict if previous else _UNASSESSED,
                "new": verdict,
            },
            "kept_fraction": {
                "old": str(previous.kept_fraction) if previous else "1",
                "new": str(kept),
            },
            "basis": {"old": previous.basis if previous else None, "new": ground},
        },
    )
    conn.commit()


@holds("Changing what this asset gives in tax", filed_way_out=FILED_PROVISION_WAY_OUT)
def clear_deduction_verdict(conn: Connection, asset_id: int, *, username: str, reason: str) -> None:
    """Drop an asset's verdict, returning it to "never assessed" (retained in full)."""
    from komptine.audit import log_audit

    require_corporate(conn)
    previous = get_deduction_verdict(conn, asset_id)
    if previous is None:
        raise ValidationError(f"Asset {asset_id} has no art. 75, 3° verdict to clear")
    ground = str(reason).strip()
    if not ground:
        raise ValidationError("clearing an art. 75, 3° verdict requires a reason")
    who = str(username).strip()
    if not who:
        raise ValidationError("clearing an art. 75, 3° verdict requires a username")
    conn.execute("DELETE FROM fixed_asset_deduction_verdicts WHERE asset_id = ?", (asset_id,))
    log_audit(
        conn,
        who,
        "delete",
        "fixed_asset_deduction_verdict",
        asset_id,
        {"verdict": {"old": previous.verdict, "new": _UNASSESSED}, "reason": {"new": ground}},
    )
    conn.commit()


@holds("Changing what this asset gives in tax", filed_way_out=FILED_PROVISION_WAY_OUT)
def set_deduction_category(
    conn: Connection,
    asset_id: int,
    category: str | None,
    *,
    username: str,
    reason: str,
    _commit: bool = True,
) -> None:
    """Reclassify an asset for Cadre VI, recording who decided it and why.

    The same non-financial metadata ``update_asset`` accepts (editable on a
    closed-year asset: it moves only the read-time Cadre VI and the 275U), but
    a reclassification is a position taken on a tax return. ``none`` for a
    capitalised repair — maintenance is no asset « acquise ou constituée à
    l'état neuf » (art. 68 CIR92) — is such a position, so the reason and the
    username are mandatory and the old → new change is audited.
    """
    from komptine.audit import log_audit

    require_corporate(conn)
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")
    _validate_deduction_category(category)
    ground = str(reason).strip()
    if not ground:
        raise ValidationError("a Cadre VI reclassification requires a reason")
    who = str(username).strip()
    if not who:
        raise ValidationError("set_deduction_category requires a username")
    conn.execute(
        "UPDATE fixed_assets SET deduction_category = ? WHERE id = ?", (category, asset_id)
    )
    log_audit(
        conn,
        who,
        "update",
        "fixed_asset",
        asset_id,
        {
            "deduction_category": {"old": asset.deduction_category, "new": category},
            "reason": {"new": ground},
        },
    )
    if _commit:
        conn.commit()


@holds("Changing what this asset gives in tax", filed_way_out=FILED_PROVISION_WAY_OUT)
def set_deduction_attestation(
    conn: Connection,
    asset_id: int,
    attestation: str | None,
    *,
    username: str,
    reason: str,
    _commit: bool = True,
) -> None:
    """Record or withdraw the regional attestation behind the enhanced Cadre VI rate.

    A corrective overlay: an empty attestation moves an energy asset to the
    ordinary 275U column (art. 69 CIR92; see ``design/biztax.md``). Setting or
    clearing it is a position taken on the tax return, so ``username`` and
    ``reason`` are mandatory and the old → new change is audited. Like
    the category, it is editable on a closed-year asset.
    """
    from komptine.audit import log_audit, require_audit_identity

    require_corporate(conn)
    username, reason = require_audit_identity(
        "set_deduction_attestation", username=username, reason=reason
    )
    if attestation is not None and not isinstance(attestation, str):
        raise ValidationError("deduction_attestation must be text or null")
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")
    value = (attestation or "").strip() or None
    conn.execute(
        "UPDATE fixed_assets SET deduction_attestation = ? WHERE id = ?", (value, asset_id)
    )
    log_audit(
        conn,
        username,
        "update",
        "fixed_asset",
        asset_id,
        {
            "deduction_attestation": {"old": asset.deduction_attestation, "new": value},
            "reason": {"new": reason},
        },
    )
    if _commit:
        conn.commit()


@dataclass(frozen=True)
class DisposalProceeds:
    """The price one disposed asset fetched, excluding VAT, and its evidence."""

    asset_id: int
    proceeds: Decimal
    basis: str
    username: str


def load_disposal_proceeds(conn: Connection) -> dict[int, DisposalProceeds]:
    """Every recorded disposal price, keyed by asset id.

    Empty when none is recorded — or when the table is absent (a hand-built
    test schema): no disposal result is then limited.
    """
    try:
        rows = conn.execute(
            "SELECT asset_id, proceeds, basis, username FROM fixed_asset_disposal_proceeds"
        ).fetchall()
    except OperationalError:
        return {}
    return {
        row["asset_id"]: DisposalProceeds(
            asset_id=row["asset_id"],
            proceeds=Decimal(str(row["proceeds"])),
            basis=row["basis"],
            username=row["username"],
        )
        for row in rows
    }


@holds("Changing what this asset gives in tax", filed_way_out=FILED_PROVISION_WAY_OUT)
def set_disposal_proceeds(
    conn: Connection,
    asset_id: int,
    proceeds: Decimal | str,
    *,
    basis: str,
    username: str,
) -> None:
    """Record (or replace) the price a disposed asset fetched, excluding VAT.

    A disposal entry books the result of everything it sells on one line, so
    one car's loss or gain — which art. 66 §1 CIR92 limits — needs its own
    price. ``basis`` names the evidence (the deed, the invoice, the decision
    splitting one price between several assets) and is audited with the
    username. Not gated by the closed-year guard: the figure moves only the
    read-time DNA, like the art. 75 verdicts.
    """
    from komptine.audit import log_audit

    require_corporate(conn)
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")
    if not asset.disposal_date:
        raise ValidationError(
            f"Asset {asset_id} has no disposal date — record the disposal before its price"
        )
    try:
        amount = Decimal(str(proceeds)).quantize(Decimal("0.01"))
    except InvalidOperation as exc:
        raise ValidationError(f"disposal proceeds: bad amount {proceeds!r}") from exc
    if amount < Decimal("0"):
        raise ValidationError(f"disposal proceeds cannot be negative, got {amount}")
    ground = str(basis).strip()
    if not ground:
        raise ValidationError("a disposal price requires a basis naming its evidence")
    who = str(username).strip()
    if not who:
        raise ValidationError("set_disposal_proceeds requires a username")

    previous = load_disposal_proceeds(conn).get(asset_id)
    conn.execute(
        "INSERT INTO fixed_asset_disposal_proceeds (asset_id, proceeds, basis, username, "
        "updated_at) VALUES (?, ?, ?, ?, datetime('now')) "
        "ON CONFLICT (asset_id) DO UPDATE SET proceeds = excluded.proceeds, "
        "basis = excluded.basis, username = excluded.username, "
        "updated_at = excluded.updated_at",
        (asset_id, str(amount), ground, who),
    )
    log_audit(
        conn,
        who,
        "update",
        "fixed_asset_disposal_proceeds",
        asset_id,
        {
            "proceeds": {"old": str(previous.proceeds) if previous else None, "new": str(amount)},
            "basis": {"old": previous.basis if previous else None, "new": ground},
        },
    )
    conn.commit()


def _opt(row: Row, column: str) -> str | None:
    """Read an optional column, tolerating a database that predates its migration."""
    try:
        return row[column]
    except (KeyError, IndexError):
        return None


def _row_to_asset(row: Row, closing: Closing) -> FixedAsset:
    return FixedAsset(
        id=row["id"],
        label=row["label"],
        asset_account=row["asset_account"],
        depreciation_account=row["depreciation_account"],
        accumulated_account=row["accumulated_account"],
        acquisition_date=row["acquisition_date"],
        acquisition_cost=Decimal(str(row["acquisition_cost"])),
        useful_life_years=row["useful_life_years"],
        method=row["method"],
        residual_value=Decimal(str(row["residual_value"])),
        prior_accumulated_depreciation=Decimal(str(row["prior_accumulated_depreciation"])),
        prior_accumulated_through_year=row["prior_accumulated_through_year"],
        depreciation_rate=(
            Decimal(str(row["depreciation_rate"])) if row["depreciation_rate"] is not None else None
        ),
        is_depreciable=bool(row["is_depreciable"]),
        document_id=row["document_id"],
        disposal_date=row["disposal_date"],
        notes=row["notes"],
        is_void=bool(row["is_void"]),
        bank_transaction_id=row["bank_transaction_id"],
        deduction_category=row["deduction_category"],
        deduction_attestation=_opt(row, "deduction_attestation"),
        recoverable_vat_override=_override_from_row(row),
        vehicle_id=_opt(row, "vehicle_id"),
        full_first_year=bool(_opt(row, "full_first_year")),
        closing=closing,
    )


def _allocated_document_vat(
    conn: Connection,
    bank_transaction_ids: Collection[int],
) -> list[tuple[int, str, str, Decimal]]:
    """``(bank tx id, document id, recognition date, VAT)`` for each allocated VAT line.

    The VAT is scaled to the allocated share of the document. Only Belgian-rate
    VAT with a valid (non-NULL, non-TAX/OTHER/WRITEOFF) grid code, a non-zero
    amount, and a VAT-deductible recognition date under the company's
    :func:`komptine.vat.load_company_vat_policy` (``d.document_date`` for direct
    allocations, ``je.entry_date`` for implied-VAT targets — identical to
    ``journal._vat_expansion_atoms``) is recoverable; everything else is dropped.
    """
    from komptine.vat import NON_VAT_GRIDS, load_company_vat_policy

    if not bank_transaction_ids:
        return []

    policy = load_company_vat_policy(conn)
    ids = list(bank_transaction_ids)
    placeholders = ",".join("?" * len(ids))

    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT a.bank_transaction_id, a.document_id, "
            "dvl.vat_amount, dvl.vat_grid_code, "
            "d.amount_incl_vat, a.allocated_amount, d.document_date AS recognition_date "
            "FROM allocations a "
            "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
            "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
            f"WHERE a.bank_transaction_id IN ({placeholders})",
            ids,
        ).fetchall()
    ]

    # Check implied VAT for IDs that had no direct allocations
    direct_ids = {r["bank_transaction_id"] for r in rows}
    missing_ids = [i for i in ids if i not in direct_ids]
    if missing_ids:
        imp_ph = ",".join("?" * len(missing_ids))
        implied_rows = conn.execute(
            "SELECT iv.bank_transaction_id, iv.source_bank_transaction_id, "
            "COALESCE(je.entry_date, bt.tx_date) AS recognition_date "
            "FROM bank_transaction_implied_vat iv "
            "LEFT JOIN journal_entries je ON je.bank_transaction_id = iv.bank_transaction_id "
            "LEFT JOIN bank_transactions bt ON bt.id = iv.bank_transaction_id "
            f"WHERE iv.bank_transaction_id IN ({imp_ph})",
            missing_ids,
        ).fetchall()
        if implied_rows:
            source_map = {
                r["bank_transaction_id"]: r["source_bank_transaction_id"] for r in implied_rows
            }
            rec_map = {r["bank_transaction_id"]: r["recognition_date"] for r in implied_rows}
            src_ids = list(source_map.values())
            src_ph = ",".join("?" * len(src_ids))
            imp_vat_rows = conn.execute(
                "SELECT a.bank_transaction_id, a.document_id, "
                "dvl.vat_amount, dvl.vat_grid_code, "
                "d.amount_incl_vat, a.allocated_amount "
                "FROM allocations a "
                "JOIN documents d ON d.id = a.document_id "
                "AND d.is_void = 0 "
                "JOIN document_vat_lines dvl "
                "ON dvl.document_id = d.id "
                f"WHERE a.bank_transaction_id IN ({src_ph})",
                src_ids,
            ).fetchall()
            reverse_map = {v: k for k, v in source_map.items()}
            for r in imp_vat_rows:
                target_id = reverse_map.get(r["bank_transaction_id"])
                if target_id is not None:
                    rows.append(
                        {
                            "bank_transaction_id": target_id,
                            "document_id": r["document_id"],
                            "vat_amount": r["vat_amount"],
                            "vat_grid_code": r["vat_grid_code"],
                            "amount_incl_vat": r["amount_incl_vat"],
                            "allocated_amount": r["allocated_amount"],
                            "recognition_date": rec_map.get(target_id),
                        }
                    )

    lines: list[tuple[int, str, str, Decimal]] = []
    for r in rows:
        if not policy.deductible_on(r["recognition_date"]):
            continue
        grid = r["vat_grid_code"]
        vat_amt = Decimal(str(r["vat_amount"]))
        if grid is None or grid in NON_VAT_GRIDS or vat_amt == Decimal("0"):
            continue
        doc_abs = abs(Decimal(str(r["amount_incl_vat"])))
        alloc_abs = abs(Decimal(str(r["allocated_amount"])))
        proportion = alloc_abs / doc_abs if doc_abs else Decimal("1")
        scaled_vat = (vat_amt * proportion).quantize(Decimal("0.01"))
        lines.append(
            (r["bank_transaction_id"], r["document_id"], r["recognition_date"], scaled_vat)
        )
    return lines


def recoverable_vat_for_transactions(
    conn: Connection,
    bank_transaction_ids: Collection[int],
) -> dict[int, Decimal]:
    """Recoverable VAT per bank transaction, traced through allocations.

    Returns {bank_transaction_id: total_recoverable_vat}.
    Only Belgian-rate VAT with valid (non-NULL, non-TAX/OTHER/WRITEOFF)
    grid codes and non-zero vat_amount is considered recoverable.
    """
    result: dict[int, Decimal] = {}
    for bt_id, _doc_id, _day, vat in _allocated_document_vat(conn, bank_transaction_ids):
        result[bt_id] = result.get(bt_id, Decimal("0")) + vat
    return result


def recoverable_vat_by_split_line(
    conn: Connection,
    bank_transaction_ids: Collection[int],
) -> dict[int, dict[str, Decimal]]:
    """Recoverable VAT per account, for bookings SPLIT over several lines.

    ``{bank transaction id: {account code: recoverable VAT}}``, and only for the
    transactions whose entry books its counterpart to more than one account —
    an unsplit booking's whole VAT belongs to its single line, which is exactly
    what :func:`recoverable_vat_for_transactions` already says.

    The split is read from ``journal.expansion_document_shares`` — the same
    apportionment the VAT expansion, the ledger and the register-coverage audit
    band use — so the register cannot net a different figure from the one the
    audit checks it against.

    Scoped to the transactions asked about: the ledger-wide split map costs a
    full scan (seconds on a real ledger) and a register load needs the split of
    its own bookings only.
    """
    split = _split_vat_by_date(conn, bank_transaction_ids)
    return {
        tx: {code: sum(days.values(), Decimal("0")) for code, days in accounts.items()}
        for tx, accounts in split.items()
    }


_VatByDate = dict[str, Decimal]


def _split_vat_by_date(
    conn: Connection, bank_transaction_ids: Collection[int]
) -> dict[int, dict[str, _VatByDate]]:
    """Keep the recognition date of each document's share until the account rate is known."""
    from komptine.journal import expansion_document_shares

    if not bank_transaction_ids:
        return {}

    ids = sorted(set(bank_transaction_ids))
    placeholders = ",".join("?" * len(ids))
    # Counterpart lines only (the bank leg is excluded, as in the expansion), so
    # "more than one" is exactly the split shape.
    counterparts: dict[int, list[int]] = {}
    entry_of: dict[int, int] = {}
    for r in conn.execute(
        "SELECT je.id AS entry_id, jel.id AS line_id, je.bank_transaction_id "
        "FROM journal_entries je "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        f"WHERE je.bank_transaction_id IN ({placeholders}) "
        "AND jel.account_code != bt.account_code",
        ids,
    ).fetchall():
        counterparts.setdefault(r["entry_id"], []).append(r["line_id"])
        entry_of[r["entry_id"]] = r["bank_transaction_id"]

    split_entries = [eid for eid, lines in counterparts.items() if len(lines) > 1]
    if not split_entries:
        return {}

    split_txs = {entry_of[eid] for eid in split_entries}
    vat_by_pair: dict[tuple[int, str], _VatByDate] = {}
    for bt_id, doc_id, day, vat in _allocated_document_vat(conn, split_txs):
        days = vat_by_pair.setdefault((bt_id, doc_id), {})
        days[day] = days.get(day, Decimal("0")) + vat

    shares = expansion_document_shares(conn, split_entries)
    out: dict[int, dict[str, _VatByDate]] = {eid: {} for eid in split_txs}
    for (entry_id, doc_id), parts in shares.items():
        bt_id = entry_of.get(entry_id)
        if bt_id is None:
            continue
        by_account = out.setdefault(bt_id, {})
        for share, account_code in parts:
            days = by_account.setdefault(account_code, {})
            for day, vat in vat_by_pair.get((bt_id, doc_id), {}).items():
                part = (vat * share).quantize(Decimal("0.01"))
                days[day] = days.get(day, Decimal("0")) + part
    return out


def _recoverable_after_cap(
    vat_by_date: _VatByDate,
    asset_account: str,
    overrides: VatOverrides,
) -> Decimal:
    """Apply the asset account's rate on each deductible recognition date.

    A payment may settle invoices on either side of a rate change. Group by
    rate before rounding so an unchanged rate keeps the historical rounding
    on the whole payment. The non-deductible part stays in the acquisition cost.
    """
    from komptine.vat import resolve_vat_deductibility

    totals: dict[Decimal, Decimal] = {}
    for day, vat in vat_by_date.items():
        rate = resolve_vat_deductibility(asset_account, overrides, on_date=day)
        totals[rate] = totals.get(rate, Decimal("0")) + vat
    return sum(
        ((vat * rate).quantize(Decimal("0.01")) for rate, vat in totals.items()),
        Decimal("0.00"),
    )


def _override_effective_dates(
    conn: Connection, bank_transaction_ids: Collection[int]
) -> dict[int, list[str]]:
    """Allocated document dates per bank transaction (for effective-dated override checks)."""
    ids = sorted(set(bank_transaction_ids))
    if not ids:
        return {}
    ph = ",".join("?" * len(ids))
    out: dict[int, list[str]] = {}
    for r in conn.execute(
        "SELECT a.bank_transaction_id, d.document_date "
        "FROM allocations a "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        f"WHERE a.bank_transaction_id IN ({ph})",
        ids,
    ).fetchall():
        if r["document_date"]:
            out.setdefault(r["bank_transaction_id"], []).append(r["document_date"])
    return out


def _resolve_recoverable(
    asset: FixedAsset,
    vat_map: dict[int, _VatByDate],
    split_map: dict[int, dict[str, _VatByDate]],
    overrides: VatOverrides,
    *,
    eligibility: set[bool],
) -> Decimal:
    """Recoverable input VAT for one asset — an explicit override wins (when deductible).

    For assets backed by a bank transaction without an override, ``vat_map`` and
    ``split_map`` already exclude non-deductible document dates per
    ``load_company_vat_policy`` (using ``documents.document_date``, matching
    ``journal._vat_expansion_atoms`` even when acquisition/payment crosses a
    regime change).
    """
    override = asset.recoverable_vat_override
    if override is not None and len(eligibility) == 1:
        return override if True in eligibility else Decimal("0")
    if not asset.bank_transaction_id:
        return Decimal("0")

    by_account = split_map.get(asset.bank_transaction_id)
    if by_account is None:
        raw = vat_map.get(asset.bank_transaction_id, {})
    elif asset.asset_account in by_account:
        raw = by_account[asset.asset_account]
    else:
        # The payment was split, but none of its lines hit the account the
        # register puts the asset on — there is nothing to attribute, and
        # guessing would net another line's VAT off this base.
        logger.warning(
            "Fixed asset %s (%s) is on account %s, which transaction %s does not "
            "book; no recoverable VAT netted. Set recoverable_vat_override to "
            "state the figure.",
            asset.id,
            asset.label,
            asset.asset_account,
            asset.bank_transaction_id,
        )
        raw = {}
    derived = _recoverable_after_cap(raw, asset.asset_account, overrides)
    # One payment can settle invoices on both sides of a regime transition.
    # Like the journal, cap its override at the deductible share on this account.
    return min(override, derived) if override is not None else derived


def _inject_recoverable_vat(
    conn: Connection,
    assets: list[FixedAsset],
) -> list[FixedAsset]:
    """Batch-populate recoverable_vat on a list of assets (after the cap)."""
    from komptine.vat import load_company_vat_policy, load_vat_deductibility_overrides

    override_tx_ids = [
        a.bank_transaction_id
        for a in assets
        if a.bank_transaction_id and a.recoverable_vat_override is not None
    ]
    policy = load_company_vat_policy(conn)
    overrides = load_vat_deductibility_overrides(conn)
    doc_dates = _override_effective_dates(conn, override_tx_ids)
    eligibility = {
        a.id: {
            policy.deductible_on(day)
            for day in doc_dates.get(a.bank_transaction_id, [a.acquisition_date])
        }
        for a in assets
    }
    bt_ids = [
        a.bank_transaction_id
        for a in assets
        if a.bank_transaction_id
        and (a.recoverable_vat_override is None or len(eligibility[a.id]) > 1)
    ]
    split_map = _split_vat_by_date(conn, bt_ids)
    vat_map: dict[int, _VatByDate] = {}
    unsplit = [tx for tx in bt_ids if tx not in split_map]
    for tx, _doc, day, vat in _allocated_document_vat(conn, unsplit):
        days = vat_map.setdefault(tx, {})
        days[day] = days.get(day, Decimal("0")) + vat
    return [
        replace(
            a,
            recoverable_vat=_resolve_recoverable(
                a,
                vat_map,
                split_map,
                overrides,
                eligibility=eligibility[a.id],
            ),
        )
        for a in assets
    ]


#: The accounts the books capitalise on: PCMN classes 20 to 27. The notice of the periodic
#: VAT return puts their movement in grid 83 (n° 156), and leaves 28 and 29 out of it.
_CAPITALISED_CLASSES = ("20", "21", "22", "23", "24", "25", "26", "27")

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class _OutsideGrid83:
    """What a payment's documents carry outside grid 83, and what its booking charges."""

    #: ``(document id, grid, amount incl. VAT the payment settles)`` per VAT line whose grid is
    #: neither 83 nor a non-VAT one.
    lines: list[tuple[str, str | None, Decimal]]
    #: What the payment's entry books outside the accounts of classes 20 to 27.
    charged: Decimal

    @property
    def fits(self) -> bool:
        """Can every such line belong to what the booking does not capitalise?

        With nothing charged, a line outside grid 83 is on the capitalised purchase,
        whatever its amount. Otherwise the lines must fit in what is charged, to a cent a
        line (each is scaled to the share of its document the payment settles).
        """
        if not self.lines:
            return True
        if not self.charged:
            return False
        amount = sum((line for _, _, line in self.lines), Decimal("0"))
        return amount <= self.charged + _CENT * len(self.lines)


def _outside_grid_83(conn: Connection, bank_transaction_id: int) -> _OutsideGrid83:
    """Read both sides of the grid 83 rule for one payment.

    The amounts are incl. VAT, as the booking is (an entry is stored gross), and in the
    bank account's currency: a line is scaled by ``allocated / document``, the ratio
    :func:`_allocated_document_vat` scales its VAT by.

    A document dated in a closed or BNB-filed year is left out: it was declared as it
    stands. Its lines can no longer be replaced, nor the payment that settles it be
    rebooked, so a refusal there would leave no way to register the asset with its payment.
    """
    from komptine.vat import NON_VAT_GRIDS
    from komptine.year_close import year_lock

    accepted = {"83"} | set(NON_VAT_GRIDS)
    closing = load_closing(conn)
    locked: dict[int, bool] = {}
    lines: list[tuple[str, str | None, Decimal]] = []
    for r in conn.execute(
        "SELECT d.id AS document_id, d.document_date, dvl.vat_grid_code, dvl.base_amount, "
        "dvl.vat_amount, d.amount_incl_vat, a.allocated_amount "
        "FROM allocations a "
        "JOIN documents d ON d.id = a.document_id AND d.is_void = 0 "
        "JOIN document_vat_lines dvl ON dvl.document_id = d.id "
        "WHERE a.bank_transaction_id = ? "
        "ORDER BY a.id, dvl.id",
        (bank_transaction_id,),
    ).fetchall():
        if r["vat_grid_code"] in accepted:
            continue
        if r["document_date"]:
            year = closing.year_of(r["document_date"])
            if year not in locked:
                locked[year] = year_lock(conn, year) is not None
            if locked[year]:
                continue
        document = abs(Decimal(str(r["amount_incl_vat"])))
        settled = abs(Decimal(str(r["allocated_amount"]))) / document if document else Decimal("1")
        line = abs(Decimal(str(r["base_amount"])) + Decimal(str(r["vat_amount"])))
        lines.append((r["document_id"], r["vat_grid_code"], line * settled))

    # The counterpart lines (the bank leg is the payment itself), netted per account: a
    # credit on a charge, a credit note settled with the invoice, is a movement outside
    # class 2 as much as a debit.
    by_account: dict[str, Decimal] = {}
    for r in conn.execute(
        "SELECT jel.account_code, jel.debit, jel.credit "
        "FROM journal_entries je "
        "JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        "JOIN journal_entry_lines jel ON jel.entry_id = je.id "
        "WHERE je.bank_transaction_id = ? AND jel.account_code != bt.account_code",
        (bank_transaction_id,),
    ).fetchall():
        if r["account_code"][:2] in _CAPITALISED_CLASSES:
            continue
        net = Decimal(str(r["debit"])) - Decimal(str(r["credit"]))
        by_account[r["account_code"]] = by_account.get(r["account_code"], Decimal("0")) + net
    charged = sum((abs(net) for net in by_account.values()), Decimal("0"))
    return _OutsideGrid83(lines=lines, charged=charged)


def fixed_asset_vat_grid_violations(
    conn: Connection,
    bank_transaction_id: int,
) -> list[tuple[str, str | None]]:
    """VAT lines of the linked document(s) that leave a capitalised purchase outside grid 83.

    The grid follows the books: what a company capitalises in class 2 is declared on
    grid 83 (notice of the periodic VAT return, n° 155 and 156). The other acceptable
    grids are the non-VAT ones (TAX/OTHER/WRITEOFF): a purchase from a non-taxable
    seller, a levy, a rounding write-off, with no reclaimable VAT. A line on 81 or 82,
    on a reverse-charge grid (86/87/88/45) or on no grid is wrong for what is capitalised.

    Only for what is capitalised. A payment may settle more than the asset: a laptop
    booked on 240 and paper booked on a charge account, on one invoice or two. The
    paper's line keeps its own grid, so lines outside grid 83 are accepted up to the
    amount the booking takes outside classes 20 to 27 (:class:`_OutsideGrid83`). Beyond
    it, part of the capitalised purchase is on those lines.

    Nor for what a closed year has declared: the lines of a document dated in a closed
    or BNB-filed year can no longer change, and are taken as they were declared.

    Returns ``[(document_id, vat_grid_code), ...]``, one per VAT line outside grid 83
    on the documents allocated to ``bank_transaction_id``, when they do not fit; an
    empty list when they do, or when no document is linked (the link is optional).
    """
    found = _outside_grid_83(conn, bank_transaction_id)
    if found.fits:
        return []
    return [(document_id, grid) for document_id, grid, _ in found.lines]


def _assert_one_asset_per_booking(
    conn: Connection,
    bank_transaction_id: int,
    exclude_asset_id: int | None = None,
) -> None:
    """Refuse a second live asset on one bank transaction.

    ``recoverable_vat`` is derived per BANK TRANSACTION and handed to each asset
    linked to it (``_inject_recoverable_vat``), so a second asset on the same
    payment would net the *same* VAT off both depreciable bases. Rather than
    apportion — there is no stored asset↔document association to apportion by,
    and guessing one would bury the ambiguity — the register refuses the shape.

    Register one asset per payment. When a payment really buys several assets,
    leave ``bank_transaction_id`` NULL on the extra rows and enter their
    VAT-exclusive cost directly: unlinked rows get no read-time netting, so the
    stored cost IS the depreciable base (see design/vat.md).
    """
    params: list = [bank_transaction_id]
    clause = ""
    if exclude_asset_id is not None:
        clause = " AND id != ?"
        params.append(exclude_asset_id)
    row = conn.execute(
        f"SELECT id, label FROM fixed_assets "
        f"WHERE bank_transaction_id = ? AND is_void = 0{clause} LIMIT 1",
        params,
    ).fetchone()
    if row is None:
        return
    raise ValidationError(
        f"Bank transaction {bank_transaction_id} already carries fixed asset "
        f"#{row['id']} ({row['label']}). The recoverable VAT is derived per "
        f"transaction, so a second linked asset would net the same VAT off both "
        f"depreciable bases. Register the extra asset without a "
        f"bank_transaction_id and enter its VAT-exclusive cost."
    )


def _assert_fixed_asset_vat_classification(
    conn: Connection,
    bank_transaction_id: int,
) -> None:
    """Refuse an asset whose capitalised purchase is declared outside grid 83.

    No-op when no document is linked. The message gives the rule and its source, what
    is wrong, and both ways out: the line to grid 83, or the payment to a charge.
    """
    found = _outside_grid_83(conn, bank_transaction_id)
    if found.fits:
        return
    by_document: dict[tuple[str, str | None], Decimal] = {}
    for document_id, grid, amount in found.lines:
        key = (document_id, grid)
        by_document[key] = by_document.get(key, Decimal("0")) + amount
    detail = ", ".join(
        f"document {document_id}: {amount.quantize(_CENT)} "
        + (f"on grid {grid}" if grid else "on no grid")
        for (document_id, grid), amount in by_document.items()
    )
    charged = (
        f"only {found.charged.quantize(_CENT)} of the payment is"
        if found.charged
        else "nothing of the payment is"
    )
    raise ValidationError(
        f"Fixed asset linked to bank transaction {bank_transaction_id}: what the books "
        f"capitalise in class 2 is declared on VAT grid 83 (notice of the periodic VAT "
        f"return, n° 155 and 156), and here it is not: {detail}, while {charged} booked "
        f"outside class 2. Either move the lines of the capitalised purchase to grid 83, "
        f"or to a non-VAT grid when it carries no reclaimable VAT "
        f"(PUT /documents/{{doc_id}}/vat-lines): that changes the base grids of the "
        f"return, never the VAT deducted. Or, if the company charges this purchase to "
        f"the year instead of capitalising it, rebook the payment on a class 6 account "
        f"(PUT /bank/transactions/{{tx_id}}/rebook): the line keeps its grid and no asset "
        f"is registered. The EUR 1,000 limit on small equipment decides the revision of "
        f"the deduction, not the grid of a capitalised purchase."
    )


def _ensure_account(conn: Connection, code: str) -> None:
    row = conn.execute("SELECT code FROM accounts WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise ValidationError(f"Account {code!r} does not exist")


# Labels for auto-created depreciation accounts — the ones the bundled chart
# (data/pcmn_accounts.csv) seeds for the same codes.
_DEPRECIATION_EXPENSE_LABELS: dict[str, str] = {
    "6300": "Dotation amort. frais d'établissement",
    "6301": "Dotation amort. immobilisations incorporelles",
    "6302": "Dotation amort. immobilisations corporelles",
}


def accumulated_account_label(asset_label: str) -> str:
    """Label of the ``<asset>9`` contra of an asset account labelled ``asset_label``.

    The bundled chart labels each seeded contra by this rule (2409 «Amortissements
    actés sur mobilier et matériel de bureau (-)» under 240 «Mobilier et matériel
    de bureau»), and the register names a contra it has to create the same way,
    so a database never holds two wordings for one account.
    """
    label = asset_label.strip()
    return f"Amortissements actés sur {label[:1].lower()}{label[1:]} (-)"


def _ensure_or_create_depreciation_accounts(
    conn: Connection,
    asset_account: str,
    depreciation_account: str,
    accumulated_account: str,
) -> None:
    """Validate that asset account exists; auto-create depreciation/accumulated if missing."""
    _ensure_account(conn, asset_account)

    if not conn.execute(
        "SELECT code FROM accounts WHERE code = ?", (depreciation_account,)
    ).fetchone():
        label = _DEPRECIATION_EXPENSE_LABELS.get(
            depreciation_account, f"Dotations aux amortissements ({depreciation_account})"
        )
        conn.execute(
            "INSERT INTO accounts (code, label, account_type, parent_code) VALUES (?, ?, ?, ?)",
            (depreciation_account, label, "expense", None),
        )

    if not conn.execute(
        "SELECT code FROM accounts WHERE code = ?", (accumulated_account,)
    ).fetchone():
        asset_label = conn.execute(
            "SELECT label FROM accounts WHERE code = ?", (asset_account,)
        ).fetchone()["label"]
        label = accumulated_account_label(asset_label)
        conn.execute(
            "INSERT INTO accounts (code, label, account_type, parent_code) VALUES (?, ?, ?, ?)",
            (accumulated_account, label, "asset", asset_account),
        )


def starting_year_limits_first_annuity(
    started: str | None, acquisition_date: str, closing: Closing
) -> bool:
    """Whether the activity started in the exercise of ``acquisition_date``, past its first month.

    In the year a sole proprietor starts, the first annuity is limited to the months of
    activity, the starting month counted whole (Com.IR 92, n° 61/88 and 61/89): only a
    start in the first month of the exercise (January for a calendar year) leaves the
    twelve months of a whole annuity.
    """
    if started is None:
        return False
    year = closing.year_of(started)
    return year == closing.year_of(acquisition_date) and started[:7] != closing.start(year)[:7]


def _check_full_first_year(
    conn: Connection,
    *,
    is_depreciable: bool,
    prior_accumulated_through_year: int,
    acquisition_date: str,
) -> None:
    """Refuse a whole first annuity where the law or the asset leaves no room for one.

    Art. 196 §2 CIR92 gives a company the pro rata share of the first annuity and nothing
    more; it sits in the corporate-tax title, so a sole proprietor keeps the choice. An asset
    carried over, or one that never depreciates, has no first annuity here: the option
    would say something the schedule does not do. And in the year the activity starts the
    first annuity is limited to the months of activity
    (:func:`starting_year_limits_first_annuity`): komptine does not compute that share, so
    the asset keeps the pro rata one from its acquisition date.
    """
    from komptine.biztax import load_constitution_date
    from komptine.company import is_sole_proprietor

    if not is_sole_proprietor(conn):
        raise ValidationError(
            "A full first-year annuity is for a sole proprietor (PP) only: a company "
            "depreciates pro rata temporis in the year of acquisition (art. 196 §2 CIR92)."
        )
    if prior_accumulated_through_year > 0:
        raise ValidationError(
            "A full first-year annuity does not apply to an asset carried over with its "
            "depreciation: its first year was charged before these books."
        )
    if not is_depreciable:
        raise ValidationError(
            "A full first-year annuity does not apply to an asset that does not depreciate."
        )
    started = load_constitution_date(conn)
    if starting_year_limits_first_annuity(started, acquisition_date, load_closing(conn)):
        raise ValidationError(
            f"A full first-year annuity does not apply in the year the activity started "
            f"({started}): the first annuity is then limited to the months of activity "
            "(Com.IR 92, n° 61/88 and 61/89). The asset keeps its pro rata share from its "
            "acquisition date."
        )


@holds("Registering this asset", filed_way_out=FILED_PROVISION_WAY_OUT)
def add_asset(
    conn: Connection,
    label: str,
    asset_account: str,
    depreciation_account: str,
    accumulated_account: str,
    acquisition_date: str,
    acquisition_cost: Decimal | str,
    useful_life_years: int,
    method: str = "linear",
    residual_value: Decimal | str = Decimal("0"),
    prior_accumulated_depreciation: Decimal | str = Decimal("0"),
    prior_accumulated_through_year: int = 0,
    depreciation_rate: Decimal | str | None = None,
    is_depreciable: bool = True,
    document_id: str | None = None,
    notes: str | None = None,
    bank_transaction_id: int | None = None,
    deduction_category: str | None = None,
    deduction_attestation: str | None = None,
    full_first_year: bool = False,
) -> int:
    """Register a new fixed asset.  Returns the new asset ID.

    ``prior_accumulated_depreciation`` is the accumulated depreciation already
    booked outside this system, as of the end of
    ``prior_accumulated_through_year``. The depreciation engine treats years up
    to and including that year as fully covered and starts charging from
    (prior_accumulated_through_year + 1). For greenfield assets registered at
    acquisition, both default to zero.

    ``full_first_year`` charges a whole annuity in the year of acquisition instead
    of the pro rata share: a sole proprietor's choice, refused in a company's books
    (:func:`_check_full_first_year`).
    """
    if method != "linear":
        raise ValidationError(f"Unsupported depreciation method: {method!r}")
    if useful_life_years <= 0:
        raise ValidationError("useful_life_years must be > 0")
    cost = Decimal(str(acquisition_cost))
    residual = Decimal(str(residual_value))
    prior = Decimal(str(prior_accumulated_depreciation))
    if cost <= Decimal("0"):
        raise ValidationError("acquisition_cost must be > 0")
    if residual < Decimal("0") or residual >= cost:
        raise ValidationError("residual_value must be in [0, acquisition_cost)")
    if prior < Decimal("0") or prior > cost - residual:
        raise ValidationError(
            "prior_accumulated_depreciation must be in [0, acquisition_cost - residual_value]"
        )
    if (prior > Decimal("0")) != (prior_accumulated_through_year > 0):
        raise ValidationError(
            "prior_accumulated_depreciation and prior_accumulated_through_year "
            "must both be set together (or both left at zero)"
        )

    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, acquisition_date)

    rate_value: float | None = None
    if depreciation_rate is not None:
        rate_value = float(Decimal(str(depreciation_rate)))
        if rate_value <= 0 or rate_value > 100:
            raise ValidationError("depreciation_rate must be in (0, 100]")

    if deduction_category is not None or (deduction_attestation or "").strip():
        require_corporate(conn)
    _validate_deduction_category(deduction_category)
    if full_first_year:
        _check_full_first_year(
            conn,
            is_depreciable=is_depreciable,
            prior_accumulated_through_year=prior_accumulated_through_year,
            acquisition_date=acquisition_date,
        )

    if bank_transaction_id is not None:
        _assert_one_asset_per_booking(conn, bank_transaction_id)
        _assert_fixed_asset_vat_classification(conn, bank_transaction_id)
        # ``acquisition_cost`` is the GROSS (VAT-inclusive) booked amount; the
        # recoverable input VAT is netted into the depreciable base at read time
        # (net_acquisition_cost = acquisition_cost - recoverable_vat).  When the
        # asset is linked to its bank-transaction booking, validate the cost
        # against that booking's gross debit to the asset account — otherwise a
        # caller passing the *net* (ex-VAT) figure would silently get a
        # depreciable base short by the recoverable VAT (it would be netted off
        # an already-net amount).  This turns that mistake into a hard error.
        booked = conn.execute(
            f"SELECT COALESCE({sql_money_sum('jel.debit', minus='jel.credit')}, 0) "
            "FROM journal_entry_lines jel "
            "JOIN journal_entries je ON je.id = jel.entry_id "
            "WHERE je.bank_transaction_id = ? AND jel.account_code = ?",
            (bank_transaction_id, asset_account),
        ).fetchone()[0]
        booked = Decimal(str(booked)).quantize(Decimal("0.01"))
        if booked != Decimal("0") and abs(cost - booked) > Decimal("0.01"):
            raise ValidationError(
                f"acquisition_cost {cost} does not match the gross amount booked "
                f"to {asset_account} for bank transaction {bank_transaction_id} "
                f"({booked}). Pass the gross (VAT-inclusive) booked amount; the "
                f"recoverable VAT is netted into the depreciable base "
                f"automatically. (For an ex-VAT cost, register without a "
                f"bank_transaction_id.)"
            )

    _ensure_or_create_depreciation_accounts(
        conn, asset_account, depreciation_account, accumulated_account
    )

    cursor = conn.execute(
        "INSERT INTO fixed_assets "
        "(label, asset_account, depreciation_account, accumulated_account, "
        "acquisition_date, acquisition_cost, useful_life_years, method, "
        "residual_value, prior_accumulated_depreciation, "
        "prior_accumulated_through_year, depreciation_rate, is_depreciable, "
        "document_id, notes, bank_transaction_id, deduction_category, "
        "deduction_attestation, full_first_year) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            label,
            asset_account,
            depreciation_account,
            accumulated_account,
            acquisition_date,
            str(cost),
            useful_life_years,
            method,
            str(residual),
            str(prior),
            prior_accumulated_through_year,
            rate_value,
            1 if is_depreciable else 0,
            document_id,
            notes,
            bank_transaction_id,
            deduction_category,
            deduction_attestation,
            1 if full_first_year else 0,
        ),
    )
    conn.commit()
    return cursor.lastrowid


def get_asset(conn: Connection, asset_id: int) -> FixedAsset | None:
    row = conn.execute(
        "SELECT id, label, asset_account, depreciation_account, "
        "accumulated_account, acquisition_date, acquisition_cost, "
        "useful_life_years, method, residual_value, "
        "prior_accumulated_depreciation, prior_accumulated_through_year, "
        "depreciation_rate, is_depreciable, document_id, "
        "disposal_date, notes, is_void, bank_transaction_id, deduction_category, "
        "deduction_attestation, "
        "recoverable_vat_override, vehicle_id, full_first_year "
        "FROM fixed_assets WHERE id = ?",
        (asset_id,),
    ).fetchone()
    if row is None:
        return None
    asset = _row_to_asset(row, load_closing(conn))
    if asset.bank_transaction_id or asset.recoverable_vat_override is not None:
        return _inject_recoverable_vat(conn, [asset])[0]
    return asset


def list_assets(
    conn: Connection,
    include_void: bool = False,
    *,
    acquired_through: str | None = None,
) -> list[FixedAsset]:
    """List register assets, optionally bounded to those acquired by a date.

    ``acquired_through`` (ISO date) keeps only assets acquired on or before it —
    the register as it stood at that date.  The register is cumulative, so a
    fiscal-year view must exclude later acquisitions: including them makes the
    page's cost/accumulated/NBV totals disagree with that year's balance sheet.
    ``None`` (the default) returns the whole register unchanged, which is what
    the year-agnostic "all years" view and every non-dashboard caller want.
    """
    query = (
        "SELECT id, label, asset_account, depreciation_account, "
        "accumulated_account, acquisition_date, acquisition_cost, "
        "useful_life_years, method, residual_value, "
        "prior_accumulated_depreciation, prior_accumulated_through_year, "
        "depreciation_rate, is_depreciable, document_id, "
        "disposal_date, notes, is_void, bank_transaction_id, deduction_category, "
        "deduction_attestation, "
        "recoverable_vat_override, vehicle_id, full_first_year FROM fixed_assets"
    )
    conditions: list[str] = []
    params: list[str] = []
    if not include_void:
        conditions.append("is_void = 0")
    if acquired_through is not None:
        conditions.append("acquisition_date <= ?")
        params.append(acquired_through)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY acquisition_date, id"
    rows = conn.execute(query, params).fetchall()
    if not rows:
        return []
    closing = load_closing(conn)
    assets = [_row_to_asset(r, closing) for r in rows]
    return _inject_recoverable_vat(conn, assets)


# Non-financial metadata columns: editable even on closed-year assets.
# ``deduction_category`` qualifies: it touches no balance, depreciation or
# snapshot — only the read-time Cadre VI (investment deduction) — and the
# réclamation workflow requires reclassifying assets acquired in closed years.
_NON_FINANCIAL_FIELDS = {"label", "notes", "deduction_category", "deduction_attestation"}


def update_asset(conn: Connection, asset_id: int, **fields) -> None:
    """Update an existing asset.  Only known columns are accepted.  Commits."""
    write_asset_fields(conn, asset_id, fields)
    conn.commit()


def _years_an_asset_reaches(
    conn: Connection, asset_id: int, fields: dict | None = None, *args, **kwargs
) -> frozenset[int]:
    """The years an asset's cost and depreciation are read from, for ``locked_years``.

    From its acquisition, or from the year its depreciation was taken through
    elsewhere when that is earlier, and from a date about to be written. An asset
    brought in with the opening balances is acquired in a year that was never
    closed here and depreciates in the closed ones: the hold watches those. A
    label or a note is read by no figure.
    """
    if fields is not None and not set(fields) - _NON_FINANCIAL_FIELDS:
        return frozenset()
    row = conn.execute(
        "SELECT acquisition_date, prior_accumulated_through_year FROM fixed_assets WHERE id = ?",
        (asset_id,),
    ).fetchone()
    if row is None:
        return frozenset()  # the writer says it is not found
    closing = load_closing(conn)
    years = {closing.year_of(row["acquisition_date"])}
    if row["prior_accumulated_through_year"]:
        years.add(int(row["prior_accumulated_through_year"]))
    for key in ("acquisition_date", "disposal_date"):
        if fields and fields.get(key):
            years.add(closing.year_of(str(fields[key])))
    return frozenset(years)


@holds("Changing this asset", years=_years_an_asset_reaches)
def write_asset_fields(conn: Connection, asset_id: int, fields: dict) -> None:
    """:func:`update_asset`'s checks and write, without its commit.

    For a caller that writes several things in one transaction and commits once
    (``PATCH /fixed-assets``): a refusal after this write then leaves nothing.
    """
    allowed = {
        "label",
        "asset_account",
        "depreciation_account",
        "accumulated_account",
        "acquisition_date",
        "acquisition_cost",
        "useful_life_years",
        "method",
        "residual_value",
        "recoverable_vat_override",
        "depreciation_rate",
        "document_id",
        "disposal_date",
        "notes",
        "bank_transaction_id",
        "deduction_category",
        "deduction_attestation",
        "full_first_year",
    }
    unknown = set(fields) - allowed
    if unknown:
        raise ValidationError(f"Unknown fields: {sorted(unknown)!r}")
    if not fields:
        raise ValidationError("update_asset requires at least one field")
    decided = sorted(set(fields) & {"deduction_category", "deduction_attestation"})
    if decided:
        raise ValidationError(
            f"{', '.join(decided)}: set through set_deduction_category / "
            "set_deduction_attestation, which audit the change with its reason"
        )
    if "full_first_year" in fields:
        raise ValidationError(
            "full_first_year: set through set_full_first_year, which audits the change"
        )

    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")

    # ``label`` and ``notes`` are non-financial metadata: changing them has no
    # impact on cost, depreciation, balances or snapshots, so they are NOT gated
    # by the closed-year guard (otherwise an asset acquired in a closed year
    # could never be renamed). Only run the guard when a financially-relevant
    # field is being touched.
    if set(fields) - _NON_FINANCIAL_FIELDS:
        from komptine.year_close import check_year_closed_for_date

        # A sale moves its own year and the later ones, never the year of purchase: its
        # date alone is judged by the year it names and the one it leaves, and the hold
        # still compares every closed year since the purchase with its snapshot.
        if set(fields) - _NON_FINANCIAL_FIELDS - {"disposal_date"}:
            check_year_closed_for_date(conn, asset.acquisition_date)
        if "acquisition_date" in fields:
            check_year_closed_for_date(conn, fields["acquisition_date"])
        if "disposal_date" in fields:
            for date in filter(None, (asset.disposal_date, fields["disposal_date"])):
                check_year_closed_for_date(conn, date)

    for k in ("asset_account", "depreciation_account", "accumulated_account"):
        if k in fields:
            _ensure_account(conn, fields[k])

    if asset.full_first_year and "acquisition_date" in fields:
        # The whole annuity was accepted for the year the asset was acquired in:
        # another year is judged again (the year the activity started refuses it).
        _check_full_first_year(
            conn,
            is_depreciable=asset.is_depreciable,
            prior_accumulated_through_year=asset.prior_accumulated_through_year,
            acquisition_date=fields["acquisition_date"],
        )

    if "bank_transaction_id" in fields and fields["bank_transaction_id"] is not None:
        _assert_one_asset_per_booking(
            conn, fields["bank_transaction_id"], exclude_asset_id=asset_id
        )
        _assert_fixed_asset_vat_classification(conn, fields["bank_transaction_id"])

    if "deduction_category" in fields:
        _validate_deduction_category(fields["deduction_category"])

    override_fields = {
        "recoverable_vat_override",
        "acquisition_date",
        "acquisition_cost",
        "asset_account",
        "bank_transaction_id",
    }
    proposed = fields.get("recoverable_vat_override", asset.recoverable_vat_override)
    if proposed is not None and override_fields.intersection(fields):
        override = Decimal(str(proposed))
        cost = Decimal(str(fields.get("acquisition_cost", asset.acquisition_cost)))
        if override < Decimal("0") or override > cost:
            raise ValidationError(
                "recoverable_vat_override must be in [0, acquisition_cost]; "
                f"got {override} for an asset costing {cost}"
            )
        if override > Decimal("0"):
            candidate = replace(
                asset,
                recoverable_vat_override=override,
                acquisition_date=fields.get("acquisition_date", asset.acquisition_date),
                bank_transaction_id=fields.get("bank_transaction_id", asset.bank_transaction_id),
                asset_account=fields.get("asset_account", asset.asset_account),
            )
            allowed = _inject_recoverable_vat(conn, [candidate])[0].recoverable_vat
            if not allowed:
                raise ValidationError(
                    f"recoverable_vat_override cannot be positive ({override}) when no "
                    "input VAT is deductible on the asset's acquisition or allocated documents"
                )
            if allowed < override:
                raise ValidationError(
                    f"recoverable_vat_override {override} exceeds the deductible share "
                    f"of the payment ({allowed}) across the VAT regime change"
                )
        if "recoverable_vat_override" in fields:
            fields = {**fields, "recoverable_vat_override": str(override)}

    sets = ", ".join(f"{k} = ?" for k in fields)
    values = [str(v) if isinstance(v, Decimal) else v for v in fields.values()]
    conn.execute(f"UPDATE fixed_assets SET {sets} WHERE id = ?", [*values, asset_id])


@holds(
    "Changing this asset's first annuity",
    years=lambda conn, asset_id, *args, **kwargs: _years_an_asset_reaches(conn, asset_id),
)
def set_full_first_year(
    conn: Connection,
    asset_id: int,
    full_first_year: bool,
    *,
    username: str,
    _commit: bool = True,
) -> None:
    """Choose an existing asset's annuities, whole or pro rata, recording who chose.

    The one writer of ``fixed_assets.full_first_year`` after registration. The
    schedule of every year hangs on it, so the closed-year guard holds it like the
    useful life; and it is a choice made on the tax return, so the old → new change
    is audited under ``username``. Saying what the asset already says writes nothing.
    """
    from komptine.audit import log_audit
    from komptine.year_close import check_year_closed_for_date

    if not isinstance(full_first_year, bool):
        raise ValidationError("full_first_year must be true or false")
    who = str(username).strip()
    if not who:
        raise ValidationError("set_full_first_year requires a username")
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")
    if asset.full_first_year == full_first_year:
        return
    check_year_closed_for_date(conn, asset.acquisition_date)
    if full_first_year:
        _check_full_first_year(
            conn,
            is_depreciable=asset.is_depreciable,
            prior_accumulated_through_year=asset.prior_accumulated_through_year,
            acquisition_date=asset.acquisition_date,
        )
    conn.execute(
        "UPDATE fixed_assets SET full_first_year = ? WHERE id = ?",
        (1 if full_first_year else 0, asset_id),
    )
    log_audit(
        conn,
        who,
        "update",
        "fixed_asset",
        asset_id,
        {"full_first_year": {"old": asset.full_first_year, "new": full_first_year}},
    )
    if _commit:
        conn.commit()


@holds("Voiding this asset", years=_years_an_asset_reaches)
def void_asset(conn: Connection, asset_id: int) -> None:
    """Void an asset so it stops contributing to depreciation."""
    asset = get_asset(conn, asset_id)
    if asset is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")
    if asset.is_void:
        raise ValidationError(f"Asset {asset_id} is already voided")

    from komptine.year_close import check_year_closed_for_date

    check_year_closed_for_date(conn, asset.acquisition_date)

    conn.execute("UPDATE fixed_assets SET is_void = 1 WHERE id = ?", (asset_id,))
    conn.commit()


def annual_depreciation(asset: FixedAsset) -> Decimal:
    """Straight-line annual depreciation amount.

    When ``depreciation_rate`` is set, uses ``cost × rate / 100`` (Belgian
    practice for rates like 3%, 3.33% that don't divide evenly into integer
    years).  Otherwise falls back to ``(cost - residual) / life``.

    Returns zero for assets flagged ``is_depreciable=False``.
    """
    if not asset.is_depreciable:
        return Decimal("0")
    if asset.depreciation_rate is not None:
        amt = asset.net_acquisition_cost * asset.depreciation_rate / 100
        return amt.quantize(Decimal("0.01"))
    base = asset.net_acquisition_cost - asset.residual_value
    return (base / Decimal(asset.useful_life_years)).quantize(Decimal("0.01"))


def _first_charge_year(asset: FixedAsset) -> int:
    """First year the system charges depreciation for this asset.

    Equals the acquisition year for greenfield assets; equals
    ``prior_accumulated_through_year + 1`` for assets carried over from a
    prior bookkeeping system.
    """
    acq_year = asset.closing.year_of(asset.acquisition_date)
    if asset.prior_accumulated_through_year > 0:
        return max(acq_year, asset.prior_accumulated_through_year + 1)
    return acq_year


def _pro_rata_fraction(asset: FixedAsset) -> Decimal:
    """Day-fraction of the acquisition year for pro rata temporis depreciation.

    Belgian practice: count from acquisition date through the closing date, inclusive.
    Returns 1 for carry-over assets (pro rata already handled by prior system),
    and for an asset that takes a whole first annuity (``full_first_year``, a sole
    proprietor's choice): every year then charges the same amount and the schedule
    has no tail year, since nothing of the first annuity is left to complete. The
    year such an asset is disposed of charges nothing (:func:`_yearly_charges`).
    """
    if asset.prior_accumulated_through_year > 0 or asset.full_first_year:
        return Decimal("1")
    acq = _date.fromisoformat(asset.acquisition_date)
    acq_year = asset.closing.year_of(asset.acquisition_date)
    year_end = _date.fromisoformat(asset.closing.end(acq_year))
    days_remaining = (year_end - acq).days + 1
    return Decimal(days_remaining) / Decimal(asset.closing.days(acq_year))


def _disposal_held_fraction(asset: FixedAsset) -> Decimal:
    """Day-fraction of the disposal year the asset was still held.

    Mirror of :func:`_pro_rata_fraction`: the buyer's acquisition-year
    proration counts the transfer day itself, so the seller's charge stops the
    day *before* — between them the transfer year is depreciated exactly once.
    A disposal on the first day of a year therefore charges nothing in it: the
    asset was on the books for zero days of it.
    """
    disp = _date.fromisoformat(asset.disposal_date)
    disposal_year = asset.closing.year_of(asset.disposal_date)
    year_start = _date.fromisoformat(asset.closing.start(disposal_year))
    acq = _date.fromisoformat(asset.acquisition_date)
    held_from = max(year_start, acq)
    days_held = max((disp - held_from).days, 0)
    return Decimal(days_held) / Decimal(asset.closing.days(disposal_year))


def _last_charge_year(asset: FixedAsset) -> int:
    """Last year the system charges depreciation.

    Which field is authoritative depends on how the asset is described:

    * **A ``depreciation_rate`` defines the schedule's length.**  Belgian
      practice writes "3%", and a 3% linear schedule runs 33⅓ years — 33 full
      charges plus a partial one.  ``useful_life_years`` is only an approximation
      of that (33, sometimes 34), so bounding on it would truncate the schedule a
      year early and force the remainder into an inflated final year.  An
      accountant's depreciation tableau shows the shape: a building at 3%
      charges the same flat amount every single year, and works at 10% over ten
      years run nine equal charges then a final one a cent lower to land exactly
      on cost.  So the year count is derived from the rate and the last year
      carries whatever is left.
    * **Otherwise ``useful_life_years`` is authoritative** — a three-year asset
      is depreciated over three years, and a prorated acquisition year adds a
      tail year for the complement of the shortened first one.

    Either way the final year is the small partial charge, never a doubled one.
    """
    first = _first_charge_year(asset)
    if asset.depreciation_rate is not None:
        annual = annual_depreciation(asset)
        if annual <= Decimal("0"):
            return first - 1
        remaining = (
            asset.net_acquisition_cost - asset.residual_value - asset.prior_accumulated_depreciation
        )
        if remaining <= Decimal("0"):
            return first - 1
        fraction = _pro_rata_fraction(asset)
        acq_year = asset.closing.year_of(asset.acquisition_date)
        years = 0
        if first == acq_year and asset.prior_accumulated_through_year == 0:
            # The acquisition year contributes only its prorated share.
            remaining -= (annual * fraction).quantize(Decimal("0.01"))
            years = 1
        if remaining > Decimal("0"):
            years += int((remaining / annual).to_integral_value(rounding=ROUND_CEILING))
        # Guard against a pathologically small rate producing a runaway schedule.
        return first + min(years, 500) - 1

    last = asset.closing.year_of(asset.acquisition_date) + asset.useful_life_years - 1
    if _pro_rata_fraction(asset) < Decimal("1"):
        last += 1
    return last


def _yearly_charges(asset: FixedAsset) -> dict[int, Decimal]:
    """The asset's whole depreciation plan as ``{year: charge}``.

    Single source of truth for :func:`depreciation_for_year`,
    :func:`accumulated_depreciation` and :func:`depreciation_schedule`, so the
    three cannot disagree — the balance sheet subtracts derived accumulated
    depreciation while the P&L charges the yearly amount, and the B/S identity
    holds only while ``Δaccumulated == charge`` every year.

    The shape is the straightforward one: the same amount every year, a pro
    rata share in the acquisition year, and **whatever is left in the last
    chargeable year** — which zeroes the asset against its depreciable base.
    Nothing is ever stranded.

    That final-year plug is unconditional, and it has to be.  Rounding
    :func:`annual_depreciation` to the cent leaves up to half a cent a year
    unallocated, and a ``depreciation_rate`` need not multiply out to exactly
    100% over the useful life (3% × 33 years = 99%) — but neither is a reason to
    leave value on an asset that has reached the end of its life.  A part of an
    asset that must **not** be depreciated is a ``residual_value``: declared on
    the asset, or carved out as its own ``is_depreciable=False`` line, the way a
    register can carry a land's write-down apart from the land itself.  Permanent
    value is stated, never inferred from an arithmetic shortfall.

    The residue is booked in the last charge's own year: accumulated
    depreciation never moves in a year with a zero charge, which the
    balance-sheet identity forbids.

    A disposal ends the plan in its own year: a sold asset stops depreciating
    and is never plugged to its full base.  The disposal year
    itself charges pro rata temporis for the days the asset was still held
    (:func:`_disposal_held_fraction`) — the symmetric complement of the
    acquisition-year proration, so a transfer effective January 1st charges nothing in the
    transfer year and the moins-value carries the whole NBV difference.

    An asset that takes whole annuities (``full_first_year``) has no days to count on
    either side: one annuity for each year at whose close it is still there, the year of
    acquisition included, and none in the year it leaves (the administration's reading,
    Com.IR 92, n° 61/100; courts have accepted a share of that year, Antwerp 13.12.2005,
    Ghent 19.10.2010, which the register does not take). A whole annuity on the way in
    and the days held on the way out would charge two years for one year of holding.
    """
    if asset.is_void or not asset.is_depreciable:
        return {}
    first = _first_charge_year(asset)
    last = _last_charge_year(asset)
    if first > last:
        return {}

    annual = annual_depreciation(asset)
    fraction = _pro_rata_fraction(asset)
    acq_year = asset.closing.year_of(asset.acquisition_date)
    max_depreciable = asset.net_acquisition_cost - asset.residual_value
    disposal_year = asset.closing.year_of(asset.disposal_date) if asset.disposal_date else None

    charges: dict[int, Decimal] = {}
    accumulated = asset.prior_accumulated_depreciation
    for year in range(first, last + 1):
        if disposal_year is not None and year > disposal_year:
            break
        remaining = max_depreciable - accumulated
        if remaining <= Decimal("0"):
            break
        if year == acq_year and asset.prior_accumulated_through_year == 0:
            expense = (annual * fraction).quantize(Decimal("0.01"))
        else:
            expense = annual
        if year == last:
            # End of the asset's life: charge whatever is left, so it lands
            # exactly on cost − residual with nothing stranded.
            expense = remaining
        if disposal_year is not None and year == disposal_year:
            # Pro rata to the transfer date — overrides the final-year plug:
            # a sold asset is never plugged to its full base. Whole annuities
            # leave nothing to the year the asset is no longer there at its close.
            expense = (
                Decimal("0")
                if asset.full_first_year
                else (annual * _disposal_held_fraction(asset)).quantize(Decimal("0.01"))
            )
        charge = min(expense, remaining)
        if charge <= Decimal("0"):
            break
        charges[year] = charge
        accumulated += charge
    return charges


def depreciation_for_year(asset: FixedAsset, year: int) -> Decimal:
    """Depreciation expense in a financial year, pro rata temporis.

    The acquisition year is prorated by the number of remaining days in the
    year; the last chargeable year absorbs the complement so total depreciation
    equals cost minus residual exactly.  Returns zero for years before the
    first chargeable year, after the useful life ends, after disposal, or when
    the asset is voided.  Read straight off :func:`_yearly_charges`.
    """
    return _yearly_charges(asset).get(year, Decimal("0"))


def accumulated_depreciation(asset: FixedAsset, as_of_year: int) -> Decimal:
    """Total depreciation as of year-end ``as_of_year``, pro rata temporis.

    ``prior_accumulated_depreciation`` plus every charge in
    :func:`_yearly_charges` up to and including ``as_of_year`` — so this is the
    running sum of exactly what :func:`depreciation_for_year` reports, and the
    two cannot drift apart.  Capped at (cost − residual), zero on voided
    assets, and FROZEN at the disposal year (a sold asset stops depreciating).
    """
    if asset.is_void:
        return Decimal("0")
    if not asset.is_depreciable:
        return asset.prior_accumulated_depreciation
    if as_of_year < asset.closing.year_of(asset.acquisition_date):
        return Decimal("0")
    max_depreciable = asset.net_acquisition_cost - asset.residual_value
    total = asset.prior_accumulated_depreciation + sum(
        (charge for year, charge in _yearly_charges(asset).items() if year <= as_of_year),
        Decimal("0"),
    )
    return min(total, max_depreciable)


def depreciation_schedule(asset: FixedAsset) -> list[DepreciationScheduleRow]:
    """Full year-by-year schedule for a single asset, pro rata temporis.

    For carry-over assets the first row reflects ``prior_accumulated_depreciation``
    as the opening accumulated balance at the end of
    ``prior_accumulated_through_year``; subsequent rows add the annual charge.
    For greenfield assets the schedule starts at acquisition year with the
    prorated first-year charge and includes a tail year for the complement.

    Rows come straight from :func:`_yearly_charges`, so the schedule shown on
    the register always adds up to what the P&L charges and the balance sheet
    accumulates.
    """
    if not asset.is_depreciable:
        return []

    max_depreciable = asset.net_acquisition_cost - asset.residual_value
    rows: list[DepreciationScheduleRow] = []
    accumulated = min(asset.prior_accumulated_depreciation, max_depreciable)

    if asset.prior_accumulated_through_year > 0:
        rows.append(
            DepreciationScheduleRow(
                year=asset.prior_accumulated_through_year,
                annual_depreciation=Decimal("0"),
                accumulated=accumulated,
                net_book_value=asset.net_acquisition_cost - accumulated,
            )
        )

    for year, expense in sorted(_yearly_charges(asset).items()):
        accumulated += expense
        rows.append(
            DepreciationScheduleRow(
                year=year,
                annual_depreciation=expense,
                accumulated=accumulated,
                net_book_value=asset.net_acquisition_cost - accumulated,
            )
        )
    return rows


def _full_exercise(closing: Closing, from_date: str, to_date: str) -> int:
    """The exercise a window covers, which must run from its first to its last day."""
    year = closing.year_of(to_date)
    if (from_date, to_date) != closing.bounds(year):
        msg = (
            "depreciation_for_period currently requires a single full financial "
            f"year (got {from_date}..{to_date})."
        )
        raise ValidationError(msg)
    return year


def depreciation_for_period(
    conn: Connection,
    from_date: str,
    to_date: str,
) -> list[DepreciationPeriod]:
    """Per-asset depreciation expense for a full financial year.

    The range must cover one exercise, from its first to its last day.
    Individual assets apply pro rata temporis in their acquisition year.
    """
    year = _full_exercise(load_closing(conn), from_date, to_date)
    results: list[DepreciationPeriod] = []
    for asset in list_assets(conn):
        expense = depreciation_for_year(asset, year)
        if expense != Decimal("0"):
            results.append(
                DepreciationPeriod(
                    asset_id=asset.id,
                    label=asset.label,
                    depreciation_account=asset.depreciation_account,
                    accumulated_account=asset.accumulated_account,
                    expense=expense,
                )
            )
    return results


@dataclass(frozen=True)
class _BookedDepreciation:
    """The depreciation one journal entry books."""

    date: str
    #: Per expense account (63x), its net debit.
    charged: dict[str, Decimal]
    #: Per accumulated account (2x9), what it books there.
    landed: dict[str, Decimal]


def _put(
    amount: Decimal,
    accounts: Collection[str],
    room: dict[str, Decimal],
    spread: dict[str, Decimal],
) -> Decimal:
    """Put an amount on accounts, in the order of the chart, each up to its room.

    Adds it to ``spread``, takes it off ``room``, and returns what found no room.
    """
    zero = Decimal("0")
    for account in sorted(accounts):
        part = max(zero, min(room[account], amount))
        room[account] -= part
        spread[account] = spread.get(account, zero) + part
        amount -= part
    return amount


def _booked_depreciation(
    conn: Connection, assets: list[FixedAsset], to_date: str
) -> list[_BookedDepreciation]:
    """The depreciation the entries up to a date book on the register's 63x accounts.

    The 63x lines of an entry say how much it books, its 2x9 lines where. In a
    dotation, its correction or a move between two 2x9 accounts the two agree. In the
    entry of a sale they do not: that debit takes the sold asset's depreciation off
    its 2x9 account, and books none beyond what the same entry charges to 63x.

    An entry that sells assets on several accounts and charges their last months on
    one 63x line gives each account its own assets' share, as the register plans it
    for the exercise of their sale. Whatever the register cannot share stays on the
    first of them, where « Fixed-asset register vs balance sheet » names it.

    Opening (OUV) entries are left out: they carry a prior system's balances, which
    the register holds as ``prior_accumulated_depreciation``.
    """
    zero = Decimal("0")
    expense = {a.depreciation_account for a in assets}
    contra_of = {a.asset_account: a.accumulated_account for a in assets}
    accumulated = {a.accumulated_account for a in assets}
    closing = assets[0].closing
    #: ``{(exercise, accumulated account): the register's charge of that exercise}`` for
    #: the assets sold in it: what an entry that sells them charges for their last months.
    last_months: dict[tuple[int, str], Decimal] = {}
    for a in assets:
        if a.disposal_date:
            year = closing.year_of(a.disposal_date)
            key = (year, a.accumulated_account)
            last_months[key] = last_months.get(key, zero) + _yearly_charges(a).get(year, zero)
    codes = expense | accumulated | contra_of.keys()
    entries: dict[int, tuple[str, dict[str, Decimal]]] = {}
    for r in conn.execute(
        "SELECT je.id, je.entry_date, jel.account_code, jel.debit, jel.credit "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE (jel.account_code IN ({','.join('?' for _ in codes)}) "
        f"OR (jel.account_code < '28' AND {contra_account_sql('jel.account_code')})) "
        "AND je.journal_code != 'OUV' AND je.entry_date <= ? "
        "ORDER BY je.entry_date, je.id",
        [*sorted(codes), to_date],
    ).fetchall():
        _, lines = entries.setdefault(r["id"], (r["entry_date"], {}))
        net = Decimal(r["debit"] or "0") - Decimal(r["credit"] or "0")
        lines[r["account_code"]] = lines.get(r["account_code"], zero) + net

    booked: list[_BookedDepreciation] = []
    for date, lines in entries.values():
        charged = {a: net for a, net in lines.items() if a in expense}
        landed = {a: -net for a, net in lines.items() if a in accumulated or is_contra_account(a)}
        total = sum(charged.values(), zero)
        if sum(landed.values(), zero) != total:
            # What the entry charges itself goes to the accounts it credits, and the rest
            # to the accounts of the assets it sells: each its own assets' last months.
            sold = sorted(
                {a for a, amount in landed.items() if amount < 0}
                or {contra_of[a] for a, net in lines.items() if a in contra_of and net < 0}
            )
            credited, landed = landed, {}
            rest = _put(total, credited, credited, landed)
            if len(sold) > 1:
                year = closing.year_of(date)
                share = {a: last_months.get((year, a), zero) for a in sold}
                rest = _put(rest, sold, share, landed)
            for account in sold[:1]:
                landed[account] = landed.get(account, zero) + rest
        booked.append(_BookedDepreciation(date, charged, landed))
    return booked


class _TopUps:
    """The depreciation the register plans and the journal does not book.

    One reading of both for the income statement, the balance sheet and the ledger's
    ``AMO`` rows. What an income statement adds (:attr:`charged`) is what the balance
    sheet carries from then on (:meth:`accumulated`): that total is never computed a
    second time, so no entry can set the two sides apart.
    """

    def __init__(self, conn: Connection, to_date: str) -> None:
        self.closing = load_closing(conn)
        assets = list_assets(conn)
        self._plans = [(asset, _yearly_charges(asset)) for asset in assets]
        self._booked = _booked_depreciation(conn, assets, to_date) if assets else []
        #: ``{exercise: {expense account: amount}}``, what each income statement adds:
        #: ``max(0, planned − max(0, booked))``. An exercise with no charge is absent.
        self.charged = self._charged()

    def _charged(self) -> dict[int, dict[str, Decimal]]:
        zero = Decimal("0")
        planned: dict[int, dict[str, Decimal]] = {}
        for asset, charges in self._plans:
            for year, charge in charges.items():
                by_account = planned.setdefault(year, {})
                by_account[asset.depreciation_account] = (
                    by_account.get(asset.depreciation_account, zero) + charge
                )
        booked: dict[tuple[int, str], Decimal] = {}
        for entry in self._booked:
            for account, amount in entry.charged.items():
                key = (self.closing.year_of(entry.date), account)
                booked[key] = booked.get(key, zero) + amount
        return {
            year: {
                account: max(zero, amount - max(zero, booked.get((year, account), zero)))
                for account, amount in by_account.items()
            }
            for year, by_account in planned.items()
        }

    def accumulated(self, as_of_date: str) -> dict[str, Decimal]:
        """What the balance sheet carries at a date, per accumulated account.

        The total is what the income statements of the exercises closed by then added.
        What an expense account added goes to the accounts of its own assets, each up to
        what it is short of (:meth:`_short`) within what its assets plan, then to any
        other account short within its plan; only then beyond a plan (an entry took
        depreciation off the account), and what is still left to its own first account.

        Within the plans first, so each account takes what its own assets are short of
        whenever that adds up to what the income statements added: the split the former
        rule gave every sheet it balanced, those of the years already deposited included
        (« A rule changed after a deposit keeps its old form », ``design/core-principles.md``).
        """
        zero = Decimal("0")
        last = self.closing.year_of(as_of_date)
        if as_of_date < self.closing.end(last):
            last -= 1  # the exercise is not over: its depreciation is not counted yet
        added: dict[str, Decimal] = {}
        for year, by_account in self.charged.items():
            if year <= last:
                for expense, amount in by_account.items():
                    added[expense] = added.get(expense, zero) + amount
        accounts_of: dict[str, set[str]] = {}
        for asset, charges in self._plans:
            if any(year <= last for year in charges):
                accounts_of.setdefault(asset.depreciation_account, set()).add(
                    asset.accumulated_account
                )

        planned, short = self._short(last, as_of_date)
        due = {account: min(max(s, zero), planned[account]) for account, s in short.items()}
        beyond = {account: s - due[account] for account, s in short.items()}
        spread: dict[str, Decimal] = {}
        left = {
            expense: _put(amount, accounts_of[expense], due, spread)
            for expense, amount in sorted(added.items())
        }
        for expense, amount in left.items():
            rest = _put(amount, due, due, spread)
            rest = _put(rest, beyond, beyond, spread)
            spread[min(accounts_of[expense])] += rest  # booked elsewhere, or twice
        return {account: amount for account, amount in spread.items() if amount != zero}

    def _short(self, last: int, as_of_date: str) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        """Per accumulated account, the charges up to an exercise, and those no entry books.

        The second is negative where the entries up to the date book more than the
        register plans, and above the first where they took depreciation off.
        """
        zero = Decimal("0")
        planned: dict[str, Decimal] = {}
        counted_after: dict[str, int] = {}
        for asset, charges in self._plans:
            charge = sum((c for year, c in charges.items() if year <= last), zero)
            if charge == zero:
                continue
            account = asset.accumulated_account
            planned[account] = planned.get(account, zero) + charge
            # What a prior system charged is in ``prior_accumulated_depreciation``: an
            # OD that repeats it in the journal books none of the charges counted here.
            prior = asset.prior_accumulated_through_year
            counted_after[account] = min(counted_after.get(account, prior), prior)

        booked = dict.fromkeys(planned, zero)
        under_way = dict.fromkeys(planned, zero)
        for entry in self._booked:
            if entry.date > as_of_date:
                continue
            year = self.closing.year_of(entry.date)
            into = under_way if year > last and any(entry.charged.values()) else booked
            for account, amount in entry.landed.items():
                if account in planned and year > counted_after[account]:
                    into[account] += amount
        # The exercise under way charges itself with what it books. Below zero, it takes
        # back what an earlier one booked too much.
        return planned, {
            account: charge - booked[account] - min(under_way[account], zero)
            for account, charge in planned.items()
        }


def depreciation_shortfall_by_account(
    conn: Connection,
    from_date: str,
    to_date: str,
) -> dict[str, Decimal]:
    """Register-expected depreciation NOT yet booked, per expense account.

    Under the booked-OD convention the year-end 63x dotation lives in the
    journal, so report-time injection must only top up whatever the journal
    does not carry yet — otherwise a booked OD would double-count against the
    full injection: per account ``max(0, expected − max(0, booked))``, where
    ``booked`` is the net non-OUV journal debit in the same window.  Same
    full-financial-year contract as :func:`depreciation_for_period`.

    With nothing booked this equals the per-account aggregation of
    :func:`depreciation_for_period` exactly (the pure injection of
    register-only books).  Over-booked or net-credit
    journal balances never inject a negative top-up — the "Fixed-asset
    depreciation booked" audit check is responsible for surfacing those
    mismatches.
    """
    top_ups = _TopUps(conn, to_date)
    return top_ups.charged.get(_full_exercise(top_ups.closing, from_date, to_date), {})


# Synthetic journal code for register-derived amortisation top-ups.  Mirrors
# POS (positions) and TVA (VAT expansion): never a real journal_entries row,
# always present in account_ledger / trial balance / journal export so display
# and download cannot diverge.
DERIVED_DEPRECIATION_JOURNAL = "AMO"


@dataclass(frozen=True)
class DerivedDepreciationAtom:
    """One synthetic debit or credit top-up from the fixed-asset register.

    Balanced per year: the sum of expense-account debits equals the sum of
    accumulated-account net credits.  ``source`` is always ``"depreciation"`` so
    UI markers match position/VAT synthetic rows.
    """

    year: int
    entry_date: str
    account_code: str
    debit: Decimal
    credit: Decimal
    description: str
    source: str = "depreciation"
    journal_code: str = DERIVED_DEPRECIATION_JOURNAL


def _full_years_in_window(
    closing: Closing,
    from_date: str | None,
    to_date: str | None,
) -> list[int]:
    """Financial years that lie wholly inside ``[from_date, to_date]``.

    Same contract as the P&L shortfall loop: a partial-year window injects
    nothing (depreciation is year-granular).  An open start (``from_date``
    None) includes every year ending on or before ``to_date`` back to a
    generous floor — empty shortfalls cost nothing and are dropped.
    """
    if to_date is None:
        return []
    end_year = closing.year_of(to_date)
    if closing.end(end_year) > to_date:
        end_year -= 1
    if end_year < 1900:
        return []
    if from_date is None:
        return list(range(end_year - 50, end_year + 1))
    return list(closing.exercises_within(from_date, to_date))


def derived_depreciation_atoms(
    conn: Connection,
    from_date: str | None,
    to_date: str | None,
    *,
    former: Collection[int] | None = None,
) -> list[DerivedDepreciationAtom]:
    """Balanced synthetic amortisation top-ups for each full year in the window.

    One atom per (year, account) with a shortfall — expense accounts as debits,
    accumulated accounts as credits, or as a debit where an entry of the year
    moves its depreciation to another account.  Empty when the window covers
    no full financial year or the journal already carries the full register
    charge.  Shared by the ledger, trial balance, ledger index, journal page
    and every export that reads those surfaces.

    ``former`` names the exercises read in the form before
    :data:`DEPRECIATION_AS_CHARGED`; by default the BNB-filed ones frozen without it
    (:func:`_former_years`). The integrity check names the year of an older snapshot.
    """
    atoms: list[DerivedDepreciationAtom] = []
    closing = load_closing(conn)
    years = _full_years_in_window(closing, from_date, to_date)
    if not years:
        return atoms
    top_ups = _TopUps(conn, closing.end(years[-1]))
    former = _former_years(conn) if former is None else frozenset(former)
    zero = Decimal("0")

    def carried(year: int) -> dict[str, Decimal]:
        """The balance sheet's rows at the end of an exercise, in the form it reads."""
        end = closing.end(year)
        if year in former:
            return _former_accumulated_by_account(conn, end)
        return top_ups.accumulated(end)

    for year in years:
        ye = closing.end(year)
        desc = M_(
            "Derived depreciation {year} — fixed asset register (unbooked top-up)",
            fr="Amortissement dérivé {year} — registre immobilisations"
            " (complément non comptabilisé)",
            year=year,
        )
        for account, amount in sorted(top_ups.charged.get(year, {}).items()):
            if amount == Decimal("0"):
                continue
            atoms.append(
                DerivedDepreciationAtom(
                    year=year,
                    entry_date=ye,
                    account_code=account,
                    debit=amount,
                    credit=Decimal("0"),
                    description=desc,
                )
            )
        if year in former:
            moved = _former_accumulated_charges(conn, year)
        else:
            # What the exercise adds to the balance sheet's rows: in total, its charge;
            # negative on an account whose depreciation an entry moves away.
            before, after = carried(year - 1), carried(year)
            moved = {
                account: after.get(account, zero) - before.get(account, zero)
                for account in sorted(before.keys() | after.keys())
            }
        for account, amount in moved.items():
            if amount == zero:
                continue
            atoms.append(
                DerivedDepreciationAtom(
                    year=year,
                    entry_date=ye,
                    account_code=account,
                    debit=max(-amount, Decimal("0")),
                    credit=max(amount, Decimal("0")),
                    description=desc,
                )
            )
    return atoms


def accumulated_by_account(conn: Connection, as_of_date: str) -> dict[str, Decimal]:
    """Accumulated depreciation the journal does not carry, per accumulated account.

    The synthetic rows the balance sheet adds to the ledger's own balances.  Their
    total is what the income statements up to ``as_of_date`` added
    (:func:`depreciation_shortfall_by_account`), and each account takes the charges
    of its assets that no entry books on it.  ``prior_accumulated_depreciation`` is
    not in it: the opening entry carries it.

    A **sold** asset stays in it for what those income statements added while it was
    held.  The entry of the sale debits the 2x9 account for all of its depreciation,
    booked or left to the register; this row is what that debit takes off, and the
    account ends at zero.  An entry that takes off another amount leaves the
    difference on the account, where "Fixed-asset register vs balance sheet" finds it.

    An exercise deposited at the BNB with a snapshot frozen before this rule keeps the
    rows it was deposited with (:func:`_former_accumulated_by_account`): they balanced,
    and this rule keeps their total, but it may split it otherwise over two accounts of
    two rubrics (``design/core-principles.md``).
    """
    if load_closing(conn).year_of(as_of_date) in _former_years(conn):
        return _former_accumulated_by_account(conn, as_of_date)
    return _TopUps(conn, as_of_date).accumulated(as_of_date)


#: The name ``year_close.SNAPSHOT_RULES`` knows this rule by: the balance sheet's derived
#: depreciation is what the income statements charged (:class:`_TopUps`).
DEPRECIATION_AS_CHARGED = "depreciation_as_charged"


def _former_years(conn: Connection) -> frozenset[int]:
    """The BNB-filed years frozen before :data:`DEPRECIATION_AS_CHARGED`: they keep the
    former rows (« A rule changed after a deposit keeps its old form »)."""
    from komptine.year_close import old_form_years

    return old_form_years(conn, DEPRECIATION_AS_CHARGED)


def _former_journal_net_debit(
    conn: Connection, accounts: Collection[str], from_date: str | None, to_date: str
) -> dict[str, Decimal]:
    """Net non-OUV journal debit per account, ``entry_date`` within the bounds given."""
    codes = sorted(set(accounts))
    if not codes:
        return {}
    clause, params = "", [*codes, to_date]
    if from_date is not None:
        clause, params = " AND je.entry_date >= ?", [*params, from_date]
    totals: dict[str, Decimal] = {}
    for r in conn.execute(
        "SELECT jel.account_code, jel.debit, jel.credit "
        "FROM journal_entry_lines jel JOIN journal_entries je ON je.id = jel.entry_id "
        f"WHERE jel.account_code IN ({','.join('?' for _ in codes)}) "
        f"AND je.journal_code != 'OUV' AND je.entry_date <= ?{clause}",
        params,
    ).fetchall():
        totals[r["account_code"]] = (
            totals.get(r["account_code"], Decimal("0"))
            + Decimal(r["debit"] or "0")
            - Decimal(r["credit"] or "0")
        )
    return totals


def _former_accumulated_by_account(conn: Connection, as_of_date: str) -> dict[str, Decimal]:
    """The balance sheet's derived 2x9 rows as they were computed before this rule.

    Per account, the register's depreciation of the assets still held, less what non-OUV
    entries credit to it after the account's earliest ``prior_accumulated_through_year``,
    held within ``[0, derived]``. A sold asset counts no more.
    """
    closing = load_closing(conn)
    last = closing.year_of(as_of_date)
    if as_of_date < closing.end(last):
        last -= 1
    zero = Decimal("0")
    derived: dict[str, Decimal] = {}
    counted_after: dict[str, int] = {}
    for asset in list_assets(conn):
        if asset.disposal_date and asset.disposal_date <= as_of_date:
            continue
        amount = accumulated_depreciation(asset, last) - asset.prior_accumulated_depreciation
        if amount == zero:
            continue
        account = asset.accumulated_account
        derived[account] = derived.get(account, zero) + amount
        prior = asset.prior_accumulated_through_year
        counted_after[account] = min(counted_after.get(account, prior), prior)
    booked: dict[str, Decimal] = {}
    for prior in sorted(set(counted_after.values())):
        accounts = [a for a, p in counted_after.items() if p == prior]
        start = closing.start(prior + 1) if prior > 0 else None
        booked.update(_former_journal_net_debit(conn, accounts, start, as_of_date))
    rows: dict[str, Decimal] = {}
    for account, amount in derived.items():
        left = amount
        if amount > zero:
            left = amount - min(max(-booked.get(account, zero), zero), amount)
        if left != zero:
            rows[account] = left
    return rows


def _former_accumulated_charges(conn: Connection, year: int) -> dict[str, Decimal]:
    """The ledger's former ``AMO`` credits of an exercise, per accumulated account.

    ``max(0, planned − booked credit)`` over the exercise, with the register's charge of
    the year planned (the last months of an asset sold in it included).
    """
    start, end = load_closing(conn).bounds(year)
    zero = Decimal("0")
    planned: dict[str, Decimal] = {}
    for d in depreciation_for_period(conn, start, end):
        planned[d.accumulated_account] = planned.get(d.accumulated_account, zero) + d.expense
    booked = _former_journal_net_debit(conn, planned.keys(), start, end)
    return {
        account: max(zero, amount - max(zero, -booked.get(account, zero)))
        for account, amount in sorted(planned.items())
    }


@dataclass(frozen=True)
class FixedAssetImportResult:
    inserted: int
    warnings: list[str]


# A yes/no column of the opening table, as a spreadsheet writes it.
_CSV_FLAG = {
    "": False,
    "0": False,
    "false": False,
    "no": False,
    "1": True,
    "true": True,
    "yes": True,
}


def import_register_csv(
    conn: Connection,
    csv_path: Path,
) -> FixedAssetImportResult:
    """Import an opening tableau d'amortissement CSV.

    Expected columns (header row):
    ``label,asset_account,depreciation_account,accumulated_account,``
    ``acquisition_date,acquisition_cost,useful_life_years,residual_value,notes``

    ``residual_value`` and ``notes`` are optional, and so is ``full_first_year``
    (``1``/``true``/``yes`` for a whole first annuity, a sole proprietor's choice).
    """
    inserted = 0
    warnings: list[str] = []

    required = {
        "label",
        "asset_account",
        "depreciation_account",
        "accumulated_account",
        "acquisition_date",
        "acquisition_cost",
        "useful_life_years",
    }
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise ValidationError("Empty CSV")
        missing = required - set(reader.fieldnames)
        if missing:
            raise ValidationError(f"Missing required columns: {sorted(missing)!r}")

        for row_num, row in enumerate(reader, start=2):
            try:
                first_year = (row.get("full_first_year") or "").strip().lower()
                if first_year not in _CSV_FLAG:
                    raise ValidationError(
                        f"full_first_year {first_year!r}: 1, true or yes, 0, false or no, or empty"
                    )
                add_asset(
                    conn,
                    label=row["label"].strip(),
                    asset_account=row["asset_account"].strip(),
                    depreciation_account=row["depreciation_account"].strip(),
                    accumulated_account=row["accumulated_account"].strip(),
                    acquisition_date=row["acquisition_date"].strip(),
                    acquisition_cost=Decimal(row["acquisition_cost"].strip()),
                    useful_life_years=int(row["useful_life_years"].strip()),
                    residual_value=Decimal((row.get("residual_value") or "0").strip() or "0"),
                    depreciation_rate=(
                        Decimal((row.get("depreciation_rate") or "").strip())
                        if (row.get("depreciation_rate") or "").strip()
                        else None
                    ),
                    notes=(row.get("notes") or "").strip() or None,
                    deduction_category=(row.get("deduction_category") or "").strip() or None,
                    full_first_year=_CSV_FLAG[first_year],
                )
                inserted += 1
            except (ValidationError, ValueError) as e:
                warnings.append(f"Line {row_num}: {e}")

    return FixedAssetImportResult(inserted=inserted, warnings=warnings)


# PCMN P&L depreciation account by asset class
_DEPRECIATION_EXPENSE: dict[str, str] = {
    "20": "6300",
    "21": "6301",
    "22": "6302",
    "23": "6302",
    "24": "6302",
    "25": "6302",
    "26": "6302",
    "27": "6302",
}


def depreciation_accounts_for(asset_account: str) -> tuple[str, str]:
    """Derive (depreciation_account, accumulated_account) from an asset account code.

    Per PCMN footnote 6 (CNC/CBN), sub-accounts ending in 9 hold accumulated
    depreciation within the same asset class (e.g. 221 → 2219, 240 → 2409)."""
    prefix = asset_account[:2]
    expense = _DEPRECIATION_EXPENSE.get(prefix)
    if expense is None:
        raise ValidationError(f"No depreciation mapping for asset account {asset_account!r}")
    accumulated = asset_account + "9"
    return expense, accumulated


@dataclass(frozen=True)
class PendingFixedAsset:
    """A journal entry debit to a class 2 account that has no fixed_assets row yet."""

    bank_transaction_id: int
    entry_id: int
    entry_date: str
    description: str
    account_code: str
    amount: Decimal
    counterparty: str | None
    document_id: str | None


def pending_fixed_assets(conn: Connection) -> list[PendingFixedAsset]:
    """Find journal entry debits to depreciable fixed-asset accounts (PCMN
    classes 20-27, excluding the 2x9 accumulated-depreciation contras) that are
    not yet registered in the fixed_assets table.

    Class 28 (financial fixed assets -- loans to affiliated companies,
    participations) is deliberately excluded: it is a balance-sheet fixed asset
    but non-depreciable (no _DEPRECIATION_EXPENSE mapping), so it must not be
    offered as a depreciable-asset acquisition.

    A debit on a contra (``accounts.is_contra_account``: 2409, 2419 as well
    as the older 2x9) is a disposal or a write-back, never an acquisition.

    These are bank-sourced acquisitions awaiting user input for lifetime."""
    from komptine.accounts import depreciable_asset_sql

    rows = conn.execute(
        "SELECT je.bank_transaction_id, je.id AS entry_id, je.entry_date, "
        "       je.description, jel.id AS line_id, jel.account_code, "
        "       jel.debit AS amount, bt.counterparty_name "
        "FROM journal_entry_lines jel "
        "JOIN journal_entries je ON jel.entry_id = je.id "
        "LEFT JOIN bank_transactions bt ON bt.id = je.bank_transaction_id "
        # Documents resolved separately (journal.line_documents): joining
        # allocations here listed an acquisition once per allocated document
        # on a transaction settling several invoices.
        "WHERE jel.debit > '0' "
        # Depreciable classes only (20-27, mirroring _DEPRECIATION_EXPENSE).
        # Class 28 (financial fixed assets: loans to affiliated companies,
        # participations) is a balance-sheet fixed asset but is NON-depreciable
        # (no _DEPRECIATION_EXPENSE mapping), so it must never be offered as a
        # pending depreciable-asset acquisition.
        f"  AND {depreciable_asset_sql('jel.account_code')} "
        "  AND je.bank_transaction_id IS NOT NULL "
        "  AND je.bank_transaction_id NOT IN "
        "    (SELECT bank_transaction_id FROM fixed_assets "
        "     WHERE bank_transaction_id IS NOT NULL AND is_void = 0) "
        "ORDER BY je.entry_date, je.id"
    ).fetchall()

    from komptine.journal import line_documents

    docs_by_line = line_documents(conn, [r["entry_id"] for r in rows])
    return [
        PendingFixedAsset(
            bank_transaction_id=r["bank_transaction_id"],
            entry_id=r["entry_id"],
            entry_date=r["entry_date"],
            description=r["description"],
            account_code=r["account_code"],
            amount=Decimal(str(r["amount"])),
            counterparty=r["counterparty_name"],
            document_id=next(iter(docs_by_line.get(r["line_id"], ())), None),
        )
        for r in rows
    ]

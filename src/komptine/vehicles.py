"""Vehicle register and CO2-based expense deductibility.

Belgian corporate tax law ties the income deductibility of vehicle expenses
to a formula based on fuel type and CO2 emissions (g/km).  Regimes, by the
ORDER date — the day a purchase was ordered or a lease contract signed (circular
2024/C/50), ``Vehicle.order_date``; not recorded, the acquisition date stands in:

1. Fossil/hybrid ordered before 01.07.2023: formula, floored at 50 % (40 % from
   200 g/km), capped at 100 %.
2. Fossil/hybrid ordered 01.07.2023–31.12.2025: the formula through the tax
   period starting in 2024, then unfloored and capped at 75 % / 50 % / 25 %
   (2025 / 2026 / 2027) and 0 % from 2028.  Ordered from 2026: 0 %.
3. Electric: 100 % until acquisition year 2026, then ramp-down to 67.5 %.

Each step applies to the taxable periods that BEGIN on or after 1 January of its year,
so one rate covers every cost of a period, a long first exercise's included:
:func:`period_start_year` is the one place that picks the year a rate is read by.

The vehicle register maps PCMN expense accounts (6120, 6140, 6141, …)
to individual vehicles.  ``vehicle_income_deductibility_overrides()``
returns per-account overrides that ``dna_report()`` uses in place of
the flat ``DNA_INCOME_DEDUCTIBILITY`` rates.

A car's DEPRECIATION is capped at the same rate, but it lands on a shared
dotation account (6302) no account mapping can claim.  A fixed asset therefore
names the vehicle it is (``fixed_assets.vehicle_id``) and
:func:`vehicle_depreciation_charges` returns its register depreciation per
year, which ``dna_report()`` limits at the vehicle's rate (BizTax 1205).

Plug-in hybrids (``plugin_hybrid_*``) carry two rates: fossil fuel has its own
cap, every other car cost follows the regime of the order date.  Fuel is told
apart by account (:data:`FUEL_ACCOUNT_PREFIXES`).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field, replace
from decimal import Decimal

from komptine.db import Connection, Row
from komptine.exceptions import KomptineError, ValidationError
from komptine.exercise import load_closing
from komptine.i18n import M_
from komptine.locked_years import FILED_PROVISION_WAY_OUT, holds

logger = logging.getLogger("komptine.vehicles")

ZERO = Decimal("0")
_Q = Decimal("0.01")
_ONE = Decimal("1")

#: ``hybrid_*`` is a non-plug-in (self-charging) hybrid: a fossil car for art. 66.
#: ``plugin_hybrid_*`` is a plug-in hybrid (PHEV), which has its own regime.
PLUGIN_HYBRID_FUEL_TYPES = frozenset({"plugin_hybrid_diesel", "plugin_hybrid_gasoline"})

VALID_FUEL_TYPES = frozenset(
    {"diesel", "gasoline", "electric", "hybrid_diesel", "hybrid_gasoline"}
    | PLUGIN_HYBRID_FUEL_TYPES
)

#: Accounts that carry FOSSIL FUEL. A plug-in hybrid's fuel has its own art. 66
#: cap, distinct from the rate of its other costs; for every other fuel type the
#: two rates coincide and this makes no difference.
FUEL_ACCOUNT_PREFIXES: tuple[str, ...] = ("6140",)

#: Label of the row that takes the user's benefit in kind out of a car's
#: art. 66 base (art. 66 §3 3°), in the DNA report and the vehicle breakdown.
BENEFIT_REDUCTION_LABEL = M_(
    "Benefit in kind taxed on the user — outside the limitation base (art. 66 §3 3° CIR92)",
    fr="Avantage de toute nature imposé chez l'utilisateur — hors base de limitation "
    "(art. 66 §3 3° CIR92)",
)


def is_fuel_account(account_code: str) -> bool:
    """Whether ``account_code`` holds fossil fuel (see :data:`FUEL_ACCOUNT_PREFIXES`)."""
    return account_code.startswith(FUEL_ACCOUNT_PREFIXES)


# Electric vehicle deductibility ramp-down by acquisition year (Art. 198bis CIR/92)
_ELECTRIC_DEDUCTIBILITY: dict[int, Decimal] = {
    2027: Decimal("0.95"),
    2028: Decimal("0.90"),
    2029: Decimal("0.825"),
    2030: Decimal("0.75"),
}
_ELECTRIC_FLOOR = Decimal("0.675")  # 2031+

# Art. 66 §1 CIR92 as amended by the loi du 25.11.2021 (« verdissement »),
# for companies via art. 198bis.  The ORDER date decides the regime; komptine
# holds the acquisition date and uses it as the order date's proxy.
#
# * Ordered before 01.07.2023: the CO2 formula, floored at 50 % (40 % from
#   200 g/km), capped at 100 %, for as long as the car is held.
# * Ordered 01.07.2023–31.12.2025 (not zero-emission): the same formula through
#   the tax period starting in 2024; then, WITHOUT the floor, capped at 75 %
#   (2025), 50 % (2026, art. 550), 25 % (2027) and 0 % from 2028.
# * Ordered from 01.01.2026 (not zero-emission): 0 %.
# * A plug-in hybrid bought from 01.01.2023: fossil fuel at most 50 % (art. 66
#   §1 al. 5), every other cost at the rate above.
# The relief for plug-in hybrids of the loi du 18.12.2025 was enacted for
# individuals only — art. 198bis keeps companies out of it.
_PHASE_OUT_ORDERED_FROM = "2023-07-01"
_PHASE_OUT_ORDERED_THROUGH = "2025-12-31"
#: By the calendar year the tax period STARTS in (:func:`period_start_year`).
_PHASE_OUT_CAPS: dict[int, Decimal] = {
    2025: Decimal("0.75"),
    2026: Decimal("0.50"),
    2027: Decimal("0.25"),
}
_PHASE_OUT_FIRST_CAPPED_YEAR = min(_PHASE_OUT_CAPS)
#: The 0 % of a car ordered from 1 January 2026 (loi du 25.11.2021, art. 3, 5°) is in force,
#: by art. 12 of that law, for the taxable periods that begin on or after 1 January 2026.
_ORDERED_FROM_2026_ZERO_FIRST_PERIOD_YEAR = 2026
_PHEV_FUEL_FROM = "2023-01-01"
_PHEV_FUEL_CAP = Decimal("0.50")
#: Petrol, LPG and every hybrid take the 0,95 coefficient; diesel takes 1.
_DIESEL_FUEL_TYPES = frozenset({"diesel", "hybrid_diesel", "plugin_hybrid_diesel"})


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Vehicle:
    """A registered company vehicle."""

    id: str
    license_plate: str | None
    description: str
    fuel_type: str
    co2_gkm: int | None
    acquisition_date: str
    disposal_date: str | None
    is_active: bool
    #: The day it was ordered, or its lease contract signed. It decides the art. 66
    #: regime; None, the acquisition date stands in (:attr:`regime_date`).
    order_date: str | None = None

    @property
    def regime_date(self) -> str:
        """The date that places the car in a regime of the law of 25 November 2021."""
        return self.order_date or self.acquisition_date


def held_during(vehicle: Vehicle, from_date: str, to_date: str) -> bool:
    """Whether the company held *vehicle* at some point between two ISO dates.

    Acquired on or before ``to_date`` and not disposed of before ``from_date``:
    a car sold during the window was held in it.
    """
    return vehicle.acquisition_date <= to_date and (
        vehicle.disposal_date is None or vehicle.disposal_date >= from_date
    )


@dataclass(frozen=True)
class VehicleDnaRow:
    """One vehicle×account line in the vehicle DNA breakdown."""

    vehicle_id: str
    vehicle_description: str
    account_code: str
    account_label: str
    expense_amount: Decimal
    deductibility_pct: Decimal
    deductible_amount: Decimal
    non_deductible_amount: Decimal
    #: The fixed asset whose register depreciation this row limits, or None for
    #: a mapped expense account.
    asset_id: int | None = None


@dataclass(frozen=True)
class VehicleDepreciationCharge:
    """One vehicle-linked asset's depreciation in a year, and its art. 66 rate."""

    vehicle: Vehicle
    asset_id: int
    asset_label: str
    depreciation_account: str
    amount: Decimal
    deductibility_pct: Decimal

    @property
    def deductible_amount(self) -> Decimal:
        return (self.amount * self.deductibility_pct).quantize(_Q)

    @property
    def non_deductible_amount(self) -> Decimal:
        return self.amount - self.deductible_amount


@dataclass(frozen=True)
class VehicleDna:
    """Aggregate vehicle DNA result for a fiscal year."""

    year: int
    rows: list[VehicleDnaRow] = field(default_factory=list)
    total_expense: Decimal = ZERO
    total_deductible: Decimal = ZERO
    total_non_deductible: Decimal = ZERO


# ---------------------------------------------------------------------------
# Row conversion
# ---------------------------------------------------------------------------


def _row_to_vehicle(row: Row) -> Vehicle:
    return Vehicle(
        id=row["id"],
        license_plate=row["license_plate"],
        description=row["description"],
        fuel_type=row["fuel_type"],
        co2_gkm=row["co2_gkm"],
        acquisition_date=row["acquisition_date"],
        # update_vehicle stores what it is given: a blank date is no disposal, not a
        # sale before every year (held_during compares dates).
        disposal_date=row["disposal_date"] or None,
        is_active=bool(row["is_active"]),
        # A database that migration 502 has not reached has no such column yet: no order
        # date is recorded there, which is what None says. Writing one names the migration.
        # (`in row` would look among a Row's values, hence keys().)
        order_date=(row["order_date"] or None) if "order_date" in row.keys() else None,  # noqa: SIM118
    )


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def _check_fuel_and_co2(fuel_type: object, co2_gkm: object) -> None:
    """A fuel type komptine knows, a CO2 value for every car but an electric one, none for it.

    The art. 66 formula reads the CO2: without it a fossil car would read 0 g/km and be
    fully deductible.
    """
    if fuel_type not in VALID_FUEL_TYPES:
        raise ValidationError(f"Invalid fuel_type: {fuel_type!r}")
    if fuel_type != "electric" and co2_gkm is None:
        raise ValidationError("co2_gkm is required for non-electric vehicles")
    if fuel_type == "electric" and co2_gkm is not None:
        raise ValidationError("co2_gkm must be null for electric vehicles")


def _check_order_date(order_date: object, acquisition_date: object) -> None:
    """An order precedes its delivery: a later one is a field filled with the wrong date."""
    if order_date and str(order_date) > str(acquisition_date):
        raise ValidationError(
            f"order_date {order_date} is after the acquisition date {acquisition_date}: "
            "it is the day the car was ordered, or its lease contract signed"
        )


@holds("Changing the vehicle register", filed_way_out=FILED_PROVISION_WAY_OUT)
def add_vehicle(
    conn: Connection,
    *,
    description: str,
    fuel_type: str,
    acquisition_date: str,
    co2_gkm: int | None = None,
    license_plate: str | None = None,
    order_date: str | None = None,
    vehicle_id: str | None = None,
    _commit: bool = True,
) -> str:
    """Create a vehicle; callers using ``_commit=False`` commit with their audit row."""
    from komptine.exercise import require_calendar_year

    require_calendar_year(conn, "the vehicle register")
    _check_fuel_and_co2(fuel_type, co2_gkm)
    _check_order_date(order_date, acquisition_date)

    vid = vehicle_id or uuid.uuid4().hex[:12]
    conn.execute(
        "INSERT INTO vehicles (id, license_plate, description, fuel_type, co2_gkm, "
        "acquisition_date, order_date) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (vid, license_plate, description, fuel_type, co2_gkm, acquisition_date, order_date or None),
    )
    if _commit:
        conn.commit()
    return vid


def get_vehicle(conn: Connection, vehicle_id: str) -> Vehicle | None:
    """Fetch a single vehicle by ID."""
    row = conn.execute("SELECT * FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()
    if row is None:
        return None
    return _row_to_vehicle(row)


def list_vehicles(
    conn: Connection,
    *,
    include_inactive: bool = False,
    held_from: str | None = None,
    held_through: str | None = None,
) -> list[Vehicle]:
    """List vehicles, optionally only those held during a date window.

    ``held_from``/``held_through`` (ISO dates) keep only vehicles whose holding
    period overlaps the window: acquired on or before ``held_through`` and not
    disposed of before ``held_from``.  A fiscal-year view must exclude a vehicle
    the company did not yet own: it is not part of that year's register.  Both
    ``None`` (the default) returns every vehicle unchanged.

    With ``held_through``, each vehicle reads as it stood on that date: a
    disposal after it is not shown, so the car reads as still held.
    """
    conditions: list[str] = []
    params: list[str] = []
    if not include_inactive:
        conditions.append("is_active = 1")
    if held_through is not None:
        conditions.append("acquisition_date <= ?")
        params.append(held_through)
    if held_from is not None:
        conditions.append("(disposal_date IS NULL OR disposal_date = '' OR disposal_date >= ?)")
        params.append(held_from)
    query = "SELECT * FROM vehicles"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY acquisition_date"
    vehicles = [_row_to_vehicle(r) for r in conn.execute(query, params).fetchall()]
    if held_through is None:
        return vehicles
    return [
        replace(v, disposal_date=None, is_active=True)
        if v.disposal_date is not None and v.disposal_date > held_through
        else v
        for v in vehicles
    ]


@holds("Changing the vehicle register", filed_way_out=FILED_PROVISION_WAY_OUT)
def update_vehicle(
    conn: Connection, vehicle_id: str, *, _commit: bool = True, **fields: object
) -> None:
    """Update vehicle fields; the result keeps the fuel and CO2 rule of :func:`add_vehicle`."""
    allowed = {
        "license_plate",
        "description",
        "fuel_type",
        "co2_gkm",
        "acquisition_date",
        "disposal_date",
        "is_active",
        "order_date",
    }
    invalid = set(fields) - allowed
    if invalid:
        raise ValidationError(f"Invalid fields: {invalid}")
    if not fields:
        return

    if "fuel_type" in fields or "co2_gkm" in fields:
        # The vehicle as it will stand passes add_vehicle's rule.
        current = get_vehicle(conn, vehicle_id)
        if current is None:
            raise ValidationError(f"Vehicle {vehicle_id} not found")
        _check_fuel_and_co2(
            fields.get("fuel_type", current.fuel_type),
            fields.get("co2_gkm", current.co2_gkm),
        )

    if "order_date" in fields or "acquisition_date" in fields:
        current = get_vehicle(conn, vehicle_id)
        if current is None:
            raise ValidationError(f"Vehicle {vehicle_id} not found")
        fields = {**fields, "order_date": fields.get("order_date", current.order_date) or None}
        _check_order_date(
            fields["order_date"], fields.get("acquisition_date", current.acquisition_date)
        )

    sets = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [vehicle_id]
    conn.execute(f"UPDATE vehicles SET {sets} WHERE id = ?", vals)
    if _commit:
        conn.commit()


@holds("Changing the vehicle register", filed_way_out=FILED_PROVISION_WAY_OUT)
def delete_vehicle(
    conn: Connection, vehicle_id: str, *, username: str, _commit: bool = True
) -> None:
    """Delete a vehicle, its expense mappings and its asset links, all or nothing.

    Each linked asset is unlinked through the audited :func:`set_asset_vehicle`,
    so the asset's own history says when and why its depreciation stopped being
    capped at the car's art. 66 rate. The unlinks, their audit rows
    and the deletions are one transaction: a failure on the way rolls it back, so a
    refused deletion leaves every link, and the DNA they cap, as it was. With
    ``_commit=False`` the caller commits, after its own audit row.
    """
    try:
        linked = conn.execute(
            "SELECT id FROM fixed_assets WHERE vehicle_id = ? ORDER BY id", (vehicle_id,)
        ).fetchall()
        for row in linked:
            set_asset_vehicle(
                conn,
                row["id"],
                None,
                username=username,
                reason=f"vehicle {vehicle_id} deleted",
                _commit=False,
            )
        conn.execute("DELETE FROM vehicle_expense_mapping WHERE vehicle_id = ?", (vehicle_id,))
        conn.execute("DELETE FROM vehicles WHERE id = ?", (vehicle_id,))
    except Exception:
        conn.rollback()
        raise
    if _commit:
        conn.commit()


# ---------------------------------------------------------------------------
# Expense account mapping
# ---------------------------------------------------------------------------


@holds("Changing the vehicle register", filed_way_out=FILED_PROVISION_WAY_OUT)
def add_expense_account(
    conn: Connection, vehicle_id: str, account_code: str, *, _commit: bool = True
) -> None:
    """Map an expense account to a vehicle."""
    acct = conn.execute("SELECT code FROM accounts WHERE code = ?", (account_code,)).fetchone()
    if acct is None:
        raise ValidationError(f"Account {account_code!r} does not exist")

    veh = conn.execute("SELECT id FROM vehicles WHERE id = ?", (vehicle_id,)).fetchone()
    if veh is None:
        raise KomptineError(f"Vehicle {vehicle_id!r} not found")

    conn.execute(
        "INSERT OR IGNORE INTO vehicle_expense_mapping (account_code, vehicle_id) VALUES (?, ?)",
        (account_code, vehicle_id),
    )
    if _commit:
        conn.commit()


@holds("Changing the vehicle register", filed_way_out=FILED_PROVISION_WAY_OUT)
def remove_expense_account(
    conn: Connection, vehicle_id: str, account_code: str, *, _commit: bool = True
) -> None:
    """Remove an expense account mapping from a vehicle."""
    conn.execute(
        "DELETE FROM vehicle_expense_mapping WHERE vehicle_id = ? AND account_code = ?",
        (vehicle_id, account_code),
    )
    if _commit:
        conn.commit()


def list_expense_accounts(conn: Connection, vehicle_id: str) -> list[str]:
    """List expense account codes mapped to a vehicle."""
    rows = conn.execute(
        "SELECT account_code FROM vehicle_expense_mapping WHERE vehicle_id = ? "
        "ORDER BY account_code",
        (vehicle_id,),
    ).fetchall()
    return [r["account_code"] for r in rows]


# ---------------------------------------------------------------------------
# Fixed-asset link (the car's own depreciation)
# ---------------------------------------------------------------------------


@holds("Changing the vehicle register", filed_way_out=FILED_PROVISION_WAY_OUT)
def set_asset_vehicle(
    conn: Connection,
    asset_id: int,
    vehicle_id: str | None,
    *,
    username: str,
    reason: str,
    _commit: bool = True,
) -> None:
    """Say that fixed asset ``asset_id`` IS vehicle ``vehicle_id`` (None unlinks).

    A linked asset's register depreciation is capped at the vehicle's art. 66
    rate (BizTax 1205) by :func:`vehicle_depreciation_charges`. The link is
    non-financial metadata — it moves no balance, only the read-time DNA — so,
    like the art. 75 verdicts, it is not gated by the closed-year guard; it
    moves the declaration, so it is audited with a mandatory reason.
    """
    from komptine.audit import log_audit

    who = str(username or "").strip()
    if not who:
        raise ValidationError("set_asset_vehicle requires a username")
    why = str(reason or "").strip()
    if not why:
        raise ValidationError("set_asset_vehicle requires a reason")
    row = conn.execute(
        "SELECT id, vehicle_id FROM fixed_assets WHERE id = ?", (asset_id,)
    ).fetchone()
    if row is None:
        raise KomptineError(f"Fixed asset {asset_id} not found")
    if vehicle_id is not None and get_vehicle(conn, vehicle_id) is None:
        raise KomptineError(f"Vehicle {vehicle_id!r} not found")
    previous = row["vehicle_id"]
    if previous == vehicle_id:
        return
    conn.execute("UPDATE fixed_assets SET vehicle_id = ? WHERE id = ?", (vehicle_id, asset_id))
    log_audit(
        conn,
        who,
        "update",
        "fixed_asset",
        str(asset_id),
        {"vehicle_id": {"old": previous, "new": vehicle_id}, "reason": {"old": None, "new": why}},
    )
    if _commit:
        conn.commit()


def list_vehicle_assets(conn: Connection, vehicle_id: str) -> list[int]:
    """Ids of the (non-void) fixed assets linked to a vehicle."""
    rows = conn.execute(
        "SELECT id FROM fixed_assets WHERE vehicle_id = ? AND is_void = 0 ORDER BY id",
        (vehicle_id,),
    ).fetchall()
    return [r["id"] for r in rows]


def vehicle_depreciation_charges(conn: Connection, year: int) -> list[VehicleDepreciationCharge]:
    """Register depreciation of every vehicle-linked asset in calendar ``year``.

    Each charge carries the vehicle's non-fuel art. 66 rate of the taxable period
    ``year`` belongs to (:func:`car_rate_year`). The
    amount is the register's own figure for the year
    (:func:`komptine.fixed_assets.depreciation_for_year`) — the charge the P&L
    carries for that asset, booked or derived — so a year with no depreciation
    (before acquisition, after disposal or full depreciation) yields nothing.
    """
    from komptine.fixed_assets import depreciation_for_year, get_asset

    rows = conn.execute(
        "SELECT id, vehicle_id FROM fixed_assets "
        "WHERE vehicle_id IS NOT NULL AND is_void = 0 ORDER BY id"
    ).fetchall()
    if not rows:
        return []
    start_year = car_rate_year(conn, year, read_by=year)
    charges: list[VehicleDepreciationCharge] = []
    for r in rows:
        vehicle = get_vehicle(conn, r["vehicle_id"])
        if vehicle is None:
            raise KomptineError(f"Fixed asset {r['id']} names unknown vehicle {r['vehicle_id']!r}")
        asset = get_asset(conn, r["id"])
        amount = depreciation_for_year(asset, year).quantize(_Q)
        if amount == ZERO:
            continue
        charges.append(
            VehicleDepreciationCharge(
                vehicle=vehicle,
                asset_id=asset.id,
                asset_label=asset.label,
                depreciation_account=asset.depreciation_account,
                amount=amount,
                deductibility_pct=compute_vehicle_deductibility(vehicle, start_year),
            )
        )
    return charges


#: Label of the DNA row that limits a car's disposal loss (BizTax 1205).
DISPOSAL_LOSS_LABEL = M_(
    "Loss on a vehicle — non-deductible share (art. 66 §1 CIR92)",
    fr="Moins-value sur véhicule — quotité non déductible (art. 66 §1 CIR92)",
)


@dataclass(frozen=True)
class VehicleDisposal:
    """A vehicle-linked asset disposed of in a year, and how much of its result counts.

    Art. 66 §1 CIR92: a loss on a passenger car is deductible, and a gain
    taxable, only in the ratio of the depreciation fiscally accepted to the
    depreciation booked over the years the car was held — not at the car's
    rate of the disposal year. ``accepted`` is each year's register
    depreciation at the non-fuel rate of the taxable period that year belongs to
    (:func:`period_start_year`), the same atom the 1205 rows of those years
    deducted, so the ratio is what was actually allowed.
    """

    vehicle: Vehicle
    asset_id: int
    asset_label: str
    disposal_date: str
    proceeds: Decimal
    net_book_value: Decimal
    booked_depreciation: Decimal
    accepted_depreciation: Decimal
    #: The years whose depreciation was accepted at a 0 % the law leaves open
    #: (:func:`zero_rate_is_open`): the ratio, hence the limited result, reads it too.
    open_rate_years: tuple[int, ...] = ()

    @property
    def result(self) -> Decimal:
        """Gain (+) or loss (−) on the car alone: proceeds − net book value."""
        return (self.proceeds - self.net_book_value).quantize(_Q)

    @property
    def accepted_pct(self) -> Decimal:
        """The ratio, for display; the amounts below use the exact fraction."""
        return (self.accepted_depreciation / self.booked_depreciation).quantize(Decimal("0.0001"))

    @property
    def non_deductible_loss(self) -> Decimal:
        """The part of a loss added back on 1205 (zero for a gain)."""
        if self.result >= ZERO:
            return ZERO
        refused = self.booked_depreciation - self.accepted_depreciation
        return (-self.result * refused / self.booked_depreciation).quantize(_Q)

    @property
    def untaxed_gain(self) -> Decimal:
        """The part of a gain the ratio leaves untaxed (zero for a loss)."""
        if self.result <= ZERO:
            return ZERO
        refused = self.booked_depreciation - self.accepted_depreciation
        return (self.result * refused / self.booked_depreciation).quantize(_Q)


@dataclass(frozen=True)
class VehicleDisposals:
    """A year's car disposals: the ones computed, and what stops the others."""

    computed: tuple[VehicleDisposal, ...] = ()
    #: Human-readable reasons a disposal of the year cannot be limited yet
    #: (no price recorded, no depreciation booked) — the fill sheet's blockers.
    unresolved: tuple[str, ...] = ()


def vehicle_disposals(conn: Connection, year: int) -> VehicleDisposals:
    """Every vehicle-linked asset disposed of in calendar ``year``.

    The car's own result needs its own price (``fixed_asset_disposal_proceeds``
    — a disposal entry nets everything it sells). The net book value and the
    depreciation are the register's (:func:`komptine.fixed_assets.depreciation_for_year`
    honours the disposal date), so they are the figures the balance sheet and
    the earlier 1205 rows carried. A disposal without a recorded price, or with
    no depreciation booked (the ratio is undefined), is reported as unresolved
    rather than guessed.
    """
    from komptine.fixed_assets import (
        accumulated_depreciation,
        depreciation_for_year,
        get_asset,
        load_disposal_proceeds,
    )

    rows = conn.execute(
        "SELECT id, vehicle_id FROM fixed_assets WHERE vehicle_id IS NOT NULL AND is_void = 0 "
        "AND disposal_date >= ? AND disposal_date <= ? ORDER BY id",
        (f"{year}-01-01", f"{year}-12-31"),
    ).fetchall()
    if not rows:
        return VehicleDisposals()
    prices = load_disposal_proceeds(conn)
    computed: list[VehicleDisposal] = []
    unresolved: list[str] = []
    # Each year's rate year in THIS return (read_by=year: the disposal's own record decides
    # how the earlier years are read), and the actual start of its period, read once.
    rate_years: dict[int, int] = {}
    start_years: dict[int, int] = {}
    for r in rows:
        vehicle = get_vehicle(conn, r["vehicle_id"])
        if vehicle is None:
            raise KomptineError(f"Fixed asset {r['id']} names unknown vehicle {r['vehicle_id']!r}")
        asset = get_asset(conn, r["id"])
        price = prices.get(asset.id)
        if price is None:
            unresolved.append(
                f"Véhicule cédé le {asset.disposal_date} ({asset.label}, actif #{asset.id}) : "
                "prix de cession non enregistré (komptine fa set-disposal-proceeds) — la "
                "moins-value ou plus-value ne peut être limitée (art. 66 §1 CIR92)."
            )
            continue
        if asset.prior_accumulated_depreciation > ZERO:
            unresolved.append(
                f"Véhicule cédé le {asset.disposal_date} ({asset.label}, actif #{asset.id}) : "
                "amortissements antérieurs au registre, dont la quotité admise n'est pas "
                "connue — résultat de cession à traiter à la main."
            )
            continue
        booked = accepted = ZERO
        open_years: list[int] = []
        for y in range(int(asset.acquisition_date[:4]), year + 1):
            charge = depreciation_for_year(asset, y).quantize(_Q)
            if charge == ZERO:
                continue
            booked += charge
            if y not in rate_years:
                rate_years[y] = car_rate_year(conn, y, read_by=year)
                start_years[y] = period_start_year(conn, y)
            rate = compute_vehicle_deductibility(vehicle, rate_years[y])
            accepted += (charge * rate).quantize(_Q)
            # Whether the law's question is open goes by the actual start of the period,
            # whatever form this return keeps.
            if zero_rate_is_open(vehicle, start_years[y]):
                open_years.append(y)
        if booked == ZERO:
            unresolved.append(
                f"Véhicule cédé le {asset.disposal_date} ({asset.label}, actif #{asset.id}) : "
                "aucun amortissement comptabilisé, le rapport entre amortissements admis et "
                "comptabilisés n'est pas défini — résultat de cession à traiter à la main."
            )
            continue
        computed.append(
            VehicleDisposal(
                vehicle=vehicle,
                asset_id=asset.id,
                asset_label=asset.label,
                disposal_date=asset.disposal_date,
                proceeds=price.proceeds,
                net_book_value=(
                    asset.net_acquisition_cost - accumulated_depreciation(asset, year)
                ).quantize(_Q),
                booked_depreciation=booked,
                accepted_depreciation=accepted,
                open_rate_years=tuple(open_years),
            )
        )
    return VehicleDisposals(computed=tuple(computed), unresolved=tuple(unresolved))


#: Art. 66 §3 3° CIR92 (answer to PQ n° 1869): when a plug-in hybrid's fuel
#: and its other costs carry different rates, the benefit taxed on the user is
#: spread 30 % to fuel and 70 % to the other costs.
BENEFIT_FUEL_SHARE = Decimal("0.30")


@dataclass(frozen=True)
class BenefitReduction:
    """The part of a car's costs that leaves the art. 66 base: the benefit in
    kind taxed on its user (art. 66 §3 3°), and the add-back that goes with it."""

    base: Decimal
    non_deductible: Decimal


def benefit_base_reduction(
    vehicle: Vehicle,
    start_year: int,
    atn_amount: Decimal,
    *,
    fuel_costs: Decimal,
    other_costs: Decimal,
    added_back: tuple[Decimal, Decimal] | None = None,
) -> BenefitReduction:
    """How much of ``vehicle``'s art. 66 add-back the user's benefit removes, in the tax
    period whose rates ``start_year`` reads (:func:`car_rate_year`).

    Art. 66 §3 3°: the costs the percentage limits exclude the benefit in kind
    taxed on the user (and the user's own contribution) — so the 1206 share,
    computed on the gross benefit, is not also added back through 1205. Each
    part is capped at the costs it is allocated to: the base cannot go below
    zero.

    ``added_back`` is what the fuel costs and the other costs add back, each rounded as the
    return rounds it (:func:`car_costs_of`). Each category is capped by its own: a benefit
    over the whole of a category cancels exactly its add-back, and never more, so no cent of
    rounding takes 1205 below zero; a category whose costs are a refund (below zero) takes
    no part of the benefit, and its refund stays on 1205, whatever the other category
    takes. None for a return filed before the shares (``car_costs_shared_by_car``), which
    keeps its form.
    """
    r_fuel = compute_vehicle_deductibility(vehicle, start_year, fuel=True)
    r_other = compute_vehicle_deductibility(vehicle, start_year)
    fuel_share = BENEFIT_FUEL_SHARE if r_fuel != r_other else ZERO
    to_fuel = min((atn_amount * fuel_share).quantize(_Q), max(ZERO, fuel_costs))
    to_other = min(atn_amount - (atn_amount * fuel_share).quantize(_Q), max(ZERO, other_costs))
    if fuel_share == ZERO:
        # One rate for every cost: the benefit comes off the whole base.
        to_other = min(atn_amount, max(ZERO, fuel_costs + other_costs))
    non_deductible = (to_fuel * (_ONE - r_fuel) + to_other * (_ONE - r_other)).quantize(_Q)
    base = to_fuel + to_other
    if added_back is None or base == ZERO:
        return BenefitReduction(base=base, non_deductible=non_deductible)
    fuel_added, other_added = added_back
    if fuel_share == ZERO:
        # One rate: one base, the costs as a whole, capped by what they add back together.
        cap = max(ZERO, fuel_added + other_added)
        whole = fuel_costs + other_costs
        non_deductible = cap if to_other >= whole else min(non_deductible, cap)
    else:
        non_deductible = _benefit_part(to_fuel, fuel_costs, r_fuel, fuel_added) + _benefit_part(
            to_other, other_costs, r_other, other_added
        )
    return BenefitReduction(base=base, non_deductible=non_deductible)


def _benefit_part(taken: Decimal, costs: Decimal, rate: Decimal, added_back: Decimal) -> Decimal:
    """The add-back a benefit removes from one category of a car's costs (fuel, other)."""
    if taken == ZERO:
        return ZERO
    cap = max(ZERO, added_back)
    if taken >= costs:  # the whole category: exactly what it adds back
        return cap
    return min((taken * (_ONE - rate)).quantize(_Q), cap)


# ---------------------------------------------------------------------------
# CO2-based deductibility computation
# ---------------------------------------------------------------------------


def _co2_formula(vehicle: Vehicle, *, floored: bool) -> Decimal:
    """Art. 66 §1: 120 % − 0,5 % × coefficient × g CO2/km, capped at 100 %.

    ``floored`` applies the historical floor — 50 %, or 40 % from 200 g/km —
    which the phase-out lifts from the tax period starting in 2025.
    """
    co2 = Decimal(vehicle.co2_gkm or 0)
    coefficient = _ONE if vehicle.fuel_type in _DIESEL_FUEL_TYPES else Decimal("0.95")
    pct = Decimal(120) - Decimal("0.5") * coefficient * co2
    if floored:
        if co2 >= 200:
            return Decimal("0.40")
        pct = max(Decimal(50), pct)
    pct = max(ZERO, min(Decimal(100), pct))
    return (pct / Decimal(100)).quantize(_Q)


def period_start_year(conn: Connection, year: int) -> int:
    """The calendar year the taxable period holding ``year`` starts in: its car rates go by it.

    Each step of the phase-out is in force « à partir de l'exercice d'imposition … se
    rattachant à une période imposable qui débute au plus tôt le 1er janvier » of its
    year: 75 % from the periods beginning on 1 January 2025 (loi du 25.11.2021, art. 3, 3°
    and art. 12), 50 % from 1 January 2026 (art. 550 al. 4 CIR92, loi du 10.02.2026, art. 58
    and 59), 25 % from 1 January 2027 (loi du 25.11.2021, art. 11, 4° and art. 12). So the
    day the whole period begins decides the rate of all its costs: a long first exercise
    (``pnl_year_groups``, :func:`komptine.biztax.exercise_for_year`) takes the rate of the
    year it begins in for each of its calendar years. ``year`` is a calendar year of the
    exercise, any one of them.

    A fact of the calendar, whatever form a filed return keeps: it is what says whether the
    law's question on a car ordered from 2026 is open (:func:`zero_rate_is_open`). The rate
    a return reads goes through :func:`car_rate_year`, which applies that return's form.
    """
    from komptine.biztax import exercise_for_year

    return int(load_closing(conn).start(exercise_for_year(conn, year)[0])[:4])


def car_rate_year(conn: Connection, year: int, *, read_by: int) -> int:
    """The year the art. 66 rate of calendar ``year`` is read by, in the return of ``read_by``.

    :func:`period_start_year`, unless the return whose form applies was filed without the
    rule: a return lacking ``car_rate_by_period`` in its record (every return marked filed
    before the rules were recorded, whatever its date:
    :func:`komptine.year_close.biztax_old_form_years`) reads each calendar year's own rate,
    ``year`` itself, as it was filed.

    Whose form applies: ``year``'s own return once it is filed — what a filed return
    accepted is what a later return reads, the ratio of a disposal first (art. 66 §1 CIR92:
    the depreciation fiscally accepted) — and otherwise the return being computed,
    ``read_by``: ``year`` for a year's own costs, the disposal's year for the earlier years
    its ratio reads, the write-off's year for the lost VAT of a document. A filed return
    that reads a year whose return is still open keeps its own form; a change to another
    year's filing that would make a filed return read differently is refused by the
    filed-return judge (``locked_years.hold``).
    """
    from komptine.year_close import biztax_old_form_years

    if form_year(conn, year, read_by=read_by) in biztax_old_form_years(conn, "car_rate_by_period"):
        return year
    return period_start_year(conn, year)


def form_year(conn: Connection, year: int, *, read_by: int) -> int:
    """The year whose return's recorded rules say how calendar ``year`` is read.

    ``year`` itself once its return is filed, else ``read_by``, the return being computed
    (:func:`car_rate_year`).
    """
    from komptine.year_close import biztax_filed_calendar_years

    return year if year in biztax_filed_calendar_years(conn, filed_before=None) else read_by


def compute_vehicle_deductibility(
    vehicle: Vehicle, start_year: int, *, fuel: bool = False
) -> Decimal:
    """Compute income deductibility percentage for a vehicle in a tax period.

    ``start_year`` is the calendar year the period starts in
    (:func:`period_start_year`). Returns a Decimal in [0, 1]: the deductible fraction.
    ``fuel`` asks for the rate of its fossil FUEL, which differs from the rate
    of its other costs only for a plug-in hybrid bought from 2023.

    A car with CO2 emissions ordered from 1 January 2026 reads 0 % in every period, one
    that began before that day included: the cautious reading, which
    :func:`zero_rate_to_review` puts before a human (see there).
    """
    acquired = vehicle.regime_date  # ordered, or leased, on that day
    acq_year = int(acquired[:4])

    # Electric vehicles: ramp-down by acquisition year
    if vehicle.fuel_type == "electric":
        if acq_year <= 2026:
            return _ONE
        if acq_year in _ELECTRIC_DEDUCTIBILITY:
            return _ELECTRIC_DEDUCTIBILITY[acq_year]
        return _ELECTRIC_FLOOR

    if acquired > _PHASE_OUT_ORDERED_THROUGH:
        rate = ZERO
    elif acquired >= _PHASE_OUT_ORDERED_FROM and start_year >= _PHASE_OUT_FIRST_CAPPED_YEAR:
        cap = _PHASE_OUT_CAPS.get(start_year, ZERO)
        rate = min(_co2_formula(vehicle, floored=False), cap)
    else:
        rate = _co2_formula(vehicle, floored=True)

    if fuel and vehicle.fuel_type in PLUGIN_HYBRID_FUEL_TYPES and acquired >= _PHEV_FUEL_FROM:
        rate = min(rate, _PHEV_FUEL_CAP)
    return rate


# ---------------------------------------------------------------------------
# Vehicle DNA computation
# ---------------------------------------------------------------------------


#: The day an inactive car began to take the costs of the years it was held.
#: Before the rule only the cars marked active took any cost: marking a car inactive
#: took it out of every year, the years it was held included, and the benefit reduction
#: of ``reports.dna_report`` divided a shared account by every active car mapped to it,
#: held that year or not. An exercise whose ISoc return was filed before this day was
#: filed so and keeps that form (``design/core-principles.md``, « A rule changed after
#: a deposit keeps its old form », as ``write_downs.rule_applies`` does); one filed on
#: or after it, or not filed, gets the rule.
INACTIVE_CAR_RULE_SINCE = "2026-11-20"


def inactive_car_rule_applies(conn: Connection, year: int) -> bool:
    """Whether *year* gives an inactive car the costs of the years it was held.

    Not for a year whose exercise's ISoc return was filed before
    :data:`INACTIVE_CAR_RULE_SINCE` (exercise-aware,
    :func:`komptine.year_close.biztax_filed_calendar_years`).
    """
    from komptine.year_close import biztax_filed_calendar_years

    return year not in biztax_filed_calendar_years(conn, filed_before=INACTIVE_CAR_RULE_SINCE)


def vehicle_account_mappings(
    conn: Connection, *, include_inactive: bool = False
) -> dict[str, list[str]]:
    """Return {account_code: [vehicle_id, ...]}: the active cars' mappings, or every car's."""
    query = (
        "SELECT vem.account_code, vem.vehicle_id "
        "FROM vehicle_expense_mapping vem "
        "JOIN vehicles v ON v.id = vem.vehicle_id "
    )
    if not include_inactive:
        query += "WHERE v.is_active = 1 "
    rows = conn.execute(query + "ORDER BY vem.account_code, vem.vehicle_id").fetchall()
    result: dict[str, list[str]] = {}
    for r in rows:
        result.setdefault(r["account_code"], []).append(r["vehicle_id"])
    return result


def year_account_vehicles(conn: Connection, year: int) -> dict[str, list[Vehicle]]:
    """{account_code: [the cars taking its costs in *year*]}, every mapped account listed.

    A mapped car takes a year's costs when the company held it during the year
    (:func:`held_during`): a mapping is never retroactive over an account's whole
    history (a car bought mid-year must not take the earlier years' costs of an
    account it shares, which belonged to other cars). A car marked inactive
    counts through its disposal date; without one its end is unknown and it
    takes no year. A year whose ISoc return was filed before
    :data:`INACTIVE_CAR_RULE_SINCE` keeps the form it was filed with: the active cars
    only. An account no car takes in the year keeps the flat
    ``DNA_INCOME_DEDUCTIBILITY`` rate, the art. 66 floor for the car accounts.
    """
    mappings = vehicle_account_mappings(
        conn, include_inactive=inactive_car_rule_applies(conn, year)
    )
    if not mappings:
        return {}
    vehicles = {v.id: v for v in list_vehicles(conn, include_inactive=True)}
    from_date, to_date = f"{year}-01-01", f"{year}-12-31"

    def takes(vehicle: Vehicle) -> bool:
        bounded = vehicle.is_active or vehicle.disposal_date is not None
        return bounded and held_during(vehicle, from_date, to_date)

    return {
        acct: [vehicles[vid] for vid in vids if takes(vehicles[vid])]
        for acct, vids in mappings.items()
    }


def vehicle_income_deductibility_overrides(
    conn: Connection, year: int, *, read_by: int | None = None
) -> dict[str, Decimal]:
    """Return {account_code: effective_deductibility} for the vehicle-mapped accounts.

    The rate of the cars taking the account's costs in *year*
    (:func:`year_account_vehicles`): one car's own rate, or the average of several
    (equal-weight pro-rata), in the taxable period *year* belongs to
    (:func:`period_start_year`). An account no car takes that year is left out, so it
    keeps the flat rate. The average keeps its full precision: the add-back of a shared
    account is what each car's share adds back (:func:`car_cost_shares`), and a rate
    rounded first would make it another figure. A return filed without that rule keeps
    the average rounded to the cent it was filed with (:func:`car_costs_by_car_apply`).
    ``read_by`` is the calendar year whose return reads these rates and decides their form
    (:func:`car_rate_year`): *year* itself unless given, the write-off's year for the lost
    VAT of a document of *year*.
    """
    overrides: dict[str, Decimal] = {}
    takers = year_account_vehicles(conn, year)
    if not any(takers.values()):
        return overrides
    reader = year if read_by is None else read_by
    start_year = car_rate_year(conn, year, read_by=reader)
    by_car = car_costs_by_car_apply(conn, form_year(conn, year, read_by=reader))
    for acct, cars in takers.items():
        if cars:
            fuel = is_fuel_account(acct)
            rates = [compute_vehicle_deductibility(v, start_year, fuel=fuel) for v in cars]
            average = sum(rates) / len(rates)
            overrides[acct] = average if by_car else average.quantize(_Q)
    return overrides


def car_costs_by_car_apply(conn: Connection, year: int) -> bool:
    """Whether *year* adds back a shared car account car by car (:func:`car_cost_shares`).

    Not for an exercise whose ISoc return was filed without the rule
    (``car_costs_shared_by_car`` in :data:`komptine.year_close.BIZTAX_RULES`): it was filed
    at the account's average rate rounded to the cent, and keeps that figure.
    """
    from komptine.year_close import biztax_old_form_years

    return year not in biztax_old_form_years(conn, "car_costs_shared_by_car")


def split_equally(amount: Decimal, parts: int) -> list[Decimal]:
    """``amount``, to the cent, in ``parts`` equal shares to the cent that add up to it.

    The cents the division leaves go one each to the first shares: no share differs from
    another by more than a cent, and none is lost (100,01 in two: 50,01 and 50,00).
    """
    if parts < 1:
        raise ValueError(f"cannot split into {parts} shares")
    if amount != amount.quantize(_Q):
        raise ValueError(f"{amount} is not an amount to the cent")
    cents = int(amount * 100)
    whole, left = divmod(abs(cents), parts)
    sign = -1 if cents < 0 else 1
    return [(Decimal(sign * (whole + (i < left))) / 100).quantize(_Q) for i in range(parts)]


@dataclass(frozen=True)
class CarCostShare:
    """One car's share of a vehicle-mapped account's cost in a year, at its art. 66 rate."""

    vehicle: Vehicle
    account_code: str
    amount: Decimal
    deductibility_pct: Decimal

    @property
    def deductible_amount(self) -> Decimal:
        return (self.amount * self.deductibility_pct).quantize(_Q)

    @property
    def non_deductible_amount(self) -> Decimal:
        return self.amount - self.deductible_amount


def car_cost_shares(
    cars: list[Vehicle], account_code: str, cost: Decimal, start_year: int
) -> list[CarCostShare]:
    """The cost of ``account_code`` shared equally among ``cars``, each at its own rate.

    The one allocation every figure reads: the account's add-back in the DNA report (Cadre
    III, code 1205), the user's benefit in kind, which comes off its own car's share, and
    the vehicle detail. ``cost`` is the account's cost in euros, as the DNA report reads it
    (a foreign-currency line at its euro value); the shares add up to it to the cent
    (:func:`split_equally`), and no rate is rounded before an amount is.
    """
    fuel = is_fuel_account(account_code)
    return [
        CarCostShare(
            vehicle=car,
            account_code=account_code,
            amount=share,
            deductibility_pct=compute_vehicle_deductibility(car, start_year, fuel=fuel),
        )
        for car, share in zip(cars, split_equally(cost, len(cars)), strict=True)
    ]


@dataclass(frozen=True)
class CarCosts:
    """A car's costs in a year, as its user's benefit in kind comes off them."""

    fuel: Decimal
    other: Decimal
    #: What each category adds back, each share and depreciation rounded as the return does.
    fuel_added_back: Decimal
    other_added_back: Decimal


def car_costs_of(
    vehicle_id: str,
    shares: list[CarCostShare],
    *,
    depreciation: Decimal,
    depreciation_added_back: Decimal,
) -> CarCosts:
    """A car's fuel costs and its other costs in a year: its shares and its depreciation.

    What its user's benefit in kind comes off (:func:`benefit_base_reduction`), read from the
    same shares in the DNA report and the vehicle detail.
    """
    fuel = [s for s in shares if s.vehicle.id == vehicle_id and is_fuel_account(s.account_code)]
    other = [
        s for s in shares if s.vehicle.id == vehicle_id and not is_fuel_account(s.account_code)
    ]
    return CarCosts(
        fuel=sum((s.amount for s in fuel), ZERO),
        other=sum((s.amount for s in other), ZERO) + depreciation,
        fuel_added_back=sum((s.non_deductible_amount for s in fuel), ZERO),
        other_added_back=sum((s.non_deductible_amount for s in other), ZERO)
        + depreciation_added_back,
    )


def compute_vehicle_dna(conn: Connection, year: int, *, _cache: dict | None = None) -> VehicleDna:
    """Compute detailed vehicle DNA breakdown for a fiscal year.

    Returns per-vehicle, per-account rows showing expense amounts and
    the CO2-based deductible/non-deductible split, at the rates of the taxable
    period *year* belongs to (:func:`period_start_year`).  Only the cars taking the
    year's costs (:func:`year_account_vehicles`) share a mapped account's cost: a
    car bought later or sold earlier takes none, and an inactive car takes
    the years it was held. Each account's cost is the one ``reports.dna_report`` reads,
    shared by :func:`car_cost_shares` as the return shares it, so a car's lines here add
    up to what the return adds back for it (a return filed with an older rule apart).
    """
    from komptine.reports import dna_report

    takers = year_account_vehicles(conn, year)
    start_year = car_rate_year(conn, year, read_by=year)

    # Each mapped account's cost as the corporate tax reads it: in euros (a foreign-currency
    # line at its euro value), after the VAT expansion. The same figure, shared by the same
    # rule, gives the same add-back here and on the return.
    report = dna_report(conn, year, include_tax_provision=False, _cache=_cache)
    costs = {
        r.account_code: (r.expense_amount, r.account_label)
        for r in report.rows
        if r.vehicle_id is None and r.biztax_code is None and takers.get(r.account_code)
    }
    shares = [
        share
        for acct in sorted(costs)
        for share in car_cost_shares(takers[acct], acct, costs[acct][0], start_year)
    ]

    rows: list[VehicleDnaRow] = []
    total_expense = ZERO
    total_deductible = ZERO
    total_non_deductible = ZERO

    for share in shares:
        rows.append(
            VehicleDnaRow(
                vehicle_id=share.vehicle.id,
                vehicle_description=share.vehicle.description,
                account_code=share.account_code,
                account_label=costs[share.account_code][1],
                expense_amount=share.amount,
                deductibility_pct=share.deductibility_pct,
                deductible_amount=share.deductible_amount,
                non_deductible_amount=share.non_deductible_amount,
            )
        )
        total_expense += share.amount
        total_deductible += share.deductible_amount
        total_non_deductible += share.non_deductible_amount

    # The cars' own depreciation (vehicle-linked fixed assets): the same rate
    # caps it, but no account mapping can reach it on the shared 6302.
    dotation_labels: dict[str, str] = {}
    for charge in vehicle_depreciation_charges(conn, year):
        acct = charge.depreciation_account
        if acct not in dotation_labels:
            label_row = conn.execute(
                "SELECT label FROM accounts WHERE code = ?", (acct,)
            ).fetchone()
            dotation_labels[acct] = label_row["label"] if label_row else acct
        rows.append(
            VehicleDnaRow(
                vehicle_id=charge.vehicle.id,
                vehicle_description=charge.vehicle.description,
                account_code=acct,
                account_label=f"{dotation_labels[acct]} — {charge.asset_label}",
                expense_amount=charge.amount,
                deductibility_pct=charge.deductibility_pct,
                deductible_amount=charge.deductible_amount,
                non_deductible_amount=charge.non_deductible_amount,
                asset_id=charge.asset_id,
            )
        )
        total_expense += charge.amount
        total_deductible += charge.deductible_amount
        total_non_deductible += charge.non_deductible_amount

    # The benefit in kind taxed on the user leaves the limited base (art. 66
    # §3 3°): the add-back of 1205 shrinks by it, as dna_report() does.
    from komptine.biztax import load_car_benefit

    benefit = load_car_benefit(conn, year)
    if benefit is not None and benefit.vehicle_id:
        vehicle = get_vehicle(conn, benefit.vehicle_id)
        own_depreciation = [
            r for r in rows if r.vehicle_id == vehicle.id and r.asset_id is not None
        ]
        costs = car_costs_of(
            vehicle.id,
            shares,
            depreciation=sum((r.expense_amount for r in own_depreciation), ZERO),
            depreciation_added_back=sum((r.non_deductible_amount for r in own_depreciation), ZERO),
        )
        red = benefit_base_reduction(
            vehicle,
            start_year,
            benefit.atn_amount,
            fuel_costs=costs.fuel,
            other_costs=costs.other,
            added_back=(costs.fuel_added_back, costs.other_added_back),
        )
        if red.base != ZERO:
            rows.append(
                VehicleDnaRow(
                    vehicle_id=vehicle.id,
                    vehicle_description=vehicle.description,
                    account_code="",
                    account_label=BENEFIT_REDUCTION_LABEL,
                    expense_amount=-red.base,
                    deductibility_pct=ZERO,
                    deductible_amount=-(red.base - red.non_deductible),
                    non_deductible_amount=-red.non_deductible,
                )
            )
            total_expense -= red.base
            total_deductible -= red.base - red.non_deductible
            total_non_deductible -= red.non_deductible

    return VehicleDna(
        year=year,
        rows=rows,
        total_expense=total_expense,
        total_deductible=total_deductible,
        total_non_deductible=total_non_deductible,
    )


# ---------------------------------------------------------------------------
# A rate the law leaves open: for a human to decide before filing
# ---------------------------------------------------------------------------


def zero_rate_to_review(conn: Connection, year: int) -> tuple[Vehicle, ...]:
    """The cars ordered from 1 January 2026 whose costs of ``year`` fall in a period begun before.

    Such a car with CO2 emissions reads 0 % (:func:`compute_vehicle_deductibility`): the
    rate of a car ordered from that day (loi du 25.11.2021, art. 3, 5°). But art. 12 of that
    law puts art. 3, 5° in force for the taxable periods that begin on or after 1 January
    2026 only, and no official answer says what a period begun before gives it — a long
    first exercise from 2025 to 2026, an exercise closing on another date than 31 December.
    The 0 % is the cautious reading and stays the computed amount, but it is never imposed
    silently: the BizTax fill sheet lists each such car among what to resolve before filing,
    which ``komptine doctor`` and the tax facts carry too.

    A car counts in ``year`` when it takes some of its costs (:func:`compute_vehicle_dna`):
    an expense account it is mapped to, or its own depreciation. Calendar ``year`` is any
    year of the exercise.
    """
    candidates = [
        v
        for v in list_vehicles(
            conn, include_inactive=True, held_from=f"{year}-01-01", held_through=f"{year}-12-31"
        )
        if _zero_by_its_order(v)
    ]
    if not candidates:
        return ()
    start_year = period_start_year(conn, year)
    candidates = [v for v in candidates if zero_rate_is_open(v, start_year)]
    if not candidates:
        return ()
    # A cost, or the car's depreciation; not the benefit row, which only lowers them. The
    # costs are those the corporate tax reads (in euros), so a refund in another currency
    # cancels only what it is worth.
    with_costs = {
        row.vehicle_id
        for row in compute_vehicle_dna(conn, year).rows
        if row.account_code and row.expense_amount != ZERO
    }
    return tuple(v for v in candidates if v.id in with_costs)


def open_rate_accounts(conn: Connection, year: int) -> frozenset[str]:
    """The vehicle-mapped accounts one of whose cars, in ``year``, reads an open 0 %.

    For what reads a year's car rates later without its costs: the lost VAT of a document
    of ``year``, split by the accounts it was booked on (``vat.lost_vat_breakdown``), stays
    unresolved on such an account until a rate is recorded for it.
    """
    takers = year_account_vehicles(conn, year)
    if not any(_zero_by_its_order(car) for cars in takers.values() for car in cars):
        return frozenset()
    start_year = period_start_year(conn, year)
    return frozenset(
        acct
        for acct, cars in takers.items()
        if any(zero_rate_is_open(car, start_year) for car in cars)
    )


def zero_rate_is_open(vehicle: Vehicle, start_year: int) -> bool:
    """Whether ``vehicle``'s 0 % in the period starting in ``start_year`` is a reading the
    law leaves open: a car with CO2 emissions ordered from 1 January 2026, in a period
    begun before that day (:func:`zero_rate_to_review`). A disposal whose accepted
    depreciation reads such a year carries the question (``VehicleDisposal.open_rate_years``).
    """
    return _zero_by_its_order(vehicle) and start_year < _ORDERED_FROM_2026_ZERO_FIRST_PERIOD_YEAR


def _zero_by_its_order(vehicle: Vehicle) -> bool:
    """A car with CO2 emissions ordered from 1 January 2026: 0 % in every period."""
    return vehicle.fuel_type != "electric" and vehicle.regime_date > _PHASE_OUT_ORDERED_THROUGH

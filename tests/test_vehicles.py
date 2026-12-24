"""Tests for vehicle register and CO2-based expense deductibility."""

from __future__ import annotations

from decimal import Decimal

import pytest

from komptine.accounts import add_account
from komptine.journal import JournalEntryLine, create_journal_entry
from komptine.vehicles import (
    Vehicle,
    add_expense_account,
    add_vehicle,
    compute_vehicle_deductibility,
    compute_vehicle_dna,
    delete_vehicle,
    get_vehicle,
    list_expense_accounts,
    list_vehicles,
    remove_expense_account,
    update_vehicle,
    vehicle_income_deductibility_overrides,
)

ZERO = Decimal("0")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def veh_db(db_conn):
    """DB with accounts and periods for vehicle tests."""
    add_account(db_conn, "550", "Banque", "asset")
    add_account(db_conn, "440", "Fournisseurs", "liability")
    add_account(db_conn, "6120", "Location voiture", "expense")
    add_account(db_conn, "6140", "Carburant", "expense")
    add_account(db_conn, "6141", "Assurance voiture", "expense")
    add_account(db_conn, "6142", "Entretien voiture", "expense")
    add_account(db_conn, "700", "Ventes", "income")
    db_conn.commit()
    return db_conn


def _make_vehicle(
    fuel_type: str = "diesel",
    co2_gkm: int | None = 120,
    acquisition_date: str = "2020-06-01",
    order_date: str | None = None,
) -> Vehicle:
    """Create a Vehicle dataclass for formula tests (no DB needed)."""
    return Vehicle(
        id="test",
        license_plate=None,
        description="Test vehicle",
        fuel_type=fuel_type,
        co2_gkm=co2_gkm,
        acquisition_date=acquisition_date,
        disposal_date=None,
        is_active=True,
        order_date=order_date,
    )


class TestOrderDate:
    """The regime of the law of 25 November 2021 follows the day a car was ordered, or its
    lease contract signed (circular 2024/C/50), not the day it was delivered."""

    def test_a_car_ordered_before_july_2023_and_delivered_after_keeps_the_old_regime(self):
        delivered = _make_vehicle("diesel", 40, "2023-09-01")
        ordered = _make_vehicle("diesel", 40, "2023-09-01", order_date="2023-06-15")
        assert compute_vehicle_deductibility(delivered, 2027) == Decimal("0.25")  # capped
        assert compute_vehicle_deductibility(ordered, 2027) == Decimal("1.00")

    def test_a_car_ordered_in_2025_and_delivered_in_2026_is_not_at_zero(self):
        delivered = _make_vehicle("diesel", 40, "2026-02-01")
        ordered = _make_vehicle("diesel", 40, "2026-02-01", order_date="2025-11-20")
        assert compute_vehicle_deductibility(delivered, 2026) == ZERO
        assert compute_vehicle_deductibility(ordered, 2026) == Decimal("0.50")

    def test_an_electric_car_ordered_in_2026_keeps_100_per_cent(self):
        delivered = _make_vehicle("electric", None, "2027-03-01")
        ordered = _make_vehicle("electric", None, "2027-03-01", order_date="2026-12-10")
        assert compute_vehicle_deductibility(delivered, 2027) < Decimal("1")
        assert compute_vehicle_deductibility(ordered, 2027) == Decimal("1")

    def test_a_database_without_the_column_reads_no_order_date(self, db_conn):
        """Before migration 502 the register has no order date: its cars read as before."""
        from komptine.vehicles import add_vehicle, list_vehicles

        add_vehicle(
            db_conn,
            description="Voiture",
            fuel_type="diesel",
            co2_gkm=40,
            acquisition_date="2023-09-01",
        )
        db_conn.execute("ALTER TABLE vehicles DROP COLUMN order_date")
        (car,) = list_vehicles(db_conn)
        assert car.order_date is None and car.regime_date == "2023-09-01"

    def test_the_register_keeps_it_and_refuses_an_order_after_the_delivery(self, db_conn):
        from komptine.exceptions import ValidationError
        from komptine.vehicles import add_vehicle, get_vehicle, update_vehicle

        vid = add_vehicle(
            db_conn,
            description="Voiture",
            fuel_type="diesel",
            co2_gkm=40,
            acquisition_date="2023-09-01",
            order_date="2023-06-15",
        )
        assert get_vehicle(db_conn, vid).order_date == "2023-06-15"
        update_vehicle(db_conn, vid, order_date=None)
        assert get_vehicle(db_conn, vid).order_date is None
        with pytest.raises(ValidationError, match="order"):
            update_vehicle(db_conn, vid, order_date="2023-10-01")
        with pytest.raises(ValidationError, match="order"):
            add_vehicle(
                db_conn,
                description="Autre",
                fuel_type="diesel",
                co2_gkm=40,
                acquisition_date="2023-09-01",
                order_date="2024-01-01",
            )


# ---------------------------------------------------------------------------
# Deductibility formula — pre-2023 fossil/hybrid
# ---------------------------------------------------------------------------


class TestDeductibilityFormula:
    """CO2-based deductibility formula for pre-2023 vehicles."""

    def test_diesel_typical(self):
        # 120 - 0.5*120 = 60%
        v = _make_vehicle("diesel", 120)
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.60")

    def test_diesel_low_co2(self):
        # 120 - 0.5*40 = 100%, clamped at 100%
        v = _make_vehicle("diesel", 40)
        assert compute_vehicle_deductibility(v, 2025) == Decimal("1.00")

    def test_diesel_high_co2(self):
        # 120 - 0.5*200 = 20%, clamped at 50%
        v = _make_vehicle("diesel", 190)
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.50")

    def test_200_grams_or_more_is_40(self):
        # Art. 66 §1: 40 % for a car emitting 200 g/km or more.
        v = _make_vehicle("diesel", 200)
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.40")

    def test_gasoline_typical(self):
        # 120 - 0.5 × 0.95 × 120 = 120 - 57 = 63 % (petrol coefficient 0,95)
        v = _make_vehicle("gasoline", 120)
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.63")

    def test_gasoline_low_co2(self):
        # 120 - 0.5 × 0.95 × 50 = 96.25 % → 0.96
        v = _make_vehicle("gasoline", 50)
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.96")

    def test_hybrid_diesel(self):
        # Same formula as diesel
        v = _make_vehicle("hybrid_diesel", 80)
        # 120 - 0.5*80 = 80%
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.80")

    def test_hybrid_gasoline(self):
        # Same formula as gasoline
        v = _make_vehicle("hybrid_gasoline", 80)
        # 120 - 0.5 × 0.95 × 80 = 120 - 38 = 82 %
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.82")

    def test_zero_co2_diesel(self):
        # 120 - 0.5*0 = 120%, clamped at 100%
        v = _make_vehicle("diesel", 0)
        assert compute_vehicle_deductibility(v, 2025) == Decimal("1.00")


# ---------------------------------------------------------------------------
# Electric vehicle deductibility ramp-down
# ---------------------------------------------------------------------------


class TestElectricDeductibility:
    """Electric vehicle deductibility by acquisition year."""

    def test_electric_pre_2027(self):
        v = _make_vehicle("electric", None, "2024-01-01")
        assert compute_vehicle_deductibility(v, 2025) == Decimal("1")

    def test_electric_2026(self):
        v = _make_vehicle("electric", None, "2026-06-01")
        assert compute_vehicle_deductibility(v, 2030) == Decimal("1")

    def test_electric_2027(self):
        v = _make_vehicle("electric", None, "2027-03-01")
        assert compute_vehicle_deductibility(v, 2030) == Decimal("0.95")

    def test_electric_2028(self):
        v = _make_vehicle("electric", None, "2028-01-01")
        assert compute_vehicle_deductibility(v, 2030) == Decimal("0.90")

    def test_electric_2029(self):
        v = _make_vehicle("electric", None, "2029-01-01")
        assert compute_vehicle_deductibility(v, 2030) == Decimal("0.825")

    def test_electric_2030(self):
        v = _make_vehicle("electric", None, "2030-01-01")
        assert compute_vehicle_deductibility(v, 2031) == Decimal("0.75")

    def test_electric_2031_plus(self):
        v = _make_vehicle("electric", None, "2031-01-01")
        assert compute_vehicle_deductibility(v, 2032) == Decimal("0.675")

    def test_electric_2035(self):
        v = _make_vehicle("electric", None, "2035-01-01")
        assert compute_vehicle_deductibility(v, 2036) == Decimal("0.675")


# ---------------------------------------------------------------------------
# Fossil phase-out (ordered from 01.07.2023) — loi du 25.11.2021
# ---------------------------------------------------------------------------


class TestFossilPhaseOut:
    """Art. 66 §1 al. 3 / art. 550 CIR92 and art. 11 of the loi du 25.11.2021:
    a car ordered 01.07.2023–31.12.2025 keeps the formula through the tax
    period starting in 2024, then the floor goes and the cap falls to 75 % (2025),
    50 % (2026), 25 % (2027) and 0 % (2028). Ordered from 2026: 0 %."""

    def test_2023_normal_formula(self):
        v = _make_vehicle("diesel", 120, "2023-01-01")
        # 120 - 0.5*120 = 60%
        assert compute_vehicle_deductibility(v, 2023) == Decimal("0.60")

    def test_2024_is_still_the_formula(self):
        v = _make_vehicle("diesel", 40, "2023-09-01")
        # Formula 100 %, no cap yet in the tax period starting in 2024.
        assert compute_vehicle_deductibility(v, 2024) == Decimal("1.00")

    def test_2025_cap_75(self):
        v = _make_vehicle("diesel", 40, "2023-09-01")
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.75")

    def test_2025_formula_loses_its_floor(self):
        v = _make_vehicle("diesel", 180, "2024-02-01")
        # 120 - 90 = 30 %: no 50 % floor any more, under the 75 % cap.
        assert compute_vehicle_deductibility(v, 2025) == Decimal("0.30")

    def test_2026_cap_50(self):
        v = _make_vehicle("diesel", 40, "2023-09-01")
        assert compute_vehicle_deductibility(v, 2026) == Decimal("0.50")

    def test_2027_cap_25(self):
        v = _make_vehicle("diesel", 40, "2023-09-01")
        assert compute_vehicle_deductibility(v, 2027) == Decimal("0.25")

    def test_2028_zero(self):
        v = _make_vehicle("diesel", 100, "2024-01-01")
        assert compute_vehicle_deductibility(v, 2028) == ZERO

    def test_ordered_from_2026_deducts_nothing(self):
        v = _make_vehicle("diesel", 40, "2026-02-01")
        assert compute_vehicle_deductibility(v, 2026) == ZERO

    def test_ordered_before_july_2023_not_affected(self):
        v = _make_vehicle("diesel", 40, "2023-06-30")
        assert compute_vehicle_deductibility(v, 2027) == Decimal("1.00")

    def test_pre_2023_not_affected(self):
        # Acquired before 2023 → no phase-out cap
        v = _make_vehicle("diesel", 40, "2022-12-31")
        # Formula: 120 - 20 = 100%
        assert compute_vehicle_deductibility(v, 2027) == Decimal("1.00")


# ---------------------------------------------------------------------------
# CRUD operations
# ---------------------------------------------------------------------------


class TestVehicleCRUD:
    """Vehicle register CRUD."""

    def test_add_and_get(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Utilitaire de service",
            fuel_type="diesel",
            acquisition_date="2020-06-01",
            co2_gkm=120,
            license_plate="1-ABC-234",
        )
        v = get_vehicle(veh_db, vid)
        assert v is not None
        assert v.description == "Utilitaire de service"
        assert v.fuel_type == "diesel"
        assert v.co2_gkm == 120
        assert v.license_plate == "1-ABC-234"
        assert v.is_active is True

    def test_list_vehicles(self, veh_db):
        add_vehicle(
            veh_db,
            description="Car 1",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        add_vehicle(
            veh_db,
            description="Car 2",
            fuel_type="electric",
            acquisition_date="2024-01-01",
        )
        assert len(list_vehicles(veh_db)) == 2

    def test_list_excludes_inactive(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Old car",
            fuel_type="diesel",
            acquisition_date="2015-01-01",
            co2_gkm=180,
        )
        update_vehicle(veh_db, vid, is_active=0)
        assert len(list_vehicles(veh_db)) == 0
        assert len(list_vehicles(veh_db, include_inactive=True)) == 1

    def test_update_vehicle(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Old name",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        update_vehicle(veh_db, vid, description="New name", license_plate="2-XYZ-789")
        v = get_vehicle(veh_db, vid)
        assert v.description == "New name"
        assert v.license_plate == "2-XYZ-789"

    def test_delete_vehicle(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="To delete",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        delete_vehicle(veh_db, vid, username="tester")
        assert get_vehicle(veh_db, vid) is None

    def test_invalid_fuel_type(self, veh_db):
        from komptine.exceptions import ValidationError

        with pytest.raises(ValidationError, match="Invalid fuel_type"):
            add_vehicle(
                veh_db,
                description="Bad",
                fuel_type="hydrogen",
                acquisition_date="2020-01-01",
                co2_gkm=0,
            )

    def test_electric_requires_null_co2(self, veh_db):
        from komptine.exceptions import ValidationError

        with pytest.raises(ValidationError, match="co2_gkm must be null"):
            add_vehicle(
                veh_db,
                description="EV",
                fuel_type="electric",
                acquisition_date="2024-01-01",
                co2_gkm=0,
            )

    def test_non_electric_requires_co2(self, veh_db):
        from komptine.exceptions import ValidationError

        with pytest.raises(ValidationError, match="co2_gkm is required"):
            add_vehicle(
                veh_db,
                description="Diesel",
                fuel_type="diesel",
                acquisition_date="2020-01-01",
            )


# ---------------------------------------------------------------------------
# Expense account mapping
# ---------------------------------------------------------------------------


class TestExpenseMapping:
    """Vehicle-to-account mapping."""

    def test_add_and_list(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Car",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        add_expense_account(veh_db, vid, "6140")
        add_expense_account(veh_db, vid, "6141")
        accts = list_expense_accounts(veh_db, vid)
        assert accts == ["6140", "6141"]

    def test_remove(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Car",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        add_expense_account(veh_db, vid, "6140")
        remove_expense_account(veh_db, vid, "6140")
        assert list_expense_accounts(veh_db, vid) == []

    def test_delete_vehicle_cascades(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Car",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        add_expense_account(veh_db, vid, "6140")
        delete_vehicle(veh_db, vid, username="tester")
        row = veh_db.execute(
            "SELECT COUNT(*) as cnt FROM vehicle_expense_mapping WHERE vehicle_id = ?",
            (vid,),
        ).fetchone()
        assert row["cnt"] == 0

    def test_invalid_account(self, veh_db):
        from komptine.exceptions import ValidationError

        vid = add_vehicle(
            veh_db,
            description="Car",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        with pytest.raises(ValidationError, match="does not exist"):
            add_expense_account(veh_db, vid, "9999")

    def test_duplicate_mapping_ignored(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Car",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=100,
        )
        add_expense_account(veh_db, vid, "6140")
        add_expense_account(veh_db, vid, "6140")  # should not error
        assert list_expense_accounts(veh_db, vid) == ["6140"]


# ---------------------------------------------------------------------------
# Vehicle deductibility overrides
# ---------------------------------------------------------------------------


class TestDeductibilityOverrides:
    """vehicle_income_deductibility_overrides() integration."""

    def test_single_vehicle_single_account(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Utilitaire",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        add_expense_account(veh_db, vid, "6140")
        overrides = vehicle_income_deductibility_overrides(veh_db, 2025)
        # 120 - 0.5*120 = 60%
        assert overrides["6140"] == Decimal("0.60")

    def test_multiple_vehicles_same_account(self, veh_db):
        vid1 = add_vehicle(
            veh_db,
            description="Car 1",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        vid2 = add_vehicle(
            veh_db,
            description="Car 2",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=80,
        )
        add_expense_account(veh_db, vid1, "6140")
        add_expense_account(veh_db, vid2, "6140")
        overrides = vehicle_income_deductibility_overrides(veh_db, 2025)
        # Car1: 60%, Car2: 80% → average = 70%
        assert overrides["6140"] == Decimal("0.70")

    def test_no_vehicles_empty_overrides(self, veh_db):
        overrides = vehicle_income_deductibility_overrides(veh_db, 2025)
        assert overrides == {}


# ---------------------------------------------------------------------------
# Vehicle DNA computation
# ---------------------------------------------------------------------------


class TestVehicleDna:
    """compute_vehicle_dna() end-to-end."""

    def test_basic_dna(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Utilitaire",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        add_expense_account(veh_db, vid, "6140")

        # Add fuel expense
        create_journal_entry(
            veh_db,
            "2025-03-15",
            "ACH",
            "Fuel",
            [
                JournalEntryLine("6140", Decimal("1000"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("1000")),
            ],
        )
        veh_db.commit()

        dna = compute_vehicle_dna(veh_db, 2025)
        assert len(dna.rows) == 1
        assert dna.rows[0].vehicle_id == vid
        assert dna.rows[0].expense_amount == Decimal("1000.00")
        # 60% deductible → 40% non-deductible
        assert dna.rows[0].deductibility_pct == Decimal("0.60")
        assert dna.rows[0].non_deductible_amount == Decimal("400.00")
        assert dna.total_non_deductible == Decimal("400.00")

    def test_no_mappings_empty(self, veh_db):
        dna = compute_vehicle_dna(veh_db, 2025)
        assert dna.rows == []
        assert dna.total_expense == ZERO

    def test_two_vehicles_shared_account(self, veh_db):
        vid1 = add_vehicle(
            veh_db,
            description="Diesel",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        vid2 = add_vehicle(
            veh_db,
            description="Electric",
            fuel_type="electric",
            acquisition_date="2024-01-01",
        )
        add_expense_account(veh_db, vid1, "6140")
        add_expense_account(veh_db, vid2, "6140")

        create_journal_entry(
            veh_db,
            "2025-06-01",
            "ACH",
            "Fuel total",
            [
                JournalEntryLine("6140", Decimal("2000"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("2000")),
            ],
        )
        veh_db.commit()

        dna = compute_vehicle_dna(veh_db, 2025)
        assert len(dna.rows) == 2
        # Each vehicle gets 1000 (equal split of 2000)
        for row in dna.rows:
            assert row.expense_amount == Decimal("1000.00")

        diesel_row = next(r for r in dna.rows if r.vehicle_description == "Diesel")
        electric_row = next(r for r in dna.rows if r.vehicle_description == "Electric")
        assert diesel_row.deductibility_pct == Decimal("0.60")
        assert diesel_row.non_deductible_amount == Decimal("400.00")
        assert electric_row.deductibility_pct == Decimal("1")
        assert electric_row.non_deductible_amount == ZERO

    def test_multiple_accounts(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Utilitaire",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        add_expense_account(veh_db, vid, "6140")
        add_expense_account(veh_db, vid, "6141")

        create_journal_entry(
            veh_db,
            "2025-03-15",
            "ACH",
            "Fuel",
            [
                JournalEntryLine("6140", Decimal("500"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("500")),
            ],
        )
        create_journal_entry(
            veh_db,
            "2025-04-15",
            "ACH",
            "Insurance",
            [
                JournalEntryLine("6141", Decimal("300"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("300")),
            ],
        )
        veh_db.commit()

        dna = compute_vehicle_dna(veh_db, 2025)
        assert len(dna.rows) == 2
        assert dna.total_expense == Decimal("800.00")
        # Both at 60% deductible → 40% non-deductible
        assert dna.total_non_deductible == Decimal("320.00")


# ---------------------------------------------------------------------------
class TestVehicleDnaHoldingPeriod:
    """A car takes a year's costs only if it was held that year."""

    @staticmethod
    def _fuel(conn, date: str, amount: str = "1000") -> None:
        create_journal_entry(
            conn,
            date,
            "ACH",
            "Fuel",
            [
                JournalEntryLine("6140", Decimal(amount), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal(amount)),
            ],
        )
        conn.commit()

    def test_a_car_not_yet_acquired_takes_no_cost(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Bought later",
            fuel_type="plugin_hybrid_gasoline",
            acquisition_date="2024-04-01",
            co2_gkm=32,
        )
        add_expense_account(veh_db, vid, "6140")
        self._fuel(veh_db, "2023-05-10")

        dna = compute_vehicle_dna(veh_db, 2023)
        assert dna.rows == []
        assert dna.total_expense == ZERO
        assert dna.total_non_deductible == ZERO

    def test_a_car_already_sold_takes_no_cost(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Sold before",
            fuel_type="diesel",
            acquisition_date="2019-01-01",
            co2_gkm=120,
        )
        update_vehicle(veh_db, vid, disposal_date="2022-06-30")
        add_expense_account(veh_db, vid, "6140")
        self._fuel(veh_db, "2023-05-10")

        assert compute_vehicle_dna(veh_db, 2023).rows == []

    def test_a_car_sold_during_the_year_still_takes_its_cost(self, veh_db):
        vid = add_vehicle(
            veh_db,
            description="Sold in the year",
            fuel_type="diesel",
            acquisition_date="2019-01-01",
            co2_gkm=120,
        )
        update_vehicle(veh_db, vid, disposal_date="2023-06-30")
        add_expense_account(veh_db, vid, "6140")
        self._fuel(veh_db, "2023-05-10")

        dna = compute_vehicle_dna(veh_db, 2023)
        assert [(r.vehicle_id, r.expense_amount) for r in dna.rows] == [(vid, Decimal("1000.00"))]

    def test_a_shared_account_is_split_among_the_cars_held(self, veh_db):
        held = add_vehicle(
            veh_db,
            description="Held",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        later = add_vehicle(
            veh_db,
            description="Bought later",
            fuel_type="diesel",
            acquisition_date="2026-01-01",
            co2_gkm=120,
        )
        add_expense_account(veh_db, held, "6140")
        add_expense_account(veh_db, later, "6140")
        self._fuel(veh_db, "2025-05-10")

        dna = compute_vehicle_dna(veh_db, 2025)
        assert [(r.vehicle_id, r.expense_amount) for r in dna.rows] == [(held, Decimal("1000.00"))]

    def test_a_blank_disposal_date_is_no_disposal(self, veh_db):
        """A disposal date stored blank reads as none: in both DNA paths and the register."""
        vid = add_vehicle(
            veh_db,
            description="Blank disposal",
            fuel_type="diesel",
            acquisition_date="2019-01-01",
            co2_gkm=120,
        )
        update_vehicle(veh_db, vid, disposal_date="")
        add_expense_account(veh_db, vid, "6140")
        self._fuel(veh_db, "2023-05-10")

        dna = compute_vehicle_dna(veh_db, 2023)
        assert [(r.vehicle_id, r.expense_amount) for r in dna.rows] == [(vid, Decimal("1000.00"))]
        assert "6140" in vehicle_income_deductibility_overrides(veh_db, 2023)
        register = list_vehicles(
            veh_db, include_inactive=True, held_from="2023-01-01", held_through="2023-12-31"
        )
        assert [(v.id, v.disposal_date) for v in register] == [(vid, None)]


class TestOverrideAcquisitionWindow:
    """A vehicle's rate only applies in years it existed (acquisition..disposal)."""

    def test_year_before_acquisition_falls_back_to_flat_rate(self, veh_db):
        from komptine.vehicles import (
            add_expense_account,
            add_vehicle,
            vehicle_income_deductibility_overrides,
        )

        add_vehicle(
            veh_db,
            vehicle_id="late-car",
            description="acquired in 2024",
            fuel_type="hybrid_gasoline",
            co2_gkm=32,
            acquisition_date="2024-04-01",
        )
        add_account(veh_db, "6149", "Autres frais de véhicules", "expense")
        add_expense_account(veh_db, "late-car", "6149")

        # 2024 is in-window: the vehicle drives the account — the plain formula
        # (32 g/km → capped at 100 %), the phase-out cap starting only in 2025.
        assert vehicle_income_deductibility_overrides(veh_db, 2024) == {"6149": Decimal("1.00")}
        assert vehicle_income_deductibility_overrides(veh_db, 2025) == {"6149": Decimal("0.75")}
        # 2023 predates acquisition — no override, so dna_report uses the flat
        # DNA_INCOME_DEDUCTIBILITY["6149"] art. 66 floor instead of ~100%.
        assert "6149" not in vehicle_income_deductibility_overrides(veh_db, 2023)

    def test_year_after_disposal_falls_back_to_flat_rate(self, veh_db):
        from komptine.vehicles import (
            add_expense_account,
            add_vehicle,
            update_vehicle,
            vehicle_income_deductibility_overrides,
        )

        add_vehicle(
            veh_db,
            vehicle_id="sold-car",
            description="sold end-2024",
            fuel_type="diesel",
            co2_gkm=150,
            acquisition_date="2021-01-01",
        )
        update_vehicle(veh_db, "sold-car", disposal_date="2024-12-31")
        add_expense_account(veh_db, "sold-car", "6141")

        assert "6141" in vehicle_income_deductibility_overrides(veh_db, 2024)
        assert "6141" not in vehicle_income_deductibility_overrides(veh_db, 2025)


# Integration with dna_report()
# ---------------------------------------------------------------------------


class TestDnaReportIntegration:
    """Vehicle overrides in dna_report()."""

    def test_vehicle_overrides_flat_rate(self, veh_db):
        """Vehicle-mapped 6140 uses CO2 rate instead of flat 50%."""
        from komptine.reports import dna_report

        vid = add_vehicle(
            veh_db,
            description="Utilitaire",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        add_expense_account(veh_db, vid, "6140")

        create_journal_entry(
            veh_db,
            "2025-03-15",
            "ACH",
            "Fuel",
            [
                JournalEntryLine("6140", Decimal("1000"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("1000")),
            ],
        )
        veh_db.commit()

        dna = dna_report(veh_db, 2025)
        fuel_row = next(r for r in dna.rows if r.account_code == "6140")
        # CO2 rate: 60% (instead of flat 50%)
        assert fuel_row.income_deductibility_pct == Decimal("0.60")
        assert fuel_row.deductible_amount == Decimal("600.00")
        assert fuel_row.non_deductible_amount == Decimal("400.00")

    def test_unmapped_account_uses_flat_rate(self, veh_db):
        """Non-vehicle-mapped DNA accounts still use flat rates."""
        from komptine.reports import dna_report

        add_account(veh_db, "6130", "Restaurant", "expense")

        create_journal_entry(
            veh_db,
            "2025-06-15",
            "ACH",
            "Dinner",
            [
                JournalEntryLine("6130", Decimal("200"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("200")),
            ],
        )
        veh_db.commit()

        dna = dna_report(veh_db, 2025)
        rest_row = next(r for r in dna.rows if r.account_code == "6130")
        # Flat rate: 69% deductible
        assert rest_row.income_deductibility_pct == Decimal("0.69")

    def test_vehicle_non_dna_account_included(self, veh_db):
        """Vehicle-mapped account not in DNA tables still appears in DNA report."""
        from komptine.reports import dna_report

        vid = add_vehicle(
            veh_db,
            description="Utilitaire",
            fuel_type="diesel",
            acquisition_date="2020-01-01",
            co2_gkm=120,
        )
        add_expense_account(veh_db, vid, "6120")

        create_journal_entry(
            veh_db,
            "2025-03-15",
            "ACH",
            "Car lease",
            [
                JournalEntryLine("6120", Decimal("500"), Decimal("0")),
                JournalEntryLine("440", Decimal("0"), Decimal("500")),
            ],
        )
        veh_db.commit()

        dna = dna_report(veh_db, 2025)
        lease_row = next((r for r in dna.rows if r.account_code == "6120"), None)
        assert lease_row is not None
        assert lease_row.income_deductibility_pct == Decimal("0.60")
        assert lease_row.non_deductible_amount == Decimal("200.00")


# --- an update keeps the fuel and CO2 rule ---------------------


def test_an_update_cannot_drop_a_fossil_cars_co2(db_conn):
    """A 190 g/km diesel without its CO2 is not read as 0 g/km (fully deductible)."""
    from komptine.exceptions import ValidationError
    from komptine.vehicles import add_vehicle, get_vehicle, update_vehicle

    vid = add_vehicle(
        db_conn,
        description="Diesel",
        fuel_type="diesel",
        acquisition_date="2022-03-01",
        co2_gkm=190,
    )
    with pytest.raises(ValidationError, match="co2_gkm is required"):
        update_vehicle(db_conn, vid, co2_gkm=None)
    assert get_vehicle(db_conn, vid).co2_gkm == 190


def test_an_electric_car_switched_to_diesel_needs_its_co2(db_conn):
    from komptine.exceptions import ValidationError
    from komptine.vehicles import add_vehicle, get_vehicle, update_vehicle

    vid = add_vehicle(
        db_conn, description="EV", fuel_type="electric", acquisition_date="2023-03-01"
    )
    with pytest.raises(ValidationError, match="co2_gkm is required"):
        update_vehicle(db_conn, vid, fuel_type="diesel")
    update_vehicle(db_conn, vid, fuel_type="diesel", co2_gkm=120)
    assert (get_vehicle(db_conn, vid).fuel_type, get_vehicle(db_conn, vid).co2_gkm) == (
        "diesel",
        120,
    )


def test_a_car_made_electric_drops_its_co2(db_conn):
    from komptine.exceptions import ValidationError
    from komptine.vehicles import add_vehicle, update_vehicle

    vid = add_vehicle(
        db_conn,
        description="Diesel",
        fuel_type="diesel",
        acquisition_date="2022-03-01",
        co2_gkm=190,
    )
    with pytest.raises(ValidationError, match="must be null"):
        update_vehicle(db_conn, vid, fuel_type="electric")
    update_vehicle(db_conn, vid, fuel_type="electric", co2_gkm=None)


class TestInactiveCarHeldYears:
    """An inactive car takes the costs of the years it was held."""

    @staticmethod
    def _sold_then_inactive(conn, *, disposal_date: str | None = "2025-01-15") -> str:
        """A diesel car (120 g/km, so 60 %) held from 2019, on 6140, with 2023 fuel."""
        vid = add_vehicle(
            conn,
            description="Sold, then marked inactive",
            fuel_type="diesel",
            acquisition_date="2019-01-01",
            co2_gkm=120,
        )
        if disposal_date is not None:
            update_vehicle(conn, vid, disposal_date=disposal_date)
        update_vehicle(conn, vid, is_active=False)
        add_expense_account(conn, vid, "6140")
        TestVehicleDnaHoldingPeriod._fuel(conn, "2023-05-10")
        return vid

    @staticmethod
    def _file_return(conn, year: int, filed_at: str) -> None:
        conn.execute(
            "INSERT INTO annual_filings (year, biztax_filed_at) VALUES (?, ?)", (year, filed_at)
        )
        conn.commit()

    def test_an_inactive_car_takes_the_years_it_was_held(self, veh_db):
        vid = self._sold_then_inactive(veh_db)

        assert vehicle_income_deductibility_overrides(veh_db, 2023) == {"6140": Decimal("0.60")}
        dna = compute_vehicle_dna(veh_db, 2023)
        assert [(r.vehicle_id, r.expense_amount) for r in dna.rows] == [(vid, Decimal("1000.00"))]
        # Not the years after its disposal.
        assert vehicle_income_deductibility_overrides(veh_db, 2026) == {}

    def test_an_inactive_car_without_a_disposal_date_takes_no_year(self, veh_db):
        """Its end is unknown: it stays out of every year, as every inactive car did."""
        self._sold_then_inactive(veh_db, disposal_date=None)

        assert vehicle_income_deductibility_overrides(veh_db, 2023) == {}
        assert compute_vehicle_dna(veh_db, 2023).rows == []

    def test_a_return_filed_before_the_rule_keeps_its_old_form(self, veh_db):
        """2023's ISoc return was filed when an inactive car took no year: it stays so."""
        self._sold_then_inactive(veh_db)
        self._file_return(veh_db, 2023, "2024-09-30")

        assert vehicle_income_deductibility_overrides(veh_db, 2023) == {}
        assert compute_vehicle_dna(veh_db, 2023).rows == []

    def test_a_return_filed_from_the_rule_on_has_it(self, veh_db):
        from komptine.vehicles import INACTIVE_CAR_RULE_SINCE

        self._sold_then_inactive(veh_db)
        self._file_return(veh_db, 2023, INACTIVE_CAR_RULE_SINCE)

        assert vehicle_income_deductibility_overrides(veh_db, 2023) == {"6140": Decimal("0.60")}

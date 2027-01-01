"""Regression checks for the 2027-01-01 official incentive review."""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from app.modules.reports.statutory_calculation import resolve_statutory_qualifying_spend
from app.modules.reports.validator import ReportValidator


def _review():
    path = (Path(__file__).resolve().parents[1] / "alembic" / "versions"
            / "a20270101b01_incentive_rule_review.py")
    spec = importlib.util.spec_from_file_location("incentive_review_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def review():
    return _review()


def _row(review, territory, programme, **extra):
    return {"territory": territory, "program": programme,
            **review.PATCHES[territory, programme], **extra}


@pytest.mark.parametrize(
    "global_core,local,expected",
    [(23_500_000, 15_000_000, 4_770_000),
     (23_500_001, 15_000_000, None),
     (20_000_000, 1_999_999, None),
     (20_000_000, 2_000_000, 795_000),
     (31_000_000, 15_000_000, None),
     (20_000_000, 21_000_000, None)],
)
def test_iftc_core_boundary(review, global_core, local, expected):
    row = _row(review, "United Kingdom", "AVEC (Enhanced/IFTC)",
               programme_id="GB_IFTC", qs_engine_type="CORE_LOWER_OF",
               qualifying_spend_type="total", status="active", rate_type="tax_credit")
    base = resolve_statutory_qualifying_spend(
        row,
        {"calculation_inputs": [
            {"input_key": "global_core_expenditure", "amount": global_core},
            {"input_key": "local_core_expenditure", "amount": local},
        ]},
        absolute_cap=12_000_000,
    )
    result = ReportValidator._compute_corrected_rebate(
        row, 30_000_000, {"United Kingdom": [row]},
        statutory_qualifying_spend=base, fx_rates_from_gbp={"GBP": 1.0},
    )
    if expected is None:
        assert result is None
    else:
        assert result["net_rebate"] == pytest.approx(expected)


def test_ireland_standard_numeric_expenditure_cap(review):
    row = _row(review, "Ireland", "Section 481 Tax Credit", status="active",
               rate_type="tax_credit")
    result = ReportValidator._compute_corrected_rebate(
        row, 200_000_000, {"Ireland": [row]}, fx_rates_from_gbp={"GBP": 1.0, "EUR": 1.25},
    )
    assert result["qualifying_spend"] == pytest.approx(100_000_000)
    assert result["net_rebate"] == pytest.approx(32_000_000)
    assert row["rebate_cap_amount"] is None


def test_enhancements_do_not_enter_automatic_totals(review):
    assert review.PATCHES["Ireland", "Scéal Uplift (Irish Feature Film)"]["status"] == "blocked"
    assert review.PATCHES["Ireland", "Unscripted Production Tax Credit"]["status"] == "blocked"
    vfx = review.PATCHES["United Kingdom", "UK VFX Expenditure Credit (Uplift)"]
    assert vfx["is_supplementary"] is True
    assert "Cannot combine with IFTC" in vfx["warnings_json"]


def test_kofic_no_rebate_even_if_status_is_changed(review):
    row = _row(review, "South Korea", "KOFIC Location Incentive", status="active",
               rate_gross=25.0, rate_net=25.0)
    assert row["qs_engine_type"] == "COMPETITIVE_GRANT"
    assert review.PATCHES["South Korea", "KOFIC Location Incentive"]["status"] == "suspended"
    assert ReportValidator._compute_corrected_rebate(
        row, 1_000_000, {"South Korea": [row]},
    ) is None


def test_migration_applies_and_restores_only_target_fields(review):
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    sample = {}
    for patch in review.PATCHES.values():
        for key, value in patch.items():
            if key not in sample or sample[key] is None:
                sample[key] = value
    columns = []
    for key, value in sample.items():
        if isinstance(value, bool):
            kind = sa.Boolean()
        elif isinstance(value, (float, int)):
            kind = sa.Float()
        else:
            kind = sa.Text()
        columns.append(sa.Column(key, kind))
    programmes = sa.Table(
        "incentive_programs", metadata, sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("territory", sa.Text()), sa.Column("program", sa.Text()),
        sa.Column("last_verified_at", sa.DateTime()), *columns,
    )
    sa.Table(review._BACKUP, metadata, sa.Column("id", sa.Text(), primary_key=True),
             sa.Column("previous_values", sa.Text()))
    metadata.create_all(engine)
    with engine.begin() as conn:
        before = datetime(2026, 8, 22)
        for i, (territory, programme) in enumerate(review.PATCHES):
            conn.execute(programmes.insert().values(
                id=str(i), territory=territory, program=programme, notes="Old note",
                last_verified_at=before,
            ))
        conn.execute(programmes.insert().values(id="unrelated", territory="Canada",
                                                program="Unrelated", notes="Preserve"))
        review.apply_review(conn)
        rows = {r["program"]: r for r in conn.execute(sa.select(programmes)).mappings()}
        assert rows["Section 481 Tax Credit"]["qualifying_spend_cap_amount"] == 125_000_000
        assert rows["KOFIC Location Incentive"]["status"] == "suspended"
        assert rows["KOFIC Location Incentive"]["last_verified_at"] == before
        assert rows["AVEC (Enhanced/IFTC)"]["last_verified_at"] == datetime(2027, 1, 1)
        assert rows["Unrelated"]["notes"] == "Preserve"
        review.restore_review(conn)
        restored = list(conn.execute(sa.select(programmes)).mappings())
        assert all(r["notes"] == "Old note" for r in restored if r["id"] != "unrelated")
        assert all(r["last_verified_at"] == before for r in restored if r["id"] != "unrelated")
        assert all(r["qualifying_spend_cap_amount"] is None for r in restored)

"""Regression checks for the 2027-01-01 official incentive review."""
from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from app.modules.reports.stacking import resolve_stacking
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


@pytest.mark.parametrize(
    "local,total,budget,expected",
    [(100_000, 200_000, 200_000, 32_000),
     (99_999, 200_000, 200_000, None),
     (100_000, 199_999, 200_000, None),
     (900_000, 1_000_000, 1_000_000, 256_000),
     (2_000_000, 1_000_000, 2_000_000, None),
     (100_000, 300_000, 299_999, None),
     (150_000_000, 200_000_000, 200_000_000, 17_920_000)],
)
def test_ireland_standard_statutory_base(review, local, total, budget, expected):
    row = _row(review, "Ireland", "Section 481 Tax Credit", status="active", rate_type="tax_credit")
    base = resolve_statutory_qualifying_spend(
        row, {"calculation_inputs": [
            {"input_key": "eligible_local_spend", "amount": local},
            {"input_key": "qualified_production_expenditure", "amount": total},
        ]}, absolute_cap=100_000_000,
    )
    result = ReportValidator._compute_corrected_rebate(
        row, budget, {"Ireland": [row]}, statutory_qualifying_spend=base,
        fx_rates_from_gbp={"GBP": 1.0, "EUR": 1.25},
    )
    if expected is None:
        assert result is None
    else:
        assert result["net_rebate"] == pytest.approx(expected)
    assert row["rebate_cap_amount"] is None


def test_ireland_no_budget_proxy_or_scenario_seed(review):
    row = _row(review, "Ireland", "Section 481 Tax Credit", status="active", rate_type="tax_credit")
    assert resolve_statutory_qualifying_spend(
        row, {"scenario_spend": 1_000_000, "scenario_spend_source": "user_entered",
              "production_budget": 2_000_000},
    ) is None
    assert ReportValidator._compute_corrected_rebate(
        row, 2_000_000, {"Ireland": [row]}, fx_rates_from_gbp={"GBP": 1, "EUR": 1.25},
    ) is None


@pytest.mark.parametrize(
    "local,vfx,fmt,estimate,gross",
    [(600_000, 200_000, "feature", True, 214_000),
     (900_000, 200_000, "feature", True, 316_000),
     (900_000, 50_000, "feature", True, 291_500),
     (900_000, 200_000, "feature", False, 272_000),
     (900_000, 200_000, "animation", True, 312_000),
     (900_000, 0, "feature", True, 272_000),
     (900_000, 950_000, "feature", True, None)],
)
def test_uk_vfx_not_double_counted(review, local, vfx, fmt, estimate, gross):
    row = _row(review, "United Kingdom", "UK Audio-Visual Expenditure Credit (AVEC)",
               programme_id="GB_AVEC", qs_engine_type="CORE_LOWER_OF",
               rate_gross=34.0, rate_net=25.5, rate_type="tax_credit")
    base = resolve_statutory_qualifying_spend(
        row, {"calculation_inputs": [
            {"input_key": "local_core_expenditure", "amount": local},
            {"input_key": "global_core_expenditure", "amount": 1_000_000},
            {"input_key": "vfx_expenditure", "amount": vfx},
        ]},
    )
    if gross is None:
        assert base is None
        return
    result = ReportValidator._compute_corrected_rebate(
        row, 1_000_000, {"United Kingdom": [row]}, production_format=fmt,
        statutory_qualifying_spend=base, allow_uk_vfx_estimate=estimate,
        fx_rates_from_gbp={"GBP": 1},
    )
    assert result["gross_rebate"] == pytest.approx(gross)
    assert result["net_rebate"] == pytest.approx(gross * .75)


def test_uk_vfx_is_not_an_independent_full_additive_credit(review):
    standard = _row(review, "United Kingdom", "UK Audio-Visual Expenditure Credit (AVEC)",
                    programme_id="GB_AVEC")
    vfx = _row(review, "United Kingdom", "UK VFX Expenditure Credit (Uplift)")
    relationship = resolve_stacking(standard, vfx)
    assert relationship["stacks"] is False
    assert "less ordinary AVEC" in relationship["note"]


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

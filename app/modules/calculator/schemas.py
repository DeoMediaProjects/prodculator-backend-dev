"""What-If Calculator request / response schemas."""
from __future__ import annotations

from pydantic import BaseModel, Field, model_validator
from app.modules.reports.schemas import ScenarioCalculationInput
import math
from typing import Literal


class CalculatorStatutoryScenario(BaseModel):
    """Producer costs for one specific programme, in the request budget currency."""

    territory: str = Field(min_length=1, max_length=120)
    programme_id: str = Field(min_length=1, max_length=160)
    calculation_inputs: list[ScenarioCalculationInput] = Field(default_factory=list, max_length=32)


class ScenarioRequest(BaseModel):
    budget_amount: float = Field(
        ..., gt=0, le=100_000_000_000,
        description="Production budget in budget_currency",
    )
    budget_currency: Literal[
        "GBP", "USD", "EUR", "ZAR", "CAD", "AUD",
        "NGN", "HUF", "CZK", "MAD", "NZD", "RON", "RSD", "KRW",
    ] = "GBP"
    vfx_pct: float = Field(
        0, ge=0, le=100,
        description="VFX allocation as percentage of total budget",
    )
    production_format: Literal[
        "Feature Film", "Short Film", "TV Series", "Limited Series",
        "Mini-Series", "Documentary", "Docuseries", "Animation",
        "Animated Feature", "Animation Series",
    ] | None = "Feature Film"
    production_priority: Literal["incentive", "full", "location"] = "full"
    territories: list[str] | None = Field(
        None,
        description="Filter to specific territories (null = all covered)",
    )
    calculation_mode: Literal["planning", "statutory"] = "planning"
    statutory_scenarios: list[CalculatorStatutoryScenario] = Field(
        default_factory=list, max_length=100,
    )

    @model_validator(mode="after")
    def validate_statutory_scenarios(self):
        if self.budget_currency != "KRW" and self.budget_amount > 100_000_000:
            raise ValueError("Budget exceeds the supported currency limit")
        seen = set()
        for scenario in self.statutory_scenarios:
            key = (scenario.territory, scenario.programme_id)
            if key in seen:
                raise ValueError("Duplicate territory/programme scenario")
            seen.add(key)
            keys = set()
            for entry in scenario.calculation_inputs:
                if entry.input_key in keys:
                    raise ValueError("Duplicate statutory input")
                keys.add(entry.input_key)
                if entry.programme_id not in (None, scenario.programme_id):
                    raise ValueError("Statutory input belongs to a different programme")
                if entry.currency not in (None, self.budget_currency):
                    raise ValueError("Statutory inputs must use the budget currency")
                if entry.amount is not None and (
                    not math.isfinite(entry.amount) or entry.amount > self.budget_amount
                ):
                    raise ValueError("Statutory input must be finite and within the total budget")
        return self

    # DEPRECATED (2026-07): crew day-rates were removed from platform scope, so
    # the crew-cost baseline no longer affects scoring. Accepted and ignored to
    # keep older clients working.
    baseline: Literal["GB", "US"] = Field(
        "GB",
        description="Deprecated — retained for backward compatibility; ignored.",
    )


class TerritoryScenario(BaseModel):
    territory: str
    iso: str | None = None
    programme: str
    programme_id: str | None = None
    calculation_status: Literal["planning_estimate", "statutory_inputs_used", "not_assessed"] = "planning_estimate"
    calculation_note: str | None = None
    statutory_questions: dict[str, str] = Field(default_factory=dict)
    rate_display: str
    rate_gross: float | None = None
    rate_net: float | None = None
    rate_type: str | None = None
    estimated_rebate: float | None
    estimated_rebate_display: str
    qualifying_spend: float | None
    qualifying_spend_display: str
    qualifying_spend_pct: float | None
    atl_deduction: float | None = None
    atl_deduction_display: str | None = None
    currency_advantage_score: int
    currency_advantage_warning: str | None = None
    territory_currency: str
    fx_rate: float | None = None
    fx_rate_date: str | None = None
    # Curated cost-efficiency score (territory_profiles). None = no sourced
    # data; scoring uses a neutral 50. Crew day-rates removed 2026-07.
    cost_efficiency_score: int | None = None
    crew_depth_score: int | None = None
    crew_depth_tier: str | None = None
    infrastructure_score: int | None = None
    infrastructure_tier: str | None = None
    net_saving: float | None
    net_saving_display: str
    payment_timeline: str | None = None
    min_spend: str | None = None
    cap: str | None = None
    eligibility_note: str | None = None
    programme_note: str | None = None
    overall_score: float
    vfx_uplift_rate: float | None = None
    vfx_uplift_programme: str | None = None
    vfx_uplift_value: float | None = None
    vfx_uplift_display: str | None = None
    #: Why a VFX uplift was or was not added. Present even when no uplift
    #: applies, so a zero is explained rather than looking like missing data.
    vfx_stacking_note: str | None = None
    bankability_label: str | None = None
    financial_return_score: int | None = None
    financial_return_verdict: str | None = None


class ScenarioResponse(BaseModel):
    budget_amount: float
    budget_currency: str
    budget_gbp: float
    vfx_pct: float
    production_format: str | None = None
    production_priority: str
    fx_rates_date: str | None = None
    territories: list[TerritoryScenario]
    fx_note: str | None = None
    budget_currency_rates: dict[str, float] = Field(default_factory=dict)

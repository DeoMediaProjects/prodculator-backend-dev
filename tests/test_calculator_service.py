from __future__ import annotations

from datetime import date
import pytest
from types import SimpleNamespace

from app.modules.calculator.schemas import ScenarioRequest
from app.modules.calculator.service import CalculatorService
from app.modules.reports.builder import ReportBuilder, SCORE_WEIGHTS


class _FakeQuery:
    def __init__(self, data: list[dict]):
        self.data = data

    def select(self, *_args, **_kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=self.data)


class _FakeDB:
    def __init__(self, tables: dict[str, list[dict]]):
        self.tables = tables
        self.settings = SimpleNamespace()

    def table(self, table_name: str):
        return _FakeQuery(self.tables.get(table_name, []))


class _FakeFX:
    def __init__(self):
        self.currency_advantage_calls: list[tuple[str, str]] = []

    def convert_budget(self, amount: float, from_currency: str, to_currency: str):
        return {
            "converted": amount,
            "rate": 1.0,
            "rate_date": "2026-06-07",
            "from_currency": from_currency,
            "to_currency": to_currency,
        }

    def get_rates_batch(self, _base: str, targets: list[str]):
        return {target: (350.0 if target == 'HUF' else 1.0, date(2026, 6, 7)) for target in targets}

    def compute_currency_advantage_score(self, budget_currency: str, territory_currency: str):
        self.currency_advantage_calls.append((budget_currency, territory_currency))
        return 77, None

    def score_from_rate(self, _rate: float, budget_currency: str, territory_currency: str):
        # The calculator scores from the already-batched rate rather than
        # re-resolving the pair, so the fake mirrors that path.
        self.currency_advantage_calls.append((budget_currency, territory_currency))
        return 77, None


def _incentive() -> dict:
    return {
        "program": "Hungary Tax Rebate",
        "territory": "Hungary",
        "rate_gross": 30.0,
        "rate_net": None,
        "rate_type": "rebate",
        "currency": "HUF",
        "qualifying_spend_type": "total",
        "payment_reliability": 0.95,
        "payment_timeline_days_max": 90,
        "payment_timeline_notes": "6-12 weeks",
        "is_supplementary": False,
        "status": "active",
    }


def test_calculator_uses_budget_currency_reliability_and_profile_scores():
    incentive = _incentive()
    db = _FakeDB(
        {
            "incentive_programs": [incentive],
            "territory_profiles": [
                {
                    "territory": "Hungary",
                    "iso_code": "HU",
                    "crew_depth_tier": "established",
                    "crew_depth_score": 80,
                    "infrastructure_tier": "growing",
                    "infrastructure_score": 65,
                },
            ],
        }
    )
    service = CalculatorService(db, db.settings)
    fake_fx = _FakeFX()
    service.fx = fake_fx

    response = service.compute_scenario(
        ScenarioRequest(
            budget_amount=1_000_000,
            budget_currency="USD",
            vfx_pct=0,
            production_format="Feature Film",
            production_priority="full",
            territories=["Hungary"],
            baseline="GB",
        )
    )

    territory = response.territories[0]
    expected_strength = ReportBuilder._compute_incentive_strength(incentive)
    expected_reliability, _ = ReportBuilder._compute_reliability(incentive)
    expected_overall = (
        SCORE_WEIGHTS["full"]["incentiveStrength"] * expected_strength
        + SCORE_WEIGHTS["full"]["incentiveReliability"] * expected_reliability
        # Cost efficiency: no curated score on the profile -> neutral 50
        # (crew day-rate derivation removed 2026-07, owner-approved)
        + SCORE_WEIGHTS["full"]["costEfficiency"] * 50
        + SCORE_WEIGHTS["full"]["currencyAdvantage"] * 77
        + SCORE_WEIGHTS["full"]["crewDepth"] * 80
        + SCORE_WEIGHTS["full"]["infrastructure"] * 65
    )

    assert fake_fx.currency_advantage_calls == [("USD", "HUF")]
    assert territory.cost_efficiency_score is None
    assert territory.crew_depth_score == 80
    assert territory.crew_depth_tier == "established"
    assert territory.infrastructure_score == 65
    assert territory.infrastructure_tier == "growing"
    assert territory.financial_return_score == round(
        (expected_strength + expected_reliability) * 0.5
    )
    assert territory.overall_score == round(expected_overall, 1)


def test_calculator_displays_net_rate_and_net_rebate():
    incentive = _incentive()
    incentive["rate_gross"] = 30.0
    incentive["rate_net"] = 20.0
    incentive["currency"] = "USD"
    db = _FakeDB(
        {
            "incentive_programs": [incentive],
                "territory_profiles": [],
        }
    )
    service = CalculatorService(db, db.settings)
    fake_fx = _FakeFX()
    service.fx = fake_fx

    response = service.compute_scenario(
        ScenarioRequest(
            budget_amount=1_000_000,
            budget_currency="USD",
            vfx_pct=0,
            production_format="Feature Film",
            production_priority="full",
            territories=["Hungary"],
            baseline="GB",
        )
    )

    territory = response.territories[0]
    assert territory.rate_display == "20% net (30% gross)"
    assert territory.estimated_rebate_display == "$200,000"
    assert territory.estimated_rebate == 200_000

def test_currency_score_cannot_create_additional_cash_saving():
    db = _FakeDB({"incentive_programs": [_incentive()], "territory_profiles": []})
    service = CalculatorService(db, db.settings)
    service.fx = _FakeFX()  # Deliberately returns an unusually high score (77).
    result = service.compute_scenario(
        ScenarioRequest(budget_amount=100_000, budget_currency="USD", territories=["Hungary"])
    ).territories[0]
    assert result.currency_advantage_score == 77
    assert result.estimated_rebate == 30_000
    assert result.net_saving == result.estimated_rebate
    assert result.net_saving_display == result.estimated_rebate_display


class _NonGbpFX(_FakeFX):
    def convert_budget(self, amount: float, from_currency: str, to_currency: str):
        return {
            "converted": amount / 2, "rate": 0.5, "rate_date": "2026-12-01",
            "from_currency": from_currency, "to_currency": to_currency,
        }

    def get_rates_batch(self, _base: str, targets: list[str]):
        # GBP-anchored snapshot: USD->HUF = 10; USD->CAD = 0.75.
        rates = {"HUF": 20.0, "USD": 2.0, "GBP": 1.0, "EUR": 1.2, "KRW": 1600.0, "CAD": 1.5, "AUD": 1.8, "ZAR": 23.0}
        return {target: (rates[target], date(2026, 12, 1)) for target in targets}


def test_calculator_foreign_currency_rebate_cap_uses_gbp_cross_rate():
    programme = {**_incentive(), "rebate_cap_amount": 100_000, "rebate_cap_currency": "HUF"}
    db = _FakeDB({"incentive_programs": [programme], "territory_profiles": []})
    service = CalculatorService(db, db.settings)
    service.fx = _NonGbpFX()
    result = service.compute_scenario(
        ScenarioRequest(budget_amount=100_000, budget_currency="USD", territories=["Hungary"])
    ).territories[0]
    # HUF100k = GBP5k = USD10k. The previous wrong GBP rate yielded USD20k.
    assert result.estimated_rebate == 10_000
    assert result.net_saving == 10_000


def test_programme_switch_uses_replacement_cap_rate_and_metadata():
    original = {
        **_incentive(), "program": "Capped programme", "rate_gross": 50,
        "rate_net": 40, "cap_amount": 600_000, "cap_currency": "HUF",
        "payment_timeline_notes": "Old timeline", "qualifying_spend_min": 90_000,
    }
    alternate = {
        **_incentive(), "program": "Replacement programme", "rate_gross": 20,
        "rate_net": None, "rate_type": "cash_rebate", "rebate_cap_amount": 9_000,
        "rebate_cap_currency": "CAD", "payment_timeline_notes": "New timeline",
        "qualifying_spend_min": 300, "qualifying_spend_currency": "CAD",
    }
    db = _FakeDB({"incentive_programs": [original, alternate], "territory_profiles": []})
    service = CalculatorService(db, db.settings)
    service.fx = _NonGbpFX()
    result = service.compute_scenario(
        ScenarioRequest(budget_amount=100_000, budget_currency="USD", territories=["Hungary"])
    ).territories[0]
    assert result.programme == "Replacement programme"
    assert result.rate_gross == 20
    assert result.rate_net is None
    assert result.rate_type == "cash_rebate"
    assert result.payment_timeline == "New timeline"
    assert result.min_spend == "C$300 minimum"
    assert result.cap == "C$9K per project"
    assert result.estimated_rebate == 12_000


def test_unknown_foreign_cap_refuses_instead_of_returning_uncapped_rebate():
    from app.modules.reports.validator import ReportValidator

    row = {**_incentive(), "rebate_cap_amount": 5_000, "rebate_cap_currency": "XXX"}
    assert ReportValidator._compute_corrected_rebate(row, 100_000, {"Hungary": [row]}) is None


def test_budget_ceiling_foreign_currency_without_alternative_refuses():
    from app.modules.reports.validator import ReportValidator

    row = {**_incentive(), "cap_amount": 100_000, "cap_currency": "HUF"}
    assert ReportValidator._compute_corrected_rebate(
        row, 10_000, {"Hungary": [row]}, fx_rates_from_gbp={"HUF": 20.0}
    ) is None


def test_foreign_qualifying_spend_ceiling_uses_same_quote():
    from app.modules.reports.validator import ReportValidator

    row = {**_incentive(), "qualifying_spend_cap_amount": 60_000,
           "qualifying_spend_cap_currency": "HUF"}
    result = ReportValidator._compute_corrected_rebate(
        row, 100_000, {"Hungary": [row]}, fx_rates_from_gbp={"HUF": 20.0}
    )
    assert result["qualifying_spend"] == 3_000
    assert result["net_rebate"] == 900


class _SnapshotFX(_FakeFX):
    rates = {"GBP": 1.0, "USD": 1.25, "EUR": 1.2, "KRW": 1600.0, "CAD": 1.5, "AUD": 1.8, "ZAR": 23.0}

    def get_rates_batch(self, base, targets):
        assert base == "GBP"
        return {target: (self.rates[target], date(2026, 12, 1)) for target in targets}

    def convert_budget(self, *_args):
        raise AssertionError("Budget must use the same snapshot")


def _statutory_service():
    # Synthetic programme and quote data, not representations of Korea's live scheme.
    programme = {
        **_incentive(), "territory": "South Korea", "programme_id": "test-kr",
        "program": "Synthetic rebate", "currency": "KRW",
        "qs_engine_type": "ELIGIBLE_LOCAL_SPEND",
        "rebate_cap_amount": 16_000_000, "rebate_cap_currency": "KRW",
    }
    db = _FakeDB({"incentive_programs": [programme]})
    service = CalculatorService(db, db.settings)
    service.fx = _SnapshotFX()
    return service


def _statutory_request(currency="GBP", cost=40_000, programme="test-kr"):
    factor = _SnapshotFX.rates[currency]
    inputs = [] if cost is None else [{
        "input_key": "eligible_local_spend", "amount": cost * factor,
        "currency": currency, "input_status": "planning_assumption",
        "input_source": "user_entered",
    }]
    return ScenarioRequest(
        budget_amount=100_000 * factor, budget_currency=currency,
        calculation_mode="statutory", vfx_pct=25, territories=["South Korea"],
        statutory_scenarios=[{"territory": "South Korea", "programme_id": programme,
                              "calculation_inputs": inputs}],
    )


@pytest.mark.parametrize("currency", ["GBP", "USD", "EUR", "KRW"])
def test_statutory_equivalent_budgets_use_one_snapshot(currency):
    response = _statutory_service().compute_scenario(_statutory_request(currency))
    result = response.territories[0]
    factor = _SnapshotFX.rates[currency]
    assert response.budget_gbp == pytest.approx(100_000)
    assert response.fx_rates_date == "2026-12-01"
    assert result.fx_rate_date == response.fx_rates_date
    assert result.qualifying_spend / factor == pytest.approx(40_000)
    assert result.estimated_rebate / factor == pytest.approx(10_000)
    assert result.net_saving == result.estimated_rebate
    assert result.calculation_status == "statutory_inputs_used"
    assert result.bankability_label == "VERIFY FIRST"
    assert result.vfx_uplift_value is None


@pytest.mark.parametrize("cost,programme", [(None, "test-kr"), (40_000, "other-programme")])
def test_missing_or_previous_programme_costs_are_not_assessed(cost, programme):
    result = _statutory_service().compute_scenario(_statutory_request(cost=cost, programme=programme)).territories[0]
    assert result.estimated_rebate is None
    assert result.qualifying_spend is None
    assert result.net_saving is None
    assert result.calculation_status == "not_assessed"
    assert "eligible_local_spend" in result.statutory_questions


def test_explicit_zero_is_not_missing():
    result = _statutory_service().compute_scenario(_statutory_request(cost=0)).territories[0]
    assert result.estimated_rebate == 0
    assert result.calculation_status == "statutory_inputs_used"


def test_mixed_quote_dates_do_not_calculate_foreign_cap():
    service = _statutory_service()
    original = service.fx.get_rates_batch

    def mixed(base, targets):
        result = original(base, targets)
        result["KRW"] = (1600.0, date(2026, 11, 30))
        return result

    service.fx.get_rates_batch = mixed
    result = service.compute_scenario(_statutory_request()).territories[0]
    assert result.estimated_rebate is None
    assert "FX" in result.calculation_note


def test_incompatible_input_currency_is_rejected():
    payload = _statutory_request().model_dump()
    payload["statutory_scenarios"][0]["calculation_inputs"][0]["currency"] = "USD"
    with pytest.raises(ValueError, match="budget currency"):
        ScenarioRequest(**payload)

"""What-If Calculator scenario computation.

Reuses the existing rebate engine (ReportValidator._compute_corrected_rebate),
FX service and curated territory profiles — zero calculation duplication.
Crew day-rates were removed from platform scope (2026-07, owner-approved);
cost efficiency reads the curated territory_profiles score (neutral 50
when no sourced data exists).
"""
from __future__ import annotations

import logging
import math

from app.core.formats import canonical_format
from app.modules.incentives.v2_contracts import CANONICAL_INPUTS, ENGINE_REQUIRED_INPUTS
from app.modules.reports.statutory_calculation import (
    engine_of, is_irish_section_481, programme_required_inputs, resolve_statutory_qualifying_spend,
)
from app.modules.reports.format_eligibility import INELIGIBLE, evaluate_format_eligibility

from app.core.config import Settings
from app.core.database_client import DatabaseClient
from app.core.territories import resolve_territory
from app.modules.calculator.schemas import (
    ScenarioRequest,
    ScenarioResponse,
    TerritoryScenario,
)
from app.modules.fx.service import FXService, TERRITORY_CURRENCY
from app.modules.reports.builder import ReportBuilder, SCORE_WEIGHTS
from app.modules.reports.helpers import (
    best_incentive,
    index_incentives_by_territory,
    format_rate,
    format_cap,
    format_qualifying_spend_cap,
    is_vacuous_cap_label,
    to_float,
    currency_symbol,
    budget_to_display,
    is_zero_rate,
)
from app.modules.reports.stacking import resolve_stacking
from app.modules.reports.validator import ReportValidator

logger = logging.getLogger(__name__)



class CalculatorService:
    """Compute What-If scenario for all covered territories."""

    def __init__(
        self, supabase: DatabaseClient, settings: Settings,
    ) -> None:
        self.supabase = supabase
        self.settings = settings
        self.fx = FXService(settings)

    def compute_scenario(self, request: ScenarioRequest) -> ScenarioResponse:
        # ── 1. Fetch data from DB ──────────────────────────────────────────
        # (crew day-rates removed from platform scope 2026-07, owner-approved)
        incentives = self._fetch_table("incentive_programs")
        territory_profiles_raw = self._fetch_table("territory_profiles")
        territory_profiles = {
            row["territory"]: row
            for row in territory_profiles_raw
            if row.get("territory")
        }

        # ── 3. Index incentives by territory ───────────────────────────────
        territory_incentives = index_incentives_by_territory(incentives)

        # Filter out supplementary-only territories
        primary_territories: list[str] = []
        for t, rows in territory_incentives.items():
            if not t:
                continue
            has_primary = any(not r.get("is_supplementary") for r in rows)
            if has_primary:
                primary_territories.append(t)

        # Apply user territory filter if provided
        if request.territories:
            requested = set(request.territories)
            primary_territories = [
                t for t in primary_territories if t in requested
            ]

        # ── 5. Compute FX rates for budget → territory currencies ──────────
        target_currencies = set()
        for t in primary_territories:
            ccy = TERRITORY_CURRENCY.get(t)
            if ccy:
                target_currencies.add(ccy)
        # Include the limit currencies of all candidate programmes, including
        # replacement programmes that may differ from the territory currency.
        target_currencies.update(ReportValidator.programme_fx_currencies([
            row for territory in primary_territories
            for row in territory_incentives.get(territory, [])
        ]))
        # One GBP anchor and one quote date for all calculations and display.
        # Identity GBP is not a dated market quote. Do not blend older cached
        # rates into a newer snapshot or silently substitute a static cap rate.
        target_currencies.update((request.budget_currency, "GBP", "USD", "EUR", "KRW", "CAD", "AUD", "ZAR"))
        quotes = self.fx.get_rates_batch("GBP", sorted(target_currencies))
        from app.modules.fx.service import _FALLBACK_DATE

        valid = {
            ccy: (rate, str(day)) for ccy, (rate, day) in quotes.items()
            if ccy != "GBP" and math.isfinite(rate) and rate > 0
            and day is not None and not (str(day) == str(_FALLBACK_DATE) and math.isclose(rate, 1.0))
        }
        fx_date_str = max((day for _, day in valid.values()), default=None)
        snapshot = {ccy: rate for ccy, (rate, day) in valid.items() if day == fx_date_str}
        snapshot["GBP"] = 1.0
        base_rate = snapshot.get(request.budget_currency)
        if base_rate is None:
            return ScenarioResponse(
                budget_amount=request.budget_amount, budget_currency=request.budget_currency,
                budget_gbp=0, vfx_pct=request.vfx_pct, production_format=request.production_format,
                production_priority=request.production_priority, territories=[],
                fx_rates_date=fx_date_str, fx_note="No consistent dated quote for the budget currency.",
            )
        budget_gbp = request.budget_amount / base_rate
        fx_rates_from_budget = {
            ccy: {"rate": rate / base_rate, "rate_date": fx_date_str}
            for ccy, rate in snapshot.items()
        }
        fx_note = (
            "Dated reference rates; not live transaction quotes."
            if fx_date_str != str(_FALLBACK_DATE)
            else "Historical fallback rates; estimates only, not current transaction quotes."
        )
        declared_inputs: dict[str, list[str]] = {}
        if request.calculation_mode == "statutory":
            for row in self._fetch_table("programme_required_inputs"):
                if row.get("programme_id") and row.get("input_key") and row.get("required_for_exact") is not False:
                    declared_inputs.setdefault(row["programme_id"], []).append(row["input_key"])

        # ── 7. Compute per-territory scenarios ─────────────────────────────
        weights = SCORE_WEIGHTS.get(request.production_priority, SCORE_WEIGHTS["full"])
        territory_scenarios: list[TerritoryScenario] = []

        for territory in primary_territories:
            scenario = self._compute_territory(
                territory=territory,
                territory_incentives=territory_incentives,
                budget_gbp=budget_gbp,
                request=request,
                fx_rates_from_budget=fx_rates_from_budget,
                weights=weights,
                territory_profiles=territory_profiles,
                declared_inputs=declared_inputs,
            )
            if scenario is not None:
                territory_scenarios.append(scenario)

        # Sort by overall_score descending
        territory_scenarios.sort(key=lambda s: s.overall_score, reverse=True)

        return ScenarioResponse(
            budget_amount=request.budget_amount,
            budget_currency=request.budget_currency,
            budget_gbp=budget_gbp,
            vfx_pct=request.vfx_pct,
            production_format=request.production_format,
            production_priority=request.production_priority,
            fx_rates_date=fx_date_str,
            territories=territory_scenarios,
            fx_note=fx_note,
            budget_currency_rates={ccy: rate / base_rate for ccy, rate in snapshot.items()},
        )

    # ── Per-territory computation ──────────────────────────────────────────

    def _compute_territory(
        self,
        territory: str,
        territory_incentives: dict[str, list[dict]],
        budget_gbp: float,
        request: ScenarioRequest,
        fx_rates_from_budget: dict[str, dict],
        weights: dict[str, float],
        territory_profiles: dict[str, dict] | None = None,
        declared_inputs: dict[str, list[str]] | None = None,
    ) -> TerritoryScenario | None:
        rows = territory_incentives.get(territory, [])
        if not rows:
            return None

        strict = request.calculation_mode == "statutory"
        # Rebate arithmetic uses GBP and the same snapshot as display.
        fx_rates_from_gbp = ReportValidator.rates_from_budget(
            fx_rates_from_budget, request.budget_currency, request.budget_amount, budget_gbp,
        )
        if strict:
            primary = [r for r in rows if not r.get("is_supplementary")]
            if not primary:
                return None
            def within_ceiling(row: dict) -> bool:
                cap = to_float(row.get("cap_amount"))
                currency = (row.get("cap_currency") or "GBP").upper()
                rate = fx_rates_from_gbp.get(currency)
                if row.get("programme_id") == "GB_IFTC" and row.get("cap_basis") == "core_costs":
                    # Total budget is not the statutory ceiling. Let the producer
                    # supply the core costs, then select AVEC if they exceed it.
                    scenario = next((
                        item for item in request.statutory_scenarios
                        if item.territory == territory and item.programme_id == row.get("programme_id")
                    ), None)
                    core = next((
                        item.amount for item in scenario.calculation_inputs
                        if item.input_key == "global_core_expenditure"
                    ), None) if scenario else None
                    return not cap or (
                        rate is not None and (
                            core is None or core * budget_gbp / request.budget_amount <= cap / rate
                        )
                    )
                return not cap or (rate is not None and budget_gbp <= cap / rate)

            candidates = [
                r for r in primary if within_ceiling(r)
                and str(r.get("status") or "").lower() == "active"
                and (
                    not request.production_format
                    or evaluate_format_eligibility(r, request.production_format)["verdict"] != INELIGIBLE
                )
            ]
            best = best_incentive(candidates or primary, request.production_format)
        else:
            best = best_incentive(rows, request.production_format)
        programme_name = best.get("program_name") or best.get("program") or ""
        if not programme_name:
            return None

        programme_id = best.get("programme_id")
        questions: dict[str, str] = {}
        calculation_note = None
        if strict:
            engine = engine_of(best)
            required = list(programme_required_inputs(best, (declared_inputs or {}).get(programme_id)))
            # All engine-default requirements must be explicitly supplied too.
            required = list(dict.fromkeys([*required, *ENGINE_REQUIRED_INPUTS.get(engine, ())]))
            if all(key in CANONICAL_INPUTS for key in required):
                questions = {key: CANONICAL_INPUTS[key] for key in required}
                if is_irish_section_481(best):
                    questions["eligible_local_spend"] = "Eligible Irish expenditure"
                    questions["qualified_production_expenditure"] = "Total qualifying production cost"
            if programme_id == "GB_AVEC" and canonical_format(request.production_format) in {"feature", "tv_series"}:
                questions["vfx_expenditure"] = "Optional: eligible UK VFX costs for final claim (from 1 January 2025)"
            entry = next((
                item for item in request.statutory_scenarios
                if item.territory == territory and item.programme_id == programme_id
            ), None)
            supplied = {item.input_key: item.amount for item in entry.calculation_inputs} if entry else {}
            missing_quotes = ReportValidator.programme_fx_currencies([best]) - fx_rates_from_gbp.keys()
            corrected = None
            if best not in candidates:
                calculation_note = "No active programme within the budget ceiling and format constraints was identified."
            elif not programme_id or not required or not all(key in questions for key in required):
                calculation_note = "This programme has no complete statutory input definition."
            elif missing_quotes:
                calculation_note = "Consistent dated FX quote unavailable for programme currency or limit."
            elif any(supplied.get(key) is None for key in required):
                calculation_note = "Enter the defined qualifying expenditure for this programme."
            elif engine == "CORE_LOWER_OF" and (
                supplied["local_core_expenditure"] > supplied["global_core_expenditure"]
            ):
                calculation_note = "Local core expenditure cannot exceed global core expenditure."
            elif engine == "MULTI_BUCKET" and sum(supplied[key] for key in required) > request.budget_amount:
                calculation_note = "The combined statutory cost buckets exceed the total budget."
            else:
                # Reuse the report's statutory conversion; no scenario-spend
                # seed, no total-budget proxy, and no input from another programme.
                from app.modules.reports.service import ReportService

                statutory = ReportService._statutory_base_for(
                    best, {
                        "scenario_currency": request.budget_currency,
                        "calculation_inputs": [
                            item.model_dump() for item in entry.calculation_inputs
                            if item.input_key in questions
                        ],
                    },
                    declared_inputs=required,
                    resolve=resolve_statutory_qualifying_spend,
                    budget_currency=request.budget_currency,
                    budget_original_amount=request.budget_amount,
                    budget_gbp=budget_gbp,
                    fx_rates_from_budget=fx_rates_from_budget,
                )
                minimum = to_float(best.get("qualifying_spend_min")) or 0
                minimum_currency = (best.get("qualifying_spend_currency") or best.get("currency") or "GBP").upper()
                minimum_rate = fx_rates_from_gbp.get(minimum_currency)
                if statutory is None or statutory.amount > budget_gbp:
                    calculation_note = "The statutory base could not be resolved within the budget."
                elif minimum > 0 and (not minimum_rate or statutory.amount < minimum / minimum_rate):
                    calculation_note = "The supplied qualifying base does not establish the stated minimum spend."
                else:
                    corrected = ReportValidator._compute_corrected_rebate(
                        best, budget_gbp, territory_incentives,
                        production_format=request.production_format,
                        fx_rates_from_gbp=fx_rates_from_gbp,
                        statutory_qualifying_spend=statutory,
                        allow_uk_vfx_estimate=True,
                    )
                    calculation_note = (
                        "Conditional estimate from producer-supplied costs; eligibility and funding not verified."
                        if corrected is not None else "Programme calculation or eligibility conditions could not be resolved."
                    )
                    if corrected is not None and corrected.get("qualifying_spend_note"):
                        calculation_note += " " + corrected["qualifying_spend_note"]
            assessed = corrected is not None
            if not assessed:
                corrected = {
                    "rate_gross": to_float(best.get("rate_gross")),
                    "rate_net": to_float(best.get("rate_net")),
                    "net_rebate": None, "qualifying_spend": None,
                    "qualifying_spend_pct": None,
                }
        else:
            # Legacy planning estimates also must not silently use an unrelated
            # static rate for a candidate's stated monetary limit.
            if ReportValidator.programme_fx_currencies(rows) - fx_rates_from_gbp.keys():
                return None
            corrected = ReportValidator._compute_corrected_rebate(
                best, budget_gbp, territory_incentives,
                production_format=request.production_format,
                fx_rates_from_gbp=fx_rates_from_gbp,
            )
            if corrected is None:
                return None
            assessed = True

        # All visible metadata and stacking/ranking rules follow the programme
        # actually modelled, not the one ruled out by its budget ceiling.
        switched_programme = corrected.get("switched_programme")
        if switched_programme:
            replacement = next((row for row in rows if
                (row.get("program_name") or row.get("program")) == switched_programme), None)
            if replacement is None:
                return None
            best = replacement

        t_obj = resolve_territory(territory)
        iso = t_obj.iso if t_obj else None
        territory_currency = best.get("currency") or TERRITORY_CURRENCY.get(territory, "GBP")
        rate_type = best.get("rate_type") or ""

        def _display(gbp_amount: float | None) -> tuple[float | None, str]:
            if gbp_amount is None:
                return None, "Not assessed"
            d_amount, sym, _ = budget_to_display(
                gbp_amount, request.budget_currency, request.budget_currency,
                request.budget_amount, budget_gbp, fx_rates_from_budget,
            )
            return d_amount, f"{sym}{d_amount:,.0f}"

        rebate_gbp = corrected["net_rebate"]
        d_rebate, rebate_display = _display(rebate_gbp)
        d_qs, qs_display = _display(corrected["qualifying_spend"])
        qs_pct = corrected["qualifying_spend_pct"]

        atl_amount = corrected.get("atl_deduction_amount", 0)
        atl_display: str | None = None
        atl_budget_amount: float | None = None
        if atl_amount > 0:
            atl_budget_amount, atl_display = _display(atl_amount)

        rate_display = format_rate(corrected["rate_gross"], corrected["rate_net"]) or "N/A"
        final_programme = switched_programme or programme_name

        # ── Currency advantage ─────────────────────────────────────────────
        # Score from the rate already resolved by the batch call above. Calling
        # compute_currency_advantage_score here re-resolved the pair for every
        # territory: 37 sequential HTTP round trips per scenario, each building
        # a fresh TLS client. Because the calculator runs synchronously inside
        # an async endpoint, that blocked the entire API for the duration.
        fx_info = fx_rates_from_budget.get(territory_currency)
        if fx_info and fx_info.get("rate") is not None:
            ca_score, ca_warning = self.fx.score_from_rate(
                fx_info["rate"],
                request.budget_currency.upper(),
                territory_currency.upper(),
            )
        else:
            ca_score, ca_warning = 50, "No consistent dated FX quote."

        fx_rate = fx_info["rate"] if fx_info else None
        fx_rate_date = fx_info.get("rate_date") if fx_info else None

        # ── Cost efficiency (curated) ──────────────────────────────────────
        # Day-rate derivation removed (owner-approved). NULL profile score =
        # no sourced data -> neutral 50 (no fabricated numbers).
        territory_profile = self._get_territory_profile(territory, territory_profiles or {})
        cost_efficiency_score = self._profile_score(territory_profile, "cost_efficiency_score")
        cost_efficiency_for_score = cost_efficiency_score if cost_efficiency_score is not None else 50
        crew_depth_score = self._profile_score(territory_profile, "crew_depth_score")
        infrastructure_score = self._profile_score(territory_profile, "infrastructure_score")
        crew_depth_for_score = crew_depth_score if crew_depth_score is not None else 50
        infrastructure_for_score = infrastructure_score if infrastructure_score is not None else 50

        # ── VFX supplementary credits ──────────────────────────────────────
        vfx_uplift_rate: float | None = None
        vfx_uplift_programme: str | None = None
        vfx_uplift_value: float | None = None
        vfx_uplift_display: str | None = None

        vfx_stacking_note: str | None = None

        if request.vfx_pct > 0 and territory == "United Kingdom":
            vfx_stacking_note = "UK VFX is not added from a budget percentage; enter the optional eligible costs for a conditional final-claim estimate."
        elif strict and request.vfx_pct > 0:
            vfx_stacking_note = "Supplementary VFX credits require separate qualifying costs and eligibility; not added."
        elif request.vfx_pct > 0:
            vfx_spend_gbp = budget_gbp * (request.vfx_pct / 100.0)
            supplementary_rows = [
                r for r in rows
                if r.get("is_supplementary")
                and not is_zero_rate(r.get("rate_gross"), r.get("rate_net"))
            ]
            if supplementary_rows:
                supp = max(
                    supplementary_rows,
                    key=lambda r: to_float(r.get("rate_gross")) or to_float(r.get("rate_net")) or 0,
                )
                supp_rate = to_float(supp.get("rate_gross")) or to_float(supp.get("rate_net")) or 0

                # This path added the uplift to net saving unconditionally. The UK
                # VFX row states "Cannot combine with the IFTC enhanced rate", and
                # the reports path honours it through resolve_stacking while this
                # one did not import stacking at all — so the calculator and the
                # report disagreed about the same pair, and the calculator was the
                # one overstating. Same resolver, same answer.
                #
                # `best` is the programme actually modelled above, which is what the
                # exclusion is written against; after a cap-driven programme switch
                # that is the replacement, not the ruled-out row.
                stacking = resolve_stacking(
                    best,
                    supp,
                    primary_name=final_programme,
                    supplementary_name=supp.get("program_name") or supp.get("program"),
                )
                vfx_stacking_note = stacking.get("note")

                if supp_rate > 0 and stacking.get("stacks"):
                    vfx_uplift_rate = supp_rate
                    vfx_uplift_programme = supp.get("program_name") or supp.get("program") or ""
                    vfx_rebate_gbp = vfx_spend_gbp * (supp_rate / 100.0)
                    vfx_uplift_value, vfx_uplift_display = _display(vfx_rebate_gbp)

        # ── Estimated incentive total ─────────────────────────────────────
        # Exchange-rate denomination and a territory score are not evidence
        # of a lower production cost or additional financing. Keep the API
        # field for compatibility, but count only modelled eligible incentives.
        net_saving_gbp = rebate_gbp
        if vfx_uplift_value is not None:
            # Add VFX uplift as GBP before display conversion
            vfx_uplift_gbp = budget_gbp * (request.vfx_pct / 100.0) * ((vfx_uplift_rate or 0) / 100.0)
            net_saving_gbp += vfx_uplift_gbp

        d_net, net_display = _display(net_saving_gbp)

        # ── Cap display ────────────────────────────────────────────────────
        cap_display: str | None = None
        rebate_cap = best.get("rebate_cap_amount")
        rebate_cap_cur = best.get("rebate_cap_currency") or best.get("cap_currency") or "GBP"
        if rebate_cap is not None and to_float(rebate_cap):
            cap_display = format_cap(rebate_cap, rebate_cap_cur)
            if cap_display:
                cap_display = f"{cap_display} per project"
        if not cap_display:
            db_cap = (best.get("cap") or "").strip()
            # Same filter as ReportBuilder — the two cap chains must not disagree.
            if not is_vacuous_cap_label(db_cap):
                cap_display = db_cap
        if not cap_display:
            cap_amount = best.get("cap_amount")
            cap_currency = best.get("cap_currency") or "GBP"
            cap_display = format_cap(cap_amount, cap_currency)
        if not cap_display:
            cap_display = format_qualifying_spend_cap(
                best.get("qualifying_spend_cap_pct"),
                best.get("qualifying_spend_cap_amount"),
                best.get("qualifying_spend_cap_currency")
                or best.get("currency")
                or "GBP",
            ) or "No cap stated"

        # ── Min spend ──────────────────────────────────────────────────────
        qs_min = to_float(best.get("qualifying_spend_min"))
        qs_currency = best.get("qualifying_spend_currency") or best.get("currency") or "GBP"
        min_spend: str | None = None
        if qs_min and qs_min > 0:
            sym = currency_symbol(qs_currency)
            if qs_min >= 1_000_000:
                min_spend = f"{sym}{qs_min / 1_000_000:g}M minimum"
            elif qs_min >= 1_000:
                min_spend = f"{sym}{qs_min / 1_000:g}K minimum"
            else:
                min_spend = f"{sym}{qs_min:g} minimum"
        else:
            min_spend = "No minimum"

        # ── Payment timeline ───────────────────────────────────────────────
        payment_timeline = best.get("payment_timeline_notes")

        # ── Overall score ──────────────────────────────────────────────────
        incentive_strength = ReportBuilder._compute_incentive_strength(best)
        reliability, bankability_label = ReportBuilder._compute_reliability(best, territory_profile)
        overall_score = (
            weights.get("costEfficiency", 0) * cost_efficiency_for_score
            + weights.get("crewDepth", 0) * crew_depth_for_score
            + weights.get("infrastructure", 0) * infrastructure_for_score
            + weights.get("incentiveStrength", 0) * incentive_strength
            + weights.get("currencyAdvantage", 0) * ca_score
            + weights.get("incentiveReliability", 0) * reliability
        )

        # PR 8 — Bankability and Financial Return Score
        frs = max(0, min(100, int(round((incentive_strength * 0.50) + (reliability * 0.50)))))
        if bankability_label == "NOT BANKABLE" or frs < 45:
            frs_verdict: str = "Caution"
        elif frs >= 70 and bankability_label == "BANKABLE":
            frs_verdict = "Bankable"
        else:
            frs_verdict = "Verify First"

        if strict:
            bankability_label, frs, frs_verdict = "VERIFY FIRST", None, "Verify First"

        return TerritoryScenario(
            territory=territory,
            iso=iso,
            programme=final_programme,
            programme_id=programme_id if strict else best.get("programme_id"),
            calculation_status=("statutory_inputs_used" if assessed else "not_assessed") if strict else "planning_estimate",
            calculation_note=calculation_note if strict else "Indicative budget-based planning estimate; not assessed against actual qualifying costs.",
            statutory_questions=questions,
            rate_display=rate_display,
            rate_gross=corrected["rate_gross"],
            rate_net=corrected["rate_net"] if corrected.get("rate_net") else None,
            rate_type=rate_type or None,
            estimated_rebate=d_rebate,
            estimated_rebate_display=rebate_display,
            qualifying_spend=d_qs,
            qualifying_spend_display=qs_display,
            qualifying_spend_pct=qs_pct,
            atl_deduction=atl_budget_amount,
            atl_deduction_display=atl_display,
            currency_advantage_score=ca_score,
            currency_advantage_warning=ca_warning,
            territory_currency=territory_currency,
            fx_rate=fx_rate,
            fx_rate_date=fx_rate_date,
            cost_efficiency_score=cost_efficiency_score,
            crew_depth_score=crew_depth_score,
            crew_depth_tier=self._profile_tier(territory_profile, "crew_depth_tier"),
            infrastructure_score=infrastructure_score,
            infrastructure_tier=self._profile_tier(territory_profile, "infrastructure_tier"),
            net_saving=d_net,
            net_saving_display=net_display,
            payment_timeline=payment_timeline,
            min_spend=min_spend,
            cap=cap_display,
            eligibility_note=corrected.get("qualifying_spend_note"),
            programme_note=corrected.get("programme_note"),
            overall_score=round(overall_score, 1),
            vfx_uplift_rate=vfx_uplift_rate,
            vfx_uplift_programme=vfx_uplift_programme,
            vfx_uplift_value=vfx_uplift_value,
            vfx_uplift_display=vfx_uplift_display,
            vfx_stacking_note=vfx_stacking_note,
            bankability_label=bankability_label,
            financial_return_score=frs,
            financial_return_verdict=frs_verdict,
        )

    # ── Helpers ────────────────────────────────────────────────────────────

    def _fetch_table(self, table_name: str) -> list[dict]:
        try:
            result = self.supabase.table(table_name).select("*").execute()
            return result.data or []
        except Exception:
            logger.warning("Calculator: failed to fetch %s", table_name, exc_info=True)
            return []

    def _get_territory_profile(
        self,
        territory: str,
        territory_profiles: dict[str, dict],
    ) -> dict | None:
        if not territory_profiles:
            return None

        candidates: list[str] = [territory]
        t_obj = resolve_territory(territory)
        if t_obj:
            candidates.extend([t_obj.label, t_obj.iso])
            if t_obj.parent:
                candidates.extend([t_obj.parent.label, t_obj.parent.iso])

        seen: set[str] = set()
        for candidate in candidates:
            if not candidate or candidate in seen:
                continue
            seen.add(candidate)
            profile = territory_profiles.get(candidate)
            if isinstance(profile, dict):
                return profile

        territory_lower = territory.lower()
        for profile in territory_profiles.values():
            if not isinstance(profile, dict):
                continue
            row_territory = str(profile.get("territory") or "").lower()
            row_iso = str(profile.get("iso_code") or "").lower()
            if territory_lower in {row_territory, row_iso}:
                return profile
        return None

    @staticmethod
    def _profile_score(profile: dict | None, key: str) -> int | None:
        if not profile:
            return None
        raw = to_float(profile.get(key))
        if raw is None:
            return None
        return max(0, min(100, int(round(raw))))

    @staticmethod
    def _profile_tier(profile: dict | None, key: str) -> str | None:
        if not profile:
            return None
        raw = str(profile.get(key) or "").strip()
        return raw or None

    @staticmethod
    def _compute_incentive_strength(rate_gross: float, rate_net: float | None) -> int:
        """Map incentive rate to a 0-100 strength score."""
        rate = rate_gross or rate_net or 0
        # 0% → 0, 25% → 50, 40% → 80, 50%+ → 95
        if rate <= 0:
            return 0
        if rate >= 50:
            return 95
        return int(rate * 2)

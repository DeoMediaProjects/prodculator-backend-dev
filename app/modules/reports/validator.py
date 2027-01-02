"""Territory data integrity validator for production analysis reports.

Structural assertions for builder-generated reports and shared calculation
logic (corrected rebate computation).

Usage::

    from app.modules.reports.validator import ReportValidator

    report, warnings = ReportValidator.assert_integrity(report, datasets)
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # import cycle: statutory_calculation reads nothing from here
    from app.modules.reports.statutory_calculation import StatutoryQualifyingSpend

from app.core.audit_notes import contains_audit_text, split_audit_text
from app.modules.reports.engine_envelope import (
    assert_consistent as assert_engine_envelope_consistent,
)
from app.modules.reports.helpers import (  # noqa: F401 — re-exported for backward compat
    STALE_DAYS,
    DEFAULT_ATL_PCT,
    TAX_CREDIT_RATE_TYPES,
    STATIC_FX_TO_GBP,
    TERMINAL_LABELS,
    prog_name as _prog_name,
    index_incentives as _index_incentives,
    index_incentives_by_territory as _index_incentives_by_territory,
    best_incentive as _best_incentive,
    to_float as _to_float,
    is_zero_rate as _is_zero_rate,
    format_rate as _format_rate,
    format_cap as _format_cap,
    format_money as _format_money,
    format_millions as _format_millions,
    currency_symbol as _currency_symbol,
    budget_to_display as _budget_to_display,
    parse_money_string as _parse_money_string,
    DEFAULT_SHOOT_DAYS_PER_WEEK,
    non_entitlement_mechanism,
    mechanism_no_figure_reason,
)
from app.modules.reports.cross_section import validate_cross_section
from app.modules.reports.fabrication_guard import scrub_report
from app.modules.reports.readiness import (
    SECTION_EXPLAINER as _READINESS_EXPLAINER,
    compute_financial_readiness,
)

logger = logging.getLogger(__name__)

# Backward-compatible aliases for the underscore-prefixed module-level names
# that callers (service.py, tests) import directly.
_STALE_DAYS = STALE_DAYS
_DEFAULT_ATL_PCT = DEFAULT_ATL_PCT
_TAX_CREDIT_RATE_TYPES = TAX_CREDIT_RATE_TYPES


class ReportValidator:
    """Post-process a sanitised report dict against the source datasets."""

    @staticmethod
    def _assert_projectfacts_snapshot_consistency(report: dict) -> None:
        """Never merge a specialist result from a different input snapshot.

        Delegated to ``engine_envelope``, which identifies engine results by
        shape rather than by a list of keys. The list was a convention, and the
        failure mode of a convention is the next engine: someone adds a result
        to the report, forgets to add its key here, and this check goes on
        passing while no longer covering the thing it exists for.
        """
        assert_engine_envelope_consistent(report)

    @classmethod
    def assert_integrity(
        cls, report: dict, datasets: dict
    ) -> tuple[dict, list[str]]:
        """Lightweight structural assertions for builder-generated reports.

        Unlike the removed ``validate()`` (which patched AI-generated reports),
        this method only *checks* that the builder output is internally
        consistent.  It does not modify deterministic fields — the builder
        already set them correctly.

        The only mutations it makes are:
        - Sorting locationRankings by descending score
        - Injecting section explainers (static text)
        - Patching production format (user-submitted, must be authoritative)
        """
        warnings: list[str] = []

        cls._assert_projectfacts_snapshot_consistency(report)

        cls._assert_required_sections(report, warnings)
        cls._assert_score_bounds(report, warnings)
        cls._assert_financial_consistency(report, datasets, warnings)
        cls._assert_territory_coverage(report, datasets, warnings)
        cls._assert_ranked_territory_consistency(report, warnings)
        cls._assert_payment_timing_consistency(report, warnings)
        cls._assert_schedule_consistency(report, warnings)
        cls._assert_no_null_narratives(report, warnings)

        # Defence in depth. The prompt forbids quoting a rate or a rebate for a
        # territory that has none; this removes one if it appears anyway. Runs
        # after the structural assertions so it reads a settled report, and its
        # warnings surface rather than being swallowed — a figure caught here is
        # a prompt regression, not routine cleanup.
        warnings.extend(scrub_report(report))

        # Sort locationRankings by descending score (builder computes scores
        # but the merge step may have changed the order via AI dimensions)
        rankings = report.get("locationRankings")
        if isinstance(rankings, list) and len(rankings) > 1:
            rankings.sort(
                key=lambda loc: loc.get("score", 0) if isinstance(loc, dict) else 0,
                reverse=True,
            )
            # Re-sorting the ranking alone used to leave budgetScenarios,
            # paymentTiming and the incentive table in their pre-sort order,
            # so the recommended-territory card mixed fields from two
            # territories. Move the dependent sections with the ranking.
            from app.modules.reports.builder import ReportBuilder
            ReportBuilder.align_sections_to_rankings(report)

            # Update executiveSummary to match top-ranked territory
            top = rankings[0]
            if isinstance(top, dict) and top.get("name"):
                summary = report.get("executiveSummary")
                if isinstance(summary, dict):
                    summary["recommendedTerritory"] = top["name"]
                    if isinstance(top.get("score"), int):
                        summary["recommendedTerritoryScore"] = top["score"]

                    # Refresh financial headline from territory_financials
                    # so the headline always matches the top-ranked territory
                    territory_financials = datasets.get("_territory_financials") or {}
                    tf = territory_financials.get(top["name"])
                    if tf:
                        summary["recommendedTerritoryRebate"] = (
                            tf.get("net_rebate")
                            or tf.get("gross_rebate")
                        )
                        summary["headlineNetBudget"] = tf.get("headline_net_budget")

                    # Refresh payment speed from incentive data
                    by_territory = _index_incentives_by_territory(
                        datasets.get("incentives", [])
                    )
                    rows = by_territory.get(top["name"], [])
                    if rows:
                        # Same project facts as every other selection site, so
                        # the payment speed quoted here belongs to the programme
                        # the rest of the report is costed under.
                        best = _best_incentive(
                            rows,
                            datasets.get("_production_format"),
                            datasets.get("_project_facts"),
                        )
                        timeline = best.get("payment_timeline_notes")
                        if timeline:
                            summary["recommendedTerritoryPaymentSpeed"] = timeline

        # Financial readiness (handoff §4.1) — recomputed here, after the
        # ranking and every dependent section have settled, so the assessment
        # always anchors on the territory the report actually recommends. Only
        # for reports that already carry the section: the builder decides tier
        # eligibility, and a free preview must not gain a financial section here.
        if "financialReadiness" in report:
            readiness = compute_financial_readiness(
                report=report,
                datasets=datasets,
                request_metadata=cls._readiness_request_metadata(datasets),
            )
            if readiness:
                report["financialReadiness"] = readiness
            else:
                # The section can only vanish if its financial basis did; drop
                # it rather than leave a stale verdict beside changed figures.
                report.pop("financialReadiness", None)
                warnings.append(
                    "[readiness] financialReadiness dropped — no assessable "
                    "financial basis after validation"
                )

        # Static text — always inject
        cls._inject_section_explainers(report, datasets)

        # Production format must match user input
        cls._patch_production_format(
            report, datasets.get("_production_format"), warnings
        )

        # PROD-FIX-006 — last line of defence before the report leaves the
        # engine. Must run after every other mutation above, including the
        # section explainers, so nothing is injected past it.
        cls._strip_leaked_audit_text(report, warnings)

        # Cross-section consistency, last of all and deliberately so.
        #
        # Every assertion above checks one section against its own inputs, and every
        # defect the last review round found passed all of them: each section was
        # correct on its own terms and contradicted a neighbour. An unverified
        # programme ranked first on a rebate the same page called illustrative; a
        # BANKABLE badge above a sentence denying bankability; an August shoot placed
        # inside a March-June window; one programme pair described as both stacking and
        # mutually exclusive.
        #
        # This runs on the fully assembled report — after the AI merge, after the
        # re-sort, after every injection — because a contradiction between a computed
        # field and a sentence can only be seen once both are final. Findings are
        # warnings, not exceptions: one bad sentence in one territory should surface
        # loudly, not destroy an otherwise sound report the producer has paid for.
        warnings.extend(validate_cross_section(report, datasets))

        if warnings:
            logger.info(
                "assert_integrity found %d issues: %s",
                len(warnings),
                "; ".join(warnings[:10]),
            )
        return report, warnings

    @staticmethod
    def _readiness_request_metadata(datasets: dict) -> dict:
        """Rebuild the intake fields the readiness module reads.

        ``assert_integrity`` is given ``datasets`` but not the original request,
        so the intake values readiness needs are taken from the derived keys
        ``ReportService._inject_derived_data`` writes. Keeping this in one place
        means the readiness module never has to know that its two call sites
        source the same fields differently.
        """
        return {
            "completion_date": datasets.get("_completion_date"),
            "filming_start_date": datasets.get("_filming_start_date"),
            "filming_duration": datasets.get("_shoot_weeks"),
            "format": datasets.get("_production_format"),
        }

    @classmethod
    def _strip_leaked_audit_text(cls, report: dict, warnings: list[str]) -> None:
        """Remove any internal data-audit annotation from client-bound output.

        PROD-FIX-006. The primary fix is schema-level: audit annotations live in
        ``incentive_programs.internal_audit_notes``, which nothing in this
        package reads. This is the backstop for the case that fix cannot cover —
        a new or edited record that reintroduces an annotation into a
        narrative-facing column, or an AI narrative that echoes one back.

        Fails closed on content rather than on the request: the offending text
        is removed and the field dropped if nothing survives, so the producer
        still gets their report, and an ERROR is logged because a hit here means
        a record needs correcting upstream.
        """
        hits: list[str] = []

        def scrub(node: object, path: str) -> object:
            if isinstance(node, str):
                if not contains_audit_text(node):
                    return node
                hits.append(path)
                clean, _ = split_audit_text(node)
                return clean
            if isinstance(node, dict):
                for key in list(node.keys()):
                    scrubbed = scrub(node[key], f"{path}.{key}")
                    if scrubbed is None and isinstance(node[key], str):
                        del node[key]
                    else:
                        node[key] = scrubbed
                return node
            if isinstance(node, list):
                cleaned = []
                for i, item in enumerate(node):
                    scrubbed = scrub(item, f"{path}[{i}]")
                    # Drop list entries that were entirely audit text rather
                    # than leaving a null hole in a rendered bullet list.
                    if scrubbed is None and isinstance(item, str):
                        continue
                    cleaned.append(scrubbed)
                node[:] = cleaned
                return node
            return node

        scrub(report, "report")

        if hits:
            warnings.append(
                f"[audit-leak] internal audit text removed from {len(hits)} "
                f"field(s): {', '.join(hits[:5])}"
            )
            logger.error(
                "PROD-FIX-006 guard fired: internal audit annotation reached "
                "client-bound report output at %d location(s): %s. The "
                "underlying incentive record needs correcting — move the note "
                "to internal_audit_notes.",
                len(hits),
                "; ".join(hits[:10]),
            )

    @classmethod
    def _assert_required_sections(
        cls, report: dict, warnings: list[str]
    ) -> None:
        """Check that all top-level report sections exist."""
        required = [
            "locationRankings", "incentiveEstimates", "executiveSummary",
            "genre", "tone", "scale", "complexity",
        ]
        for key in required:
            if key not in report or report[key] is None:
                warnings.append(f"[structure] missing required section: {key}")

    @classmethod
    def _assert_score_bounds(cls, report: dict, warnings: list[str]) -> None:
        """Verify all scores are within 0-100."""
        dims = (
            "score", "costEfficiency", "crewDepth", "infrastructure",
            "incentiveStrength", "incentiveReliability", "currencyAdvantage",
        )
        for loc in report.get("locationRankings", []):
            if not isinstance(loc, dict):
                continue
            name = loc.get("name", "?")
            for dim in dims:
                val = loc.get(dim)
                if isinstance(val, (int, float)) and not (0 <= val <= 100):
                    loc[dim] = max(0, min(100, int(val)))
                    warnings.append(
                        f"[scores] {name}.{dim} clamped to 0-100 (was {val})"
                    )

    @classmethod
    def _assert_financial_consistency(
        cls, report: dict, datasets: dict, warnings: list[str]
    ) -> None:
        """Check that incentive estimates reference valid DB programmes."""
        incentives_by_program = _index_incentives(
            datasets.get("incentives", [])
        )
        for est in report.get("incentiveEstimates", []):
            if not isinstance(est, dict):
                continue
            prog = est.get("programName", "")
            if prog and prog not in incentives_by_program and prog.lower() not in incentives_by_program:
                warnings.append(
                    f"[financial] programName '{prog}' not found in DB incentives"
                )

    @classmethod
    def _assert_territory_coverage(
        cls, report: dict, datasets: dict, warnings: list[str]
    ) -> None:
        """Warn if ranked territories have no matching incentive data."""
        incentives = datasets.get("incentives", [])
        db_territories = {
            (row.get("territory") or "").lower()
            for row in incentives
            if isinstance(row, dict)
        }
        for loc in report.get("locationRankings", []):
            if not isinstance(loc, dict):
                continue
            name = (loc.get("name") or "").lower()
            if name and name not in db_territories:
                warnings.append(
                    f"[coverage] ranked territory '{loc.get('name')}' has no DB incentive data"
                )

    @classmethod
    def _assert_ranked_territory_consistency(
        cls, report: dict, warnings: list[str]
    ) -> None:
        """Every section describing ranked territories must cover the same set.

        The PDF used to declare the full ranked count in the strategy heading
        while slicing the cards to three, so a fourth ranked territory was
        counted and then never shown; weather was sliced to four, which is how
        the same territory appeared in some sections and not others. The template
        no longer slices, and this catches any future divergence at the data
        level rather than in a producer's inbox.
        """
        ranked = [
            loc.get("name") for loc in (report.get("locationRankings") or [])
            if isinstance(loc, dict) and loc.get("name")
        ]
        if not ranked:
            return
        dives = [
            d.get("name") for d in (report.get("territoryDeepDives") or [])
            if isinstance(d, dict) and d.get("name")
        ]
        missing = [name for name in ranked if name not in dives]
        if missing:
            warnings.append(
                "[territory] ranked "
                f"{'territory' if len(missing) == 1 else 'territories'} "
                f"{', '.join(missing)} "
                f"{'has' if len(missing) == 1 else 'have'} no territory-analysis entry, "
                f"so the report declares {len(ranked)} ranked territories and profiles "
                f"{len([n for n in ranked if n in dives])}"
            )

    @classmethod
    def _assert_payment_timing_consistency(
        cls, report: dict, warnings: list[str]
    ) -> None:
        """One canonical payment window per territory across every section.

        Reads the resolved ``paymentTiming`` object rather than the rendered
        strings: the strings are what a reader compares, but the object is what
        they are all supposed to come from. A disagreement here means a section
        has gone back to reading a raw column.
        """
        by_territory: dict[str, set[tuple]] = {}

        def record(territory: Any, timing: Any) -> None:
            if not territory or not isinstance(timing, dict):
                return
            window = (timing.get("minMonths"), timing.get("maxMonths"))
            if window == (None, None):
                return
            by_territory.setdefault(str(territory), set()).add(window)

        for loc in report.get("locationRankings") or []:
            if isinstance(loc, dict):
                record(loc.get("name"), loc.get("paymentTiming"))
        for dive in report.get("territoryDeepDives") or []:
            if isinstance(dive, dict):
                record(dive.get("name"), dive.get("paymentTiming"))
        for entry in ((report.get("financialAnalysis") or {}).get("paymentTiming") or []):
            if isinstance(entry, dict):
                record(entry.get("territory"), entry.get("paymentTiming"))

        # A programme note that contradicts the programme's own numeric columns is
        # a source-data fault. Surfaced rather than silently resolved, because the
        # report has to pick one and the wrong one misstates when cash arrives.
        for section in ("locationRankings", "territoryDeepDives"):
            for row in report.get(section) or []:
                if not isinstance(row, dict):
                    continue
                timing = row.get("paymentTiming")
                if isinstance(timing, dict) and timing.get("conflict"):
                    warnings.append(
                        f"[payment] {row.get('name')} payment note "
                        f"{timing.get('notes')!r} disagrees with the recorded "
                        f"{timing.get('minMonths')} to {timing.get('maxMonths')} month window; "
                        "the numeric columns were used"
                    )

        for territory, windows in by_territory.items():
            if len(windows) > 1:
                rendered = ", ".join(
                    f"{lo} to {hi} months" if lo != hi else f"{lo} months"
                    for lo, hi in sorted(windows, key=lambda w: (w[0] or 0, w[1] or 0))
                )
                warnings.append(
                    f"[payment] {territory} reports more than one payment window "
                    f"across sections: {rendered}"
                )

    @classmethod
    def _assert_schedule_consistency(
        cls, report: dict, warnings: list[str]
    ) -> None:
        """Shoot weeks and shooting days must describe one schedule.

        A report that says fourteen shooting days in one section and an eight
        week shoot in another is describing two different productions. Both are
        now derived from ``resolve_schedule``; this flags any combination that
        could not come from the same schedule model.
        """
        summary = report.get("executiveSummary") or {}
        weeks = _to_float(summary.get("shootWeeks"))
        script = report.get("scriptStats") or {}
        days = _to_float(script.get("estShootingDays"))
        if weeks is None or days is None or weeks <= 0 or days <= 0:
            return

        implied = days / DEFAULT_SHOOT_DAYS_PER_WEEK
        # One week of slack either way absorbs rounding; beyond that the two
        # figures cannot both be describing the same principal photography.
        if abs(implied - weeks) > 1.0:
            warnings.append(
                f"[schedule] {days:g} shooting days implies about "
                f"{implied:.1f} weeks at {DEFAULT_SHOOT_DAYS_PER_WEEK:g} days per week, "
                f"but the summary states {weeks:g} weeks"
            )

    @classmethod
    def _assert_no_null_narratives(
        cls, report: dict, warnings: list[str]
    ) -> None:
        """Check that AI-narrative fields were filled (not left as None)."""
        narrative_fields = ("genre", "tone", "scale", "complexity")
        for field in narrative_fields:
            if report.get(field) is None:
                warnings.append(f"[narrative] top-level '{field}' is None")

        summary = report.get("executiveSummary")
        if isinstance(summary, dict) and not summary.get("keyInsights"):
            warnings.append("[narrative] executiveSummary.keyInsights is empty")

        for loc in report.get("locationRankings", []):
            if not isinstance(loc, dict):
                continue
            name = loc.get("name", "?")
            if not loc.get("reasoning"):
                warnings.append(f"[narrative] {name} has no reasoning")
            for dim in ("costEfficiency", "crewDepth", "infrastructure"):
                if loc.get(dim) is None:
                    warnings.append(f"[narrative] {name}.{dim} is None")

    # ── corrected rebate calculation ─────────────────────────────────────────

    _REBATE_CAP_STATIC_FX: dict[str, float] = {
        "ZAR": 23.8,   # R1 -> GBP0.042 (conservative)
        "AUD": 1.95,
        "USD": 1.27,
        "EUR": 1.17,
        "CAD": 1.75,
        "NZD": 2.15,
        "KRW": 1680.0,  # KRW200M ≈ £119K
        "INR": 104.0,   # INR300M ≈ £2.9M
        "JPY": 188.0,   # JPY1B ≈ £5.3M
    }

    @classmethod
    def _amount_in_gbp(
        cls, amount: float, currency: str, fx_rates_from_gbp: dict[str, float] | None = None,
        legacy_rate: float | None = None,
    ) -> float | None:
        """Convert an amount using GBP -> currency, never a budget-currency pair.

        The existing fallback rates are retained for legacy callers. An unknown
        currency must not turn a stated ceiling into an uncapped calculation.
        """
        import math

        currency = currency.upper()
        if currency == "GBP":
            return amount
        rate = (fx_rates_from_gbp or {}).get(currency)
        if rate is None:
            rate = legacy_rate
        if rate is None:
            rate = cls._REBATE_CAP_STATIC_FX.get(currency) or STATIC_FX_TO_GBP.get(currency)
        if rate is None or not math.isfinite(rate) or rate <= 0:
            return None
        return amount / rate

    @staticmethod
    def programme_fx_currencies(rows: list[dict]) -> set[str]:
        """Include currencies of every candidate's limits, not only its territory."""
        return {
            str(row[key]).upper()
            for row in rows
            for key in ("currency", "cap_currency", "qualifying_spend_cap_currency",
                        "rebate_cap_currency", "qualifying_spend_currency")
            if row.get(key)
        }

    @staticmethod
    def rates_from_budget(
        rates: dict[str, dict], budget_currency: str,
        budget_original: float | None, budget_gbp: float,
    ) -> dict[str, float]:
        """Derive GBP -> X from the same budget conversion used by display."""
        import math
        from app.modules.fx.service import _FALLBACK_DATE

        base = budget_currency.upper()
        if not budget_original or budget_gbp <= 0:
            return {"GBP": 1.0}
        gbp_to_base = budget_original / budget_gbp
        converted = {"GBP": 1.0, base: gbp_to_base}
        for currency, info in rates.items():
            if currency.upper() in ("GBP", base):
                continue
            value = _to_float(info.get("rate"))
            if value is None or not math.isfinite(value) or value <= 0:
                continue
            # FXService uses identity on a missing fallback quote. A returned
            # 1.0 on that fallback date is not evidence of currency parity.
            if (math.isclose(value, 1.0) or math.isclose(value * gbp_to_base, 1.0)) and (
                str(info.get("rate_date", "")) == _FALLBACK_DATE.isoformat()
            ):
                continue
            converted[currency.upper()] = value * gbp_to_base
        return converted

    @classmethod
    def _compute_corrected_rebate(
        cls,
        db_row: dict,
        budget_gbp: float,
        territory_incentives: dict[str, list[dict]],
        production_format: str | None = None,
        project_facts: dict | None = None,
        fx_rate_to_gbp: float | None = None,
        statutory_qualifying_spend: "StatutoryQualifyingSpend | None" = None,
        fx_rates_from_gbp: dict[str, float] | None = None,
        allow_uk_vfx_estimate: bool = False,
    ) -> dict | None:
        """Compute the correct rebate for a single incentive programme,
        applying qualifying-spend caps, rate-tier thresholds, and ATL
        per-person deductions.  Returns None if the rate is zero/absent.

        All logic is driven by dataset fields — no territory names are
        referenced.

        ``statutory_qualifying_spend`` is the v2 path. When supplied it replaces
        Step 1 entirely: the base comes from the statutory cost figures the
        producer entered for this territory rather than from ``budget_gbp``,
        which is the substitution the Devil Wears Prada regression exists to
        prevent. ``budget_gbp`` still carries the total budget, because the
        programme ceilings and rate tiers below genuinely test the budget and not
        the spend. Omitting it keeps the legacy budget-proxy behaviour for the
        callers — the standalone calculator, the admin preview and the migration
        comparisons — that have no scenario to read from.
        """
        # Mechanism gate, ahead of any arithmetic. A programme whose statutory
        # mechanism is not an entitlement must never produce a rebate figure, and
        # its headline rate is not a rate this production can claim.
        if non_entitlement_mechanism(db_row):
            return None

        rate_gross = _to_float(db_row.get("rate_gross"))
        rate_net = _to_float(db_row.get("rate_net"))
        if (rate_gross is None or rate_gross == 0) and (rate_net is None or rate_net == 0):
            return None

        from app.core.formats import canonical_format
        from app.modules.reports.statutory_calculation import is_irish_section_481

        statutory_core = None
        # A reviewed Section 481 row cannot use the entire project budget as
        # a proxy for Irish eligible expenditure.
        irish_481 = is_irish_section_481(db_row)
        if irish_481:
            if statutory_qualifying_spend is None:
                return None
            inputs = statutory_qualifying_spend.inputs_used
            local = inputs.get("eligible_local_spend")
            total = inputs.get("qualified_production_expenditure")
            local_min = cls._amount_in_gbp(125_000, "EUR", fx_rates_from_gbp)
            total_min = cls._amount_in_gbp(250_000, "EUR", fx_rates_from_gbp)
            if (
                local is None or total is None or local_min is None or total_min is None
                or local < local_min or total < total_min or local > total or total > budget_gbp
            ):
                return None
        if statutory_qualifying_spend is not None and db_row.get("programme_id") in {"GB_AVEC", "GB_IFTC"}:
            core = statutory_qualifying_spend.inputs_used
            local = core.get("local_core_expenditure")
            statutory_core = core.get("global_core_expenditure")
            # HMRC: at least 10% of global core costs must be incurred in the UK.
            # Global core expenditure cannot be larger than the overall budget.
            if (
                local is None or statutory_core is None or statutory_core <= 0
                or local > statutory_core or statutory_core > budget_gbp
                or local < 0.10 * statutory_core
            ):
                return None

        if statutory_qualifying_spend is not None:
            # A supplied statutory base is already the programme's own definition
            # of qualifying expenditure, so none of the derivations below apply to
            # it: no assumed labour share, no percentage of budget, and — in
            # `_finish_corrected_rebate` — no above-the-line deduction, because the
            # producer's figure is net of the costs the programme excludes.
            qs_type = "statutory"
            qualifying_spend = statutory_qualifying_spend.amount
            if irish_481:
                # Certificate date is not yet collected; apply the older
                # EUR70m ceiling conservatively rather than assume EUR125m.
                old_cap = cls._amount_in_gbp(70_000_000, "EUR", fx_rates_from_gbp)
                if old_cap is None:
                    return None
                qualifying_spend = min(qualifying_spend, old_cap)
            qualifying_spend_pct = (
                (qualifying_spend / budget_gbp * 100) if budget_gbp > 0 else 100
            )
            qualifying_spend_note = statutory_qualifying_spend.note
            if irish_481:
                qualifying_spend_note = (
                    f"{qualifying_spend_note or ''} EUR70m conservative cap pending certificate date; "
                    "EUR125m applies to qualifying certifications from 28 March 2024."
                ).strip()
            if db_row.get("programme_id") == "GB_AVEC" and canonical_format(production_format) == "animation":
                # HMRC: animation AVEC is 39% gross. Do not blend with IFTC or
                # enhanced VFX; the standard statutory base is unchanged.
                rate_gross, rate_net = 39.0, 29.25
                db_row = {**db_row, "rate_tier_json": None}
                qualifying_spend_note = (
                    f"{qualifying_spend_note or ''} Conditional animation AVEC at 39% gross; "
                    "29.25% illustrative net, subject to animation and BFI eligibility."
                ).strip()
            elif (
                allow_uk_vfx_estimate and db_row.get("programme_id") == "GB_AVEC"
                and canonical_format(production_format) in {"feature", "tv_series"}
                and "vfx_expenditure" in statutory_qualifying_spend.inputs_used
            ):
                # HMRC additional VFX credit is 39% of eligible VFX less
                # normal AVEC already attributable to those costs. Allocate
                # the 80% cap reduction to VFX first, as HMRC's formula does.
                local_core = statutory_qualifying_spend.inputs_used["local_core_expenditure"]
                vfx = statutory_qualifying_spend.inputs_used["vfx_expenditure"]
                if vfx > 0:
                    cap_reduction = max(0.0, local_core - qualifying_spend)
                    already_credited = max(0.0, vfx - cap_reduction)
                    gross = 0.34 * qualifying_spend + 0.39 * vfx - 0.34 * already_credited
                    qualifying_spend += min(vfx, cap_reduction)
                    qualifying_spend_pct = qualifying_spend / budget_gbp * 100
                    rate_gross = gross / qualifying_spend * 100
                    rate_net = rate_gross * 0.75
                    db_row = {**db_row, "rate_tier_json": None}
                    qualifying_spend_note = (
                        f"{qualifying_spend_note or ''} Conditional completion-stage UK VFX estimate: "
                        "39% of qualifying UK VFX costs less ordinary AVEC already attributable "
                        "to them. Restricted to eligible costs from 1 January 2025, standard AVEC "
                        "and final BFI certification. The displayed rate is blended, not a headline rate."
                    ).strip()
        else:
            # Step 1 — qualifying spend: type-aware calculation, for db_row.
            #
            # If a programme switch happens in Step 2 this is recomputed against
            # the replacement programme, because qualifying spend is a property of
            # the programme actually being modelled — a PDV credit and a
            # total-spend credit do not measure the same base.
            qs_type, qualifying_spend, qualifying_spend_pct, qualifying_spend_note = (
                cls._qualifying_spend_for(db_row, budget_gbp, fx_rates_from_gbp)
            )
            if qualifying_spend is None:
                return None

        return cls._finish_corrected_rebate(
            db_row=db_row,
            budget_gbp=budget_gbp,
            territory_incentives=territory_incentives,
            production_format=production_format,
            project_facts=project_facts,
            fx_rate_to_gbp=fx_rate_to_gbp,
            fx_rates_from_gbp=fx_rates_from_gbp,
            rate_gross=rate_gross,
            rate_net=rate_net,
            qs_type=qs_type,
            qualifying_spend=qualifying_spend,
            qualifying_spend_pct=qualifying_spend_pct,
            qualifying_spend_note=qualifying_spend_note,
            statutory_base=statutory_qualifying_spend is not None,
            statutory_core=statutory_core,
        )

    @classmethod
    def _qualifying_spend_for(
        cls, row: dict, budget_gbp: float, fx_rates_from_gbp: dict[str, float] | None = None,
    ) -> tuple[str, float | None, float, str | None]:
        """Qualifying spend for one programme.

        Returns (qs_type, qualifying_spend, qualifying_spend_pct, note).
        ``qualifying_spend`` is None when the programme's basis requires a
        sourced share the dataset does not carry — the caller must then decline
        to produce a figure rather than fabricate one.

        'labour'      -> rate applies to qualifying labour only; use labour_pct
        'pdv'         -> rate applies to PDV/VFX work only; use pdv_pct
        'local_spend' -> rate applies to in-territory spend; apply cap_pct if set
        'total'       -> rate applies to all qualifying spend; apply cap_pct if set
        """
        qs_type = (row.get("qualifying_spend_type") or "total").lower()
        qualifying_spend_note: str | None = None
        db_row = row

        if qs_type == "labour":
            # No fabricated ratios (handoff \u00a76): a labour-only credit needs a
            # SOURCED labour share to compute a number. Without one there is no
            # honest rebate figure \u2014 the programme is presented without a
            # computed working rather than with a confident wrong number.
            labour_pct = _to_float(db_row.get("qualifying_spend_labour_pct"))
            if labour_pct is None:
                return qs_type, None, 0.0, None
            qualifying_spend = budget_gbp * (labour_pct / 100.0)
            qualifying_spend_pct = labour_pct
            qualifying_spend_note = (
                f"Labour-only credit: rate applies to qualifying labour expenditure "
                f"(sourced at {labour_pct:.0f}% of total budget). "
                f"Actual credit depends on your specific payroll split \u2014 "
                f"verify with a production accountant before including in investor documents."
            )
        elif qs_type == "pdv":
            # Same rule for PDV/VFX-only credits \u2014 no sourced share, no number.
            pdv_pct = _to_float(db_row.get("qualifying_spend_labour_pct"))
            if pdv_pct is None:
                return qs_type, None, 0.0, None
            qualifying_spend = budget_gbp * (pdv_pct / 100.0)
            qualifying_spend_pct = pdv_pct
            qualifying_spend_note = (
                f"PDV credit: rate applies to qualifying post-production, VFX, and digital "
                f"work only (sourced at {pdv_pct:.0f}% of total budget). "
                f"Does not apply to principal photography costs."
            )
        else:
            # 'total' or 'local_spend' — apply qualifying_spend_cap_pct if set
            qs_cap_pct = _to_float(db_row.get("qualifying_spend_cap_pct"))
            capped_note: str | None = None
            if qs_cap_pct is not None and 0 < qs_cap_pct < 100:
                qualifying_spend = budget_gbp * (qs_cap_pct / 100.0)
                capped_note = (
                    f"Qualifying spend is capped at {qs_cap_pct:g}% of core expenditure "
                    f"by this programme's rules — the rate applies to "
                    f"{_currency_symbol('GBP')}{qualifying_spend:,.0f}, not the full budget."
                )
            else:
                qualifying_spend = budget_gbp

            # An absolute ceiling on qualifying expenditure, which does NOT rise with
            # the budget. The UK IFTC is the case this exists for: qualifying spend is
            # MIN(80% of core expenditure, £12M), where £12M is 80% of a fixed £15M
            # reference amount. Only the percentage survived ingest before, so
            # qualifying spend scaled with the budget and was overstated by up to
            # £6.4M on projects between £15M and the £23.5M eligibility ceiling.
            qs_cap_amount = _to_float(db_row.get("qualifying_spend_cap_amount"))
            if qs_cap_amount is not None and qs_cap_amount > 0:
                cap_ccy = (db_row.get("qualifying_spend_cap_currency") or "GBP").upper()
                cap_in_gbp = cls._amount_in_gbp(qs_cap_amount, cap_ccy, fx_rates_from_gbp)
                if cap_in_gbp is None:
                    return qs_type, None, 0.0, None
                if qualifying_spend > cap_in_gbp:
                    qualifying_spend = cap_in_gbp
                    capped_note = (
                        f"Qualifying spend is capped at "
                        f"{_currency_symbol(cap_ccy)}{qs_cap_amount:,.0f} {cap_ccy} by this "
                        f"programme's rules — a fixed ceiling that does not rise with the "
                        f"budget. The rate applies to that amount, not the full budget."
                    )

            qualifying_spend_pct = (qualifying_spend / budget_gbp * 100) if budget_gbp > 0 else 100
            if qs_type == "local_spend":
                qualifying_spend_note = (
                    "Local-spend credit: rate applies to qualifying in-territory expenditure "
                    "only, not the total production budget. The figure shown assumes the full "
                    "qualifying spend is incurred in this territory."
                )
            # The percentage/absolute cap was applied to the money and rendered
            # nowhere: UK AVEC reduced qualifying spend by 20% and reported
            # "No cap". Every other branch of this method explains itself; this
            # one now does too, and the note is appended rather than replacing
            # the local-spend explanation, which is a separate fact.
            if capped_note:
                qualifying_spend_note = (
                    f"{qualifying_spend_note} {capped_note}"
                    if qualifying_spend_note
                    else capped_note
                )

        return qs_type, qualifying_spend, qualifying_spend_pct, qualifying_spend_note

    @classmethod
    def _finish_corrected_rebate(
        cls,
        *,
        db_row: dict,
        budget_gbp: float,
        territory_incentives: dict[str, list[dict]],
        production_format: str | None,
        # The same facts every other programme-selection site uses. Defaulted so
        # existing callers keep working; a caller that omits them gets the old
        # "gates untested" behaviour rather than a crash.
        project_facts: dict | None = None,
        fx_rate_to_gbp: float | None,
        fx_rates_from_gbp: dict[str, float] | None = None,
        rate_gross: float | None,
        rate_net: float | None,
        qs_type: str,
        qualifying_spend: float,
        qualifying_spend_pct: float,
        qualifying_spend_note: str | None,
        #: True when ``qualifying_spend`` came from the producer's supplied
        #: statutory cost figures rather than from a share of the budget. It
        #: suppresses the ATL assumption and blocks the programme switch below;
        #: both would reason about the replacement using the original
        #: programme's statutory base, which is a different definition.
        statutory_base: bool = False,
        statutory_core: float | None = None,
    ) -> dict | None:
        """Programme selection, rate tiers, ATL, caps — Steps 2 to 5.

        Split out of _compute_corrected_rebate so that a programme switch can
        re-enter the qualifying-spend calculation for the replacement
        programme.
        """
        import json as _json

        # Step 2 — rate-tier logic and budget-cap programme selection
        rate_tier_raw = db_row.get("rate_tier_json")
        cap_amount = _to_float(db_row.get("cap_amount"))
        programme_note: str | None = None
        switched_programme: str | None = None
        alt: dict | None = None  # set if programme switch occurs

        # If budget exceeds the programme's hard cap, this programme may not
        # apply.  Check whether the territory has an alternative programme.
        #
        # cap_basis = 'core_costs' means the cap is measured against core
        # production costs (pre-production, principal photography, post-
        # production), NOT total budget.  We still switch to the alternative
        # programme for the financial model (conservative) but append an
        # advisory note that the original programme may still apply if the
        # producer's core costs fall below the threshold.
        #
        # On the statutory path the switch cannot happen, and neither can the
        # calculation. The base was supplied under THIS programme's definition of
        # qualifying expenditure; the replacement defines its own, and the
        # producer has not given us that one. Carrying the figure across would
        # model the alternative's rate against the original's denominator, which
        # reads as a precise statutory calculation and is not one — while
        # continuing with the original programme would quote a rate the budget
        # has already ruled out. So it declines, leaving the territory without a
        # figure and with a reason.
        cap_amount_gbp = None
        if cap_amount is not None and cap_amount > 0:
            cap_amount_gbp = cls._amount_in_gbp(
                cap_amount, db_row.get("cap_currency") or "GBP", fx_rates_from_gbp,
            )
            if cap_amount_gbp is None:
                return None
        ceiling_basis = (
            statutory_core if statutory_core is not None
            and db_row.get("cap_basis") == "core_costs" else budget_gbp
        )
        capped_out = cap_amount_gbp is not None and ceiling_basis > cap_amount_gbp
        if statutory_base and capped_out:
            return None
        if capped_out:
            territory = db_row.get("territory", "")
            alt_rows = territory_incentives.get(territory, [])
            # Find a primary programme without a cap (or with a higher cap).
            # Exclude supplementary credits (e.g. VFX Expenditure Credit) — these
            # apply only to a subset of spend and must not be used as a full-budget
            # replacement when the primary programme is capped out.
            def within_ceiling(row: dict) -> bool:
                amount = _to_float(row.get("cap_amount"))
                if amount is None or amount <= 0:
                    return True
                limit = cls._amount_in_gbp(
                    amount, row.get("cap_currency") or "GBP", fx_rates_from_gbp,
                )
                return limit is not None and budget_gbp <= limit

            alternatives = [
                r for r in alt_rows
                if _prog_name(r) != _prog_name(db_row)
                and within_ceiling(r)
                and not _is_zero_rate(r.get("rate_gross"), r.get("rate_net"))
                and not r.get("is_supplementary")
                and not non_entitlement_mechanism(r)
                and (r.get("status") or "active").lower() == "active"
            ]
            if not alternatives:
                return None
            if alternatives:
                alt = _best_incentive(alternatives, production_format, project_facts)
                switched_programme = _prog_name(alt)
                cap_basis = (db_row.get("cap_basis") or "total_budget").lower()
                programme_note = (
                    f"Budget exceeds {_prog_name(db_row) or 'programme'} cap "
                    f"of {_format_cap(cap_amount, db_row.get('cap_currency') or 'GBP')} — "
                    f"{switched_programme or 'alternative programme'} applies instead"
                )
                if cap_basis == "core_costs":
                    programme_note += (
                        f". NOTE: the {_prog_name(db_row)} cap applies to core "
                        f"production costs (pre-production, principal photography, "
                        f"post-production) — NOT total budget. If your core costs "
                        f"are below "
                        f"{_format_cap(cap_amount, db_row.get('cap_currency') or 'GBP')}, "
                        f"{_prog_name(db_row)} may still apply at the higher rate "
                        f"— verify with your production accountant before accepting "
                        f"{switched_programme}"
                    )
                # Use the alternative programme's rates
                rate_gross = _to_float(alt.get("rate_gross"))
                rate_net = _to_float(alt.get("rate_net"))
                rate_tier_raw = alt.get("rate_tier_json")
                # The replacement passed its own ceiling; never use the
                # rejected programme's ceiling to suppress its rate tiers.
                cap_amount_gbp = None

                # PROD-FIX-007 — recompute qualifying spend against the
                # replacement programme's own basis, not just its cap
                # percentage. The two programmes may measure different things
                # (a PDV credit covers VFX spend only; a total-spend credit
                # covers the whole qualifying budget), so carrying the original
                # programme's base across the switch models a rate against the
                # wrong denominator.
                alt_qs_type, alt_spend, alt_pct, alt_note = (
                    cls._qualifying_spend_for(alt, budget_gbp, fx_rates_from_gbp)
                )
                if alt_spend is None:
                    # The replacement needs a sourced share the dataset lacks.
                    # Declining is correct here: a figure computed on the
                    # capped-out programme's base would be wrong, and inventing
                    # a share for the replacement would be worse.
                    return None
                qs_type = alt_qs_type
                qualifying_spend = alt_spend
                qualifying_spend_pct = alt_pct
                qualifying_spend_note = alt_note

        # If rate tiers exist and the budget does NOT exceed the cap,
        # calculate a blended rate
        effective_rate_gross = rate_gross or 0
        effective_rate_net = rate_net or 0
        if rate_tier_raw and (cap_amount_gbp is None or ceiling_basis <= cap_amount_gbp):
            try:
                tiers = (
                    _json.loads(rate_tier_raw)
                    if isinstance(rate_tier_raw, str)
                    else list(rate_tier_raw)
                )
            except (ValueError, TypeError):
                tiers = []

            if isinstance(tiers, list) and len(tiers) >= 2:
                # tier_type on tiers[0] determines how to interpret the set:
                #
                # "spend_boundary" (UK IFTC, Spain, Canary Islands, Ireland):
                #   Different rates apply to different portions of the qualifying spend.
                #   The boundary amount is parsed from the tier label and a blended rate
                #   is calculated (e.g. 53% on first £15M, 34% on remainder → blended).
                #
                # "informational" (France TRIP, Czech, Malta, US states, etc.):
                #   Tiers describe categories or conditions — the DB headline rate_gross/
                #   rate_net is the correct rate for the primary calculation scenario.
                #   No blending — use the headline rate directly.
                #
                # All rows are stamped by migration n6o7p8q9r0s1. A missing tier_type
                # is a data error; treat as informational (safe default — avoids
                # fabricating a blended rate from an unclassified label).
                import re as _re
                first_tier_type = (tiers[0].get("tier_type") or "").lower()
                tier_boundary: float | None = None

                if first_tier_type == "spend_boundary":
                    for tier in tiers:
                        label = str(tier.get("label", "")).lower()
                        amount_match = _re.search(
                            r'[\u00a3$\u20ac](\d+(?:\.\d+)?)\s*[mM]', label
                        )
                        if amount_match:
                            tier_boundary = float(amount_match.group(1)) * 1_000_000
                            break

                if tier_boundary is not None:
                    if qualifying_spend <= tier_boundary:
                        effective_rate_gross = _to_float(tiers[0].get("rate_gross")) or effective_rate_gross
                        effective_rate_net = _to_float(tiers[0].get("rate_net")) or effective_rate_net
                    else:
                        t1_gross = _to_float(tiers[0].get("rate_gross")) or 0
                        t1_net = _to_float(tiers[0].get("rate_net")) or 0
                        t2_gross = _to_float(tiers[1].get("rate_gross")) or 0
                        t2_net = _to_float(tiers[1].get("rate_net")) or 0
                        spend_t1 = tier_boundary
                        spend_t2 = qualifying_spend - tier_boundary
                        effective_rate_gross = (
                            (t1_gross * spend_t1 + t2_gross * spend_t2) / qualifying_spend
                        ) if qualifying_spend > 0 else t2_gross
                        effective_rate_net = (
                            (t1_net * spend_t1 + t2_net * spend_t2) / qualifying_spend
                        ) if qualifying_spend > 0 else t2_net

        # Step 3 — ATL (above-the-line) deduction
        #
        # Tax credit programmes typically exclude ATL costs (writer, director,
        # lead cast fees) from qualifying spend.  However two classes of
        # programme must NOT receive this deduction:
        #
        # a) atl_exempt = True: programmes where ATL/BTL distinction does not
        #    exist by statute (e.g. UK AVEC, which applies a flat rate to ALL
        #    qualifying UK expenditure regardless of ATL/BTL split).
        #
        # b) qualifying_spend_type in ("labour", "pdv"): the labour/PDV
        #    percentage already represents a BTL-weighted estimate of qualifying
        #    spend.  Applying a second ATL deduction on top double-discounts.
        #
        # Cash rebate programmes (Hungary NFI, Malta MFC) already skip ATL via
        # the rate_type check below.
        # PROD-FIX-007 — every programme attribute from here on must come from
        # the programme actually being modelled. Falling back to db_row after a
        # switch mixes two programmes' rules in one calculation, which is how
        # the Lion King report ended up applying the IFTC's cap to a rebate
        # computed at a different programme's rate.
        active_row = alt if alt is not None else db_row
        rate_type = (active_row.get("rate_type") or "").lower()
        atl_exempt = bool(active_row.get("atl_exempt"))
        cap_per_person = _to_float(active_row.get("cap_per_person"))
        atl_deduction_note: str | None = None
        atl_deduction_amount: float = 0.0
        qualifying_spend_before_atl = qualifying_spend
        # c) statutory_base: the producer supplied the qualifying figure under the
        #    programme's own definition, which already excludes whatever that
        #    programme excludes. The 15% assumption exists to approximate that
        #    exclusion from a total budget; applied to a figure that has already
        #    been through it, it discounts a real number by a ratio nobody
        #    sourced and reports the result as the statutory amount.
        apply_atl = (
            rate_type in _TAX_CREDIT_RATE_TYPES
            and not atl_exempt
            and not statutory_base
            and qs_type not in ("labour", "pdv")
        )
        if apply_atl:
            atl_est = budget_gbp * _DEFAULT_ATL_PCT
            atl_deduction_amount = atl_est
            qualifying_spend = max(0, qualifying_spend - atl_est)
            # PROD-FIX-007b (FIX-07 companion). atl_est is computed from
            # budget_gbp, i.e. it IS a GBP amount. This used to be labelled with
            # the programme's own currency symbol (e.g. "$") instead of GBP's
            # ("£"), so a report for a USD-denominated territory stated
            # "ATL deduction estimated at 15% of budget ($6,884)" when 6,884 was
            # actually the GBP figure with a $ sign swapped in — the exact
            # currency-mislabelling bug the FIX-07 review found live. The caller
            # (ReportService._pre_compute_territory_financials) separately
            # re-derives the correctly-converted display-currency amount and
            # substitutes it into this note; the GBP figure below is only ever
            # shown as-is for a GBP-currency territory, where it was already
            # correct.
            symbol = _currency_symbol("GBP")
            atl_deduction_note = (
                f"ATL deduction estimated at {_DEFAULT_ATL_PCT:.0%} of budget "
                f"({symbol}{atl_est:,.0f})"
            )
            if cap_per_person is not None and cap_per_person > 0:
                # cap_per_person_currency is the fallback for this addendum only;
                # it is unrelated to the GBP amount above, so it must still be
                # derived from the programme's own currency, not GBP.
                currency_label = active_row.get("currency") or "GBP"
                cap_currency = active_row.get("cap_per_person_currency") or currency_label
                atl_deduction_note += (
                    f". Per-person ATL fee cap of "
                    f"{_currency_symbol(cap_currency)}{cap_per_person:,.0f} "
                    f"may further reduce qualifying spend — verify individual fee allocations"
                )
        elif cap_per_person is not None and cap_per_person > 0:
            # Per-person wage cap set but programme is not a tax-credit type (e.g.
            # transferable_tax_credit such as Georgia EIIA) — no blanket ATL deduction
            # applies, but the per-person cap must still be surfaced as a risk note.
            currency_label = active_row.get("currency") or "GBP"
            cap_currency = active_row.get("cap_per_person_currency") or currency_label
            atl_deduction_note = (
                f"Per-person wage cap: {_currency_symbol(cap_currency)}{cap_per_person:,.0f}"
                f" per individual \u2014 wages above this threshold are not qualifying spend."
                f" On high-budget productions with expensive talent, this materially reduces"
                f" the actual credit received. Verify full payroll breakdown before modelling."
            )

        # Step 4 — compute rebate
        gross_rebate = qualifying_spend * (effective_rate_gross / 100.0)
        net_rebate = qualifying_spend * (effective_rate_net / 100.0) if effective_rate_net else gross_rebate

        # Step 5 — hard rebate cap enforcement
        #
        # rebate_cap_amount is the maximum grant issued per project (e.g. South
        # Africa R25M).  This is DISTINCT from cap_amount, which is a budget
        # threshold that triggers programme switching.
        #
        # If the computed gross_rebate exceeds the cap (converted to GBP), the
        # rebate is reduced to the cap.  fx_rate_to_gbp (GBP->cap_currency) is
        # passed in from the caller when live FX data is available; otherwise the
        # static fallback table is used (erring conservative — smaller GBP cap).
        #
        # PROD-FIX-007 — read from active_row, not db_row. When a switch has
        # occurred, db_row is the programme that was ruled out; applying its
        # rebate ceiling to the replacement's output is what produced the
        # "capped at 6,360,000 GBP" figure in the Lion King report, where
        # £6.36M is the IFTC's project cap and the rebate had been computed at
        # a different programme's rate entirely.
        rebate_cap_note: str | None = None
        rebate_cap_raw = _to_float(active_row.get("rebate_cap_amount"))
        if rebate_cap_raw and rebate_cap_raw > 0:
            cap_currency = (active_row.get("rebate_cap_currency") or "GBP").upper()
            cap_gbp = cls._amount_in_gbp(
                rebate_cap_raw, cap_currency, fx_rates_from_gbp,
                # Legacy single-rate callers only know the ORIGINAL cap currency.
                legacy_rate=fx_rate_to_gbp if alt is None else None,
            )
            if cap_gbp is None:
                return None
            if max(gross_rebate, net_rebate) > cap_gbp:
                cap_sym = _currency_symbol(cap_currency)
                rebate_cap_note = (
                    f"Rebate capped at {cap_sym}"
                    f"{rebate_cap_raw / 1_000_000:g}M {cap_currency} per project \u2014 "
                    f"calculated rebate exceeds this ceiling and has been reduced to "
                    f"the programme maximum"
                )
                # rebate_cap_amount is a ceiling on the GROSS credit. Assigning it
                # to net_rebate as well overstated the investor-facing figure by
                # the whole gross-to-net haircut: the UK IFTC ceiling is £6.36M
                # gross, whose net value is £4.77M (× 39.75/53), and every capped
                # project reported £6.36M net — 33% high on the one number the
                # AVEC row's own ai_rule says must never be overstated.
                #
                # The cap binds on gross; net is then the same proportion of the
                # capped gross that the programme's own rates describe. With no
                # usable rate pair there is no defensible ratio, so net follows
                # gross rather than inventing one.
                if effective_rate_gross > 0 and effective_rate_net > 0:
                    net_rebate = cap_gbp * (effective_rate_net / effective_rate_gross)
                else:
                    net_rebate = cap_gbp
                gross_rebate = min(gross_rebate, cap_gbp)

        result: dict = {
            "qualifying_spend": qualifying_spend,
            "qualifying_spend_before_atl": qualifying_spend_before_atl,
            "qualifying_spend_pct": qualifying_spend_pct,
            "atl_deduction_amount": atl_deduction_amount,
            "rate_gross": effective_rate_gross,
            "rate_net": effective_rate_net,
            "gross_rebate": gross_rebate,
            "net_rebate": net_rebate,
            "programme_note": programme_note,
            "switched_programme": switched_programme,
        }
        if atl_deduction_note:
            result["atl_deduction_note"] = atl_deduction_note
        if rebate_cap_note:
            result["rebate_cap_note"] = rebate_cap_note
        if qualifying_spend_note:
            result["qualifying_spend_note"] = qualifying_spend_note
        return result

    # ── production format enforcement ────────────────────────────────────────

    @classmethod
    def _patch_production_format(
        cls,
        report: dict,
        production_format: str | None,
        warnings: list[str],
    ) -> None:
        """Enforce the user-submitted production format across all sections.

        The AI may infer a different format from the script title (e.g. writing
        "Feature Film" when the user submitted "TV Series").  The user-submitted
        format is authoritative.
        """
        if not production_format:
            return

        # Top-level "scale" field often contains format references
        scale = report.get("scale")
        if isinstance(scale, str) and production_format.lower() not in scale.lower():
            old_scale = scale
            # Replace common misidentified format labels
            for wrong_format in (
                "Feature Film", "Feature", "Short Film", "TV Series",
                "Limited Series", "Mini-Series", "Documentary", "Docuseries",
                "Animation", "Animated Feature", "Commercial", "Music Video",
            ):
                if wrong_format.lower() in scale.lower() and wrong_format.lower() != production_format.lower():
                    scale = scale.replace(wrong_format, production_format)
                    break
            if scale == old_scale and production_format.lower() not in scale.lower():
                # No known format found to replace — append the correct format
                scale = f"{scale} ({production_format})"
            report["scale"] = scale
            warnings.append(
                f"[scale] format harmonised: {old_scale!r} → {scale!r}"
            )

        # executiveSummary.format
        summary = report.get("executiveSummary")
        if isinstance(summary, dict):
            fmt = summary.get("format")
            if isinstance(fmt, str) and fmt.lower() != production_format.lower():
                warnings.append(
                    f"[executiveSummary] format overridden: {fmt!r} → {production_format!r}"
                )
                summary["format"] = production_format

        # productionOverview.format / productionOverview.scale
        overview = report.get("productionOverview")
        if isinstance(overview, dict):
            for field in ("format", "scale"):
                val = overview.get(field)
                if isinstance(val, str) and production_format.lower() not in val.lower():
                    for wrong_format in (
                        "Feature Film", "Feature", "Short Film", "TV Series",
                        "Limited Series", "Mini-Series", "Documentary",
                    ):
                        if wrong_format.lower() in val.lower() and wrong_format.lower() != production_format.lower():
                            new_val = val.replace(wrong_format, production_format)
                            warnings.append(
                                f"[productionOverview.{field}] format harmonised: {val!r} → {new_val!r}"
                            )
                            overview[field] = new_val
                            break

    # ── section explainers ───────────────────────────────────────────────────

    @classmethod
    def _inject_section_explainers(cls, report: dict, datasets: dict) -> None:
        """Inject hardcoded plain-English section explainers per v3 spec Section 09."""
        # Gather template variables
        budget_currency = datasets.get("_budget_currency") or "GBP"

        # Keys must be snake_case and nested under scriptAnalysis to match
        # the Jinja2 template (report.scriptAnalysis.sectionExplainers.*).
        explainers = {
            "executive_summary": (
                "How we read your script: We identified scene counts, "
                "interior/exterior ratios, named locations, and languages "
                "actually spoken to build the analysis below. "
                "All figures are estimates — always verify with qualified professionals."
            ),
            "location_strategy": (
                f"How we score territories: Each territory is rated 0\u2013100 across six "
                f"dimensions (Cost Efficiency, Crew Depth, Infrastructure, Incentive "
                f"Strength, Currency Advantage, Incentive Reliability), weighted by your "
                f"stated production priority. Your budget currency ({budget_currency}) is "
                f"compared against each territory's local currency to calculate "
                f"purchasing power advantage."
            ),
            "financial_analysis": (
                "How we calculate rebates: We apply the qualifying spend rule "
                "(typically 80% of budget), check programme caps, then apply gross and net rates. "
                "For tax credit programmes that distinguish above-the-line (ATL) costs "
                "(e.g. Canada PSTC), an estimated 15% ATL deduction is applied to the "
                "qualifying spend base. Programmes with no ATL/BTL distinction — "
                "notably the UK Audio-Visual Expenditure Credit (AVEC), which applies "
                "a flat rate to ALL qualifying expenditure — are not subject to this "
                "deduction. The headline number is your estimated out-of-pocket budget "
                "after incentives. All figures are estimates — verify with a production "
                "accountant and the relevant film commission before including in "
                "investor documents."
            ),
            "territory_deep_dives": (
                "How to read territory profiles: Each territory below includes a "
                "breakdown of its incentive programmes and location-specific "
                "considerations drawn from your script analysis."
            ),
            "incentive_analysis": (
                "How incentives work: A tax incentive is money returned to your "
                "production after you spend it in that territory. The rate tells you "
                "how much you get back per pound/dollar/euro of qualifying spend. "
                "The qualifying spend rule limits which spend counts (e.g. 80% of "
                "total budget). The payment timeline tells you when you receive it. "
                "Bankability indicates whether a lender will advance funds against "
                "the incentive before it is paid out — 'BANKABLE' means the "
                "incentive has a strong enough track record of timely payment that "
                "most gap/cash-flow lenders will accept it as collateral in your "
                "financing plan; 'CONDITIONALLY BANKABLE' means some lenders will "
                "accept it with a discount or additional security; 'NOT BANKABLE' "
                "means payment is too slow or uncertain to rely on for cash-flow "
                "financing."
            ),
            "funding_opportunities": (
                "How we select funding opportunities: Grants and funds are matched "
                "by territory relevance, eligibility criteria, and current open status. "
                "Always verify deadlines and requirements directly with the funding body."
            ),
            "weather_logistics": (
                "How we assess weather: We look up monthly rainfall, temperature, "
                "storm risk, and daylight hours for your specific shoot months in "
                "each territory, then cross-reference with your script's exterior "
                "scene percentage. High exterior + rainy shoot month = a flag. "
                "All data is from historical averages — actual conditions will vary."
            ),
            "comparable_productions": (
                "How we select comparables: Comparables are matched on genre, budget "
                "tier (within 0.5x\u20132x of your budget), and territory relevance. We "
                "note explicitly when a comparable has a meaningful budget gap from "
                "your production."
            ),
            "financial_readiness": _READINESS_EXPLAINER,
        }

        # Nest under scriptAnalysis so the template can access via
        # report.scriptAnalysis.sectionExplainers.<key>
        sa = report.get("scriptAnalysis")
        if isinstance(sa, dict):
            sa["sectionExplainers"] = explainers
        else:
            report["scriptAnalysis"] = {"sectionExplainers": explainers}

        # Also keep a top-level reference for any non-template consumers
        report["sectionExplainers"] = explainers


# ── Helpers ───────────────────────────────────────────────────────────────────
# All helper functions have been extracted to app/modules/reports/helpers.py
# and are imported at the top of this file with underscore-prefixed aliases
# (e.g. _prog_name, _index_incentives, etc.) for full backward compatibility.

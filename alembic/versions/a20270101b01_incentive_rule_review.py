"""Correct seven UK, Ireland and South Korea programme records.

Source review: 2027-01-01. This migration does not approve any formula or
reactivate Korea. It preserves a field-level rollback snapshot. Run against an
isolated database before any deployment.

Revision ID: a20270101b01
Revises: c3d4e5f6a7b9
"""
from __future__ import annotations

import json
from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "a20270101b01"
down_revision = "c3d4e5f6a7b9"
branch_labels = None
depends_on = None

_UK = "https://www.gov.uk/guidance/claim-audio-visual-expenditure-credits-for-corporation-tax"
_UK_CORE = "https://www.gov.uk/hmrc-internal-manuals/creative-industries-expenditure-credit-manual/crec021120"
_UK_VFX = "https://www.gov.uk/hmrc-internal-manuals/creative-industries-expenditure-credit-manual/crec061410"
_IE = "https://www.revenue.ie/en/companies-and-charities/reliefs-and-exemptions/film-relief/index.aspx"
_IE_MANUAL = "https://www.revenue.ie/en/tax-professionals/tdm/income-tax-capital-gains-tax-corporation-tax/part-15/15-02-04.pdf"
_SCEAL = "https://www.revenue.ie/en/companies-and-charities/reliefs-and-exemptions/film-relief/lower-budget-film.aspx"
_IE_VFX = "https://www.revenue.ie/en/companies-and-charities/reliefs-and-exemptions/film-relief/enhanced-credit-vfx.aspx"
_UNSCRIPTED = "https://www.revenue.ie/en/companies-and-charities/reliefs-and-exemptions/unscripted-production-corporation-tax-credit/index.aspx"
_KR = "https://www.kofic.or.kr/kofic/business/prom/introPromotion.do"
_KR_ALT = "https://m.koreanfilm.or.kr/mobile3/coproduction/incentive.jsp"
_BACKUP = "incentive_rule_review_20270101_backup"


def _prose(source, notes, formula, basis, warnings, rule, **fields):
    return {
        "source_url": source, "notes": notes, "eligibility_notes": notes,
        "calc_formula": formula, "qs_basis": basis,
        "warnings_json": json.dumps(warnings), "ai_rule": rule,
        **fields,
    }


# Monetary amounts are native currency, never GBP approximations.
PATCHES = {
    ("United Kingdom", "UK Audio-Visual Expenditure Credit (AVEC)"): _prose(
        _UK,
        "Standard AVEC is available to qualifying films and TV at any budget. "
        "British certification, applicable format requirements and at least 10% UK core costs apply.",
        "Credit = 34% x MIN(actual UK core expenditure, 80% x global core expenditure); "
        "39% for qualifying animation or children's TV. Net illustration at 25% CT: 25.5% or 29.25%.",
        "Lower of actual qualifying UK core costs and 80% of global core costs.",
        ["Standard AVEC has no minimum £23.5m budget.",
         "39% for qualifying animation or children's TV; not an automatic uplift for every film.",
         "Net cash depends on tax and the statutory payment steps.",
         "UK core costs must be at least 10% of global core costs."],
        "Use 34% gross / 25.5% illustrative net for standard AVEC. "
        "Do not exclude small films or claim eligibility from budget alone. "
        "The 39% animation/children's rate requires the qualifying category.",
        qualifying_spend_cap_pct=80.0, cap_amount=None, cap_currency=None,
        budget_eligibility_ceiling=None, atl_exempt=True,
        legal_reference=_UK,
    ),
    ("United Kingdom", "AVEC (Enhanced/IFTC)"): _prose(
        _UK,
        "Certified low-budget theatrical film: global core costs at most £23.5m, "
        "BFI low-budget certification, British cultural test, UK writer/director or official co-production, "
        "and at least 10% UK core costs. No tapered IFTC rate.",
        "If eligible, QS = MIN(actual UK core expenditure, 80% x global core expenditure, £12m); "
        "gross = QS x 53%; illustrative net = gross x 75%. No IFTC above £23.5m global core costs.",
        "£15m global core reference limit produces £12m qualifying-spend ceiling at 80%.",
        ["£23.5m GLOBAL CORE expenditure eligibility ceiling; not total budget.",
         "£12m qualifying expenditure ceiling; £6.36m gross / £4.77m illustrative net maximum.",
         "No taper. Cannot claim IFTC and additional VFX credit for the same production.",
         "Eligible costs from 1 April 2024; claims from 1 April 2025; BFI certification required."],
        "Only quote a conditional IFTC estimate with the defined core costs and certification requirements. "
        "Never treat the enhanced rate as guaranteed or blend a tapered rate.",
        rate_gross=53.0, rate_net=39.75, net_rate_pct=39.75,
        rate="53%", rate_gross_display="53%", rate_net_display="39.75%",
        qualifying_spend_cap_pct=80.0, qualifying_spend_cap_amount=12000000.0,
        qualifying_spend_cap_currency="GBP", cap_amount=23500000.0,
        cap_currency="GBP", cap_basis="core_costs",
        budget_eligibility_ceiling="GBP 23,500,000 global core expenditure (inclusive)",
        rebate_cap_amount=6360000.0, rebate_cap_currency="GBP",
        cap="GBP 6,360,000 gross / GBP 4,770,000 illustrative net",
        rebate_cap_display="GBP 6,360,000 gross / GBP 4,770,000 illustrative net",
        rate_tier_json=None, qualifying_spend_min=None, qualifying_spend_currency=None,
        atl_exempt=True, legal_reference=_UK_CORE,
    ),
    ("United Kingdom", "UK VFX Expenditure Credit (Uplift)"): _prose(
        _UK,
        "Additional credit for qualifying UK visual effects costs of productions using standard 34% AVEC. "
        "Claims from 1 April 2025 for eligible VFX costs from 1 January 2025.",
        "Qualifying VFX costs receive 39% gross and are exempt from the 80% cap. "
        "Calculate the normal 34% AVEC separately under HMRC rules; never add a second full credit on the same costs.",
        "Qualifying UK VFX expenditure only; not all post-production or total budget.",
        ["Cannot combine with IFTC or the 39% animation/children's programme rate.",
         "39% is the total VFX rate, not a further 39 percentage points on top of AVEC.",
         "Requires actual qualifying UK VFX expenditure."],
        "Do not automatically stack VFX with another credit. Model only with separate eligible VFX costs "
        "and the lawful primary-credit interaction.",
        qualifying_spend_cap_pct=100.0, is_supplementary=True, legal_reference=_UK_VFX,
    ),
    ("Ireland", "Section 481 Tax Credit"): _prose(
        _IE,
        "Irish producer company and Ministerial cultural certificate before production. "
        "At least EUR 125,000 eligible Irish expenditure and EUR 250,000 total cost of production; "
        "format-specific requirements apply. No blanket theatrical-release requirement.",
        "Credit = 32% x MIN(eligible Irish expenditure, 80% x total qualifying production cost, EUR125m).",
        "EUR125m eligible expenditure cap for certifications from 28 March 2024; older certificates use EUR70m.",
        ["No additional 25% corporation-tax deduction from the Irish credit.",
         "Use actual eligible expenditure; not all local or above-the-line spend automatically qualifies.",
         "VFX: qualifying certifications from 16 July 2026, EUR1m relevant Irish VFX minimum; "
         "40% on first EUR10m eligible expenditure only, then 32%. Initial claims at 32%. "
         "Do not assume the uplift without the required certification.",
         "Scéal is a separate conditional enhanced rate, not an additional credit."],
        "Use standard 32% subject to actual eligible costs, certification and limits. "
        "Do not automatically add Scéal or VFX uplift. Older certificates may have a lower cap.",
        rate_gross=32.0, rate_net=32.0, net_rate_pct=32.0,
        qs_engine_type="ELIGIBLE_LOCAL_SPEND",
        qualifying_spend_type="local_spend", qualifying_spend_cap_pct=80.0,
        qualifying_spend_cap_amount=125000000.0, qualifying_spend_cap_currency="EUR",
        qualifying_spend_min=125000.0, qualifying_spend_currency="EUR",
        rebate_cap_amount=None, rebate_cap_currency=None, cap_type="qualifying_spend",
        cap="EUR 125,000,000 eligible expenditure (new certificates)",
        rebate_cap_display="EUR 125,000,000 eligible expenditure (new certificates)",
        rate_tier_json=None, atl_exempt=True, legal_reference=_IE_MANUAL + "\n" + _IE_VFX,
    ),
    ("Ireland", "Scéal Uplift (Irish Feature Film)"): _prose(
        _SCEAL,
        "40% enhanced Section 481 rate for a qualifying feature or feature-length animation, "
        "certified from 20 May 2025, intended for Irish theatrical release, with a qualifying Irish/EEA "
        "national or ordinarily resident key creative and qualifying expenditure strictly below EUR20m.",
        "If all lower-budget film criteria are met: 40% x standard Section 481 qualifying base. "
        "EUR20m is an eligibility threshold, not a tranche or a cap on local expenditure.",
        "Same lower-of formula as standard Section 481. Total qualifying expenditure must be below EUR20m.",
        ["Not an automatic 40% rate at or above EUR20m.",
         "EEA creative-role criteria, not Irish citizenship alone.",
         "Do not stack with standard 32% or assume an additional 8% grant."],
        "Do not include Scéal in automated cash totals until the required qualifying expenditure, "
        "creative role and certificate checks are implemented and approved.",
        status="blocked", calculation_verification_status="blocked",
        qualifying_spend_cap_pct=80.0, qualifying_spend_cap_amount=125000000.0,
        qualifying_spend_cap_currency="EUR", qualifying_spend_min=125000.0,
        qualifying_spend_currency="EUR", cap_amount=None, cap_currency=None,
        budget_eligibility_ceiling="Qualifying expenditure strictly below EUR 20,000,000",
        cap="EUR 20,000,000 eligibility threshold (strictly below); not a spend tranche",
        rebate_cap_display="EUR 20,000,000 eligibility threshold (strictly below)",
        rebate_cap_amount=None, rebate_cap_currency=None, rate_tier_json=None,
        atl_exempt=True, legal_reference=_IE_MANUAL,
        calculation_verification_note="Official criteria reviewed; automated eligibility and exact input route pending.",
    ),
    ("Ireland", "Unscripted Production Tax Credit"): _prose(
        _UNSCRIPTED,
        "Section 487A for certified qualifying unscripted programmes. "
        "Eligible expenditure at least EUR125,000; qualifying expenditure greater than EUR250,000. "
        "On-screen services excluded. Only expenditure after commencement qualifies.",
        "20% x MIN(eligible Irish expenditure, 80% x total production cost, EUR15m).",
        "EUR15m eligible expenditure ceiling, not a budget ceiling or rebate cap.",
        ["Cultural test and programme-specific eligibility required.",
         "Do not classify every documentary or factual film as qualifying unscripted TV.",
         "On-screen services excluded; commencement and certification must be checked."],
        "Do not automatically include Section 487A in report totals until format, "
        "certification, commencement and statutory inputs are established.",
        status="blocked", calculation_verification_status="blocked",
        qualifying_spend_cap_pct=80.0, qualifying_spend_cap_amount=15000000.0,
        qualifying_spend_cap_currency="EUR", qualifying_spend_min=125000.0,
        qualifying_spend_currency="EUR", rebate_cap_amount=None, rebate_cap_currency=None,
        cap="EUR 15,000,000 eligible expenditure",
        rebate_cap_display="EUR 15,000,000 eligible expenditure",
        cap_type="qualifying_spend", rate_tier_json=None, atl_exempt=True,
        legal_reference=_UNSCRIPTED,
        calculation_verification_note="Official formula reviewed; automated format and exact input route pending.",
    ),
    ("South Korea", "KOFIC Location Incentive"): _prose(
        _KR,
        "Selective KOFIC production support. Current-year availability, award rate, expenditure thresholds "
        "and cap require confirmation from the current call and award decision.",
        "No automatic rebate or cash amount; competitive award subject to selection and allocation.",
        "Approved Korean eligible costs under the applicable call; current thresholds unconfirmed.",
        ["Published KOFIC material describes varying grant rates.",
         "Do not rely on historical KRW cap or minimum spend as current.",
         "Keep excluded from automated ranking/finance totals pending current-year written confirmation."],
        "No numerical KOFIC rebate or guaranteed award. Mention potential funding only as a separate, "
        "unconfirmed opportunity. The internal suspended status is not a claim that KOFIC has no programme.",
        status="suspended", qs_engine_type="COMPETITIVE_GRANT",
        calculation_verification_status="blocked", verification_status="current-call-unconfirmed",
        rate_gross=None, rate_net=None, net_rate_pct=None, rate_tier_json=None,
        rate="Conditional competitive grant; current call unconfirmed",
        rate_gross_display="Current call unconfirmed", rate_net_display="Current call unconfirmed",
        qualifying_spend_min=None, qualifying_spend_currency=None,
        rebate_cap_amount=None, rebate_cap_currency=None,
        cap="Current call unconfirmed", rebate_cap_display="Current call unconfirmed",
        legal_reference=_KR + "\n" + _KR_ALT,
        calculation_verification_note="Conflicting official publications; no current-year award criteria confirmed.",
    ),
}


def apply_review(conn):
    """Apply in a transaction; refuse missing or duplicate named records."""
    metadata = sa.MetaData()
    programmes = sa.Table("incentive_programs", metadata, autoload_with=conn)
    backup = sa.Table(_BACKUP, metadata, autoload_with=conn)
    for (territory, programme), patch in PATCHES.items():
        rows = conn.execute(sa.select(programmes).where(
            programmes.c.territory == territory, programmes.c.program == programme,
        )).mappings().all()
        if len(rows) != 1:
            raise RuntimeError(f"Expected one {territory}/{programme} record; got {len(rows)}")
        row = rows[0]
        values = dict(patch)
        if territory != "South Korea":
            values["last_verified_at"] = datetime(2027, 1, 1)
        before = {key: row[key] for key in values}
        conn.execute(backup.insert().values(id=row["id"], previous_values=json.dumps(before, default=str)))
        conn.execute(programmes.update().where(programmes.c.id == row["id"]).values(**values))


def restore_review(conn):
    metadata = sa.MetaData()
    programmes = sa.Table("incentive_programs", metadata, autoload_with=conn)
    backup = sa.Table(_BACKUP, metadata, autoload_with=conn)
    for row in conn.execute(sa.select(backup)).mappings():
        prior = json.loads(row["previous_values"])
        if prior.get("last_verified_at") is not None:
            prior["last_verified_at"] = datetime.fromisoformat(prior["last_verified_at"])
        conn.execute(programmes.update().where(programmes.c.id == row["id"]).values(**prior))


def upgrade():
    op.create_table(
        _BACKUP,
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("previous_values", sa.Text(), nullable=False),
    )
    apply_review(op.get_bind())


def downgrade():
    restore_review(op.get_bind())
    op.drop_table(_BACKUP)

"""COVID-19 ODA to health by DAC member: bilateral plus imputed multilateral, by year.

COVID-19 ODA is health spending (the Health sector of analysis_tools.sectors) that carries the
CRS keyword #COVID-19 or the COVID-19 control purpose code, in gross disbursements. Bilateral
spending is each member's own. Imputed multilateral spreads a member's core contribution to an
organisation by the share of the organisation's spending that was COVID-19 ODA over the three
years ending in the contribution's year, the window oda-data's imputation uses, so it falls more
slowly than the organisations' own COVID-19 spending.
"""

import duckdb
import oda_data as oda
import pandas as pd

# oda-data publishes no indicator that splits imputed spending by keyword, so the split is made
# here with its reviewed map from CRS reporters to channels and its share window.
from oda_data._methods.channels import NO_AGENCY, crosswalk
from oda_data._methods.imputation import (
    CORE_CONTRIBUTION,
    PERIOD_LENGTH,
    SHARE_CATEGORIES,
)

from src.data.analysis_tools.oda import (
    ProvenanceLog,
    open_context,
    run_query,
    scan_table,
    scanned_release,
)
from src.data.analysis_tools.sectors import BILATERAL_ODA, CRS_BASIS, sector_lookup
from src.data.config import DAC_COUNTRIES, DAC_COUNTRIES_NAME, logger
from src.data.topic_page.common import (
    CONSTANT_YEAR,
    LATEST_YEAR_DETAIL,
    to_usd_constant,
    with_dac_total,
)

CRS: str = "crs"
COVID_START_YEAR: int = 2020
YEARS: range = range(COVID_START_YEAR, LATEST_YEAR_DETAIL + 1)
HEALTH: str = "Health"
# CRS purpose code "COVID-19 control". All of it is COVID-19 ODA, tagged or not.
COVID_PURPOSE: int = 12264
COVID_KEYWORD: str = "#COVID-19"
# Bilateral ODA tagged COVID_KEYWORD.
TAGGED_ODA: str = "one.crs.covid_oda"
CORE_CONTRIBUTIONS: str = "oecd.multisystem.core_contributions"
DONOR_YEAR: list[str] = ["donor_code", "year"]


def health_purposes() -> list[int]:
    """The purpose codes of the Health sector, as the sectors view labels them."""
    sub_sectors, sectors = sector_lookup()
    return sorted(code for code, sub in sub_sectors.items() if sectors[sub] == HEALTH)


def bilateral_covid(ctx: oda.Context, provenance: ProvenanceLog) -> pd.DataFrame:
    """Read each DAC member's bilateral COVID-19 ODA to health, in current USD millions.

    The COVID-19 control purpose is read whole and every other health purpose by its tag, so
    a row with both counts once. Purposes are filtered here, by the code each row reports:
    oda-data's sectors= reads a heading such as 120 as every purpose under it.
    """
    by_indicator = {
        indicator: run_query(
            ctx,
            indicator,
            provenance=provenance,
            years=YEARS,
            providers=list(DAC_COUNTRIES),
            by=["provider", "sector", "year"],
            basis=CRS_BASIS,
        )
        for indicator in (BILATERAL_ODA, TAGGED_ODA)
    }
    control = by_indicator[BILATERAL_ODA].loc[
        lambda d: d["purpose_code"] == COVID_PURPOSE
    ]
    others = [code for code in health_purposes() if code != COVID_PURPOSE]
    tagged = by_indicator[TAGGED_ODA].loc[lambda d: d["purpose_code"].isin(others)]
    return pd.concat([control, tagged], ignore_index=True)[[*DONOR_YEAR, "value"]]


def channel_spending(crs_path: str, years: range) -> pd.DataFrame:
    """Read each multilateral channel's yearly spending and the COVID-19 health part of it.

    Counts the rows oda-data's imputation counts: ODA and other official flows a mapped
    multilateral reporter disbursed, less its own core contributions to others.

    Args:
        crs_path: Path of the CRS bulk parquet file.
        years: Years to read.

    Returns:
        channel_code, year, total and covid, in current USD millions.
    """
    with duckdb.connect() as con:
        con.register("crosswalk", crosswalk())
        return con.execute(
            """
            SELECT x.channel AS channel_code, CAST(c.year AS BIGINT) AS year,
                sum(coalesce(c.usd_disbursement, 0)) AS total,
                coalesce(sum(c.usd_disbursement) FILTER (
                    list_contains($health, c.purpose_code)
                    AND (c.purpose_code = $covid_purpose
                        OR contains(c.keywords, $keyword))
                ), 0) AS covid
            FROM read_parquet($path) c
            JOIN crosswalk x
                ON x.provider = c.donor_code
                AND x.agency = coalesce(CAST(c.agency_code AS BIGINT), $no_agency)
            WHERE x.status = 'mapped'
                AND list_contains($categories, c.category)
                AND c.bi_multi IS DISTINCT FROM $core
                AND c.year BETWEEN $first AND $last
            GROUP BY ALL
            """,
            {
                "path": crs_path,
                "health": health_purposes(),
                "covid_purpose": COVID_PURPOSE,
                "keyword": COVID_KEYWORD,
                "no_agency": NO_AGENCY,
                "categories": list(SHARE_CATEGORIES),
                "core": CORE_CONTRIBUTION,
                "first": min(years),
                "last": max(years),
            },
        ).df()


def covid_shares(spending: pd.DataFrame, years: range) -> pd.DataFrame:
    """The COVID-19 share of each channel's spending over the window ending in each year.

    Args:
        spending: From channel_spending, from PERIOD_LENGTH - 1 years before the first year.
        years: Years to give shares for.

    Returns:
        channel_code, year and share. A channel whose window holds no spending has no row.
    """
    windows = []
    for year in years:
        window = spending[spending["year"].between(year - PERIOD_LENGTH + 1, year)]
        totals = window.groupby("channel_code", as_index=False)[["total", "covid"]]
        windows.append(totals.sum().assign(year=year))
    shares = pd.concat(windows, ignore_index=True)
    shares = shares[shares["total"] > 0]
    return shares.assign(share=shares["covid"] / shares["total"])[
        ["channel_code", "year", "share"]
    ]


def imputed_covid(ctx: oda.Context, provenance: ProvenanceLog) -> pd.DataFrame:
    """Each DAC member's share of multilateral COVID-19 ODA to health, current USD millions.

    A channel with no spending of its own in the window counts as no COVID-19 ODA.
    """
    crs = scan_table(CRS)
    provenance.record_table(CRS, scanned_release(crs))
    first = COVID_START_YEAR - PERIOD_LENGTH + 1
    spending = channel_spending(str(crs.path), range(first, LATEST_YEAR_DETAIL + 1))

    core = run_query(
        ctx,
        CORE_CONTRIBUTIONS,
        provenance=provenance,
        years=YEARS,
        providers=list(DAC_COUNTRIES),
        by=["provider", "channel", "year"],
    )
    merged = core.merge(
        covid_shares(spending, YEARS),
        on=["channel_code", "year"],
        how="left",
        validate="m:1",
    )
    merged["value"] = merged["value"] * merged["share"].fillna(0)
    return merged[[*DONOR_YEAR, "value"]]


def covid_bi_multi_dac(ctx: oda.Context, provenance: ProvenanceLog) -> pd.DataFrame:
    """Read COVID-19 ODA to health per DAC member and year, plus the DAC countries total.

    Args:
        ctx: From open_context.
        provenance: Log to record every read and the conversion factors in.

    Returns:
        donor_name, year and value, in constant USD millions of CONSTANT_YEAR.
    """
    current = (
        pd.concat(
            [bilateral_covid(ctx, provenance), imputed_covid(ctx, provenance)],
            ignore_index=True,
        )
        .groupby(DONOR_YEAR, as_index=False)["value"]
        .sum()
    )
    constant = to_usd_constant(current, base_year=CONSTANT_YEAR, provenance=provenance)
    constant["donor_name"] = constant["donor_code"].map(DAC_COUNTRIES)
    return with_dac_total(constant, ["year"])[["donor_name", "year", "value"]]


def main() -> None:
    """Log the DAC countries' COVID-19 ODA per year; total_excl_donor publishes it."""
    with open_context() as ctx:
        data = covid_bi_multi_dac(ctx, ProvenanceLog())
    logger.info(
        "DAC countries COVID-19 ODA, constant %s USD million:\n%s",
        CONSTANT_YEAR,
        data.loc[data["donor_name"] == DAC_COUNTRIES_NAME].to_string(index=False),
    )


if __name__ == "__main__":
    main()

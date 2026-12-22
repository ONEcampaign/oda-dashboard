"""COVID-19 ODA to health by DAC member: bilateral plus imputed multilateral, by year.

COVID-19 ODA is health spending (the Health sector of analysis_tools.sectors) that carries the
CRS keyword #COVID-19 or the COVID-19 control purpose code. Bilateral spending is each member's
own, in grant equivalents, the basis of the Total ODA it is taken from. Imputed multilateral
spreads a member's core contributions as oda-data's imputation does, by what the organisation
spent over the three years ending in the contribution's year, so it falls more slowly than the
organisations' own COVID-19 spending.

The Global Fund's COVID-19 spending is what its annual financial reports give, because its CRS
rows cannot be used: it tagged US$20.5 billion of grants from 2020 to 2024, most of its HIV,
tuberculosis and malaria spending, and none in 2025.
"""

import duckdb
import oda_data as oda
import pandas as pd
import pyarrow as pa

# oda-data publishes no indicator that splits imputed spending by keyword, so the split is made
# here with its reviewed map from CRS reporters to channels and its own allocation steps.
from oda_data._methods.channels import NO_AGENCY, crosswalk, proxies
from oda_data._methods.imputation import (
    CORE_CONTRIBUTION,
    MAX_SHARE_AGE,
    PERIOD_LENGTH,
    SHARE_CATEGORIES,
    allocate,
    channel_shares,
)
from oda_data._names import load_json

from src.data.analysis_tools.oda import (
    ProvenanceLog,
    open_context,
    run_query,
    scan_table,
    scanned_release,
)
from src.data.analysis_tools.sectors import BILATERAL_ODA, sector_lookup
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
GRANT_EQUIVALENT: str = "grant_equivalent"
# The Global Fund's grant disbursements to its COVID-19 Response Mechanism (C19RM), USD millions,
# from the "Grant disbursements" paragraph of its Annual Financial Report for each year, such as
# https://archive.theglobalfund.org/media/5zljwg54/archive_2025-annual-financial_report_en.pdf
# It cannot separate 2020's from its other grants, so 2020 counts none.
GLOBAL_FUND_CHANNEL: int = 47045
GLOBAL_FUND_COVID: dict[int, float] = {
    2020: 0.0,
    2021: 592.0,
    2022: 1_162.0,
    2023: 838.0,
    2024: 780.0,
    2025: 567.0,
}
# The sector given to spending that is not COVID-19 ODA to health.
OTHER: int = 0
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
            basis=GRANT_EQUIVALENT,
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
    """Read what each multilateral channel spent on COVID-19 health ODA and on all else.

    Counts the rows oda-data's imputation counts: ODA and other official flows a multilateral
    reporter disbursed, less its own core contributions to others.

    Args:
        crs_path: Path of the CRS bulk parquet file.
        years: Years to read.

    Returns:
        channel, year, sector (COVID_PURPOSE or OTHER) and value, in current USD millions.

    Raises:
        ValueError: If a multilateral reporter with spending is missing from the crosswalk.
    """
    with duckdb.connect() as con:
        con.register("crosswalk", crosswalk())
        spending = con.execute(
            """
            SELECT c.donor_code, c.agency_code, x.channel, x.status,
                CAST(c.year AS BIGINT) AS year,
                CASE WHEN list_contains($health, c.purpose_code)
                    AND (c.purpose_code = $covid_purpose
                        OR coalesce(contains(c.keywords, $keyword), false))
                    THEN $covid_purpose ELSE $other END AS sector,
                sum(coalesce(c.usd_disbursement, 0)) AS value
            FROM read_parquet($path) c
            LEFT JOIN crosswalk x
                ON x.provider = c.donor_code
                AND x.agency = coalesce(CAST(c.agency_code AS BIGINT), $no_agency)
            WHERE list_contains($multilaterals, c.donor_code)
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
                "other": OTHER,
                "no_agency": NO_AGENCY,
                "multilaterals": [
                    int(code)
                    for code in load_json("provider_groupings.json")["multilateral"]
                ],
                "categories": list(SHARE_CATEGORIES),
                "core": CORE_CONTRIBUTION,
                "first": min(years),
                "last": max(years),
            },
        ).df()

    unmapped = spending[spending["status"].isna() & (spending["value"] != 0)]
    if not unmapped.empty:
        pairs = unmapped[["donor_code", "agency_code"]].drop_duplicates()
        raise ValueError(
            "Multilateral CRS reporters missing from oda-data's crosswalk:\n"
            f"{pairs.to_string(index=False)}"
        )
    return (
        spending[spending["status"] == "mapped"]
        .astype({"channel": "int64", "sector": "int64"})
        .groupby(["channel", "year", "sector"], as_index=False)["value"]
        .sum()
    )


def with_reported_global_fund(spending: pd.DataFrame) -> pd.DataFrame:
    """Replace the Global Fund's tagged spending with its reported COVID-19 spending.

    Its total for each year stays as the CRS has it.

    Raises:
        ValueError: If a year from COVID_START_YEAR has no figure in GLOBAL_FUND_COVID.
    """
    is_fund = (spending["channel"] == GLOBAL_FUND_CHANNEL) & (
        spending["year"] >= COVID_START_YEAR
    )
    totals = spending[is_fund].groupby("year")["value"].sum()
    missing = sorted(set(totals.index) - set(GLOBAL_FUND_COVID))
    if missing:
        raise ValueError(
            f"GLOBAL_FUND_COVID has no figure for {missing}. Add the C19RM grant "
            "disbursements from the Global Fund's annual financial report."
        )
    reported = totals.index.map(GLOBAL_FUND_COVID).to_numpy()
    parts = [
        pd.DataFrame(
            {
                "channel": GLOBAL_FUND_CHANNEL,
                "year": totals.index,
                "sector": sector,
                "value": value,
            }
        )
        for sector, value in (
            (COVID_PURPOSE, reported),
            (OTHER, totals.to_numpy() - reported),
        )
    ]
    return pd.concat([spending[~is_fund], *parts], ignore_index=True)


def allocate_covid(core: pd.DataFrame, spending: pd.DataFrame) -> pd.DataFrame:
    """Give each core contribution its channel's COVID-19 share, as oda-data allocates it.

    oda-data's steps supply the share window, the older window a channel falls back to, and
    the parent fund whose shares a channel with no spending of its own borrows.

    Args:
        core: donor_code, channel_code, year and value.
        spending: From with_reported_global_fund.

    Returns:
        donor_code, year and value, the COVID-19 part of the contributions.
    """
    contributions = pa.table(
        {
            "year": pa.array(core["year"], pa.int64()),
            "provider": pa.array(core["donor_code"], pa.int64()),
            "channel": pa.array(core["channel_code"], pa.int64()),
            "value": pa.array(core["value"], pa.float64()),
        }
    )
    spent = pa.table(
        {
            "channel": pa.array(spending["channel"], pa.int64()),
            "sector": pa.array(spending["sector"], pa.int64()),
            "recipient": pa.nulls(len(spending), pa.int64()),
            "year": pa.array(spending["year"], pa.int64()),
            "value": pa.array(spending["value"], pa.float64()),
        }
    )
    parents = proxies()["proxy_channel"].drop_null().to_pylist()
    with duckdb.connect() as con:
        shares = channel_shares(
            con,
            spent,
            years=sorted({int(year) for year in core["year"]}),
            wanted=sorted({*contributions["channel"].to_pylist(), *parents}),
        )
        rows = allocate(con, contributions, shares).to_pandas()
    covid = rows[rows["sector"] == COVID_PURPOSE]
    return covid.rename(columns={"provider": "donor_code"})[[*DONOR_YEAR, "value"]]


def imputed_covid(ctx: oda.Context, provenance: ProvenanceLog) -> pd.DataFrame:
    """Each DAC member's share of multilateral COVID-19 ODA to health, current USD millions."""
    crs = scan_table(CRS)
    provenance.record_table(CRS, scanned_release(crs))
    first = COVID_START_YEAR - (PERIOD_LENGTH - 1 + MAX_SHARE_AGE)
    spending = channel_spending(str(crs.path), range(first, LATEST_YEAR_DETAIL + 1))
    core = run_query(
        ctx,
        CORE_CONTRIBUTIONS,
        provenance=provenance,
        years=YEARS,
        providers=list(DAC_COUNTRIES),
        by=["provider", "channel", "year"],
    )
    return allocate_covid(core, with_reported_global_fund(spending))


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

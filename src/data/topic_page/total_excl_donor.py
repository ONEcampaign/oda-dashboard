"""Total ODA split into COVID-19, in-donor refugee costs, Ukraine and the rest (oda_covid.csv).

Total ODA is the financing view's (DAC1 headline basis) and in-donor refugee costs its
"Refugees in donor countries" (DAC1 line 1820, net flows), both converted per member and
summed for DAC countries. The COVID-19 series is the static input covid.py reads.

Also writes aid_to_ukraine_comparison.csv and the article's key numbers on Ukraine and on ODA
without COVID-19, refugees and Ukraine.
"""

import oda_data as oda
import pandas as pd

from src.data.analysis_tools.oda import ProvenanceLog, open_context, run_query
from src.data.config import DAC_COUNTRIES, DAC_COUNTRIES_NAME, PATHS, logger
from src.data.topic_page.common import (
    AMOUNT_DECIMALS,
    CONSTANT_YEAR,
    KEY_NUMBERS_FILE,
    LATEST_YEAR_AGG,
    LATEST_YEAR_DETAIL,
    ODA_COVID_START_YEAR,
    PRE_COVID_YEAR,
    PRE_INVASION_YEAR,
    SHORT_START_YEAR,
    describe_change,
    read_total_oda,
    to_usd_constant,
    update_key_number,
    with_dac_total,
)
from src.data.topic_page.covid import covid_bi_multi_dac
from src.data.topic_page.ukraine import (
    dac_to_ukraine_total,
    write_ukraine_comparison,
)

# DAC1 line for in-donor refugee costs, read in net flows as the financing view reads it.
IDRC_LINE: int = 1820
NET: str = "net_disbursement"
YEARS: range = range(SHORT_START_YEAR, LATEST_YEAR_AGG + 1)

TOTAL_ODA: str = "Total ODA"
IDRC: str = "IDRC"
UKRAINE: str = "ODA to Ukraine"
OTHER_ODA: str = "Other ODA"
COVID_ODA: str = "COVID ODA"
OUTPUT_COLUMNS: list[str] = [
    "Year",
    "Donor",
    COVID_ODA,
    IDRC,
    UKRAINE,
    OTHER_ODA,
    TOTAL_ODA,
]


def read_total_and_idrc(ctx: oda.Context, provenance: ProvenanceLog) -> pd.DataFrame:
    """Read Total ODA and in-donor refugee costs per DAC member, plus the DAC total.

    Args:
        ctx: From open_context.
        provenance: Log to record every read and the conversion factors in.

    Returns:
        One row per donor_name and year, with TOTAL_ODA and IDRC columns in constant USD
        millions of CONSTANT_YEAR. IDRC is 0 where a donor reports none.

    Raises:
        ValueError: If a donor-year has in-donor refugee costs but no Total ODA.
    """
    providers = list(DAC_COUNTRIES)
    total = read_total_oda(ctx, years=YEARS, providers=providers, provenance=provenance)
    idrc = run_query(
        ctx,
        "oecd.dac1.lines",
        provenance=provenance,
        lines=[IDRC_LINE],
        years=YEARS,
        providers=providers,
        basis=NET,
        by=["provider", "year", "line"],
    )
    keys = ["donor_code", "year", "value"]
    total = to_usd_constant(
        with_dac_total(total[keys], ["year"]),
        base_year=CONSTANT_YEAR,
        provenance=provenance,
    )
    idrc = with_dac_total(
        to_usd_constant(idrc[keys], base_year=CONSTANT_YEAR, provenance=provenance),
        ["year"],
    )
    constant = pd.concat(
        [total.assign(indicator=TOTAL_ODA), idrc.assign(indicator=IDRC)],
        ignore_index=True,
    )
    wide = (
        constant.assign(
            donor_name=constant["donor_name"].fillna(
                constant["donor_code"].map(DAC_COUNTRIES)
            )
        )
        .pivot(index=["donor_name", "year"], columns="indicator", values="value")
        .reset_index()
        .rename_axis(None, axis=1)
    )
    return check_total_oda_present(wide).fillna({IDRC: 0})


def check_total_oda_present(wide: pd.DataFrame) -> pd.DataFrame:
    """Return wide unchanged if every donor-year has Total ODA.

    Raises:
        ValueError: If any TOTAL_ODA value is missing, naming the donor-years.
    """
    missing = wide.loc[wide[TOTAL_ODA].isna(), ["donor_name", "year"]]
    if not missing.empty:
        raise ValueError(
            f"Total ODA missing for {len(missing)} donor-years:\n"
            f"{missing.to_string(index=False)}"
        )
    return wide


def add_covid_oda(df: pd.DataFrame, covid: pd.DataFrame) -> pd.DataFrame:
    """Add the COVID_ODA column from the static series, missing where it holds no figure.

    COVID-19 ODA is 0 before the series' first year, when there was none. From then on a
    donor-year the series leaves out (a member that never reported it, or a year after the
    series ends) stays missing, so the chart shows a gap.

    Args:
        df: Frame with donor_name and year.
        covid: From covid_bi_multi_dac: donor_name, year and value.

    Returns:
        df with COVID_ODA added.
    """
    data = df.merge(
        covid[["donor_name", "year", "value"]].rename(columns={"value": COVID_ODA}),
        how="left",
        on=["donor_name", "year"],
        validate="1:1",
    )
    before_covid = data["year"] < covid["year"].min()
    data.loc[before_covid, COVID_ODA] = data.loc[before_covid, COVID_ODA].fillna(0)
    return data


def _key_numbers(dac: pd.DataFrame) -> dict[str, str]:
    """The article's figures on aid to Ukraine and on ODA without COVID-19, IDRC and Ukraine.

    All are for LATEST_YEAR_DETAIL, the last year with ODA to Ukraine.

    Args:
        dac: The DAC countries rows of oda_covid, indexed by Year, before a
            preliminary year's Other ODA moves to Preliminary.

    Raises:
        ValueError: If ODA to Ukraine does not end in LATEST_YEAR_DETAIL.
    """
    year = dac[UKRAINE].last_valid_index()
    if year != LATEST_YEAR_DETAIL:
        raise ValueError(
            f"ODA to Ukraine ends in {year}, expected {LATEST_YEAR_DETAIL}"
        )
    other = describe_change(
        dac.at[year, OTHER_ODA] / dac.at[PRE_COVID_YEAR, OTHER_ODA] - 1
    )
    total = describe_change(
        dac.at[year, TOTAL_ODA] / dac.at[PRE_COVID_YEAR, TOTAL_ODA] - 1
    )
    return {
        "ukraine_share_of_total_oda": f"{dac.at[year, UKRAINE] / dac.at[year, TOTAL_ODA]:.1%}",
        "ukraine_times_pre_invasion": f"{dac.at[year, UKRAINE] / dac.at[PRE_INVASION_YEAR, UKRAINE]:.0f} times",
        "pre_invasion_year": str(PRE_INVASION_YEAR),
        "pre_covid_year": str(PRE_COVID_YEAR),
        "other_oda_change_abs": other["abs"],
        "other_oda_change_verb": other["verb"],
        "total_oda_change_since_pre_covid_abs": total["abs"],
        "total_oda_change_since_pre_covid_noun": total["noun"],
    }


def total_oda_excluding_covid_ukraine_idrc(
    ctx: oda.Context, provenance: ProvenanceLog
) -> None:
    """Write oda_covid.csv: Total ODA and its parts per DAC member and year, DAC first.

    A year after LATEST_YEAR_DETAIL has no ODA to Ukraine, so its "Other ODA" is preliminary
    and moves to the Preliminary column. Other ODA takes away COVID-19 ODA only where the
    static series has it (add_covid_oda), so a missing COVID figure leaves it equal to Total
    ODA less IDRC and Ukraine.

    For DAC countries, Total ODA takes the OECD's factor for the DAC total and the parts taken
    away are sums of converted members. Other ODA is the remainder, so the parts add up to the
    published total and Other ODA can differ slightly from the sum of its members'.

    Args:
        ctx: From open_context.
        provenance: Log to record every read and the conversion factors in.
    """
    ukraine = dac_to_ukraine_total(ctx, provenance)
    write_ukraine_comparison(ukraine)
    ukraine = ukraine.rename(columns={"value": UKRAINE})

    full_data = (
        read_total_and_idrc(ctx, provenance)
        .merge(ukraine, how="left", on=["donor_name", "year"], validate="1:1")
        .pipe(add_covid_oda, covid_bi_multi_dac())
        .rename(columns={"donor_name": "Donor", "year": "Year"})
    )

    full_data[OTHER_ODA] = round(
        full_data[TOTAL_ODA]
        - full_data[COVID_ODA].fillna(0)
        - full_data[IDRC]
        - full_data[UKRAINE].fillna(0),
        1,
    )
    full_data = full_data[OUTPUT_COLUMNS].round(
        {
            TOTAL_ODA: AMOUNT_DECIMALS,
            IDRC: AMOUNT_DECIMALS,
            UKRAINE: AMOUNT_DECIMALS,
        }
    )

    is_dac = full_data["Donor"] == DAC_COUNTRIES_NAME
    update_key_number(
        PATHS.TOPIC_PAGE / KEY_NUMBERS_FILE,
        _key_numbers(full_data[is_dac].set_index("Year")),
    )

    is_preliminary = full_data["Year"] > LATEST_YEAR_DETAIL
    full_data["Preliminary"] = full_data[OTHER_ODA].where(is_preliminary)
    full_data.loc[is_preliminary, OTHER_ODA] = None

    full_data = pd.concat([full_data[is_dac], full_data[~is_dac]], ignore_index=True)

    full_data.loc[full_data["Year"] >= ODA_COVID_START_YEAR].to_csv(
        PATHS.TOPIC_PAGE / "oda_covid.csv", index=False
    )
    logger.info("Saved chart oda_covid.csv")


def main() -> None:
    """Write oda_covid.csv."""
    with open_context() as ctx:
        total_oda_excluding_covid_ukraine_idrc(ctx, ProvenanceLog())


if __name__ == "__main__":
    main()

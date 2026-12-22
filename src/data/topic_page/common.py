"""Shared constants, reads and formatting for the topic page scripts.

The topic page publishes figures the dashboard views also publish, so it reads them the same
way: DAC1 Total ODA on the headline basis per member, converted per donor with the views'
factor table. The DAC countries total is the sum of its members; its Total ODA is converted with
the OECD's factor for the DAC total.
"""

import json
import math
from collections.abc import Iterable
from pathlib import Path

import oda_data as oda
import pandas as pd

from src.data.analysis_tools.oda import ProvenanceLog, run_query
from src.data.analysis_tools.transformations import (
    add_currencies_and_prices,
    add_group_gni,
    build_gni_matched_group_totals,
    get_group_total,
    get_member_gni,
)
from src.data.config import (
    DAC_COUNTRIES,
    DAC_COUNTRIES_CODE,
    DAC_COUNTRIES_NAME,
    IMPUTED_MULTILATERAL_START_YEAR,
    logger,
)

LONG_START_YEAR: int = 2000
# Sector totals include imputed multilateral spending, which needs three years of MultiSystem
# data (t-2 to t), so they start two years after the MultiSystem's 2011; see
# IMPUTED_MULTILATERAL_START_YEAR in src/data/config.py.
SECTORS_START_YEAR: int = IMPUTED_MULTILATERAL_START_YEAR
# The latest year of each OECD source: DAC1 totals; DAC2A recipients (Africa, regions and income
# groups); and the CRS and MultiSystem (sectors and Ukraine), which the OECD can publish last.
LATEST_YEAR_AGG: int = 2025
LATEST_YEAR_RECIPIENTS: int = 2025
LATEST_YEAR_DETAIL: int = 2025
# Every constant price on the topic page is in USD of the latest aggregate year.
CONSTANT_YEAR: int = LATEST_YEAR_AGG

# Years plotted by the article charts whose files are cut to a window, ending at their latest year.
CHART_WINDOW_YEARS: int = 10
# First year of the ODA article's mini charts: Africa, which runs to LATEST_YEAR_RECIPIENTS, and
# health and humanitarian, which run to LATEST_YEAR_DETAIL.
AFRICA_CHART_START_YEAR: int = LATEST_YEAR_RECIPIENTS - CHART_WINDOW_YEARS + 1
MINI_CHART_START_YEAR: int = LATEST_YEAR_DETAIL - CHART_WINDOW_YEARS + 1
# First year of oda_covid.csv, the article's COVID, refugees and Ukraine chart, which runs to
# LATEST_YEAR_AGG.
ODA_COVID_START_YEAR: int = LATEST_YEAR_AGG - CHART_WINDOW_YEARS + 1
# The article compares ODA without COVID-19, refugees and Ukraine with this pre-COVID year.
PRE_COVID_YEAR: int = 2019
# The last full year before Russia's invasion. The Ukraine comparison chart starts here.
PRE_INVASION_YEAR: int = 2021
# First year read for oda_covid.csv and the Ukraine series. It is the chart's window, widened
# back to the key numbers' comparison years once the window moves past them.
SHORT_START_YEAR: int = min(ODA_COVID_START_YEAR, PRE_COVID_YEAR, PRE_INVASION_YEAR)

BILLION: float = 1e9
# Decimal places of the USD million amounts the chart CSVs publish unformatted.
AMOUNT_DECIMALS: int = 6
# The UN target for ODA as a share of GNI.
ODA_GNI_TARGET: float = 0.007

TOTAL_ODA_INDICATOR: str = "oecd.dac1.total_oda"
DONOR_KEYS: list[str] = ["donor_name", "year"]

# The key numbers the ODA article reads as {{oda_topic.<key>}} tokens.
KEY_NUMBERS_FILE: str = "oda_key_numbers.json"
# Every key the scripts write to KEY_NUMBERS_FILE. Any other key is dropped as retired.
KEY_NUMBER_KEYS: frozenset[str] = frozenset(
    {
        # overview.py, aggregates (LATEST_YEAR_AGG)
        "latest_year",
        "previous_year",
        "total_oda",
        "total_oda_change",
        "total_oda_change_abs",
        "total_oda_change_verb",
        "total_oda_change_noun",
        "oda_gni",
        "oda_gni_distance",
        # overview.py, recipients (LATEST_YEAR_RECIPIENTS)
        "latest_year_recipients",
        "aid_to_africa",
        "aid_to_africa_share",
        "aid_to_incomes",
        # overview.py, sectors (LATEST_YEAR_DETAIL)
        "latest_year_detail",
        "aid_to_health",
        "aid_to_health_share",
        "aid_to_humanitarian",
        "aid_to_humanitarian_share",
        # total_excl_donor.py
        "ukraine_share_of_total_oda",
        "ukraine_times_pre_invasion",
        "pre_invasion_year",
        "pre_covid_year",
        "other_oda_change_abs",
        "other_oda_change_verb",
        "total_oda_change_since_pre_covid_abs",
        "total_oda_change_since_pre_covid_noun",
        # run_all.py
        "last_data_update",
    }
)


def _format(series: pd.Series, template: str) -> pd.Series:
    """Format a numeric series as strings with a str.format template.

    Raises:
        ValueError: If the series is not numeric.
    """
    if not pd.api.types.is_numeric_dtype(series):
        raise ValueError(f"Expected a numeric series, got {series.dtype}")
    return series.map(template.format)


def format_percentage(series: pd.Series, decimals: int = 1) -> pd.Series:
    """Format shares where 1 means 100%, e.g. 0.1234 -> "12.3%"."""
    return _format(series, f"{{:,.{decimals}%}}")


def format_billions(series: pd.Series, decimals: int = 1) -> pd.Series:
    """Format absolute values in billions with thousands separators, e.g. 1.5e9 -> "1.5"."""
    return _format(series / BILLION, f"{{:,.{decimals}f}}")


def describe_change(change: float, decimals: int = 1) -> dict[str, str]:
    """Words for a relative change, for text such as "aid decreased by 2.7%".

    Args:
        change: Relative change, e.g. -0.027 for a 2.7% fall.
        decimals: Decimal places of the percentage.

    Returns:
        "abs": the size without a sign, e.g. "2.7%"; "verb": "increased" or "decreased";
        "noun": "increase" or "decrease". A change that rounds to zero is an increase.

    Raises:
        ValueError: If change is not a finite number.
    """
    if not math.isfinite(change):
        raise ValueError(f"Cannot describe a change of {change}")
    fell = round(change, decimals + 2) < 0
    return {
        "abs": f"{abs(change):,.{decimals}%}",
        "verb": "decreased" if fell else "increased",
        "noun": "decrease" if fell else "increase",
    }


def add_change(
    df: pd.DataFrame, grouper: list | str | None = None, as_formatted_str: bool = False
) -> pd.DataFrame:
    """Add the change in value from the previous row of each group, as pct_change.

    Args:
        df: Frame sorted by year within each group, with a value column.
        grouper: Columns identifying a series. Defaults to donor_code and indicator.
        as_formatted_str: Format the change as "12.3%", empty for the first year.

    Returns:
        The frame with pct_change added.
    """
    if grouper is None:
        grouper = ["donor_code", "indicator"]

    df["pct_change"] = df.groupby(grouper)["value"].pct_change()

    if not as_formatted_str:
        return df

    df["pct_change"] = format_percentage(df["pct_change"], decimals=1).replace(
        "nan%", ""
    )

    return df


def update_key_number(path: Path, new_dict: dict) -> None:
    """Merge new_dict into the key numbers JSON at path, creating the file if needed.

    Keys outside KEY_NUMBER_KEYS are retired and dropped from the file, so the article
    reads no stale figure.

    Raises:
        ValueError: If new_dict holds a key missing from KEY_NUMBER_KEYS.
    """
    undeclared = sorted(set(new_dict) - KEY_NUMBER_KEYS)
    if undeclared:
        raise ValueError(f"Key numbers missing from KEY_NUMBER_KEYS: {undeclared}")
    data = json.loads(path.read_text()) if path.exists() else {}
    data.update(new_dict)
    retired = sorted(set(data) - KEY_NUMBER_KEYS)
    if retired:
        logger.warning("Dropping retired key numbers from %s: %s", path.name, retired)
    kept = {key: value for key, value in data.items() if key in KEY_NUMBER_KEYS}
    path.write_text(json.dumps(kept, indent=4))


def df_to_key_number(
    df: pd.DataFrame,
    indicator_name: str,
    id_column: str,
    value_columns: str | list[str],
) -> dict:
    """Turn rows into {indicator_name: {id: {column: value as str}}} for the key numbers."""
    if isinstance(value_columns, str):
        value_columns = [value_columns]

    return {
        indicator_name: df.set_index(id_column)[value_columns]
        .astype(str)
        .to_dict(orient="index")
    }


def sort_dac_first(df: pd.DataFrame) -> pd.DataFrame:
    """Move the DAC countries rows to the top, keeping the order within each part."""
    is_dac = df["name"] == DAC_COUNTRIES_NAME
    return pd.concat([df[is_dac], df[~is_dac]], ignore_index=True)


def read_total_oda(
    ctx: oda.Context,
    *,
    years: Iterable[int],
    providers: Iterable[int],
    provenance: ProvenanceLog,
) -> pd.DataFrame:
    """Read each provider's Total ODA on the headline basis, as the financing view does.

    Net flows before 2018, grant equivalents from then on.

    Args:
        ctx: From open_context.
        years: Years to read.
        providers: Donor codes to read.
        provenance: Log to record the DAC1 release in.

    Returns:
        donor_code, donor_name, year and value, in current USD millions.
    """
    return run_query(
        ctx,
        TOTAL_ODA_INDICATOR,
        provenance=provenance,
        years=list(years),
        providers=list(providers),
    )[["donor_code", "donor_name", "year", "value"]]


def to_usd_constant(
    df: pd.DataFrame, *, base_year: int, provenance: ProvenanceLog
) -> pd.DataFrame:
    """Convert each donor's, or the DAC total's, current USD values to USD of base_year.

    Uses the views' per donor-year factors, so the topic page and the views agree.

    Args:
        df: Long frame in current USD millions, with donor_code, year and value.
        base_year: Base year of the constant prices.
        provenance: Log to record the DAC1 release of the factors in.

    Returns:
        The same rows, with value in constant USD millions.
    """
    converted = add_currencies_and_prices(
        df, base_year=base_year, provenance=provenance
    )
    constant = converted.loc[
        (converted["currency"] == "USD") & (converted["price"] == "constant")
    ]
    if len(constant) != len(df):
        raise ValueError("The constant USD conversion changed the number of rows")
    return constant.drop(columns=["currency", "price"]).reset_index(drop=True)


def with_dac_total(df: pd.DataFrame, group_cols: list[str]) -> pd.DataFrame:
    """Append the DAC countries total, the sum of its members, under the OECD's code for it.

    For Total ODA, append it before to_usd_constant: the total then takes the OECD's factor
    for the DAC total, as in the financing view. For anything else, append it after, so it is
    the sum of its converted members. transformations.with_oecd_total_oda_indexes says why.

    Args:
        df: Long frame of individual donors with donor_code and value.
        group_cols: Columns identifying everything except the donor.

    Returns:
        df with the DAC countries rows appended, with DAC_COUNTRIES_CODE as donor_code.
    """
    total = get_group_total(
        df, DAC_COUNTRIES, group_cols=group_cols, group_name=DAC_COUNTRIES_NAME
    )
    return pd.concat(
        [df, total.assign(donor_code=DAC_COUNTRIES_CODE)], ignore_index=True
    )


def oda_gni_table(
    ctx: oda.Context,
    *,
    years: range,
    providers: Iterable[int],
    base_year: int,
    provenance: ProvenanceLog,
) -> pd.DataFrame:
    """Total ODA and its share of GNI per donor and year, plus the DAC countries total.

    ODA/GNI follows the financing view: a member's ODA over its GNI in current USD, and for
    DAC countries the ODA of the members reporting GNI that year over their summed GNI.
    Donors with no GNI of their own (EU Institutions) get no ratio.

    Args:
        ctx: From open_context.
        years: Contiguous years to read.
        providers: Donor codes to read.
        base_year: Base year of oda_constant.
        provenance: Log to record every read in.

    Returns:
        donor_name, year, oda_current, oda_constant (USD millions), oda_gni (a fraction)
        and gap_current, how far the ODA in that ratio falls short of ODA_GNI_TARGET of GNI
        (current USD millions, negative when above it).
    """
    current = read_total_oda(
        ctx, years=years, providers=providers, provenance=provenance
    )
    with_total = with_dac_total(current, ["year"])
    constant = to_usd_constant(with_total, base_year=base_year, provenance=provenance)
    table = with_total.rename(columns={"value": "oda_current"})[
        [*DONOR_KEYS, "oda_current"]
    ].merge(
        constant.rename(columns={"value": "oda_constant"})[
            [*DONOR_KEYS, "oda_constant"]
        ],
        on=DONOR_KEYS,
        how="left",
        validate="1:1",
    )

    member_gni = get_member_gni(ctx, years[0], years[-1], provenance=provenance)
    table = table.merge(
        add_group_gni(member_gni), on=DONOR_KEYS, how="left", validate="1:1"
    ).merge(
        build_gni_matched_group_totals(current, member_gni, ["year"]),
        on=DONOR_KEYS,
        how="left",
        validate="1:1",
    )
    numerator = table["gni_matched_value"].fillna(table["oda_current"])
    # Unrounded, unlike safe_share: oda_gni_single_year_ts publishes 5 dp of a percent.
    table["oda_gni"] = numerator / table["gni"].where(table["gni"] != 0)
    table["gap_current"] = table["gni"] * ODA_GNI_TARGET - numerator
    return table.drop(columns=["gni", "gni_matched_value"])

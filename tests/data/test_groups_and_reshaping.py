"""Tests for donor groups, the long-to-wide pivot and indicator naming."""

import pandas as pd
import pytest

from src.data.analysis_tools import transformations
from src.data.analysis_tools.naming import map_config_values
from src.data.analysis_tools.transformations import (
    add_currencies_and_prices,
    build_donor_group_totals,
    drop_empty_series,
    drop_empty_values,
    widen_currency_price,
    with_oecd_total_oda_indexes,
)
from src.data.config import (
    DAC_COUNTRIES,
    DAC_COUNTRIES_CODE,
    DONOR_GROUPS,
    EU_INSTITUTIONS,
    NON_DAC_COUNTRIES,
    OECD_INDEXED_GROUPS,
)

US, SAUDI_ARABIA, EU_INSTITUTIONS_CODE = 302, 566, 918


def test_all_bilateral_donors_is_dac_plus_non_dac_without_eu_institutions():
    assert US in DAC_COUNTRIES and SAUDI_ARABIA in NON_DAC_COUNTRIES
    assert EU_INSTITUTIONS_CODE in EU_INSTITUTIONS
    df = pd.DataFrame(
        {
            "year": [2020] * 3,
            "donor_code": [US, SAUDI_ARABIA, EU_INSTITUTIONS_CODE],
            "value": [10.0, 2.0, 5.0],
        }
    )
    totals = build_donor_group_totals(df, ["year"])
    assert set(totals) == set(DONOR_GROUPS)
    value = {name: frame["value"].sum() for name, frame in totals.items()}
    assert value["All bilateral donors"] == 12.0
    assert (
        value["All bilateral donors"]
        == value["DAC countries"] + value["Non-DAC countries"]
    )


def test_only_total_oda_takes_the_oecd_group_indexes(monkeypatch: pytest.MonkeyPatch):
    germany = 5
    g7_code = OECD_INDEXED_GROUPS["G7 countries"]
    # Constant USD factors; each group's differs from what its members' would imply.
    factor = {
        US: 1.0,
        germany: 2.0,
        SAUDI_ARABIA: 3.0,
        DAC_COUNTRIES_CODE: 1.25,
        g7_code: 1.5,
    }

    def factors(*, entities, years, **_) -> pd.DataFrame:
        return pd.DataFrame(
            [
                (code, year, "USD", "constant", factor[code])
                for code in set(entities)
                for year in set(years)
            ],
            columns=["donor_code", "year", "currency", "price", "factor"],
        )

    monkeypatch.setattr(transformations, "conversion_factors", factors)
    donors = pd.DataFrame(
        {
            "year": [2020] * 3,
            "donor_code": [US, germany, SAUDI_ARABIA],
            "value": [10.0, 20.0, 1.0],
        }
    )
    converted = add_currencies_and_prices(
        pd.concat(
            [
                donors.assign(indicator_name=name)
                for name in ("Total ODA", "Debt relief")
            ]
        ),
        base_year=2021,
    )
    group_cols = ["year", "indicator_name", "currency", "price"]
    totals = with_oecd_total_oda_indexes(
        build_donor_group_totals(converted, group_cols), group_cols, base_year=2021
    )

    def value(group: str, indicator: str, price: str) -> float:
        frame = totals[group]
        rows = (frame["indicator_name"] == indicator) & (frame["price"] == price)
        return frame.loc[rows, "value"].item()

    member_sum = 10.0 * 1.0 + 20.0 * 2.0
    assert value("DAC countries", "Total ODA", "current") == 30.0
    assert value("DAC countries", "Total ODA", "constant") == 30.0 * 1.25
    assert value("DAC countries", "Debt relief", "constant") == member_sum
    assert value("All bilateral donors", "Total ODA", "current") == 31.0
    assert value("All bilateral donors", "Total ODA", "constant") == 30.0 * 1.25 + 3.0
    assert value("All bilateral donors", "Debt relief", "constant") == member_sum + 3.0
    assert value("G7 countries", "Total ODA", "constant") == 30.0 * 1.5
    assert value("G7 countries", "Debt relief", "constant") == member_sum
    # Germany is the only EU member here, and the EU27 has no index of its own.
    assert value("EU27 countries", "Total ODA", "constant") == 20.0 * 2.0


def long_frame() -> pd.DataFrame:
    """Two currency-price rows for one donor-year."""
    return pd.DataFrame(
        {
            "year": [2020, 2020],
            "donor_name": ["US", "US"],
            "currency": ["USD", "EUR"],
            "price": ["current", "current"],
            "value": [1.0, 0.9],
        }
    )


def test_widen_pivots_currency_and_price_into_columns():
    wide = widen_currency_price(long_frame(), index_cols=("year", "donor_name"))
    assert list(wide.columns) == [
        "year",
        "donor_name",
        "value_eur_current",
        "value_usd_current",
    ]


def test_widen_raises_on_a_duplicate_key():
    df = pd.concat([long_frame(), long_frame().head(1)], ignore_index=True)
    with pytest.raises(ValueError, match="share a key"):
        widen_currency_price(df, index_cols=("year", "donor_name"))


def test_drop_empty_values_drops_missing_and_zero_only():
    df = pd.DataFrame({"value": [1.0, 0.0, None, -2.0]})
    assert drop_empty_values(df, "test")["value"].tolist() == [1.0, -2.0]


def test_map_config_values_raises_on_an_unknown_code():
    codes = pd.Series(["A", "B"])
    with pytest.raises(
        ValueError, match=r"Indicator codes with no entry in config: \['B'\]"
    ):
        map_config_values(codes, {"A": "Alpha"}, what="Indicator codes")


def _long(values: dict[tuple[str, str, str], float]) -> pd.DataFrame:
    """Long rows keyed by recipient_name, from {(recipient, currency, price): value}."""
    return pd.DataFrame(
        [(r, c, p, v) for (r, c, p), v in values.items()],
        columns=["recipient_name", "currency", "price", "value"],
    )


def test_a_series_zero_in_usd_current_is_dropped_in_every_currency():
    df = _long(
        {
            ("Benin", "USD", "current"): 0.0,
            ("Benin", "EUR", "current"): 1e-17,  # float residue of a cancelled sum
            ("Chad", "USD", "current"): float("nan"),
            ("Chad", "EUR", "current"): float("nan"),
            ("Kenya", "USD", "current"): 2.0,
            ("Kenya", "EUR", "current"): 1.8,
        }
    )
    out = drop_empty_series(df, ["recipient_name"], "test")
    assert out["recipient_name"].unique().tolist() == ["Kenya"]
    assert len(out) == 2


def test_a_series_without_a_usd_current_row_raises():
    df = _long({("Kenya", "EUR", "current"): 1.8})
    with pytest.raises(ValueError, match="without a USD current row"):
        drop_empty_series(df, ["recipient_name"], "test")

"""COVID-19 ODA to health: what counts, and how multilateral spending is shared out."""

from pathlib import Path

import pandas as pd
import pytest

from src.data.analysis_tools.oda import ProvenanceLog
from src.data.config import DAC_COUNTRIES, PATHS
from src.data.topic_page import covid
from src.data.topic_page.common import LATEST_YEAR_DETAIL

GLOBAL_FUND: int = 1312
ADB: int = 46004
# The fund whose spending the CRS reports under the Asian Development Bank.
ASIAN_DEVELOPMENT_FUND: int = 46005
UNTAGGED: str = "#Digitalisation"


def _crs_row(**changes: object) -> dict[str, object]:
    """One Global Fund disbursement of 10 to malaria control, with no COVID-19 tag."""
    return {
        "donor_code": GLOBAL_FUND,
        "agency_code": 1,
        "year": 2021,
        "category": 10,
        "bi_multi": 4,
        "purpose_code": 12262,
        "keywords": None,
        "usd_disbursement": 10.0,
    } | changes


def test_channel_spending_counts_covid_health_once(tmp_path: Path) -> None:
    """Tagged or COVID-19 control rows count, in health only; core contributions do not."""
    tag = f"{UNTAGGED};{covid.COVID_KEYWORD}"
    rows = [
        _crs_row(),
        _crs_row(keywords=UNTAGGED),
        _crs_row(keywords=tag),
        _crs_row(purpose_code=covid.COVID_PURPOSE),
        _crs_row(purpose_code=covid.COVID_PURPOSE, keywords=tag),
        _crs_row(purpose_code=11220, keywords=tag),
        _crs_row(bi_multi=2, keywords=tag),
        _crs_row(category=30, keywords=tag),
        _crs_row(donor_code=302, keywords=tag),
    ]
    path = tmp_path / "crs.parquet"
    pd.DataFrame(rows).to_parquet(path)
    result = covid.channel_spending(str(path), range(2021, 2022))
    assert result.set_index(["channel", "year", "sector"])["value"].to_dict() == {
        (covid.GLOBAL_FUND_CHANNEL, 2021, covid.COVID_PURPOSE): 30.0,
        (covid.GLOBAL_FUND_CHANNEL, 2021, covid.OTHER): 30.0,
    }


def test_multilateral_reporter_without_a_channel_raises(tmp_path: Path) -> None:
    path = tmp_path / "crs.parquet"
    pd.DataFrame([_crs_row(agency_code=987)]).to_parquet(path)
    with pytest.raises(ValueError, match="987"):
        covid.channel_spending(str(path), range(2021, 2022))


def _spending(rows: list[tuple[int, int, int, float]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["channel", "year", "sector", "value"])


def test_global_fund_spending_is_what_it_reports() -> None:
    """Its tags are ignored whether they cover most grants or, as in 2025, none."""
    fund = covid.GLOBAL_FUND_CHANNEL
    spending = _spending(
        [
            (fund, 2019, covid.OTHER, 3_500.0),
            (fund, 2024, covid.COVID_PURPOSE, 3_600.0),
            (fund, 2024, covid.OTHER, 1_400.0),
            (fund, 2025, covid.OTHER, 4_000.0),
            (ADB, 2024, covid.COVID_PURPOSE, 7.0),
        ]
    )
    result = covid.with_reported_global_fund(spending)
    values = result.set_index(["channel", "year", "sector"])["value"]
    for year, total in ((2024, 5_000.0), (2025, 4_000.0)):
        reported = covid.GLOBAL_FUND_COVID[year]
        assert values[(fund, year, covid.COVID_PURPOSE)] == reported
        assert values[(fund, year, covid.OTHER)] == total - reported
    assert values[(fund, 2019, covid.OTHER)] == 3_500.0
    assert values[(ADB, 2024, covid.COVID_PURPOSE)] == 7.0


def test_global_fund_year_without_a_reported_figure_raises() -> None:
    spending = _spending([(covid.GLOBAL_FUND_CHANNEL, 2099, covid.OTHER, 1.0)])
    with pytest.raises(ValueError, match="2099"):
        covid.with_reported_global_fund(spending)


def test_contributions_take_a_three_year_share_or_the_parent_funds() -> None:
    spending = _spending(
        [
            (ADB, 2018, covid.COVID_PURPOSE, 500.0),
            (ADB, 2019, covid.OTHER, 100.0),
            (ADB, 2020, covid.OTHER, 100.0),
            (ADB, 2021, covid.OTHER, 100.0),
            (ADB, 2021, covid.COVID_PURPOSE, 100.0),
        ]
    )
    core = pd.DataFrame(
        {
            "donor_code": [701, 701],
            "channel_code": [ADB, ASIAN_DEVELOPMENT_FUND],
            "year": 2021,
            "value": [8.0, 40.0],
        }
    )
    result = covid.allocate_covid(core, spending)
    assert sorted(result["value"]) == pytest.approx([2.0, 10.0])


def test_covax_money_counts_in_full_and_once(tmp_path: Path) -> None:
    """Only a COVID-19 or COVAX title marks a core contribution; the rest is shared out."""
    gavi, us = covid.COVAX_CHANNELS[0], 302
    base = _crs_row(donor_code=us, bi_multi=2, purpose_code=99810) | {
        "channel_code": gavi,
        "project_title": "Core support",
        "short_description": None,
        "long_description": None,
    }
    rows = [
        base,
        base | {"project_title": "Covid-19 response", "usd_disbursement": 40.0},
        base | {"keywords": covid.COVID_KEYWORD, "long_description": "COVID-19"},
        base | {"project_title": "Gavi COVAX AMC", "usd_disbursement": 5.0},
        base | {"channel_code": covid.GLOBAL_FUND_CHANNEL, "project_title": "COVAX"},
        base | {"bi_multi": 1, "project_title": "COVAX"},
    ]
    path = tmp_path / "crs.parquet"
    pd.DataFrame(rows).to_parquet(path)
    marked = covid.covax_contributions(str(path))
    assert marked["covax"].tolist() == [45.0]

    core = pd.DataFrame(
        {
            "donor_code": us,
            "channel_code": [gavi, ADB],
            "year": 2021,
            "value": [65.0, -2.0],
        }
    )
    covax, rest = covid.split_covax(core, marked)
    assert covax["value"].tolist() == [45.0]
    assert rest.set_index("channel_code")["value"].to_dict() == {gavi: 20.0, ADB: -2.0}
    with pytest.raises(ValueError, match="exceeds"):
        covid.split_covax(core.assign(value=1.0), marked)


def test_bilateral_covid_counts_control_once_and_leaves_out_ukraine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tagged COVID-19 control row is in both indicators; Ukraine has its own category."""
    malawi = 255
    rows = {
        covid.BILATERAL_ODA: [
            (malawi, covid.COVID_PURPOSE, 5.0),
            (malawi, 12262, 100.0),
            (covid.UKRAINE_CODE, covid.COVID_PURPOSE, 70.0),
        ],
        covid.TAGGED_ODA: [
            (malawi, covid.COVID_PURPOSE, 4.0),
            (malawi, 12262, 3.0),
            (malawi, 11220, 50.0),
            (covid.UKRAINE_CODE, 12262, 60.0),
        ],
    }

    def fake_query(_ctx: object, indicator: str, **_kwargs: object) -> pd.DataFrame:
        columns = ["recipient_code", "purpose_code", "value"]
        return pd.DataFrame(rows[indicator], columns=columns).assign(
            donor_code=4, year=2021
        )

    monkeypatch.setattr(covid, "run_query", fake_query)
    monkeypatch.setattr(covid, "check_every_member_year", lambda *_: None)
    assert covid.bilateral_covid(None, ProvenanceLog())["value"].sum() == 8.0


def test_source_without_every_member_year_raises() -> None:
    """A release from before LATEST_YEAR_DETAIL is complete must not publish."""
    full = pd.DataFrame(
        [(code, year) for code in DAC_COUNTRIES for year in covid.YEARS],
        columns=["donor_code", "year"],
    )
    covid.check_every_member_year(full, "MultiSystem")
    partial = full[(full["year"] < LATEST_YEAR_DETAIL) | (full["donor_code"] < 20)]
    with pytest.raises(ValueError, match=f"Japan {LATEST_YEAR_DETAIL}"):
        covid.check_every_member_year(partial, "MultiSystem")


def test_every_member_has_covid_oda_to_the_latest_detailed_year() -> None:
    """A gap in the chart would read as no COVID-19 ODA."""
    published = pd.read_csv(PATHS.TOPIC_PAGE / "oda_covid.csv")
    detailed = published[published["Year"] <= LATEST_YEAR_DETAIL]
    assert set(DAC_COUNTRIES.values()) <= set(detailed["Donor"])
    assert detailed["COVID ODA"].notna().all()

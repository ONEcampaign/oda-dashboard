"""COVID-19 ODA to health: what counts, and how multilateral spending is shared out."""

from pathlib import Path

import pandas as pd
import pytest

from src.data.analysis_tools.oda import ProvenanceLog
from src.data.config import DAC_COUNTRIES, PATHS
from src.data.topic_page import covid
from src.data.topic_page.common import LATEST_YEAR_DETAIL

GLOBAL_FUND: int = 1312
GLOBAL_FUND_CHANNEL: int = 47045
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
    assert result.to_dict("records") == [
        {
            "channel_code": GLOBAL_FUND_CHANNEL,
            "year": 2021,
            "total": 60.0,
            "covid": 30.0,
        }
    ]


def test_covid_shares_cover_three_years_to_the_contribution() -> None:
    spending = pd.DataFrame(
        {
            "channel_code": [1, 1, 1, 1, 2],
            "year": [2019, 2020, 2021, 2022, 2021],
            "total": [100.0, 100.0, 100.0, 200.0, 0.0],
            "covid": [90.0, 0.0, 60.0, 40.0, 0.0],
        }
    )
    shares = covid.covid_shares(spending, range(2021, 2023))
    assert shares.set_index(["channel_code", "year"])["share"].to_dict() == {
        (1, 2021): pytest.approx(150 / 300),
        (1, 2022): pytest.approx(100 / 400),
    }


def test_bilateral_covid_counts_the_control_purpose_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tagged COVID-19 control row is in both indicators and must count once."""
    rows = {
        covid.BILATERAL_ODA: {covid.COVID_PURPOSE: 5.0, 12262: 100.0},
        covid.TAGGED_ODA: {covid.COVID_PURPOSE: 4.0, 12262: 3.0, 11220: 50.0},
    }

    def fake_query(_ctx: object, indicator: str, **_kwargs: object) -> pd.DataFrame:
        values = rows[indicator]
        return pd.DataFrame(
            {
                "donor_code": 4,
                "year": 2021,
                "purpose_code": list(values),
                "value": list(values.values()),
            }
        )

    monkeypatch.setattr(covid, "run_query", fake_query)
    assert covid.bilateral_covid(None, ProvenanceLog())["value"].sum() == 8.0


def test_every_member_has_covid_oda_to_the_latest_detailed_year() -> None:
    """A gap in the chart would read as no COVID-19 ODA."""
    published = pd.read_csv(PATHS.TOPIC_PAGE / "oda_covid.csv")
    detailed = published[published["Year"] <= LATEST_YEAR_DETAIL]
    assert set(DAC_COUNTRIES.values()) <= set(detailed["Donor"])
    assert detailed["COVID ODA"].notna().all()

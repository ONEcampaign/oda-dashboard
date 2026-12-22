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

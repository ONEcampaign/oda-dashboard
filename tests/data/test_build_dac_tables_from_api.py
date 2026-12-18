"""Tests that tables built from the OECD API read back like the OECD's bulk files."""

from pathlib import Path

import oda_reader
import pandas as pd
import pytest

from src.data.analysis_tools import oda as oda_tools
from src.data.scripts import build_dac_tables_from_api as build
from src.data.scripts.register_bulk_files import BULK_FILES

YEAR = build.TABLE_YEARS[build.DAC1]["end"]


def _dac1_api(**columns: object) -> pd.DataFrame:
    """One DAC1 row as oda_reader.download_dac1 returns it, with columns replaced."""
    row = {
        "donor_code": 4,
        "donor_name": "France",
        "aidtype_code": 1010,
        "aid_type": "Official development assistance (ODA)",
        "flows_code": 1140,
        "fund_flows": "Disbursements, net",
        "amounttype_code": "A",
        "amount_type": "Current prices",
        "year": YEAR,
        "value": 1.5,
    }
    return pd.DataFrame([row | columns])


def _dac2a_api(**columns: object) -> pd.DataFrame:
    """One DAC2A row as oda_reader.download_dac2a returns it, with columns replaced."""
    row = {
        "donor_code": 4,
        "donor_name": "France",
        "recipient_code": 142,
        "recipient_name": "Egypt",
        "aidtype_code": 206,
        "aid_type": "Total net ODA",
        "data_type_code": "A",
        "amount_type": "Current prices",
        "year": YEAR,
        "value": 2.5,
    }
    return pd.DataFrame([row | columns])


@pytest.mark.parametrize(
    ("dataset", "table", "expected"),
    [
        (
            "dac1",
            build.build_dac1(_dac1_api()),
            {"donor_code": 4, "flows_code": 1140, "amounttype_code": "A", "value": 1.5},
        ),
        (
            "dac2a",
            build.build_dac2a(_dac2a_api()),
            {
                "recipient_code": 142,
                "part_code": 1,
                "data_type_code": "A",
                "value": 2.5,
            },
        ),
    ],
)
def test_a_built_file_scans_as_the_bulk_table(
    dataset: str,
    table: pd.DataFrame,
    expected: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """oda_reader registers the zip and reads it back under the bulk table's columns."""
    monkeypatch.setattr(oda_tools, "ODA_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setenv("ODA_READER_CACHE_DIR", str(tmp_path / "cache"))
    oda_reader.reset_cache_dir()
    spec = next(spec for spec in BULK_FILES if spec.dataset == dataset)
    path = tmp_path / spec.file_name
    build.write_bulk_zip(table, path)
    oda_reader.register_bulk_file(path, dataset=dataset, url=spec.url, version="test")

    row = pd.read_parquet(oda_tools.scan_table(dataset).path).iloc[0]

    assert row["year"] == YEAR
    assert {column: row[column] for column in expected} == expected
    oda_reader.reset_cache_dir()


@pytest.mark.parametrize(
    ("code", "name", "bulk_code"),
    [(10_280, "Middle Africa unspecified", 1028), (None, "Indus Basin", 650)],
)
def test_dac2a_recipients_take_the_bulk_codes(
    code: int | None, name: str, bulk_code: int
) -> None:
    """API-only and uncoded recipients get the code the bulk file has for them."""
    table = build.build_dac2a(
        pd.concat([_dac2a_api(), _dac2a_api(recipient_code=code, recipient_name=name)])
    )
    assert bulk_code in set(table["RECIPIENT"])


def test_unknown_uncoded_recipient_raises() -> None:
    """A recipient oda-reader has no code for is never dropped unseen."""
    with pytest.raises(ValueError, match="Atlantis"):
        build.build_dac2a(_dac2a_api(recipient_code=None, recipient_name="Atlantis"))


def test_repeated_keys_raise() -> None:
    """Two rows for one figure would be summed by the pipeline."""
    with pytest.raises(ValueError, match="sharing their keys"):
        build.build_dac1(pd.concat([_dac1_api(), _dac1_api(value=2.0)]))


def _earlier_file(path: Path, donors: dict[int, str]) -> Path:
    """Write an earlier DAC1 bulk file with one row per donor."""
    rows = [
        _dac1_api(donor_code=code, donor_name=name) for code, name in donors.items()
    ]
    build.write_bulk_zip(build.build_dac1(pd.concat(rows)), path)
    return path


def test_absent_donors_are_read_from_the_earlier_file(tmp_path: Path) -> None:
    """Only the donors the API leaves out come from the earlier file."""
    path = _earlier_file(
        tmp_path / "Table1_Data.zip", {4: "France", **build.API_ABSENT_DONORS}
    )
    rows = build.read_absent_donors(path, build.DAC1, {4})
    assert set(rows["DONOR"]) == build.API_ABSENT_DONORS.keys()


def test_an_unexpected_absent_donor_raises(tmp_path: Path) -> None:
    """A donor missing from the API stops the build instead of going out of date."""
    path = _earlier_file(
        tmp_path / "Table1_Data.zip", {5: "Germany", **build.API_ABSENT_DONORS}
    )
    with pytest.raises(ValueError, match="leaves out"):
        build.read_absent_donors(path, build.DAC1, {4})


def test_dac1_can_be_a_year_ahead_of_dac2a(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each table is downloaded and checked against its own last year."""
    ahead = build.TABLE_YEARS[build.DAC1] | {"end": YEAR + 1}
    monkeypatch.setitem(build.TABLE_YEARS, build.DAC1, ahead)
    monkeypatch.setattr(build.oda, "use_cache_dir", lambda: None)
    monkeypatch.setattr(
        oda_reader,
        "download_dac1",
        lambda start_year, end_year: _dac1_api(year=end_year),
    )
    monkeypatch.setattr(
        oda_reader,
        "download_dac2a",
        lambda start_year, end_year: _dac2a_api(year=end_year),
    )
    russia = {"donor_code": 87, "donor_name": "Russia", "year": 2020}
    build.write_bulk_zip(
        build.build_dac1(_dac1_api(**russia)), tmp_path / "Table1_Data.zip"
    )
    build.write_bulk_zip(
        build.build_dac2a(_dac2a_api(**russia)), tmp_path / "Table2a_Data.zip"
    )

    out = tmp_path / "out"
    build.main(["--previous", str(tmp_path), "--dir", str(out)])

    assert pd.read_csv(out / "Table1_Data.zip")["TIME"].max() == YEAR + 1
    assert pd.read_csv(out / "Table2a_Data.zip")["TIME"].max() == YEAR

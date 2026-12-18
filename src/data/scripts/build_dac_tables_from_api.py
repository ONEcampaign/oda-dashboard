"""Build the DAC1 and DAC2A bulk files from the OECD API.

The OECD can load a release into its API before its file server carries it. oda-data reads
only oda-reader's bulk tables, so this script downloads DAC1 and DAC2A with
``oda_reader.download_dac1`` and ``download_dac2a`` and writes them as ``Table1_Data.zip``
and ``Table2a_Data.zip`` in the bulk files' layout. ``register_bulk_files.py`` and the
``oecd-bulk-data`` release then take them like the OECD's own files.

The API differs from the bulk files in ways that matter here:

- It leaves out the donors in API_ABSENT_DONORS. Their rows are copied from earlier bulk
  files.
- DAC2A holds Part I (developing countries) only and has no part column.
- DAC2A gives five "unspecified" recipients other codes (config.DAC2A_API_ONLY_RECIPIENTS),
  and oda-reader has no code for the recipients in UNCODED_RECIPIENTS.

Run with:
    PYTHONPATH=. uv run python src/data/scripts/build_dac_tables_from_api.py \
        --previous <dir with earlier Table1_Data.zip and Table2a_Data.zip> --dir <output dir>
"""

import argparse
import io
import zipfile
from collections.abc import Sequence
from pathlib import Path

import oda_reader
import pandas as pd

from src.data.analysis_tools import oda
from src.data.config import (
    DAC2A_API_ONLY_RECIPIENTS,
    FINANCING_TIME,
    RECIPIENTS_TIME,
    logger,
)
from src.data.scripts.register_bulk_files import BULK_FILES, DEFAULT_BULK_DIR

DAC1: str = "dac1"
DAC2A: str = "dac2a"
FILE_NAMES: dict[str, str] = {spec.dataset: spec.file_name for spec in BULK_FILES}

# Donors the bulk files hold and the API does not.
API_ABSENT_DONORS: dict[int, str] = {87: "Russia"}
# API recipients oda-reader leaves without a code, by name, with the bulk file's code.
UNCODED_RECIPIENTS: dict[str, int] = {
    "East African Community": 237,
    "European Development Fund [EDF]": 918,
    "Indus Basin": 650,
    "Mekong Delta": 752,
}

# The years each table covers, those of the view built on it. DAC1 can be a year ahead.
TABLE_YEARS: dict[str, dict[str, int]] = {
    DAC1: FINANCING_TIME,
    DAC2A: RECIPIENTS_TIME,
}
# DAC2A holds about 170,000 rows a year, so it is read a few years at a time.
DAC2A_YEARS_PER_REQUEST: int = 5
# Rows of an earlier bulk file read at a time. DAC2A's CSV is 1.8 GB.
ROWS_PER_CHUNK: int = 1_000_000

PART_I_CODE: int = 1
PART_I_NAME: str = "1 : Part I - Developing Countries"
# Current prices, constant prices and national currency. The API's DAC1 also holds shares of
# GNI and population under other units, which the pipeline computes or does not use.
AMOUNT_TYPES: tuple[str, ...] = ("A", "D", "N")

# Bulk header -> API column, in each file's order. None is a column the API does not have.
DAC1_LAYOUT: dict[str, str | None] = {
    "DONOR": "donor_code",
    "Donor": "donor_name",
    "PART": None,
    "Part": None,
    "AIDTYPE": "aidtype_code",
    "Aid type": "aid_type",
    "FLOWS": "flows_code",
    "Fund flows": "fund_flows",
    "AMOUNTTYPE": "amounttype_code",
    "Amount type": "amount_type",
    "TIME": "year",
    "Year": "year",
    "Value": "value",
    "Flags": None,
}
DAC2A_LAYOUT: dict[str, str | None] = {
    "RECIPIENT": "recipient_code",
    "Recipient": "recipient_name",
    "DONOR": "donor_code",
    "Donor": "donor_name",
    "PART": None,
    "Part": None,
    "AIDTYPE": "aidtype_code",
    "Aid type": "aid_type",
    "DATATYPE": "data_type_code",
    "Amount type": "amount_type",
    "TIME": "year",
    "Year": "year",
    "Value": "value",
    "Flags": None,
}
DAC1_KEYS: list[str] = ["DONOR", "AIDTYPE", "FLOWS", "AMOUNTTYPE", "TIME"]
DAC2A_KEYS: list[str] = ["RECIPIENT", "DONOR", "AIDTYPE", "DATATYPE", "TIME"]


def to_bulk_layout(
    df: pd.DataFrame, layout: dict[str, str | None], keys: list[str]
) -> pd.DataFrame:
    """Arrange API rows as the bulk file has them.

    Args:
        df: Rows from oda_reader.download_dac1 or download_dac2a.
        layout: DAC1_LAYOUT or DAC2A_LAYOUT.
        keys: The bulk columns that identify a row.

    Returns:
        The rows that have a value, with the bulk file's columns in its order.

    Raises:
        ValueError: If a key is missing in a row, or two rows share their keys.
    """
    df = df.loc[df["value"].notna()]
    fixed = {"PART": PART_I_CODE, "Part": PART_I_NAME, "Flags": None}
    bulk = pd.DataFrame(
        {
            header: df[column] if column is not None else fixed[header]
            for header, column in layout.items()
        },
        index=df.index,
    )
    if bulk[keys].isna().any(axis=None):
        raise ValueError(f"Rows without a key: {bulk[keys].isna().sum().to_dict()}")
    repeated = bulk.loc[bulk.duplicated(keys, keep=False), keys]
    if not repeated.empty:
        raise ValueError(f"Rows sharing their keys:\n{repeated.head(10).to_string()}")
    return bulk


def read_absent_donors(path: Path, dataset: str, api_donors: set[int]) -> pd.DataFrame:
    """Read the rows of the donors the API leaves out from an earlier bulk file.

    Args:
        path: An earlier Table1_Data.zip or Table2a_Data.zip.
        dataset: DAC1 or DAC2A, the table the file holds.
        api_donors: The donor codes the API returned for the same table.

    Returns:
        Those donors' rows in the table's years (TABLE_YEARS) that have a value.

    Raises:
        ValueError: If the donors only the earlier file holds are not exactly
            API_ABSENT_DONORS.
    """
    years = TABLE_YEARS[dataset]
    with pd.read_csv(path, chunksize=ROWS_PER_CHUNK, low_memory=False) as chunks:
        rows = pd.concat(
            [
                chunk.loc[
                    chunk["TIME"].between(years["start"], years["end"])
                    & ~chunk["DONOR"].isin(api_donors)
                    & chunk["Value"].notna()
                ]
                for chunk in chunks
            ],
            ignore_index=True,
        )
    absent = set(rows["DONOR"])
    if absent != API_ABSENT_DONORS.keys():
        raise ValueError(
            f"{path.name} holds donors {sorted(absent)} that the API leaves out, "
            f"expected {sorted(API_ABSENT_DONORS)}"
        )
    logger.info(
        "%s: copied %s rows for %s, up to %s",
        path.name,
        f"{len(rows):,}",
        sorted(API_ABSENT_DONORS.values()),
        rows["TIME"].max(),
    )
    return rows


def build_dac1(api: pd.DataFrame) -> pd.DataFrame:
    """Arrange oda_reader.download_dac1 rows in the DAC1 bulk layout."""
    rows = api.loc[api["amounttype_code"].isin(AMOUNT_TYPES)]
    return to_bulk_layout(rows, DAC1_LAYOUT, DAC1_KEYS)


def build_dac2a(api: pd.DataFrame) -> pd.DataFrame:
    """Arrange oda_reader.download_dac2a rows in the DAC2A bulk layout and codes.

    Raises:
        ValueError: If a recipient without a code is not in UNCODED_RECIPIENTS.
    """
    codes = (
        api["recipient_code"]
        .astype("Int64")
        .fillna(api["recipient_name"].map(UNCODED_RECIPIENTS).astype("Int64"))
    )
    unknown = api.loc[codes.isna(), "recipient_name"].unique()
    if len(unknown):
        raise ValueError(f"DAC2A recipients without a code: {sorted(unknown)}")
    rows = api.assign(recipient_code=codes.replace(DAC2A_API_ONLY_RECIPIENTS))
    return to_bulk_layout(rows, DAC2A_LAYOUT, DAC2A_KEYS)


def download_dac1() -> pd.DataFrame:
    """Download DAC1 from the API."""
    years = TABLE_YEARS[DAC1]
    return oda_reader.download_dac1(start_year=years["start"], end_year=years["end"])


def download_dac2a() -> pd.DataFrame:
    """Download DAC2A from the API, DAC2A_YEARS_PER_REQUEST years at a time."""
    start, end = TABLE_YEARS[DAC2A]["start"], TABLE_YEARS[DAC2A]["end"]
    return pd.concat(
        [
            oda_reader.download_dac2a(
                start_year=first,
                end_year=min(first + DAC2A_YEARS_PER_REQUEST - 1, end),
            )
            for first in range(start, end + 1, DAC2A_YEARS_PER_REQUEST)
        ],
        ignore_index=True,
    )


def check_latest_year(table: pd.DataFrame, dataset: str) -> None:
    """Raise if the table does not end in its last year in TABLE_YEARS."""
    latest = int(table["TIME"].max())
    expected = TABLE_YEARS[dataset]["end"]
    if latest != expected:
        raise ValueError(f"{dataset} ends in {latest}, expected {expected}")


def write_bulk_zip(table: pd.DataFrame, path: Path) -> None:
    """Write a table as a zip holding one CSV of the same name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with (
        zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive,
        archive.open(f"{path.stem}.csv", "w", force_zip64=True) as raw,
        io.TextIOWrapper(raw, encoding="utf-8", newline="") as text,
    ):
        table.to_csv(text, index=False)
    logger.info("Wrote %s rows to %s", f"{len(table):,}", path)


def main(argv: Sequence[str] | None = None) -> None:
    """Parse arguments, download both tables and write the two zips."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--previous",
        type=Path,
        required=True,
        help="folder with earlier bulk files, for the donors the API leaves out",
    )
    parser.add_argument(
        "--dir",
        type=Path,
        default=DEFAULT_BULK_DIR,
        help=f"folder to write the two zips to (default: {DEFAULT_BULK_DIR})",
    )
    args = parser.parse_args(argv)

    oda.use_cache_dir()
    tables = {
        DAC1: build_dac1(download_dac1()),
        DAC2A: build_dac2a(download_dac2a()),
    }
    # Both are completed before either is written, as --dir may be the --previous folder.
    for dataset, table in tables.items():
        check_latest_year(table, dataset)
        absent = read_absent_donors(
            args.previous / FILE_NAMES[dataset], dataset, set(table["DONOR"])
        )
        tables[dataset] = pd.concat([table, absent], ignore_index=True)
    for dataset, table in tables.items():
        write_bulk_zip(table, args.dir / FILE_NAMES[dataset])


if __name__ == "__main__":
    main()

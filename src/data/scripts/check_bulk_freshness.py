"""Check whether the OECD has published bulk files newer than the oecd-bulk-data release.

CI builds from browser-downloaded copies kept on the oecd-bulk-data release (see
register_bulk_files.py), and nothing else notices when the OECD publishes a new version.
This script asks the public SDMX API on sdmx.oecd.org, never the Cloudflare-protected file
server, whether each file has changed since its release asset was uploaded:

- CRS and MultiSystem: each dataflow's EXT_RESOURCE annotation labels the file
  ``<label>-vYYYYMMDD``. A label date after the upload date means a newer file.
- DAC1 and DAC2A: their labels carry no date, so the script asks for data updated after the
  upload time. HTTP 200 means something changed, 404 ``NoRecordsFound`` means nothing did.
  Both are probed on headline ODA series (every donor, net disbursements, current USD)
  because a query over a whole dataflow outlasts the API gateway's timeout when there are
  changes. A revision that touches no donor's headline ODA therefore goes unnoticed.

Usage:
    PYTHONPATH=. uv run python src/data/scripts/check_bulk_freshness.py \
        --versions JSON [--report PATH]

``--versions`` maps each release asset name to its ``updatedAt`` timestamp, as CI reads it
with ``gh release view oecd-bulk-data``. When any file is out of date, the script writes a
Markdown summary to ``--report``; when all are current, it removes that file. Any API answer
it cannot interpret raises, so the run fails instead of reporting the files as current.
"""

import argparse
import datetime as dt
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from src.data.config import logger

SDMX_BASE: str = "https://sdmx.oecd.org/public/rest"
AGENCY: str = "OECD.DCD.FSD"
# The OECD API answers 403 to Python's default user agent. This names the client honestly.
USER_AGENT: str = "oda-dashboard-bulk-freshness-check"
SDMX_CSV: str = "application/vnd.sdmx.data+csv;version=2.0.0"
NO_RECORDS_MARKER: str = "NoRecordsFound"
REQUEST_TIMEOUT_SECONDS: int = 150
ATTEMPTS: int = 3
RETRY_BACKOFF_SECONDS: int = 30
DATA_BODY_BYTES: int = 1024
RELEASE_URL: str = (
    "https://github.com/ONEcampaign/oda-dashboard/releases/tag/oecd-bulk-data"
)

LABEL_DATE = re.compile(r"-v(\d{8})$")
ANNOTATION_TEXT = re.compile(r'<common:AnnotationText xml:lang="en">([^<]*)<')


class LabelProbe(NamedTuple):
    """A bulk file whose dataflow annotation label carries its publication date."""

    file_name: str
    dataflow: str
    label: str


class UpdateProbe(NamedTuple):
    """A bulk file checked by asking for data updated after the upload."""

    file_name: str
    dataflow: str
    key: str


LABEL_PROBES: tuple[LabelProbe, ...] = (
    LabelProbe("CRS.parquet", "DSD_CRS@DF_CRS", "CRS-Parquet"),
    LabelProbe(
        "MultiSystem.zip", "DSD_MULTI@DF_MULTI", "Entire dataset (dotStat format)"
    ),
)
UPDATE_PROBES: tuple[UpdateProbe, ...] = (
    # DONOR.SECTOR.MEASURE.TYING_STATUS.FLOW_TYPE.UNIT_MEASURE.PRICE_BASE:
    # every donor, total ODA (1010), net disbursements (1140), current USD.
    UpdateProbe("Table1_Data.zip", "DSD_DAC1@DF_DAC1", "..1010..1140.USD.V"),
    # DONOR.RECIPIENT.MEASURE.UNIT_MEASURE.PRICE_BASE: every donor, developing countries
    # total (DPGC), ODA net disbursements (206), current USD.
    UpdateProbe("Table2a_Data.zip", "DSD_DAC2@DF_DAC2A", ".DPGC.206.USD.V"),
)
EXPECTED_FILES: frozenset[str] = frozenset(
    p.file_name for p in (*LABEL_PROBES, *UPDATE_PROBES)
)


class Finding(NamedTuple):
    """The outcome for one bulk file."""

    file_name: str
    uploaded: dt.datetime
    stale: bool
    detail: str


Fetch = Callable[[str, str], tuple[int, str]]


def parse_versions(raw: str) -> dict[str, dt.datetime]:
    """Parse the asset ``updatedAt`` JSON into file name -> UTC datetime.

    Args:
        raw: JSON object mapping release asset names to ISO 8601 timestamps.

    Returns:
        Upload time per expected bulk file. Extra assets are ignored.

    Raises:
        ValueError: If the JSON is malformed, a file is missing or a timestamp is invalid.
    """
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"--versions is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("--versions must be a JSON object of file name -> timestamp")
    missing = sorted(EXPECTED_FILES - parsed.keys())
    if missing:
        raise ValueError(f"The release has no asset for: {missing}")
    uploaded: dict[str, dt.datetime] = {}
    for name in EXPECTED_FILES:
        value = parsed[name]
        if not isinstance(value, str):
            raise ValueError(f"Timestamp for {name} is not a string: {value!r}")
        try:
            stamp = dt.datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"Invalid timestamp for {name}: {value!r}") from exc
        if stamp.tzinfo is None:
            raise ValueError(f"Timestamp for {name} has no time zone: {value!r}")
        uploaded[name] = stamp.astimezone(dt.UTC)
    return uploaded


def fetch(url: str, accept: str, *, max_bytes: int | None = None) -> tuple[int, str]:
    """GET ``url`` and return the status and body, retrying gateway errors and timeouts.

    Args:
        url: Request URL.
        accept: Accept header value.
        max_bytes: Read at most this much of a 200 body. A data query that finds changes
            can return the whole dataset, and only its status matters.

    Returns:
        ``(status, body)``. 4xx answers are returned, not raised.

    Raises:
        RuntimeError: If every attempt ends in a 5xx answer or a network error.
    """
    request = urllib.request.Request(
        url, headers={"Accept": accept, "User-Agent": USER_AGENT}
    )
    last_error = ""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(
                request, timeout=REQUEST_TIMEOUT_SECONDS
            ) as resp:
                return resp.status, resp.read(max_bytes).decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return exc.code, exc.read().decode("utf-8", "replace")
            last_error = f"HTTP {exc.code}"
        except (urllib.error.URLError, TimeoutError) as exc:
            last_error = str(exc)
        logger.warning(
            "Attempt %d/%d for %s failed: %s", attempt, ATTEMPTS, url, last_error
        )
        if attempt < ATTEMPTS:
            time.sleep(RETRY_BACKOFF_SECONDS)
    raise RuntimeError(f"{url} failed after {ATTEMPTS} attempts: {last_error}")


def fetch_head_of_body(url: str, accept: str) -> tuple[int, str]:
    """`fetch` capped at ``DATA_BODY_BYTES``, for data queries where only the status matters."""
    return fetch(url, accept, max_bytes=DATA_BODY_BYTES)


def label_date(xml_text: str, label: str) -> dt.date:
    """Return the ``-vYYYYMMDD`` date on the annotation whose label is ``label``.

    Args:
        xml_text: Dataflow structure XML.
        label: Annotation label without its date suffix.

    Returns:
        The publication date in the label.

    Raises:
        ValueError: If no annotation has that label, or it carries no date.
    """
    for text in ANNOTATION_TEXT.findall(xml_text):
        name, sep, _url = text.partition("|")
        if not sep:
            continue
        match = LABEL_DATE.search(name)
        base = name[: match.start()] if match else name
        if base != label:
            continue
        if match is None:
            raise ValueError(f"Annotation {label!r} has no -vYYYYMMDD date: {name!r}")
        return dt.datetime.strptime(match.group(1), "%Y%m%d").date()
    raise ValueError(f"No annotation labelled {label!r} in the dataflow")


def check_label(
    probe: LabelProbe, uploaded: dt.datetime, *, get: Fetch = fetch
) -> Finding:
    """Compare a file's OECD label date with its upload date.

    A label dated the upload day counts as current: the person uploading downloads the
    published file, so only a later date means OECD has published since.
    """
    url = f"{SDMX_BASE}/dataflow/{AGENCY}/{probe.dataflow}/latest"
    status, body = get(url, "application/xml")
    if status != 200:
        raise RuntimeError(f"{url} answered HTTP {status}")
    published = label_date(body, probe.label)
    stale = published > uploaded.date()
    return Finding(
        probe.file_name, uploaded, stale, f"OECD file dated {published.isoformat()}"
    )


def check_updates(
    probe: UpdateProbe, uploaded: dt.datetime, *, get: Fetch = fetch_head_of_body
) -> Finding:
    """Ask the SDMX data API whether a dataflow changed after the upload time.

    Raises:
        RuntimeError: On any answer other than 200 or a 404 ``NoRecordsFound``.
    """
    query = urllib.parse.urlencode(
        {
            "updatedAfter": uploaded.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lastNObservations": 1,
        }
    )
    url = f"{SDMX_BASE}/data/{AGENCY},{probe.dataflow},/{probe.key}?{query}"
    status, body = get(url, SDMX_CSV)
    if status == 200:
        return Finding(probe.file_name, uploaded, True, "OECD data changed since")
    if status == 404 and NO_RECORDS_MARKER in body:
        return Finding(probe.file_name, uploaded, False, "no OECD changes since")
    raise RuntimeError(f"{url} answered HTTP {status}: {body[:200]!r}")


def render_report(findings: Sequence[Finding]) -> str:
    """Build the Markdown issue body listing every file and which ones are out of date."""
    rows = "\n".join(
        f"| `{f.file_name}` | {f.uploaded:%Y-%m-%d %H:%M} UTC | {f.detail} | "
        f"{'**out of date**' if f.stale else 'current'} |"
        for f in findings
    )
    return (
        "The OECD has published data newer than the copies on the "
        f"[oecd-bulk-data]({RELEASE_URL}) release, so the dashboard is building from "
        "old files.\n\n"
        "| File | Uploaded | OECD | Status |\n|---|---|---|---|\n"
        f"{rows}\n\n"
        "To fix: download each out-of-date file in a browser from the OECD Data Explorer, "
        "upload it to the release with the same asset name (`gh release upload "
        "oecd-bulk-data <file> --clobber`), then run the deploy workflow. The weekly "
        "check updates this issue; close it once the files are replaced.\n"
    )


def run_checks(uploaded: Mapping[str, dt.datetime]) -> list[Finding]:
    """Run every label and update probe against the upload times."""
    findings = [check_label(p, uploaded[p.file_name]) for p in LABEL_PROBES]
    findings += [check_updates(p, uploaded[p.file_name]) for p in UPDATE_PROBES]
    for f in findings:
        logger.info(
            "%s: uploaded %s, %s -> %s",
            f.file_name,
            f.uploaded.isoformat(),
            f.detail,
            "OUT OF DATE" if f.stale else "current",
        )
    return findings


def main(argv: Sequence[str] | None = None) -> None:
    """Parse arguments, run the checks and write or remove the report."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--versions", required=True, help="JSON of asset name -> updatedAt"
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=Path("bulk_freshness.md"),
        help="Markdown report written when any file is out of date",
    )
    args = parser.parse_args(argv)
    findings = run_checks(parse_versions(args.versions))
    if any(f.stale for f in findings):
        args.report.write_text(render_report(findings), encoding="utf-8")
        logger.warning("Out-of-date bulk files; report written to %s", args.report)
    else:
        args.report.unlink(missing_ok=True)
        logger.info("All OECD bulk files on the release are current")


if __name__ == "__main__":
    main()

"""Tests for check_bulk_freshness's parsing and decisions, with a fake fetcher (no network)."""

import datetime as dt
import json
from pathlib import Path

import pytest

from src.data.scripts import check_bulk_freshness as cbf
from src.data.scripts.check_bulk_freshness import (
    LabelProbe,
    UpdateProbe,
    check_label,
    check_updates,
    label_date,
    parse_versions,
)

UPLOADED = dt.datetime(2026, 10, 15, 13, 8, 35, tzinfo=dt.UTC)
CRS_PROBE = LabelProbe("CRS.parquet", "DSD_CRS@DF_CRS", "CRS-Parquet")
DAC1_PROBE = UpdateProbe("Table1_Data.zip", "DSD_DAC1@DF_DAC1", "..1010..1140.USD.V")


def dataflow_xml(*labels: str) -> str:
    """Minimal dataflow XML with one EXT_RESOURCE annotation per ``label|url`` text."""
    texts = "".join(
        f'<common:AnnotationText xml:lang="en">{t}</common:AnnotationText>'
        for t in labels
    )
    return f"<structure:Dataflow>{texts}</structure:Dataflow>"


def fake_get(status: int, body: str) -> cbf.Fetch:
    """A fetcher that always answers ``(status, body)``."""
    return lambda _url, _accept: (status, body)


def all_versions(**overrides: str) -> str:
    """A --versions JSON for every expected file, with optional overrides."""
    versions = {name: "2026-10-15T13:08:35Z" for name in cbf.EXPECTED_FILES}
    versions.update(overrides)
    return json.dumps(versions)


class TestParseVersions:
    def test_parses_every_file_to_utc(self) -> None:
        parsed = parse_versions(all_versions())
        assert set(parsed) == cbf.EXPECTED_FILES
        assert all(v == UPLOADED for v in parsed.values())

    def test_ignores_extra_assets(self) -> None:
        parsed = parse_versions(all_versions(**{"README.txt": "2026-01-01T00:00:00Z"}))
        assert "README.txt" not in parsed

    def test_missing_file_raises(self) -> None:
        raw = json.dumps({"CRS.parquet": "2026-10-15T13:08:35Z"})
        with pytest.raises(ValueError, match="no asset for"):
            parse_versions(raw)

    @pytest.mark.parametrize("bad", ["not a date", "2026-10-15T13:08:35"])
    def test_bad_or_naive_timestamp_raises(self, bad: str) -> None:
        with pytest.raises(ValueError, match="CRS.parquet"):
            parse_versions(all_versions(**{"CRS.parquet": bad}))


class TestLabelDate:
    def test_exact_label_match_skips_similar_labels(self) -> None:
        xml = dataflow_xml(
            "CRS-README|https://x/readme.txt",
            "CRS-reduced-parquet-v20261101|https://x/CRS-reduced.parquet",
            "CRS-Parquet-v20261006|https://x/CRS.parquet",
        )
        assert label_date(xml, "CRS-Parquet") == dt.date(2026, 10, 6)

    def test_missing_label_raises(self) -> None:
        with pytest.raises(ValueError, match="No annotation"):
            label_date(dataflow_xml("Other-v20261006|https://x"), "CRS-Parquet")

    def test_undated_label_raises(self) -> None:
        with pytest.raises(ValueError, match="no -vYYYYMMDD"):
            label_date(dataflow_xml("CRS-Parquet|https://x"), "CRS-Parquet")


class TestCheckLabel:
    @pytest.mark.parametrize(
        ("label_suffix", "stale"),
        [("20261006", False), ("20261015", False), ("20261016", True)],
    )
    def test_stale_only_when_label_after_upload_day(
        self, label_suffix: str, stale: bool
    ) -> None:
        xml = dataflow_xml(f"CRS-Parquet-v{label_suffix}|https://x/CRS.parquet")
        finding = check_label(CRS_PROBE, UPLOADED, get=fake_get(200, xml))
        assert finding.stale is stale

    def test_non_200_raises(self) -> None:
        with pytest.raises(RuntimeError, match="HTTP 503"):
            check_label(CRS_PROBE, UPLOADED, get=fake_get(503, ""))


class TestCheckUpdates:
    def test_200_is_stale(self) -> None:
        assert check_updates(DAC1_PROBE, UPLOADED, get=fake_get(200, "a,b")).stale

    def test_no_records_404_is_current(self) -> None:
        finding = check_updates(
            DAC1_PROBE, UPLOADED, get=fake_get(404, "NoRecordsFound")
        )
        assert not finding.stale

    def test_other_404_raises(self) -> None:
        with pytest.raises(RuntimeError, match="HTTP 404"):
            check_updates(DAC1_PROBE, UPLOADED, get=fake_get(404, "Dataflow not found"))

    def test_query_uses_upload_time(self) -> None:
        seen: list[str] = []

        def get(url: str, _accept: str) -> tuple[int, str]:
            seen.append(url)
            return 404, "NoRecordsFound"

        check_updates(DAC1_PROBE, UPLOADED, get=get)
        assert "updatedAfter=2026-10-15T13%3A08%3A35Z" in seen[0]
        assert "/..1010..1140.USD.V?" in seen[0]


class TestMain:
    def _patch(self, monkeypatch: pytest.MonkeyPatch, *, stale: bool) -> None:
        def run_checks(uploaded: dict[str, dt.datetime]) -> list[cbf.Finding]:
            return [cbf.Finding(n, t, stale, "x") for n, t in uploaded.items()]

        monkeypatch.setattr(cbf, "run_checks", run_checks)

    def test_writes_report_when_stale(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._patch(monkeypatch, stale=True)
        report = tmp_path / "r.md"
        cbf.main(["--versions", all_versions(), "--report", str(report)])
        assert "out of date" in report.read_text()

    def test_removes_old_report_when_current(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._patch(monkeypatch, stale=False)
        report = tmp_path / "r.md"
        report.write_text("old")
        cbf.main(["--versions", all_versions(), "--report", str(report)])
        assert not report.exists()

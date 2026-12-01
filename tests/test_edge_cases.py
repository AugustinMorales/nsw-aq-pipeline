"""Edge cases: the monitoring report's less common output, and safety checks
for unexpected responses from the NSW service."""
import json
from datetime import date

import pytest

from nsw_pipeline import client, normalize, report, storage
from nsw_pipeline.run import run
from tests.conftest import SAMPLE_FETCHED_AT, load, make_record
from tests.test_client import no_sleep, scripted_opener  # noqa: F401  (reuse fakes)


@pytest.fixture(autouse=True)
def _reset_sleep():
    no_sleep.waits = []


# ---------------------------------------------------------------- report

def test_report_lists_rejected_records_by_reason(tmp_path):
    sites = load("sites.json")
    _, rejected, _ = normalize.normalize(
        [make_record(value=9999.0), make_record(value=9999.0, hour=8), make_record(units="ppb")],
        sites, SAMPLE_FETCHED_AT)
    storage.upsert_rejected(rejected, tmp_path)
    accepted, _, _ = normalize.normalize([make_record()], sites, SAMPLE_FETCHED_AT)
    storage.upsert_measurements(accepted, tmp_path)
    storage.append_run({"run_at": "2026-10-31T22:08:15Z", "status": "success"}, tmp_path)

    text = report.build_report(tmp_path)
    assert "REJECTED RECORDS" in text
    assert "out_of_range" in text and "unexpected_unit" in text
    out_of_range_line = next(line for line in text.splitlines() if "out_of_range" in line)
    assert out_of_range_line.split()[-1] == "2"


def test_report_with_runs_but_no_measurements(tmp_path):
    storage.append_run({"run_at": "2026-11-30T13:56:37Z", "status": "no_data",
                        "error": "No valid measurements in the requested window"}, tmp_path)
    text = report.build_report(tmp_path)
    assert "No measurements stored yet." in text
    assert "Last success:   never" in text


def test_report_command_prints(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(report, "DATA_DIR", tmp_path)
    monkeypatch.setattr(report, "build_report", lambda data_dir=tmp_path: "REPORT TEXT")
    assert report.main() == 0
    assert capsys.readouterr().out.strip() == "REPORT TEXT"


# ---------------------------------------------------------------- unexpected responses

def test_latest_hour_response_that_is_not_a_list():
    opener = scripted_opener('{"error": "maintenance"}')
    with pytest.raises(client.FetchError, match="latest"):
        client.fetch_latest(opener=opener, sleep=no_sleep)


def test_observation_piece_that_is_not_a_list_is_recorded_as_failed():
    opener = scripted_opener('{"error": "maintenance"}', *['[{"x": 1}]'] * 5)
    records, _, failures = client.fetch_observations(
        [39], date(2026, 10, 31), date(2026, 11, 1), opener=opener, sleep=no_sleep)
    assert len(records) == 5
    assert len(failures) == 1 and "did not return a list" in failures[0]


def test_site_list_without_usable_sites_fails_the_run(tmp_path):
    no_coords = [{"Site_Id": 10000000, "SiteName": "Central Coast",
                  "Longitude": None, "Latitude": None, "Region": "Central Coast"}]
    summary = run(now=SAMPLE_FETCHED_AT, data_dir=tmp_path / "data", raw_dir=tmp_path / "raw",
                  fetch_sites=lambda: (no_coords, json.dumps(no_coords)),
                  fetch_latest=lambda: ([], "[]"),
                  fetch_observations=lambda *a, **k: ([], "[]", []))
    assert summary["status"] == "failed"
    assert "no usable sites" in summary["error"]


def test_sites_without_an_id_are_ignored():
    sites = [{"SiteName": "No ID"}, {"Site_Id": 39, "SiteName": "ROZELLE", "Latitude": -33.86,
                                      "Longitude": 151.16, "Region": "Sydney East"}]
    assert list(normalize.build_locations(sites)) == [39]

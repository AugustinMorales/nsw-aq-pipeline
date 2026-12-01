"""Tests for the dashboard's data layer (dashboard/data.py). No network needed."""
import sys
from datetime import date
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dashboard"))
import data  # noqa: E402

from nsw_pipeline import normalize, storage  # noqa: E402
from tests.conftest import load  # noqa: E402


def rows(*specs):
    """Measurement rows: (location_id, name, parameter, value, datetime_to)."""
    return pd.DataFrame([
        {"location_id": lid, "location_name": name, "latitude": -33.9, "longitude": 151.1,
         "parameter": p, "value": v, "unit": "µg/m³",
         "datetime_from": "", "datetime_to": t}
        for lid, name, p, v, t in specs
    ])


@pytest.fixture
def locations():
    locs = normalize.build_locations(load("sites.json"))
    return pd.DataFrame(normalize.location_rows(locs))


def test_hour_is_labelled_by_its_start_in_sydney_time():
    df = data.prepare_measurements(rows(("nsw-39", "ROZELLE", "pm25", 7.0, "2026-11-04T23:00:00Z")))
    # 22:00-23:00 UTC = 9-10 am AEDT on 5 Nov (Sydney is on daylight saving in November)
    assert df["hour_local"].iloc[0] == pd.Timestamp("2026-11-05 09:00", tz="Australia/Sydney")


def test_greater_sydney_uses_sydney_regions(locations):
    ids = data.station_ids_in(data.SYDNEY, locations)
    assert "nsw-39" in ids          # Rozelle, Sydney East
    assert "nsw-107" in ids         # Liverpool, Sydney South-west
    assert "nsw-500" not in ids     # Wollongong, Illawarra
    assert "nsw-1107" not in ids    # Liverpool SWAQS, "Research Monitoring"


def test_region_options_start_with_sydney(locations):
    opts = data.region_options(locations)
    assert opts[:2] == [data.SYDNEY, data.ALL_NSW]
    assert "Illawarra" in opts and "Sydney East" in opts


def test_sydney_fallback_without_station_list():
    df = data.prepare_measurements(rows(
        ("nsw-39", "ROZELLE", "pm25", 7.0, "2026-11-04T23:00:00Z")))
    df.loc[0, ["latitude", "longitude"]] = [-33.86, 151.16]
    locs = data.locations_from_measurements(df)
    assert data.station_ids_in(data.SYDNEY, locs) == {"nsw-39"}


def test_hourly_average_and_station_count():
    df = data.prepare_measurements(rows(
        ("a", "A", "pm25", 10.0, "2026-11-04T01:00:00Z"),
        ("b", "B", "pm25", 20.0, "2026-11-04T01:00:00Z"),
        ("a", "A", "pm25", 30.0, "2026-11-04T02:00:00Z"),
    ))
    out = data.hourly_average(df)
    assert list(out["mean"]) == [15.0, 30.0]
    assert list(out["stations"]) == [2, 1]
    assert data.latest_snapshot(df)[1:] == (30.0, 1)


def test_daily_means_need_18_hours():
    # Station a: 18 hours on one Sydney day; station b: 17 hours
    specs = [("a", "A", "pm25", 10.0, f"2026-11-03T{h:02d}:00:00Z") for h in range(14, 24)]
    specs += [("a", "A", "pm25", 10.0, f"2026-11-04T{h:02d}:00:00Z") for h in range(0, 8)]
    specs += [("b", "B", "pm25", 50.0, f"2026-11-03T{h:02d}:00:00Z") for h in range(14, 24)]
    specs += [("b", "B", "pm25", 50.0, f"2026-11-04T{h:02d}:00:00Z") for h in range(0, 7)]
    out = data.daily_station_means(data.prepare_measurements(rows(*specs)))
    assert list(out["location_id"]) == ["a"]
    assert out["hours"].iloc[0] == 18


def test_last_24h_by_station_ranks_highest_first(locations):
    df = data.prepare_measurements(rows(
        ("nsw-39", "ROZELLE", "pm25", 5.0, "2026-11-04T10:00:00Z"),
        ("nsw-107", "LIVERPOOL", "pm25", 25.0, "2026-11-04T10:00:00Z"),
        ("nsw-107", "LIVERPOOL", "pm25", 99.0, "2026-11-03T09:00:00Z"),  # older than 24 h
    ))
    out = data.last_24h_by_station(df, locations)
    assert list(out["location_id"]) == ["nsw-107", "nsw-39"]
    assert list(out["mean"]) == [25.0, 5.0]
    assert out["latitude"].notna().all()


def test_loads_local_files_and_skips_missing_days(tmp_path):
    accepted, _, _ = normalize.normalize(
        load("observations_current.json"), load("sites.json"),
        pd.Timestamp("2026-10-31T22:08:15Z").to_pydatetime())
    storage.upsert_measurements(accepted, tmp_path)
    storage.append_run({"run_at": "2026-10-31T22:08:15Z", "status": "success"}, tmp_path)

    df = data.load_measurements(3, source=str(tmp_path), today=date(2026, 11, 2))
    assert len(df) == 241
    assert data.read_csv("locations.csv", source=str(tmp_path)) is None

    health = data.pipeline_health(data.read_csv("runs.csv", source=str(tmp_path)), df)
    assert (health["runs"], health["succeeded"], health["completeness"]) == (1, 1, 1.0)


def test_no_data_gives_empty_frames():
    df = data.load_measurements(2, source="/nonexistent-folder", today=date(2026, 11, 2))
    assert df.empty
    assert data.latest_snapshot(df) is None
    assert data.hourly_average(df).empty


@pytest.mark.parametrize("raw,expected", [
    ("COOK AND PHILLIP", "Cook and Phillip"),
    ("ULTIMO-UTS", "Ultimo-UTS"),
    ("MUSWELLBROOK NW", "Muswellbrook NW"),
    ("Armidale ", "Armidale"),
    ("PARRAMATTA NORTH", "Parramatta North"),
])
def test_display_names(raw, expected):
    assert data.display_name(raw) == expected


# ---------------------------------------------------------------- loading over HTTP
# The deployed dashboard reads the CSVs from GitHub (DATA_BASE_URL). These tests
# serve a folder from a small local web server to stand in for GitHub.

import functools  # noqa: E402
import threading  # noqa: E402
import urllib.error  # noqa: E402
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


class _Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if "server-error" in self.path:
            self.send_error(500, "Internal Server Error")
        else:
            super().do_GET()

    def log_message(self, *args):  # keep test output quiet
        pass


@pytest.fixture
def web_data(tmp_path, monkeypatch):
    """Pipeline output from the saved sample, served at http://127.0.0.1:<port>/data."""
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    data_dir = tmp_path / "data"
    accepted, _, _ = normalize.normalize(
        load("observations_current.json"), load("sites.json"),
        pd.Timestamp("2026-10-31T22:08:15Z").to_pydatetime())
    storage.upsert_measurements(accepted, data_dir)
    storage.write_locations(normalize.location_rows(normalize.build_locations(load("sites.json"))), data_dir)
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Handler, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/data"
    server.shutdown()


def test_reads_csv_over_http(web_data):
    locs = data.read_csv("locations.csv", source=web_data)
    assert len(locs) == 121 and "region" in locs.columns


def test_missing_file_over_http_is_none(web_data):
    assert data.read_csv("runs.csv", source=web_data) is None


def test_server_error_is_raised_not_hidden(web_data):
    with pytest.raises(urllib.error.HTTPError):
        data.read_csv("server-error.csv", source=web_data)


def test_loads_measurements_over_http_skipping_missing_days(web_data):
    df = data.load_measurements(5, source=web_data, today=date(2026, 11, 2))
    assert len(df) == 241  # only 31 Oct exists; the other days are skipped


def test_data_source_setting(monkeypatch):
    monkeypatch.setenv("DATA_BASE_URL", "https://example.org/data/")
    assert data.data_source() == "https://example.org/data"
    monkeypatch.delenv("DATA_BASE_URL")
    assert data.data_source().endswith("data")


# ---------------------------------------------------------------- filters and empty cases

def test_region_filters(locations):
    everything = data.station_ids_in(data.ALL_NSW, locations)
    illawarra = data.station_ids_in("Illawarra", locations)
    assert len(everything) == 121
    assert "nsw-500" in illawarra and "nsw-39" not in illawarra
    assert illawarra < everything


def test_select_by_pollutant_station_and_time():
    df = data.prepare_measurements(rows(
        ("a", "A", "pm25", 1.0, "2026-11-04T01:00:00Z"),
        ("a", "A", "pm25", 2.0, "2026-11-04T05:00:00Z"),
        ("a", "A", "pm10", 3.0, "2026-11-04T05:00:00Z"),
        ("b", "B", "pm25", 4.0, "2026-11-04T05:00:00Z"),
    ))
    out = data.select(df, "pm25", {"a"}, since=pd.Timestamp("2026-11-04T02:00:00Z"))
    assert list(out["value"]) == [2.0]


def test_empty_inputs_give_empty_results(locations):
    empty = data.empty_measurements()
    assert data.daily_station_means(empty).empty
    assert data.last_24h_by_station(empty, locations).empty
    assert data.pipeline_health(None, empty) is None
    assert data.pipeline_health(pd.DataFrame(), empty) is None


def test_health_with_no_successful_runs():
    runs = pd.DataFrame([{"run_at": "2026-11-30T13:56:37Z", "status": "no_data"}])
    health = data.pipeline_health(runs, data.empty_measurements())
    assert (health["succeeded"], health["last_success"], health["completeness"]) == (0, None, None)


# ---------------------------------------------------------------- fast completeness

def test_fast_completeness_matches_the_pipeline_report():
    # The dashboard's pandas version must give exactly the report's numbers
    specs = [("nsw-39", "R", "pm25", 1.0, "2026-11-04T01:00:00Z"),
             ("nsw-39", "R", "pm25", 1.0, "2026-11-04T04:00:00Z"),   # 2-hour gap
             ("nsw-39", "R", "pm25", 1.0, "2026-11-04T04:00:00Z"),   # duplicate row
             ("nsw-39", "R", "no2", 1.0, "2026-11-04T02:00:00Z"),
             ("nsw-15", "A", "co", 1.0, "2026-11-04T02:00:00Z")]
    df = data.prepare_measurements(rows(*specs))
    as_report_rows = [{"location_id": l, "parameter": p, "datetime_to": t} for l, _, p, _, t in specs]
    assert data.fast_completeness(df) == data.completeness(as_report_rows) == (4, 6)


def test_fast_completeness_on_real_runs(tmp_path):
    import gzip
    import json
    from datetime import datetime, timezone
    from nsw_pipeline.run import run
    fixtures = Path(__file__).parent / "fixtures"
    sites = load("sites.json")
    for name, when in [("run1_20261104T230304Z", datetime(2026, 11, 4, 23, 3, 4, tzinfo=timezone.utc)),
                       ("run2_20261104T232618Z", datetime(2026, 11, 4, 23, 26, 18, tzinfo=timezone.utc))]:
        with gzip.open(fixtures / "nov4" / f"{name}_observations.json.gz", "rt", encoding="utf-8") as f:
            obs = json.load(f)
        run(now=when, data_dir=tmp_path, raw_dir=tmp_path / "raw", fetch_sites=lambda: (sites, "[]"),
            fetch_latest=lambda o=obs: (o, "[]"), fetch_observations=lambda *a, o=obs, **k: (o, "[]", []))
    df = data.load_measurements(3, source=str(tmp_path), today=date(2026, 11, 5))
    assert data.fast_completeness(df) == data.completeness(storage.read_measurements(tmp_path)) == (7576, 7827)


def test_fast_completeness_empty():
    assert data.fast_completeness(data.empty_measurements()) == (0, 0)

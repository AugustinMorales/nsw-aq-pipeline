"""
Smoke tests for the dashboard page (dashboard/app.py), run with Streamlit's
built-in test runner. They check the page loads without errors, shows its
numbers and charts, responds to the filters, and explains itself when there
is no data or the data can't be loaded. No browser or network needed.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("pandas")
pytest.importorskip("plotly")
st = pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from nsw_pipeline import normalize, storage  # noqa: E402
from tests.conftest import load  # noqa: E402

APP = str(Path(__file__).resolve().parent.parent / "dashboard" / "app.py")


def build_recent_data(data_dir):
    """A full day of real NSW readings, re-dated to yesterday (Sydney standard
    time), so the page always has data in its 31-day window."""
    now = datetime.now(timezone.utc)
    yesterday = (now.astimezone(normalize.AEST) - timedelta(days=1)).date().isoformat()
    sample = [r for r in load("observations_current.json") if normalize.in_scope(r)]
    records = [dict(r, Date=yesterday, Hour=hour) for hour in range(1, 25) for r in sample]
    sites = load("sites.json")
    accepted, _, _ = normalize.normalize(records, sites, now)
    storage.upsert_measurements(accepted, data_dir)
    storage.write_locations(normalize.location_rows(normalize.build_locations(sites)), data_dir)
    storage.append_run({"run_at": normalize.iso_utc(now), "status": "success"}, data_dir)
    return accepted


def open_app(monkeypatch, source):
    monkeypatch.setenv("DATA_BASE_URL", str(source))
    st.cache_resource.clear()  # the page caches its data; start fresh each test
    return AppTest.from_file(APP, default_timeout=60).run()


@pytest.fixture
def app(tmp_path, monkeypatch):
    build_recent_data(tmp_path)
    return open_app(monkeypatch, tmp_path)


def labels(at):
    return [m.label for m in at.metric]


def test_page_loads_without_errors(app):
    assert not app.exception
    assert not app.error
    assert app.title[0].value == "NSW air quality"


def test_headline_numbers_for_sydney_pm25(app):
    assert labels(app) == [
        "Latest hourly average, PM2.5", "Stations reporting",
        "Stations above WHO 24-hour guideline", "Data completeness",
        # pipeline status panel
        "Last successful run", "Runs succeeded", "Latest run",
    ]
    by_label = {m.label: m.value for m in app.metric}
    assert by_label["Latest hourly average, PM2.5"].endswith("µg/m³")
    assert by_label["Data completeness"] == "100.0%"
    assert by_label["Runs succeeded"] == "1 of 1"


def test_charts_and_sections_render(app):
    subheaders = [s.value for s in app.subheader]
    assert "Hourly PM2.5, average across Greater Sydney stations" in subheaders
    assert "24-hour average by station" in subheaders
    assert "Station map" in subheaders
    assert "Pipeline status" in subheaders
    assert len(app.get("plotly_chart")) == 3  # trend, station bars, map
    assert len(app.download_button) == 1


def test_switching_pollutant_uses_ppb_for_gases(app):
    app.segmented_control[0].set_value("no2").run()
    assert not app.exception
    by_label = {m.label: m.value for m in app.metric}
    assert by_label["Latest hourly average, NO₂"].endswith("ppb")
    # No WHO line for gases, so the third number is the highest station instead
    assert "Highest 24-hour average" in by_label


def test_all_stations_shows_more_than_sydney(app):
    def reporting(at):
        return int({m.label: m.value for m in at.metric}["Stations reporting"].split(" of ")[0])
    sydney = reporting(app)
    app.selectbox[0].set_value("All stations").run()
    assert not app.exception
    assert reporting(app) > sydney


def test_period_filter(app):
    app.segmented_control[1].set_value("24 hours").run()
    assert not app.exception
    assert app.metric[0].label == "Latest hourly average, PM2.5"


def test_no_data_shows_a_message(tmp_path, monkeypatch):
    at = open_app(monkeypatch, tmp_path)  # empty folder: no files at all
    assert not at.exception
    assert any("No PM2.5 data for Greater Sydney" in i.value for i in at.info)


def test_unreachable_data_shows_an_error(monkeypatch):
    at = open_app(monkeypatch, "http://127.0.0.1:9/data")  # nothing listens on port 9
    assert not at.exception
    assert any("Couldn't load the data" in e.value for e in at.error)

"""
Regression test on real data: the two NSW responses from 4 November 2026.

These are the raw responses from two pipeline runs 23 minutes apart
(tests/fixtures/nov4/). The second run left out many readings the first had.
This test replays both through the pipeline and checks the behaviour the
project's key decision depends on (SOURCE_NOTES.md, section 7):

- a blank never erases a real reading that was already stored
- no stored value changes when the same reading arrives again
- blanks are counted, not logged as rejected records
- combining runs recovers more readings than either run alone

No network access is needed.
"""
import gzip
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from nsw_pipeline import storage
from nsw_pipeline.report import completeness
from nsw_pipeline.run import run

FIXTURES = Path(__file__).parent / "fixtures"
RUN1 = (FIXTURES / "nov4" / "run1_20261104T230304Z_observations.json.gz",
        datetime(2026, 11, 4, 23, 3, 4, tzinfo=timezone.utc))
RUN2 = (FIXTURES / "nov4" / "run2_20261104T232618Z_observations.json.gz",
        datetime(2026, 11, 4, 23, 26, 18, tzinfo=timezone.utc))


def load_response(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def replay(data_dir, *runs):
    """Run the pipeline on saved responses, in order. Returns each run's summary."""
    sites = json.loads((FIXTURES / "sites.json").read_text(encoding="utf-8"))
    summaries = []
    for path, when in runs:
        observations = load_response(path)
        summaries.append(run(
            now=when, data_dir=data_dir / "data", raw_dir=data_dir / "raw",
            fetch_sites=lambda: (sites, json.dumps(sites)),
            fetch_latest=lambda obs=observations: (obs, "[]"),
            fetch_observations=lambda *args, obs=observations, **kwargs: (obs, "[]", []),
        ))
    return summaries


def rozelle_pm10_hours(data_dir):
    return sorted(m["datetime_to"] for m in storage.read_measurements(data_dir / "data")
                  if m["location_id"] == "nsw-39" and m["parameter"] == "pm10")


@pytest.fixture(scope="module")
def both_runs(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("both")
    return data_dir, replay(data_dir, RUN1, RUN2)


def test_fixtures_are_the_real_responses():
    first, second = load_response(RUN1[0]), load_response(RUN2[0])
    assert len(first) == len(second) == 13056


def test_second_run_had_far_more_blanks(both_runs):
    _, (first, second) = both_runs
    assert (first["accepted"], first["blank"]) == (7370, 1606)
    assert (second["accepted"], second["blank"]) == (5193, 3783)


def test_blanks_are_not_rejected_records(both_runs):
    data_dir, summaries = both_runs
    assert [s["rejected"] for s in summaries] == [0, 0]
    assert not (data_dir / "data" / "rejected").exists()


def test_future_hours_are_skipped(both_runs):
    # The API returns all of today's hours; those not yet ended come back blank
    _, summaries = both_runs
    assert [s["skipped"] for s in summaries] == [4080, 4080]


def test_repeated_readings_never_change(both_runs):
    # Wherever both runs had a value it was identical, so nothing is "updated"
    _, (_, second) = both_runs
    assert second["updated"] == 0
    assert second["unchanged"] == 4987


def test_blanks_never_erase_stored_readings(both_runs):
    data_dir, (_, second) = both_runs
    stored = storage.read_measurements(data_dir / "data")
    assert len(stored) == 7370 + second["new"] == 7576


def test_rozelle_pm10_keeps_31_of_33_hours(both_runs, tmp_path):
    # The poster's example: Run 2 alone has 16 hours; together the runs keep 31
    data_dir, _ = both_runs
    hours = rozelle_pm10_hours(data_dir)
    assert len(hours) == 31
    assert (hours[0], hours[-1]) == ("2026-11-03T15:00:00Z", "2026-11-04T22:00:00Z")

    replay(tmp_path, RUN2)
    assert len(rozelle_pm10_hours(tmp_path)) == 16


def test_combining_runs_raises_completeness(both_runs, tmp_path):
    data_dir, _ = both_runs
    filled, expected = completeness(storage.read_measurements(data_dir / "data"))
    assert round(filled / expected, 3) == 0.968

    replay(tmp_path, RUN2)
    filled2, expected2 = completeness(storage.read_measurements(tmp_path / "data"))
    assert filled2 / expected2 < 0.70  # Run 2 alone: about 69%

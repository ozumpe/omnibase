"""The landing page's sensors view (OMNI-332): lags, coverage and rules, never a value."""

from __future__ import annotations

import datetime
import json
import pathlib
from typing import Any

import pytest

import scripts.export_sensors as export
from sis import sensor_trace, site_export
from sis.adapters_real import (
    EASTERN,
    EIA_RULES,
    EIA_SERIES,
    EIA_STOCK_RULES,
    EIA_STOCK_SERIES,
    EIA_SUPPLY_SERIES,
    eia_published,
)
from sis.paths import PROJECT_ROOT
from sis.sensor_input import SourceRules
from sis.sensor_trace import Fetched
from sis.site_export import (
    FEEDS,
    KEPT_SERIES,
    LICENSED_SERIES,
    MAP_SERIES,
    ExportRefused,
    FirstSeen,
    assumed_lag,
    first_seen,
    sensors_view,
)

SITE = PROJECT_ROOT / "site"
UTC = datetime.UTC
RETAIL = "PET.EMM_EPMRR_PTE_SCA_DPG.W"
LA_SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
STOCKS = "PET.WGTSTP51.W"
VALUE = 4.321
Lines = list[dict[str, Any]]


def _monday(day: int) -> datetime.datetime:
    return datetime.datetime(2026, 12, day, tzinfo=EASTERN)


def _capture(prior: Lines, at: datetime.datetime, values: dict[datetime.datetime, float], *,
             series: str = RETAIL, unit: str = "Dollars per Gallon",
             rules: SourceRules = EIA_RULES) -> Lines:
    declared = {**EIA_STOCK_SERIES, **EIA_SERIES}
    return prior + sensor_trace.capture_lines(
        prior, [Fetched(series, unit, list(values.items()))], rules,
        capture=f"c{len(prior)}", fetched_at=at,
        published=lambda s, period: eia_published(s, period, declared), provenance={})


def _trace() -> Lines:
    """A backfill, then a new week seen three days late, then a revision of it."""
    first = _capture([], datetime.datetime(2026, 12, 10, 5, tzinfo=UTC), {_monday(7): VALUE})
    both = {_monday(7): VALUE, _monday(14): VALUE}
    second = _capture(first, datetime.datetime(2026, 12, 17, 5, tzinfo=UTC), both)
    return _capture(second, datetime.datetime(2026, 12, 24, 5, tzinfo=UTC),
                    {**both, _monday(14): VALUE + 0.1})


def _view(seen: FirstSeen | None = None, beside: tuple[FirstSeen, ...] = ()) -> dict[str, Any]:
    return sensors_view(seen or first_seen(_trace(), EIA_RULES), beside,
                        generated_at="2026-12-27T00:00:00+00:00")


def _feed(data: dict[str, Any], key: str) -> dict[str, Any]:
    return next(feed for feed in data["feeds"] if feed["key"] == key)


def test_only_a_watched_value_has_a_lag_and_a_revision_is_no_first_sight() -> None:
    seen = first_seen(_trace(), EIA_RULES)
    assert seen.days == {RETAIL: (3.0,)}      # not the backfill, not the revision
    assert len(seen.captures) == 3


def test_a_trace_the_door_refuses_gives_no_lag() -> None:
    lines = _trace()
    next(line for line in lines if line["kind"] == "reading")["value"] = 5000.0
    with pytest.raises(sensor_trace.TraceRefused):
        first_seen(lines, EIA_RULES)


def test_the_assumed_lag_is_the_adapters_own() -> None:
    assert assumed_lag(RETAIL, "weekly") == (2.7, 2.7)
    assert assumed_lag(STOCKS, "weekly") == (6.7, 6.7)
    assert assumed_lag("PET.MTTUPUS1.M", "monthly") == (65.7, 65.7)
    # Monday's price on Thursday, Tuesday's on the Thursday of the next week.
    assert assumed_lag(LA_SPOT, "daily") == (3.7, 9.7)


def test_every_declared_series_is_in_one_feed() -> None:
    shown = [series for feed in FEEDS for series in feed.series]
    assert sorted(shown) == sorted(
        {*EIA_SERIES, *EIA_STOCK_SERIES, *EIA_SUPPLY_SERIES, *MAP_SERIES})


def test_a_series_nobody_described_stops_the_export(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(site_export, "KEPT_SERIES",
                        {**KEPT_SERIES, "PET.NEW.W": KEPT_SERIES[STOCKS]})
    with pytest.raises(ExportRefused, match="PET.NEW.W"):
        _view()


def test_a_feed_carries_its_lag_and_its_rules() -> None:
    data = _view()
    retail = _feed(data, "retail")
    assert retail["seen"] == {"values": 1, "min": 3.0, "median": 3.0, "max": 3.0}
    assert retail["assumed"] == [2.7, 2.7]
    california = next(row for row in retail["series"] if row["id"] == RETAIL)
    assert california == {"id": RETAIL, "name": "California", "level": "state",
                          "unit": "Dollars per Gallon", "low": 0.5, "high": 15.0}
    assert _feed(data, "supply")["seen"] is None      # nothing watched yet
    assert _feed(data, "map")["assumed"] is None      # in no trace
    assert data["captures"] == {"count": 3, "first": "2026-12-10", "last": "2026-12-24"}


def test_levels_count_every_series_once() -> None:
    levels = {level["name"]: (level["kept"], level["page"]) for level in _view()["levels"]}
    assert levels == {"Nation": (13, 1), "Region": (28, 5), "Subregion": (4, 3),
                      "State": (1, 9), "City or hub": (4, 10)}
    assert sum(kept for kept, _ in levels.values()) == len(KEPT_SERIES)
    # One of the map's series is kept in the exams' trace too, and counts there (OMNI-364).
    assert sum(page for _, page in levels.values()) == len(set(MAP_SERIES) - set(KEPT_SERIES))


def test_a_series_two_traces_hold_counts_from_the_exams_trace() -> None:
    now = datetime.datetime(2026, 12, 24, tzinfo=UTC)
    data = _view(FirstSeen((now,), {STOCKS: (7.0,)}),
                 (FirstSeen((now,), {STOCKS: (9.0,), "PET.WGTSTUS1.W": (8.0,)}),))
    assert _feed(data, "west_coast_stocks")["seen"]["max"] == 7.0
    assert _feed(data, "stocks")["seen"]["median"] == 8.0


def test_no_capture_no_view() -> None:
    with pytest.raises(ExportRefused, match="no capture"):
        _view(FirstSeen((), {}))


def test_the_licensed_series_is_a_line_without_its_id_and_no_value_goes_out() -> None:
    day = _monday(14)
    first = _capture([], datetime.datetime(2026, 12, 10, tzinfo=UTC), {_monday(7): 2.345},
                     series=LA_SPOT)
    lines = _capture(first, datetime.datetime(2026, 12, 17, tzinfo=UTC),
                     {_monday(7): 2.345, day: 2.346}, series=LA_SPOT)
    text = json.dumps(data := _view(first_seen(lines, EIA_RULES)))
    spot = _feed(data, "spot")
    assert spot["licensed"] and spot["seen"]["values"] == 1
    assert [row["id"] for row in spot["series"]] == [None]
    assert "2.34" not in text and not any(series in text for series in LICENSED_SERIES)


# --- the script and the page ------------------------------------------------------------


def test_the_script_reads_the_traces_and_keeps_a_longer_record(
        tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    trace, out = tmp_path / "eia.jsonl", tmp_path / "sensors.json"

    def write(path: pathlib.Path, lines: Lines) -> None:
        path.write_text("".join(json.dumps(line, sort_keys=True) + "\n" for line in lines),
                        encoding="utf-8")

    args = ["--trace", str(trace), "--out", str(out)]
    assert export.main(args) == 1 and not out.exists()       # no trace, no page data
    write(trace, _trace())
    friday = datetime.datetime(2026, 12, 11, tzinfo=EASTERN)
    beside = _capture([], datetime.datetime(2026, 12, 10, tzinfo=UTC),
                      {friday - datetime.timedelta(days=7): 220_000}, series="PET.WGTSTUS1.W",
                      unit="Thousand Barrels", rules=EIA_STOCK_RULES)
    write(tmp_path / "eia_stocks.jsonl", _capture(
        beside, datetime.datetime(2026, 12, 18, 5, tzinfo=UTC), {friday: 221_000},
        series="PET.WGTSTUS1.W", unit="Thousand Barrels", rules=EIA_STOCK_RULES))
    assert export.main(args) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert _feed(data, "stocks")["seen"]["median"] == 7.0
    held = out.read_bytes()
    # The exams' trace alone would wipe the lag the stocks' trace showed.
    (tmp_path / "eia_stocks.jsonl").rename(tmp_path / "away.jsonl")
    capsys.readouterr()
    assert export.main(args) == 1 and out.read_bytes() == held
    assert "(0 of 1). Put eia_stocks.jsonl" in capsys.readouterr().err
    (tmp_path / "away.jsonl").rename(tmp_path / "eia_stocks.jsonl")
    assert export.main(args) == 0
    held = out.read_bytes()
    write(trace, _capture([], datetime.datetime(2026, 12, 10, tzinfo=UTC), {_monday(7): VALUE}))
    capsys.readouterr()
    assert export.main(args) == 1 and out.read_bytes() == held
    assert "fewer than the 3 already shown" in capsys.readouterr().err


def test_the_committed_view_matches_what_the_adapters_declare() -> None:
    """A new or changed series needs ``scripts/export_sensors.py`` run again."""
    committed = json.loads((SITE / "data" / "sensors.json").read_text(encoding="utf-8"))
    built = _view()
    site_export.check_public(committed)
    assert committed["levels"] == built["levels"]
    for held, now in zip(committed["feeds"], built["feeds"], strict=True):
        assert {**held, "seen": None} == {**now, "seen": None}
        assert set(held["seen"] or {}) <= {"values", "min", "median", "max"}


def test_the_page_shows_the_view_without_html() -> None:
    script = (SITE / "sensors.js").read_text(encoding="utf-8")
    page = (SITE / "index.html").read_text(encoding="utf-8")
    assert "innerHTML" not in script and "insertAdjacentHTML" not in script
    assert 'id="panel-sensors"' in page and 'src="sensors.js"' in page
    for use in {feed.use for feed in FEEDS}:
        assert f"{use}: " in script

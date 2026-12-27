"""Weekly gasoline and crude stocks (OMNI-328): a trace of their own, and the page's panel."""

from __future__ import annotations

import datetime
import json
import pathlib
import zipfile
from typing import Any

import pytest

import sis.adapters_real as eia
from sis import sensor_trace
from sis.adapters_real import (
    EASTERN,
    EIA_BULK_URL,
    EIA_RULES,
    EIA_SERIES,
    EIA_STOCK_SERIES,
    EIA_STOCKS_TRACE,
    EIA_TRACE,
    EIABulk,
    EIASensor,
    SharedBulk,
)
from sis.clock import ReplayClock
from sis.paths import PROJECT_ROOT
from sis.ports import Reading, TimeAxis
from sis.site_export import (
    LICENSED_SERIES,
    STOCK_PLACES,
    ExportRefused,
    check_stocks,
    stock_panel,
)

SITE = PROJECT_ROOT / "site"
UTC = datetime.UTC
LA_SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
US_GASOLINE = "PET.WGTSTUS1.W"
SPR = "PET.WCSSTUS1.W"
PADD5 = "PET.WGTSTP51.W"
FIRST = datetime.datetime(2026, 12, 24, 20, tzinfo=UTC)
# A plausible level for every series: the middle of its declared range.
LEVELS = {series: (spec.rule.minimum + spec.rule.maximum) / 2
          for series, spec in EIA_STOCK_SERIES.items()}


def _zip(path: pathlib.Path, levels: dict[str, float]) -> pathlib.Path:
    lines = [{"series_id": sid, "units": "Thousand Barrels",
              "data": [["20261218", value], ["20261211", value + 10]]}
             for sid, value in levels.items()]
    lines.append({"series_id": LA_SPOT, "units": "Dollars per Gallon",
                  "data": [["20261214", 2.1]]})
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("PET.txt", "".join(
            json.dumps(line, separators=(",", ":")) + "\n" for line in lines))
    return path


class _Download:
    """A download that counts how often it is asked."""

    def __init__(self, levels: dict[str, float]) -> None:
        self.levels, self.calls = levels, 0

    def __call__(self, directory: pathlib.Path) -> EIABulk:
        self.calls += 1
        path = _zip(directory / "PET.zip", self.levels)
        return EIABulk(path, EIA_BULK_URL, "ab" * 32, path.stat().st_size)


def _stocks(tmp_path: pathlib.Path, fetch: Any) -> EIASensor:
    return EIASensor(tmp_path / "eia_stocks.jsonl", series=EIA_STOCK_SERIES, fetch=fetch,
                     clock=ReplayClock(FIRST))


# --- the sensor ----------------------------------------------------------------------


def test_the_stocks_are_public_and_never_join_the_models_inputs() -> None:
    # An exam is built from every series in EIA_SERIES: a stock added there
    # would change its inputs. PADD 5 gasoline was there before.
    assert set(EIA_STOCK_SERIES) & set(EIA_SERIES) == {PADD5}
    assert all(spec.redistributable for spec in EIA_STOCK_SERIES.values())
    assert not set(EIA_STOCK_SERIES) & LICENSED_SERIES
    assert EIA_STOCKS_TRACE != EIA_TRACE and EIA_STOCKS_TRACE.parent == EIA_TRACE.parent


def test_a_stock_is_taken_as_out_after_the_wednesday_release(tmp_path: pathlib.Path) -> None:
    sensor = _stocks(tmp_path, _Download(LEVELS))
    report = sensor.capture()
    assert (report.appended, report.refused, report.missing) == (2 * len(LEVELS), 0, ())
    found = sensor.read(datetime.datetime(2026, 12, 1, tzinfo=UTC),
                        datetime.datetime(2027, 1, 1, tzinfo=UTC), by=TimeAxis.EVENT)
    assert {r.series for r in found} == set(EIA_STOCK_SERIES)   # and no spot price
    older = [r for r in found if r.event_time.date() == datetime.date(2026, 12, 11)]
    # The week ending Friday 11 Dec: out Wednesday 16 Dec, taken as Thursday 5 p.m.
    assert {r.known_at for r in older} == {datetime.datetime(2026, 12, 17, 17, tzinfo=EASTERN)}


def test_a_stock_outside_its_range_is_refused(tmp_path: pathlib.Path) -> None:
    report = _stocks(tmp_path, _Download({**LEVELS, SPR: 5.0e9})).capture()
    assert report.refused == 2 and report.counts[SPR]["readings"] == 0


def test_the_models_trace_does_not_change_with_the_stocks(tmp_path: pathlib.Path) -> None:
    fetch = _Download(LEVELS)
    sensor = EIASensor(tmp_path / "eia.jsonl", fetch=fetch, clock=ReplayClock(FIRST))
    sensor.capture()
    lines = sensor_trace.load(sensor.trace)
    assert {line["series"] for line in lines if line["kind"] == "reading"} == {PADD5, LA_SPOT}
    sensor_trace.read_back(lines, EIA_RULES)


def test_one_download_serves_both_traces(tmp_path: pathlib.Path) -> None:
    download = _Download(LEVELS)
    shared = SharedBulk(tmp_path, download)
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        assert shared(tmp_path / name).path.parent == tmp_path
    assert download.calls == 1


def test_a_failed_stock_capture_leaves_the_eia_capture(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    import scripts.capture_sensor as capture

    monkeypatch.setattr(capture, "EIA_STOCKS_TRACE", tmp_path / "eia_stocks.jsonl")
    capture.stocks(_Download(LEVELS))
    assert "eia_stocks.jsonl" in capsys.readouterr().out

    def broken(directory: pathlib.Path) -> EIABulk:
        raise eia.EIAFormatError("not EIA's file")

    capture.stocks(broken)   # printed, never raised
    assert "the EIA capture is kept: EIAFormatError" in capsys.readouterr().err


# --- the panel ------------------------------------------------------------------------


def _reading(series: str, day: datetime.date, value: float, *, known: int = 0) -> Reading:
    when = datetime.datetime.combine(day, datetime.time(), tzinfo=UTC)
    return Reading(source="eia", series=series, value=value, unit="Thousand Barrels",
                   event_time=when, known_at=when + datetime.timedelta(days=6 + known))


def _panel(readings: list[Reading], **kwargs: int) -> dict[str, Any]:
    return stock_panel(readings, generated_at="2026-12-27T00:00:00+00:00",
                       attribution="Source: U.S. Energy Information Administration (Dec 2026)",
                       **kwargs)


def test_every_stock_series_has_a_place_on_the_panel() -> None:
    assert set(STOCK_PLACES) == set(EIA_STOCK_SERIES)
    assert {place.product for place in STOCK_PLACES.values()} == {"gasoline", "crude"}


def test_weeks_follow_us_gasoline_and_the_latest_vintage_wins() -> None:
    weeks = [datetime.date(2026, 12, 4) + datetime.timedelta(days=7 * i) for i in range(3)]
    data = _panel([*(_reading(US_GASOLINE, week, 227_000 + i) for i, week in enumerate(weeks)),
                   _reading(SPR, weeks[1], 263_000), _reading(SPR, weeks[1], 263_108, known=7)],
                  weeks_shown=2)
    assert data["weeks"] == ["2026-12-11", "2026-12-18"]
    places = {place["series"]: place for place in data["places"]}
    assert places[US_GASOLINE]["values"] == [227_001, 227_002]
    assert places[SPR]["values"] == [263_108, None]
    assert places[SPR]["name"] == "Strategic Petroleum Reserve"


def test_the_panel_refuses_any_other_series() -> None:
    week = datetime.date(2026, 12, 18)
    with pytest.raises(ExportRefused, match="not a stock series"):
        _panel([_reading(US_GASOLINE, week, 227_000), _reading(LA_SPOT, week, 2.1)])
    with pytest.raises(ExportRefused, match="no U.S. gasoline stocks"):
        _panel([_reading(SPR, week, 263_000)])
    data = _panel([_reading(US_GASOLINE, week, 227_000)])
    data["places"].append({"series": "PET.OTHER.W", "values": [1]})
    with pytest.raises(ExportRefused, match="PET.OTHER.W"):
        check_stocks(data)


def test_the_export_script_writes_the_panel_from_a_bulk_file(tmp_path: pathlib.Path) -> None:
    import scripts.export_stocks as export

    bulk, out = _zip(tmp_path / "PET.zip", LEVELS), tmp_path / "stocks.json"
    assert export.main(["--bulk", str(bulk), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert json.loads(text)["weeks"] == ["2026-12-11", "2026-12-18"]
    assert LA_SPOT not in text


@pytest.mark.parametrize("levels, extra", [
    ({US_GASOLINE: 227_000.0}, []),              # the other series are missing
    ({**LEVELS, SPR: 5.0e9}, []),                # implausible
    (LEVELS, ["--max-age-days", "1"]),           # too old
], ids=["missing", "implausible", "old"])
def test_the_export_script_writes_nothing_it_cannot_stand_behind(
        tmp_path: pathlib.Path, levels: dict[str, float], extra: list[str]) -> None:
    import scripts.export_stocks as export

    bulk, out = _zip(tmp_path / "PET.zip", levels), tmp_path / "stocks.json"
    assert export.main(["--bulk", str(bulk), "--out", str(out), *extra]) == 1
    assert not out.exists()


def test_the_committed_panel_data_is_public_and_complete() -> None:
    data = json.loads((SITE / "data" / "stocks.json").read_text(encoding="utf-8"))
    check_stocks(data)
    assert {place["series"] for place in data["places"]} == set(STOCK_PLACES)
    assert all(len(place["values"]) == len(data["weeks"]) for place in data["places"])


def test_the_panel_script_reads_only_its_own_data_file() -> None:
    script = (SITE / "stocks.js").read_text(encoding="utf-8")
    assert 'fetch("data/stocks.json"' in script and script.count("fetch(") == 1
    assert "innerHTML" not in script
    assert '<script src="stocks.js"></script>' in (SITE / "index.html").read_text(encoding="utf-8")
    assert 'stocks: "map"' in (SITE / "tabs.js").read_text(encoding="utf-8")


def test_the_pages_workflow_refreshes_the_stocks_from_the_maps_download() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    triggers, steps = workflow.split("steps:", 1)
    assert "- scripts/export_stocks.py" in triggers
    refresh = steps.index("scripts/export_stocks.py --max-age-days")
    assert steps.index("--keep-bulk") < refresh < steps.index("upload-pages-artifact")

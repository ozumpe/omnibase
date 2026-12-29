"""Monthly movements and the supply balance (OMNI-329): their own trace, and the page's card."""

from __future__ import annotations

import datetime
import json
import pathlib
import zipfile
from typing import Any

import pytest

from sis import sensor_trace
from sis.adapters_real import (
    EASTERN,
    EIA_BULK_URL,
    EIA_RULES,
    EIA_SERIES,
    EIA_STOCK_SERIES,
    EIA_STOCKS_TRACE,
    EIA_SUPPLY_SERIES,
    EIA_SUPPLY_TRACE,
    EIA_TRACE,
    EIABulk,
    EIASensor,
    eia_month,
    eia_period,
    eia_published,
)
from sis.clock import ReplayClock
from sis.paths import PROJECT_ROOT
from sis.ports import Reading, TimeAxis
from sis.site_export import (
    BALANCE,
    FLOWS,
    LICENSED_SERIES,
    REGIONS,
    ExportRefused,
    check_supply,
    supply_card,
)

SITE = PROJECT_ROOT / "site"
UTC = datetime.UTC
LA_SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
SUPPLIED = "PET.MTTUPUS1.M"
IMPORTS = "PET.MTTIMUS1.M"
GULF_TO_EAST = "PET.MTTMXP1P31.M"
WEST_TO_EAST = "PET.MTTMXP1P51.M"
FIRST = datetime.datetime(2026, 12, 24, 20, tzinfo=UTC)
SEPTEMBER = datetime.date(2026, 9, 30)
# EIA's own totals for September 2026: they add up exactly.
TOTALS = {"PET.MTTFPUS1.M": 664_846, IMPORTS: 234_294, "PET.M_EP00_YNP_NUS_MBBL.M": 42_949,
          "PET.MTTRPUS1.M": 587_790, "PET.MTTRIUS1.M": 561_222, "PET.MTTUA_NUS_1.M": 508,
          SUPPLIED: 618_346, "PET.MTTEXUS1.M": 360_530, "PET.MTTSCUS1.M": -9_711}
LEVELS: dict[str, float] = {**dict.fromkeys(FLOWS, 2_000), **TOTALS}


def _zip(path: pathlib.Path, levels: dict[str, float]) -> pathlib.Path:
    lines = [{"series_id": sid, "units": "Thousand Barrels",
              "data": [["202609", value], ["202608", value]]} for sid, value in levels.items()]
    lines.append({"series_id": LA_SPOT, "units": "Dollars per Gallon",
                  "data": [["20261214", 2.1]]})
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("PET.txt", "".join(
            json.dumps(line, separators=(",", ":")) + "\n" for line in lines))
    return path


def _fetch(levels: dict[str, float]) -> Any:
    def fetch(directory: pathlib.Path) -> EIABulk:
        path = _zip(directory / "PET.zip", levels)
        return EIABulk(path, EIA_BULK_URL, "ab" * 32, path.stat().st_size)
    return fetch


def _sensor(tmp_path: pathlib.Path, levels: dict[str, float]) -> EIASensor:
    return EIASensor(tmp_path / "eia_supply.jsonl", series=EIA_SUPPLY_SERIES,
                     fetch=_fetch(levels), clock=ReplayClock(FIRST))


# --- the sensor ----------------------------------------------------------------------


def test_the_supply_series_are_public_and_never_join_another_trace() -> None:
    assert not set(EIA_SUPPLY_SERIES) & (set(EIA_SERIES) | set(EIA_STOCK_SERIES))
    assert not set(EIA_SUPPLY_SERIES) & LICENSED_SERIES
    assert all(spec.redistributable for spec in EIA_SUPPLY_SERIES.values())
    assert len({EIA_TRACE, EIA_STOCKS_TRACE, EIA_SUPPLY_TRACE}) == 3


@pytest.mark.parametrize("raw, day", [
    ("202609", (2026, 9, 30)), ("202602", (2026, 2, 28)), ("202402", (2024, 2, 29)),
    ("202612", (2026, 12, 31)),
])
def test_a_month_is_dated_at_its_last_day(raw: str, day: tuple[int, int, int]) -> None:
    assert eia_month(raw) == datetime.datetime(*day, tzinfo=EASTERN)


@pytest.mark.parametrize("raw", ["202613", "202600", "999912", "20260930", "2026-09", None, 202609])
def test_what_names_no_month_goes_to_the_door_as_sent(raw: object) -> None:
    assert eia_month(raw) == raw


def test_a_weekly_series_never_takes_a_month_for_a_date() -> None:
    assert eia_period("202609") == "202609"


@pytest.mark.parametrize("month, released", [
    ("202609", (2026, 11, 30)), ("202605", (2026, 7, 31)),    # EIA's own update stamps
    ("202512", (2026, 2, 27)), ("202606", (2026, 8, 31)),     # the last working day
])
def test_a_month_is_taken_as_out_after_its_release(
        month: str, released: tuple[int, int, int]) -> None:
    period = eia_month(month)
    assert isinstance(period, datetime.datetime)
    out = eia_published(SUPPLIED, period, EIA_SUPPLY_SERIES)
    late = out.date() - datetime.date(*released)
    assert datetime.timedelta(days=2) <= late <= datetime.timedelta(days=8)


def test_a_capture_holds_every_series_and_no_replay_sees_a_month_early(
        tmp_path: pathlib.Path) -> None:
    sensor = _sensor(tmp_path, LEVELS)
    report = sensor.capture()
    assert (report.appended, report.refused, report.missing) == (2 * len(LEVELS), 0, ())
    found = sensor.read(datetime.datetime(2026, 1, 1, tzinfo=UTC),
                        datetime.datetime(2026, 12, 1, tzinfo=UTC), by=TimeAxis.KNOWN)
    # On 1 December, September's figures are one day old and not yet assumed out.
    assert {r.event_time.date() for r in found} == {datetime.date(2026, 8, 31)}
    assert {r.series for r in found} == set(EIA_SUPPLY_SERIES)   # and no spot price


def test_a_figure_outside_its_range_is_refused(tmp_path: pathlib.Path) -> None:
    report = _sensor(tmp_path, {**LEVELS, GULF_TO_EAST: -5}).capture()
    assert report.refused == 2 and report.counts[GULF_TO_EAST]["readings"] == 0


def test_the_models_trace_does_not_change_with_the_supply_series(tmp_path: pathlib.Path) -> None:
    sensor = EIASensor(tmp_path / "eia.jsonl", fetch=_fetch(LEVELS), clock=ReplayClock(FIRST))
    sensor.capture()
    lines = sensor_trace.load(sensor.trace)
    assert {line["series"] for line in lines if line["kind"] == "reading"} == {LA_SPOT}
    sensor_trace.read_back(lines, EIA_RULES)


def test_a_failed_supply_capture_leaves_the_eia_capture(
        tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    import scripts.capture_sensor as capture

    monkeypatch.setattr(capture, "EIA_SUPPLY_TRACE", tmp_path / "eia_supply.jsonl")
    capture.supply(_fetch(LEVELS))
    assert "supply trace: " in capsys.readouterr().out

    def broken(directory: pathlib.Path) -> EIABulk:
        raise OSError("no network")

    capture.supply(broken)   # printed, never raised
    assert "supply capture failed, the EIA capture is kept: OSError" in capsys.readouterr().err


# --- the card -------------------------------------------------------------------------


def _reading(series: str, value: float, day: datetime.date = SEPTEMBER, *,
             known: int = 0) -> Reading:
    when = datetime.datetime.combine(day, datetime.time(), tzinfo=UTC)
    return Reading(source="eia", series=series, value=value, unit="Thousand Barrels",
                   event_time=when, known_at=when + datetime.timedelta(days=65 + known))


def _card(readings: list[Reading], **kwargs: int) -> dict[str, Any]:
    return supply_card(readings, generated_at="2026-12-27T00:00:00+00:00",
                       attribution="Source: U.S. Energy Information Administration (Nov 2026)",
                       **kwargs)


def _month(day: datetime.date = SEPTEMBER) -> list[Reading]:
    return [_reading(series, value, day) for series, value in TOTALS.items()]


def test_every_supply_series_is_on_the_card_once() -> None:
    assert set(FLOWS) | set(BALANCE) == set(EIA_SUPPLY_SERIES)
    assert not set(FLOWS) & set(BALANCE)
    # The id says who received from whom, and the table says from and to.
    for series, (source, to) in FLOWS.items():
        assert series == f"PET.MTTMXP{to}P{source}1.M" and {source, to} <= set(REGIONS)


def test_a_flow_without_a_figure_shows_nothing_and_the_latest_vintage_wins() -> None:
    august = datetime.date(2026, 8, 31)
    data = _card([*_month(august), *_month(), _reading(GULF_TO_EAST, 100_000),
                  _reading(GULF_TO_EAST, 108_492, known=30), _reading(WEST_TO_EAST, 0, august)])
    assert data["months"] == ["2026-08-31", "2026-09-30"]
    flows = {flow["series"]: flow for flow in data["flows"]}
    assert flows[GULF_TO_EAST]["values"] == [None, 108_492]
    assert (flows[GULF_TO_EAST]["from"], flows[GULF_TO_EAST]["to"]) == (3, 1)
    assert flows[WEST_TO_EAST]["values"] == [0, None]      # nothing moved, and nothing said
    assert _card([*_month(august), *_month()], months_shown=1)["months"] == ["2026-09-30"]


def test_a_balance_that_does_not_add_up_or_lacks_a_part_is_refused() -> None:
    with pytest.raises(ExportRefused, match="2026-09-30: supply and its use differ by 500"):
        _card([*_month(), _reading(IMPORTS, TOTALS[IMPORTS] + 500, known=1)])
    with pytest.raises(ExportRefused, match=f"no figure for {IMPORTS}"):
        _card([r for r in _month() if r.series != IMPORTS])


def test_the_card_refuses_any_other_series() -> None:
    with pytest.raises(ExportRefused, match="not a supply series"):
        _card([*_month(), _reading(LA_SPOT, 2.1)])
    with pytest.raises(ExportRefused, match="no U.S. product supplied"):
        _card([_reading(GULF_TO_EAST, 1)])
    data = _card(_month())
    data["flows"].append({"series": "PET.OTHER.M", "values": [1]})
    with pytest.raises(ExportRefused, match="PET.OTHER.M"):
        check_supply(data)


def test_the_export_script_writes_the_card_from_a_bulk_file(tmp_path: pathlib.Path) -> None:
    import scripts.export_supply as export

    bulk, out = _zip(tmp_path / "PET.zip", LEVELS), tmp_path / "supply.json"
    assert export.main(["--bulk", str(bulk), "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert json.loads(text)["months"] == ["2026-08-31", "2026-09-30"]
    assert LA_SPOT not in text


@pytest.mark.parametrize("levels, extra", [
    ({SUPPLIED: 618_346.0}, []),                 # the other series are missing
    ({**LEVELS, GULF_TO_EAST: 5.0e9}, []),       # implausible
    ({**LEVELS, IMPORTS: 200_000}, []),          # does not add up
    (LEVELS, ["--max-age-days", "1"]),           # too old
], ids=["missing", "implausible", "unbalanced", "old"])
def test_the_export_script_writes_nothing_it_cannot_stand_behind(
        tmp_path: pathlib.Path, levels: dict[str, float], extra: list[str]) -> None:
    import scripts.export_supply as export

    bulk, out = _zip(tmp_path / "PET.zip", levels), tmp_path / "supply.json"
    assert export.main(["--bulk", str(bulk), "--out", str(out), *extra]) == 1
    assert not out.exists()


def test_the_committed_card_data_is_public_and_complete() -> None:
    data = json.loads((SITE / "data" / "supply.json").read_text(encoding="utf-8"))
    check_supply(data)
    assert {flow["series"] for flow in data["flows"]} == set(FLOWS)
    assert all(len(row["values"]) == len(data["months"])
               for row in [*data["flows"], *data["balance"]])


def test_the_card_script_reads_only_its_own_files_and_knows_every_total() -> None:
    script = (SITE / "supply.js").read_text(encoding="utf-8")
    assert '["data/supply.json", "data/us-states.json"]' in script and script.count("fetch(") == 1
    assert "innerHTML" not in script
    assert all(f"v.{item.key}" in script for item in BALANCE.values())
    assert '<script src="supply.js"></script>' in (SITE / "index.html").read_text(encoding="utf-8")
    assert 'supply: "map"' in (SITE / "tabs.js").read_text(encoding="utf-8")


def test_every_state_on_the_map_is_in_one_region() -> None:
    script = (SITE / "supply.js").read_text(encoding="utf-8")
    block = script.split("const STATES = {", 1)[1].split("};", 1)[0]
    listed = [state for line in block.split('"')[1::2] for state in line.split()]
    shapes = json.loads((SITE / "data" / "us-states.json").read_text(encoding="utf-8"))
    assert sorted(listed) == sorted(shape["id"] for shape in shapes["states"])


def test_the_pages_workflow_refreshes_the_card_from_the_maps_download() -> None:
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    triggers, steps = workflow.split("steps:", 1)
    assert "- scripts/export_supply.py" in triggers
    refresh = steps.index("scripts/export_supply.py --max-age-days")
    assert steps.index("--keep-bulk") < refresh < steps.index("upload-pages-artifact")


def test_supply_balance_yoy_handles_sign_flips() -> None:
    # OMNI-386 (L112): drawBalance matches stock_change and adjustment across
    # both sides so sign flips vs 12 months earlier still render a signed YoY delta.
    import shutil
    import subprocess

    script = (SITE / "supply.js").read_text(encoding="utf-8")
    assert "beforeOther" in script and "-beforeOther[key]" in script
    node_bin = shutil.which("node")
    if node_bin is None:
        return
    # Run sides() + cross-side YoY lookup in Node against a 13-month synthetic dataset
    # where stock_change flips from +100 (build/out) to -50 (draw/into).
    probe = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const m = src.match(/function sides\(data, index\)[\s\S]*?\n  \}/);
if (!m) throw new Error("sides() not found");
const sides = eval("(" + m[0] + ")");
const zeros = Array(13).fill(1000);
const stock = [100, ...Array(11).fill(0), -50];
const adj = [-30, ...Array(11).fill(0), 20];
const data = {
  months: Array.from({length: 13}, (_, i) => `2025-${String(i + 1).padStart(2, "0")}`),
  balance: [
    {key: "field_production", values: zeros},
    {key: "imports", values: zeros},
    {key: "biofuels", values: zeros},
    {key: "refinery_output", values: zeros},
    {key: "refinery_input", values: zeros},
    {key: "product_supplied", values: zeros},
    {key: "exports", values: zeros},
    {key: "stock_change", values: stock},
    {key: "adjustment", values: adj},
  ],
};
const now = sides(data, -1), then = sides(data, -13);
const beforeSame = Object.fromEntries(then.into.map(([k, , v]) => [k, v]));
const beforeOther = Object.fromEntries(then.out.map(([k, , v]) => [k, v]));
const stockEntry = now.into.find(([k]) => k === "stock");
const adjEntry = now.into.find(([k]) => k === "adj");
const sPrev = stockEntry[0] in beforeSame ? beforeSame[stockEntry[0]] : -beforeOther[stockEntry[0]];
const aPrev = adjEntry[0] in beforeSame ? beforeSame[adjEntry[0]] : -beforeOther[adjEntry[0]];
if (stockEntry[2] - sPrev !== 150) throw new Error("bad stock YoY: " + (stockEntry[2] - sPrev));
if (adjEntry[2] - aPrev !== 50) throw new Error("bad adj YoY: " + (adjEntry[2] - aPrev));
"""
    done = subprocess.run([node_bin, "-e", probe, str(SITE / "supply.js")],
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr

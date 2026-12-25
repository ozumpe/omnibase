"""The landing page's price map (OMNI-318): its own public series only, finest area wins."""

from __future__ import annotations

import datetime
import json
import pathlib
import zipfile

import pytest

from sis.paths import PROJECT_ROOT
from sis.ports import Reading
from sis.site_export import (
    LICENSED_SERIES,
    MAP_AREAS,
    MAP_SERIES,
    ExportRefused,
    check_map,
    price_map,
    shading,
)

SITE = PROJECT_ROOT / "site"
UTC = datetime.UTC
LA_SPOT = "PET.EER_EPMRR_PF4_Y05LA_DPG.D"
US = "PET.EMM_EPMR_PTE_NUS_DPG.W"
CA = "PET.EMM_EPMR_PTE_SCA_DPG.W"
# The 50 states and DC.
STATES = 51


def _reading(series: str, day: datetime.date, value: float, *, known: int = 0) -> Reading:
    when = datetime.datetime.combine(day, datetime.time(), tzinfo=UTC)
    return Reading(source="eia", series=series, value=value, unit="Dollars per Gallon",
                   event_time=when, known_at=when + datetime.timedelta(days=2 + known))


def _map(readings: list[Reading], **kwargs: int) -> dict[str, object]:
    return price_map(readings, generated_at="2026-12-18T00:00:00+00:00",
                     attribution="Source: U.S. Energy Information Administration (Dec 2026)",
                     **kwargs)


def test_the_map_never_names_a_licensed_series() -> None:
    assert not set(MAP_SERIES) & LICENSED_SERIES
    assert LA_SPOT not in MAP_SERIES


def test_a_series_outside_the_map_is_refused() -> None:
    week = datetime.date(2026, 12, 14)
    with pytest.raises(ExportRefused, match="not a mapped public series"):
        _map([_reading(US, week, 3.39), _reading(LA_SPOT, week, 2.10)])


def test_every_state_is_shaded_by_the_finest_area_covering_it() -> None:
    shade = shading()
    assert len(shade) == STATES
    assert shade["CA"] == "SCA" and shade["NV"] == "R5XCA" and shade["WA"] == "SWA"
    assert shade["CT"] == "R1X" and shade["MA"] == "SMA" and shade["IL"] == "R20"
    assert all(MAP_AREAS[code].kind != "city" for code in shade.values())


def test_weeks_follow_the_nation_and_the_latest_vintage_wins() -> None:
    weeks = [datetime.date(2026, 11, 30) + datetime.timedelta(days=7 * i) for i in range(3)]
    readings = [_reading(US, week, 3.0 + i / 10) for i, week in enumerate(weeks)]
    readings += [_reading(CA, weeks[1], 4.9), _reading(CA, weeks[1], 5.0, known=1),
                 _reading(CA, weeks[0] - datetime.timedelta(days=7), 4.0)]
    data = _map(readings, weeks_shown=2)
    assert data["weeks"] == [weeks[1].isoformat(), weeks[2].isoformat()]
    areas = {area["code"]: area for area in data["areas"]}  # type: ignore[attr-defined]
    assert areas["NUS"]["values"] == [3.1, 3.2]
    assert areas["SCA"]["values"] == [5.0, None]
    assert areas["YBOS"]["values"] == [None, None]
    assert set(areas) == set(MAP_AREAS)


def test_no_national_price_means_no_map() -> None:
    with pytest.raises(ExportRefused, match="no national price"):
        _map([_reading(CA, datetime.date(2026, 12, 14), 5.0)])


def test_an_unknown_area_is_refused() -> None:
    data = _map([_reading(US, datetime.date(2026, 12, 14), 3.39)])
    data["areas"].append({"code": "SPOT", "values": [2.1]})  # type: ignore[attr-defined]
    with pytest.raises(ExportRefused, match="SPOT"):
        check_map(data)


def test_the_committed_map_data_is_public_and_complete() -> None:
    data = json.loads((SITE / "data" / "prices.json").read_text(encoding="utf-8"))
    check_map(data)
    assert {area["code"] for area in data["areas"]} == set(MAP_AREAS)
    assert all(len(area["values"]) == len(data["weeks"]) for area in data["areas"])
    assert data["shading"] == shading()


def test_the_committed_shapes_cover_every_shaded_state_and_city() -> None:
    shapes = json.loads((SITE / "data" / "us-states.json").read_text(encoding="utf-8"))
    assert {state["id"] for state in shapes["states"]} == set(shading())
    assert set(shapes["cities"]) == {c for c, area in MAP_AREAS.items() if area.kind == "city"}
    assert "ISC" in shapes["license"]


def test_the_map_reads_only_its_own_data_files() -> None:
    script = (SITE / "map.js").read_text(encoding="utf-8")
    assert '"data/prices.json", "data/us-states.json"' in script
    assert "innerHTML" not in script


def _bulk(path: pathlib.Path, series: dict[str, float]) -> pathlib.Path:
    lines = [json.dumps({"series_id": sid, "units": "Dollars per Gallon",
                         "data": [["20261214", value], ["20261207", value + 0.1]]},
                        separators=(",", ":"))
             for sid, value in series.items()]
    lines.append(json.dumps({"series_id": LA_SPOT, "units": "Dollars per Gallon",
                             "data": [["20261214", 2.1]]}, separators=(",", ":")))
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("PET.txt", "".join(line + "\n" for line in lines))
    return path


def test_the_export_script_writes_the_map_from_a_bulk_file(tmp_path: pathlib.Path) -> None:
    import scripts.export_price_map as export

    bulk = _bulk(tmp_path / "PET.zip", dict.fromkeys(MAP_SERIES, 3.5))
    out = tmp_path / "prices.json"
    assert export.main(["--bulk", str(bulk), "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["weeks"] == ["2026-12-07", "2026-12-14"]
    assert LA_SPOT not in out.read_text(encoding="utf-8")


def test_the_export_script_refuses_a_bulk_file_missing_a_series(tmp_path: pathlib.Path) -> None:
    import scripts.export_price_map as export

    bulk = _bulk(tmp_path / "PET.zip", {US: 3.4})
    out = tmp_path / "prices.json"
    assert export.main(["--bulk", str(bulk), "--out", str(out)]) == 1
    assert not out.exists()


def test_the_export_script_refuses_an_implausible_price(tmp_path: pathlib.Path) -> None:
    import scripts.export_price_map as export

    bulk = _bulk(tmp_path / "PET.zip", {**dict.fromkeys(MAP_SERIES, 3.5), CA: 99.0})
    out = tmp_path / "prices.json"
    assert export.main(["--bulk", str(bulk), "--out", str(out)]) == 1
    assert not out.exists()


def test_a_map_older_than_the_limit_is_refused() -> None:
    """OMNI-319: a scheduled refresh that finds only an old week fails, never redeploys it."""
    import scripts.export_price_map as export

    now = datetime.datetime(2026, 12, 29, 15, tzinfo=UTC)
    export.check_fresh(["2026-12-07", "2026-12-14"], now, 15)
    with pytest.raises(ExportRefused, match="16 days old"):
        export.check_fresh(["2026-12-07", "2026-12-13"], now, 15)


def test_the_export_script_writes_nothing_when_the_newest_week_is_too_old(
        tmp_path: pathlib.Path) -> None:
    import scripts.export_price_map as export

    bulk = _bulk(tmp_path / "PET.zip", dict.fromkeys(MAP_SERIES, 3.5))
    out = tmp_path / "prices.json"
    # The bulk file's newest week is 2026-12-14; "now" is later than that.
    assert export.main(["--bulk", str(bulk), "--out", str(out), "--max-age-days", "1"]) == 1
    assert not out.exists()


def test_the_pages_workflow_refreshes_the_map_before_it_deploys() -> None:
    """OMNI-319: every deploy, and a weekly schedule, rewrites prices.json from EIA first."""
    workflow = (PROJECT_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    assert "schedule:" in workflow and "cron:" in workflow
    refresh = workflow.index("scripts/export_price_map.py --max-age-days")
    assert refresh < workflow.index("actions/upload-pages-artifact")
    # The refresh needs the download library; the scoreboard is never refreshed here.
    assert "--with real" in workflow
    assert "export_site_data.py --" not in workflow

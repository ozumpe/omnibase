"""scripts/export_price_map.py — write the landing page's price map from EIA's bulk file (OMNI-318).

Downloads EIA's bulk petroleum file (about 56 MB, no key), or reads one given
with ``--bulk``, takes only the map's retail series (``sis.site_export.MAP_SERIES``)
through the sanitising door, and writes ``site/data/prices.json``. Nothing is
written to the sensor's trace: the map is for people, not for the model.

Usage:
    poetry run python scripts/export_price_map.py [--bulk PET.zip] [--out site/data/prices.json] \\
        [--max-age-days 15]

Needs the ``real`` group for the download. Exits 1, writing nothing, if any
value was refused, a mapped series was missing from the file, or (with
``--max-age-days``) the newest week is older than that.

The Pages workflow runs it at every deploy and twice a week (OMNI-319), so the
live map follows EIA without a commit; the committed file is the fallback the
tests read.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import shutil
import sys
import tempfile
from typing import Any

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis.adapters_real import eia_attribution, fetch_eia_bulk, read_eia_bulk  # noqa: E402
from sis.ports import Reading  # noqa: E402
from sis.sensor_input import sanitise  # noqa: E402
from sis.site_export import MAP_RULES, MAP_SERIES, WEEKS_MAPPED, ExportRefused, price_map  # noqa: E402

DEFAULT_OUT = pathlib.Path(__file__).resolve().parent.parent / "site" / "data" / "prices.json"
# Weeks read per series: enough for the slider, with room for a missing week.
_READ = WEEKS_MAPPED + 8


def readings(bulk: pathlib.Path, fetched_at: datetime.datetime) -> tuple[list[Reading], str]:
    """The mapped series' recent weeks, through the door, and the attribution EIA asks for.

    Each value is taken as known when it was fetched: the map shows what is
    out now, and no replay reads it.
    """
    fetched, updated = read_eia_bulk(bulk, MAP_SERIES)
    missing = sorted(set(MAP_SERIES) - {f.series for f in fetched})
    if missing:
        raise ExportRefused(f"missing from the bulk file: {', '.join(missing)}")
    known_at = fetched_at.isoformat()
    out: list[Reading] = []
    for series in fetched:
        dated = [(period, value) for period, value in series.values
                 if isinstance(period, datetime.datetime)]
        recent = sorted(dated, key=lambda pair: pair[0])[-_READ:]
        result = sanitise([{"series": series.series, "value": value,
                            "event_time": period.isoformat(), "known_at": known_at,
                            "unit": series.unit} for period, value in recent], MAP_RULES)
        if result.rejections:
            first = result.rejections[0]
            raise ExportRefused(f"{series.series}: {len(result.rejections)} value(s) refused, "
                                f"first: {first.reason}: {first.detail}")
        out.extend(result.readings)
    return out, eia_attribution(updated, fetched_at)


def check_fresh(weeks: list[str], now: datetime.datetime, max_age_days: int) -> None:
    """Refuse a map whose newest week is more than *max_age_days* before *now* (OMNI-319).

    A scheduled refresh that keeps deploying the same old week would look
    alive; failing makes the job red, so a human hears of it.
    """
    newest = datetime.date.fromisoformat(weeks[-1])
    age = (now.date() - newest).days
    if age > max_age_days:
        raise ExportRefused(f"the newest week, {newest}, is {age} days old "
                            f"(more than {max_age_days}): has EIA stopped publishing?")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/export_price_map.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bulk", type=pathlib.Path, default=None,
                        help="a downloaded PET.zip (default: download it now)")
    parser.add_argument("--keep-bulk", type=pathlib.Path, default=None,
                        help="also save the downloaded file here, for the next export")
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument("--max-age-days", type=int, default=None,
                        help="refuse a map whose newest week is older than this")
    args = parser.parse_args(argv)
    now = datetime.datetime.now(datetime.UTC)
    try:
        if args.bulk is not None:
            found, attribution = readings(args.bulk, now)
        else:
            with tempfile.TemporaryDirectory(prefix="sis-map-") as scratch:
                bulk = fetch_eia_bulk(pathlib.Path(scratch)).path
                found, attribution = readings(bulk, now)
                if args.keep_bulk is not None:
                    shutil.copyfile(bulk, args.keep_bulk)
        data: dict[str, Any] = price_map(found, generated_at=now.isoformat(timespec="seconds"),
                                         attribution=attribution)
        if args.max_age_days is not None:
            check_fresh(data["weeks"], now, args.max_age_days)
    except ExportRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"wrote {args.out}: {len(data['areas'])} areas, {len(data['weeks'])} weeks, "
          f"latest {data['weeks'][-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

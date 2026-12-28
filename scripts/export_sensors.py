"""scripts/export_sensors.py — write the landing page's sensors view (OMNI-332).

Reads the traces of past captures and the adapters' own declarations, and
writes ``site/data/sensors.json``: how late each kind of figure arrives, how
many series cover each level, and what the door accepts. Days, counts and
rules only, never a value (``sis.site_export.sensors_view``).

Usage:
    poetry run python scripts/export_sensors.py [--trace runtime/sensor_traces/eia.jsonl] \\
        [--out site/data/sensors.json]

``--trace`` is the exams' trace, which holds a licensed series: keep it out of
git. The stocks and supply traces are read from beside it if they are there.
Exits 1, writing nothing, if a trace is refused, or if the traces hold fewer
captures, or fewer watched values of any feed, than the page already shows.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys
from typing import Any

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis import sensor_trace  # noqa: E402
from sis.adapters_real import (  # noqa: E402
    EIA_RULES,
    EIA_STOCK_RULES,
    EIA_STOCKS_TRACE,
    EIA_SUPPLY_RULES,
    EIA_SUPPLY_TRACE,
    EIA_TRACE,
)
from sis.site_export import ExportRefused, first_seen, sensors_view  # noqa: E402

DEFAULT_OUT = pathlib.Path(__file__).resolve().parent.parent / "site" / "data" / "sensors.json"
BESIDE = ((EIA_STOCKS_TRACE.name, EIA_STOCK_RULES), (EIA_SUPPLY_TRACE.name, EIA_SUPPLY_RULES))


def refuse_a_shorter_record(data: dict[str, Any], held: pathlib.Path) -> None:
    """Refuse *data* if the page's file shows more than it does: a trace is older or missing."""
    if not held.exists():
        return
    page = json.loads(held.read_text(encoding="utf-8"))
    count, shown = data["captures"]["count"], page["captures"]["count"]
    if count < shown:
        raise ExportRefused(f"{count} capture(s), fewer than the {shown} already shown: "
                            "this is an older trace")

    def watched(view: dict[str, Any]) -> dict[str, int]:
        return {feed["name"]: (feed["seen"] or {"values": 0})["values"] for feed in view["feeds"]}

    now = watched(data)
    fewer = [f"{name} ({now[name]} of {before})" for name, before in watched(page).items()
             if name in now and now[name] < before]
    if fewer:
        raise ExportRefused(f"fewer watched values than the page shows: {', '.join(fewer)}. Put "
                            f"{', '.join(name for name, _ in BESIDE)} beside the trace")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/export_sensors.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trace", type=pathlib.Path, default=EIA_TRACE)
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    now = datetime.datetime.now(datetime.UTC)
    try:
        eia = first_seen(sensor_trace.load(args.trace), EIA_RULES)
        beside = [first_seen(sensor_trace.load(args.trace.with_name(name)), rules)
                  for name, rules in BESIDE]
        data = sensors_view(eia, beside, generated_at=now.isoformat(timespec="seconds"))
        refuse_a_shorter_record(data, args.out)
    except (ExportRefused, sensor_trace.TraceRefused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"wrote {args.out}: {sum(len(feed['series']) for feed in data['feeds'])} series, "
          f"{data['captures']['count']} captures through {data['captures']['last']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

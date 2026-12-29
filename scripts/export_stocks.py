"""scripts/export_stocks.py — write the landing page's stocks panel from EIA's bulk file (OMNI-328).

Reads EIA's bulk petroleum file given with ``--bulk`` (the Pages workflow
passes the one ``export_price_map.py --keep-bulk`` saved), or downloads it,
takes only the stock series (``sis.adapters_real.EIA_STOCK_SERIES``) through
the sanitising door, and writes ``site/data/stocks.json``. It does not read or
write the sensor's traces.

Usage:
    poetry run python scripts/export_stocks.py [--bulk PET.zip] [--out site/data/stocks.json] \\
        [--max-age-days 22]

Needs the ``real`` group for the download. Exits 1, writing nothing, if any
value was refused, a series was missing from the file, or (with
``--max-age-days``) the newest week is older than that.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys
import tempfile

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis.adapters_real import EIA_STOCK_RULES, EIA_STOCK_SERIES, fetch_eia_bulk  # noqa: E402
from sis.site_export import (  # noqa: E402
    ExportRefused,
    bulk_readings,
    check_fresh,
    stock_panel,
)

DEFAULT_OUT = pathlib.Path(__file__).resolve().parent.parent / "site" / "data" / "stocks.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/export_stocks.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bulk", type=pathlib.Path, default=None,
                        help="a downloaded PET.zip (default: download it now)")
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument("--max-age-days", type=int, default=None,
                        help="refuse a panel whose newest week is older than this")
    args = parser.parse_args(argv)
    now = datetime.datetime.now(datetime.UTC)
    try:
        with tempfile.TemporaryDirectory(prefix="sis-stocks-") as scratch:
            bulk = args.bulk or fetch_eia_bulk(pathlib.Path(scratch)).path
            found, attribution = bulk_readings(bulk, now, EIA_STOCK_SERIES, EIA_STOCK_RULES)
        data = stock_panel(found, generated_at=now.isoformat(timespec="seconds"),
                           attribution=attribution)
        if args.max_age_days is not None:
            check_fresh(data["weeks"], now, args.max_age_days)
    except ExportRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"wrote {args.out}: {len(data['places'])} places, {len(data['weeks'])} weeks, "
          f"latest {data['weeks'][-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

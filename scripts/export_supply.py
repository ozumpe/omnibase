"""scripts/export_supply.py — write the landing page's supply card from EIA's bulk file (OMNI-329).

Reads EIA's bulk petroleum file given with ``--bulk`` (the Pages workflow
passes the one ``export_price_map.py --keep-bulk`` saved), or downloads it,
takes only the monthly supply series (``sis.adapters_real.EIA_SUPPLY_SERIES``) through
the sanitising door, and writes ``site/data/supply.json``. It does not read or
write the sensor's traces.

Usage:
    poetry run python scripts/export_supply.py [--bulk PET.zip] [--out site/data/supply.json] \\
        [--max-age-days 110]

Needs the ``real`` group for the download. Exits 1, writing nothing, if any
value was refused, a series was missing from the file, or (with
``--max-age-days``) the newest month is older than that.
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

from sis.adapters_real import EIA_SUPPLY_RULES, EIA_SUPPLY_SERIES, fetch_eia_bulk  # noqa: E402
from sis.site_export import (  # noqa: E402
    ExportRefused,
    bulk_readings,
    check_fresh,
    supply_card,
)

DEFAULT_OUT = pathlib.Path(__file__).resolve().parent.parent / "site" / "data" / "supply.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/export_supply.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bulk", type=pathlib.Path, default=None,
                        help="a downloaded PET.zip (default: download it now)")
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument("--max-age-days", type=int, default=None,
                        help="refuse a card whose newest month is older than this")
    args = parser.parse_args(argv)
    now = datetime.datetime.now(datetime.UTC)
    try:
        with tempfile.TemporaryDirectory(prefix="sis-supply-") as scratch:
            bulk = args.bulk or fetch_eia_bulk(pathlib.Path(scratch)).path
            found, attribution = bulk_readings(bulk, now, EIA_SUPPLY_SERIES, EIA_SUPPLY_RULES)
        data = supply_card(found, generated_at=now.isoformat(timespec="seconds"),
                           attribution=attribution)
        if args.max_age_days is not None:
            check_fresh(data["months"], now, args.max_age_days)
    except ExportRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"wrote {args.out}: {len(data['flows'])} flows, {len(data['months'])} months, "
          f"latest {data['months'][-1]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

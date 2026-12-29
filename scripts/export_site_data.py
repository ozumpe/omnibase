"""scripts/export_site_data.py — the landing page's record, from every run (OMNI-229, OMNI-348).

Reads each run's folder and the scored error series, from the artifacts bucket
or a local copy of it, and writes ``site/data/site.json``, the one file the
page's scoreboard and attempts read. What may go through is decided in
``sis.site_export``, which refuses a licensed series and never copies a gate's
reason or a line of a log.

Usage:
    poetry run python scripts/export_site_data.py --bucket NAME [--bulk PET.zip]
    poetry run python scripts/export_site_data.py --local DIR   [--bulk PET.zip]

DIR holds ``runs/<YYYYMMDD-HHMM>/`` and ``series/episodic_scored.jsonl``, as
the bucket does. ``--bulk`` is EIA's bulk file (``export_price_map.py
--keep-bulk``): it gives the baseline for a week no scored row holds. Only the
files in :data:`RUN_FILES` and the series are ever read from the bucket: never
the EIA trace, the private fixtures or the model calls.

The Pages workflow runs it at every deploy, so the live page follows the runs
with no commit; the committed file is the fallback. Exits 1, writing nothing,
if the page data is refused or would show fewer runs than the file it replaces.
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import re
import sys
import tempfile
from typing import Any

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis.adapters_real import EIA_RULES, read_eia_bulk  # noqa: E402
from sis.episodic import JsonlEpisodicStore  # noqa: E402
from sis.modelled_actors import CALIFORNIA  # noqa: E402
from sis.sensor_input import sanitise  # noqa: E402
from sis.site_export import ExportRefused, RunFolder, page_data  # noqa: E402

REPO_URL = "https://github.com/ozumpe/omnibase"
TEST_REPO_URL = "https://github.com/ozumpe/testrun"
DEFAULT_OUT = pathlib.Path(__file__).resolve().parent.parent / "site" / "data" / "site.json"

# What the export reads of a run. infra/aws/site.tf grants exactly these.
RUN_FILES = ("episodic.jsonl", "loop.log")
SERIES_KEY = "series/episodic_scored.jsonl"
_RUN_KEY = re.compile(r"^runs/\d{8}-\d{4}/(" + "|".join(map(re.escape, RUN_FILES)) + r")$")
# Weeks of published prices read: the scoreboard's and room to spare.
_PRICES_READ = 60


def _missing_object(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    code = str((response.get("Error") or {}).get("Code") or "")
    status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return code in ("NoSuchKey", "404", "NotFound") or status == 404


def fetch(client: Any, bucket: str, into: pathlib.Path) -> None:
    """Copy what the export reads from *bucket* to *into*, under the same keys."""
    keys = [SERIES_KEY]
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="runs/"):
        keys += [item["Key"] for item in page.get("Contents", ()) if _RUN_KEY.match(item["Key"])]
    for key in keys:
        path = into / key
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
        except Exception as exc:
            if key == SERIES_KEY and _missing_object(exc):
                continue
            raise
        path.write_bytes(body)


def _records(path: pathlib.Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    return [line for line in lines if isinstance(line, dict)]


def folders(root: pathlib.Path) -> list[RunFolder]:
    runs_dir = root / "runs"
    if not runs_dir.is_dir():
        return []
    out = []
    for path in sorted(runs_dir.iterdir()):
        if not path.is_dir():
            continue
        log = path / "loop.log"
        out.append(RunFolder(
            name=path.name, records=_records(path / "episodic.jsonl"),
            log=log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""))
    return out


def published_prices(bulk: pathlib.Path, now: datetime.datetime) -> dict[str, float]:
    """California's recent weekly prices in EIA's bulk file, through the door, by ISO date."""
    fetched, _ = read_eia_bulk(bulk, {CALIFORNIA})
    raw = [{"series": f.series, "value": value, "event_time": period.isoformat(),
            "known_at": now.isoformat(), "unit": f.unit}
           for f in fetched for period, value in f.values
           if isinstance(period, datetime.datetime)]
    recent = sorted(raw, key=lambda item: str(item["event_time"]))[-_PRICES_READ:]
    result = sanitise(recent, EIA_RULES)
    if result.rejections or not result.readings:
        raise ExportRefused(f"{CALIFORNIA}: {len(result.rejections)} value(s) refused, "
                            f"{len(result.readings)} accepted")
    return {reading.event_time.date().isoformat(): reading.value for reading in result.readings}


def check_not_shorter(data: dict[str, Any], held: pathlib.Path) -> None:
    """Refuse a page with fewer runs than the one it replaces: records went missing."""
    if not held.exists():
        return
    before = len(json.loads(held.read_text(encoding="utf-8")).get("runs", ()))
    if len(data["runs"]) < before:
        raise ExportRefused(f"{len(data['runs'])} run(s), fewer than the {before} already shown")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/export_site_data.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--bucket", help="the artifacts bucket")
    source.add_argument("--local", type=pathlib.Path, help="a local copy of the bucket")
    parser.add_argument("--bulk", type=pathlib.Path, default=None, help="EIA's PET.zip")
    parser.add_argument("--contract", default="ca_price_wholesale",
                        help="whose scoreboard the page shows")
    parser.add_argument("--budget", type=float, default=2.50, help="one run's budget in USD")
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    now = datetime.datetime.now(datetime.UTC)

    with tempfile.TemporaryDirectory(prefix="sis-site-") as scratch:
        root = args.local or pathlib.Path(scratch)
        if args.bucket:
            import boto3  # lazy: the `real` group

            fetch(boto3.client("s3"), args.bucket, root)
        try:
            data = page_data(
                folders=folders(root),
                series=JsonlEpisodicStore(root / "series" / "episodic.jsonl").scored(),
                contract=args.contract, target=CALIFORNIA, budget_usd=args.budget,
                generated_at=now.isoformat(timespec="seconds"), repo_url=REPO_URL,
                test_repo_url=TEST_REPO_URL,
                prices=published_prices(args.bulk, now) if args.bulk else None)
            check_not_shorter(data, args.out)
        except ExportRefused as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {args.out}: {len(data['runs'])} run(s), {data['totals']['ideas']} idea(s), "
          f"{len(data['scoreboard']['weeks'])} scored week(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

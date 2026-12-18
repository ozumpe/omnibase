"""scripts/score_capture.py — score the predictor on what a capture made scorable (OMNI-198).

    poetry run python scripts/score_capture.py                  # the EIA trace, the live predictor
    poetry run python scripts/score_capture.py --trace PATH --from 2022-08-01

Reads the trace back through the door, asks the predictor (in the sandbox)
about each week that has become scorable since the last scoring, and appends
one row per week to the episodic store's error series
(``runtime/episodic_scored.jsonl``, or the duckdb table ``scored_weeks``). A
week already in the series is not asked again; a later vintage of its actual
is a revision row. ``scripts/capture_sensor.py`` runs this after each capture.

The predictor is the deployed one of ``--contract`` (default
``contracts.default``; a contract that forecasts nothing means the twin): as
merged on the VCS base branch with real adapters, else built in this checkout,
else the contract's stub. ``--predictor`` names another file to score as that
contract's. New
weeks start where the series starts, or with no series yet 13 weeks before the
trace's last question; ``--from`` sets the start. Nothing acts on the series
yet unless the loop runs with ``--loop-trigger model-error`` (OMNI-197).

Exit 1 if there is no trace, it does not read back, or the store is ``none``.
"""

from __future__ import annotations

import argparse
import datetime
import pathlib
import sys

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis import config, episodic, error_series  # noqa: E402
from sis.adapters import InMemoryTelemetry  # noqa: E402
from sis.adapters_real import EIA_RULES, EIA_TRACE  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/score_capture.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trace", type=pathlib.Path, default=EIA_TRACE)
    parser.add_argument("--predictor", type=pathlib.Path, default=None)
    parser.add_argument("--contract", default=None,
                        help="whose predictor to score (default: contracts.default, else "
                        "the twin)")
    parser.add_argument("--from", dest="start",
                        help="the first decision day to score, YYYY-MM-DD (default: where "
                        "the series starts, or 13 weeks before the last question)")
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)
    since = datetime.datetime.combine(datetime.date.fromisoformat(args.start), datetime.time(),
                                      tzinfo=datetime.UTC) if args.start else None
    store = episodic.get_episodic_store(str(config.get("episodic.store")))
    from sis.sandbox_worker import WorkerError

    try:
        predictor = _given(args.predictor, args.contract) if args.predictor \
            else error_series.live_predictor(args.contract)
        scored = error_series.score_trace(
            args.trace, rules=EIA_RULES, predictor=predictor,
            store=store, since=since, timeout_s=args.timeout, telemetry=InMemoryTelemetry())
    except (OSError, ValueError, WorkerError) as exc:  # TraceRefused is a ValueError
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(scored.report())
    return 0


def _given(path: pathlib.Path, contract: str | None) -> error_series.Predictor:
    """*path* scored as the predictor of *contract*'s forecaster."""
    chosen = error_series.forecast_contract(contract or config.get("contracts.default"))
    return error_series.Predictor(contract=chosen.name, entry=chosen.entry,
                                  source=path.read_text(encoding="utf-8"), origin=str(path),
                                  ask_after=chosen.ask_after)


if __name__ == "__main__":
    raise SystemExit(main())

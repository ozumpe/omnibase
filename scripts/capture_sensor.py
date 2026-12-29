"""scripts/capture_sensor.py — fetch the real sensor's source once, and append to its trace.

The capture half of the EIA sensor (OMNI-33): downloads EIA's bulk petroleum
file (about 56 MB, no key), reads the declared series through the sanitising
door, and appends what is new or changed to ``runtime/sensor_traces/eia.jsonl``.
The first run backfills every series' history, with ``known_at`` reconstructed
from EIA's release schedule; later runs add each new week, known at the time
it was fetched. Run it after each Wednesday's release.

The same download feeds a second trace, ``runtime/sensor_traces/eia_stocks.jsonl``:
gasoline and crude stocks by region, at Cushing and in the SPR (OMNI-328).
A third, ``eia_supply.jsonl``, takes the monthly movements between regions and
the national supply balance (OMNI-329). No model reads either. ``--no-stocks``
and ``--no-supply`` skip them; one that fails is printed and leaves the EIA
capture, and the exit code, as they are.

It then derives the refinery-outage events from the trace (``sis.events``,
OMNI-227) into ``runtime/sensor_traces/events.jsonl``. ``--no-events`` skips
that; an event capture that fails is printed and leaves the EIA capture as it
is.

After the capture it scores the predictor on the weeks that became scorable
(``scripts/score_capture.py``, OMNI-198) and keeps them in the episodic
store's error series: every modelled actor's live contract
(``sis/modelled_actors.py``), and ``--contract`` too if that is another
forecasting contract. ``--no-score`` skips that. A scoring that fails is
printed and leaves the capture and the other scorings as they are; the exit
code is the capture's.

Usage:
    poetry run python scripts/capture_sensor.py [--no-stocks] [--no-supply] [--no-events] \\
        [--no-score] [--contract NAME]

Needs the ``real`` group (``poetry install --with real``). Exits 1 if any value
was refused, a period the trace holds was no longer sent, or a declared series
was missing from the file: what was accepted is kept either way, and the
capture line in the trace says what was not.
"""

from __future__ import annotations

import argparse
import pathlib
import sys
import tempfile
from collections.abc import Callable, Mapping

# Allow running as a plain script: put the repo root (parent of scripts/) on the path.
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sis.adapters_real import (  # noqa: E402
    EIA_RULES,
    EIA_STOCK_SERIES,
    EIA_STOCKS_TRACE,
    EIA_SUPPLY_SERIES,
    EIA_SUPPLY_TRACE,
    EIABulk,
    EIASensor,
    EIASeries,
    SharedBulk,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/capture_sensor.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-score", action="store_true",
                        help="capture only; do not score the predictor afterwards")
    parser.add_argument("--no-stocks", action="store_true",
                        help="do not capture the regional stocks into their own trace")
    parser.add_argument("--no-supply", action="store_true",
                        help="do not capture the monthly supply figures into their own trace")
    parser.add_argument("--no-events", action="store_true",
                        help="do not derive the refinery-outage events afterwards")
    parser.add_argument("--contract", default=None,
                        help="a forecasting contract to score besides each modelled "
                        "actor's live one (default: contracts.default)")
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="sis-eia-") as scratch:
        download = SharedBulk(pathlib.Path(scratch))
        sensor = EIASensor(fetch=download)
        report = sensor.capture()
        print(report.report())
        print(f"trace: {sensor.trace}")
        if not args.no_stocks:
            stocks(download)
        if not args.no_supply:
            supply(download)
    if not args.no_events:
        events(sensor.trace)
    if not args.no_score:
        score(sensor.trace, args.contract)
    return 1 if report.refused or report.vanished or report.missing else 0


def stocks(fetch: Callable[[pathlib.Path], EIABulk]) -> None:
    """Capture the regional stocks. Never fails the EIA capture: it is kept."""
    _beside("stocks", EIA_STOCKS_TRACE, EIA_STOCK_SERIES, fetch)


def supply(fetch: Callable[[pathlib.Path], EIABulk]) -> None:
    """Capture the monthly movements and supply balance. Never fails the EIA capture either."""
    _beside("supply", EIA_SUPPLY_TRACE, EIA_SUPPLY_SERIES, fetch)


def _beside(name: str, trace: pathlib.Path, series: Mapping[str, EIASeries],
            fetch: Callable[[pathlib.Path], EIABulk]) -> None:
    try:
        sensor = EIASensor(trace, series=series, fetch=fetch)
        report = sensor.capture()
        print(report.report())
        print(f"{name} trace: {sensor.trace}")
        if report.refused or report.vanished or report.missing:
            print(f"{name} capture had issues ({report.refused} refused, "
                  f"{report.vanished} vanished, {len(report.missing)} missing)",
                  file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - the EIA capture is appended; say why not this
        print(f"{name} capture failed, the EIA capture is kept: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def events(trace: pathlib.Path) -> None:
    """Derive the event series from *trace*. Never fails the capture: it is kept."""
    from sis.events import EventSensor

    try:
        sensor = EventSensor(eia_trace=trace)
        print(sensor.capture().report())
        print(f"events trace: {sensor.trace}")
    except Exception as exc:  # noqa: BLE001 - the EIA capture is appended; say why not this
        print(f"event capture failed, the EIA capture is kept: {type(exc).__name__}: {exc}",
              file=sys.stderr)


def score(trace: pathlib.Path, contract: str | None = None) -> None:
    """Score every modelled actor on what the capture made scorable.

    *contract*, or ``contracts.default``, is scored too when it forecasts.
    Never fails the capture, nor one scoring for another: each is kept.
    """
    from sis import config, episodic, error_series
    from sis.adapters import InMemoryTelemetry

    try:
        store = episodic.get_episodic_store(str(config.get("episodic.store")))
        chosen = error_series.scored_contracts(
            contract or str(config.get("contracts.default") or ""))
    except Exception as exc:  # noqa: BLE001 - the capture is appended; say why scoring was not
        print(f"scoring failed, the capture is kept: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return
    for one in chosen:
        try:
            scored = error_series.score_trace(trace, rules=EIA_RULES,
                                              predictor=error_series.live_predictor(one.name),
                                              store=store, telemetry=InMemoryTelemetry())
            print(scored.report())
        except Exception as exc:  # noqa: BLE001 - as above, and the other actors still count
            print(f"scoring {one.name} failed, the capture is kept: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())

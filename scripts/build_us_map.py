"""scripts/build_us_map.py — the landing page's US map shapes, from us-atlas (OMNI-318).

A one-off: turns us-atlas's ``states-albers-10m.json`` (TopoJSON, already in
the Albers USA projection, 975 x 610; Census boundaries, ISC licence) into
SVG paths, one per state, keyed by postal code, and places the price map's
cities on the same projection. Writes ``site/data/us-states.json``. Run it
again only to change the shapes or add a city.

Usage:
    curl -sO https://registry.npmjs.org/us-atlas/-/us-atlas-3.0.1.tgz && tar xzf us-atlas-3.0.1.tgz
    poetry run python scripts/build_us_map.py package/states-albers-10m.json
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
from typing import Any

DEFAULT_OUT = pathlib.Path(__file__).resolve().parent.parent / "site" / "data" / "us-states.json"
LICENSE = ("us-atlas 3.0.1, Copyright 2013-2019 Michael Bostock, ISC licence; "
           "boundaries from the U.S. Census Bureau")

FIPS = {
    "01": "AL", "02": "AK", "04": "AZ", "05": "AR", "06": "CA", "08": "CO", "09": "CT",
    "10": "DE", "11": "DC", "12": "FL", "13": "GA", "15": "HI", "16": "ID", "17": "IL",
    "18": "IN", "19": "IA", "20": "KS", "21": "KY", "22": "LA", "23": "ME", "24": "MD",
    "25": "MA", "26": "MI", "27": "MN", "28": "MS", "29": "MO", "30": "MT", "31": "NE",
    "32": "NV", "33": "NH", "34": "NJ", "35": "NM", "36": "NY", "37": "NC", "38": "ND",
    "39": "OH", "40": "OK", "41": "OR", "42": "PA", "44": "RI", "45": "SC", "46": "SD",
    "47": "TN", "48": "TX", "49": "UT", "50": "VT", "51": "VA", "53": "WA", "54": "WV",
    "55": "WI", "56": "WY",
}

# The price map's cities (``sis.site_export.MAP_AREAS``): longitude, latitude.
CITIES = {
    "YBOS": (-71.06, 42.36), "YORD": (-87.63, 41.88), "YCLE": (-81.69, 41.50),
    "YDEN": (-104.99, 39.74), "Y44HO": (-95.37, 29.76), "Y05LA": (-118.24, 34.05),
    "YMIA": (-80.19, 25.76), "Y35NY": (-74.01, 40.71), "Y05SF": (-122.42, 37.77),
    "Y48SE": (-122.33, 47.61),
}


def albers_usa(lon: float, lat: float) -> tuple[float, float]:
    """d3.geoAlbersUsa().scale(1300).translate([487.5, 305]) for the lower 48 states."""
    phi0, phi1 = math.radians(29.5), math.radians(45.5)
    n = (math.sin(phi0) + math.sin(phi1)) / 2
    c = 1 + math.sin(phi0) * (2 * n - math.sin(phi0))
    r0 = math.sqrt(c) / n

    def raw(lam: float, phi: float) -> tuple[float, float]:
        r = math.sqrt(c - 2 * n * math.sin(phi)) / n
        return r * math.sin(lam * n), r0 - r * math.cos(lam * n)

    k, tx, ty = 1300.0, 487.5, 305.0
    cx, cy = raw(math.radians(-0.6), math.radians(38.7))
    px, py = raw(math.radians(lon + 96.0), math.radians(lat))
    return round(tx + k * (px - cx), 1), round(ty - k * (py - cy), 1)


def _arcs(topology: dict[str, Any]) -> list[list[tuple[float, float]]]:
    sx, sy = topology["transform"]["scale"]
    tx, ty = topology["transform"]["translate"]
    out = []
    for arc in topology["arcs"]:
        x = y = 0
        points = []
        for dx, dy in arc:
            x, y = x + dx, y + dy
            points.append((x * sx + tx, y * sy + ty))
        out.append(points)
    return out


def _ring(arcs: list[list[tuple[float, float]]], indexes: list[int]) -> str:
    points: list[tuple[float, float]] = []
    for index in indexes:
        arc = arcs[index] if index >= 0 else arcs[~index][::-1]
        points.extend(arc if not points else arc[1:])
    # Whole pixels are finer than the page draws; a point that rounds onto the
    # one before it is dropped.
    shown: list[str] = []
    for x, y in points:
        point = f"{round(x)},{round(y)}"
        if not shown or point != shown[-1]:
            shown.append(point)
    return "M" + "L".join(shown) + "Z"


def build(topology: dict[str, Any]) -> dict[str, Any]:
    arcs = _arcs(topology)
    states = []
    for geometry in topology["objects"]["states"]["geometries"]:
        polygons = geometry["arcs"] if geometry["type"] == "MultiPolygon" else [geometry["arcs"]]
        path = "".join(_ring(arcs, ring) for polygon in polygons for ring in polygon)
        states.append({"id": FIPS[geometry["id"]], "name": geometry["properties"]["name"],
                       "d": path})
    return {"license": LICENSE, "viewBox": "0 0 975 610",
            "states": sorted(states, key=lambda s: s["id"]),
            "cities": {code: albers_usa(*where) for code, where in CITIES.items()}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/build_us_map.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("topology", type=pathlib.Path, help="us-atlas states-albers-10m.json")
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    data = build(json.loads(args.topology.read_text(encoding="utf-8")))
    args.out.write_text(json.dumps(data, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"wrote {args.out}: {len(data['states'])} states, {len(data['cities'])} cities")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

// The stocks panel (OMNI-328): reads data/stocks.json (scripts/export_stocks.py,
// through sis/site_export.py). EIA states the levels; the changes are worked out
// here. Every value goes in through textContent or SVG attributes, never as HTML.
"use strict";

(() => {
  const NS = "http://www.w3.org/2000/svg";
  const US_GASOLINE = "PET.WGTSTUS1.W";
  const SPR = "PET.WCSSTUS1.W";
  const million = (v) => (v / 1000).toFixed(1);
  const signed = (v) => `${v >= 0 ? "+" : "−"}${million(Math.abs(v))}`;
  const day = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });

  function node(tag, attrs, text) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, String(v));
    if (text !== undefined) n.textContent = text;
    return n;
  }

  // The year as a line, each on its own scale: the shape, not the size.
  function spark(values) {
    const W = 120, H = 26, PAD = 3;
    const svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    svg.setAttribute("aria-hidden", "true");
    const known = values.map((v, i) => [i, v]).filter(([, v]) => v !== null);
    if (known.length < 2) return svg;
    const lo = Math.min(...known.map(([, v]) => v)), hi = Math.max(...known.map(([, v]) => v));
    const at = ([i, v]) => [PAD + ((W - 2 * PAD) * i) / (values.length - 1), H - PAD - ((H - 2 * PAD) * (v - lo)) / (hi - lo || 1)];
    const line = document.createElementNS(NS, "polyline");
    line.setAttribute("points", known.map((p) => at(p).map((c) => c.toFixed(1)).join(",")).join(" "));
    const [x, y] = at(known.at(-1));
    const dot = document.createElementNS(NS, "circle");
    for (const [k, v] of Object.entries({ cx: x, cy: y, r: 2.4 })) dot.setAttribute(k, String(v));
    svg.append(line, dot);
    return svg;
  }

  function change(values, back) {
    const now = values.at(-1), then = values.length > back ? values.at(-1 - back) : null;
    return now === null || then === null ? null : now - then;
  }

  async function main() {
    const data = await fetch("data/stocks.json", { cache: "no-cache" }).then((r) => r.json());
    const YEAR = 52;
    const depth = (place) => {
      const parent = data.places.find((p) => p.product === place.product && p.name === place.part_of);
      return parent ? 1 + depth(parent) : 0;
    };
    for (const product of ["gasoline", "crude"]) {
      const body = document.getElementById(`stocks-${product}`);
      body.replaceChildren();
      for (const place of data.places.filter((p) => p.product === product)) {
        const now = place.values.at(-1);
        const row = node("tr", { class: `depth-${depth(place)}` });
        const [week, year] = [change(place.values, 1), change(place.values, YEAR)];
        const line = node("td", { class: "spark" });
        line.append(spark(place.values));
        row.append(node("th", { scope: "row" }, place.name), line,
          node("td", { class: "num level" }, now === null ? "–" : million(now)),
          node("td", { class: "num" }, week === null ? "–" : signed(week)),
          node("td", { class: "num" }, year === null ? "–" : signed(year)));
        body.append(row);
      }
    }
    document.getElementById("stocks-week").textContent = `Week ending ${day(data.weeks.at(-1))}`;
    document.getElementById("stocks-source").textContent = data.attribution;

    const said = (series, name) => {
      const place = data.places.find((p) => p.series === series);
      const now = place ? place.values.at(-1) : null;
      if (now === null) return null;
      const year = change(place.values, YEAR);
      const than = year === null ? "" : `, ${million(Math.abs(year))} million ${year >= 0 ? "more" : "less"} than a year ago`;
      return [`${name}: ${million(now)} million barrels`, than];
    };
    const headline = document.getElementById("stocks-headline");
    headline.replaceChildren();
    for (const part of [said(US_GASOLINE, "U.S. gasoline"), said(SPR, "Strategic Petroleum Reserve")]) {
      if (part) headline.append(node("strong", {}, part[0]), document.createTextNode(`${part[1]}. `));
    }
  }

  main().catch(() => {
    const headline = document.getElementById("stocks-headline");
    if (headline) headline.textContent = "The stocks could not be loaded.";
  });
})();

// The supply card (OMNI-329): reads data/supply.json (scripts/export_supply.py,
// through sis/site_export.py) and data/us-states.json. EIA states the monthly
// figures; the refinery gain, the totals and the changes on the year are worked
// out here. Every value goes in through textContent or SVG attributes, never as HTML.
"use strict";

(() => {
  const NS = "http://www.w3.org/2000/svg";
  // The states of each PADD, EIA's petroleum regions.
  const STATES = {
    1: "CT DC DE FL GA MA MD ME NC NH NJ NY PA RI SC VA VT WV",
    2: "IA IL IN KS KY MI MN MO ND NE OH OK SD TN WI",
    3: "AL AR LA MS NM TX",
    4: "CO ID MT UT WY",
    5: "AK AZ CA HI NV OR WA",
  };
  // Where each region's arrows start and end, and its name, on the map's own scale.
  const AT = { 1: [806, 285], 2: [556, 222], 3: [545, 440], 4: [312, 226], 5: [112, 296] };
  const NAME_AT = { 1: [838, 250], 2: [556, 160], 3: [545, 492], 4: [312, 160], 5: [92, 330] };
  const DRAWN = 1000;       // thousand barrels: a smaller flow is only in the table
  const WIDEST = 22;
  const million = (v) => (v / 1000).toFixed(1);
  const signed = (v) => { const size = million(Math.abs(v)); return size === "0.0" ? size : `${v > 0 ? "+" : "−"}${size}`; };
  const month = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { month: "long", year: "numeric" });

  function node(tag, attrs, text) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, String(v));
    if (text !== undefined) n.textContent = text;
    return n;
  }
  function svgNode(tag, attrs, text) {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, String(v));
    if (text !== undefined) n.textContent = text;
    return n;
  }

  // One curved band from region to region, as wide as its volume. It bends to
  // its own left, so the two directions of a pair never lie on each other.
  function arrow(from, to, width) {
    const [x1, y1] = AT[from], [x2, y2] = AT[to];
    const length = Math.hypot(x2 - x1, y2 - y1);
    const [ux, uy] = [(x2 - x1) / length, (y2 - y1) / length];
    const bend = 0.2 * length;
    const [cx, cy] = [(x1 + x2) / 2 + uy * bend, (y1 + y2) / 2 - ux * bend];
    const unit = (ax, ay, bx, by) => { const d = Math.hypot(bx - ax, by - ay); return [(bx - ax) / d, (by - ay) / d]; };
    const [sx, sy] = unit(x1, y1, cx, cy), [ex, ey] = unit(cx, cy, x2, y2);
    const GAP = 26, head = 7 + width * 0.8;
    const start = [x1 + sx * GAP, y1 + sy * GAP], tip = [x2 - ex * GAP, y2 - ey * GAP];
    const neck = [tip[0] - ex * head, tip[1] - ey * head];
    const wing = width / 2 + 4;
    const p = (pair) => pair.map((c) => c.toFixed(1)).join(",");
    const g = svgNode("g", { class: "flow" });
    g.append(
      svgNode("path", { d: `M${p(start)} Q${cx.toFixed(1)},${cy.toFixed(1)} ${p(neck)}`, "stroke-width": width.toFixed(1) }),
      svgNode("polygon", { points: [tip, [neck[0] - ey * wing, neck[1] + ex * wing], [neck[0] + ey * wing, neck[1] - ex * wing]].map(p).join(" ") }));
    return { g, label: [(start[0] + 2 * cx + neck[0]) / 4, (start[1] + 2 * cy + neck[1]) / 4] };
  }

  function drawMap(data, shapes) {
    const svg = document.getElementById("supply-map");
    svg.setAttribute("viewBox", shapes.viewBox);
    svg.replaceChildren();
    const padd = {};
    for (const [region, states] of Object.entries(STATES)) for (const id of states.split(" ")) padd[id] = region;
    const land = svgNode("g", { class: "regions" });
    for (const s of shapes.states) land.append(svgNode("path", { d: s.d, class: `padd-${padd[s.id]}` }));
    svg.append(land);
    const drawn = data.flows.map((f) => ({ ...f, now: f.values.at(-1) }))
      .filter((f) => f.now !== null && f.now >= DRAWN).sort((a, b) => b.now - a.now);
    const most = drawn.length ? drawn[0].now : 1;
    const labels = svgNode("g", { class: "flow-labels" });
    for (const f of drawn) {
      const { g, label } = arrow(f.from, f.to, Math.max(1.5, (WIDEST * f.now) / most));
      g.append(svgNode("title", {}, `${data.regions[f.from]} to ${data.regions[f.to]}: ${million(f.now)} million barrels`));
      svg.append(g);
      labels.append(svgNode("text", { x: label[0].toFixed(1), y: (label[1] + 6).toFixed(1) }, million(f.now)));
    }
    for (const [region, [x, y]] of Object.entries(NAME_AT)) labels.append(svgNode("text", { x, y, class: "region-name" }, data.regions[region]));
    svg.append(labels);
  }

  function drawTable(data) {
    const body = document.getElementById("supply-flows");
    body.replaceChildren();
    const size = (f) => f.values.at(-1) ?? -1;
    for (const f of [...data.flows].sort((a, b) => size(b) - size(a))) {
      const now = f.values.at(-1), then = f.values.length > 12 ? f.values.at(-13) : null;
      const row = node("tr");
      row.append(node("th", { scope: "row" }, data.regions[f.from]), node("td", {}, data.regions[f.to]),
        node("td", { class: "num" }, now === null ? "–" : (now / 1000).toFixed(2)),
        node("td", { class: "num" }, now === null || then === null ? "–" : signed(now - then)));
      body.append(row);
    }
  }

  // Both sides of one month's balance. A stock change or an adjustment is a
  // source in one month and a use in another, so its side follows its sign.
  // Each item carries a stable key so YoY deltas survive sign flips (OMNI-386).
  function sides(data, index) {
    const v = Object.fromEntries(data.balance.map((b) => [b.key, b.values.at(index)]));
    const into = [["prod", "Produced in the U.S.", v.field_production],
      ["imp", "Imported", v.imports], ["bio", "Biofuel plants", v.biofuels],
      ["gain", "Gained in refining", v.refinery_output - v.refinery_input]];
    const out = [["used", "Used in the U.S.", v.product_supplied], ["exp", "Exported", v.exports]];
    if (v.stock_change < 0) into.push(["stock", "Drawn from storage", -v.stock_change]);
    else out.push(["stock", "Put into storage", v.stock_change]);
    if (v.adjustment >= 0) into.push(["adj", "EIA's adjustment", v.adjustment]);
    else out.push(["adj", "EIA's adjustment", -v.adjustment]);
    return { into, out };
  }

  function drawBalance(data) {
    const now = sides(data, -1), then = data.months.length > 12 ? sides(data, -13) : null;
    const widest = Math.max(...[...now.into, ...now.out].map(([, , v]) => v));
    for (const side of ["into", "out"]) {
      const other = side === "into" ? "out" : "into";
      const body = document.getElementById(`balance-${side}`);
      body.replaceChildren();
      const beforeSame = Object.fromEntries(then ? then[side].map(([k, , v]) => [k, v]) : []);
      const beforeOther = Object.fromEntries(then ? then[other].map(([k, , v]) => [k, v]) : []);
      for (const [key, name, value] of now[side]) {
        const prev = key in beforeSame ? beforeSame[key]
          : (key in beforeOther ? -beforeOther[key] : null);
        const row = node("tr");
        const cell = node("td", { class: "bar-cell" });
        const bar = node("i", { class: side });
        bar.style.width = `${Math.max(0.5, (100 * value) / widest)}%`;
        cell.append(bar);
        row.append(node("th", { scope: "row" }, name), cell, node("td", { class: "num level" }, million(value)),
          node("td", { class: "num" }, prev !== null ? signed(value - prev) : "–"));
        body.append(row);
      }
      const total = node("tr", { class: "total" });
      total.append(node("th", { scope: "row" }, "Total"), node("td"),
        node("td", { class: "num level" }, million(now[side].reduce((sum, [, , v]) => sum + v, 0))), node("td"));
      body.append(total);
    }
  }

  async function main() {
    const [data, shapes] = await Promise.all(
      ["data/supply.json", "data/us-states.json"].map((u) => fetch(u, { cache: "no-cache" }).then((r) => r.json())));
    drawMap(data, shapes);
    drawTable(data);
    drawBalance(data);
    const latest = data.months.at(-1);
    document.getElementById("supply-month").textContent = month(latest);
    document.getElementById("supply-source").textContent = data.attribution;
    const top = data.flows.filter((f) => f.values.at(-1) !== null).sort((a, b) => b.values.at(-1) - a.values.at(-1))[0];
    const moved = data.flows.reduce((sum, f) => sum + (f.values.at(-1) ?? 0), 0);
    const headline = document.getElementById("supply-headline");
    headline.replaceChildren(node("strong", {}, `${million(moved)} million barrels moved between regions in ${month(latest)}`),
      document.createTextNode(top ? `. The largest flow was ${data.regions[top.from]} to ${data.regions[top.to]}, ${million(top.values.at(-1))} million.` : "."));
  }

  main().catch(() => {
    const headline = document.getElementById("supply-headline");
    if (headline) headline.textContent = "The supply figures could not be loaded.";
  });
})();

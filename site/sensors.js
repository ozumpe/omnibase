// The sensors view (OMNI-332): reads data/sensors.json (scripts/export_sensors.py,
// through sis/site_export.py). It holds days, counts and rules, never a value.
// Everything goes in through textContent or a style's numbers, never as HTML.
"use strict";

(() => {
  const USE = { exams: "Exams are built from it", events: "Marks refinery outages", record: "Kept, no model reads it yet", page: "Shown on this page only" };
  const el = (id) => document.getElementById(id);
  const day = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  const days = (v) => (v < 10 ? v.toFixed(1) : String(Math.round(v)));
  const span = ([low, high]) => (low === high ? days(low) : `${days(low)} to ${days(high)}`);
  const number = (v) => v.toLocaleString("en-US").replace("-", "−");

  function node(tag, attrs, text) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, String(v));
    if (text !== undefined) n.textContent = text;
    return n;
  }
  const row = (...cells) => { const r = node("tr"); r.append(...cells); return r; };

  // One mark on a track that runs from day 0 to the axis' end.
  function mark(kind, from, to, end) {
    const m = node("i", { class: kind });
    m.style.left = `${(100 * from) / end}%`;
    if (to !== null) m.style.width = `${(100 * (to - from)) / end}%`;
    return m;
  }

  function drawLag(feeds) {
    const shown = feeds.filter((f) => f.assumed);
    const most = Math.max(...shown.map((f) => Math.max(f.assumed[1], f.seen ? f.seen.max : 0)));
    const step = most > 40 ? 20 : 10, end = step * Math.ceil(most / step);
    const chart = el("lag-chart");
    chart.replaceChildren();
    for (const f of shown) {
      const track = node("div", { class: "lag-track" });
      if (f.seen) track.append(mark("seen-range", f.seen.min, f.seen.max, end));
      const [low, high] = f.assumed;
      track.append(low === high ? mark("assumed", low, null, end) : mark("assumed-range", low, high, end));
      if (f.seen) track.append(mark("seen", f.seen.median, null, end));
      const name = node("div", { class: "lag-name" }, f.name);
      name.append(node("small", {}, f.cadence));
      const text = f.seen ? `${days(f.seen.median)} days` : "not watched yet";
      const line = node("div", { class: "lag-row" });
      line.append(name, track, node("div", { class: f.seen ? "lag-value mono" : "lag-value muted" }, text));
      track.title = `Assumed out after ${span(f.assumed)} days.` + (f.seen ? ` First seen after ${days(f.seen.min)} to ${days(f.seen.max)} days, ${f.seen.values} values.` : "");
      chart.append(line);
    }
    const axis = node("div", { class: "lag-track lag-axis", "aria-hidden": "true" });
    for (let d = 0; d <= end; d += step) {
      const tick = node("span", {}, String(d));
      tick.style.left = `${(100 * d) / end}%`;
      axis.append(tick);
    }
    const foot = node("div", { class: "lag-row" });
    foot.append(node("div", { class: "lag-name" }), axis, node("div", { class: "lag-value muted" }, "days"));
    chart.append(foot);
  }

  function drawLevels(levels) {
    const most = Math.max(...levels.map((l) => l.kept + l.page));
    const body = el("levels");
    body.replaceChildren();
    for (const l of levels) {
      const cell = node("td", { class: "bar-cell" }), bar = node("div", { class: "level-bar" });
      for (const side of ["kept", "page"]) {
        const part = node("i", { class: side });
        part.style.width = `${(100 * l[side]) / most}%`;
        if (l[side]) bar.append(part);
      }
      cell.append(bar);
      body.append(row(node("th", { scope: "row" }, l.name), cell,
        node("td", { class: "num level" }, String(l.kept)), node("td", { class: "num" }, String(l.page))));
    }
    const sum = (side) => String(levels.reduce((total, l) => total + l[side], 0));
    const total = row(node("th", { scope: "row" }, "Total"), node("td"), node("td", { class: "num" }, sum("kept")), node("td", { class: "num" }, sum("page")));
    total.className = "total";
    body.append(total);
  }

  function drawFeeds(feeds) {
    const body = el("feeds"), all = el("every-series");
    body.replaceChildren();
    all.replaceChildren();
    for (const f of feeds) {
      const name = node("th", { scope: "row" }, f.name);
      if (f.licensed) name.append(" ", node("span", { class: "chip amber" }, "Licensed"));
      body.append(row(name, node("td", {}, f.report), node("td", {}, f.cadence), node("td", { class: "num" }, String(f.series.length)),
        node("td", { class: "num" }, f.assumed ? span(f.assumed) : "–"), node("td", { class: "num level" }, f.seen ? days(f.seen.median) : "–"),
        node("td", {}, USE[f.use])));
      for (const s of f.series) all.append(row(node("th", { scope: "row" }, `${f.name}: ${s.name}`),
        node("td", { class: "mono" }, s.id ?? "not shown"), node("td", {}, s.unit),
        node("td", { class: "num" }, `${number(s.low)} to ${number(s.high)}`)));
    }
  }

  async function main() {
    const data = await fetch("data/sensors.json", { cache: "no-cache" }).then((r) => r.json());
    drawLag(data.feeds);
    drawLevels(data.levels);
    drawFeeds(data.feeds);
    const { count, first, last } = data.captures;
    el("sensors-captures").textContent = `${count} captures, ${day(first)} to ${day(last)}`;
    const kept = data.levels.reduce((total, l) => total + l.kept, 0);
    const retail = data.feeds.find((f) => f.key === "retail");
    el("sensors-headline").replaceChildren(node("strong", {}, `We keep ${kept} series.`),
      document.createTextNode(retail && retail.seen ? ` A Monday pump price is typically ${days(retail.seen.median)} days old when we first see it.` : ""));
  }

  main().catch(() => { el("sensors-headline").textContent = "The sensor figures could not be loaded."; });
})();

// The price map (OMNI-318): reads data/prices.json (scripts/export_price_map.py,
// through sis/site_export.py) and data/us-states.json (scripts/build_us_map.py).
// Every value goes in through textContent or SVG attributes, never as HTML.
"use strict";

(() => {
  const NS = "http://www.w3.org/2000/svg";
  const KIND_WORDS = { national: "nation", region: "region", subregion: "region", state: "state", city: "city" };
  // Diverging around the U.S. average of the week shown: blue is cheaper, red dearer.
  const STOPS = {
    dark: ["#5fa8c8", "#2f6178", "#2c2c2c", "#8a4a2c", "#d0603f", "#ffb59a"],
  };

  function node(tag, attrs, text, ns) {
    const n = ns ? document.createElementNS(NS, tag) : document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, String(v));
    if (text !== undefined) n.textContent = text;
    return n;
  }
  const svgNode = (tag, attrs, text) => node(tag, attrs, text, true);
  const money = (v) => `$${v.toFixed(2)}`;
  const signed = (v) => `${v >= 0 ? "+" : "−"}$${Math.abs(v).toFixed(2)}`;
  const day = (iso) => new Date(`${iso}T12:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });

  function hex(c) { return [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16)); }
  function mix(a, b, t) {
    const [x, y] = [hex(a), hex(b)];
    return `rgb(${x.map((v, i) => Math.round(v + (y[i] - v) * t)).join(",")})`;
  }

  async function main() {
    const [prices, shapes] = await Promise.all(
      ["data/prices.json", "data/us-states.json"].map((u) => fetch(u, { cache: "no-cache" }).then((r) => r.json())));
    const byCode = Object.fromEntries(prices.areas.map((a) => [a.code, a]));
    const us = byCode.NUS;
    const weeks = prices.weeks;
    const stops = STOPS.dark;   // the page is dark only

    // One colour domain for the whole year, so the slider shows real change.
    let reach = 0.25;
    for (const a of prices.areas) {
      if (a.kind === "national") continue;
      a.values.forEach((v, i) => { if (v !== null && us.values[i] !== null) reach = Math.max(reach, Math.abs(v - us.values[i])); });
    }
    reach = Math.ceil(reach * 4) / 4;
    function colour(diff) {
      const t = Math.max(-1, Math.min(1, diff / reach));
      const eased = Math.sign(t) * Math.sqrt(Math.abs(t));   // small gaps still show
      const pos = ((eased + 1) / 2) * (stops.length - 1);
      const i = Math.min(stops.length - 2, Math.floor(pos));
      return mix(stops[i], stops[i + 1], pos - i);
    }

    // --- the map ---
    const svg = document.getElementById("price-map");
    svg.setAttribute("viewBox", shapes.viewBox);
    const tip = document.getElementById("map-tip");
    const frame = svg.parentElement;
    const statesLayer = svgNode("g", { class: "states" });
    const citiesLayer = svgNode("g", { class: "cities" });
    svg.append(statesLayer, citiesLayer);
    const statePaths = [];
    for (const s of shapes.states) {
      const code = prices.shading[s.id];
      const path = svgNode("path", { d: s.d, class: "state", "data-area": code || "" });
      path.dataset.name = s.name;
      statesLayer.append(path);
      statePaths.push(path);
    }
    const cityDots = [];
    for (const [code, [x, y]] of Object.entries(shapes.cities)) {
      if (!byCode[code]) continue;
      const g = svgNode("g", { class: "city", "data-area": code, transform: `translate(${x},${y})`, tabindex: 0 });
      g.append(svgNode("circle", { r: 9, class: "halo" }), svgNode("circle", { r: 5.5, class: "dot" }));
      citiesLayer.append(g);
      cityDots.push(g);
    }

    // --- the ranking ---
    const ranking = document.getElementById("map-ranking");
    const rows = {};
    for (const a of prices.areas) {
      const li = node("li", { "data-area": a.code, tabindex: 0 });
      li.append(node("span", { class: "name" }, a.name), node("span", { class: "kind" }, KIND_WORDS[a.kind]));
      const bar = node("span", { class: "bar" });
      bar.append(node("i"));
      li.append(bar, node("span", { class: "price" }), node("span", { class: "delta" }));
      rows[a.code] = li;
    }

    // --- the legend ---
    const legend = document.getElementById("map-legend");
    const ramp = node("div", { class: "ramp" });
    ramp.style.background = `linear-gradient(to right, ${[-1, -0.5, -0.15, 0, 0.15, 0.5, 1].map((t) => colour(t * reach)).join(",")})`;
    const ends = node("div", { class: "ends" });
    ends.append(node("span", {}, `${signed(-reach)} vs U.S.`), node("span", {}, "U.S. average"), node("span", {}, `${signed(reach)}`));
    legend.append(ramp, ends);

    // --- one week ---
    const slider = document.getElementById("map-week");
    const label = document.getElementById("map-week-label");
    slider.max = String(weeks.length - 1);
    slider.value = String(weeks.length - 1);
    let current = weeks.length - 1;
    let pinned = "SCA";          // the inspector shows California until another area is picked
    let order = [];

    // --- the inspector: one area in detail, beside the map ---
    const KIND_LABEL = { national: "Nation", region: "PADD region", subregion: "PADD sub-region", state: "State", city: "City" };
    const $ = (id) => document.getElementById(id);
    function inspect(code, stateName) {
      const a = byCode[code];
      if (!a) return;
      const v = a.values[current];
      const base = us.values[current];
      const prev = current > 0 ? a.values[current - 1] : null;
      $("inspect-kind").textContent = stateName && stateName !== a.name
        ? `State, priced as ${a.name}` : `Selected ${(KIND_LABEL[a.kind] || "area").toLowerCase()}`;
      $("inspect-name").textContent = stateName || a.name;
      $("inspect-price").textContent = v === null ? "–" : money(v);
      const vs = $("inspect-vs"), bar = $("inspect-vs-bar");
      if (v === null || base === null || code === "NUS") {
        vs.textContent = code === "NUS" ? "this is the average" : "–";
        vs.className = "mono";
        bar.style.width = "0";
      } else {
        const d = v - base;
        vs.textContent = signed(d);
        vs.className = `mono ${d > 0 ? "up-text" : d < 0 ? "down-text" : ""}`;
        const half = Math.min(50, (50 * Math.abs(d)) / reach);
        bar.style.left = d >= 0 ? "50%" : `${50 - half}%`;
        bar.style.width = `${half}%`;
        bar.style.background = colour(d);
      }
      const wk = $("inspect-week");
      if (v === null || prev === null) { wk.textContent = "–"; wk.className = "mono"; }
      else {
        wk.textContent = `${v - prev >= 0 ? "▲" : "▼"} ${money(Math.abs(v - prev))}`;
        wk.className = `mono ${v > prev ? "up-text" : v < prev ? "down-text" : ""}`;
      }
      const rank = order.indexOf(code);
      $("inspect-rank").textContent = rank < 0 ? "–" : `${rank + 1} of ${order.length}`;
    }

    function describe(code, stateName) {
      const a = byCode[code];
      const v = a && a.values[current];
      const base = us.values[current];
      if (v === null || v === undefined) return null;
      const prev = current > 0 ? a.values[current - 1] : null;
      const lines = [];
      if (stateName && stateName !== a.name) lines.push([stateName, `priced as ${a.name}`]);
      else lines.push([a.name, ""]);
      lines.push([money(v), base !== null && code !== "NUS" ? `${signed(v - base)} vs U.S.` : ""]);
      if (prev !== null) lines.push([`${v - prev >= 0 ? "▲" : "▼"} ${money(Math.abs(v - prev))}`, "on the week"]);
      return lines;
    }

    function render() {
      const base = us.values[current];
      label.textContent = `Week of ${day(weeks[current])}`;
      for (const p of statePaths) {
        const a = byCode[p.dataset.area];
        const v = a ? a.values[current] : null;
        p.style.fill = v === null || base === null ? "var(--line)" : colour(v - base);
      }
      for (const g of cityDots) {
        const v = byCode[g.dataset.area].values[current];
        g.querySelector(".dot").style.fill = v === null ? "var(--line)" : colour(v - base);
      }
      const shown = prices.areas.filter((a) => a.values[current] !== null)
        .sort((a, b) => b.values[current] - a.values[current]);
      const lo = Math.min(...shown.map((a) => a.values[current]));
      const hi = Math.max(...shown.map((a) => a.values[current]));
      ranking.replaceChildren();
      for (const a of shown) {
        const li = rows[a.code];
        const v = a.values[current];
        const prev = current > 0 ? a.values[current - 1] : null;
        const fill = li.querySelector(".bar i");
        fill.style.width = `${12 + (88 * (v - lo)) / (hi - lo || 1)}%`;
        fill.style.background = a.code === "NUS" ? "var(--fg)" : colour(v - base);
        li.querySelector(".price").textContent = money(v);
        const delta = li.querySelector(".delta");
        delta.textContent = prev === null ? "" : `${v - prev >= 0 ? "▲" : "▼"} ${Math.abs(v - prev).toFixed(2)}`;
        delta.className = `delta ${prev === null || v === prev ? "" : v > prev ? "up" : "down"}`;
        li.classList.toggle("national", a.code === "NUS");
        ranking.append(li);
      }
      order = shown.map((a) => a.code);
      inspect(pinned);
      const ca = byCode.SCA.values[current];
      const cheapest = shown.filter((a) => a.kind === "state" || a.kind === "city").at(-1);
      const headline = document.getElementById("map-headline");
      headline.replaceChildren();
      if (ca !== null && base !== null) {
        headline.append(node("strong", {}, `California ${money(ca)}`),
          document.createTextNode(`, ${signed(ca - base)} a gallon against the U.S. average of ${money(base)}`));
        if (cheapest) headline.append(document.createTextNode(`. Cheapest place surveyed: ${cheapest.name}, ${money(cheapest.values[current])}.`));
      }
    }

    // --- hover and focus, linked between map and ranking ---
    function highlight(code) {
      for (const n of document.querySelectorAll("#map [data-area].hot")) n.classList.remove("hot");
      if (!code) return;
      for (const n of document.querySelectorAll(`#map [data-area="${CSS.escape(code)}"]`)) n.classList.add("hot");
    }
    function showTip(lines, x, y) {
      tip.replaceChildren();
      for (const [big, small] of lines) {
        const row = node("div");
        row.append(node("b", {}, big));
        if (small) row.append(document.createTextNode(` ${small}`));
        tip.append(row);
      }
      tip.hidden = false;
      const box = frame.getBoundingClientRect();
      const left = Math.min(Math.max(x - box.left + 14, 4), box.width - tip.offsetWidth - 4);
      const top = y - box.top - tip.offsetHeight - 12;
      tip.style.left = `${left}px`;
      tip.style.top = `${top < 4 ? y - box.top + 18 : top}px`;
    }
    function hide() { tip.hidden = true; highlight(null); inspect(pinned); }
    function point(target, event) {
      const code = target.dataset.area;
      if (!code) return hide();
      const lines = describe(code, target.dataset.name);
      if (!lines) return hide();
      highlight(code);
      inspect(code, target.dataset.name);
      if (event && event.clientX !== undefined && event.type.startsWith("pointer")) {
        showTip(lines, event.clientX, event.clientY);
      } else {
        const r = target.getBoundingClientRect();
        showTip(lines, r.left + r.width / 2, r.top + r.height / 2);
      }
    }
    for (const n of [...statePaths, ...cityDots]) {
      n.addEventListener("pointermove", (e) => point(n, e));
      n.addEventListener("pointerleave", hide);
      n.addEventListener("focus", () => point(n));
      n.addEventListener("blur", hide);
      n.addEventListener("click", () => { if (n.dataset.area) pinned = n.dataset.area; });
    }
    for (const li of Object.values(rows)) {
      li.addEventListener("pointerenter", () => { highlight(li.dataset.area); inspect(li.dataset.area); });
      li.addEventListener("click", () => { pinned = li.dataset.area; inspect(pinned); });
      li.addEventListener("pointerleave", hide);
      li.addEventListener("focus", () => { highlight(li.dataset.area); inspect(li.dataset.area); });
      li.addEventListener("blur", hide);
    }

    // --- the slider and play ---
    slider.addEventListener("input", () => { current = Number(slider.value); stop(); render(); });
    const play = document.getElementById("map-play");
    let timer = null;
    function stop() { if (timer) { clearInterval(timer); timer = null; play.textContent = "▶"; play.setAttribute("aria-label", "Play the last year"); } }
    play.addEventListener("click", () => {
      if (timer) return stop();
      if (current >= weeks.length - 1) current = 0;
      play.textContent = "❚❚";
      play.setAttribute("aria-label", "Pause");
      timer = setInterval(() => {
        current += 1;
        slider.value = String(current);
        render();
        if (current >= weeks.length - 1) stop();
      }, 220);
      render();
    });
    render();
  }

  main().catch(() => {
    const headline = document.getElementById("map-headline");
    if (headline) headline.textContent = "The price map could not be loaded.";
  });
})();

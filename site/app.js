// The landing page's only script: reads data/site.json (written by
// scripts/export_site_data.py from every run) and fills the page. Every value goes in through
// textContent or SVG attributes, never as HTML.
"use strict";

const SVG = "http://www.w3.org/2000/svg";

function el(tag, attrs, text) {
  const node = tag.startsWith("svg:")
    ? document.createElementNS(SVG, tag.slice(4))
    : document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, String(value));
  if (text !== undefined) node.textContent = text;
  return node;
}

function setField(name, text) {
  for (const node of document.querySelectorAll(`[data-field="${name}"]`)) node.textContent = text;
}

const price = (v) => (v === null || v === undefined ? "–" : `$${v.toFixed(2)}`);
const dollars = (v) => (v === null || v === undefined ? "–" : `$${v.toFixed(2)}`);
const cents = (v) => (v === null || v === undefined ? "–" : `${(v * 100).toFixed(1)}¢`);
// A bare date (a price week) is that calendar day everywhere; a time is the visitor's own.
const zone = (iso) => (iso.length === 10 ? "UTC" : undefined);
const day = (iso) => new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric", timeZone: zone(iso) });
const shortDay = (iso) => new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: zone(iso) });
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

const SERIES = [
  ["predicted", "Its forecast", "var(--forecast)", ""],
  ["actual", "Actual", "var(--actual)", ""],
  ["baseline", "Baseline", "var(--baseline)", "5 4"],
];
const WEEK_MS = 7 * 24 * 3600 * 1000;

function placeTip(tip, frame, x, y) {
  tip.hidden = false;
  tip.style.left = `${Math.max(4, Math.min(x + 14, frame.clientWidth - tip.offsetWidth - 4))}px`;
  tip.style.top = `${Math.max(4, y - tip.offsetHeight - 10)}px`;
}

function drawChart(weeks, mergedAt) {
  const box = document.getElementById("chart");
  box.replaceChildren();
  const judged = weeks.filter((w) => w.actual !== null);
  if (judged.length < 2) {
    box.append(el("p", { class: "empty" },
      "The chart fills as weeks are scored. The first ones arrive with the next weekly run."));
    return;
  }
  const narrow = box.clientWidth > 0 && box.clientWidth < 520;
  const W = narrow ? 420 : 860, H = narrow ? 260 : 300, pad = { l: 48, r: 14, t: 26, b: 28 };
  const time = (w) => Date.parse(w.next_week);
  const values = judged.flatMap((w) => [w.predicted, w.actual, w.baseline]).filter((v) => v !== null);
  const step = [0.05, 0.1, 0.2, 0.25, 0.5, 1].find((s) => (Math.max(...values) - Math.min(...values)) / s <= 5) || 2;
  const lo = Math.floor(Math.min(...values) / step) * step, hi = Math.ceil(Math.max(...values) / step) * step;
  const t0 = time(judged[0]), t1 = time(judged[judged.length - 1]);
  const at = (t) => pad.l + ((t - t0) * (W - pad.l - pad.r)) / (t1 - t0);
  const y = (v) => pad.t + ((hi - v) * (H - pad.t - pad.b)) / (hi - lo || 1);
  const svg = el("svg:svg", { viewBox: `0 0 ${W} ${H}`, role: "img", tabindex: 0,
    "aria-label": "Forecast, baseline and actual price by week. The numbers are in the table below; arrow keys step through the weeks." });

  const live = judged.filter((w) => w.live);
  if (live.length && mergedAt) {
    const edge = Math.max(pad.l, Math.min(at(Date.parse(mergedAt)), at(time(live[0]))));
    svg.append(el("svg:rect", { x: edge, y: pad.t, width: W - pad.r - edge, height: H - pad.t - pad.b, class: "live-zone" }));
    svg.append(el("svg:line", { x1: edge, x2: edge, y1: pad.t, y2: H - pad.b, class: "live-edge" }));
    svg.append(el("svg:text", { x: W - pad.r, y: pad.t - 9, "text-anchor": "end", class: "zone-label strong" }, narrow ? "Live" : `Live since the merge, ${shortDay(mergedAt)}`));
    if (judged.length > live.length) svg.append(el("svg:text", { x: pad.l, y: pad.t - 9, class: "zone-label" }, narrow ? "Before" : "Before the merge"));
  }
  for (let v = lo; v <= hi + step / 2; v += step) {
    svg.append(el("svg:line", { x1: pad.l, x2: W - pad.r, y1: y(v), y2: y(v), stroke: "var(--line)" }));
    svg.append(el("svg:text", { x: pad.l - 6, y: y(v) + 4, "text-anchor": "end", class: "tick" }, `$${v.toFixed(2)}`));
  }
  // A missing week breaks the line: nothing was scored there.
  for (const [key, , colour, dash] of SERIES.slice().reverse()) {
    let run = [];
    const flush = () => {
      if (run.length > 1) svg.append(el("svg:polyline", { points: run.join(" "), fill: "none", stroke: colour, "stroke-width": 2, "stroke-dasharray": dash, "stroke-linejoin": "round", "stroke-linecap": "round" }));
      run = [];
    };
    judged.forEach((w, i) => {
      if (i && time(w) - time(judged[i - 1]) > WEEK_MS * 1.5) flush();
      if (w[key] === null) flush(); else run.push(`${at(time(w))},${y(w[key])}`);
    });
    flush();
  }
  for (const w of judged) svg.append(el("svg:circle", { cx: at(time(w)), cy: y(w.predicted), r: 4, fill: "var(--forecast)", stroke: "var(--panel-solid)", "stroke-width": 2 }));
  const every = Math.ceil(judged.length / (narrow ? 3 : 6));
  judged.forEach((w, i) => {
    const last = i === judged.length - 1;
    if (!last && (i % every || judged.length - 1 - i < every * 0.7)) return;
    svg.append(el("svg:text", { x: at(time(w)), y: H - 8, "text-anchor": i === 0 ? "start" : last ? "end" : "middle", class: "tick" }, shortDay(w.next_week)));
  });
  const cross = el("svg:line", { y1: pad.t, y2: H - pad.b, class: "cross", visibility: "hidden" });
  svg.append(cross);
  const tip = el("div", { class: "tip" });
  tip.hidden = true;
  let shown = judged.length - 1;
  const show = (i) => {
    shown = i;
    const w = judged[i], x = at(time(w));
    cross.setAttribute("x1", x); cross.setAttribute("x2", x); cross.setAttribute("visibility", "visible");
    tip.replaceChildren(el("div", { class: "tip-head" }, `Week of ${day(w.next_week)}${w.live ? ", live" : ", before the merge"}`));
    for (const [key, label, colour] of SERIES) {
      const row = el("div", { class: "tip-row" });
      row.append(el("i", { style: `background:${colour}` }), el("b", {}, w[key] === null ? "–" : `$${w[key].toFixed(3)}`), el("span", {}, label));
      tip.append(row);
    }
    const scale = svg.clientWidth / W;
    placeTip(tip, box, x * scale + 12, Math.max(y(w.predicted) * scale, 90));
  };
  const hide = () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); };
  svg.addEventListener("pointermove", (event) => {
    const box2 = svg.getBoundingClientRect();
    const px = ((event.clientX - box2.left) * W) / box2.width;
    let best = 0;
    judged.forEach((w, i) => { if (Math.abs(at(time(w)) - px) < Math.abs(at(time(judged[best])) - px)) best = i; });
    show(best);
  });
  svg.addEventListener("pointerleave", hide);
  svg.addEventListener("focus", () => show(shown));
  svg.addEventListener("blur", hide);
  svg.addEventListener("keydown", (event) => {
    const move = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (!move) return;
    event.preventDefault();
    show(Math.max(0, Math.min(judged.length - 1, shown + move)));
  });
  box.append(svg, tip);
  const legend = el("div", { class: "legend" });
  for (const [, label, colour] of SERIES) {
    const item = el("span");
    item.append(el("i", { style: `background:${colour}` }), document.createTextNode(label));
    legend.append(item);
  }
  box.append(legend);
}

function drawWeeks(weeks) {
  const body = document.getElementById("weeks");
  body.replaceChildren();
  for (const w of [...weeks].reverse()) {
    const tr = el("tr");
    tr.append(el("td", { class: "when mono" }, day(w.next_week) + (w.live ? " · live" : "")));
    for (const key of ["predicted", "baseline", "actual"]) tr.append(el("td", { class: "num mono" }, w[key] === null ? "–" : `$${w[key].toFixed(3)}`));
    tr.append(el("td", {}, w.beat_baseline === null ? "–" : w.beat_baseline ? "Its forecast" : "Baseline"));
    body.append(tr);
  }
}

// How each kind of attempt looks: a class, a glyph (never colour alone) and its name in the key.
const KINDS = {
  pass: ["pass", "✓", "Passed its gates"],
  merge: ["merge", "◆", "Merged by a human"],
  reject: ["fail", "×", "Rejected"],
  neutral: ["", "=", "No measurable gain"],
  close: ["", "–", "Closed by a human"],
  check: ["check", "·", "Checked, nothing to do"],
  error: ["warn", "!", "Failed to run"],
};
const QUIET = { kind: "check", verdict: "quiet run", problem: "California gas price", count: 1, cost_usd: 0, pr: null,
  why: "Checked: the live forecast's error was within its limit, so no work was needed." };
const FILTERS = [
  ["Everything", () => true],
  ["Gas price", (a) => a.problem.startsWith("California")],
  ["Practice problems", (a) => !a.problem.startsWith("California")],
];
const RUNS_SHOWN = 8;
const capital = (text) => `${text[0].toUpperCase()}${text.slice(1)}`;

function drawAttempts(data) {
  const all = data.runs.map((run) => ({ ...run, attempts: run.quiet ? [{ ...QUIET, ts: run.ts }] : run.attempts }));
  let filter = FILTERS[0][1], open = false;
  const buttons = document.getElementById("filters");
  const more = document.getElementById("more");
  const draw = () => {
    const runs = all.map((run) => ({ ...run, attempts: run.attempts.filter(filter) })).filter((run) => run.attempts.length);
    drawStrip(runs);
    drawReasons(runs);
    drawFeed(open ? runs : runs.slice(-RUNS_SHOWN), data.test_repo_url);
    more.hidden = runs.length <= RUNS_SHOWN;
    more.textContent = open ? "Show the latest runs only" : `Show all ${runs.length} runs`;
  };
  for (const [label, test] of FILTERS) {
    const button = el("button", { type: "button", "aria-pressed": String(test === filter) }, label);
    button.addEventListener("click", () => {
      filter = test;
      for (const other of buttons.children) other.setAttribute("aria-pressed", String(other === button));
      draw();
    });
    buttons.append(button);
  }
  more.addEventListener("click", () => { open = !open; draw(); });
  draw();
}

function drawStrip(runs) {
  const strip = document.getElementById("strip"), tip = document.getElementById("strip-tip");
  strip.replaceChildren();
  tip.hidden = true;
  const used = new Set();
  for (const run of runs) {
    const group = el("div", { class: "strip-run", role: "listitem" });
    const cells = el("div", { class: "strip-cells" });
    for (const a of run.attempts) {
      const [style, glyph] = KINDS[a.kind];
      used.add(a.kind);
      const cell = el("span", { class: `cell ${style}`, tabindex: 0, role: "img",
        "aria-label": `${day(a.ts)}, ${a.problem}: ${a.verdict}. ${a.why}` }, glyph);
      const show = () => {
        tip.replaceChildren(el("div", { class: "tip-head" }, `${day(a.ts)}${run.release ? ` · ${run.release}` : ""}`),
          el("b", {}, capital(a.verdict)), el("div", {}, a.problem), el("div", { class: "tip-why" }, a.why));
        const frame = strip.parentElement, c = cell.getBoundingClientRect(), f = frame.getBoundingClientRect();
        placeTip(tip, frame, c.left - f.left, c.top - f.top);
        if (c.top - f.top < tip.offsetHeight + 10) tip.style.top = `${c.bottom - f.top + 8}px`;
      };
      const hide = () => { tip.hidden = true; };
      cell.addEventListener("pointerenter", show);
      cell.addEventListener("focus", show);
      cell.addEventListener("pointerleave", hide);
      cell.addEventListener("blur", hide);
      cells.append(cell);
    }
    group.append(cells, el("span", { class: "strip-date mono" }, shortDay(run.ts)));
    strip.append(group);
  }
  const key = document.getElementById("strip-key");
  key.replaceChildren();
  for (const [kind, [style, glyph, name]] of Object.entries(KINDS)) {
    if (!used.has(kind)) continue;
    const item = el("span");
    item.append(el("i", { class: `cell ${style}`, "aria-hidden": "true" }, glyph), document.createTextNode(name));
    key.append(item);
  }
}

function drawReasons(runs) {
  const list = document.getElementById("reasons");
  list.replaceChildren();
  const counts = new Map();
  for (const a of runs.flatMap((run) => run.attempts)) {
    if (a.kind === "reject" || a.kind === "neutral") counts.set(a.why, (counts.get(a.why) || 0) + 1);
  }
  const rows = [...counts].sort((a, b) => b[1] - a[1]);
  for (const [why, count] of rows) {
    const li = el("li"), bar = el("span", { class: "bar" });
    bar.append(el("i", { style: `width:${(100 * count) / rows[0][1]}%` }));
    li.append(el("span", { class: "why" }, why), bar, el("b", { class: "mono" }, String(count)));
    list.append(li);
  }
}

function drawFeed(runs, testRepo) {
  const feed = document.getElementById("feed");
  feed.replaceChildren();
  for (const run of [...runs].reverse()) {
    const head = el("tr", { class: "run-head" }), cell = el("th", { colspan: 6, scope: "rowgroup" });
    const ideas = run.attempts.filter((a) => ["pass", "reject", "neutral"].includes(a.kind)).length;
    cell.append(el("strong", {}, day(run.ts)),
      el("span", { class: "mono" }, [run.release, ideas ? plural(ideas, "idea") : "no new code", dollars(run.cost_usd)].filter(Boolean).join(" · ")));
    head.append(cell);
    feed.append(head);
    for (const item of [...run.attempts].reverse()) {
      const tr = el("tr");
      tr.append(el("td", { class: "when mono" }, new Date(item.ts).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })));
      tr.append(el("td", {}, item.problem));
      const verdict = el("td");
      const style = { check: "", merge: "pass" }[KINDS[item.kind][0]] ?? KINDS[item.kind][0];
      verdict.append(el("span", { class: `verdict-pill ${style}` }, capital(item.verdict) + (item.count > 1 ? ` ×${item.count}` : "")));
      tr.append(verdict, el("td", {}, item.why));
      const pr = el("td");
      if (item.pr && /^\d+$/.test(item.pr)) pr.append(el("a", { href: `${testRepo}/pull/${item.pr}` }, `PR ${item.pr}`));
      else pr.textContent = "–";
      tr.append(pr, el("td", { class: "num mono" }, item.cost_usd ? dollars(item.cost_usd) : "$0"));
      feed.append(tr);
    }
  }
}

async function main() {
  const response = await fetch("data/site.json", { cache: "no-cache" });
  const data = await response.json();
  const { weeks, live, merged_at: merged } = data.scoreboard;
  const { totals, cost } = data;
  setField("question", data.question);
  setField("live_won", live.judged ? `${live.beat} of ${live.judged}` : "–");
  setField("live_error", cents(live.error_usd));
  setField("live_baseline_error", cents(live.baseline_error_usd));
  setField("ideas", String(totals.ideas));
  setField("stopped", String(totals.stopped));
  setField("runs", String(totals.runs));
  setField("accepted", String(cost.accepted));
  setField("spent", dollars(cost.spent_usd));
  setField("budget", dollars(cost.budget_usd));
  setField("per_accepted", dollars(cost.per_accepted_usd));
  const last = weeks.length ? weeks[weeks.length - 1] : null;
  document.getElementById("latest").textContent = last && last.actual !== null
    ? `Latest scored week, ${day(last.next_week)}: it said ${price(last.predicted)}, the baseline said ${price(last.baseline)}, and the price was ${price(last.actual)}.` : "";
  // Drawn while its panel may be hidden, so again once it has a width of its own.
  drawChart(weeks, merged);
  let width = document.getElementById("chart").clientWidth;
  new ResizeObserver(([entry]) => {
    const now = Math.round(entry.target.clientWidth);
    if (now && (now < 520) !== (width < 520)) drawChart(weeks, merged);
    if (now) width = now;
  }).observe(document.getElementById("chart"));
  drawWeeks(weeks);
  setField("margin", `${data.margin_pct}%`);
  document.getElementById("exam-note").textContent = merged
    ? `The rule in use passed its exam: it beat "${data.baseline}" by at least ${data.margin_pct}% on held-out history, and was merged on ${day(merged)}.`
    : `To be merged, a rule must beat "${data.baseline}" by at least ${data.margin_pct}% on held-out history.`;
  document.getElementById("record-line").textContent =
    `${plural(totals.ideas, "idea")}. ${totals.stopped} stopped. ${plural(cost.accepted, "pull request")} earned. ${dollars(cost.spent_usd)} in all.`;
  const lastRun = data.runs[data.runs.length - 1];
  setField("last_run", lastRun ? `Last run ${day(lastRun.ts)}` : "–");
  drawAttempts(data);
  setField("generated_at", day(data.generated_at));
  for (const link of document.querySelectorAll("a[data-href]")) {
    link.href = `${data.repo_url}/blob/develop/${link.dataset.href}`;
  }
}

main().catch(() => setField("question", "The page data could not be loaded."));

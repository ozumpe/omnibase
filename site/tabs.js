// The landing page's four views. The address keeps the view (#map, #tried),
// so a link can open one directly; old section anchors still land on their view.
"use strict";

(() => {
  const VIEWS = { scoreboard: "scoreboard", milestone: "scoreboard", map: "map", stocks: "map", supply: "map", tried: "tried", cost: "tried", loop: "tried", doors: "tried", sensors: "sensors", lag: "sensors", coverage: "sensors", matrix: "sensors" };
  const buttons = [...document.querySelectorAll(".tabs [data-tab]")];

  function show(name, focus) {
    const view = VIEWS[name] || "scoreboard";
    for (const b of buttons) {
      const on = b.dataset.tab === view;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
      document.getElementById(`panel-${b.dataset.tab}`).hidden = !on;
      if (on && focus) b.focus();
    }
  }

  buttons.forEach((b, i) => {
    b.addEventListener("click", () => {
      history.replaceState(null, "", b.dataset.tab === "scoreboard" ? location.pathname : `#${b.dataset.tab}`);
      show(b.dataset.tab);
    });
    b.addEventListener("keydown", (e) => {
      const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
      if (!step) return;
      const next = buttons[(i + step + buttons.length) % buttons.length];
      next.click();
      show(next.dataset.tab, true);
    });
  });
  window.addEventListener("hashchange", () => show(location.hash.slice(1)));
  show(location.hash.slice(1));
})();

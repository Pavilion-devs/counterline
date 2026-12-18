import { store, subscribe } from "./state.js";
import * as api from "./api.js";
import * as router from "./router.js";
import { $, $$, h, fmtWall, fmtUsd } from "./dom.js";
import * as Start from "./start.js";
import * as Review from "./review.js";
import * as Compare from "./compare.js";
import * as Benchmark from "./benchmark.js";
import * as How from "./howto.js";

let route = "start";

function updateChrome() {
  const run = store.run;

  const chip = $("#mode-chip");
  const replay = run ? run.kind === "replay" : !store.live;
  chip.hidden = !store.health;
  chip.className = "mode-chip " + (replay ? "is-replay" : "is-live");
  chip.replaceChildren(replay ? "Recorded replay" : "Live");
  chip.title = replay
    ? "Recorded runs of the real pipeline. They work without an API key."
    : "Live: your contract is analyzed now.";

  const ro = $("#readout");
  ro.replaceChildren();
  // the readout belongs to the contract on screen, so Start, Benchmark and How it works don't show it
  if (run && run.stage.board === "done" && !run.fatal && (route === "review" || route === "compare")) {
    const item = (label, value, unit, tip, cls) => h("div", { class: "readout-item" + (cls ? " " + cls : ""), title: tip },
      h("span", { class: "readout-label" }, label),
      h("span", { class: "readout-value" }, value, unit ? h("small", null, unit) : null));
    ro.append(item("Board", fmtWall(run.timings.board_wall), "wall", "Wall time until the risk board was on screen (Rune Pass 1), network included."));
    if (typeof run.timings.board_server === "number") {
      ro.append(item("Rune", fmtWall(run.timings.board_server), "server", "Fireworks' own processing time for the 18 checks, without the network.", "is-server"));
    }
    if (run.stage.done && typeof run.timings.total_wall === "number") {
      ro.append(item("Full review", fmtWall(run.timings.total_wall), "wall", "Wall time until every quote and number was checked."));
    }
    if (typeof run.cost === "number") ro.append(item("Cost", fmtUsd(run.cost), null, "Fireworks spend for this analysis."));
    ro.hidden = false;
  } else ro.hidden = true;

  for (const a of $$(".nav-item[data-needs-run]")) {
    const off = !run;
    a.setAttribute("aria-disabled", off ? "true" : "false");
    a.title = off ? "Open a contract first" : navLabel(a);
    if (run) a.href = a.dataset.route === "review" ? `#/review/${encodeURIComponent(run.id)}` : `#/compare/${encodeURIComponent(compareId(run))}`;
  }
}

const navLabel = (a) => (a.querySelector(".nav-label") || {}).textContent || "";

// Compare is keyed by v1: for a v2 run (replay or live) that's the run it was compared with
function compareId(run) {
  if (run.isV2) return run.v1Sample || run.prevDocParam || run.prevId || run.id;
  return run.id;
}

function setNav(name) {
  for (const a of $$(".nav-item")) {
    if (a.dataset.route === name) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
}

async function boot() {
  router.register("start", Start);
  router.register("review", Review);
  router.register("compare", Compare);
  router.register("benchmark", Benchmark);
  router.register("how", How);

  for (const a of $$(".nav-item[data-needs-run]")) {
    a.addEventListener("click", (e) => { if (a.getAttribute("aria-disabled") === "true") e.preventDefault(); });
  }
  for (const a of $$(".nav-item")) a.title = navLabel(a);
  document.addEventListener("route", (e) => { route = e.detail.name; setNav(route); updateChrome(); });
  subscribe(updateChrome);

  const [hr, sr] = await Promise.all([api.getHealth(), api.getSamples()]);
  store.health = hr.ok ? hr.body : null;
  store.live = !!(store.health && store.health.live && !store.health.replay_only);
  store.samples = sr.ok && Array.isArray(sr.body) ? sr.body : [];
  store.serverDown = !hr.ok;

  const product = (store.health && store.health.product) || "";
  if (product) document.title = store.health.description ? `${product}: ${store.health.description}` : product;
  $("#product-name").textContent = product;
  for (const el of $$("[data-product]")) el.textContent = product || "This tool";

  updateChrome();
  router.start();
}

boot();

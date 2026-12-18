// Review: risk board (left), the contract as a page (centre), details (right
// card at 1400px+, slide-over below that, a tab on phones).

import { store, subscribe } from "./state.js";
import { h, icon, $$, fmtP, fmtWall, BAND_NAME, reducedMotion } from "./dom.js";
import {
  startReplay, isSampleId, selectCheck, boardGroups, flaggedIds, pillFor, tintFor,
  quoteStatus, REASON, retry, isConcern, pendingText,
} from "./run.js";
import * as Inspector from "./inspector.js";
import * as Money from "./money.js";
import { go } from "./router.js";

let ui = null;
let unsub = null;

const ZOOM = [13, 14, 15, 16, 17, 18];
const TINT_RANK = { risk: 0, ask: 1, ok: 2, info: 3, approx: 4 };

/* ================= mount ================= */

export function mount(view, param) {
  if (!param) {
    if (store.run) { go(`#/review/${encodeURIComponent(store.run.id)}`, true); return; }
    view.append(emptyState(false));
    return;
  }
  if (!store.run || store.run.id !== param) {
    if (isSampleId(param)) startReplay(param);
    else { view.append(emptyState(true)); return; }
  }
  document.body.classList.add("fit");
  ui = build(view);
  unsub = subscribe(update);
  document.addEventListener("keydown", onKey);
  update("run");
}

export function unmount() {
  if (ui && ui.phoneMq) ui.phoneMq.removeEventListener("change", ui.paneRoles);
  if (unsub) unsub();
  unsub = null;
  ui = null;
  document.body.classList.remove("fit");
  document.removeEventListener("keydown", onKey);
}

function emptyState(unknown) {
  return h("div", { class: "empty" },
    icon(unknown ? "clock-counter-clockwise" : "file-text", "duotone"),
    h("h2", null, unknown ? "This analysis isn't open any more" : "Nothing open yet"),
    h("p", null, unknown
      ? "Live analyses are kept on the server for 30 minutes and aren't saved in the browser. Analyze the contract again, or open a recorded sample."
      : "Open a recorded sample or upload a contract to see its risk board."),
    h("a", { class: "btn btn-dark", href: "#/start" }, "Go to Start"),
  );
}

/* ================= build ================= */

function build(view) {
  const u = { rows: new Map(), groups: new Map(), sectionsRev: -1, marksKey: "", selKey: "", runUid: null, expanded: null, autoRev: -1, zoom: 2, orderKey: "", headKey: "", bannerKey: "" };

  u.title = h("h1");
  u.sub = h("p");
  u.progress = h("ol", { class: "progress", "aria-label": "Analysis progress" });
  u.banner = h("div", { class: "run-banner", "aria-live": "polite" });
  u.money = h("div", { class: "money-slot" });

  const PANE_ID = { board: "pane-board", doc: "pane-doc", details: "inspector" };
  const segBtn = (pane, label) => h("button", { type: "button", role: "tab", id: `tab-${pane}`, "aria-controls": PANE_ID[pane], "aria-selected": pane === "board" ? "true" : "false", tabindex: pane === "board" ? "0" : "-1", dataset: { pane }, onClick: () => setPane(pane) }, label);
  u.seg = h("div", { class: "segmented", role: "tablist", "aria-label": "Show" }, segBtn("board", "Risks"), segBtn("doc", "Contract"), segBtn("details", "Details"));
  u.seg.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    const order = ["board", "doc", "details"];
    const i = order.indexOf(ui.grid.dataset.pane);
    const next = order[(i + (e.key === "ArrowRight" ? 1 : -1) + order.length) % order.length];
    e.preventDefault();
    setPane(next);
    ui.seg.querySelector(`[data-pane="${next}"]`).focus();
  });

  // board
  u.counts = h("p", { class: "board-counts" });
  u.boardScroll = h("div", { class: "board-scroll" });
  u.board = h("section", { class: "card board-card", id: "pane-board", "aria-labelledby": "board-h" },
    h("header", { class: "card-head" }, h("h2", { id: "board-h" }, "Risk board")),
    u.counts, u.boardScroll);

  // contract
  u.page = h("article", { class: "page", "aria-label": "Contract text" });
  u.page.addEventListener("click", onMarkClick);
  u.docScroll = h("div", { class: "doc-scroll" }, u.page);
  u.zoomValue = h("span", { class: "zoom-value", "aria-live": "polite" });
  const zoomOut = h("button", { class: "icon-btn on-card", type: "button", "aria-label": "Smaller text", onClick: () => setZoom(-1) }, icon("minus"));
  const zoomIn = h("button", { class: "icon-btn on-card", type: "button", "aria-label": "Larger text", onClick: () => setZoom(1) }, icon("plus"));
  u.docName = h("span", { class: "card-sub" });
  u.makeV2 = h("a", { class: "btn btn-quiet btn-sm", href: "#/start", hidden: true }, icon("pencil-simple-line"), "Edit a clause, run v2");
  u.footSel = h("div", { class: "sel" });
  u.draftBtn = h("button", { class: "btn btn-primary draft-btn", type: "button", onClick: onDraft }, icon("pencil-simple-line"), "Draft counter-wording");
  // at 861 to 1399px the details are a slide-over: this opens it without drafting anything
  u.detailsBtn = h("button", { class: "btn btn-quiet details-btn", type: "button", "aria-controls": "inspector", onClick: () => openInspector() }, icon("info"), "Details");
  u.prevBtn = h("button", { class: "icon-btn on-card", type: "button", "aria-label": "Previous flagged check (k)", onClick: () => step(-1) }, icon("caret-left"));
  u.nextBtn = h("button", { class: "icon-btn on-card", type: "button", "aria-label": "Next flagged check (j)", onClick: () => step(1) }, icon("caret-right"));
  u.stepCount = h("span", { class: "count" });
  u.doc = h("section", { class: "card doc-card", id: "pane-doc", "aria-labelledby": "doc-h" },
    h("header", { class: "card-head" },
      h("div", null, h("h2", { id: "doc-h" }, "Contract"), u.docName),
      h("div", { class: "doc-tools" }, u.makeV2, zoomOut, u.zoomValue, zoomIn)),
    u.docScroll,
    h("footer", { class: "doc-foot" }, u.footSel, u.detailsBtn, u.draftBtn, h("div", { class: "steps" }, u.prevBtn, u.stepCount, u.nextBtn)),
  );

  // details
  u.insp = h("aside", { class: "card inspector", id: "inspector", "aria-label": "Details", tabindex: "-1" });

  u.scrim = h("div", { class: "scrim", "aria-hidden": "true", onClick: () => closeInspector() });
  u.grid = h("div", { class: "review-grid", dataset: { pane: "board" } }, u.board, u.doc, u.scrim, u.insp);
  // the three cards are tab panels only while the phone tabs are showing
  u.phoneMq = window.matchMedia("(max-width: 860px)");
  u.paneRoles = () => {
    const phone = u.phoneMq.matches;
    for (const [el, tab, own] of [[u.board, "tab-board", "board-h"], [u.doc, "tab-doc", "doc-h"], [u.insp, "tab-details", null]]) {
      if (phone) { el.setAttribute("role", "tabpanel"); el.setAttribute("aria-labelledby", tab); }
      else { el.removeAttribute("role"); if (own) el.setAttribute("aria-labelledby", own); else el.removeAttribute("aria-labelledby"); }
    }
  };
  u.phoneMq.addEventListener("change", u.paneRoles);
  u.paneRoles();

  const head = h("div", { class: "review-head" }, h("div", { class: "review-title" }, u.title, u.sub), u.progress);
  view.append(h("div", { class: "review" }, head, u.banner, u.money, u.seg, u.grid));
  applyZoom(u);
  return u;
}

/* ================= update ================= */

function update() {
  const run = store.run;
  if (!run || !ui) return;
  if (ui.runUid !== run.uid) resetFor(run);
  renderHead(run);
  renderBanner(run);
  Money.render(ui.money, run);
  renderBoard(run);
  renderPage(run);
  applySelection(run);
  renderFoot(run);
  Inspector.render(ui.insp, run, { onClose: closeInspector, isSlideOver, openInspector });
}

function resetFor(run) {
  ui.runUid = run.uid;
  ui.rows.clear();
  ui.groups.clear();
  ui.boardScroll.replaceChildren();
  ui.sectionsRev = -1;
  ui.marksKey = "";
  ui.selKey = "";
  ui.orderKey = "";
  ui.headKey = "";
  ui.bannerKey = "";
  ui.autoRev = -1;
  // coming back to a run (from Compare, say) keeps its selected check open
  ui.expanded = run.selected || null;
  closeInspector(true);
}

function renderHead(run) {
  ui.title.textContent = run.title || "Contract";
  ui.title.title = run.title || "";
  const bits = [];
  if (run.kind === "replay") bits.push(run.recordedOn ? `Recorded replay of a live run on ${run.recordedOn}` : "Recorded replay of a live run");
  else bits.push("Live analysis");
  if (run.subtitle && !/^\d{4}$/.test(run.subtitle)) bits.push(String(run.subtitle).replace(/\.+$/, ""));
  ui.sub.textContent = bits.join(". ") + ".";
  ui.sub.title = ui.sub.textContent;
  ui.docName.textContent = run.sections.length ? `${run.sections.length} sections` : "";
  ui.makeV2.hidden = !(run.kind === "live" && !run.isV2 && run.stage.done && !run.fatal);
  ui.makeV2.href = `#/compare/${encodeURIComponent(run.id)}`;

  const st = run.stage;
  const tm = run.timings;
  // rebuilt only when a step changes, so nothing else on the page loses focus
  const headKey = [run.uid, st.board, st.confirm, st.numbers, tm.board_wall, tm.confirm_wall, tm.numbers_wall].join("|");
  if (headKey === ui.headKey) return;
  ui.headKey = headKey;
  const stepItem = (label, state, t) => {
    const ic = state === "done" ? icon("check-circle", "fill") : state === "failed" ? icon("warning-circle", "fill") : icon("circle-dashed");
    const timed = state === "done" && typeof t === "number";
    return h("li", { class: state === "done" ? "is-done" : state === "failed" ? "is-done is-failed" : "", title: timed ? `${label}: ${fmtWall(t)} wall time` : null },
      ic, label, timed ? h("span", { class: "t" }, fmtWall(t)) : null,
      state === "failed" ? h("span", { class: "t" }, "partial") : null);
  };
  ui.progress.replaceChildren(
    stepItem("Rune scan", st.board, run.timings.board_wall),
    stepItem("Quote check", st.confirm, run.timings.confirm_wall),
    stepItem("Deal math", st.numbers, run.timings.numbers_wall),
  );
}

function renderBanner(run) {
  const v1 = run.v1Sample || run.prevDocParam || run.prevId;
  const key = [run.uid, run.fatal, run.liveOnly, run.system2Error, (run.warnings || []).join("\n"), run.isV2, v1].join("|");
  if (key === ui.bannerKey) return;
  ui.bannerKey = key;
  const notes = [];
  if (run.fatal) {
    notes.push(h("div", { class: "note note-risk" }, icon("warning-circle"),
      h("div", null, h("p", null, run.fatal), h("button", { class: "link-btn", type: "button", onClick: retry }, "Try again"))));
  }
  if (run.liveOnly) {
    notes.push(h("div", { class: "note" }, icon("info"), h("p", null, run.liveOnly)));
  }
  if (run.system2Error) {
    notes.push(h("div", { class: "note note-ask" }, icon("scales"),
      h("p", null, "The quote check couldn't run, so the checks that needed it are marked Ask a lawyer. Rune's scores still stand.")));
  }
  for (const w of run.warnings || []) notes.push(h("div", { class: "note" }, icon("info"), h("p", null, String(w))));
  if (run.isV2 && !run.fatal && v1) {
    notes.push(h("div", { class: "note" }, icon("git-diff"),
      h("p", null, "This is v2, the edited version. ", h("a", { href: `#/compare/${encodeURIComponent(v1)}` }, "See what changed from v1"))));
  }
  ui.banner.replaceChildren(...notes);
  ui.banner.hidden = !notes.length;
}

/* ================= board ================= */

function renderBoard(run) {
  if (run.stage.board !== "done") {
    ui.counts.textContent = run.fatal ? "" : "Rune is scanning the contract…";
    return;
  }
  const all = run.ids.map((id) => run.checks[id]).filter(Boolean);
  if (run.confirmed) {
    const n = (f) => all.filter(f).length;
    const conf = n((c) => c.polarity === "risk" && c.bucket === "CONFIRMED");
    const ask = n((c) => c.bucket === "ASK_A_LAWYER");
    const miss = n((c) => c.polarity === "protective" && c.bucket === "NOT_FLAGGED");
    const parts = [`${conf} confirmed ${conf === 1 ? "risk" : "risks"}`, `${ask} for a lawyer`];
    if (miss) parts.push(`${miss} ${miss === 1 ? "protection" : "protections"} not found`);
    ui.counts.textContent = `${all.length} checks: ${parts.join(", ")}.`;
  } else {
    ui.counts.textContent = run.stage.done
      ? `Rune scored ${all.length} checks. The quote check didn't finish.`
      : `Rune scored ${all.length} checks. ` + (run.slow
        ? "The quote check is taking longer than usual. These scores already stand; the quotes fill in when it finishes."
        : "Checking quotes…");
  }

  const groups = boardGroups(run);
  const orderKey = groups.map((g) => g.key + ":" + g.shown.map((c) => c.id).join(",") + "/" + g.hidden.map((c) => c.id).join(",")).join(";");
  const reorder = orderKey !== ui.orderKey;
  const before = reorder && ui.orderKey && !reducedMotion() ? snapshot() : null;
  const active = reorder && ui.boardScroll.contains(document.activeElement) ? document.activeElement : null;

  for (const g of groups) {
    let ge = ui.groups.get(g.key);
    if (!ge) {
      ge = { list: h("ul", { class: "rows" }), hiddenList: h("ul", { class: "rows", hidden: true }), open: false };
      ge.toggle = h("button", { class: "below-toggle", type: "button", "aria-expanded": "false", onClick: () => {
        ge.open = !ge.open; ge.hiddenList.hidden = !ge.open; ge.toggle.setAttribute("aria-expanded", String(ge.open)); paintToggle(ge);
      } });
      ge.wrap = h("div", { class: "board-group" }, h("h3", null, g.title), ge.list, ge.toggle, ge.hiddenList);
      ui.groups.set(g.key, ge);
    }
    // rows update in place on every pass; they move only when the order changes
    // (append() re-inserts a node, which would drop keyboard focus)
    const shown = g.shown.map((c) => rowEl(run, c));
    const hidden = g.hidden.map((c) => rowEl(run, c));
    if (reorder) { ge.list.append(...shown); ge.hiddenList.append(...hidden); }
    if (ge.count !== g.hidden.length) { ge.count = g.hidden.length; paintToggle(ge); }
    ge.toggle.hidden = !g.hidden.length;
  }
  if (reorder) {
    // keep groups in a fixed order
    const want = ["risk", "protective", "info"].map((k) => ui.groups.get(k)).filter(Boolean).map((g) => g.wrap);
    if (want.some((w, i) => ui.boardScroll.children[i] !== w)) ui.boardScroll.append(...want);
    // a row that moved while focused gets its focus back
    if (active && active.isConnected && document.activeElement !== active) active.focus({ preventScroll: true });
  }

  if (reorder) { ui.orderKey = orderKey; if (before) flip(before); }
}

function paintToggle(ge) {
  ge.toggle.replaceChildren(
    h("span", null, `${ge.count} below review threshold`),
    h("span", { class: "pill pill-muted" }, ge.open ? "Hide" : "Show"),
  );
}

function rowEl(run, c) {
  let r = ui.rows.get(c.id);
  if (!r) {
    const head = h("button", { class: "row-head", type: "button", "aria-expanded": "false", "aria-controls": `rb-${c.id}` });
    const body = h("div", { class: "row-body", id: `rb-${c.id}`, hidden: true });
    const li = h("li", { class: "row", dataset: { cid: c.id } }, head, body);
    head.addEventListener("click", () => onRowClick(c.id));
    r = { li, head, body, key: "" };
    ui.rows.set(c.id, r);
  }
  const key = [c.bucket, c.verifying, c.p, c.band, c.quote_status, c.reason, c.true_section, c.cited_section, c.hint && c.hint[0], run.confirmed, run.stage.done].join("|");
  if (r.key !== key) {
    r.key = key;
    const pill = pillFor(c);
    r.head.replaceChildren(
      h("span", { class: "chev" }, icon("caret-right")),
      h("span", { class: "row-name" }, c.name,
        c.benchmarked === false ? h("span", { class: "tag", title: "This check isn't covered by the benchmark" }, "Not benchmarked") : null),
      h("span", { class: `pill ${pill.cls}` }, pill.text),
    );
    r.body.replaceChildren(...rowBody(run, c));
    r.li.classList.toggle("is-pinned", c.id === "CUAD_UNCAPPED_LIABILITY" && c.bucket === "ASK_A_LAWYER");
  }
  return r.li;
}

function rowBody(run, c) {
  const out = [];
  const line = (ic, text, cls) => h("p", { class: "line" + (cls ? " " + cls : "") }, ic, h("span", null, text));
  if (!c.bucket) {
    out.push(line(icon("circle-dashed"), pendingText(run, c), "muted"));
  } else {
    const qs = quoteStatus(c);
    if (qs) out.push(h("p", { class: `line qstatus ${qs.cls}` }, icon(qs.icon, qs.cls === "ok" ? "fill" : "regular"), h("span", null, qs.text)));
    if (c.bucket === "ASK_A_LAWYER" && REASON[c.reason]) out.push(line(icon("scales"), REASON[c.reason]));
    if (c.bucket === "NOT_FLAGGED" && c.polarity !== "protective") out.push(line(icon("info"), "Below the review threshold. Not a guarantee it's absent.", "muted"));
    if (c.bucket === "NOT_FLAGGED" && c.polarity === "protective") out.push(line(icon("info"), "No clause like this was found. Consider asking for one."));
  }
  const band = c.band ? `, ${BAND_NAME[c.band] || c.band}` : "";
  out.push(h("p", { class: "line muted" }, h("span", null, `Rune ${fmtP(c.p)}${band}`)));
  const target = c.true_section || (c.hint && c.hint[0]);
  if (target) {
    out.push(h("button", { class: "link-btn", type: "button", onClick: (e) => { e.stopPropagation(); showInContract(c.id); } },
      icon("arrow-square-out"), c.true_section ? "Show in contract" : "Show Rune's best guess"));
  }
  return out;
}

function snapshot() {
  const m = new Map();
  for (const [id, r] of ui.rows) if (r.li.isConnected && r.li.offsetParent) m.set(id, r.li.getBoundingClientRect().top);
  return m;
}
function flip(before) {
  for (const [id, r] of ui.rows) {
    const top0 = before.get(id);
    if (top0 == null || !r.li.offsetParent) continue;
    const dy = top0 - r.li.getBoundingClientRect().top;
    if (Math.abs(dy) > 1) r.li.animate([{ transform: `translateY(${dy}px)` }, { transform: "none" }], { duration: 240, easing: "cubic-bezier(0.2, 0.7, 0.2, 1)" });
  }
}

function onRowClick(cid) {
  const run = store.run;
  if (run.selected === cid) {
    ui.expanded = ui.expanded === cid ? null : cid;
    ui.selKey = "";
    applySelection(run);
    return;
  }
  ui.expanded = cid;
  selectCheck(cid, "row");
}

function showInContract(cid) {
  const run = store.run;
  ui.expanded = cid;
  if (run.selected !== cid) selectCheck(cid, "row");
  if (isPhone()) setPane("doc");
  scrollToSelection(run, true);
}

/* ================= contract page ================= */

function renderPage(run) {
  if (ui.sectionsRev !== run.sectionsRev) {
    ui.sectionsRev = run.sectionsRev;
    ui.marksKey = "";
    ui.selKey = "";
    ui.clauses = new Map();
    const kids = [];
    for (const s of run.sections) {
      const textEl = h("div", { class: "clause-text" });
      textEl.textContent = s.text;
      const body = h("div", { class: "clause-body" }, textEl);
      const sec = h("section", { class: "clause", dataset: { sid: s.id }, id: `cl-${s.id}` }, h("span", { class: "sid" }, s.id), body);
      ui.clauses.set(s.id, { sec, body, textEl, text: s.text, marked: false });
      kids.push(sec);
    }
    if (!kids.length) kids.push(h("p", { class: "card-sub" }, run.fatal || run.liveOnly ? "" : "Loading the contract…"));
    ui.page.replaceChildren(...kids);
  }
  const key = `${run.uid}|${run.marksRev}|${run.sectionsRev}`;
  if (key !== ui.marksKey && ui.clauses) {
    ui.marksKey = key;
    applyMarks(run);
    ui.selKey = "";
  }
}

function applyMarks(run) {
  const bySid = new Map();
  for (const c of Object.values(run.checks)) {
    if (!c.bucket || c.bucket === "NOT_FLAGGED") continue;
    if (!["verified", "corrected", "approx"].includes(c.quote_status)) continue;
    if (!c.true_section || typeof c.quote_start !== "number" || typeof c.quote_end !== "number" || c.quote_end <= c.quote_start) continue;
    if (!bySid.has(c.true_section)) bySid.set(c.true_section, []);
    bySid.get(c.true_section).push({ start: c.quote_start, end: c.quote_end, cid: c.id, tint: tintFor(c) });
  }
  for (const [sid, cl] of ui.clauses) {
    const ranges = bySid.get(sid) || [];
    if (!ranges.length && !cl.marked) continue;
    paintSegments(cl, ranges);
    cl.marked = ranges.length > 0;
  }
}

function paintSegments(cl, ranges) {
  const text = cl.text;
  const len = text.length;
  const ok = ranges.filter((r) => r.start >= 0 && r.end <= len);
  if (!ok.length) { cl.textEl.textContent = text; return; }
  const cuts = new Set([0, len]);
  for (const r of ok) { cuts.add(r.start); cuts.add(r.end); }
  const pts = [...cuts].sort((a, b) => a - b);
  const frag = document.createDocumentFragment();
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    if (a === b) continue;
    const seg = text.slice(a, b);
    const cover = ok.filter((r) => r.start <= a && r.end >= b).sort((x, y) => TINT_RANK[x.tint] - TINT_RANK[y.tint]);
    if (!cover.length) { frag.append(document.createTextNode(seg)); continue; }
    const m = document.createElement("mark");
    m.className = `hl hl-${cover[0].tint}` + (cover.length > 1 ? " is-overlap" : "");
    m.dataset.cids = cover.map((r) => r.cid).join(" ");
    m.textContent = seg;
    frag.append(m);
  }
  cl.textEl.replaceChildren(frag);
}

function onMarkClick(e) {
  const m = e.target.closest && e.target.closest("mark.hl");
  if (!m) return;
  const run = store.run;
  const cids = (m.dataset.cids || "").split(" ").filter(Boolean);
  if (!cids.length) return;
  const i = cids.indexOf(run.selected);
  const next = cids[(i + 1) % cids.length];
  ui.expanded = next;
  selectCheck(next, "mark");
}

/* ================= selection ================= */

function applySelection(run) {
  const cid = run.selected;
  const key = `${run.uid}|${run.selRev}|${ui.marksKey}|${ui.expanded}|${run.confirmed}`;
  if (key === ui.selKey) return;
  const first = !ui.selKey.startsWith(`${run.uid}|`);
  ui.selKey = key;
  // an automatic pick opens its row once; after that, the person's own open/close wins
  if (run.selectReason === "auto" && ui.autoRev !== run.selRev) { ui.autoRev = run.selRev; ui.expanded = cid; }

  for (const [id, r] of ui.rows) {
    const sel = id === cid;
    r.li.classList.toggle("is-selected", sel);
    const open = sel && ui.expanded === id;
    r.head.setAttribute("aria-expanded", String(open));
    r.body.hidden = !open;
    if (sel) {
      // a selected row inside the folded list must be visible
      const ge = [...ui.groups.values()].find((g) => g.hiddenList.contains(r.li));
      if (ge && !ge.open) { ge.open = true; ge.hiddenList.hidden = false; ge.toggle.setAttribute("aria-expanded", "true"); paintToggle(ge); }
    }
  }

  // marks, chip and hint wash on the page
  if (ui.chip) { ui.chip.remove(); ui.chip = null; }
  for (const m of $$("mark.hl.is-selected", ui.page)) m.classList.remove("is-selected");
  for (const el of $$(".clause.is-hinted", ui.page)) el.classList.remove("is-hinted");
  for (const el of $$(".hint-note", ui.page)) el.remove();
  ui.target = null;
  const c = cid && run.checks[cid];
  if (c && ui.clauses) {
    const marks = $$("mark.hl", ui.page).filter((m) => (m.dataset.cids || "").split(" ").includes(cid));
    if (marks.length) {
      for (const m of marks) m.classList.add("is-selected");
      const qs = quoteStatus(c);
      if (qs && qs.chip) {
        ui.chip = h("span", { class: "mchip" + (qs.cls === "approx" ? " is-approx" : ""), contenteditable: "false" },
          icon(qs.icon, qs.cls === "ok" ? "fill" : "regular"), qs.chip);
        marks[marks.length - 1].after(ui.chip);
      }
      ui.target = marks[0];
    } else {
      const sid = c.true_section || (c.hint && c.hint[0]);
      const cl = sid && ui.clauses.get(sid);
      if (cl) {
        cl.sec.classList.add("is-hinted");
        if (!c.true_section) cl.body.prepend(h("p", { class: "hint-note" }, icon("crosshair-simple"), "Rune's best guess for where this is"));
        else if (c.quote_status === "approx") cl.body.prepend(h("p", { class: "hint-note" }, icon("approximate-equals"), "Approximate match in this section, not word for word"));
        ui.target = cl.sec;
      }
    }
  }
  const reason = run.selectReason;
  if (reason === "row" || reason === "step" || reason === "auto" || first) scrollToSelection(run, reason !== "auto");
  // arriving from elsewhere (Compare's "See it in v2"), the board shows the selected row too
  if (first && cid && ui.rows.get(cid)) ui.rows.get(cid).li.scrollIntoView({ block: "nearest" });
}

function scrollToSelection(run, flash) {
  const el = ui && ui.target;
  if (!el) return;
  const box = ui.docScroll;
  const top = el.getBoundingClientRect().top - box.getBoundingClientRect().top + box.scrollTop - box.clientHeight * 0.28;
  box.scrollTo({ top: Math.max(0, top), behavior: reducedMotion() ? "auto" : "smooth" });
  if (flash && ui.chip) { ui.chip.classList.remove("flash"); void ui.chip.offsetWidth; ui.chip.classList.add("flash"); }
}

/* ================= footer, keys, panes ================= */

function renderFoot(run) {
  const c = run.selected && run.checks[run.selected];
  if (c) {
    const pill = pillFor(c);
    const ic = pill.cls === "pill-risk" ? icon("warning", "fill") : pill.cls === "pill-ask" ? icon("scales", "fill") : pill.cls === "pill-ok" ? icon("shield-check", "fill") : icon("file-text");
    ic.style.color = pill.cls === "pill-risk" ? "var(--risk-ink)" : pill.cls === "pill-ask" ? "var(--ask-ink)" : pill.cls === "pill-ok" ? "var(--ok-ink)" : "var(--ink-muted)";
    ui.footSel.replaceChildren(ic, h("span", null, c.name));
  } else ui.footSel.replaceChildren();

  ui.detailsBtn.disabled = !c;
  const can = !!c && isConcern(c) && run.stage.done && !run.fatal;
  ui.draftBtn.disabled = !can;
  ui.draftBtn.title = !c ? "" : !isConcern(c) ? "Counter-wording is for flagged risks and missing protections." : !run.stage.done ? "Available when the analysis finishes." : "";

  const flagged = flaggedIds(run);
  const i = flagged.indexOf(run.selected);
  ui.stepCount.textContent = flagged.length ? `${i >= 0 ? i + 1 : "–"} of ${flagged.length}` : "0 of 0";
  ui.prevBtn.disabled = ui.nextBtn.disabled = !flagged.length;
}

function step(dir) {
  const run = store.run;
  const flagged = flaggedIds(run);
  if (!flagged.length) return;
  const i = flagged.indexOf(run.selected);
  const n = flagged.length;
  const next = flagged[i < 0 ? (dir > 0 ? 0 : n - 1) : (i + dir + n) % n];
  ui.expanded = next;
  selectCheck(next, "step");
  const r = ui && ui.rows.get(next);
  if (r) r.li.scrollIntoView({ block: "nearest", behavior: reducedMotion() ? "auto" : "smooth" });
}

function onDraft() {
  const run = store.run;
  if (!run || !run.selected) return;
  openInspector();
  Inspector.draft(run, run.selected);
}

const isPhone = () => window.matchMedia("(max-width: 860px)").matches;
function isSlideOver() { return window.matchMedia("(max-width: 1399px) and (min-width: 861px)").matches; }

function openInspector() {
  if (!ui) return;
  if (isPhone()) { setPane("details"); return; }
  if (isSlideOver()) {
    ui.grid.classList.add("is-inspecting");
    ui.lastFocus = document.activeElement;
    setTimeout(() => ui && ui.insp.focus({ preventScroll: true }), 30);
  }
}
function closeInspector(silent) {
  if (!ui) return;
  const was = ui.grid.classList.contains("is-inspecting");
  ui.grid.classList.remove("is-inspecting");
  if (was && !silent && ui.lastFocus && ui.lastFocus.isConnected) ui.lastFocus.focus({ preventScroll: true });
}

function setPane(pane) {
  ui.grid.dataset.pane = pane;
  for (const b of ui.seg.querySelectorAll("button")) {
    b.setAttribute("aria-selected", String(b.dataset.pane === pane));
    b.tabIndex = b.dataset.pane === pane ? 0 : -1;
  }
  if (pane === "doc") requestAnimationFrame(() => scrollToSelection(store.run, false));
}

function setZoom(d) {
  ui.zoom = Math.max(0, Math.min(ZOOM.length - 1, ui.zoom + d));
  applyZoom(ui);
}
function applyZoom(u) {
  const px = ZOOM[u.zoom];
  u.page.style.setProperty("--doc-size", px + "px");
  u.zoomValue.textContent = Math.round((px / 15) * 100) + "%";
}

function onKey(e) {
  if (!ui) return;
  // Esc closes the slide-over even while typing in it; the wording is kept
  if (e.key === "Escape" && ui.grid.classList.contains("is-inspecting")) { closeInspector(); return; }
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.key === "j") { e.preventDefault(); step(1); }
  else if (e.key === "k") { e.preventDefault(); step(-1); }
}

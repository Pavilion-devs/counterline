// The analysis on screen: opens the SSE stream, folds every event into
// store.run, and holds the board logic shared by Review and Compare.

import { store, emit } from "./state.js";
import * as api from "./api.js";
import { fmtP, reducedMotion } from "./dom.js";

let stream = null;
let stopPump = null;
let slowTimer = null;
let uid = 0;

/* ---------------- samples ---------------- */

export function sampleById(id) { return store.samples.find((s) => s.id === id) || null; }
export function v2Base(id) { return store.samples.find((s) => s.replay && s.replay.v2 === id) || null; }
export function isSampleId(id) { return !!(sampleById(id) || v2Base(id)); }

const cap = (w) => w.charAt(0) + w.slice(1).toLowerCase();

/** Display title for a sample: the API's display_title when present, else a
 *  careful reading of the CUAD file name (never a guess at a truncated word). */
export function sampleTitle(s) {
  if (!s) return { title: "Recorded sample", sub: "" };
  if (s.display_title) {
    // "Service agreement between A and B." → "Between A and B" (the title already names the type)
    const blurb = String(s.blurb || "").trim().replace(/\.+$/, "");
    const parties = (blurb.match(/\bbetween (.+)$/i) || [])[1];
    return { title: s.display_title, sub: parties ? `Between ${parties}` : blurb };
  }
  const raw = String(s.title || s.id);
  const head = raw.split(/[-_]EX-|-EX-/)[0].split("_")[0];
  const year = (raw.match(/(?:19|20)\d\d/) || [""])[0];
  const kind = raw.includes("EX-") ? raw.slice(raw.lastIndexOf("EX-") + 3).replace(/^[\d.]+[-_\s]*/, "").trim() : "";
  const complete = /(agreement|contract|license|licence|lease|addendum|amendment|terms)$/i.test(kind);
  const company = /[a-z]/.test(head) && /[A-Z]/.test(head) ? head.replace(/([a-z])([A-Z])/g, "$1 $2") : "";
  const title = complete ? cap(kind.split(/\s+/)[0]) + " " + kind.split(/\s+/).slice(1).join(" ").toLowerCase()
    : company || "Recorded sample";
  return { title: title.trim(), sub: year };
}

/* ---------------- runs ---------------- */

function newRun(fields) {
  if (stream) { stream.close(); stream = null; }
  if (stopPump) { stopPump(); stopPump = null; }
  clearTimeout(slowTimer);
  // counter-wording streams belong to the run that opened them
  const old = store.run;
  if (old && old.streams) { for (const s of old.streams) s.close(); old.streams.clear(); }
  const run = {
    uid: ++uid,
    id: null,            // the id in the URL (sample id or live doc_id)
    kind: "replay",      // "replay" | "live"
    sampleId: null,
    followId: null,      // id for negotiate / preview / redlines
    docId: null,
    title: "", subtitle: "",
    stage: { board: "pending", confirm: "pending", numbers: "pending", done: false },
    sections: [], sectionIndex: {},
    checks: {}, ids: [],
    hints: {}, confirmed: false,
    numbers: null, textDiff: null, diff: null,
    timings: {}, cost: null,
    warnings: [], errors: [], fatal: null, liveOnly: null, system2Error: null, slow: false,
    selected: null, selectReason: null, selRev: 0,
    sectionsRev: 0, marksRev: 0,
    meta: null, isV2: false, prevId: null, recordedOn: null,
    advice: {},     // check id -> negotiate state
    previews: {},   // check id -> fix-loop state
    streams: new Set(), // open negotiate streams, closed when another run starts
    ...fields,
  };
  store.run = run;
  emit("run");
  return run;
}

const TERMINAL = new Set(["done", "error", "live_only"]);
const SLOW_MS = 20000; // well past a normal quote check; from here the wait is explained

function connect(run, url) {
  const queue = [];
  let timer = null;
  // Recordings arrive all at once; a short stagger lets the board land before
  // the quotes, the way a live run does. It never changes a recorded number.
  const stagger = run.kind === "replay" && !reducedMotion() ? 240 : 0;

  const apply = (name, d) => {
    if (store.run !== run) return;
    HANDLERS[name](run, d);
    emit("run");
  };
  const pump = () => {
    const item = queue.shift();
    if (!item) { timer = null; return; }
    apply(item[0], item[1]);
    timer = setTimeout(pump, item[0] === "meta" ? 120 : stagger);
  };
  const push = (name) => (d) => {
    if (TERMINAL.has(name) && stream) stream.close();
    if (!stagger) { apply(name, d); return; }
    queue.push([name, d]);
    if (!timer) pump();
  };

  const handlers = { onDrop: () => { if (!run.stage.done && !run.fatal && !run.liveOnly) push("drop")({}); } };
  for (const name of Object.keys(HANDLERS)) if (name !== "drop") handlers[name] = push(name);
  stream = api.sse(url, handlers);
  stopPump = () => { clearTimeout(timer); timer = null; queue.length = 0; };
}

const HANDLERS = {
  meta(run, d) {
    run.meta = d;
    run.docId = d.doc_id || run.docId;
    run.sections = (d.sections || []).map(([id, text]) => ({ id, text: String(text) }));
    run.sectionIndex = Object.fromEntries(run.sections.map((s, i) => [s.id, i]));
    run.sectionsRev++;
    run.warnings = d.warnings || [];
    run.prevId = d.prev_doc_id || run.prevId;
    if (d.replay) {
      run.kind = "replay";
      run.followId = d.replay.sample_id || run.sampleId;
      run.recordedOn = d.replay.recorded_on || null;
      run.v1Sample = d.replay.v1 || null;
      run.isV2 = !!d.replay.v1;
    } else {
      run.followId = d.doc_id;
      run.isV2 = !!d.prev_doc_id;
    }
  },
  text_diff(run, d) { run.textDiff = d; },
  board(run, d) {
    run.stage.board = "done";
    run.timings.board_wall = d.timings && d.timings.pass1_wall_s;
    run.timings.board_server = d.timings && d.timings.pass1_server_s;
    run.cost = d.cost_usd;
    run.missing = d.missing || [];
    run.checks = {};
    for (const c of d.checks || []) run.checks[c.id] = { ...c, bucket: null, reason: null };
    run.ids = (d.checks || []).map((c) => c.id);
    for (const [cid, hint] of Object.entries(run.hints)) if (run.checks[cid]) run.checks[cid].hint = hint;
    autoSelect(run, true);
    clearTimeout(slowTimer);
    slowTimer = setTimeout(() => {
      if (store.run !== run || run.confirmed || run.stage.done) return;
      run.slow = true;
      emit("run");
    }, SLOW_MS);
  },
  hints(run, d) {
    run.hints = d.hints || {};
    if (d.error) run.hintsFailed = true;
    for (const [cid, hint] of Object.entries(run.hints)) if (run.checks[cid]) run.checks[cid].hint = hint;
    run.marksRev++;
  },
  system2_error(run, d) { run.system2Error = d.message || "Verification failed."; },
  confirm(run, d) {
    for (const [cid, row] of Object.entries(d.rows || {})) {
      run.checks[cid] = Object.assign(run.checks[cid] || {}, row);
      if (!run.ids.includes(cid)) run.ids.push(cid);
    }
    run.confirmed = true;
    run.stage.confirm = run.system2Error ? "failed" : "done";
    run.timings.confirm_wall = d.timings && d.timings.system2_wall_s;
    run.bucketCounts = d.bucket_counts || null;
    run.marksRev++;
    if (!run.selected || run.selectReason === "auto") autoSelect(run, true);
  },
  diff(run, d) { run.diff = d; },
  numbers(run, d) {
    run.numbers = d;
    run.stage.numbers = d.status === "ok" ? "done" : "failed";
    run.timings.numbers_wall = d.timings && d.timings.wall_s;
  },
  done(run, d) {
    run.stage.done = true;
    const t = d.timings || {};
    run.timings.total_wall = t.total_wall_s;
    run.timings.total_server = t.total_server_s;
    // keep the board's own timing so the readout doesn't tick after the fact
    if (typeof run.timings.board_wall !== "number" && typeof t.pass1_wall_s === "number") run.timings.board_wall = t.pass1_wall_s;
    if (typeof d.cost_usd === "number") run.cost = d.cost_usd;
    run.errors = d.errors || [];
    if (run.stage.numbers === "pending") run.stage.numbers = "failed";
  },
  error(run, d) {
    run.fatal = api.errText(d, "The analysis stopped before it finished. Try again.");
    run.stage.done = true;
  },
  live_only(run, d) {
    run.liveOnly = d.message || "This isn't in the recorded replay.";
    run.stage.done = true;
  },
  drop(run) {
    run.stage.done = true;
    if (run.stage.board !== "done") { run.fatal = "The connection dropped before the analysis finished."; return; }
    // the board already stands: keep it, and say which steps didn't finish
    const missed = [];
    if (run.stage.confirm === "pending") { run.stage.confirm = "failed"; missed.push("the quote check"); }
    if (run.stage.numbers === "pending") { run.stage.numbers = "failed"; missed.push("the deal numbers"); }
    run.warnings = [...(run.warnings || []), `The connection dropped before ${missed.join(" and ") || "the end of the run"}. Rune's board still stands; reload the page to run it again.`];
  },
};

export function startReplay(sampleId) {
  const base = sampleById(sampleId) || v2Base(sampleId);
  const t = sampleTitle(base);
  const isV2 = !sampleById(sampleId) && !!base;
  const run = newRun({
    id: sampleId, kind: "replay", sampleId, followId: sampleId,
    isV2, v1Sample: isV2 ? base.id : null,
    title: isV2 ? t.title + ", edited v2" : t.title,
    subtitle: t.sub,
  });
  connect(run, api.replayUrl(sampleId));
  return run;
}

export function startLive(docId, { title, subtitle, prevId } = {}) {
  // isV2 is known now, not only when the stream's first event lands, so Compare can route to it at once
  const run = newRun({ id: docId, kind: "live", followId: docId, docId, title: title || "Your contract", subtitle: subtitle || "", prevId: prevId || null, isV2: !!prevId });
  connect(run, api.streamUrl(docId));
  return run;
}

export function retry() {
  const run = store.run;
  if (!run) return;
  if (run.kind === "replay") startReplay(run.sampleId || run.id);
  else startLive(run.id, { title: run.title, subtitle: run.subtitle, prevId: run.prevId });
}

/* ---------------- selection ---------------- */

export function selectCheck(cid, reason = "row") {
  const run = store.run;
  if (!run || !run.checks[cid]) return;
  run.selected = cid;
  run.selectReason = reason;
  run.selRev++;
  emit("select");
}

function autoSelect(run, quiet) {
  const first = flaggedIds(run)[0] || boardGroups(run).flatMap((g) => g.shown)[0];
  if (!first) return;
  run.selected = first.id || first;
  run.selectReason = "auto";
  run.selRev++;
  if (!quiet) emit("select");
}

/* ---------------- board logic ---------------- */

const SEV = { high: 0, med: 1, low: 2 };
const pinned = (c) => (c.id === "CUAD_UNCAPPED_LIABILITY" && c.bucket === "ASK_A_LAWYER" ? 1 : 0);

/** A row the user should act on; the same rule decides negotiate eligibility. */
export function isConcern(c) {
  if (!c || !c.bucket) return false;
  if (c.polarity === "risk") return c.bucket === "CONFIRMED" || c.bucket === "ASK_A_LAWYER";
  if (c.polarity === "protective") return c.bucket !== "CONFIRMED";
  return false;
}

function rank(c) {
  if (!c.bucket) return c.verifying ? 0 : 1;
  if (c.polarity === "protective") return { NOT_FLAGGED: 0, ASK_A_LAWYER: 1, CONFIRMED: 2 }[c.bucket] ?? 3;
  return { CONFIRMED: 0, ASK_A_LAWYER: 1, NOT_FLAGGED: 2 }[c.bucket] ?? 3;
}

const GROUPS = [
  { key: "risk", title: "Risks" },
  { key: "protective", title: "Protections" },
  { key: "info", title: "Other terms" },
];

export function boardGroups(run) {
  const all = run.ids.map((id) => run.checks[id]).filter(Boolean);
  const sorter = (a, b) =>
    pinned(b) - pinned(a) || rank(a) - rank(b) ||
    (SEV[a.severity] ?? 3) - (SEV[b.severity] ?? 3) || (b.p ?? -1) - (a.p ?? -1);
  return GROUPS.map((g) => {
    const checks = all.filter((c) => c.polarity === g.key).sort(sorter);
    const folded = (c) => run.confirmed && c.bucket === "NOT_FLAGGED" && c.polarity !== "protective";
    return { ...g, shown: checks.filter((c) => !folded(c)), hidden: checks.filter(folded) };
  }).filter((g) => g.shown.length || g.hidden.length);
}

export function flaggedIds(run) {
  return boardGroups(run).flatMap((g) => g.shown).filter(isConcern).map((c) => c.id);
}

export function pillFor(c) {
  if (!c.bucket) return c.verifying ? { cls: "pill-pending", text: "Checking…" } : { cls: "pill-pending", text: "Rune " + fmtP(c.p) };
  if (c.bucket === "ASK_A_LAWYER") return { cls: "pill-ask", text: "Ask a lawyer" };
  if (c.polarity === "risk") return c.bucket === "CONFIRMED" ? { cls: "pill-risk", text: "Confirmed" } : { cls: "pill-muted", text: "Below threshold" };
  if (c.polarity === "protective") return c.bucket === "CONFIRMED" ? { cls: "pill-ok", text: "Found" } : { cls: "pill-risk", text: "Not found" };
  return c.bucket === "CONFIRMED" ? { cls: "pill-info", text: "Found" } : { cls: "pill-muted", text: "Not found" };
}

/** Highlighter colour for a quote on the page. */
export function tintFor(c) {
  if (c.quote_status === "approx" || c.quote_approx) return "approx";
  if (c.bucket === "ASK_A_LAWYER") return "ask";
  if (c.polarity === "risk") return "risk";
  if (c.polarity === "protective") return "ok";
  return "info";
}

export function quoteStatus(c) {
  switch (c.quote_status) {
    case "verified": return { cls: "ok", icon: "seal-check", text: `Quote verified in ${c.true_section}`, chip: `Verified in ${c.true_section}` };
    case "corrected": return { cls: "moved", icon: "arrow-bend-down-right", text: `GLM cited ${c.cited_section || "another section"}; the quote is in ${c.true_section}`, chip: `Moved ${c.cited_section || "?"} → ${c.true_section}` };
    case "approx": return { cls: "approx", icon: "approximate-equals", text: "Close match, not the contract's exact words", chip: "Approximate, not word for word" };
    case "not_found": return { cls: "bad", icon: "x-circle", text: "Not in the contract", chip: null };
    default: return null;
  }
}

/** What a scored check without a bucket is waiting for. */
export function pendingText(run, c) {
  if (run.stage.done) return "The quote check didn't finish for this run.";
  return c.verifying ? "Checking the quote…" : "Scored by Rune. Finishing the review…";
}

export const REASON = {
  uncertain: "Rune isn't sure and GLM found no clause.",
  uncertain_unverified: "Rune isn't sure and the quote couldn't be verified.",
  quote_not_found: "GLM quoted a clause that isn't in the contract.",
  models_disagree: "Rune flags it; GLM doesn't find it.",
  mid_band_verified_review: "Found, but this check is often wrong in this range, so a lawyer should look.",
  verification_failed: "Couldn't verify. Ask a lawyer.",
};

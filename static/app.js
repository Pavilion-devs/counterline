/* Product UI (name comes from /health) — single page, no build step.
   XSS rule: every piece of contract text, quotes, section IDs and
   LLM output is rendered via textContent / DOM node creation. NEVER innerHTML
   with untrusted content. */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  mode: null,          // "live" | "replay"
  sections: [],        // [{id, text}]
  checks: {},          // cid -> merged board+confirm row
  order: [],           // check ids in board order
  hints: {},
  rows: null,          // confirm rows
  activeCid: null,
  stream: null,        // EventSource
};

/* ---------------- boot ---------------- */

window.addEventListener("DOMContentLoaded", () => {
  fetch("/health").then(r => r.json()).then(h => {
    if (h.product) {   // the product name lives in one constant on the server (config.PRODUCT_NAME)
      document.title = h.product + ": " + (h.description || "");
      $("product-name").textContent = h.product;
    }
    $("health").textContent = h.live ? "live mode ready" : "no API key — replay mode only";
    if (!h.live) {
      $("analyze-btn").disabled = true;
      $("live-note").textContent = "No FIREWORKS_API_KEY on this server. Recorded replays below work without one.";
    }
  }).catch(() => { $("health").textContent = "server unreachable"; });

  fetch("/api/samples").then(r => r.json()).then(samples => {
    const box = $("sample-buttons");
    box.replaceChildren();
    for (const s of samples) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sample-btn";
      const name = document.createElement("span");
      name.className = "name";
      name.textContent = s.title.replace(/_/g, " ").slice(0, 46);
      const badge = document.createElement("span");
      badge.className = "badge badge-mode replay";
      badge.textContent = "Recorded replay";
      btn.append(name, badge);
      btn.addEventListener("click", () => startReplay(s.id));
      box.append(btn);
    }
  }).catch(() => {});

  $("analyze-btn").addEventListener("click", startAnalyze);
  $("restart-btn").addEventListener("click", () => {
    if (state.stream) state.stream.close();
    resetResult();
    $("result").hidden = true;
    $("intake").hidden = false;
    $("mode-badge").hidden = true;
    window.scrollTo({ top: 0 });
  });
  $("file-input").addEventListener("change", (e) => {
    if (e.target.files && e.target.files[0]) startUpload(e.target.files[0]);
  });
  const dz = $("dropzone");
  dz.addEventListener("click", () => $("file-input").click());
  dz.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") $("file-input").click(); });
  ["dragenter", "dragover"].forEach(ev => dz.addEventListener(ev, (e) => {
    e.preventDefault(); dz.classList.add("drag");
  }));
  ["dragleave", "drop"].forEach(ev => dz.addEventListener(ev, (e) => {
    e.preventDefault(); dz.classList.remove("drag");
  }));
  dz.addEventListener("drop", (e) => {
    if (e.dataTransfer.files && e.dataTransfer.files[0]) startUpload(e.dataTransfer.files[0]);
  });
});

/* ---------------- runs ---------------- */

function showError(msg) {
  const box = $("error-box");
  box.hidden = false;
  box.textContent = msg; // plain text only
}

function startUpload(file) {
  const fd = new FormData();
  fd.append("file", file);
  fetch("/api/analyze", { method: "POST", body: fd })
    .then(r => r.json().then(j => ({ ok: r.ok, j })))
    .then(({ ok, j }) => {
      if (!ok) { showError(j.detail || "upload failed"); return; }
      connectStream(j.doc_id, "live");
    })
    .catch(() => showError("could not reach the server"));
}

function startAnalyze() {
  const text = $("paste").value;
  if (!text || !text.trim()) { showError("paste the contract text first"); return; }
  const fd = new FormData();
  fd.append("text", text);
  fetch("/api/analyze", { method: "POST", body: fd })
    .then(r => r.json().then(j => ({ ok: r.ok, j })))
    .then(({ ok, j }) => {
      if (!ok) { showError(j.detail || "analysis failed to start"); return; }
      connectStream(j.doc_id, "live");
    })
    .catch(() => showError("could not reach the server"));
}

function startReplay(sampleId) {
  connectStream(null, "replay", sampleId);
}

function resetResult() {
  // Nothing from a previous run may survive into the next one: a replay's numbers
  // must never appear under a LIVE badge (or vice versa).
  state.sections = []; state.checks = {}; state.order = [];
  state.rows = null; state.hints = {}; state.activeCid = null;
  for (const id of ["stat-pass1-server", "stat-pass1-wall", "stat-total-server", "stat-cost", "stat-mode"]) {
    $(id).textContent = "—";
  }
  $("board").replaceChildren();
  $("lawyer-list").replaceChildren();
  $("viewer").replaceChildren();
  const callout = $("callout");
  callout.hidden = true; callout.replaceChildren(); callout.className = "callout";
  $("warnings").hidden = true;
  $("mode-badge").hidden = true;
  document.querySelectorAll(".panel-mode").forEach(b => { b.textContent = ""; b.classList.remove("replay"); });
}

function connectStream(docId, mode, sampleId) {
  if (state.stream) state.stream.close();
  resetResult();
  state.mode = mode;
  $("error-box").hidden = true;
  $("result").hidden = false;
  $("intake").hidden = true;

  const url = mode === "replay" ? `/api/replay/${encodeURIComponent(sampleId)}` : `/api/stream/${docId}`;
  const es = new EventSource(url);
  state.stream = es;
  const status = $("stat-pass1-server");
  status.textContent = "…";

  const on = (name, fn) => es.addEventListener(name, (e) => {
    let d = null; try { d = JSON.parse(e.data); } catch { d = {}; }
    fn(d);
  });
  on("meta", onMeta);
  on("board", onBoard);
  on("hints", onHints);
  on("confirm", onConfirm);
  on("done", onDone);
  on("error", (d) => { showError(d.message || "analysis failed"); es.close(); });
  on("system2_error", (d) => {
    const row = document.querySelector(".status-line");
    if (row) row.textContent = "verification step failed: " + (d.message || "");
  });
  es.onerror = () => { if (es.readyState === 2 && !state.rows) showError("stream ended unexpectedly"); };
  window.scrollTo({ top: 0 });
}

/* ---------------- SSE handlers ---------------- */

function setModeBadges() {
  const replay = state.mode === "replay";
  const label = replay ? "Recorded replay" : "Live";
  const top = $("mode-badge");
  top.hidden = false;
  top.textContent = label;
  top.classList.toggle("replay", replay);
  $("stat-mode").textContent = replay ? "RECORDED REPLAY" : "LIVE";
  document.querySelectorAll(".panel-mode").forEach(b => {
    b.textContent = replay ? "RECORDED REPLAY" : "LIVE";
    b.classList.toggle("replay", replay);
  });
}

function onMeta(d) {
  setModeBadges();
  state.sections = (d.sections || []).map(([id, text]) => ({ id, text }));
  if (d.warnings && d.warnings.length) {
    const w = $("warnings");
    w.hidden = false;
    w.textContent = d.warnings.join(" · ");
  } else { $("warnings").hidden = true; }
  renderViewer();
  $("lawyer-list").replaceChildren(document.createTextNode("verifying flagged clauses…"));
}

function onBoard(d) {
  $("stat-pass1-server").textContent = d.timings.pass1_server_s.toFixed(3) + " s";
  $("stat-pass1-wall").textContent = d.timings.pass1_wall_s.toFixed(2) + " s";
  $("stat-cost").textContent = "$" + Number(d.cost_usd).toFixed(5);
  state.checks = {};
  for (const c of d.checks) state.checks[c.id] = { ...c, bucket: null, reason: null };
  state.order = boardOrder(d.checks);
  renderBoard("…");
}

function onHints(d) {
  state.hints = d.hints || {};
  for (const cid of Object.keys(state.hints)) {
    if (state.checks[cid]) state.checks[cid].hint = state.hints[cid];
  }
}

function onConfirm(d) {
  state.rows = d.rows;
  for (const cid of Object.keys(d.rows)) {
    if (state.checks[cid]) Object.assign(state.checks[cid], d.rows[cid]);
  }
  $("stat-total-server").textContent = d.timings.system2_server_s.toFixed(3) + " s";
  $("stat-cost").textContent = "$" + Number(d.cost_usd).toFixed(5);
  renderBoard();
  renderLawyer();
  if (state.activeCid) focusCheck(state.activeCid, false);
}

function onDone(d) {
  $("stat-total-server").textContent = d.timings.total_server_s.toFixed(3) + " s";
  $("stat-pass1-wall").textContent = d.timings.pass1_wall_s.toFixed(2) + " s";
  $("stat-cost").textContent = "$" + Number(d.cost_usd).toFixed(5);
  if (state.stream) state.stream.close();
}

/* ---------------- board ---------------- */

const SEV_RANK = { high: 0, med: 1, low: 2 };

function boardOrder(checks) {
  const risks = checks.filter(c => c.polarity === "risk")
    .sort((a, b) => (SEV_RANK[a.severity] - SEV_RANK[b.severity]) || (b.p - a.p));
  const protective = checks.filter(c => c.polarity === "protective")
    .sort((a, b) => (SEV_RANK[a.severity] - SEV_RANK[b.severity]) || (b.p - a.p));
  const info = checks.filter(c => c.polarity === "info")
    .sort((a, b) => (SEV_RANK[a.severity] - SEV_RANK[b.severity]) || (b.p - a.p));
  return [...risks, ...protective, ...info].map(c => c.id);
}

const BUCKET_LABEL = {
  CONFIRMED: "confirmed",
  ASK_A_LAWYER: "ask a lawyer",
  NOT_FLAGGED: "not flagged",
};
const REASON_TEXT = {
  below_review_threshold: "below review threshold — not a guarantee it's absent",
  verification_failed: "the verification model could not be read; a lawyer should look at this directly",
  quote_not_found: "the model's quote could not be found in the contract text — treat its claim as unverified",
  models_disagree: "the two models disagree about whether this clause is present",
  uncertain_unverified: "middle-band flag and the quote could not be verified",
  uncertain: "middle-band probability and the check did not confirm — a lawyer should look",
  escalated: "confirmed after escalation from the middle band",
  mid_band_verified_review: "the model found and quoted this clause (quote verified), but for this check mid-band matches are often wrong — review it",
};

function renderBoard(pending) {
  const board = $("board");
  board.replaceChildren();
  let lastPolarity = null;
  for (const cid of state.order) {
    const c = state.checks[cid];
    if (c.polarity !== lastPolarity) {
      lastPolarity = c.polarity;
      const t = document.createElement("p");
      t.className = "group-title";
      t.textContent = c.polarity === "risk" ? "Risks — severity, then probability"
        : c.polarity === "protective" ? "Protections" : "Information";
      board.append(t);
    }
    board.append(checkRow(c, pending));
  }
}

function checkRow(c, pending) {
  const row = document.createElement("div");
  row.className = `check-row ${c.polarity}`;
  row.dataset.cid = c.id;

  const main = document.createElement("div");
  const nameLine = document.createElement("div");
  nameLine.className = "name-line";

  const sev = document.createElement("span");
  sev.className = `badge badge-sev ${c.severity}`;
  sev.textContent = c.severity;
  nameLine.append(sev);

  const name = document.createElement("span");
  name.className = "check-name";
  name.textContent = c.name;
  nameLine.append(name);

  if (!c.benchmarked) {
    const nb = document.createElement("span");
    nb.className = "badge badge-nobench";
    nb.title = "this check is not part of the CUAD benchmark";
    nb.textContent = "not benchmarked";
    nameLine.append(nb);
  }

  const badges = document.createElement("span");
  badges.className = "check-badges";
  if (pending && c.p >= 0.15 && c.polarity !== "info" && c.benchmarked) {
    const ch = document.createElement("span");
    ch.className = "checking";
    ch.textContent = "verifying…";
    badges.append(ch);
  }
  if (c.bucket) {
    const b = document.createElement("span");
    b.className = "badge " + (c.bucket === "CONFIRMED" ? `badge-confirmed ${c.polarity === "protective" ? "protective" : ""}`
      : c.bucket === "ASK_A_LAWYER" ? "badge-lawyer" : "badge-notflagged");
    if (c.polarity === "protective" && c.bucket === "CONFIRMED") b.textContent = "found — check the amount";
    else b.textContent = BUCKET_LABEL[c.bucket] || c.bucket;
    badges.append(b);
    if (c.escalated) {
      const e = document.createElement("span");
      e.className = "badge badge-escalated";
      e.textContent = "escalated";
      badges.append(e);
    }
  }
  if (c.polarity === "protective" && c.bucket && c.bucket !== "CONFIRMED" && c.p >= 0.15) {
    const w = document.createElement("span");
    w.className = "badge badge-lawyer";
    w.textContent = "not found — is that intended?";
    badges.append(w);
  }

  const pn = document.createElement("span");
  pn.className = "p-num";
  pn.textContent = "p = " + (c.p ?? 0).toFixed(2);
  badges.append(pn);
  nameLine.append(badges);
  main.append(nameLine);

  const bar = document.createElement("div");
  bar.className = "pbar";
  const fill = document.createElement("div");
  fill.className = "pbar-fill";
  fill.style.width = Math.round((c.p ?? 0) * 100) + "%";
  bar.append(fill);
  main.append(bar);

  if (c.polarity === "protective" && c.bucket && c.bucket !== "CONFIRMED") {
    const sub = document.createElement("div");
    sub.className = "check-sub";
    sub.textContent = "No " + c.name.toLowerCase() + " was confirmed in this contract.";
    main.append(sub);
  }

  row.append(main);

  row.addEventListener("click", () => focusCheck(c.id, true));
  return row;
}

/* ---------------- lawyer panel ---------------- */

function renderLawyer() {
  const list = $("lawyer-list");
  list.replaceChildren();
  const ask = state.order.filter(cid => state.checks[cid].bucket === "ASK_A_LAWYER");
  if (!ask.length) {
    const p = document.createElement("p");
    p.className = "reason";
    p.textContent = "Nothing landed in the ask-a-lawyer bucket for this document.";
    list.append(p);
    return;
  }
  for (const cid of ask) {
    const c = state.checks[cid];
    const row = document.createElement("div");
    row.className = "lawyer-row";
    const nl = document.createElement("div");
    nl.className = "name-line";
    const name = document.createElement("span");
    name.className = "check-name";
    name.textContent = c.name;
    const b = document.createElement("span");
    b.className = "badge badge-lawyer";
    b.textContent = "ask a lawyer";
    nl.append(name, b);
    const reason = document.createElement("div");
    reason.className = "reason";
    reason.textContent = REASON_TEXT[c.reason] || c.reason || "";
    const hint = document.createElement("div");
    hint.className = "reason";
    if (c.hint && c.hint.length) hint.textContent = "probably around section " + c.hint.join(", ");
    row.append(nl, reason);
    if (c.hint && c.hint.length) row.append(hint);
    row.addEventListener("click", () => focusCheck(cid, true));
    list.append(row);
  }
}

/* ---------------- viewer ---------------- */

function renderViewer() {
  const viewer = $("viewer");
  viewer.replaceChildren();
  for (const s of state.sections) {
    const div = document.createElement("div");
    div.className = "section";
    div.dataset.sid = s.id;
    const head = document.createElement("div");
    head.className = "section-head";
    head.textContent = s.id;
    const text = document.createElement("div");
    text.className = "section-text";
    text.textContent = s.text;   // contract text: textContent only
    div.append(head, text);
    viewer.append(div);
  }
}

function clearHighlights() {
  document.querySelectorAll(".section.active").forEach(el => el.classList.remove("active", "hinted"));
  document.querySelectorAll("mark.quote").forEach(el => {
    const parent = el.parentNode;
    if (!parent) return;
    parent.replaceChild(document.createTextNode(el.textContent), el);
    parent.normalize();
  });
  document.querySelectorAll(".check-row.active").forEach(el => el.classList.remove("active"));
}

function focusCheck(cid, scroll) {
  const c = state.checks[cid];
  if (!c) return;
  clearHighlights();
  state.activeCid = cid;
  const rowEl = document.querySelector(`.check-row[data-cid="${CSS.escape(cid)}"]`);
  if (rowEl) rowEl.classList.add("active");

  const callout = $("callout");
  callout.hidden = true;
  callout.replaceChildren();
  callout.className = "callout";

  // hint first: "probably here"
  if (c.hint && c.hint.length) {
    for (const sid of c.hint.slice(0, 3)) {
      const el = document.querySelector(`.section[data-sid="${CSS.escape(sid)}"]`);
      if (el) el.classList.add("hinted");
    }
    if (!c.true_section) {
      const first = document.querySelector(`.section[data-sid="${CSS.escape(c.hint[0])}"]`);
      if (first) {
        first.classList.add("active");
        if (scroll) first.scrollIntoView({ block: "center" });
      }
    }
  }

  if (!c.true_section) {
    if (c.quote_status === "not_found" && c.quote) {
      // failed verification: show what the model claimed, marked as a failure
      callout.className = "callout notfound";
      callout.hidden = false;
      callout.append(plain("span", null, "✗ quote not found in the contract — this claim is UNVERIFIED"));
      const q = document.createElement("p");
      q.className = "q";
      q.textContent = "“" + c.quote + "”";
      callout.append(q, plain("div", "meta", "The model cited " + (c.cited_section || "an unknown section") + " but this text is not in the document."));
    }
    return;
  }

  // verified quote: scroll to the TRUE section and mark the exact span
  const sec = document.querySelector(`.section[data-sid="${CSS.escape(c.true_section)}"]`);
  if (sec) {
    sec.classList.add("active");
    if (typeof c.quote_start === "number" && typeof c.quote_end === "number" && c.quote_end > c.quote_start) {
      const textEl = sec.querySelector(".section-text");
      try { markSpan(textEl, c.quote_start, c.quote_end); } catch { /* offset drift: show callout only */ }
    }
    if (scroll) sec.scrollIntoView({ block: "center" });
  }

  callout.hidden = false;
  const head = plain("span", null,
    (c.quote_status === "verified" ? "✓ verified in "
     : c.quote_status === "approx" ? "≈ approx match in "
     : c.quote_status === "corrected" ? "↪ corrected to " : "") + c.true_section);
  callout.append(head);
  if (c.quote_status === "corrected" && c.cited_section) {
    callout.append(plain("span", "meta", " (the model cited " + c.cited_section + "; the quote is actually here)"));
  }
  const br = document.createElement("br");
  callout.append(br);
  if (c.quote) {
    const q = document.createElement("p");
    q.className = "q";
    q.textContent = "“" + c.quote + "”";
    callout.append(q);
  }
  if (c.explanation) callout.append(plain("div", "why", c.explanation));
}

function plain(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  el.textContent = text;   // LLM prose: plain text only, never innerHTML
  return el;
}

function markSpan(textEl, start, end) {
  const full = textEl.textContent;
  if (start < 0 || end > full.length) return;
  textEl.replaceChildren();
  textEl.append(document.createTextNode(full.slice(0, start)));
  const mark = document.createElement("mark");
  mark.className = "quote";
  mark.textContent = full.slice(start, end);
  textEl.append(mark, document.createTextNode(full.slice(end)));
}

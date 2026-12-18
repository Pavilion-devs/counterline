// Compare v1 → v2: what the edit changed for each check, the edit itself as a
// word diff, and deal numbers that moved. Live runs get a clause editor that
// re-runs the contract as v2.

import { store, subscribe } from "./state.js";
import * as api from "./api.js";
import { h, icon, fmtP } from "./dom.js";
import { startReplay, startLive, sampleById, v2Base, pillFor, isSampleId, selectCheck } from "./run.js";
import { go } from "./router.js";

let unsub = null;
let ui = null;

const enc = encodeURIComponent;

export function mount(view, param) {
  const run = store.run;
  if (!param) {
    if (run) { go(`#/compare/${enc(run.isV2 ? run.v1Sample || run.prevDocParam || run.prevId || run.id : run.id)}`, true); return; }
    view.append(empty("Nothing to compare yet", "Open a contract first. Recorded samples with a v2 can be compared straight away."));
    return;
  }
  // Compare is keyed by v1; a recorded v2's id points at its v1
  const base = v2Base(param);
  if (base) { go(`#/compare/${enc(base.id)}`, true); return; }

  const isPair = (r) => r && r.isV2 && (r.prevId === param || r.v1Sample === param || r.prevDocParam === param);
  if (!isPair(run)) {
    const s = sampleById(param);
    if (s) {
      if (!(s.replay && s.replay.v2)) { view.append(empty("No recorded v2 for this sample", "In live mode you can edit any clause and re-run the contract as v2.")); return; }
      startReplay(s.replay.v2);
    } else if (run && run.id === param && run.kind === "live") {
      mountEditor(view, run);
      return;
    } else if (!isSampleId(param)) {
      view.append(empty("This comparison isn't open any more", "Live analyses are kept on the server for 30 minutes. Analyze the contract again to compare."));
      return;
    }
  }
  ui = { root: h("div", { class: "compare" }), key: "", numKey: "", numSlot: null };
  view.append(ui.root);
  unsub = subscribe(update);
  update();
}

export function unmount() { if (unsub) unsub(); unsub = null; ui = null; }

function empty(title, text) {
  return h("div", { class: "empty" }, icon("git-diff", "duotone"), h("h2", null, title), h("p", null, text), h("a", { class: "btn btn-dark", href: "#/start" }, "Go to Start"));
}

/* ================= diff view ================= */

// The page is rebuilt only when its shape changes (v2 text, the diff, a failure).
// Deal numbers land later and replace only their own card, so opened rows and
// focus stay put.
function update() {
  const run = store.run;
  if (!ui || !run) return;
  const key = [run.uid, !!run.textDiff, !!run.diff, !!run.fatal, !!run.liveOnly].join("|");
  if (key !== ui.key) {
    ui.key = key;
    ui.numKey = "";
    ui.numSlot = null;
    ui.root.replaceChildren(...page(run));
  }
  const numKey = [run.uid, run.stage.numbers, run.stage.done, !!run.numbers].join("|");
  if (ui.numSlot && numKey !== ui.numKey) {
    ui.numKey = numKey;
    ui.numSlot.replaceChildren(numbersCard(run));
  }
}

function page(run) {
  const kids = [];
  const td = run.textDiff;
  const n = td && !td.identical ? (td.changes || []).length : 0;
  const what = n ? `v2 is v1 with ${n} ${n === 1 ? "clause" : "clauses"} edited.` : "v2 is an edited copy of v1.";
  kids.push(h("div", { class: "review-head" },
    h("div", { class: "review-title" },
      h("h1", null, `${(run.title || "Contract").replace(/, (edited )?v2$/, "")}: v1 → v2`),
      h("p", null, run.kind === "replay"
        ? `Recorded replay of a live run on ${run.recordedOn || "the recording date"}. ${what}`
        : `Live comparison. ${what}`)),
    h("a", { class: "btn btn-quiet btn-sm", href: `#/review/${enc(run.id)}` }, icon("file-text"), "Open v2 in Review")));

  if (run.fatal) kids.push(h("div", { class: "note note-risk" }, icon("warning-circle"), h("p", null, run.fatal)));
  if (run.liveOnly) kids.push(h("div", { class: "note" }, icon("info"), h("p", null, run.liveOnly)));

  const d = run.diff;
  if (!d) {
    kids.push(h("div", { class: "card prose-card" }, h("p", { class: "muted" }, run.textDiff ? "Scoring v2 and comparing it with v1…" : "Reading v2…")));
    if (run.textDiff) kids.push(editCard(run.textDiff));
    return kids;
  }

  const fixed = d.checks.filter((c) => c.status === "fixed" && real(c)).length;
  const added = d.checks.filter((c) => c.status === "newly_added" && real(c)).length;
  const unchanged = d.checks.filter((c) => c.status === "unchanged").length;
  const asides = [];
  if (d.summary.borderline) asides.push(`${d.summary.borderline} borderline ${d.summary.borderline === 1 ? "flip" : "flips"} within Rune's run-to-run noise`);
  if (d.summary.untouched_flips) asides.push(`${d.summary.untouched_flips} ${d.summary.untouched_flips === 1 ? "flip" : "flips"} where the edit didn't touch the clause`);
  kids.push(h("div", { class: "stat-row" },
    stat(fixed, fixed === 1 ? "concern fixed" : "concerns fixed", fixed ? "ok" : ""),
    stat(added, added === 1 ? "new concern" : "new concerns", added ? "risk" : ""),
    stat(unchanged, "unchanged", ""),
  ));
  if (asides.length) kids.push(h("p", { class: "small muted stat-aside" }, `Not counted above: ${asides.join("; ")}.`));

  ui.numSlot = h("div", { class: "num-slot" });
  kids.push(h("div", { class: "compare-grid" },
    checksCard(run, d),
    h("div", { class: "compare-side" }, editCard(run.textDiff), ui.numSlot)));
  return kids;
}

// borderline flips and flips the edit didn't touch don't count as fixed or new
const real = (c) => !c.borderline && c.edit_touched_clause !== false;

function stat(n, label, tone) {
  return h("div", { class: `stat ${tone ? "stat-" + tone : ""}` }, h("span", { class: "stat-n num" }, String(n)), h("span", { class: "stat-label" }, label));
}

const ORDER = { fixed: 0, newly_added: 1, unchanged: 2 };

function checksCard(run, d) {
  const rows = [...d.checks].sort((a, b) => (ORDER[a.status] - ORDER[b.status]) || (b.bucket_flip - a.bucket_flip) || Math.abs(b.dp || 0) - Math.abs(a.dp || 0));
  const moved = rows.filter((c) => c.status !== "unchanged" || c.bucket_flip || c.badge);
  const still = rows.filter((c) => !moved.includes(c));
  const list = h("ul", { class: "rows" }, ...moved.map((c) => diffRow(run, c, true)));
  const hidden = h("ul", { class: "rows", hidden: true }, ...still.map((c) => diffRow(run, c, false)));
  const toggle = h("button", { class: "below-toggle", type: "button", "aria-expanded": "false" },
    h("span", null, `${still.length} ${still.length === 1 ? "check" : "checks"} with the same result`), h("span", { class: "pill pill-muted" }, "Show"));
  toggle.addEventListener("click", () => {
    hidden.hidden = !hidden.hidden;
    toggle.setAttribute("aria-expanded", String(!hidden.hidden));
    toggle.lastChild.textContent = hidden.hidden ? "Show" : "Hide";
  });
  return h("section", { class: "card compare-card", "aria-labelledby": "cmp-h" },
    h("header", { class: "card-head" }, h("h2", { id: "cmp-h" }, "What changed for each check")),
    h("div", { class: "compare-body" }, list, still.length ? toggle : null, hidden));
}

function diffRow(run, c, open) {
  const p1 = pillFor({ bucket: c.bucket_v1, polarity: c.polarity });
  const p2 = pillFor({ bucket: c.bucket_v2, polarity: c.polarity });
  const dp = typeof c.dp === "number" ? (c.dp > 0 ? "+" : "") + c.dp.toFixed(2) : "–";
  // a borderline or untouched flip wears only its dashed tag, never a bright Fixed / New concern
  const status = !real(c) ? null
    : c.status === "fixed" ? h("span", { class: "tag tag-ok" }, "Fixed")
    : c.status === "newly_added" ? h("span", { class: "tag tag-risk" }, "New concern") : null;
  const badge = c.badge ? String(c.badge).replace(/\.+$/, "") : "";
  const body = h("div", { class: "row-body", hidden: !open },
    h("p", { class: "line muted" }, h("span", null, `Rune ${fmtP(c.p_v1)} → ${fmtP(c.p_v2)}`)),
    c.edit_touched_clause === true ? h("p", { class: "line" }, icon("pencil-simple-line"), h("span", null, "The edit touched this clause.")) : null,
    badge ? h("p", { class: "line" }, icon("info"), h("span", null, capFirst(badge) + ".")) : null,
    c.section_v2 ? h("button", { class: "link-btn", type: "button", onClick: () => {
      // open Review on this check, not on whatever was selected before
      if (store.run === run) selectCheck(c.id, "row");
      go(`#/review/${enc(run.id)}`);
    } }, icon("arrow-square-out"), `See it in v2 (${c.section_v2})`) : null,
  );
  const head = h("button", { class: "row-head diff-head", type: "button", "aria-expanded": String(open) },
    h("span", { class: "chev" }, icon("caret-right")),
    h("span", { class: "row-name" }, c.name, status, badge ? h("span", { class: "tag tag-dashed", title: capFirst(badge) }, c.borderline ? "Borderline" : "Not from the edit") : null),
    h("span", { class: "flip" },
      h("span", { class: `pill ${p1.cls}` }, p1.text), icon("arrow-right"), h("span", { class: `pill ${p2.cls}` }, p2.text)),
    h("span", { class: "dp num" }, dp));
  const li = h("li", { class: "row" + (open ? " is-selected" : "") }, head, body);
  head.addEventListener("click", () => {
    body.hidden = !body.hidden;
    head.setAttribute("aria-expanded", String(!body.hidden));
    li.classList.toggle("is-selected", !body.hidden);
  });
  return li;
}

const capFirst = (s) => String(s).charAt(0).toUpperCase() + String(s).slice(1);

// trim long unchanged text at a word boundary
const tail = (t, n) => "…" + t.slice(-n).replace(/^\S*\s+/, "");
const headOf = (t, n) => t.slice(0, n).replace(/\s+\S*$/, "") + "…";

/* the edit itself */
function editCard(td) {
  const card = h("section", { class: "card prose-card edit-card", "aria-labelledby": "edit-h" }, h("h2", { id: "edit-h" }, "The edit"));
  if (!td) { card.append(h("p", { class: "muted" }, "Reading v2…")); return card; }
  if (td.identical) { card.append(h("p", null, "No edits: v2 has the same text as v1, so any change in the flags comes from the models, not the text.")); return card; }
  for (const ch of td.changes || []) {
    const where = ch.op === "added" ? `${ch.v2_section} added` : ch.op === "removed" ? `${ch.v1_section} removed` : `${ch.v2_section || ch.v1_section} changed`;
    const box = h("div", { class: "worddiff" });
    if (ch.words && ch.words.length) {
      ch.words.forEach((w, i) => {
        let t = w.text;
        if (w.op === "equal" && t.length > 220) {
          const first = i === 0, last = i === ch.words.length - 1;
          t = first ? tail(t, 160) : last ? headOf(t, 160) : headOf(t, 100) + " " + tail(t, 100);
        }
        box.append(w.op === "equal" ? document.createTextNode(t) : h(w.op === "insert" ? "ins" : "del", null, t));
      });
    } else if (ch.op === "added") box.append(h("ins", null, ch.v2_text || ""));
    else if (ch.op === "removed") box.append(h("del", null, ch.v1_text || ""));
    card.append(h("div", { class: "edit-item" }, h("p", { class: "small" }, h("strong", null, where)), box));
  }
  card.append(h("p", { class: "small muted" }, "Struck text was removed; underlined text was added."));
  return card;
}

/* deal numbers that moved */
const FIELD = { fee: "Fee", payment_days: "Payment terms", liability_cap: "Liability cap", notice_days: "Notice period", renewal_term_months: "Renewal term", initial_term_months: "Initial term", start_date: "Start date" };
const usd = (v) => `$${Math.round(v).toLocaleString("en-US")}`;
function fmtField(k, v, detail) {
  if (v == null) return "not found";
  const kind = Array.isArray(detail) ? detail[0] : null;
  if (k === "liability_cap") return kind === "fees_months" ? `${v} months of fees` : kind === "fees_multiple" ? `${v}× the fees` : kind === "amount" || kind == null ? usd(v) : String(v);
  if (k === "fee") return `${usd(v)}${kind && kind !== "total" ? " per " + kind : ""}`;
  if (k === "payment_days") return `net ${v} days`;
  if (k === "notice_days") return `${v} days`;
  if (k.endsWith("_months")) return `${v} months`;
  return String(v);
}

function numbersCard(run) {
  const card = h("section", { class: "card prose-card", "aria-labelledby": "num-h" }, h("h2", { id: "num-h" }, "Deal numbers"));
  const n = run.numbers;
  if (!n) { card.append(h("p", { class: "muted" }, run.stage.done ? "No deal numbers for v2." : "Reading the deal numbers…")); return card; }
  const ch = n.changed_vs_v1;
  if (ch == null) {
    card.append(h("p", { class: "muted" }, n.changed_vs_v1_skipped === "v1_numbers_not_ok" ? "v1's deal numbers couldn't be read, so there's nothing to compare." : "v2's deal numbers couldn't be read, so there's nothing to compare."));
    return card;
  }
  const entries = Object.entries(ch);
  if (!entries.length) { card.append(h("p", null, "No verified deal number changed.")); return card; }
  const mark = (t) => (t === true ? icon("pencil-simple-line") : t === false ? icon("shuffle") : icon("arrow-right"));
  card.append(h("ul", { class: "flist" }, ...entries.map(([k, c]) => h("li", null,
    mark(c.edit_touched_clause),
    h("span", null, `${FIELD[k] || k}: ${fmtField(k, c.v1, c.v1_detail)} → ${fmtField(k, c.v2, c.v2_detail)} `,
      c.edit_touched_clause === false ? h("span", { class: "tag tag-dashed", title: "The value moved without the edit touching its clause: extraction variance." }, "Not from the edit") : null)))));
  if (entries.some(([, c]) => c.edit_touched_clause === false)) {
    card.append(h("p", { class: "small muted" }, "“Not from the edit” means the number moved although its clause wasn't edited: the model read it differently this time."));
  }
  return card;
}

/* ================= live: edit a clause, run as v2 ================= */

// Waits for v1 to finish (subscribed, so the editor appears by itself), then shows the editor.
function mountEditor(view, run) {
  const slot = h("div");
  view.append(slot);
  let shown = "";
  const paint = () => {
    if (!slot.isConnected || store.run !== run) return;
    const state = run.fatal ? "fatal" : run.stage.done ? "ready" : "wait";
    if (state === shown) return;
    shown = state;
    const back = h("a", { class: "btn btn-dark", href: `#/review/${enc(run.id)}` }, "Back to Review");
    if (state === "wait") {
      slot.replaceChildren(h("div", { class: "empty" }, icon("hourglass-medium", "duotone"), h("h2", null, "Waiting for the analysis to finish"),
        h("p", null, "v2 is compared against a finished v1. The editor opens here when it's done."), back));
    } else if (state === "fatal") {
      slot.replaceChildren(h("div", { class: "empty" }, icon("warning-circle", "duotone"), h("h2", null, "This analysis didn't finish"),
        h("p", null, "Run it again from Review, then make a v2."), back));
    } else slot.replaceChildren(editor(run));
  };
  unsub = subscribe(paint);
  paint();
}

function editor(run) {
  const wrap = h("div", { class: "compare" });
  const edits = new Map();
  const err = h("p", { class: "field-error", role: "alert" });
  const runBtn = h("button", { class: "btn btn-primary", type: "button", disabled: true }, icon("play"), h("span", null, "Run as v2"));
  const count = h("span", { class: "small muted" }, "No clauses edited yet.");
  const refresh = () => {
    runBtn.disabled = !edits.size;
    count.textContent = edits.size ? `${edits.size} ${edits.size === 1 ? "clause" : "clauses"} edited.` : "No clauses edited yet.";
  };

  const list = h("div", { class: "page edit-page" });
  for (const s of run.sections) {
    const text = h("div", { class: "clause-text" }); text.textContent = s.text;
    const area = h("textarea", { class: "clause-edit", hidden: true, "aria-label": `Edit ${s.id}` });
    const flag = h("span", { class: "tag tag-ok", hidden: true }, "Edited");
    const label = h("span", null, "Edit");
    const btn = h("button", { class: "btn btn-ghost btn-sm", type: "button" }, icon("pencil-simple"), label);
    // every keystroke counts as an edit, so Run as v2 never drops text still in an open box
    const sync = () => {
      const v = area.value;
      if (v !== s.text) edits.set(s.id, v); else edits.delete(s.id);
      flag.hidden = !edits.has(s.id);
      flag.textContent = edits.has(s.id) && !v.trim() ? "Removed" : "Edited";
      refresh();
    };
    area.addEventListener("input", sync);
    btn.addEventListener("click", () => {
      if (area.hidden) {
        area.value = edits.get(s.id) ?? s.text;
        area.hidden = false; text.hidden = true; label.textContent = "Done";
        area.style.height = Math.min(520, Math.max(120, text.scrollHeight || 200)) + "px";
        area.focus();
      } else {
        sync();
        text.textContent = edits.get(s.id) ?? s.text;
        area.hidden = true; text.hidden = false; label.textContent = "Edit";
        btn.focus();
      }
    });
    list.append(h("section", { class: "clause" }, h("span", { class: "sid" }, s.id),
      h("div", { class: "clause-body" }, h("div", { class: "clause-tools" }, flag, btn), text, area)));
  }

  runBtn.addEventListener("click", async () => {
    err.textContent = "";
    runBtn.disabled = true;
    runBtn.lastChild.textContent = "Starting…";
    // an emptied clause is a removed clause
    const full = run.sections.map((s) => edits.get(s.id) ?? s.text).filter((t) => t.trim()).join("\n\n");
    const res = await api.postAnalyze({ text: full, prevDocId: run.docId });
    if (!wrap.isConnected) return; // the person left Compare while v2 was starting
    runBtn.lastChild.textContent = "Run as v2";
    if (res.ok && res.body && res.body.doc_id) {
      const v2 = startLive(res.body.doc_id, { title: run.title + ", v2", prevId: run.docId });
      v2.prevDocParam = run.id;
      go(`#/compare/${enc(run.id)}`, true);
      return;
    }
    err.textContent = api.errText(res.body, "v2 couldn't start. Try again.");
    refresh();
  });

  wrap.append(
    h("div", { class: "review-head" }, h("div", { class: "review-title" },
      h("h1", null, "Make a v2"),
      h("p", null, "Edit any clause the way you'd send it back, then run the contract again. Rune re-scores every check and the flags that moved are shown here."))),
    h("div", { class: "card edit-bar" }, count, err, runBtn),
    h("div", { class: "card doc-card" }, h("div", { class: "doc-scroll edit-scroll" }, list)),
  );
  return wrap;
}

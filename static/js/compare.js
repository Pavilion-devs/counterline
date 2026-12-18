// Compare v1 → v2: what the edit changed for each check, the edit itself as a
// word diff, and deal numbers that moved. Live runs get a clause editor that
// re-runs the contract as v2.

import { store, subscribe } from "./state.js";
import * as api from "./api.js";
import { h, icon, fmtP } from "./dom.js";
import { startReplay, startLive, sampleById, pillFor, isSampleId } from "./run.js";
import { go } from "./router.js";

let unsub = null;
let ui = null;

export function mount(view, param) {
  const run = store.run;
  if (!param) {
    if (run) { go(`#/compare/${encodeURIComponent(run.isV2 && run.v1Sample ? run.v1Sample : run.id)}`, true); return; }
    view.append(empty("Nothing to compare yet", "Open a contract first. Recorded samples with a v2 can be compared straight away."));
    return;
  }
  const isPair = (r) => r && r.isV2 && (r.prevId === param || r.v1Sample === param || r.prevDocParam === param);
  if (!isPair(run)) {
    const s = sampleById(param);
    if (s) {
      if (!(s.replay && s.replay.v2)) { view.append(empty("No recorded v2 for this sample", "In live mode you can edit any clause and re-run the contract as v2.")); return; }
      startReplay(s.replay.v2);
    } else if (run && run.id === param && run.kind === "live") {
      view.append(editor(run));
      return;
    } else if (!isSampleId(param)) {
      view.append(empty("This comparison isn't open any more", "Live analyses are kept on the server for 30 minutes. Analyse the contract again to compare."));
      return;
    }
  }
  ui = { root: h("div", { class: "compare" }), key: "" };
  view.append(ui.root);
  unsub = subscribe(update);
  update();
}

export function unmount() { if (unsub) unsub(); unsub = null; ui = null; }

function empty(title, text) {
  return h("div", { class: "empty" }, icon("git-diff", "duotone"), h("h2", null, title), h("p", null, text), h("a", { class: "btn btn-dark", href: "#/start" }, "Go to Start"));
}

/* ================= diff view ================= */

function update() {
  const run = store.run;
  if (!ui || !run) return;
  const key = [run.uid, !!run.textDiff, !!run.diff, run.stage.numbers, run.stage.done, !!run.fatal, !!run.liveOnly].join("|");
  if (key === ui.key) return;
  ui.key = key;

  const kids = [];
  kids.push(h("div", { class: "review-head" },
    h("div", { class: "review-title" },
      h("h1", null, `${(run.title || "Contract").replace(/, edited v2$/, "")}: v1 → v2`),
      h("p", null, run.kind === "replay"
        ? `Recorded replay of a live run on ${run.recordedOn || "the recording date"}. v2 is v1 with one clause edited by hand.`
        : "Live comparison. v2 is your edited version.")),
    h("a", { class: "btn btn-quiet btn-sm", href: `#/review/${encodeURIComponent(run.id)}` }, icon("file-text"), "Open v2 in Review")));

  if (run.fatal) kids.push(h("div", { class: "note note-risk" }, icon("warning-circle"), h("p", null, run.fatal)));
  if (run.liveOnly) kids.push(h("div", { class: "note" }, icon("info"), h("p", null, run.liveOnly)));

  const d = run.diff;
  if (!d) {
    kids.push(h("div", { class: "card prose-card" }, h("p", { class: "muted" }, run.textDiff ? "Scoring v2 and comparing it with v1…" : "Reading v2…")));
    if (run.textDiff) kids.push(editCard(run.textDiff));
    ui.root.replaceChildren(...kids);
    return;
  }

  // headline: borderline flips and flips the edit didn't touch don't count
  const real = (c) => !c.borderline && c.edit_touched_clause !== false;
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

  kids.push(h("div", { class: "compare-grid" },
    checksCard(run, d),
    h("div", { class: "compare-side" }, editCard(run.textDiff), numbersCard(run))));
  ui.root.replaceChildren(...kids);
}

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
    h("span", null, `${still.length} checks with the same result`), h("span", { class: "pill pill-muted" }, "Show"));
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
  const status = c.status === "fixed" ? h("span", { class: "tag tag-ok" }, "Fixed")
    : c.status === "newly_added" ? h("span", { class: "tag tag-risk" }, "New concern") : null;
  const body = h("div", { class: "row-body", hidden: !open },
    h("p", { class: "line muted" }, h("span", null, `Rune ${fmtP(c.p_v1)} → ${fmtP(c.p_v2)}`)),
    c.edit_touched_clause === true ? h("p", { class: "line" }, icon("pencil-simple-line"), h("span", null, "The edit touched this clause.")) : null,
    c.badge ? h("p", { class: "line" }, icon("info"), h("span", null, capFirst(c.badge) + ".")) : null,
    c.section_v2 ? h("button", { class: "link-btn", type: "button", onClick: () => go(`#/review/${encodeURIComponent(run.id)}`) }, icon("arrow-square-out"), `See it in v2 (${c.section_v2})`) : null,
  );
  const head = h("button", { class: "row-head diff-head", type: "button", "aria-expanded": String(open) },
    h("span", { class: "chev" }, icon("caret-right")),
    h("span", { class: "row-name" }, c.name, status, c.badge ? h("span", { class: "tag tag-dashed", title: c.badge }, c.borderline ? "Borderline" : "Not from the edit") : null),
    h("span", { class: "flip" },
      h("span", { class: `pill ${p1.cls}` }, p1.text), icon("arrow-right"), h("span", { class: `pill ${p2.cls}` }, p2.text)),
    h("span", { class: "dp num" }, dp));
  head.addEventListener("click", () => { body.hidden = !body.hidden; head.setAttribute("aria-expanded", String(!body.hidden)); });
  return h("li", { class: "row" + (open ? " is-selected" : "") }, head, body);
}

const capFirst = (s) => String(s).charAt(0).toUpperCase() + String(s).slice(1);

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
          t = first ? "…" + t.slice(-160) : last ? t.slice(0, 160) + "…" : t.slice(0, 100) + " … " + t.slice(-100);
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
function fmtField(k, v, detail) {
  if (v == null) return "not found";
  const kind = Array.isArray(detail) ? detail[0] : null;
  if (k === "liability_cap") return kind === "fees_months" ? `${v} months of fees` : kind === "fees_multiple" ? `${v}× the fees` : `$${Math.round(v).toLocaleString("en-US")}`;
  if (k === "fee") return `$${Math.round(v).toLocaleString("en-US")}${kind && kind !== "total" ? " per " + kind : ""}`;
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
  card.append(h("ul", { class: "flist" }, ...entries.map(([k, c]) => h("li", null,
    icon(c.edit_touched_clause ? "pencil-simple-line" : "shuffle"),
    h("span", null, `${FIELD[k] || k}: ${fmtField(k, c.v1, c.v1_detail)} → ${fmtField(k, c.v2, c.v2_detail)} `,
      c.edit_touched_clause === false ? h("span", { class: "tag tag-dashed", title: "The value moved without the edit touching its clause: extraction variance." }, "Not from the edit") : null)))));
  if (entries.some(([, c]) => c.edit_touched_clause === false)) {
    card.append(h("p", { class: "small muted" }, "“Not from the edit” means the number moved although its clause wasn't edited: the model read it differently this time."));
  }
  return card;
}

/* ================= live: edit a clause, run as v2 ================= */

function editor(run) {
  const wrap = h("div", { class: "compare" });
  if (!run.stage.done) {
    wrap.append(h("div", { class: "empty" }, icon("hourglass-medium", "duotone"), h("h2", null, "Wait for the analysis to finish"), h("p", null, "v2 is compared against a finished v1.")));
    return wrap;
  }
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
    btn.addEventListener("click", () => {
      if (area.hidden) {
        area.value = edits.get(s.id) ?? s.text;
        area.hidden = false; text.hidden = true; label.textContent = "Done";
        area.style.height = Math.min(520, Math.max(120, text.scrollHeight || 200)) + "px";
        area.focus();
      } else {
        const v = area.value;
        if (v.trim() && v !== s.text) { edits.set(s.id, v); text.textContent = v; flag.hidden = false; }
        else { edits.delete(s.id); text.textContent = s.text; flag.hidden = true; }
        area.hidden = true; text.hidden = false; label.textContent = "Edit"; refresh();
      }
    });
    list.append(h("section", { class: "clause" }, h("span", { class: "sid" }, s.id),
      h("div", { class: "clause-body" }, h("div", { class: "clause-tools" }, flag, btn), text, area)));
  }

  runBtn.addEventListener("click", async () => {
    err.textContent = "";
    runBtn.disabled = true;
    runBtn.lastChild.textContent = "Starting…";
    const full = run.sections.map((s) => edits.get(s.id) ?? s.text).join("\n\n");
    const res = await api.postAnalyze({ text: full, prevDocId: run.docId });
    runBtn.lastChild.textContent = "Run as v2";
    if (res.ok && res.body && res.body.doc_id) {
      const v2 = startLive(res.body.doc_id, { title: run.title + ", v2", prevId: run.docId });
      v2.prevDocParam = run.id;
      go(`#/compare/${encodeURIComponent(run.id)}`, true);
      return;
    }
    err.textContent = (res.body && (res.body.detail || res.body.message)) || "v2 couldn't start. Try again.";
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

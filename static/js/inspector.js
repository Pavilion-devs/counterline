// Details for the selected check: why it matters, the verified quote, then
// counter-wording (DeepSeek, streamed) and the fix loop (Rune re-scores the
// contract with that wording). Model text is only ever set as text.

import { store, emit } from "./state.js";
import * as api from "./api.js";
import { h, icon, fmtP, fmtWall, BAND_NAME, toast } from "./dom.js";
import { pillFor, quoteStatus, tintFor, REASON, isConcern, sampleById, pendingText } from "./run.js";

const liveBox = { el: null, id: null };

/* ================= render ================= */

export function render(el, run, ctx) {
  const cid = run.selected;
  const c = cid ? run.checks[cid] : null;
  const a = cid ? run.advice[cid] : null;
  const p = cid ? run.previews[cid] : null;
  const key = [run.uid, cid, run.confirmed, run.stage.done, c && c.bucket, run.marksRev, a ? a.rev : 0, p ? p.rev : 0].join("|");
  if (el.dataset.key === key) return;
  const sameCheck = el.dataset.cid === String(cid) && el.dataset.uid === String(run.uid);
  const oldScroll = el.querySelector(".insp-scroll");
  const keep = sameCheck && oldScroll ? oldScroll.scrollTop : 0;
  el.dataset.key = key;
  el.dataset.cid = String(cid);
  el.dataset.uid = String(run.uid);
  // the panel is rebuilt below; remember which control had focus so it can have it back
  const had = el.contains(document.activeElement) ? document.activeElement : null;
  const fid = sameCheck && had ? had.dataset.f || "panel" : null;
  const refocus = () => {
    if (!fid) return;
    const t = fid !== "panel" && el.querySelector(`[data-f="${fid}"]`);
    (t || el).focus({ preventScroll: true });
  };

  const close = h("button", { class: "icon-btn on-card insp-close", type: "button", "aria-label": "Close details", dataset: { f: "close" }, onClick: () => ctx.onClose() }, icon("x"));
  if (!c) {
    el.replaceChildren(close, h("div", { class: "insp-empty" }, h("div", null, icon("cursor-click"), h("p", null, "Select a check to see the quote, why it matters and what to ask for."))));
    refocus();
    return;
  }
  const scroll = h("div", { class: "insp-scroll" });
  const pill = pillFor(c);
  const top = h("header", { class: "insp-head" },
    h("div", { class: "insp-title" },
      h("h2", null, c.name),
      h("div", { class: "insp-meta" },
        h("span", { class: `pill ${pill.cls}` }, pill.text),
        h("span", { class: "num" }, `Rune ${fmtP(c.p)}${c.band ? ", " + (BAND_NAME[c.band] || c.band) : ""}`),
        c.benchmarked === false ? h("span", { class: "tag", title: "This check isn't covered by the benchmark" }, "Not benchmarked") : null)),
    close);
  if (c.why_it_matters) scroll.append(section("Why it matters", h("p", null, c.why_it_matters)));
  scroll.append(section("What was found", ...found(run, c)));
  if (isConcern(c)) scroll.append(negotiate(run, c, a, p));
  el.replaceChildren(top, scroll);
  if (keep) scroll.scrollTop = keep;
  refocus();
}

function section(title, ...kids) {
  return h("section", { class: "insp-sec" }, h("h3", null, title), ...kids);
}

function found(run, c) {
  const out = [];
  if (!c.bucket) {
    out.push(h("p", { class: "muted" }, pendingText(run, c)));
    return out;
  }
  const qs = quoteStatus(c);
  if (c.quote) {
    const tint = tintFor(c);
    const cls = "quote" + (c.quote_status === "not_found" ? " is-struck" : tint === "approx" ? "" : ` is-${tint}`);
    out.push(h("blockquote", { class: cls }, c.quote));
  }
  if (qs) out.push(h("p", { class: `qstatus ${qs.cls}` }, icon(qs.icon, qs.cls === "ok" ? "fill" : "regular"), qs.text));
  if (c.quote_status === "not_found") out.push(h("p", { class: "muted" }, "GLM's quote isn't in the contract, so this claim is unverified."));
  if (c.explanation) out.push(h("p", null, c.explanation));
  if (c.escalated) out.push(h("p", { class: "muted" }, "Rune was unsure; a quote verified in code confirmed it."));
  if (!c.quote) {
    if (c.polarity === "protective" && c.bucket === "NOT_FLAGGED") out.push(h("p", null, "No clause like this was found. Consider asking for one."));
    else if (c.bucket !== "NOT_FLAGGED") out.push(h("p", { class: "muted" }, "No clause was quoted."));
  }
  if (c.bucket === "ASK_A_LAWYER" && REASON[c.reason]) out.push(h("div", { class: "note note-ask" }, icon("scales"), h("p", null, REASON[c.reason])));
  if (c.bucket === "NOT_FLAGGED" && c.polarity !== "protective") out.push(h("div", { class: "note" }, icon("info"), h("p", null, "Below the review threshold. Not a guarantee it's absent.")));
  return out;
}

/* ================= counter-wording ================= */

function negotiate(run, c, a, p) {
  const wrap = section("Counter-wording");
  if (!run.stage.done || run.fatal) {
    wrap.append(h("p", { class: "muted" }, run.fatal ? "Not available: the analysis didn't finish." : "Available when the analysis finishes."));
    return wrap;
  }
  if (!a) {
    wrap.append(
      h("p", null, "Draft replacement wording, a plain explanation and a short email to send back."),
      h("button", { class: "btn btn-primary insp-draft", type: "button", dataset: { f: "draft" }, onClick: () => draft(run, c.id) }, icon("pencil-simple-line"), "Draft counter-wording"),
    );
    return wrap;
  }
  if (a.status === "streaming") {
    const box = h("div", { class: "stream-box", "aria-live": "polite" });
    box.textContent = a.text || "";
    liveBox.el = box; liveBox.id = `${run.uid}|${c.id}`;
    wrap.append(h("p", { class: "muted" }, "Drafting with DeepSeek…"), box);
    return wrap;
  }
  if (a.status === "live_only") {
    wrap.append(h("div", { class: "note" }, icon("info"), h("p", null, a.message || "This isn't in the recorded replay.")));
    return wrap;
  }
  if (a.status === "error") {
    wrap.append(h("div", { class: "note note-risk" }, icon("warning-circle"),
      h("div", null, h("p", null, a.message || "The draft failed."), h("button", { class: "link-btn", type: "button", dataset: { f: "retry" }, onClick: () => { delete run.advice[c.id]; draft(run, c.id); } }, "Try again"))));
    return wrap;
  }

  // done
  const parts = a.parts || {};
  const meta = a.meta || {};
  const t = a.timing || {};
  if (a.truncated) wrap.append(h("div", { class: "note note-ask" }, icon("warning"), h("p", null, "Cut short. Check before use.")));
  if (parts.explanation) wrap.append(h("p", null, parts.explanation));

  const ta = h("textarea", { class: "wording", id: `wording-${c.id}`, rows: "6", spellcheck: "true", maxlength: "4000", dataset: { f: "wording" } });
  ta.value = a.wording || "";
  // a result scored for other wording says so as soon as the text changes
  const stale = h("p", { class: "small muted" }, "You've changed the wording since this test. Test it again to score the new version.");
  const isStale = () => !!(p && p.status === "done" && typeof p.wording === "string" && ta.value.trim() !== p.wording);
  stale.hidden = !isStale();
  ta.addEventListener("input", () => { a.wording = ta.value; stale.hidden = !isStale(); });
  const modeText = meta.mode === "amend"
    ? `Replaces the quoted clause${meta.section ? " in " + meta.section : ""}.`
    : `A clause to add${meta.section ? " to " + meta.section : ""}.`;
  wrap.append(h("div", { class: "field" },
    h("label", { for: `wording-${c.id}` }, "Proposed wording"),
    h("p", { class: "field-hint" }, modeText, run.kind === "replay"
      ? " The recorded replay tests this wording as drafted; testing your own edits needs live mode."
      : " Edit it, then test it."),
    ta));

  // aria-disabled, not disabled, while scoring: a disabled button would lose keyboard focus
  const busy = !!(p && p.status === "loading");
  const actions = h("div", { class: "insp-actions" },
    h("button", { class: "btn btn-dark", type: "button", "aria-disabled": busy ? "true" : null, dataset: { f: "test" }, onClick: () => { if (!busy) testWording(run, c.id); } },
      icon("arrows-clockwise"), busy ? "Rune is scoring…" : "Test wording with Rune"));
  const sample = sampleById(run.followId);
  const redlinesOk = run.kind === "live" || !!(sample && sample.replay && sample.replay.redlines);
  if (redlinesOk) {
    actions.append(h("button", { class: "btn btn-quiet", type: "button", dataset: { f: "redlines" }, onClick: async (e) => {
      const b = e.currentTarget; b.disabled = true;
      const r = await api.downloadRedlines(run.followId);
      b.disabled = false;
      toast(r.ok ? "Redlines downloaded" : r.message);
    } }, icon("download-simple"), "Download redlines (.docx)"));
  }
  wrap.append(actions);
  if (p) wrap.append(stale, fixResult(c, p));

  if (parts.email) {
    const mail = h("div", { class: "mail" });
    mail.textContent = parts.email;
    wrap.append(h("div", { class: "field" },
      h("div", { class: "field-row" }, h("span", { class: "field-label" }, "Email to the client"),
        h("button", { class: "btn btn-ghost btn-sm", type: "button", dataset: { f: "copy" }, onClick: () => copy(parts.email) }, icon("copy"), "Copy email")),
      mail));
  }
  const timing = [];
  if (typeof t.ttft_content_s === "number") timing.push(`first words after ${fmtWall(t.ttft_content_s)}`);
  if (typeof t.wall_s === "number") timing.push(`done after ${fmtWall(t.wall_s)}`);
  wrap.append(h("p", { class: "small muted" },
    `Drafted by DeepSeek${timing.length ? ": " + timing.join(", ") + " (wall time)" : ""}.`,
    meta.recorded_replay ? " Recorded replay." : "",
    " An AI draft for discussion, not legal advice."));
  return wrap;
}

function copy(text) {
  if (!navigator.clipboard) { toast("Copy isn't available here. Select the text instead."); return; }
  navigator.clipboard.writeText(text).then(() => toast("Email copied"), () => toast("Couldn't copy. Select the text instead."));
}

export function draft(run, cid) {
  const c = run.checks[cid];
  if (!c || !isConcern(c) || !run.stage.done) return;
  const prev = run.advice[cid];
  if (prev && (prev.status === "streaming" || prev.status === "done")) return;
  const a = { status: "streaming", text: "", rev: (prev ? prev.rev : 0) + 1, meta: null };
  run.advice[cid] = a;
  emit("advice");
  const id = `${run.uid}|${cid}`;
  const bump = () => { if (store.run === run) { a.rev++; emit("advice"); } };
  const end = () => { s.close(); run.streams.delete(s); };
  const s = api.sse(api.negotiateUrl(run.followId, cid), {
    meta: (d) => { a.meta = d; },
    delta: (d) => {
      a.text += (d && d.text) || "";
      if (liveBox.id === id && liveBox.el && liveBox.el.isConnected) {
        liveBox.el.textContent = a.text;
        liveBox.el.scrollTop = liveBox.el.scrollHeight;
      }
    },
    done: (d) => {
      end();
      a.status = "done";
      a.parts = (d && d.parts) || {};
      a.timing = (d && d.timing) || {};
      a.truncated = !!(d && d.truncated);
      a.wording = a.parts.counter_wording || "";
      a.stored = a.wording;
      bump();
    },
    error: (d) => { run.streams.delete(s); a.status = "error"; a.message = api.errText(d, "The draft failed. Try again."); bump(); },
    live_only: (d) => { end(); a.status = "live_only"; a.message = d && d.message; bump(); },
    onDrop: () => { run.streams.delete(s); if (a.status === "streaming") { a.status = "error"; a.message = "The connection dropped before the draft finished."; bump(); } },
  });
  run.streams.add(s);
}

/* ================= fix loop ================= */

async function testWording(run, cid) {
  const a = run.advice[cid];
  const wording = ((a && a.wording) || "").trim();
  if (!wording) { toast("Add some wording first."); return; }
  const custom = wording !== ((a && a.stored) || "").trim();
  const prev = run.previews[cid];
  const p = { status: "loading", rev: (prev ? prev.rev : 0) + 1, wording };
  run.previews[cid] = p;
  emit("preview");
  const res = await api.postPreview(run.followId, cid, custom ? wording : null);
  // a newer test (or another contract) has taken over: this answer is stale
  if (run.previews[cid] !== p || store.run !== run) return;
  if (res.ok && api.isLiveOnly(res.body)) { p.status = "live_only"; p.message = res.body.message; }
  else if (res.ok && res.body && res.body.verdict) { p.status = "done"; p.result = res.body; }
  else { p.status = "error"; p.message = api.errText(res.body, "Rune couldn't score this wording. Try again."); }
  p.rev++;
  emit("preview");
}

function fixResult(c, p) {
  if (p.status === "loading") return h("p", { class: "fix-wait muted" }, "Rune is scoring the contract with this wording…");
  if (p.status === "live_only") return h("div", { class: "note" }, icon("info"), h("p", null, p.message || "Testing your own wording needs live mode."));
  if (p.status === "error") return h("div", { class: "note note-risk" }, icon("warning-circle"), h("p", null, p.message));
  const r = p.result;
  const tone = r.verdict === "improved" ? "ok" : r.verdict === "worse" ? "risk" : "flat";
  const ic = r.verdict === "improved" ? icon("check-circle", "fill") : r.verdict === "worse" ? icon("warning-circle", "fill") : icon("minus-circle", "fill");
  const risks = (r.side_effects || []).filter((s) => s.polarity === "risk");
  const prots = (r.side_effects || []).filter((s) => s.polarity === "protective");
  const lowerBetter = r.polarity !== "protective";
  return h("div", { class: `fix fix-${tone}` },
    h("p", { class: "fix-label" }, ic, h("span", null, r.label)),
    bar(r),
    h("p", { class: "fix-nums num" },
      `${fmtP(r.p_before)} → ${fmtP(r.p_after)}, ${BAND_NAME[r.band_before] || r.band_before} → ${BAND_NAME[r.band_after] || r.band_after}`),
    h("p", { class: "small muted" }, `Rune's score from 0 to 1. ${lowerBetter ? "Lower is better for a risk." : "Higher is better for a protection."} The shaded zone is Rune's measured run-to-run noise.`, thText(r)),
    freshNote(c, r),
    risks.length ? h("div", { class: "fx" }, h("span", { class: "small" }, "May add risk:"), ...risks.map((s) => h("span", { class: "tag tag-dashed" }, s.name))) : null,
    prots.length ? h("div", { class: "fx" }, h("span", { class: "small" }, "May weaken protection:"), ...prots.map((s) => h("span", { class: "tag tag-dashed" }, s.name))) : null,
    (risks.length || prots.length) ? h("p", { class: "small muted" }, "Side effects can include Rune's run-to-run noise.") : null,
    h("p", { class: "fix-disclaimer" }, r.disclaimer || "Rune's preview score with this wording. Not legal advice."),
    h("p", { class: "small muted" },
      `Wall time ${fmtWall(r.wall_time_s)}${r.cached ? ", already scored, so no new call" : ""}.`,
      r.recorded_replay ? (r.note ? ` Recorded replay: ${String(r.note).replace(/\.+$/, "")}.` : " Recorded replay.") : ""),
  );
}

// "before" is a fresh Rune run, not the board's stored score; say so when they differ
function freshNote(c, r) {
  if (typeof c.p !== "number" || typeof r.p_before !== "number" || fmtP(c.p) === fmtP(r.p_before)) return null;
  const gap = Math.abs(c.p - r.p_before);
  const db = typeof r.deadband === "number" ? r.deadband : 0;
  return h("p", { class: "small muted" },
    `Why “before” isn't the board's ${fmtP(c.p)}: this test scores the contract twice from scratch, side by side, once as it is and once with the new wording.`,
    db && gap <= db ? " The gap is within Rune's run-to-run noise." : "");
}

// the check's band thresholds, when the API sends them (null for checks without any)
const ths = (r) => r.thresholds && typeof r.thresholds.t_lo === "number" && typeof r.thresholds.t_hi === "number";
// some checks have no review band (t_lo == t_hi): one tick, one threshold
const tickList = (r) => (!ths(r) ? [] : r.thresholds.t_lo === r.thresholds.t_hi ? [r.thresholds.t_lo] : [r.thresholds.t_lo, r.thresholds.t_hi]);
function thText(r) {
  const t = tickList(r);
  if (t.length === 1) return ` The tick is this check's threshold: below ${fmtP(t[0])} is below threshold, and ${fmtP(t[0])} or more is the high band.`;
  if (t.length === 2) return ` The two ticks are this check's thresholds: below ${fmtP(t[0])} is below threshold, ${fmtP(t[0])} to ${fmtP(t[1])} is the review band, and ${fmtP(t[1])} or more is the high band.`;
  return "";
}

function bar(r) {
  const pct = (x) => `${(Math.max(0, Math.min(1, x)) * 100).toFixed(2)}%`;
  const db = typeof r.deadband === "number" ? r.deadband : 0;
  const lo = Math.max(0, r.p_before - db), hi = Math.min(1, r.p_before + db);
  const a = Math.min(r.p_before, r.p_after), b = Math.max(r.p_before, r.p_after);
  const ticks = tickList(r);
  const tickLabel = ticks.length === 1 ? `; threshold at ${fmtP(ticks[0])}` : ticks.length === 2 ? `; thresholds at ${fmtP(ticks[0])} and ${fmtP(ticks[1])}` : "";
  return h("div", { class: "fixbar", role: "img", "aria-label": `Rune score moved from ${fmtP(r.p_before)} to ${fmtP(r.p_after)}${tickLabel}` },
    h("div", { class: "fixbar-track" },
      h("span", { class: "fixbar-noise", style: { left: pct(lo), width: `calc(${pct(hi)} - ${pct(lo)})` } }),
      h("span", { class: "fixbar-move", style: { left: pct(a), width: `calc(${pct(b)} - ${pct(a)})` } }),
      ...ticks.map((t) => h("span", { class: "fixbar-tick", style: { left: pct(t) } })),
      h("span", { class: "fixbar-dot is-before", style: { left: pct(r.p_before) } }),
      h("span", { class: "fixbar-dot is-after", style: { left: pct(r.p_after) } })),
    h("div", { class: "fixbar-scale" }, h("span", null, "0"), h("span", { class: "fixbar-key" }, h("i", { class: "k-before" }), "before", h("i", { class: "k-after" }), "after", ...(ticks.length ? [h("i", { class: "k-tick" }), "threshold"] : [])), h("span", null, "1")),
  );
}

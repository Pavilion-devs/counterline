// Money strip: the deal numbers turned into plain consequences. Every figure
// comes from the engine (numbers.computed or POST /api/whatif); nothing is
// computed or guessed here.

import { emit } from "./state.js";
import * as api from "./api.js";
import { h, icon, fmtInt } from "./dom.js";

const LINE_TITLE = { renewal: "Renewal", liability: "Liability", payment: "Payment" };
const LINE_ICON = { renewal: "arrows-counter-clockwise", liability: "shield-warning", payment: "clock-countdown" };
const WHATIF_TITLE = {
  cancel_at_50: "Client cancels halfway",
  pays_90_late: "Client pays 90 days late",
  miss_renewal_notice: "You miss the renewal notice",
  claim_250k: "A $250,000 claim",
  ip_before_final_invoice: "IP moves before the final invoice",
};
const INPUT_NAME = {
  notice_days: "notice period", payment_days: "payment terms", duration_months: "contract length",
  renewal_term_months: "renewal term", initial_term_months: "initial term", start_date: "start date",
  fee: "fee", liability_cap: "liability cap", total_value: "contract value",
};
const FIELD_NAME = {
  fee: "Fee", payment_days: "Payment terms", liability_cap: "Liability cap", notice_days: "Notice period",
  renewal_term_months: "Renewal term", initial_term_months: "Initial term", start_date: "Start date",
};
const DROP_REASON = {
  malformed_value: "the value didn't parse",
  quote_not_found: "its quote isn't in the contract",
  context_not_in_quote: "the quote isn't about this",
  number_not_in_quote: "the number isn't in its quote",
  period_not_in_quote: "the period isn't in its quote",
  non_usd_currency: "it isn't in US dollars",
};

const needs = (missing) => "Needs: " + (missing || []).map((m) => INPUT_NAME[m] || m).join(", ") + ".";

// value slider: log scale from $1,000 to $10,000,000
const V_MIN = 3, V_MAX = 7;
const toValue = (s) => Math.round(10 ** (V_MIN + (s / 1000) * (V_MAX - V_MIN)) / 500) * 500;
const toSlider = (v) => Math.round(((Math.log10(v) - V_MIN) / (V_MAX - V_MIN)) * 1000);

export function render(slot, run) {
  // the strip is drawn as soon as a run starts and keeps its size, so nothing below it jumps when numbers land
  if (!run || run.fatal || run.liveOnly) { slot.replaceChildren(); slot._uid = null; return; }
  const m = (run.money ||= { open: false, rev: 0, req: 0, total: null, months: null, computed: null, error: "" });
  if (slot._uid !== run.uid) { slot._uid = run.uid; slot._refs = skeleton(slot, run, m); slot._key = ""; }
  const key = [run.stage.numbers, m.open, m.rev].join("|");
  if (slot._key === key) return;
  slot._key = key;
  fill(slot._refs, run, m);
}

function skeleton(slot, run, m) {
  const r = { cards: {} };
  const cardEls = ["renewal", "liability", "payment"].map((id) => {
    const body = h("div", { class: "mcard-body" });
    const flag = h("span", { class: "mcard-flag" });
    const el = h("div", { class: "mcard" }, h("div", { class: "mcard-title" }, icon(LINE_ICON[id]), h("span", null, LINE_TITLE[id]), flag), body);
    r.cards[id] = { el, body, flag };
    return el;
  });
  r.toggle = h("button", { class: "btn btn-quiet btn-sm money-toggle", type: "button", "aria-expanded": "false", "aria-controls": "money-panel",
    onClick: () => { m.open = !m.open; m.rev++; emit("money"); } });
  r.notes = h("div", { class: "money-notes" });
  r.wgrid = h("div", { class: "wgrid" });
  r.sliderSlot = h("div", { class: "sliders" });
  r.fields = h("div", { class: "fields" });
  r.scope = h("ul", { class: "scope" });
  r.panel = h("div", { class: "money-panel", id: "money-panel", hidden: true }, r.wgrid, h("div", { class: "money-side" }, r.sliderSlot, r.fields, r.scope));
  slot.replaceChildren(h("div", { class: "money-strip" }, ...cardEls, r.toggle), r.notes, r.panel);
  return r;
}

function fill(r, run, m) {
  const n = run.numbers;
  const computed = m.computed || (n && n.computed) || {};
  for (const id of ["renewal", "liability", "payment"]) {
    const line = computed && (computed.lines || []).find((l) => l.id === id);
    const kids = [];
    if (!n) kids.push(h("p", { class: "mcard-text muted" }, "Working out the deal numbers…"));
    else if (!line) kids.push(h("p", { class: "mcard-text muted" }, "Not available."));
    else if (line.available) kids.push(h("p", { class: "mcard-text", title: line.text || "" }, line.text || ""));
    else kids.push(h("p", { class: "mcard-text muted" }, needs(line.missing)));
    r.cards[id].body.replaceChildren(...kids);
    r.cards[id].flag.replaceChildren(...(line && line.note ? [h("span", { class: "tag tag-ask", title: line.note }, icon("scales"), "Ask a lawyer")] : []));
  }
  r.toggle.disabled = !n;
  r.toggle.setAttribute("aria-expanded", String(m.open));
  r.toggle.replaceChildren(m.open ? icon("caret-up") : icon("caret-down"), m.open ? "Hide what-ifs" : "What-ifs");

  r.notes.replaceChildren();
  if (n && n.status !== "ok") {
    r.notes.append(h("div", { class: "note note-ask" }, icon("warning"), h("p", null,
      n.status === "error" ? "The deal numbers couldn't be read this time. The flags still stand." : "The deal numbers couldn't be read from this contract. The flags still stand.")));
  }

  r.panel.hidden = !(m.open && n);
  if (!m.open || !n) return;
  if (!r.sliders) r.sliders = buildSliders(r, run, m, n, computed);
  r.sliders.error.textContent = m.error || "";
  r.sliders.clear.hidden = m.total == null && m.months == null;

  r.wgrid.replaceChildren(...(computed.whatifs || []).map((w) =>
    h("div", { class: "wcard" },
      h("p", { class: "wcard-title" }, w.title || WHATIF_TITLE[w.id] || w.id),
      w.available ? h("p", null, w.text || "") : h("p", { class: "muted" }, needs(w.missing)),
      w.note ? h("p", { class: "mcard-note" }, icon("scales"), w.note) : null)));

  const fields = n.fields || {};
  const rows = Object.entries(fields).filter(([, f]) => f && f.status !== "absent").map(([k, f]) => {
    const label = FIELD_NAME[k] || k;
    if (f.status === "verified") {
      return h("li", null, icon("seal-check", "fill"), h("span", null, `${label}: ${fieldValue(k, f)}`, f.true_section ? h("span", { class: "muted" }, ` (quote verified in ${f.true_section})`) : null));
    }
    return h("li", { class: "muted" }, icon("question"), h("span", null, `${label}: found but not verified, because ${DROP_REASON[f.reason] || f.reason || "it couldn't be checked"}.`));
  });
  r.fields.replaceChildren(...(rows.length ? [h("h3", null, "Deal numbers"), h("ul", { class: "flist" }, ...rows)] : []));
  // the lawyer notes on the strip's tags are hover-only there, so they're written out here too
  const notes = (computed.lines || []).filter((l) => l.note).map((l) => h("li", null, `${LINE_TITLE[l.id] || l.id}: ${l.note}`));
  r.scope.replaceChildren(...notes, ...(n.scope || []).map((s) => h("li", null, s)));
}

function buildSliders(r, run, m, n, computed) {
  const fields = n.fields || {};
  const term = fields.initial_term_months && fields.initial_term_months.status === "verified" ? fields.initial_term_months.value : null;
  const vInit = m.total != null ? m.total : (computed.total_value || 50000);
  const dInit = m.months != null ? m.months : (term || 12);
  const vOut = h("output", { class: "num", for: "wi-value" }, m.total != null ? "$" + fmtInt(m.total) : "Not set");
  const dOut = h("output", { class: "num", for: "wi-months" }, m.months != null ? `${m.months} months` : "Not set");
  // defaults the sliders start from and return to
  const vBase = (n.computed && n.computed.total_value) || 50000;
  const dBase = term || 12;
  const vIn = h("input", { type: "range", min: "0", max: "1000", step: "1", value: String(toSlider(vInit)), id: "wi-value", "aria-describedby": "wi-assume", "aria-valuetext": "$" + fmtInt(toValue(toSlider(vInit))) });
  const dIn = h("input", { type: "range", min: "1", max: "60", step: "1", value: String(dInit), id: "wi-months", "aria-describedby": "wi-assume", "aria-valuetext": `${dInit} months` });
  let timer = null;
  const later = () => { clearTimeout(timer); timer = setTimeout(() => recompute(run, m, n), 300); };
  const error = h("p", { class: "field-error", role: "alert" });
  vIn.addEventListener("input", () => { m.total = toValue(+vIn.value); vIn.setAttribute("aria-valuetext", "$" + fmtInt(m.total)); vOut.textContent = "$" + fmtInt(m.total); clear.hidden = false; later(); });
  dIn.addEventListener("input", () => { m.months = +dIn.value; dIn.setAttribute("aria-valuetext", `${m.months} months`); dOut.textContent = `${m.months} months`; clear.hidden = false; later(); });
  const clear = h("button", { class: "link-btn", type: "button", onClick: () => {
    clearTimeout(timer);
    m.req++; // an answer still on its way is for the old assumptions
    m.total = null; m.months = null; m.computed = null; m.error = "";
    vIn.value = String(toSlider(vBase)); vIn.setAttribute("aria-valuetext", "$" + fmtInt(toValue(+vIn.value)));
    dIn.value = String(dBase); dIn.setAttribute("aria-valuetext", `${dBase} months`);
    vOut.textContent = "Not set"; dOut.textContent = "Not set";
    m.rev++; emit("money");
  } }, "Clear my assumptions");
  r.sliderSlot.replaceChildren(
    h("p", { class: "small muted", id: "wi-assume" }, "Your assumptions. They change the arithmetic only, never the flags."),
    h("div", { class: "slider" }, h("label", { for: "wi-value" }, "Contract value"), vOut, vIn),
    h("div", { class: "slider" }, h("label", { for: "wi-months" }, "Contract length"), dOut, dIn),
    error, clear);
  return { error, clear };
}

function fieldValue(k, f) {
  const v = f.value;
  if (k === "fee") return `$${fmtInt(v)}${f.period && f.period !== "total" ? " per " + f.period : " in total"}`;
  if (k === "payment_days") return `net ${v} days`;
  if (k === "notice_days") return `${v} days`;
  if (k.endsWith("_months")) return `${v} months`;
  if (k === "liability_cap") return f.kind === "fees_months" ? `${v} months of fees` : f.kind === "fees_multiple" ? `${v}× the fees` : f.kind === "amount" || f.kind == null ? `$${fmtInt(v)}` : String(v);
  return String(v);
}

async function recompute(run, m, n) {
  const ids = (b) => Object.values(run.checks).filter((c) => c.bucket === b).map((c) => c.id);
  const overrides = {};
  if (m.total != null) overrides.total_value = m.total;
  if (m.months != null) overrides.duration_months = m.months;
  const req = ++m.req;
  if (m.total == null && m.months == null) { m.computed = null; m.rev++; emit("money"); return; }
  const res = await api.postWhatif({ fields: n.fields || {}, confirmed_checks: ids("CONFIRMED"), ask_lawyer_checks: ids("ASK_A_LAWYER"), overrides });
  if (req !== m.req) return; // a later drag or a clear has replaced this request
  if (res.ok && res.body && res.body.computed) { m.computed = res.body.computed; m.error = ""; }
  else m.error = api.errText(res.body, "Couldn't recompute. Try again.");
  m.rev++;
  emit("money");
}

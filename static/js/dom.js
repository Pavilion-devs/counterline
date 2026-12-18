// DOM helpers. Security rule (docs/API.md): text from a contract or a model is
// only ever placed with text nodes / textContent. Nothing here sets innerHTML.

export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  if (props) {
    for (const [k, v] of Object.entries(props)) {
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "text") el.textContent = v;
      else if (k === "dataset") Object.assign(el.dataset, v);
      else if (k === "style" && typeof v === "object") Object.assign(el.style, v);
      else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2).toLowerCase(), v);
      else if (v === true) el.setAttribute(k, "");
      else el.setAttribute(k, String(v));
    }
  }
  add(el, kids);
  return el;
}

export function add(el, kids) {
  for (const k of [kids].flat(Infinity)) {
    if (k == null || k === false) continue;
    el.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return el;
}

/** Phosphor icon. weight: "regular" | "fill" | "duotone". */
export function icon(name, weight = "regular") {
  const cls = weight === "regular" ? "ph" : `ph-${weight}`;
  return h("i", { class: `${cls} ph-${name}`, "aria-hidden": "true" });
}

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

export function fmtS(x, digits = 2) {
  if (typeof x !== "number" || !isFinite(x)) return "–";
  return x.toFixed(digits) + " s";
}
/** Round half-up (toFixed rounds 0.425 down to 0.42, which would flatter a timing). */
export function roundUp(x, d) { const k = 10 ** d; return (Math.round(x * k + 1e-9) / k).toFixed(d); }
export function fmtWall(x) {
  if (typeof x !== "number" || !isFinite(x)) return "–";
  return (x < 10 ? roundUp(x, 2) : roundUp(x, 1)) + " s";
}
export function fmtUsd(x) {
  if (typeof x !== "number" || !isFinite(x)) return "–";
  return "$" + (x < 0.01 ? x.toFixed(4) : x.toFixed(2));
}
export function fmtP(p) {
  if (typeof p !== "number" || !isFinite(p)) return "no score";
  const [a, b = ""] = p.toFixed(4).replace(/0+$/, "").split(".");
  return a + "." + b.padEnd(2, "0");
}
export function fmtInt(n) { return Math.round(n).toLocaleString("en-US"); }

export const BAND_NAME = { below: "below threshold", mid: "review band", high: "high band" };

let toastTimer = null;
export function toast(msg) {
  const t = document.getElementById("toast");
  if (!t) return;
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, 2600);
}

export const reducedMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

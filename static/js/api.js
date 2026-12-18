// Thin wrappers over the engine API (docs/API.md).

const enc = encodeURIComponent;

async function json(url, opts) {
  let r;
  try { r = await fetch(url, opts); }
  catch { return { ok: false, status: 0, body: { detail: "Couldn't reach the server. Check it's running and try again." } }; }
  let body = null;
  try { body = await r.json(); } catch { body = null; }
  return { ok: r.ok, status: r.status, body };
}

export const getHealth = () => json("/health");
export const getSamples = () => json("/api/samples");
export const getBenchmark = () => json("/api/benchmark");

export function postAnalyze({ file, text, prevDocId }) {
  const fd = new FormData();
  if (file) fd.append("file", file);
  if (text) fd.append("text", text);
  if (prevDocId) fd.append("prev_doc_id", prevDocId);
  return json("/api/analyze", { method: "POST", body: fd });
}

export function postWhatif(body) {
  return json("/api/whatif", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
}

export function postPreview(docId, checkId, wording) {
  const opts = { method: "POST", headers: { "Content-Type": "application/json" } };
  opts.body = JSON.stringify(wording != null ? { wording } : {});
  return json(`/api/preview/${enc(docId)}/${enc(checkId)}`, opts);
}

/**
 * A message fit to show a person. FastAPI 422s send `detail` as a list, and
 * live failures can carry raw exception names or HTTP codes: those become the
 * fallback sentence. Plain 400/404/409/413 sentences pass through.
 */
export function errText(body, fallback) {
  let d = body && (body.detail ?? body.message);
  if (typeof d !== "string" || !d.trim()) return fallback;
  // "couldn't parse this PDF (PdfReadError): is it text-based?" keeps its hint, loses the code
  d = d.replace(/\s*\(\w*(?:Error|Exception|Timeout)\w*\)/g, "");
  if (/\w*(Error|Exception|Timeout)\b|fireworks \d{3}|Traceback|preview failed/i.test(d)) return fallback;
  // the server's short notes (a clause, a dash, a clause) read as sentences here
  let t = d.trim().replace(/\s+\u2014\s+/g, ". ").replace(/\.\s+([a-z])/g, (m, c) => ". " + c.toUpperCase());
  if (!/^v\d/.test(t)) t = t.charAt(0).toUpperCase() + t.slice(1);
  return /[.!?)]$/.test(t) ? t : t + ".";
}

/** True when a JSON answer is the replay "not recorded" envelope. */
export const isLiveOnly = (b) => !!(b && b.available === false && b.live_only);

/**
 * Open an SSE stream. handlers: { [event]: fn(data) }, plus optional
 * onDrop() for a dropped connection. The server's own `error` event carries
 * JSON; the browser's connection error does not, so the two are told apart.
 */
export function sse(url, handlers) {
  const es = new EventSource(url);
  let closed = false;
  const close = () => { closed = true; es.close(); };
  const parse = (e) => { try { return JSON.parse(e.data); } catch { return {}; } };
  for (const [name, fn] of Object.entries(handlers)) {
    if (name === "error" || name === "onDrop") continue;
    es.addEventListener(name, (e) => fn(parse(e)));
  }
  es.addEventListener("error", (e) => {
    if (typeof e.data === "string") { handlers.error?.(parse(e)); close(); return; }
    // connection problem: never let EventSource silently restart a finished run
    if (!closed) { close(); handlers.onDrop?.(); }
  });
  return { close, get closed() { return closed; } };
}

export const streamUrl = (docId) => `/api/stream/${enc(docId)}`;
export const replayUrl = (sampleId) => `/api/replay/${enc(sampleId)}`;
export const negotiateUrl = (docId, checkId) => `/api/negotiate/${enc(docId)}/${enc(checkId)}`;

/** Redlines: never a plain link, because replay can answer 200 with JSON. */
export async function downloadRedlines(docId) {
  let r;
  try { r = await fetch(`/api/redlines/${enc(docId)}`); }
  catch { return { ok: false, message: "Couldn't reach the server." }; }
  const ct = r.headers.get("content-type") || "";
  if (ct.includes("application/json")) {
    let b = {}; try { b = await r.json(); } catch {}
    return { ok: false, message: errText(b, "No redlines yet.") };
  }
  if (!r.ok || !ct.includes("application/vnd.openxmlformats-officedocument.wordprocessingml.document")) {
    return { ok: false, message: "Couldn't build the redlines. Try again." };
  }
  const blob = await r.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = "Proposed Redlines.docx";
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
  return { ok: true };
}

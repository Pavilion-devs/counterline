import { store } from "./state.js";
import * as api from "./api.js";
import { h, icon, fmtInt } from "./dom.js";
import { startReplay, startLive, sampleTitle } from "./run.js";
import { go } from "./router.js";

const MAX_BYTES = 10 * 1024 * 1024;
const TILE_TINTS = ["t-blue", "t-green", "t-teal"];

function tileIcon(s) {
  const t = String(s.title || "").toUpperCase();
  if (t.includes("SPONSOR")) return "megaphone-simple";
  if (t.includes("RESELL") || t.includes("DISTRIB")) return "storefront";
  if (t.includes("SERVICE") || t.includes("CONSULT")) return "briefcase";
  if (t.includes("LICEN")) return "key";
  return "file-text";
}

let local = { file: null, text: "", pasteOpen: false };
let visit = 0; // bumped on unmount, so a reply that lands after the person left is ignored

export function mount(view) {
  const me = ++visit;
  const product = (store.health && store.health.product) || "This tool";
  const live = store.live;

  const intro = h("section", { class: "start-intro" },
    h("h1", null, "Stress-test a contract before you sign it"),
    h("p", null, `Upload a client contract. ${product} flags the clauses worth raising, quotes each one from the contract, and checks every quote in code before it shows it to you.`),
  );

  /* ---- sample tiles ---- */
  const tiles = h("div", { class: "tiles" });
  store.samples.forEach((s, i) => {
    if (!s.replay || !s.replay.stream) return;
    const t = sampleTitle(s);
    const facts = [t.sub, `${fmtInt(s.chars || 0)} characters`].filter(Boolean).join(". ");
    tiles.append(h("button", { class: "tile", type: "button", onClick: () => { startReplay(s.id); go(`#/review/${encodeURIComponent(s.id)}`); } },
      h("span", { class: `tile-icon ${TILE_TINTS[i % TILE_TINTS.length]}` }, icon(tileIcon(s), "duotone")),
      h("span", { class: "tile-text" }, h("span", { class: "tile-title" }, t.title), h("span", { class: "tile-sub" }, facts)),
      h("span", { class: "tile-go" }, icon("arrow-right")),
    ));
  });
  const withV2 = store.samples.find((s) => s.replay && s.replay.v2);
  if (withV2) {
    const t = sampleTitle(withV2);
    tiles.append(h("button", { class: "tile", type: "button", onClick: () => go(`#/compare/${encodeURIComponent(withV2.id)}`) },
      h("span", { class: "tile-icon t-yellow" }, icon("git-diff", "duotone")),
      h("span", { class: "tile-text" }, h("span", { class: "tile-title" }, "Compare v1 → v2"), h("span", { class: "tile-sub" }, `${t.title}, before and after an edit`)),
      h("span", { class: "tile-go" }, icon("arrow-right")),
    ));
  }
  const samples = h("section", { "aria-labelledby": "samples-h" },
    h("div", { class: "samples-head" },
      h("h2", { id: "samples-h" }, "Open a recorded sample"),
      h("p", null, "Real runs of the full pipeline on public contracts, recorded so they work without an API key."),
    ),
    store.serverDown
      ? h("p", { class: "note note-risk" }, icon("warning"), "Couldn't reach the server. Check it's running, then reload.")
      : tiles,
  );

  /* ---- upload card ---- */
  const fileInput = h("input", { type: "file", accept: ".pdf,.docx,.txt,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,text/plain", hidden: true });
  const err = h("p", { class: "field-error", role: "alert" });
  const sheet = h("div", { class: "sheet is-empty" });
  const previewName = h("span", { class: "card-sub" });
  const textarea = h("textarea", { id: "paste-text", spellcheck: "false", placeholder: "Paste the full contract text" });
  const paste = h("div", { class: "paste-field", hidden: true }, h("label", { for: "paste-text" }, "Contract text"), textarea);
  const fileRow = h("div", { class: "file-row", hidden: true });
  const analyze = h("button", { class: "btn btn-primary btn-block", type: "button" }, "Analyze contract");
  const liveNote = h("p", { class: "note" }, icon("info"), live
    ? "Your contract is sent to Fireworks AI for the review. It's held in memory for up to 30 minutes and never saved to disk."
    : "Analyzing your own contract needs live mode: run it locally with your Fireworks API key. The recorded samples above work without one.");

  // a drop target for the mouse; its two buttons are the keyboard controls
  const dz = h("div", { class: "dropzone" },
    h("span", { class: "dz-icon" }, icon("file-arrow-up", "duotone")),
    h("p", { class: "dz-title" }, "Drop a contract here"),
    h("p", { class: "dz-sub" }, "PDF, DOCX or TXT, up to 10 MB"),
    h("div", { class: "dz-actions" },
      h("button", { class: "btn btn-quiet btn-sm", type: "button", onClick: (e) => { e.stopPropagation(); fileInput.click(); } }, icon("upload-simple"), "Choose file"),
      h("button", { class: "btn btn-quiet btn-sm", type: "button", onClick: (e) => { e.stopPropagation(); togglePaste(true); } }, icon("clipboard-text"), "Paste text"),
    ),
  );

  function setError(msg) { err.textContent = msg || ""; }

  function refresh() {
    const ready = !!(local.file || local.text.trim());
    analyze.disabled = !ready || !live;
    // preview
    sheet.replaceChildren();
    if (local.file) {
      previewName.textContent = local.file.name;
      const kind = (local.file.name.split(".").pop() || "").toLowerCase();
      if (kind === "txt" && local.fileText != null) {
        sheet.className = "sheet";
        sheet.textContent = local.fileText.slice(0, 6000);
      } else {
        sheet.className = "sheet is-empty";
        sheet.append(h("div", null, icon(kind === "pdf" ? "file-pdf" : "file-doc"), h("p", null, local.file.name), h("p", null, "The text appears after analysis.")));
      }
      fileRow.hidden = false;
      fileRow.replaceChildren(
        h("span", { class: "file-icon" }, icon("file-text", "duotone")),
        h("span", { class: "file-name" }, local.file.name),
        h("span", { class: "file-size" }, `${(local.file.size / 1024).toFixed(local.file.size < 10240 ? 1 : 0)} KB`),
        h("button", { class: "icon-btn on-card", type: "button", "aria-label": "Remove file", onClick: () => { local.file = null; local.fileText = null; fileInput.value = ""; refresh(); } }, icon("x")),
      );
    } else if (local.text.trim()) {
      previewName.textContent = "Pasted text";
      sheet.className = "sheet";
      sheet.textContent = local.text.slice(0, 6000);
      fileRow.hidden = true;
    } else {
      previewName.textContent = "";
      sheet.className = "sheet is-empty";
      sheet.append(h("div", null, icon("file-text"), h("p", null, "Your contract's first page shows here.")));
      fileRow.hidden = true;
    }
  }

  function takeFile(f) {
    setError("");
    if (!f) return;
    const ext = (f.name.split(".").pop() || "").toLowerCase();
    if (!["pdf", "docx", "txt"].includes(ext)) { setError("That file type isn't supported. Use a PDF, DOCX or TXT file."); return; }
    if (f.size > MAX_BYTES) { setError("That file is over 10 MB. Try a smaller file, or paste the text."); return; }
    local.file = f; local.fileText = null; local.text = ""; textarea.value = "";
    togglePaste(false);
    if (ext === "txt") {
      f.text().then((t) => { if (local.file === f) { local.fileText = t; refresh(); } })
        .catch(() => { if (local.file === f) setError("That file couldn't be read. Try again, or paste the text."); });
    }
    refresh();
  }

  function togglePaste(open) {
    local.pasteOpen = open;
    paste.hidden = !open;
    if (open) { local.file = null; local.fileText = null; fileInput.value = ""; refresh(); textarea.focus(); }
  }

  fileInput.addEventListener("change", () => takeFile(fileInput.files && fileInput.files[0]));
  dz.addEventListener("click", (e) => { if (!e.target.closest("button")) fileInput.click(); });
  for (const ev of ["dragenter", "dragover"]) dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("is-drag"); });
  for (const ev of ["dragleave", "drop"]) dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("is-drag"); });
  dz.addEventListener("drop", (e) => takeFile(e.dataTransfer.files && e.dataTransfer.files[0]));
  textarea.addEventListener("input", () => { local.text = textarea.value; refresh(); });

  analyze.addEventListener("click", async () => {
    setError("");
    analyze.disabled = true;
    analyze.replaceChildren("Starting…");
    const title = local.file ? local.file.name : "Pasted contract";
    const res = await api.postAnalyze(local.file ? { file: local.file } : { text: local.text });
    if (me !== visit) return;
    analyze.replaceChildren("Analyze contract");
    if (res.ok && res.body && res.body.doc_id) {
      startLive(res.body.doc_id, { title });
      go(`#/review/${encodeURIComponent(res.body.doc_id)}`);
      return;
    }
    if (res.body && api.isLiveOnly(res.body)) setError(res.body.message);
    else setError(api.errText(res.body, "The analysis couldn't start. Try again."));
    refresh();
  });

  const upload = h("section", { class: "card upload-card", "aria-labelledby": "upload-h" },
    h("header", { class: "card-head" }, h("h2", { id: "upload-h" }, "Your contract")),
    h("div", { class: "upload-body" }, dz, fileInput, paste, fileRow, err,
      h("div", { class: "upload-foot" }, analyze, liveNote)),
  );
  const preview = h("section", { class: "card preview-card", "aria-labelledby": "preview-h" },
    h("header", { class: "card-head" }, h("h2", { id: "preview-h" }, "Preview"), previewName),
    h("div", { class: "preview-area" }, sheet),
  );

  view.append(h("div", { class: "start" }, intro, samples, h("div", { class: "start-grid" }, upload, preview)));
  if (local.text) { textarea.value = local.text; paste.hidden = false; }
  refresh();
}

export function unmount() { visit++; }

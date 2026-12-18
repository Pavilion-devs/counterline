// Hash routes: #/start, #/review/<id>, #/compare/<id>, #/benchmark, #/how

const screens = {};
let current = null;

export function register(name, screen) { screens[name] = screen; }

export function parse() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  let param = null;
  if (parts[1]) {
    // a malformed escape shows the screen's own "not found" state instead of a blank page
    try { param = decodeURIComponent(parts[1]); } catch { param = parts[1]; }
  }
  return { name: screens[parts[0]] ? parts[0] : "start", param };
}

export function go(hash, replace = false) {
  if (replace) { history.replaceState(null, "", hash); render(); }
  else if (location.hash === hash) render();
  else location.hash = hash;
}

export function render() {
  const r = parse();
  const screen = screens[r.name] || screens.start;
  if (current && current.unmount) current.unmount();
  const view = document.getElementById("view");
  view.replaceChildren();
  current = screen;
  document.dispatchEvent(new CustomEvent("route", { detail: r }));
  screen.mount(view, r.param);
}

export function start() {
  window.addEventListener("hashchange", render);
  render();
}

// Hash routes: #/start, #/review/<id>, #/compare/<id>, #/benchmark, #/how

const screens = {};
let current = null;

export function register(name, screen) { screens[name] = screen; }

export function parse() {
  const parts = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  return { name: parts[0] || "start", param: parts[1] ? decodeURIComponent(parts[1]) : null };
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

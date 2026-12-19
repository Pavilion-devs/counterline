import { store } from "./state.js";
import { h, icon } from "./dom.js";

export function mount(view) {
  const product = (store.health && store.health.product) || "This tool";
  const step = (tint, ic, title, text) => h("div", { class: "flow-step" },
    h("span", { class: `tile-icon ${tint}` }, icon(ic, "duotone")), h("h3", null, title), h("p", null, text));

  view.append(h("div", { class: "page-wrap" },
    h("h1", null, "How it works"),
    h("p", { class: "lede" }, `${product} reads a contract the way a careful colleague would: it flags what to raise, shows you exactly where it is, and never presents a quote as real unless code found it in the contract.`),
    h("div", { class: "flow" },
      step("t-blue", "lightning", "Rune scans", "Fireworks Rune scores 18 checks on the whole contract at once, and points to the sections most likely to hold each one."),
      step("t-teal", "quotes", "GLM quotes", "For the checks worth a closer look, GLM finds the clause and quotes it word for word."),
      step("t-green", "seal-check", "Code verifies", "Every quote and every number is checked against the contract text in code. A quote that isn't there is never shown as real."),
      step("t-yellow", "scales", "You decide", "Confirmed risks, things to ask a lawyer about, and protections that are missing. Then draft counter-wording and test it."),
    ),
    h("section", { class: "card prose-card" },
      h("h2", null, "The three buckets"),
      h("ul", null,
        h("li", null, h("strong", null, "Confirmed: "), "Rune flags it and a quote verified in code backs it up."),
        h("li", null, h("strong", null, "Ask a lawyer: "), "the signals disagree or aren't strong enough. The reason is always shown."),
        h("li", null, h("strong", null, "Below review threshold: "), "Rune didn't score it high enough to review. That isn't a guarantee the clause is absent."),
      ),
    ),
    h("section", { class: "card prose-card" },
      h("h2", null, "Counter-wording and the fix loop"),
      h("p", null, "DeepSeek drafts replacement wording, a plain explanation and an email. You can edit the wording, then ask Rune to score the contract again with it in place. Rune scores how the wording reads, not its legal effect, so a better score is a signal, not a guarantee."),
    ),
    h("section", { class: "card prose-card" },
      h("h2", null, "Limits"),
      h("ul", null,
        h("li", null, "Not legal advice. It helps you prepare questions; a lawyer decides."),
        h("li", null, "Six freelancer checks aren't covered by the benchmark, and are tagged that way."),
        h("li", null, "Money figures use only numbers verified in the contract, in US dollars."),
        h("li", null, "Recorded samples are replays of real runs. Your own contract is analyzed live, which needs a Fireworks API key on the server."),
      ),
    ),
  ));
}
export function unmount() {}

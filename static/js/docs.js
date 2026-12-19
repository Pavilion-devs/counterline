// Copy buttons for the /docs page. The page reads fine without this file.
for (const pre of document.querySelectorAll(".code pre")) {
  const btn = document.createElement("button");
  btn.type = "button"; btn.className = "copy"; btn.textContent = "Copy";
  btn.setAttribute("aria-label", "Copy this code");
  btn.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(pre.textContent.trim()); btn.textContent = "Copied"; }
    catch {
      // no clipboard access: select the text so the keyboard shortcut works
      getSelection().selectAllChildren(pre); btn.textContent = "Selected";
    }
    setTimeout(() => { btn.textContent = "Copy"; }, 1600);
  });
  pre.parentElement.append(btn);
}

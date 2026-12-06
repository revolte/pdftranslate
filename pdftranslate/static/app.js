"use strict";
const box = document.getElementById("progress");
if (box) {
  const state = document.getElementById("state"), bar = box.querySelector("progress");
  const timer = setInterval(async () => {
    try {
      const r = await fetch(box.dataset.status);
      if (!r.ok || r.redirected) { clearInterval(timer); location.reload(); return; }
      const job = await r.json();
      if (job.status === "done" || job.status === "failed") { clearInterval(timer); location.reload(); return; }
      bar.value = job.progress;
      state.textContent = job.message || (job.status === "waiting" ? "Waiting for its turn" : `Translating: ${job.progress}%`);
    } catch (e) { state.textContent = "Connection lost; trying again."; }
  }, 2000);
}
for (const form of document.querySelectorAll("form[data-confirm]"))
  form.addEventListener("submit", e => { if (!confirm(form.dataset.confirm)) e.preventDefault(); });
const texts = document.getElementById("texts");
if (texts) {
  let changed = false;
  texts.addEventListener("input", () => { changed = true; });
  texts.addEventListener("submit", () => { changed = false; });
  addEventListener("beforeunload", e => { if (changed) e.preventDefault(); });
}

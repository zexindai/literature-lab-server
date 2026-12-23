// Loaded in <head> (no inline scripts, so the Content-Security-Policy can forbid them).
try { if (localStorage.getItem("litlab_theme") === "dark") document.documentElement.dataset.theme = "dark"; } catch {}

// Shows any script error on screen, so problems are visible instead of buttons silently doing nothing.
window.addEventListener("error", (e) => {
  const t = document.getElementById("toast"); if (!t) return;
  t.textContent = "Something went wrong in the page: " + (e.message || e) + " (please send a screenshot)";
  t.hidden = false; setTimeout(() => (t.hidden = true), 15000);
});

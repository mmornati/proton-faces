// Nocturne: apply a persisted theme override before first paint (falls back to the OS scheme).
// Loaded synchronously from <head> so there is no flash of the wrong theme.
(function () {
  try {
    var t = localStorage.getItem("pf.theme");
    if (t === "light" || t === "dark") document.documentElement.setAttribute("data-theme", t);
  } catch (e) {}
})();

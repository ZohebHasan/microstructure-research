// Theme bootstrap. Runs synchronously in <head> BEFORE any stylesheet
// is parsed so the first paint already uses the right palette (no
// flash of wrong theme). Reads localStorage.themeMode; defaults to
// 'dark' (the system's original look). Exposes window.toggleTheme()
// for the sun/moon button in header.html.
(function () {
  var KEY = 'themeMode';
  var stored = null;
  try { stored = localStorage.getItem(KEY); } catch (e) {}
  var mode = (stored === 'light' || stored === 'dark') ? stored : 'dark';
  document.documentElement.setAttribute('data-theme', mode);

  window.toggleTheme = function () {
    var current = document.documentElement.getAttribute('data-theme') || 'dark';
    var next = (current === 'light') ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', next);
    try { localStorage.setItem(KEY, next); } catch (e) {}
  };
})();

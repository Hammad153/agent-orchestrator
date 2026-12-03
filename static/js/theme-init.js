// Small dependency-free theme initializer — runs after DOM is ready.
(function () {
  var saved = null;
  try { saved = localStorage.getItem('orch-theme'); } catch (e) {}
  var theme = saved || (window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  document.documentElement.dataset.theme = theme;
})();
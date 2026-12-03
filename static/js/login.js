// Login page JavaScript — runs after DOM is ready.
(function () {
  var saved = null;
  try { saved = localStorage.getItem('orch-login-theme'); } catch (e) {}
  var theme = saved || (window.matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  document.documentElement.dataset.theme = theme;
  var form = document.querySelector('form');
  if (form) {
    form.addEventListener('submit', function () {
      localStorage.setItem('orch-login-theme', document.documentElement.dataset.theme || 'light');
    });
  }
})();
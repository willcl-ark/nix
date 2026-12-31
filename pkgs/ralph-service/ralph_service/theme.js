(()=>{
const themeToggle = document.querySelector('[data-theme-toggle]');
if (themeToggle) {
  function setTheme(theme) {
    document.documentElement.dataset.theme = theme;
    themeToggle.textContent = theme === 'dark' ? 'Light theme' : 'Dark theme';
  }
  let theme = 'dark';
  try { theme = localStorage.getItem('ralph-theme') === 'light' ? 'light' : 'dark'; } catch {}
  setTheme(theme);
  themeToggle.hidden = false;
  themeToggle.addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    setTheme(next);
    try { localStorage.setItem('ralph-theme', next); } catch {}
  });
}
})();

function reviewReference(query) {
  const match = /^(?:([a-z][a-z0-9_-]*)#|#)?([0-9]+)$/.exec(query);
  if (!match) return null;
  return {repo: match[1] === 'bitcoin' ? 'core' : match[1], number: match[2]};
}

try {
  const back = sessionStorage.getItem('ralph-reviews');
  if (back && back.startsWith('/stats/') && new URL(back, location.href).origin === location.origin) {
    for (const link of document.querySelectorAll('[data-back-reviews]')) link.href = back;
  }
} catch {}

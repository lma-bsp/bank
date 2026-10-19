// Dark is the default on every page; switching to light is remembered per browser. Loaded as a
// plain blocking script in <head> so the theme is set before first paint (no light flash).
// Pages put the switch in with window.bankTheme.button() or an element with data-theme-toggle.
(() => {
  const root = document.documentElement;
  const apply = (t) => { if (t === 'light') root.dataset.theme = 'light'; else delete root.dataset.theme; };
  try { apply(localStorage.getItem('theme')); } catch {}
  const isLight = () => root.dataset.theme === 'light';
  const toggle = () => {
    const t = isLight() ? 'dark' : 'light';
    apply(t);
    try { localStorage.setItem('theme', t); } catch {}
  };
  addEventListener('storage', (e) => { if (e.key === 'theme') apply(e.newValue); });

  const SVG = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"';
  const ICONS = SVG + ' class="ti-sun"><circle cx="8" cy="8" r="3"/><path d="M8 1v2M8 13v2M1 8h2M13 8h2M3 3l1.4 1.4M11.6 11.6L13 13M3 13l1.4-1.4M11.6 4.4L13 3"/></svg>'
    + SVG + ' class="ti-moon"><path d="M13 9.5A5.5 5.5 0 1 1 6.5 3a4.5 4.5 0 0 0 6.5 6.5z"/></svg>';
  function button() {
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'theme-toggle'; b.title = 'Switch light / dark'; b.setAttribute('aria-label', b.title);
    b.innerHTML = ICONS;
    b.addEventListener('click', toggle);
    return b;
  }
  window.bankTheme = { toggle, button, isLight };
  document.addEventListener('DOMContentLoaded', () => {
    for (const el of document.querySelectorAll('[data-theme-toggle]')) el.replaceChildren(button());
  });
})();

// v0.14.1: header dropdown menus. Click or Enter opens, Escape closes, arrow keys move inside a menu.
(function () {
  const groups = Array.from(document.querySelectorAll('header.nav .grp'));
  if (!groups.length) return;
  const close = keep => groups.forEach(g => { if (g !== keep) { g.classList.remove('open'); g.querySelector('button').setAttribute('aria-expanded', 'false'); } });
  groups.forEach(g => {
    const b = g.querySelector('button');
    b.addEventListener('click', e => {
      const open = !g.classList.contains('open');
      close(g); g.classList.toggle('open', open); b.setAttribute('aria-expanded', String(open));
      document.documentElement.style.setProperty('--menu-top', document.querySelector('header.nav').getBoundingClientRect().bottom + 'px');
      if (open && e.detail === 0) { const a = g.querySelector('.menu a'); if (a) a.focus(); }
    });
    g.querySelector('.menu').addEventListener('keydown', e => {
      const items = Array.from(g.querySelectorAll('.menu a')), i = items.indexOf(document.activeElement);
      if (e.key === 'ArrowDown') { items[(i + 1) % items.length].focus(); e.preventDefault(); }
      else if (e.key === 'ArrowUp') { items[(i - 1 + items.length) % items.length].focus(); e.preventDefault(); }
    });
  });
  document.addEventListener('click', e => { if (!e.target.closest('header.nav .grp')) close(); });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    const g = document.querySelector('header.nav .grp.open');
    if (g) { close(); g.querySelector('button').focus(); }
  });
})();

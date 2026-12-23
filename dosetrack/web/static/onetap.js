// v0.14: site switcher, and keyboard for one-tap alert reasons (j/k choose the alert, 1-9 pick the reason).
(function () {
  document.querySelectorAll('.sitesel select').forEach(s => s.addEventListener('change', () => s.form.submit()));
  const forms = Array.from(document.querySelectorAll('form.onetap'));
  if (!forms.length || document.body.dataset.keys === 'review') return;
  let i = 0;
  const show = () => forms.forEach((f, k) => f.classList.toggle('focus', k === i));
  forms.forEach((f, k) => f.addEventListener('mouseenter', () => { i = k; show(); }));
  show();
  document.addEventListener('keydown', e => {
    const t = e.target;
    if (e.ctrlKey || e.metaKey || e.altKey || (t && /INPUT|TEXTAREA|SELECT/.test(t.tagName))) return;
    if (e.key === 'j' || e.key === 'ArrowDown') { i = Math.min(i + 1, forms.length - 1); show(); forms[i].scrollIntoView({ block: 'nearest' }); e.preventDefault(); }
    else if (e.key === 'k' || e.key === 'ArrowUp') { i = Math.max(i - 1, 0); show(); forms[i].scrollIntoView({ block: 'nearest' }); e.preventDefault(); }
    else if (/^[1-9]$/.test(e.key)) {
      const b = forms[i].querySelectorAll('button.chip')[+e.key - 1];
      if (!b) return;
      if (b.value === 'other' && !forms[i].querySelector('input[name=reason_text]').value.trim()) { forms[i].querySelector('input[name=reason_text]').focus(); e.preventDefault(); return; }
      e.preventDefault(); b.click();
    }
  });
})();

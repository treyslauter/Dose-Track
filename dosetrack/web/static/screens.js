/* v0.16 dose screen template editor and review overlay. Boxes are stored as fractions of the image. */
(function () {
  'use strict';
  const img = document.getElementById('screen-img');
  const layer = document.getElementById('boxes');
  const FIELDS = JSON.parse((document.getElementById('field-spec') || {}).textContent || '{}');
  if (!img || !layer) return;
  const readonly = layer.hasAttribute('data-readonly');
  const input = document.getElementById('regions');
  const modSel = document.getElementById('modality');
  let regions = [];
  try {
    regions = JSON.parse(input ? input.value : (document.getElementById('tpl-regions') || {}).textContent || '[]') || [];
  } catch (e) { regions = []; }
  let sel = -1;
  let armed = null, armedUnit = null;  // the value the next drawn box is for (picked first)

  const mod = () => (modSel ? modSel.value : 'CT');
  const fieldsFor = (m) => Object.keys(FIELDS).filter((k) => FIELDS[k].mod === m)
    .sort((a, b) => (FIELDS[a].order || 0) - (FIELDS[b].order || 0));  // tojson sorts keys
  const clamp = (v) => Math.min(1, Math.max(0, v));
  function el(tag, attrs, text) {
    const e = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => e.setAttribute(k, v));
    if (text != null) e.textContent = text;
    return e;
  }
  function save() { if (input) input.value = JSON.stringify(regions); }

  function drawBoxes(results) {
    layer.replaceChildren();
    regions.forEach((r, i) => {
      const f = FIELDS[r.field] || { label: r.field, kind: 'value' };
      const b = el('div', { class: 'sbox' + (f.kind === 'column' ? ' col' : '') + (i === sel ? ' sel' : '') });
      const res = results && results.find((x) => x.field === r.field);
      if (res && !res.ok) b.classList.add('bad');
      b.style.left = (r.x * 100) + '%'; b.style.top = (r.y * 100) + '%';
      b.style.width = (r.w * 100) + '%'; b.style.height = (r.h * 100) + '%';
      b.appendChild(el('span', { class: 'tag' }, (i + 1) + ' ' + f.label + (r.unit ? ' [' + r.unit + ']' : '')));
      if (!readonly) {
        const g = el('span', { class: 'grip', title: 'Drag to resize' });
        b.appendChild(g);
        b.addEventListener('pointerdown', (ev) => startMove(ev, i, ev.target === g));
      } else {
        b.style.cursor = 'default';
      }
      layer.appendChild(b);
    });
  }

  function list() {
    const box = document.getElementById('region-list');
    if (!box) return;
    box.replaceChildren();
    const opts = fieldsFor(mod());
    regions.forEach((r, i) => {
      const row = el('div', { class: 'region-row' + (i === sel ? ' sel' : '') });
      const left = el('div');
      const fs = el('select', { 'aria-label': 'Value in box ' + (i + 1) });
      opts.forEach((k) => { const o = el('option', { value: k }, FIELDS[k].label); if (k === r.field) o.selected = true; fs.appendChild(o); });
      if (!opts.includes(r.field)) { r.field = opts[0]; }
      const us = el('select', { 'aria-label': 'Unit shown on screen for box ' + (i + 1) });
      function fillUnits() {
        us.replaceChildren();
        (FIELDS[r.field].units || []).forEach((u) => { const o = el('option', { value: u }, u || '(no unit)'); if (u === r.unit) o.selected = true; us.appendChild(o); });
        if (!(FIELDS[r.field].units || []).includes(r.unit)) r.unit = (FIELDS[r.field].units || [''])[0];
        r.kind = FIELDS[r.field].kind;
      }
      fillUnits();
      fs.addEventListener('change', () => { r.field = fs.value; fillUnits(); save(); drawBoxes(); need(); });
      us.addEventListener('change', () => { r.unit = us.value; save(); drawBoxes(); });
      left.append(el('strong', {}, (i + 1) + '. '), fs, document.createTextNode(' '), us);
      const del = el('button', { type: 'button', class: 'link-btn secondary small' }, 'remove');
      del.addEventListener('click', () => { regions.splice(i, 1); sel = -1; save(); render(); });
      row.append(left, del);
      row.addEventListener('click', (e) => { if (e.target.tagName !== 'SELECT' && e.target !== del) { sel = i; render(); } });
      box.appendChild(row);
    });
    if (!regions.length) box.appendChild(el('p', { class: 'muted' }, 'No boxes yet: drag on the picture to draw one.'));
  }

  function need() {
    const n = document.getElementById('need');
    if (!n) return;
    const have = new Set(regions.map((r) => r.field));
    const req = mod() === 'CT' ? [['dlp_total', 'dlp']] : [['kap_total', 'kar_total']];
    const miss = req.filter((alts) => !alts.some((a) => have.has(a))).map((alts) => alts.map((a) => FIELDS[a].label).join(' or '));
    n.textContent = miss.length ? 'Still needed: ' + miss.join('; ') + '.' : 'All needed values have a box.';
  }

  const REQ = { CT: ['dlp_total', 'dlp'], XA: ['kap_total', 'kar_total'] };
  function nextField() {
    const opts = fieldsFor(mod());
    const have = new Set(regions.map((r) => r.field));
    return opts.find((k) => !have.has(k)) || opts[0];
  }
  function arm(f, unit) {
    armed = f;
    const units = FIELDS[f].units || [''];
    armedUnit = unit && units.includes(unit) ? unit : (regions.find((r) => r.field === f) || {}).unit || units[0];
  }
  function picker() {
    const box = document.getElementById('field-pick');
    if (!box) return;
    const opts = fieldsFor(mod());
    if (!armed || !opts.includes(armed)) arm(nextField());
    box.replaceChildren();
    const group = (k) => k.startsWith('run_') ? 'Run table (one number per row, for the skin dose map)'
      : /_(a|b)$/.test(k) ? 'Biplane (one box per plane)' : (FIELDS[k].kind === 'column' ? 'Series table (one number per row)' : 'Totals');
    let lastGroup = null;
    opts.forEach((k) => {
      if (mod() === 'XA' && group(k) !== lastGroup) {
        lastGroup = group(k);
        box.appendChild(el('div', { class: 'small muted', style: 'margin-top:6px' }, lastGroup));
      }
      const has = regions.some((r) => r.field === k);
      const b = el('button', { type: 'button', role: 'radio', 'aria-checked': String(k === armed) });
      const tag = el('span', { class: 'tagline' + (has ? ' done' : '') },
        has ? '✓ boxed' : ((REQ[mod()] || []).includes(k) ? 'needed (or the other total)' : FIELDS[k].kind === 'column' ? 'column' : 'optional'));
      b.append(el('span', {}, FIELDS[k].label), tag);
      b.addEventListener('click', () => { arm(k); render(); });
      box.appendChild(b);
    });
    const us = document.getElementById('unit-pick');
    if (us) {
      us.replaceChildren();
      (FIELDS[armed].units || []).forEach((u) => { const o = el('option', { value: u }, u || '(no unit)'); if (u === armedUnit) o.selected = true; us.appendChild(o); });
      us.onchange = () => {
        armedUnit = us.value;
        const r = regions.find((x) => x.field === armed);
        if (r) { r.unit = armedUnit; save(); }
        render();
      };
      document.getElementById('unit-pick-wrap').hidden = (FIELDS[armed].units || []).length < 2;
    }
    const a = document.getElementById('arming');
    if (a) {
      const has = regions.some((r) => r.field === armed);
      a.textContent = (has ? 'Redraw the box for ' : 'Now drag a box around: ') + FIELDS[armed].label +
        (armedUnit ? ' (' + armedUnit + ' on screen)' : '') + (has ? '. Dragging replaces the current box.' : '');
    }
  }

  function render(results) { drawBoxes(results); list(); need(); picker(); }

  // drawing, moving, resizing
  function rel(ev) {
    const r = img.getBoundingClientRect();
    return [clamp((ev.clientX - r.left) / r.width), clamp((ev.clientY - r.top) / r.height)];
  }
  function startMove(ev, i, resize) {
    ev.preventDefault(); ev.stopPropagation();
    sel = i;
    const [x0, y0] = rel(ev);
    const o = Object.assign({}, regions[i]);
    function mv(e) {
      const [x, y] = rel(e);
      const r = regions[i];
      if (resize) { r.w = Math.max(0.005, clamp(o.w + x - x0)); r.h = Math.max(0.005, clamp(o.h + y - y0)); }
      else { r.x = clamp(Math.min(1 - o.w, o.x + x - x0)); r.y = clamp(Math.min(1 - o.h, o.y + y - y0)); }
      drawBoxes();
    }
    function up() { window.removeEventListener('pointermove', mv); window.removeEventListener('pointerup', up); save(); render(); }
    window.addEventListener('pointermove', mv); window.addEventListener('pointerup', up);
  }
  if (!readonly) {
    img.addEventListener('pointerdown', (ev) => {
      ev.preventDefault();
      const [x0, y0] = rel(ev);
      if (!armed || !fieldsFor(mod()).includes(armed)) arm(nextField());
      const f = armed;
      const old = regions.findIndex((x) => x.field === f);
      const prev = old >= 0 ? regions.splice(old, 1)[0] : null;
      const r = { field: f, kind: FIELDS[f].kind, unit: armedUnit, x: x0, y: y0, w: 0, h: 0 };
      regions.push(r); sel = regions.length - 1;
      function mv(e) {
        const [x, y] = rel(e);
        r.x = Math.min(x0, x); r.y = Math.min(y0, y); r.w = Math.abs(x - x0); r.h = Math.abs(y - y0);
        drawBoxes();
      }
      function up() {
        window.removeEventListener('pointermove', mv); window.removeEventListener('pointerup', up);
        if (r.w < 0.005 || r.h < 0.005) {
          regions.pop(); sel = -1;
          if (prev) regions.splice(old, 0, prev);  // a click without a drag keeps the old box
        } else {
          arm(nextField());  // move on to the next value without a box
        }
        save(); render();
      }
      window.addEventListener('pointermove', mv); window.addEventListener('pointerup', up);
    });
    document.addEventListener('keydown', (e) => {
      if ((e.key === 'Delete' || e.key === 'Backspace') && sel >= 0 && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) {
        regions.splice(sel, 1); sel = -1; save(); render(); e.preventDefault();
      }
    });
    if (modSel) modSel.addEventListener('change', () => { armed = null; render(); });
  }

  // test read
  const testBtn = document.getElementById('test-btn');
  if (testBtn) {
    testBtn.addEventListener('click', async () => {
      const out = document.getElementById('test-out');
      const form = document.getElementById('tpl-form');
      out.replaceChildren(el('p', { class: 'muted' }, 'Reading…'));
      save();
      const fd = new FormData(form);
      const url = form.action.replace(/\/template$/, '/test');
      try {
        const resp = await fetch(url, { method: 'POST', body: fd, credentials: 'same-origin' });
        const data = await resp.json();
        out.replaceChildren();
        if (data.error) { out.appendChild(el('p', { class: 'sev-text-warning' }, data.error)); return; }
        (data.readings || []).forEach((r) => {
          const row = el('div', { class: 'test-row' });
          const im = el('img', { alt: 'What the OCR sees for ' + r.label }); im.src = r.crop;
          const t = el('div');
          t.append(el('strong', {}, r.label), el('br'),
            document.createTextNode('Read: ' + (r.text || '—').replace(/\n/g, ' | ')), el('br'),
            document.createTextNode('Stored: ' + (r.values || []).join(', ') + ' ' + r.store + (r.conf != null ? ' (conf ' + Math.round(r.conf) + ')' : '')));
          if (r.msg) { t.append(el('br'), el('span', { class: 'sev-text-warning' }, r.msg)); }
          row.append(im, t); out.appendChild(row);
        });
        const p = data.problems || [];
        out.appendChild(el('p', { class: p.length ? 'sev-text-warning' : '' }, p.length ? 'Would go to review: ' + p.join('; ') : 'All values read cleanly.'));
        render(data.readings);
      } catch (e) {
        out.replaceChildren(el('p', { class: 'sev-text-warning' }, 'Test read failed: ' + e));
      }
    });
  }
  let initial;
  try { initial = JSON.parse((document.getElementById('screen-readings') || {}).textContent || 'null') || undefined; } catch (e) { initial = undefined; }
  if (img.complete) render(initial); else img.addEventListener('load', () => render(initial));
})();

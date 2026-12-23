// Scan range panel: each CT series as a band on the patient's topogram or on the phantom (see phantom.py).
(function () {
  const sj = JSON.parse(document.getElementById('sr-data').textContent);
  const editable = document.currentScript.dataset.editable === 'true';
  const svg = document.getElementById('sr-svg');
  const $ = id => document.getElementById(id);
  const NS = 'http://www.w3.org/2000/svg';
  const pics = {};
  sj.pictures.forEach(p => { pics[p.view] = p; });
  const colors = ['var(--series-1)', 'var(--series-2)', 'var(--series-3)', 'var(--series-4)', 'var(--series-5)', 'var(--series-6)'];
  const ORGAN_COLOR = { brain: '#c9a0dc', eye_lens: '#7fd6ff', thyroid: '#ffd24d', lung: '#6fc3ff', breast: '#ff9ecb', heart: '#ff6b6b',
    liver: '#e08a4f', stomach: '#8fe07a', kidneys: '#ffb84d', colon: '#c8b06a', bladder: '#f7f06d', prostate: '#5fe0c8',
    uterus: '#ff8fd0', ovaries: '#5fe0c8', testes: '#a5b8ff' };

  // geometry: one scale for both directions, so the body keeps its proportions
  const L = 52, T = 10, W = 340, H = 620;
  const maxEnd = Math.max(...sj.series.map(r => r.end || 0), 40);
  const ymax = Math.min(sj.body_cm + 3, Math.max(maxEnd + 12, 60));
  const px = H / ymax, cx = L + W / 2;
  const Y = cm => T + cm * px, CM = y => (y - T) / px, X = cm => cx + cm * px;

  function make(parent, tag, attrs, text) {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (text != null) e.textContent = text;
    parent.appendChild(e);
    return e;
  }
  const el = (tag, attrs, text) => make(svg, tag, attrs, text);
  const axis = { 'font-size': 10, fill: 'var(--text-2, #5f6368)' };

  const defs = el('defs', {});
  make(make(defs, 'clipPath', { id: 'sr-clip' }), 'rect', { x: L, y: T, width: W, height: H, rx: 4 });
  el('rect', { x: L, y: T, width: W, height: H, rx: 4, fill: '#000' });
  const back = el('g', { 'clip-path': 'url(#sr-clip)' });
  const organLayer = el('g', { 'clip-path': 'url(#sr-clip)', 'pointer-events': 'none' });

  // axes: y = distance below the top of the head, x = position across the body
  for (let c = 0; c <= ymax; c += 10) {
    el('line', { x1: L - 4, x2: L, y1: Y(c), y2: Y(c), stroke: 'var(--text-2, #5f6368)', 'stroke-width': 0.8 });
    el('line', { x1: L, x2: L + W, y1: Y(c), y2: Y(c), stroke: '#fff', 'stroke-opacity': 0.13, 'stroke-width': 0.6 });
    el('text', Object.assign({ x: L - 7, y: Y(c) + 3, 'text-anchor': 'end' }, axis), c);
  }
  el('text', Object.assign({ x: 12, y: T + H / 2, 'text-anchor': 'middle', transform: `rotate(-90 12 ${T + H / 2})` }, axis),
     'Distance below vertex (cm)');
  const ay = T + H, half = W / 2 / px, step = half > 12 ? 10 : 5;
  for (let c = -Math.floor(half / step) * step; c <= half; c += step) {
    el('line', { x1: X(c), x2: X(c), y1: ay, y2: ay + 4, stroke: 'var(--text-2, #5f6368)', 'stroke-width': 0.8 });
    el('text', Object.assign({ x: X(c), y: ay + 15, 'text-anchor': 'middle' }, axis), c);
  }
  const xTitle = el('text', Object.assign({ x: cx, y: ay + 31, 'text-anchor': 'middle' }, axis));

  // organs of the dose model, in lanes to the right
  const lanes = [[], [], [], []];
  sj.organs.forEach(o => {
    if (o[2] > ymax) return;
    let lane = lanes.findIndex(l => l.every(([a, b]) => o[3] + 1.5 < a || o[2] > b + 1.5));
    if (lane < 0) lane = 3;
    lanes[lane].push([o[2], o[3]]);
    const x = L + W + 14 + lane * 58, y2 = Math.min(o[3], ymax);
    const g = el('g', {});
    make(g, 'title', {}, `${o[1]}: ${o[2].toFixed(1)}–${o[3].toFixed(1)} cm in the dose model`);
    make(g, 'rect', { x: x, y: Y(o[2]), width: 6, height: Math.max(2, (y2 - o[2]) * px), rx: 2, fill: ORGAN_COLOR[o[0]] || '#8a94a6',
                      stroke: 'var(--muted, #8a94a6)', 'stroke-width': 0.5 });
    make(g, 'text', { x: x + 9, y: Y((o[2] + y2) / 2) + 3, 'font-size': 10, fill: 'var(--text, #1c2430)' }, o[1].replace('Urinary b', 'B'));
    g.addEventListener('pointerenter', () => highlight(o[0]));
    g.addEventListener('pointerleave', () => highlight(null));
  });

  // picture behind the bands
  const state = { src: sj.pictures.length ? 'topogram' : 'phantom', view: pics.frontal || !pics.lateral ? 'frontal' : 'lateral', organs: false };
  const wide = Math.sqrt(sj.hs);  // width follows height less than proportionally
  function image(parent, href, x, y, w, h, extra) {
    return make(parent, 'image', Object.assign({ href: href, x: x, y: y, width: w, height: h, preserveAspectRatio: 'none' }, extra || {}));
  }
  function phantomAt(parent, extra) {
    const p = sj.phantom[state.view];
    image(parent, p.url, X(p.left * wide), Y(0), p.width * wide * px, p.length * sj.hs * px, extra);
  }
  function drawPicture() {
    back.replaceChildren();
    const t = state.src === 'topogram' ? pics[state.view] : null;
    if (t) {
      // the parts of the body outside the topogram: a faint phantom, so it is clear where the patient continues
      [[0, t.top], [t.bottom, ymax]].forEach(([a, b], i) => {
        if (b - a < 0.5) return;
        make(make(defs, 'clipPath', { id: 'sr-out' + i + state.view }), 'rect', { x: L, y: Y(a), width: W, height: (b - a) * px });
        phantomAt(make(back, 'g', { 'clip-path': `url(#sr-out${i}${state.view})` }), { opacity: 0.28 });
      });
      image(back, t.url, X(t.left), Y(t.top), t.width * px, (t.bottom - t.top) * px);
    } else {
      phantomAt(back);
    }
    organLayer.replaceChildren();
    const ph = sj.phantom[state.view];
    for (const k in ph.organs) {
      const p = make(organLayer, 'path', { d: ph.organs[k], transform: `translate(${cx} ${T}) scale(${px * wide} ${px * sj.hs})`,
        fill: ORGAN_COLOR[k] || '#8a94a6', stroke: ORGAN_COLOR[k] || '#8a94a6', 'stroke-width': 1.2, 'vector-effect': 'non-scaling-stroke' });
      p.dataset.organ = k;
    }
    highlight(null);
    xTitle.textContent = state.view === 'frontal' ? 'Lateral position from midline (cm), patient right on the left' : 'Front to back (cm), front on the left';
    document.querySelectorAll('#sr-src button').forEach(b => {
      b.classList.toggle('sel', b.dataset.v === state.src);
      if (b.dataset.v === 'topogram') { b.disabled = !pics[state.view]; b.title = b.disabled ? 'No topogram of this view is kept for this exam' : ''; }
      b.setAttribute('aria-pressed', b.dataset.v === state.src);
    });
    document.querySelectorAll('#sr-view button').forEach(b => {
      b.classList.toggle('sel', b.dataset.v === state.view); b.setAttribute('aria-pressed', b.dataset.v === state.view);
    });
    $('sr-caption').textContent = t
      ? "This patient's own topogram, placed by its scan positions" + (sj.landmark ? '.' : ' relative to the series; the top of the head was not found, so the cm values are approximate.')
        + (t.top > 1 || t.bottom < ymax - 1 ? ' The faint parts above and below are the phantom.' : '')
        + (state.organs ? ' Organ shapes come from the phantom and are approximate.' : '')
      : 'Phantom scaled to ' + Math.round(sj.body_cm) + ' cm, not this patient' + (sj.pictures.length ? '.' : '; no topogram is kept for this exam.')
        + (sj.hs < 0.85 ? ' Adult anatomy scaled down: a child’s head is larger in proportion.' : '');
  }
  function highlight(key) {
    organLayer.querySelectorAll('path').forEach(p => {
      const on = key ? p.dataset.organ === key : state.organs;
      p.setAttribute('visibility', on ? 'visible' : 'hidden');
      p.setAttribute('fill-opacity', key ? 0.5 : 0.28);
      p.setAttribute('stroke-opacity', 0.9);
    });
  }
  $('sr-src').addEventListener('click', e => { const v = e.target.dataset.v; if (v && !e.target.disabled) { state.src = v; state.want = v; drawPicture(); } });
  $('sr-view').addEventListener('click', e => {
    const v = e.target.dataset.v; if (!v) return;
    state.view = v;
    state.src = (state.want || 'topogram') === 'topogram' && pics[v] ? 'topogram' : 'phantom';
    drawPicture();
  });
  $('sr-organs').addEventListener('change', e => { state.organs = e.target.checked; drawPicture(); });
  drawPicture();

  // series bands; the longest is drawn first so shorter ones stay on top and can be grabbed
  const bands = el('g', {});
  const len = r => Math.abs((r.end || 0) - (r.start || 0));
  sj.series.map((r, i) => [r, i]).sort((a, b) => len(b[0]) - len(a[0])).forEach(([r, i]) => {
    const sIn = $('sr-s-' + i), eIn = $('sr-e-' + i), col = colors[i % colors.length];
    const sw = document.querySelector('.sr-swatch[data-i="' + i + '"]');
    if (sw) sw.style.cssText = 'display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;background:' + col;
    const g = make(bands, 'g', {}), inset = 6 + (i % 5) * 7, x0 = L + inset, w = W - 2 * inset;
    const band = make(g, 'rect', { x: x0, width: w, fill: col, 'fill-opacity': r.monitoring ? 0.08 : 0.07, stroke: col, 'stroke-width': 1.8 });
    if (r.monitoring) band.setAttribute('stroke-dasharray', '5 3');
    const halo = { 'font-size': 11, fill: '#fff', stroke: '#000', 'stroke-width': 3, 'paint-order': 'stroke', 'pointer-events': 'none' };
    const label = make(g, 'text', Object.assign({ x: x0 + 5 }, halo), r.label.slice(0, 34));
    const top = make(g, 'text', Object.assign({ x: x0 + w - 5, 'text-anchor': 'end' }, halo));
    const bot = make(g, 'text', Object.assign({ x: x0 + w - 5, 'text-anchor': 'end' }, halo));
    const grips = editable ? [0, 1].map(() => make(g, 'rect', { x: x0 + w / 2 - 14, width: 28, height: 6, rx: 3, fill: '#fff', stroke: col, 'stroke-width': 1.5, 'pointer-events': 'none' })) : [];
    function draw() {
      const a = parseFloat(sIn.value), b = parseFloat(eIn.value);
      if (isNaN(a) || isNaN(b)) return;
      const lo = Math.min(a, b), hi = Math.max(a, b), h = Math.max(2, (hi - lo) * px), thin = h < 34;
      band.setAttribute('y', Y(lo)); band.setAttribute('height', h);
      label.setAttribute('y', thin ? Y(lo) - 4 : Y(lo) + 14);
      top.setAttribute('y', thin ? Y(lo) - 4 : Y(lo) + 14); top.textContent = thin ? lo.toFixed(1) + '–' + hi.toFixed(1) + ' cm' : lo.toFixed(1) + ' cm';
      bot.setAttribute('y', Y(hi) - 5); bot.textContent = thin ? '' : hi.toFixed(1) + ' cm';
      grips.forEach((k, n) => { k.setAttribute('y', Y(n ? hi : lo) - 3); k.setAttribute('visibility', h < 14 ? 'hidden' : 'visible'); });
    }
    draw();
    sIn.addEventListener('input', draw); eIn.addEventListener('input', draw);
    if (!editable) return;
    // wider invisible area to grab, so edges and thin bands are easy to hit
    const hit = make(g, 'rect', { x: x0, width: w, fill: 'transparent' });
    const place = () => { const y = +band.getAttribute('y'), h = +band.getAttribute('height'); hit.setAttribute('y', y - 6); hit.setAttribute('height', h + 12); };
    place();
    sIn.addEventListener('input', place); eIn.addEventListener('input', place);
    let mode = null, y0 = 0, a0 = 0, b0 = 0;
    const at = ev => { const p = svg.createSVGPoint(); p.x = ev.clientX; p.y = ev.clientY; return p.matrixTransform(svg.getScreenCTM().inverse()).y; };
    const zone = y => {
      const yt = Y(Math.min(+sIn.value, +eIn.value)), yb = Y(Math.max(+sIn.value, +eIn.value));
      const e = Math.min(8, Math.max(2, (yb - yt) / 4));  // thin bands keep a middle to move them by
      return y < yt + e ? (yb - yt < 10 ? 'move' : 'top') : (y > yb - e ? (yb - yt < 10 ? 'move' : 'bottom') : 'move');
    };
    hit.addEventListener('pointerdown', ev => {
      y0 = at(ev); a0 = Math.min(+sIn.value, +eIn.value); b0 = Math.max(+sIn.value, +eIn.value);
      mode = zone(y0); hit.setPointerCapture(ev.pointerId);
    });
    hit.addEventListener('pointermove', ev => {
      const y = at(ev);
      if (!mode) { hit.style.cursor = zone(y) === 'move' ? 'grab' : 'ns-resize'; return; }
      const d = Math.round((CM(y) - CM(y0)) * 2) / 2;
      let a = a0, b = b0;
      if (mode === 'move') { a = Math.max(0, a0 + d); b = a + (b0 - a0); }
      else if (mode === 'top') a = Math.min(b0 - 1, Math.max(0, a0 + d));
      else b = Math.max(a0 + 1, b0 + d);
      sIn.value = a.toFixed(1); eIn.value = b.toFixed(1); draw(); place();
    });
    const stop = () => { mode = null; };
    hit.addEventListener('pointerup', stop); hit.addEventListener('pointercancel', stop);
  });
})();

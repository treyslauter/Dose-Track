// Customisable dashboard (v0.11): draws the widget charts and runs the "Customize" editor.
// Values from the server are inserted with textContent only.
(function () {
  'use strict';
  const $ = (s, r) => (r || document).querySelector(s);
  const $$ = (s, r) => Array.from((r || document).querySelectorAll(s));
  const el = (tag, attrs, kids) => {
    const e = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (k === 'text') e.textContent = v; else if (k === 'class') e.className = v;
      else if (v !== false && v != null) e.setAttribute(k, v === true ? '' : v);
    });
    (kids || []).forEach(k => k && e.appendChild(typeof k === 'string' ? document.createTextNode(k) : k));
    return e;
  };

  // ---------------------------------------------------------------- small page behaviours
  $$('select.autosubmit').forEach(s => s.addEventListener('change', () => s.form.submit()));
  $$('button[data-confirm]').forEach(b => b.addEventListener('click', e => { if (!confirm(b.dataset.confirm)) e.preventDefault(); }));

  // ---------------------------------------------------------------- charts
  function palette() {
    const c = window.dtColors ? dtColors() : { s1: '#0085c5', s2: '#f47230', s3: '#00b894' };
    return [c.s1, c.s2, c.s3, '#8e6bd9', '#d94f8a', '#5d8a1e', '#b8860b', '#2a9d8f'];
  }
  const vlines = {
    id: 'vlines',
    afterDatasetsDraw(chart, args, opts) {
      const { ctx, chartArea: a, scales: { x } } = chart;
      (opts.lines || []).forEach(l => {
        if (l.at == null) return;
        const px = x.getPixelForValue(l.at);
        if (!(px >= a.left && px <= a.right)) return;
        ctx.save(); ctx.strokeStyle = l.color; ctx.setLineDash(l.dash || []); ctx.lineWidth = 1.5;
        ctx.beginPath(); ctx.moveTo(px, a.top); ctx.lineTo(px, a.bottom); ctx.stroke();
        ctx.fillStyle = l.color; ctx.font = '11px system-ui, sans-serif'; ctx.fillText(l.label, Math.min(px + 4, a.right - 60), a.top + 12);
        ctx.restore();
      });
    },
  };
  // ---------------------------------------------------------------- click-through (v0.12)
  const DASH = ($('#dash-grid') || { dataset: {} }).dataset.dash || '';
  const isoAdd = (iso, n) => { const d = new Date(iso + 'T12:00:00'); d.setDate(d.getDate() + n); return [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'), String(d.getDate()).padStart(2, '0')].join('-'); };
  function drillHref(params) {
    const q = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => { if (v === '' || v == null || (Array.isArray(v) && !v.length)) return; q.set(k, Array.isArray(v) ? v.join(',') : typeof v === 'object' ? JSON.stringify(v) : v); });
    if (DASH) q.set('d', DASH);
    return '/dashboards/drill?' + q.toString();
  }
  const fmtN = v => v == null ? '–' : Math.abs(v) >= 1000 ? Math.round(v).toLocaleString() : (+(+v).toPrecision(3)).toString();
  const go = p => { location.href = drillHref(p); };
  const titleOf = cv => { const sec = cv.closest('.widget'); return sec ? $('h2', sec).textContent.trim() : ''; };

  function draw(canvas) {
    const data = JSON.parse($('#d-' + canvas.id.slice(2)).textContent);
    const P = palette(), c = window.dtColors ? dtColors() : {};
    const t = canvas.dataset.type;
    if (t === 'trend') {
      const ds = [];
      const single = data.series.length === 1;
      data.series.forEach((s, i) => {
        const col = P[i % P.length];
        if (single && s.p25.some(v => v != null)) {
          ds.push({ label: '25th', data: s.p25, borderWidth: 0, pointRadius: 0, spanGaps: true, fill: false });
          ds.push({ label: '25th–75th', data: s.p75, borderWidth: 0, pointRadius: 0, spanGaps: true, fill: '-1', backgroundColor: col + '22' });
        }
        ds.push({ label: single ? 'Median' : s.label, data: s.median, n: s.n, dev: s.dev, borderColor: col, backgroundColor: col, borderWidth: 2, pointRadius: 2, pointHoverRadius: 5, spanGaps: true, tension: .2 });
      });
      if (data.drl) ds.push({ label: 'DRL', data: data.labels.map(() => data.drl), borderColor: c.critical || '#dc3c3d', borderDash: [5, 4], borderWidth: 1.5, pointRadius: 0 });
      const D = data.drill || {};
      dtChart(canvas.id, { type: 'line', data: { labels: data.labels, datasets: ds }, options: {
        onClick: (e, els, chart) => {
          if (!els.length || !D.start) return;
          const near = chart.getElementsAtEventForMode(e.native || e, 'nearest', { intersect: false }, true).filter(x => ds[x.datasetIndex].n);
          const i = els[0].index, hit = near[0] || els.find(x => ds[x.datasetIndex].n) || els[0], d0 = ds[hit.datasetIndex];
          go({ date_from: isoAdd(D.start, 7 * i), date_to: isoAdd(D.start, 7 * i + 7), modality: D.modality, protocol: D.protocol,
            devices: d0.dev ? [d0.dev] : D.devices, title: titleOf(canvas), what: `Week starting ${isoAdd(D.start, 7 * i)}` + (d0.dev ? ` · ${d0.label}` : '') });
        },
        plugins: { legend: { labels: { filter: it => it.text !== '25th' } },
          tooltip: { callbacks: { afterLabel: c => c.dataset.n && c.dataset.n[c.dataIndex] ? `  n = ${c.dataset.n[c.dataIndex]} ${c.dataset.n[c.dataIndex] === 1 ? 'study' : 'studies'}` : '', footer: () => single ? 'Click to list these studies' : 'Click a line to list its studies' } } },
        scales: { x: { title: { display: true, text: 'Week starting (date)' } }, y: { beginAtZero: true, title: { display: true, text: `Weekly median ${data.metric} (${data.unit})` } } } } });
    } else if (t === 'volume') {
      const ds = data.series.map((s, i) => Object.assign({ label: { CT: 'CT', XA: 'Fluoro / IR', DX: 'Radiography' }[s.label] || s.label, data: s.data, key: s.key, stack: 's' }, dtBar(P[i % P.length])));
      const D = data.drill || {};
      dtChart(canvas.id, { type: 'bar', data: { labels: data.labels, datasets: ds }, options: {
        interaction: { mode: 'nearest', intersect: true },
        onClick: (e, els) => {
          if (!els.length || !D.start) return;
          const i = els[0].index, d0 = ds[els[0].datasetIndex], byDev = data.split === 'device';
          go({ date_from: isoAdd(D.start, 7 * i), date_to: isoAdd(D.start, 7 * i + 7), modality: byDev ? D.modality : d0.key, devices: byDev ? [d0.key] : D.devices,
            title: titleOf(canvas), what: `Week starting ${isoAdd(D.start, 7 * i)} · ${d0.label}` });
        },
        plugins: { tooltip: { callbacks: { footer: () => 'Click to list these studies' } } },
        scales: { x: { stacked: true, grid: { display: false }, title: { display: true, text: 'Week starting (date)' } }, y: { stacked: true, beginAtZero: true, title: { display: true, text: 'Studies per week (count)' } } } } });
    } else if (t === 'distribution') {
      const idx = v => v == null ? null : (v - data.lo) / data.step - 0.5;
      const D = data.drill || {}, edge = i => data.lo + data.step * i;
      dtChart(canvas.id, { type: 'bar', plugins: [vlines], data: { labels: data.labels, datasets: [Object.assign({ label: 'Studies', data: data.counts }, dtBar(P[0]))] },
        options: {
          onClick: (e, els) => {
            if (!els.length || !D.field) return;
            const i = els[0].index;
            go({ field: D.field, lo: edge(i), hi: edge(i + 1), hi_incl: i === data.counts.length - 1 ? 1 : '', modality: D.modality, protocol: D.protocol, devices: D.devices, days: D.days,
              title: titleOf(canvas), what: `${data.metric} ${fmtN(edge(i))}–${fmtN(edge(i + 1))} ${data.unit}` });
          },
          plugins: { legend: { display: false },
          tooltip: { callbacks: { title: it => `${fmtN(edge(it[0].dataIndex))} – ${fmtN(edge(it[0].dataIndex + 1))} ${data.unit}`, footer: () => 'Click to list these studies' } }, vlines: { lines: [
          { at: idx(data.median), label: 'median', color: c.text2 || '#5f6368', dash: [3, 3] },
          { at: idx(data.p75), label: '75th', color: P[1] },
          { at: idx(data.drl), label: 'DRL', color: c.critical || '#dc3c3d', dash: [6, 4] }] } },
          scales: { x: { title: { display: true, text: `${data.metric} (${data.unit})` } }, y: { title: { display: true, text: 'Number of studies (count)' } } } } });
    } else if (t === 'scatter') {
      dtChart(canvas.id, { type: 'scatter', data: { datasets: [{ label: data.metric, data: data.points, backgroundColor: P[0] + 'aa', pointRadius: 3, pointHoverRadius: 6 }] },
        options: { interaction: { mode: 'nearest', intersect: true }, plugins: { legend: { display: false }, tooltip: { callbacks: { footer: () => 'Click to open the study' } } },
          onClick: (e, els) => { if (els.length) location.href = '/studies/' + data.points[els[0].index].id; },
          scales: { x: { type: 'linear', beginAtZero: false, title: { display: true, text: 'Effective diameter (cm)' }, grid: { display: false } },
            y: { title: { display: true, text: `${data.metric} (${data.unit})` } } } } });
    }
  }
  $$('canvas[data-type]').forEach(cv => { try { draw(cv); } catch (e) { console.error(e); } });

  // ---------------------------------------------------------------- custom (build-your-own) charts, v0.12
  const unitIn = t => { const m = /\(([^()]*)\)(?:\s*·.*)?\s*$/.exec(t || ''); return m && m[1] !== 'count' ? ' ' + m[1] : ''; };
  const hline = {
    id: 'hline',
    afterDatasetsDraw(chart, args, o) {
      if (!o || o.at == null) return;
      const { ctx, chartArea: a, scales: { y } } = chart, py = y.getPixelForValue(o.at);
      if (!(py >= a.top && py <= a.bottom)) return;
      const col = (window.dtColors && dtColors().critical) || '#dc3c3d';
      ctx.save(); ctx.strokeStyle = col; ctx.setLineDash([6, 4]); ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(a.left, py); ctx.lineTo(a.right, py); ctx.stroke();
      ctx.fillStyle = col; ctx.font = '11px system-ui, sans-serif'; ctx.fillText(`${o.label} ${fmtN(o.at)}`, a.right - 90, py - 4); ctx.restore();
    },
  };
  const whiskers = {
    id: 'whiskers',
    afterDatasetsDraw(chart) {
      const { ctx, scales: { y } } = chart;
      chart.data.datasets.forEach((ds, di) => {
        const meta = chart.getDatasetMeta(di);
        if (meta.hidden || !ds.stats) return;
        meta.data.forEach((bar, i) => {
          const s = ds.stats[i]; if (!s) return;
          const x = bar.x, hw = bar.width / 2;
          ctx.save(); ctx.strokeStyle = ds.borderColor; ctx.lineWidth = 1.5;
          ctx.beginPath();
          [[s[0], s[1]], [s[3], s[4]]].forEach(([a, b]) => { ctx.moveTo(x, y.getPixelForValue(a)); ctx.lineTo(x, y.getPixelForValue(b)); });
          [s[0], s[4]].forEach(v => { ctx.moveTo(x - hw / 2, y.getPixelForValue(v)); ctx.lineTo(x + hw / 2, y.getPixelForValue(v)); });
          ctx.stroke(); ctx.lineWidth = 2.5; ctx.strokeStyle = (window.dtColors && dtColors().text) || '#222';
          ctx.beginPath(); ctx.moveTo(x - hw, y.getPixelForValue(s[2])); ctx.lineTo(x + hw, y.getPixelForValue(s[2])); ctx.stroke();
          ctx.restore();
        });
      });
    },
  };
  let ccSeq = 0;
  function renderCustom(box, data) {
    if (box._chart) { box._chart.destroy(); box._chart = null; }
    box.replaceChildren();
    if (!data) return;
    if (data.need) {
      box.append(el('p', { class: 'muted small', text: 'To draw this chart:' }), el('ul', { class: 'small' }, data.need.map(t => el('li', { text: t }))));
      return;
    }
    if (data.empty || !data.n) { box.append(el('p', { class: 'muted small', text: 'No matching data in this period. Widen the period or the filters.' })); return; }
    const P = palette(), many = (data.series || []).length > 1;
    const clickable = !!data.spec && !box.closest('dialog');
    const sp = data.spec || {}, noun = data.level === 'event' ? 'events' : 'studies';
    const gOf = lab => sp.group ? lab : undefined;
    const ttl = () => (box.closest('.widget') ? titleOf(box) : '') || data.title;
    const href = (extra, what) => drillHref(Object.assign({ spec: JSON.stringify(sp), title: ttl(), what }, extra));
    const drillTo = (extra, what) => { if (clickable) location.href = href(extra, what); };
    if (data.chart === 'number') {
      box.append(el('div', { class: 'kpi-v', text: fmtN(data.value) }), el('div', { class: 'muted small', text: `${data.label} · n = ${data.n.toLocaleString()}` }));
      if (clickable) box.append(el('a', { class: 'small', href: href({}, data.label), text: `See the ${noun}` }));
      return;
    }
    if (data.chart === 'table') {
      const cols = data.aggs && !many ? Object.keys(data.aggs) : data.series.map(s => s.label);
      const val = (ci, ri) => data.aggs && !many ? data.aggs[cols[ci]][ri] : data.series[ci].data[ri];
      const unit = data.unit ? ` (${data.unit})` : '';
      const t = el('table', { class: 'tbl small' }, [
        el('thead', {}, [el('tr', {}, [el('th', { text: data.xTitle }), ...cols.map(c => el('th', { class: 'num', text: data.aggs && !many && c !== 'Number of' ? c + unit : c }))])]),
        el('tbody', {}, data.labels.map((l, ri) => el('tr', {}, [el('td', {}, [clickable ? el('a', { href: href({ x: l }, `${data.xTitle}: ${l}`), text: l }) : l]), ...cols.map((c, ci) => el('td', { class: 'num', text: fmtN(val(ci, ri)) }))])))]);
      box.append(el('div', { class: 'tbl-scroll' }, [t]), el('p', { class: 'muted small', text: many ? data.yTitle : '' }));
      return;
    }
    const wrap = el('div', { class: 'chart-box sm' }), cv = el('canvas', { id: 'cc' + (++ccSeq) });
    wrap.append(cv); box.append(wrap);
    const ax = (t, extra) => Object.assign({ title: { display: true, text: t } }, extra || {});
    const ref = data.ref ? { at: data.ref.value, label: data.ref.label } : null;
    const legend = { display: many, labels: { usePointStyle: true, boxWidth: 8 } };
    let cfg;
    if (data.chart === 'line' || data.chart === 'bar') {
      const ds = data.series.map((s, i) => {
        const col = P[i % P.length];
        return Object.assign({ label: many ? s.label : data.yTitle.replace(/\s*\([^()]*\)\s*$/, ''), data: s.data, n: s.n },
          data.chart === 'line' ? { borderColor: col, backgroundColor: col, borderWidth: 2, pointRadius: 3, pointHoverRadius: 6, spanGaps: true, tension: 0 } : dtBar(col));
      });
      cfg = { type: data.chart, plugins: [hline], data: { labels: data.labels, datasets: ds }, options: {
        interaction: data.chart === 'bar' ? { mode: 'nearest', intersect: true } : { mode: 'index', intersect: false },
        onClick: (e, els, chart) => { if (!els.length) return;
          const near = data.chart === 'line' ? chart.getElementsAtEventForMode(e.native || e, 'nearest', { intersect: false }, true) : [];
          const hit = near[0] || els[0], i = hit.index, s = data.series[hit.datasetIndex]; drillTo({ x: data.labels[i], g: gOf(s.label) }, `${data.xTitle}: ${data.labels[i]}` + (sp.group ? ` · ${s.label}` : '')); },
        plugins: { legend, hline: ref, tooltip: { callbacks: { afterLabel: c => { const n = c.dataset.n && c.dataset.n[c.dataIndex]; return n ? `n = ${n.toLocaleString()} ${n === 1 ? noun.replace(/ies$/, 'y').replace(/s$/, '') : noun}` : ''; }, footer: () => clickable ? `Click to list the ${noun}` : '' } } },
        scales: { x: ax(data.xTitle, { grid: { display: false } }), y: ax(data.yTitle, { beginAtZero: true }) } } };
    } else if (data.chart === 'hist') {
      const idx = v => v == null ? null : (v - data.lo) / data.step - 0.5;
      const ds = data.series.map((s, i) => Object.assign({ label: many ? s.label : 'Count', data: s.data, stack: 'h' }, dtBar(P[i % P.length])));
      const c = window.dtColors ? dtColors() : {};
      const edge = i => data.lo + data.step * i;
      cfg = { type: 'bar', plugins: [vlines], data: { labels: data.labels, datasets: ds }, options: {
        interaction: { mode: 'nearest', intersect: true },
        onClick: (e, els) => { if (!els.length) return; const i = els[0].index, s = data.series[els[0].datasetIndex];
          drillTo({ lo: edge(i), hi: edge(i + 1), hi_incl: i === data.labels.length - 1 ? 1 : '', g: gOf(s.label) }, `${data.xTitle} ${fmtN(edge(i))} – ${fmtN(edge(i + 1))}` + (sp.group ? ` · ${s.label}` : '')); },
        plugins: { legend, vlines: { lines: [
          { at: idx(data.median), label: 'median', color: c.text2 || '#5f6368', dash: [3, 3] }, { at: idx(data.p75), label: '75th', color: P[1] },
          ref ? { at: idx(ref.at), label: ref.label, color: c.critical || '#dc3c3d', dash: [6, 4] } : null].filter(Boolean) },
          tooltip: { callbacks: { title: it => { const i = it[0].dataIndex, u = unitIn(data.xTitle); return `${fmtN(data.lo + data.step * i)} – ${fmtN(data.lo + data.step * (i + 1))}${u}`; }, footer: () => clickable ? `Click to list the ${noun}` : '' } } },
        scales: { x: ax(data.xTitle, { stacked: true, grid: { display: false } }), y: ax(data.yTitle, { stacked: true, beginAtZero: true }) } } };
    } else if (data.chart === 'scatter') {
      const ds = data.series.map((s, i) => ({ label: many ? s.label : 'Study', data: s.points.map(p => ({ x: p[0], y: p[1], id: p[2] })), backgroundColor: P[i % P.length] + 'aa', pointRadius: 3, pointHoverRadius: 6 }));
      cfg = { type: 'scatter', plugins: [hline], data: { datasets: ds }, options: {
        interaction: { mode: 'nearest', intersect: true },
        onClick: (e, els) => { if (els.length && clickable) { const p = ds[els[0].datasetIndex].data[els[0].index]; if (p.id) location.href = '/studies/' + p.id; } },
        plugins: { legend, hline: ref, tooltip: { callbacks: { footer: () => clickable ? 'Click to open the study' : '' } } },
        scales: { x: ax(data.xTitle, { type: 'linear', beginAtZero: false, grid: { display: false } }), y: ax(data.yTitle, { beginAtZero: false }) } } };
    } else if (data.chart === 'box') {
      const u = unitIn(data.yTitle);
      const ds = data.series.map((s, i) => Object.assign({ label: many ? s.label : 'Studies', data: s.stats.map(v => v ? [v[1], v[3]] : null), stats: s.stats }, dtBar(P[i % P.length] + '88'), { borderColor: P[i % P.length], borderWidth: 1, borderRadius: 0 }));
      cfg = { type: 'bar', plugins: [whiskers, hline], data: { labels: data.labels, datasets: ds }, options: {
        interaction: { mode: 'nearest', intersect: false, axis: 'x' },
        onClick: (e, els) => { if (!els.length) return; const i = els[0].index, s = data.series[els[0].datasetIndex]; if (!s.stats[i]) return; drillTo({ x: data.labels[i], g: gOf(s.label) }, `${data.xTitle}: ${data.labels[i]}` + (sp.group ? ` · ${s.label}` : '')); },
        plugins: { legend, hline: ref, tooltip: { callbacks: { footer: () => clickable ? `Click to list the ${noun}` : '', label: c => {
          const s = c.dataset.stats[c.dataIndex]; if (!s) return '';
          return [`${many ? c.dataset.label + ' · ' : ''}n = ${s[5]}`, `95th: ${fmtN(s[4])}${u}`, `75th: ${fmtN(s[3])}${u}`, `Median: ${fmtN(s[2])}${u}`, `25th: ${fmtN(s[1])}${u}`, `5th: ${fmtN(s[0])}${u}`];
        } } } },
        scales: { x: ax(data.xTitle, { grid: { display: false } }), y: ax(data.yTitle, { beginAtZero: true, suggestedMax: Math.max(0, ...data.series.flatMap(s => s.stats.filter(Boolean).map(v => v[4]))) }) } } };
    }
    if (cfg) box._chart = dtChart(cv.id, cfg);
    if (data.note) box.append(el('p', { class: 'muted small', text: data.note }));
  }
  window.dtRenderCustom = renderCustom;
  $$('.custom-chart').forEach(b => { try { renderCustom(b, JSON.parse($('#d-' + b.id.slice(2)).textContent)); } catch (e) { console.error(e); } });

  // ---------------------------------------------------------------- editor
  const bar = $('#editbar');
  if (!bar) return;
  const layout = JSON.parse($('#dash-layout').textContent);
  const O = JSON.parse($('#dash-opts').textContent);
  const grid = $('#dash-grid');
  const byId = id => layout.widgets.find(w => w.id === id);
  const dlg = $('#dlg'), dlgBody = $('#dlg-body');
  let dirty = false;
  window.addEventListener('beforeunload', e => { if (dirty) { e.preventDefault(); e.returnValue = ''; } });
  $('#save-form').addEventListener('submit', () => {
    layout.name = $('#dash-name').value;
    layout.filters.days = +$('#dash-days').value;
    $('#layout-input').value = JSON.stringify(layout);
    dirty = false;
  });
  $('#dash-name').value = layout.name;
  $('#dash-days').value = String(layout.filters.days || 30);
  ['input', 'change'].forEach(ev => { $('#dash-name').addEventListener(ev, () => dirty = true); $('#dash-days').addEventListener(ev, () => dirty = true); });
  const empty = $('.empty', grid); if (empty) empty.remove();

  function devLabel(ids) {
    if (!ids || !ids.length) return 'all';
    const m = Object.fromEntries(O.devices.map(d => [d.id, d.label]));
    return ids.slice(0, 2).map(i => m[i] || '#' + i).join(', ') + (ids.length > 2 ? ` +${ids.length - 2}` : '');
  }
  $('#dash-devices-label').textContent = devLabel(layout.filters.devices);

  function ask(title, nodes, onOk) {
    dlgBody.replaceChildren(el('h2', { text: title }), ...nodes);
    dlg.returnValue = '';
    dlg.onclose = () => { if (dlg.returnValue === 'ok') onOk(); };
    dlg.showModal();
  }
  function deviceChecks(sel) {
    return el('div', { class: 'checks' }, O.devices.map(d => el('label', {}, [
      el('input', { type: 'checkbox', value: d.id, checked: (sel || []).includes(d.id) }), ` ${d.label} `, el('span', { class: 'muted small', text: d.cat })])));
  }
  $('#dash-devices-btn').addEventListener('click', () => {
    const box = deviceChecks(layout.filters.devices);
    ask('Scanners for this dashboard', [el('p', { class: 'muted small', text: 'Widgets left on “dashboard” use these scanners. Tick none for all scanners.' }), box], () => {
      layout.filters.devices = $$('input:checked', box).map(i => +i.value);
      if (!layout.filters.devices.length) delete layout.filters.devices;
      $('#dash-devices-label').textContent = devLabel(layout.filters.devices); dirty = true;
    });
  });

  // widget chrome -------------------------------------------------
  const WIDTHS = [[1, '¼ width'], [2, '½ width'], [3, '¾ width'], [4, 'Full width']];
  function chrome(sec) {
    const w = byId(sec.dataset.id);
    if (!w) return;
    sec.draggable = true;
    const tools = el('div', { class: 'wtools' });
    const left = el('button', { type: 'button', class: 'secondary', title: 'Move earlier', 'aria-label': 'Move earlier', text: '←' });
    const right = el('button', { type: 'button', class: 'secondary', title: 'Move later', 'aria-label': 'Move later', text: '→' });
    const width = el('select', { 'aria-label': 'Width' }, WIDTHS.map(([v, l]) => el('option', { value: v, text: l, selected: v === w.w })));
    const gear = el('button', { type: 'button', class: 'secondary', text: 'Settings' });
    const del = el('button', { type: 'button', class: 'secondary', 'aria-label': 'Remove widget', title: 'Remove', text: '✕' });
    left.onclick = () => move(sec, -1); right.onclick = () => move(sec, 1);
    width.onchange = () => { w.w = +width.value; sec.className = sec.className.replace(/\bw[1-4]\b/, 'w' + w.w); dirty = true; };
    gear.onclick = () => settings(w, sec);
    del.onclick = () => { layout.widgets.splice(layout.widgets.indexOf(w), 1); sec.remove(); dirty = true; };
    tools.append(left, right, width, gear, del);
    $('.wh', sec).appendChild(tools);
  }
  function syncOrder() {
    const ids = $$('.widget', grid).map(s => s.dataset.id);
    layout.widgets.sort((a, b) => ids.indexOf(a.id) - ids.indexOf(b.id));
    dirty = true;
  }
  function move(sec, dir) {
    const sib = dir < 0 ? sec.previousElementSibling : sec.nextElementSibling;
    if (!sib) return;
    dir < 0 ? grid.insertBefore(sec, sib) : grid.insertBefore(sib, sec);
    syncOrder(); sec.querySelector('.wtools button').focus();
  }
  let dragging = null;
  grid.addEventListener('dragstart', e => { dragging = e.target.closest('.widget'); if (dragging) { dragging.classList.add('dragging'); e.dataTransfer.effectAllowed = 'move'; } });
  grid.addEventListener('dragend', () => { if (dragging) dragging.classList.remove('dragging'); dragging = null; syncOrder(); });
  grid.addEventListener('dragover', e => {
    if (!dragging) return;
    e.preventDefault();
    const over = e.target.closest('.widget');
    if (!over || over === dragging) return;
    const r = over.getBoundingClientRect();
    const after = (e.clientY - r.top) / r.height > .5 || (e.clientX - r.left) / r.width > .5;
    grid.insertBefore(dragging, after ? over.nextSibling : over);
  });
  $$('.widget', grid).forEach(chrome);

  // settings form ---------------------------------------------------
  const MOD = [['', 'Any'], ['CT', 'CT'], ['XA', 'Fluoro / IR'], ['DX', 'Radiography']];
  function field(par, w) {
    const v = w.p[par.name];
    const id = 'f-' + par.name;
    const lab = el('label', { for: id, text: par.label });
    let input;
    const sel = (opts, inherit) => el('select', { id }, [inherit ? el('option', { value: '', text: inherit }) : null]
      .concat(opts.map(([k, l]) => el('option', { value: k, text: l, selected: String(v ?? '') === String(k) }))));
    switch (par.kind) {
      case 'modality': input = sel(MOD.slice(1), 'Any'); break;
      case 'days': input = sel(O.days.map(n => [n, n === 1 ? 'Last 24 h' : `Last ${n} days`]), 'Dashboard period'); break;
      case 'protocol': input = sel(O.protocols.map(p => [p.id, `${p.label} (${p.mod === 'XA' ? 'Fluoro/IR' : p.mod})`]), 'Any protocol'); break;
      case 'metric': input = sel(O.metrics.map(m => [m.key, m.label]), w.type === 'kpi' ? '—' : null); break;
      case 'kpi': input = sel(O.kpis.map(m => [m.key, m.label])); break;
      case 'int': input = el('input', { id, type: 'number', min: 1, max: 520, value: v ?? '' }); break;
      case 'text': input = el('textarea', { id, maxlength: 2000 }); input.value = v || ''; break;
      case 'devices': input = deviceChecks(v); input.id = id;
        input.prepend(el('p', { class: 'muted small', text: 'Tick none to follow the dashboard scanners.' })); break;
      case 'links': input = el('div', { class: 'checks', id }, O.links.map(l => el('label', {}, [el('input', { type: 'checkbox', value: l.href, checked: (v || []).includes(l.href) }), ' ' + l.label]))); break;
      default:
        if (par.kind.startsWith('select:')) input = sel(par.kind.slice(7).split('|').map(o => o.split('=')));
    }
    return { wrap: el('div', { class: 'frow' }, [lab, input]), read: () => {
      if (par.kind === 'devices') return $$('input:checked', input).map(i => +i.value);
      if (par.kind === 'links') return $$('input:checked', input).map(i => i.value);
      if (par.kind === 'int') return input.value ? +input.value : '';
      if (['days', 'protocol'].includes(par.kind)) return input.value ? +input.value : '';
      return input.value;
    } };
  }
  function settings(w, sec) {
    if (w.type === 'custom') return builder(w, sec);
    const meta = O.widgets[w.type];
    const title = el('input', { id: 'f-title', maxlength: 80, value: w.title || '', placeholder: meta.label });
    const fields = meta.params.map(p => [p, field(p, w)]);
    ask(meta.label, [el('p', { class: 'muted small', text: meta.desc }), el('div', { class: 'frow' }, [el('label', { for: 'f-title', text: 'Title' }), title]), ...fields.map(f => f[1].wrap)], () => {
      w.title = title.value.trim();
      fields.forEach(([p, f]) => { const v = f.read(); if (v === '' || (Array.isArray(v) && !v.length)) delete w.p[p.name]; else w.p[p.name] = v; });
      $('h2', sec).textContent = w.title || meta.label;
      const body = $('.wb', sec);
      body.replaceChildren(el('p', { class: 'muted small', text: 'Changed. Save the dashboard to redraw this widget.' }));
      dirty = true;
    });
  }

  // chart builder (custom widget) ----------------------------------------
  const B = O.builder;
  const dashId = (/\/dashboards\/(\d+)\/save/.exec($('#save-form').getAttribute('action')) || [])[1];
  const csrf = ($('#save-form input[name=csrf]') || {}).value || '';
  const KIND_FOR = { line: ['time'], bar: ['cat'], box: ['cat'], table: ['cat'], hist: ['num'], scatter: ['num'], number: [] };
  const clone = o => JSON.parse(JSON.stringify(o || {}));
  function builder(w, sec) {
    let sp = clone(w.p.spec && (w.p.spec.x || w.p.spec.y) ? w.p.spec : { level: 'study', chart: 'bar', x: 'scanner', agg: 'count', filters: {}, where: [] });
    sp.filters = sp.filters || {}; sp.where = sp.where || [];
    const title = el('input', { id: 'f-title', maxlength: 80, value: w.title || '', placeholder: 'Automatic from your choices' });
    const form = el('div', { class: 'cb-form' });
    const prev = el('div', { class: 'cb-preview' });
    const status = el('p', { class: 'muted small', 'aria-live': 'polite' });
    let lastData = null, timer = null, seq = 0;
    const fieldsFor = (kinds, allowNone) => {
      const mod = sp.filters.modality;
      const groups = Object.entries(B.fields).map(([g, fs]) => {
        const ok = fs.filter(f => (!kinds || kinds.includes(f.kind)) && (sp.level === 'event' || f.level === 'study') && (!mod || !f.mod || f.mod === mod || (mod === 'DX' && f.mod !== 'CT')));
        return ok.length ? el('optgroup', { label: g }, ok.map(f => el('option', { value: f.key, text: f.label }))) : null;
      }).filter(Boolean);
      return [allowNone ? el('option', { value: '', text: allowNone }) : null, ...groups].filter(Boolean);
    };
    const row = (label, input, hint) => {
      if (input.matches && input.matches('select, input') && !input.getAttribute('aria-label')) input.setAttribute('aria-label', label);
      return el('div', { class: 'frow' }, [el('label', { text: label }), input, hint ? el('span', { class: 'muted small', text: hint }) : null]);
    };
    const select = (opts, val, onch, aria) => {
      const s = el('select', { 'aria-label': aria || '' }, opts.map(o => Array.isArray(o) ? el('option', { value: o[0], text: o[1] }) : o));
      s.value = val == null ? '' : String(val);
      if (s.value !== String(val ?? '') && s.options.length) s.selectedIndex = 0;
      s.addEventListener('change', () => { onch(s.value); });
      return s;
    };
    function draw() {
      const c = sp.chart, xk = KIND_FOR[c];
      const idea = select([['', 'Start from an idea…'], ...Object.entries(B.ideas).map(([k, v]) => [k, v.label])], '', v => {
        if (!v) return; sp = clone(B.ideas[v].spec); sp.filters = sp.filters || {}; sp.where = sp.where || []; draw(); refresh();
      }, 'Start from an idea');
      const nodes = [row('Ideas', idea)];
      nodes.push(el('div', { class: 'cb-2' }, [
        row('One row per', select([['study', 'Study (exam totals)'], ['event', 'Irradiation event (CT series / fluoro run)']], sp.level, v => { sp.level = v; draw(); refresh(); })),
        row('Chart type', select(Object.entries(B.charts), c, v => { sp.chart = v; draw(); refresh(); }))]));
      const axes = [];
      if (c !== 'number') {
        const xs = select(fieldsFor(xk, '— choose —'), sp.x, v => { sp.x = v || undefined; draw(); refresh(); }, 'x axis');
        axes.push(row(c === 'hist' ? 'Value to bin (x axis)' : 'x axis', xs));
      }
      if (c === 'line') axes.push(row('Time step', select(Object.entries(B.buckets), sp.bucket || 'week', v => { sp.bucket = v; refresh(); })));
      if (c !== 'hist') {
        if (['line', 'bar', 'table', 'number'].includes(c)) axes.push(row('Statistic', select(Object.entries(B.aggs), sp.agg || 'count', v => { sp.agg = v; draw(); refresh(); })));
        if (!(['line', 'bar', 'table', 'number'].includes(c) && (sp.agg || 'count') === 'count'))
          axes.push(row(c === 'number' ? 'Of' : 'y axis', select(fieldsFor(['num'], '— choose —'), sp.y, v => { sp.y = v || undefined; draw(); refresh(); }, 'y axis')));
      }
      if (c !== 'number') axes.push(row('Split into series by', select(fieldsFor(['cat'], 'No split'), sp.group, v => { sp.group = v || undefined; refresh(); }), 'Up to 10 series'));
      nodes.push(el('div', { class: 'cb-2' }, axes));
      // filters
      const f = sp.filters, setF = (k, v) => { if (v === '' || v == null) delete f[k]; else f[k] = v; refresh(); };
      const num = (v, ph, onch) => { const i = el('input', { type: 'number', step: 'any', value: v ?? '', placeholder: ph }); i.addEventListener('input', () => onch(i.value === '' ? '' : +i.value)); return i; };
      nodes.push(el('h3', { text: 'Filters' }), el('div', { class: 'cb-2' }, [
        row('Modality', select([['', 'Any'], ['CT', 'CT'], ['XA', 'Fluoro / IR'], ['DX', 'Radiography']], f.modality, v => { setF('modality', v); draw(); })),
        row('Standard protocol', select([['', 'Any protocol'], ...O.protocols.filter(p => !f.modality || p.mod === f.modality).map(p => [p.id, p.label])], f.protocol, v => setF('protocol', v ? +v : ''))),
        row('Period', select([['', 'Dashboard period'], ...O.days.concat([180, 365, 730]).filter((v, i, a) => a.indexOf(v) === i).sort((a, b) => a - b).map(n => [n, n === 1 ? 'Last 24 h' : `Last ${n} days`])], f.days, v => setF('days', v ? +v : ''))),
        row('Sex', select([['', 'Any'], ['F', 'Female'], ['M', 'Male']], f.sex, v => setF('sex', v))),
        row('Age from (y)', num(f.age_min, 'any', v => setF('age_min', v))),
        row('Age to (y)', num(f.age_max, 'any', v => setF('age_max', v)))]));
      const scan = el('details', {}, [el('summary', { class: 'small', text: `Scanners: ${devLabel(f.devices)}` })]);
      const checks = deviceChecks(f.devices);
      checks.addEventListener('change', () => { setF('devices', $$('input:checked', checks).map(i => +i.value)); if (!f.devices.length) delete f.devices; scan.firstChild.textContent = `Scanners: ${devLabel(f.devices)}`; });
      scan.append(el('p', { class: 'muted small', text: 'Tick none to follow the dashboard scanners.' }), checks);
      nodes.push(scan);
      // where conditions
      const wl = el('div', { class: 'cb-where' });
      sp.where.forEach((cnd, i) => {
        const val = el('input', { value: cnd.value, 'aria-label': 'Value', placeholder: 'value' });
        val.addEventListener('input', () => { cnd.value = val.value; refresh(); });
        const rm = el('button', { type: 'button', class: 'secondary', 'aria-label': 'Remove condition', text: '✕' });
        rm.onclick = () => { sp.where.splice(i, 1); draw(); refresh(); };
        wl.append(el('div', { class: 'cb-cond' }, [select(fieldsFor(null), cnd.field, v => { cnd.field = v; refresh(); }, 'Field'),
          select(Object.entries(B.ops), cnd.op, v => { cnd.op = v; refresh(); }, 'Operator'), val, rm]));
      });
      const add = el('button', { type: 'button', class: 'secondary small', text: '+ Add condition' });
      add.onclick = () => { sp.where.push({ field: sp.level === 'event' ? 'ev_kvp' : 'age', op: '>', value: '' }); draw(); };
      if (sp.where.length >= 5) add.disabled = true;
      nodes.push(el('h3', { text: 'Only include rows where' }), wl, add);
      // reference line
      const ref = sp.ref || {};
      const setRef = () => { const v = rv.value === '' ? null : +rv.value; if (v == null) delete sp.ref; else sp.ref = { value: v, label: rl.value || 'Reference' }; refresh(); };
      const rv = el('input', { type: 'number', step: 'any', value: ref.value ?? '', placeholder: 'none' }), rl = el('input', { value: ref.label || '', placeholder: 'e.g. DRL', maxlength: 30 });
      rv.addEventListener('input', setRef); rl.addEventListener('input', setRef);
      if (!['table', 'number'].includes(c)) nodes.push(el('h3', { text: 'Reference line (optional)' }), el('div', { class: 'cb-2' }, [row(c === 'hist' ? 'At x value' : 'At y value', rv), row('Label', rl)]));
      form.replaceChildren(...nodes);
    }
    function refresh() {
      clearTimeout(timer);
      timer = setTimeout(async () => {
        const my = ++seq;
        status.textContent = 'Updating preview…';
        try {
          const fd = new FormData(); fd.append('csrf', csrf); fd.append('d', dashId); fd.append('spec', JSON.stringify(sp));
          const r = await fetch('/dashboards/preview', { method: 'POST', body: fd, credentials: 'same-origin' });
          if (!r.ok) throw new Error('HTTP ' + r.status);
          const data = await r.json();
          if (my !== seq) return;
          lastData = data;
          prevTitle.textContent = title.value.trim() || data.title || 'Custom chart';
          renderCustom(prev, data);
          status.textContent = data.need ? '' : `${(data.n || 0).toLocaleString()} ${data.level === 'event' ? 'irradiation events' : 'studies'} · last ${data.days} days. Hover a point to see its values.`;
        } catch (e) { if (my === seq) status.textContent = 'Preview failed: ' + e.message; }
      }, 250);
    }
    const prevTitle = el('h3', { class: 'cb-ptitle', text: '' });
    title.addEventListener('input', () => { prevTitle.textContent = title.value.trim() || (lastData && lastData.title) || ''; });
    draw(); refresh();
    dlg.classList.add('wide');
    dlg.addEventListener('close', () => dlg.classList.remove('wide'), { once: true });
    ask('Build your own chart', [el('p', { class: 'muted small', text: 'Any field DoseTrack reads from the RDSR and DICOM header. Axis titles and units are filled in for you.' }),
      el('div', { class: 'frow' }, [el('label', { for: 'f-title', text: 'Title' }), title]),
      el('div', { class: 'cb' }, [form, el('div', { class: 'cb-side' }, [prevTitle, prev, status])])], () => {
      w.title = title.value.trim();
      w.p.spec = sp;
      $('h2', sec).textContent = w.title || (lastData && lastData.title) || 'Custom chart';
      const body = $('.wb', sec);
      const box = el('div', { class: 'custom-chart' });
      body.replaceChildren(box);
      if (lastData) renderCustom(box, lastData);
      body.append(el('p', { class: 'muted small', text: 'Not saved yet. Click Save to keep this chart.' }));
      dirty = true;
    });
  }

  // add widget --------------------------------------------------------
  const DEFAULTS = { kpi: { metric: 'studies' }, trend: { metric: 'ctdivol', weeks: 26 }, volume: { weeks: 26 }, distribution: { metric: 'ctdivol', bins: 20 },
    scatter: { metric: 'ctdivol' }, protocol_table: { modality: 'CT', limit: 15 }, alerts: { limit: 10 }, recent: { limit: 12 }, top_cases: { metric: 'psd', limit: 10 },
    followups: { limit: 10 }, fleet: { limit: 10 }, drift: { limit: 10 }, tech_mine: { hours: 24 }, awaiting: { limit: 10 }, links: { links: ['/alerts', '/studies'] }, custom: {} };
  function addWidget(type) {
    const meta = O.widgets[type];
    const w = { id: Math.random().toString(16).slice(2, 10), type, w: meta.w, title: '', p: Object.assign({}, DEFAULTS[type] || {}) };
    layout.widgets.push(w);
    const sec = el('section', { class: `card widget w${w.w}`, 'data-id': w.id }, [
      el('header', { class: 'wh' }, [el('h2', { text: meta.label })]),
      el('div', { class: 'wb' }, [el('p', { class: 'muted small', text: 'New. Save the dashboard to load data.' })])]);
    grid.appendChild(sec); chrome(sec); dirty = true;
    settings(w, sec);
    sec.scrollIntoView({ block: 'nearest' });
  }
  $('#add-widget').addEventListener('click', () => {
    const q = el('input', { type: 'search', placeholder: 'Search widgets', 'aria-label': 'Search widgets' });
    const list = el('div', { class: 'catalogue' });
    let chosen = null;
    const render = () => {
      const term = q.value.toLowerCase();
      list.replaceChildren(...O.categories.map(cat => {
        const items = Object.entries(O.widgets).filter(([k, m]) => m.cat === cat && (m.label + ' ' + m.desc).toLowerCase().includes(term));
        if (!items.length) return null;
        return el('div', {}, [el('h3', { text: cat }), ...items.map(([k, m]) => {
          const b = el('button', { type: 'button', class: 'cat-item' }, [el('strong', { text: m.label }), el('span', { class: 'muted small', text: m.desc })]);
          b.onclick = () => { chosen = k; dlg.close('ok'); };
          return b;
        })]);
      }).filter(Boolean));
    };
    q.addEventListener('input', render); render();
    ask('Add a widget', [q, list], () => { if (chosen) setTimeout(() => addWidget(chosen), 0); });
    $('#dlg-ok').hidden = true;
    dlg.addEventListener('close', () => { $('#dlg-ok').hidden = false; }, { once: true });
  });
})();

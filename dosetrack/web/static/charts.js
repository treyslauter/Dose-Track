// Small Chart.js helpers so every chart shares one look: thin marks, recessive grid, tooltips on hover.
(function () {
  function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
  window.dtColors = function () {
    return {
      s1: css('--series-1'), s2: css('--series-2'), s3: css('--series-3'),
      text: css('--text'), text2: css('--text-2'), grid: css('--border'), surface: css('--surface'),
      critical: css('--critical'), warning: css('--warning'),
    };
  };
  window.dtChart = function (canvasId, config) {
    if (typeof Chart === 'undefined') {
      const el = document.getElementById(canvasId);
      if (el) el.replaceWith(Object.assign(document.createElement('p'), { className: 'muted small', textContent: 'Chart library could not load (offline?). Data is in the table below.' }));
      return null;
    }
    const c = dtColors();
    Chart.defaults.color = c.text2;
    Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
    Chart.defaults.borderColor = c.grid;
    const base = {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { usePointStyle: true, boxWidth: 8, color: c.text } },
        tooltip: { backgroundColor: c.surface, titleColor: c.text, bodyColor: c.text, footerColor: c.text2, footerFont: { weight: 'normal', style: 'italic' }, borderColor: c.grid, borderWidth: 1, padding: 10 },
      },
      scales: { x: { grid: { display: false } }, y: { grid: { color: c.grid }, beginAtZero: true } },
    };
    const userOpts = config.options || {};
    config.options = Object.assign({}, base, userOpts);
    config.options.plugins = Object.assign({}, base.plugins, userOpts.plugins || {});
    // Hover: every chart shows the hovered point's value with its unit (taken from the axis title).
    const ut = userOpts.plugins && userOpts.plugins.tooltip || {};
    const cbs = Object.assign({ label: defaultLabel }, ut.callbacks || {});
    config.options.plugins.tooltip = Object.assign({}, base.plugins.tooltip, ut, { callbacks: cbs });
    // Clickable charts show a hand cursor over data.
    if (userOpts.onClick && !userOpts.onHover) {
      config.options.onHover = (e, els) => { const t = e.native && e.native.target; if (t) t.style.cursor = els.length ? 'pointer' : 'default'; };
    }
    return new Chart(document.getElementById(canvasId), config);
  };
  function unitOf(scale) {
    const t = scale && scale.options && scale.options.title && scale.options.title.display ? scale.options.title.text : '';
    const m = /\(([^()]*)\)(?:\s*·.*)?\s*$/.exec(t || '');
    return m && m[1] !== 'count' && !/^\d/.test(m[1]) ? ' ' + m[1] : '';
  }
  function num(v) {
    if (v == null || isNaN(v)) return '–';
    return Math.abs(v) >= 1000 ? Math.round(v).toLocaleString() : String(+(+v).toPrecision(4));
  }
  function defaultLabel(c) {
    const ch = c.chart, lab = c.dataset.label ? c.dataset.label + ': ' : '';
    if (Array.isArray(c.raw)) return lab + c.raw.map(num).join(' – ') + unitOf(ch.scales.y);
    if (ch.config.type === 'scatter' || ch.config.type === 'bubble') {
      return `${lab}${num(c.parsed.x)}${unitOf(ch.scales.x)}, ${num(c.parsed.y)}${unitOf(ch.scales.y)}`;
    }
    const horiz = ch.options.indexAxis === 'y';
    const v = horiz ? c.parsed.x : c.parsed.y;
    if (v == null) return '';
    return lab + num(v) + unitOf(horiz ? ch.scales.x : ch.scales.y);
  }
  window.dtBar = function (color) {
    return { backgroundColor: color, borderColor: dtColors().surface, borderWidth: { top: 0, left: 1, right: 1, bottom: 0 }, borderRadius: { topLeft: 4, topRight: 4 }, borderSkipped: 'bottom', maxBarThickness: 28 };
  };
})();

// Skin dose map: the phantom surface unrolled (columns = around the body from the anterior midline,
// rows = 1 cm along the body, head at top). Single-hue sequential scale; hover shows the cell dose.
(function () {
  const RAMP = ['#cfebf9', '#b7dcf2', '#9fceeb', '#87bfe4', '#6fb1dc', '#55a2d5', '#3794cd', '#0085c5',
                '#0475ad', '#076696', '#08577f', '#084869', '#083a54'];
  function colour(f) { return RAMP[Math.min(RAMP.length - 1, Math.max(0, Math.floor(f * RAMP.length)))]; }
  function sideName(deg) {
    const t = ((deg % 360) + 360) % 360;
    const n = [[22.5, 'anterior'], [67.5, 'left anterior-lateral'], [112.5, 'left lateral'], [157.5, 'left posterior-lateral'],
               [202.5, 'posterior'], [247.5, 'right posterior-lateral'], [292.5, 'right lateral'], [337.5, 'right anterior-lateral'], [361, 'anterior']];
    return n.find(x => t < x[0])[1];
  }
  window.dtSkinMap = function (canvasId, legendId, tipId, m) {
    const cv = document.getElementById(canvasId);
    if (!cv || !m || !m.grid || !m.grid.length) return;
    const grid = m.grid, cols = grid[0].length;
    let hot = []; grid.forEach((r, i) => { if (r.some(v => v > 0)) hot.push(i); });
    if (!hot.length) { cv.replaceWith(Object.assign(document.createElement('p'), { className: 'muted', textContent: 'No skin dose on the phantom.' })); return; }
    const r0 = Math.max(0, hot[0] - 4), r1 = Math.min(grid.length, hot[hot.length - 1] + 5);
    let peak = 0; for (let i = r0; i < r1; i++) for (const v of grid[i]) peak = Math.max(peak, v);
    const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
    const OW = cv.parentElement.clientWidth || 720;
    const L = 52, B = 52;                    // room for the y axis (left) and x axis (below)
    const W = OW - L;
    const cw = W / cols;
    // keep cells roughly to scale: column width (cm) = perimeter / cols
    const per = Math.PI * (3 * (m.a + m.b) - Math.sqrt((3 * m.a + m.b) * (m.a + 3 * m.b)));
    const ch = Math.max(3, Math.min(14, cw * m.dz / (per / cols)));
    const H = (r1 - r0) * ch;
    const dpr = window.devicePixelRatio || 1;
    cv.width = OW * dpr; cv.height = (H + B) * dpr; cv.style.width = OW + 'px'; cv.style.height = (H + B) + 'px';
    const g = cv.getContext('2d'); g.scale(dpr, dpr);
    const font = getComputedStyle(document.body).fontFamily;
    // y axis: distance along the body from the first beam position (+ toward the head)
    g.fillStyle = css('--text-2'); g.font = '11px ' + font; g.textAlign = 'right'; g.textBaseline = 'middle';
    const zTop = m.ztop - r0 * m.dz, zBot = m.ztop - r1 * m.dz;
    for (let z = Math.ceil(zBot / 10) * 10; z <= zTop; z += 10) {
      const y = (zTop - z) / m.dz * ch;
      g.fillText((z > 0 ? '+' : '') + z.toFixed(0), L - 6, y);
      g.fillRect(L - 4, y, 4, 1);
    }
    g.save(); g.translate(12, H / 2); g.rotate(-Math.PI / 2); g.textAlign = 'center';
    g.fillText('Along body (cm, + toward head)', 0, 0); g.restore();
    g.textBaseline = 'alphabetic';
    g.translate(L, 0);
    g.fillStyle = css('--surface-2') || '#f4f4f4'; g.fillRect(0, 0, W, H);
    for (let i = r0; i < r1; i++) for (let j = 0; j < cols; j++) {
      const v = grid[i][j]; if (v <= 0) continue;
      g.fillStyle = colour(v / peak); g.fillRect(j * cw, (i - r0) * ch, cw + 0.5, ch + 0.5);
    }
    g.strokeStyle = css('--border'); g.lineWidth = 1; g.setLineDash([3, 3]);
    g.fillStyle = css('--text-2'); g.font = '11px ' + getComputedStyle(document.body).fontFamily;
    [[0, 'Anterior', 'left'], [0.25, 'Left side', 'center'], [0.5, 'Posterior (back)', 'center'], [0.75, 'Right side', 'center'], [1, 'Anterior', 'right']].forEach(([f, lab, al]) => {
      const x = f * W; g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H); g.stroke(); g.textAlign = al;
      g.fillText(lab + ' · ' + (f * per).toFixed(0) + ' cm', x, H + 15);
    });
    g.textAlign = 'center';
    g.fillText('Around the body, unrolled from the anterior midline (cm of skin surface)', W / 2, H + 36);
    g.setLineDash([]);
    // legend
    const lg = document.getElementById(legendId);
    if (lg) {
      lg.innerHTML = '';
      const bar = document.createElement('div'); bar.className = 'skin-legend-bar';
      bar.style.background = 'linear-gradient(to right,' + RAMP.join(',') + ')';
      const lab = document.createElement('div'); lab.className = 'skin-legend-labels small muted';
      [0, peak / 2, peak].forEach(v => { const s = document.createElement('span'); s.textContent = (v / 1000).toFixed(v >= 10000 ? 1 : 2) + ' Gy'; lab.appendChild(s); });
      lg.append(bar, lab);
    }
    const tip = document.getElementById(tipId);
    cv.addEventListener('mousemove', ev => {
      const rc = cv.getBoundingClientRect(); const x = ev.clientX - rc.left - L, y = ev.clientY - rc.top;
      const j = Math.floor(x / cw), i = Math.floor(y / ch) + r0;
      if (!tip) return;
      if (y > H || j < 0 || j >= cols || i < r0 || i >= r1) { tip.hidden = true; return; }
      const v = grid[i][j], z = m.ztop - (i + 0.5) * m.dz;
      tip.hidden = false;
      tip.textContent = (v / 1000).toFixed(3) + ' Gy · ' + sideName((j + 0.5) * m.dtheta) + ', ' +
        (Math.abs(z) < 1 ? 'at the first beam position' : Math.abs(z).toFixed(0) + ' cm ' + (z > 0 ? 'toward the head' : 'toward the feet'));
      tip.style.left = Math.min(OW - 260, x + L + 12) + 'px'; tip.style.top = (y + 12) + 'px';
    });
    cv.addEventListener('mouseleave', () => { if (tip) tip.hidden = true; });
  };
})();

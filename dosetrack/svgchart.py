"""Small server-side SVG charts for reports that are signed and printed (v0.14).

Every chart has an x axis and a y axis, each titled with the quantity and its unit (Trey's rule). Each mark has a
<title> so hovering shows its value in the browser.
"""

from __future__ import annotations

from markupsafe import Markup, escape

W, H = 640, 260
L, R, T, B = 64, 16, 14, 52
COLORS = ["#1f6fb2", "#e07b39", "#3a9d5d", "#8e5ab5", "#c94f6d", "#5f7d95"]


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1.0
    import math

    e = 10 ** math.floor(math.log10(v))
    for m in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if v <= m * e:
            return m * e
    return 10 * e


def _frame(ymax: float, xtitle: str, ytitle: str, labels: list[str]) -> list[str]:
    pw, ph = W - L - R, H - T - B
    out = [f'<svg viewBox="0 0 {W} {H}" width="100%" style="max-width:{W}px" xmlns="http://www.w3.org/2000/svg" '
           f'font-family="sans-serif" font-size="11" role="img">']
    for i in range(5):
        v = ymax * i / 4
        y = T + ph - ph * i / 4
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}" stroke="#e5e8ec"/>')
        out.append(f'<text x="{L - 6}" y="{y + 4:.1f}" text-anchor="end" fill="#444">{v:g}</text>')
    out.append(f'<line x1="{L}" x2="{L}" y1="{T}" y2="{T + ph}" stroke="#555"/>')
    out.append(f'<line x1="{L}" x2="{W - R}" y1="{T + ph}" y2="{T + ph}" stroke="#555"/>')
    n = max(len(labels), 1)
    step = max(1, (n + 11) // 12)
    for i, lab in enumerate(labels):
        if i % step:
            continue
        x = L + pw * (i + 0.5) / n
        out.append(f'<text x="{x:.1f}" y="{T + ph + 14}" text-anchor="middle" fill="#444">{escape(lab)}</text>')
    out.append(f'<text x="{L + pw / 2:.1f}" y="{H - 8}" text-anchor="middle" fill="#222" font-size="12">'
               f'{escape(xtitle)}</text>')
    out.append(f'<text transform="translate(14 {T + ph / 2:.1f}) rotate(-90)" text-anchor="middle" fill="#222" '
               f'font-size="12">{escape(ytitle)}</text>')
    return out


def bars(labels: list[str], series: dict[str, list[float | None]], xtitle: str, ytitle: str,
         unit: str = "", stacked: bool = True, hrefs: list[str] | None = None) -> Markup:
    pw, ph = W - L - R, H - T - B
    n = max(len(labels), 1)
    tot = [sum((s[i] or 0) for s in series.values()) if stacked else max([(s[i] or 0) for s in series.values()] or [0])
           for i in range(len(labels))]
    ymax = _nice_max(max(tot or [0]))
    out = _frame(ymax, xtitle, ytitle, labels)
    bw = pw / n * 0.7
    k = len(series)
    for i, lab in enumerate(labels):
        base = 0.0
        for j, (name, vals) in enumerate(series.items()):
            v = vals[i] or 0
            if not stacked:
                x = L + pw * i / n + pw / n * 0.15 + bw / k * j
                w = bw / k
                y0 = 0
            else:
                x, w, y0 = L + pw * i / n + pw / n * 0.15, bw, base
            h = ph * v / ymax
            y = T + ph - ph * (y0 + v) / ymax
            rect = (f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" fill="{COLORS[j % 6]}">'
                    f'<title>{escape(lab)}, {escape(name)}: {v:g} {escape(unit)}</title></rect>')
            out.append(f'<a href="{escape(hrefs[i])}">{rect}</a>' if hrefs and hrefs[i] else rect)
            if stacked:
                base += v
    if len(series) > 1:
        out += _legend(list(series))
    out.append("</svg>")
    return Markup("".join(out))


def lines(labels: list[str], series: dict[str, list[float | None]], xtitle: str, ytitle: str, unit: str = "",
          hline: tuple[float, str] | None = None, hrefs: list[str] | None = None) -> Markup:
    pw, ph = W - L - R, H - T - B
    n = max(len(labels), 1)
    vals = [v for s in series.values() for v in s if v is not None] + ([hline[0]] if hline else [])
    ymax = _nice_max(max(vals or [0]) * 1.1)
    out = _frame(ymax, xtitle, ytitle, labels)
    for j, (name, vs) in enumerate(series.items()):
        pts = [(L + pw * (i + 0.5) / n, T + ph - ph * v / ymax, v, labels[i], (hrefs[i] if hrefs else None))
               for i, v in enumerate(vs) if v is not None]
        if len(pts) > 1:
            out.append('<polyline fill="none" stroke="%s" stroke-width="2" points="%s"/>'
                       % (COLORS[j % 6], " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _, _ in pts)))
        for x, y, v, lab, href in pts:
            dot = (f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{COLORS[j % 6]}"><title>{escape(lab)}, '
                   f'{escape(name)}: {v:g} {escape(unit)}</title></circle>')
            out.append(f'<a href="{escape(href)}">{dot}</a>' if href else dot)
    if hline:
        y = T + ph - ph * hline[0] / ymax
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}" stroke="#c62828" stroke-dasharray="5 4"/>')
        out.append(f'<text x="{W - R - 4}" y="{y - 4:.1f}" text-anchor="end" fill="#c62828">{escape(hline[1])}</text>')
    if len(series) > 1:
        out += _legend(list(series))
    out.append("</svg>")
    return Markup("".join(out))


def _legend(names: list[str]) -> list[str]:
    out, x = [], L + 6
    for j, nm in enumerate(names):
        out.append(f'<rect x="{x}" y="{T}" width="10" height="10" fill="{COLORS[j % 6]}"/>'
                   f'<text x="{x + 14}" y="{T + 9}" fill="#333">{escape(nm)}</text>')
        x += 24 + 7 * len(nm)
    return out

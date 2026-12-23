"""Synthetic dose screens (test helper, also used for the demo). Needs Pillow."""
import numpy as np
from PIL import Image, ImageDraw, ImageFont

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"


def ct_screen(rows, total, w=1024, h=768, dark=True, shift=(0, 0)):
    """rows: [(series, type, ctdivol, dlp)] -> grey uint8 image like a CT 'dose report' screen."""
    bg, fg = (0, 220) if dark else (255, 0)
    im = Image.new("L", (w, h), bg)
    d = ImageDraw.Draw(im)
    f = ImageFont.truetype(FONT, 18)
    fb = ImageFont.truetype(FONT, 22)
    dx, dy = shift
    d.text((40 + dx, 30 + dy), "Patient Name: TEST^SCREEN    ID: SCR001    Exam: 4711", font=fb, fill=fg)
    d.text((40 + dx, 80 + dy), "Total DLP:", font=fb, fill=fg)
    d.text((220 + dx, 80 + dy), f"{total:.1f}", font=fb, fill=fg)
    d.text((340 + dx, 80 + dy), "mGy*cm", font=fb, fill=fg)
    y = 140 + dy
    for i, hdr in enumerate(("Series", "Type", "Scan Range", "CTDIvol", "DLP", "Phantom")):
        d.text((40 + dx + [0, 110, 230, 450, 610, 760][i], y), hdr, font=f, fill=fg)
    y += 22
    d.text((450 + dx, y), "mGy", font=f, fill=fg)
    d.text((610 + dx, y), "mGy*cm", font=f, fill=fg)
    for k, (ser, typ, c, dl) in enumerate(rows):
        yy = 200 + dy + 32 * k
        d.text((40 + dx, yy), str(ser), font=f, fill=fg)
        d.text((150 + dx, yy), typ, font=f, fill=fg)
        d.text((230 + dx, yy), f"S{10 + k * 30}-I{400 + k * 20}", font=f, fill=fg)
        d.text((450 + dx, yy), f"{c:.2f}", font=f, fill=fg)
        d.text((610 + dx, yy), f"{dl:.2f}", font=f, fill=fg)
        d.text((760 + dx, yy), "Body 32", font=f, fill=fg)
    return np.array(im, dtype=np.uint8)


CT_REGIONS = [
    {"field": "dlp_total", "kind": "value", "unit": "mGy·cm", "x": 210 / 1024, "y": 74 / 768, "w": 120 / 1024, "h": 36 / 768},
    {"field": "ctdivol", "kind": "column", "unit": "mGy", "x": 440 / 1024, "y": 194 / 768, "w": 140 / 1024, "h": 140 / 768},
    {"field": "dlp", "kind": "column", "unit": "mGy·cm", "x": 600 / 1024, "y": 194 / 768, "w": 140 / 1024, "h": 140 / 768},
]


def xa_screen(kap_ugym2, kar_mgy, ftime="12:34", w=800, h=600):
    im = Image.new("L", (w, h), 30)
    d = ImageDraw.Draw(im)
    f = ImageFont.truetype(FONT, 24)
    d.text((40, 40), "EXAM SUMMARY   TEST^FLUORO", font=f, fill=230)
    d.text((40, 140), "Fluoro time", font=f, fill=230)
    d.text((340, 140), ftime, font=f, fill=230)
    d.text((40, 200), "Dose area product", font=f, fill=230)
    d.text((340, 200), f"{kap_ugym2:.0f}", font=f, fill=230)
    d.text((480, 200), "uGym2", font=f, fill=230)
    d.text((40, 260), "Air Kerma", font=f, fill=230)
    d.text((340, 260), f"{kar_mgy:.1f}", font=f, fill=230)
    d.text((480, 260), "mGy", font=f, fill=230)
    return np.array(im, dtype=np.uint8)


XA_REGIONS = [
    {"field": "fluoro_time", "kind": "value", "unit": "mm:ss", "x": 330 / 800, "y": 134 / 600, "w": 130 / 800, "h": 40 / 600},
    {"field": "kap_total", "kind": "value", "unit": "µGy·m²", "x": 330 / 800, "y": 194 / 600, "w": 130 / 800, "h": 40 / 600},
    {"field": "kar_total", "kind": "value", "unit": "mGy", "x": 330 / 800, "y": 254 / 600, "w": 130 / 800, "h": 40 / 600},
]


BIPLANE_RUNS = [("A", "LAO 30", "CRA 20", 210.5, 1520), ("A", "RAO 15", "CAU 10", 95.2, 730), ("B", "LAO 90", "CRA 0", 160.0, 980),
                ("A", "LAO 30", "CRA 20", 120.3, 860)]


def biplane_screen(runs=BIPLANE_RUNS, w=1000, h=700):
    """Biplane IR exam summary: per-plane totals and a run table with angles (mGy, uGym2)."""
    im = Image.new("L", (w, h), 20)
    d = ImageDraw.Draw(im)
    f = ImageFont.truetype(FONT, 20)
    ka = sum(r[3] for r in runs if r[0] == "A")
    kb = sum(r[3] for r in runs if r[0] == "B")
    pa = sum(r[4] for r in runs if r[0] == "A")
    pb = sum(r[4] for r in runs if r[0] == "B")
    d.text((30, 30), "BIPLANE EXAM SUMMARY   SYNTH^BIPLANE", font=f, fill=235)
    d.text((30, 80), "Plane A  Air Kerma", font=f, fill=235); d.text((330, 80), f"{ka:.1f}", font=f, fill=235); d.text((450, 80), "mGy", font=f, fill=235)
    d.text((30, 115), "Plane A  DAP", font=f, fill=235); d.text((330, 115), f"{pa}", font=f, fill=235); d.text((450, 115), "uGym2", font=f, fill=235)
    d.text((30, 150), "Plane B  Air Kerma", font=f, fill=235); d.text((330, 150), f"{kb:.1f}", font=f, fill=235); d.text((450, 150), "mGy", font=f, fill=235)
    d.text((30, 185), "Plane B  DAP", font=f, fill=235); d.text((330, 185), f"{pb}", font=f, fill=235); d.text((450, 185), "uGym2", font=f, fill=235)
    for x, hd in zip((30, 120, 260, 400, 560), ("Plane", "RAO/LAO", "CRA/CAU", "Kerma mGy", "DAP uGym2")):
        d.text((x, 250), hd, font=f, fill=235)
    for i, (pl, p1, p2, k, dap) in enumerate(runs):
        y = 290 + 34 * i
        d.text((50, y), pl, font=f, fill=235); d.text((120, y), p1, font=f, fill=235); d.text((260, y), p2, font=f, fill=235)
        d.text((400, y), f"{k:.1f}", font=f, fill=235); d.text((560, y), str(dap), font=f, fill=235)
    return np.array(im, dtype=np.uint8)


def _r(field, unit, x, y, w, h, W=1000, H=700):
    return {"field": field, "unit": unit, "x": x / W, "y": y / H, "w": w / W, "h": h / H}


BIPLANE_REGIONS = [_r("kar_a", "mGy", 320, 74, 110, 32), _r("kap_a", "µGy·m²", 320, 109, 110, 32),
                   _r("kar_b", "mGy", 320, 144, 110, 32), _r("kap_b", "µGy·m²", 320, 179, 110, 32),
                   _r("run_plane", "", 40, 284, 60, 140), _r("run_primary", "°", 112, 284, 130, 140),
                   _r("run_secondary", "°", 252, 284, 130, 140), _r("run_kar", "mGy", 392, 284, 140, 140),
                   _r("run_kap", "µGy·m²", 552, 284, 120, 140)]

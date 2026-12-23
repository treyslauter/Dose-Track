"""Rebuild the phantom pictures in dosetrack/web/static/phantom/ (developer tool, not used at run time).

Needs: numpy, scipy, scikit-image, nibabel, and for each sex S in M, F in WORK:
  S_v.npy, S.npz (z, sp, ipp)     whole-body CT, slices head to foot, HU (Visible Human Project, Imaging Data
                                  Commons series "Whole-body CT stitched ..., 0.9375 mm", doi:10.5281/zenodo.24544425)
  seg/S_total.nii.gz              TotalSegmentator "total" (multilabel) of the top ~1 m at 3 mm
  seg/S_body.nii.gz               TotalSegmentator "body" (trunk / extremities) of the whole body at 3 mm
Usage: python tools/build_phantom.py WORK
"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import nibabel as nib
import numpy as np
from scipy import ndimage as nd
from skimage.measure import approximate_polygon, find_contours

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dosetrack.anatomy import _box_blur, ref_height  # noqa: E402
from dosetrack.organdose import organ_extents  # noqa: E402
from dosetrack.screenocr import png_bytes  # noqa: E402

WORK = Path(sys.argv[1])
OUT = Path(__file__).resolve().parents[1] / "dosetrack" / "web" / "static" / "phantom"
PX = 0.125  # cm per pixel
T = dict(spleen=1, kidney_r=2, kidney_l=3, liver=5, stomach=6, thyroid=17, colon=20, bladder=21, prostate=22, heart=51,
         humerus_l=69, humerus_r=70, femur_l=75, femur_r=76, hip_l=77, hip_r=78, brain=90)
SHOW = {"brain": [90], "thyroid": [17], "lung": [10, 11, 12, 13, 14], "heart": [51], "liver": [5], "stomach": [6],
        "kidneys": [2, 3], "colon": [20], "bladder": [21], "prostate": [22]}
# organs the segmentation does not have: ellipses at the dose model's position; (front centres, half width),
# (side centre as a fraction of body depth from the front, half depth)
ELLIPSE = {"eye_lens": ([-3.2, 3.2], 0.5, 0.10, 0.3), "breast": ([-9.0, 9.0], 5.5, 0.12, 3.0),
           "uterus": ([0.0], 2.8, 0.50, 2.5), "ovaries": ([-4.0, 4.0], 1.3, 0.55, 1.2), "testes": ([-1.8, 1.8], 1.5, 0.12, 1.6)}


def load_seg(name):
    a = np.asarray(nib.load(WORK / "seg" / name).dataobj).astype(np.uint8)
    return a[:, :, ::-1].transpose(2, 1, 0)  # z head->foot, y front->back, x patient right->left


def largest(m):
    lab, n = nd.label(m)
    return lab == 1 + np.argmax(nd.sum_labels(m, lab, range(1, n + 1))) if n else m


def tone(p):
    lo, hi = 0.0, float(np.percentile(p[p > p.max() * 0.02], 99.7))
    n = np.clip(p / hi, 0, 1.2)
    n = n + 0.7 * (n - _box_blur(n, 12)) + 0.5 * (n - _box_blur(n, 2))
    return (np.clip(n, 0, 1) ** 0.85 * 255).astype("uint8")


def build(sex):
    v = np.load(WORK / f"{sex}_v.npy", mmap_mode="r")
    sp = float(np.load(WORK / f"{sex}.npz")["sp"]) / 10  # cm; slices are 0.1 cm
    nz, ny, nx = v.shape
    seg, body = load_seg(f"{sex}_total.nii.gz"), load_seg(f"{sex}_body.nii.gz")
    # the patient without table, padding and arms
    trunk_rows = np.where((body == 1).any((1, 2)))[0]
    arm = body == 2  # "extremities" are head, arms and legs: arms are the ones level with the trunk
    arm[: np.where(np.isin(seg, (69, 70)).any((1, 2)))[0].min()] = False
    legs = trunk_rows.max() - 2
    arm[legs - 9:] = False
    solid = nd.binary_closing(body > 0, np.ones((7, 1, 1)))
    solid = nd.gaussian_filter(nd.binary_dilation(largest(solid), iterations=2).astype(np.float32), 0.7)
    near_arm = np.clip(nd.gaussian_filter(nd.binary_dilation(arm, iterations=2).astype(np.float32), (4, 0.8, 0.8)) * 1.3, 0, 1)
    # the upper arms fade out over 8 cm instead of ending in a cut
    area = arm.sum((1, 2))
    top = np.where(area > 0.5 * np.percentile(area[area > 0], 75))[0].min()
    fade = np.clip(1 - (np.arange(len(arm)) - top) / 27, 0, 1)[:, None, None]
    keep = solid * (1 - near_arm * (1 - fade))
    front, side = np.zeros((nz, nx), np.float32), np.zeros((nz, ny), np.float32)
    for i in range(nz):
        k = keep[min(i // 3, len(keep) - 1)]
        w = nd.zoom(k, (ny / k.shape[0], nx / k.shape[1]), order=1)[:ny, :nx]
        hu = v[i].astype(np.float32)
        mu = np.clip(hu / 1000 + 1, 0, 2.6) + 1.2 * np.clip(hu - 150, 0, 1300) / 1000  # a little more bone contrast
        mu[hu < -950] = 0
        mu *= np.clip(w * 1.6 - 0.3, 0, 1)
        if i > legs * 3:  # packing blocks lying on the knees: separate from the leg and denser than tissue
            lab, n = nd.label(nd.binary_opening(hu > -300, iterations=3))
            for c in range(1, n + 1):
                if np.median(hu[lab == c]) > 160:
                    mu[nd.binary_dilation(lab == c, iterations=5)] = 0
        front[i], side[i] = mu.sum(0), mu.sum(1)
    for p in (front, side):  # slices where the CT series were joined: thin lines
        med = nd.median_filter(p, (9, 1))
        bad = np.abs(p - med).mean(1) > 6 * np.median(np.abs(p - med).mean(1)) + 1e-3
        p[bad] = med[bad]
    inside = np.where((front > 1).sum(1) > 20)[0]
    vertex, sole = inside.min(), inside.max()

    # stretch along the body so landmarks land where the dose model has the organs
    ext, h_ref = organ_extents(sex), ref_height(sex)

    def zr(ids):
        r = np.where(np.isin(seg, ids).sum((1, 2)) > 3)[0]
        return (r.min() * 3 - vertex) / 10, ((r.max() + 1) * 3 - vertex) / 10

    got = {o: zr(ids) for o, ids in SHOW.items() if (np.isin(seg, ids)).sum() > 30}
    lm = [("vertex", 0.0, 0.0), ("brain bottom", got["brain"][1], ext["brain"][1]),
          ("lung apex", got["lung"][0], ext["lung"][0]), ("liver top", got["liver"][0], ext["liver"][0]),
          ("kidneys middle", sum(got["kidneys"]) / 2, sum(ext["kidneys"]) / 2),
          ("bladder middle", sum(got["bladder"]) / 2, sum(ext["bladder"]) / 2), ("sole", (sole - vertex) / 10, h_ref)]
    src, dst = [a for _, a, _ in lm], [b for _, _, b in lm]
    assert all(np.diff(src) > 0) and all(np.diff(dst) > 0), lm
    print(sex, "landmarks", [(n, round(a, 1), round(b, 1), ) for n, a, b in lm])
    print(sex, "local stretch", np.round(np.diff(dst) / np.diff(src), 2))
    for o, (a, b) in got.items():
        print(f"  {o:8s} picture {np.interp(a, src, dst):5.1f}-{np.interp(b, src, dst):5.1f}  dose model {ext.get(o)}")

    from scipy.interpolate import PchipInterpolator
    inv = PchipInterpolator(dst, src)  # model cm -> CT cm, smooth and monotone
    fwd_y = np.arange(0, h_ref + 1, PX / 2)
    fwd = lambda c: np.interp(c, inv(np.minimum(fwd_y, h_ref)), fwd_y)  # noqa: E731
    rows = inv(np.minimum(np.arange(0, h_ref, PX) + PX / 2, h_ref)) * 10 + vertex
    mids = {"frontal": None, "lateral": None}
    trunk = slice(vertex + 300, vertex + 800)
    views, polys = {}, {}
    for name, p in (("frontal", front), ("lateral", side)):
        cols = np.where((p > 1.0).sum(0) > 10)[0]
        c = np.where((p[trunk] > 3).sum(0) > 60)[0]
        mids[name] = (c.min() + c.max() + 1) / 2 * sp
        # flatten empty margins, 2 cm border
        x0, x1 = cols.min() * sp - 1.0, (cols.max() + 1) * sp + 1.0
        xs = (np.arange(x0, x1, PX) + PX / 2) / sp - 0.5
        g = np.meshgrid(rows, xs, indexing="ij")
        pic = tone(nd.map_coordinates(nd.gaussian_filter(p, 0.5), g, order=1))
        f = f"{sex.lower()}-{'front' if name == 'frontal' else 'side'}.png"
        (OUT / f).write_bytes(png_bytes(pic))
        proj = {}
        ax = 1 if name == "frontal" else 2
        for o, ids in SHOW.items():
            if o not in got:
                continue
            m = nd.gaussian_filter(np.isin(seg, ids).any(ax).astype(np.float32), 0.8)
            d = ""
            for cnt in find_contours(np.pad(m, 1), 0.5):
                cnt = approximate_polygon(cnt, 0.35)
                if len(cnt) < 5:
                    continue
                y = fwd(((cnt[:, 0] - 0.5) * 3 - vertex) / 10)
                x = (cnt[:, 1] - 0.5) * 0.3 - mids[name]
                d += "M" + "L".join(f"{a:.1f} {b:.1f}" for a, b in zip(x, y)) + "Z"
            proj[o] = d
        for o, (cx, hw, frac, hd) in ELLIPSE.items():
            if o not in ext or (o == "breast" and sex == "M"):
                continue
            a, b = ext[o]
            cy, ry = (a + b) / 2, max((b - a) / 2, 0.4)
            if name == "lateral":
                r = int(np.clip(inv(cy) * 10 + vertex, 0, nz - 1))
                on = np.where(p[r] > 2)[0] * sp - mids[name]
                cx, hw = [on.min() + frac * (on.max() - on.min())], hd
            proj[o] = "".join(f"M{c - hw:.1f} {cy:.1f}a{hw} {ry:.2f} 0 1 0 {2 * hw} 0a{hw} {ry:.2f} 0 1 0 {-2 * hw} 0Z" for c in cx)
        views[name] = {"url": f"/static/phantom/{f}", "left": round(x0 - mids[name], 2), "width": round(pic.shape[1] * PX, 2),
                       "length": round(pic.shape[0] * PX, 2), "organs": proj}
        print("  ", f, pic.shape, (OUT / f).stat().st_size // 1024, "KB")
    return {"landmarks": [[n, round(a, 1), round(b, 1)] for n, a, b in lm], "views": views}


if __name__ == "__main__":
    (OUT / "phantom.json").write_text(json.dumps(dict(zip("MF", ThreadPoolExecutor(2).map(build, "MF")))))

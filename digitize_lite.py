#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""digitize_lite.py -- pure standard-library digitizer (no numpy / matplotlib / PIL).

Same CLI as digitize.py:
    python digitize_lite.py <image.png> <meta.json> <outdir>

Same outputs: data.csv (series,x,y), figure.svg (hand-written, editable text),
result.json ({case_id, result, evidence, status, uncertainties}).

Supported input: 8-bit PNG (grey / RGB / RGBA / grey+alpha), non-interlaced.
If PIL or matplotlib is installed it is not used here; digitize.py is the fast
path when numpy is available.
"""
import json
import math
import os
import struct
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import digitize as D  # reuse meta parsing, colour parsing, plain SVG writer, self-check


# --------------------------------------------------------------------------
# PNG decoding (8-bit, non-interlaced)
# --------------------------------------------------------------------------
def read_png(path):
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError("only PNG is supported without PIL/matplotlib")
    pos = 8
    idat = b""
    w = h = bitd = ctype = None
    inter = 0
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, bitd, ctype, _c, _f, inter = struct.unpack(">IIBBBBB", chunk)
        elif typ == b"IDAT":
            idat += chunk
        elif typ == b"IEND":
            break
    if bitd != 8 or ctype not in (0, 2, 4, 6) or inter:
        raise RuntimeError("unsupported PNG (bit depth %s, colour type %s)" % (bitd, ctype))
    raw = zlib.decompress(idat)
    ch = {0: 1, 2: 3, 4: 2, 6: 4}[ctype]
    stride = w * ch
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        ft = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        if ft == 1:
            for i in range(ch, stride):
                line[i] = (line[i] + line[i - ch]) & 255
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = line[i - ch] if i >= ch else 0
                b = prev[i]
                c = prev[i - ch] if i >= ch else 0
                pa = abs(b - c)
                pb = abs(a - c)
                pc = abs(a + b - 2 * c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 255
        out[y * stride:(y + 1) * stride] = line
        prev = line
    rows = []
    for y in range(h):
        base = y * stride
        row = []
        for x in range(w):
            o = base + x * ch
            if ch == 3:
                row.append((out[o], out[o + 1], out[o + 2]))
            elif ch == 4:
                r, g, b, a = out[o], out[o + 1], out[o + 2], out[o + 3]
                if a < 255:
                    k = a / 255.0
                    r = int(r * k + 255 * (1 - k))
                    g = int(g * k + 255 * (1 - k))
                    b = int(b * k + 255 * (1 - k))
                row.append((r, g, b))
            else:
                v = out[o]
                row.append((v, v, v))
        rows.append(row)
    return w, h, rows


def estimate_bg(rows, W, H):
    k = max(2, int(0.02 * min(H, W)))
    samples = []
    for y in list(range(k)) + list(range(max(0, H - k), H)):
        samples.extend(rows[y][::3])
    for y in range(0, H, 3):
        samples.extend(rows[y][:k])
        samples.extend(rows[y][W - k:])
    if not samples:
        return (255, 255, 255)
    n = len(samples)
    rs = sorted(p[0] for p in samples)
    gs = sorted(p[1] for p in samples)
    bs = sorted(p[2] for p in samples)
    return (rs[n // 2], gs[n // 2], bs[n // 2])


# --------------------------------------------------------------------------
# simple geometry helpers
# --------------------------------------------------------------------------
def group_centers(idx, gap=1):
    if not idx:
        return []
    centers = []
    start = prev = idx[0]
    for v in idx[1:]:
        if v - prev <= gap:
            prev = v
        else:
            centers.append((start + prev) / 2.0)
            start = prev = v
    centers.append((start + prev) / 2.0)
    return centers


def dark_mask(rows, W, H, bg):
    thr = (bg[0] + bg[1] + bg[2]) / 3.0 * 0.72
    dark = []
    for row in rows:
        d = bytearray(W)
        for x in range(W):
            r, g, b = row[x]
            if (r + g + b) < thr * 3 and (max(r, g, b) - min(r, g, b)) < 70:
                d[x] = 1
        dark.append(d)
    return dark


def detect_frame(dark, W, H):
    rsum = [sum(r) for r in dark]
    csum = [0] * W
    for y in range(H):
        r = dark[y]
        for x in range(W):
            if r[x]:
                csum[x] += 1
    hcent = group_centers([y for y in range(H) if rsum[y] >= 0.30 * W], 2)
    vcent = group_centers([x for x in range(W) if csum[x] >= 0.30 * H], 2)
    if len(hcent) >= 2 and len(vcent) >= 2:
        return [int(round(min(vcent))), int(round(max(vcent))),
                int(round(min(hcent))), int(round(max(hcent)))]
    if not hcent and not vcent:
        return None
    xs0, xs1, ys0, ys1 = [], [], [], []
    for y in hcent:
        yi = int(round(y))
        idx = [x for x in range(W) if dark[yi][x]]
        if idx:
            xs0.append(idx[0]); xs1.append(idx[-1]); ys0.append(yi); ys1.append(yi)
    for x in vcent:
        xi = int(round(x))
        idx = [yy for yy in range(H) if dark[yy][xi]]
        if idx:
            ys0.append(idx[0]); ys1.append(idx[-1]); xs0.append(xi); xs1.append(xi)
    if not xs0:
        return None
    return [min(xs0), max(xs1), min(ys0), max(ys1)]


def _tick_len_col(dark, c, y1, H, band, side):
    best = 0
    for off in (-1, 0, 1):
        cc = c + off
        if cc < 0 or cc >= len(dark[0]):
            continue
        n = 0
        if side == "below":
            i = y1 + 1
            while i < H and i < y1 + 1 + band and dark[i][cc]:
                n += 1
                i += 1
        else:
            i = y1 - 1
            while i >= 0 and i >= y1 - band and dark[i][cc]:
                n += 1
                i -= 1
        best = max(best, n)
    return best


def _tick_len_row(dark, r, x0, W, band, side):
    best = 0
    for off in (-1, 0, 1):
        rr = r + off
        if rr < 0 or rr >= len(dark):
            continue
        n = 0
        if side == "left":
            i = x0 - 1
            while i >= 0 and i >= x0 - band and dark[rr][i]:
                n += 1
                i -= 1
        else:
            i = x0 + 1
            while i < W and i < x0 + 1 + band and dark[rr][i]:
                n += 1
                i += 1
        best = max(best, n)
    return best


def detect_ticks(dark, frame, axis, band=14, major_frac=0.65):
    x0, x1, y0, y1 = frame
    H = len(dark)
    W = len(dark[0])
    cand = []
    if axis == "x":
        for side in ("below", "above"):
            if side == "below":
                rows = list(range(min(y1 + 1, H - 1), min(y1 + 1 + band, H)))
            else:
                rows = list(range(max(y0, y1 - band), y1))
            if not rows:
                continue
            cols = []
            for x in range(x0, x1 + 1):
                s = 0
                for yy in rows:
                    if dark[yy][x]:
                        s += 1
                if s >= 3:
                    cols.append(x)
            centers = [c for c in group_centers(cols, 1) if x0 - 3 <= c <= x1 + 3]
            cand.append([(c, _tick_len_col(dark, int(round(c)), y1, H, band, side)) for c in centers])
    else:
        for side in ("left", "right"):
            cols = list(range(max(0, x0 - band), x0)) if side == "left" else list(range(x0 + 1, min(x0 + 1 + band, W)))
            if not cols:
                continue
            rows = []
            for y in range(y0, y1 + 1):
                s = 0
                for xx in cols:
                    if dark[y][xx]:
                        s += 1
                if s >= 3:
                    rows.append(y)
            centers = [r for r in group_centers(rows, 1) if y0 - 3 <= r <= y1 + 3]
            cand.append([(r, _tick_len_row(dark, int(round(r)), x0, W, band, side)) for r in centers])
    best = None
    for lst in cand:
        if len(lst) < 2:
            continue
        lens = [l for _, l in lst]
        mx = max(lens) if lens else 0
        major = [(p, l) for p, l in lst if l >= max(2.0, major_frac * mx)]
        if len(major) < 2:
            major = lst
        if best is None or len(major) > len(best):
            best = major
    if not best:
        return []
    return [float(p) for p, _ in best]


# --------------------------------------------------------------------------
# calibration
# --------------------------------------------------------------------------
def _tvals(vals, scale, base):
    out = []
    for v in vals:
        if scale == "log":
            if v > 0:
                out.append(math.log(v, base))
        else:
            out.append(float(v))
    return out


def fit_axis(px, vals, scale, orient, base=10.0, tol=2.0):
    T = _tvals(vals, scale, base)
    if len(T) < 2 or not px:
        return None
    pxs = sorted(set(float(p) for p in px))
    sign = 1.0 if orient == "x" else -1.0

    def score(a, b):
        matched = {}
        res = []
        for p in pxs:
            bestj = 0
            bestd = 1e18
            for j in range(len(T)):
                d = abs(a + b * T[j] - p)
                if d < bestd:
                    bestd = d
                    bestj = j
            if bestd <= tol:
                matched.setdefault(bestj, []).append(p)
                res.append(bestd)
        return len(matched), (sorted(res)[len(res) // 2] if res else 999.0), matched

    hyps = []
    lim = min(len(pxs), 12)
    for i in range(lim):
        for k in range(i + 1, lim):
            for j in range(len(T)):
                for l in range(len(T)):
                    if j == l:
                        continue
                    den = T[l] - T[j]
                    if abs(den) < 1e-12:
                        continue
                    b = (pxs[k] - pxs[i]) / den
                    if b * sign <= 0:
                        continue
                    a = pxs[i] - b * T[j]
                    nm, med, matched = score(a, b)
                    if nm >= 2:
                        hyps.append((nm, -med, a, b, matched))
    if not hyps:
        return None
    hyps.sort(key=lambda h: (h[0], h[1]), reverse=True)
    seen = set()
    out = []
    for nm, negmed, a, b, matched in hyps:
        key = (round(a, 1), round(b, 3))
        if key in seen:
            continue
        seen.add(key)
        # refine by least squares over matched pairs
        xs_t, ys_p = [], []
        for j, plist in matched.items():
            for p in plist:
                xs_t.append(T[j])
                ys_p.append(p)
        a2, b2 = a, b
        if len(xs_t) >= 2:
            mt = sum(xs_t) / len(xs_t)
            mp = sum(ys_p) / len(ys_p)
            num = sum((x - mt) * (y - mp) for x, y in zip(xs_t, ys_p))
            den = sum((x - mt) ** 2 for x in xs_t)
            if den > 1e-12:
                bb = num / den
                aa = mp - bb * mt
                if bb * sign > 0:
                    a2, b2 = aa, bb
        resid = []
        for j, plist in matched.items():
            for p in plist:
                resid.append(abs(p - (a2 + b2 * T[j])))
        med = sorted(resid)[len(resid) // 2] if resid else 99.0
        if med > max(tol, 3.0) or b2 * sign <= 0:
            continue
        out.append({"a": a2, "b": b2, "scale": scale, "base": base,
                    "n_inlier": nm, "median_resid": med, "tol": tol})
        if len(out) >= 20:
            break
    out.sort(key=lambda c: (c["n_inlier"], -c["median_resid"]), reverse=True)
    return out[0] if out else None


def px_to_value(p, cal):
    if cal is None:
        return float("nan")
    t = (p - cal["a"]) / cal["b"]
    if cal["scale"] == "log":
        return float(cal["base"] ** t)
    return float(t)


def value_to_px(v, cal):
    if cal is None:
        return float("nan")
    if cal["scale"] == "log":
        return cal["a"] + cal["b"] * (math.log(v) / math.log(cal["base"]))
    return cal["a"] + cal["b"] * v


# --------------------------------------------------------------------------
# series extraction
# --------------------------------------------------------------------------
def series_mask(rows, W, H, target, bg, tol=42.0, min_alpha=0.18, min_cos=0.985, box=None):
    """Return dict (x,y)->True for pixels matching the bg->target colour segment."""
    c = target
    br, bgc, bb = bg
    dr, dg, db = c[0] - br, c[1] - bgc, c[2] - bb
    dd = dr * dr + dg * dg + db * db
    if dd < 1e-6:
        return {}
    nd = math.sqrt(dd)
    chroma_t = max(c) - min(c)
    x0, x1, y0, y1 = box if box else (0, W - 1, 0, H - 1)
    m = {}
    for y in range(y0, y1 + 1):
        row = rows[y]
        for x in range(x0, x1 + 1):
            r, g, b = row[x]
            ar, ag, ab = r - br, g - bgc, b - bb
            t = (ar * dr + ag * dg + ab * db) / dd
            if t < min_alpha:
                continue
            if t > 1.0:
                t = 1.0
            pr, pg, pb = br + t * dr, bgc + t * dg, bb + t * db
            dist = math.sqrt((r - pr) ** 2 + (g - pg) ** 2 + (b - pb) ** 2)
            if dist > tol:
                continue
            if chroma_t >= 25:
                na = math.sqrt(ar * ar + ag * ag + ab * ab)
                if na > 1e-9:
                    cs = (ar * dr + ag * dg + ab * db) / (na * nd)
                    if cs < min_cos:
                        continue
            m[(x, y)] = True
    return m


def components(mask):
    """Connected components (4-neighbour BFS) -> list of list of (x, y)."""
    seen = set()
    comps = []
    for p in list(mask.keys()):
        if p in seen:
            continue
        stack = [p]
        seen.add(p)
        comp = []
        while stack:
            x, y = stack.pop()
            comp.append((x, y))
            for q in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if q in mask and q not in seen:
                    seen.add(q)
                    stack.append(q)
        comps.append(comp)
    return comps


def clean_line_mask(mask, frame):
    x0, x1, y0, y1 = frame
    pw = x1 - x0 + 1
    comps = components(mask)
    if not comps:
        return mask
    areas = [len(c) for c in comps]
    amax = max(areas)
    keep = {}
    for comp, a in zip(comps, areas):
        xs = [p[0] for p in comp]
        ys = [p[1] for p in comp]
        w = max(xs) - min(xs) + 1
        h = max(ys) - min(ys) + 1
        if (h <= 8 and w <= 0.3 * pw) or a < 0.02 * amax:
            continue
        for p in comp:
            keep[p] = True
    return keep or mask


def rdp(points, eps):
    """Ramer-Douglas-Peucker on (x, y) tuples; returns kept indices."""
    n = len(points)
    if n < 3:
        return list(range(n))
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i0, i1 = stack.pop()
        if i1 <= i0 + 1:
            continue
        ax, ay = points[i0]
        bx, by = points[i1]
        dx, dy = bx - ax, by - ay
        norm = math.hypot(dx, dy)
        best = -1.0
        bj = -1
        for k in range(i0 + 1, i1):
            px, py = points[k]
            if norm < 1e-12:
                d = math.hypot(px - ax, py - ay)
            else:
                d = abs(dx * (py - ay) - dy * (px - ax)) / norm
            if d > best:
                best = d
                bj = k
        if best > eps and bj > 0:
            keep[bj] = True
            stack.append((i0, bj))
            stack.append((bj, i1))
    return [i for i in range(n) if keep[i]]


def simplify(pts, eps=0.002):
    if len(pts) < 9:
        return pts
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    xmin, xmax = min(xs), max(xs)
    ymin, ymax = min(ys), max(ys)
    sx = (xmax - xmin) or 1.0
    sy = (ymax - ymin) or 1.0
    norm = [((x - xmin) / sx, (y - ymin) / sy) for x, y in pts]
    idx = rdp(norm, eps)
    return [pts[i] for i in idx]


def extract_line(mask, frame, calx, caly):
    x0, x1, y0, y1 = frame
    cols = {}
    for (x, y) in mask:
        cols.setdefault(x, []).append(y)
    pts = []
    prev_y = None
    for x in range(x0 + 1, x1):
        ys = sorted(cols.get(x, []))
        if not ys:
            continue
        runs = []
        start = prev = ys[0]
        for v in ys[1:]:
            if v - prev <= 2:
                prev = v
            else:
                runs.append((start, prev))
                start = prev = v
        runs.append((start, prev))
        centers = [(r[0] + r[1]) / 2.0 for r in runs]
        lengths = [r[1] - r[0] + 1 for r in runs]
        if prev_y is None:
            j = max(range(len(centers)), key=lambda k: lengths[k])
        else:
            j = min(range(len(centers)), key=lambda k: abs(centers[k] - prev_y))
        yc = centers[j]
        prev_y = yc
        pts.append((px_to_value(x, calx), px_to_value(yc, caly)))
    return pts


def extract_bars(mask, frame, calx, caly):
    x0, x1, y0, y1 = frame
    comps = components(mask)
    bars = []
    for comp in comps:
        if len(comp) < 12:
            continue
        ys = [p[1] for p in comp]
        xs = [p[0] for p in comp]
        ymin, ymax = min(ys), max(ys)
        if ymax - ymin < 2:
            continue
        cnt = {}
        for y in ys:
            cnt[y] = cnt.get(y, 0) + 1
        widths = sorted(cnt.values())
        med = widths[len(widths) // 2]
        rows_sorted = sorted(cnt.keys())
        wide = [r for r in rows_sorted if cnt[r] >= max(1, 0.5 * med)]
        top, bot = wide[0], wide[-1]
        bars.append({"xl": min(xs), "xr": max(xs), "top": top, "bot": bot})
    if not bars:
        return []
    baseline = None
    if caly and caly["scale"] != "log":
        try:
            p0 = value_to_px(0.0, caly)
            if y0 - 2 <= p0 <= y1 + 2:
                baseline = p0
        except Exception:
            baseline = None
    if baseline is None:
        baseline = float(y1)
    tol = max(3.0, 0.02 * (y1 - y0))
    out = []
    for b in bars:
        if not (abs(b["bot"] - baseline) <= tol or abs(b["top"] - baseline) <= tol
                or (b["top"] < baseline < b["bot"])):
            continue
        if b["top"] < baseline - 2:
            val = px_to_value(b["top"], caly)
        elif b["bot"] > baseline + 2:
            val = px_to_value(b["bot"], caly)
        else:
            val = 0.0
        xc = (b["xl"] + b["xr"]) / 2.0
        out.append({"x": px_to_value(xc, calx), "y": float(val),
                    "width": abs((b["xr"] - b["xl"] + 1) / calx["b"]) if calx and abs(calx["b"]) > 1e-12 else None})
    out.sort(key=lambda d: d["x"])
    return out


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(argv):
    if len(argv) != 4:
        sys.stderr.write("usage: digitize_lite.py <image> <meta.json> <outdir>\n")
        return 2
    img_path, meta_path, outdir = argv[1], argv[2], argv[3]
    os.makedirs(outdir, exist_ok=True)
    csv_path = os.path.join(outdir, "data.csv")
    svg_path = os.path.join(outdir, "figure.svg")
    res_path = os.path.join(outdir, "result.json")

    unc = []
    try:
        meta = D.load_meta(meta_path)
    except Exception as e:
        meta = D.normalize_meta({})
        unc.append("meta parse error: %s" % e)

    try:
        W, H, rows = read_png(img_path)
    except Exception as e:
        D.write_result(res_path, {"case_id": meta.get("case_id"), "result": {}, "evidence": [],
                                  "status": "failed", "uncertainties": ["cannot read image: %s" % e]})
        return 1

    bg = estimate_bg(rows, W, H)
    dark = dark_mask(rows, W, H, bg)
    frame = detect_frame(dark, W, H)
    if frame is None:
        unc.append("no plot frame detected")
        D.write_result(res_path, {"case_id": meta.get("case_id"), "result": {}, "evidence": [],
                                  "status": "failed", "uncertainties": unc})
        return 1
    x0, x1, y0, y1 = frame

    tick_px_x = meta["x"].get("tick_px") or detect_ticks(dark, frame, "x")
    tick_px_y = meta["y"].get("tick_px") or detect_ticks(dark, frame, "y")
    xticks = meta["x"].get("ticks")
    yticks = meta["y"].get("ticks")

    calx = None
    if tick_px_x and xticks:
        calx = fit_axis(tick_px_x, xticks, "linear", "x")
    if calx is None:
        lo, hi = (meta["x"]["limits"] if meta["x"].get("limits") else
                  ((min(xticks), max(xticks)) if xticks else (0.0, float(x1 - x0))))
        b = (x1 - x0) / (hi - lo) if hi != lo else 1.0
        calx = {"a": float(x0) - b * lo, "b": b, "scale": "linear", "base": 10,
                "n_inlier": 2, "median_resid": None, "tol": None}
        unc.append("x calibration used frame edges + meta/ticks range")

    yscale = meta["y"]["scale"]
    caly = None
    if yscale == "log":
        base = meta["y"].get("base") or 10
        if tick_px_y and yticks:
            caly = fit_axis(tick_px_y, yticks, "log", "y", base=base)
        if caly is None:
            lo, hi = (meta["y"]["limits"] if meta["y"].get("limits") else
                      ((min(yticks), max(yticks)) if yticks else (1.0, 1e3)))
            lo = max(lo, 1e-12)
            bb = -(y1 - y0) / (math.log10(hi) - math.log10(lo))
            caly = {"a": y1 - bb * math.log10(lo), "b": bb, "scale": "log", "base": 10,
                    "n_inlier": 2, "median_resid": None, "tol": None}
            unc.append("y log calibration used frame edges + limits")
    elif yscale == "proportional":
        caly = {"a": float(y1), "b": -float(y1 - y0), "scale": "linear", "base": 10,
                "n_inlier": 2, "median_resid": 0.0, "tol": None}
        unc.append("proportional y axis: height ratio [0,1] used")
    else:
        if tick_px_y and yticks:
            caly = fit_axis(tick_px_y, yticks, "linear", "y")
        if caly is None:
            lo, hi = (meta["y"]["limits"] if meta["y"].get("limits") else
                      ((min(yticks), max(yticks)) if yticks else (0.0, float(y1 - y0))))
            b = -(y1 - y0) / (hi - lo) if hi != lo else -1.0
            caly = {"a": y1 - b * lo, "b": b, "scale": "linear", "base": 10,
                    "n_inlier": 2, "median_resid": None, "tol": None}
            unc.append("y calibration used frame edges + meta/ticks range")

    # colours: fallback to dominant colours if meta has none
    if any(s.get("color") is None for s in meta["series"]):
        counts = {}
        for y in range(y0, y1 + 1, 2):
            for x in range(x0, x1 + 1, 2):
                r, g, b = rows[y][x]
                if max(r, g, b) - min(r, g, b) > 40:
                    key = (r // 16, g // 16, b // 16)
                    c0 = counts.get(key)
                    if c0 is None:
                        counts[key] = [r, g, b, 1]
                    else:
                        c0[0] += r; c0[1] += g; c0[2] += b; c0[3] += 1
        ranked = sorted(counts.values(), key=lambda c: -c[3])
        det = []
        for c in ranked:
            col = (c[0] // c[3], c[1] // c[3], c[2] // c[3])
            if all((col[0] - d[0]) ** 2 + (col[1] - d[1]) ** 2 + (col[2] - d[2]) ** 2 > 60 ** 2 for d in det):
                det.append(col)
            if len(det) >= len(meta["series"]):
                break
        for s in meta["series"]:
            if s.get("color") is None and det:
                s["color"] = det.pop(0)
                unc.append("series %s colour missing in meta; auto-detected %s" % (s.get("name"), D.color_to_hex(s["color"])))

    series_out = []
    rows_out = []
    for s in meta["series"]:
        col = s.get("color")
        if col is None:
            unc.append("series %s has no color; skipped" % s.get("name"))
            continue
        raw = series_mask(rows, W, H, col, bg, box=frame)
        if not raw:
            unc.append("series %s: no pixels matched" % s.get("name"))
            series_out.append({"name": s.get("name"), "type": s.get("type") or "line",
                               "color": D.color_to_hex(col), "points": [], "bars": []})
            continue
        stype = s.get("type") or "line"
        if stype == "bar":
            bars = extract_bars(raw, frame, calx, caly)
            series_out.append({"name": s.get("name"), "type": "bar", "color": D.color_to_hex(col), "bars": bars})
            for b in bars:
                rows_out.append((s.get("name"), b["x"], b["y"]))
        else:
            m2 = clean_line_mask(raw, frame)
            pts = simplify(extract_line(m2, frame, calx, caly))
            series_out.append({"name": s.get("name"), "type": "line", "color": D.color_to_hex(col), "points": pts})
            for (x, y) in pts:
                rows_out.append((s.get("name"), x, y))

    order = {}
    for k, s in enumerate(meta["series"]):
        order[s.get("name")] = k
    rows_out.sort(key=lambda r: (order.get(r[0], 999), r[1]))
    D.write_csv(csv_path, rows_out)

    if meta["x"].get("limits"):
        xlim = meta["x"]["limits"]
    else:
        xlim = sorted([px_to_value(x0, calx), px_to_value(x1, calx)])
    if meta["y"].get("limits"):
        ylim = meta["y"]["limits"]
    elif yscale == "proportional":
        ylim = [0.0, 1.0]
    else:
        ylim = sorted([px_to_value(y1, caly), px_to_value(y0, caly)])

    try:
        D.draw_svg_plain(svg_path, W, H, frame, meta, series_out, xlim, ylim)
    except Exception as e:
        unc.append("svg redraw error: %s" % e)

    chk = D.check_svg(svg_path, [s["name"] for s in series_out])
    ok = bool(chk.get("ok")) and len(rows_out) > 0
    out = {
        "case_id": meta.get("case_id"),
        "result": {
            "data_csv": "data.csv", "figure_svg": "figure.svg",
            "series": [{"name": s["name"], "type": s["type"],
                        "n_points": len(s.get("points") or s.get("bars") or [])} for s in series_out],
            "xlim": [float(v) for v in xlim], "ylim": [float(v) for v in ylim],
            "n_rows": len(rows_out),
            "calibration": {"x": calx, "y": caly},
            "self_check": chk,
            "diagnostics": {"frame_px": frame, "tick_px_x": tick_px_x, "tick_px_y": tick_px_y,
                            "engine": "digitize_lite (stdlib only)"},
        },
        "evidence": [{"kind": "engine", "detail": "digitize_lite.py (pure standard library)"}],
        "status": "success" if ok else "partial",
        "uncertainties": unc,
    }
    D.write_result(res_path, out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

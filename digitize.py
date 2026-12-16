#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""digitize.py -- recover data from a curve/bar figure image and redraw an editable SVG.

Usage:
    python digitize.py <image> <meta.json> <outdir>

Outputs (in <outdir>):
    data.csv     header: series,x,y
    figure.svg   editable vector redraw (text as <text>, data as vector paths)
    result.json  machine readable summary

Design notes
------------
* meta.json schema may vary; a defensive parser normalizes common key names.
* Axes: x is linear; y may be linear, log (any base), or proportional to the
  plot-box height.  Calibration: detect the plot frame (long dark lines),
  detect tick marks (short perpendicular segments around the frame), then fit
  pixel <-> value with a robust two-point (RANSAC-style) fit in transform
  space.  If meta supplies explicit pixel ticks or limits, they are honored.
* Series separated by color (background-to-target color segment distance so
  anti-aliased / semi-transparent pixels are handled), legend / text noise
  removed, then per-column run selection with temporal continuity.
* Redraw uses ONLY meta + recovered data as ground truth (no default margins,
  no automatic formatters, no mathtext) and sets svg.fonttype='none' so that
  text stays editable.
"""
import sys
import os
import json
import math
import re

try:
    import numpy as np
    _HAVE_NP = True
except Exception:  # pragma: no cover
    np = None
    _HAVE_NP = False

try:
    from PIL import Image, ImageOps
except Exception:  # pragma: no cover
    Image = None

# ---------------------------------------------------------------------------
# matplotlib: use a writable config dir (sandboxes often have a read-only
# HOME) and degrade gracefully when matplotlib is not installed at all.
# ---------------------------------------------------------------------------
_HAVE_MPL = False
mpl = None
Figure = None
try:
    import tempfile as _tempfile
    _cfg = os.path.join(_tempfile.gettempdir(), "mplconfig_digitize")
    try:
        os.makedirs(_cfg, exist_ok=True)
        os.environ.setdefault("MPLCONFIGDIR", _cfg)
        if not os.access(_cfg, os.W_OK):
            os.environ["MPLCONFIGDIR"] = _cfg
    except Exception:
        pass
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib as mpl
    from matplotlib.figure import Figure
    _HAVE_MPL = True
except Exception:  # pragma: no cover
    _HAVE_MPL = False
    mpl = None
    Figure = None

try:
    from scipy import ndimage as _ndi
    _HAVE_SCIPY = True
except Exception:  # pragma: no cover
    _ndi = None
    _HAVE_SCIPY = False


# --------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------
def _as_float(v, default=None):
    try:
        if isinstance(v, str):
            s = v.strip().replace(",", "")
            s = s.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
            if s.startswith("-") is False and s.startswith("+") is False:
                pass
            return float(s)
        return float(v)
    except Exception:
        return default


def parse_num_token(tok):
    """Parse numbers like '1e3', '10^3', '10³', '1,000', '10^-3'."""
    if isinstance(tok, (int, float, np.floating, np.integer)):
        return float(tok)
    s = str(tok).strip().replace(",", "").replace("\u2212", "-")
    sup = {"\u2070": "0", "\u00b9": "1", "\u00b2": "2", "\u00b3": "3", "\u2074": "4",
           "\u2075": "5", "\u2076": "6", "\u2077": "7", "\u2078": "8", "\u2079": "9",
           "\u207b": "-"}
    if any(c in sup for c in s):
        s2 = "".join(sup.get(c, c) for c in s)
        m = re.match(r"^10\s*\^?\s*(-?\d+)$", s2)
        if m:
            return float(10.0 ** int(m.group(1)))
    m = re.match(r"^10\s*\^\s*(-?\d+(?:\.\d+)?)$", s)
    if m:
        return 10.0 ** float(m.group(1))
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*[x\u00d7*]\s*10\s*\^\s*(-?\d+)$", s)
    if m:
        return float(m.group(1)) * 10.0 ** int(m.group(2))
    m = re.match(r"^(-?\d+(?:\.\d+)?)\s*[eE]\s*([+-]?\d+)$", s)
    if m:
        return float(m.group(1)) * 10.0 ** int(m.group(2))
    f = _as_float(s)
    return f


def parse_color(val):
    """Return (r,g,b) 0-255 tuple or None."""
    if val is None:
        return None
    if isinstance(val, dict):
        for k in ("hex", "color", "colour", "value"):
            if k in val:
                return parse_color(val[k])
        if all(k in val for k in ("r", "g", "b")):
            nums = [float(val["r"]), float(val["g"]), float(val["b"])]
            if max(nums) <= 1.0:
                nums = [n * 255 for n in nums]
            return tuple(int(round(max(0, min(255, n)))) for n in nums)
        return None
    if isinstance(val, (list, tuple)) and len(val) >= 3:
        try:
            nums = [float(x) for x in val[:3]]
        except Exception:
            return None
        if max(nums) <= 1.0:
            nums = [n * 255 for n in nums]
        return tuple(int(round(max(0, min(255, n)))) for n in nums)
    s = str(val).strip()
    if not s:
        return None
    if s.startswith("#"):
        h = s[1:]
        if len(h) in (3, 4):
            h = "".join(c * 2 for c in h[:3])
        if len(h) >= 6:
            try:
                return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
            except Exception:
                return None
    if s.lower().startswith("rgb"):
        nums = re.findall(r"[\d.]+", s)
        if len(nums) >= 3:
            a = [float(x) for x in nums[:3]]
            if max(a) <= 1.0:
                a = [x * 255 for x in a]
            return tuple(int(round(max(0, min(255, x)))) for x in a)
    try:
        from matplotlib.colors import to_rgb
        r, g, b = to_rgb(s)
        return (int(round(r * 255)), int(round(g * 255)), int(round(b * 255)))
    except Exception:
        return None


def color_to_hex(c):
    if c is None:
        return None
    return "#%02x%02x%02x" % (int(c[0]), int(c[1]), int(c[2]))


# --------------------------------------------------------------------------
# meta.json defensive parsing
# --------------------------------------------------------------------------
X_KEYS = {"x", "x_axis", "xaxis", "xaxis_", "x_axis_", "horizontal_axis", "x-axis"}
Y_KEYS = {"y", "y_axis", "yaxis", "yaxis_", "y_axis_", "vertical_axis", "y-axis"}
CONT_KEYS = ("meta", "metadata", "chart", "spec", "figure", "config", "case", "data")


def _iter_dicts(obj, depth=0, maxdepth=6):
    """Yield every dict nested inside obj (breadth limited)."""
    if depth > maxdepth:
        return
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            if isinstance(v, (dict, list)):
                yield from _iter_dicts(v, depth + 1, maxdepth)
    elif isinstance(obj, list):
        for v in obj[:50]:
            if isinstance(v, (dict, list)):
                yield from _iter_dicts(v, depth + 1, maxdepth)


def _first_key(d, keys):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    # case-insensitive fallback
    lower = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in lower and lower[k.lower()] not in (None, ""):
            return lower[k.lower()]
    return None


def _scale_of(axis_dict):
    for k in ("scale", "axis_scale", "axis_type", "type", "transform", "mode"):
        v = axis_dict.get(k)
        if isinstance(v, str) and v.strip():
            s = v.strip().lower()
            if "log" in s or "ln" == s:
                return "log", _log_base(s)
            if "prop" in s or "norm" in s or "fraction" in s or "relative" in s or "height" in s or "percent" in s or "比例" in s or "归一" in s:
                return "proportional", 10
            if "lin" in s or "arith" in s or "线性" in s:
                return "linear", 10
    for k in ("log", "is_log", "log_scale", "semilog", "logarithmic"):
        v = axis_dict.get(k)
        if isinstance(v, bool) and v:
            return "log", 10
        if isinstance(v, str) and v.strip().lower() in ("true", "yes", "1", "log"):
            return "log", 10
    return None, 10


def _log_base(s):
    s = s.lower()
    m = re.search(r"log\s*_?\s*(\d+)", s)
    if m:
        return int(m.group(1))
    if "log2" in s or "log_2" in s or s.strip() == "lb":
        return 2
    if "ln" == s.strip() or "natural" in s:
        return math.e
    return 10


def _extract_axis(ad, which):
    nd = {}
    lab = _first_key(ad, ["label", "name", "title", "axis_label", "axis_name", "text", "unit_label"])
    nd["label"] = str(lab) if lab is not None else None
    scale, base = _scale_of(ad)
    nd["scale_raw"] = scale
    nd["base"] = base
    # explicit base
    for k in ("base", "log_base", "logbase"):
        if k in ad:
            b = _as_float(ad[k])
            if b and b > 1:
                nd["base"] = b
    # ticks
    ticks = None
    labels = None
    tick_px = None
    for k in ("ticks", "tick_values", "tickvalues", "major_ticks", "majorTicks", "tick"):
        v = ad.get(k)
        if isinstance(v, dict):
            v = v.get("major", v.get("values", v.get("ticks")))
        if v is not None:
            ticks = v
            break
    for k in ("tick_labels", "ticklabels", "tickLabels", "labels", "tick_text"):
        v = ad.get(k)
        if v is not None:
            labels = v
            break
    for k in ("tick_px", "tick_pixels", "tick_positions", "pixel_ticks", "ticks_px", "tick_pixels_px"):
        v = ad.get(k)
        if v is not None:
            tick_px = v
            break
    # ticks may be list of dicts {value, label, pixel}
    if isinstance(ticks, list) and ticks and isinstance(ticks[0], dict):
        vals, labs, pxs = [], [], []
        for t in ticks:
            vv = _first_key(t, ["value", "val", "tick", "v", "t"])
            labs.append(str(_first_key(t, ["label", "text", "name"])) if _first_key(t, ["label", "text", "name"]) is not None else None)
            vals.append(vv)
            px = _first_key(t, ["pixel", "px", "pos", "position"])
            if px is not None:
                pxs.append(px)
        ticks = vals
        if labels is None:
            labels = labs if any(x is not None for x in labs) else None
        if tick_px is None and pxs:
            tick_px = pxs
    if isinstance(ticks, str):
        ticks = re.split(r"[,;]\s*", ticks)
    tvals = []
    if ticks is not None:
        for t in ticks:
            f = parse_num_token(t)
            if f is not None:
                tvals.append(float(f))
    if tick_px is not None:
        tp = []
        for p in tick_px:
            f = _as_float(p)
            if f is not None:
                tp.append(f)
        tick_px = tp if tp else None
    nd["ticks"] = tvals if tvals else None
    nd["tick_labels"] = [str(x) for x in labels] if labels else None
    nd["tick_px"] = tick_px
    # limits
    lim = None
    for k in ("limits", "lim", "range", "axis_range", "limits_"):
        v = ad.get(k)
        if v is not None:
            lim = v
            break
    if lim is None and ("min" in ad and "max" in ad):
        lim = [ad.get("min"), ad.get("max")]
    if isinstance(lim, dict):
        lim = [lim.get("min"), lim.get("max")]
    if isinstance(lim, (list, tuple)) and len(lim) == 2:
        lo, hi = _as_float(lim[0]), _as_float(lim[1])
        if lo is not None and hi is not None and hi > lo:
            nd["limits"] = [lo, hi]
        else:
            nd["limits"] = None
    else:
        nd["limits"] = None
    # pixel bbox / edges (optional)
    nd["tick_px"] = tick_px
    return nd


def normalize_meta(obj):
    """Return a normalized meta dict (always succeeds; warnings recorded)."""
    w = []
    root = obj
    if isinstance(obj, list):
        if len(obj) == 1:
            root = obj[0]
        else:
            root = obj[0] if obj else {}
            w.append("meta is a list; using first element")
    if not isinstance(root, dict):
        root = {}
        w.append("meta is not a dict; using defaults")

    # unwrap container if the content lives inside e.g. {"meta": {...}}
    cand = root
    if not any(k in root for k in X_KEYS | Y_KEYS | {"axes", "series", "x", "y"}):
        for ck in CONT_KEYS:
            v = root.get(ck)
            if isinstance(v, dict) and any(k in v for k in X_KEYS | Y_KEYS | {"axes", "series", "x", "y"}):
                cand = v
                break

    # find axis dicts
    ax_x = ax_y = None
    axes_obj = None
    for k in ("axes", "axis"):
        if isinstance(cand.get(k), dict):
            axes_obj = cand[k]
            break
        if isinstance(cand.get(k), list) and len(cand.get(k)) == 2 and all(isinstance(e, dict) for e in cand[k]):
            axes_obj = cand[k]
            break
    if isinstance(axes_obj, dict) and ("x" in axes_obj or "y" in axes_obj):
        ax_x = axes_obj.get("x")
        ax_y = axes_obj.get("y")
    elif isinstance(axes_obj, list):
        ax_x, ax_y = axes_obj[0], axes_obj[1]
    if ax_x is None:
        for d in _iter_dicts(cand, 0, 4):
            for k, v in d.items():
                if str(k).lower() in X_KEYS and isinstance(v, dict) and ax_x is None:
                    ax_x = v
                if str(k).lower() in Y_KEYS and isinstance(v, dict) and ax_y is None:
                    ax_y = v
    ax_x = ax_x if isinstance(ax_x, dict) else {}
    ax_y = ax_y if isinstance(ax_y, dict) else {}

    nx = _extract_axis(ax_x, "x")
    ny = _extract_axis(ax_y, "y")

    # default scales
    if nx["scale_raw"] is None:
        nx["scale"] = "linear"
    else:
        nx["scale"] = nx["scale_raw"]
    if ny["scale_raw"] is None:
        ny["scale"] = "linear"
    else:
        ny["scale"] = ny["scale_raw"]

    # chart type
    ctype = None
    for k in ("chart_type", "chart", "plot_type", "kind", "type", "chartType"):
        v = cand.get(k)
        if isinstance(v, str) and v.strip():
            ctype = v.strip().lower()
            break

    # series
    s_raw = None
    for k in ("series", "datasets", "lines", "bars", "items", "data_series", "series_list"):
        if k in cand and cand[k] not in (None, "", []):
            s_raw = cand[k]
            break
    series = []
    if isinstance(s_raw, dict):
        # either {name: {..}} or parallel dict
        if "names" in s_raw or "labels" in s_raw:
            pass
        else:
            for nm, vv in s_raw.items():
                if isinstance(vv, dict):
                    c = parse_color(_first_key(vv, ["color", "colour", "hex", "line_color", "fill", "fillcolor", "stroke"]))
                    t = _first_key(vv, ["type", "chart_type", "kind", "plot_type", "mode", "style"])
                    series.append({"name": str(nm), "color": c, "type": str(t).lower() if isinstance(t, str) else None})
    if isinstance(s_raw, list):
        for e in s_raw:
            if isinstance(e, dict):
                nm = _first_key(e, ["name", "label", "title", "series_name", "id", "key"])
                c = parse_color(_first_key(e, ["color", "colour", "hex", "line_color", "fill", "fillcolor", "stroke"]))
                t = _first_key(e, ["type", "chart_type", "kind", "plot_type", "mode", "style"])
                series.append({"name": str(nm) if nm is not None else "series_%d" % (len(series) + 1),
                               "color": c, "type": str(t).lower() if isinstance(t, str) else None})
            elif isinstance(e, (list, tuple)) and len(e) >= 1:
                series.append({"name": str(e[0]), "color": None, "type": None})
    if not series:
        # names/colors parallel arrays
        names = _first_key(cand, ["names", "labels", "series_names"])
        cols = _first_key(cand, ["colors", "palette", "series_colors"])
        if isinstance(names, list):
            for i, nm in enumerate(names):
                c = parse_color(cols[i]) if isinstance(cols, list) and i < len(cols) else None
                series.append({"name": str(nm), "color": c, "type": None})
    for i, s in enumerate(series):
        if s.get("type"):
            ts = s["type"]
            if "bar" in ts or "column" in ts:
                s["type"] = "bar"
            elif "line" in ts or "curve" in ts or "poly" in ts:
                s["type"] = "line"
            else:
                s["type"] = None
        if s["type"] is None and ctype:
            s["type"] = "bar" if ("bar" in ctype or "column" in ctype) else ("line" if "line" in ctype or "curve" in ctype else None)

    case_id = None
    for k in ("case_id", "caseId", "task_id", "id", "case"):
        v = cand.get(k, root.get(k))
        if isinstance(v, (str, int)) and str(v).strip():
            case_id = str(v)
            break

    out = {
        "case_id": case_id,
        "chart_type": ctype,
        "x": nx, "y": ny,
        "series": series,
        "warnings": w,
        "raw_keys": sorted([str(k) for k in cand.keys()])[:40],
        "output_contract": root.get("output_contract") or cand.get("output_contract"),
    }
    return out


def load_meta(path):
    raw = None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                raw = json.load(f)
            break
        except Exception:
            continue
    if raw is None:
        return normalize_meta({})
    return normalize_meta(raw)


# --------------------------------------------------------------------------
# image utilities
# --------------------------------------------------------------------------
def _read_png_pure(path):
    """Minimal pure-python PNG reader (8-bit, non-interlaced, grey/RGB/RGBA)."""
    import struct
    import zlib
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise RuntimeError("not a PNG file and PIL/matplotlib are unavailable")
    pos = 8
    idat = b""
    w = h = bitd = ctype = None
    inter = 0
    pf = None
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, bitd, ctype, _comp, _filt, inter = struct.unpack(">IIBBBBB", chunk)
        elif typ == b"IDAT":
            idat += chunk
        elif typ == b"PLTE":
            pf = chunk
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
    arr = np.frombuffer(bytes(out), dtype=np.uint8).reshape(h, w, ch)
    if ctype == 0:
        arr = np.repeat(arr, 3, axis=2)
    elif ctype == 4:
        arr = np.repeat(arr[..., :1], 3, axis=2)
    elif ctype == 6:
        arr = arr[..., :3]
    return np.ascontiguousarray(arr, dtype=np.uint8)


def load_image_rgb(path):
    if Image is None:
        # fallback 1: matplotlib's image reader (float 0..1 or uint8)
        if _HAVE_MPL:
            try:
                import matplotlib.image as mpimg
                arr = np.asarray(mpimg.imread(path))
                if arr.ndim == 2:
                    arr = np.stack([arr] * 3, axis=-1)
                if arr.dtype.kind == "f":
                    arr = np.clip(arr[..., :3] * 255.0, 0, 255).astype(np.uint8)
                else:
                    arr = arr[..., :3].astype(np.uint8)
                return arr
            except Exception:
                pass
        # fallback 2: pure-python PNG decoder
        return _read_png_pure(path)
    im = Image.open(path)
    try:
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        arr = np.asarray(im).astype(np.float32)
        alpha = arr[..., 3:4] / 255.0
        rgb = arr[..., :3]
        bg = estimate_bg(rgb, alpha)
        rgb = rgb * alpha + bg * (1 - alpha)
        return np.clip(rgb, 0, 255).astype(np.uint8)
    return np.asarray(im.convert("RGB")).astype(np.uint8)


def estimate_bg(rgb, alpha=None):
    H, W = rgb.shape[:2]
    k = max(2, int(0.02 * min(H, W)))
    border = np.concatenate([
        rgb[:k].reshape(-1, 3), rgb[-k:].reshape(-1, 3),
        rgb[:, :k].reshape(-1, 3), rgb[:, -k:].reshape(-1, 3)])
    if alpha is not None:
        a = np.concatenate([alpha[:k].reshape(-1), alpha[-k:].reshape(-1),
                            alpha[:, :k].reshape(-1), alpha[:, -k:].reshape(-1)])
        sel = a.ravel() > 0.5
        if sel.sum() > 0:
            border = border[sel]
    return np.median(border, axis=0)


def group_centers(idx, gap=1):
    """Cluster sorted 1-D indices (consecutive within gap) -> centers."""
    idx = np.sort(np.asarray(idx, dtype=float))
    if idx.size == 0:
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


def longest_run(bools, gap=2):
    """Return (start, end) of the longest run of True (allowing small gaps)."""
    idx = np.where(bools)[0]
    if idx.size == 0:
        return None
    best = (idx[0], idx[0])
    start = prev = idx[0]
    for v in idx[1:]:
        if v - prev <= gap:
            prev = v
        else:
            if prev - start > best[1] - best[0]:
                best = (start, prev)
            start = prev = v
    if prev - start > best[1] - best[0]:
        best = (start, prev)
    return (int(best[0]), int(best[1]))


def detect_frame(dark):
    """Find plot frame via long dark horizontal/vertical lines."""
    H, W = dark.shape
    rc = dark.sum(axis=1)
    cc = dark.sum(axis=0)
    hcent = group_centers(np.where(rc >= 0.30 * W)[0], gap=2)
    vcent = group_centers(np.where(cc >= 0.30 * H)[0], gap=2)
    hent, vent = [], []
    for y in hcent:
        yi = int(round(y))
        run = longest_run(dark[min(yi, H - 1)], gap=1)
        if run and (run[1] - run[0]) >= 0.30 * W:
            hent.append((yi, run[0], run[1]))
    for x in vcent:
        xi = int(round(x))
        run = longest_run(dark[:, min(xi, W - 1)], gap=1)
        if run and (run[1] - run[0]) >= 0.30 * H:
            vent.append((xi, run[0], run[1]))
    if not hent and not vent:
        return None
    # Prefer the centres of the detected long lines (tick marks touching the
    # spine at the corners inflate extents by their length).
    if len(hcent) >= 2 and len(vcent) >= 2:
        x0, x1 = min(vcent), max(vcent)
        y0, y1 = min(hcent), max(hcent)
        if x1 - x0 >= 10 and y1 - y0 >= 10:
            return [int(round(x0)), int(round(x1)), int(round(y0)), int(round(y1))]
    xs0 = [h[1] for h in hent] + [v[0] for v in vent]
    xs1 = [h[2] for h in hent] + [v[0] for v in vent]
    ys0 = [h[0] for h in hent] + [v[1] for v in vent]
    ys1 = [h[0] for h in hent] + [v[2] for v in vent]
    x0, x1 = min(xs0), max(xs1)
    y0, y1 = min(ys0), max(ys1)
    if x1 - x0 < 10 or y1 - y0 < 10:
        return None
    return [int(x0), int(x1), int(y0), int(y1)]


def _tick_length(dark, axis, side, pos, frame, band):
    """Longest dark run extending from the spine near pos (checks +-1 px)."""
    x0, x1, y0, y1 = frame
    H, W = dark.shape
    best = 0
    for off in (-1, 0, 1):
        n = 0
        if axis == "x":
            c = int(round(pos)) + off
            if not (0 <= c < W):
                continue
            if side == "below":
                i = y1 + 1
                while i < H and i < y1 + 1 + band and dark[i, c]:
                    n += 1
                    i += 1
            else:
                i = y1 - 1
                while i > y0 and i >= y1 - band and dark[i, c]:
                    n += 1
                    i -= 1
        else:
            r = int(round(pos)) + off
            if not (0 <= r < H):
                continue
            if side == "left":
                i = x0 - 1
                while i >= 0 and i >= x0 - band and dark[r, i]:
                    n += 1
                    i -= 1
            else:
                i = x0 + 1
                while i < W and i < x0 + 1 + band and dark[r, i]:
                    n += 1
                    i += 1
        best = max(best, n)
    return best


def detect_ticks(dark, frame, axis, band=14, major_frac=0.65):
    """Detect tick mark pixel positions around frame. axis='x' or 'y'.

    A tick is a short dark segment perpendicular to the spine and connected to
    it.  Ticks are then filtered to the *long* ones (major ticks) so that log
    minor ticks cannot be mistaken for decade marks.
    """
    x0, x1, y0, y1 = frame
    H, W = dark.shape
    cand = []
    if axis == "x":
        for side in ("below", "above"):
            if side == "below":
                rows = list(range(min(y1 + 1, H - 1), min(y1 + 1 + band, H)))
            else:
                rows = list(range(max(y0, y1 - band), y1))
            if not rows:
                continue
            counts = dark[rows, :][:, x0:x1 + 1].sum(axis=0)
            cols = np.where(counts >= 3)[0] + x0
            centers = group_centers(cols, gap=1)
            centers = [c for c in centers if x0 - 3 <= c <= x1 + 3]
            cand.append([(c, _tick_length(dark, "x", side, c, frame, band)) for c in centers])
    else:
        for side in ("left", "right"):
            if side == "left":
                cols = list(range(max(0, x0 - band), x0))
            else:
                cols = list(range(x0 + 1, min(x0 + 1 + band, W)))
            if not cols:
                continue
            counts = dark[:, cols].sum(axis=1)[y0:y1 + 1]
            rows = np.where(counts >= 3)[0] + y0
            centers = group_centers(rows, gap=1)
            centers = [c for c in centers if y0 - 3 <= c <= y1 + 3]
            cand.append([(c, _tick_length(dark, "y", side, c, frame, band)) for c in centers])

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
def transform_values(vals, scale, base):
    v = np.asarray(vals, dtype=float)
    if scale == "log":
        v = v[v > 0]
        if v.size == 0:
            return np.array([]), np.array([])
        return np.log(v) / math.log(base), v
    return v, v


def fit_axis_candidates(px, vals, scale, orient, base=10.0, tol=2.0):
    """Enumerate robust hypotheses p = a + b*T(v); returns list sorted by score."""
    if not px or not vals:
        return []
    pxs = np.sort(np.unique(np.asarray(px, dtype=float)))
    T, v = transform_values(vals, scale, base)
    if T.size < 2:
        return []
    sign = 1.0 if orient == "x" else -1.0

    def score(a, b):
        pred = a + b * T
        matched = {}
        res = []
        for p in pxs:
            j = int(np.argmin(np.abs(pred - p)))
            d = abs(pred[j] - p)
            if d <= tol:
                matched.setdefault(j, []).append(p)
                res.append(d)
        return len(matched), (float(np.median(res)) if res else 999.0), matched

    hyps = []

    def add(a, b):
        if b * sign <= 0:
            return
        n_m, med, matched = score(a, b)
        if n_m >= 2:
            hyps.append([n_m, -med, a, b, matched])

    n = len(pxs)
    if n == T.size:
        A = np.vstack([np.ones_like(T), T]).T
        try:
            coef, *_ = np.linalg.lstsq(A, pxs, rcond=None)
            add(float(coef[0]), float(coef[1]))
        except Exception:
            pass

    lim = min(n, 14)
    Ps = pxs[:lim]
    for i in range(len(Ps)):
        for k in range(i + 1, len(Ps)):
            for j in range(T.size):
                for l in range(T.size):
                    if j == l:
                        continue
                    denom = T[l] - T[j]
                    if abs(denom) < 1e-12:
                        continue
                    b = (Ps[k] - Ps[i]) / denom
                    add(Ps[i] - b * T[j], b)

    if not hyps:
        return []
    hyps.sort(key=lambda h: (h[0], h[1]), reverse=True)
    # dedupe on (a,b) and refine each with its inliers
    seen = set()
    out = []
    for n_m, neg_med, a, b, matched in hyps:
        key = (round(a, 1), round(b, 3))
        if key in seen:
            continue
        seen.add(key)
        xs_t, xs_p = [], []
        for j, plist in matched.items():
            for p in plist:
                xs_t.append(T[j])
                xs_p.append(p)
        a2, b2 = a, b
        if len(xs_t) >= 2:
            A = np.vstack([np.ones(len(xs_t)), np.array(xs_t)]).T
            try:
                coef, *_ = np.linalg.lstsq(A, np.array(xs_p), rcond=None)
                if float(coef[1]) * sign > 0:
                    a2, b2 = float(coef[0]), float(coef[1])
            except Exception:
                pass
        resid = []
        for j, plist in matched.items():
            for p in plist:
                resid.append(abs(p - (a2 + b2 * T[j])))
        med_res = float(np.median(resid)) if resid else 99.0
        if med_res > max(tol, 3.0) or b2 * sign <= 0:
            continue
        out.append({"a": a2, "b": b2, "scale": scale, "base": base,
                    "n_inlier": int(n_m), "median_resid": med_res, "tol": tol})
        if len(out) >= 40:
            break
    out.sort(key=lambda c: (c["n_inlier"], -c["median_resid"]), reverse=True)
    return out


def fit_axis_ransac(px, vals, scale, orient, base=10.0, tol=2.0, limits=None,
                    frame_edges=None):
    """Best fit; if limits given, ties are broken by agreement with the limits."""
    cands = fit_axis_candidates(px, vals, scale, orient, base=base, tol=tol)
    if not cands:
        return None
    best = cands[0]
    if limits and frame_edges:
        lo, hi = limits
        e0, e1 = frame_edges  # pixel positions of the axis ends (any order)
        top_n = best["n_inlier"]
        pool = [c for c in cands if c["n_inlier"] >= top_n - 1]
        def dist(c):
            v0 = px_to_value(e0, c)
            v1 = px_to_value(e1, c)
            a_, b_ = min(v0, v1), max(v0, v1)
            if scale == "log" and a_ > 0:
                return abs(math.log10(b_ / hi)) + abs(math.log10(a_ / lo))
            return abs(b_ - hi) / max(1e-9, abs(hi - lo)) + abs(a_ - lo) / max(1e-9, abs(hi - lo))
        pool.sort(key=lambda c: (c["n_inlier"], -dist(c)), reverse=True)
        best = pool[0]
    return best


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
def series_mask(rgb, target, bg, tol=42.0, min_alpha=0.18, min_cos=0.985):
    """Pixels close to the bg->target color segment."""
    if target is None:
        return None
    c = np.array(target, dtype=float)
    b = np.array(bg, dtype=float)
    d = c - b
    dd = float(np.dot(d, d))
    if dd < 1e-6:
        return None
    arr = rgb.astype(float)
    ab = arr - b
    t = (ab @ d) / dd
    t = np.clip(t, 0.0, 1.0)
    proj = b + t[..., None] * d[None, None, :]
    dist = np.sqrt(((arr - proj) ** 2).sum(axis=2))
    # direction (hue) check: reject neutral gray (legend frame, text glyphs)
    norm_ab = np.sqrt((ab ** 2).sum(axis=2))
    norm_d = math.sqrt(dd)
    with np.errstate(invalid="ignore", divide="ignore"):
        cos = (ab @ d) / np.maximum(norm_ab * norm_d, 1e-9)
    chroma_t = float(np.max(c) - np.min(c))
    if chroma_t >= 25:
        ok_dir = cos >= min_cos
    else:
        ok_dir = np.ones_like(t, dtype=bool)
    return (dist <= tol) & (t >= min_alpha) & ok_dir


def label_components(mask):
    """Return (labels, n). Use scipy if available, else a simple BFS."""
    if _HAVE_SCIPY:
        lab, n = _ndi.label(mask)
        return lab, n
    H, W = mask.shape
    lab = np.zeros((H, W), dtype=np.int32)
    cur = 0
    for i in range(H):
        row = mask[i]
        j = 0
        while j < W:
            if row[j] and lab[i, j] == 0:
                cur += 1
                stack = [(i, j)]
                lab[i, j] = cur
                while stack:
                    y, x = stack.pop()
                    for dy, dx in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                        ny, nx = y + dy, x + dx
                        if 0 <= ny < H and 0 <= nx < W and mask[ny, nx] and lab[ny, nx] == 0:
                            lab[ny, nx] = cur
                            stack.append((ny, nx))
            j += 1
    return lab, cur


def clean_mask(mask, frame, want="line"):
    """Remove legend stubs / text noise from a series mask (inside frame)."""
    x0, x1, y0, y1 = frame
    sub = np.zeros_like(mask)
    sub[y0:y1 + 1, x0:x1 + 1] = mask[y0:y1 + 1, x0:x1 + 1]
    if not sub.any():
        return sub
    lab, n = label_components(sub)
    if n == 0:
        return sub
    pw, ph = x1 - x0 + 1, y1 - y0 + 1
    keep = np.zeros_like(sub)
    areas = []
    boxes = {}
    for k in range(1, n + 1):
        ys, xs = np.where(lab == k)
        if ys.size == 0:
            continue
        a = ys.size
        boxes[k] = (xs.min(), xs.max(), ys.min(), ys.max(), a)
        areas.append(a)
    amax = max(areas) if areas else 1
    for k, (xmin, xmax, ymin, ymax, a) in boxes.items():
        w = xmax - xmin + 1
        h = ymax - ymin + 1
        if want == "line":
            # legend stub: short horizontal segment; or tiny speck
            if (h <= 8 and w <= 0.3 * pw) or a < 0.02 * amax:
                continue
        else:  # bar
            if a < 0.02 * amax and h < 0.02 * ph:
                continue
        keep |= (lab == k)
    return keep


def auto_colors(rgb, bg, frame, k):
    """Heuristic fallback: dominant saturated colours inside the plot frame."""
    if k <= 0:
        return []
    x0, x1, y0, y1 = frame
    sub = rgb[y0:y1 + 1, x0:x1 + 1].reshape(-1, 3).astype(int)
    sat = sub.max(axis=1) - sub.min(axis=1)
    sel = sub[sat > 40]
    if sel.size == 0:
        return []
    q = sel // 16
    keys = q[:, 0] * 256 + q[:, 1] * 16 + q[:, 2]
    uniq, counts = np.unique(keys, return_counts=True)
    order = np.argsort(-counts)
    centers = []
    for idx in order[:4000]:
        key = uniq[idx]
        col = tuple(int(round(c)) for c in np.median(sel[keys == key], axis=0))
        if any((col[0] - c[0]) ** 2 + (col[1] - c[1]) ** 2 + (col[2] - c[2]) ** 2 < 60 ** 2
               for c in centers):
            continue
        centers.append(col)
        if len(centers) >= k:
            break
    return centers


def extract_line(mask, frame, calx, caly, y_prop=False):
    """Extract (x,y) data for one line series."""
    x0, x1, y0, y1 = frame
    pts = []
    prev_y = None
    for xi in range(x0 + 1, x1):
        col = mask[y0:y1 + 1, xi]
        ys = np.where(col)[0]
        if ys.size == 0:
            continue
        # split into runs
        runs = []
        start = prev = ys[0]
        for v in ys[1:]:
            if v - prev <= 2:
                prev = v
            else:
                runs.append((start, prev))
                start = prev = v
        runs.append((start, prev))
        centers = [(r[0] + r[1]) / 2.0 + y0 for r in runs]
        lengths = [(r[1] - r[0] + 1) for r in runs]
        if prev_y is None:
            j = int(np.argmax(lengths))
        else:
            j = int(np.argmin([abs(c - prev_y) for c in centers]))
        yc = centers[j]
        prev_y = yc
        xv = px_to_value(xi, calx)
        yv = px_to_value(yc, caly) if not y_prop else (y1 - yc) / max(1e-9, (y1 - y0))
        pts.append((xv, yv))
    return pts


def rdp(points, eps):
    """Ramer-Douglas-Peucker on pixel-space points; returns indices kept."""
    if len(points) < 3:
        return list(range(len(points)))
    p = np.asarray(points, dtype=float)
    keep = np.zeros(len(p), dtype=bool)
    keep[0] = keep[-1] = True
    stack = [(0, len(p) - 1)]
    while stack:
        i0, i1 = stack.pop()
        if i1 <= i0 + 1:
            continue
        a, b = p[i0], p[i1]
        ab = b - a
        norm = np.hypot(*ab)
        seg = p[i0 + 1:i1]
        if norm < 1e-12:
            d = np.hypot(seg[:, 0] - a[0], seg[:, 1] - a[1])
        else:
            d = np.abs(ab[0] * (seg[:, 1] - a[1]) - ab[1] * (seg[:, 0] - a[0])) / norm
        j = int(np.argmax(d))
        if d[j] > eps:
            k = i0 + 1 + j
            keep[k] = True
            stack.append((i0, k))
            stack.append((k, i1))
    return list(np.where(keep)[0])


def extract_bars(mask, frame, calx, caly):
    """Return list of dicts: {x, y, width_data, x_px, top_px, bottom_px}."""
    x0, x1, y0, y1 = frame
    sub = np.zeros_like(mask)
    sub[y0:y1 + 1, x0:x1 + 1] = mask[y0:y1 + 1, x0:x1 + 1]
    if not sub.any():
        return []
    lab, n = label_components(sub)
    bars = []
    ys_all = []
    for k in range(1, n + 1):
        ys, xs = np.where(lab == k)
        if ys.size < 12:
            continue
        ymin, ymax = int(ys.min()), int(ys.max())
        if (ymax - ymin) < 2:
            continue
        # width profile: ignore thin appendages (error bars, caps) when taking the top/bottom
        cnt = np.bincount(ys - ymin)
        present = np.where(cnt > 0)[0]
        med_w = float(np.median(cnt[present]))
        wide = cnt >= max(1.0, 0.5 * med_w)
        top = ymin + int(present[np.argmax(wide[present])])
        bot = ymin + int(present[len(present) - 1 - np.argmax(wide[present][::-1])])
        xl, xr = xs.min(), xs.max()
        bars.append({"xl": xl, "xr": xr, "top": top, "bot": bot, "area": ys.size})
    if not bars:
        return []
    # baseline pixel: value 0 if inside the y-range, else bottom frame
    baseline_px = None
    if caly and caly["scale"] != "log":
        try:
            p0 = value_to_px(0.0, caly)
            if y0 - 2 <= p0 <= y1 + 2:
                baseline_px = p0
        except Exception:
            baseline_px = None
    if baseline_px is None:
        baseline_px = float(y1)
    # a real bar must touch (or span) the baseline; legend patches do not
    base_tol = max(3.0, 0.02 * (y1 - y0))
    bars = [b for b in bars
            if (abs(b["bot"] - baseline_px) <= base_tol
                or abs(b["top"] - baseline_px) <= base_tol
                or (b["top"] < baseline_px < b["bot"]))]
    if not bars:
        return []
    out = []
    for b in bars:
        top, bot = b["top"], b["bot"]
        if top < baseline_px - 2:          # positive bar
            val = px_to_value(top, caly)
        elif bot > baseline_px + 2:        # negative bar
            val = px_to_value(bot, caly)
        else:
            val = 0.0
        xc = (b["xl"] + b["xr"]) / 2.0
        xv = px_to_value(xc, calx)
        # width in data units
        if calx and abs(calx["b"]) > 1e-12:
            wpx = (b["xr"] - b["xl"] + 1)
            wdata = abs(wpx / calx["b"])
        else:
            wdata = None
        out.append({"x": xv, "y": float(val), "width": wdata,
                    "xl": b["xl"], "xr": b["xr"], "top": top, "bot": bot})
    out.sort(key=lambda d: d["x"])
    return out


# --------------------------------------------------------------------------
# SVG redraw
# --------------------------------------------------------------------------
def fmt_tick(v):
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    s = "%.6g" % v
    return s


def draw_svg_plain(path, W, H, frame, meta, series_data, xlim, ylim):
    """Hand-written SVG fallback (no matplotlib). Text is <text>, data are <path>/<rect>."""
    from xml.sax.saxutils import escape
    x0, x1, y0, y1 = frame
    base = float(meta["y"].get("base") or 10)
    yscale = meta["y"].get("scale")
    xlo, xhi = float(xlim[0]), float(xlim[1])
    ylo, yhi = float(ylim[0]), float(ylim[1])

    def mapx(v):
        if xhi == xlo:
            return x0
        return x0 + (x1 - x0) * (float(v) - xlo) / (xhi - xlo)

    def mapy(v):
        v = float(v)
        if yhi == ylo:
            return y1
        if yscale == "log":
            v = max(v, 1e-300)
            lo = max(ylo, 1e-300)
            hi = max(yhi, 1e-300)
            t = (math.log(v, base) - math.log(lo, base)) / (math.log(hi, base) - math.log(lo, base))
        else:
            t = (v - ylo) / (yhi - ylo)
        return y1 - (y1 - y0) * t

    def ftxt(v):
        s = "%.6g" % float(v)
        return s

    out = []
    out.append('<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" viewBox="0 0 %d %d">' % (W, H, W, H))
    out.append('<rect x="0" y="0" width="%d" height="%d" fill="#ffffff"/>' % (W, H))
    out.append('<rect x="%d" y="%d" width="%d" height="%d" fill="none" stroke="#000000" stroke-width="1"/>'
               % (x0, y0, x1 - x0, y1 - y0))
    # ticks + labels
    xt = meta["x"].get("ticks") or []
    yt = meta["y"].get("ticks") or []
    xlab = meta["x"].get("tick_labels") or []
    ylab = meta["y"].get("tick_labels") or []
    for i, v in enumerate(xt):
        try:
            px = mapx(v)
        except Exception:
            continue
        if px < x0 - 2 or px > x1 + 2:
            continue
        out.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" stroke="#000000" stroke-width="1"/>' % (px, y1, px, y1 + 5))
        lab = xlab[i] if i < len(xlab) else ftxt(v)
        out.append('<text x="%.1f" y="%d" font-size="11" text-anchor="middle" font-family="DejaVu Sans, Arial, sans-serif">%s</text>'
                   % (px, y1 + 18, escape(str(lab))))
    for i, v in enumerate(yt):
        try:
            py = mapy(v)
        except Exception:
            continue
        if py < y0 - 2 or py > y1 + 2:
            continue
        out.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="#000000" stroke-width="1"/>' % (x0 - 5, py, x0, py))
        lab = ylab[i] if i < len(ylab) else ftxt(v)
        out.append('<text x="%d" y="%.1f" font-size="11" text-anchor="end" font-family="DejaVu Sans, Arial, sans-serif">%s</text>'
                   % (x0 - 8, py + 4, escape(str(lab))))
    # axis names
    xname = meta["x"].get("label")
    yname = meta["y"].get("label")
    if xname:
        out.append('<text x="%.1f" y="%d" font-size="12" text-anchor="middle" font-family="DejaVu Sans, Arial, sans-serif">%s</text>'
                   % ((x0 + x1) / 2.0, min(H - 6, y1 + 42), escape(str(xname))))
    if yname:
        cy = (y0 + y1) / 2.0
        out.append('<text x="%d" y="%.1f" font-size="12" text-anchor="middle" transform="rotate(-90 %d %.1f)" '
                   'font-family="DejaVu Sans, Arial, sans-serif">%s</text>'
                   % (max(12, x0 - 52), cy, max(12, x0 - 52), cy, escape(str(yname))))
    # series
    for i, sd in enumerate(series_data):
        color = sd.get("color") or "#1f77b4"
        if sd["type"] == "bar":
            out.append('<g id="series-%d-data">' % i)
            for b in sd.get("bars") or []:
                wdata = b.get("width") or 0.5
                px0 = mapx(float(b["x"]) - wdata / 2.0)
                px1 = mapx(float(b["x"]) + wdata / 2.0)
                py = mapy(b["y"])
                top, bot = min(py, mapy(0.0 if ylo <= 0 <= yhi else ylo)), max(py, mapy(0.0 if ylo <= 0 <= yhi else ylo))
                out.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" fill="%s" stroke="%s" stroke-width="0.6"/>'
                           % (px0, top, max(1.0, px1 - px0), max(1.0, bot - top), color, color))
            out.append('</g>')
        else:
            pts = sd.get("points") or []
            if not pts:
                continue
            d = " ".join(("M" if k == 0 else "L") + " %.1f %.1f" % (mapx(p[0]), mapy(p[1])) for k, p in enumerate(pts))
            out.append('<g id="series-%d-data"><path d="%s" fill="none" stroke="%s" stroke-width="1.4"/></g>'
                       % (i, d, color))
    # legend (simple list, top-right inside the frame)
    names = [sd for sd in series_data if sd.get("name")]
    if names:
        lx = x1 - 120
        ly = y0 + 14
        lh = 16 * len(names) + 8
        out.append('<rect x="%d" y="%d" width="118" height="%d" fill="#ffffff" stroke="#bbbbbb" stroke-width="1"/>' % (lx - 6, ly - 12, lh))
        for k, sd in enumerate(names):
            yy = ly + k * 16
            out.append('<rect x="%d" y="%d" width="14" height="8" fill="%s"/>' % (lx - 2, yy - 6, sd.get("color") or "#1f77b4"))
            out.append('<text x="%d" y="%d" font-size="10" font-family="DejaVu Sans, Arial, sans-serif">%s</text>'
                       % (lx + 18, yy + 1, escape(str(sd.get("name")))))
    out.append('</svg>')
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return True


def draw_svg(path, W, H, frame, meta, series_data, xlim, ylim):
    """Redraw the figure as editable SVG."""
    if not _HAVE_MPL:
        return draw_svg_plain(path, W, H, frame, meta, series_data, xlim, ylim)
    x0, x1, y0, y1 = frame
    rc = {
        "svg.fonttype": "none",
        "svg.hashsalt": "digitize",
        "text.usetex": False,
        "axes.unicode_minus": False,
        "font.family": "sans-serif",
        "font.sans-serif": ["DejaVu Sans", "Noto Sans CJK SC", "Microsoft YaHei",
                            "SimHei", "Arial Unicode MS", "WenQuanYi Zen Hei"],
        "path.simplify": False,
    }
    with mpl.rc_context(rc):
        fig = Figure(figsize=(max(2.0, W / 100.0), max(2.0, H / 100.0)), dpi=100)
        left = max(0.01, min(0.95, x0 / float(W)))
        bottom = max(0.01, min(0.95, 1.0 - y1 / float(H)))
        width = max(0.05, min(0.95, (x1 - x0) / float(W)))
        height = max(0.05, min(0.95, (y1 - y0) / float(H)))
        ax = fig.add_axes([left, bottom, width, height])

        ax.set_xlim(xlim)
        yscale = meta["y"]["scale"]
        if yscale == "log":
            base = meta["y"].get("base") or 10
            ax.set_yscale("log", base=base)
            ax.yaxis.set_minor_locator(mpl.ticker.NullLocator())
        else:
            ax.set_yscale("linear")
        ax.set_ylim(ylim)

        # ticks from meta, else from limits
        for axis_name, axis_obj, ax_axis in (("x", meta["x"], ax.xaxis), ("y", meta["y"], ax.yaxis)):
            ticks = axis_obj.get("ticks")
            labels = axis_obj.get("tick_labels")
            if ticks:
                ax_axis.set_major_locator(mpl.ticker.FixedLocator(ticks))
            else:
                pass
            if labels and ticks and len(labels) == len(ticks):
                ax_axis.set_major_formatter(mpl.ticker.FixedFormatter(labels))
            elif ticks:
                ax_axis.set_major_formatter(mpl.ticker.FixedFormatter([fmt_tick(t) for t in ticks]))
            else:
                # plain formatter without offset
                try:
                    ax_axis.set_major_formatter(mpl.ticker.ScalarFormatter(useOffset=False))
                except Exception:
                    pass
        ax.xaxis.set_minor_locator(mpl.ticker.NullLocator())
        ax.yaxis.set_minor_locator(mpl.ticker.NullLocator())

        xl = meta["x"].get("label")
        yl = meta["y"].get("label")
        if xl:
            ax.set_xlabel(xl)
        if yl:
            ax.set_ylabel(yl)

        handles = []
        labels = []
        for i, sd in enumerate(series_data):
            name = sd["name"]
            color = sd.get("color") or "#1f77b4"
            if sd["type"] == "bar":
                xs = [b["x"] for b in sd["bars"]]
                ys = [b["y"] for b in sd["bars"]]
                ws = []
                for b in sd["bars"]:
                    w = b.get("width")
                    ws.append(w if (w and w > 0) else 0.6)
                container = ax.bar(xs, ys, width=ws, color=color, label=name, linewidth=0.6,
                                   edgecolor=color)
                for k, rect in enumerate(container):
                    try:
                        rect.set_gid("series-%d-data-%d" % (i, k))
                    except Exception:
                        pass
                handles.append(container[0] if len(container) else None)
            else:
                pts = sd["points"]
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                (ln,) = ax.plot(xs, ys, color=color, linewidth=1.4, label=name)
                try:
                    ln.set_gid("series-%d-data" % i)
                except Exception:
                    pass
                handles.append(ln)
            labels.append(name)

        if labels:
            try:
                ax.legend(loc="best", frameon=True, fontsize=8)
            except Exception:
                pass

        fig.savefig(path, format="svg", metadata={"Date": None})
    return True


# --------------------------------------------------------------------------
# self check & result
# --------------------------------------------------------------------------
def check_svg(path, series_names):
    info = {"exists": os.path.exists(path), "ok": False}
    if not info["exists"]:
        return info
    try:
        import xml.etree.ElementTree as ET
        txt = open(path, "r", encoding="utf-8", errors="replace").read()
        root = ET.fromstring(txt)
        ns = "{http://www.w3.org/2000/svg}"
        images = root.findall(".//" + ns + "image")
        texts = [("".join(t.itertext()) or "").strip() for t in root.findall(".//" + ns + "text")]
        texts = [t for t in texts if t]
        info["n_image"] = len(images)
        info["n_text"] = len(texts)
        info["has_base64"] = ("data:image" in txt)
        gids = []
        for g in root.findall(".//" + ns + "g"):
            gid = g.get("id") or ""
            if gid.startswith("series-") and "-data" in gid:
                paths = g.findall(".//" + ns + "path") + g.findall(".//" + ns + "rect") \
                    + g.findall(".//" + ns + "polyline") + g.findall(".//" + ns + "line")
                gids.append((gid, len(paths)))
        info["data_groups"] = gids
        all_text_blob = " ".join(texts)
        info["all_names_in_text"] = all((n in all_text_blob) for n in series_names if n)
        per_series_ok = []
        for i in range(len(series_names)):
            pre = "series-%d-data" % i
            per_series_ok.append(any((gid.startswith(pre) and np_ >= 1) for gid, np_ in gids))
        info["per_series_data_ok"] = per_series_ok
        info["ok"] = (len(images) == 0 and not info["has_base64"] and len(texts) >= 2
                      and len(series_names) > 0 and all(per_series_ok))
    except Exception as e:  # pragma: no cover
        info["error"] = str(e)
    return info


def write_csv(path, rows):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("series,x,y\n")
        for s, x, y in rows:
            f.write("%s,%.8g,%.8g\n" % (s, x, y))


def write_result(path, payload):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
    except Exception:
        pass


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(argv):
    if len(argv) != 4:
        sys.stderr.write("usage: digitize.py <image> <meta.json> <outdir>\n")
        return 2
    if not _HAVE_NP:
        # no numpy: delegate to the pure-standard-library implementation
        try:
            import digitize_lite
            return digitize_lite.main(argv)
        except Exception as e:  # pragma: no cover
            sys.stderr.write("numpy missing and digitize_lite unavailable: %s\n" % e)
            return 1
    img_path, meta_path, outdir = argv[1], argv[2], argv[3]
    os.makedirs(outdir, exist_ok=True)
    csv_path = os.path.join(outdir, "data.csv")
    svg_path = os.path.join(outdir, "figure.svg")
    res_path = os.path.join(outdir, "result.json")

    dbg = {"case_id": None, "status": "failed", "result": {}, "uncertainties": [], "warnings": []}
    try:
        meta = load_meta(meta_path)
        dbg["case_id"] = meta.get("case_id")
        dbg["warnings"].extend(meta.get("warnings", []))
    except Exception as e:
        meta = normalize_meta({})
        dbg["warnings"].append("meta parse error: %s" % e)

    try:
        rgb = load_image_rgb(img_path)
    except Exception as e:
        dbg["uncertainties"].append("cannot read image: %s" % e)
        write_result(res_path, {"case_id": dbg.get("case_id"), "result": {},
                                "evidence": [], "status": "failed",
                                "uncertainties": dbg["uncertainties"]})
        return 1

    H, W = rgb.shape[:2]
    bg = estimate_bg(rgb)
    gray = rgb.astype(float).mean(axis=2)
    chroma = rgb.astype(int).max(axis=2) - rgb.astype(int).min(axis=2)
    bg_gray = float(bg.mean())
    dark = (gray < bg_gray * 0.72) & (chroma < 70)

    frame = detect_frame(dark)
    if frame is None:
        # fallback: bbox of non-background pixels
        nonbg = (np.abs(rgb.astype(float) - bg).sum(axis=2) > 30)
        ys, xs = np.where(nonbg)
        if ys.size == 0:
            dbg["uncertainties"].append("no plot frame and no non-background pixels")
            write_result(res_path, {"case_id": dbg.get("case_id"), "result": {},
                                    "evidence": [], "status": "failed",
                                    "uncertainties": dbg["uncertainties"]})
            return 1
        frame = [int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())]
        dbg["uncertainties"].append("frame not detected by long lines; using non-background bbox")
    x0, x1, y0, y1 = frame
    dbg["frame_px"] = frame

    # ticks
    tick_px_x = meta["x"].get("tick_px") or detect_ticks(dark, frame, "x")
    tick_px_y = meta["y"].get("tick_px") or detect_ticks(dark, frame, "y")
    dbg["tick_px_x"] = list(map(float, tick_px_x)) if tick_px_x else []
    dbg["tick_px_y"] = list(map(float, tick_px_y)) if tick_px_y else []

    # --- calibration ---
    calx = None
    caly = None

    xticks = meta["x"].get("ticks")
    yticks = meta["y"].get("ticks")

    # x axis (always linear)
    if tick_px_x and xticks:
        calx = fit_axis_ransac(tick_px_x, xticks, "linear", "x",
                               limits=meta["x"].get("limits"), frame_edges=(x0, x1))
        if calx is None and len(tick_px_x) >= 2:
            calx = fit_axis_ransac(tick_px_x, xticks, "linear", "x", tol=4.0)
    if calx is None:
        # fallback: use frame edges and meta limits (or tick range)
        if meta["x"].get("limits"):
            lo, hi = meta["x"]["limits"]
        elif xticks:
            lo, hi = min(xticks), max(xticks)
        else:
            lo, hi = 0.0, float(x1 - x0)
        b = (x1 - x0) / (hi - lo) if hi != lo else 1.0
        calx = {"a": float(x0) - b * lo, "b": b, "scale": "linear",
                "base": 10, "n_inlier": 2, "median_resid": float("nan"), "tol": None}
        dbg["uncertainties"].append("x calibration used frame edges + meta/ticks range")
    # shift so that value at x0 = lo : ensure
    # (fit_axis_ransac already gives a,b)

    # y axis
    yscale = meta["y"]["scale"]
    if yscale == "proportional":
        # if numeric ticks given, use linear calibration; else [0,1] by height
        if tick_px_y and yticks:
            caly = fit_axis_ransac(tick_px_y, yticks, "linear", "y",
                                   limits=meta["y"].get("limits"), frame_edges=(y0, y1))
        if caly is None:
            caly = {"a": float(y1), "b": -float(y1 - y0), "scale": "linear", "base": 10,
                    "n_inlier": 2, "median_resid": 0.0, "tol": None}
            dbg["uncertainties"].append("proportional y axis: height ratio [0,1] used")
    elif yscale == "log":
        base = meta["y"].get("base") or 10
        if tick_px_y and yticks:
            caly = fit_axis_ransac(tick_px_y, yticks, "log", "y", base=base,
                                   limits=meta["y"].get("limits"), frame_edges=(y0, y1))
            if caly is None:
                # try exponent interpretation: ticks are exponents (10^v)
                exp_vals = [base ** t for t in yticks]
                caly = fit_axis_ransac(tick_px_y, exp_vals, "log", "y", base=base,
                                       limits=meta["y"].get("limits"), frame_edges=(y0, y1))
                if caly is not None:
                    dbg["uncertainties"].append("log ticks interpreted as exponents 10^v")
        if caly is None:
            if meta["y"].get("limits"):
                lo, hi = meta["y"]["limits"]
            elif yticks:
                lo, hi = min(yticks), max(yticks)
            else:
                lo, hi = 1.0, 1e3
            lo = max(lo, 1e-12)
            bb = -float(y1 - y0) / (math.log10(hi) - math.log10(lo))
            caly = {"a": y1 - bb * math.log10(lo), "b": bb, "scale": "log", "base": 10,
                    "n_inlier": 2, "median_resid": 0.0, "tol": None}
            dbg["uncertainties"].append("y log calibration used frame edges + limits")
    else:
        if tick_px_y and yticks:
            caly = fit_axis_ransac(tick_px_y, yticks, "linear", "y",
                                   limits=meta["y"].get("limits"), frame_edges=(y0, y1))
        if caly is None:
            if meta["y"].get("limits"):
                lo, hi = meta["y"]["limits"]
            elif yticks:
                lo, hi = min(yticks), max(yticks)
            else:
                lo, hi = 0.0, float(y1 - y0)
            caly = {"scale": "linear", "base": 10, "n_inlier": 2, "median_resid": 0.0, "tol": None}
            # pixel y0 (top) -> hi ; y1 (bottom) -> lo
            caly["b"] = -(y1 - y0) / (hi - lo) if hi != lo else -1.0
            caly["a"] = y1 - caly["b"] * lo
            dbg["uncertainties"].append("y calibration used frame edges + meta/ticks range")

    dbg["calibration"] = {"x": calx, "y": caly}

    # --- fill missing series colours from the image (heuristic fallback) ---
    if any(s.get("color") is None for s in meta["series"]):
        det = auto_colors(rgb, bg, frame, len(meta["series"]))
        for s in meta["series"]:
            if s.get("color") is None and det:
                s["color"] = det.pop(0)
                dbg["uncertainties"].append(
                    "series %s colour missing in meta; auto-detected %s" % (s.get("name"), color_to_hex(s["color"])))

    # --- series extraction ---
    series_out = []
    rows = []
    used_colors = 0
    for i, s in enumerate(meta["series"]):
        col = s.get("color")
        if col is None:
            dbg["uncertainties"].append("series %s has no color; skipped" % s.get("name"))
            continue
        m = series_mask(rgb, col, bg)
        if m is None or not m.any():
            dbg["uncertainties"].append("series %s: no pixels matched" % s.get("name"))
            series_out.append({"name": s.get("name"), "type": s.get("type") or "line",
                               "color": color_to_hex(col), "points": [], "bars": []})
            continue
        stype = s.get("type") or "line"
        m2 = clean_mask(m, frame, want=("bar" if stype == "bar" else "line"))
        if not m2.any():
            m2 = m
        if stype == "bar":
            bars = extract_bars(m2, frame, calx, caly)
            series_out.append({"name": s.get("name"), "type": "bar", "color": color_to_hex(col), "bars": bars})
            for b in bars:
                rows.append((s.get("name"), b["x"], b["y"]))
        else:
            pts = extract_line(m2, frame, calx, caly, y_prop=False)
            # simplify in a normalized space (tolerance ~0.2% of the data span)
            if len(pts) > 8:
                xs_ = [p[0] for p in pts]
                ys_ = [p[1] for p in pts]
                xmin_, xmax_ = min(xs_), max(xs_)
                ymin_, ymax_ = min(ys_), max(ys_)
                xs_span = (xmax_ - xmin_) or 1.0
                ys_span = (ymax_ - ymin_) or 1.0
                norm_pts = [((x - xmin_) / xs_span, (y - ymin_) / ys_span) for x, y in pts]
                idx = rdp(norm_pts, 0.002)
                pts = [pts[k] for k in idx]
            series_out.append({"name": s.get("name"), "type": "line", "color": color_to_hex(col), "points": pts})
            for (x, y) in pts:
                rows.append((s.get("name"), x, y))
        used_colors += 1

    # sort rows by series order then x
    name_order = {s.get("name"): k for k, s in enumerate(meta["series"])}
    rows.sort(key=lambda r: (name_order.get(r[0], 999), r[1]))
    write_csv(csv_path, rows)

    # --- limits ---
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

    # --- redraw ---
    try:
        draw_svg(svg_path, W, H, frame, meta, series_out, xlim, ylim)
    except Exception as e:
        dbg["uncertainties"].append("svg redraw error: %s" % e)

    chk = check_svg(svg_path, [s["name"] for s in series_out])
    ok = chk.get("ok") and len(rows) > 0
    status = "success" if ok else "partial"

    ev = [
        {"kind": "frame", "detail": "plot frame in pixels [x0, x1, y0, y1] = %s" % (frame,)},
        {"kind": "calibration", "axis": "x",
         "detail": {"scale": calx.get("scale"), "n_inlier_ticks": calx.get("n_inlier"),
                    "median_residual_px": calx.get("median_resid")}},
        {"kind": "calibration", "axis": "y",
         "detail": {"scale": caly.get("scale"), "n_inlier_ticks": caly.get("n_inlier"),
                    "median_residual_px": caly.get("median_resid")}},
        {"kind": "series", "detail": [{"name": s["name"], "type": s["type"], "color": s["color"],
                                       "n_points": len(s.get("points") or s.get("bars") or [])}
                                      for s in series_out]},
        {"kind": "self_check", "detail": chk},
    ]
    out = {
        "case_id": dbg.get("case_id"),
        "result": {
            "data_csv": "data.csv",
            "figure_svg": "figure.svg",
            "series": [{"name": s["name"], "type": s["type"],
                        "n_points": len(s.get("points") or s.get("bars") or [])} for s in series_out],
            "xlim": [float(v) for v in xlim],
            "ylim": [float(v) for v in ylim],
            "n_rows": len(rows),
            "calibration": dbg.get("calibration"),
            "self_check": chk,
            "diagnostics": {"frame_px": dbg.get("frame_px"),
                            "tick_px_x": dbg.get("tick_px_x"),
                            "tick_px_y": dbg.get("tick_px_y"),
                            "warnings": dbg.get("warnings", [])},
        },
        "evidence": ev,
        "status": status,
        "uncertainties": dbg.get("uncertainties", []),
    }
    write_result(res_path, out)
    # outputs exist even when partial -> let the caller collect them
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except SystemExit:
        raise
    except Exception as e:  # pragma: no cover
        sys.stderr.write("fatal: %s\n" % e)
        sys.exit(1)

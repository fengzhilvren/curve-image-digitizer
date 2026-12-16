#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""run.py -- one-command wrapper: find the case inputs, call digitize.py, report.

Usage:
    python run.py [input_dir] [output_dir]

Defaults:
    input_dir  : first existing of /input, /app/input, /data/input, ./input, .
    output_dir : /app/output when creatable, else ./output

It looks for image files (*.png, *.jpg, *.jpeg) and the matching meta json
(name containing "meta", or a json that has series/axis-like keys), then runs
digitize.main([...]) for each (image, meta) pair and prints a short summary.
"""
import glob
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import digitize as D  # noqa: E402


def find_input_dir(argv):
    if len(argv) > 1 and argv[1] and os.path.isdir(argv[1]):
        return argv[1]
    for c in ("/input", "/app/input", "/data/input", "input", "."):
        if os.path.isdir(c):
            return c
    return "."


def find_output_dir(argv):
    if len(argv) > 2 and argv[2]:
        os.makedirs(argv[2], exist_ok=True)
        return argv[2]
    for c in ("/app/output", "/output", "output"):
        try:
            os.makedirs(c, exist_ok=True)
            test = os.path.join(c, ".w")
            with open(test, "w") as f:
                f.write("x")
            os.remove(test)
            return c
        except Exception:
            continue
    return "output"


def looks_like_meta(path):
    try:
        with io.open(path, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
    except Exception:
        return False
    s = json.dumps(d, ensure_ascii=False)[:200000]
    return any(k in s for k in ("x_axis", "y_axis", "xaxis", "series", "ticks", "tick_values", "chart_type"))


def main(argv=None):
    argv = sys.argv if argv is None else argv
    ind = find_input_dir(argv)
    outd = find_output_dir(argv)
    imgs = []
    for ext in ("*.png", "*.jpg", "*.jpeg", "*.PNG", "*.JPG"):
        imgs += glob.glob(os.path.join(ind, "**", ext), recursive=True)
    imgs = sorted(set(imgs))
    metas = glob.glob(os.path.join(ind, "**", "*.json"), recursive=True)
    meta_pref = [m for m in metas if "meta" in os.path.basename(m).lower()] or \
                [m for m in metas if looks_like_meta(m)]
    print(json.dumps({"input_dir": ind, "output_dir": outd, "images": imgs, "meta": meta_pref},
                     ensure_ascii=False))
    if not imgs:
        print("no image found in %s" % ind)
        return 1
    summary = []
    for img in imgs:
        meta = None
        base = os.path.splitext(os.path.basename(img))[0]
        for m in meta_pref:
            if base.lower() in os.path.basename(m).lower():
                meta = m
                break
        if meta is None and meta_pref:
            meta = meta_pref[0]
        if meta is None:
            meta = os.path.join(ind, "meta.json")
            if not os.path.exists(meta):
                with open(meta, "w", encoding="utf-8") as f:
                    f.write("{}")
        sub = os.path.join(outd) if len(imgs) == 1 else os.path.join(outd, base)
        os.makedirs(sub, exist_ok=True)
        try:
            rc = D.main(["digitize.py", img, meta, sub])
        except Exception as e:  # pragma: no cover
            print("failed on %s: %s" % (img, e))
            rc = 1
        rj = os.path.join(sub, "result.json")
        status = None
        if os.path.exists(rj):
            try:
                with io.open(rj, "r", encoding="utf-8") as f:
                    status = json.load(f).get("status")
            except Exception:
                pass
        summary.append({"image": img, "meta": meta, "outdir": sub, "rc": rc, "status": status})
    print(json.dumps({"summary": summary}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

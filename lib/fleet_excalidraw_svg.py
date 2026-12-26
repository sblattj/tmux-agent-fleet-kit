#!/usr/bin/env python3
"""fleet_excalidraw_svg: a small offline .excalidraw -> SVG renderer for `fleet show` (issue #857).

    python3 lib/fleet_excalidraw_svg.py SCENE.excalidraw OUT.svg [--section NAME|N]
    python3 lib/fleet_excalidraw_svg.py SCENE.excalidraw --sections

It draws the element types the kit's drawings use (rectangle, ellipse, diamond, arrow, line, freedraw, text, frame;
an image is a gray box) with clean strokes, not Excalidraw's hand-drawn roughness, and no new dependency: no node,
no browser, no network, so a private drawing never leaves the machine. Hand fonts map to system ones (Excalidraw's
own SVG names web fonts that rsvg-convert ignores anyway).

Sections are the scene's frames (by name) and scene-kit zones (rectangles with customData.zone, named by the
topmost free text near their top), sorted top to bottom, then left to right. `--section` takes a 1-based number or
a name (exact, else one case-insensitive substring match) and renders only that box: the SVG viewBox is the
section's bounds plus padding, so everything outside is clipped and nothing is re-laid out. `--sections` prints one
`N<TAB>name<TAB>WxH` line per section. Exit 2 on a bad file or an unknown or ambiguous section, with one FAIL line.
"""
import json
import math
import sys
from xml.sax.saxutils import escape
import os
sys.path += {os.path.dirname(os.path.realpath(__file__))}.difference(sys.path)  # this file may be loaded on its own
import fleet_state_guard  # noqa: E402,F401  only the installed kit uses the real records

PAD = 20
DRAWN = ("rectangle", "ellipse", "diamond", "arrow", "line", "freedraw", "text", "frame", "magicframe", "image")
# Excalidraw fontFamily ids: 1 Virgil, 2 Helvetica, 3 Cascadia, 5 Excalifont, 6 Nunito, 7 Lilita One, 8 Comic Shanns
FONTS = {3: "Menlo, Monaco, 'Courier New', monospace", 8: "Menlo, Monaco, 'Courier New', monospace"}
SANS = "Helvetica, Arial, sans-serif"


class Fail(Exception):
    pass


def load(path):
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise Fail("cannot read %s: %s" % (path, e))
    if not isinstance(doc, dict) or not isinstance(doc.get("elements"), list):
        raise Fail("%s is not an Excalidraw scene (no elements list)" % path)
    els = [e for e in doc["elements"] if isinstance(e, dict) and not e.get("isDeleted") and e.get("type") in DRAWN]
    bg = ((doc.get("appState") or {}).get("viewBackgroundColor")) or "#ffffff"
    return els, bg


def num(e, k, d=0.0):
    v = e.get(k, d)
    return float(v) if isinstance(v, (int, float)) else d


def bounds(e):
    x, y = num(e, "x"), num(e, "y")
    pts = e.get("points")
    if e.get("type") in ("arrow", "line", "freedraw") and pts:
        xs = [x + float(p[0]) for p in pts]
        ys = [y + float(p[1]) for p in pts]
        return min(xs), min(ys), max(xs), max(ys)
    return x, y, x + num(e, "width"), y + num(e, "height")


def union(boxes):
    boxes = list(boxes)
    if not boxes:
        return 0.0, 0.0, 100.0, 100.0
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def sections(els):
    out = []
    for e in els:
        if e["type"] in ("frame", "magicframe"):
            out.append({"name": (e.get("name") or "").strip(), "box": bounds(e), "kind": "frame"})
        elif e["type"] == "rectangle" and (e.get("customData") or {}).get("zone"):
            x0, y0, x1, y1 = bounds(e)
            near = [t for t in els if t["type"] == "text" and not t.get("containerId")
                    and x0 <= num(t, "x") <= x1 and y0 <= num(t, "y") <= y0 + min(80.0, (y1 - y0) / 3)]
            near.sort(key=lambda t: (num(t, "y"), num(t, "x")))
            name = (near[0].get("text") or "").split("\n")[0].strip() if near else ""
            out.append({"name": name, "box": (x0, y0, x1, y1), "kind": "zone"})
    out.sort(key=lambda s: (round(s["box"][1]), round(s["box"][0])))
    seen = {}
    for i, s in enumerate(out, 1):
        if not s["name"]:
            s["name"] = "%s %d" % (s["kind"], i)
    for s in out:  # a repeated name gets #2, #3 ... so every section has a name of its own
        seen[s["name"]] = seen.get(s["name"], 0) + 1
    count = dict(seen)
    seen = {}
    for s in out:
        if count[s["name"]] > 1:
            seen[s["name"]] = seen.get(s["name"], 0) + 1
            if seen[s["name"]] > 1:
                s["name"] = "%s #%d" % (s["name"], seen[s["name"]])
    return out


def pick(secs, want):
    if not secs:
        raise Fail("this drawing has no sections (no frames and no zones); show it whole")
    if want.isdigit():
        n = int(want)
        if 1 <= n <= len(secs):
            return secs[n - 1]
        raise Fail("section %d is out of range: this drawing has %d (see --sections)" % (n, len(secs)))
    exact = [s for s in secs if s["name"].lower() == want.lower()]
    if len(exact) == 1:
        return exact[0]
    sub = [s for s in secs if want.lower() in s["name"].lower()]
    if len(sub) == 1:
        return sub[0]
    if not sub:
        raise Fail("no section matches %r (see --sections)" % want)
    raise Fail("%r matches %d sections: %s" % (want, len(sub), "; ".join(s["name"] for s in sub)))


def color(v, default="none"):
    if not isinstance(v, str) or not v or v == "transparent":
        return default
    return escape(v, {'"': "&quot;"})


def style(e, fill=True):
    sw = num(e, "strokeWidth", 2.0)
    dash = {"dashed": ' stroke-dasharray="%g %g"' % (sw * 4, sw * 3),
            "dotted": ' stroke-dasharray="%g %g"' % (sw, sw * 2.5)}.get(e.get("strokeStyle"), "")
    op = num(e, "opacity", 100.0)
    s = 'stroke="%s" stroke-width="%g"%s fill="%s"' % (color(e.get("strokeColor"), "#1e1e1e"), sw, dash,
                                                     color(e.get("backgroundColor")) if fill else "none")
    if op < 100:
        s += ' opacity="%g"' % (op / 100.0)
    return s


def rotate(e, body):
    a = num(e, "angle")
    if not a:
        return body
    x0, y0, x1, y1 = bounds(e)
    return '<g transform="rotate(%g %g %g)">%s</g>' % (math.degrees(a), (x0 + x1) / 2, (y0 + y1) / 2, body)


def arrowhead(tip, prev, e):
    dx, dy = tip[0] - prev[0], tip[1] - prev[1]
    ln = math.hypot(dx, dy) or 1.0
    ux, uy = dx / ln, dy / ln
    size = max(10.0, num(e, "strokeWidth", 2.0) * 6)
    p1 = (tip[0] - ux * size - uy * size * 0.5, tip[1] - uy * size + ux * size * 0.5)
    p2 = (tip[0] - ux * size + uy * size * 0.5, tip[1] - uy * size - ux * size * 0.5)
    return '<polyline points="%g,%g %g,%g %g,%g" %s stroke-linejoin="round" stroke-linecap="round"/>' % (
        p1[0], p1[1], tip[0], tip[1], p2[0], p2[1], style(e, fill=False))


def element(e):
    t = e["type"]
    x, y, w, h = num(e, "x"), num(e, "y"), num(e, "width"), num(e, "height")
    if t == "rectangle":
        r = min(w, h) * 0.25 if e.get("roundness") else 0
        r = min(r, 32)
        return rotate(e, '<rect x="%g" y="%g" width="%g" height="%g" rx="%g" %s/>' % (x, y, w, h, r, style(e)))
    if t == "ellipse":
        return rotate(e, '<ellipse cx="%g" cy="%g" rx="%g" ry="%g" %s/>' % (x + w / 2, y + h / 2, w / 2, h / 2,
                                                                               style(e)))
    if t == "diamond":
        return rotate(e, '<polygon points="%g,%g %g,%g %g,%g %g,%g" %s/>' % (
            x + w / 2, y, x + w, y + h / 2, x + w / 2, y + h, x, y + h / 2, style(e)))
    if t in ("arrow", "line", "freedraw"):
        pts = [(x + float(p[0]), y + float(p[1])) for p in (e.get("points") or [])]
        if len(pts) < 2:
            return ""
        closed = t == "line" and pts[0] == pts[-1] and len(pts) > 2
        body = '<polyline points="%s" %s stroke-linejoin="round" stroke-linecap="round"/>' % (
            " ".join("%g,%g" % p for p in pts), style(e, fill=closed))
        if t == "arrow":
            if e.get("endArrowhead"):
                body += arrowhead(pts[-1], pts[-2], e)
            if e.get("startArrowhead"):
                body += arrowhead(pts[0], pts[1], e)
        return rotate(e, body)
    if t == "text":
        fs = num(e, "fontSize", 20.0)
        lh = fs * num(e, "lineHeight", 1.25)
        align = e.get("textAlign") or "left"
        anchor, ax = {"center": ("middle", x + w / 2), "right": ("end", x + w)}.get(align, ("start", x))
        lines = str(e.get("text") or "").split("\n")
        tsp = "".join('<tspan x="%g" y="%g">%s</tspan>' % (ax, y + i * lh + fs * 0.95, escape(ln) or " ")
                      for i, ln in enumerate(lines))
        op = num(e, "opacity", 100.0)
        return rotate(e, '<text font-family="%s" font-size="%g" fill="%s" text-anchor="%s"%s>%s</text>' % (
            FONTS.get(e.get("fontFamily"), SANS), fs, color(e.get("strokeColor"), "#1e1e1e"), anchor,
            ' opacity="%g"' % (op / 100.0) if op < 100 else "", tsp))
    if t in ("frame", "magicframe"):
        name = escape((e.get("name") or "").strip())
        return ('<rect x="%g" y="%g" width="%g" height="%g" rx="8" stroke="#bbbbbb" stroke-width="1" fill="none"/>'
                '<text x="%g" y="%g" font-family="%s" font-size="14" fill="#666666">%s</text>' % (
                    x, y, w, h, x + 4, y - 6, SANS, name))
    if t == "image":
        return ('<rect x="%g" y="%g" width="%g" height="%g" fill="#e9ecef" stroke="#adb5bd"/>'
                '<text x="%g" y="%g" font-family="%s" font-size="14" fill="#868e96" text-anchor="middle">image</text>'
                % (x, y, w, h, x + w / 2, y + h / 2, SANS))
    return ""


def render(els, bg, section=None):
    if section:
        box = section["box"]
    else:
        box = union(bounds(e) for e in els)
    x0, y0, x1, y1 = box[0] - PAD, box[1] - PAD, box[2] + PAD, box[3] + PAD
    w, h = max(x1 - x0, 1.0), max(y1 - y0, 1.0)
    # frames under everything, text on top: the order Excalidraw paints them in
    order = sorted(els, key=lambda e: {"frame": 0, "magicframe": 0, "text": 2}.get(e["type"], 1))
    body = "\n".join(s for s in (element(e) for e in order) if s)
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="%g %g %g %g" width="%g" height="%g">\n'
            '<rect x="%g" y="%g" width="%g" height="%g" fill="%s"/>\n%s\n</svg>\n' % (
                x0, y0, w, h, w, h, x0, y0, w, h, color(bg, "#ffffff"), body))


def main(argv):
    args = list(argv)
    want = None
    listing = False
    if "--sections" in args:
        args.remove("--sections")
        listing = True
    if "--section" in args:
        i = args.index("--section")
        if i + 1 >= len(args):
            raise Fail("--section needs NAME or N")
        want = args[i + 1]
        del args[i:i + 2]
    if listing and len(args) == 1:
        els, _ = load(args[0])
        for i, s in enumerate(sections(els), 1):
            b = s["box"]
            print("%d\t%s\t%dx%d" % (i, s["name"], round(b[2] - b[0]), round(b[3] - b[1])))
        return 0
    if len(args) != 2 or listing:
        raise Fail("usage: fleet_excalidraw_svg.py SCENE OUT.svg [--section NAME|N] | SCENE --sections")
    els, bg = load(args[0])
    sec = pick(sections(els), want) if want is not None else None
    with open(args[1], "w") as f:
        f.write(render(els, bg, sec))
    if sec:
        print("section\t%s" % sec["name"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Fail as e:
        print("FAIL %s" % e, file=sys.stderr)
        sys.exit(2)

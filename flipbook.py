"""Flipbook maker: videos / image sequences -> A4 duplex imposition PDF + riffle preview video.

usage:  python flipbook.py config.toml
see README.md for the config format.
"""
import io, os, sys, glob, shutil, subprocess
if sys.version_info < (3, 11):
    sys.exit("Python 3.11 or later is required")
import tomllib
import numpy as np
import cv2
import fitz  # PyMuPDF
from PIL import Image, ImageDraw, ImageFont

MM = 72 / 25.4          # pt per mm
DPI = 300
PX_PER_MM = DPI / 25.4

# book formats on A4 portrait: rows of 2 books, height chosen to fill the paper exactly
FORMATS = {
    "pattern":   {"rows": 4, "binding": 15},   # 102 x 64.3 mm, 8 books
    "flipmania": {"rows": 5, "binding": 32},   # 102 x 50.2 mm, 10 books (FLIPMANIA-like)
    "seigensha": {"rows": 6, "binding": 37},   # 102 x 40.8 mm, 12 books (Seigensha-like)
}
IMG_EXT = (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff")
ORIENTS = ("landscape", "portrait", "portrait-bottom")

# font candidates (Windows / macOS / Linux); the first one found is used
FONTS = {
    "gothic": ["C:/Windows/Fonts/YuGothM.ttc", "C:/Windows/Fonts/meiryo.ttc",
               "/System/Library/Fonts/ヒラギノ角ゴシック W4.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"],
    "gothic-bold": ["C:/Windows/Fonts/YuGothB.ttc", "C:/Windows/Fonts/meiryob.ttc",
                    "/System/Library/Fonts/ヒラギノ角ゴシック W7.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"],
    "latin-bold": ["C:/Windows/Fonts/arialbd.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                   "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"],
}


def font(name_or_path, size):
    for p in FONTS.get(name_or_path, [name_or_path]):
        if os.path.exists(p):
            return ImageFont.truetype(p, size)
    return ImageFont.load_default(size)


# ----------------------------------------------------------------------------- config
def load_config(path):
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    base = os.path.dirname(os.path.abspath(path))
    c = {
        "paper": [210, 297], "margin": 5, "mark": 3, "bleed": 3, "format": "pattern", "pages": 64,
        "duplex": True, "output": "flipbook", "fps": 20, "frame_mode": "adaptive",
        "time_weight": 0.2, "max_crop": 0.35, "label": True, "number_start": 1,
    }
    c.update({k: v for k, v in cfg.items() if not isinstance(v, (dict, list))})
    fmt = dict(FORMATS.get(c["format"], FORMATS["pattern"]))
    fmt.update(cfg.get("book", {}))
    c["book"] = fmt
    c["staple"] = {"positions": [0.25, 0.75], "length": 10, "gray": 0.6, **cfg.get("staple", {})}
    c["cover"] = cfg.get("cover", {})
    c["books"] = cfg.get("books", [])
    c["base"] = base
    c["output"] = os.path.join(base, c["output"])
    if not c["books"]:
        sys.exit("config: at least one [[books]] entry is required")
    return c


def rel(c, p):
    return p if os.path.isabs(p) else os.path.join(c["base"], p)


# ----------------------------------------------------------------------------- geometry
class Layout:
    """All lengths in mm. Book-local coords: x from the binding edge toward the fore-edge (0..W),
    y from the top (0..H), as seen on the front side of the sheet."""

    def __init__(self, c):
        self.PW, self.PH = c["paper"]
        # top/bottom: unprintable margin + a band for the cut marks. Left/right need no margin:
        # the binding edges are the paper edges and the white gutter takes the staples.
        m, b = c["margin"] + c["mark"], c["bleed"]
        bk = c["book"]
        self.b = b
        self.rows = bk["rows"]
        self.W = bk.get("width", self.PW / 2 - b)                       # book width
        self.H = bk.get("height", (self.PH - 2 * m) / self.rows - 2 * b)  # book height
        self.g = bk["binding"]                                          # white binding gutter
        pitch = self.H + 2 * b
        if self.rows * pitch > self.PH - 2 * m + 1e-6 or 2 * self.W + 2 * b > self.PW + 1e-6:
            sys.exit(f"book {self.W:.1f}x{self.H:.1f}mm does not fit {self.rows} rows on the paper")
        top0 = (self.PH - self.rows * pitch) / 2 + b
        self.tops = [top0 + r * pitch for r in range(self.rows)]
        self.slots = 2 * self.rows

    # physical book (front side) -> page coords; right column is turned 180 degrees
    def to_page(self, slot, back, x, y):
        col, row = slot % 2, slot // 2
        top = self.tops[row]
        if col == 0:
            X, Y = x, top + y
        else:
            X, Y = self.PW - x, top + self.H - y
        if back:                      # long-edge duplex: the back is mirrored left-right
            X = self.PW - X
        return X, Y

    @staticmethod
    def viewer_to_local(orient, back, W, H):
        """viewer coords (upright as the reader holds the book) -> book-local coords"""
        if orient == "landscape":       # bound on the left; the back is seen after turning over
            return (lambda vx, vy: (W - vx, vy)) if back else (lambda vx, vy: (vx, vy))
        if orient == "portrait":        # bound on the top (book turned 90 degrees clockwise)
            return (lambda vx, vy: (vy, vx)) if back else (lambda vx, vy: (vy, H - vx))
        # portrait-bottom: bound on the bottom (book turned 90 degrees counter-clockwise)
        return (lambda vx, vy: (W - vy, H - vx)) if back else (lambda vx, vy: (W - vy, vx))

    def viewer_size(self, orient):
        return (self.W, self.H) if orient == "landscape" else (self.H, self.W)

    def binding_side(self, orient, back):
        """where the bound edge is, as the reader sees the page"""
        if orient == "portrait": return "top"
        if orient == "portrait-bottom": return "bottom"
        return "right" if back else "left"

    def image_viewer_rect(self, orient, back=False):
        """printed picture area (with bleed) in viewer coords"""
        b, g = self.b, self.g
        vw, vh = self.viewer_size(orient)
        return {"left": (g, -b, vw + b, vh + b), "right": (-b, -b, vw - g, vh + b),
                "top": (-b, g, vw + b, vh + b), "bottom": (-b, -b, vw + b, vh - g)}[self.binding_side(orient, back)]

    def face_viewer_rect(self, orient, back=False, inset=0):
        """page face without the binding gutter, in viewer coords"""
        vw, vh = self.viewer_size(orient)
        g = self.g
        return {"left": (g + inset, inset, vw - inset, vh - inset),
                "right": (inset, inset, vw - g - inset, vh - inset),
                "top": (inset, g + inset, vw - inset, vh - inset),
                "bottom": (inset, inset, vw - inset, vh - g - inset)}[self.binding_side(orient, back)]

    def away_from_binding(self, orient, back, vr, d):
        dx, dy = {"left": (d, 0), "right": (-d, 0), "top": (0, d), "bottom": (0, -d)}[self.binding_side(orient, back)]
        return (vr[0] + dx, vr[1] + dy, vr[2] + dx, vr[3] + dy)

    def local_to_viewer(self, orient, back, x, y):
        f = self.viewer_to_local(orient, back, self.W, self.H)
        o = np.array(f(0, 0)); A = np.column_stack([np.array(f(1, 0)) - o, np.array(f(0, 1)) - o])
        return tuple(np.linalg.solve(A, np.array([x, y]) - o))

    def placement(self, slot, back, orient, vrect):
        """viewer rect -> (page Rect in pt, PIL transpose op or None)"""
        f = self.viewer_to_local(orient, back, self.W, self.H)
        vx0, vy0, vx1, vy1 = vrect
        corners = [self.to_page(slot, back, *f(vx, vy)) for vx, vy in [(vx0, vy0), (vx1, vy0), (vx0, vy1)]]
        o, r, d = [np.array(p) for p in corners]
        right, down = r - o, d - o
        xs = [o[0], r[0], d[0], (r + d - o)[0]]; ys = [o[1], r[1], d[1], (r + d - o)[1]]
        rect = fitz.Rect(min(xs) * MM, min(ys) * MM, max(xs) * MM, max(ys) * MM)
        sx, sy = np.sign(right), np.sign(down)
        if sx[0] > 0 and sy[1] > 0: op = None
        elif sx[0] < 0 and sy[1] < 0: op = Image.ROTATE_180
        elif sx[1] > 0 and sy[0] < 0: op = Image.ROTATE_270     # image turned 90 deg clockwise
        elif sx[1] < 0 and sy[0] > 0: op = Image.ROTATE_90      # image turned 90 deg counter-clockwise
        else: raise RuntimeError("mirrored placement")
        return rect, op

    def trim_rect_page(self, slot):
        xs, ys = zip(*[self.to_page(slot, False, x, y) for x, y in [(0, 0), (self.W, self.H)]])
        return min(xs), min(ys), max(xs), max(ys)

    def image_rect_page(self, slot):
        b, g = self.b, self.g
        xs, ys = zip(*[self.to_page(slot, False, x, y) for x, y in [(g, -b), (self.W + b, self.H + b)]])
        return min(xs), min(ys), max(xs), max(ys)


# ----------------------------------------------------------------------------- sources
def read_source(c, spec):
    """yield (index, BGR frame) over the requested range; returns total via first call of count"""
    src = rel(c, spec["source"])
    if os.path.isdir(src):
        files = sorted(f for f in glob.glob(os.path.join(src, "*")) if f.lower().endswith(IMG_EXT))
        a, e = spec.get("first", 0), spec.get("last", len(files) - 1)
        files = files[a:e + 1]
        def gen():
            for i, f in enumerate(files):
                yield i, cv2.cvtColor(np.array(Image.open(f).convert("RGB")), cv2.COLOR_RGB2BGR)
        return len(files), gen
    cap = cv2.VideoCapture(src)
    if not cap.isOpened():
        sys.exit(f"cannot open {src}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    cap.release()
    a = int(spec.get("start", 0) * fps)
    e = min(n - 1, int(spec["end"] * fps) if "end" in spec else n - 1)
    def gen():
        cap = cv2.VideoCapture(src)
        cap.set(cv2.CAP_PROP_POS_FRAMES, a)
        for i in range(e - a + 1):
            ok, fr = cap.read()
            if not ok: break
            yield i, fr
        cap.release()
    return e - a + 1, gen


def choose_frames(c, spec, n, gen, pages):
    mode = spec.get("frame_mode", c["frame_mode"])
    if mode == "uniform" or n <= pages:
        idx = np.linspace(0, n - 1, pages).round().astype(int)
        return list(idx), None
    # adaptive: equal steps of visible (grayscale) change, blended with elapsed time
    prev, cum = None, [0.0]
    for i, fr in gen():
        g = cv2.resize(cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY), (160, 160 * fr.shape[0] // fr.shape[1])).astype(np.float32) / 255
        if prev is not None:
            cum.append(cum[-1] + float(np.abs(g - prev).mean()))
        prev = g
    cum = np.array(cum)
    if cum[-1] <= 0:
        return list(np.linspace(0, len(cum) - 1, pages).round().astype(int)), cum
    tw = spec.get("time_weight", c["time_weight"])
    curve = (1 - tw) * cum / cum[-1] + tw * np.arange(len(cum)) / max(1, len(cum) - 1)
    targets = np.linspace(0, 1, pages)
    idx = [int(min(np.searchsorted(curve, t), len(curve) - 1)) for t in targets]
    for i in range(1, pages):                       # strictly increasing when possible
        if idx[i] <= idx[i - 1] and idx[i - 1] + 1 < len(curve): idx[i] = idx[i - 1] + 1
    return idx, cum


def fit_frame(img, size_px, spec, max_crop):
    """crop (cover) or letterbox (contain) a PIL image to size_px; returns image, crop loss"""
    tw, th = size_px
    sw, sh = img.size
    ta = tw / th
    fit = spec.get("fit", "auto")
    fx, fy = spec.get("focus", [0.5, 0.5])
    if sw / sh > ta: cw, ch = sh * ta, sh
    else: cw, ch = sw, sw / ta
    loss = 1 - (cw * ch) / (sw * sh)
    if fit == "contain" or (fit == "auto" and loss > max_crop):
        s = min(tw / sw, th / sh)
        out = Image.new("RGB", (tw, th), tuple(spec.get("background", [255, 255, 255])))
        im = img.resize((round(sw * s), round(sh * s)), Image.LANCZOS)
        out.paste(im, ((tw - im.width) // 2, (th - im.height) // 2))
        return out, loss, "contain"
    x0, y0 = (sw - cw) * fx, (sh - ch) * fy
    return img.crop((x0, y0, x0 + cw, y0 + ch)).resize((tw, th), Image.LANCZOS), loss, "cover"


def prepare_anim(c, L, spec, key, report):
    """extract, select and crop the pages of one animation into the cache; returns (dir, orient)"""
    pages = c["pages"]
    d = os.path.join(c["output"] + "_cache", key)
    n, gen = read_source(c, spec)
    if n == 0:
        sys.exit(f"no frames in {spec['source']}")
    first = next(gen())[1]
    orient = spec.get("orientation", "landscape")
    if orient not in ORIENTS:
        sys.exit(f"orientation must be one of {ORIENTS}")
    vr = L.image_viewer_rect(orient)              # same size on the back (mirrored gutter)
    size = (round((vr[2] - vr[0]) * PX_PER_MM), round((vr[3] - vr[1]) * PX_PER_MM))
    idx, _ = choose_frames(c, spec, n, gen, pages)
    os.makedirs(d, exist_ok=True)
    want = {}
    for p, i in enumerate(idx): want.setdefault(i, []).append(p + 1)
    loss = mode = None
    for i, fr in gen():
        if i in want:
            img = Image.fromarray(cv2.cvtColor(fr, cv2.COLOR_BGR2RGB))
            out, loss, mode = fit_frame(img, size, spec, c["max_crop"])
            for p in want[i]:
                out.save(os.path.join(d, f"p{p:03d}.jpg"), quality=92)
            if i == max(want): break
    report.append(f"{key}: {spec['source']}  frames={n}  orientation={orient}  fit={mode}  crop={loss:.0%}"
                  + ("   ** large crop: consider focus / fit / orientation" if loss > c["max_crop"] else ""))
    return d, orient


# ----------------------------------------------------------------------------- cover images
def text_into_box(img, text, box, fontname, align="center"):
    font_ = lambda sz: font(fontname, sz)
    d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = box
    d.rectangle((x0 - 6, y0 - 6, x1 + 6, y1 + 6), fill="white")   # erase a little beyond the box
    size = 8
    while True:                     # largest size whose glyph height fits the box
        f = font_(size + 1)
        bb = d.textbbox((0, 0), text, font=f)
        if bb[3] - bb[1] > y1 - y0 or bb[2] - bb[0] > x1 - x0: break
        size += 1
    f = font_(size)
    bb = d.textbbox((0, 0), text, font=f)
    w = bb[2] - bb[0]
    x = {"center": (x0 + x1 - w) / 2, "right": x1 - w, "left": x0}[align] - bb[0]
    d.text((x, (y0 + y1) / 2 - (bb[1] + bb[3]) / 2), text, font=f, fill="black")


def on_white(path):
    im = Image.open(path).convert("RGBA")
    bg = Image.new("RGBA", im.size, "white"); bg.alpha_composite(im)
    return bg.convert("RGB")


def cover_image(c, side, vol):
    cv = c["cover"]
    path = cv.get(side)
    if not path: return None
    img = on_white(rel(c, path))
    lab = cv.get(f"{side}_label")
    if lab:
        text_into_box(img, lab.replace("{n}", str(vol)), cv[f"{side}_label_box"],
                      cv.get(f"{side}_label_font", "latin-bold"),
                      cv.get(f"{side}_label_align", "center"))
    if cv.get(f"{side}_trim", True):           # drop surrounding white so the content can be fitted
        a = np.array(img.convert("L")) < 200
        if a.any():
            ys, xs = np.where(a); m = 10
            img = img.crop((max(0, xs.min() - m), max(0, ys.min() - m),
                            min(img.width, xs.max() + m), min(img.height, ys.max() + m)))
    return img


# ----------------------------------------------------------------------------- pdf
def jpeg(img, op):
    if op is not None: img = img.transpose(op)
    b = io.BytesIO(); img.save(b, "JPEG", quality=90); return b.getvalue()


def png(img, op):
    if op is not None: img = img.transpose(op)
    b = io.BytesIO(); img.save(b, "PNG"); return b.getvalue()


def fit_rect(vrect, size):
    x0, y0, x1, y1 = vrect
    s = min((x1 - x0) / size[0], (y1 - y0) / size[1])
    w, h = size[0] * s, size[1] * s
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    return (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)


def draw_cut_lines(page, L):
    imgs = [L.image_rect_page(s) for s in range(L.slots)]
    trims = [L.trim_rect_page(s) for s in range(L.slots)]
    W, H = L.PW, L.PH
    def segs(blocks, total):
        out, pos = [], 0
        for a, b in sorted(blocks):
            if a > pos: out.append((pos, a))
            pos = max(pos, b)
        if pos < total: out.append((pos, total))
        return out
    lw = 0.15 * MM
    for y in sorted({t[1] for t in trims} | {t[3] for t in trims}):
        for a, b in segs([(r[0], r[2]) for r in imgs if r[1] <= y <= r[3]], W):
            page.draw_line((a * MM, y * MM), (b * MM, y * MM), color=(0, 0, 0), width=lw)
    for x in sorted({t[0] for t in trims} | {t[2] for t in trims}):
        if x <= 0 or x >= W: continue           # binding edges are the paper edges: no cut
        for a, b in segs([(r[1], r[3]) for r in imgs if r[0] <= x <= r[2]], H):
            page.draw_line((x * MM, a * MM), (x * MM, b * MM), color=(0, 0, 0), width=lw)


def staple_spans(c, L, slots, anims):
    """per slot: list of (y0, y1) along the binding (book-local mm).
    positions = "cover": the upper staple is centred on the top of the front cover artwork and the
    lower one on its bottom (each sticks out by half its length); otherwise fractions of the height."""
    st, out = c["staple"], []
    half = st["length"] / 2
    for s, bk in enumerate(slots):
        if st["positions"] == "cover" and c["cover"].get("front"):
            orient = anims[bk["front"]][1]
            img = cover_image(c, "front", c["number_start"] + s)
            vr = cover_rect(c, L, orient, False, img.size)
            ys = [L.viewer_to_local(orient, False, L.W, L.H)(vx, vy)[1] for vx, vy in [(vr[0], vr[1]), (vr[2], vr[3])]]
            y0, y1 = min(ys), max(ys)
            out.append([(y0 - half, y0 + half), (y1 - half, y1 + half)])
        else:
            pos = st["positions"] if isinstance(st["positions"], list) else [0.25, 0.75]
            out.append([(L.H * f - half, L.H * f + half) for f in pos])
    return out


def cover_rect(c, L, orient, back, size):
    side = "back" if back else "front"
    vr = fit_rect(L.face_viewer_rect(orient, back, inset=c["cover"].get(f"{side}_inset", c["cover"].get("inset", 4))), size)
    return L.away_from_binding(orient, back, vr, c["cover"].get(f"{side}_shift", 0))


def draw_staples(page, L, c, slot, spans):
    st = c["staple"]
    x = L.g / 2
    for ya, yb in spans:
        p0, p1 = L.to_page(slot, False, x, ya), L.to_page(slot, False, x, yb)
        page.draw_line((p0[0] * MM, p0[1] * MM), (p1[0] * MM, p1[1] * MM),
                       color=(st["gray"],) * 3, width=0.5 * MM)


def draw_label(page, L, slot, back, text):
    # tiny collation label in the binding gutter, bottom corner (hidden once bound)
    X, Y = L.to_page(slot, back, 6, L.H - 2)   # 6mm in from the paper edge: printable
    rot = 180 if (slot % 2 == 1) != back else 0
    page.insert_text((X * MM, Y * MM), text, fontsize=4, color=(0.6, 0.6, 0.6), rotate=rot)


def build_pdf(c, L, slots, anims, path, spans):
    doc = fitz.open()
    def newpage():
        return doc.new_page(width=L.PW * MM, height=L.PH * MM)
    vol = lambda s: c["number_start"] + s
    sides = ["front", "back"] if c["duplex"] else ["front"]
    # cover sheet
    if c["cover"].get("front") or c["cover"].get("back"):
        for side in sides:
            pg = newpage()
            for s, bk in enumerate(slots):
                img = cover_image(c, side, vol(s))
                orient = anims[bk["front"]][1]
                if img is not None:
                    back = side == "back"
                    rect, op = L.placement(s, back, orient, cover_rect(c, L, orient, back, img.size))
                    pg.insert_image(rect, stream=png(img, op))
                if side == "front": draw_staples(pg, L, c, s, spans[s])
                if c["label"]: draw_label(pg, L, s, side == "back", f"vol.{vol(s)} {side}")
            draw_cut_lines(pg, L)
    # pages
    P = c["pages"]
    for n in range(1, P + 1):
        for side in sides:
            pg = newpage()
            for s, bk in enumerate(slots):
                key = bk["front"] if side == "front" else bk.get("back")
                if not key: continue
                d, orient = anims[key]
                p = n if side == "front" else P + 1 - n
                img = Image.open(os.path.join(d, f"p{p:03d}.jpg"))
                rect, op = L.placement(s, side == "back", orient, L.image_viewer_rect(orient, side == "back"))
                pg.insert_image(rect, stream=jpeg(img, op))
                if c["label"]: draw_label(pg, L, s, side == "back", f"vol.{vol(s)} {'A' if side == 'front' else 'B'}{p:02d}")
            draw_cut_lines(pg, L)
    doc.save(path, deflate=True, garbage=3)
    return doc.page_count


# ----------------------------------------------------------------------------- preview
def face_image(L, c, d, orient, back, p, scale, spans):
    """what the reader sees on one page: trimmed face with white binding gutter and staple marks"""
    vw, vh = L.viewer_size(orient)
    face = Image.new("RGB", (round(vw * scale), round(vh * scale)), "white")
    img = Image.open(os.path.join(d, f"p{p:03d}.jpg"))
    vr = L.image_viewer_rect(orient, back)
    k = img.width / (vr[2] - vr[0])
    crop = (round((max(vr[0], 0) - vr[0]) * k), round((max(vr[1], 0) - vr[1]) * k),
            round((min(vr[2], vw) - vr[0]) * k), round((min(vr[3], vh) - vr[1]) * k))
    part = img.crop(crop)
    x0, y0 = max(vr[0], 0), max(vr[1], 0)
    part = part.resize((round((min(vr[2], vw) - x0) * scale), round((min(vr[3], vh) - y0) * scale)), Image.LANCZOS)
    face.paste(part, (round(x0 * scale), round(y0 * scale)))
    dr = ImageDraw.Draw(face)
    for ya, yb in spans:                        # staple marks are only printed on the cover,
        pts = [L.local_to_viewer(orient, back, L.g / 2, y) for y in (ya, yb)]   # shown here as a guide
        dr.line([(x * scale, y * scale) for x, y in pts], fill=(170, 170, 170), width=3)
    return face


def build_preview(c, L, slots, anims, path, spans):
    tmp = c["output"] + "_preview_frames"
    shutil.rmtree(tmp, ignore_errors=True); os.makedirs(tmp)
    big = font("gothic-bold", 34)
    small = font("gothic", 22)
    seen, n = [], 0
    P = c["pages"]
    for s, bk in enumerate(slots):
        pair = (bk["front"], bk.get("back"))
        if pair in seen: continue
        seen.append(pair)
        vols = [str(c["number_start"] + i) for i, b in enumerate(slots) if (b["front"], b.get("back")) == pair]
        for side, key in [("表", pair[0]), ("裏", pair[1])]:
            if not key: continue
            d, orient = anims[key]
            vw, vh = L.viewer_size(orient)
            scale = min(860 / vw, 820 / vh)
            for p in range(1, P + 1):
                face = face_image(L, c, d, orient, side == "裏", p, scale, spans[s])
                fr = Image.new("RGB", (1920, 1080), (24, 24, 28))
                dr = ImageDraw.Draw(fr)
                dr.text((60, 30), f"vol.{','.join(vols)}　{side}：{key}", font=big, fill="white")
                dr.text((60, 80), f"page {p:02d} / {P}   ({orient}, {vw:.0f}x{vh:.0f}mm)", font=small, fill=(170, 170, 180))
                y = 130 + (820 - face.height) // 2
                fr.paste(face, (60 + (860 - face.width) // 2, y))
                fr.paste(face.convert("L").convert("RGB"), (1000 + (860 - face.width) // 2, y))
                dr.text((60, 1030), "カラー", font=small, fill=(170, 170, 180))
                dr.text((1000, 1030), "モノクロ印刷のイメージ", font=small, fill=(170, 170, 180))
                hold = 8 if p in (1, P) else 1
                for _ in range(hold):
                    fr.save(os.path.join(tmp, f"{n:05d}.png"), compress_level=1); n += 1
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-framerate", str(c["fps"]), "-i", os.path.join(tmp, "%05d.png"),
                    "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", path], check=True)
    shutil.rmtree(tmp, ignore_errors=True)


# ----------------------------------------------------------------------------- main
def assign_slots(c, L):
    """expand [[books]] entries with count into the slot list; fill leftovers round-robin"""
    entries = c["books"]
    slots = []
    for e in entries:
        slots += [e] * int(e.get("count", 0))
    if len(slots) > L.slots:
        sys.exit(f"{len(slots)} books requested but the sheet has {L.slots} slots")
    i = 0
    while len(slots) < L.slots:
        slots.append(entries[i % len(entries)]); i += 1
    return slots


def main(cfg_path):
    c = load_config(cfg_path)
    L = Layout(c)
    print(f"format {c['format']}: book {L.W:.1f} x {L.H:.1f} mm, picture {L.W - L.g:.1f} mm wide "
          f"(+{L.b}mm bleed), {L.slots} books per A4, {c['pages']} pages")
    # normalise entries: front/back may be a source path or a table
    for e in c["books"]:
        for side in ("front", "back"):
            if isinstance(e.get(side), str): e[side] = {"source": e[side]}
    specs, keys = {}, {}
    for e in c["books"]:
        for side in ("front", "back"):
            sp = e.get(side)
            if not sp: continue
            k = sp.get("name") or os.path.splitext(os.path.basename(sp["source"].rstrip("/\\")))[0]
            specs[k] = sp; keys[id(sp)] = k
    for e in c["books"]:
        e["front"] = keys[id(e["front"])] if e.get("front") else None
        e["back"] = keys[id(e["back"])] if e.get("back") else None
    slots = assign_slots(c, L)
    report, anims = [], {}
    for k, sp in specs.items():
        print("preparing", k, flush=True)
        anims[k] = prepare_anim(c, L, sp, k, report)
    os.makedirs(os.path.dirname(c["output"]) or ".", exist_ok=True)
    spans = staple_spans(c, L, slots, anims)
    n = build_pdf(c, L, slots, anims, c["output"] + ".pdf", spans)
    print(f"pdf: {c['output']}.pdf  ({n} pages, print duplex / flip on long edge / 100%)")
    if shutil.which("ffmpeg"):
        build_preview(c, L, slots, anims, c["output"] + "_preview.mp4", spans)
        print(f"preview: {c['output']}_preview.mp4")
    else:
        print("preview: skipped (ffmpeg not found)")
    print("\n".join(report))
    for s, bk in enumerate(slots):
        print(f"  vol.{c['number_start'] + s}: front={bk['front']} back={bk.get('back')}")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1])

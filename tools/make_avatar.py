"""Zev MongoDB Transfer profile picture: gold-rim badge in the Movie Hub family style.

Emerald (MongoDB green) inside, a database cylinder sending file packets along an
arrow to a paper-plane channel, and a white Z + gold T monogram.

Outputs (in assets/avatar/):
  zev_transfer.png           2048x2048 still (rendered at 4096, box-downsampled)
  zev_transfer.mp4           800x800 H.264 yuv420p, 30 fps, 4 s seamless loop, no audio
                             (frame 0 == the still: Telegram uses it as the static fallback)
  zev_transfer_preview.gif   320x320 preview of the loop
  zev_transfer_sizes.png     contact sheet at 160 and 40 px on light and dark

Shapes are signed-distance fields in a 640-unit design space with analytic
anti-aliasing (frame, rim, sunburst and gloss follow the Movie Hub badge generator).
Needs numpy and ffmpeg on PATH (no Pillow). Run:  python tools/make_avatar.py
"""
import math
import struct
import subprocess
import zlib
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets" / "avatar"
C = 320.0                       # design-space centre (canvas is 640 units)
FPS, SECONDS = 30, 4
NF = FPS * SECONDS
GOLD = (245, 197, 66)
WHITE = (246, 244, 252)
SLATE = (28, 24, 36)
INNER = ((40, 178, 104), (18, 112, 64), (6, 56, 34))      # emerald: centre, mid, edge


# ------------------------------------------------------------------ SDF primitives
def circ(px, py, cx, cy, r):
    return np.hypot(px - cx, py - cy) - r


def rrect(px, py, cx, cy, hw, hh, r):
    qx, qy = np.abs(px - cx) - hw + r, np.abs(py - cy) - hh + r
    return np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - r


def seg(px, py, ax, ay, bx, by, r):
    ex, ey = bx - ax, by - ay
    t = np.clip(((px - ax) * ex + (py - ay) * ey) / (ex * ex + ey * ey), 0, 1)
    return np.hypot(px - ax - t * ex, py - ay - t * ey) - r


def ellipse(px, py, cx, cy, rx, ry):
    k0 = np.hypot((px - cx) / rx, (py - cy) / ry)
    k1 = np.hypot((px - cx) / rx ** 2, (py - cy) / ry ** 2)
    return k0 * (k0 - 1) / np.maximum(k1, 1e-6)


def poly(px, py, pts):
    d = np.full(px.shape, np.inf, np.float32)
    s = np.ones(px.shape, np.float32)
    for i in range(len(pts)):
        (ax, ay), (bx, by) = pts[i], pts[i - 1]
        ex, ey, wx, wy = bx - ax, by - ay, px - ax, py - ay
        t = np.clip((wx * ex + wy * ey) / (ex * ex + ey * ey), 0, 1)
        d = np.minimum(d, (wx - t * ex) ** 2 + (wy - t * ey) ** 2)
        c1, c2, c3 = py >= ay, py < by, ex * wy > ey * wx
        s = np.where((c1 & c2 & c3) | (~c1 & ~c2 & ~c3), -s, s)
    return s * np.sqrt(d)


def union(*ds):
    return np.minimum.reduce(ds)


def grad(t, stops):
    t = np.clip(t, 0, 1)
    out = np.empty(t.shape + (3,), np.float32)
    for ch in range(3):
        out[..., ch] = np.interp(t, [p for p, _ in stops], [c[ch] for _, c in stops])
    return out


class Canvas:
    def __init__(self, shape, bg, aa):
        self.img = np.empty(shape + (3,), np.float32)
        self.img[:] = bg
        self.aa = aa                                   # design units per output pixel

    def cov(self, d, aa=None):
        return np.clip(0.5 - d / (aa or self.aa), 0, 1)

    def blend(self, a, col):
        a = np.asarray(a, np.float32)[..., None]
        self.img *= 1 - a
        self.img += np.asarray(col, np.float32) * a

    def fill(self, d, col, alpha=1.0, aa=None):
        self.blend(self.cov(d, aa) * alpha, col)

    def soft(self, d, col, alpha, blur):
        self.blend(alpha * np.clip(0.5 - d / blur, 0, 1), col)


def glint_pos(t):
    """Diagonal position of the rim glint, or None when off."""
    if not 0.62 <= t <= 0.92:
        return None
    return -60 + (t - 0.62) / 0.30 * 1020


def pulse(t, t0, w=0.045):
    """Gaussian bump at t0 on a 0-1 loop (wraps, so the loop stays seamless)."""
    d = (t - t0 + 0.5) % 1 - 0.5
    return math.exp(-(d / w) ** 2)


# ------------------------------------------------------------------ monogram + icon
def zt(cv, X, Y, cx, cy, u, w):
    """White Z + gold T ligature, same stroke language as the Movie Hub MH."""
    P = lambda x, y: (cx + x * u, cy + y * u)  # noqa: E731
    r = w / 2
    z = [(P(-2.9, -2), P(-0.5, -2)), (P(-0.5, -2), P(-2.9, 2)), (P(-2.9, 2), P(-0.5, 2))]
    t = [(P(0.4, -2), P(2.9, -2)), (P(1.65, -2), P(1.65, 2))]
    dz = union(*[seg(X, Y, *a, *b, r) for a, b in z])
    dt = union(*[seg(X, Y, *a, *b, r) for a, b in t])
    cv.fill(np.minimum(dz, dt) - 9, SLATE, 0.55)        # keyline so it reads on the sunburst
    cv.fill(dz, WHITE)
    cv.fill(dt, GOLD)


PACKETS = 3
ARROW_Y = C + 92
ARROW_X0, ARROW_X1 = C - 58, C + 62


def packet_phase(t, i):
    """Two trips per loop per packet, evenly staggered (seamless at t = 1)."""
    return (2 * t + i / PACKETS) % 1


def icon_transfer(cv, X, Y, t, aa):
    """Database cylinder -> arrow with moving file packets -> paper-plane channel."""
    # left: database cylinder with glowing rings
    cx, rx, ry, yt, yb = C - 142, 62, 17, C + 34, C + 150

    def cyl(px, py):
        side = np.maximum(np.abs(px - cx) - rx, np.maximum(yt - py, py - yb))
        return union(side, ellipse(px, py, cx, yb, rx, ry), ellipse(px, py, cx, yt, rx, ry))

    cv.soft(cyl(X - 8, Y - 12), (0, 20, 8), 0.45, 24)
    cv.fill(cyl(X, Y), SLATE)
    cv.fill(ellipse(X, Y, cx, yt, rx, ry), (50, 46, 64))
    dim, hot = np.array((46, 140, 92), np.float32), np.array((150, 255, 196), np.float32)
    for k in range(3):
        ys = yt + 40 * k
        e = np.abs(ellipse(X, Y, cx, ys, rx, ry)) - 3
        ring = e if k == 0 else np.maximum(e, ys - Y)
        g = max(pulse(t, (0.0 + 0.5 * j + 0.06 * k) % 1, 0.06) for j in range(2))
        cv.fill(ring, dim + (hot - dim) * g)

    # right: channel disc with a paper plane; its ring flashes when a packet lands
    px_, py_, pr = C + 142, C + 92, 62
    land = max(pulse(packet_phase(t, i), 0.97, 0.05) for i in range(PACKETS))
    cv.soft(circ(X - 8, Y - 12, px_, py_, pr), (0, 20, 8), 0.45, 24)
    cv.fill(circ(X, Y, px_, py_, pr), SLATE)
    ring_col = np.array((70, 120, 150)) + (np.array((150, 225, 255)) - (70, 120, 150)) * land
    cv.fill(np.abs(circ(X, Y, px_, py_, pr - 5)) - 3, ring_col)
    s = 1.55
    plane = poly(X, Y, [(px_ - 30 * s, py_ + 2 * s), (px_ + 26 * s, py_ - 22 * s),
                        (px_ + 14 * s, py_ + 26 * s), (px_ - 2 * s, py_ + 14 * s)])
    cv.fill(plane, WHITE)
    cv.fill(seg(X, Y, px_ - 2 * s, py_ + 14 * s, px_ + 20 * s, py_ - 16 * s, 2.2), (150, 170, 190))

    # arrow
    cv.fill(seg(X, Y, ARROW_X0, ARROW_Y, ARROW_X1 - 18, ARROW_Y, 6), GOLD)
    head = poly(X, Y, [(ARROW_X1 - 26, ARROW_Y - 20), (ARROW_X1 + 4, ARROW_Y),
                       (ARROW_X1 - 26, ARROW_Y + 20)])
    cv.fill(head, GOLD)

    # file packets riding the arrow (fade in at the source, out at the target)
    for i in range(PACKETS):
        p = packet_phase(t, i)
        x = ARROW_X0 + 4 + p * (ARROW_X1 - ARROW_X0 - 22)
        a = min(1.0, p / 0.12, (1 - p) / 0.12)
        cv.fill(rrect(X, Y, x, ARROW_Y - 30, 11, 14, 3), WHITE, a)
        cv.fill(seg(X, Y, x - 5, ARROW_Y - 33, x + 5, ARROW_Y - 33, 1.6), SLATE, a)
        cv.fill(seg(X, Y, x - 5, ARROW_Y - 27, x + 3, ARROW_Y - 27, 1.6), SLATE, a)

    zt(cv, X, Y, C, C - 78, 31, 40)


# ------------------------------------------------------------------ badge
def draw(X, Y, aa, t=0.0):
    cv = Canvas(X.shape, (14, 17, 42), aa)
    rimcol = grad(Y / 640, [(0.08, (255, 240, 180)), (0.35, (226, 164, 44)), (0.55, (255, 220, 120)),
                            (0.92, (140, 90, 24))])
    cv.soft(circ(X, Y, C, C + 10, 300), (0, 0, 0), 0.5, 30)
    cv.fill(circ(X, Y, C, C, 300), rimcol)
    cv.fill(np.abs(circ(X, Y, C, C, 300)) - 2, (255, 248, 214), 0.6)
    g = glint_pos(t)
    if g is not None:
        band = np.exp(-(((X + Y) / math.sqrt(2) - g) / 26) ** 2)
        rim = np.maximum(circ(X, Y, C, C, 298), -circ(X, Y, C, C, 258))
        cv.blend(0.8 * band * cv.cov(rim), (255, 252, 236))
    cv.fill(circ(X, Y, C, C, 258), (100, 58, 16))
    # emerald velvet with a slowly turning 16-ray sunburst (45 deg per loop = seamless)
    r = np.hypot(X - C, Y - C)
    vel = grad(r / 250, [(0, INNER[0]), (0.7, INNER[1]), (1, INNER[2])])
    ph = (np.arctan2(Y - C, X - C) - t * math.pi / 4) / (2 * math.pi) * 16
    k = np.floor(ph)
    de = np.minimum(ph - k, k + 1 - ph) * (2 * math.pi / 16) * r
    ray = np.clip(np.where(k % 2 == 0, 0.5 + de / aa, 0.5 - de / aa), 0, 1)
    vel *= (1 - 0.07 * ray)[..., None]
    cv.fill(circ(X, Y, C, C, 250), vel)
    icon_transfer(cv, X, Y, t, aa)
    cv.fill(np.maximum(circ(X, Y, C, C - 150, 210), circ(X, Y, C, C, 248)), (255, 255, 255), 0.10, aa=6)
    return cv.img


def render(size, ss=1, t=0.0, strip=256):
    """Render size x size, supersampled ss x ss, in horizontal strips to bound memory."""
    m = size * ss
    s = 640.0 / m
    xs = ((np.arange(m) + 0.5) * s).astype(np.float32)
    out = np.empty((size, size, 3), np.float32)
    rows = strip * ss
    for r0 in range(0, m, rows):
        ys = ((np.arange(r0, min(r0 + rows, m)) + 0.5) * s).astype(np.float32)
        Xg, Yg = np.meshgrid(xs, ys)
        part = draw(Xg, Yg, s, t)
        h = part.shape[0] // ss
        out[r0 // ss:r0 // ss + h] = part.reshape(h, ss, size, ss, 3).mean((1, 3))
    return out


def to8(img, dither=False):
    if dither:
        img = img + np.random.default_rng(7).uniform(-0.5, 0.5, img.shape).astype(np.float32)
    return np.clip(img, 0, 255).round().astype(np.uint8)


def write_png(path, a):
    h, w, _ = a.shape
    raw = b"".join(b"\x00" + a[y].tobytes() for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def size_sheet(path):
    """The badge cropped to a circle at 160 and 40 px, on light and dark."""
    pw, h = 300, 200
    sheet = np.zeros((h, 2 * pw, 3), np.uint8)
    for p, bg in enumerate(((255, 255, 255), (23, 33, 43))):
        ox = p * pw
        sheet[:, ox:ox + pw] = bg
        x = ox + 30
        for s, ss in ((160, 4), (40, 8)):
            img = render(s, ss=ss)
            yy, xx = np.mgrid[0:s * 4, 0:s * 4]
            m = (np.hypot(xx + 0.5 - s * 2, yy + 0.5 - s * 2) < s * 2).reshape(s, 4, s, 4).mean((1, 3))[..., None]
            yo = (h - s) // 2
            sheet[yo:yo + s, x:x + s] = np.clip(img * m + np.array(bg) * (1 - m), 0, 255).round()
            x += s + 30
    write_png(path, sheet)


def main():
    import sys
    OUT.mkdir(parents=True, exist_ok=True)
    jobs = sys.argv[1:] or ["sheet", "still", "loop"]
    if "sheet" in jobs:
        size_sheet(OUT / "zev_transfer_sizes.png")
        print("wrote zev_transfer_sizes.png")
    if "still" in jobs:
        write_png(OUT / "zev_transfer.png", to8(render(2048, ss=2), dither=True))
        print("wrote zev_transfer.png")
    if "loop" in jobs:
        mp4, size = OUT / "zev_transfer.mp4", 800
        enc = subprocess.Popen(
            ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
             "-s", f"{size}x{size}", "-framerate", str(FPS), "-i", "-", "-an",
             "-c:v", "libx264", "-preset", "veryslow", "-crf", "18", "-g", str(NF),
             "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
             "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
             "-movflags", "+faststart", str(mp4)], stdin=subprocess.PIPE)
        for f in range(NF):
            enc.stdin.write(to8(render(size, ss=1, t=f / NF)).tobytes())
        enc.stdin.close()
        if enc.wait():
            raise SystemExit("ffmpeg mp4 encode failed")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4), "-vf",
                        "fps=15,scale=320:320:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];"
                        "[b][p]paletteuse=dither=bayer:bayer_scale=4", "-loop", "0",
                        str(OUT / "zev_transfer_preview.gif")], check=True)
        print("wrote zev_transfer.mp4, zev_transfer_preview.gif")


if __name__ == "__main__":
    main()

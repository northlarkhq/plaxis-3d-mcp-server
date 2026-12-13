"""Draw the extension's icon: packaging/icon.png (256 x 256, RGBA). The build copies it; run this only to change it.

    .venv\\Scripts\\python scripts\\make_icon.py        (about 2 minutes: pure Python, 4 x 4 supersampling)

Icon "A2": the plaxis-2d icon (displacement contours below an excavation between two white walls, navy rounded
square) made 3D: a soil block in oblique projection, the excavation cut into its front and top, walls running
back along the top, three strut levels seen through the pit. A point (u, v, k) of the block (u across, v down,
k back from 0 to 1) is drawn at (x0 + u, y0 + v) + k * (dx, -dy) on a 64-unit square.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "packaging" / "icon.png"

BG = "#123047"
CONTOURS = (("#1f5a84", 1.0), ("#2f8fb3", 0.72), ("#5cc0a0", 0.5), ("#f0d64a", 0.3), ("#ec6a3c", 0.15))
WHITE, WALL_TOP, EDGE = "#e8eef2", "#c3d0da", "#5b97bd"
PIT_BACK, PIT_SIDE, PIT_FLOOR = "#0b2132", "#1c4f73", "#0f2c43"

# the block: front face top-left (X0, Y0), size W x H, depth vector (DX, DY); the pit from U0 to U1, PD deep
X0, Y0, W, H, DX, DY = 7.0, 22.0, 38.0, 34.0, 13.0, 11.0
U0, U1, PD = 0.3 * W, 0.7 * W, 0.36 * H
WALL, WALL_DEPTH = 3.2, 0.72 * H
STRUTS = ((3.2, 0.2), (3.2, 0.55), (3.2, 0.9))  # (depth below the top, position back)


def _rgb(c: str) -> tuple[int, int, int]:
    return int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)


def _mix(a: str, b: str, t: float) -> str:
    ra, rb = _rgb(a), _rgb(b)
    return "#%02x%02x%02x" % tuple(round(ra[i] + (rb[i] - ra[i]) * t) for i in range(3))


def _rounded(x, y, x0, y0, w, h, r) -> bool:
    if not (x0 <= x <= x0 + w and y0 <= y <= y0 + h):
        return False
    cx = min(max(x, x0 + r), x0 + w - r)
    cy = min(max(y, y0 + r), y0 + h - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _poly(x, y, pts) -> bool:
    inside, j = False, len(pts) - 1
    for i in range(len(pts)):
        xi, yi = pts[i]
        xj, yj = pts[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def _p(u, v, k):
    return X0 + u + k * DX, Y0 + v - k * DY


def _quad(*corners):
    return [_p(*c) for c in corners]


def _front(u, v) -> str:
    """The 2D icon's contour bulb, centred a little above the pit floor so the pit cuts its top off."""
    cu, cv, ru, rv = (U0 + U1) / 2, PD + H * 0.12, W * 0.62, H * 0.62
    colour = CONTOURS[0][0]
    for fill, k in CONTOURS:
        if ((u - cu) / (ru * k)) ** 2 + ((v - cv + (1 - k) * rv * 0.27) / (rv * k)) ** 2 <= 1:
            colour = fill
    return colour


SIDE = _mix(CONTOURS[0][0], "#000000", 0.22)


def colour(x: float, y: float) -> str | None:
    """Painter's order: pit interior, struts, side face, top face (slot open), front face (pit open), edges,
    walls."""

    if not _rounded(x, y, 0, 0, 64, 64, 14):
        return None
    c = BG
    if _poly(x, y, _quad((U0, 0, 1), (U1, 0, 1), (U1, PD, 1), (U0, PD, 1))):
        c = PIT_BACK
    if _poly(x, y, _quad((U0, 0, 0), (U0, 0, 1), (U0, PD, 1), (U0, PD, 0))):
        c = PIT_SIDE
    if _poly(x, y, _quad((U0, PD, 0), (U1, PD, 0), (U1, PD, 1), (U0, PD, 1))):
        c = PIT_FLOOR
    for v, k in STRUTS:
        if _poly(x, y, _quad((U0, v - 0.8, k), (U1, v - 0.8, k), (U1, v + 0.8, k), (U0, v + 0.8, k))):
            c = WALL_TOP
    if _poly(x, y, _quad((W, 0, 0), (W, 0, 1), (W, H, 1), (W, H, 0))):
        c = SIDE
    if _poly(x, y, _quad((0, 0, 0), (W, 0, 0), (W, 0, 1), (0, 0, 1))):
        k = (Y0 - y) / DY
        if not (U0 <= x - X0 - k * DX <= U1):
            c = _mix("#2c6e96", "#1f5578", k)
    if _poly(x, y, _quad((0, 0, 0), (W, 0, 0), (W, H, 0), (0, H, 0))):
        u, v = x - X0, y - Y0
        if not (U0 <= u <= U1 and v <= PD):
            c = _front(u, v)
    e = 0.45
    (rx0, ry0), (rx1, ry1), (rxb, ryb) = _p(W, 0, 0), _p(W, 0, 1), _p(W, H, 0)
    for q in (_quad((0, -e, 0), (U0 - WALL, -e, 0), (U0 - WALL, e, 0), (0, e, 0)),
              _quad((U1 + WALL, -e, 0), (W, -e, 0), (W, e, 0), (U1 + WALL, e, 0)),
              [(rx0, ry0), (rx1, ry1), (rx1, ry1 + 2 * e), (rx0, ry0 + 2 * e)],
              [(rx0 - e, ry0), (rx0 + e, ry0), (rxb + e, ryb), (rxb - e, ryb)]):
        if _poly(x, y, q):
            c = EDGE
    for ua, ub in ((U0 - WALL, U0), (U1, U1 + WALL)):
        if _poly(x, y, _quad((ua, 0, 0), (ub, 0, 0), (ub, 0, 1), (ua, 0, 1))):
            c = WALL_TOP
        if _poly(x, y, _quad((ua, 0, 0), (ub, 0, 0), (ub, WALL_DEPTH, 0), (ua, WALL_DEPTH, 0))):
            c = WHITE
    return c


def _row(py: int, size: int = 256, samples: int = 4) -> bytes:
    scale = 64.0 / size
    row = bytearray([0])
    for px in range(size):
        r = g = b = a = 0
        for sy in range(samples):
            for sx in range(samples):
                c = colour((px + (sx + 0.5) / samples) * scale, (py + (sy + 0.5) / samples) * scale)
                if c is None:
                    continue
                rgb = _rgb(c)
                r, g, b, a = r + rgb[0], g + rgb[1], b + rgb[2], a + 1
        n = samples * samples
        row.extend((round(r / a), round(g / a), round(b / a), round(255 * a / n)) if a else (0, 0, 0, 0))
    return bytes(row)


def write(path: Path = OUT, size: int = 256) -> Path:
    from concurrent.futures import ProcessPoolExecutor
    with ProcessPoolExecutor() as pool:
        rows = list(pool.map(_row, range(size), chunksize=8))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))
    return path


if __name__ == "__main__":
    print(write())

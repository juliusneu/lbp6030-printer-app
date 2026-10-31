"""Halftoning: 8-bit gray pages at 600x600 dpi -> printer pixel values.

Pure black (text, rules) is kept sharp; gray areas get a clustered-dot screen and a tone curve; thin gray
features (hairlines, small gray text) are drawn as solid strokes so they stay visible.
"""
import functools

import numpy as np

from . import native, rows

# Nominal ink -> ink sent to the printer. Lifts light grays (otherwise invisible) and keeps white text on
# dark gray readable.
TONE = [(0.0, 0.0), (0.05, 0.12), (0.10, 0.16), (0.25, 0.27), (0.50, 0.47), (0.75, 0.68), (0.90, 0.84),
        (0.95, 0.91), (1.0, 1.0)]
TONER_SAVE_FACTOR = 0.55
# Darkness -> 4-bit pixel level for solid (unscreened) gray strokes.
FLAT = [(0.0, 0.0), (0.02, 3.0), (0.25, 5.0), (0.5, 8.0), (0.75, 10.5), (0.9, 12.5), (1.0, 14.0)]
_LUT = np.array([0, 4, 9, 14], dtype=np.uint8)   # black coverage of a 400-dpi row in half rows -> level


def tone(ink, points=TONE):
    xs, ys = zip(*points)
    return np.interp(ink, xs, ys)


def tone_curve(toner_save=False):
    return [(x, y * TONER_SAVE_FACTOR) for x, y in TONE] if toner_save else TONE


def flat_level(d):
    xs, ys = zip(*FLAT)
    return np.rint(np.interp(d, xs, ys)).astype(np.uint8)


def tiled(t, y0, x0, h, w):
    return t[np.ix_((np.arange(h) + y0) % t.shape[0], (np.arange(w) + x0) % t.shape[1])]


# Threshold tiles: values in (0, 1); a pixel is black where ink > threshold.

def bayer_tile(n=4):
    m = np.array([[0]])
    while m.shape[0] < n:
        m = np.block([[4 * m, 4 * m + 2], [4 * m + 3, 4 * m + 1]])
    return (m.astype(np.float64) + 0.5) / (n * n)


def cluster45_tile(p=8):
    """45-degree clustered dots on square pixels, 600*sqrt(2)/p lpi (p=8: 106 lpi)."""
    y, x = np.mgrid[0:p, 0:p]
    s = np.cos(2 * np.pi * (x + y) / p) + np.cos(2 * np.pi * (x - y) / p)
    order = np.lexsort((x.ravel(), y.ravel(), -np.round(s.ravel(), 9)))
    rank = np.empty(p * p, dtype=np.int64)
    rank[order] = np.arange(p * p)
    return (rank.reshape(p, p) + 0.5) / (p * p)


def native_tile(v1=(5, 1), v2=(-1, 3), size=16):
    """Clustered dots on the printer's 600x400 grid with the dot lattice v1, v2 (in pixels). The default lattice
    gives ~122 lpi, puts the same ink in every row (no stripes) and repeats every 16 px, a distance the band codec
    copies cheaply. Every cell grows in the same order, so there is no slow texture."""
    k, x = np.mgrid[0:size, 0:size]
    (a, b), (c, d) = v1, v2
    det = a * d - b * c
    s = (d * x - c * k) / det
    t = (-b * x + a * k) / det
    ds, dt = s - np.floor(s + 0.5), t - np.floor(t + 0.5)
    spot = np.cos(2 * np.pi * ds) + np.cos(2 * np.pi * dt)
    key = np.round(np.round(-spot, 9) * 1e6 + np.round(np.arctan2(dt, ds), 9) * 10 + np.hypot(ds, dt), 6)
    uniq = np.unique(key.ravel())
    assert len(uniq) == abs(det)
    return (np.searchsorted(uniq, key) + 0.5) / abs(det)


def screen_native(d, t, n):
    """Toned ink d against screen thresholds t -> 4-bit levels. Each dot grows one pixel at a time; the pixel currently
    growing gets an intermediate level, which gives cell_area * 14 smooth steps while dots stay crisp. n: the cell
    area (16)."""
    v = np.clip(d * n - (t * n - 0.5), 0.0, 1.0)
    v = np.where(d <= 0, 0.0, np.where(d >= 1, 1.0, v))
    return np.rint(v * 14).astype(np.uint8)


def _and_window(m, r, axis):
    """out[i] = AND of m[i - r .. i + r] along axis (of a 2-D array), unset outside the array; by doubling the
    window span"""
    if r <= 0:
        return m.copy()
    n, size = m.shape[axis], 2 * r + 1

    def at(a, b):                                     # the slice a:b along axis
        return (slice(a, b), slice(None)) if axis == 0 else (slice(None), slice(a, b))
    shape = list(m.shape)
    shape[axis] += 2 * r
    w = np.zeros(shape, dtype=bool)
    w[at(r, r + n)] = m
    span = 1                                          # w[i] = AND of the padded m[i .. i + span - 1]
    while 2 * span <= size:
        w = w[at(0, -span)] & w[at(span, None)]
        span *= 2
    return w[at(0, n)] & w[at(size - span, size - span + n)]


def erode(m, ry, rx):
    return _and_window(_and_window(m, rx, 1), ry, 0)


def dilate(m, ry, rx):
    return ~erode(~m, ry, rx)


def split_gray(gray_mask, thin_r, near_r):
    """-> (large gray areas incl. thin bits close to them, thin gray features standing on white)"""
    big = dilate(erode(gray_mask, *thin_r), *thin_r) & gray_mask
    thin = gray_mask & ~big
    near = thin & dilate(big, *near_r)
    return big | near, thin & ~near


def _split_gray(g, thin_r, near_r, y, n):
    """split_gray of the gray pixels of a window of rows (0 < g < 255), for its rows y..y+n; in C (native/raster.c)
    if available"""
    if native.library():
        return native.split_gray(np.ascontiguousarray(g), thin_r, near_r, y, n)
    return tuple(x[y:y + n] for x in split_gray((g > 0) & (g < 255), thin_r, near_r))


@functools.lru_cache(maxsize=None)
def _native_levels(toner_save, thin_boost, n):
    """render_native's gray levels for every pair of source pixels, key = full * 256 + half (the rows weighted 1 and
    1/2): solid[key] for thin features and screened[threshold index * 65536 + key] in gray areas, both at least the
    black level"""
    key = np.arange(65536)
    full, half = (key >> 8).astype(np.uint8), (key & 255).astype(np.uint8)
    black = _LUT[(full == 0).astype(np.int32) * 2 + (half == 0)]
    fi, hi = (full > 0) & (full < 255), (half > 0) & (half < 255)
    w_gray = ((fi * 2.0 + hi) / 3.0).astype(np.float32)               # gray share of the output pixel
    s = (np.where(fi, 1.0 - full / 255.0, 0.0) * 2.0 + np.where(hi, 1.0 - half / 255.0, 0.0)) / 3.0
    ink = np.where(w_gray > 0, s / np.maximum(w_gray, 1e-6), 0.0).astype(np.float32).astype(np.float64)
    d = tone(ink, tone_curve(toner_save))
    solid = np.maximum(black, flat_level(np.minimum(1.0, d + thin_boost) * (d > 0)))
    screened = [np.maximum(black, screen_native(d, t, n)) for t in np.unique(native_tile())]   # (one at a time:
    return solid, np.concatenate(screened)                                                    # 8 bytes an entry)


def render_native(gray600, rows400, toner_save=False, thin_boost=0.25, chunk=512):
    """Page for the 4 bpp 600x400 mode -> levels 0..14. Black keeps the area mapping of 1.5 source rows per
    output row (levels 0/4/9/14); gray areas are averaged onto the 400-dpi rows and
    screened where at least half of a pixel is gray; thin gray features are solid, darkened by thin_boost.
    The page is an array or a rows.Page; the levels come back as the same kind, made `chunk` rows at a time. Gray
    levels come from tables over the two source pixels of an output pixel."""
    page = rows.Page((rows400, gray600.shape[1]), _native(rows.Window(gray600), rows400, toner_save, thin_boost, chunk))
    return rows.like(gray600, page)


def _native(src, rows400, toner_save, thin_boost, chunk):
    h600, w = src.shape
    k = np.arange(rows400)
    m, even = k // 2, (k % 2) == 0
    full_rows, half_rows = np.where(even, 3 * m, 3 * m + 1), np.where(even, 3 * m - 1, 3 * m + 2)
    reach = 2 * 3 + 14                                # split_gray below looks this many rows away
    tile, c = native_tile(), native.library()         # levels in C (native/raster.c) or with numpy
    tidx = np.searchsorted(np.unique(tile), tile)     # threshold index of each place in the tile
    offset = None
    for k0 in range(0, rows400, chunk):
        k1 = min(rows400, k0 + chunk)
        a, b = max(0, k0 - reach), min(rows400, k1 + reach)
        hi = min(h600, max(full_rows[b - 1], half_rows[k1 - 1]) + 1)       # the source rows used for k0..k1
        lo = min(hi, max(0, min(full_rows[a], half_rows[k0])))
        win = np.ascontiguousarray(src(lo, hi))

        def rows600(r):                               # source rows, white outside the page
            res = np.full((len(r), w), 255, dtype=np.uint8)
            ok = (r >= 0) & (r < h600)
            res[ok] = win[r[ok] - lo]
            return res
        if c:
            out, gray = native.black4(win, lo, h600, k0, k1, _LUT)
        else:
            full = rows600(full_rows[k0:k1])
            out = _LUT[(full == 0).view(np.uint8) * 2 + (rows600(half_rows[k0:k1]) == 0)]
            gray = ((full > 0) & (full < 255)).any()
        if gray:                                      # gray: at least half of a pixel (its full source)
            full = rows600(full_rows[a:b])
            areas, thin = _split_gray(full, (3, 4), (14, 20), k0 - a, k1 - k0)
            n = int(round(1.0 / (2 * tiled(tile, k0, 0, min(16, k1 - k0), min(16, w)).min())))
            solid, screened = _native_levels(toner_save, thin_boost, n)
            if c:
                native.gray4(win, lo, h600, k0, k1, areas, thin, screened, solid, tidx, out)
                del full, areas, thin                 # not kept while the generator waits
                yield out
                continue
            if offset is None:
                offset = tiled(tidx << 16, 0, 0, 16, w)   # threshold index * 65536
            for r0 in range(k0, k1, 128):             # 128 rows at a time: index arrays take 8 bytes a pixel
                r1 = min(k1, r0 + 128)
                i = slice(r0 - k0, r1 - k0)
                key = full[r0 - a:r1 - a].astype(np.intp) << 8 | rows600(half_rows[r0:r1])
                if areas[i].any():
                    np.copyto(out[i], np.take(screened, key + offset[np.arange(r0, r1) % 16]), where=areas[i])
                if thin[i].any():
                    np.copyto(out[i], np.take(solid, key), where=thin[i])
            del full, areas, thin, key
        yield out


@functools.lru_cache(maxsize=None)
def _dots_2bpp(toner_save, thin_boost):
    """render_600_2bpp for every gray value (rows) and position in an 8x8 tile (columns): toner in gray areas, toner
    in thin gray features"""
    g = np.arange(256).astype(np.uint8)
    gray = (g > 0) & (g < 255)
    d = tone(np.where(gray, 1.0 - g.astype(np.float32) / 255.0, 0.0), tone_curve(toner_save)).astype(np.float32)
    d = d[:, None, None]
    areas = d > cluster45_tile(8)
    thin = (np.minimum(1.0, d + thin_boost) > tiled(bayer_tile(4), 0, 0, 8, 8)) & (d > 0)
    return areas.reshape(256, 64), thin.reshape(256, 64)


def render_600_2bpp(gray600, toner_save=False, thin_boost=0.25, chunk=512):
    """Page for the 2 bpp 600x600 mode -> values 0 or 3. No row conversion in this mode, so a 45-degree 106 lpi
    clustered screen works without stripes; thin gray features get a fine 4x4 dither of the darkened ink. The page is
    an array or a rows.Page; the values come back as the same kind, made `chunk` rows at a time."""
    return rows.like(gray600, rows.Page(gray600.shape, _dots(rows.Window(gray600), toner_save, thin_boost, chunk)))


def _dots(src, toner_save, thin_boost, chunk):
    h, w = src.shape
    reach = 2 * 4 + 20                                # split_gray below looks this many rows away
    areas_on = thin_on = col = None
    for y0 in range(0, h, chunk):
        y1 = min(h, y0 + chunk)
        a, b = max(0, y0 - reach), min(h, y1 + reach)
        g = src(a, b)
        own = g[y0 - a:y1 - a]
        v = (own == 0).view(np.uint8) * 3
        if ((own > 0) & (own < 255)).any():           # gray
            if areas_on is None:
                areas_on, thin_on = (x.ravel() for x in _dots_2bpp(toner_save, thin_boost))
                col = np.arange(w) % 8
            areas, thin = _split_gray(g, (4, 4), (20, 20), y0 - a, y1 - y0)
            for r0 in range(y0, y1, 128):             # 128 rows at a time: index arrays take 8 bytes a pixel
                r1, i = min(y1, r0 + 128), slice(r0 - y0, min(y1, r0 + 128) - y0)
                idx = own[i].astype(np.intp) * 64 + (np.arange(r0, r1) % 8 * 8)[:, None] + col
                v[i][(areas[i] & areas_on[idx]) | (thin[i] & thin_on[idx])] = 3
            del areas, thin, idx
        yield v

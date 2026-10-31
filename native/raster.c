/* Raster work in C: the same results as the Python versions in render.py, which are the reference; the tests compare
   both. Built by lbp6030/native.py with bandcodec.c. */
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* `rows` lines of PWG Raster / Apple Raster line coding from data[pos], as render._unpack_python: into out (rows *
   line_bytes bytes; NULL: only skipped). Returns the position after them, or -1 if the data ends first; *left: how many
   more times the last line repeats. A pixel or literal cut off by the end of the data adds the bytes there are. */
long lbp_unpack(const uint8_t *data, long len, long pos, long line_bytes, long bpp, int urf, uint8_t *out, long rows,
                long *left) {
    long y = 0, rep = 0, done = 0;
    while (y < rows) {
        if (pos >= len)
            return -1;
        rep = (long)data[pos++] + 1;
        uint8_t *line = out ? out + y * line_bytes : NULL;
        long n = 0;                                     /* bytes of the line so far; may pass its end */
        while (n < line_bytes) {
            if (pos >= len)
                return -1;
            int c = data[pos++];
            if (c < 128) {                              /* the next pixel c + 1 times */
                long m = len - pos < bpp ? len - pos : bpp;
                if (!line || !m)
                    n += m * (c + 1);
                else if (m == 1) {
                    long k = c + 1 < line_bytes - n ? c + 1 : line_bytes - n;
                    memset(line + n, data[pos], k);
                    n += c + 1;
                } else
                    for (int j = 0; j <= c && n < line_bytes; j++)
                        for (long b = 0; b < m && n < line_bytes; b++)
                            line[n++] = data[pos + b];
                pos += bpp;
            } else if (c == 128 && urf) {               /* white to the end of the line */
                long k = (line_bytes - n) / bpp * bpp;
                if (line)
                    memset(line + n, 0xFF, k);
                n += k;
            } else {                                    /* 257 - c literal pixels; PWG: 128 is 129 of them */
                long m = (257 - c) * bpp, have = len - pos < m ? len - pos : m;
                if (line)
                    memcpy(line + n, data + pos, have < line_bytes - n ? have : line_bytes - n);
                n += have;
                pos += m;
            }
        }
        done = rep < rows - y ? rep : rows - y;
        if (out)
            for (long k = 1; k < done; k++)
                memcpy(out + (y + k) * line_bytes, line, line_bytes);
        y += done;
    }
    *left = rep - done;
    return pos;
}

/* snap_antialiasing on a window of `rows` rows of width w, as render._snap_python: out gets rows y..y+n-1 of it.
   T: the window with near-black / near-white snapped (<= dark: 0, >= light: 255); G: T is gray. Gray pixels with a
   black pixel in their 3x3 neighbourhood are snapped to black or white, unless they are in a gray area (within 2
   pixels of a 5x5 square of G). As in the numpy masks, an erosion is false and a dilation true where its
   neighbourhood leaves the window. Works row by row, with rings of mask rows. Returns -1 if out of memory. */
static void threshold(const uint8_t *s, long w, int dark, int light, uint8_t *t, uint8_t *g, uint8_t *z) {
    for (long j = 0; j < w; j++) {
        uint8_t v = s[j] <= dark ? 0 : s[j] >= light ? 255 : s[j];
        t[j] = v;
        g[j] = (uint8_t)(v - 1) < 254;
        z[j] = v == 0;
    }
}

int lbp_snap(const uint8_t *src, long rows, long w, long y, long n, int dark, int light, uint8_t *out) {
    enum { RING = 8 };
    uint8_t *mem = malloc((size_t)w * (3 * RING + 4));
    if (!mem)
        return -1;
    uint8_t *ge = mem, *ee = mem + RING * w, *zd = mem + 2 * RING * w;   /* rings: G eroded, E dilated, Z dilated
                                                                             (along the row) */
    uint8_t *t = mem + 3 * RING * w, *g = t + w, *z = g + w, *e = z + w;
    long q0 = y - 4 > 0 ? y - 4 : 0, q1 = y + n + 4 < rows ? y + n + 4 : rows;
#define ROW(ring, k) ((ring) + ((k) % RING) * w)
    for (long q = q0; q < q1 + 4; q++) {
        if (q < q1) {                                   /* window row q */
            uint8_t *a = ROW(ge, q), *d = ROW(zd, q);
            threshold(src + q * w, w, dark, light, t, g, z);
            for (long j = 0; j < w; j++)
                a[j] = 0;
            for (long j = 2; j + 2 < w; j++)
                a[j] = g[j - 2] & g[j - 1] & g[j] & g[j + 1] & g[j + 2];
            for (long j = 0; j < w; j++)
                d[j] = 1;
            for (long j = 1; j + 1 < w; j++)
                d[j] = z[j - 1] | z[j] | z[j + 1];
        }
        long r = q - 2;                                 /* E (G eroded 5x5) row r, dilated along the row */
        if (r >= y - 2 && r < y + n + 2 && r >= 0 && r < rows) {
            uint8_t *b = ROW(ee, r);
            if (r >= 2 && r + 2 < rows) {
                const uint8_t *a0 = ROW(ge, r + RING - 2), *a1 = ROW(ge, r + RING - 1), *a2 = ROW(ge, r),
                              *a3 = ROW(ge, r + 1), *a4 = ROW(ge, r + 2);
                for (long j = 0; j < w; j++)
                    e[j] = a0[j] & a1[j] & a2[j] & a3[j] & a4[j];
            } else
                memset(e, 0, w);
            for (long j = 0; j < w; j++)
                b[j] = 1;
            for (long j = 2; j + 2 < w; j++)
                b[j] = e[j - 2] | e[j - 1] | e[j] | e[j + 1] | e[j + 2];
        }
        long i = q - 4;                                 /* output row i */
        if (i >= y && i < y + n) {
            uint8_t *o = out + (i - y) * w;
            threshold(src + i * w, w, dark, light, t, g, z);
            if (i < 2 || i + 2 >= rows) {               /* all in a gray area (the dilation leaves the window) */
                memcpy(o, t, w);
                continue;
            }
            const uint8_t *b0 = ROW(ee, i + RING - 2), *b1 = ROW(ee, i + RING - 1), *b2 = ROW(ee, i),
                          *b3 = ROW(ee, i + 1), *b4 = ROW(ee, i + 2), *d0 = ROW(zd, i + RING - 1),
                          *d1 = ROW(zd, i), *d2 = ROW(zd, i + 1);
            for (long j = 0; j < w; j++) {
                uint8_t snap = g[j] & ~(b0[j] | b1[j] | b2[j] | b3[j] | b4[j]) & (d0[j] | d1[j] | d2[j]);
                o[j] = snap ? (t[j] < 128 ? 0 : 255) : t[j];
            }
        }
    }
#undef ROW
    free(mem);
    return 0;
}

/* Source row r of the 4 bpp mode's output row k (screens._native): the row weighted 1 (full) or 1/2 (half); NULL
   outside the page (white). win holds source rows lo.. */
static const uint8_t *source_row(const uint8_t *win, long lo, long h600, long w, long k, int full) {
    long m = k / 2, r = k % 2 ? 3 * m + (full ? 1 : 2) : 3 * m - (full ? 0 : 1);
    return r >= 0 && r < h600 ? win + (r - lo) * w : NULL;
}

/* render_native's black levels for output rows k0..k1 into out (screens._black4_python): lut[2 * (full is black) +
   (half is black)]. Returns 1 if a full row has gray. */
int lbp_black4(const uint8_t *win, long lo, long h600, long w, long k0, long k1, const uint8_t *lut, uint8_t *out) {
    uint8_t gray = 0, l0 = lut[0], l1 = lut[1], l2 = lut[2], l3 = lut[3];
    for (long k = k0; k < k1; k++) {
        const uint8_t *f = source_row(win, lo, h600, w, k, 1), *h = source_row(win, lo, h600, w, k, 0);
        uint8_t *o = out + (k - k0) * w;
        if (f && h)
            for (long j = 0; j < w; j++)
                o[j] = f[j] == 0 ? (h[j] == 0 ? l3 : l2) : (h[j] == 0 ? l1 : l0);
        else if (f || h)
            for (long j = 0; j < w; j++)
                o[j] = f ? (f[j] == 0 ? l2 : l0) : (h[j] == 0 ? l1 : l0);
        else
            memset(o, l0, w);
        if (f)
            for (long j = 0; j < w; j++)
                gray |= (uint8_t)(f[j] - 1) < 254;
    }
    return gray;
}

/* render_native's gray levels for output rows k0..k1 (screens._gray4_python): where areas, the screened level of the
   full and half source pixels at the threshold of the pixel's place in the 16 x 16 tile (tidx); where thin, the
   solid level. */
void lbp_gray4(const uint8_t *win, long lo, long h600, long w, long k0, long k1, const uint8_t *areas,
               const uint8_t *thin, const uint8_t *screened, const uint8_t *solid, const uint8_t *tidx, uint8_t *out) {
    for (long k = k0; k < k1; k++) {
        const uint8_t *f = source_row(win, lo, h600, w, k, 1), *h = source_row(win, lo, h600, w, k, 0);
        const uint8_t *a = areas + (k - k0) * w, *t = thin + (k - k0) * w, *ti = tidx + (k % 16) * 16;
        uint8_t *o = out + (k - k0) * w;
        for (long j = 0; j < w; j++)
            if (a[j] | t[j]) {
                long key = (long)(f ? f[j] : 255) << 8 | (h ? h[j] : 255);
                o[j] = t[j] ? solid[key] : screened[(long)ti[j % 16] << 16 | key];
            }
    }
}

/* pipeline._pack: rows of w values -> rows of ls bytes, the left pixel in the high bits, bpp 4 or 2 */
void lbp_pack(const uint8_t *v, long rows, long w, int bpp, uint8_t *out, long ls) {
    int per = 8 / bpp;
    for (long y = 0; y < rows; y++) {
        const uint8_t *s = v + y * w;
        uint8_t *o = out + y * ls;
        memset(o, 0, ls);
        if (bpp == 4)
            for (long j = 0; j + 1 < w; j += 2)
                o[j / 2] = (uint8_t)(s[j] << 4) | s[j + 1];
        else
            for (long j = 0; j + 3 < w; j += 4)
                o[j / 4] = (uint8_t)(s[j] << 6) | (uint8_t)(s[j + 1] << 4) | (uint8_t)(s[j + 2] << 2) | s[j + 3];
        for (long j = w - w % per; j < w; j++)          /* the last pixels of an odd row */
            o[j / per] |= (uint8_t)(s[j] << (8 - bpp * (j % per + 1)));
    }
}

/* q[j] = p[j] & p[j + k] for j < n (p: n + k bytes) */
static void and_shifted(const uint8_t *restrict p, long n, long k, uint8_t *restrict q) {
    for (long j = 0; j < n; j++)
        q[j] = p[j] & p[j + k];
}

/* screens.erode (dilate = 0) or screens.dilate (dilate = 1) of a rows x w mask (bytes 0 / 1) into out: the AND (OR)
   of the (2 ry + 1) x (2 rx + 1) rectangle around each pixel, unset (set) where it leaves the mask. Along a row by
   doubling spans (p, q: w + 2 rx + 1 bytes each), down the columns by run lengths (run: w). */
static void morph(const uint8_t *m, long rows, long w, long ry, long rx, int dilate, uint8_t *out, uint8_t *t,
                  uint8_t *p, uint8_t *q, uint16_t *run) {
    long nx = 2 * rx + 1, ny = 2 * ry + 1, span = 1;
    uint16_t cap = ny < 65535 ? (uint16_t)ny : 65535;   /* run lengths count up to ny */
    uint8_t inv = dilate ? 1 : 0;                       /* dilate(m) = ~erode(~m) */
    while (2 * span <= nx)
        span *= 2;
    for (long i = 0; i < rows; i++) {                   /* t: erosion along the row */
        const uint8_t *s = m + i * w;
        uint8_t *ti = t + i * w, *a = p, *b = q;
        for (long j = 0; j < w; j++)
            a[j] = s[j] ^ inv;
        memset(a + w, 0, nx);                           /* past the row end: unset */
        memset(b + w, 0, nx);
        for (long k = 1; k < span; k *= 2) {           /* a[j]: AND of the span from j */
            and_shifted(a, w, k, b);
            uint8_t *x = a;
            a = b;
            b = x;
        }
        for (long j = 0; j < rx && j < w; j++)
            ti[j] = 0;
        if (rx < w)
            and_shifted(a, w - rx, nx - span, ti + rx);
    }
    memset(run, 0, w * sizeof *run);
    for (long r = 0; r < rows; r++) {                   /* down the columns: row r - ry is done at row r */
        const uint8_t *tr = t + r * w;
        for (long j = 0; j < w; j++) {
            uint16_t n = run[j] < cap ? run[j] + 1 : cap;
            run[j] = tr[j] ? n : 0;
        }
        if (r >= ry) {
            uint8_t *o = out + (r - ry) * w;
            for (long j = 0; j < w; j++)
                o[j] = (run[j] >= cap) ^ inv;
        }
    }
    for (long i = rows - ry > 0 ? rows - ry : 0; i < rows; i++)
        memset(out + i * w, inv, w);
}

/* screens.split_gray of the gray pixels of a window of rows (0 < v < 255), for its rows y..y+n: areas = big gray
   areas and the thin bits near them, thin = the other thin gray features. thin_r (ty, tx), near_r (ry, rx).
   Returns -1 if out of memory. */
int lbp_split_gray(const uint8_t *g, long rows, long w, long ty, long tx, long ry, long rx, long y, long n,
                   uint8_t *areas, uint8_t *thin) {
    long size = rows * w, row = w + 2 * (tx > rx ? tx : rx) + 1;
    uint8_t *mem = malloc(4 * size + 2 * row);
    uint16_t *run = malloc(w * sizeof *run);
    if (!mem || !run) {
        free(mem);
        free(run);
        return -1;
    }
    uint8_t *m = mem, *a = m + size, *b = a + size, *t = b + size, *p = t + size, *q = p + row;
    for (long k = 0; k < size; k++)
        m[k] = (uint8_t)(g[k] - 1) < 254;
    morph(m, rows, w, ty, tx, 0, a, t, p, q, run);      /* a: m eroded */
    morph(a, rows, w, ty, tx, 1, b, t, p, q, run);      /* b: big = that dilated, and m */
    for (long k = 0; k < size; k++)
        b[k] &= m[k];
    morph(b, rows, w, ry, rx, 1, a, t, p, q, run);      /* a: big dilated, for the thin bits near big areas */
    for (long k = y * w; k < (y + n) * w; k++) {
        uint8_t th = m[k] & !b[k], near = th & a[k];
        areas[k - y * w] = b[k] | near;
        thin[k - y * w] = th & !near;
    }
    free(mem);
    free(run);
    return 0;
}

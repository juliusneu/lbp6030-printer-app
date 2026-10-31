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

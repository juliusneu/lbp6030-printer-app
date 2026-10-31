/* Raster work in C: the same results as the Python versions in render.py, which are the reference; the tests compare
   both. Built by lbp6030/native.py with bandcodec.c. */
#include <stdint.h>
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

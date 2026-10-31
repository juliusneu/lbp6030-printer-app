/* Band compression in C: the same bytes as bandcodec.BandEncoder (Python) and the same verdicts as
   bandcodec.check_band. The Python versions are the reference; the tests compare both. Format: docs/PROTOCOL.md
   section 5. Built by lbp6030/native.py on first use. */
#include <stdint.h>
#include <string.h>

#define XOR 0x43
#define MAX_COUNT (127 * 128 + 127)
#define MIN_COPY 2

typedef struct {
    uint8_t *out;
    long n, cap;
    uint64_t acc;
    int nacc;
} Writer;

static int put(Writer *w, uint32_t v, int n) {         /* n <= 32; MSB first, every byte XOR 0x43 */
    w->acc = (w->acc << n) | v;
    w->nacc += n;
    while (w->nacc >= 8) {
        if (w->n >= w->cap)
            return -1;
        w->nacc -= 8;
        w->out[w->n++] = (uint8_t)(((w->acc >> w->nacc) & 0xFF) ^ XOR);
    }
    w->acc &= ((uint64_t)1 << w->nacc) - 1;
    return 0;
}

static int number(Writer *w, int v) {                   /* a count 0..127, as BitWriter.number */
    if (v == 0)
        return put(w, 0x3F, 6);
    if (v == 1)
        return put(w, 0, 2);
    if (v < 4)
        return put(w, v == 2 ? 3 : 2, 3);
    int k = 0;
    while (v >> (k + 2))
        k++;                                            /* k = bit length - 2 */
    return put(w, ((1u << k) - 1) << 1, k + 1) || put(w, (1u << (k + 2)) - 1 - v, k + 1);
}

static void distances(const uint8_t *p, long ls, long d[5]) {      /* R0 R2 R3 R4 R5 */
    d[0] = p[2] * ls + (int8_t)p[4];
    d[1] = p[3] * ls + (int8_t)p[5];
    d[2] = p[0];
    d[3] = p[6] | (p[7] << 8);
    d[4] = p[1];
}

static long run(const uint8_t *a, long n, long p, long limit, long d) {      /* bytes from p equal to those d back */
    if (d <= 0 || d >= n || p < d)
        return 0;
    long k = 0;
#if __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
    for (; k + 8 <= limit; k += 8) {                    /* 8 bytes at a time: the first unequal one */
        uint64_t x, y;
        memcpy(&x, a + p + k, 8);
        memcpy(&y, a + p + k - d, 8);
        if (x != y)
            return k + (__builtin_ctzll(x ^ y) >> 3);
    }
#endif
    while (k < limit && a[p + k] == a[p + k - d])
        k++;
    return k;
}

/* ls * lines raster bytes -> compressed length in out, or -1 if cap is too small */
long lbp_encode(const uint8_t *a, long ls, long lines, int last, const uint8_t *param, uint8_t *out, long cap) {
    static const uint32_t op[5] = {0x0, 0xC, 0xE, 0x1E, 0x3E};        /* R0 R2 R3 R4 R5 */
    static const int op_len[5] = {1, 4, 4, 5, 6};
    long n = ls * lines, d[5], p = 0;
    Writer w = {out, 0, cap, 0, 0};
    uint8_t stash[16];                                  /* bytes written in this band, most recent first */
    int in_stash = 0;
    distances(param, ls, d);
    while (p < n) {
        long row_end = (p / ls + 1) * ls, limit = row_end - p < MAX_COUNT ? row_end - p : MAX_COUNT, r[5],
             longest = 0;
        for (int c = 0; c < 5 && longest < limit; c++) {     /* no later command can beat a copy to the limit */
            r[c] = run(a, n, p, limit, d[c]);
            if (r[c] > longest)
                longest = r[c];
        }
        if (longest >= MIN_COPY) {                      /* the first command in R0 R2 R3 R4 R5 order is cheapest */
            int c = 0;
            while (r[c] != longest)
                c++;
            if (longest >= 128 && (put(&w, 0xFC, 8) || number(&w, (int)(longest >> 7))))
                return -1;
            if (put(&w, op[c], op_len[c]) || number(&w, (int)(longest & 127)))
                return -1;
            if (c == 1) {
                long t = d[0]; d[0] = d[1]; d[1] = t;
            } else if (c == 4) {
                long t = d[2]; d[2] = d[4]; d[4] = t;
            }
            p += longest;
            continue;
        }
        uint8_t v = a[p];
        int i = 0;
        while (i < in_stash && stash[i] != v)
            i++;
        if (i < in_stash) {
            if (put(&w, 0x2, 2) || put(&w, 15 - i, 4))
                return -1;
            memmove(stash + 1, stash, i);
        } else {
            if (v == 0 ? put(&w, 0xFD, 8) : (put(&w, 0xD, 4) || put(&w, v, 8)))
                return -1;
            if (in_stash < 16)
                in_stash++;
            memmove(stash + 1, stash, in_stash - 1);
        }
        stash[0] = v;
        p++;
    }
    if (put(&w, 0xFE, 8) || put(&w, 0, 2))             /* END, end of band */
        return -1;
    int k = (int)((32 - (w.n * 8 + w.nacc) % 32) % 32);
    if (k && put(&w, (1u << k) - 1, k))                 /* pad to 32 bits with ones */
        return -1;
    if (last && (put(&w, 0xFE, 8) || put(&w, 1, 2) || put(&w, (1u << 22) - 1, 22)))     /* END, end of page */
        return -1;
    return w.n;
}

typedef struct {
    const uint8_t *d;
    long nbits, pos;
} Reader;

static int bit(Reader *r) {                             /* -1 at the end of the stream */
    if (r->pos >= r->nbits)
        return -1;
    long p = r->pos++;
    return ((r->d[p >> 3] ^ XOR) >> (7 - (p & 7))) & 1;
}

static long bits(Reader *r, int n) {
    long v = 0;
    for (int i = 0; i < n; i++) {
        int b = bit(r);
        if (b < 0)
            return -1;
        v = (v << 1) | b;
    }
    return v;
}

static int ones(Reader *r, int limit) {
    int n = 0;
    for (;;) {
        if (n == limit)
            return n;
        int b = bit(r);
        if (b < 0)
            return -1;
        if (!b)
            return n;
        n++;
    }
}

static long read_number(Reader *r) {
    int k = ones(r, 6);
    if (k < 0)
        return -1;
    if (k == 6)
        return 0;
    if (k == 0) {
        int b = bit(r);
        if (b <= 0)
            return b < 0 ? -1 : 1;
        b = bit(r);
        return b < 0 ? -1 : (b ? 2 : 3);
    }
    long v = bits(r, k + 1);
    return v < 0 ? -1 : (1L << (k + 2)) - 1 - v;
}

/* decode_band without building the raster. 0: ok; 1: stream ended before the end marker; 2: copy outside the band;
   3: stash entry not written in this band; 4: band overrun; 5: wrong band size (*decoded = bytes); 6: a copy that
   reads past its output (IndexError in decode_band) */
int lbp_check(const uint8_t *s, long len, long ls, long lines, const uint8_t *param, long *decoded) {
    long d[5], total = ls * lines, out = 0, prefix = 0;
    int in_stash = 0;
    Reader r = {s, len * 8, 0};
    distances(param, ls, d);
    for (;;) {
        int op = ones(&r, 8), copy = -1;
        long v;
        if (op < 0)
            return 1;
        switch (op) {
        case 0: copy = 0; break;
        case 1:                                         /* REPBYTE */
            if ((v = bits(&r, 4)) < 0)
                return 1;
            if (15 - v >= in_stash)
                return 3;
            out++;
            break;
        case 2:
            if ((v = bit(&r)) < 0)
                return 1;
            if (v) {                                    /* BYTE */
                if (bits(&r, 8) < 0)
                    return 1;
                out++;
                if (in_stash < 16)
                    in_stash++;
            } else
                copy = 1;
            break;
        case 3: copy = 2; break;
        case 4: copy = 3; break;
        case 5: copy = 4; break;
        case 6:
            if ((v = bit(&r)) < 0)
                return 1;
            if (v) {                                    /* ZEROBYTE */
                out++;
                if (in_stash < 16)
                    in_stash++;
            } else {                                    /* PREFIX */
                if ((v = read_number(&r)) < 0)
                    return 1;
                prefix = 128 * v;
            }
            break;
        case 7:                                         /* END */
            if (bits(&r, 2) < 0)
                return 1;
            *decoded = out;
            return out == total ? 0 : 5;
        default: break;                                 /* 8 ones: no operation */
        }
        if (copy >= 0) {
            if ((v = read_number(&r)) < 0)
                return 1;
            long n = prefix + v, back = d[copy];
            prefix = 0;
            if (out - back < 0 || out + n > total)
                return 2;
            if (back <= 0 && n > 0)
                return 6;
            out += n;
            if (copy == 1) {
                long t = d[0]; d[0] = d[1]; d[1] = t;
            } else if (copy == 4) {
                long t = d[2]; d[2] = d[4]; d[4] = t;
            }
        }
        if (out > total)
            return 4;
    }
}

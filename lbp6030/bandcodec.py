"""Band compression: BandEncoder, check_band and decode_band. Format: docs/PROTOCOL.md section 5.

The encoder is greedy: at every position it takes the longest copy from the five copy distances, or else a literal
(stash entry, zero byte or plain byte). It only sends what the printer is seen to receive: copies of at least
2 bytes that stay inside their row and the band, and stash entries written earlier in the same band."""
import re

import numpy as np

from . import native

XOR = 0x43
MAX_COUNT = 127 * 128 + 127          # longest copy: PREFIX 127 + count 127
MIN_COPY = 2
COPIES = ("R0", "R2", "R3", "R4", "R5")
OP = {"R0": (0b0, 1), "RB": (0b10, 2), "BY": (0b1101, 4), "R2": (0b1100, 4), "R3": (0b1110, 4),
      "R4": (0b11110, 5), "R5": (0b111110, 6), "ZB": (0b11111101, 8), "PF": (0b11111100, 8),
      "END": (0b11111110, 8)}
END_BAND, END_PAGE = 0b00, 0b01


class FormatError(ValueError):
    pass


def distances(param, ls):
    """initial copy distances in bytes from the 8-byte parameter block: R0 and R2 are rows * ls + offset"""
    s8 = lambda b: b - 256 if b > 127 else b  # noqa: E731
    return {"R0": param[2] * ls + s8(param[4]), "R2": param[3] * ls + s8(param[5]),
            "R3": param[0], "R4": param[6] | (param[7] << 8), "R5": param[1]}


XOR_TABLE = bytes(b ^ XOR for b in range(256))


def _number(v):
    """(bits, length) of a count 0..127: k ones, a zero and k+1 bits N = 2**(k+2) - 1 - v (k >= 1);
    1 = 00, 2 = 011, 3 = 010; 0 = 111111"""
    if v == 0:
        return 0b111111, 6
    if v == 1:
        return 0b00, 2
    if v < 4:
        return (0b011 if v == 2 else 0b010), 3
    k = v.bit_length() - 2
    return (((1 << k) - 1) << 1 << (k + 1)) | ((1 << (k + 2)) - 1 - v), 2 * (k + 1)


def _join(a, b):
    return (a[0] << b[1]) | b[0], a[1] + b[1]


# every token as one (bits, length) code
NUMBER = [_number(v) for v in range(128)]
COPY_CODE = {c: [_join(OP[c], NUMBER[r]) for r in range(128)] for c in COPIES}
PF_CODE = [_join(OP["PF"], NUMBER[k]) for k in range(128)]
BY_CODE = [_join(OP["BY"], (b, 8)) for b in range(256)]
RB_CODE = [_join(OP["RB"], (15 - i, 4)) for i in range(16)]


def run_lengths(a, dvals, ls):
    """run[i, p] = number of bytes from p on that equal the bytes dvals[i] back, within p's row and the band,
    at most MAX_COUNT"""
    n = len(a)
    k, lines = len(dvals), n // ls
    eq = np.zeros((k, lines, ls + 1), dtype=bool)      # column ls is never equal: it ends every row
    e = np.empty(n, dtype=bool)
    for i, d in enumerate(dvals):
        if 0 < d < n:
            e[:d] = False
            np.equal(a[d:], a[:n - d], out=e[d:])
            eq[i, :, :ls] = e.reshape(lines, ls)
    stop = np.flatnonzero(~eq.reshape(-1)).astype(np.int32)
    run = np.repeat(stop, np.diff(stop, prepend=np.int32(-1)))     # the first unequal byte at or after each one
    run -= np.arange(len(run), dtype=np.int32)
    return np.minimum(run.reshape(k, lines, ls + 1)[:, :, :ls].reshape(k, n), MAX_COUNT)


def _close(out, acc, nacc, last):
    """the stream so far (bytes in out, nacc bits in acc) with the end of band (and page) marker"""
    acc, nacc = (acc << 10) | (OP["END"][0] << 2 | END_BAND), nacc + 10
    k = -nacc % 32                                    # pad to 32 bits with ones
    acc, nacc = (acc << k) | ((1 << k) - 1), nacc + k
    if last:
        acc, nacc = (acc << 32) | ((OP["END"][0] << 2 | END_PAGE) << 22) | ((1 << 22) - 1), nacc + 32
    return (bytes(out) + acc.to_bytes(nacc // 8, "big")).translate(XOR_TABLE)


class BandEncoder:
    def __init__(self, param):
        self.param = bytes(param)
        self._out = None                               # the C encoder's output buffer, kept for the next band

    def encode(self, band, ls, lines, last):
        """band: ls * lines raster bytes -> compressed data (without the band record around it)"""
        data = bytes(band)
        if len(data) != ls * lines:
            raise ValueError("band size does not match ls * lines")
        if native.library():
            return self._native(data, ls, lines, last)
        return self._heads(data, ls, lines, last)[lines]

    def _native(self, data, ls, lines, last):
        s, self._out = native.encode(data, ls, lines, last, self.param, self._out)
        return s

    def encode_python(self, band, ls, lines, last):
        """encode() without the C library: the reference"""
        return self._heads(bytes(band), ls, lines, last)[lines]

    def encode_fitted(self, band, ls, lines, last, max_stream):
        """encode, and split the band into halves (and those again) while its stream is longer than max_stream:
        [(first row, rows, stream, last)]. band: bytes, or a C-contiguous uint8 array."""
        if (band.size if isinstance(band, np.ndarray) else len(band)) != ls * lines:
            raise ValueError("band size does not match ls * lines")
        if native.library():
            data = np.frombuffer(band, dtype=np.uint8) if isinstance(band, bytes) else band.reshape(-1)
            return self._split(data, ls, 0, lines, last, max_stream)
        data = bytes(band)
        return self._fit(data, ls, 0, lines, last, max_stream, self._heads(data, ls, lines, last, max_stream))

    def _split(self, data, ls, y, h, last, max_stream):
        """encode_fitted with the C encoder, which is fast enough to encode the halves again"""
        s = self._native(data[y * ls:(y + h) * ls], ls, h, last)
        if len(s) <= max_stream or h == 1:
            return [(y, h, s, last)]
        half = h // 2
        return (self._split(data, ls, y, half, False, max_stream)
                + self._split(data, ls, y + half, h - half, last, max_stream))

    def _fit(self, data, ls, y, h, last, max_stream, heads):
        """rows y .. y + h of the band; heads: their streams from _heads, as far as known. The first half of a band
        is encoded exactly like the start of the band, so its stream comes from the same pass."""
        s = heads.get(h)
        if s is not None and (len(s) <= max_stream or h == 1):
            return [(y, h, s, last)]
        half = h // 2
        second = self._heads(data[(y + half) * ls:(y + h) * ls], ls, h - half, last, max_stream)
        return (self._fit(data, ls, y, half, False, max_stream, heads)
                + self._fit(data, ls, y + half, h - half, last, max_stream, second))

    def _heads(self, data, ls, lines, last, limit=None):
        """{rows: stream} of the band and of its first lines // 2, lines // 4, ... rows as bands of their own. Once
        the stream is longer than limit bytes, encoding stops: the longer bands are left out."""
        a = np.frombuffer(data, dtype=np.uint8)
        if len(a) != ls * lines:
            raise ValueError("band size does not match ls * lines")
        dist = distances(self.param, ls)
        dvals = sorted(set(dist.values()))
        slot = {d: i for i, d in enumerate(dvals)}
        runs = run_lengths(a, dvals, ls)
        longest = runs.max(axis=0)
        # bit i set: distance dvals[i] gives the longest copy here
        which = np.zeros(len(a), dtype=np.uint8)
        for i in range(len(dvals)):
            which |= (runs[i] == longest).view(np.uint8) << i
        # R2 swaps the R0/R2 distances, R5 the R3/R5 ones. Per swap state and mask: the first command in COPIES order
        # (the cheapest, COPIES is sorted by opcode length) whose current distance is in the mask, and the next state
        table = []
        for state in range(4):
            d = dict(dist)
            if state & 1:
                d["R0"], d["R2"] = d["R2"], d["R0"]
            if state & 2:
                d["R3"], d["R5"] = d["R5"], d["R3"]
            row = []
            for m in range(1 << len(dvals)):
                cmd = next((c for c in COPIES if m >> slot[d[c]] & 1), None)
                row.append((COPY_CODE[cmd] if cmd else None, state ^ (cmd == "R2") ^ (2 if cmd == "R5" else 0)))
            table.append(row)
        lv, wv = memoryview(longest), memoryview(which)       # only read where a token starts
        out = bytearray()
        acc = nacc = state = 0
        stash = []                    # bytes written in this band, most recent first
        p = 0
        firsts = {lines >> j for j in range(1, lines.bit_length())}
        heads = {}
        for r in range(1, lines + 1):                         # rows; tokens never cross one
            end = r * ls
            while p < end:
                length = lv[p]
                if length >= MIN_COPY:
                    codes, state = table[state][wv[p]]
                    if length >= 128:
                        v, nb = PF_CODE[length >> 7]
                        acc = (acc << nb) | v
                        nacc += nb
                    v, nb = codes[length & 127]
                    p += length
                else:
                    b = data[p]
                    if b in stash:
                        i = stash.index(b)
                        v, nb = RB_CODE[i]
                        del stash[i]
                    else:
                        v, nb = OP["ZB"] if b == 0 else BY_CODE[b]
                        if len(stash) == 16:
                            stash.pop()
                    stash.insert(0, b)
                    p += 1
                acc = (acc << nb) | v
                nacc += nb
                if nacc >= 32:
                    nacc -= 32
                    out += (acc >> nacc).to_bytes(4, "big")
                    acc &= (1 << nacc) - 1
            if r in firsts:
                heads[r] = _close(out, acc, nacc, False)
            if limit is not None and r < lines and len(out) > limit:
                return heads
        heads[lines] = _close(out, acc, nacc, last)
        return heads


# check_band validates jobs before they are sent; decode_band, which builds the raster, is used by the tests.
# Both raise the same FormatError for the same stream.

_NUM = "0(?:0|1[01])|10[01]{2}|110[01]{3}|1110[01]{4}|11110[01]{5}|111110[01]{6}|111111"
# the token grammar, a prefix code: R0 number | REPBYTE 4 bits | BYTE 8 bits | R2 | R3 | R4 | R5 number | ZEROBYTE |
# PREFIX number | END 2 bits | 8 ones (no operation). One group: re.split returns the tokens and the bits between them.
TOKENS = re.compile(f"(0(?:{_NUM})|10[01]{{4}}|1101[01]{{8}}|1100(?:{_NUM})|1110(?:{_NUM})|11110(?:{_NUM})"
                    f"|111110(?:{_NUM})|11111101|11111100(?:{_NUM})|11111110[01]{{2}}|11111111)")
R0, R2, R3, R4, R5, RB, BY, ZB, PF, END, NOP = range(11)          # token kinds, copies first
_codes = [format(c[0], f"0{c[1]}b") for c in NUMBER]
_tokens = ([(op + _codes[v], kind, v) for kind, op in ((R0, "0"), (R2, "1100"), (R3, "1110"), (R4, "11110"),
                                                      (R5, "111110"), (PF, "11111100")) for v in range(128)]
           + [("10" + format(i, "04b"), RB, 15 - i) for i in range(16)]           # value: the stash entry
           + [("1101" + format(b, "08b"), BY, 0) for b in range(256)]
           + [("11111101", ZB, 0), ("11111111", NOP, 0)] + [("11111110" + format(e, "02b"), END, 0) for e in range(4)])
TOKEN_ID = {t: i for i, (t, _, _) in enumerate(_tokens)}
KIND = np.array([k for _, k, _ in _tokens], dtype=np.int8)
VALUE = np.array([v for _, _, v in _tokens], dtype=np.int64)
ENDED = "stream ended before the end marker"


CHECK_ERRORS = {1: ENDED, 2: "copy outside the band", 3: "stash entry not written in this band", 4: "band overrun"}


def check_band(stream, ls, lines, param):
    """decode_band without building the raster: the same FormatError for a malformed stream, else the band size"""
    if not native.library():
        return check_band_python(stream, ls, lines, param)
    code, decoded = native.check(bytes(stream), ls, lines, bytes(param))
    if code == 0:
        return ls * lines
    if code == 5:
        raise FormatError(f"band decoded to {decoded} bytes, expected {ls * lines}")
    if code == 6:
        raise IndexError("bytearray index out of range")
    raise FormatError(CHECK_ERRORS[code])


def check_band_python(stream, ls, lines, param):
    """check_band without the C library: the reference. Every check depends only on lengths (output, stash fill,
    distances), so all tokens are checked at once."""
    d = distances(param, ls)
    total = ls * lines
    raw = bytes(stream).translate(XOR_TABLE)
    bits = format(int.from_bytes(raw, "big"), f"0{len(raw) * 8}b") if raw else ""
    parts = TOKENS.split(bits)                                        # between, token, between, ..., between
    ids = np.fromiter(map(TOKEN_ID.__getitem__, parts[1::2]), dtype=np.int16)
    gap = len(ids)                       # the first token after bits that are no token (an incomplete one)
    if any(parts[:-1:2]):
        gap = next(i for i, between in enumerate(parts[:-1:2]) if between)
    ends = np.flatnonzero(KIND[ids] == END)
    end = ends[0] if len(ends) else len(ids)
    kind, val = KIND[ids[:min(gap, end)]], VALUE[ids[:min(gap, end)]]
    i = np.arange(len(kind))
    copy = kind <= R5
    last_pf = np.maximum.accumulate(np.where(kind == PF, i, -1))      # PREFIX * 128 adds to the next copy
    prev_copy = np.full(len(kind), -1)
    prev_copy[1:] = np.maximum.accumulate(np.where(copy, i, -1))[:-1]
    count = np.where(copy, val + np.where(last_pf > prev_copy, 128 * val[np.maximum(last_pf, 0)], 0), 0)
    literal = (kind >= RB) & (kind <= ZB)
    made = count + literal
    before = np.cumsum(made) - made                                   # bytes decoded before each token
    swap2 = (np.cumsum(kind == R2) - (kind == R2)) % 2 == 1          # R2 swaps the R0/R2 distances after it
    swap5 = (np.cumsum(kind == R5) - (kind == R5)) % 2 == 1          # R5 the R3/R5 ones
    back = np.select([kind == R0, kind == R2, kind == R3, kind == R4, kind == R5],
                     [np.where(swap2, d["R2"], d["R0"]), np.where(swap2, d["R0"], d["R2"]),
                      np.where(swap5, d["R5"], d["R3"]), d["R4"], np.where(swap5, d["R3"], d["R5"])])
    outside = copy & ((before < back) | (before + count > total))
    ahead = copy & ~outside & (back <= 0) & (count > 0)              # decode_band reads past its output
    added = (kind == BY) | (kind == ZB)
    unwritten = (kind == RB) & (val >= np.minimum(16, np.cumsum(added) - added))
    overrun = literal & ~unwritten & (before >= total)
    bad = outside | ahead | unwritten | overrun
    if bad.any():                                                     # the first error, as decode_band finds it
        j = int(bad.argmax())
        if ahead[j]:
            raise IndexError("bytearray index out of range")
        raise FormatError("copy outside the band" if outside[j] else
                          "stash entry not written in this band" if unwritten[j] else "band overrun")
    if gap <= end or end == len(ids):
        raise FormatError(ENDED)
    n_out = int(made.sum())
    if n_out != total:
        raise FormatError(f"band decoded to {n_out} bytes, expected {total}")
    return total


class BitReader:
    def __init__(self, data):
        self.d = bytes(b ^ XOR for b in data)
        self.nbits = len(self.d) * 8
        self.pos = 0

    def bit(self):
        p = self.pos
        if p >= self.nbits:
            raise FormatError("stream ended before the end marker")
        self.pos = p + 1
        return (self.d[p >> 3] >> (7 - (p & 7))) & 1

    def bits(self, n):
        v = 0
        for _ in range(n):
            v = (v << 1) | self.bit()
        return v

    def ones(self, limit):
        n = 0
        while n < limit and self.bit():
            n += 1
        return n


def read_number(br):
    k = br.ones(6)
    if k == 6:
        return 0
    if k == 0:
        return 1 if not br.bit() else (2 if br.bit() else 3)
    return (1 << (k + 2)) - 1 - br.bits(k + 1)


def decode_band(stream, ls, lines, param):
    """Decode one band to ls*lines raster bytes. Raises FormatError (a ValueError) on malformed data: copies before
    the band start or past its end, stash entries not written in this band, a missing end marker."""
    dist = distances(param, ls)
    total = ls * lines
    out = bytearray()
    br = BitReader(stream)
    stash = []
    prefix = 0

    def copy(cmd):
        nonlocal prefix
        n = prefix + read_number(br)
        prefix = 0
        start = len(out) - dist[cmd]
        if start < 0 or len(out) + n > total:
            raise FormatError("copy outside the band")
        if dist[cmd] >= n:
            out.extend(out[start:start + n])
        else:
            for j in range(n):
                out.append(out[start + j])

    def literal(b):
        out.append(b)
        stash.insert(0, b)
        del stash[16:]

    while True:
        op = br.ones(8)
        if op == 0:
            copy("R0")
        elif op == 1:                                   # REPBYTE: stash entry 15 - i, moved to the front
            k = 15 - br.bits(4)
            if k >= len(stash):
                raise FormatError("stash entry not written in this band")
            b = stash.pop(k)
            stash.insert(0, b)
            out.append(b)
        elif op == 2:
            if br.bit():
                literal(br.bits(8))
            else:
                copy("R2")
                dist["R0"], dist["R2"] = dist["R2"], dist["R0"]
        elif op == 3:
            copy("R3")
        elif op == 4:
            copy("R4")
        elif op == 5:
            copy("R5")
            dist["R3"], dist["R5"] = dist["R5"], dist["R3"]
        elif op == 6:
            if br.bit():
                literal(0)
            else:
                prefix = 128 * read_number(br)
        elif op == 7:                                   # END
            br.bits(2)
            break
        if len(out) > total:
            raise FormatError("band overrun")
    if len(out) != total:
        raise FormatError(f"band decoded to {len(out)} bytes, expected {total}")
    return bytes(out)

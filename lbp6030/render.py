"""Input pages -> 8-bit gray pages at 600x600 dpi (255 = white): PDF (macOS Quartz, poppler as fallback), PWG
Raster and Apple Raster (URF) as sent by AirPrint / IPP Everywhere clients, and JPEG/PNG."""
import mmap
import os
import re
import struct
import subprocess
import sys

import numpy as np

from . import native, rows

HERE = os.path.dirname(os.path.abspath(__file__))
QUARTZ_SRC = os.path.join(HERE, "..", "quartz", "quartz_render.swift")
QUARTZ_BIN = os.path.join(HERE, "..", "build", "quartz_render")


def _pgm_header(data):
    """binary PGM (P5) header -> (width, height, offset of the pixels)"""
    if data[:2] != b"P5":
        raise ValueError("expect binary PGM (P5)")
    fields = []
    i = 2
    while len(fields) < 3:
        while data[i:i + 1].isspace():
            i += 1
        if data[i:i + 1] == b"#":
            while data[i:i + 1] not in (b"\n", b""):
                i += 1
            continue
        j = i
        while j < len(data) and not data[j:j + 1].isspace():
            j += 1
        fields.append(int(data[i:j]))
        i = j
    w, h, maxval = fields
    if maxval != 255:
        raise ValueError("expect 8-bit PGM")
    return w, h, i + 1


def read_pgm(path):
    with open(path, "rb") as f:
        data = f.read()
    w, h, i = _pgm_header(data)
    return np.frombuffer(memoryview(data)[i:i + w * h], dtype=np.uint8).reshape(h, w)     # no copy of the pixels


def pgm_rows(path):
    """a binary PGM file as a rows.Page, read a block of rows at a time as they are taken. The file is removed; it
    stays readable until the page is read. (Not mapped: macOS writes a fresh file to disk to map it.)"""
    f = open(path, "rb")
    try:
        w, h, i = _pgm_header(f.read(4096))
        f.seek(i)
    except BaseException:
        f.close()
        raise
    finally:
        os.remove(path)

    def blocks():
        with f:
            for y in range(0, h, rows.BLOCK):
                b = np.empty((min(rows.BLOCK, h - y), w), dtype=np.uint8)
                if f.readinto(b) != b.nbytes:
                    raise ValueError("PGM file cut off")
                yield b
    return rows.Page((h, w), blocks())


def orient(bits, mode="auto"):
    """Rotate a landscape page onto the portrait sheet, 90 degrees counter-clockwise.
    auto: only if wider than tall; ccw / cw: always; none: never. A rows.Page is made whole to be turned."""
    if mode == "none" or (mode == "auto" and bits.shape[1] <= bits.shape[0]):
        return bits
    return np.rot90(rows.whole(bits), -1 if mode == "cw" else 1).copy()


def fit_gray(gray, w, h, centre=False):
    """Crop / pad (white) a page to exactly w x h; centre=True centres a smaller page. A page of that size is
    returned as it is; an array gives an array, a rows.Page a rows.Page."""
    if gray.shape == (h, w) and (isinstance(gray, rows.Page) or gray.dtype == np.uint8):
        return gray
    gh, gw = gray.shape
    y0 = x0 = 0
    if centre and gh <= h and gw <= w:
        y0, x0 = (h - gh) // 2, (w - gw) // 2

    def warn():
        print(f"WARNING: page {gw}x{gh} px is larger than the sheet {w}x{h} px "
              f"and has content outside it; it will be cropped", file=sys.stderr)

    def cropped():                                    # only cropped: views of the page's blocks
        y, outside, src = 0, False, rows.page(gray).blocks
        for b in src:
            outside = outside or (gw > w and (b[:, w:] < 255).any())
            if y + len(b) >= h:                       # the last rows of the sheet: the rows below them first
                outside = outside or (b[h - y:] < 255).any() or any((x < 255).any() for x in src)
                if outside:
                    warn()
                yield b[:h - y, :w]
                return
            yield b[:, :w]
            y += len(b)

    def padded():
        outside, src = False, rows.Window(gray)
        for r0 in range(0, h, rows.BLOCK):
            r1 = min(h, r0 + rows.BLOCK)
            a, b = max(0, r0 - y0), min(gh, r1 - y0)  # its source rows
            out = np.full((r1 - r0, w), 255, dtype=np.uint8)
            if a < b:
                s = src(a, b)
                out[a + y0 - r0:b + y0 - r0, x0:x0 + min(gw, w)] = s[:, :w]
                outside = outside or (gw > w and (s[:, w:] < 255).any())
            if r1 == h and gh > h:
                outside = outside or any((src(t, t + rows.BLOCK) < 255).any() for t in range(h, gh, rows.BLOCK))
            if r1 == h and outside:
                warn()
            yield out
    crop = y0 == x0 == 0 and gh >= h and gw >= w and getattr(gray, "dtype", np.uint8) == np.uint8
    return rows.like(gray, rows.Page((h, w), cropped() if crop else padded()))


def quartz_binary():
    """Path of the Quartz renderer (macOS only), built from quartz_render.swift on first use; None if unavailable."""
    exe, src = QUARTZ_BIN, QUARTZ_SRC
    if sys.platform != "darwin":
        return None
    if not os.path.exists(exe) or os.path.getmtime(exe) < os.path.getmtime(src):
        os.makedirs(os.path.dirname(exe), exist_ok=True)
        try:
            subprocess.run(["swiftc", "-O", src, "-o", exe], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            return None
    return exe


def selected(number, page_ranges):
    """page-ranges (IPP): [(first, last)], 1-based; None selects every page"""
    return page_ranges is None or any(lo <= number <= hi for lo, hi in page_ranges)


def _renderer(renderer):
    return ("quartz" if quartz_binary() else "gray") if renderer == "auto" else renderer


def pdf_page_sizes(pdf, renderer="auto"):
    """[(width, height)] in points per page, as rendered (with /Rotate), without rendering anything"""
    if _renderer(renderer) == "quartz":
        out = subprocess.run([quartz_binary(), "--info", pdf], check=True, capture_output=True, text=True).stdout
        return [tuple(map(float, line.split())) for line in out.splitlines() if line.strip()]
    out = subprocess.run(["pdfinfo", "-f", "1", "-l", "1000000", pdf], check=True, capture_output=True,
                         text=True).stdout
    sizes, turned = {}, {}
    for line in out.splitlines():
        m = re.match(r"Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)", line)
        if m:
            sizes[int(m[1])] = (float(m[2]), float(m[3]))
        m = re.match(r"Page\s+(\d+) rot:\s+(\d+)", line)
        if m:
            turned[int(m[1])] = int(m[2]) % 180 != 0
    return [sizes[n][::-1] if turned.get(n) else sizes[n] for n in sorted(sizes)]


def _render_pdf(pdf, tmpdir, renderer, number, dpi, rotate="none"):
    """one page (1-based) rendered to a PGM file in tmpdir -> its path. rotate (Quartz only): turned as orient does."""
    prefix = os.path.join(tmpdir, "page")
    if _renderer(renderer) == "quartz":
        subprocess.run([quartz_binary(), pdf, prefix, f"{dpi:.4f}", "--pages", f"{number}-{number}"]
                       + ([] if rotate == "none" else ["--turn", rotate]), check=True)
    else:
        subprocess.run(["pdftoppm", "-f", str(number), "-l", str(number), "-r", f"{dpi:.4f}", "-gray", "-aa", "no",
                        "-aaVector", "no", pdf, prefix], check=True)
    files = [os.path.join(tmpdir, f) for f in os.listdir(tmpdir) if f.startswith("page") and f.endswith(".pgm")]
    if len(files) != 1:
        raise ValueError(f"page {number} did not render")
    return files[0]


def render_pdf_page(pdf, tmpdir, renderer, number, dpi=600.0):
    """one page (1-based) as an 8-bit gray array; its PGM file is removed once read"""
    path = _render_pdf(pdf, tmpdir, renderer, number, dpi)
    try:
        return read_pgm(path)
    finally:
        os.remove(path)


def _pdf_page(pdf, tmpdir, renderer, number, dpi, rotate):
    """one page as a rows.Page, oriented (orient): the Quartz helper turns it as it writes the file, which is read a
    few rows at a time"""
    if _renderer(renderer) == "quartz":
        return pgm_rows(_render_pdf(pdf, tmpdir, renderer, number, dpi, rotate))
    return rows.page(orient(render_pdf_page(pdf, tmpdir, renderer, number, dpi), rotate))


def iter_pdf(pdf, tmpdir, renderer, paper_w, paper_h, rotate="auto", fit=True, page_ranges=None):
    """Render, rotate and shrink to fit if a page is larger than the paper (never enlarge). Page sizes come first,
    so the count is known before anything is rendered; each page is rendered when the generator gets to it, and
    comes as a rows.Page. Returns (page count, page generator, scale)."""
    sizes = pdf_page_sizes(pdf, renderer)
    numbers = [n for n in range(1, len(sizes) + 1) if selected(n, page_ranges)]
    pixels = []
    for n in numbers:
        w, h = (int(round(v / 72.0 * 600.0)) for v in sizes[n - 1])
        turn = rotate in ("ccw", "cw") or (rotate == "auto" and w > h)
        pixels.append((h, w) if turn else (w, h))
    scale = min([1.0] + [min(paper_w / w, paper_h / h) for w, h in pixels])
    if not fit or scale >= 0.99:
        scale = 1.0
    dpi = 600.0 if scale == 1.0 else 600.0 * scale * 0.999
    return len(numbers), (_pdf_page(pdf, tmpdir, renderer, n, dpi, rotate) for n in numbers), scale


# Raster and image input. PWG Raster (PWG 5102.4): "RaS2" + 1796-byte page headers. Apple Raster: "UNIRAST".

MAX_PIXELS = 6000 * 10000      # more than any paper size at 600 dpi


def _check_size(width, height):
    """a few bytes of line coding can describe a huge page; refuse sizes no paper needs before allocating"""
    if not (0 < width <= 20000 and 0 < height <= 20000 and width * height <= MAX_PIXELS):
        raise ValueError(f"page of {width} x {height} pixels is too large")


def _unpack(data, pos, line_bytes, bpp, urf, out, count):
    """PackBits-style line coding of PWG Raster and URF: a line-repeat byte (n -> n+1 lines), then
    0..127 = next pixel n+1 times, 129..255 = 257-n literal pixels, 128 = 129 literal pixels (PWG) or white to the
    end of the line (URF). count lines from data[pos] into out (None: only skipped) -> (position after them, how many
    more times the last line repeats); in C (native/raster.c) if available"""
    if native.library():
        pos, left = native.unpack(data, pos, line_bytes, bpp, urf, out, count)
        if pos < 0:
            raise ValueError("truncated raster data")
        return pos, left
    try:
        return _unpack_python(data, pos, line_bytes, bpp, urf, out, count)
    except IndexError:
        raise ValueError("truncated raster data") from None


def _unpack_python(data, pos, line_bytes, bpp, urf, out, count):
    """_unpack without the C library: the reference. A pixel or literal cut off by the end of the data adds the bytes
    there are."""
    white = b"\xff" * bpp
    y = repeat = done = 0
    while y < count:
        repeat = data[pos] + 1
        pos += 1
        line = bytearray()
        while len(line) < line_bytes:
            c = data[pos]
            pos += 1
            if c < 128:
                line += data[pos:pos + bpp] * (c + 1)
                pos += bpp
            elif c == 128 and urf:
                line += white * ((line_bytes - len(line)) // bpp)
            else:
                n = 257 - c
                line += data[pos:pos + n * bpp]
                pos += n * bpp
        done = min(repeat, count - y)
        if out is not None:
            out[y:y + done] = np.frombuffer(bytes(line[:line_bytes]), dtype=np.uint8)
        y += done
    return pos, repeat - done


def _to_gray(lines, width, bpp_bytes, white_is_zero=False):
    """decoded rows (bytes) -> gray rows; lines may be reused"""
    if bpp_bytes == 1:
        g = lines.reshape(lines.shape[0], width)
    else:  # RGB: luminance, 256 rows at a time (float32 takes 12 bytes a pixel)
        px = lines.reshape(lines.shape[0], width, bpp_bytes)
        g = np.empty((lines.shape[0], width), dtype=np.uint8)
        for y in range(0, len(g), 256):
            rgb = px[y:y + 256, :, :3].astype(np.float32)
            g[y:y + 256] = np.rint(rgb[:, :, 0] * 0.299 + rgb[:, :, 1] * 0.587 + rgb[:, :, 2] * 0.114)
    return np.subtract(255, g, out=g) if white_is_zero else g


class _Lines:
    """the line-coded rows of a PWG / URF page, decoded and made gray a block at a time (rows.Page: page()); what is
    not taken is skipped when the reader goes on to the next page"""

    def __init__(self, data, pos, width, height, bpp, urf, white_is_zero=False):
        _check_size(width, height)
        self.data, self.pos, self.width, self.height, self.bpp, self.urf, self.white_is_zero = \
            data, pos, width, height, bpp, urf, white_is_zero
        self.done, self.left, self.last = 0, 0, None          # rows made; repeats of the last line still to come

    def block(self, n):
        out = np.empty((n, self.width * self.bpp), dtype=np.uint8)
        k = min(self.left, n)
        if k:
            out[:k] = self.last
        self.left -= k
        if k < n:
            self.pos, self.left = _unpack(self.data, self.pos, self.width * self.bpp, self.bpp, self.urf, out[k:],
                                          n - k)
        self.last, self.done = out[-1].copy(), self.done + n
        return _to_gray(out, self.width, self.bpp, self.white_is_zero)

    def page(self):
        def blocks():                                         # (no reference from self to it: no cycle to collect)
            while self.done < self.height:
                yield self.block(min(rows.BLOCK, self.height - self.done))
        return rows.Page((self.height, self.width), blocks())

    def skip(self):
        """the position after the page; lines not taken are skipped (checked, not decoded)"""
        rest = self.height - self.done
        if rest > self.left:
            self.pos, _ = _unpack(self.data, self.pos, self.width * self.bpp, self.bpp, self.urf, None,
                                  rest - self.left)
        self.done = self.height
        return self.pos


def _pwg_pages(data):
    """(_Lines, xdpi, ydpi) per page of a PWG Raster stream; a page is skipped through when the next is asked for"""
    if data[:4] != b"RaS2":
        raise ValueError("not a PWG Raster stream")
    pos = 4
    while pos + 1796 <= len(data):
        h = data[pos:pos + 1796]
        pos += 1796
        xdpi, ydpi = struct.unpack(">II", h[276:284])
        width, height = struct.unpack(">II", h[372:380])
        bits_pixel = struct.unpack(">I", h[388:392])[0]
        cspace = struct.unpack(">I", h[400:404])[0]
        if bits_pixel not in (8, 24, 32):
            raise ValueError(f"unsupported PWG raster depth {bits_pixel}")
        # colour space 3 (K) has 0 = white; the gray and RGB spaces have 0 = black
        lines = _Lines(data, pos, width, height, bits_pixel // 8, False, cspace == 3)
        yield lines, xdpi, ydpi
        pos = lines.skip()


def _urf_pages(data):
    """(_Lines, xdpi, ydpi) per page of an Apple Raster (URF) stream, as _pwg_pages; stops at the end of the data"""
    if data[:8] != b"UNIRAST\x00":
        raise ValueError("not an Apple Raster (URF) stream")
    count = struct.unpack(">I", data[8:12])[0]
    pos, k = 12, 0
    while pos + 32 <= len(data) and (count == 0 or k < count):
        bpp = data[pos]
        width, height, dpi = struct.unpack(">III", data[pos + 12:pos + 24])
        pos += 32
        if bpp not in (8, 24, 32):
            raise ValueError(f"unsupported URF depth {bpp}")
        k += 1
        lines = _Lines(data, pos, width, height, bpp // 8, True)
        yield lines, dpi, dpi
        pos = lines.skip()


def iter_pwg(data):
    """PWG Raster bytes -> (gray page, xdpi, ydpi) per page"""
    return ((rows.whole(lines.page()), xdpi, ydpi) for lines, xdpi, ydpi in _pwg_pages(data))


def iter_urf(data):
    """Apple Raster (URF) bytes -> (gray page, xdpi, ydpi) per page; stops at the end of the data"""
    return ((rows.whole(lines.page()), xdpi, ydpi) for lines, xdpi, ydpi in _urf_pages(data))


def read_pwg(data):
    return list(iter_pwg(data))


def read_urf(data):
    return list(iter_urf(data))


def read_image(path):
    """JPEG/PNG -> one gray page; its own pixel size is kept (scaled to the paper later)"""
    from PIL import Image, ImageOps
    im = Image.open(path)
    _check_size(*im.size)
    dpi = im.info.get("dpi", (0, 0))[0]
    dpi = dpi if DPI[0] <= dpi <= DPI[1] else 300     # missing or implausible: assumed
    im = ImageOps.exif_transpose(im)              # photos stored sideways with an orientation tag
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im.convert("RGBA"))   # transparent = paper
    im = im.convert("L")
    return [(np.asarray(im, dtype=np.uint8).copy(), dpi, dpi)]


DPI = (72, 2400)                # resolutions a client may send: any other is an error (raster) or unknown (photos)


def to_600(gray, xdpi, ydpi):
    """resample a gray page to 600 x 600 dpi (no-op when it already is)"""
    if (xdpi, ydpi) == (600, 600):
        return gray
    if not (DPI[0] <= xdpi <= DPI[1] and DPI[0] <= ydpi <= DPI[1]):
        raise ValueError(f"unsupported resolution {xdpi} x {ydpi} dpi")
    from PIL import Image
    h, w = gray.shape
    size = (max(1, round(w * 600 / xdpi)), max(1, round(h * 600 / ydpi)))
    _check_size(*size)                  # the resampled page too
    return np.asarray(Image.fromarray(rows.whole(gray)).resize(size, Image.LANCZOS), dtype=np.uint8)


def snap_antialiasing(gray, dark=48, light=232, chunk=rows.BLOCK):
    """Anti-aliased text edges from client-rendered raster would be treated as gray fill and screened.
    Snap near-black / near-white to pure values and the thin gray fringe touching black to black or white; real
    gray areas stay untouched. Done `chunk` rows at a time, so the masks stay small; an array gives an array, a
    rows.Page a rows.Page."""
    return rows.like(gray, rows.Page(gray.shape, _snapped(rows.Window(gray), dark, light, chunk)))


def _snapped(src, dark, light, chunk):
    h = src.shape[0]
    for y in range(0, h, chunk):
        a, b = max(0, y - 4), min(h, y + chunk + 4)            # the masks look up to 4 rows away
        if native.library() and src.shape[1]:
            yield native.snap(np.ascontiguousarray(src(a, b)), y - a, min(chunk, h - y), dark, light)
        else:
            yield _snap_python(src(a, b), y - a, min(chunk, h - y), dark, light)


def _snap_python(window, y, n, dark, light):
    """rows y..y+n of a window of rows, snapped (in C: native/raster.c); the masks are taken on the window, so it
    has to reach 4 rows beyond them (or the page edge)"""
    from .screens import dilate, erode
    s = np.array(window)
    s[s <= dark] = 0
    s[s >= light] = 255
    inter = (s > 0) & (s < 255)
    own = s[y:y + n]
    if inter[y:y + n].any():
        large = dilate(erode(inter, 2, 2), 2, 2) & inter        # gray areas wider than ~5 px stay gray
        f = (inter & ~large & dilate(s == 0, 1, 1))[y:y + n]
        own[f & (own < 128)] = 0
        own[f & (own >= 128)] = 255
    return own


def fit_to_paper(gray, paper_w, paper_h, rotate="auto", fit=True):
    """orient + shrink-to-fit (never enlarge) for raster/image input; returns (page, scaled?)"""
    g = orient(gray, rotate)
    scale = min(1.0, paper_w / g.shape[1], paper_h / g.shape[0])
    if not fit or scale >= 0.99:
        return g, False
    from PIL import Image
    size = (max(1, int(g.shape[1] * scale)), max(1, int(g.shape[0] * scale)))
    return np.asarray(Image.fromarray(rows.whole(g)).resize(size, Image.LANCZOS), dtype=np.uint8), True


def iter_document(path, content_type, paper_w, paper_h, tmpdir, renderer="auto", rotate="auto", fit=True,
                  page_ranges=None, max_pages=None):
    """any supported input -> (page count, generator of 8-bit gray pages at the paper size, 600x600 dpi). Pages are
    produced one at a time, as arrays or rows.Pages; page_ranges ([(first, last)], 1-based) selects pages. Raster
    without a page count is counted first, up to just over max_pages."""
    with open(path, "rb") as f:
        head = f.read(8)
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in ("application/pdf", "application/octet-stream", "") and head[:5] == b"%PDF-":
        count, pages, scale = iter_pdf(path, tmpdir, renderer, paper_w, paper_h, rotate, fit, page_ranges)

        def fitted():
            for p in pages:
                p = fit_gray(p, paper_w, paper_h, centre=scale < 1.0)     # the rendered page is dropped here
                yield p
                del p
        return count, fitted()
    raster = head[:4] == b"RaS2" or head == b"UNIRAST\x00"
    if raster:
        with open(path, "rb") as f:
            data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)    # read as needed, not loaded into memory
        reader = _pwg_pages if head[:4] == b"RaS2" else _urf_pages
        count = struct.unpack(">I", data[8:12])[0] or None if head == b"UNIRAST\x00" else None
        if count is None:                 # counted up to just over max_pages selected pages
            count = chosen = 0
            for lines, _, _ in reader(data):
                lines.skip()               # checked, not decoded
                count += 1
                chosen += selected(count, page_ranges)
                if max_pages is not None and chosen > max_pages:
                    break
        raw = ((lines.page(), xdpi, ydpi) for lines, xdpi, ydpi in reader(data))   # decoded as the rows are taken
    else:
        count, raw = 1, read_image(path)
    count = sum(1 for n in range(1, count + 1) if selected(n, page_ranges))

    def pages():
        n = 0
        for gray, xdpi, ydpi in raw:       # (enumerate would keep the last page while the next one is read)
            n += 1
            if not selected(n, page_ranges):
                continue
            g = to_600(gray, xdpi, ydpi)
            del gray                       # pages are large: none is kept longer than needed
            if raster:
                g = snap_antialiasing(g)
            g, scaled = fit_to_paper(g, paper_w, paper_h, rotate, fit)
            g = fit_gray(g, paper_w, paper_h, centre=scaled or not raster)
            yield g
            del g
    return count, pages()

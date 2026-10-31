"""The band encoder and check (native/bandcodec.c), and the raster line decoder, snap_antialiasing, split_gray, the
4 bpp halftone levels and packing (native/raster.c) in C, built with the system C compiler on first use. Without a
compiler, or with LBP6030_NATIVE=0, the Python versions are used; both give the same results."""
import ctypes
import os
import subprocess
import sys
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
SRCS = [os.path.join(HERE, "..", "native", name) for name in ("bandcodec.c", "raster.c")]
LIB = os.path.join(HERE, "..", "build", "liblbp6030" + (".dylib" if sys.platform == "darwin" else ".so"))
_lib = None                                   # False once known to be unavailable


def _build():
    if not os.path.exists(LIB) or os.path.getmtime(LIB) < max(map(os.path.getmtime, SRCS)):
        os.makedirs(os.path.dirname(LIB), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(LIB), suffix=os.path.splitext(LIB)[1])
        os.close(fd)
        try:                                  # built aside and moved: another process may be loading it
            subprocess.run([os.environ.get("CC", "cc"), "-O2", "-shared", "-fPIC", "-o", tmp] + SRCS, check=True,
                           capture_output=True)
            os.replace(tmp, LIB)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    lib = ctypes.CDLL(LIB)
    lib.lbp_encode.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_long, ctypes.c_int, ctypes.c_char_p,
                               ctypes.c_char_p, ctypes.c_long]
    lib.lbp_encode.restype = ctypes.c_long
    lib.lbp_check.argtypes = [ctypes.c_char_p, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_char_p,
                              ctypes.POINTER(ctypes.c_long)]
    lib.lbp_check.restype = ctypes.c_int
    p, n, i = ctypes.c_void_p, ctypes.c_long, ctypes.c_int
    lib.lbp_unpack.argtypes = [p, n, n, n, n, i, p, n, ctypes.POINTER(ctypes.c_long)]
    lib.lbp_unpack.restype = n
    lib.lbp_snap.argtypes = [p, n, n, n, n, i, i, p]
    lib.lbp_snap.restype = i
    lib.lbp_black4.argtypes = [p, n, n, n, n, n, p, p]
    lib.lbp_black4.restype = i
    lib.lbp_gray4.argtypes = [p, n, n, n, n, n] + [p] * 6
    lib.lbp_gray4.restype = None
    lib.lbp_pack.argtypes = [p, n, n, i, p, n]
    lib.lbp_pack.restype = None
    lib.lbp_split_gray.argtypes = [p] + [n] * 8 + [p, p]
    lib.lbp_split_gray.restype = i
    return lib


def library():
    """the loaded library, or None"""
    global _lib
    if _lib is None:
        _lib = False
        if os.environ.get("LBP6030_NATIVE") != "0":
            for attempt in range(2):
                try:
                    _lib = _build()
                    break
                except (OSError, subprocess.CalledProcessError, AttributeError):
                    if attempt == 0 and os.path.exists(LIB):         # a broken library: build it again
                        os.utime(LIB, (0, 0))
    return _lib or None


def _ptr(a):
    """the address of a C-contiguous array of bytes"""
    _need(a.flags.c_contiguous and a.dtype.itemsize == 1, "a C-contiguous byte array")
    return a.ctypes.data


def _need(ok, what):
    """the C functions trust their arguments: check them here"""
    if not ok:
        raise ValueError(f"native: needs {what}")


def encode(data, ls, lines, last, param, out=None):
    """the stream of a band (data: bytes or a uint8 array, ls * lines); out: a ctypes buffer to use if it is large
    enough. -> (stream, the buffer used)"""
    src = np.frombuffer(data, dtype=np.uint8) if isinstance(data, bytes) else data
    _need(src.size == ls * lines and ls >= 1 and lines >= 1 and len(param) == 8,
          "ls * lines bytes and an 8-byte parameter block")
    cap = 2 * src.size + 64                                       # at most 12 bits per byte, plus the end
    if out is None or len(out) < cap:
        out = ctypes.create_string_buffer(cap)
    n = _lib.lbp_encode(_ptr(src), ls, lines, 1 if last else 0, param, out, cap)
    if n < 0:
        raise RuntimeError("band encoder output buffer too small")
    return ctypes.string_at(out, n), out


def check(stream, ls, lines, param):
    """(code, bytes decoded): see lbp_check in native/bandcodec.c"""
    if len(param) != 8 or ls < 1 or lines < 1:
        raise ValueError("bad band parameters")
    decoded = ctypes.c_long(0)
    return _lib.lbp_check(stream, len(stream), ls, lines, param, ctypes.byref(decoded)), decoded.value


def unpack(data, pos, line_bytes, bpp, urf, out, count):
    """(position after count lines or -1, repeats left over): see lbp_unpack in native/raster.c; out: a C-contiguous
    uint8 array of count * line_bytes bytes, or None"""
    _need(out is None or out.size == count * line_bytes, "count * line_bytes bytes for the rows")
    src = np.frombuffer(data, dtype=np.uint8)
    left = ctypes.c_long(0)
    pos = _lib.lbp_unpack(src.ctypes.data, len(src), pos, line_bytes, bpp, 1 if urf else 0,
                          None if out is None else _ptr(out), count, ctypes.byref(left))
    return pos, left.value


def snap(window, y, n, dark, light):
    """rows y..y+n of a window of rows (a C-contiguous uint8 array) snapped: see lbp_snap in native/raster.c"""
    _need(window.ndim == 2 and 0 <= y and n >= 0 and y + n <= window.shape[0], "rows y..y+n of the window")
    out = np.empty((n, window.shape[1]), dtype=np.uint8)
    if _lib.lbp_snap(_ptr(window), window.shape[0], window.shape[1], y, n, dark, light, _ptr(out)):
        raise MemoryError("lbp_snap")
    return out


def _window4(win, lo, h600, k0, k1):
    """win (source rows lo..) holds every row of the page that the 4 bpp output rows k0..k1 use"""
    m0, m1 = k0 // 2, (k1 - 1) // 2
    first = max(0, 3 * m0 - 1 if k0 % 2 == 0 else 3 * m0 + 1)
    last = min(h600 - 1, 3 * m1 if (k1 - 1) % 2 == 0 else 3 * m1 + 2)
    _need(win.ndim == 2 and 0 <= k0 < k1 and (first > last or lo <= first and last < lo + win.shape[0]),
          "the source rows of the output rows")


def black4(win, lo, h600, k0, k1, lut):
    """(levels, gray?) for output rows k0..k1 from the source rows lo.. in win: see lbp_black4 in native/raster.c"""
    _window4(win, lo, h600, k0, k1)
    _need(lut.size == 4, "4 levels")
    out = np.empty((k1 - k0, win.shape[1]), dtype=np.uint8)
    gray = _lib.lbp_black4(_ptr(win), lo, h600, win.shape[1], k0, k1, _ptr(lut), _ptr(out))
    return out, bool(gray)


def gray4(win, lo, h600, k0, k1, areas, thin, screened, solid, tidx, out):
    """gray levels into out where areas / thin (rows k0..k1): see lbp_gray4 in native/raster.c"""
    _window4(win, lo, h600, k0, k1)
    rows = (k1 - k0, win.shape[1])
    _need(areas.shape == thin.shape == out.shape == rows and screened.size == 16 * 65536 and solid.size == 65536
          and tidx.shape == (16, 16), "masks and levels of the chunk's size, 16 x 65536 + 65536 levels, a 16 x 16 tile")
    tidx = np.ascontiguousarray(tidx, dtype=np.uint8)
    _lib.lbp_gray4(_ptr(win), lo, h600, win.shape[1], k0, k1, _ptr(areas), _ptr(thin), _ptr(screened), _ptr(solid),
                   _ptr(tidx), _ptr(out))


def pack(vals, ls, bpp):
    """(rows, ls) bytes of the 4 or 2 bpp values: see lbp_pack in native/raster.c"""
    _need(vals.ndim == 2 and bpp in (2, 4) and ls * 8 >= vals.shape[1] * bpp, "rows of ls bytes or more")
    out = np.empty((vals.shape[0], ls), dtype=np.uint8)
    _lib.lbp_pack(_ptr(vals), vals.shape[0], vals.shape[1], bpp, _ptr(out), ls)
    return out


def split_gray(g, thin_r, near_r, y, n):
    """(areas, thin) for rows y..y+n of a window of gray rows: see lbp_split_gray in native/raster.c"""
    _need(g.ndim == 2 and 0 <= y and n >= 0 and y + n <= g.shape[0] and min(thin_r + near_r) >= 0,
          "rows y..y+n of the window, radii >= 0")
    areas, thin = (np.empty((n, g.shape[1]), dtype=bool) for _ in range(2))
    if _lib.lbp_split_gray(_ptr(g), g.shape[0], g.shape[1], thin_r[0], thin_r[1], near_r[0], near_r[1], y, n,
                           _ptr(areas), _ptr(thin)):
        raise MemoryError("lbp_split_gray")
    return areas, thin

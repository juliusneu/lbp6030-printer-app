"""The band encoder and check (native/bandcodec.c), the raster line decoder and snap_antialiasing (native/raster.c) in
C, built with the system C compiler on first use. Without a compiler, or with LBP6030_NATIVE=0, bandcodec and render use their Python
versions; both give the same results."""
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
    lib.lbp_encode.argtypes = [ctypes.c_char_p, ctypes.c_long, ctypes.c_long, ctypes.c_int, ctypes.c_char_p,
                               ctypes.c_char_p, ctypes.c_long]
    lib.lbp_encode.restype = ctypes.c_long
    lib.lbp_check.argtypes = [ctypes.c_char_p, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_char_p,
                              ctypes.POINTER(ctypes.c_long)]
    lib.lbp_check.restype = ctypes.c_int
    lib.lbp_unpack.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_int,
                               ctypes.c_void_p, ctypes.c_long, ctypes.POINTER(ctypes.c_long)]
    lib.lbp_unpack.restype = ctypes.c_long
    lib.lbp_snap.argtypes = [ctypes.c_void_p, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_long, ctypes.c_int,
                             ctypes.c_int, ctypes.c_void_p]
    lib.lbp_snap.restype = ctypes.c_int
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


def _sizes(data, ls, lines, param):
    """the C functions trust their buffer sizes"""
    if len(data) != ls * lines or ls < 1 or lines < 1 or len(param) != 8:
        raise ValueError("band size does not match ls * lines")


def encode(data, ls, lines, last, param):
    _sizes(data, ls, lines, param)
    out = ctypes.create_string_buffer(2 * len(data) + 64)          # at most 12 bits per byte, plus the end
    n = _lib.lbp_encode(data, ls, lines, 1 if last else 0, param, out, len(out))
    if n < 0:
        raise RuntimeError("band encoder output buffer too small")
    return out.raw[:n]


def check(stream, ls, lines, param):
    """(code, bytes decoded): see lbp_check in native/bandcodec.c"""
    if len(param) != 8 or ls < 1 or lines < 1:
        raise ValueError("bad band parameters")
    decoded = ctypes.c_long(0)
    return _lib.lbp_check(stream, len(stream), ls, lines, param, ctypes.byref(decoded)), decoded.value


def unpack(data, pos, line_bytes, bpp, urf, out, rows):
    """(position after the lines or -1, repeats left over): see lbp_unpack in native/raster.c; out: a C-contiguous
    uint8 array of rows * line_bytes bytes, or None"""
    src = np.frombuffer(data, dtype=np.uint8)
    left = ctypes.c_long(0)
    pos = _lib.lbp_unpack(src.ctypes.data, len(src), pos, line_bytes, bpp, 1 if urf else 0,
                          None if out is None else out.ctypes.data, rows, ctypes.byref(left))
    return pos, left.value


def snap(window, y, n, dark, light):
    """rows y..y+n of a window of rows (a C-contiguous uint8 array) snapped: see lbp_snap in native/raster.c"""
    out = np.empty((n, window.shape[1]), dtype=np.uint8)
    if _lib.lbp_snap(window.ctypes.data, window.shape[0], window.shape[1], y, n, dark, light, out.ctypes.data):
        raise MemoryError("lbp_snap")
    return out

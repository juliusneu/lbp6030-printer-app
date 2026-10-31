"""The band encoder and check in C (native/bandcodec.c), built with the system C compiler on first use. Without a
compiler, or with LBP6030_NATIVE=0, bandcodec uses its Python versions; both give the same results."""
import ctypes
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "native", "bandcodec.c")
LIB = os.path.join(HERE, "..", "build", "libbandcodec" + (".dylib" if sys.platform == "darwin" else ".so"))
_lib = None                                   # False once known to be unavailable


def _build():
    if not os.path.exists(LIB) or os.path.getmtime(LIB) < os.path.getmtime(SRC):
        os.makedirs(os.path.dirname(LIB), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(LIB), suffix=os.path.splitext(LIB)[1])
        os.close(fd)
        try:                                  # built aside and moved: another process may be loading it
            subprocess.run([os.environ.get("CC", "cc"), "-O2", "-shared", "-fPIC", "-o", tmp, SRC], check=True,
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

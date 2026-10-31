"""Pages made and used a few rows at a time, so that no step holds a whole page (35 MB for A4 at 600 dpi).

A page is an array, or a Page: its shape and its rows in blocks, each made when it is taken. The steps in render.py
and screens.py take either and give the same kind back; Window reads a page in row ranges that move down it."""
import ctypes

import numpy as np

BLOCK = 256                          # rows per block when an array is taken apart


class Page:
    def __init__(self, shape, blocks):
        self.shape = tuple(shape)
        self.blocks = iter(blocks)   # 2-D uint8 arrays of consecutive rows from row 0, not changed once made


def page(p, block=BLOCK):
    """a page as a Page (an array: views of it)"""
    if isinstance(p, Page):
        return p
    return Page(p.shape, (p[y:y + block] for y in range(0, p.shape[0], block)))


def whole(p):
    """a page as one array"""
    if not isinstance(p, Page):
        return p
    out = np.empty(p.shape, dtype=np.uint8)
    y = 0
    for b in p.blocks:
        out[y:y + len(b)] = b
        y += len(b)
    return out


def like(src, p):
    """the Page p, as an array if the page src it was made from is one"""
    return p if isinstance(src, Page) else whole(p)


class Window:
    """rows a..b of a page, for ranges that move down it: a range starts no higher than the one before, and the rows
    above it are let go. The rows of a Page are kept in one buffer, moved up as the window moves: what a call returns
    is good until the next call."""

    def __init__(self, p):
        self.shape = p.shape
        self.array = None if isinstance(p, Page) else p
        self.blocks = p.blocks if self.array is None else None
        self.buf, self.top, self.end = None, 0, 0        # buf holds rows top..end; end: the rows taken so far

    def __call__(self, a, b):
        b = min(b, self.shape[0])
        if self.array is not None:
            return self.array[a:b]
        assert a >= self.top, "window moved up"
        a = min(a, b)
        if a > self.top:                                 # let go of the rows above a
            n = self.end - a
            if n > 0:
                ctypes.memmove(self.buf.ctypes.data, self.buf[a - self.top].ctypes.data, n * self.buf.strides[0])
            self.top = a
        while self.end < b:
            block = next(self.blocks)
            skip, held = max(0, self.top - self.end), max(0, self.end - self.top)   # rows above the window; held
            need = held + len(block) - skip
            if need > 0:
                if self.buf is None or need > len(self.buf):
                    buf = np.empty((need + BLOCK,) + self.shape[1:], dtype=np.uint8)
                    buf[:held] = self.buf[:held] if held else 0
                    self.buf = buf
                self.buf[held:need] = block[skip:]
            self.end += len(block)
        return self.buf[a - self.top:b - self.top] if b > a else np.empty((0,) + self.shape[1:], dtype=np.uint8)

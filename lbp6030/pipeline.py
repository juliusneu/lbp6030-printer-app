"""Gray pages -> printer job: halftoning (screens), band compression (bandcodec), job writing (jobwriter)."""
import numpy as np

from . import bandcodec, jobwriter, screens
from .render import fit_gray

# Band records must stay below 32 KB: the printer silently drops pages with larger bands. Oversized bands are
# split by rows (every band record carries its own position and height).
MAX_BAND_STREAM = 30000


def pack4(vals, ls):
    """(h, w) values 0..15 -> (h, ls) bytes, left pixel in the high nibble"""
    return _pack(vals, ls, 4)


def pack2(vals, ls):
    """(h, w) values 0..3 -> (h, ls) bytes, left pixel in the two high bits"""
    return _pack(vals, ls, 2)


def _pack(vals, ls, bpp, chunk=512):
    h, w = vals.shape
    out = np.zeros((h, ls), dtype=np.uint8)
    per = 8 // bpp
    for y in range(0, h, chunk):                      # a few rows at a time: no page-size temporaries
        v, o = vals[y:y + chunk], out[y:y + chunk]
        for k in range(per):                          # pixel per * j + k -> byte j, shifted left by 8 - bpp * (k + 1)
            px = v[:, k::per]
            o[:, :px.shape[1]] |= px << (8 - bpp * (k + 1))
    return out


def encode_page(raster, ls, param=jobwriter.PARAM_4BPP, max_stream=MAX_BAND_STREAM, chunk=256):
    """(rows, ls) raster bytes -> band records (y, height, stream, last)"""
    enc = bandcodec.BandEncoder(param)
    heights = jobwriter.band_heights(raster.shape[0], ls, chunk=chunk)
    recs, y = [], 0
    for i, h in enumerate(heights):
        recs += [(y + dy, hh, s, last) for dy, hh, s, last in
                 enc.encode_fitted(raster[y:y + h].tobytes(), ls, h, i == len(heights) - 1, max_stream)]
        y += h
    return recs


def page_bands(page, bpp, toner_save=False, check=False):
    """8-bit gray page at the paper size -> its band records in raster mode bpp (4 or 2)"""
    h600, w600 = page.shape
    if bpp == 4:
        ls = ((w600 * 4 + 31) // 32) * 4
        raster = pack4(screens.render_native(page, -(-h600 * 2 // 3), toner_save=toner_save), ls)
        param, chunk = jobwriter.PARAM_4BPP, 256
    else:
        ls = ((w600 * 2 + 31) // 32) * 4
        raster = pack2(screens.render_600_2bpp(page, toner_save=toner_save), ls)
        param, chunk = jobwriter.PARAM_2BPP, 384
    bands = encode_page(raster, ls, param, chunk=chunk)
    if check:                              # an encoder fault must not reach the printer
        for y, h, s, last in bands:
            bandcodec.check_band(s, ls, h, param)
    return [jobwriter.band_record(w600, h, y, s, last, param=param) for (y, h, s, last) in bands]


def build_gray(pages_gray600, media="iso_a4_210x297mm", media_type="stationery", copies=1, collate=True, options=None,
               toner_save=False, centre=False, **job_kw):
    """8-bit gray pages at 600x600 dpi -> job bytes. Raster mode (jobwriter.job_bpp): 4 bpp 600x400 for
    full-size sheets on plain paper, 2 bpp 600x600 otherwise."""
    w600, h600 = jobwriter.PAPER[media][2:4]
    bpp = jobwriter.job_bpp(media, media_type, options)
    pages = []
    for gray in pages_gray600:
        pages.append(page_bands(fit_gray(gray, w600, h600, centre=centre), bpp, toner_save))
        del gray                           # not kept while the next page is read
    return jobwriter.build_job(pages, media=media, media_type=media_type, bpp=bpp, copies=copies, collate=collate,
                            options=options, **job_kw)


def stream_gray(pages_gray600, media="iso_a4_210x297mm", media_type="stationery", copies=1, options=None,
                toner_save=False, centre=False, stop=lambda: False, **job_kw):
    """build_gray (uncollated copies) in pieces, see jobwriter.job_stream: each page is encoded when the job gets to
    it, and its bands are checked before it is sent"""
    w600, h600 = jobwriter.PAPER[media][2:4]
    bpp = jobwriter.job_bpp(media, media_type, options)

    def pages():
        for gray in pages_gray600:
            yield page_bands(fit_gray(gray, w600, h600, centre=centre), bpp, toner_save, check=True)
            del gray
    return jobwriter.job_stream(pages(), media=media, media_type=media_type, bpp=bpp, copies=copies, options=options,
                                stop=stop, **job_kw)

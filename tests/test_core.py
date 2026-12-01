"""Self-contained tests (no printer, no vendor software): python3 -m unittest discover tests"""
import gzip
import http.client
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from lbp6030 import (bandcodec, decode, device, ipp, jobwriter, media, native, pipeline, printjob,  # noqa: E402
                     render, rows, screens, server, worker)


def read(path):
    with open(path, "rb") as f:
        return f.read()


class Codec(unittest.TestCase):
    def test_roundtrip(self):
        rng = np.random.default_rng(7)
        for trial in range(40):
            ls = int(rng.choice([8, 40, 620, 2480]))
            lines = int(rng.integers(1, 25))
            kind = trial % 4
            if kind == 0:
                band = rng.integers(0, 256, ls * lines, dtype=np.uint8)
            elif kind == 1:
                band = np.tile(rng.integers(0, 16, ls, dtype=np.uint8), lines)
            elif kind == 2:
                band = np.zeros(ls * lines, np.uint8)
                band[::7] = 0xEE
            else:
                band = np.tile(np.array([0x0E, 0xE0, 0, 0x44], np.uint8), ls * lines // 4 + 1)[:ls * lines]
            for param in (jobwriter.PARAM_4BPP, jobwriter.PARAM_2BPP):
                s = bandcodec.BandEncoder(param).encode(band.tobytes(), ls, lines, trial % 2 == 0)
                self.assertEqual(bandcodec.decode_band(s, ls, lines, param), band.tobytes())

    @unittest.skipUnless(native.library(), "no C compiler")
    def test_c_matches_python(self):
        """the C encoder and check give exactly what the Python reference gives"""
        rng = np.random.default_rng(5)
        for trial in range(300):
            ls, lines = int(rng.choice([1, 3, 40, 620])), int(rng.integers(1, 20))
            rows = rng.integers(0, int(rng.choice([2, 16, 256])), (lines, ls), dtype=np.uint8)
            rows[1::3] = rows[0::3][:len(rows[1::3])]
            param = rng.integers(0, 256, 8, dtype=np.uint8).tobytes() if trial % 2 else jobwriter.PARAM_4BPP
            enc = bandcodec.BandEncoder(param)
            s = enc.encode(rows.tobytes(), ls, lines, trial % 3 == 0)
            self.assertEqual(s, enc.encode_python(rows.tobytes(), ls, lines, trial % 3 == 0))
            bad = bytearray(s)
            bad[int(rng.integers(0, len(bad)))] ^= 1 << int(rng.integers(0, 8))
            for stream in (s, bytes(bad), s[:len(s) // 2]):
                outcome = []
                for f in (bandcodec.check_band, bandcodec.check_band_python):
                    try:
                        outcome.append(f(stream, ls, lines, param))
                    except (bandcodec.FormatError, IndexError) as e:
                        outcome.append(repr(e))
                self.assertEqual(outcome[0], outcome[1])

    def test_check_band_agrees_with_decoder(self):
        """the fast check used before sending refuses exactly what the decoder refuses, with the same message"""
        rng = np.random.default_rng(11)
        band = np.tile(rng.integers(0, 16, 40, dtype=np.uint8), 12)
        band[::5] = rng.integers(0, 256, len(band[::5]), dtype=np.uint8)
        good = bandcodec.BandEncoder(jobwriter.PARAM_4BPP).encode(band.tobytes(), 40, 12, True)
        for trial in range(400):
            s = bytearray(good)
            for _ in range(int(rng.integers(1, 4))):
                s[int(rng.integers(0, len(s)))] ^= 1 << int(rng.integers(0, 8))
            if trial % 7 == 0:
                s = s[:int(rng.integers(0, len(s)))]
            outcome = []
            for f in (bandcodec.decode_band, bandcodec.check_band):
                try:
                    f(bytes(s), 40, 12, jobwriter.PARAM_4BPP)
                    outcome.append("ok")
                except (bandcodec.FormatError, IndexError) as e:
                    outcome.append(repr(e))
            self.assertEqual(outcome[0], outcome[1])


def page_with_content(w, h):
    g = np.full((h, w), 255, np.uint8)
    g[600:1200, 600:1200] = 0            # 1-inch black square
    g[1500:1800, 600:3000] = 128         # 50 % gray bar
    g[1600:1700, 700:1500] = 255         # white "text" knocked out of the bar
    g[2000:2006, 600:3000] = 217         # thin light rule
    return g


class Jobs(unittest.TestCase):
    def build(self, media="iso_a4_210x297mm", **kw):
        w, h = jobwriter.PAPER[media][2:4]
        job = pipeline.build_gray([page_with_content(w, h)], media=media, job_name="test", user="test", **kw)
        return job

    def test_a4_plain_4bpp(self):
        problems, info = device.validate(self.build())
        self.assertEqual(problems, [])
        self.assertEqual(info["sizes"], [(4958, 4678, 4)])

    def test_a5_and_heavy_use_2bpp(self):
        for media, mtype in (("iso_a5_148x210mm", "stationery"), ("iso_a4_210x297mm", "stationery-heavyweight"),
                             ("na_number-10_4.125x9.5in", "stationery")):
            problems, info = device.validate(self.build(media, media_type=mtype))
            self.assertEqual(problems, [])
            self.assertEqual(info["sizes"][0][2], 2)

    def test_copies(self):
        _, info = device.validate(self.build(copies=3))
        self.assertEqual((info["sheets"], info["collated"]), (3, True))
        _, info = device.validate(self.build(copies=3, collate=False))
        self.assertEqual((info["sheets"], info["collated"]), (3, False))

    def test_text_stays_solid_black(self):
        pg = decode.decode_job_bytes(self.build())[0]
        a = decode.to_array(pg)
        self.assertTrue((a[400 + 20:800 - 20, 600 + 20:1200 - 20] == 14).all())   # square at 600 dpi rows 600..1200

    def test_band_size_limit(self):
        for parts in pipeline.encode_page(np.random.default_rng(1).integers(0, 256, (200, 2480), dtype=np.uint8), 2480):
            self.assertLessEqual(len(parts[2]), pipeline.MAX_BAND_STREAM)


class Raster(unittest.TestCase):
    @staticmethod
    def pack_line(row):
        out = bytearray()
        i = 0
        while i < len(row):
            j = i
            while j + 1 < len(row) and row[j + 1] == row[i] and j - i < 127:
                j += 1
            if j > i:
                out += bytes([j - i, row[i]])
                i = j + 1
            else:
                out += bytes([0, row[i]])
                i += 1
        return out

    def sample(self):
        w, h = 37, 5
        g = (np.arange(w * h).reshape(h, w) * 7 % 256).astype(np.uint8)
        body = bytearray()
        for y in range(h):
            body += bytes([0]) + self.pack_line(g[y].tobytes())
        return g, body

    def test_pwg(self):
        g, body = self.sample()
        hdr = bytearray(1796)
        struct.pack_into(">II", hdr, 276, 600, 600)
        struct.pack_into(">II", hdr, 372, g.shape[1], g.shape[0])
        struct.pack_into(">I", hdr, 388, 8)
        struct.pack_into(">I", hdr, 400, 18)
        self.assertTrue(np.array_equal(render.read_pwg(b"RaS2" + bytes(hdr) + bytes(body))[0][0], g))

    def test_size_limit(self):
        hdr = bytearray(32)
        hdr[0] = 8
        struct.pack_into(">III", hdr, 12, 10000, 10000, 600)          # 124 bytes claiming a huge page
        data = b"UNIRAST\x00" + struct.pack(">I", 1) + bytes(hdr) + bytes([255, 128] * 40)
        self.assertRaises(ValueError, render.read_urf, data)

    def test_image_alpha_and_orientation(self):
        """transparent areas print as paper; photos stored sideways are turned by their orientation tag"""
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            png, jpg = os.path.join(td, "a.png"), os.path.join(td, "b.jpg")
            Image.new("RGBA", (40, 30), (0, 0, 0, 0)).save(png)
            exif = Image.Exif()
            exif[0x0112] = 6                                    # rotate 90 degrees clockwise to display
            Image.new("L", (40, 30), 255).save(jpg, exif=exif)
            self.assertEqual(render.read_image(png)[0][0].min(), 255)
            self.assertEqual(render.read_image(jpg)[0][0].shape, (40, 30))

    def test_resolution_limits(self):
        """a raster page's resolution must be plausible (it sets how far the page is resampled); a photo's is
        assumed when it is not"""
        from PIL import Image
        g, body = self.sample()
        with tempfile.TemporaryDirectory() as td:
            for dpi, ok in ((0, False), (1, False), (50000, False), (300, True)):
                hdr = bytearray(32)
                hdr[0] = 8
                struct.pack_into(">III", hdr, 12, g.shape[1], g.shape[0], dpi)
                path = os.path.join(td, f"{dpi}.urf")
                with open(path, "wb") as f:
                    f.write(b"UNIRAST\x00" + struct.pack(">I", 1) + bytes(hdr) + bytes(body))
                pages = render.iter_document(path, "image/urf", 4958, 7016, td)[1]
                if ok:
                    self.assertEqual(len(list(pages)), 1)
                else:
                    self.assertRaises(ValueError, list, pages)
            jpg = os.path.join(td, "a.jpg")
            Image.new("L", (40, 30), 128).save(jpg, dpi=(1, 1))
            self.assertEqual(render.read_image(jpg)[0][1], 300)

    def test_urf(self):
        g, body = self.sample()
        hdr = bytearray(32)
        hdr[0] = 8
        struct.pack_into(">III", hdr, 12, g.shape[1], g.shape[0], 600)
        data = b"UNIRAST\x00" + struct.pack(">I", 1) + bytes(hdr) + bytes(body)
        self.assertTrue(np.array_equal(render.read_urf(data)[0][0], g))

    @unittest.skipUnless(native.library(), "no C compiler")
    def test_c_snap_matches_python(self):
        """snap_antialiasing in C gives exactly what the numpy reference gives, at the window edges too"""
        rng = np.random.default_rng(8)
        for trial in range(300):
            rows_, w = int(rng.integers(1, 40)), int(rng.integers(1, 50))
            win = rng.choice([0, 0, 10, 48, 49, 100, 127, 128, 200, 231, 232, 255, 255], (rows_, w)).astype(np.uint8)
            if trial % 3 == 0:
                win[rng.random((rows_, w)) < 0.7] = 128                    # gray areas
            y = int(rng.integers(0, rows_))
            n = int(rng.integers(1, rows_ - y + 1))
            self.assertTrue(np.array_equal(native.snap(win, y, n, 48, 232), render._snap_python(win, y, n, 48, 232)))

    @unittest.skipUnless(native.library(), "no C compiler")
    def test_c_decoder_matches_python(self):
        """the C line decoder gives exactly what the Python reference gives: rows, position, repeats left over, and
        the same refusal of cut-off data, also when only skipping"""
        rng = np.random.default_rng(3)
        for trial in range(400):
            bpp, urf = int(rng.choice([1, 3, 4])), trial % 2 == 0
            line_bytes, rows = int(rng.integers(1, 60)) * bpp, int(rng.integers(1, 30))
            data = bytearray()
            while len(data) < rows * line_bytes:
                data.append(int(rng.choice([0, 1, 5, 255])))                   # line repeat
                for _ in range(int(rng.integers(1, 6))):
                    c = int(rng.choice([0, 3, 127, 128, 129, 200, 255]))
                    n = (c + 1 if c < 128 else 129 if c == 128 else 257 - c) * bpp
                    data += bytes([c]) + rng.integers(0, 256, bpp if c < 128 else 0 if urf and c == 128 else n,
                                                      dtype=np.uint8).tobytes()
            for d in (bytes(data), bytes(data[:int(rng.integers(0, len(data)))])):
                for out in (True, False):
                    res = []
                    for f in (native.unpack, render._unpack_python):
                        rows_out = np.full((rows, line_bytes), 7, np.uint8) if out else None
                        try:
                            pos, left = f(d, 0, line_bytes, bpp, urf, rows_out, rows)
                        except IndexError:
                            pos, left = -1, 0
                        res.append((pos, left if pos >= 0 else 0, None if rows_out is None or pos < 0
                                    else rows_out.tobytes()))
                    self.assertEqual(res[0], res[1])


class Rows(unittest.TestCase):
    def test_window(self):
        """a Window gives the rows asked for, whatever the blocks, also when it skips rows"""
        rng = np.random.default_rng(1)
        for trial in range(300):
            h = int(rng.integers(1, 400))
            g = rng.integers(0, 256, (h, 3), dtype=np.uint8)
            cuts = sorted(set(rng.integers(1, max(2, h), int(rng.integers(0, 6))).tolist()) - {0, h})
            win = rows.Window(rows.Page(g.shape, [g[a:b] for a, b in zip([0] + cuts, cuts + [h])]))
            a = 0
            for _ in range(8):
                a = min(h, a + int(rng.integers(0, 120)))
                b = a + int(rng.integers(0, 200))
                self.assertTrue(np.array_equal(win(a, b), g[a:b]))

    def test_pages_match_arrays(self):
        """a page given a few rows at a time (rows.Page, blocks of any size) gives what the whole array gives"""
        rng = np.random.default_rng(2)
        for trial in range(12):
            h, w = int(rng.integers(1, 900)), int(rng.integers(16, 70))
            g = rng.choice([0, 0, 30, 128, 200, 240, 255, 255, 255], (h, w)).astype(np.uint8)
            step = int(rng.integers(1, 300))
            for f in (lambda p: screens.render_native(p, max(1, h * 2 // 3)), screens.render_600_2bpp,
                      render.snap_antialiasing, lambda p: render.fit_gray(p, w + 2, max(1, h - 3)),
                      lambda p: render.fit_gray(p, w + 9, h + 4, centre=True)):
                page = f(rows.Page(g.shape, (g[y:y + step] for y in range(0, h, step))))
                self.assertIsInstance(page, rows.Page)
                self.assertTrue(np.array_equal(rows.whole(page), f(g)))

    @unittest.skipUnless(native.library(), "no C compiler")
    def test_c_halftone_matches_python(self):
        """the 4 bpp levels and the packing in C give exactly what the numpy reference gives"""
        rng = np.random.default_rng(4)
        for trial in range(60):
            h, w = int(rng.integers(1, 700)), int(rng.integers(1, 90))
            g = rng.choice([0, 0, 1, 30, 128, 200, 254, 255, 255, 255], (h, w)).astype(np.uint8)
            if trial % 3 == 0:
                g[rng.random((h, w)) < 0.6] = int(rng.integers(1, 255))         # gray areas
            rows400, ls = max(1, h * 2 // 3 + int(rng.integers(-2, 3))), ((w * 4 + 31) // 32) * 4
            res = []
            for lib in (native.library(), False):
                with mock.patch.object(native, "_lib", lib):
                    v = screens.render_native(g, rows400, trial % 2 == 1, 0.25, 64)
                    res.append((v, pipeline.pack4(v, ls + 4), pipeline.pack2(v & 3, (w * 2 + 31) // 32 * 4)))
            for a, b in zip(*res):
                self.assertTrue(np.array_equal(a, b))

    @unittest.skipUnless(native.library(), "no C compiler")
    def test_c_split_gray_matches_python(self):
        """split_gray in C (its erosions and dilations too) gives exactly what the numpy reference gives"""
        rng = np.random.default_rng(5)
        for trial in range(400):
            h, w = int(rng.integers(1, 90)), int(rng.integers(1, 90))
            g = rng.choice([0, 1, 60, 128, 200, 254, 255, 255], (h, w)).astype(np.uint8)
            if trial % 4 == 0:
                g[rng.random((h, w)) < rng.random()] = 128
            thin_r, near_r = tuple(rng.integers(0, 6, 2)), tuple(rng.integers(0, 25, 2))
            y = int(rng.integers(0, h))
            n = int(rng.integers(1, h - y + 1))
            ref = screens.split_gray((g > 0) & (g < 255), thin_r, near_r)
            for a, b in zip(native.split_gray(g, thin_r, near_r, y, n), ref):
                self.assertTrue(np.array_equal(a, b[y:y + n]))

    def test_raster_pages_as_rows(self):
        """URF pages decoded a few rows at a time are the pages decoded whole; pages not taken are skipped"""
        rng = np.random.default_rng(6)
        data = bytearray(b"UNIRAST\x00" + struct.pack(">I", 3))
        pages = [rng.choice([0, 128, 255], (int(rng.integers(300, 700)), 21)).astype(np.uint8) for _ in range(3)]
        for g in pages:
            hdr = bytearray(32)
            hdr[0] = 8
            struct.pack_into(">III", hdr, 12, g.shape[1], g.shape[0], 600)
            data += bytes(hdr)
            for y in range(0, len(g), 3):                       # each line three times: repeats across blocks
                g[y + 1:y + 3] = g[y]
                data += bytes([min(2, len(g) - y - 1)]) + Raster.pack_line(g[y].tobytes())
        skipped = [lines.page() for lines, _, _ in render._urf_pages(bytes(data))]     # each skipped for the next
        self.assertEqual([p.shape for p in skipped], [g.shape for g in pages])
        for (lines, _, _), g in zip(render._urf_pages(bytes(data)), pages):
            self.assertTrue(np.array_equal(rows.whole(lines.page()), g))


class Media(unittest.TestCase):
    def test_names(self):
        self.assertEqual(media.paper_from_ipp("iso_a4_210x297mm,tray-1"), "iso_a4_210x297mm")
        self.assertEqual(media.paper_from_ipp("Env10"), "na_number-10_4.125x9.5in")
        self.assertEqual(media.media_type_from_ipp("envelope"), "stationery")
        self.assertLessEqual(set(server.MEDIA), set(jobwriter.PAPER))
        self.assertEqual(server.paper_for_size(21000, 29700), "iso_a4_210x297mm")


class Delivery(unittest.TestCase):
    def test_slow_printer(self):
        """the printer takes data only as fast as it prints: a transfer longer than the stall time must not fail"""
        srv = socket.create_server(("127.0.0.1", 0))
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 32768)
        got = bytearray()

        def printer():
            conn, _ = srv.accept()
            with conn:
                while chunk := conn.recv(32768):
                    got.extend(chunk)
                    time.sleep(0.02)
        t = threading.Thread(target=printer, daemon=True)
        t.start()
        data = os.urandom(3 << 20)
        start = time.time()
        device.send(data, "127.0.0.1", srv.getsockname()[1], stall=0.3)
        t.join()
        srv.close()
        self.assertGreater(time.time() - start, 0.6)
        self.assertEqual(bytes(got), data)

    def test_printer_busy(self):
        """a connection refused while the printer finishes the previous job is tried again"""
        with socket.create_server(("127.0.0.1", 0)) as probe:
            port = probe.getsockname()[1]
        got = bytearray()

        def printer_later():
            time.sleep(1)
            with socket.create_server(("127.0.0.1", port)) as srv:
                conn, _ = srv.accept()
                with conn:
                    while chunk := conn.recv(65536):
                        got.extend(chunk)
        t = threading.Thread(target=printer_later, daemon=True)
        t.start()
        with mock.patch.object(device, "status", return_value={"reachable": True}):
            device.send(b"job" * 1000, "127.0.0.1", port, stall=0.3)
        t.join(5)
        self.assertEqual(bytes(got), b"job" * 1000)


class Ipp(unittest.TestCase):
    def test_roundtrip(self):
        size = {"x-dimension": (ipp.INTEGER, [21000]), "y-dimension": (ipp.INTEGER, [29700])}
        col = {"media-size": (ipp.BEGIN_COLLECTION, [size]), "media-type": (ipp.KEYWORD, ["stationery"])}
        msg = ipp.response(7, 0x0002, [(ipp.JOB, [(ipp.BEGIN_COLLECTION, "media-col", [col]),
                                                  (ipp.KEYWORD, "requested-attributes", ["a", "b"])])])
        req = ipp.Request(msg + b"DATA")
        self.assertEqual((req.operation, req.request_id, req.data), (2, 7, b"DATA"))
        self.assertEqual(req.values("requested-attributes"), ["a", "b"])
        self.assertEqual(req.get("media-col")["media-size"][1][0]["x-dimension"][1], [21000])

    def test_malformed(self):
        good = ipp.response(1, 0x000B, [])
        for bad in (good[:12],                                          # truncated attribute
                    good[:-1] + bytes([ipp.END_COLLECTION, 0, 0, 0, 0, ipp.END]),
                    good[:-1] + bytes([ipp.MEMBER, 0, 0, 0, 1]) + b"x" + bytes([ipp.END]),
                    good[:-1] + bytes([ipp.JOB, ipp.KEYWORD, 0, 0, 0, 1]) + b"x" + bytes([ipp.END])):
            self.assertRaises(ValueError, ipp.Request, bad)


class Server(unittest.TestCase):
    @staticmethod
    def message(port, op, attrs, job=()):
        ops = [(ipp.CHARSET, "attributes-charset", ["utf-8"]), (ipp.LANGUAGE, "attributes-natural-language", ["en"]),
               (ipp.URI, "printer-uri", [f"ipp://localhost:{port}/ipp/print"])] + attrs
        body = ipp.response(1, op, [])[:8] + bytes([ipp.OPERATION]) + b"".join(ipp.encode_attr(*a) for a in ops)
        if job:
            body += bytes([ipp.JOB]) + b"".join(ipp.encode_attr(*a) for a in job)
        return body + bytes([ipp.END])

    def call(self, port, op, attrs, data=b"", job=()):
        conn = http.client.HTTPConnection("localhost", port, timeout=10)
        try:
            conn.request("POST", "/ipp/print", self.message(port, op, attrs, job) + data,
                         {"Content-Type": "application/ipp"})
            return ipp.Request(conn.getresponse().read())
        finally:
            conn.close()

    def test_create_job_two_step_send(self):
        """CUPS clients send the document with last-document=false, then an empty Send-Document"""
        with tempfile.TemporaryDirectory() as td:
            httpd, port = self.start(td)
            try:
                job_id = self.call(port, 0x0005, []).get("job-id")
                one = self.call(port, 0x0006, [(ipp.INTEGER, "job-id", [job_id]), (ipp.BOOLEAN, "last-document", [False]),
                                               (ipp.MIME, "document-format", ["image/urf"])], self.urf())
                two = self.call(port, 0x0006, [(ipp.INTEGER, "job-id", [job_id]), (ipp.BOOLEAN, "last-document", [True])])
                self.assertEqual((one.operation, two.operation), (ipp.OK, ipp.OK))
                self.assertEqual(self.wait(port, job_id), server.COMPLETED)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_refusals_and_close_job(self):
        with tempfile.TemporaryDirectory() as td:
            httpd, port = self.start(td)
            try:
                urf = (ipp.MIME, "document-format", ["image/urf"])
                self.assertEqual(self.call(port, 0x0002, [urf], self.urf(), job=[(ipp.INTEGER, "copies", [500])]).operation,
                                 ipp.ATTRIBUTES_NOT_SUPPORTED)
                self.assertEqual(self.call(port, 0x0002, [urf, (ipp.KEYWORD, "compression", ["compress"])],
                                           self.urf()).operation, ipp.COMPRESSION_NOT_SUPPORTED)
                bad = self.call(port, 0x0002, [urf, (ipp.KEYWORD, "compression", ["gzip"])], b"not gzip")
                self.assertEqual(bad.operation, ipp.COMPRESSION_ERROR)
                self.assertEqual(self.wait(port, bad.get("job-id")), server.ABORTED)
                job_id = self.call(port, 0x0005, []).get("job-id")
                self.call(port, 0x0006, [(ipp.INTEGER, "job-id", [job_id]), (ipp.BOOLEAN, "last-document", [False]), urf],
                          self.urf())
                self.assertEqual(self.call(port, 0x003B, [(ipp.INTEGER, "job-id", [job_id])]).operation, ipp.OK)
                self.assertEqual(self.wait(port, job_id), server.COMPLETED)
            finally:
                httpd.shutdown()
                httpd.server_close()

    @staticmethod
    def pdf():
        """one A4 page with a black 3 x 2 inch rectangle"""
        content = b"0 g 72 600 216 144 re f"
        objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
                b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R>>",
                b"<</Length %d>>stream\n" % len(content) + content + b"\nendstream"]
        out, offsets = bytearray(b"%PDF-1.4\n"), []
        for k, obj in enumerate(objs, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n" % k + obj + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
        out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
        out += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
        return bytes(out)

    @unittest.skipUnless(sys.platform == "darwin" and render.quartz_binary(), "needs the Quartz renderer (macOS)")
    def test_pdf_job(self):
        with tempfile.TemporaryDirectory() as td:
            httpd, port = self.start(td)
            try:
                self.assertIn("application/pdf", self.call(port, 0x000B, []).values("document-format-supported"))
                job = self.call(port, 0x0002, [(ipp.MIME, "document-format", ["application/pdf"])], self.pdf())
                self.assertEqual(self.wait(port, job.get("job-id")), server.COMPLETED)
                name = [f for f in os.listdir(td) if f.endswith(".job")][0]
                page = decode.to_array(decode.decode_job_bytes(read(os.path.join(td, name)))[0])
                self.assertGreater(int((page == 14).sum()), 1_000_000)        # the black rectangle
            finally:
                httpd.shutdown()
                httpd.server_close()

    def start(self, dry_run):
        printer = server.Printer("127.0.0.1", "test", 0, dry_run=dry_run)
        self.addCleanup(shutil.rmtree, printer.spool, True)
        httpd = server.make_server(0)
        httpd.printer = printer
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        return httpd, httpd.server_address[1]

    @staticmethod
    def urf(pages=1):
        g, body = Raster().sample()
        hdr = bytearray(32)
        hdr[0] = 8
        struct.pack_into(">III", hdr, 12, g.shape[1], g.shape[0], 600)
        return b"UNIRAST\x00" + struct.pack(">I", pages) + (bytes(hdr) + bytes(body)) * pages

    def test_stream(self):
        """a job is sent page by page; joined, it is the job of the whole document, collated copies again whole"""
        t = b"\x07\xea\x0a\x1f\x03\x04\x05"
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            with open(path, "wb") as f:
                f.write(self.urf(3))
            paper = jobwriter.PAPER["iso_a4_210x297mm"][2:4]
            for copies, collate, sheets in ((1, True, [1, 1, 1, 0]), (2, True, [1, 1, 1, 0] * 2),
                                            (2, False, [2, 2, 2, 0])):
                _, pieces = printjob.stream_job(path, td, "image/urf", copies=copies, collate=collate, time_bytes=t)
                pieces = list(pieces)
                self.assertEqual([n for _, n, _ in pieces], sheets)
                whole = pipeline.build_gray(render.iter_document(path, "image/urf", *paper, td)[1], copies=copies,
                                            collate=collate, job_name="document", user="user",
                                            host="lbp6030-printer-app", time_bytes=t)
                self.assertEqual(b"".join(d for d, _, _ in pieces), whole)

    def test_sheet_limit_without_page_count(self):
        """raster without a page count is counted before anything is printed"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            doc = self.urf(3)
            with open(path, "wb") as f:
                f.write(doc[:8] + struct.pack(">I", 0) + doc[12:])
            self.assertEqual(printjob.stream_job(path, td, "image/urf", max_sheets=3)[0], 3)
            self.assertRaises(ValueError, printjob.stream_job, path, td, "image/urf", max_sheets=2)

    def test_cancel_during_last_part(self):
        """a cancel accepted while the last page is sent ends the job canceled"""
        up = dict(reachable=True, state="idle", errors=[], reasons=[], pages=10, toner_level=None, toner_max=None,
                  toner_name=None)

        def slow_send(data, host, report, cancelled, sent):
            for _ in data:
                time.sleep(0.5)
                sent()
        with tempfile.TemporaryDirectory() as td, mock.patch.object(device, "status", return_value=up), \
                mock.patch.object(device, "send", slow_send), \
                mock.patch.object(device, "wait_printed", return_value=True):
            printer = server.Printer("192.0.2.1", "test", 0)
            self.addCleanup(shutil.rmtree, printer.spool, True)
            httpd = server.make_server(0)
            httpd.printer = printer
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            port = httpd.server_address[1]
            try:
                jid = self.call(port, 0x0002, [(ipp.MIME, "document-format", ["image/urf"])], self.urf()).get("job-id")
                deadline = time.time() + 30
                while printer.jobs[jid].impressions == 0 and time.time() < deadline:
                    time.sleep(0.05)
                self.assertEqual(self.call(port, 0x0008, [(ipp.INTEGER, "job-id", [jid])]).operation, ipp.OK)
                self.assertEqual(self.wait(port, jid), server.CANCELED)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_cancel_between_pages(self):
        """a stop between pages ends the job after them, with a trailer that counts them"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            with open(path, "wb") as f:
                f.write(self.urf(3))
            stop = []
            _, pieces = printjob.stream_job(path, td, "image/urf", stop=lambda: bool(stop))
            sent = []
            for piece in pieces:
                sent.append(piece)
                stop.append(True)
            self.assertEqual([(n, end) for _, n, end in sent], [(1, False), (0, True)])
            problems, info = device.validate(b"".join(d for d, _, _ in sent))
            self.assertEqual((problems, info["pages"]), ([], 1))

    def wait(self, port, job_id):
        for _ in range(100):
            state = self.call(port, 0x0009, [(ipp.INTEGER, "job-id", [job_id])]).get("job-state")
            if state in (server.COMPLETED, server.ABORTED, server.CANCELED):
                return state
            time.sleep(0.2)
        return state

    def test_print_job_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            httpd, port = self.start(td)
            try:
                attrs = self.call(port, 0x000B, [])
                self.assertEqual(attrs.operation, ipp.OK)
                self.assertIn("image/urf", attrs.values("document-format-supported"))
                job = self.call(port, 0x0002, [(ipp.MIME, "document-format", ["image/urf"])], self.urf(3))
                self.assertEqual(job.operation, ipp.OK)
                self.assertEqual(self.wait(port, job.get("job-id")), server.COMPLETED)
                jobs = sorted(f for f in os.listdir(td) if f.endswith(".job"))
                self.assertEqual([device.validate(read(os.path.join(td, f)))[1]["pages"] for f in jobs], [3])
            finally:
                httpd.shutdown()
                httpd.server_close()


    def test_page_ranges_chunked_gzip(self):
        """page-ranges selects pages; a chunked, gzip-compressed upload arrives intact"""
        with tempfile.TemporaryDirectory() as td:
            httpd, port = self.start(td)
            try:
                doc = self.urf(3)
                body = self.message(port, 0x0002, [(ipp.MIME, "document-format", ["image/urf"]),
                                                   (ipp.KEYWORD, "compression", ["gzip"])],
                                    job=[(ipp.RANGE, "page-ranges", [(2, 3)])]) + gzip.compress(doc)
                conn = http.client.HTTPConnection("localhost", port, timeout=10)
                conn.request("POST", "/ipp/print", (body[i:i + 1000] for i in range(0, len(body), 1000)),
                             {"Content-Type": "application/ipp", "Transfer-Encoding": "chunked"},
                             encode_chunked=True)
                job = ipp.Request(conn.getresponse().read())
                conn.close()
                self.assertEqual(job.operation, ipp.OK)
                self.assertEqual(self.wait(port, job.get("job-id")), server.COMPLETED)
                jobs = sorted(f for f in os.listdir(td) if f.endswith(".job"))
                self.assertEqual([device.validate(read(os.path.join(td, f)))[1]["pages"] for f in jobs], [2])
                inputs = [f for f in os.listdir(td) if f.endswith(".input")]
                self.assertEqual(read(os.path.join(td, inputs[0])), doc)
                bad = self.call(port, 0x0004, [], job=[(ipp.RANGE, "page-ranges", [(3, 2)])])
                self.assertEqual(bad.operation, ipp.ATTRIBUTES_NOT_SUPPORTED)
                attrs = self.call(port, 0x0009, [(ipp.INTEGER, "job-id", [job.get("job-id")])])
                self.assertEqual((attrs.get("job-impressions"), attrs.get("job-impressions-completed")), (2, 2))
                self.assertTrue(attrs.get("job-uuid").startswith("urn:uuid:"))
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_http_checks(self):
        """unknown Host names are refused (DNS rebinding); IPP responses are not cached; icons answer 304"""
        with tempfile.TemporaryDirectory() as td:
            httpd, port = self.start(td)
            try:
                def get(path, headers):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                    try:
                        conn.request("GET", path, headers=headers)
                        r = conn.getresponse()
                        return r.status, r.getheader("Last-Modified"), r.read()
                    finally:
                        conn.close()
                self.assertEqual(get("/", {"Host": "attacker.example:8631"})[0], 400)
                status, changed, png = get("/icon.png", {})
                self.assertEqual((status, png[:4]), (200, b"\x89PNG"))
                self.assertEqual(get("/icon.png", {"If-Modified-Since": changed})[:2], (304, changed))
                conn = http.client.HTTPConnection("localhost", port, timeout=10)
                conn.request("POST", "/ipp/print", self.message(port, 0x000B, []), {"Content-Type": "application/ipp"})
                self.assertEqual(conn.getresponse().getheader("Cache-Control"), "no-cache")
                conn.close()
            finally:
                httpd.shutdown()
                httpd.server_close()
        self.assertFalse(server.local_client("8.8.8.8", "192.168.1.2"))
        self.assertTrue(server.local_client("::ffff:192.168.1.7", "::ffff:192.168.1.2"))
        self.assertTrue(server.local_client("2001:db8:1:2::7", "2001:db8:1:2::1"))

    def printer_and_job(self, td, pages=3):
        printer = server.Printer("192.0.2.1", "test", 0)
        self.addCleanup(shutil.rmtree, printer.spool, True)
        path = os.path.join(td, "doc.urf")
        with open(path, "wb") as f:
            f.write(self.urf(pages))
        job = types.SimpleNamespace(id=1, cancel=threading.Event(), impressions=0, document=path, message="",
                                    counter_start=None)
        return printer, job, ((d, n) for d, n, _ in printjob.stream_job(path, td, "image/urf")[1])

    def test_waits_for_printer(self):
        """a printer that is switched off when the job starts is waited for"""
        start, sent = time.time(), []

        def fake_send(data, host, report, cancelled, sent=None, _sizes=sent):
            n = 0
            for d in data:
                n += len(d)
                sent()
            _sizes.append(n)

        def status(host):
            up = time.time() - start > 1
            return dict(reachable=up, state="idle", errors=[], reasons=[] if up else ["offline-report"],
                        pages=10 if up else None, toner_level=None, toner_max=None, toner_name=None)
        with tempfile.TemporaryDirectory() as td, mock.patch.object(device, "status", status), \
                mock.patch.object(device, "send", fake_send), \
                mock.patch.object(device, "wait_printed", return_value=True):
            printer, job, parts = self.printer_and_job(td)
            state, _ = printer._deliver(job, parts)
        self.assertEqual((state, len(sent), job.counter_start, job.impressions), (server.COMPLETED, 1, 10, 3))

    def test_cancel_while_waiting(self):
        off = dict(reachable=False, state="unreachable", errors=[], reasons=["offline-report"], pages=None,
                   toner_level=None, toner_max=None, toner_name=None)
        with tempfile.TemporaryDirectory() as td, mock.patch.object(device, "status", return_value=off):
            printer, job, parts = self.printer_and_job(td, pages=1)
            threading.Timer(0.5, job.cancel.set).start()
            start = time.time()
            state, _ = printer._deliver(job, parts)
        self.assertEqual(state, server.CANCELED)
        self.assertLess(time.time() - start, 3)

    def test_worker_crash_ends_the_job(self):
        """a worker that dies with a job open on the printer: the job gets a trailer, then the error"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            with open(path, "wb") as f:
                f.write(self.urf(3))
            first = next(printjob.stream_job(path, td, "image/urf")[1])
            piece = os.path.join(td, "piece")
            with open(piece, "wb") as f:
                f.write(first[0])
            script = ("import os, struct, sys; d = open(sys.argv[1], 'rb').read(); w = sys.stdout.buffer.write; "
                      "w(b'C' + struct.pack('>I', 1) + b'3'); "
                      "w(b'P' + struct.pack('>I', len(d) + 4) + struct.pack('>I', 1) + d); "
                      "sys.stdout.flush(); os._exit(3)")
            got = []
            with worker.Worker({}, cmd=[sys.executable, "-c", script, piece]) as w:
                self.assertEqual(w.count, 3)
                with self.assertRaises(RuntimeError):
                    for data, sheets in w.pieces():
                        got.append(data)
            problems, info = device.validate(b"".join(got))
            self.assertEqual((problems, info["pages"]), ([], 1))

    def test_worker_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            with open(path, "wb") as f:
                f.write(b"UNIRAST\x00" + struct.pack(">I", 1) + b"broken")
            params = dict(path=path, content_type="image/urf", media="iso_a4_210x297mm", media_type="stationery",
                          copies=1, collate=True, toner_save=False, job_name="t", user="t", fit=True, max_sheets=10,
                          page_ranges=None)
            with self.assertRaises(ValueError):           # with the page count already sent: from the pieces
                with worker.Worker(params) as w:
                    list(w.pieces())

    def fake_worker(self, td, script_tail, pages=3):
        """a worker process that sends the page count and the first pages of a real job, then script_tail"""
        path = os.path.join(td, "doc.urf")
        with open(path, "wb") as f:
            f.write(self.urf(pages))
        it = printjob.stream_job(path, td, "image/urf")[1]
        for i in range(pages):
            with open(os.path.join(td, f"p{i}"), "wb") as f:
                f.write(next(it)[0])
        script = ("import os, struct, sys, time; w = sys.stdout.buffer.write; d = sys.argv[1]; "
                  f"w(b'C' + struct.pack('>I', 1) + b'{pages}'); "
                  f"[w(b'P' + struct.pack('>I', os.path.getsize(f'{{d}}/p{{i}}') + 4) + struct.pack('>I', 1) "
                  f"+ open(f'{{d}}/p{{i}}', 'rb').read()) for i in range({pages})]; sys.stdout.flush(); " + script_tail)
        return worker.Worker({}, cmd=[sys.executable, "-c", script, td])

    def test_worker_cancel_hang_garbage(self):
        """forwarding stops at a cancel; a hung worker or unknown output ends the open job, without waiting forever"""
        with tempfile.TemporaryDirectory() as td:
            stop = []
            with self.fake_worker(td, "time.sleep(30)") as w:
                got = []
                for data, n in w.pieces(lambda: bool(stop)):
                    got.append(data)
                    stop.append(True)
            self.assertEqual(device.validate(b"".join(got))[1]["pages"], 1)
        for tail, error in (("time.sleep(30)", TimeoutError), ("w(b'Z\\0\\0\\0\\0'); sys.stdout.flush(); "
                                                                  "time.sleep(30)", RuntimeError)):
            with tempfile.TemporaryDirectory() as td, mock.patch.object(worker, "PAGE_TIMEOUT", 1):
                start, got = time.time(), []
                with self.fake_worker(td, tail) as w, self.assertRaises(error):
                    for data, n in w.pieces():
                        got.append(data)
                self.assertLess(time.time() - start, 15)
                problems, info = device.validate(b"".join(got))
                self.assertEqual((problems, info["pages"]), ([], 3))

    def test_collated_cancel(self):
        """a stop in the second collated copy ends that copy after the pages so far"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            with open(path, "wb") as f:
                f.write(self.urf(3))
            stop, got = [], []
            for data, n, end in printjob.stream_job(path, td, "image/urf", copies=2, stop=lambda: bool(stop))[1]:
                got.append((data, n, end))
                if len(got) == 5:                  # the first page of the second copy
                    stop.append(True)
            self.assertEqual([(n, end) for _, n, end in got], [(1, False)] * 3 + [(0, True), (1, False), (0, True)])
            second = b"".join(d for d, _, _ in got[4:])
            self.assertEqual(device.validate(second)[1]["pages"], 1)

    def test_job_thread_survives(self):
        """nothing one job does (a failing notification here) stops the jobs after it; the log survives deletion"""
        with tempfile.TemporaryDirectory() as td, mock.patch.object(server, "notify", side_effect=ValueError("x")):
            printer = server.Printer("127.0.0.1", "test", 0, dry_run=td, notify=True)
            self.addCleanup(shutil.rmtree, printer.spool, True)
            jobs = []
            for doc in (b"UNIRAST\x00" + struct.pack(">I", 1) + b"broken", self.urf()):
                job = server.Job(len(jobs) + 1, ipp.Request(self.message(0, 0x0002, [])))
                job.format, job.document = "image/urf", os.path.join(printer.spool, f"d{len(jobs)}")
                with open(job.document, "wb") as f:
                    f.write(doc)
                printer.jobs[job.id] = job
                printer._queue(job)
                jobs.append(job)
            deadline = time.time() + 30
            while jobs[1].state != server.COMPLETED and time.time() < deadline:
                time.sleep(0.1)
            self.assertEqual([j.state for j in jobs], [server.ABORTED, server.COMPLETED])
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "logs", "app.log")
            saved = dict(server._log)
            server.log_to(path, capture=False)
            try:
                server.log("one")
                shutil.rmtree(os.path.join(td, "logs"))
                server.log("two")
            finally:
                server._log["out"].close()
                server._log.update(saved)
            self.assertIn("two", read(path).decode())
        with mock.patch.object(server.shutil, "which", return_value="/bin/true"), \
             mock.patch.object(server.subprocess, "Popen", side_effect=OSError) as popen:
            server.notify("-x", "a\0b")                         # never raises
        self.assertNotIn("\0", "".join(popen.call_args.args[0]))

    def test_limits_and_sizes(self):
        """raster without a page count is counted with the page ranges; the C codec refuses wrong sizes"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            doc = self.urf(6)
            with open(path, "wb") as f:
                f.write(doc[:8] + struct.pack(">I", 0) + doc[12:])
            self.assertEqual(printjob.stream_job(path, td, "image/urf", max_sheets=2, page_ranges=[(5, 6)])[0], 2)
            self.assertRaises(ValueError, printjob.stream_job, path, td, "image/urf", max_sheets=2,
                              page_ranges=[(4, 6)])
        self.assertRaises(ValueError, bandcodec.BandEncoder(jobwriter.PARAM_4BPP).encode_fitted, b"abc", 1, 8, True, 9)
        self.assertEqual(device.send([b"job"], "192.0.2.1", cancelled=lambda: True), b"")   # nothing sent

    def test_log_rotation(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(server, "LOG_MAX", 200):
            path = os.path.join(td, "app.log")
            saved = dict(server._log)
            server.log_to(path, capture=False)
            try:
                for i in range(30):
                    server.log(f"line {i:02d} " + "x" * 20)
            finally:
                server._log["out"].close()
                server._log.update(saved)
            current, older = read(path).decode(), read(os.path.join(td, "app.1.log")).decode()
            self.assertLessEqual(len(current), 200 + 50)
            self.assertIn("line 29", current)
            self.assertNotIn("line 00", current + older)     # only one older file is kept
            self.assertEqual(sorted(os.listdir(td)), ["app.1.log", "app.log"])

    def test_notifications(self):
        """printer problems are notified once while a job prints; toner low once whenever it appears"""
        printer = server.Printer("192.0.2.1", "test", 0, notify=True)
        self.addCleanup(shutil.rmtree, printer.spool, True)

        def status(*reasons):
            return dict(reachable=True, state="idle", errors=[], reasons=list(reasons), pages=1, toner_level=None,
                        toner_max=None, toner_name=None)
        with mock.patch.object(server, "notify") as notify:
            printer._set_status(status("media-jam-error"))                   # idle: nobody to tell
            printer.current = types.SimpleNamespace(counter_start=None)
            for reasons in (["media-jam-error"], ["media-jam-error"], [], ["media-empty-error"],
                            ["media-empty-error", "toner-low-warning"]):
                printer._set_status(status(*reasons))
            printer.current = None
            printer._set_status(status("toner-low-warning"))
        self.assertEqual([c.args[1] for c in notify.call_args_list],
                         [server.NOTICES["media-jam-error"], server.NOTICES["media-empty-error"],
                          server.NOTICES["toner-low-warning"]])

    def test_progress(self):
        """job-impressions-completed and printer-state-message follow the page counter while printing"""
        printer = server.Printer("192.0.2.1", "test", 0)
        self.addCleanup(shutil.rmtree, printer.spool, True)
        job = server.Job(1, ipp.Request(self.message(0, 0x0002, [])))
        job.state, job.sheets, job.impressions, job.counter_start = server.PROCESSING, 40, 16, 100
        printer.current = job
        printer._set_status(dict(reachable=True, state="printing", errors=[], reasons=[], pages=112,
                                 toner_level=90, toner_max=100, toner_name="Toner"))
        attrs = dict((a[1], a[2]) for a in printer.job_attributes(job, "localhost", {"all"}))
        self.assertEqual((attrs["job-impressions"], attrs["job-impressions-completed"]), ([40], [12]))
        self.assertEqual(printer.state_message(), "Printing (12 of 40 pages).")

    def test_stopped_after_error(self):
        """a printer that is fine again after an error but prints nothing more ends the job, naming the pages
        still to print"""
        printer = server.Printer("192.0.2.1", "test", 0)
        self.addCleanup(shutil.rmtree, printer.spool, True)
        job = server.Job(1, ipp.Request(self.message(0, 0x0002, [])))
        job.state, job.sheets, job.impressions, job.counter_start = server.PROCESSING, 20, 20, 1000
        printer.current = job

        def status(state, pages, *reasons):
            return dict(reachable=True, state=state, errors=[], reasons=list(reasons), pages=pages,
                        toner_level=None, toner_max=None, toner_name=None)
        polls = iter([status("idle", 1008, "media-empty-error")] + [status("idle", 1008)] * 5)
        with mock.patch.object(device, "status", lambda host: next(polls)), \
                mock.patch.object(device.time, "sleep"), mock.patch.object(server, "STOPPED_AFTER", 0):
            self.assertFalse(printer._count_printed(job))
        self.assertEqual(printer._unprinted(job), "The printer stopped after it ran out of paper: 8 of 20 sheets "
                                                  "printed. Pages 9–20 still need printing.")

    def test_not_stopped(self):
        """a printer that is busy, still out of paper, or never had an error is waited for"""
        printer = server.Printer("192.0.2.1", "test", 0)
        self.addCleanup(shutil.rmtree, printer.spool, True)
        job = server.Job(1, ipp.Request(self.message(0, 0x0002, [])))
        job.sheets, job.impressions, job.counter_start, job.active = 10, 10, 0, time.time() - 1000
        st = dict(reachable=True, state="idle", errors=[], reasons=["toner-low-warning"], pages=3)
        self.assertFalse(printer._stopped(job, st))                       # no error during the job
        job.trouble.add("media-jam-error")
        self.assertTrue(printer._stopped(job, st))
        for change in (dict(state="printing"), dict(state="warmup"), dict(reasons=["media-jam-error"]),
                       dict(reachable=False)):
            self.assertFalse(printer._stopped(job, dict(st, **change)), change)
        job.active = time.time()
        self.assertFalse(printer._stopped(job, st))                       # sat still only briefly

    def test_remaining_pages(self):
        """pages still to print: of the page-ranges asked for; unknown for several copies"""
        job = server.Job(1, ipp.Request(self.message(0, 0x0002, [])))
        job.sheets = 8
        self.assertEqual(server.remaining_pages(job, 3), "4–8")
        self.assertIsNone(server.remaining_pages(job, 8))
        job.attrs["page-ranges"] = (0, [(2, 4), (7, 7), (9, 12)])
        self.assertEqual(server.remaining_pages(job, 2), "4, 7, 9–12")
        job.attrs["copies"] = (0, [2])
        self.assertIsNone(server.remaining_pages(job, 2))


if __name__ == "__main__":
    unittest.main()

"""Self-contained tests (no printer, no vendor software): python3 -m unittest discover tests"""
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
from lbp6030 import bandcodec, decode, device, ipp, jobwriter, media, pipeline, printjob, render, server  # noqa: E402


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

    def test_urf(self):
        g, body = self.sample()
        hdr = bytearray(32)
        hdr[0] = 8
        struct.pack_into(">III", hdr, 12, g.shape[1], g.shape[0], 600)
        data = b"UNIRAST\x00" + struct.pack(">I", 1) + bytes(hdr) + bytes(body)
        self.assertTrue(np.array_equal(render.read_urf(data)[0][0], g))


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
    def call(self, port, op, attrs, data=b"", job=()):
        ops = [(ipp.CHARSET, "attributes-charset", ["utf-8"]), (ipp.LANGUAGE, "attributes-natural-language", ["en"]),
               (ipp.URI, "printer-uri", [f"ipp://localhost:{port}/ipp/print"])] + attrs
        body = ipp.response(1, op, [])[:8] + bytes([ipp.OPERATION]) + b"".join(ipp.encode_attr(*a) for a in ops)
        if job:
            body += bytes([ipp.JOB]) + b"".join(ipp.encode_attr(*a) for a in job)
        body += bytes([ipp.END])
        conn = http.client.HTTPConnection("localhost", port, timeout=10)
        try:
            conn.request("POST", "/ipp/print", body + data, {"Content-Type": "application/ipp"})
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

    def test_parts(self):
        """a document goes out as jobs of 1, 2, 4 ... pages; collated copies send them all again"""
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "doc.urf")
            with open(path, "wb") as f:
                f.write(self.urf(3))
            for copies, collate, sheets in ((1, True, [1, 2]), (2, True, [1, 2, 1, 2]), (2, False, [2, 4])):
                _, parts = printjob.iter_jobs(path, td, "image/urf", copies=copies, collate=collate)
                self.assertEqual([device.validate(p)[1]["sheets"] for p in parts], sheets)

    def test_cancel_between_parts(self):
        with tempfile.TemporaryDirectory() as td:
            printer = server.Printer("127.0.0.1", "test", 0, dry_run=td)
            self.addCleanup(shutil.rmtree, printer.spool, True)
            path = os.path.join(td, "doc.urf")
            with open(path, "wb") as f:
                f.write(self.urf(3))
            job = types.SimpleNamespace(id=1, cancel=False, impressions=0, document=path)
            _, parts = printjob.iter_jobs(path, td, "image/urf")

            def cancel_after_first():
                for part in parts:
                    yield part
                    job.cancel = True
            state, _ = printer._deliver(job, cancel_after_first())
            self.assertEqual((state, job.impressions), (server.CANCELED, 1))

    def wait(self, port, job_id):
        for _ in range(100):
            state = self.call(port, 0x0009, [(ipp.INTEGER, "job-id", [job_id])]).get("job-state")
            if state in (server.COMPLETED, server.ABORTED):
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
                self.assertEqual([device.validate(read(os.path.join(td, f)))[1]["pages"] for f in jobs], [1, 2])
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()

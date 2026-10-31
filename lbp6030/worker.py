"""One job in a process of its own: the document is rendered and encoded there and comes back as the job in pieces
(jobwriter.job_stream). The printer app gets all memory back when the job ends, and survives a crash in it.

Frames on the worker's stdout: kind (1 byte), length (4 bytes, big-endian), payload. C: the page count. P: a piece
of a job; E: the piece that ends one (both: 4-byte sheet count, then bytes). X: an error message. SIGUSR1 asks the
worker to end the job after the current page."""
import json
import os
import select
import signal
import struct
import subprocess
import sys
import tempfile

from . import jobwriter

PAGE_TIMEOUT = 600                        # seconds the worker may take for one page


def main(params):
    out = os.fdopen(os.dup(1), "wb")      # frames only; anything else printed goes to stderr (the log)
    os.dup2(2, 1)
    stop = []
    signal.signal(signal.SIGUSR1, lambda *_: stop.append(True))

    def frame(kind, payload):
        out.write(kind + struct.pack(">I", len(payload)) + payload)
        out.flush()
    from . import printjob
    try:
        with tempfile.TemporaryDirectory() as td:
            ranges = [tuple(r) for r in params.pop("page_ranges") or []] or None
            count, pieces = printjob.stream_job(params.pop("path"), td, page_ranges=ranges, stop=lambda: bool(stop),
                                                **params)
            frame(b"C", str(count).encode())
            for data, sheets, end in pieces:
                frame(b"E" if end else b"P", struct.pack(">I", sheets) + data)
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)   # a late stop must not end the process while it exits
    except BrokenPipeError:               # the printer app no longer listens: job canceled or app stopped
        return 0
    except Exception as e:  # noqa: BLE001
        try:
            frame(b"X", str(e).encode("utf-8", "replace")[:2000])
        except BrokenPipeError:
            pass
        return 1
    return 0


class Worker:
    """the printer app's side: starts the worker for one job; then .count and .pieces()"""

    def __init__(self, params, cmd=None):
        self.stopping = False
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")])))
        self.proc = subprocess.Popen(cmd or [sys.executable, "-m", "lbp6030.worker", json.dumps(params)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=env)
        try:
            kind, payload = self._frame()
            if kind != b"C":
                raise ValueError(payload.decode("utf-8", "replace") if kind == b"X" else self._died())
            self.count = int(payload)
        except BaseException:
            self.close()
            raise

    def _read(self, n):
        buf = bytearray()
        while len(buf) < n:
            if not select.select([self.proc.stdout], [], [], PAGE_TIMEOUT)[0]:
                raise RuntimeError(f"the worker process gave no answer for {PAGE_TIMEOUT} s")
            chunk = os.read(self.proc.stdout.fileno(), min(n - len(buf), 1 << 20))
            if not chunk:
                break
            buf += chunk
        return bytes(buf)

    def _frame(self):
        """(kind, payload), or (None, b"") at the end of the output"""
        head = self._read(5)
        if len(head) < 5:
            return None, b""
        payload = self._read(struct.unpack(">I", head[1:])[0])
        if len(payload) < struct.unpack(">I", head[1:])[0]:
            return None, b""              # cut off: the worker died while writing
        return head[:1], payload

    def _died(self):
        return f"the worker process stopped (exit code {self.proc.wait()})"

    def pieces(self):
        """(bytes, sheets) as the worker sends them. If it fails or dies while a job is open on the printer, that job
        is ended with a trailer that counts the pages so far, then the error is raised."""
        size = sheets = 0                 # of the job open on the printer
        while True:
            kind, payload = self._frame()
            if kind in (b"P", b"E"):
                n = struct.unpack(">I", payload[:4])[0]
                size, sheets = (size + len(payload) - 4, sheets + n) if kind == b"P" else (0, 0)
                yield payload[4:], n
                continue
            if size:
                yield jobwriter.trailer(sheets, size), 0
            if kind == b"X":
                raise ValueError(payload.decode("utf-8", "replace"))
            if size or (self.proc.wait() and not self.stopping):
                raise RuntimeError(self._died())
            return

    def stop(self):
        """end the job after the current page"""
        self.stopping = True
        try:
            self.proc.send_signal(signal.SIGUSR1)
        except (ProcessLookupError, OSError):
            pass

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc.stdout.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))

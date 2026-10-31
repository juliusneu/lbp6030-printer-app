"""One job in a process of its own: the document is rendered and encoded there and comes back as the job in pieces
(jobwriter.job_stream). The printer app gets all memory back when the job ends, and survives a crash in it.

Frames on the worker's stdout: kind (1 byte), length (4 bytes, big-endian), payload. C: the page count. P: a piece
of a job; E: the piece that ends one (both: 4-byte sheet count, then bytes). X: an error message. SIGUSR1 asks the
worker to end the job after the current page; SIGTERM ends it at once."""
import contextlib
import json
import os
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile

from . import jobwriter

PAGE_TIMEOUT = 600                        # seconds the worker may take for one page
MAX_FRAME = 64 << 20                      # a page of the largest paper, compressed, is far smaller


def main(params):
    out = os.fdopen(os.dup(1), "wb")      # frames only; anything else printed goes to stderr (the log)
    os.dup2(2, 1)
    stop = []
    signal.signal(signal.SIGUSR1, lambda *_: stop.append(True))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))      # a renderer started by subprocess.run is killed

    def frame(kind, payload, head=b""):           # head: the start of the payload
        out.write(kind + struct.pack(">I", len(head) + len(payload)) + head)
        out.write(payload)
        out.flush()
    from . import printjob
    given = params.pop("tmpdir", None)
    try:
        with contextlib.nullcontext(given) if given else tempfile.TemporaryDirectory(prefix="lbp6030-job-") as tmpdir:
            ranges = [tuple(r) for r in params.pop("page_ranges") or []] or None
            count, pieces = printjob.stream_job(params.pop("path"), tmpdir, page_ranges=ranges,
                                                stop=lambda: bool(stop), **params)
            frame(b"C", str(count).encode())
            for data, sheets, end in pieces:
                frame(b"E" if end else b"P", data, struct.pack(">I", sheets))
                del data                          # not kept while the next page is encoded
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
    """the printer app's side: starts the worker for one job; then .count and .pieces(). The worker's temporary
    files go to tmpdir, which close() removes."""

    def __init__(self, params, cmd=None, tmpdir=None):
        self.stopping, self.tmpdir = False, tmpdir
        if tmpdir:
            params = dict(params, tmpdir=tmpdir)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [root, os.environ.get("PYTHONPATH")])))
        self.proc = subprocess.Popen(cmd or [sys.executable, "-m", "lbp6030.worker", json.dumps(params)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=env,
                                     start_new_session=True)   # a process group: close() also ends a renderer
        try:
            kind, payload = self._frame()
            if kind != b"C":
                raise ValueError(payload.decode("utf-8", "replace") if kind == b"X" else
                                 f"the worker process stopped (exit code {self._end()})")
            self.count = int(payload)
        except BaseException:
            self.close()
            raise

    def _read(self, n):
        """n bytes, fewer at the end of the output; read into one buffer of that size (pieces are large, and each
        copy of one is memory the allocator keeps)"""
        buf, got = bytearray(n), 0
        while got < n:
            if not select.select([self.proc.stdout], [], [], PAGE_TIMEOUT)[0]:
                raise TimeoutError(f"the worker process gave no answer for {PAGE_TIMEOUT} s")
            k = os.readv(self.proc.stdout.fileno(), [memoryview(buf)[got:]])
            if not k:
                return buf[:got]
            got += k
        return buf

    def _frame(self):
        """(kind, payload), or (None, b"") at the end of the output"""
        head = self._read(5)
        if len(head) < 5:
            return None, b""
        n = struct.unpack(">I", head[1:])[0]
        if n > MAX_FRAME:
            return b"!", b""              # not a piece the worker writes: treated as unexpected output
        payload = self._read(n)
        if len(payload) < n:
            return None, b""              # cut off: the worker died while writing
        return head[:1], payload

    def _end(self):
        """the exit code, once the output has ended"""
        try:
            return self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.close()
            return self.proc.returncode

    def pieces(self, cancelled=lambda: False):
        """(bytes-like, sheets) as the worker sends them. Once cancelled() is true, nothing more is forwarded.
        Whenever forwarding ends while a job is open on the printer (cancel, an error, a dead or hung worker), that
        job is ended with a trailer that counts the pages so far; then the error, if any, is raised."""
        size = sheets = 0                 # of the job open on the printer
        error, done = None, False
        while True:
            try:
                kind, payload = self._frame()
            except TimeoutError as e:
                error = e
                break
            if kind in (b"P", b"E"):
                if cancelled():
                    break
                n = struct.unpack(">I", payload[:4])[0]
                size, sheets = (size + len(payload) - 4, sheets + n) if kind == b"P" else (0, 0)
                yield memoryview(payload)[4:], n
                continue
            if kind == b"X":
                error = ValueError(payload.decode("utf-8", "replace"))
            elif kind is not None:
                error = RuntimeError("unexpected output from the worker process")
            done = kind is None
            break
        if done:
            code = self._end()
            if size or (code and not self.stopping):
                error = RuntimeError(f"the worker process stopped (exit code {code})")
        else:
            self.close()                  # canceled, failed or hung: the rest of its output is not wanted
        if size:
            yield jobwriter.trailer(sheets, size), 0
        if error is not None:
            raise error

    def stop(self):
        """end the job after the current page"""
        self.stopping = True
        try:
            self.proc.send_signal(signal.SIGUSR1)
        except (ProcessLookupError, OSError):
            pass

    def _signal_group(self, sig):
        try:
            os.killpg(self.proc.pid, sig)                # the worker and a renderer it started
        except (ProcessLookupError, PermissionError):
            pass

    def close(self):
        if self.proc.poll() is None:
            self._signal_group(signal.SIGTERM)
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self._signal_group(signal.SIGKILL)
                self.proc.wait()
        elif self.proc.returncode:
            self._signal_group(signal.SIGKILL)           # a renderer left behind by a worker that crashed
        self.proc.stdout.close()
        if self.tmpdir:
            shutil.rmtree(self.tmpdir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))

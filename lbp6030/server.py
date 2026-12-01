"""AirPrint / IPP Everywhere printer: a small IPP server with the operations iOS and macOS use, advertised with
Bonjour. Jobs run one at a time: a worker process (worker.py) converts each one, and its pages go to the printer
(device.py) as they are ready."""
import html
import io
import ipaddress
import os
import queue
import re
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from email.utils import formatdate, parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import device, ipp, jobwriter, media, render, worker

FORMATS = ["application/octet-stream", "image/jpeg", "image/pwg-raster", "image/urf"]
PDF_VERSIONS = ["adobe-1.3", "adobe-1.4", "adobe-1.5", "adobe-1.6", "adobe-1.7", "iso-32000-1_2008"]
MAKE_AND_MODEL = "Canon LBP6030w (open printer app)"
URF = "V1.4,W8,RS600,CP1,PQ3-4-5,MT1-2-3-4-5-6"
MARGIN = 500                              # 5 mm, in 1/100 mm
MAX_COPIES, MAX_SHEETS = 99, 100
MAX_REQUEST = 1 << 30                     # request bodies and decompressed documents
MAX_ATTRIBUTES = 1 << 20                  # the IPP attributes before the document
MAX_CLIENTS = 32                          # connections served at a time
PRINTER_WAIT = 3600                       # a job waits this long for a printer that is switched off or asleep
STOPPED_AFTER = 120                       # a job whose printer had an error, then sat still this long, has ended
LOG_MAX = 1 << 20                         # the log file is rotated at 1 MB; the previous one is kept as *.1.log
SHARED = ipaddress.ip_network("100.64.0.0/10")   # shared address space (RFC 6598), not routed on the internet
JOB_TIMEOUT = 60                          # multiple-operation-time-out: a created job must get its document by then
COMPRESSIONS = ("none", "gzip", "deflate")
OPERATIONS = {0x0002: "Print-Job", 0x0004: "Validate-Job", 0x0005: "Create-Job", 0x0006: "Send-Document",
              0x0008: "Cancel-Job", 0x0009: "Get-Job-Attributes", 0x000A: "Get-Jobs",
              0x000B: "Get-Printer-Attributes", 0x0039: "Cancel-My-Jobs", 0x003B: "Close-Job",
              0x003C: "Identify-Printer"}
PENDING, PROCESSING, CANCELED, ABORTED, COMPLETED = 3, 5, 7, 8, 9
JOB_STATES = {PENDING: "pending", PROCESSING: "processing", CANCELED: "canceled", ABORTED: "aborted",
              COMPLETED: "completed"}
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
ICONS = {"icon-sm.png": "icon-48.png", "icon.png": "icon-128.png", "icon-lg.png": "icon-512.png"}   # from icon.svg
# the 120x235 mm "yougata-naga3" envelope has the same size as "chou3"; offering both confuses clients
MEDIA = [m for m in jobwriter.PAPER if m != "om_yougata-naga3_120x235mm"]


def ipp_time(t):
    """RFC 2579 dateTime in UTC"""
    g = time.gmtime(t)
    return struct.pack(">HBBBBBBcBB", g.tm_year, g.tm_mon, g.tm_mday, g.tm_hour, g.tm_min, g.tm_sec, 0, b"+", 0, 0)


def bonjour_host():
    """the name Bonjour clients resolve (<LocalHostName>.local), not the system hostname, which some network
    software changes"""
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        name = ""
    return (name or socket.gethostname().split(".")[0]) + ".local"


def local_client(client, server):
    """clients on this computer or the local network: loopback, link-local, private and unique-local addresses, the
    shared 100.64/10 range, and global IPv6 addresses in the /64 of the address they connected to"""
    def plain(text):
        ip = ipaddress.ip_address(text.split("%")[0])
        return (ip.ipv4_mapped or ip) if ip.version == 6 else ip
    ip, own = plain(client), plain(server)
    if ip.is_loopback or ip.is_link_local or ip.is_private or (ip.version == 4 and ip in SHARED):
        return True
    return ip.version == own.version == 6 and \
        ipaddress.ip_network(f"{ip}/64", strict=False) == ipaddress.ip_network(f"{own}/64", strict=False)


def wanted(req, default):
    """requested-attributes as a set, or the default"""
    return set(req.values("requested-attributes")) or default


def keep_awake():
    """macOS: no idle sleep while a job prints or waits for the printer, as cupsd does; None elsewhere"""
    if not shutil.which("caffeinate"):
        return None
    return subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])


def inflate(src, dst, compression):
    """gzip or deflate stream -> file, refusing more than MAX_REQUEST bytes"""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS if compression == "gzip" else -zlib.MAX_WBITS)
    total = 0
    while not d.eof:
        chunk = d.unconsumed_tail or src.read(1 << 16)
        if not chunk:
            raise ValueError("truncated")
        out = d.decompress(chunk, 1 << 20)
        total += len(out)
        if total > MAX_REQUEST:
            raise ValueError("larger than 1 GB")
        dst.write(out)


_log = {"path": None, "out": sys.stderr, "capture": False}
_log_lock = threading.Lock()


def log_to(path, capture=True):
    """log to a file, rotated at LOG_MAX; capture: stdout and stderr (tracebacks too) go there as well"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    _log.update(path=path, capture=capture)
    _open_log()


def _open_log():
    os.makedirs(os.path.dirname(os.path.abspath(_log["path"])), exist_ok=True)
    f = open(_log["path"], "a", encoding="utf-8")
    if _log["capture"]:
        os.dup2(f.fileno(), 1)
        os.dup2(f.fileno(), 2)
        f.close()
        f = sys.stderr
    elif _log["out"] is not sys.stderr:
        _log["out"].close()
    _log["out"] = f


def _check_log():
    """rotate the log file at LOG_MAX; reopen it if it was deleted or replaced"""
    st = os.fstat(_log["out"].fileno())
    try:
        cur = os.stat(_log["path"])
        same = (cur.st_dev, cur.st_ino) == (st.st_dev, st.st_ino)
    except FileNotFoundError:
        same = False
    if same and st.st_size < LOG_MAX:
        return
    if same:
        root, ext = os.path.splitext(_log["path"])
        os.replace(_log["path"], f"{root}.1{ext}")
    _open_log()


def log(msg):
    """never raises: a full disk or a deleted log must not stop printing"""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    with _log_lock:
        try:
            if _log["path"]:
                _check_log()
        except (OSError, ValueError):
            pass
        try:
            print(line, file=_log["out"], flush=True)
        except (OSError, ValueError):
            pass


# what to do about a printer problem; shown while a job prints (toner low: once, whenever it appears)
NOTICES = {"media-empty-error": "Out of paper. Load paper and press the Paper key.",
           "media-jam-error": "Paper jam. Open the printer and remove the paper.",
           "door-open-error": "The cover is open. Close it to continue.",
           "toner-empty-error": "The toner is empty. Replace the cartridge.",
           "toner-low-warning": "The toner is low.",
           "other-error": "The printer needs attention."}


def remaining_pages(job, printed):
    """the pages of a one-copy job after its first `printed` sheets, as "5–9, 12" (None when unknown)"""
    if job.sheets is None or int(job.value("copies", 1)) != 1:
        return None
    ranges = job.attrs.get("page-ranges", (0, []))[1]
    pages = [p for lo, hi in ranges for p in range(lo, hi + 1)][:job.sheets] if ranges else range(1, job.sheets + 1)
    spans = []
    for p in pages[printed:]:
        if spans and p == spans[-1][1] + 1:
            spans[-1][1] = p
        else:
            spans.append([p, p])
    return ", ".join(f"{a}–{b}" if b > a else str(a) for a, b in spans) or None


def notify(title, message):
    """a desktop notification (macOS: osascript, Linux: notify-send) where available; the text is passed as
    arguments, never as script. Never raises."""
    title, message = title.replace("\0", ""), message.replace("\0", "")     # job names come from clients
    if shutil.which("osascript"):
        cmd = ["osascript", "-e", "on run argv", "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
               "-e", "end run", "--", title, message]
    elif shutil.which("notify-send"):
        cmd = ["notify-send", "--", title, message]
    else:
        return
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, ValueError):
        pass


def media_size(name):
    """PWG media name -> (width, height) in 1/100 mm"""
    w, h, unit = re.search(r"_([\d.]+)x([\d.]+)(mm|in)$", name).groups()
    f = 100 if unit == "mm" else 2540
    return int(float(w) * f), int(float(h) * f)


def media_col(name, source=None, mtype=None):
    w, h = media_size(name)
    col = {"media-size": (ipp.BEGIN_COLLECTION, [{"x-dimension": (ipp.INTEGER, [w]),
                                                  "y-dimension": (ipp.INTEGER, [h])}])}
    for side in ("bottom", "left", "right", "top"):
        col[f"media-{side}-margin"] = (ipp.INTEGER, [MARGIN])
    if source:
        col["media-source"] = (ipp.KEYWORD, [source])
    if mtype:
        col["media-type"] = (ipp.KEYWORD, [mtype])
    return col


def paper_for_size(x, y):
    for name in MEDIA:
        w, h = media_size(name)
        if (abs(w - x) < 150 and abs(h - y) < 150) or (abs(w - y) < 150 and abs(h - x) < 150):
            return name
    return None


class Job:
    def __init__(self, job_id, request):
        self.id = job_id
        self.name = jobwriter.short_name(str(request.get("job-name") or f"Job {job_id}"), 255)
        self.user = jobwriter.short_name(str(request.get("requesting-user-name") or "anonymous"), 255)
        self.attrs = request.group(ipp.JOB)
        self.format = request.get("document-format", "application/octet-stream")
        self.state, self.reasons, self.message = PENDING, ["job-incoming"], ""
        self.created, self.processing, self.completed = time.time(), None, None
        self.uuid = uuid.uuid4()
        self.sheets = None                        # expected, where the page count is known before printing
        self.impressions, self.printed, self.counter_start = 0, None, None   # sent; printed per the page counter
        self.trouble, self.active = set(), None   # printer errors seen during the job; last sign of progress
        self.document, self.queued, self.cancel = None, False, threading.Event()
        self.worker = None                        # the worker process while the job is converted and sent
        self.sending = False

    def value(self, name, default=None):
        tag_values = self.attrs.get(name)
        return tag_values[1][0] if tag_values and tag_values[1] else default


class Printer:
    def __init__(self, host, name="LBP6030w", port=8631, dry_run=None, spool=None, notify=False):
        self.host, self.name, self.port, self.dry_run, self.notify = host, name, port, dry_run, notify
        self.noticed = set()                      # printer problems already notified, until they clear
        self.spool = spool or tempfile.mkdtemp(prefix="lbp6030-")
        self.local = local = bonjour_host()
        # stable across restarts and network changes: clients keep the UUID in their queue's address
        self.uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"lbp6030-printer-app:{local}:{name}"))
        # links clients open themselves (web page, icons): by Bonjour name, since the address a client connected to
        # may be an IPv6 link-local one it cannot use in a link
        self.web = f"http://{local}:{port}"
        # PDF where the Quartz renderer exists (macOS): clients then send the document itself instead of pixels
        self.formats = FORMATS + (["application/pdf"] if render.quartz_binary() else [])
        self.started = self.state_time = time.time()
        self.jobs, self.next_id, self.lock = {}, 1, threading.Lock()
        self.queue = queue.Queue()
        self.status = {"reachable": True, "reasons": [], "toner_level": None, "toner_name": None}
        self.current = None
        threading.Thread(target=self._worker, daemon=True).start()
        threading.Thread(target=self._poll_status, daemon=True).start()

    # --- IPP ------------------------------------------------------------------------------------------------------

    def handle(self, body, host):
        """one IPP request (bytes or a binary file) -> response bytes; a document after the attributes is copied
        from the file to the spool, never loaded into memory"""
        if isinstance(body, (bytes, bytearray)):
            body = io.BytesIO(body)
        try:
            req = ipp.Request(body.read(MAX_ATTRIBUTES))
        except ValueError as e:
            log(f"bad IPP request: {e}")
            return ipp.response(0, ipp.BAD_REQUEST, [], message=str(e))
        req.data_size = body.seek(0, io.SEEK_END) - req.offset
        body.seek(req.offset)
        req.document = body
        reply = lambda status, groups=(), message=None: ipp.response(  # noqa: E731
            req.request_id, status, groups, version=req.version if req.version[0] in (1, 2) else (2, 0),
            message=message)
        if req.version[0] not in (1, 2):
            return reply(ipp.VERSION_NOT_SUPPORTED)
        op_attrs = req.groups[0][1] if req.groups and req.groups[0][0] == ipp.OPERATION else {}
        names = list(op_attrs)
        if (req.request_id == 0 or names[:2] != ["attributes-charset", "attributes-natural-language"]
                or not ({"printer-uri", "job-uri"} & set(names))):
            return reply(ipp.BAD_REQUEST, message="Missing required attributes.")
        op = OPERATIONS.get(req.operation)
        if op not in ("Get-Printer-Attributes", "Get-Job-Attributes", "Get-Jobs"):
            log(f"{op or hex(req.operation)} from {req.get('requesting-user-name', '?')}")
        try:
            return self._operation(req, op, host or f"localhost:{self.port}", reply)
        except Exception as e:  # noqa: BLE001
            log(f"{op}: {e!r}")
            return reply(ipp.INTERNAL_ERROR, message=f"Internal error: {e}")

    def _operation(self, req, op, uri_host, reply):
        if op == "Get-Printer-Attributes":
            names = wanted(req, {"all"})
            attrs = [a for a in self.printer_attributes(uri_host)
                     if names & {"all", "printer-description", "job-template", a[1]}]
            return reply(ipp.OK, [(ipp.PRINTER, attrs)])
        if op in ("Validate-Job", "Create-Job", "Print-Job"):
            fmt = req.get("document-format")
            if fmt and fmt not in self.formats:
                return reply(ipp.FORMAT_NOT_SUPPORTED, [(ipp.UNSUPPORTED, [(ipp.MIME, "document-format", [fmt])])],
                             message="Unsupported document format.")
            copies = req.get("copies", 1, group=ipp.JOB)
            if not isinstance(copies, int) or not 1 <= copies <= MAX_COPIES:
                return reply(ipp.ATTRIBUTES_NOT_SUPPORTED,
                             [(ipp.UNSUPPORTED, [(ipp.INTEGER, "copies", [copies if isinstance(copies, int) else 0])])],
                             message=f"copies must be 1 to {MAX_COPIES}.")
            ranges = req.values("page-ranges")
            if any(not (isinstance(r, tuple) and 1 <= r[0] <= r[1]) for r in ranges):
                return reply(ipp.ATTRIBUTES_NOT_SUPPORTED,
                             [(ipp.UNSUPPORTED, [(ipp.RANGE, "page-ranges",
                                                  [r if isinstance(r, tuple) else (0, 0) for r in ranges])])],
                             message="Bad page-ranges.")
            bad = self._check_compression(req, reply)
            if bad:
                return bad
            if op == "Validate-Job":
                return reply(ipp.OK)
            job = self._new_job(req)
            if op == "Print-Job":
                error = self._add_document(job, req, last=True)
                if error:
                    return reply(ipp.COMPRESSION_ERROR, [(ipp.JOB, self.job_attributes(job, uri_host))],
                                 message=error)
            return reply(ipp.OK, [(ipp.JOB, self.job_attributes(job, uri_host))])
        if op in ("Send-Document", "Cancel-Job", "Get-Job-Attributes", "Close-Job"):
            job_id = req.get("job-id")
            if job_id is None and req.get("job-uri"):
                job_id = int(re.sub(r".*/", "", req.get("job-uri")) or 0)
            job = self.jobs.get(job_id)
            if job is None:
                return reply(ipp.NOT_FOUND, message="Job not found.")
            if op == "Send-Document":
                last = req.get("last-document")
                if not isinstance(last, bool):
                    return reply(ipp.BAD_REQUEST, message="Missing required last-document attribute.")
                fmt = req.get("document-format")
                if fmt and fmt not in self.formats:
                    return reply(ipp.FORMAT_NOT_SUPPORTED, [(ipp.UNSUPPORTED, [(ipp.MIME, "document-format", [fmt])])],
                                 message="Unsupported document format.")
                bad = self._check_compression(req, reply)
                if bad:
                    return bad
                if job.state != PENDING or job.queued or (job.document is not None and req.data_size):
                    return reply(ipp.NOT_POSSIBLE, message="Job is not accepting documents (one document per job).")
                if job.document is None and (req.data_size or last):
                    error = self._add_document(job, req, last)
                    if error:
                        return reply(ipp.COMPRESSION_ERROR,
                                     [(ipp.JOB, self.job_attributes(job, uri_host))], message=error)
                elif last:                       # an empty Send-Document that only closes the job
                    self._queue(job)
                return reply(ipp.OK, [(ipp.JOB, self.job_attributes(job, uri_host))])
            if op == "Cancel-Job":
                with self.lock:
                    if not self._cancel(job):
                        return reply(ipp.NOT_POSSIBLE, message="Job can no longer be canceled.")
                return reply(ipp.OK)
            if op == "Close-Job":                # like a last Send-Document without data (PWG 5100.11)
                if job.document is not None:
                    self._queue(job)
                return reply(ipp.OK)
            return reply(ipp.OK, [(ipp.JOB, self.job_attributes(job, uri_host, wanted(req, {"all"})))])
        if op == "Get-Jobs":
            which = req.get("which-jobs", "not-completed")
            if which not in ("completed", "not-completed", "all"):
                return reply(ipp.ATTRIBUTES_NOT_SUPPORTED, [(ipp.UNSUPPORTED, [(ipp.KEYWORD, "which-jobs", [which])])],
                             message="Unsupported which-jobs value.")
            user = jobwriter.short_name(str(req.get("requesting-user-name") or "anonymous"), 255)
            with self.lock:
                snapshot = list(self.jobs.values())
            ended = (CANCELED, ABORTED, COMPLETED)
            # not-completed jobs in the order they print, then completed ones most recent first (RFC 8011 4.2.6.1)
            jobs = sorted((j for j in snapshot if j.state not in ended), key=lambda j: j.id) + \
                sorted((j for j in snapshot if j.state in ended), key=lambda j: -(j.completed or 0))
            jobs = [j for j in jobs if (which == "all" or (which == "completed") == (j.state in ended))
                    and (not req.get("my-jobs") or j.user == user)]
            limit = req.get("limit")
            if isinstance(limit, int) and limit > 0:
                jobs = jobs[:limit]
            names = wanted(req, {"job-id", "job-uri"})
            return reply(ipp.OK, [(ipp.JOB, self.job_attributes(j, uri_host, names)) for j in jobs])
        if op == "Cancel-My-Jobs":
            user = jobwriter.short_name(str(req.get("requesting-user-name") or "anonymous"), 255)
            with self.lock:
                for j in list(self.jobs.values()):
                    if j.user == user:
                        self._cancel(j)
            return reply(ipp.OK)
        if op == "Identify-Printer":
            return reply(ipp.OK)
        return reply(ipp.OPERATION_NOT_SUPPORTED, message="Operation not supported.")

    def _new_job(self, req):
        with self.lock:
            job = Job(self.next_id, req)
            self.jobs[job.id] = job
            self.next_id += 1
            done = [k for k in sorted(self.jobs) if self.jobs[k].state in (CANCELED, ABORTED, COMPLETED)]
            for old in done[:max(0, len(self.jobs) - 50)]:         # keep the last 50 jobs
                self._remove_document(self.jobs.pop(old))
        return job

    def _check_compression(self, req, reply):
        compression = req.get("compression", "none")
        if compression in COMPRESSIONS:
            return None
        return reply(ipp.COMPRESSION_NOT_SUPPORTED, [(ipp.UNSUPPORTED, [(ipp.KEYWORD, "compression", [compression])])],
                     message="Unsupported compression.")

    def _cancel(self, job):
        """under the lock: False if the job has already ended. A job being printed stops before its next part;
        pages already sent still print."""
        if job.state == PENDING:
            self._finish(job, CANCELED, "job-canceled-by-user")
        elif job.state == PROCESSING:
            job.cancel.set()
            job.reasons = ["processing-to-stop-point"]
            w = job.worker
            if w:
                w.stop()
        else:
            return False
        return True

    def _finish(self, job, state, reason, message=""):
        job.state, job.reasons, job.message, job.completed = state, [reason], message, time.time()
        self._remove_document(job)

    def _add_document(self, job, req, last):
        """store the document; bad compressed data aborts the job and returns an error message"""
        compression = req.get("compression", "none")
        os.makedirs(self.spool, exist_ok=True)         # macOS may clean up old temporary folders
        path = os.path.join(self.spool, f"job-{job.id}.data")
        try:
            with open(path, "wb") as f:
                if compression in ("gzip", "deflate"):
                    inflate(req.document, f, compression)
                else:
                    shutil.copyfileobj(req.document, f, 1 << 16)
        except (zlib.error, ValueError) as e:
            os.remove(path)
            self._finish(job, ABORTED, "compression-error", f"Bad {compression} data: {e}")
            return f"Bad {compression} data."
        job.format = req.get("document-format", job.format)
        job.document = path
        if last:
            self._queue(job)
        return None

    def _queue(self, job):
        with self.lock:
            if job.queued or job.state != PENDING:
                return
            job.queued, job.reasons = True, ["job-queued"]
        self.queue.put(job)

    def printer_attributes(self, uri_host):
        st = self.status
        busy = self.current is not None
        reasons = st["reasons"] or ["none"]
        now = time.time()
        base = f"ipp://{uri_host}/ipp/print"
        a = [
            (ipp.URI, "printer-uri-supported", [base]),
            (ipp.KEYWORD, "uri-security-supported", ["none"]),
            (ipp.KEYWORD, "uri-authentication-supported", ["none"]),
            (ipp.NAME, "printer-name", [self.name]),
            (ipp.TEXT, "printer-info", [self.name]),
            (ipp.TEXT, "printer-location", [""]),
            (ipp.UNKNOWN, "printer-geo-location", [None]),
            (ipp.TEXT, "printer-organization", [""]),
            (ipp.TEXT, "printer-organizational-unit", [""]),
            (ipp.URI, "printer-supply-info-uri", [f"{self.web}/"]),
            (ipp.DATETIME, "printer-current-time", [ipp_time(now)]),
            (ipp.DATETIME, "printer-config-change-date-time", [ipp_time(self.started)]),
            (ipp.INTEGER, "printer-config-change-time", [1]),
            (ipp.DATETIME, "printer-state-change-date-time", [ipp_time(self.state_time)]),
            (ipp.INTEGER, "printer-state-change-time", [int(self.state_time - self.started) + 1]),
            (ipp.BOOLEAN, "preferred-attributes-supported", [False]),
            (ipp.KEYWORD, "printer-get-attributes-supported", ["document-format"]),
            (ipp.TEXT, "printer-make-and-model", [MAKE_AND_MODEL]),
            (ipp.TEXT, "printer-device-id", ["MFG:Canon;MDL:LBP6030w;CMD:PWG,URF;"]),
            (ipp.URI, "printer-uuid", [f"urn:uuid:{self.uuid}"]),
            (ipp.URI, "printer-more-info", [f"{self.web}/"]),
            (ipp.URI, "printer-icons", [f"{self.web}/{n}" for n in ICONS]),
            (ipp.ENUM, "printer-state", [4 if busy else 3]),
            (ipp.KEYWORD, "printer-state-reasons", reasons),
            (ipp.TEXT, "printer-state-message", [self.state_message()]),
            (ipp.BOOLEAN, "printer-is-accepting-jobs", [True]),
            (ipp.INTEGER, "queued-job-count", [self.queue.qsize() + (1 if busy else 0)]),
            (ipp.INTEGER, "printer-up-time", [int(now - self.started) + 1]),
            (ipp.ENUM, "operations-supported", sorted(OPERATIONS)),
            (ipp.CHARSET, "charset-configured", ["utf-8"]),
            (ipp.CHARSET, "charset-supported", ["us-ascii", "utf-8"]),
            (ipp.LANGUAGE, "natural-language-configured", ["en"]),
            (ipp.LANGUAGE, "generated-natural-language-supported", ["en"]),
            (ipp.KEYWORD, "ipp-versions-supported", ["1.1", "2.0"]),
            (ipp.KEYWORD, "ipp-features-supported", ["ipp-everywhere"]),
            (ipp.KEYWORD, "compression-supported", ["deflate", "gzip", "none"]),
            (ipp.MIME, "document-format-default", ["application/octet-stream"]),
            (ipp.MIME, "document-format-supported", self.formats),
            (ipp.KEYWORD, "pdl-override-supported", ["attempted"]),
            (ipp.BOOLEAN, "multiple-document-jobs-supported", [False]),
            (ipp.INTEGER, "multiple-operation-time-out", [60]),
            (ipp.KEYWORD, "multiple-operation-time-out-action", ["abort-job"]),
            (ipp.KEYWORD, "which-jobs-supported", ["completed", "not-completed", "all"]),
            (ipp.BOOLEAN, "job-ids-supported", [True]),
            (ipp.KEYWORD, "job-creation-attributes-supported",
             ["copies", "media", "media-col", "media-type", "multiple-document-handling", "print-quality",
              "print-scaling", "sides", "print-color-mode", "printer-resolution", "orientation-requested",
              "page-ranges"]),
            (ipp.KEYWORD, "media-supported", MEDIA),
            (ipp.KEYWORD, "media-default", ["iso_a4_210x297mm"]),
            (ipp.KEYWORD, "media-ready", ["iso_a4_210x297mm"]),
            (ipp.BEGIN_COLLECTION, "media-size-supported",
             [{"x-dimension": (ipp.INTEGER, [w]), "y-dimension": (ipp.INTEGER, [h])}
              for w, h in map(media_size, MEDIA)]),
            (ipp.BEGIN_COLLECTION, "media-col-database", [media_col(m) for m in MEDIA]),
            (ipp.BEGIN_COLLECTION, "media-col-default", [media_col("iso_a4_210x297mm", "main", "stationery")]),
            (ipp.BEGIN_COLLECTION, "media-col-ready", [media_col("iso_a4_210x297mm", "main", "stationery")]),
            (ipp.KEYWORD, "media-col-supported", ["media-bottom-margin", "media-left-margin", "media-right-margin",
                                                  "media-size", "media-source", "media-top-margin", "media-type"]),
            (ipp.KEYWORD, "media-source-supported", ["auto", "main"]),
            (ipp.KEYWORD, "media-type-supported", list(jobwriter.MEDIA_TYPES) + ["envelope"]),
            (ipp.KEYWORD, "media-type-default", ["stationery"]),
        ] + [(ipp.INTEGER, f"media-{side}-margin-supported", [MARGIN]) for side in ("bottom", "left", "right", "top")]
        if "application/pdf" in self.formats:
            a += [(ipp.KEYWORD, "pdf-versions-supported", PDF_VERSIONS),
                  (ipp.INTEGER, "document-password-supported", [0])]
        a.append((ipp.BOOLEAN, "page-ranges-supported", [True]))
        a += [
            (ipp.INTEGER, "copies-default", [1]),
            (ipp.RANGE, "copies-supported", [(1, 99)]),
            (ipp.ENUM, "finishings-default", [3]),
            (ipp.ENUM, "finishings-supported", [3]),
            (ipp.ENUM, "orientation-requested-default", [3]),
            (ipp.ENUM, "orientation-requested-supported", [3]),
            (ipp.KEYWORD, "output-bin-default", ["face-down"]),
            (ipp.KEYWORD, "output-bin-supported", ["face-down"]),
            (ipp.BOOLEAN, "color-supported", [False]),
            (ipp.KEYWORD, "print-color-mode-default", ["monochrome"]),
            (ipp.KEYWORD, "print-color-mode-supported", ["monochrome"]),
            (ipp.ENUM, "print-quality-default", [4]),
            (ipp.ENUM, "print-quality-supported", [3, 4, 5]),
            (ipp.KEYWORD, "print-content-optimize-default", ["auto"]),
            (ipp.KEYWORD, "print-content-optimize-supported", ["auto"]),
            (ipp.KEYWORD, "print-rendering-intent-default", ["auto"]),
            (ipp.KEYWORD, "print-rendering-intent-supported", ["auto"]),
            (ipp.KEYWORD, "print-scaling-default", ["auto"]),
            (ipp.KEYWORD, "print-scaling-supported", ["auto", "auto-fit", "fit", "none"]),
            (ipp.KEYWORD, "sides-default", ["one-sided"]),
            (ipp.KEYWORD, "sides-supported", ["one-sided"]),
            (ipp.KEYWORD, "multiple-document-handling-supported",
             ["separate-documents-uncollated-copies", "separate-documents-collated-copies"]),
            (ipp.RESOLUTION, "printer-resolution-default", [(600, 600, 3)]),
            (ipp.RESOLUTION, "printer-resolution-supported", [(600, 600, 3)]),
            (ipp.RESOLUTION, "pwg-raster-document-resolution-supported", [(600, 600, 3)]),
            (ipp.KEYWORD, "pwg-raster-document-type-supported", ["sgray_8"]),
            (ipp.KEYWORD, "pwg-raster-document-sheet-back", ["normal"]),
            (ipp.KEYWORD, "urf-supported", URF.split(",")),
            (ipp.INTEGER, "pages-per-minute", [18]),
            (ipp.KEYWORD, "identify-actions-default", ["display"]),
            (ipp.KEYWORD, "identify-actions-supported", ["display"]),
        ]
        level = -2 if st.get("toner_level") is None else max(0, min(100, st["toner_level"]))   # -2: unknown
        a += [
            (ipp.KEYWORD, "marker-types", ["toner"]),
            (ipp.NAME, "marker-names", [st.get("toner_name") or "Black Toner"]),
            (ipp.NAME, "marker-colors", ["#000000"]),
            (ipp.INTEGER, "marker-levels", [level]),
            (ipp.INTEGER, "marker-low-levels", [5]),
            (ipp.INTEGER, "marker-high-levels", [100]),
            (ipp.OCTETS, "printer-supply", [f"index=1;class=supplyThatIsConsumed;type=toner;unit=percent;"
                                             f"maxcapacity=100;level={level};colorantname=black;".encode()]),
            (ipp.TEXT, "printer-supply-description", [st.get("toner_name") or "Black Toner"]),
        ]
        return a

    def job_attributes(self, job, uri_host, names=None):
        """names: the requested attributes (or "all", "job-description", "job-template"); None: the short set that
        job-creation responses carry"""
        a = [
            (ipp.INTEGER, "job-id", [job.id]),
            (ipp.URI, "job-uri", [f"ipp://{uri_host}/ipp/print/{job.id}"]),
            (ipp.ENUM, "job-state", [job.state]),
            (ipp.KEYWORD, "job-state-reasons", job.reasons or ["none"]),
        ]
        if job.message:
            a.append((ipp.TEXT, "job-state-message", [job.message]))
        if names is None:
            return a
        start = self.started
        a += [
            (ipp.NAME, "job-name", [job.name]),
            (ipp.NAME, "job-originating-user-name", [job.user]),
            (ipp.URI, "job-printer-uri", [f"ipp://{uri_host}/ipp/print"]),
            (ipp.INTEGER, "job-printer-up-time", [int(time.time() - start) + 1]),
            (ipp.URI, "job-uuid", [f"urn:uuid:{job.uuid}"]),
            (ipp.INTEGER, "time-at-creation", [int(job.created - start) + 1]),
        ]
        total = job.sheets if job.sheets is not None else (job.impressions if job.state == COMPLETED else None)
        done = job.printed if job.printed is not None else (job.impressions if job.state == COMPLETED else 0)
        for name in ("job-impressions", "job-media-sheets"):         # one-sided: one impression per sheet
            a.append((ipp.INTEGER, name, [total]) if total is not None else (ipp.NO_VALUE, name, [None]))
        a += [(ipp.INTEGER, "job-impressions-completed", [done]), (ipp.INTEGER, "job-media-sheets-completed", [done])]
        for name, t in (("creation", job.created), ("processing", job.processing), ("completed", job.completed)):
            if name != "creation":
                a.append((ipp.INTEGER, f"time-at-{name}", [int(t - start) + 1]) if t else
                         (ipp.NO_VALUE, f"time-at-{name}", [None]))
            a.append((ipp.DATETIME, f"date-time-at-{name}", [ipp_time(t)]) if t else
                     (ipp.NO_VALUE, f"date-time-at-{name}", [None]))
        if {"all", "job-description"} & names:
            return a
        return [x for x in a if x[1] in names]

    def state_message(self):
        job, reasons = self.current, ", ".join(REASONS.get(r, r) for r in self.status["reasons"])
        if job is None:
            return (reasons or "Idle") + "."
        progress = f" ({job.printed or 0} of {job.sheets} pages)" if job.sheets else ""
        return f"Printing{progress}" + (f"; {reasons}" if reasons else "") + "."

    def allowed_host(self, host):
        """Host header check against DNS rebinding: an address, localhost or one of this computer's names"""
        if not host:
            return True
        if host.startswith("["):
            name = host[1:].split("]")[0]
        else:
            name = host if host.count(":") > 1 else host.split(":")[0]
        name = name.rstrip(".").lower()
        try:
            ipaddress.ip_address(name.split("%")[0])
            return True
        except ValueError:
            pass
        names = {"localhost", self.local.lower(), socket.gethostname().lower()}
        return name in names | {n.split(".")[0] for n in names} | {n.split(".")[0] + ".local" for n in names}

    # --- jobs and printer status ----------------------------------------------------------------------------------

    def _worker(self):
        while True:
            job = self.queue.get()
            try:
                self._run(job)
            except Exception as e:  # noqa: BLE001  (the job thread must outlive anything one job does)
                log(f"job {job.id}: {e!r}")
                with self.lock:
                    if job.state not in (CANCELED, ABORTED, COMPLETED):
                        job.state, job.reasons, job.message = ABORTED, ["aborted-by-system"], f"Error: {e}"
                        job.completed = time.time()
                    self.current = None
                try:
                    self._remove_document(job)
                except OSError:
                    pass

    def _run(self, job):
        with self.lock:
            start = job.state == PENDING
            if start:
                job.state, job.reasons, job.processing = PROCESSING, ["job-printing"], time.time()
                self.current, self.state_time = job, time.time()
        if not start:
            self._remove_document(job)
            return
        awake = None if self.dry_run else keep_awake()
        try:
            state, message = self._print(job)
        except Exception as e:  # noqa: BLE001
            state, message = ABORTED, f"Error: {e}"
        finally:
            if awake:
                awake.terminate()
                awake.wait()
        if state == COMPLETED and job.cancel.is_set():     # canceled once nothing was left to stop
            state, message = CANCELED, "Canceled; the sheets already sent were printed."
        reason = {COMPLETED: "job-completed-successfully", CANCELED: "job-canceled-by-user"}.get(
            state, "aborted-by-system")
        with self.lock:
            job.state, job.reasons, job.message, job.completed = state, [reason], message, time.time()
            self.current, self.state_time = None, time.time()
        log(f"job {job.id} '{job.name}': {JOB_STATES[job.state]} {job.message}")
        if self.notify and state == ABORTED:
            notify(self.name, f"Could not print \u201c{job.name[:80]}\u201d. {message[:200]}")
        self._remove_document(job)

    @staticmethod
    def _remove_document(job):
        if job.document and os.path.exists(job.document):
            os.remove(job.document)

    def _print(self, job):
        col = job.value("media-col") or {}
        size = col.get("media-size", (None, [{}]))[1][0] if col else {}
        paper = None
        if size:
            paper = paper_for_size(size.get("x-dimension", (0, [0]))[1][0], size.get("y-dimension", (0, [0]))[1][0])
        paper = paper or media.paper_from_ipp(job.value("media"))
        mtype = media.media_type_from_ipp((col.get("media-type", (0, [None]))[1][0] if col else None)
                                          or job.value("media-type"))
        copies = min(MAX_COPIES, max(1, int(job.value("copies", 1))))
        collate = job.value("multiple-document-handling", "") != "separate-documents-uncollated-copies"
        toner_save = job.value("print-quality") == 3
        fit = job.value("print-scaling", "auto") != "none"
        log(f"job {job.id}: {job.format} on {paper} ({mtype}), copies {copies}{'' if collate else ' uncollated'}")
        ranges = [list(r) for r in job.attrs.get("page-ranges", (0, []))[1]] or None
        params = dict(path=job.document, content_type=job.format, media=paper, media_type=mtype, copies=copies,
                      collate=collate, toner_save=toner_save, job_name=job.name, user=job.user, fit=fit,
                      max_sheets=MAX_SHEETS, page_ranges=ranges)
        os.makedirs(self.spool, exist_ok=True)
        with worker.Worker(params, tmpdir=tempfile.mkdtemp(prefix=f"job-{job.id}-", dir=self.spool)) as w:
            job.worker = w
            if job.cancel.is_set():           # canceled while the worker started
                w.stop()
            job.sheets = w.count * copies
            try:
                return self._deliver(job, w.pieces(job.cancel.is_set))
            finally:
                job.worker = None

    def _deliver(self, job, pieces):
        """sends the job, then waits for the page counter. A job that ends early still waits for the sheets it
        sent, so that the next job counts its sheets from after them."""
        try:
            state, message = self._send(job, pieces)
        except Exception:
            self._count_printed(job, early=True)
            raise
        if self.dry_run:
            return state, message
        if state != COMPLETED or job.cancel.is_set():
            self._count_printed(job, early=True)
            return state, message
        if job.counter_start is None:
            return COMPLETED, "Sent; the printer reports no page counter, so printing is not confirmed."
        if self._count_printed(job):
            return COMPLETED, ""
        return ABORTED, self._unprinted(job)

    def _count_printed(self, job, early=False):
        """True once the page counter shows the sheets sent; waits up to 30 minutes, after an early end only about
        as long as those sheets take to print"""
        if self.dry_run or not job.impressions or job.counter_start is None:
            return False
        job.active = time.time()
        return device.wait_printed(self.host, job.counter_start, job.impressions, self._set_status,
                                   timeout=60 + 10 * job.impressions if early else 1800,
                                   give_up=lambda st: self._stopped(job, st))

    def _send(self, job, pieces):
        """forwards the job to the printer (or the dry-run file) piece by piece, as the worker produces them:
        the first page prints while the next is encoded"""
        if self.dry_run:
            os.makedirs(self.dry_run, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            with open(os.path.join(self.dry_run, f"{stamp}-job{job.id}.job"), "wb") as f:
                for data, sheets in pieces:
                    f.write(data)
                    job.impressions += sheets
            shutil.copy(job.document, os.path.join(self.dry_run, f"{stamp}-job{job.id}.input"))
            return COMPLETED, f"Dry run: {job.impressions} sheet(s) written, nothing printed."
        st = self._wait_for_printer(job)
        if job.cancel.is_set():
            return CANCELED, f"Canceled after {job.impressions} sheet(s) were sent."
        if not st["reachable"]:
            return ABORTED, f"Printer {self.host} did not answer for {PRINTER_WAIT // 60} minutes."
        job.counter_start = st["pages"]
        waiting = []                          # sheets of the pieces handed to device.send, not yet sent

        def data():
            for d, sheets in pieces:
                waiting.append(sheets)
                yield d

        def sent():
            job.impressions += waiting.pop(0)
        job.sending = True
        try:
            device.send(data(), self.host, report=self._set_status, cancelled=job.cancel.is_set, sent=sent)
        finally:
            job.sending = False
        if job.cancel.is_set():
            return CANCELED, f"Canceled after {job.impressions} sheet(s) were sent."
        return COMPLETED, ""

    def shutdown(self, grace=15):
        """the printer app is stopping: a job being sent ends after its current page, with a trailer, so the printer
        is not left with an unfinished job (launchd waits 20 s before it kills the app)"""
        job = self.current
        if job is None:
            return
        job.cancel.set()
        w = job.worker
        if w:
            w.stop()
        end = time.time() + grace
        while job.sending and time.time() < end:
            time.sleep(0.1)
        if w:
            w.close()                         # its own process group: it would outlive the printer app

    def _wait_for_printer(self, job):
        """printer status once it answers: a printer that is switched off or asleep is waited for up to
        PRINTER_WAIT seconds, as CUPS and PAPPL do, until the job is canceled"""
        end, delay = time.time() + PRINTER_WAIT, 2
        st = self._refresh()
        while not st["reachable"] and time.time() < end:
            if self.notify and not job.message:
                notify(self.name, "A job is waiting. Switch on the printer.")
            job.message = "Waiting for the printer (switched off?)."
            if job.cancel.wait(delay):
                break
            delay = min(2 * delay, 30)
            st = self._refresh()
        job.message = ""
        return st

    def _set_status(self, st):
        if st["reasons"] != self.status.get("reasons"):
            log(f"printer: {', '.join(st['reasons']) or 'ok'}")
            self.state_time = time.time()
        self.status = st
        if self.notify:
            self.noticed &= set(st["reasons"])
            for r in st["reasons"]:
                if r in NOTICES and r not in self.noticed and (self.current is not None or r == "toner-low-warning"):
                    self.noticed.add(r)
                    notify(self.name, NOTICES[r])
        job = self.current
        if job is not None and job.counter_start is not None:
            before, errors = job.printed, [r for r in st["reasons"] if r.endswith("-error")]
            if st.get("pages") is not None:
                job.printed = max(0, min(job.impressions, st["pages"] - job.counter_start))
            job.trouble.update(errors)
            if errors or st["state"] in ("printing", "warmup") or job.printed != before or job.active is None:
                job.active = time.time()

    def _stopped(self, job, st):
        """True when the printer had an error during the job (out of paper, a jam), is fine again, and has printed
        nothing and done nothing for STOPPED_AFTER seconds: it has dropped the rest of the job, so waiting for the
        page counter would only keep the job "printing" for half an hour"""
        return (bool(job.trouble) and st["reachable"] and not any(r.endswith("-error") for r in st["reasons"])
                and st["state"] not in ("printing", "warmup") and job.active is not None
                and time.time() - job.active >= STOPPED_AFTER)

    def _unprinted(self, job):
        """the end message of a job whose sheets did not all print: why, how many printed, which pages are left"""
        printed, total = job.printed or 0, job.sheets or job.impressions
        if "media-empty-error" in job.trouble:
            why = "The printer stopped after it ran out of paper"
        elif job.trouble:
            why = "The printer stopped after an error (" + ", ".join(
                REASONS.get(r, r) for r in sorted(job.trouble)) + ")"
        else:
            why = "Timed out waiting for the printer"
        message = f"{why}: {printed} of {total} sheets printed."
        left = remaining_pages(job, printed)
        return message + f" Pages {left} still need printing." if left else message

    def _refresh(self):
        st = device.status(self.host)
        self._set_status(st)
        return st

    def _expire_jobs(self):
        now = time.time()
        with self.lock:
            for j in list(self.jobs.values()):
                if j.state == PENDING and not j.queued and now - j.created > JOB_TIMEOUT:
                    self._finish(j, ABORTED, "aborted-by-system", "No document received in time.")

    def _poll_status(self):
        tick = 0
        while True:
            time.sleep(5)
            self._expire_jobs()
            tick += 1
            if self.current is not None or tick % 6 == 1:  # printer status every 5 s while printing, 30 s idle
                try:
                    self._refresh()
                except Exception as e:  # noqa: BLE001
                    log(f"status: {e}")


REASONS = {"media-empty-error": "Out of paper", "media-low-warning": "Paper low", "media-jam-error": "Paper jam",
           "door-open-error": "Door open", "toner-empty-error": "Toner empty", "toner-low-warning": "Toner low",
           "offline-report": "Not reachable (switched off?)", "other-error": "Needs attention"}
PAGE_STYLE = """
body { font: 18px/1.5 -apple-system, system-ui, sans-serif; margin: 0 auto; max-width: 36rem; padding: 1.2rem;
       background: #fff; color: #1d1d1f; }
header { display: flex; align-items: center; gap: 1rem; }
header img { width: 96px; height: 96px; }
h1 { font-size: 1.6rem; margin: 0; }
.state { font-size: 1.25rem; font-weight: 600; }
.ok { color: #1a7f37; } .warn { color: #b35900; } .err { color: #c62828; }
.bar { height: 0.8rem; border-radius: 0.4rem; background: #e5e5ea; overflow: hidden; margin: 0.3rem 0 1rem; }
.bar div { height: 100%; background: #3a3a3c; }
ul { list-style: none; padding: 0; } li { padding: 0.6rem 0; border-top: 1px solid #e5e5ea; }
.meta { color: #6e6e73; font-size: 0.95rem; }
@media (prefers-color-scheme: dark) {
  body { background: #1c1c1e; color: #f2f2f7; } .bar, li { background: none; border-color: #3a3a3c; }
  .bar { background: #3a3a3c; } .bar div { background: #d1d1d6; } .meta { color: #a1a1a6; } }
"""


def status_page(p):
    """small status page (printer-more-info / adminurl): state, toner, recent jobs"""
    st = p.status
    state = p.state_message().rstrip(".").replace("Idle", "Ready")
    cls = "ok" if not st["reasons"] else "warn" if all(r.endswith("-warning") for r in st["reasons"]) else "err"
    toner = ""
    if st.get("toner_level") is not None:
        level = max(0, min(100, st["toner_level"]))
        toner = (f"<p>Toner {level} %</p><div class=bar><div style='width:{level}%'></div></div>")
    with p.lock:
        jobs = sorted(p.jobs.values(), key=lambda j: j.id, reverse=True)[:10]
    rows = "".join(
        f"<li>{html.escape(j.name)}<br><span class=meta>{JOB_STATES[j.state]}, "
        f"{time.strftime('%H:%M', time.localtime(j.completed or j.created))}"
        f"{' - ' + html.escape(j.message) if j.message else ''}</span></li>" for j in jobs) or "<li class=meta>None</li>"
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width, initial-scale=1'><title>{html.escape(p.name)}</title>"
            f"<link rel=icon href=/icon-sm.png><style>{PAGE_STYLE}</style></head><body>"
            f"<header><img src=/icon.png alt=''><div><h1>{html.escape(p.name)}</h1>"
            f"<div class='state {cls}'>{state}</div></div></header>"
            f"<p class=meta>Printer at {html.escape(p.host)}</p>{toner}<h2>Recent jobs</h2><ul>{rows}</ul></body></html>")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "lbp6030-printer-app"
    timeout = 60                                   # idle keep-alive connections

    def log_message(self, fmt, *args):
        pass

    def _body(self):
        """the request body in a temporary file (documents can be large)"""
        os.makedirs(self.server.printer.spool, exist_ok=True)
        f = tempfile.SpooledTemporaryFile(1 << 20, dir=self.server.printer.spool)
        try:
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                total = 0
                while True:
                    size = int(self.rfile.readline(1024).split(b";")[0].strip() or b"0", 16)
                    if size < 0:
                        raise ValueError("bad chunk size")
                    if size == 0:
                        while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                            pass
                        break
                    total += size
                    if total > MAX_REQUEST:
                        raise ValueError("request too large")
                    self._copy(f, size)
                    self.rfile.readline(1024)
            else:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= MAX_REQUEST:
                    raise ValueError("bad Content-Length")
                self._copy(f, length)
            f.seek(0)
            return f
        except BaseException:
            f.close()
            raise

    def _copy(self, f, n):
        while n > 0:
            chunk = self.rfile.read(min(n, 1 << 16))
            if not chunk:
                raise ValueError("request cut short")
            f.write(chunk)
            n -= len(chunk)

    def _send(self, code, ctype, body, headers=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        if self.server.printer.allowed_host(self.headers.get("Host")):
            return True
        log(f"refused Host {self.headers.get('Host')!r} from {self.client_address[0]}")
        self.close_connection = True
        self._send(400, "text/plain", b"unknown host name\n")
        return False

    def do_POST(self):
        if not self._host_ok():
            return
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/ipp":
            self.close_connection = True
            return self._send(400, "text/plain", b"expected application/ipp\n")
        try:
            body = self._body()
        except ValueError as e:
            self.close_connection = True
            return self._send(400, "text/plain", f"bad request: {e}\n".encode())
        with body:
            response = self.server.printer.handle(body, self.headers.get("Host"))
        self._send(200, "application/ipp", response, [("Cache-Control", "no-cache")])

    def do_GET(self):
        log(f"GET {self.path} from {self.client_address[0]}")
        if not self._host_ok():
            return
        name = self.path.split("?")[0].lstrip("/")
        if name in ("favicon.ico", "apple-touch-icon.png"):
            name = "icon-sm.png" if name == "favicon.ico" else "icon.png"
        if name in ICONS:
            path = os.path.join(ICON_DIR, ICONS[name])
            changed = formatdate(int(os.path.getmtime(path)), usegmt=True)
            try:
                since = parsedate_to_datetime(self.headers.get("If-Modified-Since", "")).timestamp()
            except (TypeError, ValueError, IndexError):
                since = None
            if since is not None and since >= int(os.path.getmtime(path)):
                self.send_response(304)
                self.send_header("Last-Modified", changed)
                self.end_headers()
                return None
            with open(path, "rb") as f:
                return self._send(200, "image/png", f.read(), [("Last-Modified", changed)])
        if name not in ("", "index.html"):
            return self._send(404, "text/plain", b"not found\n")
        self._send(200, "text/html; charset=utf-8", status_page(self.server.printer).encode())


class Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(MAX_CLIENTS)
        super().__init__(*args, **kwargs)

    def verify_request(self, request, client_address):
        try:
            ok = local_client(client_address[0], request.getsockname()[0])
        except (ValueError, OSError):
            ok = False
        if not ok:
            log(f"refused {client_address[0]}: not on the local network")
        return ok

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], (ConnectionError, socket.timeout)):   # not a client going away
            super().handle_error(request, client_address)

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def advertise(printer):
    """Bonjour: dns-sd on macOS, avahi-publish elsewhere; returns the process (or None)"""
    pdl = ",".join(f for f in printer.formats if f != "application/octet-stream")
    txt = ["txtvers=1", "qtotal=1", "rp=ipp/print", f"ty={MAKE_AND_MODEL}", "product=(LBP6030w)", "note=",
           f"adminurl={printer.web}/",
           f"pdl={pdl}", f"URF={URF}", "Color=F", "Duplex=F", f"UUID={printer.uuid}",
           "kind=document", "PaperMax=legal-A4", "priority=0"]
    if shutil.which("dns-sd"):
        cmd = ["dns-sd", "-R", printer.name, "_ipp._tcp,_universal,_print", "local", str(printer.port)] + txt
    elif shutil.which("avahi-publish-service"):
        cmd = ["avahi-publish-service", "--subtype=_universal._sub._ipp._tcp", printer.name, "_ipp._tcp",
               str(printer.port)] + txt
    else:
        log("no dns-sd or avahi-publish-service: not advertised via Bonjour")
        return None
    return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Stopped(Exception):
    """SIGTERM from outside: exit with an error code so that launchd starts the printer app again (a bootout or
    uninstall removes the job, so nothing restarts then)"""


def _stop(*_):
    raise Stopped


class Server4(Server):
    address_family = socket.AF_INET

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


def make_server(port):
    """IPv4 and IPv6 on one socket where possible, IPv4 only otherwise"""
    try:
        return Server(("::", port), Handler)
    except OSError:
        return Server4(("0.0.0.0", port), Handler)


def serve(host, name="LBP6030w", port=8631, dry_run=None, bonjour=True, log_file=None):
    if log_file:
        log_to(log_file)
    printer = Printer(host, name, port, dry_run, notify=not dry_run)
    httpd = make_server(port)
    httpd.printer = printer
    bonjour_proc = advertise(printer) if bonjour else None
    signal.signal(signal.SIGTERM, _stop)
    log(f"'{name}' on port {port} -> {host}:9100{' (dry run: ' + dry_run + ')' if dry_run else ''}")
    code = 0
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:              # Ctrl-C in a terminal
        pass
    except Stopped:
        log("stopped (SIGTERM)")
        code = 143
    finally:
        printer.shutdown()
        if bonjour_proc:
            bonjour_proc.terminate()
        httpd.server_close()
        shutil.rmtree(printer.spool, ignore_errors=True)
    return code

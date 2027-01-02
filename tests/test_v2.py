#!/usr/bin/env python3
import fcntl
import http.client
import importlib.util
import json
import os
import plistlib
import pty
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRATCH = Path(__file__).resolve().parent
MOCK_SCRIPT = SCRATCH / "mock_jellyfin_v2.py"
LOG_PATH = SCRATCH / "mock.log"
APP = str(Path(__file__).resolve().parent.parent / "jellyfin-relay.py")
ITEM_ID = "4b5f72e4329e93e75b2bff5ac1f9e1fc"
HDR_ID = "aa11bb22cc33dd44ee55ff6600112233"
HLG_ID = "bb22cc33dd44ee55ff66001122334455"
EPISODE_ID = "eeee5555ffff6666aaaa7777bbbb8888"
EPISODE2_ID = "ffff6666aaaa7777bbbb8888cccc9999"
URL_NO_KEY = f"http://127.0.0.1:18096/Items/{ITEM_ID}/Download"
URL_HDR = f"http://127.0.0.1:18096/Items/{HDR_ID}/Download"
URL_HLG = f"http://127.0.0.1:18096/Items/{HLG_ID}/Download"
URL_WITH_KEY = f"http://127.0.0.1:18096/Items/{ITEM_ID}/Download?ApiKey=FROMURL99"
MASTER_PATH = f"/Videos/{ITEM_ID}/master.m3u8"
HDR_MASTER_PATH = f"/Videos/{HDR_ID}/master.m3u8"
HLG_MASTER_PATH = f"/Videos/{HLG_ID}/master.m3u8"
FFPROBE = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe"
DIRECT_DATA = b"MKVDATA" + bytes((i * 7 + 3) % 256 for i in range(2 * 1024 * 1024 + 12345))

ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[a-zA-Z]|\([AB012]|[=>])")

results = []
active_procs = []
temp_dirs = []


def make_home() -> Path:
    d = Path(tempfile.mkdtemp(prefix="jf_relay_v22_"))
    temp_dirs.append(d)
    return d


def env_for(home: Path, extra: dict | None = None) -> dict:
    env = {**os.environ, "HOME": str(home)}
    if extra:
        env.update(extra)
    return env


def check(name: str, cond: bool, detail: str = ""):
    status = "PASS" if cond else "FAIL"
    msg = f"[{status}] {name}" + (f" ({detail})" if detail and not cond else "")
    print(msg, flush=True)
    results.append((name, cond))


def clear_log():
    LOG_PATH.write_text("", encoding="utf-8")


def read_log() -> list[str]:
    if not LOG_PATH.exists():
        return []
    return [line.strip() for line in LOG_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]


def wait_port(port: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.1)
    return False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url: str, ua: str | None = None, follow_redirects: bool = True,
          extra_headers: dict | None = None, timeout: float = 20.0):
    headers = {}
    if ua:
        headers["User-Agent"] = ua
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener() if follow_redirects else urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def probe_video_stream(path: Path) -> dict:
    r = subprocess.run(
        [FFPROBE, "-hide_banner", "-v", "error", "-select_streams", "v:0",
         "-show_entries",
         "stream=codec_name,profile,pix_fmt,color_primaries,color_transfer,color_space,codec_tag_string,width,height",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0:
        return {"_error": r.stderr}
    data = json.loads(r.stdout)
    streams = data.get("streams") or []
    return streams[0] if streams else {}


def probe_stream_types(path: Path) -> list[str]:
    r = subprocess.run(
        [FFPROBE, "-hide_banner", "-v", "error",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=15,
    )
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def stop_proc(p: subprocess.Popen | None, sig=signal.SIGINT):
    if p is None:
        return "", ""
    if p.stdin is not None and p.stdin.closed:
        p.stdin = None
    if p.poll() is not None:
        return (p.stdout.read() if p.stdout else ""), (p.stderr.read() if p.stderr else "")
    try:
        p.send_signal(sig)
        return p.communicate(timeout=5)
    except Exception:
        p.kill()
        return p.communicate()


def start_mock(items_fail: bool = False, extra_env: dict | None = None) -> subprocess.Popen:
    env = dict(os.environ)
    for k in ("MOCK_ITEMS_FAIL", "MOCK_SEGMENTS", "MOCK_SEGMENT_DELAY", "MOCK_NON_VOD"):
        env.pop(k, None)
    if items_fail:
        env["MOCK_ITEMS_FAIL"] = "1"
    if extra_env:
        env.update(extra_env)
    p = subprocess.Popen([sys.executable, str(MOCK_SCRIPT)], env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    active_procs.append(p)
    if not wait_port(18096, timeout=5.0):
        out, err = stop_proc(p, signal.SIGTERM)
        raise RuntimeError(f"Mock failed to listen on 18096:\nOUT={out}\nERR={err}")
    return p


def start_relay(args: list[str], home: Path, extra_env: dict | None = None,
                port: int = 18080, timeout: float = 10.0) -> subprocess.Popen:
    p = subprocess.Popen([sys.executable, APP, *args],
                         env=env_for(home, extra_env), stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
    active_procs.append(p)
    if not wait_port(port, timeout=timeout):
        out, err = stop_proc(p, signal.SIGTERM)
        raise RuntimeError(f"Relay failed to listen on {port}:\nOUT={out}\nERR={err}")
    return p


def session_dirs(home: Path) -> list[Path]:
    c = home / ".jellyfin-relay" / "cache"
    return sorted(c.glob("session-*")) if c.is_dir() else []


def count_log(substr: str) -> int:
    return sum(1 for l in read_log() if substr in l)


def expected_seg(n: int) -> bytes:
    return b"TSDATA" + f"{n:05d}".encode("ascii") * 100


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def parse_m3u_target(data: bytes) -> str:
    for line in data.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            return s
    return ""


def _mcast_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            return bytes(out)


def _mcast_read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _mcast_encode(src: str, dst: str, ns: str, payload: dict) -> bytes:
    body = bytearray(b"\x08\x00")
    for field_tag, s in ((0x12, src), (0x1A, dst), (0x22, ns)):
        sb = s.encode("utf-8")
        body.append(field_tag)
        body.extend(_mcast_varint(len(sb)))
        body.extend(sb)
    body.extend(b"\x28\x00")
    pb = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body.append(0x32)
    body.extend(_mcast_varint(len(pb)))
    body.extend(pb)
    return struct.pack(">I", len(body)) + bytes(body)


def _mcast_decode(data: bytes) -> dict:
    pos = 0
    out = {"source_id": "", "destination_id": "", "namespace": "", "payload": {}}
    while pos < len(data):
        tag, pos = _mcast_read_varint(data, pos)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            _, pos = _mcast_read_varint(data, pos)
        elif wire == 2:
            ln, pos = _mcast_read_varint(data, pos)
            val = data[pos:pos + ln].decode("utf-8", errors="replace")
            pos += ln
            if field == 2:
                out["source_id"] = val
            elif field == 3:
                out["destination_id"] = val
            elif field == 4:
                out["namespace"] = val
            elif field == 6:
                out["payload"] = json.loads(val)
        elif wire == 1:
            pos += 8
        elif wire == 5:
            pos += 4
    return out


class MockCastReceiver:
    """Minimal independent TLS CASTV2 receiver with CORS media probing."""

    def __init__(self, port: int = 18009):
        self.port = port
        self.cert_dir = Path(tempfile.mkdtemp(prefix="jf_cast_cert_"))
        temp_dirs.append(self.cert_dir)
        cert = self.cert_dir / "cert.pem"
        key = self.cert_dir / "key.pem"
        openssl = shutil.which("openssl") or "/opt/homebrew/bin/openssl"
        subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
             "-keyout", str(key), "-out", str(cert),
             "-days", "1", "-subj", "/CN=127.0.0.1"],
            check=True, capture_output=True, text=True, timeout=15,
        )
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(str(cert), str(key))
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", port))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.messages: list[dict] = []
        self.probes: list[dict] = []
        self.volume = 0.5
        self.muted = False
        self.player_state = "IDLE"
        self.current_time = 0.0
        self.thread = threading.Thread(target=self._accept_loop, daemon=True)
        self.thread.start()

    def clear(self):
        with self.lock:
            self.messages.clear()
            self.probes.clear()
            self.volume = 0.5
            self.muted = False
            self.player_state = "IDLE"
            self.current_time = 0.0

    def close(self):
        self.stop_event.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self.thread.join(timeout=2.0)

    def _http_probe(self, method: str, url: str) -> dict:
        u = urllib.parse.urlsplit(url)
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=8)
        try:
            target = u.path + (f"?{u.query}" if u.query else "")
            hdrs = {"Origin": "https://www.gstatic.com"}
            if method == "OPTIONS":
                hdrs["Access-Control-Request-Method"] = "GET"
                hdrs["Access-Control-Request-Headers"] = "Range"
            conn.request(method, target, headers=hdrs)
            resp = conn.getresponse()
            body = resp.read()
            rec = {
                "method": method,
                "url": url,
                "status": resp.status,
                "acao": resp.getheader("Access-Control-Allow-Origin"),
                "acam": resp.getheader("Access-Control-Allow-Methods"),
                "acah": resp.getheader("Access-Control-Allow-Headers"),
                "ctype": resp.getheader("Content-Type"),
                "body": body,
            }
            with self.lock:
                self.probes.append(rec)
            return rec
        finally:
            conn.close()

    def _probe_loaded_media(self, media: dict):
        content_id = media.get("contentId", "")
        if content_id:
            self._http_probe("OPTIONS", content_id)
            master = self._http_probe("GET", content_id)
            if master["status"] == 200:
                m_uri = parse_m3u_target(master["body"])
                if m_uri:
                    idx_url = urllib.parse.urljoin(content_id, m_uri)
                    idx = self._http_probe("GET", idx_url)
                    if idx["status"] == 200:
                        txt = idx["body"].decode("utf-8", errors="replace")
                        seg_uri = ""
                        for line in txt.splitlines():
                            s = line.strip()
                            if s.startswith("#EXT-X-MAP:"):
                                m = re.search(r'URI="([^"]+)"', s)
                                if m:
                                    seg_uri = m.group(1)
                                    break
                            if s and not s.startswith("#"):
                                seg_uri = s
                                break
                        if seg_uri:
                            self._http_probe("GET", urllib.parse.urljoin(idx_url, seg_uri))
        for tr in media.get("tracks") or []:
            turl = tr.get("trackContentId", "")
            if turl:
                self._http_probe("OPTIONS", turl)
                self._http_probe("GET", turl)

    def _accept_loop(self):
        while not self.stop_event.is_set():
            try:
                raw, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(raw,), daemon=True)
            t.start()

    def _recv_exact(self, conn, n: int):
        buf = bytearray()
        while len(buf) < n and not self.stop_event.is_set():
            try:
                chunk = conn.recv(n - len(buf))
            except (socket.timeout, ssl.SSLWantReadError):
                continue
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf) if len(buf) == n else None

    def _handle_client(self, raw):
        try:
            conn = self.ctx.wrap_socket(raw, server_side=True)
            conn.settimeout(0.3)
        except OSError:
            raw.close()
            return
        send_lock = threading.Lock()

        def send_msg(src, dst, ns, payload):
            frame = _mcast_encode(src, dst, ns, payload)
            with send_lock:
                try:
                    conn.sendall(frame)
                except OSError:
                    pass

        def media_status(dst, req_id=0):
            send_msg("app-1", dst, "urn:x-cast:com.google.cast.media", {
                "type": "MEDIA_STATUS",
                "requestId": req_id,
                "status": [{
                    "mediaSessionId": 42,
                    "playerState": self.player_state,
                    "currentTime": self.current_time,
                    "playbackRate": 1.0,
                    "media": {"duration": 240.0},
                }],
            })

        def recv_status(dst, req_id=0, launched=False):
            status = {"volume": {"level": self.volume, "muted": self.muted}}
            if launched:
                status["applications"] = [{
                    "appId": "CC1AD845",
                    "sessionId": "sess-1",
                    "transportId": "app-1",
                }]
            send_msg("receiver-0", dst, "urn:x-cast:com.google.cast.receiver", {
                "type": "RECEIVER_STATUS",
                "requestId": req_id,
                "status": status,
            })

        try:
            while not self.stop_event.is_set():
                hdr = self._recv_exact(conn, 4)
                if not hdr:
                    break
                ln = struct.unpack(">I", hdr)[0]
                body = self._recv_exact(conn, ln)
                if not body:
                    break
                msg = _mcast_decode(body)
                with self.lock:
                    self.messages.append(msg)
                src = msg["source_id"]
                ns = msg["namespace"]
                pl = msg["payload"]
                mt = pl.get("type")
                req_id = pl.get("requestId", 0)
                if ns == "urn:x-cast:com.google.cast.tp.heartbeat" and mt == "PING":
                    send_msg("receiver-0", src, ns, {"type": "PONG"})
                elif ns == "urn:x-cast:com.google.cast.receiver":
                    if mt == "GET_STATUS":
                        recv_status(src, req_id, launched=False)
                    elif mt == "LAUNCH":
                        recv_status(src, req_id, launched=True)
                    elif mt == "SET_VOLUME":
                        vol = pl.get("volume") or {}
                        with self.lock:
                            if "level" in vol:
                                self.volume = float(vol["level"])
                            if "muted" in vol:
                                self.muted = bool(vol["muted"])
                        recv_status(src, req_id, launched=True)
                elif ns == "urn:x-cast:com.google.cast.media":
                    if mt == "LOAD":
                        try:
                            self._probe_loaded_media(pl.get("media") or {})
                        except Exception:
                            pass
                        with self.lock:
                            self.player_state = "PLAYING"
                            self.current_time = 0.0
                        media_status(src, req_id)
                    elif mt == "PAUSE":
                        with self.lock:
                            self.player_state = "PAUSED"
                        media_status(src, req_id)
                    elif mt == "PLAY":
                        with self.lock:
                            self.player_state = "PLAYING"
                        media_status(src, req_id)
                    elif mt == "SEEK":
                        with self.lock:
                            self.current_time = float(pl.get("currentTime", 0.0))
                        media_status(src, req_id)
                    elif mt == "GET_STATUS":
                        media_status(src, req_id)
        finally:
            try:
                conn.close()
            except OSError:
                pass


class MockAirPlay1Receiver:
    """Minimal AirPlay 1 HTTP receiver returning XML plists (supports 403 mode)."""

    def __init__(self, port: int = 17000):
        self.port = port
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.probes: list[dict] = []
        self.reject_403 = False
        self.rate = 1.0
        self.position = 0.0
        self.duration = 240.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _record(self, method: str, path: str, body: str):
                with outer.lock:
                    outer.requests.append({"method": method, "path": path, "body": body})

            def _probe(self, url: str):
                try:
                    u = urllib.parse.urlsplit(url)
                    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=5)
                    conn.request("GET", u.path + (f"?{u.query}" if u.query else ""))
                    resp = conn.getresponse()
                    data = resp.read()
                    conn.close()
                    with outer.lock:
                        outer.probes.append({"url": url, "status": resp.status, "body": data})
                    if resp.status == 200 and data:
                        m_uri = parse_m3u_target(data)
                        if m_uri:
                            idx_url = urllib.parse.urljoin(url, m_uri)
                            iu = urllib.parse.urlsplit(idx_url)
                            c2 = http.client.HTTPConnection(iu.hostname, iu.port or 80, timeout=5)
                            c2.request("GET", iu.path + (f"?{iu.query}" if iu.query else ""))
                            r2 = c2.getresponse()
                            d2 = r2.read()
                            c2.close()
                            with outer.lock:
                                outer.probes.append({"url": idx_url, "status": r2.status, "body": d2})
                except Exception:
                    pass

            def do_POST(self):
                ln = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(ln).decode("utf-8", errors="replace") if ln > 0 else ""
                self._record("POST", self.path, raw)
                if outer.reject_403:
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path.startswith("/play"):
                    m = re.search(r"^Content-Location:\s*(\S+)", raw, re.MULTILINE)
                    if m:
                        threading.Thread(target=self._probe, args=(m.group(1),), daemon=True).start()
                    with outer.lock:
                        outer.rate = 1.0
                        outer.position = 0.0
                elif self.path.startswith("/rate"):
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    if "value" in qs:
                        with outer.lock:
                            outer.rate = float(qs["value"][0])
                elif self.path.startswith("/scrub"):
                    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                    if "position" in qs:
                        with outer.lock:
                            outer.position = float(qs["position"][0])
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                self._record("GET", self.path, "")
                if outer.reject_403:
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path.startswith("/playback-info"):
                    with outer.lock:
                        pl = {
                            "duration": outer.duration,
                            "position": outer.position,
                            "rate": outer.rate,
                            "readyToPlay": True,
                        }
                    body = plistlib.dumps(pl)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/x-apple-plist+xml")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        class _ReuseHTTP(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self.httpd = _ReuseHTTP(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def clear(self):
        with self.lock:
            self.requests.clear()
            self.probes.clear()
            self.reject_403 = False
            self.rate = 1.0
            self.position = 0.0

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)


def main():
    mock = None
    try:
        clear_log()
        mock = start_mock(items_fail=False)

        # ================================================================
        # 1) API key storage (no hardcoded key) & --tracks
        # ================================================================
        home_key = make_home()
        r = subprocess.run([sys.executable, APP, "--tracks", URL_NO_KEY], env=env_for(home_key),
                           capture_output=True, text=True, timeout=10)
        check(
            "1a) Fresh HOME + URL without ApiKey exits non-zero with 'No Jellyfin API key configured'",
            r.returncode != 0 and "No Jellyfin API key configured" in (r.stderr + r.stdout),
            f"rc={r.returncode}, err={r.stderr!r}",
        )

        r = subprocess.run([sys.executable, APP, "--set-api-key", "SAVEDKEY1234"], env=env_for(home_key),
                           capture_output=True, text=True, timeout=10)
        presets_path = home_key / ".jellyfin-relay" / "presets.json"
        config_path = home_key / ".jellyfin-relay" / "config.json"
        pdata = json.loads(presets_path.read_text(encoding="utf-8")) if presets_path.exists() else {}
        pnames = [p["name"] for p in pdata.get("presets", [])]
        check(
            "1b) --set-api-key saves api_key + 5 presets (incl. Direct) in presets.json without config.json",
            r.returncode == 0
            and presets_path.exists()
            and not config_path.exists()
            and pdata.get("api_key") == "SAVEDKEY1234"
            and len(pnames) == 5
            and "Direct - Original Video & Audio" in pnames,
            f"rc={r.returncode}, pdata={pdata!r}",
        )

        clear_log()
        r = subprocess.run([sys.executable, APP, "--tracks", URL_NO_KEY], env=env_for(home_key),
                           capture_output=True, text=True, timeout=10)
        out = r.stdout
        has_default_1 = any("1" in line and "(default)" in line for line in out.splitlines())
        lines_1c = read_log()
        check(
            "1c) --tracks uses SAVEDKEY1234 from presets.json and lists all tracks",
            r.returncode == 0
            and "Test Movie (2023)" in out
            and has_default_1
            and "Japanese - FLAC - 5.1" in out
            and "English - SUBRIP" in out
            and "English - PGSSUB [Forced]" in out
            and any('AUTH=MediaBrowser Token="SAVEDKEY1234"' in l for l in lines_1c),
            f"rc={r.returncode}, out={out!r}, log={lines_1c}",
        )

        # PlaybackInfo fallback
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=True)
        r = subprocess.run([sys.executable, APP, "--tracks", URL_NO_KEY], env=env_for(home_key),
                           capture_output=True, text=True, timeout=10)
        check(
            "1d) --tracks falls back to PlaybackInfo when /Items returns 401",
            r.returncode == 0 and "Japanese - FLAC - 5.1" in r.stdout,
            f"rc={r.returncode}, out={r.stdout!r}",
        )
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False)

        # URL ApiKey fallback
        home_url_key = make_home()
        clear_log()
        r = subprocess.run([sys.executable, APP, "--tracks", URL_WITH_KEY], env=env_for(home_url_key),
                           capture_output=True, text=True, timeout=10)
        lines_1e = read_log()
        check(
            "1e) URL ?ApiKey= fallback works when no saved API key exists",
            r.returncode == 0
            and "Test Movie (2023)" in r.stdout
            and any('AUTH=MediaBrowser Token="FROMURL99"' in l for l in lines_1e),
            f"rc={r.returncode}, out={r.stdout!r}, log={lines_1e}",
        )

        # Web UI browser address-bar URL parsing
        web_ui_url = "http://127.0.0.1:18096/web/index.html#!/details?id=4b5f72e4-329e-93e7-5b2b-ff5ac1f9e1fc&serverId=srv1"
        r_web = subprocess.run([sys.executable, APP, "--tracks", web_ui_url], env=env_for(home_key),
                               capture_output=True, text=True, timeout=10)
        check(
            "1f) --tracks accepts Jellyfin Web UI browser URL (#!/details?id=<uuid>)",
            r_web.returncode == 0 and "Test Movie (2023)" in r_web.stdout,
            f"rc={r_web.returncode}, out={r_web.stdout!r}, err={r_web.stderr!r}",
        )

        # ================================================================
        # 2) Headless defaults & AirPlay/Browser media title (live proxy parity)
        # ================================================================
        clear_log()
        p2 = start_relay([URL_NO_KEY, "--port", "18080", "--buffer", "live"], home_key)

        st_m3u, hdrs_m3u, body_m3u = fetch("http://127.0.0.1:18080/", ua="VLC/3.0.24 LibVLC/3.0.24")
        txt_m3u = body_m3u.decode("utf-8", errors="replace")
        ct_m3u = (hdrs_m3u.get("Content-Type") or hdrs_m3u.get("content-type") or "").lower()
        target_2a = parse_m3u_target(body_m3u)
        st, _, body = fetch(target_2a, ua="VLC/3.0.24 LibVLC/3.0.24") if target_2a else (0, {}, b"")
        check(
            "2a) VLC UA on / returns titled M3U (#PLAYLIST/#EXTINF) whose target serves HLS VOD master.m3u8 for transcoded streams",
            st_m3u == 200 and ct_m3u.startswith("audio/x-mpegurl")
            and "#EXTM3U" in txt_m3u
            and "#PLAYLIST:Test Movie (2023)" in txt_m3u
            and "#EXTINF:7200,Test Movie (2023)" in txt_m3u
            and target_2a.endswith(MASTER_PATH)
            and st == 200 and body.startswith(b"#EXTM3U"),
            f"st_m3u={st_m3u}, ct={ct_m3u!r}, target={target_2a!r}, st={st}, m3u={txt_m3u!r}",
        )

        st_b, _, body_b = fetch("http://127.0.0.1:18080/", ua="Mozilla/5.0 (SMART-TV; Tizen 6.0)")
        html_b = body_b.decode("utf-8", errors="replace")
        st_p, _, body_p = fetch("http://127.0.0.1:18080/player")
        html_p = body_p.decode("utf-8", errors="replace")
        check(
            "2b) Browser / and /player set media <title>, MediaMetadata & decode-error VLC fallback helper",
            st_b == 200 and st_p == 200
            and MASTER_PATH in html_b
            and "<title>Test Movie (2023)</title>" in html_b
            and "<title>Test Movie (2023)</title>" in html_p
            and "MediaMetadata" in html_p
            and "Copy VLC URL" in html_p
            and '"Test Movie (2023)"' in html_p
            and "<title>Jellyfin Relay</title>" not in html_p,
            f"st_b={st_b}, st_p={st_p}",
        )

        st, hdrs, _ = fetch("http://127.0.0.1:18080/stream.m3u8", follow_redirects=False)
        loc = hdrs.get("Location") or hdrs.get("location")
        check("2c) /stream.m3u8 returns 302 to master.m3u8", st == 302 and loc == MASTER_PATH,
              f"st={st}, loc={loc!r}")

        st, _, body = fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        txt = body.decode("utf-8", errors="replace")
        check("2d) master.m3u8 strips SECRET/ApiKey",
              st == 200 and "SECRET" not in txt and "ApiKey" not in txt
              and "main.m3u8?DeviceId=mac-relay&PlaySessionId=x" in txt,
              f"txt={txt!r}")

        st, _, body = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/main.m3u8")
        txt = body.decode("utf-8", errors="replace")
        check("2e) main.m3u8 strips SECRET/ApiKey",
              st == 200 and "SECRET" not in txt and "ApiKey" not in txt and "hls1/main/0.ts?x=1" in txt,
              f"txt={txt!r}")

        st, _, body = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/hls1/main/0.ts?x=1")
        check("2f) .ts returns TSDATA", st == 200 and body.startswith(b"TSDATA"), f"st={st}")

        st, _, _ = fetch("http://127.0.0.1:18080/nope")
        check("2g) /nope returns 404", st == 404, f"st={st}")

        stop_proc(p2, signal.SIGINT)
        lines2 = read_log()
        master2 = [l for l in lines2 if "/master.m3u8" in l]
        dels2 = [l for l in lines2 if l.startswith("DELETE /Videos/ActiveEncodings")]
        check(
            "2h) Default transcode params on HLS VOD and 2 DELETE cleanups",
            any("maxWidth=3840" in l and "maxHeight=2160" in l and "videoBitRate=5000000" in l
                and "videoCodec=h264" in l and "audioCodec=aac" in l and "segmentContainer=ts" in l
                for l in master2)
            and len(dels2) == 2,
            f"master={master2}, dels={len(dels2)}",
        )

        # ================================================================
        # 3) Direct Video & Direct Audio modes (live proxy parity)
        # ================================================================
        clear_log()
        p3a = start_relay(
            [URL_NO_KEY, "--port", "18080", "--buffer", "live",
             "--preset", "Direct - Original Video & Audio"],
            home_key,
        )
        _, _, body_3a = fetch("http://127.0.0.1:18080/", ua="VLC/3.0.24")
        target_3a = parse_m3u_target(body_3a)
        if target_3a:
            fetch(target_3a, ua="VLC/3.0.24")
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        stop_proc(p3a, signal.SIGINT)
        lines3a = read_log()
        mkv3a = [l for l in lines3a if "/stream.mkv" in l]
        master3a = [l for l in lines3a if "/master.m3u8" in l]
        check(
            "3a) Direct Video + Direct Audio uses static=true on MKV without bitrate/scaling params",
            any("static=true" in l and "videoBitRate" not in l and "audioBitRate" not in l
                and "maxWidth" not in l and "maxHeight" not in l for l in mkv3a),
            f"mkv3a={mkv3a}",
        )
        check(
            "3b) Direct Video + Direct Audio HLS uses stream-copy + mp4 + hvc1 + aac-6ch + 6ch transcode cap",
            any("allowVideoStreamCopy=true" in l and "allowAudioStreamCopy=true" in l
                and "segmentContainer=mp4" in l
                and "hevc-codectag=hvc1" in l
                and "aac-audiochannels=6" in l
                and "transcodingMaxAudioChannels=6" in l
                and "videoBitRate" not in l and "audioBitRate" not in l
                and "maxWidth" not in l and "maxHeight" not in l for l in master3a),
            f"master3a={master3a}",
        )

        clear_log()
        p3c = start_relay(
            [URL_NO_KEY, "--port", "18080", "--buffer", "live",
             "--codec", "direct", "--audio-codec", "aac", "--audio-bitrate", "256"],
            home_key,
        )
        fetch("http://127.0.0.1:18080/stream.mkv")
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        stop_proc(p3c, signal.SIGINT)
        lines3c = read_log()
        check(
            "3c) Video Direct + Audio AAC 256 copies video & transcodes audio on MKV and HLS",
            any("/stream.mkv" in l and "allowVideoStreamCopy=true" in l and "allowAudioStreamCopy=false" in l
                and "audioCodec=aac" in l and "audioBitRate=256000" in l
                and "videoBitRate" not in l and "maxWidth" not in l and "maxHeight" not in l for l in lines3c)
            and any("/master.m3u8" in l and "allowVideoStreamCopy=true" in l and "allowAudioStreamCopy=false" in l
                    and "audioCodec=aac" in l and "audioBitRate=256000" in l
                    and "videoBitRate" not in l and "maxWidth" not in l and "maxHeight" not in l for l in lines3c),
            f"lines3c={lines3c}",
        )

        clear_log()
        p3d = start_relay(
            [URL_NO_KEY, "--port", "18080", "--buffer", "live",
             "--codec", "h264", "--resolution", "1080p", "--bitrate", "8", "--audio-codec", "direct"],
            home_key,
        )
        fetch("http://127.0.0.1:18080/stream.mkv")
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        stop_proc(p3d, signal.SIGINT)
        lines3d = read_log()
        check(
            "3d) Video H.264 1080p 8M + Audio Direct transcodes video & copies audio on MKV and HLS",
            any("/stream.mkv" in l and "allowVideoStreamCopy=false" in l and "videoCodec=h264" in l
                and "maxWidth=1920" in l and "maxHeight=1080" in l and "videoBitRate=8000000" in l
                and "allowAudioStreamCopy=true" in l and "audioBitRate" not in l for l in lines3d)
            and any("/master.m3u8" in l and "allowVideoStreamCopy=false" in l and "videoCodec=h264" in l
                    and "maxWidth=1920" in l and "maxHeight=1080" in l and "videoBitRate=8000000" in l
                    and "allowAudioStreamCopy=true" in l and "audioBitRate" not in l
                    and "transcodingMaxAudioChannels=6" in l for l in lines3d),
            f"lines3d={lines3d}",
        )

        clear_log()
        p3e = start_relay(
            [URL_NO_KEY, "--port", "18080", "--buffer", "live",
             "--codec", "direct", "--subtitle-track", "3"],
            home_key,
        )
        fetch("http://127.0.0.1:18080/stream.mkv")
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        stop_proc(p3e, signal.SIGINT)
        lines3e = read_log()
        check(
            "3e) Video Direct + subtitle-track 3 uses Embed (MKV) and Hls (HLS), never Encode",
            any("/stream.mkv" in l and "subtitleStreamIndex=3" in l and "subtitleMethod=Embed" in l
                and "subtitleMethod=Encode" not in l for l in lines3e)
            and any("/master.m3u8" in l and "subtitleStreamIndex=3" in l and "subtitleMethod=Hls" in l
                    and "subtitleMethod=Encode" not in l for l in lines3e),
            f"lines3e={lines3e}",
        )

        r = subprocess.run([sys.executable, APP, "--list-presets"], env=env_for(home_key),
                           capture_output=True, text=True, timeout=10)
        check(
            "3f) --list-presets shows masked API key and Direct preset",
            r.returncode == 0 and "1234" in r.stdout and "SAVEDKEY1234" not in r.stdout
            and "Direct - Original Video & Audio" in r.stdout,
            f"out={r.stdout!r}",
        )

        home_badp = make_home()
        bp = home_badp / ".jellyfin-relay" / "presets.json"
        bp.parent.mkdir(parents=True, exist_ok=True)
        bp.write_text(json.dumps({
            "api_key": "",
            "default": "Mine",
            "presets": [
                {"name": "Mine", "resolution": "1440p", "video_codec": "h264",
                 "video_bitrate_mbps": 12, "audio_bitrate_kbps": 256},
                {"name": "Bad", "resolution": "8K"},
            ],
        }), encoding="utf-8")
        r = subprocess.run([sys.executable, APP, "--list-presets"], env=env_for(home_badp),
                           capture_output=True, text=True, timeout=10)
        check(
            "3g) Invalid preset skipped with Warning; only 'Mine' listed",
            r.returncode == 0 and "Mine" in r.stdout
            and any(l.startswith("Warning:") and "skipped" in l for l in r.stdout.splitlines())
            and not any(l.lstrip().startswith(("* Bad", "Bad")) for l in r.stdout.splitlines()),
            f"out={r.stdout!r}",
        )

        # ================================================================
        # 4) Install / Update / Uninstall & Non-TTY
        # ================================================================
        home_inst = make_home()
        r = subprocess.run([sys.executable, APP, "--install"], env=env_for(home_inst),
                           capture_output=True, text=True, timeout=10)
        app_dir_i = home_inst / ".jellyfin-relay"
        launcher_i = home_inst / ".local" / "bin" / "jellyfin-relay"
        presets_i = app_dir_i / "presets.json"
        check(
            "4a) --install creates ~/.jellyfin-relay (no config.json) and executable launcher",
            r.returncode == 0
            and (app_dir_i / "jellyfin-relay.py").exists()
            and presets_i.exists()
            and (app_dir_i / "README.txt").exists()
            and not (app_dir_i / "config.json").exists()
            and launcher_i.exists()
            and os.access(launcher_i, os.X_OK),
            f"rc={r.returncode}, out={r.stdout!r}, err={r.stderr!r}",
        )

        r = subprocess.run([str(launcher_i), "--version"], env=env_for(home_inst),
                           capture_output=True, text=True, timeout=10)
        check("4b) Installed launcher --version prints 'jellyfin-relay 2.18'",
              r.returncode == 0 and r.stdout.strip() == "jellyfin-relay 2.18",
              f"rc={r.returncode}, out={r.stdout!r}")

        subprocess.run([str(launcher_i), "--set-api-key", "KEEPME7777"], env=env_for(home_inst),
                       capture_output=True, text=True, timeout=10, check=True)
        cur_p = json.loads(presets_i.read_text(encoding="utf-8"))
        cur_p["presets"].append({"name": "CustomSaved", "video_codec": "direct", "audio_codec": "aac", "audio_bitrate_kbps": 320})
        presets_i.write_text(json.dumps(cur_p, indent=2), encoding="utf-8")

        r = subprocess.run([sys.executable, APP, "--install"], env=env_for(home_inst),
                           capture_output=True, text=True, timeout=10)
        after_upd = json.loads(presets_i.read_text(encoding="utf-8"))
        check(
            "4c) Re-running --install reports 'Updated' and keeps saved api_key + custom preset",
            r.returncode == 0 and "Updated" in r.stdout
            and after_upd.get("api_key") == "KEEPME7777"
            and any(p["name"] == "CustomSaved" for p in after_upd.get("presets", [])),
            f"out={r.stdout!r}, presets={after_upd!r}",
        )

        r = subprocess.run([str(launcher_i), "--uninstall", "--yes", "--keep-presets"],
                           env=env_for(home_inst), capture_output=True, text=True, timeout=10)
        kept = json.loads(presets_i.read_text(encoding="utf-8")) if presets_i.exists() else {}
        check(
            "4d) --uninstall --yes --keep-presets removes program & launcher, keeps presets.json + api_key",
            r.returncode == 0 and not launcher_i.exists()
            and not (app_dir_i / "jellyfin-relay.py").exists()
            and presets_i.exists() and kept.get("api_key") == "KEEPME7777",
            f"rc={r.returncode}, out={r.stdout!r}",
        )

        subprocess.run([sys.executable, APP, "--install"], env=env_for(home_inst),
                       capture_output=True, text=True, timeout=10, check=True)
        r = subprocess.run([str(launcher_i), "--uninstall", "--yes"],
                           env=env_for(home_inst), capture_output=True, text=True, timeout=10)
        check("4e) --uninstall --yes removes launcher and ~/.jellyfin-relay completely",
              r.returncode == 0 and not launcher_i.exists() and not app_dir_i.exists(),
              f"rc={r.returncode}, out={r.stdout!r}")

        r = subprocess.run([sys.executable, APP], env=env_for(make_home()),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, text=True, timeout=10)
        check("4f) Running TUI without a terminal exits non-zero with 'needs a terminal'",
              r.returncode != 0 and "needs a terminal" in r.stderr,
              f"rc={r.returncode}, stderr={r.stderr!r}")

        # ================================================================
        # 6) CLI --set-server & --search (incl. /Search/Hints fallback)
        # ================================================================
        r = subprocess.run([sys.executable, APP, "--set-server", "127.0.0.1:18096/web/index.html"],
                           env=env_for(home_key), capture_output=True, text=True, timeout=10)
        pdata_srv = json.loads(presets_path.read_text(encoding="utf-8"))
        check(
            "6a) --set-server normalizes URL & saves server_url while keeping api_key + presets",
            r.returncode == 0
            and pdata_srv.get("server_url") == "http://127.0.0.1:18096"
            and pdata_srv.get("api_key") == "SAVEDKEY1234"
            and len(pdata_srv.get("presets", [])) == 5,
            f"rc={r.returncode}, pdata={pdata_srv!r}",
        )

        clear_log()
        r = subprocess.run([sys.executable, APP, "--search", "Test"],
                           env=env_for(home_key), capture_output=True, text=True, timeout=10)
        lines_6b = read_log()
        check(
            "6b) --search queries /Items with userId=u1 and formats Movie, Series & Episode results",
            r.returncode == 0
            and "[Movie]" in r.stdout
            and "Test Movie (2023)" in r.stdout
            and "2h 00m" in r.stdout
            and "[Series]" in r.stdout
            and "Test Show (2021)" in r.stdout
            and "[Episode]" in r.stdout
            and "Test Show - S02E06 Finale" in r.stdout
            and f"http://127.0.0.1:18096/Items/{ITEM_ID}/Download" in r.stdout
            and any("/Items?" in l and "userId=u1" in l and "searchTerm=Test" in l for l in lines_6b),
            f"rc={r.returncode}, out={r.stdout!r}, log={lines_6b}",
        )

        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=True)
        r = subprocess.run([sys.executable, APP, "--search", "Test"],
                           env=env_for(home_key), capture_output=True, text=True, timeout=10)
        check(
            "6c) --search falls back to /Search/Hints when /Items returns 401",
            r.returncode == 0 and "Test Movie (2023)" in r.stdout,
            f"rc={r.returncode}, out={r.stdout!r}, err={r.stderr!r}",
        )
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False)

        # ================================================================
        # 7) Dynamic Range (all 4 cases + HLG + real FFmpeg HDR output probe)
        # ================================================================
        # 7a) --tracks prints Video dynamic range metadata for SDR and HDR10
        r_sdr_tr = subprocess.run([sys.executable, APP, "--tracks", URL_NO_KEY], env=env_for(home_key),
                                  capture_output=True, text=True, timeout=10)
        r_hdr_tr = subprocess.run([sys.executable, APP, "--tracks", URL_HDR], env=env_for(home_key),
                                  capture_output=True, text=True, timeout=10)
        check(
            "7a) --tracks displays Video dynamic range metadata for SDR and HDR10 items",
            r_sdr_tr.returncode == 0 and "SDR" in r_sdr_tr.stdout
            and r_hdr_tr.returncode == 0 and "HDR10" in r_hdr_tr.stdout and "10-bit" in r_hdr_tr.stdout,
            f"sdr={r_sdr_tr.stdout!r}, hdr={r_hdr_tr.stdout!r}",
        )

        # 7b) Case 1: SDR media + Option SDR (transcoded & direct)
        clear_log()
        p7b = start_relay(
            [URL_NO_KEY, "--port", "18080", "--buffer", "live",
             "--codec", "direct", "--audio-codec", "direct", "--dynamic-range", "sdr"],
            home_key,
        )
        fetch("http://127.0.0.1:18080/stream.mkv")
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        stop_proc(p7b, signal.SIGINT)
        lines7b = read_log()
        check(
            "7b) Case 1 (SDR media + SDR option, Direct): streams as-is (static=true MKV, stream-copy HLS)",
            any("/stream.mkv" in l and "static=true" in l for l in lines7b)
            and any("/master.m3u8" in l and "allowVideoStreamCopy=true" in l
                    and "hevc-rangetype=SDR" in l for l in lines7b),
            f"lines7b={lines7b}",
        )

        # 7c) Case 2a: HDR10 media + Option SDR (transcoded H.264 5M) -> Jellyfin tonemaps HDR -> SDR
        clear_log()
        p7c = start_relay(
            [URL_HDR, "--port", "18080", "--buffer", "live",
             "--codec", "h264", "--bitrate", "5", "--dynamic-range", "sdr"],
            home_key,
        )
        fetch("http://127.0.0.1:18080/stream.mkv")
        fetch(f"http://127.0.0.1:18080{HDR_MASTER_PATH}")
        stop_proc(p7c, signal.SIGINT)
        lines7c = read_log()
        check(
            "7c) Case 2 (HDR10 media + SDR option, H.264 5M): Jellyfin tonemaps HDR -> SDR",
            any(f"/Videos/{HDR_ID}/stream.mkv" in l and "static=false" in l
                and "allowVideoStreamCopy=false" in l and "videoCodec=h264" in l
                and "videoBitRate=5000000" in l and "h264-rangetype=SDR" in l
                and "hevc-rangetype=SDR" in l and "EnableTonemapping=true" in l for l in lines7c)
            and any(f"/Videos/{HDR_ID}/master.m3u8" in l and "allowVideoStreamCopy=false" in l
                    and "h264-rangetype=SDR" in l and "EnableTonemapping=true" in l for l in lines7c),
            f"lines7c={lines7c}",
        )

        # 7d) Case 2b: HDR10 media + Option SDR even with --codec direct -> overrides Direct to tonemap
        clear_log()
        p7d = start_relay(
            [URL_HDR, "--port", "18080", "--buffer", "live",
             "--codec", "direct", "--audio-codec", "direct", "--dynamic-range", "sdr"],
            home_key,
        )
        fetch("http://127.0.0.1:18080/stream.mkv")
        fetch(f"http://127.0.0.1:18080{HDR_MASTER_PATH}")
        stop_proc(p7d, signal.SIGINT)
        lines7d = read_log()
        check(
            "7d) Case 2 (HDR10 media + SDR option, Direct): forces Jellyfin H.264 tonemap (never static=true)",
            any(f"/Videos/{HDR_ID}/stream.mkv" in l and "static=false" in l
                and "allowVideoStreamCopy=false" in l and "videoCodec=h264" in l
                and "h264-rangetype=SDR" in l and "EnableTonemapping=true" in l for l in lines7d)
            and not any("static=true" in l for l in lines7d),
            f"lines7d={lines7d}",
        )

        # 7e) Case 3: SDR media + Option HDR -> streams in SDR as per source media (no local FFmpeg)
        clear_log()
        p7e = start_relay(
            [URL_NO_KEY, "--port", "18080", "--buffer", "live",
             "--codec", "h264", "--bitrate", "6", "--dynamic-range", "hdr"],
            home_key,
        )
        st_7e, _, body_7e = fetch("http://127.0.0.1:18080/stream.mkv")
        st_7eh, _, body_7eh = fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        stop_proc(p7e, signal.SIGINT)
        lines7e = read_log()
        check(
            "7e) Case 3 (SDR media + HDR option): streams in SDR from Jellyfin (no local HDR transcode)",
            st_7e == 200 and body_7e.startswith(b"MKVDATA")
            and st_7eh == 200 and "local-hls" not in body_7eh.decode("utf-8", errors="replace")
            and any(f"/Videos/{ITEM_ID}/stream.mkv" in l and "videoCodec=h264" in l
                    and "videoBitRate=6000000" in l for l in lines7e),
            f"st={st_7e}, lines7e={lines7e}",
        )

        # 7f) Case 4A: HDR10 media + Option HDR + Video Direct -> Jellyfin native Direct HDR + HDR capability params
        clear_log()
        p7f = start_relay(
            [URL_HDR, "--port", "18080", "--buffer", "live",
             "--codec", "direct", "--audio-codec", "aac", "--dynamic-range", "hdr"],
            home_key,
        )
        fetch("http://127.0.0.1:18080/stream.mkv")
        fetch(f"http://127.0.0.1:18080{HDR_MASTER_PATH}")
        stop_proc(p7f, signal.SIGINT)
        lines7f = read_log()
        check(
            "7f) Case 4A (HDR10 media + HDR option, Video Direct): Jellyfin stream-copies HDR w/ HDR10/main10/mp4",
            any(f"/Videos/{HDR_ID}/stream.mkv" in l and "allowVideoStreamCopy=true" in l
                and "HDR10" in l and "hevc-profile=main" in l and "hevc-videobitdepth=10" in l
                for l in lines7f)
            and any(f"/Videos/{HDR_ID}/master.m3u8" in l and "allowVideoStreamCopy=true" in l
                    and "segmentContainer=mp4" in l and "HDR10" in l and "hevc-videobitdepth=10" in l
                    for l in lines7f),
            f"lines7f={lines7f}",
        )

        # 7g) Local Mac HDR transcode disabled: --codec h264 --dynamic-range hdr falls back to Jellyfin SDR tonemap
        clear_log()
        p7g = start_relay(
            [URL_HDR, "--port", "18080", "--buffer", "live",
             "--codec", "h264", "--resolution", "1080p", "--bitrate", "4",
             "--dynamic-range", "hdr"],
            home_key,
        )
        st_7gm, _, body_7gm = fetch(f"http://127.0.0.1:18080{HDR_MASTER_PATH}")
        st_7gk, _, _ = fetch("http://127.0.0.1:18080/stream.mkv")
        _, err_7g = stop_proc(p7g, signal.SIGINT)
        lines_7g = read_log()
        check(
            "7g) Local HDR transcoding disabled: --codec h264 --dynamic-range hdr logs note & uses Jellyfin SDR tonemap",
            st_7gm == 200 and st_7gk == 200
            and "local-hls" not in body_7gm.decode("utf-8", errors="replace")
            and "HDR transcoding is currently disabled" in err_7g
            and any(f"/Videos/{HDR_ID}/master.m3u8" in l and "EnableTonemapping=true" in l
                    and "allowVideoStreamCopy=false" in l and "videoBitRate=4000000" in l
                    and "h264-rangetype=SDR" in l for l in lines_7g),
            f"st={st_7gm}/{st_7gk}, err={err_7g!r}, lines={lines_7g}",
        )

        # 7h) HLG Direct HDR still works via Jellyfin stream-copy (no local FFmpeg)
        clear_log()
        p7h = start_relay(
            [URL_HLG, "--port", "18080", "--buffer", "live",
             "--codec", "direct", "--audio-codec", "direct", "--dynamic-range", "hdr"],
            home_key,
        )
        st_hm, _, body_hm = fetch(f"http://127.0.0.1:18080{HLG_MASTER_PATH}")
        st_hmkv, _, _ = fetch("http://127.0.0.1:18080/stream.mkv")
        stop_proc(p7h, signal.SIGINT)
        lines_7h = read_log()
        check(
            "7h) Direct HLG HDR preserves native HDR stream-copy (static=true MKV, mp4/HLG/hvc1 HLS, no local FFmpeg)",
            st_hm == 200 and st_hmkv == 200
            and "local-hls" not in body_hm.decode("utf-8", errors="replace")
            and any(f"/Videos/{HLG_ID}/stream.mkv" in l and "static=true" in l for l in lines_7h)
            and any(f"/Videos/{HLG_ID}/master.m3u8" in l and "allowVideoStreamCopy=true" in l
                    and "HLG" in l and "segmentContainer=mp4" in l and "hevc-codectag=hvc1" in l
                    for l in lines_7h),
            f"st={st_hm}/{st_hmkv}, lines={lines_7h}",
        )

        # ================================================================
        # 8) Disk-Backed Download-Ahead Buffer (v2.4)
        # ================================================================
        # 8a) Lazy HLS prefetch in URL mode (MKV-first VLC M3U -> /media/<Title>.mkv) + completion release
        clear_log()
        p8a = start_relay([URL_NO_KEY, "--port", "18080"], home_key)
        st_vlc_8a, _, body_vlc_8a = fetch("http://127.0.0.1:18080/", ua="VLC/3.0.24")
        txt_vlc_8a = body_vlc_8a.decode("utf-8", errors="replace")
        target_vlc_8a = parse_m3u_target(body_vlc_8a)
        # Trigger lazy DiskHlsBuffer as a TV browser / HLS client would.
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if count_log("/hls1/main/39.ts") >= 1 and count_log("DELETE /Videos/ActiveEncodings") >= 2:
                break
            time.sleep(0.1)
        sdirs_8a = session_dirs(home_key)
        cached_8a = list(sdirs_8a[0].glob("hls/seg_*.ts")) if sdirs_8a else []
        dels_8a = count_log("DELETE /Videos/ActiveEncodings")
        seg_ports_8a = {
            m.group(1)
            for l in read_log()
            if "/hls1/main/" in l
            for m in [re.search(r"PORT=(\d+)", l)]
            if m
        }
        check(
            "8a) URL mode transcoded VLC / -> HLS VOD M3U; HLS prefetch caches 40 segments and releases Jellyfin",
            len(cached_8a) == 40 and dels_8a >= 2
            and st_vlc_8a == 200
            and "#PLAYLIST:Test Movie (2023)" in txt_vlc_8a
            and "#EXTINF:7200,Test Movie (2023)" in txt_vlc_8a
            and target_vlc_8a.endswith(MASTER_PATH),
            f"cached={len(cached_8a)}, dels={dels_8a}, st_vlc={st_vlc_8a}, target={target_vlc_8a!r}",
        )

        # 8n) Upstream & downstream HTTP/1.1 persistent keep-alive reuse
        ka_conn = http.client.HTTPConnection("127.0.0.1", 18080, timeout=10)
        ka_fns = []
        ka_statuses = []
        ka_seg0 = b""
        try:
            for ka_path in (
                "/playlist.m3u",
                MASTER_PATH,
                f"/Videos/{ITEM_ID}/cached-hls/index.m3u8",
                f"/Videos/{ITEM_ID}/cached-hls/seg_00000.ts",
            ):
                ka_conn.request("GET", ka_path, headers={"Connection": "keep-alive"})
                ka_r = ka_conn.getresponse()
                ka_data = ka_r.read()
                ka_statuses.append(ka_r.status)
                if ka_path.endswith("seg_00000.ts"):
                    ka_seg0 = ka_data
                ka_fns.append(ka_conn.sock.fileno() if ka_conn.sock else -1)
        finally:
            ka_conn.close()
        check(
            "8n) HTTP/1.1 keep-alive reuses persistent TCP socket both upstream (40 HLS segs) & downstream (Relay)",
            1 <= len(seg_ports_8a) <= 2
            and ka_statuses == [200, 200, 200, 200]
            and len(set(ka_fns)) == 1 and ka_fns[0] >= 0
            and ka_seg0 == expected_seg(0),
            f"upstream_ports={seg_ports_8a}, statuses={ka_statuses}, fns={ka_fns}",
        )

        # 8b) Instant rewind (zero duplicate upstream requests) + Range 206
        st_m8b, _, body_m8b = fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        txt_m8b = body_m8b.decode("utf-8", errors="replace")
        st_i8b, _, body_i8b = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/index.m3u8")
        txt_i8b = body_i8b.decode("utf-8", errors="replace")
        s0_a = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00000.ts")[2]
        s3_a = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00003.ts")[2]
        s0_b = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00000.ts")[2]
        s1_a = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00001.ts")[2]
        st_r8b, _, body_r8b = fetch(
            f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00002.ts",
            extra_headers={"Range": "bytes=0-3"},
        )
        seg_lines_8b = [l for l in txt_i8b.splitlines() if l.startswith("seg_")]
        once_ok = all(count_log(f"/hls1/main/{k}.ts") == 1 for k in range(4))
        check(
            "8b) Instant rewind serves cached segments from SSD (each fetched once) + Range 206 + API key stripped",
            st_m8b == 200 and "cached-hls/index.m3u8" in txt_m8b
            and "SECRET" not in txt_m8b and "ApiKey" not in txt_m8b
            and st_i8b == 200 and len(seg_lines_8b) == 40 and "#EXT-X-ENDLIST" in txt_i8b
            and s0_a == expected_seg(0) and s3_a == expected_seg(3)
            and s0_b == expected_seg(0) and s1_a == expected_seg(1)
            and st_r8b == 206 and len(body_r8b) == 4 and body_r8b == expected_seg(2)[:4]
            and once_ok,
            f"st_m={st_m8b}, segs={len(seg_lines_8b)}, st_r={st_r8b}, once={once_ok}",
        )

        # 8c) Survives Jellyfin going away + cleanup on stop
        stop_proc(mock, signal.SIGTERM)
        st_off, _, body_off = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00010.ts")
        mock = start_mock(items_fail=False)
        _, err_8c = stop_proc(p8a, signal.SIGINT)
        check(
            "8c) Cached playback survives Jellyfin disconnect; stop removes session cache dir",
            st_off == 200 and body_off == expected_seg(10)
            and not session_dirs(home_key)
            and "Disk buffer complete" in err_8c,
            f"st_off={st_off}, dirs={session_dirs(home_key)}, err_tail={err_8c[-200:]!r}",
        )

        # 8d) Forward-seek priority (slow mock)
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False, extra_env={"MOCK_SEGMENT_DELAY": "0.25"})
        clear_log()
        p8d = start_relay([URL_NO_KEY, "--port", "18080"], home_key)
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        t0_8d = time.monotonic()
        st_30, _, body_30 = fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00030.ts")
        dt_30 = time.monotonic() - t0_8d
        lines_8d = read_log()
        idx30 = next((i for i, l in enumerate(lines_8d) if "/hls1/main/30.ts" in l), -1)
        idx20 = next((i for i, l in enumerate(lines_8d) if "/hls1/main/20.ts" in l), 10**9)
        stop_proc(p8d, signal.SIGINT)
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False)
        check(
            "8d) Forward seek to seg 30 prioritizes seg 30 (<3s, fetched before seg 20)",
            st_30 == 200 and body_30 == expected_seg(30) and dt_30 < 3.0
            and idx30 >= 0 and idx30 < idx20,
            f"st={st_30}, dt={dt_30:.2f}s, idx30={idx30}, idx20={idx20}",
        )

        # 8e) Buffer-ahead cap (1 min = 30 segments of 2s)
        clear_log()
        p8e = start_relay([URL_NO_KEY, "--port", "18080", "--buffer-ahead", "1"], home_key)
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        time.sleep(3.0)
        fetched_before = count_log("/hls1/main/")
        fetch(f"http://127.0.0.1:18080/Videos/{ITEM_ID}/cached-hls/seg_00020.ts")
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and count_log("/hls1/main/") < 40:
            time.sleep(0.1)
        fetched_after = count_log("/hls1/main/")
        _, err_8e = stop_proc(p8e, signal.SIGINT)
        check(
            "8e) --buffer-ahead 1 pauses around 30 segs then resumes to all 40 after playback advances",
            25 <= fetched_before <= 32 and fetched_after == 40 and "Paused" in err_8e,
            f"before={fetched_before}, after={fetched_after}, err={err_8e[-200:]!r}",
        )

        # 8f) fMP4 EXT-X-MAP + live subtitle rendition passthrough
        clear_log()
        p8f = start_relay(
            [URL_HDR, "--port", "18080", "--codec", "direct", "--audio-codec", "aac",
             "--dynamic-range", "hdr", "--subtitle-track", "2"],
            home_key,
        )
        st_mf, _, body_mf = fetch(f"http://127.0.0.1:18080{HDR_MASTER_PATH}")
        txt_mf = body_mf.decode("utf-8", errors="replace")
        st_if, _, body_if = fetch(f"http://127.0.0.1:18080/Videos/{HDR_ID}/cached-hls/index.m3u8")
        txt_if = body_if.decode("utf-8", errors="replace")
        st_initf, _, body_initf = fetch(f"http://127.0.0.1:18080/Videos/{HDR_ID}/cached-hls/init.mp4")
        st_subf, _, body_subf = fetch(f"http://127.0.0.1:18080/Videos/{HDR_ID}/subtitles.m3u8")
        stop_proc(p8f, signal.SIGINT)
        check(
            "8f) fMP4 HLS caches EXT-X-MAP init.mp4 + seg_00000.mp4 and passes subtitle playlist live",
            st_mf == 200 and "cached-hls/index.m3u8" in txt_mf and "TYPE=SUBTITLES" in txt_mf
            and "ApiKey" not in txt_mf
            and st_if == 200 and '#EXT-X-MAP:URI="init.mp4"' in txt_if and "seg_00000.mp4" in txt_if
            and st_initf == 200 and body_initf == b"INITMP4"
            and st_subf == 200 and "subtitles.vtt" in body_subf.decode("utf-8", errors="replace"),
            f"st_mf={st_mf}, st_if={st_if}, st_init={st_initf}, st_sub={st_subf}",
        )

        # 8g) DiskFileBuffer (Direct Play lazy start, VLC M3U -> /media/<Title>.mkv, Range 206 head + tail, full stream, cached rewind)
        clear_log()
        p8g = start_relay(
            [URL_NO_KEY, "--port", "18080", "--preset", "Direct - Original Video & Audio"],
            home_key,
        )
        time.sleep(1.0)
        st_m8g, _, body_m8g = fetch("http://127.0.0.1:18080/", ua="VLC/3.0.24")
        target_8g = parse_m3u_target(body_m8g)
        lazy_ok = count_log("static=true") == 0
        st_h, _, body_h = fetch(target_8g, ua="VLC/3.0.24",
                                extra_headers={"Range": "bytes=0-65535"}) if target_8g else (0, {}, b"")
        tail_start = len(DIRECT_DATA) - 32768
        st_t, _, body_t = fetch(target_8g, ua="VLC/3.0.24",
                                extra_headers={"Range": f"bytes={tail_start}-"}) if target_8g else (0, {}, b"")
        st_full, _, body_full = fetch("http://127.0.0.1:18080/stream.mkv")
        clear_log()
        st_rw, _, body_rw = fetch("http://127.0.0.1:18080/stream.mkv",
                                  extra_headers={"Range": "bytes=1000-2000"})
        rw_upstream = count_log("/stream.mkv")
        _, err_8g = stop_proc(p8g, signal.SIGINT)
        check(
            "8g) DiskFileBuffer starts lazily after VLC M3U, serves Range head/tail/full on /media/<Title>.mkv & 0-upstream rewind",
            st_m8g == 200 and target_8g.endswith("/media/Test%20Movie%20%282023%29.mkv")
            and lazy_ok
            and st_h == 206 and body_h == DIRECT_DATA[:65536]
            and st_t == 206 and body_t == DIRECT_DATA[tail_start:]
            and st_full == 200 and body_full == DIRECT_DATA
            and st_rw == 206 and body_rw == DIRECT_DATA[1000:2001] and rw_upstream == 0
            and "Disk buffer complete" in err_8g,
            f"m8g={st_m8g}/{target_8g!r}, lazy={lazy_ok}, h={st_h}, t={st_t}, full={st_full}/{len(body_full)}, rw={st_rw}/up={rw_upstream}",
        )

        # 8h) Download cap (--download-limit 8 Mbps on ~2.11 MB file -> >= 1.4s)
        clear_log()
        p8h = start_relay(
            [URL_NO_KEY, "--port", "18080", "--preset", "Direct - Original Video & Audio",
             "--download-limit", "8"],
            home_key,
        )
        t0_8h = time.monotonic()
        st_8h, _, body_8h = fetch("http://127.0.0.1:18080/stream.mkv", timeout=25.0)
        dt_8h = time.monotonic() - t0_8h
        stop_proc(p8h, signal.SIGINT)
        check(
            "8h) --download-limit 8 throttles download throughput (>= 1.4s for ~2.1 MB) with intact data",
            st_8h == 200 and body_8h == DIRECT_DATA and dt_8h >= 1.4,
            f"st={st_8h}, dt={dt_8h:.2f}s, len={len(body_8h)}",
        )

        # 8i) Orphan sweep + SIGTERM / SIGHUP cleanup
        cache_root = home_key / ".jellyfin-relay" / "cache"
        dead_dir = cache_root / "session-999999-deadbeef"
        alive_dir = cache_root / f"session-{os.getpid()}-alive000"
        dead_dir.mkdir(parents=True, exist_ok=True)
        alive_dir.mkdir(parents=True, exist_ok=True)
        p8i_1 = start_relay([URL_NO_KEY, "--port", "18080"], home_key)
        dead_swept = not dead_dir.exists()
        alive_kept = alive_dir.exists()
        pid1 = p8i_1.pid
        stop_proc(p8i_1, signal.SIGTERM)
        term_cleaned = not list(cache_root.glob(f"session-{pid1}-*"))
        p8i_2 = start_relay([URL_NO_KEY, "--port", "18080"], home_key)
        pid2 = p8i_2.pid
        stop_proc(p8i_2, signal.SIGHUP)
        hup_cleaned = not list(cache_root.glob(f"session-{pid2}-*"))
        shutil.rmtree(alive_dir, ignore_errors=True)
        check(
            "8i) Startup sweeps dead-PID session caches, keeps live-PID, and SIGTERM/SIGHUP clean up session cache",
            dead_swept and alive_kept and term_cleaned and hup_cleaned,
            f"dead={dead_swept}, alive={alive_kept}, term={term_cleaned}, hup={hup_cleaned}",
        )

        # 8j) --no-buffer live parity
        clear_log()
        p8j = start_relay([URL_NO_KEY, "--port", "18080", "--no-buffer"], home_key)
        st_8jm, _, body_8jm = fetch("http://127.0.0.1:18080/", ua="VLC/3.0.24")
        target_8j = parse_m3u_target(body_8jm)
        st_8j, _, body_8j = fetch(target_8j, ua="VLC/3.0.24") if target_8j else (0, {}, b"")
        no_sdir_8j = not list((home_key / ".jellyfin-relay" / "cache").glob(f"session-{p8j.pid}-*"))
        stop_proc(p8j, signal.SIGINT)
        check(
            "8j) --no-buffer serves live HLS VOD via VLC M3U target with no session cache directory",
            st_8jm == 200 and st_8j == 200 and target_8j.endswith(MASTER_PATH)
            and body_8j.startswith(b"#EXTM3U") and no_sdir_8j,
            f"st_m={st_8jm}, target={target_8j!r}, st={st_8j}, no_dir={no_sdir_8j}",
        )

        # 8k) Non-VOD fallback
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False, extra_env={"MOCK_NON_VOD": "1"})
        clear_log()
        p8k = start_relay([URL_NO_KEY, "--port", "18080"], home_key)
        st_8k, _, body_8k = fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
        txt_8k = body_8k.decode("utf-8", errors="replace")
        _, err_8k = stop_proc(p8k, signal.SIGINT)
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False)
        check(
            "8k) Non-VOD HLS playlist falls back cleanly to live proxy",
            st_8k == 200 and "main.m3u8?" in txt_8k and "cached-hls" not in txt_8k
            and "isn't VOD" in err_8k,
            f"st={st_8k}, txt={txt_8k!r}, err={err_8k[-200:]!r}",
        )

        # 8l) Presets with buffer fields
        home_bp = make_home()
        bpp = home_bp / ".jellyfin-relay" / "presets.json"
        bpp.parent.mkdir(parents=True, exist_ok=True)
        bpp.write_text(json.dumps({
            "api_key": "",
            "default": "Buf",
            "presets": [
                {"name": "Buf", "video_codec": "h264", "buffer": "live",
                 "buffer_ahead_mins": 15, "download_limit_mbps": 10},
            ],
        }), encoding="utf-8")
        r_bp = subprocess.run([sys.executable, APP, "--list-presets"], env=env_for(home_bp),
                              capture_output=True, text=True, timeout=10)
        check(
            "8l) Presets parse buffer/buffer_ahead_mins/download_limit_mbps and display 'live proxy'",
            r_bp.returncode == 0 and "Buf" in r_bp.stdout and "live proxy" in r_bp.stdout,
            f"rc={r_bp.returncode}, out={r_bp.stdout!r}",
        )

        # 8m) v2.5 SDR default on HDR media + Direct Playback 40-char codec param compliance
        clear_log()
        p8m_sdr = start_relay(
            [URL_HDR, "--port", "18080", "--buffer", "live"],
            home_key,
        )
        st_8m_mkv, _, _ = fetch("http://127.0.0.1:18080/stream.mkv")
        st_8m_hls, _, body_8m_hls = fetch(f"http://127.0.0.1:18080{HDR_MASTER_PATH}")
        stop_proc(p8m_sdr, signal.SIGINT)
        lines_8m_sdr = read_log()

        clear_log()
        p8m_dir = start_relay(
            [URL_HDR, "--port", "18080", "--buffer", "live",
             "--preset", "Direct - Original Video & Audio", "--dynamic-range", "hdr"],
            home_key,
        )
        st_8m_dm, _, _ = fetch(f"http://127.0.0.1:18080{HDR_MASTER_PATH}")
        stop_proc(p8m_dir, signal.SIGINT)
        lines_8m_dir = read_log()
        check(
            "8m) Default dynamic range is SDR (tonemaps HDR without --dynamic-range) & Direct HLS passes 40-char codec check",
            st_8m_mkv == 200 and st_8m_hls == 200
            and "local-hls" not in body_8m_hls.decode("utf-8", errors="replace")
            and any(f"/Videos/{HDR_ID}/master.m3u8" in l and "EnableTonemapping=true" in l
                    and "h264-rangetype=SDR" in l and "allowVideoStreamCopy=false" in l for l in lines_8m_sdr)
            and st_8m_dm == 200
            and any(f"/Videos/{HDR_ID}/master.m3u8" in l and "hevc-codectag=hvc1" in l
                    and "aac-audiochannels=6" in l and "DOVIWithEL" in l for l in lines_8m_dir),
            f"sdr={st_8m_mkv}/{st_8m_hls}/{lines_8m_sdr}, dir={st_8m_dm}/{lines_8m_dir}",
        )

        # ================================================================
        # 5) PTY TUI smoke test (Stream 2-option menu + Dynamic range + Buffer)
        # ================================================================
        home_tui = make_home()
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        tui_env = env_for(home_tui, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"})
        p_tui = subprocess.Popen(
            [sys.executable, APP, "--port", "18082"],
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            start_new_session=True, close_fds=True, env=tui_env,
        )
        os.close(slave_fd)
        active_procs.append(p_tui)

        buf_lock = threading.Lock()
        buf_chunks = []

        def reader():
            while True:
                try:
                    data = os.read(master_fd, 4096)
                    if not data:
                        break
                    with buf_lock:
                        buf_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_read = threading.Thread(target=reader, daemon=True)
        t_read.start()

        def get_screen() -> str:
            with buf_lock:
                return strip_ansi("".join(buf_chunks))

        def wait_for(substrings, timeout: float, all_required: bool = False) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                txt = get_screen()
                cond = all(s in txt for s in substrings) if all_required else any(s in txt for s in substrings)
                if cond:
                    return True
                if p_tui.poll() is not None:
                    return False
                time.sleep(0.1)
            return False

        try:
            ok5a = wait_for(
                ["Stream", "Dynamic range", "SDR", "Buffer", "Disk buffer",
                 "SETTINGS", "Jellyfin server", "Jellyfin API key", "Uninstall", "Quit"],
                5.0, all_required=True,
            )
            scr5a = get_screen()
            check(
                "5a) TUI home renders Stream, Dynamic range (SDR), Buffer (Disk buffer), SETTINGS, server, key, Uninstall, Quit",
                ok5a and "Stream URL" not in scr5a,
                f"ok={ok5a}, has_stream_url={'Stream URL' in scr5a}",
            )

            # 5b) Set API key via 'k'
            os.write(master_fd, b"k")
            time.sleep(0.4)
            os.write(master_fd, b"TUIKEY5678")
            time.sleep(0.2)
            os.write(master_fd, b"\r")
            ok5b_ui = wait_for(["Saved Jellyfin API key", "••••••••5678"], 5.0, all_required=True)
            tui_presets = home_tui / ".jellyfin-relay" / "presets.json"
            tui_saved_key = json.loads(tui_presets.read_text(encoding="utf-8")).get("api_key") if tui_presets.exists() else ""
            check("5b) Pressing 'k' in TUI saves API key to presets.json and displays masked key",
                  ok5b_ui and tui_saved_key == "TUIKEY5678",
                  f"ui={ok5b_ui}, saved={tui_saved_key!r}")

            # 5c) Open Stream menu ('u'), check both options, pick Option 2 (Paste Stream URL - HDR movie!)
            os.write(master_fd, b"u")
            ok5c_menu = wait_for(["Paste Stream URL", "Search Jellyfin server"], 5.0, all_required=True)
            time.sleep(0.15)
            os.write(master_fd, b"j")   # move to Option 2: Paste Stream URL
            time.sleep(0.15)
            os.write(master_fd, b"\r")  # Option 2: Paste Stream URL
            time.sleep(0.4)
            os.write(master_fd, URL_HDR.encode("utf-8"))
            time.sleep(0.2)
            os.write(master_fd, b"\r")
            ok5c_load = wait_for(['Loaded "Dune HDR Movie (2024)"', "HDR requires Direct"], 8.0, all_required=True)
            # Pressing 'd' while Video codec is H.264 warns that HDR transcoding is disabled
            os.write(master_fd, b"d")
            ok5c_locked = wait_for(["HDR transcoding is disabled"], 5.0)
            # Cursor is on Video codec (H.264); press 'h' -> Direct, then 'd' -> Direct HDR
            os.write(master_fd, b"h")
            time.sleep(0.2)
            os.write(master_fd, b"d")
            ok5c_hdr = wait_for(["Direct HDR"], 5.0)
            # Switch Video codec back to H.264 ('l') -> auto-resets Dynamic range to SDR
            os.write(master_fd, b"l")
            time.sleep(0.2)
            # Toggle Buffer with 'b' -> Live proxy, then toggle back to Disk buffer
            os.write(master_fd, b"b")
            ok5c_buf = wait_for(["Live proxy"], 5.0)
            os.write(master_fd, b"b")
            time.sleep(0.3)
            tui_saved_srv = json.loads(tui_presets.read_text(encoding="utf-8")).get("server_url") if tui_presets.exists() else ""
            check(
                "5c) Stream Option 1 locks HDR when transcoding ('d' warns), unlocks Direct HDR ('h'+'d'), toggles 'b' & saves server_url",
                ok5c_menu and ok5c_load and ok5c_locked and ok5c_hdr and ok5c_buf
                and tui_saved_srv == "http://127.0.0.1:18096",
                f"menu={ok5c_menu}, load={ok5c_load}, locked={ok5c_locked}, hdr={ok5c_hdr}, buf={ok5c_buf}, saved_srv={tui_saved_srv!r}",
            )

            # 5d) Open Stream menu ('u'), pick default Option 1 (Search Jellyfin server) -> Series -> Season 2 -> Episode
            os.write(master_fd, b"u")
            time.sleep(0.4)
            os.write(master_fd, b"\r")  # Option 1 (default): Search Jellyfin server
            time.sleep(0.4)
            os.write(master_fd, b"Test Show")
            time.sleep(0.2)
            os.write(master_fd, b"\r")
            ok5d_res = wait_for(["seasons & episodes"], 8.0)
            time.sleep(0.2)
            os.write(master_fd, b"\r")  # pick [Series] Test Show (2021)
            ok5d_seasons = wait_for(["Season 2"], 8.0)
            time.sleep(0.2)
            os.write(master_fd, b"j")   # move to Season 2
            time.sleep(0.2)
            os.write(master_fd, b"\r")
            ok5d_ep_list = wait_for(["S02E06 Finale"], 8.0)
            time.sleep(0.2)
            os.write(master_fd, b"\r")  # pick S02E06 Finale
            ok5d_loaded = wait_for(["Search: Test Show - S02E06 Finale"], 8.0)
            check(
                "5d) Stream Option 2 searches server, drills Series -> Season 2 -> Episode & loads tracks",
                ok5d_res and ok5d_seasons and ok5d_ep_list and ok5d_loaded,
                f"res={ok5d_res}, seasons={ok5d_seasons}, ep_list={ok5d_ep_list}, loaded={ok5d_loaded}",
            )

            # 5e) Start streaming the searched episode (buffered mode default)
            clear_log()
            os.write(master_fd, b"s")
            ok5e_ui = wait_for(["STREAMING", "DISK BUFFER", "LIVE BITRATE"], 10.0, all_required=True)
            ok5e_port = wait_port(18082, timeout=5.0)
            st_v, _, body_v = (fetch("http://127.0.0.1:18082/", ua="VLC/3.0.24")
                               if ok5e_port else (0, {}, b""))
            txt_v = body_v.decode("utf-8", errors="replace")
            target_v = parse_m3u_target(body_v)
            st_pl, _, body_pl = fetch("http://127.0.0.1:18082/player") if ok5e_port else (0, {}, b"")
            html_pl = body_pl.decode("utf-8", errors="replace")
            time.sleep(0.7)
            scr_stream = get_screen()
            lines_5e = read_log()
            sdirs_5e = session_dirs(home_tui)
            check(
                "5e) Streams searched episode with DISK BUFFER, LIVE BITRATE, VLC HLS VOD M3U (en-dash), lazy HLS on /player, and AirPlay title",
                ok5e_ui and ok5e_port
                and st_v == 200
                and "#PLAYLIST:Test Show \u2013 S02E06 Finale" in txt_v
                and "#EXTINF:3000,Test Show \u2013 S02E06 Finale" in txt_v
                and target_v.endswith(f"/Videos/{EPISODE_ID}/master.m3u8")
                and st_pl == 200 and "<title>Test Show - S02E06 Finale</title>" in html_pl
                and any(f"/Videos/{EPISODE_ID}/hls1/main/" in l for l in lines_5e)
                and bool(sdirs_5e)
                and "Now" in scr_stream and "Avg" in scr_stream and "Peak" in scr_stream,
                f"ui={ok5e_ui}, port={ok5e_port}, st_v={st_v}, txt_v={txt_v!r}, target_v={target_v!r}, st_pl={st_pl}, dirs={sdirs_5e}",
            )

            # 5f) Stop stream, test 'n' / 'N' next/previous episode stepping, then quit TUI
            os.write(master_fd, b"q")
            deadline = time.monotonic() + 5.0
            dels_tui = []
            while time.monotonic() < deadline:
                dels_tui = [l for l in read_log() if l.startswith("DELETE /Videos/ActiveEncodings")]
                if len(dels_tui) >= 2:
                    break
                time.sleep(0.2)
            ok5f_stopped = wait_for(["Stream stopped"], 5.0)
            mark_next = len(get_screen())
            clear_log()
            os.write(master_fd, b"n")
            deadline_next = time.monotonic() + 8.0
            ok5g_next = False
            while time.monotonic() < deadline_next:
                if ("Epilogue" in get_screen()[mark_next:]
                        and any(EPISODE2_ID in l for l in read_log())):
                    ok5g_next = True
                    break
                time.sleep(0.1)
            time.sleep(0.2)
            mark_prev = len(get_screen())
            clear_log()
            os.write(master_fd, b"N")
            deadline_prev = time.monotonic() + 8.0
            ok5g_prev = False
            while time.monotonic() < deadline_prev:
                diff_prev = get_screen()[mark_prev:]
                if ("Finale" in diff_prev and "press n for next ep" in diff_prev
                        and any(EPISODE_ID in l for l in read_log())):
                    ok5g_prev = True
                    break
                time.sleep(0.1)
            time.sleep(0.3)
            os.write(master_fd, b"q")
            try:
                rc_tui = p_tui.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_tui = -999
            screen_all = get_screen()
            check(
                "5f) Pressing 'q' stops stream (>=2 DELETEs, cache removed), 'n'/'N' steps episodes, second 'q' exits cleanly",
                len(dels_tui) >= 2 and ok5f_stopped and ok5g_next and ok5g_prev
                and rc_tui == 0 and "Traceback" not in screen_all
                and not session_dirs(home_tui),
                f"dels={len(dels_tui)}, stopped={ok5f_stopped}, next={ok5g_next}, prev={ok5g_prev}, rc={rc_tui}, dirs={session_dirs(home_tui)}, tail={screen_all[-300:]!r}",
            )
        finally:
            try:
                os.close(master_fd)
            except OSError:
                pass
            t_read.join(timeout=1.0)

        # ================================================================
        # 9) Google Cast (CORS, CASTV2 codec, dns-sd parser, headless & TUI)
        # ================================================================
        # 9a) CORS & OPTIONS preflight on Relay (+ /subtitles.vtt route)
        clear_log()
        home_cors = make_home()
        p_cors = start_relay(
            [URL_NO_KEY, "--api-key", "CORSKEY1",
             "--subtitle-track", "3", "--port", "18086"],
            home_cors, port=18086,
        )
        try:
            ok9a_port = True
            opt_conn = http.client.HTTPConnection("127.0.0.1", 18086, timeout=5)
            opt_conn.request("OPTIONS", f"{MASTER_PATH}", headers={
                "Origin": "https://www.gstatic.com",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Range",
            })
            opt_r = opt_conn.getresponse()
            opt_hdrs = {k.lower(): v for k, v in opt_r.getheaders()}
            opt_r.read()
            opt_conn.close()
            st_m, h_m, _ = fetch(f"http://127.0.0.1:18086{MASTER_PATH}") if ok9a_port else (0, {}, b"")
            st_i, h_i, _ = fetch(f"http://127.0.0.1:18086/Videos/{ITEM_ID}/cached-hls/index.m3u8") if ok9a_port else (0, {}, b"")
            st_s, h_s, _ = fetch(f"http://127.0.0.1:18086/Videos/{ITEM_ID}/cached-hls/seg_00000.ts") if ok9a_port else (0, {}, b"")
            st_vtt, h_vtt, b_vtt = fetch(f"http://127.0.0.1:18086/Videos/{ITEM_ID}/subtitles.vtt") if ok9a_port else (0, {}, b"")
            h_m = {k.lower(): v for k, v in h_m.items()}
            h_i = {k.lower(): v for k, v in h_i.items()}
            h_s = {k.lower(): v for k, v in h_s.items()}
            h_vtt = {k.lower(): v for k, v in h_vtt.items()}
            check(
                "9a) Relay returns CORS headers + 204 OPTIONS preflight on manifests, segments & subtitles.vtt",
                ok9a_port
                and opt_r.status == 204
                and opt_hdrs.get("access-control-allow-origin") == "*"
                and "OPTIONS" in (opt_hdrs.get("access-control-allow-methods") or "")
                and "Range" in (opt_hdrs.get("access-control-allow-headers") or "")
                and st_m == 200 and h_m.get("access-control-allow-origin") == "*"
                and st_i == 200 and h_i.get("access-control-allow-origin") == "*"
                and st_s == 200 and h_s.get("access-control-allow-origin") == "*"
                and st_vtt == 200 and h_vtt.get("access-control-allow-origin") == "*"
                and b"WEBVTT" in b_vtt,
                f"opt={opt_r.status}/{opt_hdrs}, m={st_m}/{h_m.get('access-control-allow-origin')}, "
                f"i={st_i}/{h_i.get('access-control-allow-origin')}, s={st_s}/{h_s.get('access-control-allow-origin')}, "
                f"vtt={st_vtt}/{h_vtt.get('access-control-allow-origin')}",
            )
        finally:
            stop_proc(p_cors)

        # 9b) CASTV2 protobuf codec, dns-sd TXT parser & Cast target parser
        spec_mod = importlib.util.spec_from_file_location("jf_relay_v28_mod", APP)
        assert spec_mod and spec_mod.loader
        jf_mod = importlib.util.module_from_spec(spec_mod)
        sys.modules["jf_relay_v28_mod"] = jf_mod
        spec_mod.loader.exec_module(jf_mod)
        sample_pl = {"type": "LOAD", "title": "Ελληνικά — 4K", "pad": "x" * 200}
        wire = jf_mod.encode_cast_message("sender-1", "receiver-0", jf_mod.CAST_NS_MEDIA, sample_pl)
        wire_len = struct.unpack(">I", wire[:4])[0]
        # Append unknown fields of wire types 0, 1, 2, 5 to verify forward compatibility
        extra = b"\x50\x01\x59" + (b"\x00" * 8) + b"\x62\x02hi\x6d" + (b"\x00" * 4)
        decoded = jf_mod.decode_cast_message(wire[4:] + extra)
        txt_parsed = jf_mod._parse_dnssd_txt(
            r"id=abc123 fn=Caf\195\169\ TV md=Chromecast\ Ultra ca=198661"
        )
        txt_audio = jf_mod._parse_dnssd_txt(r"fn=Speaker ca=198660")
        t_v4 = jf_mod.parse_cast_target("192.168.1.50")
        t_v4p = jf_mod.parse_cast_target("192.168.1.50:8010")
        t_v6p = jf_mod.parse_cast_target("[::1]:18009")
        bad_targets = 0
        for bad in ("", "http://192.168.1.50", "192.168.1.50:99999", "bad host"):
            try:
                jf_mod.parse_cast_target(bad)
            except ValueError:
                bad_targets += 1
        check(
            "9b) CASTV2 codec (Unicode + multi-byte varint + unknown fields), dns-sd TXT & target parser",
            wire_len == len(wire) - 4
            and decoded["source_id"] == "sender-1"
            and decoded["destination_id"] == "receiver-0"
            and decoded["namespace"] == jf_mod.CAST_NS_MEDIA
            and decoded["payload"] == sample_pl
            and txt_parsed.get("fn") == "Café TV"
            and txt_parsed.get("md") == "Chromecast Ultra"
            and bool(int(txt_parsed["ca"]) & 1) is True
            and bool(int(txt_audio["ca"]) & 1) is False
            and (t_v4.host, t_v4.port) == ("192.168.1.50", 8009)
            and (t_v4p.host, t_v4p.port) == ("192.168.1.50", 8010)
            and (t_v6p.host, t_v6p.port) == ("::1", 18009)
            and bad_targets == 4,
            f"decoded={decoded}, txt={txt_parsed}, bad={bad_targets}",
        )

        # 9c) Headless Google Cast (TS HLS + disk buffer + CORS probe + clean STOP)
        mock_cast = MockCastReceiver(port=18009)
        try:
            clear_log()
            mock_cast.clear()
            home_c1 = make_home()
            p_c1 = start_relay(
                [URL_NO_KEY, "--api-key", "CASTKEY1",
                 "--mode", "cast", "--cast-device", "127.0.0.1:18009", "--port", "18087"],
                home_c1, port=18087,
            )
            err_c1 = ""
            try:
                deadline = time.monotonic() + 12.0
                load_msg = None
                while time.monotonic() < deadline:
                    with mock_cast.lock:
                        loads = [m for m in mock_cast.messages if m["payload"].get("type") == "LOAD"]
                        if loads and any(p["method"] == "GET" and "seg_00000" in p["url"] for p in mock_cast.probes):
                            load_msg = loads[0]
                            break
                    time.sleep(0.1)
                with mock_cast.lock:
                    msgs_c1 = list(mock_cast.messages)
                    probes_c1 = list(mock_cast.probes)
                seq_types = [(m["destination_id"], m["payload"].get("type")) for m in msgs_c1]
                launch_ok = any(m["payload"].get("type") == "LAUNCH" and m["payload"].get("appId") == "CC1AD845"
                                for m in msgs_c1)
                idx_conn_r = next((i for i, x in enumerate(seq_types) if x == ("receiver-0", "CONNECT")), -1)
                idx_launch = next((i for i, x in enumerate(seq_types) if x == ("receiver-0", "LAUNCH")), -1)
                idx_conn_a = next((i for i, x in enumerate(seq_types) if x == ("app-1", "CONNECT")), -1)
                idx_load = next((i for i, x in enumerate(seq_types) if x == ("app-1", "LOAD")), -1)
                media_c1 = (load_msg["payload"].get("media") or {}) if load_msg else {}
                opt_ok_c1 = any(p["method"] == "OPTIONS" and p["status"] == 204 and p["acao"] == "*" for p in probes_c1)
                seg_ok_c1 = any(p["method"] == "GET" and "seg_00000.ts" in p["url"]
                                and p["status"] == 200 and p["acao"] == "*" for p in probes_c1)
            finally:
                _, err_c1 = stop_proc(p_c1)
            time.sleep(0.3)
            with mock_cast.lock:
                stop_sent_c1 = any(m["payload"].get("type") == "STOP" for m in mock_cast.messages)
            dels_c1 = [l for l in read_log() if l.startswith("DELETE /Videos/ActiveEncodings")]
            check(
                "9c) Headless Google Cast runs CONNECT->LAUNCH(CC1AD845)->CONNECT->LOAD (ts/mpeg2_ts HLS), CORS ok, clean STOP",
                load_msg is not None and launch_ok
                and 0 <= idx_conn_r < idx_launch < idx_conn_a < idx_load
                and media_c1.get("contentType") == "application/x-mpegurl"
                and media_c1.get("hlsSegmentFormat") == "ts"
                and media_c1.get("hlsVideoSegmentFormat") == "mpeg2_ts"
                and (media_c1.get("metadata") or {}).get("title") == "Test Movie (2023)"
                and opt_ok_c1 and seg_ok_c1
                and stop_sent_c1 and len(dels_c1) >= 2 and not session_dirs(home_c1),
                f"seq={seq_types[:8]}, media={media_c1}, opt={opt_ok_c1}, seg={seg_ok_c1}, "
                f"stop={stop_sent_c1}, dels={len(dels_c1)}, dirs={session_dirs(home_c1)}, err={err_c1!r}",
            )

            # 9d) Direct HDR fMP4 Google Cast + WebVTT sidecar subtitle + auto --mode cast
            clear_log()
            mock_cast.clear()
            home_c2 = make_home()
            p_c2 = start_relay(
                [URL_HDR, "--api-key", "CASTKEY2",
                 "--cast-device", "127.0.0.1:18009", "--codec", "direct",
                 "--dynamic-range", "hdr", "--subtitle-track", "2", "--port", "18088"],
                home_c2, port=18088,
            )
            try:
                deadline = time.monotonic() + 12.0
                load_hdr = None
                while time.monotonic() < deadline:
                    with mock_cast.lock:
                        loads = [m for m in mock_cast.messages if m["payload"].get("type") == "LOAD"]
                        if loads and any(p["method"] == "GET" and p["url"].endswith("/subtitles.vtt")
                                         for p in mock_cast.probes):
                            load_hdr = loads[0]
                            break
                    time.sleep(0.1)
                with mock_cast.lock:
                    probes_c2 = list(mock_cast.probes)
                media_c2 = (load_hdr["payload"].get("media") or {}) if load_hdr else {}
                tracks_c2 = media_c2.get("tracks") or []
                vtt_probe = next((p for p in probes_c2
                                  if p["method"] == "GET" and p["url"].endswith("/subtitles.vtt")), None)
            finally:
                stop_proc(p_c2)
            time.sleep(0.3)
            with mock_cast.lock:
                stop_sent_c2 = any(m["payload"].get("type") == "STOP" for m in mock_cast.messages)
            check(
                "9d) Direct HDR fMP4 Cast auto-enables --mode cast, sends lowercase fmp4 + WebVTT track & CORS ok",
                load_hdr is not None
                and media_c2.get("hlsSegmentFormat") == "fmp4"
                and media_c2.get("hlsVideoSegmentFormat") == "fmp4"
                and load_hdr["payload"].get("activeTrackIds") == [1]
                and len(tracks_c2) == 1
                and tracks_c2[0].get("trackContentId", "").endswith(f"/Videos/{HDR_ID}/subtitles.vtt")
                and vtt_probe is not None and vtt_probe["status"] == 200
                and vtt_probe["acao"] == "*" and b"WEBVTT" in vtt_probe["body"]
                and stop_sent_c2 and not session_dirs(home_c2),
                f"media={media_c2}, vtt={bool(vtt_probe)}, stop={stop_sent_c2}, dirs={session_dirs(home_c2)}",
            )

            # 9e) Interactive TUI Google Cast remote controls (PTY)
            clear_log()
            mock_cast.clear()
            home_c3 = make_home()
            subprocess.run([sys.executable, APP, "--set-api-key", "CASTUI99"],
                           env=env_for(home_c3), capture_output=True, text=True, timeout=10, check=True)
            m_fd, s_fd = pty.openpty()
            fcntl.ioctl(s_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 100, 0, 0))
            p_c3 = subprocess.Popen(
                [sys.executable, APP, "--mode", "cast", "--cast-device", "127.0.0.1:18009",
                 "--port", "18089"],
                env=env_for(home_c3, {"TERM": "xterm-256color"}),
                stdin=s_fd, stdout=s_fd, stderr=s_fd, close_fds=True,
            )
            active_procs.append(p_c3)
            os.close(s_fd)
            c3_chunks = []
            c3_lock = threading.Lock()

            def c3_reader():
                while True:
                    try:
                        data = os.read(m_fd, 4096)
                        if not data:
                            break
                        with c3_lock:
                            c3_chunks.append(data.decode("utf-8", errors="ignore"))
                    except OSError:
                        break

            t_c3 = threading.Thread(target=c3_reader, daemon=True)
            t_c3.start()

            def c3_screen() -> str:
                with c3_lock:
                    return strip_ansi("".join(c3_chunks))

            def c3_wait(subs, timeout=8.0, all_req=False) -> bool:
                dl = time.monotonic() + timeout
                while time.monotonic() < dl:
                    txt = c3_screen()
                    ok = all(s in txt for s in subs) if all_req else any(s in txt for s in subs)
                    if ok:
                        return True
                    if p_c3.poll() is not None:
                        return False
                    time.sleep(0.1)
                return False

            def c3_wait_msg(pred, timeout=5.0) -> bool:
                dl = time.monotonic() + timeout
                while time.monotonic() < dl:
                    with mock_cast.lock:
                        if any(pred(m) for m in mock_cast.messages):
                            return True
                    time.sleep(0.1)
                return False

            try:
                ok_home = c3_wait(["Google Cast", "127.0.0.1:18009"], 5.0, all_req=True)
                os.write(m_fd, b"u")
                time.sleep(0.3)
                os.write(m_fd, b"j")
                time.sleep(0.15)
                os.write(m_fd, b"\r")  # Paste Stream URL
                time.sleep(0.3)
                os.write(m_fd, URL_NO_KEY.encode("utf-8"))
                time.sleep(0.2)
                os.write(m_fd, b"\r")
                ok_loaded = c3_wait(['Loaded "Test Movie (2023)"'], 8.0)
                os.write(m_fd, b"s")
                ok_playing = c3_wait(["GOOGLE CAST", "PLAYING"], 12.0, all_req=True)
                os.write(m_fd, b" ")
                ok_pause = c3_wait_msg(lambda m: m["payload"].get("type") == "PAUSE") and c3_wait(["PAUSED"], 5.0)
                os.write(m_fd, b" ")
                ok_resume = c3_wait_msg(lambda m: m["payload"].get("type") == "PLAY")
                os.write(m_fd, b"\x1bOC")
                ok_seek = c3_wait_msg(lambda m: m["payload"].get("type") == "SEEK"
                                      and m["payload"].get("currentTime", 0) >= 10)
                os.write(m_fd, b"+")
                ok_vol = c3_wait_msg(lambda m: m["payload"].get("type") == "SET_VOLUME"
                                     and abs((m["payload"].get("volume") or {}).get("level", -1) - 0.6) < 0.01)
                os.write(m_fd, b"m")
                ok_mute = c3_wait_msg(lambda m: m["payload"].get("type") == "SET_VOLUME"
                                      and (m["payload"].get("volume") or {}).get("muted") is True)
                os.write(m_fd, b"q")
                ok_stop_msg = c3_wait_msg(lambda m: m["payload"].get("type") == "STOP")
                ok_stopped = c3_wait(["Stream stopped"], 5.0)
                time.sleep(0.2)
                os.write(m_fd, b"q")
                try:
                    rc_c3 = p_c3.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    rc_c3 = -999
                scr_c3 = c3_screen()
                check(
                    "9e) TUI Google Cast remote controls (Space pause/play, Right seek, + vol, m mute, q stop)",
                    ok_home and ok_loaded and ok_playing and ok_pause and ok_resume
                    and ok_seek and ok_vol and ok_mute and ok_stop_msg and ok_stopped
                    and rc_c3 == 0 and "Traceback" not in scr_c3 and not session_dirs(home_c3),
                    f"home={ok_home}, loaded={ok_loaded}, playing={ok_playing}, pause={ok_pause}, "
                    f"resume={ok_resume}, seek={ok_seek}, vol={ok_vol}, mute={ok_mute}, "
                    f"stop={ok_stop_msg}, stopped={ok_stopped}, rc={rc_c3}, dirs={session_dirs(home_c3)}",
                )
                # 10c checks TUI Cast pre-buffer + Audio channels labels directly from scr_c3
                ok_10c_tui = ("Cast pre-buffer" in scr_c3 and "20s" in scr_c3
                              and "Audio channels" in scr_c3 and "2.0 Stereo" in scr_c3)
            finally:
                try:
                    os.close(m_fd)
                except OSError:
                    pass
                t_c3.join(timeout=1.0)

            # ================================================================
            # 10) v2.9 Lossy audio codecs & surround/subwoofer layouts ({2,5,7}.{1,2})
            # ================================================================
            # 10a) Unit tests for parsers, channel/bitrate clamping, and .2 dual-sub notes
            bad_audio = 0
            for fn, val in (
                (jf_mod.parse_audio_codec, "flac"),
                (jf_mod.parse_audio_channels, "4.1"),
                (jf_mod.parse_audio_bitrate, "2000"),
                (jf_mod.parse_cast_prebuffer, "301"),
            ):
                try:
                    fn(val)
                except ValueError:
                    bad_audio += 1
            ch_checks = (
                jf_mod.resolve_audio_channels("aac", "2.0") == (2, None)
                and jf_mod.resolve_audio_channels("aac", "2.1") == (3, None)
                and jf_mod.resolve_audio_channels("aac", "2.2") == (3, None)
                and jf_mod.resolve_audio_channels("aac", "5.1") == (6, None)
                and jf_mod.resolve_audio_channels("aac", "5.2") == (6, None)
                and jf_mod.resolve_audio_channels("aac", "7.1") == (8, None)
                and jf_mod.resolve_audio_channels("aac", "7.2") == (8, None)
                and jf_mod.resolve_audio_channels("ac3", "5.1") == (6, None)
                and jf_mod.resolve_audio_channels("ac3", "7.1")[0] == 6
                and jf_mod.resolve_audio_channels("eac3", "7.2")[0] == 6
                and jf_mod.resolve_audio_channels("opus", "2.1")[0] == 6
                and jf_mod.resolve_audio_channels("opus", "7.2") == (8, None)
                and jf_mod.resolve_audio_channels("mp3", "5.1")[0] == 2
            )
            br_checks = (
                jf_mod.effective_audio_bitrate("mp3", 448_000) == 320_000
                and jf_mod.effective_audio_bitrate("ac3", 768_000) == 640_000
                and jf_mod.effective_audio_bitrate("eac3", 768_000) == 768_000
                and jf_mod.effective_audio_bitrate("opus", 768_000) == 768_000
                and jf_mod.effective_audio_bitrate("aac", 768_000) == 768_000
            )
            s_52 = jf_mod.StreamSettings(audio_codec="eac3", audio_channels="5.2", audio_bitrate=640_000)
            check(
                "10a) Audio codecs, {2,5,7}.{1,2} layouts, dual-sub LFE note, bitrate/channel caps & prebuffer parser",
                jf_mod.parse_audio_codec("dd+") == "eac3"
                and jf_mod.parse_audio_codec("AC-3") == "ac3"
                and jf_mod.parse_audio_codec("opus") == "opus"
                and jf_mod.parse_audio_codec("mp3") == "mp3"
                and jf_mod.parse_audio_channels("7.2") == "7.2"
                and jf_mod.parse_audio_bitrate("768") == 768_000
                and jf_mod.parse_cast_prebuffer("20s") == 20
                and jf_mod.parse_cast_prebuffer("immediate") == 0
                and bad_audio == 4 and ch_checks and br_checks
                and "dual-sub AVR splits .1" in s_52.audio_summary(),
                f"bad={bad_audio}, ch={ch_checks}, br={br_checks}, sum={s_52.audio_summary()!r}",
            )

            # 10b) End-to-end Jellyfin query params for eac3 5.2, opus 7.2, ac3 2.1 (cap), and mp3 (stereo + cap)
            audio_cases = [
                (["--audio-codec", "eac3", "--audio-channels", "5.2", "--audio-bitrate", "640", "--port", "18092"],
                 18092, ("audioCodec=eac3", "audioChannels=6", "transcodingMaxAudioChannels=6",
                         "audioBitRate=640000", "segmentContainer=mp4")),
                (["--audio-codec", "opus", "--audio-channels", "7.2", "--audio-bitrate", "512", "--port", "18093"],
                 18093, ("audioCodec=opus", "audioChannels=8", "transcodingMaxAudioChannels=8",
                         "audioBitRate=512000", "segmentContainer=mp4")),
                (["--audio-codec", "ac3", "--audio-channels", "2.1", "--audio-bitrate", "768", "--port", "18094"],
                 18094, ("audioCodec=ac3", "audioChannels=3", "transcodingMaxAudioChannels=3",
                         "audioBitRate=640000", "segmentContainer=mp4")),
                (["--audio-codec", "mp3", "--audio-channels", "5.1", "--audio-bitrate", "448", "--port", "18095"],
                 18095, ("audioCodec=mp3", "audioChannels=2", "transcodingMaxAudioChannels=2",
                         "audioBitRate=320000", "segmentContainer=ts")),
            ]
            ok_10b = True
            detail_10b = []
            for extra_args, port_a, expected in audio_cases:
                clear_log()
                home_a = make_home()
                p_a = start_relay(
                    [URL_NO_KEY, "--api-key", "AUDKEY1", "--buffer", "live", *extra_args],
                    home_a, port=port_a,
                )
                try:
                    fetch(f"http://127.0.0.1:{port_a}{MASTER_PATH}")
                    lines_a = [l for l in read_log() if f"/Videos/{ITEM_ID}/master.m3u8" in l]
                finally:
                    stop_proc(p_a)
                matched = any(all(tok in l for tok in expected) for l in lines_a)
                if not matched:
                    ok_10b = False
                detail_10b.append((port_a, matched, lines_a[:1]))
            check(
                "10b) Jellyfin HLS query params for eac3 5.2, opus 7.2, ac3 2.1 (640k cap) & mp3 (2.0/320k cap)",
                ok_10b,
                f"cases={detail_10b}",
            )

            # 10c) Presets + TUI display for v2.9 audio & Cast pre-buffer
            home_pr = make_home()
            pr_path = home_pr / ".jellyfin-relay" / "presets.json"
            pr_path.parent.mkdir(parents=True, exist_ok=True)
            pr_path.write_text(json.dumps({
                "default": "SurroundCast",
                "presets": [{
                    "name": "SurroundCast",
                    "resolution": "1080p",
                    "video_codec": "h264",
                    "video_bitrate_mbps": 8,
                    "audio_codec": "eac3",
                    "audio_channels": "5.2",
                    "audio_bitrate_kbps": 640,
                    "cast_prebuffer_secs": 30,
                }],
            }), encoding="utf-8")
            r_pr = subprocess.run([sys.executable, APP, "--list-presets"],
                                  env=env_for(home_pr), capture_output=True, text=True, timeout=10)
            check(
                "10c) Presets parse audio_channels/eac3/cast_prebuffer_secs & TUI shows Cast pre-buffer + Audio channels",
                r_pr.returncode == 0
                and "640 kbps E-AC-3 5.2" in r_pr.stdout
                and "cast prebuf 30s" in r_pr.stdout
                and ok_10c_tui,
                f"rc={r_pr.returncode}, out={r_pr.stdout!r}, tui={ok_10c_tui}",
            )

            # ================================================================
            # 11) v2.10 Mode compatibility restrictions & Terminal AirPlay
            # ================================================================
            # 11a) Unit tests for classify_cast_model, mode_constraints & sanitize_settings_for_mode
            s_cast_bad = jf_mod.StreamSettings(video_codec="hevc", resolution="4K",
                                               audio_codec="opus", audio_channels="7.2")
            legacy_dev = jf_mod.CastDevice(name="Old CC", host="192.168.1.10", model="Chromecast")
            hd_dev = jf_mod.CastDevice(name="CC HD", host="192.168.1.11", model="Chromecast HD")
            notes_legacy = jf_mod.sanitize_settings_for_mode(s_cast_bad, "cast", legacy_dev)
            s_ap_bad = jf_mod.StreamSettings(audio_codec="mp3", audio_channels="2.1")
            notes_ap = jf_mod.sanitize_settings_for_mode(s_ap_bad, "airplay")
            s_url_ok = jf_mod.StreamSettings(audio_codec="opus", audio_channels="7.2")
            notes_url = jf_mod.sanitize_settings_for_mode(s_url_ok, "url")
            check(
                "11a) Cast/AirPlay restrictions clamp unsupported codecs/channels & legacy Chromecast caps to 1080p H.264",
                jf_mod.classify_cast_model("Chromecast") == "legacy_1080p_h264"
                and jf_mod.classify_cast_model("Chromecast HD") == "hd_1080p"
                and jf_mod.classify_cast_model("Chromecast Ultra") == "modern"
                and jf_mod.classify_cast_model("") == "modern"
                and (s_cast_bad.video_codec, s_cast_bad.resolution, s_cast_bad.dynamic_range,
                     s_cast_bad.audio_codec, s_cast_bad.audio_channels) == ("h264", "1080p", "sdr", "aac", "5.2")
                and len(notes_legacy) >= 4
                and (s_ap_bad.audio_codec, s_ap_bad.audio_channels) == ("aac", "2.0")
                and len(notes_ap) == 2
                and (s_url_ok.audio_codec, s_url_ok.audio_channels) == ("opus", "7.2")
                and notes_url == []
                and jf_mod.mode_constraints("cast", hd_dev)["resolutions"] == ["720p", "1080p"],
                f"legacy={(s_cast_bad, notes_legacy)}, ap={(s_ap_bad, notes_ap)}, url={notes_url}",
            )

            # 11b) End-to-end Jellyfin query params obey Cast & AirPlay whitelists + H.264 level
            mock_ap = MockAirPlay1Receiver(port=17000)
            try:
                clear_log()
                mock_cast.clear()
                home_r1 = make_home()
                p_r1 = start_relay(
                    [URL_NO_KEY, "--api-key", "RESTR1", "--mode", "cast",
                     "--cast-device", "127.0.0.1:18009", "--cast-prebuffer", "0",
                     "--audio-codec", "opus", "--audio-channels", "7.2", "--port", "18097"],
                    home_r1, port=18097,
                )
                try:
                    dl = time.monotonic() + 8.0
                    while time.monotonic() < dl:
                        if any(f"/Videos/{ITEM_ID}/master.m3u8" in l for l in read_log()):
                            break
                        time.sleep(0.05)
                    lines_r1 = [l for l in read_log() if f"/Videos/{ITEM_ID}/master.m3u8" in l]
                finally:
                    stop_proc(p_r1)

                clear_log()
                mock_cast.clear()
                home_r2 = make_home()
                p_r2 = start_relay(
                    [URL_NO_KEY, "--api-key", "RESTR2", "--mode", "cast",
                     "--cast-device", "127.0.0.1:18009", "--cast-prebuffer", "0",
                     "--codec", "direct", "--audio-codec", "direct", "--port", "18098"],
                    home_r2, port=18098,
                )
                try:
                    dl = time.monotonic() + 8.0
                    while time.monotonic() < dl:
                        if any(f"/Videos/{ITEM_ID}/master.m3u8" in l for l in read_log()):
                            break
                        time.sleep(0.05)
                    lines_r2 = [l for l in read_log() if f"/Videos/{ITEM_ID}/master.m3u8" in l]
                finally:
                    stop_proc(p_r2)

                clear_log()
                mock_ap.clear()
                home_r3 = make_home()
                p_r3 = start_relay(
                    [URL_NO_KEY, "--api-key", "RESTR3", "--airplay-device", "127.0.0.1:17000",
                     "--cast-prebuffer", "0", "--codec", "direct", "--audio-codec", "direct",
                     "--port", "18099"],
                    home_r3, port=18099,
                )
                try:
                    dl = time.monotonic() + 8.0
                    while time.monotonic() < dl:
                        if any(f"/Videos/{ITEM_ID}/master.m3u8" in l for l in read_log()):
                            break
                        time.sleep(0.05)
                    lines_r3 = [l for l in read_log() if f"/Videos/{ITEM_ID}/master.m3u8" in l]
                finally:
                    stop_proc(p_r3)

                check(
                    "11b) Headless Cast & AirPlay enforce safe HLS codec whitelists + H.264 profile/level",
                    any("audioCodec=aac" in l and "audioChannels=6" in l
                        and "h264-profile=high%2Cmain%2Cbaseline" in l and "h264-level=51" in l
                        for l in lines_r1)
                    and any("audioCodec=aac%2Cac3%2Ceac3" in l and "opus" not in l and "alac" not in l
                            for l in lines_r2)
                    and any("audioCodec=aac%2Cac3%2Ceac3%2Calac" in l and "opus" not in l
                            for l in lines_r3),
                    f"r1={lines_r1[:1]}, r2={lines_r2[:1]}, r3={lines_r3[:1]}",
                )

                # 11c) AirPlay target parser, TXT parsing & airplay_credentials persistence
                ap_v4 = jf_mod.parse_airplay_target("192.168.1.20")
                ap_v4p = jf_mod.parse_airplay_target("192.168.1.20:7010")
                ap_v6p = jf_mod.parse_airplay_target("[::1]:17000")
                bad_ap = 0
                for bad in ("", "http://192.168.1.20", "192.168.1.20:99999", "bad host"):
                    try:
                        jf_mod.parse_airplay_target(bad)
                    except ValueError:
                        bad_ap += 1
                home_ap_cred = make_home()
                pstore = jf_mod.PresetStore(home_ap_cred / "presets.json")
                pstore.set_airplay_credential("AA:BB:CC:DD:EE:FF", "CRED1234")
                pstore2 = jf_mod.PresetStore(home_ap_cred / "presets.json")
                ap_txt = jf_mod._parse_dnssd_txt(r"deviceid=AA:BB:CC:DD:EE:FF model=AppleTV6,2 srcvers=377.40.00")
                check(
                    "11c) AirPlay target parser, dns-sd TXT parsing & presets.json airplay_credentials persistence",
                    (ap_v4.host, ap_v4.port) == ("192.168.1.20", 7000)
                    and (ap_v4p.host, ap_v4p.port) == ("192.168.1.20", 7010)
                    and (ap_v6p.host, ap_v6p.port) == ("::1", 17000)
                    and bad_ap == 4
                    and pstore2.get_airplay_credential("AA:BB:CC:DD:EE:FF") == "CRED1234"
                    and ap_txt.get("model") == "AppleTV6,2",
                    f"bad_ap={bad_ap}, cred={pstore2.get_airplay_credential('AA:BB:CC:DD:EE:FF')!r}, txt={ap_txt}",
                )

                # 11d) End-to-end headless Terminal AirPlay 1 (POST /play, manifest probe, plist poll, POST /stop)
                clear_log()
                mock_ap.clear()
                home_ap1 = make_home()
                p_ap1 = start_relay(
                    [URL_NO_KEY, "--api-key", "APKEY1", "--airplay-device", "127.0.0.1:17000",
                     "--port", "18100"],
                    home_ap1, port=18100,
                )
                try:
                    dl = time.monotonic() + 10.0
                    play_req = None
                    while time.monotonic() < dl:
                        with mock_ap.lock:
                            plays = [r for r in mock_ap.requests if r["path"].startswith("/play") and r["method"] == "POST"]
                            if plays and len(mock_ap.probes) >= 2:
                                play_req = plays[0]
                                break
                        time.sleep(0.05)
                    # Let one /playback-info poll occur
                    time.sleep(2.2)
                    with mock_ap.lock:
                        reqs_ap1 = list(mock_ap.requests)
                        probes_ap1 = list(mock_ap.probes)
                finally:
                    stop_proc(p_ap1)
                time.sleep(0.2)
                with mock_ap.lock:
                    stop_ap1 = any(r["method"] == "POST" and r["path"].startswith("/stop") for r in mock_ap.requests)
                polled_info = any(r["method"] == "GET" and r["path"].startswith("/playback-info") for r in reqs_ap1)
                check(
                    "11d) Headless Terminal AirPlay 1 sends POST /play, fetches HLS, polls plist & sends POST /stop",
                    play_req is not None
                    and "Content-Location: http://" in play_req["body"]
                    and f":18100{MASTER_PATH}" in play_req["body"]
                    and len(probes_ap1) >= 2 and all(p["status"] == 200 for p in probes_ap1[:2])
                    and polled_info and stop_ap1 and not session_dirs(home_ap1),
                    f"play={play_req}, probes={len(probes_ap1)}, poll={polled_info}, stop={stop_ap1}, dirs={session_dirs(home_ap1)}",
                )

                # 11e) Interactive PTY TUI Terminal AirPlay remote controls
                clear_log()
                mock_ap.clear()
                home_ap2 = make_home()
                subprocess.run([sys.executable, APP, "--set-api-key", "APUI99"],
                               env=env_for(home_ap2), capture_output=True, text=True, timeout=10, check=True)
                ma_fd, sa_fd = pty.openpty()
                fcntl.ioctl(sa_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 36, 100, 0, 0))
                p_ap2 = subprocess.Popen(
                    [sys.executable, APP, "--mode", "airplay", "--airplay-device", "127.0.0.1:17000",
                     "--cast-prebuffer", "0", "--port", "18101"],
                    env=env_for(home_ap2, {"TERM": "xterm-256color"}),
                    stdin=sa_fd, stdout=sa_fd, stderr=sa_fd, close_fds=True,
                )
                active_procs.append(p_ap2)
                os.close(sa_fd)
                ap_chunks = []
                ap_lock = threading.Lock()

                def ap_reader():
                    while True:
                        try:
                            data = os.read(ma_fd, 4096)
                            if not data:
                                break
                            with ap_lock:
                                ap_chunks.append(data.decode("utf-8", errors="ignore"))
                        except OSError:
                            break

                t_ap = threading.Thread(target=ap_reader, daemon=True)
                t_ap.start()

                def ap_screen() -> str:
                    with ap_lock:
                        return strip_ansi("".join(ap_chunks))

                def ap_wait(subs, timeout=8.0, all_req=False) -> bool:
                    dl = time.monotonic() + timeout
                    while time.monotonic() < dl:
                        txt = ap_screen()
                        ok = all(s in txt for s in subs) if all_req else any(s in txt for s in subs)
                        if ok:
                            return True
                        if p_ap2.poll() is not None:
                            return False
                        time.sleep(0.1)
                    return False

                def ap_wait_req(pred, timeout=5.0) -> bool:
                    dl = time.monotonic() + timeout
                    while time.monotonic() < dl:
                        with mock_ap.lock:
                            if any(pred(r) for r in mock_ap.requests):
                                return True
                        time.sleep(0.05)
                    return False

                try:
                    ok_ap_home = ap_wait(["AirPlay target", "127.0.0.1:17000", "Pre-buffer delay"], 5.0, all_req=True)
                    os.write(ma_fd, b"u")
                    time.sleep(0.3)
                    os.write(ma_fd, b"j")
                    time.sleep(0.15)
                    os.write(ma_fd, b"\r")
                    time.sleep(0.3)
                    os.write(ma_fd, URL_NO_KEY.encode("utf-8"))
                    time.sleep(0.2)
                    os.write(ma_fd, b"\r")
                    ok_ap_loaded = ap_wait(['Loaded "Test Movie (2023)"'], 8.0)
                    os.write(ma_fd, b"s")
                    ok_ap_playing = ap_wait(["AIRPLAY", "PLAYING"], 10.0, all_req=True)
                    os.write(ma_fd, b" ")
                    ok_ap_pause = ap_wait_req(lambda r: r["path"].startswith("/rate?value=0"))
                    os.write(ma_fd, b" ")
                    ok_ap_resume = ap_wait_req(lambda r: r["path"].startswith("/rate?value=1"))
                    os.write(ma_fd, b"\x1bOC")
                    ok_ap_seek = ap_wait_req(lambda r: r["path"].startswith("/scrub?position="))
                    os.write(ma_fd, b"q")
                    ok_ap_stop = ap_wait_req(lambda r: r["path"] == "/stop")
                    ok_ap_stopped = ap_wait(["Stream stopped"], 5.0)
                    time.sleep(0.2)
                    os.write(ma_fd, b"q")
                    try:
                        rc_ap2 = p_ap2.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        rc_ap2 = -999
                    scr_ap2 = ap_screen()
                    check(
                        "11e) TUI Terminal AirPlay remote controls (Space pause/play, Right seek, q stop)",
                        ok_ap_home and ok_ap_loaded and ok_ap_playing
                        and ok_ap_pause and ok_ap_resume and ok_ap_seek
                        and ok_ap_stop and ok_ap_stopped
                        and rc_ap2 == 0 and "Traceback" not in scr_ap2 and not session_dirs(home_ap2),
                        f"home={ok_ap_home}, loaded={ok_ap_loaded}, playing={ok_ap_playing}, "
                        f"pause={ok_ap_pause}, resume={ok_ap_resume}, seek={ok_ap_seek}, "
                        f"stop={ok_ap_stop}, stopped={ok_ap_stopped}, rc={rc_ap2}",
                    )
                finally:
                    try:
                        os.close(ma_fd)
                    except OSError:
                        pass
                    t_ap.join(timeout=1.0)

                # 11f) AirPlay 2 403 Forbidden graceful guidance
                clear_log()
                mock_ap.clear()
                mock_ap.reject_403 = True
                home_ap3 = make_home()
                p_ap3 = start_relay(
                    [URL_NO_KEY, "--api-key", "AP403", "--airplay-device", "127.0.0.1:17000",
                     "--cast-prebuffer", "0", "--port", "18102"],
                    home_ap3, port=18102,
                )
                try:
                    time.sleep(0.6)
                finally:
                    _, err_ap3 = stop_proc(p_ap3)
                check(
                    "11f) AirPlay 2 HTTP 403 logs clear pyatv + Safari guidance without crashing",
                    "AirPlay 2" in err_ap3 and "pip3 install pyatv" in err_ap3 and "Safari" in err_ap3,
                    f"err={err_ap3!r}",
                )
            finally:
                mock_ap.close()

            # 9f) Google Cast 20s pre-buffer delay gate (holds CONNECT/LAUNCH/LOAD until >=10 segs cached)
            stop_proc(mock, signal.SIGTERM)
            mock = start_mock(items_fail=False, extra_env={"MOCK_SEGMENT_DELAY": "0.12"})
            clear_log()
            mock_cast.clear()
            home_c4 = make_home()
            p_c4 = start_relay(
                [URL_NO_KEY, "--api-key", "CASTPB20",
                 "--mode", "cast", "--cast-device", "127.0.0.1:18009", "--port", "18090"],
                home_c4, port=18090,
            )
            try:
                saw_early_buffering = False
                premature_cast = False
                load_after_20s = None
                segs_at_load = 0
                dl = time.monotonic() + 15.0
                while time.monotonic() < dl:
                    lines_now = read_log()
                    seg_nums = {
                        int(m.group(1)) for l in lines_now
                        if (m := re.search(r"/hls1/main/(\d+)\.ts", l))
                    }
                    with mock_cast.lock:
                        msgs_now = list(mock_cast.messages)
                    if 1 <= len(seg_nums) <= 8:
                        saw_early_buffering = True
                        if msgs_now:
                            premature_cast = True
                    loads = [m for m in msgs_now if m["payload"].get("type") == "LOAD"]
                    if loads:
                        load_after_20s = loads[0]
                        segs_at_load = len(seg_nums)
                        break
                    time.sleep(0.03)
            finally:
                stop_proc(p_c4)
            check(
                "9f) Google Cast delays CONNECT/LAUNCH/LOAD until at least 20s (10x2s segs) are buffered",
                saw_early_buffering and not premature_cast
                and load_after_20s is not None and segs_at_load >= 10,
                f"early={saw_early_buffering}, premature={premature_cast}, "
                f"loaded={load_after_20s is not None}, segs_at_load={segs_at_load}",
            )

            # 9g) Google Cast pre-buffer caps cleanly to short clip length (4x2s = 8s < 20s)
            stop_proc(mock, signal.SIGTERM)
            mock = start_mock(items_fail=False, extra_env={"MOCK_SEGMENTS": "4"})
            clear_log()
            mock_cast.clear()
            home_c5 = make_home()
            p_c5 = start_relay(
                [URL_NO_KEY, "--api-key", "CASTSHRT",
                 "--mode", "cast", "--cast-device", "127.0.0.1:18009", "--port", "18091"],
                home_c5, port=18091,
            )
            err_c5 = ""
            try:
                dl = time.monotonic() + 8.0
                load_short = None
                while time.monotonic() < dl:
                    with mock_cast.lock:
                        loads = [m for m in mock_cast.messages if m["payload"].get("type") == "LOAD"]
                        if loads:
                            load_short = loads[0]
                            break
                    time.sleep(0.05)
            finally:
                _, err_c5 = stop_proc(p_c5)
            check(
                "9g) Google Cast pre-buffer caps cleanly on short clip (8s < 20s) without stalling",
                load_short is not None and not session_dirs(home_c5),
                f"loaded={load_short is not None}, dirs={session_dirs(home_c5)}, err={err_c5!r}",
            )
        finally:
            mock_cast.close()

        # ================================================================
        # 12) v2.11 pyatv AirPlay 2 auth, transient fallback & macOS diagnostics
        # ================================================================
        # 12a) classify_airplay_access() & AirPlayDevice.display_label()
        c_act2 = jf_mod.classify_airplay_access({"act": "2", "model": "Mac15,6"})
        c_acl1 = jf_mod.classify_airplay_access({"acl": "1", "model": "AppleTV14,1"})
        c_pw_t = jf_mod.classify_airplay_access({"pw": "true", "model": "Mac15,6"})
        c_pw_f = jf_mod.classify_airplay_access({"flags": "0x80", "model": "AppleTV6,2"})
        c_pin_200 = jf_mod.classify_airplay_access({"flags": "0x200", "model": "AppleTV6,2"})
        c_pin_8 = jf_mod.classify_airplay_access({"sf": "0x8", "model": "AppleTV6,2"})
        c_open_mac = jf_mod.classify_airplay_access({"act": "0", "acl": "0", "pw": "false", "model": "Mac15,6"})
        d_act2 = jf_mod.AirPlayDevice(
            name="Office Mac", host="192.168.1.40", model="Mac15,6", airplay2=True,
            access_control=c_act2["access_control"],
        )
        d_acl1 = jf_mod.AirPlayDevice(
            name="Living Room", host="192.168.1.41", model="AppleTV14,1", airplay2=True,
            access_control=c_acl1["access_control"],
        )
        d_pw = jf_mod.AirPlayDevice(
            name="Den Mac", host="192.168.1.42", model="Mac15,6", airplay2=True,
            access_control=c_pw_t["access_control"], requires_password=True,
        )
        d_pin = jf_mod.AirPlayDevice(
            name="Bedroom TV", host="192.168.1.43", model="AppleTV6,2", airplay2=True,
            access_control=c_pin_200["access_control"], pairing_required=True,
        )
        d_open = jf_mod.AirPlayDevice(
            name="Open Mac", host="192.168.1.44", model="Mac15,6", airplay2=True,
            access_control=c_open_mac["access_control"],
        )
        check(
            "12a) classify_airplay_access() & display_label() flag act=2, acl=1, pw/0x80, 0x200/0x8 & open Mac",
            c_act2["access_control"] == "current_user" and c_act2["is_mac"]
            and c_acl1["access_control"] == "home_only" and not c_acl1["is_mac"]
            and c_pw_t["access_control"] == "password" and c_pw_t["requires_password"]
            and c_pw_f["access_control"] == "password" and c_pw_f["requires_password"]
            and c_pin_200["access_control"] == "pin_required" and c_pin_200["pairing_required"]
            and c_pin_8["access_control"] == "pin_required" and c_pin_8["pairing_required"]
            and c_open_mac["access_control"] == "open" and c_open_mac["is_mac"]
            and "[AirPlay 2 · Current User only]" in d_act2.display_label()
            and "[AirPlay 2 · HomeKit only]" in d_acl1.display_label()
            and "[AirPlay 2 · Password]" in d_pw.display_label()
            and "[AirPlay 2 · PIN]" in d_pin.display_label()
            and d_open.display_label().endswith("[AirPlay 2]"),
            f"labels={[d_act2.display_label(), d_acl1.display_label(), d_pw.display_label(), d_pin.display_label(), d_open.display_label()]}",
        )

        # 12b) _resolve_pyatv_airplay_credentials() & PresetStore.find_airplay_credential()
        import asyncio as _asyncio
        import ipaddress as _ipaddress
        from unittest.mock import patch as _patch
        import pyatv as _pyatv
        from pyatv.conf import AppleTV as _AppleTV, ManualService as _ManualService
        from pyatv.const import FeatureName as _FeatureName, FeatureState as _FeatureState, Protocol as _Protocol
        from pyatv.exceptions import AuthenticationError as _AuthError

        def _make_ap_cfg(host="192.168.1.50", name="Test AirPlay", device_id="AA:BB:CC:DD:EE:FF",
                         props=None, cred=None):
            cfg = _AppleTV(_ipaddress.IPv4Address(host), name)
            svc = _ManualService(device_id, _Protocol.AirPlay, 7000, props or {}, credentials=cred)
            cfg.add_service(svc)
            return cfg

        home_12b = make_home()
        pstore_12b = jf_mod.PresetStore(home_12b / "presets.json")
        pstore_12b.set_airplay_credential("aa:bb:cc:dd:ee:ff", "SAVEDCRED1")
        found_ci = pstore_12b.find_airplay_credential(["192.168.1.50", "AA:BB:CC:DD:EE:FF"])

        # Open AirPlay 2 -> injects TRANSIENT_CREDENTIALS string
        cfg_open_ap2 = _make_ap_cfg(props={"features": "0x4A7FFFF7,0x1C340", "model": "Mac15,6",
                                           "deviceid": "11:22:33:44:55:66"})
        dev_open_ap2 = jf_mod.AirPlayDevice(name="Open Mac", host="192.168.1.50", model="Mac15,6")
        mode_tr, _ = jf_mod._resolve_pyatv_airplay_credentials(cfg_open_ap2, dev_open_ap2)
        cred_tr = cfg_open_ap2.get_service(_Protocol.AirPlay).credentials

        # Manual IP lookup matches case-insensitive MAC deviceid
        cfg_mac_map = _make_ap_cfg(props={"features": "0x4A7FFFF7,0x1C340", "model": "AppleTV14,1",
                                          "deviceid": "AA:BB:CC:DD:EE:FF"})
        dev_manual_ip = jf_mod.AirPlayDevice(name="192.168.1.50", host="192.168.1.50")
        mode_map, _ = jf_mod._resolve_pyatv_airplay_credentials(
            cfg_mac_map, dev_manual_ip, credentials_by_key=pstore_12b.airplay_credentials_copy()
        )
        cred_map = cfg_mac_map.get_service(_Protocol.AirPlay).credentials

        # Preserves existing FileStorage credentials
        cfg_fs = _make_ap_cfg(props={"features": "0x4A7FFFF7,0x1C340", "model": "AppleTV14,1"},
                              cred="FSCRED999")
        mode_fs, _ = jf_mod._resolve_pyatv_airplay_credentials(cfg_fs, dev_manual_ip)
        cred_fs = cfg_fs.get_service(_Protocol.AirPlay).credentials

        # Restricted policies raise AirPlayAuthBlockedError with actionable guidance
        blocked_ok = True
        blocked_msgs = {}
        for tag, props_b, needle in [
            ("act2", {"features": "0x4A7FFFF7,0x1C340", "model": "Mac15,6", "act": "2"}, "Anyone on the same network"),
            ("acl1", {"features": "0x4A7FFFF7,0x1C340", "model": "AppleTV14,1", "acl": "1"}, "HomeKit"),
            ("pw", {"features": "0x4A7FFFF7,0x1C340", "model": "Mac15,6", "pw": "true"}, "password"),
            ("pin", {"features": "0x4A7FFFF7,0x1C340", "model": "AppleTV6,2", "flags": "0x200"}, "--airplay-pair"),
        ]:
            cfg_b = _make_ap_cfg(props=props_b)
            try:
                jf_mod._resolve_pyatv_airplay_credentials(cfg_b, dev_manual_ip)
                blocked_ok = False
                blocked_msgs[tag] = "NO_ERROR"
            except jf_mod.AirPlayAuthBlockedError as ex:
                blocked_msgs[tag] = str(ex)
                if needle not in str(ex) or "Safari" not in str(ex):
                    blocked_ok = False

        # AirPlay 1 (no v2 feature bits) leaves credentials unset
        cfg_ap1 = _make_ap_cfg(props={"features": "0x1", "model": "AppleTV3,2"})
        mode_ap1, _ = jf_mod._resolve_pyatv_airplay_credentials(cfg_ap1, dev_manual_ip)
        cred_ap1 = cfg_ap1.get_service(_Protocol.AirPlay).credentials

        check(
            "12b) _resolve_pyatv_airplay_credentials() injects transient, matches MAC CI, preserves FileStorage, blocks restricted & skips AP1",
            found_ci == "SAVEDCRED1"
            and mode_tr == "transient" and cred_tr == "7472616e7369656e74:::"
            and mode_map == "paired" and cred_map == "SAVEDCRED1"
            and mode_fs == "paired" and cred_fs == "FSCRED999"
            and blocked_ok
            and mode_ap1 == "none" and cred_ap1 is None,
            f"ci={found_ci!r}, tr=({mode_tr},{cred_tr!r}), map=({mode_map},{cred_map!r}), "
            f"fs=({mode_fs},{cred_fs!r}), blocked={blocked_ok}/{blocked_msgs}, ap1=({mode_ap1},{cred_ap1!r})",
        )

        # 12c) AirPlaySession._run_pyatv() mocked in-process (non-blocking play_url + immediate AuthError)
        class _FakeFeatures:
            def __init__(self, avail):
                self._avail = set(avail)

            def in_state(self, states, *names):
                expected = states if isinstance(states, list) else [states]
                return all(
                    (_FeatureState.Available if n in self._avail else _FeatureState.Unavailable) in expected
                    for n in names
                )

        class _FakeRemote:
            def __init__(self, stop_evt):
                self.stop_evt = stop_evt
                self.stopped = False

            async def stop(self):
                self.stopped = True
                self.stop_evt.set()

            async def pause(self):
                pass

            async def play(self):
                pass

            async def set_position(self, pos):
                pass

        class _FakeStream:
            def __init__(self, stop_evt, raise_err=None):
                self.stop_evt = stop_evt
                self.raise_err = raise_err

            async def play_url(self, url):
                if self.raise_err is not None:
                    raise self.raise_err
                await self.stop_evt.wait()

        class _FakeAtv:
            def __init__(self, raise_err=None):
                self.stop_evt = _asyncio.Event()
                self.features = _FakeFeatures([])
                self.remote_control = _FakeRemote(self.stop_evt)
                self.stream = _FakeStream(self.stop_evt, raise_err=raise_err)
                self.close_awaited = False

            def close(self):
                async def _cleanup():
                    await _asyncio.sleep(0)
                    self.close_awaited = True

                return {_asyncio.create_task(_cleanup())}

        async def _fake_load_storage(loop):
            return None

        # Sub-case 1: non-blocking play_url -> PLAYING -> logs transient -> stop -> close awaited
        logs_ok = []
        fake_atv_ok = _FakeAtv()
        cfg_12c_ok = _make_ap_cfg(host="192.168.1.60", name="Mock Mac",
                                  props={"features": "0x4A7FFFF7,0x1C340", "model": "Mac15,6"})
        dev_12c_ok = jf_mod.AirPlayDevice(name="Mock Mac", host="192.168.1.60", model="Mac15,6")
        sess_ok = jf_mod.AirPlaySession(dev_12c_ok, logs_ok.append)

        async def _fake_scan_ok(loop, hosts=None, timeout=4, storage=None):
            return [cfg_12c_ok]

        async def _fake_connect_ok(cfg, loop, storage=None):
            return fake_atv_ok

        with _patch.object(jf_mod, "_pyatv_load_default_storage", _fake_load_storage), \
             _patch.object(_pyatv, "scan", _fake_scan_ok), \
             _patch.object(_pyatv, "connect", _fake_connect_ok):
            sess_ok.start_playback("http://192.168.1.10:8080/master.m3u8", "Movie")
            dl_12c = time.monotonic() + 5.0
            saw_playing = False
            while time.monotonic() < dl_12c:
                snap = sess_ok.snapshot()
                if snap.state == "PLAYING" and snap.connected:
                    saw_playing = True
                    break
                if snap.state == "Error":
                    break
                time.sleep(0.05)
            sess_ok.stop_and_close()

        # Sub-case 2: immediate AuthenticationError on Mac -> Error (never PLAYING) + macOS guidance
        logs_err = []
        fake_atv_err = _FakeAtv(raise_err=_AuthError("not authenticated"))
        cfg_12c_err = _make_ap_cfg(host="192.168.1.61", name="Other Mac",
                                   props={"features": "0x4A7FFFF7,0x1C340", "model": "Mac15,6"})
        dev_12c_err = jf_mod.AirPlayDevice(name="Other Mac", host="192.168.1.61", model="Mac15,6")
        sess_err = jf_mod.AirPlaySession(dev_12c_err, logs_err.append)
        seen_states = set()

        async def _fake_scan_err(loop, hosts=None, timeout=4, storage=None):
            return [cfg_12c_err]

        async def _fake_connect_err(cfg, loop, storage=None):
            return fake_atv_err

        with _patch.object(jf_mod, "_pyatv_load_default_storage", _fake_load_storage), \
             _patch.object(_pyatv, "scan", _fake_scan_err), \
             _patch.object(_pyatv, "connect", _fake_connect_err):
            sess_err.start_playback("http://192.168.1.10:8080/master.m3u8", "Movie")
            dl_12ce = time.monotonic() + 5.0
            while time.monotonic() < dl_12ce:
                st_now = sess_err.snapshot().state
                seen_states.add(st_now)
                if st_now == "Error":
                    break
                time.sleep(0.03)
            sess_err.stop_and_close()

        snap_err = sess_err.snapshot()
        check(
            "12c) AirPlaySession._run_pyatv() runs non-blocking play_url, awaits close, and maps AuthError on Mac without false PLAYING",
            saw_playing
            and any("pyatv, transient" in l for l in logs_ok)
            and fake_atv_ok.remote_control.stopped
            and fake_atv_ok.close_awaited
            and snap_err.state == "Error"
            and "PLAYING" not in seen_states
            and "Anyone on the same network" in (snap_err.error or "")
            and "Safari" in (snap_err.error or "")
            and fake_atv_err.close_awaited,
            f"saw_playing={saw_playing}, logs_ok={logs_ok}, stopped={fake_atv_ok.remote_control.stopped}, "
            f"close_ok={fake_atv_ok.close_awaited}, states={seen_states}, err={snap_err.error!r}, "
            f"close_err={fake_atv_err.close_awaited}",
        )

        # 12d) CLI --help exposes --airplay-pair and --airplay-pair safari exits non-zero cleanly
        r_hlp = subprocess.run([sys.executable, APP, "--help"], env=env_for(home_12b),
                               capture_output=True, text=True, timeout=10)
        r_saf = subprocess.run([sys.executable, APP, "--airplay-pair", "safari"], env=env_for(home_12b),
                               capture_output=True, text=True, timeout=10)
        check(
            "12d) CLI --help includes --airplay-pair and --airplay-pair safari exits non-zero cleanly",
            r_hlp.returncode == 0 and "--airplay-pair" in r_hlp.stdout
            and r_saf.returncode != 0 and "not 'safari'" in r_saf.stderr,
            f"hlp_rc={r_hlp.returncode}, saf_rc={r_saf.returncode}, saf_err={r_saf.stderr!r}",
        )

        # ================================================================
        # 13) v2.12 Live settings/tracks resume, Outro pop-up & queue nav
        # ================================================================
        EPISODE_S1_ID = "dddd4444eeee5555ffff6666aaaa7777"
        PLAYLIST_ID = "99998888777766665555444433332222"
        URL_EPISODE = f"http://127.0.0.1:18096/Items/{EPISODE_ID}/Download"

        # 13a) resolve_outro_timestamp() priority, fetch_item_info() & PlaylistItemDetected
        o_seg = jf_mod.resolve_outro_timestamp(
            [{"Type": "Outro", "StartTicks": 1_200_000_000}],
            [{"Name": "End Credits", "StartPositionTicks": 1_300_000_000}],
            150.0,
        )
        o_chap = jf_mod.resolve_outro_timestamp(
            [],
            [{"Name": "Intro", "StartPositionTicks": 50_000_000},
             {"Name": "End Credits", "StartPositionTicks": 1_250_000_000}],
            150.0,
        )
        o_rt_long = jf_mod.resolve_outro_timestamp([], [], 3000.0)
        o_rt_short = jf_mod.resolve_outro_timestamp([], [], 40.0)
        o_none = jf_mod.resolve_outro_timestamp([], [], None)
        ep_info = jf_mod.fetch_item_info("http://127.0.0.1:18096", EPISODE_ID, "SAVEDKEY1234")
        pl_raised = False
        try:
            jf_mod.fetch_item_info("http://127.0.0.1:18096", PLAYLIST_ID, "SAVEDKEY1234")
        except jf_mod.PlaylistItemDetected as exc:
            pl_raised = (exc.playlist_id == PLAYLIST_ID and exc.name == "Weekend Marathon")
        check(
            "13a) resolve_outro_timestamp() priority, episode metadata/MediaSegments & PlaylistItemDetected",
            o_seg == (120.0, "media_segment")
            and o_chap == (125.0, "chapter")
            and o_rt_long == (2970.0, "runtime")
            and o_rt_short == (35.0, "runtime")
            and o_none == (None, "")
            and ep_info.item_type == "Episode"
            and ep_info.series_id == "aaaa1111bbbb2222cccc3333dddd4444"
            and ep_info.season_id == "22223333444455556666777788889999"
            and ep_info.outro_start_seconds == 2700.0
            and ep_info.outro_source == "media_segment"
            and pl_raised,
            f"seg={o_seg}, chap={o_chap}, rt={o_rt_long}/{o_rt_short}, ep={ep_info}, pl={pl_raised}",
        )

        # 13b) Resume position support across JellyfinSource, DiskHlsBuffer, Cast & AirPlay 1
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False)
        clear_log()
        s_13b = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", port=18110, buffer_mode="disk")
        src_13b = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", ITEM_ID, s_13b, "KEY13B",
            title="Resume Test", start_position_secs=42.5,
        )
        prog_13b = src_13b.progressive_url()
        hls_dir_13b = make_home() / "hls_resume"
        hls_buf_13b = jf_mod.DiskHlsBuffer(src_13b, hls_dir_13b, lambda m: None, start_position_secs=42.5)
        hls_buf_13b.start()
        ready_13b = hls_buf_13b.wait_ready(10.0)
        buf_ok_13b, buf_s_13b = hls_buf_13b.wait_buffered_secs(10.0, timeout=10.0)
        idx_txt_13b = (hls_buf_13b.index_bytes or b"").decode("utf-8", errors="replace")
        start_idx_13b = hls_buf_13b.start_idx
        hls_buf_13b.stop()

        # Cast LOAD currentTime=42.5
        mc_13b = MockCastReceiver(port=18019)
        cast_13b = jf_mod.CastSession(jf_mod.CastDevice("Mock Cast", "127.0.0.1", 18019), lambda m: None)
        load_ct_13b = None
        try:
            cast_13b.start_playback("http://127.0.0.1:18110/master.m3u8", "Resume", False,
                                    start_position_secs=42.5)
            dl_13b = time.monotonic() + 8.0
            while time.monotonic() < dl_13b:
                with mc_13b.lock:
                    loads = [m for m in mc_13b.messages if m["payload"].get("type") == "LOAD"]
                    if loads:
                        load_ct_13b = loads[0]["payload"].get("currentTime")
                        break
                time.sleep(0.05)
        finally:
            cast_13b.stop_and_close()
            mc_13b.close()

        # AirPlay 1 Start-Position ratio + POST /scrub?position=42.500000
        ma_13b = MockAirPlay1Receiver(port=17010)
        ap_13b = jf_mod.AirPlaySession(jf_mod.AirPlayDevice("Mock AP1", "127.0.0.1", 17010), lambda m: None)
        ap_scrub_ok = False
        ap_play_ok = False
        try:
            ap_13b.start_playback("http://127.0.0.1:18110/master.m3u8", "Resume",
                                  start_position_secs=42.5, duration_secs=100.0)
            dl_ap13b = time.monotonic() + 6.0
            while time.monotonic() < dl_ap13b:
                with ma_13b.lock:
                    reqs = list(ma_13b.requests)
                ap_play_ok = any(r["method"] == "POST" and r["path"] == "/play"
                                 and "Start-Position: 0.425000" in r["body"] for r in reqs)
                ap_scrub_ok = any(r["method"] == "POST" and r["path"] == "/scrub?position=42.500000"
                                  for r in reqs)
                if ap_play_ok and ap_scrub_ok:
                    break
                time.sleep(0.05)
        finally:
            ap_13b.stop_and_close()
            ma_13b.close()

        check(
            "13b) Resume position sets StartTimeTicks, #EXT-X-START, start_idx=21, Cast currentTime=42.5 & AP1 /scrub",
            "StartTimeTicks=425000000" in prog_13b
            and ready_13b and buf_ok_13b and buf_s_13b >= 10.0
            and start_idx_13b == 21
            and "#EXT-X-START:TIME-OFFSET=42.500,PRECISE=YES" in idx_txt_13b
            and load_ct_13b == 42.5
            and ap_play_ok and ap_scrub_ok,
            f"prog={prog_13b!r}, ready={ready_13b}, buf={buf_ok_13b}/{buf_s_13b}, idx={start_idx_13b}, "
            f"cast_ct={load_ct_13b}, ap_play={ap_play_ok}, ap_scrub={ap_scrub_ok}",
        )

        # 13c) Browser /_player/meta, /_player/state & /_player/nav (movie vs queued episode)
        def _http_post_json(url: str, payload: dict) -> int:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                url, data=data, method="POST",
                headers={"Content-Type": "application/json", "Content-Length": str(len(data))},
            )
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    r.read()
                    return r.status
            except urllib.error.HTTPError as e:
                e.read()
                return e.code

        src_mov_13c = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", ITEM_ID,
            jf_mod.StreamSettings(port=18111, buffer_mode="live"), "KEY13C", title="Standalone Movie",
        )
        srv_mov = jf_mod.RelayServer("url", src_mov_13c, lambda m: None)
        srv_mov.start(open_browser=False)
        try:
            st_mm, _, b_mm = fetch("http://127.0.0.1:18111/_player/meta")
            meta_mov = json.loads(b_mm.decode("utf-8"))
            st_nav_mov = _http_post_json("http://127.0.0.1:18111/_player/nav", {"action": "next"})
        finally:
            srv_mov.stop()

        src_ep_13c = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", EPISODE_ID,
            jf_mod.StreamSettings(port=18112, buffer_mode="live"), "KEY13C", title="Test Show - S02E06 Finale",
        )
        qm_13c = {
            "kind": "episode",
            "prev_title": "Test Show - S01E01 Pilot",
            "next_title": "Test Show - S02E07 Epilogue",
            "index": 1,
            "total": 3,
            "outro_secs": 60.0,
            "outro_source": "media_segment",
        }
        srv_ep = jf_mod.RelayServer("url", src_ep_13c, lambda m: None, queue_meta=qm_13c)
        srv_ep.start(open_browser=False)
        try:
            st_em, _, b_em = fetch("http://127.0.0.1:18112/_player/meta")
            meta_ep = json.loads(b_em.decode("utf-8"))
            st_ps = _http_post_json("http://127.0.0.1:18112/_player/state", {
                "t": 25.0, "dur": 3000.0, "paused": True, "stream_id": meta_ep["stream_id"],
            })
            est_pos, est_src = srv_ep.estimated_playback_position()
            st_nav_ep = _http_post_json("http://127.0.0.1:18112/_player/nav", {"action": "next"})
            popped = srv_ep.player_ctrl.pop_nav()
        finally:
            srv_ep.stop()

        check(
            "13c) /_player/meta, /_player/state & /_player/nav isolate movies and drive queued episodes",
            st_mm == 200 and meta_mov["is_queue"] is False and meta_mov["outro_secs"] is None
            and st_nav_mov == 400
            and st_em == 200 and meta_ep["is_queue"] is True
            and meta_ep["next_title"] == "Test Show - S02E07 Epilogue"
            and meta_ep["prev_title"] == "Test Show - S01E01 Pilot"
            and meta_ep["outro_secs"] == 60.0
            and st_ps == 204 and est_src == "browser" and abs((est_pos or 0.0) - 25.0) < 0.5
            and st_nav_ep == 202 and popped == "next",
            f"mov={meta_mov}/nav={st_nav_mov}, ep={meta_ep}/ps={st_ps}/pos=({est_pos},{est_src})/nav={st_nav_ep}/{popped}",
        )

        # 13d) Playlist search, fetch_playlist_items() & /Playlists/<id> URL parsing
        pl_res = jf_mod.search_jellyfin("http://127.0.0.1:18096", "SAVEDKEY1234", "Weekend")
        pl_items = jf_mod.fetch_playlist_items("http://127.0.0.1:18096", "SAVEDKEY1234", PLAYLIST_ID)
        pl_parsed = jf_mod.parse_jellyfin_url(f"http://127.0.0.1:18096/Playlists/{PLAYLIST_ID}/Items")
        check(
            "13d) Playlist search, fetch_playlist_items() & /Playlists/<id> URL parsing",
            any(r.is_playlist and r.item_id == PLAYLIST_ID and r.name == "Weekend Marathon" for r in pl_res)
            and [it.item_id for it in pl_items] == [ITEM_ID, HDR_ID]
            and pl_parsed == ("http://127.0.0.1:18096", PLAYLIST_ID),
            f"pl_res={pl_res}, pl_items={pl_items}, pl_parsed={pl_parsed}",
        )

        # 13e) End-to-end PTY TUI: direct ep URL auto-queue, live 'a' track resume, Outro pop-up & cross-season 'N'
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False, extra_env={"MOCK_OUTRO_SECS": "60"})
        clear_log()
        home_13e = make_home()
        subprocess.run([sys.executable, APP, "--set-api-key", "LIVE13E"],
                       env=env_for(home_13e), capture_output=True, text=True, timeout=10, check=True)
        m13_fd, s13_fd = pty.openpty()
        fcntl.ioctl(s13_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_13e = subprocess.Popen(
            [sys.executable, APP, "--port", "18113"],
            env=env_for(home_13e, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"}),
            stdin=s13_fd, stdout=s13_fd, stderr=s13_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_13e)
        os.close(s13_fd)
        c13_chunks = []
        c13_lock = threading.Lock()

        def r13():
            while True:
                try:
                    data = os.read(m13_fd, 4096)
                    if not data:
                        break
                    with c13_lock:
                        c13_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r13 = threading.Thread(target=r13, daemon=True)
        t_r13.start()

        def s13() -> str:
            with c13_lock:
                return strip_ansi("".join(c13_chunks))

        def w13(subs, timeout=10.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s13()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_13e.poll() is not None:
                    return False
                time.sleep(0.1)
            return False

        def fetch_meta_13e():
            st, _, b = fetch("http://127.0.0.1:18113/_player/meta", timeout=3.0)
            return json.loads(b.decode("utf-8")) if st == 200 else {}

        try:
            w13(["Stream", "Start streaming"], 5.0, all_req=True)
            # Load EPISODE_ID via direct URL (auto-loads full series queue across S1 & S2)
            os.write(m13_fd, b"u")
            w13(["Paste Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m13_fd, b"j")
            time.sleep(0.15)
            os.write(m13_fd, b"\r")
            w13(["Jellyfin Stream URL"], 5.0)
            time.sleep(0.2)
            os.write(m13_fd, URL_EPISODE.encode("utf-8"))
            time.sleep(0.2)
            os.write(m13_fd, b"\r")
            ok13_load = w13(['Loaded "Test Show - S02E06 Finale"', "press n for next ep"], 8.0, all_req=True)

            # Start streaming
            clear_log()
            os.write(m13_fd, b"s")
            ok13_run = w13(["STREAMING", "Up Next", "S02E07 Epilogue"], 10.0, all_req=True)
            ok13_port = wait_port(18113, timeout=5.0)
            m0 = fetch_meta_13e() if ok13_port else {}

            # Report t=25.0 paused and live-switch audio track via 'a'
            if m0:
                _http_post_json("http://127.0.0.1:18113/_player/state", {
                    "t": 25.0, "dur": 3000.0, "paused": True, "stream_id": m0["stream_id"],
                })
            os.write(m13_fd, b"a")
            w13(["Audio track (resumes stream)"], 5.0)
            time.sleep(0.2)
            os.write(m13_fd, b"j")
            time.sleep(0.15)
            os.write(m13_fd, b"\r")
            dl_sw = time.monotonic() + 10.0
            m1 = {}
            while time.monotonic() < dl_sw:
                try:
                    cand = fetch_meta_13e()
                    if cand.get("stream_id") and cand.get("stream_id") != m0.get("stream_id"):
                        m1 = cand
                        break
                except Exception:
                    pass
                time.sleep(0.15)
            ok13_resume = bool(
                m1 and abs(m1.get("start_pos", 0.0) - 25.0) < 0.5
                and m1.get("is_queue") is True
            )
            idx_13e_ok = False
            if ok13_resume:
                st_i13, _, b_i13 = fetch(f"http://127.0.0.1:18113/Videos/{EPISODE_ID}/cached-hls/index.m3u8", timeout=5.0)
                idx_13e_ok = (st_i13 == 200 and b"#EXT-X-START:TIME-OFFSET=25.000,PRECISE=YES" in b_i13)

            # Trigger Outro pop-up at t=65.0 (>= MOCK_OUTRO_SECS=60)
            mark_pop = len(s13())
            if m1:
                _http_post_json("http://127.0.0.1:18113/_player/state", {
                    "t": 65.0, "dur": 3000.0, "paused": True, "stream_id": m1["stream_id"],
                })
            ok13_popup = w13(["Next Episode", "S02E07 Epilogue", "Play now"], 8.0, all_req=True, since=mark_pop)

            # Press Enter -> switches to S02E07 Epilogue at start_pos=0.0
            os.write(m13_fd, b"\r")
            dl_n = time.monotonic() + 10.0
            m2 = {}
            while time.monotonic() < dl_n:
                try:
                    cand = fetch_meta_13e()
                    if cand.get("title") and "Epilogue" in cand["title"]:
                        m2 = cand
                        break
                except Exception:
                    pass
                time.sleep(0.15)
            ok13_next = bool(m2 and m2.get("start_pos", -1) == 0)

            # Press 'N' twice -> S02E07 -> S02E06 -> S01E01 Pilot (cross-season!)
            os.write(m13_fd, b"N")
            dl_p1 = time.monotonic() + 10.0
            m3 = {}
            while time.monotonic() < dl_p1:
                try:
                    cand = fetch_meta_13e()
                    if cand.get("title") and "Finale" in cand["title"]:
                        m3 = cand
                        break
                except Exception:
                    pass
                time.sleep(0.15)
            os.write(m13_fd, b"N")
            dl_p2 = time.monotonic() + 10.0
            m4 = {}
            while time.monotonic() < dl_p2:
                try:
                    cand = fetch_meta_13e()
                    if cand.get("title") and "Pilot" in cand["title"]:
                        m4 = cand
                        break
                except Exception:
                    pass
                time.sleep(0.15)
            ok13_cross = bool(m3 and "Finale" in m3.get("title", "") and m4 and "Pilot" in m4.get("title", ""))

            os.write(m13_fd, b"q")
            w13(["Stream stopped"], 6.0)
            time.sleep(0.2)
            os.write(m13_fd, b"q")
            try:
                rc_13e = p_13e.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_13e = -999
            scr_13e = s13()
            check(
                "13e) PTY TUI auto-loads series queue, live-switches audio resuming at 25s, pops Outro Next Episode & crosses seasons via 'N'",
                ok13_load and ok13_run and ok13_resume and idx_13e_ok
                and ok13_popup and ok13_next and ok13_cross
                and rc_13e == 0 and "Traceback" not in scr_13e and not session_dirs(home_13e),
                f"load={ok13_load}, run={ok13_run}, resume={ok13_resume}/{m1}, idx={idx_13e_ok}, "
                f"popup={ok13_popup}, next={ok13_next}/{m2}, cross={ok13_cross}/{m3}/{m4}, "
                f"rc={rc_13e}, dirs={session_dirs(home_13e)}",
            )
        finally:
            try:
                os.close(m13_fd)
            except OSError:
                pass
            t_r13.join(timeout=1.0)

        # ================================================================
        # 14) v2.13 MacBook lid-awake watchdog, episode track preservation & Direct VLC mode
        # ================================================================
        # 14a) MacBook lid detection, crash-safe LidSleepGuard (normal stop & SIGKILL reversal) & presets
        lid_det_ok = (
            jf_mod.detect_macbook_lid_from_outputs("darwin", pmset_batt=" -InternalBattery-0 (id=1) 90%")
            and jf_mod.detect_macbook_lid_from_outputs("darwin", pmset_batt="Now drawing from 'Battery Power'")
            and jf_mod.detect_macbook_lid_from_outputs("darwin", ioreg_out='  "AppleClamshellState" = No')
            and jf_mod.detect_macbook_lid_from_outputs("darwin", hw_model="MacBookPro18,1")
            and not jf_mod.detect_macbook_lid_from_outputs("darwin", pmset_batt="Now drawing from 'AC Power'",
                                                           ioreg_out="", hw_model="Mac14,12")
            and not jf_mod.detect_macbook_lid_from_outputs("linux", pmset_batt="InternalBattery")
        )
        home_14a = make_home()
        pm_state = home_14a / "sleep_state.txt"
        pm_log = home_14a / "pmset.log"
        pm_state.write_text("0\n", encoding="utf-8")
        mock_pmset = home_14a / "mock_pmset.sh"
        mock_pmset.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{pm_log}"\n'
            'if [ "$1" = "-g" ]; then\n'
            f'  val=$(cat "{pm_state}" 2>/dev/null || echo 0)\n'
            '  echo "System-wide power settings:"\n'
            '  echo "Currently in use:"\n'
            '  echo " SleepDisabled        $val"\n'
            '  exit 0\n'
            'fi\n'
            'if [ "$1" = "-a" ] && [ "$2" = "disablesleep" ]; then\n'
            f'  echo "$3" > "{pm_state}"\n'
            '  exit 0\n'
            'fi\n'
            'exit 1\n',
            encoding="utf-8",
        )
        mock_pmset.chmod(0o755)

        # Normal start -> disablesleep 1 -> stop -> disablesleep 0
        g_norm = jf_mod.LidSleepGuard(pmset_bin=str(mock_pmset), use_sudo=False, force_has_lid=True)
        ok_gn_start, _ = g_norm.start()
        state_during = pm_state.read_text(encoding="utf-8").strip()
        ok_gn_stop = g_norm.stop()
        state_after = pm_state.read_text(encoding="utf-8").strip()

        # Already disabled externally -> active=True, managed=False, stop leaves state at 1
        pm_state.write_text("1\n", encoding="utf-8")
        g_ext = jf_mod.LidSleepGuard(pmset_bin=str(mock_pmset), use_sudo=False, force_has_lid=True)
        ok_ge_start, _ = g_ext.start()
        ge_managed = g_ext.managed
        g_ext.stop()
        state_ext_after = pm_state.read_text(encoding="utf-8").strip()
        pm_state.write_text("0\n", encoding="utf-8")

        # Desktop Mac (no lid) -> refuses without touching pmset
        g_desk = jf_mod.LidSleepGuard(pmset_bin=str(mock_pmset), use_sudo=False, force_has_lid=False)
        ok_gd_start, _ = g_desk.start()
        state_desk = pm_state.read_text(encoding="utf-8").strip()

        # Crash (SIGKILL) recovery -> watchdog restores disablesleep 0 automatically!
        crash_script = home_14a / "crash_parent.py"
        crash_script.write_text(
            "import importlib.util, sys, time\n"
            f"spec = importlib.util.spec_from_file_location('jf', {APP!r})\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "sys.modules['jf'] = m\n"
            "spec.loader.exec_module(m)\n"
            f"g = m.LidSleepGuard(pmset_bin={str(mock_pmset)!r}, use_sudo=False, force_has_lid=True)\n"
            "ok, msg = g.start()\n"
            "print('GUARD_UP' if ok else f'GUARD_FAIL:{msg}', flush=True)\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        p_crash = subprocess.Popen(
            [sys.executable, str(crash_script)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        active_procs.append(p_crash)
        crash_line = ""
        try:
            crash_line = p_crash.stdout.readline().strip()
            state_before_kill = pm_state.read_text(encoding="utf-8").strip()
            os.kill(p_crash.pid, signal.SIGKILL)
            p_crash.wait(timeout=3.0)
        finally:
            if p_crash.poll() is None:
                p_crash.kill()
        dl_rec = time.monotonic() + 4.0
        state_after_kill = state_before_kill
        while time.monotonic() < dl_rec:
            state_after_kill = pm_state.read_text(encoding="utf-8").strip()
            if state_after_kill == "0":
                break
            time.sleep(0.05)

        # Preset allow_lid_close round-trip
        pr_lid = jf_mod.Preset.from_dict({"name": "LidPreset", "allow_lid_close": True})
        s_lid = jf_mod.StreamSettings()
        pr_lid.apply(s_lid)
        pr_def = jf_mod.Preset.from_dict({"name": "NoLidPreset"})
        check(
            "14a) MacBook lid detection, crash-safe LidSleepGuard (normal + SIGKILL restore + external/desktop) & preset round-trip",
            lid_det_ok
            and ok_gn_start and state_during == "1" and ok_gn_stop and g_norm.restored and state_after == "0"
            and ok_ge_start and not ge_managed and state_ext_after == "1"
            and not ok_gd_start and state_desk == "0"
            and crash_line == "GUARD_UP" and state_before_kill == "1" and state_after_kill == "0"
            and pr_lid.to_dict().get("allow_lid_close") is True
            and "lid-closed awake" in pr_lid.describe()
            and s_lid.allow_lid_close is True
            and "allow_lid_close" not in pr_def.to_dict(),
            f"det={lid_det_ok}, norm=({ok_gn_start},{state_during},{ok_gn_stop},{state_after}), "
            f"ext=({ok_ge_start},{ge_managed},{state_ext_after}), desk=({ok_gd_start},{state_desk}), "
            f"crash=({crash_line!r},{state_before_kill},{state_after_kill})",
        )

        # 14b) Track matching unit tests + PTY TUI episode switching preserves audio, shifted subtitles & settings
        ep1_subs = [
            jf_mod.Track(3, "English - SUBRIP", codec="subrip", is_text=True, language="eng", is_forced=False),
            jf_mod.Track(4, "English - PGSSUB [Forced]", codec="pgssub", is_text=False, language="eng", is_forced=True),
        ]
        ep2_subs = [
            jf_mod.Track(3, "English - SUBRIP [Forced]", codec="subrip", is_text=True, language="eng", is_forced=True),
            jf_mod.Track(4, "English - ASS", codec="ass", is_text=True, language="eng", is_forced=False),
        ]
        ep2_aud = [
            jf_mod.Track(1, "English - AAC", is_default=True, codec="aac", language="eng"),
            jf_mod.Track(5, "Japanese - AAC", codec="aac", language="jpn"),
        ]
        m_sub_full = jf_mod.match_track_preference(ep1_subs[0], 0, ep2_subs, fallback_index=None)
        m_sub_forced = jf_mod.match_track_preference(ep1_subs[1], 1, ep2_subs, fallback_index=None)
        m_aud_jpn = jf_mod.match_track_preference(
            jf_mod.Track(2, "Japanese - FLAC - 5.1", codec="flac", language="jpn"),
            1, ep2_aud, fallback_index=1,
        )
        m_sub_miss = jf_mod.match_track_preference(
            jf_mod.Track(6, "Spanish - SRT", codec="subrip", language="spa"),
            0, ep2_subs, fallback_index=None,
        )
        m_untagged = jf_mod.match_track_preference(
            jf_mod.Track(7, "Commentary", codec="aac", language=""),
            1, [jf_mod.Track(2, "Main", language=""), jf_mod.Track(9, "Commentary", language="")],
            fallback_index=2,
        )

        # PTY TUI test: select Audio #2 + Sub #3 (non-forced) on EP1, switch 'n' to EP2 -> Audio #2 + Sub #4 ASS + 1080p!
        home_14b = make_home()
        subprocess.run([sys.executable, APP, "--set-api-key", "TRACK14B"],
                       env=env_for(home_14b), capture_output=True, text=True, timeout=10, check=True)
        m14_fd, s14_fd = pty.openpty()
        fcntl.ioctl(s14_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_14b = subprocess.Popen(
            [sys.executable, APP, "--resolution", "1080p", "--port", "18114"],
            env=env_for(home_14b, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"}),
            stdin=s14_fd, stdout=s14_fd, stderr=s14_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_14b)
        os.close(s14_fd)
        c14_chunks = []
        c14_lock = threading.Lock()

        def r14():
            while True:
                try:
                    data = os.read(m14_fd, 4096)
                    if not data:
                        break
                    with c14_lock:
                        c14_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r14 = threading.Thread(target=r14, daemon=True)
        t_r14.start()

        def s14() -> str:
            with c14_lock:
                return strip_ansi("".join(c14_chunks))

        def w14(subs, timeout=8.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s14()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_14b.poll() is not None:
                    return False
                time.sleep(0.1)
            return False

        try:
            w14(["Stream", "1080p"], 5.0, all_req=True)
            os.write(m14_fd, b"u")
            w14(["Paste Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m14_fd, b"j")
            time.sleep(0.15)
            os.write(m14_fd, b"\r")
            w14(["Jellyfin Stream URL"], 5.0)
            time.sleep(0.2)
            os.write(m14_fd, URL_EPISODE.encode("utf-8"))
            time.sleep(0.2)
            os.write(m14_fd, b"\r")
            ok14_ep1 = w14(['Loaded "Test Show - S02E06 Finale"'], 8.0)

            # Pick Audio #2 (Japanese) via 'a' -> j -> Enter
            os.write(m14_fd, b"a")
            w14(["Audio track - Test Show"], 5.0)
            time.sleep(0.15)
            os.write(m14_fd, b"j")
            time.sleep(0.15)
            os.write(m14_fd, b"\r")
            ok14_aud = w14(["Japanese - FLAC - 5.1"], 5.0)

            # Pick Subtitle #3 (English - SUBRIP, non-forced) via 't' -> j -> Enter
            os.write(m14_fd, b"t")
            w14(["Subtitles ("], 5.0)
            time.sleep(0.15)
            os.write(m14_fd, b"j")
            time.sleep(0.15)
            os.write(m14_fd, b"\r")
            ok14_sub1 = w14(["English - SUBRIP"], 5.0)

            # Start streaming EP1 -> trigger lazy HLS in URL mode & verify audioStreamIndex=2, subtitleStreamIndex=3, maxHeight=1080
            def _fetch_master_log(iid: str, timeout: float = 10.0) -> str:
                dl = time.monotonic() + timeout
                while time.monotonic() < dl:
                    try:
                        fetch(f"http://127.0.0.1:18114/Videos/{iid}/master.m3u8", timeout=2.0)
                    except Exception:
                        pass
                    for ln in read_log():
                        if f"/Videos/{iid}/master.m3u8" in ln:
                            return ln
                    time.sleep(0.1)
                return ""

            clear_log()
            os.write(m14_fd, b"s")
            w14(["STREAMING", "S02E06 Finale"], 10.0, all_req=True)
            ep1_line = _fetch_master_log(EPISODE_ID)
            ok14_s1 = (
                "audioStreamIndex=2" in ep1_line
                and "subtitleStreamIndex=3" in ep1_line
                and "maxHeight=1080" in ep1_line
            )

            # Press 'n' LIVE -> switches to S02E07 Epilogue -> preserves Audio #2, smart-matches Sub #4 ASS & keeps 1080p!
            mk_e2 = len(s14())
            clear_log()
            os.write(m14_fd, b"n")
            w14(["S02E07 Epilogue"], 10.0, since=mk_e2)
            ep2_line = _fetch_master_log(EPISODE2_ID)
            ok14_ep2 = (
                "audioStreamIndex=2" in ep2_line
                and "subtitleStreamIndex=4" in ep2_line
                and "maxHeight=1080" in ep2_line
            )

            # Press 'N' LIVE -> back to S02E06 Finale -> smart-matches Sub #3 English - SUBRIP & keeps Audio #2 + 1080p!
            mk_eb = len(s14())
            clear_log()
            os.write(m14_fd, b"N")
            w14(["S02E06 Finale"], 10.0, since=mk_eb)
            epb_line = _fetch_master_log(EPISODE_ID)
            ok14_back = (
                "audioStreamIndex=2" in epb_line
                and "subtitleStreamIndex=3" in epb_line
                and "maxHeight=1080" in epb_line
            )

            # Stop stream, turn subtitles Off on Home screen ('t' -> k -> Enter), press 'n' -> EP2 keeps subtitles Off & Audio #2!
            os.write(m14_fd, b"q")
            w14(["Stream stopped"], 6.0)
            time.sleep(0.2)
            os.write(m14_fd, b"t")
            w14(["Subtitles ("], 5.0)
            time.sleep(0.15)
            os.write(m14_fd, b"k")
            time.sleep(0.15)
            os.write(m14_fd, b"\r")
            time.sleep(0.25)
            mk_off = len(s14())
            os.write(m14_fd, b"n")
            ok14_off_load = w14(['Loaded "Test Show - S02E07 Epilogue"'], 8.0, since=mk_off)
            mk_offs = len(s14())
            clear_log()
            os.write(m14_fd, b"s")
            w14(["STREAMING", "S02E07 Epilogue"], 10.0, all_req=True, since=mk_offs)
            off_line = _fetch_master_log(EPISODE2_ID)
            ok14_off_kept = (
                "audioStreamIndex=2" in off_line
                and "subtitleStreamIndex=" not in off_line
                and "maxHeight=1080" in off_line
            )
            os.write(m14_fd, b"q")
            w14(["Stream stopped"], 6.0)
            time.sleep(0.2)
            os.write(m14_fd, b"q")
            try:
                rc_14b = p_14b.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_14b = -999
            scr_14b = s14()
            check(
                "14b) Episode switches preserve audio, smart-match shifted subtitles (full/forced/Off) & keep settings",
                m_sub_full == 4 and m_sub_forced == 3 and m_aud_jpn == 5
                and m_sub_miss is None and m_untagged == 9
                and ok14_ep1 and ok14_aud and ok14_sub1 and ok14_s1 and ok14_ep2 and ok14_back
                and ok14_off_load and ok14_off_kept
                and rc_14b == 0 and "Traceback" not in scr_14b and not session_dirs(home_14b),
                f"unit=({m_sub_full},{m_sub_forced},{m_aud_jpn},{m_sub_miss},{m_untagged}), "
                f"tui=({ok14_ep1},{ok14_aud},{ok14_sub1},{ok14_s1},{ok14_ep2},{ok14_back},{ok14_off_load},{ok14_off_kept}), "
                f"lines=({ep1_line!r},{ep2_line!r},{epb_line!r},{off_line!r}), rc={rc_14b}",
            )
        finally:
            try:
                os.close(m14_fd)
            except OSError:
                pass
            t_r14.join(timeout=1.0)

        # 14c) Direct VLC mode (VlcSession + RelayServer(mode="vlc") with MockVlcHttpServer & stub binary)
        import base64 as _b64

        class MockVlcHttpServer:
            def __init__(self, password: str):
                self.password = password
                self.expected_auth = "Basic " + _b64.b64encode(f":{password}".encode("utf-8")).decode("ascii")
                self.lock = threading.Lock()
                self.commands: list[tuple[str, str]] = []
                self.state = "playing"
                self.fullscreen = False
                self.time_secs = 40.0
                self.length = 7200.0
                self.volume = 256
                self.auth_failures = 0
                self.categories: Optional[dict] = None
                outer = self

                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, fmt, *args):
                        pass

                    def do_GET(self):
                        if self.headers.get("Authorization") != outer.expected_auth:
                            with outer.lock:
                                outer.auth_failures += 1
                            self.send_response(401)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        parts = urllib.parse.urlsplit(self.path)
                        qs = urllib.parse.parse_qs(parts.query)
                        cmd = (qs.get("command") or [""])[0]
                        val = (qs.get("val") or [""])[0]
                        with outer.lock:
                            if cmd:
                                outer.commands.append((cmd, val))
                            if cmd == "pl_pause":
                                outer.state = "paused" if outer.state == "playing" else "playing"
                            elif cmd == "pl_forcepause":
                                outer.state = "paused"
                            elif cmd == "pl_forceresume":
                                outer.state = "playing"
                            elif cmd == "pl_stop":
                                outer.state = "stopped"
                            elif cmd == "fullscreen":
                                outer.fullscreen = not outer.fullscreen
                            elif cmd == "seek" and val:
                                outer.time_secs = max(0.0, outer.time_secs + float(val))
                            elif cmd == "volume" and val:
                                outer.volume = max(0, outer.volume + int(float(val)))
                            payload = {
                                "state": outer.state,
                                "fullscreen": outer.fullscreen,
                                "time": outer.time_secs,
                                "length": outer.length,
                                "volume": outer.volume,
                            }
                            if outer.categories is not None:
                                payload["information"] = {"category": outer.categories}
                            body = json.dumps(payload).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                self.port = int(self.httpd.server_address[1])
                self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
                self.thread.start()

            def close(self):
                self.httpd.shutdown()
                self.httpd.server_close()

        home_14c = make_home()
        argv_capture = home_14c / "vlc_argv.json"
        fake_vlc = home_14c / "fake_vlc.py"
        fake_vlc.write_text(
            f"#!{sys.executable}\n"
            "import json, signal, sys, time\n"
            f"with open({str(argv_capture)!r}, 'w', encoding='utf-8') as f:\n"
            "    json.dump(sys.argv[1:], f)\n"
            "stop = False\n"
            "def _s(a, b):\n"
            "    global stop; stop = True\n"
            "signal.signal(signal.SIGTERM, _s)\n"
            "while not stop:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        fake_vlc.chmod(0o755)
        mock_vlc = MockVlcHttpServer("VLCTESTPW")
        try:
            # Direct Play MKV + Disk buffer in mode="vlc" (with real SDR ItemInfo so is_static_direct() is True)
            info_v1 = jf_mod.fetch_item_info("http://127.0.0.1:18096", ITEM_ID, "VLCKEY1")
            s_v1 = jf_mod.StreamSettings(video_codec="direct", audio_codec="direct", port=18115, buffer_mode="disk")
            src_v1 = jf_mod.JellyfinSource(
                "http://127.0.0.1:18096", ITEM_ID, s_v1, "VLCKEY1",
                title="Test Movie (2023)", default_audio=info_v1.default_audio,
                info=info_v1, mode="vlc", start_position_secs=35.0,
            )
            srv_v1 = jf_mod.RelayServer(
                "vlc", src_v1, lambda _m: None, start_position_secs=35.0, vlc_binary=str(fake_vlc),
            )
            v1_eager_hls = srv_v1._eager_hls
            v1_url = srv_v1.vlc_stream_url()
            v1_eps = srv_v1.endpoints()
            srv_v1.start(open_browser=False, open_vlc=False)
            srv_v1.start_vlc(start_position_secs=35.0, http_port=mock_vlc.port, http_password="VLCTESTPW")
            dl_v1 = time.monotonic() + 5.0
            v1_snap = None
            while time.monotonic() < dl_v1:
                cand = srv_v1.vlc_snapshot()
                if cand and cand.connected and cand.state == "PLAYING" and argv_capture.exists():
                    v1_snap = cand
                    break
                time.sleep(0.05)
            v1_pos, v1_src = srv_v1.estimated_playback_position()
            srv_v1.vlc_session.toggle_pause()
            srv_v1.vlc_session.seek_relative(15)
            srv_v1.vlc_session.adjust_volume(0.10)
            dl_vc = time.monotonic() + 3.0
            while time.monotonic() < dl_vc:
                with mock_vlc.lock:
                    if len(mock_vlc.commands) >= 3:
                        break
                time.sleep(0.05)
            vlc_proc_ref = srv_v1.vlc_session._proc
            srv_v1.stop()
            v1_argv = json.loads(argv_capture.read_text(encoding="utf-8")) if argv_capture.exists() else []
            v1_proc_dead = (vlc_proc_ref is not None and vlc_proc_ref.poll() is not None)
            with mock_vlc.lock:
                v1_cmds = list(mock_vlc.commands)
                v1_auth_fail = mock_vlc.auth_failures

            # Transcoded buffered HLS VOD in mode="vlc" -> eager HLS + master.m3u8 URL
            s_v2 = jf_mod.StreamSettings(video_codec="h264", audio_codec="opus", audio_channels="7.2",
                                         port=18116, buffer_mode="disk")
            v2_notes = jf_mod.sanitize_settings_for_mode(s_v2, "vlc")
            src_v2 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_v2, "VLCKEY2",
                                           title="Test Movie (2023)", mode="vlc")
            srv_v2 = jf_mod.RelayServer("vlc", src_v2, lambda _m: None, vlc_binary=str(fake_vlc))
            v2_eager = srv_v2._eager_hls
            v2_url = srv_v2.vlc_stream_url()
            srv_v2.stop()

            # Live transcoded HLS VOD resume -> native VLC --start-time on full VOD timeline (no StartTimeTicks drift)
            argv_capture.unlink(missing_ok=True)
            mock_vlc.state = "playing"
            mock_vlc.time_secs = 55.0
            s_v3 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", port=18117, buffer_mode="live")
            src_v3 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_v3, "VLCKEY3",
                                           title="Live Resume", mode="vlc", start_position_secs=50.0)
            srv_v3 = jf_mod.RelayServer("vlc", src_v3, lambda _m: None, start_position_secs=50.0,
                                        vlc_binary=str(fake_vlc))
            srv_v3.start(open_browser=False, open_vlc=False)
            srv_v3.start_vlc(start_position_secs=50.0, http_port=mock_vlc.port, http_password="VLCTESTPW")
            dl_v3 = time.monotonic() + 5.0
            while time.monotonic() < dl_v3:
                cand = srv_v3.vlc_snapshot()
                if cand and cand.connected and argv_capture.exists():
                    break
                time.sleep(0.05)
            v3_pos, v3_src = srv_v3.estimated_playback_position()
            v3_argv = json.loads(argv_capture.read_text(encoding="utf-8")) if argv_capture.exists() else []
            srv_v3.stop()
        finally:
            mock_vlc.close()

        check(
            "14c) Direct VLC mode launches with HTTP control + --meta-title + --start-time, tracks position, controls playback & cleans up",
            not v1_eager_hls
            and v1_url == "http://127.0.0.1:18115/media/Test%20Movie%20%282023%29.mkv"
            and v1_eps[0][0] == "VLC (direct)"
            and v1_snap is not None and v1_snap.state == "PLAYING"
            and v1_src == "vlc" and v1_pos is not None and v1_pos >= 40.0
            and "--extraintf" in v1_argv and "http" in v1_argv
            and "--meta-title" in v1_argv and "Test Movie (2023)" in v1_argv
            and "--start-time" in v1_argv and "35.00" in v1_argv
            and v1_url in v1_argv
            and any(c == "pl_pause" for c, _ in v1_cmds)
            and any(c == "seek" and v == "+15" for c, v in v1_cmds)
            and any(c == "volume" and v == "+26" for c, v in v1_cmds)
            and any(c == "pl_stop" for c, _ in v1_cmds)
            and v1_auth_fail == 0 and v1_proc_dead
            and v2_notes == [] and v2_eager is True
            and v2_url == f"http://127.0.0.1:18116/Videos/{ITEM_ID}/master.m3u8"
            and "--start-time" in v3_argv and "50.00" in v3_argv
            and any(a.endswith(f"/Videos/{ITEM_ID}/master.m3u8") for a in v3_argv)
            and v3_src == "vlc" and v3_pos is not None and v3_pos >= 55.0,
            f"v1=({v1_eager_hls},{v1_url},{v1_snap},{v1_pos}/{v1_src},{v1_argv},{v1_cmds},{v1_proc_dead}), "
            f"v2=({v2_notes},{v2_eager},{v2_url}), v3=({v3_argv},{v3_pos}/{v3_src})",
        )

        # 14d) CLI --help & parser expose --vlc, --mode vlc, and --allow-lid-close / --lid-awake
        r_hlp14 = subprocess.run([sys.executable, APP, "--help"], env=env_for(home_14a),
                                 capture_output=True, text=True, timeout=10)
        parsed_14d = jf_mod.build_parser().parse_args(["--vlc", "--allow-lid-close", URL_NO_KEY])
        parsed_14d_alias = jf_mod.build_parser().parse_args(["--mode", "vlc", "--lid-awake", URL_NO_KEY])
        check(
            "14d) CLI --help and parser expose --vlc, --mode {url,vlc,airplay,cast}, --allow-lid-close & --lid-awake",
            r_hlp14.returncode == 0
            and "{url,vlc,airplay,cast}" in r_hlp14.stdout
            and "--vlc" in r_hlp14.stdout
            and "--allow-lid-close" in r_hlp14.stdout
            and "--lid-awake" in r_hlp14.stdout
            and parsed_14d.vlc is True and parsed_14d.allow_lid_close is True
            and parsed_14d_alias.mode == "vlc" and parsed_14d_alias.allow_lid_close is True,
            f"rc={r_hlp14.returncode}, p1={parsed_14d}, p2={parsed_14d_alias}",
        )

        # ================================================================
        # 15) v2.14 Jellyfin playback progress sync, watched marking, users & resume
        # ================================================================
        # 15a) classify_playback_sync(), user listing/persistence, progress/watched APIs & Preset sync_progress
        c_skip = jf_mod.classify_playback_sync(12.0, 7200.0)
        c_prog = jf_mod.classify_playback_sync(45.5, 7200.0)
        c_outro = jf_mod.classify_playback_sync(2700.0, 3000.0, outro_secs=2700.0)
        c_90 = jf_mod.classify_playback_sync(6500.0, 7200.0)
        c_fin = jf_mod.classify_playback_sync(0.0, 7200.0, finished=True)
        c_short = jf_mod.classify_playback_sync(10.0, 120.0)

        users_15a = jf_mod.list_jellyfin_users("http://127.0.0.1:18096", "SYNC15A")
        hit_lr = jf_mod.find_jellyfin_user(users_15a, "livingroom")
        ok_p1, _ = jf_mod.report_jellyfin_progress("http://127.0.0.1:18096", ITEM_ID, "SYNC15A", 125.0, user_id="u2")
        ud_p1 = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15A", user_id="u2")
        ok_w1, _ = jf_mod.mark_jellyfin_played("http://127.0.0.1:18096", ITEM_ID, "SYNC15A", user_id="u2", played=True)
        ud_w1 = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15A", user_id="u2")
        ok_u1, _ = jf_mod.mark_jellyfin_played("http://127.0.0.1:18096", ITEM_ID, "SYNC15A", user_id="u2", played=False)
        ud_u1 = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15A", user_id="u2")

        home_15a = make_home()
        subprocess.run([sys.executable, APP, "--set-server", "http://127.0.0.1:18096"],
                       env=env_for(home_15a), capture_output=True, text=True, timeout=10, check=True)
        subprocess.run([sys.executable, APP, "--set-api-key", "SYNC15A"],
                       env=env_for(home_15a), capture_output=True, text=True, timeout=10, check=True)
        r_su = subprocess.run([sys.executable, APP, "--set-user", "LivingRoom"],
                              env=env_for(home_15a), capture_output=True, text=True, timeout=10)
        r_lp = subprocess.run([sys.executable, APP, "--list-presets"],
                              env=env_for(home_15a), capture_output=True, text=True, timeout=10)
        r_badu = subprocess.run([sys.executable, APP, "--set-user", "NoSuchProfile"],
                                env=env_for(home_15a), capture_output=True, text=True, timeout=10)
        r_clru = subprocess.run([sys.executable, APP, "--set-user", "auto"],
                                env=env_for(home_15a), capture_output=True, text=True, timeout=10)
        ps_15a = jf_mod.PresetStore(home_15a / ".jellyfin-relay" / "presets.json")
        pr_nosync = jf_mod.Preset.from_dict({"name": "NoSync", "sync_progress": False})
        s_ns = jf_mod.StreamSettings()
        pr_nosync.apply(s_ns)
        check(
            "15a) classify_playback_sync(), user profile APIs, progress/watched round-trip, --set-user & Preset sync_progress",
            c_skip == ("skip", 0)
            and c_prog == ("progress", 455_000_000)
            and c_outro == ("watched", 0)
            and c_90 == ("watched", 0)
            and c_fin == ("watched", 0)
            and c_short == ("progress", 100_000_000)
            and len(users_15a) == 2 and hit_lr is not None and hit_lr.user_id == "u2"
            and ok_p1 and ud_p1 is not None and abs(ud_p1.position_seconds - 125.0) < 0.1 and not ud_p1.played
            and ok_w1 and ud_w1 is not None and ud_w1.played and ud_w1.position_seconds == 0.0
            and ok_u1 and ud_u1 is not None and not ud_u1.played
            and r_su.returncode == 0 and "LivingRoom" in r_su.stdout
            and "Jellyfin user   : LivingRoom" in r_lp.stdout
            and r_badu.returncode != 0 and "NoSuchProfile" in r_badu.stderr
            and r_clru.returncode == 0 and ps_15a.user_id == ""
            and pr_nosync.to_dict().get("sync_progress") is False
            and "sync off" in pr_nosync.describe() and s_ns.sync_progress is False,
            f"cls=({c_skip},{c_prog},{c_outro},{c_90},{c_fin},{c_short}), users={users_15a}, "
            f"ud=({ud_p1},{ud_w1},{ud_u1}), cli=({r_su.returncode},{r_badu.returncode},{ps_15a.user_id!r})",
        )

        # 15b) PlaybackProgressSyncer: periodic sync, stop finalize, >=90% watched, URL-buffer guard & sync_progress=False
        info_15b = jf_mod.fetch_item_info("http://127.0.0.1:18096", ITEM_ID, "SYNC15B", user_id="u2")
        s_15b1 = jf_mod.StreamSettings(port=18118, buffer_mode="live", sync_progress=True)
        src_15b1 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_15b1, "SYNC15B",
                                         title="Sync Test", info=info_15b)
        srv_15b1 = jf_mod.RelayServer("url", src_15b1, lambda _m: None,
                                      user_id="u2", user_name="LivingRoom", sync_interval_secs=0.5)
        srv_15b1.start(open_browser=False)
        try:
            meta_15b = srv_15b1.player_ctrl.meta_dict()
            _http_post_json("http://127.0.0.1:18118/_player/state", {
                "t": 95.0, "dur": 7200.0, "paused": True, "stream_id": meta_15b["stream_id"],
            })
            dl_15b = time.monotonic() + 3.0
            periodic_ok = False
            while time.monotonic() < dl_15b:
                ud_mid = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15B", user_id="u2")
                if ud_mid and abs(ud_mid.position_seconds - 95.0) < 0.5:
                    periodic_ok = True
                    break
                time.sleep(0.1)
            # Advance to 142s and stop -> finalize saves 142s
            _http_post_json("http://127.0.0.1:18118/_player/state", {
                "t": 142.0, "dur": 7200.0, "paused": True, "stream_id": meta_15b["stream_id"],
            })
        finally:
            sync_msg_15b1 = srv_15b1.stop()
        ud_after_stop = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15B", user_id="u2")

        # URL-mode HLS prefetch with no exact player MUST NOT overwrite 142s
        s_15b_url = jf_mod.StreamSettings(port=18119, buffer_mode="disk", sync_progress=True)
        src_15b_url = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_15b_url, "SYNC15B",
                                            title="URL Guard", info=info_15b)
        srv_15b_url = jf_mod.RelayServer("url", src_15b_url, lambda _m: None,
                                         user_id="u2", user_name="LivingRoom", sync_interval_secs=0.5)
        srv_15b_url.start(open_browser=False)
        try:
            if srv_15b_url.hls_buffer:
                srv_15b_url.hls_buffer.wait_ready(5.0)
            time.sleep(0.4)
        finally:
            srv_15b_url.stop()
        ud_after_url = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15B", user_id="u2")

        # sync_progress=False sends nothing
        s_15b_off = jf_mod.StreamSettings(port=18120, buffer_mode="live", sync_progress=False)
        src_15b_off = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_15b_off, "SYNC15B",
                                            title="Sync Off", info=info_15b)
        srv_15b_off = jf_mod.RelayServer("url", src_15b_off, lambda _m: None,
                                         user_id="u2", user_name="LivingRoom", sync_interval_secs=0.5)
        srv_15b_off.start(open_browser=False)
        try:
            m_off = srv_15b_off.player_ctrl.meta_dict()
            _http_post_json("http://127.0.0.1:18120/_player/state", {
                "t": 500.0, "dur": 7200.0, "paused": True, "stream_id": m_off["stream_id"],
            })
            time.sleep(0.4)
        finally:
            srv_15b_off.stop()
        ud_after_off = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15B", user_id="u2")

        # >= 90% triggers auto-mark-watched on stop
        s_15b_w = jf_mod.StreamSettings(port=18121, buffer_mode="live", sync_progress=True)
        src_15b_w = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_15b_w, "SYNC15B",
                                          title="Sync Watched", info=info_15b)
        srv_15b_w = jf_mod.RelayServer("url", src_15b_w, lambda _m: None,
                                       user_id="u2", user_name="LivingRoom", sync_interval_secs=30.0)
        srv_15b_w.start(open_browser=False)
        try:
            m_w = srv_15b_w.player_ctrl.meta_dict()
            _http_post_json("http://127.0.0.1:18121/_player/state", {
                "t": 6600.0, "dur": 7200.0, "paused": True, "stream_id": m_w["stream_id"],
            })
        finally:
            sync_msg_w = srv_15b_w.stop()
        ud_after_w = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "SYNC15B", user_id="u2")

        check(
            "15b) PlaybackProgressSyncer runs periodic sync, stop finalize, >=90% auto-watched, URL guard & sync=Off",
            periodic_ok
            and ud_after_stop is not None and abs(ud_after_stop.position_seconds - 142.0) < 0.5
            and "02:22" in sync_msg_15b1
            and ud_after_url is not None and abs(ud_after_url.position_seconds - 142.0) < 0.5
            and ud_after_off is not None and abs(ud_after_off.position_seconds - 142.0) < 0.5
            and ud_after_w is not None and ud_after_w.played and ud_after_w.position_seconds == 0.0
            and "Marked as watched" in sync_msg_w,
            f"per={periodic_ok}, stop={ud_after_stop}/{sync_msg_15b1!r}, url={ud_after_url}, "
            f"off={ud_after_off}, w={ud_after_w}/{sync_msg_w!r}",
        )

        # 15c) Legacy Jellyfin (< 10.9) endpoint fallback (/Users/{uid}/...)
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False, extra_env={"MOCK_LEGACY_USERDATA": "1"})
        clear_log()
        ok_leg_p, _ = jf_mod.report_jellyfin_progress("http://127.0.0.1:18096", ITEM_ID, "LEG15C", 210.0, user_id="u2")
        ud_leg_p = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "LEG15C", user_id="u2")
        ok_leg_w, _ = jf_mod.mark_jellyfin_played("http://127.0.0.1:18096", ITEM_ID, "LEG15C", user_id="u2", played=True)
        ud_leg_w = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "LEG15C", user_id="u2")
        leg_lines = read_log()
        check(
            "15c) Legacy Jellyfin (<10.9) fallback uses /Users/{uid}/Items/{id}/UserData & /Users/{uid}/PlayedItems/{id}",
            ok_leg_p and ud_leg_p is not None and abs(ud_leg_p.position_seconds - 210.0) < 0.1
            and ok_leg_w and ud_leg_w is not None and ud_leg_w.played
            and any(f"POST /Users/u2/Items/{ITEM_ID}/UserData" in l for l in leg_lines)
            and any(f"POST /Users/u2/PlayedItems/{ITEM_ID}" in l for l in leg_lines),
            f"p=({ok_leg_p},{ud_leg_p}), w=({ok_leg_w},{ud_leg_w})",
        )

        # 15d) End-to-end PTY TUI: Jellyfin Resume prompt (5:15) + live 'j' Mark Watched menu + Home settings
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False, extra_env={"MOCK_RESUME_SECS": "315"})
        clear_log()
        home_15d = make_home()
        subprocess.run([sys.executable, APP, "--set-api-key", "TUI15D"],
                       env=env_for(home_15d), capture_output=True, text=True, timeout=10, check=True)
        m15_fd, s15_fd = pty.openpty()
        fcntl.ioctl(s15_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_15d = subprocess.Popen(
            [sys.executable, APP, "--port", "18122"],
            env=env_for(home_15d, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"}),
            stdin=s15_fd, stdout=s15_fd, stderr=s15_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_15d)
        os.close(s15_fd)
        c15_chunks = []
        c15_lock = threading.Lock()

        def r15():
            while True:
                try:
                    data = os.read(m15_fd, 4096)
                    if not data:
                        break
                    with c15_lock:
                        c15_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r15 = threading.Thread(target=r15, daemon=True)
        t_r15.start()

        def s15() -> str:
            with c15_lock:
                return strip_ansi("".join(c15_chunks))

        def w15(subs, timeout=8.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s15()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_15d.poll() is not None:
                    return False
                time.sleep(0.1)
            return False

        try:
            ok15_home = w15(["Jellyfin sync", "Jellyfin user"], 5.0, all_req=True)
            os.write(m15_fd, b"u")
            w15(["Paste Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m15_fd, b"j")
            time.sleep(0.15)
            os.write(m15_fd, b"\r")
            w15(["Jellyfin Stream URL"], 5.0)
            time.sleep(0.2)
            os.write(m15_fd, URL_NO_KEY.encode("utf-8"))
            time.sleep(0.2)
            os.write(m15_fd, b"\r")
            ok15_load = w15(['Loaded "Test Movie (2023)"', "Resume 00:05:15"], 8.0, all_req=True)

            # Start streaming -> Resume from Jellyfin prompt appears -> Enter resumes at 315s!
            mk_res = len(s15())
            os.write(m15_fd, b"s")
            ok15_prompt = w15(["Resume from Jellyfin at 00:05:15", "Start from beginning"], 6.0, all_req=True, since=mk_res)
            time.sleep(0.15)
            os.write(m15_fd, b"\r")
            ok15_run = w15(["STREAMING", "? shortcuts"], 10.0, all_req=True, since=mk_res)
            ok15_port = wait_port(18122, timeout=5.0)
            st_m15, _, b_m15 = fetch("http://127.0.0.1:18122/_player/meta", timeout=5.0) if ok15_port else (0, {}, b"")
            meta_15d = json.loads(b_m15.decode("utf-8")) if st_m15 == 200 else {}

            # Press 'j' -> Mark as watched on Jellyfin (Option 0)
            mk_j = len(s15())
            os.write(m15_fd, b"j")
            ok15_jmenu = w15(["Mark as watched on Jellyfin", "Save custom timestamp"], 5.0, all_req=True, since=mk_j)
            time.sleep(0.15)
            os.write(m15_fd, b"\r")
            ok15_marked = w15(["Marked watched"], 6.0, since=mk_j)
            ud_15d = jf_mod.fetch_item_user_data("http://127.0.0.1:18096", ITEM_ID, "TUI15D", user_id="u1")

            os.write(m15_fd, b"q")
            ok15_stopped = w15(["Stream stopped"], 6.0)
            time.sleep(0.2)
            os.write(m15_fd, b"q")
            try:
                rc_15d = p_15d.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_15d = -999
            scr_15d = s15()
            check(
                "15d) PTY TUI prompts Jellyfin Resume (05:15), resumes at 315s & live 'j' menu marks item watched",
                ok15_home and ok15_load and ok15_prompt and ok15_run
                and abs(meta_15d.get("start_pos", 0.0) - 315.0) < 0.5
                and ok15_jmenu and ok15_marked
                and ud_15d is not None and ud_15d.played
                and ok15_stopped and rc_15d == 0
                and "Traceback" not in scr_15d and not session_dirs(home_15d),
                f"home={ok15_home}, load={ok15_load}, prompt={ok15_prompt}, run={ok15_run}, "
                f"meta={meta_15d}, jmenu={ok15_jmenu}, marked={ok15_marked}, ud={ud_15d}, rc={rc_15d}",
            )
        finally:
            try:
                os.close(m15_fd)
            except OSError:
                pass
            t_r15.join(timeout=1.0)

        # 15e) CLI --help & headless --resume / --start-at / --user / --no-sync-progress
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False, extra_env={"MOCK_RESUME_SECS": "315"})
        home_15e = make_home()
        r_hlp15 = subprocess.run([sys.executable, APP, "--help"], env=env_for(home_15e),
                                 capture_output=True, text=True, timeout=10)
        p_15e = start_relay(
            [URL_NO_KEY, "--api-key", "HEAD15E", "--user", "LivingRoom",
             "--resume", "--no-sync-progress", "--buffer", "live", "--port", "18123"],
            home_15e, port=18123,
        )
        try:
            st_15e, _, b_15e = fetch("http://127.0.0.1:18123/_player/meta", timeout=5.0)
            meta_15e = json.loads(b_15e.decode("utf-8")) if st_15e == 200 else {}
        finally:
            out_15e, _ = stop_proc(p_15e)
        check(
            "15e) CLI --help exposes sync/user/resume flags & headless --resume starts at Jellyfin timestamp (315s)",
            r_hlp15.returncode == 0
            and "--no-sync-progress" in r_hlp15.stdout
            and "--set-user" in r_hlp15.stdout
            and "--user" in r_hlp15.stdout
            and "--resume" in r_hlp15.stdout
            and "--start-at" in r_hlp15.stdout
            and st_15e == 200 and abs(meta_15e.get("start_pos", 0.0) - 315.0) < 0.5
            and "Starting at      : 00:05:15" in out_15e
            and "Jellyfin sync    : Off" in out_15e,
            f"rc={r_hlp15.returncode}, meta={meta_15e}, out={out_15e!r}",
        )

        # ================================================================
        # 16) v2.15 Decluttered TUI footers & '?' Keyboard Shortcuts pop-up
        # ================================================================
        # 16a) Unit test for shortcut_sections() (Home & Streaming, MacBook lid vs desktop)
        home_lid = jf_mod.shortcut_sections("home", has_lid=True)
        home_nolid = jf_mod.shortcut_sections("home", has_lid=False)
        stream_lid = jf_mod.shortcut_sections("streaming", has_lid=True)
        stream_nolid = jf_mod.shortcut_sections("streaming", has_lid=False)
        home_keys_lid = {k for _, items in home_lid for k, _ in items}
        home_keys_nolid = {k for _, items in home_nolid for k, _ in items}
        stream_keys_lid = {k for _, items in stream_lid for k, _ in items}
        stream_keys_nolid = {k for _, items in stream_nolid for k, _ in items}
        check(
            "16a) shortcut_sections() covers Home & Streaming key-binds and gates 'w' on MacBook lid",
            {"u", "/", "n / N", "m", "d", "b", "w", "p", "k", "s", "?", "q"}.issubset(home_keys_lid)
            and "w" not in home_keys_nolid
            and {"Space / p", "e", "a / t", "j", "w", "n / N", "l", "c", "v", "o", "g / r", "?"}.issubset(stream_keys_lid)
            and "w" not in stream_keys_nolid,
            f"home={home_keys_lid}, stream={stream_keys_lid}",
        )

        # 16b) PTY TUI test: clean footers & '?' pop-up on both Home and Streaming screens
        stop_proc(mock, signal.SIGTERM)
        mock = start_mock(items_fail=False)
        home_16b = make_home()
        subprocess.run([sys.executable, APP, "--set-api-key", "HELP16B"],
                       env=env_for(home_16b), capture_output=True, text=True, timeout=10, check=True)
        m16_fd, s16_fd = pty.openpty()
        fcntl.ioctl(s16_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_16b = subprocess.Popen(
            [sys.executable, APP, "--port", "18124"],
            env=env_for(home_16b, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"}),
            stdin=s16_fd, stdout=s16_fd, stderr=s16_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_16b)
        os.close(s16_fd)
        c16_chunks = []
        c16_lock = threading.Lock()

        def r16():
            while True:
                try:
                    data = os.read(m16_fd, 4096)
                    if not data:
                        break
                    with c16_lock:
                        c16_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r16 = threading.Thread(target=r16, daemon=True)
        t_r16.start()

        def s16() -> str:
            with c16_lock:
                return strip_ansi("".join(c16_chunks))

        def w16(subs, timeout=8.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s16()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_16b.poll() is not None:
                    return False
                time.sleep(0.1)
            return False

        try:
            ok16_hfoot = w16(["? shortcuts", "q quit"], 5.0, all_req=True)
            h_init = s16()
            ok16_hclean = ("d HDR/SDR" not in h_init and "p presets" not in h_init)

            # Open '?' on Home screen, verify sections, close with '?'
            mk_hh = len(s16())
            os.write(m16_fd, b"?")
            ok16_hpop = w16(
                ["Keyboard shortcuts — Home", "NAVIGATION", "SOURCE & QUEUE", "Search Jellyfin library"],
                5.0, all_req=True, since=mk_hh,
            )
            time.sleep(0.15)
            os.write(m16_fd, b"?")
            time.sleep(0.2)

            # Load stream & start streaming -> verify clean streaming footer & '?' Streaming pop-up
            os.write(m16_fd, b"u")
            w16(["Paste Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m16_fd, b"j")
            time.sleep(0.15)
            os.write(m16_fd, b"\r")
            w16(["Jellyfin Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m16_fd, URL_NO_KEY.encode("utf-8"))
            time.sleep(0.15)
            os.write(m16_fd, b"\r")
            w16(['Loaded "Test Movie (2023)"'], 8.0)

            mk_st = len(s16())
            os.write(m16_fd, b"s")
            ok16_sfoot = w16(["STREAMING", "e edit", "? shortcuts", "q stop"], 10.0, all_req=True, since=mk_st)
            st_snap = s16()[mk_st:]
            ok16_sclean = ("c copy" not in st_snap and "o Safari" not in st_snap)

            mk_sh = len(s16())
            os.write(m16_fd, b"?")
            ok16_spop = w16(
                ["Keyboard shortcuts — Streaming", "LIVE STREAM & SYNC", "Jellyfin sync", "PLAYERS & TARGETS"],
                5.0, all_req=True, since=mk_sh,
            )
            time.sleep(0.15)
            os.write(m16_fd, b"\x1b")  # Esc closes pop-up without stopping stream
            time.sleep(0.2)
            os.write(m16_fd, b"q")
            ok16_stop = w16(["Stream stopped"], 6.0)
            time.sleep(0.2)
            os.write(m16_fd, b"q")
            try:
                rc_16b = p_16b.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_16b = -999
            scr_16b = s16()
            check(
                "16b) PTY TUI renders clean minimal footers and opens/closes '?' shortcuts pop-up on Home & Streaming",
                ok16_hfoot and ok16_hclean and ok16_hpop
                and ok16_sfoot and ok16_sclean and ok16_spop
                and ok16_stop and rc_16b == 0
                and "Traceback" not in scr_16b and not session_dirs(home_16b),
                f"hfoot={ok16_hfoot}, hclean={ok16_hclean}, hpop={ok16_hpop}, "
                f"sfoot={ok16_sfoot}, sclean={ok16_sclean}, spop={ok16_spop}, stop={ok16_stop}, rc={rc_16b}",
            )
        finally:
            try:
                os.close(m16_fd)
            except OSError:
                pass
            t_r16.join(timeout=1.0)

        # ================================================================
        # 17) v2.16 Automatic default subtitle track selection
        # ================================================================
        DEFSUB_ID = "cc33dd44ee55ff660011223344556677"
        DEFSUB_FLAG_ID = "dd44ee55ff6600112233445566778899"
        URL_DEFSUB = f"http://127.0.0.1:18096/Items/{DEFSUB_ID}/Download"

        # 17a) fetch_item_info() resolves DefaultSubtitleStreamIndex, falls back to IsDefault, keeps None otherwise & --tracks marks (default)
        info_ds = jf_mod.fetch_item_info("http://127.0.0.1:18096", DEFSUB_ID, "SUB17A")
        info_ds_flag = jf_mod.fetch_item_info("http://127.0.0.1:18096", DEFSUB_FLAG_ID, "SUB17A")
        info_ds_none = jf_mod.fetch_item_info("http://127.0.0.1:18096", ITEM_ID, "SUB17A")
        home_17a = make_home()
        r_tr17 = subprocess.run([sys.executable, APP, "--tracks", URL_DEFSUB, "--api-key", "SUB17A"],
                                env=env_for(home_17a), capture_output=True, text=True, timeout=10)
        check(
            "17a) fetch_item_info() resolves default_subtitle (MediaSource, IsDefault fallback, None) & --tracks labels (default)",
            info_ds.default_subtitle == 3
            and info_ds_flag.default_subtitle == 4
            and info_ds_none.default_subtitle is None
            and r_tr17.returncode == 0
            and "3  English - SUBRIP  (default)" in r_tr17.stdout,
            f"ds={info_ds.default_subtitle}, flag={info_ds_flag.default_subtitle}, "
            f"none={info_ds_none.default_subtitle}, tr_out={r_tr17.stdout!r}",
        )

        # 17b) Headless mode auto-selects default subtitle #3, and --subtitle-track -1 overrides it Off
        clear_log()
        p_17b1 = start_relay(
            [URL_DEFSUB, "--api-key", "SUB17B", "--buffer", "live", "--port", "18125"],
            home_17a, port=18125,
        )
        try:
            fetch(f"http://127.0.0.1:18125/Videos/{DEFSUB_ID}/master.m3u8")
            lines_17b1 = [l for l in read_log() if f"/Videos/{DEFSUB_ID}/master.m3u8" in l]
        finally:
            out_17b1, _ = stop_proc(p_17b1)

        clear_log()
        p_17b2 = start_relay(
            [URL_DEFSUB, "--api-key", "SUB17B", "--buffer", "live", "--subtitle-track", "-1", "--port", "18126"],
            home_17a, port=18126,
        )
        try:
            fetch(f"http://127.0.0.1:18126/Videos/{DEFSUB_ID}/master.m3u8")
            lines_17b2 = [l for l in read_log() if f"/Videos/{DEFSUB_ID}/master.m3u8" in l]
        finally:
            out_17b2, _ = stop_proc(p_17b2)

        check(
            "17b) Headless auto-selects default subtitle track & --subtitle-track -1 explicitly disables subtitles",
            any("subtitleStreamIndex=3" in l for l in lines_17b1)
            and "Subtitle track   : #3" in out_17b1
            and lines_17b2 and all("subtitleStreamIndex=" not in l for l in lines_17b2)
            and "Subtitle track   :" not in out_17b2,
            f"auto={lines_17b1[:1]}/{out_17b1!r}, off={lines_17b2[:1]}/{out_17b2!r}",
        )

        # 17c) PTY TUI auto-selects default subtitle (#3 ★) on load and marks ★ default in subtitle picker
        home_17c = make_home()
        subprocess.run([sys.executable, APP, "--set-api-key", "SUB17C"],
                       env=env_for(home_17c), capture_output=True, text=True, timeout=10, check=True)
        m17_fd, s17_fd = pty.openpty()
        fcntl.ioctl(s17_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_17c = subprocess.Popen(
            [sys.executable, APP, "--port", "18127"],
            env=env_for(home_17c, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"}),
            stdin=s17_fd, stdout=s17_fd, stderr=s17_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_17c)
        os.close(s17_fd)
        c17_chunks = []
        c17_lock = threading.Lock()

        def r17():
            while True:
                try:
                    data = os.read(m17_fd, 4096)
                    if not data:
                        break
                    with c17_lock:
                        c17_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r17 = threading.Thread(target=r17, daemon=True)
        t_r17.start()

        def s17() -> str:
            with c17_lock:
                return strip_ansi("".join(c17_chunks))

        def w17(subs, timeout=8.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s17()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_17c.poll() is not None:
                    return False
                time.sleep(0.1)
            return False

        try:
            w17(["Stream", "Start streaming"], 5.0, all_req=True)
            os.write(m17_fd, b"u")
            w17(["Paste Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m17_fd, b"j")
            time.sleep(0.15)
            os.write(m17_fd, b"\r")
            w17(["Jellyfin Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m17_fd, URL_DEFSUB.encode("utf-8"))
            time.sleep(0.15)
            os.write(m17_fd, b"\r")
            ok17_load = w17(['Loaded "Default Sub Movie (2025)"', "#3 English - SUBRIP ★"], 8.0, all_req=True)

            mk_p17 = len(s17())
            os.write(m17_fd, b"t")
            ok17_pick = w17(["Subtitles (", "#3", "★ default"], 5.0, all_req=True, since=mk_p17)
            time.sleep(0.15)
            os.write(m17_fd, b"\x1b")
            time.sleep(0.15)
            os.write(m17_fd, b"q")
            try:
                rc_17c = p_17c.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_17c = -999
            scr_17c = s17()
            check(
                "17c) PTY TUI auto-selects Default subtitle track (#3 ★) on load and marks '★ default' in picker",
                ok17_load and ok17_pick and rc_17c == 0 and "Traceback" not in scr_17c,
                f"load={ok17_load}, pick={ok17_pick}, rc={rc_17c}",
            )
        finally:
            try:
                os.close(m17_fd)
            except OSError:
                pass
            t_r17.join(timeout=1.0)

        # ================================================================
        # 18) v2.17 Soft subtitles across Direct, Transcoded, HLS, Cast & VLC
        # ================================================================
        # 18a) Pure unit tests for HLS master normalization, WebVTT cleanup/TS-map, shifting & playlist
        sub_eng_forced = jf_mod.Track(
            index=3, label="English - SUBRIP", codec="subrip",
            is_text=True, language="eng", is_forced=True, title="Signs & Songs",
        )
        sub_pgs = jf_mod.Track(
            index=4, label="English - PGSSUB", codec="pgssub",
            is_text=False, language="eng",
        )
        m_default_no = (
            "#EXTM3U\n"
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="s1",NAME="English",'
            'DEFAULT=NO,AUTOSELECT=NO,URI="old.m3u8?ApiKey=SECRET"\n'
            "#EXT-X-STREAM-INF:BANDWIDTH=4000000\n"
            "main.m3u8\n"
        )
        m_norm = jf_mod.ensure_hls_master_subtitles(m_default_no, sub_eng_forced, expect_sub=True)
        m_missing = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=4000000\nmain.m3u8\n"
        m_inj = jf_mod.ensure_hls_master_subtitles(m_missing, sub_eng_forced, expect_sub=True)
        m_strip = jf_mod.ensure_hls_master_subtitles(m_inj, sub_eng_forced, expect_sub=False, strip_subs=True)
        m_drop_bmp = jf_mod.ensure_hls_master_subtitles(m_default_no, sub_pgs, expect_sub=False)

        vtt_bom = b"\xef\xbb\xbfWEBVTT\n\n00:00:05.000 --> 00:00:08.500\nHello\n\n00:00:15.000 --> 00:00:18.000\nWorld\n"
        vtt_clean = jf_mod.clean_webvtt_bytes(vtt_bom, add_ts_map=False)
        vtt_ts = jf_mod.clean_webvtt_bytes(vtt_bom, add_ts_map=True)
        vtt_ts_126k = jf_mod.clean_webvtt_bytes(vtt_bom, add_ts_map=True, mpegts_pts=126000)
        vtt_ts_idem = jf_mod.clean_webvtt_bytes(vtt_ts, add_ts_map=True)
        vtt_shifted = jf_mod.shift_webvtt_bytes(vtt_bom, 10.0)
        sub_pl_ts = jf_mod.render_hls_subtitle_playlist(7200.4, "subtitles-hls.vtt").decode("utf-8")

        tl_prepend = jf_mod._track_label({
            "Title": "Signs & Songs", "DisplayTitle": "English - ASS",
            "Language": "eng", "Codec": "ass",
        })
        tl_nodup = jf_mod._track_label({
            "Title": "English", "DisplayTitle": "English - ASS",
            "Language": "eng", "Codec": "ass",
        })
        ass_raw = (
            b"\xef\xbb\xbf[Script Info]\nTitle: Default Aegisub file\nScriptType: v4.00+\n\n"
            b"[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            b"Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,Dropped\n"
            b"Dialogue: 0,0:00:03.50,0:00:06.25,Default,,0,0,0,,{\\b1}Kept{\\b0}\n"
        )
        ass_prep = jf_mod.prepare_ass_bytes(ass_raw, title="Full Subtitles (CR)", offset_secs=2.5).decode("utf-8")
        ts_pts_ok = False
        ts_none_ok = (jf_mod.detect_mpegts_start_pts(b"NOT_MPEGTS_DATA" * 40) is None)
        if shutil.which("ffmpeg"):
            with tempfile.TemporaryDirectory() as td_ts:
                tdp = Path(td_ts)
                subprocess.run([
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=black:s=160x90:d=2:r=24",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo:d=2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
                    "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
                    "-hls_segment_filename", str(tdp / "seg_%03d.ts"), str(tdp / "index.m3u8"),
                ], check=True)
                det_pts = jf_mod.detect_mpegts_start_pts((tdp / "seg_000.ts").read_bytes())
                ts_pts_ok = (det_pts == 126000)
        else:
            ts_pts_ok = True
        check(
            "18a) Soft-subtitle helpers rewrite DEFAULT=NO/NAME, track labels, MPEG-TS PTS/X-TIMESTAMP-MAP, ASS prep/shift & VTT cleanup",
            "DEFAULT=YES" in m_norm and "AUTOSELECT=YES" in m_norm and 'URI="subtitles.m3u8"' in m_norm
            and 'NAME="Signs & Songs"' in m_norm and 'LANGUAGE="eng"' in m_norm and "FORCED=YES" in m_norm
            and 'SUBTITLES="s1"' in m_norm
            and 'TYPE=SUBTITLES,GROUP-ID="subs"' in m_inj and 'NAME="Signs & Songs"' in m_inj
            and 'LANGUAGE="eng"' in m_inj and "FORCED=YES" in m_inj and 'SUBTITLES="subs"' in m_inj
            and "TYPE=SUBTITLES" not in m_strip and "SUBTITLES=" not in m_strip
            and "TYPE=SUBTITLES" not in m_drop_bmp and "SUBTITLES=" not in m_drop_bmp
            and not vtt_clean.startswith(b"\xef\xbb\xbf") and b"X-TIMESTAMP-MAP" not in vtt_clean
            and b"X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:0" in vtt_ts
            and b"X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:126000" in vtt_ts_126k
            and vtt_ts_idem.count(b"X-TIMESTAMP-MAP") == 1
            and b"Hello" not in vtt_shifted
            and b"00:00:05.000 --> 00:00:08.000" in vtt_shifted and b"World" in vtt_shifted
            and "#EXT-X-TARGETDURATION:7200" in sub_pl_ts and "subtitles-hls.vtt" in sub_pl_ts
            and "#EXT-X-ENDLIST" in sub_pl_ts
            and tl_prepend == "Signs & Songs - English - ASS"
            and tl_nodup == "English - ASS"
            and "Title: Full Subtitles (CR)" in ass_prep
            and "Dropped" not in ass_prep
            and "Dialogue: 0,0:00:01.00,0:00:03.75,Default,,0,0,0,,{\\b1}Kept{\\b0}" in ass_prep
            and ts_pts_ok and ts_none_ok,
            f"m_norm={m_norm!r}, tl=({tl_prepend!r},{tl_nodup!r}), ass={ass_prep!r}, ts=({ts_pts_ok},{ts_none_ok})",
        )

        # 18b) Transcoded H.264 + text subtitle #3: never Encode, injects missing master subs, TS X-TIMESTAMP-MAP, ?sub=sidecar & player flag
        clear_log()
        p_18b = start_relay(
            [URL_NO_KEY, "--api-key", "SUB18B", "--codec", "h264", "--audio-codec", "aac",
             "--subtitle-track", "3", "--buffer", "live", "--port", "18128"],
            home_17a, port=18128,
            extra_env={"MOCK_SUB_MODE": "omit", "MOCK_VTT_BOM": "1"},
        )
        try:
            st_mkv18, _, _ = fetch(f"http://127.0.0.1:18128/stream.mkv")
            st_m18, _, b_m18 = fetch(f"http://127.0.0.1:18128/Videos/{ITEM_ID}/master.m3u8")
            st_ms18, _, b_ms18 = fetch(f"http://127.0.0.1:18128/Videos/{ITEM_ID}/master.m3u8?sub=sidecar")
            st_sp18, _, b_sp18 = fetch(f"http://127.0.0.1:18128/Videos/{ITEM_ID}/subtitles.m3u8")
            st_vh18, _, b_vh18 = fetch(f"http://127.0.0.1:18128/Videos/{ITEM_ID}/subtitles-hls.vtt")
            st_vc18, _, b_vc18 = fetch(f"http://127.0.0.1:18128/Videos/{ITEM_ID}/subtitles.vtt")
            st_meta18, _, b_meta18 = fetch("http://127.0.0.1:18128/_player/meta")
            st_pl18, _, b_pl18 = fetch("http://127.0.0.1:18128/player")
            lines_18b = read_log()
        finally:
            out_18b, _ = stop_proc(p_18b)
        txt_m18 = b_m18.decode("utf-8", errors="replace")
        txt_ms18 = b_ms18.decode("utf-8", errors="replace")
        txt_sp18 = b_sp18.decode("utf-8", errors="replace")
        meta_18b = json.loads(b_meta18.decode("utf-8")) if st_meta18 == 200 else {}
        html_18b = b_pl18.decode("utf-8", errors="replace")
        check(
            "18b) Transcoded H.264 uses Embed (MKV) & Hls (HLS), never Encode, injects subs & serves TS/Cast VTT",
            st_mkv18 == 200 and st_m18 == 200 and st_ms18 == 200 and st_sp18 == 200
            and st_vh18 == 200 and st_vc18 == 200
            and any("/stream.mkv" in l and "subtitleStreamIndex=3" in l and "subtitleMethod=Embed" in l
                    and "subtitleMethod=Encode" not in l for l in lines_18b)
            and any("/master.m3u8" in l and "subtitleStreamIndex=3" in l and "subtitleMethod=Hls" in l
                    and "subtitleMethod=Encode" not in l for l in lines_18b)
            and "TYPE=SUBTITLES" in txt_m18 and "DEFAULT=YES" in txt_m18 and 'URI="subtitles.m3u8"' in txt_m18
            and "TYPE=SUBTITLES" not in txt_ms18 and "SUBTITLES=" not in txt_ms18
            and "subtitles-hls.vtt" in txt_sp18
            and not b_vh18.startswith(b"\xef\xbb\xbf") and b"X-TIMESTAMP-MAP=" in b_vh18
            and not b_vc18.startswith(b"\xef\xbb\xbf") and b"X-TIMESTAMP-MAP=" not in b_vc18
            and meta_18b.get("has_text_sub") is True
            and "subtitleDisplay: true" in html_18b and "activatePreferredTextTrack" in html_18b
            and "burned in" not in out_18b.lower() and "soft ·" in out_18b.lower(),
            f"m18={txt_m18!r}, ms18={txt_ms18!r}, vh={b_vh18!r}, vc={b_vc18!r}, out={out_18b!r}",
        )

        # 18c) Direct+Direct embedded sub keeps static=true MKV; bitmap pgssub burns in on auto & uses Embed/Drop on --subtitle-mode soft
        info_18c = jf_mod.fetch_item_info("http://127.0.0.1:18096", ITEM_ID, "SUB18C")
        s_18c_dir = jf_mod.StreamSettings(video_codec="direct", audio_codec="direct",
                                          subtitle_index=3, buffer_mode="disk")
        src_18c_dir = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_18c_dir, "SUB18C",
                                            default_audio=info_18c.default_audio, info=info_18c, mode="vlc")
        clear_log()
        p_18c = start_relay(
            [URL_NO_KEY, "--api-key", "SUB18C", "--codec", "h264", "--audio-codec", "aac",
             "--subtitle-track", "4", "--buffer", "live", "--port", "18129"],
            home_17a, port=18129,
        )
        try:
            fetch("http://127.0.0.1:18129/stream.mkv")
            st_mb18, _, b_mb18 = fetch(f"http://127.0.0.1:18129/Videos/{ITEM_ID}/master.m3u8")
            st_sb18, _, _ = fetch(f"http://127.0.0.1:18129/Videos/{ITEM_ID}/subtitles.m3u8")
            lines_18c = read_log()
        finally:
            out_18c, _ = stop_proc(p_18c)

        clear_log()
        p_18c_soft = start_relay(
            [URL_NO_KEY, "--api-key", "SUB18C", "--codec", "h264", "--audio-codec", "aac",
             "--subtitle-track", "4", "--subtitle-mode", "soft", "--buffer", "live", "--port", "18135"],
            home_17a, port=18135,
        )
        try:
            fetch("http://127.0.0.1:18135/stream.mkv")
            st_mbs18, _, b_mbs18 = fetch(f"http://127.0.0.1:18135/Videos/{ITEM_ID}/master.m3u8")
            st_sbs18, _, _ = fetch(f"http://127.0.0.1:18135/Videos/{ITEM_ID}/subtitles.m3u8")
            lines_18c_soft = read_log()
        finally:
            out_18c_soft, _ = stop_proc(p_18c_soft)

        check(
            "18c) Direct+Direct keeps static=true MKV; bitmap pgssub uses Encode on auto & Embed/Drop on --subtitle-mode soft",
            src_18c_dir.is_static_direct() is True
            and src_18c_dir.has_hls_text_subtitle() is True
            and any("/stream.mkv" in l and "subtitleStreamIndex=4" in l and "subtitleMethod=Encode" in l for l in lines_18c)
            and any("/master.m3u8" in l and "subtitleStreamIndex=4" in l and "subtitleMethod=Encode" in l for l in lines_18c)
            and st_mb18 == 200 and "TYPE=SUBTITLES" not in b_mb18.decode("utf-8", errors="replace")
            and st_sb18 == 404
            and "burned in" in out_18c.lower()
            and any("/stream.mkv" in l and "subtitleStreamIndex=4" in l and "subtitleMethod=Embed" in l
                    and "subtitleMethod=Encode" not in l for l in lines_18c_soft)
            and any("/master.m3u8" in l and "subtitleStreamIndex=4" in l and "subtitleMethod=Drop" in l
                    and "subtitleMethod=Encode" not in l for l in lines_18c_soft)
            and st_mbs18 == 200 and "TYPE=SUBTITLES" not in b_mbs18.decode("utf-8", errors="replace")
            and st_sbs18 == 404
            and "burned in" not in out_18c_soft.lower(),
            f"static={src_18c_dir.is_static_direct()}, auto={lines_18c}/{out_18c!r}, soft={lines_18c_soft}/{out_18c_soft!r}",
        )

        # 18d) Google Cast with transcoded H.264 + text subtitle sends WebVTT sidecar & ?sub=sidecar stream URL
        mock_cast_18d = MockCastReceiver(port=18010)
        try:
            clear_log()
            mock_cast_18d.clear()
            p_18d = start_relay(
                [URL_NO_KEY, "--api-key", "SUB18D", "--cast-device", "127.0.0.1:18010",
                 "--codec", "h264", "--audio-codec", "aac", "--subtitle-track", "3",
                 "--cast-prebuffer", "0", "--port", "18130"],
                home_17a, port=18130,
            )
            try:
                dl_18d = time.monotonic() + 12.0
                load_18d = None
                while time.monotonic() < dl_18d:
                    with mock_cast_18d.lock:
                        loads = [m for m in mock_cast_18d.messages if m["payload"].get("type") == "LOAD"]
                        if loads:
                            load_18d = loads[0]
                            break
                    time.sleep(0.1)
                media_18d = (load_18d["payload"].get("media") or {}) if load_18d else {}
                tracks_18d = media_18d.get("tracks") or []
                cid_18d = media_18d.get("contentId", "")
            finally:
                stop_proc(p_18d)
            check(
                "18d) Google Cast with transcoded H.264 + text sub sends WebVTT sidecar & ?sub=sidecar URL",
                load_18d is not None
                and cid_18d.endswith(f"/Videos/{ITEM_ID}/master.m3u8?sub=sidecar")
                and load_18d["payload"].get("activeTrackIds") == [1]
                and len(tracks_18d) == 1
                and tracks_18d[0].get("trackContentId", "").endswith(f"/Videos/{ITEM_ID}/subtitles.vtt"),
                f"cid={cid_18d!r}, payload={load_18d['payload'] if load_18d else None}",
            )
        finally:
            mock_cast_18d.close()

        # 18e) VlcSession subtitle flags: static Direct MKV (--sub-track ordinal / -1), transcoded MKV (--sub-track 0), HLS (--sub-file + ?sub=sidecar)
        home_18e = make_home()
        argv_18e = home_18e / "vlc_argv.json"
        fake_vlc_18e = home_18e / "fake_vlc.py"
        fake_vlc_18e.write_text(
            f"#!{sys.executable}\n"
            "import json, signal, sys, time\n"
            f"with open({str(argv_18e)!r}, 'w', encoding='utf-8') as f:\n"
            "    json.dump(sys.argv[1:], f)\n"
            "stop = False\n"
            "def _s(a, b):\n"
            "    global stop; stop = True\n"
            "signal.signal(signal.SIGTERM, _s)\n"
            "while not stop:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        fake_vlc_18e.chmod(0o755)
        mock_vlc_18e = MockVlcHttpServer("VLC18EPW")

        def run_vlc_case(srv):
            argv_18e.unlink(missing_ok=True)
            srv.start(open_browser=False, open_vlc=False)
            srv.start_vlc(http_port=mock_vlc_18e.port, http_password="VLC18EPW")
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl and not argv_18e.exists():
                time.sleep(0.05)
            time.sleep(0.1)
            argv = json.loads(argv_18e.read_text(encoding="utf-8")) if argv_18e.exists() else []
            sub_dir = srv.vlc_session._sub_temp_dir if srv.vlc_session else None
            sub_ok = False
            if "--sub-file" in argv:
                sf = Path(argv[argv.index("--sub-file") + 1])
                if sf.exists():
                    sf_bytes = sf.read_bytes()
                    sub_ok = (b"WEBVTT" in sf_bytes or b"[Script Info]" in sf_bytes or b"-->" in sf_bytes)
            srv.stop()
            sub_cleaned = (sub_dir is None) or (not sub_dir.exists())
            return argv, sub_ok, sub_cleaned

        try:
            # Static Direct MKV + embedded text sub #3 -> --sub-track 0 (no --sub-file)
            s_18e1 = jf_mod.StreamSettings(video_codec="direct", audio_codec="direct",
                                           subtitle_index=3, port=18131, buffer_mode="disk")
            src_18e1 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_18e1, "V18E1",
                                             title="Sub Direct", default_audio=info_18c.default_audio,
                                             info=info_18c, mode="vlc")
            srv_18e1 = jf_mod.RelayServer("vlc", src_18e1, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            av1, _, cl1 = run_vlc_case(srv_18e1)

            # Static Direct MKV + subtitles Off -> --sub-track -1
            s_18e2 = jf_mod.StreamSettings(video_codec="direct", audio_codec="direct",
                                           subtitle_index=None, port=18132, buffer_mode="disk")
            src_18e2 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_18e2, "V18E2",
                                             title="Sub Off", default_audio=info_18c.default_audio,
                                             info=info_18c, mode="vlc")
            srv_18e2 = jf_mod.RelayServer("vlc", src_18e2, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            av2, _, cl2 = run_vlc_case(srv_18e2)

            # Transcoded live HLS VOD + SRT text sub #3 -> master.m3u8?sub=sidecar + --sub-file sub.eng.srt + --sub-description
            s_18e3 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac",
                                           subtitle_index=3, port=18133, buffer_mode="live")
            src_18e3 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_18e3, "V18E3",
                                             title="Sub Live", default_audio=info_18c.default_audio,
                                             info=info_18c, mode="vlc")
            srv_18e3 = jf_mod.RelayServer("vlc", src_18e3, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            hls_url_3 = src_18e3.hls_master_url()
            av3, sf3_ok, cl3 = run_vlc_case(srv_18e3)

            # Transcoded disk HLS VOD + SRT text sub #3 in Direct VLC -> zero client FFmpeg, --sub-file sub.eng.srt + --sub-description
            s_18e4 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac",
                                           subtitle_index=3, port=18134, buffer_mode="disk")
            src_18e4 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_18e4, "V18E4",
                                             title="Sub HLS", default_audio=info_18c.default_audio,
                                             info=info_18c, mode="vlc")
            srv_18e4 = jf_mod.RelayServer("vlc", src_18e4, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            hls_url_4 = src_18e4.hls_master_url()
            av4, sf4_ok, cl4 = run_vlc_case(srv_18e4)

            orig_find_ff = jf_mod.find_ffmpeg
            try:
                jf_mod.find_ffmpeg = lambda: None
                s_18e4_fb = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac",
                                                  subtitle_index=3, port=18146, buffer_mode="disk")
                src_18e4_fb = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_18e4_fb, "V18E4FB",
                                                    title="Sub HLS NoFF", default_audio=info_18c.default_audio,
                                                    info=info_18c, mode="vlc")
                srv_18e4_fb = jf_mod.RelayServer("vlc", src_18e4_fb, lambda _m: None, vlc_binary=str(fake_vlc_18e))
                cfg_18e4_fb = srv_18e4_fb.vlc_subtitle_config()
                srv_18e4_fb.stop()
            finally:
                jf_mod.find_ffmpeg = orig_find_ff

            # External SRT sub on Direct MKV -> downloads sub.eng.srt + --sub-description "Director Notes" (temp dir cleaned on stop)
            ext_sub_18e5 = jf_mod.Track(
                index=9, label="Director Notes", title="Director Notes",
                codec="subrip", is_external=True, is_text=True, language="eng",
            )
            info_18e5 = jf_mod.ItemInfo(
                info_18c.name, info_18c.media_source_id, info_18c.audio,
                list(info_18c.subtitles) + [ext_sub_18e5], info_18c.default_audio,
                video=info_18c.video, runtime_seconds=info_18c.runtime_seconds,
            )
            s_18e5 = jf_mod.StreamSettings(video_codec="direct", audio_codec="direct",
                                           subtitle_index=9, port=18135, buffer_mode="disk")
            src_18e5 = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_18e5, "V18E5",
                                             title="Sub Ext", default_audio=info_18e5.default_audio,
                                             info=info_18e5, mode="vlc")
            srv_18e5 = jf_mod.RelayServer("vlc", src_18e5, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            av5_ext, sf5_ext_ok, cl5_ext = run_vlc_case(srv_18e5)

            # 18g) Transcoded Direct VLC soft ASS -> HLS VOD (subtitleMethod=Drop) + --sub-file sub.eng.ass + --sub-description + --ssa-fontsdir vs burn-in
            info_ep2_18g = jf_mod.fetch_item_info("http://127.0.0.1:18096", EPISODE2_ID, "V18G")
            s_18g5 = jf_mod.StreamSettings(video_codec="direct", audio_codec="aac",
                                           subtitle_index=4, port=18136, buffer_mode="disk")
            src_18g5 = jf_mod.JellyfinSource("http://127.0.0.1:18096", EPISODE2_ID, s_18g5, "V18G5",
                                             title="ASS Audio Transcode", default_audio=info_ep2_18g.default_audio,
                                             info=info_ep2_18g, mode="vlc")
            srv_18g5 = jf_mod.RelayServer("vlc", src_18g5, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            hls_url_5 = src_18g5.hls_master_url()
            av5, sf5_ok, cl5 = run_vlc_case(srv_18g5)

            # Transcoded video + ASS + subtitle_mode="auto" in Direct VLC -> STILL soft (--sub-file + --ssa-fontsdir)!
            s_18g6 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac",
                                           subtitle_index=4, subtitle_mode="auto",
                                           port=18137, buffer_mode="disk")
            src_18g6 = jf_mod.JellyfinSource("http://127.0.0.1:18096", EPISODE2_ID, s_18g6, "V18G6",
                                             title="ASS Auto VLC", default_audio=info_ep2_18g.default_audio,
                                             info=info_ep2_18g, mode="vlc")
            srv_18g6 = jf_mod.RelayServer("vlc", src_18g6, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            hls_url_6 = src_18g6.hls_master_url()
            av6, sf6_ok, cl6 = run_vlc_case(srv_18g6)

            # Transcoded video + ASS + subtitle_mode="burn" in Direct VLC -> server-side Encode, NO sidecar/fontsdir!
            s_18g7 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac",
                                           subtitle_index=4, subtitle_mode="burn",
                                           port=18143, buffer_mode="disk")
            src_18g7 = jf_mod.JellyfinSource("http://127.0.0.1:18096", EPISODE2_ID, s_18g7, "V18G7",
                                             title="ASS Burn VLC", default_audio=info_ep2_18g.default_audio,
                                             info=info_ep2_18g, mode="vlc")
            srv_18g7 = jf_mod.RelayServer("vlc", src_18g7, lambda _m: None, vlc_binary=str(fake_vlc_18e))
            hls_url_7 = src_18g7.hls_master_url()
            av7, _, cl7 = run_vlc_case(srv_18g7)

            # Fallback check: failed sidecar download strips ?sub=sidecar & restores --sub-track 0
            dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            dead_sock.bind(("127.0.0.1", 0))
            dead_port = dead_sock.getsockname()[1]
            dead_sock.close()
            argv_18e.unlink(missing_ok=True)
            sess_fb = jf_mod.VlcSession(
                lambda _m: None, vlc_binary=str(fake_vlc_18e),
                http_port=mock_vlc_18e.port, http_password="VLC18EPW",
                window_controller=lambda _v: True,
            )
            sess_fb.start_playback(
                f"http://127.0.0.1:18144/Videos/{EPISODE2_ID}/master.m3u8?sub=sidecar",
                "Fallback Sub",
                subtitle_track_index=None,
                subtitle_vtt_url=f"http://127.0.0.1:{dead_port}/nonexistent/Stream.ass",
                subtitle_name="Full Subtitles (CR)",
                subtitle_lang="eng",
            )
            dl_fb = time.monotonic() + 4.0
            while time.monotonic() < dl_fb and not argv_18e.exists():
                time.sleep(0.05)
            av_fb = json.loads(argv_18e.read_text(encoding="utf-8")) if argv_18e.exists() else []
            sess_fb.stop_and_close()

            # Real named ASS sidecar check -> sub.eng.ass + --sub-description + Title populated
            argv_18e.unlink(missing_ok=True)
            sess_named_ass = jf_mod.VlcSession(
                lambda _m: None, vlc_binary=str(fake_vlc_18e),
                http_port=mock_vlc_18e.port, http_password="VLC18EPW",
                window_controller=lambda _v: True,
            )
            sess_named_ass.start_playback(
                f"http://127.0.0.1:18144/Videos/{EPISODE2_ID}/master.m3u8?sub=sidecar",
                "Named ASS",
                subtitle_track_index=None,
                subtitle_vtt_url=src_18g5.external_subtitle_url(4, "ass"),
                subtitle_headers=src_18g5.headers(),
                subtitle_name="Full Subtitles (CR)",
                subtitle_lang="eng",
                font_attachments=[(att, src_18g5.attachment_url(att)) for att in info_ep2_18g.attachments],
            )
            dl_na = time.monotonic() + 4.0
            while time.monotonic() < dl_na and not argv_18e.exists():
                time.sleep(0.05)
            av_na = json.loads(argv_18e.read_text(encoding="utf-8")) if argv_18e.exists() else []
            na_sf = av_na[av_na.index("--sub-file") + 1] if "--sub-file" in av_na else ""
            na_fd = av_na[av_na.index("--ssa-fontsdir") + 1] if "--ssa-fontsdir" in av_na else ""
            na_desc = av_na[av_na.index("--sub-description") + 1] if "--sub-description" in av_na else ""
            na_text = Path(na_sf).read_text(encoding="utf-8") if (na_sf and Path(na_sf).exists()) else ""
            na_fonts_ok = bool(na_fd and Path(na_fd).is_dir() and any(p.name.endswith("AnimeFont.ttf") for p in Path(na_fd).iterdir()))
            sess_named_ass.stop_and_close()
            na_cleaned = (not na_sf or not Path(na_sf).exists()) and (not na_fd or not Path(na_fd).exists())
        finally:
            mock_vlc_18e.close()

        sf3_arg = av3[av3.index("--sub-file") + 1] if "--sub-file" in av3 else ""
        sf4_arg = av4[av4.index("--sub-file") + 1] if "--sub-file" in av4 else ""
        sf5_ext_arg = av5_ext[av5_ext.index("--sub-file") + 1] if "--sub-file" in av5_ext else ""
        av3_ok = (
            "subtitleMethod=Drop" in hls_url_3 and "subtitleStreamIndex" not in hls_url_3
            and "--sub-file" in av3 and Path(sf3_arg).name == "sub.eng.srt" and sf3_ok
            and "--sub-description" in av3 and "--ssa-fontsdir" not in av3
            and any("master.m3u8?sub=sidecar" in a for a in av3)
        )
        av4_ok = (
            "subtitleMethod=Drop" in hls_url_4 and "subtitleStreamIndex" not in hls_url_4
            and "--sub-file" in av4 and Path(sf4_arg).name == "sub.eng.srt" and sf4_ok
            and "--sub-description" in av4 and "--ssa-fontsdir" not in av4
            and any("master.m3u8?sub=sidecar" in a for a in av4)
        )
        cfg_18e4_fb_ok = (
            cfg_18e4_fb[0] is None and cfg_18e4_fb[2] is True
            and bool(cfg_18e4_fb[1] and "Stream.srt" in cfg_18e4_fb[1])
        )
        check(
            "18e) VlcSession uses Direct MKV (--sub-track ordinal/-1), HLS VOD + --sub-file/--sub-description for transcoded SRT (0 ffmpeg), & sidecar for external subs",
            "--sub-track" in av1 and av1[av1.index("--sub-track") + 1] == "0" and "--sub-file" not in av1 and cl1
            and "--sub-track" in av2 and av2[av2.index("--sub-track") + 1] == "-1" and cl2
            and av3_ok and cl3 and av4_ok and cfg_18e4_fb_ok and cl4
            and "--sub-file" in av5_ext and Path(sf5_ext_arg).name == "sub.eng.srt"
            and "--sub-description" in av5_ext and av5_ext[av5_ext.index("--sub-description") + 1] == "Director Notes"
            and sf5_ext_ok and cl5_ext,
            f"av1={av1}, av2={av2}, av3={av3}, av4={av4} (fb={cfg_18e4_fb}), av5_ext={av5_ext}, cl={(cl1,cl2,cl3,cl4,cl5_ext)}",
        )

        # 18f) Subtitle mode (auto/soft/burn) rules for ASS/SRT/Direct + parser & Preset round-trip
        info_ep2_18f = jf_mod.fetch_item_info("http://127.0.0.1:18096", EPISODE2_ID, "K18F")
        src_18f_ass_auto = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", EPISODE2_ID,
            jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=4, subtitle_mode="auto"),
            "K18F", default_audio=info_ep2_18f.default_audio, info=info_ep2_18f,
        )
        src_18f_ass_soft = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", EPISODE2_ID,
            jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=4, subtitle_mode="soft"),
            "K18F", default_audio=info_ep2_18f.default_audio, info=info_ep2_18f,
        )
        src_18f_ass_dir = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", EPISODE2_ID,
            jf_mod.StreamSettings(video_codec="direct", audio_codec="direct", subtitle_index=4, subtitle_mode="auto"),
            "K18F", default_audio=info_ep2_18f.default_audio, info=info_ep2_18f,
        )
        src_18f_srt_auto = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", EPISODE2_ID,
            jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=3, subtitle_mode="auto"),
            "K18F", default_audio=info_ep2_18f.default_audio, info=info_ep2_18f,
        )
        src_18f_srt_burn = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", EPISODE2_ID,
            jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=3, subtitle_mode="burn"),
            "K18F", default_audio=info_ep2_18f.default_audio, info=info_ep2_18f,
        )
        src_18f_dir_burn = jf_mod.JellyfinSource(
            "http://127.0.0.1:18096", EPISODE2_ID,
            jf_mod.StreamSettings(video_codec="direct", audio_codec="aac", subtitle_index=4, subtitle_mode="burn"),
            "K18F", default_audio=info_ep2_18f.default_audio, info=info_ep2_18f,
        )
        bad_sm_raised = False
        try:
            jf_mod.parse_subtitle_mode("invalid-mode")
        except ValueError:
            bad_sm_raised = True
        p_18f_burn = jf_mod.Preset.from_dict({"name": "X", "subtitle_mode": "burn"})
        p_18f_def = jf_mod.Preset(name="Y")
        check(
            "18f) Subtitle mode auto/soft/burn rules for ASS, SRT & Direct, parse_subtitle_mode() & Preset round-trip",
            src_18f_ass_auto.subtitle_burned_in() is True
            and src_18f_ass_auto._stream_params(True)["subtitleMethod"] == "Encode"
            and src_18f_ass_auto._stream_params(False)["subtitleMethod"] == "Encode"
            and src_18f_ass_auto.has_hls_text_subtitle() is False
            and src_18f_ass_soft.subtitle_burned_in() is False
            and src_18f_ass_soft._stream_params(True)["subtitleMethod"] == "Hls"
            and src_18f_ass_soft._stream_params(False)["subtitleMethod"] == "Embed"
            and src_18f_ass_dir.subtitle_burned_in() is False
            and src_18f_ass_dir.is_static_direct() is True
            and src_18f_srt_auto.subtitle_burned_in() is False
            and src_18f_srt_auto._stream_params(True)["subtitleMethod"] == "Hls"
            and src_18f_srt_auto._stream_params(False)["subtitleMethod"] == "Embed"
            and src_18f_srt_burn.subtitle_burned_in() is True
            and src_18f_srt_burn._stream_params(True)["subtitleMethod"] == "Encode"
            and src_18f_srt_burn._stream_params(False)["subtitleMethod"] == "Encode"
            and src_18f_dir_burn.subtitle_burned_in() is False
            and jf_mod.parse_subtitle_mode("burn-in") == "burn"
            and bad_sm_raised
            and p_18f_burn.to_dict().get("subtitle_mode") == "burn"
            and "subtitle_mode" not in p_18f_def.to_dict(),
            f"ass_auto={src_18f_ass_auto.subtitle_burned_in()}/{src_18f_ass_auto._stream_params(True).get('subtitleMethod')}, "
            f"ass_soft={src_18f_ass_soft._stream_params(True).get('subtitleMethod')}, "
            f"srt_auto={src_18f_srt_auto._stream_params(True).get('subtitleMethod')}, "
            f"srt_burn={src_18f_srt_burn._stream_params(True).get('subtitleMethod')}",
        )

        sf5_arg = av5[av5.index("--sub-file") + 1] if "--sub-file" in av5 else ""
        sf6_arg = av6[av6.index("--sub-file") + 1] if "--sub-file" in av6 else ""
        check(
            "18g) Direct VLC soft ASS uses server-side HLS VOD (Drop) + --sub-file sub.eng.ass + --sub-description + --ssa-fontsdir (auto & audio-only), burn uses Encode, & sidecar fallback works",
            "subtitleMethod=Drop" in hls_url_5 and "subtitleStreamIndex" not in hls_url_5
            and "--sub-file" in av5 and Path(sf5_arg).name == "sub.eng.ass" and sf5_ok
            and "--sub-description" in av5 and av5[av5.index("--sub-description") + 1] == "Full Subtitles (CR)"
            and "--ssa-fontsdir" in av5 and any("master.m3u8?sub=sidecar" in a for a in av5) and cl5
            and "subtitleMethod=Drop" in hls_url_6 and "subtitleStreamIndex" not in hls_url_6
            and "--sub-file" in av6 and Path(sf6_arg).name == "sub.eng.ass" and sf6_ok
            and "--sub-description" in av6 and av6[av6.index("--sub-description") + 1] == "Full Subtitles (CR)"
            and "--ssa-fontsdir" in av6 and any("master.m3u8?sub=sidecar" in a for a in av6) and cl6
            and "subtitleMethod=Encode" in hls_url_7 and "subtitleStreamIndex=4" in hls_url_7
            and "--sub-file" not in av7 and "--sub-description" not in av7 and "--ssa-fontsdir" not in av7
            and not any("sub=sidecar" in a for a in av7) and cl7
            and not any("sub=sidecar" in a for a in av_fb)
            and "--sub-track" in av_fb and av_fb[av_fb.index("--sub-track") + 1] == "0"
            and Path(na_sf).name == "sub.eng.ass" and na_desc == "Full Subtitles (CR)"
            and "Title: Full Subtitles (CR)" in na_text and na_fonts_ok and na_cleaned
            and info_ep2_18g.subtitles[1].title == "Full Subtitles (CR)"
            and "Full Subtitles (CR)" in info_ep2_18g.subtitles[1].label
            and len(info_ep2_18g.attachments) == 1 and info_ep2_18g.attachments[0].filename == "AnimeFont.ttf",
            f"hls=({hls_url_5},{hls_url_6},{hls_url_7}), av5={av5}, av6={av6}, av7={av7}, av_fb={av_fb}, "
            f"na=({na_sf!r},{na_desc!r},{na_fonts_ok},{na_cleaned})",
        )

        # 18j) End-to-end v2.17.3 server-side HLS VOD + VLC --sub-file/--sub-description/--ssa-fontsdir (flat fonts, 404 resilience, timestamp sync, image burn-in, sub off, URL/Cast/AirPlay labels)
        j18_shift = jf_mod.shift_srt_bytes(
            (
                "1\n00:00:00,500 --> 00:00:01,500\nToo Early\n\n"
                "2\n00:00:03,000 --> 00:00:05,000\nShifted Line\n"
            ).encode("utf-8"),
            2.0,
        ).decode("utf-8")
        j18_shift_ok = (
            "Too Early" not in j18_shift
            and "00:00:01,000 --> 00:00:03,000" in j18_shift
            and j18_shift.startswith("1\n00:00:01,000")
        )
        j18_hls_vod_ok = False
        j18_fonts_ok = False
        j18_u16_und_ok = False
        j18_non_ass_ok = False
        j18_img_off_ok = False
        j18_sync_ok = False
        j18_url_labels_ok = False
        j18_cleanup_ok = False
        j18_diag = ""
        with tempfile.TemporaryDirectory() as td_j:
            jp = Path(td_j)
            ass_txt_j = (
                "[Script Info]\r\nScriptType: v4.00+\r\nTitle: Default Aegisub File\r\n\r\n"
                "[V4+ Styles]\r\n"
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\r\n"
                "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\r\n\r\n"
                "[Events]\r\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\r\n"
                "Dialogue: 0,0:00:00.50,0:00:03.50,Default,,0,0,0,,Hello HLS ASS\r\n"
                "Dialogue: 0,0:02:05.00,0:02:08.00,Default,,0,0,0,,Sync At 125s\r\n"
            )
            srt_bytes_j = b"1\n00:00:00,500 --> 00:00:03,500\nHello SRT\n"
            vtt_bytes_j = b"WEBVTT\n\n00:00:00.500 --> 00:00:03.500\nHello VTT\n"
            font_ttf_j = b"\x00\x01\x00\x00" + b"T" * 256
            font_otf_j = b"OTTO" + b"O" * 256
            j_cfg = {"utf16_ass": False, "omit_vod_tag": True}
            j_reqs: list[str] = []

            class _HlsVodJfHandler(BaseHTTPRequestHandler):
                def log_message(self, *a): pass
                def _wb(self, code, data, ctype):
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                def do_GET(self):
                    j_reqs.append(self.path)
                    u = urllib.parse.urlsplit(self.path)
                    if u.path.endswith("/master.m3u8"):
                        body = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=5000000\nmain.m3u8?ApiKey=SEC\n".encode("utf-8")
                        return self._wb(200, body, "application/vnd.apple.mpegurl")
                    if u.path.endswith("/main.m3u8"):
                        lines_m = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:6", "#EXT-X-MEDIA-SEQUENCE:0"]
                        if not j_cfg["omit_vod_tag"]:
                            lines_m.append("#EXT-X-PLAYLIST-TYPE:VOD")
                        for k_s in range(30):
                            lines_m.extend(["#EXTINF:6.000,", f"hls1/main/{k_s}.ts?ApiKey=SEC"])
                        lines_m.append("#EXT-X-ENDLIST")
                        return self._wb(200, ("\n".join(lines_m) + "\n").encode("utf-8"), "application/vnd.apple.mpegurl")
                    if "/hls1/main/" in u.path:
                        return self._wb(200, b"TSSEG" * 64, "video/mp2t")
                    if u.path.endswith(".ass"):
                        payload = ass_txt_j.encode("utf-16") if j_cfg["utf16_ass"] else ass_txt_j.encode("utf-8")
                        return self._wb(200, payload, "text/x-ssa")
                    if u.path.endswith(".srt"):
                        return self._wb(200, srt_bytes_j, "text/plain; charset=utf-8")
                    if u.path.endswith(".vtt"):
                        return self._wb(200, vtt_bytes_j, "text/vtt")
                    if u.path.endswith("/Attachments/4"):
                        return self._wb(200, font_ttf_j, "application/x-truetype-font")
                    if u.path.endswith("/Attachments/7"):
                        return self._wb(200, font_otf_j, "application/vnd.ms-opentype")
                    if u.path.endswith("/Attachments/8"):
                        return self._wb(404, b"missing font", "text/plain")
                    if u.path.endswith("/Attachments/9"):
                        return self._wb(200, b"\xff\xd8\xff\xe0JPEG", "image/jpeg")
                    return self._wb(404, b"", "text/plain")
                def do_DELETE(self):
                    return self._wb(204, b"", "text/plain")

            j_srv = ThreadingHTTPServer(("127.0.0.1", 0), _HlsVodJfHandler)
            j_port = j_srv.server_address[1]
            threading.Thread(target=j_srv.serve_forever, daemon=True).start()

            def _free_port_j() -> int:
                sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sk.bind(("127.0.0.1", 0))
                pt = sk.getsockname()[1]
                sk.close()
                return pt

            argv_j_file = jp / "vlc_j_argv.json"
            fake_vlc_j = jp / "fake_vlc_j.py"
            fake_vlc_j.write_text(
                f"#!{sys.executable}\n"
                "import json, signal, sys, time\n"
                f"with open({str(argv_j_file)!r}, 'w', encoding='utf-8') as f:\n"
                "    json.dump(sys.argv[1:], f)\n"
                "stop = False\n"
                "def _s(a, b):\n"
                "    global stop; stop = True\n"
                "signal.signal(signal.SIGTERM, _s)\n"
                "while not stop:\n"
                "    time.sleep(0.05)\n",
                encoding="utf-8",
            )
            fake_vlc_j.chmod(0o755)
            mock_vlc_j = MockVlcHttpServer("VLCJPW")

            def _run_j_vlc(srv_obj, start_pos_override=None):
                argv_j_file.unlink(missing_ok=True)
                srv_obj.start(open_browser=False, open_vlc=False)
                srv_obj.start_vlc(start_position_secs=start_pos_override,
                                  http_port=mock_vlc_j.port, http_password="VLCJPW")
                dl_j = time.monotonic() + 5.0
                while time.monotonic() < dl_j and not argv_j_file.exists():
                    time.sleep(0.05)
                time.sleep(0.05)
                av = json.loads(argv_j_file.read_text(encoding="utf-8")) if argv_j_file.exists() else []
                sf_p = Path(av[av.index("--sub-file") + 1]) if "--sub-file" in av else None
                fd_p = Path(av[av.index("--ssa-fontsdir") + 1]) if "--ssa-fontsdir" in av else None
                sf_txt = sf_p.read_text(encoding="utf-8") if (sf_p and sf_p.exists()) else ""
                fd_files = sorted(p.name for p in fd_p.iterdir()) if (fd_p and fd_p.is_dir()) else []
                fd_subdirs = [p.name for p in fd_p.iterdir() if p.is_dir()] if (fd_p and fd_p.is_dir()) else []
                return av, sf_p, sf_txt, fd_p, fd_files, fd_subdirs

            j_iid = "aaaa2222bbbb3333cccc4444dddd5555"
            j_ass_sub = jf_mod.Track(2, "Full Subtitles (CR) - English (ASS)", True,
                                     codec="ass", is_text=True, language="eng", title="Full Subtitles (CR)")
            j_und_ass = jf_mod.Track(5, "Untitled ASS", True,
                                     codec="ass", is_text=True, language="und", title="UTF16 ASS")
            j_srt_sub = jf_mod.Track(3, "English SRT", True,
                                     codec="subrip", is_text=True, language="eng", title="English SRT")
            j_vtt_sub = jf_mod.Track(6, "Plain VTT", True,
                                     codec="webvtt", is_text=True, language="", title="Plain VTT")
            j_img_sub = jf_mod.Track(4, "English PGS", False,
                                     codec="pgssub", is_text=False, language="eng", title="English PGS")
            j_aud = jf_mod.Track(1, "Japanese AAC", True, codec="aac", language="jpn", title="Japanese")
            j_atts = [
                jf_mod.MediaAttachment(4, "AnimeFont.ttf", "application/x-truetype-font"),
                jf_mod.MediaAttachment(7, ".Weird/Sub/Bold.otf", "application/vnd.ms-opentype"),
                jf_mod.MediaAttachment(8, "Missing404.ttf", "application/x-truetype-font"),
                jf_mod.MediaAttachment(9, "cover.jpg", "image/jpeg"),
            ]
            j_subs = [j_ass_sub, j_srt_sub, j_img_sub, j_und_ass, j_vtt_sub]
            inf_j = jf_mod.ItemInfo("J18 HLS VOD", j_iid, [j_aud], j_subs, 1, 2,
                                    jf_mod.VideoInfo(0, "h264", 1920, 1080), 180.0, attachments=j_atts)

            try:
                # 1) Transcoded Disk Direct VLC + ASS + mixed attachments (dot/slash/404/non-font) + VOD preservation + 0 ffmpeg
                j_reqs.clear()
                logs_j1: list[str] = []
                p_j1 = _free_port_j()
                st_j1 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=2,
                                              subtitle_mode="auto", port=p_j1, buffer_mode="disk")
                src_j1 = jf_mod.JellyfinSource(f"http://127.0.0.1:{j_port}", j_iid, st_j1, "K", info=inf_j, mode="vlc")
                sr_j1 = jf_mod.RelayServer("vlc", src_j1, lambda m: logs_j1.append(m), vlc_binary=str(fake_vlc_j))
                av_j1, sf_j1, sft_j1, fd_j1, fdf_j1, fdsub_j1 = _run_j_vlc(sr_j1)
                try:
                    st_m_j1, _, b_m_j1 = fetch(sr_j1.vlc_stream_url(), timeout=10.0)
                    st_i_j1, _, b_i_j1 = fetch(f"http://127.0.0.1:{p_j1}/Videos/{j_iid}/cached-hls/index.m3u8", timeout=10.0)
                    txt_m_j1 = b_m_j1.decode("utf-8", errors="replace")
                    txt_i_j1 = b_i_j1.decode("utf-8", errors="replace")
                    j18_hls_vod_ok = (
                        st_m_j1 == 200 and st_i_j1 == 200
                        and "TYPE=SUBTITLES" not in txt_m_j1
                        and "#EXT-X-PLAYLIST-TYPE:VOD" in txt_i_j1 and "#EXT-X-ENDLIST" in txt_i_j1
                        and any("/master.m3u8" in r and "subtitleMethod=Drop" in r and "subtitleStreamIndex" not in r for r in j_reqs)
                        and not any("/stream.mkv" in r for r in j_reqs)
                        and any("HLS VOD" in ln and "fonts=2" in ln for ln in logs_j1)
                        and any("VLC sidecar subtitle: sub.eng.ass" in ln and "--ssa-fontsdir" in ln for ln in logs_j1)
                        and any("Skipped 1 unavailable font" in ln for ln in logs_j1)
                    )
                    j18_fonts_ok = (
                        sf_j1 is not None and sf_j1.name == "sub.eng.ass"
                        and "Title: Full Subtitles (CR)" in sft_j1
                        and "--sub-description" in av_j1 and av_j1[av_j1.index("--sub-description") + 1] == "Full Subtitles (CR)"
                        and fd_j1 is not None and fdsub_j1 == []
                        and fdf_j1 == ["4_AnimeFont.ttf", "7_Bold.otf"]
                        and all(not name.startswith(".") for name in fdf_j1)
                        and not any("/Attachments/9" in r for r in j_reqs)
                    )
                finally:
                    sr_j1.stop()
                j18_cleanup_ok = (
                    (sf_j1 is None or not sf_j1.exists())
                    and (fd_j1 is None or not fd_j1.exists())
                )

                # 2) UTF-16LE ASS + lang="und" -> saved as sub.ass (no .und.) decoded to UTF-8
                j_cfg["utf16_ass"] = True
                st_j2 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=5,
                                              subtitle_mode="auto", port=_free_port_j(), buffer_mode="live")
                src_j2 = jf_mod.JellyfinSource(f"http://127.0.0.1:{j_port}", j_iid, st_j2, "K", info=inf_j, mode="vlc")
                sr_j2 = jf_mod.RelayServer("vlc", src_j2, lambda _m: None, vlc_binary=str(fake_vlc_j))
                av_j2, sf_j2, sft_j2, fd_j2, _, _ = _run_j_vlc(sr_j2)
                try:
                    # Also verify live proxy variant playlist inserts #EXT-X-PLAYLIST-TYPE:VOD when upstream omits it
                    _, _, b_live_main = fetch(f"http://127.0.0.1:{st_j2.port}/Videos/{j_iid}/main.m3u8", timeout=10.0)
                    txt_live_main = b_live_main.decode("utf-8", errors="replace")
                    j18_u16_und_ok = (
                        sf_j2 is not None and sf_j2.name == "sub.ass"
                        and "Title: UTF16 ASS" in sft_j2 and "Hello HLS ASS" in sft_j2
                        and "--sub-description" in av_j2 and av_j2[av_j2.index("--sub-description") + 1] == "UTF16 ASS"
                        and "#EXT-X-PLAYLIST-TYPE:VOD" in txt_live_main and "#EXT-X-ENDLIST" in txt_live_main
                    )
                finally:
                    sr_j2.stop()
                j_cfg["utf16_ass"] = False

                # 3) Non-ASS SRT & VTT sidecars -> sub.eng.srt / sub.vtt with NO --ssa-fontsdir
                st_j3 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=3,
                                              port=_free_port_j(), buffer_mode="disk")
                sr_j3 = jf_mod.RelayServer("vlc", jf_mod.JellyfinSource(f"http://127.0.0.1:{j_port}", j_iid, st_j3, "K", info=inf_j, mode="vlc"),
                                           lambda _m: None, vlc_binary=str(fake_vlc_j))
                av_j3, sf_j3, sft_j3, fd_j3, _, _ = _run_j_vlc(sr_j3)
                sr_j3.stop()

                st_j4 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=6,
                                              port=_free_port_j(), buffer_mode="disk")
                sr_j4 = jf_mod.RelayServer("vlc", jf_mod.JellyfinSource(f"http://127.0.0.1:{j_port}", j_iid, st_j4, "K", info=inf_j, mode="vlc"),
                                           lambda _m: None, vlc_binary=str(fake_vlc_j))
                av_j4, sf_j4, sft_j4, fd_j4, _, _ = _run_j_vlc(sr_j4)
                sr_j4.stop()
                j18_non_ass_ok = (
                    sf_j3 is not None and sf_j3.name == "sub.eng.srt" and "Hello SRT" in sft_j3 and fd_j3 is None
                    and "--ssa-fontsdir" not in av_j3 and av_j3[av_j3.index("--sub-description") + 1] == "English SRT"
                    and sf_j4 is not None and sf_j4.name == "sub.vtt" and "Hello VTT" in sft_j4 and fd_j4 is None
                    and "--ssa-fontsdir" not in av_j4 and av_j4[av_j4.index("--sub-description") + 1] == "Plain VTT"
                )

                # 4) Image sub (pgssub) -> Encode, no sidecar; Subtitles Off -> Drop, no sidecar/sub-track
                st_j5 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=4,
                                              subtitle_mode="auto", port=_free_port_j(), buffer_mode="disk")
                src_j5 = jf_mod.JellyfinSource(f"http://127.0.0.1:{j_port}", j_iid, st_j5, "K", info=inf_j, mode="vlc")
                sr_j5 = jf_mod.RelayServer("vlc", src_j5, lambda _m: None, vlc_binary=str(fake_vlc_j))
                av_j5, _, _, _, _, _ = _run_j_vlc(sr_j5)
                sr_j5.stop()

                st_j6 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=None,
                                              port=_free_port_j(), buffer_mode="disk")
                src_j6 = jf_mod.JellyfinSource(f"http://127.0.0.1:{j_port}", j_iid, st_j6, "K", info=inf_j, mode="vlc")
                sr_j6 = jf_mod.RelayServer("vlc", src_j6, lambda _m: None, vlc_binary=str(fake_vlc_j))
                av_j6, _, _, _, _, _ = _run_j_vlc(sr_j6)
                sr_j6.stop()
                j18_img_off_ok = (
                    "subtitleMethod=Encode" in src_j5.hls_master_url() and "subtitleStreamIndex=4" in src_j5.hls_master_url()
                    and "--sub-file" not in av_j5 and "--sub-description" not in av_j5 and "--ssa-fontsdir" not in av_j5
                    and "subtitleMethod=Drop" in src_j6.hls_master_url() and "subtitleStreamIndex" not in src_j6.hls_master_url()
                    and "--sub-file" not in av_j6 and "--sub-description" not in av_j6
                    and "--ssa-fontsdir" not in av_j6 and "--sub-track" not in av_j6
                )

                # 5) start_secs > 0 timestamp sync check (Disk & Live HLS VOD) + native seek_vlc_relative(-15)
                st_j7 = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=2,
                                              port=_free_port_j(), buffer_mode="disk")
                src_j7 = jf_mod.JellyfinSource(f"http://127.0.0.1:{j_port}", j_iid, st_j7, "K",
                                               info=inf_j, mode="vlc", start_position_secs=125.0)
                sr_j7 = jf_mod.RelayServer("vlc", src_j7, lambda _m: None,
                                           start_position_secs=125.0, vlc_binary=str(fake_vlc_j))
                with mock_vlc_j.lock:
                    mock_vlc_j.commands.clear()
                av_j7, _, sft_j7, _, _, _ = _run_j_vlc(sr_j7, start_pos_override=125.0)
                try:
                    pid_before_seek = sr_j7.vlc_session._proc.pid if (sr_j7.vlc_session and sr_j7.vlc_session._proc) else None
                    sr_j7.seek_vlc_relative(-15)
                    dl_sk = time.monotonic() + 3.0
                    while time.monotonic() < dl_sk:
                        with mock_vlc_j.lock:
                            if any(c == "seek" and v == "-15" for c, v in mock_vlc_j.commands):
                                break
                        time.sleep(0.05)
                    pid_after_seek = sr_j7.vlc_session._proc.pid if (sr_j7.vlc_session and sr_j7.vlc_session._proc) else None
                    with mock_vlc_j.lock:
                        native_seek_ok = any(c == "seek" and v == "-15" for c, v in mock_vlc_j.commands)
                finally:
                    sr_j7.stop()
                j18_sync_ok = (
                    "--start-time" in av_j7 and av_j7[av_j7.index("--start-time") + 1] == "125.00"
                    and "0:00:00.50" in sft_j7 and "0:02:05.00" in sft_j7
                    and native_seek_ok and pid_before_seek is not None and pid_before_seek == pid_after_seek
                )

                # 6) URL mode transcoded ASS -> server-side Encode + accurate UI labels for VLC vs URL/Cast/AirPlay
                src_j_url = jf_mod.JellyfinSource(
                    f"http://127.0.0.1:{j_port}", j_iid,
                    jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=2, subtitle_mode="auto"),
                    "K", info=inf_j, mode="url",
                )
                lbl_vlc = jf_mod.subtitle_delivery_summary(st_j1, j_ass_sub, "vlc", False, burned=False, font_count=2)
                lbl_url = jf_mod.subtitle_delivery_summary(src_j_url.s, j_ass_sub, "url", False, burned=src_j_url.subtitle_burned_in())
                lbl_cast = jf_mod.subtitle_delivery_summary(src_j_url.s, j_ass_sub, "cast", False, burned=True)
                j18_url_labels_ok = (
                    src_j_url.subtitle_burned_in() is True
                    and "subtitleMethod=Encode" in src_j_url.hls_master_url()
                    and "ASS sidecar + 2 font(s)" in lbl_vlc
                    and "burned in" in lbl_url and "burned in" in lbl_cast
                )

                j18_diag = (
                    f"vod={j18_hls_vod_ok}, fonts={j18_fonts_ok}({fdf_j1}/{fdsub_j1}), u16={j18_u16_und_ok}, "
                    f"nonass={j18_non_ass_ok}, imgoff={j18_img_off_ok}, sync={j18_sync_ok}, "
                    f"url={j18_url_labels_ok}({lbl_vlc!r},{lbl_url!r}), clean={j18_cleanup_ok}, logs={logs_j1}"
                )
            finally:
                shutil.rmtree(
                    jf_mod.FONT_CACHE_DIR / jf_mod._font_cache_key(f"http://127.0.0.1:{j_port}", j_iid),
                    ignore_errors=True,
                )
                mock_vlc_j.close()
                j_srv.shutdown()
                j_srv.server_close()

        check(
            "18j) End-to-end v2.17.3 server-side HLS VOD + VLC --sub-file/--sub-description/--ssa-fontsdir (flat fonts, 404 fallback, timestamp sync, image burn-in, sub off, cleanup)",
            j18_shift_ok and j18_hls_vod_ok and j18_fonts_ok and j18_u16_und_ok and j18_non_ass_ok
            and j18_img_off_ok and j18_sync_ok and j18_url_labels_ok and j18_cleanup_ok,
            f"shift={j18_shift_ok} {j18_diag}",
        )

        # 18h) resolution_for_video() mapping & headless CLI auto-resolution (+ explicit downscale)
        rfv = jf_mod.resolution_for_video
        VI = jf_mod.VideoInfo
        rfv_ok = (
            rfv(VI(width=640, height=480)) == "720p"
            and rfv(VI(width=1280, height=536)) == "720p"
            and rfv(VI(width=1920, height=1080)) == "1080p"
            and rfv(VI(width=1920, height=1088)) == "1080p"
            and rfv(VI(width=1920, height=700)) == "1080p"
            and rfv(VI(width=1440, height=1080)) == "1080p"
            and rfv(VI(width=2560, height=1440)) == "1440p"
            and rfv(VI(width=2560, height=1080)) == "1440p"
            and rfv(VI(width=3840, height=2160)) == "4K"
            and rfv(VI(width=3840, height=1400)) == "4K"
            and rfv(VI(width=4096, height=2160)) == "4K"
            and rfv(VI(width=3840, height=2160), allowed=["720p", "1080p"]) == "1080p"
            and rfv(None) is None
            and rfv(VI(width=0, height=0)) is None
        )
        clear_log()
        p_18h1 = start_relay(
            [URL_HLG, "--api-key", "RES18H", "--codec", "h264", "--buffer", "live", "--port", "18138"],
            home_17a, port=18138,
        )
        try:
            fetch(f"http://127.0.0.1:18138/Videos/{HLG_ID}/master.m3u8")
            lines_18h1 = [l for l in read_log() if f"/Videos/{HLG_ID}/master.m3u8" in l]
        finally:
            out_18h1, _ = stop_proc(p_18h1)

        clear_log()
        p_18h2 = start_relay(
            [URL_HLG, "--api-key", "RES18H", "--codec", "h264", "--resolution", "720p",
             "--buffer", "live", "--port", "18139"],
            home_17a, port=18139,
        )
        try:
            fetch(f"http://127.0.0.1:18139/Videos/{HLG_ID}/master.m3u8")
            lines_18h2 = [l for l in read_log() if f"/Videos/{HLG_ID}/master.m3u8" in l]
        finally:
            out_18h2, _ = stop_proc(p_18h2)

        check(
            "18h) resolution_for_video() maps aspect ratios & clamps Cast; headless auto-sets 1080p on HLG & allows 720p downscale",
            rfv_ok
            and any("maxWidth=1920" in l and "maxHeight=1080" in l
                    and "maxWidth=3840" not in l and "maxHeight=2160" not in l for l in lines_18h1)
            and "up to 1080p (1920x1080)" in out_18h1
            and any("maxWidth=1280" in l and "maxHeight=720" in l for l in lines_18h2),
            f"rfv_ok={rfv_ok}, h1={lines_18h1[:1]}/{out_18h1!r}, h2={lines_18h2[:1]}",
        )

        # 18i) PTY TUI: Search-first Stream default, arrow-rotatable Subtitle mode, 1080p/4K auto-resolution & downscale
        home_18i = make_home()
        subprocess.run([sys.executable, APP, "--set-server", "http://127.0.0.1:18096"],
                       env=env_for(home_18i), capture_output=True, text=True, timeout=10, check=True)
        subprocess.run([sys.executable, APP, "--set-api-key", "TUI18I"],
                       env=env_for(home_18i), capture_output=True, text=True, timeout=10, check=True)
        m18_fd, s18_fd = pty.openpty()
        fcntl.ioctl(s18_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_18i = subprocess.Popen(
            [sys.executable, APP, "--port", "18140"],
            env=env_for(home_18i, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"}),
            stdin=s18_fd, stdout=s18_fd, stderr=s18_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_18i)
        os.close(s18_fd)
        c18_chunks = []
        c18_lock = threading.Lock()

        def r18():
            while True:
                try:
                    data = os.read(m18_fd, 4096)
                    if not data:
                        break
                    with c18_lock:
                        c18_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r18 = threading.Thread(target=r18, daemon=True)
        t_r18.start()

        def s18() -> str:
            with c18_lock:
                return strip_ansi("".join(c18_chunks))

        def w18(subs, timeout=8.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s18()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_18i.poll() is not None:
                    return False
                time.sleep(0.08)
            return False

        try:
            ok18_home = w18(["search Jellyfin or paste a URL", "Subtitle mode"], 6.0, all_req=True)
            # Step down to Subtitle mode until cyclable '‹ Auto (' appears
            ok18_sub_sel = False
            for _ in range(18):
                mk_j = len(s18())
                os.write(m18_fd, b"j")
                if w18(["‹ Auto ("], 0.35, since=mk_j):
                    ok18_sub_sel = True
                    break
            mk_r1 = len(s18())
            os.write(m18_fd, b"\x1bOC")
            ok18_rot_soft = w18(["lways soft"], 3.0, since=mk_r1)
            mk_r2 = len(s18())
            os.write(m18_fd, b"\x1bOC")
            ok18_rot_burn = w18(["Burn in"], 3.0, since=mk_r2)
            mk_l1 = len(s18())
            os.write(m18_fd, b"\x1bOD")
            ok18_rot_back1 = w18(["Always soft"], 3.0, since=mk_l1)
            mk_l2 = len(s18())
            os.write(m18_fd, b"\x1bOD")
            ok18_rot_back2 = w18(["uto ("], 3.0, since=mk_l2)

            # Open Stream menu ('u') -> Search is Option 1 (before Paste Stream URL), Enter opens Search directly
            mk_u = len(s18())
            os.write(m18_fd, b"u")
            ok18_u = w18(["Search Jellyfin server", "Paste Stream URL"], 5.0, all_req=True, since=mk_u)
            u_snap = s18()[mk_u:]
            ok18_order = (ok18_u and u_snap.find("Search Jellyfin server") < u_snap.find("Paste Stream URL"))
            time.sleep(0.15)
            mk_sp = len(s18())
            os.write(m18_fd, b"\r")
            ok18_sprompt = w18(["Search Jellyfin"], 5.0, since=mk_sp)
            time.sleep(0.15)
            os.write(m18_fd, b"Nature HLG")
            time.sleep(0.15)
            os.write(m18_fd, b"\r")
            ok18_sres = w18(["Nature HLG Doc"], 8.0, since=mk_sp)
            time.sleep(0.15)
            mk_1080 = len(s18())
            os.write(m18_fd, b"\r")
            ok18_auto_1080 = w18(['Loaded "Nature HLG Doc (2024)"', "1080p  (1920x1080)"],
                                 8.0, all_req=True, since=mk_1080)

            # Move from Video codec -> Resolution (1 'j') and downscale 1080p -> 720p via Left arrow
            mk_res1080 = len(s18())
            os.write(m18_fd, b"j")
            ok18_sel_1080 = w18(["‹ up to 1080p  (1920x1080) ›"], 4.0, since=mk_res1080)
            mk_d720 = len(s18())
            os.write(m18_fd, b"\x1bOD")
            ok18_down_720 = w18(["720p"], 4.0, since=mk_d720)

            # Paste 4K Test Movie via Option 2 ('u' -> 'j' -> Enter) -> auto-sets 4K, then downscale -> 1440p
            mk_u2 = len(s18())
            os.write(m18_fd, b"u")
            w18(["Paste Stream URL"], 5.0, since=mk_u2)
            time.sleep(0.15)
            os.write(m18_fd, b"j")
            time.sleep(0.15)
            os.write(m18_fd, b"\r")
            w18(["Jellyfin Stream URL"], 5.0, since=mk_u2)
            time.sleep(0.15)
            os.write(m18_fd, URL_NO_KEY.encode("utf-8"))
            time.sleep(0.15)
            mk_4k = len(s18())
            os.write(m18_fd, b"\r")
            ok18_load_4k = w18(['Test Movie (2023)"'], 8.0, since=mk_4k)
            mk_res4k = len(s18())
            os.write(m18_fd, b"j")
            ok18_sel_4k = w18(["‹ up to 4K  (3840x2160) ›"], 4.0, since=mk_res4k)
            mk_d1440 = len(s18())
            os.write(m18_fd, b"\x1bOD")
            ok18_down_1440 = w18(["1440p"], 4.0, since=mk_d1440)

            time.sleep(0.15)
            os.write(m18_fd, b"q")
            try:
                rc_18i = p_18i.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_18i = -999
            scr_18i = s18()
            check(
                "18i) PTY TUI defaults Stream to Search, rotates Subtitle mode with arrows, auto-sets 1080p/4K & allows downscaling",
                "submode" in jf_mod.CHOICE_KEYS
                and ok18_home and ok18_sub_sel and ok18_rot_soft and ok18_rot_burn
                and ok18_rot_back1 and ok18_rot_back2
                and ok18_order and ok18_sprompt and ok18_sres
                and ok18_auto_1080 and ok18_sel_1080 and ok18_down_720
                and ok18_load_4k and ok18_sel_4k and ok18_down_1440
                and rc_18i == 0 and "Traceback" not in scr_18i,
                f"home={ok18_home}, sub=({ok18_sub_sel},{ok18_rot_soft},{ok18_rot_burn},{ok18_rot_back1},{ok18_rot_back2}), "
                f"search=({ok18_order},{ok18_sprompt},{ok18_sres}), "
                f"res=({ok18_auto_1080},{ok18_sel_1080},{ok18_down_720},{ok18_load_4k},{ok18_sel_4k},{ok18_down_1440}), rc={rc_18i}",
            )
        finally:
            try:
                os.close(m18_fd)
            except OSError:
                pass
            t_r18.join(timeout=1.0)

        # ================================================================
        # 19) v2.18 Seamless Direct VLC fullscreen-kiosk mode
        # ================================================================
        # 19a) Settings, Preset round-trip, CLI --no-vlc-fullscreen, shortcuts & VLC launch flags
        p_19a_def = jf_mod.Preset(name="D")
        p_19a_win = jf_mod.Preset.from_dict({"name": "W", "vlc_fullscreen": False})
        s_19a = jf_mod.StreamSettings()
        p_19a_win.apply(s_19a)
        r_hlp19 = subprocess.run([sys.executable, APP, "--help"], env=env_for(home_18i),
                                 capture_output=True, text=True, timeout=10)
        parsed_19a = jf_mod.build_parser().parse_args(["--vlc", "--no-vlc-fullscreen", URL_NO_KEY])
        stream_keys_19a = {k for _, items in jf_mod.shortcut_sections("streaming") for k, _ in items}

        home_19 = make_home()
        argv_19 = home_19 / "vlc_argv.json"
        fake_vlc_19 = home_19 / "fake_vlc.py"
        fake_vlc_19.write_text(
            f"#!{sys.executable}\n"
            "import json, signal, sys, time\n"
            f"with open({str(argv_19)!r}, 'w', encoding='utf-8') as f:\n"
            "    json.dump(sys.argv[1:], f)\n"
            "stop = False\n"
            "def _s(a, b):\n"
            "    global stop; stop = True\n"
            "signal.signal(signal.SIGTERM, _s)\n"
            "while not stop:\n"
            "    time.sleep(0.05)\n",
            encoding="utf-8",
        )
        fake_vlc_19.chmod(0o755)
        mock_vlc_19 = MockVlcHttpServer("VLC19PW")
        try:
            # Launch with kiosk_fullscreen=True -> --fullscreen (+ Darwin macosx flags)
            argv_19.unlink(missing_ok=True)
            sess_19_fs = jf_mod.VlcSession(
                lambda _m: None, vlc_binary=str(fake_vlc_19),
                http_port=mock_vlc_19.port, http_password="VLC19PW",
                kiosk_fullscreen=True, window_controller=lambda _v: True,
            )
            sess_19_fs.start_playback("http://127.0.0.1:18141/stream.mkv", "Kiosk Test")
            dl_19a = time.monotonic() + 4.0
            while time.monotonic() < dl_19a and not argv_19.exists():
                time.sleep(0.05)
            av_19_fs = json.loads(argv_19.read_text(encoding="utf-8")) if argv_19.exists() else []
            sess_19_fs.stop_and_close()

            # Launch with kiosk_fullscreen=False -> omits --fullscreen
            argv_19.unlink(missing_ok=True)
            sess_19_win = jf_mod.VlcSession(
                lambda _m: None, vlc_binary=str(fake_vlc_19),
                http_port=mock_vlc_19.port, http_password="VLC19PW",
                kiosk_fullscreen=False, window_controller=lambda _v: True,
            )
            sess_19_win.start_playback("http://127.0.0.1:18141/stream.mkv", "Window Test")
            dl_19a2 = time.monotonic() + 4.0
            while time.monotonic() < dl_19a2 and not argv_19.exists():
                time.sleep(0.05)
            av_19_win = json.loads(argv_19.read_text(encoding="utf-8")) if argv_19.exists() else []
            sess_19_win.stop_and_close()

            darwin_ok = (
                sys.platform != "darwin"
                or ("--no-macosx-nativefullscreenmode" in av_19_fs
                    and "--macosx-continue-playback=2" in av_19_fs
                    and "--no-macosx-recentitems" in av_19_fs)
            )
            check(
                "19a) vlc_fullscreen setting, Preset round-trip, --no-vlc-fullscreen, CHOICE_KEYS, shortcuts & VLC flags",
                jf_mod.StreamSettings().vlc_fullscreen is True
                and "vlc_fullscreen" not in p_19a_def.to_dict()
                and p_19a_win.to_dict().get("vlc_fullscreen") is False
                and s_19a.vlc_fullscreen is False
                and "vlc windowed" in p_19a_win.describe()
                and r_hlp19.returncode == 0 and "--no-vlc-fullscreen" in r_hlp19.stdout
                and parsed_19a.no_vlc_fullscreen is True
                and "vlcfs" in jf_mod.CHOICE_KEYS
                and "Enter / f" in stream_keys_19a
                and "--fullscreen" in av_19_fs and darwin_ok
                and "--fullscreen" not in av_19_win,
                f"av_fs={av_19_fs}, av_win={av_19_win}, keys={stream_keys_19a}",
            )

            # 19b) Kiosk lifecycle: startup grace -> exit fullscreen auto-pauses & hides -> resume_vlc_fullscreen -> idempotent -> EOF auto-hide
            win_events_19b: list[bool] = []
            with mock_vlc_19.lock:
                mock_vlc_19.commands.clear()
                mock_vlc_19.state = "playing"
                mock_vlc_19.fullscreen = False
                mock_vlc_19.time_secs = 25.0
            s_19b = jf_mod.StreamSettings(video_codec="direct", audio_codec="direct",
                                          port=18141, buffer_mode="disk", vlc_fullscreen=True,
                                          sync_progress=False)
            src_19b = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_19b, "V19B",
                                            title="Kiosk Movie", default_audio=info_18c.default_audio,
                                            info=info_18c, mode="vlc")
            srv_19b = jf_mod.RelayServer("vlc", src_19b, lambda _m: None, vlc_binary=str(fake_vlc_19))
            try:
                srv_19b.start(open_browser=False, open_vlc=False)
                srv_19b.start_vlc(
                    http_port=mock_vlc_19.port, http_password="VLC19PW",
                    window_controller=lambda vis: (win_events_19b.append(vis) or True),
                )
                # Startup grace: fullscreen starts False -> connects PLAYING, no false pause or hide
                dl_g = time.monotonic() + 4.0
                while time.monotonic() < dl_g:
                    sn = srv_19b.vlc_snapshot()
                    if sn and sn.connected and sn.state == "PLAYING":
                        break
                    time.sleep(0.05)
                time.sleep(0.35)
                sn_grace = srv_19b.vlc_snapshot()
                grace_ok = (sn_grace is not None and sn_grace.state == "PLAYING"
                            and not sn_grace.minimized and win_events_19b == [])

                # Enter fullscreen -> wait for snap.fullscreen == True
                with mock_vlc_19.lock:
                    mock_vlc_19.fullscreen = True
                dl_fs = time.monotonic() + 3.0
                while time.monotonic() < dl_fs:
                    sn = srv_19b.vlc_snapshot()
                    if sn and sn.fullscreen:
                        break
                    time.sleep(0.05)

                # Exit fullscreen (Esc) -> auto pl_forcepause + hide (False)
                with mock_vlc_19.lock:
                    mock_vlc_19.fullscreen = False
                dl_ex = time.monotonic() + 3.0
                while time.monotonic() < dl_ex:
                    sn = srv_19b.vlc_snapshot()
                    if sn and sn.minimized and sn.state == "PAUSED" and False in win_events_19b:
                        break
                    time.sleep(0.05)
                sn_exit = srv_19b.vlc_snapshot()
                with mock_vlc_19.lock:
                    cmds_exit = [c for c, _ in mock_vlc_19.commands]
                    st_exit = mock_vlc_19.state
                exit_ok = (sn_exit is not None and sn_exit.minimized and sn_exit.state == "PAUSED"
                           and not sn_exit.fullscreen and "pl_forcepause" in cmds_exit
                           and st_exit == "paused" and win_events_19b[-1:] == [False])

                # Resume in fullscreen -> unhide (True) + fullscreen + pl_forceresume
                with mock_vlc_19.lock:
                    mock_vlc_19.commands.clear()
                srv_19b.resume_vlc_fullscreen()
                dl_res = time.monotonic() + 3.0
                while time.monotonic() < dl_res:
                    sn = srv_19b.vlc_snapshot()
                    if sn and sn.state == "PLAYING" and sn.fullscreen and not sn.minimized:
                        break
                    time.sleep(0.05)
                sn_res = srv_19b.vlc_snapshot()
                with mock_vlc_19.lock:
                    cmds_res = [c for c, _ in mock_vlc_19.commands]
                    fs_res = mock_vlc_19.fullscreen
                res_ok = (sn_res is not None and sn_res.state == "PLAYING" and sn_res.fullscreen
                          and not sn_res.minimized and fs_res is True
                          and "fullscreen" in cmds_res and "pl_forceresume" in cmds_res
                          and win_events_19b[-1:] == [True])

                # Idempotent resume when already fullscreen & paused -> does NOT double-toggle fullscreen
                with mock_vlc_19.lock:
                    mock_vlc_19.commands.clear()
                    mock_vlc_19.state = "paused"
                    mock_vlc_19.fullscreen = True
                srv_19b.resume_vlc_fullscreen()
                dl_id = time.monotonic() + 3.0
                while time.monotonic() < dl_id:
                    with mock_vlc_19.lock:
                        if "pl_forceresume" in [c for c, _ in mock_vlc_19.commands]:
                            break
                    time.sleep(0.05)
                with mock_vlc_19.lock:
                    cmds_id = [c for c, _ in mock_vlc_19.commands]
                    fs_id = mock_vlc_19.fullscreen
                idem_ok = ("pl_forceresume" in cmds_id and "fullscreen" not in cmds_id and fs_id is True)

                # EOF auto-hide -> sets minimized=True and fires window hide (False)
                n_ev_before = len(win_events_19b)
                with mock_vlc_19.lock:
                    mock_vlc_19.state = "stopped"
                dl_eof = time.monotonic() + 3.0
                while time.monotonic() < dl_eof:
                    sn = srv_19b.vlc_snapshot()
                    if sn and sn.minimized and len(win_events_19b) > n_ev_before:
                        break
                    time.sleep(0.05)
                sn_eof = srv_19b.vlc_snapshot()
                eof_ok = (sn_eof is not None and sn_eof.minimized and win_events_19b[-1:] == [False])
            finally:
                srv_19b.stop()

            check(
                "19b) VlcSession kiosk handles startup grace, exit-FS auto-pause/hide, resume_vlc_fullscreen, idempotent FS & EOF hide",
                grace_ok and exit_ok and res_ok and idem_ok and eof_ok,
                f"grace={grace_ok}, exit={exit_ok}, res={res_ok}, idem={idem_ok}, eof={eof_ok}, win={win_events_19b}",
            )
        finally:
            mock_vlc_19.close()

        # 19c) End-to-end PTY TUI in --mode vlc: Home VLC fullscreen toggle, Esc->PAUSED · HIDDEN button & 'f' resume
        home_19c = make_home()
        subprocess.run([sys.executable, APP, "--set-api-key", "VLC19C"],
                       env=env_for(home_19c), capture_output=True, text=True, timeout=10, check=True)
        jf_mod.report_jellyfin_progress("http://127.0.0.1:18096", ITEM_ID, "VLC19C", 0.0, user_id="u1")
        exit_flag_19c = home_19c / "exit_fs.flag"
        cmds_log_19c = home_19c / "vlc_cmds.json"
        fake_vlc_19c = home_19c / "fake_vlc_19c.py"
        fake_vlc_19c.write_text(
            f"#!{sys.executable}\n"
            "import base64, json, os, signal, sys, threading, time, urllib.parse\n"
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
            "argv = sys.argv[1:]\n"
            "port = int(argv[argv.index('--http-port') + 1])\n"
            "pw = argv[argv.index('--http-password') + 1]\n"
            "auth = 'Basic ' + base64.b64encode((':' + pw).encode()).decode('ascii')\n"
            f"flag_path = {str(exit_flag_19c)!r}\n"
            f"cmds_path = {str(cmds_log_19c)!r}\n"
            "state = {'state': 'playing', 'fullscreen': ('--fullscreen' in argv), 'time': 12.0, 'length': 7200.0, 'volume': 256}\n"
            "cmds = []\n"
            "lock = threading.Lock()\n"
            "def flush_cmds():\n"
            "    with open(cmds_path, 'w', encoding='utf-8') as f:\n"
            "        json.dump(cmds, f)\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        if self.headers.get('Authorization') != auth:\n"
            "            self.send_response(401); self.send_header('Content-Length', '0'); self.end_headers(); return\n"
            "        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)\n"
            "        cmd = (qs.get('command') or [''])[0]\n"
            "        with lock:\n"
            "            if os.path.exists(flag_path):\n"
            "                state['fullscreen'] = False\n"
            "                try:\n"
            "                    os.remove(flag_path)\n"
            "                except OSError:\n"
            "                    pass\n"
            "            if cmd:\n"
            "                cmds.append(cmd); flush_cmds()\n"
            "            if cmd == 'pl_forcepause': state['state'] = 'paused'\n"
            "            elif cmd == 'pl_forceresume': state['state'] = 'playing'\n"
            "            elif cmd == 'pl_stop': state['state'] = 'stopped'\n"
            "            elif cmd == 'fullscreen': state['fullscreen'] = not state['fullscreen']\n"
            "            body = json.dumps(state).encode('utf-8')\n"
            "        self.send_response(200); self.send_header('Content-Type', 'application/json')\n"
            "        self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)\n"
            "srv = ThreadingHTTPServer(('127.0.0.1', port), H)\n"
            "t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()\n"
            "stop = False\n"
            "def _s(a, b):\n"
            "    global stop; stop = True\n"
            "signal.signal(signal.SIGTERM, _s)\n"
            "while not stop: time.sleep(0.05)\n"
            "srv.shutdown(); srv.server_close()\n",
            encoding="utf-8",
        )
        fake_vlc_19c.chmod(0o755)

        m19_fd, s19_fd = pty.openpty()
        fcntl.ioctl(s19_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_19c = subprocess.Popen(
            [sys.executable, APP, "--mode", "vlc", "--port", "18142"],
            env=env_for(home_19c, {
                "TERM": "xterm-256color",
                "LANG": "en_US.UTF-8",
                "JELLYFIN_RELAY_VLC_BIN": str(fake_vlc_19c),
            }),
            stdin=s19_fd, stdout=s19_fd, stderr=s19_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_19c)
        os.close(s19_fd)
        c19_chunks = []
        c19_lock = threading.Lock()

        def r19():
            while True:
                try:
                    data = os.read(m19_fd, 4096)
                    if not data:
                        break
                    with c19_lock:
                        c19_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r19 = threading.Thread(target=r19, daemon=True)
        t_r19.start()

        def s19() -> str:
            with c19_lock:
                return strip_ansi("".join(c19_chunks))

        def w19(subs, timeout=8.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s19()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_19c.poll() is not None:
                    return False
                time.sleep(0.08)
            return False

        try:
            ok19_home = w19(["VLC fullscreen", "open fullscreen"], 6.0, all_req=True)
            # Move 1 row down from Mode -> VLC fullscreen, rotate Off & back On via arrows
            mk_vf = len(s19())
            os.write(m19_fd, b"j")
            ok19_vfsel = w19(["‹ On  (open fullscreen"], 4.0, since=mk_vf)
            mk_vfoff = len(s19())
            os.write(m19_fd, b"\x1bOC")
            ok19_vfoff = w19(["normal window"], 4.0, since=mk_vfoff)
            mk_vfon = len(s19())
            os.write(m19_fd, b"\x1bOD")
            ok19_vfon = w19(["open fullscreen"], 4.0, since=mk_vfon)

            # Paste URL_NO_KEY via Option 2 ('u' -> 'j' -> Enter) and start streaming
            mk_u19 = len(s19())
            os.write(m19_fd, b"u")
            w19(["Paste Stream URL"], 5.0, since=mk_u19)
            time.sleep(0.15)
            os.write(m19_fd, b"j")
            time.sleep(0.15)
            os.write(m19_fd, b"\r")
            w19(["Jellyfin Stream URL"], 5.0, since=mk_u19)
            time.sleep(0.15)
            os.write(m19_fd, URL_NO_KEY.encode("utf-8"))
            time.sleep(0.15)
            os.write(m19_fd, b"\r")
            w19(['Loaded "Test Movie (2023)"'], 8.0)

            mk_st19 = len(s19())
            os.write(m19_fd, b"s")
            ok19_play_fs = w19(["VLC PLAYER", "PLAYING · FULLSCREEN"], 10.0, all_req=True, since=mk_st19)

            # Simulate user exiting fullscreen (Esc) -> TUI shows PAUSED · HIDDEN + Resume button
            mk_ex19 = len(s19())
            exit_flag_19c.write_text("1", encoding="utf-8")
            ok19_hidden = w19(
                ["PAUSED · HIDDEN", "Resume in VLC Fullscreen  [ Enter / f ]"],
                6.0, all_req=True, since=mk_ex19,
            )

            # Press 'f' in TUI -> VLC resumes back in fullscreen!
            mk_res19 = len(s19())
            os.write(m19_fd, b"f")
            ok19_resumed = w19(["PLAYING · FULLSCREEN"], 6.0, since=mk_res19)

            # Stop stream and quit cleanly
            os.write(m19_fd, b"q")
            ok19_stopped = w19(["Stream stopped"], 6.0)
            time.sleep(0.15)
            os.write(m19_fd, b"q")
            try:
                rc_19c = p_19c.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_19c = -999
            scr_19c = s19()
            cmds_19c = json.loads(cmds_log_19c.read_text(encoding="utf-8")) if cmds_log_19c.exists() else []
            check(
                "19c) PTY TUI in --mode vlc toggles VLC fullscreen, shows Resume button on Esc-exit & resumes fullscreen via 'f'",
                ok19_home and ok19_vfsel and ok19_vfoff and ok19_vfon
                and ok19_play_fs and ok19_hidden and ok19_resumed and ok19_stopped
                and "pl_forcepause" in cmds_19c and "fullscreen" in cmds_19c and "pl_forceresume" in cmds_19c
                and rc_19c == 0 and "Traceback" not in scr_19c and not session_dirs(home_19c),
                f"home=({ok19_home},{ok19_vfsel},{ok19_vfoff},{ok19_vfon}), "
                f"stream=({ok19_play_fs},{ok19_hidden},{ok19_resumed},{ok19_stopped}), "
                f"cmds={cmds_19c}, rc={rc_19c}",
            )
        finally:
            try:
                os.close(m19_fd)
            except OSError:
                pass
            t_r19.join(timeout=1.0)

        # 19d) Hide-settle loop re-hides VLC if hasEndedFullscreen re-opens window, and resume_fullscreen cancels stale retries
        mock_vlc_19d = MockVlcHttpServer("VLC19DPW")
        try:
            # Part A: window initially hidden, pops back unhidden at ~0.06s -> settle loop re-hides it
            win_state_19d = {"hidden": True, "calls": []}
            def _wc_19d(vis: bool) -> bool:
                win_state_19d["calls"].append(vis)
                win_state_19d["hidden"] = (not vis)
                return True

            sess_19d = jf_mod.VlcSession(
                lambda _m: None, vlc_binary=str(fake_vlc_19),
                http_port=mock_vlc_19d.port, http_password="VLC19DPW",
                kiosk_fullscreen=True, window_controller=_wc_19d,
                is_hidden_probe=lambda: win_state_19d["hidden"],
                hide_retry_delays=(0.03, 0.09, 0.16),
            )
            with mock_vlc_19d.lock:
                mock_vlc_19d.state = "playing"
                mock_vlc_19d.fullscreen = True
            sess_19d.start_playback("http://127.0.0.1:18145/stream.mkv", "Settle Test")
            dl_19d = time.monotonic() + 3.0
            while time.monotonic() < dl_19d and not sess_19d.snapshot().fullscreen:
                time.sleep(0.03)
            with mock_vlc_19d.lock:
                mock_vlc_19d.fullscreen = False
            dl_19d2 = time.monotonic() + 3.0
            while time.monotonic() < dl_19d2 and not sess_19d.snapshot().minimized:
                time.sleep(0.03)
            # Simulate VLC's post-animation makeKeyAndOrderFront: unhiding window right after initial hide
            time.sleep(0.05)
            win_state_19d["hidden"] = False
            time.sleep(0.20)
            calls_after_popup = list(win_state_19d["calls"])
            rehide_ok = (calls_after_popup.count(False) >= 2 and win_state_19d["hidden"] is True)
            sess_19d.stop_and_close()

            # Part B: fast resume_fullscreen cancels in-flight settle retries so VLC is NOT re-hidden
            win_state_19d2 = {"hidden": True, "calls": []}
            def _wc_19d2(vis: bool) -> bool:
                win_state_19d2["calls"].append(vis)
                win_state_19d2["hidden"] = (not vis)
                return True

            sess_19d2 = jf_mod.VlcSession(
                lambda _m: None, vlc_binary=str(fake_vlc_19),
                http_port=mock_vlc_19d.port, http_password="VLC19DPW",
                kiosk_fullscreen=True, window_controller=_wc_19d2,
                is_hidden_probe=lambda: win_state_19d2["hidden"],
                hide_retry_delays=(0.08, 0.16, 0.24),
            )
            with mock_vlc_19d.lock:
                mock_vlc_19d.state = "playing"
                mock_vlc_19d.fullscreen = True
            sess_19d2.start_playback("http://127.0.0.1:18145/stream.mkv", "Cancel Test")
            dl_19d3 = time.monotonic() + 3.0
            while time.monotonic() < dl_19d3 and not sess_19d2.snapshot().fullscreen:
                time.sleep(0.03)
            with mock_vlc_19d.lock:
                mock_vlc_19d.fullscreen = False
            dl_19d4 = time.monotonic() + 3.0
            while time.monotonic() < dl_19d4 and not sess_19d2.snapshot().minimized:
                time.sleep(0.03)
            # Resume immediately before settle retries fire
            sess_19d2.resume_fullscreen()
            time.sleep(0.35)
            calls_after_resume = list(win_state_19d2["calls"])
            cancel_ok = (calls_after_resume == [False, True] and win_state_19d2["hidden"] is False)
            sess_19d2.stop_and_close()

            default_delays_ok = (
                jf_mod.VlcSession(lambda _m: None)._hide_retry_delays
                == (0.08, 0.22, 0.34, 0.45, 0.60, 0.90)
            )
            check(
                "19d) VlcSession hide-settle loop re-hides VLC after post-animation unhide, cancels on fast resume & uses tightened default delays",
                rehide_ok and cancel_ok and default_delays_ok,
                f"calls_popup={calls_after_popup}, hidden={win_state_19d['hidden']}, "
                f"calls_resume={calls_after_resume}, hidden2={win_state_19d2['hidden']}, "
                f"default_delays_ok={default_delays_ok}",
            )
        finally:
            mock_vlc_19d.close()

        # ================================================================
        # 20) Server-side HLS VOD buffering, receiver containers & persistent stream logs
        # ================================================================
        # 20a) Transcoded Direct VLC caches HLS VOD via DiskHlsBuffer, releases Jellyfin, serves 0-upstream rewinds & mode container/X-ray checks
        clear_log()
        home_20 = make_home()
        s_20a = jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", subtitle_index=4,
                                      subtitle_mode="soft", port=18147, buffer_mode="disk")
        src_20a = jf_mod.JellyfinSource("http://127.0.0.1:18096", ITEM_ID, s_20a, "HLS20A",
                                        title="Bitmap HLS", default_audio=info_18c.default_audio,
                                        info=info_18c, mode="vlc")
        srv_20a = jf_mod.RelayServer("vlc", src_20a, lambda _m: None)
        srv_20a.start(open_browser=False, open_vlc=False)
        try:
            st_20_m, _, b_20_m = fetch(srv_20a.vlc_stream_url(), timeout=10.0)
            st_20_idx, _, b_20_idx = fetch(f"http://127.0.0.1:18147/Videos/{ITEM_ID}/cached-hls/index.m3u8", timeout=10.0)
            dl_20 = time.monotonic() + 8.0
            while time.monotonic() < dl_20:
                if srv_20a.hls_buffer and srv_20a.hls_buffer.complete and count_log("DELETE /Videos/ActiveEncodings") >= 2:
                    break
                time.sleep(0.05)
            up_before_rw = count_log("/hls1/main/0.ts")
            st_20_rng, _, b_20_rng = fetch(f"http://127.0.0.1:18147/Videos/{ITEM_ID}/cached-hls/seg_00000.ts",
                                           extra_headers={"Range": "bytes=0-5"})
            up_after_rw = count_log("/hls1/main/0.ts")
            dels_20 = count_log("DELETE /Videos/ActiveEncodings")
            lines_20 = read_log()
        finally:
            srv_20a.stop()
        mc_vlc = jf_mod.mode_constraints("vlc")
        mc_url = jf_mod.mode_constraints("url")
        mc_ap = jf_mod.mode_constraints("airplay")
        mc_cast = jf_mod.mode_constraints("cast")
        sub_bm_vlc = jf_mod.subtitle_delivery_summary(s_20a, info_18c.subtitles[1], "vlc", False, burned=False)
        sub_bm_ap = jf_mod.subtitle_delivery_summary(s_20a, info_18c.subtitles[1], "airplay", False, burned=False)
        q_desc_20 = jf_mod._describe_mkv_query(
            "http://example/stream.mkv?static=false&videoCodec=h264&subtitleMethod=Embed&api_key=SECRETKEY99&StartTimeTicks=440000000"
        )
        hdr_safe_20 = (
            jf_mod.inspect_mkv_header(b"not an mkv") is None
            and jf_mod.inspect_mkv_header(b"\x1a\x45\xdf\xa3\x01") is None
            and "subtitleMethod=Embed" in q_desc_20 and "ss=44.0s" in q_desc_20 and "SECRETKEY99" not in q_desc_20
        )
        vlc_logs_20_ok: list[str] = []
        vlc_logs_20_warn: list[str] = []
        mock_vlc_20 = MockVlcHttpServer("VLC20PW")
        try:
            mock_vlc_20.categories = {
                "meta": {"title": "Test"},
                "Stream 0": {"Type": "Video", "Codec": "H264"},
                "Stream 1": {"Type": "Audio", "Codec": "AAC", "Language": "Japanese"},
                "Stream 2": {"Type": "Subtitle", "Codec": "SubStation Alpha subtitles (ssa )",
                             "Language": "English", "Description": "Full subtitles [GSK_kun]"},
            }
            s_v20a = jf_mod.VlcSession(
                lambda m: vlc_logs_20_ok.append(m), vlc_binary=str(fake_vlc_19),
                http_port=mock_vlc_20.port, http_password="VLC20PW",
                window_controller=lambda _v: True,
            )
            s_v20a.start_playback("http://127.0.0.1:18147/media/t.mkv", "TrackLog OK", subtitle_track_index=0)
            dl_v20a = time.monotonic() + 3.0
            while time.monotonic() < dl_v20a and not any("VLC tracks:" in ln for ln in vlc_logs_20_ok):
                time.sleep(0.05)
            s_v20a.stop_and_close()

            mock_vlc_20.categories = {
                "Stream 0": {"Type": "Video", "Codec": "H264"},
            }
            s_v20b = jf_mod.VlcSession(
                lambda m: vlc_logs_20_warn.append(m), vlc_binary=str(fake_vlc_19),
                http_port=mock_vlc_20.port, http_password="VLC20PW",
                window_controller=lambda _v: True,
            )
            s_v20b.start_playback("http://127.0.0.1:18147/media/t.mkv", "TrackLog Miss", subtitle_track_index=0)
            dl_v20b = time.monotonic() + 3.0
            while time.monotonic() < dl_v20b and not any("VLC tracks:" in ln for ln in vlc_logs_20_warn):
                time.sleep(0.05)
            s_v20b.stop_and_close()
        finally:
            mock_vlc_20.close()
        vlc_track_log_ok = (
            any(ln.startswith("VLC tracks: Stream 0: Video (H264)") and "Stream 2: Subtitle" in ln and "Full subtitles [GSK_kun]" in ln
                for ln in vlc_logs_20_ok)
            and any(ln.startswith("WARNING VLC tracks: Stream 0: Video (H264)") for ln in vlc_logs_20_warn)
        )
        check(
            "20a) Transcoded Direct VLC caches HLS VOD via DiskHlsBuffer, releases Jellyfin, serves 0-upstream Range 206, mode containers match & VLC X-ray logs work",
            st_20_m == 200 and b"#EXTM3U" in b_20_m
            and st_20_idx == 200 and b"#EXT-X-PLAYLIST-TYPE:VOD" in b_20_idx and b"#EXT-X-ENDLIST" in b_20_idx
            and st_20_rng == 206 and b_20_rng == b"TSDATA"
            and up_before_rw == 1 and up_after_rw == 1 and dels_20 >= 2
            and any("/master.m3u8" in l and "subtitleMethod=Drop" in l for l in lines_20)
            and not any("/stream.mkv" in l for l in lines_20)
            and mc_vlc["container"] == "MKV / HLS VOD" and mc_url["container"] == "MKV / HLS VOD"
            and mc_ap["container"] == "MP4 / HLS" and mc_cast["container"] == "MP4 / HLS"
            and "HLS skipped" in sub_bm_vlc and "AirPlay/Cast" in sub_bm_ap
            and hdr_safe_20 and vlc_track_log_ok,
            f"m={st_20_m}, idx={st_20_idx}, rng={st_20_rng}/{b_20_rng!r}, up={up_before_rw}->{up_after_rw}, "
            f"dels={dels_20}, bm=({sub_bm_vlc!r},{sub_bm_ap!r}), hdr={hdr_safe_20}/{q_desc_20!r}, "
            f"vlc_ok={vlc_logs_20_ok}, vlc_warn={vlc_logs_20_warn}",
        )

        # 20b) StreamLogSession redacts secrets, prunes oldest logs beyond max_logs & CLI --logs/--show-log/--clear-logs work
        log_tmp_20 = home_20 / "unit_logs"
        created_20 = []
        for idx in range(5):
            sl = jf_mod.StreamLogSession(logs_dir=log_tmp_20, max_logs=3)
            p_sl = sl.open(
                title=f"Movie {idx}", mode="vlc", container="MKV",
                video="H.264", audio="AAC", subtitles="Off", buffer_desc="Disk buffer",
                endpoints=[("VLC", "http://127.0.0.1:8080/media/m.mkv?api_key=TOPSECRETKEY")],
            )
            sl.write('GET /stream.mkv?ApiKey=TOPSECRETKEY Authorization: MediaBrowser Token="TOK999" --http-password MYVLC_PW')
            sl.close(reason="stopped", duration_secs=12.0, bytes_sent=2048, final_pos=10.0)
            created_20.append(p_sl)
            time.sleep(0.02)
        kept_20 = jf_mod.list_stream_logs(log_tmp_20)
        newest_txt = kept_20[0].read_text(encoding="utf-8") if kept_20 else ""

        # Populate CLI home logs via StreamLogSession and test --logs / --show-log / --clear-logs / --uninstall
        cli_logs_dir = home_20 / ".jellyfin-relay" / "logs"
        sl_cli = jf_mod.StreamLogSession(logs_dir=cli_logs_dir, max_logs=20)
        sl_cli.open(title="CLI Log Movie", mode="url", container="MKV",
                    video="Direct", audio="Direct", subtitles="Off", buffer_desc="Disk buffer")
        sl_cli.write("Sample CLI activity line api_key=SHOULD_NOT_APPEAR")
        sl_cli.close(reason="stopped", duration_secs=5.0)
        r_l20 = subprocess.run([sys.executable, APP, "--logs"], env=env_for(home_20),
                               capture_output=True, text=True, timeout=10)
        r_s20 = subprocess.run([sys.executable, APP, "--show-log", "1"], env=env_for(home_20),
                               capture_output=True, text=True, timeout=10)
        r_c20 = subprocess.run([sys.executable, APP, "--clear-logs"], env=env_for(home_20),
                               capture_output=True, text=True, timeout=10)
        r_l20_empty = subprocess.run([sys.executable, APP, "--logs"], env=env_for(home_20),
                                     capture_output=True, text=True, timeout=10)
        check(
            "20b) StreamLogSession redacts secrets & prunes to max_logs=3; CLI --logs, --show-log & --clear-logs work",
            len(kept_20) == 3
            and "TOPSECRETKEY" not in newest_txt and "TOK999" not in newest_txt and "MYVLC_PW" not in newest_txt
            and "[REDACTED]" in newest_txt and "--- Stream ended (stopped) ---" in newest_txt
            and r_l20.returncode == 0 and "CLI Log Movie" in r_l20.stdout
            and r_s20.returncode == 0 and "Sample CLI activity line" in r_s20.stdout
            and "SHOULD_NOT_APPEAR" not in r_s20.stdout
            and r_c20.returncode == 0 and "Cleared 1" in r_c20.stdout
            and "No saved stream logs yet" in r_l20_empty.stdout,
            f"kept={len(kept_20)}, l20={r_l20.stdout!r}, s20={r_s20.stdout!r}, c20={r_c20.stdout!r}",
        )

        # 20c) PTY TUI creates stream log on start/stop & opens it via 'L' viewer
        home_20c = make_home()
        subprocess.run([sys.executable, APP, "--set-api-key", "LOG20C"],
                       env=env_for(home_20c), capture_output=True, text=True, timeout=10, check=True)
        jf_mod.report_jellyfin_progress("http://127.0.0.1:18096", ITEM_ID, "LOG20C", 0.0, user_id="u1")
        m20_fd, s20_fd = pty.openpty()
        fcntl.ioctl(s20_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        p_20c = subprocess.Popen(
            [sys.executable, APP, "--port", "18148"],
            env=env_for(home_20c, {"TERM": "xterm-256color", "LANG": "en_US.UTF-8"}),
            stdin=s20_fd, stdout=s20_fd, stderr=s20_fd,
            start_new_session=True, close_fds=True,
        )
        active_procs.append(p_20c)
        os.close(s20_fd)
        c20_chunks = []
        c20_lock = threading.Lock()

        def r20():
            while True:
                try:
                    data = os.read(m20_fd, 4096)
                    if not data:
                        break
                    with c20_lock:
                        c20_chunks.append(data.decode("utf-8", errors="ignore"))
                except OSError:
                    break

        t_r20 = threading.Thread(target=r20, daemon=True)
        t_r20.start()

        def s20() -> str:
            with c20_lock:
                return strip_ansi("".join(c20_chunks))

        def w20(subs, timeout=8.0, all_req=False, since=0) -> bool:
            dl = time.monotonic() + timeout
            while time.monotonic() < dl:
                txt = s20()[since:]
                if (all(x in txt for x in subs) if all_req else any(x in txt for x in subs)):
                    return True
                if p_20c.poll() is not None:
                    return False
                time.sleep(0.08)
            return False

        try:
            w20(["Stream logs", "Start streaming"], 6.0, all_req=True)
            os.write(m20_fd, b"u")
            w20(["Paste Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m20_fd, b"j")
            time.sleep(0.15)
            os.write(m20_fd, b"\r")
            w20(["Jellyfin Stream URL"], 5.0)
            time.sleep(0.15)
            os.write(m20_fd, URL_NO_KEY.encode("utf-8"))
            time.sleep(0.15)
            os.write(m20_fd, b"\r")
            w20(['Loaded "Test Movie (2023)"'], 8.0)

            mk_st20 = len(s20())
            os.write(m20_fd, b"s")
            ok20_run = w20(["STREAMING", "HLS VOD", "Logging activity"], 8.0, all_req=True, since=mk_st20)
            time.sleep(0.25)
            os.write(m20_fd, b"q")
            ok20_stop = w20(["Stream stopped"], 6.0)

            # Open Stream logs viewer via 'L'
            mk_lg = len(s20())
            os.write(m20_fd, b"L")
            ok20_list = w20(["Stream logs (1/20)", "Test Movie (2023)"], 5.0, all_req=True, since=mk_lg)
            time.sleep(0.15)
            mk_vw = len(s20())
            os.write(m20_fd, b"\r")
            ok20_view = w20([f"=== Jellyfin Relay v{jf_mod.VERSION} Stream Log ===", "--- Activity ---", "Relay started on port 18148"],
                            5.0, all_req=True, since=mk_vw)
            os.write(m20_fd, b"q")
            time.sleep(0.15)
            os.write(m20_fd, b"\x1b")
            time.sleep(0.15)
            os.write(m20_fd, b"q")
            try:
                rc_20c = p_20c.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc_20c = -999
            saved_20c = jf_mod.list_stream_logs(home_20c / ".jellyfin-relay" / "logs")
            saved_txt_20c = saved_20c[0].read_text(encoding="utf-8") if saved_20c else ""
            check(
                "20c) PTY TUI writes persistent stream log with HLS VOD header/Activity/footer and opens it via 'L' viewer",
                ok20_run and ok20_stop and ok20_list and ok20_view
                and len(saved_20c) == 1
                and "--- Stream ended (stopped) ---" in saved_txt_20c
                and "LOG20C" not in saved_txt_20c
                and rc_20c == 0 and "Traceback" not in s20(),
                f"run={ok20_run}, stop={ok20_stop}, list={ok20_list}, view={ok20_view}, "
                f"logs={len(saved_20c)}, rc={rc_20c}",
            )
        finally:
            try:
                os.close(m20_fd)
            except OSError:
                pass
            t_r20.join(timeout=1.0)

        # 20d) VlcSession logs non-zero exit code vs clean exit
        home_20d = make_home()
        exit42_vlc = home_20d / "exit42_vlc.py"
        exit42_vlc.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(42)\n", encoding="utf-8")
        exit42_vlc.chmod(0o755)
        exit0_vlc = home_20d / "exit0_vlc.py"
        exit0_vlc.write_text(f"#!{sys.executable}\nimport sys\nsys.exit(0)\n", encoding="utf-8")
        exit0_vlc.chmod(0o755)
        vlc_logs_42: list[str] = []
        vlc_logs_0: list[str] = []
        sv_42 = jf_mod.VlcSession(lambda m: vlc_logs_42.append(m), vlc_binary=str(exit42_vlc),
                                  window_controller=lambda _v: True)
        sv_42.start_playback("http://127.0.0.1:18149/media/t.mkv", "Crash42")
        dl_42 = time.monotonic() + 3.0
        while time.monotonic() < dl_42 and not any("VLC closed" in ln for ln in vlc_logs_42):
            time.sleep(0.05)
        sv_42.stop_and_close()

        sv_0 = jf_mod.VlcSession(lambda m: vlc_logs_0.append(m), vlc_binary=str(exit0_vlc),
                                 window_controller=lambda _v: True)
        sv_0.start_playback("http://127.0.0.1:18149/media/t.mkv", "Clean0")
        dl_0 = time.monotonic() + 3.0
        while time.monotonic() < dl_0 and not any("VLC closed" in ln for ln in vlc_logs_0):
            time.sleep(0.05)
        sv_0.stop_and_close()

        check(
            "20d) VlcSession logs non-zero exit code (42) vs clean exit (0)",
            any("VLC closed (exit code 42)" in ln for ln in vlc_logs_42)
            and any(ln == "VLC closed" for ln in vlc_logs_0),
            f"vlc42={vlc_logs_42}, vlc0={vlc_logs_0}",
        )

        # 20e) DiskHlsBuffer progressive stream-through (known CL, chunked unknown CL, mid-download retry)
        seg_256k = bytes((i * 13 + 5) % 256 for i in range(256 * 1024))
        seg_128k = bytes((i * 7 + 11) % 256 for i in range(128 * 1024))
        seg_flaky = bytes((i * 3 + 17) % 256 for i in range(128 * 1024))
        s20e_hits: dict[str, int] = {}
        s20e_lock = threading.Lock()
        s20e_mode = {"kind": "normal"}
        s20e_iid = "bbbb2020cccc3030dddd4040eeee5050"

        class _Hls20eHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                p = urllib.parse.urlsplit(self.path).path
                with s20e_lock:
                    s20e_hits[p] = s20e_hits.get(p, 0) + 1
                    hit_n = s20e_hits[p]
                if p.endswith("/master.m3u8"):
                    b = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=5000000\nindex.m3u8\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if p.endswith("/index.m3u8"):
                    mk = s20e_mode["kind"]
                    if mk == "normal":
                        b = b"#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:3\n#EXTINF:2.0,\nseg_0.mp4\n#EXT-X-ENDLIST\n"
                    elif mk == "chunked":
                        b = b"#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:3\n#EXTINF:2.0,\nseg_chunked.mp4\n#EXT-X-ENDLIST\n"
                    else:
                        b = b"#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:3\n#EXTINF:2.0,\nseg_flaky.mp4\n#EXT-X-ENDLIST\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if p.endswith("/seg_0.mp4"):
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(seg_256k)))
                    self.end_headers()
                    for off in range(0, len(seg_256k), 16384):
                        self.wfile.write(seg_256k[off:off + 16384])
                        self.wfile.flush()
                        time.sleep(0.065)
                    return
                if p.endswith("/seg_chunked.mp4"):
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    for off in range(0, len(seg_128k), 16384):
                        self.wfile.write(seg_128k[off:off + 16384])
                        self.wfile.flush()
                        time.sleep(0.04)
                    return
                if p.endswith("/seg_flaky.mp4"):
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(seg_flaky)))
                    self.end_headers()
                    if hit_n == 1:
                        self.wfile.write(seg_flaky[:32768])
                        self.wfile.flush()
                        self.close_connection = True
                        return
                    self.wfile.write(seg_flaky)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def _fp_20():
            with socket.socket() as sx:
                sx.bind(("127.0.0.1", 0))
                return sx.getsockname()[1]

        srv_20e = ThreadingHTTPServer(("127.0.0.1", 0), _Hls20eHandler)
        port_20e = srv_20e.server_address[1]
        t_20e = threading.Thread(target=srv_20e.serve_forever, daemon=True)
        t_20e.start()
        try:
            # 1) Normal slow segment streams first bytes immediately (<0.55s vs ~1.04s full download)
            s20e_mode["kind"] = "normal"
            s20e_hits.clear()
            p_r20e1 = _fp_20()
            inf_20e = jf_mod.ItemInfo("S20e", s20e_iid, [], [], None, None,
                                      jf_mod.VideoInfo(0, "h264", 1920, 1080), 2.0)
            sr_20e1 = jf_mod.RelayServer(
                "vlc",
                jf_mod.JellyfinSource(f"http://127.0.0.1:{port_20e}", s20e_iid,
                                      jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", port=p_r20e1, buffer_mode="disk"),
                                      "K", info=inf_20e, mode="vlc"),
                lambda _m: None,
            )
            sr_20e1.start(open_browser=False, open_vlc=False)
            try:
                assert sr_20e1.hls_buffer is not None and sr_20e1.hls_buffer.wait_ready(5.0)
                t0_20e = time.monotonic()
                c20e = http.client.HTTPConnection("127.0.0.1", p_r20e1, timeout=10.0)
                c20e.request("GET", f"/Videos/{s20e_iid}/cached-hls/seg_00000.mp4")
                r20e = c20e.getresponse()
                first_chunk = r20e.read(16384)
                t_first = time.monotonic() - t0_20e
                rest_chunks = r20e.read()
                t_total = time.monotonic() - t0_20e
                cl_hdr = r20e.getheader("Content-Length")
                st_20e1 = r20e.status
                c20e.close()
                got_256k = first_chunk + rest_chunks

                # Rewind hits SSD with 0 extra upstream requests
                st_rw, _, got_rw = fetch(f"http://127.0.0.1:{p_r20e1}/Videos/{s20e_iid}/cached-hls/seg_00000.mp4", timeout=5.0)
                with s20e_lock:
                    seg0_hits = s20e_hits.get(f"/Videos/{s20e_iid}/seg_0.mp4", 0)
                ok_20e_norm = (
                    st_20e1 == 200 and st_rw == 200
                    and cl_hdr == str(len(seg_256k))
                    and t_first < 0.55 and t_total >= 0.70
                    and got_256k == seg_256k and got_rw == seg_256k
                    and seg0_hits == 1
                )
            finally:
                sr_20e1.stop()

            # 2) Unknown Content-Length (Connection: close) progressive stream
            s20e_mode["kind"] = "chunked"
            p_r20e2 = _fp_20()
            sr_20e2 = jf_mod.RelayServer(
                "vlc",
                jf_mod.JellyfinSource(f"http://127.0.0.1:{port_20e}", s20e_iid,
                                      jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", port=p_r20e2, buffer_mode="disk"),
                                      "K", info=inf_20e, mode="vlc"),
                lambda _m: None,
            )
            sr_20e2.start(open_browser=False, open_vlc=False)
            try:
                assert sr_20e2.hls_buffer is not None and sr_20e2.hls_buffer.wait_ready(5.0)
                c20c = http.client.HTTPConnection("127.0.0.1", p_r20e2, timeout=10.0)
                c20c.request("GET", f"/Videos/{s20e_iid}/cached-hls/seg_00000.mp4")
                r20c = c20c.getresponse()
                body_c = r20c.read()
                cl_c = r20c.getheader("Content-Length")
                st_c = r20c.status
                c20c.close()
                ok_20e_chunked = (st_c == 200 and cl_c is None and body_c == seg_128k)
            finally:
                sr_20e2.stop()

            # 3) Mid-download upstream failure recovers cleanly on retry
            s20e_mode["kind"] = "flaky"
            s20e_hits.clear()
            p_r20e3 = _fp_20()
            sr_20e3 = jf_mod.RelayServer(
                "vlc",
                jf_mod.JellyfinSource(f"http://127.0.0.1:{port_20e}", s20e_iid,
                                      jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", port=p_r20e3, buffer_mode="disk"),
                                      "K", info=inf_20e, mode="vlc"),
                lambda _m: None,
            )
            sr_20e3.start(open_browser=False, open_vlc=False)
            try:
                assert sr_20e3.hls_buffer is not None and sr_20e3.hls_buffer.wait_ready(5.0)
                got_flaky_path = sr_20e3.hls_buffer.get_segment("seg_00000.mp4", timeout=10.0)
                with s20e_lock:
                    flaky_hits = s20e_hits.get(f"/Videos/{s20e_iid}/seg_flaky.mp4", 0)
                ok_20e_flaky = (
                    got_flaky_path is not None
                    and got_flaky_path.read_bytes() == seg_flaky
                    and flaky_hits >= 2
                )
            finally:
                sr_20e3.stop()
        finally:
            srv_20e.shutdown()
            srv_20e.server_close()

        check(
            "20e) DiskHlsBuffer progressive stream-through serves first chunk fast (<0.55s), handles chunked EOF & recovers from mid-download drops",
            ok_20e_norm and ok_20e_chunked and ok_20e_flaky,
            f"norm={ok_20e_norm}(t_first={t_first:.3f}s,t_total={t_total:.3f}s,hits={seg0_hits}), "
            f"chunked={ok_20e_chunked}(cl={cl_c}), flaky={ok_20e_flaky}(hits={flaky_hits})",
        )

        # 20f) Startup speedups: parallel sub+fonts download, persistent SSD font/sub cache, & DiskHlsBuffer hold_prefetch/release_prefetch
        home_20f = make_home()
        fcache_20f = home_20f / "fcache"
        args_20f_log = home_20f / "args.jsonl"
        fake_vlc_20f = home_20f / "fake_vlc_20f.py"
        fake_vlc_20f.write_text(
            f"#!{sys.executable}\nimport json, pathlib, sys, time\n"
            f"pathlib.Path({str(args_20f_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "time.sleep(0.15)\n",
            encoding="utf-8",
        )
        fake_vlc_20f.chmod(0o755)
        f20_reqs: list[str] = []
        f20_lock = threading.Lock()
        f20_ass = (
            "[Script Info]\nTitle: Orig\nScriptType: v4.00+\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.50,0:00:02.00,Default,,0,0,0,,Cached ASS\n"
        ).encode("utf-8")

        class _Slow20fHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                p = urllib.parse.urlsplit(self.path).path
                with f20_lock:
                    f20_reqs.append(p)
                if p.endswith("/Stream.ass"):
                    time.sleep(0.25)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/x-ssa")
                    self.send_header("Content-Length", str(len(f20_ass)))
                    self.end_headers()
                    self.wfile.write(f20_ass)
                    return
                if "/Attachments/" in p:
                    time.sleep(0.25)
                    fb = b"FONT" + p.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-truetype-font")
                    self.send_header("Content-Length", str(len(fb)))
                    self.end_headers()
                    self.wfile.write(fb)
                    return
                if p.endswith("/master.m3u8"):
                    b = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=5000000\nindex.m3u8\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if p.endswith("/index.m3u8"):
                    b = (
                        "#EXTM3U\n#EXT-X-PLAYLIST-TYPE:VOD\n#EXT-X-TARGETDURATION:2\n"
                        '#EXT-X-MAP:URI="init.mp4"\n'
                        "#EXTINF:2.0,\nseg0.mp4\n#EXTINF:2.0,\nseg1.mp4\n"
                        "#EXTINF:2.0,\nseg2.mp4\n#EXTINF:2.0,\nseg3.mp4\n#EXT-X-ENDLIST\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(b)))
                    self.end_headers()
                    self.wfile.write(b)
                    return
                if p.endswith(".mp4"):
                    mb = b"MP4" + p.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(mb)))
                    self.end_headers()
                    self.wfile.write(mb)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        srv_20f = ThreadingHTTPServer(("127.0.0.1", 0), _Slow20fHandler)
        port_20f = srv_20f.server_address[1]
        threading.Thread(target=srv_20f.serve_forever, daemon=True).start()
        try:
            atts_20f = [
                (jf_mod.MediaAttachment(1, "f1.ttf", "application/x-truetype-font"),
                 f"http://127.0.0.1:{port_20f}/Attachments/1"),
                (jf_mod.MediaAttachment(2, "f2.otf", "application/vnd.ms-opentype"),
                 f"http://127.0.0.1:{port_20f}/Attachments/2"),
                (jf_mod.MediaAttachment(3, "f3.ttc", "font/collection"),
                 f"http://127.0.0.1:{port_20f}/Attachments/3"),
            ]
            # 1) Cold parallel fetch (<0.75s vs 4*0.25s = 1.0s serial)
            logs_20f1: list[str] = []
            sv1_20f = jf_mod.VlcSession(lambda m: logs_20f1.append(m), vlc_binary=str(fake_vlc_20f),
                                        window_controller=lambda _v: True, asset_cache_dir=fcache_20f)
            t0_20f = time.monotonic()
            sv1_20f.start_playback(
                f"http://127.0.0.1:{port_20f}/Videos/x/master.m3u8?sub=sidecar", "Parallel",
                subtitle_vtt_url=f"http://127.0.0.1:{port_20f}/Subtitles/2/0/Stream.ass",
                subtitle_name="Full Subs", subtitle_lang="eng",
                font_attachments=atts_20f, asset_cache_key="ep-key-1",
            )
            dt_cold = time.monotonic() - t0_20f
            tmp1_20f = sv1_20f._sub_temp_dir
            dl_a1 = time.monotonic() + 3.0
            while not args_20f_log.exists() and time.monotonic() < dl_a1:
                time.sleep(0.02)
            av1_20f = json.loads(args_20f_log.read_text(encoding="utf-8"))
            fd1_20f = Path(av1_20f[av1_20f.index("--ssa-fontsdir") + 1])
            fd1_files = sorted(p.name for p in fd1_20f.iterdir())
            sv1_20f.stop_and_close()
            ok_20f_par = (
                dt_cold < 0.75
                and fd1_files == ["1_f1.ttf", "2_f2.otf", "3_f3.ttc"]
                and (tmp1_20f is None or not tmp1_20f.exists())
                and (fcache_20f / "ep-key-1").is_dir()
            )

            # 2) Warm cache hit (0 upstream HTTP requests!)
            args_20f_log.unlink()
            with f20_lock:
                f20_reqs.clear()
            logs_20f2: list[str] = []
            sv2_20f = jf_mod.VlcSession(lambda m: logs_20f2.append(m), vlc_binary=str(fake_vlc_20f),
                                        window_controller=lambda _v: True, asset_cache_dir=fcache_20f)
            sv2_20f.start_playback(
                f"http://127.0.0.1:{port_20f}/Videos/x/master.m3u8?sub=sidecar", "Cached",
                subtitle_vtt_url=f"http://127.0.0.1:{port_20f}/Subtitles/2/0/Stream.ass",
                subtitle_name="Full Subs", subtitle_lang="eng",
                font_attachments=atts_20f, asset_cache_key="ep-key-1",
            )
            tmp2_20f = sv2_20f._sub_temp_dir
            dl_a2 = time.monotonic() + 3.0
            while not args_20f_log.exists() and time.monotonic() < dl_a2:
                time.sleep(0.02)
            av2_20f = json.loads(args_20f_log.read_text(encoding="utf-8"))
            fd2_20f = Path(av2_20f[av2_20f.index("--ssa-fontsdir") + 1])
            sf2_20f = Path(av2_20f[av2_20f.index("--sub-file") + 1])
            fd2_files = sorted(p.name for p in fd2_20f.iterdir())
            sf2_ok = sf2_20f.name == "sub.eng.ass" and "Cached ASS" in sf2_20f.read_text(encoding="utf-8")
            sv2_20f.stop_and_close()
            with f20_lock:
                warm_reqs = list(f20_reqs)
            ok_20f_cache = (
                warm_reqs == []
                and sf2_ok
                and fd2_files == ["1_f1.ttf", "2_f2.otf", "3_f3.ttc"]
                and any("cached" in ln for ln in logs_20f2)
                and (tmp2_20f is None or not tmp2_20f.exists())
                and (fcache_20f / "ep-key-1").is_dir()
            )

            # 3) DiskHlsBuffer.hold_prefetch() downloads init + start_idx only, then release_prefetch() completes
            with f20_lock:
                f20_reqs.clear()
            h_iid = "cccc2020dddd3030eeee4040ffff5050"
            h_src = jf_mod.JellyfinSource(
                f"http://127.0.0.1:{port_20f}", h_iid,
                jf_mod.StreamSettings(video_codec="h264", audio_codec="aac", buffer_mode="disk"),
                "K", info=jf_mod.ItemInfo("Hold", h_iid, [], [], None, None,
                                          jf_mod.VideoInfo(0, "h264", 1920, 1080), 8.0),
                mode="vlc",
            )
            h_buf = jf_mod.DiskHlsBuffer(h_src, home_20f / "hold_hls", lambda _m: None)
            h_buf.hold_prefetch()
            h_buf.start()
            try:
                assert h_buf.wait_ready(5.0)
                dl_h = time.monotonic() + 3.0
                while time.monotonic() < dl_h:
                    with h_buf.lock:
                        if h_buf.init["state"] == 1 and h_buf.segments[0]["state"] == 1:
                            break
                    time.sleep(0.05)
                time.sleep(0.4)
                with f20_lock:
                    held_reqs = [r for r in f20_reqs if r.endswith(".mp4")]
                h_buf.release_prefetch()
                dl_h2 = time.monotonic() + 5.0
                while time.monotonic() < dl_h2 and not h_buf.complete:
                    time.sleep(0.05)
                with f20_lock:
                    after_reqs = [r for r in f20_reqs if r.endswith(".mp4")]
                ok_20f_hold = (
                    all(r.endswith(("init.mp4", "seg0.mp4")) for r in held_reqs)
                    and any(r.endswith("seg0.mp4") for r in held_reqs)
                    and h_buf.complete
                    and any(r.endswith("seg3.mp4") for r in after_reqs)
                )
            finally:
                h_buf.stop()
        finally:
            srv_20f.shutdown()
            srv_20f.server_close()

        check(
            "20f) Startup speedups: parallel sub+fonts fetch (<0.75s), warm SSD cache (0 upstream GETs, temp cleaned) & DiskHlsBuffer hold/release prefetch",
            ok_20f_par and ok_20f_cache and ok_20f_hold,
            f"par={ok_20f_par}(dt={dt_cold:.3f}s,{fd1_files}), cache={ok_20f_cache}(reqs={warm_reqs},logs={logs_20f2}), "
            f"hold={ok_20f_hold}(held={held_reqs},after={after_reqs})",
        )

        # 20g) Expected Needed Bandwidth metadata parsing, estimator formula & TUI row integration
        bw_iid = "dddd2020eeee3030ffff4040aaaa5050"

        class _Bw20gHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                payload = {
                    "Items": [{
                        "Id": bw_iid,
                        "Name": "Bandwidth Test",
                        "Type": "Movie",
                        "RunTimeTicks": 10_000_000_000,
                        "MediaSources": [{
                            "Id": bw_iid,
                            "Bitrate": 12_000_000,
                            "Size": 1_500_000_000,
                            "DefaultAudioStreamIndex": 1,
                            "MediaStreams": [
                                {"Type": "Video", "Index": 0, "Codec": "hevc", "Width": 1920, "Height": 1080,
                                 "BitRate": 11_000_000, "VideoRange": "SDR", "IsDefault": True},
                                {"Type": "Audio", "Index": 1, "Codec": "opus", "Channels": 2,
                                 "BitRate": 256_000, "Language": "jpn", "IsDefault": True},
                                {"Type": "Subtitle", "Index": 2, "Codec": "ass", "Language": "eng",
                                 "IsTextSubtitleStream": True, "Title": "Main ASS", "IsDefault": True},
                            ],
                            "MediaAttachments": [
                                {"Index": 5, "FileName": "A.ttf", "MimeType": "font/ttf", "Size": 1_200_000},
                                {"Index": 6, "FileName": "B.otf", "MimeType": "font/otf", "Size": 1_800_000},
                            ],
                        }],
                    }]
                }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv_20g = ThreadingHTTPServer(("127.0.0.1", 0), _Bw20gHandler)
        port_20g = srv_20g.server_address[1]
        threading.Thread(target=srv_20g.serve_forever, daemon=True).start()
        try:
            inf_20g = jf_mod.fetch_item_info(f"http://127.0.0.1:{port_20g}", bw_iid, "K", fetch_segments=False)
        finally:
            srv_20g.shutdown()
            srv_20g.server_close()

        meta_ok = (
            inf_20g.source_bitrate == 12_000_000
            and inf_20g.source_size_bytes == 1_500_000_000
            and inf_20g.audio[0].bitrate == 256_000
            and [a.size_bytes for a in inf_20g.attachments] == [1_200_000, 1_800_000]
        )

        # Case 1: H.264 5 Mbps + AAC 192 kbps -> TS HLS (+16%)
        s_ts = jf_mod.StreamSettings(video_codec="h264", video_bitrate=5_000_000,
                                     audio_codec="aac", audio_bitrate=192_000, audio_channels="2.0",
                                     subtitle_index=None)
        e_ts = jf_mod.estimate_required_bandwidth(s_ts, inf_20g, mode="url")
        t_ts, k_ts = jf_mod.format_expected_bandwidth(e_ts, s_ts)
        ts_ok = (
            e_ts["transport_label"] == "TS HLS"
            and e_ts["total_bps"] == int(round(5_192_000 * 1.16))
            and "~6.0 Mbps" in t_ts and "TS HLS" in t_ts and k_ts == "ok"
        )

        # Case 2: HEVC 8 Mbps + Direct Opus 256 kbps + ASS fonts (uncached vs cached)
        s_hevc = jf_mod.StreamSettings(video_codec="hevc", video_bitrate=8_000_000,
                                       audio_codec="direct", audio_index=1, subtitle_index=2)
        e_hu = jf_mod.estimate_required_bandwidth(s_hevc, inf_20g, mode="vlc", fonts_cached=False)
        t_hu, k_hu = jf_mod.format_expected_bandwidth(e_hu, s_hevc)
        e_hc = jf_mod.estimate_required_bandwidth(s_hevc, inf_20g, mode="vlc", fonts_cached=True)
        t_hc, _ = jf_mod.format_expected_bandwidth(e_hc, s_hevc)
        hevc_ok = (
            e_hu["transport_label"] == "fMP4 HLS"
            and e_hu["audio_bps"] == 256_000 and not e_hu["audio_estimated"]
            and e_hu["total_bps"] == int(round(8_256_000 * 1.10))
            and e_hu["uses_sidecar_fonts"] and "+2 fonts" in t_hu and k_hu == "ok"
            and e_hc["fonts_cached"] and e_hc["startup_bytes"] == 0 and "2 fonts cached" in t_hc
        )

        # Case 3: Direct+Direct MKV uses source_bitrate (+8%, no audio double-count)
        s_dir = jf_mod.StreamSettings(video_codec="direct", audio_codec="direct",
                                      audio_index=1, subtitle_index=2)
        e_dir = jf_mod.estimate_required_bandwidth(s_dir, inf_20g, mode="vlc")
        t_dir, k_dir = jf_mod.format_expected_bandwidth(e_dir, s_dir)
        dir_ok = (
            e_dir["used_source_total"] and e_dir["transport_label"] == "MKV"
            and e_dir["total_bps"] == int(round(12_000_000 * 1.08))
            and "~13.0 Mbps" in t_dir and k_dir == "ok"
        )

        # Case 4: Direct Video with info=None -> unknown/dim
        e_unk = jf_mod.estimate_required_bandwidth(s_dir, None, mode="vlc")
        t_unk, k_unk = jf_mod.format_expected_bandwidth(e_unk, s_dir)
        unk_ok = (e_unk["unknown"] and e_unk["total_bps"] is None and k_unk == "dim" and "Depends on source" in t_unk)

        # Case 5: Download cap below needed -> warning
        s_cap = jf_mod.StreamSettings(video_codec="h264", video_bitrate=5_000_000,
                                      audio_codec="aac", audio_bitrate=192_000,
                                      buffer_mode="disk", download_limit_bps=4_000_000)
        e_cap = jf_mod.estimate_required_bandwidth(s_cap, inf_20g, mode="url")
        t_cap, k_cap = jf_mod.format_expected_bandwidth(e_cap, s_cap)
        cap_ok = (e_cap["cap_too_low"] and k_cap == "warn" and "cap 4 Mbps < needed" in t_cap)

        # Case 6: TUI row placement & STATIC_KEYS
        dummy_tui = object.__new__(jf_mod.TUI)
        dummy_tui.settings = s_hevc
        dummy_tui.mode = "vlc"
        dummy_tui.store = jf_mod.PresetStore(make_home() / "p.json")
        dummy_tui.cli_api_key = ""
        dummy_tui.cli_server_url = ""
        dummy_tui.cli_user = ""
        dummy_tui.cast_device = None
        dummy_tui.airplay_device = None
        dummy_tui.url = ""
        dummy_tui.url_api_key = ""
        dummy_tui.stream_origin = "search"
        dummy_tui.search_summary = ""
        dummy_tui.parsed = (f"http://127.0.0.1:{port_20g}", bw_iid)
        dummy_tui.info = inf_20g
        tui_rows = dummy_tui.rows()
        row_keys = [r[0] for r in tui_rows]
        ab_i = row_keys.index("abitrate")
        tui_row_ok = (
            "bandwidth" in jf_mod.STATIC_KEYS
            and row_keys[ab_i + 1] == "bandwidth"
            and tui_rows[ab_i + 1][1] == "Needed bandwidth"
            and "Mbps" in tui_rows[ab_i + 1][2]
        )

        check(
            "20g) Expected Needed Bandwidth parses BitRate/Size metadata, estimates TS/fMP4/MKV/fonts/cap accurately & sits in TUI Stream settings as static row",
            meta_ok and ts_ok and hevc_ok and dir_ok and unk_ok and cap_ok and tui_row_ok,
            f"meta={meta_ok}, ts={ts_ok}({t_ts!r}), hevc={hevc_ok}({t_hu!r}/{t_hc!r}), "
            f"dir={dir_ok}({t_dir!r}), unk={unk_ok}, cap={cap_ok}({t_cap!r}), tui={tui_row_ok}",
        )

        # 20h) Disk Buffer VLC --adaptive-maxbuffer 6000 & --network-caching 300 (applied only to buffered HLS VOD)
        home_20h = make_home()
        args_20h_log = home_20h / "args.jsonl"
        fake_vlc_20h = home_20h / "fake_vlc_20h.py"
        fake_vlc_20h.write_text(
            f"#!{sys.executable}\nimport json, pathlib, sys, time\n"
            f"pathlib.Path({str(args_20h_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "time.sleep(0.15)\n",
            encoding="utf-8",
        )
        fake_vlc_20h.chmod(0o755)
        h20_iid = "eeee2020ffff3030aaaa4040bbbb5050"
        inf_20h = jf_mod.ItemInfo(
            "MaxBuf Test", h20_iid, [], [], None, None,
            jf_mod.VideoInfo(0, "hevc", 1920, 1080), 60.0,
        )

        def _capture_vlc_argv(settings_obj, title_tag):
            if args_20h_log.exists():
                args_20h_log.unlink()
            logs_h: list[str] = []
            sr_h = jf_mod.RelayServer(
                "vlc",
                jf_mod.JellyfinSource("http://127.0.0.1:1", h20_iid, settings_obj, "K",
                                      info=inf_20h, mode="vlc"),
                lambda m: logs_h.append(m),
                vlc_binary=str(fake_vlc_20h),
            )
            try:
                sr_h.start_vlc(http_port=_fp_20(), window_controller=lambda _v: True)
                dl_h = time.monotonic() + 3.0
                while not args_20h_log.exists() and time.monotonic() < dl_h:
                    time.sleep(0.02)
                argv_h = json.loads(args_20h_log.read_text(encoding="utf-8"))
                return argv_h, logs_h
            finally:
                sr_h.stop_vlc()
                sr_h.httpd.server_close()
                sr_h._remove_session_dir()

        argv_disk_hls, logs_disk_hls = _capture_vlc_argv(
            jf_mod.StreamSettings(video_codec="hevc", audio_codec="direct", port=_fp_20(),
                                  buffer_mode="disk", subtitle_index=None),
            "disk-hls",
        )
        argv_live_hls, logs_live_hls = _capture_vlc_argv(
            jf_mod.StreamSettings(video_codec="hevc", audio_codec="direct", port=_fp_20(),
                                  buffer_mode="live", subtitle_index=None),
            "live-hls",
        )
        argv_disk_mkv, logs_disk_mkv = _capture_vlc_argv(
            jf_mod.StreamSettings(video_codec="direct", audio_codec="direct", port=_fp_20(),
                                  buffer_mode="disk", subtitle_index=None),
            "disk-mkv",
        )

        ok_20h_const = (
            jf_mod.VLC_DISK_ADAPTIVE_MAXBUFFER_MS == 6000
            and jf_mod.VLC_DISK_NETWORK_CACHING_MS == 300
            and jf_mod.VLC_DISK_PREBUFFER_SECS == 9
        )
        idx_mb = argv_disk_hls.index("--adaptive-maxbuffer") if "--adaptive-maxbuffer" in argv_disk_hls else -1
        idx_nc = argv_disk_hls.index("--network-caching") if "--network-caching" in argv_disk_hls else -1
        ok_20h_disk_hls = (
            idx_mb >= 0
            and idx_mb + 1 < len(argv_disk_hls)
            and argv_disk_hls[idx_mb + 1] == "6000"
            and idx_nc >= 0
            and idx_nc + 1 < len(argv_disk_hls)
            and argv_disk_hls[idx_nc + 1] == "300"
            and any("maxbuf=6000ms" in ln and "netcache=300ms" in ln for ln in logs_disk_hls)
        )
        ok_20h_live_hls = (
            "--adaptive-maxbuffer" not in argv_live_hls
            and "--network-caching" not in argv_live_hls
            and all("maxbuf=" not in ln and "netcache=" not in ln for ln in logs_live_hls)
        )
        ok_20h_disk_mkv = (
            "--adaptive-maxbuffer" not in argv_disk_mkv
            and "--network-caching" not in argv_disk_mkv
            and all("maxbuf=" not in ln and "netcache=" not in ln for ln in logs_disk_mkv)
        )
        check(
            "20h) Direct VLC passes --adaptive-maxbuffer 6000 & --network-caching 300 only for Disk Buffer HLS VOD (omitted for Live Proxy & Direct MKV)",
            ok_20h_const and ok_20h_disk_hls and ok_20h_live_hls and ok_20h_disk_mkv,
            f"const={ok_20h_const}, disk_hls={ok_20h_disk_hls}({argv_disk_hls}), "
            f"live_hls={ok_20h_live_hls}({argv_live_hls}), disk_mkv={ok_20h_disk_mkv}({argv_disk_mkv})",
        )

        # 20i) Non-blocking VLC Disk Buffer pre-buffering (9s / 3 segs), hold_prefetch release, cancellation & Live Proxy bypass
        home_20i = make_home()
        args_20i_log = home_20i / "args.jsonl"
        fake_vlc_20i = home_20i / "fake_vlc_20i.py"
        fake_vlc_20i.write_text(
            f"#!{sys.executable}\nimport json, pathlib, sys, time\n"
            f"pathlib.Path({str(args_20i_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "time.sleep(0.2)\n",
            encoding="utf-8",
        )
        fake_vlc_20i.chmod(0o755)
        i20_iid = "aaaa2099bbbb3099cccc4099dddd5099"
        gate_seg2 = threading.Event()
        seg_payload_20i = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"V" * 2048)
        init_payload_20i = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x01isom"
        ass_payload_20i = (
            "[Script Info]\nTitle: Test\n\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Hello\n"
        ).encode("utf-8")
        font_payload_20i = b"OTTO" + (b"F" * 128)
        master_20i = (
            "#EXTM3U\n#EXT-X-VERSION:7\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=4000000,RESOLUTION=1920x1080\n"
            "main.m3u8\n"
        ).encode("utf-8")
        main_20i = (
            "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:3\n"
            "#EXT-X-PLAYLIST-TYPE:VOD\n"
            '#EXT-X-MAP:URI="init.mp4"\n'
            + "".join(f"#EXTINF:3.000,\nseg_{idx:05d}.mp4\n" for idx in range(5))
            + "#EXT-X-ENDLIST\n"
        ).encode("utf-8")

        class _Hls20iHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            def log_message(self, *args):
                pass
            def do_GET(self):
                p = urllib.parse.urlsplit(self.path).path
                if p.endswith("/master.m3u8"):
                    body, ct = master_20i, "application/vnd.apple.mpegurl"
                elif p.endswith("/main.m3u8"):
                    body, ct = main_20i, "application/vnd.apple.mpegurl"
                elif p.endswith("/init.mp4"):
                    body, ct = init_payload_20i, "video/mp4"
                elif p.endswith("/seg_00002.mp4"):
                    gate_seg2.wait(timeout=10.0)
                    body, ct = seg_payload_20i, "video/mp4"
                elif "/seg_" in p and p.endswith(".mp4"):
                    body, ct = seg_payload_20i, "video/mp4"
                elif p.endswith("/Stream.ass"):
                    body, ct = ass_payload_20i, "text/plain; charset=utf-8"
                elif "/Attachments/" in p:
                    body, ct = font_payload_20i, "font/otf"
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv_20i = ThreadingHTTPServer(("127.0.0.1", 0), _Hls20iHandler)
        port_20i = srv_20i.server_address[1]
        threading.Thread(target=srv_20i.serve_forever, daemon=True).start()
        try:
            sub_20i = jf_mod.Track(
                2, "English ASS", is_default=True, codec="ass",
                is_text=True, language="eng", title="Full Subtitles",
            )
            att_20i = jf_mod.MediaAttachment(
                10, "TestFont.otf", "font/otf",
                f"/Videos/{i20_iid}/{i20_iid}/Attachments/10",
            )
            inf_20i = jf_mod.ItemInfo(
                "Prebuf Test", i20_iid, [], [sub_20i], None, 2,
                jf_mod.VideoInfo(0, "hevc", 1920, 1080), 15.0,
                attachments=[att_20i],
            )
            orig_font_dir = jf_mod.FONT_CACHE_DIR
            jf_mod.FONT_CACHE_DIR = home_20i / "fonts-cache"
            try:
                # 1) Cold sidecar+font + Disk Buffer pre-buffer waits for 9s (3x3s) without blocking start()
                logs_20i: list[str] = []
                sr_20i = jf_mod.RelayServer(
                    "vlc",
                    jf_mod.JellyfinSource(
                        f"http://127.0.0.1:{port_20i}", i20_iid,
                        jf_mod.StreamSettings(
                            video_codec="hevc", audio_codec="direct", port=_fp_20(),
                            buffer_mode="disk", subtitle_index=2, subtitle_mode="soft",
                        ),
                        "K", info=inf_20i, mode="vlc",
                    ),
                    lambda m: logs_20i.append(m),
                    vlc_binary=str(fake_vlc_20i),
                )
                try:
                    t0_20i = time.monotonic()
                    sr_20i.start(open_browser=False, open_vlc=True)
                    start_elapsed = time.monotonic() - t0_20i
                    snap_init = sr_20i.vlc_snapshot()
                    alive_init = sr_20i.vlc_session is not None and sr_20i.vlc_session.is_alive()
                    sr_20i.resume_vlc_fullscreen()
                    dl_6s = time.monotonic() + 5.0
                    snap_prog = snap_init
                    while time.monotonic() < dl_6s:
                        snap_prog = sr_20i.vlc_snapshot()
                        if snap_prog and ("6s /" in snap_prog.state or "7s /" in snap_prog.state or "8s /" in snap_prog.state):
                            break
                        time.sleep(0.05)
                    not_spawned_before_gate = not args_20i_log.exists()
                    gate_seg2.set()
                    dl_sp = time.monotonic() + 5.0
                    while not args_20i_log.exists() and time.monotonic() < dl_sp:
                        time.sleep(0.03)
                    argv_20i = json.loads(args_20i_log.read_text(encoding="utf-8")) if args_20i_log.exists() else []
                    ok_20i_start = (
                        start_elapsed < 1.5
                        and snap_init is not None and snap_init.state.startswith("Pre-buffering")
                        and alive_init
                        and snap_prog is not None and snap_prog.state.startswith("Pre-buffering")
                        and ("6s / 9s" in snap_prog.state)
                        and not_spawned_before_gate
                        and "--adaptive-maxbuffer" in argv_20i and "6000" in argv_20i
                        and "--network-caching" in argv_20i and "300" in argv_20i
                        and "--sub-file" in argv_20i
                        and "--ssa-fontsdir" in argv_20i
                        and any("VLC pre-buffer ready (9s cached) — launching VLC" in ln for ln in logs_20i)
                    )
                finally:
                    gate_seg2.set()
                    sr_20i.stop(skip_sync=True)

                # 2) Cancel during pre-buffering stops promptly without ever spawning VLC
                gate_seg2.clear()
                if args_20i_log.exists():
                    args_20i_log.unlink()
                sr_20i_c = jf_mod.RelayServer(
                    "vlc",
                    jf_mod.JellyfinSource(
                        f"http://127.0.0.1:{port_20i}", i20_iid,
                        jf_mod.StreamSettings(
                            video_codec="hevc", audio_codec="direct", port=_fp_20(),
                            buffer_mode="disk", subtitle_index=None,
                        ),
                        "K", info=inf_20i, mode="vlc",
                    ),
                    lambda _m: None,
                    vlc_binary=str(fake_vlc_20i),
                )
                try:
                    sr_20i_c.start(open_browser=False, open_vlc=True)
                    time.sleep(0.25)
                    snap_c = sr_20i_c.vlc_snapshot()
                    t0_stop = time.monotonic()
                    sr_20i_c.stop_vlc()
                    stop_vlc_elapsed = time.monotonic() - t0_stop
                    gate_seg2.set()
                    sr_20i_c.stop(skip_sync=True)
                    stop_elapsed = time.monotonic() - t0_stop
                    time.sleep(0.2)
                    ok_20i_cancel = (
                        snap_c is not None and snap_c.state.startswith("Pre-buffering")
                        and stop_vlc_elapsed < 1.0
                        and stop_elapsed < 3.0
                        and not args_20i_log.exists()
                    )
                finally:
                    gate_seg2.set()

                # 3) Live Proxy HLS VOD does not pre-buffer (spawns stub VLC immediately)
                if args_20i_log.exists():
                    args_20i_log.unlink()
                logs_20i_l: list[str] = []
                sr_20i_l = jf_mod.RelayServer(
                    "vlc",
                    jf_mod.JellyfinSource(
                        f"http://127.0.0.1:{port_20i}", i20_iid,
                        jf_mod.StreamSettings(
                            video_codec="hevc", audio_codec="direct", port=_fp_20(),
                            buffer_mode="live", subtitle_index=None,
                        ),
                        "K", info=inf_20i, mode="vlc",
                    ),
                    lambda m: logs_20i_l.append(m),
                    vlc_binary=str(fake_vlc_20i),
                )
                try:
                    sr_20i_l.start(open_browser=False, open_vlc=True)
                    dl_l = time.monotonic() + 3.0
                    while not args_20i_log.exists() and time.monotonic() < dl_l:
                        time.sleep(0.02)
                    ok_20i_live = (
                        args_20i_log.exists()
                        and all("pre-buffer" not in ln.lower() for ln in logs_20i_l)
                    )
                finally:
                    sr_20i_l.stop(skip_sync=True)

                check(
                    "20i) VLC Disk Buffer pre-buffers 9s non-blockingly after cold sidecar/font download, cancels cleanly & skips Live Proxy",
                    ok_20i_start and ok_20i_cancel and ok_20i_live,
                    f"start={ok_20i_start}(el={start_elapsed:.2f}s, init={snap_init}, prog={snap_prog}, "
                    f"pre_gate={not_spawned_before_gate}, argv={argv_20i}), "
                    f"cancel={ok_20i_cancel}(stop_el={stop_elapsed:.2f}s, snap={snap_c}), "
                    f"live={ok_20i_live}",
                )
            finally:
                jf_mod.FONT_CACHE_DIR = orig_font_dir
        finally:
            gate_seg2.set()
            srv_20i.shutdown()
            srv_20i.server_close()

    finally:
        for p in active_procs:
            if p is not None and p.poll() is None:
                p.kill()
                try:
                    p.wait(timeout=3)
                except Exception:
                    pass
        for d in temp_dirs:
            shutil.rmtree(d, ignore_errors=True)

    failed = [name for name, ok in results if not ok]
    print(f"\nSummary: {len(results) - len(failed)}/{len(results)} passed.")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()

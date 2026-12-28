#!/usr/bin/env python3
import fcntl
import http.client
import json
import os
import pty
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.request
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
            "2a) VLC UA on / returns titled M3U (#PLAYLIST/#EXTINF) whose target serves MKVDATA",
            st_m3u == 200 and ct_m3u.startswith("audio/x-mpegurl")
            and "#EXTM3U" in txt_m3u
            and "#PLAYLIST:Test Movie (2023)" in txt_m3u
            and "#EXTINF:7200,Test Movie (2023)" in txt_m3u
            and target_2a.endswith("/media/Test%20Movie%20%282023%29.mkv")
            and st == 200 and body.startswith(b"MKVDATA"),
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
        mkv2 = [l for l in lines2 if "/stream.mkv" in l]
        master2 = [l for l in lines2 if "/master.m3u8" in l]
        dels2 = [l for l in lines2 if l.startswith("DELETE /Videos/ActiveEncodings")]
        check(
            "2h) Default transcode params on MKV/HLS and 2 DELETE cleanups",
            any("maxWidth=3840" in l and "maxHeight=2160" in l and "videoBitRate=5000000" in l
                and "videoCodec=h264" in l and "audioCodec=aac" in l and "static=false" in l for l in mkv2)
            and any("segmentContainer=ts" in l for l in master2)
            and len(dels2) == 2,
            f"mkv={mkv2}, master={master2}, dels={len(dels2)}",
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
        check("4b) Installed launcher --version prints 'jellyfin-relay 2.7'",
              r.returncode == 0 and r.stdout.strip() == "jellyfin-relay 2.7",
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
        # 8a) Eager prefetch + completion release + VLC titled M3U -> HLS master.m3u8
        clear_log()
        p8a = start_relay([URL_NO_KEY, "--port", "18080"], home_key)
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
        st_vlc_8a, _, body_vlc_8a = fetch("http://127.0.0.1:18080/", ua="VLC/3.0.24")
        txt_vlc_8a = body_vlc_8a.decode("utf-8", errors="replace")
        target_vlc_8a = parse_m3u_target(body_vlc_8a)
        check(
            "8a) Eager HLS prefetch caches 40 segments with no client, releases Jellyfin, VLC / -> titled M3U to master.m3u8",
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
        time.sleep(3.0)
        fetched_before = count_log("/hls1/main/")
        fetch(f"http://127.0.0.1:18080{MASTER_PATH}")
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
            "8j) --no-buffer serves live MKV via VLC M3U target with no session cache directory",
            st_8jm == 200 and st_8j == 200 and body_8j.startswith(b"MKVDATA") and no_sdir_8j,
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

            # 5c) Open Stream menu ('u'), check both options, pick Option 1 (Paste Stream URL - HDR movie!)
            os.write(master_fd, b"u")
            ok5c_menu = wait_for(["Paste Stream URL", "Search Jellyfin server"], 5.0, all_required=True)
            time.sleep(0.2)
            os.write(master_fd, b"\r")  # Option 1: Paste Stream URL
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

            # 5d) Open Stream menu ('u'), pick Option 2 (Search Jellyfin server) -> Series -> Season 2 -> Episode
            os.write(master_fd, b"u")
            time.sleep(0.4)
            os.write(master_fd, b"j")   # move to Option 2: Search Jellyfin server
            time.sleep(0.2)
            os.write(master_fd, b"\r")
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
                "5e) Streams searched episode with DISK BUFFER, LIVE BITRATE, VLC titled M3U (en-dash), and AirPlay title",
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

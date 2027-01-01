#!/usr/bin/env python3
import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRATCH = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(SCRATCH, "mock.log")
ITEM_ID = "4b5f72e4329e93e75b2bff5ac1f9e1fc"
HDR_ID = "aa11bb22cc33dd44ee55ff6600112233"
HLG_ID = "bb22cc33dd44ee55ff66001122334455"
SERIES_ID = "aaaa1111bbbb2222cccc3333dddd4444"
SEASON1_ID = "11112222333344445555666677778888"
SEASON2_ID = "22223333444455556666777788889999"
EPISODE_S1_ID = "dddd4444eeee5555ffff6666aaaa7777"
EPISODE_ID = "eeee5555ffff6666aaaa7777bbbb8888"
EPISODE2_ID = "ffff6666aaaa7777bbbb8888cccc9999"
PLAYLIST_ID = "99998888777766665555444433332222"
DEFSUB_ID = "cc33dd44ee55ff660011223344556677"
DEFSUB_FLAG_ID = "dd44ee55ff6600112233445566778899"

SEG_DUR = 2.0
CODEC_PARAM_RE = re.compile(r"^[a-zA-Z0-9\-._,|]{0,40}$")
DIRECT_DATA = b"MKVDATA" + bytes((i * 7 + 3) % 256 for i in range(2 * 1024 * 1024 + 12345))

HDR_SAMPLE_PATH = os.path.join(SCRATCH, "sample_hdr10.mkv")
HLG_SAMPLE_PATH = os.path.join(SCRATCH, "sample_hlg.mkv")


def ensure_sample_mkv(path: str, trc: str) -> bytes:
    if not os.path.exists(path):
        ffmpeg = "/opt/homebrew/bin/ffmpeg"
        srt_path = path + ".srt"
        with open(srt_path, "w", encoding="utf-8") as f:
            f.write("1\n00:00:00,000 --> 00:00:01,500\nSample HDR Subtitle\n")
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=s=640x360:d=1.5:r=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1.5",
            "-i", srt_path,
            "-map", "0:v:0", "-map", "1:a:0", "-map", "2:s:0",
            "-c:v", "libx265", "-preset", "ultrafast", "-pix_fmt", "yuv420p10le",
            "-color_primaries", "bt2020", "-color_trc", trc, "-colorspace", "bt2020nc",
            "-x265-params", f"log-level=error:colorprim=bt2020:transfer={trc}:colormatrix=bt2020nc",
            "-c:a", "aac", "-b:a", "128k",
            "-c:s", "srt",
            "-f", "matroska", "-y", path,
        ]
        subprocess.run(cmd, check=True)
        try:
            os.remove(srt_path)
        except OSError:
            pass
    with open(path, "rb") as f:
        return f.read()


MEDIA_STREAMS = [
    {
        "Type": "Video", "Index": 0, "DisplayTitle": "4K HEVC SDR",
        "Codec": "hevc", "Width": 3840, "Height": 2160, "BitDepth": 8,
        "VideoRange": "SDR", "VideoRangeType": "SDR",
        "ColorTransfer": "bt709", "ColorPrimaries": "bt709", "ColorSpace": "bt709",
        "BitRate": 15000000, "IsDefault": True,
    },
    {
        "Type": "Audio",
        "Index": 1,
        "Codec": "aac",
        "Language": "eng",
        "Channels": 2,
        "DisplayTitle": "English - AAC - Stereo - Default",
        "IsDefault": True,
    },
    {"Type": "Audio", "Index": 2, "Codec": "flac", "Language": "jpn", "Channels": 6,
     "DisplayTitle": "Japanese - FLAC - 5.1"},
    {"Type": "Subtitle", "Index": 3, "Codec": "subrip", "Language": "eng", "IsTextSubtitleStream": True,
     "DisplayTitle": "English - SUBRIP"},
    {
        "Type": "Subtitle",
        "Index": 4,
        "Codec": "pgssub",
        "Language": "eng",
        "IsTextSubtitleStream": False,
        "DisplayTitle": "English - PGSSUB",
        "IsForced": True,
    },
]

# Episode 2 intentionally shifts subtitle indices & codecs (#3 is Forced SRT, #4 is non-forced ASS)
# so track preservation must match language + forced flag rather than raw index.
EPISODE2_MEDIA_STREAMS = [
    MEDIA_STREAMS[0],
    MEDIA_STREAMS[1],
    MEDIA_STREAMS[2],
    {
        "Type": "Subtitle",
        "Index": 3,
        "Codec": "subrip",
        "Language": "eng",
        "IsTextSubtitleStream": True,
        "DisplayTitle": "English - SUBRIP",
        "IsForced": True,
    },
    {
        "Type": "Subtitle",
        "Index": 4,
        "Codec": "ass",
        "Language": "eng",
        "Title": "Full Subtitles (CR)",
        "IsTextSubtitleStream": True,
        "DisplayTitle": "English - ASS",
        "IsForced": False,
    },
]

HDR_MEDIA_STREAMS = [
    {
        "Type": "Video", "Index": 0, "DisplayTitle": "4K HEVC HDR10",
        "Codec": "hevc", "Width": 3840, "Height": 2160, "BitDepth": 10,
        "VideoRange": "HDR", "VideoRangeType": "HDR10",
        "ColorTransfer": "smpte2084", "ColorPrimaries": "bt2020", "ColorSpace": "bt2020nc",
        "BitRate": 25000000, "IsDefault": True,
    },
    {
        "Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2,
        "DisplayTitle": "English - AAC - Stereo - Default", "IsDefault": True,
    },
    {
        "Type": "Subtitle", "Index": 2, "Codec": "subrip", "IsTextSubtitleStream": True,
        "DisplayTitle": "English - SUBRIP",
    },
]

HLG_MEDIA_STREAMS = [
    {
        "Type": "Video", "Index": 0, "DisplayTitle": "1080p HEVC HLG",
        "Codec": "hevc", "Width": 1920, "Height": 1080, "BitDepth": 10,
        "VideoRange": "HDR", "VideoRangeType": "HLG",
        "ColorTransfer": "arib-std-b67", "ColorPrimaries": "bt2020", "ColorSpace": "bt2020nc",
        "BitRate": 18000000, "IsDefault": True,
    },
    {
        "Type": "Audio", "Index": 1, "Codec": "aac", "Channels": 2,
        "DisplayTitle": "English - AAC - Stereo - Default", "IsDefault": True,
    },
]

ITEM = {
    "Name": "Test Movie",
    "ProductionYear": 2023,
    "Type": "Movie",
    "Id": ITEM_ID,
    "RunTimeTicks": 72_000_000_000,
    "MediaSources": [
        {
            "Id": ITEM_ID,
            "Name": "Test Movie 2160p",
            "DefaultAudioStreamIndex": 1,
            "MediaStreams": MEDIA_STREAMS,
        }
    ],
}

SERIES = {
    "Id": SERIES_ID,
    "Name": "Test Show",
    "ProductionYear": 2021,
    "Type": "Series",
}

SEASON1 = {
    "Id": SEASON1_ID,
    "Name": "Season 1",
    "Type": "Season",
    "IndexNumber": 1,
}

SEASON2 = {
    "Id": SEASON2_ID,
    "Name": "Season 2",
    "Type": "Season",
    "IndexNumber": 2,
}

EPISODE_S1 = {
    "Id": EPISODE_S1_ID,
    "Name": "Pilot",
    "SeriesName": "Test Show",
    "SeriesId": SERIES_ID,
    "SeasonId": SEASON1_ID,
    "ParentIndexNumber": 1,
    "IndexNumber": 1,
    "Type": "Episode",
    "RunTimeTicks": 28_000_000_000,
    "MediaSources": [
        {
            "Id": EPISODE_S1_ID,
            "Name": "Test Show S01E01",
            "DefaultAudioStreamIndex": 1,
            "MediaStreams": MEDIA_STREAMS,
        }
    ],
}

EPISODE = {
    "Id": EPISODE_ID,
    "Name": "Finale",
    "SeriesName": "Test Show",
    "SeriesId": SERIES_ID,
    "SeasonId": SEASON2_ID,
    "ParentIndexNumber": 2,
    "IndexNumber": 6,
    "Type": "Episode",
    "RunTimeTicks": 30_000_000_000,
    "MediaSources": [
        {
            "Id": EPISODE_ID,
            "Name": "Test Show S02E06",
            "DefaultAudioStreamIndex": 1,
            "MediaStreams": MEDIA_STREAMS,
        }
    ],
}

EPISODE2 = {
    "Id": EPISODE2_ID,
    "Name": "Epilogue",
    "SeriesName": "Test Show",
    "SeriesId": SERIES_ID,
    "SeasonId": SEASON2_ID,
    "ParentIndexNumber": 2,
    "IndexNumber": 7,
    "Type": "Episode",
    "RunTimeTicks": 31_000_000_000,
    "MediaSources": [
        {
            "Id": EPISODE2_ID,
            "Name": "Test Show S02E07",
            "DefaultAudioStreamIndex": 1,
            "MediaStreams": EPISODE2_MEDIA_STREAMS,
            "MediaAttachments": [
                {
                    "Index": 5,
                    "FileName": "AnimeFont.ttf",
                    "MimeType": "application/x-truetype-font",
                    "DeliveryUrl": f"/Videos/{EPISODE2_ID}/{EPISODE2_ID}/Attachments/5",
                }
            ],
        }
    ],
}

PLAYLIST = {
    "Id": PLAYLIST_ID,
    "Name": "Weekend Marathon",
    "Type": "Playlist",
}

HDR_ITEM = {
    "Name": "Dune HDR Movie",
    "ProductionYear": 2024,
    "Type": "Movie",
    "Id": HDR_ID,
    "RunTimeTicks": 15_000_000,
    "MediaSources": [
        {
            "Id": HDR_ID,
            "Name": "Dune HDR 2160p",
            "DefaultAudioStreamIndex": 1,
            "MediaStreams": HDR_MEDIA_STREAMS,
        }
    ],
}

HLG_ITEM = {
    "Name": "Nature HLG Doc",
    "ProductionYear": 2024,
    "Type": "Movie",
    "Id": HLG_ID,
    "RunTimeTicks": 15_000_000,
    "MediaSources": [
        {
            "Id": HLG_ID,
            "Name": "Nature HLG 1080p",
            "DefaultAudioStreamIndex": 1,
            "MediaStreams": HLG_MEDIA_STREAMS,
        }
    ],
}

DEFSUB_MEDIA_STREAMS = [
    MEDIA_STREAMS[0],
    MEDIA_STREAMS[1],
    MEDIA_STREAMS[2],
    {
        "Type": "Subtitle", "Index": 3, "Codec": "subrip", "Language": "eng",
        "IsTextSubtitleStream": True, "DisplayTitle": "English - SUBRIP", "IsDefault": True,
    },
    MEDIA_STREAMS[4],
]

DEFSUB_FLAG_MEDIA_STREAMS = [
    MEDIA_STREAMS[0],
    MEDIA_STREAMS[1],
    MEDIA_STREAMS[2],
    MEDIA_STREAMS[3],
    {
        "Type": "Subtitle", "Index": 4, "Codec": "pgssub", "Language": "eng",
        "IsTextSubtitleStream": False, "DisplayTitle": "English - PGSSUB",
        "IsForced": True, "IsDefault": True,
    },
]

DEFSUB_ITEM = {
    "Name": "Default Sub Movie",
    "ProductionYear": 2025,
    "Type": "Movie",
    "Id": DEFSUB_ID,
    "RunTimeTicks": 72_000_000_000,
    "MediaSources": [
        {
            "Id": DEFSUB_ID,
            "Name": "Default Sub Movie 2160p",
            "DefaultAudioStreamIndex": 1,
            "DefaultSubtitleStreamIndex": 3,
            "MediaStreams": DEFSUB_MEDIA_STREAMS,
        }
    ],
}

DEFSUB_FLAG_ITEM = {
    "Name": "Flagged Default Sub Movie",
    "ProductionYear": 2025,
    "Type": "Movie",
    "Id": DEFSUB_FLAG_ID,
    "RunTimeTicks": 72_000_000_000,
    "MediaSources": [
        {
            "Id": DEFSUB_FLAG_ID,
            "Name": "Flagged Default Sub Movie 2160p",
            "DefaultAudioStreamIndex": 1,
            "MediaStreams": DEFSUB_FLAG_MEDIA_STREAMS,
        }
    ],
}

ITEMS_BY_ID = {
    ITEM_ID: ITEM,
    HDR_ID: HDR_ITEM,
    HLG_ID: HLG_ITEM,
    EPISODE_S1_ID: EPISODE_S1,
    EPISODE_ID: EPISODE,
    EPISODE2_ID: EPISODE2,
    PLAYLIST_ID: PLAYLIST,
    DEFSUB_ID: DEFSUB_ITEM,
    DEFSUB_FLAG_ID: DEFSUB_FLAG_ITEM,
}

CATALOG = [ITEM, HDR_ITEM, HLG_ITEM, SERIES, EPISODE, PLAYLIST]

MOCK_USERS = [
    {"Id": "u1", "Name": "AdminUser", "Policy": {"IsAdministrator": True, "IsDisabled": False}},
    {"Id": "u2", "Name": "LivingRoom", "Policy": {"IsAdministrator": False, "IsDisabled": False}},
]
USER_DATA_LOCK = threading.Lock()
USER_DATA: dict[tuple[str, str], dict] = {}


def _get_user_data(uid: str, item_id: str) -> dict:
    key = (uid, item_id.replace("-", "").lower())
    with USER_DATA_LOCK:
        if key not in USER_DATA:
            init_resume = 0
            if key[1] == ITEM_ID.lower():
                raw = os.environ.get("MOCK_RESUME_SECS", "0")
                try:
                    init_resume = int(round(float(raw) * 10_000_000))
                except ValueError:
                    init_resume = 0
            USER_DATA[key] = {
                "PlaybackPositionTicks": init_resume,
                "Played": False,
                "PlayCount": 0,
            }
        return dict(USER_DATA[key])


def _update_user_data(uid: str, item_id: str, patch: dict) -> dict:
    key = (uid, item_id.replace("-", "").lower())
    with USER_DATA_LOCK:
        cur = USER_DATA.get(key) or {
            "PlaybackPositionTicks": 0,
            "Played": False,
            "PlayCount": 0,
        }
        if "PlaybackPositionTicks" in patch and isinstance(patch["PlaybackPositionTicks"], (int, float)):
            cur["PlaybackPositionTicks"] = max(0, int(patch["PlaybackPositionTicks"]))
        if "Played" in patch and isinstance(patch["Played"], bool):
            cur["Played"] = patch["Played"]
        if "PlayCount" in patch and isinstance(patch["PlayCount"], int):
            cur["PlayCount"] = max(0, patch["PlayCount"])
        USER_DATA[key] = cur
        return dict(cur)


def _mark_played(uid: str, item_id: str, played: bool) -> dict:
    key = (uid, item_id.replace("-", "").lower())
    with USER_DATA_LOCK:
        cur = USER_DATA.get(key) or {
            "PlaybackPositionTicks": 0,
            "Played": False,
            "PlayCount": 0,
        }
        cur["Played"] = bool(played)
        if played:
            cur["PlaybackPositionTicks"] = 0
            cur["PlayCount"] = int(cur.get("PlayCount") or 0) + 1
        USER_DATA[key] = cur
        return dict(cur)


def search_catalog(term: str):
    q = term.strip().lower()
    matched = []
    for obj in CATALOG:
        hay = f"{obj.get('Name', '')} {obj.get('SeriesName', '')}".lower()
        if q in hay:
            matched.append(obj)
    return matched


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


class MockJellyfinV2(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _record(self, method: str, extra: str = ""):
        auth = self.headers.get("Authorization", "")
        rng = self.headers.get("Range", "")
        tail = f" {extra}" if extra else ""
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{method} {self.path} AUTH={auth} RANGE={rng} PORT={self.client_address[1]}{tail}\n")
            f.flush()

    def _send(self, status: int, body: bytes = b"", ctype: str = "application/octet-stream", send_body: bool = True):
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)

    def _send_ranged(self, data: bytes, ctype: str, send_body: bool):
        total = len(data)
        range_hdr = self.headers.get("Range", "")
        if range_hdr.startswith("bytes=") and total > 0:
            spec = range_hdr[6:].split(",", 1)[0].strip()
            m = re.match(r"^(\d*)-(\d*)$", spec)
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else total - 1
                else:
                    suffix = int(m.group(2))
                    start = max(0, total - suffix)
                    end = total - 1
                if start >= total or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, total - 1)
                part = data[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                if send_body and part:
                    self.wfile.write(part)
                return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(total))
        self.end_headers()
        if send_body and data:
            self.wfile.write(data)

    def _send_json(self, status: int, obj, send_body: bool = True):
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json", send_body)

    def _handle_get(self, send_body: bool):
        self._record("GET" if send_body else "HEAD")
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        qs = urllib.parse.parse_qs(parts.query)

        if "/stream.mkv" in path or path.endswith("/master.m3u8") or path.endswith("/main.m3u8"):
            for param in ("videoCodec", "audioCodec"):
                for val in qs.get(param, []):
                    if not CODEC_PARAM_RE.match(val):
                        self._send_json(
                            400,
                            {"errors": {param: [f"The field {param} must match regex"]}},
                            send_body,
                        )
                        return

        if path == "/System/Info/Public":
            self._send_json(200, {}, send_body)
        elif path.endswith("/PlaybackInfo"):
            chosen = next((obj for iid, obj in ITEMS_BY_ID.items() if iid in path), ITEM)
            self._send_json(200, {"MediaSources": chosen["MediaSources"]}, send_body)
        elif path == "/Search/Hints":
            term = (qs.get("searchTerm") or [""])[0]
            self._send_json(200, {"SearchHints": search_catalog(term)}, send_body)
        elif path == f"/Shows/{SERIES_ID}/Seasons":
            self._send_json(200, {"Items": [SEASON1, SEASON2]}, send_body)
        elif path == f"/Shows/{SERIES_ID}/Episodes":
            sid = (qs.get("seasonId") or [None])[0]
            if sid == SEASON2_ID:
                eps = [EPISODE, EPISODE2]
            elif sid == SEASON1_ID:
                eps = [EPISODE_S1]
            else:
                eps = [EPISODE_S1, EPISODE, EPISODE2]
            self._send_json(200, {"Items": eps}, send_body)
        elif path == f"/Playlists/{PLAYLIST_ID}/Items":
            self._send_json(200, {"Items": [ITEM, HDR_ITEM]}, send_body)
        elif path.startswith("/MediaSegments/"):
            if EPISODE_ID in path:
                outro_s = float(os.environ.get("MOCK_OUTRO_SECS", "2700"))
                self._send_json(200, {
                    "Items": [
                        {
                            "Id": "seg-outro-1",
                            "ItemId": EPISODE_ID,
                            "Type": "Outro",
                            "StartTicks": int(round(outro_s * 10_000_000)),
                            "EndTicks": 30_000_000_000,
                        }
                    ],
                    "TotalRecordCount": 1,
                }, send_body)
            else:
                self._send_json(200, {"Items": [], "TotalRecordCount": 0}, send_body)
        elif path == "/Items":
            if os.environ.get("MOCK_ITEMS_FAIL") == "1":
                self._send(401, b"Unauthorized", "text/plain", send_body)
            elif "searchTerm" in qs:
                term = qs["searchTerm"][0]
                self._send_json(200, {"Items": search_catalog(term)}, send_body)
            elif "ids" in qs:
                req_id = qs["ids"][0].replace("-", "").lower()
                chosen = ITEMS_BY_ID.get(req_id, ITEM)
                self._send_json(200, {"Items": [chosen]}, send_body)
            else:
                self._send_json(200, {"Items": [ITEM]}, send_body)
        elif path == "/Users":
            self._send_json(200, MOCK_USERS, send_body)
        elif (m_ud := re.match(r"^/UserItems/([a-fA-F0-9-]{32,36})/UserData$", path)):
            if os.environ.get("MOCK_LEGACY_USERDATA") == "1":
                self._send(404, b"Not Found", "text/plain", send_body)
            else:
                uid = (qs.get("userId") or ["u1"])[0]
                self._send_json(200, _get_user_data(uid, m_ud.group(1)), send_body)
        elif (m_ui := re.match(r"^/Users/([^/]+)/Items/([a-fA-F0-9-]{32,36})$", path)):
            uid, iid = m_ui.group(1), m_ui.group(2).replace("-", "").lower()
            chosen = dict(ITEMS_BY_ID.get(iid, ITEM))
            chosen["UserData"] = _get_user_data(uid, iid)
            self._send_json(200, chosen, send_body)
        elif "/Attachments/" in path:
            self._send(200, b"\x00\x01\x00\x00DUMMYTTF" * 8, "application/x-truetype-font", send_body)
        elif path.endswith(".vtt"):
            vtt = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nSample HDR Subtitle\n"
            if os.environ.get("MOCK_VTT_BOM") == "1":
                vtt = b"\xef\xbb\xbf" + vtt
            self._send(200, vtt, "text/vtt", send_body)
        elif path.endswith(".srt"):
            srt = (
                "1\n00:00:00,500 --> 00:00:01,500\nEarly SRT Subtitle\n\n"
                "2\n00:00:03,000 --> 00:00:05,000\nSample SRT Subtitle\n"
            ).encode("utf-8")
            self._send(200, srt, "text/plain; charset=utf-8", send_body)
        elif path.endswith(".ass"):
            ass = (
                "[Script Info]\n"
                "ScriptType: v4.00+\n\n"
                "[V4+ Styles]\n"
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
                "Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,2,2,10,10,10,1\n\n"
                "[Events]\n"
                "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                "Dialogue: 0,0:00:00.50,0:00:01.50,Default,,0,0,0,,Early ASS Subtitle\n"
                "Dialogue: 0,0:00:03.00,0:00:05.00,Default,,0,0,0,,Sample ASS Subtitle\n"
            ).encode("utf-8")
            self._send(200, ass, "text/x-ssa", send_body)
        elif path.endswith("/subtitles.m3u8"):
            data = (
                "#EXTM3U\n"
                "#EXT-X-VERSION:3\n"
                "#EXT-X-TARGETDURATION:80\n"
                "#EXT-X-PLAYLIST-TYPE:VOD\n"
                "#EXTINF:80.000,\n"
                "subtitles.vtt?ApiKey=SECRET\n"
                "#EXT-X-ENDLIST\n"
            ).encode("utf-8")
            self._send(200, data, "application/vnd.apple.mpegurl", send_body)
        elif "/stream.mkv" in path:
            is_static = (qs.get("static") or [""])[0] == "true"
            if is_static and HDR_ID in path:
                self._send_ranged(ensure_sample_mkv(HDR_SAMPLE_PATH, "smpte2084"),
                                  "video/x-matroska", send_body)
            elif is_static and HLG_ID in path:
                self._send_ranged(ensure_sample_mkv(HLG_SAMPLE_PATH, "arib-std-b67"),
                                  "video/x-matroska", send_body)
            elif is_static and ITEM_ID in path:
                self._send_ranged(DIRECT_DATA, "video/x-matroska", send_body)
            else:
                self._send(200, b"MKVDATA" * 10, "video/x-matroska", send_body)
        elif path.endswith("/master.m3u8"):
            lines = ["#EXTM3U"]
            inf = "#EXT-X-STREAM-INF:BANDWIDTH=5192000"
            sub_mode = os.environ.get("MOCK_SUB_MODE", "")
            if "subtitleStreamIndex" in qs and sub_mode != "omit":
                dflt = "NO" if sub_mode == "default_no" else "YES"
                lines.append(
                    f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",'
                    f'DEFAULT={dflt},AUTOSELECT={dflt},URI="subtitles.m3u8?ApiKey=SECRET"'
                )
                inf += ',SUBTITLES="subs"'
            lines.append(inf)
            lines.append("main.m3u8?DeviceId=mac-relay&ApiKey=SECRET&PlaySessionId=x")
            self._send(200, ("\n".join(lines) + "\n").encode("utf-8"),
                       "application/vnd.apple.mpegurl", send_body)
        elif path.endswith("/main.m3u8"):
            n_segs = int(os.environ.get("MOCK_SEGMENTS", "40"))
            non_vod = os.environ.get("MOCK_NON_VOD") == "1"
            is_fmp4 = HDR_ID in path
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:7" if is_fmp4 else "#EXT-X-VERSION:3",
                f"#EXT-X-TARGETDURATION:{int(SEG_DUR)}",
                "#EXT-X-MEDIA-SEQUENCE:0",
                "#EXT-X-PLAYLIST-TYPE:VOD",
            ]
            if is_fmp4:
                lines.append('#EXT-X-MAP:URI="hls1/main/-1.mp4?ApiKey=SECRET"')
            ext = "mp4" if is_fmp4 else "ts"
            for i in range(n_segs):
                lines.append(f"#EXTINF:{SEG_DUR:.3f},")
                lines.append(f"hls1/main/{i}.{ext}?ApiKey=SECRET&x=1")
            if not non_vod:
                lines.append("#EXT-X-ENDLIST")
            self._send(200, ("\n".join(lines) + "\n").encode("utf-8"),
                       "application/vnd.apple.mpegurl", send_body)
        elif "/hls1/main/" in path:
            delay = float(os.environ.get("MOCK_SEGMENT_DELAY", "0"))
            if delay > 0:
                time.sleep(delay)
            fname = path.rsplit("/", 1)[-1]
            if fname == "-1.mp4":
                self._send(200, b"INITMP4", "video/mp4", send_body)
            else:
                m = re.match(r"^(\d+)\.(ts|mp4)$", fname)
                if m:
                    num = int(m.group(1))
                    ctype = "video/mp4" if m.group(2) == "mp4" else "video/mp2t"
                    body = b"TSDATA" + f"{num:05d}".encode("ascii") * 100
                    self._send(200, body, ctype, send_body)
                else:
                    self._send(404, b"", "text/plain", send_body)
        else:
            self._send(404, b"", "text/plain", send_body)

    def do_GET(self):
        self._handle_get(True)

    def do_HEAD(self):
        self._handle_get(False)

    def do_POST(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        qs = urllib.parse.parse_qs(parts.query)
        raw_len = int(self.headers.get("Content-Length") or 0)
        raw_body = self.rfile.read(raw_len) if raw_len > 0 else b""
        body_str = raw_body.decode("utf-8", errors="replace").strip()
        self._record("POST", f"BODY={body_str}" if body_str else "")
        payload = {}
        if body_str:
            try:
                payload = json.loads(body_str)
            except ValueError:
                payload = {}
        legacy_only = os.environ.get("MOCK_LEGACY_USERDATA") == "1"
        if (m := re.match(r"^/UserItems/([a-fA-F0-9-]{32,36})/UserData$", path)):
            if legacy_only:
                self._send(404, b"Not Found", "text/plain", True)
                return
            uid = (qs.get("userId") or ["u1"])[0]
            self._send_json(200, _update_user_data(uid, m.group(1), payload), True)
            return
        if (m := re.match(r"^/Users/([^/]+)/Items/([a-fA-F0-9-]{32,36})/UserData$", path)):
            self._send_json(200, _update_user_data(m.group(1), m.group(2), payload), True)
            return
        if (m := re.match(r"^/UserPlayedItems/([a-fA-F0-9-]{32,36})$", path)):
            if legacy_only:
                self._send(404, b"Not Found", "text/plain", True)
                return
            uid = (qs.get("userId") or ["u1"])[0]
            self._send_json(200, _mark_played(uid, m.group(1), True), True)
            return
        if (m := re.match(r"^/Users/([^/]+)/PlayedItems/([a-fA-F0-9-]{32,36})$", path)):
            self._send_json(200, _mark_played(m.group(1), m.group(2), True), True)
            return
        self._send(404, b"", "text/plain", True)

    def do_DELETE(self):
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        qs = urllib.parse.parse_qs(parts.query)
        self._record("DELETE")
        legacy_only = os.environ.get("MOCK_LEGACY_USERDATA") == "1"
        if (m := re.match(r"^/UserPlayedItems/([a-fA-F0-9-]{32,36})$", path)):
            if legacy_only:
                self._send(404, b"Not Found", "text/plain", True)
                return
            uid = (qs.get("userId") or ["u1"])[0]
            self._send_json(200, _mark_played(uid, m.group(1), False), True)
            return
        if (m := re.match(r"^/Users/([^/]+)/PlayedItems/([a-fA-F0-9-]{32,36})$", path)):
            self._send_json(200, _mark_played(m.group(1), m.group(2), False), True)
            return
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()


if __name__ == "__main__":
    server = ReusableThreadingHTTPServer(("127.0.0.1", 18096), MockJellyfinV2)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

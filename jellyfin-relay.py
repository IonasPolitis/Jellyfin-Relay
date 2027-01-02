#!/usr/bin/env python3
"""
jellyfin-relay - relay ONE Jellyfin video from your Tailnet to a TV that can't
run Tailscale: via VLC / the TV's web browser (URL mode), AirPlay, or Google Cast.

  jellyfin-relay                          full-screen TUI (paste URL or search)
  jellyfin-relay "URL" [options]          headless (no TUI)
  jellyfin-relay --vlc "URL"              open & play directly in VLC
  jellyfin-relay --mode cast "URL"        cast to a Chromecast / Google TV
  jellyfin-relay --cast-scan              scan LAN for Google Cast devices
  jellyfin-relay --mode airplay "URL"     stream via Safari or direct AirPlay
  jellyfin-relay --airplay-scan           scan LAN for AirPlay devices
  jellyfin-relay --airplay-pair TARGET    pair with an AirPlay 2 device (pyatv)
  jellyfin-relay --search "QUERY"         search your Jellyfin library
  jellyfin-relay --tracks "URL"           list audio / subtitle tracks
  jellyfin-relay --list-presets           show saved presets & server/API status
  jellyfin-relay --set-server URL         save your Jellyfin server URL
  jellyfin-relay --set-api-key KEY        save your Jellyfin API key
  jellyfin-relay --set-user NAME_OR_ID    save your Jellyfin user for watch sync
  jellyfin-relay --install | --uninstall  manage the installed command

Installed layout
  ~/.jellyfin-relay/jellyfin-relay.py     the program
  ~/.jellyfin-relay/presets.json          server URL, API key & saved presets
  ~/.local/bin/jellyfin-relay             launcher
"""
from __future__ import annotations

import argparse
import asyncio
import atexit
import base64
import collections
import concurrent.futures
import contextlib
import curses
import errno
import hmac
import html as html_lib
import http.client
import importlib.util
import io
import ipaddress
import json
import locale
import os
import plistlib
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

APP_NAME = "jellyfin-relay"
VERSION = "2.17.2"
APP_DIR = Path.home() / ".jellyfin-relay"
APP_FILE = APP_DIR / "jellyfin-relay.py"
PRESETS_FILE = APP_DIR / "presets.json"
LEGACY_CONFIG_FILE = APP_DIR / "config.json"
README_FILE = APP_DIR / "README.txt"
CACHE_DIR = APP_DIR / "cache"
LOGS_DIR = APP_DIR / "logs"
MAX_STREAM_LOGS = 20
BIN_DIR = Path.home() / ".local" / "bin"
LAUNCHER = BIN_DIR / APP_NAME
LAUNCHER_MARKER = "# jellyfin-relay launcher"

DEVICE_ID = "mac-relay"
KEEP = ("content-type", "content-length", "content-range", "accept-ranges")
CHUNK = 65536
UPSTREAM_TIMEOUT = 60
MIN_FREE_DISK_BYTES = 1_000_000_000
FILE_BLOCK = 256 * 1024
VIRTUAL_MKV_TOTAL = 64 * 1024 * 1024 * 1024
VIRTUAL_MKV_HEADROOM = 16 * 1024 * 1024 * 1024
MAX_RANGE_LOOKAHEAD = 8 * 1024 * 1024
MKV_HEADER_TAIL_BYTES = 64 * 1024
LIVE_MKV_PINNED_EXTRA = 2 * 1024 * 1024
LIVE_MKV_MAX_PINNED = 48 * 1024 * 1024
LIVE_MKV_ROLLING_BYTES = 16 * 1024 * 1024
URL_RE = re.compile(
    r"^(https?://.+?)/(?:Items|Videos|Playlists)/([a-fA-F0-9-]{32,36})\b", re.IGNORECASE
)
ITEM_ID_RE = re.compile(
    r"^(?:[a-fA-F0-9]{32}|[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12})$"
)

RESOLUTIONS = {"720p": (1280, 720), "1080p": (1920, 1080),
               "1440p": (2560, 1440), "4K": (3840, 2160)}
RESOLUTION_ALIASES = {
    "720": "720p", "720p": "720p", "hd": "720p",
    "1080": "1080p", "1080p": "1080p", "fhd": "1080p",
    "1440": "1440p", "1440p": "1440p", "2k": "1440p", "qhd": "1440p",
    "4k": "4K", "2160": "4K", "2160p": "4K", "uhd": "4K",
}
CODECS = {
    "direct": "Direct (no transcode)",
    "h264": "H.264",
    "hevc": "HEVC (H.265)",
}
CODEC_ALIASES = {
    "direct": "direct", "copy": "direct", "original": "direct",
    "passthrough": "direct", "none": "direct",
    "h264": "h264", "h.264": "h264", "avc": "h264", "x264": "h264",
    "hevc": "hevc", "h265": "hevc", "h.265": "hevc", "x265": "hevc",
}
AUDIO_CODECS = {
    "direct": "Direct (no transcode)",
    "aac": "AAC",
    "ac3": "Dolby Digital (AC-3)",
    "eac3": "Dolby Digital Plus (E-AC-3)",
    "opus": "Opus",
    "mp3": "MP3 (stereo)",
}
AUDIO_CODEC_SHORT = {
    "aac": "AAC",
    "ac3": "AC-3",
    "eac3": "E-AC-3",
    "opus": "Opus",
    "mp3": "MP3",
}
AUDIO_CODEC_ALIASES = {
    "direct": "direct", "copy": "direct", "original": "direct",
    "passthrough": "direct", "none": "direct",
    "aac": "aac", "mp4a": "aac",
    "ac3": "ac3", "ac-3": "ac3", "dolby": "ac3", "dd": "ac3", "dolbydigital": "ac3",
    "eac3": "eac3", "e-ac3": "eac3", "e-ac-3": "eac3", "ec3": "eac3", "ec-3": "eac3",
    "dd+": "eac3", "ddp": "eac3", "dolbydigitalplus": "eac3",
    "opus": "opus",
    "mp3": "mp3", "mpeg": "mp3", "lame": "mp3",
}
AUDIO_CHANNELS = {
    "2.0": "2.0 Stereo",
    "2.1": "2.1 Stereo + Sub",
    "2.2": "2.2 Stereo + Dual Sub (2.1 LFE)",
    "5.1": "5.1 Surround",
    "5.2": "5.2 Surround + Dual Sub (5.1 LFE)",
    "7.1": "7.1 Surround",
    "7.2": "7.2 Surround + Dual Sub (7.1 LFE)",
}
AUDIO_CHANNEL_ALIASES = {
    "2": "2.0", "2.0": "2.0", "stereo": "2.0",
    "2.1": "2.1", "3": "2.1",
    "2.2": "2.2",
    "5.1": "5.1", "6": "5.1", "surround": "5.1",
    "5.2": "5.2",
    "7.1": "7.1", "8": "7.1",
    "7.2": "7.2",
}
AUDIO_CHANNEL_COUNTS = {
    "2.0": 2,
    "2.1": 3,
    "2.2": 3,   # Standard codecs encode 1 LFE track; dual-sub AVRs split .1
    "5.1": 6,
    "5.2": 6,
    "7.1": 8,
    "7.2": 8,
}
# Empirically verified against FFmpeg encoders:
# - aac supports 2, 3 (2.1), 6 (5.1), 8 (7.1)
# - ac3 / eac3 support 2, 3 (2.1), 6 (5.1) — FFmpeg eac3/ac3 cap at 5.1
# - libopus supports 2, 6 (5.1), 8 (7.1) — Vorbis mapping family 1 has no 2.1
# - libmp3lame supports 2 (stereo) only
AUDIO_CODEC_SUPPORTED_CHANNELS = {
    "aac": (2, 3, 6, 8),
    "ac3": (2, 3, 6),
    "eac3": (2, 3, 6),
    "opus": (2, 6, 8),
    "mp3": (2,),
}
AUDIO_CODEC_MAX_BITRATE = {
    "aac": 1_536_000,
    "ac3": 640_000,
    "eac3": 1_536_000,
    "opus": 1_536_000,
    "mp3": 320_000,
}
FFMPEG_AUDIO_ENCODERS = {
    "aac": "aac",
    "ac3": "ac3",
    "eac3": "eac3",
    "opus": "libopus",
    "mp3": "libmp3lame",
}
DEFAULT_CAST_PREBUFFER_SECS = 20
CAST_PREBUFFER_CHOICES = [0, 10, 20, 30, 60]
PROGRESS_SYNC_INTERVAL_SECS = 30.0
EXACT_POSITION_SOURCES = frozenset({"cast", "airplay", "vlc", "browser"})
MIN_SYNC_RESUME_SECS = 30.0
WATCHED_THRESHOLD_PCT = 0.90
DYNAMIC_RANGES = {
    "sdr": "SDR (tonemap HDR → SDR)",
    "hdr": "HDR (preserve HDR)",
}
DYNAMIC_RANGE_ALIASES = {
    "hdr": "hdr", "hdr10": "hdr", "preserve": "hdr", "high": "hdr",
    "sdr": "sdr", "standard": "sdr", "tonemap": "sdr",
}
# Local Mac 10-bit HEVC HDR transcoding (Case 4B) is disabled for now: pulling full
# high-bitrate 4K HDR remuxes over Tailscale before encoding is too slow for live playback.
ALLOW_LOCAL_HDR_TRANSCODE = False
# On-device FFmpeg MKV subtitle remuxing preserves font attachments, subtitle track title,
# and language on transcoded MKVs (paired with growing-MKV Range 206 so VLC uses libmkv).
ALLOW_LOCAL_SUB_MKV_REMUX = True
DIRECT_HLS_VIDEO_CODECS = "h264,hevc"
DIRECT_MKV_VIDEO_CODECS = "h264,hevc,av1,vp9,mpeg4,mpeg2video,vc1"
DIRECT_HLS_AUDIO_CODECS = "aac,ac3,eac3,opus,alac,mp3"
DIRECT_CAST_HLS_AUDIO_CODECS = "aac,ac3,eac3"
DIRECT_AIRPLAY_HLS_AUDIO_CODECS = "aac,ac3,eac3,alac"
DIRECT_MKV_AUDIO_CODECS = "aac,mp3,ac3,eac3,flac,opus,dts,truehd"
HDR_RANGE_TYPES_HEVC = (
    "SDR,HDR10,HDR10Plus,HLG,DOVI,DOVIWithHDR10,DOVIWithHDR10Plus,"
    "DOVIWithHLG,DOVIWithSDR,DOVIWithEL,DOVIWithELHDR10Plus"
)
HDR_RANGE_TYPES_VP9 = "SDR,HDR10,HDR10Plus,HLG"
TEXT_SUBTITLE_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "vtt", "mov_text", "text", "ttml", "smi"}
STYLED_SUBTITLE_CODECS = {"ass", "ssa"}
SUBTITLE_MODES = {
    "auto": "Auto (soft; burn in ASS/SSA & image subs when transcoding)",
    "soft": "Always soft (separate track, never burned in)",
    "burn": "Burn in whenever video is transcoded",
}
SUBTITLE_MODE_ALIASES = {
    "auto": "auto", "smart": "auto",
    "soft": "soft", "separate": "soft", "embed": "soft",
    "burn": "burn", "burnin": "burn", "burn-in": "burn", "encode": "burn", "hard": "burn",
}
FMP4_AUDIO_CODECS = {
    "aac": "mp4a.40.2",
    "ac3": "ac-3",
    "eac3": "ec-3",
    "opus": "Opus",
    "alac": "alac",
    "flac": "fLaC",
    "mp3": "mp4a.40.34",
}

VIDEO_BITRATES_MBPS = [1.5, 3, 5, 8, 10, 15, 20, 30, 40]
AUDIO_BITRATES_KBPS = [128, 192, 256, 320, 384, 448, 512, 640, 768]
BUFFER_MODES = {
    "disk": "Disk buffer (download ahead)",
    "live": "Live proxy (no disk cache)",
}
BUFFER_MODE_ALIASES = {
    "disk": "disk", "buffer": "disk", "buffered": "disk", "on": "disk",
    "live": "live", "proxy": "live", "off": "live", "none": "live",
}
BUFFER_AHEAD_MINS = [0, 5, 15, 30, 60]
DOWNLOAD_LIMITS_MBPS = [0, 5, 10, 15, 25, 50]
MODES = {
    "url": "Proxy via URL (VLC / TV web browser)",
    "vlc": "VLC (open & play directly in VLC)",
    "airplay": "AirPlay (Terminal direct or Safari → TV)",
    "cast": "Google Cast (Chromecast / Google TV)",
}
SPARK_CHARS = "·▁▂▃▄▅▆▇█"

DEFAULT_PRESETS = {
    "server_url": "",
    "api_key": "",
    "default": "Default - 4K H.264 5 Mbps",
    "presets": [
        {"name": "Default - 4K H.264 5 Mbps", "resolution": "4K", "video_codec": "h264",
         "video_bitrate_mbps": 5, "audio_codec": "aac", "audio_bitrate_kbps": 192, "port": 8080},
        {"name": "Direct - Original Video & Audio", "video_codec": "direct",
         "audio_codec": "direct"},
        {"name": "1080p - 8 Mbps", "resolution": "1080p", "video_codec": "h264",
         "video_bitrate_mbps": 8, "audio_codec": "aac", "audio_bitrate_kbps": 192},
        {"name": "720p - Low bandwidth 3 Mbps", "resolution": "720p", "video_codec": "h264",
         "video_bitrate_mbps": 3, "audio_codec": "aac", "audio_bitrate_kbps": 128},
        {"name": "4K HEVC - 10 Mbps", "resolution": "4K", "video_codec": "hevc",
         "video_bitrate_mbps": 10, "audio_codec": "aac", "audio_bitrate_kbps": 256},
    ],
}

README_TEXT = """jellyfin-relay
==============
Relay one Jellyfin video from your Tailnet to a TV (VLC, TV web browser, AirPlay or Google Cast).

  jellyfin-relay                         full-screen TUI (paste Stream URL or search library)
  jellyfin-relay "JELLYFIN_STREAM_URL"   headless; add --vlc or --mode vlc|airplay|cast,
                                         --cast-device, --cast-prebuffer SECS, --preset NAME,
                                         --codec direct, --allow-lid-close (MacBook lid awake),
                                         --resume, --start-at MM:SS, --user NAME, --no-sync-progress,
                                         --audio-codec direct|aac|ac3|eac3|opus|mp3,
                                         --audio-channels 2.0|2.1|2.2|5.1|5.2|7.1|7.2,
                                         --dynamic-range sdr|hdr, --resolution 1080p,
                                         --buffer disk|live, --no-buffer,
                                         --buffer-ahead MINS, --download-limit MBPS,
                                         --audio-track N, --subtitle-track N ...
  jellyfin-relay --cast-scan             scan your LAN for Google Cast devices
  jellyfin-relay --search "QUERY"        search your Jellyfin library from the terminal
  jellyfin-relay --set-server URL        save your Jellyfin server URL to presets.json
  jellyfin-relay --set-api-key KEY       save your Jellyfin API key to presets.json
  jellyfin-relay --set-user NAME_OR_ID   save your Jellyfin user for progress/watched sync
  jellyfin-relay --tracks "URL"          list the file's audio / subtitle tracks
  jellyfin-relay --list-presets          show presets, server URL & API key status
  jellyfin-relay --uninstall             remove the command (or "Uninstall..." in the TUI)

Files in this directory
  jellyfin-relay.py   the program
  presets.json        your Jellyfin server URL ("server_url"), API key ("api_key") and presets
  cache/              temporary session buffer (auto-deleted when streaming stops)

presets.json format
  {
    "server_url": "https://jellyfin.example.com",
    "api_key": "YOUR_JELLYFIN_API_KEY",
    "default": "1080p - 8 Mbps",           <- preset applied at startup (or null)
    "presets": [
      {"name": "1080p - 8 Mbps", "resolution": "1080p", "video_codec": "h264",
       "video_bitrate_mbps": 8, "dynamic_range": "sdr",
       "audio_codec": "aac", "audio_bitrate_kbps": 192, "port": 8080,
       "buffer": "disk", "buffer_ahead_mins": 0, "download_limit_mbps": 0},
      {"name": "Direct - Original Video & Audio", "video_codec": "direct",
       "dynamic_range": "sdr", "audio_codec": "direct"}
    ]
  }
  video_codec: direct | h264 | hevc            audio_codec: direct | aac | ac3 | eac3 | opus | mp3
  audio_channels: 2.0 | 2.1 | 2.2 | 5.1 | 5.2 | 7.1 | 7.2
  dynamic_range: sdr | hdr (default: sdr; hdr requires video_codec: direct)
  resolution: 720p | 1080p | 1440p | 4K        video_bitrate_mbps: 0.5-120
  audio_bitrate_kbps: 64-1536 (auto-capped per codec, e.g. MP3 320, AC-3 640)
  buffer: disk | live (default: disk)          buffer_ahead_mins: 0 (full) or 1-600
  cast_prebuffer_secs: 0 (immediate) or 1-300 (default: 20)
  download_limit_mbps: 0 (unlimited) or 0.5-500
  allow_lid_close: true | false (optional, MacBook only; default: false)
  sync_progress: true | false (optional, sync timestamps & watched state; default: true)
  subtitle_mode: auto | soft | burn (optional; default: auto)
  vlc_fullscreen: true | false (optional, VLC auto-fullscreen & hide on exit; default: true)
  port (optional): 1024-65535
"""


# ==========================================================================
# Small helpers
# ==========================================================================
def fmt_mbps(bps: int) -> str:
    return f"{bps / 1_000_000:g} Mbps"


def fmt_kbps(bps: int) -> str:
    return f"{bps // 1000} kbps"


def fmt_buffer_ahead(mins: int) -> str:
    return "Full video" if mins <= 0 else f"{mins} min"


def fmt_cast_prebuffer(secs: int) -> str:
    return "Immediate (no delay)" if secs <= 0 else f"{secs}s (buffer before casting)"


def fmt_download_limit(bps: int) -> str:
    return "Unlimited" if bps <= 0 else fmt_mbps(bps)


def fmt_rate(bps: int) -> str:
    if bps <= 0:
        return "0.00 Mbps"
    if bps < 1_000_000:
        return f"{bps / 1000:.0f} kbps"
    return f"{bps / 1_000_000:.2f} Mbps"


def fmt_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def fmt_duration(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def fmt_runtime_ticks(ticks) -> str:
    if not isinstance(ticks, (int, float)) or ticks <= 0:
        return ""
    total_mins = int(round(ticks / 600_000_000))
    if total_mins <= 0:
        secs = max(1, int(round(ticks / 10_000_000)))
        return f"{secs}s"
    h, m = divmod(total_mins, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m"


def mask_api_key(key: str) -> str:
    k = key.strip()
    if not k:
        return ""
    if len(k) <= 4:
        return "•" * len(k)
    return f"••••••••{k[-4:]}"


def auth_headers(api_key: str) -> dict:
    return {"Authorization": f'MediaBrowser Token="{api_key}"'} if api_key else {}


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return default, None
    except (OSError, ValueError) as e:
        return default, f"couldn't read {path.name}: {e}"


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ==========================================================================
# Settings, parsers, presets & saved server / API key
# ==========================================================================
def parse_jellyfin_url(url: str):
    """Return (base_url, item_id) from a Jellyfin stream, item, or Web UI URL, or None."""
    clean = url.strip().strip("'\"")
    m = URL_RE.search(clean)
    if m:
        base_url, raw_id = m.groups()
        norm_id = raw_id.replace("-", "")
        if len(norm_id) == 32:
            return base_url.rstrip("/"), norm_id
    try:
        parts = urllib.parse.urlsplit(clean)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    query_blobs = [parts.query]
    if "?" in parts.fragment:
        query_blobs.append(parts.fragment.split("?", 1)[1])
    elif "=" in parts.fragment:
        query_blobs.append(parts.fragment.lstrip("#!/"))
    found_id = ""
    for blob in query_blobs:
        if not blob:
            continue
        qs = urllib.parse.parse_qs(blob)
        for k, vals in qs.items():
            if k.lower() in ("id", "itemid") and vals:
                cand = vals[0].strip()
                if ITEM_ID_RE.match(cand):
                    found_id = cand.replace("-", "")
                    break
        if found_id:
            break
    if not found_id:
        return None
    base_path = re.sub(r"/web(?:/.*)?$", "", parts.path, flags=re.IGNORECASE).rstrip("/")
    return f"{parts.scheme.lower()}://{parts.netloc}{base_path}", found_id


def parse_server_url(text: str) -> str:
    val = str(text).strip().strip("'\"")
    if not val:
        return ""
    if any(ch.isspace() for ch in val):
        raise ValueError("server URL cannot contain spaces")
    if "://" not in val:
        host_part = val.split("/", 1)[0].lower()
        is_local_or_ip = (
            host_part.startswith(("localhost", "127.", "10.", "192.168.", "100.", "172.", "["))
            or ":" in host_part
        )
        val = ("http://" if is_local_or_ip else "https://") + val
    parsed_item = parse_jellyfin_url(val)
    if parsed_item:
        return parsed_item[0]
    parts = urllib.parse.urlsplit(val)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        raise ValueError("enter a valid server URL, e.g. https://jellyfin.example.com")
    path = re.sub(r"/web(?:/.*)?$", "", parts.path, flags=re.IGNORECASE).rstrip("/")
    return f"{parts.scheme.lower()}://{parts.netloc}{path}"


def parse_resolution(text) -> str:
    key = RESOLUTION_ALIASES.get(str(text).strip().lower())
    if not key:
        raise ValueError("choose 720p, 1080p, 1440p or 4K")
    return key


def parse_codec(text) -> str:
    key = CODEC_ALIASES.get(str(text).strip().lower())
    if not key:
        raise ValueError("choose direct, h264 or hevc")
    return key


def parse_audio_codec(text) -> str:
    key = AUDIO_CODEC_ALIASES.get(str(text).strip().lower())
    if not key:
        raise ValueError("choose direct, aac, ac3, eac3, opus or mp3")
    return key


def parse_audio_channels(text) -> str:
    key = AUDIO_CHANNEL_ALIASES.get(str(text).strip().lower())
    if not key:
        raise ValueError("choose 2.0, 2.1, 2.2, 5.1, 5.2, 7.1 or 7.2")
    return key


def parse_cast_prebuffer(text) -> int:
    raw = str(text).strip().lower()
    if raw in ("", "0", "off", "none", "immediate"):
        return 0
    raw = re.sub(r"\s*(?:seconds?|secs?|s)$", "", raw)
    try:
        secs = int(raw)
    except ValueError:
        raise ValueError("cast pre-buffer must be 0 (immediate) or 1-300 seconds") from None
    if not 0 <= secs <= 300:
        raise ValueError("cast pre-buffer must be 0 (immediate) or 1-300 seconds")
    return secs


def resolve_audio_channels(audio_codec: str, audio_channels: str) -> tuple[int, Optional[str]]:
    if audio_codec == "direct":
        return 6, None
    req_ch = AUDIO_CHANNEL_COUNTS.get(audio_channels, 2)
    supported = AUDIO_CODEC_SUPPORTED_CHANNELS.get(audio_codec, (2,))
    if req_ch in supported:
        return req_ch, None
    if audio_codec == "mp3":
        return 2, "MP3 is stereo-only → 2.0"
    if audio_codec == "opus" and req_ch == 3:
        return 6, "Opus has no 2.1 → 5.1 to keep LFE"
    clamped = max(c for c in supported if c <= req_ch)
    clamped_name = {2: "2.0", 3: "2.1", 6: "5.1", 8: "7.1"}.get(clamped, f"{clamped}ch")
    short = AUDIO_CODEC_SHORT.get(audio_codec, audio_codec.upper())
    return clamped, f"{short} max is {clamped_name}"


def effective_audio_bitrate(audio_codec: str, audio_bitrate: int) -> int:
    return min(audio_bitrate, AUDIO_CODEC_MAX_BITRATE.get(audio_codec, audio_bitrate))


def classify_cast_model(model: str) -> str:
    m = (model or "").strip().lower()
    if not m:
        return "modern"
    if m == "chromecast" or re.match(r"^chromecast\s*(?:gen\s*)?[123]$", m):
        return "legacy_1080p_h264"
    if "chromecast hd" in m or ("hd" in m and "4k" not in m and "ultra" not in m):
        return "hd_1080p"
    return "modern"


def mode_constraints(mode: str, cast_device: Optional["CastDevice"] = None) -> dict:
    if mode == "cast":
        tier = classify_cast_model(cast_device.model if cast_device else "")
        return {
            "video_codecs": ["h264"] if tier == "legacy_1080p_h264" else ["direct", "h264", "hevc"],
            "resolutions": (["720p", "1080p"] if tier in ("legacy_1080p_h264", "hd_1080p")
                            else ["720p", "1080p", "1440p", "4K"]),
            "audio_codecs": ["direct", "aac", "ac3", "eac3"],
            "audio_channels": ["2.0", "5.1", "5.2"],
            "allow_hdr": tier != "legacy_1080p_h264",
            "direct_hls_vcodecs": "h264" if tier == "legacy_1080p_h264" else DIRECT_HLS_VIDEO_CODECS,
            "direct_hls_acodecs": DIRECT_CAST_HLS_AUDIO_CODECS,
            "container": "MP4 / HLS",
            "subtitle_note": "MP4/HLS only (no MKV); soft WebVTT supported, ASS/bitmap burn-in recommended",
            "label": ("Google Cast (legacy 1080p)" if tier == "legacy_1080p_h264"
                      else ("Google Cast (1080p HD)" if tier == "hd_1080p" else "Google Cast")),
        }
    if mode == "airplay":
        return {
            "video_codecs": ["direct", "h264", "hevc"],
            "resolutions": ["720p", "1080p", "1440p", "4K"],
            "audio_codecs": ["direct", "aac", "ac3", "eac3"],
            "audio_channels": ["2.0", "5.1", "5.2"],
            "allow_hdr": True,
            "direct_hls_vcodecs": DIRECT_HLS_VIDEO_CODECS,
            "direct_hls_acodecs": DIRECT_AIRPLAY_HLS_AUDIO_CODECS,
            "container": "MP4 / HLS",
            "subtitle_note": "MP4/HLS only (no MKV); soft WebVTT supported, ASS/bitmap burn-in recommended",
            "label": "AirPlay",
        }
    return {
        "video_codecs": list(CODECS),
        "resolutions": list(RESOLUTIONS),
        "audio_codecs": list(AUDIO_CODECS),
        "audio_channels": list(AUDIO_CHANNELS),
        "allow_hdr": True,
        "direct_hls_vcodecs": DIRECT_HLS_VIDEO_CODECS,
        "direct_hls_acodecs": DIRECT_HLS_AUDIO_CODECS,
        "container": "MKV",
        "subtitle_note": "Full Matroska (MKV): all codecs, soft ASS+fonts, SRT, bitmap PGS/VobSub & burn-in",
        "label": "VLC" if mode == "vlc" else "URL",
    }


def sanitize_settings_for_mode(s: "StreamSettings", mode: str,
                               cast_device: Optional["CastDevice"] = None) -> list[str]:
    c = mode_constraints(mode, cast_device)
    label = c["label"]
    notes: list[str] = []
    if s.video_codec not in c["video_codecs"]:
        old = s.video_codec
        s.video_codec = "h264"
        if not ALLOW_LOCAL_HDR_TRANSCODE:
            s.dynamic_range = "sdr"
        notes.append(f"{label} does not support {CODECS.get(old, old)} — switched video codec to H.264")
    if s.resolution not in c["resolutions"]:
        old = s.resolution
        s.resolution = "1080p"
        notes.append(f"{label} max resolution is 1080p — lowered resolution {old} → 1080p")
    if not c["allow_hdr"] and s.dynamic_range == "hdr":
        s.dynamic_range = "sdr"
        notes.append(f"{label} does not support HDR — switched dynamic range to SDR")
    if s.audio_codec not in c["audio_codecs"]:
        old = s.audio_codec
        s.audio_codec = "aac"
        notes.append(f"{label} HLS does not support {AUDIO_CODEC_SHORT.get(old, old)} — "
                     "switched audio codec to AAC")
    if s.audio_channels not in c["audio_channels"]:
        old = s.audio_channels
        remap = {"7.1": "5.1", "7.2": "5.2", "2.1": "2.0", "2.2": "2.0"}
        s.audio_channels = remap.get(old, "2.0")
        notes.append(f"{label} HLS supports 2.0/5.1/5.2 — switched audio channels {old} → {s.audio_channels}")
    return notes


def parse_timestamp(text: str) -> float:
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("enter a timestamp like 42, 12:30, or 1:05:10")
    parts = raw.split(":")
    if len(parts) > 3 or any(not p.strip() for p in parts):
        raise ValueError("use SS, MM:SS, or HH:MM:SS")
    try:
        nums = [float(p.strip()) for p in parts]
    except ValueError:
        raise ValueError("use SS, MM:SS, or HH:MM:SS") from None
    if any(n < 0 for n in nums):
        raise ValueError("timestamp cannot be negative")
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        if nums[1] >= 60:
            raise ValueError("seconds must be < 60 in MM:SS")
        return nums[0] * 60.0 + nums[1]
    if nums[1] >= 60 or nums[2] >= 60:
        raise ValueError("minutes and seconds must be < 60 in HH:MM:SS")
    return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]


def parse_dynamic_range(text) -> str:
    key = DYNAMIC_RANGE_ALIASES.get(str(text).strip().lower())
    if not key:
        raise ValueError("choose hdr or sdr")
    return key


def parse_buffer_mode(text) -> str:
    key = BUFFER_MODE_ALIASES.get(str(text).strip().lower())
    if not key:
        raise ValueError("choose disk or live")
    return key


def parse_subtitle_mode(text) -> str:
    key = SUBTITLE_MODE_ALIASES.get(str(text).strip().lower())
    if not key:
        raise ValueError("choose auto, soft or burn")
    return key


def parse_buffer_ahead(text) -> int:
    raw = str(text).strip().lower()
    if raw in ("", "0", "full", "all", "unlimited"):
        return 0
    raw = re.sub(r"\s*(?:mins?|m)$", "", raw)
    try:
        mins = int(raw)
    except ValueError:
        raise ValueError("buffer ahead must be 0 (full video) or 1-600 minutes") from None
    if mins == 0:
        return 0
    if not 1 <= mins <= 600:
        raise ValueError("buffer ahead must be 0 (full video) or 1-600 minutes")
    return mins


def parse_download_limit(text) -> int:
    raw = str(text).strip().lower()
    if raw in ("", "0", "unlimited", "none", "off"):
        return 0
    raw = re.sub(r"\s*mbps$", "", raw)
    try:
        mbps = float(raw)
    except ValueError:
        raise ValueError("download limit must be 0 (unlimited) or 0.5-500 Mbps") from None
    if mbps == 0:
        return 0
    if not 0.5 <= mbps <= 500:
        raise ValueError("download limit must be 0 (unlimited) or 0.5-500 Mbps")
    return int(round(mbps * 1_000_000))


def parse_video_bitrate(text) -> int:
    try:
        mbps = float(re.sub(r"\s*mbps$", "", str(text).strip().lower()))
    except ValueError:
        raise ValueError("enter Mbps as a number, e.g. 5 or 8.5") from None
    if not 0.5 <= mbps <= 120:
        raise ValueError("video bitrate must be between 0.5 and 120 Mbps")
    return int(round(mbps * 1_000_000))


def parse_audio_bitrate(text) -> int:
    try:
        kbps = int(float(re.sub(r"\s*kbps$", "", str(text).strip().lower())))
    except ValueError:
        raise ValueError("enter kbps as a number, e.g. 192") from None
    if not 64 <= kbps <= 1536:
        raise ValueError("audio bitrate must be between 64 and 1536 kbps")
    return kbps * 1000


def parse_port(text) -> int:
    try:
        port = int(str(text).strip())
    except ValueError:
        raise ValueError("enter a port number, e.g. 8080") from None
    if not 1024 <= port <= 65535:
        raise ValueError("port must be between 1024 and 65535")
    return port


def parse_api_key(text: str) -> str:
    val = str(text).strip().strip("'\"")
    if val and (any(ch.isspace() for ch in val) or "://" in val):
        raise ValueError("paste only the API key token (no spaces or full URL)")
    return val


def _validator(parser):
    def check(text):
        try:
            parser(text)
            return None
        except ValueError as e:
            return str(e)
    return check


def _argtype(parser):
    def convert(text):
        try:
            return parser(text)
        except ValueError as e:
            raise argparse.ArgumentTypeError(str(e))
    convert.__name__ = parser.__name__
    return convert


@dataclass
class StreamSettings:
    resolution: str = "4K"
    video_codec: str = "h264"              # direct | h264 | hevc
    video_bitrate: int = 5_000_000         # bps
    dynamic_range: str = "sdr"             # sdr | hdr
    audio_codec: str = "aac"               # direct | aac | ac3 | eac3 | opus | mp3
    audio_channels: str = "2.0"            # 2.0 | 2.1 | 2.2 | 5.1 | 5.2 | 7.1 | 7.2
    audio_bitrate: int = 192_000           # bps
    port: int = 8080
    buffer_mode: str = "disk"              # disk | live
    buffer_ahead_mins: int = 0             # 0 = full video
    cast_prebuffer_secs: int = DEFAULT_CAST_PREBUFFER_SECS
    download_limit_bps: int = 0            # 0 = unlimited
    allow_lid_close: bool = False          # MacBook only: pmset disablesleep while streaming
    sync_progress: bool = True             # sync playback position & watched state to Jellyfin
    subtitle_mode: str = "auto"            # auto | soft | burn
    vlc_fullscreen: bool = True            # Direct VLC: launch fullscreen & hide/pause on exit
    audio_index: Optional[int] = None      # None = Jellyfin's default audio track
    subtitle_index: Optional[int] = None   # None = no subtitles

    def video_summary(self) -> str:
        if self.video_codec == "direct":
            return f"Direct (original video, {self.dynamic_range.upper()})"
        eff_dr = self.dynamic_range.upper() if ALLOW_LOCAL_HDR_TRANSCODE else "SDR"
        w, h = RESOLUTIONS[self.resolution]
        return (f"{CODECS[self.video_codec]} ({eff_dr}), up to {self.resolution} ({w}x{h}) "
                f"at {fmt_mbps(self.video_bitrate)}")

    def audio_summary(self) -> str:
        if self.audio_codec == "direct":
            return "Direct (original audio, no transcode)"
        eff_ch, ch_note = resolve_audio_channels(self.audio_codec, self.audio_channels)
        eff_ab = effective_audio_bitrate(self.audio_codec, self.audio_bitrate)
        short = AUDIO_CODEC_SHORT.get(self.audio_codec, self.audio_codec.upper())
        layout = "2.0 stereo" if self.audio_channels == "2.0" else self.audio_channels
        notes = []
        if ch_note:
            notes.append(ch_note)
        if eff_ab < self.audio_bitrate:
            notes.append(f"capped from {fmt_kbps(self.audio_bitrate)}")
        if self.audio_channels.endswith(".2") and eff_ch >= 3:
            notes.append("dual-sub AVR splits .1")
        suffix = f" ({'; '.join(notes)})" if notes else ""
        return f"{fmt_kbps(eff_ab)} {short} {layout}{suffix}"

    def buffer_summary(self) -> str:
        if self.buffer_mode != "disk":
            return "Live proxy (no disk cache)"
        return (f"Disk buffer · ahead {fmt_buffer_ahead(self.buffer_ahead_mins)} · "
                f"cap {fmt_download_limit(self.download_limit_bps)}")

    def summary(self) -> str:
        return f"Video: {self.video_summary()} · Audio: {self.audio_summary()}"


@dataclass
class Preset:
    name: str
    resolution: str = "4K"
    video_codec: str = "h264"
    video_bitrate: int = 5_000_000
    dynamic_range: str = "sdr"
    audio_codec: str = "aac"
    audio_channels: str = "2.0"
    audio_bitrate: int = 192_000
    port: Optional[int] = None
    buffer_mode: str = "disk"
    buffer_ahead_mins: int = 0
    download_limit_bps: int = 0
    cast_prebuffer_secs: Optional[int] = None
    allow_lid_close: bool = False
    sync_progress: Optional[bool] = None
    subtitle_mode: str = "auto"
    vlc_fullscreen: Optional[bool] = None

    @classmethod
    def from_dict(cls, d) -> "Preset":
        if not isinstance(d, dict):
            raise ValueError("each preset must be a JSON object")
        name = str(d.get("name", "")).strip()
        if not name:
            raise ValueError('missing "name"')
        try:
            vcodec = parse_codec(d.get("video_codec", "h264"))
            acodec = parse_audio_codec(d.get("audio_codec", "aac"))
            raw_ac = d.get("audio_channels")
            achannels = parse_audio_channels(raw_ac) if raw_ac not in (None, "") else "2.0"
            raw_res = d.get("resolution")
            res = parse_resolution(raw_res) if raw_res not in (None, "") else "4K"
            raw_vb = d.get("video_bitrate_mbps")
            vbit = parse_video_bitrate(raw_vb) if raw_vb not in (None, "") else 5_000_000
            raw_dr = d.get("dynamic_range")
            drange = parse_dynamic_range(raw_dr) if raw_dr not in (None, "") else "sdr"
            raw_ab = d.get("audio_bitrate_kbps")
            abit = parse_audio_bitrate(raw_ab) if raw_ab not in (None, "") else 192_000
            port = parse_port(d["port"]) if d.get("port") not in (None, "") else None
            raw_buf = d.get("buffer")
            bmode = parse_buffer_mode(raw_buf) if raw_buf not in (None, "") else "disk"
            raw_ba = d.get("buffer_ahead_mins")
            bahead = parse_buffer_ahead(raw_ba) if raw_ba not in (None, "") else 0
            raw_dl = d.get("download_limit_mbps")
            dlim = parse_download_limit(raw_dl) if raw_dl not in (None, "") else 0
            raw_cp = d.get("cast_prebuffer_secs")
            cpb = parse_cast_prebuffer(raw_cp) if raw_cp not in (None, "") else None
            lid_awake = bool(d.get("allow_lid_close", False))
            raw_sync = d.get("sync_progress")
            sync_p = bool(raw_sync) if raw_sync is not None else None
            raw_sm = d.get("subtitle_mode")
            sub_mode = parse_subtitle_mode(raw_sm) if raw_sm not in (None, "") else "auto"
            raw_vf = d.get("vlc_fullscreen")
            vlc_fs = bool(raw_vf) if raw_vf is not None else None
            return cls(name=name, resolution=res, video_codec=vcodec, video_bitrate=vbit,
                       dynamic_range=drange, audio_codec=acodec, audio_channels=achannels,
                       audio_bitrate=abit, port=port, buffer_mode=bmode,
                       buffer_ahead_mins=bahead, download_limit_bps=dlim,
                       cast_prebuffer_secs=cpb, allow_lid_close=lid_awake,
                       sync_progress=sync_p, subtitle_mode=sub_mode,
                       vlc_fullscreen=vlc_fs)
        except ValueError as e:
            raise ValueError(f'"{name}": {e}') from None

    @classmethod
    def from_settings(cls, name: str, s: StreamSettings) -> "Preset":
        return cls(name=name, resolution=s.resolution, video_codec=s.video_codec,
                   video_bitrate=s.video_bitrate, dynamic_range=s.dynamic_range,
                   audio_codec=s.audio_codec, audio_channels=s.audio_channels,
                   audio_bitrate=s.audio_bitrate, port=s.port,
                   buffer_mode=s.buffer_mode, buffer_ahead_mins=s.buffer_ahead_mins,
                   download_limit_bps=s.download_limit_bps,
                   cast_prebuffer_secs=(s.cast_prebuffer_secs
                                        if s.cast_prebuffer_secs != DEFAULT_CAST_PREBUFFER_SECS
                                        else None),
                   allow_lid_close=s.allow_lid_close,
                   sync_progress=(False if not s.sync_progress else None),
                   subtitle_mode=s.subtitle_mode,
                   vlc_fullscreen=(False if not s.vlc_fullscreen else None))

    def to_dict(self) -> dict:
        d: dict = {"name": self.name, "video_codec": self.video_codec}
        if self.video_codec != "direct":
            mbps = self.video_bitrate / 1_000_000
            d["resolution"] = self.resolution
            d["video_bitrate_mbps"] = int(mbps) if mbps.is_integer() else mbps
        d["dynamic_range"] = self.dynamic_range
        d["audio_codec"] = self.audio_codec
        if self.audio_codec != "direct":
            d["audio_channels"] = self.audio_channels
            d["audio_bitrate_kbps"] = self.audio_bitrate // 1000
        if self.port is not None:
            d["port"] = self.port
        d["buffer"] = self.buffer_mode
        d["buffer_ahead_mins"] = self.buffer_ahead_mins
        dl_mbps = self.download_limit_bps / 1_000_000
        d["download_limit_mbps"] = int(dl_mbps) if dl_mbps.is_integer() else dl_mbps
        if self.cast_prebuffer_secs is not None:
            d["cast_prebuffer_secs"] = self.cast_prebuffer_secs
        if self.allow_lid_close:
            d["allow_lid_close"] = True
        if self.sync_progress is not None:
            d["sync_progress"] = self.sync_progress
        if self.subtitle_mode != "auto":
            d["subtitle_mode"] = self.subtitle_mode
        if self.vlc_fullscreen is not None:
            d["vlc_fullscreen"] = self.vlc_fullscreen
        return d

    def apply(self, s: StreamSettings) -> None:
        s.video_codec = self.video_codec
        if self.video_codec != "direct":
            s.resolution = self.resolution
            s.video_bitrate = self.video_bitrate
        s.dynamic_range = self.dynamic_range
        if not ALLOW_LOCAL_HDR_TRANSCODE and s.video_codec != "direct":
            s.dynamic_range = "sdr"
        s.audio_codec = self.audio_codec
        if self.audio_codec != "direct":
            s.audio_channels = self.audio_channels
            s.audio_bitrate = self.audio_bitrate
        if self.port is not None:
            s.port = self.port
        s.buffer_mode = self.buffer_mode
        s.buffer_ahead_mins = self.buffer_ahead_mins
        s.download_limit_bps = self.download_limit_bps
        if self.cast_prebuffer_secs is not None:
            s.cast_prebuffer_secs = self.cast_prebuffer_secs
        s.allow_lid_close = self.allow_lid_close
        if self.sync_progress is not None:
            s.sync_progress = self.sync_progress
        s.subtitle_mode = self.subtitle_mode
        if self.vlc_fullscreen is not None:
            s.vlc_fullscreen = self.vlc_fullscreen

    def describe(self) -> str:
        if self.video_codec == "direct":
            vpart = f"Video: Direct ({self.dynamic_range.upper()})"
        else:
            eff_dr = self.dynamic_range.upper() if ALLOW_LOCAL_HDR_TRANSCODE else "SDR"
            vpart = f"{self.resolution}, {CODECS[self.video_codec]}, {fmt_mbps(self.video_bitrate)}, {eff_dr}"
        if self.audio_codec == "direct":
            apart = "audio Direct"
        else:
            short = AUDIO_CODEC_SHORT.get(self.audio_codec, self.audio_codec.upper())
            eff_ab = effective_audio_bitrate(self.audio_codec, self.audio_bitrate)
            ch_part = f" {self.audio_channels}" if self.audio_channels != "2.0" else ""
            apart = f"audio {fmt_kbps(eff_ab)} {short}{ch_part}"
        extra = f", port {self.port}" if self.port else ""
        if self.buffer_mode == "live":
            extra += ", live proxy"
        else:
            if self.buffer_ahead_mins > 0:
                extra += f", ahead {self.buffer_ahead_mins} min"
            if self.download_limit_bps > 0:
                extra += f", cap {fmt_mbps(self.download_limit_bps)}"
        if self.cast_prebuffer_secs is not None:
            extra += f", cast prebuf {self.cast_prebuffer_secs}s"
        if self.allow_lid_close:
            extra += ", lid-closed awake"
        if self.sync_progress is False:
            extra += ", sync off"
        if self.subtitle_mode == "soft":
            extra += ", subs soft"
        elif self.subtitle_mode == "burn":
            extra += ", subs burn-in"
        if self.vlc_fullscreen is False:
            extra += ", vlc windowed"
        return f"{vpart}, {apart}{extra}"


class PresetStore:
    def __init__(self, path: Path = PRESETS_FILE):
        self.path = path
        self.server_url: str = ""
        self.api_key: str = ""
        self.user_id: str = ""
        self.user_name: str = ""
        self.presets: list[Preset] = []
        self.default: Optional[str] = None
        self.airplay_credentials: dict[str, str] = {}
        self.warnings: list[str] = []
        self.load()

    def _legacy_api_key(self) -> str:
        legacy_path = self.path.parent / LEGACY_CONFIG_FILE.name
        cfg, _ = read_json(legacy_path, {})
        key = cfg.get("api_key") if isinstance(cfg, dict) else None
        return key.strip() if isinstance(key, str) else ""

    def load(self) -> None:
        self.warnings = []
        data, err = read_json(self.path, DEFAULT_PRESETS)
        if err:
            self.warnings.append(err)
            data = DEFAULT_PRESETS
        if not isinstance(data, dict):
            self.warnings.append(f"{self.path.name}: expected a JSON object at the top level")
            data = DEFAULT_PRESETS

        raw_srv = data.get("server_url")
        if isinstance(raw_srv, str) and raw_srv.strip():
            try:
                self.server_url = parse_server_url(raw_srv)
            except ValueError as e:
                self.warnings.append(f"server_url ignored - {e}")
                self.server_url = ""
        else:
            self.server_url = ""

        raw_key = data.get("api_key")
        key = raw_key.strip() if isinstance(raw_key, str) else ""
        self.api_key = key or self._legacy_api_key()

        raw_uid = data.get("user_id")
        raw_uname = data.get("user_name")
        self.user_id = raw_uid.strip() if isinstance(raw_uid, str) else ""
        self.user_name = raw_uname.strip() if isinstance(raw_uname, str) else ""

        entries = data.get("presets", [])
        if not isinstance(entries, list):
            self.warnings.append(f'{self.path.name}: "presets" must be a list')
            entries = []
        self.presets = []
        for i, entry in enumerate(entries, 1):
            try:
                preset = Preset.from_dict(entry)
            except ValueError as e:
                self.warnings.append(f"preset #{i} skipped - {e}")
                continue
            if self.get(preset.name):
                self.warnings.append(f'duplicate preset "{preset.name}" skipped')
                continue
            self.presets.append(preset)
        default = data.get("default")
        found = self.get(default) if isinstance(default, str) else None
        self.default = found.name if found else None
        raw_ap = data.get("airplay_credentials")
        self.airplay_credentials = (
            {str(k): str(v) for k, v in raw_ap.items() if isinstance(k, str) and isinstance(v, str) and v}
            if isinstance(raw_ap, dict) else {}
        )

    def get(self, name) -> Optional[Preset]:
        if not isinstance(name, str):
            return None
        key = name.strip().lower()
        return next((p for p in self.presets if p.name.lower() == key), None)

    def save(self) -> None:
        payload: dict = {
            "server_url": self.server_url,
            "api_key": self.api_key,
            "default": self.default,
            "presets": [p.to_dict() for p in self.presets],
        }
        if self.user_id:
            payload["user_id"] = self.user_id
            if self.user_name:
                payload["user_name"] = self.user_name
        if self.airplay_credentials:
            payload["airplay_credentials"] = self.airplay_credentials
        write_json(self.path, payload)

    def set_user(self, user_id: str, user_name: str = "") -> None:
        uid = (user_id or "").strip()
        if not uid:
            self.user_id = ""
            self.user_name = ""
        else:
            self.user_id = uid
            self.user_name = (user_name or "").strip()
        self.save()

    def get_airplay_credential(self, device_id: str) -> str:
        return self.airplay_credentials.get(device_id, "")

    def find_airplay_credential(self, keys: Iterable[str]) -> str:
        return _lookup_credential_in_map(self.airplay_credentials, keys)

    def airplay_credentials_copy(self) -> dict[str, str]:
        return dict(self.airplay_credentials)

    def set_airplay_credential(self, device_id: str, cred: str) -> None:
        key = (device_id or "").strip()
        if not key:
            return
        if cred:
            self.airplay_credentials[key] = cred
        else:
            self.airplay_credentials.pop(key, None)
        self.save()

    def set_server_url(self, url: str) -> None:
        self.server_url = parse_server_url(url)
        self.save()

    def set_api_key(self, key: str) -> None:
        self.api_key = parse_api_key(key)
        self.save()

    def upsert(self, preset: Preset) -> None:
        existing = self.get(preset.name)
        if existing:
            self.presets[self.presets.index(existing)] = preset
        else:
            self.presets.append(preset)
        self.save()

    def delete(self, name: str) -> None:
        preset = self.get(name)
        if preset:
            self.presets.remove(preset)
        if self.default and self.default.lower() == name.lower():
            self.default = None
        self.save()

    def set_default(self, name: Optional[str]) -> None:
        self.default = name
        self.save()


# ==========================================================================
# Jellyfin: search, item / track info and upstream URLs
# ==========================================================================
def extract_url_api_key(url: str) -> str:
    """Extract ApiKey / api_key query param from a pasted Jellyfin URL if present."""
    clean = url.strip().strip("'\"")
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(clean).query)
    except ValueError:
        return ""
    for k, vals in qs.items():
        if k.lower() in ("apikey", "api_key") and vals:
            cand = vals[0].strip()
            if cand:
                return cand
    return ""


def strip_api_key(text: str) -> str:
    """Remove api_key / ApiKey params from playlists so the key never reaches the TV."""
    text = re.sub(r"(?i)&api_?key=[^&\r\n]*", "", text)
    text = re.sub(r"(?i)\?api_?key=[^&\r\n]*&", "?", text)
    return re.sub(r"(?i)\?api_?key=[^&\r\n]*", "", text)


def _sanitize_log_line(text: str) -> str:
    """Redact API keys, tokens, Authorization headers, and VLC HTTP passwords from saved logs."""
    out = re.sub(r"(?i)\b(api_?key=)[^\s&\"']+", r"\1[REDACTED]", str(text))
    out = re.sub(r'(?i)(Token=")[^"]*(")', r"\1[REDACTED]\2", out)
    out = re.sub(r"(?i)(Authorization:\s*(?:Basic|Bearer)\s+)\S+", r"\1[REDACTED]", out)
    out = re.sub(r"(--http-password[=\s]+)\S+", r"\1[REDACTED]", out)
    return out


def list_stream_logs(logs_dir: Optional[Path] = None) -> list[Path]:
    """Return saved stream log files sorted newest-first."""
    d = logs_dir if logs_dir is not None else LOGS_DIR
    try:
        if not d.is_dir():
            return []
        return sorted((p for p in d.glob("*.log") if p.is_file()), reverse=True)
    except OSError:
        return []


def clear_stream_logs(logs_dir: Optional[Path] = None) -> int:
    """Delete all saved stream log files in logs_dir and return the count removed."""
    count = 0
    for p in list_stream_logs(logs_dir):
        try:
            p.unlink()
            count += 1
        except OSError:
            pass
    return count


def parse_stream_log_summary(path: Path) -> str:
    """Build a compact single-line summary for a saved stream log file."""
    try:
        size_s = fmt_bytes(path.stat().st_size)
        started = ""
        mode = ""
        title = ""
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for i, raw in enumerate(f):
                if i >= 24:
                    break
                ln = raw.strip()
                if ln.startswith("Started"):
                    _, _, val = ln.partition(":")
                    started = val.strip()
                elif ln.startswith("Mode"):
                    _, _, val = ln.partition(":")
                    mode = val.strip()
                elif ln.startswith("Title"):
                    _, _, val = ln.partition(":")
                    title = val.strip()
                elif ln.startswith("--- Activity ---"):
                    break
        mode_short = mode.split("(", 1)[0].split("·", 1)[0].strip() if mode else ""
        parts: list[str] = []
        if started:
            parts.append(started)
        if mode_short:
            parts.append(f"[{mode_short}]")
        if title:
            parts.append(title)
        if parts:
            return f"{'  '.join(parts)}  ({size_s})"
        return f"{path.name}  ({size_s})"
    except OSError:
        return path.name


class StreamLogSession:
    """Write a sanitized, retained stream activity log under ~/.jellyfin-relay/logs/."""

    def __init__(self, logs_dir: Optional[Path] = None, max_logs: int = MAX_STREAM_LOGS):
        self.logs_dir: Path = logs_dir if logs_dir is not None else LOGS_DIR
        self.max_logs: int = max(1, int(max_logs))
        self.path: Optional[Path] = None
        self._fh: Optional[io.TextIOWrapper] = None
        self._lock = threading.Lock()
        self._closed = False

    def _prune_locked(self) -> None:
        existing = list_stream_logs(self.logs_dir)
        keep_limit = max(0, self.max_logs - 1)
        for old in existing[keep_limit:]:
            with contextlib.suppress(OSError):
                old.unlink()

    def open(self, *, title: str, mode: str, container: str, video: str, audio: str,
             subtitles: str, buffer_desc: str, start_pos: float = 0.0,
             endpoints: Optional[list[tuple[str, str]]] = None,
             extra_meta: Optional[dict[str, str]] = None) -> Optional[Path]:
        with self._lock:
            if self._fh is not None or self._closed:
                return self.path
            try:
                self.logs_dir.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):
                    os.chmod(self.logs_dir, 0o700)
                self._prune_locked()
                stamp = time.strftime("%Y%m%d_%H%M%S")
                human_ts = time.strftime("%Y-%m-%d %H:%M:%S")
                safe_mode = re.sub(r"[^a-zA-Z0-9_-]+", "", (mode or "stream").lower()) or "stream"
                slug = re.sub(r"[^a-zA-Z0-9]+", "-", (title or "stream").strip()).strip("-").lower()[:40] or "stream"
                cand = self.logs_dir / f"{stamp}_{safe_mode}_{slug}.log"
                n = 2
                while cand.exists():
                    cand = self.logs_dir / f"{stamp}_{safe_mode}_{slug}-{n}.log"
                    n += 1
                fh = cand.open("w", encoding="utf-8")
                self.path = cand
                self._fh = fh
                lines = [
                    f"=== Jellyfin Relay v{VERSION} Stream Log ===",
                    f"Started   : {human_ts}",
                    f"Title     : {_sanitize_log_line(title or 'Unknown')}",
                    f"Mode      : {_sanitize_log_line(MODES.get(mode, mode))}  ·  {_sanitize_log_line(container)}",
                    f"Video     : {_sanitize_log_line(video)}",
                    f"Audio     : {_sanitize_log_line(audio)}",
                    f"Subtitles : {_sanitize_log_line(subtitles)}",
                    f"Buffer    : {_sanitize_log_line(buffer_desc)}",
                ]
                if start_pos > 0:
                    lines.append(f"Start at  : {fmt_duration(start_pos)}")
                for k, v in (extra_meta or {}).items():
                    lines.append(f"{k:<10}: {_sanitize_log_line(v)}")
                for label, url in (endpoints or []):
                    lines.append(f"Endpoint  : {_sanitize_log_line(label)} -> {_sanitize_log_line(url)}")
                lines.append("--- Activity ---")
                fh.write("\n".join(lines) + "\n")
                fh.flush()
                return cand
            except OSError:
                self.path = None
                self._fh = None
                return None

    def write(self, message: str) -> None:
        line = f"{time.strftime('%H:%M:%S')}  {_sanitize_log_line(message)}\n"
        with self._lock:
            fh = self._fh
            if fh is None or self._closed:
                return
            try:
                fh.write(line)
                fh.flush()
            except OSError:
                pass

    def close(self, *, reason: str = "stopped", duration_secs: Optional[float] = None,
              bytes_sent: int = 0, final_pos: Optional[float] = None,
              sync_msg: str = "") -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            fh = self._fh
            self._fh = None
            if fh is None:
                return
            lines = [f"--- Stream ended ({_sanitize_log_line(reason)}) ---"]
            lines.append(f"Ended     : {time.strftime('%Y-%m-%d %H:%M:%S')}")
            if duration_secs is not None and duration_secs >= 0:
                lines.append(f"Elapsed   : {fmt_duration(duration_secs)}")
            if bytes_sent > 0:
                lines.append(f"Sent      : {fmt_bytes(bytes_sent)}")
            if final_pos is not None and final_pos > 0:
                lines.append(f"Position  : {fmt_duration(final_pos)}")
            if sync_msg:
                lines.append(f"Sync      : {_sanitize_log_line(sync_msg)}")
            try:
                fh.write("\n".join(lines) + "\n")
                fh.flush()
                fh.close()
            except OSError:
                pass


@dataclass
class Track:
    index: int
    label: str
    is_default: bool = False
    codec: str = ""
    is_external: bool = False
    is_text: bool = False
    channels: Optional[int] = None
    language: str = ""
    is_forced: bool = False
    title: str = ""

    @property
    def track_name(self) -> str:
        return (self.title or self.label).strip()


@dataclass
class MediaAttachment:
    index: int
    filename: str
    mimetype: str
    delivery_url: str = ""


_VTT_CUE_RE = re.compile(
    r"^(\d{2,}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})(\s*-->\s*)"
    r"(\d{2,}:\d{2}:\d{2}\.\d{3}|\d{2}:\d{2}\.\d{3})(.*)$"
)
_SRT_CUE_RE = re.compile(
    r"^(\d{2,}:\d{2}:\d{2}[.,]\d{3})(\s*-->\s*)"
    r"(\d{2,}:\d{2}:\d{2}[.,]\d{3})(.*)$"
)
_ASS_TS_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")
_FONT_EXTS = (".ttf", ".otf", ".ttc", ".woff", ".woff2")
_EXTENSION_PICKY_CACHE: dict[str, bool] = {}


def _is_styled_subtitle_codec(codec: Optional[str]) -> bool:
    c = (codec or "").strip().lower()
    return c in STYLED_SUBTITLE_CODECS or c.endswith(("/ass", "/ssa"))


def _normalize_font_mimetype(filename: str, raw_mime: str) -> str:
    mime = (raw_mime or "").strip().lower()
    valid_exact = {
        "application/x-truetype-font",
        "application/x-font-ttf",
        "application/vnd.ms-opentype",
        "application/font-sfnt",
    }
    if mime.startswith("font/") or mime in valid_exact:
        return mime
    low = (filename or "").strip().lower()
    if low.endswith((".ttf", ".ttc")):
        return "application/x-truetype-font"
    if low.endswith(".otf"):
        return "application/vnd.ms-opentype"
    if low.endswith(".woff"):
        return "font/woff"
    if low.endswith(".woff2"):
        return "font/woff2"
    return "application/x-truetype-font"


def _decode_subtitle_bytes(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="replace")


def _ffmpeg_supports_extension_picky(ffmpeg_bin: str) -> bool:
    cached = _EXTENSION_PICKY_CACHE.get(ffmpeg_bin)
    if cached is not None:
        return cached
    supported = False
    try:
        res = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-h", "demuxer=hls"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3.0,
        )
        supported = "extension_picky" in (res.stdout or "")
    except Exception:
        supported = False
    _EXTENSION_PICKY_CACHE[ffmpeg_bin] = supported
    return supported


def _parse_srt_ts(ts: str) -> float:
    norm = ts.strip().replace(".", ",")
    hms, ms = norm.split(",", 1)
    h, m, s = hms.split(":")
    return int(h) * 3600.0 + int(m) * 60.0 + int(s) + int(ms) / 1000.0


def _fmt_srt_ts(secs: float) -> str:
    ms_total = max(0, int(round(secs * 1000.0)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def shift_srt_bytes(data: bytes, offset_secs: float) -> bytes:
    """Decode SRT (UTF-8/UTF-16/Latin-1), optionally shift cues by -offset_secs, and renumber."""
    text = _decode_subtitle_bytes(data)
    if offset_secs <= 0:
        return text.encode("utf-8")
    lines = text.splitlines()
    blocks: list[list[str]] = []
    i = 0
    while i < len(lines):
        while i < len(lines) and lines[i].strip() == "":
            i += 1
        if i >= len(lines):
            break
        block: list[str] = []
        while i < len(lines) and lines[i].strip() != "":
            block.append(lines[i])
            i += 1
        if not block:
            continue
        cue_idx = next((idx for idx, ln in enumerate(block) if _SRT_CUE_RE.match(ln.strip())), None)
        if cue_idx is None:
            continue
        m = _SRT_CUE_RE.match(block[cue_idx].strip())
        assert m is not None
        start_s = _parse_srt_ts(m.group(1)) - offset_secs
        end_s = _parse_srt_ts(m.group(3)) - offset_secs
        if end_s <= 0:
            continue
        new_cue = f"{_fmt_srt_ts(max(0.0, start_s))}{m.group(2)}{_fmt_srt_ts(end_s)}{m.group(4)}"
        payload_lines = block[cue_idx + 1:]
        blocks.append([new_cue] + payload_lines)
    out: list[str] = []
    for num, blk in enumerate(blocks, 1):
        out.append(str(num))
        out.extend(blk)
        out.append("")
    return ("\n".join(out).rstrip("\n") + ("\n" if out else "")).encode("utf-8")


def detect_mpegts_start_pts(data: bytes) -> Optional[int]:
    """Scan up to 500 MPEG-TS packets and return the minimum 90kHz PES PTS, or None."""
    n = len(data)
    i = data.find(b"\x47")
    if i < 0:
        return None
    best: Optional[int] = None
    checked = 0
    while i + 188 <= n and checked < 500:
        if data[i] != 0x47:
            nxt = data.find(b"\x47", i + 1)
            if nxt < 0:
                break
            i = nxt
            continue
        checked += 1
        pkt = data[i:i + 188]
        i += 188
        pusi = (pkt[1] & 0x40) != 0
        afc = (pkt[3] >> 4) & 0x03
        if not pusi or (afc & 0x01) == 0:
            continue
        off = 4
        if afc & 0x02:
            off = 5 + pkt[4]
        if off + 14 > 188 or pkt[off:off + 3] != b"\x00\x00\x01":
            continue
        sid = pkt[off + 3]
        if not (0xC0 <= sid <= 0xEF):
            continue
        pts_dts = (pkt[off + 7] >> 6) & 0x03
        if pts_dts not in (2, 3):
            continue
        p = pkt[off + 9:off + 14]
        pts = (
            (((p[0] >> 1) & 0x07) << 30)
            | (p[1] << 22)
            | (((p[2] >> 1) & 0x7F) << 15)
            | (p[3] << 7)
            | ((p[4] >> 1) & 0x7F)
        )
        if best is None or pts < best:
            best = pts
    return best


def _describe_mkv_query(url: str) -> str:
    """Return a compact, secret-free summary of key Jellyfin stream.mkv query params."""
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    parts: list[str] = []
    for key in ("static", "videoCodec", "audioCodec", "subtitleStreamIndex", "subtitleMethod"):
        vals = qs.get(key)
        if vals and vals[0] != "":
            parts.append(f"{key}={vals[0]}")
    ticks_vals = qs.get("StartTimeTicks")
    if ticks_vals and ticks_vals[0]:
        try:
            ss = float(ticks_vals[0]) / 10_000_000.0
            parts.append(f"ss={ss:.1f}s")
        except ValueError:
            pass
    return ", ".join(parts) if parts else "default"


def _read_ebml_vint(buf: bytes, pos: int, mask_len: bool = True) -> Optional[tuple[int, int, int]]:
    """Read an EBML variable-length integer -> (value, next_pos, width) or None."""
    n_buf = len(buf)
    if pos < 0 or pos >= n_buf:
        return None
    b0 = buf[pos]
    if b0 == 0:
        return None
    width = 1
    mask = 0x80
    while width <= 8 and not (b0 & mask):
        mask >>= 1
        width += 1
    if width > 8 or pos + width > n_buf:
        return None
    val = (b0 & (mask - 1)) if mask_len else b0
    for i in range(1, width):
        val = (val << 8) | buf[pos + i]
    return (val, pos + width, width)


def _try_read_ebml_elem_hdr(buf: Any, pos: int = 0) -> tuple:
    """Try to read an EBML element ID + VINT size at buf[pos:].
    Returns ('need_more',), ('invalid',), or ('ok', eid, esz, unknown, hdr_len).
    """
    n_buf = len(buf)
    if pos >= n_buf:
        return ("need_more",)
    b0 = buf[pos]
    if b0 == 0:
        return ("invalid",)
    id_w = 1
    id_m = 0x80
    while id_w <= 4 and not (b0 & id_m):
        id_m >>= 1
        id_w += 1
    if id_w > 4:
        return ("invalid",)
    if pos + id_w > n_buf:
        return ("need_more",)
    eid = b0
    for i in range(1, id_w):
        eid = (eid << 8) | buf[pos + i]
    p2 = pos + id_w
    if p2 >= n_buf:
        return ("need_more",)
    s0 = buf[p2]
    if s0 == 0:
        return ("invalid",)
    sz_w = 1
    sz_m = 0x80
    while sz_w <= 8 and not (s0 & sz_m):
        sz_m >>= 1
        sz_w += 1
    if sz_w > 8:
        return ("invalid",)
    if p2 + sz_w > n_buf:
        return ("need_more",)
    esz = s0 & (sz_m - 1)
    for i in range(1, sz_w):
        esz = (esz << 8) | buf[p2 + i]
    unknown = esz == ((1 << (7 * sz_w)) - 1)
    return ("ok", eid, esz, unknown, id_w + sz_w)


def _parse_mkv_tracks(tracks_payload: bytes) -> tuple[list[str], bool]:
    """Parse Matroska TrackEntry elements from a Tracks payload -> (entries, has_sub)."""
    type_names = {1: "video", 2: "audio", 17: "subtitle"}
    tracks_out: list[str] = []
    has_sub_track = False
    tp = 0
    child_end = len(tracks_payload)
    while tp < child_end:
        tid_res = _read_ebml_vint(tracks_payload, tp, mask_len=False)
        if tid_res is None:
            break
        tid, tp2, _ = tid_res
        tsz_res = _read_ebml_vint(tracks_payload, tp2, mask_len=True)
        if tsz_res is None:
            break
        tsz, tp3, twidth = tsz_res
        if tsz == ((1 << (7 * twidth)) - 1) or tp3 + tsz > child_end:
            break
        if tid == 0xAE:  # TrackEntry
            ep = tp3
            eend = tp3 + tsz
            t_num: Optional[int] = None
            t_type: Optional[int] = None
            t_codec = ""
            t_default: Optional[int] = None
            t_name = ""
            t_lang = ""
            t_priv: Optional[int] = None
            while ep < eend:
                fid_res = _read_ebml_vint(tracks_payload, ep, mask_len=False)
                if fid_res is None:
                    break
                fid, ep2, _ = fid_res
                fsz_res = _read_ebml_vint(tracks_payload, ep2, mask_len=True)
                if fsz_res is None:
                    break
                fsz, ep3, fwidth = fsz_res
                if fsz == ((1 << (7 * fwidth)) - 1) or ep3 + fsz > eend:
                    break
                val = tracks_payload[ep3:ep3 + fsz]
                if fid == 0xD7:
                    t_num = int.from_bytes(val, "big")
                elif fid == 0x83:
                    t_type = int.from_bytes(val, "big")
                elif fid == 0x86:
                    t_codec = val.decode("ascii", errors="replace").strip("\x00")
                elif fid == 0x88:
                    t_default = int.from_bytes(val, "big")
                elif fid == 0x536E:
                    t_name = val.decode("utf-8", errors="replace").strip("\x00")
                elif fid == 0x22B59C:
                    t_lang = val.decode("ascii", errors="replace").strip("\x00")
                elif fid == 0x63A2:
                    t_priv = len(val)
                ep = ep3 + fsz
            if t_type == 17:
                has_sub_track = True
            num_s = f"#{t_num}" if t_num is not None else "#?"
            type_s = type_names.get(t_type, f"type{t_type}") if t_type is not None else "unknown"
            meta: list[str] = []
            if t_lang:
                meta.append(t_lang)
            if t_name:
                meta.append(f"title={t_name!r}")
            if t_default is not None:
                meta.append(f"default={t_default}")
            if t_priv is not None:
                meta.append(f"priv={t_priv}B")
            entry = f"{num_s} {type_s} {t_codec or '?'}"
            if meta:
                entry += f" ({', '.join(meta)})"
            tracks_out.append(entry)
        tp = tp3 + tsz
    return tracks_out, has_sub_track


class MkvHeaderScanner:
    """Streaming EBML level-1 scanner for Matroska Tracks, Attachments count & first Cluster offset.

    Never buffers multi-MB Attachments payloads in RAM — skips font payloads via VINT sizes.
    """

    MAX_TRACKS_BYTES = 2 * 1024 * 1024

    def __init__(self) -> None:
        self._state = "TOP_HDR"
        self._pos = 0
        self._pending = bytearray()
        self._skip_rem = 0
        self._after_skip = "TOP_HDR"
        self._seg_end: Optional[int] = None
        self._att_end: Optional[int] = None
        self._capture_rem = 0
        self._tracks_buf = bytearray()
        self.tracks_bytes: Optional[bytes] = None
        self.attachments_count: int = 0
        self.first_cluster_offset: Optional[int] = None
        self.non_mkv: bool = False
        self.scan_failed: bool = False
        self.done: bool = False
        self.total_fed: int = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total_fed += len(chunk)
        if self.done:
            return
        mv = memoryview(chunk)
        idx = 0
        n = len(mv)
        while not self.done:
            st = self._state
            if st == "SKIP":
                if self._pending:
                    take = min(self._skip_rem, len(self._pending))
                    del self._pending[:take]
                    self._pos += take
                    self._skip_rem -= take
                if self._skip_rem > 0 and idx < n:
                    take = min(self._skip_rem, n - idx)
                    idx += take
                    self._pos += take
                    self._skip_rem -= take
                if self._skip_rem == 0:
                    self._state = self._after_skip
                    continue
                break

            if st == "CAPTURE_TRACKS":
                if self._pending:
                    take = min(self._capture_rem, len(self._pending))
                    self._tracks_buf.extend(self._pending[:take])
                    del self._pending[:take]
                    self._pos += take
                    self._capture_rem -= take
                if self._capture_rem > 0 and idx < n:
                    take = min(self._capture_rem, n - idx)
                    self._tracks_buf.extend(mv[idx:idx + take])
                    idx += take
                    self._pos += take
                    self._capture_rem -= take
                if self._capture_rem == 0:
                    self.tracks_bytes = bytes(self._tracks_buf)
                    self._tracks_buf.clear()
                    self._state = "SEG_HDR"
                    continue
                break

            if st == "ATT_HDR" and self._att_end is not None and self._pos >= self._att_end:
                self._state = "SEG_HDR"
                continue
            if st == "SEG_HDR" and self._seg_end is not None and self._pos >= self._seg_end:
                self.done = True
                break

            need = 16 - len(self._pending)
            if need > 0 and idx < n:
                take = min(need, n - idx)
                self._pending.extend(mv[idx:idx + take])
                idx += take

            if st == "TOP_HDR" and self._pos == 0:
                if len(self._pending) < 4:
                    break
                if not self._pending.startswith(b"\x1a\x45\xdf\xa3"):
                    self.non_mkv = True
                    self.done = True
                    self._pending.clear()
                    break

            res = _try_read_ebml_elem_hdr(self._pending, 0)
            tag = res[0]
            if tag == "need_more":
                break
            if tag == "invalid":
                if st == "ATT_HDR" and self._att_end is not None:
                    self._skip_rem = max(0, self._att_end - self._pos)
                    self._after_skip = "SEG_HDR"
                    self._state = "SKIP"
                    continue
                self.scan_failed = True
                self.done = True
                self._pending.clear()
                break

            _, eid, esz, unknown, hdr_len = res
            if st == "TOP_HDR":
                del self._pending[:hdr_len]
                self._pos += hdr_len
                if eid == 0x18538067:  # Segment
                    self._seg_end = None if unknown else (self._pos + esz)
                    self._state = "SEG_HDR"
                elif unknown:
                    self.scan_failed = True
                    self.done = True
                    self._pending.clear()
                else:
                    self._skip_rem = esz
                    self._after_skip = "TOP_HDR"
                    self._state = "SKIP"
            elif st == "SEG_HDR":
                if eid == 0x1F43B675:  # Cluster
                    self.first_cluster_offset = self._pos
                    self.done = True
                    self._pending.clear()
                    break
                del self._pending[:hdr_len]
                self._pos += hdr_len
                if unknown:
                    self.scan_failed = True
                    self.done = True
                    self._pending.clear()
                    break
                if eid == 0x1654AE6B and esz <= self.MAX_TRACKS_BYTES:  # Tracks
                    if esz == 0:
                        self.tracks_bytes = b""
                    else:
                        self._tracks_buf.clear()
                        self._capture_rem = esz
                        self._state = "CAPTURE_TRACKS"
                elif eid == 0x1941A469:  # Attachments
                    if esz > 0:
                        self._att_end = self._pos + esz
                        self._state = "ATT_HDR"
                else:
                    self._skip_rem = esz
                    self._after_skip = "SEG_HDR"
                    self._state = "SKIP"
            else:  # ATT_HDR
                if unknown or (self._att_end is not None and self._pos + hdr_len + esz > self._att_end):
                    self._skip_rem = max(0, (self._att_end or self._pos) - self._pos)
                    self._after_skip = "SEG_HDR"
                    self._state = "SKIP"
                else:
                    if eid == 0x61A7:  # AttachedFile
                        self.attachments_count += 1
                    del self._pending[:hdr_len]
                    self._pos += hdr_len
                    self._skip_rem = esz
                    self._after_skip = "ATT_HDR"
                    self._state = "SKIP"

    def is_header_ready(self, written: int, complete: bool) -> bool:
        if complete and written > 0:
            return True
        if self.first_cluster_offset is not None:
            return written >= self.first_cluster_offset + MKV_HEADER_TAIL_BYTES
        if self.non_mkv or self.scan_failed or self.done:
            return written >= MKV_HEADER_TAIL_BYTES
        return False

    def summary(self) -> Optional[str]:
        if self.tracks_bytes is None:
            return None
        try:
            tracks_out, has_sub = _parse_mkv_tracks(self.tracks_bytes)
            parts = list(tracks_out)
            if not has_sub:
                parts.append("NO subtitle track")
            parts.append(f"attachments={self.attachments_count}")
            return " | ".join(parts) if parts else "empty tracks"
        except Exception:
            return None


def inspect_mkv_header(data: bytes) -> Optional[str]:
    """Parse Matroska Tracks & Attachments from an MKV header prefix; safe on truncated/non-MKV bytes."""
    try:
        if len(data) < 16 or not data.startswith(b"\x1a\x45\xdf\xa3"):
            return None
        pos = 0
        seg_pos: Optional[int] = None
        seg_end = len(data)
        while pos < len(data):
            eid_res = _read_ebml_vint(data, pos, mask_len=False)
            if eid_res is None:
                return None
            eid, p2, _ = eid_res
            esz_res = _read_ebml_vint(data, p2, mask_len=True)
            if esz_res is None:
                return None
            esz, p3, ewidth = esz_res
            unknown = esz == ((1 << (7 * ewidth)) - 1)
            if eid == 0x18538067:  # Segment
                seg_pos = p3
                seg_end = len(data) if unknown else min(len(data), p3 + esz)
                break
            if unknown:
                return None
            pos = p3 + esz
        if seg_pos is None:
            return None

        tracks_out: list[str] = []
        tracks_parsed = False
        has_sub_track = False
        att_note = ""
        saw_cluster = False
        sp = seg_pos
        while sp < seg_end:
            sid_res = _read_ebml_vint(data, sp, mask_len=False)
            if sid_res is None:
                break
            sid, sp2, _ = sid_res
            ssz_res = _read_ebml_vint(data, sp2, mask_len=True)
            if ssz_res is None:
                break
            ssz, sp3, swidth = ssz_res
            s_unknown = ssz == ((1 << (7 * swidth)) - 1)
            if sid == 0x1F43B675:  # Cluster
                saw_cluster = True
                break
            if s_unknown:
                break
            child_end = sp3 + ssz
            if sid == 0x1654AE6B:  # Tracks
                if child_end > len(data):
                    return None
                tracks_parsed = True
                tracks_out, has_sub_track = _parse_mkv_tracks(data[sp3:child_end])
            elif sid == 0x1941A469:  # Attachments
                if child_end > len(data):
                    att_note = f"attachments=present ({fmt_bytes(ssz)})"
                    break
                att_count = 0
                ap = sp3
                while ap < child_end:
                    aid_res = _read_ebml_vint(data, ap, mask_len=False)
                    if aid_res is None:
                        break
                    aid, ap2, _ = aid_res
                    asz_res = _read_ebml_vint(data, ap2, mask_len=True)
                    if asz_res is None:
                        break
                    asz, ap3, awidth = asz_res
                    if asz == ((1 << (7 * awidth)) - 1) or ap3 + asz > child_end:
                        break
                    if aid == 0x61A7:  # AttachedFile
                        att_count += 1
                    ap = ap3 + asz
                att_note = f"attachments={att_count}"
            if child_end > len(data):
                break
            sp = child_end

        if not tracks_parsed:
            return None
        parts = list(tracks_out)
        if not has_sub_track:
            parts.append("NO subtitle track")
        if att_note:
            parts.append(att_note)
        elif saw_cluster:
            parts.append("attachments=0")
        return " | ".join(parts) if parts else "empty tracks"
    except Exception:
        return None


def _summarize_vlc_status_tracks(data: dict) -> Optional[str]:
    """Extract sorted Stream N summaries from VLC /requests/status.json."""
    try:
        info = data.get("information")
        if not isinstance(info, dict):
            return None
        cats = info.get("category")
        if not isinstance(cats, dict):
            return None
        found: list[tuple[int, str, dict]] = []
        for k, v in cats.items():
            if not isinstance(v, dict):
                continue
            m = re.match(r"^Stream\s+(\d+)$", str(k).strip(), re.IGNORECASE)
            if m:
                found.append((int(m.group(1)), str(k).strip(), v))
        if not found:
            return None
        found.sort(key=lambda item: item[0])
        parts: list[str] = []
        for _num, label, st in found:
            stype = str(st.get("Type") or "").strip() or "Stream"
            codec = str(st.get("Codec") or "").strip()
            lang = str(st.get("Language") or "").strip()
            desc = str(st.get("Description") or "").strip()
            details: list[str] = []
            if codec:
                details.append(codec)
            if lang:
                details.append(lang)
            if desc:
                details.append(repr(desc))
            if details:
                parts.append(f"{label}: {stype} ({', '.join(details)})")
            else:
                parts.append(f"{label}: {stype}")
        return " | ".join(parts) if parts else None
    except Exception:
        return None


def _parse_ass_ts(ts: str) -> Optional[float]:
    m = _ASS_TS_RE.match(ts.strip())
    if not m:
        return None
    h, mn, s, cs = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    return h * 3600.0 + mn * 60.0 + s + cs / 100.0


def _fmt_ass_ts(secs: float) -> str:
    cs_total = max(0, int(round(secs * 100.0)))
    h, rem = divmod(cs_total, 360_000)
    mn, rem = divmod(rem, 6_000)
    s, cs = divmod(rem, 100)
    return f"{h}:{mn:02d}:{s:02d}.{cs:02d}"


def shift_ass_bytes(data: bytes, offset_secs: float) -> bytes:
    """Shift ASS/SSA [Events] Dialogue/Comment timestamps by -offset_secs."""
    text = _decode_subtitle_bytes(data)
    if offset_secs <= 0:
        return text.encode("utf-8")
    eol = "\r\n" if "\r\n" in text[:256] else "\n"
    out: list[str] = []
    in_events = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_events = stripped.lower() == "[events]"
            out.append(line)
            continue
        if in_events and (line.startswith("Dialogue:") or line.startswith("Comment:")):
            prefix, rest = line.split(":", 1)
            fields = rest.split(",", 9)
            if len(fields) >= 10:
                lead = fields[0][:len(fields[0]) - len(fields[0].lstrip())]
                start_s = _parse_ass_ts(fields[1])
                end_s = _parse_ass_ts(fields[2])
                if start_s is not None and end_s is not None:
                    new_end = end_s - offset_secs
                    if new_end <= 0:
                        continue
                    new_start = max(0.0, start_s - offset_secs)
                    fields[0] = lead + fields[0].lstrip()
                    fields[1] = _fmt_ass_ts(new_start)
                    fields[2] = _fmt_ass_ts(new_end)
                    out.append(f"{prefix}:{','.join(fields)}")
                    continue
        out.append(line)
    return (eol.join(out) + eol).encode("utf-8")


def prepare_ass_bytes(data: bytes, title: str = "", offset_secs: float = 0.0) -> bytes:
    """Decode UTF-8/UTF-16/Latin-1, populate [Script Info] Title when generic/blank, and optionally shift cues."""
    text = _decode_subtitle_bytes(data)
    clean_title = re.sub(r"[\r\n]+", " ", (title or "")).strip()
    if clean_title:
        eol = "\r\n" if "\r\n" in text[:256] else "\n"
        lines = text.splitlines()
        generic_titles = {"", "default", "default ass file", "default aegisub file",
                          "untitled", "subtitles"}
        in_info = False
        info_hdr_idx: Optional[int] = None
        title_idx: Optional[int] = None
        for idx, line in enumerate(lines):
            st = line.strip()
            if st.startswith("[") and st.endswith("]"):
                if in_info:
                    break
                if st.lower() == "[script info]":
                    in_info = True
                    info_hdr_idx = idx
                continue
            if in_info and st.lower().startswith("title:"):
                title_idx = idx
                break
        if title_idx is not None:
            cur_val = lines[title_idx].split(":", 1)[1].strip()
            if cur_val.lower() in generic_titles:
                lines[title_idx] = f"Title: {clean_title}"
                text = eol.join(lines) + eol
        elif info_hdr_idx is not None:
            lines.insert(info_hdr_idx + 1, f"Title: {clean_title}")
            text = eol.join(lines) + eol
    out_bytes = text.encode("utf-8")
    if offset_secs > 0:
        out_bytes = shift_ass_bytes(out_bytes, offset_secs)
    return out_bytes


def _parse_vtt_ts(ts: str) -> float:
    parts = ts.strip().split(":")
    if len(parts) == 3:
        h, m, s = int(parts[0]), int(parts[1]), float(parts[2])
    else:
        h, m, s = 0, int(parts[0]), float(parts[1])
    return h * 3600.0 + m * 60.0 + s


def _fmt_vtt_ts(secs: float) -> str:
    ms_total = max(0, int(round(secs * 1000.0)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def clean_webvtt_bytes(data: bytes, add_ts_map: bool = False,
                       mpegts_pts: int = 0) -> bytes:
    """Decode UTF-8/UTF-16/Latin-1, strip BOM, and optionally inject X-TIMESTAMP-MAP for MPEG-TS HLS sync."""
    text = _decode_subtitle_bytes(data)
    if not add_ts_map:
        return text.encode("utf-8")
    pts_val = max(0, int(mpegts_pts))
    ts_line = f"X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:{pts_val}"
    eol = "\r\n" if "\r\n" in text[:128] else "\n"
    lines = text.splitlines()
    if not lines:
        return f"WEBVTT{eol}{ts_line}{eol}{eol}".encode("utf-8")
    # Inspect only header block (before first blank line) for an existing X-TIMESTAMP-MAP.
    header_end = len(lines)
    for idx, line in enumerate(lines):
        if line.strip() == "":
            header_end = idx
            break
    if any("X-TIMESTAMP-MAP" in ln.upper() for ln in lines[:header_end]):
        return text.encode("utf-8")
    if lines[0].strip().upper().startswith("WEBVTT"):
        lines.insert(1, ts_line)
    else:
        lines[0:0] = ["WEBVTT", ts_line, ""]
    return (eol.join(lines) + eol).encode("utf-8")


def shift_webvtt_bytes(data: bytes, offset_secs: float) -> bytes:
    """Shift WebVTT cue timestamps by -offset_secs for seeked external sidecar playback."""
    if offset_secs <= 0:
        return data
    text = clean_webvtt_bytes(data, add_ts_map=False).decode("utf-8", errors="replace")
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    # Preserve header block verbatim.
    while i < len(lines) and lines[i].strip() != "":
        out.append(lines[i])
        i += 1
    out.append("")
    while i < len(lines) and lines[i].strip() == "":
        i += 1
    # Process cue blocks separated by blank lines.
    while i < len(lines):
        block: list[str] = []
        while i < len(lines) and lines[i].strip() != "":
            block.append(lines[i])
            i += 1
        while i < len(lines) and lines[i].strip() == "":
            i += 1
        if not block:
            continue
        cue_idx = next((idx for idx, ln in enumerate(block) if _VTT_CUE_RE.match(ln.strip())), None)
        if cue_idx is None:
            out.extend(block)
            out.append("")
            continue
        m = _VTT_CUE_RE.match(block[cue_idx].strip())
        assert m is not None
        start_s = _parse_vtt_ts(m.group(1)) - offset_secs
        end_s = _parse_vtt_ts(m.group(3)) - offset_secs
        if end_s <= 0:
            continue
        new_cue = f"{_fmt_vtt_ts(max(0.0, start_s))}{m.group(2)}{_fmt_vtt_ts(end_s)}{m.group(4)}"
        block[cue_idx] = new_cue
        out.extend(block)
        out.append("")
    return ("\n".join(out).rstrip("\n") + "\n").encode("utf-8")


def _strip_subtitles_attr(stream_inf_line: str) -> str:
    cleaned = re.sub(r',?\s*SUBTITLES="[^"]*"', "", stream_inf_line)
    return cleaned.replace(":,", ":")


def ensure_hls_master_subtitles(
    master_text: str,
    sub_track: Optional[Track] = None,
    *,
    expect_sub: bool = False,
    strip_subs: bool = False,
    fallback_name: str = "Subtitles",
) -> str:
    """Normalize HLS master playlist subtitles so text tracks default ON and never double-render."""
    lines = master_text.splitlines()
    if strip_subs or not expect_sub:
        out: list[str] = []
        for line in lines:
            if line.startswith("#EXT-X-MEDIA:") and "TYPE=SUBTITLES" in line.upper():
                continue
            if line.startswith("#EXT-X-STREAM-INF:") and "SUBTITLES=" in line.upper():
                out.append(_strip_subtitles_attr(line))
            else:
                out.append(line)
        return "\n".join(out) + "\n"

    raw_name = (sub_track.track_name if sub_track else fallback_name) or fallback_name
    safe_name = raw_name.replace('"', "'").replace(",", " ").strip() or "Subtitles"
    lang = (sub_track.language if (sub_track and sub_track.language) else "").strip()
    sub_group = "subs"
    has_sub_media = False
    out = []
    for line in lines:
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=SUBTITLES" in line.upper():
            has_sub_media = True
            gm = re.search(r'GROUP-ID="([^"]+)"', line)
            if gm:
                sub_group = gm.group(1)
            norm = line
            if sub_track is not None:
                if re.search(r'\bNAME="[^"]*"', norm):
                    norm = re.sub(r'\bNAME="[^"]*"', f'NAME="{safe_name}"', norm, count=1)
                else:
                    norm += f',NAME="{safe_name}"'
                if lang and not re.search(r"\bLANGUAGE=", norm):
                    norm += f',LANGUAGE="{lang}"'
                if sub_track.is_forced:
                    if re.search(r"\bFORCED=NO\b", norm):
                        norm = re.sub(r"\bFORCED=NO\b", "FORCED=YES", norm)
                    elif not re.search(r"\bFORCED=", norm):
                        norm += ",FORCED=YES"
            if re.search(r"\bDEFAULT=", norm):
                norm = re.sub(r"\bDEFAULT=NO\b", "DEFAULT=YES", norm)
            else:
                norm += ",DEFAULT=YES"
            if re.search(r"\bAUTOSELECT=", norm):
                norm = re.sub(r"\bAUTOSELECT=NO\b", "AUTOSELECT=YES", norm)
            else:
                norm += ",AUTOSELECT=YES"
            if re.search(r'URI="[^"]*"', norm):
                norm = re.sub(r'URI="[^"]*"', 'URI="subtitles.m3u8"', norm)
            else:
                norm += ',URI="subtitles.m3u8"'
            out.append(norm)
        else:
            out.append(line)

    if not has_sub_media:
        lang_attr = f'LANGUAGE="{lang}",' if lang else ""
        forced_attr = "FORCED=YES," if (sub_track and sub_track.is_forced) else ""
        sub_line = (
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{safe_name}",'
            f'{lang_attr}DEFAULT=YES,AUTOSELECT=YES,{forced_attr}URI="subtitles.m3u8"'
        )
        ins_idx = next((i for i, ln in enumerate(out) if ln.startswith("#EXT-X-STREAM-INF:")), None)
        if ins_idx is None:
            ins_idx = 1 if (out and out[0].strip() == "#EXTM3U") else 0
        out.insert(ins_idx, sub_line)
        sub_group = "subs"

    final_out: list[str] = []
    for line in out:
        if line.startswith("#EXT-X-STREAM-INF:") and "SUBTITLES=" not in line.upper():
            final_out.append(f'{line},SUBTITLES="{sub_group}"')
        else:
            final_out.append(line)
    return "\n".join(final_out) + "\n"


def render_hls_subtitle_playlist(runtime_secs: Optional[float],
                                 vtt_name: str = "subtitles.vtt") -> bytes:
    """Render a reliable VOD HLS WebVTT subtitle playlist served directly by the relay."""
    dur = int(round(runtime_secs)) if (runtime_secs and runtime_secs > 0) else 14400
    dur = max(1, dur)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        f"#EXTINF:{dur:.3f},",
        vtt_name,
        "#EXT-X-ENDLIST",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def subtitle_delivery_summary(s: "StreamSettings", sub: Optional[Track],
                              mode: str, is_static_direct: bool,
                              burned: bool = False,
                              ass_remux: bool = False) -> str:
    """Human-readable subtitle delivery label for TUI and CLI summaries."""
    is_styled = (sub is not None and _is_styled_subtitle_codec(sub.codec))
    if burned:
        if is_styled:
            return "burned in · ASS styling kept"
        if sub is not None and not sub.is_text:
            return "burned in · image subtitle"
        return "burned in"
    if sub is not None and not sub.is_text:
        if mode in ("airplay", "cast"):
            return "bitmap · MKV/VLC only; use Burn-in for AirPlay/Cast"
        return "direct · embedded MKV" if is_static_direct else "soft · embedded MKV"
    if ass_remux and mode in ("vlc", "url") and not is_static_direct:
        return "soft · ASS MKV remux" if is_styled else "soft · MKV remux"
    if sub is not None and sub.is_external:
        if mode == "cast":
            label = "sidecar WebVTT"
        elif mode == "vlc":
            label = "soft · ASS sidecar file" if is_styled else "soft · sidecar WebVTT"
        elif mode == "airplay":
            label = "soft · HLS WebVTT"
        else:
            label = "soft · embedded MKV"
    elif mode == "cast":
        label = "sidecar WebVTT"
    elif mode == "airplay":
        label = "soft · HLS WebVTT"
    elif is_static_direct:
        label = "direct · embedded MKV"
    elif mode in ("vlc", "url"):
        label = "soft · embedded MKV"
    else:
        label = "soft · HLS WebVTT"
    if is_styled and label in ("soft · HLS WebVTT", "sidecar WebVTT"):
        return f"{label} (ASS styling simplified)"
    return label


def match_track_preference(
    prev_track: Optional[Track],
    prev_ordinal: Optional[int],
    new_tracks: list[Track],
    fallback_index: Optional[int] = None,
    raw_index: Optional[int] = None,
) -> Optional[int]:
    """Match a previously selected audio or subtitle track onto a new episode's tracks."""
    if not new_tracks:
        return fallback_index
    if prev_track is None:
        if raw_index is not None and any(t.index == raw_index for t in new_tracks):
            return raw_index
        return fallback_index

    lang = (prev_track.language or "").strip().lower()
    codec = (prev_track.codec or "").strip().lower()
    label = (prev_track.label or "").strip().lower()

    def _lang(t: Track) -> str:
        return (t.language or "").strip().lower()

    def _codec(t: Track) -> str:
        return (t.codec or "").strip().lower()

    def _label(t: Track) -> str:
        return (t.label or "").strip().lower()

    # 1. Exact signature match (language, codec, forced, external, label).
    exact = [
        t for t in new_tracks
        if _lang(t) == lang
        and _codec(t) == codec
        and t.is_forced == prev_track.is_forced
        and t.is_external == prev_track.is_external
        and _label(t) == label
    ]
    if exact:
        return exact[0].index

    # 2-4. Language-guided matching (handles shifted stream indices and codec changes).
    if lang:
        by_lang = [t for t in new_tracks if _lang(t) == lang]
        if by_lang:
            if codec:
                tier2 = [t for t in by_lang
                         if t.is_forced == prev_track.is_forced and _codec(t) == codec]
                if tier2:
                    return tier2[0].index
            tier3 = [t for t in by_lang if t.is_forced == prev_track.is_forced]
            if tier3:
                return tier3[0].index
            return by_lang[0].index

    # 5. Exact label match (works when tracks have no ISO language code).
    if label:
        by_label = [t for t in new_tracks if _label(t) == label]
        if by_label:
            return by_label[0].index

    # 6. Positional fallback only when the previous track had no language tag.
    if not lang:
        same_idx_forced = [t for t in new_tracks
                           if t.index == prev_track.index and t.is_forced == prev_track.is_forced]
        if same_idx_forced:
            return same_idx_forced[0].index
        same_idx = [t for t in new_tracks if t.index == prev_track.index]
        if same_idx:
            return same_idx[0].index
        if prev_ordinal is not None and 0 <= prev_ordinal < len(new_tracks):
            return new_tracks[prev_ordinal].index

    return fallback_index


@dataclass
class VideoInfo:
    index: Optional[int] = None
    codec: str = ""
    width: Optional[int] = None
    height: Optional[int] = None
    bit_depth: Optional[int] = None
    video_range: str = ""
    video_range_type: str = ""
    color_transfer: str = ""
    color_primaries: str = ""
    color_space: str = ""
    bitrate: Optional[int] = None

    @property
    def is_hdr(self) -> bool:
        if self.video_range.upper() == "HDR":
            return True
        vrt = self.video_range_type.upper()
        if vrt and vrt not in ("SDR", "UNKNOWN"):
            return True
        return self.color_transfer in ("smpte2084", "arib-std-b67")

    @property
    def is_hlg(self) -> bool:
        return (self.video_range_type.upper() in ("HLG", "DOVIWITHHLG")
                or self.color_transfer == "arib-std-b67")

    @property
    def is_dovi_only(self) -> bool:
        return self.video_range_type.upper() == "DOVI"

    @property
    def range_label(self) -> str:
        if not self.is_hdr:
            return "SDR"
        vrt = self.video_range_type.strip()
        if vrt and vrt.upper() not in ("SDR", "UNKNOWN"):
            return vrt
        return "HLG" if self.is_hlg else "HDR"

    def needs_scale(self, max_w: int, max_h: int) -> bool:
        if not (self.width and self.height):
            return True
        return self.width > max_w or self.height > max_h

    def scaled_dimensions(self, max_w: int, max_h: int) -> Optional[tuple[int, int]]:
        if not (self.width and self.height):
            return None
        if self.width <= max_w and self.height <= max_h:
            return (self.width, self.height)
        ratio = min(max_w / self.width, max_h / self.height)
        ow = max(2, int(round(self.width * ratio / 2)) * 2)
        oh = max(2, int(round(self.height * ratio / 2)) * 2)
        return (ow, oh)

    def describe(self) -> str:
        parts = []
        if self.width and self.height:
            parts.append(f"{self.width}x{self.height}")
        if self.codec:
            parts.append(self.codec.upper())
        parts.append(self.range_label)
        if self.bit_depth:
            parts.append(f"{self.bit_depth}-bit")
        if self.bitrate:
            parts.append(fmt_mbps(self.bitrate))
        return " ".join(parts)


def resolution_for_video(video: Optional[VideoInfo],
                         allowed: Optional[Iterable[str]] = None) -> Optional[str]:
    """Map source video dimensions to the matching resolution preset (clamped to allowed)."""
    if not video or not (video.width and video.height) or video.width <= 0 or video.height <= 0:
        return None
    matched = "4K"
    for key, (mw, mh) in RESOLUTIONS.items():
        if video.width <= int(mw * 1.02) and video.height <= int(mh * 1.02):
            matched = key
            break
    if allowed is not None:
        allowed_list = list(allowed)
        if allowed_list and matched not in allowed_list:
            order = list(RESOLUTIONS)
            m_idx = order.index(matched)
            lower = [r for r in allowed_list if r in order and order.index(r) <= m_idx]
            matched = lower[-1] if lower else allowed_list[-1]
    return matched


@dataclass
class ItemInfo:
    name: str
    media_source_id: str
    audio: list
    subtitles: list
    default_audio: Optional[int]
    default_subtitle: Optional[int] = None
    video: Optional[VideoInfo] = None
    runtime_seconds: Optional[float] = None
    item_type: str = ""
    series_id: Optional[str] = None
    series_name: Optional[str] = None
    season_id: Optional[str] = None
    season_num: Optional[int] = None
    episode_num: Optional[int] = None
    outro_start_seconds: Optional[float] = None
    outro_source: str = ""
    resume_seconds: float = 0.0
    played: bool = False
    attachments: list = field(default_factory=list)


@dataclass
class JellyfinUser:
    user_id: str
    name: str
    is_admin: bool = False
    is_disabled: bool = False

    def display_label(self) -> str:
        tags = []
        if self.is_admin:
            tags.append("Admin")
        if self.is_disabled:
            tags.append("Disabled")
        return f"{self.name} ({', '.join(tags)})" if tags else self.name


@dataclass
class ItemUserData:
    position_seconds: float = 0.0
    played: bool = False
    play_count: int = 0


class PlaylistItemDetected(Exception):
    """Raised when fetch_item_info() encounters a Jellyfin Playlist container."""

    def __init__(self, playlist_id: str, name: str):
        super().__init__(f'"{name}" is a playlist')
        self.playlist_id = playlist_id
        self.name = name


@dataclass
class SearchResult:
    item_id: str
    name: str
    item_type: str
    year: Optional[int] = None
    series_name: Optional[str] = None
    season_num: Optional[int] = None
    episode_num: Optional[int] = None
    runtime_ticks: Optional[int] = None
    series_id: Optional[str] = None
    season_id: Optional[str] = None

    @property
    def is_series(self) -> bool:
        return self.item_type.lower() == "series"

    @property
    def is_playlist(self) -> bool:
        return self.item_type.lower() == "playlist"

    def display_title(self) -> str:
        if self.item_type == "Episode":
            code = ""
            if isinstance(self.season_num, int) and isinstance(self.episode_num, int):
                code = f"S{self.season_num:02d}E{self.episode_num:02d} "
            elif isinstance(self.episode_num, int):
                code = f"E{self.episode_num:02d} "
            prefix = f"{self.series_name} - " if self.series_name else ""
            return f"{prefix}{code}{self.name}"
        if self.year:
            return f"{self.name} ({self.year})"
        return self.name

    def picker_label(self, include_type: bool = True) -> str:
        title = self.display_title()
        dur = fmt_runtime_ticks(self.runtime_ticks)
        if self.is_series:
            suffix = "  →  seasons & episodes"
        elif self.is_playlist:
            suffix = "  →  playlist items"
        else:
            suffix = f"  ·  {dur}" if dur else ""
        if not include_type:
            return f"{title}{suffix}"
        badge = f"[{self.item_type}]"
        return f"{badge:<10} {title}{suffix}"


def _get_json(url: str, api_key: str, timeout: float = 8):
    sep = "&" if "?" in url else "?"
    full = f"{url}{sep}api_key={urllib.parse.quote(api_key)}" if api_key else url
    req = urllib.request.Request(full, headers={**auth_headers(api_key), "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def _request_json(method: str, url: str, api_key: str, payload: Optional[dict] = None,
                  timeout: float = 5.0) -> tuple[int, Any]:
    sep = "&" if "?" in url else "?"
    full = f"{url}{sep}api_key={urllib.parse.quote(api_key)}" if api_key else url
    headers = {**auth_headers(api_key), "Accept": "application/json"}
    body: Optional[bytes] = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(body))
    elif method.upper() == "POST":
        body = b""
        headers["Content-Length"] = "0"
    req = urllib.request.Request(full, data=body, headers=headers, method=method.upper())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        parsed = None
        if raw:
            with contextlib.suppress(ValueError, UnicodeDecodeError):
                parsed = json.loads(raw.decode("utf-8"))
        return r.status, parsed


def _short_error(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return str(e.reason)
    return str(e) or e.__class__.__name__


def _item_title(item: dict) -> str:
    name = item.get("Name") or "Unknown title"
    if item.get("Type") == "Episode" and item.get("SeriesName"):
        season, episode = item.get("ParentIndexNumber"), item.get("IndexNumber")
        code = (f"S{season:02d}E{episode:02d} "
                if isinstance(season, int) and isinstance(episode, int) else "")
        return f"{item['SeriesName']} - {code}{name}"
    if item.get("ProductionYear"):
        return f"{name} ({item['ProductionYear']})"
    return name


def _track_label(stream: dict) -> str:
    raw_title = str(stream.get("Title") or "").strip()
    disp = str(stream.get("DisplayTitle") or "").strip()
    if disp:
        if raw_title and raw_title.lower() not in disp.lower():
            label = f"{raw_title} - {disp}"
        else:
            label = disp
    else:
        parts: list[str] = []
        for x in (raw_title, str(stream.get("Language") or "").strip(),
                  str(stream.get("Codec") or "").strip()):
            if x and x.lower() not in {p.lower() for p in parts}:
                parts.append(x)
        label = " - ".join(parts) or "Unknown"
    extra = []
    if stream.get("IsForced") and "forced" not in label.lower():
        extra.append("Forced")
    if stream.get("IsExternal") and "external" not in label.lower():
        extra.append("External")
    return label + (f" [{', '.join(extra)}]" if extra else "")


def list_jellyfin_users(base_url: str, api_key: str) -> list[JellyfinUser]:
    """Return Jellyfin user profiles (active admins first, then users)."""
    base = base_url.rstrip("/")
    users: list[JellyfinUser] = []
    try:
        raw_users = _get_json(f"{base}/Users", api_key, timeout=5)
        if isinstance(raw_users, list):
            for u in raw_users:
                if not isinstance(u, dict) or not u.get("Id"):
                    continue
                pol = u.get("Policy") or {}
                users.append(JellyfinUser(
                    user_id=str(u["Id"]).strip(),
                    name=str(u.get("Name") or u["Id"]).strip(),
                    is_admin=bool(pol.get("IsAdministrator")),
                    is_disabled=bool(pol.get("IsDisabled")),
                ))
    except Exception:
        pass
    if not users:
        try:
            me = _get_json(f"{base}/Users/Me", api_key, timeout=5)
            if isinstance(me, dict) and me.get("Id"):
                pol = me.get("Policy") or {}
                users.append(JellyfinUser(
                    user_id=str(me["Id"]).strip(),
                    name=str(me.get("Name") or me["Id"]).strip(),
                    is_admin=bool(pol.get("IsAdministrator")),
                    is_disabled=bool(pol.get("IsDisabled")),
                ))
        except Exception:
            pass
    users.sort(key=lambda u: (u.is_disabled, not u.is_admin, u.name.lower()))
    return users


def find_jellyfin_user(users: Iterable[JellyfinUser], spec: str) -> Optional[JellyfinUser]:
    """Match a Jellyfin user by ID (dash-insensitive) or case-insensitive username."""
    raw = (spec or "").strip()
    if not raw:
        return None
    low = raw.lower()
    norm = low.replace("-", "")
    for u in users:
        if u.user_id.lower() == low or u.user_id.lower().replace("-", "") == norm:
            return u
    for u in users:
        if u.name.lower() == low:
            return u
    return None


def resolve_user_profile(base_url: str, api_key: str,
                         preferred_user: str = "",
                         preferred_name: str = "") -> tuple[Optional[str], str]:
    """Resolve (user_id, display_name) for user-scoped Jellyfin queries and watch sync."""
    base = base_url.rstrip("/")
    pref = (preferred_user or "").strip()
    if pref:
        users = list_jellyfin_users(base, api_key)
        if users:
            hit = find_jellyfin_user(users, pref)
            if hit:
                return hit.user_id, hit.name
        return pref, (preferred_name or pref)
    try:
        me = _get_json(f"{base}/Users/Me", api_key, timeout=5)
        if isinstance(me, dict) and me.get("Id"):
            return str(me["Id"]).strip(), str(me.get("Name") or me["Id"]).strip()
    except Exception:
        pass
    try:
        users = list_jellyfin_users(base, api_key)
        if users:
            active = [u for u in users if not u.is_disabled]
            chosen = active[0] if active else users[0]
            return chosen.user_id, chosen.name
    except Exception:
        pass
    return None, ""


def resolve_user_id(base_url: str, api_key: str, preferred_user: str = "") -> Optional[str]:
    """Find a Jellyfin userId so user-scoped /Items, /Shows & UserData queries work with any key."""
    uid, _ = resolve_user_profile(base_url, api_key, preferred_user=preferred_user)
    return uid


def _parse_user_data_dict(raw: Any) -> Optional[ItemUserData]:
    if not isinstance(raw, dict):
        return None
    ticks = raw.get("PlaybackPositionTicks")
    pos = (float(ticks) / 10_000_000.0) if isinstance(ticks, (int, float)) and ticks > 0 else 0.0
    played = bool(raw.get("Played", False))
    pc = raw.get("PlayCount")
    play_count = int(pc) if isinstance(pc, int) and pc >= 0 else 0
    return ItemUserData(position_seconds=pos, played=played, play_count=play_count)


def fetch_item_user_data(base_url: str, item_id: str, api_key: str,
                         user_id: str = "") -> Optional[ItemUserData]:
    """Fetch a user's saved resume position and watched flag for an item."""
    base = base_url.rstrip("/")
    uid = (user_id or "").strip() or (resolve_user_id(base, api_key) or "")
    if not uid:
        return None
    try:
        data = _get_json(
            f"{base}/UserItems/{item_id}/UserData?userId={urllib.parse.quote(uid)}",
            api_key, timeout=3.0,
        )
        parsed = _parse_user_data_dict(data)
        if parsed is not None:
            return parsed
    except Exception:
        pass
    try:
        item = _get_json(f"{base}/Users/{urllib.parse.quote(uid)}/Items/{item_id}", api_key, timeout=3.0)
        if isinstance(item, dict):
            return _parse_user_data_dict(item.get("UserData"))
    except Exception:
        pass
    return None


def classify_playback_sync(
    position_secs: Optional[float],
    runtime_secs: Optional[float],
    outro_secs: Optional[float] = None,
    finished: bool = False,
) -> tuple[str, int]:
    """Decide whether to mark an item 'watched', save 'progress' ticks, or 'skip'."""
    if finished:
        return "watched", 0
    if position_secs is None or position_secs < 0:
        return "skip", 0
    if outro_secs is not None and outro_secs > 0 and position_secs >= outro_secs:
        return "watched", 0
    if runtime_secs is not None and runtime_secs > 0 and position_secs >= runtime_secs * WATCHED_THRESHOLD_PCT:
        return "watched", 0
    if runtime_secs is not None and runtime_secs > 0:
        min_pos = min(MIN_SYNC_RESUME_SECS, max(5.0, runtime_secs * 0.05))
    else:
        min_pos = MIN_SYNC_RESUME_SECS
    if position_secs < min_pos:
        return "skip", 0
    clamped = min(position_secs, runtime_secs) if (runtime_secs and runtime_secs > 0) else position_secs
    return "progress", max(0, int(round(clamped * 10_000_000)))


def report_jellyfin_progress(base_url: str, item_id: str, api_key: str,
                             position_secs: float, user_id: str = "",
                             timeout: float = 3.0) -> tuple[bool, str]:
    """Save PlaybackPositionTicks to Jellyfin so the item resumes from where you left off."""
    base = base_url.rstrip("/")
    uid = (user_id or "").strip() or (resolve_user_id(base, api_key) or "")
    if not uid:
        return False, "couldn't determine Jellyfin user profile"
    secs = max(0.0, float(position_secs))
    ticks = int(round(secs * 10_000_000))
    payload = {"PlaybackPositionTicks": ticks}
    urls = [
        f"{base}/UserItems/{item_id}/UserData?userId={urllib.parse.quote(uid)}",
        f"{base}/Users/{urllib.parse.quote(uid)}/Items/{item_id}/UserData",
    ]
    last_err = ""
    for url in urls:
        try:
            _request_json("POST", url, api_key, payload=payload, timeout=timeout)
            return True, f"Saved Jellyfin progress at {fmt_duration(secs)}"
        except urllib.error.HTTPError as e:
            last_err = _short_error(e)
            if e.code in (404, 405):
                continue
            break
        except Exception as e:
            last_err = _short_error(e)
            break
    return False, f"couldn't sync progress to Jellyfin ({last_err or 'request failed'})"


def mark_jellyfin_played(base_url: str, item_id: str, api_key: str,
                         user_id: str = "", played: bool = True,
                         timeout: float = 3.0) -> tuple[bool, str]:
    """Mark an item as watched (POST) or unwatched (DELETE) on Jellyfin."""
    base = base_url.rstrip("/")
    uid = (user_id or "").strip() or (resolve_user_id(base, api_key) or "")
    if not uid:
        return False, "couldn't determine Jellyfin user profile"
    method = "POST" if played else "DELETE"
    urls = [
        f"{base}/UserPlayedItems/{item_id}?userId={urllib.parse.quote(uid)}",
        f"{base}/Users/{urllib.parse.quote(uid)}/PlayedItems/{item_id}",
    ]
    last_err = ""
    for url in urls:
        try:
            _request_json(method, url, api_key, payload=None, timeout=timeout)
            return True, ("Marked as watched on Jellyfin" if played else "Marked as unwatched on Jellyfin")
        except urllib.error.HTTPError as e:
            last_err = _short_error(e)
            if e.code in (404, 405):
                continue
            break
        except Exception as e:
            last_err = _short_error(e)
            break
    verb = "mark watched" if played else "mark unwatched"
    return False, f"couldn't {verb} on Jellyfin ({last_err or 'request failed'})"


def _result_from_raw(d: dict) -> Optional[SearchResult]:
    if not isinstance(d, dict):
        return None
    raw_id = str(d.get("Id") or d.get("ItemId") or "").replace("-", "").strip()
    if len(raw_id) < 32:
        return None
    item_type = str(d.get("Type") or "Video")
    name = str(d.get("Name") or "Untitled")
    year = d.get("ProductionYear") if isinstance(d.get("ProductionYear"), int) else None
    series_name = d.get("SeriesName") or d.get("Series")
    if not isinstance(series_name, str) or not series_name.strip():
        series_name = None
    s_num = d.get("ParentIndexNumber") if isinstance(d.get("ParentIndexNumber"), int) else None
    e_num = d.get("IndexNumber") if isinstance(d.get("IndexNumber"), int) else None
    ticks = d.get("RunTimeTicks") if isinstance(d.get("RunTimeTicks"), (int, float)) else None
    raw_sid = d.get("SeriesId")
    series_id = str(raw_sid).replace("-", "").strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
    raw_seid = d.get("SeasonId")
    season_id = str(raw_seid).replace("-", "").strip() if isinstance(raw_seid, str) and raw_seid.strip() else None
    return SearchResult(raw_id, name, item_type, year, series_name, s_num, e_num,
                        int(ticks) if ticks else None, series_id=series_id, season_id=season_id)


def search_jellyfin(base_url: str, api_key: str, query: str, limit: int = 40) -> list[SearchResult]:
    """Search Jellyfin for Movies, Series, Episodes, Playlists, and Videos matching query."""
    base = base_url.rstrip("/")
    term = query.strip()
    if not term:
        return []
    user_id = resolve_user_id(base, api_key)
    common = {
        "searchTerm": term,
        "recursive": "true",
        "includeItemTypes": "Movie,Series,Episode,Playlist,Video,MusicVideo",
        "limit": str(limit),
        "enableUserData": "false",
        "fields": "ProductionYear,SeriesName,SeriesId,SeasonId,ParentIndexNumber,IndexNumber,RunTimeTicks",
    }
    attempts = []
    if user_id:
        attempts.append(("/Items", f"{base}/Items?{urllib.parse.urlencode({**common, 'userId': user_id})}"))
    attempts.append(("/Items", f"{base}/Items?{urllib.parse.urlencode(common)}"))
    hints_q = {"searchTerm": term, "includeItemTypes": "Movie,Series,Episode,Playlist,Video,MusicVideo",
               "limit": str(limit)}
    if user_id:
        hints_q["userId"] = user_id
    attempts.append(("/Search/Hints", f"{base}/Search/Hints?{urllib.parse.urlencode(hints_q)}"))

    seen: set[str] = set()
    results: list[SearchResult] = []
    errors: list[str] = []
    succeeded = False

    for label, url in attempts:
        try:
            data = _get_json(url, api_key)
        except Exception as e:
            errors.append(f"{label}: {_short_error(e)}")
            continue
        succeeded = True
        raw_list = (data.get("Items") if isinstance(data, dict) and "Items" in data
                    else data.get("SearchHints") if isinstance(data, dict) else []) or []
        for entry in raw_list:
            item = _result_from_raw(entry)
            if item and item.item_id.lower() not in seen:
                seen.add(item.item_id.lower())
                results.append(item)
        if results:
            break

    if not succeeded:
        raise RuntimeError("; ".join(errors) or "search request failed")
    return results


def fetch_series_seasons(base_url: str, api_key: str, series_id: str) -> list[SearchResult]:
    base = base_url.rstrip("/")
    user_id = resolve_user_id(base, api_key)
    q = {"enableUserData": "false"}
    if user_id:
        q["userId"] = user_id
    urls = [
        f"{base}/Shows/{series_id}/Seasons?{urllib.parse.urlencode(q)}",
        f"{base}/Items?{urllib.parse.urlencode({**q, 'parentId': series_id, 'includeItemTypes': 'Season'})}",
    ]
    errors = []
    for url in urls:
        try:
            data = _get_json(url, api_key)
            items = [_result_from_raw(x) for x in (data.get("Items") or [])]
            return [x for x in items if x is not None]
        except Exception as e:
            errors.append(_short_error(e))
    raise RuntimeError("; ".join(errors) or "couldn't load seasons")


def fetch_series_episodes(base_url: str, api_key: str, series_id: str,
                          season_id: Optional[str] = None) -> list[SearchResult]:
    base = base_url.rstrip("/")
    user_id = resolve_user_id(base, api_key)
    q: dict = {
        "isMissing": "false",
        "enableUserData": "false",
        "fields": "SeriesName,SeriesId,SeasonId,ParentIndexNumber,IndexNumber,RunTimeTicks",
    }
    if season_id:
        q["seasonId"] = season_id
    if user_id:
        q["userId"] = user_id
    fallback_q: dict = {
        "parentId": season_id or series_id,
        "includeItemTypes": "Episode",
        "recursive": "true",
        "enableUserData": "false",
        "fields": "SeriesName,SeriesId,SeasonId,ParentIndexNumber,IndexNumber,RunTimeTicks",
    }
    if user_id:
        fallback_q["userId"] = user_id
    urls = [
        f"{base}/Shows/{series_id}/Episodes?{urllib.parse.urlencode(q)}",
        f"{base}/Items?{urllib.parse.urlencode(fallback_q)}",
    ]
    errors = []
    for url in urls:
        try:
            data = _get_json(url, api_key)
            items = [x for x in (_result_from_raw(x) for x in (data.get("Items") or [])) if x is not None]
            if season_id is None:
                items.sort(key=lambda e: (
                    e.season_num if e.season_num is not None else 9999,
                    e.episode_num if e.episode_num is not None else 9999,
                ))
            return items
        except Exception as e:
            errors.append(_short_error(e))
    raise RuntimeError("; ".join(errors) or "couldn't load episodes")


def fetch_playlist_items(base_url: str, api_key: str, playlist_id: str) -> list[SearchResult]:
    base = base_url.rstrip("/")
    user_id = resolve_user_id(base, api_key)
    q: dict = {
        "enableUserData": "false",
        "fields": "ProductionYear,SeriesName,SeriesId,SeasonId,ParentIndexNumber,IndexNumber,RunTimeTicks",
    }
    if user_id:
        q["userId"] = user_id
    urls = [
        f"{base}/Playlists/{playlist_id}/Items?{urllib.parse.urlencode(q)}",
        f"{base}/Items?{urllib.parse.urlencode({**q, 'parentId': playlist_id})}",
    ]
    skip_types = {"series", "season", "playlist", "folder", "boxset"}
    errors = []
    for url in urls:
        try:
            data = _get_json(url, api_key)
            items = [_result_from_raw(x) for x in (data.get("Items") or [])]
            return [x for x in items if x is not None and x.item_type.lower() not in skip_types]
        except Exception as e:
            errors.append(_short_error(e))
    raise RuntimeError("; ".join(errors) or "couldn't load playlist items")


_OUTRO_CHAPTER_RE = re.compile(r"\b(outro|end\s*credits|credits|ending|ed)\b", re.IGNORECASE)


def resolve_outro_timestamp(
    segments: Iterable[Mapping[str, Any]],
    chapters: Iterable[Mapping[str, Any]],
    runtime_seconds: Optional[float],
) -> tuple[Optional[float], str]:
    # Priority 1: Jellyfin 10.10+ MediaSegments Outro markers.
    outro_candidates: list[float] = []
    for seg in (segments or ()):
        if not isinstance(seg, Mapping):
            continue
        if str(seg.get("Type") or "").strip().lower() != "outro":
            continue
        ticks = seg.get("StartTicks")
        if isinstance(ticks, (int, float)) and ticks > 0:
            secs = float(ticks) / 10_000_000.0
            if runtime_seconds is None or secs < runtime_seconds:
                outro_candidates.append(secs)
    if outro_candidates:
        return min(outro_candidates), "media_segment"

    # Priority 2: Credits / Outro chapters in the second half of playback.
    chap_candidates: list[float] = []
    min_pos = (runtime_seconds * 0.5) if (runtime_seconds and runtime_seconds > 0) else 30.0
    for ch in (chapters or ()):
        if not isinstance(ch, Mapping):
            continue
        cname = str(ch.get("Name") or "").strip()
        if not cname or not _OUTRO_CHAPTER_RE.search(cname):
            continue
        ticks = ch.get("StartPositionTicks")
        if isinstance(ticks, (int, float)) and ticks > 0:
            secs = float(ticks) / 10_000_000.0
            if secs >= min_pos and (runtime_seconds is None or secs < runtime_seconds):
                chap_candidates.append(secs)
    if chap_candidates:
        return max(chap_candidates), "chapter"

    # Priority 3: Runtime fallback.
    if runtime_seconds is not None:
        if runtime_seconds >= 60.0:
            return max(runtime_seconds * 0.90, runtime_seconds - 30.0), "runtime"
        if runtime_seconds >= 10.0:
            return max(runtime_seconds * 0.85, runtime_seconds - 5.0), "runtime"
    return None, ""


def fetch_media_segments(base_url: str, item_id: str, api_key: str) -> list[dict]:
    base = base_url.rstrip("/")
    url = f"{base}/MediaSegments/{item_id}?includeSegmentTypes=Outro"
    try:
        data = _get_json(url, api_key, timeout=3)
        items = data.get("Items") if isinstance(data, dict) else []
        return items if isinstance(items, list) else []
    except Exception:
        return []


def fetch_item_info(base_url: str, item_id: str, api_key: str,
                    fetch_segments: bool = True, user_id: str = "") -> ItemInfo:
    """Read title + audio/subtitle tracks. Tries several endpoints for API-key auth."""
    errors, item, sources = [], None, None
    try:
        data = _get_json(f"{base_url}/Items?ids={item_id}"
                         "&fields=MediaSources,MediaStreams,Chapters&enableUserData=false", api_key)
        items = data.get("Items") or []
        if items:
            item, sources = items[0], items[0].get("MediaSources")
            if (str(item.get("Type") or "").lower() == "playlist") and not sources:
                raise PlaylistItemDetected(
                    str(item.get("Id") or item_id).replace("-", "").strip(),
                    str(item.get("Name") or "Playlist"),
                )
    except PlaylistItemDetected:
        raise
    except Exception as e:
        errors.append(f"/Items: {_short_error(e)}")
    if not sources:
        try:
            sources = _get_json(f"{base_url}/Items/{item_id}/PlaybackInfo", api_key).get("MediaSources")
        except Exception as e:
            errors.append(f"PlaybackInfo: {_short_error(e)}")
    if not sources:
        try:
            user_id = resolve_user_id(base_url, api_key)
            if user_id:
                item = _get_json(f"{base_url}/Users/{user_id}/Items/{item_id}", api_key)
                if (str(item.get("Type") or "").lower() == "playlist") and not item.get("MediaSources"):
                    raise PlaylistItemDetected(
                        str(item.get("Id") or item_id).replace("-", "").strip(),
                        str(item.get("Name") or "Playlist"),
                    )
                sources = item.get("MediaSources")
        except PlaylistItemDetected:
            raise
        except Exception as e:
            errors.append(f"/Users: {_short_error(e)}")
    if not sources:
        raise RuntimeError("couldn't read media info from Jellyfin ("
                           + ("; ".join(errors) or "no media sources returned") + ")")
    source = next((s for s in sources
                   if str(s.get("Id", "")).replace("-", "").lower() == item_id.lower()),
                  sources[0])
    streams = source.get("MediaStreams") or (item or {}).get("MediaStreams") or []
    audio = [
        Track(
            int(s["Index"]),
            _track_label(s),
            bool(s.get("IsDefault")),
            codec=str(s.get("Codec") or "").lower(),
            is_external=bool(s.get("IsExternal")),
            channels=int(s["Channels"]) if isinstance(s.get("Channels"), int) else None,
            language=str(s.get("Language") or "").strip().lower(),
            is_forced=bool(s.get("IsForced")),
            title=str(s.get("Title") or "").strip(),
        )
        for s in streams if s.get("Type") == "Audio" and "Index" in s
    ]
    subtitles = [
        Track(
            int(s["Index"]),
            _track_label(s),
            bool(s.get("IsDefault")),
            codec=str(s.get("Codec") or "").lower(),
            is_external=bool(s.get("IsExternal")),
            is_text=bool(s.get("IsTextSubtitleStream"))
            or str(s.get("Codec") or "").lower() in TEXT_SUBTITLE_CODECS,
            language=str(s.get("Language") or "").strip().lower(),
            is_forced=bool(s.get("IsForced")),
            title=str(s.get("Title") or "").strip(),
        )
        for s in streams if s.get("Type") == "Subtitle" and "Index" in s
    ]
    attachments: list[MediaAttachment] = []
    for raw_att in (source.get("MediaAttachments") or []):
        if not isinstance(raw_att, dict) or "Index" not in raw_att:
            continue
        fname = str(raw_att.get("FileName") or "").strip()
        mime = str(raw_att.get("MimeType") or "").strip().lower()
        is_font = (
            any(tok in mime for tok in ("font", "truetype", "opentype"))
            or fname.lower().endswith(_FONT_EXTS)
        )
        if not is_font:
            continue
        attachments.append(MediaAttachment(
            index=int(raw_att["Index"]),
            filename=fname or f"font_{raw_att['Index']}.ttf",
            mimetype=mime or "application/x-truetype-font",
            delivery_url=str(raw_att.get("DeliveryUrl") or "").strip(),
        ))
    video_streams = [s for s in streams if s.get("Type") == "Video"]
    vs = next((s for s in video_streams if s.get("IsDefault")),
              video_streams[0] if video_streams else None)
    video_info = None
    if vs:
        raw_br = vs.get("BitRate") or source.get("Bitrate")
        video_info = VideoInfo(
            index=int(vs["Index"]) if isinstance(vs.get("Index"), int) else None,
            codec=str(vs.get("Codec") or "").lower(),
            width=int(vs["Width"]) if isinstance(vs.get("Width"), int) else None,
            height=int(vs["Height"]) if isinstance(vs.get("Height"), int) else None,
            bit_depth=int(vs["BitDepth"]) if isinstance(vs.get("BitDepth"), int) else None,
            video_range=str(vs.get("VideoRange") or "").strip(),
            video_range_type=str(vs.get("VideoRangeType") or "").strip(),
            color_transfer=str(vs.get("ColorTransfer") or "").strip().lower(),
            color_primaries=str(vs.get("ColorPrimaries") or "").strip().lower(),
            color_space=str(vs.get("ColorSpace") or "").strip().lower(),
            bitrate=int(raw_br) if isinstance(raw_br, (int, float)) and raw_br > 0 else None,
        )
    ticks = source.get("RunTimeTicks") or ((item or {}).get("RunTimeTicks") if item else None)
    runtime_seconds = (float(ticks) / 10_000_000.0) if isinstance(ticks, (int, float)) and ticks > 0 else None
    default_audio = source.get("DefaultAudioStreamIndex")
    if not isinstance(default_audio, int) or all(t.index != default_audio for t in audio):
        default_audio = next((t.index for t in audio if t.is_default),
                             audio[0].index if audio else None)
    default_subtitle = source.get("DefaultSubtitleStreamIndex")
    if not isinstance(default_subtitle, int) or all(t.index != default_subtitle for t in subtitles):
        default_subtitle = next((t.index for t in subtitles if t.is_default), None)
    name = _item_title(item) if item else (source.get("Name") or "Unknown title")
    media_source_id = str(source.get("Id") or item_id).replace("-", "")
    item_type = str((item or {}).get("Type") or "")
    raw_series_id = (item or {}).get("SeriesId")
    series_id = str(raw_series_id).replace("-", "").strip() if isinstance(raw_series_id, str) and raw_series_id.strip() else None
    raw_series_name = (item or {}).get("SeriesName")
    series_name = raw_series_name.strip() if isinstance(raw_series_name, str) and raw_series_name.strip() else None
    raw_season_id = (item or {}).get("SeasonId")
    season_id = str(raw_season_id).replace("-", "").strip() if isinstance(raw_season_id, str) and raw_season_id.strip() else None
    s_num = (item or {}).get("ParentIndexNumber") if isinstance((item or {}).get("ParentIndexNumber"), int) else None
    e_num = (item or {}).get("IndexNumber") if isinstance((item or {}).get("IndexNumber"), int) else None
    segments = (
        fetch_media_segments(base_url, item_id, api_key)
        if (fetch_segments and item_type.lower() != "movie")
        else []
    )
    outro_secs, outro_src = resolve_outro_timestamp(
        segments, (item or {}).get("Chapters") or [], runtime_seconds
    )
    resume_secs = 0.0
    played_flag = False
    udata = _parse_user_data_dict((item or {}).get("UserData"))
    if udata is None and item_type.lower() != "playlist":
        with contextlib.suppress(Exception):
            udata = fetch_item_user_data(base_url, item_id, api_key, user_id=user_id)
    if udata is not None:
        resume_secs = udata.position_seconds
        played_flag = udata.played
    return ItemInfo(
        name, media_source_id, audio, subtitles, default_audio,
        default_subtitle=default_subtitle,
        video=video_info, runtime_seconds=runtime_seconds,
        item_type=item_type, series_id=series_id, series_name=series_name,
        season_id=season_id, season_num=s_num, episode_num=e_num,
        outro_start_seconds=outro_secs, outro_source=outro_src,
        resume_seconds=resume_secs, played=played_flag,
        attachments=attachments,
    )


_HDR_ENCODER_CACHE: dict[str, Optional[str]] = {}


def find_ffmpeg() -> Optional[str]:
    for cand in (shutil.which("ffmpeg"), "/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def detect_hdr_encoder(ffmpeg_bin: str) -> Optional[str]:
    """Return 'hevc_videotoolbox' (Apple HW 10-bit) or 'libx265' (SW 10-bit fallback)."""
    if ffmpeg_bin in _HDR_ENCODER_CACHE:
        return _HDR_ENCODER_CACHE[ffmpeg_bin]
    probes = [
        ("hevc_videotoolbox", [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=256x144:d=0.05",
            "-frames:v", "1",
            "-c:v", "hevc_videotoolbox", "-profile:v", "main10",
            "-pix_fmt", "p010le", "-allow_sw", "1",
            "-f", "null", "-",
        ]),
        ("libx265", [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=black:s=256x144:d=0.05",
            "-frames:v", "1",
            "-c:v", "libx265", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p10le",
            "-x265-params", "log-level=error",
            "-f", "null", "-",
        ]),
    ]
    chosen = None
    for name, cmd in probes:
        try:
            r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
            if r.returncode == 0:
                chosen = name
                break
        except Exception:
            continue
    _HDR_ENCODER_CACHE[ffmpeg_bin] = chosen
    return chosen


def resolve_dynamic_range_plan(settings: StreamSettings, video: Optional[VideoInfo]) -> str:
    """
    Resolve which of the 4 dynamic range cases applies:
      - 'sdr_passthrough'     : Case 1 (SDR + SDR) or Case 3 (SDR + HDR)
      - 'sdr_unknown'         : Option=SDR, source metadata unavailable (let Jellyfin enforce SDR)
      - 'hdr_to_sdr_tonemap'  : Case 2 (HDR + SDR) -> Jellyfin transcodes & tonemaps HDR -> SDR
      - 'hdr_direct'          : Case 4A (HDR + HDR, video=direct or Profile 5 DoVi or unknown src)
      - 'hdr_local_transcode' : Case 4B (HDR + HDR, bitrate/res transcode -> local Mac 10-bit HEVC)
    """
    if not ALLOW_LOCAL_HDR_TRANSCODE and settings.video_codec != "direct":
        if video is None:
            return "sdr_unknown"
        return "hdr_to_sdr_tonemap" if video.is_hdr else "sdr_passthrough"
    want_hdr = settings.dynamic_range == "hdr"
    if video is None:
        return "hdr_direct" if want_hdr else "sdr_unknown"
    if not video.is_hdr:
        return "sdr_passthrough"
    if not want_hdr:
        return "hdr_to_sdr_tonemap"
    if settings.video_codec == "direct" or video.is_dovi_only:
        return "hdr_direct"
    return "hdr_local_transcode"


def effective_video_description(settings: StreamSettings, video: Optional[VideoInfo],
                                encoder: Optional[str] = None) -> str:
    plan = resolve_dynamic_range_plan(settings, video)
    src_label = video.range_label if video else "unknown"
    w, h = RESOLUTIONS[settings.resolution]
    if plan == "hdr_local_transcode":
        enc = f"Mac {encoder}" if encoder else "Mac 10-bit HEVC"
        return (f"HEVC 10-bit {src_label} ({enc}), up to {settings.resolution} ({w}x{h}) "
                f"at {fmt_mbps(settings.video_bitrate)}")
    if plan == "hdr_to_sdr_tonemap":
        if settings.video_codec == "direct":
            vbit = min(max((video.bitrate if video and video.bitrate else 20_000_000), 12_000_000),
                       40_000_000)
            return f"H.264 SDR (Jellyfin {src_label} → SDR tonemap), up to 4K at {fmt_mbps(vbit)}"
        return (f"{CODECS[settings.video_codec]} SDR (Jellyfin {src_label} → SDR tonemap), "
                f"up to {settings.resolution} ({w}x{h}) at {fmt_mbps(settings.video_bitrate)}")
    if plan == "hdr_direct":
        if video and video.is_dovi_only and settings.video_codec != "direct":
            return f"Direct {src_label} (Dolby Vision Profile 5 stream-copy to keep HDR)"
        if video and video.is_hdr:
            return f"Direct {src_label} (original HDR video, no transcode)"
        return settings.video_summary()
    if plan == "sdr_passthrough":
        note = (" (source is SDR)"
                if settings.dynamic_range == "hdr"
                and (settings.video_codec == "direct" or ALLOW_LOCAL_HDR_TRANSCODE)
                else "")
        if settings.video_codec == "direct":
            return f"Direct SDR{note} (original video, no transcode)"
        return (f"{CODECS[settings.video_codec]} SDR{note}, up to {settings.resolution} ({w}x{h}) "
                f"at {fmt_mbps(settings.video_bitrate)}")
    return settings.video_summary()


class JellyfinSource:
    def __init__(self, base_url: str, item_id: str, settings: StreamSettings, api_key: str,
                 media_source_id: Optional[str] = None, title: Optional[str] = None,
                 default_audio: Optional[int] = None, info: Optional[ItemInfo] = None,
                 mode: str = "url", cast_device: Optional["CastDevice"] = None,
                 start_position_secs: float = 0.0):
        self.base_url = base_url.rstrip("/")
        self.item_id = item_id
        self.info = info
        self.video = info.video if info else None
        self.media_source_id = media_source_id or (info.media_source_id if info else item_id)
        self.s = settings
        self.api_key = api_key
        self.mode = mode
        self.cast_device = cast_device
        self.start_position_secs = max(0.0, float(start_position_secs or 0.0))
        self.title = (title or (info.name if info else "") or "").strip() or None
        self.default_audio = default_audio if default_audio is not None else (
            info.default_audio if info else None
        )
        self.dr_plan = resolve_dynamic_range_plan(settings, self.video)
        self.uses_local_hdr = self.dr_plan == "hdr_local_transcode"
        self.prefix = f"/Videos/{item_id}/"
        self.mkv_session = uuid.uuid4().hex   # progressive MKV (VLC)
        self.hls_session = uuid.uuid4().hex   # HLS (browser / AirPlay)

    def headers(self) -> dict:
        return auth_headers(self.api_key)

    def raw_static_url(self) -> str:
        """Direct static URL to the original untouched container on Jellyfin."""
        q = {"static": "true", "mediaSourceId": self.media_source_id, "api_key": self.api_key}
        return f"{self.base_url}{self.prefix}stream.mkv?{urllib.parse.urlencode(q)}"

    def external_subtitle_url(self, index: int, fmt: str = "vtt") -> str:
        q = {"api_key": self.api_key}
        return (f"{self.base_url}/Videos/{self.item_id}/{self.media_source_id}"
                f"/Subtitles/{index}/0/Stream.{fmt}?{urllib.parse.urlencode(q)}")

    def attachment_url(self, att: MediaAttachment) -> str:
        if att.delivery_url and att.delivery_url.startswith("/"):
            return self.upstream_for(att.delivery_url)
        q = {"api_key": self.api_key}
        return (f"{self.base_url}/Videos/{self.item_id}/{self.media_source_id}"
                f"/Attachments/{att.index}?{urllib.parse.urlencode(q)}")

    def needs_soft_ass_mkv(self) -> bool:
        """True when VLC/URL mode should remux soft ASS/SSA + fonts into MKV to keep styling & track names."""
        if not ALLOW_LOCAL_SUB_MKV_REMUX:
            return False
        if self.mode not in ("vlc", "url"):
            return False
        if self.is_static_direct() or self.uses_local_hdr:
            return False
        if self.s.subtitle_index is None or self.subtitle_burned_in():
            return False
        sub = self.selected_subtitle_track()
        return sub is not None and _is_styled_subtitle_codec(sub.codec)

    def needs_soft_sub_mkv(self) -> bool:
        """True when soft text subtitles should be remuxed into a titled MKV (all text subs in Direct VLC, ASS/SSA in URL)."""
        if not ALLOW_LOCAL_SUB_MKV_REMUX:
            return False
        if self.needs_soft_ass_mkv():
            return True
        if self.mode != "vlc":
            return False
        if self.is_static_direct() or self.uses_local_hdr:
            return False
        if self.s.subtitle_index is None or self.subtitle_burned_in():
            return False
        sub = self.selected_subtitle_track()
        return sub is None or sub.is_text

    def selected_audio_track(self) -> Optional[Track]:
        if not self.info or not self.info.audio:
            return None
        target = self.s.audio_index if self.s.audio_index is not None else self.default_audio
        return next((t for t in self.info.audio if t.index == target), self.info.audio[0])

    def selected_subtitle_track(self) -> Optional[Track]:
        if not self.info or self.s.subtitle_index is None:
            return None
        return next((t for t in self.info.subtitles if t.index == self.s.subtitle_index), None)

    def video_is_transcoded(self) -> bool:
        if self.uses_local_hdr:
            return False
        if self.dr_plan == "hdr_to_sdr_tonemap":
            return True
        if self.dr_plan == "hdr_direct" and (
            self.s.video_codec == "direct" or (self.video and self.video.is_dovi_only)
        ):
            return False
        return self.s.video_codec != "direct"

    def subtitle_burned_in(self) -> bool:
        if self.s.subtitle_index is None or not self.video_is_transcoded():
            return False
        if self.s.subtitle_mode == "soft":
            return False
        if self.s.subtitle_mode == "burn":
            return True
        sub = self.selected_subtitle_track()
        if sub is None:
            return False
        return (not sub.is_text) or (sub.codec or "").lower() in STYLED_SUBTITLE_CODECS

    def has_hls_text_subtitle(self) -> bool:
        """True when a subtitle is selected and can be delivered as HLS/sidecar WebVTT."""
        if self.s.subtitle_index is None or self.subtitle_burned_in():
            return False
        sub = self.selected_subtitle_track()
        return sub is None or sub.is_text

    def is_static_direct(self) -> bool:
        """True when progressive HTTP can serve the untouched raw container (static=true)."""
        if self.dr_plan in ("hdr_to_sdr_tonemap", "hdr_local_transcode", "sdr_unknown"):
            return False
        if self.s.video_codec != "direct" and not (self.video and self.video.is_dovi_only
                                                   and self.dr_plan == "hdr_direct"):
            return False
        if self.s.audio_codec != "direct":
            return False
        sub = self.selected_subtitle_track()
        if sub is not None and sub.is_external and self.mode not in ("vlc",):
            return False
        if self.s.audio_index is not None:
            if self.default_audio is None or self.s.audio_index != self.default_audio:
                return False
        return True

    def _apply_sdr_range_params(self, q: dict, eff_vcodec: Optional[str] = None) -> None:
        q["h264-rangetype"] = "SDR"
        q["hevc-rangetype"] = "SDR"
        q["av1-rangetype"] = "SDR"
        q["vp9-rangetype"] = "SDR"
        if eff_vcodec in ("h264", "hevc"):
            q[f"{eff_vcodec}-videobitdepth"] = "8"

    def _apply_direct_sdr_video_params(self, q: dict) -> None:
        q["h264-rangetype"] = "SDR"
        q["hevc-rangetype"] = "SDR"
        q["hevc-profile"] = "main,main10"
        q["hevc-videobitdepth"] = "10"
        q["hevc-codectag"] = "hvc1,dvh1"
        q["av1-rangetype"] = "SDR"
        q["av1-profile"] = "main"
        q["av1-videobitdepth"] = "10"
        q["vp9-rangetype"] = "SDR"

    def _apply_hdr_range_params(self, q: dict) -> None:
        q["hevc-rangetype"] = HDR_RANGE_TYPES_HEVC
        q["hevc-profile"] = "main,main10"
        q["hevc-videobitdepth"] = "10"
        q["hevc-codectag"] = "hvc1,dvh1"
        q["av1-rangetype"] = HDR_RANGE_TYPES_HEVC
        q["av1-profile"] = "main"
        q["av1-videobitdepth"] = "10"
        q["vp9-rangetype"] = HDR_RANGE_TYPES_VP9
        q["vp9-profile"] = "profile0,profile2"
        q["vp9-videobitdepth"] = "10"
        q["h264-rangetype"] = "SDR"

    def _stream_params(self, for_hls: bool) -> dict:
        q: dict = {"mediaSourceId": self.media_source_id, "deviceId": DEVICE_ID}
        mc = mode_constraints(self.mode, self.cast_device)
        direct_vcodecs = mc["direct_hls_vcodecs"] if for_hls else DIRECT_MKV_VIDEO_CODECS
        transcoded_h264 = False
        h264_level_target = 1080

        if self.dr_plan == "hdr_to_sdr_tonemap":
            # Case 2: Source is HDR, Option is SDR -> force Jellyfin transcode + tonemap to SDR.
            eff_vcodec = "h264" if self.s.video_codec == "direct" else self.s.video_codec
            if self.s.video_codec == "direct":
                w = min(self.video.width, 3840) if (self.video and self.video.width) else 3840
                h = min(self.video.height, 2160) if (self.video and self.video.height) else 2160
                vbit = min(max((self.video.bitrate if self.video and self.video.bitrate else 20_000_000),
                               12_000_000), 40_000_000)
                h264_level_target = h
            else:
                w, h = RESOLUTIONS[self.s.resolution]
                vbit = self.s.video_bitrate
                h264_level_target = h
            q["allowVideoStreamCopy"] = "false"
            q["videoCodec"] = eff_vcodec
            q["videoBitRate"] = vbit
            q["maxWidth"] = w
            q["maxHeight"] = h
            q["EnableTonemapping"] = "true"
            self._apply_sdr_range_params(q, eff_vcodec)
            transcoded_h264 = eff_vcodec == "h264"
        elif self.dr_plan == "hdr_direct" and (
            self.s.video_codec == "direct" or (self.video and self.video.is_dovi_only)
        ):
            # Case 4A: Source is HDR, Option is HDR, Direct stream-copy.
            q["allowVideoStreamCopy"] = "true"
            q["videoCodec"] = direct_vcodecs
            self._apply_hdr_range_params(q)
        elif self.s.video_codec == "direct":
            # Case 1 / Case 3 / unknown SDR with Direct video.
            q["allowVideoStreamCopy"] = "true"
            q["videoCodec"] = direct_vcodecs
            if self.s.dynamic_range == "sdr":
                q["EnableTonemapping"] = "true"
                self._apply_direct_sdr_video_params(q)
            else:
                self._apply_hdr_range_params(q)
        else:
            # Case 1 / Case 3 / unknown with transcoded SDR video on Jellyfin.
            w, h = RESOLUTIONS[self.s.resolution]
            q["allowVideoStreamCopy"] = "false"
            q["videoCodec"] = self.s.video_codec
            q["videoBitRate"] = self.s.video_bitrate
            q["maxWidth"] = w
            q["maxHeight"] = h
            if self.s.dynamic_range == "sdr" or not ALLOW_LOCAL_HDR_TRANSCODE:
                q["EnableTonemapping"] = "true"
                self._apply_sdr_range_params(q, self.s.video_codec)
            transcoded_h264 = self.s.video_codec == "h264"
            h264_level_target = h

        if for_hls and transcoded_h264 and self.mode in ("cast", "airplay"):
            q["h264-profile"] = "high,main,baseline"
            q["h264-level"] = "42" if h264_level_target <= 1080 else "51"

        if self.s.audio_codec == "direct":
            q["allowAudioStreamCopy"] = "true"
            if for_hls:
                q["audioCodec"] = mc["direct_hls_acodecs"]
                q["aac-audiochannels"] = "6"
                q["transcodingMaxAudioChannels"] = "6"
            else:
                q["audioCodec"] = DIRECT_MKV_AUDIO_CODECS
        else:
            eff_ch, _ = resolve_audio_channels(self.s.audio_codec, self.s.audio_channels)
            eff_ab = effective_audio_bitrate(self.s.audio_codec, self.s.audio_bitrate)
            q["allowAudioStreamCopy"] = "false"
            q["audioCodec"] = self.s.audio_codec
            q["audioBitRate"] = eff_ab
            q["audioChannels"] = eff_ch
            q["transcodingMaxAudioChannels"] = eff_ch
            if for_hls and self.s.audio_codec == "aac" and eff_ch > 2:
                q["aac-audiochannels"] = str(eff_ch)

        if self.s.audio_index is not None:
            q["audioStreamIndex"] = self.s.audio_index
        if self.s.subtitle_index is not None:
            q["subtitleStreamIndex"] = self.s.subtitle_index
            if self.subtitle_burned_in():
                q["subtitleMethod"] = "Encode"
            elif for_hls:
                sub = self.selected_subtitle_track()
                q["subtitleMethod"] = "Drop" if (sub is not None and not sub.is_text) else "Hls"
            else:
                q["subtitleMethod"] = "Embed"
        return q

    def progressive_url(self, start_secs: Optional[float] = None) -> str:
        if self.is_static_direct():
            return self.raw_static_url()
        q = {"static": "false", **self._stream_params(for_hls=False),
             "playSessionId": self.mkv_session, "api_key": self.api_key}
        eff_start = self.start_position_secs if start_secs is None else max(0.0, float(start_secs))
        if eff_start > 0:
            q["StartTimeTicks"] = int(round(eff_start * 10_000_000))
        return f"{self.base_url}{self.prefix}stream.mkv?{urllib.parse.urlencode(q)}"

    def progressive_url_no_subs(self, start_secs: Optional[float] = None) -> str:
        params = self._stream_params(for_hls=False)
        params.pop("subtitleStreamIndex", None)
        params["subtitleMethod"] = "Drop"
        q = {"static": "false", **params,
             "playSessionId": self.mkv_session, "api_key": self.api_key}
        eff_start = self.start_position_secs if start_secs is None else max(0.0, float(start_secs))
        if eff_start > 0:
            q["StartTimeTicks"] = int(round(eff_start * 10_000_000))
        return f"{self.base_url}{self.prefix}stream.mkv?{urllib.parse.urlencode(q)}"

    def effective_audio_channels(self) -> int:
        if self.s.audio_codec == "direct":
            return 6
        return resolve_audio_channels(self.s.audio_codec, self.s.audio_channels)[0]

    def uses_fmp4_hls(self) -> bool:
        eff_vcodec = ("h264" if (self.dr_plan == "hdr_to_sdr_tonemap" and self.s.video_codec == "direct")
                      else self.s.video_codec)
        return (self.dr_plan == "hdr_direct"
                or self.needs_soft_sub_mkv()
                or eff_vcodec in ("direct", "hevc")
                or self.s.audio_codec in ("direct", "opus", "eac3")
                or (self.s.audio_codec != "direct" and self.effective_audio_channels() > 2))

    def hls_master_url(self) -> str:
        use_fmp4 = self.uses_fmp4_hls()
        q = {**self._stream_params(for_hls=True), "playSessionId": self.hls_session,
             "segmentContainer": "mp4" if use_fmp4 else "ts",
             "api_key": self.api_key}
        return f"{self.base_url}{self.prefix}master.m3u8?{urllib.parse.urlencode(q)}"

    def upstream_for(self, path_and_query: str) -> str:
        sep = "&" if "?" in path_and_query else "?"
        return f"{self.base_url}{path_and_query}{sep}api_key={urllib.parse.quote(self.api_key)}"

    def is_reachable(self) -> bool:
        try:
            urllib.request.urlopen(f"{self.base_url}/System/Info/Public", timeout=5).close()
            return True
        except Exception:
            return False

    def stop_transcodes(self) -> None:
        if not self.api_key:
            return
        for session in (self.mkv_session, self.hls_session):
            q = urllib.parse.urlencode(
                {"deviceId": DEVICE_ID, "playSessionId": session, "api_key": self.api_key})
            req = urllib.request.Request(f"{self.base_url}/Videos/ActiveEncodings?{q}",
                                         headers=self.headers(), method="DELETE")
            try:
                urllib.request.urlopen(req, timeout=3).close()
            except Exception:
                pass


# ==========================================================================
# Live stats & disk-backed download-ahead buffers
# ==========================================================================
class RelayStats:
    """Tracks clients, bytes sent, and 100ms-bucketed throughput for live bitrate display."""

    def __init__(self):
        self._lock = threading.Lock()
        self.started_at = time.monotonic()
        self.active = 0
        self.requests = 0
        self.bytes_sent = 0
        self.peak_bps = 0
        self.clients: set = set()
        self._buckets: dict[int, int] = {}   # tenth_of_second -> bytes

    def reset_clock(self) -> None:
        with self._lock:
            self.started_at = time.monotonic()

    def begin(self, ip: str) -> None:
        with self._lock:
            self.active += 1
            self.requests += 1
            self.clients.add(ip)

    def end(self) -> None:
        with self._lock:
            self.active -= 1

    def sent(self, n: int) -> None:
        now = time.monotonic()
        tick = int(now * 10)
        cutoff = tick - 600
        with self._lock:
            self.bytes_sent += n
            self._buckets[tick] = self._buckets.get(tick, 0) + n
            if len(self._buckets) > 700:
                self._buckets = {t: b for t, b in self._buckets.items() if t >= cutoff}
            window_secs = min(3.0, max(0.5, now - self.started_at))
            win_ticks = int(round(window_secs * 10))
            win_bytes = sum(b for t, b in self._buckets.items() if tick - win_ticks < t <= tick)
            cur_bps = int(win_bytes * 8 / window_secs)
            if cur_bps > self.peak_bps:
                self.peak_bps = cur_bps

    def snapshot(self):
        with self._lock:
            return len(self.clients), self.active, self.requests, self.bytes_sent

    def bitrate_snapshot(self, history_seconds: int = 30):
        now = time.monotonic()
        tick = int(now * 10)
        history_seconds = max(1, min(60, history_seconds))
        with self._lock:
            elapsed = max(0.5, now - self.started_at)
            window_secs = min(3.0, elapsed)
            win_ticks = int(round(window_secs * 10))
            win_bytes = sum(b for t, b in self._buckets.items() if tick - win_ticks < t <= tick)
            now_bps = int(win_bytes * 8 / window_secs)
            if now_bps > self.peak_bps:
                self.peak_bps = now_bps
            avg_bps = int(self.bytes_sent * 8 / elapsed) if self.bytes_sent else 0
            history = []
            for sec_ago in range(history_seconds - 1, -1, -1):
                hi = tick - sec_ago * 10
                lo = hi - 10
                sec_bytes = sum(self._buckets.get(t, 0) for t in range(lo + 1, hi + 1))
                history.append(sec_bytes * 8)
            return now_bps, avg_bps, self.peak_bps, history


class _Stopped(Exception):
    pass


def cleanup_stale_session_caches(cache_dir: Path = CACHE_DIR) -> int:
    """Remove session-* cache directories whose owning PID is no longer alive."""
    if not cache_dir.is_dir():
        return 0
    removed = 0
    me = os.getpid()
    for entry in cache_dir.iterdir():
        if not entry.is_dir():
            continue
        m = re.match(r"^session-(\d+)-", entry.name)
        if not m:
            continue
        pid = int(m.group(1))
        if pid == me:
            continue
        alive = True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        except PermissionError:
            alive = True
        except OSError:
            alive = False
        if not alive:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def make_session_cache_dir() -> Path:
    d = CACHE_DIR / f"session-{os.getpid()}-{secrets.token_hex(4)}"
    d.mkdir(parents=True, exist_ok=True)
    try:
        d.chmod(0o700)
    except OSError:
        pass
    return d


def has_free_disk(path: Path) -> bool:
    try:
        return shutil.disk_usage(path).free >= MIN_FREE_DISK_BYTES
    except OSError:
        return True


class TokenBucket:
    """Thread-safe download rate limiter (0 bps = unlimited)."""

    def __init__(self, rate_bps: int):
        self._rate_Bps = (rate_bps / 8.0) if rate_bps > 0 else 0.0
        self._lock = threading.Lock()
        self._next = time.monotonic()

    def consume(self, n_bytes: int, stop_event: threading.Event) -> bool:
        if self._rate_Bps <= 0 or n_bytes <= 0:
            return not stop_event.is_set()
        with self._lock:
            now = time.monotonic()
            start = max(now - 0.25, self._next)
            self._next = start + (n_bytes / self._rate_Bps)
            target = self._next - 0.25
        while True:
            if stop_event.is_set():
                return False
            rem = target - time.monotonic()
            if rem <= 0:
                return True
            stop_event.wait(min(0.1, rem))


@dataclass
class BufferSnapshot:
    kind: str                        # "hls" | "file" | "local_hdr" | "idle"
    state: str
    progress: float                  # 0.0..1.0
    buffered_secs: Optional[float]
    total_secs: Optional[float]
    buffered_bytes: int
    total_bytes: Optional[int]
    ahead_secs: Optional[float]
    ahead_bytes: Optional[int]
    disk_bytes: int
    download_bps: int
    hits: int
    misses: int
    eta_secs: Optional[float] = None


def _parse_range(range_hdr: Optional[str], total: int) -> Optional[tuple[int, int, int]]:
    """Parse HTTP Range header -> (start, end, status 200/206), or None for 416."""
    if not range_hdr or not range_hdr.startswith("bytes=") or total <= 0:
        return 0, max(0, total - 1), 200
    spec = range_hdr[6:].split(",", 1)[0].strip()
    m = re.match(r"^(\d*)-(\d*)$", spec)
    if not m or (not m.group(1) and not m.group(2)):
        return 0, total - 1, 200
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else total - 1
    else:
        suffix = int(m.group(2))
        if suffix <= 0:
            return None
        start = max(0, total - suffix)
        end = total - 1
    if start >= total or start > end:
        return None
    return start, min(end, total - 1), 206


def _parse_growing_range(range_hdr: str) -> Optional[tuple[int, Optional[int]]]:
    """Strictly parse Range: bytes=<start>-<opt_end> for in-progress MKVs; None rejects (416)."""
    raw = (range_hdr or "").strip()
    if not raw.lower().startswith("bytes="):
        return None
    spec = raw[6:].strip()
    if not spec or "," in spec:
        return None
    m = re.match(r"^(\d+)-(\d*)$", spec)
    if not m:
        return None
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else None
    if start < 0 or (end is not None and end < start):
        return None
    return (start, end)


def _open_upstream(url: str, headers: dict, range_start: Optional[int] = None,
                   range_end: Optional[int] = None, timeout: float = UPSTREAM_TIMEOUT):
    hdrs = dict(headers)
    if range_start is not None:
        hdrs["Range"] = f"bytes={range_start}-{'' if range_end is None else range_end}"
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    return urllib.request.urlopen(req, timeout=timeout)


class PersistentHttpClient:
    """Single-thread HTTP/1.1 keep-alive client for sequential segment downloads."""

    def __init__(self):
        self._conn: Optional[http.client.HTTPConnection] = None
        self._key: Optional[tuple[str, str]] = None
        self._ssl_ctx = ssl.create_default_context()

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None
            self._key = None

    def _connect(self, scheme: str, netloc: str, timeout: float) -> http.client.HTTPConnection:
        key = (scheme, netloc)
        if self._conn is not None and self._key == key and self._conn.sock is not None:
            return self._conn
        self.close()
        if scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                netloc, timeout=timeout, context=self._ssl_ctx
            )
        else:
            conn = http.client.HTTPConnection(netloc, timeout=timeout)
        self._conn = conn
        self._key = key
        return conn

    def open(self, url: str, headers: dict, timeout: float = UPSTREAM_TIMEOUT) -> http.client.HTTPResponse:
        cur_url = url
        for _ in range(6):
            parts = urllib.parse.urlsplit(cur_url)
            scheme = parts.scheme.lower()
            netloc = parts.netloc
            target = parts.path or "/"
            if parts.query:
                target = f"{target}?{parts.query}"
            req_headers = {"Connection": "keep-alive", "User-Agent": f"{APP_NAME}/{VERSION}", **headers}

            resp: Optional[http.client.HTTPResponse] = None
            for attempt in range(2):
                reusing = (
                    self._conn is not None
                    and self._key == (scheme, netloc)
                    and self._conn.sock is not None
                )
                conn = self._connect(scheme, netloc, timeout)
                try:
                    conn.request("GET", target, headers=req_headers)
                    resp = conn.getresponse()
                    break
                except (http.client.HTTPException, ConnectionError, OSError):
                    self.close()
                    if not reusing or attempt == 1:
                        raise
            assert resp is not None

            if resp.status in (301, 302, 303, 307, 308):
                loc = resp.getheader("Location")
                with contextlib.suppress(Exception):
                    resp.read()
                if resp.will_close:
                    self.close()
                if loc:
                    cur_url = urllib.parse.urljoin(cur_url, loc)
                    continue
            if resp.status >= 400:
                body = b""
                with contextlib.suppress(Exception):
                    body = resp.read(4096)
                if resp.will_close:
                    self.close()
                raise urllib.error.HTTPError(
                    cur_url, resp.status, resp.reason, resp.headers, io.BytesIO(body)
                )
            return resp
        raise urllib.error.URLError("too many redirects")


class DiskHlsBuffer:
    """
    Single-worker sequential HLS segment cache on MacBook disk.
    Downloads Jellyfin VOD segments in order (keeping Jellyfin's transcoder
    continuous without restarts), serves rewinds straight from SSD, prioritizes
    forward seeks, and releases Jellyfin transcodes once 100% cached.
    """

    def __init__(self, src: JellyfinSource, cache_dir: Path, log,
                 start_position_secs: float = 0.0):
        self.src = src
        self.cache_dir = cache_dir
        self.log = log
        self.start_position_secs = max(0.0, float(start_position_secs or 0.0))
        self.start_idx = 0
        self.has_served_segment = False
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.segments: list[dict] = []
        self.init: Optional[dict] = None
        self.master_bytes: Optional[bytes] = None
        self.master_nosub_bytes: Optional[bytes] = None
        self.index_bytes: Optional[bytes] = None
        self._raw_index_lines: list[str] = []
        self._raw_index_header: list[str] = []
        self.first_ts_pts: Optional[int] = None
        self._ts_pts_probed: bool = False
        self.ready = False
        self.failed: Optional[str] = None
        self.unusable = False
        self.cursor = 0
        self.playback_idx = 0
        self.waiters: dict[int, int] = {}
        self.init_waiters = 0
        self.last_miss: Optional[int] = None
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.started = False
        self.complete = False
        self.state = "Initializing"
        self.hits = 0
        self.misses = 0
        self.upstream_stats = RelayStats()
        self.bucket = TokenBucket(src.s.download_limit_bps)
        self._http = PersistentHttpClient()
        self.total_secs = 0.0
        self.t0 = time.monotonic()

    def start(self) -> None:
        with self.lock:
            if self.started or self.stop_event.is_set():
                return
            self.started = True
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.upstream_stats.reset_clock()
            self.t0 = time.monotonic()
            self.thread = threading.Thread(target=self._run, name="hls-buffer", daemon=True)
            self.thread.start()

    def _run(self) -> None:
        try:
            backoffs = (1, 2, 4, 8, 8)
            last_err = ""
            for attempt, delay in enumerate(backoffs):
                if self.stop_event.is_set():
                    return
                try:
                    self._init_manifest()
                    break
                except _Stopped:
                    return
                except Exception as e:
                    last_err = _short_error(e)
                    if attempt + 1 < len(backoffs):
                        self.stop_event.wait(delay)
            else:
                with self.cond:
                    self.failed = last_err or "manifest fetch failed"
                    self.state = "Error"
                    self.cond.notify_all()
                self.log(f"WARNING Disk buffer: couldn't load HLS playlist: {self.failed}")
                return

            if self.unusable or self.stop_event.is_set():
                with self.cond:
                    self.cond.notify_all()
                return
            self._prefetch_loop()
        finally:
            self._http.close()

    def _fetch_text(self, url: str) -> str:
        resp = self._http.open(url, self.src.headers(), timeout=UPSTREAM_TIMEOUT)
        try:
            data = resp.read()
            if resp.will_close:
                self._http.close()
            return data.decode("utf-8", errors="replace")
        except BaseException:
            self._http.close()
            raise

    def _init_manifest(self) -> None:
        master_url = self.src.hls_master_url()
        master_txt = self._fetch_text(master_url)
        lines = master_txt.splitlines()

        variants: list[tuple[int, int, str, str]] = []
        i = 0
        while i < len(lines):
            if lines[i].startswith("#EXT-X-STREAM-INF:"):
                j = i + 1
                while j < len(lines) and (not lines[j].strip() or lines[j].startswith("#")):
                    j += 1
                if j < len(lines):
                    variants.append((i, j, lines[i], lines[j].strip()))
                    i = j + 1
                    continue
            i += 1
        if not variants:
            raise RuntimeError("master playlist contained no variant stream")

        chosen = variants[0]
        if self.src.dr_plan == "hdr_direct":
            for v in variants:
                if "VIDEO-RANGE=PQ" in v[2].upper() or "VIDEO-RANGE=HLG" in v[2].upper():
                    chosen = v
                    break

        drop_indices: set[int] = set()
        for inf_i, uri_i, _, _ in variants:
            if (inf_i, uri_i) != (chosen[0], chosen[1]):
                drop_indices.add(inf_i)
                drop_indices.add(uri_i)

        master_out: list[str] = []
        for idx, line in enumerate(lines):
            if idx in drop_indices:
                continue
            if idx == chosen[1]:
                master_out.append("cached-hls/index.m3u8")
            else:
                master_out.append(line)
        raw_master = strip_api_key("\n".join(master_out) + "\n")
        sub_track = self.src.selected_subtitle_track()
        fallback_name = (f"Subtitle #{self.src.s.subtitle_index}"
                         if self.src.s.subtitle_index is not None else "Subtitles")
        master_bytes = ensure_hls_master_subtitles(
            raw_master, sub_track,
            expect_sub=self.src.has_hls_text_subtitle(),
            strip_subs=False, fallback_name=fallback_name,
        ).encode("utf-8")
        master_nosub_bytes = ensure_hls_master_subtitles(
            raw_master, sub_track,
            expect_sub=False, strip_subs=True,
        ).encode("utf-8")
        if sub_track is not None and not sub_track.is_text and not self.src.subtitle_burned_in():
            self.log(f"INFO bitmap subtitle #{sub_track.index} ({sub_track.codec or 'image'}) "
                     "can't be sent over HLS; skipped (use Direct/Live MKV in VLC)")

        variant_url = urllib.parse.urljoin(master_url, chosen[3])
        variant_txt = self._fetch_text(variant_url)
        if "#EXT-X-ENDLIST" not in variant_txt:
            with self.cond:
                self.unusable = True
                self.state = "Live fallback"
                self.cond.notify_all()
            self.log("Disk buffer: upstream playlist isn't VOD - using live proxy")
            return

        init_entry: Optional[dict] = None
        segments: list[dict] = []
        out_lines: list[str] = []
        cur_dur = 4.0
        for raw_line in variant_txt.splitlines():
            line = raw_line.strip()
            if line.startswith("#EXT-X-MAP:"):
                m = re.search(r'URI="([^"]+)"', raw_line)
                if m:
                    raw_map_uri = m.group(1)
                    suf = Path(urllib.parse.urlsplit(raw_map_uri).path).suffix or ".mp4"
                    init_name = f"init{suf}"
                    init_entry = {
                        "name": init_name,
                        "url": urllib.parse.urljoin(variant_url, raw_map_uri),
                        "path": self.cache_dir / init_name,
                        "state": 0,
                        "size": 0,
                    }
                    replaced = raw_line[:m.start(1)] + init_name + raw_line[m.end(1):]
                    out_lines.append(replaced)
                    continue
                out_lines.append(raw_line)
                continue
            if line.startswith("#EXTINF:"):
                try:
                    cur_dur = float(line[8:].split(",", 1)[0].strip())
                except ValueError:
                    cur_dur = 4.0
                out_lines.append(raw_line)
                continue
            if not line or line.startswith("#"):
                out_lines.append(raw_line)
                continue
            seg_i = len(segments)
            suf = Path(urllib.parse.urlsplit(line).path).suffix or ".ts"
            seg_name = f"seg_{seg_i:05d}{suf}"
            segments.append({
                "name": seg_name,
                "url": urllib.parse.urljoin(variant_url, line),
                "dur": cur_dur,
                "path": self.cache_dir / seg_name,
                "state": 0,
                "size": 0,
            })
            out_lines.append(seg_name)

        if not segments:
            raise RuntimeError("variant playlist contained no segments")

        raw_index_lines = list(out_lines)
        raw_index_header: list[str] = []
        for ln in raw_index_lines:
            st = ln.strip()
            if st.startswith("#EXTINF:") or (st and not st.startswith("#")):
                break
            raw_index_header.append(ln)

        start_idx = 0
        if self.start_position_secs > 0:
            cum = 0.0
            for idx_s, seg in enumerate(segments):
                cum += seg["dur"]
                start_idx = idx_s
                if cum > self.start_position_secs:
                    break
            start_tag = f"#EXT-X-START:TIME-OFFSET={self.start_position_secs:.3f},PRECISE=YES"
            if out_lines and out_lines[0].strip() == "#EXTM3U":
                out_lines.insert(1, start_tag)
            else:
                out_lines.insert(0, start_tag)

        index_bytes = strip_api_key("\n".join(out_lines) + "\n").encode("utf-8")
        total_secs = sum(s["dur"] for s in segments)
        with self.cond:
            self.master_bytes = master_bytes
            self.master_nosub_bytes = master_nosub_bytes
            self.index_bytes = index_bytes
            self._raw_index_lines = raw_index_lines
            self._raw_index_header = raw_index_header
            self.init = init_entry
            self.segments = segments
            self.start_idx = start_idx
            self.cursor = start_idx
            self.playback_idx = start_idx
            self.total_secs = total_secs
            self.ready = True
            self.state = "Buffering"
            self.t0 = time.monotonic()
            self.cond.notify_all()
        self.log(f"Disk buffer: HLS ready ({len(segments)} segments, {fmt_duration(total_secs)})")

    def _download(self, url: str, path: Path) -> int:
        part = path.with_suffix(path.suffix + ".part")
        total = 0
        try:
            resp = self._http.open(url, self.src.headers(), timeout=UPSTREAM_TIMEOUT)
            with part.open("wb") as f:
                while True:
                    if self.stop_event.is_set():
                        raise _Stopped()
                    chunk = resp.read(CHUNK)
                    if not chunk:
                        break
                    if not self.bucket.consume(len(chunk), self.stop_event):
                        raise _Stopped()
                    f.write(chunk)
                    total += len(chunk)
                    self.upstream_stats.sent(len(chunk))
            if resp.will_close:
                self._http.close()
            os.replace(part, path)
            return total
        except BaseException:
            self._http.close()
            try:
                part.unlink()
            except OSError:
                pass
            raise

    def _has_active_waiter_locked(self) -> bool:
        if self.init and self.init["state"] == 0 and self.init_waiters > 0:
            return True
        return any(cnt > 0 and self.segments[idx]["state"] == 0
                   for idx, cnt in self.waiters.items())

    def _next_locked(self):
        if self.init and self.init["state"] == 0:
            return "init"
        waiting = [idx for idx, cnt in self.waiters.items()
                   if cnt > 0 and self.segments[idx]["state"] == 0]
        if waiting:
            w = (self.last_miss if (self.last_miss is not None and self.last_miss in waiting)
                 else min(waiting))
            if 0 <= w - self.cursor <= 2:
                for i in range(self.cursor, w + 1):
                    if self.segments[i]["state"] == 0:
                        return i
            self.cursor = w
            return w
        n = len(self.segments)
        for i in range(self.cursor, n):
            if self.segments[i]["state"] == 0:
                return i
        for i in range(0, min(self.cursor, n)):
            if self.segments[i]["state"] == 0:
                return i
        return None

    def _ahead_secs_locked(self) -> float:
        total = 0.0
        for i in range(self.playback_idx, len(self.segments)):
            if self.segments[i]["state"] != 1:
                break
            total += self.segments[i]["dur"]
        return total

    def _prefetch_loop(self) -> None:
        last_pause_state = ""
        while not self.stop_event.is_set():
            with self.cond:
                nxt = self._next_locked()
                if nxt is None:
                    self.complete = True
                    self.state = "Complete"
                    cached_n = sum(1 for s in self.segments if s["state"] == 1)
                    total_n = len(self.segments)
                    disk = sum(s["size"] for s in self.segments) + (self.init["size"] if self.init else 0)
                    elapsed = time.monotonic() - self.t0
                    self.cond.notify_all()
                    break

                if not self._has_active_waiter_locked():
                    cap = self.src.s.buffer_ahead_mins * 60
                    ahead = self._ahead_secs_locked()
                    if cap > 0 and ahead >= cap:
                        self.state = "Paused (buffer full)"
                        if last_pause_state != self.state:
                            last_pause_state = self.state
                            self.log(f"Disk buffer: {self.state}")
                        self.cond.wait(1.0)
                        continue
                    if not has_free_disk(self.cache_dir):
                        self.state = "Paused (low disk)"
                        if last_pause_state != self.state:
                            last_pause_state = self.state
                            self.log("WARNING Disk buffer: Paused (low disk space < 1 GB)")
                        self.cond.wait(1.0)
                        continue

                last_pause_state = ""
                self.state = "Buffering"
                entry = self.init if nxt == "init" else self.segments[nxt]
                url, path, label = entry["url"], entry["path"], entry["name"]

            backoffs = (1, 2, 4, 8)
            size = 0
            err_msg = ""
            ok = False
            for attempt in range(len(backoffs) + 1):
                if self.stop_event.is_set():
                    return
                try:
                    size = self._download(url, path)
                    ok = True
                    break
                except _Stopped:
                    return
                except urllib.error.HTTPError as e:
                    err_msg = f"HTTP {e.code}"
                    if e.code < 500 or attempt >= len(backoffs):
                        break
                    self.stop_event.wait(backoffs[attempt])
                except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
                    err_msg = _short_error(e)
                    if attempt >= len(backoffs):
                        break
                    self.stop_event.wait(backoffs[attempt])

            with self.cond:
                if ok:
                    entry["state"] = 1
                    entry["size"] = size
                    if isinstance(nxt, int):
                        self.cursor = nxt + 1
                        if nxt == 0 and not self._ts_pts_probed and str(entry["name"]).lower().endswith(".ts"):
                            self._ts_pts_probed = True
                            with contextlib.suppress(OSError):
                                with entry["path"].open("rb") as tf:
                                    pts = detect_mpegts_start_pts(tf.read(131072))
                                if pts is not None:
                                    self.first_ts_pts = pts
                    self.cond.notify_all()
                else:
                    entry["state"] = -1
                    self.cond.notify_all()
                    self.log(f"WARNING Disk buffer: failed to download {label} ({err_msg})")
        else:
            return

        self.log(f"Disk buffer complete: {cached_n}/{total_n} segments "
                 f"({fmt_bytes(disk)}) in {elapsed:.1f}s - released Jellyfin transcode")
        self.src.stop_transcodes()

    def segment_at_time(self, secs: float) -> tuple[int, float]:
        """Return (segment_index, segment_start_secs) with segment_start_secs <= secs."""
        target = max(0.0, float(secs or 0.0))
        with self.cond:
            if not self.segments or target <= 0.0:
                return (0, 0.0)
            cum = 0.0
            for idx, seg in enumerate(self.segments):
                dur = float(seg["dur"])
                if cum + dur > target:
                    return (idx, cum)
                cum += dur
            last_idx = len(self.segments) - 1
            return (last_idx, max(0.0, cum - float(self.segments[last_idx]["dur"])))

    def raw_index_bytes(self, from_idx: int = 0) -> Optional[bytes]:
        """Render a clean VOD playlist without #EXT-X-START starting at from_idx."""
        with self.cond:
            if not self.segments:
                return None
            idx = max(0, min(int(from_idx), len(self.segments) - 1))
            if idx == 0 and self._raw_index_lines:
                return strip_api_key("\n".join(self._raw_index_lines) + "\n").encode("utf-8")
            hdr: list[str] = []
            saw_seq = False
            for ln in self._raw_index_header:
                if ln.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                    hdr.append(f"#EXT-X-MEDIA-SEQUENCE:{idx}")
                    saw_seq = True
                else:
                    hdr.append(ln)
            if not saw_seq:
                ins = 1 if (hdr and hdr[0].strip() == "#EXTM3U") else 0
                hdr.insert(ins, f"#EXT-X-MEDIA-SEQUENCE:{idx}")
            body: list[str] = []
            for seg in self.segments[idx:]:
                body.append(f"#EXTINF:{seg['dur']:.3f},")
                body.append(seg["name"])
            body.append("#EXT-X-ENDLIST")
            return strip_api_key("\n".join(hdr + body) + "\n").encode("utf-8")

    def get_mpegts_start_pts(self, timeout: float = 8.0) -> int:
        """Return segment 0's 90kHz start PTS for MPEG-TS HLS, or 0 for fMP4/unknown."""
        if not self.wait_ready(timeout=min(timeout, 5.0)):
            return 0
        deadline = time.monotonic() + timeout
        with self.cond:
            if self.init is not None or not self.segments:
                return 0
            seg0 = self.segments[0]
            if not str(seg0["name"]).lower().endswith(".ts"):
                return 0
            if self._ts_pts_probed:
                return int(self.first_ts_pts or 0)
            if seg0["state"] == -1:
                seg0["state"] = 0
            self.waiters[0] = self.waiters.get(0, 0) + 1
            self.cond.notify_all()
            try:
                while seg0["state"] == 0 and not self._ts_pts_probed and not self.stop_event.is_set():
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self.cond.wait(min(0.25, rem))
                if not self._ts_pts_probed and seg0["state"] == 1:
                    self._ts_pts_probed = True
                    with contextlib.suppress(OSError):
                        with seg0["path"].open("rb") as tf:
                            pts = detect_mpegts_start_pts(tf.read(131072))
                        if pts is not None:
                            self.first_ts_pts = pts
                return int(self.first_ts_pts or 0)
            finally:
                cnt = self.waiters.get(0, 0)
                if cnt <= 1:
                    self.waiters.pop(0, None)
                else:
                    self.waiters[0] = cnt - 1

    def wait_ready(self, timeout: float = 30.0) -> bool:
        deadline = time.monotonic() + timeout
        with self.cond:
            while not (self.ready or self.failed or self.unusable or self.stop_event.is_set()):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return False
                self.cond.wait(min(0.25, rem))
            return self.ready and not self.failed and not self.unusable

    def wait_buffered_secs(self, target_secs: float, timeout: float = 120.0,
                           stop_event: Optional[threading.Event] = None,
                           progress_cb=None) -> tuple[bool, float]:
        """Wait until at least target_secs (capped to clip length) are buffered contiguously from seg 0."""
        deadline = time.monotonic() + timeout
        if progress_cb is not None:
            progress_cb(0.0, float(target_secs))
        last_reported = -1
        while True:
            rem = deadline - time.monotonic()
            if stop_event is not None and stop_event.is_set():
                return False, 0.0
            with self.cond:
                if self.failed or self.unusable or self.stop_event.is_set():
                    return False, 0.0
                if not self.ready:
                    if rem <= 0:
                        return False, 0.0
                    self.cond.wait(min(0.25, rem))
                    continue
                rem_secs = sum(s["dur"] for s in self.segments[self.start_idx:])
                eff_target = min(float(target_secs), rem_secs) if rem_secs > 0 else float(target_secs)
                cap_s = self.src.s.buffer_ahead_mins * 60
                if cap_s > 0:
                    eff_target = min(eff_target, float(cap_s))
                init_ok = self.init is None or self.init["state"] == 1
                contiguous = 0.0
                for seg in self.segments[self.start_idx:]:
                    if seg["state"] != 1:
                        break
                    contiguous += seg["dur"]
                done = (init_ok and contiguous >= eff_target) or self.complete
            if progress_cb is not None:
                cur_int = int(contiguous)
                if cur_int != last_reported or done:
                    last_reported = cur_int
                    progress_cb(contiguous, eff_target)
            if done:
                return True, contiguous
            if rem <= 0:
                return False, contiguous
            with self.cond:
                self.cond.wait(min(0.25, max(0.05, deadline - time.monotonic())))

    def get_segment(self, name: str, timeout: float = 90.0) -> Optional[Path]:
        if not self.wait_ready(timeout=min(30.0, timeout)):
            return None
        deadline = time.monotonic() + timeout
        with self.cond:
            if self.init and name == self.init["name"]:
                if self.init["state"] == 1:
                    self.hits += 1
                    self.cond.notify_all()
                    return self.init["path"]
                if self.init["state"] == -1:
                    self.init["state"] = 0
                self.misses += 1
                self.init_waiters += 1
                self.cond.notify_all()
                try:
                    while self.init["state"] == 0 and not self.stop_event.is_set():
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            return None
                        self.cond.wait(min(0.25, rem))
                    return self.init["path"] if self.init["state"] == 1 else None
                finally:
                    self.init_waiters = max(0, self.init_waiters - 1)

            m = re.match(r"^seg_(\d+)\.[^/\\]+$", name)
            if not m:
                raise KeyError(name)
            idx = int(m.group(1))
            if not (0 <= idx < len(self.segments)) or self.segments[idx]["name"] != name:
                raise KeyError(name)
            seg = self.segments[idx]
            self.playback_idx = idx
            self.has_served_segment = True
            if seg["state"] == 1:
                self.hits += 1
                self.cond.notify_all()
                return seg["path"]
            if seg["state"] == -1:
                seg["state"] = 0
            self.misses += 1
            self.waiters[idx] = self.waiters.get(idx, 0) + 1
            self.last_miss = idx
            self.cond.notify_all()
            try:
                while seg["state"] == 0 and not self.stop_event.is_set():
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return None
                    self.cond.wait(min(0.25, rem))
                return seg["path"] if seg["state"] == 1 else None
            finally:
                rem_w = self.waiters.get(idx, 1) - 1
                if rem_w <= 0:
                    self.waiters.pop(idx, None)
                else:
                    self.waiters[idx] = rem_w

    def snapshot(self) -> BufferSnapshot:
        with self.lock:
            total_n = len(self.segments)
            buffered_secs = sum(s["dur"] for s in self.segments if s["state"] == 1)
            disk_bytes = (sum(s["size"] for s in self.segments if s["state"] == 1)
                          + (self.init["size"] if self.init and self.init["state"] == 1 else 0))
            progress = (buffered_secs / self.total_secs) if self.total_secs > 0 else (
                (sum(1 for s in self.segments if s["state"] == 1) / total_n) if total_n else 0.0
            )
            ahead_secs = self._ahead_secs_locked() if self.ready else None
            state = self.state
            total_secs = self.total_secs if self.ready else None
            hits, misses = self.hits, self.misses
        dl_bps = self.upstream_stats.bitrate_snapshot(5)[0] if not self.complete else 0
        eta: Optional[float] = None
        if (state == "Buffering" and dl_bps > 0 and buffered_secs >= 4.0
                and disk_bytes > 0 and total_secs and total_secs > buffered_secs):
            cap_s = self.src.s.buffer_ahead_mins * 60
            rem_s = (max(0.0, cap_s - (ahead_secs or 0.0)) if cap_s > 0
                     else max(0.0, total_secs - buffered_secs))
            rem_b = disk_bytes * (rem_s / buffered_secs)
            if rem_b > 0:
                eta = (rem_b * 8.0) / dl_bps
        return BufferSnapshot(
            kind="hls", state=state, progress=min(1.0, max(0.0, progress)),
            buffered_secs=buffered_secs if total_secs is not None else None,
            total_secs=total_secs, buffered_bytes=disk_bytes, total_bytes=None,
            ahead_secs=ahead_secs, ahead_bytes=None, disk_bytes=disk_bytes,
            download_bps=dl_bps, hits=hits, misses=misses, eta_secs=eta,
        )

    def playback_position_secs(self) -> Optional[float]:
        with self.lock:
            if not (self.ready and self.has_served_segment and self.segments):
                return None
            idx = max(0, min(self.playback_idx, len(self.segments)))
            return sum(s["dur"] for s in self.segments[:idx])

    def stop(self) -> None:
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=3.0)


class DiskFileBuffer:
    """
    Range-aware sparse file cache on MacBook disk for Direct Play static MKV.
    Uses 256 KiB blocks, a single continuous sequential downloader keyed to
    focus_block (wrapping to 0 after EOF), and refcounted positional I/O.
    """

    def __init__(self, src: JellyfinSource, cache_dir: Path, log,
                 start_position_secs: float = 0.0):
        self.src = src
        self.cache_dir = cache_dir
        self.log = log
        self.start_position_secs = max(0.0, float(start_position_secs or 0.0))
        self.start_idx = 0
        self.has_served_segment = False
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.ready_event = threading.Event()
        self.stop_event = threading.Event()
        self.started = False
        self.supported = False
        self.complete = False
        self.error: Optional[str] = None
        self.state = "Initializing"
        self.total_size = 0
        self.content_type = "video/x-matroska"
        self.nblocks = 0
        self.have = bytearray()
        self.cached_blocks = 0
        self.disk_bytes = 0
        self.focus_block = 0
        self.waiters = 0
        self.waiting_blocks: dict[int, int] = {}
        self.last_miss_block: Optional[int] = None
        self.hits = 0
        self.misses = 0
        self.upstream_stats = RelayStats()
        self.bucket = TokenBucket(src.s.download_limit_bps)
        self.thread: Optional[threading.Thread] = None
        self._fd: Optional[int] = None
        self._fd_users = 0
        self._closing = False
        self.t0 = time.monotonic()

    @contextlib.contextmanager
    def _use_fd(self):
        with self.lock:
            if self._closing or self._fd is None:
                raise _Stopped()
            self._fd_users += 1
            fd = self._fd
        try:
            yield fd
        finally:
            to_close = None
            with self.lock:
                self._fd_users -= 1
                if self._closing and self._fd_users == 0 and self._fd is not None:
                    to_close = self._fd
                    self._fd = None
            if to_close is not None:
                try:
                    os.close(to_close)
                except OSError:
                    pass

    def _close_fd(self) -> None:
        to_close = None
        with self.lock:
            self._closing = True
            if self._fd_users == 0 and self._fd is not None:
                to_close = self._fd
                self._fd = None
        if to_close is not None:
            try:
                os.close(to_close)
            except OSError:
                pass

    def start(self) -> None:
        with self.lock:
            if self.started or self.stop_event.is_set():
                return
            self.started = True
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self.upstream_stats.reset_clock()
            self.t0 = time.monotonic()
            self.thread = threading.Thread(target=self._run, name="file-buffer", daemon=True)
            self.thread.start()

    def _probe_upstream(self) -> tuple[Optional[int], str, bool]:
        url = self.src.raw_static_url()
        hdrs = self.src.headers()
        total: Optional[int] = None
        ctype = "video/x-matroska"
        ranged = False
        try:
            req = urllib.request.Request(url, headers=hdrs, method="HEAD")
            with urllib.request.urlopen(req, timeout=15) as r:
                cl = r.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > 0:
                    total = int(cl)
                ct = r.headers.get("Content-Type")
                if ct:
                    ctype = ct
                ar = r.headers.get("Accept-Ranges", "")
                ranged = "bytes" in ar.lower()
        except Exception:
            pass
        if not (total and ranged):
            try:
                with _open_upstream(url, hdrs, range_start=0, range_end=0, timeout=15) as r:
                    ct = r.headers.get("Content-Type")
                    if ct:
                        ctype = ct
                    if r.status == 206:
                        cr = r.headers.get("Content-Range", "")
                        m = re.match(r"^bytes\s+\d+-\d+/(\d+)$", cr.strip())
                        if m and int(m.group(1)) > 0:
                            total = int(m.group(1))
                            ranged = True
            except Exception:
                pass
        return total, ctype, ranged

    def _block_len(self, b: int) -> int:
        return min(FILE_BLOCK, self.total_size - b * FILE_BLOCK)

    def _cap_bytes(self) -> int:
        mins = self.src.s.buffer_ahead_mins
        if mins <= 0:
            return 0
        if self.src.info and self.src.info.runtime_seconds and self.src.info.runtime_seconds > 0:
            est_bps = (self.total_size * 8.0) / self.src.info.runtime_seconds
        elif self.src.video and self.src.video.bitrate:
            est_bps = float(self.src.video.bitrate)
        else:
            est_bps = 20_000_000.0
        return int(mins * 60.0 * est_bps / 8.0)

    def _ahead_bytes_locked(self) -> int:
        if not self.nblocks:
            return 0
        first_zero = self.have.find(0, self.focus_block)
        end_block = self.nblocks if first_zero == -1 else first_zero
        if end_block <= self.focus_block:
            return 0
        end_byte = min(self.total_size, end_block * FILE_BLOCK)
        return max(0, end_byte - self.focus_block * FILE_BLOCK)

    def _run(self) -> None:
        total, ctype, ranged = self._probe_upstream()
        if not (total and ranged):
            with self.cond:
                self.supported = False
                self.state = "Live fallback"
                self.ready_event.set()
                self.cond.notify_all()
            self.log("Disk buffer: Jellyfin didn't allow byte ranges - using live proxy")
            return

        media_path = self.cache_dir / "media.bin"
        try:
            fd = os.open(str(media_path), os.O_RDWR | os.O_CREAT, 0o600)
            os.ftruncate(fd, total)
        except OSError as e:
            with self.cond:
                self.supported = False
                self.error = str(e)
                self.state = "Error"
                self.ready_event.set()
                self.cond.notify_all()
            self.log(f"WARNING Disk buffer: couldn't create cache file: {e}")
            return

        with self.cond:
            self._fd = fd
            self.total_size = total
            self.content_type = ctype
            self.nblocks = (total + FILE_BLOCK - 1) // FILE_BLOCK
            self.have = bytearray(self.nblocks)
            self.supported = True
            self.state = "Buffering"
            self.t0 = time.monotonic()
            self.ready_event.set()
            self.cond.notify_all()
        self.log(f"Disk buffer: caching {fmt_bytes(total)} file")

        self._download_loop()

    def _download_loop(self) -> None:
        url = self.src.raw_static_url()
        hdrs = self.src.headers()
        resp = None
        resp_block = -1
        consec_err = 0
        last_pause_state = ""

        def close_resp():
            nonlocal resp, resp_block
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
                resp = None
            resp_block = -1

        try:
            while not self.stop_event.is_set():
                with self.cond:
                    waiting = [b for b, cnt in self.waiting_blocks.items()
                               if cnt > 0 and self.have[b] == 0]
                    if waiting:
                        target = (self.last_miss_block
                                  if (self.last_miss_block is not None and self.last_miss_block in waiting)
                                  else min(waiting))
                    else:
                        target = self.have.find(0, self.focus_block)
                        if target == -1:
                            target = self.have.find(0)
                    if target == -1:
                        self.complete = True
                        self.state = "Complete"
                        elapsed = time.monotonic() - self.t0
                        self.cond.notify_all()
                        close_resp()
                        self.log(f"Disk buffer complete: {fmt_bytes(self.total_size)} in {elapsed:.1f}s")
                        return

                    if self.waiters == 0:
                        cap_b = self._cap_bytes()
                        if cap_b > 0 and self._ahead_bytes_locked() >= cap_b:
                            close_resp()
                            self.state = "Paused (buffer full)"
                            if last_pause_state != self.state:
                                last_pause_state = self.state
                                self.log(f"Disk buffer: {self.state}")
                            self.cond.wait(1.0)
                            continue
                        if not has_free_disk(self.cache_dir):
                            close_resp()
                            self.state = "Paused (low disk)"
                            if last_pause_state != self.state:
                                last_pause_state = self.state
                                self.log("WARNING Disk buffer: Paused (low disk space < 1 GB)")
                            self.cond.wait(1.0)
                            continue

                    last_pause_state = ""
                    self.state = "Buffering"

                blen = self._block_len(target)
                try:
                    if resp is None or resp_block != target:
                        close_resp()
                        resp = _open_upstream(url, hdrs, range_start=target * FILE_BLOCK,
                                              timeout=UPSTREAM_TIMEOUT)
                        if resp.status != 206:
                            raise RuntimeError(f"expected HTTP 206, got {resp.status}")
                        resp_block = target

                    buf = bytearray()
                    remaining = blen
                    while remaining > 0:
                        if self.stop_event.is_set():
                            raise _Stopped()
                        piece = resp.read(min(CHUNK, remaining))
                        if not piece:
                            raise EOFError("short read from upstream")
                        if not self.bucket.consume(len(piece), self.stop_event):
                            raise _Stopped()
                        buf.extend(piece)
                        remaining -= len(piece)
                        self.upstream_stats.sent(len(piece))

                    with self._use_fd() as fd:
                        os.pwrite(fd, bytes(buf), target * FILE_BLOCK)

                    with self.cond:
                        if self.have[target] == 0:
                            self.have[target] = 1
                            self.cached_blocks += 1
                            self.disk_bytes += blen
                        self.cond.notify_all()
                    resp_block = target + 1
                    consec_err = 0
                except _Stopped:
                    return
                except Exception as e:
                    close_resp()
                    consec_err += 1
                    if consec_err >= 8:
                        msg = _short_error(e)
                        with self.cond:
                            self.error = msg
                            self.state = "Error"
                            self.cond.notify_all()
                        self.log(f"WARNING Disk buffer: file download failed ({msg})")
                        return
                    self.stop_event.wait(min(8, 2 ** min(3, consec_err - 1)))
        finally:
            close_resp()

    def read_into(self, wfile, start: int, end: int, stats: RelayStats) -> None:
        if end < start or self.total_size <= 0:
            return
        req_len = end - start + 1
        start_b = start // FILE_BLOCK
        with self.cond:
            is_tail_probe = (
                self.total_size >= 8 * FILE_BLOCK
                and start >= int(self.total_size * 0.95)
                and req_len <= 4 * FILE_BLOCK
                and self.focus_block < int(self.nblocks * 0.80)
            )
            if not is_tail_probe:
                self.focus_block = start_b
            self.cond.notify_all()

        pos = start
        while pos <= end:
            if self.stop_event.is_set():
                raise _Stopped()
            b = pos // FILE_BLOCK
            b_end = min(end, (b + 1) * FILE_BLOCK - 1)
            with self.cond:
                if self.have[b] == 0:
                    self.misses += 1
                    self.waiters += 1
                    self.waiting_blocks[b] = self.waiting_blocks.get(b, 0) + 1
                    self.last_miss_block = b
                    if not is_tail_probe:
                        self.focus_block = b
                    self.cond.notify_all()
                    deadline = time.monotonic() + 90.0
                    try:
                        while (self.have[b] == 0 and not self.stop_event.is_set()
                               and self.error is None):
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            self.cond.wait(min(0.25, rem))
                    finally:
                        self.waiters = max(0, self.waiters - 1)
                        rem_w = self.waiting_blocks.get(b, 1) - 1
                        if rem_w <= 0:
                            self.waiting_blocks.pop(b, None)
                        else:
                            self.waiting_blocks[b] = rem_w
                    if self.have[b] == 0:
                        raise OSError(self.error or "timed out waiting for buffered block")
                else:
                    self.hits += 1

            cur = pos
            while cur <= b_end:
                want = min(CHUNK, b_end - cur + 1)
                with self._use_fd() as fd:
                    data = os.pread(fd, want, cur)
                if not data:
                    raise OSError("unexpected EOF reading cache file")
                wfile.write(data)
                stats.sent(len(data))
                cur += len(data)
            pos = b_end + 1

    def snapshot(self) -> BufferSnapshot:
        with self.lock:
            total = self.total_size if self.supported else None
            buf_b = self.disk_bytes
            prog = (buf_b / total) if (total and total > 0) else 0.0
            ahead_b = self._ahead_bytes_locked() if self.supported else None
            rt = (self.src.info.runtime_seconds
                  if (self.src.info and self.src.info.runtime_seconds) else None)
            buf_s = (rt * prog) if (rt and total) else None
            ahead_s = (rt * (ahead_b / total)) if (rt and total and ahead_b is not None) else None
            state = self.state
            hits, misses = self.hits, self.misses
        dl_bps = self.upstream_stats.bitrate_snapshot(5)[0] if not self.complete else 0
        eta: Optional[float] = None
        if state == "Buffering" and dl_bps > 0 and total and total > buf_b:
            cap_b = self._cap_bytes()
            rem_b = (max(0, cap_b - (ahead_b or 0)) if cap_b > 0
                     else max(0, total - buf_b))
            if rem_b > 0:
                eta = (rem_b * 8.0) / dl_bps
        return BufferSnapshot(
            kind="file", state=state, progress=min(1.0, max(0.0, prog)),
            buffered_secs=buf_s, total_secs=rt if total else None,
            buffered_bytes=buf_b, total_bytes=total,
            ahead_secs=ahead_s, ahead_bytes=ahead_b,
            disk_bytes=buf_b, download_bps=dl_bps, hits=hits, misses=misses,
            eta_secs=eta,
        )

    def playback_position_secs(self) -> Optional[float]:
        with self.lock:
            if (not self.supported or (self.hits + self.misses) == 0
                    or self.total_size <= 0):
                return None
            focus_bytes = self.focus_block * FILE_BLOCK
            total = self.total_size
        rt = (self.src.info.runtime_seconds
              if (self.src.info and self.src.info.runtime_seconds) else None)
        if not rt or rt <= 0:
            return None
        return rt * min(1.0, max(0.0, focus_bytes / total))

    def stop(self) -> None:
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=3.0)
        self._close_fd()


class DiskMkvBuffer:
    """
    Sequential disk-backed progressive MKV cache on MacBook SSD.
    Downloads either Jellyfin's stream.mkv or SoftAssMkvRemuxer's piped MKV
    continuously while serving seekable HTTP 206 (or plain 200) to VLC/URL players,
    releasing Jellyfin on completion and then serving exact RFC 7233 Range 206 from SSD.
    """

    def __init__(self, src: JellyfinSource, cache_dir: Path, log,
                 ass_remux: Optional["SoftAssMkvRemuxer"] = None,
                 start_position_secs: float = 0.0):
        self.src = src
        self.cache_dir = cache_dir
        self.path = cache_dir / "stream.mkv"
        self.log = log
        self.ass_remux = ass_remux
        self.start_position_secs = max(0.0, float(start_position_secs or 0.0))
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        self.started = False
        self.complete = False
        self.header_ready = False
        self.first_cluster_offset: Optional[int] = None
        self.written = 0
        self.total_size = 0
        self.reader_pos = 0
        self.waiters = 0
        self.hits = 0
        self.misses = 0
        self.error: Optional[str] = None
        self.state = "Initializing"
        self.upstream_stats = RelayStats()
        self.bucket = TokenBucket(src.s.download_limit_bps)
        self._scanner = MkvHeaderScanner()
        self._hdr_logged = False
        self._active_proc: Optional[subprocess.Popen] = None
        self._fd: Optional[int] = None
        self._fd_users = 0
        self._closing = False
        self.thread: Optional[threading.Thread] = None
        self.t0 = time.monotonic()

    @contextlib.contextmanager
    def _use_fd(self):
        with self.lock:
            if self._closing or self._fd is None:
                raise _Stopped()
            self._fd_users += 1
            fd = self._fd
        try:
            yield fd
        finally:
            to_close = None
            with self.lock:
                self._fd_users -= 1
                if self._closing and self._fd_users == 0 and self._fd is not None:
                    to_close = self._fd
                    self._fd = None
            if to_close is not None:
                with contextlib.suppress(OSError):
                    os.close(to_close)

    def _close_fd(self) -> None:
        to_close = None
        with self.lock:
            self._closing = True
            if self._fd_users == 0 and self._fd is not None:
                to_close = self._fd
                self._fd = None
        if to_close is not None:
            with contextlib.suppress(OSError):
                os.close(to_close)

    def start(self) -> None:
        with self.lock:
            if self.started or self.stop_event.is_set():
                return
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR | os.O_TRUNC, 0o600)
            self._fd = fd
            self._closing = False
            self.started = True
            self.upstream_stats.reset_clock()
            self.t0 = time.monotonic()
            self.thread = threading.Thread(target=self._run, name="mkv-buffer", daemon=True)
            self.thread.start()

    def _est_bps(self) -> int:
        v_bps = (
            self.src.s.video_bitrate
            if self.src.s.video_codec != "direct"
            else (self.src.video.bitrate if (self.src.video and self.src.video.bitrate) else 8_000_000)
        )
        a_bps = (
            effective_audio_bitrate(self.src.s.audio_codec, self.src.s.audio_bitrate)
            if self.src.s.audio_codec != "direct"
            else 384_000
        )
        return max(500_000, int(v_bps or 8_000_000) + int(a_bps or 384_000))

    def _cap_bytes(self) -> int:
        mins = self.src.s.buffer_ahead_mins
        if mins <= 0:
            return 0
        return max(4 * 1024 * 1024, int((self._est_bps() / 8.0) * mins * 60.0))

    def _wait_buffer_room(self) -> bool:
        last_pause = ""
        while not self.stop_event.is_set():
            with self.cond:
                if not has_free_disk(self.cache_dir):
                    self.state = "Paused (low disk)"
                    if last_pause != self.state:
                        last_pause = self.state
                        self.log("WARNING Disk MKV buffer: Paused (low disk space < 1 GB)")
                    self.cond.wait(0.5)
                    continue
                cap = self._cap_bytes()
                if (cap > 0 and self.header_ready and self.waiters == 0
                        and (self.written - self.reader_pos) >= cap):
                    self.state = "Paused (buffer full)"
                    if last_pause != self.state:
                        last_pause = self.state
                        self.log(f"Disk MKV buffer: {self.state}")
                    self.cond.wait(0.5)
                    continue
                self.state = "Buffering"
                return True
        return False

    def _append_chunk(self, chunk: bytes, *, expect_emb_sub: bool = False,
                      used_remux: bool = False) -> None:
        if not chunk:
            return
        log_msg: Optional[str] = None
        with self._use_fd() as fd:
            with self.cond:
                off = self.written
                os.pwrite(fd, chunk, off)
                self.written += len(chunk)
                self._scanner.feed(chunk)
                if self._scanner.first_cluster_offset is not None:
                    self.first_cluster_offset = self._scanner.first_cluster_offset
                if not self.header_ready and self._scanner.is_header_ready(self.written, False):
                    self.header_ready = True
                if not self._hdr_logged and self._scanner.done:
                    summary = self._scanner.summary()
                    if summary is not None:
                        self._hdr_logged = True
                        lbl = "MKV header (remuxed)" if used_remux else "MKV header (from Jellyfin)"
                        pfx = "WARNING " if (expect_emb_sub and "subtitle " not in summary) else ""
                        log_msg = f"{pfx}{lbl}: {summary}"
                self.state = "Buffering"
                self.cond.notify_all()
        if log_msg:
            self.log(log_msg)
        self.upstream_stats.sent(len(chunk))

    def _flush_header_log(self, expect_emb_sub: bool, used_remux: bool) -> None:
        log_msg: Optional[str] = None
        with self.lock:
            if not self._hdr_logged:
                summary = self._scanner.summary()
                if summary is not None:
                    self._hdr_logged = True
                    lbl = "MKV header (remuxed)" if used_remux else "MKV header (from Jellyfin)"
                    pfx = "WARNING " if (expect_emb_sub and "subtitle " not in summary) else ""
                    log_msg = f"{pfx}{lbl}: {summary}"
        if log_msg:
            self.log(log_msg)

    def _run(self) -> None:
        used_remux = False
        expect_emb_sub = False
        try:
            if self.ass_remux is not None:
                proc, first = self.ass_remux.spawn_with_retry(self.start_position_secs, use_hls=False)
                if proc is not None and proc.stdout is not None:
                    used_remux = True
                    expect_emb_sub = True
                    with self.lock:
                        self._active_proc = proc
                    self.log("Disk MKV buffer: started (MKV + soft subtitle remux)")
                    try:
                        if not self.bucket.consume(len(first), self.stop_event):
                            raise _Stopped()
                        self._append_chunk(first, expect_emb_sub=True, used_remux=True)
                        while not self.stop_event.is_set():
                            if not self._wait_buffer_room():
                                raise _Stopped()
                            chunk = proc.stdout.read(CHUNK)
                            if not chunk:
                                break
                            if not self.bucket.consume(len(chunk), self.stop_event):
                                raise _Stopped()
                            self._append_chunk(chunk, expect_emb_sub=True, used_remux=True)
                    finally:
                        with self.lock:
                            if self._active_proc is proc:
                                self._active_proc = None
                        self.ass_remux.release_process(proc)
                else:
                    self.log(
                        f"WARNING Soft subtitle MKV remux failed ({self.ass_remux.last_error_summary()}) "
                        "— falling back to Jellyfin MKV stream"
                    )

            if not used_remux and not self.stop_event.is_set():
                url = self.src.progressive_url(self.start_position_secs)
                req = urllib.request.Request(url, headers=self.src.headers(), method="GET")
                sel_sub = self.src.selected_subtitle_track()
                expect_emb_sub = (
                    self.src.s.subtitle_index is not None
                    and not self.src.subtitle_burned_in()
                    and not (sel_sub is not None and sel_sub.is_external)
                )
                with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
                    self.log(f"Disk MKV buffer: started (Jellyfin MKV; {_describe_mkv_query(url)})")
                    while not self.stop_event.is_set():
                        if not self._wait_buffer_room():
                            raise _Stopped()
                        chunk = r.read(CHUNK)
                        if not chunk:
                            break
                        if not self.bucket.consume(len(chunk), self.stop_event):
                            raise _Stopped()
                        self._append_chunk(chunk, expect_emb_sub=expect_emb_sub, used_remux=False)

            if self.stop_event.is_set():
                return
            self._flush_header_log(expect_emb_sub, used_remux)
            with self.cond:
                if self.written <= 0:
                    self.error = "upstream MKV stream returned no data"
                    self.state = "Error"
                    self.cond.notify_all()
                    self.log(f"WARNING Disk MKV buffer error: {self.error}")
                    return
                self.complete = True
                self.total_size = self.written
                self.header_ready = True
                self.state = "Complete"
                disk_bytes = self.written
                elapsed = time.monotonic() - self.t0
                self.cond.notify_all()
            self.log(f"Disk MKV buffer complete: {fmt_bytes(disk_bytes)} in {elapsed:.1f}s "
                     "- released Jellyfin transcode")
            self.src.stop_transcodes()
        except _Stopped:
            return
        except Exception as e:
            if self.stop_event.is_set():
                return
            err = _short_error(e)
            with self.cond:
                self.error = err
                self.state = "Error"
                self.cond.notify_all()
            self.log(f"WARNING Disk MKV buffer error: {err}")

    def wait_initial(self, timeout: float = 45.0) -> bool:
        deadline = time.monotonic() + timeout
        with self.cond:
            while (self.written == 0 and not self.complete and not self.error
                   and not self.stop_event.is_set()):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self.cond.wait(min(0.25, rem))
            return self.written > 0

    def wait_header_ready(self, timeout: float = 45.0) -> bool:
        deadline = time.monotonic() + timeout
        with self.cond:
            self.waiters += 1
            self.cond.notify_all()
            try:
                while (not self.header_ready and not self.complete and not self.error
                       and not self.stop_event.is_set()):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self.cond.wait(min(0.25, rem))
                return bool(self.header_ready or (self.complete and self.written > 0))
            finally:
                self.waiters = max(0, self.waiters - 1)

    def current_size(self) -> int:
        with self.lock:
            return self.total_size if self.complete else self.written

    def check_offset(self, offset: int) -> tuple[int, bool, bool]:
        with self.lock:
            return (self.total_size if self.complete else self.written, self.complete, False)

    def has_evictions(self) -> bool:
        return False

    def is_range_evicted(self, start: int, end: int) -> bool:
        return False

    def wait_offset(self, offset: int, timeout: float = 5.0) -> tuple[int, bool, bool]:
        deadline = time.monotonic() + timeout
        with self.cond:
            if self.written > offset or self.complete or self.error or self.stop_event.is_set():
                return (self.total_size if self.complete else self.written, self.complete, False)
            self.waiters += 1
            self.cond.notify_all()
            try:
                while (self.written <= offset and not self.complete
                       and not self.error and not self.stop_event.is_set()):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self.cond.wait(min(0.25, rem))
                return (self.total_size if self.complete else self.written, self.complete, False)
            finally:
                self.waiters = max(0, self.waiters - 1)

    def read_stream_into(self, wfile, stats: RelayStats, start: int = 0,
                         max_end: Optional[int] = None) -> None:
        pos = max(0, int(start))
        while not self.stop_event.is_set():
            if max_end is not None and pos > max_end:
                return
            with self.cond:
                if pos >= self.written:
                    if self.complete or self.error:
                        return
                    self.misses += 1
                    self.waiters += 1
                    self.cond.notify_all()
                    try:
                        while (pos >= self.written and not self.complete
                               and not self.error and not self.stop_event.is_set()):
                            self.cond.wait(0.25)
                    finally:
                        self.waiters = max(0, self.waiters - 1)
                    if pos >= self.written:
                        return
                else:
                    self.hits += 1
                avail = min(CHUNK, self.written - pos)
                if max_end is not None:
                    avail = min(avail, max_end - pos + 1)
            with self._use_fd() as fd:
                chunk = os.pread(fd, avail, pos)
            if not chunk:
                return
            wfile.write(chunk)
            stats.sent(len(chunk))
            pos += len(chunk)
            with self.lock:
                if pos > self.reader_pos:
                    self.reader_pos = pos

    def read_range_into(self, wfile, start: int, end: int, stats: RelayStats) -> None:
        pos = max(0, int(start))
        last = int(end)
        while pos <= last and not self.stop_event.is_set():
            want = min(CHUNK, last - pos + 1)
            with self._use_fd() as fd:
                chunk = os.pread(fd, want, pos)
            if not chunk:
                raise OSError("unexpected EOF reading MKV buffer")
            wfile.write(chunk)
            stats.sent(len(chunk))
            pos += len(chunk)
            with self.lock:
                self.hits += 1
                if pos > self.reader_pos:
                    self.reader_pos = pos

    def snapshot(self) -> BufferSnapshot:
        with self.lock:
            buf_b = self.written
            total = self.total_size if self.complete else None
            ahead_b = max(0, self.written - self.reader_pos)
            state = self.state
            complete = self.complete
            hits, misses = self.hits, self.misses
        rt = (self.src.info.runtime_seconds
              if (self.src.info and self.src.info.runtime_seconds) else None)
        est_bytes_per_sec = max(62_500.0, self._est_bps() / 8.0)
        rem_rt = max(1.0, rt - self.start_position_secs) if rt else None
        est_total = (int(rem_rt * est_bytes_per_sec) if rem_rt else None)
        if complete:
            prog = 1.0
            buf_s = rem_rt
            ahead_s = (rem_rt * (ahead_b / total)) if (rem_rt and total and total > 0) else None
        elif est_total and est_total > 0:
            prog = min(0.99, buf_b / est_total)
            buf_s = min(rem_rt, buf_b / est_bytes_per_sec) if rem_rt else None
            ahead_s = min(rem_rt, ahead_b / est_bytes_per_sec) if rem_rt else None
        else:
            prog = 0.0
            buf_s = None
            ahead_s = ahead_b / est_bytes_per_sec
        dl_bps = self.upstream_stats.bitrate_snapshot(5)[0] if not complete else 0
        eta: Optional[float] = None
        if state == "Buffering" and dl_bps > 0 and est_total and est_total > buf_b:
            cap_b = self._cap_bytes()
            rem_b = (max(0, cap_b - ahead_b) if cap_b > 0 else max(0, est_total - buf_b))
            if rem_b > 0:
                eta = (rem_b * 8.0) / dl_bps
        return BufferSnapshot(
            kind="mkv", state=state, progress=min(1.0, max(0.0, prog)),
            buffered_secs=buf_s, total_secs=rem_rt if rt else None,
            buffered_bytes=buf_b, total_bytes=total,
            ahead_secs=ahead_s, ahead_bytes=ahead_b,
            disk_bytes=buf_b, download_bps=dl_bps, hits=hits, misses=misses,
            eta_secs=eta,
        )

    def playback_position_secs(self) -> Optional[float]:
        with self.lock:
            rpos = self.reader_pos
            total = self.total_size
            complete = self.complete
        if rpos <= 0:
            return None
        rt = (self.src.info.runtime_seconds
              if (self.src.info and self.src.info.runtime_seconds) else None)
        if complete and total > 0 and rt and rt > 0:
            rem_rt = max(1.0, rt - self.start_position_secs)
            return self.start_position_secs + rem_rt * min(1.0, rpos / total)
        est_bytes_per_sec = max(62_500.0, self._est_bps() / 8.0)
        pos = self.start_position_secs + (rpos / est_bytes_per_sec)
        return min(rt, pos) if (rt and rt > 0) else pos

    def stop(self) -> None:
        self.stop_event.set()
        with self.cond:
            proc = self._active_proc
            self._active_proc = None
            self.cond.notify_all()
        if proc is not None:
            if self.ass_remux is not None:
                self.ass_remux.release_process(proc)
            else:
                LocalHdrTranscoder._terminate_proc(proc)
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=4.0)
        self._close_fd()


class LiveMkvStream:
    """
    RAM-only seekable progressive MKV stream for --buffer live (ZERO disk writes).
    Retains a pinned prefix [0 .. min(first_cluster_offset + 2 MiB, 48 MiB)] plus a
    bounded rolling window (16 MiB) in RAM so VLC's Range: bytes=0- and backward
    PreparePlayback -> mkv_jump_to(pos_c1) seeks hit RAM without respawning FFmpeg.
    """

    def __init__(self, src: JellyfinSource, log,
                 ass_remux: Optional["SoftAssMkvRemuxer"] = None,
                 start_position_secs: float = 0.0,
                 pinned_extra: int = LIVE_MKV_PINNED_EXTRA,
                 max_pinned: int = LIVE_MKV_MAX_PINNED,
                 rolling_bytes: int = LIVE_MKV_ROLLING_BYTES):
        self.src = src
        self.log = log
        self.ass_remux = ass_remux
        self.start_position_secs = max(0.0, float(start_position_secs or 0.0))
        self.pinned_extra = max(CHUNK, int(pinned_extra))
        self.max_pinned = max(self.pinned_extra, int(max_pinned))
        self.rolling_bytes = max(2 * CHUNK, int(rolling_bytes))
        self.ahead_bytes = max(CHUNK, self.rolling_bytes // 2)
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        self.started = False
        self.complete = False
        self.header_ready = False
        self.first_cluster_offset: Optional[int] = None
        self.written = 0
        self.total_size = 0
        self.waiters = 0
        self.hits = 0
        self.misses = 0
        self.error: Optional[str] = None
        self.bucket = TokenBucket(src.s.download_limit_bps)
        self._scanner = MkvHeaderScanner()
        self._hdr_logged = False
        self._pinned = bytearray()
        self._pinned_frozen = False
        self._rolling: collections.deque[tuple[int, bytes]] = collections.deque()
        self._rolling_start = 0
        self._rolling_bytes = 0
        self._evicted_any = False
        self._active_readers: dict[int, int] = {}
        self._next_reader_id = 0
        self._last_reader_pos = 0
        self._active_proc: Optional[subprocess.Popen] = None
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        with self.lock:
            if self.started or self.stop_event.is_set():
                return
            self.started = True
            self.thread = threading.Thread(target=self._run, name="live-mkv", daemon=True)
            self.thread.start()

    def _pinned_target_locked(self) -> int:
        if self.first_cluster_offset is not None:
            return min(self.first_cluster_offset + self.pinned_extra, self.max_pinned)
        if self._scanner.non_mkv or self._scanner.scan_failed:
            return min(self.pinned_extra, self.max_pinned)
        return self.max_pinned

    def _reader_anchor_locked(self) -> int:
        if self._active_readers:
            return min(self._active_readers.values())
        return self._last_reader_pos

    def _evict_rolling_locked(self) -> None:
        anchor = self._reader_anchor_locked()
        while self._rolling and self._rolling_bytes > self.rolling_bytes:
            off, data = self._rolling[0]
            if off + len(data) > anchor:
                break
            self._rolling.popleft()
            self._rolling_bytes -= len(data)
            self._evicted_any = True
            self._rolling_start = self._rolling[0][0] if self._rolling else self.written

    def _wait_room(self) -> bool:
        while not self.stop_event.is_set():
            with self.cond:
                if not self.header_ready:
                    return True
                self._evict_rolling_locked()
                if self.waiters > 0:
                    return True
                anchor = self._reader_anchor_locked()
                ahead_limit = max(self._pinned_target_locked(), anchor + self.ahead_bytes)
                if self.written < ahead_limit and self._rolling_bytes < self.rolling_bytes + CHUNK:
                    return True
                self.cond.wait(0.25)
        return False

    def _append_chunk(self, chunk: bytes, *, expect_emb_sub: bool = False,
                      used_remux: bool = False) -> None:
        if not chunk:
            return
        log_msg: Optional[str] = None
        with self.cond:
            off = self.written
            self.written += len(chunk)
            self._scanner.feed(chunk)
            if self._scanner.first_cluster_offset is not None:
                self.first_cluster_offset = self._scanner.first_cluster_offset
            if not self.header_ready and self._scanner.is_header_ready(self.written, False):
                self.header_ready = True
            if not self._hdr_logged and self._scanner.done:
                summary = self._scanner.summary()
                if summary is not None:
                    self._hdr_logged = True
                    lbl = "MKV header (remuxed)" if used_remux else "MKV header (from Jellyfin)"
                    pfx = "WARNING " if (expect_emb_sub and "subtitle " not in summary) else ""
                    log_msg = f"{pfx}{lbl}: {summary}"

            pinned_cap = self._pinned_target_locked()
            rem = chunk
            rem_off = off
            if not self._pinned_frozen:
                plen = len(self._pinned)
                if plen < pinned_cap:
                    take = min(len(rem), pinned_cap - plen)
                    self._pinned.extend(rem[:take])
                    rem = rem[take:]
                    rem_off += take
                if len(self._pinned) >= pinned_cap and (
                    self.first_cluster_offset is not None
                    or self._scanner.non_mkv
                    or self._scanner.scan_failed
                    or len(self._pinned) >= self.max_pinned
                ):
                    self._pinned_frozen = True
            if rem:
                if not self._rolling and not self._evicted_any:
                    self._rolling_start = rem_off
                self._rolling.append((rem_off, rem))
                self._rolling_bytes += len(rem)
                self._evict_rolling_locked()

            self.cond.notify_all()
        if log_msg:
            self.log(log_msg)

    def _flush_header_log(self, expect_emb_sub: bool, used_remux: bool) -> None:
        log_msg: Optional[str] = None
        with self.lock:
            if not self._hdr_logged:
                summary = self._scanner.summary()
                if summary is not None:
                    self._hdr_logged = True
                    lbl = "MKV header (remuxed)" if used_remux else "MKV header (from Jellyfin)"
                    pfx = "WARNING " if (expect_emb_sub and "subtitle " not in summary) else ""
                    log_msg = f"{pfx}{lbl}: {summary}"
        if log_msg:
            self.log(log_msg)

    def _run(self) -> None:
        used_remux = False
        expect_emb_sub = False
        try:
            if self.ass_remux is not None:
                proc, first = self.ass_remux.spawn_with_retry(self.start_position_secs, use_hls=False)
                if proc is not None and proc.stdout is not None:
                    used_remux = True
                    expect_emb_sub = True
                    with self.lock:
                        self._active_proc = proc
                    self.log("Live MKV stream: started (MKV + soft subtitle remux)")
                    try:
                        if not self.bucket.consume(len(first), self.stop_event):
                            raise _Stopped()
                        self._append_chunk(first, expect_emb_sub=True, used_remux=True)
                        while not self.stop_event.is_set():
                            if not self._wait_room():
                                raise _Stopped()
                            chunk = proc.stdout.read(CHUNK)
                            if not chunk:
                                break
                            if not self.bucket.consume(len(chunk), self.stop_event):
                                raise _Stopped()
                            self._append_chunk(chunk, expect_emb_sub=True, used_remux=True)
                    finally:
                        with self.lock:
                            if self._active_proc is proc:
                                self._active_proc = None
                        self.ass_remux.release_process(proc)
                else:
                    self.log(
                        f"WARNING Soft subtitle MKV remux failed ({self.ass_remux.last_error_summary()}) "
                        "— falling back to Jellyfin MKV stream"
                    )

            if not used_remux and not self.stop_event.is_set():
                url = self.src.progressive_url(self.start_position_secs)
                req = urllib.request.Request(url, headers=self.src.headers(), method="GET")
                sel_sub = self.src.selected_subtitle_track()
                expect_emb_sub = (
                    self.src.s.subtitle_index is not None
                    and not self.src.subtitle_burned_in()
                    and not (sel_sub is not None and sel_sub.is_external)
                )
                with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
                    self.log(f"Live MKV stream: started (Jellyfin MKV; {_describe_mkv_query(url)})")
                    while not self.stop_event.is_set():
                        if not self._wait_room():
                            raise _Stopped()
                        chunk = r.read(CHUNK)
                        if not chunk:
                            break
                        if not self.bucket.consume(len(chunk), self.stop_event):
                            raise _Stopped()
                        self._append_chunk(chunk, expect_emb_sub=expect_emb_sub, used_remux=False)

            if self.stop_event.is_set():
                return
            self._flush_header_log(expect_emb_sub, used_remux)
            with self.cond:
                if self.written <= 0:
                    self.error = "upstream MKV stream returned no data"
                    self.cond.notify_all()
                    self.log(f"WARNING Live MKV stream error: {self.error}")
                    return
                self.complete = True
                self.total_size = self.written
                self.header_ready = True
                self.cond.notify_all()
        except _Stopped:
            return
        except Exception as e:
            if self.stop_event.is_set():
                return
            err = _short_error(e)
            with self.cond:
                self.error = err
                self.cond.notify_all()
            self.log(f"WARNING Live MKV stream error: {err}")

    def wait_header_ready(self, timeout: float = 45.0) -> bool:
        deadline = time.monotonic() + timeout
        with self.cond:
            self.waiters += 1
            self.cond.notify_all()
            try:
                while (not self.header_ready and not self.complete and not self.error
                       and not self.stop_event.is_set()):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self.cond.wait(min(0.25, rem))
                return bool(self.header_ready or (self.complete and self.written > 0))
            finally:
                self.waiters = max(0, self.waiters - 1)

    def current_size(self) -> int:
        with self.lock:
            return self.total_size if self.complete else self.written

    def _is_offset_evicted_locked(self, offset: int) -> bool:
        if not self._evicted_any:
            return False
        if offset < len(self._pinned):
            return False
        if offset >= self._rolling_start:
            return False
        return True

    def has_evictions(self) -> bool:
        with self.lock:
            return self._evicted_any

    def is_range_evicted(self, start: int, end: int) -> bool:
        with self.lock:
            if not self._evicted_any:
                return False
            plen = len(self._pinned)
            if end < plen:
                return False
            if start >= self._rolling_start:
                return False
            return True

    def check_offset(self, offset: int) -> tuple[int, bool, bool]:
        with self.lock:
            sz = self.total_size if self.complete else self.written
            return (sz, self.complete, self._is_offset_evicted_locked(offset))

    def wait_offset(self, offset: int, timeout: float = 5.0) -> tuple[int, bool, bool]:
        deadline = time.monotonic() + timeout
        with self.cond:
            if self.written > offset or self.complete or self.error or self.stop_event.is_set():
                sz = self.total_size if self.complete else self.written
                return (sz, self.complete, self._is_offset_evicted_locked(offset))
            self.waiters += 1
            self.cond.notify_all()
            try:
                while (self.written <= offset and not self.complete
                       and not self.error and not self.stop_event.is_set()):
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self.cond.wait(min(0.25, rem))
                sz = self.total_size if self.complete else self.written
                return (sz, self.complete, self._is_offset_evicted_locked(offset))
            finally:
                self.waiters = max(0, self.waiters - 1)

    def _read_locked(self, pos: int, want: int) -> Optional[bytes]:
        plen = len(self._pinned)
        if pos < plen:
            return bytes(self._pinned[pos:min(plen, pos + want)])
        if not self._rolling or pos < self._rolling_start or pos >= self.written:
            return None
        if pos - self._rolling_start <= self.written - pos:
            for off, data in self._rolling:
                cend = off + len(data)
                if off <= pos < cend:
                    s = pos - off
                    return data[s:min(len(data), s + want)]
        else:
            for off, data in reversed(self._rolling):
                cend = off + len(data)
                if off <= pos < cend:
                    s = pos - off
                    return data[s:min(len(data), s + want)]
        return None

    def read_stream_into(self, wfile, stats: RelayStats, start: int = 0,
                         max_end: Optional[int] = None) -> None:
        pos = max(0, int(start))
        with self.cond:
            rid = self._next_reader_id
            self._next_reader_id += 1
            self._active_readers[rid] = pos
            self.cond.notify_all()
        try:
            while not self.stop_event.is_set():
                if max_end is not None and pos > max_end:
                    return
                with self.cond:
                    if pos >= self.written:
                        if self.complete or self.error:
                            return
                        self.misses += 1
                        self.waiters += 1
                        self.cond.notify_all()
                        try:
                            while (pos >= self.written and not self.complete
                                   and not self.error and not self.stop_event.is_set()):
                                self.cond.wait(0.25)
                        finally:
                            self.waiters = max(0, self.waiters - 1)
                        if pos >= self.written:
                            return
                    else:
                        self.hits += 1
                    want = min(CHUNK, self.written - pos)
                    if max_end is not None:
                        want = min(want, max_end - pos + 1)
                    chunk = self._read_locked(pos, want)
                if not chunk:
                    return
                wfile.write(chunk)
                stats.sent(len(chunk))
                pos += len(chunk)
                with self.cond:
                    self._active_readers[rid] = pos
                    if pos > self._last_reader_pos:
                        self._last_reader_pos = pos
                    self.cond.notify_all()
        finally:
            with self.cond:
                self._active_readers.pop(rid, None)
                self.cond.notify_all()

    def read_range_into(self, wfile, start: int, end: int, stats: RelayStats) -> None:
        pos = max(0, int(start))
        last = int(end)
        with self.cond:
            rid = self._next_reader_id
            self._next_reader_id += 1
            self._active_readers[rid] = pos
            self.cond.notify_all()
        try:
            while pos <= last and not self.stop_event.is_set():
                want = min(CHUNK, last - pos + 1)
                with self.lock:
                    chunk = self._read_locked(pos, want)
                    if chunk:
                        self.hits += 1
                if not chunk:
                    raise OSError("unexpected EOF reading live MKV stream")
                wfile.write(chunk)
                stats.sent(len(chunk))
                pos += len(chunk)
                with self.cond:
                    self._active_readers[rid] = pos
                    if pos > self._last_reader_pos:
                        self._last_reader_pos = pos
                    self.cond.notify_all()
        finally:
            with self.cond:
                self._active_readers.pop(rid, None)
                self.cond.notify_all()

    def stop(self) -> None:
        self.stop_event.set()
        with self.cond:
            proc = self._active_proc
            self._active_proc = None
            self.cond.notify_all()
        if proc is not None:
            if self.ass_remux is not None:
                self.ass_remux.release_process(proc)
            else:
                LocalHdrTranscoder._terminate_proc(proc)
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=4.0)
        with self.lock:
            self._pinned.clear()
            self._rolling.clear()
            self._rolling_bytes = 0


class LocalHdrTranscoder:
    """
    Case 4B: Local Mac FFmpeg 10-bit HEVC HDR-to-HDR transcoder.
    Jellyfin Server cannot preserve HDR when transcoding video to a lower bitrate/resolution;
    this pulls the raw HDR stream from Jellyfin and transcodes locally using Apple VideoToolbox
    (hevc_videotoolbox Main10) with automatic libx265 10-bit fallback.
    """

    def __init__(self, src: JellyfinSource, log, cache_dir: Optional[Path] = None,
                 loopback_url: Optional[str] = None):
        self.src = src
        self.log = log
        self.cache_dir = cache_dir
        self.loopback_url = loopback_url
        self.ffmpeg = find_ffmpeg()
        if not self.ffmpeg:
            raise RuntimeError(
                "FFmpeg is required for local HDR bitrate transcoding.\n"
                "Install it with:  brew install ffmpeg\n"
                "Or switch Video codec to Direct to stream original HDR from Jellyfin."
            )
        self.encoder = detect_hdr_encoder(self.ffmpeg)
        if not self.encoder:
            raise RuntimeError(
                f"FFmpeg ({self.ffmpeg}) has neither hevc_videotoolbox nor 10-bit libx265.\n"
                "Switch Video codec to Direct to stream original HDR from Jellyfin."
            )
        self._lock = threading.Lock()
        self._stopped = False
        self.stop_event = threading.Event()
        self._hls_dir: Optional[Path] = None
        self._hls_proc: Optional[subprocess.Popen] = None
        self._hls_errors: list[str] = []
        self._mkv_procs: set[subprocess.Popen] = set()
        self._logged_audio_fallback = False
        self._logged_bitmap_sub_note = False
        self._run_seq = 0
        self.upstream_stats = RelayStats()
        self.bucket = TokenBucket(src.s.download_limit_bps)
        self.playback_seg = 0
        self.hits = 0
        self._info_cache: tuple[float, int, list[float], bool, int] = (0.0, 0, [], False, 0)
        atexit.register(self.stop)

    @property
    def is_hlg(self) -> bool:
        return bool(self.src.video and self.src.video.is_hlg)

    @property
    def color_trc(self) -> str:
        return "arib-std-b67" if self.is_hlg else "smpte2084"

    @property
    def video_range_tag(self) -> str:
        return "HLG" if self.is_hlg else "PQ"

    def _hls_uses_aac(self) -> tuple[bool, str]:
        """Return (transcode_to_aac, rfc6381_audio_codec_or_empty)."""
        if self.src.s.audio_codec != "direct":
            return False, FMP4_AUDIO_CODECS.get(self.src.s.audio_codec, "mp4a.40.2")
        at = self.src.selected_audio_track()
        codec = at.codec if at else ""
        if codec == "aac" and at and at.channels and at.channels > 6:
            return True, "mp4a.40.2"
        if not codec or codec in FMP4_AUDIO_CODECS:
            return False, FMP4_AUDIO_CODECS.get(codec, "mp4a.40.2")
        return True, "mp4a.40.2"

    def _hls_has_text_sub(self) -> Optional[Track]:
        sub = self.src.selected_subtitle_track()
        if sub and sub.is_text:
            return sub
        if sub and not sub.is_text and not self._logged_bitmap_sub_note:
            self._logged_bitmap_sub_note = True
            self.log("INFO bitmap subtitles are kept in VLC MKV; skipped in HDR HLS to preserve HDR")
        return None

    def _input_args(self, use_loopback: bool = False) -> list[str]:
        args = [self.ffmpeg, "-hide_banner", "-loglevel", "warning", "-fflags", "+genpts",
                "-probesize", "5M", "-analyzeduration", "2M"]
        if use_loopback and self.loopback_url:
            args += ["-i", self.loopback_url]
            return args
        if self.src.api_key:
            args += ["-headers", f'Authorization: MediaBrowser Token="{self.src.api_key}"\r\n']
        args += ["-i", self.src.raw_static_url()]
        return args

    def _video_args(self, for_hls: bool) -> list[str]:
        s = self.src.s
        v = self.src.video
        max_w, max_h = RESOLUTIONS[s.resolution]
        vbit = s.video_bitrate
        args: list[str] = []
        v_map = f"0:{v.index}" if (v and v.index is not None) else "0:v:0"
        args += ["-map", v_map]
        if v is None or v.needs_scale(max_w, max_h):
            args += [
                "-vf",
                f"scale='min({max_w},iw)':'min({max_h},ih)'"
                ":force_original_aspect_ratio=decrease:force_divisible_by=2",
            ]
        if self.encoder == "hevc_videotoolbox":
            args += [
                "-c:v", "hevc_videotoolbox",
                "-profile:v", "main10",
                "-pix_fmt", "p010le",
                "-b:v", str(vbit),
                "-maxrate", str(int(vbit * 1.25)),
                "-bufsize", str(vbit * 2),
                "-g", "48",
                "-allow_sw", "1",
            ]
        else:
            args += [
                "-c:v", "libx265",
                "-preset", "veryfast",
                "-pix_fmt", "yuv420p10le",
                "-b:v", str(vbit),
                "-maxrate", str(int(vbit * 1.25)),
                "-bufsize", str(vbit * 2),
                "-g", "48",
                "-x265-params",
                f"log-level=error:hdr-opt=1:repeat-headers=1:keyint=48:min-keyint=24:"
                f"colorprim=bt2020:transfer={self.color_trc}:colormatrix=bt2020nc",
            ]
        if for_hls:
            args += ["-force_key_frames", "expr:gte(t,n_forced*2)", "-tag:v", "hvc1"]
        args += [
            "-color_primaries", "bt2020",
            "-color_trc", self.color_trc,
            "-colorspace", "bt2020nc",
        ]
        return args

    def _audio_args(self, for_hls: bool) -> list[str]:
        s = self.src.s
        at = self.src.selected_audio_track()
        if s.audio_index is not None and not (at and at.is_external):
            a_map = f"0:{s.audio_index}?"
        else:
            a_map = "0:a:0?"
        args = ["-map", a_map]
        if s.audio_codec == "direct":
            if for_hls:
                need_aac, _ = self._hls_uses_aac()
                if need_aac:
                    if not self._logged_audio_fallback:
                        self._logged_audio_fallback = True
                        self.log(f"INFO audio ({at.codec if at else 'unknown'}) transcoded to AAC "
                                 "for fMP4 HDR HLS compatibility")
                    return args + ["-c:a", "aac", "-b:a", "256000", "-ac", "2"]
            return args + ["-c:a", "copy"]
        enc = FFMPEG_AUDIO_ENCODERS.get(s.audio_codec, "aac")
        eff_ab = effective_audio_bitrate(s.audio_codec, s.audio_bitrate)
        eff_ch, _ = resolve_audio_channels(s.audio_codec, s.audio_channels)
        return args + ["-c:a", enc, "-b:a", str(eff_ab), "-ac", str(eff_ch)]

    def build_hls_command(self, out_dir: Path) -> list[str]:
        args = self._input_args(use_loopback=True)
        args += self._video_args(for_hls=True)
        args += self._audio_args(for_hls=True)
        args += [
            "-sn",
            "-avoid_negative_ts", "make_zero",
            "-f", "hls",
            "-hls_time", "2",
            "-hls_playlist_type", "event",
            "-hls_segment_type", "fmp4",
            "-hls_fmp4_init_filename", "init.mp4",
            "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", str(out_dir / "seg_%05d.m4s"),
            str(out_dir / "index.m3u8"),
        ]
        return args

    def build_mkv_command(self) -> list[str]:
        args = self._input_args(use_loopback=False)
        args += self._video_args(for_hls=False)
        args += self._audio_args(for_hls=False)
        sub = self.src.selected_subtitle_track()
        if sub is not None and not sub.is_external:
            args += ["-map", f"0:{sub.index}?", "-map", "0:t?", "-c:s", "copy"]
            if sub.title:
                args += ["-metadata:s:s:0", f"title={sub.title}"]
        else:
            args += ["-sn"]
        args += ["-f", "matroska", "pipe:1"]
        return args

    def master_playlist_bytes(self) -> bytes:
        s = self.src.s
        need_aac, acodec = self._hls_uses_aac()
        abit = (s.audio_bitrate if s.audio_codec != "direct"
                else (256_000 if need_aac else 640_000))
        bw = int((s.video_bitrate + abit) * 1.15)
        avg_bw = int(s.video_bitrate + abit)
        codecs = f"hvc1.2.4.L150.B0,{acodec}" if acodec else "hvc1.2.4.L150.B0"
        attrs = [
            f"BANDWIDTH={bw}",
            f"AVERAGE-BANDWIDTH={avg_bw}",
            f'CODECS="{codecs}"',
            f"VIDEO-RANGE={self.video_range_tag}",
        ]
        if self.src.video:
            max_w, max_h = RESOLUTIONS[s.resolution]
            dims = self.src.video.scaled_dimensions(max_w, max_h)
            if dims:
                attrs.append(f"RESOLUTION={dims[0]}x{dims[1]}")
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]
        sub = self._hls_has_text_sub()
        if sub is not None:
            safe_name = sub.track_name.replace('"', "'").replace(",", " ").strip() or "Subtitles"
            lang_attr = f'LANGUAGE="{sub.language}",' if sub.language else ""
            lines.append(
                f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{safe_name}",'
                f'{lang_attr}DEFAULT=YES,AUTOSELECT=YES,URI="local-hls/subs.m3u8"'
            )
            attrs.append('SUBTITLES="subs"')
        lines.append("#EXT-X-STREAM-INF:" + ",".join(attrs))
        lines.append("local-hls/index.m3u8")
        return ("\n".join(lines) + "\n").encode("utf-8")

    def subtitle_playlist_bytes(self) -> bytes:
        dur = int(round(self.src.info.runtime_seconds)) if (
            self.src.info and self.src.info.runtime_seconds) else 14400
        dur = max(1, dur)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{dur}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD",
            f"#EXTINF:{dur:.3f},",
            "subs.vtt",
            "#EXT-X-ENDLIST",
        ]
        return ("\n".join(lines) + "\n").encode("utf-8")

    def _drain_stderr(self, proc: subprocess.Popen, label: str, capture_list: Optional[list] = None):
        if not proc.stderr:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if capture_list is not None:
                    capture_list.append(line)
                    if len(capture_list) > 20:
                        del capture_list[:-20]
                if "error" in line.lower() or "failed" in line.lower():
                    self.log(f"WARNING ffmpeg ({label}): {line}")
        except Exception:
            pass

    def ensure_hls_started(self) -> Path:
        with self._lock:
            if self._stopped:
                raise RuntimeError("relay stopped")
            if self._hls_dir and self._hls_proc is not None:
                if self._hls_proc.poll() is None or (self._hls_dir / "index.m3u8").exists():
                    return self._hls_dir
                shutil.rmtree(self._hls_dir, ignore_errors=True)
                self._hls_dir = None
                self._hls_proc = None
            if self.cache_dir is not None:
                self._run_seq += 1
                out_dir = self.cache_dir / f"hdr-hls-{self._run_seq}"
                out_dir.mkdir(parents=True, exist_ok=True)
            else:
                out_dir = Path(tempfile.mkdtemp(prefix="jellyfin-relay-hdr-"))
            self._hls_dir = out_dir
            self._hls_errors = []
            self.upstream_stats.reset_clock()
            cmd = self.build_hls_command(out_dir)
            self.log(f"Mac HDR HLS transcoder started ({self.encoder}, {self.video_range_tag}, "
                     f"{fmt_mbps(self.src.s.video_bitrate)})")
            if self.src.video and self.src.video.bitrate and self.src.video.bitrate > 25_000_000:
                self.log(
                    f"INFO high-bitrate HDR source ({fmt_mbps(self.src.video.bitrate)}): "
                    "Mac pulls original stream over Tailscale; pause briefly to build buffer if needed"
                )
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self._hls_proc = proc
            threading.Thread(
                target=self._drain_stderr, args=(proc, "hls", self._hls_errors), daemon=True
            ).start()
            return out_dir

    def wait_for_hls_ready(self, timeout: float = 60.0) -> Optional[Path]:
        out_dir = self.ensure_hls_started()
        index_path = out_dir / "index.m3u8"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stopped:
                return None
            if index_path.exists():
                try:
                    txt = index_path.read_text(encoding="utf-8", errors="replace")
                    extinf_count = txt.count("#EXTINF")
                    if extinf_count >= 2 or (extinf_count >= 1 and "#EXT-X-ENDLIST" in txt):
                        return index_path
                except OSError:
                    pass
            with self._lock:
                proc = self._hls_proc
            if proc and proc.poll() is not None:
                if index_path.exists():
                    return index_path
                detail = self._hls_errors[-1] if self._hls_errors else f"exit code {proc.returncode}"
                self.log(f"WARNING Mac HDR HLS transcoder failed: {detail}")
                return None
            time.sleep(0.1)
        self.log("WARNING Mac HDR HLS transcoder timed out waiting for initial segments")
        return None

    def media_playlist_bytes(self) -> Optional[bytes]:
        idx = self.wait_for_hls_ready()
        if not idx:
            return None
        try:
            txt = idx.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        if "#EXT-X-START:" not in txt:
            out: list[str] = []
            inserted = False
            for line in txt.splitlines():
                out.append(line)
                if not inserted and line.startswith("#EXT-X-TARGETDURATION:"):
                    out.append("#EXT-X-START:TIME-OFFSET=0.0,PRECISE=YES")
                    inserted = True
            if not inserted:
                out.insert(1 if out else 0, "#EXT-X-START:TIME-OFFSET=0.0,PRECISE=YES")
            txt = "\n".join(out) + "\n"
        return txt.encode("utf-8")

    def hls_file_path(self, filename: str) -> Optional[Path]:
        if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
            return None
        with self._lock:
            d = self._hls_dir
            m = re.match(r"^seg_(\d+)\.m4s$", filename)
            if m:
                self.playback_seg = int(m.group(1))
                self.hits += 1
        if not d:
            return None
        path = d / filename
        return path if path.is_file() else None

    def _encoded_info(self) -> tuple[int, list[float], bool, int]:
        now = time.monotonic()
        ts, n_segs, durs, done, disk = self._info_cache
        if now - ts < 1.0:
            return n_segs, durs, done, disk
        with self._lock:
            d = self._hls_dir
        if not d or not d.is_dir():
            return 0, [], False, 0
        durs_out: list[float] = []
        done_out = False
        idx = d / "index.m3u8"
        try:
            txt = idx.read_text(encoding="utf-8", errors="replace")
            for line in txt.splitlines():
                if line.startswith("#EXTINF:"):
                    try:
                        durs_out.append(float(line[8:].split(",", 1)[0].strip()))
                    except ValueError:
                        pass
            done_out = "#EXT-X-ENDLIST" in txt
        except OSError:
            pass
        disk_out = 0
        try:
            for p in d.iterdir():
                if p.is_file():
                    disk_out += p.stat().st_size
        except OSError:
            pass
        self._info_cache = (now, len(durs_out), durs_out, done_out, disk_out)
        return len(durs_out), durs_out, done_out, disk_out

    def ahead_secs(self) -> float:
        _, durs, _, _ = self._encoded_info()
        with self._lock:
            pos = self.playback_seg
        return sum(durs[pos:])

    def should_pause_input(self) -> bool:
        cap = self.src.s.buffer_ahead_mins * 60
        if cap > 0 and self.ahead_secs() >= cap:
            return True
        with self._lock:
            d = self._hls_dir
        if d and not has_free_disk(d):
            return True
        return False

    def snapshot(self) -> BufferSnapshot:
        _, durs, done, disk = self._encoded_info()
        buffered = sum(durs)
        total_secs = (self.src.info.runtime_seconds
                      if (self.src.info and self.src.info.runtime_seconds) else None)
        with self._lock:
            proc = self._hls_proc
            pos = self.playback_seg
            hits = self.hits
            d = self._hls_dir
        ahead = sum(durs[pos:])
        rc = proc.poll() if proc else None
        if done:
            state = "Complete"
            prog = 1.0
        elif rc is not None and rc != 0:
            state = "Error"
            prog = (buffered / total_secs) if (total_secs and total_secs > 0) else 0.0
        elif d and not has_free_disk(d):
            state = "Paused (low disk)"
            prog = (buffered / total_secs) if (total_secs and total_secs > 0) else 0.0
        elif self.src.s.buffer_ahead_mins > 0 and ahead >= self.src.s.buffer_ahead_mins * 60:
            state = "Paused (buffer full)"
            prog = (buffered / total_secs) if (total_secs and total_secs > 0) else 0.0
        else:
            state = "Encoding"
            prog = (buffered / total_secs) if (total_secs and total_secs > 0) else 0.0
        dl_bps = self.upstream_stats.bitrate_snapshot(5)[0] if not done else 0
        return BufferSnapshot(
            kind="local_hdr", state=state, progress=min(1.0, max(0.0, prog)),
            buffered_secs=buffered, total_secs=total_secs,
            buffered_bytes=disk, total_bytes=None,
            ahead_secs=ahead, ahead_bytes=None, disk_bytes=disk,
            download_bps=dl_bps, hits=hits, misses=0,
        )

    def spawn_mkv_process(self) -> subprocess.Popen:
        with self._lock:
            if self._stopped:
                raise RuntimeError("relay stopped")
            cmd = self.build_mkv_command()
            self.log(f"Mac HDR MKV transcoder started ({self.encoder}, {self.video_range_tag}, "
                     f"{fmt_mbps(self.src.s.video_bitrate)})")
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self._mkv_procs.add(proc)
        threading.Thread(target=self._drain_stderr, args=(proc, "mkv"), daemon=True).start()
        return proc

    def release_mkv_process(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._mkv_procs.discard(proc)
        self._terminate_proc(proc)

    @staticmethod
    def _terminate_proc(proc: Optional[subprocess.Popen]) -> None:
        if not proc:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                try:
                    pipe.close()
                except Exception:
                    pass

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self.stop_event.set()
            hls_proc = self._hls_proc
            self._hls_proc = None
            mkv_procs = list(self._mkv_procs)
            self._mkv_procs.clear()
            hls_dir = self._hls_dir
            self._hls_dir = None
        self._terminate_proc(hls_proc)
        for p in mkv_procs:
            self._terminate_proc(p)
        if hls_dir:
            shutil.rmtree(hls_dir, ignore_errors=True)


class SoftAssMkvRemuxer:
    """Remux soft ASS/SSA (+ MKV font attachments) or SRT/WebVTT with video/audio into piped MKV."""

    MAX_FONT_ATTACHMENTS = 40
    MAX_TOTAL_FONT_BYTES = 25 * 1024 * 1024
    FONT_DOWNLOAD_TIMEOUT = 3.5
    FONT_TOTAL_BUDGET_SECS = 6.0
    _STDERR_WARN_TOKENS = (
        "error", "failed", "invalid", "unable", "could not",
        "no such", "unrecognized", "discarding",
    )
    _BENIGN_SHUTDOWN_TOKENS = (
        "immediate exit requested",
        "error writing trailer",
        "error closing file",
    )

    def __init__(self, src: JellyfinSource, log,
                 hls_buffer: Optional[DiskHlsBuffer],
                 loopback_base: str,
                 cache_dir: Optional[Path] = None,
                 ffmpeg_bin: Optional[str] = None):
        self.src = src
        self.log = log
        self.hls_buffer = hls_buffer
        self.loopback_base = loopback_base.rstrip("/")
        self._base_cache_dir = cache_dir
        self.ffmpeg = ffmpeg_bin or find_ffmpeg()
        self._lock = threading.Lock()
        self._stopped = False
        self._prepared = False
        self._preparing = False
        self._prep_done = threading.Event()
        self._sub_format: str = "ass"
        self._raw_sub: Optional[bytes] = None
        self._raw_ass: Optional[bytes] = None
        self._font_files: list[tuple[Path, str, str]] = []
        self._work_dir: Optional[Path] = None
        self._owns_work_dir = False
        self._seq = 0
        self._procs: set[subprocess.Popen] = set()
        self._last_stderr: collections.deque[str] = collections.deque(maxlen=15)
        self._last_prep_error: str = ""
        atexit.register(self.stop)

    def has_fonts(self) -> bool:
        with self._lock:
            return bool(self._font_files)

    def last_error_summary(self) -> str:
        with self._lock:
            if self._last_stderr:
                return self._last_stderr[-1]
            return self._last_prep_error or "no output from ffmpeg"

    def prefetch(self) -> None:
        """Warm subtitle & font downloads in a background daemon thread (idempotent)."""
        with self._lock:
            if self._stopped or self._prepared or self._preparing:
                return
        threading.Thread(target=self._ensure_prepared, name="sub-mkv-prefetch", daemon=True).start()

    def _download_subtitle_bytes(self, sub_idx: int, fmt: str) -> bytes:
        url = self.src.external_subtitle_url(sub_idx, fmt)
        req = urllib.request.Request(url, headers=self.src.headers(), method="GET")
        with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
            return r.read()

    @staticmethod
    def _is_valid_ass(data: bytes) -> bool:
        low = _decode_subtitle_bytes(data).lower()
        return any(tok in low for tok in ("[events]", "[script info]", "dialogue:"))

    def _download_single_font(self, att: MediaAttachment, fonts_dir: Path,
                              deadline: float) -> Optional[tuple[Path, str, str]]:
        if self._stopped or time.monotonic() >= deadline:
            return None
        try:
            furl = self.src.attachment_url(att)
            req = urllib.request.Request(furl, headers=self.src.headers(), method="GET")
            with urllib.request.urlopen(req, timeout=self.FONT_DOWNLOAD_TIMEOUT) as r:
                fbytes = r.read(self.MAX_TOTAL_FONT_BYTES + 1)
            if not fbytes or len(fbytes) > self.MAX_TOTAL_FONT_BYTES:
                return None
            if self._stopped:
                return None
            fonts_dir.mkdir(parents=True, exist_ok=True)
            clean_orig = re.sub(r'["\r\n\x00-\x1f]+', "_", (att.filename or "")).strip(" ._") or f"font_{att.index}.ttf"
            safe_fname = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", clean_orig).strip(" ._") or f"font_{att.index}.ttf"
            fpath = fonts_dir / f"{att.index}_{safe_fname}"
            fpath.write_bytes(fbytes)
            mime = _normalize_font_mimetype(clean_orig, att.mimetype)
            return (fpath, clean_orig, mime)
        except Exception:
            return None

    def _ensure_prepared(self) -> bool:
        while True:
            with self._lock:
                if self._stopped:
                    return False
                if self._prepared:
                    return self._raw_sub is not None
                if not self.ffmpeg:
                    self._last_prep_error = "ffmpeg not found"
                    self._prepared = True
                    self._prep_done.set()
                    return False
                sub = self.src.selected_subtitle_track()
                sub_idx = sub.index if sub is not None else self.src.s.subtitle_index
                if sub_idx is None:
                    self._last_prep_error = "no subtitle track selected"
                    self._prepared = True
                    self._prep_done.set()
                    return False
                if self._preparing:
                    wait_ev = self._prep_done
                else:
                    self._preparing = True
                    self._prep_done.clear()
                    wait_ev = None
                    if self._base_cache_dir is not None:
                        self._base_cache_dir.mkdir(parents=True, exist_ok=True)
                        work_dir = self._base_cache_dir
                        owns_dir = False
                    else:
                        work_dir = Path(tempfile.mkdtemp(prefix="jellyfin-relay-ass-"))
                        owns_dir = True
                    self._work_dir = work_dir
                    self._owns_work_dir = owns_dir
            if wait_ev is not None:
                wait_ev.wait(UPSTREAM_TIMEOUT + self.FONT_TOTAL_BUDGET_SECS + 5.0)
                continue
            break

        try:
            is_styled = (sub is not None and _is_styled_subtitle_codec(sub.codec))
            sub_codec_low = (sub.codec if sub else "").strip().lower()
            candidates: list[str] = []
            if is_styled:
                candidates.append("ass")
                if sub_codec_low == "ssa" or sub_codec_low.endswith("/ssa"):
                    candidates.append("ssa")
                candidates.extend(["srt", "vtt"])
            else:
                candidates.extend(["srt", "vtt"])

            raw_sub: Optional[bytes] = None
            chosen_fmt = ""
            errors: list[str] = []
            for fmt in candidates:
                with self._lock:
                    if self._stopped:
                        return False
                try:
                    data = self._download_subtitle_bytes(sub_idx, fmt)
                    if not data or not _decode_subtitle_bytes(data).strip():
                        errors.append(f"Stream.{fmt}: empty")
                        continue
                    if fmt in ("ass", "ssa"):
                        if not self._is_valid_ass(data):
                            errors.append(f"Stream.{fmt}: invalid ASS/SSA header")
                            continue
                        chosen_fmt = "ass"
                    else:
                        chosen_fmt = fmt
                    raw_sub = data
                    if is_styled and fmt not in ("ass", "ssa"):
                        self.log(f"WARNING ASS download unavailable ({'; '.join(errors)}) — falling back to Stream.{fmt}")
                    break
                except Exception as e:
                    errors.append(f"Stream.{fmt}: {_short_error(e)}")

            if raw_sub is None:
                err_msg = "; ".join(errors) or "subtitle download failed"
                self.log(f"WARNING Subtitle download failed for MKV remux: {err_msg}")
                with self._lock:
                    self._last_prep_error = err_msg
                    self._raw_sub = None
                    self._raw_ass = None
                    self._prepared = True
                    self._preparing = False
                    self._prep_done.set()
                return False

            font_files: list[tuple[Path, str, str]] = []
            if chosen_fmt == "ass":
                fonts_dir = work_dir / "fonts"
                attachments = (self.src.info.attachments if self.src.info else [])[:self.MAX_FONT_ATTACHMENTS]
                if attachments:
                    deadline = time.monotonic() + self.FONT_TOTAL_BUDGET_SECS
                    total_bytes = 0
                    workers = min(6, len(attachments))
                    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
                    try:
                        futs = [
                            pool.submit(self._download_single_font, att, fonts_dir, deadline)
                            for att in attachments
                        ]
                        for fut in futs:
                            rem = deadline - time.monotonic()
                            if rem <= 0 or self._stopped:
                                break
                            try:
                                item = fut.result(timeout=rem)
                            except Exception:
                                continue
                            if item is None:
                                continue
                            fpath, orig_name, mime = item
                            try:
                                fsize = fpath.stat().st_size
                            except OSError:
                                continue
                            if total_bytes + fsize > self.MAX_TOTAL_FONT_BYTES:
                                with contextlib.suppress(OSError):
                                    fpath.unlink()
                                continue
                            font_files.append((fpath, orig_name, mime))
                            total_bytes += fsize
                    finally:
                        pool.shutdown(wait=False, cancel_futures=True)

            with self._lock:
                self._sub_format = chosen_fmt
                self._raw_sub = raw_sub
                self._raw_ass = raw_sub if chosen_fmt == "ass" else None
                self._font_files = font_files
                self._last_prep_error = ""
                self._prepared = True
                self._preparing = False
                self._prep_done.set()
            track_name = (sub.track_name if sub else f"Subtitle #{sub_idx}") or f"Subtitle #{sub_idx}"
            if chosen_fmt == "ass":
                self.log(f'ASS MKV remux ready ("{track_name}", {len(font_files)} font attachment(s))')
            else:
                self.log(f'Soft subtitle MKV remux ready ("{track_name}", {chosen_fmt})')
            return True
        except Exception as e:
            err_msg = _short_error(e)
            self.log(f"WARNING Soft subtitle MKV prep failed: {err_msg}")
            with self._lock:
                self._last_prep_error = err_msg
                self._raw_sub = None
                self._raw_ass = None
                self._prepared = True
                self._preparing = False
                self._prep_done.set()
            return False

    def effective_start_secs(self, start_secs: float) -> tuple[int, float]:
        if self.hls_buffer is not None and self.hls_buffer.ready:
            return self.hls_buffer.segment_at_time(start_secs)
        return (0, max(0.0, float(start_secs or 0.0)))

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        if not proc.stderr:
            return
        try:
            for raw in proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                with self._lock:
                    shutting_down = self._stopped or (proc not in self._procs)
                    self._last_stderr.append(line)
                low = line.lower()
                if shutting_down and any(tok in low for tok in self._BENIGN_SHUTDOWN_TOKENS):
                    continue
                if any(tok in low for tok in self._STDERR_WARN_TOKENS):
                    self.log(f"WARNING ffmpeg (sub-mkv): {line}")
        except Exception:
            pass

    def spawn_mkv_process(self, start_secs: float = 0.0,
                          include_fonts: bool = True,
                          use_hls: Optional[bool] = None) -> Optional[subprocess.Popen]:
        if not self._ensure_prepared():
            return None
        want_hls = (self.hls_buffer is not None) if use_hls is None else (bool(use_hls) and self.hls_buffer is not None)
        input0_is_hls = False
        if want_hls and self.hls_buffer is not None:
            self.hls_buffer.start()
            if self.hls_buffer.wait_ready(30.0):
                seg_idx, seg_start = self.hls_buffer.segment_at_time(start_secs)
                input0 = f"{self.loopback_base}{self.src.prefix}cached-hls/index.m3u8?from={seg_idx}"
                sub_offset = seg_start
                input0_headers: list[str] = []
                input0_is_hls = True
            else:
                self.log("WARNING Disk HLS unavailable for MKV remux — using Jellyfin live MKV input")
                input0 = self.src.progressive_url_no_subs(start_secs)
                sub_offset = max(0.0, float(start_secs or 0.0))
                input0_headers = (
                    ["-headers", f'Authorization: MediaBrowser Token="{self.src.api_key}"\r\n']
                    if self.src.api_key else []
                )
        else:
            input0 = self.src.progressive_url_no_subs(start_secs)
            sub_offset = max(0.0, float(start_secs or 0.0))
            input0_headers = (
                ["-headers", f'Authorization: MediaBrowser Token="{self.src.api_key}"\r\n']
                if self.src.api_key else []
            )
        sub = self.src.selected_subtitle_track()
        sel_audio = self.src.selected_audio_track()
        track_name = (sub.track_name if sub else f"Subtitle #{self.src.s.subtitle_index}") or "Subtitles"
        lang = (sub.language if sub else "").strip()
        with self._lock:
            if self._stopped or self._raw_sub is None or self._work_dir is None or not self.ffmpeg:
                return None
            self._seq += 1
            seq = self._seq
            sub_fmt = self._sub_format
            raw_sub = self._raw_sub
            font_files = list(self._font_files) if (include_fonts and sub_fmt == "ass") else []
            ffmpeg_bin = self.ffmpeg
            work_dir = self._work_dir
            self._last_stderr.clear()
        if sub_fmt == "ass":
            sub_file = work_dir / f"sub_{seq}.ass"
            sub_file.write_bytes(prepare_ass_bytes(raw_sub, title=track_name, offset_secs=sub_offset))
            sub_codec_args = ["-c:s", "copy"]
        elif sub_fmt == "srt":
            sub_file = work_dir / f"sub_{seq}.srt"
            sub_file.write_bytes(shift_srt_bytes(raw_sub, sub_offset))
            sub_codec_args = ["-c:s", "subrip"]
        else:
            sub_file = work_dir / f"sub_{seq}.vtt"
            vtt_bytes = clean_webvtt_bytes(raw_sub, add_ts_map=False)
            if sub_offset > 0:
                vtt_bytes = shift_webvtt_bytes(vtt_bytes, sub_offset)
            sub_file.write_bytes(vtt_bytes)
            sub_codec_args = ["-c:s", "subrip"]

        hls_demux_args: list[str] = []
        if input0_is_hls:
            hls_demux_args = ["-allowed_extensions", "ALL"]
            if _ffmpeg_supports_extension_picky(ffmpeg_bin):
                hls_demux_args.extend(["-extension_picky", "0"])

        is_ts_hls = (
            input0_is_hls
            and self.hls_buffer is not None
            and self.hls_buffer.init is None
            and bool(self.hls_buffer.segments)
            and str(self.hls_buffer.segments[0]["name"]).lower().endswith(".ts")
        )
        audio_may_be_aac = (
            self.src.s.audio_codec == "aac"
            or (
                self.src.s.audio_codec == "direct"
                and (sel_audio is None or (sel_audio.codec or "").lower() in ("", "aac"))
            )
        )
        if is_ts_hls and audio_may_be_aac:
            ab_kbps = max(96, effective_audio_bitrate("aac", self.src.s.audio_bitrate) // 1000)
            audio_codec_args = ["-c:a", "aac", "-b:a", f"{ab_kbps}k"]
        else:
            audio_codec_args = ["-c:a", "copy"]

        cmd = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "warning",
            *input0_headers,
            *hls_demux_args,
            "-i", input0,
            "-i", str(sub_file),
            "-map", "0:v:0", "-map", "0:a:0?", "-map", "1:s:0",
            "-c:v", "copy", *audio_codec_args, *sub_codec_args,
            "-metadata:s:s:0", f"title={track_name}",
        ]
        if lang:
            cmd.extend(["-metadata:s:s:0", f"language={lang}"])
        cmd.extend(["-disposition:v:0", "default", "-disposition:a:0", "default", "-disposition:s:0", "default"])
        if sel_audio is not None:
            if sel_audio.track_name:
                cmd.extend(["-metadata:s:a:0", f"title={sel_audio.track_name}"])
            if sel_audio.language:
                cmd.extend(["-metadata:s:a:0", f"language={sel_audio.language}"])
        for t_idx, (fpath, orig_name, mime) in enumerate(font_files):
            cmd.extend([
                "-attach", str(fpath),
                f"-metadata:s:t:{t_idx}", f"filename={orig_name}",
                f"-metadata:s:t:{t_idx}", f"mimetype={mime}",
            ])
        cmd.extend(["-f", "matroska", "pipe:1"])
        src_kind = "HLS" if input0_is_hls else "Jellyfin MKV"
        a_mode = "aac" if audio_codec_args[1] == "aac" else "copy"
        self.log(
            f"Remuxing MKV ({src_kind} + {sub_fmt}, {len(font_files)} font(s), "
            f"audio={a_mode}, title={track_name!r})"
        )
        with self._lock:
            if self._stopped:
                return None
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self._procs.add(proc)
        threading.Thread(target=self._drain_stderr, args=(proc,), daemon=True).start()
        return proc

    def spawn_with_retry(self, start_secs: float = 0.0,
                         use_hls: Optional[bool] = None) -> tuple[Optional[subprocess.Popen], bytes]:
        """Spawn MKV remux, validate header start, and retry once without fonts on crash."""
        def _try(include_fonts: bool) -> tuple[Optional[subprocess.Popen], bytes]:
            cand = self.spawn_mkv_process(start_secs, include_fonts=include_fonts, use_hls=use_hls)
            if cand is None or not cand.stdout:
                return (None, b"")
            first_chunk = cand.stdout.read(CHUNK)
            if not first_chunk:
                self.release_process(cand)
                return (None, b"")
            if len(first_chunk) < 512:
                dl = time.monotonic() + 0.08
                while cand.poll() is None and time.monotonic() < dl:
                    time.sleep(0.01)
                if cand.poll() not in (None, 0):
                    self.release_process(cand)
                    return (None, b"")
            return (cand, first_chunk)

        proc, first = _try(include_fonts=True)
        if proc is None and self.has_fonts():
            self.log(
                f"WARNING MKV remux with fonts failed ({self.last_error_summary()}) "
                "— retrying without font attachments"
            )
            proc, first = _try(include_fonts=False)
        return (proc, first)

    def release_process(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs.discard(proc)
        LocalHdrTranscoder._terminate_proc(proc)

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._prep_done.set()
            procs = list(self._procs)
            self._procs.clear()
            work_dir = self._work_dir if self._owns_work_dir else None
            if self._owns_work_dir:
                self._work_dir = None
        for p in procs:
            LocalHdrTranscoder._terminate_proc(p)
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


# ==========================================================================
# HTTP relay & live bitrate tracking
# ==========================================================================
class PlayerControlState:
    """Thread-safe metadata, browser telemetry & queue-navigation bridge for /player."""

    def __init__(self, title: str, src_url: str, start_pos: float = 0.0,
                 duration: Optional[float] = None, queue_meta: Optional[dict] = None,
                 has_text_sub: bool = False):
        qm = queue_meta if isinstance(queue_meta, dict) else None
        self._lock = threading.Lock()
        self.stream_id = uuid.uuid4().hex[:12]
        self.title = title or "Jellyfin Stream"
        self.src_url = src_url
        self.start_pos = max(0.0, float(start_pos or 0.0))
        self.duration = float(duration) if (duration is not None and duration > 0) else None
        self.has_text_sub = bool(has_text_sub)
        self.is_queue = bool(qm)
        self.queue_kind = str(qm.get("kind") or "") if qm else ""
        self.prev_title = (str(qm["prev_title"]) if (qm and qm.get("prev_title")) else None)
        self.next_title = (str(qm["next_title"]) if (qm and qm.get("next_title")) else None)
        outro = qm.get("outro_secs") if qm else None
        self.outro_secs = (
            float(outro) if (qm and self.next_title and isinstance(outro, (int, float)) and outro > 0)
            else None
        )
        self.outro_source = str(qm.get("outro_source") or "") if (qm and self.outro_secs is not None) else ""
        self._t: Optional[float] = None
        self._dur: Optional[float] = None
        self._paused: bool = True
        self._updated_at: float = 0.0
        self._pending_nav: collections.deque[str] = collections.deque()

    def record_state(self, t: float, dur: Optional[float], paused: bool,
                     stream_id: str = "") -> bool:
        with self._lock:
            if stream_id and stream_id != self.stream_id:
                return False
            if not (isinstance(t, (int, float)) and t >= 0):
                return False
            self._t = float(t)
            if isinstance(dur, (int, float)) and dur > 0:
                self._dur = float(dur)
            self._paused = bool(paused)
            self._updated_at = time.monotonic()
            return True

    def browser_position(self) -> Optional[float]:
        with self._lock:
            if self._t is None or self._updated_at <= 0:
                return None
            age = time.monotonic() - self._updated_at
            if not self._paused and age > 15.0:
                return None
            pos = self._t + (0.0 if self._paused else max(0.0, age))
            cap = self._dur or self.duration
            if cap is not None and cap > 0:
                pos = min(pos, cap)
            return max(0.0, pos)

    def request_nav(self, action: str) -> bool:
        act = str(action or "").strip().lower()
        with self._lock:
            if not self.is_queue:
                return False
            if act == "next" and self.next_title:
                self._pending_nav.append("next")
                return True
            if act == "prev" and self.prev_title:
                self._pending_nav.append("prev")
                return True
            return False

    def pop_nav(self) -> Optional[str]:
        with self._lock:
            if self._pending_nav:
                return self._pending_nav.popleft()
            return None

    def meta_dict(self) -> dict:
        with self._lock:
            return {
                "stream_id": self.stream_id,
                "title": self.title,
                "src": self.src_url,
                "start_pos": round(self.start_pos, 3),
                "duration": self.duration,
                "is_queue": self.is_queue,
                "queue_kind": self.queue_kind,
                "prev_title": self.prev_title,
                "next_title": self.next_title,
                "outro_secs": self.outro_secs,
                "outro_source": self.outro_source,
                "has_text_sub": self.has_text_sub,
            }


PLAYER_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta property="og:title" content="__TITLE_HTML__">
<meta name="apple-mobile-web-app-title" content="__TITLE_HTML__">
<title>__TITLE_HTML__</title>
<style>
  html,body{margin:0;height:100%;background:#000;display:flex;align-items:center;justify-content:center}
  video{width:100%;height:100%;max-height:100vh;background:#000}
  #ap{position:fixed;top:16px;right:16px;display:none;padding:10px 16px;border:0;border-radius:10px;
      font:600 16px -apple-system,Helvetica,sans-serif;color:#fff;background:rgba(255,255,255,.2);cursor:pointer}
  #qnav{position:fixed;top:16px;left:16px;display:none;gap:8px;z-index:10}
  #qnav button{padding:8px 12px;border:1px solid rgba(255,255,255,.22);border-radius:9px;
      font:600 13px -apple-system,Helvetica,sans-serif;color:#fff;background:rgba(20,20,24,.72);cursor:pointer}
  #qnav button:hover{background:rgba(50,50,60,.88)}
  #next-popup{position:fixed;right:20px;bottom:76px;display:none;max-width:340px;padding:14px 16px;
      border-radius:12px;background:rgba(20,20,26,.92);border:1px solid rgba(255,255,255,.2);
      font:-apple-system,Helvetica,sans-serif;color:#fff;z-index:15;box-shadow:0 8px 28px rgba(0,0,0,.55)}
  #next-label{font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:rgba(255,255,255,.65)}
  #next-title{font-size:15px;font-weight:700;margin:4px 0 12px 0;line-height:1.3}
  #next-actions{display:flex;gap:8px}
  #next-play{padding:7px 14px;border:0;border-radius:8px;font:600 13px -apple-system,Helvetica,sans-serif;
      color:#000;background:#fff;cursor:pointer}
  #next-dismiss{padding:7px 12px;border:1px solid rgba(255,255,255,.25);border-radius:8px;
      font:600 13px -apple-system,Helvetica,sans-serif;color:#fff;background:transparent;cursor:pointer}
  #err{position:fixed;inset:0;display:none;align-items:center;justify-content:center;padding:24px;
       background:rgba(0,0,0,.82);font:-apple-system,Helvetica,sans-serif;color:#fff;z-index:20}
  #err-box{max-width:520px;padding:22px 26px;border-radius:14px;background:rgba(28,28,32,.95);
           border:1px solid rgba(255,255,255,.16);line-height:1.5}
  #err-title{font-size:18px;font-weight:700;margin-bottom:8px}
  #err-msg{font-size:14px;color:rgba(255,255,255,.85);margin-bottom:14px}
  #err-msg code{padding:2px 6px;border-radius:6px;background:rgba(255,255,255,.14);font-size:13px}
  #copy-btn{padding:8px 14px;border:0;border-radius:8px;font:600 14px -apple-system,Helvetica,sans-serif;
            color:#000;background:#fff;cursor:pointer}
</style>
</head>
<body>
<video id="v" controls autoplay playsinline x-webkit-airplay="allow"
       title="__TITLE_HTML__" aria-label="__TITLE_HTML__"></video>
<div id="qnav">
  <button id="prev-btn" type="button">‹ Prev</button>
  <button id="next-btn" type="button">Next ›</button>
</div>
<div id="next-popup">
  <div id="next-label">Next Episode</div>
  <div id="next-title"></div>
  <div id="next-actions">
    <button id="next-play" type="button">Play Next</button>
    <button id="next-dismiss" type="button">Dismiss</button>
  </div>
</div>
<button id="ap">AirPlay to TV</button>
<div id="err">
  <div id="err-box">
    <div id="err-title">This browser can't decode this stream directly</div>
    <div id="err-msg">Open <code id="vlc-url"></code> in <b>VLC</b>, or switch Video / Audio codec from <b>Direct</b> to <b>H.264 / AAC</b> in Jellyfin Relay.</div>
    <button id="copy-btn" type="button">Copy VLC URL</button>
  </div>
</div>
<script src="https://cdn.jsdelivr.net/npm/hls.js@1"></script>
<script>
  const TITLE = __TITLE_JS__;
  const INITIAL_META = __META_JS__;
  let curMeta = INITIAL_META || {stream_id: '', title: TITLE, src: '__SRC__', start_pos: 0, is_queue: false};
  let hls = null;
  let pendingSeek = (curMeta.start_pos > 0) ? curMeta.start_pos : 0;
  let dismissedFor = '';
  let autoSubDoneFor = '';
  const v = document.getElementById('v');
  const qnav = document.getElementById('qnav');
  const prevBtn = document.getElementById('prev-btn');
  const nextBtn = document.getElementById('next-btn');
  const nextPopup = document.getElementById('next-popup');
  const nextLabel = document.getElementById('next-label');
  const nextTitle = document.getElementById('next-title');
  const nextPlay = document.getElementById('next-play');
  const nextDismiss = document.getElementById('next-dismiss');
  const vlcUrl = window.location.origin;
  document.getElementById('vlc-url').textContent = vlcUrl;

  function showDecodeError() {
    document.getElementById('err').style.display = 'flex';
  }
  v.addEventListener('error', () => { if (v.error) showDecodeError(); });
  document.getElementById('copy-btn').onclick = () => {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(vlcUrl).then(() => {
        document.getElementById('copy-btn').textContent = 'Copied!';
      }).catch(() => {});
    }
  };

  function applyMediaMetadata() {
    const t = curMeta.title || TITLE;
    document.title = t;
    v.setAttribute('title', t);
    v.setAttribute('aria-label', t);
    if ('mediaSession' in navigator && window.MediaMetadata) {
      try {
        navigator.mediaSession.metadata = new MediaMetadata({ title: t });
      } catch (_) {}
    }
  }

  function updateQueueUI() {
    if (curMeta.is_queue && (curMeta.prev_title || curMeta.next_title)) {
      qnav.style.display = 'flex';
      prevBtn.style.display = curMeta.prev_title ? 'inline-block' : 'none';
      prevBtn.textContent = '‹ Prev';
      if (curMeta.prev_title) prevBtn.title = curMeta.prev_title;
      nextBtn.style.display = curMeta.next_title ? 'inline-block' : 'none';
      nextBtn.textContent = 'Next ›';
      if (curMeta.next_title) nextBtn.title = curMeta.next_title;
    } else {
      qnav.style.display = 'none';
    }
    if (!curMeta.is_queue || !curMeta.next_title) {
      nextPopup.style.display = 'none';
    } else {
      nextLabel.textContent = (curMeta.queue_kind === 'playlist') ? 'Up Next in Playlist' : 'Next Episode';
      nextTitle.textContent = curMeta.next_title;
    }
  }

  function checkOutroPopup() {
    if (!curMeta.is_queue || !curMeta.next_title || curMeta.outro_secs == null) return;
    if (dismissedFor === curMeta.stream_id) return;
    if (v.currentTime >= curMeta.outro_secs) {
      nextPopup.style.display = 'block';
    }
  }

  function sendNav(action) {
    if (action === 'next') {
      nextPlay.textContent = 'Loading…';
      nextBtn.textContent = 'Loading…';
    } else {
      prevBtn.textContent = 'Loading…';
    }
    fetch('/_player/nav', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action}),
    }).catch(() => {});
  }
  prevBtn.onclick = () => sendNav('prev');
  nextBtn.onclick = () => sendNav('next');
  nextPlay.onclick = () => sendNav('next');
  nextDismiss.onclick = () => {
    dismissedFor = curMeta.stream_id;
    nextPopup.style.display = 'none';
  };

  function postState() {
    if (!Number.isFinite(v.currentTime) || v.currentTime < 0) return;
    const dur = (Number.isFinite(v.duration) && v.duration > 0) ? v.duration : null;
    fetch('/_player/state', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        t: v.currentTime,
        dur,
        paused: !!v.paused,
        stream_id: curMeta.stream_id || '',
      }),
    }).catch(() => {});
  }

  function activatePreferredTextTrack() {
    if (!curMeta.has_text_sub) return;
    const sid = curMeta.stream_id || 'default';
    if (autoSubDoneFor === sid) return;
    if (hls) {
      if (hls.subtitleTracks && hls.subtitleTracks.length > 0) {
        hls.subtitleDisplay = true;
        if (hls.subtitleTrack < 0) hls.subtitleTrack = 0;
        autoSubDoneFor = sid;
      }
      return;
    }
    const tracks = v.textTracks;
    if (!tracks || tracks.length === 0) return;
    for (let i = 0; i < tracks.length; i++) {
      const tr = tracks[i];
      if (tr.kind === 'subtitles' || tr.kind === 'captions') {
        if (tr.mode !== 'showing') tr.mode = 'showing';
        autoSubDoneFor = sid;
        break;
      }
    }
  }

  function loadStream(srcUrl, startPos) {
    document.getElementById('err').style.display = 'none';
    pendingSeek = (startPos && startPos > 0) ? startPos : 0;
    autoSubDoneFor = '';
    if (hls) {
      try { hls.destroy(); } catch (_) {}
      hls = null;
    }
    if (v.canPlayType('application/vnd.apple.mpegurl')) {
      v.src = srcUrl;                    // Safari / AirPlay / many TV browsers
      v.load();
    } else if (window.Hls && Hls.isSupported()) {
      hls = new Hls({startPosition: pendingSeek > 0 ? pendingSeek : -1, subtitleDisplay: true});
      hls.on(Hls.Events.MANIFEST_PARSED, activatePreferredTextTrack);
      hls.on(Hls.Events.SUBTITLE_TRACKS_UPDATED, activatePreferredTextTrack);
      hls.on(Hls.Events.ERROR, (_, data) => { if (data && data.fatal) showDecodeError(); });
      hls.loadSource(srcUrl);
      hls.attachMedia(v);
      pendingSeek = 0;
    } else {
      v.src = srcUrl;
    }
    v.play().catch(() => {});
  }

  if (v.textTracks && v.textTracks.addEventListener) {
    v.textTracks.addEventListener('addtrack', activatePreferredTextTrack);
  }

  v.addEventListener('loadedmetadata', () => {
    applyMediaMetadata();
    activatePreferredTextTrack();
    if (pendingSeek > 0) {
      const target = pendingSeek;
      pendingSeek = 0;
      try { v.currentTime = target; } catch (_) {}
    }
  });
  v.addEventListener('play', () => { applyMediaMetadata(); activatePreferredTextTrack(); postState(); });
  v.addEventListener('pause', postState);
  v.addEventListener('seeked', postState);
  v.addEventListener('timeupdate', checkOutroPopup);
  v.addEventListener('webkitcurrentplaybacktargetiswirelesschanged', applyMediaMetadata);

  applyMediaMetadata();
  updateQueueUI();
  loadStream(curMeta.src || '__SRC__', curMeta.start_pos || 0);

  setInterval(() => { if (!v.paused) postState(); }, 2000);
  setInterval(() => {
    fetch('/_player/meta', {cache: 'no-store'})
      .then(r => r.ok ? r.json() : null)
      .then(m => {
        if (!m || !m.stream_id) return;
        if (m.stream_id !== curMeta.stream_id) {
          curMeta = m;
          dismissedFor = '';
          autoSubDoneFor = '';
          nextPlay.textContent = 'Play Next';
          nextPopup.style.display = 'none';
          applyMediaMetadata();
          updateQueueUI();
          loadStream(m.src, m.start_pos || 0);
        }
      })
      .catch(() => {});
  }, 2000);

  if (window.WebKitPlaybackTargetAvailabilityEvent) {
    const b = document.getElementById('ap');
    v.addEventListener('webkitplaybacktargetavailabilitychanged', e => {
      b.style.display = e.availability === 'available' ? 'block' : 'none';
    });
    b.onclick = () => v.webkitShowPlaybackTargetPicker();
  }
</script>
</body>
</html>
"""


def render_player_html(src: JellyfinSource,
                       player_ctrl: Optional[PlayerControlState] = None) -> bytes:
    display_title = src.title or "Jellyfin Stream"
    title_html = html_lib.escape(display_title, quote=True)
    title_js = json.dumps(display_title, ensure_ascii=False).replace("</", "<\\/")
    meta_obj = (
        player_ctrl.meta_dict()
        if player_ctrl is not None
        else {
            "stream_id": "",
            "title": display_title,
            "src": f"{src.prefix}master.m3u8",
            "start_pos": round(src.start_position_secs, 3),
            "duration": src.info.runtime_seconds if src.info else None,
            "is_queue": False,
            "queue_kind": "",
            "prev_title": None,
            "next_title": None,
            "outro_secs": None,
            "outro_source": "",
            "has_text_sub": src.has_hls_text_subtitle(),
        }
    )
    meta_js = json.dumps(meta_obj, ensure_ascii=False).replace("</", "<\\/")
    page = (PLAYER_HTML
            .replace("__TITLE_HTML__", title_html)
            .replace("__TITLE_JS__", title_js)
            .replace("__META_JS__", meta_js)
            .replace("__SRC__", f"{src.prefix}master.m3u8"))
    return page.encode("utf-8")


def is_browser(user_agent: str) -> bool:
    ua = user_agent.lower()
    return "mozilla" in ua and "vlc" not in ua


def is_m3u_player(user_agent: str) -> bool:
    ua = user_agent.lower()
    return any(tok in ua for tok in ("vlc", "libvlc", "mpv", "iina", "kodi"))


def safe_media_filename(title: Optional[str], ext: str = ".mkv") -> str:
    raw = re.sub(r"[\r\n\x00]+", " ", (title or "").strip())
    cleaned = re.sub(r"[\\/]+", "-", raw).strip(" .") or "Jellyfin Stream"
    return urllib.parse.quote(cleaned, safe="") + ext


def render_vlc_m3u(src: JellyfinSource, stream_url: str) -> bytes:
    raw_title = re.sub(r"[\r\n\x00]+", " ", (src.title or "Jellyfin Stream")).strip() or "Jellyfin Stream"
    # Replace ASCII " - " with en-dash " – " so VLC's parseEXTINF doesn't split into Artist/Title
    vlc_title = raw_title.replace(" - ", " \u2013 ")
    dur = (int(round(src.info.runtime_seconds))
           if (src.info and src.info.runtime_seconds and src.info.runtime_seconds > 0)
           else -1)
    lines = [
        "#EXTM3U",
        f"#PLAYLIST:{vlc_title}",
        f"#EXTINF:{dur},{vlc_title}",
        stream_url,
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def _segment_content_type(name: str) -> str:
    low = name.lower()
    if low.endswith(".ts"):
        return "video/mp2t"
    if low.endswith(".mp4"):
        return "video/mp4"
    if low.endswith(".m4s"):
        return "video/iso.segment"
    if low.endswith(".aac"):
        return "audio/aac"
    if low.endswith(".vtt"):
        return "text/vtt"
    return "application/octet-stream"


def make_handler(src: JellyfinSource, log, stats: RelayStats,
                 local_hdr: Optional[LocalHdrTranscoder] = None,
                 hls_buffer: Optional[DiskHlsBuffer] = None,
                 file_buffer: Optional[DiskFileBuffer] = None,
                 raw_token: Optional[str] = None,
                 player_ctrl: Optional[PlayerControlState] = None,
                 ass_remux: Optional[SoftAssMkvRemuxer] = None,
                 get_mkv_buffer=None,
                 get_live_mkv=None):
    html = render_player_html(src, player_ctrl)
    master_path = f"{src.prefix}master.m3u8"
    subtitles_m3u8_path = f"{src.prefix}subtitles.m3u8"
    subtitles_vtt_path = f"{src.prefix}subtitles.vtt"
    subtitles_hls_vtt_path = f"{src.prefix}subtitles-hls.vtt"
    media_mkv_path = f"/media/{safe_media_filename(src.title, '.mkv')}"
    local_hls_prefix = f"{src.prefix}local-hls/"
    cached_prefix = f"{src.prefix}cached-hls/"
    buffered = src.s.buffer_mode == "disk"
    cors_headers = (
        ("Access-Control-Allow-Origin", "*"),
        ("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS"),
        ("Access-Control-Allow-Headers",
         "Range, Content-Type, Origin, Accept, If-None-Match, If-Modified-Since"),
        ("Access-Control-Expose-Headers",
         "Content-Length, Content-Range, Accept-Ranges, Content-Type"),
    )

    class Relay(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            with contextlib.suppress(OSError):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        def log_message(self, fmt, *args):
            p = urllib.parse.urlsplit(self.path).path
            if p in ("/_internal/raw", "/_player/state", "/_player/meta"):
                return
            log(f"{self.client_address[0]:<15} {fmt % args}")

        def _send_cors_headers(self):
            for k, v in cors_headers:
                self.send_header(k, v)

        def _send_bytes(self, status, ctype, data, body, extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self._send_cors_headers()
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(data)
                stats.sent(len(data))

        def _status(self, code, location=None):
            self.send_response(code)
            if location:
                self.send_header("Location", location)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _serve_internal_raw(self, body: bool):
            if not (raw_token and local_hdr and self.client_address[0] in ("127.0.0.1", "::1")):
                return self._status(404)
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            tok = (qs.get("token") or [""])[0]
            if not hmac.compare_digest(tok, raw_token):
                return self._status(404)
            upstream = src.raw_static_url()
            hdrs = src.headers()
            req_range = self.headers.get("Range")
            if req_range:
                hdrs["Range"] = req_range
            req = urllib.request.Request(upstream, headers=hdrs, method="GET" if body else "HEAD")
            resp = None
            started = False
            try:
                resp = urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT)
                started = True
                self.send_response(resp.status)
                has_cl = False
                for k, v in resp.headers.items():
                    if k.lower() in KEEP:
                        if k.lower() == "content-length":
                            has_cl = True
                        self.send_header(k, v)
                if not has_cl:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                if not body:
                    return
                pos = 0
                end_pos: Optional[int] = None
                cr = resp.headers.get("Content-Range", "")
                m = re.match(r"^bytes\s+(\d+)-(\d+)/", cr.strip())
                if resp.status == 206 and m:
                    pos = int(m.group(1))
                    end_pos = int(m.group(2))
                else:
                    cl = resp.headers.get("Content-Length")
                    if cl and cl.isdigit():
                        end_pos = int(cl) - 1

                while not local_hdr.stop_event.is_set():
                    while local_hdr.should_pause_input() and not local_hdr.stop_event.is_set():
                        local_hdr.stop_event.wait(0.25)
                    if local_hdr.stop_event.is_set():
                        break
                    try:
                        chunk = resp.read(CHUNK)
                    except Exception:
                        try:
                            resp.close()
                        except Exception:
                            pass
                        resp = None
                        reopened = None
                        for attempt in range(6):
                            if local_hdr.stop_event.is_set():
                                return
                            try:
                                cand = _open_upstream(upstream, src.headers(),
                                                      range_start=pos, range_end=end_pos,
                                                      timeout=UPSTREAM_TIMEOUT)
                                if cand.status != 206:
                                    cand.close()
                                    raise RuntimeError(f"expected HTTP 206, got {cand.status}")
                                reopened = cand
                                break
                            except Exception:
                                local_hdr.stop_event.wait(min(8, 2 ** min(3, attempt)))
                        if reopened is None:
                            return
                        resp = reopened
                        continue
                    if not chunk:
                        break
                    if not local_hdr.bucket.consume(len(chunk), local_hdr.stop_event):
                        break
                    local_hdr.upstream_stats.sent(len(chunk))
                    self.wfile.write(chunk)
                    pos += len(chunk)
            except urllib.error.HTTPError as e:
                if not started:
                    self._status(e.code)
            except (urllib.error.URLError, TimeoutError):
                if not started:
                    self._status(502)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            finally:
                if started and (local_hdr.stop_event.is_set() or resp is None):
                    self.close_connection = True
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass

        def _serve_local_file(self, path: Path, ctype: str, body: bool, no_cache: bool = False):
            try:
                total = path.stat().st_size
            except OSError:
                return self._status(404)
            parsed_r = _parse_range(self.headers.get("Range"), total)
            if parsed_r is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self._send_cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end, status = parsed_r
            length = max(0, end - start + 1) if total > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self._send_cors_headers()
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            if no_cache:
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if not body or length == 0:
                return
            try:
                with path.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(CHUNK, remaining))
                        if not chunk:
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        stats.sent(len(chunk))
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

        def _serve_file_buffer(self, body: bool):
            assert file_buffer is not None
            file_buffer.start()
            file_buffer.ready_event.wait(15.0)
            if not file_buffer.supported:
                return self._proxy(src.progressive_url(), body)
            total = file_buffer.total_size
            parsed_r = _parse_range(self.headers.get("Range"), total)
            if parsed_r is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self._send_cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end, status = parsed_r
            length = max(0, end - start + 1) if total > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", file_buffer.content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self._send_cors_headers()
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.end_headers()
            if not body or length == 0:
                return
            try:
                file_buffer.read_into(self.wfile, start, end, stats)
            except (_Stopped, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except OSError as e:
                self.close_connection = True
                log(f"{self.client_address[0]:<15} WARNING disk file buffer error: {e}")

        def _serve_local_mkv(self, body: bool):
            assert local_hdr is not None
            self.close_connection = True
            if not body:
                self.send_response(200)
                self.send_header("Content-Type", "video/x-matroska")
                self._send_cors_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                return
            proc = None
            try:
                proc = local_hdr.spawn_mkv_process()
                assert proc.stdout is not None
                first = proc.stdout.read(CHUNK)
                if not first:
                    self._status(502)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/x-matroska")
                self._send_cors_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(first)
                stats.sent(len(first))
                while chunk := proc.stdout.read(CHUNK):
                    self.wfile.write(chunk)
                    stats.sent(len(chunk))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                log(f"{self.client_address[0]:<15} WARNING local HDR MKV error: {e}")
            finally:
                if proc is not None:
                    local_hdr.release_mkv_process(proc)

        def _serve_local_hls(self, name: str, body: bool):
            assert local_hdr is not None
            if name == "index.m3u8":
                data = local_hdr.media_playlist_bytes()
                if not data:
                    return self._status(502)
                return self._send_bytes(200, "application/vnd.apple.mpegurl",
                                        data, body, {"Cache-Control": "no-cache"})
            if name == "subs.m3u8":
                return self._send_bytes(200, "application/vnd.apple.mpegurl",
                                        local_hdr.subtitle_playlist_bytes(), body,
                                        {"Cache-Control": "no-cache"})
            if name == "subs.vtt":
                sub = src.selected_subtitle_track()
                if not sub:
                    return self._status(404)
                return self._proxy(src.external_subtitle_url(sub.index, "vtt"), body)
            path = local_hdr.hls_file_path(name)
            if not path:
                return self._status(404)
            return self._serve_local_file(path, _segment_content_type(name), body)

        def _serve_cached_hls(self, name: str, body: bool):
            assert hls_buffer is not None
            hls_buffer.start()
            if name == "index.m3u8":
                if not hls_buffer.wait_ready(30.0) or not hls_buffer.index_bytes:
                    return self._status(502)
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                if "from" in qs:
                    try:
                        from_idx = int(qs["from"][0])
                    except ValueError:
                        from_idx = 0
                    raw_idx = hls_buffer.raw_index_bytes(from_idx)
                    if not raw_idx:
                        return self._status(502)
                    return self._send_bytes(200, "application/vnd.apple.mpegurl",
                                            raw_idx, body, {"Cache-Control": "no-cache"})
                return self._send_bytes(200, "application/vnd.apple.mpegurl",
                                        hls_buffer.index_bytes, body,
                                        {"Cache-Control": "no-cache"})
            try:
                path = hls_buffer.get_segment(name)
            except KeyError:
                return self._status(404)
            if not path:
                return self._status(502)
            return self._serve_local_file(path, _segment_content_type(name), body)

        def _send_416(self, total_or_written: int):
            self.send_response(416)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes */{max(0, int(total_or_written))}")
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _serve_completed_mkv(self, mb, range_hdr: Optional[str]):
            total = mb.total_size
            parsed_r = _parse_range(range_hdr, total)
            if parsed_r is None:
                return self._send_416(total)
            start, end, status = parsed_r
            if total > 0 and mb.is_range_evicted(start, end):
                return self._send_416(total)
            length = max(0, end - start + 1) if total > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self._send_cors_headers()
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.end_headers()
            if length == 0:
                return
            try:
                mb.read_range_into(self.wfile, start, end, stats)
            except (_Stopped, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except OSError as e:
                self.close_connection = True
                log(f"{self.client_address[0]:<15} WARNING MKV buffer error: {e}")

        def _serve_growing_mkv(self, mb, body: bool):
            mb.start()
            if not body:
                if mb.complete:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/x-matroska")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(mb.total_size))
                    self._send_cors_headers()
                    self.end_headers()
                else:
                    self.close_connection = True
                    self.send_response(200)
                    self.send_header("Content-Type", "video/x-matroska")
                    self.send_header("Accept-Ranges", "bytes")
                    self._send_cors_headers()
                    self.send_header("Connection", "close")
                    self.end_headers()
                return

            if not mb.complete:
                ready = mb.wait_header_ready(45.0)
                if not ready and mb.current_size() <= 0:
                    return self._status(502)

            range_hdr = self.headers.get("Range")
            if mb.complete:
                return self._serve_completed_mkv(mb, range_hdr)

            # Plain non-Range GET on an in-progress MKV -> clean 200 OK (no fake Content-Length)
            if not range_hdr:
                if mb.has_evictions():
                    return self._status(502)
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Accept-Ranges", "bytes")
                self._send_cors_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    mb.read_stream_into(self.wfile, stats, start=0)
                    with contextlib.suppress(OSError):
                        self.wfile.flush()
                except (_Stopped, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                except OSError as e:
                    log(f"{self.client_address[0]:<15} WARNING MKV stream error: {e}")
                return

            # In-progress Range GET -> growing-MKV HTTP 206 / 416 protocol (VLC libhttps + libmkv)
            parsed_grow = _parse_growing_range(range_hdr)
            if parsed_grow is None:
                return self._send_416(mb.current_size())
            start, req_end = parsed_grow

            written, complete, evicted = mb.check_offset(start)
            if complete:
                return self._serve_completed_mkv(mb, range_hdr)
            if evicted or start > written + MAX_RANGE_LOOKAHEAD:
                return self._send_416(written)
            if start >= written:
                written, complete, evicted = mb.wait_offset(start, timeout=5.0)
                if complete:
                    return self._serve_completed_mkv(mb, range_hdr)
                if evicted or start >= written:
                    return self._send_416(written)

            virtual_total = max(VIRTUAL_MKV_TOTAL, written + VIRTUAL_MKV_HEADROOM)
            if req_end is None:
                if mb.has_evictions() and mb.is_range_evicted(start, max(start, written - 1)):
                    return self._send_416(written)
                self.close_connection = True
                self.send_response(206)
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{virtual_total - 1}/{virtual_total}")
                self._send_cors_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    mb.read_stream_into(self.wfile, stats, start=start, max_end=virtual_total - 1)
                    with contextlib.suppress(OSError):
                        self.wfile.flush()
                except (_Stopped, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                except OSError as e:
                    log(f"{self.client_address[0]:<15} WARNING MKV stream error: {e}")
                return

            end = min(req_end, virtual_total - 1)
            if end < written:
                if mb.is_range_evicted(start, end):
                    return self._send_416(written)
                length = end - start + 1
                self.send_response(206)
                self.send_header("Content-Type", "video/x-matroska")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{virtual_total}")
                self.send_header("Content-Length", str(length))
                self._send_cors_headers()
                self.end_headers()
                try:
                    mb.read_range_into(self.wfile, start, end, stats)
                except (_Stopped, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True
                except OSError as e:
                    self.close_connection = True
                    log(f"{self.client_address[0]:<15} WARNING MKV stream error: {e}")
                return

            if mb.has_evictions() and mb.is_range_evicted(start, max(start, written - 1)):
                return self._send_416(written)
            self.close_connection = True
            self.send_response(206)
            self.send_header("Content-Type", "video/x-matroska")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{virtual_total}")
            self._send_cors_headers()
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                mb.read_stream_into(self.wfile, stats, start=start, max_end=end)
                with contextlib.suppress(OSError):
                    self.wfile.flush()
            except (_Stopped, BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except OSError as e:
                log(f"{self.client_address[0]:<15} WARNING MKV stream error: {e}")

        def _serve_mkv_buffer(self, body: bool):
            mb = get_mkv_buffer() if get_mkv_buffer is not None else None
            if mb is None:
                return self._proxy(src.progressive_url(), body)
            return self._serve_growing_mkv(mb, body)

        def _serve_ass_remux_mkv(self, body: bool, start_secs: float = 0.0):
            assert ass_remux is not None
            self.close_connection = True
            if not body:
                self.send_response(200)
                self.send_header("Content-Type", "video/x-matroska")
                self._send_cors_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                return
            proc = None
            try:
                proc, first = ass_remux.spawn_with_retry(start_secs, use_hls=False)
                if proc is None or not proc.stdout:
                    log(f"{self.client_address[0]:<15} WARNING Soft subtitle MKV remux failed "
                        f"({ass_remux.last_error_summary()}) — falling back to Jellyfin MKV stream")
                    return self._proxy(src.progressive_url(), body)
                self.send_response(200)
                self.send_header("Content-Type", "video/x-matroska")
                self._send_cors_headers()
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(first)
                stats.sent(len(first))
                while chunk := proc.stdout.read(CHUNK):
                    self.wfile.write(chunk)
                    stats.sent(len(chunk))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except Exception as e:
                log(f"{self.client_address[0]:<15} WARNING Soft subtitle MKV remux error: {e}")
            finally:
                if proc is not None:
                    ass_remux.release_process(proc)

        def _proxy(self, upstream, body, playlist=False, is_master=False, strip_subs=False):
            hdrs = src.headers()
            if "Range" in self.headers:
                hdrs["Range"] = self.headers["Range"]
            req = urllib.request.Request(upstream, headers=hdrs,
                                         method="GET" if body else "HEAD")
            started = False
            try:
                with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
                    if playlist:
                        txt = strip_api_key(r.read().decode("utf-8", errors="replace"))
                        if is_master:
                            sub_track = src.selected_subtitle_track()
                            fb_name = (f"Subtitle #{src.s.subtitle_index}"
                                       if src.s.subtitle_index is not None else "Subtitles")
                            txt = ensure_hls_master_subtitles(
                                txt, sub_track,
                                expect_sub=src.has_hls_text_subtitle(),
                                strip_subs=strip_subs,
                                fallback_name=fb_name,
                            )
                        data = txt.encode("utf-8")
                        started = True
                        self._send_bytes(r.status, "application/vnd.apple.mpegurl",
                                         data, body, {"Cache-Control": "no-cache"})
                        return
                    started = True
                    self.send_response(r.status)
                    has_cl = False
                    for k, v in r.headers.items():
                        if k.lower() in KEEP:
                            if k.lower() == "content-length":
                                has_cl = True
                            self.send_header(k, v)
                    self._send_cors_headers()
                    if not has_cl:
                        self.send_header("Connection", "close")
                        self.close_connection = True
                    self.end_headers()
                    if body:
                        is_mkv_probe = (
                            "/stream.mkv" in urllib.parse.urlsplit(upstream).path
                            and not src.is_static_direct()
                        )
                        hdr_buf = bytearray() if is_mkv_probe else None
                        hdr_logged = False
                        expect_emb_sub = False
                        if is_mkv_probe:
                            sel_sub = src.selected_subtitle_track()
                            expect_emb_sub = (
                                src.s.subtitle_index is not None
                                and not src.subtitle_burned_in()
                                and not (sel_sub is not None and sel_sub.is_external)
                            )
                            log(f"{self.client_address[0]:<15} Jellyfin MKV (live): {_describe_mkv_query(upstream)}")
                        while chunk := r.read(CHUNK):
                            if hdr_buf is not None and not hdr_logged and len(hdr_buf) < 262144:
                                hdr_buf.extend(chunk[:262144 - len(hdr_buf)])
                                if b"\x1f\x43\xb6\x75" in hdr_buf or len(hdr_buf) >= 262144:
                                    summary = inspect_mkv_header(bytes(hdr_buf))
                                    if summary is not None:
                                        hdr_logged = True
                                        pfx = "WARNING " if (expect_emb_sub and "subtitle " not in summary) else ""
                                        log(f"{pfx}MKV header (from Jellyfin): {summary}")
                                        hdr_buf.clear()
                            self.wfile.write(chunk)
                            stats.sent(len(chunk))
                        if hdr_buf is not None and not hdr_logged and hdr_buf:
                            summary = inspect_mkv_header(bytes(hdr_buf))
                            if summary is not None:
                                pfx = "WARNING " if (expect_emb_sub and "subtitle " not in summary) else ""
                                log(f"{pfx}MKV header (from Jellyfin): {summary}")
            except urllib.error.HTTPError as e:
                if not started:
                    self._status(e.code)
                else:
                    self.close_connection = True
            except urllib.error.URLError as e:
                log(f"{self.client_address[0]:<15} WARNING Jellyfin unreachable: {e.reason}")
                if not started:
                    self._status(502)
                else:
                    self.close_connection = True
            except TimeoutError:
                log(f"{self.client_address[0]:<15} WARNING Jellyfin timed out")
                if not started:
                    self._status(504)
                else:
                    self.close_connection = True
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

        def _proxy_vtt(self, upstream, body, add_ts_map=False, mpegts_pts: int = 0):
            req = urllib.request.Request(upstream, headers=src.headers(), method="GET")
            try:
                with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
                    data = clean_webvtt_bytes(r.read(), add_ts_map=add_ts_map,
                                              mpegts_pts=mpegts_pts)
                    self._send_bytes(r.status, "text/vtt; charset=utf-8",
                                     data, body, {"Cache-Control": "no-cache"})
            except urllib.error.HTTPError as e:
                self._status(e.code)
            except urllib.error.URLError as e:
                log(f"{self.client_address[0]:<15} WARNING Jellyfin unreachable: {e.reason}")
                self._status(502)
            except TimeoutError:
                log(f"{self.client_address[0]:<15} WARNING Jellyfin timed out")
                self._status(504)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

        def _serve_progressive_mkv(self, body: bool):
            if file_buffer is not None:
                return self._serve_file_buffer(body)
            if get_mkv_buffer is not None and get_mkv_buffer() is not None:
                return self._serve_mkv_buffer(body)
            if local_hdr is not None:
                return self._serve_local_mkv(body)
            if get_live_mkv is not None and not src.is_static_direct():
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                ss: Optional[float] = None
                if "ss" in qs:
                    try:
                        ss = max(0.0, float(qs["ss"][0]))
                    except ValueError:
                        ss = None
                seq: Optional[int] = None
                if "v" in qs:
                    try:
                        seq = int(qs["v"][0])
                    except ValueError:
                        seq = None
                lm = get_live_mkv(ss, seq)
                if lm is not None:
                    return self._serve_growing_mkv(lm, body)
            if ass_remux is not None:
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                ss_val = 0.0
                if "ss" in qs:
                    try:
                        ss_val = max(0.0, float(qs["ss"][0]))
                    except ValueError:
                        ss_val = 0.0
                return self._serve_ass_remux_mkv(body, start_secs=ss_val)
            return self._proxy(src.progressive_url(), body)

        def _serve_vlc_playlist(self, body: bool):
            if local_hdr is not None and buffered:
                target_path = master_path
            else:
                target_path = media_mkv_path
            raw_host = re.sub(r"[\r\n\s/]+", "", (self.headers.get("Host") or ""))
            stream_url = f"http://{raw_host}{target_path}" if raw_host else target_path
            return self._send_bytes(200, "audio/x-mpegurl; charset=utf-8",
                                    render_vlc_m3u(src, stream_url), body,
                                    {"Cache-Control": "no-cache"})

        def _route(self, body):
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/", "/index.html"):
                ua = self.headers.get("User-Agent", "")
                if is_browser(ua):
                    if hls_buffer is not None and body:
                        hls_buffer.start()
                    return self._send_bytes(200, "text/html; charset=utf-8", html, body)
                if is_m3u_player(ua):
                    return self._serve_vlc_playlist(body)
                if file_buffer is not None:
                    return self._serve_file_buffer(body)
                if get_mkv_buffer is not None and get_mkv_buffer() is not None:
                    return self._serve_mkv_buffer(body)
                if ass_remux is not None:
                    return self._serve_progressive_mkv(body)
                if hls_buffer is not None or (local_hdr is not None and buffered):
                    return self._status(302, master_path)
                if local_hdr is not None:
                    return self._serve_local_mkv(body)
                if get_live_mkv is not None and not src.is_static_direct():
                    return self._serve_progressive_mkv(body)
                return self._proxy(src.progressive_url(), body)   # other players
            if path in ("/player", "/player.html"):
                if hls_buffer is not None and body:
                    hls_buffer.start()
                return self._send_bytes(200, "text/html; charset=utf-8", html, body)
            if path in ("/vlc", "/playlist.m3u", "/playlist.m3u8"):
                return self._serve_vlc_playlist(body)
            if path in ("/stream.mkv", "/stream") or (
                path.startswith("/media/") and path.lower().endswith(".mkv")
            ):
                return self._serve_progressive_mkv(body)
            if path in ("/stream.m3u8", "/master.m3u8", "/hls"):
                return self._status(302, master_path)
            if path == "/favicon.ico":
                return self._status(204)
            if path == "/_player/meta":
                if player_ctrl is None:
                    return self._status(404)
                body_bytes = json.dumps(player_ctrl.meta_dict(), ensure_ascii=False).encode("utf-8")
                return self._send_bytes(200, "application/json", body_bytes, body,
                                        {"Cache-Control": "no-cache"})
            if path == master_path:
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                strip_subs = "sidecar" in qs.get("sub", [])
                if local_hdr is not None:
                    try:
                        local_hdr.ensure_hls_started()
                    except Exception as e:
                        log(f"{self.client_address[0]:<15} WARNING local HDR HLS error: {e}")
                        return self._status(502)
                    data = local_hdr.master_playlist_bytes()
                    if strip_subs:
                        data = ensure_hls_master_subtitles(
                            data.decode("utf-8", errors="replace"),
                            src.selected_subtitle_track(),
                            expect_sub=False, strip_subs=True,
                        ).encode("utf-8")
                    return self._send_bytes(200, "application/vnd.apple.mpegurl",
                                            data, body,
                                            {"Cache-Control": "no-cache"})
                if hls_buffer is not None:
                    hls_buffer.start()
                    if hls_buffer.wait_ready(30.0) and hls_buffer.master_bytes:
                        data = (hls_buffer.master_nosub_bytes
                                if (strip_subs and hls_buffer.master_nosub_bytes is not None)
                                else hls_buffer.master_bytes)
                        return self._send_bytes(200, "application/vnd.apple.mpegurl",
                                                data, body,
                                                {"Cache-Control": "no-cache"})
                    if hls_buffer.unusable:
                        return self._proxy(src.hls_master_url(), body, playlist=True,
                                           is_master=True, strip_subs=strip_subs)
                    return self._status(502)
                return self._proxy(src.hls_master_url(), body, playlist=True,
                                   is_master=True, strip_subs=strip_subs)
            if hls_buffer is not None and path.startswith(cached_prefix):
                return self._serve_cached_hls(path[len(cached_prefix):], body)
            if local_hdr is not None and path.startswith(local_hls_prefix):
                return self._serve_local_hls(path[len(local_hls_prefix):], body)
            if path == subtitles_m3u8_path:
                if not src.has_hls_text_subtitle():
                    return self._status(404)
                vtt_name = "subtitles.vtt" if src.uses_fmp4_hls() else "subtitles-hls.vtt"
                dur = src.info.runtime_seconds if src.info else None
                return self._send_bytes(200, "application/vnd.apple.mpegurl",
                                        render_hls_subtitle_playlist(dur, vtt_name), body,
                                        {"Cache-Control": "no-cache"})
            if path == subtitles_vtt_path:
                if not src.has_hls_text_subtitle():
                    return self._status(404)
                return self._proxy_vtt(
                    src.external_subtitle_url(src.s.subtitle_index, "vtt"),
                    body, add_ts_map=False,
                )
            if path == subtitles_hls_vtt_path:
                if not src.has_hls_text_subtitle():
                    return self._status(404)
                add_ts = not src.uses_fmp4_hls()
                ts_pts = (hls_buffer.get_mpegts_start_pts()
                          if (add_ts and hls_buffer is not None) else 0)
                return self._proxy_vtt(
                    src.external_subtitle_url(src.s.subtitle_index, "vtt"),
                    body, add_ts_map=add_ts, mpegts_pts=ts_pts,
                )
            if path.startswith(src.prefix):
                return self._proxy(src.upstream_for(self.path), body,
                                   playlist=path.lower().endswith(".m3u8"))
            return self._status(404)

        def do_OPTIONS(self):
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_HEAD(self):
            if urllib.parse.urlsplit(self.path).path == "/_internal/raw":
                self._serve_internal_raw(False)
                return
            stats.begin(self.client_address[0])
            try:
                self._route(False)
            finally:
                stats.end()

        def _read_json_body(self, max_bytes: int = 2048) -> Optional[dict]:
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else 0
            except ValueError:
                return None
            if length < 0 or length > max_bytes:
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                return None
            return data if isinstance(data, dict) else None

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if path == "/_player/state":
                if player_ctrl is None:
                    return self._status(404)
                data = self._read_json_body()
                if data is None:
                    return self._status(400)
                t_val = data.get("t")
                dur_val = data.get("dur")
                paused = bool(data.get("paused", False))
                sid = str(data.get("stream_id") or "")
                if not isinstance(t_val, (int, float)) or t_val < 0:
                    return self._status(400)
                dur = float(dur_val) if isinstance(dur_val, (int, float)) and dur_val > 0 else None
                player_ctrl.record_state(float(t_val), dur, paused, stream_id=sid)
                return self._status(204)
            if path == "/_player/nav":
                if player_ctrl is None:
                    return self._status(404)
                data = self._read_json_body()
                if data is None:
                    return self._status(400)
                ok = player_ctrl.request_nav(str(data.get("action") or ""))
                return self._status(202 if ok else 400)
            return self._status(404)

        def do_GET(self):
            if urllib.parse.urlsplit(self.path).path == "/_internal/raw":
                self._serve_internal_raw(True)
                return
            stats.begin(self.client_address[0])
            try:
                self._route(True)
            finally:
                stats.end()

    return Relay


class _RelayHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, log):
        self._log = log
        super().__init__(address, handler)

    def handle_error(self, request, client_address):   # never print tracebacks over the TUI
        self._log(f"{client_address[0]:<15} error: {sys.exc_info()[1]!r}")


def _is_lan_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return (addr.version == 4 and addr.is_private and not addr.is_loopback
            and addr not in ipaddress.ip_network("100.64.0.0/10"))  # skip Tailscale IPs


def get_lan_ip():
    for iface in ("en0", "en1", "en2"):
        try:
            out = subprocess.run(["ipconfig", "getifaddr", iface], capture_output=True,
                                 text=True, timeout=2).stdout.strip()
        except Exception:
            out = ""
        if _is_lan_ipv4(out):
            return out
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.168.255.255", 1))
            ip = s.getsockname()[0]
        if _is_lan_ipv4(ip):
            return ip
    except OSError:
        pass
    return None


def open_in_safari(url: str) -> None:
    try:
        subprocess.Popen(["open", "-a", "Safari", url],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def copy_to_clipboard(text: str) -> bool:
    try:
        r = subprocess.run(["/usr/bin/pbcopy"], input=text.encode("utf-8"),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
        return r.returncode == 0
    except Exception:
        return False


def find_vlc_app() -> Optional[Path]:
    for cand in (Path("/Applications/VLC.app"), Path.home() / "Applications" / "VLC.app"):
        if cand.exists():
            return cand
    return None


def find_vlc_binary() -> Optional[str]:
    env_bin = (os.environ.get("JELLYFIN_RELAY_VLC_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    app = find_vlc_app()
    if app is not None:
        exe = app / "Contents" / "MacOS" / "VLC"
        if exe.is_file() and os.access(exe, os.X_OK):
            return str(exe)
    which = shutil.which("vlc")
    if which and os.path.isfile(which) and os.access(which, os.X_OK):
        return which
    return None


_TERM_BUNDLE_MAP = {
    "apple_terminal": "com.apple.Terminal",
    "iterm.app": "com.googlecode.iterm2",
    "warpterminal": "dev.warp.Warp-Stable",
    "ghostty": "com.mitchellh.ghostty",
    "alacritty": "org.alacritty",
    "kitty": "net.kovidgoyal.kitty",
    "wezterm": "com.github.wez.wezterm",
    "vscode": "com.microsoft.VSCode",
    "cursor": "com.todesktop.230313mzl4w4u92",
}
_APPKIT_BRIDGE: Optional[dict] = None
_APPKIT_BRIDGE_FAILED: bool = False


def _host_terminal_bundle_id() -> Optional[str]:
    bid = (os.environ.get("__CFBundleIdentifier") or "").strip()
    if bid:
        return bid
    term = (os.environ.get("TERM_PROGRAM") or "").strip().lower()
    return _TERM_BUNDLE_MAP.get(term)


def _get_appkit_bridge() -> Optional[dict]:
    global _APPKIT_BRIDGE, _APPKIT_BRIDGE_FAILED
    if _APPKIT_BRIDGE is not None:
        return _APPKIT_BRIDGE
    if _APPKIT_BRIDGE_FAILED or sys.platform != "darwin":
        return None
    try:
        import ctypes
        import ctypes.util
        objc_path = ctypes.util.find_library("objc")
        appkit_path = ctypes.util.find_library("AppKit")
        if not objc_path or not appkit_path:
            _APPKIT_BRIDGE_FAILED = True
            return None
        objc = ctypes.cdll.LoadLibrary(objc_path)
        ctypes.cdll.LoadLibrary(appkit_path)
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
        objc.objc_autoreleasePoolPush.argtypes = []
        objc.objc_autoreleasePoolPop.restype = None
        objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
        msg_addr = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
        _APPKIT_BRIDGE = {
            "objc": objc,
            "ns_app_cls": objc.objc_getClass(b"NSRunningApplication"),
            "ns_str_cls": objc.objc_getClass(b"NSString"),
            "sel_by_pid": objc.sel_registerName(b"runningApplicationWithProcessIdentifier:"),
            "sel_by_bid": objc.sel_registerName(b"runningApplicationsWithBundleIdentifier:"),
            "sel_utf8": objc.sel_registerName(b"stringWithUTF8String:"),
            "sel_policy": objc.sel_registerName(b"activationPolicy"),
            "sel_hide": objc.sel_registerName(b"hide"),
            "sel_unhide": objc.sel_registerName(b"unhide"),
            "sel_is_hidden": objc.sel_registerName(b"isHidden"),
            "sel_is_active": objc.sel_registerName(b"isActive"),
            "sel_activate": objc.sel_registerName(b"activateWithOptions:"),
            "sel_count": objc.sel_registerName(b"count"),
            "sel_at": objc.sel_registerName(b"objectAtIndex:"),
            "send_pid": ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)(msg_addr),
            "send_cstr": ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p)(msg_addr),
            "send_obj": ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(msg_addr),
            "send_long": ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(msg_addr),
            "send_bool": ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)(msg_addr),
            "send_ulong_bool": ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(msg_addr),
            "send_ulong": ctypes.CFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)(msg_addr),
            "send_idx": ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong)(msg_addr),
        }
        return _APPKIT_BRIDGE
    except Exception:
        _APPKIT_BRIDGE_FAILED = True
        return None


def _macos_vlc_window_state(vlc_pid: int) -> Optional[tuple[bool, bool]]:
    """Return (is_hidden, is_active) for a regular macOS VLC app process, or None."""
    if sys.platform != "darwin" or vlc_pid <= 0:
        return None
    b = _get_appkit_bridge()
    if not b or not b["ns_app_cls"]:
        return None
    objc = b["objc"]
    pool = objc.objc_autoreleasePoolPush()
    try:
        app = b["send_pid"](b["ns_app_cls"], b["sel_by_pid"], int(vlc_pid))
        if not app:
            return None
        if b["send_long"](app, b["sel_policy"]) != 0:
            return None
        is_hidden = bool(b["send_bool"](app, b["sel_is_hidden"]))
        is_active = bool(b["send_bool"](app, b["sel_is_active"]))
        return (is_hidden, is_active)
    except Exception:
        return None
    finally:
        objc.objc_autoreleasePoolPop(pool)


def _macos_set_vlc_visibility(vlc_pid: int, visible: bool, focus_terminal: bool = True) -> bool:
    """Hide/unhide a regular macOS VLC app process via AppKit without Accessibility prompts."""
    if sys.platform != "darwin" or vlc_pid <= 0:
        return False
    b = _get_appkit_bridge()
    if not b or not b["ns_app_cls"]:
        return False
    objc = b["objc"]
    pool = objc.objc_autoreleasePoolPush()
    try:
        app = b["send_pid"](b["ns_app_cls"], b["sel_by_pid"], int(vlc_pid))
        if not app:
            return False
        # Only touch real GUI regular apps (policy 0); skip non-GUI stub scripts in tests.
        if b["send_long"](app, b["sel_policy"]) != 0:
            return False
        if visible:
            b["send_bool"](app, b["sel_unhide"])
            b["send_ulong_bool"](app, b["sel_activate"], 3)
            return True
        if focus_terminal:
            bid = _host_terminal_bundle_id()
            if bid and b["ns_str_cls"]:
                ns_bid = b["send_cstr"](b["ns_str_cls"], b["sel_utf8"], bid.encode("utf-8"))
                if ns_bid:
                    arr = b["send_obj"](b["ns_app_cls"], b["sel_by_bid"], ns_bid)
                    if arr and b["send_ulong"](arr, b["sel_count"]) > 0:
                        t_app = b["send_idx"](arr, b["sel_at"], 0)
                        if t_app:
                            b["send_ulong_bool"](t_app, b["sel_activate"], 2)
        return bool(b["send_bool"](app, b["sel_hide"]))
    except Exception:
        return False
    finally:
        objc.objc_autoreleasePoolPop(pool)


def open_in_vlc(url: str) -> bool:
    app = find_vlc_app()
    if not app:
        return False
    try:
        subprocess.Popen(["open", "-a", str(app), url],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception:
        return False


def _find_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class VlcSnapshot:
    state: str = "Starting"       # Starting | PLAYING | PAUSED | Stopped | Error
    connected: bool = False
    current_time: Optional[float] = None
    duration: Optional[float] = None
    volume: Optional[float] = None
    title: str = ""
    error: str = ""
    fullscreen: bool = False
    minimized: bool = False
    kiosk_mode: bool = False


class VlcSession:
    """Launch and control a local VLC instance directly via its localhost HTTP interface."""

    def __init__(self, log, vlc_binary: Optional[str] = None,
                 http_port: Optional[int] = None, http_password: Optional[str] = None,
                 kiosk_fullscreen: bool = False, window_controller: Any = None,
                 is_hidden_probe: Any = None,
                 hide_retry_delays: tuple[float, ...] = (0.08, 0.22, 0.34, 0.45, 0.60, 0.90)):
        self.log = log
        self._vlc_binary = vlc_binary
        self.http_port = int(http_port) if http_port else _find_loopback_port()
        self.http_password = http_password if http_password is not None else secrets.token_urlsafe(16)
        self._auth_header = "Basic " + base64.b64encode(
            f":{self.http_password}".encode("utf-8")
        ).decode("ascii")
        self.kiosk_fullscreen: bool = bool(kiosk_fullscreen)
        self._window_controller = window_controller
        self._is_hidden_probe = is_hidden_probe
        self._hide_retry_delays: tuple[float, ...] = tuple(hide_retry_delays)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self.connected: bool = False
        self.state: str = "Starting"
        self.current_time: Optional[float] = None
        self.last_update: float = 0.0
        self.duration: Optional[float] = None
        self.volume_level: Optional[float] = None
        self.title: str = ""
        self.error: str = ""
        self.fullscreen: bool = False
        self.minimized: bool = False
        self._hide_gen: int = 0
        self._saw_fullscreen: bool = False
        self._saw_active_play: bool = False
        self._resuming_until: float = 0.0
        self._time_offset: float = 0.0
        self._sub_temp_dir: Optional[Path] = None
        self._logged_vlc_tracks: bool = False
        self._expect_embedded_sub: bool = False

    def is_alive(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _set_window_visible(self, visible: bool) -> bool:
        if self._window_controller is not None:
            try:
                return bool(self._window_controller(visible))
            except Exception:
                return False
        proc = self._proc
        if proc is not None and proc.poll() is None:
            return _macos_set_vlc_visibility(proc.pid, visible, focus_terminal=not visible)
        return False

    def _is_window_hidden(self) -> Optional[bool]:
        if self._is_hidden_probe is not None:
            try:
                return bool(self._is_hidden_probe())
            except Exception:
                return None
        if self._window_controller is not None:
            return True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            st = _macos_vlc_window_state(proc.pid)
            return st[0] if st is not None else None
        return None

    def _schedule_hide_settle(self) -> None:
        """Re-hide VLC if leaveFullscreen's post-animation hasEndedFullscreen re-opens its window."""
        if not self._hide_retry_delays:
            return
        if self._window_controller is not None and self._is_hidden_probe is None:
            return
        with self._lock:
            self._hide_gen += 1
            gen = self._hide_gen

        def _settle() -> None:
            prev = 0.0
            for delay in self._hide_retry_delays:
                delta = max(0.0, float(delay) - prev)
                prev = float(delay)
                if self._stop_event.wait(delta):
                    return
                with self._lock:
                    if self._hide_gen != gen or not self.minimized or self._stop_event.is_set():
                        return
                if not self.is_alive():
                    return
                if self._is_hidden_probe is not None:
                    hidden = self._is_window_hidden()
                    if hidden is False:
                        self._set_window_visible(False)
                else:
                    proc = self._proc
                    if proc is None or proc.poll() is not None:
                        return
                    st = _macos_vlc_window_state(proc.pid)
                    if st is not None and not st[0]:
                        _macos_set_vlc_visibility(proc.pid, False, focus_terminal=bool(st[1]))

        threading.Thread(target=_settle, name="vlc-hide-settle", daemon=True).start()

    def _estimated_position(self) -> Optional[float]:
        if self.current_time is None:
            return None
        if self.state == "PLAYING" and self.last_update > 0:
            pos = self.current_time + max(0.0, time.monotonic() - self.last_update)
            if self.duration and self.duration > 0:
                return min(pos, self.duration)
            return pos
        return self.current_time

    def _http_request(self, path: str, timeout: float = 2.0) -> Optional[dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.http_port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"Authorization": self._auth_header})
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                return None
            data = json.loads(raw.decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
        finally:
            with contextlib.suppress(Exception):
                conn.close()

    def _apply_status(self, data: dict) -> tuple[bool, bool]:
        raw_state = str(data.get("state") or "").strip().lower()
        mapped = {
            "playing": "PLAYING",
            "paused": "PAUSED",
            "stopped": "Stopped",
        }.get(raw_state)
        raw_time = data.get("time")
        raw_len = data.get("length")
        raw_vol = data.get("volume")
        has_fs_key = "fullscreen" in data
        now_fs = bool(data.get("fullscreen")) if has_fs_key else False
        track_log_item: Optional[tuple[str, bool]] = None
        with self._lock:
            self.connected = True
            self.error = ""
            if not self._logged_vlc_tracks:
                tsum = _summarize_vlc_status_tracks(data)
                if tsum is not None:
                    self._logged_vlc_tracks = True
                    track_log_item = (tsum, self._expect_embedded_sub)
            if mapped:
                self.state = mapped
            if isinstance(raw_time, (int, float)) and raw_time >= 0:
                self.current_time = float(raw_time) + self._time_offset
                self.last_update = time.monotonic()
            if isinstance(raw_len, (int, float)) and raw_len > 0:
                self.duration = float(raw_len) + self._time_offset
            if isinstance(raw_vol, (int, float)) and raw_vol >= 0:
                self.volume_level = float(raw_vol) / 256.0
            was_fs = self.fullscreen
            if has_fs_key:
                self.fullscreen = now_fs
            if mapped == "PLAYING":
                self._saw_active_play = True
            now_mono = time.monotonic()
            trig_exit_fs = False
            trig_eof = False
            if has_fs_key and now_fs:
                self._saw_fullscreen = True
                if self.minimized:
                    self._hide_gen += 1
                self.minimized = False
            elif (self.kiosk_fullscreen and self._saw_fullscreen and was_fs
                  and has_fs_key and not now_fs and now_mono >= self._resuming_until
                  and mapped != "Stopped"):
                self._saw_fullscreen = False
                self.minimized = True
                self.state = "PAUSED"
                trig_exit_fs = True
            if (self.kiosk_fullscreen and self._saw_active_play and mapped == "Stopped"
                    and not self.minimized and not self._stop_event.is_set()):
                self._saw_fullscreen = False
                self.minimized = True
                trig_eof = True
        if track_log_item is not None:
            tsum, expect_sub = track_log_item
            tlow = tsum.lower()
            if expect_sub and ("Subtitle" not in tsum or "undf" in tlow or "unidentified" in tlow):
                self.log(f"WARNING VLC tracks: {tsum}")
            else:
                self.log(f"VLC tracks: {tsum}")
        return (trig_exit_fs, trig_eof)

    def _handle_status_triggers(self, trig_exit_fs: bool, trig_eof: bool) -> None:
        if trig_exit_fs:
            with contextlib.suppress(Exception):
                d2 = self._http_request("/requests/status.json?command=pl_forcepause", timeout=1.5)
                if d2 is not None:
                    self._apply_status(d2)
            self._set_window_visible(False)
            self._schedule_hide_settle()
            self.log("VLC exited fullscreen — paused & hidden (press Enter or f to resume)")
        elif trig_eof:
            self._set_window_visible(False)
            self._schedule_hide_settle()

    def _download_subtitle_file(self, url: str, headers: Optional[dict],
                                offset_secs: float = 0.0,
                                subtitle_name: Optional[str] = None,
                                subtitle_lang: Optional[str] = None) -> Optional[Path]:
        tmp = Path(tempfile.mkdtemp(prefix="jellyfin-relay-sub-"))
        self._sub_temp_dir = tmp
        is_ass = urllib.parse.urlsplit(url).path.lower().endswith("stream.ass")
        ext = ".ass" if is_ass else ".vtt"
        stem = re.sub(r'[\\/:*?"<>|\r\n\x00]+', " ", (subtitle_name or "")).strip(" .") or "subtitle"
        lang_tag = re.sub(r"[^a-zA-Z0-9_-]+", "", (subtitle_lang or "")).strip().lower()
        if lang_tag and f".{lang_tag}" not in stem.lower() and lang_tag not in stem.lower():
            stem = f"{stem}.{lang_tag}"
        sub_path = tmp / f"{stem}{ext}"
        try:
            req = urllib.request.Request(url, headers=headers or {}, method="GET")
            with urllib.request.urlopen(req, timeout=UPSTREAM_TIMEOUT) as r:
                data = r.read()
            if is_ass:
                raw = prepare_ass_bytes(data, title=subtitle_name or "", offset_secs=offset_secs)
            else:
                raw = clean_webvtt_bytes(data, add_ts_map=False)
                if offset_secs > 0:
                    raw = shift_webvtt_bytes(raw, offset_secs)
            sub_path.write_bytes(raw)
            return sub_path
        except Exception as e:
            self.log(f"WARNING VLC subtitle download failed: {_short_error(e)}")
            shutil.rmtree(tmp, ignore_errors=True)
            self._sub_temp_dir = None
            return None

    def start_playback(self, stream_url: str, title: str,
                       start_position_secs: float = 0.0,
                       time_offset_secs: float = 0.0,
                       duration_secs: Optional[float] = None,
                       subtitle_track_index: Optional[int] = None,
                       subtitle_vtt_url: Optional[str] = None,
                       subtitle_headers: Optional[dict] = None,
                       subtitle_offset_secs: float = 0.0,
                       subtitle_name: Optional[str] = None,
                       subtitle_lang: Optional[str] = None) -> None:
        binary = self._vlc_binary or find_vlc_binary()
        with self._lock:
            self.title = title or "Jellyfin Relay"
            self.duration = duration_secs if (duration_secs and duration_secs > 0) else None
            self._time_offset = max(0.0, float(time_offset_secs or 0.0))
            if start_position_secs > 0:
                self.current_time = float(start_position_secs) + self._time_offset
                self.last_update = time.monotonic()
            elif self._time_offset > 0:
                self.current_time = self._time_offset
                self.last_update = time.monotonic()
        if not binary:
            msg = "VLC not found — install VLC in /Applications/VLC.app (or put vlc on PATH)."
            with self._lock:
                self.state = "Error"
                self.error = msg
            self.log(f"WARNING {msg}")
            return
        cmd = [
            binary,
            "--extraintf", "http",
            "--http-host", "127.0.0.1",
            "--http-port", str(self.http_port),
            "--http-password", self.http_password,
            "--meta-title", title or "Jellyfin Relay",
        ]
        if self.kiosk_fullscreen:
            cmd.append("--fullscreen")
            if sys.platform == "darwin":
                cmd.extend([
                    "--no-macosx-nativefullscreenmode",
                    "--macosx-continue-playback=2",
                    "--no-macosx-recentitems",
                ])
        if start_position_secs >= 1.0:
            cmd.extend(["--start-time", f"{start_position_secs:.2f}"])
        sub_path: Optional[Path] = None
        if subtitle_vtt_url:
            sub_path = self._download_subtitle_file(
                subtitle_vtt_url, subtitle_headers,
                offset_secs=subtitle_offset_secs,
                subtitle_name=subtitle_name,
                subtitle_lang=subtitle_lang,
            )
            if sub_path is not None:
                cmd.extend(["--sub-file", str(sub_path)])
            elif "sub=sidecar" in stream_url:
                parts = urllib.parse.urlsplit(stream_url)
                pairs = [
                    (k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
                    if not (k == "sub" and v == "sidecar")
                ]
                stream_url = urllib.parse.urlunsplit(
                    (parts.scheme, parts.netloc, parts.path,
                     urllib.parse.urlencode(pairs), parts.fragment)
                )
                if subtitle_track_index is None:
                    subtitle_track_index = 0
        if subtitle_track_index is not None:
            cmd.extend(["--sub-track", str(subtitle_track_index)])
        with self._lock:
            self._logged_vlc_tracks = False
            self._expect_embedded_sub = (
                subtitle_track_index is not None
                and subtitle_track_index >= 0
                and sub_path is None
            )
        cmd.append(stream_url)
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:
            msg = f"Failed to launch VLC: {e}"
            with self._lock:
                self.state = "Error"
                self.error = msg
            self.log(f"WARNING {msg}")
            return
        self.log(
            f"Opened {title or 'stream'} in VLC (url={_sanitize_log_line(stream_url)}, "
            f"sub-track={subtitle_track_index}, sub-file={sub_path.name if sub_path else 'none'})"
        )
        self._thread = threading.Thread(target=self._run, name="vlc-poll", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        poll_secs = 0.15 if self.kiosk_fullscreen else 0.8
        while not self._stop_event.is_set():
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                rc = proc.returncode
                with self._lock:
                    was_running = self.state != "Stopped"
                    self.connected = False
                    if self.state != "Error":
                        self.state = "Stopped"
                if was_running and not self._stop_event.is_set():
                    if rc not in (None, 0):
                        self.log(f"VLC closed (exit code {rc})")
                    else:
                        self.log("VLC closed")
                return
            try:
                data = self._http_request("/requests/status.json", timeout=2.0)
                if data is not None:
                    t_fs, t_eof = self._apply_status(data)
                    self._handle_status_triggers(t_fs, t_eof)
            except Exception:
                pass
            self._stop_event.wait(poll_secs)

    def _send_command(self, query: str) -> None:
        def _worker():
            try:
                data = self._http_request(f"/requests/status.json?{query}", timeout=2.0)
                if data is not None:
                    t_fs, t_eof = self._apply_status(data)
                    self._handle_status_triggers(t_fs, t_eof)
            except Exception:
                pass
        threading.Thread(target=_worker, name="vlc-cmd", daemon=True).start()

    def resume_fullscreen(self) -> None:
        def _worker():
            with self._lock:
                self._resuming_until = time.monotonic() + 1.5
                self._hide_gen += 1
                self.minimized = False
            self._set_window_visible(True)
            if self._stop_event.wait(0.12):
                return
            try:
                cur = self._http_request("/requests/status.json", timeout=1.5)
                need_fs = (not bool(cur.get("fullscreen"))) if isinstance(cur, dict) else True
                if need_fs:
                    self._http_request("/requests/status.json?command=fullscreen", timeout=1.5)
                d_res = self._http_request("/requests/status.json?command=pl_forceresume", timeout=1.5)
                if d_res is not None:
                    t_fs, t_eof = self._apply_status(d_res)
                    self._handle_status_triggers(t_fs, t_eof)
                self.log("Resumed VLC in fullscreen")
            except Exception:
                pass
        threading.Thread(target=_worker, name="vlc-resume-fs", daemon=True).start()

    def toggle_pause(self) -> None:
        self._send_command("command=pl_pause")

    def seek_relative(self, delta_secs: float) -> None:
        secs = int(round(delta_secs))
        if secs == 0:
            return
        val = f"%2B{secs}" if secs > 0 else str(secs)
        self._send_command(f"command=seek&val={val}")

    def adjust_volume(self, delta: float) -> None:
        step = int(round(delta * 256))
        if step == 0:
            return
        val = f"%2B{step}" if step > 0 else str(step)
        self._send_command(f"command=volume&val={val}")

    def snapshot(self) -> VlcSnapshot:
        with self._lock:
            return VlcSnapshot(
                state=self.state,
                connected=self.connected,
                current_time=self._estimated_position(),
                duration=self.duration,
                volume=self.volume_level,
                title=self.title,
                error=self.error,
                fullscreen=self.fullscreen,
                minimized=self.minimized,
                kiosk_mode=self.kiosk_fullscreen,
            )

    def stop_and_close(self) -> None:
        self._stop_event.set()
        with self._lock:
            was_connected = self.connected
        if was_connected:
            with contextlib.suppress(Exception):
                self._http_request("/requests/status.json?command=pl_stop", timeout=1.0)
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=2.0)
            if proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.kill()
                    proc.wait(timeout=1.0)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self._sub_temp_dir is not None:
            shutil.rmtree(self._sub_temp_dir, ignore_errors=True)
            self._sub_temp_dir = None


def find_free_port(start_port: int) -> Optional[int]:
    for port in range(start_port + 1, min(65536, start_port + 51)):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("0.0.0.0", port))
            return port
        except OSError:
            continue
    return None


def start_caffeinate() -> Optional[subprocess.Popen]:
    if not os.path.isfile("/usr/bin/caffeinate"):
        return None
    try:
        return subprocess.Popen(
            ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return None


_IS_MACBOOK_LID_CACHE: Optional[bool] = None


def detect_macbook_lid_from_outputs(
    platform: str,
    pmset_batt: str = "",
    ioreg_out: str = "",
    hw_model: str = "",
) -> bool:
    """Pure detector: True only on macOS MacBooks with an internal battery or lid sensor."""
    if platform != "darwin":
        return False
    if "InternalBattery" in pmset_batt or "Battery Power" in pmset_batt:
        return True
    if "AppleClamshellState" in ioreg_out:
        return True
    if hw_model.strip().startswith("MacBook"):
        return True
    return False


def is_macbook_with_lid(force_refresh: bool = False) -> bool:
    global _IS_MACBOOK_LID_CACHE
    if _IS_MACBOOK_LID_CACHE is not None and not force_refresh:
        return _IS_MACBOOK_LID_CACHE
    if sys.platform != "darwin":
        _IS_MACBOOK_LID_CACHE = False
        return False
    pmset_batt = ""
    ioreg_out = ""
    hw_model = ""
    with contextlib.suppress(Exception):
        pmset_batt = subprocess.run(
            ["/usr/bin/pmset", "-g", "batt"],
            capture_output=True, text=True, timeout=2,
        ).stdout or ""
    if detect_macbook_lid_from_outputs(sys.platform, pmset_batt=pmset_batt):
        _IS_MACBOOK_LID_CACHE = True
        return True
    with contextlib.suppress(Exception):
        ioreg_out = subprocess.run(
            ["/usr/sbin/ioreg", "-r", "-k", "AppleClamshellState", "-d", "4"],
            capture_output=True, text=True, timeout=2,
        ).stdout or ""
    if detect_macbook_lid_from_outputs(sys.platform, pmset_batt=pmset_batt, ioreg_out=ioreg_out):
        _IS_MACBOOK_LID_CACHE = True
        return True
    with contextlib.suppress(Exception):
        hw_model = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "hw.model"],
            capture_output=True, text=True, timeout=2,
        ).stdout or ""
    _IS_MACBOOK_LID_CACHE = detect_macbook_lid_from_outputs(
        sys.platform, pmset_batt=pmset_batt, ioreg_out=ioreg_out, hw_model=hw_model,
    )
    return _IS_MACBOOK_LID_CACHE


def read_sleep_disabled_state(pmset_bin: str = "/usr/bin/pmset") -> Optional[bool]:
    try:
        out = subprocess.run([pmset_bin, "-g"], capture_output=True, text=True, timeout=2).stdout or ""
    except Exception:
        return None
    m = re.search(r"\bSleepDisabled\s+([01])\b", out)
    return (m.group(1) == "1") if m else None


_LID_WATCHDOG_CODE = r"""
import contextlib, os, select, signal, subprocess, sys
parent_pid = int(sys.argv[1])
pmset_bin = sys.argv[2]
stop = False

def _sig(signum, frame):
    global stop
    stop = True

with contextlib.suppress(OSError):
    os.setsid()
for _s in (signal.SIGTERM, signal.SIGHUP):
    with contextlib.suppress(Exception):
        signal.signal(_s, _sig)
with contextlib.suppress(Exception):
    signal.signal(signal.SIGINT, signal.SIG_IGN)

r = subprocess.run([pmset_bin, "-a", "disablesleep", "1"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
if r.returncode != 0:
    sys.stderr.write((r.stderr or f"pmset exited {r.returncode}").strip() + "\n")
    sys.stderr.flush()
    sys.exit(r.returncode or 1)
try:
    sys.stdout.write("READY\n")
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    while not stop:
        try:
            os.kill(parent_pid, 0)
        except ProcessLookupError:
            break
        except PermissionError:
            pass
        try:
            ready, _, _ = select.select([fd], [], [], 0.5)
        except (InterruptedError, OSError):
            if stop:
                break
            continue
        if ready:
            try:
                chunk = os.read(fd, 64)
            except OSError:
                break
            if not chunk or b"STOP" in chunk:
                break
finally:
    subprocess.run([pmset_bin, "-a", "disablesleep", "0"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
"""


class LidSleepGuard:
    """Crash-safe MacBook lid-closed sleep inhibitor backed by a root pmset watchdog."""

    def __init__(self, log=None, pmset_bin: str = "/usr/bin/pmset",
                 sudo_bin: str = "/usr/bin/sudo", python_bin: Optional[str] = None,
                 use_sudo: bool = True, force_has_lid: Optional[bool] = None):
        self.log = log or (lambda _m: None)
        self.pmset_bin = pmset_bin
        self.sudo_bin = sudo_bin
        self.python_bin = python_bin or sys.executable
        self.use_sudo = use_sudo
        self._force_has_lid = force_has_lid
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self.active: bool = False
        self.managed: bool = False
        self.restored: bool = False
        self._atexit_registered: bool = False

    def _has_lid(self) -> bool:
        if self._force_has_lid is not None:
            return bool(self._force_has_lid)
        return is_macbook_with_lid()

    def start(self, suspend_ui=None, resume_ui=None) -> tuple[bool, str]:
        with self._lock:
            if self.active:
                return True, "Lid-closed sleep prevention is already active."
        if not self._has_lid():
            return False, "This Mac does not have a built-in lid (MacBook only)."
        if not os.path.isfile(self.pmset_bin):
            return False, f"{self.pmset_bin} not found."

        already = read_sleep_disabled_state(self.pmset_bin)
        if already is True:
            with self._lock:
                self.active = True
                self.managed = False
            msg = "MacBook sleep was already disabled externally (will not alter on stop)."
            self.log(msg)
            return True, msg

        need_sudo = self.use_sudo and os.geteuid() != 0
        if need_sudo:
            try:
                cached = subprocess.run(
                    [self.sudo_bin, "-n", "true"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=3,
                ).returncode == 0
            except Exception:
                cached = False
            if not cached:
                if suspend_ui:
                    suspend_ui()
                try:
                    sys.stdout.write(
                        "\nJellyfin Relay needs administrator permission once to keep this MacBook\n"
                        "awake while the lid is closed (pmset -a disablesleep 1).\n"
                        "Normal lid sleep will be restored automatically when streaming stops.\n\n"
                    )
                    sys.stdout.flush()
                    try:
                        r = subprocess.run([self.sudo_bin, "-v"])
                    except KeyboardInterrupt:
                        return False, "Administrator authentication cancelled — lid-closed awake off."
                    if r.returncode != 0:
                        return False, "Administrator authentication failed — lid-closed awake off."
                finally:
                    if resume_ui:
                        resume_ui()

        cmd = (
            [self.sudo_bin, "-n", self.python_bin, "-u", "-c",
             _LID_WATCHDOG_CODE, str(os.getpid()), self.pmset_bin]
            if need_sudo
            else [self.python_bin, "-u", "-c",
                  _LID_WATCHDOG_CODE, str(os.getpid()), self.pmset_bin]
        )
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
            )
        except Exception as e:
            return False, f"Couldn't launch lid-sleep watchdog: {e}"

        ready_ok = False
        deadline = time.monotonic() + 5.0
        buf = b""
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            rem = max(0.05, deadline - time.monotonic())
            try:
                rlist, _, _ = select.select([proc.stdout], [], [], rem)
            except (InterruptedError, OSError, ValueError):
                break
            if rlist:
                chunk = os.read(proc.stdout.fileno(), 256)
                if not chunk:
                    break
                buf += chunk
                if b"READY" in buf:
                    ready_ok = True
                    break

        if not ready_ok:
            err = ""
            with contextlib.suppress(Exception):
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                if proc.stderr:
                    err = proc.stderr.read().decode("utf-8", errors="replace").strip()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                with contextlib.suppress(Exception):
                    if stream:
                        stream.close()
            msg = f"Couldn't disable lid sleep ({err or 'watchdog did not start'})."
            self.log(f"WARNING {msg}")
            return False, msg

        with self._lock:
            self._proc = proc
            self.active = True
            self.managed = True
            self.restored = False
            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True
        msg = "MacBook lid-closed sleep disabled (auto-restores when streaming stops)."
        self.log(msg)
        return True, msg

    def stop(self) -> bool:
        with self._lock:
            proc = self._proc
            was_managed = self.managed
            self._proc = None
            self.active = False
            self.managed = False
            reg = self._atexit_registered
            self._atexit_registered = False
        if reg:
            with contextlib.suppress(Exception):
                atexit.unregister(self.stop)
        if not was_managed or proc is None:
            return False
        if proc.stdin:
            with contextlib.suppress(Exception):
                proc.stdin.write(b"STOP\n")
                proc.stdin.flush()
            with contextlib.suppress(Exception):
                proc.stdin.close()
        with contextlib.suppress(Exception):
            proc.wait(timeout=3.0)
        if proc.poll() is None:
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=2.0)
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                if stream:
                    stream.close()
        with self._lock:
            self.restored = True
        self.log("MacBook lid-closed sleep restored")
        return True


# ==========================================================================
# Google Cast (CASTV2 + macOS dns-sd)
# ==========================================================================
CAST_DEFAULT_PORT = 8009
CAST_DEFAULT_APP_ID = "CC1AD845"
CAST_NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
CAST_NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
CAST_NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
CAST_NS_MEDIA = "urn:x-cast:com.google.cast.media"


@dataclass
class CastDevice:
    name: str
    host: str
    port: int = CAST_DEFAULT_PORT
    model: str = ""
    uuid: str = ""
    video_capable: bool = True
    instance: str = ""

    def addr_str(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}" if self.port != CAST_DEFAULT_PORT else host

    def display_label(self) -> str:
        addr = self.addr_str()
        meta = []
        if self.model:
            meta.append(self.model)
        if self.name != addr and self.name != self.host:
            meta.append(addr)
        suffix = f" ({' · '.join(meta)})" if meta else ""
        audio_tag = " [audio only]" if not self.video_capable else ""
        return f"{self.name}{suffix}{audio_tag}"

    def picker_label(self) -> str:
        return self.display_label()

    def is_loopback(self) -> bool:
        h = self.host.strip("[]").lower()
        if h in ("127.0.0.1", "::1", "localhost"):
            return True
        try:
            return ipaddress.ip_address(h).is_loopback
        except ValueError:
            return False


def parse_cast_target(text: str) -> CastDevice:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("enter a Cast device IP address (e.g. 192.168.1.50)")
    if "://" in raw:
        raise ValueError("enter an IP or hostname without http:// (e.g. 192.168.1.50:8009)")
    if any(ch.isspace() for ch in raw):
        raise ValueError("Cast host must not contain spaces")

    host = ""
    port = CAST_DEFAULT_PORT
    if raw.startswith("["):
        m = re.match(r"^\[([^\]]+)\](?::(\d+))?$", raw)
        if not m:
            raise ValueError("invalid IPv6 address (use [::1] or [::1]:8009)")
        host = m.group(1)
        if m.group(2) is not None:
            port = int(m.group(2))
        try:
            ipaddress.IPv6Address(host)
        except ValueError as e:
            raise ValueError(f"invalid IPv6 address: {host}") from e
    elif raw.count(":") > 1:
        try:
            ipaddress.IPv6Address(raw)
        except ValueError as e:
            raise ValueError(f"invalid IPv6 address: {raw}") from e
        host = raw
    elif ":" in raw:
        host, port_s = raw.rsplit(":", 1)
        if not host or not port_s.isdigit():
            raise ValueError("use HOST:PORT (e.g. 192.168.1.50:8009)")
        port = int(port_s)
    else:
        host = raw

    if not (1 <= port <= 65535):
        raise ValueError("Cast port must be between 1 and 65535")

    is_ip = False
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        pass
    if not is_ip and not re.match(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$", host):
        raise ValueError(f"invalid Cast host: {host}")

    name = f"[{host}]:{port}" if (":" in host and port != CAST_DEFAULT_PORT) else (
        f"{host}:{port}" if port != CAST_DEFAULT_PORT else host
    )
    return CastDevice(name=name, host=host, port=port)


def _looks_like_cast_host(text: str) -> bool:
    raw = (text or "").strip()
    if not raw or "://" in raw or any(ch.isspace() for ch in raw):
        return False
    try:
        dev = parse_cast_target(raw)
    except ValueError:
        return False
    try:
        ipaddress.ip_address(dev.host)
        return True
    except ValueError:
        low = dev.host.lower().rstrip(".")
        return low == "localhost" or low.endswith(".local")


def _unescape_dnssd_bytes(text: str) -> bytes:
    out = bytearray()
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            if i + 3 < n and text[i + 1:i + 4].isdigit():
                val = int(text[i + 1:i + 4])
                if 0 <= val <= 255:
                    out.append(val)
                    i += 4
                    continue
            out.extend(text[i + 1].encode("utf-8"))
            i += 2
        else:
            out.extend(ch.encode("utf-8"))
            i += 1
    return bytes(out)


def _unescape_dnssd_text(text: str) -> str:
    return _unescape_dnssd_bytes(text).decode("utf-8", errors="replace")


def _parse_dnssd_txt(line: str) -> dict[str, str]:
    tokens: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            cur.append(ch)
            cur.append(line[i + 1])
            i += 2
            continue
        if ch in (" ", "\t"):
            if cur:
                tokens.append("".join(cur))
                cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur:
        tokens.append("".join(cur))

    txt: dict[str, str] = {}
    for tok in tokens:
        if "=" not in tok:
            continue
        decoded = _unescape_dnssd_text(tok)
        k, v = decoded.split("=", 1)
        if k:
            txt[k] = v
    return txt


def _run_dnssd_lines(args: list[str], timeout: float, stop_predicate=None) -> list[str]:
    dnssd = "/usr/bin/dns-sd"
    if not os.path.exists(dnssd):
        return []
    try:
        proc = subprocess.Popen(
            [dnssd, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            bufsize=1,
        )
    except OSError:
        return []

    lines: list[str] = []
    lock = threading.Lock()

    def reader():
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                with lock:
                    lines.append(line.rstrip("\r\n"))
        except Exception:
            pass

    t = threading.Thread(target=reader, name="dns-sd-reader", daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    grace_deadline: Optional[float] = None
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if stop_predicate is not None:
                with lock:
                    snap = list(lines)
                if stop_predicate(snap):
                    if grace_deadline is None:
                        grace_deadline = min(deadline, time.monotonic() + 0.35)
                    elif time.monotonic() >= grace_deadline:
                        break
            time.sleep(0.05)
    finally:
        with contextlib.suppress(Exception):
            proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except Exception:
            with contextlib.suppress(Exception):
                proc.kill()
                proc.wait(timeout=0.5)
        t.join(timeout=0.3)
    with lock:
        return list(lines)


def _resolve_mdns_ipv4(hostname: str, port: int, timeout: float = 1.5) -> Optional[str]:
    clean = hostname.strip().rstrip(".")
    if not clean:
        return None
    try:
        infos = socket.getaddrinfo(clean, port, socket.AF_INET, socket.SOCK_STREAM)
        ips = [str(info[4][0]) for info in infos if info[4]]
        non_ll = [ip for ip in ips if not ip.startswith("169.254.")]
        if non_ll:
            return non_ll[0]
        if ips:
            return ips[0]
    except OSError:
        pass

    lines = _run_dnssd_lines(
        ["-G", "v4", hostname],
        timeout=timeout,
        stop_predicate=lambda ls: any(re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", l) for l in ls),
    )
    for line in lines:
        if " Add " not in line and not line.startswith("Add "):
            continue
        m = re.search(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", line)
        if m and m.group(1) != "0.0.0.0":
            return m.group(1)
    return None


def _lookup_cast_instance(instance: str, timeout: float = 2.0) -> Optional[CastDevice]:
    lines = _run_dnssd_lines(
        ["-L", instance, "_googlecast._tcp", "local."],
        timeout=timeout,
        stop_predicate=lambda ls: (
            any("can be reached at" in l for l in ls) and any("=" in l for l in ls)
        ),
    )
    host = ""
    port = CAST_DEFAULT_PORT
    txt: dict[str, str] = {}
    for line in lines:
        m = re.search(r"can be reached at\s+(\S+):(\d+)\b", line)
        if m:
            host = m.group(1)
            port = int(m.group(2))
        elif "=" in line and not line.startswith("Lookup "):
            parsed_txt = _parse_dnssd_txt(line)
            if parsed_txt:
                txt.update(parsed_txt)
    if not host:
        return None
    ip = _resolve_mdns_ipv4(host, port) or host.rstrip(".")
    ca_raw = txt.get("ca", "")
    video_capable = bool(int(ca_raw) & 1) if ca_raw.isdigit() else True
    friendly = txt.get("fn") or instance
    return CastDevice(
        name=friendly,
        host=ip,
        port=port,
        model=txt.get("md", ""),
        uuid=txt.get("id", ""),
        video_capable=video_capable,
        instance=instance,
    )


def discover_cast_devices(timeout: float = 2.5) -> list[CastDevice]:
    add_re = re.compile(r"^\S+\s+Add\s+(\d+)\s+\d+\s+\S+\s+_googlecast\._tcp\.?\s+(.+)$")

    def has_final_add(lines: list[str]) -> bool:
        return any((m := add_re.match(l)) and int(m.group(1)) == 2 for l in lines)

    lines = _run_dnssd_lines(["-B", "_googlecast._tcp", "local."], timeout=timeout,
                             stop_predicate=has_final_add)
    instances: list[str] = []
    seen_inst: set[str] = set()
    for line in lines:
        m = add_re.match(line)
        if not m:
            continue
        inst = _unescape_dnssd_text(m.group(2).strip())
        if inst and inst not in seen_inst:
            seen_inst.add(inst)
            instances.append(inst)
    if not instances:
        return []

    found: list[CastDevice] = []
    lock = threading.Lock()

    def worker(inst: str):
        dev = _lookup_cast_instance(inst)
        if dev is not None:
            with lock:
                found.append(dev)

    threads = [threading.Thread(target=worker, args=(inst,), daemon=True) for inst in instances]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3.0)

    dedup: list[CastDevice] = []
    seen_addr: set[tuple[str, int]] = set()
    seen_uuid: set[str] = set()
    for dev in sorted(found, key=lambda d: (not d.video_capable, d.name.lower(), d.host)):
        addr_key = (dev.host, dev.port)
        if addr_key in seen_addr:
            continue
        if dev.uuid and dev.uuid in seen_uuid:
            continue
        seen_addr.add(addr_key)
        if dev.uuid:
            seen_uuid.add(dev.uuid)
        dedup.append(dev)
    return dedup


def resolve_cast_device(spec: Optional[str], timeout: float = 3.0) -> CastDevice:
    if spec and _looks_like_cast_host(spec):
        return parse_cast_target(spec)
    devices = discover_cast_devices(timeout=timeout)
    if spec:
        q = spec.strip().lower()
        exact = [d for d in devices if d.name.lower() == q or d.instance.lower() == q]
        matches = exact or [
            d for d in devices
            if q in d.name.lower() or q in d.model.lower() or q in d.instance.lower()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            listing = "\n  ".join(d.display_label() for d in matches)
            raise ValueError(f'Multiple Google Cast devices match "{spec}":\n  {listing}\n'
                             "Pass a more specific name or IP with --cast-device.")
        if devices:
            listing = "\n  ".join(d.display_label() for d in devices)
            raise ValueError(f'No Google Cast device matches "{spec}". Found:\n  {listing}')
        raise ValueError(f'No Google Cast devices found matching "{spec}". '
                         "Pass --cast-device IP to connect directly.")
    vid = [d for d in devices if d.video_capable]
    if len(vid) == 1:
        return vid[0]
    if not devices:
        raise ValueError("No Google Cast devices found on your network. "
                         "Pass --cast-device IP to connect directly.")
    listing = "\n  ".join(d.display_label() for d in devices)
    raise ValueError(f"Multiple Google Cast devices found:\n  {listing}\n"
                     "Pass --cast-device NAME_OR_IP to pick one.")


def _encode_varint(n: int) -> bytes:
    if n < 0:
        raise ValueError("negative varint")
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _decode_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def encode_cast_message(source_id: str, destination_id: str, namespace: str,
                        payload: dict | str) -> bytes:
    if isinstance(payload, str):
        payload_str = payload
    else:
        payload_str = json.dumps(payload, separators=(",", ":"))
    src_b = source_id.encode("utf-8")
    dst_b = destination_id.encode("utf-8")
    ns_b = namespace.encode("utf-8")
    pl_b = payload_str.encode("utf-8")
    body = bytearray()
    body.extend(b"\x08\x00")   # field 1: protocol_version = CASTV2_1_0 (0)
    body.append(0x12)          # field 2: source_id
    body.extend(_encode_varint(len(src_b)))
    body.extend(src_b)
    body.append(0x1A)          # field 3: destination_id
    body.extend(_encode_varint(len(dst_b)))
    body.extend(dst_b)
    body.append(0x22)          # field 4: namespace
    body.extend(_encode_varint(len(ns_b)))
    body.extend(ns_b)
    body.extend(b"\x28\x00")   # field 5: payload_type = STRING (0)
    body.append(0x32)          # field 6: payload_utf8
    body.extend(_encode_varint(len(pl_b)))
    body.extend(pl_b)
    return struct.pack(">I", len(body)) + bytes(body)


def decode_cast_message(data: bytes) -> dict:
    pos = 0
    n = len(data)
    protocol_version = 0
    source_id = ""
    destination_id = ""
    namespace = ""
    payload_type = 0
    payload_raw: str | bytes = ""
    while pos < n:
        tag, pos = _decode_varint(data, pos)
        field = tag >> 3
        wire = tag & 0x07
        if wire == 0:
            val, pos = _decode_varint(data, pos)
            if field == 1:
                protocol_version = val
            elif field == 5:
                payload_type = val
        elif wire == 2:
            length, pos = _decode_varint(data, pos)
            if pos + length > n:
                raise ValueError("truncated length-delimited field")
            chunk = data[pos:pos + length]
            pos += length
            if field == 2:
                source_id = chunk.decode("utf-8", errors="replace")
            elif field == 3:
                destination_id = chunk.decode("utf-8", errors="replace")
            elif field == 4:
                namespace = chunk.decode("utf-8", errors="replace")
            elif field == 6:
                payload_raw = chunk.decode("utf-8", errors="replace")
            elif field == 7:
                payload_raw = chunk
        elif wire == 1:
            if pos + 8 > n:
                raise ValueError("truncated 64-bit field")
            pos += 8
        elif wire == 5:
            if pos + 4 > n:
                raise ValueError("truncated 32-bit field")
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type: {wire}")

    payload: dict | str | bytes = payload_raw
    if payload_type == 0 and isinstance(payload_raw, str):
        try:
            parsed = json.loads(payload_raw)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError:
            pass
    return {
        "protocol_version": protocol_version,
        "source_id": source_id,
        "destination_id": destination_id,
        "namespace": namespace,
        "payload_type": payload_type,
        "payload": payload,
    }


@dataclass
class CastSnapshot:
    device_name: str
    host: str
    port: int
    connected: bool
    state: str
    current_time: Optional[float]
    duration: Optional[float]
    volume: Optional[float]
    muted: bool
    error: Optional[str]


class CastSession:
    """Pure-stdlib CASTV2 TLS session targeting the Default Media Receiver (CC1AD845)."""

    def __init__(self, device: CastDevice, log):
        self.device = device
        self.log = log
        self.sender_id = f"sender-{uuid.uuid4().hex[:8]}"
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._send_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._sock: Optional[ssl.SSLSocket] = None
        self._threads: list[threading.Thread] = []
        self._req_id = 0
        self.connected = False
        self.state = "Connecting"
        self.transport_id: Optional[str] = None
        self.session_id: Optional[str] = None
        self.media_session_id: Optional[int] = None
        self.current_time: Optional[float] = None
        self.duration: Optional[float] = None
        self.playback_rate: float = 1.0
        self._pos_updated_at: float = 0.0
        self.volume_level: Optional[float] = None
        self.muted: bool = False
        self.error: Optional[str] = None

    def _next_req_id(self) -> int:
        with self._lock:
            self._req_id += 1
            return self._req_id

    def _send(self, destination_id: str, namespace: str, payload: dict) -> bool:
        with self._lock:
            sock = self._sock
        if sock is None:
            return False
        frame = encode_cast_message(self.sender_id, destination_id, namespace, payload)
        with self._send_lock:
            try:
                sock.sendall(frame)
                return True
            except OSError:
                return False

    def start_playback(self, stream_url: str, title: str, use_fmp4: bool,
                       subtitle_vtt_url: Optional[str] = None,
                       subtitle_label: Optional[str] = None,
                       subtitle_lang: Optional[str] = None,
                       hls_buffer: Optional[DiskHlsBuffer] = None,
                       prebuffer_secs: int = 0,
                       start_position_secs: float = 0.0) -> None:
        t = threading.Thread(
            target=self._connect_and_load,
            args=(stream_url, title, use_fmp4, subtitle_vtt_url, subtitle_label,
                  subtitle_lang, hls_buffer, prebuffer_secs, max(0.0, float(start_position_secs or 0.0))),
            name="cast-session",
            daemon=True,
        )
        self._threads.append(t)
        t.start()

    def _connect_and_load(self, stream_url: str, title: str, use_fmp4: bool,
                          subtitle_vtt_url: Optional[str],
                          subtitle_label: Optional[str],
                          subtitle_lang: Optional[str],
                          hls_buffer: Optional[DiskHlsBuffer],
                          prebuffer_secs: int,
                          start_position_secs: float = 0.0) -> None:
        if hls_buffer is not None and prebuffer_secs > 0:
            with self._cond:
                self.state = f"Pre-buffering 0s / {prebuffer_secs}s"
                self._cond.notify_all()
            self.log(f"Cast waiting for {prebuffer_secs}s disk buffer before casting to {self.device.name}...")

            def _on_progress(have_s: float, need_s: float) -> None:
                need_i = max(1, int(round(need_s))) if need_s > 0 else prebuffer_secs
                have_i = min(need_i, int(have_s))
                with self._lock:
                    if not self._stop_event.is_set():
                        self.state = f"Pre-buffering {have_i}s / {need_i}s"

            ready, buffered_s = hls_buffer.wait_buffered_secs(
                prebuffer_secs, timeout=120.0, stop_event=self._stop_event,
                progress_cb=_on_progress,
            )
            if self._stop_event.is_set():
                return
            if ready:
                self.log(f"Cast pre-buffer ready ({int(round(buffered_s))}s cached) — "
                         f"connecting to {self.device.name}")
            else:
                self.log(f"WARNING Cast pre-buffer ended early ({int(round(buffered_s))}s cached) — "
                         f"connecting to {self.device.name}")
            with self._cond:
                self.state = "Connecting"
                self._cond.notify_all()

        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            raw_sock = socket.create_connection((self.device.host, self.device.port), timeout=6.0)
            tls_sock = ctx.wrap_socket(raw_sock, server_hostname=self.device.host)
            tls_sock.settimeout(0.25)
            if self._stop_event.is_set():
                with contextlib.suppress(OSError):
                    tls_sock.close()
                return
            with self._cond:
                self._sock = tls_sock
                self.connected = True
                self.state = "Launching"
                self._cond.notify_all()
        except Exception as e:
            msg = f"Couldn't connect to Cast device {self.device.addr_str()}: {_short_error(e)}"
            with self._cond:
                self.connected = False
                self.state = "Error"
                self.error = msg
                self._cond.notify_all()
            self.log(f"WARNING {msg}")
            return

        t_read = threading.Thread(target=self._reader_loop, name="cast-reader", daemon=True)
        t_hb = threading.Thread(target=self._heartbeat_loop, name="cast-heartbeat", daemon=True)
        self._threads.extend([t_read, t_hb])
        t_read.start()
        t_hb.start()

        self.log(f"Cast connected to {self.device.display_label()}")
        self._send("receiver-0", CAST_NS_CONNECTION, {"type": "CONNECT", "origin": {}})
        self._send("receiver-0", CAST_NS_RECEIVER,
                   {"type": "GET_STATUS", "requestId": self._next_req_id()})
        self._send("receiver-0", CAST_NS_RECEIVER, {
            "type": "LAUNCH",
            "appId": CAST_DEFAULT_APP_ID,
            "requestId": self._next_req_id(),
        })

        deadline = time.monotonic() + 15.0
        with self._cond:
            while not self.transport_id and not self.error and not self._stop_event.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(rem)
            transport_id = self.transport_id
            err = self.error
            stopped = self._stop_event.is_set()
        if stopped:
            return
        if not transport_id:
            msg = err or "Timed out launching Default Media Receiver on Cast device"
            with self._cond:
                self.state = "Error"
                self.error = msg
                self._cond.notify_all()
            self.log(f"WARNING Cast: {msg}")
            return

        self._send(transport_id, CAST_NS_CONNECTION, {"type": "CONNECT", "origin": {}})
        with self._cond:
            self.state = "Loading"
            self._cond.notify_all()

        media: dict = {
            "contentId": stream_url,
            "streamType": "BUFFERED",
            "contentType": "application/x-mpegurl",
            "hlsSegmentFormat": "fmp4" if use_fmp4 else "ts",
            "hlsVideoSegmentFormat": "fmp4" if use_fmp4 else "mpeg2_ts",
            "metadata": {
                "metadataType": 0,
                "title": title or "Jellyfin Relay",
            },
        }
        load_payload: dict = {
            "type": "LOAD",
            "requestId": self._next_req_id(),
            "autoplay": True,
            "currentTime": round(start_position_secs, 2) if start_position_secs > 0 else 0,
            "media": media,
        }
        if subtitle_vtt_url:
            media["tracks"] = [{
                "trackId": 1,
                "type": "TEXT",
                "trackContentId": subtitle_vtt_url,
                "trackContentType": "text/vtt",
                "subtype": "SUBTITLES",
                "name": subtitle_label or "Subtitles",
                "language": subtitle_lang or "en",
            }]
            load_payload["activeTrackIds"] = [1]

        self._send(transport_id, CAST_NS_MEDIA, load_payload)
        self.log(f"Cast loading HLS ({'fMP4' if use_fmp4 else 'TS'}) on {self.device.name}")

        deadline = time.monotonic() + 15.0
        with self._cond:
            while self.media_session_id is None and not self.error and not self._stop_event.is_set():
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                self._cond.wait(rem)
            msid = self.media_session_id
            err = self.error
            stopped = self._stop_event.is_set()
        if stopped:
            return
        if msid is None:
            msg = err or "Timed out waiting for Cast media playback to start"
            with self._cond:
                self.state = "Error"
                self.error = msg
                self._cond.notify_all()
            self.log(f"WARNING Cast: {msg}")
        else:
            self.log(f"Cast playing on {self.device.name} (media session {msid})")

    def _recv_exact(self, sock: ssl.SSLSocket, size: int) -> Optional[bytes]:
        buf = bytearray()
        while len(buf) < size:
            if self._stop_event.is_set():
                return None
            try:
                with self._send_lock:
                    has_pending = sock.pending() > 0
            except (OSError, ValueError):
                return None
            if not has_pending:
                try:
                    ready, _, _ = select.select([sock], [], [], 0.05)
                except (OSError, ValueError):
                    return None
                if not ready:
                    continue
            try:
                with self._send_lock:
                    chunk = sock.recv(size - len(buf))
            except (socket.timeout, ssl.SSLWantReadError):
                continue
            except OSError:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _reader_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                sock = self._sock
            if sock is None:
                return
            hdr = self._recv_exact(sock, 4)
            if hdr is None:
                break
            length = struct.unpack(">I", hdr)[0]
            if length == 0 or length > 1_048_576:
                break
            body = self._recv_exact(sock, length)
            if body is None:
                break
            try:
                msg = decode_cast_message(body)
            except ValueError:
                continue
            self._handle_message(msg)

        if not self._stop_event.is_set():
            with self._cond:
                self.connected = False
                if self.state != "Error":
                    self.state = "Disconnected"
                self._cond.notify_all()

    def _handle_message(self, msg: dict) -> None:
        ns = msg.get("namespace", "")
        src_id = msg.get("source_id", "")
        pl = msg.get("payload")
        if not isinstance(pl, dict):
            return
        mtype = pl.get("type", "")

        if ns == CAST_NS_HEARTBEAT:
            if mtype == "PING":
                self._send(src_id or "receiver-0", CAST_NS_HEARTBEAT, {"type": "PONG"})
            return

        if ns == CAST_NS_CONNECTION:
            if mtype == "CLOSE" and not self._stop_event.is_set():
                with self._cond:
                    if src_id and src_id == self.transport_id:
                        self.transport_id = None
                        self.media_session_id = None
                        self.state = "Closed"
                    elif src_id == "receiver-0":
                        self.connected = False
                        self.state = "Disconnected"
                    self._cond.notify_all()
            return

        if ns == CAST_NS_RECEIVER:
            if mtype == "RECEIVER_STATUS":
                status = pl.get("status") or {}
                vol = status.get("volume") or {}
                apps = status.get("applications") or []
                with self._cond:
                    if isinstance(vol.get("level"), (int, float)):
                        self.volume_level = float(vol["level"])
                    if isinstance(vol.get("muted"), bool):
                        self.muted = vol["muted"]
                    for app in apps:
                        if app.get("appId") == CAST_DEFAULT_APP_ID:
                            tid = app.get("transportId")
                            sid = app.get("sessionId")
                            if tid:
                                self.transport_id = str(tid)
                            if sid:
                                self.session_id = str(sid)
                            break
                    self._cond.notify_all()
            elif mtype == "LAUNCH_ERROR":
                reason = str(pl.get("reason") or "unknown")
                with self._cond:
                    self.state = "Error"
                    self.error = f"Cast launch error: {reason}"
                    self._cond.notify_all()
                self.log(f"WARNING Cast launch error: {reason}")
            return

        if ns == CAST_NS_MEDIA:
            if mtype == "MEDIA_STATUS":
                items = pl.get("status") or []
                if not items:
                    return
                st = items[0]
                with self._cond:
                    if isinstance(st.get("mediaSessionId"), int):
                        self.media_session_id = st["mediaSessionId"]
                    pstate = st.get("playerState")
                    if isinstance(pstate, str) and pstate:
                        idle_reason = st.get("idleReason")
                        self.state = (f"IDLE ({idle_reason})"
                                      if pstate == "IDLE" and idle_reason else pstate)
                    if isinstance(st.get("currentTime"), (int, float)):
                        self.current_time = float(st["currentTime"])
                        self._pos_updated_at = time.monotonic()
                    if isinstance(st.get("playbackRate"), (int, float)):
                        self.playback_rate = float(st["playbackRate"])
                    media = st.get("media")
                    if isinstance(media, dict) and isinstance(media.get("duration"), (int, float)):
                        self.duration = float(media["duration"])
                    vol = st.get("volume")
                    if isinstance(vol, dict):
                        if isinstance(vol.get("level"), (int, float)):
                            self.volume_level = float(vol["level"])
                        if isinstance(vol.get("muted"), bool):
                            self.muted = vol["muted"]
                    self._cond.notify_all()
            elif mtype in ("LOAD_FAILED", "LOAD_CANCELLED", "INVALID_REQUEST"):
                reason = str(pl.get("detailedErrorCode") or pl.get("reason") or mtype)
                hint = (" — try H.264 + AAC 2.0 if your Cast device rejected this codec"
                        if mtype == "LOAD_FAILED" else "")
                msg_err = f"Cast {mtype}: {reason}{hint}"
                with self._cond:
                    self.state = "Error"
                    self.error = msg_err
                    self._cond.notify_all()
                self.log(f"WARNING {msg_err}")

    def _heartbeat_loop(self) -> None:
        ticks = 0
        while not self._stop_event.wait(5.0):
            self._send("receiver-0", CAST_NS_HEARTBEAT, {"type": "PING"})
            ticks += 1
            if ticks % 2 == 0:
                with self._lock:
                    tid = self.transport_id
                    msid = self.media_session_id
                if tid and msid is not None:
                    self._send(tid, CAST_NS_MEDIA, {
                        "type": "GET_STATUS",
                        "requestId": self._next_req_id(),
                    })

    def _estimated_position(self) -> Optional[float]:
        pos = self.current_time
        if pos is None:
            return None
        if self.state == "PLAYING" and self._pos_updated_at > 0:
            pos += max(0.0, time.monotonic() - self._pos_updated_at) * self.playback_rate
        if self.duration is not None and self.duration > 0:
            pos = min(pos, self.duration)
        return max(0.0, pos)

    def toggle_pause(self) -> bool:
        with self._lock:
            tid = self.transport_id
            msid = self.media_session_id
            state = self.state
        if not tid or msid is None:
            self.log("WARNING Cast isn't ready yet")
            return False
        cmd = "PAUSE" if state == "PLAYING" else "PLAY"
        ok = self._send(tid, CAST_NS_MEDIA, {
            "type": cmd,
            "mediaSessionId": msid,
            "requestId": self._next_req_id(),
        })
        if ok:
            self.log(f"Cast: {cmd.title()}")
        return ok

    def seek_relative(self, delta_secs: float) -> bool:
        with self._lock:
            tid = self.transport_id
            msid = self.media_session_id
            pos = self._estimated_position()
            dur = self.duration
        if not tid or msid is None:
            self.log("WARNING Cast isn't ready yet")
            return False
        target = max(0.0, (pos or 0.0) + delta_secs)
        if dur is not None and dur > 1.0:
            target = min(target, dur - 1.0)
        ok = self._send(tid, CAST_NS_MEDIA, {
            "type": "SEEK",
            "mediaSessionId": msid,
            "currentTime": round(target, 2),
            "requestId": self._next_req_id(),
        })
        if ok:
            self.log(f"Cast: seek to {fmt_duration(target)}")
        return ok

    def adjust_volume(self, delta: float) -> bool:
        with self._lock:
            base = self.volume_level if self.volume_level is not None else 0.5
        new_level = round(max(0.0, min(1.0, base + delta)), 2)
        ok = self._send("receiver-0", CAST_NS_RECEIVER, {
            "type": "SET_VOLUME",
            "volume": {"level": new_level},
            "requestId": self._next_req_id(),
        })
        if ok:
            with self._lock:
                self.volume_level = new_level
            self.log(f"Cast: volume {int(round(new_level * 100))}%")
        return ok

    def toggle_mute(self) -> bool:
        with self._lock:
            new_muted = not self.muted
        ok = self._send("receiver-0", CAST_NS_RECEIVER, {
            "type": "SET_VOLUME",
            "volume": {"muted": new_muted},
            "requestId": self._next_req_id(),
        })
        if ok:
            with self._lock:
                self.muted = new_muted
            self.log("Cast: muted" if new_muted else "Cast: unmuted")
        return ok

    def snapshot(self) -> CastSnapshot:
        with self._lock:
            return CastSnapshot(
                device_name=self.device.name,
                host=self.device.host,
                port=self.device.port,
                connected=self.connected,
                state=self.state,
                current_time=self._estimated_position(),
                duration=self.duration,
                volume=self.volume_level,
                muted=self.muted,
                error=self.error,
            )

    def stop_and_close(self) -> None:
        with self._cond:
            tid = self.transport_id
            sid = self.session_id
            msid = self.media_session_id
            sock = self._sock
            already_stopped = self._stop_event.is_set()
        if not already_stopped and sock is not None:
            if tid and msid is not None:
                self._send(tid, CAST_NS_MEDIA, {
                    "type": "STOP",
                    "mediaSessionId": msid,
                    "requestId": self._next_req_id(),
                })
            if sid:
                self._send("receiver-0", CAST_NS_RECEIVER, {
                    "type": "STOP",
                    "sessionId": sid,
                    "requestId": self._next_req_id(),
                })
            if tid:
                self._send(tid, CAST_NS_CONNECTION, {"type": "CLOSE"})
            self._send("receiver-0", CAST_NS_CONNECTION, {"type": "CLOSE"})

        self._stop_event.set()
        with self._cond:
            self.connected = False
            self._sock = None
            self._cond.notify_all()
        me = threading.current_thread()
        for t in self._threads:
            if t is not me:
                t.join(timeout=1.5)
        if sock is not None:
            with self._send_lock:
                with contextlib.suppress(OSError):
                    sock.close()


# ==========================================================================
# AirPlay (macOS dns-sd + AirPlay 1 HTTP + optional pyatv AirPlay 2)
# ==========================================================================
AIRPLAY_DEFAULT_PORT = 7000


def has_pyatv() -> bool:
    return importlib.util.find_spec("pyatv") is not None


class AirPlayAuthBlockedError(RuntimeError):
    """Raised when an AirPlay receiver advertises an auth policy pyatv cannot satisfy."""


def _parse_airplay_flags_int(raw: Any) -> int:
    s = str(raw or "").strip()
    if not s:
        return 0
    if "," in s:
        # Some records expose "0xlow,0xhigh"; status flags are normally single ints.
        s = s.split(",", 1)[0].strip()
    try:
        return int(s, 16) if s.lower().startswith("0x") else int(s, 0)
    except ValueError:
        return 0


def classify_airplay_access(properties: Mapping[str, Any], model: str = "") -> dict[str, Any]:
    props = properties or {}
    flags_int = _parse_airplay_flags_int(props.get("sf") or props.get("flags") or "")
    act = str(props.get("act", "0") or "0").strip()
    acl = str(props.get("acl", "0") or "0").strip()
    pw_raw = str(props.get("pw", "false") or "false").strip().lower()
    model_str = str(props.get("model") or model or "").strip()
    requires_password = (pw_raw == "true") or bool(flags_int & 0x80)
    pin_required = bool(flags_int & (0x200 | 0x8))
    is_mac = bool(re.match(r"^(Mac|iMac)", model_str, re.IGNORECASE))
    if act == "2":
        access_control = "current_user"
    elif acl == "1":
        access_control = "home_only"
    elif requires_password:
        access_control = "password"
    elif pin_required:
        access_control = "pin_required"
    else:
        access_control = "open"
    return {
        "access_control": access_control,
        "requires_password": requires_password,
        "pairing_required": pin_required,
        "is_mac": is_mac,
        "model": model_str,
        "act": act,
        "acl": acl,
    }


def _lookup_credential_in_map(cred_map: Mapping[str, str], keys: Iterable[str]) -> str:
    if not cred_map:
        return ""
    candidates = [str(k).strip() for k in keys if str(k or "").strip()]
    for key in candidates:
        val = cred_map.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    lower_map = {str(k).strip().lower(): str(v).strip()
                 for k, v in cred_map.items()
                 if isinstance(k, str) and isinstance(v, str) and v.strip()}
    for key in candidates:
        val = lower_map.get(key.lower())
        if val:
            return val
    return ""


def format_airplay_auth_error(device_name: str, access_info: Mapping[str, Any],
                              auth_mode: str = "", raw_err: str = "") -> str:
    access = str(access_info.get("access_control") or "")
    is_mac = bool(access_info.get("is_mac"))
    detail = f" ({raw_err})" if raw_err else ""
    mac_hint = (
        "On the receiving Mac, open System Settings → General → AirDrop & Handoff → "
        "AirPlay Receiver → Allow AirPlay for: 'Anyone on the same network' (no password)"
    )
    if access == "current_user":
        where = mac_hint if is_mac else (
            "Set AirPlay access on the receiver to 'Anyone on the same network'"
        )
        return (f"AirPlay 2 rejected by {device_name}: access is set to 'Current User'{detail}. "
                f"{where} — or press 'o' for Safari AirPlay")
    if access == "home_only":
        return (f"AirPlay 2 rejected by {device_name}: restricted to the same HomeKit home"
                f"{detail}. Change AirPlay access to 'Anyone on the same network' — "
                "or press 'o' for Safari AirPlay")
    if access == "password":
        where = (f"{mac_hint}, " if is_mac
                 else "Disable the AirPlay password and allow 'Anyone on the same network', ")
        return (f"AirPlay 2 rejected by {device_name}: password-protected AirPlay is not "
                f"supported by pyatv play_url{detail}. {where}or press 'o' for Safari AirPlay")
    if access == "pin_required":
        if is_mac:
            return (f"AirPlay 2 on {device_name} requires PIN/pairing{detail}. "
                    f"pyatv marks macOS AirPlay Receiver pairing as unsupported — {mac_hint}, "
                    f"try '{APP_NAME} --airplay-pair \"{device_name}\"', or press 'o' for Safari AirPlay")
        return (f"AirPlay 2 on {device_name} requires pairing{detail}. "
                f"Run '{APP_NAME} --airplay-pair \"{device_name}\"' (or press 'r' → Pair / Re-pair), "
                "or press 'o' for Safari AirPlay")
    if is_mac:
        extra = (" Saved credentials may be stale or rejected by macOS."
                 if auth_mode == "paired" else "")
        return (f"AirPlay 2 (pyatv) auth failed on Mac receiver {device_name}{detail}.{extra} "
                f"{mac_hint}. If macOS still rejects third-party HAP auth, press 'o' for Safari AirPlay")
    if auth_mode == "paired":
        return (f"AirPlay 2 (pyatv) rejected saved credentials for {device_name}{detail}. "
                f"Re-pair with '{APP_NAME} --airplay-pair \"{device_name}\"' (or press 'r' → Pair / Re-pair), "
                "or press 'o' for Safari AirPlay")
    return (f"AirPlay 2 (pyatv) not authenticated on {device_name}{detail}. "
            f"Check that AirPlay access is 'Anyone on the same network', "
            f"run '{APP_NAME} --airplay-pair \"{device_name}\"' (or press 'r' → Pair / Re-pair), "
            "or press 'o' for Safari AirPlay")


def _resolve_pyatv_airplay_credentials(
    cfg,
    device: AirPlayDevice,
    explicit_cred: str = "",
    credentials_by_key: Optional[Mapping[str, str]] = None,
) -> tuple[str, dict[str, Any]]:
    from pyatv.auth.hap_pairing import TRANSIENT_CREDENTIALS
    from pyatv.const import Protocol
    from pyatv.protocols.airplay.auth import extract_credentials
    from pyatv.protocols.airplay.utils import AirPlayMajorVersion, get_protocol_version
    from pyatv.settings import AirPlayVersion

    ap_service = cfg.get_service(Protocol.AirPlay)
    if ap_service is None:
        raise RuntimeError(f"No AirPlay service advertised by {device.name} ({device.host})")
    props = ap_service.properties or {}
    access_info = classify_airplay_access(props, device.model)
    explicit = (explicit_cred or "").strip()
    mapped = _lookup_credential_in_map(
        credentials_by_key or {},
        [
            device.device_id,
            getattr(cfg, "identifier", "") or "",
            getattr(ap_service, "identifier", "") or "",
            props.get("deviceid", ""),
            device.host,
        ],
    )
    if explicit:
        cfg.set_credentials(Protocol.AirPlay, explicit)
        return "paired", access_info
    if mapped:
        cfg.set_credentials(Protocol.AirPlay, mapped)
        return "paired", access_info
    if getattr(ap_service, "credentials", None):
        return "paired", access_info

    if access_info["access_control"] in ("current_user", "home_only", "password", "pin_required"):
        raise AirPlayAuthBlockedError(
            format_airplay_auth_error(device.name, access_info, auth_mode="none")
        )

    is_ap2 = False
    try:
        is_ap2 = (get_protocol_version(ap_service, AirPlayVersion.Auto)
                  == AirPlayMajorVersion.AirPlayV2)
    except Exception:
        is_ap2 = False
    if not is_ap2:
        try:
            is_ap2 = extract_credentials(ap_service) == TRANSIENT_CREDENTIALS
        except Exception:
            is_ap2 = False
    if is_ap2:
        # Workaround for pyatv 0.18.0: AirPlayStream.create_airplay_protocol() calls
        # parse_credentials(service.credentials) instead of extract_credentials(service).
        cfg.set_credentials(Protocol.AirPlay, str(TRANSIENT_CREDENTIALS))
        return "transient", access_info
    return "none", access_info


async def _pyatv_load_default_storage(loop):
    try:
        from pyatv.storage.file_storage import FileStorage
        storage = FileStorage.default_storage(loop)
        await storage.load()
        return storage
    except Exception:
        return None


async def _pyatv_find_config(loop, device: AirPlayDevice, storage=None):
    import pyatv
    from pyatv.const import Protocol

    atvs = await pyatv.scan(loop, hosts=[device.host], timeout=4, storage=storage)
    if not atvs:
        all_atvs = await pyatv.scan(loop, timeout=4, storage=storage)
        target_id = device.device_id.strip().lower()
        target_name = device.name.strip().lower()
        matches = []
        for cfg in all_atvs:
            addr_match = str(getattr(cfg, "address", "")) == device.host
            ids = {str(x).strip().lower() for x in (getattr(cfg, "all_identifiers", None) or [])}
            ap_svc = cfg.get_service(Protocol.AirPlay)
            if ap_svc is not None:
                did = str((ap_svc.properties or {}).get("deviceid", "")).strip().lower()
                if did:
                    ids.add(did)
            id_match = bool(target_id and target_id in ids)
            name_match = bool(target_name and str(getattr(cfg, "name", "")).strip().lower() == target_name)
            if addr_match or id_match or name_match:
                matches.append(cfg)
        atvs = matches
    if not atvs:
        raise RuntimeError(f"AirPlay device {device.name} ({device.host}) not found via pyatv")

    target_id = device.device_id.strip().lower()

    def _score(cfg) -> tuple[int, int, int]:
        ap_svc = cfg.get_service(Protocol.AirPlay)
        has_ap = 1 if ap_svc is not None else 0
        id_hit = 0
        port_hit = 0
        if ap_svc is not None:
            did = str((ap_svc.properties or {}).get("deviceid", "")).strip().lower()
            if target_id and did == target_id:
                id_hit = 1
            if ap_svc.port == device.port:
                port_hit = 1
        return (has_ap, id_hit, port_hit)

    return max(atvs, key=_score)


@dataclass
class AirPlayDevice:
    name: str
    host: str
    port: int = AIRPLAY_DEFAULT_PORT
    model: str = ""
    device_id: str = ""
    airplay2: bool = False
    instance: str = ""
    access_control: str = ""
    requires_password: bool = False
    pairing_required: bool = False

    def addr_str(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}" if self.port != AIRPLAY_DEFAULT_PORT else host

    def display_label(self) -> str:
        addr = self.addr_str()
        meta = []
        if self.model:
            meta.append(self.model)
        if self.name != addr and self.name != self.host:
            meta.append(addr)
        suffix = f" ({' · '.join(meta)})" if meta else ""
        if self.access_control == "current_user":
            tag = " [AirPlay 2 · Current User only]"
        elif self.access_control == "home_only":
            tag = " [AirPlay 2 · HomeKit only]"
        elif self.access_control == "password" or self.requires_password:
            tag = " [AirPlay 2 · Password]"
        elif self.access_control == "pin_required" or self.pairing_required:
            tag = " [AirPlay 2 · PIN]"
        elif self.airplay2:
            tag = " [AirPlay 2]"
        else:
            tag = ""
        return f"{self.name}{suffix}{tag}"

    def picker_label(self) -> str:
        return self.display_label()

    def cred_key(self) -> str:
        return (self.device_id or self.host).strip()

    def is_loopback(self) -> bool:
        h = self.host.strip("[]").lower()
        if h in ("127.0.0.1", "::1", "localhost"):
            return True
        try:
            return ipaddress.ip_address(h).is_loopback
        except ValueError:
            return False


def parse_airplay_target(text: str) -> AirPlayDevice:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("enter an AirPlay device IP address (e.g. 192.168.1.50)")
    if "://" in raw:
        raise ValueError("enter an IP or hostname without http:// (e.g. 192.168.1.50:7000)")
    if any(ch.isspace() for ch in raw):
        raise ValueError("AirPlay host must not contain spaces")

    host = ""
    port = AIRPLAY_DEFAULT_PORT
    if raw.startswith("["):
        m = re.match(r"^\[([^\]]+)\](?::(\d+))?$", raw)
        if not m:
            raise ValueError("invalid IPv6 address (use [::1] or [::1]:7000)")
        host = m.group(1)
        if m.group(2) is not None:
            port = int(m.group(2))
        try:
            ipaddress.IPv6Address(host)
        except ValueError as e:
            raise ValueError(f"invalid IPv6 address: {host}") from e
    elif raw.count(":") > 1:
        try:
            ipaddress.IPv6Address(raw)
        except ValueError as e:
            raise ValueError(f"invalid IPv6 address: {raw}") from e
        host = raw
    elif ":" in raw:
        host, port_s = raw.rsplit(":", 1)
        if not host or not port_s.isdigit():
            raise ValueError("use HOST:PORT (e.g. 192.168.1.50:7000)")
        port = int(port_s)
    else:
        host = raw

    if not (1 <= port <= 65535):
        raise ValueError("AirPlay port must be between 1 and 65535")

    is_ip = False
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        pass
    if not is_ip and not re.match(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?$", host):
        raise ValueError(f"invalid AirPlay host: {host}")

    name = f"[{host}]:{port}" if (":" in host and port != AIRPLAY_DEFAULT_PORT) else (
        f"{host}:{port}" if port != AIRPLAY_DEFAULT_PORT else host
    )
    return AirPlayDevice(name=name, host=host, port=port)


def _looks_like_airplay_host(text: str) -> bool:
    raw = (text or "").strip()
    if not raw or "://" in raw or any(ch.isspace() for ch in raw):
        return False
    try:
        dev = parse_airplay_target(raw)
    except ValueError:
        return False
    try:
        ipaddress.ip_address(dev.host)
        return True
    except ValueError:
        low = dev.host.lower().rstrip(".")
        return low == "localhost" or low.endswith(".local")


def _lookup_airplay_instance(instance: str, timeout: float = 2.0) -> Optional[AirPlayDevice]:
    lines = _run_dnssd_lines(
        ["-L", instance, "_airplay._tcp", "local."],
        timeout=timeout,
        stop_predicate=lambda ls: (
            any("can be reached at" in l for l in ls) and any("=" in l for l in ls)
        ),
    )
    host = ""
    port = AIRPLAY_DEFAULT_PORT
    txt: dict[str, str] = {}
    for line in lines:
        m = re.search(r"can be reached at\s+(\S+):(\d+)\b", line)
        if m:
            host = m.group(1)
            port = int(m.group(2))
        elif "=" in line and not line.startswith("Lookup "):
            parsed_txt = _parse_dnssd_txt(line)
            if parsed_txt:
                txt.update(parsed_txt)
    if not host:
        return None
    ip = _resolve_mdns_ipv4(host, port) or host.rstrip(".")
    srcvers_raw = txt.get("srcvers", "")
    try:
        srcvers_major = int(srcvers_raw.split(".", 1)[0]) if srcvers_raw else 0
    except ValueError:
        srcvers_major = 0
    airplay2 = bool(txt.get("pk")) or srcvers_major >= 360
    access_info = classify_airplay_access(txt, txt.get("model", ""))
    return AirPlayDevice(
        name=instance,
        host=ip,
        port=port,
        model=txt.get("model", ""),
        device_id=txt.get("deviceid", ""),
        airplay2=airplay2,
        instance=instance,
        access_control=access_info["access_control"],
        requires_password=access_info["requires_password"],
        pairing_required=access_info["pairing_required"],
    )


def discover_airplay_devices(timeout: float = 2.5) -> list[AirPlayDevice]:
    add_re = re.compile(r"^\S+\s+Add\s+(\d+)\s+\d+\s+\S+\s+_airplay\._tcp\.?\s+(.+)$")

    def has_final_add(lines: list[str]) -> bool:
        return any((m := add_re.match(l)) and int(m.group(1)) == 2 for l in lines)

    lines = _run_dnssd_lines(["-B", "_airplay._tcp", "local."], timeout=timeout,
                             stop_predicate=has_final_add)
    instances: list[str] = []
    seen_inst: set[str] = set()
    for line in lines:
        m = add_re.match(line)
        if not m:
            continue
        inst = _unescape_dnssd_text(m.group(2).strip())
        if inst and inst not in seen_inst:
            seen_inst.add(inst)
            instances.append(inst)
    if not instances:
        return []

    found: list[AirPlayDevice] = []
    lock = threading.Lock()

    def worker(inst: str):
        dev = _lookup_airplay_instance(inst)
        if dev is not None:
            with lock:
                found.append(dev)

    threads = [threading.Thread(target=worker, args=(inst,), daemon=True) for inst in instances]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3.0)

    dedup: list[AirPlayDevice] = []
    seen_addr: set[tuple[str, int]] = set()
    seen_id: set[str] = set()
    for dev in sorted(found, key=lambda d: (d.name.lower(), d.host)):
        addr_key = (dev.host, dev.port)
        if addr_key in seen_addr:
            continue
        if dev.device_id and dev.device_id in seen_id:
            continue
        seen_addr.add(addr_key)
        if dev.device_id:
            seen_id.add(dev.device_id)
        dedup.append(dev)
    return dedup


def resolve_airplay_device(spec: Optional[str], timeout: float = 3.0) -> Optional[AirPlayDevice]:
    if not spec or spec.strip().lower() == "safari":
        return None
    if _looks_like_airplay_host(spec):
        return parse_airplay_target(spec)
    devices = discover_airplay_devices(timeout=timeout)
    q = spec.strip().lower()
    exact = [d for d in devices if d.name.lower() == q or d.instance.lower() == q]
    matches = exact or [
        d for d in devices
        if q in d.name.lower() or q in d.model.lower() or q in d.instance.lower()
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        listing = "\n  ".join(d.display_label() for d in matches)
        raise ValueError(f'Multiple AirPlay devices match "{spec}":\n  {listing}\n'
                         "Pass a more specific name or IP with --airplay-device.")
    if devices:
        listing = "\n  ".join(d.display_label() for d in devices)
        raise ValueError(f'No AirPlay device matches "{spec}". Found:\n  {listing}')
    raise ValueError(f'No AirPlay devices found matching "{spec}". '
                     "Pass --airplay-device IP or --airplay-device safari.")


@dataclass
class AirPlaySnapshot:
    device_name: str
    host: str
    port: int
    backend: str
    connected: bool
    state: str
    current_time: Optional[float]
    duration: Optional[float]
    volume: Optional[float]
    error: Optional[str]


def pair_airplay_pyatv(device: AirPlayDevice, store: PresetStore, pin_prompt_fn,
                       log=None) -> tuple[bool, str]:
    if not has_pyatv():
        return False, "Install pyatv first: pip3 install pyatv"

    async def _do_pair():
        import pyatv
        from pyatv.const import Protocol
        loop = asyncio.get_running_loop()
        storage = await _pyatv_load_default_storage(loop)
        try:
            cfg = await _pyatv_find_config(loop, device, storage=storage)
        except Exception as e:
            return False, str(e)
        ap_service = cfg.get_service(Protocol.AirPlay)
        if ap_service is None:
            return False, f"No AirPlay service advertised by {device.name} ({device.host})."
        access_info = classify_airplay_access(ap_service.properties or {}, device.model)
        if access_info["access_control"] in ("current_user", "home_only", "password"):
            return False, format_airplay_auth_error(device.name, access_info, auth_mode="pair")
        pairing = await pyatv.pair(cfg, Protocol.AirPlay, loop, storage=storage)
        try:
            try:
                await pairing.begin()
            except Exception as e:
                ename = type(e).__name__
                if ename in ("AuthenticationError", "InvalidCredentialsError", "PairingError"):
                    return False, format_airplay_auth_error(
                        device.name, access_info, auth_mode="pair", raw_err=_short_error(e)
                    )
                raise
            if pairing.device_provides_pin:
                pin = pin_prompt_fn()
                if not pin:
                    return False, "Pairing cancelled."
                pin_s = str(pin).strip()
                if not pin_s.isdigit():
                    return False, "AirPlay PIN must be digits only."
                pairing.pin(int(pin_s))
            else:
                pin = pin_prompt_fn()
                if pin and str(pin).strip().isdigit():
                    pairing.pin(int(str(pin).strip()))
                else:
                    generated = secrets.randbelow(9000) + 1000
                    if log:
                        log(f"AirPlay pairing PIN for {device.name}: {generated:04d}")
                    pairing.pin(generated)
            try:
                await pairing.finish()
            except Exception as e:
                ename = type(e).__name__
                if ename in ("AuthenticationError", "InvalidCredentialsError", "PairingError"):
                    return False, format_airplay_auth_error(
                        device.name, access_info, auth_mode="pair", raw_err=_short_error(e)
                    )
                raise
            if not pairing.has_paired:
                return False, "AirPlay pairing did not complete."
            cred = pairing.service.credentials or ""
            canonical_key = (
                str((ap_service.properties or {}).get("deviceid", "")).strip()
                or str(getattr(cfg, "identifier", "") or "").strip()
                or device.cred_key()
            )
            if not device.device_id and canonical_key and canonical_key != device.host:
                device.device_id = canonical_key
            if cred:
                store.set_airplay_credential(canonical_key, cred)
            return True, f"Paired with {device.name}."
        finally:
            with contextlib.suppress(Exception):
                await pairing.close()

    try:
        ok, msg = asyncio.run(_do_pair())
    except Exception as e:
        ok, msg = False, f"AirPlay pairing failed: {_short_error(e)}"
    if log:
        log(msg if ok else f"WARNING {msg}")
    return ok, msg


class AirPlaySession:
    """Direct terminal AirPlay session: pure-stdlib AirPlay 1 HTTP or optional pyatv AirPlay 2."""

    def __init__(self, device: AirPlayDevice, log, credential: str = "",
                 credentials_by_key: Optional[Mapping[str, str]] = None):
        self.device = device
        self.log = log
        self.credential = (credential or "").strip()
        self.credentials_by_key: dict[str, str] = (
            dict(credentials_by_key) if credentials_by_key else {}
        )
        self.session_id = str(uuid.uuid4())
        self.use_pyatv = has_pyatv() and (bool(self.credential) or not device.is_loopback())
        self.backend = "AirPlay 2 (pyatv)" if self.use_pyatv else "AirPlay 1"
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._cmd_lock = threading.Lock()
        self._cmds: list[tuple[str, float]] = []
        self._thread: Optional[threading.Thread] = None
        self.connected = False
        self.state = "Connecting"
        self.current_time: Optional[float] = None
        self.duration: Optional[float] = None
        self.playback_rate: float = 1.0
        self._pos_updated_at: float = 0.0
        self.volume_level: Optional[float] = None
        self.error: Optional[str] = None

    def start_playback(self, stream_url: str, title: str,
                       hls_buffer: Optional[DiskHlsBuffer] = None,
                       prebuffer_secs: int = 0,
                       start_position_secs: float = 0.0,
                       duration_secs: Optional[float] = None) -> None:
        if duration_secs is not None and duration_secs > 0:
            with self._lock:
                self.duration = float(duration_secs)
        t = threading.Thread(
            target=self._run,
            args=(stream_url, title, hls_buffer, prebuffer_secs,
                  max(0.0, float(start_position_secs or 0.0))),
            name="airplay-session",
            daemon=True,
        )
        self._thread = t
        t.start()

    def _run(self, stream_url: str, title: str,
             hls_buffer: Optional[DiskHlsBuffer], prebuffer_secs: int,
             start_position_secs: float = 0.0) -> None:
        if hls_buffer is not None and prebuffer_secs > 0:
            with self._lock:
                self.state = f"Pre-buffering 0s / {prebuffer_secs}s"
            self.log(f"AirPlay waiting for {prebuffer_secs}s disk buffer before sending to {self.device.name}...")

            def _on_progress(have_s: float, need_s: float) -> None:
                need_i = max(1, int(round(need_s))) if need_s > 0 else prebuffer_secs
                have_i = min(need_i, int(have_s))
                with self._lock:
                    if not self._stop_event.is_set():
                        self.state = f"Pre-buffering {have_i}s / {need_i}s"

            ready, buffered_s = hls_buffer.wait_buffered_secs(
                prebuffer_secs, timeout=120.0, stop_event=self._stop_event,
                progress_cb=_on_progress,
            )
            if self._stop_event.is_set():
                return
            if ready:
                self.log(f"AirPlay pre-buffer ready ({int(round(buffered_s))}s cached) — "
                         f"connecting to {self.device.name}")
            else:
                self.log(f"WARNING AirPlay pre-buffer ended early ({int(round(buffered_s))}s cached) — "
                         f"connecting to {self.device.name}")
            with self._lock:
                self.state = "Connecting"

        if self.use_pyatv:
            self._run_pyatv(stream_url, start_position_secs=start_position_secs)
        else:
            self._run_airplay1(stream_url, start_position_secs=start_position_secs)

    def _ap1_request(self, method: str, path: str, body: bytes = b"",
                     ctype: str = "", timeout: float = 5.0) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection(self.device.host, self.device.port, timeout=timeout)
        try:
            hdrs = {
                "User-Agent": "MediaControl/1.0",
                "X-Apple-Session-ID": self.session_id,
            }
            if ctype:
                hdrs["Content-Type"] = ctype
            conn.request(method, path, body=body if body else None, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, data
        finally:
            conn.close()

    def _run_airplay1(self, stream_url: str, start_position_secs: float = 0.0) -> None:
        with self._lock:
            dur = self.duration
        if start_position_secs > 0 and dur and dur > 0:
            ratio = min(0.999, start_position_secs / dur)
        else:
            ratio = 0.0
        payload = f"Content-Location: {stream_url}\nStart-Position: {ratio:.6f}\n".encode("utf-8")
        try:
            status, _ = self._ap1_request("POST", "/play", payload, "text/parameters", timeout=6.0)
        except Exception as e:
            msg = f"Couldn't connect to AirPlay device {self.device.addr_str()}: {_short_error(e)}"
            with self._lock:
                self.connected = False
                self.state = "Error"
                self.error = msg
            self.log(f"WARNING {msg}")
            return

        if status in (400, 401, 403):
            msg = ("AirPlay 2 auth required — run 'pip3 install pyatv' for direct terminal "
                   "AirPlay 2, or press 'o' for Safari AirPlay")
            with self._lock:
                self.connected = False
                self.state = "Error"
                self.error = msg
            self.log(f"WARNING {msg}")
            return
        if not (200 <= status < 300):
            msg = f"AirPlay device returned HTTP {status} on /play"
            with self._lock:
                self.connected = False
                self.state = "Error"
                self.error = msg
            self.log(f"WARNING {msg}")
            return

        if start_position_secs > 0:
            with contextlib.suppress(Exception):
                self._ap1_request("POST", f"/scrub?position={start_position_secs:.6f}", timeout=4.0)

        with self._lock:
            self.connected = True
            self.state = "PLAYING"
            self.current_time = start_position_secs if start_position_secs > 0 else 0.0
            self.playback_rate = 1.0
            self._pos_updated_at = time.monotonic()
        self.log(f"AirPlay 1 playing on {self.device.name}")

        while not self._stop_event.wait(2.0):
            try:
                p_status, p_body = self._ap1_request("GET", "/playback-info", timeout=3.0)
            except Exception:
                continue
            if p_status == 200 and p_body:
                try:
                    info = plistlib.loads(p_body)
                except Exception:
                    info = {}
                if isinstance(info, dict):
                    with self._lock:
                        if isinstance(info.get("duration"), (int, float)):
                            self.duration = float(info["duration"])
                        if isinstance(info.get("position"), (int, float)):
                            self.current_time = float(info["position"])
                            self._pos_updated_at = time.monotonic()
                        rate = info.get("rate")
                        if isinstance(rate, (int, float)):
                            self.playback_rate = float(rate)
                            if rate == 0:
                                self.state = "PAUSED"
                            elif info.get("readyToPlay", True):
                                self.state = "PLAYING"

    def _run_pyatv(self, stream_url: str, start_position_secs: float = 0.0) -> None:
        access_info: dict[str, Any] = classify_airplay_access({}, self.device.model)
        auth_mode = ""

        async def _main():
            nonlocal access_info, auth_mode
            import pyatv
            from pyatv.const import FeatureName, FeatureState
            loop = asyncio.get_running_loop()
            storage = await _pyatv_load_default_storage(loop)
            cfg = await _pyatv_find_config(loop, self.device, storage=storage)
            auth_mode, access_info = _resolve_pyatv_airplay_credentials(
                cfg,
                self.device,
                explicit_cred=self.credential,
                credentials_by_key=self.credentials_by_key,
            )
            atv = await pyatv.connect(cfg, loop, storage=storage)
            play_task = None
            warned_rc = False
            try:
                with self._lock:
                    self.connected = False
                    self.state = "Authenticating"
                if start_position_secs > 0:
                    play_task = asyncio.create_task(
                        atv.stream.play_url(stream_url, position=int(round(start_position_secs)))
                    )
                else:
                    play_task = asyncio.create_task(atv.stream.play_url(stream_url))
                # Give immediate auth/RTSP rejections a short window before reporting PLAYING.
                deadline = time.monotonic() + 0.6
                while not play_task.done() and not self._stop_event.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                if play_task.done():
                    play_task.result()
                    with self._lock:
                        self.connected = False
                        self.state = "Stopped"
                    self.log(f"AirPlay 2 (pyatv, {auth_mode}) playback ended on {self.device.name}")
                    return
                if not self._stop_event.is_set():
                    with self._lock:
                        self.connected = True
                        self.state = "PLAYING"
                        self.current_time = start_position_secs if start_position_secs > 0 else 0.0
                        self.playback_rate = 1.0
                        self._pos_updated_at = time.monotonic()
                    self.log(f"AirPlay 2 (pyatv, {auth_mode}) playing on {self.device.name}")

                while not self._stop_event.is_set():
                    if play_task.done():
                        play_task.result()
                        with self._lock:
                            self.connected = False
                            self.state = "Stopped"
                        self.log(f"AirPlay 2 (pyatv, {auth_mode}) playback ended on {self.device.name}")
                        break
                    with self._cmd_lock:
                        pending_cmds = list(self._cmds)
                        self._cmds.clear()
                    for cmd, val in pending_cmds:
                        with contextlib.suppress(Exception):
                            if cmd == "pause":
                                if atv.features.in_state(FeatureState.Available, FeatureName.Pause):
                                    await atv.remote_control.pause()
                                    with self._lock:
                                        self.state = "PAUSED"
                                        self.playback_rate = 0.0
                                elif not warned_rc:
                                    warned_rc = True
                                    self.log("AirPlay target doesn't support remote pause/seek/volume via pyatv (only Stop)")
                            elif cmd == "play":
                                if atv.features.in_state(FeatureState.Available, FeatureName.Play):
                                    await atv.remote_control.play()
                                    with self._lock:
                                        self.state = "PLAYING"
                                        self.playback_rate = 1.0
                                elif not warned_rc:
                                    warned_rc = True
                                    self.log("AirPlay target doesn't support remote pause/seek/volume via pyatv (only Stop)")
                            elif cmd == "seek":
                                if atv.features.in_state(FeatureState.Available, FeatureName.SetPosition):
                                    await atv.remote_control.set_position(int(max(0, val)))
                                    with self._lock:
                                        self.current_time = max(0.0, val)
                                        self._pos_updated_at = time.monotonic()
                                elif not warned_rc:
                                    warned_rc = True
                                    self.log("AirPlay target doesn't support remote pause/seek/volume via pyatv (only Stop)")
                            elif cmd == "vol_up":
                                if atv.features.in_state(FeatureState.Available, FeatureName.VolumeUp):
                                    await atv.audio.volume_up()
                                elif not warned_rc:
                                    warned_rc = True
                                    self.log("AirPlay target doesn't support remote pause/seek/volume via pyatv (only Stop)")
                            elif cmd == "vol_down":
                                if atv.features.in_state(FeatureState.Available, FeatureName.VolumeDown):
                                    await atv.audio.volume_down()
                                elif not warned_rc:
                                    warned_rc = True
                                    self.log("AirPlay target doesn't support remote pause/seek/volume via pyatv (only Stop)")
                    if atv.features.in_state(FeatureState.Available, FeatureName.Position):
                        with contextlib.suppress(Exception):
                            playing = await atv.metadata.playing()
                            if playing:
                                with self._lock:
                                    if playing.position is not None:
                                        self.current_time = float(playing.position)
                                        self._pos_updated_at = time.monotonic()
                                    if playing.total_time is not None:
                                        self.duration = float(playing.total_time)
                                    st_name = str(getattr(playing.device_state, "name", "")).upper()
                                    if st_name in ("PLAYING", "PAUSED", "LOADING"):
                                        self.state = st_name
                                        self.playback_rate = 1.0 if st_name == "PLAYING" else 0.0
                    await asyncio.sleep(0.25)

                if self._stop_event.is_set():
                    with contextlib.suppress(Exception):
                        await atv.remote_control.stop()
                    if play_task is not None and not play_task.done():
                        play_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await play_task
            finally:
                if play_task is not None and not play_task.done():
                    play_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await play_task
                with contextlib.suppress(Exception):
                    pending = atv.close()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)

        try:
            asyncio.run(_main())
        except AirPlayAuthBlockedError as e:
            msg = str(e)
            with self._lock:
                self.connected = False
                self.state = "Error"
                self.error = msg
            self.log(f"WARNING {msg}")
        except Exception as e:
            ename = type(e).__name__
            if ename in ("AuthenticationError", "InvalidCredentialsError", "PairingError"):
                msg = format_airplay_auth_error(
                    self.device.name, access_info, auth_mode=auth_mode, raw_err=_short_error(e)
                )
            else:
                msg = (f"AirPlay 2 (pyatv) error: {_short_error(e)} — "
                       "press 'o' to use Safari AirPlay")
            with self._lock:
                self.connected = False
                self.state = "Error"
                self.error = msg
            self.log(f"WARNING {msg}")

    def _estimated_position(self) -> Optional[float]:
        pos = self.current_time
        if pos is None:
            return None
        if self.state == "PLAYING" and self._pos_updated_at > 0:
            pos += max(0.0, time.monotonic() - self._pos_updated_at) * self.playback_rate
        if self.duration is not None and self.duration > 0:
            pos = min(pos, self.duration)
        return max(0.0, pos)

    def toggle_pause(self) -> bool:
        with self._lock:
            is_playing = self.state == "PLAYING"
            connected = self.connected
        if not connected:
            self.log("WARNING AirPlay isn't ready yet")
            return False
        if self.use_pyatv:
            with self._cmd_lock:
                self._cmds.append(("pause" if is_playing else "play", 0.0))
            return True
        val = "0.000000" if is_playing else "1.000000"
        try:
            st, _ = self._ap1_request("POST", f"/rate?value={val}", timeout=4.0)
            if 200 <= st < 300:
                with self._lock:
                    self.state = "PAUSED" if is_playing else "PLAYING"
                    self.playback_rate = 0.0 if is_playing else 1.0
                    self._pos_updated_at = time.monotonic()
                self.log("AirPlay: Paused" if is_playing else "AirPlay: Playing")
                return True
        except Exception as e:
            self.log(f"WARNING AirPlay rate failed: {_short_error(e)}")
        return False

    def seek_relative(self, delta_secs: float) -> bool:
        with self._lock:
            connected = self.connected
            pos = self._estimated_position()
            dur = self.duration
        if not connected:
            self.log("WARNING AirPlay isn't ready yet")
            return False
        target = max(0.0, (pos or 0.0) + delta_secs)
        if dur is not None and dur > 1.0:
            target = min(target, dur - 1.0)
        if self.use_pyatv:
            with self._cmd_lock:
                self._cmds.append(("seek", target))
            return True
        try:
            st, _ = self._ap1_request("POST", f"/scrub?position={target:.6f}", timeout=4.0)
            if 200 <= st < 300:
                with self._lock:
                    self.current_time = target
                    self._pos_updated_at = time.monotonic()
                self.log(f"AirPlay: seek to {fmt_duration(target)}")
                return True
        except Exception as e:
            self.log(f"WARNING AirPlay seek failed: {_short_error(e)}")
        return False

    def adjust_volume(self, delta: float) -> bool:
        if not self.use_pyatv:
            self.log("AirPlay 1 doesn't support remote volume — use your TV remote")
            return False
        with self._cmd_lock:
            self._cmds.append(("vol_up" if delta >= 0 else "vol_down", 0.0))
        return True

    def snapshot(self) -> AirPlaySnapshot:
        with self._lock:
            return AirPlaySnapshot(
                device_name=self.device.name,
                host=self.device.host,
                port=self.device.port,
                backend=self.backend,
                connected=self.connected,
                state=self.state,
                current_time=self._estimated_position(),
                duration=self.duration,
                volume=self.volume_level,
                error=self.error,
            )

    def stop_and_close(self) -> None:
        with self._lock:
            was_connected = self.connected
            use_ap1 = not self.use_pyatv
        self._stop_event.set()
        if was_connected and use_ap1:
            with contextlib.suppress(Exception):
                self._ap1_request("POST", "/stop", timeout=2.0)
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class PlaybackProgressSyncer:
    """Periodically syncs exact playback position & watched state back to Jellyfin."""

    def __init__(self, server: "RelayServer", user_id: str = "", user_name: str = "",
                 enabled: bool = True, interval_secs: float = PROGRESS_SYNC_INTERVAL_SECS):
        self.server = server
        self._preferred_user = (user_id or "").strip()
        self._resolved_uid: str = ""
        self._resolved_uname: str = (user_name or "").strip()
        self.enabled: bool = bool(enabled)
        self.interval_secs: float = max(0.5, float(interval_secs or PROGRESS_SYNC_INTERVAL_SECS))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_exact_pos: Optional[float] = None
        self._last_exact_src: str = ""
        self._last_synced_pos: Optional[float] = None
        self._last_sync_mono: float = 0.0
        self._saw_active: bool = False
        self._saw_finished: bool = False
        self.marked_watched: bool = False
        self.last_sync_status: str = ""
        self.last_sync_summary: str = ""

    def _ensure_user(self) -> tuple[str, str]:
        with self._lock:
            if self._resolved_uid:
                return self._resolved_uid, self._resolved_uname
        uid, uname = resolve_user_profile(
            self.server.src.base_url, self.server.src.api_key,
            preferred_user=self._preferred_user, preferred_name=self._resolved_uname,
        )
        with self._lock:
            if uid:
                self._resolved_uid = uid
                if uname:
                    self._resolved_uname = uname
            return self._resolved_uid, self._resolved_uname

    def user_display(self) -> str:
        with self._lock:
            return self._resolved_uname or self._resolved_uid or self._preferred_user

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            self.enabled = bool(enabled)
            if not self.enabled and not self.marked_watched:
                self.last_sync_status = "Off"
            elif self.enabled and self.last_sync_status == "Off":
                self.last_sync_status = ""
        self.server.log(f"Jellyfin progress sync {'enabled' if enabled else 'disabled'}")

    def _sample(self) -> tuple[Optional[float], str, bool]:
        pos, src = self.server.estimated_playback_position()
        cast_snap = self.server.cast_snapshot()
        ap_snap = self.server.airplay_snapshot()
        vlc_snap = self.server.vlc_snapshot()
        is_playing = bool(
            (cast_snap and cast_snap.state == "PLAYING")
            or (ap_snap and ap_snap.state == "PLAYING")
            or (vlc_snap and vlc_snap.state == "PLAYING")
            or (src == "browser" and pos is not None and pos > 0)
        )
        with self._lock:
            if is_playing:
                self._saw_active = True
            if src in EXACT_POSITION_SOURCES and pos is not None and pos >= 0:
                self._last_exact_pos = float(pos)
                self._last_exact_src = src
            if self._saw_active and (
                (cast_snap is not None and cast_snap.state == "IDLE (FINISHED)")
                or (ap_snap is not None and ap_snap.state == "Stopped")
                or (vlc_snap is not None and vlc_snap.state == "Stopped")
            ):
                self._saw_finished = True
            return self._last_exact_pos, self._last_exact_src, self._saw_finished

    def start(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._last_sync_mono = time.monotonic()
            self._thread = threading.Thread(target=self._run, name="jf-progress-sync", daemon=True)
            self._thread.start()

    def _sync_once(self, force: bool = False, force_watched: bool = False) -> str:
        pos, _src, finished = self._sample()
        with self._lock:
            if not self.enabled and not force_watched:
                return ""
            if self.marked_watched:
                return self.last_sync_summary
            last_synced = self._last_synced_pos

        info = self.server.src.info
        runtime = info.runtime_seconds if info else None
        outro = info.outro_start_seconds if info else None
        if force_watched:
            action = "watched"
        else:
            action, _ = classify_playback_sync(pos, runtime, outro, finished=finished)
        if action == "skip":
            return ""

        uid, uname = self._ensure_user()
        if not uid:
            return ""
        who = f" ({uname})" if uname else ""
        if action == "watched":
            ok, msg = mark_jellyfin_played(
                self.server.src.base_url, self.server.src.item_id,
                self.server.src.api_key, user_id=uid, played=True, timeout=3.0,
            )
            if ok:
                with self._lock:
                    self.marked_watched = True
                    self.last_sync_status = f"Marked watched ✓{who}"
                    self.last_sync_summary = f"Marked as watched on Jellyfin{who}"
                    self._last_sync_mono = time.monotonic()
                self.server.log(f"Jellyfin: marked as watched{who}")
                return self.last_sync_summary
            self.server.log(f"WARNING {msg}")
            return ""

        assert pos is not None
        min_delta = 2.0 if force else 5.0
        if last_synced is not None and abs(pos - last_synced) < min_delta:
            return self.last_sync_summary
        ok, msg = report_jellyfin_progress(
            self.server.src.base_url, self.server.src.item_id,
            self.server.src.api_key, pos, user_id=uid, timeout=3.0,
        )
        if ok:
            with self._lock:
                self._last_synced_pos = pos
                self._last_sync_mono = time.monotonic()
                self.last_sync_status = f"Saved {fmt_duration(pos)}{who}"
                self.last_sync_summary = f"Jellyfin progress saved at {fmt_duration(pos)}{who}"
            self.server.log(f"Jellyfin: saved progress at {fmt_duration(pos)}{who}")
            return self.last_sync_summary
        self.server.log(f"WARNING {msg}")
        return ""

    def _run(self) -> None:
        poll_step = min(2.0, max(0.2, self.interval_secs / 4.0))
        while not self._stop_event.wait(poll_step):
            self._sample()
            with self._lock:
                due = (
                    self.enabled
                    and not self.marked_watched
                    and (time.monotonic() - self._last_sync_mono) >= self.interval_secs
                )
            if due:
                with contextlib.suppress(Exception):
                    self._sync_once(force=False)

    def mark_watched(self, played: bool = True) -> tuple[bool, str]:
        uid, uname = self._ensure_user()
        if not uid:
            return False, "couldn't determine Jellyfin user profile"
        who = f" ({uname})" if uname else ""
        ok, msg = mark_jellyfin_played(
            self.server.src.base_url, self.server.src.item_id,
            self.server.src.api_key, user_id=uid, played=played, timeout=5.0,
        )
        if ok:
            with self._lock:
                self.marked_watched = bool(played)
                self.last_sync_status = (f"Marked watched ✓{who}" if played else f"Marked unwatched{who}")
                self.last_sync_summary = f"{msg}{who}"
            self.server.log(f"Jellyfin: {msg.lower()}{who}")
            return True, f"{msg}{who}"
        self.server.log(f"WARNING {msg}")
        return False, msg

    def save_now(self, position_secs: float) -> tuple[bool, str]:
        uid, uname = self._ensure_user()
        if not uid:
            return False, "couldn't determine Jellyfin user profile"
        who = f" ({uname})" if uname else ""
        pos = max(0.0, float(position_secs))
        ok, msg = report_jellyfin_progress(
            self.server.src.base_url, self.server.src.item_id,
            self.server.src.api_key, pos, user_id=uid, timeout=5.0,
        )
        if ok:
            with self._lock:
                self._last_exact_pos = pos
                self._last_synced_pos = pos
                self._last_sync_mono = time.monotonic()
                self.marked_watched = False
                self.last_sync_status = f"Saved {fmt_duration(pos)}{who}"
                self.last_sync_summary = f"Jellyfin progress saved at {fmt_duration(pos)}{who}"
            self.server.log(f"Jellyfin: saved progress at {fmt_duration(pos)}{who}")
            return True, f"{msg}{who}"
        self.server.log(f"WARNING {msg}")
        return False, msg

    def last_known_exact_position(self) -> Optional[float]:
        self._sample()
        with self._lock:
            return self._last_exact_pos

    def finalize(self, force_watched: bool = False, skip_sync: bool = False) -> str:
        self._stop_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if skip_sync:
            return ""
        try:
            return self._sync_once(force=True, force_watched=force_watched)
        except Exception:
            return ""


class RelayServer:
    """Owns the HTTP server thread. Raises OSError (port busy) or RuntimeError."""

    def __init__(self, mode: str, src: JellyfinSource, log,
                 cast_device: Optional[CastDevice] = None,
                 airplay_device: Optional[AirPlayDevice] = None,
                 airplay_credential: str = "",
                 airplay_credentials: Optional[Mapping[str, str]] = None,
                 start_position_secs: float = 0.0,
                 queue_meta: Optional[dict] = None,
                 vlc_binary: Optional[str] = None,
                 user_id: str = "",
                 user_name: str = "",
                 sync_interval_secs: float = PROGRESS_SYNC_INTERVAL_SECS):
        self.mode, self.src, self.log = mode, src, log
        self.start_position_secs = max(0.0, float(start_position_secs or 0.0))
        self.src.start_position_secs = self.start_position_secs
        self.queue_meta: Optional[dict] = dict(queue_meta) if isinstance(queue_meta, dict) else None
        self.cast_device: Optional[CastDevice] = cast_device
        self.cast_session: Optional[CastSession] = None
        self.airplay_device: Optional[AirPlayDevice] = airplay_device
        self.airplay_credential: str = airplay_credential
        self.airplay_credentials: dict[str, str] = (
            dict(airplay_credentials) if airplay_credentials else {}
        )
        self.airplay_session: Optional[AirPlaySession] = None
        self._vlc_binary: Optional[str] = vlc_binary
        self.vlc_session: Optional[VlcSession] = None
        self.progress_sync = PlaybackProgressSyncer(
            self, user_id=user_id, user_name=user_name,
            enabled=src.s.sync_progress, interval_secs=sync_interval_secs,
        )
        self.player_ctrl = PlayerControlState(
            title=src.title or "Jellyfin Stream",
            src_url=f"{src.prefix}master.m3u8",
            start_pos=self.start_position_secs,
            duration=src.info.runtime_seconds if src.info else None,
            queue_meta=self.queue_meta,
            has_text_sub=src.has_hls_text_subtitle(),
        )
        self.lan_ip = get_lan_ip()
        if mode == "airplay" and not self.lan_ip and not (airplay_device and airplay_device.is_loopback()):
            raise RuntimeError("Couldn't detect this Mac's Wi-Fi IP. AirPlay needs it (the TV "
                               "can't reach 'localhost'). Check Wi-Fi or use URL mode.")
        if mode == "cast" and not self.lan_ip and not (cast_device and cast_device.is_loopback()):
            raise RuntimeError("Couldn't detect this Mac's Wi-Fi IP. Google Cast needs it so your "
                               "TV can reach this Mac. Check Wi-Fi or use URL mode.")
        self.session_dir: Optional[Path] = None
        self.hls_buffer: Optional[DiskHlsBuffer] = None
        self.file_buffer: Optional[DiskFileBuffer] = None
        self.mkv_buffer: Optional[DiskMkvBuffer] = None
        self._mkv_seq = 0
        self._live_mkv_lock = threading.Lock()
        self._live_mkv: Optional[LiveMkvStream] = None
        self._live_mkv_key: Optional[tuple[float, int]] = None
        self._live_mkv_seq = 0
        self.local_hdr: Optional[LocalHdrTranscoder] = None
        self.ass_remux: Optional[SoftAssMkvRemuxer] = None
        self._caffeinate: Optional[subprocess.Popen] = None
        self.raw_token: Optional[str] = None
        self._eager_hls = False
        self._eager_mkv = False
        self.stats = RelayStats()
        try:
            if src.s.buffer_mode == "disk":
                cleanup_stale_session_caches()
                self.session_dir = make_session_cache_dir()
                atexit.register(self._remove_session_dir)
                if src.uses_local_hdr:
                    self.raw_token = secrets.token_urlsafe(24)
                    loop_url = f"http://127.0.0.1:{src.s.port}/_internal/raw?token={self.raw_token}"
                    self.local_hdr = LocalHdrTranscoder(src, log, cache_dir=self.session_dir,
                                                        loopback_url=loop_url)
                else:
                    self.hls_buffer = DiskHlsBuffer(
                        src, self.session_dir / "hls", log,
                        start_position_secs=self.start_position_secs,
                    )
                    if src.is_static_direct():
                        self.file_buffer = DiskFileBuffer(src, self.session_dir / "file", log)
                    if src.needs_soft_sub_mkv() and find_ffmpeg():
                        self.ass_remux = SoftAssMkvRemuxer(
                            src, log,
                            hls_buffer=None,
                            loopback_base=f"http://127.0.0.1:{src.s.port}",
                            cache_dir=self.session_dir / "ass",
                        )
                    if mode in ("vlc", "url") and not src.is_static_direct():
                        self.mkv_buffer = DiskMkvBuffer(
                            src, self.session_dir / "mkv", log,
                            ass_remux=self.ass_remux,
                            start_position_secs=self.start_position_secs,
                        )
                    self._eager_hls = mode in ("airplay", "cast")
                    self._eager_mkv = (mode == "vlc" and self.mkv_buffer is not None)
            else:
                self.local_hdr = LocalHdrTranscoder(src, log) if src.uses_local_hdr else None
                if src.needs_soft_sub_mkv() and find_ffmpeg():
                    self.ass_remux = SoftAssMkvRemuxer(
                        src, log,
                        hls_buffer=None,
                        loopback_base=f"http://127.0.0.1:{src.s.port}",
                    )
            self.httpd = _RelayHTTPServer(
                ("0.0.0.0", src.s.port),
                make_handler(src, log, self.stats, self.local_hdr,
                             self.hls_buffer, self.file_buffer, self.raw_token,
                             player_ctrl=self.player_ctrl, ass_remux=self.ass_remux,
                             get_mkv_buffer=lambda: self.mkv_buffer,
                             get_live_mkv=self.get_live_mkv),
                log,
            )
        except Exception:
            self._stop_live_mkv()
            if self.mkv_buffer:
                self.mkv_buffer.stop()
            if self.ass_remux:
                self.ass_remux.stop()
            if self.local_hdr:
                self.local_hdr.stop()
            self._remove_session_dir()
            raise
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="relay",
                                       daemon=True)
        self.started_at = time.monotonic()

    def _stop_live_mkv(self) -> None:
        with self._live_mkv_lock:
            old = self._live_mkv
            self._live_mkv = None
            self._live_mkv_key = None
        if old is not None:
            old.stop()

    def get_live_mkv(self, start_secs: Optional[float] = None,
                     seq: Optional[int] = None) -> Optional[LiveMkvStream]:
        if (self.mkv_buffer is not None or self.file_buffer is not None
                or self.local_hdr is not None or self.src.is_static_direct()):
            return None
        eff_start = round(
            max(0.0, float(self.src.start_position_secs if start_secs is None else start_secs)),
            3,
        )
        eff_seq = self._live_mkv_seq if seq is None else int(seq)
        key = (eff_start, eff_seq)
        old: Optional[LiveMkvStream] = None
        with self._live_mkv_lock:
            if (self._live_mkv is not None and self._live_mkv_key == key
                    and not self._live_mkv.stop_event.is_set()):
                return self._live_mkv
            old = self._live_mkv
            stream = LiveMkvStream(
                self.src, self.log,
                ass_remux=self.ass_remux,
                start_position_secs=eff_start,
            )
            self._live_mkv = stream
            self._live_mkv_key = key
        if old is not None:
            old.stop()
        return stream

    def _remove_session_dir(self) -> None:
        d = self.session_dir
        self.session_dir = None
        if d is not None:
            shutil.rmtree(d, ignore_errors=True)

    @property
    def video_summary(self) -> str:
        enc = self.local_hdr.encoder if self.local_hdr else None
        return effective_video_description(self.src.s, self.src.video, encoder=enc)

    @property
    def base(self) -> str:
        return f"http://{self.lan_ip or 'YOUR-MAC-IP'}:{self.src.s.port}"

    @property
    def local_base(self) -> str:
        return f"http://{self.lan_ip or '127.0.0.1'}:{self.src.s.port}"

    @property
    def player_url(self) -> str:
        return f"{self.base}/player"

    @property
    def local_player_url(self) -> str:
        return f"{self.local_base}/player"

    def cast_base_for(self, device: CastDevice) -> str:
        return self.local_base if device.is_loopback() else self.base

    def cast_stream_url(self, device: CastDevice) -> str:
        url = f"{self.cast_base_for(device)}{self.src.prefix}master.m3u8"
        if self.cast_subtitle_info(device)[0] is not None:
            return f"{url}?sub=sidecar"
        return url

    def cast_subtitle_info(self, device: CastDevice) -> tuple[Optional[str], Optional[str], Optional[str]]:
        if not self.src.has_hls_text_subtitle():
            return (None, None, None)
        sub = self.src.selected_subtitle_track()
        vtt_url = f"{self.cast_base_for(device)}{self.src.prefix}subtitles.vtt"
        if sub is not None:
            return (vtt_url, sub.track_name, sub.language or "en")
        return (vtt_url, f"Subtitle #{self.src.s.subtitle_index}", "en")

    def start_cast(self, device: CastDevice,
                   start_position_secs: Optional[float] = None) -> None:
        self.stop_cast()
        self.cast_device = device
        if self.hls_buffer is not None:
            self.hls_buffer.start()
        sub_url, sub_label, sub_lang = self.cast_subtitle_info(device)
        start_pos = (self.start_position_secs if start_position_secs is None
                     else max(0.0, float(start_position_secs)))
        session = CastSession(device, self.log)
        self.cast_session = session
        session.start_playback(
            stream_url=self.cast_stream_url(device),
            title=self.src.title or "Jellyfin Relay",
            use_fmp4=self.src.uses_fmp4_hls(),
            subtitle_vtt_url=sub_url,
            subtitle_label=sub_label,
            subtitle_lang=sub_lang,
            hls_buffer=self.hls_buffer,
            prebuffer_secs=self.src.s.cast_prebuffer_secs,
            start_position_secs=start_pos,
        )

    def stop_cast(self) -> None:
        session = self.cast_session
        self.cast_session = None
        if session is not None:
            session.stop_and_close()

    def cast_snapshot(self) -> Optional[CastSnapshot]:
        session = self.cast_session
        return session.snapshot() if session is not None else None

    def airplay_base_for(self, device: AirPlayDevice) -> str:
        return self.local_base if device.is_loopback() else self.base

    def airplay_stream_url(self, device: AirPlayDevice) -> str:
        return f"{self.airplay_base_for(device)}{self.src.prefix}master.m3u8"

    def start_airplay(self, device: AirPlayDevice, credential: str = "",
                      credentials_by_key: Optional[Mapping[str, str]] = None,
                      start_position_secs: Optional[float] = None) -> None:
        self.stop_airplay()
        self.airplay_device = device
        self.airplay_credential = credential
        if credentials_by_key is not None:
            self.airplay_credentials = dict(credentials_by_key)
        if self.hls_buffer is not None:
            self.hls_buffer.start()
        start_pos = (self.start_position_secs if start_position_secs is None
                     else max(0.0, float(start_position_secs)))
        session = AirPlaySession(
            device,
            self.log,
            credential=credential,
            credentials_by_key=self.airplay_credentials,
        )
        self.airplay_session = session
        session.start_playback(
            stream_url=self.airplay_stream_url(device),
            title=self.src.title or "Jellyfin Relay",
            hls_buffer=self.hls_buffer,
            prebuffer_secs=self.src.s.cast_prebuffer_secs,
            start_position_secs=start_pos,
            duration_secs=self.src.info.runtime_seconds if self.src.info else None,
        )

    def stop_airplay(self) -> None:
        session = self.airplay_session
        self.airplay_session = None
        if session is not None:
            session.stop_and_close()

    def airplay_snapshot(self) -> Optional[AirPlaySnapshot]:
        session = self.airplay_session
        return session.snapshot() if session is not None else None

    def _vlc_uses_hls(self) -> bool:
        return (self.mkv_buffer is None
                and self.ass_remux is None
                and self.file_buffer is None
                and (self.local_hdr is not None and self.src.s.buffer_mode == "disk"))

    def vlc_subtitle_config(self) -> tuple[Optional[int], Optional[str], bool]:
        """Return (sub_track_index, sub_file_url, use_sidecar_hls) for Direct VLC."""
        if self.src.s.subtitle_index is None:
            return (-1, None, False)
        if self.src.subtitle_burned_in():
            return (None, None, False)
        if self.ass_remux is not None:
            return (0, None, False)
        sub = self.src.selected_subtitle_track()
        server_seeked = (self.src.s.buffer_mode != "disk" and not self.src.is_static_direct())
        is_styled = (sub is not None and _is_styled_subtitle_codec(sub.codec))
        sidecar_fmt = "ass" if (is_styled and not server_seeked) else "vtt"
        if self._vlc_uses_hls():
            if sub is None or sub.is_text:
                fmt = "ass" if is_styled else "vtt"
                return (None, self.src.external_subtitle_url(self.src.s.subtitle_index, fmt), True)
            return (-1, None, False)
        if sub is not None and sub.is_external:
            if sub.is_text:
                return (None, self.src.external_subtitle_url(sub.index, sidecar_fmt), False)
            return (-1, None, False)
        if self.src.is_static_direct():
            embedded = ([t for t in self.src.info.subtitles if not t.is_external]
                        if self.src.info else [])
            ordinal = next((i for i, t in enumerate(embedded)
                            if t.index == self.src.s.subtitle_index), 0)
            return (ordinal, None, False)
        return (0, None, False)

    def vlc_stream_url(self, start_position_secs: float = 0.0) -> str:
        loop = f"http://127.0.0.1:{self.src.s.port}"
        if self.mkv_buffer is not None:
            url = f"{loop}/media/{safe_media_filename(self.src.title, '.mkv')}"
            return f"{url}?v={self._mkv_seq}" if self._mkv_seq > 0 else url
        if self.file_buffer is not None:
            return f"{loop}/media/{safe_media_filename(self.src.title, '.mkv')}"
        if self._vlc_uses_hls():
            base = f"{loop}{self.src.prefix}master.m3u8"
            return f"{base}?sub=sidecar" if self.vlc_subtitle_config()[2] else base
        url = f"{loop}/media/{safe_media_filename(self.src.title, '.mkv')}"
        if not self.src.is_static_direct():
            params: list[str] = []
            if start_position_secs >= 1.0:
                params.append(f"ss={start_position_secs:.3f}")
            if self._live_mkv_seq > 0:
                params.append(f"v={self._live_mkv_seq}")
            if params:
                return f"{url}?{'&'.join(params)}"
        return url

    def start_vlc(self, start_position_secs: Optional[float] = None,
                  http_port: Optional[int] = None, http_password: Optional[str] = None,
                  window_controller: Any = None, force_fullscreen: bool = False) -> None:
        self.stop_vlc()
        start_pos = (self.start_position_secs if start_position_secs is None
                     else max(0.0, float(start_position_secs)))
        # Incomplete DiskMkvBuffer, live MKV remux, and live transcoded MKV seek server-side.
        mkv_complete = (self.mkv_buffer is not None and self.mkv_buffer.complete)
        server_seeked = (
            (self.mkv_buffer is not None and not mkv_complete)
            or (self.ass_remux is not None and self.mkv_buffer is None)
            or (self.src.s.buffer_mode != "disk" and not self.src.is_static_direct())
        )
        if server_seeked:
            self.src.start_position_secs = start_pos
        vlc_start = 0.0 if server_seeked else start_pos
        vlc_offset = start_pos if server_seeked else 0.0
        sub_track, sub_vtt_url, _ = self.vlc_subtitle_config()
        sub = self.src.selected_subtitle_track()
        if sub is not None and not sub.is_text and self._vlc_uses_hls() and not self.src.subtitle_burned_in():
            self.log(f"INFO bitmap subtitle #{sub.index} ({sub.codec or 'image'}) "
                     "can't be sent over HLS; skipped (use Direct or Live buffer for MKV)")
        is_vtt_sidecar = bool(
            sub_vtt_url and urllib.parse.urlsplit(sub_vtt_url).path.lower().endswith(".vtt")
        )
        session = VlcSession(
            self.log,
            vlc_binary=self._vlc_binary,
            http_port=http_port,
            http_password=http_password,
            kiosk_fullscreen=(force_fullscreen or self.src.s.vlc_fullscreen),
            window_controller=window_controller,
        )
        self.vlc_session = session
        session.start_playback(
            stream_url=self.vlc_stream_url(start_position_secs=start_pos),
            title=self.src.title or "Jellyfin Relay",
            start_position_secs=vlc_start,
            time_offset_secs=vlc_offset,
            duration_secs=self.src.info.runtime_seconds if self.src.info else None,
            subtitle_track_index=sub_track,
            subtitle_vtt_url=sub_vtt_url,
            subtitle_headers=self.src.headers() if sub_vtt_url else None,
            subtitle_offset_secs=(vlc_offset if is_vtt_sidecar else 0.0),
            subtitle_name=(sub.track_name if sub else None),
            subtitle_lang=(sub.language if sub else None),
        )

    def seek_vlc_relative(self, delta_secs: float) -> None:
        if self.mkv_buffer is not None:
            snap = self.vlc_snapshot()
            cur = (snap.current_time if (snap and snap.current_time is not None)
                   else self.start_position_secs)
            dur = self.src.info.runtime_seconds if (self.src.info and self.src.info.runtime_seconds) else None
            target = max(0.0, float(cur or 0.0) + float(delta_secs))
            if dur and dur > 1.0:
                target = min(target, dur - 1.0)
            if self.mkv_buffer.complete:
                self.start_vlc(start_position_secs=target)
                return
            old_buf = self.mkv_buffer
            self._mkv_seq += 1
            self.src.start_position_secs = target
            self.start_position_secs = target
            base_dir = self.session_dir or old_buf.cache_dir.parent
            new_buf = DiskMkvBuffer(
                self.src, base_dir / f"mkv_{self._mkv_seq}", self.log,
                ass_remux=self.ass_remux,
                start_position_secs=target,
            )
            self.mkv_buffer = new_buf
            old_buf.stop()
            new_buf.start()
            self.start_vlc(start_position_secs=target)
            return
        if self.ass_remux is not None or (
            self.file_buffer is None and not self.src.is_static_direct() and not self._vlc_uses_hls()
        ):
            snap = self.vlc_snapshot()
            cur = (snap.current_time if (snap and snap.current_time is not None)
                   else self.start_position_secs)
            dur = self.src.info.runtime_seconds if (self.src.info and self.src.info.runtime_seconds) else None
            target = max(0.0, float(cur or 0.0) + float(delta_secs))
            if dur and dur > 1.0:
                target = min(target, dur - 1.0)
            self._stop_live_mkv()
            self._live_mkv_seq += 1
            self.start_vlc(start_position_secs=target)
            return
        if self.vlc_session is not None:
            self.vlc_session.seek_relative(delta_secs)

    def resume_vlc_fullscreen(self, window_controller: Any = None) -> None:
        session = self.vlc_session
        snap = session.snapshot() if session is not None else None
        if session is not None and session.is_alive() and (snap is None or snap.state not in ("Stopped", "Error")):
            session.resume_fullscreen()
            return
        pos_v, _ = self.estimated_playback_position()
        dur = self.src.info.runtime_seconds if (self.src.info and self.src.info.runtime_seconds) else None
        resume_at = max(0.0, pos_v or 0.0)
        if dur and dur > 10.0 and resume_at >= dur - 3.0:
            resume_at = 0.0
        self.start_vlc(
            start_position_secs=resume_at,
            window_controller=window_controller,
            force_fullscreen=True,
        )

    def stop_vlc(self) -> None:
        session = self.vlc_session
        self.vlc_session = None
        if session is not None:
            session.stop_and_close()

    def vlc_snapshot(self) -> Optional[VlcSnapshot]:
        session = self.vlc_session
        return session.snapshot() if session is not None else None

    def endpoints(self):
        b = self.base
        mkv_note = "(MKV · buffered)" if (self.mkv_buffer is not None or self.file_buffer is not None) else "(MKV · live)"
        vlc_val = f"{b}   {mkv_note}"
        if self.mode == "vlc" or self.vlc_session is not None:
            return [("VLC (direct)", self.vlc_stream_url()),
                    ("TV web browser", b),
                    ("LAN / VLC URL", vlc_val)]
        if self.mode == "cast" or self.cast_session is not None:
            dev_label = self.cast_device.display_label() if self.cast_device else "No device selected"
            return [("Google Cast", dev_label),
                    ("HLS (cast URL)", f"{b}{self.src.prefix}master.m3u8"),
                    ("VLC / browser", vlc_val)]
        if self.airplay_device is not None or self.airplay_session is not None:
            dev_label = self.airplay_device.display_label() if self.airplay_device else "AirPlay"
            return [("AirPlay", dev_label),
                    ("HLS (AirPlay)", f"{b}{self.src.prefix}master.m3u8"),
                    ("VLC / browser", vlc_val)]
        if self.mode == "airplay":
            return [("Safari / AirPlay", f"{b}/player"), ("TV web browser", b),
                    ("VLC / player app", vlc_val)]
        return [("TV web browser", b), ("VLC / player app", vlc_val),
                ("HLS (browser)", f"{b}/stream.m3u8")]

    def buffer_snapshot(self) -> Optional[BufferSnapshot]:
        if self.src.s.buffer_mode != "disk":
            return None
        if self.local_hdr is not None:
            return self.local_hdr.snapshot()
        if self.file_buffer is not None and self.file_buffer.started:
            return self.file_buffer.snapshot()
        if self.mkv_buffer is not None and self.mkv_buffer.started:
            return self.mkv_buffer.snapshot()
        if self.hls_buffer is not None and self.hls_buffer.started:
            return self.hls_buffer.snapshot()
        return BufferSnapshot(
            kind="idle", state="Waiting for first client", progress=0.0,
            buffered_secs=None, total_secs=None, buffered_bytes=0, total_bytes=None,
            ahead_secs=None, ahead_bytes=None, disk_bytes=0, download_bps=0,
            hits=0, misses=0,
        )

    def estimated_playback_position(self) -> tuple[Optional[float], str]:
        cast_snap = self.cast_snapshot()
        if cast_snap is not None and cast_snap.current_time is not None:
            return cast_snap.current_time, "cast"
        ap_snap = self.airplay_snapshot()
        if ap_snap is not None and ap_snap.current_time is not None:
            return ap_snap.current_time, "airplay"
        vlc_snap = self.vlc_snapshot()
        if vlc_snap is not None and vlc_snap.current_time is not None:
            return vlc_snap.current_time, "vlc"
        bpos = self.player_ctrl.browser_position()
        if bpos is not None:
            return bpos, "browser"
        if self.mkv_buffer is not None:
            mkv_pos = self.mkv_buffer.playback_position_secs()
            if mkv_pos is not None:
                return mkv_pos, "mkv"
        if self.hls_buffer is not None:
            hls_pos = self.hls_buffer.playback_position_secs()
            if hls_pos is not None:
                return hls_pos, "hls"
        if self.file_buffer is not None:
            file_pos = self.file_buffer.playback_position_secs()
            if file_pos is not None:
                return file_pos, "file"
        if self.start_position_secs > 0:
            return self.start_position_secs, "start"
        return None, ""

    def start(self, open_browser: bool = True, open_vlc: bool = True) -> None:
        self.started_at = time.monotonic()
        self.stats.reset_clock()
        self._caffeinate = start_caffeinate()
        self.thread.start()
        if self.ass_remux is not None:
            self.ass_remux.prefetch()
        if self.mkv_buffer is not None and self._eager_mkv:
            self.mkv_buffer.start()
        if self.hls_buffer is not None and self._eager_hls:
            self.hls_buffer.start()
        if self.src.s.buffer_mode == "disk" and self.local_hdr is not None:
            try:
                self.local_hdr.ensure_hls_started()
            except Exception as e:
                self.log(f"WARNING couldn't start Mac HDR transcoder: {e}")
        if self.mode == "vlc":
            if open_vlc:
                self.start_vlc(start_position_secs=self.start_position_secs)
        elif self.mode == "airplay":
            if self.airplay_device is not None:
                self.start_airplay(self.airplay_device, self.airplay_credential,
                                   credentials_by_key=self.airplay_credentials,
                                   start_position_secs=self.start_position_secs)
            elif open_browser:
                open_in_safari(self.player_url)
        elif self.mode == "cast" and self.cast_device is not None:
            self.start_cast(self.cast_device, start_position_secs=self.start_position_secs)
        self.progress_sync.start()

    def stop(self, skip_sync: bool = False, force_watched: bool = False) -> str:
        sync_msg = self.progress_sync.finalize(force_watched=force_watched, skip_sync=skip_sync)
        self.stop_vlc()
        self.stop_cast()
        self.stop_airplay()
        if self._caffeinate is not None:
            proc = self._caffeinate
            self._caffeinate = None
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=2)
        if self.thread.is_alive():
            self.httpd.shutdown()
        self.httpd.server_close()
        self._stop_live_mkv()
        if self.mkv_buffer is not None:
            self.mkv_buffer.stop()
        if self.hls_buffer is not None:
            self.hls_buffer.stop()
        if self.file_buffer is not None:
            self.file_buffer.stop()
        if self.ass_remux is not None:
            self.ass_remux.stop()
        if self.local_hdr is not None:
            self.local_hdr.stop()
        self.src.stop_transcodes()
        if self.session_dir is not None:
            self._remove_session_dir()
            self.log("Session cache deleted")
        return sync_msg


# ==========================================================================
# Install / uninstall
# ==========================================================================
def is_installed() -> bool:
    return APP_FILE.exists() or LAUNCHER.exists() or LAUNCHER.is_symlink()


def install() -> None:
    source = Path(__file__).resolve()
    updating = APP_FILE.exists()
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if source != APP_FILE.resolve():
        shutil.copy2(source, APP_FILE)
    APP_FILE.chmod(0o755)
    presets_note = "kept"
    if not PRESETS_FILE.exists():
        initial = dict(DEFAULT_PRESETS)
        if LEGACY_CONFIG_FILE.exists():
            cfg, _ = read_json(LEGACY_CONFIG_FILE, {})
            if isinstance(cfg, dict) and isinstance(cfg.get("api_key"), str):
                initial["api_key"] = cfg["api_key"].strip()
        write_json(PRESETS_FILE, initial)
        presets_note = "created"
    elif LEGACY_CONFIG_FILE.exists():
        store = PresetStore(PRESETS_FILE)
        store.save()
    README_FILE.write_text(README_TEXT, encoding="utf-8")

    BIN_DIR.mkdir(parents=True, exist_ok=True)
    if LAUNCHER.exists() or LAUNCHER.is_symlink():
        if LAUNCHER_MARKER not in _read_text(LAUNCHER):
            sys.exit(f"Error: {LAUNCHER} exists and wasn't created by {APP_NAME}; not overwriting.")
        LAUNCHER.unlink()
    LAUNCHER.write_text(f'#!/bin/sh\n{LAUNCHER_MARKER}\nexec "{sys.executable}" "{APP_FILE}" "$@"\n',
                        encoding="utf-8")
    LAUNCHER.chmod(0o755)

    print(f"{'Updated' if updating else 'Installed'} {APP_NAME} {VERSION}")
    print(f"  Program : {APP_FILE}")
    print(f"  Presets : {PRESETS_FILE}  ({presets_note}; stores server URL, API key & presets)")
    print(f"  Command : {LAUNCHER}")
    if str(BIN_DIR) not in os.environ.get("PATH", "").split(os.pathsep):
        print(f'\n{BIN_DIR} is not on your PATH. Add this line to ~/.zshrc:\n'
              f'  export PATH="$HOME/.local/bin:$PATH"')
    print(f"\nRun it with:  {APP_NAME}      (uninstall: {APP_NAME} --uninstall)")


def uninstall(keep_presets: bool) -> list:
    messages = []
    if LAUNCHER.exists() or LAUNCHER.is_symlink():
        if LAUNCHER_MARKER in _read_text(LAUNCHER):
            LAUNCHER.unlink()
            messages.append(f"Removed {LAUNCHER}")
        else:
            messages.append(f"Left {LAUNCHER} alone (not created by {APP_NAME})")
    if APP_DIR.exists():
        if keep_presets:
            for p in APP_DIR.iterdir():
                if p.name == PRESETS_FILE.name:
                    continue
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p)
                else:
                    p.unlink()
            messages.append(f"Removed the program; kept {PRESETS_FILE.name} in {APP_DIR}")
        else:
            shutil.rmtree(APP_DIR)
            messages.append(f"Removed {APP_DIR}")
    return messages


def cli_uninstall(yes: bool, keep_presets: bool) -> None:
    if not APP_DIR.exists() and not (LAUNCHER.exists() or LAUNCHER.is_symlink()):
        print(f"{APP_NAME} is not installed.")
        return
    if not yes:
        try:
            answer = input(f"Uninstall {APP_NAME}? This removes {LAUNCHER} and {APP_DIR}. [y/N] ")
            if answer.strip().lower() not in ("y", "yes"):
                print("Cancelled.")
                return
            if not keep_presets:
                answer = input("Keep your saved presets, server URL and API key? [Y/n] ")
                keep_presets = answer.strip().lower() not in ("n", "no")
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return
    for message in uninstall(keep_presets):
        print(message)
    print(f"{APP_NAME} has been uninstalled.")


# ==========================================================================
# TUI (curses)
# ==========================================================================
MIN_W, MIN_H = 64, 22
LABEL_W = 18
CHOICE_KEYS = {"mode", "vlcfs", "castbuf", "codec", "resolution", "vbitrate", "drange",
               "acodec", "achannels", "abitrate", "buffer", "bahead", "dlcap", "lidawake",
               "sync", "audio", "subs", "submode"}
STATIC_KEYS = {"header", "title"}


def put(win, y, x, text, attr=0):
    h, w = win.getmaxyx()
    if y < 0 or y >= h or x < 0 or x >= w:
        return
    try:
        win.addstr(y, x, text[: w - x], attr)
    except curses.error:
        pass


def ell(text: str, width: int) -> str:
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: width - 1] + "…"


def cycle_value(options, current, step):
    if current in options:
        return options[(options.index(current) + step) % len(options)]
    if isinstance(current, (int, float)) and all(isinstance(o, (int, float)) for o in options):
        if step > 0:
            return next((o for o in options if o > current), options[0])
        return next((o for o in reversed(options) if o < current), options[-1])
    return options[0]


def make_sparkline(history: list[int], width: int) -> str:
    pts = history[-width:] if width > 0 else []
    if not pts:
        return ""
    top = max(max(pts), 1_000_000)
    out = []
    for bps in pts:
        if bps <= 0:
            out.append(SPARK_CHARS[0])
        else:
            idx = 1 + min(len(SPARK_CHARS) - 2, int((bps / top) * (len(SPARK_CHARS) - 1)))
            out.append(SPARK_CHARS[idx])
    return "".join(out)


def shortcut_sections(context: str = "home",
                      has_lid: Optional[bool] = None) -> list[tuple[str, list[tuple[str, str]]]]:
    """Return grouped (section_title, [(keys, description), ...]) for the '?' shortcuts pop-up."""
    lid = is_macbook_with_lid() if has_lid is None else bool(has_lid)
    if context == "streaming":
        live_rows = [
            ("e", "Edit stream settings & tracks (resumes at current position)"),
            ("a / t", "Quick-switch audio track / subtitles"),
            ("j", "Jellyfin sync (mark watched, save timestamp, toggle auto-sync)"),
        ]
        if lid:
            live_rows.append(("w", "Toggle MacBook lid-closed awake"))
        return [
            ("Playback Controls (Cast / AirPlay / Direct VLC)", [
                ("Enter / f", "Resume & focus VLC in fullscreen (Direct VLC)"),
                ("Space / p", "Play / Pause"),
                ("← / →", "Seek backward / forward 15s"),
                ("+ / -", "Volume up / down (10%)"),
                ("m", "Mute / Unmute (Google Cast)"),
            ]),
            ("Live Stream & Sync", live_rows),
            ("Episodes & Playlists", [
                ("n / N", "Next / previous episode or playlist item"),
                ("l", "Browse season / series episodes or playlist"),
            ]),
            ("Players & Targets", [
                ("c", "Copy local stream URL to clipboard"),
                ("v", "Open in VLC (or reopen in Direct VLC mode)"),
                ("o", "Open web player in Safari"),
                ("g / r", "Switch or disconnect Google Cast / AirPlay target"),
            ]),
            ("Session", [
                ("?", "Show this keyboard shortcuts pop-up"),
                ("q / s", "Stop streaming and return to Home"),
            ]),
        ]
    setting_rows = [
        ("a / t", "Pick audio track / subtitles"),
        ("d", "Toggle Dynamic Range (SDR / HDR)"),
        ("b", "Toggle Buffer mode (Disk buffer / Live proxy)"),
    ]
    if lid:
        setting_rows.append(("w", "Toggle MacBook lid-closed awake"))
    setting_rows.extend([
        ("p", "Open Presets menu"),
        ("k", "Set Jellyfin API key"),
        ("L", "View saved past stream logs"),
    ])
    return [
        ("Navigation", [
            ("↑ / ↓ / j / Tab", "Move between rows"),
            ("← / → / h / l", "Cycle value on the selected row"),
            ("Enter / Space", "Open picker or edit field"),
        ]),
        ("Source & Queue", [
            ("u", "Stream menu (search Jellyfin, paste URL, queue)"),
            ("/", "Search Jellyfin library directly"),
            ("n / N", "Next / previous episode or playlist item"),
            ("m", "Cycle streaming mode (URL / VLC / AirPlay / Cast)"),
            ("g / r", "Select Google Cast / AirPlay target"),
        ]),
        ("Settings & Tracks", setting_rows),
        ("Actions", [
            ("s", "Start streaming"),
            ("?", "Show this keyboard shortcuts pop-up"),
            ("q", "Quit"),
        ]),
    ]


class TUI:
    def __init__(self, scr, settings: StreamSettings, mode: str, store: PresetStore,
                 cli_api_key: Optional[str] = None, cli_server_url: Optional[str] = None,
                 cast_device: Optional[CastDevice] = None,
                 airplay_device: Optional[AirPlayDevice] = None,
                 cli_user: Optional[str] = None,
                 resolution_explicit: bool = False):
        self.scr = scr
        self.settings = settings
        self.mode = mode
        self.store = store
        self.cli_api_key = (cli_api_key or "").strip()
        self.cli_server_url = (cli_server_url or "").strip()
        self.cli_user = (cli_user or "").strip()
        self.cast_device: Optional[CastDevice] = cast_device
        self.airplay_device: Optional[AirPlayDevice] = airplay_device
        self.url = ""
        self.url_api_key = ""
        self.stream_origin = ""           # "" | "url" | "search"
        self.search_summary = ""
        self.last_search_query = ""
        self.episode_context: Optional[dict] = None
        self.parsed = None
        self.info: Optional[ItemInfo] = None
        self._active_lid_guard: Optional[LidSleepGuard] = None
        self._pending_cli_resolution: bool = bool(resolution_explicit)
        self._resolution_customized: bool = bool(resolution_explicit)
        self.sel = 1                      # the "Mode" row
        self.top = 0
        if self.effective_api_key():
            self.status, self.status_kind = (
                "Select Stream (press Enter, /, or u) to search Jellyfin or paste a URL.", "info"
            )
        else:
            self.status, self.status_kind = (
                "Set your Jellyfin API key (press k), then choose Stream (press / or u) to search.", "warn"
            )
        if store.warnings:
            self.flash("presets.json: " + "; ".join(store.warnings), "warn")
        self._setup()

    # ---------------------------------------------------------------- setup
    def _setup(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self._attrs = {"title": curses.A_BOLD, "sel": curses.A_REVERSE, "dim": curses.A_DIM,
                       "ok": curses.A_BOLD, "warn": curses.A_BOLD, "err": curses.A_BOLD,
                       "info": curses.A_NORMAL, "accent": curses.A_BOLD,
                       "bar": curses.A_REVERSE, "field": curses.A_UNDERLINE}
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK
            spec = {"title": (curses.COLOR_CYAN, bg, curses.A_BOLD),
                    "sel": (curses.COLOR_BLACK, curses.COLOR_CYAN, 0),
                    "ok": (curses.COLOR_GREEN, bg, curses.A_BOLD),
                    "warn": (curses.COLOR_YELLOW, bg, curses.A_BOLD),
                    "err": (curses.COLOR_RED, bg, curses.A_BOLD),
                    "accent": (curses.COLOR_MAGENTA, bg, curses.A_BOLD),
                    "bar": (curses.COLOR_BLACK, curses.COLOR_CYAN, curses.A_BOLD),
                    "field": (curses.COLOR_WHITE, curses.COLOR_BLUE, 0)}
            for i, (name, (fg, bgc, extra)) in enumerate(spec.items(), 1):
                try:
                    curses.init_pair(i, fg, bgc)
                    self._attrs[name] = curses.color_pair(i) | extra
                except curses.error:
                    pass

    def a(self, name) -> int:
        return self._attrs.get(name, 0) if name else 0

    def flash(self, message: str, kind: str = "info") -> None:
        self.status, self.status_kind = message, kind

    def effective_api_key(self) -> str:
        return self.cli_api_key or self.store.api_key or self.url_api_key

    def effective_server_url(self) -> str:
        if self.cli_server_url:
            return self.cli_server_url
        if self.store.server_url:
            return self.store.server_url
        if self.parsed:
            return self.parsed[0]
        return ""

    def effective_user_spec(self) -> tuple[str, str]:
        if self.cli_user:
            return self.cli_user, self.cli_user
        if self.store.user_id:
            return self.store.user_id, (self.store.user_name or self.store.user_id)
        return "", ""

    # ---------------------------------------------------------------- labels
    def stream_label(self) -> str:
        if self.stream_origin == "search" and self.parsed:
            shown = (self.info.name if self.info else self.search_summary) or self.parsed[1]
            return f"Search: {shown}  ({self.parsed[0]})"
        if self.url:
            return self.url
        return "‹ press Enter (or / · u) to search Jellyfin or paste a URL ›"

    def cast_device_label(self) -> str:
        if self.cast_device:
            return self.cast_device.display_label()
        return "‹ press Enter (or g) to scan for Cast devices or enter IP ›"

    def airplay_device_label(self) -> str:
        if self.airplay_device:
            return self.airplay_device.display_label()
        return "Safari (macOS AirPlay picker — press Enter or r for direct TV)"

    def _mode_constraints(self) -> dict:
        return mode_constraints(self.mode, self.cast_device if self.mode == "cast" else None)

    def _apply_mode_constraints(self, announce: bool = True) -> None:
        notes = sanitize_settings_for_mode(
            self.settings, self.mode, self.cast_device if self.mode == "cast" else None
        )
        if notes and announce:
            self.flash("; ".join(notes), "warn")

    def server_label(self) -> str:
        if self.cli_server_url:
            return f"{self.cli_server_url}  ·  from --server"
        if self.store.server_url:
            return f"{self.store.server_url}  ·  {self.store.path.name}"
        if self.parsed:
            return f"{self.parsed[0]}  ·  from Stream URL"
        return "not set — prompted on first search (or press Enter)"

    def api_key_label(self) -> str:
        if self.cli_api_key:
            return f"{mask_api_key(self.cli_api_key)}  ·  from --api-key"
        if self.store.api_key:
            return f"{mask_api_key(self.store.api_key)}  ·  {self.store.path}"
        if self.url_api_key:
            return f"{mask_api_key(self.url_api_key)}  ·  from URL (press Enter to save)"
        return "not set — press Enter or k to configure"

    def user_label(self) -> str:
        if self.cli_user:
            return f"{self.cli_user}  ·  from --user"
        if self.store.user_id:
            shown = self.store.user_name or self.store.user_id
            return f"{shown}  ·  {self.store.path.name}"
        return "Auto (first active admin — press Enter to choose)"

    def sync_label(self) -> str:
        if self.settings.sync_progress:
            return "On  (auto-save timestamps & mark watched)"
        return "Off  (do not report playback status)"

    def title_label(self) -> str:
        if not self.info:
            return "—"
        tags = []
        if self.info.video:
            tags.append(self.info.video.describe())
        if self.info.resume_seconds >= 5.0:
            tags.append(f"Resume {fmt_duration(self.info.resume_seconds)}")
        elif self.info.played:
            tags.append("Watched")
        return f"{self.info.name}  [{' · '.join(tags)}]" if tags else self.info.name

    def dynamic_range_label(self) -> str:
        s = self.settings
        v = self.info.video if self.info else None
        if not ALLOW_LOCAL_HDR_TRANSCODE and s.video_codec != "direct":
            if not v:
                return "SDR  (HDR requires Video codec: Direct)"
            if v.is_hdr:
                return f"SDR  ({v.range_label} → SDR via Jellyfin tonemap · HDR requires Direct)"
            return "SDR  (source is SDR · HDR requires Direct)"
        if not v:
            return DYNAMIC_RANGES[s.dynamic_range]
        plan = resolve_dynamic_range_plan(s, v)
        if plan == "hdr_local_transcode":
            return f"HDR  (source is {v.range_label} · Mac 10-bit HEVC HDR)"
        if plan == "hdr_direct":
            if v.is_dovi_only and s.video_codec != "direct":
                return f"HDR  (source is {v.range_label} · Direct HDR copy)"
            return f"HDR  (source is {v.range_label} · Direct HDR)"
        if plan == "hdr_to_sdr_tonemap":
            if s.video_codec == "direct":
                return f"SDR  ({v.range_label} → SDR via Jellyfin tonemap · press d for Direct HDR)"
            return f"SDR  ({v.range_label} → SDR via Jellyfin tonemap)"
        if s.dynamic_range == "hdr":
            return "HDR  (source is SDR · streams in SDR)"
        return "SDR  (source is SDR · stream as is)"

    def audio_label(self) -> str:
        idx = self.settings.audio_index
        if not self.info:
            return f"Track #{idx}" if idx is not None else "Server default"
        track = next((t for t in self.info.audio if t.index == idx), None)
        if not track:
            return "Server default"
        return f"#{track.index} {track.label}" + (" ★" if track.index == self.info.default_audio else "")

    def sub_label(self) -> str:
        idx = self.settings.subtitle_index
        if idx is None:
            return "Off" + (" (none in this file)" if self.info and not self.info.subtitles else "")
        track = next((t for t in self.info.subtitles if t.index == idx), None) if self.info else None
        if not track:
            return f"Track #{idx}"
        return f"#{track.index} {track.label}" + (" ★" if track.index == self.info.default_subtitle else "")

    def audio_channels_label(self) -> str:
        s = self.settings
        if s.audio_codec == "direct":
            return "Original (Audio is Direct)"
        label = AUDIO_CHANNELS[s.audio_channels]
        _, note = resolve_audio_channels(s.audio_codec, s.audio_channels)
        return f"{label}  ({note})" if note else label

    def lid_awake_label(self) -> str:
        if self.settings.allow_lid_close:
            return "On  (MacBook stays awake with lid shut; sudo · auto-restores)"
        return "Off  (normal sleep when lid closes)"

    def logs_label(self) -> str:
        n = len(list_stream_logs())
        return f"{n} saved  ·  {LOGS_DIR}"

    def vlc_fullscreen_label(self) -> str:
        if self.settings.vlc_fullscreen:
            return "On  (open fullscreen; Esc pauses & hides VLC back to terminal)"
        return "Off  (open VLC in a normal window)"

    def _is_locked_by_direct(self, key: str) -> bool:
        if key in ("resolution", "vbitrate") and self.settings.video_codec == "direct":
            return True
        if key == "drange" and (
            (not ALLOW_LOCAL_HDR_TRANSCODE and self.settings.video_codec != "direct")
            or not self._mode_constraints()["allow_hdr"]
        ):
            return True
        if key in ("achannels", "abitrate") and self.settings.audio_codec == "direct":
            return True
        if key in ("bahead", "dlcap", "castbuf") and self.settings.buffer_mode != "disk":
            return True
        return False

    def rows(self):
        s = self.settings
        w, h = RESOLUTIONS[s.resolution]
        v_direct = s.video_codec == "direct"
        a_direct = s.audio_codec == "direct"
        b_live = s.buffer_mode != "disk"
        res_val = "Original (Video is Direct)" if v_direct else f"up to {s.resolution}  ({w}x{h})"
        vbit_val = "Original (Video is Direct)" if v_direct else fmt_mbps(s.video_bitrate)
        if a_direct:
            abit_val = "Original (Audio is Direct)"
        else:
            eff_ab = effective_audio_bitrate(s.audio_codec, s.audio_bitrate)
            if eff_ab < s.audio_bitrate:
                abit_val = f"{fmt_kbps(eff_ab)}  (capped for {AUDIO_CODEC_SHORT[s.audio_codec]})"
            else:
                abit_val = fmt_kbps(s.audio_bitrate)
        bahead_val = "— (Live proxy)" if b_live else fmt_buffer_ahead(s.buffer_ahead_mins)
        dlcap_val = "— (Live proxy)" if b_live else fmt_download_limit(s.download_limit_bps)
        castbuf_val = "— (Live proxy)" if b_live else fmt_cast_prebuffer(s.cast_prebuffer_secs)
        source_rows = [
            ("header", "Source", ""),
            ("mode", "Mode", MODES[self.mode]),
        ]
        if self.mode == "cast":
            source_rows.append(("castdev", "Cast device", self.cast_device_label()))
            source_rows.append(("castbuf", "Cast pre-buffer", castbuf_val))
        elif self.mode == "airplay":
            source_rows.append(("airplaydev", "AirPlay target", self.airplay_device_label()))
            if self.airplay_device is not None:
                source_rows.append(("castbuf", "Pre-buffer delay", castbuf_val))
        elif self.mode == "vlc":
            source_rows.append(("vlcfs", "VLC fullscreen", self.vlc_fullscreen_label()))
        source_rows.extend([
            ("stream", "Stream", self.stream_label()),
            ("title", "Title", self.title_label()),
        ])
        return source_rows + [
            ("header", "Stream settings", ""),
            ("codec", "Video codec", CODECS[s.video_codec]),
            ("resolution", "Resolution", res_val),
            ("vbitrate", "Video bitrate", vbit_val),
            ("drange", "Dynamic range", self.dynamic_range_label()),
            ("acodec", "Audio codec", AUDIO_CODECS[s.audio_codec]),
            ("achannels", "Audio channels", self.audio_channels_label()),
            ("abitrate", "Audio bitrate", abit_val),
            ("port", "Port", str(s.port)),
            ("buffer", "Buffer", BUFFER_MODES[s.buffer_mode]),
            ("bahead", "Buffer ahead", bahead_val),
            ("dlcap", "Download cap", dlcap_val),
        ] + (
            [("lidawake", "Lid-closed awake", self.lid_awake_label())]
            if is_macbook_with_lid() else []
        ) + [
            ("sync", "Jellyfin sync", self.sync_label()),
            ("header", "Tracks", ""),
            ("audio", "Audio track", self.audio_label()),
            ("subs", "Subtitles", self.sub_label()),
            ("submode", "Subtitle mode", SUBTITLE_MODES[s.subtitle_mode]),
            ("header", "", ""),
            ("start", "▶  Start streaming", ""),
            ("header", "Settings", ""),
            ("presets", "Presets…", f"{len(self.store.presets)} saved  ·  {self.store.path}"),
            ("server", "Jellyfin server…", self.server_label()),
            ("apikey", "Jellyfin API key…", self.api_key_label()),
            ("user", "Jellyfin user…", self.user_label()),
            ("logs", "Stream logs…", self.logs_label()),
            ("uninstall", "Uninstall…",
             str(APP_DIR) if is_installed() else "not installed - run with --install"),
            ("header", "", ""),
            ("quit", "Quit", ""),
        ]

    def _row_index(self, key: str) -> int:
        return next(i for i, r in enumerate(self.rows()) if r[0] == key)

    # ---------------------------------------------------------------- drawing
    def _header(self, right: str = ""):
        h, w = self.scr.getmaxyx()
        put(self.scr, 0, 0, " " * w, self.a("bar"))
        put(self.scr, 0, 1, f"Jellyfin Relay  v{VERSION}", self.a("bar"))
        if right:
            put(self.scr, 0, max(1, w - len(right) - 2), right, self.a("bar"))
        try:
            self.scr.hline(1, 0, curses.ACS_HLINE, w)
        except curses.error:
            pass

    def draw_home(self):
        scr = self.scr
        scr.erase()
        h, w = self.scr.getmaxyx()
        if h < MIN_H or w < MIN_W:
            put(scr, 0, 0, ell(f"Enlarge the terminal to at least {MIN_W}x{MIN_H} "
                               f"(now {w}x{h}). q quits.", w))
            scr.noutrefresh()
            return
        self._header()
        rows = self.rows()
        body_top, body_h = 2, h - 5
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + body_h:
            self.top = self.sel - body_h + 1
        for i in range(body_h):
            idx = self.top + i
            if idx >= len(rows):
                break
            key, label, value = rows[idx]
            y = body_top + i
            if key == "header":
                if label:
                    put(scr, y, 1, label.upper(), self.a("title"))
                    try:
                        scr.hline(y, len(label) + 2, curses.ACS_HLINE, max(0, w - len(label) - 3))
                    except curses.error:
                        pass
                continue
            selected = idx == self.sel
            locked = self._is_locked_by_direct(key)
            if selected:
                lab_attr = val_attr = self.a("sel") | curses.A_BOLD
                put(scr, y, 0, " " * w, self.a("sel"))
            else:
                lab_attr = (self.a("accent") if key == "start"
                            else self.a("dim") if (key == "title" or locked) else curses.A_NORMAL)
                dim_val = ((key == "stream" and not self.parsed)
                           or (key == "castdev" and not self.cast_device)
                           or key in ("presets", "server", "apikey", "user", "logs", "uninstall")
                           or locked)
                val_attr = (self.a("warn") if (key == "apikey" and not self.effective_api_key())
                            else self.a("dim") if dim_val else curses.A_NORMAL)
            put(scr, y, 2, ("› " if selected else "  ") + label, lab_attr)
            if value:
                cyclable = key in CHOICE_KEYS and not locked
                shown = f"‹ {value} ›" if selected and cyclable else value
                x = 4 + LABEL_W
                put(scr, y, x, ell(shown, w - x - 2), val_attr)
        if self.top > 0:
            put(scr, body_top, w - 3, "▲", self.a("dim"))
        if self.top + body_h < len(rows):
            put(scr, body_top + body_h - 1, w - 3, "▼", self.a("dim"))
        try:
            scr.hline(h - 3, 0, curses.ACS_HLINE, w)
        except curses.error:
            pass
        put(scr, h - 2, 1, ell(self.status, w - 2), self.a(self.status_kind))
        put(scr, h - 1, 1, ell("↑↓ move   ←→ change   Enter select   s start   ? shortcuts   q quit", w - 2),
            self.a("dim"))
        scr.noutrefresh()

    def _box(self, bh, bw, title):
        h, w = self.scr.getmaxyx()
        bh, bw = max(3, min(bh, h)), max(10, min(bw, w))
        win = curses.newwin(bh, bw, max(0, (h - bh) // 2), max(0, (w - bw) // 2))
        win.keypad(True)
        win.erase()
        win.box()
        put(win, 0, 2, f" {ell(title, bw - 6)} ", self.a("title"))
        return win

    # ---------------------------------------------------------------- widgets
    def pick(self, title, options, current=0, hint="↑↓ move   Enter select   Esc cancel",
             bg_draw=None):
        if not options:
            return None
        draw_bg = bg_draw or self.draw_home
        sel, top = max(0, min(current, len(options) - 1)), 0
        while True:
            draw_bg()
            h, w = self.scr.getmaxyx()
            bw = min(w - 4, max(44, len(title) + 8, max(len(o) for o in options) + 8))
            bh = min(h - 2, len(options) + 4)
            vis = max(1, bh - 4)
            if sel < top:
                top = sel
            if sel >= top + vis:
                top = sel - vis + 1
            win = self._box(bh, bw, title)
            for i in range(vis):
                idx = top + i
                if idx >= len(options):
                    break
                attr = self.a("sel") | curses.A_BOLD if idx == sel else 0
                text = ("› " if idx == sel else "  ") + options[idx]
                put(win, 1 + i, 2, ell(text, bw - 4).ljust(bw - 4), attr)
            if top > 0:
                put(win, 1, bw - 3, "▲", self.a("dim"))
            if top + vis < len(options):
                put(win, vis, bw - 3, "▼", self.a("dim"))
            put(win, bh - 2, 2, ell(hint, bw - 4), self.a("dim"))
            win.noutrefresh()
            curses.doupdate()
            ch = win.get_wch()
            if ch in (curses.KEY_UP, "k"):
                sel = (sel - 1) % len(options)
            elif ch in (curses.KEY_DOWN, "j", "\t"):
                sel = (sel + 1) % len(options)
            elif ch == curses.KEY_PPAGE:
                sel = max(0, sel - vis)
            elif ch == curses.KEY_NPAGE:
                sel = min(len(options) - 1, sel + vis)
            elif ch == curses.KEY_HOME:
                sel = 0
            elif ch == curses.KEY_END:
                sel = len(options) - 1
            elif ch in ("\n", "\r", " ", curses.KEY_ENTER):
                return sel
            elif ch in ("\x1b", "q"):
                return None

    def prompt_text(self, title, initial="", hint="", validate=None, bg_draw=None):
        draw_bg = bg_draw or self.draw_home
        buf, error = list(initial), ""
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                draw_bg()
                h, w = self.scr.getmaxyx()
                bw = min(w - 4, 100)
                win = self._box(8, bw, title)
                fw = max(4, bw - 6)
                text = "".join(buf)
                visible = text[-(fw - 1):] if len(text) >= fw else text
                put(win, 1, 2, ell(hint, bw - 4), self.a("dim"))
                put(win, 3, 3, visible.ljust(fw), self.a("field"))
                put(win, 4, 3, ell(error, bw - 6), self.a("err"))
                put(win, 6, 2, ell("Enter OK   Esc cancel   Ctrl+U clear", bw - 4), self.a("dim"))
                try:
                    win.move(3, 3 + len(visible))
                except curses.error:
                    pass
                win.noutrefresh()
                curses.doupdate()
                ch = win.get_wch()
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    value = "".join(buf).strip()
                    error = (validate(value) if validate else None) or ""
                    if not error:
                        return value
                elif ch == "\x1b":
                    return None
                elif ch in (curses.KEY_BACKSPACE, "\x7f", "\b", curses.KEY_DC):
                    if buf:
                        buf.pop()
                    error = ""
                elif ch == "\x15":
                    buf.clear()
                    error = ""
                elif isinstance(ch, str) and ch.isprintable():
                    buf.append(ch)
                    error = ""
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def _message_box(self, title, message, footer, kind):
        h, w = self.scr.getmaxyx()
        bw = min(w - 4, 76)
        lines = []
        for para in message.split("\n"):
            lines.extend(textwrap.wrap(para, max(10, bw - 4)) or [""])
        lines = lines[: max(1, h - 6)]
        win = self._box(len(lines) + 4, bw, title)
        for i, line in enumerate(lines):
            put(win, 1 + i, 2, line, self.a(kind))
        if footer:
            put(win, len(lines) + 2, 2, ell(footer, bw - 4), self.a("dim"))
        win.noutrefresh()
        curses.doupdate()
        return win

    def alert(self, title, message, kind="err"):
        while True:
            self.draw_home()
            ch = self._message_box(title, message, "Press any key to continue", kind).get_wch()
            if ch != curses.KEY_RESIZE:
                return

    def confirm(self, title, message) -> bool:
        while True:
            self.draw_home()
            ch = self._message_box(title, message, "y = yes    n / Esc = no", None).get_wch()
            if ch in ("y", "Y"):
                return True
            if ch in ("n", "N", "\x1b", "\n", "\r", curses.KEY_ENTER):
                return False

    def busy(self, message, bg_draw=None):
        (bg_draw or self.draw_home)()
        self._message_box("Please wait", message, "", None)

    def show_shortcuts(self, context: str = "home", bg_draw=None) -> None:
        draw_bg = bg_draw or self.draw_home
        sections = shortcut_sections(context=context)
        lines: list[tuple[str, str, str]] = []
        key_w = max(len(k) for _, items in sections for k, _ in items)
        for sec_i, (heading, items) in enumerate(sections):
            if sec_i > 0:
                lines.append(("blank", "", ""))
            lines.append(("header", heading.upper(), ""))
            for keys, desc in items:
                lines.append(("item", keys, desc))
        top = 0
        title = "Keyboard shortcuts — Streaming" if context == "streaming" else "Keyboard shortcuts — Home"
        while True:
            draw_bg()
            h, w = self.scr.getmaxyx()
            max_line_w = max(
                len(title) + 6,
                max((key_w + 5 + len(desc) for kind, _, desc in lines if kind == "item"), default=44),
            )
            bw = min(w - 4, max(50, max_line_w + 4))
            bh = min(h - 2, len(lines) + 4)
            vis = max(1, bh - 4)
            max_top = max(0, len(lines) - vis)
            top = max(0, min(top, max_top))
            win = self._box(bh, bw, title)
            for i in range(vis):
                idx = top + i
                if idx >= len(lines):
                    break
                kind, col1, col2 = lines[idx]
                y = 1 + i
                if kind == "header":
                    put(win, y, 2, ell(col1, bw - 4), self.a("title"))
                elif kind == "item":
                    put(win, y, 3, col1.ljust(key_w), self.a("ok"))
                    desc_x = 3 + key_w + 2
                    put(win, y, desc_x, ell(col2, bw - desc_x - 2))
            if top > 0:
                put(win, 1, bw - 3, "▲", self.a("dim"))
            if top + vis < len(lines):
                put(win, vis, bw - 3, "▼", self.a("dim"))
            hint = ("↑↓ scroll   ? / Esc / Enter close" if max_top > 0
                    else "Press ?, Esc, q, or Enter to close")
            put(win, bh - 2, 2, ell(hint, bw - 4), self.a("dim"))
            win.noutrefresh()
            curses.doupdate()
            ch = win.get_wch()
            if ch in (curses.KEY_UP, "k"):
                top = max(0, top - 1)
            elif ch in (curses.KEY_DOWN, "j"):
                top = min(max_top, top + 1)
            elif ch == curses.KEY_PPAGE:
                top = max(0, top - vis)
            elif ch == curses.KEY_NPAGE:
                top = min(max_top, top + vis)
            elif ch == curses.KEY_HOME:
                top = 0
            elif ch == curses.KEY_END:
                top = max_top
            elif ch in ("\x1b", "?", "q", "Q", "\n", "\r", " ", curses.KEY_ENTER, curses.KEY_F1):
                return

    # ---------------------------------------------------------------- main loop
    def run(self) -> Optional[str]:
        while True:
            self.draw_home()
            curses.doupdate()
            try:
                ch = self.scr.get_wch()
            except KeyboardInterrupt:
                return None
            rows = self.rows()
            key = rows[self.sel][0]
            action = None
            if ch in (curses.KEY_UP,):
                self._move(-1, rows)
            elif ch in (curses.KEY_DOWN, "j", "\t"):
                self._move(1, rows)
            elif ch in (curses.KEY_LEFT, "h") and key in CHOICE_KEYS:
                self.cycle(key, -1)
            elif ch in (curses.KEY_RIGHT, "l") and key in CHOICE_KEYS:
                self.cycle(key, 1)
            elif ch in ("\n", "\r", " ", curses.KEY_ENTER):
                action = key
            elif ch in ("u", "U"):
                action = "stream"
            elif ch == "/":
                action = "search_direct"
            elif ch in ("?", curses.KEY_F1):
                self.show_shortcuts("home")
            elif ch in ("d", "D"):
                self.cycle("drange", 1)
            elif ch in ("b", "B"):
                self.cycle("buffer", 1)
            elif ch in ("w", "W") and is_macbook_with_lid():
                self.cycle("lidawake", 1)
            elif ch in ("a", "A"):
                action = "audio"
            elif ch in ("t", "T"):
                action = "subs"
            elif ch in ("p", "P"):
                action = "presets"
            elif ch in ("k", "K"):
                action = "apikey"
            elif ch == "L":
                action = "logs"
            elif ch in ("s", "S"):
                action = "start"
            elif ch == "n":
                self.step_episode(1)
            elif ch == "N":
                self.step_episode(-1)
            elif ch in ("m", "M"):
                self.cycle("mode", 1)
            elif ch in ("g", "G"):
                dev = self.pick_cast_device()
                if isinstance(dev, CastDevice):
                    self.cast_device = dev
                    self.mode = "cast"
                    self.flash(f"Google Cast target set to {dev.display_label()}.", "ok")
                    self._apply_mode_constraints(announce=True)
            elif ch in ("r", "R"):
                picked = self.pick_airplay_device()
                if picked == "safari":
                    self.airplay_device = None
                    self.mode = "airplay"
                    self.flash("AirPlay set to Safari picker.", "ok")
                    self._apply_mode_constraints(announce=True)
                elif isinstance(picked, AirPlayDevice):
                    self.airplay_device = picked
                    self.mode = "airplay"
                    self.flash(f"AirPlay target set to {picked.display_label()}.", "ok")
                    self._apply_mode_constraints(announce=True)
            elif ch in ("q", "Q"):
                return None
            if action:
                try:
                    result = self.activate(action)
                except KeyboardInterrupt:
                    result = None
                if result == "quit":
                    return None
                if isinstance(result, str) and result.startswith("exit:"):
                    return result[5:]

    def _move(self, step, rows):
        i = self.sel
        for _ in range(len(rows)):
            i = (i + step) % len(rows)
            if rows[i][0] not in STATIC_KEYS:
                self.sel = i
                return

    def _warn_direct_locked(self, key: str) -> bool:
        if key in ("resolution", "vbitrate") and self.settings.video_codec == "direct":
            self.flash("Video codec is Direct (no video transcode). Switch Video codec to H.264 or HEVC first.",
                       "warn")
            return True
        if key == "drange" and not self._mode_constraints()["allow_hdr"]:
            self.flash(f"{self._mode_constraints()['label']} does not support HDR.", "warn")
            return True
        if key == "drange" and not ALLOW_LOCAL_HDR_TRANSCODE and self.settings.video_codec != "direct":
            self.flash("HDR transcoding is disabled (too slow). Switch Video codec to Direct for HDR.",
                       "warn")
            return True
        if key in ("achannels", "abitrate") and self.settings.audio_codec == "direct":
            self.flash("Audio codec is Direct (no audio transcode). Switch Audio codec to AAC, "
                       "AC-3, E-AC-3, Opus or MP3 first.", "warn")
            return True
        if key in ("bahead", "dlcap", "castbuf") and self.settings.buffer_mode != "disk":
            self.flash("Buffer is Live proxy (no disk cache). Switch Buffer to Disk buffer first.",
                       "warn")
            return True
        return False

    def cycle(self, key, step):
        if self._warn_direct_locked(key):
            return
        s = self.settings
        mc = self._mode_constraints()
        if key == "mode":
            self.mode = cycle_value(list(MODES), self.mode, step)
            self._apply_mode_constraints(announce=True)
        elif key == "vlcfs":
            s.vlc_fullscreen = not s.vlc_fullscreen
        elif key == "castbuf":
            s.cast_prebuffer_secs = cycle_value(CAST_PREBUFFER_CHOICES, s.cast_prebuffer_secs, step)
        elif key == "codec":
            s.video_codec = cycle_value(mc["video_codecs"], s.video_codec, step)
            if not ALLOW_LOCAL_HDR_TRANSCODE and s.video_codec != "direct":
                s.dynamic_range = "sdr"
        elif key == "resolution":
            s.resolution = cycle_value(mc["resolutions"], s.resolution, step)
            self._resolution_customized = True
            self._pending_cli_resolution = False
        elif key == "vbitrate":
            s.video_bitrate = cycle_value([int(m * 1_000_000) for m in VIDEO_BITRATES_MBPS],
                                          s.video_bitrate, step)
        elif key == "drange":
            s.dynamic_range = cycle_value(list(DYNAMIC_RANGES), s.dynamic_range, step)
        elif key == "acodec":
            s.audio_codec = cycle_value(mc["audio_codecs"], s.audio_codec, step)
        elif key == "achannels":
            s.audio_channels = cycle_value(mc["audio_channels"], s.audio_channels, step)
        elif key == "abitrate":
            s.audio_bitrate = cycle_value([k * 1000 for k in AUDIO_BITRATES_KBPS],
                                          s.audio_bitrate, step)
        elif key == "buffer":
            s.buffer_mode = cycle_value(list(BUFFER_MODES), s.buffer_mode, step)
        elif key == "bahead":
            s.buffer_ahead_mins = cycle_value(BUFFER_AHEAD_MINS, s.buffer_ahead_mins, step)
        elif key == "dlcap":
            s.download_limit_bps = cycle_value([int(m * 1_000_000) for m in DOWNLOAD_LIMITS_MBPS],
                                               s.download_limit_bps, step)
        elif key == "lidawake":
            s.allow_lid_close = not s.allow_lid_close
        elif key == "sync":
            s.sync_progress = not s.sync_progress
        elif key == "audio":
            if self.info and self.info.audio:
                s.audio_index = cycle_value([t.index for t in self.info.audio], s.audio_index, step)
            else:
                self.flash("Select a stream first - tracks are read from the file.", "warn")
        elif key == "subs":
            if self.info:
                s.subtitle_index = cycle_value([None] + [t.index for t in self.info.subtitles],
                                               s.subtitle_index, step)
            else:
                self.flash("Select a stream first - tracks are read from the file.", "warn")
        elif key == "submode":
            s.subtitle_mode = cycle_value(list(SUBTITLE_MODES), s.subtitle_mode, step)

    def activate(self, key):
        if self._warn_direct_locked(key):
            return None
        s = self.settings
        mc = self._mode_constraints()
        if key == "mode":
            keys = list(MODES)
            i = self.pick("Streaming mode", [MODES[k] for k in keys], keys.index(self.mode))
            if i is not None:
                self.mode = keys[i]
                self._apply_mode_constraints(announce=True)
        elif key == "castdev":
            dev = self.pick_cast_device()
            if isinstance(dev, CastDevice):
                self.cast_device = dev
                self.flash(f"Google Cast target set to {dev.display_label()}.", "ok")
                self._apply_mode_constraints(announce=True)
        elif key == "airplaydev":
            picked = self.pick_airplay_device()
            if picked == "safari":
                self.airplay_device = None
                self.flash("AirPlay set to Safari picker.", "ok")
            elif isinstance(picked, AirPlayDevice):
                self.airplay_device = picked
                self.flash(f"AirPlay target set to {picked.display_label()}.", "ok")
        elif key == "castbuf":
            value = self._pick_number(
                "Cast pre-buffer delay", CAST_PREBUFFER_CHOICES, s.cast_prebuffer_secs,
                fmt_cast_prebuffer, "Custom Cast pre-buffer", str(s.cast_prebuffer_secs),
                "seconds, 0 = immediate, 1-300 (default: 20)", parse_cast_prebuffer)
            if value is not None:
                s.cast_prebuffer_secs = value
        elif key == "stream":
            self.choose_stream_source()
        elif key == "search_direct":
            self.search_media_flow()
        elif key == "codec":
            keys = mc["video_codecs"]
            codec_desc = {
                "direct": "Direct (no transcode) - keeps original video stream untouched",
                "h264": "H.264 - plays everywhere (recommended when transcoding)",
                "hevc": "HEVC (H.265) - smaller, requires modern 4K Cast / AirPlay hardware",
            }
            cur = keys.index(s.video_codec) if s.video_codec in keys else 0
            i = self.pick(f"Video codec ({mc['label']})", [codec_desc[k] for k in keys], cur)
            if i is not None:
                s.video_codec = keys[i]
                if not ALLOW_LOCAL_HDR_TRANSCODE and s.video_codec != "direct":
                    s.dynamic_range = "sdr"
        elif key == "resolution":
            keys = mc["resolutions"]
            src_res = resolution_for_video(self.info.video) if (self.info and self.info.video) else None
            opts = [f"{k:<6} up to {RESOLUTIONS[k][0]}x{RESOLUTIONS[k][1]}"
                    + ("  (source)" if k == src_res else "")
                    for k in keys]
            cur = keys.index(s.resolution) if s.resolution in keys else len(keys) - 1
            i = self.pick(f"Max resolution ({mc['label']})", opts, cur)
            if i is not None:
                s.resolution = keys[i]
                self._resolution_customized = True
                self._pending_cli_resolution = False
        elif key == "vbitrate":
            value = self._pick_number(
                "Video bitrate (max)", [int(m * 1_000_000) for m in VIDEO_BITRATES_MBPS],
                s.video_bitrate, fmt_mbps, "Custom video bitrate", f"{s.video_bitrate / 1_000_000:g}",
                "Mbps, 0.5-120 - lower it if the stream buffers or audio drifts", parse_video_bitrate)
            if value is not None:
                s.video_bitrate = value
        elif key == "drange":
            keys = list(DYNAMIC_RANGES)
            desc = {
                "sdr": "SDR - stream SDR (HDR media is tonemapped to SDR by Jellyfin)",
                "hdr": "HDR - keep original HDR via Direct stream (SDR media stays SDR)",
            }
            i = self.pick("Dynamic range", [desc[k] for k in keys], keys.index(s.dynamic_range))
            if i is not None:
                s.dynamic_range = keys[i]
        elif key == "acodec":
            keys = mc["audio_codecs"]
            ac_desc = {
                "direct": "Direct (no transcode) - keeps original audio stream untouched",
                "aac": "AAC - universal compatibility (recommended)",
                "ac3": "Dolby Digital (AC-3) - wide TV/AVR surround support (up to 5.1)",
                "eac3": "Dolby Digital Plus (E-AC-3) - modern surround & TVs (up to 5.1)",
                "opus": "Opus - high-efficiency lossy codec (URL / VLC mode)",
                "mp3": "MP3 - legacy stereo compatibility (URL / VLC mode, max 320 kbps)",
            }
            cur = keys.index(s.audio_codec) if s.audio_codec in keys else 0
            i = self.pick(f"Audio codec ({mc['label']})", [ac_desc[k] for k in keys], cur)
            if i is not None:
                s.audio_codec = keys[i]
        elif key == "achannels":
            keys = mc["audio_channels"]
            ch_desc = {
                "2.0": "2.0  Stereo (L + R)",
                "2.1": "2.1  Stereo + Subwoofer (L + R + LFE)",
                "2.2": "2.2  Stereo + Dual Subwoofer (encodes 2.1 LFE; dual-sub AVR splits)",
                "5.1": "5.1  Surround (FL + FR + C + LFE + SL + SR)",
                "5.2": "5.2  Surround + Dual Subwoofer (encodes 5.1 LFE; dual-sub AVR splits)",
                "7.1": "7.1  Surround (5.1 + Rear L/R)",
                "7.2": "7.2  Surround + Dual Subwoofer (encodes 7.1 LFE; dual-sub AVR splits)",
            }
            cur = keys.index(s.audio_channels) if s.audio_channels in keys else 0
            i = self.pick(f"Audio channels ({mc['label']})", [ch_desc[k] for k in keys], cur)
            if i is not None:
                s.audio_channels = keys[i]
        elif key == "abitrate":
            value = self._pick_number(
                "Audio bitrate", [k * 1000 for k in AUDIO_BITRATES_KBPS], s.audio_bitrate,
                fmt_kbps, "Custom audio bitrate", str(s.audio_bitrate // 1000), "kbps, 64-1536",
                parse_audio_bitrate)
            if value is not None:
                s.audio_bitrate = value
        elif key == "port":
            text = self.prompt_text("Port", str(s.port), "1024-65535 - the TV connects to this port",
                                    _validator(parse_port))
            if text is not None:
                s.port = parse_port(text)
        elif key == "buffer":
            keys = list(BUFFER_MODES)
            opts = [
                "Disk buffer - download ahead to this Mac (pause builds a buffer, instant rewind)",
                "Live proxy - request data only as the TV plays",
            ]
            i = self.pick("Buffer", opts, keys.index(s.buffer_mode))
            if i is not None:
                s.buffer_mode = keys[i]
        elif key == "bahead":
            opts = ["Full video - download the whole video"] + [f"{m} min" for m in BUFFER_AHEAD_MINS[1:]]
            cur = BUFFER_AHEAD_MINS.index(s.buffer_ahead_mins) if s.buffer_ahead_mins in BUFFER_AHEAD_MINS else 0
            i = self.pick("Buffer ahead", opts, cur)
            if i is not None:
                s.buffer_ahead_mins = BUFFER_AHEAD_MINS[i]
        elif key == "dlcap":
            cur_mbps = f"{s.download_limit_bps / 1_000_000:g}" if s.download_limit_bps > 0 else "0"
            value = self._pick_number(
                "Download cap", [int(m * 1_000_000) for m in DOWNLOAD_LIMITS_MBPS],
                s.download_limit_bps, fmt_download_limit, "Custom download cap", cur_mbps,
                "Mbps, 0 = unlimited", parse_download_limit)
            if value is not None:
                s.download_limit_bps = value
        elif key == "lidawake":
            opts = [
                "Off - allow normal MacBook sleep when lid closes",
                "On  - keep MacBook awake with lid closed while streaming (sudo; auto-restores)",
            ]
            i = self.pick("Lid-closed awake (MacBook)", opts, 1 if s.allow_lid_close else 0)
            if i is not None:
                s.allow_lid_close = (i == 1)
        elif key == "vlcfs":
            opts = [
                "On  - launch in fullscreen; exiting fullscreen pauses & hides VLC",
                "Off - open VLC in a normal window",
            ]
            i = self.pick("VLC fullscreen mode", opts, 0 if s.vlc_fullscreen else 1)
            if i is not None:
                s.vlc_fullscreen = (i == 0)
        elif key == "sync":
            opts = [
                "On  - auto-save resume timestamps & mark finished items watched on Jellyfin",
                "Off - do not report playback progress or watched state to Jellyfin",
            ]
            i = self.pick("Jellyfin watch sync", opts, 0 if s.sync_progress else 1)
            if i is not None:
                s.sync_progress = (i == 0)
        elif key == "audio":
            self.pick_audio()
        elif key == "subs":
            self.pick_subs()
        elif key == "submode":
            keys = list(SUBTITLE_MODES)
            i = self.pick("Subtitle mode", [SUBTITLE_MODES[k] for k in keys],
                          keys.index(s.subtitle_mode))
            if i is not None:
                s.subtitle_mode = keys[i]
        elif key == "start":
            self.start()
        elif key == "presets":
            self.presets_menu()
        elif key == "server":
            self.edit_server_url()
        elif key == "apikey":
            self.edit_api_key()
        elif key == "user":
            self.edit_jellyfin_user()
        elif key == "logs":
            self.view_stream_logs()
        elif key == "uninstall":
            return self.uninstall_flow()
        elif key == "quit":
            return "quit"
        return None

    def _pick_number(self, title, values, current, fmt, custom_title, custom_initial,
                     custom_hint, parser):
        opts = [fmt(v) for v in values] + ["Custom…"]
        cur = values.index(current) if current in values else len(values)
        i = self.pick(title, opts, cur)
        if i is None:
            return None
        if i < len(values):
            return values[i]
        text = self.prompt_text(custom_title, custom_initial, custom_hint, _validator(parser))
        return None if text is None else parser(text)

    def show_text_viewer(self, title: str, text: str, bg_draw=None) -> None:
        draw_bg = bg_draw or self.draw_home
        raw_lines = text.splitlines() or ["(empty)"]
        top = 0
        last_w = -1
        wrapped: list[str] = []
        while True:
            draw_bg()
            h, w = self.scr.getmaxyx()
            bw = min(w - 2, max(60, w - 4))
            bh = min(h - 2, max(12, h - 2))
            vis = max(1, bh - 4)
            wrap_w = max(20, bw - 4)
            if wrap_w != last_w:
                last_w = wrap_w
                wrapped = []
                for ln in raw_lines:
                    if not ln:
                        wrapped.append("")
                    else:
                        wrapped.extend(
                            textwrap.wrap(ln, width=wrap_w, replace_whitespace=False, drop_whitespace=False)
                            or [""]
                        )
            max_top = max(0, len(wrapped) - vis)
            top = max(0, min(top, max_top))
            win = self._box(bh, bw, title)
            for i in range(vis):
                idx = top + i
                if idx >= len(wrapped):
                    break
                ln = wrapped[idx]
                attr = (self.a("err") if "WARNING" in ln or "ERROR" in ln
                        else self.a("title") if ln.startswith(("===", "---"))
                        else 0)
                put(win, 1 + i, 2, ln[:wrap_w], attr)
            if top > 0:
                put(win, 1, bw - 3, "▲", self.a("dim"))
            if top + vis < len(wrapped):
                put(win, vis, bw - 3, "▼", self.a("dim"))
            hint = ("↑↓/PgUp/PgDn scroll   Esc / q / Enter close" if max_top > 0
                    else "Press Esc, q, or Enter to close")
            put(win, bh - 2, 2, ell(hint, bw - 4), self.a("dim"))
            win.noutrefresh()
            curses.doupdate()
            ch = win.get_wch()
            if ch in (curses.KEY_UP, "k"):
                top = max(0, top - 1)
            elif ch in (curses.KEY_DOWN, "j"):
                top = min(max_top, top + 1)
            elif ch == curses.KEY_PPAGE:
                top = max(0, top - vis)
            elif ch == curses.KEY_NPAGE:
                top = min(max_top, top + vis)
            elif ch == curses.KEY_HOME:
                top = 0
            elif ch == curses.KEY_END:
                top = max_top
            elif ch in ("\x1b", "q", "Q", "\n", "\r", curses.KEY_ENTER):
                return

    def view_stream_logs(self) -> None:
        while True:
            files = list_stream_logs()
            if not files:
                self.flash(f"No saved stream logs yet ({LOGS_DIR}).", "info")
                return
            opts = [parse_stream_log_summary(p) for p in files] + ["Clear all stream logs…"]
            i = self.pick(f"Stream logs ({len(files)}/{MAX_STREAM_LOGS})", opts, 0)
            if i is None:
                return
            if i == len(files):
                if self.confirm("Clear stream logs",
                                f"Delete all {len(files)} saved stream log(s) in {LOGS_DIR}?"):
                    removed = clear_stream_logs()
                    self.flash(f"Cleared {removed} saved stream log(s).", "ok")
                    return
                continue
            chosen = files[i]
            try:
                content = chosen.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                self.alert("Couldn't read log", str(e))
                continue
            self.show_text_viewer(chosen.name, content)

    # ---------------------------------------------------------------- Server, API key, Stream (URL & Search)
    def edit_server_url(self, require_non_empty: bool = False) -> bool:
        initial = self.store.server_url or (self.parsed[0] if self.parsed else "")

        def check_url(t: str):
            if require_non_empty and not t.strip():
                return "enter your Jellyfin server URL (e.g. https://jellyfin.example.com)"
            return _validator(parse_server_url)(t)

        text = self.prompt_text(
            "Jellyfin Server URL", initial,
            f"e.g. https://jellyfin.example.com or http://100.x.y.z:8096  (saved to {self.store.path})",
            check_url,
        )
        if text is None:
            return False
        try:
            self.store.set_server_url(text)
        except (OSError, ValueError) as e:
            self.alert("Couldn't save server URL", str(e))
            return False
        if self.store.server_url:
            self.cli_server_url = ""
            self.flash(f"Saved Jellyfin server ({self.store.server_url}) to {self.store.path}", "ok")
            return True
        self.flash(f"Cleared saved server URL in {self.store.path}", "warn")
        return False

    def edit_api_key(self) -> bool:
        initial = self.store.api_key or self.url_api_key
        text = self.prompt_text(
            "Jellyfin API key", initial,
            f"Jellyfin Dashboard → Administration → API Keys  (saved to {self.store.path})",
            _validator(parse_api_key),
        )
        if text is None:
            return False
        try:
            self.store.set_api_key(text)
        except (OSError, ValueError) as e:
            self.alert("Couldn't save API key", str(e))
            return False
        if self.store.api_key:
            self.cli_api_key = ""
            self.flash(f"Saved Jellyfin API key ({mask_api_key(self.store.api_key)}) to {self.store.path}",
                       "ok")
            if self.parsed and not self.info:
                self.load_tracks()
            return True
        self.flash(f"Cleared saved API key in {self.store.path}", "warn")
        return False

    def edit_jellyfin_user(self) -> bool:
        if not self.effective_server_url():
            if not self.edit_server_url(require_non_empty=True):
                self.flash("Set your Jellyfin server URL first to load users.", "warn")
                return False
        base_url = self.effective_server_url()
        if not self.effective_api_key():
            self.edit_api_key()
            if not self.effective_api_key():
                self.flash("A Jellyfin API key is required to list users (press k).", "warn")
                return False
        api_key = self.effective_api_key()
        self.busy(f"Loading Jellyfin users from {base_url}…")
        users = list_jellyfin_users(base_url, api_key)
        if not users:
            self.alert(
                "Couldn't load users",
                f"No Jellyfin user profiles were returned by {base_url}.\n"
                "Check your server URL, API key, and Tailscale connection.",
            )
            return False
        cur_uid, _ = self.effective_user_spec()
        opts = ["Auto (first active admin)"] + [u.display_label() for u in users]
        cur = 0
        if cur_uid:
            hit = find_jellyfin_user(users, cur_uid)
            if hit:
                cur = users.index(hit) + 1
        i = self.pick("Jellyfin user (for progress & watched sync)", opts, cur)
        if i is None:
            return False
        try:
            if i == 0:
                self.store.set_user("", "")
                self.cli_user = ""
                self.flash("Jellyfin user set to Auto.", "ok")
            else:
                chosen = users[i - 1]
                self.store.set_user(chosen.user_id, chosen.name)
                self.cli_user = ""
                self.flash(f"Saved Jellyfin user: {chosen.name} ({self.store.path.name})", "ok")
        except OSError as e:
            self.alert("Couldn't save user", str(e))
            return False
        if self.parsed and self.info:
            uid_now, _ = self.effective_user_spec()
            udata = fetch_item_user_data(self.parsed[0], self.parsed[1], api_key, user_id=uid_now)
            if udata is not None:
                self.info.resume_seconds = udata.position_seconds
                self.info.played = udata.played
        return True

    def choose_stream_source(self):
        opts = [
            "Search Jellyfin server… (search movies, shows, episodes & playlists)",
            "Paste Stream URL…       (paste a Jellyfin page URL or Copy Stream URL)",
        ]
        ctx = self.episode_context
        prev_idx = -1
        next_idx = -1
        browse_idx = -1
        if ctx and ctx.get("episodes"):
            kind_word = "item" if ctx.get("kind") == "playlist" else "episode"
            nxt = self._queue_neighbor(1)
            prv = self._queue_neighbor(-1)
            if nxt:
                next_idx = len(opts)
                opts.append(f"Next {kind_word}: {nxt[1].display_title()}")
            if prv:
                prev_idx = len(opts)
                opts.append(f"Previous {kind_word}: {prv[1].display_title()}")
            browse_idx = len(opts)
            if ctx.get("kind") == "playlist":
                opts.append(f'Browse playlist: {ctx["heading"]}…')
            else:
                opts.append(f'Browse season / series episodes ({ctx["series_title"]})…')
        i = self.pick("Stream", opts, 0)
        if i == 0:
            self.search_media_flow()
        elif i == 1:
            self.edit_url()
        elif i == next_idx:
            self.step_episode(1)
        elif i == prev_idx:
            self.step_episode(-1)
        elif i == browse_idx:
            self.reopen_episode_list()

    def edit_url(self):
        initial = self.url if self.stream_origin == "url" else ""
        text = self.prompt_text(
            "Jellyfin Stream URL", initial,
            "Paste a Jellyfin page URL or Copy Stream URL (Cmd+V)",
            lambda t: None if parse_jellyfin_url(t) else
            "No Jellyfin item ID found - paste a Jellyfin page URL or Copy Stream URL")
        if text is None:
            return
        self.url = text.strip().strip("'\"")
        self.url_api_key = extract_url_api_key(self.url)
        self.parsed = parse_jellyfin_url(self.url)
        self.stream_origin = "url"
        self.search_summary = ""
        self.episode_context = None
        if self.parsed and not self.store.server_url:
            try:
                self.store.set_server_url(self.parsed[0])
            except Exception:
                pass
        self.load_tracks()
        self.sel = self._row_index("codec")

    def search_media_flow(self):
        if not self.effective_server_url():
            if not self.edit_server_url(require_non_empty=True):
                self.flash("Set your Jellyfin server URL under Settings → Jellyfin server… to search.",
                           "warn")
                return
        base_url = self.effective_server_url()
        if not self.effective_api_key():
            self.edit_api_key()
            if not self.effective_api_key():
                self.flash("A Jellyfin API key is required to search (press k to set one).", "warn")
                return
        api_key = self.effective_api_key()

        query = self.last_search_query
        while True:
            entered = self.prompt_text(
                "Search Jellyfin", query,
                f"Search movies, TV series, episodes & playlists on {base_url}",
                lambda t: None if t.strip() else "enter a title or keyword to search",
            )
            if entered is None:
                return
            query = entered.strip()
            self.last_search_query = query
            self.busy(f'Searching {base_url} for "{query}"…')
            try:
                results = search_jellyfin(base_url, api_key, query)
            except Exception as e:
                self.alert("Search failed",
                           f"Couldn't search {base_url}:\n{e}\n\n"
                           "Check Settings → Jellyfin server…, your API key (press k), and Tailscale.")
                return
            if not results:
                if self.confirm("No results", f'No media found matching "{query}".\n\nSearch again?'):
                    continue
                return

            cur = 0
            while True:
                opts = [r.picker_label(include_type=True) for r in results] + ["↻  New search…"]
                idx = self.pick(f'Search results for "{query}" ({len(results)})', opts, cur)
                if idx is None:
                    return
                if idx == len(results):
                    break
                cur = idx
                chosen = results[idx]
                picked_from_queue = False
                if chosen.is_series:
                    episode = self._browse_series(base_url, api_key, chosen)
                    if episode is None:
                        continue
                    chosen = episode
                    picked_from_queue = True
                elif chosen.is_playlist:
                    item = self._browse_playlist(base_url, api_key, chosen.item_id, chosen.display_title())
                    if item is None:
                        continue
                    chosen = item
                    picked_from_queue = True
                if not picked_from_queue:
                    self.episode_context = None
                self.parsed = (base_url, chosen.item_id)
                self.url = f"{base_url}/Items/{chosen.item_id}/Download"
                self.url_api_key = ""
                self.stream_origin = "search"
                self.search_summary = chosen.display_title()
                self.load_tracks(preserve_queue=picked_from_queue)
                self.sel = self._row_index("codec")
                return

    def _browse_playlist(self, base_url: str, api_key: str, playlist_id: str,
                         playlist_name: str, bg_draw=None) -> Optional[SearchResult]:
        self.busy(f'Loading playlist "{playlist_name}"…', bg_draw=bg_draw)
        try:
            items = fetch_playlist_items(base_url, api_key, playlist_id)
        except Exception as e:
            self.alert("Couldn't load playlist", str(e))
            return None
        if not items:
            self.alert("Empty playlist", f'No playable items found in "{playlist_name}".', "warn")
            return None
        opts = [it.picker_label(include_type=True) for it in items] + ["←  Back"]
        idx = self.pick(f"Playlist: {playlist_name} ({len(items)})", opts, 0, bg_draw=bg_draw)
        if idx is None or idx == len(items):
            return None
        self.episode_context = {
            "kind": "playlist",
            "base_url": base_url,
            "series_id": None,
            "series_title": playlist_name,
            "heading": f"Playlist: {playlist_name}",
            "episodes": items,
            "index": idx,
        }
        return items[idx]

    def _browse_series(self, base_url: str, api_key: str, series: SearchResult) -> Optional[SearchResult]:
        self.busy(f'Loading seasons for "{series.display_title()}"…')
        try:
            seasons = fetch_series_seasons(base_url, api_key, series.item_id)
        except Exception as e:
            self.alert("Couldn't load series", str(e))
            return None

        if len(seasons) <= 1:
            season_id = seasons[0].item_id if seasons else None
            return self._pick_episode(base_url, api_key, series, season_id, series.display_title())

        season_cur = 0
        while True:
            opts = ([s.name for s in seasons]
                    + ["All episodes", "←  Back to search results"])
            idx = self.pick(f"{series.display_title()} — Select season", opts, season_cur)
            if idx is None or idx == len(seasons) + 1:
                return None
            season_cur = idx
            if idx == len(seasons):
                season_id, heading = None, f"{series.display_title()} — All episodes"
            else:
                season_id = seasons[idx].item_id
                heading = f"{series.display_title()} — {seasons[idx].name}"
            ep = self._pick_episode(base_url, api_key, series, season_id, heading)
            if ep is not None:
                return ep

    def _pick_episode(self, base_url: str, api_key: str, series: SearchResult,
                      season_id: Optional[str], heading: str) -> Optional[SearchResult]:
        self.busy(f"Loading episodes for {heading}…")
        try:
            episodes = fetch_series_episodes(base_url, api_key, series.item_id, season_id)
        except Exception as e:
            self.alert("Couldn't load episodes", str(e))
            return None
        if not episodes:
            self.alert("No episodes", f"No episodes found in {heading}.", "warn")
            return None
        opts = [ep.picker_label(include_type=False) for ep in episodes] + ["←  Back"]
        idx = self.pick(f"{heading} ({len(episodes)})", opts, 0)
        if idx is None or idx == len(episodes):
            return None
        chosen = episodes[idx]
        queue_eps = episodes
        queue_idx = idx
        if season_id is not None:
            try:
                all_eps = fetch_series_episodes(base_url, api_key, series.item_id, season_id=None)
                if all_eps:
                    match_i = next(
                        (i for i, e in enumerate(all_eps)
                         if e.item_id.lower() == chosen.item_id.lower()),
                        -1,
                    )
                    if match_i >= 0:
                        queue_eps = all_eps
                        queue_idx = match_i
            except Exception:
                pass
        self.episode_context = {
            "kind": "episode",
            "base_url": base_url,
            "series_id": series.item_id,
            "series_title": series.display_title(),
            "season_id": season_id,
            "heading": heading,
            "episodes": queue_eps,
            "index": queue_idx,
        }
        return chosen

    def _queue_neighbor(self, delta: int) -> Optional[tuple[int, SearchResult]]:
        ctx = self.episode_context
        if not ctx or not ctx.get("episodes"):
            return None
        eps = ctx["episodes"]
        new_idx = ctx["index"] + delta
        if 0 <= new_idx < len(eps):
            return (new_idx, eps[new_idx])
        return None

    def _build_queue_meta(self) -> Optional[dict]:
        ctx = self.episode_context
        if not ctx or not ctx.get("episodes"):
            return None
        eps = ctx["episodes"]
        nxt = self._queue_neighbor(1)
        prv = self._queue_neighbor(-1)
        outro_secs = (
            self.info.outro_start_seconds
            if (nxt and self.info and self.info.outro_start_seconds is not None)
            else None
        )
        outro_src = self.info.outro_source if (outro_secs is not None and self.info) else ""
        return {
            "kind": ctx.get("kind") or "episode",
            "prev_title": prv[1].display_title() if prv else None,
            "next_title": nxt[1].display_title() if nxt else None,
            "index": ctx["index"],
            "total": len(eps),
            "outro_secs": outro_secs,
            "outro_source": outro_src,
        }

    def _browse_queue_modal(self, bg_draw=None) -> Optional[int]:
        ctx = self.episode_context
        if not ctx or not ctx.get("episodes"):
            return None
        eps = ctx["episodes"]
        cur_idx = ctx["index"]
        if ctx.get("kind") == "playlist":
            opts = [
                ("▶ " if i == cur_idx else "  ") + ep.picker_label(include_type=True)
                for i, ep in enumerate(eps)
            ] + ["←  Cancel"]
            idx = self.pick(f'{ctx["heading"]} ({len(eps)})', opts, cur_idx, bg_draw=bg_draw)
            if idx is None or idx == len(eps):
                return None
            return idx

        cur_ep = eps[cur_idx]
        cur_season_id = cur_ep.season_id
        cur_season_num = cur_ep.season_num

        def _season_entries(sel_all: bool, target_snum, target_sid):
            if sel_all:
                return [(i, ep) for i, ep in enumerate(eps)]
            if target_sid:
                out = [(i, ep) for i, ep in enumerate(eps) if ep.season_id == target_sid]
                if out:
                    return out
            if target_snum is not None:
                out = [(i, ep) for i, ep in enumerate(eps) if ep.season_num == target_snum]
                if out:
                    return out
            return [(i, ep) for i, ep in enumerate(eps)]

        view_all = False
        view_snum = cur_season_num
        view_sid = cur_season_id
        while True:
            entries = _season_entries(view_all, view_snum, view_sid)
            label_head = (
                f'{ctx["series_title"]} — All episodes'
                if view_all
                else (f'{ctx["series_title"]} — Season {view_snum}'
                      if view_snum is not None else ctx["heading"])
            )
            cur_local = next((k for k, (gi, _) in enumerate(entries) if gi == cur_idx), 0)
            opts = [
                ("▶ " if gi == cur_idx else "  ") + ep.picker_label(include_type=False)
                for gi, ep in entries
            ]
            switch_idx = len(opts)
            opts.append("Switch season / All series episodes…")
            cancel_idx = len(opts)
            opts.append("←  Cancel")
            picked = self.pick(f"{label_head} ({len(entries)})", opts, cur_local, bg_draw=bg_draw)
            if picked is None or picked == cancel_idx:
                return None
            if picked != switch_idx:
                return entries[picked][0]
            # Build season list from loaded series episodes.
            seen_seasons: list[tuple[Optional[int], Optional[str], str]] = []
            seen_keys: set[tuple] = set()
            for ep in eps:
                key = (ep.season_num, ep.season_id)
                if key not in seen_keys:
                    seen_keys.add(key)
                    sname = f"Season {ep.season_num}" if ep.season_num is not None else "Episodes"
                    seen_seasons.append((ep.season_num, ep.season_id, sname))
            s_opts = [s[2] for s in seen_seasons] + ["All episodes (full series)", "←  Back"]
            s_pick = self.pick(f'{ctx["series_title"]} — Select season', s_opts, 0, bg_draw=bg_draw)
            if s_pick is None or s_pick == len(seen_seasons) + 1:
                continue
            if s_pick == len(seen_seasons):
                view_all = True
                view_snum = None
                view_sid = None
            else:
                view_all = False
                view_snum, view_sid, _ = seen_seasons[s_pick]

    def _select_episode_from_context(self, new_idx: int, quiet_busy: bool = False) -> None:
        ctx = self.episode_context
        if not ctx:
            return
        episodes = ctx["episodes"]
        if not (0 <= new_idx < len(episodes)):
            return
        ep = episodes[new_idx]
        ctx["index"] = new_idx
        base_url = ctx["base_url"]
        self.parsed = (base_url, ep.item_id)
        self.url = f"{base_url}/Items/{ep.item_id}/Download"
        self.url_api_key = ""
        self.stream_origin = "search"
        self.search_summary = ep.display_title()
        self.load_tracks(preserve_queue=True, preserve_tracks=True, quiet_busy=quiet_busy)

    def step_episode(self, delta: int) -> None:
        ctx = self.episode_context
        if not ctx or not ctx.get("episodes"):
            self.flash("Pick a TV episode or playlist first to use next/previous navigation.",
                       "warn")
            return
        episodes = ctx["episodes"]
        kind_word = "item" if ctx.get("kind") == "playlist" else "episode"
        new_idx = ctx["index"] + delta
        if new_idx >= len(episodes):
            self.flash(f'Already on the last {kind_word} in {ctx["heading"]}.', "warn")
            return
        if new_idx < 0:
            self.flash(f'Already on the first {kind_word} in {ctx["heading"]}.', "warn")
            return
        self._select_episode_from_context(new_idx)

    def reopen_episode_list(self) -> None:
        idx = self._browse_queue_modal()
        if idx is not None:
            self._select_episode_from_context(idx)

    def load_tracks(self, preserve_queue: bool = False, preserve_tracks: bool = False,
                    quiet_busy: bool = False):
        prev_info = self.info if preserve_tracks else None
        prev_audio_idx = self.settings.audio_index if preserve_tracks else None
        prev_sub_idx = self.settings.subtitle_index if preserve_tracks else None
        prev_audio_track, prev_audio_ord = None, None
        prev_sub_track, prev_sub_ord = None, None
        if prev_info is not None:
            if prev_audio_idx is not None:
                for ord_i, t in enumerate(prev_info.audio):
                    if t.index == prev_audio_idx:
                        prev_audio_track, prev_audio_ord = t, ord_i
                        break
            if prev_sub_idx is not None:
                for ord_i, t in enumerate(prev_info.subtitles):
                    if t.index == prev_sub_idx:
                        prev_sub_track, prev_sub_ord = t, ord_i
                        break
        self.info = None
        if not preserve_tracks:
            self.settings.audio_index = None
            self.settings.subtitle_index = None
        api_key = self.effective_api_key()
        if not api_key:
            self.flash("Set your Jellyfin API key (press k) to load title & tracks and stream.", "warn")
            return
        if not quiet_busy:
            self.busy("Reading audio and subtitle tracks from Jellyfin…")
        base_url, item_id = self.parsed
        pref_uid, _ = self.effective_user_spec()
        try:
            info = fetch_item_info(base_url, item_id, api_key, user_id=pref_uid)
        except PlaylistItemDetected as pl:
            picked = self._browse_playlist(base_url, api_key, pl.playlist_id, pl.name)
            if picked is not None:
                self.parsed = (base_url, picked.item_id)
                self.url = f"{base_url}/Items/{picked.item_id}/Download"
                self.url_api_key = ""
                self.stream_origin = "search"
                self.search_summary = picked.display_title()
                self.load_tracks(preserve_queue=True, preserve_tracks=preserve_tracks,
                                 quiet_busy=quiet_busy)
            else:
                self.flash(f'Cancelled playlist "{pl.name}".', "warn")
            return
        except Exception as e:
            if preserve_tracks:
                self.settings.audio_index = None
                self.settings.subtitle_index = None
            self.flash(f"Couldn't read tracks ({e}) - check your API key (press k) or Tailscale.",
                       "warn")
            return
        self.info = info
        if preserve_tracks:
            if prev_audio_idx is not None:
                self.settings.audio_index = match_track_preference(
                    prev_audio_track, prev_audio_ord, info.audio,
                    fallback_index=info.default_audio, raw_index=prev_audio_idx,
                )
            else:
                self.settings.audio_index = info.default_audio
            if prev_sub_idx is not None:
                self.settings.subtitle_index = match_track_preference(
                    prev_sub_track, prev_sub_ord, info.subtitles,
                    fallback_index=None, raw_index=prev_sub_idx,
                )
            else:
                self.settings.subtitle_index = None
        else:
            self.settings.audio_index = info.default_audio
            self.settings.subtitle_index = info.default_subtitle

        if not preserve_tracks:
            if self._pending_cli_resolution:
                self._pending_cli_resolution = False
                self._resolution_customized = True
            else:
                self._resolution_customized = False
                auto_res = resolution_for_video(info.video, self._mode_constraints()["resolutions"])
                if auto_res:
                    self.settings.resolution = auto_res
        elif not self._resolution_customized:
            auto_res = resolution_for_video(info.video, self._mode_constraints()["resolutions"])
            if auto_res:
                self.settings.resolution = auto_res

        itype = (info.item_type or "").lower()
        if itype == "episode" and info.series_id:
            in_existing = (
                preserve_queue
                and self.episode_context
                and self.episode_context.get("kind") == "episode"
                and any(e.item_id.lower() == item_id.lower()
                        for e in self.episode_context.get("episodes", []))
            )
            if not in_existing and not (
                preserve_queue
                and self.episode_context
                and self.episode_context.get("kind") == "playlist"
            ):
                try:
                    all_eps = fetch_series_episodes(base_url, api_key, info.series_id, season_id=None)
                    if all_eps:
                        idx_ep = next(
                            (i for i, e in enumerate(all_eps)
                             if e.item_id.lower() == item_id.lower()),
                            0,
                        )
                        s_title = info.series_name or "Series"
                        self.episode_context = {
                            "kind": "episode",
                            "base_url": base_url,
                            "series_id": info.series_id,
                            "series_title": s_title,
                            "season_id": info.season_id,
                            "heading": s_title,
                            "episodes": all_eps,
                            "index": idx_ep,
                        }
                except Exception:
                    pass
        elif itype == "movie" and not (
            preserve_queue
            and self.episode_context
            and self.episode_context.get("kind") == "playlist"
        ):
            self.episode_context = None

        vbadge = f" [{info.video.range_label}]" if info.video else ""
        res_note = (f"  ·  Resume {fmt_duration(info.resume_seconds)}"
                    if info.resume_seconds >= 5.0
                    else ("  ·  Watched" if info.played else ""))
        ep_note = ""
        if self._queue_neighbor(1):
            ep_note = (
                "  (press n for next item)"
                if (self.episode_context and self.episode_context.get("kind") == "playlist")
                else "  (press n for next ep)"
            )
        self.flash(f'Loaded "{info.name}"{vbadge}: {len(info.audio)} audio, '
                   f"{len(info.subtitles)} subtitle tracks.{res_note}{ep_note}", "ok")

    def pick_audio(self):
        if not self.info:
            self.flash("Select a stream first - tracks are read from the file.", "warn")
            return
        tracks = self.info.audio
        if not tracks:
            self.flash("This file has no audio tracks listed.", "warn")
            return
        opts = [f"#{t.index:<3} {t.label}" + ("  ★ default" if t.index == self.info.default_audio else "")
                for t in tracks]
        cur = next((i for i, t in enumerate(tracks) if t.index == self.settings.audio_index), 0)
        i = self.pick(f"Audio track - {self.info.name}", opts, cur)
        if i is not None:
            self.settings.audio_index = tracks[i].index

    def pick_subs(self):
        if not self.info:
            self.flash("Select a stream first - tracks are read from the file.", "warn")
            return
        tracks = self.info.subtitles
        opts = ["Off"] + [f"#{t.index:<3} {t.label}" + ("  ★ default" if t.index == self.info.default_subtitle else "")
                          for t in tracks]
        cur = 0
        if self.settings.subtitle_index is not None:
            cur = next((i + 1 for i, t in enumerate(tracks)
                        if t.index == self.settings.subtitle_index), 0)
        if self.settings.subtitle_mode == "soft":
            mode_note = "always soft · ASS styling may be simplified in HLS"
        elif self.settings.subtitle_mode == "burn":
            mode_note = "burned in when transcoding"
        else:
            mode_note = "auto · SRT soft; ASS/SSA & image subs burned in when transcoding"
        i = self.pick(f"Subtitles ({mode_note})", opts, cur)
        if i is not None:
            self.settings.subtitle_index = None if i == 0 else tracks[i - 1].index

    def pick_cast_device(self, allow_disconnect: bool = False, bg_draw=None):
        while True:
            self.busy("Scanning local network for Google Cast devices…", bg_draw=bg_draw)
            devices = discover_cast_devices(timeout=2.5)
            opts = [d.picker_label() for d in devices]
            rescan_idx = len(opts)
            opts.append("↻  Scan again…")
            manual_idx = len(opts)
            opts.append("Enter Cast IP address manually…")
            disconnect_idx = -1
            if allow_disconnect:
                disconnect_idx = len(opts)
                opts.append("■  Disconnect Cast")
            cur = 0
            if self.cast_device:
                for i, d in enumerate(devices):
                    if d.host == self.cast_device.host and d.port == self.cast_device.port:
                        cur = i
                        break
            title = (f"Google Cast devices ({len(devices)} found)"
                     if devices else "Google Cast devices (none found)")
            idx = self.pick(title, opts, cur, bg_draw=bg_draw)
            if idx is None:
                return None
            if idx == rescan_idx:
                continue
            if idx == manual_idx:
                initial = self.cast_device.addr_str() if self.cast_device else ""
                text = self.prompt_text(
                    "Google Cast IP address",
                    initial,
                    "e.g. 192.168.1.50 or 192.168.1.50:8009",
                    _validator(parse_cast_target),
                    bg_draw=bg_draw,
                )
                if text is not None:
                    return parse_cast_target(text)
                continue
            if idx == disconnect_idx:
                return "disconnect"
            return devices[idx]

    def _pair_airplay_device(self, target: AirPlayDevice, bg_draw=None) -> tuple[bool, str]:
        self.busy(f"Starting AirPlay pairing with {target.name}…", bg_draw=bg_draw)
        return pair_airplay_pyatv(
            target,
            self.store,
            lambda: self.prompt_text(
                f"AirPlay PIN for {target.name}",
                "",
                "Enter the 4-digit PIN shown on the device (Esc to cancel)",
                bg_draw=bg_draw,
            ),
        )

    def pick_airplay_device(self, allow_disconnect: bool = False, bg_draw=None):
        while True:
            self.busy("Scanning local network for AirPlay devices…", bg_draw=bg_draw)
            devices = discover_airplay_devices(timeout=2.5)
            opts = ["Safari (macOS AirPlay picker — works with all AirPlay 2 TVs)"]
            opts.extend(d.picker_label() for d in devices)
            rescan_idx = len(opts)
            opts.append("↻  Scan again…")
            manual_idx = len(opts)
            opts.append("Enter AirPlay IP address manually…")
            pair_idx = -1
            if has_pyatv():
                pair_idx = len(opts)
                opts.append("Pair / Re-pair an AirPlay 2 device…")
            disconnect_idx = -1
            if allow_disconnect:
                disconnect_idx = len(opts)
                opts.append("■  Disconnect AirPlay")
            cur = 0
            if self.airplay_device:
                for i, d in enumerate(devices):
                    if d.host == self.airplay_device.host and d.port == self.airplay_device.port:
                        cur = i + 1
                        break
            hint = ("↑↓ move   Enter select   Esc cancel"
                    if has_pyatv()
                    else "AirPlay 2 TVs need 'pip3 install pyatv' (or choose Safari)")
            title = (f"AirPlay devices ({len(devices)} found)"
                     if devices else "AirPlay devices (none found)")
            idx = self.pick(title, opts, cur, hint=hint, bg_draw=bg_draw)
            if idx is None:
                return None
            if idx == 0:
                return "safari"
            if idx == rescan_idx:
                continue
            if idx == manual_idx:
                initial = self.airplay_device.addr_str() if self.airplay_device else ""
                text = self.prompt_text(
                    "AirPlay IP address",
                    initial,
                    "e.g. 192.168.1.50 or 192.168.1.50:7000",
                    _validator(parse_airplay_target),
                    bg_draw=bg_draw,
                )
                if text is not None:
                    return parse_airplay_target(text)
                continue
            if idx == pair_idx:
                target_dev: Optional[AirPlayDevice] = None
                if devices:
                    p_opts = [d.picker_label() for d in devices] + ["Enter AirPlay IP address manually…"]
                    p_idx = self.pick("Pair / Re-pair AirPlay 2 device", p_opts, 0, bg_draw=bg_draw)
                    if p_idx is None:
                        continue
                    if p_idx < len(devices):
                        target_dev = devices[p_idx]
                if target_dev is None:
                    initial = self.airplay_device.addr_str() if self.airplay_device else ""
                    text = self.prompt_text(
                        "AirPlay IP address to pair",
                        initial,
                        "e.g. 192.168.1.50 or 192.168.1.50:7000",
                        _validator(parse_airplay_target),
                        bg_draw=bg_draw,
                    )
                    if text is None:
                        continue
                    target_dev = parse_airplay_target(text)
                ok, msg = self._pair_airplay_device(target_dev, bg_draw=bg_draw)
                self.flash(msg, "ok" if ok else "warn")
                if ok:
                    return target_dev
                continue
            if idx == disconnect_idx:
                return "disconnect"
            chosen = devices[idx - 1]
            if chosen.access_control in ("current_user", "home_only", "password"):
                detail_msg = format_airplay_auth_error(
                    chosen.name,
                    classify_airplay_access(
                        {
                            "act": "2" if chosen.access_control == "current_user" else "0",
                            "acl": "1" if chosen.access_control == "home_only" else "0",
                            "pw": "true" if chosen.access_control == "password" else "false",
                            "model": chosen.model,
                        },
                        chosen.model,
                    ),
                    auth_mode="none",
                )
                if self.confirm("Restricted AirPlay Receiver",
                                f"{detail_msg}\n\nSwitch to Safari AirPlay instead?"):
                    return "safari"
                return chosen
            if (chosen.pairing_required and has_pyatv()
                    and not self.store.find_airplay_credential([chosen.device_id, chosen.host])):
                if self.confirm("Pair AirPlay 2 device?",
                                f"{chosen.name} requires a pairing PIN.\n"
                                "Pair with a 4-digit PIN now using pyatv?"):
                    ok, msg = self._pair_airplay_device(chosen, bg_draw=bg_draw)
                    self.flash(msg, "ok" if ok else "warn")
            return chosen

    # ---------------------------------------------------------------- live controls & streaming
    def _quick_pick_live_audio(self, server, logs):
        if not self.info or not self.info.audio:
            server.log("No audio tracks available to switch")
            return None
        bg = lambda: self.draw_running(server, logs)
        tracks = self.info.audio
        opts = [f"#{t.index:<3} {t.label}" + ("  ★ default" if t.index == self.info.default_audio else "")
                for t in tracks]
        cur = next((i for i, t in enumerate(tracks) if t.index == self.settings.audio_index), 0)
        i = self.pick(f"Audio track (resumes stream) - {self.info.name}", opts, cur, bg_draw=bg)
        if i is None:
            return None
        chosen_idx = tracks[i].index
        if chosen_idx == self.settings.audio_index:
            return None
        self.settings.audio_index = chosen_idx
        pos, _ = server.estimated_playback_position()
        return ("restart", max(0.0, pos or 0.0))

    def _quick_pick_live_subs(self, server, logs):
        if not self.info:
            server.log("No subtitle tracks available to switch")
            return None
        bg = lambda: self.draw_running(server, logs)
        tracks = self.info.subtitles
        opts = ["Off"] + [f"#{t.index:<3} {t.label}" + ("  ★ default" if t.index == self.info.default_subtitle else "")
                          for t in tracks]
        cur = 0
        if self.settings.subtitle_index is not None:
            cur = next((i + 1 for i, t in enumerate(tracks)
                        if t.index == self.settings.subtitle_index), 0)
        i = self.pick("Subtitles (resumes stream)", opts, cur, bg_draw=bg)
        if i is None:
            return None
        chosen_idx = None if i == 0 else tracks[i - 1].index
        if chosen_idx == self.settings.subtitle_index:
            return None
        self.settings.subtitle_index = chosen_idx
        pos, _ = server.estimated_playback_position()
        return ("restart", max(0.0, pos or 0.0))

    def _suspend_curses_for_sudo(self) -> None:
        with contextlib.suppress(curses.error):
            curses.def_prog_mode()
        with contextlib.suppress(curses.error):
            curses.endwin()

    def _resume_curses_after_sudo(self) -> None:
        with contextlib.suppress(curses.error):
            curses.reset_prog_mode()
        with contextlib.suppress(curses.error):
            curses.curs_set(0)
        with contextlib.suppress(curses.error):
            self.scr.keypad(True)
            self.scr.clearok(True)
            self.scr.refresh()

    def _set_live_lid_awake(self, enable: bool, server) -> None:
        guard = self._active_lid_guard
        if guard is None or not is_macbook_with_lid():
            return
        if enable:
            ok, msg = guard.start(
                suspend_ui=self._suspend_curses_for_sudo,
                resume_ui=self._resume_curses_after_sudo,
            )
            self.settings.allow_lid_close = bool(ok)
            if not ok:
                server.log(f"WARNING {msg}")
        else:
            guard.stop()
            self.settings.allow_lid_close = False

    def _edit_live_settings(self, server, logs):
        bg = lambda: self.draw_running(server, logs)
        pos, pos_src = server.estimated_playback_position()
        orig_resume = max(0.0, pos or 0.0)
        resume_secs = orig_resume
        draft = replace(self.settings)
        mc = self._mode_constraints()
        has_lid = is_macbook_with_lid()
        sel_cur = 0

        def _fmt_audio_lbl():
            if not self.info:
                return f"Track #{draft.audio_index}" if draft.audio_index is not None else "Server default"
            t = next((x for x in self.info.audio if x.index == draft.audio_index), None)
            return f"#{t.index} {t.label}" if t else "Server default"

        def _fmt_sub_lbl():
            if draft.subtitle_index is None:
                return "Off"
            if not self.info:
                return f"Track #{draft.subtitle_index}"
            t = next((x for x in self.info.subtitles if x.index == draft.subtitle_index), None)
            return f"#{t.index} {t.label}" if t else f"Track #{draft.subtitle_index}"

        while True:
            src_tag = f" ({pos_src})" if pos_src else ""
            v_direct = draft.video_codec == "direct"
            a_direct = draft.audio_codec == "direct"
            w, h = RESOLUTIONS[draft.resolution]
            entries = [
                ("apply", f"▶  Apply & resume at {fmt_duration(resume_secs)}"),
                ("resume", f"Resume at          {fmt_duration(resume_secs)}{src_tag}"),
                ("codec", f"Video codec        {CODECS[draft.video_codec]}"),
                ("resolution", f"Resolution         {'Original (Direct)' if v_direct else f'up to {draft.resolution} ({w}x{h})'}"),
                ("vbitrate", f"Video bitrate      {'Original (Direct)' if v_direct else fmt_mbps(draft.video_bitrate)}"),
                ("drange", f"Dynamic range      {draft.dynamic_range.upper()}{'' if v_direct or ALLOW_LOCAL_HDR_TRANSCODE else ' (locked: Direct only)'}"),
                ("acodec", f"Audio codec        {AUDIO_CODECS[draft.audio_codec]}"),
                ("achannels", f"Audio channels     {'Original (Direct)' if a_direct else AUDIO_CHANNELS[draft.audio_channels]}"),
                ("abitrate", f"Audio bitrate      {'Original (Direct)' if a_direct else fmt_kbps(effective_audio_bitrate(draft.audio_codec, draft.audio_bitrate))}"),
                ("buffer", f"Buffer             {BUFFER_MODES[draft.buffer_mode]}"),
            ]
            if self.mode == "vlc":
                entries.append(("vlcfs", f"VLC fullscreen     {'On (auto-fullscreen & hide on exit)' if draft.vlc_fullscreen else 'Off (windowed)'}"))
            if has_lid:
                entries.append(("lidawake", f"Lid-closed awake   {'On (MacBook stays awake)' if draft.allow_lid_close else 'Off'}"))
            entries.extend([
                ("sync", f"Jellyfin sync      {'On (auto progress & watched)' if draft.sync_progress else 'Off'}"),
                ("audio", f"Audio track        {_fmt_audio_lbl()}"),
                ("subs", f"Subtitles          {_fmt_sub_lbl()}"),
                ("submode", f"Subtitle mode      {SUBTITLE_MODES[draft.subtitle_mode]}"),
                ("preset", "Load preset…"),
                ("cancel", "Cancel"),
            ])
            i = self.pick("Edit stream settings & tracks", [lbl for _, lbl in entries], sel_cur, bg_draw=bg)
            if i is None:
                return None
            sel_cur = i
            ekey = entries[i][0]
            if ekey == "cancel":
                return None
            if ekey == "apply":
                sanitize_settings_for_mode(
                    draft, self.mode, self.cast_device if self.mode == "cast" else None
                )
                lid_changed = (draft.allow_lid_close != self.settings.allow_lid_close)
                sync_changed = (draft.sync_progress != self.settings.sync_progress)
                other_changed = (
                    replace(
                        draft,
                        allow_lid_close=self.settings.allow_lid_close,
                        sync_progress=self.settings.sync_progress,
                    ) != self.settings
                    or abs(resume_secs - orig_resume) >= 0.5
                )
                if lid_changed:
                    self._set_live_lid_awake(draft.allow_lid_close, server)
                    draft.allow_lid_close = self.settings.allow_lid_close
                if sync_changed:
                    self.settings.sync_progress = draft.sync_progress
                    server.progress_sync.set_enabled(draft.sync_progress)
                if not other_changed:
                    return None
                if draft.resolution != self.settings.resolution:
                    self._resolution_customized = True
                    self._pending_cli_resolution = False
                self.settings = draft
                return ("restart", resume_secs)
            if ekey == "resume":
                text = self.prompt_text(
                    "Resume timestamp", fmt_duration(resume_secs),
                    "Enter SS, MM:SS, or HH:MM:SS (e.g. 12:30 or 1:05:10)",
                    _validator(parse_timestamp), bg_draw=bg,
                )
                if text is not None:
                    resume_secs = parse_timestamp(text)
            elif ekey == "codec":
                keys = mc["video_codecs"]
                cur = keys.index(draft.video_codec) if draft.video_codec in keys else 0
                j = self.pick(f"Video codec ({mc['label']})", [CODECS[k] for k in keys], cur, bg_draw=bg)
                if j is not None:
                    draft.video_codec = keys[j]
                    if not ALLOW_LOCAL_HDR_TRANSCODE and draft.video_codec != "direct":
                        draft.dynamic_range = "sdr"
            elif ekey == "resolution" and not v_direct:
                keys = mc["resolutions"]
                src_res = resolution_for_video(self.info.video) if (self.info and self.info.video) else None
                cur = keys.index(draft.resolution) if draft.resolution in keys else len(keys) - 1
                j = self.pick(f"Resolution ({mc['label']})",
                              [f"{k:<6} up to {RESOLUTIONS[k][0]}x{RESOLUTIONS[k][1]}"
                               + ("  (source)" if k == src_res else "")
                               for k in keys],
                              cur, bg_draw=bg)
                if j is not None:
                    draft.resolution = keys[j]
            elif ekey == "vbitrate" and not v_direct:
                vals = [int(m * 1_000_000) for m in VIDEO_BITRATES_MBPS]
                cur = vals.index(draft.video_bitrate) if draft.video_bitrate in vals else len(vals)
                j = self.pick("Video bitrate", [fmt_mbps(v) for v in vals] + ["Custom…"], cur, bg_draw=bg)
                if j is not None:
                    if j < len(vals):
                        draft.video_bitrate = vals[j]
                    else:
                        txt = self.prompt_text("Custom video bitrate", f"{draft.video_bitrate / 1_000_000:g}",
                                               "Mbps, 0.5-120", _validator(parse_video_bitrate), bg_draw=bg)
                        if txt is not None:
                            draft.video_bitrate = parse_video_bitrate(txt)
            elif ekey == "drange":
                if not mc["allow_hdr"]:
                    server.log(f"{mc['label']} does not support HDR")
                elif not ALLOW_LOCAL_HDR_TRANSCODE and draft.video_codec != "direct":
                    server.log("HDR requires Video codec: Direct")
                else:
                    keys = list(DYNAMIC_RANGES)
                    j = self.pick("Dynamic range", [DYNAMIC_RANGES[k] for k in keys],
                                  keys.index(draft.dynamic_range), bg_draw=bg)
                    if j is not None:
                        draft.dynamic_range = keys[j]
            elif ekey == "acodec":
                keys = mc["audio_codecs"]
                cur = keys.index(draft.audio_codec) if draft.audio_codec in keys else 0
                j = self.pick(f"Audio codec ({mc['label']})", [AUDIO_CODECS[k] for k in keys], cur, bg_draw=bg)
                if j is not None:
                    draft.audio_codec = keys[j]
            elif ekey == "achannels" and not a_direct:
                keys = mc["audio_channels"]
                cur = keys.index(draft.audio_channels) if draft.audio_channels in keys else 0
                j = self.pick(f"Audio channels ({mc['label']})",
                              [AUDIO_CHANNELS[k] for k in keys], cur, bg_draw=bg)
                if j is not None:
                    draft.audio_channels = keys[j]
            elif ekey == "abitrate" and not a_direct:
                vals = [k * 1000 for k in AUDIO_BITRATES_KBPS]
                cur = vals.index(draft.audio_bitrate) if draft.audio_bitrate in vals else len(vals)
                j = self.pick("Audio bitrate", [fmt_kbps(v) for v in vals] + ["Custom…"], cur, bg_draw=bg)
                if j is not None:
                    if j < len(vals):
                        draft.audio_bitrate = vals[j]
                    else:
                        txt = self.prompt_text("Custom audio bitrate", str(draft.audio_bitrate // 1000),
                                               "kbps, 64-1536", _validator(parse_audio_bitrate), bg_draw=bg)
                        if txt is not None:
                            draft.audio_bitrate = parse_audio_bitrate(txt)
            elif ekey == "buffer":
                keys = list(BUFFER_MODES)
                j = self.pick("Buffer", [BUFFER_MODES[k] for k in keys],
                              keys.index(draft.buffer_mode), bg_draw=bg)
                if j is not None:
                    draft.buffer_mode = keys[j]
            elif ekey == "lidawake":
                draft.allow_lid_close = not draft.allow_lid_close
            elif ekey == "vlcfs":
                draft.vlc_fullscreen = not draft.vlc_fullscreen
            elif ekey == "sync":
                draft.sync_progress = not draft.sync_progress
            elif ekey == "audio" and self.info and self.info.audio:
                tracks = self.info.audio
                cur = next((k for k, t in enumerate(tracks) if t.index == draft.audio_index), 0)
                j = self.pick("Audio track", [f"#{t.index:<3} {t.label}" for t in tracks], cur, bg_draw=bg)
                if j is not None:
                    draft.audio_index = tracks[j].index
            elif ekey == "subs" and self.info:
                tracks = self.info.subtitles
                cur = 0
                if draft.subtitle_index is not None:
                    cur = next((k + 1 for k, t in enumerate(tracks) if t.index == draft.subtitle_index), 0)
                j = self.pick("Subtitles", ["Off"] + [f"#{t.index:<3} {t.label}" for t in tracks],
                              cur, bg_draw=bg)
                if j is not None:
                    draft.subtitle_index = None if j == 0 else tracks[j - 1].index
            elif ekey == "submode":
                keys = list(SUBTITLE_MODES)
                j = self.pick("Subtitle mode", [SUBTITLE_MODES[k] for k in keys],
                              keys.index(draft.subtitle_mode), bg_draw=bg)
                if j is not None:
                    draft.subtitle_mode = keys[j]
            elif ekey == "preset" and self.store.presets:
                width = max(len(p.name) for p in self.store.presets)
                p_opts = [f"{p.name.ljust(width)}   {p.describe()}" for p in self.store.presets]
                j = self.pick("Load preset", p_opts, 0, bg_draw=bg)
                if j is not None:
                    self.store.presets[j].apply(draft)
                    sanitize_settings_for_mode(
                        draft, self.mode, self.cast_device if self.mode == "cast" else None
                    )

    def _jellyfin_sync_menu(self, server, logs) -> None:
        bg = lambda: self.draw_running(server, logs)
        syncer = server.progress_sync
        pos, pos_src = server.estimated_playback_position()
        exact_pos = syncer.last_known_exact_position()
        save_pos = exact_pos if exact_pos is not None else pos
        pos_note = (f" (at {fmt_duration(save_pos)}"
                    + (f", {pos_src}" if pos_src and exact_pos is None else "")
                    + ")"
                    if (save_pos is not None and save_pos > 0) else "")
        watched_lbl = (
            "↺  Mark as unwatched on Jellyfin"
            if syncer.marked_watched else "✓  Mark as watched on Jellyfin"
        )
        opts = [
            watched_lbl,
            f"⏱  Save progress to Jellyfin now{pos_note}",
            "✎  Save custom timestamp to Jellyfin…",
            f"Auto-sync progress: {'On' if syncer.enabled else 'Off'}  (toggle)",
            "Back",
        ]
        who = syncer.user_display()
        title = f"Jellyfin sync ({who})" if who else "Jellyfin sync"
        i = self.pick(title, opts, 0, bg_draw=bg)
        if i is None or i == 4:
            return
        if i == 0:
            syncer.mark_watched(played=not syncer.marked_watched)
        elif i == 1:
            if save_pos is not None and save_pos > 0:
                syncer.save_now(save_pos)
            else:
                text = self.prompt_text(
                    "Save Jellyfin timestamp", "0:00",
                    "Enter SS, MM:SS, or HH:MM:SS to save to Jellyfin Continue Watching",
                    _validator(parse_timestamp), bg_draw=bg,
                )
                if text is not None:
                    syncer.save_now(parse_timestamp(text))
        elif i == 2:
            initial = fmt_duration(save_pos) if (save_pos is not None and save_pos > 0) else "0:00"
            text = self.prompt_text(
                "Save Jellyfin timestamp", initial,
                "Enter SS, MM:SS, or HH:MM:SS (e.g. 42:15 or 1:05:10)",
                _validator(parse_timestamp), bg_draw=bg,
            )
            if text is not None:
                syncer.save_now(parse_timestamp(text))
        elif i == 3:
            new_state = not syncer.enabled
            self.settings.sync_progress = new_state
            syncer.set_enabled(new_state)

    def _show_next_episode_popup(self, server, logs, next_item: SearchResult,
                                 outro_secs: Optional[float], outro_source: str,
                                 kind: str) -> bool:
        title = "Up Next in Playlist" if kind == "playlist" else "Next Episode"
        src_labels = {
            "media_segment": "Jellyfin outro marker",
            "chapter": "Credits chapter",
            "runtime": "Near end of item" if kind == "playlist" else "Near end of episode",
        }
        src_note = src_labels.get(outro_source, "Outro")
        when = f" at {fmt_duration(outro_secs)}" if outro_secs is not None else ""
        msg = f"{next_item.display_title()}\n\n{src_note}{when}"
        while True:
            self.draw_running(server, logs)
            ch = self._message_box(
                title, msg, "Enter / y = Play now    Esc / n = Dismiss", "title"
            ).get_wch()
            if ch in ("\n", "\r", curses.KEY_ENTER, "y", "Y"):
                return True
            if ch in ("\x1b", "n", "N", "q", "Q"):
                return False

    def start(self):
        if not self.parsed:
            self.flash("Choose a Stream first (press / or u to search Jellyfin or paste a URL).", "err")
            return
        if self.mode == "vlc" and not find_vlc_binary():
            self.alert(
                "VLC not found",
                "Install VLC in /Applications/VLC.app (or ensure 'vlc' is on your PATH),\n"
                "or switch Mode to Proxy via URL.",
            )
            return
        if self.mode == "cast" and self.cast_device is None:
            dev = self.pick_cast_device()
            if not isinstance(dev, CastDevice):
                self.flash("Select a Google Cast device (press g) before starting.", "warn")
                return
            self.cast_device = dev
        self._apply_mode_constraints(announce=False)
        if not self.effective_api_key():
            self.edit_api_key()
            if not self.effective_api_key():
                self.flash("A Jellyfin API key is required to stream (press k to set one).", "err")
                return
        api_key = self.effective_api_key()
        pref_uid, pref_uname = self.effective_user_spec()
        if not self.info:
            base_url, item_id = self.parsed
            try:
                self.info = fetch_item_info(base_url, item_id, api_key, user_id=pref_uid)
                if self.settings.audio_index is None:
                    self.settings.audio_index = self.info.default_audio
                if self.settings.subtitle_index is None:
                    self.settings.subtitle_index = self.info.default_subtitle
                if not self._resolution_customized:
                    auto_res = resolution_for_video(
                        self.info.video, self._mode_constraints()["resolutions"]
                    )
                    if auto_res:
                        self.settings.resolution = auto_res
            except Exception:
                pass

        start_pos = 0.0
        if self.info and self.info.resume_seconds >= 5.0:
            choice = self.pick(
                f"Resume {self.info.name}?",
                [
                    f"▶  Resume from Jellyfin at {fmt_duration(self.info.resume_seconds)}",
                    "↺  Start from beginning (0:00)",
                ],
                0,
            )
            if choice is None:
                return
            if choice == 0:
                start_pos = self.info.resume_seconds

        open_browser = True
        logs = collections.deque(maxlen=500)
        active_log_ref: list[Optional[StreamLogSession]] = [None]

        def log(message):
            logs.append(f"{time.strftime('%H:%M:%S')}  {message}")
            sl = active_log_ref[0]
            if sl is not None:
                sl.write(message)

        lid_guard = LidSleepGuard(log=log)
        self._active_lid_guard = lid_guard
        if self.settings.allow_lid_close and is_macbook_with_lid():
            ok_lid, msg_lid = lid_guard.start(
                suspend_ui=self._suspend_curses_for_sudo,
                resume_ui=self._resume_curses_after_sudo,
            )
            if not ok_lid:
                log(f"WARNING {msg_lid}")
                self.settings.allow_lid_close = False

        last_sync_msg = ""
        try:
            while True:
                base_url, item_id = self.parsed
                target_cast = self.cast_device if self.mode == "cast" else None
                target_ap = self.airplay_device if self.mode == "airplay" else None
                ap_cred = (self.store.find_airplay_credential([target_ap.device_id, target_ap.host])
                           if target_ap else "")
                ap_creds = self.store.airplay_credentials_copy() if target_ap else {}
                settings = replace(self.settings)
                src = JellyfinSource(
                    base_url, item_id, settings, api_key,
                    media_source_id=self.info.media_source_id if self.info else None,
                    title=(self.info.name if self.info else self.search_summary) or None,
                    default_audio=self.info.default_audio if self.info else None,
                    info=self.info,
                    mode=self.mode,
                    cast_device=target_cast,
                    start_position_secs=start_pos,
                )
                queue_meta = self._build_queue_meta()
                self.busy("Starting the relay…" if start_pos <= 0
                          else f"Starting stream at {fmt_duration(start_pos)}…")
                try:
                    server = RelayServer(
                        self.mode, src, log, cast_device=target_cast,
                        airplay_device=target_ap, airplay_credential=ap_cred,
                        airplay_credentials=ap_creds,
                        start_position_secs=start_pos,
                        queue_meta=queue_meta,
                        user_id=pref_uid,
                        user_name=pref_uname,
                    )
                except OSError as e:
                    alt = find_free_port(settings.port) if e.errno == errno.EADDRINUSE else None
                    if alt and self.confirm(
                        "Port in use",
                        f"Port {settings.port} is already in use.\n\nSwitch to port {alt} and start streaming?",
                    ):
                        self.settings.port = alt
                        settings.port = alt
                        src.s.port = alt
                        self.busy(f"Starting the relay on port {alt}…")
                        try:
                            server = RelayServer(
                                self.mode, src, log, cast_device=target_cast,
                                airplay_device=target_ap, airplay_credential=ap_cred,
                                airplay_credentials=ap_creds,
                                start_position_secs=start_pos,
                                queue_meta=queue_meta,
                                user_id=pref_uid,
                                user_name=pref_uname,
                            )
                        except (OSError, RuntimeError) as e2:
                            self.alert("Can't start", str(e2))
                            return
                    else:
                        self.alert("Can't start", f"Port {settings.port} is unavailable ({e.strerror or e}).\n"
                                                  "Is another relay already running? Pick a different port.")
                        return
                except RuntimeError as e:
                    self.alert("Can't start", str(e))
                    return
                stream_log = StreamLogSession()
                sub_desc_log = "Off"
                if settings.subtitle_index is not None:
                    sub_m_log = subtitle_delivery_summary(
                        settings, src.selected_subtitle_track(),
                        self.mode, src.is_static_direct(),
                        burned=src.subtitle_burned_in(),
                        ass_remux=(server.ass_remux is not None),
                    )
                    sub_desc_log = f"{self.sub_label()}  ({sub_m_log})"
                stream_log.open(
                    title=src.title or (self.info.name if self.info else self.url),
                    mode=self.mode,
                    container=mode_constraints(self.mode, target_cast)["container"],
                    video=server.video_summary,
                    audio=f"{self.audio_label()}  ·  {settings.audio_summary()}",
                    subtitles=sub_desc_log,
                    buffer_desc=settings.buffer_summary(),
                    start_pos=start_pos,
                    endpoints=server.endpoints(),
                )
                active_log_ref[0] = stream_log
                if stream_log.path is not None:
                    log(f"Logging activity to {stream_log.path.name}")
                if not src.is_reachable():
                    log(f"WARNING can't reach {base_url} - is Tailscale connected?")
                server.start(open_browser=open_browser)
                if start_pos > 0:
                    log(f"Relay started on port {settings.port} at {fmt_duration(start_pos)}")
                else:
                    log(f"Relay started on port {settings.port}")
                action = None
                sync_msg = ""
                try:
                    action = self.running_screen(server, logs)
                finally:
                    is_restart = isinstance(action, tuple) and action[0] == "restart"
                    is_switch = isinstance(action, tuple) and action[0] == "switch_item"
                    force_watched = bool(is_switch and len(action) >= 3 and action[2])
                    stop_msg = (
                        "Applying new settings and resuming…" if is_restart
                        else ("Switching stream…" if is_switch
                              else "Stopping the stream and syncing playback to Jellyfin…")
                    )
                    self.busy(stop_msg)
                    final_pos, _ = server.estimated_playback_position()
                    sync_msg = server.stop(skip_sync=is_restart, force_watched=force_watched)
                    stop_reason = ("restart" if is_restart else ("switch" if is_switch else "stopped"))
                    stream_log.close(
                        reason=stop_reason,
                        duration_secs=time.monotonic() - server.started_at,
                        bytes_sent=server.stats.bytes_sent,
                        final_pos=final_pos,
                        sync_msg=sync_msg,
                    )
                    active_log_ref[0] = None
                    if not is_restart and not is_switch:
                        last_sync_msg = sync_msg
                        if self.info is not None:
                            if server.progress_sync.marked_watched:
                                self.info.played = True
                                self.info.resume_seconds = 0.0
                            elif server.progress_sync._last_synced_pos is not None:
                                self.info.resume_seconds = server.progress_sync._last_synced_pos
                if isinstance(action, tuple) and action[0] == "restart":
                    start_pos = max(0.0, float(action[1] or 0.0))
                    open_browser = False
                    continue
                if isinstance(action, tuple) and action[0] == "switch_item":
                    target_idx = int(action[1])
                    self._select_episode_from_context(target_idx, quiet_busy=True)
                    start_pos = 0.0
                    open_browser = False
                    continue
                break
        finally:
            self._active_lid_guard = None
            lid_guard.stop()

        notes = []
        if last_sync_msg:
            notes.append(last_sync_msg)
        if lid_guard.restored:
            notes.append("MacBook lid sleep restored")
        extra = (" · " + " · ".join(notes)) if notes else ""
        if self.settings.buffer_mode == "disk":
            self.flash(
                f"Stream stopped - session cache deleted{extra}. Change settings and press s to stream again.",
                "ok" if last_sync_msg else "info",
            )
        else:
            self.flash(
                f"Stream stopped{extra}. Change settings and press s to stream again.",
                "ok" if last_sync_msg else "info",
            )

    def running_screen(self, server, logs):
        self.scr.timeout(500)
        outro_dismissed = False
        saw_active_playback = False
        try:
            while True:
                nav = server.player_ctrl.pop_nav()
                if nav == "next":
                    nxt = self._queue_neighbor(1)
                    if nxt:
                        return ("switch_item", nxt[0])
                elif nav == "prev":
                    prv = self._queue_neighbor(-1)
                    if prv:
                        return ("switch_item", prv[0])

                cast_snap_now = server.cast_snapshot()
                ap_snap_now = server.airplay_snapshot()
                vlc_snap_now = server.vlc_snapshot()
                if ((cast_snap_now and cast_snap_now.state == "PLAYING")
                        or (ap_snap_now and ap_snap_now.state == "PLAYING")
                        or (vlc_snap_now and vlc_snap_now.state == "PLAYING")):
                    saw_active_playback = True

                if (not outro_dismissed and self.episode_context
                        and (nxt_ep := self._queue_neighbor(1)) is not None):
                    pos, pos_src = server.estimated_playback_position()
                    outro_secs = self.info.outro_start_seconds if self.info else None
                    outro_src = self.info.outro_source if self.info else ""
                    reached_outro = (
                        outro_secs is not None
                        and pos is not None
                        and pos_src in ("cast", "airplay", "vlc", "browser", "hls", "file")
                        and pos >= outro_secs
                    )
                    finished = saw_active_playback and (
                        (cast_snap_now is not None and cast_snap_now.state == "IDLE (FINISHED)")
                        or (ap_snap_now is not None and ap_snap_now.state == "Stopped")
                        or (vlc_snap_now is not None and vlc_snap_now.state == "Stopped")
                    )
                    if reached_outro or finished:
                        self.scr.timeout(-1)
                        try:
                            play_next = self._show_next_episode_popup(
                                server, logs, nxt_ep[1],
                                outro_secs, outro_src,
                                str(self.episode_context.get("kind") or "episode"),
                            )
                        finally:
                            self.scr.timeout(500)
                        if play_next:
                            return ("switch_item", nxt_ep[0], True)
                        outro_dismissed = True

                self.draw_running(server, logs)
                try:
                    ch = self.scr.get_wch()
                except curses.error:
                    continue
                except KeyboardInterrupt:
                    return None
                if ch in ("q", "Q", "s", "S"):
                    return None
                if ch in ("?", curses.KEY_F1):
                    self.scr.timeout(-1)
                    try:
                        self.show_shortcuts("streaming", bg_draw=lambda: self.draw_running(server, logs))
                    finally:
                        self.scr.timeout(500)
                elif ch in ("e", "E"):
                    self.scr.timeout(-1)
                    try:
                        res = self._edit_live_settings(server, logs)
                    finally:
                        self.scr.timeout(500)
                    if res:
                        return res
                elif ch in ("j", "J"):
                    self.scr.timeout(-1)
                    try:
                        self._jellyfin_sync_menu(server, logs)
                    finally:
                        self.scr.timeout(500)
                elif ch in ("w", "W") and is_macbook_with_lid() and self._active_lid_guard is not None:
                    self.scr.timeout(-1)
                    try:
                        self._set_live_lid_awake(not self._active_lid_guard.active, server)
                    finally:
                        self.scr.timeout(500)
                elif ch in ("a", "A"):
                    self.scr.timeout(-1)
                    try:
                        res = self._quick_pick_live_audio(server, logs)
                    finally:
                        self.scr.timeout(500)
                    if res:
                        return res
                elif ch in ("t", "T"):
                    self.scr.timeout(-1)
                    try:
                        res = self._quick_pick_live_subs(server, logs)
                    finally:
                        self.scr.timeout(500)
                    if res:
                        return res
                elif ch == "n":
                    nxt = self._queue_neighbor(1)
                    if nxt:
                        return ("switch_item", nxt[0])
                    if self.episode_context:
                        server.log("Already on the last item")
                elif ch == "N":
                    prv = self._queue_neighbor(-1)
                    if prv:
                        return ("switch_item", prv[0])
                    if self.episode_context:
                        server.log("Already on the first item")
                elif ch in ("l", "L"):
                    if self.episode_context:
                        self.scr.timeout(-1)
                        try:
                            picked_idx = self._browse_queue_modal(
                                bg_draw=lambda: self.draw_running(server, logs)
                            )
                        finally:
                            self.scr.timeout(500)
                        if picked_idx is not None and picked_idx != self.episode_context["index"]:
                            return ("switch_item", picked_idx)
                elif ch in ("c", "C"):
                    if copy_to_clipboard(server.local_base):
                        server.log(f"Copied {server.local_base} to clipboard")
                    else:
                        server.log("WARNING couldn't copy URL to clipboard")
                elif ch in ("f", "F", "\n", "\r", curses.KEY_ENTER) and (
                    server.mode == "vlc" or server.vlc_session is not None
                ):
                    server.resume_vlc_fullscreen()
                elif ch in ("v", "V"):
                    if server.mode == "vlc" or server.vlc_session is not None:
                        pos_v, _ = server.estimated_playback_position()
                        server.start_vlc(start_position_secs=max(0.0, pos_v or 0.0))
                    elif open_in_vlc(server.local_base):
                        server.log(f"Opened {server.local_base} in VLC")
                    else:
                        server.log("WARNING VLC.app not found in /Applications")
                elif ch in ("o", "O"):
                    open_in_safari(server.local_player_url)
                    server.log(f"Opened {server.local_player_url} in Safari")
                elif ch in ("g", "G"):
                    self.scr.timeout(-1)
                    try:
                        picked = self.pick_cast_device(
                            allow_disconnect=server.cast_session is not None,
                            bg_draw=lambda: self.draw_running(server, logs),
                        )
                    finally:
                        self.scr.timeout(500)
                    if picked == "disconnect":
                        server.stop_cast()
                        server.log("Cast disconnected")
                    elif isinstance(picked, CastDevice):
                        self.cast_device = picked
                        if not server.lan_ip and not picked.is_loopback():
                            server.log("WARNING couldn't detect this Mac's Wi-Fi IP for Cast")
                        else:
                            server.start_cast(picked)
                elif ch in ("r", "R"):
                    self.scr.timeout(-1)
                    try:
                        picked = self.pick_airplay_device(
                            allow_disconnect=server.airplay_session is not None,
                            bg_draw=lambda: self.draw_running(server, logs),
                        )
                    finally:
                        self.scr.timeout(500)
                    if picked == "disconnect":
                        server.stop_airplay()
                        server.log("AirPlay disconnected")
                    elif picked == "safari":
                        server.stop_airplay()
                        self.airplay_device = None
                        open_in_safari(server.local_player_url)
                        server.log(f"Opened {server.local_player_url} in Safari")
                    elif isinstance(picked, AirPlayDevice):
                        self.airplay_device = picked
                        if not server.lan_ip and not picked.is_loopback():
                            server.log("WARNING couldn't detect this Mac's Wi-Fi IP for AirPlay")
                        else:
                            cred = self.store.find_airplay_credential([picked.device_id, picked.host])
                            server.start_airplay(
                                picked,
                                credential=cred,
                                credentials_by_key=self.store.airplay_credentials_copy(),
                            )
                elif server.cast_session is not None:
                    if ch in (" ", "p", "P"):
                        server.cast_session.toggle_pause()
                    elif ch == curses.KEY_LEFT:
                        server.cast_session.seek_relative(-15)
                    elif ch == curses.KEY_RIGHT:
                        server.cast_session.seek_relative(15)
                    elif ch in ("+", "="):
                        server.cast_session.adjust_volume(0.10)
                    elif ch in ("-", "_"):
                        server.cast_session.adjust_volume(-0.10)
                    elif ch in ("m", "M"):
                        server.cast_session.toggle_mute()
                elif server.airplay_session is not None:
                    if ch in (" ", "p", "P"):
                        server.airplay_session.toggle_pause()
                    elif ch == curses.KEY_LEFT:
                        server.airplay_session.seek_relative(-15)
                    elif ch == curses.KEY_RIGHT:
                        server.airplay_session.seek_relative(15)
                    elif ch in ("+", "="):
                        server.airplay_session.adjust_volume(0.10)
                    elif ch in ("-", "_"):
                        server.airplay_session.adjust_volume(-0.10)
                elif server.vlc_session is not None:
                    if ch in (" ", "p", "P"):
                        server.vlc_session.toggle_pause()
                    elif ch == curses.KEY_LEFT:
                        server.seek_vlc_relative(-15)
                    elif ch == curses.KEY_RIGHT:
                        server.seek_vlc_relative(15)
                    elif ch in ("+", "="):
                        server.vlc_session.adjust_volume(0.10)
                    elif ch in ("-", "_"):
                        server.vlc_session.adjust_volume(-0.10)
        finally:
            self.scr.timeout(-1)

    def draw_running(self, server, logs):
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        lid_guard = self._active_lid_guard
        hdr_right = "● STREAMING · LID AWAKE" if (lid_guard and lid_guard.active) else "● STREAMING"
        self._header(hdr_right)
        s = server.src.s
        y = 2
        sub_suffix = ""
        if s.subtitle_index is not None:
            sub_mode = subtitle_delivery_summary(
                s, server.src.selected_subtitle_track(),
                server.mode, server.src.is_static_direct(),
                burned=server.src.subtitle_burned_in(),
                ass_remux=(server.ass_remux is not None),
            )
            sub_suffix = f"  ({sub_mode})"
        info_rows = [
            ("Title", server.src.title or (self.info.name if self.info else self.url)),
            ("Mode", f"{MODES[server.mode]}  ·  {mode_constraints(server.mode, server.cast_device)['container']}"),
            ("Video", server.video_summary),
            ("Audio", f"{self.audio_label()}  ·  {s.audio_summary()}"),
            ("Subtitles", self.sub_label() + sub_suffix),
        ]
        if lid_guard and lid_guard.active:
            info_rows.append((
                "Lid sleep",
                "Disabled — safe to close MacBook lid (auto-restores on stop)"
                if lid_guard.managed else "Already disabled externally",
            ))
        if server.progress_sync.last_sync_status:
            info_rows.append(("Jellyfin", server.progress_sync.last_sync_status))
        if self.episode_context and self.episode_context.get("episodes"):
            q_kind = "Playlist" if self.episode_context.get("kind") == "playlist" else "Episode"
            q_idx = self.episode_context["index"] + 1
            q_tot = len(self.episode_context["episodes"])
            q_parts = [f"{q_kind} {q_idx}/{q_tot}"]
            nxt_q = self._queue_neighbor(1)
            if nxt_q:
                q_parts.append(f"Next: {nxt_q[1].display_title()}")
                if self.info and self.info.outro_start_seconds is not None:
                    q_parts.append(f"Outro {fmt_duration(self.info.outro_start_seconds)}")
            info_rows.append(("Up Next", "  ·  ".join(q_parts)))
        for label, value in info_rows:
            put(scr, y, 2, label, self.a("dim"))
            val_attr = (
                self.a("ok") if (label == "Lid sleep" or (label == "Jellyfin" and value != "Off"))
                else self.a("dim") if label == "Jellyfin"
                else 0
            )
            put(scr, y, 2 + LABEL_W, ell(value, w - 4 - LABEL_W), val_attr)
            y += 1
        y += 1
        put(scr, y, 2, "PLAYBACK" if server.mode == "vlc" else "OPEN ON YOUR TV", self.a("title"))
        y += 1
        for label, url in server.endpoints():
            put(scr, y, 4, label, self.a("dim"))
            put(scr, y, 6 + LABEL_W, ell(url, w - 8 - LABEL_W), self.a("ok"))
            y += 1
        if server.mode == "airplay" and server.airplay_device is None and server.airplay_session is None:
            put(scr, y, 4, ell("Safari opened the player - click the AirPlay icon (or 'AirPlay to "
                               "TV') and pick your TV.", w - 6), self.a("warn"))
            y += 1
        if not server.lan_ip and server.mode != "vlc":
            put(scr, y, 4, ell("Couldn't detect this Mac's Wi-Fi IP - find it with: "
                               "ipconfig getifaddr en0", w - 6), self.a("warn"))
            y += 1

        # Google Cast / AirPlay / Direct VLC status
        cast_snap = server.cast_snapshot()
        ap_snap = server.airplay_snapshot()
        vlc_snap = server.vlc_snapshot()
        if cast_snap is not None:
            if h >= 28:
                y += 1
            put(scr, y, 2, "GOOGLE CAST", self.a("title"))
            try:
                scr.hline(y, 14, curses.ACS_HLINE, max(0, w - 16))
            except curses.error:
                pass
            y += 1
            c_parts = [cast_snap.device_name, cast_snap.state]
            if cast_snap.current_time is not None and cast_snap.duration:
                c_parts.append(f"{fmt_duration(cast_snap.current_time)} / {fmt_duration(cast_snap.duration)}")
            elif cast_snap.current_time is not None:
                c_parts.append(fmt_duration(cast_snap.current_time))
            if cast_snap.muted:
                c_parts.append("MUTED")
            elif cast_snap.volume is not None:
                c_parts.append(f"Vol {int(round(cast_snap.volume * 100))}%")
            c_attr = (self.a("ok") if cast_snap.state == "PLAYING"
                      else self.a("err") if cast_snap.state == "Error"
                      else self.a("warn") if (
                          cast_snap.state in ("PAUSED", "BUFFERING", "Disconnected", "Closed")
                          or cast_snap.state.startswith("Pre-buffering")
                      )
                      else curses.A_NORMAL)
            put(scr, y, 4, ell("  ·  ".join(c_parts), w - 6), c_attr)
            y += 1
            if cast_snap.error:
                put(scr, y, 4, ell(cast_snap.error, w - 6), self.a("err"))
                y += 1
        elif ap_snap is not None:
            if h >= 28:
                y += 1
            put(scr, y, 2, "AIRPLAY", self.a("title"))
            try:
                scr.hline(y, 10, curses.ACS_HLINE, max(0, w - 12))
            except curses.error:
                pass
            y += 1
            a_parts = [ap_snap.device_name, ap_snap.backend, ap_snap.state]
            if ap_snap.current_time is not None and ap_snap.duration:
                a_parts.append(f"{fmt_duration(ap_snap.current_time)} / {fmt_duration(ap_snap.duration)}")
            elif ap_snap.current_time is not None:
                a_parts.append(fmt_duration(ap_snap.current_time))
            a_attr = (self.a("ok") if ap_snap.state == "PLAYING"
                      else self.a("err") if ap_snap.state == "Error"
                      else self.a("warn") if (
                          ap_snap.state in ("PAUSED", "LOADING")
                          or ap_snap.state.startswith("Pre-buffering")
                      )
                      else curses.A_NORMAL)
            put(scr, y, 4, ell("  ·  ".join(a_parts), w - 6), a_attr)
            y += 1
            if ap_snap.error:
                put(scr, y, 4, ell(ap_snap.error, w - 6), self.a("err"))
                y += 1
        elif vlc_snap is not None:
            if h >= 28:
                y += 1
            put(scr, y, 2, "VLC PLAYER", self.a("title"))
            try:
                scr.hline(y, 13, curses.ACS_HLINE, max(0, w - 15))
            except curses.error:
                pass
            y += 1
            if vlc_snap.minimized and vlc_snap.state == "PAUSED":
                v_state_lbl = "PAUSED · HIDDEN"
            elif vlc_snap.minimized:
                v_state_lbl = f"{vlc_snap.state} · HIDDEN"
            elif vlc_snap.state == "PLAYING" and vlc_snap.fullscreen:
                v_state_lbl = "PLAYING · FULLSCREEN"
            else:
                v_state_lbl = vlc_snap.state
            v_parts = ["VLC", v_state_lbl]
            if vlc_snap.current_time is not None and vlc_snap.duration:
                v_parts.append(f"{fmt_duration(vlc_snap.current_time)} / {fmt_duration(vlc_snap.duration)}")
            elif vlc_snap.current_time is not None:
                v_parts.append(fmt_duration(vlc_snap.current_time))
            if vlc_snap.volume is not None:
                v_parts.append(f"Vol {int(round(vlc_snap.volume * 100))}%")
            v_attr = (self.a("ok") if (vlc_snap.state == "PLAYING" and not vlc_snap.minimized)
                      else self.a("err") if vlc_snap.state == "Error"
                      else self.a("warn") if (vlc_snap.minimized or vlc_snap.state in ("PAUSED", "Stopped", "Starting"))
                      else curses.A_NORMAL)
            put(scr, y, 4, ell("  ·  ".join(v_parts), w - 6), v_attr)
            y += 1
            if y < h - 4:
                if (vlc_snap.minimized
                        or vlc_snap.state in ("PAUSED", "Stopped")
                        or (vlc_snap.kiosk_mode and not vlc_snap.fullscreen and vlc_snap.state != "Starting")):
                    put(scr, y, 4, ell(" ▶  Resume in VLC Fullscreen  [ Enter / f ] ", w - 6), self.a("bar"))
                    y += 1
                elif vlc_snap.kiosk_mode and vlc_snap.fullscreen:
                    put(scr, y, 4, ell("Esc in VLC pauses & returns here  ·  press f to focus VLC", w - 6),
                        self.a("dim"))
                    y += 1
            if vlc_snap.error:
                put(scr, y, 4, ell(vlc_snap.error, w - 6), self.a("err"))
                y += 1

        # Disk buffer telemetry
        snap = server.buffer_snapshot()
        if snap is not None:
            has_player_panel = (cast_snap is not None or ap_snap is not None or vlc_snap is not None)
            if h >= (31 if has_player_panel else 27):
                y += 1
            put(scr, y, 2, "DISK BUFFER", self.a("title"))
            try:
                scr.hline(y, 14, curses.ACS_HLINE, max(0, w - 16))
            except curses.error:
                pass
            y += 1
            bbar_w = 20
            bfilled = min(bbar_w, int(round(snap.progress * bbar_w))) if snap.progress > 0 else 0
            bbar = "█" * bfilled + "░" * (bbar_w - bfilled)
            pct_s = f"{int(round(snap.progress * 100)):>3}%"
            if snap.buffered_secs is not None and snap.total_secs is not None:
                detail = (f"{fmt_duration(snap.buffered_secs)} / {fmt_duration(snap.total_secs)}"
                          f"  ·  {fmt_bytes(snap.disk_bytes)} on disk")
            elif snap.total_bytes is not None:
                detail = f"{fmt_bytes(snap.buffered_bytes)} / {fmt_bytes(snap.total_bytes)} on disk"
            elif snap.buffered_secs is not None:
                detail = f"{fmt_duration(snap.buffered_secs)}  ·  {fmt_bytes(snap.disk_bytes)} on disk"
            else:
                detail = f"{fmt_bytes(snap.disk_bytes)} on disk"
            put(scr, y, 4, ell(f"Progress  [{bbar}]  {pct_s}   {detail}", w - 6),
                self.a("ok") if snap.state == "Complete" else curses.A_NORMAL)
            y += 1
            st_parts = [snap.state + (f" at {fmt_rate(snap.download_bps)}"
                                      if snap.state in ("Buffering", "Encoding") else "")]
            if snap.ahead_secs is not None:
                st_parts.append(f"+{fmt_duration(snap.ahead_secs)} ahead")
            elif snap.ahead_bytes is not None:
                st_parts.append(f"+{fmt_bytes(snap.ahead_bytes)} ahead")
            if snap.eta_secs is not None and snap.eta_secs >= 1:
                st_parts.append(f"ETA {fmt_duration(snap.eta_secs)}")
            total_req = snap.hits + snap.misses
            if total_req > 0:
                st_parts.append(f"Hits {int(round(snap.hits * 100 / total_req))}%")
            st_attr = (self.a("ok") if snap.state == "Complete"
                       else self.a("warn") if any(k in snap.state for k in ("Paused", "Error", "Waiting"))
                       else curses.A_NORMAL)
            put(scr, y, 4, ell("Status    " + "  ·  ".join(st_parts), w - 6), st_attr)
            y += 1

        # Live bitrate tracker
        if snap is None or h >= 28:
            y += 1
        put(scr, y, 2, "LIVE BITRATE", self.a("title"))
        try:
            scr.hline(y, 15, curses.ACS_HLINE, max(0, w - 17))
        except curses.error:
            pass
        y += 1
        hist_len = max(10, min(40, w - 6 - LABEL_W))
        now_bps, avg_bps, peak_bps, hist = server.stats.bitrate_snapshot(hist_len)
        if s.video_codec != "direct":
            target = s.video_bitrate + (s.audio_bitrate if s.audio_codec != "direct" else 640_000)
            ref_bps = max(int(target * 1.15), peak_bps, 1_000_000)
        else:
            ref_bps = max(peak_bps, 10_000_000)
        bar_w = 16
        filled = min(bar_w, int(round((now_bps / ref_bps) * bar_w))) if now_bps > 0 else 0
        bar = "█" * filled + "░" * (bar_w - filled)
        rate_line = (f"Now {fmt_rate(now_bps):>10}  [{bar}]  "
                     f"Avg {fmt_rate(avg_bps):>10}   Peak {fmt_rate(peak_bps):>10}")
        put(scr, y, 4, ell(rate_line, w - 6), self.a("ok") if now_bps > 0 else self.a("dim"))
        y += 1
        if h >= (30 if snap is not None else 25):
            put(scr, y, 4, f"Trend ({hist_len}s)", self.a("dim"))
            put(scr, y, 6 + LABEL_W, ell(make_sparkline(hist, hist_len), w - 8 - LABEL_W),
                self.a("title"))
            y += 1

        clients, active, requests, sent = server.stats.snapshot()
        uptime = fmt_duration(time.monotonic() - server.started_at)
        put(scr, y, 4, ell(f"Clients {clients}   Open {active}   Requests {requests}"
                           f"   Sent {fmt_bytes(sent)}   Uptime {uptime}", w - 6), curses.A_BOLD)
        y += 2
        put(scr, y, 2, "ACTIVITY", self.a("title"))
        try:
            scr.hline(y, 11, curses.ACS_HLINE, max(0, w - 13))
        except curses.error:
            pass
        y += 1
        log_h = h - 2 - y
        if log_h > 0:
            for i, line in enumerate(list(logs)[-log_h:]):
                attr = self.a("warn") if ("WARNING" in line or " error:" in line) else 0
                put(scr, y + i, 2, ell(line, w - 4), attr)
        try:
            scr.hline(h - 2, 0, curses.ACS_HLINE, w)
        except curses.error:
            pass
        if vlc_snap is not None:
            if vlc_snap.minimized or vlc_snap.state in ("PAUSED", "Stopped"):
                footer = "Enter/f fullscreen resume   Space play/pause   ←→ ±15s   e edit   ? shortcuts   q stop"
            else:
                footer = "f fullscreen   Space play/pause   ←→ ±15s   +- vol   e edit   ? shortcuts   q stop"
        elif cast_snap is not None or ap_snap is not None:
            footer = "Space play/pause   ←→ ±15s   +- vol   e edit   ? shortcuts   q stop"
        else:
            footer = "e edit   ? shortcuts   q stop"
        put(scr, h - 1, 1, ell(footer, w - 2), self.a("dim"))
        scr.noutrefresh()
        curses.doupdate()

    # ---------------------------------------------------------------- presets
    def _pick_preset(self, title):
        if not self.store.presets:
            self.alert("No presets", 'No presets saved yet. Use "Save current settings as a '
                                     f'preset…" or edit {self.store.path}.', "warn")
            return None
        width = max(len(p.name) for p in self.store.presets)
        opts = [f"{p.name.ljust(width)}   {p.describe()}" + ("  ★" if p.name == self.store.default else "")
                for p in self.store.presets]
        i = self.pick(title, opts)
        return None if i is None else self.store.presets[i]

    def presets_menu(self):
        while True:
            default = self.store.default
            opts = ["Load a preset…", "Save current settings as a preset…", "Delete a preset…",
                    f"Startup default: {default or 'none'}  (change…)",
                    f"Reload {self.store.path.name} from disk", "Back"]
            i = self.pick(f"Presets - {self.store.path}", opts)
            if i is None or i == 5:
                return
            try:
                if i == 0:
                    preset = self._pick_preset("Load preset")
                    if preset:
                        preset.apply(self.settings)
                        if preset.video_codec != "direct":
                            self._resolution_customized = True
                            self._pending_cli_resolution = False
                        self.flash(f'Loaded preset "{preset.name}".', "ok")
                        self._apply_mode_constraints(announce=True)
                        return
                elif i == 1:
                    name = self.prompt_text("Save preset", "",
                                            "Name for these settings (codecs, resolution, bitrates, HDR/SDR, port)",
                                            lambda t: None if t else "enter a name")
                    if name:
                        if self.store.get(name) and not self.confirm(
                                "Overwrite?", f'A preset named "{name}" exists. Replace it?'):
                            continue
                        self.store.upsert(Preset.from_settings(name, self.settings))
                        self.flash(f'Saved preset "{name}" to {self.store.path}', "ok")
                elif i == 2:
                    preset = self._pick_preset("Delete preset")
                    if preset and self.confirm("Delete preset", f'Delete "{preset.name}"?'):
                        self.store.delete(preset.name)
                        self.flash(f'Deleted preset "{preset.name}".', "ok")
                elif i == 3:
                    names = ["(none)"] + [p.name for p in self.store.presets]
                    cur = names.index(default) if default in names else 0
                    j = self.pick(f"Preset applied when {APP_NAME} starts", names, cur)
                    if j is not None:
                        self.store.set_default(None if j == 0 else names[j])
                        self.flash(f"Startup default: {self.store.default or 'none'}", "ok")
                elif i == 4:
                    self.store.load()
                    if self.store.warnings:
                        self.flash("presets.json: " + "; ".join(self.store.warnings), "warn")
                    else:
                        self.flash(f"Reloaded {len(self.store.presets)} presets.", "ok")
            except OSError as e:
                self.alert("Couldn't save presets", str(e))

    # ---------------------------------------------------------------- uninstall
    def uninstall_flow(self):
        if not is_installed():
            self.alert("Not installed", f"{APP_NAME} isn't installed. Install it with:\n"
                                        f"  python3 {shlex.quote(str(Path(__file__).resolve()))} --install", "warn")
            return None
        if not self.confirm("Uninstall",
                            f"Remove the '{APP_NAME}' command ({LAUNCHER}) and its directory ({APP_DIR})?"):
            return None
        keep = not self.confirm("Saved presets & settings",
                                f"Also delete your saved presets, server URL and API key in {PRESETS_FILE}?\n"
                                f"(No keeps {PRESETS_FILE.name}.)")
        try:
            messages = uninstall(keep_presets=keep)
        except OSError as e:
            self.alert("Uninstall failed", str(e))
            return None
        return "exit:" + "\n".join(messages + [f"{APP_NAME} has been uninstalled."])


def run_tui(settings: StreamSettings, mode: str, store: PresetStore,
            cli_api_key: Optional[str] = None, cli_server_url: Optional[str] = None,
            cast_device: Optional[CastDevice] = None,
            airplay_device: Optional[AirPlayDevice] = None,
            cli_user: Optional[str] = None,
            resolution_explicit: bool = False) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("The interactive TUI needs a terminal. Pass a Jellyfin URL to run headless "
                 f"(see {APP_NAME} --help).")
    try:
        locale.setlocale(locale.LC_ALL, "")
    except locale.Error:
        pass
    os.environ.setdefault("ESCDELAY", "25")
    try:
        message = curses.wrapper(
            lambda scr: TUI(scr, settings, mode, store, cli_api_key, cli_server_url,
                            cast_device=cast_device, airplay_device=airplay_device,
                            cli_user=cli_user,
                            resolution_explicit=resolution_explicit).run()
        )
    except curses.error as e:
        sys.exit(f"Couldn't start the TUI ({e}). Check $TERM, or pass a URL to run headless.")
    except KeyboardInterrupt:
        message = None
    if message:
        print(message)


# ==========================================================================
# Headless / CLI
# ==========================================================================
def require_api_key(cli_api_key: Optional[str], store: PresetStore, raw_url: str = "") -> str:
    key = (cli_api_key or "").strip() or store.api_key or (extract_url_api_key(raw_url) if raw_url else "")
    if not key:
        sys.exit(
            f"Error: No Jellyfin API key configured. Set one in the TUI "
            f"(Settings → Jellyfin API key…), run '{APP_NAME} --set-api-key KEY', "
            f"or pass --api-key KEY."
        )
    return key


def require_server_url(cli_server: Optional[str], store: PresetStore) -> str:
    srv = (cli_server or "").strip() or store.server_url
    if not srv:
        sys.exit(
            f"Error: No Jellyfin server URL configured. Set one in the TUI "
            f"(Settings → Jellyfin server…), run '{APP_NAME} --set-server URL', "
            f"or pass --server URL."
        )
    return srv


def cli_search(base_url: str, api_key: str, query: str) -> None:
    try:
        results = search_jellyfin(base_url, api_key, query)
    except Exception as e:
        sys.exit(f"Error: {e}")
    if not results:
        print(f'No results found for "{query}" on {base_url}.')
        return
    print(f'Search results for "{query}" on {base_url} ({len(results)}):\n')
    for r in results:
        dur = fmt_runtime_ticks(r.runtime_ticks)
        dur_str = f"  ({dur})" if dur else ""
        badge = f"[{r.item_type}]"
        if r.is_series:
            print(f"  {badge:<10} {r.display_title()}  [open TUI to browse seasons/episodes]")
        elif r.is_playlist:
            print(f"  {badge:<10} {r.display_title()}  [open TUI to browse playlist items]")
        else:
            print(f"  {badge:<10} {r.display_title()}{dur_str}")
            print(f"             {base_url}/Items/{r.item_id}/Download")


def print_tracks(parsed, api_key: str) -> None:
    try:
        info = fetch_item_info(*parsed, api_key)
    except Exception as e:
        sys.exit(f"Error: {e}")
    print(info.name)
    if info.video:
        print(f"Video: {info.video.describe()}")
    print("\nAudio tracks (use --audio-track INDEX):")
    if not info.audio:
        print("  (none)")
    for t in info.audio:
        print(f"  {t.index:>3}  {t.label}" + ("  (default)" if t.index == info.default_audio else ""))
    print("\nSubtitle tracks (use --subtitle-track INDEX):")
    if not info.subtitles:
        print("  (none)")
    for t in info.subtitles:
        print(f"  {t.index:>3}  {t.label}" + ("  (default)" if t.index == info.default_subtitle else ""))


def list_presets(store: PresetStore) -> None:
    for warning in store.warnings:
        print(f"Warning: {warning}")
    suffix = "" if store.path.exists() else "  (not created yet - showing built-in presets)"
    print(f"Presets file    : {store.path}{suffix}")
    print(f"Jellyfin server : {store.server_url or '(not set)'}")
    key_status = mask_api_key(store.api_key) if store.api_key else "(not set)"
    print(f"Jellyfin API key: {key_status}")
    user_status = (store.user_name or store.user_id) if store.user_id else "(auto)"
    print(f"Jellyfin user   : {user_status}\n")
    if not store.presets:
        print("  (none)")
        return
    width = max(len(p.name) for p in store.presets)
    for p in store.presets:
        mark = "*" if p.name == store.default else " "
        print(f"  {mark} {p.name.ljust(width)}   {p.describe()}")
    print('\n  * = applied at startup ("default" in presets.json)')


def cli_cast_scan() -> None:
    print("Scanning local network for Google Cast devices...")
    devices = discover_cast_devices(timeout=3.0)
    if not devices:
        print("No Google Cast devices found.")
        print("Tip: you can also connect directly with --cast-device IP (port defaults to 8009).")
        return
    print(f"\nFound {len(devices)} Google Cast device(s):\n")
    for d in devices:
        print(f"  - {d.display_label()}")


def cli_airplay_scan() -> None:
    print("Scanning local network for AirPlay devices...")
    devices = discover_airplay_devices(timeout=3.0)
    pyatv_note = ("pyatv installed (AirPlay 2 transient auth + --airplay-pair available)"
                  if has_pyatv()
                  else "pyatv not installed (AirPlay 1 direct + Safari; run 'pip3 install pyatv' for AirPlay 2)")
    if not devices:
        print("No AirPlay devices found.")
        print(f"Note: {pyatv_note}.")
        print("Tip: you can also connect directly with --airplay-device IP (port defaults to 7000).")
        return
    print(f"\nFound {len(devices)} AirPlay device(s):\n")
    for d in devices:
        print(f"  - {d.display_label()}")
    print(f"\nBackend: {pyatv_note}")
    if has_pyatv():
        print(f"Tip: pair a PIN-protected device with: {APP_NAME} --airplay-pair NAME_OR_IP")


def cli_airplay_pair(spec: str, store: PresetStore) -> None:
    raw = (spec or "").strip()
    if not raw or raw.lower() == "safari":
        sys.exit("Error: --airplay-pair requires a device name or IP address (not 'safari').")
    if not has_pyatv():
        sys.exit("Error: pyatv is required for AirPlay 2 pairing. Install it with:\n"
                 "  pip3 install pyatv")
    try:
        device = resolve_airplay_device(raw)
    except ValueError as e:
        sys.exit(f"Error: {e}")
    if device is None:
        sys.exit("Error: --airplay-pair requires a device name or IP address (not 'safari').")
    print(f"Pairing with {device.display_label()}...")

    def _prompt_pin() -> Optional[str]:
        try:
            entered = input("Enter the 4-digit AirPlay PIN shown on the device "
                            "(leave empty to cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        return entered or None

    ok, msg = pair_airplay_pyatv(device, store, _prompt_pin)
    print(msg)
    if not ok:
        sys.exit(1)


def run_headless(mode: str, parsed, settings: StreamSettings, store: PresetStore,
                 api_key: str, cast_device: Optional[CastDevice] = None,
                 airplay_device: Optional[AirPlayDevice] = None,
                 cli_user: Optional[str] = None,
                 resume_from_jellyfin: bool = False,
                 start_at_secs: Optional[float] = None,
                 subtitle_explicit: bool = False,
                 resolution_explicit: bool = False) -> None:
    for warning in store.warnings:
        print(f"Warning (presets.json): {warning}", file=sys.stderr)
    if mode == "vlc" and not find_vlc_binary():
        sys.exit("Error: VLC not found in /Applications/VLC.app (or on PATH). "
                 "Install VLC or use --mode url.")
    base_url, item_id = parsed
    pref_user = (cli_user or "").strip() or store.user_id
    pref_uname = (cli_user or "").strip() or store.user_name
    uid, uname = resolve_user_profile(base_url, api_key, preferred_user=pref_user,
                                      preferred_name=pref_uname)
    info = None
    try:
        info = fetch_item_info(base_url, item_id, api_key, user_id=uid or "")
    except Exception:
        pass
    settings = replace(settings)
    if not resolution_explicit and info and info.video:
        auto_res = resolution_for_video(
            info.video, mode_constraints(mode, cast_device)["resolutions"]
        )
        if auto_res:
            settings.resolution = auto_res
    if not subtitle_explicit and settings.subtitle_index is None and info and info.default_subtitle is not None:
        settings.subtitle_index = info.default_subtitle
    start_pos = 0.0
    if start_at_secs is not None:
        start_pos = max(0.0, float(start_at_secs))
    elif resume_from_jellyfin and info and info.resume_seconds >= 5.0:
        start_pos = info.resume_seconds
    src = JellyfinSource(
        base_url, item_id, settings, api_key,
        media_source_id=info.media_source_id if info else None,
        title=info.name if info else None,
        default_audio=info.default_audio if info else None,
        info=info,
        mode=mode,
        cast_device=cast_device,
        start_position_secs=start_pos,
    )
    if not src.is_reachable():
        print(f"Warning: can't reach {base_url} right now. Is Tailscale connected? Starting anyway...")

    stream_log = StreamLogSession()

    def log(message):
        sys.stderr.write(f"  {time.strftime('%H:%M:%S')}  {message}\n")
        stream_log.write(message)

    lid_guard = LidSleepGuard(log=log)
    if settings.allow_lid_close:
        if not is_macbook_with_lid():
            print("Note: --allow-lid-close ignored (this Mac does not have a built-in lid).",
                  file=sys.stderr)
        else:
            ok_lid, msg_lid = lid_guard.start()
            if not ok_lid:
                print(f"Warning: {msg_lid}", file=sys.stderr)

    ap_cred = (store.find_airplay_credential([airplay_device.device_id, airplay_device.host])
               if airplay_device else "")
    ap_creds = store.airplay_credentials_copy() if airplay_device else {}
    try:
        server = RelayServer(mode, src, log, cast_device=cast_device,
                             airplay_device=airplay_device, airplay_credential=ap_cred,
                             airplay_credentials=ap_creds,
                             start_position_secs=start_pos,
                             user_id=uid or "", user_name=uname)
    except OSError as e:
        lid_guard.stop()
        sys.exit(f"Error: can't listen on port {settings.port} ({e.strerror or e}). "
                 "Is another relay already running? Try --port.")
    except RuntimeError as e:
        lid_guard.stop()
        sys.exit(f"Error: {e}")
    container_lbl = mode_constraints(mode, cast_device)["container"]
    sub_desc_cli = "Off"
    if settings.subtitle_index is not None:
        sub_m_cli = subtitle_delivery_summary(
            settings, src.selected_subtitle_track(),
            mode, src.is_static_direct(),
            burned=src.subtitle_burned_in(),
            ass_remux=(server.ass_remux is not None),
        )
        sub_desc_cli = f"#{settings.subtitle_index} ({sub_m_cli})"
    stream_log.open(
        title=src.title or item_id,
        mode=mode,
        container=container_lbl,
        video=server.video_summary,
        audio=settings.audio_summary(),
        subtitles=sub_desc_cli,
        buffer_desc=settings.buffer_summary(),
        start_pos=start_pos,
        endpoints=server.endpoints(),
    )
    print(f"\nRelaying (Video: {server.video_summary} · Audio: {settings.audio_summary()}) "
          f"on port {settings.port}")
    if src.title:
        print(f"  Title            : {src.title}")
    print(f"  Container        : {container_lbl}")
    if src.video:
        print(f"  Source video     : {src.video.describe()}")
    print(f"  Buffer           : {settings.buffer_summary()}")
    if stream_log.path is not None:
        print(f"  Log file         : {stream_log.path}")
    if start_pos > 0:
        print(f"  Starting at      : {fmt_duration(start_pos)}")
    if settings.sync_progress:
        who = uname or uid or "auto"
        print(f"  Jellyfin sync    : On ({who})")
    else:
        print("  Jellyfin sync    : Off")
    if lid_guard.active:
        print("  Lid-closed sleep : Disabled (auto-restores on stop)")
    if mode == "cast" or (mode == "airplay" and airplay_device is not None):
        cp_label = ("— (Live proxy)" if settings.buffer_mode != "disk"
                    else fmt_cast_prebuffer(settings.cast_prebuffer_secs))
        label_name = "Cast pre-buffer" if mode == "cast" else "Pre-buffer delay"
        print(f"  {label_name:<17}: {cp_label}")
    if settings.audio_codec != "direct":
        _, ch_note = resolve_audio_channels(settings.audio_codec, settings.audio_channels)
        eff_ab = effective_audio_bitrate(settings.audio_codec, settings.audio_bitrate)
        if ch_note:
            print(f"Note: {ch_note}.", file=sys.stderr)
        if eff_ab < settings.audio_bitrate:
            print(f"Note: {AUDIO_CODEC_SHORT[settings.audio_codec]} bitrate capped to "
                  f"{fmt_kbps(eff_ab)} (requested {fmt_kbps(settings.audio_bitrate)}).",
                  file=sys.stderr)
    if server.session_dir:
        print(f"  Cache            : {server.session_dir}")
    if settings.audio_index is not None:
        print(f"  Audio track      : #{settings.audio_index}")
    if settings.subtitle_index is not None:
        sub_mode = subtitle_delivery_summary(
            settings, src.selected_subtitle_track(),
            mode, src.is_static_direct(),
            burned=src.subtitle_burned_in(),
            ass_remux=(server.ass_remux is not None),
        )
        print(f"  Subtitle track   : #{settings.subtitle_index} ({sub_mode})")
    print()
    for label, url in server.endpoints():
        print(f"  {label:<17}: {url}")
    if mode == "vlc":
        print("\n  Opening stream directly in VLC...")
    elif mode == "airplay":
        if airplay_device is not None:
            print(f"\n  Sending HLS stream via AirPlay to {airplay_device.display_label()}...")
        else:
            print("\n  Safari is opening the player - click the AirPlay icon (or 'AirPlay to TV') "
                  "and pick your TV.")
    elif mode == "cast" and cast_device is not None:
        print(f"\n  Casting HLS stream to {cast_device.display_label()}...")
    print("\nPress Ctrl+C to stop.\n", flush=True)
    server.start()
    try:
        while server.thread.is_alive():
            server.thread.join(0.5)
    except KeyboardInterrupt:
        print("\nStopping transcodes on Jellyfin...")
    finally:
        final_pos, _ = server.estimated_playback_position()
        sync_msg = server.stop()
        stream_log.close(
            reason="stopped",
            duration_secs=time.monotonic() - server.started_at,
            bytes_sent=server.stats.bytes_sent,
            final_pos=final_pos,
            sync_msg=sync_msg,
        )
        if sync_msg:
            print(f"{sync_msg}.")
        if lid_guard.stop():
            print("MacBook lid-closed sleep restored.")
        if settings.buffer_mode == "disk":
            print("Session cache deleted.")
        print("Stopped.")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Relay a Jellyfin video via URL, direct VLC playback, AirPlay, or Google Cast.",
        epilog="Run without arguments for the full-screen TUI.")
    p.add_argument("url", nargs="?", help="Jellyfin stream URL - runs headless (no TUI)")
    p.add_argument("--mode", choices=("url", "vlc", "airplay", "cast"), default=None,
                   help="streaming mode (default: url, or vlc/cast/airplay when target flag is set)")
    p.add_argument("--vlc", action="store_true",
                   help="open and play the stream directly in VLC (implies --mode vlc)")
    p.add_argument("--no-vlc-fullscreen", action="store_true",
                   help="open Direct VLC in a normal window instead of seamless fullscreen mode")
    p.add_argument("--cast-device", metavar="NAME_OR_IP",
                   help="Google Cast device name or IP[:port] (implies --mode cast)")
    p.add_argument("--airplay-device", metavar="NAME_OR_IP",
                   help="AirPlay device name, IP[:port], or 'safari' (implies --mode airplay)")
    p.add_argument("--cast-prebuffer", type=_argtype(parse_cast_prebuffer), metavar="SECS",
                   help=f"seconds to buffer before direct Cast/AirPlay (default: {DEFAULT_CAST_PREBUFFER_SECS}; 0 = immediate)")
    p.add_argument("--preset", metavar="NAME", help="apply a saved preset (see --list-presets)")
    p.add_argument("--codec", type=_argtype(parse_codec),
                   help="direct, h264 or hevc (default: h264)")
    p.add_argument("--resolution", type=_argtype(parse_resolution), metavar="RES",
                   help="720p / 1080p / 1440p / 4K (default: auto from media, fallback 4K; ignored when --codec direct)")
    p.add_argument("--bitrate", type=_argtype(parse_video_bitrate), metavar="MBPS",
                   help="max video bitrate in Mbps (default: 5; ignored when --codec direct)")
    p.add_argument("--dynamic-range", type=_argtype(parse_dynamic_range), metavar="RANGE",
                   help="sdr or hdr (default: sdr; hdr requires --codec direct)")
    p.add_argument("--audio-codec", type=_argtype(parse_audio_codec),
                   help="direct, aac, ac3, eac3, opus or mp3 (default: aac)")
    p.add_argument("--audio-channels", type=_argtype(parse_audio_channels), metavar="LAYOUT",
                   help="2.0, 2.1, 2.2, 5.1, 5.2, 7.1 or 7.2 (default: 2.0; ignored when --audio-codec direct)")
    p.add_argument("--audio-bitrate", type=_argtype(parse_audio_bitrate), metavar="KBPS",
                   help="audio bitrate in kbps, 64-1536 (default: 192; ignored when --audio-codec direct)")
    p.add_argument("--port", type=_argtype(parse_port), help="listen port (default: 8080)")
    p.add_argument("--buffer", type=_argtype(parse_buffer_mode), metavar="MODE",
                   help="disk (download ahead to ~/.jellyfin-relay/cache, default) or live")
    p.add_argument("--no-buffer", action="store_true",
                   help="disable disk buffer (same as --buffer live)")
    p.add_argument("--buffer-ahead", type=_argtype(parse_buffer_ahead), metavar="MINS",
                   help="0 = full video (default)")
    p.add_argument("--download-limit", type=_argtype(parse_download_limit), metavar="MBPS",
                   help="0 = unlimited (default)")
    p.add_argument("--allow-lid-close", "--lid-awake", dest="allow_lid_close",
                   action="store_true", default=None,
                   help="keep a MacBook awake with the lid closed while streaming (prompts once for sudo; auto-restores)")
    p.add_argument("--no-sync-progress", action="store_true",
                   help="do not report playback timestamps or watched status back to Jellyfin")
    p.add_argument("--resume", action="store_true",
                   help="start headless playback from Jellyfin's saved resume timestamp (if any)")
    p.add_argument("--start-at", type=_argtype(parse_timestamp), metavar="TIME",
                   help="start headless playback at SS, MM:SS, or HH:MM:SS")
    p.add_argument("--audio-track", type=int, metavar="INDEX",
                   help="audio stream index (see --tracks)")
    p.add_argument("--subtitle-track", type=int, metavar="INDEX",
                   help="subtitle stream index (see --tracks; -1 for off)")
    p.add_argument("--subtitle-mode", type=_argtype(parse_subtitle_mode), metavar="MODE",
                   help="auto (default: burn in ASS/SSA & image subs only when transcoding), soft, or burn")
    p.add_argument("--server", type=_argtype(parse_server_url), metavar="URL",
                   help="Jellyfin server URL for this run (overrides saved server)")
    p.add_argument("--api-key", type=_argtype(parse_api_key), metavar="KEY",
                   help="Jellyfin API key for this run (overrides saved key)")
    p.add_argument("--user", metavar="NAME_OR_ID",
                   help="Jellyfin user name or ID for progress/watched sync (overrides saved user)")
    g = p.add_argument_group("management")
    g.add_argument("--cast-scan", action="store_true",
                   help="scan the local network for Google Cast devices and exit")
    g.add_argument("--airplay-scan", action="store_true",
                   help="scan the local network for AirPlay devices and exit")
    g.add_argument("--airplay-pair", metavar="NAME_OR_IP",
                   help="pair with an AirPlay 2 device via pyatv and save credentials")
    g.add_argument("--search", metavar="QUERY",
                   help="search your Jellyfin library and exit")
    g.add_argument("--set-server", type=_argtype(parse_server_url), metavar="URL",
                   help=f"save your Jellyfin server URL to {PRESETS_FILE} and exit")
    g.add_argument("--set-api-key", type=_argtype(parse_api_key), metavar="KEY",
                   help=f"save your Jellyfin API key to {PRESETS_FILE} and exit")
    g.add_argument("--set-user", metavar="NAME_OR_ID",
                   help=f"save your Jellyfin user profile to {PRESETS_FILE} (pass '' or 'auto' to clear)")
    g.add_argument("--tracks", action="store_true", help="list the URL's audio/subtitle tracks and exit")
    g.add_argument("--list-presets", action="store_true",
                   help="show saved presets, server URL & API key status and exit")
    g.add_argument("--logs", action="store_true",
                   help=f"list saved past stream activity logs ({LOGS_DIR}) and exit")
    g.add_argument("--show-log", nargs="?", const=1, type=int, metavar="N",
                   help="print saved stream log #N (1 = most recent) and exit")
    g.add_argument("--clear-logs", action="store_true",
                   help="delete all saved stream activity logs and exit")
    g.add_argument("--install", action="store_true",
                   help=f"install as the '{APP_NAME}' command in {APP_DIR}")
    g.add_argument("--uninstall", action="store_true", help="remove the installed command")
    g.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation (uninstall)")
    g.add_argument("--keep-presets", action="store_true",
                   help="keep presets.json (presets, server URL & API key) when uninstalling")
    g.add_argument("--version", action="version", version=f"{APP_NAME} {VERSION}")
    return p


def main() -> None:
    def _signal_to_interrupt(signum, frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, _signal_to_interrupt)
        except (OSError, ValueError):
            pass

    args = build_parser().parse_args()
    if args.install:
        install()
        return
    if args.uninstall:
        cli_uninstall(args.yes, args.keep_presets)
        return
    if args.cast_scan:
        cli_cast_scan()
        return
    if args.airplay_scan:
        cli_airplay_scan()
        return
    store = PresetStore()
    if args.airplay_pair is not None:
        cli_airplay_pair(args.airplay_pair, store)
        return
    if args.set_server is not None:
        store.set_server_url(args.set_server)
        if store.server_url:
            print(f"Saved Jellyfin server ({store.server_url}) to {store.path}")
        else:
            print(f"Cleared Jellyfin server URL in {store.path}")
        return
    if args.set_api_key is not None:
        store.set_api_key(args.set_api_key)
        if store.api_key:
            print(f"Saved Jellyfin API key ({mask_api_key(store.api_key)}) to {store.path}")
        else:
            print(f"Cleared Jellyfin API key in {store.path}")
        return
    if args.set_user is not None:
        raw_u = args.set_user.strip()
        if not raw_u or raw_u.lower() == "auto":
            store.set_user("", "")
            print(f"Cleared saved Jellyfin user (auto) in {store.path}")
            return
        srv = (args.server or "").strip() or store.server_url
        key = (args.api_key or "").strip() or store.api_key
        if srv and key:
            users = list_jellyfin_users(srv, key)
            if users:
                hit = find_jellyfin_user(users, raw_u)
                if not hit:
                    avail = ", ".join(u.name for u in users)
                    sys.exit(f'Error: no Jellyfin user matching "{raw_u}". Available users: {avail}')
                store.set_user(hit.user_id, hit.name)
                print(f"Saved Jellyfin user ({hit.name}, id={hit.user_id}) to {store.path}")
                return
        store.set_user(raw_u, raw_u)
        print(f"Saved Jellyfin user ({raw_u}) to {store.path}")
        return
    if args.list_presets:
        list_presets(store)
        return
    if args.logs:
        files = list_stream_logs()
        if not files:
            print(f"No saved stream logs yet ({LOGS_DIR}).")
        else:
            print(f"Saved stream logs ({len(files)}/{MAX_STREAM_LOGS}) in {LOGS_DIR}:")
            for idx, fp in enumerate(files, 1):
                print(f"  {idx:>2}. {parse_stream_log_summary(fp)}")
                print(f"      {fp}")
        return
    if args.show_log is not None:
        files = list_stream_logs()
        if not files:
            sys.exit(f"Error: no saved stream logs yet ({LOGS_DIR}).")
        n = int(args.show_log)
        if n < 1 or n > len(files):
            sys.exit(f"Error: log #{n} not found (1..{len(files)} available; see --logs).")
        print(files[n - 1].read_text(encoding="utf-8", errors="replace"), end="")
        return
    if args.clear_logs:
        removed = clear_stream_logs()
        print(f"Cleared {removed} saved stream log(s) from {LOGS_DIR}.")
        return
    if args.search is not None:
        srv = require_server_url(args.server, store)
        api_key = require_api_key(args.api_key, store)
        cli_search(srv, api_key, args.search)
        return

    settings = StreamSettings()
    preset = store.get(args.preset) if args.preset else store.get(store.default)
    if args.preset and not preset:
        sys.exit(f'Error: no preset named "{args.preset}". See: {APP_NAME} --list-presets')
    if preset:
        preset.apply(settings)
    for attr, value in (("video_codec", args.codec), ("resolution", args.resolution),
                        ("video_bitrate", args.bitrate), ("dynamic_range", args.dynamic_range),
                        ("audio_codec", args.audio_codec),
                        ("audio_channels", args.audio_channels),
                        ("audio_bitrate", args.audio_bitrate),
                        ("port", args.port), ("buffer_mode", args.buffer),
                        ("buffer_ahead_mins", args.buffer_ahead),
                        ("cast_prebuffer_secs", args.cast_prebuffer),
                        ("download_limit_bps", args.download_limit),
                        ("allow_lid_close", args.allow_lid_close),
                        ("subtitle_mode", args.subtitle_mode),
                        ("audio_index", args.audio_track)):
        if value is not None:
            setattr(settings, attr, value)
    subtitle_explicit = args.subtitle_track is not None
    if args.subtitle_track is not None:
        settings.subtitle_index = None if args.subtitle_track < 0 else args.subtitle_track
    if args.no_buffer:
        settings.buffer_mode = "live"
    if args.no_sync_progress:
        settings.sync_progress = False
    if args.no_vlc_fullscreen:
        settings.vlc_fullscreen = False
    if not ALLOW_LOCAL_HDR_TRANSCODE and settings.dynamic_range == "hdr" and settings.video_codec != "direct":
        if args.dynamic_range == "hdr":
            print("Note: HDR transcoding is currently disabled; using Jellyfin SDR tonemapping "
                  "(use --codec direct to preserve HDR).", file=sys.stderr)
        settings.dynamic_range = "sdr"

    mode = args.mode or (
        "vlc" if args.vlc else ("cast" if args.cast_device else ("airplay" if args.airplay_device else "url"))
    )
    resolution_explicit = (args.resolution is not None or args.preset is not None)

    if args.tracks or args.url:
        if not args.url:
            sys.exit("Error: --tracks needs a Jellyfin URL.")
        parsed = parse_jellyfin_url(args.url)
        if not parsed:
            sys.exit("Error: Could not extract a Jellyfin Item ID from that URL.")
        api_key = require_api_key(args.api_key, store, args.url)
        if args.tracks:
            print_tracks(parsed, api_key)
        else:
            cast_dev = None
            airplay_dev = None
            if mode == "cast":
                try:
                    cast_dev = resolve_cast_device(args.cast_device)
                except ValueError as e:
                    sys.exit(f"Error: {e}")
            elif mode == "airplay" and args.airplay_device:
                try:
                    airplay_dev = resolve_airplay_device(args.airplay_device)
                except ValueError as e:
                    sys.exit(f"Error: {e}")
            for note in sanitize_settings_for_mode(settings, mode, cast_dev):
                print(f"Note: {note}.", file=sys.stderr)
            run_headless(mode, parsed, settings, store, api_key,
                         cast_device=cast_dev, airplay_device=airplay_dev,
                         cli_user=args.user,
                         resume_from_jellyfin=args.resume,
                         start_at_secs=args.start_at,
                         subtitle_explicit=subtitle_explicit,
                         resolution_explicit=resolution_explicit)
        return
    cast_dev = None
    airplay_dev = None
    if args.cast_device:
        try:
            cast_dev = resolve_cast_device(args.cast_device)
        except ValueError as e:
            sys.exit(f"Error: {e}")
    if args.airplay_device:
        try:
            airplay_dev = resolve_airplay_device(args.airplay_device)
        except ValueError as e:
            sys.exit(f"Error: {e}")
    for note in sanitize_settings_for_mode(settings, mode, cast_dev):
        print(f"Note: {note}.", file=sys.stderr)
    run_tui(settings, mode, store, args.api_key, args.server,
            cast_device=cast_dev, airplay_device=airplay_dev,
            cli_user=args.user,
            resolution_explicit=resolution_explicit)


if __name__ == "__main__":
    main()

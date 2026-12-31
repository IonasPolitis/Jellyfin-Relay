# Jellyfin Relay

A zero-dependency Python terminal app and HTTP relay for streaming a single Jellyfin video from a Tailnet to a TV or media player that cannot run Tailscale — over your local LAN URL (VLC / TV web browser), directly in local VLC, via AirPlay on macOS, or via Google Cast (Chromecast / Google TV).

## Features

- **Full-screen curses TUI & headless CLI** — run `jellyfin-relay` for the interactive interface or pass a URL and flags for scripting.
- **Direct VLC playback (`--vlc` / `--mode vlc`)** — launches local VLC directly on loopback (`127.0.0.1`, no URL copying or LAN IP required) with media title metadata (`--meta-title`), exact resume (`--start-time`), live status & position tracking via VLC's localhost HTTP interface, terminal remote controls (`Space` play/pause, `←`/`→` ±15 s, `+`/`-` volume, `v` reopen), and automatic cleanup on stop or episode switch.
- **Google Cast (Chromecast / Google TV)** — zero-dependency pure-stdlib CASTV2 TLS client with macOS `/usr/bin/dns-sd` discovery, manual IP fallback, 20-second disk pre-buffer delay (`--cast-prebuffer SECS`), lowercase official `fmp4`/`ts`/`mpeg2_ts` wire hints, CORS-enabled HLS relay, sidecar WebVTT subtitles, live playback state, and remote controls (`Space` play/pause, `←`/`→` seek ±15 s, `+`/`-` volume, `m` mute, `g` switch/cast on the fly).
- **Terminal AirPlay (direct or Safari)** — zero-dependency `_airplay._tcp` discovery (`--airplay-scan`) with access-control badges, pure-stdlib AirPlay 1 HTTP control (`POST /play`, `/rate`, `/scrub`, `/stop`, `/playback-info` plist), optional `pip3 install pyatv` for AirPlay 2 with automatic HAP transient auth (working around `pyatv 0.18.0`'s `play_url` credential bug), `~/.pyatv.conf` loading, `--airplay-pair` / TUI Pair & Re-pair (saved in `presets.json`), and instant Safari AirPlay fallback (`o`). Note: when targeting a macOS AirPlay Receiver, set **System Settings → General → AirDrop & Handoff → AirPlay Receiver → Allow AirPlay for** to **Anyone on the same network** (no password); macOS `"Current User"` mode only allows Apple's private same-Apple-ID auth (use Safari `o`).
- **Mode-aware codec restrictions** — enforces known receiver limits automatically in Google Cast and AirPlay modes (keeping URL and Direct VLC modes unrestricted).
- **Built-in Jellyfin library search, playlists & Web UI URL parsing** — paste a stream/download/Web UI/playlist URL or search your server for movies, shows, episodes, and playlists directly.
- **Live stream editing & resume** — press `e` (settings & tracks editor), `a` (audio track), or `t` (subtitles) straight from the `● STREAMING` screen to restart the stream seamlessly at the current playback position across Google Cast, AirPlay, Direct VLC, Safari/browser (auto-reloads), and HLS.
- **Jellyfin-timestamped "Next Episode" pop-up, queue navigation & track preservation** — reads Jellyfin 10.10+ `/MediaSegments/{itemId}` `Outro` markers (falling back to Credits/Outro chapters, then runtime) and prompts when an episode or playlist item reaches the outro, with `n`/`N` (next/previous across seasons & series) and `l` (season/series or playlist browser) strictly for TV episodes and playlists — never standalone movies. Switching episodes preserves all stream settings and smart-matches your selected audio & subtitle tracks (by language, forced flag, codec, and label — even when stream indices shift between episodes; keeping subtitles Off if you had them Off).
- **MacBook lid-closed sleep prevention (`w` / `--allow-lid-close`)** — automatically shown only on MacBooks with a lid; prompts once for `sudo` and runs a crash-safe root watchdog (`pmset -a disablesleep 1`) so you can close the lid without interrupting streaming, and automatically restores normal lid sleep (`pmset -a disablesleep 0`) when streaming stops, quits, or even if the process exits unexpectedly. Toggleable before streaming (`Lid-closed awake` / `w`), live while streaming (`w` or inside `e`), or saved in presets (`allow_lid_close`).
- **Disk-backed download-ahead buffer** — buffers media to disk (`~/.jellyfin-relay/cache`, auto-cleaned on exit) with configurable look-ahead and download rate limits, plus a live proxy mode (`--no-buffer` / `--buffer live`).
- **Transcoding & Direct playback** — supports `direct`, `h264`, and `hevc` video (`720p`, `1080p`, `1440p`, `4K`), `direct`, `aac`, `ac3`, `eac3`, `opus`, and `mp3` audio (`2.0`, `2.1`, `2.2`, `5.1`, `5.2`, `7.1`, `7.2` layouts; note standard codecs carry a single `.1` LFE track split by dual-sub AVRs, AC-3/E-AC-3 cap at 5.1, MP3 is stereo-only, and Opus promotes 2.1 to 5.1 to keep LFE), and SDR/HDR dynamic range selection (default `sdr`; local Mac HDR transcoding is currently disabled pending performance improvements).
- **Audio & subtitle track selection** — inspect and choose tracks before starting playback.
- **Live playback telemetry** — bitrate sparkline, buffer ETA, quick actions (`e` edit/resume, `a` audio, `t` subtitles, `w` MacBook lid-awake, `c` copy URL, `v` open/reopen VLC, `o` open Safari), and `n`/`N`/`l` TV episode & playlist navigation.
- **VLC-friendly titles & macOS sleep prevention** — exposes media titles via an M3U wrapper/route (and `--meta-title` in Direct VLC mode), uses `caffeinate` on macOS to prevent idle sleep while relaying, and keeps HTTP/1.1 connections alive.
- **Saved presets & credentials** — store your Jellyfin server URL, API key, and custom presets in `~/.jellyfin-relay/presets.json`.

## Requirements

- macOS (AirPlay, `dns-sd` Cast discovery, and `caffeinate` are macOS-specific; URL relay mode and manual `--cast-device IP` work anywhere with Python 3)
- Python 3.10+ (standard library only — no `pip` packages required)
- Optional: `ffmpeg` / `ffprobe` for running the automated test suite

## Installation

Install `jellyfin-relay` into `~/.jellyfin-relay/` with a launcher at `~/.local/bin/jellyfin-relay`:

```sh
python3 "jellyfin-relay.py" --install
```

Make sure `~/.local/bin` is on your `PATH`. To uninstall:

```sh
jellyfin-relay --uninstall
```

Add `--keep-presets` to preserve `~/.jellyfin-relay/presets.json`, or `-y` / `--yes` to skip confirmation prompts.

## Configuration

Save your Jellyfin server URL and API key locally:

```sh
jellyfin-relay --set-server "https://jellyfin.example.com"
jellyfin-relay --set-api-key "YOUR_JELLYFIN_API_KEY"
```

You can also copy [`presets.example.json`](presets.example.json) to `~/.jellyfin-relay/presets.json` and customize the presets and default profile. Inspect your current configuration with:

```sh
jellyfin-relay --list-presets
```

## Usage

Launch the full-screen TUI:

```sh
jellyfin-relay
```

Run headless against a Jellyfin URL:

```sh
jellyfin-relay "https://jellyfin.example.com/Items/<ITEM_ID>/Download" --preset "1080p - 8 Mbps"
```

Open and play directly in VLC (headless):

```sh
jellyfin-relay --vlc "https://jellyfin.example.com/Items/<ITEM_ID>/Download"
```

Cast directly to a Chromecast / Google TV (headless):

```sh
jellyfin-relay --cast-scan / --airplay-scan # (For either Google Cast or AirPlay)
jellyfin-relay "https://jellyfin.example.com/Items/<ITEM_ID>/Download" --cast-device "Living Room TV"
```

### Receiver Compatibility Limits

| Mode | Video | Resolution | HDR | Audio Codecs | Channels | Direct HLS Audio |
| --- | --- | --- | --- | --- | --- | --- |
| **URL / VLC** | `direct`, `h264`, `hevc` | `720p–4K` | Direct only | `direct`, `aac`, `ac3`, `eac3`, `opus`, `mp3` | `2.0–7.2` | `aac,ac3,eac3,opus,alac,mp3` |
| **Google Cast (Modern / Ultra / Google TV)** | `direct`, `h264`, `hevc` (fMP4) | `720p–4K` | Direct only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | `aac,ac3,eac3` |
| **Google Cast (Chromecast HD)** | `direct`, `h264`, `hevc` (fMP4) | `720p–1080p` | Direct only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | `aac,ac3,eac3` |
| **Google Cast (Legacy 1st–3rd Gen)** | `h264` only | `720p–1080p` | SDR only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | `aac,ac3,eac3` |
| **AirPlay (Safari / Apple TV / TVs)** | `direct`, `h264`, `hevc` | `720p–4K` | Direct only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | `aac,ac3,eac3,alac` |

### CLI Options

| Flag | Description |
| --- | --- |
| `--mode {url,vlc,airplay,cast}` | Streaming mode (default: `url`, or `vlc`/`cast`/`airplay` when target flag is set) |
| `--vlc` | Open and play the stream directly in local VLC (implies `--mode vlc`) |
| `--cast-device NAME_OR_IP` | Google Cast device name or `IP[:port]` (implies `--mode cast`) |
| `--airplay-device NAME_OR_IP` | AirPlay device name, `IP[:port]`, or `safari` (implies `--mode airplay`) |
| `--cast-prebuffer SECS` | Seconds to buffer on disk before direct Cast/AirPlay (default: `20`; `0` = immediate) |
| `--preset NAME` | Apply a saved preset (see `--list-presets`) |
| `--codec CODEC` | `direct`, `h264`, or `hevc` (default: `h264`) |
| `--resolution RES` | `720p`, `1080p`, `1440p`, or `4K` (default: `4K`; ignored for `--codec direct`) |
| `--bitrate MBPS` | Max video bitrate in Mbps (default: `5`; ignored for `--codec direct`) |
| `--dynamic-range RANGE` | `sdr` or `hdr` (default: `sdr`; `hdr` requires `--codec direct`) |
| `--audio-codec CODEC` | `direct`, `aac`, `ac3`, `eac3`, `opus`, or `mp3` (default: `aac`) |
| `--audio-channels LAYOUT` | `2.0`, `2.1`, `2.2`, `5.1`, `5.2`, `7.1`, or `7.2` (default: `2.0`; ignored for `--audio-codec direct`) |
| `--audio-bitrate KBPS` | Audio bitrate in kbps, `64–1536` (default: `192`, auto-capped per codec; ignored for `--audio-codec direct`) |
| `--port PORT` | Listen port (default: `8080`) |
| `--buffer MODE` | `disk` (download ahead, default) or `live` |
| `--no-buffer` | Disable disk buffer (same as `--buffer live`) |
| `--buffer-ahead MINS` | Buffer look-ahead in minutes (`0` = full video, default) |
| `--download-limit MBPS` | Upstream download cap in Mbps (`0` = unlimited, default) |
| `--allow-lid-close`, `--lid-awake` | Keep a MacBook awake with the lid closed while streaming (prompts once for `sudo`; auto-restores) |
| `--audio-track INDEX` | Audio stream index (see `--tracks`) |
| `--subtitle-track INDEX` | Subtitle stream index (see `--tracks`) |
| `--server URL` | Jellyfin server URL for this run (overrides saved server) |
| `--api-key KEY` | Jellyfin API key for this run (overrides saved key) |

### Management Flags

| Flag | Description |
| --- | --- |
| `--cast-scan` | Scan the local network for Google Cast devices and exit |
| `--airplay-scan` | Scan the local network for AirPlay devices and exit |
| `--airplay-pair NAME_OR_IP` | Pair with an AirPlay 2 device via `pyatv` and save credentials |
| `--search QUERY` | Search your Jellyfin library and exit |
| `--tracks` | List the URL's audio and subtitle tracks and exit |
| `--list-presets` | Show saved presets, server URL, and API key status |
| `--set-server URL` | Save your Jellyfin server URL to `presets.json` |
| `--set-api-key KEY` | Save your Jellyfin API key to `presets.json` |
| `--install` | Install as the `jellyfin-relay` command in `~/.jellyfin-relay` |
| `--uninstall` | Remove the installed command (`-y`/`--yes`, `--keep-presets`) |
| `--version` | Show version and exit |

## Repository Layout

```text
Jellyfin Relay/
├── jellyfin-relay.py       # Single-file stdlib application
├── presets.example.json    # Sanitized presets template
├── README.md
├── .gitignore
└── tests/
    ├── mock_jellyfin_v2.py # Local mock Jellyfin server
    └── test_v2.py          # Automated end-to-end test suite
```

## Running Tests

The test suite runs entirely against a local mock server and temporary `HOME` directories — it never contacts your real Jellyfin server or modifies `~/.jellyfin-relay/presets.json`.

```sh
python3 tests/test_v2.py
```

Generated test artifacts (`tests/mock.log`, `tests/sample_*.mkv`) are ignored by `.gitignore`.

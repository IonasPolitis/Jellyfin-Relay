# Jellyfin Relay

A zero-dependency Python terminal app and local HTTP relay for streaming a single Jellyfin video from a Tailnet to devices that cannot run Tailscale — via a local LAN URL (VLC or a TV web browser), directly in local VLC, via AirPlay on macOS, or via Google Cast (Chromecast / Google TV).

- **Single-file, standard-library Python** — no `pip` packages required (optional `pyatv` enables direct AirPlay 2).
- **Interactive TUI & headless CLI** — run `jellyfin-relay` for the full-screen curses interface, or pass a URL and flags for scripting.
- **Built for real living-room playback** — disk-backed download-ahead buffering, live settings/track changes with position resume, Jellyfin Outro pop-ups, two-way watch progress sync, and crash-safe MacBook lid-closed streaming.

## Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [TUI Keyboard Shortcuts](#tui-keyboard-shortcuts)
- [Receiver Compatibility Limits](#receiver-compatibility-limits)
- [CLI Options](#cli-options)
- [Repository Layout](#repository-layout)
- [Running Tests](#running-tests)
- [License](#license)

## Features

### Streaming Modes

- **URL Proxy (`--mode url`, default)** — serves a local LAN URL for a TV web browser, VLC, or other players (`mpv`, `IINA`, `Kodi`). Returns a titled M3U playlist (`#PLAYLIST` / `#EXTINF`) pointing to the untouched original **MKV** (`/media/<Title>.mkv` via `DiskFileBuffer` or live `static=true`) for Direct Play, or to 100% server-side Jellyfin **HLS VOD** (`/Videos/<id>/master.m3u8` via `DiskHlsBuffer` or live proxy) for transcoded streams so seeking, rewinding, and pausing work reliably, while keeping a lazy HLS web player (`/` / `/player`) ready for TV browsers with a VLC-URL fallback on decode errors.
- **Direct VLC (`--vlc` / `--mode vlc`)** — launches local VLC straight against loopback (`127.0.0.1`, no URL copying or LAN IP required) in **seamless fullscreen mode** by default (`--fullscreen` with instant non-Spaces macOS borderless fullscreen, `--macosx-continue-playback=2`, and `--no-macosx-recentitems`): exiting fullscreen (`Esc`) automatically pauses and hides VLC back to your terminal so it never stays open underneath (playback EOF also auto-hides VLC to reveal the Next Episode prompt), while pressing **`Enter`** or **`f`** (`[ Enter / f ] Resume in VLC Fullscreen`) brings VLC straight back into fullscreen and resumes playback. In Disk Buffer mode, transcoded streams pre-buffer `9 s` onto Mac SSD before launching VLC so even the very first pause and resume are instant. Also supports `--meta-title`, `--start-time` resume, live HTTP status/position polling, terminal remote controls, automatic shutdown on stop/episode switch, and windowed mode via `VLC fullscreen: Off` / `--no-vlc-fullscreen` / `"vlc_fullscreen": false`.
- **Google Cast (`--mode cast` / `--cast-device`)** — pure-stdlib CASTV2 TLS client with macOS `/usr/bin/dns-sd` discovery (`--cast-scan`), manual `IP[:port]` fallback, configurable disk pre-buffer delay (default `20 s`), CORS-enabled HLS relay (using `ts` for H.264/AAC stereo and `fmp4` for HEVC, Direct, HDR, E-AC-3, or surround audio), sidecar WebVTT text subtitles (both Direct and transcoded video), live playback state, and remote controls.
- **AirPlay (`--mode airplay` / `--airplay-device`)** — macOS `_airplay._tcp` discovery (`--airplay-scan`) with receiver access-control badges, pure-stdlib AirPlay 1 HTTP control, optional `pyatv` AirPlay 2 support (with automatic HAP transient authentication for open receivers, `~/.pyatv.conf` loading, and `--airplay-pair` / TUI pairing saved in `presets.json`), and instant Safari AirPlay fallback (`o`).
  - *macOS AirPlay Receiver tip:* set **System Settings → General → AirDrop & Handoff → AirPlay Receiver → Allow AirPlay for** to **Anyone on the same network** (no password). macOS's `"Current User"` setting only accepts Apple's private same-Apple-ID authentication; use Safari (`o`) instead for that mode.

### Jellyfin Integration

- **Library search, playlists & flexible URLs** — search movies, TV series (drilling into seasons/episodes), episodes, and playlists right from the TUI or `--search`. Pasted URLs support Jellyfin Copy Stream URLs (`/Items/<id>/Download`, `/Videos/<id>/...`), Web UI browser URLs (`#!/details?id=<uuid>`), and Playlist URLs (`/Playlists/<id>/...`).
- **Two-way watch progress sync & mark watched** — in exact-tracking modes (`cast`, `airplay`, `vlc`, browser player), automatically saves `PlaybackPositionTicks` every `30 s` and on stop/quit (ignoring positions under `30 s`, or `min(30 s, max(5 s, 5% of runtime))` on short clips) and marks items watched when finished, at Jellyfin's Outro/Credits marker, at `≥ 90%` runtime, or when advancing via the **Next Episode** pop-up.
  - Supports Jellyfin 10.9–10.11+ (`/UserItems/{id}/UserData`, `/UserPlayedItems/{id}`) with automatic fallback to legacy `/Users/{uid}/...` endpoints.
  - External URL-mode players do not report their playhead, so auto-sync never overwrites Jellyfin with prefetched buffer offsets — press `j` while streaming to save a timestamp or mark watched manually.
  - Select your target **Jellyfin user** profile under **Settings** (or `--set-user` / `--user`) so watch history updates the right account, and choose **Resume from Jellyfin** whenever an item already has a saved resume point (`--resume` / `--start-at` in headless mode).
- **Outro-timed "Next Episode" pop-up & queue navigation** — reads Jellyfin 10.10+ `/MediaSegments/{itemId}` `Outro` markers (falling back to Credits/Outro chapters, then runtime) and prompts when an episode or playlist item reaches the outro. Supports `n`/`N` (next/previous across seasons and series) and `l` (season/series or playlist browser) strictly for TV episodes and playlists — never standalone movies.
- **Episode track & settings preservation** — switching episodes keeps all stream settings and smart-matches your selected audio and subtitle tracks (by language, forced flag, codec, and label, even if stream indices shift; keeping subtitles Off if you turned them Off).
- **Automatic default track selection** — when loading a movie or episode, both the audio track and subtitle track automatically default to Jellyfin's/the file's default track (marked `★` in the TUI and `(default)` in `--tracks`; subtitles stay Off when no default subtitle is marked). Pass `--subtitle-track -1` in headless mode to disable a default subtitle track explicitly.
- **Smart soft & styled subtitles (`Subtitle mode`: Auto / Soft / Burn-in)** — preserves original container track names (`Title` + `DisplayTitle`) in the TUI, `--tracks`, VLC `--sub-description`, HLS `NAME="..."`, and Google Cast metadata, with **100% server-side transcoding and zero client-side FFmpeg/MKV remuxing**:
  - **Direct Play (Direct Video + Direct Audio in URL / Direct VLC)** streams the untouched original **MKV** (`static=true` via `DiskFileBuffer` or live proxy) with real `Duration`, `Cues`, exact `Content-Length`, all embedded text, ASS/SSA, and bitmap tracks + font attachments intact, and full native seeking/rewinding/pausing.
  - **Transcoded streams in Direct VLC** route video and audio through Jellyfin's server-side **HLS VOD** (`master.m3u8` with `#EXT-X-PLAYLIST-TYPE:VOD` + `#EXT-X-ENDLIST` via `DiskHlsBuffer` or live proxy) for exact upfront duration, instant SSD-cached rewinding, and clean pause/resume. `DiskHlsBuffer` streams active segments progressively as bytes arrive; in Disk Buffer mode, Direct VLC pre-buffers `9 s` of initial segments onto Mac SSD before launch (showing live `Pre-buffering` progress in the TUI) and passes `--adaptive-maxbuffer 6000` and `--network-caching 300` so VLC fills its buffer from SSD immediately and even the first pause and resume are instant. Soft text and ASS/SSA subtitles request HLS with `subtitleMethod=Drop` and pass Jellyfin's external subtitle (`Stream.ass`/`.srt`/`.vtt` saved as `sub.<lang>.<ext>`) via VLC's native `--sub-file` and `--sub-description`, plus any MKV font attachments downloaded in parallel into `~/.jellyfin-relay/cache/fonts/` (while `DiskHlsBuffer` briefly pauses prefetch during cold font downloads before pre-buffering) and passed via VLC's native **`--ssa-fontsdir`** so `libass` renders full styled ASS/SSA + custom fonts with zero client remuxing. Image subtitles (PGS/VobSub) in Auto mode and any subtitle in Burn-in mode (`--subtitle-mode burn`) are burned in server-side via Jellyfin `subtitleMethod=Encode`.
  - **Transcoded streams in URL mode, AirPlay, and Google Cast** stream server-side **HLS VOD / MP4**: plain-text subtitles are delivered natively as soft WebVTT (HLS `#EXT-X-MEDIA:TYPE=SUBTITLES` on URL/AirPlay; CORS sidecar WebVTT with `?sub=sidecar` on Google Cast), while **Auto** (`--subtitle-mode auto`, default) burns in ASS/SSA and image subtitles server-side via Jellyfin (`subtitleMethod=Encode`) *when video is transcoded* so full libass styling, fonts, and bitmap overlays render faithfully. Switch to **Soft** (`--subtitle-mode soft`) to avoid burn-in everywhere (on URL/AirPlay/Cast, ASS styling is simplified to WebVTT and bitmap subs are dropped), or **Burn-in** (`--subtitle-mode burn`) to burn in every subtitle format whenever video is transcoded.

### Playback, Buffering & System

- **Live settings & track editing with resume** — press `e` (full editor), `a` (audio track), or `t` (subtitles) while streaming to adjust settings or tracks and restart seamlessly at the current playback position.
- **Disk-backed download-ahead buffer** — caches media temporarily under `~/.jellyfin-relay/cache` (requiring at least 1 GB free; session media caches are auto-deleted on exit, with dead-PID orphan cleanup on startup) for instant rewinds and pause buffering, with configurable look-ahead (`--buffer-ahead`) and rate limiting (`--download-limit`). Subtitle font attachments are kept in a bounded persistent LRU cache at `~/.jellyfin-relay/cache/fonts/` (`200 MB` / `25` items) so styled ASS subtitles reuse downloaded fonts across streams. Use `--no-buffer` / `--buffer live` to disable caching.
- **Direct Play & transcoding** — supports `direct`, `h264`, and `hevc` video (`720p`, `1080p`, `1440p`, `4K` — automatically matched to the loaded media's resolution and clamped to receiver limits, while still allowing manual downscaling), `direct`, `aac`, `ac3`, `eac3`, `opus`, and `mp3` audio, and layouts `2.0`, `2.1`, `2.2`, `5.1`, `5.2`, `7.1`, and `7.2`.
  - *Audio limits:* standard codecs carry a single `.1` LFE channel (dual-sub AVRs split `.1` for `.2` layouts); AC-3/E-AC-3 cap at `5.1` (with AC-3 capped at `640 kbps`); MP3 is stereo-only (`320 kbps` max); Opus promotes `2.1`/`2.2` to `5.1` to preserve LFE; AAC/E-AC-3/Opus cap at `1536 kbps`.
  - *Dynamic range:* defaults to `sdr` (tonemaps HDR sources to SDR). Native HDR preservation requires `video_codec: direct` + `dynamic_range: hdr` (local Mac HDR-to-HDR transcoding is currently disabled).
- **Live telemetry, Needed bandwidth & sleep prevention** — displays a live **Needed bandwidth** estimate in Stream settings (and the live `e` editor) that updates as you change stream or track settings, combining video bitrate, audio bitrate, container/HLS overhead (`MKV` / `fMP4 HLS` / `TS HLS`), Direct Play source metadata (avoiding audio double-counting), upfront ASS font downloads (or cached status), and a warning when `--download-limit` is below the sustained speed needed. Also displays buffer progress/ETA, live bitrate sparkline, active player status, and keeps HTTP/1.1 connections alive. Uses `caffeinate -i` on macOS to prevent idle sleep while relaying.
- **Persistent stream activity logs (`~/.jellyfin-relay/logs/`)** — saves every stream's header metadata, redacted Activity lines (API keys, tokens, Authorization headers, and VLC HTTP passwords stripped), parsed MKV header tracks from Jellyfin (codecs, languages, titles, `CodecPrivate` size, and attachment count), VLC's detected stream tracks from `/requests/status.json`, and end summary footer, automatically retaining the latest 20 streams. Browse logs right in the TUI (`L` or **Settings → Stream logs…**) or via CLI (`--logs`, `--show-log [N]`, `--clear-logs`).
- **MacBook lid-closed sleep prevention (`w` / `--allow-lid-close`)** — shown only on MacBooks with a built-in lid. Prompts once for `sudo` to launch a crash-safe root watchdog (`pmset -a disablesleep 1`) so you can shut the lid while streaming, and automatically restores normal lid sleep (`pmset -a disablesleep 0`) on stop, quit, or even unexpected termination (`SIGKILL` / terminal close). Leaves sleep untouched if it was already disabled externally before streaming began.

## Requirements

- **Python 3.10+** (standard library only — no `pip` packages required for core features)
- **macOS features:** AirPlay discovery/Safari AirPlay, `dns-sd` Cast discovery, `caffeinate`, MacBook lid-closed awake (`pmset` / `ioreg` / `sysctl` / `sudo`), clipboard copy (`pbcopy`), and `.app` launching (`open -a`). URL relay mode, manual `--cast-device IP`, and Direct VLC mode (when `vlc` is on `PATH`) work on other platforms.
- **Optional:**
  - `VLC` (`/Applications/VLC.app` on macOS or `vlc` on `PATH`) for Direct VLC mode (`--vlc`)
  - `pyatv` (`pip3 install pyatv`) for direct AirPlay 2 streaming and `--airplay-pair`
  - `ffmpeg`, `ffprobe`, `openssl`, and `pyatv` for running the full automated test suite

## Installation

Install into `~/.jellyfin-relay/` with a launcher at `~/.local/bin/jellyfin-relay`:

```sh
python3 jellyfin-relay.py --install
```

Make sure `~/.local/bin` is on your `PATH` (for example, `export PATH="$HOME/.local/bin:$PATH"` in `~/.zshrc`).

To uninstall:

```sh
jellyfin-relay --uninstall
```

Pass `--keep-presets` to preserve `~/.jellyfin-relay/presets.json`, or `-y` / `--yes` to skip confirmation prompts.

## Configuration

Save your Jellyfin server URL, API key, and (optionally) user profile to `~/.jellyfin-relay/presets.json`:

```sh
jellyfin-relay --set-server "https://jellyfin.example.com"
jellyfin-relay --set-api-key "YOUR_JELLYFIN_API_KEY"
jellyfin-relay --set-user "YourUsername"
```

Pass `--set-user auto` (or `""`) to revert to automatic user selection (first active admin). Inspect your saved configuration and presets with:

```sh
jellyfin-relay --list-presets
```

You can also copy [`presets.example.json`](presets.example.json) to `~/.jellyfin-relay/presets.json` and customize it. Note that `api_key` and paired `airplay_credentials` are stored locally in plaintext in `presets.json`.

**Top-level `presets.json` keys:**
- `server_url`, `api_key` — Jellyfin connection details
- `user_id`, `user_name` — optional saved Jellyfin profile for watch-state sync
- `default` — preset name applied automatically at startup (or `null`)
- `airplay_credentials` — map of paired AirPlay 2 device credentials (managed automatically)
- `presets` — array of preset objects supporting: `name`, `video_codec`, `resolution`, `video_bitrate_mbps`, `dynamic_range`, `audio_codec`, `audio_channels`, `audio_bitrate_kbps`, `port`, `buffer`, `buffer_ahead_mins`, `download_limit_mbps`, `cast_prebuffer_secs`, `allow_lid_close`, `sync_progress`, `subtitle_mode`, and `vlc_fullscreen`

## Usage

Launch the full-screen TUI:

```sh
jellyfin-relay
```

Run headless against a Jellyfin URL (accepts stream/download URLs, Web UI URLs, or playlist URLs):

```sh
jellyfin-relay "https://jellyfin.example.com/Items/<ITEM_ID>/Download" --preset "1080p - 8 Mbps"
```

Resume directly from Jellyfin's saved timestamp or open straight in VLC:

```sh
jellyfin-relay "https://jellyfin.example.com/Items/<ITEM_ID>/Download" --vlc --resume
```

Discover and target Google Cast or AirPlay devices:

```sh
jellyfin-relay --cast-scan
jellyfin-relay "https://jellyfin.example.com/Items/<ITEM_ID>/Download" --cast-device "Living Room TV"

jellyfin-relay --airplay-scan
jellyfin-relay --airplay-pair "Apple TV"
jellyfin-relay "https://jellyfin.example.com/Items/<ITEM_ID>/Download" --airplay-device "Apple TV"
```

## TUI Keyboard Shortcuts

The bottom bar stays minimal on both screens; press **`?`** (or **`F1`**) at any time to open the full scrollable shortcuts pop-up.

### Home Screen

| Keys | Action |
| --- | --- |
| `↑` / `↓` / `j` / `Tab` | Move between rows |
| `←` / `→` / `h` / `l` | Cycle value on the selected row |
| `Enter` / `Space` | Open picker or edit field |
| `u` / `/` | Stream menu (search, paste URL, queue) / Direct Jellyfin search |
| `n` / `N` | Next / previous episode or playlist item |
| `m` | Cycle streaming mode (`URL` / `VLC` / `AirPlay` / `Cast`) |
| `g` / `r` | Select Google Cast / AirPlay target |
| `a` / `t` | Pick audio track / subtitles |
| `d` / `b` / `w` | Toggle HDR/SDR / Buffer mode / MacBook lid-closed awake (`w` on MacBooks only) |
| `p` / `k` / `L` | Open Presets menu / Set Jellyfin API key / View saved past stream logs |
| `s` / `?` / `q` | Start streaming / Show shortcuts pop-up / Quit |

### Streaming Screen (`● STREAMING`)

| Keys | Action |
| --- | --- |
| `Enter` / `f` | Resume & focus VLC in fullscreen (Direct VLC) |
| `Space` / `p` | Play / Pause (Cast / AirPlay / Direct VLC) |
| `←` / `→` | Seek backward / forward 15 s (Cast / AirPlay / Direct VLC) |
| `+` / `-` | Volume up / down 10% (Cast / AirPlay / Direct VLC) |
| `m` | Mute / Unmute (Google Cast) |
| `e` | Edit stream settings & tracks (resumes at current position) |
| `a` / `t` | Quick-switch audio track / subtitles (resumes at current position) |
| `j` | Jellyfin sync menu (mark watched/unwatched, save timestamp, toggle auto-sync) |
| `w` | Toggle MacBook lid-closed awake (MacBooks only) |
| `n` / `N` / `l` | Next / previous / browse episodes or playlist items |
| `c` / `v` / `o` | Copy local URL / Open or reopen VLC / Open web player in Safari |
| `g` / `r` | Switch or disconnect Google Cast / AirPlay target |
| `?` / `q` / `s` | Show shortcuts pop-up / Stop streaming and return to Home |

## Receiver Compatibility Limits

Unsupported settings in Google Cast and AirPlay modes are automatically adjusted to safe values (for example, `opus`/`mp3` → `aac`, `7.1` → `5.1`, `7.2` → `5.2`, `2.1`/`2.2` → `2.0`, and legacy Chromecast `hevc`/`direct`/`4K`/`hdr` → `h264`/`1080p`/`sdr`).

| Mode | Container | Video | Resolution | HDR | Audio Codecs | Channels | Soft Subtitles |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Direct VLC** | **MKV** *(Direct)* / **HLS VOD** *(Transcode)* | `direct`, `h264`, `hevc` | `720p–4K` | Direct only | `direct`, `aac`, `ac3`, `eac3`, `opus`, `mp3` | `2.0–7.2` | Direct MKV (all tracks+fonts), HLS VOD + `--sub-file`/`--ssa-fontsdir` soft ASS+fonts/SRT/VTT, or burn-in |
| **URL Proxy** | **MKV** *(Direct)* / **HLS VOD** *(Transcode)* | `direct`, `h264`, `hevc` | `720p–4K` | Direct only | `direct`, `aac`, `ac3`, `eac3`, `opus`, `mp3` | `2.0–7.2` | Direct MKV (all tracks+fonts); Transcode HLS VOD WebVTT or server-side ASS/bitmap burn-in |
| **Google Cast (Modern / Ultra / Google TV)** | **MP4 / HLS** | `direct`, `h264`, `hevc` | `720p–4K` | Direct only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | WebVTT sidecar (ASS/bitmap: burn-in recommended) |
| **Google Cast (Chromecast HD)** | **MP4 / HLS** | `direct`, `h264`, `hevc` | `720p–1080p` | Direct only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | WebVTT sidecar (ASS/bitmap: burn-in recommended) |
| **Google Cast (Legacy 1st–3rd Gen)** | **MP4 / HLS** | `h264` only | `720p–1080p` | SDR only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | WebVTT sidecar (ASS/bitmap: burn-in recommended) |
| **AirPlay (Safari / Apple TV / TVs)** | **MP4 / HLS** | `direct`, `h264`, `hevc` | `720p–4K` | Direct only | `direct`, `aac`, `ac3`, `eac3` | `2.0`, `5.1`, `5.2` | HLS WebVTT (ASS/bitmap: burn-in recommended) |

## CLI Options

### Streaming Options

| Flag | Description |
| --- | --- |
| `--mode {url,vlc,airplay,cast}` | Streaming mode (default: `url`, or `vlc`/`cast`/`airplay` when a target flag is set) |
| `--vlc` | Open and play directly in local VLC (implies `--mode vlc`) |
| `--no-vlc-fullscreen` | Open Direct VLC in a normal window instead of seamless fullscreen mode |
| `--cast-device NAME_OR_IP` | Google Cast device name or `IP[:port]` (implies `--mode cast`) |
| `--airplay-device NAME_OR_IP` | AirPlay device name, `IP[:port]`, or `safari` (implies `--mode airplay`) |
| `--cast-prebuffer SECS` | Disk pre-buffer delay before direct Cast or AirPlay (default: `20`; `0` = immediate; `1–300`) |
| `--preset NAME` | Apply a saved preset (see `--list-presets`) |
| `--codec CODEC` | `direct`, `h264`, or `hevc` (default: `h264`) |
| `--resolution RES` | `720p`, `1080p`, `1440p`, or `4K` (default: auto-matched to source media, fallback `4K`; ignored for `--codec direct`) |
| `--bitrate MBPS` | Max video bitrate in Mbps, `0.5–120` (default: `5`; ignored for `--codec direct`) |
| `--dynamic-range RANGE` | `sdr` or `hdr` (default: `sdr`; `hdr` requires `--codec direct`) |
| `--audio-codec CODEC` | `direct`, `aac`, `ac3`, `eac3`, `opus`, or `mp3` (default: `aac`) |
| `--audio-channels LAYOUT` | `2.0`, `2.1`, `2.2`, `5.1`, `5.2`, `7.1`, or `7.2` (default: `2.0`; ignored for `--audio-codec direct`) |
| `--audio-bitrate KBPS` | Audio bitrate in kbps, `64–1536` (default: `192`, auto-capped per codec; ignored for `--audio-codec direct`) |
| `--port PORT` | Listen port, `1024–65535` (default: `8080`) |
| `--buffer MODE` | `disk` (download ahead, default) or `live` |
| `--no-buffer` | Disable disk buffer (same as `--buffer live`) |
| `--buffer-ahead MINS` | Buffer look-ahead in minutes (`0` = full video, default; `1–600`) |
| `--download-limit MBPS` | Upstream download cap in Mbps (`0` = unlimited, default; `0.5–500`) |
| `--allow-lid-close`, `--lid-awake` | Keep a MacBook awake with the lid closed while streaming (prompts once for `sudo`; auto-restores) |
| `--no-sync-progress` | Do not send playback timestamps or watched status back to Jellyfin |
| `--resume` | Start headless playback from Jellyfin's saved resume timestamp (if any) |
| `--start-at TIME` | Start headless playback at `SS`, `MM:SS`, or `HH:MM:SS` |
| `--audio-track INDEX` | Audio stream index (see `--tracks`) |
| `--subtitle-track INDEX` | Subtitle stream index (see `--tracks`; `-1` to keep subtitles off) |
| `--subtitle-mode MODE` | `auto` (default: soft ASS/SSA+fonts in Direct VLC, soft WebVTT elsewhere; burns in image subs — plus ASS/SSA on URL/AirPlay/Cast — when transcoding), `soft` (never burn in), or `burn` (burn in whenever transcoding) |
| `--server URL` | Jellyfin server URL for this run (overrides saved server) |
| `--api-key KEY` | Jellyfin API key for this run (overrides saved key) |
| `--user NAME_OR_ID` | Jellyfin user name or ID for progress/watched sync (overrides saved user) |

### Management Flags

| Flag | Description |
| --- | --- |
| `--cast-scan` | Scan the local network for Google Cast devices and exit |
| `--airplay-scan` | Scan the local network for AirPlay devices and exit |
| `--airplay-pair NAME_OR_IP` | Pair with an AirPlay 2 device via `pyatv` and save credentials |
| `--search QUERY` | Search your Jellyfin library and exit |
| `--tracks` | List the URL's audio and subtitle tracks and exit |
| `--list-presets` | Show saved presets, server URL, API key status, and Jellyfin user |
| `--logs` | List saved past stream activity logs (`~/.jellyfin-relay/logs/`, latest 20) and exit |
| `--show-log [N]` | Print saved stream log `#N` (`1` = most recent) and exit |
| `--clear-logs` | Delete all saved stream activity logs and exit |
| `--set-server URL` | Save your Jellyfin server URL to `presets.json` |
| `--set-api-key KEY` | Save your Jellyfin API key to `presets.json` |
| `--set-user NAME_OR_ID` | Save your Jellyfin user profile to `presets.json` (pass `""` or `auto` to clear) |
| `--install` | Install as the `jellyfin-relay` command in `~/.jellyfin-relay` |
| `--uninstall` | Remove the installed command (`-y`/`--yes`, `--keep-presets`) |
| `--version` | Show version and exit |

## Repository Layout

```text
Jellyfin-Relay/
├── jellyfin-relay.py       # Single-file stdlib application
├── presets.example.json    # Sanitized presets template
├── README.md
├── LICENSE                 # GNU General Public License v3.0
├── .gitignore
└── tests/
    ├── mock_jellyfin_v2.py # Local mock Jellyfin server
    └── test_v2.py          # Automated end-to-end test suite
```

## Running Tests

The test suite runs entirely against local mock servers and temporary `HOME` directories — it never contacts your real Jellyfin server, launches VLC/Safari, invokes real `sudo`/`pmset`, or modifies `~/.jellyfin-relay/presets.json`.

```sh
python3 tests/test_v2.py
```

Generated test artifacts (`tests/mock.log`, `tests/sample_*.mkv`) are ignored by `.gitignore`.

## License

Licensed under the [GNU General Public License v3.0](LICENSE).

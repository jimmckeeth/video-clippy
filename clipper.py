#!/usr/bin/env python3
import hashlib
import json
import mimetypes
import os
import random
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state.json"
SOURCE = ROOT / "bkw.mkv"
PLAYLIST = ROOT / "playlist.json"
PREVIEW_DIR = ROOT / "previews"
ASSET_DIR = PREVIEW_DIR / "bkw"
PROXY = ASSET_DIR / "proxy.mp4"
PROXY_LOG = ASSET_DIR / "proxy.log"
PROXY_PROCESS = None
THUMB_INTERVAL = 10
THUMB_DIR = ASSET_DIR / "thumbs"
THUMB_TMP_DIR = ASSET_DIR / "thumbs.tmp"
THUMB_LOG = ASSET_DIR / "thumbs.log"
THUMB_THREAD = None
THUMB_ERROR = None
THUMB_LOCK = threading.Lock()
KEYFRAMES = None
KEYFRAME_THREAD = None
KEYFRAME_ERROR = None
KEYFRAME_LOCK = threading.Lock()
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")


def relative_or_absolute(path):
    resolved = Path(path).expanduser().resolve()
    try:
        return resolved.relative_to(ROOT).as_posix()
    except ValueError:
        return str(resolved)


def resolve_project_path(value, default=None):
    if not value:
        if default is None:
            return None
        value = default
    path = Path(value).expanduser()
    if path.is_absolute():
        return path.resolve()
    return (ROOT / path).resolve()


def safe_asset_stem(path):
    return Path(path).stem or "video"


def configure_paths(source, playlist):
    global SOURCE, PLAYLIST, ASSET_DIR, PROXY, PROXY_LOG, THUMB_DIR, THUMB_TMP_DIR, THUMB_LOG
    SOURCE = Path(source).expanduser().resolve()
    PLAYLIST = Path(playlist).expanduser().resolve()
    ASSET_DIR = PREVIEW_DIR / safe_asset_stem(SOURCE)
    PROXY = ASSET_DIR / "proxy.mp4"
    PROXY_LOG = ASSET_DIR / "proxy.log"
    THUMB_DIR = ASSET_DIR / "thumbs"
    THUMB_TMP_DIR = ASSET_DIR / "thumbs.tmp"
    THUMB_LOG = ASSET_DIR / "thumbs.log"


def default_still_path():
    backgrounds = ROOT / "backgrounds"
    candidates = []
    for pattern in ("*.jpg", "*.jpeg", "*.png", "*.webp"):
        candidates.extend(backgrounds.glob(pattern))
    if not candidates:
        return ""
    return relative_or_absolute(random.choice(sorted(candidates)))


def normalize_playlist(playlist, source):
    if not isinstance(playlist, dict):
        playlist = {}
    playlist["source"] = relative_or_absolute(source)
    playlist.setdefault("output", "final.mkv")
    if not isinstance(playlist.get("items"), list):
        playlist["items"] = []
    if not playlist.get("default_still"):
        playlist["default_still"] = default_still_path()
    return playlist


def read_json_file(path):
    return json.loads(path.read_text())


def write_json_file(path, payload):
    path.write_text(json.dumps(payload, indent=2) + "\n")


def write_state(source, playlist):
    write_json_file(
        STATE,
        {
            "video": relative_or_absolute(source),
            "playlist": relative_or_absolute(playlist),
        },
    )


def video_playlist_path(source):
    return ROOT / f"{safe_asset_stem(source)}.playlist.json"


def load_or_create_playlist(playlist_path, source):
    if playlist_path.exists():
        playlist = read_json_file(playlist_path)
    else:
        playlist = {}
    playlist = normalize_playlist(playlist, source)
    write_json_file(playlist_path, playlist)
    return playlist


def state_selection():
    if not STATE.exists():
        return None
    try:
        state = read_json_file(STATE)
        source = resolve_project_path(state.get("video"))
        playlist = resolve_project_path(state.get("playlist"))
    except Exception:
        return None
    if source and playlist and source.exists() and playlist.exists():
        return source, playlist
    return None


def fallback_selection():
    playlist_path = ROOT / "playlist.json"
    if playlist_path.exists():
        try:
            playlist = read_json_file(playlist_path)
        except Exception:
            playlist = {}
    else:
        playlist = {}
    source = resolve_project_path(playlist.get("source"), "bkw.mkv")
    return source, playlist_path


def initialize(argv):
    if len(argv) > 2:
        raise SystemExit("Usage: python3 clipper.py [video]")
    if len(argv) == 2:
        source = resolve_project_path(argv[1])
        playlist_path = video_playlist_path(source)
    else:
        selection = state_selection() or fallback_selection()
        source, playlist_path = selection

    if not source.exists():
        raise SystemExit(f"Missing source file: {source}")
    configure_paths(source, playlist_path)
    load_or_create_playlist(PLAYLIST, SOURCE)
    write_state(SOURCE, PLAYLIST)


def run(cmd):
    return subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True, check=True)


def ffprobe_json(args):
    result = run([FFPROBE, "-v", "error", *args, "-of", "json", str(SOURCE)])
    return json.loads(result.stdout)


def source_duration_seconds():
    data = ffprobe_json(["-show_format"])
    return float(data.get("format", {}).get("duration", 0) or 0)


def frame_time(frame):
    for key in ("best_effort_timestamp_time", "pts_time", "pkt_pts_time"):
        value = frame.get(key)
        if value not in (None, "N/A"):
            try:
                return float(value)
            except ValueError:
                pass
    return None


def parse_duration(value):
    parts = value.split(":")
    if len(parts) != 3:
        return 0.0
    hours, minutes, seconds = parts
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def h264_encoder_args(bitrate="1400k"):
    encoders = run([FFMPEG, "-hide_banner", "-encoders"]).stdout
    if " libx264 " in encoders:
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
    if " libopenh264 " in encoders:
        return ["-c:v", "libopenh264", "-b:v", bitrate]
    raise RuntimeError("No software H.264 encoder found. Install an FFmpeg build with libx264 or libopenh264.")


def default_playlist():
    return normalize_playlist({}, SOURCE)


def load_playlist():
    if PLAYLIST.exists():
        playlist = normalize_playlist(json.loads(PLAYLIST.read_text()), SOURCE)
        write_json_file(PLAYLIST, playlist)
        return playlist
    return default_playlist()


def safe_name(value):
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:16]


def make_preview(start, end):
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    key = safe_name(f"{start}-{end}")
    output = ASSET_DIR / f"preview-{key}.mp4"
    if not output.exists():
        run(
            [
                FFMPEG,
                "-y",
                "-ss",
                start,
                "-to",
                end,
                "-i",
                str(SOURCE),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-dn",
                "-map_chapters",
                "-1",
                "-map_metadata",
                "-1",
                "-vf",
                "scale=960:-2",
                *h264_encoder_args(),
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                str(output),
            ]
        )
    return f"/previews/{output.relative_to(PREVIEW_DIR).as_posix()}"


def proxy_command():
    return [
        FFMPEG,
        "-y",
        "-i",
        str(SOURCE),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-dn",
        "-map_chapters",
        "-1",
        "-map_metadata",
        "-1",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-tag:v",
        "avc1",
        "-movflags",
        "+faststart",
        str(PROXY),
    ]


def start_proxy():
    global PROXY_PROCESS
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    if PROXY.exists():
        return proxy_status()
    if PROXY_PROCESS and PROXY_PROCESS.poll() is None:
        return proxy_status()
    with PROXY_LOG.open("w") as log:
        PROXY_PROCESS = subprocess.Popen(proxy_command(), cwd=ROOT, stdout=log, stderr=log, text=True)
    return proxy_status()


def proxy_status():
    progress = proxy_progress()
    if PROXY_PROCESS and PROXY_PROCESS.poll() is None:
        return {"state": "running", "url": None, **progress}
    if PROXY.exists() and PROXY.stat().st_size > 0:
        try:
            run([FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(PROXY)])
        except subprocess.CalledProcessError:
            PROXY.unlink(missing_ok=True)
            return {"state": "missing", "url": None, **progress}
        return {"state": "ready", "url": f"/previews/{PROXY.relative_to(PREVIEW_DIR).as_posix()}", **progress}
    if PROXY_PROCESS and PROXY_PROCESS.returncode not in (None, 0):
        tail = ""
        if PROXY_LOG.exists():
            tail = "\n".join(PROXY_LOG.read_text(errors="replace").splitlines()[-20:])
        return {"state": "error", "url": None, "error": tail or f"ffmpeg exited {PROXY_PROCESS.returncode}", **progress}
    return {"state": "missing", "url": None, **progress}


def proxy_progress():
    if not PROXY_LOG.exists():
        return {}
    text = PROXY_LOG.read_text(errors="replace")
    matches = re.findall(r"time=(\d+:\d+:\d+\.\d+).*?speed=\s*([0-9.]+)x", text, flags=re.S)
    if not matches:
        return {}
    time_text, speed_text = matches[-1]
    processed = parse_duration(time_text)
    duration = source_duration_seconds()
    percent = (processed / duration * 100) if duration else 0
    speed = float(speed_text)
    remaining = ((duration - processed) / speed) if speed > 0 and duration > processed else 0
    return {
        "processed": time_text,
        "percent": round(percent, 1),
        "speed": speed,
        "eta_seconds": round(remaining),
    }


def thumb_name(seconds):
    return f"thumb-{int(seconds):06d}.jpg"


def list_thumbnails():
    if not THUMB_DIR.exists():
        return []
    thumbs = []
    for path in sorted(THUMB_DIR.glob("thumb-*.jpg")):
        match = re.match(r"thumb-(\d+)\.jpg$", path.name)
        if match:
            thumbs.append({"time": int(match.group(1)), "url": f"/previews/{path.relative_to(PREVIEW_DIR).as_posix()}"})
    return thumbs


def expected_thumb_count(duration):
    if duration <= 0:
        return 0
    return max(1, int(duration // THUMB_INTERVAL))


def thumbnail_input():
    if PROXY.exists() and PROXY.stat().st_size > 0:
        return PROXY
    return SOURCE


def generate_thumbnails():
    global THUMB_ERROR
    try:
        ASSET_DIR.mkdir(parents=True, exist_ok=True)
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        if THUMB_TMP_DIR.exists():
            for path in THUMB_TMP_DIR.glob("*.jpg"):
                path.unlink()
        else:
            THUMB_TMP_DIR.mkdir()
        with THUMB_LOG.open("w") as log:
            subprocess.run(
                [
                    FFMPEG,
                    "-y",
                    "-i",
                    str(thumbnail_input()),
                    "-vf",
                    f"fps=1/{THUMB_INTERVAL},scale=320:-2",
                    "-q:v",
                    "4",
                    "-start_number",
                    "0",
                    str(THUMB_TMP_DIR / "thumb-%06d.jpg"),
                ],
                cwd=ROOT,
                stdout=log,
                stderr=log,
                text=True,
                check=True,
            )
        for index, path in enumerate(sorted(THUMB_TMP_DIR.glob("thumb-*.jpg"))):
            path.replace(THUMB_DIR / thumb_name(index * THUMB_INTERVAL))
        try:
            THUMB_TMP_DIR.rmdir()
        except OSError:
            pass
        with THUMB_LOCK:
            THUMB_ERROR = None
    except Exception as exc:
        tail = ""
        if THUMB_LOG.exists():
            tail = "\n".join(THUMB_LOG.read_text(errors="replace").splitlines()[-20:])
        with THUMB_LOCK:
            THUMB_ERROR = tail or str(exc)


def thumbs_status(start_if_needed=False):
    global THUMB_ERROR, THUMB_THREAD
    duration = source_duration_seconds()
    thumbs = list_thumbnails()
    running = THUMB_THREAD and THUMB_THREAD.is_alive()
    expected = expected_thumb_count(duration)
    complete = expected > 0 and len(thumbs) >= expected

    with THUMB_LOCK:
        error = THUMB_ERROR

    if start_if_needed and not running and not complete and not error:
        with THUMB_LOCK:
            THUMB_ERROR = None
        THUMB_THREAD = threading.Thread(target=generate_thumbnails, daemon=True)
        THUMB_THREAD.start()
        running = True
        error = None

    state = "running" if running else "ready" if complete else "error" if error else "missing"
    return {
        "state": state,
        "duration": duration,
        "interval": THUMB_INTERVAL,
        "expected": expected,
        "available": len(thumbs),
        "thumbs": thumbs,
        "error": error,
    }


def generate_keyframes():
    global KEYFRAME_ERROR, KEYFRAMES
    try:
        result = run(
            [
                FFPROBE,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-skip_frame",
                "nokey",
                "-show_frames",
                "-show_entries",
                "frame=best_effort_timestamp_time,pts_time,pkt_pts_time",
                "-of",
                "json",
                str(SOURCE),
            ]
        )
        data = json.loads(result.stdout)
        frames = []
        for frame in data.get("frames", []):
            seconds = frame_time(frame)
            if seconds is not None:
                frames.append(round(seconds, 6))
        frames = sorted(set(frames))
        with KEYFRAME_LOCK:
            KEYFRAMES = frames
            KEYFRAME_ERROR = None
    except Exception as exc:
        with KEYFRAME_LOCK:
            KEYFRAME_ERROR = str(exc)


def keyframe_status(start_if_needed=False):
    global KEYFRAME_THREAD, KEYFRAME_ERROR
    with KEYFRAME_LOCK:
        frames = KEYFRAMES
        error = KEYFRAME_ERROR
    running = KEYFRAME_THREAD and KEYFRAME_THREAD.is_alive()

    if start_if_needed and frames is None and not running and not error:
        with KEYFRAME_LOCK:
            KEYFRAME_ERROR = None
        KEYFRAME_THREAD = threading.Thread(target=generate_keyframes, daemon=True)
        KEYFRAME_THREAD.start()
        running = True
        error = None

    state = "running" if running else "ready" if frames is not None else "error" if error else "missing"
    return {
        "state": state,
        "duration": source_duration_seconds(),
        "count": len(frames or []),
        "keyframes": frames or [],
        "error": error,
    }


APP_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Clipper</title>
  <style>
    :root { color-scheme: dark; font-family: system-ui, sans-serif; background: #121417; color: #f2f4f7; }
    body { margin: 0; }
    main { max-width: 1180px; margin: 0 auto; padding: 20px; }
    h1 { font-size: 24px; margin: 0 0 14px; }
    h2 { font-size: 16px; margin: 20px 0 8px; }
    video { width: 100%; background: #050608; border-radius: 6px; aspect-ratio: 12 / 5; }
    button, input, select { font: inherit; }
    button { border: 1px solid #424957; background: #222833; color: #f2f4f7; border-radius: 6px; padding: 7px 10px; cursor: pointer; }
    button.primary { background: #2f6fed; border-color: #2f6fed; }
    input, select { border: 1px solid #424957; background: #171b22; color: #f2f4f7; border-radius: 6px; padding: 7px 9px; }
    input.clipTime { width: 116px; }
    table { width: 100%; border-collapse: collapse; margin-top: 8px; }
    th, td { border-bottom: 1px solid #2a303b; padding: 8px; text-align: left; vertical-align: middle; }
    th { color: #aab3c2; font-weight: 600; font-size: 13px; }
    .row { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin: 8px 0; }
    .clipRow { flex-wrap: nowrap; }
    .grow { flex: 1 1 220px; }
    .status { color: #aab3c2; min-height: 22px; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    .panel { margin-top: 14px; padding: 12px; border: 1px solid #2a303b; border-radius: 6px; background: #171b22; }
    .playerTools { display: grid; grid-template-columns: minmax(260px, 1fr) auto auto; gap: 12px; align-items: center; margin: 10px 0 8px; }
    .scrubWrap { position: relative; min-width: 0; }
    .scrubBar { position: relative; height: 14px; border-radius: 999px; background: #252c38; cursor: pointer; overflow: hidden; }
    .scrubProgress { position: absolute; inset: 0 auto 0 0; width: 0%; background: #2f6fed; }
    .keyMarker { position: absolute; top: 0; bottom: 0; width: 3px; transform: translateX(-50%); background: #f6c343; box-shadow: 0 0 0 1px #050608; }
    .keyMarker.next { background: #4ed6a3; }
    .thumbPreview { position: absolute; left: 0; bottom: 24px; width: 192px; transform: translateX(-50%); display: none; pointer-events: none; z-index: 5; }
    .thumbPreview img { display: block; width: 192px; border-radius: 6px; border: 1px solid #424957; background: #050608; }
    .thumbPreview .mono { display: inline-block; margin-top: 4px; padding: 2px 5px; border-radius: 4px; background: #050608; color: #f2f4f7; }
    .speedControl { display: flex; gap: 8px; align-items: center; color: #aab3c2; }
    .speedControl select { min-width: 88px; }
    .timeControl { display: flex; gap: 8px; align-items: center; color: #aab3c2; }
    .timeControl input { width: 136px; }
    .timeField { display: inline-flex; gap: 5px; align-items: center; }
    .timeField input { width: 116px; }
    button.tiny { padding: 7px 8px; min-width: 38px; }
    .keyframeReadout { color: #aab3c2; font-size: 13px; min-height: 18px; margin-top: -2px; }
    @media (max-width: 720px) {
      .playerTools { grid-template-columns: 1fr; }
      .clipRow { flex-wrap: wrap; }
      .thumbPreview { width: 160px; }
      .thumbPreview img { width: 160px; }
    }
  </style>
</head>
<body>
<main>
  <h1>Clipper</h1>
  <video id="player" controls preload="metadata"></video>
  <div class="playerTools">
    <div class="scrubWrap">
      <div id="scrubBar" class="scrubBar" title="Seek">
        <div id="scrubProgress" class="scrubProgress"></div>
        <div id="prevKeyMarker" class="keyMarker" hidden></div>
        <div id="nextKeyMarker" class="keyMarker next" hidden></div>
      </div>
      <div id="thumbPreview" class="thumbPreview">
        <img id="thumbImage" alt="">
        <span id="thumbTime" class="mono"></span>
      </div>
      <div id="keyframeReadout" class="keyframeReadout mono"></div>
    </div>
    <label class="timeControl">Playhead
      <input id="playhead" class="mono" value="00:00:00.000">
    </label>
    <label class="speedControl">Speed
      <select id="speed">
        <option value="0.5">0.5x</option>
        <option value="0.75">0.75x</option>
        <option value="1" selected>1x</option>
        <option value="1.25">1.25x</option>
        <option value="1.5">1.5x</option>
        <option value="2">2x</option>
      </select>
    </label>
  </div>
  <div class="row clipRow">
    <button id="proxyBtn">Build/load browser proxy</button>
    <button id="fullVideo">Full video</button>
    <button id="setStart">Set start</button>
    <input id="start" class="mono clipTime" placeholder="00:12:34.000">
    <button id="jumpStart" class="tiny">Go</button>
    <button id="setEnd">Set stop</button>
    <input id="end" class="mono clipTime" placeholder="00:13:10.000">
    <button id="jumpEnd" class="tiny">Go</button>
    <button id="preview" class="primary">Preview snip</button>
    <button id="addClip">Add clip</button>
  </div>
  <div class="row">
    <input id="stillPath" class="grow" placeholder="still image path, e.g. stills/title.jpg">
    <input id="stillDuration" class="mono" value="4" size="4" title="seconds">
    <button id="addStill">Add still</button>
    <button id="save" class="primary">Save playlist</button>
    <button id="clearDraft">Clear draft</button>
  </div>
  <div class="status" id="status"></div>

  <section class="panel">
    <h2>Playlist</h2>
    <table>
      <thead><tr><th>#</th><th>Type</th><th>Start</th><th>Stop / Duration</th><th>Still path</th><th>Actions</th></tr></thead>
      <tbody id="items"></tbody>
    </table>
  </section>

  <section class="panel">
    <h2>Media</h2>
    <pre id="meta" class="mono"></pre>
  </section>
</main>
<script>
const player = document.querySelector("#player");
const start = document.querySelector("#start");
const end = document.querySelector("#end");
const statusEl = document.querySelector("#status");
const itemsEl = document.querySelector("#items");
const metaEl = document.querySelector("#meta");
const speedEl = document.querySelector("#speed");
const scrubBar = document.querySelector("#scrubBar");
const scrubProgress = document.querySelector("#scrubProgress");
const prevKeyMarker = document.querySelector("#prevKeyMarker");
const nextKeyMarker = document.querySelector("#nextKeyMarker");
const thumbPreview = document.querySelector("#thumbPreview");
const thumbImage = document.querySelector("#thumbImage");
const thumbTime = document.querySelector("#thumbTime");
const playheadEl = document.querySelector("#playhead");
const keyframeReadout = document.querySelector("#keyframeReadout");
let draftKey = "clipper-playlist-v1";
let playlist = { source: "", output: "final.mkv", default_still: "", items: [] };
let proxyTimer = null;
let thumbsTimer = null;
let thumbData = { state: "missing", duration: 0, interval: 10, thumbs: [] };
let keyframeTimer = null;
let keyframeData = { state: "missing", keyframes: [] };
let frameStepSeconds = 1 / 24;
let fullVideoUrl = null;
let rangePreview = null;

function pad(n, width = 2) { return String(Math.floor(n)).padStart(width, "0"); }
function fmt(seconds) {
  seconds = Math.max(0, seconds || 0);
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return `${pad(h)}:${pad(m)}:${pad(s)}.${String(Math.round((s % 1) * 1000)).padStart(3, "0")}`.replace(/(\d+)\.(\d+)$/, (x) => x);
}
function parseTimecode(value) {
  const text = String(value || "").trim();
  if (/^\d+(\.\d+)?$/.test(text)) return Number(text);
  const match = text.match(/^(\d+):([0-5]?\d):([0-5]?\d(?:\.\d+)?)$/);
  if (!match) return NaN;
  return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3]);
}
function setStatus(text) { statusEl.textContent = text; }
function saveDraft() {
  localStorage.setItem(draftKey, JSON.stringify(playlist));
}
function loadDraft() {
  try {
    return JSON.parse(localStorage.getItem(draftKey) || "null");
  } catch {
    return null;
  }
}
function etaText(seconds) {
  if (!seconds) return "";
  const minutes = Math.ceil(seconds / 60);
  return `, about ${minutes} min left`;
}
async function api(path, options = {}) {
  const res = await fetch(path, { headers: { "content-type": "application/json" }, ...options });
  const body = await res.json();
  if (!res.ok) throw new Error(body.error || res.statusText);
  return body;
}
async function pollProxy() {
  const body = await api("/api/proxy-status");
  if (body.state === "ready") {
    fullVideoUrl = body.url;
    if (!player.src) player.src = body.url;
    clearInterval(proxyTimer);
    proxyTimer = null;
    setStatus("Browser proxy loaded. Playback is ready.");
    return;
  }
  if (body.state === "running") {
    const detail = body.percent ? ` ${body.percent}% (${body.processed}, ${body.speed}x${etaText(body.eta_seconds)})` : "";
    setStatus(`Building browser proxy.${detail} Playback will enable when it finishes.`);
    return;
  }
  if (body.state === "error") {
    clearInterval(proxyTimer);
    proxyTimer = null;
    setStatus(`Proxy failed: ${body.error}`);
  }
}
async function startProxy() {
  setStatus("Starting browser proxy build...");
  const body = await api("/api/proxy", { method: "POST", body: "{}" });
  if (body.state === "ready") {
    fullVideoUrl = body.url;
    if (!player.src) player.src = body.url;
    setStatus("Browser proxy loaded. Playback is ready.");
    return;
  }
  await pollProxy();
  if (!proxyTimer) proxyTimer = setInterval(() => pollProxy().catch(err => setStatus(err.message)), 3000);
}
function applyPlaybackRate() {
  player.playbackRate = Number(speedEl.value);
}
async function loadThumbs() {
  const body = await api("/api/thumbs");
  thumbData = body;
  if (body.state === "ready") {
    clearInterval(thumbsTimer);
    thumbsTimer = null;
    return;
  }
  if (body.state === "running") {
    const detail = body.expected ? ` ${body.available}/${body.expected}` : "";
    setStatus(`Generating trickplay thumbnails.${detail}`);
    return;
  }
  if (body.state === "error") {
    clearInterval(thumbsTimer);
    thumbsTimer = null;
    setStatus(`Thumbnail generation failed: ${body.error}`);
  }
}
function startThumbs() {
  loadThumbs().catch(err => setStatus(err.message));
  if (!thumbsTimer) thumbsTimer = setInterval(() => loadThumbs().catch(err => setStatus(err.message)), 3000);
}
async function loadKeyframes() {
  const body = await api("/api/keyframes");
  keyframeData = body;
  updateKeyframeDisplay();
  if (body.state === "ready") {
    clearInterval(keyframeTimer);
    keyframeTimer = null;
    return;
  }
  if (body.state === "running") {
    keyframeReadout.textContent = "Keyframes: scanning...";
    return;
  }
  if (body.state === "error") {
    clearInterval(keyframeTimer);
    keyframeTimer = null;
    keyframeReadout.textContent = `Keyframes: ${body.error}`;
  }
}
function startKeyframes() {
  loadKeyframes().catch(err => keyframeReadout.textContent = `Keyframes: ${err.message}`);
  if (!keyframeTimer) keyframeTimer = setInterval(() => loadKeyframes().catch(err => keyframeReadout.textContent = `Keyframes: ${err.message}`), 3000);
}
function mediaDuration() {
  return player.duration && Number.isFinite(player.duration) ? player.duration : thumbData.duration;
}
function clampTime(seconds) {
  const duration = mediaDuration();
  const upper = duration ? duration : Number.MAX_SAFE_INTEGER;
  return Math.min(upper, Math.max(0, seconds));
}
function seekTo(seconds) {
  player.currentTime = clampTime(seconds);
  updatePlayhead();
  updateScrubProgress();
  updateKeyframeDisplay();
}
function isFullVideoLoaded() {
  return fullVideoUrl && player.currentSrc.endsWith(fullVideoUrl);
}
function waitForMetadata() {
  if (player.readyState >= 1) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const done = () => {
      player.removeEventListener("loadedmetadata", done);
      player.removeEventListener("error", fail);
      resolve();
    };
    const fail = () => {
      player.removeEventListener("loadedmetadata", done);
      player.removeEventListener("error", fail);
      reject(new Error("Video failed to load."));
    };
    player.addEventListener("loadedmetadata", done, { once: true });
    player.addEventListener("error", fail, { once: true });
  });
}
async function loadFullVideo() {
  if (!fullVideoUrl) {
    const body = await api("/api/proxy-status");
    if (body.state !== "ready") {
      setStatus("Browser proxy is not ready yet.");
      return false;
    }
    fullVideoUrl = body.url;
  }
  rangePreview = null;
  if (!isFullVideoLoaded()) {
    player.src = fullVideoUrl;
    await waitForMetadata();
  }
  setStatus("Full video loaded.");
  return true;
}
function updatePlayhead() {
  if (document.activeElement !== playheadEl) playheadEl.value = fmt(player.currentTime);
}
function updateScrubProgress() {
  const duration = mediaDuration();
  const percent = duration ? Math.min(100, Math.max(0, player.currentTime / duration * 100)) : 0;
  scrubProgress.style.width = `${percent}%`;
}
function keyframePair(seconds = player.currentTime) {
  const frames = keyframeData.keyframes || [];
  if (!frames.length) return { prev: null, next: null };
  let lo = 0;
  let hi = frames.length - 1;
  while (lo <= hi) {
    const mid = Math.floor((lo + hi) / 2);
    if (frames[mid] <= seconds) lo = mid + 1;
    else hi = mid - 1;
  }
  return {
    prev: hi >= 0 ? frames[hi] : null,
    next: lo < frames.length ? frames[lo] : null,
  };
}
function updateKeyframeDisplay() {
  if (keyframeData.state !== "ready") return;
  const duration = mediaDuration();
  const pair = keyframePair();
  const prevText = pair.prev === null ? "none" : fmt(pair.prev);
  const nextText = pair.next === null ? "none" : fmt(pair.next);
  keyframeReadout.textContent = `Prev keyframe ${prevText} | Next keyframe ${nextText}`;
  for (const [marker, seconds] of [[prevKeyMarker, pair.prev], [nextKeyMarker, pair.next]]) {
    if (seconds === null || !duration) {
      marker.hidden = true;
    } else {
      marker.hidden = false;
      marker.style.left = `${Math.min(100, Math.max(0, seconds / duration * 100))}%`;
    }
  }
}
function stepFrame(direction) {
  player.pause();
  seekTo(player.currentTime + direction * frameStepSeconds);
}
function stepKeyframe(direction) {
  const pair = keyframePair(player.currentTime + (direction < 0 ? -0.0005 : 0.0005));
  const target = direction < 0 ? pair.prev : pair.next;
  if (target !== null) seekTo(target);
}
function nearestThumb(seconds) {
  if (!thumbData.thumbs || !thumbData.thumbs.length) return null;
  return thumbData.thumbs.reduce((best, thumb) => Math.abs(thumb.time - seconds) < Math.abs(best.time - seconds) ? thumb : best);
}
function scrubSeconds(event) {
  const rect = scrubBar.getBoundingClientRect();
  const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
  return ratio * mediaDuration();
}
function showThumb(event) {
  const duration = mediaDuration();
  if (!duration) return;
  const rect = scrubBar.getBoundingClientRect();
  const seconds = scrubSeconds(event);
  const thumb = nearestThumb(seconds);
  const left = Math.min(rect.width, Math.max(0, event.clientX - rect.left));
  thumbPreview.style.left = `${left}px`;
  thumbTime.textContent = fmt(seconds);
  if (thumb) thumbImage.src = thumb.url;
  thumbPreview.style.display = thumb ? "block" : "none";
}
async function jumpToTimestamp(value) {
  const seconds = parseTimecode(value);
  if (!Number.isFinite(seconds)) {
    setStatus("Invalid timestamp. Use seconds or HH:MM:SS.mmm.");
    return;
  }
  const loaded = await loadFullVideo();
  if (!loaded) return;
  seekTo(seconds);
  setStatus(`Jumped to ${fmt(seconds)}`);
}
function render() {
  itemsEl.innerHTML = "";
  playlist.items.forEach((item, idx) => {
    const tr = document.createElement("tr");
    const startCell = item.type === "clip"
      ? `<span class="timeField"><input class="mono" value="${item.start || ""}" data-field="start" data-index="${idx}"><button class="tiny" data-action="jump" data-index="${idx}" data-field="start">Go</button></span>`
      : "";
    const endField = item.type === "still" ? "duration" : "end";
    const endValue = item.end || item.duration || "";
    const endCell = item.type === "clip"
      ? `<span class="timeField"><input class="mono" value="${endValue}" data-field="${endField}" data-index="${idx}"><button class="tiny" data-action="jump" data-index="${idx}" data-field="${endField}">Go</button></span>`
      : `<input class="mono clipTime" value="${endValue}" data-field="${endField}" data-index="${idx}">`;
    tr.innerHTML = `
      <td>${idx + 1}</td>
      <td>${item.type}</td>
      <td>${startCell}</td>
      <td>${endCell}</td>
      <td><input class="grow" value="${item.path || ""}" data-field="path" data-index="${idx}"></td>
      <td><button data-action="preview" data-index="${idx}">Preview</button> <button data-action="delete" data-index="${idx}">Delete</button></td>
    `;
    itemsEl.appendChild(tr);
  });
}
itemsEl.addEventListener("input", (event) => {
  const input = event.target;
  const index = Number(input.dataset.index);
  const field = input.dataset.field;
  if (!Number.isNaN(index) && field) playlist.items[index][field] = input.value;
  saveDraft();
});
itemsEl.addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  const index = Number(button.dataset.index);
  if (button.dataset.action === "delete") {
    playlist.items.splice(index, 1);
    saveDraft();
    render();
  }
  if (button.dataset.action === "jump") {
    const item = playlist.items[index];
    await jumpToTimestamp(item[button.dataset.field]);
  }
  if (button.dataset.action === "preview") {
    const item = playlist.items[index];
    if (item.type !== "clip") return setStatus("Still previews are rendered by the final script.");
    await previewClip(item.start, item.end);
  }
});
async function previewClip(s, e) {
  const startSeconds = parseTimecode(s);
  const endSeconds = parseTimecode(e);
  if (!Number.isFinite(startSeconds) || !Number.isFinite(endSeconds) || endSeconds <= startSeconds) {
    setStatus("Preview needs valid start and stop timestamps.");
    return;
  }
  const loaded = await loadFullVideo();
  if (!loaded) return;
  rangePreview = { start: startSeconds, end: endSeconds };
  seekTo(startSeconds);
  player.play();
  setStatus(`Previewing selected range: ${fmt(startSeconds)} to ${fmt(endSeconds)}`);
}
document.querySelector("#setStart").onclick = () => {
  const newStart = player.currentTime;
  const currentEnd = parseTimecode(end.value);
  start.value = fmt(newStart);
  if (Number.isFinite(currentEnd) && newStart > currentEnd) end.value = "";
};
document.querySelector("#setEnd").onclick = () => end.value = fmt(player.currentTime);
document.querySelector("#jumpStart").onclick = () => jumpToTimestamp(start.value).catch(err => setStatus(err.message));
document.querySelector("#jumpEnd").onclick = () => jumpToTimestamp(end.value).catch(err => setStatus(err.message));
document.querySelector("#preview").onclick = () => previewClip(start.value, end.value).catch(err => setStatus(err.message));
document.querySelector("#addClip").onclick = () => {
  playlist.items.push({ type: "clip", start: start.value, end: end.value });
  saveDraft();
  render();
};
document.querySelector("#addStill").onclick = () => {
  const stillPath = document.querySelector("#stillPath").value || playlist.default_still || "";
  playlist.items.push({ type: "still", path: stillPath, duration: Number(document.querySelector("#stillDuration").value || 4) });
  saveDraft();
  render();
};
document.querySelector("#save").onclick = async () => {
  await api("/api/playlist", { method: "POST", body: JSON.stringify(playlist) });
  saveDraft();
  setStatus("Saved playlist.");
};
document.querySelector("#clearDraft").onclick = async () => {
  localStorage.removeItem(draftKey);
  const data = await api("/api/playlist");
  playlist = data.playlist;
  document.querySelector("#stillPath").value = playlist.default_still || "";
  render();
  setStatus("Local draft cleared. Reloaded playlist.");
};
document.querySelector("#proxyBtn").onclick = async () => {
  startProxy().catch(err => setStatus(err.message));
};
document.querySelector("#fullVideo").onclick = async () => {
  loadFullVideo().catch(err => setStatus(err.message));
};
speedEl.onchange = applyPlaybackRate;
playheadEl.addEventListener("change", () => {
  const seconds = parseTimecode(playheadEl.value);
  if (Number.isFinite(seconds)) {
    seekTo(seconds);
  } else {
    playheadEl.value = fmt(player.currentTime);
    setStatus("Invalid playhead timestamp. Use seconds or HH:MM:SS.mmm.");
  }
});
playheadEl.addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    playheadEl.blur();
    const seconds = parseTimecode(playheadEl.value);
    if (Number.isFinite(seconds)) seekTo(seconds);
  }
});
player.addEventListener("loadedmetadata", () => {
  applyPlaybackRate();
  updatePlayhead();
  updateScrubProgress();
  updateKeyframeDisplay();
});
player.addEventListener("timeupdate", () => {
  if (rangePreview && player.currentTime >= rangePreview.end) {
    const endedAt = rangePreview.end;
    rangePreview = null;
    player.pause();
    seekTo(endedAt);
    setStatus(`Range preview ended at ${fmt(endedAt)}. Full video remains loaded.`);
  }
  updatePlayhead();
  updateScrubProgress();
  updateKeyframeDisplay();
});
player.addEventListener("seeked", () => {
  updatePlayhead();
  updateScrubProgress();
  updateKeyframeDisplay();
});
scrubBar.addEventListener("mousemove", showThumb);
scrubBar.addEventListener("mouseleave", () => thumbPreview.style.display = "none");
scrubBar.addEventListener("click", (event) => {
  const seconds = scrubSeconds(event);
  if (Number.isFinite(seconds)) seekTo(seconds);
});
document.addEventListener("keydown", (event) => {
  const target = event.target;
  if (target && ["INPUT", "TEXTAREA", "SELECT"].includes(target.tagName)) return;
  if (event.key === " ") {
    event.preventDefault();
    if (player.paused) player.play();
    else player.pause();
  } else if (event.key === "," || event.key === "<") {
    event.preventDefault();
    stepFrame(-1);
  } else if (event.key === "." || event.key === ">") {
    event.preventDefault();
    stepFrame(1);
  } else if (event.key === "[") {
    event.preventDefault();
    stepKeyframe(-1);
  } else if (event.key === "]") {
    event.preventDefault();
    stepKeyframe(1);
  } else if (event.key === "ArrowLeft") {
    event.preventDefault();
    seekTo(player.currentTime - 10);
  } else if (event.key === "ArrowRight") {
    event.preventDefault();
    seekTo(player.currentTime + 10);
  }
});
(async function init() {
  const data = await api("/api/playlist");
  draftKey = `clipper-playlist-v1:${data.playlist_path || data.source || ""}`;
  const draft = loadDraft();
  playlist = draft || data.playlist;
  document.querySelector("#stillPath").value = playlist.default_still || "";
  render();
  const meta = await api("/api/meta");
  metaEl.textContent = JSON.stringify(meta, null, 2);
  const video = (meta.streams || []).find(stream => stream.codec_type === "video") || {};
  const rate = video.avg_frame_rate || video.r_frame_rate || "";
  const rateMatch = String(rate).match(/^(\d+)\/(\d+)$/);
  if (rateMatch && Number(rateMatch[1]) > 0 && Number(rateMatch[2]) > 0) {
    frameStepSeconds = Number(rateMatch[2]) / Number(rateMatch[1]);
  }
  startThumbs();
  startKeyframes();
  if (meta.proxy_exists) {
    fullVideoUrl = meta.proxy_url;
    player.src = fullVideoUrl;
    setStatus(draft ? "Loaded local draft. Browser proxy is ready." : "Browser proxy loaded. Playback is ready.");
  } else {
    setStatus(draft ? "Loaded local draft. Starting browser proxy now." : "No browser proxy yet. Starting one now; playback enables after it finishes.");
    startProxy().catch(err => setStatus(err.message));
  }
})().catch(err => setStatus(err.message));
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}")

    def send_json(self, payload, status=200):
        data = json.dumps(payload, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def read_json(self):
        length = int(self.headers.get("content-length", "0"))
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length))

    def send_file(self, file_path, include_body=True):
        ctype = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        file_size = file_path.stat().st_size
        range_header = self.headers.get("Range")
        if not range_header:
            self.send_response(200)
            self.send_header("content-type", ctype)
            self.send_header("content-length", str(file_size))
            self.send_header("accept-ranges", "bytes")
            self.end_headers()
            if not include_body:
                return
            with file_path.open("rb") as file_obj:
                while chunk := file_obj.read(1024 * 1024):
                    self.wfile.write(chunk)
            return

        match = re.match(r"bytes=(\d*)-(\d*)$", range_header)
        if not match:
            self.send_error(416)
            return

        start_text, end_text = match.groups()
        if start_text == "" and end_text == "":
            self.send_error(416)
            return
        if start_text == "":
            suffix_length = int(end_text)
            start = max(file_size - suffix_length, 0)
            end = file_size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else file_size - 1
        if start >= file_size or end < start:
            self.send_response(416)
            self.send_header("content-range", f"bytes */{file_size}")
            self.end_headers()
            return

        end = min(end, file_size - 1)
        length = end - start + 1
        self.send_response(206)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(length))
        self.send_header("content-range", f"bytes {start}-{end}/{file_size}")
        self.send_header("accept-ranges", "bytes")
        self.end_headers()
        if not include_body:
            return
        with file_path.open("rb") as file_obj:
            file_obj.seek(start)
            remaining = length
            while remaining > 0:
                chunk = file_obj.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def preview_file_path(self, path):
        if not path.startswith("/previews/"):
            return None
        relative = Path(unquote(path[len("/previews/"):]))
        if relative.is_absolute() or ".." in relative.parts:
            return None
        file_path = (PREVIEW_DIR / relative).resolve()
        try:
            file_path.relative_to(PREVIEW_DIR.resolve())
        except ValueError:
            return None
        if not file_path.exists():
            return None
        return file_path

    def do_HEAD(self):
        path = urlparse(self.path).path
        file_path = self.preview_file_path(path)
        if file_path:
            self.send_file(file_path, include_body=False)
        else:
            self.send_error(404)

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/":
                data = APP_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "text/html; charset=utf-8")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            elif path == "/api/playlist":
                self.send_json(
                    {
                        "playlist": load_playlist(),
                        "source": relative_or_absolute(SOURCE),
                        "playlist_path": relative_or_absolute(PLAYLIST),
                    }
                )
            elif path == "/api/meta":
                streams = ffprobe_json(["-show_streams"])
                fmt = ffprobe_json(["-show_format"])
                self.send_json(
                    {
                        "format": fmt.get("format", {}),
                        "streams": streams.get("streams", []),
                        "proxy_exists": PROXY.exists(),
                        "proxy_url": f"/previews/{PROXY.relative_to(PREVIEW_DIR).as_posix()}",
                        "source": relative_or_absolute(SOURCE),
                        "playlist_path": relative_or_absolute(PLAYLIST),
                    }
                )
            elif path == "/api/proxy-status":
                self.send_json(proxy_status())
            elif path == "/api/thumbs":
                self.send_json(thumbs_status(start_if_needed=True))
            elif path == "/api/keyframes":
                self.send_json(keyframe_status(start_if_needed=True))
            elif path.startswith("/previews/"):
                file_path = self.preview_file_path(path)
                if not file_path:
                    self.send_error(404)
                    return
                self.send_file(file_path)
            else:
                self.send_error(404)
        except Exception as exc:
            self.send_json({"error": str(exc)}, status=500)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self.read_json()
            if path == "/api/preview":
                self.send_json({"url": make_preview(body["start"], body["end"])})
            elif path == "/api/proxy":
                self.send_json(start_proxy())
            elif path == "/api/playlist":
                playlist = normalize_playlist(body, SOURCE)
                write_json_file(PLAYLIST, playlist)
                self.send_json({"ok": True, "playlist": playlist, "playlist_path": relative_or_absolute(PLAYLIST)})
            else:
                self.send_error(404)
        except Exception as exc:
            self.send_json({"error": str(exc)}, status=500)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


if __name__ == "__main__":
    initialize(sys.argv)
    port = int(os.environ.get("PORT", "8765"))
    server = ReusableThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Source: {SOURCE}")
    print(f"Playlist: {PLAYLIST}")
    print(f"Open http://127.0.0.1:{port}")
    server.serve_forever()

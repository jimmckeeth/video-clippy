# Clip workflow

This folder contains a local FFmpeg wrapper for choosing clips from a source
video, previewing them, saving a JSON playlist, and rendering the final MKV.

## Start the local UI

```bash
python3 clipper.py
```

To select a specific video, pass it on startup:

```bash
python3 clipper.py /path/to/movie.mkv
```

That creates or updates `<video-stem>.playlist.json` in this folder and stores
the selected video/playlist in `state.json`. A later no-argument launch reopens
that remembered pair. If `state.json` is missing or points at files that no
longer exist, the UI falls back to `playlist.json` and the legacy `bkw.mkv`
source default.

The default port is `8765`. If that port is already in use, choose another one:

```bash
PORT=8771 python3 clipper.py
```

If the FFmpeg you want is not the system `ffmpeg`, point the wrapper at it
explicitly:

```bash
FFMPEG_BIN=/path/to/ffmpeg FFPROBE_BIN=/path/to/ffprobe python3 clipper.py
```

Open:

```text
http://127.0.0.1:<PORT>
```

The browser cannot reliably play the source MKV directly, so the UI creates a
browser proxy at `previews/<video-stem>/proxy.mp4`. The proxy is only for
selecting timestamps in the browser; final movie clips are still cut from the
playlist source.

The proxy uses the fast path:

```text
-c:v copy -c:a aac
```

That means it copies the H.264 video stream and only converts audio to AAC. The
UI shows progress, processed movie time, speed, and approximate ETA while it
builds.

The proxy build log is:

```text
previews/<video-stem>/proxy.log
```

The local server supports HTTP byte-range requests for files under `previews/`.
That is required for browser video seeking with the play bar.

If a proxy build is interrupted or FFmpeg was changed, remove the generated
proxy files and reload the UI:

```bash
rm -f previews/<video-stem>/proxy.mp4 previews/<video-stem>/proxy.log
```

## Render the final video

```bash
python3 render_playlist.py <video-stem>.playlist.json
```

The renderer accepts the same `FFMPEG_BIN` and `FFPROBE_BIN` environment
variables.

Playlist `source`, `output`, `default_still`, and still item paths may be
absolute or relative to this folder. The renderer validates the source video,
still images, and default still before starting FFmpeg work.

The renderer:

- cuts movie clips with `-map 0 -c copy`, preserving audio and embedded SRT
  subtitle tracks;
- converts still images into matching H.264/AC-3 MKV segments, preferring
  `libx264` and falling back to `libopenh264`;
- adds placeholder SRT tracks to still segments so concat can keep stream shape;
- concatenates all segments with `-c copy`.

The movie clips themselves are not re-encoded by the final renderer. Still-image
segments must be encoded because they are generated from images.

If concat fails because one segment differs too much, inspect the segment named
in the FFmpeg error. The likely fallback is to re-encode the final assembly once.

## Timestamp notes

Stream-copy cuts can only start cleanly on nearby keyframes. If a selected start
is between keyframes, FFmpeg may begin slightly earlier or later. Use the preview
button to check the selected range before adding it to the playlist.

If a cut needs frame-accurate boundaries, add a re-encode mode later for that
specific clip or for the final assembly.

#!/usr/bin/env python3
import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE = os.environ.get("FFPROBE_BIN", "ffprobe")


def resolve_project_path(value, default=None):
    if not value:
        if default is None:
            return None
        value = default
    path = Path(value).expanduser()
    if path.is_absolute():
        return path.resolve()
    return (ROOT / path).resolve()


def run(cmd):
    print(" ".join(str(part) for part in cmd))
    subprocess.run(cmd, cwd=ROOT, check=True)


def run_optional(cmd):
    print(" ".join(str(part) for part in cmd))
    return subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)


def probe(source):
    result = subprocess.run(
        [FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(source)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    return json.loads(result.stdout)


def h264_encoder_args(bitrate="2500k"):
    result = subprocess.run(
        [FFMPEG, "-hide_banner", "-encoders"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    )
    encoders = result.stdout
    if " libx264 " in encoders:
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
    if " libopenh264 " in encoders:
        return ["-c:v", "libopenh264", "-b:v", bitrate]
    raise RuntimeError("No software H.264 encoder found. Install an FFmpeg build with libx264 or libopenh264.")


def timestamp_seconds(value):
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if ":" not in text:
        return float(text)
    parts = text.split(":")
    if len(parts) != 3:
        raise ValueError(f"Invalid timestamp: {value}")
    hours, minutes, seconds = parts
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def clip_duration(item):
    duration = timestamp_seconds(item["end"]) - timestamp_seconds(item["start"])
    if duration <= 0:
        raise ValueError(f"Clip end must be after start: {item}")
    return duration


def validate_playlist(playlist, source):
    errors = []
    if not source.exists():
        errors.append(f"Missing source file: {source}")

    default_still = playlist.get("default_still")
    if default_still:
        default_still_path = resolve_project_path(default_still)
        if not default_still_path.exists():
            errors.append(f"Missing default still image: {default_still_path}")
        elif not default_still_path.is_file():
            errors.append(f"Default still path is not a file: {default_still_path}")

    items = playlist.get("items")
    if not isinstance(items, list):
        errors.append("playlist.items must be a list")
        items = []

    for index, item in enumerate(items, start=1):
        prefix = f"item {index}"
        item_type = item.get("type")
        if item_type == "clip":
            for field in ("start", "end"):
                if field not in item:
                    errors.append(f"{prefix}: missing {field}")
            if "start" in item and "end" in item:
                try:
                    clip_duration(item)
                except Exception as exc:
                    errors.append(f"{prefix}: {exc}")
        elif item_type == "still":
            path = item.get("path")
            if not path:
                errors.append(f"{prefix}: missing still path")
            else:
                still = resolve_project_path(path)
                if not still.exists():
                    errors.append(f"{prefix}: missing still image: {still}")
                elif not still.is_file():
                    errors.append(f"{prefix}: still path is not a file: {still}")
            try:
                duration = float(item.get("duration", 4))
                if duration <= 0:
                    errors.append(f"{prefix}: still duration must be positive")
            except (TypeError, ValueError):
                errors.append(f"{prefix}: invalid still duration: {item.get('duration')}")
        else:
            errors.append(f"{prefix}: unknown playlist item type: {item_type}")

    if errors:
        raise SystemExit("Playlist validation failed:\n" + "\n".join(f"- {error}" for error in errors))


def srt_time_seconds(value):
    hours, minutes, rest = value.split(":")
    seconds, millis = rest.split(",")
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis) / 1000


def format_srt_time(seconds):
    seconds = max(0, seconds)
    millis = round((seconds % 1) * 1000)
    whole = int(seconds)
    if millis == 1000:
        whole += 1
        millis = 0
    hours = whole // 3600
    minutes = (whole % 3600) // 60
    secs = whole % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def parse_srt(path):
    if not path.exists() or path.stat().st_size == 0:
        return []
    blocks = re.split(r"\n\s*\n", path.read_text(errors="replace").strip())
    cues = []
    time_re = re.compile(
        r"(?P<start>\d{2}:\d{2}:\d{2},\d{3})\s+-->\s+"
        r"(?P<end>\d{2}:\d{2}:\d{2},\d{3})(?P<attrs>.*)"
    )
    for block in blocks:
        lines = block.splitlines()
        time_index = next((idx for idx, line in enumerate(lines) if "-->" in line), None)
        if time_index is None:
            continue
        match = time_re.match(lines[time_index])
        if not match:
            continue
        cues.append(
            {
                "start": srt_time_seconds(match.group("start")),
                "end": srt_time_seconds(match.group("end")),
                "attrs": match.group("attrs"),
                "text": lines[time_index + 1 :],
            }
        )
    return cues


def first_stream(streams, codec_type):
    return next(stream for stream in streams if stream.get("codec_type") == codec_type)


def subtitle_streams(media):
    return [stream for stream in media["streams"] if stream.get("codec_type") == "subtitle"]


def clean_build(build_dir):
    if build_dir.exists():
        shutil.rmtree(build_dir)
    (build_dir / "segments").mkdir(parents=True)


def subtitle_placeholder(path):
    # Keeps every rendered segment at the same subtitle stream count for concat.
    path.write_text("1\n00:00:00,000 --> 00:00:00,001\n.\n\n")


def extract_source_subtitles(source, media, build_dir):
    extracted = []
    for index, stream in enumerate(subtitle_streams(media)):
        path = build_dir / f"source-sub-{index}.srt"
        result = run_optional(
            [
                FFMPEG,
                "-y",
                "-i",
                str(source),
                "-map",
                f"0:{stream['index']}",
                "-c:s",
                "srt",
                str(path),
            ]
        )
        if result.returncode != 0 or not path.exists():
            path.write_text("")
        extracted.append({"stream": stream, "path": path, "cues": parse_srt(path)})
    return extracted


def make_clip_subtitle(source_subtitle, item, output):
    start = timestamp_seconds(item["start"])
    end = timestamp_seconds(item["end"])
    lines = []
    cue_number = 1
    for cue in source_subtitle["cues"]:
        if cue["end"] <= start or cue["start"] >= end:
            continue
        cue_start = max(cue["start"], start) - start
        cue_end = min(cue["end"], end) - start
        if cue_end <= cue_start:
            continue
        lines.extend(
            [
                str(cue_number),
                f"{format_srt_time(cue_start)} --> {format_srt_time(cue_end)}{cue['attrs']}",
                *cue["text"],
                "",
            ]
        )
        cue_number += 1
    if lines:
        output.write_text("\n".join(lines))
    else:
        subtitle_placeholder(output)


def remux_subtitle(path):
    output = path.with_suffix(".remux.srt")
    result = run_optional(
        [
            FFMPEG,
            "-y",
            "-f",
            "srt",
            "-i",
            str(path),
            str(output),
        ]
    )
    if result.returncode == 0 and output.exists() and output.stat().st_size > 0:
        output.replace(path)


def subtitle_input_args(paths):
    args = []
    for path in paths:
        args.extend(["-f", "srt", "-i", str(path)])
    return args


def subtitle_map_args(first_input_index, count):
    args = []
    for offset in range(count):
        args.extend(["-map", f"{first_input_index + offset}:0"])
    return args


def subtitle_metadata_args(subs):
    args = []
    for index, source_subtitle in enumerate(subs):
        stream = source_subtitle["stream"]
        tags = stream.get("tags", {})
        language = tags.get("language")
        title = tags.get("title")
        if language:
            args.extend([f"-metadata:s:s:{index}", f"language={language}"])
        if title:
            args.extend([f"-metadata:s:s:{index}", f"title={title}"])
    return args


def make_clip(source, item, output, media, source_subtitles, build_dir, index):
    video = first_stream(media["streams"], "video")
    audio = first_stream(media["streams"], "audio")
    fps = video.get("avg_frame_rate") or video.get("r_frame_rate") or "24000/1001"
    duration = clip_duration(item)
    start = timestamp_seconds(item["start"])
    preseek = max(0, start - 5)
    trim_start = start - preseek
    filters = (
        f"[0:v:0]trim=start={trim_start:.6f}:duration={duration:.6f},"
        "setpts=PTS-STARTPTS,format=yuv420p[v];"
        f"[0:a:0]atrim=start={trim_start:.6f}:duration={duration:.6f},"
        "asetpts=PTS-STARTPTS[a]"
    )
    subtitle_paths = []
    for sub_index, source_subtitle in enumerate(source_subtitles):
        subtitle_path = build_dir / f"clip-{index:03d}-sub-{sub_index}.srt"
        make_clip_subtitle(source_subtitle, item, subtitle_path)
        remux_subtitle(subtitle_path)
        subtitle_paths.append(subtitle_path)

    run(
        [
            FFMPEG,
            "-y",
            "-ss",
            f"{preseek:.6f}",
            "-i",
            str(source),
            *subtitle_input_args(subtitle_paths),
            "-filter_complex",
            filters,
            "-map",
            "[v]",
            "-map",
            "[a]",
            *subtitle_map_args(1, len(subtitle_paths)),
            "-dn",
            "-map_chapters",
            "-1",
            "-map_metadata",
            "-1",
            "-r",
            fps,
            *h264_encoder_args(),
            "-c:a",
            "ac3",
            "-b:a",
            audio.get("bit_rate", "320000"),
            "-c:s",
            "srt",
            *subtitle_metadata_args(source_subtitles),
            str(output),
        ]
    )


def make_still(item, output, media, source_subtitles, build_dir, index):
    video = first_stream(media["streams"], "video")
    audio = first_stream(media["streams"], "audio")
    width = int(video["width"])
    height = int(video["height"])
    fps = video.get("avg_frame_rate") or video.get("r_frame_rate") or "24000/1001"
    sample_rate = audio.get("sample_rate", "48000")
    channels = int(audio.get("channels", 6))
    channel_layout = "5.1" if channels == 6 else "stereo"
    duration = str(item.get("duration", 4))
    still = resolve_project_path(item["path"])

    inputs = [
        "-loop",
        "1",
        "-framerate",
        fps,
        "-t",
        duration,
        "-i",
        str(still),
        "-f",
        "lavfi",
        "-t",
        duration,
        "-i",
        f"anullsrc=channel_layout={channel_layout}:sample_rate={sample_rate}",
    ]
    maps = ["-map", "0:v:0", "-map", "1:a:0"]
    subtitle_paths = []
    for sub_index, _source_subtitle in enumerate(source_subtitles):
        subtitle_path = build_dir / f"still-{index:03d}-sub-{sub_index}.srt"
        subtitle_placeholder(subtitle_path)
        remux_subtitle(subtitle_path)
        subtitle_paths.append(subtitle_path)
    maps.extend(subtitle_map_args(2, len(subtitle_paths)))

    vf = f"scale={width}:{height}:force_original_aspect_ratio=decrease,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    cmd = [
        FFMPEG,
        "-y",
        *inputs,
        *subtitle_input_args(subtitle_paths),
        *maps,
        "-vf",
        vf,
        "-r",
        fps,
        *h264_encoder_args(),
        "-c:a",
        "ac3",
        "-b:a",
        audio.get("bit_rate", "320000"),
        "-c:s",
        "srt",
        *subtitle_metadata_args(source_subtitles),
        str(output),
    ]
    run(cmd)


def concat_segments(segment_paths, output):
    list_file = output.parent / "concat.txt"
    lines = []
    for path in segment_paths:
        escaped = str(path.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    list_file.write_text("\n".join(lines) + "\n")
    run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-map", "0", "-c", "copy", str(output)])


def main():
    parser = argparse.ArgumentParser(description="Render bkw clip playlist.")
    parser.add_argument("playlist", nargs="?", default="playlist.json")
    parser.add_argument("--build-dir", default="build")
    args = parser.parse_args()

    playlist_path = resolve_project_path(args.playlist)
    playlist = json.loads(playlist_path.read_text())
    source = resolve_project_path(playlist.get("source"), "bkw.mkv")
    output = resolve_project_path(playlist.get("output"), "final.mkv")
    build_dir = resolve_project_path(args.build_dir)
    validate_playlist(playlist, source)
    clean_build(build_dir)
    media = probe(source)
    source_subtitles = extract_source_subtitles(source, media, build_dir)

    segments = []
    for index, item in enumerate(playlist["items"], start=1):
        segment = build_dir / "segments" / f"{index:03d}-{item['type']}.mkv"
        if item["type"] == "clip":
            make_clip(source, item, segment, media, source_subtitles, build_dir, index)
        elif item["type"] == "still":
            make_still(item, segment, media, source_subtitles, build_dir, index)
        else:
            raise ValueError(f"Unknown playlist item type: {item['type']}")
        segments.append(segment)

    concat_segments(segments, output)
    print(f"Rendered {output}")


if __name__ == "__main__":
    main()

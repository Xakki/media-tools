#!/usr/bin/env python3
"""Inspect, stabilize, and convert individual videos without replacing inputs."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


PROFILES = {
    "mp4-h264": (".mp4", "libx264"),
    "mp4-hevc": (".mp4", "libx265"),
    "mkv-h264": (".mkv", "libx264"),
}
MARKER = "photoprism_stabilized"
# Audio codecs that MP4 can carry unchanged; every other codec is converted losslessly to ALAC.
AUDIO_COPY_CODECS = {"aac", "mp3", "alac", "ac3", "eac3"}


def audio_conversion(stream):
    """Return ALAC encoder options and the PCM format used to compare decoded audio."""
    codec = stream.get("codec_name") or ""
    if codec.startswith("pcm_") or codec == "mp2":
        return [], "pcm_s32le"
    depth = int(stream.get("bits_per_raw_sample") or 0)
    if depth > 16 or stream.get("sample_fmt", "") in {"s32", "s32p", "s64", "s64p", "dbl", "dblp"}:
        # Lossless sources deeper than 16 bit keep their depth.
        return [], "pcm_s32le"
    # Decoders such as AMR output floats; ALAC at 16 bit reproduces their samples exactly.
    return ["-sample_fmt", "s16p"], "pcm_s16le"


def duration_matches(original, result):
    """Allow a one-percent duration difference, with 0.1 seconds minimum."""
    before = float(original)
    after = float(result)
    return before > 0 and after > 0 and abs(before - after) <= max(0.1, before * 0.01) + 0.000001


def is_stabilized(tags):
    """Recognize both supported stabilization markers."""
    values = {key.lower(): str(value) for key, value in tags.items()}
    return values.get(MARKER) == "1" or values.get("comment") == MARKER + "=1"


def run(args, **kwargs):
    """Run a command without interpreting its arguments as shell syntax."""
    return subprocess.run(args, check=True, **kwargs)


def inspect(path):
    """Read the streams, chapters, and container metadata."""
    result = run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json", str(path)], capture_output=True, text=True)
    return json.loads(result.stdout)


def display_size(stream):
    """Return dimensions after applying the container rotation."""
    width, height = stream.get("width"), stream.get("height")
    rotation = next((item.get("rotation", 0) for item in stream.get("side_data_list", []) if "rotation" in item), 0)
    return (height, width) if rotation % 180 else (width, height)


def difference(original, output):
    """Describe metadata and streams that changed during processing."""
    changes = []
    remaining = list(output.get("streams", []))
    pairs = []
    for index, stream in enumerate(original.get("streams", [])):
        match = next((item for item in remaining if item.get("codec_type") == stream.get("codec_type") and (stream.get("codec_type") != "data" or item.get("codec_tag_string") == stream.get("codec_tag_string"))), None)
        if match is not None:
            remaining.remove(match)
        pairs.append((f"stream {index}", stream, match or {}))
    for label, before, after in [("format", original.get("format", {}), output.get("format", {}))] + [
        pair for pair in pairs
    ]:
        if label.startswith("stream") and before.get("codec_type") != after.get("codec_type"):
            changes.append(f"{label}: missing or changed stream")
        if before.get("codec_type") == "audio" and before.get("codec_name") != after.get("codec_name"):
            changes.append(f"{label}: audio codec changed")
        if before.get("codec_type") == "video" and after and display_size(before) != display_size(after):
            changes.append(f"{label}: displayed dimensions changed")
        for key in ("sample_rate", "channels", "channel_layout"):
            if key in before and before.get(key) != after.get(key):
                changes.append(f"{label}: {key} changed")
        actual = {key.lower(): str(value) for key, value in after.get("tags", {}).items()}
        for key, value in before.get("tags", {}).items():
            if actual.get(key.lower()) != str(value):
                changes.append(f"{label}: tag {key} changed or missing")
    if original.get("chapters", []) != output.get("chapters", []):
        changes.append("chapters changed")
    return changes


def packet_signatures(path, stream_index):
    """Read packet timing and payload hashes for one stream."""
    result = run(["ffprobe", "-v", "error", "-select_streams", str(stream_index), "-show_packets", "-show_data_hash", "sha256", "-show_entries", "packet=pts_time,dts_time,duration_time,data_hash", "-of", "json", str(path)], capture_output=True, text=True)
    return json.loads(result.stdout).get("packets", [])


def dts_lead(path):
    """Seconds by which the first video decode time precedes the earliest presentation time.

    B-frame streams lead by a few frames. A lead of seconds (seen as -125 s on old NVENC
    output) makes VLC stall while Windows Media Player still plays the file.
    """
    result = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,dts_time", "-read_intervals", "%+#120", "-of", "json", str(path)], capture_output=True, text=True)
    packets = json.loads(result.stdout).get("packets", [])
    dts = [float(item["dts_time"]) for item in packets if item.get("dts_time") not in (None, "N/A")]
    pts = [float(item["pts_time"]) for item in packets if item.get("pts_time") not in (None, "N/A")]
    return min(pts) - dts[0] if dts and pts else 0.0


def process(args):
    """Render an output file and record what changed."""
    source = args.input.resolve(strict=True)
    output = args.output.absolute()
    if not source.is_file() or output.exists() or output.is_symlink():
        raise ValueError("input must exist and output must not exist")
    if not output.parent.is_dir():
        raise ValueError("output directory must exist")
    suffix, video_codec = PROFILES.get(args.profile, (source.suffix.lower(), None))
    if output.suffix.lower() != suffix:
        raise ValueError(f"output extension must be {suffix}")
    original = inspect(source)
    if args.stabilize and is_stabilized(original.get("format", {}).get("tags", {})):
        print(f"Already stabilized: {source}")
        return
    if not any(stream.get("codec_type") == "video" for stream in original.get("streams", [])):
        raise ValueError("input has no video stream")
    if video_codec is None:
        codec = next(stream.get("codec_name") for stream in original["streams"] if stream.get("codec_type") == "video")
        video_codec = {"h264": "libx264", "hevc": "libx265", "mjpeg": "mjpeg", "mpeg4": "mpeg4"}.get(codec)
        if video_codec is None:
            raise ValueError(f"original codec {codec} is unsupported; choose a conversion profile")
    if args.encoder == "nvidia":
        if video_codec != "libx264":
            raise ValueError("NVIDIA encoding requires an H.264 profile")
        video_codec = "h264_nvenc"
    report = output.with_name(output.name + ".json")
    if report.exists() or report.is_symlink():
        raise ValueError("output report already exists")
    if not args.apply:
        print(json.dumps({"input": str(source), "output": str(output), "report": str(report),
                          "profile": args.profile, "stabilized": args.stabilize, "dry_run": True}, ensure_ascii=False))
        return
    with tempfile.TemporaryDirectory(prefix=".media-tools-", dir=output.parent) as work:
        render_video(args, source, output, report, suffix, video_codec, original, Path(work))


def render_video(args, source, output, report, suffix, video_codec, original, work):
    staged = work / ("video" + suffix)
    staged_report = work / "report.json"
    common = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-filter_threads", "1"]
    video_stream = next(stream for stream in original["streams"] if stream.get("codec_type") == "video")
    hardware_decode = args.hw_decode and video_stream.get("codec_name") in {"h264", "hevc"} and video_stream.get("pix_fmt") in {"yuv420p", "yuvj420p"}
    if hardware_decode:
        common += ["-hwaccel", "cuda"]
    common += ["-i", str(source)]
    filters = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
    if args.stabilize:
        detect = ["-map", "0:v:0", "-vf", "vidstabdetect=shakiness=5:accuracy=15:result=transforms.trf", "-an", "-f", "null", "-"]
        try:
            run(common + detect, cwd=work)
        except subprocess.CalledProcessError:
            if not hardware_decode:
                raise
            print("CUDA decoding failed; retrying with software decoding", file=sys.stderr, flush=True)
            common = [item for item in common if item not in {"-hwaccel", "cuda"}]
            hardware_decode = False
            run(common + detect, cwd=work)
        filters = "vidstabtransform=input=transforms.trf:smoothing=15:optzoom=1:crop=black," + filters + ",unsharp=5:5:0.8:3:3:0.4"
    if args.preview:
        audio = [s.get("codec_name") for s in original.get("streams", []) if s.get("codec_type") == "audio"]
        audio_codec = "copy" if suffix in {".mp4", ".mov", ".m4v"} and all(codec in {"aac", "mp3", "alac", "ac3", "eac3"} for codec in audio) else "alac" if suffix in {".mp4", ".mov", ".m4v"} and all(codec and codec.startswith("pcm_") for codec in audio) else "aac"
        mapping = ["-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-c:a", audio_codec]
        if suffix in {".mp4", ".mov", ".m4v"}:
            for stream in original.get("streams", []):
                if stream.get("codec_tag_string") == "gpmd" and stream.get("codec_type") == "data":
                    mapping += ["-map", f"0:{stream['index']}", "-c:d", "copy"]
    else:
        mapping = ["-map", "0", "-map_metadata", "0", "-map_chapters", "0", "-copy_unknown", "-c", "copy"]
    tags = original.get("format", {}).get("tags", {})
    date = next((str(value) for key, value in tags.items() if key.lower() == "creation_time"), None)
    existing_date = next((str(value) for key, value in tags.items() if key.lower() == "create_time"), None)
    if date and existing_date is not None and date != existing_date:
        raise ValueError("create_time already contains a different value")
    metadata = ["-metadata", f"{MARKER}=1"] if args.stabilize else []
    if date:
        metadata += ["-metadata", f"create_time={date}"]
    for stream in original.get("streams", []):
        for key, value in stream.get("tags", {}).items():
            if key.lower() == "creation_time":
                date_key = f"create_time_{stream['index']}"
                existing = next((str(item) for name, item in tags.items() if name.lower() == date_key), None)
                if existing is not None and existing != str(value):
                    raise ValueError(f"{date_key} already contains a different value")
                metadata += ["-metadata", f"{date_key}={value}"]
    options = []
    if suffix in {".mp4", ".mov", ".m4v"}:
        options = ["-movflags", "+faststart+use_metadata_tags"]
        # The muxer already emits these from the container header, not as user tags.
        for name in ("major_brand", "minor_version", "compatible_brands"):
            metadata += ["-metadata", f"{name}="]
    if video_codec == "libx265":
        options += ["-x265-params", "pools=1:frame-threads=2:log-level=error"]
    encoding = ["-threads:v:0", "2", "-fps_mode:v:0", "passthrough"]
    if video_codec in {"libx264", "libx265"}:
        encoding += ["-preset", "fast", "-crf", "18", "-pix_fmt:v:0", "yuv420p"]
    elif video_codec == "h264_nvenc":
        encoding += ["-preset", "p5", "-rc", "vbr", "-cq", "18", "-b:v", "0", "-pix_fmt:v:0", "yuv420p"]
    else:
        encoding += ["-q:v:0", "3"]
    source_bitrate = video_stream.get("bit_rate")
    if video_codec in {"libx264", "h264_nvenc"} and source_bitrate and str(source_bitrate).isdigit():
        max_bitrate = max(750000, int(source_bitrate) * 2)
        encoding += ["-maxrate", str(max_bitrate), "-bufsize", str(max_bitrate * 2)]
    render = mapping + ["-vf", filters, "-c:v:0", video_codec] + encoding + metadata + options + ["-n", str(staged)]
    try:
        run(common + render, cwd=work)
    except subprocess.CalledProcessError:
        if hardware_decode:
            print("CUDA rendering failed; retrying with software decoding", file=sys.stderr, flush=True)
            if staged.exists():
                staged.unlink()
            common = [item for item in common if item not in {"-hwaccel", "cuda"}]
            try:
                run(common + render, cwd=work)
            except subprocess.CalledProcessError:
                if video_codec != "h264_nvenc":
                    raise
                print("NVIDIA rendering failed; retrying without B-frames", file=sys.stderr, flush=True)
                if staged.exists():
                    staged.unlink()
                run(common + render[:-2] + ["-bf", "0"] + render[-2:], cwd=work)
        elif video_codec == "h264_nvenc":
            print("NVIDIA rendering failed; retrying without B-frames", file=sys.stderr, flush=True)
            if staged.exists():
                staged.unlink()
            run(common + render[:-2] + ["-bf", "0"] + render[-2:], cwd=work)
        else:
            raise
    rendered = inspect(staged)
    rendered["format"]["filename"] = str(output)
    changes = difference(original, rendered)
    data_checks = []
    for stream in original.get("streams", []):
        if stream.get("codec_type") != "data":
            continue
        match = next((item for item in rendered.get("streams", []) if item.get("codec_type") == "data" and item.get("codec_tag_string") == stream.get("codec_tag_string")), None)
        if match:
            matched = packet_signatures(source, stream["index"]) == packet_signatures(staged, match["index"])
            data_checks.append({"input_stream": stream["index"], "output_stream": match["index"], "tag": stream.get("codec_tag_string"), "packets_match": matched})
            if not matched:
                changes.append(f"stream {stream['index']}: data packets or timing changed")
        else:
            data_checks.append({"input_stream": stream["index"], "tag": stream.get("codec_tag_string"), "packets_match": False})
    source_size = source.stat().st_size
    output_size = staged.stat().st_size
    if not source_size or not output_size or not 0.1 <= output_size / source_size <= 10:
        raise ValueError("output size differs substantially from the input")
    source_audio = [stream for stream in original.get("streams", []) if stream.get("codec_type") == "audio"]
    output_audio = [stream for stream in rendered.get("streams", []) if stream.get("codec_type") == "audio"]
    if len(source_audio) != len(output_audio):
        raise ValueError("audio stream count changed")
    for before, after in zip(source_audio, output_audio):
        if any(key in before and before[key] != after.get(key) for key in ("sample_rate", "channels")):
            raise ValueError("audio properties changed")
    old_duration = float(original["format"]["duration"])
    new_duration = float(rendered["format"]["duration"])
    if not duration_matches(old_duration, new_duration):
        raise ValueError("duration changed beyond tolerance")
    if args.stabilize and not is_stabilized(rendered.get("format", {}).get("tags", {})):
        changes.append("stabilization marker missing")
    with staged_report.open("x", encoding="utf-8") as file:
        json.dump({"input": str(source), "output": str(output), "profile": args.profile, "encoder": args.encoder, "stabilized": args.stabilize, "preview": args.preview, "validation": "size, duration, metadata and audio", "size_ratio": output_size / source_size, "changes": changes, "data_checks": data_checks, "input_probe": original, "output_probe": rendered}, file, ensure_ascii=False, indent=2)
        file.write("\n")
    if changes and not args.preview:
        raise ValueError("metadata or streams changed: " + "; ".join(changes) + "; use --preview to allow these changes")
    os.link(staged, output)
    try:
        os.link(staged_report, report)
    except OSError:
        if output.stat().st_ino == staged.stat().st_ino and not output.is_symlink():
            output.unlink()
        raise
    print(json.dumps({"output": str(output), "report": str(report), "changes": changes}, ensure_ascii=False))


def main(argv=None):
    """Parse CLI arguments and report errors."""
    parser = argparse.ArgumentParser(prog="media-tools video", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    info = commands.add_parser("info", aliases=["inspect"], help="show container and stream metadata")
    info.add_argument("input", type=Path)
    for name in ("render", "stabilize"):
        aliases = ["process"] if name == "render" else []
        render = commands.add_parser(name, aliases=aliases, help=f"{name} a new video and write a metadata report")
        render.add_argument("input", type=Path)
        render.add_argument("output", type=Path)
        render.add_argument("--profile", choices=["original", *PROFILES], default="original")
        render.add_argument("--encoder", choices=["cpu", "nvidia"], default="cpu", help="select H.264 encoder (default: cpu)")
        render.add_argument("--hw-decode", action="store_true", help="use CUDA decode for supported H.264 and HEVC sources")
        render.add_argument("--stabilize", action="store_true", default=name == "stabilize", help=argparse.SUPPRESS if name == "stabilize" else "enable two-pass stabilization")
        render.add_argument("--preview", action="store_true", help="allow metadata or auxiliary stream changes")
        render.add_argument("--apply", action="store_true", help="write output and report; default is dry run")
    args = parser.parse_args(argv)
    if args.command in {"info", "inspect"}:
        source = args.input.resolve(strict=True)
        if not source.is_file():
            raise ValueError(f"not a file: {source}")
        print(json.dumps(inspect(source), ensure_ascii=False, indent=2))
    else:
        process(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

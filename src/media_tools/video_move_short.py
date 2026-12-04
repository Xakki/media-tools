#!/usr/bin/env python3
"""Move short videos out of the photo library into one flat folder, with a journal for reverting.

Settings:
  --max-seconds   videos shorter than this are moved (default 5)
  --root          explicit library root
  --dest          target directory below root (default <root>/_short_video)

Layout of the target folder (no sub-folders):
  <index>_<original name>      moved files; the index grows over all runs and is never reused
  move_info.jsonl              journal of files currently held there; every run appends to it
  reverted.jsonl               records of files that were moved back (never moved again)
  deleted.jsonl                records of files that you removed from the folder by hand

Commands:
  media-tools short-video --root DIR [--apply]            move short videos (dry run unless --apply)
  media-tools short-video --root DIR --revert [--apply]   put back the files that are still in the folder; their
                                           records go to reverted.jsonl, records of files you
                                           deleted go to deleted.jsonl. Missing original directories
                                           are not recreated; affected files stay in quarantine.

Safety rules:
  * a video with an image of the same name in the same folder (Live Photo) stays unless
    --include-live-pairs is given;
  * "<video>.supplemental-metadata.json" next to a video moves with it, under the same index;
  * a video listed in reverted.jsonl is not moved again;
  * stabilizer leftovers (.stabilize-*), hidden files, symlinks and the target folder are skipped.
"""
import argparse
import json
import math
import shutil
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from .photo_common import ErrorLog, add_batch_arguments, batches, positive_int, require_root, within

VIDEO_SUFFIXES = {".avi", ".mov", ".mp4", ".mkv", ".m4v", ".mts", ".m2ts", ".webm", ".3gp", ".mpg", ".mpeg", ".wmv"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".dng", ".raw", ".arw", ".cr2", ".nef"}
SIDECAR = ".supplemental-metadata.json"
HELD_DIRS = {"_short_video", "_duplicates", "_merged_sidecars", "_orphan_sidecars", "_repair_backup", "_bad"}
JOURNAL, REVERTED, DELETED = "move_info.jsonl", "reverted.jsonl", "deleted.jsonl"


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def read_records(path):
    if not path.is_file():
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def append_record(path, record):
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def rewrite_records(path, records):
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def next_index(dest):
    top = 0
    for name in (JOURNAL, REVERTED, DELETED):
        for record in read_records(dest / name):
            top = max(top, int(record.get("index", 0)))
    if dest.is_dir():
        for entry in dest.iterdir():
            match = re.match(r"(\d+)_", entry.name)
            if match:
                top = max(top, int(match.group(1)))
    return top + 1


def duration(path):
    done = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                          capture_output=True, text=True, timeout=120)
    try:
        return float(done.stdout.strip())
    except ValueError:
        return None


def probe(path):
    try:
        return path, duration(path)
    except (OSError, subprocess.SubprocessError):
        return path, None


def candidates(root, dest, include_pairs, skip_paths, stats):
    for current, dirs, files in os.walk(root):
        here = Path(current)
        dirs[:] = [name for name in dirs if here / name != dest and name not in HELD_DIRS]
        image_stems = {Path(name).stem for name in files if Path(name).suffix.lower() in IMAGE_SUFFIXES}
        for name in files:
            path = here / name
            if path.suffix.lower() not in VIDEO_SUFFIXES or name.startswith("."):
                continue
            if str(path) in skip_paths:
                stats["reverted"] += 1
                continue
            if not include_pairs and path.stem in image_stems:
                stats["pairs"] += 1
                continue
            if path.is_symlink():
                continue
            stats["seen"] += 1
            if stats["seen"] % 2000 == 0:
                print(f"listed {stats['seen']} videos", file=sys.stderr, flush=True)
            yield path


def move_one(path, dest, index, seconds):
    sidecar = path.with_name(path.name + SIDECAR)
    items = [("video", path)] + ([("sidecar", sidecar)] if not sidecar.is_symlink() and sidecar.is_file() else [])
    targets = [(kind, old, dest / f"{index}_{old.name}") for kind, old in items]
    if any(os.path.lexists(new) for _, _, new in targets):
        raise FileExistsError(str(targets))
    dest.mkdir(parents=True, exist_ok=True)
    for kind, old, new in targets:
        os.rename(old, new)
        record = {"time": now(), "index": index, "kind": kind, "name": new.name, "from": str(old)}
        if kind == "video":
            record["seconds"] = round(seconds, 3)
        append_record(dest / JOURNAL, record)


def do_move(args, root, dest):
    skip = {record["from"] for record in read_records(dest / REVERTED) if record.get("kind") == "video"}
    stats = {"pairs": 0, "seen": 0, "reverted": 0}
    paths = list(candidates(root, dest, args.include_live_pairs, skip, stats))
    print(f"{len(paths)} videos to measure; {stats['pairs']} skipped as photo pairs, "
          f"{stats['reverted']} skipped as reverted earlier", file=sys.stderr, flush=True)
    log = ErrorLog("video_move_short", args.error_log)
    index, moved, found, unreadable, total = next_index(dest), 0, 0, 0, 0
    for number, chunk in batches(paths, args.batch_size, args.max_batches, "videos"):
        short = []
        with ThreadPoolExecutor(args.jobs) as pool:
            for path, seconds in pool.map(probe, chunk):
                if seconds is None:
                    unreadable += 1
                    log.write(path, "unreadable-duration", "ffprobe gave no duration", "probe", batch=number)
                elif seconds < args.max_seconds:
                    short.append((path, seconds))
        found += len(short)
        total += sum(path.stat().st_size for path, _ in short)
        for path, seconds in sorted(short):
            print(f"{seconds:6.2f}s  {path}")
            if args.apply:
                try:
                    move_one(path, dest, index, seconds)
                    index += 1
                    moved += 1
                except OSError as error:
                    log.write(path, "move-failed", error, "move", batch=number)
    print(f"{found} shorter than {args.max_seconds:g} s ({total / 1e9:.2f} GB), unreadable {unreadable}; errors logged {log.count}", file=sys.stderr)
    print(f"moved {moved}; journal {dest / JOURNAL}" if args.apply else "dry run, nothing moved (use --apply)", file=sys.stderr)
    return 1 if log.count else 0


@contextmanager
def open_revert_directory(root, directory):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for component in directory.relative_to(root).parts:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def restore_without_clobber(root, held, target):
    with (open_revert_directory(root, held.parent) as source_fd,
          open_revert_directory(root, target.parent) as target_fd):
        # A concurrent arrival at the destination must never be replaced.
        os.link(held.name, target.name, src_dir_fd=source_fd, dst_dir_fd=target_fd, follow_symlinks=False)
        os.unlink(held.name, dir_fd=source_fd)


def do_revert(args, dest, *, existing_dirs_only=False):
    records = read_records(dest / JOURNAL)
    groups = {}
    for record in records:
        if Path(record["name"]).name != record["name"]:
            raise ValueError(f"invalid journal filename: {record['name']}")
        within(dest, dest / record["name"])
        within(args.root, Path(record["from"]), allow_leaf_symlink=existing_dirs_only)
        groups.setdefault(int(record["index"]), []).append(record)
    keep, restored, gone, conflicts, leftovers, missing_dirs = [], 0, 0, 0, 0, 0
    only = getattr(args, "revert_match", None)
    for index in sorted(groups):
        group = groups[index]
        if only and not any(r.get("match") == only for r in group):
            keep.extend(group)
            continue
        video = next((r for r in group if r.get("kind") == "video"), None)
        video_present = (dest / video["name"]).is_file() if video else None
        if existing_dirs_only and video_present is not False:
            pending = [Path(r["from"]) for r in group if (dest / r["name"]).is_file()]
            if any(not target.parent.is_dir() for target in pending):
                missing_dirs += len(group)
                keep.extend(group)
                continue
            if any(os.path.lexists(target) for target in pending):
                conflicts += len(group)
                keep.extend(group)
                continue
        for position, record in enumerate(group):
            held = dest / record["name"]
            target = Path(record["from"])
            if video_present is False or (video_present is None and not held.is_file()):
                gone += 1
                leftovers += held.is_file()
                if args.apply:
                    append_record(dest / DELETED, dict(record, deleted_noted=now(), file_left_in_folder=held.is_file()))
            elif not held.is_file() or os.path.lexists(target):
                # sidecar already gone, or the original place is taken: keep the record for later
                conflicts += 1
                keep.append(record)
            else:
                if args.apply:
                    if existing_dirs_only:
                        try:
                            restore_without_clobber(args.root, held, target)
                        except OSError as error:
                            print(f"restore failed for {target}: {error}", file=sys.stderr)
                            conflicts += len(group) - position
                            keep.extend(group[position:])
                            break
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.rename(held, target)
                    append_record(dest / REVERTED, dict(record, reverted=now()))
                restored += 1
    retained = (f"conflicts kept in journal {conflicts}, missing original directory {missing_dirs}"
                if existing_dirs_only else f"kept in journal {conflicts}")
    print(f"{'restored' if args.apply else 'would restore'} {restored}, deleted by hand {gone} "
          f"({leftovers} stray files left in the folder), {retained}")
    if args.apply:
        if records:
            rewrite_records(dest / JOURNAL, keep)
    return 1 if conflicts else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="media-tools short-video", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--max-seconds", type=float, default=5)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--dest", type=Path)
    parser.add_argument("--apply", action="store_true", help="really change files; without it only report")
    parser.add_argument("--include-live-pairs", action="store_true")
    parser.add_argument("--jobs", type=positive_int, default=8)
    add_batch_arguments(parser)
    parser.add_argument("--revert", action="store_true")
    args = parser.parse_args(argv)
    args.root = require_root(args.root)
    dest = within(args.root, (args.dest or args.root / "_short_video").absolute())
    if args.revert:
        return do_revert(args, dest, existing_dirs_only=True)
    if not math.isfinite(args.max_seconds) or args.max_seconds <= 0:
        parser.error("--max-seconds must be positive and finite")
    if not shutil.which("ffprobe"):
        raise ValueError("ffprobe not found on PATH")
    return do_move(args, args.root, dest)


if __name__ == "__main__":
    raise SystemExit(main())

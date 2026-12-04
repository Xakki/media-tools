#!/usr/bin/env python3
"""Find duplicate photos/videos and MOVE the worse copies to <root>/_duplicates (never deletes).

Modes (--mode):
  dup    byte-identical files (hash)
  image  visually similar photos (resized, recompressed, re-tagged copies)
  video  visually similar videos (other resolution/bitrate/codec)

Which copy stays in a group:
  1. the reference folder (--reference) wins; other reference copies in the
     same group are only listed unless --dedupe-reference is given
  2. otherwise the best quality (more pixels, then higher bitrate/size), then the richer metadata (more
     tags, GPS, date), then the shorter path
  3. if a non-reference copy is clearly better than the reference one (>=1.15x pixels) the group is a
     CONFLICT: reported, not moved (--trust-reference moves it anyway)
Photo/video pairs (Live Photo: same name with an image) and the folders _short_video, _duplicates and
_merged_sidecars are never touched.

The target folder works like video_move_short.py: flat "<index>_<match>_<name>" files (match: hash = identical
bytes, imgN = same picture, perceptual difference N 0-40, vidT = similar video, search tolerance T), journal move_info.jsonl
(each record also says what was kept and why), reverted.jsonl and deleted.jsonl. Dry run unless --apply.

Usage:
  media-tools dedupe --root DIR --mode dup|image|video [--apply] [--reference DIR] [--image-diff 5] [--video-tolerance 5]
  media-tools dedupe --root DIR --revert [--apply]
  media-tools dedupe --root DIR --plan PATH/dedupe-plan-video-XXXX.json --apply   (apply a checked dry-run plan, no new search)
  The czkawka cache lives in --cache-dir (shared by all runs).
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from functools import cache
from functools import cmp_to_key
from pathlib import Path

from . import video_move_short as vms
from .photo_common import CACHE_DIR, STATE_DIR, ErrorLog, add_batch_arguments, batches, require_root, within

SKIP = ("_short_video", "_duplicates", "_merged_sidecars", "_orphan_sidecars", "_repair_backup", "_bad")
SKIP_TAG_GROUPS = ("System", "File", "ExifTool", "Composite", "SourceFile")
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".dng", ".raw", ".arw", ".cr2", ".nef", ".webp", ".gif", ".tif", ".tiff"}
VIDEO_SUFFIXES = {".avi", ".mov", ".mp4", ".mkv", ".m4v", ".mts", ".m2ts", ".webm", ".3gp", ".mpg", ".mpeg", ".wmv"}


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def fingerprint(path):
    before = path.stat()
    checksum = digest(path)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError(f"file changed while hashing: {path}")
    return {"size": after.st_size, "mtime": int(after.st_mtime), "mtime_ns": after.st_mtime_ns, "sha256": checksum}


def exact_groups(args, dest):
    sizes = {}
    for current, dirs, names in os.walk(args.root):
        here = Path(current)
        dirs[:] = [name for name in sorted(dirs) if name not in SKIP and not name.startswith(".stabilize-") and here / name != dest]
        for name in sorted(names):
            path = here / name
            if path.suffix.lower() in IMAGE_SUFFIXES | VIDEO_SUFFIXES and not name.startswith(".stabilize-") and not path.is_symlink() and path.is_file():
                sizes.setdefault(path.stat().st_size, []).append(path)
    groups = []
    for files in sizes.values():
        if len(files) < 2:
            continue
        hashes = {}
        for path in files:
            hashes.setdefault(digest(path), []).append(path)
        groups.extend((matches, {}) for matches in hashes.values() if len(matches) > 1)
    return groups


def run_czkawka(args, dest):
    executable = shutil.which(args.czkawka)
    if not executable:
        raise ValueError(f"Czkawka executable not found: {args.czkawka}; set --czkawka or use --mode dup")
    args.cache_dir.mkdir(parents=True, exist_ok=True)
    tool = {"image": ["image", "-s", str(args.image_diff), "-x", "IMAGE"] + (["--geometric-invariance", args.invariance] if args.invariance else []),
            "video": ["video", "-t", str(args.video_tolerance), "-x", "VIDEO"]}[args.mode]
    with tempfile.TemporaryDirectory(prefix="czkawka-", dir=args.workdir) as directory:
        out = Path(directory) / "results.json"
        command = [executable, *tool, "-d", str(args.root)]
        for excluded in dict.fromkeys([*(args.root / name for name in SKIP), dest]):
            command += ["-e", str(excluded)]
        command += ["-E", "*/.stabilize-*", "-p", str(out)]
        env = dict(os.environ, XDG_CACHE_HOME=str(args.cache_dir), HOME=str(args.cache_dir))
        done = subprocess.run(command, capture_output=True, text=True, env=env)
        if done.returncode not in (0, 11):
            raise RuntimeError(f"czkawka failed ({done.returncode}): {(done.stderr or done.stdout)[-500:]}")
        if not out.is_file():
            if done.returncode == 11:
                return []
            raise RuntimeError("czkawka did not produce JSON results")
        data = json.loads(out.read_text(encoding="utf-8"))
    groups = [g for sizes in data.values() for g in sizes] if isinstance(data, dict) else data
    result = []
    for group in groups:
        meta = {within(args.root, Path(item["path"])): item for item in group}
        result.append((list(meta), meta))
    return result


def probe_video(path):
    done = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                           "stream=width,height,bit_rate:format=bit_rate,duration", "-of", "json", str(path)],
                          capture_output=True, text=True)
    try:
        data = json.loads(done.stdout)
        stream = (data.get("streams") or [{}])[0]
        rate = int(stream.get("bit_rate") or data.get("format", {}).get("bit_rate") or 0)
        return int(stream.get("width") or 0), int(stream.get("height") or 0), rate
    except (ValueError, KeyError):
        return 0, 0, 0


def read_tag_counts(files):
    """Score real metadata tags when native ExifTool is available."""
    counts = {}
    if not shutil.which("exiftool"):
        return counts
    for start in range(0, len(files), 100):
        chunk = files[start:start + 100]
        done = subprocess.run(["exiftool", "-charset", "filename=UTF8", "-json", "-G1", "-a", "-q", "-m", *map(str, chunk)],
                              capture_output=True, text=True)
        for item in json.loads(done.stdout or "[]"):
            keys = [k for k in item if k.split(":")[0] not in SKIP_TAG_GROUPS]
            names = {k.split(":", 1)[-1] for k in keys}
            counts[Path(item["SourceFile"])] = (
                len(keys) + (3 if "GPSLatitude" in names or "GPSCoordinates" in names else 0)
                + (2 if names & {"DateTimeOriginal", "CreateDate", "CreationDate"} else 0))
    return counts


def candidate_info(path, meta, mode, tags):
    pixels, rate = 0, 0
    item = meta.get(path, {})
    if mode == "image":
        pixels = int(item.get("width") or 0) * int(item.get("height") or 0)
    elif mode == "video":
        width, height, rate = probe_video(path)
        pixels = width * height
    return {"path": path, "pixels": pixels, "rate": rate, "size": path.stat().st_size, "tags": tags.get(path, 0)}


def compare_quality(a, b):
    """Positive when a is better than b."""
    if a["pixels"] > b["pixels"] * 1.15:
        return 1
    if b["pixels"] > a["pixels"] * 1.15:
        return -1
    ra, rb = a["rate"] or a["size"], b["rate"] or b["size"]
    if ra > rb * 1.1:
        return 1
    if rb > ra * 1.1:
        return -1
    return 0


def rank(a, b):
    quality = compare_quality(a, b)
    if quality:
        return -quality
    if a["tags"] != b["tags"]:
        return -1 if a["tags"] > b["tags"] else 1
    return -1 if (len(str(a["path"])), str(a["path"])) < (len(str(b["path"])), str(b["path"])) else 1


def decide(infos, reference, args):
    """Return (keeper, [movers], note, conflict)."""
    refs = [i for i in infos if reference in i["path"].parents]
    others = [i for i in infos if i not in refs]
    key = cmp_to_key(rank)
    if refs:
        keeper = sorted(refs, key=key)[0]
        movers = list(others)
        extra_refs = [i for i in refs if i is not keeper]
        if args.dedupe_reference:
            movers += extra_refs
        better = [m for m in others if compare_quality(m, keeper) > 0 and m["pixels"] >= keeper["pixels"] * 1.15]
        if better and not args.trust_reference:
            return keeper, [], "reference copy is clearly worse than " + str(better[0]["path"]), True
        note = "kept reference copy" + (f"; {len(extra_refs)} other reference copies left in place" if extra_refs and not args.dedupe_reference else "")
    else:
        ordered = sorted(infos, key=key)
        keeper, movers, note = ordered[0], ordered[1:], "best quality/metadata"
    for m in movers:
        if m["tags"] > keeper["tags"]:
            note += "; a moved copy had more tags"
            break
    return keeper, movers, note, False


def match_code(mode, meta, path, keeper, args):
    """Why the file was considered a copy of the kept one (goes into the new name):
    hash   byte-identical (checksum)
    imgN   same picture by perceptual hash, N = czkawka difference 0..40 (0 = indistinguishable, default limit 3)
    vidT   similar video found with czkawka tolerance T (0..20)
    """
    if mode == "dup":
        return "hash"
    if mode == "image":
        return "img%d" % max(int(meta.get(path, {}).get("difference") or 0), int(meta.get(keeper, {}).get("difference") or 0))
    return "vid%d" % args.video_tolerance


def has_pair(path):
    names = os.listdir(path.parent)
    suffixes = IMAGE_SUFFIXES if path.suffix.lower() in VIDEO_SUFFIXES else VIDEO_SUFFIXES
    return any(Path(n).stem == path.stem and Path(n).suffix.lower() in suffixes and n != path.name for n in names)


def move_files(items, dest, mode, apply, log=None, batch=None):
    # items: (path, keeper, note, match)
    index = vms.next_index(dest)
    moved = 0
    for path, keeper, note, match in items:
        sidecar = path.with_name(path.name + vms.SIDECAR)
        pieces = [("video" if path.suffix.lower() in VIDEO_SUFFIXES else "photo", path)] + ([("sidecar", sidecar)] if sidecar.is_file() else [])
        if not apply:
            continue
        targets = [(kind, old, dest / f"{index}_{match}_{old.name}") for kind, old in pieces]
        if any(os.path.lexists(new) for _, _, new in targets) or not keeper.exists() or not path.exists():
            if log:
                log.write(path, "move-skipped", "target exists, or keeper/source vanished", "move", level="warning", batch=batch, keeper=str(keeper))
            continue
        dest.mkdir(parents=True, exist_ok=True)
        for kind, old, new in targets:
            os.rename(old, new)
            vms.append_record(dest / vms.JOURNAL, {"time": vms.now(), "index": index, "kind": kind, "name": new.name,
                                                   "from": str(old), "kept": str(keeper), "mode": mode, "match": match, "note": note})
        index += 1
        moved += 1
    return moved


def checked_moves(plan_data, root, dest, mode=None):
    if plan_data["root"] != str(root):
        raise ValueError("plan root does not match --root")
    plan_mode = plan_data["mode"]
    if plan_mode not in {"dup", "image", "video"} or mode and mode != plan_mode:
        raise ValueError("invalid or mismatched plan mode")
    read_fingerprint = cache(fingerprint)
    moves = []
    for item in plan_data["moves"]:
        path, keeper = [within(root, Path(item[key])) for key in ("move", "keep")]
        match = item["match"]
        pattern = {"dup": "hash", "image": r"img[0-9]+", "video": r"vid[0-9]+"}[plan_mode]
        if path == keeper or any(p.is_relative_to(dest) for p in (path, keeper)) or not re.fullmatch(pattern, match):
            raise ValueError(f"invalid move: {path} -> {keeper}")
        if not path.is_file() or not keeper.is_file():
            raise ValueError(f"stale plan: source or keeper missing: {path} / {keeper}")
        if "keeper" not in item or not all(key in item for key in ("size", "mtime", "mtime_ns", "sha256")):
            raise ValueError("plan lacks source/keeper fingerprints; regenerate it")
        source = read_fingerprint(path)
        kept = read_fingerprint(keeper)
        if any(source[key] != item[key] for key in source) or kept != item["keeper"] or (plan_mode == "dup" and source["sha256"] != kept["sha256"]):
            raise ValueError(f"stale plan: source or keeper changed: {path} / {keeper}")
        sidecar = path.with_name(path.name + vms.SIDECAR)
        within(root, sidecar)
        actual_sidecar = fingerprint(sidecar) if sidecar.is_file() else None
        if actual_sidecar != item.get("sidecar"):
            raise ValueError(f"stale plan: sidecar changed: {sidecar}")
        moves.append((path, keeper, item["note"], match))
    sources = {move[0] for move in moves}
    if len(sources) != len(moves) or any(move[1] in sources for move in moves):
        raise ValueError("plan moves a keeper or lists a source more than once")
    return moves


def apply_plan(args, dest, plan_data):
    plan = checked_moves(plan_data, args.root, dest, args.mode)
    if not args.apply:
        print(f"{len(plan)} valid moves; dry run (use --apply)", file=sys.stderr)
        return
    log = ErrorLog("photo_dedupe", args.error_log)
    moved = 0
    for number, chunk in batches(plan, args.batch_size, args.max_batches, "files"):
        moved += move_files(chunk, dest, plan_data["mode"], True, log, number)
    print(f"moved {moved}; journal {dest / vms.JOURNAL}; errors logged {log.count} in {log.path}", file=sys.stderr)
    return 1 if log.count else 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="media-tools dedupe", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=("dup", "image", "video"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--dest", type=Path)
    parser.add_argument("--workdir", type=Path, default=STATE_DIR / "dedupe")
    parser.add_argument("--image-diff", type=int, default=3, help="czkawka max difference for similar images (0-40)")
    parser.add_argument("--invariance", choices=("mirror-flip", "mirror-flip-rotate90"), help="also match rotated/mirrored photos")
    parser.add_argument("--video-tolerance", type=int, default=5, help="czkawka tolerance for similar videos (0-20)")
    parser.add_argument("--dedupe-reference", action="store_true", help="also move worse copies that are both in the reference folder")
    parser.add_argument("--trust-reference", action="store_true", help="move non-reference copies even if they are clearly better")
    parser.add_argument("--include-live-pairs", action="store_true")
    parser.add_argument("--show", type=int, default=15)
    parser.add_argument("--czkawka", default="czkawka_cli", help="native Czkawka executable or path")
    parser.add_argument("--cache-dir", type=Path, default=CACHE_DIR / "czkawka",
                        help="persistent czkawka cache (hashes/frames of unchanged files are not recomputed)")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--plan", type=Path, help="apply a saved dedupe-plan-*.json instead of searching again (needs --apply)")
    parser.add_argument("--apply", action="store_true")
    action.add_argument("--revert", action="store_true")
    parser.add_argument("--revert-match", help="with --revert: restore only records with this match code (e.g. vid20)")
    add_batch_arguments(parser)
    args = parser.parse_args(argv)
    args.root = require_root(args.root)
    args.workdir = args.workdir.resolve()
    args.cache_dir = args.cache_dir.resolve()
    dest = within(args.root, (args.dest or args.root / "_duplicates").absolute())
    if args.revert_match and not args.revert:
        parser.error("--revert-match requires --revert")
    if args.revert:
        return vms.do_revert(args, dest)
    if args.plan:
        return apply_plan(args, dest, json.loads(args.plan.read_text(encoding="utf-8")))
    if not args.mode:
        parser.error("--mode is required")
    if not 0 <= args.image_diff <= 40 or not 0 <= args.video_tolerance <= 20:
        parser.error("expected --image-diff 0..40 and --video-tolerance 0..20")
    reference = within(args.root, args.reference.absolute()) if args.reference else None
    args.workdir.mkdir(parents=True, exist_ok=True)
    log = ErrorLog("photo_dedupe", args.error_log)
    groups = exact_groups(args, dest) if args.mode == "dup" else run_czkawka(args, dest)
    reverted = {r["from"] for r in vms.read_records(dest / vms.REVERTED)}
    print(f"{len(groups)} groups found ({args.mode})", file=sys.stderr, flush=True)
    members = sorted({p for files, _ in groups for p in files})
    tags = {} if args.mode == "dup" else read_tag_counts(members)
    plan, conflicts, skipped_pairs = [], [], 0
    for files, meta in groups:
        files = [p for p in files if p.is_file() and not p.is_relative_to(dest) and str(p) not in reverted]
        if len(files) < 2:
            continue
        if not args.include_live_pairs and any(has_pair(p) for p in files):
            skipped_pairs += 1
            continue
        keeper, movers, note, conflict = decide([candidate_info(p, meta, args.mode, tags) for p in files], reference, args)
        if conflict:
            conflicts.append({"keep": str(keeper["path"]), "files": [str(p) for p in files], "why": note})
            continue
        for m in movers:
            plan.append((m["path"], keeper["path"], note, match_code(args.mode, meta, m["path"], keeper["path"], args)))
    total = sum(p.stat().st_size for p, _, _, _ in plan)
    print(f"to move {len(plan)} files ({total / 1e9:.2f} GB); conflicts (not moved) {len(conflicts)}; "
          f"groups skipped as photo/video pairs {skipped_pairs}", file=sys.stderr)
    fingerprints = {}
    def recorded(path):
        if path not in fingerprints:
            fingerprints[path] = fingerprint(path)
        return fingerprints[path]

    records = []
    for path, keeper, note, match in plan:
        sidecar = within(args.root, path.with_name(path.name + vms.SIDECAR))
        records.append({"move": str(path), "keep": str(keeper), "note": note, "match": match,
                        **recorded(path), "keeper": recorded(keeper),
                        "sidecar": recorded(sidecar) if sidecar.is_file() else None})
    plan_data = {"moves": records, "mode": args.mode, "root": str(args.root), "conflicts": conflicts}
    with tempfile.NamedTemporaryFile(mode="w", prefix=f"dedupe-plan-{args.mode}-", suffix=".json",
                                     dir=args.workdir, delete=False, encoding="utf-8") as handle:
        json.dump(plan_data, handle, ensure_ascii=False, indent=1)
        print(f"plan: {handle.name}", file=sys.stderr)
    for path, keeper, note, match in plan[:args.show]:
        print(f"MOVE {path}\n  KEEP {keeper}  [{match}; {note}]")
    for item in conflicts[:args.show]:
        print("CONFLICT", item["keep"], "|", item["why"])
    if args.apply:
        return apply_plan(args, dest, plan_data)
    print("dry run, nothing moved (use --apply)", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())

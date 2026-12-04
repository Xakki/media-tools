#!/usr/bin/env python3
"""Copy the useful part of Google Takeout sidecars into the photo/video tags, then retire the sidecar.

A sidecar is "<media>.supplemental-metadata.json" (also truncated forms such as ".supplemental-metad.json",
"(1)" numbering, and the older "<media>.json"). Only useful data is written, and only where the file has
none of its own:
  * date taken      -> DateTimeOriginal/CreateDate (photos), QuickTime create dates (videos), UTC
  * GPS position    -> GPS tags (photos), QuickTime GPSCoordinates (videos); (0,0) counts as absent
  * description     -> ImageDescription + XMP Description (photos), QuickTime Description (videos)
  * people names    -> XMP Subject keywords (photos), each name only if the file does not list it
Ignored on purpose: views, favorites, trash/archive flags, the Google Photos URL, upload time.

Supported media: JPEG, HEIC, MP4/MOV/M4V. Other types keep their sidecar untouched.
A sidecar is moved to <root>/_merged_sidecars/<same relative path> only after the written tags were read
back from the media (or when the media already had everything). Every action is journaled in
<root>/_merged_sidecars/merge_info.jsonl; --revert moves sidecars back (the written tags stay).

Sidecars whose media is not beside them:
  * same file name elsewhere in the library (Takeout album copies): tags are written into every copy that is
    confirmed to be the same photo (its date is within 36 h of photoTakenTime, or it has no date and is the only
    copy with that name); the sidecar is retired when at least one copy took the data and none failed
  * media moved to _short_video / _duplicates: the sidecar follows it there under the same index
    (so reverting that folder brings it back too)
  * media nowhere: the sidecar is parked in <root>/_orphan_sidecars/<same relative path>
    (journal orphan_info.jsonl; --revert returns them)
Problems go to the JSONL error log (see photo_common.py); unrepairable media can be fed to photo_repair.py.

ExifTool runs as a native executable; file modification times are preserved.

Usage:
  media-tools sidecar --root DIR [--limit N] [--apply] [--batch-size 500]
  media-tools sidecar --root DIR --revert [--apply]
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .photo_common import STATE_DIR, ErrorLog, add_batch_arguments, batches, require_root, within

PHOTO_SUFFIXES = {".jpg", ".jpeg", ".heic"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v"}
SKIP_DIRS = {"_short_video", "_duplicates", "_merged_sidecars", "_orphan_sidecars", "_repair_backup", "_bad"}
DEST_NAME, JOURNAL = "_merged_sidecars", "merge_info.jsonl"
SUPP = "supplemental-metadata"
READ_TAGS = ["-DateTimeOriginal", "-CreateDate", "-MediaCreateDate", "-TrackCreateDate", "-CreationDate", "-CreationTime",
             "-GPSLatitude", "-GPSLongitude", "-GPSCoordinates", "-ImageDescription", "-Description", "-Caption-Abstract",
             "-Comment", "-Subject", "-Keywords", "-PersonInImage"]


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def append_record(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_records(path):
    if not path.is_file():
        return []
    return [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]


def split_sidecar(name):
    """Return (media base name, '(n)' suffix) for a sidecar file name, or None."""
    if not name.endswith(".json"):
        return None
    stem = name[:-5]
    match = re.fullmatch(r"(.*?)(?:\.(s[a-z-]*))?(\(\d+\))?", stem)
    base, supp, number = match.group(1), match.group(2), match.group(3) or ""
    if supp and not SUPP.startswith(supp):
        base, number = stem, ""
    if not Path(base).suffix:
        return None
    return base, number


def find_media(sidecar, data, listing):
    """Locate the media file a sidecar describes; listing is the file names of its folder."""
    parts = split_sidecar(sidecar.name)
    if not parts:
        return None
    base, number = parts
    names = []
    if number:
        stem, suffix = os.path.splitext(base)
        names.append(stem + number + suffix)
    names.append(base)
    if isinstance(data.get("title"), str) and data["title"]:
        names.append(data["title"])
    folder = sidecar.parent
    existing = {name: folder / name for name in listing}
    lowered = {name.lower(): name for name in existing}
    for candidate in names:
        if candidate in existing:
            return existing[candidate]
        if candidate.lower() in lowered:
            return existing[lowered[candidate.lower()]]
    stem = Path(base).stem.lower()
    same_stem = [e for n, e in existing.items() if Path(n).stem.lower() == stem and not n.endswith(".json")
                 and e.suffix.lower() in PHOTO_SUFFIXES | VIDEO_SUFFIXES]
    if len(same_stem) == 1:
        return same_stem[0]
    if len(base) >= 40:  # Takeout truncates long titles
        prefixed = [e for n, e in existing.items() if n.lower().startswith(base.lower()[:40]) and not n.endswith(".json")]
        if len(prefixed) == 1:
            return prefixed[0]
    return None


def exiftool(args_lines, writable=False, workdir=None, log=None, batch=None):
    """Run native ExifTool with a bounded batch argument file."""
    if any("\n" in line or "\r" in line for line in args_lines):
        raise ValueError("ExifTool argument files cannot encode paths or values with newlines")
    with tempfile.NamedTemporaryFile("w", suffix=".args", dir=workdir, encoding="utf-8") as handle:
        handle.write("\n".join(args_lines) + "\n")
        handle.flush()
        done = subprocess.run(["exiftool", "-@", handle.name], capture_output=True, text=True, timeout=7200)
        if done.returncode and not (done.stdout and not writable):
            raise RuntimeError(f"ExifTool failed ({done.returncode}): {done.stderr.strip()[-500:]}")
        if log and not writable:
            for line in done.stderr.splitlines():
                message, _, where = line.rpartition(" - ")
                if where:
                    log.write(where, "read-error", message, "read", batch=batch)
        return done.stdout + done.stderr if writable else done.stdout


def read_tags(files, root, workdir, log=None, batch=None):
    """Return {path: {tagname: value}} for the files (tag names without group)."""
    result = {}
    for start in range(0, len(files), 400):
        chunk = files[start:start + 400]
        lines = ["-charset", "filename=UTF8", "-json", "-n", "-G1", "-a", "-q", "-m"] + READ_TAGS + \
                [str(within(root, f)) for f in chunk]
        output = exiftool(lines, workdir=workdir, log=log, batch=batch)
        for item in json.loads(output or "[]"):
            tags = {}
            for key, value in item.items():
                if key == "SourceFile":
                    continue
                tags.setdefault(key.split(":", 1)[-1], []).append(value)
            result[Path(item["SourceFile"])] = tags
    return result


def has_date(tags):
    for name in ("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate", "CreationDate", "CreationTime"):
        for value in tags.get(name, []):
            text = str(value)
            if text and not text.startswith(("0000", "1904", "1970:01:01")):
                return True
    return False


def has_gps(tags):
    lat, lon = tags.get("GPSLatitude", []), tags.get("GPSLongitude", [])
    if lat and lon:
        try:
            return abs(float(lat[0])) > 1e-6 or abs(float(lon[0])) > 1e-6
        except (TypeError, ValueError):
            return True
    return bool(tags.get("GPSCoordinates"))


def has_description(tags):
    return any(str(v).strip() for name in ("ImageDescription", "Description", "Caption-Abstract", "Comment") for v in tags.get(name, []))


def listed_names(tags):
    names = set()
    for name in ("Subject", "Keywords", "PersonInImage"):
        for value in tags.get(name, []):
            for part in (value if isinstance(value, list) else [value]):
                names.add(str(part).strip().lower())
    return names


def plan(data, media, tags):
    """Decide which tags to write; returns (arguments, summary dict)."""
    video = media.suffix.lower() in VIDEO_SUFFIXES
    args, summary = [], {}
    stamp = (data.get("photoTakenTime") or {}).get("timestamp")
    if stamp and int(stamp) > 86400 and not has_date(tags):
        when = datetime.fromtimestamp(int(stamp), timezone.utc).strftime("%Y:%m:%d %H:%M:%S")
        summary["date"] = when + " UTC"
        if video:
            args += [f"-QuickTime:CreateDate={when}", f"-QuickTime:ModifyDate={when}",
                     f"-QuickTime:MediaCreateDate={when}", f"-QuickTime:TrackCreateDate={when}"]
        else:
            args += [f"-DateTimeOriginal={when}", f"-CreateDate={when}", "-OffsetTimeOriginal=+00:00", "-OffsetTimeDigitized=+00:00"]
    if not has_gps(tags):
        for key in ("geoData", "geoDataExif"):
            geo = data.get(key) or {}
            lat, lon = float(geo.get("latitude") or 0), float(geo.get("longitude") or 0)
            if abs(lat) > 1e-6 or abs(lon) > 1e-6:
                alt = float(geo.get("altitude") or 0)
                summary["gps"] = [lat, lon]
                if video:
                    value = f"{lat:.6f}, {lon:.6f}" + (f", {alt:.1f}" if alt else "")
                    args += [f"-Keys:GPSCoordinates={value}", f"-UserData:GPSCoordinates={value}"]
                else:
                    args += [f"-GPSLatitude={abs(lat):.7f}", f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
                             f"-GPSLongitude={abs(lon):.7f}", f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}"]
                    if alt:
                        args += [f"-GPSAltitude={abs(alt):.1f}", f"-GPSAltitudeRef={0 if alt >= 0 else 1}"]
                break
    description = str(data.get("description") or "").strip()
    if description and not has_description(tags):
        summary["description"] = description
        args += ([f"-Keys:Description={description}", f"-UserData:Description={description}"] if video else
                 [f"-ImageDescription={description}", f"-XMP-dc:Description={description}"])
    if not video:
        known = listed_names(tags)
        people = [str(p.get("name")).strip() for p in data.get("people") or [] if str(p.get("name") or "").strip()]
        new = [p for p in dict.fromkeys(people) if p.lower() not in known]
        if new:
            summary["people"] = new
            args += [f"-XMP-dc:Subject+={p}" for p in new]
    return args, summary


def verify(summary, tags, media):
    video = media.suffix.lower() in VIDEO_SUFFIXES
    if "date" in summary and not has_date(tags):
        return "date"
    if "gps" in summary and not has_gps(tags):
        return "gps"
    if "description" in summary and not has_description(tags):
        return "description"
    if "people" in summary:
        known = listed_names(tags)
        if any(p.lower() not in known for p in summary["people"]):
            return "people"
    return None


HELD_DIRS = ("_short_video", "_duplicates")
ORPHAN_DIR, ORPHAN_JOURNAL = "_orphan_sidecars", "orphan_info.jsonl"
HELD_NAME = re.compile(r"(\d+)_(?:(?:hash|img\d+|vid\d+)_)?(.*)", re.S)


def scan(root, limit):
    """Find sidecars. Returns (pairs, held, missing, counts).

    pairs   (sidecar, media, data, own, unique): own = media sits next to the sidecar; otherwise it is another copy of the
            same file name elsewhere in the library (unique = the only copy with that name)
    held    (sidecar, data, held_path): the media was moved to _short_video/_duplicates
    missing (sidecar, data): the media is nowhere
    """
    pairs, unmatched, unsupported = [], [], 0
    names = {}
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        files = [name for name in files if not (Path(current) / name).is_symlink()]
        for name in files:
            if not name.endswith(".json"):
                names.setdefault(name.lower(), []).append(Path(current) / name)
        for name in files:
            if not split_sidecar(name) or name.startswith("метаданные"):
                continue
            sidecar = Path(current) / name
            try:
                with sidecar.open(encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or "photoTakenTime" not in data and "title" not in data:
                continue
            media = find_media(sidecar, data, files)
            if media is None:
                unmatched.append((sidecar, data))
            elif media.suffix.lower() not in PHOTO_SUFFIXES | VIDEO_SUFFIXES:
                unsupported += 1
            else:
                pairs.append((sidecar, media, data, True, True))
    held_names = {}
    for folder in HELD_DIRS:
        if not (root / folder).is_symlink() and (root / folder).is_dir():
            for entry in os.listdir(root / folder):
                match = HELD_NAME.fullmatch(entry)
                if match and not entry.endswith(".json"):
                    held_names.setdefault(match.group(2).lower(), []).append(root / folder / entry)
    held, missing, elsewhere, supported = [], [], 0, 0
    for sidecar, data in unmatched:
        parts = split_sidecar(sidecar.name)
        key = str(data.get("title") or (parts[0] if parts else "")).lower()
        found = names.get(key) or []
        usable = [m for m in found if m.suffix.lower() in PHOTO_SUFFIXES | VIDEO_SUFFIXES]
        if found and not usable:
            unsupported += 1
        elif usable:
            elsewhere += 1
            pairs += [(sidecar, media, data, False, len(usable) == 1) for media in usable]
        elif len(held_names.get(key) or []) == 1:
            held.append((sidecar, data, held_names[key][0]))
        elif not held_names.get(key):
            missing.append((sidecar, data))
    counts = {"unsupported": unsupported, "elsewhere": elsewhere, "held": len(held), "missing": len(missing)}
    return pairs, held, missing, counts


def first_date(tags):
    for name in ("DateTimeOriginal", "CreateDate", "MediaCreateDate", "TrackCreateDate", "CreationDate", "CreationTime"):
        for value in tags.get(name, []):
            try:
                found = datetime.strptime(str(value)[:19], "%Y:%m:%d %H:%M:%S")
            except ValueError:
                continue
            if found.year > 1971:
                return found
    return None


def confirmed(data, tags, unique):
    """Is a same-named copy found in another folder really the described photo? (True/False)"""
    stamp = (data.get("photoTakenTime") or {}).get("timestamp")
    have = first_date(tags)
    if have is None or not stamp:
        return unique and have is None
    wanted = datetime.fromtimestamp(int(stamp), timezone.utc).replace(tzinfo=None)
    return abs((have - wanted).total_seconds()) <= 36 * 3600


def do_merge(args):
    root = args.root
    dest = within(root, root / DEST_NAME)
    within(root, root / ORPHAN_DIR)
    workdir = Path(tempfile.mkdtemp(prefix="merge-", dir=args.workdir))
    log = ErrorLog("photo_merge_sidecar", args.error_log)
    pairs, held, missing, counts = scan(root, args.limit)
    if args.limit:
        pairs, held, missing = pairs[:args.limit], held[:args.limit], missing[:args.limit]
    own = sum(1 for p in pairs if p[3])
    print(f"{own} sidecars with media beside them; {counts['elsewhere']} sidecars whose media is in another folder "
          f"({len(pairs) - own} copies); {counts['held']} media held in _short_video/_duplicates; {counts['missing']} media nowhere; "
          f"{counts['unsupported']} for unsupported types", file=sys.stderr, flush=True)
    totals = {"write": 0, "complete": 0, "unreadable": 0, "moved": 0, "failed": 0, "rejected": 0}
    fields = {"date": 0, "gps": 0, "description": 0, "people": 0}
    total_pairs = {}
    for sidecar, *_ in pairs:
        total_pairs[sidecar] = total_pairs.get(sidecar, 0) + 1
    state = {}  # sidecar -> {"done", "ok", "bad", "media"}
    shown = 0
    for number, chunk in batches(pairs, args.batch_size, args.max_batches, "pairs"):
        tags = read_tags(sorted({media for _, media, *_ in chunk}), root, workdir, log, number)
        plans = []
        for sidecar, media, data, is_own, unique in chunk:
            item = state.setdefault(sidecar, {"done": 0, "ok": 0, "bad": False, "media": [], "written": {}})
            if media not in tags:
                totals["unreadable"] += 1
                item["done"] += 1
                item["bad"] = True
                log.write(media, "unreadable-tags", "exiftool returned no tags", "read", batch=number)
                continue
            if not is_own and not confirmed(data, tags[media], unique):
                totals["rejected"] += 1
                item["done"] += 1
                continue
            arguments, summary = plan(data, media, tags[media])
            for key in summary:
                fields[key] += 1
            totals["write" if arguments else "complete"] += 1
            plans.append((sidecar, media, arguments, summary))
        if not args.apply:
            for sidecar, media, arguments, summary in plans:
                if shown < args.show:
                    shown += 1
                    print(json.dumps({"media": str(media), "write": summary}, ensure_ascii=False))
            continue
        seen, writes = set(), []
        for sidecar, media, arguments, summary in plans:
            if arguments and media not in seen:
                seen.add(media)
                writes.append((media, arguments))
        for start in range(0, len(writes), 200):
            lines = []
            for media, arguments in writes[start:start + 200]:
                # options are not shared between -execute blocks, so each block carries its own
                lines += ["-charset", "filename=UTF8", "-charset", "exif=UTF8", "-charset", "quicktime=UTF8", "-P",
                          "-overwrite_original", "-m"] + arguments + [str(within(root, media)), "-execute"]
            out = exiftool(lines, writable=True, workdir=workdir)
            for line in out.splitlines():
                if line.startswith("Error") or "Error:" in line:
                    path = line.rpartition(" - ")[2] if " - " in line else ""
                    log.write(root / path if path else "", "write-error", line, "write", batch=number)
        after = read_tags(sorted({m for m, _ in writes}), root, workdir, log, number)
        for sidecar, media, arguments, summary in plans:
            item = state[sidecar]
            item["done"] += 1
            if arguments:
                missing_field = verify(summary, after.get(media, {}), media)
                if missing_field:
                    item["bad"] = True
                    log.write(media, "not-verified", f"written tags not found after write: {missing_field}", "verify",
                              batch=number, fields=missing_field)
                    continue
            item["ok"] += 1
            item["media"].append(str(media))
            item["written"].update(summary)
        for sidecar, item in list(state.items()):
            if item["done"] < total_pairs[sidecar]:
                continue
            del state[sidecar]
            if item["bad"] or not item["ok"]:
                totals["failed"] += 1
                if not item["bad"]:
                    log.write(sidecar, "no-confirmed-media", "no copy with a matching date was found", "match",
                              level="warning", batch=number)
                continue
            target = within(root, dest / sidecar.relative_to(root))
            if target.exists():
                totals["failed"] += 1
                log.write(sidecar, "target-exists", str(target), "move", batch=number)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(sidecar, target)
            append_record(dest / JOURNAL, {"time": now(), "from": str(sidecar), "to": str(target), "media": item["media"][0],
                                           "all_media": item["media"], "status": "merged" if item["written"] else "already-complete",
                                           "written": item["written"]})
            totals["moved"] += 1
        print(f"  batch {number} done: retired {totals['moved']}, kept {totals['failed']}", file=sys.stderr, flush=True)
    print(f"to write {totals['write']}, already complete {totals['complete']}, unreadable {totals['unreadable']}, "
          f"copies rejected (other photo) {totals['rejected']}; fields: {fields}", file=sys.stderr, flush=True)
    moved_held = move_held(args, held, log)
    moved_missing = move_missing(args, missing, log)
    if args.apply:
        print(f"sidecars retired {totals['moved']}, kept because of problems {totals['failed']}; journal {dest / JOURNAL}; "
              f"moved with held media {moved_held}; parked as orphans {moved_missing}; errors logged {log.count} in {log.path}", file=sys.stderr)
    else:
        print(f"dry run, nothing changed (use --apply); errors logged {log.count} in {log.path}", file=sys.stderr)
    return 1 if log.count else 0


def move_held(args, held, log):
    """The media is in _short_video/_duplicates: the sidecar follows it under the same index (revertable there)."""
    done = 0
    for number, chunk in batches(held, args.batch_size, args.max_batches, "held sidecars"):
        for sidecar, data, media in chunk:
            if not args.apply:
                continue
            index = int(HELD_NAME.fullmatch(media.name).group(1))
            prefix = media.name[:len(media.name) - len(HELD_NAME.fullmatch(media.name).group(2))]
            target = within(args.root, media.parent / (prefix + sidecar.name))
            if target.exists():
                log.write(sidecar, "target-exists", str(target), "move-held", batch=number)
                continue
            os.rename(sidecar, target)
            append_record(media.parent / "move_info.jsonl", {"time": now(), "index": index, "kind": "sidecar", "name": target.name,
                                                             "from": str(sidecar), "note": "joined by photo_merge_sidecar"})
            done += 1
    return done


def move_missing(args, missing, log):
    """No media anywhere: park the sidecar in <root>/_orphan_sidecars/<same relative path>."""
    dest = args.root / ORPHAN_DIR
    done = 0
    for number, chunk in batches(missing, args.batch_size, args.max_batches, "orphan sidecars"):
        for sidecar, data in chunk:
            if not args.apply:
                continue
            target = within(args.root, dest / sidecar.relative_to(args.root))
            if target.exists():
                log.write(sidecar, "target-exists", str(target), "park", batch=number)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(sidecar, target)
            append_record(dest / ORPHAN_JOURNAL, {"time": now(), "from": str(sidecar), "to": str(target), "title": data.get("title")})
            done += 1
    return done


def do_revert(args):
    dest = args.root / DEST_NAME
    records = read_records(dest / JOURNAL)
    orphan_dest = within(args.root, args.root / ORPHAN_DIR)
    orphan_records = read_records(orphan_dest / ORPHAN_JOURNAL)
    for directory, entries in ((dest, records), (orphan_dest, orphan_records)):
        for record in entries:
            within(args.root, Path(record["from"]))
            within(directory, Path(record["to"]))
    restored, keep = 0, []
    for record in records:
        old, new = Path(record["from"]), Path(record["to"])
        if new.is_file() and not old.exists():
            restored += 1
            if args.apply:
                old.parent.mkdir(parents=True, exist_ok=True)
                os.rename(new, old)
        else:
            keep.append(record)
    for record in orphan_records:
        old, new = Path(record["from"]), Path(record["to"])
        if new.is_file() and not old.exists():
            restored += 1
            if args.apply:
                old.parent.mkdir(parents=True, exist_ok=True)
                os.rename(new, old)
    print(f"{'restored' if args.apply else 'would restore'} {restored} (sidecars joined to _short_video/_duplicates are reverted "
          f"with video_move_short.py/photo_dedupe.py --revert)")
    if args.apply and records:
        with open(dest / JOURNAL, "w", encoding="utf-8") as handle:
            for record in keep:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="media-tools sidecar", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, default=STATE_DIR / "sidecar")
    parser.add_argument("--limit", type=int, default=0, help="stop after this many sidecar/media pairs (testing)")
    parser.add_argument("--show", type=int, default=20, help="dry run: how many planned changes to print")
    add_batch_arguments(parser)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--revert", action="store_true")
    args = parser.parse_args(argv)
    args.root = require_root(args.root)
    if args.revert:
        do_revert(args)
    else:
        if not shutil.which("exiftool"):
            raise ValueError("ExifTool not found on PATH")
        args.workdir.mkdir(parents=True, exist_ok=True)
        return do_merge(args)


if __name__ == "__main__":
    raise SystemExit(main())

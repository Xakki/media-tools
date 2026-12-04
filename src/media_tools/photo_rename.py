#!/usr/bin/env python3
"""Naming Pipeline: bring directory and file names to a defined convention.

Dry run by default: prints a preview and changes nothing. --apply renames, --rollback undoes.

Pipeline (in this order, applied to the stem; the extension is handled separately)
  1. Unicode normalization (--unicode NFC|none, default NFC)
  2. custom cleanup (--strip-chars, --replace REGEX=>TEXT, repeatable)
  3. transliteration (--translit; Cyrillic table built in, unidecode used when installed)
  4. spaces (--spaces keep|-|_|CHAR)
  5. case (--case keep|lower|upper|camel|pascal; camel/pascal drop the separators)
  6. invalid characters for --platform (windows|linux|macos|all) -> --invalid-char (default "_")
  7. Windows trailing dot/space, reserved names (CON, PRN, AUX, NUL, COM1-9, LPT1-9) -> "_" appended
  8. extension (--ext preserve|lower)
  9. name length (255 bytes) and full path length (--max-path, default 260); --truncate shortens the stem

Checks done before anything is renamed
  - conflicts: two entries get the same name in one directory (case-insensitive for windows/macos), or the new
    name equals another entry's current name. --on-conflict skip (default) leaves the entry alone and logs it,
    suffix adds _1, _2 ...
  - problems that cannot be fixed (path too long, empty name) are logged and the entry is left alone.
  Entries are never overwritten. A rerun picks up whatever was skipped.

Usage
  media-tools rename ROOT [ROOT ...] [options]                       preview (dry run)
  media-tools rename ROOT --spaces _ --case lower --translit --ext lower --plan-out tmp/plan.csv
  media-tools rename ROOT ... --apply                                rename, journal in rename_journal.jsonl
  media-tools rename ROOT --rollback rename_journal.jsonl [--run RUNID]   restore the original names (reverse order)

Scope: --scope files|dirs|both (default both). Hidden names (.x) and symlinked directories are skipped unless
--include-hidden. --exclude GLOB (repeatable, matched on the name). Sidecars (a.jpg, a.jpg.xmp, a.xmp) get the
same transformation because it is a pure function of the name; keep --on-conflict skip so pairs stay together.

Batches: every --batch-size renames (default 500) are applied and journalled as one batch.
Errors: errors.jsonl (see photo_common.py), tool name photo_rename.
"""
import argparse
import csv
import fnmatch
import json
import os
import re
import sys
import unicodedata
import uuid
from pathlib import Path

from .photo_common import STATE_DIR, ErrorLog, add_batch_arguments, batches, now, require_root, within

TOOL = "photo_rename"
DEFAULT_JOURNAL = str(STATE_DIR / "rename_journal.jsonl")
RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {f"LPT{i}" for i in range(1, 10)}
INVALID = {
    "windows": set('<>:"/\\|?*') | {chr(i) for i in range(32)},
    "linux": {"/", "\0"},
    "macos": {"/", ":", "\0"},
}
CYR = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo", "ж": "zh", "з": "z", "и": "i", "й": "y",
    "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "і": "i", "ї": "yi", "є": "ye", "ґ": "g",
}
try:
    from unidecode import unidecode as _unidecode  # optional, better coverage than the built-in table
except ImportError:
    _unidecode = None


def translit(text):
    if _unidecode:
        return _unidecode(text)
    out = []
    for ch in text:
        low = ch.lower()
        if low in CYR:
            t = CYR[low]
            out.append(t.capitalize() if ch != low else t)
        else:
            out.append(ch)
    text = "".join(out)
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


def split_words(stem):
    words = []
    for token in re.split(r"[\s_\-]+", stem):
        if token:
            words.extend(w for w in re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", token).split(" ") if w)
    return words


class Rules:
    def __init__(self, args):
        self.args = args
        self.platforms = ["windows", "linux", "macos"] if args.platform == "all" else [args.platform]
        self.invalid = set().union(*(INVALID[p] for p in self.platforms))
        self.fold = bool({"windows", "macos"} & set(self.platforms))  # case-insensitive filesystems possible
        self.replaces = []
        for rule in args.replace or []:
            if "=>" not in rule:
                raise SystemExit(f"--replace needs REGEX=>TEXT, got: {rule}")
            pattern, _, repl = rule.partition("=>")
            self.replaces.append((re.compile(pattern), repl))
        self.space = {"keep": None, "-": "-", "_": "_"}.get(args.spaces, args.spaces)

    def transform(self, name, is_dir):
        args = self.args
        if args.unicode == "NFC":
            name = unicodedata.normalize("NFC", name)
        stem, ext = (name, "") if is_dir else os.path.splitext(name)
        if name.startswith(".") and not is_dir and not ext:  # ".hidden" has no extension
            stem, ext = name, ""
        for ch in args.strip_chars or "":
            stem = stem.replace(ch, "")
        for pattern, repl in self.replaces:
            stem = pattern.sub(repl, stem)
        if args.translit:
            stem = translit(stem)
        if self.space is not None:
            stem = re.sub(r"\s+", self.space, stem)
            if self.space:
                stem = re.sub(re.escape(self.space) + r"{2,}", self.space, stem)
        if args.case in ("lower", "upper"):
            stem = stem.lower() if args.case == "lower" else stem.upper()
        elif args.case in ("camel", "pascal"):
            words = split_words(stem)
            if words:
                words = [w.lower().capitalize() for w in words]
                if args.case == "camel":
                    words[0] = words[0].lower()
                stem = "".join(words)
        if args.trim:  # strip everything that is not a letter or digit from both ends of the stem
            trimmed = re.sub(r"^[\W_]+|[\W_]+$", "", stem)
            stem = trimmed or stem
        stem = "".join(args.invalid_char if ch in self.invalid else ch for ch in stem)
        if args.ext == "lower":
            ext = ext.lower()
        ext = "".join(args.invalid_char if ch in self.invalid else ch for ch in ext)
        if "windows" in self.platforms:
            stem = stem.rstrip(" .") if not ext else stem.rstrip(" ")
            if stem.split(".")[0].upper() in RESERVED:
                stem += "_"
        return stem, ext

    def problems_of(self, name):
        """Windows/Linux/macOS problems found in a name (used for the report even when it is not renamed)."""
        issues = []
        bad = sorted({c for c in name if c in self.invalid})
        if bad:
            issues.append("invalid-chars:" + "".join(repr(c)[1:-1] for c in bad))
        if "windows" in self.platforms:
            if name != name.rstrip(" ."):
                issues.append("trailing-dot-space")
            if name.split(".")[0].upper() in RESERVED:
                issues.append("reserved-name")
        return issues


def fit_length(stem, ext, args):
    """Return (stem, problem). Name limit is 255 bytes in UTF-8."""
    limit = 255
    if len((stem + ext).encode("utf-8")) <= limit:
        return stem, ""
    if not args.truncate:
        return stem, "name-too-long"
    while stem and len((stem + ext).encode("utf-8")) > limit:
        stem = stem[:-1]
    return stem, "" if stem else "name-too-long"


def plan_tree(roots, rules, args, log):
    """Walk top-down and return a list of dicts: kind, old, new, issues, status."""
    entries = []
    scope = args.scope
    for root in roots:
        stack = [(Path(root).resolve(), Path(root).resolve())]  # (old dir, new dir path)
        while stack:
            old_dir, new_dir = stack.pop()
            try:
                names = sorted(os.listdir(old_dir))
            except OSError as exc:
                log.write(old_dir, "listdir", exc, stage="scan")
                continue
            items = []
            for name in names:
                if not args.include_hidden and name.startswith("."):
                    continue
                if any(fnmatch.fnmatch(name, pat) for pat in args.exclude or []):
                    continue
                path = old_dir / name
                is_link = path.is_symlink()
                is_dir = path.is_dir() and not is_link
                items.append((name, path, is_dir))
            # every current name (also hidden/excluded) takes part in the conflict picture
            old_keys = {n.casefold() if rules.fold else n for n in names}
            claimed = set()
            for name, path, is_dir in items:
                wanted = (scope == "both") or (scope == "dirs" and is_dir) or (scope == "files" and not is_dir)
                stem, ext = rules.transform(name, is_dir)
                stem, length_problem = fit_length(stem, ext, args)
                new_name = stem + ext
                issues = rules.problems_of(name)
                status = "ok"
                if length_problem or not new_name or Path(new_name).name != new_name or new_name in {".", ".."}:
                    issues.append(length_problem or "empty-name")
                    new_name, status = name, "problem"
                elif not wanted:
                    new_name = name
                if new_name != name and status == "ok":
                    key = new_name.casefold() if rules.fold else new_name
                    own = name.casefold() if rules.fold else name
                    taken = (old_keys - {own}) | claimed
                    if key in taken:
                        if args.on_conflict == "suffix":
                            n = 1
                            while True:
                                cand_stem = f"{stem}_{n}"
                                cand = cand_stem + ext
                                ckey = cand.casefold() if rules.fold else cand
                                if ckey not in taken:
                                    new_name, key = cand, ckey
                                    break
                                n += 1
                            issues.append("conflict-suffixed")
                        else:
                            issues.append("conflict")
                            new_name, status = name, "conflict"
                    if status == "ok":
                        claimed.add(key)
                else:
                    claimed.add(new_name.casefold() if rules.fold else new_name)
                new_path = new_dir / new_name
                if new_name != name and len(str(new_path)) > args.max_path:
                    issues.append("path-too-long")
                    new_name, new_path, status = name, new_dir / name, "problem"
                changed = new_name != name and status == "ok"
                if changed or issues:
                    entries.append({"kind": "dir" if is_dir else "file", "old": str(path), "new": str(old_dir / new_name),
                                    "new_final": str(new_path), "issues": issues, "status": "rename" if changed else status})
                if is_dir:
                    stack.append((path, new_path))
    return entries


def write_plan(entries, target):
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix.lower() == ".csv":
        with target.open("x", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(["status", "kind", "old", "new", "issues"])
            for e in entries:
                writer.writerow([e["status"], e["kind"], e["old"], e["new"], ";".join(e["issues"])])
    else:
        target.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")


def preview(entries, limit):
    counts = {}
    for e in entries:
        counts[e["status"]] = counts.get(e["status"], 0) + 1
    shown = 0
    for e in entries:
        if shown >= limit:
            print(f"... and {len(entries) - shown} more (use --plan-out for the full list)")
            break
        tag = e["status"].upper()
        extra = f"  [{','.join(e['issues'])}]" if e["issues"] else ""
        if e["status"] == "rename":
            print(f"{tag:8} {e['kind']:4} {e['old']}\n{'':13}-> {os.path.basename(e['new'])}{extra}")
        else:
            print(f"{tag:8} {e['kind']:4} {e['old']}{extra}")
        shown += 1
    print("summary:", json.dumps(counts, ensure_ascii=False) if counts else "nothing to do")


def apply_plan(entries, args, log):
    todo = [e for e in entries if e["status"] == "rename"]
    todo.sort(key=lambda e: -len(Path(e["old"]).parts))  # deepest first: parents keep their names meanwhile
    run = uuid.uuid4().hex[:8]
    done = failed = 0
    Path(args.journal).parent.mkdir(parents=True, exist_ok=True)
    print(f"run id: {run}, journal: {args.journal}", file=sys.stderr)
    for number, chunk in batches(todo, args.batch_size, args.max_batches, "renames"):
        with open(args.journal, "a", encoding="utf-8") as journal:
            for e in chunk:
                old, new = e["old"], e["new"]
                if not os.path.lexists(old):
                    log.write(old, "missing", "source disappeared", stage="rename", batch=number)
                    failed += 1
                    continue
                if os.path.lexists(new) and (old.casefold() != new.casefold() or not os.path.samestat(os.lstat(old), os.lstat(new))):
                    log.write(old, "target-exists", f"target exists: {new}", stage="rename", batch=number)
                    failed += 1
                    continue
                try:
                    os.rename(old, new)
                except OSError as exc:
                    log.write(old, "rename", exc, stage="rename", batch=number, target=new)
                    failed += 1
                    continue
                journal.write(json.dumps({"time": now(), "run": run, "batch": number, "kind": e["kind"], "old": old, "new": new},
                                         ensure_ascii=False) + "\n")
                journal.flush()
                done += 1
    print(f"renamed: {done}, failed: {failed}, run id: {run}")
    return 1 if failed else 0


def rollback(args, log):
    records = [json.loads(line) for line in open(args.rollback, encoding="utf-8") if line.strip()]
    if args.run:
        records = [r for r in records if r["run"] == args.run]
    for record in records:
        for key in ("old", "new"):
            path = Path(record[key])
            root = next((root for root in args.roots if path.is_relative_to(root)), None)
            if root is None:
                raise ValueError(f"journal path outside supplied roots: {path}")
            within(root, path, allow_leaf_symlink=True)
    reverted = Path(args.journal).with_name("rename_reverted.jsonl")
    done = failed = 0
    records.reverse()  # last rename first: a parent directory is restored before its children are touched
    for number, chunk in batches(records, args.batch_size, args.max_batches, "rollbacks"):
        for r in chunk:
            old, new = r["old"], r["new"]
            if not args.apply:
                print(f"would restore {new} -> {old}")
                continue
            if not os.path.lexists(new):
                log.write(new, "missing", "renamed entry not found, cannot restore", stage="rollback", batch=number)
                failed += 1
                continue
            if os.path.lexists(old) and (old.casefold() != new.casefold() or not os.path.samestat(os.lstat(old), os.lstat(new))):
                log.write(new, "target-exists", f"original name taken: {old}", stage="rollback", batch=number)
                failed += 1
                continue
            try:
                os.rename(new, old)
            except OSError as exc:
                log.write(new, "rename", exc, stage="rollback", batch=number)
                failed += 1
                continue
            reverted.parent.mkdir(parents=True, exist_ok=True)
            with open(reverted, "a", encoding="utf-8") as handle:
                handle.write(json.dumps({"time": now(), **r}, ensure_ascii=False) + "\n")
            done += 1
    if args.apply:
        print(f"restored: {done}, failed: {failed}")
    else:
        print("dry run: add --apply to restore")
    return 1 if failed else 0


def build_parser():
    p = argparse.ArgumentParser(prog="media-tools rename", description="Naming Pipeline", formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("roots", nargs="*", help="directories to process (recursively)")
    p.add_argument("--apply", action="store_true", help="really rename (default: preview only); with --rollback: really restore")
    p.add_argument("--spaces", default="keep", help="keep | - | _ | any other character (default keep)")
    p.add_argument("--case", default="keep", choices=["keep", "lower", "upper", "camel", "pascal"])
    p.add_argument("--translit", action="store_true", help="transliterate to ASCII (Cyrillic built in)")
    p.add_argument("--ext", default="preserve", choices=["preserve", "lower"], help="extension: preserve | lower")
    p.add_argument("--unicode", default="NFC", choices=["NFC", "none"], help="Unicode normalization (default NFC)")
    p.add_argument("--strip-chars", default="", help="characters to delete from names, e.g. '[]()'")
    p.add_argument("--replace", action="append", help="REGEX=>TEXT applied to the stem, repeatable")
    p.add_argument("--trim", action="store_true", help="strip all non-letter/digit characters from both ends of the stem")
    p.add_argument("--platform", default="all", choices=["all", "windows", "linux", "macos"], help="which invalid characters / rules to enforce")
    p.add_argument("--invalid-char", default="_", help="replacement for invalid characters (empty = delete)")
    p.add_argument("--max-path", type=int, default=260, help="max full path length in characters (default 260)")
    p.add_argument("--truncate", action="store_true", help="shorten the stem when the name exceeds 255 bytes")
    p.add_argument("--on-conflict", default="skip", choices=["skip", "suffix"])
    p.add_argument("--resolve", action="store_true", help="resolve conflicts by adding an index suffix (_1, _2 ...); same as --on-conflict suffix")
    p.add_argument("--scope", default="both", choices=["files", "dirs", "both"])
    p.add_argument("--include-hidden", action="store_true")
    p.add_argument("--exclude", action="append", help="glob on the entry name, repeatable")
    p.add_argument("--preview", type=int, default=50, help="how many changes to print (default 50)")
    p.add_argument("--plan-out", help="write the full plan to this .json or .csv file")
    p.add_argument("--journal", default=DEFAULT_JOURNAL, help="rename journal (JSONL)")
    p.add_argument("--rollback", help="journal file to restore from")
    p.add_argument("--run", help="with --rollback: only this run id")
    add_batch_arguments(p)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.resolve:
        args.on_conflict = "suffix"
    log = ErrorLog(TOOL, args.error_log)
    if not args.roots:
        raise SystemExit("give at least one ROOT directory, including for --rollback")
    args.roots = [require_root(Path(root)) for root in args.roots]
    if args.rollback:
        return rollback(args, log)
    rules = Rules(args)
    entries = plan_tree(args.roots, rules, args, log)
    for e in entries:
        if e["status"] in ("conflict", "problem"):
            log.write(e["old"], ",".join(e["issues"]) or e["status"], "left unchanged", stage="plan", level="warning")
    if args.plan_out:
        write_plan(entries, args.plan_out)
        print(f"plan written: {args.plan_out}")
    preview(entries, args.preview)
    status = 0
    if args.apply:
        status = apply_plan(entries, args, log)
    else:
        print("dry run: nothing changed. Add --apply to rename.")
    if log.count:
        print(f"{log.count} entries logged to {args.error_log}", file=sys.stderr)
    return status


if __name__ == "__main__":
    raise SystemExit(main())

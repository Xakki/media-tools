#!/usr/bin/env python3
"""Shared helpers for the photo/video library tools.

Batches
  Every tool that walks many files works in batches (default 500 files, --batch-size).
  A batch is finished completely (changes made, verified, journal written) before the next one starts,
  so a stopped run loses nothing and can simply be started again. --max-batches N stops after N batches.

Error log (one JSON object per line, same format for every tool)
  {"time": "...", "tool": "photo_merge_sidecar", "stage": "write", "level": "error|warning",
   "path": "/path/to/library/...", "kind": "short machine-readable class", "message": "text from the tool",
   "batch": 3, "extra": {...}}
  Default file: errors.jsonl in the media-tools state directory (or --error-log). photo_repair.py reads this file.
"""
import json
import os
import sys
import time
from pathlib import Path

DEFAULT_BATCH = 500
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "media-tools"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "media-tools"
DEFAULT_ERROR_LOG = str(STATE_DIR / "errors.jsonl")


def require_root(path):
    root = path.resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"not a directory: {root}")
    return root


def within(root, path, *, allow_leaf_symlink=False):
    path = Path(path)
    resolved = path.parent.resolve() / path.name if allow_leaf_symlink else path.resolve()
    if not path.is_absolute() or not path.is_relative_to(root) or not resolved.is_relative_to(root) or path == root or ".." in path.parts:
        raise ValueError(f"path outside {root}: {path}")
    if resolved != path or (path.is_symlink() and not allow_leaf_symlink):
        raise ValueError(f"symlink not allowed: {path}")
    return path


def positive_int(value):
    number = int(value)
    if number < 1:
        raise ValueError("expected a positive integer")
    return number


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise ValueError("expected a nonnegative integer")
    return number


def add_batch_arguments(parser):
    parser.add_argument("--batch-size", type=positive_int, default=DEFAULT_BATCH, help="files per batch (default 500)")
    parser.add_argument("--max-batches", type=nonnegative_int, default=0, help="stop after this many batches (0 = all)")
    parser.add_argument("--error-log", default=DEFAULT_ERROR_LOG, help="JSONL error log (default: errors.jsonl in the media-tools state directory)")


def batches(items, size, max_batches=0, label="items"):
    """Yield (number, chunk); prints progress to stderr."""
    items = list(items)
    total = (len(items) + size - 1) // size
    for number in range(total):
        if max_batches and number >= max_batches:
            print(f"stopped after {max_batches} batches ({number * size} of {len(items)} {label})", file=sys.stderr, flush=True)
            return
        print(f"batch {number + 1}/{total} ({label} {number * size + 1}-{min(len(items), (number + 1) * size)} of {len(items)})",
              file=sys.stderr, flush=True)
        yield number + 1, items[number * size:(number + 1) * size]


class ErrorLog:
    def __init__(self, tool, path):
        self.tool = tool
        self.path = path
        self.count = 0

    def write(self, path, kind, message, stage="", level="error", batch=None, **extra):
        record = {"time": now(), "tool": self.tool, "stage": stage, "level": level, "path": str(path) if path else "",
                  "kind": kind, "message": str(message)[:1000], "batch": batch}
        if extra:
            record["extra"] = extra
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
        self.count += 1


def read_errors(path):
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]

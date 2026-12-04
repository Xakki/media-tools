"""Command dispatcher for the installed CLI."""
import argparse
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version

from . import autorotate, photo_dedupe, photo_merge_sidecar, photo_rename, repair, video_move_short, video_tool

COMMANDS = {
    "autorotate": (autorotate.main, "Normalize photo and video orientation from metadata"),
    "repair": (repair.main, "Diagnose media and repair separate copies"),
    "dedupe": (photo_dedupe.main, "Find and quarantine duplicates"),
    "rename": (photo_rename.main, "Normalize names"),
    "short-video": (video_move_short.main, "Quarantine short videos"),
    "sidecar": (photo_merge_sidecar.main, "Merge Google Takeout sidecars"),
    "video": (video_tool.main, "Inspect, render or stabilize one video"),
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        release = version("media-tools")
    except PackageNotFoundError:
        release = "0.1.0"
    parser = argparse.ArgumentParser(prog="media-tools", epilog="Run media-tools COMMAND --help for command options.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {release}")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (_, help_text) in COMMANDS.items():
        commands.add_parser(name, help=help_text)
    if not argv or argv[0] not in COMMANDS:
        parser.parse_args(argv)
        return 2
    name, *args = argv
    scopes = [[], ["info"], ["render"], ["stabilize"], ["inspect"], ["process"]] if name == "video" else [[]]
    if any(args == scope + ["--version"] for scope in scopes):
        print(f"media-tools {release}")
        return 0
    try:
        return COMMANDS[name][0](args) or 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(f"media-tools {name}: {error}", file=sys.stderr)
        return 1

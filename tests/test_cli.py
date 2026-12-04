"""CLI acceptance tests using only generated fixtures."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]
CONSOLE = os.environ.get("MEDIA_TOOLS_CONSOLE")
CLI = [str(Path(CONSOLE).resolve())] if CONSOLE else [sys.executable, "-m", "media_tools"]


class CliTest(unittest.TestCase):
    def setUp(self):
        scratch = PROJECT / "tmp"
        scratch.mkdir(exist_ok=True)
        directory = tempfile.TemporaryDirectory(prefix="cli-test-", dir=scratch)
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.env = dict(os.environ, XDG_STATE_HOME=str(self.work / "state"),
                        XDG_CACHE_HOME=str(self.work / "cache"), OMP_NUM_THREADS="2")

    def run_command(self, command, status=0):
        result = subprocess.run(command, cwd=self.work, env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, status, result.stdout + result.stderr)
        return result

    def cli(self, *args, status=0):
        return self.run_command(CLI + [str(arg) for arg in args], status=status)

    def test_help_version_and_invalid_command(self):
        self.assertIn("short-video", self.cli("--help").stdout)
        self.assertIn("--apply", self.cli("video", "stabilize", "--help").stdout)
        self.assertRegex(self.cli("--version").stdout, r"media-tools \d+\.\d+\.\d+")
        self.assertIn("invalid choice", self.cli("unknown", status=2).stderr)
        self.assertIn("--root", self.cli("dedupe", "--mode", "dup", status=2).stderr)

    def test_short_video_revert_only_restores_into_existing_directories(self):
        root = self.work / "library"
        held = root / "_short_video"
        held.mkdir(parents=True)
        (root / "existing").mkdir()
        occupied = root / "existing" / "occupied.mp4"
        occupied.write_bytes(b"original")
        records = []
        for index, folder, name in [(1, "missing/album", "held.mp4"), (2, "existing", "restore.mp4"),
                                    (3, "missing/album", "deleted.mp4"), (4, "existing", "occupied.mp4")]:
            for kind, filename in [("video", name), ("sidecar", name + ".supplemental-metadata.json")]:
                record = {"index": index, "name": f"{index}_{filename}", "kind": kind,
                          "from": str(root / folder / filename)}
                records.append(record)
                if (index, kind) != (3, "video"):
                    (held / record["name"]).write_bytes(kind.encode())
        journal = held / "move_info.jsonl"
        journal.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        original_journal = journal.read_bytes()
        args = ("short-video", "--root", root, "--revert")
        preview = self.cli(*args, status=1)
        self.assertEqual(journal.read_bytes(), original_journal)
        self.assertFalse((root / "missing").exists())
        self.assertFalse((root / "existing" / "restore.mp4").exists())
        self.assertFalse((held / "deleted.jsonl").exists())
        applied = self.cli(*args, "--apply", status=1)
        self.assertFalse((root / "missing").exists())
        self.assertEqual(preview.stdout.replace("would restore", "restored"), applied.stdout)
        self.assertIn("restored 2, deleted by hand 2", applied.stdout)
        self.assertIn("missing original directory 2", applied.stdout)
        for record in records:
            index, kind = record["index"], record["kind"]
            if index == 2:
                self.assertEqual(Path(record["from"]).read_bytes(), kind.encode())
                self.assertFalse((held / record["name"]).exists())
            elif (index, kind) == (3, "video"):
                self.assertFalse((held / record["name"]).exists())
            else:
                self.assertEqual((held / record["name"]).read_bytes(), kind.encode())
        self.assertEqual(occupied.read_bytes(), b"original")
        self.assertEqual([json.loads(line) for line in journal.read_text().splitlines()], records[:2] + records[6:])
        self.assertEqual([json.loads(line)["index"] for line in (held / "reverted.jsonl").read_text().splitlines()], [2, 2])
        self.assertEqual([json.loads(line)["index"] for line in (held / "deleted.jsonl").read_text().splitlines()], [3, 3])

    def test_exact_dedupe_saved_plan_staleness_apply_and_restore(self):
        root = self.work / "library"
        copies = root / "copies"
        copies.mkdir(parents=True)
        original = b"exact photo fixture"
        keeper, duplicate = root / "a.jpg", copies / "duplicate.jpg"
        for path in (keeper, duplicate):
            path.write_bytes(original)
        sidecar = copies / "duplicate.jpg.supplemental-metadata.json"
        sidecar.write_text('{}', encoding="utf-8")
        quarantine = root / "_duplicates"
        plans = self.work / "plans"

        self.cli("dedupe", "--root", root, "--mode", "dup", "--workdir", plans)
        plan, = plans.glob("dedupe-plan-dup-*.json")
        apply = ("dedupe", "--root", root, "--plan", plan, "--apply")
        self.assertEqual(duplicate.read_bytes(), original)
        self.assertFalse(quarantine.exists())

        for path in (keeper, duplicate):
            with self.subTest(stale=path.name):
                stamp = path.stat()
                path.write_bytes(b"!" * len(original))
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertIn("stale plan", self.cli(*apply, status=1).stderr)
                self.assertFalse(quarantine.exists())
                path.write_bytes(original)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

        self.cli(*apply)
        held = quarantine / "1_hash_duplicate.jpg"
        self.assertFalse(duplicate.exists())
        self.assertEqual(held.read_bytes(), original)
        self.assertTrue((quarantine / "move_info.jsonl").is_file())
        revert = ("dedupe", "--root", root, "--revert")
        self.cli(*revert)
        self.assertTrue(held.exists())
        self.cli(*revert, "--apply")
        self.assertFalse(held.exists())
        self.assertEqual(keeper.read_bytes(), duplicate.read_bytes())
        self.assertEqual(sidecar.read_text(encoding="utf-8"), '{}')

    def test_strict_video_stabilize(self):
        if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
            self.skipTest("FFmpeg and ffprobe are required")
        filters = self.run_command(["ffmpeg", "-hide_banner", "-filters"]).stdout
        encoders = self.run_command(["ffmpeg", "-hide_banner", "-encoders"]).stdout
        if not all(name in filters for name in ("vidstabdetect", "vidstabtransform", "testsrc2", "sine")) or "libx264" not in encoders:
            self.skipTest("required FFmpeg filters or libx264 unavailable")

        source = self.work / "source.mp4"
        output = self.work / "stabilized.mp4"
        self.run_command(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=15",
                          "-f", "lavfi", "-i", "sine=frequency=440", "-t", "2", "-c:v", "libx264", "-threads:v", "2",
                          "-c:a", "aac", "-movflags", "+faststart+use_metadata_tags", str(source)])
        original_hash = hashlib.sha256(source.read_bytes()).digest()
        self.cli("video", "stabilize", source, output)
        self.assertFalse(output.exists())
        result = json.loads(self.cli("video", "stabilize", source, output, "--apply").stdout)
        self.assertEqual(result["changes"], [])
        report = json.loads(Path(result["report"]).read_text(encoding="utf-8"))
        self.assertTrue(report["stabilized"])
        self.assertEqual(report["output_probe"]["format"]["tags"]["photoprism_stabilized"], "1")
        self.run_command(["ffmpeg", "-nostdin", "-v", "error", "-i", str(output), "-f", "null", "-"])
        self.cli("video", "stabilize", source, output, "--apply", status=1)
        self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), original_hash)

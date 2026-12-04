import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONSOLE = os.environ.get("MEDIA_TOOLS_CONSOLE")


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def snapshot(folder):
    return {path.name: digest(path) for path in folder.iterdir() if path.is_file()}


class NativeMediaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        originals = ROOT / "test/example"
        if originals.is_symlink() or not originals.is_dir():
            raise RuntimeError("Private input directory test/example is missing or is a symlink")
        cls.photos = sorted(p for p in originals.iterdir() if p.suffix.lower() in {".jpg", ".jpeg"})
        if len(cls.photos) < 2 or any(p.is_symlink() or not p.is_file() for p in cls.photos):
            raise RuntimeError("test/example must contain two or more private regular JPEG files")
        before = snapshot(originals)
        cls.addClassCleanup(lambda: cls().assertEqual(snapshot(originals), before, "Originals changed"))
        output = ROOT / "test/example-fixed"
        output.mkdir(mode=0o700, exist_ok=True)
        if output.is_symlink():
            raise RuntimeError("test/example-fixed must not be a symlink")
        cls.artifacts = Path(tempfile.mkdtemp(prefix="native-", dir=output))
        print(f"Artifacts: {cls.artifacts.relative_to(ROOT)}", flush=True)
        cls.env = dict(os.environ, XDG_STATE_HOME=str(cls.artifacts / "state"),
                       XDG_CACHE_HOME=str(cls.artifacts / "cache"), TMPDIR=str(cls.artifacts))
        for tool, option in (("ffmpeg", "-version"), ("ffprobe", "-version"),
                             ("czkawka_cli", "--version"), ("exiftool", "-ver")):
            cls.command(tool, option)
        for feature in ("vidstabdetect", "vidstabtransform"):
            if feature not in cls.command("ffmpeg", "-hide_banner", "-filters"):
                raise RuntimeError(f"FFmpeg lacks {feature}")
        if " libx264 " not in cls.command("ffmpeg", "-hide_banner", "-encoders"):
            raise RuntimeError("FFmpeg lacks libx264")

    @classmethod
    def command(cls, *args):
        argv = list(map(str, args))
        result = subprocess.run(argv, env=cls.env, cwd=cls.artifacts, capture_output=True, text=True, timeout=180)
        if result.returncode:
            raise AssertionError(f"{argv}: exit {result.returncode}\n{result.stdout}\n{result.stderr}")
        return result.stdout

    def cli(self, *args):
        entry = [CONSOLE] if CONSOLE else [sys.executable, "-m", "media_tools"]
        return self.command(*entry, *args)

    def folder(self):
        folder = self.artifacts / self._testMethodName
        folder.mkdir()
        return folder

    def video(self, output, duration, *, scene="testsrc2", crf=18, audio=False):
        sound = ["-f", "lavfi", "-i", "sine=frequency=440", "-c:a", "aac"] if audio else []
        self.command("ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"{scene}=size=320x240:rate=15",
                     *sound, "-t", duration, "-pix_fmt", "yuv420p", "-c:v", "libx264", "-threads:v", "2",
                     "-crf", crf, "-metadata", f"comment=Synthetic fixture CRF {crf}",
                     "-movflags", "+faststart+use_metadata_tags", output)

    def probe(self, path):
        return json.loads(self.command("ffprobe", "-v", "error", "-count_frames", "-show_format", "-show_streams",
                                       "-of", "json", path))

    def dedupe(self, mode, root, pairs):
        args = ("dedupe", "--root", root, "--mode", mode, "--workdir", root.parent / "plans",
                "--czkawka", "czkawka_cli")
        before = snapshot(root)
        self.cli(*args)
        self.assertEqual(snapshot(root), before)
        plan, = (root.parent / "plans").glob("dedupe-plan-*.json")
        moves = json.loads(plan.read_text())["moves"]
        self.assertCountEqual([frozenset((Path(row["move"]).name, Path(row["keep"]).name))
                               for row in moves], pairs)
        self.cli("dedupe", "--root", root, "--plan", plan, "--apply")
        after = before.copy()
        for row in moves:
            moved = Path(row["move"])
            self.assertFalse(moved.exists())
            self.assertEqual([digest(p) for p in (root / "_duplicates").rglob(f"*{moved.name}")],
                             [after.pop(moved.name)])
        self.assertEqual(snapshot(root), after)

    def test_exact_photo_and_video(self):
        root = self.folder() / "library"
        root.mkdir()
        shutil.copyfile(self.photos[0], root / "photo-a.jpg")
        shutil.copyfile(root / "photo-a.jpg", root / "photo-b.jpg")
        self.video(root / "synthetic-a.mp4", 2)
        shutil.copyfile(root / "synthetic-a.mp4", root / "synthetic-b.mp4")
        self.dedupe("dup", root, [{"photo-a.jpg", "photo-b.jpg"}, {"synthetic-a.mp4", "synthetic-b.mp4"}])

    def test_similar_photo(self):
        root = self.folder() / "library"
        root.mkdir()
        source = root / "photo-original.jpg"
        derivative = root / "photo-derivative.jpg"
        shutil.copyfile(self.photos[0], source)
        shutil.copyfile(self.photos[-1], root / "photo-unrelated.jpg")
        shutil.copyfile(source, derivative)
        self.command("exiftool", "-overwrite_original", "-Comment=Integration fixture derivative", derivative)
        self.assertNotEqual(digest(source), digest(derivative))
        self.dedupe("image", root, [{source.name, derivative.name}])

    def test_similar_video(self):
        root = self.folder() / "library"
        root.mkdir()
        a, b, negative = (root / f"synthetic-{label}.mp4" for label in ("original", "derivative", "unrelated"))
        self.video(a, 35)
        self.video(b, 35, crf=22)
        self.video(negative, 35, scene="mandelbrot")
        self.assertNotEqual(digest(a), digest(b))
        self.assertEqual([float(self.probe(path)["format"]["duration"]) for path in (a, b, negative)], [35] * 3)
        self.dedupe("video", root, [{a.name, b.name}])

    def test_short_video_strict_threshold(self):
        root = self.folder()
        for label, seconds in (("below", 4.8), ("exact", 5), ("above", 5.2)):
            path = root / f"synthetic-{label}.mp4"
            self.video(path, seconds)
            self.assertEqual(float(self.probe(path)["format"]["duration"]), seconds)
        before = snapshot(root)
        args = ("short-video", "--root", root, "--max-seconds", 5)
        preview = self.cli(*args)
        self.assertIn("synthetic-below.mp4", preview)
        self.assertNotIn("synthetic-exact.mp4", preview)
        self.assertNotIn("synthetic-above.mp4", preview)
        self.assertEqual(snapshot(root), before)
        self.cli(*args, "--apply")
        removed = before.pop("synthetic-below.mp4")
        self.assertEqual(snapshot(root), before)
        held, = (root / "_short_video").rglob("*.mp4")
        self.assertEqual(digest(held), removed)

    def test_stabilize(self):
        root = self.folder()
        source, output = root / "synthetic-source.mp4", root / "synthetic-stabilized.mp4"
        self.video(source, 2, audio=True)
        hash_before = digest(source)
        self.cli("video", "stabilize", source, output)
        self.assertFalse(output.exists())
        result = json.loads(self.cli("video", "stabilize", source, output, "--apply"))
        self.assertEqual(result["changes"], [])
        self.assertTrue(json.loads(Path(result["report"]).read_text())["stabilized"])
        original, fixed = self.probe(source), self.probe(output)
        self.assertEqual(fixed["format"]["tags"]["photoprism_stabilized"], "1")
        self.assertEqual(fixed["format"]["duration"], original["format"]["duration"])
        fields = ("codec_name", "width", "height", "nb_read_frames")
        self.assertEqual([[s.get(k) for k in fields] for s in fixed["streams"]],
                         [[s.get(k) for k in fields] for s in original["streams"]])
        self.command("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", output, "-f", "null", "-")
        self.assertEqual(digest(source), hash_before)

    def test_rename(self):
        root = self.folder()
        source = root / "Photo Example.JPG"
        shutil.copyfile(self.photos[0], source)
        before = snapshot(root)
        journal = root.parent / "rename-journal.jsonl"
        args = ("rename", root, "--spaces", "_", "--case", "lower", "--ext", "lower", "--journal", journal)
        self.cli(*args)
        self.assertEqual(snapshot(root), before)
        self.cli(*args, "--apply")
        self.assertEqual(snapshot(root), {"photo_example.jpg": before[source.name]})

    def test_takeout_metadata(self):
        root = self.folder()
        photo = root / "photo.jpg"
        shutil.copyfile(self.photos[0], photo)
        self.command("exiftool", "-overwrite_original", "-all=", photo)
        sidecar = root / "photo.jpg.supplemental-metadata.json"
        sidecar.write_text(json.dumps({"title": photo.name, "description": "Synthetic Takeout description",
                                      "photoTakenTime": {"timestamp": "1700000000"},
                                      "geoData": {"latitude": -12.5, "longitude": 34.25}}))
        options = ("-j", "-n", "-DateTimeOriginal", "-OffsetTimeOriginal", "-ImageDescription",
                   "-GPSLatitude", "-GPSLongitude")
        before = snapshot(root)
        self.assertEqual(set(json.loads(self.command("exiftool", *options, photo))[0]), {"SourceFile"})
        self.cli("sidecar", "--root", root)
        self.assertEqual(snapshot(root), before)
        self.cli("sidecar", "--root", root, "--apply")
        tags = json.loads(self.command("exiftool", *options, photo))[0]
        tags.pop("SourceFile")
        self.assertEqual(tags, {"DateTimeOriginal": "2023:11:14 22:13:20", "OffsetTimeOriginal": "+00:00",
                                "ImageDescription": "Synthetic Takeout description", "GPSLatitude": -12.5,
                                "GPSLongitude": 34.25})
        self.assertFalse(sidecar.exists())
        archived, = (root / "_merged_sidecars").rglob(sidecar.name)
        self.assertEqual(digest(archived), before[sidecar.name])


if __name__ == "__main__":
    unittest.main(verbosity=2)

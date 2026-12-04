"""Проверка Make на изолированной копии обвязки и синтетических файлах."""

import json
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class MakeTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="media-make-")
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.checkout = self.work / "checkout"
        (self.checkout / "tools").mkdir(parents=True)
        for name in ("Makefile", "tools/make_media.py"):
            shutil.copyfile(PROJECT / name, self.checkout / name)
        (self.checkout / "src").symlink_to(PROJECT / "src", target_is_directory=True)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.work), "LANG": "C.UTF-8",
                    "XDG_STATE_HOME": str(self.work / "state"), "XDG_CACHE_HOME": str(self.work / "cache")}

    def make(self, *args, ok=True, env=None, stdin=""):
        result = subprocess.run(["make", "--no-print-directory", f"PYTHON={sys.executable}", *args],
                                cwd=self.checkout, env={**self.env, **(env or {})}, input=stdin,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0 if ok else 2, result.stdout + result.stderr)
        return result

    def test_help_and_existing_routes_ignore_missing_profile(self):
        targets = {"dedupe", "dedupe-plan", "dedupe-apply", "video-info"}
        for name in ("dedupe-revert", "rename", "rename-rollback", "short-video", "short-video-revert",
                     "sidecar", "sidecar-revert", "video-render", "video-stabilize"):
            targets.update((name, f"{name}-apply"))
        absent = "ENV_FILE=missing.env"
        help_text = self.make(absent).stdout
        for target in targets:
            self.assertIn(target, help_text.split())
        recipes = self.make("-n", *sorted(targets), "test-media", "install-natives",
                            "docs-stage", "docs-diff", "docs-publish", absent).stdout
        self.assertEqual(set(recipes.count(f"tools/make_media.py {t}\n") for t in targets), {1})
        for script in ("test/test_native.py", "sh tools/setup-native.sh", "tools/docs_publish.py docs-stage",
                       "tools/docs_publish.py docs-diff", "tools/docs_publish.py docs-publish"):
            self.assertIn(script, recipes)
        self.assertIn("ENV_FILE:", self.make("rename", absent, ok=False).stderr)

    def test_dedupe_literal_profile_check_apply_and_revert(self):
        library = self.work / "Фото $HOME #; $(touch SENTINEL) 'copy'"
        (library / "copies").mkdir(parents=True)
        first, second = library / "first.jpg", library / "copies/copy.jpg"
        for file in (first, second):
            file.write_bytes(b"synthetic duplicate")
        profile = self.work / "chosen $(shell touch MAKE_SENTINEL) #.env"
        plans = self.work / "generated plans #"
        source = (f'LIBRARY="{library}"\nDEDUPE_OPTS=\'--workdir "{plans}"\'\n'
                  'PATH=/nonexistent\nMODE=$(touch SENTINEL)\nAPPLY=1\n')
        profile.write_text(source, encoding="utf-8")
        profile_arg = f"ENV_FILE={profile}"
        self.make("dedupe", profile_arg)
        plan, = plans.glob("dedupe-plan-dup-*.json")
        self.assertFalse((library / "_duplicates").exists())
        self.assertIn("1 valid moves", self.make("dedupe-plan", profile_arg, f"DEDUPE_PLAN={plan}").stderr)
        self.assertTrue(second.is_file())
        self.make("dedupe-apply", profile_arg, f"DEDUPE_PLAN={plan}")
        self.assertFalse(second.exists())
        self.make("dedupe-revert", profile_arg)
        self.assertFalse(second.exists())
        self.make("dedupe-revert-apply", profile_arg)
        self.assertEqual(second.read_bytes(), first.read_bytes())
        self.assertEqual(profile.read_text(encoding="utf-8"), source)
        for sentinel in ("SENTINEL", "MAKE_SENTINEL"):
            self.assertFalse((self.checkout / sentinel).exists())

    def test_precedence_and_rename_rollback(self):
        profile_root, env_root = self.work / "profile copy", self.work / "env copy"
        for root in (profile_root, env_root):
            root.mkdir()
            (root / "Name.JPG").touch()
        journal = self.work / "rename journal #.jsonl"
        (self.checkout / ".env").write_text(f"LIBRARY='{profile_root}'\nRENAME_OPTS=--ext lower\n"
                                            f"RENAME_JOURNAL='{journal}'\n", encoding="utf-8")
        overridden = {"LIBRARY": str(env_root)}
        self.assertIn("Name.jpg", self.make("rename").stdout)
        self.make("rename-apply", env=overridden)
        self.assertTrue((env_root / "Name.jpg").is_file())
        self.assertTrue((profile_root / "Name.JPG").is_file())
        self.make("rename-rollback", env=overridden)
        self.assertTrue((env_root / "Name.jpg").is_file())
        self.make("rename-rollback-apply", f"LIBRARY={env_root}", env={"LIBRARY": str(profile_root)})
        self.assertTrue((env_root / "Name.JPG").is_file())
        for args, env in (([], {"LIBRARY": ""}), (["LIBRARY="], overridden)):
            self.assertIn("Не заданы: LIBRARY", self.make("rename", *args, env=env, ok=False).stderr)

    def test_non_tty_missing_and_managed_options_fail_before_side_effects(self):
        library = self.work / "copy"
        library.mkdir()
        file = library / "Name.JPG"
        file.touch()
        result = self.make("dedupe-apply", ok=False, stdin=f"{library}\nunused\n")
        self.assertIn("LIBRARY, DEDUPE_PLAN", result.stderr)
        self.assertNotIn("(путь)", result.stderr)
        result = self.make("dedupe-apply", f"LIBRARY={library}", "DEDUPE_PLAN=missing.json", ok=False)
        self.assertIn("DEDUPE_PLAN: нужен существующий файл", result.stderr)
        for rejected in ("--apply", "--app", "--root=/", "--rollback file", "--revert", "--plan=ignored",
                         "--ext lower /", "--ext --apply", "--rest"):
            with self.subTest(rejected=rejected):
                result = self.make("rename", f"LIBRARY={library}", f"RENAME_OPTS={rejected}", ok=False)
                self.assertIn("RENAME_OPTS:", result.stderr)
        result = self.make("rename", f"LIBRARY={library}", f"RENAME_OPTS=--plan-out {file}", ok=False)
        self.assertIn("за пределы LIBRARY", result.stderr)
        self.assertTrue(file.is_file())
        self.assertEqual(file.read_bytes(), b"")
        self.assertFalse((self.work / "state").exists())

    def test_tty_path_and_eof(self):
        library = self.work / "Папка $ #"
        library.mkdir()
        (library / "Name.JPG").touch()
        for answer, status, expected in ((f"{library}\n", 0, "Name.jpg"), ("\x04", 2, "EOF")):
            with self.subTest(answer=answer):
                master, slave = pty.openpty()
                try:
                    with subprocess.Popen(["make", f"PYTHON={sys.executable}", "rename", "RENAME_OPTS=--ext lower"],
                                          cwd=self.checkout, env=self.env, stdin=slave, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE) as proc:
                        try:
                            assert proc.stderr is not None
                            prompt = b""
                            marker = "LIBRARY (путь): ".encode()
                            while marker not in prompt:
                                self.assertTrue(select.select([proc.stderr], [], [], 5)[0], prompt)
                                chunk = os.read(proc.stderr.fileno(), 4096)
                                self.assertTrue(chunk, prompt)
                                prompt += chunk
                            os.write(master, answer.encode())
                            stdout, stderr = proc.communicate(timeout=10)
                            self.assertEqual(proc.returncode, status, (stdout, stderr))
                            self.assertIn(expected.encode(), stdout + stderr)
                        finally:
                            if proc.poll() is None:
                                proc.kill()
                finally:
                    os.close(master)
                    os.close(slave)
        self.assertTrue((library / "Name.JPG").is_file())

    def test_video_info_uses_local_probe_and_literal_input(self):
        video = self.work / "файл $ #.mp4"
        video.touch()
        probe = self.checkout / ".tools/bin/ffprobe"
        probe.parent.mkdir(parents=True)
        probe.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps({{'input': sys.argv[-1]}}))\n",
                         encoding="utf-8")
        probe.chmod(0o755)
        result = self.make("video-info", f"VIDEO_INPUT={video}")
        self.assertEqual(json.loads(result.stdout), {"input": str(video)})

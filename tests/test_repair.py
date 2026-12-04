import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from media_tools import repair, video_tool


PROJECT = Path(__file__).resolve().parents[1]
BIN = PROJECT / '.tools/bin'
ENV = dict(os.environ, PATH=f'{BIN}{os.pathsep}{os.environ["PATH"]}')


def native(*args):
    return subprocess.run(args, env=ENV, check=True, capture_output=True)


def hashes(root):
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob('*') if path.is_file() and not path.is_symlink()}


@unittest.skipUnless(all(shutil.which(x, path=ENV['PATH']) for x in ('ffmpeg', 'ffprobe', 'exiftool', 'make')),
                     'нужны FFmpeg, ExifTool и Make')
class RepairTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / 'library'
        self.root.mkdir()
        self.output = self.base / 'output'
        self.envfile = self.base / 'profile.env'
        self.envfile.write_text('')
        self.log = self.base / 'repair.jsonl'

    def make(self, target='repair', *opts, code=0):
        cmd = ['make', '--no-print-directory', target, f'ENV_FILE={self.envfile}', f'LIBRARY={self.root}',
               f'REPAIR_OUTPUT={self.output}', 'REPAIR_OPTS=' + ' '.join((f'--error-log {self.log}', *opts))]
        result = subprocess.run(cmd, env=ENV, cwd=PROJECT, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertTrue(result.stdout, result.stderr)
        return json.loads(result.stdout)

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def still(self, codec, path, *args):
        native('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=red:s=32x24', '-frames:v', '1',
               '-c:v', codec, '-threads', '1', *args, str(path))

    def clip(self, path, *args):
        native('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=32x24:r=10:d=0.8',
               '-f', 'lavfi', '-i', 'sine=d=0.8', '-c:v', 'libx264', '-bf', '0', '-threads', '1', '-c:a', 'aac',
               '-metadata', 'title=fixture', *args, str(path))

    def test_make_dry_only_problems(self):
        self.still('mjpeg', self.root / 'good.jpg')
        self.clip(self.root / 'good.mp4')
        shutil.copyfile(self.root / 'good.jpg', self.root / 'wrong.heic')
        (self.root / 'zero.mov').touch()
        (self.root / 'unrelated.json').write_text('invalid')
        (self.root / '_bad').mkdir()
        (self.root / '_bad/ignored.jpg').touch()
        (self.root / 'link.jpg').symlink_to(self.root / 'zero.mov')
        before = hashes(self.root)
        result = self.make('repair', '--fallback', '--batch-size 1', code=2)
        self.assertEqual(result, {'warning': {'wrong-extension': 1}, 'error': {'empty': 1}})
        self.assertEqual([(Path(r['path']).name, r['batch']) for r in self.rows()], [('wrong.heic', 3), ('zero.mov', 4)])
        self.assertFalse(self.output.exists())
        self.assertEqual(hashes(self.root), before)

    def test_copy_sidecar_and_collision(self):
        original = self.root / 'shot.heic'
        self.still('mjpeg', original, '-f', 'image2')
        sidecar = original.with_name(original.name + '.supplemental-metadata.json')
        sidecar.write_text(json.dumps({'title': original.name, 'photoTakenTime': {'timestamp': '123'}}))
        before = hashes(self.root)
        self.output.mkdir(mode=0o700)
        self.assertEqual(self.make('repair-apply')['repaired'], 1)
        self.assertEqual(hashes(self.output), {'shot.jpg': before[original.name],
                                             'shot.jpg.supplemental-metadata.json': before[sidecar.name]})
        self.assertEqual(self.make('repair-apply', code=2)['error'], {'target-exists': 1})
        self.assertEqual(hashes(self.root), before)
        native('ffmpeg', '-v', 'error', '-xerror', '-i', str(self.output / 'shot.jpg'), '-f', 'null', '-')

    def test_error_log_selection_and_no_follow(self):
        self.still('mjpeg', self.root / 'selected.heic', '-f', 'image2')
        (self.root / 'alias.heic').symlink_to(self.root / 'selected.heic')
        (self.root / 'unselected.jpg').touch()
        incoming = self.base / 'incoming.jsonl'
        rows = [json.dumps({'path': name, 'level': 'error', 'kind': 'fixture'})
                for name in ('selected.heic', 'selected.heic', 'alias.heic', '../elsewhere.jpg')]
        incoming.write_text('bad-json\n' + '\n'.join(rows))
        result = self.make('repair', f'--errors {incoming}', code=2)
        self.assertEqual(result, {'warning': {'wrong-extension': 1},
                                  'error': {'invalid-selection': 1, 'io-error': 1, 'malformed-log-row': 1}})
        self.assertFalse(self.output.exists())
        self.assertEqual(len(self.rows()), 4)

    def test_fragmented_repack_preserves_packets(self):
        original = self.root / 'clip.mp4'
        self.clip(original, '-af', 'atrim=end_sample=34816', '-movflags', '+frag_keyframe+delay_moov')
        self.output.mkdir(mode=0o700)
        before = hashes(self.root)
        result = self.make('repair-apply')
        self.assertEqual(result, {'warning': {'fragmented-container': 1}, 'error': {}, 'repaired': 1})
        target = self.output / original.name
        for index in (0, 1):
            self.assertEqual(video_tool.packet_signatures(original, index), video_tool.packet_signatures(target, index))
        self.assertEqual(video_tool.inspect(target)['format']['tags']['title'], 'fixture')
        self.assertEqual(hashes(self.root), before)
        self.assertNotIn(b'moof', target.read_bytes())

    def test_jpeg_repairs_only_reproduced_non_orientation_warning(self):
        fixture = self.root / 'tagged.jpg'
        self.still('mjpeg', fixture)
        native('exiftool', '-overwrite_original', '-DateTimeOriginal=2020:12:30 12:00:00', '-GPSLatitude=55',
               '-GPSLatitudeRef=N', '-GPSLongitude=37', '-GPSLongitudeRef=E', '-Orientation#=6',
               '-ExifImageWidth=32', '-ExifImageHeight=24', str(fixture))
        expected = fixture.read_bytes()
        raw = bytearray(expected)
        offset = raw.index(b'Exif\x00\x00') + 6
        order = 'big' if raw[offset:offset + 2] == b'MM' else 'little'
        start = offset + int.from_bytes(raw[offset + 4:offset + 8], order) + 2
        pos = start + 12
        raw[pos:pos + 24] = raw[pos + 12:pos + 24] + raw[pos:pos + 12]
        fixture.write_bytes(raw)
        ambiguous = self.root / 'orientation.jpg'
        declined = bytearray(expected)
        declined[start:start + 24] = declined[start + 12:start + 24] + declined[start:start + 12]
        ambiguous.write_bytes(declined)
        self.output.mkdir(mode=0o700)
        result = self.make('repair-apply', code=2)
        self.assertEqual(result, {'warning': {'jpeg-ifd-order': 1}, 'error': {'jpeg-metadata': 1}, 'repaired': 1})
        self.assertEqual((self.output / fixture.name).read_bytes(), expected)
        self.assertEqual(fixture.read_bytes(), raw)
        self.assertFalse((self.output / ambiguous.name).exists())

    def test_video_fallback_runs_strict_native_render_after_mux_refusal(self):
        base = self.base / 'base.mp4'
        source = self.root / 'clip.mp4'
        self.clip(base, '-c:v', 'mpeg4', '-af', 'atrim=end_sample=34816')
        native('ffmpeg', '-v', 'error', '-i', str(base), '-map', '0', '-c', 'copy', '-metadata:s:v:0', 'encoder=',
               '-movflags', '+frag_keyframe+delay_moov', str(source))
        before = hashes(self.root)
        self.output.mkdir(mode=0o700)
        actual_run = repair.run

        def refuse_mux(cmd):
            if '-copy_unknown' in cmd and cmd[-1].endswith('/candidate.mp4'):
                raise repair.Issue('native-error', 'codec not currently supported in container')
            return actual_run(cmd)

        args = ['--root', str(self.root), '--output-dir', str(self.output), '--error-log', str(self.log), '--apply']
        with patch.object(repair, 'run', side_effect=refuse_mux), \
                patch.object(video_tool, 'render_video', wraps=video_tool.render_video) as render:
            self.assertEqual(repair.main(args), 1)
            render.assert_not_called()
            self.assertEqual(list(self.output.iterdir()), [])
            self.assertEqual(repair.main([*args, '--fallback']), 0)
            render.assert_called_once()
        target = self.output / source.name
        self.assertEqual(list(self.output.iterdir()), [target])
        info = video_tool.inspect(target)
        self.assertEqual(info['streams'][0]['codec_name'], 'h264')
        self.assertEqual(info['format']['tags']['title'], 'fixture')
        self.assertEqual(video_tool.packet_signatures(source, 1), video_tool.packet_signatures(target, 1))
        self.assertEqual(hashes(self.root), before)

    def test_png_jpeg_fallback_is_explicit_and_constrained(self):
        self.still('png', self.root / 'opaque.jpg', '-pix_fmt', 'rgb24', '-f', 'image2')
        self.still('png', self.root / 'alpha.jpg', '-pix_fmt', 'rgba', '-f', 'image2')
        # Убираем вспомогательные чанки только из синтетической непрозрачной фикстуры.
        fixture = self.root / 'opaque.jpg'
        raw = fixture.read_bytes()
        plain = bytearray(raw[:8])
        pos = 8
        while pos < len(raw):
            end = pos + 12 + int.from_bytes(raw[pos:pos + 4], 'big')
            if raw[pos + 4:pos + 8] in {b'IHDR', b'IDAT', b'IEND'}:
                plain.extend(raw[pos:end])
            pos = end
        fixture.write_bytes(plain)
        before = hashes(self.root)
        self.output.mkdir(mode=0o700)
        self.assertEqual(self.make('repair-apply', '--path opaque.jpg')['repaired'], 1)
        self.assertEqual((self.output / 'opaque.png').read_bytes(), plain)
        result = self.make('repair-apply', '--fallback', code=2)
        self.assertEqual(result['repaired'], 1)
        self.assertEqual(result['error'], {'no-safe-jpeg': 1})
        stream = video_tool.inspect(self.output / 'opaque.jpg')['streams'][0]
        self.assertEqual((stream['codec_name'], stream['width'], stream['height']), ('mjpeg', 32, 24))
        self.assertFalse((self.output / 'alpha.jpg').exists())
        self.assertEqual(hashes(self.root), before)

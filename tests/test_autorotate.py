"""Нативная проверка пакетного автоповорота на синтетических файлах."""

import hashlib
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from media_tools import autorotate, repair
from media_tools.video_tool import inspect, packet_signatures


PROJECT = Path(__file__).resolve().parents[1]
TOOLS = ('ffmpeg', 'ffprobe', 'exiftool', 'jpegtran', 'make')


def run(*args, check=True):
    return subprocess.run(args, cwd=PROJECT, capture_output=True, text=True, check=check)


def hashes(root):
    return {path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob('*') if path.is_file() and not path.is_symlink()}


@unittest.skipUnless(all(shutil.which(tool) for tool in TOOLS), 'Нужны FFmpeg, ExifTool и jpegtran')
class AutorotateTest(unittest.TestCase):
    def test_native_make_plan_apply_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as work:
            parent = Path(work)
            source, output = parent / 'source library', parent / 'output library'
            album = source / 'album'
            album.mkdir(parents=True)
            output.mkdir()
            profile = parent / 'fixture.env'
            profile.write_text(f'LIBRARY="{source}"\nAUTOROTATE_OUTPUT="{output}"\n')
            args = (f'ENV_FILE={profile}',)
            photo = album / 'photo.jpg'
            run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=64x48', '-frames:v', '1', photo)
            for angle in range(1, 9):
                path = album / f'{angle}.jpg'
                shutil.copyfile(photo, path)
                run('exiftool', '-overwrite_original', f'-Orientation#={angle}',
                    '-DateTimeOriginal=2024:01:02 03:04:05', path)
            (album / 'raw.heic').write_bytes(b'unsupported')
            for dirname in ('.hidden', '_duplicates'):
                ignored = source / dirname
                ignored.mkdir()
                shutil.copyfile(album / '6.jpg', ignored / 'ignored.jpg')
            (source / 'alias').symlink_to(album, target_is_directory=True)
            (album / 'alias.jpg').symlink_to(album / '6.jpg')
            base = parent / 'base.mp4'
            movie = album / 'movie.mp4'
            run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=64x48:r=12', '-f', 'lavfi',
                '-i', 'sine', '-t', '1', '-c:v', 'libx264', '-c:a', 'aac', base)
            run('ffmpeg', '-v', 'error', '-display_rotation', '90', '-i', base, '-map', '0', '-c', 'copy', movie)
            original = inspect(movie)
            self.assertEqual(original['streams'][0]['side_data_list'][0]['rotation'], 90)
            snapshot = hashes(source)
            plan = run('make', 'autorotate', *args).stdout
            self.assertIn('plan=8 written=0 skip=3 unsupported=1 error=0', plan)
            self.assertNotIn('\nplan:', '\n' + plan)
            self.assertNotIn('\nskip:', '\n' + plan)
            self.assertEqual(list(output.iterdir()), [])
            self.assertEqual(hashes(source), snapshot)
            malicious_opts = run('make', 'autorotate', *args, 'AUTOROTATE_OPTS=--apply', check=False)
            self.assertNotEqual(malicious_opts.returncode, 0)
            self.assertEqual(list(output.iterdir()), [])
            applied = run('make', 'autorotate-apply', *args).stdout
            self.assertIn('written=8 skip=3 unsupported=1 error=0', applied)
            for angle in range(2, 9):
                result = output / 'album' / f'{angle}.jpg'
                tags, = json.loads(run('exiftool', '-j', '-n', '-Orientation', '-ImageWidth', '-ImageHeight',
                                       '-DateTimeOriginal', result).stdout)
                self.assertEqual(tags['Orientation'], 1)
                self.assertEqual(tags['DateTimeOriginal'], '2024:01:02 03:04:05')
                self.assertEqual((tags['ImageWidth'], tags['ImageHeight']), (64, 48) if angle <= 4 else (48, 64))
            result_movie = output / 'album' / 'movie.mp4'
            result = inspect(result_movie)
            video, audio = result['streams']
            self.assertEqual((video['width'], video['height'], video['nb_frames'], video['duration']),
                             (48, 64, '12', '1.000000'))
            self.assertFalse(any('rotation' in item for item in video.get('side_data_list', [])))
            self.assertEqual(audio['codec_name'], 'aac')
            self.assertEqual(packet_signatures(movie, 1), packet_signatures(result_movie, 1))
            self.assertEqual(hashes(source), snapshot)
            derivatives = hashes(output)
            rerun = run('make', 'autorotate-apply', *args).stdout
            self.assertIn('written=0 skip=11 unsupported=1 error=0', rerun)
            self.assertEqual(hashes(output), derivatives)

    def test_output_scope_and_unsafe_destination(self):
        with tempfile.TemporaryDirectory() as work:
            parent = Path(work)
            root, output = parent / 'src', parent / 'out'
            album = root / 'album'
            album.mkdir(parents=True)
            output.mkdir()
            photo = album / 'photo.jpg'
            run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=64x48', '-frames:v', '1', photo)
            run('exiftool', '-overwrite_original', '-Orientation#=6', photo)
            (output / 'album').symlink_to(album, target_is_directory=True)
            for destination in (album, parent, output):
                ret = run('make', 'autorotate-apply', f'LIBRARY={root}', f'AUTOROTATE_OUTPUT={destination}', check=False)
                self.assertNotEqual(ret.returncode, 0, ret.stdout)
            self.assertEqual(list(album.iterdir()), [photo])
            (output / 'album').unlink()
            (output / 'album').mkdir()
            collision = output / 'album' / 'photo.jpg'
            collision.symlink_to(parent / 'nonexistent')
            ret = run('make', 'autorotate-apply', f'LIBRARY={root}', f'AUTOROTATE_OUTPUT={output}')
            self.assertIn('written=0 skip=1', ret.stdout)
            self.assertTrue(collision.is_symlink())
            self.assertFalse((parent / 'nonexistent').exists())

    def test_jpeg_imperfect_transform_does_not_crop(self):
        with tempfile.TemporaryDirectory() as work:
            parent = Path(work)
            source, output = parent / 'source', parent / 'output'
            source.mkdir()
            output.mkdir()
            photo = source / 'odd.jpg'
            run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=s=65x49', '-frames:v', '1', photo)
            run('exiftool', '-overwrite_original', '-Orientation#=3', photo)
            snapshot = hashes(source)
            ret = run('make', 'autorotate-apply', f'LIBRARY={source}', f'AUTOROTATE_OUTPUT={output}', check=False)
            self.assertNotEqual(ret.returncode, 0)
            self.assertIn('transformation is not perfect', ret.stdout)
            self.assertEqual(list(output.iterdir()), [])
            self.assertEqual(hashes(source), snapshot)

    def test_mov_and_m4v_right_angles(self):
        with tempfile.TemporaryDirectory() as work:
            parent = Path(work)
            source, output = parent / 'source', parent / 'output'
            source.mkdir()
            output.mkdir()
            base = parent / 'base.mp4'
            run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=64x48:r=12', '-t', '1',
                '-c:v', 'libx264', base)
            cases = [('clip.mov', '180', 'mov', (64, 48)), ('clip.m4v', '-90', 'mp4', (48, 64))]
            for name, angle, container, _ in cases:
                run('ffmpeg', '-v', 'error', '-display_rotation', angle, '-i', base,
                    '-c', 'copy', '-f', container, source / name)
            ret = run('make', 'autorotate-apply', f'LIBRARY={source}', f'AUTOROTATE_OUTPUT={output}')
            self.assertIn('written=2 skip=0 unsupported=0 error=0', ret.stdout)
            for name, _, _, size in cases:
                video, = inspect(output / name)['streams']
                self.assertEqual((video['width'], video['height']), size)
                self.assertEqual(video['nb_frames'], '12')
                self.assertFalse(any('rotation' in item for item in video.get('side_data_list', [])))

    def test_exact_jpeg_repair_is_apply_only_and_retry_is_once(self):
        with tempfile.TemporaryDirectory() as work:
            root, output = Path(work) / 'source', Path(work) / 'output'
            root.mkdir()
            output.mkdir()
            photo = root / 'rotate.jpg'
            run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=64x48', '-frames:v', '1', photo)
            run('exiftool', '-overwrite_original', '-Orientation#=6', '-ExifImageWidth=64', '-ExifImageHeight=48',
                '-DateTimeOriginal=2024:01:02 03:04:05', photo)
            clean = bytearray(photo.read_bytes())
            base = clean.index(b'Exif\x00\x00') + 6
            order = 'big' if clean[base:base + 2] == b'MM' else 'little'
            start = base + int.from_bytes(clean[base + 4:base + 8], order) + 2

            def disordered(index):
                raw = clean.copy()
                pos = start + 12 * index
                raw[pos:pos + 24] = raw[pos + 12:pos + 24] + raw[pos:pos + 12]
                return raw

            photo.write_bytes(disordered(1))
            declined = root / 'declined.jpg'
            declined.write_bytes(disordered(0))
            original = hashes(root)
            args = ['--root', str(root), '--output-dir', str(output)]
            with patch.object(repair, 'sort_ifd', wraps=repair.sort_ifd) as fix, \
                    patch.object(autorotate, 'rotate_photo', wraps=autorotate.rotate_photo) as rotate:
                dry = StringIO()
                with redirect_stdout(dry):
                    self.assertEqual(autorotate.main(args), 1)
                fix.assert_not_called()
                rotate.assert_not_called()
                self.assertEqual(list(output.iterdir()), [])
                self.assertIn('plan=0 written=0 skip=0 unsupported=0 error=2', dry.getvalue())
                self.assertIn('Ошибки: jpeg-ifd-order=1 jpeg-metadata=1', dry.getvalue())
                applied = StringIO()
                with redirect_stdout(applied):
                    self.assertEqual(autorotate.main([*args, '--apply']), 1)
                fix.assert_called_once()
                rotate.assert_called_once()
                self.assertEqual(fix.call_args.args[1], rotate.call_args.args[0])
                self.assertNotEqual(rotate.call_args.args[0], rotate.call_args.args[1])
                self.assertIn('written=1 skip=0 unsupported=0 error=1', applied.getvalue())
                self.assertEqual(autorotate.photo_plan(output / photo.name), (1, (48, 64)))
                self.assertEqual(set(hashes(output)), {Path(photo.name)})
                with redirect_stdout(StringIO()):
                    self.assertEqual(autorotate.main([*args, '--apply']), 1)
                fix.assert_called_once()
                rotate.assert_called_once()

            (output / photo.name).unlink()
            with patch.object(repair, 'sort_ifd', wraps=repair.sort_ifd) as fix, \
                    patch.object(autorotate, 'rotate_photo', side_effect=ValueError('проверка результата не прошла')) as rotate, \
                    redirect_stdout(StringIO()):
                self.assertEqual(autorotate.main([*args, '--apply']), 1)
                fix.assert_called_once()
                rotate.assert_called_once()
            self.assertEqual(list(output.iterdir()), [])
            self.assertEqual(hashes(root), original)


if __name__ == '__main__':
    unittest.main()

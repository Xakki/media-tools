"""Пакетный автоповорот по метаданным без изменений исходников."""

import argparse
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from . import photo_common, video_tool
from .photo_dedupe import SKIP


JPEG = {'.jpg', '.jpeg'}
VIDEO = {'.mp4', '.mov', '.m4v'}
JPEG_TRANSFORMS = {
    2: ('-flip', 'horizontal'), 3: ('-rotate', '180'), 4: ('-flip', 'vertical'),
    5: ('-transpose',), 6: ('-rotate', '90'), 7: ('-transverse',), 8: ('-rotate', '270'),
}
MATRICES = {
    0: (1, 0, 0, 1), 90: (0, -1, 1, 0),
    180: (-1, 0, 0, -1), 270: (0, 1, -1, 0),
}
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Unsupported(ValueError):
    pass


def run(cmd, **kwargs):
    result = subprocess.run(cmd, check=False, stderr=subprocess.PIPE, **kwargs)
    if result.returncode or result.stderr:
        msg = result.stderr.decode(errors='replace').strip()[:500]
        raise ValueError(f'{cmd[0]}: {msg or result.returncode}')
    return result.stdout


def photo_tags(path):
    from . import repair

    tags, = json.loads(run(['exiftool', '-j', '-a', '-G1', '-n', '-FileType', '-Orientation',
                           '-ImageWidth', '-ImageHeight', '-Warning', '-Error', str(path)],
                          stdout=subprocess.PIPE))
    if tags.get('File:FileType') != 'JPEG':
        raise Unsupported('не JPEG')
    if any(key.endswith((':Warning', ':Error')) for key in tags):
        raise repair.Issue('jpeg-metadata', 'ExifTool: ошибки или предупреждения в метаданных JPEG')
    repair.check_jpeg_order(repair.jpeg_warnings(path))
    return tags


def photo_plan(path):
    tags = photo_tags(path)
    angle = tags.get('IFD0:Orientation')
    alternate = [value for key, value in tags.items()
                 if key.endswith(':Orientation') and key not in {'IFD0:Orientation', 'IFD1:Orientation'}]
    if any(value != angle for value in alternate) or (angle is not None and (type(angle) is not int or angle not in range(1, 9))):
        raise Unsupported('некорректная или неоднозначная ориентация JPEG')
    return angle, (tags['File:ImageWidth'], tags['File:ImageHeight'])


def rotate_photo(source, target, angle, size):
    with target.open('xb') as output:
        run(['jpegtran', '-perfect', '-copy', 'all', *JPEG_TRANSFORMS[angle], str(source)], stdout=output)
    expected = size[::-1] if angle >= 5 else size
    run(['exiftool', '-overwrite_original', '-IFD0:Orientation#=1', '-XMP-tiff:Orientation=',
         '-IFD1:all=', '-IFD0:ImageWidth=', '-IFD0:ImageHeight=', f'-ExifImageWidth={expected[0]}',
         f'-ExifImageHeight={expected[1]}', str(target)], stdout=subprocess.PIPE)
    if photo_plan(target) != (1, expected):
        raise ValueError('JPEG: не совпали ориентация или размеры результата')


def video_angle(stream):
    if any(key.lower() == 'rotate' for key in stream.get('tags', {})):
        raise Unsupported('устаревший тег rotate вместо матрицы')
    matrices = [item for item in stream.get('side_data_list', []) if item.get('side_data_type') == 'Display Matrix']
    if not matrices:
        return None
    if len(matrices) != 1:
        raise Unsupported('несколько матриц отображения')
    matrix = matrices[0]
    rotation = matrix.get('rotation')
    expected = MATRICES.get(rotation % 360) if type(rotation) is int else None
    values = tuple(int(value) for row in matrix.get('displaymatrix', '').strip().splitlines()
                   for value in row.partition(':')[2].split())
    if expected:
        a, b, c, d = (item * 65536 for item in expected)
        if values == (a, b, 0, c, d, 0, 0, 0, 1073741824):
            return rotation % 360
    raise Unsupported('матрица не является чистым поворотом на 0/90/180/270°')


def video_plan(path):
    info = video_tool.inspect(path)
    streams = info.get('streams', [])
    videos = [item for item in streams if item.get('codec_type') == 'video']
    if (len(videos) != 1 or videos[0].get('codec_name') != 'h264'
            or videos[0].get('disposition', {}).get('attached_pic')
            or any(item.get('codec_type') not in {'audio', 'video'} for item in streams)
            or 'mp4' not in info['format']['format_name'].split(',')):
        raise Unsupported('требуется MP4/MOV/M4V с одним H.264 и без дополнительных типов потоков')
    return video_angle(videos[0]), info, videos[0]


def frame_count(path):
    value = run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_frames',
                 '-show_entries', 'stream=nb_read_frames', '-of', 'json', str(path)], stdout=subprocess.PIPE)
    stream, = json.loads(value)['streams']
    return int(stream['nb_read_frames'])


def rotate_video(source, target, info, video):
    run(['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-n', '-i', str(source), '-map', '0',
         '-map_metadata', '0', '-map_chapters', '0', '-c:v', 'libx264', '-crf', '18',
         '-fps_mode', 'passthrough', '-c:a', 'copy', '-f', 'mov' if target.suffix.lower() == '.mov' else 'mp4', str(target)])
    angle, result, result_video = video_plan(target)
    count = frame_count(source)
    if (angle is not None or video_tool.display_size(video) != video_tool.display_size(result_video)
            or not count or count != frame_count(target)
            or not video_tool.duration_matches(info['format']['duration'], result['format']['duration'])
            or not video_tool.duration_matches(video['duration'], result_video['duration'])
            or result.get('chapters', []) != info.get('chapters', [])):
        raise ValueError('видео: не совпали ориентация, размеры, кадры, главы или длительность')
    before = info['streams']
    after = result['streams']
    if len(before) != len(after):
        raise ValueError('видео: изменилось число потоков')
    for original, derivative in zip(before, after):
        if original['codec_type'] != derivative['codec_type']:
            raise ValueError('видео: изменился тип потока')
        if original['codec_type'] == 'audio' and (
            any(original.get(key) != derivative.get(key) for key in ('codec_name', 'sample_rate', 'channels', 'channel_layout'))
            or video_tool.packet_signatures(source, original['index']) != video_tool.packet_signatures(target, derivative['index'])
        ):
            raise ValueError('видео: изменились параметры или содержимое аудио')


def fd_path(fd):
    return Path(f'/proc/{os.getpid()}/fd/{fd}')


@contextmanager
def target_parent(root_fd, parts, create=False):
    fd = os.dup(root_fd)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def exists(fd, name):
    try:
        os.stat(name, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def process(source_dir, relative, output_fd, apply):
    from . import repair

    suffix = relative.suffix.lower()
    if suffix not in JPEG | VIDEO:
        raise Unsupported('расширение не поддерживается')
    name = relative.name
    src_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source_dir)
    try:
        source_stat = os.fstat(src_fd)
        if not stat.S_ISREG(source_stat.st_mode):
            raise Unsupported('не обычный файл')
        source = fd_path(src_fd)
        try:
            plan = photo_plan(source) if suffix in JPEG else video_plan(source)
        except repair.RepairableJpeg:
            if not apply:
                raise
            plan = None
        if plan is not None:
            if plan[0] is None:
                return 'skip', 'без тега'
            if plan[0] == (1 if suffix in JPEG else 0):
                return 'skip', 'уже нормальная ориентация'
        parts = relative.parts[:-1]
        try:
            with target_parent(output_fd, parts) as parent_fd:
                if exists(parent_fd, name):
                    return 'skip', 'результат уже существует'
        except FileNotFoundError:
            pass
        if not apply:
            return 'plan', ''
        with target_parent(output_fd, parts, create=True) as parent_fd:
            with tempfile.TemporaryDirectory(prefix='.autorotate-', dir=fd_path(parent_fd)) as work:
                target = Path(work) / ('result' + suffix)
                digest = None
                if plan is None:
                    digest = repair.sha256(source)
                    repaired = Path(work) / 'repaired.jpg'
                    repair.sort_ifd(source, repaired)
                    plan = photo_plan(repaired)
                    if plan[0] in (None, 1):
                        return 'skip', 'поворот после ремонта не требуется'
                    source = repaired
                if suffix in JPEG:
                    rotate_photo(source, target, *plan)
                else:
                    rotate_video(source, target, *plan[1:])
                current = os.stat(name, dir_fd=source_dir, follow_symlinks=False)
                if fingerprint(source_stat) != fingerprint(current):
                    raise ValueError('исходник изменился')
                if digest is not None:
                    repair.same_source(src_fd, source_stat, source_dir, name, digest)
                with target.open('rb') as file:
                    os.fsync(file.fileno())
                try:
                    os.link(target, name, dst_dir_fd=parent_fd, follow_symlinks=False)
                except FileExistsError:
                    return 'skip', 'результат уже существует'
        return 'written', ''
    finally:
        os.close(src_fd)


def batch(source_fd, output_fd, apply):
    from .repair import Issue

    counts = Counter()
    errors = Counter()

    def report(status, relative, reason, kind=None):
        counts[status] += 1
        if status in ('error', 'unsupported'):
            print(f'{status}: {str(relative)!r}: {reason}')
        if kind:
            errors[kind] += 1

    def inaccessible(error):
        report('error', error.filename, error, 'scan-error')

    for here, dirs, names, source_dir in os.fwalk('.', dir_fd=source_fd, follow_symlinks=False, onerror=inaccessible):
        here = Path(here)
        dirs[:] = sorted(name for name in dirs if not name.startswith('.') and name not in SKIP)
        for name in sorted(names):
            if name.startswith('.'):
                continue
            relative = here / name
            try:
                mode = os.stat(name, dir_fd=source_dir, follow_symlinks=False).st_mode
                if not stat.S_ISREG(mode):
                    report('skip', relative, 'ссылка или не обычный файл')
                    continue
                status, reason = process(source_dir, relative, output_fd, apply)
            except Unsupported as error:
                report('unsupported', relative, error)
            except Issue as error:
                report('error', relative, error, error.kind)
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
                kind = 'io-error' if isinstance(error, OSError) else 'native-error' if isinstance(error, subprocess.SubprocessError) else 'validation-error'
                report('error', relative, error, kind)
            else:
                report(status, relative, reason)
    print('Итого: ' + ' '.join(f'{key}={counts[key]}' for key in ('plan', 'written', 'skip', 'unsupported', 'error')))
    if errors:
        print('Ошибки: ' + ' '.join(f'{kind}={count}' for kind, count in sorted(errors.items())))
    return int(counts['error'] > 0)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='media-tools autorotate', allow_abbrev=False)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    root = photo_common.require_root(args.root)
    output = photo_common.require_root(args.output_dir)
    if root.is_relative_to(output) or output.is_relative_to(root):
        raise ValueError('исходный каталог и каталог результатов не должны пересекаться')
    if output != args.output_dir.absolute():
        raise ValueError('путь каталога результатов должен быть каноническим, без ссылок')
    os_root = os.open('/', DIR_FLAGS)
    try:
        with (target_parent(os_root, root.parts[1:]) as source_fd,
              target_parent(os_root, output.parts[1:]) as output_fd):
            if os.path.samestat(os.fstat(source_fd), os.fstat(output_fd)):
                raise ValueError('исходный каталог и каталог результатов совпадают')
            return batch(source_fd, output_fd, args.apply)
    finally:
        os.close(os_root)

"""Диагностика и восстановление отдельных копий без записи в библиотеку."""

import argparse
from collections import Counter
from contextlib import contextmanager, nullcontext, redirect_stdout
from dataclasses import dataclass
import hashlib
from io import StringIO
from itertools import islice
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace

from . import photo_common, video_tool
from .autorotate import DIR_FLAGS, fd_path, fingerprint, target_parent
from .photo_merge_sidecar import SKIP_DIRS, split_sidecar


MEDIA = {
    '.jpg', '.jpeg', '.heic', '.heif', '.avif', '.png', '.gif', '.webp', '.bmp', '.tif', '.tiff',
    '.dng', '.cr2', '.cr3', '.nef', '.arw', '.raf', '.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm',
}
READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
CONTAINER_TAGS = {'major_brand', 'minor_version', 'compatible_brands'}
FFMPEG = ['ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-filter_threads', '1']
IFD_ORDER_WARNING = b'Entries in IFD0 are out of order'
IFD_ORDER_WARNINGS = {IFD_ORDER_WARNING, b'Tag ID 0x011a XResolution out of sequence in IFD0'}


class Issue(ValueError):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


class RepairableJpeg(Issue):
    def __init__(self):
        super().__init__('jpeg-ifd-order', IFD_ORDER_WARNING.decode())


@dataclass(frozen=True)
class Diagnosis:
    kind: str
    message: str
    suffix: str
    handler: str


def run(cmd):
    result = subprocess.run(cmd, capture_output=True, timeout=600)
    if result.returncode or result.stderr:
        raise Issue('native-error', result.stderr.decode(errors='replace').strip()[:500] or f'{cmd[0]}: {result.returncode}')
    return result.stdout


@contextmanager
def opened(parent, name, flags=READ_FLAGS):
    fd = os.open(name, flags, 0o600, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise Issue('unsafe-path', 'ожидается обычный файл')
        yield fd, info
    finally:
        os.close(fd)


def canonical(path):
    path = path.absolute()
    if path != path.resolve():
        raise ValueError(f'не канонический путь или символическая ссылка: {path}')
    return path


def outside(root, path):
    path = canonical(path)
    if path.is_relative_to(root) or root.is_relative_to(path):
        raise ValueError(f'путь пересекается с библиотекой: {path}')
    return path


def admitted(relative):
    return (relative.parts and all(not part.startswith('.') and part != '..' and part.casefold() not in SKIP_DIRS
                                   for part in relative.parts) and relative.suffix.lower() in MEDIA)


def scan(parent, relative, report):
    try:
        for name in sorted(os.listdir(parent)):
            path = relative / name
            if name.startswith('.') or name.casefold() in SKIP_DIRS:
                continue
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    with target_parent(parent, (name,)) as child:
                        yield from scan(child, path, report)
                elif stat.S_ISREG(info.st_mode) and admitted(path):
                    yield path
            except OSError as error:
                report(path, 'scan-error', error, 'scan')
    except OSError as error:
        report(relative, 'scan-error', error, 'scan')


def selected(args, root, system_fd, report):
    seen = set()

    def admit(value, stage, row=None):
        try:
            if not isinstance(value, str) or not value or '\0' in value:
                raise ValueError('нет корректного поля path')
            path = Path(value)
            if path.is_absolute():
                path = path.relative_to(root)
            if not admitted(path):
                raise ValueError('путь исключён или расширение не поддерживается')
        except ValueError as error:
            report(None, 'invalid-selection', error, stage, row=row)
            return None
        if path not in seen:
            seen.add(path)
            return path
        return None

    if args.errors:
        path = outside(root, args.errors)
        with target_parent(system_fd, path.parent.parts[1:]) as parent, opened(parent, path.name) as (fd, _):
            with os.fdopen(os.dup(fd), 'rb') as handle:
                for row, line in enumerate(handle, 1):
                    try:
                        record = json.loads(line)
                        if not isinstance(record, dict) or record.get('level') not in ('error', 'warning') or not isinstance(record.get('kind'), str):
                            raise ValueError('ожидается запись ErrorLog')
                    except (ValueError, UnicodeError) as error:
                        report(None, 'malformed-log-row', error, 'selection', row=row)
                        continue
                    if path := admit(record.get('path'), 'selection', row):
                        yield path
    else:
        for value in args.path:
            if path := admit(value, 'selection'):
                yield path


def bmff(path, size):
    """Проверяем только заголовки целых верхнеуровневых атомов, не ищем сигнатуры в payload."""
    with path.open('rb') as handle:
        header = handle.read(16)
        if len(header) < 16 or header[4:8] != b'ftyp':
            return None, False
        brand = header[8:12]
        if brand == b'qt  ':
            suffix = '.mov'
        elif brand in {b'isom', b'iso2', b'iso4', b'iso5', b'iso6', b'mp41', b'mp42', b'avc1', b'M4V '}:
            suffix = '.mp4'
        else:
            return None, False
        position = 0
        atoms = set()
        while position < size:
            handle.seek(position)
            header = handle.read(8)
            if len(header) != 8:
                raise Issue('invalid-container', 'неполный заголовок атома')
            length = int.from_bytes(header[:4], 'big')
            minimum = 8
            if length == 1:
                length = int.from_bytes(handle.read(8), 'big')
                minimum = 16
            elif length == 0:
                length = size - position
            if not minimum <= length <= size - position:
                raise Issue('invalid-container', 'атом выходит за границы файла')
            atoms.add(header[4:])
            position += length
        if not {b'moov', b'mdat'} <= atoms:
            raise Issue('invalid-container', 'нет целого moov/mdat')
        return suffix, b'moof' in atoms


def decode(path, *, image=False):
    return run([*FFMPEG, '-i', str(path), '-map', '0:v' if image else '0:V',
                *([] if image else ['-map', '0:a?']), '-f', 'null', '-'])


def jpeg_metadata(path):
    tags = json.loads(run(['exiftool', '-j', '-a', '-G1:4', '-n', '-validate',
                           '-orientation', str(path)]))[0]
    orientations = {value for key, value in tags.items() if key.endswith(':Orientation')}
    if len(orientations) > 1 or any(type(value) is not int or not 1 <= value <= 8 for value in orientations):
        raise Issue('jpeg-orientation', 'неоднозначная ориентация; исправление запрещено')
    return jpeg_warnings(path)


def jpeg_warnings(path):
    return run(['exiftool', '-s3', '-a', '-validate', '-warning', '-error', str(path)]).splitlines()[1:]


def check_jpeg_order(warnings):
    if IFD_ORDER_WARNING in warnings:
        if repairable_jpeg_order(warnings):
            raise RepairableJpeg()
        raise Issue('jpeg-metadata', 'порядок IFD0 нарушен и есть другие предупреждения ExifTool')


def repairable_jpeg_order(warnings):
    return IFD_ORDER_WARNING in warnings and set(warnings) <= IFD_ORDER_WARNINGS


def sort_ifd(source, staged):
    if not repairable_jpeg_order(jpeg_metadata(source)):
        raise Issue('no-safe-jpeg', 'допустимое предупреждение IFD0 не подтверждено повторно')

    def reorder(data):
        tiff = data[6:]
        if tiff[:4] not in {b'II*\x00', b'MM\x00*'}:
            raise Issue('no-safe-jpeg', 'неизвестный заголовок TIFF')
        order = 'big' if tiff.startswith(b'MM') else 'little'
        offset = int.from_bytes(tiff[4:8], order)
        count = int.from_bytes(tiff[offset:offset + 2], order)
        start = offset + 2
        end = start + count * 12
        tags = [tiff[pos:pos + 12] for pos in range(start, end, 12)] if end + 4 <= len(tiff) else []
        if offset < 8 or count < 2 or len(tags) != count or len({tag[:2] for tag in tags}) != count:
            raise Issue('no-safe-jpeg', 'неоднозначная таблица IFD0')
        tags = sorted(tags, key=lambda tag: int.from_bytes(tag[:2], order))
        return data[:6] + tiff[:start] + b''.join(tags) + tiff[end:]

    with source.open('rb') as original, staged.open('xb') as candidate:
        candidate.write(original.read(2))
        exif = 0
        while True:
            marker = original.read(2)
            if marker == b'\xff\xda':
                candidate.write(marker)
                shutil.copyfileobj(original, candidate)
                break
            if len(marker) != 2 or marker[0] != 0xff or marker[1] in {0, 0xff, *range(0xd0, 0xda)}:
                raise Issue('no-safe-jpeg', 'неоднозначная структура маркеров JPEG')
            length = original.read(2)
            size = int.from_bytes(length, 'big') - 2
            if len(length) != 2 or size < 0:
                raise Issue('no-safe-jpeg', 'некорректный сегмент JPEG')
            payload = original.read(size)
            if len(payload) != size:
                raise Issue('no-safe-jpeg', 'усечённый сегмент JPEG')
            if marker == b'\xff\xe1' and payload.startswith(b'Exif\x00\x00'):
                exif += 1
                payload = reorder(payload)
            candidate.write(marker + length + payload)
        if exif != 1:
            raise Issue('no-safe-jpeg', 'ожидается ровно один сегмент EXIF')

    def pixels(path):
        return run([*FFMPEG, '-noautorotate', '-i', str(path), '-map', '0:v:0', '-f', 'framehash', '-'])

    def metadata(path):
        return sorted(run(['exiftool', '-a', '-G1', '-s', '-n', '-EXIF:all', '-ICC_Profile:all', '-XMP:all',
                           '-IPTC:all', str(path)]).splitlines())

    if jpeg_metadata(staged) or pixels(source) != pixels(staged) or metadata(source) != metadata(staged):
        raise Issue('no-safe-jpeg', 'после сортировки изменились пиксели/метаданные или остались предупреждения')
    return staged


def diagnose(source, relative, info):
    if not info.st_size:
        raise Issue('empty', 'пустой файл')
    with source.open('rb') as handle:
        header = handle.read(8)
    actual, fragmented = None, False
    suffix = relative.suffix.lower()
    if header.startswith(b'\xff\xd8\xff'):
        actual = '.jpg'
        decode(source, image=True)
        warnings = jpeg_metadata(source)
        if warnings:
            try:
                check_jpeg_order(warnings)
            except RepairableJpeg as error:
                return Diagnosis(error.kind, str(error), '.jpeg' if suffix == '.jpeg' else actual, 'sort-ifd')
            raise Issue('jpeg-metadata', 'нет проверенного исправления: ' + b'; '.join(warnings).decode(errors='replace')[:500])
        if suffix == '.jpeg':
            return None
    elif header == b'\x89PNG\r\n\x1a\n':
        actual = '.png'
        decode(source, image=True)
        if suffix in {'.jpg', '.jpeg'}:
            return Diagnosis('wrong-extension', 'PNG вместо JPEG', '.png', 'png')
    else:
        actual, fragmented = bmff(source, info.st_size)
        if actual:
            decode(source)
    if not actual:
        raise Issue('unsupported-format', 'формат не распознан или безопасное исправление не поддерживается')
    wrong = suffix != actual and not (suffix == '.m4v' and actual == '.mp4')
    if fragmented:
        return Diagnosis('fragmented-container', 'фрагментированный контейнер', actual, 'repack')
    if wrong:
        return Diagnosis('wrong-extension', f'содержимое соответствует {actual}', actual, 'copy')
    return None


def sha256(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').digest()


def same_source(fd, info, parent, name, digest):
    if (fingerprint(os.stat(name, dir_fd=parent, follow_symlinks=False)) != fingerprint(info)
            or sha256(fd_path(fd)) != digest or fingerprint(os.fstat(fd)) != fingerprint(info)):
        raise Issue('source-changed', 'исходник изменился во время обработки')


def video_probe(path):
    info = video_tool.inspect(path)
    tags = info['format'].get('tags', {})
    info['format']['tags'] = {key: value for key, value in tags.items() if key.lower() not in CONTAINER_TAGS}
    return info


def validate_video(source, target, original, *, fallback=False):
    decode(target)
    result = video_probe(target)
    before, after = original['streams'], result['streams']
    if len(before) != len(after) or video_tool.difference(original, result):
        raise Issue('video-validation', 'потеря дорожек или метаданных')
    if not video_tool.duration_matches(original['format']['duration'], result['format']['duration']):
        raise Issue('video-validation', 'изменилась длительность')
    for old, new in zip(before, after):
        fields = ['codec_type', 'disposition', 'side_data_list', 'width', 'height']
        if not (fallback and old.get('codec_type') == 'video'):
            fields += ['codec_name']
            packets = video_tool.packet_signatures(source, old['index'])
            if not packets or packets != video_tool.packet_signatures(target, new['index']):
                raise Issue('video-validation', 'изменились данные или время пакетов')
        else:
            fields += ['pix_fmt', 'sample_aspect_ratio', 'color_range', 'color_space', 'color_transfer',
                       'color_primaries', 'chroma_location']

            def timeline(path, idx):
                result = json.loads(run(['ffprobe', '-v', 'error', '-select_streams', str(idx), '-show_frames',
                                         '-show_entries', 'frame=best_effort_timestamp_time,duration_time,interlaced_frame',
                                         '-of', 'json', str(path)]))
                return [(frame.get('best_effort_timestamp_time'), frame.get('duration_time'),
                         frame.get('interlaced_frame')) for frame in result['frames']]

            frames = timeline(source, old['index'])
            if (old.get('field_order') not in (None, 'progressive') or new.get('field_order') != 'progressive'
                    or not frames or any(None in frame or frame[2] != 0 for frame in frames)
                    or frames != timeline(target, new['index'])
                    or new.get('codec_name') != 'h264'):
                raise Issue('video-validation', 'изменилось время или число кадров либо не получен H264')
        if any(old.get(key) != new.get(key) for key in fields):
            raise Issue('video-validation', 'изменились свойства дорожек')


def repack(source, staged, work, fallback):
    original = video_probe(source)
    try:
        run([*FFMPEG, '-i', str(source), '-map', '0', '-map_metadata', '0', '-map_chapters', '0',
             '-copy_unknown', '-c', 'copy', '-movflags', '+faststart+use_metadata_tags', '-n', str(staged)])
        validate_video(source, staged, original)
        return staged
    except Issue as error:
        streams = original['streams']
        video = [s for s in streams if s.get('codec_type') == 'video']
        if (not fallback or len(video) != 1 or video[0].get('codec_name') == 'h264'
                or video[0].get('pix_fmt') != 'yuv420p' or video[0].get('side_data_list')
                or any(s.get('codec_type') not in {'video', 'audio'} for s in streams)):
            raise Issue('no-safe-repack', str(error)) from error
        if error.kind == 'native-error' and 'not currently supported in container' not in str(error):
            raise Issue('no-safe-repack', str(error)) from error
    options = SimpleNamespace(hw_decode=False, stabilize=False, preview=False, profile='mp4-h264', encoder='cpu')
    result = work / 'fallback.mp4'
    with redirect_stdout(StringIO()):
        video_tool.render_video(options, source, result, work / 'fallback-report.json', '.mp4', 'libx264', original, work)
    validate_video(source, result, original, fallback=True)
    return result


def png_to_jpeg(source, staged):
    with source.open('rb') as handle:
        handle.seek(8)
        chunks = []
        size = os.fstat(handle.fileno()).st_size
        while handle.tell() < size:
            header = handle.read(8)
            length = int.from_bytes(header[:4], 'big')
            kind = header[4:]
            if kind not in {b'IHDR', b'IDAT', b'IEND'} or length + 4 > size - handle.tell():
                raise Issue('no-safe-jpeg', 'PNG с метаданными, прозрачностью или анимацией не преобразуется')
            if kind == b'IHDR':
                data = handle.read(length) if length == 13 else b''
                if len(data) != 13 or data[8:10] != b'\x08\x02':
                    raise Issue('no-safe-jpeg', 'требуется непрозрачный 8-битный RGB PNG')
                handle.seek(4, os.SEEK_CUR)
            else:
                handle.seek(length + 4, os.SEEK_CUR)
            chunks.append(kind)
        if not chunks or chunks[0] != b'IHDR' or chunks[-1] != b'IEND' or set(chunks) != {b'IHDR', b'IDAT', b'IEND'}:
            raise Issue('no-safe-jpeg', 'некорректная структура PNG')
    run([*FFMPEG, '-i', str(source), '-frames:v', '1', '-c:v', 'mjpeg', '-q:v', '2', '-threads', '1', '-n', str(staged)])
    decode(staged, image=True)
    before = video_tool.inspect(source)['streams'][0]
    after = video_tool.inspect(staged)['streams'][0]
    if video_tool.display_size(before) != video_tool.display_size(after) or after.get('codec_name') != 'mjpeg':
        raise Issue('no-safe-jpeg', 'не подтверждён JPEG исходного размера')
    return staged


def companion(parent, relative):
    exact = relative.name + '.supplemental-metadata.json'
    for name in os.listdir(parent):
        parts = split_sidecar(name.lower())
        if not parts:
            continue
        base, number = parts
        path = Path(base)
        numbered = path.stem + number + path.suffix
        if relative.name.lower() in {base, numbered} or relative.stem.lower() == path.stem:
            if name != exact:
                raise Issue('unsafe-companion', 'неоднозначное имя JSON-компаньона')
    return exact if os.path.lexists(fd_path(parent) / exact) else None


def apply(source_fd, info, parent, relative, diagnosis, output_fd, fallback):
    source = fd_path(source_fd)
    digest = sha256(source)
    companion_name = companion(parent, relative)
    with (opened(parent, companion_name) if companion_name else nullcontext((None, None))) as (side_fd, side_info):
        with tempfile.TemporaryDirectory(prefix='.repair-', dir=fd_path(output_fd)) as directory:
            work = Path(directory)
            snapshot = work / 'source'
            shutil.copyfile(source, snapshot)
            if sha256(snapshot) != digest:
                raise Issue('source-changed', 'снимок отличается от исходника')
            if diagnose(snapshot, relative, info) != diagnosis:
                raise Issue('source-changed', 'диагностика снимка изменилась')
            staged = work / ('candidate' + diagnosis.suffix)
            if diagnosis.handler == 'repack':
                staged = repack(snapshot, staged, work, fallback)
            elif diagnosis.handler == 'sort-ifd':
                staged = sort_ifd(snapshot, staged)
            elif diagnosis.handler == 'png' and fallback:
                staged = png_to_jpeg(snapshot, work / 'candidate.jpg')
            else:
                staged = snapshot
            name = relative.with_suffix(staged.suffix or diagnosis.suffix).name
            side_name = name + '.supplemental-metadata.json'
            side_staged = work / 'companion.json'
            if side_fd is not None and side_info is not None:
                side_source = fd_path(side_fd)
                side_digest = sha256(side_source)
                if not 0 < side_info.st_size <= 1024 * 1024:
                    raise Issue('unsafe-companion', 'некорректный размер JSON-компаньона')
                shutil.copyfile(side_source, side_staged)
                try:
                    data = json.loads(side_staged.read_bytes())
                    if not isinstance(data, dict) or data.get('title', relative.name) != relative.name:
                        raise ValueError('title не соответствует исходнику')
                except ValueError as error:
                    raise Issue('unsafe-companion', str(error)) from error
                if sha256(side_staged) != side_digest:
                    raise Issue('source-changed', 'снимок компаньона изменился')
                same_source(side_fd, side_info, parent, companion_name, side_digest)
            same_source(source_fd, info, parent, relative.name, digest)
            if companion(parent, relative) != companion_name:
                raise Issue('source-changed', 'JSON-компаньон изменился')
            with target_parent(output_fd, relative.parent.parts, create=True) as destination:
                if os.path.lexists(fd_path(destination) / side_name):
                    raise FileExistsError(side_name)
                if side_fd is not None:
                    os.link(side_staged, side_name, dst_dir_fd=destination)
                try:
                    os.link(staged, name, dst_dir_fd=destination)
                except OSError:
                    if side_fd is not None and os.path.samestat(side_staged.stat(), os.stat(side_name, dir_fd=destination, follow_symlinks=False)):
                        os.unlink(side_name, dir_fd=destination)
                    raise


def main(argv=None):
    parser = argparse.ArgumentParser(prog='media-tools repair', allow_abbrev=False)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path)
    selected_paths = parser.add_mutually_exclusive_group()
    selected_paths.add_argument('--path', action='append')
    selected_paths.add_argument('--errors', type=Path)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--fallback', action='store_true', help='разрешить ограниченное перекодирование при --apply')
    photo_common.add_batch_arguments(parser)
    parser.set_defaults(error_log=str(photo_common.STATE_DIR / 'repair-errors.jsonl'))
    args = parser.parse_args(argv)
    if args.apply and not args.output_dir:
        parser.error('--apply требует --output-dir')
    root = canonical(args.root)
    output = outside(root, args.output_dir) if args.apply else None
    journal = outside(root, Path(args.error_log))
    if output and (journal.is_relative_to(output) or output.is_relative_to(journal)):
        raise ValueError('журнал должен находиться отдельно от результатов')
    if args.errors and (canonical(args.errors) == journal or (journal.exists() and os.path.samefile(journal, args.errors))):
        raise ValueError('входной и выходной журналы должны различаться')
    groups = {'error': Counter(), 'warning': Counter()}
    system_fd = os.open('/', DIR_FLAGS)
    try:
        with (target_parent(system_fd, root.parts[1:]) as source_dir,
              target_parent(system_fd, output.parts[1:]) if output else nullcontext(None) as output_dir,
              target_parent(system_fd, journal.parent.parts[1:], create=True) as journal_dir,
              opened(journal_dir, journal.name, os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK) as (journal_fd, journal_info)):
            if journal_info.st_nlink != 1 or journal_info.st_mode & 0o077 or journal_info.st_uid != os.getuid():
                raise ValueError('требуется приватный журнал (владелец и права 0600, без жёстких ссылок)')
            if output_dir is not None:
                output_info = os.fstat(output_dir)
                if output_info.st_uid != os.getuid() or output_info.st_mode & 0o022:
                    raise ValueError('каталог результатов должен принадлежать пользователю и запрещать запись другим')
            log = photo_common.ErrorLog('repair', fd_path(journal_fd))

            def report(path, kind, message, stage, *, level='error', batch=None, **extra):
                log.write(root / path if path is not None else None, kind, message, stage, level, batch, **extra)
                groups[level][kind] += 1

            paths = (selected(args, root, system_fd, report) if args.path or args.errors
                     else scan(source_dir, Path(), report))
            limit = args.batch_size * args.max_batches
            if limit:
                paths = islice(paths, limit)
            repaired = 0
            for index, relative in enumerate(paths):
                batch = index // args.batch_size + 1
                stage = 'scan'
                try:
                    with target_parent(source_dir, relative.parent.parts) as parent, opened(parent, relative.name) as (fd, info):
                        diagnosis = diagnose(fd_path(fd), relative, info)
                        if diagnosis:
                            report(relative, diagnosis.kind, diagnosis.message, stage, level='warning', batch=batch)
                            if args.apply:
                                stage = 'apply'
                                apply(fd, info, parent, relative, diagnosis, output_dir, args.fallback)
                                repaired += 1
                except (OSError, ValueError, subprocess.SubprocessError, KeyError) as error:
                    kind = (error.kind if isinstance(error, Issue) else 'target-exists' if stage == 'apply' and isinstance(error, FileExistsError)
                            else 'missing-tool' if isinstance(error, FileNotFoundError) and error.filename in {'ffmpeg', 'ffprobe', 'exiftool'}
                            else 'io-error' if isinstance(error, OSError) else 'no-safe-repair')
                    report(relative, kind, error, stage, batch=batch)
    finally:
        os.close(system_fd)
    summary: dict[str, object] = {level: dict(counts) for level, counts in groups.items()}
    if args.apply:
        summary['repaired'] = repaired
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return int(bool(groups['error']))

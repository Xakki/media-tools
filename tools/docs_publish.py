#!/usr/bin/env python3
import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat

ROOT = Path(__file__).resolve().parents[1]
STAGE = ROOT / 'tmp/docs'
WEBROOT = Path('/home/xakki/shared/html/media-tools')
UID = os.geteuid()
# Сначала зависимости: новый HTML не должен ссылаться на отсутствующие файлы.
SOURCES = {
    'markdown-it.min.js': 'docs/site',
    'markdown-it.LICENSE.txt': 'docs',
    'viewer.css': 'docs/site',
    'viewer.js': 'docs/site',
    'README.md': '.',
    'index.html': 'docs/site',
}
PINNED = {
    'markdown-it.min.js': '391f2aa638e75e6c7859d0a5c5650ef0956722a45998f17e05b83bc655778e1e',
    'markdown-it.LICENSE.txt': '792c48c5a849a15fdf9e37e8bcf9e6d1dd13b32b46c642a748a0a46a9919d473',
}
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
MAX_BYTES = 2 * 1024 * 1024


@contextmanager
def directory(name, parent=None, *, private=False):
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if private and (info.st_uid != UID or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError('Нужен собственный закрытый каталог (0700)')
        yield fd
    finally:
        os.close(fd)


def admit(info, name, kind):
    mode = stat.S_IMODE(info.st_mode)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES
            or (kind != 'live' and info.st_uid != UID)
            or (kind == 'stage' and mode != 0o600)
            or (kind != 'stage' and not mode & 0o004)):
        raise ValueError(f'Недопустимый файл: {name}')


def read_file(parent, name, kind):
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    admit(before, name, kind)
    with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=parent), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        if opened != before:
            raise ValueError(f'Файл заменён: {name}')
        data = stream.read(MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
        # Чтение может обновить atime, но не mtime или ctime.
        if len(data) != opened.st_size or (after.st_mtime_ns, after.st_ctime_ns) != (
            opened.st_mtime_ns, opened.st_ctime_ns
        ):
            raise ValueError(f'Файл изменился при чтении: {name}')
        return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_file(parent, name, data, mode=0o600):
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
    except BaseException:
        os.unlink(name, dir_fd=parent)
        raise


def snapshot(parent, prefix, files):
    name = prefix + secrets.token_hex(8)
    os.mkdir(name, 0o700, dir_fd=parent)
    with directory(name, parent, private=True) as output:
        for filename, data in files.items():
            write_file(output, filename, data)
        os.fsync(output)
    os.fsync(parent)
    return STAGE / name


def live_directory(stack, root):
    if not stat.S_ISLNK(os.stat('public', dir_fd=root, follow_symlinks=False).st_mode):
        raise ValueError('./public должен быть символьной ссылкой')
    if (ROOT / 'public').resolve(strict=True) != WEBROOT:
        raise ValueError(f'./public должен вести точно в {WEBROOT}')
    location = stack.enter_context(directory('/'))
    for component in WEBROOT.parts[1:]:
        location = stack.enter_context(directory(component, location))
    return location


def operate(operation, candidate):
    with ExitStack() as stack:
        root = stack.enter_context(directory(ROOT))
        if operation == 'docs-stage':
            try:
                os.mkdir('tmp', 0o700, dir_fd=root)
            except FileExistsError:
                pass
        tmp = stack.enter_context(directory('tmp', root))
        if operation == 'docs-stage':
            try:
                os.mkdir('docs', 0o700, dir_fd=tmp)
            except FileExistsError:
                pass
        stage = stack.enter_context(directory('docs', tmp, private=True))
        docs = stack.enter_context(directory('docs', root))
        site = stack.enter_context(directory('site', docs))
        parents = {'.': root, 'docs': docs, 'docs/site': site}
        sources = {name: read_file(parents[parent], name, 'source') for name, parent in SOURCES.items()}
        for name, sha256 in PINNED.items():
            if digest(sources[name]) != sha256:
                raise ValueError(f'Не совпадает SHA-256: {name}')
        if operation == 'docs-stage':
            path = snapshot(stage, 'candidate-', sources)
            print(f'CANDIDATE={path}')
            for name in sorted(sources):
                print(f'{digest(sources[name])}  {name}')
            return

        path = Path(candidate)
        if str(path) != candidate or path.parent != STAGE or not re.fullmatch(r'candidate-[0-9a-f]{16}', path.name):
            raise ValueError('Передайте точный абсолютный CANDIDATE из docs-stage')
        staged = stack.enter_context(directory(path.name, stage, private=True))
        if set(os.listdir(staged)) != set(SOURCES):
            raise ValueError('Состав кандидата не совпадает с разрешённым списком')
        files = {name: read_file(staged, name, 'stage') for name in SOURCES}
        if files != sources:
            raise ValueError('Кандидат изменён или устарел: проверьте исходники и выполните docs-stage снова')

        live = live_directory(stack, root)
        if operation == 'docs-publish':
            fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
        changed, backup = {}, {}
        for name, data in files.items():
            try:
                previous = read_file(live, name, 'live')
            except FileNotFoundError:
                previous = None
            if previous != data:
                changed[name] = data
                if previous is not None:
                    backup[name] = previous
            status = 'новый' if previous is None else 'без изменений' if previous == data else 'изменён'
            print(f'{name}: {status}; {digest(previous) if previous is not None else "—"} → {digest(data)}')
        if operation != 'docs-publish' or not changed:
            return
        if backup:
            print(f'Резервная копия: {snapshot(stage, "backup-", backup)}', flush=True)
        for name, data in changed.items():
            temp = '.docs-' + secrets.token_hex(16)
            write_file(live, temp, data, 0o644)
            try:
                os.replace(temp, name, src_dir_fd=live, dst_dir_fd=live)
                os.fsync(live)
            finally:
                try:
                    os.unlink(temp, dir_fd=live)
                except FileNotFoundError:
                    pass
        for name, data in files.items():
            if read_file(live, name, 'live') != data:
                raise ValueError(f'Проверка публикации не пройдена: {name}')


def main():
    parser = argparse.ArgumentParser(description='Подготовка, просмотр и публикация публичной документации')
    parser.add_argument('operation', choices=('docs-stage', 'docs-diff', 'docs-publish'))
    args = parser.parse_args()
    candidate = os.environ.get('CANDIDATE', '')
    if args.operation != 'docs-stage' and not candidate:
        parser.error('укажите CANDIDATE=<точный абсолютный путь из docs-stage>')
    try:
        operate(args.operation, candidate)
    except (OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f'{args.operation}: {error}\n')


if __name__ == '__main__':
    main()

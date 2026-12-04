"""Сборка аргументов CLI для целей Make."""

import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


PROJECT = Path(__file__).resolve().parents[1]
BATCH = "batch-size max-batches error-log"
OPTIONS = {
    "AUTOROTATE_OPTS": ("", ""),
    "REPAIR_OPTS": ("path errors " + BATCH, "fallback"),
    "DEDUPE_OPTS": ("reference dest workdir image-diff invariance video-tolerance show czkawka cache-dir " + BATCH,
                    "dedupe-reference trust-reference include-live-pairs"),
    "DEDUPE_REVERT_OPTS": ("dest revert-match " + BATCH, ""),
    "RENAME_OPTS": ("spaces case ext unicode strip-chars replace platform invalid-char max-path on-conflict "
                    "scope exclude preview plan-out " + BATCH, "translit trim truncate resolve include-hidden"),
    "RENAME_ROLLBACK_OPTS": ("run journal " + BATCH, ""),
    "SHORT_VIDEO_OPTS": ("max-seconds dest jobs " + BATCH, "include-live-pairs"),
    "SHORT_VIDEO_REVERT_OPTS": ("dest " + BATCH, ""),
    "SIDECAR_OPTS": ("workdir limit show " + BATCH, ""),
    "SIDECAR_REVERT_OPTS": (BATCH, ""),
    "VIDEO_RENDER_OPTS": ("profile encoder", "hw-decode stabilize preview"),
    "VIDEO_STABILIZE_OPTS": ("profile encoder", "hw-decode preview"),
}
ROUTES = {
    "autorotate": ("autorotate", "LIBRARY AUTOROTATE_OUTPUT", "AUTOROTATE_OPTS"),
    "repair": ("repair", "LIBRARY", "REPAIR_OPTS"),
    "dedupe": ("dedupe", "LIBRARY", "DEDUPE_OPTS"),
    "dedupe-plan": ("dedupe", "LIBRARY DEDUPE_PLAN", "DEDUPE_OPTS"),
    "dedupe-revert": ("dedupe --revert", "LIBRARY", "DEDUPE_REVERT_OPTS"),
    "rename": ("rename", "LIBRARY", "RENAME_OPTS"),
    "rename-rollback": ("rename", "LIBRARY RENAME_JOURNAL", "RENAME_ROLLBACK_OPTS"),
    "short-video": ("short-video", "LIBRARY", "SHORT_VIDEO_OPTS"),
    "short-video-revert": ("short-video --revert", "LIBRARY", "SHORT_VIDEO_REVERT_OPTS"),
    "sidecar": ("sidecar", "LIBRARY", "SIDECAR_OPTS"),
    "sidecar-revert": ("sidecar --revert", "LIBRARY", "SIDECAR_REVERT_OPTS"),
    "video-info": ("video info", "VIDEO_INPUT", ""),
    "video-render": ("video render", "VIDEO_INPUT VIDEO_OUTPUT", "VIDEO_RENDER_OPTS"),
    "video-stabilize": ("video stabilize", "VIDEO_INPUT VIDEO_OUTPUT", "VIDEO_STABILIZE_OPTS"),
}
APPLY = {
    "dedupe-apply": "dedupe-plan",
    **{f"{target}-apply": target for target in ROUTES if target not in {"dedupe", "dedupe-plan", "video-info"}},
}
KEYS = {"LIBRARY", "AUTOROTATE_OUTPUT", "REPAIR_OUTPUT", "DEDUPE_PLAN", "DEDUPE_MODE", "RENAME_JOURNAL", "VIDEO_INPUT", "VIDEO_OUTPUT", *OPTIONS}


def settings():
    selected = os.environ.get("ENV_FILE")
    path = Path(selected) if selected else PROJECT / ".env"
    values = {}
    if selected or path.exists() or path.is_symlink():
        if not path.is_file():
            raise ValueError(f"ENV_FILE: нужен существующий обычный файл: {path}")
        for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError(f"{path}:{number}: ожидается KEY=VALUE")
            if value.startswith(("'", '"')):
                if len(value) < 2 or value[-1] != value[0]:
                    raise ValueError(f"{path}:{number}: незакрытое значение в кавычках")
                value = value[1:-1]
            if key in KEYS:
                values[key] = value
    return {key: os.environ.get(key, values.get(key, "")) for key in KEYS}


def required_paths(keys, values):
    missing = [key for key in keys if not values[key].strip()]
    if missing:
        hint = "Задайте в .env, ENV_FILE или экспортируйте переменные."
        if not sys.stdin.isatty():
            raise ValueError(f"Не заданы: {', '.join(missing)}. {hint}")
        for key in missing:
            print(f"{key} (путь): ", end="", file=sys.stderr, flush=True)
            line = sys.stdin.readline()
            if not line.strip():
                raise ValueError(f"Не задан {key}: пустой ввод или EOF. {hint}")
            values[key] = line.rstrip("\n")
    paths = {}
    for key in keys:
        path = Path(values[key]).absolute()
        if key in {"LIBRARY", "AUTOROTATE_OUTPUT", "REPAIR_OUTPUT"}:
            if not path.is_dir():
                raise ValueError(f"{key}: нужен существующий каталог: {path}")
        elif key != "VIDEO_OUTPUT" and not path.is_file():
            raise ValueError(f"{key}: нужен существующий файл: {path}")
        if key == "VIDEO_OUTPUT" and (not path.parent.is_dir() or path.exists() or path.is_symlink()):
            raise ValueError(f"{key}: нужен новый файл в существующем каталоге: {path}")
        paths[key] = str(path)
    return paths


def options(key, raw):
    value_names, switches = (set(part.split()) for part in OPTIONS[key])
    try:
        tokens = iter(shlex.split(raw))
    except ValueError as error:
        raise ValueError(f"{key}: {error}") from error
    args = []
    for token in tokens:
        flag, sep, value = token.partition("=")
        if flag.startswith("--") and flag[2:] in value_names:
            if not sep:
                next_value = next(tokens, None)
                if next_value is None or next_value.startswith("--"):
                    raise ValueError(f"{key}: требуется значение для {flag}; используйте {flag}=VALUE")
                value = next_value
            args.append(f"{flag}={value}")
        elif flag.startswith("--") and flag[2:] in switches and not sep:
            args.append(flag)
        else:
            raise ValueError(f"{key}: недопустимый параметр или позиционный аргумент")
    return args


def command(target, values):
    route = APPLY.get(target, target)
    cli, keys, opts = ROUTES[route]
    if target == "repair-apply":
        keys += " REPAIR_OUTPUT"
    flags = options(opts, values[opts]) if opts else []
    paths = required_paths(keys.split(), values)
    args = cli.split()
    if "LIBRARY" in paths:
        root = Path(paths["LIBRARY"]).resolve()
        for flag in flags:
            name, _, value = flag.partition("=")
            if name in {"--plan-out", "--error-log"} and Path(value).resolve().is_relative_to(root):
                raise ValueError(f"{opts}: {name} должен указывать за пределы LIBRARY")
        if args[0] == "rename":
            journal = paths.get("RENAME_JOURNAL")
            if journal:
                flags[:0] = [f"--rollback={journal}", f"--journal={journal}"]
            elif values["RENAME_JOURNAL"].strip():
                flags.append(f"--journal={values['RENAME_JOURNAL']}")
            positional = [paths["LIBRARY"]]
        else:
            flags.append(f"--root={paths['LIBRARY']}")
            positional = []
    else:
        positional = list(paths.values())
    if "DEDUPE_PLAN" in paths:
        flags.append(f"--plan={paths['DEDUPE_PLAN']}")
    if "AUTOROTATE_OUTPUT" in paths:
        flags.append(f"--output-dir={paths['AUTOROTATE_OUTPUT']}")
    if "REPAIR_OUTPUT" in paths:
        flags.append(f"--output-dir={paths['REPAIR_OUTPUT']}")
    if route in {"dedupe", "dedupe-plan"}:
        mode = values["DEDUPE_MODE"] or ("dup" if route == "dedupe" else "")
        if mode:
            flags.append(f"--mode={mode}")
    if target in APPLY:
        flags.append("--apply")
    return args + flags + positional


def main(target):
    if target not in ROUTES and target not in APPLY:
        raise ValueError(f"неизвестная цель Make: {target}")
    args = command(target, settings())
    env = dict(os.environ, PYTHONPATH=str(PROJECT / "src"))
    bin_dir = PROJECT / ".tools/bin"
    if bin_dir.is_dir():
        env["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", os.defpath)
    return subprocess.run([sys.executable, "-m", "media_tools", *args], env=env).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1]))
    except (OSError, ValueError) as error:
        sys.exit(f"media-tools Make: {error}")
    except KeyboardInterrupt:
        sys.exit(130)

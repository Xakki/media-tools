# media-tools

Standalone Python 3.11+ CLI for photo libraries and individual video files. No runtime Python dependencies.

## Quickstart

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
media-tools --version
python -m media_tools --help

media-tools dedupe --root /path/to/library --mode dup
media-tools dedupe --root /path/to/library --plan /path/to/dedupe-plan-dup-XXXX.json --apply
media-tools dedupe --root /path/to/library --revert      # preview restore
media-tools dedupe --root /path/to/library --revert --apply
media-tools rename /path/to/library --spaces _ --case lower
media-tools short-video --root /path/to/library --max-seconds 5
media-tools sidecar --root /path/to/library
media-tools video info /path/to/input.mp4
media-tools video render /path/to/input.mp4 /path/to/rendered.mp4 --profile mp4-h264 --apply
media-tools video stabilize /path/to/input.mp4 /path/to/stabilized.mp4 --apply
```

Run `media-tools COMMAND --help` or `media-tools video stabilize --help` for options. Use `--apply` only after reviewing the dry run. For rename rollback, supply the original roots and `--rollback JOURNAL`; add `--apply` to restore. Video `--preview` is distinct from dry run: with `--apply`, it permits reported metadata or auxiliary-stream changes (for example different MP4 container brands).

## Native dependencies

- Exact dedupe uses Python alone: known photo/video extensions, file-size groups and SHA-256. No Czkawka needed.
- Similarity (`dedupe --mode image|video`) requires a native Czkawka CLI supporting JSON output; use `--czkawka /path/to/czkawka_cli` and `--cache-dir DIR` if needed. Similar videos require `ffprobe`; ExifTool improves metadata ranking when installed.
- `short-video` needs `ffprobe`. `video` needs `ffprobe` for inspection, and FFmpeg with encoders matching the selected profile for rendering (e.g. `libx264`). `video stabilize` additionally needs the `vidstabdetect` and `vidstabtransform` filters.
- `sidecar` needs native `exiftool` on `PATH` when processing metadata. It supports Google Takeout sidecars for JPEG, HEIC and MP4/MOV/M4V.

For Linux x86-64 on Debian 13, this optional setup installs pinned Czkawka 12.0.2 and ExifTool 13.25 into the ignored `.tools/` directory, without `sudo`. It uses `gh` (with access to GitHub releases), `apt`, `dpkg-deb` and `sha256sum` to fetch and verify official artifacts. ExifTool requires Perl on `PATH`. Install FFmpeg and ffprobe separately (on Debian, the `ffmpeg` package); the build needs the `vidstabdetect` and `vidstabtransform` filters and `libx264`. The CLI never downloads tools at runtime.

```sh
sh tools/setup-native.sh
export PATH="$PWD/.tools/bin:$PATH"
czkawka_cli --version
exiftool -ver
ffmpeg -hide_banner -filters | grep vidstab
ffmpeg -hide_banner -encoders | grep libx264
```

System installations on `PATH` work too; use `--czkawka` to override the Czkawka executable.

## Safety and artifacts

- A library root or video input is always explicit; there is no default library. Do not edit the library concurrently with a job. Keep a backup before applying bulk changes.
- All media writes and restores require `--apply`. Dry runs can write plans, diagnostic logs or cache data. Default state is under `$XDG_STATE_HOME/media-tools` (fallback `~/.local/state/media-tools`); Czkawka cache uses `$XDG_CACHE_HOME/media-tools` (fallback `~/.cache/media-tools`). `--workdir`, `--error-log`, `--journal` and `--cache-dir` override the relevant paths. Keep overrides outside the package and away from library originals.
- Dedupe and short-video quarantine rather than delete. Move journals stay with held files under `_duplicates` and `_short_video`; their destinations must stay below the explicit root. Saved dedupe plans retain the root, move/keep paths, and content fingerprints for both files and any moved sidecar. Rejecting a stale/unsafe entry rejects the entire plan before moving. Regenerate old plans that lack fingerprints. Restore previews do not move files.
- Sidecar apply writes missing tags into the original media, verifies the tags, and archives the sidecars. Restore moves sidecars back but **does not undo metadata writes**. Sidecars joined to held files are restored via the corresponding quarantine command.
- Video writes one separate output and an adjacent `<output>.json` report. The output directory must exist and support hard links for no-clobber publication. Neither the source nor an existing output/report is overwritten. Strict mode does not publish on metadata or stream mismatch.

## Tests

After installation, run `python -m unittest discover -s tests -v`. This suite uses synthetic files only; its stabilization smoke test skips if the necessary FFmpeg tools, filters or encoder are missing.

For native integration, put at least two visually distinct private JPEGs in `test/example/`, set up the native tools above and run `make test-media`. Missing fixtures or tools fail rather than skip. The suite checks exact and similar photo/video duplicates, strict cutoff (`4.8`, `5.0`, `5.2` seconds), stabilization, rename and Takeout metadata read back with ExifTool. It checks original names and SHA-256 before and after the run. Only independent copies and labeled synthetic videos are modified; outputs, plans and journals are retained in a fresh ignored `test/example-fixed/native-*` directory. Do not commit or share either media directory.

Both suites accept `MEDIA_TOOLS_CONSOLE=/absolute/path/to/media-tools` to exercise an installed CLI instead of `python -m media_tools`.

## Deferred

Legacy CuVista batch processing/replacement, repair, AI workflows and the old short-video folder migration are not included.

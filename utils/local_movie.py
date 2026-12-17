"""Create one new MP4 from explicit, stable local PNGs, off the UI thread."""

import json
import os
import re
import stat
import struct
import subprocess
import tempfile
import time
from pathlib import Path


class LocalMovieError(Exception):
    """Safe to display to the artist."""


def numbered_sequence(names):
    """Offer an explicit signed sort for a single numbered series."""
    by_number = {}
    prefix = None
    for name in names:
        match = re.fullmatch(r"(.*?)(-?[0-9]+)\.png", name, re.IGNORECASE)
        if not match or len(match[2]) > 11 or (prefix is not None and prefix != match[1]):
            return None
        prefix = match[1]
        number = int(match[2])
        if number in by_number:
            return None
        by_number[number] = name
    return tuple(by_number[i] for i in sorted(by_number))


def _check_stop(should_stop):
    if should_stop():
        raise LocalMovieError("Movie creation stopped.")


def _path(value):
    if not isinstance(value, str) or not value.isprintable():
        raise LocalMovieError("Choose an absolute local path.")
    path = Path(value)
    if (not path.is_absolute() or value.startswith(("//", "\\\\")) or str(path) != value
            or ".." in path.parts or (os.name != "nt" and "\\" in value)
            or ":" in value[len(path.anchor):] or len(value.encode()) > 900
            or len(path.name.encode()) > 240):
        raise LocalMovieError("Use short absolute local paths without links or traversal.")
    return path


def _local_stat(path):
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
        raise LocalMovieError("Choose local files and folders without links or placeholders.")
    return info


def _folders(paths, should_stop):
    # Receipts can be several levels above a frame (layout/generation/pass).
    folders = {}
    entries = 0
    for path in paths:
        _check_stop(should_stop)
        if path.parent in folders:
            continue
        for folder in reversed(path.parents):
            if folder in folders:
                continue
            info = _local_stat(folder)
            if not stat.S_ISDIR(info.st_mode):
                raise LocalMovieError("Choose ordinary local folders without links.")
            folders[folder] = info.st_dev, info.st_ino
            with os.scandir(folder) as names:
                for entry in names:
                    entries += 1
                    _check_stop(should_stop)
                    if entries > 100_000:
                        raise LocalMovieError("Choose smaller local folders.")
                    if entry.name.casefold().startswith((".sulu-render-download", ".sulu-download-")):
                        raise LocalMovieError("Choose folders outside render downloads and active transfers.")
    return folders


def _snapshot(frames, output, should_stop):
    folders = _folders((output, *frames), should_stop)
    if os.path.lexists(output):
        raise FileExistsError
    stamps = []
    for path in frames:
        _check_stop(should_stop)
        info = _local_stat(path)
        if not stat.S_ISREG(info.st_mode) or not 45 <= info.st_size <= 256 * 1024 * 1024:
            raise LocalMovieError("Select regular local PNGs up to 256 MB each, without links.")
        stamps.append((info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    if len({s[:2] for s in stamps}) != len(frames):
        raise LocalMovieError("Select each frame only once.")
    return folders, stamps


def _dimensions(path):
    with path.open("rb") as image:
        header = image.read(24)
        image.seek(-12, os.SEEK_END)
        if (len(header) != 24 or not header.startswith(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR")
                or image.read(12) != b"\0\0\0\0IEND\xaeB\x60\x82"):
            raise LocalMovieError("Select complete PNG files.")
    return struct.unpack(">II", header[16:])


# The sequencer can silently render black for an unreadable frame. Decode
# individually inside the same factory Blender before running the exporter.
_DECODE = """
import bpy, json, sys
with open(sys.argv[-1], encoding='utf-8') as manifest_file:
    selection = json.load(manifest_file)
for filename in selection['files']:
    image = bpy.data.images.load(filename, check_existing=False)
    if list(image.size) != selection['size'] or not image.has_data:
        raise ValueError('Unreadable frame')
    bpy.data.images.remove(image)
"""


def _run(blender, manifest, should_stop):
    work = manifest.parent
    env = {key: str(work) for key in ("HOME", "TMPDIR", "TEMP", "TMP", "USERPROFILE",
                                      "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")}
    if os.name == "nt":
        env["SystemRoot"] = os.environ["SystemRoot"]
    command = [
        str(blender), "--background", "--factory-startup", "--offline-mode", "--disable-autoexec",
        "-t", "1", "--python-exit-code", "2", "--python-expr", _DECODE,
        "--python-exit-code", "1", "--python", str(Path(__file__).with_name("blender_video_export.py")),
        "--", str(manifest),
    ]
    _check_stop(should_stop)
    with subprocess.Popen(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as child:
        deadline = time.monotonic() + 3600
        try:
            while child.poll() is None:
                _check_stop(should_stop)
                if time.monotonic() >= deadline:
                    raise LocalMovieError("Movie creation exceeded one hour. Select fewer frames.")
                time.sleep(0.1)
        finally:
            if child.poll() is None:
                child.kill()  # Popen's context manager reaps before temporary files go away.
        if child.returncode == 2:
            raise LocalMovieError("Blender could not read a selected PNG.")
        if child.returncode:
            raise LocalMovieError("Blender could not encode the MP4.")


def encode_movie(*, blender, files, output, fps, fps_base, should_stop):
    """Return the absolute path after exclusive publication, or raise LocalMovieError."""
    if not isinstance(files, (list, tuple)) or not 2 <= len(files) <= 20_000:
        raise LocalMovieError("Select 2 to 20,000 PNGs in playback order.")
    if (type(fps) is not int or not 1 <= fps <= 240 or type(fps_base) not in (float, int)
            or not 1 <= fps_base <= fps):
        raise LocalMovieError("Use a frame rate from 1 to 240 fps.")
    if not callable(should_stop):
        raise LocalMovieError("Movie creation requires a cancellation check.")
    _check_stop(should_stop)
    blender, output = _path(blender), _path(output)
    frames = []
    for value in tuple(files):
        _check_stop(should_stop)
        path = _path(value)
        if path.suffix.lower() != ".png" or path.name.startswith("."):
            raise LocalMovieError("Select only PNG frames.")
        frames.append(path)
    if (output.suffix.lower() != ".mp4" or output.name.startswith(".")
            or any(char in str(output.parent) for char in "#<>")):
        raise LocalMovieError("Choose a new local .mp4 path without frame placeholders.")
    try:
        if not blender.is_file() or blender.resolve(strict=True) != blender:
            raise LocalMovieError("Choose a local Blender executable without links.")
        before = _snapshot(frames, output, should_stop)
        size = _dimensions(frames[0])
        if any(n % 2 or not 16 <= n <= 8192 for n in size):
            raise LocalMovieError("Use even frame dimensions from 16 to 8192 pixels.")
        for frame in frames[1:]:
            _check_stop(should_stop)
            if _dimensions(frame) != size:
                raise LocalMovieError("Select frames of the same dimensions.")
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".movie-") as temp:
            movie = Path(temp) / "review.mp4"
            manifest = Path(temp) / "selection.json"
            selection = dict(files=list(map(str, frames)), size=size, fps=fps, fps_base=fps_base,
                             output_path=str(movie))
            manifest.write_text(json.dumps(selection), encoding="utf-8")
            _run(blender, manifest, should_stop)
            if _snapshot(frames, output, should_stop) != before:
                raise LocalMovieError("A frame or folder changed. Select the files again.")
            if not stat.S_ISREG(_local_stat(movie).st_mode):
                raise LocalMovieError("Blender did not create a movie.")
            with movie.open("rb") as stream:
                if stream.read(8)[4:] != b"ftyp":
                    raise LocalMovieError("Blender did not create an MP4.")
            _check_stop(should_stop)
            os.link(movie, output)  # Atomic create only. Never fall back to replacement.
        return str(output)
    except FileExistsError:
        raise LocalMovieError("Choose a new MP4 name. The destination already exists.") from None
    except OSError:
        raise LocalMovieError("Check local file access, free space and hard link support.") from None

"""Read local image choices without opening a download session or writing to disk.

Only a completed receipt identifies a coordinator output. Ordinary downloads
publish whole files by rename and may share a folder between same-name jobs.
Discover and verify off the UI thread. Never guess a frame from its filename.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Callable, Optional, Tuple

from .artifact_client import CoordinatorError, artifact_relative_path


# Matches the still-image formats used by the download worker.
IMAGE_EXTENSIONS = frozenset({
    ".avif", ".bmp", ".cin", ".dpx", ".exr", ".hdr", ".jpeg", ".jpg", ".jp2",
    ".png", ".rgb", ".tga", ".tif", ".tiff", ".webp",
})
MAX_ENTRIES = 20000                  # directory entries walked or receipt rows read
MAX_RESULTS = 500                    # default number of results
MAX_STATE_BYTES = 16384              # same cap as ArtifactDownloader
MAX_DATABASE_BYTES = 64 * 1024 * 1024
MAX_VERIFY_BYTES = 4 * 1024 * 1024 * 1024

STATE_FORMAT = "sulu-render-download/v1"
_MARKER = ".sulu-render-download"
_STATE = _MARKER + ".json"
_DATABASE = _MARKER + ".sqlite"
# Present while a downloader runs, or after one was interrupted mid-write.
_BUSY = (_MARKER + ".pending", _DATABASE + "-wal", _DATABASE + "-shm", _DATABASE + "-journal")
_OPAQUE = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


class LocalOutputError(Exception):
    """``code`` is one of: no_folder, unsafe_path, identity_required, other_job,
    not_ready, corrupt_receipts, too_many, too_large, missing, changed, cancelled."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Output:
    key: str                 # receipt identity (coordinator) or local relative path (folder)
    label: str               # what the user picks; repeated attempts carry "[layout/generation]"
    logical_path: str        # render output name
    local_path: str          # slash-separated, relative to the job folder
    attempt: Optional[str]   # "layout/generation" in a coordinator folder
    size: int
    stamp: Tuple[int, int, int, int]  # st_dev, st_ino, st_size, st_mtime_ns at listing time
    sha256: Optional[str]    # receipt digest (coordinator only)


@dataclass(frozen=True)
class Listing:
    mode: str                         # "folder" or "coordinator"
    job: Optional[Tuple[str, str]]    # (organization_id, job_id); None for "folder"
    outputs: Tuple[Output, ...]       # sorted by label, at most ``limit``
    total: int                        # matches before the limit
    truncated: bool
    skipped: int                      # complete receipts whose local file is missing or changed


def job_directory(parent: str, name: str, job_id: str) -> str:
    """Use the download worker's folder name, never its working-directory fallback."""
    if not parent.strip() or not os.path.isabs(parent) or "://" in parent:
        raise LocalOutputError("no_folder")
    folder = re.sub(r'[\\/:*?"<>|]+', "_", name).strip() or f"job_{job_id}"
    if not folder.rstrip(" .") or os.path.basename(folder) != folder or any(ord(c) < 32 for c in folder):
        raise LocalOutputError("unsafe_path")
    return os.path.join(parent.strip(), folder)


def coordinator_local_path(layout, generation, relative_path):
    try:
        return artifact_relative_path({
            "layout": layout, "generation": generation, "relative_path": relative_path,
        }).as_posix()
    except (CoordinatorError, UnicodeError):
        raise LocalOutputError("corrupt_receipts") from None


def _root(job_dir) -> Path:
    """Resolve ancestors like the downloader does; the job folder itself must be a real folder."""
    path = Path(job_dir)
    if not path.is_absolute() or path.name in ("", ".", "..") or "://" in str(job_dir):
        raise LocalOutputError("unsafe_path")
    root = Path(os.path.realpath(path.parent)) / path.name
    try:
        info = os.lstat(root)
    except OSError:
        raise LocalOutputError("no_folder") from None
    if not stat.S_ISDIR(info.st_mode) or _is_link(root, info):
        raise LocalOutputError("unsafe_path" if stat.S_ISLNK(info.st_mode) else "no_folder")
    return root


def _is_link(path, info) -> bool:
    junction = getattr(os.path, "isjunction", None)  # Python 3.12+, Windows junctions
    return stat.S_ISLNK(info.st_mode) or bool(junction and junction(path))


def _stamp(info) -> Tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _lstat_inside(root: Path, relative: str):
    """lstat a regular file under root without following any link on the way."""
    parts = relative.split("/")
    if (not relative or relative.startswith("/") or "\\" in relative or (os.name == "nt" and ":" in relative)
            or any(p in ("", ".", "..") for p in parts)):
        raise LocalOutputError("unsafe_path")
    current = root
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = os.lstat(current)
        except OSError:
            raise LocalOutputError("missing") from None
        if _is_link(current, info):
            raise LocalOutputError("unsafe_path")
        last = index == len(parts) - 1
        if (last and not stat.S_ISREG(info.st_mode)) or (not last and not stat.S_ISDIR(info.st_mode)):
            raise LocalOutputError("missing")
    return current, info


def _has_receipts(root: Path, should_stop):
    """Check for any downloader state directly in the job folder."""
    with os.scandir(root) as entries:
        for count, entry in enumerate(entries):
            if should_stop():
                raise LocalOutputError("cancelled")
            if count >= MAX_ENTRIES:
                raise LocalOutputError("too_many")
            if entry.name.casefold().startswith(_MARKER):
                return True
    return False


def _snapshot(root: Path):
    found = {}
    for name in (_STATE, _DATABASE, *_BUSY):
        try:
            found[name] = _stamp(os.lstat(root / name))
        except FileNotFoundError:
            found[name] = None
        except OSError:
            raise LocalOutputError("not_ready") from None
    return found


def _read_small(path: Path, limit: int) -> bytes:
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or _is_link(path, info):
        raise LocalOutputError("corrupt_receipts")
    if info.st_size > limit:
        raise LocalOutputError("too_large")
    with open(path, "rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise LocalOutputError("too_large")
    return data


def _receipts(root: Path, organization_id, job_id):
    """Check a closed receipt database in memory, leaving the original untouched."""
    if organization_id is None or job_id is None:
        raise LocalOutputError("identity_required")
    organization_id, job_id = str(organization_id), str(job_id)
    if not _OPAQUE.fullmatch(organization_id) or not _OPAQUE.fullmatch(job_id):
        raise LocalOutputError("identity_required")
    before = _snapshot(root)
    if any(before[name] is not None for name in _BUSY) or before[_STATE] is None or before[_DATABASE] is None:
        raise LocalOutputError("not_ready")
    try:
        state = json.loads(_read_small(root / _STATE, MAX_STATE_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        raise LocalOutputError("corrupt_receipts") from None
    if not isinstance(state, dict) or state.get("format") != STATE_FORMAT or set(state) != {"organization_id", "job_id", "format"}:
        raise LocalOutputError("corrupt_receipts")
    if state != {"organization_id": organization_id, "job_id": job_id, "format": STATE_FORMAT}:
        raise LocalOutputError("other_job")
    try:
        data = bytearray(_read_small(root / _DATABASE, MAX_DATABASE_BYTES))
    except OSError:
        raise LocalOutputError("not_ready") from None
    if len(data) < 100 or not data.startswith(b"SQLite format 3\x00"):
        raise LocalOutputError("corrupt_receipts")
    if data[18] == 2 and data[19] == 2:
        data[18] = data[19] = 1  # WAL header; the -wal file is absent, so the main file is whole
    memory = sqlite3.connect(":memory:")
    try:
        memory.deserialize(bytes(data))
        if memory.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise LocalOutputError("corrupt_receipts")
        rows = memory.execute("SELECT identity, receipt FROM outputs LIMIT ?", (MAX_ENTRIES + 1,)).fetchall()
    except sqlite3.Error:
        raise LocalOutputError("corrupt_receipts") from None
    finally:
        memory.close()
    if len(rows) > MAX_ENTRIES:
        raise LocalOutputError("too_many")
    if _snapshot(root) != before:
        raise LocalOutputError("changed")
    receipts = {}
    for identity, raw in rows:
        try:
            entry = json.loads(raw) if isinstance(raw, str) and len(raw) <= MAX_STATE_BYTES else None
        except ValueError:
            entry = None
        if not isinstance(identity, str) or not _HEX64.fullmatch(identity) or identity in receipts or not isinstance(entry, dict):
            raise LocalOutputError("corrupt_receipts")
        layout, logical, generation = entry.get("layout"), entry.get("relative_path"), entry.get("generation")
        size, offset, complete = entry.get("size"), entry.get("offset"), entry.get("complete", False)
        if (entry.get("local_path") != coordinator_local_path(layout, generation, logical)
                or identity != hashlib.sha256(json.dumps([layout, logical, generation], ensure_ascii=False).encode()).hexdigest()
                or type(size) is not int or type(offset) is not int or not 0 <= offset <= size
                or not isinstance(entry.get("sha256"), str) or not _HEX64.fullmatch(entry["sha256"])
                or type(complete) is not bool or (complete and offset != size)):
            raise LocalOutputError("corrupt_receipts")
        receipts[identity] = entry
    return receipts


def _folder_outputs(root: Path, should_stop):
    outputs, pending, seen = [], [root], 0
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                if should_stop():
                    raise LocalOutputError("cancelled")
                seen += 1
                if seen > MAX_ENTRIES:
                    raise LocalOutputError("too_many")
                if (entry.is_symlink() or entry.name.casefold().startswith(".sulu-")
                        or not entry.name.isprintable() or "\\" in entry.name):
                    continue
                path = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                if _is_link(path, info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and info.st_size > 0 and path.suffix.lower() in IMAGE_EXTENSIONS:
                    relative = path.relative_to(root).as_posix()
                    outputs.append(Output(relative, relative, relative, relative, None, info.st_size, _stamp(info), None))
    return outputs


def _coordinator_outputs(root: Path, receipts, should_stop):
    outputs, skipped = [], 0
    for identity, entry in receipts.items():
        if should_stop():
            raise LocalOutputError("cancelled")
        if not entry.get("complete") or PurePosixPath(entry["relative_path"]).suffix.lower() not in IMAGE_EXTENSIONS:
            continue
        try:
            _path, info = _lstat_inside(root, entry["local_path"])
        except LocalOutputError:
            skipped += 1
            continue
        if not info.st_size or info.st_size != entry["size"]:
            skipped += 1
            continue
        attempt = entry["layout"] + "/" + entry["generation"]
        outputs.append(Output(identity, entry["relative_path"], entry["relative_path"], entry["local_path"], attempt, info.st_size, _stamp(info), entry["sha256"]))
    repeated = {}
    for output in outputs:
        repeated[output.logical_path] = repeated.get(output.logical_path, 0) + 1
    # Repeated attempts of one logical name stay separate, explicitly labelled choices.
    return [o if repeated[o.logical_path] == 1 else replace(o, label=f"{o.logical_path} [{o.attempt}]") for o in outputs], skipped


def list_outputs(job_dir, *, organization_id=None, job_id=None, search: str = "", limit: int = MAX_RESULTS,
                 should_stop: Callable[[], bool] = lambda: False) -> Listing:
    """Bounded, read-only list of finished local images, filtered by ``search``.

    ``search`` keeps outputs whose label contains every whitespace-separated
    term (case-insensitive). ``organization_id``/``job_id`` are required for a
    coordinator folder and ignored for an ordinary one.
    """
    root = _root(job_dir)
    limit = max(1, min(int(limit), MAX_ENTRIES))
    if _has_receipts(root, should_stop):
        receipts = _receipts(root, organization_id, job_id)
        outputs, skipped = _coordinator_outputs(root, receipts, should_stop)
        mode, job = "coordinator", (str(organization_id), str(job_id))
    else:
        outputs, skipped, mode, job = _folder_outputs(root, should_stop), 0, "folder", None
    terms = [term.casefold() for term in str(search or "").split()]
    matches = [o for o in outputs if all(term in o.label.casefold() for term in terms)]
    matches.sort(key=lambda o: (o.label.casefold(), o.label, o.key))
    return Listing(mode, job, tuple(matches[:limit]), len(matches), len(matches) > limit, skipped)


def verify_output(job_dir, listing: Listing, output: Output, *, should_stop: Callable[[], bool] = lambda: False,
                  max_bytes: int = MAX_VERIFY_BYTES) -> str:
    """Re-check one chosen output and return its absolute path; run in a worker.

    Refuses (``changed``/``missing``/``not_ready``) when the file or its receipt
    differs from the listing. Coordinator bytes must hash to the receipt.
    """
    if should_stop():
        raise LocalOutputError("cancelled")
    root = _root(job_dir)
    if listing.mode == "coordinator":
        if not _has_receipts(root, should_stop):
            raise LocalOutputError("changed")
        before = _snapshot(root)
        receipts = _receipts(root, *listing.job)
        entry = receipts.get(output.key, {})
        if (not entry.get("complete") or entry.get("local_path") != output.local_path
                or entry.get("sha256") != output.sha256 or entry.get("size") != output.size):
            raise LocalOutputError("changed")
    elif listing.mode != "folder" or _has_receipts(root, should_stop) or output.key != output.local_path:
        raise LocalOutputError("changed")
    path, info = _lstat_inside(root, output.local_path)
    if _stamp(info) != output.stamp:
        raise LocalOutputError("changed")
    if output.size > max_bytes:
        raise LocalOutputError("too_large")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    with os.fdopen(descriptor, "rb") as stream:
        if _stamp(os.fstat(stream.fileno())) != output.stamp:
            raise LocalOutputError("changed")
        if output.sha256 is not None:
            digest, remaining = hashlib.sha256(), output.size
            while remaining:
                if should_stop():
                    raise LocalOutputError("cancelled")
                chunk = stream.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise LocalOutputError("changed")
                digest.update(chunk)
                remaining -= len(chunk)
            if stream.read(1) or digest.hexdigest() != output.sha256:
                raise LocalOutputError("changed")
        if _stamp(os.fstat(stream.fileno())) != output.stamp:
            raise LocalOutputError("changed")
    if should_stop():
        raise LocalOutputError("cancelled")
    if listing.mode == "coordinator" and before != _snapshot(root):
        raise LocalOutputError("changed")
    if not still_unchanged(str(path), output):
        raise LocalOutputError("changed")
    return str(path)


def still_unchanged(path: str, output: Output) -> bool:
    """Cheap main-thread re-check right before ``bpy.data.images.load(path)``."""
    try:
        current = Path(path)
        parent = current
        for _ in output.local_path.split("/"):
            parent = parent.parent
        checked, info = _lstat_inside(_root(parent), output.local_path)
        return checked == current and _stamp(info) == output.stamp
    except (LocalOutputError, OSError):
        return False

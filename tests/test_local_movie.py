"""Local movie selection, refusal, cancellation and exclusive publication."""

import json
import os
from pathlib import Path
import struct
from unittest.mock import MagicMock
import zlib

import pytest

from utils import local_movie as movie


def png(path, rgb, width=64):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", width, 64, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\0" + bytes(rgb) * width) * 64)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b""))
    return str(path)


@pytest.fixture
def selection(tmp_path, monkeypatch):
    a, b = tmp_path / "A", tmp_path / "B"
    a.mkdir()
    b.mkdir()
    png(a / "2.png", (0, 255, 0))  # Same basename as the middle frame. Never selected.
    files = [png(a / "10.png", (255, 0, 0)), png(b / "2.png", (255, 255, 0)),
             png(a / "-1.png", (0, 0, 255))]
    blender = tmp_path / "blender"
    blender.touch()
    monkeypatch.setattr(movie.subprocess, "Popen", MagicMock(side_effect=AssertionError("Unexpected launch")))
    yield dict(files=files, output=str(tmp_path / "My cut.mp4"), blender=str(blender),
               fps=24, fps_base=1.001, should_stop=lambda: False)
    assert not list(tmp_path.glob(".movie-*"))
    assert all(Path(path).is_file() for path in files)


def finished(blender, manifest, should_stop):
    data = json.loads(manifest.read_text("utf-8"))
    Path(data["output_path"]).write_bytes(b"\0\0\0\x20ftypisom")
    return data


def test_only_explicit_frames_in_playback_order(selection, monkeypatch):
    def encode(blender, manifest, should_stop):
        data = finished(blender, manifest, should_stop)
        assert data["files"] == selection["files"]
        assert (data["fps"], data["fps_base"]) == (24, 1.001)

    monkeypatch.setattr(movie, "_run", encode)
    assert movie.encode_movie(**selection) == selection["output"]
    assert Path(selection["output"]).read_bytes().endswith(b"ftypisom")


def test_preflight(selection, tmp_path):
    first, second, _ = selection["files"]
    alias = tmp_path / "alias.png"
    os.link(first, alias)
    odd = png(tmp_path / "odd.png", (0, 0, 0), 63)
    different = png(tmp_path / "different.png", (0, 0, 0), 80)
    bad = tmp_path / "invalid.png"
    bad.write_bytes(Path(first).read_bytes()[:-10])
    huge = png(tmp_path / "huge.png", (0, 0, 0), 8194)
    for invalid in (
        [first], [first, first], [str(alias), first], [first, different], [odd, second],
        [str(bad), first], [huge, first], [first, "relative.png"], [first, None],
        [first, str(tmp_path / "absent.png")], [first, str(tmp_path / "image.jpg")],
        [first, str(tmp_path / "A" / ".." / "B" / "2.png")], [first] * 20_001,
    ):
        with pytest.raises(movie.LocalMovieError):
            movie.encode_movie(**dict(selection, files=invalid))
    for override in (dict(output=""), dict(output="relative.mp4"), dict(output="//bad/out.mp4"),
                     dict(output=first), dict(output=selection["output"] + "/"), dict(blender=""),
                     dict(fps=0), dict(fps=23.9), dict(fps_base=float("nan")), dict(fps_base=0)):
        with pytest.raises(movie.LocalMovieError):
            movie.encode_movie(**{**selection, **override})
    assert not Path(selection["output"]).exists()


def test_links_and_existing_destinations(selection, tmp_path):
    first, second, _ = selection["files"]
    link = tmp_path / "alias.png"
    link.symlink_to(first)
    folder = tmp_path / "alias"
    folder.symlink_to(tmp_path / "A", target_is_directory=True)
    dest = Path(selection["output"])
    dangling = tmp_path / "link.mp4"
    dangling.symlink_to(tmp_path / "absent")
    for override in (dict(files=[str(link), second]), dict(files=[str(folder / "10.png"), second]),
                     dict(output=str(folder / "new.mp4")), dict(output=str(dangling))):
        with pytest.raises(movie.LocalMovieError):
            movie.encode_movie(**{**selection, **override})
    dest.write_bytes(b"existing")
    with pytest.raises(movie.LocalMovieError):
        movie.encode_movie(**selection)
    assert dest.read_bytes() == b"existing" and dangling.is_symlink()


@pytest.mark.parametrize("suffix", [".lock", ".json", ".pending", ".sqlite", ".sqlite-wal",
                                    ".sqlite-shm", ".sqlite-journal"])
def test_transfer_root_above_frames(selection, tmp_path, suffix):
    (tmp_path / (".sulu-render-download" + suffix)).touch()
    with pytest.raises(movie.LocalMovieError, match="transfer"):
        movie.encode_movie(**selection)


@pytest.mark.parametrize("change", ["frame", "transfer", "cancel", "race", "failed", "missing"])
def test_no_publication(selection, monkeypatch, tmp_path, change):
    dest = Path(selection["output"])
    stopped = False

    def encode(blender, manifest, should_stop):
        nonlocal stopped
        if change == "missing":
            return
        finished(blender, manifest, should_stop)
        if change == "frame":
            path = Path(selection["files"][1])
            path.write_bytes(path.read_bytes() + b"changed")
        elif change == "transfer":
            (tmp_path / "B" / ".sulu-download-part").touch()
        elif change == "cancel":
            stopped = True
        elif change == "failed":
            raise OSError("private failure details")

    link = os.link

    def race(movie_path, output):
        dest.write_bytes(b"other writer")
        link(movie_path, output)

    if change == "race":
        monkeypatch.setattr(os, "link", race)
    monkeypatch.setattr(movie, "_run", encode)
    with pytest.raises(movie.LocalMovieError) as error:
        movie.encode_movie(**dict(selection, should_stop=lambda: stopped))
    assert "private" not in str(error.value)
    if change == "race":
        assert dest.read_bytes() == b"other writer"
    else:
        assert not dest.exists()


def test_stop_running_child(selection, monkeypatch):
    process = movie.subprocess.Popen
    process.side_effect = None
    child = process.return_value.__enter__.return_value
    child.poll.return_value = None
    monkeypatch.setenv("MOVIE_PRIVATE", "must not reach Blender")
    with pytest.raises(movie.LocalMovieError, match="stopped"):
        movie.encode_movie(**dict(selection, should_stop=lambda: process.called))
    args, options = process.call_args
    assert {"--factory-startup", "--offline-mode", "--disable-autoexec"} <= set(args[0])
    assert "MOVIE_PRIVATE" not in options["env"]
    child.kill.assert_called_once()
    process.return_value.__exit__.assert_called_once()
    assert not Path(selection["output"]).exists()


def test_numeric_order_keeps_original_names_and_gaps():
    files = ("Lighting_1.PNG", "Lighting_-001.png", "Lighting_-010.png", "Lighting_0.png")
    assert movie.numbered_sequence(files) == (files[2], files[1], files[3], files[0])
    assert movie.numbered_sequence(("10.png", "9.png")) == ("9.png", "10.png")


@pytest.mark.parametrize("names", [
    ("shot_001.png", "shot_1.png"),
    ("shot_a.png", "shot_002.png"),
    ("left_1.png", "right_2.png"),
    ("left_1.png", "left_2.jpg"),
])
def test_no_numeric_sort_for_ambiguous_selection(names):
    assert movie.numbered_sequence(names) is None

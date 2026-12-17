"""Local output browser: ordinary folders, coordinator receipts, file identity."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import unquote, urlsplit

package = types.ModuleType("sulu_blender_addon")
package.__path__ = [str(Path(__file__).resolve().parents[1])]
sys.modules.setdefault("sulu_blender_addon", package)
lo = importlib.import_module("sulu_blender_addon.transfers.download.local_outputs")
ARTIFACT = importlib.import_module("sulu_blender_addon.transfers.download.artifact_client")
ORG, JOB = "org_1", "job_1"

# Captured from artifact_client.artifact_relative_path at add-on d3f04e6d.
ENCODINGS = [
    (("attempt_1", "g1", "shot_0001.png"), "attempt_1/g1/shot_0001.png"),
    (("attempt_1", "g1", "Render Pass/Beauty_0001.EXR"), "attempt_1/g1/%52ender%20%50ass/%42eauty_0001.%45%58%52"),
    (("attempt_1", "g1", "céu_-0001.png"), "attempt_1/g1/c%c3%a9u_-0001.png"),
    (("attempt_1", "g1", "con.png"), "attempt_1/g1/%63on.png"),
    (("attempt_1", "g1", "frame.0001."), "attempt_1/g1/frame.0001%2e"),
    (("attempt_1", "g1", "x" * 230 + ".png"), "attempt_1/g1/artifact-eef9196938d1a5823e36c8270efded6644e32fdffb8134b8ce0c5260f89f74d8.png"),
    (("Attempt 2", "g-2", "a/b_0002.tif"), "%41ttempt%202/g-2/a/b_0002.tif"),
]


def tree(root: Path):
    """Every entry under root with its identity, without following links."""
    found = {}
    for folder, dirs, files in os.walk(root):
        for name in dirs + files:
            path = Path(folder, name)
            info = os.lstat(path)
            found[path.relative_to(root).as_posix()] = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_mode)
    return found


class Coordinator:
    """Writes a folder exactly as ArtifactDownloader leaves it after a clean close."""

    def __init__(self, root: Path, org=ORG, job=JOB):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        (root / ".sulu-render-download.lock").write_bytes(b"\x00")
        self.state({"organization_id": org, "job_id": job, "format": "sulu-render-download/v1"})
        self.rows = {}
        self.commit()

    def state(self, value):
        (self.root / ".sulu-render-download.json").write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True), "utf-8")

    def add(self, relative, data=b"image-bytes", *, layout="attempt_1", generation="g1", written=None, complete=True, receipt=None, identity=None):
        """``receipt`` overrides stored receipt fields after the file is written."""
        local = lo.coordinator_local_path(layout, generation, relative)
        target = self.root / local
        target.parent.mkdir(parents=True, exist_ok=True)
        written = data if written is None else written
        target.write_bytes(written)
        offset = len(data) if complete else len(written)
        identity = identity or hashlib.sha256(json.dumps([layout, relative, generation], ensure_ascii=False).encode()).hexdigest()
        entry = {"relative_path": relative, "layout": layout, "generation": generation, "local_path": local, "size": len(data),
                 "offset": offset, "sha256": hashlib.sha256(written[:offset]).hexdigest(), **({"complete": True} if complete else {})}
        entry.update(receipt or {})
        self.rows[identity] = json.dumps(entry, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        self.commit()
        return target

    def raw(self, identity, receipt):
        self.rows[identity] = receipt
        self.commit()

    def commit(self):
        database = self.root / ".sulu-render-download.sqlite"
        link = sqlite3.connect(database)
        link.execute("PRAGMA journal_mode=WAL")
        link.execute("PRAGMA synchronous=OFF")  # file format matches; fsync only slows the fixture
        link.execute("CREATE TABLE IF NOT EXISTS outputs (identity TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
        link.execute("DELETE FROM outputs")
        link.executemany("INSERT INTO outputs VALUES (?,?)", self.rows.items())
        link.commit()
        link.close()


class Base(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.base = Path(scratch.name).resolve()
        self.root = self.base / "Shot 010"

    def code(self, call, *args, **kwargs):
        with self.assertRaises(lo.LocalOutputError) as caught:
            call(*args, **kwargs)
        return caught.exception.code


class FolderTests(Base):
    def setUp(self):
        super().setUp()
        (self.root / "Composite").mkdir(parents=True)
        for name in ("Composite/shot_0001.png", "Composite/shot_0002.png", "shot_-0001.exr", "Beauty 0010.EXR"):
            (self.root / name).write_bytes(b"png-" + name.encode())
        (self.root / "Composite" / ".sulu-download-abc123").write_bytes(b"partial")  # retained temp copy
        (self.root / "Shot 010.mp4").write_bytes(b"video")
        (self.root / "notes.txt").write_bytes(b"text")

    def test_discovery_can_stop_before_reading_every_entry(self):
        self.assertEqual(self.code(lo.list_outputs, str(self.root), should_stop=lambda: True), "cancelled")

    def test_lists_whole_images_without_job_identity(self):
        listing = lo.list_outputs(str(self.root), organization_id=ORG, job_id=JOB)
        self.assertEqual(listing.mode, "folder")
        self.assertIsNone(listing.job)
        self.assertEqual([o.label for o in listing.outputs], ["Beauty 0010.EXR", "Composite/shot_0001.png", "Composite/shot_0002.png", "shot_-0001.exr"])
        self.assertTrue(all(o.sha256 is None and o.attempt is None and o.key == o.local_path for o in listing.outputs))

    def test_job_folder_matches_the_worker_and_cannot_escape(self):
        for name, directory in [("Shot 01", "Shot 01"), ("A:/B?C", "A_B_C"), ("  ", "job_job_1")]:
            self.assertEqual(lo.job_directory(str(self.base), name, JOB), str(self.base / directory))
        for name in [".", "..", " . . ", "A\nB"]:
            self.assertEqual(self.code(lo.job_directory, str(self.base), name, JOB), "unsafe_path")
        for folder in ["", "relative", "https://example.invalid"]:
            self.assertEqual(self.code(lo.job_directory, folder, "Shot", JOB), "no_folder")

    def test_no_empty_file_or_cancelled_open(self):
        (self.root / "empty.exr").touch()
        listing = lo.list_outputs(str(self.root))
        self.assertEqual(listing.total, 4)
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, listing.outputs[0],
                                   should_stop=lambda: True), "cancelled")

    def test_changed_directory_is_rejected_even_when_the_leaf_is_unchanged(self):
        listing = lo.list_outputs(str(self.root), search="0002")
        choice = listing.outputs[0]
        path = lo.verify_output(str(self.root), listing, choice)
        self.assertTrue(lo.still_unchanged(path, choice))
        (self.root / "Composite").rename(self.base / "elsewhere")
        (self.root / "Composite").symlink_to(self.base / "elsewhere", target_is_directory=True)
        self.assertFalse(lo.still_unchanged(path, choice))

    def test_search_limit_and_bound(self):
        listing = lo.list_outputs(str(self.root), search="  COMPOSITE  0002 ")
        self.assertEqual([o.label for o in listing.outputs], ["Composite/shot_0002.png"])
        listing = lo.list_outputs(str(self.root), limit=2)
        self.assertEqual((len(listing.outputs), listing.total, listing.truncated), (2, 4, True))
        self.assertEqual(len(lo.list_outputs(str(self.root), limit=10**9).outputs), 4)
        with mock.patch.object(lo, "MAX_ENTRIES", 5):
            self.assertEqual(self.code(lo.list_outputs, str(self.root)), "too_many")

    def test_symlinks_are_never_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "secret_0001.png").write_bytes(b"x")
        (self.root / "linked_0001.png").symlink_to(outside / "secret_0001.png")
        (self.root / "linked_dir").symlink_to(outside, target_is_directory=True)
        labels = [o.label for o in lo.list_outputs(str(self.root)).outputs]
        self.assertFalse([label for label in labels if "linked" in label or "secret" in label])
        link = self.base / "link-job"
        link.symlink_to(self.root, target_is_directory=True)
        self.assertEqual(self.code(lo.list_outputs, str(link)), "unsafe_path")

    def test_unsafe_or_missing_job_folder(self):
        self.assertEqual(self.code(lo.list_outputs, "relative/folder"), "unsafe_path")
        self.assertEqual(self.code(lo.list_outputs, "https://example.invalid/job"), "unsafe_path")
        self.assertEqual(self.code(lo.list_outputs, str(self.base / "missing")), "no_folder")
        self.assertEqual(self.code(lo.list_outputs, str(self.root / "notes.txt")), "no_folder")

    def test_verify_returns_path_and_reads_nothing_new(self):
        listing = lo.list_outputs(str(self.root), search="shot_0001")
        before = tree(self.root)
        path = lo.verify_output(str(self.root), listing, listing.outputs[0])
        self.assertEqual(path, str(self.root / "Composite" / "shot_0001.png"))
        self.assertTrue(lo.still_unchanged(path, listing.outputs[0]))
        self.assertEqual(tree(self.root), before)

    def test_verify_refuses_same_size_replacement_touch_delete_and_link(self):
        listing = lo.list_outputs(str(self.root), search="shot_0001")
        chosen = listing.outputs[0]
        target = self.root / chosen.local_path
        replacement = self.root / "Composite" / ".sulu-download-new"
        replacement.write_bytes(b"x" * chosen.size)  # same size, new inode
        os.replace(replacement, target)
        os.utime(target, ns=(chosen.stamp[3], chosen.stamp[3]))
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen), "changed")
        self.assertFalse(lo.still_unchanged(str(target), chosen))
        chosen = lo.list_outputs(str(self.root), search="shot_0001").outputs[0]
        os.utime(target, ns=(chosen.stamp[3] + 10**9, chosen.stamp[3] + 10**9))
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen), "changed")
        chosen = lo.list_outputs(str(self.root), search="shot_0001").outputs[0]
        target.unlink()
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen), "missing")
        target.symlink_to(self.root / "shot_-0001.exr")
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen), "unsafe_path")

    def test_folder_that_becomes_coordinator_is_refused(self):
        listing = lo.list_outputs(str(self.root))
        Coordinator(self.root)
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, listing.outputs[0]), "changed")
        self.assertEqual(self.code(lo.list_outputs, str(self.root)), "identity_required")


class CoordinatorTests(Base):
    def setUp(self):
        super().setUp()
        self.folder = Coordinator(self.root)

    def listing(self, **kwargs):
        return lo.list_outputs(str(self.root), organization_id=ORG, job_id=JOB, **kwargs)

    def test_encoding_matches_downloader(self):
        for (layout, generation, name), local in ENCODINGS:
            self.assertEqual(lo.coordinator_local_path(layout, generation, name), local)

    def test_lists_complete_receipts_by_logical_name(self):
        for (layout, generation, name), _local in ENCODINGS:
            self.folder.add(name, b"bytes of " + name.encode(), layout=layout, generation=generation)
        listing = self.listing()
        self.assertEqual((listing.mode, listing.job, listing.skipped), ("coordinator", (ORG, JOB), 0))
        self.assertEqual(sorted(o.label for o in listing.outputs), sorted(n for (_l, _g, n), _ in ENCODINGS if n != "frame.0001."))
        self.assertEqual({o.local_path for o in listing.outputs}, {local for (_l, _g, n), local in ENCODINGS if n != "frame.0001."})
        for output in listing.outputs:
            path = lo.verify_output(str(self.root), listing, output)
            self.assertEqual(Path(path).read_bytes(), b"bytes of " + output.logical_path.encode())

    def test_partial_untracked_and_temp_files_are_not_listed(self):
        self.folder.add("shot_0001.png", b"whole")
        self.folder.add("shot_0002.png", b"0123456789", written=b"01234", complete=False)  # truncated at final name
        (self.root / "attempt_1" / "g1" / "shot_0003.png").write_bytes(b"private copy, no receipt")
        (self.root / "attempt_1" / "g1" / ".sulu-download-x").write_bytes(b"temp")
        self.assertEqual([o.label for o in self.listing().outputs], ["shot_0001.png"])

    def test_repeated_attempts_stay_separate_explicit_choices(self):
        self.folder.add("shot_0001.png", b"first", layout="attempt_a")
        self.folder.add("shot_0001.png", b"second!", layout="attempt_b", generation="g2")
        self.folder.add("shot_0002.png", b"only")
        listing = self.listing()
        self.assertEqual([o.label for o in listing.outputs], ["shot_0001.png [attempt_a/g1]", "shot_0001.png [attempt_b/g2]", "shot_0002.png"])
        self.assertEqual(Path(lo.verify_output(str(self.root), listing, listing.outputs[1])).read_bytes(), b"second!")
        self.assertEqual([o.label for o in self.listing(search="attempt_b").outputs], ["shot_0001.png [attempt_b/g2]"])

    def test_missing_or_resized_local_files_are_skipped(self):
        self.folder.add("shot_0001.png", b"whole").unlink()
        self.folder.add("shot_0002.png", b"whole").write_bytes(b"shorter")
        listing = self.listing()
        self.assertEqual((listing.outputs, listing.skipped), ((), 2))

    def test_job_identity_is_exact(self):
        self.folder.add("shot_0001.png")
        self.assertEqual(self.code(lo.list_outputs, str(self.root)), "identity_required")
        self.assertEqual(self.code(lo.list_outputs, str(self.root), organization_id=ORG, job_id="job/../1"), "identity_required")
        self.assertEqual(self.code(lo.list_outputs, str(self.root), organization_id=ORG, job_id="job_2"), "other_job")
        self.assertEqual(self.code(lo.list_outputs, str(self.root), organization_id="org_2", job_id=JOB), "other_job")
        for state in ({"organization_id": ORG, "job_id": JOB}, {"organization_id": ORG, "job_id": JOB, "format": "v2"},
                      {"organization_id": ORG, "job_id": JOB, "format": "sulu-render-download/v1", "extra": 1}, [ORG, JOB]):
            self.folder.state(state)
            self.assertEqual(self.code(self.listing), "corrupt_receipts", state)
        (self.root / ".sulu-render-download.json").write_text("{not json", "utf-8")
        self.assertEqual(self.code(self.listing), "corrupt_receipts")
        (self.root / ".sulu-render-download.json").write_text("x" * 20000, "utf-8")
        self.assertEqual(self.code(self.listing), "too_large")
        (self.root / ".sulu-render-download.json").unlink()
        self.assertEqual(self.code(self.listing), "not_ready")

    def test_state_or_database_symlink_is_refused(self):
        real = self.base / "elsewhere.json"
        real.write_text(json.dumps({"organization_id": ORG, "job_id": JOB, "format": "sulu-render-download/v1"}), "utf-8")
        (self.root / ".sulu-render-download.json").unlink()
        (self.root / ".sulu-render-download.json").symlink_to(real)
        self.assertEqual(self.code(self.listing), "corrupt_receipts")

    def test_running_or_interrupted_downloader_is_not_ready(self):
        self.folder.add("shot_0001.png")
        for name in (".sulu-render-download.pending", ".sulu-render-download.sqlite-wal", ".sulu-render-download.sqlite-shm", ".sulu-render-download.sqlite-journal"):
            marker = self.root / name
            marker.write_bytes(b"")
            self.assertEqual(self.code(self.listing), "not_ready", name)
            marker.unlink()
        (self.root / ".sulu-render-download.sqlite").unlink()
        self.assertEqual(self.code(self.listing), "not_ready")

    def test_live_downloader_connection_is_not_ready(self):
        self.folder.add("shot_0001.png")
        link = sqlite3.connect(self.root / ".sulu-render-download.sqlite")
        self.addCleanup(link.close)
        link.execute("PRAGMA journal_mode=WAL")
        link.execute("SELECT 1 FROM outputs").fetchall()
        self.assertEqual(self.code(self.listing), "not_ready")

    def test_corrupt_database_fails_closed(self):
        database = self.root / ".sulu-render-download.sqlite"
        self.folder.add("shot_0001.png")
        good = database.read_bytes()
        for data in (b"", b"garbage" * 40, good[:2048], good[:100] + b"\xff" * (len(good) - 100)):
            database.write_bytes(data)
            self.assertEqual(self.code(self.listing), "corrupt_receipts", len(data))
        database.write_bytes(good)
        link = sqlite3.connect(database)
        link.execute("DROP TABLE IF EXISTS outputs")
        link.execute("CREATE TABLE other (x)")
        link.commit()
        link.close()
        self.assertEqual(self.code(self.listing), "corrupt_receipts")
        with mock.patch.object(lo, "MAX_DATABASE_BYTES", 100):
            self.assertEqual(self.code(self.listing), "too_large")

    def test_mismatched_receipts_fail_closed(self):
        name = "shot_0001.png"
        good_identity = hashlib.sha256(json.dumps(["attempt_1", name, "g1"]).encode()).hexdigest()
        bad = [
            {"local_path": "attempt_1/g1/../../escape.png"},
            {"local_path": "attempt_1/g1/Shot_0001.png"},          # not the downloader's encoding
            {"layout": "attempt_2"},                                 # identity no longer matches
            {"generation": "../g1"},
            {"relative_path": "/abs.png"},
            {"size": 3},                                             # complete with offset != size
            {"offset": -1},
            {"size": "11"},
            {"sha256": "ABC"},
            {"complete": "yes"},
        ]
        for override in bad:
            self.folder.rows.clear()
            self.folder.add(name, receipt=override)
            self.assertEqual(self.code(self.listing), "corrupt_receipts", override)
        self.folder.rows.clear()
        self.folder.add(name, identity="f" * 64)  # identity row no longer matches its receipt
        self.assertEqual(self.code(self.listing), "corrupt_receipts")
        for identity, receipt in ((good_identity, "{not json"), (good_identity, "[]"), ("short", "{}")):
            self.folder.rows.clear()
            self.folder.raw(identity, receipt)
            self.assertEqual(self.code(self.listing), "corrupt_receipts", receipt)
        self.folder.rows.clear()
        self.folder.add(name)
        with mock.patch.object(lo, "MAX_ENTRIES", 0):
            self.assertEqual(self.code(self.listing), "too_many")

    def test_verify_hashes_same_size_in_place_edit(self):
        target = self.folder.add("shot_0001.png", b"original bytes")
        listing = self.listing()
        chosen = listing.outputs[0]
        with open(target, "r+b") as stream:
            stream.write(b"ORIGINAL")  # same inode, same size
        os.utime(target, ns=(chosen.stamp[3], chosen.stamp[3]))
        self.assertEqual(lo.list_outputs(str(self.root), organization_id=ORG, job_id=JOB).outputs[0].stamp, chosen.stamp)
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen), "changed")

    def test_verification_drops_receipts_changed_while_hashing(self):
        self.folder.add("shot_0001.png", b"old")
        listing = self.listing()
        chosen = listing.outputs[0]
        digest = hashlib.sha256()
        original = hashlib.sha256

        def start_hash(*args):
            if args:
                return original(*args)
            (self.root / ".sulu-render-download.pending").touch()
            return digest

        with mock.patch.object(lo.hashlib, "sha256", side_effect=start_hash):
            self.assertEqual(self.code(lo.verify_output, self.root, listing, chosen), "changed")

    def test_verify_refuses_changed_receipt_link_and_cancel(self):
        target = self.folder.add("shot_0001.png", b"original bytes")
        listing = self.listing()
        chosen = listing.outputs[0]
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen, should_stop=lambda: True), "cancelled")
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen, max_bytes=3), "too_large")
        self.folder.add("shot_0001.png", b"original bytes", complete=False, receipt={"sha256": "0" * 64, "offset": 0})
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen), "changed")
        self.folder.add("shot_0001.png", b"original bytes")
        layout = self.root / "attempt_1"
        moved = self.base / "moved"
        layout.rename(moved)
        layout.symlink_to(moved, target_is_directory=True)
        self.assertEqual(self.code(lo.verify_output, str(self.root), listing, chosen), "unsafe_path")
        self.assertEqual((self.listing().outputs, self.listing().skipped), ((), 1))
        self.assertTrue(target.exists())

    def test_reads_leave_folder_untouched(self):
        self.folder.add("shot_0001.png", b"bytes")
        before = tree(self.root)
        listing = self.listing()
        lo.verify_output(str(self.root), listing, listing.outputs[0])
        self.assertEqual(tree(self.root), before)


class RealDownloaderTests(Base):
    """Folders written by the add-on's own ArtifactDownloader."""

    def download(self, outputs, fail=()):
        storage = {"endpoint_url": "https://storage.example", "bucket_name": "bucket", "region": "auto", "access_key_id": "synthetic", "secret_access_key": "synthetic"}
        bodies = {item["object_key"]: (data, '"' + item["etag"] + '"') for item, data in outputs}

        class Response:
            def __init__(self, address, headers, **_options):
                key = unquote(urlsplit(address).path.split("/bucket/", 1)[1])
                data, etag = bodies[key]
                start, end = (int(v) for v in headers["Range"].split("=")[1].split("-"))
                self.body = data[start:end + 1]
                self.status_code = 206
                self.headers = {"ETag": etag, "Content-Length": str(len(self.body)), "Content-Range": f"bytes {start}-{end}/{len(data)}"}
                if any(key.endswith(name) for name in fail):
                    self.body = self.body[:1]  # connection drops mid-frame

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def iter_content(self, _size):
                yield self.body

        client = SimpleNamespace(tool=lambda *_: self.fail("no API call expected"))
        downloader = ARTIFACT.ArtifactDownloader(client, ORG, JOB, self.root, wait=lambda *_: None, storage_loader=lambda: storage,
                                                 storage_session=SimpleNamespace(get=Response, close=lambda: None))
        try:
            for item, _data in outputs:
                try:
                    downloader.download(item)
                except ARTIFACT.CoordinatorError:
                    pass
        finally:
            downloader.close()

    @staticmethod
    def output(name, layout, generation="gen1"):
        return {"output_ref": "ref_" + layout, "relative_path": name, "layout": layout, "generation": generation,
                "object_key": f"{JOB}/output/_attempt_outputs/{layout}/{name}", "etag": "etag-" + layout, "size": 0, "downloadable": True}

    def test_real_receipts_attempts_and_interrupted_frame(self):
        frames = [(self.output("Render Pass/shot_0001.EXR", "attempt_a"), b"frame one, attempt a"),
                  (self.output("Render Pass/shot_0001.EXR", "attempt_b"), b"frame one, attempt b!"),
                  (self.output("shot_-0001.png", "attempt_a"), b"negative frame"),
                  (self.output("shot_0002.png", "attempt_a"), b"interrupted frame bytes")]
        for item, data in frames:
            item["size"] = len(data)
        self.download(frames, fail=("shot_0002.png",))
        self.assertTrue((self.root / "attempt_a" / "gen1" / "shot_0002.png").exists())
        self.assertFalse((self.root / ".sulu-render-download.sqlite-wal").exists())
        listing = lo.list_outputs(str(self.root), organization_id=ORG, job_id=JOB)
        self.assertEqual([o.label for o in listing.outputs],
                         ["Render Pass/shot_0001.EXR [attempt_a/gen1]", "Render Pass/shot_0001.EXR [attempt_b/gen1]", "shot_-0001.png"])
        for output, expected in zip(listing.outputs, (b"frame one, attempt a", b"frame one, attempt b!", b"negative frame")):
            self.assertEqual(Path(lo.verify_output(str(self.root), listing, output)).read_bytes(), expected)
        self.assertEqual(self.code(lo.list_outputs, str(self.root), organization_id=ORG, job_id="job_2"), "other_job")


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

package = types.ModuleType("sulu_blender_addon")
package.__path__ = [str(Path(__file__).parents[1])]
sys.modules.setdefault("sulu_blender_addon", package)
module = importlib.import_module("sulu_blender_addon.transfers.download.artifact_client")


class Response:
    def __init__(self, data=b"abcdefgh", status=206, headers=None):
        self.data, self.status_code = data, status
        self.headers = headers if headers is not None else {"ETag": '"generation"', "Content-Length": "8", "Content-Range": "bytes 0-7/8"}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, _):
        if isinstance(self.data, Exception):
            yield b"ab"
            raise self.data
        yield self.data


def artifact(**fields):
    return {"output_ref": "output", "logical_name": "frame0001.exr", "relative_path": "frame0001.exr", "layout": "attempt-1", "generation": "generation", "object_key": "job/output/_attempt_outputs/1/a/frame0001.exr", "etag": "generation", "size": 8, "downloadable": True, **fields}


def setup(tmp_path, *, get=lambda *_args, **_options: Response(), tool=None, wait=lambda _: None):
    calls = []

    def default_tool(name, body):
        calls.append((name, body))
        if tool:
            return tool(name, body)
        return {"transfers": [{"output_ref": "output", "generation": "generation", "transfer_ref": "transfer", "href": "https://evil.invalid/steal", "expires_at": 9999999999}]}

    client = SimpleNamespace(base="https://api.example", headers={"Authorization": "private-token"}, session=SimpleNamespace(get=lambda *_a, **_k: pytest.fail("API session cannot transfer output bytes")), tool=default_tool)
    storage = {"endpoint_url": "https://storage.example", "bucket_name": "job-bucket", "region": "auto", "access_key_id": "synthetic", "secret_access_key": "synthetic"}
    return module.ArtifactDownloader(client, "organization", "job", tmp_path, wait=wait, storage_loader=lambda: storage, storage_session=SimpleNamespace(get=get, close=lambda: None)), calls


def test_download_uses_direct_job_s3_and_durable_receipts_have_no_tokens(tmp_path):
    seen = []

    def get(address, **options):
        seen.append((address, options))
        return Response()

    downloader, calls = setup(tmp_path, get=get)
    target = downloader.download(artifact())
    assert target.read_bytes() == b"abcdefgh"
    assert seen[0][0].startswith("https://storage.example/job-bucket/job/output/_attempt_outputs/1/a/frame0001.exr?")
    assert "X-Amz-Signature=" in seen[0][0]
    assert seen[0][1]["allow_redirects"] is False
    assert seen[0][1]["headers"]["If-Match"] == '"generation"'
    assert "Authorization" not in seen[0][1]["headers"]
    assert "private-token" not in downloader.state_path.read_text()
    assert "https://" not in downloader.state_path.read_text()
    assert downloader.download(artifact()) == target
    assert len(calls) == 0


@pytest.mark.parametrize("outcome", ["complete", "mp4", "cancelled", "failed"])
def test_download_prompt_releases_finished_frames(tmp_path, monkeypatch, outcome):
    """Allow opening the finished frames while the worker is waiting for a key."""
    worker = importlib.import_module("sulu_blender_addon.transfers.download.download_worker")
    coordinator = importlib.import_module("sulu_blender_addon.transfers.submit.coordinator_client")
    local = importlib.import_module("sulu_blender_addon.transfers.download.local_outputs")
    folder = tmp_path / "Lighting"
    first = artifact(layout="attempt_1", relative_path="shot_0001.png")
    second = artifact(layout="attempt_1", relative_path="shot_0002.png",
                      object_key="job/output/_attempt_outputs/1/a/shot_0002.png", output_ref="next")
    events = []

    def listing():
        return local.list_outputs(str(folder), organization_id="organization", job_id="job")

    def get(url, **_options):
        if "shot_0002.png" in url:
            with pytest.raises(local.LocalOutputError, match="not_ready"):
                listing()
            events.append("busy")
            if outcome == "cancelled":
                raise worker._DownloadCancelled()
            if outcome == "failed":
                raise ValueError("fixture stopped")
        return Response()

    def encode(_dest_dir, *, files):
        assert [p.name for p in files] == ["shot_0001.png", "shot_0002.png"]
        with pytest.raises(local.LocalOutputError, match="not_ready"):
            listing()
        events.append("encode")
        return "lighting.mp4"

    def prompt(kind):
        # Make the assertions outside run_download, which catches exceptions from its logger.
        events.append(kind)
        visible = listing()
        events.extend(Path(local.verify_output(str(folder), visible, item)).name for item in visible.outputs)
        return "c"

    log = SimpleNamespace(
        logo_start=lambda **_: None, info=lambda *_: None, warning=lambda *_: None,
        logo_end=lambda **_: prompt("complete"), cancelled=lambda **_: prompt("cancelled"),
        fatal=lambda _: prompt("failed"),
    )
    modules = dict(
        pkg_name="sulu_blender_addon", validate_handoff_environment=lambda _: None,
        open_folder=None, fetch_job_storage=None, requests_retry_session=SimpleNamespace,
        DownloadLogger=lambda: log, TerminalKeyReader=lambda: SimpleNamespace(start=lambda: False, stop=lambda: None),
        run_preflight_checks=lambda **_: (True, []), job_page_url=lambda *_: "",
    )
    page = {"catalog_state": "terminal_snapshot", "snapshot": "snap", "outputs": [first, second]}
    client = SimpleNamespace(tool=lambda name, body: page)
    monkeypatch.setattr(coordinator, "RenderCoordinatorClient", lambda *_: client)
    monkeypatch.setattr(worker, "_bootstrap_addon_modules", lambda _: modules)
    monkeypatch.setattr(worker, "_fetch_storage_credentials", lambda: {
        "endpoint_url": "https://storage.example", "bucket_name": "bucket", "region": "auto",
        "access_key_id": "synthetic", "secret_access_key": "synthetic",
    })
    monkeypatch.setattr(module.requests, "Session", lambda: SimpleNamespace(get=get, close=lambda: events.append("close")))
    monkeypatch.setattr(worker, "_create_mp4", encode)
    worker.run_download({
        "job_id": "job", "job_name": "Lighting", "download_path": str(tmp_path), "render_coordinator": True,
        "pocketbase_url": "https://api.example", "user_token": "fixture", "addon_dir": str(tmp_path),
        "project": {"organization_id": "organization", "sqid": "p"}, "create_mp4_after_download": outcome == "mp4",
    }, clear_console=False, integrated=outcome == "mp4")

    if outcome in {"cancelled", "failed"}:
        assert events == ["busy", "close", outcome, "shot_0001.png"]
    else:
        assert events == ["busy", *(["encode"] if outcome == "mp4" else []),
                          "close", "complete", "shot_0001.png", "shot_0002.png"]

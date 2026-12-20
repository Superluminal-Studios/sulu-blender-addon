from hashlib import sha256
from importlib import import_module
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

publish = import_module(Path(__file__).resolve().parents[1].name + ".production_publish")


def test_development_override_is_an_exact_loopback_origin(monkeypatch):
    for port in (1, 18090, 65535):
        url = f"http://127.0.0.1:{port}"
        assert publish.loopback_api(url) == url
    for address in ("example.org:80", "localhost:18090", "127.0.0.1", "127.0.0.1:0",
                    "127.0.0.1:65536", "127.0.0.1:80/path", "127.0.0.1:80@remote",
                    "127.0.0.1.example.org:80"):
        assert publish.loopback_api("http://" + address) is None
    monkeypatch.setattr(publish, "BUILD_CHANNEL", "release")
    assert publish.loopback_api(url) is None


@pytest.fixture
def publish_config(monkeypatch, tmp_path):
    monkeypatch.setattr(publish, "_DEV_OVERRIDE", None)
    monkeypatch.setattr(publish, "_BLENDER_CONFIG", None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return tmp_path / "config" / "sulu-publish"


def test_repeat_publish_preserves_mounted_workspace(publish_config, tmp_path):
    scene = tmp_path / "scene.blend"
    scene.touch()
    project = publish.profile_for_environment("test").api_url + "/api/production/projects/shot"
    for state in ("committed", "noop"):
        responses = [
            SimpleNamespace(status_code=200, json=lambda: {"actor": {"id": "artist"}}),
            SimpleNamespace(status_code=204, headers={"X-Sulu-Save-Digest": "digest"}),
            SimpleNamespace(status_code=200, json=lambda s=state: {"state": s}),
        ]
        with patch.object(publish.requests.Session, "request", side_effect=responses) as request:
            publish.publish("shot", [(scene.name, scene, scene.stat())], ("test", None, "token", None))
        assert [call.args for call in request.call_args_list] == [
            ("GET", project + "/workspaces/status"),
            ("PUT", project + "/workspace/saves/scene.blend"),
            ("POST", project + "/workspace/publish"),
        ]


def _saved(scene):
    digest = "sha256:" + sha256(scene.read_bytes()).hexdigest()
    return SimpleNamespace(status_code=204, headers={"X-Sulu-Save-Digest": digest})


@pytest.mark.parametrize("state", ["queued", "checking", "unavailable"])
@pytest.mark.parametrize("edit", [None, "contents", "selection"])
def test_publish_recovers_only_the_same_saved_selection(monkeypatch, tmp_path, publish_config, state, edit):
    scene = tmp_path / "scene.blend"
    scene.write_bytes(b"first")
    auth = ("test", None, "private-token", None)
    workspace = {"actor": {"id": "artist"}, "secret": "mount-secret"}
    status = SimpleNamespace(status_code=200, json=lambda: workspace)
    unavailable = SimpleNamespace(status_code=503, headers={})
    pauses = []
    monkeypatch.setattr(publish.time, "sleep", pauses.append)

    busy = publish.requests.Response()
    busy.status_code = 503
    busy.headers["Retry-After"] = "1"
    responses = [
        SimpleNamespace(status_code=404),
        SimpleNamespace(status_code=201, json=lambda: workspace),
        _saved(scene), busy,
        publish.requests.Timeout("private-token"), unavailable, unavailable,
    ]
    with patch.object(publish.requests.Session, "request", side_effect=responses) as request:
        with pytest.raises(RuntimeError, match="Publish again"):
            publish.publish("shot", publish.selected_files(scene, [], "", ""), auth)
    marker = request.call_args.kwargs["json"]
    assert [call.kwargs["json"] for call in request.call_args_list[3:]] == [marker] * 4
    assert pauses == [1, 0.4, 0.8]
    assert not list(tmp_path.glob(".sulu-publish-*"))
    pending, = publish_config.iterdir()
    if os.name == "posix":
        assert publish_config.stat().st_mode & 0o777 == 0o700
        assert pending.stat().st_mode & 0o777 == 0o600
    record = pending.read_text()
    assert marker["change_id"] in record and marker["at"] in record
    assert "private-token" not in record and "mount-secret" not in record

    workspace.update(state=state, change_id=marker["change_id"])
    if edit == "contents":
        scene.write_bytes(b"later")
    files = publish.selected_files(scene, [], "other" if edit == "selection" else "", "")
    conflict = SimpleNamespace(status_code=409, json=lambda: {})
    responses = [status] + ([_saved(scene)] if edit else []) + [conflict, status]
    with patch.object(publish.requests.Session, "request", side_effect=responses) as request:
        with pytest.raises(RuntimeError, match="HTTP 409"):
            publish.publish("shot", files, auth)
    assert request.call_args.args == request.call_args_list[0].args
    rejected = request.call_args_list[-2].kwargs["json"]
    if edit:
        assert rejected["change_id"] != marker["change_id"]
    else:
        assert rejected == marker
    assert list(publish_config.iterdir()) == [pending] and pending.read_text() == record

    if edit == "contents":
        scene.write_bytes(b"first")
    responses = [
        status, unavailable, SimpleNamespace(status_code=202),
        SimpleNamespace(status_code=200, json=lambda: {"state": "committed"}),
    ]
    with patch.object(publish.requests.Session, "request", side_effect=responses) as request:
        publish.publish("shot", publish.selected_files(scene, [], "", ""), auth)
    assert [call.args[0] for call in request.call_args_list] == ["GET", "POST", "POST", "POST"]
    assert [call.kwargs["json"] for call in request.call_args_list[1:]] == [marker] * 3
    assert not list(publish_config.iterdir())


def test_restoring_superseded_bytes_publishes_again(monkeypatch, tmp_path, publish_config):
    scene = tmp_path / "scene.blend"
    workspace = {"actor": {"id": "artist"}}
    status = SimpleNamespace(status_code=200, json=lambda: workspace)
    committed = SimpleNamespace(status_code=200, json=lambda: {"state": "committed"})
    monkeypatch.setattr(publish.time, "sleep", lambda _: None)

    with patch.object(publish.requests.Session, "request") as request:
        def submit(data, results):
            scene.write_bytes(data)
            request.side_effect = [status, _saved(scene), *results]
            publish.publish("shot", publish.selected_files(scene, [], "", ""), ("test", None, "token", None))

        # The server committed A, but every response was lost.
        with pytest.raises(RuntimeError, match="Publish again"):
            submit(b"A", [publish.requests.Timeout()] * 4)
        original = request.call_args.kwargs["json"]
        pending, = publish_config.iterdir()
        workspace.update(state="committed", change_id=original["change_id"])
        submit(b"B", [committed])
        assert not pending.exists()
        workspace.update(change_id=request.call_args.kwargs["json"]["change_id"])
        submit(b"A", [committed])
        restored = request.call_args.kwargs["json"]
        assert request.call_args_list[-2].args[0] == "PUT"
        assert restored["selection"] == original["selection"]
        assert restored["change_id"] not in (original["change_id"], workspace["change_id"])
        assert not list(publish_config.iterdir())


def test_saves_stay_under_the_scene_and_production_roots(tmp_path):
    for path in ("../a", "a/../b", "/a", "//a", r"C:\a", r"a\..\b", "%2e%2e/a", ".sulu/store"):
        with pytest.raises(ValueError):
            publish.relative_path(path)
    scene = tmp_path / "shot" / "scene.blend"
    scene.parent.mkdir()
    scene.touch()
    outside = tmp_path / "secret.png"
    outside.touch()
    (scene.parent / "texture.png").symlink_to(outside)
    image = SimpleNamespace(source="FILE", packed_file=None, library=None, filepath="//texture.png")
    with pytest.raises(ValueError):
        publish.selected_files(scene, [image], "shot", "texture.png")

from importlib import import_module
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


def test_repeat_publish_preserves_mounted_workspace(monkeypatch, tmp_path):
    monkeypatch.setattr(publish, "_DEV_OVERRIDE", None)
    scene = tmp_path / "scene.blend"
    scene.touch()
    project = publish.profile_for_environment("test").api_url + "/api/production/projects/shot"
    for state in ("committed", "noop"):
        responses = [
            SimpleNamespace(status_code=200),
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

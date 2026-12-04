from __future__ import annotations

import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

module = importlib.import_module(f"{Path(__file__).parents[1].name}.transfers.submit.coordinator_client")


class Response:
    def __init__(self, data=None, status=200, headers=None):
        self.data, self.status_code, self.headers = data, status, headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, _):
        yield json.dumps(self.data).encode()


def client(tmp_path, session, confirm=lambda *_: True):
    return module.RenderCoordinatorClient("https://api.example", "private-token", session, tmp_path / "receipt.json", "stable-intent", confirm, sleep=lambda _: None)


def test_confirmation_and_lost_response_replay_keep_one_command(tmp_path, monkeypatch):
    identity = importlib.import_module(f"{Path(__file__).parents[1].name}.utils.machine_identity")
    monkeypatch.setattr(identity, "machine_fingerprint", lambda: "a" * 64)
    calls = []
    prepared = {"operation_id": "operation-a", "state": "confirmation_required", "confirmation_token": "private-confirmation", "impact": {"cost": 12}}
    result = {"operation_id": "operation-a", "state": "succeeded", "result": {"job_id": "job-a"}}
    replies = iter([prepared, requests.ConnectionError("private failure"), result])

    def post(path, **options):
        calls.append((path, options))
        response = next(replies)
        if isinstance(response, Exception):
            raise response
        return Response(response)

    session = SimpleNamespace(post=post)
    first = client(tmp_path, session)
    with pytest.raises(module.CoordinatorError, match="DEPENDENCY_UNAVAILABLE"):
        first.mutate("render_job_submit", {"organization_id": "org-a"})
    retained = (tmp_path / "receipt.json").read_text()
    assert "private" not in retained and "operation-a" in retained
    recovered = client(tmp_path, session)
    assert recovered.mutate("render_job_submit", {"organization_id": "org-a"}) == {"job_id": "job-a"}
    assert calls[0][1]["json"]["idempotency_key"] == calls[1][1]["json"]["idempotency_key"]
    assert calls[2][0].endswith("render_operation_get")
    assert all(options["headers"]["X-Sulu-Machine"] == "a" * 64 for _, options in calls[:2])
    assert "X-Sulu-Machine" not in calls[2][1]["headers"]
    assert all(call[1]["allow_redirects"] is False for call in calls)

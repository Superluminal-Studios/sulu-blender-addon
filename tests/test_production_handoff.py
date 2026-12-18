from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest import mock


ADDON_DIR = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "sulu_production_handoff_tests"
if PACKAGE_NAME not in sys.modules:
    pkg = types.ModuleType(PACKAGE_NAME)
    pkg.__path__ = [str(ADDON_DIR)]
    pkg.__file__ = str(ADDON_DIR / "__init__.py")
    sys.modules[PACKAGE_NAME] = pkg

env_mod = importlib.import_module(f"{PACKAGE_NAME}.environment")
handoff_mod = importlib.import_module(f"{PACKAGE_NAME}.production_handoff")
local_outputs_mod = importlib.import_module(f"{PACKAGE_NAME}.transfers.download.local_outputs")
artifact_client_mod = importlib.import_module(f"{PACKAGE_NAME}.transfers.download.artifact_client")


class _FakeResponse:
    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> object:
        return self._payload


class _FakeScene:
    def __init__(self, frame_current: int = 1) -> None:
        self.frame_current = frame_current
        self.frame_set_calls: list[int] = []

    def frame_set(self, frame: int) -> None:
        self.frame_current = frame
        self.frame_set_calls.append(frame)


def _make_jwt(claims: dict[str, object]) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode("ascii").rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{header}.{body}.signature"


def _write_coordinator_download(
    job_dir: Path,
    *,
    organization_id: str,
    job_id: str,
    entries: list[dict[str, object]],
    pending: bool = False,
) -> None:
    job_dir.mkdir(parents=True, exist_ok=True)
    state_path = job_dir / ".sulu-render-download.json"
    state_path.write_text(
        json.dumps(
            {
                "format": local_outputs_mod.STATE_FORMAT,
                "organization_id": organization_id,
                "job_id": job_id,
            }
        ),
        encoding="utf-8",
    )
    db_path = job_dir / ".sulu-render-download.sqlite"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE outputs (identity TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
        for entry in entries:
            layout = str(entry["layout"])
            relative_path = str(entry["relative_path"])
            generation = str(entry["generation"])
            local_rel = local_outputs_mod.coordinator_local_path(layout, generation, relative_path)
            content = bytes(entry["content"])
            file_path = job_dir / local_rel
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(content)
            complete = bool(entry.get("complete", True))
            size = int(entry.get("size", len(content)))
            offset = int(entry.get("offset", len(content) if complete else max(0, len(content) // 2)))
            digest = hashlib.sha256(content).hexdigest()
            identity = hashlib.sha256(
                json.dumps([layout, relative_path, generation], ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            receipt = {
                "layout": layout,
                "relative_path": relative_path,
                "generation": generation,
                "local_path": local_rel,
                "size": size,
                "offset": offset,
                "sha256": digest,
                "complete": complete,
            }
            conn.execute(
                "INSERT INTO outputs (identity, receipt) VALUES (?, ?)",
                (identity, json.dumps(receipt)),
            )
        conn.commit()
    finally:
        conn.close()
    if pending:
        (job_dir / ".sulu-render-download.pending").write_text("active", encoding="utf-8")


class ProductionHandoffTests(unittest.TestCase):
    def setUp(self) -> None:
        handoff_mod.clear_handoff_runtime_state()
        self.session = handoff_mod.SessionContext(
            environment="production",
            account_id="usr_artist_7",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            organization_id="org_studio",
            projects=(
                {"id": "proj_alpha", "sqid": "sq_alpha", "name": "Alpha Film", "organization_id": "org_studio"},
                {"id": "proj_beta", "sqid": "sq_beta", "name": "Beta Short", "organization_id": "org_studio"},
            ),
        )

    def tearDown(self) -> None:
        handoff_mod.clear_handoff_runtime_state()

    def test_valid_round_trip_with_server_resolution_and_return_to_exact_frame(self) -> None:
        ref = handoff_mod.ProductionHandoffRef(
            schema=handoff_mod.HANDOFF_SCHEMA,
            environment="production",
            origin="https://superlumin.al",
            account_id="usr_artist_7",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            job_id="job_42",
            task_id="ta_lighting_9",
            element_id="el_shot_010",
            revision_id="rev_004",
            frame=42,
        )
        token = handoff_mod.encode_handoff_reference(ref)
        parsed = handoff_mod.parse_handoff_reference(token)
        self.assertEqual(parsed, ref)

        seen_requests: list[tuple[str, str, dict]] = []

        def fake_request(method: str, url: str, params: dict | None = None, **_kwargs):
            seen_requests.append((method, url, dict(params or {})))
            if url == "https://api.superlumin.al/api/jobs/org_studio/job_42":
                return _FakeResponse(
                    200,
                    {
                        "id": "job_42",
                        "name": "Shot 010 Lighting",
                        "status": "finished",
                        "organization_id": "org_studio",
                        "project_id": "proj_alpha",
                        "project_sqid": "sq_alpha",
                        "frame_start": 41,
                        "frame_end": 43,
                        "finished_tasks": 3,
                        "production_task": {
                            "project_id": "proj_alpha",
                            "element_id": "el_shot_010",
                            "task_id": "ta_lighting_9",
                            "revision_id": "rev_004",
                        },
                    },
                )
            if url == "https://api.superlumin.al/api/production/projects/proj_alpha/tasks/ta_lighting_9/revisions/rev_004":
                return _FakeResponse(
                    200,
                    {
                        "id": "rev_004",
                        "project_id": "proj_alpha",
                        "task_id": "ta_lighting_9",
                        "element_id": "el_shot_010",
                        "revision_number": 4,
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        resolved = handoff_mod.resolve_handoff_server_side(parsed, self.session, request_fn=fake_request)
        self.assertEqual(len(seen_requests), 2)
        self.assertEqual(resolved.job_id, "job_42")
        self.assertEqual(resolved.job_name, "Shot 010 Lighting")
        self.assertEqual(resolved.task_id, "ta_lighting_9")
        self.assertEqual(resolved.element_id, "el_shot_010")
        self.assertEqual(resolved.revision_id, "rev_004")
        self.assertEqual(resolved.revision_number, 4)
        self.assertEqual(resolved.target_frame, 42)
        self.assertEqual(resolved.expected_frames, (41, 42, 43))
        self.assertEqual(resolved.job_url, "https://superlumin.al/p/sq_alpha/farm/jobs/job_42")

        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            job_dir.mkdir()
            (job_dir / "frame_0041.png").write_bytes(b"\x89PNG\r\n\x1a\nframe41")
            (job_dir / "frame_0042.png").write_bytes(b"\x89PNG\r\n\x1a\nframe42")
            (job_dir / "frame_0043.png").write_bytes(b"\x89PNG\r\n\x1a\nframe43")

            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "ready")
            self.assertEqual(local_res.target_frame, 42)
            self.assertEqual(local_res.available_frames, (41, 42, 43))
            self.assertEqual(Path(local_res.resolved_path or "").name, "frame_0042.png")

            scene = _FakeScene(frame_current=1)
            ok, restored_frame, _msg = handoff_mod.return_to_frame_in_scene(scene, local_res)
            self.assertTrue(ok)
            self.assertEqual(restored_frame, 42)
            self.assertEqual(scene.frame_current, 42)
            self.assertEqual(scene.frame_set_calls, [42])

    def test_wrong_account_blocks_before_network_request(self) -> None:
        raw = json.dumps(
            {
                "schema": handoff_mod.HANDOFF_SCHEMA,
                "environment": "production",
                "origin": "https://superlumin.al",
                "accountId": "usr_different_person",
                "projectId": "proj_alpha",
                "jobId": "job_42",
                "frame": 42,
            }
        )
        parsed = handoff_mod.parse_handoff_reference(raw)
        called = False

        def fail_if_called(*_args, **_kwargs):
            nonlocal called
            called = True
            raise AssertionError("Must not call network on account mismatch")

        with self.assertRaises(handoff_mod.HandoffError) as ctx:
            handoff_mod.resolve_handoff_server_side(parsed, self.session, request_fn=fail_if_called)
        self.assertEqual(ctx.exception.code, "account_mismatch")
        self.assertFalse(called)
        self.assertIn("usr_different_person", ctx.exception.message)

    def test_wrong_project_rejected_both_locally_and_server_side(self) -> None:
        # 1. Local active project mismatch
        raw_other_project = json.dumps(
            {
                "schema": handoff_mod.HANDOFF_SCHEMA,
                "environment": "production",
                "origin": "https://superlumin.al",
                "accountId": "usr_artist_7",
                "projectId": "proj_beta",
                "jobId": "job_77",
            }
        )
        parsed_other = handoff_mod.parse_handoff_reference(raw_other_project)
        with self.assertRaises(handoff_mod.HandoffError) as local_ctx:
            handoff_mod.resolve_handoff_server_side(
                parsed_other,
                self.session,
                request_fn=lambda *_a, **_k: self.fail("Should reject locally before network"),
            )
        self.assertEqual(local_ctx.exception.code, "project_mismatch")
        self.assertTrue(local_ctx.exception.details.get("project_available_in_session"))
        self.assertIn("Beta Short", local_ctx.exception.message)

        # 2. Server-side ownership mismatch (job actually belongs to another project)
        raw_claimed_alpha = json.dumps(
            {
                "schema": handoff_mod.HANDOFF_SCHEMA,
                "environment": "production",
                "origin": "https://superlumin.al",
                "accountId": "usr_artist_7",
                "projectId": "proj_alpha",
                "jobId": "job_sneaky",
            }
        )
        parsed_alpha = handoff_mod.parse_handoff_reference(raw_claimed_alpha)

        def server_reports_other_project(_method, _url, **_kwargs):
            return _FakeResponse(
                200,
                {
                    "id": "job_sneaky",
                    "name": "Sneaky Job",
                    "status": "finished",
                    "organization_id": "org_studio",
                    "project_id": "proj_secret",
                },
            )

        with self.assertRaises(handoff_mod.HandoffError) as server_ctx:
            handoff_mod.resolve_handoff_server_side(
                parsed_alpha,
                self.session,
                request_fn=server_reports_other_project,
            )
        self.assertEqual(server_ctx.exception.code, "project_mismatch")
        self.assertIn("proj_secret", server_ctx.exception.message)

    def test_mismatched_environment_and_existing_url_safety_checks(self) -> None:
        # 1. Test handoff applied to Production session
        test_ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "test",
                    "origin": "https://lab.superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_alpha",
                    "jobId": "job_42",
                }
            )
        )
        with self.assertRaises(handoff_mod.HandoffError) as ctx:
            handoff_mod.resolve_handoff_server_side(
                test_ref,
                self.session,
                request_fn=lambda *_a, **_k: self.fail("Should reject environment mismatch before network"),
            )
        self.assertEqual(ctx.exception.code, "environment_mismatch")
        self.assertIn("Test", ctx.exception.message)
        self.assertIn("Production", ctx.exception.message)

        # 2. Mixed environment key + origin rejected at parse time
        with self.assertRaises(handoff_mod.HandoffError) as mixed_ctx:
            handoff_mod.parse_handoff_reference(
                json.dumps(
                    {
                        "schema": handoff_mod.HANDOFF_SCHEMA,
                        "environment": "production",
                        "origin": "https://lab.superlumin.al",
                        "accountId": "usr_artist_7",
                        "projectId": "proj_alpha",
                        "jobId": "job_42",
                    }
                )
            )
        self.assertEqual(mixed_ctx.exception.code, "environment_mismatch")

        # 3. Existing environment.py URL safety checks remain strict
        self.assertEqual(
            env_mod.job_page_url("production", "sq_alpha", "job_42"),
            "https://superlumin.al/p/sq_alpha/farm/jobs/job_42",
        )
        self.assertEqual(
            env_mod.job_page_url("test", "sq_alpha", "job_42"),
            "https://lab.superlumin.al/p/sq_alpha/farm/jobs/job_42",
        )
        self.assertTrue(env_mod.url_uses_origin("https://superlumin.al/p/a", "https://superlumin.al"))
        self.assertFalse(env_mod.url_uses_origin("http://superlumin.al/p/a", "https://superlumin.al"))
        self.assertFalse(env_mod.url_uses_origin("https://evil.example/p/a", "https://superlumin.al"))
        self.assertFalse(env_mod.url_uses_origin("https://user:pass@superlumin.al/p/a", "https://superlumin.al"))
        with self.assertRaises(ValueError):
            env_mod.validate_api_url("production", "https://lab-api.superlumin.al/api/jobs")
        with self.assertRaises(ValueError):
            env_mod.environment_for_web_origin("https://evil.example")
        with self.assertRaises(ValueError):
            env_mod.validate_handoff_environment(
                {
                    "environment": "production",
                    "pocketbase_url": "https://lab-api.superlumin.al",
                    "project": {"organization_id": "org_1", "sqid": "sq_1"},
                    "job_id": "job_1",
                }
            )

    def test_interrupted_download_detected_and_partial_files_preserved_untouched(self) -> None:
        resolved = handoff_mod.ResolvedProductionHandoff(
            ref=handoff_mod.ProductionHandoffRef(
                schema=handoff_mod.HANDOFF_SCHEMA,
                environment="test",
                origin="https://lab.superlumin.al",
                account_id="usr_artist_7",
                project_id="proj_alpha",
                job_id="job_42",
                frame=42,
            ),
            environment="test",
            account_id="usr_artist_7",
            organization_id="org_studio",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            job_id="job_42",
            job_name="Shot 010 Lighting",
            job_status="finished",
            job_url="https://lab.superlumin.al/p/sq_alpha/farm/jobs/job_42",
            target_frame=42,
        )

        # Case A: Legacy interrupted temp file (.sulu-download-*)
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            job_dir.mkdir()
            partial_file = job_dir / ".sulu-download-frame_0042.png.part"
            partial_bytes = b"partial-frame-bytes-must-not-be-deleted"
            partial_file.write_bytes(partial_bytes)

            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "interrupted_download")
            self.assertTrue(local_res.resumable)
            self.assertIn(".sulu-download-frame_0042.png.part", local_res.partial_files)
            # Verify partial file is untouched on disk
            self.assertTrue(partial_file.exists())
            self.assertEqual(partial_file.read_bytes(), partial_bytes)

            # Returning to frame refuses to mutate scene while download is interrupted
            scene = _FakeScene(frame_current=1)
            ok, restored_frame, _msg = handoff_mod.return_to_frame_in_scene(scene, local_res)
            self.assertFalse(ok)
            self.assertIsNone(restored_frame)
            self.assertEqual(scene.frame_current, 1)

        # Case B: Coordinator receipt database with incomplete transfer
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            _write_coordinator_download(
                job_dir,
                organization_id="org_studio",
                job_id="job_42",
                entries=[
                    {
                        "layout": "main",
                        "relative_path": "frame_0042.png",
                        "generation": "gen_1",
                        "content": b"half-downloaded",
                        "size": 1024,
                        "offset": 15,
                        "complete": False,
                    }
                ],
                pending=False,
            )
            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "interrupted_download")
            self.assertTrue(local_res.resumable)
            self.assertIn("frame_0042.png", local_res.partial_files)

    def test_coordinator_verified_ready_frame_and_wrong_job_isolation(self) -> None:
        resolved = handoff_mod.ResolvedProductionHandoff(
            ref=handoff_mod.ProductionHandoffRef(
                schema=handoff_mod.HANDOFF_SCHEMA,
                environment="test",
                origin="https://lab.superlumin.al",
                account_id="usr_artist_7",
                project_id="proj_alpha",
                job_id="job_42",
                frame=42,
            ),
            environment="test",
            account_id="usr_artist_7",
            organization_id="org_studio",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            job_id="job_42",
            job_name="Shot 010 Lighting",
            job_status="finished",
            job_url="https://lab.superlumin.al/p/sq_alpha/farm/jobs/job_42",
            target_frame=42,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            _write_coordinator_download(
                job_dir,
                organization_id="org_studio",
                job_id="job_42",
                entries=[
                    {
                        "layout": "main",
                        "relative_path": "shot-0042.png",
                        "generation": "gen_1",
                        "content": b"\x89PNG\r\n\x1a\nverified42",
                        "complete": True,
                    }
                ],
            )
            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "ready")
            self.assertEqual(local_res.target_frame, 42)
            self.assertIsNotNone(local_res.verified_output)
            self.assertTrue(Path(local_res.resolved_path or "").is_file())

        # Wrong job receipt in same folder name is rejected cleanly
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            _write_coordinator_download(
                job_dir,
                organization_id="org_studio",
                job_id="job_other_999",
                entries=[],
            )
            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "wrong_job")
            self.assertFalse(local_res.resumable)

    def test_missing_output_folder_and_missing_specific_frame(self) -> None:
        resolved = handoff_mod.ResolvedProductionHandoff(
            ref=handoff_mod.ProductionHandoffRef(
                schema=handoff_mod.HANDOFF_SCHEMA,
                environment="production",
                origin="https://superlumin.al",
                account_id="usr_artist_7",
                project_id="proj_alpha",
                job_id="job_42",
                frame=42,
            ),
            environment="production",
            account_id="usr_artist_7",
            organization_id="org_studio",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            job_id="job_42",
            job_name="Shot 010 Lighting",
            job_status="finished",
            job_url="https://superlumin.al/p/sq_alpha/farm/jobs/job_42",
            target_frame=42,
            server_has_outputs=True,
        )

        # Case A: Folder missing
        with tempfile.TemporaryDirectory() as tmpdir:
            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "missing_output")
            self.assertTrue(local_res.resumable)
            self.assertIsNone(local_res.resolved_path)

        # Case B: Other frames exist, target review frame 42 is missing (never silently pick frame 10!)
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            job_dir.mkdir()
            (job_dir / "frame_0010.png").write_bytes(b"frame10")
            (job_dir / "frame_0011.png").write_bytes(b"frame11")
            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "missing_output")
            self.assertEqual(local_res.target_frame, 42)
            self.assertEqual(local_res.available_frames, (10, 11))
            self.assertIsNone(local_res.resolved_path)
            self.assertIn("Frame 42", local_res.message)

    def test_manual_job_id_fallback_secret_rejection_and_auth_scope_invalidation(self) -> None:
        manual = handoff_mod.parse_handoff_reference(
            "proj_alpha:job_42#frame=18",
            active_environment="production",
            active_account_id="usr_artist_7",
            active_project_id="proj_alpha",
            active_project_sqid="sq_alpha",
        )
        self.assertTrue(manual.is_manual_fallback)
        self.assertEqual(manual.project_id, "proj_alpha")
        self.assertEqual(manual.job_id, "job_42")
        self.assertEqual(manual.frame, 18)

        plain_job = handoff_mod.parse_handoff_reference(
            "job_42",
            active_environment="production",
            active_account_id="usr_artist_7",
            active_project_id="proj_alpha",
            active_project_sqid="sq_alpha",
        )
        self.assertEqual(plain_job.project_id, "proj_alpha")
        self.assertEqual(plain_job.job_id, "job_42")

        # Secret leakage in payload must be rejected
        with self.assertRaises(handoff_mod.HandoffError) as secret_ctx:
            handoff_mod.parse_handoff_reference(
                json.dumps(
                    {
                        "schema": handoff_mod.HANDOFF_SCHEMA,
                        "environment": "production",
                        "origin": "https://superlumin.al",
                        "accountId": "usr_artist_7",
                        "projectId": "proj_alpha",
                        "jobId": "job_42",
                        "user_token": "leaked-jwt",
                    }
                )
            )
        self.assertEqual(secret_ctx.exception.code, "invalid_handoff")

        # JWT account ID extraction works cleanly without exposing token
        self.assertEqual(handoff_mod.extract_account_id_from_jwt(_make_jwt({"id": "usr_42"})), "usr_42")
        self.assertEqual(handoff_mod.extract_account_id_from_jwt("not-a-jwt"), "")

        # Symlinked output folder rejected as unsafe_path
        with tempfile.TemporaryDirectory() as tmpdir:
            real_dir = Path(tmpdir) / "real_target"
            real_dir.mkdir()
            link_dir = Path(tmpdir) / "Shot 010 Lighting"
            os.symlink(real_dir, link_dir)
            resolved = handoff_mod.ResolvedProductionHandoff(
                ref=manual,
                environment="production",
                account_id="usr_artist_7",
                organization_id="org_studio",
                project_id="proj_alpha",
                project_sqid="sq_alpha",
                job_id="job_42",
                job_name="Shot 010 Lighting",
                job_status="finished",
                job_url="https://superlumin.al/p/sq_alpha/farm/jobs/job_42",
            )
            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "unsafe_path")

        # Runtime snapshot clears when auth scope rotates and never stores raw bearer tokens
        raw_token_a = _make_jwt({"id": "usr_artist_7", "nonce": "secret_raw_token_a"})
        raw_token_b = _make_jwt({"id": "usr_artist_7", "nonce": "secret_raw_token_b"})
        self.assertFalse(hasattr(self.session, "user_token"))
        scope_a = handoff_mod.handoff_auth_scope("production", 1, account_id="usr_artist_7", token=raw_token_a)
        scope_rotated = handoff_mod.handoff_auth_scope("production", 1, account_id="usr_artist_7", token=raw_token_b)
        scope_b = handoff_mod.handoff_auth_scope("test", 2, account_id="usr_artist_7", token=raw_token_b)
        self.assertNotIn(raw_token_a, repr(scope_a))
        snap = handoff_mod.set_handoff_runtime_error(scope_a, "project_mismatch", "Wrong project")
        self.assertNotIn(raw_token_a, repr(snap))
        self.assertIsNotNone(handoff_mod.get_handoff_runtime_snapshot(scope_a))
        self.assertIsNone(handoff_mod.get_handoff_runtime_snapshot(scope_rotated))
        handoff_mod.set_handoff_runtime_error(scope_a, "project_mismatch", "Wrong project")
        self.assertIsNone(handoff_mod.get_handoff_runtime_snapshot(scope_b))

    def test_coordinator_paginated_job_resolution(self) -> None:
        test_session = handoff_mod.SessionContext(
            environment="test",
            account_id="usr_artist_7",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            organization_id="org_studio",
        )
        ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "test",
                    "origin": "https://lab.superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_alpha",
                    "jobId": "job_page_2",
                    "frame": 5,
                }
            )
        )

        def fake_paged_request(_method, url, params=None, **_kwargs):
            self.assertEqual(url, "https://lab-api.superlumin.al/api/render/v1/browser/jobs/org_studio")
            self.assertNotIn("job_id", params or {})
            self.assertTrue(set((params or {}).keys()).issubset({"project_id", "limit", "cursor"}))
            if not (params or {}).get("cursor"):
                return _FakeResponse(
                    200,
                    {
                        "body": {"job_page_1": {"id": "job_page_1", "project_id": "proj_alpha"}},
                        "next_cursor": "cursor_2",
                    },
                )
            return _FakeResponse(
                200,
                {
                    "body": {
                        "job_page_2": {
                            "id": "job_page_2",
                            "name": "Page 2 Shot",
                            "status": "finished",
                            "project_id": "proj_alpha",
                            "organization_id": "org_studio",
                        }
                    },
                    "next_cursor": None,
                },
            )

        resolved = handoff_mod.resolve_handoff_server_side(ref, test_session, request_fn=fake_paged_request)
        self.assertEqual(resolved.job_id, "job_page_2")
        self.assertEqual(resolved.job_name, "Page 2 Shot")
        self.assertEqual(resolved.job_url, "https://lab.superlumin.al/p/sq_alpha/farm/jobs/job_page_2")

    def test_server_unauthorized_and_missing_job_errors(self) -> None:
        ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "production",
                    "origin": "https://superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_alpha",
                    "jobId": "job_403",
                }
            )
        )
        with self.assertRaises(handoff_mod.HandoffError) as unauth_ctx:
            handoff_mod.resolve_handoff_server_side(
                ref,
                self.session,
                request_fn=lambda *_a, **_k: _FakeResponse(403, {"message": "Forbidden"}),
            )
        self.assertEqual(unauth_ctx.exception.code, "unauthorized")

        with self.assertRaises(handoff_mod.HandoffError) as not_found_ctx:
            handoff_mod.resolve_handoff_server_side(
                ref,
                self.session,
                request_fn=lambda *_a, **_k: _FakeResponse(404, {"message": "Not found"}),
            )
        self.assertEqual(not_found_ctx.exception.code, "job_not_found")

    def test_strict_project_matching_rejects_mismatched_id_with_matching_sqid(self) -> None:
        # Mismatched projectId + matching projectSqid must be rejected before any network call
        mismatched_id_ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "production",
                    "origin": "https://superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_beta",
                    "projectSqid": "sq_alpha",
                    "jobId": "job_42",
                }
            )
        )
        with self.assertRaises(handoff_mod.HandoffError) as ctx:
            handoff_mod.resolve_handoff_server_side(
                mismatched_id_ref,
                self.session,
                request_fn=lambda *_a, **_k: self.fail("Must reject mismatched projectId before network"),
            )
        self.assertEqual(ctx.exception.code, "project_mismatch")
        self.assertFalse(ctx.exception.details.get("project_available_in_session"))

        # Matching projectId + mismatched projectSqid must also be rejected
        mismatched_sqid_ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "production",
                    "origin": "https://superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_alpha",
                    "projectSqid": "sq_beta",
                    "jobId": "job_42",
                }
            )
        )
        with self.assertRaises(handoff_mod.HandoffError) as sqid_ctx:
            handoff_mod.resolve_handoff_server_side(
                mismatched_sqid_ref,
                self.session,
                request_fn=lambda *_a, **_k: self.fail("Must reject mismatched projectSqid before network"),
            )
        self.assertEqual(sqid_ctx.exception.code, "project_mismatch")

        # Server response with mismatched project_id + matching project_sqid must be rejected
        valid_ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "production",
                    "origin": "https://superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_alpha",
                    "projectSqid": "sq_alpha",
                    "jobId": "job_42",
                }
            )
        )
        with self.assertRaises(handoff_mod.HandoffError) as srv_ctx:
            handoff_mod.resolve_handoff_server_side(
                valid_ref,
                self.session,
                request_fn=lambda *_a, **_k: _FakeResponse(
                    200,
                    {
                        "id": "job_42",
                        "name": "Sneaky Sqid",
                        "status": "finished",
                        "organization_id": "org_studio",
                        "project_id": "proj_other",
                        "project_sqid": "sq_alpha",
                    },
                ),
            )
        self.assertEqual(srv_ctx.exception.code, "project_mismatch")

    def test_receipt_symlinks_non_regular_and_oversized_files_rejected_before_open(self) -> None:
        resolved = handoff_mod.ResolvedProductionHandoff(
            ref=handoff_mod.ProductionHandoffRef(
                schema=handoff_mod.HANDOFF_SCHEMA,
                environment="test",
                origin="https://lab.superlumin.al",
                account_id="usr_artist_7",
                project_id="proj_alpha",
                job_id="job_42",
                frame=42,
            ),
            environment="test",
            account_id="usr_artist_7",
            organization_id="org_studio",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            job_id="job_42",
            job_name="Shot 010 Lighting",
            job_status="finished",
            job_url="https://lab.superlumin.al/p/sq_alpha/farm/jobs/job_42",
            target_frame=42,
        )

        # 1. Symlinked .sulu-render-download.json is rejected without opening/following
        with tempfile.TemporaryDirectory() as tmpdir:
            outside = Path(tmpdir) / "outside_state.json"
            outside.write_text(
                json.dumps(
                    {
                        "format": local_outputs_mod.STATE_FORMAT,
                        "organization_id": "org_studio",
                        "job_id": "job_42",
                    }
                ),
                encoding="utf-8",
            )
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            job_dir.mkdir()
            os.symlink(outside, job_dir / ".sulu-render-download.json")

            with mock.patch("os.open", wraps=os.open) as open_spy:
                res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
                self.assertEqual(res.status, "unsafe_path")
                self.assertFalse(res.resumable)
                open_spy.assert_not_called()

        # 2. Symlinked .sulu-render-download.sqlite and sidecar files rejected without opening
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            _write_coordinator_download(
                job_dir,
                organization_id="org_studio",
                job_id="job_42",
                entries=[],
            )
            outside_db = Path(tmpdir) / "outside.sqlite"
            (job_dir / ".sulu-render-download.sqlite").replace(outside_db)
            os.symlink(outside_db, job_dir / ".sulu-render-download.sqlite")

            with mock.patch("os.open", wraps=os.open) as open_spy:
                res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
                self.assertEqual(res.status, "unsafe_path")
                self.assertFalse(res.resumable)
                open_spy.assert_not_called()

        # 3. Symlinked sidecar (.pending) and directory at receipt path rejected
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            job_dir.mkdir()
            outside_flag = Path(tmpdir) / "flag"
            outside_flag.write_text("x", encoding="utf-8")
            os.symlink(outside_flag, job_dir / ".sulu-render-download.pending")
            res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(res.status, "unsafe_path")
            self.assertFalse(res.resumable)

        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            job_dir.mkdir()
            (job_dir / ".sulu-render-download.json").mkdir()
            res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(res.status, "unsafe_path")
            self.assertFalse(res.resumable)

        # 4. Oversized .sulu-render-download.json rejected before opening
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            job_dir.mkdir()
            big_state = job_dir / ".sulu-render-download.json"
            big_state.write_bytes(b"{" + b" " * (local_outputs_mod.MAX_STATE_BYTES + 16) + b"}")

            with mock.patch("os.open", wraps=os.open) as open_spy:
                res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
                self.assertEqual(res.status, "unsafe_path")
                self.assertFalse(res.resumable)
                open_spy.assert_not_called()

        # 5. Oversized .sulu-render-download.sqlite (sparse file > MAX_DATABASE_BYTES) rejected before opening
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            _write_coordinator_download(
                job_dir,
                organization_id="org_studio",
                job_id="job_42",
                entries=[],
            )
            big_db = job_dir / ".sulu-render-download.sqlite"
            with open(big_db, "wb") as handle:
                handle.truncate(local_outputs_mod.MAX_DATABASE_BYTES + 1)

            real_open = os.open
            opened_paths: list[str] = []

            def tracking_open(path, *args, **kwargs):
                opened_paths.append(os.fspath(path))
                return real_open(path, *args, **kwargs)

            with mock.patch("os.open", side_effect=tracking_open):
                res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(res.status, "unsafe_path")
            self.assertFalse(res.resumable)
            self.assertNotIn(str(big_db), opened_paths)

    def test_real_artifact_downloader_receipt_schema_ready_and_interrupted(self) -> None:
        resolved = handoff_mod.ResolvedProductionHandoff(
            ref=handoff_mod.ProductionHandoffRef(
                schema=handoff_mod.HANDOFF_SCHEMA,
                environment="test",
                origin="https://lab.superlumin.al",
                account_id="usr_artist_7",
                project_id="proj_alpha",
                job_id="job_42",
                frame=42,
            ),
            environment="test",
            account_id="usr_artist_7",
            organization_id="org_studio",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            job_id="job_42",
            job_name="Shot 010 Lighting",
            job_status="finished",
            job_url="https://lab.superlumin.al/p/sq_alpha/farm/jobs/job_42",
            target_frame=42,
        )

        class _StreamResponse:
            def __init__(self, payload: bytes, *, etag: str, fail_after: bytes | None = None) -> None:
                self._payload = payload
                self._fail_after = fail_after
                self.status_code = 206
                self.headers = {
                    "ETag": f'"{etag}"',
                    "Content-Length": str(len(payload)),
                    "Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
                }

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def iter_content(self, _chunk_size: int):
                if self._fail_after is not None:
                    yield self._fail_after
                    raise OSError("simulated disconnect")
                yield self._payload

        storage = {
            "endpoint_url": "https://storage.example",
            "bucket_name": "job-bucket",
            "region": "auto",
            "access_key_id": "synthetic",
            "secret_access_key": "synthetic",
        }
        client = types.SimpleNamespace(tool=lambda *_a, **_k: {})
        frame_bytes = b"\x89PNG\r\n\x1a\nreal-coordinator-frame-42"
        artifact = {
            "output_ref": "out_42",
            "logical_name": "frame_0042.png",
            "relative_path": "frame_0042.png",
            "layout": "attempt_1",
            "generation": "gen_real_1",
            "object_key": "job_42/output/_attempt_outputs/1/a/frame_0042.png",
            "etag": "gen_real_1",
            "size": len(frame_bytes),
            "downloadable": True,
        }

        # Case A: Real completed download written by ArtifactDownloader reports "ready"
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            downloader = artifact_client_mod.ArtifactDownloader(
                client,
                "org_studio",
                "job_42",
                job_dir,
                wait=lambda _s: None,
                storage_loader=lambda: storage,
                storage_session=types.SimpleNamespace(
                    get=lambda *_a, **_k: _StreamResponse(frame_bytes, etag="gen_real_1"),
                    close=lambda: None,
                ),
            )
            try:
                downloader.download(artifact)
            finally:
                downloader.close()

            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "ready")
            self.assertEqual(local_res.target_frame, 42)
            self.assertIsNotNone(local_res.verified_output)
            self.assertEqual(Path(local_res.resolved_path or "").read_bytes(), frame_bytes)

        # Case B: Real interrupted download (initial receipt row written without "complete" key)
        with tempfile.TemporaryDirectory() as tmpdir:
            job_dir = Path(tmpdir) / "Shot 010 Lighting"
            downloader = artifact_client_mod.ArtifactDownloader(
                client,
                "org_studio",
                "job_42",
                job_dir,
                wait=lambda _s: None,
                storage_loader=lambda: storage,
                storage_session=types.SimpleNamespace(
                    get=lambda *_a, **_k: _StreamResponse(frame_bytes, etag="gen_real_1", fail_after=b"\x89PNG"),
                    close=lambda: None,
                ),
            )
            try:
                with self.assertRaises(OSError):
                    downloader.download(artifact)
            finally:
                downloader.close()

            local_res = handoff_mod.inspect_handoff_download(resolved, tmpdir)
            self.assertEqual(local_res.status, "interrupted_download")
            self.assertTrue(local_res.resumable)
            self.assertIn("frame_0042.png", local_res.partial_files)

    def test_oversized_input_and_strict_allowlist_reject_unknown_and_camelcase_secrets(self) -> None:
        # 1. Oversized raw JSON and compact token rejected BEFORE base64 decode or JSON parse
        oversized_token = (
            handoff_mod.HANDOFF_TOKEN_PREFIX
            + ("A" * (handoff_mod.MAX_HANDOFF_INPUT_CHARS + 32))
        )
        with (
            mock.patch.object(handoff_mod.base64, "urlsafe_b64decode", side_effect=AssertionError("must not decode")),
            mock.patch.object(handoff_mod.json, "loads", side_effect=AssertionError("must not parse json")),
        ):
            with self.assertRaises(handoff_mod.HandoffError) as tok_ctx:
                handoff_mod.parse_handoff_reference(oversized_token)
            self.assertEqual(tok_ctx.exception.code, "invalid_handoff")

            oversized_json = '{"schema":"' + ("x" * handoff_mod.MAX_HANDOFF_INPUT_CHARS) + '"}'
            with self.assertRaises(handoff_mod.HandoffError) as json_ctx:
                handoff_mod.parse_handoff_reference(oversized_json)
            self.assertEqual(json_ctx.exception.code, "invalid_handoff")

        # 2. CamelCase secret-like keys and arbitrary unknown keys are strictly rejected
        base_payload = {
            "schema": handoff_mod.HANDOFF_SCHEMA,
            "environment": "production",
            "origin": "https://superlumin.al",
            "accountId": "usr_artist_7",
            "projectId": "proj_alpha",
            "jobId": "job_42",
        }
        for secret_key in ("accessToken", "refreshToken", "apiKey", "bearer", "jwt", "user_token"):
            payload = {**base_payload, secret_key: "super-secret-value"}
            with self.assertRaises(handoff_mod.HandoffError) as ctx:
                handoff_mod.parse_handoff_reference(json.dumps(payload))
            self.assertEqual(ctx.exception.code, "invalid_handoff", secret_key)
            self.assertIn("secrets", ctx.exception.message.lower(), secret_key)

        for unknown_key in ("extraField", "debug", "project_id"):
            payload = {**base_payload, unknown_key: "unexpected"}
            with self.assertRaises(handoff_mod.HandoffError) as ctx:
                handoff_mod.parse_handoff_reference(json.dumps(payload))
            self.assertEqual(ctx.exception.code, "invalid_handoff", unknown_key)
            self.assertIn("Unsupported handoff field", ctx.exception.message, unknown_key)

    def test_job_list_pagination_is_capped_for_endless_cursors(self) -> None:
        test_session = handoff_mod.SessionContext(
            environment="test",
            account_id="usr_artist_7",
            project_id="proj_alpha",
            project_sqid="sq_alpha",
            organization_id="org_studio",
        )
        ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "test",
                    "origin": "https://lab.superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_alpha",
                    "jobId": "job_never_found",
                }
            )
        )

        page_count = 0

        def endless_cursor_request(_method, _url, **_kwargs):
            nonlocal page_count
            page_count += 1
            return _FakeResponse(
                200,
                {
                    "body": {f"job_other_{page_count}": {"id": f"job_other_{page_count}", "project_id": "proj_alpha"}},
                    "next_cursor": f"fresh_cursor_{page_count}",
                },
            )

        with self.assertRaises(handoff_mod.HandoffError) as ctx:
            handoff_mod.resolve_handoff_server_side(ref, test_session, request_fn=endless_cursor_request)
        self.assertEqual(ctx.exception.code, "server_error")
        self.assertEqual(page_count, handoff_mod.MAX_JOB_LIST_PAGES)
        self.assertIn("pagination", ctx.exception.message.lower())

    def test_production_body_job_data_envelope_resolution_and_scope_checks(self) -> None:
        ref = handoff_mod.parse_handoff_reference(
            json.dumps(
                {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": "production",
                    "origin": "https://superlumin.al",
                    "accountId": "usr_artist_7",
                    "projectId": "proj_alpha",
                    "projectSqid": "sq_alpha",
                    "jobId": "lighthouse",
                    "frame": 1,
                }
            )
        )
        seen: list[tuple[str, str, dict]] = []

        def prod_request(method: str, url: str, params: dict | None = None, **_kwargs):
            seen.append((method, url, dict(params or {})))
            self.assertEqual(url, "https://api.superlumin.al/api/jobs/org_studio/lighthouse")
            self.assertEqual(params, {"project_id": "proj_alpha", "view": "addon"})
            return _FakeResponse(
                200,
                {
                    "status": "success",
                    "body": {
                        "job_data": {
                            "id": "lighthouse",
                            "name": "Lighthouse",
                            "status": "finished",
                            "effective_status": "finished",
                            "organization_id": "org_studio",
                            "project_id": "proj_alpha",
                            "project_sqid": "sq_alpha",
                            "frame_start": 1,
                            "frame_end": 1,
                            "frame_step": 1,
                            "tasks": {"queued": 0, "running": 0, "finished": 1, "paused": 0, "error": 0},
                        },
                        "machine_data": {},
                        "operations": [],
                        "webhooks": [],
                        "tasks": {"paused": {}, "queued": {}, "running": {}, "finished": {}, "error": {}},
                    },
                },
            )

        resolved = handoff_mod.resolve_handoff_server_side(ref, self.session, request_fn=prod_request)
        self.assertEqual(len(seen), 1)
        self.assertEqual(resolved.job_id, "lighthouse")
        self.assertEqual(resolved.job_name, "Lighthouse")
        self.assertEqual(resolved.job_status, "finished")
        self.assertEqual(resolved.expected_frames, (1,))
        self.assertTrue(resolved.server_has_outputs)

        # Manual fallback also resolves the exact body.job_data envelope
        manual_ref = handoff_mod.parse_handoff_reference(
            "proj_alpha:lighthouse#frame=1",
            active_environment="production",
            active_account_id="usr_artist_7",
            active_project_id="proj_alpha",
            active_project_sqid="sq_alpha",
        )
        manual_resolved = handoff_mod.resolve_handoff_server_side(
            manual_ref, self.session, request_fn=prod_request
        )
        self.assertEqual(manual_resolved.job_id, "lighthouse")
        self.assertEqual(manual_resolved.target_frame, 1)

        # Mismatched project inside body.job_data is still rejected
        with self.assertRaises(handoff_mod.HandoffError) as proj_ctx:
            handoff_mod.resolve_handoff_server_side(
                ref,
                self.session,
                request_fn=lambda *_a, **_k: _FakeResponse(
                    200,
                    {
                        "status": "success",
                        "body": {
                            "job_data": {
                                "id": "lighthouse",
                                "organization_id": "org_studio",
                                "project_id": "proj_other",
                            }
                        },
                    },
                ),
            )
        self.assertEqual(proj_ctx.exception.code, "project_mismatch")

        # Mismatched job id inside body.job_data is rejected as job_not_found
        with self.assertRaises(handoff_mod.HandoffError) as id_ctx:
            handoff_mod.resolve_handoff_server_side(
                ref,
                self.session,
                request_fn=lambda *_a, **_k: _FakeResponse(
                    200,
                    {
                        "status": "success",
                        "body": {
                            "job_data": {
                                "id": "different_job",
                                "organization_id": "org_studio",
                                "project_id": "proj_alpha",
                            }
                        },
                    },
                ),
            )
        self.assertEqual(id_ctx.exception.code, "job_not_found")

        # data.job_data envelope also extracts cleanly
        data_resolved = handoff_mod.resolve_handoff_server_side(
            ref,
            self.session,
            request_fn=lambda *_a, **_k: _FakeResponse(
                200,
                {
                    "data": {
                        "job_data": {
                            "id": "lighthouse",
                            "name": "Lighthouse Data",
                            "effective_status": "finished",
                            "organization_id": "org_studio",
                            "project_id": "proj_alpha",
                            "project_sqid": "sq_alpha",
                        }
                    }
                },
            ),
        )
        self.assertEqual(data_resolved.job_name, "Lighthouse Data")
        self.assertEqual(data_resolved.job_status, "finished")

    def test_coordinator_list_omits_rejected_job_id_param_and_resolves_web_digest_token(self) -> None:
        digest = "sha256:f542db98b7708606294e233bee83a020c08e2447c53f720c8b90210497870da9"
        web_payload = {
            "schema": handoff_mod.HANDOFF_SCHEMA,
            "environment": "test",
            "origin": "https://lab.superlumin.al",
            "accountId": "45wtef3t8i121sa",
            "projectId": "pf2bg50j225c823",
            "projectSqid": "proof-harness",
            "jobId": "lighthouse",
            "taskId": "ta_01M8QYSCRY5S16MW7PBY0NJ3S7",
            "revisionId": digest,
            "frame": 1,
        }
        web_token = (
            handoff_mod.HANDOFF_TOKEN_PREFIX
            + base64.urlsafe_b64encode(
                json.dumps(web_payload, separators=(",", ":")).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )
        parsed = handoff_mod.parse_handoff_reference(web_token)
        self.assertEqual(parsed.revision_id, digest)
        re_encoded = handoff_mod.encode_handoff_reference(parsed)
        self.assertEqual(handoff_mod.parse_handoff_reference(re_encoded), parsed)

        test_session = handoff_mod.SessionContext(
            environment="test",
            account_id="45wtef3t8i121sa",
            project_id="pf2bg50j225c823",
            project_sqid="proof-harness",
            organization_id="4k0bwwt563ea889",
        )
        seen_calls: list[tuple[str, str, dict | None]] = []

        def strict_server(method: str, url: str, params: dict | None = None, **_kwargs):
            seen_calls.append((method, url, dict(params) if params is not None else None))
            if url == "https://lab-api.superlumin.al/api/render/v1/browser/jobs/4k0bwwt563ea889":
                # Mirror user_render_browser.go:454: any param outside {cursor, limit, project_id} is 404.
                if params and not set(params.keys()).issubset({"cursor", "limit", "project_id"}):
                    return _FakeResponse(404, {"code": "NOT_FOUND"})
                return _FakeResponse(
                    200,
                    {
                        "status": "success",
                        "body": {
                            "lighthouse": {
                                "id": "lighthouse",
                                "queue_job_id": "lighthouse",
                                "name": "Lighthouse",
                                "status": "finished",
                                "organization_id": "4k0bwwt563ea889",
                                "project_id": "pf2bg50j225c823",
                                "start": 1,
                                "end": 1,
                                "frame_step": 1,
                                "finished_tasks": 1,
                            }
                        },
                        "next_cursor": None,
                    },
                )
            if (
                url
                == "https://lab-api.superlumin.al/api/production/projects/pf2bg50j225c823"
                "/owners/task/ta_01M8QYSCRY5S16MW7PBY0NJ3S7/description-versions/"
                "sha256%3Af542db98b7708606294e233bee83a020c08e2447c53f720c8b90210497870da9"
            ):
                # Mirror production_description_versions_routes.go:96: opening a revision takes no query.
                if params:
                    return _FakeResponse(400, {"code": "invalid_query"})
                return _FakeResponse(
                    200,
                    {
                        "schema": "sulu.production.owner-description-version/1",
                        "projectId": "pf2bg50j225c823",
                        "owner": {
                            "kind": "task",
                            "id": "ta_01M8QYSCRY5S16MW7PBY0NJ3S7",
                            "name": "Comp",
                        },
                        "id": digest,
                        "version": {"number": 8, "digest": digest},
                    },
                )
            raise AssertionError(f"Unexpected URL: {url}")

        resolved = handoff_mod.resolve_handoff_server_side(
            parsed, test_session, request_fn=strict_server
        )
        self.assertEqual(len(seen_calls), 2)
        self.assertEqual(seen_calls[0][2], {"project_id": "pf2bg50j225c823", "limit": 200})
        self.assertIsNone(seen_calls[1][2])
        self.assertEqual(resolved.job_id, "lighthouse")
        self.assertEqual(resolved.task_id, "ta_01M8QYSCRY5S16MW7PBY0NJ3S7")
        self.assertEqual(resolved.revision_id, digest)
        self.assertEqual(resolved.revision_number, 8)
        self.assertEqual(resolved.target_frame, 1)
        self.assertEqual(resolved.expected_frames, (1,))

        # Reject invalid digest syntax or colons in non-revision identifiers
        for bad_rev in (
            "sha256:short",
            "sha256:F542db98b7708606294e233bee83a020c08e2447c53f720c8b90210497870da9",
            "md5:f542db98b7708606294e233bee83a020",
            "foo:bar",
            "sha256:../etc/passwd",
            f"{digest}\n",
        ):
            with self.assertRaises(handoff_mod.HandoffError) as bad_ctx:
                handoff_mod.parse_handoff_reference(
                    json.dumps({**web_payload, "revisionId": bad_rev})
                )
            self.assertEqual(bad_ctx.exception.code, "invalid_handoff", bad_rev)

        for non_rev_field in ("accountId", "projectId", "jobId", "taskId", "elementId"):
            with self.assertRaises(handoff_mod.HandoffError) as field_ctx:
                handoff_mod.parse_handoff_reference(
                    json.dumps({**web_payload, non_rev_field: digest})
                )
            self.assertEqual(field_ctx.exception.code, "invalid_handoff", non_rev_field)

    def test_eighteen_wrong_scope_cases_stop_before_any_network_io(self) -> None:
        digest = "sha256:f542db98b7708606294e233bee83a020c08e2447c53f720c8b90210497870da9"
        base_contexts = (
            ("viaTaskPage", {"taskId": "ta_01M8QYSCRY5S16MW7PBY0NJ3S7", "revisionId": digest}),
            ("viaViewer", {}),
            ("viaSafeId", {"taskId": "ta_01M8QYSCRY5S16MW7PBY0NJ3S7", "revisionId": "rev_004"}),
        )
        profiles = (
            ("production", "https://superlumin.al", "test"),
            ("test", "https://lab.superlumin.al", "production"),
        )
        blocked_count = 0
        network_calls = 0

        def fail_on_io(*_args, **_kwargs):
            nonlocal network_calls
            network_calls += 1
            raise AssertionError("Scope refusal must stop before any network I/O")

        for _kind, extra in base_contexts:
            for env_key, origin, other_env in profiles:
                payload = {
                    "schema": handoff_mod.HANDOFF_SCHEMA,
                    "environment": env_key,
                    "origin": origin,
                    "accountId": "45wtef3t8i121sa",
                    "projectId": "pf2bg50j225c823",
                    "projectSqid": "proof-harness",
                    "jobId": "lighthouse",
                    "frame": 1,
                    **extra,
                }
                token = (
                    handoff_mod.HANDOFF_TOKEN_PREFIX
                    + base64.urlsafe_b64encode(
                        json.dumps(payload, separators=(",", ":")).encode("utf-8")
                    )
                    .decode("ascii")
                    .rstrip("=")
                )
                ref = handoff_mod.parse_handoff_reference(token)

                wrong_sessions = (
                    (
                        "account_mismatch",
                        handoff_mod.SessionContext(
                            environment=env_key,
                            account_id="usr_wrong_account",
                            project_id="pf2bg50j225c823",
                            project_sqid="proof-harness",
                            organization_id="4k0bwwt563ea889",
                        ),
                    ),
                    (
                        "environment_mismatch",
                        handoff_mod.SessionContext(
                            environment=other_env,
                            account_id="45wtef3t8i121sa",
                            project_id="pf2bg50j225c823",
                            project_sqid="proof-harness",
                            organization_id="4k0bwwt563ea889",
                        ),
                    ),
                    (
                        "project_mismatch",
                        handoff_mod.SessionContext(
                            environment=env_key,
                            account_id="45wtef3t8i121sa",
                            project_id="proj_wrong_project",
                            project_sqid="other-sqid",
                            organization_id="4k0bwwt563ea889",
                        ),
                    ),
                )
                for expected_code, wrong_session in wrong_sessions:
                    with self.assertRaises(handoff_mod.HandoffError) as ctx:
                        handoff_mod.resolve_handoff_server_side(
                            ref, wrong_session, request_fn=fail_on_io
                        )
                    self.assertEqual(ctx.exception.code, expected_code)
                    blocked_count += 1

        self.assertEqual(blocked_count, 18)
        self.assertEqual(network_calls, 0)


if __name__ == "__main__":
    unittest.main()

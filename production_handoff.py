"""Verified, account-scoped web-to-Blender production handoff and frame recovery.

Pure Python logic (no hard dependency on a live ``bpy`` session) so the
handoff parser, account/environment/project guards, server-side resolution,
interrupted-download detection, missing-output checks, and exact
return-to-frame recovery are unit-testable outside Blender.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
from typing import Any, Callable, Mapping, Optional, Sequence
from urllib.parse import quote

from .environment import (
    EnvironmentProfile,
    environment_for_web_origin,
    job_page_url,
    normalize_environment,
    profile_for_environment,
    safe_identifier,
    url_uses_origin,
    validate_api_url,
    verify_environment_match,
)
from .transfers.download.local_outputs import (
    MAX_DATABASE_BYTES,
    MAX_ENTRIES,
    MAX_STATE_BYTES,
    STATE_FORMAT,
    Listing,
    LocalOutputError,
    Output,
    job_directory,
    list_outputs,
    verify_output,
)


HANDOFF_SCHEMA = "sulu.blender.handoff/1"
HANDOFF_TOKEN_PREFIX = "sulu-handoff:v1:"
MAX_HANDOFF_INPUT_CHARS = 16_384
MAX_JOB_LIST_PAGES = 50
ALLOWED_HANDOFF_KEYS = frozenset(
    {
        "schema",
        "environment",
        "origin",
        "accountId",
        "projectId",
        "projectSqid",
        "jobId",
        "taskId",
        "elementId",
        "revisionId",
        "frame",
    }
)
FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "token",
        "usertoken",
        "accesstoken",
        "refreshtoken",
        "authorization",
        "auth",
        "bearer",
        "jwt",
        "password",
        "secret",
        "cookie",
        "sessiontoken",
        "apikey",
    }
)

_SAFE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MANUAL_REF_RE = re.compile(
    r"^(?:(?P<project>[A-Za-z0-9_-]{1,128})[:/])?"
    r"(?P<job>[A-Za-z0-9_-]{1,128})"
    r"(?:(?:#frame=|@)(?P<frame>-?\d{1,9}))?$"
)
_FRAME_NUMBER_RE = re.compile(r"(?:^|[_.\s])(-?\d{1,9})$|(?:[^0-9-])(\d{1,9})$|-(\d{1,9})$")
_MARKER = ".sulu-render-download"
_STATE_FILE = _MARKER + ".json"
_DATABASE_FILE = _MARKER + ".sqlite"
_LOCK_FILE = _MARKER + ".lock"
_BUSY_MARKERS = (
    _MARKER + ".pending",
    _DATABASE_FILE + "-wal",
    _DATABASE_FILE + "-shm",
    _DATABASE_FILE + "-journal",
)
_RECEIPT_SIDECARS = (
    _STATE_FILE,
    _DATABASE_FILE,
    _LOCK_FILE,
    *_BUSY_MARKERS,
)


class HandoffError(RuntimeError):
    """Structured, actionable failure raised during handoff validation or resolution."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Optional[Mapping[str, object]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, object] = dict(details or {})


@dataclass(frozen=True)
class ProductionHandoffRef:
    """Validated handoff reference from the web app or manual Job ID fallback."""

    schema: str
    environment: str
    origin: str
    account_id: str
    project_id: str
    job_id: str
    project_sqid: Optional[str] = None
    task_id: Optional[str] = None
    element_id: Optional[str] = None
    revision_id: Optional[str] = None
    frame: Optional[int] = None
    is_manual_fallback: bool = False


@dataclass(frozen=True)
class SessionContext:
    """Active signed-in add-on session boundary used to verify handoff scope."""

    environment: str
    account_id: str
    project_id: str
    organization_id: str
    project_sqid: str = ""
    projects: tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True)
class ResolvedProductionHandoff:
    """Server-verified job + originating UPD task/revision/frame target."""

    ref: ProductionHandoffRef
    environment: str
    account_id: str
    organization_id: str
    project_id: str
    project_sqid: str
    job_id: str
    job_name: str
    job_status: str
    job_url: str
    task_id: Optional[str] = None
    element_id: Optional[str] = None
    revision_id: Optional[str] = None
    revision_number: Optional[int] = None
    target_frame: Optional[int] = None
    expected_frames: tuple[int, ...] = ()
    server_has_outputs: bool = True
    raw_job: Mapping[str, object] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.raw_job is None:
            object.__setattr__(self, "raw_job", {})


@dataclass(frozen=True)
class LocalFrameResolution:
    """Read-only inspection of local downloaded outputs for a verified handoff."""

    status: str  # "ready" | "interrupted_download" | "missing_output" | "wrong_job" | "unsafe_path"
    job_dir: str
    target_frame: Optional[int]
    resolved_path: Optional[str]
    available_frames: tuple[int, ...]
    resumable: bool
    partial_files: tuple[str, ...]
    message: str
    verified_output: Optional[Output] = None


HandoffAuthScope = tuple[str, int, str, str]


@dataclass(frozen=True)
class HandoffRuntimeSnapshot:
    """Active handoff state displayed in the Manage & Download panel."""

    auth_scope: HandoffAuthScope
    resolved: Optional[ResolvedProductionHandoff] = None
    local_status: Optional[LocalFrameResolution] = None
    error_code: str = ""
    error_message: str = ""


_runtime_snapshot: Optional[HandoffRuntimeSnapshot] = None


def _parse_int(value: object, label: str) -> int:
    if isinstance(value, bool):
        raise HandoffError("invalid_handoff", f"Invalid {label}: expected an integer.")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d{1,9}", value.strip()):
        return int(value.strip())
    raise HandoffError("invalid_handoff", f"Invalid {label}: expected an integer.")


def _optional_safe_id(value: object, label: str) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return safe_identifier(value, label)
    except ValueError as exc:
        raise HandoffError("invalid_handoff", str(exc)) from None


def _is_digest_revision_id(value: str) -> bool:
    return bool(_SAFE_DIGEST_RE.fullmatch(value))


def _safe_revision_identifier(value: object, label: str = "revision reference") -> str:
    if not isinstance(value, str) or any(ord(ch) <= 0x1F or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"Invalid {label}")
    text = value.strip()
    if _is_digest_revision_id(text):
        return text
    return safe_identifier(text, label)


def _optional_safe_revision_id(
    value: object, label: str = "revision reference"
) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return _safe_revision_identifier(value, label)
    except ValueError as exc:
        raise HandoffError("invalid_handoff", str(exc)) from None


def extract_account_id_from_jwt(token: object) -> str:
    """Decode the PocketBase user record ID from a JWT payload without exposing the token."""
    raw = str(token or "").strip()
    parts = raw.split(".")
    if len(parts) < 2 or not parts[1]:
        return ""
    payload_segment = parts[1]
    padded = payload_segment + "=" * ((4 - len(payload_segment) % 4) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        claims = json.loads(decoded)
    except Exception:
        return ""
    if not isinstance(claims, dict):
        return ""
    candidate = claims.get("id") or claims.get("sub") or claims.get("user_id")
    if not isinstance(candidate, str):
        return ""
    try:
        return safe_identifier(candidate, "account reference")
    except ValueError:
        return ""


def encode_handoff_reference(ref: ProductionHandoffRef) -> str:
    """Encode a validated ProductionHandoffRef into the compact sulu-handoff:v1 token."""
    profile = profile_for_environment(ref.environment)
    payload: dict[str, object] = {
        "schema": HANDOFF_SCHEMA,
        "environment": profile.key,
        "origin": profile.web_url,
        "accountId": safe_identifier(ref.account_id, "account reference"),
        "projectId": safe_identifier(ref.project_id, "project reference"),
        "jobId": safe_identifier(ref.job_id, "job reference"),
    }
    if ref.project_sqid:
        payload["projectSqid"] = safe_identifier(ref.project_sqid, "project sqid")
    if ref.task_id:
        payload["taskId"] = safe_identifier(ref.task_id, "task reference")
    if ref.element_id:
        payload["elementId"] = safe_identifier(ref.element_id, "element reference")
    if ref.revision_id:
        payload["revisionId"] = _safe_revision_identifier(ref.revision_id, "revision reference")
    if ref.frame is not None:
        payload["frame"] = _parse_int(ref.frame, "frame number")
    encoded = (
        base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        .decode("ascii")
        .rstrip("=")
    )
    return f"{HANDOFF_TOKEN_PREFIX}{encoded}"


def _is_forbidden_secret_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return normalized in FORBIDDEN_SECRET_KEYS


def _parse_structured_payload(data: Mapping[str, object]) -> ProductionHandoffRef:
    for key in data.keys():
        if not isinstance(key, str):
            raise HandoffError("invalid_handoff", "Handoff payload keys must be strings.")
        if key not in ALLOWED_HANDOFF_KEYS:
            if _is_forbidden_secret_key(key):
                raise HandoffError(
                    "invalid_handoff",
                    "Handoff references must not carry session tokens or secrets.",
                )
            raise HandoffError(
                "invalid_handoff",
                f"Unsupported handoff field '{key}'.",
            )

    schema = str(data.get("schema") or "").strip()
    if schema != HANDOFF_SCHEMA:
        raise HandoffError(
            "invalid_handoff",
            f"Unsupported handoff schema '{schema or 'missing'}'. Expected '{HANDOFF_SCHEMA}'.",
        )

    raw_env = data.get("environment")
    raw_origin = str(data.get("origin") or "").strip()
    try:
        env_key = normalize_environment(raw_env, missing_is_default=False)
        profile = profile_for_environment(env_key)
    except ValueError as exc:
        raise HandoffError("environment_mismatch", str(exc)) from None

    if raw_origin:
        try:
            origin_env = environment_for_web_origin(raw_origin)
        except ValueError as exc:
            raise HandoffError("environment_mismatch", str(exc)) from None
        if origin_env != profile.key:
            raise HandoffError(
                "environment_mismatch",
                f"Handoff origin '{raw_origin}' does not match environment '{profile.label}'.",
            )
    origin = profile.web_url

    account_id = _optional_safe_id(data.get("accountId"), "account reference")
    project_id = _optional_safe_id(data.get("projectId"), "project reference")
    job_id = _optional_safe_id(data.get("jobId"), "job reference")
    if not account_id or not project_id or not job_id:
        raise HandoffError(
            "invalid_handoff",
            "Handoff reference must include accountId, projectId, and jobId.",
        )

    project_sqid = _optional_safe_id(data.get("projectSqid"), "project sqid")
    task_id = _optional_safe_id(data.get("taskId"), "task reference")
    element_id = _optional_safe_id(data.get("elementId"), "element reference")
    revision_id = _optional_safe_revision_id(data.get("revisionId"), "revision reference")
    raw_frame = data.get("frame")
    frame = None if raw_frame is None else _parse_int(raw_frame, "frame number")

    return ProductionHandoffRef(
        schema=HANDOFF_SCHEMA,
        environment=profile.key,
        origin=origin,
        account_id=account_id,
        project_id=project_id,
        project_sqid=project_sqid,
        job_id=job_id,
        task_id=task_id,
        element_id=element_id,
        revision_id=revision_id,
        frame=frame,
        is_manual_fallback=False,
    )


def parse_handoff_reference(
    raw: str,
    *,
    active_environment: Optional[str] = None,
    active_account_id: Optional[str] = None,
    active_project_id: Optional[str] = None,
    active_project_sqid: Optional[str] = None,
) -> ProductionHandoffRef:
    """Parse a compact handoff token, raw JSON payload, or manual Job ID fallback."""
    if raw is None:
        text = ""
    elif isinstance(raw, str):
        if len(raw) > MAX_HANDOFF_INPUT_CHARS:
            raise HandoffError(
                "invalid_handoff",
                f"Handoff reference exceeds the maximum length ({MAX_HANDOFF_INPUT_CHARS} characters).",
            )
        text = raw.strip()
    else:
        raise HandoffError("invalid_handoff", "Handoff reference must be a string.")
    if not text:
        raise HandoffError("invalid_handoff", "Paste a Sulu handoff reference or Job ID.")

    # 1. Compact sulu-handoff:v1:<base64url> token
    if text.startswith(HANDOFF_TOKEN_PREFIX):
        encoded = text[len(HANDOFF_TOKEN_PREFIX) :].strip()
        if not encoded or not re.fullmatch(r"[A-Za-z0-9_-]+", encoded):
            raise HandoffError("invalid_handoff", "Handoff token is malformed.")
        padded = encoded + "=" * ((4 - len(encoded) % 4) % 4)
        try:
            decoded_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
            if len(decoded_bytes) > MAX_HANDOFF_INPUT_CHARS:
                raise HandoffError(
                    "invalid_handoff",
                    f"Handoff reference exceeds the maximum length ({MAX_HANDOFF_INPUT_CHARS} characters).",
                )
            decoded_json = decoded_bytes.decode("utf-8")
            parsed = json.loads(decoded_json)
        except HandoffError:
            raise
        except Exception:
            raise HandoffError("invalid_handoff", "Could not decode handoff token.") from None
        if not isinstance(parsed, Mapping):
            raise HandoffError("invalid_handoff", "Handoff token must decode to a JSON object.")
        return _parse_structured_payload(parsed)

    # 2. Raw JSON payload
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
        except ValueError:
            raise HandoffError("invalid_handoff", "Handoff JSON is invalid.") from None
        if not isinstance(parsed, Mapping):
            raise HandoffError("invalid_handoff", "Handoff JSON must be an object.")
        return _parse_structured_payload(parsed)

    # 3. Manual fallback: `job_id`, `project_id:job_id`, or `project_id:job_id#frame=42`
    match = _MANUAL_REF_RE.fullmatch(text)
    if not match:
        raise HandoffError(
            "invalid_handoff",
            "Unrecognized handoff reference. Paste a sulu-handoff:v1 token, JSON handoff, or Job ID.",
        )

    if not active_account_id:
        raise HandoffError(
            "not_authenticated",
            "Sign in to Sulu before applying a manual Job ID reference.",
        )
    try:
        env_key = normalize_environment(active_environment, missing_is_default=False)
        profile = profile_for_environment(env_key)
        account_id = safe_identifier(active_account_id, "account reference")
    except ValueError as exc:
        raise HandoffError("invalid_handoff", str(exc)) from None

    manual_project = match.group("project")
    resolved_project = manual_project or str(active_project_id or "").strip()
    if not resolved_project:
        raise HandoffError(
            "project_mismatch",
            "Select a project in Blender before applying a manual Job ID fallback.",
        )
    try:
        project_id = safe_identifier(resolved_project, "project reference")
        job_id = safe_identifier(match.group("job"), "job reference")
    except ValueError as exc:
        raise HandoffError("invalid_handoff", str(exc)) from None

    frame_text = match.group("frame")
    frame = int(frame_text) if frame_text is not None else None
    project_sqid = (
        _optional_safe_id(active_project_sqid, "project sqid")
        if not manual_project and active_project_sqid and active_project_sqid != project_id
        else None
    )

    return ProductionHandoffRef(
        schema=HANDOFF_SCHEMA,
        environment=profile.key,
        origin=profile.web_url,
        account_id=account_id,
        project_id=project_id,
        project_sqid=project_sqid,
        job_id=job_id,
        frame=frame,
        is_manual_fallback=True,
    )


def _project_id_set(*values: object) -> set[str]:
    result = {str(v or "").strip() for v in values}
    result.discard("")
    return result


def _project_matches_ref(
    project_id: object,
    project_sqid: object,
    ref: ProductionHandoffRef,
) -> bool:
    clean_id = str(project_id or "").strip()
    clean_sqid = str(project_sqid or "").strip()
    identifiers = _project_id_set(clean_id, clean_sqid)
    if not identifiers or ref.project_id not in identifiers:
        return False
    if ref.project_sqid is not None:
        if ref.project_sqid not in identifiers:
            return False
        if clean_sqid and ref.project_sqid != clean_sqid:
            return False
    return True


def verify_handoff_scope(
    ref: ProductionHandoffRef,
    session: SessionContext,
) -> EnvironmentProfile:
    """Enforce environment, account, and project boundaries before any network request."""
    if not str(session.account_id or "").strip():
        raise HandoffError(
            "not_authenticated",
            "Sign in to Sulu in Blender before applying a web handoff.",
        )

    try:
        profile = verify_environment_match(
            ref.environment,
            actual_environment=session.environment,
            origin=ref.origin,
        )
    except ValueError as exc:
        raise HandoffError(
            "environment_mismatch",
            str(exc),
            details={
                "expected_environment": ref.environment,
                "actual_environment": session.environment,
                "origin": ref.origin,
            },
        ) from None

    if str(session.account_id).strip() != ref.account_id:
        raise HandoffError(
            "account_mismatch",
            (
                f"Handoff belongs to account '{ref.account_id}', "
                f"but Blender is signed in as '{session.account_id}'. "
                "Sign in with the matching account."
            ),
            details={
                "expected_account_id": ref.account_id,
                "actual_account_id": session.account_id,
            },
        )

    if not _project_matches_ref(session.project_id, session.project_sqid, ref):
        available_target = next(
            (
                p
                for p in session.projects
                if isinstance(p, Mapping)
                and _project_matches_ref(p.get("id"), p.get("sqid"), ref)
            ),
            None,
        )
        if available_target is not None:
            target_label = str(available_target.get("name") or available_target.get("id") or ref.project_id)
            message = (
                f"Handoff belongs to project '{target_label}' ({ref.project_id}), "
                f"not the currently selected project '{session.project_id or 'none'}'. "
                "Switch to that project in Blender first."
            )
        else:
            message = (
                f"Handoff belongs to project '{ref.project_id}', "
                f"which does not match the active project '{session.project_id or 'none'}'."
            )
        raise HandoffError(
            "project_mismatch",
            message,
            details={
                "expected_project_id": ref.project_id,
                "expected_project_sqid": ref.project_sqid,
                "actual_project_id": session.project_id,
                "actual_project_sqid": session.project_sqid,
                "project_available_in_session": available_target is not None,
            },
        )

    return profile


def _extract_job_project_fields(job: Mapping[str, object]) -> tuple[set[str], set[str]]:
    project_ids = _project_id_set(
        job.get("project_id"),
        job.get("projectId"),
    )
    project_sqids = _project_id_set(
        job.get("project_sqid"),
        job.get("projectSqid"),
    )
    project = job.get("project")
    if isinstance(project, Mapping):
        project_ids |= _project_id_set(project.get("id"))
        project_sqids |= _project_id_set(project.get("sqid"))
    prod_task = job.get("production_task") or job.get("productionTask")
    if isinstance(prod_task, Mapping):
        project_ids |= _project_id_set(prod_task.get("project_id"), prod_task.get("projectId"))
    return project_ids, project_sqids


def _server_project_matches_session(
    reported_ids: set[str],
    reported_sqids: set[str],
    session: SessionContext,
) -> bool:
    session_ids = _project_id_set(session.project_id, session.project_sqid)
    if not session_ids:
        return False
    if reported_ids and not reported_ids.issubset(session_ids):
        return False
    if reported_sqids:
        clean_session_sqid = str(session.project_sqid or "").strip()
        if clean_session_sqid:
            if not reported_sqids.issubset({clean_session_sqid}):
                return False
        elif not reported_ids and not reported_sqids.issubset(session_ids):
            return False
    return True


def _extract_expected_frames(job: Mapping[str, object]) -> tuple[int, ...]:
    raw_frames = job.get("frames")
    if isinstance(raw_frames, Sequence) and not isinstance(raw_frames, (str, bytes)):
        parsed: list[int] = []
        for entry in raw_frames:
            if isinstance(entry, int) and not isinstance(entry, bool):
                parsed.append(entry)
            elif isinstance(entry, Mapping):
                num = entry.get("frame") if entry.get("frame") is not None else entry.get("frameNumber")
                if isinstance(num, int) and not isinstance(num, bool):
                    parsed.append(num)
        if parsed:
            return tuple(sorted(set(parsed)))

    start = job.get("frame_start") if job.get("frame_start") is not None else job.get("start")
    end = job.get("frame_end") if job.get("frame_end") is not None else job.get("end")
    step = job.get("frame_step") if job.get("frame_step") is not None else job.get("step", 1)
    if (
        isinstance(start, int)
        and not isinstance(start, bool)
        and isinstance(end, int)
        and not isinstance(end, bool)
    ):
        step_int = step if isinstance(step, int) and not isinstance(step, bool) and step > 0 else 1
        if end >= start and (end - start) // step_int <= MAX_ENTRIES:
            return tuple(range(start, end + 1, step_int))
    return ()


def _default_authorized_request(method: str, url: str, **kwargs):
    from .pocketbase_auth import authorized_request

    return authorized_request(method, url, **kwargs)


def _check_http_response(response: Any, *, resource_label: str) -> Mapping[str, object]:
    status_code = int(getattr(response, "status_code", 200))
    if status_code in (401, 403):
        raise HandoffError(
            "unauthorized",
            f"Not authorized to access {resource_label} with the active Sulu account.",
            details={"status_code": status_code},
        )
    if status_code == 404:
        raise HandoffError(
            "job_not_found",
            f"The requested {resource_label} was not found in this project.",
            details={"status_code": status_code},
        )
    if status_code >= 500:
        raise HandoffError(
            "server_error",
            f"Sulu server error while resolving {resource_label} (HTTP {status_code}).",
            details={"status_code": status_code},
        )
    if status_code >= 400:
        raise HandoffError(
            "invalid_handoff",
            f"Could not resolve {resource_label} (HTTP {status_code}).",
            details={"status_code": status_code},
        )
    payload = response.json()
    if not isinstance(payload, Mapping):
        raise HandoffError("server_error", f"Invalid response payload for {resource_label}.")
    return payload


def _job_candidate_matches(
    candidate: Mapping[str, object],
    job_id: str,
    *,
    allow_missing_id: bool = False,
) -> bool:
    cand_id = str(candidate.get("id") or "").strip()
    cand_queue_id = str(candidate.get("queue_job_id") or "").strip()
    if cand_id or cand_queue_id:
        return cand_id == job_id or cand_queue_id == job_id
    return allow_missing_id


def _extract_job_from_container(
    container: Mapping[str, object],
    job_id: str,
) -> Optional[Mapping[str, object]]:
    job_data = container.get("job_data")
    if isinstance(job_data, Mapping) and _job_candidate_matches(job_data, job_id):
        return job_data
    named = container.get(job_id)
    if isinstance(named, Mapping) and _job_candidate_matches(
        named, job_id, allow_missing_id=True
    ):
        return named
    if _job_candidate_matches(container, job_id):
        return container
    return None


def _extract_job_from_payload(
    payload: Mapping[str, object], job_id: str
) -> Optional[Mapping[str, object]]:
    body = payload.get("body")
    if isinstance(body, Mapping):
        found = _extract_job_from_container(body, job_id)
        if found is not None:
            return found
    data = payload.get("data")
    if isinstance(data, Mapping):
        found = _extract_job_from_container(data, job_id)
        if found is not None:
            return found
    job_data = payload.get("job_data")
    if isinstance(job_data, Mapping) and _job_candidate_matches(job_data, job_id):
        return job_data
    job = payload.get("job")
    if isinstance(job, Mapping) and _job_candidate_matches(
        job, job_id, allow_missing_id=True
    ):
        return job
    if _job_candidate_matches(payload, job_id):
        return payload
    return None


def resolve_handoff_server_side(
    ref: ProductionHandoffRef,
    session: SessionContext,
    *,
    request_fn: Optional[Callable[..., Any]] = None,
) -> ResolvedProductionHandoff:
    """Verify scope and resolve the authorized job + UPD task/revision metadata server-side."""
    profile = verify_handoff_scope(ref, session)
    org_id = safe_identifier(session.organization_id, "organization reference")
    project_id = safe_identifier(session.project_id, "project reference")
    job_id = safe_identifier(ref.job_id, "job reference")

    requester = request_fn or _default_authorized_request
    api_url = profile.api_url.rstrip("/")

    if profile.render_coordinator:
        job_endpoint = f"{api_url}/api/render/v1/browser/jobs/{quote(org_id, safe='')}"
        params: dict[str, object] = {"project_id": project_id, "limit": 200}
    else:
        job_endpoint = f"{api_url}/api/jobs/{quote(org_id, safe='')}/{quote(job_id, safe='')}"
        params = {"project_id": project_id, "view": "addon"}

    # Preserve strict environment URL validation on every outbound request.
    validate_api_url(profile.key, job_endpoint)
    job: Optional[Mapping[str, object]] = None
    seen_cursors: set[str] = set()
    cursor: Optional[str] = None
    pages_fetched = 0
    while pages_fetched < MAX_JOB_LIST_PAGES:
        pages_fetched += 1
        page_params = dict(params)
        if cursor:
            page_params["cursor"] = cursor
        response = requester("GET", job_endpoint, params=page_params)
        payload = _check_http_response(response, resource_label=f"job '{job_id}'")
        job = _extract_job_from_payload(payload, job_id)
        if job is not None or not profile.render_coordinator:
            break
        next_cursor = payload.get("next_cursor")
        if not next_cursor or not isinstance(next_cursor, str) or len(next_cursor) > 4096 or next_cursor in seen_cursors:
            break
        if pages_fetched >= MAX_JOB_LIST_PAGES:
            raise HandoffError(
                "server_error",
                f"Job lookup exceeded the maximum pagination limit ({MAX_JOB_LIST_PAGES} pages).",
                details={
                    "job_id": job_id,
                    "project_id": project_id,
                    "max_pages": MAX_JOB_LIST_PAGES,
                },
            )
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    if job is None:
        raise HandoffError(
            "job_not_found",
            f"Job '{job_id}' was not found in project '{project_id}'.",
            details={"job_id": job_id, "project_id": project_id},
        )

    # Verify server-side project ownership matches the verified session project.
    job_project_ids, job_project_sqids = _extract_job_project_fields(job)
    all_job_project_ids = job_project_ids | job_project_sqids
    if all_job_project_ids and not _server_project_matches_session(
        job_project_ids,
        job_project_sqids,
        session,
    ):
        raise HandoffError(
            "project_mismatch",
            (
                f"Server reported job '{job_id}' belongs to a different project "
                f"({', '.join(sorted(all_job_project_ids))}), not '{session.project_id}'."
            ),
            details={
                "job_project_ids": sorted(all_job_project_ids),
                "active_project_id": session.project_id,
            },
        )

    job_org_id = str(job.get("organization_id") or "").strip()
    if job_org_id and job_org_id != org_id:
        raise HandoffError(
            "project_mismatch",
            f"Server reported job '{job_id}' belongs to another organization.",
            details={"job_organization_id": job_org_id, "active_organization_id": org_id},
        )

    # Extract authoritative UPD task/revision metadata from job payload first.
    prod_task = job.get("production_task") or job.get("productionTask")
    prod_task_map = prod_task if isinstance(prod_task, Mapping) else {}
    task_id = _optional_safe_id(
        prod_task_map.get("task_id")
        or prod_task_map.get("taskId")
        or job.get("production_task_id")
        or job.get("task_id")
        or ref.task_id,
        "task reference",
    )
    element_id = _optional_safe_id(
        prod_task_map.get("element_id")
        or prod_task_map.get("elementId")
        or job.get("production_element_id")
        or job.get("element_id")
        or ref.element_id,
        "element reference",
    )
    revision_id = _optional_safe_revision_id(
        prod_task_map.get("revision_id")
        or prod_task_map.get("revisionId")
        or job.get("production_revision_id")
        or job.get("revision_id")
        or ref.revision_id,
        "revision reference",
    )
    revision_number_raw = (
        prod_task_map.get("revision_number")
        or prod_task_map.get("revisionNumber")
        or job.get("revision_number")
    )
    revision_number = (
        revision_number_raw
        if isinstance(revision_number_raw, int) and not isinstance(revision_number_raw, bool)
        else None
    )

    # Resolve/verify the authorized UPD task revision server-side when task or revision context is present.
    if task_id and revision_id:
        if _is_digest_revision_id(revision_id):
            revision_endpoint = (
                f"{api_url}/api/production/projects/{quote(project_id, safe='')}"
                f"/owners/task/{quote(task_id, safe='')}/description-versions/{quote(revision_id, safe='')}"
            )
            validate_api_url(profile.key, revision_endpoint)
            rev_response = requester("GET", revision_endpoint)
        else:
            revision_endpoint = (
                f"{api_url}/api/production/projects/{quote(project_id, safe='')}"
                f"/tasks/{quote(task_id, safe='')}/revisions/{quote(revision_id, safe='')}"
            )
            validate_api_url(profile.key, revision_endpoint)
            rev_response = requester("GET", revision_endpoint, params={"job_id": job_id})
        rev_payload = _check_http_response(
            rev_response,
            resource_label=f"task revision '{revision_id}'",
        )
        rev_project_ids = _project_id_set(
            rev_payload.get("project_id"),
            rev_payload.get("projectId"),
        )
        rev_project_sqids = _project_id_set(
            rev_payload.get("project_sqid"),
            rev_payload.get("projectSqid"),
        )
        all_rev_project_ids = rev_project_ids | rev_project_sqids
        if all_rev_project_ids and not _server_project_matches_session(
            rev_project_ids,
            rev_project_sqids,
            session,
        ):
            raise HandoffError(
                "project_mismatch",
                f"Task revision '{revision_id}' belongs to another project.",
                details={"revision_project_ids": sorted(all_rev_project_ids)},
            )
        rev_owner = rev_payload.get("owner")
        rev_owner_map = rev_owner if isinstance(rev_owner, Mapping) else {}
        rev_owner_kind = str(rev_owner_map.get("kind") or "").strip()
        if rev_owner_kind and rev_owner_kind != "task":
            raise HandoffError(
                "invalid_handoff",
                f"Revision '{revision_id}' does not belong to task '{task_id}'.",
            )
        rev_task = _optional_safe_id(
            rev_payload.get("task_id")
            or rev_payload.get("taskId")
            or rev_owner_map.get("id"),
            "task reference",
        )
        if rev_task and rev_task != task_id:
            raise HandoffError(
                "invalid_handoff",
                f"Revision '{revision_id}' does not belong to task '{task_id}'.",
            )
        rev_version = rev_payload.get("version")
        rev_version_map = rev_version if isinstance(rev_version, Mapping) else {}
        reported_rev_id = _optional_safe_revision_id(
            rev_payload.get("id") or rev_version_map.get("digest"),
            "revision reference",
        )
        if reported_rev_id and reported_rev_id != revision_id:
            raise HandoffError(
                "invalid_handoff",
                f"Server reported revision '{reported_rev_id}', expected '{revision_id}'.",
            )
        rev_element = _optional_safe_id(
            rev_payload.get("element_id") or rev_payload.get("elementId"),
            "element reference",
        )
        if rev_element:
            element_id = rev_element
        rev_number_raw = (
            rev_payload.get("revision_number")
            if rev_payload.get("revision_number") is not None
            else rev_version_map.get("number")
        )
        if isinstance(rev_number_raw, int) and not isinstance(rev_number_raw, bool):
            revision_number = int(rev_number_raw)

    resolved_project_sqid = (
        str(session.project_sqid or "").strip()
        or str(job.get("project_sqid") or "").strip()
        or str(ref.project_sqid or "").strip()
        or project_id
    )
    canonical_job_url = job_page_url(profile.key, resolved_project_sqid, job_id)
    if not url_uses_origin(canonical_job_url, profile.web_url):
        raise HandoffError(
            "environment_mismatch",
            "Resolved job page URL does not match the active Sulu environment.",
        )

    expected_frames = _extract_expected_frames(job)
    target_frame = ref.frame
    if target_frame is None:
        raw_review_frame = (
            prod_task_map.get("review_frame")
            if prod_task_map.get("review_frame") is not None
            else job.get("review_frame")
        )
        if isinstance(raw_review_frame, int) and not isinstance(raw_review_frame, bool):
            target_frame = raw_review_frame

    finished_tasks = job.get("finished_tasks")
    if finished_tasks is None and isinstance(job.get("tasks"), Mapping):
        finished_tasks = job["tasks"].get("finished")
    output_count = job.get("output_count")
    server_has_outputs = True
    if isinstance(output_count, int) and not isinstance(output_count, bool):
        server_has_outputs = output_count > 0
    elif isinstance(finished_tasks, int) and not isinstance(finished_tasks, bool):
        server_has_outputs = finished_tasks > 0

    job_name = str(job.get("name") or f"job_{job_id}").strip() or f"job_{job_id}"
    job_status = str(job.get("status") or job.get("effective_status") or "unknown").strip()

    return ResolvedProductionHandoff(
        ref=ref,
        environment=profile.key,
        account_id=session.account_id,
        organization_id=org_id,
        project_id=project_id,
        project_sqid=resolved_project_sqid,
        job_id=job_id,
        job_name=job_name,
        job_status=job_status,
        job_url=canonical_job_url,
        task_id=task_id,
        element_id=element_id,
        revision_id=revision_id,
        revision_number=revision_number,
        target_frame=target_frame,
        expected_frames=expected_frames,
        server_has_outputs=server_has_outputs,
        raw_job=dict(job),
    )


def extract_frame_number_from_output(output: Output) -> Optional[int]:
    """Extract a frame number from an output filename stem (e.g. frame_0042.png -> 42)."""
    stem = PurePosixPath(output.logical_path).stem
    match = _FRAME_NUMBER_RE.search(stem)
    if not match:
        return None
    raw_digits = match.group(1) or match.group(2) or match.group(3)
    if raw_digits is None:
        return None
    try:
        return int(raw_digits)
    except ValueError:
        return None


class _ReceiptFileError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _is_symlink_or_junction(path: Path, info: os.stat_result) -> bool:
    junction = getattr(os.path, "isjunction", None)
    return stat.S_ISLNK(info.st_mode) or bool(junction and junction(path))


def _inspect_receipt_file(path: Path) -> tuple[str, Optional[os.stat_result]]:
    """Inspect a receipt or sidecar file with lstat before opening or reading."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ("missing", None)
    except OSError:
        return ("unreadable", None)
    if _is_symlink_or_junction(path, info) or not stat.S_ISREG(info.st_mode):
        return ("unsafe", info)
    return ("regular", info)


def _read_bounded_regular_file(path: Path, limit: int) -> bytes:
    """Read a regular non-symlink file after lstat + size check, bounded to limit bytes."""
    try:
        info = os.lstat(path)
    except OSError:
        raise _ReceiptFileError("unreadable") from None
    if _is_symlink_or_junction(path, info) or not stat.S_ISREG(info.st_mode):
        raise _ReceiptFileError("unsafe")
    if info.st_size > limit:
        raise _ReceiptFileError("too_large")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
            raise _ReceiptFileError("unsafe") from None
        raise _ReceiptFileError("unreadable") from None

    try:
        stream = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        raise _ReceiptFileError("unreadable") from None

    try:
        with stream:
            finfo = os.fstat(stream.fileno())
            if not stat.S_ISREG(finfo.st_mode):
                raise _ReceiptFileError("unsafe")
            if finfo.st_size > limit:
                raise _ReceiptFileError("too_large")
            data = stream.read(limit + 1)
    except _ReceiptFileError:
        raise
    except OSError:
        raise _ReceiptFileError("unreadable") from None

    if len(data) > limit:
        raise _ReceiptFileError("too_large")
    return data


def _find_partial_temp_files(root: Path) -> tuple[str, ...]:
    partials: list[str] = []
    seen = 0
    pending = [root]
    while pending and seen <= MAX_ENTRIES:
        folder = pending.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    seen += 1
                    if seen > MAX_ENTRIES:
                        break
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    entry_path = Path(entry.path)
                    if _is_symlink_or_junction(entry_path, info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(entry_path)
                    elif stat.S_ISREG(info.st_mode) and entry.name.casefold().startswith(".sulu-download-"):
                        partials.append(entry_path.relative_to(root).as_posix())
        except OSError:
            continue
    partials.sort()
    return tuple(partials)


def _inspect_coordinator_incomplete_state(
    root: Path,
    organization_id: str,
    job_id: str,
) -> tuple[str, tuple[str, ...]]:
    """Read-only inspection of coordinator receipts to detect interrupted downloads without mutating files."""
    sidecar_kinds: dict[str, str] = {}
    for name in _RECEIPT_SIDECARS:
        kind, _info = _inspect_receipt_file(root / name)
        if kind == "unsafe":
            return ("unsafe", (name,))
        if kind == "unreadable":
            return ("interrupted", (name,))
        sidecar_kinds[name] = kind

    busy = [name for name in _BUSY_MARKERS if sidecar_kinds[name] == "regular"]
    has_state = sidecar_kinds[_STATE_FILE] == "regular"
    has_db = sidecar_kinds[_DATABASE_FILE] == "regular"
    has_lock = sidecar_kinds[_LOCK_FILE] == "regular"
    if not has_state and not has_db and not has_lock and not busy:
        return ("none", ())

    state_path = root / _STATE_FILE
    db_path = root / _DATABASE_FILE

    if has_state:
        try:
            raw_state = _read_bounded_regular_file(state_path, MAX_STATE_BYTES)
        except _ReceiptFileError as exc:
            if exc.code in {"unsafe", "too_large"}:
                return (exc.code, (_STATE_FILE,))
            return ("interrupted", (_STATE_FILE,))
        try:
            state = json.loads(raw_state.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return ("corrupt", (_STATE_FILE,))
        if (
            not isinstance(state, dict)
            or state.get("format") != STATE_FORMAT
            or set(state) != {"organization_id", "job_id", "format"}
        ):
            return ("corrupt", (_STATE_FILE,))
        if (
            state.get("organization_id") != organization_id
            or state.get("job_id") != job_id
        ):
            return ("wrong_job", ())

    if busy or (has_state != has_db) or (has_lock and not has_state and not has_db):
        markers = busy or (
            [_STATE_FILE]
            if has_state
            else [_DATABASE_FILE]
            if has_db
            else [_LOCK_FILE]
        )
        return ("interrupted", tuple(sorted(markers)))

    try:
        raw_db_bytes = _read_bounded_regular_file(db_path, MAX_DATABASE_BYTES)
    except _ReceiptFileError as exc:
        if exc.code in {"unsafe", "too_large"}:
            return (exc.code, (_DATABASE_FILE,))
        return ("interrupted", (_DATABASE_FILE,))

    try:
        raw_db = bytearray(raw_db_bytes)
        if len(raw_db) < 100 or len(raw_db) > MAX_DATABASE_BYTES or not raw_db.startswith(b"SQLite format 3\x00"):
            return ("corrupt", (_DATABASE_FILE,))
        if raw_db[18] == 2 and raw_db[19] == 2:
            raw_db[18] = raw_db[19] = 1
        mem = sqlite3.connect(":memory:")
        try:
            mem.deserialize(bytes(raw_db))
            if mem.execute("PRAGMA quick_check").fetchone() != ("ok",):
                return ("corrupt", (_DATABASE_FILE,))
            rows = mem.execute("SELECT identity, receipt FROM outputs LIMIT ?", (MAX_ENTRIES + 1,)).fetchall()
        finally:
            mem.close()
    except (OSError, sqlite3.Error):
        return ("interrupted", (_DATABASE_FILE,))

    if len(rows) > MAX_ENTRIES:
        return ("too_large", (_DATABASE_FILE,))

    incomplete: list[str] = []
    for identity, raw_entry in rows:
        if not isinstance(identity, str) or not isinstance(raw_entry, str) or len(raw_entry) > MAX_STATE_BYTES:
            return ("corrupt", (_DATABASE_FILE,))
        try:
            entry = json.loads(raw_entry)
        except ValueError:
            return ("corrupt", (_DATABASE_FILE,))
        if not isinstance(entry, dict):
            return ("corrupt", (_DATABASE_FILE,))
        layout = entry.get("layout")
        logical = entry.get("relative_path")
        generation = entry.get("generation")
        local_path = entry.get("local_path")
        size = entry.get("size")
        offset = entry.get("offset")
        complete = entry.get("complete", False)
        sha256_hex = entry.get("sha256")
        if (
            not isinstance(layout, str)
            or not isinstance(logical, str)
            or not isinstance(generation, str)
            or not isinstance(local_path, str)
            or type(size) is not int
            or type(offset) is not int
            or not (0 <= offset <= size)
            or not isinstance(sha256_hex, str)
            or type(complete) is not bool
            or (complete and offset != size)
        ):
            return ("corrupt", (_DATABASE_FILE,))
        if not complete or offset < size:
            incomplete.append(logical or local_path or _DATABASE_FILE)
    if incomplete:
        return ("interrupted", tuple(sorted(set(incomplete))))
    return ("complete", ())


def inspect_handoff_download(
    resolved: ResolvedProductionHandoff,
    download_root: str,
) -> LocalFrameResolution:
    """Inspect local outputs for a resolved handoff without modifying or deleting partial files."""
    try:
        job_dir = job_directory(download_root, resolved.job_name, resolved.job_id)
    except LocalOutputError as exc:
        if exc.code == "unsafe_path":
            return LocalFrameResolution(
                status="unsafe_path",
                job_dir="",
                target_frame=resolved.target_frame,
                resolved_path=None,
                available_frames=(),
                resumable=False,
                partial_files=(),
                message="Download path is unsafe. Choose a local folder without symlinks or traversal.",
            )
        return LocalFrameResolution(
            status="missing_output",
            job_dir="",
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=True,
            partial_files=(),
            message="Choose a valid local download folder and run Download job output first.",
        )

    root = Path(job_dir)
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        message = (
            "No outputs have finished on the server for this job yet."
            if not resolved.server_has_outputs
            else "Job outputs have not been downloaded locally yet. Choose Download job output."
        )
        return LocalFrameResolution(
            status="missing_output",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=resolved.server_has_outputs,
            partial_files=(),
            message=message,
        )
    except OSError:
        return LocalFrameResolution(
            status="missing_output",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=True,
            partial_files=(),
            message="Download folder could not be read. Check the download path.",
        )

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return LocalFrameResolution(
            status="unsafe_path",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=False,
            partial_files=(),
            message="Download folder must be a real directory, not a symbolic link.",
        )

    # Check read-only for interrupted downloads (both legacy .sulu-download-* temp files and coordinator receipts).
    coord_state, coord_partials = _inspect_coordinator_incomplete_state(
        root,
        resolved.organization_id,
        resolved.job_id,
    )
    if coord_state == "unsafe":
        return LocalFrameResolution(
            status="unsafe_path",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=False,
            partial_files=(),
            message="Download folder contains an unsafe receipt file or symbolic link.",
        )
    if coord_state == "too_large":
        target_name = coord_partials[0] if coord_partials else _DATABASE_FILE
        return LocalFrameResolution(
            status="unsafe_path",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=False,
            partial_files=(),
            message=f"Download receipt '{target_name}' exceeds the safe size limit.",
        )
    if coord_state == "wrong_job":
        return LocalFrameResolution(
            status="wrong_job",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=False,
            partial_files=(),
            message="This download folder belongs to another job. Choose a separate download folder.",
        )

    partial_temps = _find_partial_temp_files(root)
    all_partials = tuple(sorted(set((*partial_temps, *coord_partials))))
    if partial_temps or coord_state == "interrupted":
        return LocalFrameResolution(
            status="interrupted_download",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=True,
            partial_files=all_partials,
            message=(
                "Download was interrupted with partial files preserved safely on disk. "
                "Run Download job output to resume without corrupting existing files."
            ),
        )

    try:
        listing: Listing = list_outputs(
            job_dir,
            organization_id=resolved.organization_id,
            job_id=resolved.job_id,
            limit=MAX_ENTRIES,
        )
    except LocalOutputError as exc:
        if exc.code == "not_ready":
            return LocalFrameResolution(
                status="interrupted_download",
                job_dir=job_dir,
                target_frame=resolved.target_frame,
                resolved_path=None,
                available_frames=(),
                resumable=True,
                partial_files=all_partials,
                message="Download is still in progress or was interrupted. Resume Download job output first.",
            )
        if exc.code == "other_job":
            return LocalFrameResolution(
                status="wrong_job",
                job_dir=job_dir,
                target_frame=resolved.target_frame,
                resolved_path=None,
                available_frames=(),
                resumable=False,
                partial_files=(),
                message="This download folder belongs to another job. Choose a separate download folder.",
            )
        if exc.code == "unsafe_path":
            return LocalFrameResolution(
                status="unsafe_path",
                job_dir=job_dir,
                target_frame=resolved.target_frame,
                resolved_path=None,
                available_frames=(),
                resumable=False,
                partial_files=(),
                message="Download folder contains an unsafe path or symlink.",
            )
        return LocalFrameResolution(
            status="missing_output",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=True,
            partial_files=(),
            message=f"Could not read completed outputs ({exc.code}). Re-run Download job output.",
        )

    if not listing.outputs:
        detail = (
            "Server reports no rendered outputs for this job yet."
            if not resolved.server_has_outputs
            else (
                "Some completed download files are missing or changed on disk. Re-run Download job output."
                if listing.skipped > 0
                else "No completed image outputs found in the download folder yet."
            )
        )
        return LocalFrameResolution(
            status="missing_output",
            job_dir=job_dir,
            target_frame=resolved.target_frame,
            resolved_path=None,
            available_frames=(),
            resumable=resolved.server_has_outputs,
            partial_files=(),
            message=detail,
        )

    by_frame: dict[int, list[Output]] = {}
    for item in listing.outputs:
        frame_num = extract_frame_number_from_output(item)
        if frame_num is not None:
            by_frame.setdefault(frame_num, []).append(item)
    available_frames = tuple(sorted(by_frame.keys()))

    chosen_output: Optional[Output] = None
    chosen_frame = resolved.target_frame
    if resolved.target_frame is not None:
        matches = by_frame.get(resolved.target_frame) or []
        if not matches:
            avail_text = (
                f" Available frames: {', '.join(str(f) for f in available_frames[:8])}."
                if available_frames
                else ""
            )
            return LocalFrameResolution(
                status="missing_output",
                job_dir=job_dir,
                target_frame=resolved.target_frame,
                resolved_path=None,
                available_frames=available_frames,
                resumable=True,
                partial_files=(),
                message=f"Frame {resolved.target_frame} is missing from downloaded outputs.{avail_text}",
            )
        chosen_output = matches[0]
    else:
        chosen_output = listing.outputs[0]
        chosen_frame = extract_frame_number_from_output(chosen_output)

    try:
        verified_path = verify_output(job_dir, listing, chosen_output)
    except LocalOutputError as exc:
        if exc.code == "not_ready":
            return LocalFrameResolution(
                status="interrupted_download",
                job_dir=job_dir,
                target_frame=chosen_frame,
                resolved_path=None,
                available_frames=available_frames,
                resumable=True,
                partial_files=(chosen_output.local_path,),
                message="Target frame file is incomplete or still writing. Resume Download job output.",
            )
        if exc.code == "unsafe_path":
            return LocalFrameResolution(
                status="unsafe_path",
                job_dir=job_dir,
                target_frame=chosen_frame,
                resolved_path=None,
                available_frames=available_frames,
                resumable=False,
                partial_files=(),
                message="Target frame path failed safety verification.",
            )
        return LocalFrameResolution(
            status="missing_output",
            job_dir=job_dir,
            target_frame=chosen_frame,
            resolved_path=None,
            available_frames=available_frames,
            resumable=True,
            partial_files=(),
            message=f"Target frame failed verification ({exc.code}). Re-run Download job output.",
        )

    frame_desc = f"Frame {chosen_frame}" if chosen_frame is not None else chosen_output.label
    return LocalFrameResolution(
        status="ready",
        job_dir=job_dir,
        target_frame=chosen_frame,
        resolved_path=verified_path,
        available_frames=available_frames,
        resumable=False,
        partial_files=(),
        message=f"Ready to open {frame_desc} ({chosen_output.label}).",
        verified_output=chosen_output,
    )


def return_to_frame_in_scene(
    scene: Any,
    resolution: LocalFrameResolution,
) -> tuple[bool, Optional[int], str]:
    """Restore Blender's active timeline to the verified handoff target frame."""
    if resolution.status != "ready" or not resolution.resolved_path:
        return (False, None, resolution.message)
    target = resolution.target_frame
    if target is not None and scene is not None:
        frame_set = getattr(scene, "frame_set", None)
        if callable(frame_set):
            frame_set(target)
        elif hasattr(scene, "frame_current"):
            scene.frame_current = target
    return (True, target, resolution.message)


def handoff_auth_scope(
    environment: str,
    generation: int,
    *,
    account_id: str = "",
    token: str = "",
) -> HandoffAuthScope:
    """Build a non-secret runtime scope key (never stores the raw bearer token)."""
    clean_env = str(environment or "").strip().lower()
    clean_account = str(account_id or "").strip() or extract_account_id_from_jwt(token)
    clean_token = str(token or "").strip()
    token_digest = (
        hashlib.sha256(clean_token.encode("utf-8")).hexdigest()
        if clean_token
        else ""
    )
    return (clean_env, int(generation), clean_account, token_digest)


def handoff_auth_scope_from_storage() -> HandoffAuthScope:
    """Build the active non-secret runtime scope key from Storage."""
    from .storage import Storage

    environment, generation, token, _token_time = Storage.auth_context()
    account_id = str(Storage.data.get("user_id") or "").strip()
    return handoff_auth_scope(
        environment,
        generation,
        account_id=account_id,
        token=token,
    )


def session_context_from_storage(selected_project_id: Optional[str] = None) -> SessionContext:
    """Build a verified SessionContext from the add-on's active Storage state without storing raw tokens."""
    from .storage import Storage

    environment, _generation, token, _token_time = Storage.auth_context()
    account_id = (
        str(Storage.data.get("user_id") or "").strip()
        or extract_account_id_from_jwt(token)
    )
    projects = tuple(
        item for item in (Storage.data.get("projects") or []) if isinstance(item, Mapping)
    )
    project_id = str(selected_project_id or Storage.data.get("project_id") or "").strip()
    active_project = next(
        (
            item
            for item in projects
            if str(item.get("id") or "").strip() == project_id
            or str(item.get("sqid") or "").strip() == project_id
        ),
        None,
    )
    project_sqid = str((active_project or {}).get("sqid") or "").strip()
    org_id = str(
        (active_project or {}).get("organization_id")
        or Storage.data.get("org_id")
        or ""
    ).strip()
    return SessionContext(
        environment=environment,
        account_id=account_id,
        project_id=str((active_project or {}).get("id") or project_id),
        organization_id=org_id,
        project_sqid=project_sqid,
        projects=projects,
    )


def get_handoff_runtime_snapshot(auth_scope: HandoffAuthScope) -> Optional[HandoffRuntimeSnapshot]:
    """Return the active handoff snapshot only while the exact auth scope still matches."""
    global _runtime_snapshot
    if _runtime_snapshot is None:
        return None
    if _runtime_snapshot.auth_scope != auth_scope:
        _runtime_snapshot = None
        return None
    return _runtime_snapshot


def set_handoff_runtime_result(
    auth_scope: HandoffAuthScope,
    resolved: ResolvedProductionHandoff,
    local_status: LocalFrameResolution,
) -> HandoffRuntimeSnapshot:
    global _runtime_snapshot
    _runtime_snapshot = HandoffRuntimeSnapshot(
        auth_scope=auth_scope,
        resolved=resolved,
        local_status=local_status,
    )
    return _runtime_snapshot


def set_handoff_runtime_error(
    auth_scope: HandoffAuthScope,
    code: str,
    message: str,
) -> HandoffRuntimeSnapshot:
    global _runtime_snapshot
    _runtime_snapshot = HandoffRuntimeSnapshot(
        auth_scope=auth_scope,
        error_code=code,
        error_message=message,
    )
    return _runtime_snapshot


def clear_handoff_runtime_state() -> None:
    global _runtime_snapshot
    _runtime_snapshot = None

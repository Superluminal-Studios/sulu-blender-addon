"""Selective file-door publish of a saved scene and its external images."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
import time
from urllib.parse import quote
from uuid import UUID, uuid4

import requests
from urllib3.exceptions import InvalidHeader
from urllib3.util.retry import Retry

from .build_info import BUILD_CHANNEL
from .environment import profile_for_environment, safe_identifier


# Resolve Blender's config path on import, before publishing in a worker.
try:
    from bpy import utils as bpy_utils
    _BLENDER_CONFIG = bpy_utils.user_resource("CONFIG", path="sulu-publish", create=True)
except (ImportError, OSError, RuntimeError):
    _BLENDER_CONFIG = None


def loopback_api(url):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", url)
    if BUILD_CHANNEL == "development" and match and int(match[1]) <= 65535:
        return url
    return None


_DEV_OVERRIDE = os.environ.get("SULU_PUBLISH_DEV_API")
LOCAL_API = loopback_api(_DEV_OVERRIDE or "")


def relative_path(path):
    path = path.replace("\\", "/")
    if (any(part in ("", ".", "..", ".sulu") for part in path.split("/"))
            or ":" in path or "%" in path or not path.isprintable()):
        raise ValueError("Choose an ordinary relative path inside the production")
    return path


def selected_files(scene, images, directory, texture_paths):
    """Resolve only explicitly selected, unpacked // images beside this .blend."""
    scene = Path(scene)
    if scene.suffix.lower() != ".blend":
        raise ValueError("Save the scene as a .blend before publishing")
    prefix = relative_path(directory) + "/" if directory else ""
    root = scene.parent.resolve(strict=True)
    linked = {
        image.filepath[2:].replace("\\", "/")
        for image in images
        if image.source == "FILE" and not image.packed_file and not image.library
        and image.filepath.startswith("//")
    }
    names = [relative_path(scene.name)]
    for line in texture_paths.splitlines():
        name = relative_path(line)
        if name not in linked or name in names:
            raise ValueError(f"Select a unique external image linked by the scene: {name}")
        names.append(name)
    files = []
    for name in names:
        source = (root / name).resolve(strict=True)
        if not source.is_relative_to(root):
            raise ValueError(f"File must be inside the saved scene folder: {name}")
        identity = source.stat(follow_symlinks=False)
        if not stat.S_ISREG(identity.st_mode):
            raise ValueError(f"Select a regular file: {name}")
        files.append((prefix + name, source, identity))
    return files


def _open_readonly(path, flags):
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _selection(files, request=None):
    selection = []
    for path, source, identity in files:
        with open(source, "rb", opener=_open_readonly) as stream:
            # A save or symlink swap must not substitute a different file.
            if not os.path.samestat(identity, os.fstat(stream.fileno())):
                raise ValueError(f"File changed since selection: {path}")
            if request is None:
                digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            else:
                saved = request("PUT", "/workspace/saves/" + quote(path), (204,), data=stream)
                digest = saved.headers["X-Sulu-Save-Digest"]
        selection.append({"path": path, "digest": digest})
    return selection


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _pending_dir():
    if _BLENDER_CONFIG:
        directory = Path(_BLENDER_CONFIG)
    else:
        directory = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "sulu-publish"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Unsafe pending publish directory")
    directory.chmod(0o700)
    return directory


def _pending(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Unsafe pending publish file")
    with open(path, "rb", opener=_open_readonly) as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("Pending publish file changed")
        try:
            record = json.loads(stream.read(256))
            change_id = str(UUID(record["change_id"]))
            datetime.strptime(record["at"], "%Y-%m-%dT%H:%M:%SZ")
            return change_id, record["at"]
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("Invalid pending publish record") from None


def _active_id(workspace):
    return workspace.get("change_id") if workspace.get("state") in ("queued", "checking", "unavailable") else None


def _marker(directory, key, files, request, active_id):
    message = "Publish " + files[0][0]

    def record_path(selection):
        return directory / f"{key}-{_fingerprint([message, selection])}.json"

    records = directory.glob(f"{key}-*.json")
    if active_id is None:
        # A historical receipt can report success even after another commit replaced it.
        for path in records:
            path.unlink(missing_ok=True)
    elif any(records):
        # Re-saving even identical bytes changes the workspace's save marks.
        # A replay would settle the original capture and leave those saves behind.
        selection = _selection(files)
        path = record_path(selection)
        pending = _pending(path)
        if pending and pending[0] == active_id:
            change_id, at = pending
            return path, dict(change_id=change_id, at=at, message=message, selection=selection)

    selection = _selection(files, request)
    path = record_path(selection)
    change_id = str(uuid4())
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Save only replay metadata, never credentials, paths or workspace secrets.
    temp = NamedTemporaryFile(dir=path.parent, mode="w", delete=False)
    try:
        with temp:
            json.dump(dict(change_id=change_id, at=at), temp)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)
    return path, dict(change_id=change_id, at=at, message=message, selection=selection)


def _terminal_conflict(request, result, change_id):
    try:
        if result.json().get("state") == "refused":
            return True
    except (ValueError, AttributeError):
        pass
    # A generic 409 can follow a durable capture if validation went offline.
    try:
        workspace = request("GET", "/workspaces/status", (200,)).json()
    except (RuntimeError, ValueError):
        return False
    return isinstance(workspace, dict) and _active_id(workspace) != change_id


def _submit(request, marker, pending):
    failures = 0
    delay = 0
    for _ in range(40):
        if delay:
            time.sleep(delay)
        result = request("POST", "/workspace/publish", (200, 202, 409, 503), retryable=True, json=marker)
        code = result.status_code if result is not None else None
        if code == 409:
            if _terminal_conflict(request, result, marker["change_id"]):
                pending.unlink(missing_ok=True)
                raise RuntimeError("POST /workspace/publish failed (HTTP 409)")
            raise RuntimeError("Publish unconfirmed (HTTP 409). Click Publish again with the same saved files to resume.")
        if code == 200:
            if result.json().get("state") not in ("committed", "noop"):
                raise RuntimeError("Scene publish did not commit")
            pending.unlink(missing_ok=True)
            return
        if code == 202:
            delay = 0.2
            continue
        if failures == 3:
            break
        delay = 0.2 * 2 ** failures
        failures += 1
        raw = result.headers.get("Retry-After") if result is not None else None
        if raw:
            try:
                delay = Retry().parse_retry_after(raw)
            except (InvalidHeader, ValueError, OverflowError):
                continue
            if delay > 5:
                break
    raise RuntimeError("Publish unconfirmed. Click Publish again with the same saved files to resume.")


def publish(project_id, files, auth_context):
    if _DEV_OVERRIDE is not None:
        api = LOCAL_API
        if not api:
            raise ValueError("Local publishing requires a development build and http://127.0.0.1:<port>")
        token = os.environ.get("SULU_PUBLISH_DEV_TOKEN")
    else:
        environment, _, token, _ = auth_context
        api = profile_for_environment(environment).api_url
    if not token:
        raise ValueError("Sign in before publishing")
    project = api + "/api/production/projects/" + safe_identifier(project_id, "project ID")
    with requests.Session() as session:
        session.trust_env = False
        session.headers["Authorization"] = token

        def request(method, path, expected, *, retryable=False, **kwargs):
            try:
                response = session.request(method, project + path, timeout=30,
                                           allow_redirects=False, **kwargs)
            except requests.RequestException:
                if retryable:
                    return None
                raise RuntimeError(f"Could not reach the production file door for {path}") from None
            if response.status_code not in expected:
                raise RuntimeError(f"{method} {path} failed (HTTP {response.status_code})")
            return response

        # Minting an existing workspace rotates the mounted Sulu Drive secret.
        status = request("GET", "/workspaces/status", (200, 404))
        if status.status_code == 404:
            status = request("POST", "/workspaces", (201,), json={})
        workspace = status.json()
        key = _fingerprint([project, workspace["actor"]["id"], str(files[0][1])])
        pending, marker = _marker(_pending_dir(), key, files, request, _active_id(workspace))
        _submit(request, marker, pending)

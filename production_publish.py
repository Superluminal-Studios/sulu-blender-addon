"""Selective file-door publish of a saved scene and its external images."""

from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import quote
from uuid import uuid4

import requests

from .build_info import BUILD_CHANNEL
from .environment import profile_for_environment, safe_identifier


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

        def request(method, path, expected, **kwargs):
            try:
                response = session.request(method, project + path, timeout=30,
                                           allow_redirects=False, **kwargs)
            except requests.RequestException:
                raise RuntimeError(f"Could not reach the production file door for {path}") from None
            if response.status_code not in expected:
                raise RuntimeError(f"{method} {path} failed (HTTP {response.status_code})")
            return response

        # Minting an existing workspace rotates the mounted Sulu Drive secret.
        status = request("GET", "/workspaces/status", (200, 404))
        if status.status_code == 404:
            request("POST", "/workspaces", (201,), json={})
        selection = []
        for path, source, identity in files:
            with source.open("rb") as stream:
                # A save or symlink swap during the network round trip must not
                # substitute a different file for the one selected in Blender.
                if not os.path.samestat(identity, os.fstat(stream.fileno())):
                    raise ValueError(f"File changed since selection: {path}")
                saved = request("PUT", "/workspace/saves/" + quote(path), (204,), data=stream)
            selection.append({"path": path, "digest": saved.headers["X-Sulu-Save-Digest"]})

        # Task scope uses an ordered selection, never the whole workspace.
        marker = {
            "change_id": str(uuid4()),
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "message": "Publish " + files[0][0],
            "selection": selection,
        }
        for _ in range(40):
            result = request("POST", "/workspace/publish", (200, 202), json=marker)
            if result.status_code == 200:
                if result.json().get("state") not in ("committed", "noop"):
                    raise RuntimeError("Scene publish did not commit")
                return
            time.sleep(0.2)
        raise RuntimeError("Publish is still pending. Check the workspace before retrying.")

# sulu-blender-addon

Blender add-on that submits render jobs to Sulu and downloads results; vendors Blender Asset Tracer for packing.

## Commands

```bash
python -m compileall .
python -m pytest
```

UI, submit/download, packing or release changes also need a manual Blender smoke
pass of the changed path: no UI freeze, no secret in the logs.

## Rules that bite

- Never print `Storage.data["user_token"]`, `user_key`, R2/S3 credentials,
  `Auth-Token` or `session.json`.
- No network calls, heavy scans or packing inside `Panel.draw()`.
- Background threads hand results back through safe handoff and never touch `bpy` objects.
- Submit/download workers run in isolated processes under Blender's Python and must
  accept old handoff JSON; new handoff fields are optional.
- Render input bytes go directly from the workstation to the project's storage with
  rclone. Sulu APIs authenticate, issue scoped storage credentials and register jobs.
  Never proxy render input bytes unless the user authorizes that exact architecture.
- ZIP stays portable and self-contained; PROJECT stays project-root based. A change to
  off-drive dependency behaviour updates the UI warnings too.

# Sulu Blender Add-on

> **Secret source:** In the Sulu superrepo checkout, resolve real credentials
> through `../.secrets/SECRETS_INDEX.md` and verify them with the superrepo
> secret audit. This README documents variable names and runtime destinations
> only; never source the add-on from `.secrets/discovered/` evidence.

## Role in Sulu System

| Field | Value |
|---|---|
| Primary role | Blender-side client for auth, project selection, render submission, and output download |
| Owns | Blender UI panels/operators, local session cache, project-context resolution, local BAT packing, direct rclone submission uploads, and submit/download worker handoff |
| Does not own | Backend auth/org truth, farm scheduling, render execution, object persistence, long-lived storage credentials, or marketplace asset/extension delivery |
| Primary runtime location | Artist workstations running Blender |

Marketplace assets use Blender's native online asset libraries, and marketplace
extensions use Blender's native extension repositories. This render-farm add-on
does not register marketplace file handlers, redeem asset tickets, or install
marketplace assets or extensions.

Atlas: <https://github.com/Superluminal-Studios/sulu-super-repo/blob/main/docs/atlas/README.md>
Long-form add-on docs: <https://github.com/Superluminal-Studios/sulu-super-repo/tree/main/docs/repos/sulu-blender-addon/>
Atlas leaf pack: <https://github.com/Superluminal-Studios/sulu-super-repo/tree/main/docs/atlas/leaf-packs/sulu-blender-addon/>

## Upstream and Downstream Dependencies

| Direction | System | Contract |
|---|---|---|
| Upstream | `sulu-backend` | account auth, project discovery, project-scoped temporary storage access, job registration, pure browser job snapshots, and generation-bound output downloads |
| Upstream | Render coordinator behind `sulu-backend` | read/control operations and generation-bound output catalogs; add-on submission bytes do not traverse it |
| Indirect | Queue manager and Cloudflare R2 | scheduling remains behind the existing job-registration API; submission payloads go directly to R2 with rclone and never expose queue-admin access |
| Downstream | Blender users | sign-in, project selection, submit, and download flows |
| Downstream | Render farm workers | uploaded scene packages, manifests, and add-on bundles |

## Internal Architecture

```mermaid
flowchart LR
  Artist[Blender user] --> UI[panels.py + operators.py]
  UI --> Prefs[preferences.py + properties.py]
  UI --> Session[storage.py]
  Prefs --> Context[utils/project_context.py]

  UI --> SubmitOp[transfers/submit/submit_operator.py]
  SubmitOp --> SubmitWorker[transfers/submit/submit_worker.py]
  SubmitWorker -->|temporary project credentials| Backend[sulu-backend]
  SubmitWorker -->|direct rclone upload| R2[(Cloudflare R2)]
  SubmitWorker -->|job metadata only| Register[/api/farm/{organization_id}/jobs]
  Register --> Backend
  Backend --> Queue[Queue manager]

  UI --> DownloadOp[transfers/download/download_operator.py]
  DownloadOp --> DownloadWorker[transfers/download/download_worker.py]
  DownloadWorker -->|authorized discovery and coordinator transfer| Backend
  DownloadWorker -->|signed source URL| R2
  Backend -->|generation-bound read| R2
```

The farm version selector loads enabled, deployed records from PocketBase's
`blender_versions` collection at startup, login and project refresh. Labels,
availability and worker values come from the database. A failed catalog fetch
clears the choices, displays a refresh error and blocks submission until the
catalog is available again.

## Account security

At sign-in and session refresh, Blender sends Sulu a fingerprint derived locally
from the Windows MachineGuid, macOS platform UUID, or Linux machine ID. The
add-on hashes that ID with a Sulu-specific prefix before sending it. Sulu stores
the fingerprint with the account to enforce bans across sign-ins. Reinstalling
the operating system or cloning a machine image can change or duplicate this ID.

## Add-on updates

Packaged releases check GitHub's latest stable release in the background at
startup and every six hours. An update notice and **Update add-on** button
appear at the top of the Superluminal Render panel, including before sign-in.
The download is checked against GitHub's asset size and SHA-256, package
version, Blender minimum version and service environment before installation.

After downloading, **Restart Blender to update** opens a confirmation with
**Save changes**, **Discard unsaved changes** and **Cancel**. Saving an untitled
scene requires a new absolute `.blend` path; existing files must be overwritten
through Blender's normal Save As confirmation first. Save failures keep Blender
open. Finish local transfers and renders before restarting.

The helper runs under Blender's Python, waits for that Blender process to exit,
then replaces the add-on and relaunches the same Blender executable with the
same saved file. It moves `session.json`, `dev_config.json`, `rclone/` and
`reports/` into the replacement and saves Blender preferences before quitting.
Failed installation or launch restores the previous code and configuration.
The previous directory is removed only after the new add-on registers
successfully. Interrupted or failed updates retain their recovery directory
next to the add-on (`.sulu-update-*`); the status file in Blender's
`CONFIG/sulu-updates/status.json` identifies it. The folder includes
`update.log` and, after replacement, `previous/` for manual recovery.

Updates no longer interrupt the submission terminal with manual uninstall
instructions. Users on an older build without this updater need one ordinary
add-on installation to receive it. Development checkouts do not check
automatically, and this updater does not update Blender itself.

Repository map:

```text
.
├── __init__.py                           # Blender add-on registration and module wiring
├── operators.py                          # Sign-in, refresh, open-job, and UI operators
├── panels.py                             # Render Properties UI
├── preferences.py                        # Add-on prefs and project-context application
├── properties.py                         # Scene and WindowManager properties
├── storage.py                            # Local session cache and requests session
├── pocketbase_auth.py                    # Authorized backend requests + token refresh
├── transfers/
│   ├── submit/submit_operator.py         # Submit UI handoff
│   ├── submit/submit_worker.py           # Local BAT packing, direct rclone upload, job registration
│   ├── submit/coordinator_client.py      # Semantic command and transfer helper retained for output flows
│   ├── download/artifact_client.py       # Generation-bound resumable output transfer
│   └── download/download_worker.py       # Output download orchestration
├── utils/project_context.py              # Project and organization identity guards
└── docs/architecture/structure-index.md # Generated structure index
```

## Structure Index and Critical Code Paths

- Generated structure index: `sulu-blender-addon/docs/architecture/structure-index.md`
- Long-form add-on docs:
  - <https://github.com/Superluminal-Studios/sulu-super-repo/tree/main/docs/repos/sulu-blender-addon/>
- Critical code paths for reasoning and change impact:
  - `__init__.py`
  - `operators.py`
  - `panels.py`
  - `properties.py`
  - `storage.py`
  - `transfers/submit/submit_worker.py`
  - `transfers/download/download_worker.py`
  - <https://github.com/Superluminal-Studios/sulu-super-repo/tree/main/docs/atlas/leaf-packs/sulu-blender-addon/>

## Runtime Interfaces

| Surface | Path/topic | Auth | Purpose |
|---|---|---|---|
| Account auth | `/api/collections/users/auth-with-password`, `/api/cli/start`, `/api/cli/token`, `/api/collections/users/auth-refresh` | backend session / bearer flow | sign-in and token refresh |
| Project context | `/api/collections/projects/records` | backend auth token | resolve the selected project and organization |
| Job discovery | Production: `/api/jobs/{organization_id}?view=addon`; test: `/api/render/v1/browser/jobs/{organization_id}` | backend auth token | bounded job snapshot for the selected project, selected explicitly by deployed environment capability |
| Production download | `/api/jobs/{organization_id}/{job_id}`, `…/source_manifest`, `…/source_urls` | backend auth token | job status, paginated output listing, and signed object download URLs |
| Temporary project storage | `/api/collections/project_storage/records` | backend auth token | obtain the selected project's short-lived R2 credentials for direct rclone upload |
| Job registration | `/api/farm/{organization_id}/jobs` | backend auth token | register job metadata after direct R2 upload |
| Render coordination | `/api/render/v1/tools/{tool}` | backend auth token | authorized render reads/controls, output listing, and operation recovery |
| Output transfer | `/api/render/v1/transfers/{opaque_ref}` | backend auth token | generation-bound resumable output downloads |

New UI submissions use the proven production boundary: BAT packs locally,
rclone transfers bytes directly to the selected project's R2 bucket, and the
worker sends only job metadata to the existing registration endpoint.
Production downloads read job status and request signed output URLs through the
backend, then download those objects directly from storage without bucket or
queue credentials. Manifest cursors enumerate the complete output listing,
including empty pages with continuation cursors. Downloads resume when local
size matches and mtime is within two seconds of the manifest timestamp. Missing
or nonpositive modification times fail manifest validation. A sliding pool of
up to eight transfers uses a buffer of sixteen signed URLs, refilled in groups.
Queued URLs are re-signed before use when they reach the server's TTL minus two
minutes, or five minutes when no TTL is returned.
Connection errors, 403s, and server errors request fresh signed URLs within a
bounded retry budget. Missing or changing objects wait for the next listing in
automatic mode. Five consecutive deferrals for a file end the run as incomplete
and name that file; a manual download re-lists once before reporting unresolved
files. Startup removes only transfer files untouched for ten minutes and skips
locked or vanished files. Writers touch their temporary files at most once a minute.
Names that collide without case
distinction are refused with a warning. An outage that exceeds the retry budget
ends an automatic download with an explicit error; run it again to resume.
Test-profile downloads use generation-bound coordinator transfers. The profile
capability is explicit: a missing or denied resource
never silently downgrades the test client to legacy storage access.

Primary interface sources:
- `pocketbase_auth.py`
- `utils/request_utils.py`
- `transfers/submit/submit_worker.py`
- `transfers/download/download_worker.py`

## Configuration

| File/Field | Purpose |
|---|---|
| Add-on preference -> `Environment` | fixed `Production` or `Test` service profile; arbitrary URLs are not accepted |
| `environment.py` | immutable API and web origins for the two supported profiles |
| `constants.py` -> `POCKETBASE_URL` | production compatibility alias for older developer utilities; runtime paths use `environment.py` |
| `dev_config.example.json` | local developer override template |
| `storage.py` / `session.json` | selected environment plus its cached `user_token`, `org_id`, project list, and jobs; old queue keys are discarded on load |
| `properties.py` scene settings | upload mode, frame range, Blender version, download path |
| selected project identity | must include `id`, `organization_id`, and `sqid` |

Environment profiles are intentionally not editable:

| Preference | API and farm | Browser pages |
|---|---|---|
| Production (default) | `https://api.superlumin.al` | `https://superlumin.al` |
| Test | `https://lab-api.superlumin.al` | `https://lab.superlumin.al` |

Changing the preference signs out, clears the selected project and cached jobs,
and retires in-flight results from the previous profile. Production sessions
created before this preference existed migrate to the Production profile. A
token is never reused in the other environment. Test jobs can remain queued
when the lab has no explicitly reserved GPU worker; choosing Test does not
borrow production capacity.

## Operations

Manual operator path:
1. Enable the add-on in Blender.
2. Keep the default Production environment or explicitly choose Test.
3. Sign in with password or browser flow for that environment.
4. Refresh projects and select one valid project.
5. Choose `ZIP` or `PROJECT` upload mode. To include prebuilt texture caches, turn on
   **Upload Cycles texture cache (.tx)** under **Upload Settings**, then submit.
   This is off by default. Generate caches in Cycles first using the default
   `blender_tx` folder beside each image. Only caches matching a referenced
   image's filename and modification time are included. Custom cache directories
   are excluded. Cycles may ignore a cache if the timestamps change on the farm.
6. Download finished outputs from the jobs list.

Canonical verification commands:

```bash
cd sulu-blender-addon
python -m pytest
```

## Testing and Verification

Acceptance checks:
1. Sign-in resolves a valid backend token and project list.
2. Switching Production/Test signs out and prevents old async results, tokens,
   projects, and worker handoffs from crossing environments.
3. Browser sign-in and job links stay on the selected profile's web origin.
4. Project selection refuses missing `organization_id` or `sqid`.
5. Submit/download workers reject mixed-profile or edited endpoint handoffs
   before making a network request.
6. Submit worker obtains project-scoped temporary storage access, packs locally,
   uploads directly to R2 with rclone, and sends only job metadata to the
   existing registration endpoint.
7. Download worker resolves authorized, generation-bound outputs and can
   resume their backend-mediated transfers.
8. Core add-on regression tests stay green.

Canonical verification:

```bash
cd sulu-blender-addon
python -m pytest
```

## Ownership

- Owner Team: Addon Integrations
- Accountable: Eng Lead (Client Integrations)
- Consulted: Backend Platform, Queue Platform, Render Platform
- Informed: Support
- Atlas ownership map:
  - <https://github.com/Superluminal-Studios/sulu-super-repo/blob/main/docs/atlas/10-ownership-raci.md>

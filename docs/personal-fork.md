# Personal fork maintenance

This fork keeps the local OpenAI-compatible model choices in `config/artemis.jsonc`.
Set the endpoint and its valid credential in the local `.env`; credentials are not
stored in Git. Provider-prefixed model names require the configured compatible
endpoint. Explicit optional roles inherit that provider, while omitted optional
roles retain their factory defaults.

Flash step summaries and history capsules use the operator provider for explicit
model names. Capsule fallback names must use the same provider. A provider or
client initialization error is surfaced instead of silently changing to Google.
Without an explicit Flash model, the configured summarizer agent role is used.
The inherited object detector model is a personal routing choice; select a
specialized grounding model when pixel precision is required.

Keep `origin` pointing to the personal fork and `upstream` pointing to the official
repository. `scripts/update_artemis.sh` fast-forwards the current branch from its
configured tracking branch. It refuses a dirty worktree or an unfinished Git
operation, and never stashes, rebases, or discards local customizations. Commit or
otherwise preserve local work before invoking it. Every invocation fetches the
tracked branch to discover actual remote changes. This is an incremental check,
not a fresh clone. When the last validation passed and its inputs still match,
the updater skips dependency synchronization, native-build checks and pytest.

The successful receipt is bound to the commit, updater/test selection, project
Python environment, distribution metadata, local `.env`, relevant process
configuration and both the scrcpy receipt and installed client/server bytes and
permissions. An equivalent PATH or virtualenv activation, or the system Python
that launches the updater, does not invalidate the project environment's pass.
Receipts live in the worktree's Git metadata (`artemis-update-state.json`),
outside tracked files. Only a digest is saved, never credentials. Missing,
malformed, interrupted or failed receipts require validation; a failed attempt
invalidates even an older matching success. Updates to one checkout are locked
against concurrent updater runs. Dependency, native-build and test failures
remain failures. Changed inputs, old-format receipts and prior failures rerun
`uv sync --dev --locked`, native reconciliation and validation. Use
`./scripts/update_artemis.sh --force-check` for an explicit full check even when
unchanged. No script automatically pushes code or opens a pull request.

When reconciliation is required, the updater runs
`build_scrcpy_recorder_fix.py --ensure --activate`.
Matching native inputs and intact installed client/server files reuse the
existing verified build. Changed patches or build recipe, legacy/missing
receipts, damaged binaries and host changes trigger a fresh build and all native
tests. Activation writes both client and server paths to local `.env`; unchanged
configuration is not rewritten. The launcher reads those paths before trying
its legacy default installation. Explicit process environment overrides still
take precedence. Existing running processes must be restarted to load updates;
the updater does not interrupt active mobile tasks or restart services.

For a fresh-process MCP readback, use the existing environment:

```sh
uv run --no-sync python scripts/check_local_mcp.py mobile_diagnose '{}'
```

This calls the named tool with the supplied JSON arguments; use only the intended
tool and arguments. Existing IDE MCP processes keep their imported modules until
reloaded. Local diagnostic records under `local-verification/` and dated config
backups stay local and are ignored by Git. Their original contents are preserved.

## Advisory review and final acceptance reports

`agent.pro.planner_validation.timeout_seconds` defaults to 20 seconds (greater
than zero, at most 120). The deadline covers retries, streaming and a single
local JSON repair. Optional plan review uses context-local non-pausing recovery:
exhaustion or invalid JSON returns `unavailable` with a reason; cancellation
propagates. It never creates the global pause file or fabricates approval.
The attempted content becomes the comparison baseline to avoid requesting the
same unavailable advice on every turn. Plan edits and actions remain applied;
deterministic plan/check protections are unchanged.

The settled `run_outcome.json` and append-only check ledger are authoritative for
acceptance. `task_status=completed` only means execution completed. Failed,
inconclusive or unchecked tests, or a partial/blocked task, produce a deterministic
final report saved to `notes/output.md`, without another LLM or structured-format
pass. This path returns text even when a custom output schema was requested;
consumers must not interpret it as a successfully formatted success object.
All-passed and no-outcome runs keep the existing synthesis path. Earlier notes
and raw traces are retained and are not rewritten into passing evidence.

For regression, compare exact failure identities against a frozen pre-change
baseline. Tests of timeout, JSON repair, pause isolation and final-report guards
use local fake providers and temporary trace directories, with no device, Broker
or weather request. Live smoke checks are separate, bounded and read-only; they
do not replace business acceptance or repair historical inconclusive results.

## Synchronize official Google sources

Normal `update-tools artemis` still updates from the personal tracking branch.
Use the separate command below to integrate Google changes, verify them and then
publish/deploy the personal fork:

```sh
./scripts/sync_upstream.sh
```

The deployment checkout must be clean, on `main`, and track `origin/main`.
`origin` remains your personal fork; `upstream` is the official Google repository.
The script prints both endpoints, freezes their `main` commits, creates a
`codex/sync-google-*` branch in a separate worktree, and merges with ordinary Git.
Existing personal commits are retained as ancestors; it never rebases, resets,
stashes, selects an entire conflict side, or force-pushes. Normal Git merge
conflicts require explicit resolution in the preserved sync worktree.

Validation uses a separate virtual environment and runtime/trace directories,
`uv sync --dev --locked` pinned to the deployment Python interpreter, dummy test
credentials, and focused regression tests
for model routing, Flash, Decisions, retention, queues, diagnostics and update
scripts. It does not drive a phone or claim business acceptance. The formal
checkout and its `.env` are not used as the validation environment. If a merge
changes behavior outside these checks, extend the regression selection before
promotion.

Only after validation succeeds and local/remote `main` are rechecked does the
script fast-forward local `main`, push the exact candidate to `origin/main`,
read it back, and call `update_artemis.sh --expected-head <candidate>`. The deploy
updater checks both local HEAD and fetched remote HEAD before changing code or
reconciling dependencies. This binds deployment to the tested commit. It retains
the normal patched-scrcpy build check and successful-validation cache behavior.
Existing live MCP/daemon processes are not interrupted; reload them when idle
if imported modules changed. Deployment completion means checkout/environment
updated, not that every running process was restarted.

Each run prints a private receipt under the repository's common Git directory,
`artemis-upstream-sync/<run>/state.json`. It records frozen commits, the sync
worktree, validation logs, promotion, push and deployment separately. Worktrees
and sync branches are retained for inspection; remove a finished worktree with
`git worktree remove <path>` after reviewing its receipt. No automatic deletion
is performed.

For inspection before publishing:

```sh
./scripts/sync_upstream.sh --prepare-only
```

For a conflict, resolve and commit the selected files in the printed worktree,
then continue the original run:

```sh
./scripts/sync_upstream.sh --resume /absolute/path/to/state.json
```

Resuming reruns validation and rechecks the original local/remote snapshots. A
concurrent change to `main` stops promotion; a new run can integrate it. A push
whose result was not confirmed is not automatically replayed: the script reads
remote `main` and accepts an exact match; otherwise inspect the original attempt
before an explicitly chosen retry. Push failure leaves the promoted local commit
and receipt intact, and does not run deployment. A deployment failure retains
the successful push receipt and can be resumed.

To integrate an already committed personal development branch in the same run:

```sh
./scripts/sync_upstream.sh --include-ref codex/your-change
```

The selected commit must contain the deployment `main`; uncommitted files from
other worktrees are never included. `--repo /absolute/deployment/checkout` allows
running the script from a development worktree while keeping deployment pinned
to its own clean `main`.

## Queue reservation handoff and ADB Remote

Queue reservation creation, transfer, claim, cancellation, acquisition and stale
cleanup share a reentrant cross-process `queue.guard` transaction. Cleanup never
uses a snapshot taken before a concurrent transfer. The guard is not a device
owner record and is not removed by stale-lock cleanup. A cancelled inherited
ticket fails explicitly; neither transfer nor claim creates a replacement.
A late parent handoff recognizes the same worker's claim and does not overwrite
its device binding. An unsuccessful handoff stops that worker and records failure.
Standalone responses describe launch as pending, not proof of device execution.

MCP waits up to 15 seconds for a cold daemon. If the spawned daemon is still
starting, the request fails with no task submitted; it does not launch a parallel
standalone worker. Once readiness succeeds, submit again. Explicit standalone
mode remains supported.

For an ADB Remote handoff, the caller keeps its existing MCP-session lease:

1. Acquire an available phone through ADB Remote. For native ADB, authorize the
   local server public key with `device_adb_connect`, connect to its returned
   transport endpoint, and verify `adb devices -l` identifies the intended phone.
2. Pass that exact attached transport as `mobile_run_task(device_serial=...)`.
   For a locally attached shared USB phone, pass its USB serial instead. The
   worker inherits that serial; do not pass an ADB-server socket as a device.
3. Keep renewing the original ADB Remote lease about every 20 seconds while
   waiting in the Artemis queue or running. Artemis's local FIFO reservation
   does not extend or replace the external lease and cannot acquire a lease
   owned by another MCP session.
4. Poll task status, inspect the trace and verify the final screen. The caller
   can continue using `device_use` under the same lease after Artemis releases
   its local execution lock. Release the external lease when all work finishes.

`test_queue_handoff.py` covers concurrent startup cleanup and transfer with
threads and a real child process. Admission, cancellation, worker failure and
explicit ADB transport forwarding are included in deployment regression checks.
Restart idle long-lived daemon/MCP processes after deployment so every cleanup
participant uses the same transaction protocol.

### Diagnose a device on a separate ADB server

The same MCP connection can diagnose its normally configured phone with
`mobile_diagnose(device_serial="<usb-serial>", probe_device=True)` and
another phone with
`mobile_diagnose(device_serial="<connected-transport>", probe_device=True, adb_server_port=49152)`.
Replace 49152 with the port of the running isolated ADB server on
`127.0.0.1`. The ADB server port selects the local server. The device serial
selects one transport on it. For ADB Remote, verify the transport's device ID
and keep the caller's lease alive as described above.

The diagnosis override covers only that call. Each routed request uses its own
process and reports the selected server in `adb_server`. A missing server or
transport fails without switching to the default ADB server. Use the dedicated
device-management workflow for repairs and emulator launches. The routed
diagnosis rejects `attempt_fix` and `launch_avd`.

The same option is available for execution. Pass
`mobile_run_task(task_desc="...", device_serial="<connected-transport>", adb_server_port=49152)`
to launch a separate task worker on that loopback ADB server. The worker uses
the existing device queue, scoped to the ADB instance, and exposes its selected
server in the task reply and `mobile_manage_task(action="status", ...)`.
Omitting the port uses the normal scheduler. The selected instance must
already be running, and the caller must retain and renew its ADB Remote lease
until the task finishes.

## OpenAI API-key route for GPT-6.1 Terra

The default and visual/capsule summary model is
`openai-apikey/gpt-6.1-terra`. The provider prefix selects OpenCodex's existing
OpenAI API-key backend; the local gateway URL and credential remain in `.env`.
No upstream key is copied into this repository. There is no secondary
model route; Flash Decisions stays disabled by default. Initialization and
request errors are surfaced instead of switching to Gemini.

Flash Operator and Flash summaries use medium reasoning. Pro roles inherit max;
the package-name Hopper uses low. The request timeout is 120 seconds. Existing
80K transcript compression limits remain in effect.

Terra clients use stateless Responses (`store=false`), including provider-prefixed
IDs. Sampling temperature is omitted unless reasoning is explicitly none. A raw
text probe succeeded through Responses, while the previous Chat Completions tool
request returned 400. Regression tests cover function-call output replay, omission
of fallback models, primary-only retry exhaustion without a global pause, and Flash initialization
errors without an implicit Google client. Planner, Outputter and Hopper accept
an omitted fallback model.

## Recording readiness and ADB relay compatibility

Recording startup requires `ARTEMIS_FIRST_VIDEO_FRAME`, emitted by the pinned
scrcpy client after writing its first video packet. `Recording started` only
means the output file was opened. Timeout, EOF and cancellation stop the owned
process; they never synthesize a first-frame time or persist a successful start.
Both output streams are drained throughout the process lifetime into a bounded
`*.recorder.log` beside each segment, with PID, command, frame and exit evidence.

The controller and ADB driver share `artemis/runtime/recording_process.py`.
When scrcpy cannot supply a real frame, a compatibility recorder captures real
ADB PNG screenshots and encodes them using FFmpeg with wall-clock timestamps.
This path supports static screens and shell-only ADB Remote relays. It is
explicitly **video only, up to 2 fps**, and returns a warning; normal scrcpy
recording retains audio. Compatibility segments reuse that backend for the
current session instead of repeatedly waiting for a broken scrcpy connection.
The compatibility timeline starts at the first captured image only after the
encoder confirms a nonzero frame count. This is evidence recording, not
acceptance of audio capture or smooth motion video.

Reproduce acceptance while holding the shared device's ADB Remote lease and
renewing it. Authorize/verify the remote ADB endpoint first; pass the USB serial
or the verified remote serial explicitly. No device is acquired by this script:

```sh
uv run --no-sync python scripts/verify_scrcpy_recording.py \
  --device-id SERIAL --rounds 2 --api-rounds 1 --allow-compatibility \
  --output-dir local-verification/recording-acceptance
```

The report checks both production recording APIs, decodes every output and
records compatibility warnings. Omit `--allow-compatibility` when audio/video
scrcpy capture is a required acceptance criterion.

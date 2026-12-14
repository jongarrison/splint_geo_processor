# Splint Geometry (aka Design) Processor

A single-threaded worker that polls Splint Factory for geometry processing jobs, runs a Grasshopper-based pipeline (via Rhino), optionally slices with Bambu Studio, and reports results back to the server.

## Requirements
- Node.js 18+
- Splint Factory server running (default: http://localhost:3000)
- API Key with permissions: `geometry-queue:read` and `geometry-queue:write`
- (Optional) Rhino WIP / Rhinocode CLI and Bambu Studio CLI installed

## Configuration
- Preferred: single JSON at `./secrets/config.json`
	- Example:
		{
			"SPLINT_SERVER_URL": "http://localhost:3000",
			"SPLINT_SERVER_API_KEY": "<raw-api-key>",
			"POLL_INTERVAL_MS": 3000,
			"GH_SCRIPTS_DIR": "./generators",
			"RHINO_CLI": "/Applications/RhinoWIP.app/Contents/MacOS/rhinocode",
			"BAMBU_CLI": "/Applications/BambuStudio.app/.../bambu",
			"DRY_RUN": true
		}
- Environment variables remain supported and override the JSON if set.

## File Conventions
- Inbox: `~/SplintFactoryFiles/inbox`
- Outbox: `~/SplintFactoryFiles/outbox`
- Log files: `~/SplintFactoryFiles/logs`
- Inbox filenames: `{GeometryAlgorithmName}_{GeometryProcessingQueueID}.json`

## Development
- Install deps and run dev:
	- `npm install`
	- `npm run dev`

## Notes
- The worker is single-threaded: it pauses polling while processing a job.
- In DRY_RUN mode, it writes tiny dummy geometry/print files and reports success.

## Rhino Interaction

Production, inspection, fixtures, and dev launchers use `src/rhino/manager.ts`.
It pins commands to a discovered pipe ID and holds a host-wide session lock
through execution. Production also holds this lock through inbox/outbox cleanup,
upload, and archiving because those directories are shared.

- `npm run rhino -- /absolute/path/to/script.py` runs a Python script in an existing Rhino instance.
- Existing per-splint `run.sh` commands use this same manager. `TIMEOUT=240` sets their deadline in seconds.
- `npm run test:rhino` tests discovery, locking, monitoring, and simulated production log capture.
- `python3 -m unittest discover -s tests -p test_rhino_run.py -v` tests the Python wrapper without Rhino.

Production retains `outbox/log.txt`, the Rhino block in per-job processing logs,
archive files, and the Windows file-readiness gate before slicing. Both Python
and Grasshopper generators must emit `[PIPELINE_RESULT:SUCCESS]` or
`[PIPELINE_RESULT:FAILURE]`; an output file alone is no longer accepted as success.
Validate each deployed legacy definition's signal contract before rollout.

Managed Python scripts have unique logs under their `outputs/runs/` directory.
The wrapper mirrors Python stdout/stderr and exception tracebacks into that log;
this is not capture of all native Rhino/.NET output or Grasshopper messages.
The CLI's exit code only acknowledges dispatch. Run-specific Rhino-side markers
determine completion. Existing harness reports remain available; their `.done`
files are no longer treated as evidence of success. The manager does not clear
the active document; any preview cleanup belongs to the calling script.

If several instances are open, set `RHINO_INSTANCE_ID` to the intended `pipeId`.
Recovery/shutdown targets only the selected PID and normally requires a
manager-launched instance. A dedicated automation host can explicitly opt into
managing an existing instance with `RHINO_ALLOW_ATTACHED_RESTART=true`.

An unconfirmed timeout or interrupted launcher retains
`~/SplintFactoryFiles/control/rhino-session.lock` rather than risking overlapping
jobs. Inspect the lock, stop the originating launcher and its Rhino run, then
remove the lock only after confirming neither can still write job output.
Unconfirmed runs leave their inbox/outbox files in place; the per-job processor
log still resides in its archive directory. Collect those live files before cleanup.
Do not delete an active lock or use a different `RHINO_CONTROL_DIR` to bypass it.
Successful health probes are cleaned up; failed probe logs remain under the
control directory for diagnosis. Inspect these before restarting a stuck host.

Before production rollout, run the focused tests and validate startup/recovery
and representative Python/GH fixtures on the Windows host. Local macOS tests
do not certify Windows process control or the production Grasshopper definitions.
# Splint Factory Geometry Processing System

See ./agent-instructions for system requrements docs


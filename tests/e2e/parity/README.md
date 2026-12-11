# Dashboard host parity harness

One command runs the same named browser scenarios against the ZeroFactory
board UI on each supported host, in isolation from the live Hermes home and
the live factory, and prints a parity matrix (scenario x host).

## Documented command

From the repository root, with Chromium installed (`dashboard/dist` is
committed, so no `npm ci` or `node_modules` is needed):

```bash
uv run --no-project --with pytest==9.0.3 --with fastapi==0.133.1 \
  --with httpx==0.28.1 --with pydantic==2.13.4 --with pyyaml==6.0.3 \
  --with uvicorn==0.40.0 --with playwright \
  python -B -m tests.e2e.parity --hosts legacy,standalone \
  --json "$PWD/parity-matrix.json"
```

The pins mirror the precommit test stack; `-B` (and
`PYTHONDONTWRITEBYTECODE=1` for every spawned host) keeps bytecode out of
the worktree under test.

## What it does

After the guards pass, it creates a throwaway Hermes home, a throwaway board
database seeded with the parity fixtures and a live fake worker — all under
one temporary run directory, never below the native Hermes root (`/tmp` is
the fallback: Hermes maps any home below that root onto the real home, and a
worker session's `$TMPDIR` sits inside it). Each selected host starts on a
free loopback port — `legacy`: a real `hermes dashboard` process with the
plugin linked from a byte-identical worktree mirror inside the run directory
(the `hermes` launcher execs `python -I`, ignoring bytecode env vars), the
page token from its shell environment, and
`--isolated` plus a `HERMES_GATEWAY_LOCK_DIR` inside the run directory so
the host rendezvous stays sandboxed away from the machine's real dashboard;
`standalone`: `python -m dashboard.standalone`. The scenario set runs in
Chromium per host, the table and JSON report print, and on exit every
process is terminated (including detached helper workers, reaped by a scan
for the run directory) and the run directory removed. Without `--json` the
JSON document also prints under the `--- parity matrix JSON ---` marker;
nothing is written outside the temporary directory.

Exit codes: `0` only when every required host passed every scenario cell;
`1` when a required host has any non-pass cell (a failure, an `unsupported`
cell — e.g. its driver never started — or a required host missing from the
matrix); `2` the run was refused before any process started. `webapp` is
declared and reports `unsupported` until its driver task lands; it is not
required, so it never turns the gate red.

## Scenario set

`board_renders_status_badges`, `task_detail_opens`, `create_task`,
`move_task_between_columns`, `stop_task`, `settings_view`, `sessions_view`,
`instructions_view`, `activities_view` — see `scenarios.py`. A scenario is
written once and takes the host as a parameter; adding a host or a scenario
never changes the existing drivers or scenarios.

## Safety guards (`guards.py`)

Before any process spawns, the harness refuses a candidate home that is or
sits below the real Hermes root, the live factory database path, and a taken
loopback port. It only ever spawns `hermes dashboard` with allowlisted
flags, `python -m dashboard.standalone` and its fixture worker
(`assert_permitted_command` refuses `hermes webapp`, `hermes gateway
install|migrate`, `hermes dashboard register|password`, `systemctl` and any
other argv shape), never writes outside its run directory, and terminates
every process it started on exit — including on SIGINT.

## Unit tests

`test_parity_guards.py` proves each guard refusal with fake "real" paths,
plus at the runner level that `run_parity` calls the guards before its first
spawn; `test_parity_matrix.py` proves the matrix builder with two fake hosts
and three fake scenarios, including the unsupported cell and the exit code.
Both run in the plain pytest suite without Playwright or a browser.

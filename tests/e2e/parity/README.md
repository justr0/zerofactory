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

The pins mirror the precommit test stack; `-B` and `PYTHONDONTWRITEBYTECODE=1`
keep bytecode out of the worktree under test. `--json` is optional (the report
also prints to stdout) and is validated before any spawn: never an existing
file, a symlink or the live database.

## What it does

After the guards pass, it creates a throwaway Hermes home, a throwaway board
database seeded with the parity fixtures and a live fake worker — all under
one temporary run directory, never below the native Hermes root (`/tmp` is
the fallback: Hermes maps any home below that root onto the real home, and a
worker session's `$TMPDIR` sits inside it). Children get scrubbed
environment state: HOME, XDG, TMPDIR and the plugin's environment-read state
paths (`ZEROFACTORY_DB`/`_LOCK_PATH`/`_SCANNER_STATE`/`_WORKSPACES_DIR`) all
point inside the run directory. Each host starts on a free loopback port —
`legacy`: a real `hermes dashboard --isolated` process with the plugin
linked from a byte-identical worktree mirror inside the run directory (the
`hermes` launcher execs `python -I`, ignoring bytecode env vars), the page
token from its shell environment, `dashboard.sessions: legacy` in the
throwaway config (no gateway may be started; the runner verifies none was)
and `HERMES_GATEWAY_LOCK_DIR` inside the run directory; `standalone`:
`python -m dashboard.standalone`. Readiness must belong to the child: a host
whose port is answered by another process (bind race) fails closed. On exit
every owned process is terminated and confirmed gone (one bounded TERM ->
KILL pass, including detached helpers — a survivor fails the run, also
under `--keep`, which only retains files) and the run directory removed.

Exit codes: `0` only when every required host passed every scenario cell;
`1` on any non-pass cell for a required host (failure, `unsupported` — e.g.
its driver never started — or the host missing from the matrix), or when
cleanup left an owned process behind; `2` refused before any process started
(missing tooling, failed guard, empty `--hosts`/`--scenarios`/`--required`).
`webapp` is not required, so its `unsupported` cells never turn the gate red.

## Scenario set and guards

`board_renders_status_badges`, `task_detail_opens`, `create_task`,
`move_task_between_columns`, `stop_task`, `settings_view`, `sessions_view`,
`instructions_view`, `activities_view` — see `scenarios.py`. A scenario is
written once and takes the host as a parameter; adding one is data-only.

Before any process spawns, the harness refuses (`guards.py`) a candidate
home below the real Hermes root, the live factory database, a taken port and
an unsafe `--json` destination; `assert_permitted_command` only permits
`hermes dashboard` with known flags, `python -m dashboard.standalone` and
the fixture worker — never webapp/gateway/register/password/systemctl.

`test_parity_guards.py` proves each guard refusal with fake "real" paths,
plus at runner level that the guards run before the first spawn;
`test_parity_matrix.py` proves the matrix builder (fake hosts/scenarios,
unsupported cell, exit code). Both run without Playwright or a browser.

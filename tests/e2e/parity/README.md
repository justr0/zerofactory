# Dashboard host parity harness

One command runs the same named browser scenarios against the ZeroFactory
board UI on each supported host, in isolation from the live Hermes home and
the live factory, and prints a parity matrix (scenario x host).

## Documented command

From the repository root (Chromium installed; `dashboard/dist` is committed):

```bash
uv run --no-project --with pytest==9.0.3 --with fastapi==0.133.1 \
  --with httpx==0.28.1 --with pydantic==2.13.4 --with pyyaml==6.0.3 \
  --with uvicorn==0.40.0 --with playwright \
  python -B -m tests.e2e.parity --hosts legacy,standalone
```

The pins mirror the precommit test stack; `-B` keeps bytecode out of the
worktree under test. The JSON report lives inside the run directory
(`--keep` retains it) and is also printed to stdout.

## What it does

Everything lives under one temporary run directory, never below the native
Hermes root (`/tmp` is the fallback — Hermes maps any home below that root
onto the real one, and a worker session's `$TMPDIR` sits inside it): a
throwaway Hermes home, the seeded board database and a live fake worker.
The harness process then runs scrubbed, and every child — hosts, fixture
worker, Playwright driver, Chromium — inherits HOME, every XDG dir (runtime
included), the temp overrides and the plugin state paths
(`ZEROFACTORY_DB`/`_LOCK_PATH`/`_SCANNER_STATE`/`_WORKSPACES_DIR`) pinned
inside the run directory. `legacy` is a real `hermes dashboard --isolated`
process with the plugin linked from a worktree mirror inside the run
directory (the launcher execs `python -I`, ignoring bytecode env vars), the
page token from its shell, `dashboard.sessions: legacy` in the throwaway
config (no gateway may start; the runner samples the whole host lifetime and
blames any sighting) and `HERMES_GATEWAY_LOCK_DIR` inside the run directory;
`standalone` is `python -m dashboard.standalone`. Readiness belongs to the
child: a host whose port is answered by another process (bind race) fails
closed. On exit every owned process is terminated and confirmed gone (one
bounded TERM -> KILL pass, including detached helpers and non-leader orphans
— a survivor fails the run; `--keep` only retains files).

Exit codes: `0` only when every required host passed every cell; `1` on any
non-pass cell for a required host (fail, unsupported, missing) or a cleanup
survivor; `2` refused before any spawn (missing tooling, failed guard, empty
selection). `webapp` is not required, so its `unsupported` cells stay green.

## Scenarios and guards

`board_renders_status_badges`, `task_detail_opens`, `create_task`,
`move_task_between_columns`, `stop_task`, `settings_view`, `sessions_view`,
`instructions_view`, `activities_view` — written once, host as a parameter;
adding one is data-only (`scenarios.py`). Before any spawn the guards
(`guards.py`) refuse a home below the real Hermes root, the live factory
database and a taken port; `assert_permitted_command` permits only
`hermes dashboard` with known flags, `python -m dashboard.standalone` and
the fixture worker. `test_parity_guards.py` proves every refusal with fake
"real" paths plus runner-level no-spawn, gateway-sighting, non-leader-reap
and real-Chromium probes; `test_parity_matrix.py` proves the matrix builder.

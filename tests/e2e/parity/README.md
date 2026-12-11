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
Hermes root or the configured home (`/tmp` is the fallback: Hermes maps any
home below that root onto the real one, and a worker session's `$TMPDIR`
sits inside it; unsafe bases are skipped before anything is created there).
The run dir holds a throwaway Hermes home, the seeded board database
and a live fake worker. The harness process runs scrubbed in place, so every
child — hosts, fixture worker, Playwright driver, Chromium — inherits HOME,
every XDG dir, the temp overrides and the plugin state paths pinned inside
the run directory, while Chromium/Playwright overrides that would point
outside it (`CHROME_CONFIG_HOME` included) are dropped. `legacy` is a real
`hermes dashboard --isolated` process (plugin from a worktree mirror inside
the run directory, since the launcher execs `python -I` and ignores bytecode
env vars; page token from its shell; `dashboard.sessions: legacy` in the
throwaway config; `HERMES_GATEWAY_LOCK_DIR` inside the run directory).
`standalone` is `python -m dashboard.standalone`. Readiness belongs to the
child: a host whose port is answered by another process (bind race) fails
closed. No gateway may start: one leaves a durable `purpose: gateway` entry
in the throwaway home's spawn ledger, sampled after every scenario and at
teardown, and a sighting blames its host. On exit every owned process is
confirmed gone: the run enables the Linux child subreaper, so ownership is
process descent — even a helper that detached into a new session with a
scrubbed environment and cwd `/` is found — and one bounded TERM -> KILL
pass reaps it (a survivor fails the run; `--keep` only retains files).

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
"real" paths plus runner-level no-spawn, gateway-evidence, orphan-reap
(detached helper included) and through-the-runner real-Chromium probes;
`test_parity_matrix.py` proves the matrix builder.

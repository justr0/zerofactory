# Dashboard host parity harness

One command runs the same named browser scenarios against the ZeroFactory
board UI on each supported host — in isolation from the live Hermes home and
the live factory — and prints a parity matrix (scenario x host). The matrix
is the "full parity validated" gate before the legacy dashboard host is
retired.

## Documented command

From the repository root, with `npm ci` already run in the worktree
(`dashboard/dist` is committed, so the UI bundle is present) and Chromium
installed:

```bash
uv run --no-project --with pytest --with fastapi --with httpx --with pydantic \
  --with pyyaml --with uvicorn --with playwright \
  python -m tests.e2e.parity --hosts legacy,standalone \
  --json "$PWD/parity-matrix.json"
```

The harness:

1. refuses to start unless every guard passes (see below);
2. creates a throwaway Hermes home, a throwaway board database seeded with
   the parity fixtures, and a live fake worker process — all under its own
   temporary run directory;
3. starts each selected host on a free loopback port (`legacy`: a real
   `hermes dashboard` process for the throwaway home with the plugin linked
   into it and the page token taken from its shell environment;
   `standalone`: `python -m dashboard.standalone`);
4. runs the named scenario set in Chromium against each host;
5. prints the parity table to stdout and writes the JSON report, then
   terminates every process it started and removes the run directory.

The JSON report follows the `--json` path when given. Without `--json` the
report is written inside the run directory (which is removed), so the JSON
document is emitted on stdout after the table, under the
`--- parity matrix JSON ---` marker — the harness still writes nothing
outside its own temporary directory.

Exit codes: `0` every required host passed, `1` a required host failed a
scenario, `2` the run was refused before any process started (guards or
missing tooling). The `webapp` host is declared and reports
`unsupported` for every cell until the Webapp host driver task lands; it is
not a required host.

## Scenario set

`board_renders_status_badges`, `task_detail_opens`, `create_task`,
`move_task_between_columns`, `stop_task`, `settings_view`, `sessions_view`,
`instructions_view`, `activities_view` — see `scenarios.py`. A scenario is
written once and takes the host as a parameter; adding a host or a scenario
never changes the existing drivers or scenarios.

## Safety guards (`guards.py`)

The harness refuses to start before any process spawns when:

- the resolved Hermes home is the real default home;
- the board database path is the live factory database;
- a needed loopback port is already taken.

It never calls `hermes webapp`, `hermes gateway install`,
`hermes gateway migrate`, `hermes dashboard register`,
`hermes dashboard password` or `systemctl` — `assert_permitted_command`
refuses those argv shapes before any spawn — and it never writes outside
its own temporary run directory. Every process it starts is terminated on
exit, including on SIGINT.

## Unit tests

`test_parity_guards.py` proves each guard refusal with fake "real" paths;
`test_parity_matrix.py` proves the matrix builder with two fake hosts and
three fake scenarios (including the unsupported cell and the exit code).
Both run inside the plain pytest suite (`pytest tests/e2e`) without
Playwright, a browser or the host processes.

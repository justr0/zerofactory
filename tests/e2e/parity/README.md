# Dashboard host parity harness

Run the named board scenarios against each dashboard host and print one matrix.
From the repository root with Chromium installed (`dashboard/dist` is committed),
run:

```
uv run --no-project --with pytest==9.0.3 --with fastapi==0.133.1 --with httpx==0.28.1 --with pydantic==2.13.4 --with pyyaml==6.0.3 --with uvicorn==0.40.0 --with playwright \
  python -B -m tests.e2e.parity --hosts legacy,standalone
```

The private run dir holds all state and JSON (`--keep` retains it; otherwise
stdout exports it). Children inherit only PATH/locale plus run-local
HOME/XDG/temp/ZeroFactory state. Legacy sets `dashboard.sessions: legacy`; exec
argv is captured at the ptrace exec-stop and appended to a run-local log, with
unreadable args failing closed. A fresh supervisor enables subreaper cleanup
only after preflight and signals descendants individually by pidfd. The report
renders only after teardown. Exit 0 requires every required cell to pass; fail,
unsupported/missing cells or cleanup survivors exit 1; pre-spawn refusal exits 2.

## The `webapp` host

The `webapp` driver runs the same scenario set against a real Hermes gateway
Webapp served from an isolated scratch home:

```
uv run --no-project --with pytest==9.0.3 --with fastapi==0.133.1 --with httpx==0.28.1 --with pydantic==2.13.4 --with pyyaml==6.0.3 --with uvicorn==0.40.0 --with playwright \
  python -B -m tests.e2e.parity --hosts legacy,standalone,webapp \
    --required legacy,standalone,webapp
```

Prerequisites:

- A dependency-complete `hermes` launcher on PATH inside a private Hermes
  source tree without `.git` recovery state. The normal installed launcher is
  not a scratch launcher.
- A built Webapp bundle in that tree at `apps/desktop/dist-webapp`. If the
  bundle is missing or stale, the harness reports why Webapp is unavailable;
  the driver never builds it.
- Chromium and the pinned Python stack above.
- The desktop plugin entry `desktop/plugin.js` (committed; rebuilt by
  `npm run build:desktop`).

The driver starts a foreground gateway on a private loopback port and signs
in to that Webapp using its scratch home's browser credential. Keep the run
directory, gateway locks, and install state under a short temporary path
outside the normal Hermes home. The driver never starts or updates a systemd
unit. The harness cleans up the gateway and its descendants before reporting
the result.

The `profile-scope` row runs the board with a second scratch profile selected.
If that profile isn't available, the report explains why the row is
unsupported. Webapp is optional unless included in `--required`; the command
above requires all three hosts, including every applicable Webapp row.

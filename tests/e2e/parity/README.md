# Dashboard host parity harness
Run the shared browser scenarios on supported ZeroFactory board hosts, isolated from the live Hermes home and factory DB.
## Command
From the repository root with Chromium installed (`dashboard/dist` is committed):
```bash
uv run --no-project --with pytest==9.0.3 --with fastapi==0.133.1 \
  --with httpx==0.28.1 --with pydantic==2.13.4 --with pyyaml==6.0.3 \
  --with uvicorn==0.40.0 --with playwright \
  python -B -m tests.e2e.parity --hosts legacy,standalone
```
Pins mirror precommit; `-B` keeps bytecode out of the worktree. JSON is printed to stdout and stays in the private run dir (`--keep` retains it).
The run dir outside native/configured Hermes homes holds the throwaway home, DB, logs, worker and report. Children inherit only PATH/locale plus run-local HOME, XDG, temp and ZeroFactory state; all other caller variables, including `NODE_V8_COVERAGE`, are dropped. Legacy uses a real isolated Hermes dashboard, `dashboard.sessions: legacy`, mirrored plugin and run-local gateway lock; standalone uses `dashboard.standalone`. A process connector watches child EXEC events through teardown, so gateway starts cannot be hidden by ledger pruning. The Linux subreaper finds detached descendants; each verified PID gets TERM then KILL via pidfd, never its process group. Results render after teardown.
Exit 0 requires all required cells pass; fail, unsupported/missing cell or cleanup survivor exits 1; pre-spawn refusal exits 2. Webapp is unsupported until its driver lands and is not required by default.

# Zero Factory

A 24/7 AI multi-agent orchestration system built as a native **Hermes Agent Plugin**. Four specialized agents form an autonomous software factory — from goal decomposition to implementation, testing, and continuous code review.

> [!WARNING]
> **Active Beta & High-Frequency Changes**  
> Zero Factory is currently in **active beta** and subject to **high-frequency changes**. APIs, CLI commands, agent prompt templates, and internal orchestration mechanics evolve rapidly. Please keep your installation up to date and check the repository regularly for updates.

```mermaid
graph TD
    classDef kanban fill:#f9d0c4,stroke:#333,stroke-width:2px,color:#000;
    
    User([User / Goal]) --> HumanTriage["Kanban: Human (triage / interview)"]:::kanban
    HumanTriage -->|Grill Me or Run EGM Spec| TodoSpec["Kanban: Todo (grill / spec_draft)"]:::kanban
    TodoSpec -->|Dispatcher Spawns zf-orchestrator| SpecAudit["Kanban: Todo/Running (zf-goldfish: spec_audit)"]
    SpecAudit -->|Audited| HumanGate["Kanban: Human (spec_approval)"]:::kanban
    HumanGate -->|hermes zerofactory approve| Todo["Kanban: Todo (building / review / recovery)"]:::kanban
    Scanner["zf-orchestrator (Improvement Scanner)"] -->|Scans Project & Creates Task| Todo
    Todo -->|Dispatcher Provisions Worktree & Spawns Agent| Running["Kanban: Running"]:::kanban
    
    subgraph Zero Factory Autonomous Agents
        Running --> Builder["zf-builder (building & packaging)"]
        Running --> Reviewer["zf-reviewer (review)"]
        Running --> Recovery["zf-orchestrator (recovery)"]
    end
    
    Builder -->|Precommit & PR Opened| Reviewer
    Builder -->|3x Retries Exhausted| Recovery
    Recovery -->|recover --guidance| Todo
    Recovery -->|report-bug / block| Blocked["Kanban: Human (blocked)"]:::kanban
    Reviewer -->|Changes Requested| Todo
    Reviewer -->|Human hold or escalation| Blocked
    Reviewer -->|Explicit approval park| Approved["Kanban: Human (awaiting_merge)"]:::kanban
    Approved -->|PR Merged on GitHub| Done["Kanban: Done"]:::kanban
```

> 📘 **Deep-dive reference**: every flow and its exact logic — deterministic engine and agentic workers — is documented step-by-step with Mermaid diagrams in [`docs/FLOWS.md`](docs/FLOWS.md).
> 🛠 **When something breaks**: follow the incident playbook in [`docs/DEBUGGING.md`](docs/DEBUGGING.md) — SQLite decision-trail queries, symptom-to-layer routing, and environment gotchas.
>
> [!IMPORTANT]
> **Documentation Sync Rule (for Agents & Contributors)**
> Whenever you change architecture, task lifecycle/states, CLI commands, API behavior, or UI workflows, you **must** update all three documentation surfaces in the same change:
> 1. **`docs/`** (e.g., [`docs/FLOWS.md`](docs/FLOWS.md), [`docs/DEBUGGING.md`](docs/DEBUGGING.md), and relevant design docs)
> 2. **`README.md`** (symlinked as `AGENTS.md`)
> 3. **Dashboard Instruction Pages** ([`dashboard/src/views/InstructionsView.jsx`](dashboard/src/views/InstructionsView.jsx)) — and rebuild the bundle with `npm run build` (`dashboard/dist/index.js`, `dashboard/dist/style.css`).

---

## Core Principles

| Pillar | Description |
|---|---|
| **24/7 Autonomous Factory** | Continuous agile iterations with rolling handoffs and parallel execution. |
| **Anti-Overengineering & Simplicity** | Built-in Ponytail philosophy ("Ladder of Laziness"): favors standard libraries, minimal surgical diffs, dead code elimination, and zero speculative bloat across all roles. |
| **Multi-Repository Project Workspaces** | Project boards link one or more equal Git repositories side-by-side with explicit board slugs, cross-service architecture prompts, and per-repository precommit/OpenWiki tooling. |
| **Plugin-First Architecture** | Self-contained Hermes plugin with zero external Node.js or `hermes-profile-manager` dependencies. |
| **Isolated Profiles** | Profiles are cleanly namespaced (`zf-orchestrator`, `zf-goldfish`, `zf-builder`, `zf-reviewer`) in `~/.hermes/profiles/` and never clash with personal user profiles. |
| **Isolated Git Worktrees** | Every task runs in its own dedicated Git worktree (`~/.zerofactory/workspaces/<board>/worktrees/<task_id>`). Sibling repositories on the board check out side-by-side. Agents never touch `main` directly. |
| **Thematic Continuous Review** | Layered code review capping at 2 focused rounds (Correctness & Tests → Verification & Polish), then, only with `ZEROFACTORY_REVIEW_CAP_ARBITRATION=1` and a `zf-gatekeeper` profile installed, arbitration by the gatekeeper (fix / merge / escalate). A park at the cap waits on a person and holds through PR conflicts and stale GitHub review state. The dispatcher can record reviewer approval even while an earlier request-changes review still stands; that does not mean the current PR is ready to merge. The arbitration deadline uses GitHub's timestamp for the request comment, never the host clock. |
| **Deterministic Precommit Gate** | Standardized format ➔ build ➔ test pipeline (`.zerofactory/precommit.sh`) ensuring zero broken builds or lint errors before PRs. |
| **Self-Healing & Autonomous Recovery** | 3-tier fault tolerance: deterministic process reaping (0 tokens), diagnosis by `zf-orchestrator` (at most 1 attempt), and human review through the CLI and web UI. Recovery does not override checkout safety. |
| **OpenWiki Context Optimization** | Machine-readable architecture wiki (`openwiki/`) that slashes agent context bloat and exploratory tool calls by 30–40%. |
| **Mem0 Vector Memory Substrate** | Hybrid semantic vector memory powered by Mem0 + embedded Qdrant with dual embedder support (FastEmbed 100% local ONNX CPU or OpenAI). Auto-extracts repository lessons upon task completion / PR merge, with dual-write to `kanban.db` SQLite. |
| **Durable Kanban Storage** | Embedded SQLite backend with Write-Ahead Logging (`WAL` mode) and a glassmorphic web dashboard UI. |

---

## The Specialist Team

Zero Factory automatically provisions and maintains four specialized agent profiles:

| Profile | Role | Core Responsibilities |
|---|---|---|
| **`zf-orchestrator`** | Pipeline Overseer & Elephant Planner | Manages the Kanban board, oversees goal decomposition, drafts technical specifications in triage, performs autonomous stuck task triage and self-recovery with builder guidance, autonomously scans repositories for tech debt using the Ponytail ladder of laziness, and escalates blockers. |
| **`zf-goldfish`** | Spec Auditor & Gatekeeper | Conducts zero-context adversarial reviews on drafted specifications during sequential triage (Ponytail 7-Rung Ladder of Laziness & Acceptance Criteria), surfacing blockers and nits before human sign-off. |
| **`zf-builder`** | Senior Software Engineer | Writes clean code and tests using surgical, token-efficient diffs (Ponytail Ladder of Laziness), operates inside automated Git worktrees, and ships features rapidly. |
| **`zf-reviewer`** | Quality Gatekeeper | Conducts thematic code reviews on GitHub Pull Requests (Correctness & Tests → Verification & Polish, up to 2 rounds), verifying test adequacy, performance, and architecture. |

---

## Quick Start & Installation

### 1. Install Plugin into Hermes
Install directly through Hermes plugin management:
```bash
hermes plugins install hotcode-dev/zerofactory
```
*(Alternatively, clone this repository directly into `~/.hermes/plugins/zerofactory`)*

### 2. Initialize Profiles & GitHub Auth
Create the `zf-*` agent profiles (`zf-orchestrator`, `zf-goldfish`, `zf-builder`, `zf-reviewer`) and verify GitHub CLI authentication:
```bash
hermes zerofactory setup
```
Configure LLM API keys (and optional `GH_TOKEN`) in `$HERMES_HOME/profiles/zf-*/.env` if not inherited globally.

#### UI test & dashboard build dependencies

For Playwright UI tests and dashboard builds, provision the optional local dependencies from the repository root:
```bash
uv pip install --python "$(command -v python3)" playwright
python3 -m playwright install chromium
npm ci
```
The active Python environment may be uv-managed and have no `pip` module, so use `uv pip` rather than `pip install`. The precommit test phase checks these requirements and prints remediation commands when they are missing; missing UI dependencies warn but do not fail environments that intentionally skip browser tests.

### 3. Start the Dispatcher & Open the Kanban Dashboard
The dispatcher is opt-in (disabled by default on plugin load). Start it explicitly in a terminal, or enable `auto_start_dispatcher` in Settings: the gateway process then starts it when it loads the plugin. No other process starts it on its own, the dashboard included — it keeps its explicit "start dispatcher" control:
```bash
hermes zerofactory start
```

Run dispatch from the default Hermes profile, not a `zf-*` profile (including
auxiliary profiles such as `zf-gatekeeper`). If the dashboard itself is running
under a `zf-*` profile, `POST /dispatch/run` skips the shared board without
changing tasks and returns `skipped: true` with reason `dispatcher_disabled`.

Workers run with normal profile approval settings by default
(`allow_unattended_approvals: false`).

#### Open the board

- **Hermes Webapp and Hermes Desktop.** Zero Factory runs inside the app.
  Run `hermes webapp` or open Hermes Desktop. Use the Hermes home where you
  installed Zero Factory. In the app's plugin settings, enable **Zero Factory**
  under **Runs in the app** if it is not already enabled there. Then select
  **Zero Factory** in the sidebar.
- **Legacy Hermes dashboard.** Run `hermes dashboard` and open
  `http://localhost:9119/zerofactory` in your browser.
- **Standalone dashboard.** Start the [standalone dashboard](#standalone-dashboard-and-external-worker-adapter)
  and open `http://127.0.0.1:9119/` in your browser. Use `/`, not
  `/zerofactory`.

In Hermes Webapp and Desktop, **Open Chat** opens the session on the machine
and profile it came from. In the legacy Hermes dashboard, **Open Chat** opens
in the same tab. The standalone dashboard does not offer **Open Chat**.

**Escape** closes only the frontmost dialog, leaving any draft in the dialog
underneath intact. Page scrolling resumes after the last dialog closes.

In Hermes Webapp and Desktop, failed requests show the API's error detail first.
If the API provides no message, the dashboard shows the HTTP reason or code
instead of the raw response. Connection errors still show what went wrong.
The dashboard waits up to 2 minutes 30 seconds for **Test Clone**, and up to
20 minutes each for **Run Dispatcher** and **Run Now** in the cron panel.
These limits only change how long the dashboard waits for a response, not
backend time limits or cancellation behavior. Other requests keep their defaults.

Board cards and task details show the same pipeline status, reason, and
suggested next action. The Running lane does not prove that a worker is active,
and expired worker or packaging activity becomes unconfirmed.
A generic linked hold or explicit human hold normally shows **Human action
required** with **Inspect the task activity.** An explicit approval park shows
**Waiting for Merge** only when fresh, trusted GitHub evidence for the current
PR and head confirms it is ready for manual merge. Missing, stale, or
inconclusive evidence for an otherwise eligible approval park yields **Check
PR**. A PR link or an auto-merge setting is not approval. Verify the current PR
on GitHub before merging.

Use **Move to Human** on a task with a linked open PR to pause review-driven
work, even without entering a reason. Neither reviewer approval nor a request
for changes releases the hold. Use **Move to Todo** or **Recover** to release
it when checkout safety permits. Deferred feedback for the same PR head is
handled before new builder work starts and still counts toward the PR's review
cap. If the head advanced while held, the release queues a fresh review instead
of replaying the old verdict.

In legacy packaging, if the task is held, recovered, or otherwise changed
during validation, the attempt stops before staging or committing. If the task
changes during the target branch merge, the attempt stops before pushing.

Task detail's **Discussion & Activity** shows the total stored comment count and
opens with the newest 99 comments, displayed oldest first. Use **Load older
comments** to prepend earlier pages without losing the latest messages. The
task-detail and comments GET APIs cap each page at 99 and return a cursor for
older comments; [see the API flow](docs/FLOWS.md#dashboard-discussion-and-interview-reads).
Grill-with-Docs questions and replies are loaded separately, even when they are
older than the discussion page. No comments are removed.
Native Hermes protected-write requests and outcomes can appear in the owning
worker task's discussion and activity, with a best-effort local Linux desktop
notification. Separate writes to the same file get separate notices. These
notices cannot approve a write or move a task; only the native Hermes prompt can
grant approval.
GitHub review feedback is mirrored by record ID, not by text. The dispatcher
remembers confirmed REST/GraphQL ID pairs. A new GraphQL-only record waits only
if a previously mirrored numeric ID of the same type still lacks a confirmed
node ID; once the IDs are paired, partial REST responses do not hold up new
feedback. Mirroring keeps successfully read pages when a later page fails;
arbitration verdicts still require a complete conversation read.

### Legacy checkout safety

Installing or upgrading Zero Factory does not activate this guard. Activation
is a separate, one-way installation change: obtain owner approval and stop
and drain all old-version dispatcher, dashboard, and CLI writers first. Even
without explicit activation, Zero Factory holds the installation if it cannot
trust the shared stop-marker storage or verify that the guard marker is absent.
Board settings and task edits cannot override the hold.

While held, ordinary legacy workers do not start. Zero Factory refuses
**Recover**, runnable moves such as **Move to Todo**, and packaging, changes,
or removal of existing legacy checkouts. Existing holds stay in place. A
Hermes interrupt, idle or ended session, missing PID, or human hold does not
prove that Hermes can no longer write. The guard does not revoke Hermes access
or certify an existing checkout, even if it looks clean or its history is
unknown.

Leave guarded checkouts in place. Task status and read-only PR checks remain
available. The [native lane](#native-tasks-on-the-zero-factory-board) still
packages through its own broker, which seals and drains the builder before
admitting the packager. Publication still requires explicit approval of the
exact artifact. The published PR's designated reviewer gets one launch
attempt in a separately provisioned fresh checkout, never a retry in place.
Older review workers can safely defer under the legacy checkout guard.

### Standalone dashboard and external worker adapter

The API and a lightweight task dashboard can run without the Hermes dashboard.
With FastAPI and Uvicorn installed, run this command from the repository root:

```bash
python -m dashboard.standalone --host 127.0.0.1 --port 9119
```

Open `http://127.0.0.1:9119/`. The dashboard is at `/` and the REST API is at
`/api/plugins/zerofactory`. The standalone page always uses a dark background
and readable light text, regardless of your browser theme. The embedded
dashboard keeps its existing colors.

Standalone mode has no login and accepts only loopback IP addresses for
`--host`. For state-changing browser requests, standalone
mode rejects cross-site/same-site Fetch Metadata, validates the HTTP Host as
`localhost` or a loopback IP, and requires any supplied `Origin` to be a valid
origin matching the request scheme, host, and port. Headerless non-browser API
clients remain supported, so this is a browser CSRF boundary, not authentication.
GitHub issue sync is POST-only (`/boards/{slug}/sync-gh-issues`); the legacy GET
form is no longer available.

Workers default to Hermes. Prompts are written to a private UTF-8 file under
`$HERMES_HOME/logs/worker_<task_id>.<group_token>.prompt` and supplied on stdin; Hermes reads
the file with `--query-file`, so prompt size is not constrained by command-line
argument limits. To use an external foreground worker, set
`ZEROFACTORY_WORKER_COMMAND` to its executable and `ZEROFACTORY_WORKER_ARGS` to a
JSON argv array. Supported placeholders are `{prompt_file}`, `{prompt}`,
`{task_id}`, `{workspace}` and `{role}`. Prefer `{prompt_file}`; `{prompt}` remains
as a legacy alias but now expands to the prompt file path, never the prompt text.
The file is also available through the worker's stdin. For example, configure a
worker that supports a prompt-file option with
`ZEROFACTORY_WORKER_ARGS='["--prompt-file", "{prompt_file}"]'`. Exit status
alone does not complete a builder task: the worker must end with
`ZF_WORKER_STATUS: COMPLETE` or `ZF_WORKER_STATUS: BLOCKED - <reason>` (or
record an accepted `move done` completion handoff). Adapter stdout has no
Hermes answer frame, so its marker is read from the last non-empty line of the
run's output; any other final line uses the worker failure budget, and a
blocked marker parks the task for human review. Zero Factory retains worktree,
SQLite, timeout, reaping and recovery ownership; the adapter contract does not
assume worker-specific session APIs.

### Standalone Linux checkout worker (offline only)

`native_worker.py` is a local CLI for running a command against a disposable
checkout and handing that checkout to a successor. It does not integrate with
the live dispatcher, board, dashboard, or Hermes Gateway. It is not a
replacement for Hermes or a production worker backend. The sandbox has no host
network, no host home, and no host cgroup access. Commands needing credentials,
remote model calls, or network installs will not work.

Run it only from an authenticated, trusted local administrator session. The
CLI adds no login or authorization layer; the administrator controls the
filesystem paths, delegated cgroup subtree, and which commands get a turn.
Provide three pre-existing, separate directories: an empty private state
directory (mode `0700`), an empty dedicated delegated cgroup-v2 child directory
(not the mount root or a shared service cgroup), and an independent disposable
checkout owned by the same account on a local POSIX filesystem. Do not use a
checkout with bind mounts, submounts, externally shared hard links, special
files, or host service sockets. Do not move the checkout, state, or cgroup
while a broker is active. Keep state, the delegated cgroup, and any input/output
files outside the checkout. All processes that can write the checkout must
coordinate through this broker; it cannot fence an editor, Gateway, or another
host writer that bypasses it. A usable Linux cgroup-v2 delegation and trusted
`/usr/bin/bwrap` with the required namespace support are mandatory; there is
no unsandboxed fallback.

From the project root, use the same paths for every call:

```bash
native=(python3 native_worker.py --state "$state" --cgroup "$cgroup" --workspace "$checkout")
"${native[@]}" init
"${native[@]}" status
# Set incarnation and number from the JSON returned by init or status.
"${native[@]}" --input "$prompt_file" --output "$log_file" run "$incarnation" "$number" -- \
  /usr/bin/sh -c 'cat > /workspace/result'
"${native[@]}" advance "$incarnation" "$number"
```

`run` admits one command per generation, in `/workspace`, and returns its exit
status. `--input` supplies stdin and `--output` captures stdout and stderr;
omitting either sends the corresponding streams to `/dev/null`. Use regular
files without hard-link aliases outside the state, cgroup, and checkout
directories. The output path must be new for each run; a failed launch can
leave an empty output file. `advance` can run from a separate terminal while
a worker is live. It seals the specified generation, kills and drains its
cgroup (including detached children), then prints the next generation as
JSON. A stale generation cannot run or advance again. If the old cgroup cannot
be drained, no successor is issued. A checkout can belong to only one native
broker binding, even if a second broker uses another state directory, cgroup,
or mode. The account's checkout reservation survives broker restart; do not
remove it to force a handoff or reuse the checkout. Leave the `native-worker`
cgroup anchor in place until the broker is permanently retired and all
generation cgroups have been drained and removed.

If you ran a pre-release broker without checkout-wide reservations, drain
every old generation using that same executable before switching versions.
Use a fresh checkout, state directory, and cgroup for the new broker. Do not
run the old and new brokers against the same checkout.

The real Linux acceptance test is opt-in. Point `ZF_NATIVE_TEST_CGROUP` at an
empty disposable delegated subtree (never your session cgroup) and run
`python3 -m pytest tests/unit/test_native_worker.py`. It creates and cleans up
its own child cgroup and uses a temporary checkout.

### Standalone Linux dispatch and packaging (offline only)

`native_pipeline.py` is an opt-in, local dispatch-to-commit workflow. It
does not use Hermes, providers, the existing dispatcher, or a task board.
It never pushes, creates a pull request, or merges. Use the Linux sandbox
prerequisites and the trusted local operator model from the checkout worker
above, but reserve a **fresh** private state directory and dedicated delegated
cgroup for this pipeline; do not reuse a `native_worker.py` binding.

Prepare a disposable ordinary Git repository with its own `.git` directory
and an existing baseline commit. Do not use a linked worktree or a checkout
that shares Git metadata or objects with another repo. Start with a clean
checkout: a successful package stages its contents, including any pre-existing
changes. Do not let editors, Hermes, or other host processes write to the
checkout while the pipeline owns it.

```bash
pipeline=(python3 native_pipeline.py --state "$state" --cgroup "$cgroup" --workspace "$checkout")
"${pipeline[@]}" init
# Set incarnation and builder_number from init's JSON; builder_number is 1.
"${pipeline[@]}" --output "$dispatch_log" dispatch "$incarnation" "$builder_number" -- \
  /usr/bin/sh -ec 'printf "%s\n" ready > result.txt'
"${pipeline[@]}" --output "$package_log" package "$incarnation" "$builder_number" -- \
  /usr/bin/sh -ec 'test "$(cat result.txt)" = ready'
"${pipeline[@]}" status
```

`init` and `status` report `incarnation`, `number`, and `phase`. `dispatch`
runs the supplied local command in `/workspace`. `package` takes the original
builder ticket and requires a recorded successful dispatch. It seals and
drains the builder's cgroup, including any detached processes, before admitting
the packager in a separate cgroup. The required local check runs before staging
or committing; choose a check that verifies the intended changes. On success,
Git creates a local commit inside the sandbox with hooks disabled, and `status`
reports `packaged`. A failed or unconfirmed check or commit does not establish
packaging success; do not assume leftover files or even a local commit are a
success receipt. Once a packaging command has been admitted, it cannot be
retried on that ticket.

For `dispatch` and `package`, `--input FILE` supplies stdin and
`--output NEW_FILE` captures stdout and stderr. Omitted streams go to `/dev/null`. Use
regular files outside the state directory, cgroup, and checkout, and a fresh
output path for every invocation. To stop a run, use `cancel INCARNATION NUMBER`
with the **current** ticket from `status`, not necessarily the original builder
ticket. Cancel prevents further packaging immediately. `cancelling` means the
drain was interrupted: retry `cancel` with the same ticket until it reports
`cancelled`. A failed builder is drained without granting packaging; if the
phase is `drain_required`, use `cancel` with the current ticket to finish cleanup.
Inspect or discard an unsuccessful checkout separately; the pipeline is not
a rollback mechanism. As with the checkout worker, leave the cgroup reservation
in place until permanently retiring the binding.

To run the real offline acceptance tests, point `ZF_NATIVE_TEST_CGROUP` at an
empty disposable delegated subtree and run
`python3 -m pytest tests/unit/test_native_pipeline.py`.

### Native tasks on the Zero Factory board

The scheduler's native lane is off by default. It runs the same offline
dispatch-to-commit pipeline; the Hermes dashboard can display its progress,
but Hermes is not required to execute it. The standalone dashboard displays
the same status.

**Report-only intake queue.** On the trusted operator host, create a private
queue directory (mode `0700`) and an operator-owned profile JSON file (mode
`0600`). Use absolute paths for `--db`, `--queue`, and `--profiles`; `--db`
must point to an existing board database. Profiles are named objects with
exactly the fields below. Set the board slug, repository alias, Git URL, and
target branch to the configured values, and use the full lowercase 40-hex
base commit ID. Both argv arrays must be nonempty and contain valid
arguments. Use only trusted operator recipes, not secrets or task text.

```json
{
  "example": {
    "board_slug": "example",
    "repo_alias": "app",
    "git_url": "https://github.com/example/app.git",
    "target_branch": "main",
    "base_sha": "0123456789abcdef0123456789abcdef01234567",
    "builder_argv": ["/usr/bin/make"],
    "check_argv": ["/usr/bin/make", "check"]
  }
}
```

```bash
python3 -m dispatcher.native_intake_queue --db "$db" --queue "$queue" \
  --profiles "$profiles" submit --task "$task_id" --profile example
python3 -m dispatcher.native_intake_queue --db "$db" --queue "$queue" \
  --profiles "$profiles" report
```

`submit` saves one immutable private request for the explicitly selected
task and profile. Both must be identifiable, but the task need not be
eligible to save the request. The request pins the existing database, the
task's creation event and timestamp, and the exact named profile, including
its repository, base, and recipe. Identical submissions are idempotent;
changed bindings cannot overwrite the request. The queue does not store,
print, or run the profile's command arguments.

`report` reads only saved requests, not all board holds, and uses one
read-only SQLite snapshot. It prints a JSON array with one entry per saved
task: `task_id`, `profile`, `base_sha`, and `status` (`eligible` or
`rejected`), with `reason` on rejection. It rejects a replaced task, a
changed database or profile binding, repository or board policy drift
(including auto-merge being on), a task already enrolled or retired, or a
task that fails enrollment's pristine metadata or activity checks.

`eligible` means board, task, and policy preflight passed at that point in
time. It is not authorization to enroll, a reservation, or proof about a
workspace, keeper, or Git ref. Neither command changes board metadata or
activity, provisions a checkout or service, starts work, enrolls or releases
a task or hold, publishes a package, or merges a PR. Actual local intake,
publication approval, and merge approval remain separate.

**Check one prospective human-held card.** Before saving a request for a
native held canary, pass the exact task ID and reviewed profile digest:

```bash
python3 -m dispatcher.native_intake_queue --db ABS --queue ABS --profiles ABS \
  preflight --task ID --profile NAME --profile-digest HEX
```

This read-only check evaluates one explicitly named, ordinary `blocked/human`
card. It saves no request, enrolls nothing, and does not change the card or
its hold. For unsupported metadata, it reports the key names, not their
values. It does not verify the offline seed or target head, and a passing
result is not approval. Omit `dedup_key` and `target_repos` when creating a
native held canary. If a held request is rejected for unsupported metadata,
preserve it and its hold; selecting a fresh card requires separate
authorization. See the [operator runbook](docs/INTAKE_RUNBOOK.md#preflight-one-prospective-human-held-card).

**Queue for native intake (board, opt-in).** Disabled by default, this
action saves a durable private nomination for one eligible Todo without
changing the card, its status, or its history. Configure the dashboard
server with `ZEROFACTORY_NATIVE_NOMINATIONS` (absolute private inbox,
mode `0700`), `ZEROFACTORY_NATIVE_NOMINATION_PROFILES` (absolute private
profiles JSON file, mode `0600`), `ZEROFACTORY_NATIVE_NOMINATION_PROFILE`
(the one reviewed profile name), and `ZEROFACTORY_NATIVE_NOMINATION_DIGEST`
(its exact lowercase 64-hex digest). Keep the inbox on a writable (not
read-only) mount, separate from any intake queue. The board offers the action
on a Todo only if the private
inbox path and the single pinned reviewed profile pass the dashboard's
read-only configuration check when the card is opened. The check does not
establish task eligibility or grant approval; submission checks the
configuration again. Each immutable `<task_id>.json` pins the reviewed profile,
base, and original card creation timestamp and event ID. Nothing consumes
this inbox automatically. The action does not schedule work, run base or
seed preflight, call `submit-todo`, or change any hold or approval gate.
See the [operator handoff](docs/INTAKE_RUNBOOK.md#capture-a-board-nomination)
for shadow review and separately approved local execution.

**Preview nominated Todos.** Use
[`dispatcher.native_intake_selector`](docs/INTAKE_RUNBOOK.md#preview-nominated-todos-without-submitting)
to check an explicit task-to-profile list, the target head, and the offline
seed before submission. It reports eligibility without holding, queuing, or
enrolling any task.

**Run one approved inbox handoff (optional).** After separate operator
approval, stage one `approval.json` in an operator-owned single-slot inbox
(mode `0700`), separate from board nominations, the scheduled canary
inbox/queue, and runner state. The offer must be an operator-owned regular
file with one hard link and mode `0600`. It is a JSON object with exactly
six string fields: `db`, `profiles`, `seed`, `nomination`, `state_root`
(all absolute canonical paths outside the inbox), and `approval_sha256`
(the 64 lowercase hex characters recorded when approving the exact
original nomination bytes, not a selector snapshot or profile digest).

```bash
python3 -m dispatcher.native_intake_manual_consumer --inbox "$inbox"
```

Run manually once per invocation. An empty inbox returns `{"status":"idle"}`.
A nonblocking inbox lock excludes concurrent invocations; the private
`active.json` pin survives exit or interruption. Keep `approval.json` and
the original nomination unchanged. Repeat only the same command and inputs
to observe or resume; do not clear an ambiguous attempt or start it under
new state. Only verified `status: packaged` with `drained: true` clears the
active pin and lets the operator replace the offer. Repeating the completed
offer reports the same attempt, not a new one.

An offline clone timeout during the read-only seed preflight creates no
native attempt. After reservation, a timeout preserves the exact approval,
the active pin, and any partial checkout for operator diagnosis. Retrying
the exact inputs refuses an unconfirmed reservation rather than recloning
or cleaning it up.

The [runbook](docs/INTAKE_RUNBOOK.md#run-one-approved-inbox-handoff) covers
approval and recovery, and distinguishes the
[raw named-file handoff](docs/INTAKE_RUNBOOK.md#run-the-raw-named-file-handoff)
(`dispatcher.native_intake_handoff`), which has no manual inbox. Neither
path scans board nominations, enables a timer, releases existing holds,
changes approval gates, publishes, or merges. Follow the
[dashboard overlay requirement](docs/INTAKE_RUNBOOK.md#retire-the-temporary-hermes-dashboard-overlay)
before any separately authorized lift of the legacy checkout fence.

**Run one approved inbox offer automatically (optional).** The one-shot
command for an external scheduler is separate from the manual command
above and from the scheduled canary queue:

```bash
python3 -m dispatcher.native_intake_scheduled_runner --inbox ABS --receipts ABS
```

Use existing operator-owned directories (mode `0700`) with absolute
canonical paths. Keep the receipt directory separate from the inbox,
handoff state root, offline seed, and every named input, including through
bind mounts. The runner uses the same inbox lock and only the operator's
`approval.json`; it does not scan for or create offers. `busy` means
nothing advanced; `enrolled`, `starting`, and `running` mean progress,
not completion. A nonzero exit with a stderr diagnostic calls for operator
review; preserve the offer, original nomination, state, and any active pin.

After verified `packaged` with `drained: true`, the runner makes a
private, append-only receipt durable before removing the active pin or
reporting the package. The receipt is keyed by the SHA-256 of the exact
`approval.json` bytes and records completion even if stdout is lost.
Repeat the same invocation after interruption: with no receipt, it
re-verifies the pinned attempt; with a receipt and a matching pin, it
re-verifies the same drained task, base, and commit before removing the
pin and returning `already-recorded`. A valid receipt for an unchanged
offer without a pin returns `already-recorded` without rerunning the
handoff. See the
[scheduled runner runbook](docs/INTAKE_RUNBOOK.md#run-one-approved-inbox-offer-automatically)
for recovery. This command does not install or activate a schedule, release
existing holds, lift the legacy checkout fence, change any approval gate,
publish, or merge.

**Launch intake for one approved envelope (optional).** On the trusted
operator host, pass one separately approved envelope by name:

```bash
python3 -m dispatcher.native_intake_approval_launcher --approval ABS \
  --approval-sha256 HEX --inbox ABS --receipts ABS [--wait-seconds N]
```

Use an operator-owned regular envelope file (mode `0600`, one hard link)
outside the separate, existing operator-owned inbox and receipt directories
(mode `0700`), which must be on the same filesystem mount. Use absolute canonical
paths. Pass the separately recorded SHA-256 of the exact envelope bytes as
`--approval-sha256`; the envelope's `approval_sha256` field still pins the
original nomination bytes.

The launcher stages only those approved bytes and uses the scheduled runner
under the same inbox lock. An overlapping invocation returns `busy` without
advancing anything. The launcher observes only this offer for up to 120
seconds by default (`--wait-seconds` takes an integer from 1 to 300); the
limit does not interrupt an operation already in progress. Timeout, queue
contention, or mismatched evidence causes a nonzero exit with a diagnostic.
The launcher preserves any staged offer and pin and does not stop a worker
or pick up other work. Retry only with the same inputs. Only verified
drained `packaged` or a valid `already-recorded` result retires the exact
staged offer after the active pin is gone. The launcher atomically moves
it to `<approval-sha256>.approval` in the receipt directory without
replacing an existing file, beside the durable `<approval-sha256>.json`
receipt. It keeps the original envelope; with an empty inbox, a replay
validates the archived offer and receipt without restaging, starting work,
or writing a second receipt. If an archive exists and the inbox is not
empty, the launcher refuses and preserves both.

See the [approval launcher runbook](docs/INTAKE_RUNBOOK.md#launch-intake-for-one-approved-envelope).
The launcher neither creates approvals nor scans the board for work. It
does not install or activate a schedule, resume the scheduled canary lane,
release existing holds, lift the legacy checkout fence, or change
publication or merge gates.

**Record and hand off one approved envelope (optional).** On the trusted
operator host, separately review and approve the final envelope and retain
the SHA-256 of its exact bytes. Running this command is the operator's
explicit decision to record that approval and attempt one handoff:

```bash
python3 -m dispatcher.native_intake_approval_record --approval ABS \
  --approval-sha256 HEX --event ABS --inbox ABS --receipts ABS [--wait-seconds N]
```

Use the previously recorded outer digest, not the nomination digest or a
fresh digest to accept changed bytes. Use absolute canonical paths and an
existing operator-owned event parent (mode `0700`) outside the launcher's
private inbox and receipt directories. The recorder verifies the private
envelope against the supplied pin and durably records a private sibling
delivery binding before the private event (both mode `0600`). It replaces
neither file and then hands the event directly to the existing hook.
After interruption, retry only the exact command with the same inputs and
directories; keep both records and the original envelope unchanged. The
launcher receipt acknowledges verified local packaging; the archive
preserves the exact offer for replay. The event is not that acknowledgment.
See the [recorder runbook](docs/INTAKE_RUNBOOK.md#record-and-hand-off-one-approved-envelope)
for recovery and preparing a fixed launcher wrapper from a clean release
checkout without installing or activating it.

This one-shot action can produce only a local native package, not approval
to publish or merge it. It does not scan queues, select nominations, retry
automatically, advance to another event, activate production intake,
install a service or timer, release existing holds, lift the legacy
checkout fence, or change any gate.

**Preview one approval event without submitting.** On the trusted operator
host, point the report-only bridge at one existing private, canonical v1
approval event and supply the independently recorded outer envelope digest:

```bash
python3 -m dispatcher.native_intake_approval_shadow --event ABS \
  --approval-sha256 HEX --db ABS --profile NAME --profile-digest HEX
```

The outer digest must match the event's pin and the exact envelope bytes.
The explicit database, profile name, and reviewed profile digest bind the
check to one board and repository recipe. The bridge checks current task
eligibility, pinned target base, and offline seed. It returns JSON with
`status: would-submit`, `task_id`, `profile`, `base_sha`, and
`approval_sha256`, or `status: refused` with a reason and a nonzero exit
for stale, unknown, or mismatched inputs. See the
[preview procedure](docs/INTAKE_RUNBOOK.md#preview-one-approval-event-without-submitting).

`would-submit` is advisory, not proof of approval. The bridge does not
stage an offer, launch or enroll work, arm a lane, enable automation,
authorize publication or merge, or change holds or gates. It subscribes
to nothing; do not deliver an event solely to preview it.

**Submit separately approved envelopes through one operator lane.** The
[reusable submit command](docs/INTAKE_RUNBOOK.md#submit-through-one-operator-lane)
records each approval in its own directory, while sharing one private inbox
and receipt directory. It starts only the exact approval you name. A paused
lane starts nothing; a timed-out or interrupted submission reserves its lane
until the exact approval is reconciled. There is no board trigger or automatic
advance.

**Run the lower-level runner directly.** The
[one-nomination runner](docs/INTAKE_RUNBOOK.md#run-one-restart-safe-handoff)
requires an explicitly approved card creation, recipe and base. It uses a
dedicated private queue, resumes only that exact request, and stops at a
verified local package. It does not install a timer, publish, or merge.

**Submit a fresh Todo to native intake.** On the trusted operator host,
use `submit-todo` with the reviewed profile digest:

```bash
python3 -m dispatcher.native_intake_queue --db "$db" --queue "$queue" \
  --profiles "$profiles" submit-todo --task "$task_id" --profile example \
  --profile-digest "$profile_digest"
```

This explicit action places one pristine, unlinked Todo on a native intake
hold and saves its request. Only the original queue directory and exact
request, including the reviewed profile and base, can admit that held
Todo. The queue report and status reject mismatched pending requests.
The command does not release any existing hold, start a worker, publish,
or merge. An already-running consumer may pick up the queued request on
its next pass. Use `submit` instead for report-only preflight. See the
[operator runbook](docs/INTAKE_RUNBOOK.md) for interruption handling.

 **Intake status and base freshness.** See the
 [intake operator runbook](docs/INTAKE_RUNBOOK.md) for scheduled readiness,
 incident handoff, and base rotation. On the trusted operator host, use
 absolute paths, including the consumer's persistent attempts directory:

```bash
python3 -m dispatcher.native_intake_status --db "$db" --queue "$queue" \
  --profiles "$profiles" --attempts "$attempts"
```

The command is read-only and returns one JSON object with `profiles` and
`requests`. It lists only explicitly saved requests. A valid pending
request is `queued`; a `rejected` request has a reason. Status and the
consumer both refuse malformed request files, including JSON with
duplicate keys. `attempted` means a durable attempt marker exists without
a native enrollment record; it is not proof of failure. Native rows show
`enrolled` (native phase `queued`), `starting`, `running`, `held`,
`packaged`, `cancelled`, or `retired`, plus `drained` and a reason when
available. Only rows with `status: retired` include `retired_phase`. It
reports the archived phase (`held`, `packaged`, or `cancelled`) and does not
verify publication, a packaged commit, or keeper release.

The daily metrics report lists `starting` and `running` native jobs under
**Native Intake In Flight**, not **Active Blockers**. The task's board hold
and column, board column counts, and publication and merge gates are unchanged.
The last-24-hour completion count includes completions exactly 24 hours
before the report and excludes completions timestamped after the report time.

By default the command is offline and every profile's base is `unchecked`.
Add `--check-base` to compare each pinned `base_sha` with the head of its
configured target branch on public GitHub over HTTPS without credentials.
The result is `current` for a match, `stale` for a mismatch, or `unknown` when
the head cannot be checked, such as for a private, unavailable, or unsupported
repository. `unknown` does not mean `current`. `stale` is advisory and
changes no submission, enrollment, publication, or merge gate. After `main`
advances, rotate the pinned seed and profile to the reviewed new base and
update the timer's fixed profile digest before accepting new work.

**Alert-only intake monitoring.** On the trusted operator host, create a
separate private directory (mode `0700`) for monitor state. Run periodically
as the intake account with absolute paths:

```bash
python3 -m dispatcher.native_intake_monitor --db "$db" --queue "$queue" \
  --profiles "$profiles" --attempts "$attempts" --state "$monitor_state"
```

The monitor prints one JSON line when an alert opens, resolves, or leaves
the monitored inputs (`unwatched`). A handoff is not a recovery: before
switching inputs, record who will follow up on open alerts and preserve the
old queue and attempts. The monitor checks the public target head, timer,
consumer, and dispatcher. Held requests alert immediately with the recorded
reason; queued requests, ambiguous attempts, and stalled enrollment or startup alert
after `--grace-seconds` (default: 600). A stale base alerts immediately; two
consecutive unknown head checks alert separately. Set `--max-timer-age-seconds`
(default: 300) above the timer's normal interval. Consumer failures alert
immediately. A successful completion requires a recorded normal exit with
status zero and a successful service result after the consumer has finished
starting. The monitor remembers the last observed success for the current
boot and consumer unit, but still reports later failures. Without that
evidence, a no-completion alert opens unless the loaded timer is within
that interval of its recorded activation. An observed failure clears only
after a newer successful exit. A service reset, an in-progress activation,
or a timer restart is not recovery evidence.
Only monitor state is written. Nothing is retried, released, enrolled,
published, or merged.

**Desktop alert delivery.** Run the separate
`python3 -m dispatcher.native_intake_delivery --state "$delivery_state"`
periodically as the same user, with an existing private directory (mode
`0700`) distinct from monitor state. It forwards alerts, recoveries, and
handoffs from `zerofactory-intake-monitor.service` to the local desktop.
Keep the delivery state across runs so failed sends can be retried
from the journal. The delivery job also warns if the monitor stops
completing. A watchdog alert resolves only after delivery observes a
recent successful monitor completion; startup grace is not recovery.
This same-host check cannot notify during host or user-manager outages,
and desktop delivery requires a running notification daemon.

**Optional off-host heartbeat.** The standalone sender template
`ops/systemd/user/zerofactory-intake-heartbeat.service` and the monitor's
`ops/systemd/user/zerofactory-intake-monitor.service.d/heartbeat.conf`
`OnSuccess=` drop-in ship dormant: neither is installed or enabled by
default. They leave the existing monitor unit and timer intact and add no
timer, board, hold, or gate changes. The sender is not started by hand: it
sends one empty HTTPS GET only after the monitor completes an observation
successfully, even if that observation reports alerts. A received ping is
evidence of host and user service manager reachability and monitor
completion, not of task health. Pin the sender to the reviewed release and
use systemd `LoadCredential=` with an owner-only URL file (mode `0400` or
`0600`) in a private directory (mode `0700`). Treat the URL path as a secret:
never paste the URL and share only nonsecret diagnostics. Get separate
approval for an isolated off-host recipient test and, after that test,
explicit approval for production activation. See `docs/INTAKE_RUNBOOK.md`.

**Opt in to scheduled intake for one profile.** Submit and report remain
report-only. An authorized operator can run a separate one-shot consumer
from a user timer on the trusted scheduler host, under the dispatcher account
and with the local intake prerequisites below. This is not a dashboard
control or a change to the dispatcher configuration.

1. Select one named profile for one board repository. Review its exact base
   and recipe. Prepare a trusted private ordinary Git seed with the complete
   pinned base available locally, and a private persistent attempts directory
   (mode `0700`). Use a fresh empty private request queue for activation, not
   a queue with a report-only backlog. Submit only explicitly intended tasks
   to this activated queue.
2. Pin the SHA-256 digest of the selected recipe object, not the whole
   profiles file. The digest uses sorted keys and compact JSON (comma and
   colon separators, no whitespace or trailing newline). For the reviewed
   profile, compute it once and save it as a fixed timer argument:

   ```bash
   profile_digest=$(python3 -c '
   import hashlib, json, sys
   with open(sys.argv[1], encoding="utf-8") as f:
       recipe = json.load(f)[sys.argv[2]]
   data = json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode("ascii")
   print(hashlib.sha256(data).hexdigest())
   ' "$profiles" "$profile")
   ```

   Do not recalculate the pin on every run. Review and explicitly update it
   before scheduling a different recipe or base.
3. Before enabling a new or rotated configuration, run the standalone seed
   preflight with the exact seed, profile, and digest intended for the timer:

   ```bash
   python3 -m dispatcher.native_intake_seed_check \
     --profiles "$profiles" --profile "$profile" \
     --profile-digest "$profile_digest" --seed "$seed"
   ```

   `verified` means an offline temporary clone could check out the pinned
   commit. The seed is not changed. This is a point-in-time operator check,
   not a timer step or an enrollment, publication, or merge gate.
4. Use this command for each pass, with absolute paths:

   ```bash
   python3 -m dispatcher.native_intake_consumer --db "$db" --queue "$queue" \
     --profiles "$profiles" --profile "$profile" --profile-digest "$profile_digest" \
     --seed "$seed" --attempts "$attempts"
   ```

Each pass rechecks saved requests for the selected profile and provisions at
most one eligible explicit request. It reserves a persistent per-task attempt
directory before cloning from the seed, using only local Git file transport:
no network, GitHub credentials, or remote writes. The existing local intake
command owns enrollment; the consumer adds no board comments or activity
before enrollment. It never sweeps holds, releases work, publishes, or merges.

Preserve attempt directories and inspect an interrupted or ambiguous attempt;
the next pass will not retry it. Do not delete a reservation to force a retry.
Pausing the timer prevents future passes but does not cancel one in flight
or any enrolled work. Retirement and keeper release still use the explicit
existing paths below.

**Actual native intake.**

Select one existing, fresh single-repository task from the Dashboard in
`blocked` status assigned to `human`, with no dependencies, prior worker,
checkout, or PR. Pass that task's exact ID to `--task`. Intake binds the
request to the original task; deleting it and creating another with the same
ID does not allow a retry to enroll the replacement. When creating the task
separately through the CLI, use `--repo` and omit `--target-repos`,
`--dedup-key`, and `--files`; those options add metadata that native enrollment
rejects. Use a clean, independent ordinary clone outside the factory's
managed worktrees, with its own `.git` directory and all Git objects available
locally. Do not use a partial clone, a linked worktree, or shared Git objects.

**Automated local intake.** From the trusted scheduler host, run as the
unprivileged account that runs the dispatcher. This requires Linux with a
working user systemd manager, `systemd-run` 258 or newer with
`--expand-environment=no` and `--job-mode=fail`, cgroup v2 delegation, and
the native broker's trusted `/usr/bin/bwrap` and namespace support.
The workspace's Git `origin` URL must exactly match the
repository URL configured on the task's board. Checkout checks, building,
and packaging run offline; prepare any dependencies before intake.
Create an empty, owner-only directory (mode `0700`) for `--job-dir` on private
persistent storage outside the workspace. Use absolute paths for `--db`,
`--workspace`, and `--job-dir`. Supply only trusted operator-selected commands
as JSON argument arrays; never include secrets or pass input from untrusted
users, issues, or task text.

```bash
python3 -m dispatcher.native_intake --db "$db" --task "$task_id" \
  --workspace "$checkout" --job-dir "$job_dir" \
  --builder-argv '["/usr/bin/sh","-ec","printf ready > result.txt"]' \
  --check-argv '["/usr/bin/sh","-ec","test \"$(cat result.txt)\" = ready"]'
```

Intake starts one transient delegated user-systemd service per job (the
keeper), initializes broker state under `--job-dir`, and enrolls only the
named task. Success reports `task_id`, `phase`, and `unit` as JSON. The
command does not run the builder or start the dispatcher. The existing
scheduler runs the builder and packages locally only with the explicit
`ZEROFACTORY_NATIVE_DISPATCH=1` opt-in. Run that dispatcher inside the same
`user@UID.service` cgroup subtree as the keeper, for example as a persistent
`systemd --user` service. An ordinary SSH session scope outside that subtree
does not work, even for the same account. Without the opt-in, enrolled tasks
stay parked rather than falling back to a legacy worker.

For each job enrolled by automated local intake, the dispatcher records one
launch attempt before asking user systemd to start a runner in a transient
service separate from the dispatcher unit. If the start is interrupted or
ambiguous and the original runner does not acknowledge admission within the
bounded window, the dispatcher places the task on human hold
(`runner_start_unconfirmed`) only if it can verify the exact original runner
lock and confirm that the same start attempt is still in the `starting` phase.
If the original lock cannot be verified, the start stays unresolved, further
native admission is blocked, and operator intervention is required. Do not
re-create or reclaim the lock. The dispatcher does not launch another runner.
Only the admitted original runner may build, and it must prove again before
packaging that it still has authority for the exact job and its original keeper.

If only the dispatcher restarts on the same boot and both the admitted runner
and its original keeper survive, the same build or packaging attempt continues.
The restarted dispatcher checks that attempt without launching another. If the
runner or keeper is interrupted, the dispatcher does not retry the job.
An unconfirmed build or packaging outcome stays on human hold.

After a host reboot, the dispatcher puts native jobs it can bind to an earlier
boot on human hold (`native_previous_boot`). It preserves the original attempt,
receipts, workspace, and any local bundle. It neither claims that the broker
drained nor restarts the attempt. A confirmed earlier-boot hold does not stop
unrelated, already enrolled work. If the dispatcher cannot verify the old
boot, the job does not get this exception. A drained local package whose
original cgroup is proven missing or replaced is held separately
(`native_packaged_binding_lost`); it is not published or retired automatically.

If the dispatcher cannot resolve a pending or queued native task's managed
workspace path, it places that task on human hold
(`managed_workspace_resolution_failed`), preserves any recorded intent, and
continues processing unrelated work.

**Migration 0006 is a one-way cutover for native writers.** Stop all
prior-version dispatchers, native runners, and `prepare` and `publish`
invocations and make sure they are quiescent before applying the migration.
It atomically prevents old runners from entering `running` and blocks the old
publisher before remote operations. The current publisher can still use
publication receipts committed before migration. Use only the current
executables to continue native work on the migrated board. Do not roll back
native writers, reverse the migration in place, or retry unconfirmed attempts;
leave them on human hold.

For direct local intake, an explicit `another native reservation is in
progress` refusal permits an exact retry on the same boot. If the intake
command exited before reporting success, a durable request and the original
verified keeper can also support an exact retry. Once initialization has
started, the retry can continue only by authenticating the existing broker
state; it never reruns initialization. A lost or replaced keeper, a changed
request, or broker state that cannot be authenticated means leave the task on
human hold. The scheduled consumer never retries a reserved attempt.

**Keeper release is explicit.** Append `--release` to the exact original
intake command only after the drained job was archived, or to abandon a
verified request before initialization began. Keep packages awaiting
publication active until authorized publication archives the job; preparing
a package for publication does not archive it. An initialized but
unenrolled broker is not an abandonment case.
[See the native intake recovery runbook](docs/INTAKE_RUNBOOK.md#recover-an-interrupted-native-operation).

**Manual enrollment remains available.** Prepare a separate private state
directory and delegated cgroup as described above, initialize the pipeline
without dispatching from its standalone CLI, then run:

```bash
python3 -m dispatcher.native_lane enroll --db "$db" --task "$task_id" \
  --workspace "$checkout" --state "$state" --cgroup "$cgroup" \
  --builder-argv '["/usr/bin/sh","-ec","printf ready > result.txt"]' \
  --check-argv '["/usr/bin/sh","-ec","test \"$(cat result.txt)\" = ready"]'
```

The same scheduler opt-in applies. Manually enrolled jobs still use a detached
runner without the separate systemd service. Neither intake nor enrollment
creates tasks, scans for holds, releases legacy work, publishes packages, or
merges PRs.

Inspect or stop a task using `python3 -m dispatcher.native_lane status` or
`cancel` with `--db "$db" --task "$task_id"`. Cancellation is complete only
after the broker drains the current generation. Do not move or recover a
native task as a legacy task. A native package is a **local commit awaiting
review**, not a pushed branch, PR, or completed merge. The dispatcher does not
automatically publish packages or migrate existing tasks. Turning off native
dispatch stops new claims; it does not cancel a run already claimed. Use
`cancel` to drain a run.

Use `python3 -m dispatcher.native_lane retire --db "$db" --task "$task_id"` to
release a task you will not publish through the native lane. Retirement
requires an exact, drained terminal result from the sandbox broker. It retains
an audit record and leaves the board task on human hold. It does not release
the native checkout for use as a legacy worktree. The account's native
checkout reservations persist after reboot; a reservation does not make
an old broker binding valid on the new boot.

Keep the native checkout, private broker state, and delegated cgroup available
until retirement succeeds. Put the checkout and state outside directories that
temporary-file cleanup can remove. If the original broker state is missing,
retirement refuses even if the board records the job as drained. Keep the task
on human hold rather than recreating broker state or retrying the checkout.

After retiring an unpublished job, record why it is being closed and run
`hermes zerofactory move <task_id> done --actor user --no-pr` to close its board
task without creating a PR.

To send a package for human-gated review, first fetch the target branch in
the board's trusted repository and run:

```bash
python3 -m dispatcher.native_publication prepare \
  --db "$db" --task "$task_id" --repo-alias "$repo_alias"
```

Preparation reports the repository, target branch, base and head commits,
and bundle SHA-256 without contacting GitHub. After approving those exact
values, run `publish` with the same task and alias:

```bash
python3 -m dispatcher.native_publication publish \
  --db "$db" --task "$task_id" --repo-alias "$repo_alias" \
  --destination "$owner_repo" --base-branch "$target_branch" \
  --base "$base_sha" --head "$head_sha" --artifact-sha256 "$bundle_sha256"
```

Publication requires Git and GitHub credentials in the trusted process,
a matching target head on GitHub, and board auto-merge off. It never
overwrites a different task branch. It queues the task for review only
after verifying the open PR at the approved head. Publication does not
authorize a merge.

---

## CLI Management

Zero Factory provides rich CLI commands under `hermes zerofactory`:

```bash
# Profile management
hermes zerofactory setup                          # Check or initialize zf-* profiles
hermes zerofactory sync-profiles                  # Sync profile prompts and bundled skills

# Task management
hermes zerofactory list                           # List all tasks
hermes zerofactory list --status running          # Filter tasks by status
hermes zerofactory list --assignee zf-builder     # Filter tasks by assignee
hermes zerofactory create "Implement Feature X"   # Create a new ticket
hermes zerofactory create "Bug #42" --target-repos api,web # Create multi-repo triage task
hermes zerofactory approve <task_id> [--split]    # Approve triage specification & promote/split
hermes zerofactory reject <task_id> --feedback "..." # Request spec revision back to zf-orchestrator
hermes zerofactory split <task_id> [--repos api,web]       # Decompose multi-repo triage into Todo tasks
hermes zerofactory import-gh-issue 42             # Deterministically import GitHub issue #42
hermes zerofactory import-gh-issue --sync         # Sync open issues with zerofactory, ai-investigate, or ai-triage labels
hermes zerofactory import-gh-issue --sync --label custom # Sync open issues with a specific request label
hermes zerofactory move <task_id> running          # Transition task status (agents: `move done` carries the dispatch token, see below)
hermes zerofactory move <task_id> done --no-pr     # Human explicitly closes a task without a PR
hermes zerofactory recover <task_id> [--guidance "..." | --guidance-file note.md] # Recover stuck task to Todo with builder advice
hermes zerofactory report-bug --task <task_id> --title "..." [--body "..."] # Report internal Zero Factory defect to GitHub issues
hermes zerofactory report-bug --task <task_id> --title-file title.md --body-file body.md  # Same, reading both texts from UTF-8 files
hermes zerofactory block <task_id> [--reason "..." | --reason-file note.md] [--execution-id <token>] # Block a task (agents: the token identifies the dispatch, see below)
hermes zerofactory comment <task_id> "Note..."    # Post a comment to a ticket
hermes zerofactory comment <task_id> --body-file report.md  # Post a UTF-8 text file as the comment (agents post audits this way)
hermes zerofactory update <task_id> --description-file spec.md  # Set the description from a UTF-8 text file (--specification-file for an EGM draft)

# Board operations
hermes zerofactory board list                                          # List all project boards
hermes zerofactory board create <git_url> [--slug <slug>] [--target-branch <branch>] [--architecture <arch>]   # Add a new board with optional custom slug & branch
hermes zerofactory board update <slug> [--target-branch <branch>] [--architecture <arch>]                       # Update board settings
hermes zerofactory board delete <slug>                                 # Delete a board and clear its scanner job
hermes zerofactory setup-repo --board <slug> [--repo <alias>]          # File P0 setup task to generate .zerofactory/precommit.sh
hermes zerofactory setup-openwiki --board <slug> [--repo <alias>]      # File P0 setup task to generate openwiki/ agent documentation

# Dispatcher & Background Crons
hermes zerofactory start                          # Start foreground dispatcher loop (requires setup)
hermes zerofactory dispatch                       # Trigger an immediate dispatch cycle
hermes zerofactory check-stuck                    # Audit long-running or hung worker processes
hermes zerofactory cron list                      # View active periodic health & scanner jobs
hermes zerofactory cron sync                      # Sync cron jobs with Hermes scheduler
hermes zerofactory cron run <job_id>              # Run a cron scanner immediately (queue-check skips while the dispatcher loop owns the lock elsewhere)
```

`sync-profiles` refreshes profile prompts and bundled skill copies; profile setup
also synchronizes skills while initializing missing profiles. Fallback copies
update changed files, remove only files tracked as managed when deleted upstream,
and preserve user-added files. Setup status reports stale copies and broken skill
links; existing live skill symlinks, including noncanonical links, are left unchanged.
Human closure without a PR requires the explicit `move <task_id> done --no-pr`
decision (or confirmation when moving a task to Done in the dashboard). Workers
cannot close without a PR.

`hermes zerofactory cron run zero-factory-task-queue-check` and the dashboard Run Now route
(`POST /cron/{job_id}/run`) report a successful skip (`dispatcher_owned_elsewhere`) instead of
running a cycle when another process owns the dispatch loop; with no other owner, both run one
cycle as before. The deliberate manual `POST /dispatch/run` trigger is separate and unchanged.

---

## Task Lifecycle & Workflow

Zero Factory organizes the Kanban dashboard into **4 Actor-Based Columns** (`Human`, `Todo`, `Running`, `Done`) backed by **13 Canonical Stages** with strict agent ownership:

| UI Column | Purpose | Stages (`task.stage`) |
|---|---|---|
| **`Human`** | All human decision gates & escalations (0 LLM tokens, sorted by stage before priority) | `awaiting_merge` (explicit approval park) ➔ `spec_approval` ➔ `interview` ➔ `blocked` (includes linked human holds) ➔ `triage` |
| **`Todo`** | AI execution queue waiting for concurrency slots | `grill` (`zf-orchestrator`), `spec_draft` (`zf-orchestrator`), `spec_audit` (`zf-goldfish`), `building` (`zf-builder`), `review` (`zf-reviewer`), `recovery` (`zf-orchestrator`) |
| **`Running`** | Active AI worker sessions & deterministic packaging | `grill`, `spec_draft`, `spec_audit`, `building`, `packaging` (precommit & PR, 0 LLM tokens), `review`, `recovery` |
| **`Done`** | Terminal completed & merged tasks | `done` |

```text
   [Human: triage / interview / spec_approval]
          │
          ▼
   [Todo: AI Queue] ◄─────── (Changes Requested by zf-reviewer)
          │         ◄─────── (Self-Recovery: Reaper / zf-orchestrator recovery)
          │
   (Dispatcher provisions worktree & launches assigned zf-* agent)
          │
          ▼
   [Running: building] (zf-builder: Code & Tests)
          │
          ▼
   [Running: packaging] (Dispatcher: .zerofactory/precommit.sh ➔ GitHub PR)
          │
          ▼
   [Running: review] (zf-reviewer: Multi-round Thematic Review)
          │
       Review outcome
       ├── Explicit approval park ──► [Human: awaiting_merge] (Verify current PR on GitHub)
       │                                      │
       │                               (Merged on GitHub)
       │                                      ▼
       │                                    [Done]
       │
       ├── Human hold or escalation ──► [Human: blocked] (Inspect task activity)
       └── Changes Requested ──► [Todo: building] (Re-assigned to zf-builder)
```

1. **Goal Ingestion (`Human` ➔ `triage`)**: Submit a high-level goal or feature request via CLI, web UI, or synchronized GitHub issues (parked under `human` assignee with 0 GPU tokens until activated via **Grill Me** or **Run EGM Spec**).
2. **Sequential EGM Triage Pipeline (`spec_draft` ➔ `spec_audit` ➔ `spec_approval`)**:
   - **Elephant Drafting (`zf-orchestrator`)**: Drafts an end-to-end technical specification, system contracts, **Existing Code to Reuse** inventory, **Do Not Touch / Non-Goals** negative scope, and acceptance criteria. Pauses in `Human` (`interview`) if operator clarification is needed.
   - **Goldfish Spec Audit (`zf-goldfish`)**: Performs an adversarial, zero-context review enforcing the Ponytail 7-Rung Ladder of Laziness, reuse/negative-scope boundaries, and concrete testability criteria.
   - **Human Release Gate (`spec_approval`)**: Approve the audited spec in the dashboard or with `hermes zerofactory approve <task_id>` to release implementation (use `approve --split` for an EGM split). Or request another revision with feedback in the dashboard or with `hermes zerofactory reject <task_id> --feedback "…"`. Every accepted request is recorded in the discussion and increments the visible human revision count. There is no fixed cap on operator requests: each returns to `zf-orchestrator` and goes through another Goldfish audit before the next human decision. Worker retry and PR review limits are separate and unchanged. Recover on a parked, unapproved EGM task resumes drafting or auditing, not building. Spec rejections and human PR change requests also feed deduplicated `rejected_path` board memory.
3. **Autonomous Execution (`Running`)**: The dispatcher validates dependencies, enforces valid `(status, assignee)` invariants (`resolve_status_assignee()`), provisions an isolated Git worktree, and launches the stage's owning agent.
   - **Global LLM capacity**: Settings → Global Max Concurrent LLM Workers caps agent-running tasks and in-flight improvement scanners across all boards. Deterministic `packaging` (`running` + `awaiting_pr`) consumes no LLM slot, but still counts toward Max Active Tasks (task WIP) and per-board running limits. For example, with a cap of 3, two agent-running tasks and one scanner leave no slot for further tasks or scanners. No-Agent queue checks do not consume LLM capacity.
   - Each dispatch gets a unique worker execution identity, written as a two-line header at the top of the worker prompt (and exported to the worker process as `ZEROFACTORY_WORKER_EXECUTION_ID`, which a Hermes session's shell commands do not inherit). Agent `move running` / `move done` reports require that current identity and matching task ownership; assignment-role equality alone is insufficient, and the API serializes this ownership check with dispatcher claims/recovery. Late or untracked workers cannot claim or complete a task. The CLI resolves the identity in this order: `--execution-id`, then `ZEROFACTORY_WORKER_EXECUTION_ID`, then the newest dispatch header in the reporting agent's own session transcript (`HERMES_SESSION_ID`, read from the agent profile's `state.db` — never another profile's or the global one). A worker whose session holds a stale dispatch must pass `--execution-id` explicitly. Missing or stale identity is recorded as `move_rejected` (`Completion ignored: no matching dispatcher-tracked worker execution`).
   - `block` is a move to `blocked` and takes the same `--execution-id`. The orchestrator and reviewer prompts spell the token out on those commands, because the shell a session runs commands in may carry another worker's token.
4. **Deterministic Precommit, Anti-Slop Gate & PR Creation (`packaging` ➔ `review`)**: When `zf-builder` finishes, the task enters `packaging` (`status="running"`, `awaiting_pr=True`) while the dispatcher executes `.zerofactory/precommit.sh` in the worktree (format ➔ build ➔ tests) followed by the zero-token **Deterministic Anti-Slop Gate** (`dispatcher/slop_gate.py`, blocking leftover debuggers, unresolved placeholder comments, skipped tests, assertion-free new tests, untested production code diffs `> 20` net lines, spec `Do Not Touch` file violations, and a net-LOC diff budget cap (an explicitly set `ZEROFACTORY_MAX_DIFF_LINES` env override ➔ the `max_diff_lines` global setting ➔ default 800; a resolved cap `<= 0` disables it)). Packaging waits while the task's worker PID is alive. Auto-formatted changes are staged. If precommit or the slop gate fails, the builder receives the saved error output when the retry is routed after confirmed worker teardown (up to 3 retries). Once clean, the dispatcher commits, merges with latest main, pushes, opens a GitHub Pull Request, and routes it to `zf-reviewer` with a pre-digested **Diff Hygiene Scorecard** (including `mock_heavy_test`, suppressor, and silent-except warnings) for thematic review (Correctness & Tests ➔ Verification & Polish, capped at 2 cumulative rounds per PR; unresolved Round 2 reviews escalate to `Human: blocked`). If a branch has no commits, the dispatcher clears packaging state and requeues the builder once; if the retry also has no commits, it blocks the task as `no-commits`, retains the worktree, and comments with the worker log tail.
5. **Self-Healing & Autonomous Recovery (`recovery` stage)**:
   - **Deterministic Orphan Reaping (0 Tokens)**: If a worker process exits abruptly or an active session is lost, the dispatcher reaper immediately reaps the dead subprocess and recovers the task to `Todo` (`worker_recovered`). Workerless `running` rows without a pending gate rejection recover after the configured spawn grace (default 180s) even if `awaiting_pr` is set. Stalled packaging without a pending rejection therefore releases its running slot, while fresh packaging is allowed to proceed during the grace. A recovered reviewer stays in Todo for PR polling across polls with no verdict and is not respawned; feedback routes it to the builder or approval path, and changed ownership ends the polling exception.
   - **Autonomous Orchestrator Diagnosis (`recovery`)**: When a task exhausts its 3× retry budget (worker crash/timeout, precommit failure, or merge conflict) and `orchestrator_recovery_count < 1`, the dispatcher routes it to the `recovery` stage (`status="todo"`, `assignee="zf-orchestrator"`, `triage_phase="recovery"`) with pre-digested failure logs and precommit outputs. `zf-orchestrator` executes one of three actions:
     1. **Recoverable project code/test issue**: `hermes zerofactory recover <task_id> --guidance-file <file>` (increments `orchestrator_recovery_count = 1` and returns to `Todo` for `zf-builder`).
     2. **Zero Factory internal platform bug**: `hermes zerofactory report-bug --task <task_id> --title-file <file> --body-file <file>` (files a sanitized issue on `hotcode-dev/zerofactory` and parks in `Human` / `blocked`).
     3. **External / human blocker**: `hermes zerofactory block <task_id> --reason-file <file>` (parks in `Human` / `blocked`).
   - **1-Attempt Guardrail & Escalation**: Autonomous orchestrator recovery is strictly capped at **1 attempt** per task. If a recovered task exhausts retries a second time, it moves directly to `Human` (`blocked`).
6. **Human Action & Merge (`Human`: `awaiting_merge` / `blocked`)**: A blocked, human-owned task with a PR link sorts as `awaiting_merge` only when the task has recorded explicit PR approval and has no operator hold, permanent block, conflict or precommit retries, or review-cap latch. Otherwise it remains `blocked`; neither a generic linked hold nor an explicit operator hold is approval. Human operators can use the dashboard's **"⚡ Recover Task"** button or CLI (`hermes zerofactory recover <task_id> [--guidance "..."]`) when recovery is available. Recovery requeues without signaling a live worker group or letting a previous PR handoff stop it. The previous worker still occupies an LLM slot until dispatch confirms its group is gone; only then can dispatch clear stale worker/session markers and respawn.
7. **Completion (`Done`)**: The human merges the PR on GitHub, and the dispatcher automatically marks the ticket as `Done`, prunes the worktree, and triggers automated background repository memory extraction and vectorization via Mem0 (no separate manual task required). A human may instead close without a PR using the explicit `--no-pr` decision; an agent's prose-only blocked message is not completion.

`PATCH /tasks/{id}` rejects the `blocked_reason` and `blocked_reason_type` metadata fields (HTTP 400). To change the reason, use `POST /tasks/{id}/move` with `status: "blocked"` and `reason`.
Read previous reasons in the dashboard under **Activities → Timeline**. A move of a `running` row that has no current worker execution (the packaging phase after its worker exited) answers 409 and changes nothing; **Recover** can requeue it unless a gate rejection is waiting for worker teardown. For a task with a live worker, operator moves need no `worker_execution_id` (the row's current ID is used, and a supplied value must match it); agents keep sending theirs.

If a packaging gate rejects the attempt and worker teardown is unconfirmed,
Zero Factory records the failure once and leaves the task in **Awaiting
packaging**. Inspect **Activities → Timeline** for the deferred retry. Until the
dispatcher reaper confirms teardown for that attempt and routes the recorded
failure, **Recover**, **Move**, **Stop**, task deletion, deletion of the containing
board, and edits to task ownership, metadata, or target repositories return
HTTP 409. If `hermes zerofactory check-stuck --reap` encounters the pending
rejection, it reports **Deterministic gate retry awaiting worker teardown**
rather than reaping the task as stuck.

---

## Session Lifecycle & Architecture

Zero Factory implements a **Session-per-Handoff (Stateless Workers, Stateful Substrate)** model rather than maintaining a single monolithic session per task or per agent.

### How Sessions Work Across Handoffs

1. **Initial Implementation (`zf-builder`)**:
   - The dispatcher provisions an isolated Git worktree, writes the UTF-8 prompt to a private file, and executes `hermes -p zf-builder --cli chat --query-file -` with the file on stdin; prompt text is never placed in `argv`. External adapters receive `{prompt_file}` as the preferred path placeholder (`{prompt}` remains a path-valued compatibility alias). Hermes adds `--yolo --accept-hooks` only when `allow_unattended_approvals` is explicitly enabled in Settings. Actual OS launch errors (E2BIG, EINVAL, EACCES, ENOEXEC, or ENOENT, including missing executables and shebang interpreters) count toward the three-attempt budget; the wrapper reports launch errno separately, so a worker that exits 126/127 is not misclassified. After three deterministic failures the task parks in Human / blocked. `hermes zerofactory recover <task_id>` clears that budget and restores the original stage and assignee; reviewer recovery on the same PR also preserves cumulative review counters.
   - Hermes initializes a dedicated session recorded in `~/.hermes/profiles/zf-builder/state.db` and tracked in task metadata (`metadata["sessions"]`).
   - Worker CLI commands are resolved from the selected Hermes profile's plugin configuration and `$HERMES_HOME/profiles/<profile>/plugins/zerofactory` link, not from a `.hermes/` directory in the task worktree. The dispatcher repairs profile plugin links before spawning workers; `hermes -p <profile> zerofactory list` can verify profile-specific resolution from any worktree.
   - Packaging waits for the reaper to reconcile a tracked builder, even after the PID exits. Builders must record an accepted completion handoff or end with `ZF_WORKER_STATUS: COMPLETE` for their current execution; only a marker inside the final assistant response counts, never one echoed by earlier progress or tool output; unframed external-adapter output instead accepts the marker as the last non-empty line of the run. Exit zero alone uses the worker failure budget. `ZF_WORKER_STATUS: BLOCKED - <reason>` parks the task for human review even on exit zero. The exhausted `no-commits` park also waits for a human decision, regardless of prerequisite status. The packaging gate defers a running task with unresolved worker evidence at the worktree-mutating entry, while the linked-PR poll stays reachable so an externally merged or closed PR still reconciles for an active worker.
2. **Review Handoff (`zf-reviewer`)**:
   - When implementation finishes, the dispatcher terminates the builder process (`SIGTERM`/`SIGKILL`), commits the branch, opens a GitHub Pull Request, and routes the ticket to `zf-reviewer`.
   - The dispatcher pre-digests the git diff and commit log in Python, then launches `hermes -p zf-reviewer ...`, creating a **brand new session** under `~/.hermes/profiles/zf-reviewer/state.db`.
3. **Changes Requested (`zf-reviewer` ➔ `zf-builder`)**:
   - When the reviewer requests changes on GitHub, the dispatcher imports comments into the SQLite `task_comments` table.
   - When the checkout needs refreshing, the dispatcher confirms reviewer teardown and rechecks the open PR and reviewed head. Unknown changes or unsafe checkout state defer the refresh. Known ignored caches in the primary checkout are retained in `~/.zerofactory/workspaces/<board>/review-refresh-artifacts/<task_id>-<batch>/` by default. The dispatcher logs each batch; operators can inspect it and remove it manually once no longer needed. [See retry and cleanup details](docs/FLOWS.md#step-3--completion--pr-handling).
   - A **brand new session** is spawned for `zf-builder` with an injected prompt block (`🚨 CRITICAL: PULL REQUEST REVIEW COMMENTS TO ADDRESS`), allowing the builder to immediately address the feedback on the live worktree without the cognitive overhead of previous turns.

### Architectural Trade-offs: Session-per-Handoff vs. Single-Session-per-Agent-per-Task

| Dimension | **Zero Factory (Session per Handoff)** | **Single Session per Agent per Task (Resumed)** |
|---|---|---|
| **Context Window Size** | **Compact & predictable** (typically 3k–15k tokens per phase) | **Grows monotonically** (40k–100k+ tokens across review rounds) |
| **Token Cost per Review Round** | **Low & Flat** (starts clean with only review comments) | **Compounding** (re-reads entire implementation history on every turn) |
| **Context Drift & "Ghost Code"** | **Lowest** (Agent inspects current disk files in worktree) | **Higher** (Agent risks hallucinating code from early in-memory turns rather than disk) |
| **Fault Tolerance & Poisoned Loops** | **High** (Terminated workers discard bad hallucination loops) | **Lower** (Resumed session retains prior confusion or failed debugging traces) |
| **Reviewer Diff Clarity** | **High** (Reviewer receives clean, pre-digested current delta) | **Lower** (Reviewer history mixes original diff with updated diffs) |
| **Role & Profile Isolation** | **Strict** (Builder & Reviewer maintain isolated profiles, tools, and DBs) | **Strict** (Maintains role separation, but with accumulated history) |
| **Working Memory Continuity** | Persisted via **Mem0 Vector Memory & `kanban.db`** (conventions, gotchas, decisions semantically retrieved into prompt) | ✅ Full conversation memory (remembers reasoning, discarded ideas, test nuances) |

### Stateless Workers, Stateful Substrate

Zero Factory intentionally externalizes durable state into **Git worktrees**, **GitHub PR review comments**, and **Kanban SQLite storage** instead of accumulating conversation memory. This guarantees deterministic handoffs, avoids token exhaustion, and eliminates "Lost in the Middle" attention degradation across iterative multi-round code reviews.

---

## Project Workspaces & Multi-Repository Architecture

Zero Factory models development around **Project Boards** that link one or more Git repositories side-by-side as equal first-class peers:

```text
Project Board: checkout-platform
├── Board Settings:
│   ├── Slug: checkout-platform (Custom user identifier)
│   ├── Architecture Notes: Cross-service contracts & interface boundaries
│   └── Max Concurrent Tasks: 2
└── Equal Linked Repositories:
    ├── backend (https://github.com/org/checkout-backend.git, target: main)
    │   ├── .zerofactory/precommit.sh (independent format/build/test)
    │   └── openwiki/ (independent architectural documentation)
    ├── frontend (https://github.com/org/checkout-web.git, target: main)
    │   ├── .zerofactory/precommit.sh
    │   └── openwiki/
    └── common-proto (https://github.com/org/common-proto.git, target: main)
        └── .zerofactory/precommit.sh
```

### Key Multi-Repository Capabilities
1. **Explicit Board Slugs**: Boards are identified by an explicit user-defined slug (`slug`), completely decoupled from any single repository's name.
2. **Equal Peer Repositories**: Every repository attached to a board has complete configuration parity:
   - Remote Git URL with live test-clone validation.
   - Independent target base branch (default `main`).
   - Dedicated trusted reviewers whose PR feedback routes to builder rework loops.
   - Independent `.zerofactory/precommit.sh` gate verification.
   - Independent `openwiki/` machine-readable documentation.
   - Independent GitHub Issue Templates & labels.
3. **Cross-Service Architecture & Contracts**:
   - The board's `architecture` field captures high-level interface definitions, inter-service contracts, and dependency graphs.
   - Automatically injected into all agent prompts (`## System Architecture & Inter-Service Contracts`) so workers understand boundaries before modifying code.
4. **Side-by-Side Worktree Isolation**:
   - Tasks target a specific repository (`repo_alias`).
   - The dispatcher provisions the task worktree at `~/.zerofactory/workspaces/<board>/worktrees/<task_id>/<repo_alias>` while ensuring sibling repositories on the board are checked out side-by-side for cross-service inspection.

---

## Mem0 Vector Memory & Agents Dashboard

Zero Factory features an intelligent hybrid memory architecture powered by optional **Mem0** (`mem0ai`, `fastembed`, `qdrant-client`) and an embedded **Qdrant** vector database, alongside a durable SQLite `kanban.db` substrate. Mem0 is opt-in (`mem0_enabled: false` by default) and `mem0` is an optional import — when `mem0` is not installed or disabled, Zero Factory falls back cleanly to SQLite `board_memories` without losing persistence. This allows specialist agents and developers to persist conventions, gotchas, architecture decisions, and rejected paths scoped per board with semantic similarity retrieval.

### Why Mem0 Vector Memory?
1. **Semantic Vector Search**: Memories are vectorized and queried via cosine similarity (`filters={"user_id": board_slug}`), ensuring agents retrieve the most semantically relevant conventions and historical gotchas even if phrasing differs.
2. **Dual Embedder Engine Options (100% Local or Cloud)**:
   - **FastEmbed (Default, 100% Local)**: Powered by local ONNX model `BAAI/bge-small-en-v1.5` (384 dimensions) running on CPU via `onnxruntime`. **Zero external OpenAI API keys needed**.
   - **OpenAI / Compatible Embeddings**: Supports standard OpenAI embeddings (defaults to `text-embedding-3-small`, 1536 dimensions) or OpenAI-compatible custom endpoints with an optional API key override.
   - **Dimension-Isolated Collections**: Uses distinct Qdrant collections (`zerofactory_memories_fastembed` vs `zerofactory_memories_openai`) to prevent vector dimension mismatch when toggling providers.
3. **Deterministic Pre-Digest & Zero Hallucination**:
   - Memory additions use `infer=False` to directly vectorize clean, structured repository facts without LLM re-inference or hallucination.
   - Relevant memories are automatically retrieved and pre-digested by the dispatcher into spawned worker prompts (`zf-builder` and `zf-reviewer`), preventing agents from repeating past mistakes.
4. **Dual-Write Architecture**:
   - Dual-writes to both Qdrant vector storage and the local SQLite `board_memories` table, guaranteeing 100% backwards compatibility with Kanban UI cards, CLI commands, and offline viewing.
5. **Structured Taxonomy**:
   - `convention`: Coding rules, file formats, test execution expectations.
   - `gotcha`: Concurrency pitfalls, fragile mocks, subtle edge cases.
   - `decision`: Architectural and design choices that govern future work.
   - `rejected_path`: Approaches that were tried and discarded, preventing wasteful re-attempts.
   - `general`: General repository knowledge.

### Integrated "Agents" Dashboard
The dashboard navigation tab features an integrated **`Agents`** center:
- **4 Specialist Agent Cards**: Real-time status (`🟢 Active` vs `⚪ Idle`), live execution activity, active session model & duration, and direct links to every active Kanban task assigned to each specialist. The `/agents` response provides all tasks in `current_tasks`; `current_task` remains the first task for backwards compatibility.
- **Sub-Tab Switcher**: Seamlessly switch between `💬 AI Sessions` (full execution history & chat resume links) and `🧠 Repository Memory` (knowledge cards with search, category filtering, and modal CRUD).

### Memory CLI Commands
```bash
# List repository memories for a board
hermes zerofactory memory list --board <slug> [--category <cat>] [-q <query>]

# Record a new repository memory
hermes zerofactory memory add --board <slug> "<content>" --category convention --tags "test,lint"
hermes zerofactory memory add --board <slug> --content-file rule.md --category decision  # Read the memory from a UTF-8 text file (agents record rules this way)

# Delete a memory
hermes zerofactory memory delete <memory_id>
```

### Automated Background Memory Recording
Zero Factory automatically captures repository insights during developer and agent workflows **without creating separate manual Kanban tasks**:
- **Task Completion & PR Merge (`Done`)**: When a pull request is merged on GitHub and the dispatcher marks the task as `Done`, key learnings, conventions, and architectural notes are extracted and recorded in the background automatically.
- **Reviewer Feedback Extraction**: When `zf-reviewer` leaves PR comments, a task is moved to `blocked` with a review reason, or comments are posted to a task, lines prefixed with:
  `GOTCHA:`, `CONVENTION:`, `RULE:`, `DECISION:`, `ARCH:`, `REJECTED_PATH:`, `LESSON:`, `LEARNING:`, or `TIP:`
  are automatically extracted, tagged (`auto-recorded`, `from-<actor>`), deduplicated, and persisted.
- **Noise Protection**: Routine approvals and chatter are excluded to keep vector memory high-signal.

### Configuration & Settings Controls
- **Global Settings (Dashboard Settings Modal / API)**:
  - `mem0_enabled`: Toggle Mem0 memory engine globally (True/False).
  - `mem0_embedder_provider`: Select `fastembed` (100% local ONNX CPU) or `openai` (Cloud API).
  - `mem0_embedder_model`: Customize embedding model (`BAAI/bge-small-en-v1.5` default for FastEmbed, `text-embedding-3-small` default for OpenAI).
  - `mem0_base_url` & `mem0_model`: Used when OpenAI / compatible endpoint mode is selected (defaults to `~/.hermes/config.yaml`). Hidden when FastEmbed is selected since FastEmbed runs 100% locally on CPU without needing an LLM or external base URL.
  - `mem0_api_key`: Optional API key override for custom endpoints or OpenAI embeddings.
- **Per-Board Override**: Board Edit modal checkbox, or the 1-click `⚡ Auto-Record: ON/OFF` button in the `Agents` -> `Repository Memory` sub-tab header (`PATCH /api/plugins/zerofactory/boards/<slug>`).

---

## Built-in Automation & Token-Efficient Cron Architecture

Zero Factory minimizes LLM token consumption across periodic automation with dispatcher-owned Python gates and Hermes **No-Agent Mode (`no_agent: true`)** / **Wake-Gate (`{"wakeAgent": false}`)** jobs where applicable:

- **Dispatcher Loop & Reaper** (every 30s in background thread, **0 Tokens when Idle**):
  - Runs purely in Python (consuming 0 LLM tokens). Audits running workers, reaps stuck subprocesses, recovers orphaned tasks back to `Todo`, repairs any invalid `(status, assignee)` pairs, and claims queued `Todo` tasks.
  - Routes 3× failure-exhausted tasks (worker crashes/timeouts, precommit failures, or merge conflicts) into the `recovery` stage (`status="todo"`, `assignee="zf-orchestrator"`, `triage_phase="recovery"`) for one autonomous diagnostic recovery attempt before escalating to `Human` (`blocked`).
- **`zero-factory-improvement-scanner-{board_slug}`** (on idle when configured board and global capacity gates permit, **0 Tokens when Busy / Cooldown**):
  - The dispatcher checks scanner settings, global LLM capacity, per-board running/todo limits, active scanner processes, and cooldown before spawning `zf-orchestrator` in the selected repository (`dispatcher/scheduler.py` and `dispatcher/scanner.py`).
  - The scanner is an agent process, not a cron wake-gate script; it audits the repository when spawned and may file an actionable `Todo` task for `zf-builder`.
- **`zero-factory-openwiki-update-{board_slug}`** (daily, **0 Tokens - No-Agent Mode**):
  - Exactly **1 cron job per board** via `scripts/zf_openwiki_gate.py`.
  - Synchronizes OpenWiki workspace links (`~/.openwiki/wiki-workspaces.json`) across all sibling repositories on the board and evaluates commit drift against `openwiki/` documentation across all board repositories in a single pass.
  - If documentation is current or update tasks are already active, suppresses with `{"wakeAgent": false}` (0 LLM tokens).
  - When non-doc code changes accumulate on any linked repository, automatically files a deterministic `todo` documentation refresh task on the board for `zf-builder`.

---

## Deterministic Precommit Pipeline (`.zerofactory/precommit.sh`)

Zero Factory enforces a strict, deterministic precommit quality gate for every task before git commits are authored or pull requests are opened. Rather than relying on speculative agent checks, the dispatcher executes `.zerofactory/precommit.sh` directly inside the task's isolated Git worktree:

```bash
.zerofactory/precommit.sh [all|format|build|test|install-hook]
```

### The 3-Phase Verification Sequence

1. **`format` (Format & Lint)**:
   - Enforces repository-wide code formatting and deterministic lint fixing (e.g., `ruff check --fix .` and `ruff format .` for Python, `prettier`/`eslint` for JS/TS, `gofmt` for Go, `cargo fmt` for Rust).
   - **Self-bootstrapping**: If required linter binaries are missing from the environment, the script automatically installs them to the system (e.g., via `uv tool install ruff@latest` or `pip3 install --user ruff`). The test phase likewise auto-installs the pinned test stack (pytest + plugin runtime deps) and never falls back to `unittest` discovery — the suite is pytest-based.
   - Any auto-formatted files are staged automatically by the dispatcher.
2. **`build` (Static Compilation & Typecheck)**:
   - Validates that all sources compile cleanly with zero syntax or packaging errors (e.g., `python3 -m compileall`, `tsc --noEmit`, `cargo check`, `go build ./...`).
3. **`test` (Automated Test Execution)**:
   - Runs the hermetic project test suite (e.g., `python3 -m pytest tests/ -q`).

### Self-Healing Retry Loop
If `.zerofactory/precommit.sh` encounters syntax errors or failing unit tests, the dispatcher does **not** abandon the task or open a broken PR. Instead, it captures the exact terminal stdout/stderr failure output and re-spawns `zf-builder` in an automated self-healing feedback loop (up to 3 retries) to fix regressions before proceeding to code review.

### Setting Up Precommit for a Board
- **Web Dashboard**: When viewing a board where repositories lack `.zerofactory/precommit.sh`, warning banners and per-repo cards in the Edit Board modal provide a 1-click **⚡ Setup Repo for Zero Factory** action for each repository.
- **CLI**:
  ```bash
  hermes zerofactory setup-repo --board <slug> [--repo <alias>]
  ```
  This creates a `P0` ticket assigned to `zf-builder` targeting the specified repository (or the default repository if `--repo` is omitted) to inspect the project layout, auto-detect language tooling, and generate an executable `.zerofactory/precommit.sh`.

---

## OpenWiki Context Optimization (`openwiki/`)

To keep multi-agent software development token-efficient and prevent context degradation, Zero Factory integrates the **OpenWiki** architecture pattern:

```text
<repository_root>/
├── AGENTS.md                  # High-level entrypoint pointing agents to openwiki/
└── openwiki/
    ├── index.md               # Master system index & navigational architectural map
    ├── architecture.md        # Subsystem contracts, entrypoints & data flows
    ├── components/            # Detailed module specifications & API schemas
    └── conventions.md         # Repository patterns, error paradigms & test rules
```

### Why OpenWiki for Agent Workflows?
- **30–40% Token Reduction**: Eliminates wasteful exploratory tool calls (repetitive `grep_search`, `list_dir`, and trial-and-error source file reads). Agents read `openwiki/index.md` first to locate exact modules and contracts.
- **Context Window Hygiene**: Prevents loading hundreds of lines of implementation code into LLM prompts when only architectural contracts and APIs are required.
- **Multi-Agent Alignment**: Ensures `zf-builder`, `zf-reviewer`, and `zf-orchestrator` share a uniform understanding of the codebase structure, naming conventions, and cross-module boundaries.

### Setting Up OpenWiki for a Board
- **Web Dashboard**: For any repository on a board without `openwiki/`, recommendation banners and per-repo cards in the Edit Board modal offer 1-click **📖 Setup OpenWiki** triggers for each repository.
- **CLI**:
  ```bash
  hermes zerofactory setup-openwiki --board <slug> [--repo <alias>]
  ```
  This dispatches a `P0` setup ticket targeting the repository directing `zf-builder` to run the OpenWiki MCP lifecycle, generate the architectural taxonomy, create module specs, and link them directly into `AGENTS.md`.

### Native MCP Architecture (Zero API Keys or ENV Setup)

Rather than running an external standalone CLI that requires duplicate LLM API keys and manual `export` configurations, Zero Factory integrates OpenWiki as a **native Model Context Protocol (MCP) server**:

- **Pre-configured in `zf-builder` and `zf-reviewer` (`config.yaml`)**:
  ```yaml
  mcp_servers:
    openwiki:
      command: npx
      args:
        - -y
        - openwiki
        - mcp
        - --host=hermes
      enabled: true
  ```
- **Zero Configuration**: OpenWiki runs locally over stdio as a deterministic queue, Claims validator, and manifest generator. Hermes provides the model intelligence, so **zero external LLM API keys or environment variables (`OPENWIKI_PROVIDER`, `OPENAI_API_KEY`) are needed**.
- **10 Native MCP Tools Available**:
  - `openwiki_begin`: Detects repository git diff & staleness; no-ops if already current.
  - `openwiki_submit_plan`: Submits the canonical page taxonomy and seed paths.
  - `openwiki_next_page` / `openwiki_submit_page`: Iteratively assigns and writes pages, validating OKF frontmatter and registering SHA256 hashes in `.page-manifest.json`.
  - `openwiki_finish`: Finalizes the run, stamps `.last-update.json`, and links `AGENTS.md`.
  - `openwiki_search` / `openwiki_read`: Fast, model-free architectural retrieval for agents mid-task.
- **Skill Bundling**: The official OpenWiki skill is provided at `skills/openwiki/SKILL.md` and automatically synced into `~/.hermes/skills/` on `hermes zerofactory setup`.

### OpenWiki Workspaces (`~/.openwiki/wiki-workspaces.json`) & Multi-Repo Linking

For multi-repository boards, Zero Factory automatically links sibling repositories into an OpenWiki Workspace (`id={board_slug}`):
- **Cross-Service Querying**: When `zf-builder` works on a feature in one repository, it can invoke `openwiki_search` to query data models, API schemas, and architecture specifications documented across all sibling repositories on that board without needing multiple open sessions.
- **Automated Synchronization**: Every board creation, update, and gate check automatically synchronizes `~/.openwiki/wiki-workspaces.json` (`version: 1`), registering member wikis and setting the active workspace context so agents always have seamless cross-service visibility.

---

## Repository Structure

```text
zerofactory/
├── plugin.yaml                  # Hermes plugin metadata
├── __init__.py                  # Plugin registration & CLI interface
├── dispatcher/                  # Autonomous dispatch engine & worktree manager
├── cron/                        # Periodic scanner & reporting engine
├── profile_manager.py           # Auto-provisioning for zf-* profiles & scripts
├── tests/                       # Modular test suite (unit, integration, e2e)
│   ├── unit/                    # Unit tests for paths, settings, scripts, cron, dispatcher, etc.
│   ├── integration/             # FastAPI dashboard REST API route integration tests
│   └── e2e/                     # Hermetic end-to-end workflow & resilience tests (20 tests)
├── scripts/                     # Tracked automation and reporting scripts
│   ├── setup_gh_issues.py       # GitHub issue setup helper
│   ├── zf_daily_stats.py        # Deterministic 24h metrics & velocity calculator
│   └── zf_openwiki_gate.py      # OpenWiki drift detection and update-task gate
├── dashboard/                   # Embedded web dashboard UI (/zerofactory)
│   ├── manifest.json            # Gateway route declaration
│   ├── plugin_api.py            # FastAPI REST backend
│   ├── build_css.mjs            # Regenerates dist/style.css (Tailwind v4, portable)
│   ├── input.css                # Tailwind entry source (bare package imports)
│   └── dist/
│       ├── index.js             # React Kanban UI
│       └── style.css            # Dark glassmorphic theme (committed build output)
├── skills/
│   ├── zerofactory-orchestration/  # Multi-agent coordination skill
│   ├── ponytail/                   # Canonical Ladder of Laziness (LADDER.md)
│   ├── zf-builder-ponytail/        # Code authoring playbook (surgical diffs, stdlib-first)
│   ├── zf-orchestrator-ponytail/   # Codebase audit playbook (dead code & tech debt scan)
│   └── zf-reviewer-ponytail/       # PR gatekeeping playbook (diff bloat & dependency veto)
└── templates/                   # Version-controlled profile templates
    ├── zf-orchestrator/
    ├── zf-goldfish/
    ├── zf-builder/
    └── zf-reviewer/
```

---

## Testing

Run the automated test suites using `pytest`:
```bash
# 1. Run all test suites
pytest tests/

# 2. Run specific test tiers
pytest tests/unit/
pytest tests/integration/
pytest tests/e2e/
```

### Rebuilding the dashboard stylesheet

The committed `dashboard/dist/style.css` is generated from `dashboard/input.css`
by `dashboard/build_css.mjs` (Tailwind CSS v4). It is portable — no machine-
specific paths — resolving `tailwindcss` from the project's `node_modules` or
the `ZEROFACTORY_TAILWIND_DIR` env override. To regenerate after editing the UI:
```bash
npm install            # if node_modules is not present (fresh clone)
node dashboard/build_css.mjs
```
`tests/unit/dashboard/test_dashboard_css.py` guards reproducibility and asserts
the stylesheet carries selectors for every variant-prefixed class the UI references
(hover/focus/active/disabled).

---

## License

See [LICENSE](LICENSE).

<!-- OPENWIKI:START -->

## OpenWiki

This repository has a generated `openwiki/` evidence index. It is optional just-in-time context, not required startup reading.

- Do not enumerate, preload, or search wikis at task start. Use retrieval when the user asks for it, when unfamiliar architecture or dependency behavior materially affects the task, or when source inspection leaves an important uncertainty. Stop once the question is grounded.
- When those conditions apply and OpenWiki retrieval tools are available, use `openwiki_search` for just-in-time context and `openwiki_read` for the relevant complete sections. If search returns `workspace_required`, ask which listed workspace to use and retry with its ID.
- Use `openwiki_list_workspaces` or `openwiki_list_wikis` when workspace membership itself needs to be discovered.
- If the retrieval tools are unavailable, read `openwiki/quickstart.md` and follow its links to the relevant pages.
- Treat source code and tests as authoritative. A brief's unknowns and review items are verification gaps, not automatic requirements.
- Prefer the narrowest quiet validation that proves the changed behavior. Preserve complete failure output.

Use the repository's documented maintenance process to refresh generated pages after source changes. Check its configuration and completed runs before relying on automatic updates. Do not hand-edit generated OpenWiki pages unless explicitly asked; prefer updating source code/docs and letting OpenWiki regenerate.

<!-- OPENWIKI:END -->

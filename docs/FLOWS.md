# Zero Factory — Complete Flow & Logic Reference

> Step-by-step reference for **every flow in the system**, split by nature:
> **Deterministic** (Python, no LLM, always runs) vs **Agentic** (LLM workers, invoked per handoff).
> Complements [`AGENTS.md`](../AGENTS.md) (overview) — this document is the precise logic reference.
> When something deviates from these flows, use the [`DEBUGGING.md`](DEBUGGING.md) incident playbook.

---

## 1. Architecture at a Glance

Zero Factory is a two-layer system. A **deterministic engine** owns all state, git, and process
management; **agentic workers** are stateless one-shot LLM sessions that only read a prompt,
edit the worktree, and report back via CLI.

```mermaid
flowchart TD
    subgraph DET["Deterministic Engine — Python, 0 LLM tokens"]
        LOOP["dispatcher loop — every 30s<br/>run_dispatch_cycle"] --> REAP["reaper.py<br/>worker health & retries"]
        LOOP --> CLAIM["scheduler.py step 2<br/>claim todo -> running"]
        LOOP --> PR["scheduler.py step 3<br/>precommit / commit / PR / review routing"]
        LOOP --> SCAN["scheduler.py step 4<br/>idle scanner gating"]
        CRON["builtin_cron + scripts/<br/>watchdog / gates — no-agent mode"] --> LOOP
        DB[("kanban.db — SQLite WAL<br/>tasks, comments, activity, memories")]
        LOOP --- DB
        CRON --- DB
    end

    subgraph AGENTS["Agentic Workers — one-shot hermes sessions"]
        ORCH["zf-orchestrator<br/>triage / decompose / scan"]
        BLD["zf-builder<br/>code / tests / conflicts"]
        REV["zf-reviewer<br/>thematic PR review"]
    end

    subgraph EXT["External Systems"]
        GH["GitHub — PRs, issues, branches"]
        WS["Git worktrees<br/>~/.zerofactory/workspaces/board/worktrees/task_id"]
    end

    CLAIM -->|"hermes -p profile --yolo --cli chat"| ORCH
    CLAIM --> BLD
    PR --> REV
    BLD -->|"move CLI -> DB"| DB
    REV -->|"gh pr review / move CLI"| GH
    PR --> GH
    PR --> WS
    SCAN --> ORCH
```

**Invariants**

| # | Invariant | Enforced by |
|---|---|---|
| 1 | Agents never run `git add/commit/push` — the dispatcher packages all work | worker prompts + dispatcher step 3 |
| 2 | `main` (or target branch) is never touched by agents — every task runs in `~/.zerofactory/workspaces/<board_slug>/worktrees/<task_id>` | `worktree.setup_worktree` |
| 3 | Sibling repositories linked to the board check out side-by-side for cross-service inspection | `worktree.resolve_task_repo_path` |
| 4 | All repositories on a board are equal first-class peers with independent URLs, branches, reviewers, and precommit gates | `board_repositories` schema + dispatcher |
| 5 | A PR is only created after the deterministic precommit gate passes on the task's repository | `worktree.run_deterministic_precommit` |
| 6 | `done` is strictly terminal — packaging runs while the task is `running` (`awaiting_pr`) | scheduler terminal-done guard |
| 7 | Exactly one status reply is posted to a source GitHub issue, only at PR-open time | `scheduler.post_issue_pr_comment` |
| 8 | Nothing runs unbounded: worker timeout 3600s, retries capped, review rounds capped | reaper + `_handle_precommit_failure` + review cap |

### Standalone Dashboard Request Boundary

The standalone page always uses a dark background and readable light text,
regardless of your browser theme. The embedded dashboard keeps its existing
colors.

The optional `dashboard.standalone` server binds only to a loopback IP. For
state-changing browser requests, it rejects cross-site/same-site Fetch Metadata,
validates the HTTP Host as `localhost` or a loopback IP (including `::1`), and
requires any supplied `Origin` to be valid and match the request scheme, host, and
port. Headerless non-browser API clients remain supported; this is a CSRF check,
not authentication, so do not expose the standalone API through a non-loopback
proxy. GitHub issue synchronization is POST-only so its importer cannot be invoked
by a cross-origin GET.

### Dashboard Error Messages

Hermes Webapp and Desktop show the first non-empty API message (`detail`, then
`error`). Without either, they show the HTTP status text or standard reason,
falling back to `HTTP <code>` if neither is available. Raw HTTP response bodies
are not shown; connection failures still display their own messages.

In Hermes Webapp and Desktop, **Test Clone** waits up to 2 minutes 30 seconds.
**Run Dispatcher** and **Run Now** in the cron panel each wait up to 20 minutes.
These are dashboard response deadlines only: backend time limits and
cancellation behavior are unchanged, and other requests keep their defaults.

### Dashboard Pipeline Status

Task list, detail and session reads expose `pipeline_status`: `key`, `label`,
`reason`, `next_action`, `activity`, `active_session_id`, and `valid_until`.
For timed snapshots, subtract server `observed_at` from `valid_until` (Unix
seconds), then subtract monotonic time elapsed since request start. Both
dashboards stop claiming active work or merge readiness after expiry, even
when refresh fails. Task rows and batched SQLite facts share a snapshot; the
projection makes no live GitHub request.

Only a matching `active_session_id` marks a session ongoing. Fresh
`activity: "worker"` with `worker_execution_id` exposes Stop; dispatcher
packaging does not. `POST /tasks/{task_id}/stop` accepts that ID as optional
`expected_execution_id`. A stale or unconfirmed execution returns 409 without
stopping it; refresh before retrying. Omission retains legacy behavior.
`POST /tasks/{task_id}/move` answers 409 without changing anything when the
target is a `running` row that has no current worker execution (the packaging
phase after its worker exited): the message says so and names **Recover** as
the way to requeue it, whether or not the request carries
`worker_execution_id`. For a task with a live worker, operator moves need no
`worker_execution_id` (the row's current ID is used, and a supplied value must
match it); agents keep sending theirs. Any other teardown refusal, such as the
pending-outcome guard, answers 409 with its own message instead of a server
error. Recover also cannot override the legacy checkout guard.
Existing lanes, session history and auto-merge badges do not prove activity
or merge readiness; **Check PR** asks the operator to verify GitHub state.

### Open Chat

In Hermes Webapp and Desktop, **Open Chat** uses the machine and profile that
provided the session, even if you switch machines before opening the link.
In the legacy Hermes dashboard, **Open Chat** opens in the same tab, where the
dashboard sign-in is available. The standalone dashboard does not offer
**Open Chat**.

### Dashboard Discussion and Interview Reads

In dashboard dialogs, **Escape** closes only the frontmost dialog, leaving any
draft in the dialog underneath intact. Page scrolling resumes after the last
dialog closes.

The embedded and standalone dashboards share the same task router.
`GET /tasks/{task_id}` returns the newest comment page inside `task`.
`GET /tasks/{task_id}/comments` returns that page at the top level or seeks strictly
older when given both `before_created_at` and `before_id`. Both GETs default
`limit` to 99 and clamp larger positive integers to 99; invalid limits or
partial/invalid cursor pairs return 422.

Pages are ordered by `(created_at DESC, id DESC)`. `comment_count` counts all
stored comments for the task, and `next_cursor` is the last returned row's
`{created_at, id}` when another page exists, otherwise `null`. The modal shows
the total and reverses each page for chronological display. **Load older
comments** prepends to the loaded history; comments inserted ahead of the cursor
appear after reopening or refreshing task details, not while paging backwards.
Session polling does not reset the discussion.

`GET /tasks/{task_id}/interview` returns `{ok, question, reply, active_interview,
question_id}` independently of discussion pagination, without changing comments.
It selects the latest Grill-with-Docs question and earliest matching reply, or
the metadata fallback when neither a question comment nor a recorded reply
exists. Absent fields are `null`.

`question_id` (`interview_question_id` in details and session status) is the
comment ID or an opaque `metadata:` token while awaiting input, otherwise
`null`. Send it with `POST /tasks/{task_id}/interview-reply` to reject stale
answers with 409 and no changes; refresh and review before retrying. Omission
retains legacy behavior.

---

## 2. Board & Task Model

### 2.1 Project Workspace & Multi-Repository Architecture

Zero Factory organizes work into **Project Boards** that contain one or more equal peer Git repositories:

- **Board Container (`boards`)**: Identified by an explicit user-configured **Board Slug** (e.g. `ecommerce-suite`, `order-system`). Contains project-wide metadata:
  - `slug`: Unique board identifier used in CLI, URLs, and task routing.
  - `description`: Scope and purpose of the project.
  - `architecture`: Cross-service architectural boundaries, interface schemas, and inter-service contracts (injected into agent prompts).
  - `max_concurrent_running`: Caps concurrent active tasks for this project (default 1).
  - `auto_record_memory`: Automatic convention & gotcha extraction toggle.
  - `jira_url`: Linked Jira Cloud project / filter URL.
- **Equal Peer Repositories (`board_repositories`)**:
  - Each repository is an equal first-class peer (`board_slug`, `repo_alias`, `git_url`, `target_branch`, `additional_reviewer_usernames`).
  - Every repository features independent configuration: custom target branch (default `main`), trusted reviewers, independent precommit verification (`.zerofactory/precommit.sh`), independent OpenWiki machine-readable docs (`openwiki/`), and GitHub issue templates.
  - Tasks declare both `board_slug` and `repo_alias`. Sibling repositories on the board check out side-by-side in workspaces for cross-repo inspection.

### 2.2 Statuses, 4 Actor-Based UI Columns & 13 Stages

| Status (`tasks.status`) | Valid `tasks.assignee` | Derived UI Column (`ui_column`) | Meaning | Who moves tasks here |
|---|---|---|---|---|
| `triage` | `human`, `zf-orchestrator` | `human` (when `human`) or `todo` (when `zf-orchestrator`) | Goal/issue awaiting human triage, interview, spec approval, or queued for orchestrator triage (`grill` / `spec_draft`) | importer (`human`), orchestrator, human |
| `todo` | `zf-builder`, `zf-reviewer`, `zf-goldfish`, `zf-orchestrator` (only when `triage_phase = "recovery"`) | `todo` | Atomic, actionable AI queue (`spec_audit`, `building`, `review`, `recovery`) ready for dispatcher pickup | orchestrator, human, dispatcher (review reroute / unblock / recovery) |
| `running` | `zf-builder`, `zf-reviewer`, `zf-orchestrator`, `zf-goldfish` | `running` | Worker active **or** dispatcher packaging (`awaiting_pr`, `packaging` stage) | dispatcher (atomic claim, packaging phase) |
| `blocked` | `human` | `human` | **Human gate only** (`awaiting_merge` or `blocked`): awaiting merge, review cap, or post-recovery escalation | reviewer, orchestrator, dispatcher, human |
| `done` | Preserves prior assignee or `human` | `done` | Completed — **strictly terminal** | dispatcher (MERGED/CLOSED/no-diff), human, orchestrator |

### 2.3 Metadata flags & counters

| Key | Set by | Meaning |
|---|---|---|
| `awaiting_pr` | reaper (worker exit 0), `move_task` by agents | Builder work finished; the task stays `running` while the dispatcher packages → PR → reviewer |
| `close_pr` | `move_task` by humans when `pr_url` exists | Human closed task; dispatcher must archive the PR + remote branch |
| `issue_pr_comment_posted` | dispatcher after issue reply | Source-issue reply already sent (extra dedup guard) |
| `packaged_by` | dispatcher at PR packaging | Assignee that authored the packaged PR (review reroute target) |
| `external_issue` | issue importer | `{source: github\|jira, id, key, repo_or_project, has_ai_request, url}` |
| `worker_pid`, `session_id`, `started_at` | worker spawner | Active worker bookkeeping |
| `sessions[]` | worker spawner / reaper | Per-handoff session log (`ongoing` → `finished`/`aborted`/`timed_out`/`failed`) |
| `worker_failure_retries`, `last_worker_failure` | reaper | Crash/timeout retry budget (`DEFAULT_MAX_WORKER_RETRIES = 3`) |
| `precommit_retries`, `last_precommit_error` | `_handle_precommit_failure` | Precommit gate retry budget (max 3) |
| `pending_precommit_failure` | `_handle_precommit_failure`; cleared by the dispatcher reaper | Recorded gate rejection awaiting confirmed teardown of the worker that owns the attempt; does not authorize a retry |
| `conflict_retries` | conflict handlers | Merge-conflict retry budget (`ZEROFACTORY_MAX_CONFLICT_RETRIES = 3`) |
| `processed_review_comment_ids`, `last_reviewed_commit`, `review_round`, `commit_review_count`, `review_cap_reached` | step-3 review routing | Review-round bookkeeping, cumulative per PR across rework commits; Recover used to release an operator hold still applies the existing cap to deferred feedback |
| `permanently_blocked`, `blocked_reason` | reaper / dispatcher | Hard-stop marker + human-readable cause (display only) |
| `blocked_reason_type` | `move_task` (from `block --reason <code>`), dispatcher | Canonical routing code — `changes-requested` / `approved` / `human-gate` / `stuck` (retry budget exhausted), matched exactly, never prose |
| `awaiting_interview`, `last_interview_reply` | orchestrator grill flow | Human interview state |
| `target_repos` | task creator, orchestrator, split flow | List of target repo aliases for multi-repo triage tasks |
| `decomposed_into` | `split_task` API/CLI | IDs of child tasks generated during triage decomposition |

### 2.4 Multi-Repository Triage Decomposition

In multi-repo project boards, cross-cutting bugs or features frequently impact two or more peer repositories (e.g., an authentication contract change impacting both `frontend` and `backend`).

Because Zero Factory adheres to strict Git worktree isolation—binding each active builder task to a single repository checkout (`tasks.repo_alias`)—a single builder session cannot commit or open pull requests across multiple repositories simultaneously.

**Decomposition Workflow:**
1. **Multi-Repo Triage Task Creation**:
   - The user or importer creates a `triage` task declaring `target_repos: ["frontend", "backend"]`.
   - The dashboard Kanban card displays the `🔀 2 repos (frontend, backend)` badge and indicates `Ready to Split`.
2. **Decomposition Execution**:
   - **Via Dashboard**: The human clicks `🔀 Split into Todo` in the Task Detail modal.
   - **Via Agentic Orchestrator**: `zf-orchestrator` executes `hermes zerofactory split <task_id>` after resolving scope and acceptance criteria.
   - **Via CLI / API**: `hermes zerofactory split <task_id> [--repos front,back]` or `POST /api/plugins/zerofactory/tasks/{task_id}/split`.
3. **Atomic Task Separation**:
   - For each target repository, a dedicated child task is created in `todo` assigned to `zf-builder` with `repo_alias` set to that repository and acceptance criteria extracted from the parent triage task.
   - Child tasks are linked to the parent via `task_links` with `link_type = 'relates_to'` (ensuring both child tasks can run in parallel without blocking each other).
   - The parent triage task is marked `done` (assignee `zf-orchestrator`), recording `decomposed_into` in metadata and posting an audit summary comment.
   - The dispatcher is asynchronously kicked to spawn builder workers for the new `todo` tasks.

### 2.5 Titles are state-free and never used for operational logic

Task titles never carry mutable lifecycle state and are strictly display text — UI badges and dispatcher routing derive exclusively from structured fields:
- "waiting for merge" = `status=blocked && assignee=human`
- "merge conflict" = `metadata.conflict_retries` present or git index conflict verification
- PR author = `metadata.packaged_by`
- Triage state = `status='triage'` or `assignee='zf-orchestrator'`

Task titles are preserved as provided (titles are never automatically renamed or mutated) and are strictly display text. Task titles are never inspected for dispatching, reaper, packaging, conflict resolution, or reviewer routing logic. All lifecycle state, triage state, and routing derive strictly from dedicated database columns (`status`, `assignee`) and structured `metadata`. On GitHub, the `[AI:<profile>]` attribution prefix is added to PR titles and bodies (`ai_prefix`).

### 2.5 State machine

```mermaid
stateDiagram-v2
    [*] --> triage: GitHub/Jira issue import<br/>or goal submitted
    [*] --> todo: atomic task created

    triage --> todo: orchestrator decomposes<br/>scope is clear
    triage --> blocked: grill-with-docs<br/>interview question
    blocked --> triage: human interview reply

    todo --> running: dispatcher claims<br/>capacity available
    running --> running: worker exit 0<br/>awaiting_pr: packaging phase
    running --> todo: PR opened<br/>routed to zf-reviewer
    running --> todo: crash/timeout within budget<br/>queued for auto-retry
    done --> done: MERGED / CLOSED<br/>terminal guard

    todo --> blocked: budget exhausted /<br/>unverifiable state
    running --> blocked: budget exhausted
    blocked --> todo: parents done (unblock)<br/>or review reroute
    blocked --> done: human close (terminal,<br/>archives PR via close_pr)

    done --> [*]
```

---

## 3. The Deterministic Dispatch Cycle

Runs every `DISPATCH_INTERVAL_SECONDS = 30` in the gateway background thread
(`_dispatcher_loop`) and on demand (API `move`, watchdog cron). A cross-process file lock makes
concurrent cycles skip safely.

### Local native intake

**Report-only preflight.** A trusted operator can use
`dispatcher.native_intake_queue submit` to save an immutable private request
for one explicit existing task ID and one named operator profile, even if the
identifiable task will later be rejected. The operator supplies an existing
database, a private queue directory (mode `0700`), and an operator-owned
profile JSON file (mode `0600`), all by absolute path. The profile fixes
the board, repository alias and Git URL, target branch, full base commit ID,
and builder and check recipes. The request binds the database, the task
creation event and timestamp, and the exact profile without recording its
command arguments. Identical submissions are idempotent; changed bindings
cannot replace a saved request.

`dispatcher.native_intake_queue report` evaluates only saved requests against
one existing read-only SQLite snapshot. It returns a JSON array with one
entry per saved task: `task_id`, `profile`, `base_sha`, `status` (`eligible`
or `rejected`), and `reason` for a rejection. Replaced tasks, changed bindings,
repository or policy drift, auto-merge, prior enrollment or retirement, and
non-pristine task metadata or activity can all cause rejections. The report
neither scans board holds nor derives mappings from task text.

An eligible result is point-in-time board/task/policy preflight only, not a
reservation or permission to enroll. It does not validate the workspace,
keeper, or Git refs. Neither command changes board metadata or activity,
provisions anything, starts a service, runs the recipes, enrolls or releases
work, publishes, or merges. They do not change any human gate.

**Prospective human-held card preflight.** Before saving a request, an operator
can check one explicitly named, ordinary `blocked/human` card against the
reviewed profile:

```bash
python3 -m dispatcher.native_intake_queue --db ABS --queue ABS --profiles ABS \
  preflight --task ID --profile NAME --profile-digest HEX
```

This is a read-only check: it saves no request, enrolls nothing, and leaves
the card and its hold unchanged. A rejection for unsupported metadata lists
the key names, not their values. This does not verify the offline seed or
target head, and passing is not approval. Omit `dedup_key` and `target_repos`
for native held canaries. If a held request is rejected for unsupported
metadata, preserve the card, hold, and request rather than repairing them;
selection of a fresh card requires separate authorization.

**Board nomination (opt-in).** **Queue for native intake** saves one durable
`<task_id>.json` in a private operator inbox for the selected eligible Todo.
It leaves the card and its activity unchanged. The saved nomination pins the
one reviewed dashboard-server profile by name, digest and base, plus the
original creation timestamp and event ID. The feature is disabled by default.
Set `ZEROFACTORY_NATIVE_NOMINATIONS` to the absolute private inbox path,
`ZEROFACTORY_NATIVE_NOMINATION_PROFILES` to the absolute private profiles
file, and `ZEROFACTORY_NATIVE_NOMINATION_PROFILE` and
`ZEROFACTORY_NATIVE_NOMINATION_DIGEST` to the exact reviewed profile and digest.
The inbox must be on a writable (not read-only) mount.
When a Todo is opened, the board offers nomination only if the read-only GET
finds the private inbox path and the single pinned reviewed profile usable by
the dashboard at that moment. GET reports configuration readiness, not task
eligibility or approval. POST checks the configuration again before saving
and separately checks the card's eligibility.
This is not `submit-todo`: there is no hold, enrollment, schedule, or consumer.
The [operator handoff](INTAKE_RUNBOOK.md#capture-a-board-nomination) keeps
target-base and seed preflight separate from capture and requires separate
approval before running the original nomination.

**Report-only Todo selection.** The
[operator nominations file](INTAKE_RUNBOOK.md#preview-nominated-todos-without-submitting)
binds each candidate to an exact recipe and base. The selector previews only
those cards and reports why a candidate failed the task, recipe, target, or
seed checks. It does not derive nominations from task text or save a request.

**One-shot manual intake inbox (optional).** On the trusted operator host,
run `python3 -m dispatcher.native_intake_manual_consumer --inbox ABS`.
The single-slot inbox is operator-owned (mode `0700`) and is not the board
nomination inbox, scheduled canary inbox/queue, or runner state. The
operator stages `approval.json` (owned by the operator, regular, one hard
link, mode `0600`). Its exact string fields are `db`, `profiles`, `seed`,
`nomination`, and `state_root` (absolute canonical paths outside the inbox),
and `approval_sha256`. Record that 64-character lowercase hexadecimal
digest when issuing separate approval for the exact original nomination
bytes, including the task, creation event, profile and base; never
substitute the advisory selector output or recalculate it to accept a change.

The consumer attempts a nonblocking lock for this invocation and writes an
identical durable `active.json` (mode `0600`) before the handoff. It handles
at most one offer without scanning board nominations or any queue. Repeat
only the same command, offer, nomination, and state to observe or resume
the attempt. The active pin outlives the process and stays on unresolved
results; do not clear ambiguous state to force progress. The consumer
clears only the active pin on verified `packaged` with `drained: true`.
Only then may the operator replace `approval.json`. Repeating the old
offer reports the same package rather than starting a new attempt.

An offline clone timeout during the read-only seed preflight creates no
native attempt, though the inbox pin remains. A timeout after reservation
leaves the exact approval, pin, reservation, and any partial checkout
intact for operator diagnosis. An exact retry refuses an unconfirmed
reservation; it does not reclone or clean up the attempt.

The [raw named-file handoff](INTAKE_RUNBOOK.md#run-the-raw-named-file-handoff),
`dispatcher.native_intake_handoff`, instead takes explicit named paths and
the approval digest; it provides the per-task nomination snapshot and
runner state, not the single-slot inbox controls. See the
[manual intake runbook](INTAKE_RUNBOOK.md#run-one-approved-inbox-handoff)
for the full procedure. Neither path schedules intake, changes existing
holds or approval gates, publishes, or merges. Leave the intake timer
disabled and [retire or replace the temporary dashboard overlay](INTAKE_RUNBOOK.md#retire-the-temporary-hermes-dashboard-overlay)
before any separately authorized lift of the legacy checkout fence.

**One-shot scheduled runner for an approved inbox offer (optional).** For
automatic invocation, use
`python3 -m dispatcher.native_intake_scheduled_runner --inbox ABS --receipts ABS`.
Use existing operator-owned directories (mode `0700`) with absolute
canonical paths. Keep the receipt directory disjoint from the inbox,
handoff state root, offline seed, and every named input, including through
bind aliases. The runner shares the manual inbox lock and consumes only
the operator-staged `approval.json`. It neither discovers nominations nor
reads the separate scheduled canary queue. Manual invocation remains
available through the manual command above, without scheduled receipts.

An overlap returns `busy` and does not advance work. `enrolled`,
`starting`, and `running` are progress. Nonzero exit and diagnostic stderr
call for operator review: preserve the exact offer, original nomination,
state, and any active pin; do not switch offers or paths to bypass a refusal.
Only verified `packaged` with `drained: true` earns a private,
append-only receipt, keyed by SHA-256 of the exact offer bytes. The runner
makes the receipt durable before removing the active pin. The receipt is
the completion record; stdout is not guaranteed to be delivered.
If interrupted before the receipt is durable, the next pass re-verifies
the pinned attempt and records completion. If the receipt and matching
pin both remain, the runner re-verifies the same drained task, base, and
commit before removing the pin and returning `already-recorded`; if it
cannot match or verify them, it refuses and preserves the pin. With no
pin, a valid receipt for the unchanged offer returns `already-recorded`
without rerunning the handoff. See the
[scheduled runner runbook](INTAKE_RUNBOOK.md#run-one-approved-inbox-offer-automatically).
The command does not install or activate a schedule, release existing
holds, lift the legacy checkout fence, publish, merge, or change any
approval gate.

**Approved-envelope launcher (optional).** An operator or external caller
can name one separately approved envelope:

```bash
python3 -m dispatcher.native_intake_approval_launcher --approval ABS \
  --approval-sha256 HEX --inbox ABS --receipts ABS [--wait-seconds N]
```

The input is an operator-owned regular file (mode `0600`, one hard link)
outside the two disjoint, existing operator-owned directories (mode `0700`).
Both directories must be on the same filesystem mount. Use absolute canonical
paths. The separately supplied CLI digest pins the exact envelope bytes;
the envelope's `approval_sha256` field pins the exact original nomination
bytes. The launcher cannot create an approval and
does not scan the board, nominations, or queues for candidates.

Under the shared nonblocking inbox lock, it stages only the exact approved
bytes and uses the same scheduled runner as above. A concurrent trigger
returns `busy` without acting. It follows only this offer through `enrolled`,
`starting`, and `running`, for 120 seconds by default (integer 1–300).
The observation limit does not interrupt an in-flight operation. Timeout or
refusal exits nonzero with a diagnostic and preserves any staged offer and
pin without stopping a worker or switching offers. Retry the exact same
inputs to resume after a timeout or interruption. For verified `packaged`
with `drained: true` or a valid `already-recorded`, it atomically moves only
the exact staged offer without replacing an existing file, after the receipt
is durable and the active pin is gone. It archives the offer as
`<approval-sha256>.approval` beside `<approval-sha256>.json` in the receipt
directory and keeps the original envelope. Replay after retirement requires
an empty inbox and validates the archive and receipt without restaging.
With an archive and a nonempty inbox, the launcher refuses and preserves
both. Neither replay starts another attempt or creates a second receipt.

See the [approval launcher runbook](INTAKE_RUNBOOK.md#launch-intake-for-one-approved-envelope).
This is a one-shot entry point, not schedule installation or activation.
Existing holds, the legacy checkout fence, and publication and merge gates
remain unchanged.

**Record and hand off one approved envelope (optional).** The trusted
operator reviews and separately approves the exact final envelope before
explicitly committing that decision to a private event:

```bash
python3 -m dispatcher.native_intake_approval_record --approval ABS \
  --approval-sha256 HEX --event ABS --inbox ABS --receipts ABS [--wait-seconds N]
```

The supplied digest is the previously recorded SHA-256 of the exact outer
envelope bytes, not the nomination digest. Use absolute canonical paths
and an existing operator-owned event parent (mode `0700`) outside the
private inbox and receipt directories. After verifying the private envelope
against the supplied digest, the recorder durably commits a private sibling
delivery binding first. It pins the operator, exact event and its path, inbox
and receipt paths and directory identities, and wait option. The recorder
then durably writes the unchanged three-field event format. Both files
are mode `0600` with one hard link; neither write replaces an existing
file. The recorder delivers the event directly through the
[existing hook](INTAKE_RUNBOOK.md#hand-off-one-recorded-approval-event),
which invokes the fixed installed launcher. The launcher's local receipt
acknowledges verified packaging, and the archived offer supports exact replay;
the event and binding do not acknowledge completion.

If interrupted, repeat only the exact command with the same inputs and
directories. The recorder can finish from the binding alone or make the
same safe event durable again and re-deliver it in place. A different or
unsafe record, or an event without its binding, is preserved and refused.
Keep both records and the original envelope immutable. See the
[recorder runbook](INTAKE_RUNBOOK.md#record-and-hand-off-one-approved-envelope)
for recovery and staged wrapper rendering from a clean release checkout.

This one-shot action can produce only a local native package. A nomination,
advisory report, digest, or event does not grant approval, and a packaged
commit does not authorize publication or merge. There is no queue scan,
automatic retry or backoff, progression to the next event, board trigger,
live subscription, service, or timer. Do not resume production intake,
release existing holds, lift the legacy checkout fence, or change gates
as part of this procedure.

**Report-only approval-to-submit bridge.** A trusted operator can preview
one explicitly named, existing private v1 approval event:

```bash
python3 -m dispatcher.native_intake_approval_shadow --event ABS \
  --approval-sha256 HEX --db ABS --profile NAME --profile-digest HEX
```

The independently supplied outer digest must match both the event's pin
and the exact envelope bytes. The explicit board database, named profile,
and reviewed profile digest restrict the check to one board and repository
recipe. The preview reads task eligibility and checks the current target
against the pinned base and verifies the offline seed. Stale, unknown, or
mismatched inputs return `refused` with a reason and nonzero exit. A
`would-submit` result includes `task_id`, `profile`, `base_sha`, and
`approval_sha256`; it is a point-in-time report, not proof of approval.

The bridge does not scan for work, stage an offer, launch or enroll work,
arm a lane, enable automation, authorize publication or merge, or change
existing holds or gates. It has no subscriptions and does not require
event delivery. Use the [preview procedure](INTAKE_RUNBOOK.md#preview-one-approval-event-without-submitting)
instead of invoking the delivery hook solely for a preview.

**Reusable operator approval lane.** The
[submit command](INTAKE_RUNBOOK.md#submit-through-one-operator-lane)
takes one named envelope and its previously approved outer digest. It
serializes submissions into a shared private inbox. It reserves the lane
durably before writing the immutable event and binding for the approved
digest. Even an interruption before staging blocks later work until an exact
replay verifies completion and retirement. Pausing blocks new submissions
without stopping one already admitted. Only a trusted operator can submit;
no nomination or timer starts the command, and local completion does not
authorize publication.

**Restart-safe native handoff (direct runner).** For one explicitly
approved nomination, the [operator runner](INTAKE_RUNBOOK.md#run-one-restart-safe-handoff)
pins the original card creation and exact recipe to its private state. It may resume
its own interrupted queue write, but never starts a second attempt when an
existing reservation has no matching enrollment. A verified local package
does not advance publication or merge.

**Explicit Todo intake.** From the trusted operator host, use
`submit-todo --task ID --profile NAME --profile-digest HEX` with the same
absolute database, private queue and profile paths. This action is not
**Move to Todo**. It checks the reviewed digest and existing native
eligibility, then puts one fresh unlinked Todo card on a native intake
hold and saves its request. The hold is bound to the original queue
directory and exact request, including the reviewed profile and base.
The queue report and status reject pending requests with a mismatched
binding. The consumer checks that binding before reserving an attempt
and again at enrollment. Ordinary human-created holds keep their existing
eligibility rules. The command never changes another hold or starts a
consumer. If saving fails after the hold was recorded, leave the card
held and retry only the exact original command; never move it back to
Todo to retry.

 **Read-only intake status.** See the [intake operator runbook](INTAKE_RUNBOOK.md)
 for scheduled readiness, incident handoff, and base rotation. On the trusted
 operator host, run with absolute paths, using the consumer's persistent
 attempts directory:

```text
python3 -m dispatcher.native_intake_status --db ABS --queue ABS \
  --profiles ABS --attempts ABS [--check-base]
```

The command returns one JSON object with `profiles` and `requests`. Only
explicitly saved requests appear:

- `queued`: valid pending request.
- `rejected`: request rejected, with a reason. Status and the consumer
  both refuse malformed request files, including JSON with duplicate keys.
- `attempted`: durable attempt marker but no native enrollment record. This
  is not proof of failure; inspect the preserved attempt.
- `enrolled`: exact native phase `queued`. Other native phases are reported
  as `starting`, `running`, `held`, `packaged`, `cancelled`, or `retired`.
  Native rows include a `drained` boolean and a reason when available.
- `retired`: only these rows also include `retired_phase`, the archived
  phase (`held`, `packaged`, or `cancelled`). The field does not verify
  publication, a packaged commit, or keeper release.

The daily metrics report lists `starting` and `running` native jobs under
**Native Intake In Flight**, not **Active Blockers**. The task's board hold
and column, board column counts, and publication and merge gates are unchanged.
The last-24-hour completion count includes completions exactly 24 hours
before the report and excludes completions timestamped after the report time.

The command is offline by default (`base_status: unchecked`). With
`--check-base`, it reads the configured target branch head from public
GitHub over HTTPS without credentials: `current` means it matches the
pinned base, `stale` means it differs, and `unknown` means it cannot be
determined (for example, the repository is private, unavailable, or
unsupported). Do not treat `unknown` as `current`. Staleness is advisory.
After `main` advances, rotate the pinned seed and profile to the reviewed
new base and update the fixed timer digest before accepting new work.

**Alert-only intake monitoring.** Run `dispatcher.native_intake_monitor`
with the status command's `--db`, `--queue`, `--profiles`, and `--attempts`
paths and a separate private `--state` directory (mode `0700`). It prints
one JSON line per new alert, recovery, or handoff; send it to the operator's
existing log or alert destination. Keep the state directory between runs
to preserve grace periods and avoid duplicate alerts. Run the updated monitor
against the current binding before rotating so it can record that binding.

Before switching the consumer, monitor, and status command together, record
and hand off any open old-queue alerts. An `unwatched` event means the old
condition is no longer observed, not that it cleared. Preserve the old
queue and attempts for inspection. A condition that clears while still
observed, such as the timer returning to health, is `resolved`.

Investigate timer, consumer, dispatcher, and status-read failures separately.
Consumer failures alert immediately. A successful consumer completion requires
a recorded normal exit with status zero and a successful service result after
the consumer has finished starting. The monitor retains the last observed
success for the current boot and consumer unit, even while a later run is in
progress, unavailable, or failing. That history does not mask a failure.
Without a prior success, a no-completion alert opens unless the loaded timer
is within `--max-timer-age-seconds` of its recorded activation. An observed
failure clears only after a newer successful exit. A service reset, an
in-progress activation, or a timer trigger or restart is not recovery evidence.

A held request is an immediate alert with a reason; for an ambiguous
attempt, preserve the original checkout and keeper if present. A stalled
enrollment or startup calls for checking dispatcher and keeper health,
not launching a second attempt. Treat a stale base as a prompt to review
seed/profile rotation and two consecutive unknown checks as a lookup
failure. An unknown result does not clear a stale alert for the same
pinned base. The monitor never performs these operator actions or changes
any gate.

**Desktop alert delivery.** On hosts with a user desktop, schedule
`dispatcher.native_intake_delivery` as a separate job with
`--state ABS` pointing to its own private directory (mode `0700`).
It reads the monitor's journal, sends local desktop notifications for new
alerts, recoveries, and handoffs, and advances its journal position after
accepted delivery. When upgrading an existing installation, update the
delivery job before the monitor so it recognizes handoff events. If
notifications are unavailable, fix the desktop session and leave the cursor
in place for retry, subject to journal retention. A crash
before saving the cursor can replay a notification. The delivery job also
checks for missed monitor completions. An open watchdog alert stays open
through startup grace and resolves only after delivery observes a recent
successful monitor completion. This check cannot detect a stopped host or
user service manager while either is down.

**Optional off-host heartbeat.** The standalone
`ops/systemd/user/zerofactory-intake-heartbeat.service` and
`ops/systemd/user/zerofactory-intake-monitor.service.d/heartbeat.conf`
templates ship but are not installed or enabled by default. The `OnSuccess=`
drop-in attaches to the existing monitor without replacing its main unit or
changing its timer, other triggers, board state, holds, or gates. No new
timer is needed. Do not start the sender manually. After a successful monitor
observation, the sender makes one empty HTTPS GET to an approved off-host
endpoint. An observation can succeed while reporting alerts: the heartbeat
tests host and user service manager reachability and monitor completion,
not intake or task health. Use a pinned reviewed release and an original URL
file (mode `0400` or `0600`) in a private directory (mode `0700`) via systemd
`LoadCredential=`. Keep the secret URL path out of pasted output and share only
nonsecret diagnostics. Both the isolated off-host test and any later
production activation require separate approval. See `docs/INTAKE_RUNBOOK.md`
for the recipient check and scoped rollback.

**Single-profile scheduled intake (operator opt-in).**

1. The authorized operator configures one named profile for one board
   repository, a trusted private ordinary Git seed already loaded with the
   profile's exact base, a fresh empty private queue, and a separate persistent
   private attempts directory (mode `0700`). The empty queue keeps previously
   reported requests out of the activation. New work enters only through
   an explicit `submit` or `submit-todo` for that queue. The seed and its
   objects must be usable locally without fetching or GitHub credentials.
2. Pin the lowercase SHA-256 hex digest of the selected recipe object, computed
   over `json.dumps(recipe, sort_keys=True, separators=(",", ":")).encode("ascii")`.
   Pin the reviewed value in the timer invocation; do not derive it again on
   each pass. Before activating a new seed or base, run:

   ```text
   python3 -m dispatcher.native_intake_seed_check --profiles ABS \
     --profile NAME --profile-digest HEX --seed ABS
   ```

   The command checks the digest and verifies the exact commit using a
   temporary offline clone that it removes. A commit present only in the
   seed but unavailable to an ordinary clone does not pass. The command
   reads no board or queue state and changes no gate.
3. Run the separate one-shot consumer as the dispatcher account on
   the trusted scheduler host, with the local intake prerequisites below and
   with absolute paths:

   ```text
   python3 -m dispatcher.native_intake_consumer --db ABS --queue ABS \
     --profiles ABS --profile NAME --profile-digest HEX --seed ABS --attempts ABS
   ```

4. The consumer rechecks saved requests for that profile and provisions at
   most one eligible explicit task per pass. It reserves a durable per-task
   attempt directory before cloning from the pinned seed using only local Git
   file transport. No board comments or activity are added before enrollment;
   enrollment authority remains with `dispatcher.native_intake`. The consumer
   does not use the network, write to any remote, or sweep or release existing
   holds. It cannot publish a package or merge a PR.
5. Leave the attempt directory in place if a pass fails or is interrupted.
   The timer does not blindly retry an ambiguous attempt; inspect the original
   attempt and preserve its checkout and keeper if present. Pausing the timer
   stops future passes, not a running pass or enrolled work. Retirement and
   keeper release remain separate explicit operator actions on the existing
   paths below. Submit and report still only save requests and report
   preflight, and the dashboard provides instructions, not intake controls.

**Actual local intake.** The separate `dispatcher.native_intake` command
owns enrollment and can also be invoked directly when independently authorized:

1. The trusted local operator selects one existing, fresh single-repository
   task from the Dashboard in `blocked` status assigned to `human`, with no
   dependencies, previous worker, checkout, or PR. The operator supplies a
   clean, independent ordinary clone outside the managed worktrees, with its
   own `.git` directory and all Git objects present locally. Partial clones,
   linked worktrees, and shared Git objects are not supported. The clone's
   Git `origin` URL must exactly match the task's repository URL configured
   on the board. Prepare dependencies ahead of time: checkout checks,
   building, and packaging run offline. Create an empty, owner-only directory
   (mode `0700`) on private persistent storage outside the clone. Run as the
   dispatcher account on Linux with a working user systemd manager,
   `systemd-run` 258 or newer with `--expand-environment=no` and
   `--job-mode=fail`, cgroup v2 delegation, and the broker's trusted
   `/usr/bin/bwrap` and namespace support.
2. Invoke the local CLI with absolute paths for the database, workspace, and job
   directory. Pass JSON argv arrays containing only trusted operator-supplied
   commands, not secrets or untrusted input:

   ```text
   python3 -m dispatcher.native_intake --db ABS --task EXISTING_FRESH_HELD_TASK \
     --workspace ABS --job-dir PRIVATE_ABS --builder-argv JSON --check-argv JSON
   ```

3. Intake saves the request privately, starts one transient delegated
   user-systemd keeper for the job, initializes the broker under `--job-dir`,
   and enrolls the exact existing task selected by `--task`. A task deleted
   and recreated with the same ID cannot be enrolled by retrying the saved
   request. Success reports `task_id`, `phase`, and `unit` as JSON. The
   command neither starts the dispatcher nor claims work. The existing
   scheduler runs the builder and packages locally only with
   `ZEROFACTORY_NATIVE_DISPATCH=1`; otherwise the
   task stays parked, with no legacy fallback. Run that dispatcher inside the
   same `user@UID.service` cgroup subtree as the keeper, for example as a
   persistent `systemd --user` service. An ordinary SSH session scope outside
   that subtree does not work, even for the same account.
4. An interrupted direct command can resume only the exact request. If
   initialization began, intake authenticates the existing broker; it does not
   initialize it again. See the [recovery runbook](INTAKE_RUNBOOK.md#recover-an-interrupted-native-operation)
   for the distinction between an exact retry and an unresolved hold. A
   scheduled consumer does not retry a reserved attempt.
5. Keeper release is a separate operator action. It requires either an
   archived, drained native job or a verified request that never began
   initialization. A package awaiting publication must stay active until
   separately authorized publication archives the job. Otherwise retire the
   drained job explicitly. Archiving never stops the keeper automatically.

For each job enrolled through automated intake, the dispatcher records one
launch attempt before asking user systemd to start a runner in a transient
service separate from the dispatcher unit. If an interrupted or ambiguous
start leaves admission unconfirmed at the end of the bounded acknowledgement
window, the dispatcher places the task on human hold
(`runner_start_unconfirmed`) only if it can verify the exact original runner
lock and confirm that the same start attempt is still in the `starting` phase.
If the original lock cannot be verified, the start stays unresolved, further
native admission is blocked, and operator intervention is required. Do not
re-create or reclaim the lock. The dispatcher does not launch another runner.
Only the admitted original runner can build. Before packaging, that runner must
prove again that it still has authority for the exact job and its original keeper.

When only the dispatcher restarts on the same boot, the same build or packaging
attempt continues if the admitted runner and original keeper both survive.
The restarted dispatcher checks the existing attempt without launching
another. It does not retry after runner or keeper interruption. An unconfirmed
build or packaging outcome stays on human hold.

After a host reboot, the dispatcher holds jobs bound to an earlier boot
(`native_previous_boot`). It preserves the original attempt, receipts,
workspace, and any local bundle. Those holds do not prevent unrelated,
already enrolled native work from running. This exception requires a verified
earlier boot; missing or unverifiable evidence does not clear a safety hold.
A drained local package whose original cgroup is proven missing or replaced
is separately held (`native_packaged_binding_lost`). Neither hold resumes an
attempt, establishes broker drain, releases its checkout, or permits publication.
Cancellation still requires an explicit broker drain, and retirement still
requires proof of a drained terminal result.

If the dispatcher cannot resolve a pending or queued native task's managed
workspace path, that task goes on human hold
(`managed_workspace_resolution_failed`). Any recorded intent is preserved;
unrelated work continues.

Before applying migration 0006, stop and quiesce all prior-version
dispatchers, native runners, and `prepare` and `publish` invocations.
The migration atomically fences the old runner's `starting` → `running`
transition and the old publisher before it can perform remote operations.
Publication receipts committed before migration remain available to the current
publisher. Continue native work only with current executables. Do not roll
back native writers against the migrated board or reverse the migration in
place. Leave unconfirmed attempts on human hold rather than retrying them.

The [manual initialization and enrollment path](../README.md#native-tasks-on-the-zero-factory-board)
still uses a detached runner without the separate systemd service. Intake
does not create tasks, sweep holds, release legacy work, publish packages,
or merge PRs. Publication still requires explicit approval of the exact
artifact and board auto-merge off. Merging remains a separate decision.

### Legacy checkout safety

Activation is a separate, owner-approved, one-way installation change after
all old-version dispatcher, dashboard, and CLI writers are stopped and drained.
The installation records activation under the shared Hermes home at
`zerofactory-stop-markers/legacy-checkout-fence`. Installation and upgrade do
not activate the guard. Even without explicit activation, Zero Factory holds the
installation if it cannot trust the shared stop-marker storage or verify that the
guard marker is absent. Changing task metadata, board settings, repository alias,
or worker backend cannot override the hold or grant writer access.

While held, ordinary legacy workers do not start. Automatic retries and
runnable transitions such as **Recover** and **Move to Todo** are refused before
attempting to stop a worker; existing holds stay in place. Do not refresh,
resolve conflicts, package, or remove an existing legacy checkout. This applies
to known exposure and unknown checkout history alike. A process exit, Hermes
interrupt, idle or ended session snapshot, or task hold is not proof of writer
revocation. Zero Factory does not revoke Hermes access. Task and read-only PR
status checks remain available; a terminal PR does not authorize checkout removal.

The [native lane](../README.md#native-tasks-on-the-zero-factory-board) continues
using its own broker to seal and drain the builder before allowing packaging.
Publication still requires exact-artifact approval. For the designated review
of a published native package, dispatch records its single launch attempt
before provisioning a separate fresh checkout in that same dispatch. A failed
or interrupted attempt is not resumed, and the checkout is never reused.
Older review workers can safely defer under the legacy checkout guard.

```mermaid
flowchart TD
    S0["Step 0 — load settings<br/>max_active_tasks / max_concurrent_llm_workers"] --> S1
    S1["Step 1 — dependency unblock<br/>blocked child + all parents done -> todo"] --> S2
    S2["Step 2a — reap workers<br/>reap_active_workers + scanners"] --> S2B
    S2B["Step 2b — claim tasks<br/>capacity guards -> atomic UPDATE -> spawn worker"] --> S3
    S3{"ZEROFACTORY_SKIP_GIT?"} -->|no| S3B["Step 3 — completion & PR handling"]
    S3 -->|yes| S4
    S3B --> GUARD{"status = done?"}
    GUARD -->|yes| CLEAN["terminal-done guard:<br/>stop worker, remove worktree,<br/>close PR if close_pr, clear pointer"] --> S4
    GUARD -->|no| POLL["gh pr view"]
    POLL --> ST{"PR state"} 
    ST -->|MERGED| DONE1["done + cleanup<br/>delete remote branch"] --> S4
    ST -->|CLOSED| DONE1
    ST -->|CONFLICTING| CONF["conflict flow -> builder"] --> S4
    ST -->|review feedback| REVIEW["review routing:<br/>reroute to builder or escalate"] --> S4
    ST -->|approved| HUMAN["blocked + human<br/>awaiting merge"] --> S4
    ST -->|open / no PR| PACK["packaging fallback:<br/>precommit -> commit -> merge -><br/>push -> gh pr create -> todo + zf-reviewer<br/>post_issue_pr_comment"] --> S4
    S4["Step 4 — idle improvement scanner gate<br/>capacity + board limits + cooldown"] --> R["return counters<br/>unblocked/promoted/dispatched/prs_opened/..."]
```

### Step 1 — Dependency unblock
`task_links` DAG: any `blocked` task whose parents are **all** `done` becomes `todo`
(activity `unblock`). A review-cap park (`review_cap_reached`, arbitrated or plain) is the
exception: it waits on an arbitration verdict, the request timeout, a merged or closed PR or an
operator, never on its parents, so the sweep leaves it `blocked`.

### Step 2 — Reap, then claim
- **Reap** first (see §4). Then select claim candidates:
  `status = 'todo' OR (status='triage' AND assignee='zf-orchestrator')`,
  ordered by priority (`P0`→`P3`) then age.
- **Capacity guards** (all must pass): global `max_active_tasks` (all running tasks, including packaging),
  global `max_concurrent_llm_workers` (agent-running stages, excluding deterministic packaging, + active scanners + in-flight LLM cron jobs),
  per-board `max_concurrent_running` (default 1; all running tasks, including packaging).
- **Pre-flight (git boards)**: `check_unresolved_conflicts_safe` + `pull_and_merge_main` —
  conflicts route the task to the conflict handler **before** any worker burns tokens
  (fail-closed: unverifiable state → skip claim).
- **Atomic claim**: `UPDATE ... WHERE id=? AND status IN ('todo',...)` — zero rowcount
  means another cycle won the race; skip. On success, write session metadata and spawn the worker.

### Step 3 — Completion & PR handling
Polls tasks matching: `pr_url` set and not `done`, OR `blocked` with a builder assignee, OR
`running` + `awaiting_pr` (packaging phase), OR `done` with leftovers (`workspace_path` / `close_pr`). Per task:

1. **Terminal-done guard** — `done` is strictly terminal: stop worker, remove
   worktree, if `close_pr` → `gh pr close <pr_url>` + delete remote branch + `manual_done`
   activity, clear `workspace_path`, `continue`. Never commit/push/PR/reroute again.
2. **PR poll** (`gh pr view --json reviewDecision,state,url,mergeable,headRefOid`):
    - `MERGED` / `CLOSED` → stop worker, remove worktree, delete remote branch,
      status `done`.
   - **Explicit operator hold** → **Move to Human** on a task with a linked open PR
     holds it even without a reason. Neither reviewer approval nor actionable
     feedback releases the hold. Review routing and conflict handling wait; no
     review IDs or rounds are consumed while held. **Move to Todo** or **Recover**
     releases the hold and lets PR polling handle deferred feedback for the same
     head before any new builder work starts. The existing review cap still
     applies. A verified new PR head invalidates the deferred verdict; the
     dispatcher records this in task activity and queues a fresh review.
   - `CONFLICTING` → conflict resolution flow (unless a builder already resolved and is
     handing off — then fall through to packaging). Parks are the exception: with no new PR comment
     a plain review-cap park or a stuck park holds (`park_hold`), because it waits on a person, not on
     a merge, and an approval that answered an arbitration fix round goes to the approval park instead
     of a builder.
   - **`changes-requested` verdict (`blocked_reason_type`), `reviewDecision == CHANGES_REQUESTED`, or actionable PR review comments (`is_actionable_review_comment`)** → record comments (memory
     auto-extraction runs here), increment cumulative `review_round` across PR rework commits,
     refresh the worktree when needed, clear `blocked_reason` / `blocked_reason_type`, route back to builder on Round 1: `todo` + `assignee=<PR author>` + review-comment
     prompt block. Actionable review feedback from reviewers/humans overrides any prior `approved` status and unparks tasks back to `todo`. A standing
     `reviewDecision == CHANGES_REQUESTED` is fresh feedback everywhere except on an approval park (`blocked_reason_type == approved`): there the
     reviewer has already answered the fix commit, and GitHub keeps reporting the decision until the account that requested changes dismisses or
     re-reviews, so the park holds until a new review or comment (an unprocessed comment id) arrives. The dispatcher's own arbitration requests and
     arbiter verdicts are protocol, never feedback: they are not copied onto the task and do not re-queue a builder. When `review_round >= ZEROFACTORY_MAX_REVIEW_ROUNDS` (default **2**)
     → escalate: `blocked` + `assignee=human` + `review_cap_reached` (short-circuiting idempotently on subsequent poll cycles until recovered).

     On a review-feedback checkout refresh, the dispatcher confirms worker teardown and rechecks the accepted open PR and head under the checkout fence before retiring the pinned checkouts. Only known ignored directories in the primary (`.pytest_cache`, `.ruff_cache`, `node_modules` at its root, and `__pycache__` at any depth) can be moved aside. Tracked edits, untracked files, other ignored files, unsafe index flags, unverified checkout ownership, or a failed PR check defer refresh; sibling checkouts must be clean. The dispatcher checks the PR again before routing the builder.

     Archives live outside the task worktree at `<workspaces-root>/<board>/review-refresh-artifacts/<task_id>-<batch>/`. The root defaults to `~/.zerofactory/workspaces` and can be set with `ZEROFACTORY_WORKSPACES_DIR`. The dispatcher logs the exact path. If a move fails midway, already moved data stays in its original batch; a later eligible poll retries remaining moves against the same pinned inventory in a new batch. Look for all batches with the task ID prefix, inspect or copy out anything needed, and delete only those batches manually once the handoff is settled and the data is no longer needed.

     With arbitration on (`ZEROFACTORY_REVIEW_CAP_ARBITRATION`, default **0**: off, and the cap parks the task for a human as before; `1` enables it and needs a `zf-gatekeeper` profile)
     the cap also posts exactly one `[AI:zf-dispatcher] ARBITRATION REQUEST` conversation comment on the PR —
     carrying the request key `arbitration:<task_id>:<full_head_sha>:<attempt>` and the full head SHA — and parks the task
     (`blocked` + `assignee=human`) for the arbiter profile (`ZEROFACTORY_REVIEW_CAP_ARBITER`, default
     `zf-gatekeeper`) instead of the human. Each attempt is its own request: when the cap recurs on a head that
     was already arbitrated, the new request gets a new key, so the earlier request comment is never adopted for
     it and the verdict that answered the earlier attempt does not apply. `attempts` on an earlier request that is negative,
     non-numeric or missing reads as 0, so the next request is a valid attempt 1 keyed on it. While parked (request open or settled)
     the task is excluded from the Step 1 dependency unblock, conflict handling, ordinary review-comment
     routing and auto-merge; only a bound verdict, the request
     timeout, a merged/closed PR or an operator recovery moves it. A verdict counts only when the **first line**
     of a PR conversation comment (never an inline review body or review summary) is exactly
     `[AI:<arbiter>] ARBITRATION VERDICT: <FIX|MERGE|ESCALATE> | REQUEST: <key> | HEAD: <full sha>`, posted by an
     authorized GitHub account (`ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS`, default the account `gh` is
     authenticated as plus the repository owner), with `REQUEST` equal to the task's open request key and `HEAD`
     equal to both the request head and the live PR head; anything else is logged and ignored. **FIX** re-opens
     one bounded fix round (fresh review budget; the verdict body is the builder's entire brief, earlier findings
     are deferred) and the round closes once the reviewer answers the fix commit — a recorded review round or an
     approval whose review is on the fix commit (never one standing on the pre-fix head, and only once the
     builder has handed the fix over), closed on the poll that sees it, before any conflict routing — after which the verdict is no
     longer the brief and the closed protocol records (the recorded verdict, the dispatcher's fix-round note)
     stay on the task as history but are excluded from the builder's
     review-comment prompt; **MERGE** keeps it parked until the arbiter merges under its own sweep rules, and **ESCALATE**
     leaves it parked for the human. Before a verdict is consumed the dispatcher re-checks the flag and the
     human-review opt-outs (voiding the request into a plain park), and a reply is applied only inside
     `requested_at + ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS` (default **24**), after which the request
     expires into the human park. `requested_at` is always GitHub's `created_at` for the request comment, never this
     host's clock: a successful POST binds the request to the comment it names, resolved by id even when the
     thread shows an older same-key copy; only without an id of its own (gh failed after GitHub accepted, or
     the local state was lost) is the thread's copy taken by key, and until its timestamp is verified
     (`timestamp_pending`) the request consumes nothing, expires nothing and is never posted twice.
     Expiry is decided only by a poll that could read the PR conversation: when the
     fetch fails, the poll consumes nothing and expires nothing. At most `ZEROFACTORY_REVIEW_CAP_MAX_ARBITRATIONS` arbitrations per task
     (default **2**); beyond that the cap parks for a human as before. Tasks already flagged for human review
     (`permanently_blocked`, `hitl` / `manual-review` tags, HITL-labelled external issues) are never arbitrated,
     and without the arbiter profile on the host the request is not posted.
   - **`approved` verdict or `reviewDecision == APPROVED` (with no actionable comments)** → `blocked` +
     `assignee=human` ("Reviewer approved; awaiting human merge"). If late non-actionable comments arrive while already parked, they are forwarded to task comments idempotently without re-parking side effects. Auto-merge never runs while a review still stands as `CHANGES_REQUESTED`: a park is not a merge clearance.
3. **Packaging fallback** (no PR yet, or `done`/`blocked` handoff): deterministic
   **precommit gate** on the target repository (`repo_alias`) (§6) → conflict checks against the repository's configured `target_branch` → commit (conventional message) → merge latest
   target branch → push `task/<id>` → `gh pr create` (body carries `Fixes #N` / Jira link, reviewer assigned from repository's trusted list) →
   `todo` + `assignee=zf-reviewer` + `metadata.packaged_by` → worktree removed →
   **issue reply** (§10). In legacy packaging, if the task is held, recovered, or
   otherwise changed during validation, the attempt stops before staging or
   committing. If the task changes during the target branch merge, the attempt
   stops before pushing.
   No diff vs base ("No commits between") → clear packaging flags and
   retry the builder once without removing its worktree. Packaging waits for the reaper to
   reconcile the worker outcome, even after its PID exits. If the retry still produces no
   commits, park it for a human decision (`no-commits`), retain the worktree, and add a task
   comment with the worker log tail. Completed prerequisites do not release this park.

### Step 4 — Idle improvement scanner gate
The dispatcher spawns the per-board improvement scanner only when scanning is enabled,
the board has spare capacity (`running < max`, `todo < idle_scan_max_todo`), no scanner is
already active, the cooldown has elapsed, and global LLM capacity remains. Otherwise it
does not spawn an agent, so the gate costs 0 tokens. The spawned scanner runs as
`zf-orchestrator` in the selected repository; it is not gated by a scanner cron script.

---

## 4. Worker Lifecycle (deterministic supervision of agentic runs)

```mermaid
flowchart TD
    SP["spawn_agent_worker<br/>hermes -p PROFILE --yolo --cli --accept-hooks chat --query-file PROMPT_FILE"] --> META["write metadata:<br/>worker_pid / session_id / sessions[] ongoing"]
    META --> RUN["agentic session runs<br/>in worktree; logs to worker log"]
    RUN --> POLL{"reaper: proc.poll()"}
    POLL -->|"exit 0"| OK{"target status?"}
    OK -->|"triage + interview"| TRI["triage + human<br/>awaiting_interview"]
    OK -->|"already blocked/todo/triage"| KEEP["keep status"]
    OK -->|"builder completion handoff or COMPLETE"| AUTO["running + awaiting_pr = true<br/>-> step 3 packages PR"]
    OK -->|"builder missing handoff and COMPLETE"| FAIL
    POLL -->|"exit != 0"| FAIL["worker_failure_retries++"]
    FAIL --> FB{"budget left?"}
    FB -->|no| PERM["blocked + permanently_blocked<br/>human gate"]
    FB -->|yes| RETRY["todo — auto-retry on claim"]
    POLL -->|"PID gone / stuck"| STUCK["terminate, retries++, blocked<br/>timeout 3600s / inactivity 900s"]
    RUN -.->|"no proc, no live PID, no session,<br/>spawn grace expired"| ORPH["orphaned running -> todo<br/>activity worker_recovered"]
```

- Spawn command: `hermes -p <profile> --cli chat --query-file -` (with `--yolo --accept-hooks` only if unattended approvals are enabled).
  The private UTF-8 prompt file is supplied on stdin to avoid argv size limits. External adapters receive the file path through `{prompt_file}` (or the legacy `{prompt}` alias). Workers receive `HERMES_KANBAN_WORKSPACE`, `TERMINAL_CWD`, `HERMES_PROFILE`, profile-specific `HERMES_HOME`, and `ZEROFACTORY_WORKER_EXECUTION_ID`. The first two lines of the prompt also carry the dispatch identity because a worker's shell commands cannot rely on inheriting that environment variable.
- `hermes zerofactory` worker commands resolve through the selected Hermes profile's enabled plugin and `$HERMES_HOME/profiles/<profile>/plugins/zerofactory` link. The dispatcher repairs dangling profile links before spawning; task worktrees deliberately do not need a `.hermes/` plugin directory. To verify from a worktree, run `hermes -p <profile> zerofactory list` for the selected worker profile.
- Builder prompts require a final `ZF_WORKER_STATUS: COMPLETE` or `ZF_WORKER_STATUS: BLOCKED - <reason>` line. Only a marker inside the current execution's final assistant response (the last Hermes answer block) counts; markers echoed by progress or tool output earlier in the run are never treated as the final status. External `ZEROFACTORY_WORKER_COMMAND` adapters write plain stdout without that frame, so their marker is read instead as the last non-empty line of the current execution by exact match; any other final line yields no verdict. A blocked marker parks the task for human review even on exit 0; otherwise, exit 0 without an accepted current-execution completion handoff or an explicit `COMPLETE` in the final response uses the existing worker failure budget. The packaging gate also defers a running task whose worker evidence is unresolved at the worktree-mutating entry, while the linked-PR poll stays reachable so an externally merged or closed PR still reconciles for an active worker.

- Agent `move running` / `move done` reports are accepted only when their execution ID matches the currently dispatched worker and the task is still `running` under that agent. The API serializes this ownership check with dispatcher claims/recovery; matching an assignee role alone is insufficient. A tracked worker's same-status `running` report is a pure ownership acknowledgement — it returns `outcome: moved` without writing task state or metadata, so the reviewer prompt's pre-GitHub-write dispatch probe never resets the live worker's failure-retry budget. The CLI resolves the reported ID as `--execution-id` > `ZEROFACTORY_WORKER_EXECUTION_ID` > the newest complete dispatch header among the reporting session's user messages (`HERMES_SESSION_ID`, read-only from the actor profile's own `state.db`; `human`, `unassigned` and unknown actors resolve nothing before any file is probed, and the scan pages past malformed header candidates). Only a header at the very top of a user message counts. The session id is the caller's own context, not an authenticated identity — what gates the report is the token match plus the route's ownership checks. Missing or stale execution identity is recorded as `move_rejected` without changing task state or metadata.
- Native protected-write observers use the hook's session ID, not gateway environment variables. The worker profile's first stored user prompt and session workspace must match a private dispatcher launch record in the shared Hermes logs. That record selects the board database; the observer rechecks the running task's assignee and execution in the same transaction that records the sanitized comment and activity. The session, turn and tool-call IDs distinguish a new write from a replay. Desktop delivery is best-effort after commit, and the observers never grant approval or change task state.
- Workerless `running` rows, including `awaiting_pr` packaging rows, recover after `ZEROFACTORY_SPAWN_GRACE_SECONDS` (default **180s**) if no process, live PID, or ongoing session exists and no gate rejection is awaiting teardown. Stalled packaging without a pending rejection releases its slot; healthy deterministic packaging gets that grace window to proceed.
- Manual recovery requeues without signaling a live worker process group. In the same transaction, Recover retires any pending accepted-PR handoff without removing the PR link or worker identity. The scheduler reaps tracked exited children and checks each validated previous group once per unchanged task snapshot. Live or unconfirmed recovered workers still occupy an LLM slot. When the groups are gone, stale markers are cleared before replacement. The reaper checks that the scanned task still owns the worker under the same SQLite writer lock used by Recover before stopping residual descendants.
- A recovered reviewer stays queued for PR polling instead of being respawned. Polling happens before any reviewer restart and the orphan marker persists through polls with no verdict until feedback routes the task or ownership changes.
- Stuck detection: `running > 3600s` (`ZEROFACTORY_TASK_TIMEOUT_SECONDS`) **or**
  `running > 900s && no log activity > 900s` (`DEFAULT_INACTIVITY_TIMEOUT_SECONDS`).
- Retry budget: `DEFAULT_MAX_WORKER_RETRIES = 3` per task, then `permanently_blocked` (human only).
- Deterministic worker exec errors (`E2BIG`, `EINVAL`, `EACCES`, `ENOEXEC`, `ENOENT`), including missing shebang interpreters, consume the same retry budget and park the task as blocked after the limit instead of being retried every dispatch cycle. The wrapper reports the actual OS launch errno separately from a successfully launched worker's exit status, so normal 126/127 exits are not treated as exec failures. Public recovery clears that budget and restores the stage and assignee that failed to spawn; reviewer recovery on the same PR retains cumulative review counters.

---

## 5. Prompt Assembly per Handoff (Session-per-Handoff)

Each handoff spawns a **brand-new** session; durable state lives in git, the PR, and the DB.
Common blocks on every prompt: task header (id/title/priority/description/workspace/branch),
**repository memory digest** (`digest_board_memories_context`, §12),
**cross-service architecture notes & contracts** (`## System Architecture & Inter-Service Contracts` from `board.architecture`),
and **multi-repository context** (target repository alias, base branch, and sibling repository locations).

| Handoff | Profile | Injected blocks | Terminal action expected |
|---|---|---|---|
| Initial implementation | `zf-builder` | goal instructions (implement, test, verify) | `hermes zerofactory move <id> done` |
| Conflict resolution | `zf-builder` | conflicted file list + resolution rules | `move <id> done` |
| Precommit self-heal | `zf-builder` | 🚨 precommit failure output + reproduce/fix loop | `move <id> done` |
| Changes requested | `zf-builder` | 🚨 PR review comments block (pre-digested) | `move <id> done` |
| Thematic review | `zf-reviewer` | pre-digested git context (commits, diffstat, truncated diff) | `block <id> --reason "approved"` or `--reason "changes-requested"` |
| Triage / scan | `zf-orchestrator` | task comments, OpenWiki hints, scanner pre-digest | decomposition via task create / `move` to `todo` |

```mermaid
sequenceDiagram
    participant D as Dispatcher (deterministic)
    participant B as zf-builder (agentic)
    participant R as zf-reviewer (agentic)
    participant H as Human

    D->>B: session 1 — implement task (worktree)
    B-->>D: move done (worker exit 0 -> awaiting_pr)
    D->>D: precommit gate -> commit -> merge -> push -> gh pr create
    D->>D: post_issue_pr_comment (exactly once)
    D->>R: session 2 — review with pre-digested diff
    R-->>D: block --reason changes-requested
    D->>B: session 3 — 🚨 review comments block (fresh session)
    B-->>D: move done -> packaging re-sync
    D->>R: session 4 — re-review (round 2 of 2, cumulative per PR)
    R-->>D: block --reason approved
    D->>H: blocked + assignee=human — awaiting merge
    H->>GitHub: merge PR
    D->>D: gh pr view MERGED -> done (terminal)
```

---

## 6. Deterministic Precommit Gate (`.zerofactory/precommit.sh`)

Runs inside the worktree **before any commit or PR** (`run_deterministic_precommit`,
timeout `ZEROFACTORY_PRECOMMIT_TIMEOUT_SECONDS = 300`).

```mermaid
flowchart LR
    F["phase: format<br/>ruff check --fix + ruff format<br/>pinned 0.16.9, self-bootstrapping"] --> B["phase: build<br/>python3 -m compileall<br/>or tsc/cargo/go build"]
    B --> T["phase: test<br/>pytest with pinned test stack<br/>self-bootstrapping, no unittest fallback"]
    T --> P{"exit 0?"}
    P -->|yes| OK["staged, packaging continues"]
    P -->|no| R["Record gate rejection and charge one retry"]
    R --> TORN{"Worker teardown confirmed?"}
    TORN -->|no| WAIT["Stay in packaging; record pending retry and task activity"]
    WAIT -->|"reaper confirms teardown for the same attempt"| ROUTE{"Retry budget remaining?"}
    TORN -->|yes| ROUTE
    ROUTE -->|"within limit (3)"| FIX["zf-builder session:<br/>failure output + fix loop"]
    FIX --> F
    ROUTE -->|"over limit"| BLOCK["Recovery or human inspection"]
```

- **Self-bootstrapping**: missing `ruff` or the pinned test stack (`pytest==9.0.3`,
  `fastapi==0.133.1`, `httpx==0.28.1`, `pydantic==2.13.4`, `PyYAML==6.0.3`) is auto-installed
  (`uv pip install --python python3` / `pip install --user`). If installation is impossible the
  gate exits non-zero with an actionable hint — it **never** degrades to `unittest discover`
  (the suite is pytest-based; fallback produced bogus collection errors).
- Setup for a repository: dashboard per-repo cards/banners or `hermes zerofactory setup-repo --board <slug> [--repo <alias>]` files a P0 task
  (§13) that generates the repository's `.zerofactory/precommit.sh` script.
- Failure handling: A precommit or anti-slop rejection charges `precommit_retries` once
  and records `last_precommit_error`. If worker teardown cannot be confirmed, the task
  stays in packaging and records `pending_precommit_failure` with a task activity entry.
  Only after the reaper confirms teardown for the same attempt does it route the saved
  failure through the usual retry or exhaustion policy, without rerunning the gate or
  charging the same rejection again. The builder gets the saved diagnostic only when
  the retry actually routes.
- While the receipt is pending, Recover, Move, Stop, task deletion, deletion of the
  containing board, and task edits to ownership, metadata, or target repositories
  return HTTP 409. The receipt itself is dispatcher-managed; clients cannot set it.
  The dashboard says the worker stop or transition is unconfirmed and points to the
  task activity. When `hermes zerofactory check-stuck --reap` encounters the receipt,
  it reports **Deterministic gate retry awaiting worker teardown** instead of reaping
  the task as stuck; it does not bypass the teardown check.
- **Deterministic Anti-Slop Gate** (`dispatcher/slop_gate.py`, `run_deterministic_slop_gate`):
  runs immediately after `.zerofactory/precommit.sh` in `packaging` (0 LLM tokens, skippable via
  `ZEROFACTORY_SKIP_SLOP_GATE=1`). Scans added `+` lines (including untracked files) and bounces
  hard violations back to `zf-builder` via `_handle_precommit_failure`: debugger leftovers
  (`breakpoint()`, `pdb.set_trace()`, `debugger;`), placeholder `TODO`/`FIXME`/`XXX`/`HACK`
  comments in production code, skipped/disabled tests (`@pytest.mark.skip`, `.skip(`), assertion-free
  newly added test functions (`assertion_free_test`), untested production code additions exceeding
  `+20` net lines with `0` test lines added (`untested_production_diff`, skippable via
  `skip_untested_check` metadata or `ZEROFACTORY_SKIP_UNTESTED_CHECK=1`), spec `Do Not Touch` file
  boundary violations (`do_not_touch_violation`, checked across all changed paths including
  excluded globs), and a net-LOC diff budget cap resolved by `resolve_max_diff_lines`:
  an explicitly set `ZEROFACTORY_MAX_DIFF_LINES` environment variable wins, otherwise the
  `max_diff_lines` global setting, otherwise the default of 800 (a resolved cap `<= 0`
  disables the budget).
- **Diff Hygiene Scorecard** (`build_diff_hygiene_scorecard`): injected into `zf-reviewer`'s
  pre-digested git context (`digest_reviewer_git_context`, default inline preview `400` lines /
  `24,000` chars), reporting scope (`+LOC/-LOC`, files), test line delta (flagging net test
  deletion and mock-overload warnings via `mock_heavy_test`), modified dependency manifests,
  lint/type suppressors, silent `except: pass` blocks, the effective diff budget cap and its
  source (environment / settings / default), and whether the inline diff preview was
  truncated.
- **Upstream Spec & Scanner Anti-Slop**: `zf-orchestrator` EGM specs and `zf-goldfish` audits
  require explicit **Existing Code to Reuse** and **Do Not Touch / Non-Goals** sections; idle
  improvement scanner runs (`dispatcher/scanner.py`) only file evidence-backed tasks (dead code,
  bugs, duplicate logic, net-LOC simplifications) queued in `todo` assigned to `zf-builder`.
- **Human Rejection Memory Loop** (`record_rejection_memory`): human spec rejections
  (`POST /tasks/{id}/reject`) and human GitHub `CHANGES_REQUESTED` review comments automatically
  persist a deduplicated `rejected_path` memory into `board_memories` + Mem0 so future runs on
  the board avoid repeating rejected approaches.

### Human-requested EGM revisions

At an open `spec_approval` gate, an operator can approve (including EGM splits) or request another revision. `POST /tasks/{id}/reject` trims and records the feedback in a task comment, increments `revision_count`, and queues Elephant drafting. Elephant sees the prior draft; both Elephant and Goldfish see the full accepted feedback before a limited excerpt of recent discussion. This does not shorten the discussion shown to the operator.

Elephant must save a nonblank spec, even if unchanged, before Goldfish can audit it. If Elephant needs clarification, it must post a fresh question before handing the task back; the operator’s reply resumes the revision with its prior draft and feedback. Missing worker output uses the existing retry budget. Goldfish opens the next human gate, but its recommendation never starts another revision on its own. Stop parks a pending spec; an operator can Recover to resume drafting or auditing without releasing implementation. Worker retries, autonomous recovery limits, and PR review caps are independent of the uncapped human count.

Each audit opens a new `spec_approval_gate_id`. Approve and reject accept an optional `expected_spec_approval_gate_id`: omit it to act on the gate open at write time, or send the displayed ID (`null` only for a legacy gate with no ID). Stale decisions fail with HTTP 409. Repository targets and spec text cannot change under an audit or open gate; park and redraft to change the scope. An EGM split requires explicit linked targets from the audited task, not the board's current repository list.

---

## 7. Git & PR Pipeline (all deterministic)

```mermaid
flowchart TD
    W["setup_worktree<br/>~/.zerofactory/workspaces/board/worktrees/TASK_ID<br/>branch task/TASK_ID"] --> WORK["agentic edits + tests in worktree"]
    WORK --> PRE["precommit gate (§6)"]
    STAGE["auto-format results staged<br/>conventional commit authored"]
    STAGE --> MERGE["pull_and_merge_main<br/>target branch of the repository"]
    MERGE -->|conflicts| CF{"conflict_retries under limit?"}
    CF -->|yes| CFB["conflict_retries++ in metadata<br/>zf-builder conflict session<br/>-> back to precommit"]
    CFB --> PRE
    CF -->|no| CFE["blocked — conflict escalation"]
    MERGE -->|clean| PUSH["git push -u origin task/TASK_ID"]
    PUSH --> PRC["gh pr create --base TARGET<br/>body: Fixes issue N / Resolves: JIRA"]
    PRC --> RR["todo + zf-reviewer<br/>packaged_by in metadata"]
    PRC --> IRE["post_issue_pr_comment (§10)"]
```

- Worktree removal happens after push/PR (packaging) and on `MERGED`/`CLOSED`/terminal-done.
- Remote branch cleanup: `_delete_remote_branch` on merge/close/manual-done archive.
- Conflict markers left in the worktree are detected (`check_files_for_conflict_markers`) and
  routed back to a builder conflict session instead of being committed.

---

## 8. Thematic Review Loop (agentic review, deterministic routing)

The **reviewer never merges** and never uses `--approve`/`--request-changes` (GitHub blocks
self-approval); it posts `[AI:zf-reviewer]`-prefixed review comments and signals its verdict
with a canonical code (`hermes zerofactory block <id> --reason <code>`). The **dispatcher**
routes on deterministic signals — GitHub `reviewDecision` (human reviewers), the
task's `blocked_reason_type` code, and actionable PR critique comments (`is_actionable_review_comment`).
Non-actionable or automated notes (approvals, builder verification notes, resolution summaries, dedup notes)
are recorded as content without triggering a reroute; substantive critique immediately unparks and routes to builder:

| Signal detected in step 3 | Route |
|---|---|
| `blocked_reason_type == changes-requested`, `reviewDecision == CHANGES_REQUESTED` (not on an approval park), or actionable PR review comment(s) | `todo` + builder + 🚨 review-comment block (round counter++; unparks approved tasks) |
| `blocked_reason_type == approved` or `reviewDecision == APPROVED` (no actionable comments) | `blocked` + `human` (awaiting merge; idempotent parking; a standing `CHANGES_REQUESTED` never auto-merges) |
| `review_round >= 2` (cumulative per PR across rework commits) | escalate `blocked` + `human` + `review_cap_reached` (a quiet plain cap park holds, conflict or standing approval notwithstanding) |
| Non-actionable comments only (approval notes, builder notes, automated bot messages) | record comments only; no reroute |
| Arbitration protocol comments (the dispatcher's request, an arbiter's verdict line) | never feedback: ordinary routing neither records nor re-queues on them |

The dispatcher reconciles GitHub's REST numeric IDs and GraphQL node IDs for
review summaries and conversation comments. Ordinary and arbitration polling
retain confirmed numeric-to-node pairs even when no new mirror is written. An
unmatched GraphQL-only record waits only while a processed numeric ID of the
same type still has no confirmed node alias. Distinct records with identical
text are not deduplicated. A later REST page failure does not discard earlier
pages used for mirroring or identity reconciliation. Arbitration verdicts
still require a complete conversation read; an unreadable page or exhausted
page budget cannot authorize a verdict.

Review rounds are **themed** (round 1: correctness/tests/security/Ponytail gatekeeping;
round 2: verification & polish) and hard-capped — the dispatcher is the enforcement point,
so an agent that ignores the cap still gets escalated to a human.

---

## 9. Terminal `done` Semantics

```mermaid
stateDiagram-v2
    state "running + awaiting_pr" as AW
    state "done (terminal)" as TERM

    running --> AW: reaper, worker exit 0
    AW --> todo: step 3 packaging<br/>PR opened -> reviewer
    running --> TERM: human move to done
    blocked --> TERM: human move to done
    AW --> TERM: human move to done<br/>clears awaiting_pr, sets close_pr

    TERM --> TERM: step 3 guard: cleanup only<br/>stop worker, rm worktree,<br/>gh pr close + rm branch if close_pr
```

- **Agent** `move done` (actor `zf-*`): only the current dispatcher-tracked execution may report completion; stale/untracked reports are rejected. A valid builder completion → the task stays **`running`** with `awaiting_pr` → packaging pipeline → `todo` + reviewer. `done` appears only after merge/close/human close.
- **Workerless recovery**: `running` tasks with no process, live PID, ongoing session, or pending gate rejection recover to `todo` after the spawn grace even if `awaiting_pr` is set. A recovered reviewer remains eligible for PR verdict polling before any reviewer worker can be started.
- **Human** `move done` (actor `user`): **terminal** — without a linked PR,
  requires `--no-pr` in the CLI, `no_pr: true` in the API, or confirmation in the dashboard (including drag-and-drop). It aborts sessions,
  stops the worker, and if a PR is open sets `close_pr` so the next cycle
  archives the PR (close + branch delete, activity `manual_done`). Never re-dispatched.
- **Reviving** (`move todo/running/...`): clears `awaiting_pr` / `close_pr` / `no_pr_decision` and resets
  worker failure bookkeeping; the task dispatches normally again.
- **Delete** remains reserved for invalid/duplicate tickets (erases history).

---

## 10. Issue Ingestion & Feedback (GitHub / Jira)

### Inbound (issue → triage task)

```mermaid
flowchart LR
    ISS["GitHub issue / Jira key"] --> LABEL{"AI-request label?<br/>zerofactory / ai-investigate / ai-triage"}
    LABEL -->|no| SKIP["ignored (or force=true)"]
    LABEL -->|yes| DEDUP["dedup: task_id, title,<br/>file fingerprint"]
    DEDUP --> NEW["import_external_issue:<br/>status=triage, assignee=zf-orchestrator,<br/>metadata.external_issue"]
    NEW --> TRI["orchestrator triage (agentic)<br/>grill-with-docs if needed -> todo"]
```

Entry points: dashboard **Sync GitHub Issues**, `import-gh-issue` endpoint/CLI,
and the queue watchdog's rate-limited auto-sync (15-min per-repo cooldown).
Batch sync without a label scans the supported request labels
`zerofactory`, `ai-investigate`, and `ai-triage`, deduplicating issues returned
by more than one label; an explicit `--label` (CLI) or `label` query parameter
(dashboard) limits the sync to that label.

### Outbound (PR → source issue reply, "Option B")

When packaging successfully opens a PR for a task with `metadata.external_issue`:

1. Gate: `source == 'github'` + issue id + `has_ai_request` (baked in at import time) + `pr_url`.
2. Dedup: HTML marker `<!-- zf-task:<task_id> -->` — checked against existing issue comments
   via `gh issue view --json comments`; `metadata.issue_pr_comment_posted` as secondary guard.
3. Post exactly **one** comment:
   `🔀 **PR opened** — task <id> is now under review` + PR URL + `Fixes #<id>` + marker
   (`gh issue comment`). Jira is not supported for the reply.
4. Failures are logged warnings — the pipeline never blocks on the reply.

---

## 11. Scheduled Automation (cron, no-agent mode, wake gates)

```mermaid
flowchart TD
    subgraph GATES["Dispatcher and no-agent gates"]
        D["Dispatcher idle-scan gate<br/>scheduler.py"]
        W["zf_openwiki_gate.py"]
    end
    D -->|"capacity, board limit, active scan,<br/>or cooldown prevents spawn"| SUP1["no scanner agent spawned<br/>(0 tokens)"]
    D -->|"eligible board"| SCAN["spawn zf-orchestrator<br/>in selected repository"]
    SCAN --> ORCH["audit repository;<br/>may file at most 1 Todo task"]
    W -->|"docs current / task queued"| SUP2["emit {'wakeAgent': false}"]
    W -->|"stale docs"| WAKE2["creates 1 OpenWiki update task"]
```

| Job | Cadence | Mode | Suppression conditions | Action when awake |
|---|---|---|---|---|
| `zero-factory-task-queue-check` | 120m | **no-agent** (0 tokens) | healthy queue → `wakeAgent: false` | auto-sync GitHub issues, reap stuck workers, run dispatch cycle, emit stats/alert |
| Idle improvement scanner (per board) | dispatcher cycle / on idle | agent (`zf-orchestrator`) | scanning disabled, global capacity exhausted, board at running/todo limit, scanner already active, or cooldown active | dispatcher spawns the agent in the selected repository; it audits the codebase and may file a `Todo` task |
| `zero-factory-openwiki-update-{slug}` | daily | **no-agent** (0 tokens) | docs fresh across all repos / task already queued | exactly **1 job per board** runs `scripts/zf_openwiki_gate.py` to synchronize the OpenWiki workspace, evaluate repositories, and file targeted refresh tasks |

Manual queue-check triggers — dashboard **Run Now** (`POST /cron/{job_id}/run`) and the CLI
(`hermes zerofactory cron run zero-factory-task-queue-check`) — run one dispatch cycle only when
no other process owns the dispatch loop; when a loop is already cycling elsewhere they return a
successful skip (`{"ok": true, "skipped": true, "reason": "dispatcher_owned_elsewhere"}`, CLI
prints `Dispatch skipped: dispatcher_owned_elsewhere`) instead of spawning workers as children of
the web server or caller. With no other owner, both run exactly one cycle as the schedule does.
The deliberate manual trigger `POST /dispatch/run` is separate and unchanged.

Global LLM capacity (`max_concurrent_llm_workers`) counts scanners and cron LLM jobs together
with agent-running stages, excluding deterministic packaging (`running` + `awaiting_pr`). Packaging
still counts toward task WIP and per-board running limits; busy boards suppress scans automatically.
Sibling repositories on a multi-repo board are registered as members of an OpenWiki workspace (`id={board_slug}`), enabling cross-service contract querying via `openwiki_search`.

---

## 12. Repository Memory (`board_memories`)

```mermaid
flowchart LR
    SRC["review comments / blocked reasons /<br/>task comments"] --> EXT["extract_and_record_memory<br/>prefixes: GOTCHA: CONVENTION: RULE:<br/>DECISION: ARCH: REJECTED_PATH:<br/>LESSON: LEARNING: TIP:"]
    EXT --> DEDUP["dedup + tags<br/>auto-recorded, from-actor"]
    DEDUP --> DB[("board_memories<br/>cascades with board deletion")]
    DB --> DIG["digest_board_memories_context"]
    DIG --> PROMPT["injected into every worker prompt"]
    PROMPT --> SRC
```

- Categories: `convention`, `gotcha`, `decision`, `rejected_path`, `general`.
- Noise protection: only prefixed lines are extracted; routine approvals are ignored.
- Controls: global setting + per-board `auto_record_memory` toggle (Settings modal / board edit /
  ⚡ button in Agents → Repository Memory).
- CLI: `hermes zerofactory memory list|add|delete`.

---

## 13. Setup Bootstrapping (P0 tasks)

Every repository linked to a board can be bootstrapped with dedicated P0 tasks (deduplicated; dashboard per-repo cards or CLI):

| Flow | Command / button | Task delivers | Dedup key |
|---|---|---|---|
| Precommit gate | `hermes zerofactory setup-repo --board <slug> [--repo <alias>]` | `.zerofactory/precommit.sh` (detects tooling; self-bootstrapping pinned tools; format→build→test; `install-hook`) | `setup:precommit[:<alias>]` |
| OpenWiki docs | `hermes zerofactory setup-openwiki --board <slug> [--repo <alias>]` | `openwiki/` via OpenWiki MCP lifecycle, linked from `AGENTS.md` | `setup:openwiki[:<alias>]` |
| GitHub issue templates | `setup-gh-issues` endpoint / modal | issue templates + labels via worktree → builder → precommit → PR | `setup:gh-issues[:<alias>]` |

The precommit setup prompt itself encodes the gate's invariants: pytest-only test runs
(**never** `unittest discover` for pytest suites) and mandatory runtime self-bootstrapping of
the pinned test stack — the dispatcher's bare `python3` may lack project dependencies.

---

## 14. Agentic Roles (summary)

`hermes zerofactory sync-profiles` refreshes profile prompts and bundled skill
copies; profile setup also synchronizes skills while initializing missing
profiles. Fallback copies update only changed files and remove only tracked files
deleted upstream while preserving user-added files. Setup status reports stale
copies and broken skill links; existing live skill symlinks, including noncanonical
links, are preserved as configured.

| Profile | Does | Never does | Config highlights |
|---|---|---|---|
| `zf-orchestrator` | triage, decomposition, grill-with-docs interviews, improvement scans | write/review code, mark tasks done | temp 0.0, 120 turns |
| `zf-builder` | implementation, tests, conflict resolution, precommit fixes | git push/PR, review | temp 0.1, 150 turns, OpenWiki MCP |
| `zf-reviewer` | themed PR review (≤2 rounds/PR), Ponytail gatekeeping, memory tips | merge, `--approve`, open PRs | temp 0.0, 150 turns |

All three share the **Ponytail Ladder of Laziness** (7 rungs: YAGNI → reuse → stdlib → native
runtime → installed deps → simple functions → minimum viable diff) via bundled skills.

The Agents dashboard's `/agents` telemetry returns every running task assigned to each specialist
in `current_tasks`, ordered by latest update time and then task ID. The legacy `current_task` field
continues to expose the first task for backwards compatibility; each task is linked from its agent
card.

---

## 15. Environment Knobs & Storage (`ZEROFACTORY_*`)

| Variable | Default | Effect |
|---|---|---|
| `ZEROFACTORY_DB` | `~/.hermes/zerofactory.db` | kanban SQLite path |
| `ZEROFACTORY_LOCK_PATH` | under state dir | cross-process dispatch lock |
| `ZEROFACTORY_SKIP_GIT` | unset | disables all git/PR handling (tests) |
| `ZEROFACTORY_SKIP_WORKER_SPAWN` | unset | claim tasks but don't spawn LLM workers |
| `ZEROFACTORY_SKIP_DISPATCHER` / `ZEROFACTORY_DISABLE_DISPATCHER` | unset | don't auto-start/trigger dispatch |
| `ZEROFACTORY_SKIP_PRECOMMIT` | unset | gate returns pass without running |
| `ZEROFACTORY_PRECOMMIT_TIMEOUT_SECONDS` | `300` | gate hard timeout |
| `ZEROFACTORY_MAX_PRECOMMIT_RETRIES` | `3` | self-heal retries before blocking |
| `ZEROFACTORY_MAX_REVIEW_ROUNDS` | `2` | cumulative per-PR review rounds before escalation |
| `ZEROFACTORY_REVIEW_CAP_ARBITRATION` | `0` | at the review cap, ask an arbiter profile instead of parking for a human (`1` opts in and needs a `zf-gatekeeper` profile; `0`: plain human park) |
| `ZEROFACTORY_REVIEW_CAP_ARBITER` | `zf-gatekeeper` | arbiter profile (role tag on the verdict comment) |
| `ZEROFACTORY_REVIEW_CAP_ARBITER_GITHUB_LOGINS` | `gh` login + repo owner | comma-separated GitHub accounts whose verdict comment counts |
| `ZEROFACTORY_REVIEW_CAP_MAX_ARBITRATIONS` | `2` | arbitrations per task before falling back to the human |
| `ZEROFACTORY_REVIEW_CAP_ARBITRATION_TIMEOUT_HOURS` | `24` | unanswered request expires into the human park |
| `ZEROFACTORY_MAX_CONFLICT_RETRIES` | `3` | merge-conflict resolution attempts |
| `ZEROFACTORY_TASK_TIMEOUT_SECONDS` | `3600` | max worker runtime |
| (inactivity) | `900` | max silence before stuck |
| `ZEROFACTORY_MAX_WORKER_RETRIES` | `3` | crash/timeout attempts before `permanently_blocked` |
| `ZEROFACTORY_SKIP_CRON_SYNC` | unset | skip cron job sync on board changes |
| `ZEROFACTORY_SKIP_PRECOMMIT_SETUP` | unset | skip auto precommit-setup task on board create |
| `ZEROFACTORY_SKIP_GH_API` | unset | skip GitHub API calls |

- **Storage & Migrations**: Backed by embedded SQLite (`kanban.db` / `zerofactory.db`) in WAL mode. Schema is initialized via single consolidated migration `migrations/0001_initial_schema.sql`.
- **Board Settings (`boards`)**: `slug`, `description`, `architecture`, `max_concurrent_running`, `auto_record_memory`, `jira_url`.
- **Repository Settings (`board_repositories`)**: `repo_alias`, `git_url`, `target_branch`, `additional_reviewer_usernames`.
- **Global Settings (dashboard)**: `max_active_tasks`, `max_concurrent_llm_workers`, Langfuse tracing, auto-record toggle.

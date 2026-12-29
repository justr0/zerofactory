# Native intake: operator runbook

The operator on intake duty owns readiness checks, incident follow-up, and the
handoff at shift change. Run the checks below as the intake account on the
trusted scheduler host. The read-only readiness checks do not change the
board, start units, acknowledge alerts, or authorize publication or merge.
The scheduled consumer takes at most one eligible explicit request per pass;
it does not sweep existing holds. That consumer is separate from board
nominations and never consumes their inbox. The optional manual consumer,
one-shot scheduled runner, and approved-envelope launcher use a separate
approved-offer inbox. The optional recorder hands one explicitly approved
envelope to the installed launcher through the recorded approval event
hook. None authorizes resuming production intake or enabling a timer.

## Capture a board nomination

**Queue for native intake** is an opt-in board action, disabled by default.
Configure the following environment variables on the dashboard server:

| Variable | Value |
| --- | --- |
| `ZEROFACTORY_NATIVE_NOMINATIONS` | Absolute path to a dedicated private inbox directory (mode `0700`), separate from any scheduled queue or runner state. Use a writable (not read-only) mount on a Linux filesystem that supports `O_TMPFILE`, with `/proc` available to the board process. |
| `ZEROFACTORY_NATIVE_NOMINATION_PROFILES` | Absolute path to the private profiles JSON file (mode `0600`), containing only the reviewed named profile. |
| `ZEROFACTORY_NATIVE_NOMINATION_PROFILE` | The exact reviewed profile name. |
| `ZEROFACTORY_NATIVE_NOMINATION_DIGEST` | The exact reviewed profile digest (64 lowercase hexadecimal characters). |

The inbox and profiles file must be owned by the dashboard service account;
use paths without symlinks. Use the [reviewed recipe format](../README.md#native-tasks-on-the-zero-factory-board),
including the full pinned base. Leave the inbox variable unset to keep the
action disabled.

The board offers nomination on a Todo only when the authenticated,
read-only GET finds that the dashboard can use the configured private inbox
path and load the single reviewed profile matching the configured name and
digest. This is configuration readiness at the time of the check, not task
eligibility or approval. POST repeats configuration validation and checks
task eligibility before saving.

On an eligible, pristine, unlinked Todo, the action writes a private
`<task_id>.json` file (mode `0600`) in the inbox. The durable record is an
immutable nomination, not a queue request. It contains `task_id`, `profile`,
`profile_digest`, `base_sha`, and `task_creation` (the card's original
`created_at` timestamp and `event_id` for its create activity). Preserve the
original file; a different binding cannot replace it. A queued nomination
does not change the card or its activity. The action does not call
`submit-todo`, change holds or approval gates, enroll a task, start a worker,
or publish or merge. No timer or consumer processes the inbox.

For an operator or shadow handoff, record the exact task, creation event,
reviewed profile, digest and base from the preserved file. Check the current
target head against the base pin and verify the offline seed separately;
capture does neither. For advisory checks, create the four-field selector
snapshot below. To execute instead, obtain separate approval for that exact
original nomination, recipe, base, and private state, then follow the
[manual intake inbox procedure](#run-one-approved-inbox-handoff),
the [one-shot scheduled runner](#run-one-approved-inbox-offer-automatically),
the [approved-envelope launcher](#launch-intake-for-one-approved-envelope)
(including the [explicit approval recorder](#record-and-hand-off-one-approved-envelope)),
the [raw named-file handoff](#run-the-raw-named-file-handoff), or the
[direct runner procedure](#run-one-restart-safe-handoff). A nomination
or a passing advisory report is not execution, publication, or merge approval.

### Retire the temporary Hermes dashboard overlay

The workstation pilot uses `60-zerofactory-board-nominations.conf` under
`~/.config/systemd/user/hermes-dashboard.service.d/`. It mounts pinned copies
of both `dashboard/` and `dispatcher/` into the dashboard service only. The
standalone dispatcher and gateway are unaffected, but any dispatch cycle
started inside the dashboard uses the pinned dispatcher code.

Before restarting the dashboard as part of a new ZeroFactory release, remove
the drop-in if the new release supersedes it, or update both mount sources to
the tested successor overlay. Run `systemctl --user daemon-reload` before the
quiescent dashboard restart, then verify the authenticated live routes and
assets against the intended release. Fast-forwarding the installed plugin
alone does not replace the mounted code. Do not remove the overlay directory
until no drop-in references it: a missing bind source prevents startup.
Retire or replace the overlay before lifting the legacy checkout fence.

## Preview nominated Todos without submitting

Keep the explicit nominations in an operator-owned private JSON file (mode
`0600`). Each entry names one task and the exact reviewed profile and base:

```json
[
  {
    "task_id": "zf-jz-example",
    "profile": "reviewed-docs",
    "profile_digest": "<full 64-character profile digest>",
    "base_sha": "<full 40-character reviewed commit>"
  }
]
```

The selector requires an array with exactly those four fields per entry; it
does not accept the original five-field board nomination. To make an advisory
snapshot of a board nomination, set `nomination` to the original absolute
`<task_id>.json` path and `nominations` to a **new** absolute output path in a
private operator directory:

```bash
(umask 077; set -C; jq -s 'map({task_id, profile, profile_digest, base_sha})' \
  "$nomination" > "$nominations")
```

Use the snapshot only for advisory checks: it does not carry the creation
event needed for the runner. Pass absolute paths, including the intake
request queue (not the board inbox) and the pinned offline seed:

```bash
python3 -m dispatcher.native_intake_selector --db "$db" --queue "$queue" \
  --profiles "$profiles" --seed "$seed" --nominations "$nominations"
```

The JSON report lists nominations in input order, with `eligible` or `rejected`
and a reason for rejections. Unlisted cards are not candidates. Duplicate
nominations, already queued work, holds, linked cards, stale or unknown target
heads, and unverified seeds cannot be selected. `eligible` is advisory: the
selector never changes task rows or queue entries, reserves work, executes a
recipe, or authorizes publication or merge.

### Compare an advisory shadow pilot across a cycle

1. Before the next independently authorized dispatcher cycle, save the
   selector report for the fixed snapshot. If you are previewing an existing
   approval event instead, save the [approval shadow report](#preview-one-approval-event-without-submitting).
   Record the time, exact inputs, and any refusals.
2. Take a read-only baseline of the nominated cards and their activity,
   saved queue requests and attempts, native jobs and retirements, and the
   effective holds, approval gates, and timer state. Keep the original
   nomination and any existing approval event unchanged.
3. After the observed cycle, repeat the same report and observations with
   the same inputs. Compare each candidate's outcome and reason. Account for
   differences against the cycle journal and independently authorized work.
   A report can change when the board, target head, or seed changes.
   Investigate unexplained changes to cards, requests, attempts, jobs, or controls.

Do not start a cycle or enable a timer for this check. If no authorized
cycle occurs, record that you have a baseline only. Neither `eligible` nor
`would-submit` reserves work or authorizes execution, publication, or merge.

## Run one approved inbox handoff

On the trusted operator host, review one original board nomination and
record its task ID, creation timestamp and event ID, profile and profile
digest, and reviewed base. When issuing separate approval, compute the
SHA-256 of the **original file bytes** (for example, `sha256sum -- "$nomination"`)
and record the 64 lowercase hexadecimal characters with the approval
for that exact file, recipe, base, and state root. The SHA-256 is a byte
pin, not proof that approval was given. Use the digest already recorded
in the approval. Do not use the profile digest, hash the advisory
snapshot or report, reformat or copy a replacement over the original, or
recalculate a digest at execution time to make a changed file pass.

Use an existing operator-owned single-slot directory (mode `0700`), separate
from the board nomination inbox, the scheduled canary inbox/queue, and the
handoff state root. Do not nest the manual inbox and state root inside one
another. Stage only `approval.json`, an operator-owned regular file with
one hard link and mode `0600`. It must be a JSON object with exactly these
six string fields:

| Field | Approved value |
| --- | --- |
| `db` | The existing board database. |
| `profiles` | The private profiles JSON (mode `0600`) containing the reviewed profile. |
| `seed` | The pinned offline seed. |
| `nomination` | The existing original board nomination (mode `0600`), not an advisory snapshot. |
| `state_root` | The existing operator-owned private state root (mode `0700`); keep it across invocations. |
| `approval_sha256` | The 64 lowercase hexadecimal characters recorded at approval for the exact original nomination bytes. |

Use absolute canonical paths (no symlinks or path aliases) for the inbox
and all five path fields. Every named input must be outside the manual
inbox. Keep notes and staging files elsewhere: the only other allowed
entry is `active.json`, owned by the consumer's operator account (regular,
one hard link, mode `0600`).

Invoke the consumer manually, once:

```bash
python3 -m dispatcher.native_intake_manual_consumer --inbox "$inbox"
```

If both files are absent, it returns `{"status":"idle"}`. Otherwise it
takes at most one offer and returns the named handoff's result. A
nonblocking advisory lock on the directory prevents overlapping consumer
invocations. Before advancing the handoff, the consumer durably pins the
exact `approval.json` bytes in `active.json`. The lock is held only during
the invocation; the active pin survives exit or interruption. Do not edit
the inbox while the consumer is running. If an active pin exists and the
offer is missing or differs, the consumer refuses to advance.

Keep the original offer, nomination, and state unchanged. Repeat only
the same invocation to observe `enrolled`, `starting`, or `running`, or
to resume the exact handoff after an interruption. There is no loop or
timer. The active pin remains on stale, ambiguous, or failed results.
Preserve it along with the original approval, card, runner state, and
other evidence. Never delete the pin, move the card back to Todo, or use
a new inbox, state root, or digest to bypass an unresolved attempt.

Distinguish where an offline clone timed out. The read-only seed preflight
uses a scratch checkout and creates no native attempt; keep the original
offer and its active pin for an exact retry. A timeout reported with
`reservation retained` occurred after reservation. Preserve the exact
approval, active pin, reservation, and any partial checkout for operator
diagnosis. The timeout stops the clone and its Git helpers; it does not
clear the reservation or remove the partial checkout. Retrying with the
exact inputs refuses an unconfirmed reserved attempt rather than recloning.

Completion requires the handoff to verify `status: packaged` and
`drained: true`. Only then does the consumer remove its active pin; it
never deletes the operator's `approval.json`. After successful completion
and release of that pin, the operator may remove the offer or replace it
with a separately approved one. Leaving the original offer in place and
invoking the consumer again reports the same packaged attempt without
starting new work. This procedure does not release existing holds, change
approval gates, enable timers, publish, or merge.

## Run one approved inbox offer automatically

On the trusted operator host, stage exactly one separately approved
`approval.json` using the [same inbox and offer rules as for manual
intake](#run-one-approved-inbox-handoff). For an automatic invocation, use:

```bash
python3 -m dispatcher.native_intake_scheduled_runner --inbox "$inbox" \
  --receipts "$receipts"
```

Both paths must be absolute and canonical and name existing operator-owned
directories (mode `0700`). Keep the receipt directory separate from the
inbox, state root, seed, and all named inputs: do not place it inside
them, above them, or use bind mounts or other aliases to overlap them.
The runner makes one pass under the same lock as the manual command. It
reads only the staged offer, never scans nominations or queues, and cannot
create an approval. Use the scheduled runner for every pass, including
recovery. Do not run the manual command on a scheduled inbox: it does
not manage completion receipts and can remove the active pin after
verifying a package without writing a receipt.

| Result | Operator action |
| --- | --- |
| `idle` | No offer to advance. |
| `busy` | Another invocation holds the inbox lock. Nothing advanced on this pass; leave the offer alone. |
| `enrolled`, `starting`, or `running` | Work is in progress. Repeat only the same invocation with the same offer, paths, and state. |
| `packaged` with `drained: true` | The local package was verified and its completion receipt was made durable before the active pin was removed. |
| `already-recorded` with `task_id` | The receipt is valid for the unchanged offer. If a matching pin survived an interruption, the runner re-verified the same drained package and removed the pin. It does not report a new package. |
| Nonzero exit with a stderr diagnostic | Treat as an alert for operator review, not permission to process a different offer. |

The runner writes and syncs a private, append-only receipt keyed by the
SHA-256 of the exact `approval.json` bytes before removing the active pin
or reporting the package. Use the persisted receipt as the completion
record: stdout may be lost after the receipt is written. Leave the
receipt in place after retiring the offer.

After interruption, repeat the exact scheduled runner invocation:

- If interrupted before the receipt became durable, the pin remains. When
  no receipt is present, the next pass re-verifies the same attempt and
  records the receipt once the package is verified and drained.
- If the receipt and matching pin both remain, the runner must re-verify
  the same drained task, pinned base, and packaged commit before removing
  the pin and returning `already-recorded`. It does not report the package
  again or publish anything. If it cannot match or verify the receipt and
  package, it refuses and preserves the pin.
- If the pin is gone, the runner checks the receipt against the unchanged
  offer's approved task, pinned base, and original nomination digest and
  returns `already-recorded` without running the handoff.

A changed or missing offer while pinned, or an unreadable, non-private, or
mismatched receipt, is a refusal. Preserve the staged offer, original
nomination, receipt, state, and any active pin for review. Do not edit or
delete a receipt, clear the pin, move the card back to Todo, or switch
inboxes, receipt directories, state roots, or digests to get past a
refusal. Replace the staged offer only after durable completion, with the
active pin gone and separate approval for the next offer.

This command does not install or activate a schedule or resume the
scheduled canary lane. Leave existing holds, the legacy checkout fence,
and all approval gates unchanged. The completion receipt records only a
local package; it neither publishes nor merges, and authorizes neither.

## Launch intake for one approved envelope

On the trusted operator host, start with one separately approved envelope
using the [six-field offer format](#run-one-approved-inbox-handoff). Store it
outside the inbox and receipt directories as an operator-owned regular file
(mode `0600`, one hard link). The inbox and receipt directory must already
exist, be operator-owned (mode `0700`), and be disjoint from each other
while residing on the same filesystem mount. Separate bind mounts are not
supported, even when they refer to the same filesystem. Use absolute
canonical paths, without symlinks or aliases. Follow the scheduled runner's
separation rules: keep the receipts disjoint from the state root, seed, and
all named inputs, and keep the single-slot inbox
separate from board nominations, the scheduled canary inbox/queue, and
runner state. Do not stage the envelope by hand.

At approval, record **two distinct SHA-256 pins** (64 lowercase hexadecimal
characters each):

- The JSON field `approval_sha256` pins the exact original nomination
  bytes and is set when approving that nomination, its task creation event,
  reviewed profile and base, and state root.
- The CLI argument `--approval-sha256` is the separately recorded digest of
  the complete, final envelope file bytes, including the inner digest and
  any whitespace. For example, use `sha256sum -- "$approval"` when recording
  approval for the finalized envelope. A digest pins bytes; it does not
  grant approval. Use the recorded values, not fresh digests of changed
  files, profile digests, or advisory snapshots.

```bash
python3 -m dispatcher.native_intake_approval_launcher --approval "$approval" \
  --approval-sha256 "$approved_envelope_sha256" --inbox "$inbox" \
  --receipts "$receipts"
```

The launcher checks the input and directories before staging only those
exact bytes as `approval.json`. It can resume with an identical staged
offer; it never replaces a different offer or advances past an orphaned
or mismatched `active.json`. It holds the same nonblocking inbox lock as
the manual consumer and scheduled runner for the whole invocation and
uses the scheduled runner's receipt and recovery checks. An overlap
returns `busy` without acting. Do not edit the inbox or mix manual
consumption with this procedure.

The launcher follows only `enrolled`, `starting`, and `running` for that
offer. The default observation period is 120 seconds; pass
`--wait-seconds N` to choose an integer from 1 to 300. This bounds follow-up
observation. The launcher checks the deadline before advancing work or
completing the handoff. If the deadline has passed at the completion check,
it does not release the active pin or retire the staged offer. It does not
interrupt an in-flight operation, wait on a held intake queue lock, stop a
worker, or pick up another offer. Timeout, queue contention, mismatched
evidence, or another refusal exits nonzero with a diagnostic. Preserve the
original envelope, staged offer, nomination, state, receipts, and any active
pin.
Retry only the exact same command and inputs after timeout or interruption;
do not clear or bypass an unresolved attempt.

| JSON status | Meaning |
| --- | --- |
| `busy` | The inbox lock is held. This invocation did not advance anything. |
| `packaged` | The same local package was verified with `drained: true` and its completion receipt made durable. |
| `already-recorded` | A valid receipt already records completion for this exact offer. No new work or second receipt. |

Only verified drained `packaged` or valid `already-recorded` permits
automatic retirement. Once the active pin is gone, the launcher verifies
and atomically moves only the exact staged `approval.json` under the inbox
lock to the private `<approval-sha256>.approval` archive in the receipt
directory without replacing an existing file. It keeps both the original
envelope and the unchanged,
append-only `<approval-sha256>.json` receipt. The receipt records completion
even if stdout is lost. On replay after an interruption between writing the
receipt and retirement, the scheduled runner re-verifies the same drained
package if a matching pin survived. With an empty inbox, replay after
retirement validates the archive and receipt and returns `already-recorded`
without restaging the offer, rerunning the handoff, or creating a second
receipt. If an archive exists for the envelope and the inbox is nonempty,
the launcher refuses and preserves both, even if the staged offer matches.
Preserve the archive as well as the receipt; do not edit either or remove
one to retry.

The launcher runs once for the named approval. It neither creates an
approval nor scans the board, nominations, or queues for offers. It does
not install or activate a timer or service, resume the scheduled canary
lane, release existing holds, lift the legacy checkout fence, or change
publication and merge gates. The manual and scheduled commands above
remain available for their own procedures.

## Record and hand off one approved envelope

Use this one-shot command on the trusted operator host. Before invoking it,
review and separately approve the original nomination, task creation,
profile and base, private state, and final envelope as described in the
[approved-envelope launcher procedure](#launch-intake-for-one-approved-envelope).
Record the SHA-256 of the exact final outer envelope bytes at approval.
Do not construct the command with a newly computed digest to accept an
edited envelope. The inner `approval_sha256` field still pins the original
nomination. A board nomination, advisory report, or digest is not approval.

The command is the trusted operator's explicit decision to commit that
approval to an event and hand it off for **local native packaging only**.
Run it from the trusted environment that provides the dispatcher module
and the fixed, already installed launcher:

```bash
python3 -m dispatcher.native_intake_approval_record --approval "$approval" \
  --approval-sha256 "$approved_envelope_sha256" --event "$event" \
  --inbox "$inbox" --receipts "$receipts"
```

Use absolute canonical paths without symlinks or aliases. The envelope must
be an operator-owned regular file (mode `0600`, one hard link). Choose an
event path outside the inbox and receipts, in an existing operator-owned
directory with mode `0700`. Use the launcher's existing private inbox and
receipt directories: they must be disjoint and on the same filesystem mount.
The recorder checks these requirements and verifies the private envelope
against the supplied outer digest before recording anything. The launcher
still validates the contents of the envelope; recording is not evidence
that the launcher accepted the offer. The recorder first durably creates
a private delivery binding alongside the event
(`<event filename>.binding.json`). The binding pins the effective
operator, the exact event and its path, the inbox and
receipt paths and directory identities, and the chosen wait option or its
omission. It then durably creates the event using the unchanged three-field
format below and invokes the [existing event hook](#hand-off-one-recorded-approval-event)
directly. Both records are mode `0600` with one hard link, and neither
write replaces an existing file. The launcher supplies the output and exit
status; optional `--wait-seconds N` accepts an integer from 1 to 300 and
defaults to 120 seconds if omitted.

If interrupted, repeat **only the exact command** as the same operator with
the same paths, original directories, pins, options, and immutable envelope.
A binding without an event lets the recorder finish recording and deliver
the event. When both matching records exist, the recorder makes them
durable again and re-delivers the same event in place without rewriting
either. It refuses an event without its binding or any different or unsafe
record and leaves them untouched. Do not edit, replace, rename, or remove
either record to bypass a refusal. If the launcher has already started,
apply its preservation and replay rules. The launcher's private local
receipt is the durable acknowledgment of verified local packaging; the
archived envelope preserves the exact acknowledged offer for replay. The
event and its binding are not completion receipts.

There is no queue scan, automatic selection, retry or backoff, progression
to another event, board trigger, or live subscription. Use disposable
inputs and launcher state for verification. Do not install or activate a
timer or service, start production intake, or restart a running component
for this procedure. Any future rollout or needed restart belongs to a
separately authorized managed release. Existing holds, the legacy checkout
fence, and publication and merge gates remain unchanged. A verified local
commit does not authorize the next gate.

### Submit through one operator lane

On the trusted operator host, use one private lane for successive explicit
approvals. Prepare the operator-owned lane directory and its `approvals`,
`inbox`, and `receipts` subdirectories with mode `0700`. They must be real
directories at absolute canonical paths. Do not share this lane with the
board inbox, the scheduled intake lane, or the fixed-path pilot. The lane
is paused unless it has an operator-owned `armed` regular file with
mode `0600` and one hard link. Keep it paused unless operation is separately
authorized.

Run from the reviewed release checkout using the dedicated runtime and a
clean environment. The submit command uses the launcher from that same
checkout without invoking the fixed pilot wrapper.

```bash
/usr/bin/env -i HOME="$HOME" PATH=/usr/bin \
  "$HOME/.local/share/zerofactory/runtime/venv/bin/python3" -E -s -B \
  -m dispatcher.native_intake_approval_submit --lane "$lane" \
  --approval "$approval" --approval-sha256 "$approved_envelope_sha256"
```

Name the original private envelope and the previously approved outer digest,
not the nomination digest. Neither the envelope nor any path it names may
be the arm marker. The command locks the lane through delivery and durably
reserves it in `pending.json` before writing the event and binding under
`approvals/<digest>/`. Do not edit, move, or replace the lane, envelope, or
recorded files. Removing the arm marker pauses future starts; it does not
cancel an admitted submission or its job.

Take more work only after `packaged` with `drained: true` and the matching
receipt, or an exact replay that reports `already-recorded` and verifies the
matching receipt and completed retirement. Use that replay if the original
completion output was lost. On busy, timeout, interruption, or refusal,
preserve the original lane and its records. While the lane is armed, retry
only the same approval with the same path, digest, and wait option. Do not
delete `pending.json`, use a different inbox, or submit a new approval to
bypass unresolved work.
This is local packaging only: no timer, automatic selection, publication,
merge, or change to existing holds or gates.

### Prepare the fixed launcher wrapper without installing it

The recorder and event hook expect the launcher at
`~/.local/bin/zerofactory-intake-approval-launcher`. From a clean trusted
release checkout, use the tracked renderer to prepare its wrapper. Set
`release_tree` to the approved, existing absolute canonical release
directory containing `plugin.yaml` and
`dispatcher/native_intake_approval_launcher.py`. Render to a fresh staging
file, never to the installed launcher:

```bash
staged_launcher=$(mktemp) &&
  ops/bin/render-native-intake-approval-launcher "$release_tree" > "$staged_launcher" &&
  chmod 0700 "$staged_launcher"
```

Inspect the staged wrapper before any installation. The renderer only emits
a Bash wrapper; it does not run the launcher or touch systemd. The wrapper
runs the launcher module from the named release using the dedicated
`~/.local/share/zerofactory/runtime/venv/bin/python3` and a minimal
environment (`HOME` and `PATH=/usr/bin`). Keep the installed wrapper and its
release intact when preparing the candidate. Any replacement requires a
separately authorized managed release; retain the prior wrapper and its
target release for rollback. Rendering, reviewing, or installing the
wrapper does not implicitly activate anything.

## Preview one approval event without submitting

On the trusted operator host, supply one existing private approval event
matching the [canonical v1 event format](#hand-off-one-recorded-approval-event).
Use an operator-owned regular file (mode `0600`, one hard link) and
absolute canonical paths. Use only files from the trusted operator
context, not nominations, advisory reports, or events from other sources.

Pass the outer SHA-256 independently from the trusted operator record. It
must match both the event's `approval_sha256` and the exact original
envelope bytes, including whitespace. It is neither the digest of the event
itself nor the inner nomination digest. Do not take the CLI digest from
the event or recompute it to accept changes. Name the intended board
database explicitly, along with the reviewed profile name and its exact
digest. These pins restrict the check to one board and repository recipe
rather than trusting the event to choose either.

```bash
python3 -m dispatcher.native_intake_approval_shadow --event "$event" \
  --approval-sha256 "$approved_envelope_sha256" --db "$db" \
  --profile "$profile" --profile-digest "$profile_digest"
```

The bridge checks current task eligibility without writing to the board,
compares the current target head with the pinned base, and verifies the
offline seed. It returns one JSON object: `status: would-submit` with
`task_id`, `profile`, `base_sha`, and `approval_sha256`, or `status: refused`
with `reason` and a nonzero exit. A stale or unknown target head, an
unverified seed, or mismatched inputs cannot pass.

A passing report is advisory, not proof of authorization or a reservation.
It does not stage an offer, launch or enroll work, arm an operator lane,
enable automation, authorize publication or merge, or change existing
holds or gates. There are no subscriptions. Do not run the recorder or
delivery hook solely to get a preview; they can hand off work for local
packaging.

## Hand off one recorded approval event

This lower-level hook remains available on the trusted operator host for
an event already durably recorded under a separate operator approval. To
record an approval and hand off in a single operator action, use the
[recorder above](#record-and-hand-off-one-approved-envelope). The hook is
not an approval source or an authorization mechanism. Do not pass events
from board nominations, advisory reports, or other untrusted sources.

Keep the event outside the launcher's inbox and receipt directories.
Use an operator-owned regular file with mode `0600` and exactly one hard
link, named by an absolute canonical path without symlinks or aliases.
Keep the original event immutable: do not edit, replace, rename, or remove
it after recording it. It contains exactly one JSON object with exactly
these three string fields; do not include duplicate keys or extra fields:

| Field | Required value |
| --- | --- |
| `type` | Literal `zerofactory.native-intake.approved.v1`. |
| `approval` | Absolute canonical path to the original approved six-field envelope. |
| `approval_sha256` | Exactly 64 lowercase hexadecimal characters recording the SHA-256 of the final, exact outer envelope bytes at approval, including whitespace. |

The event's `approval_sha256` is the outer pin passed to the launcher's
`--approval-sha256`. It is not a digest of the event itself. The
envelope's own `approval_sha256` is still the inner pin of the exact
original nomination bytes. Preserve both recorded pins; never recalculate
one to accept changed input.

Invoke once from the trusted environment that provides the dispatcher
module and the fixed, already installed launcher:

```bash
python3 -m dispatcher.native_intake_approval_event --event "$event" \
  --inbox "$inbox" --receipts "$receipts"
```

Use the same absolute canonical inbox and receipt paths and directory
requirements as for the [approved-envelope launcher](#launch-intake-for-one-approved-envelope).
These paths are explicit arguments, not event fields. The optional
`--wait-seconds N` accepts an integer from 1 to 300; omitting it uses the
launcher's default of 120 seconds. The hook runs
`~/.local/bin/zerofactory-intake-approval-launcher` directly; after launch,
the launcher supplies the output and exit status. The hook does not modify
the event, choose other work, or retry on its own.

After `busy`, an interruption, or an unresolved failure, preserve the
original event, envelope, nomination, state, receipts, and any staged offer
or active pin. After operator review where needed, repeat only the same
command with the same event path and bytes, approved envelope and pins,
inbox, receipts, and options. Do not change paths, digests, or files to
bypass a refusal. For a completed offer, replay with an empty inbox uses
the launcher's existing archive and receipt to report `already-recorded`
without restaging, starting new work, or writing another receipt. The source
event remains in place; it is not a completion receipt.

This hook is deliberately not a configurable event bus. No live producer
subscription, board trigger, service, timer, or automatic lifecycle
advancement is installed or enabled. For a wiring check, use disposable
inputs and launcher state only. Leave production intake, existing holds,
the legacy checkout fence, and publication and merge gates unchanged.

## Run the raw named-file handoff

Use this form only when explicitly running the handoff by name, not to
bypass an unresolved manual inbox. It does not use `approval.json` or
`active.json` from the manual inbox. Pass the same original nomination
and approval digest described above, with the approved profiles, seed,
and private state root:

```bash
python3 -m dispatcher.native_intake_handoff --db "$db" --profiles "$profiles" \
  --seed "$seed" --nomination "$nomination" --state-root "$state_root" \
  --approval-sha256 "$approved_sha256"
```

The command reads only the named file. It pins an immutable byte-for-byte
copy at `<state-root>/<task-id>/approval.json` and uses the existing runner
with `<state-root>/<task-id>/state/queue` and `state/attempts`. Keep operator
evidence outside runner state, for example in `<state-root>/<task-id>/evidence/`
alongside `state/`. Do not point any separate consumer at the runner queue.

The runner can hold and enroll that one approved Todo after its own checks.
Repeat the exact command with the same original nomination, digest, and
paths to observe `enrolled`, `starting`, `running`, or verified `packaged`
status, or to resume the runner's own interrupted queue write. Enrolled
does not mean packaged: the existing dispatcher advances enrolled native
work. If the runner refuses because an attempt is ambiguous or a binding
does not match, preserve the approval snapshot, runner state, card, and
any checkout, keeper, or receipts. Do not move the card back to Todo,
clear the attempt, or try a new slot or digest.

The handoff does not scan the inbox, install or enable a timer, publish,
or merge. A local package does not authorize resuming production intake.
Keep existing holds and approval gates unchanged, and
[retire or replace the temporary dashboard overlay](#retire-the-temporary-hermes-dashboard-overlay)
before lifting the legacy checkout fence in a separately authorized change.

## Run one restart-safe handoff

This lower-level runner remains available for an explicitly approved
one-nomination handoff.

Use a separate private state directory for each explicitly approved Todo.
Create it with private `queue/` and `attempts/` subdirectories (all mode
`0700`) and do not point a separate consumer at that queue. The nominated
task and its private state must be explicitly approved for this handoff.
Point `--nomination` at the same original board nomination JSON, not the
selector snapshot. A manually prepared nomination must use the same private
file format (mode `0600`): **one JSON object** with the four selector fields
plus `"task_creation":{"created_at":…,"event_id":…}`. The timestamp is the
original card's `created_at`; the event ID is the ID of its original
`task_activity` create row. Use a profiles file with only that approved
profile and pass absolute paths.

```bash
python3 -m dispatcher.native_intake_runner --db "$db" --profiles "$profiles" \
  --seed "$seed" --nomination "$nomination" --state "$state"
```

This command can hold and enroll the nominated card, unlike the report-only
selector. It checks the exact card creation, recipe, current target, and
offline seed before advancing work. Repeat the **same** command with the
**same** inputs and state to observe the job and verify local packaging. It
reports `packaged` only after checking a drained receipt, the local bundle,
and the pinned commit as the package's sole parent.

If the runner reports an ambiguous attempt or a mismatch, preserve the queue,
attempt, and card. Do not move the card back to Todo, clear the attempt marker,
or give the same nomination a different state directory. This command does
not schedule itself or authorize publication or merge.

## Recover an interrupted native operation

Start with the original task ID, database, job directory, checkout, and
keeper unit. Use read-only observations first: record the command's exit or
lost output, the current boot, and `systemctl --user show UNIT` for the
recorded unit. Keep the original `request.json`, `keeper.json`,
`init-start.json`, `release-start.json`, and broker state if present. These
are private operator evidence: a matching filename or unit name is not
proof. Do not copy, edit, remove, or recreate them to make a command pass.

### Distinguish cancellation, drain, and retirement

Use `python3 -m dispatcher.native_lane status --db "$db" --task "$task_id"`
to observe the original job. With separate authorization to stop that job,
use `cancel` with the same arguments. Interpret the original job's evidence
before taking another action:

- **Requested.** `phase=held` with `reason=cancel_pending` records the request,
  not a drained cancellation. Keep the task on human hold.
- **Settled.** `phase=cancelled` with `drained=1` records settlement against
  the exact broker incarnation and a terminal cancellation receipt. If the
  broker instead proves the job already packaged or drained without a package,
  `cancel` can refuse and record that distinct result. Do not record it as
  a cancellation.
- **Retired.** When closing a drained job you will not publish, use
  `python3 -m dispatcher.native_lane retire --db "$db" --task "$task_id"`.
  Retirement requires the original broker to finalize the exact matching
  terminal result. It archives the job and leaves the card on human hold.
  It does not release the keeper or the checkout reservation.

If observations disagree, preserve the original job row, broker receipts,
state, checkout, and keeper and cgroup evidence. Do not resolve the conflict
with a command's exit zero, `package_ok` alone, or a missing or empty cgroup.
Those observations do not prove the exact broker incarnation reached a
matching terminal result. Do not retire, release, publish, or start another
attempt while the conflict is unresolved.

### Direct local intake

The following applies to `dispatcher.native_intake`, not the scheduled
consumer, which never retries a reserved attempt. An exact retry uses the
same boot, database, task creation, checkout, job directory, and builder and
checker arguments.

| What happened | What to do |
| --- | --- |
| Intake returned `another native reservation is in progress`. | Rerun the exact original command. It reuses the recorded keeper if one was already provisioned. |
| The command exited before reporting success, but the original request and keeper were durably recorded. | Rerun the exact original command so intake can verify both bindings. If initialization had started, it checks the existing broker and never runs initialization again. An authenticated generation-1 `ready` broker can still be enrolled. If the job was already enrolled, intake returns its current phase. |
| The keeper binding is missing or changed, the boot changed, or intake cannot authenticate the existing broker. | Leave the task on human hold and preserve the original evidence. Do not kill or recreate the keeper, reclaim its cgroup, or recreate the broker state. |
| You want to abandon the request before initialization. | Append `--release` to the exact original command. It requires the recorded request and original keeper, with no initialization record or unexplained broker state. It can still work after deletion of the original dashboard card. |
| You are keeping no package for publication and want to release an initialized job's keeper. | Explicitly retire the drained job to finalize and archive its exact broker result. Then append `--release` to the exact original command. An initialized request that never enrolled has no archived job and cannot be released this way. |
| The package is awaiting publication. | Do not retire the job. Publication needs the active job and, when separately authorized and successfully routed for review, archives it. Preparation alone does not archive it. Keep the original keeper until the job is archived, then use the exact `--release` command. |

Release does not change the board database, tasks, or checkout reservations.
If the release command is interrupted after recording intent, retry only the
exact release command while the original keeper can still be verified. If
the keeper is already gone, the command refuses rather than claiming a
second release.

### Automated runner start

Observe the original task with
`python3 -m dispatcher.native_lane status --db ABS --task ID`. A `starting`
job can still admit its one original runner during the acknowledgement
window. A lost or ambiguous launch response does not permit resending it.
After the window the dispatcher can record
`runner_start_unconfirmed` only if it can acquire and authenticate the same
recorded runner lock. If the lock is missing, replaced, or still held, keep
the job unresolved and preserve the start intent, lock, and original
keeper. Do not recreate the lock or requeue the card.

For `native_previous_boot`, preserve the held task and its evidence rather
than trying to recreate the old keeper. A local bundle, if any, does not
authorize publication or resuming intake. If migration 0007 refuses repair
because native jobs are `starting` or `running`, quiesce and reconcile under
the original code before attempting repair. Do not force the migration or
roll back native writers to bypass the hold.

## Submit one fresh Todo card

This is separate from the board nomination action. After checking readiness,
run the explicit `submit-todo` action from the trusted operator host. Use
the queue, profile, and reviewed digest approved for the task, not a canary
recipe that won't do its work.

```bash
python3 -m dispatcher.native_intake_queue --db "$db" --queue "$queue" \
  --profiles "$profiles" submit-todo --task "$task_id" --profile "$profile" \
  --profile-digest "$profile_digest"
```

Only a fresh, unlinked Todo may be selected. The command holds that card
for native intake and saves its request; `queued` is not enrollment or
local completion. An active consumer can admit it only from the original
queue directory with the exact saved request, including the reviewed
profile and base. A copied request in a different or recreated queue
does not qualify. If the hold was recorded but saving the request failed,
preserve the hold and repeat only the original command with the original
binding. Do not use **Move to Todo**, **Recover**, or a different queue or
profile to retry.

## Preflight one prospective human-held card

On the trusted operator host, use the existing board database, the private
intake request queue (not the board nomination inbox), and the operator-owned
profiles file. Pass their absolute paths and the exact reviewed profile
digest for the one ordinary `blocked/human` card you intend to check:

```bash
python3 -m dispatcher.native_intake_queue --db ABS --queue ABS --profiles ABS \
  preflight --task ID --profile NAME --profile-digest HEX
```

Unlike `report`, which evaluates saved requests, `preflight` checks the named
card before you save a request. It saves no request, enrolls nothing, and
leaves the card, activity, and hold unchanged.

The JSON result includes `task_id`, `profile`, `base_sha` (`null` if the
recipe could not be resolved), and `status`. `eligible` exits 0; `rejected`
includes a `reason` and exits 1. When present, `unsupported_metadata_keys`
lists sorted key names only, never their values. Operational failures exit
1; incorrect command usage exits 2.

A passing result is a point-in-time check, not approval to proceed or proof
that the offline seed or target head is ready. Verify seed and target
readiness separately for any authorized intake.

When creating a native held canary, omit `dedup_key` and `target_repos`.
If an existing held request is rejected for unsupported metadata, preserve
the original card, request, and hold. Do not strip metadata, rewrite the
saved request, or use **Recover** or **Move to Todo** to try again. Select a
fresh card only with separate authorization, and preflight that card by its
own ID.

### Submit that verified held canary

After preflight passes, obtain separate approval to submit that exact fresh
`blocked/human` card and binding. Keep the same task ID, board database,
private queue, name and exact profile file bytes used for preflight. Record
the approved profile digest, full base pin and verified offline seed.
Before submitting, follow the [readiness checks below](#read-only-readiness-and-resume-checks):
confirm the target is still current and the active timer's loaded consumer
command uses that database, queue, profiles file, fixed profile name and
digest, and verified seed. Stop if the binding differs or the lane is paused;
do not change the configuration or start a timer to make it match.

From the trusted operator host, submit the same held card:

```bash
python3 -m dispatcher.native_intake_queue --db "$db" --queue "$queue" \
  --profiles "$profiles" submit --task "$task_id" --profile "$profile"
```

`submit` has no `--profile-digest` option. It computes the selected profile's
canonical digest from the unchanged file and records it in the request; the
consumer admits only its fixed profile and digest. Do not use `submit-todo`
or the board nomination action for this card.

A successful `submit` saves the request without changing the hold or enrolling
the task. Observe the status for that ID and let the already active timer
consume the request on a natural pass; do not run the consumer by hand.
`queued` means only that a request is saved; `enrolled` is not completion.
Require `packaged` with `drained: true` and
[verify the local package and parent](#verify-the-local-package-and-its-parent)
for the same attempt. If the outcome is unclear or the request is rejected,
follow the [triage guidance](#triage-and-authorized-pause). Preserve the
original card, request, binding and any attempt evidence; do not reset the
hold or resubmit to get around the outcome. Leave existing holds, the legacy
fence and approval gates unchanged. A local package does not authorize
publication or merge.

## Read-only readiness and resume checks

These checks observe the scheduled lane. Active timers are expected only
after separately authorized resumption; leave a paused timer disabled.

1. **Verify the binding and base.** Run the installed status launcher:

   ```bash
   ~/.local/bin/zerofactory-intake-status --check-base
   ```

   Confirm that `profiles` contains the one expected named profile and report
   its name, target branch, full pinned `base_sha`, and `base_status`. Compare
   the name with the loaded consumer's `--profile` and check the loaded
   `--profile-digest` against the approved binding. `current` means the public
   GitHub target head matches the pin. `stale` alerts immediately; `unknown`
   is not healthy even on the first check. The monitor alerts on two
   consecutive unknown checks and does not clear a stale alert for the same
   pin on an unknown result. `unchecked` is not readiness evidence.
2. **Verify scheduled runs.** Inspect the loaded unit properties and the last
   and next triggers. If loaded commands override unit names or thresholds,
   use the effective values; do not rely on a unit file that has not been
   loaded by the user manager.

   ```bash
   systemctl --user list-timers --all --no-pager \
     zerofactory-native-intake-one.timer zerofactory-intake-monitor.timer \
     zerofactory-intake-delivery.timer
   systemctl --user show --no-pager \
     -p LoadState -p ActiveState -p SubState -p LastTriggerUSec -p Triggers \
     -p ActiveEnterTimestampMonotonic \
     zerofactory-native-intake-one.timer zerofactory-intake-monitor.timer \
     zerofactory-intake-delivery.timer
   systemctl --user show --no-pager \
     -p LoadState -p ActiveState -p SubState -p Result \
     -p ExecMainCode -p ExecMainStatus \
     -p ExecMainExitTimestamp -p ExecMainExitTimestampMonotonic \
     -p ExecStart -p TriggeredBy \
     zerofactory-native-intake-one.service zerofactory-intake-monitor.service \
     zerofactory-intake-delivery.service
   journalctl --user --no-pager -n 60 \
     -u zerofactory-native-intake-one.service -u zerofactory-intake-monitor.service \
     -u zerofactory-intake-delivery.service
   ```

   Expect active timers with recent triggers and successful scheduled
   completions for consumer, monitor, and delivery. `inactive` between runs
   is normal for a oneshot service: corroborate `Result=success` and exit
   status with actual completion timestamps or journal entries, not just
   default result values for services that have never run. A quiet monitor or
   delivery cycle can succeed without emitting an alert or notification line.
   A consumer failure alerts immediately. For the consumer, a successful
   completion requires a positive recorded exit time no later than now,
   `ExecMainCode=1` (normal exit), `ExecMainStatus=0`, `Result=success`, and
   an `ActiveState` of `active` or `inactive`. A main process can exit before
   the service finishes starting. The monitor retains its last observed
   success for the current boot and consumer unit, so an absent exit during
   a later run is not evidence that the consumer has never completed.
   Retained success does not mask a later failure. Without an observed
   success, the monitor defers the first “no consumer completion has been
   recorded” alert only during startup grace: `--max-timer-age-seconds` from
   the loaded timer's recorded activation. After an observed failure, recovery
   requires a newer successful exit. A service reset, an in-progress
   activation, or a timer trigger or restart is not recovery evidence. This
   health check does not authorize or block intake.
3. **Read the two existing checkpoints and journal, not the jobs.** Take
   each `--state` directory from its own loaded service command.
   `monitor.json` records the current health problems and request/profile
   observations. Nonempty `health`, a request's non-null `reason`, or a
   profile's non-null alarm reason indicates an active alert. A first unknown
   profile observation can have a null reason. Use the monitor journal for
   alert history: `resolved` means the condition cleared; `unwatched` means it
   is no longer observed, not that it cleared. `delivery.json` records the
   journal source, saved cursor, and monitor-outage flag; it is not a second
   intake status report. An `outage` flag means delivery last recorded loss
   of timely monitor completions. A default `Result=success` without a
   completion is not recovery. The flag stays set through startup grace
   and clears only after delivery observes a recent successful monitor run.
   Check the delivery journal for failures and, when there were notifications
   to send, acknowledgements. No recent alert to send is not a delivery
   failure. Do not run the monitor or delivery by hand for readiness: they
   write their own checkpoints and delivery can send notifications. Do not
   edit, reset, or delete either checkpoint.
4. **Account for requests.** Compare the status rows with the expected intake
   work. An empty queue is healthy when the other checks pass. Report known
   local successes by task ID with `status: packaged` and `drained: true`.
   Those fields report local completion, not publication or commit identity.
   Use the preserved package evidence below to verify the commit and parent;
   do not use a missing or null `package_commit` field. A saved queue request
   with `status: retired` also reports the archived job phase in
   `retired_phase`: `held`, `packaged`, or `cancelled`. The field does not
   verify publication, the package commit, or keeper release. Account for
   terminal cancellations or retirements and investigate unexpected rejections
   even if no monitor alert exists. Status and the consumer both refuse malformed
   request files, including JSON with duplicate keys. Preserve the original
   file and reason for diagnosis rather than editing it in place. Do not
   give an unqualified ready result with an unresolved request. Report
   expected in-flight work separately with its phase and evidence of
   progress: `queued`, `attempted`, `enrolled`, and `starting` must still be
   inside their monitor grace window. Verify that an expected `running` job
   is progressing (it is not covered by that grace alert). A held request or
   an unexpected or overdue in-flight request needs follow-up.

Use the thresholds from the loaded commands. The defaults are monitor
`--grace-seconds 600` (since first observing the same phase and binding),
monitor `--max-timer-age-seconds 300` (intake timer trigger age and consumer
startup grace), and delivery `--max-silence-seconds 360` (time without a
monitor completion). If the evidence is missing or stale, report the gap
rather than declaring readiness.

Record the check time, duty operator, profile and pin, latest scheduled
completions, active alerts or lack of them, and packaged/drained receipts or
in-flight exceptions. These local checks and notifications cannot detect a
host or user service manager outage while it is down. On resume, check all
three schedules, the checkpoints, and the journal across the gap before
declaring readiness. Unless the opt-in off-host check below has been
separately activated, outage checks and notifications remain local.

### Qualify an optional off-host heartbeat

The standalone sender `ops/systemd/user/zerofactory-intake-heartbeat.service`
and `ops/systemd/user/zerofactory-intake-monitor.service.d/heartbeat.conf`
`OnSuccess=` drop-in are templates only, not installed or enabled by default.
They leave the existing monitor's main unit and triggers intact and add no
timer or board, hold, or gate changes. The sender refuses manual starts.
It sends one empty HTTPS GET only after the monitor successfully completes
an observation, including observations that produce intake alerts. Receipt
means the host and user service manager were reachable and the monitor
completed; it does not mean the intake, tasks, or gates are healthy.

1. Get explicit approval for an isolated test using a disposable off-host
   endpoint and an agreed notification recipient. In a disposable systemd
   user environment, attach the sender and drop-in to a scheduled test
   monitor named `zerofactory-intake-monitor.service`. The sender checks that
   name and a successful exit before it reads the URL. Do not start the
   sender by hand or interrupt or manually run the live monitor. Pin the
   sender's working directory to the exact reviewed release. Use systemd
   `LoadCredential=` to load the original URL file, owned by the service
   user, mode `0400` or `0600`,
   in a private directory (mode `0700`). The URL path contains a secret:
   do not paste the URL into commands, unit bodies, logs, tickets, or chat.
   Share only nonsecret diagnostics.
2. Record receipt of one baseline ping from a scheduled successful test
   completion. Withhold subsequent completions **only in the disposable
   test environment** until the recipient receives a missed-ping alert.
   Resume the test schedule and verify that the same recipient receives a
   recovery notification after a successful test completion. Record
   nonsecret receipt and notification times and check for duplicate alerts
   or recoveries in that test episode. For the current 120-second monitor
   cadence, start with a recommendation of 360 seconds of total silence
   since the last accepted ping; this is not a sender setting or a provider
   default. Check how the test provider counts silence before using it.
3. Before ending the test schedule, pause or retire the exact disposable
   check at the receiver, with explicit authorization for that change.
   Verify at the receiver that the check can no longer send notifications
   before stopping the disposable pings. The test does not authorize an
   installation, recipient, or production ping. Seek separate explicit
   authorization for production activation only after qualification passes.
   Until authorized, leave production unchanged and rely on local observations
   and notifications.

**Rollback an authorized installation:** With explicit authorization for
the receiver change, pause or retire the exact production heartbeat check
and verify at the receiver that it can no longer send notifications. Before
that verification, do not stop pings as part of a planned rollback. Then
remove only the monitor's `heartbeat.conf` drop-in and reload the user
manager so future scheduled completions no longer invoke the sender. Stop
the heartbeat sender if it is still running, then remove only its unit and
reload again. Leave the monitor's main unit, other triggers, timers, local
checkpoints, and journal intact; local observation and desktop delivery
continue.

### Verify the loaded desktop delivery release

Check delivery independently of the scheduled consumer and monitor. They can
already point to the new release while delivery still runs from an older
checkout. A successful exit and a clear watchdog do not prove release parity.
In addition to the timer and journal checks above, inspect the user manager's
effective delivery service:

```bash
systemctl --user show --no-pager \
  -p LoadState -p NeedDaemonReload -p ExecStart -p WorkingDirectory \
  -p TriggeredBy -p Result -p ExecMainCode -p ExecMainStatus \
  -p ExecMainStartTimestamp -p ExecMainExitTimestamp \
  zerofactory-intake-delivery.service
```

Compare both `ExecStart` and `WorkingDirectory` with the approved deployment
record. Verify the resolved executable, any wrapper or module it selects,
and the working directory without invoking the command. With a shared
interpreter, verify the release checkout that supplies the code, not just
the interpreter path. Record the full commit of that checkout and match it
to the intended reviewed release; a directory name or the unit file on
disk is not proof. Record any stale path or `NeedDaemonReload=yes` as drift,
even if the timer is healthy. Replacement and rollback use the separately
authorized managed deployment procedure; this check does not authorize
either one.

After an authorized managed reload, record its completion time, the
verified loaded settings, and the timer's `LastTriggerUSec`. Read the
existing `delivery.json` from the effective `--state` directory as a
baseline. Observe a later natural trigger of the loaded timer and use
the service properties and journal to tie it to a start and exit after
the reload. Require `Result=success`, a normal exit with `ExecMainStatus=0`,
and actual start and exit timestamps for that run. Record those timestamps
and confirm the loaded settings and release paths did not change between
the observations. Do not count a run that started before the reload or
one you cannot tie to the timer and that release.

Re-read the source unit, cursor and outage flag in the checkpoint and check
the delivery service journal for that run. A quiet success can leave the
checkpoint unchanged, and a cursor can advance over ordinary journal lines
without a notification. Record a successful run with no notification as
idle, not as proof of desktop delivery. For a real delivered event, record
the matching `native_intake_delivery: delivered ... id=...` acknowledgement
from that run; it proves desktop-daemon acceptance, not that somebody saw
it. If the evidence is missing, report what remains unverified. Do not
generate a test alert, manually start a job, reset a checkpoint, or change
a hold, timer setting, or gate to obtain evidence.

## Verify the local package and its parent

Use the task ID, original request, reviewed base, and preserved attempt.
Match the board database, checkout, state, and job incarnation. A path or
task ID alone does not identify a job. Do not use an execution command as a
probe. A runner's `already-recorded` result with no active pin validates the
saved receipt, not the current artifact.

For a scheduled canary, use the status check for the original request to
confirm the attempt binding and a packaged, drained result. The attempt is
the directory named for the task under the original `--attempts` directory.
Get the base from the saved request and confirm it against the reviewed pin.
Read the incarnation from the matching `native_jobs` or `native_retired_jobs`
row, not from `pipeline.json`. Confirm the row names that attempt's `checkout`
and `job/state`, with `phase=packaged` and `drained=1`. For a retired job,
also require `broker_number=3` and `broker_phase=packaged`.

With those inputs, run this read-only check from the pinned ZeroFactory
checkout. Set `python` to the absolute interpreter path from the original
intake runtime. The check writes only to a temporary Git repository.

```bash
# Set receipt_kind to active or retired from the matched database row.
"$python" -B - "$attempt" "$base_sha" "$incarnation" "$receipt_kind" <<'PY'
import json
import sys
from pathlib import Path

from dispatcher.native_intake_package_check import verify_package

attempt, base, incarnation, kind = sys.argv[1:]
if kind not in {"active", "retired"}:
    raise SystemExit("expected active or retired receipt kind")
print(json.dumps(verify_package(
    Path(attempt), base, incarnation=incarnation, retired=kind == "retired",
)))
PY
```

The verifier matches the receipt to the incarnation and broker generation `3`.
Use `active` for an unfinalized job with `package_ok`, and `retired` only for
a verified archive with `finalized:packaged`. Do not choose the mode based on
the receipt alone.

The verifier requires the original `.git/zf-native-export.bundle` to export
only the recorded checkout's `HEAD` and list only the reviewed base as a
prerequisite. It loads only the base's object graph into a fresh bare Git
repository, strictly imports the bundle there, and checks that the exported
commit has the reviewed base as its sole parent. `git bundle verify` and
`rev-list` in the original checkout are not substitutes. Unrelated objects
in that checkout can hide a bundle that is missing objects.

Record the verified commit, base, and bundle path together. If the evidence
does not match or verification refuses, preserve the attempt and report the
gap. For an active package intended for publication, follow the existing
[`native_publication prepare` procedure](../README.md#native-tasks-on-the-zero-factory-board)
only after read-only verification. Preparation changes broker state: it can
write `finalized:packaged` while leaving the job active, even if subsequent
bundle verification fails. It neither archives the job nor contacts GitHub.
If preparation has already run, inspect the original job and preparation
result. Do not replay the runner or use `retired` mode to make the check pass.
An active row with a finalized receipt does not prove preparation succeeded
or retirement occurred. Compare a successful preparation's reported base,
head, and artifact digest with the exact artifact under review. Neither
package verification nor preparation authorizes publication.

### Separate board policy from GitHub merge state

Native intake refuses when the board's **Auto-Merge Approved PRs** setting
is on. Native publication also requires that board setting off. This is
a local policy check, not a report about a GitHub PR. Do not change the board
setting to get past a refusal. To route a published PR for review, publication
must independently verify the exact open, non-draft PR at the approved head,
with no GitHub auto-merge request and no merge queue entry. An off board
setting does not prove any of those GitHub facts. A linked PR, a passing
check, and a verified local package do not authorize a merge.

## Triage and authorized pause

- Separate an overdue timer trigger from a failed consumer pass, a dispatcher
  problem, a status-read failure, or a desktop-delivery failure. Read the
  affected unit and journal; a successful later pass is not proof that a
  request from an earlier pass succeeded. For a delivery failure, leave its
  cursor intact so scheduled delivery can retry when the desktop is available,
  subject to journal retention.
- For a held, stalled, or ambiguous attempt, capture the task ID, profile and
  pin, status/reason, timestamps, original attempt directory, checkout, keeper
  and any broker or package receipts. Keep the original evidence in place.
  An `attempted` row only proves the durable attempt exists, not that it
  failed or never enrolled. For stalled enrollment or startup, check the
  dispatcher and original keeper. Do not remove the reservation, resubmit
  against a replacement binding, start another attempt or runner, recreate
  the keeper, or force a hold to clear. If the original outcome cannot be
  proved, hand off the unresolved case without retrying.
- **Pause is a separate authorized action.** Record the authorization, reason,
  time, and named person responsible for follow-up and resumption. Stop only
  `zerofactory-native-intake-one.timer` to prevent future scheduled passes.
  Let an already-started intake pass finish and verify its completion; do
  not kill the service, dispatcher, keeper, or already enrolled work. Leave
  the monitor and delivery in place, expect an intake-timer alert during the
  pause, and do not edit holds, reservations, alert checkpoints, or gates
  to make the pause look healthy. Record unresolved work before a separately
  authorized resume and verify the next scheduled cycle.

## Reviewed base rotation

When the target moves, treat the old pin as stale; do not re-pin to an
unreviewed head. With separate rotation authorization, record the old and new
full commits, reviewed profile digest, and named operator. Before changing the
binding, wait for the intake pass to finish and verify intake is idle. Account
for outstanding work and preserve old queue, attempts, receipts, and open alert
evidence. Assign any old-queue alerts explicitly; a later `unwatched` event
is not a recovery.

Stage a separate seed and the reviewed named profile for the new commit. Run
`dispatcher.native_intake_seed_check` with the staged absolute paths and exact
reviewed digest as described in [the intake flow](FLOWS.md#local-native-intake)
to verify an ordinary offline clone can obtain the pin.

Switch the consumer, status, and monitor to the approved binding together,
including the fixed digest in the scheduled consumer invocation. Use a fresh
queue and attempts directory; preserve the old records rather than rebinding
saved requests. Keep the monitor and delivery checkpoints intact for alert
handoff and delivery continuity. Verify all three see the new binding before
submitting one separately authorized fresh task for a local-only canary.

After authorized resumption, verify that the package commit's sole parent is
the reviewed pin, the receipt says packaged and drained, and the next
scheduled pass is idle. Repeat the read-only checks before taking more work.
If the canary fails, preserve the attempt and follow the authorized pause
procedure instead of retrying. Do not publish or merge the canary, release
existing holds, enable auto-merge, or change any approval gate.

### Rotate the fixed approval recorder and launcher together

The fixed approval pilot has two release pins of its own. The dispatcher,
scheduled intake, and board pins do not update them.

1. Inspect the loaded recorder without starting it:

   ```bash
   systemctl --user show zerofactory-intake-approved-start.service \
     -p LoadState -p FragmentPath -p DropInPaths -p NeedDaemonReload \
     -p Type -p WorkingDirectory -p ExecStart -p EnvironmentFiles \
     -p ActiveState -p SubState -p Job -p UnitFileState -p TriggeredBy -p Triggers
   busctl --user get-property org.freedesktop.systemd1 \
     /org/freedesktop/systemd1/unit/zerofactory_2dintake_2dapproved_2dstart_2eservice \
     org.freedesktop.systemd1.Unit Conditions
   ```

   Verify `LoadState=loaded` and compare `FragmentPath` and `ExecStart`
   with the trusted install record. Require no drop-ins or pending daemon
   reload. Confirm `Type=oneshot`, `ActiveState=inactive`, `SubState=dead`,
   `UnitFileState=static`, and empty `Job`, `TriggeredBy`, and `Triggers`.
   Require exactly one loaded condition: `ConditionPathExists` for the
   operator's absolute `~/.local/state/zerofactory-intake-approved-start/armed`
   path, with both the trigger and negate flags false.

   Read the `cd -P --` target in
   `~/.local/bin/zerofactory-intake-approval-launcher` as text. Verify it
   matches the loaded `WorkingDirectory`. Do not run or source the launcher.
   For the installed and proposed release directories, compare the full
   commit and tree with the respective trusted release records using
   `git -C "$release_tree" rev-parse HEAD 'HEAD^{tree}'`. Compare the index
   and the actual tracked files, including bytes and Git modes, against
   each reviewed commit. Refuse any drift. Inspect all untracked and ignored
   entries. Allow only expected ignored caches known not to alter execution.
   Use `cmp` to compare the installed launcher with trusted renderer output
   for its release directory.

   Verify that both commands use the trusted executable at
   `~/.local/share/zerofactory/runtime/venv/bin/python3`. From each verified
   release directory, check that the dedicated interpreter can run the
   recorder and launcher modules with `--help` only, using their respective
   installed Python flags in a clean environment. Do not start the unit.
2. Check `~/.local/state/zerofactory-intake-approved-start` read-only.
   Stop if `armed` or `pending.json` exists, if `inbox` is not empty
   (including any `active.json`), or if any approval is unacknowledged.
   Verify that `EnvironmentFiles` names only the required `approval.env`
   in this directory. Read it as text without sourcing it. If an event is
   retained, require its `approval_sha256`, the SHA-256 of the exact retained
   `approval.json` bytes, and the sole `ZEROFACTORY_APPROVAL_SHA256`
   assignment in `approval.env` to match. Verify the event's original
   delivery binding, matching receipt, and byte-identical archived envelope.
   Stop on any mismatch. Do not replay an event to establish readiness.
3. Save both installed files byte-for-byte, along with their modes, and
   retain the prior release. Stage copies outside the installed paths.
   Change only the unit's `WorkingDirectory=` and the launcher's `cd -P --`
   target. Verify both resolve to the same reviewed release. Do not change
   recorder arguments, approval state, or any other pin.
4. Obtain separate authorization for the paired install and its rollback.
   Repeat the read-only checks and keep the pilot quiescent throughout.
   Install both files with the original modes before running
   `systemctl --user daemon-reload`.
   Compare installed bytes with the staged files and repeat the loaded
   binding and dormancy checks. Confirm the heartbeat remains disabled and
   the legacy fence, holds, and approval, publication, and merge gates are
   unchanged. Record live install evidence separately from staging. If the
   pair fails verification, restore both saved files and modes, reload,
   and verify the prior binding and dormancy the same way. Do not start or
   enable the service or create a trigger during install or rollback.

### Rotate a separate board nomination profile

The scheduled lane's rotation does not update the dashboard's nomination
binding. If the board pin also needs to advance, stage a new private profile
file at a separate path with only the reviewed recipe. Keep the old profile
and inbox in place: existing nominations retain their original base and
digest. Do not rewrite them or use the new pin to replay old approvals.

For an authorized board rotation, switch only
`ZEROFACTORY_NATIVE_NOMINATION_PROFILES` and
`ZEROFACTORY_NATIVE_NOMINATION_DIGEST` in the dashboard's configuration.
Keep the profile name and inbox unchanged. If the configuration is loaded
at service startup, wait for dashboard-owned work to drain before restarting
only the dashboard. Do not start the intake consumer or an approval hook.

After cutover, read the effective profile path, name and configured digest
from the running dashboard. Using its service account and mount namespace,
open that exact path read-only; do not rely on a host-side file check.
Verify it is an absolute path without symlinks and opens the
expected service-owned regular file with mode `0600` and one hard link.
Verify the file contains only the reviewed named profile. Recompute the
canonical digest (SHA-256 of that profile object as sorted, compact ASCII
JSON) and compare it with both the reviewed digest and the running
configuration. Confirm the full pinned base matches the reviewed recipe and
current reviewed target head.

Keep the reviewed staging manifests immutable, including any record marked
as offline staging. In separate live cutover evidence, record the effective
active profile path, profile name, full base SHA, canonical digest, cutover
timestamp and operator. Exclude the active profile and its containing
directory from staging cleanup for as long as the running dashboard or its
loaded configuration references that path.

Only after the file check, use an authenticated read-only nomination `GET`
to confirm that the dashboard sees the inbox path and pinned profile as usable
at that moment. A positive result does not replace checking the effective
loaded configuration and exact profile file, and does not establish task
eligibility or grant approval. Do not submit a nomination just to check
configuration. Verify existing nomination files, holds, activation settings,
and publication and merge gates are unchanged.

# Scheduled native intake: operator runbook

The operator on intake duty owns readiness checks, incident follow-up, and the
handoff at shift change. Run the checks below as the intake account on the
trusted scheduler host. They do not change the board, start units, acknowledge
alerts, or authorize publication or merge. The scheduled consumer takes at most
one eligible explicit request per pass; it does not sweep existing holds.
That consumer is separate from board nominations and never consumes their
inbox.

## Capture a board nomination

**Queue for native intake** is an opt-in board action, disabled by default.
Configure the following environment variables on the dashboard server:

| Variable | Value |
| --- | --- |
| `ZEROFACTORY_NATIVE_NOMINATIONS` | Absolute path to a dedicated private inbox directory (mode `0700`), separate from any scheduled queue or runner state. Use a Linux filesystem that supports `O_TMPFILE`, with `/proc` available to the board process. |
| `ZEROFACTORY_NATIVE_NOMINATION_PROFILES` | Absolute path to the private profiles JSON file (mode `0600`), containing only the reviewed named profile. |
| `ZEROFACTORY_NATIVE_NOMINATION_PROFILE` | The exact reviewed profile name. |
| `ZEROFACTORY_NATIVE_NOMINATION_DIGEST` | The exact reviewed profile digest (64 lowercase hexadecimal characters). |

The inbox and profiles file must be owned by the dashboard service account;
use paths without symlinks. Use the [reviewed recipe format](../README.md#native-tasks-on-the-zero-factory-board),
including the full pinned base. Leave the inbox variable unset to keep the
action disabled.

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
original nomination, recipe and base, then follow the
[one-nomination runner procedure](#run-one-restart-safe-handoff) with the
original JSON and its separately approved private state. A nomination or a
passing advisory report is not execution, publication, or merge approval.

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

## Run one restart-safe handoff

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
local completion. An active consumer can enroll it on its next pass. If
the hold was recorded but saving the request failed, preserve the hold and
repeat only the original command with the original binding. Do not use
**Move to Todo**, **Recover**, or a different queue or profile to retry.

## Read-only readiness and resume checks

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
     zerofactory-native-intake-one.timer zerofactory-intake-monitor.timer \
     zerofactory-intake-delivery.timer
   systemctl --user show --no-pager \
     -p LoadState -p ActiveState -p SubState -p Result -p ExecMainStatus \
     -p ExecMainExitTimestamp -p ExecStart -p TriggeredBy \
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
   of timely monitor completions. Check the delivery journal for failures and,
   when there were notifications to send, acknowledgements. No recent alert
   to send is not a delivery failure. Do not run the monitor or delivery by
   hand for readiness: they write their own checkpoints and delivery can send
   notifications. Do not edit, reset, or delete either checkpoint.
4. **Account for requests.** Compare the status rows with the expected intake
   work. An empty queue is healthy when the other checks pass. Report known
   local successes by task ID with `status: packaged` and `drained: true`.
   Those fields report local completion, not publication or commit identity.
   Use the preserved package evidence below to verify the commit and parent;
   do not use a missing or null `package_commit` field. Account for terminal
   cancellations or retirements and investigate unexpected rejections even
   if no monitor alert exists. Do not give an unqualified ready result with
   an unresolved request. Report expected in-flight work separately with its
   phase and evidence of progress: `queued`, `attempted`, `enrolled`, and
   `starting` must still be inside their monitor grace window; verify an
   expected `running` job is progressing (it is not covered by that grace
   alert). A held request or an unexpected or overdue in-flight request needs
   follow-up.

Use the thresholds from the loaded commands. The defaults are monitor
`--grace-seconds 600` (since first observing the same phase and binding),
monitor `--max-timer-age-seconds 300` (intake timer trigger age), and delivery
`--max-silence-seconds 360` (time without a monitor completion). If the relevant
evidence is missing or stale, report the gap rather than declaring readiness.

Record the check time, duty operator, profile and pin, latest scheduled
completions, active alerts or lack of them, and packaged/drained receipts or
in-flight exceptions. External heartbeat is deferred. These local checks and
notifications cannot detect a host or user service manager outage while it is
down; on resume, the duty operator checks all three schedules, the checkpoints,
and the journal across the gap before declaring readiness.

## Verify the local package and its parent

Use the exact task ID and reviewed pin from the recorded intake binding.
Match the task to its preserved attempt: the read-only `native_jobs` row
must name that attempt's checkout and state directory, with `phase=packaged`
and `drained=1`. In the state directory, `pipeline.json` must report
`phase=package_ok`. Use the bundle and checkout from that same attempt,
not a branch tip or a newly recreated checkout.

```bash
# checkout is the absolute workspace path recorded for this task.
bundle="$checkout/.git/zf-native-export.bundle"
GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null git -C "$checkout" bundle verify "$bundle"
git -C "$checkout" bundle list-heads "$bundle"
# package_commit is the single exported commit shown by list-heads.
GIT_NO_REPLACE_OBJECTS=1 GIT_GRAFT_FILE=/dev/null git -C "$checkout" \
  rev-list --parents -n 1 "$package_commit"
```

Record the exported commit and require exactly two fields in the `rev-list`
output: that commit and the reviewed pin as its sole parent. If the receipt,
bundle, or commit cannot be verified, report the gap and preserve the attempt.
Package verification is read-only and does not authorize publication.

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

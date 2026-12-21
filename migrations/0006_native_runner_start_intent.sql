-- An automated native incarnation gets at most one request to start its runner.
-- The monotonic deadline is interpreted only on the enrolled keeper's boot.
ALTER TABLE native_jobs ADD COLUMN runner_start_deadline_ns INTEGER
    CHECK (runner_start_deadline_ns IS NULL OR
           (typeof(runner_start_deadline_ns) = 'integer' AND runner_start_deadline_ns > 0));
ALTER TABLE native_jobs ADD COLUMN runner_start_lock TEXT
    CHECK ((runner_start_deadline_ns IS NULL) = (runner_start_lock IS NULL));
ALTER TABLE native_jobs ADD COLUMN runner_admission_version INTEGER NOT NULL DEFAULT 0
    CHECK (runner_admission_version IN (0, 1));

CREATE TRIGGER native_jobs_runner_admission_insert BEFORE INSERT ON native_jobs
WHEN NEW.runner_admission_version IS NOT 0
BEGIN
    SELECT RAISE(ABORT, 'native runner admission marker must follow reservation');
END;

-- An old runner's phase-only update must not grant authority to invoke the broker.
CREATE TRIGGER native_jobs_runner_admission_transition BEFORE UPDATE ON native_jobs
WHEN CASE
    WHEN OLD.phase = 'starting' AND NEW.phase = 'running' THEN
        OLD.runner_admission_version IS NOT 0 OR NEW.runner_admission_version IS NOT 1
        OR OLD.cancel_requested <> 0 OR NEW.cancel_requested <> 0
    ELSE NEW.runner_admission_version IS NOT OLD.runner_admission_version
END
BEGIN
    SELECT RAISE(ABORT, 'native runner admission requires a fresh marker and no cancellation');
END;

CREATE TRIGGER native_jobs_runner_start_intent_insert BEFORE INSERT ON native_jobs
WHEN NEW.runner_start_deadline_ns IS NOT NULL OR NEW.runner_start_lock IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'native runner start intent must follow reservation');
END;

CREATE TRIGGER native_jobs_runner_start_intent_immutable
BEFORE UPDATE OF runner_start_deadline_ns, runner_start_lock ON native_jobs
WHEN (NEW.runner_start_deadline_ns IS NOT OLD.runner_start_deadline_ns
      OR NEW.runner_start_lock IS NOT OLD.runner_start_lock) AND (
    OLD.runner_start_deadline_ns IS NOT NULL OR OLD.phase <> 'starting'
    OR NEW.phase <> 'starting' OR OLD.cancel_requested <> 0 OR NEW.cancel_requested <> 0
)
BEGIN
    SELECT RAISE(ABORT, 'native runner start intent cannot be changed');
END;

ALTER TABLE native_retired_jobs ADD COLUMN runner_start_deadline_ns INTEGER;
ALTER TABLE native_retired_jobs ADD COLUMN runner_start_lock TEXT;
ALTER TABLE native_retired_jobs ADD COLUMN runner_admission_version INTEGER NOT NULL DEFAULT 0
    CHECK (runner_admission_version IN (0, 1));

-- Migration 0004 already authenticates the remainder of the retired snapshot.
CREATE TRIGGER native_retired_jobs_exact_start_intent BEFORE INSERT ON native_retired_jobs
WHEN NOT EXISTS (
    SELECT 1 FROM native_jobs AS job WHERE job.task_id = NEW.task_id
    AND job.runner_start_deadline_ns IS NEW.runner_start_deadline_ns
    AND job.runner_start_lock IS NEW.runner_start_lock
    AND job.runner_admission_version IS NEW.runner_admission_version
)
BEGIN
    SELECT RAISE(ABORT, 'native retirement requires exact runner start intent');
END;

-- A pre-migration start may already have been sent and vanished. It cannot
-- safely be treated as a new launch; leave exact running receipts alone.
UPDATE native_jobs SET phase = 'held', reason = 'runner_start_unconfirmed', drained = 0
WHERE phase = 'starting' AND runner_start_deadline_ns IS NULL;

-- The old publisher requires a table at this name before acting. Keep its read
-- interface, but permit receipt writes only through the new table name.
ALTER TABLE native_publications RENAME TO native_publication_receipts;
CREATE VIEW native_publications AS SELECT * FROM native_publication_receipts;

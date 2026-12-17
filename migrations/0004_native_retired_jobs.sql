-- Keep native evidence without retaining ownership of the legacy task or board.
CREATE TABLE native_retired_jobs (
    task_id TEXT PRIMARY KEY NOT NULL,
    board_slug TEXT NOT NULL,
    workspace TEXT NOT NULL,
    state TEXT NOT NULL,
    cgroup TEXT NOT NULL,
    incarnation TEXT NOT NULL,
    generation INTEGER NOT NULL CHECK (generation = 1),
    builder_argv TEXT NOT NULL,
    check_argv TEXT NOT NULL,
    phase TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL CHECK (cancel_requested IN (0, 1)),
    drained INTEGER NOT NULL CHECK (drained = 1),
    reason TEXT CHECK (reason IS NOT 'cancel_pending'),
    created_at INTEGER NOT NULL,
    broker_number INTEGER NOT NULL,
    broker_phase TEXT NOT NULL,
    retired_at INTEGER NOT NULL,
    CHECK (
        (phase = 'packaged' AND broker_number = 3 AND broker_phase = 'packaged')
        OR (phase = 'cancelled' AND broker_number IN (2, 3) AND broker_phase = 'cancelled')
        OR (phase = 'held' AND (
            (broker_number = 2 AND broker_phase = 'build_failed')
            OR (broker_number = 3 AND broker_phase = 'incomplete')
        ))
    )
) WITHOUT ROWID;

-- Require an exact snapshot, and keep REPLACE from bypassing immutability.
CREATE TRIGGER native_retired_jobs_exact_insert BEFORE INSERT ON native_retired_jobs
WHEN EXISTS (SELECT 1 FROM native_retired_jobs WHERE task_id = NEW.task_id)
  OR NOT EXISTS (
      SELECT 1 FROM native_jobs AS job WHERE job.task_id = NEW.task_id
       AND (job.board_slug, job.workspace, job.state, job.cgroup, job.incarnation,
            job.generation, job.builder_argv, job.check_argv, job.phase,
            job.cancel_requested, job.drained, job.reason, job.created_at)
        IS (NEW.board_slug, NEW.workspace, NEW.state, NEW.cgroup, NEW.incarnation,
            NEW.generation, NEW.builder_argv, NEW.check_argv, NEW.phase,
            NEW.cancel_requested, NEW.drained, NEW.reason, NEW.created_at)
  )
BEGIN
    SELECT RAISE(ABORT, 'native retirement requires an exact unarchived job');
END;

CREATE TRIGGER native_retired_jobs_no_update BEFORE UPDATE ON native_retired_jobs
BEGIN
    SELECT RAISE(ABORT, 'native retirement archive is immutable');
END;

CREATE TRIGGER native_retired_jobs_no_delete BEFORE DELETE ON native_retired_jobs
BEGIN
    SELECT RAISE(ABORT, 'native retirement archive is immutable');
END;

DROP TRIGGER native_jobs_no_delete;

CREATE TRIGGER native_jobs_require_archive BEFORE DELETE ON native_jobs
WHEN NOT EXISTS (
    SELECT 1 FROM native_retired_jobs AS archive WHERE archive.task_id = OLD.task_id
     AND (archive.board_slug, archive.workspace, archive.state, archive.cgroup,
          archive.incarnation, archive.generation, archive.builder_argv,
          archive.check_argv, archive.phase, archive.cancel_requested,
          archive.drained, archive.reason, archive.created_at)
      IS (OLD.board_slug, OLD.workspace, OLD.state, OLD.cgroup,
          OLD.incarnation, OLD.generation, OLD.builder_argv,
          OLD.check_argv, OLD.phase, OLD.cancel_requested,
          OLD.drained, OLD.reason, OLD.created_at)
)
BEGIN
    SELECT RAISE(ABORT, 'native job ownership cannot be deleted without exact retirement');
END;

CREATE TRIGGER native_jobs_no_retired_binding BEFORE INSERT ON native_jobs
WHEN EXISTS (
    SELECT 1 FROM native_retired_jobs
     WHERE task_id = NEW.task_id OR workspace = NEW.workspace OR state = NEW.state
        OR cgroup = NEW.cgroup OR incarnation = NEW.incarnation
)
BEGIN
    SELECT RAISE(ABORT, 'native job or provisioning has already retired');
END;

-- Native checkout authority stays separate from the legacy task lifecycle.
CREATE TABLE native_jobs (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    board_slug TEXT NOT NULL REFERENCES boards(slug) ON DELETE RESTRICT,
    workspace TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL UNIQUE,
    cgroup TEXT NOT NULL UNIQUE,
    incarnation TEXT NOT NULL UNIQUE,
    generation INTEGER NOT NULL CHECK (generation = 1),
    builder_argv TEXT NOT NULL,
    check_argv TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('queued', 'starting', 'running', 'packaged', 'held', 'cancelled')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0, 1)),
    drained INTEGER NOT NULL DEFAULT 0 CHECK (drained IN (0, 1)),
    reason TEXT,
    created_at INTEGER NOT NULL
);

CREATE INDEX idx_native_jobs_phase ON native_jobs(phase, created_at, task_id);

CREATE TRIGGER native_jobs_no_delete BEFORE DELETE ON native_jobs
BEGIN
    SELECT RAISE(ABORT, 'native job ownership cannot be deleted');
END;

-- REPLACE may bypass DELETE triggers when recursive_triggers is off.
CREATE TRIGGER native_jobs_no_replace BEFORE INSERT ON native_jobs
WHEN EXISTS (
    SELECT 1 FROM native_jobs
    WHERE task_id = NEW.task_id OR workspace = NEW.workspace OR state = NEW.state
       OR cgroup = NEW.cgroup OR incarnation = NEW.incarnation
)
BEGIN
    SELECT RAISE(ABORT, 'native job ownership or provisioning is already bound');
END;

CREATE TRIGGER native_jobs_binding_immutable BEFORE UPDATE ON native_jobs
WHEN OLD.task_id IS NOT NEW.task_id OR OLD.board_slug IS NOT NEW.board_slug
  OR OLD.workspace IS NOT NEW.workspace OR OLD.state IS NOT NEW.state
  OR OLD.cgroup IS NOT NEW.cgroup OR OLD.incarnation IS NOT NEW.incarnation
  OR OLD.generation IS NOT NEW.generation OR OLD.builder_argv IS NOT NEW.builder_argv
  OR OLD.check_argv IS NOT NEW.check_argv OR OLD.created_at IS NOT NEW.created_at
BEGIN
    SELECT RAISE(ABORT, 'native job binding cannot be changed');
END;

CREATE TRIGGER native_jobs_protect_task_delete BEFORE DELETE ON tasks
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE task_id = OLD.id)
BEGIN
    SELECT RAISE(ABORT, 'task is owned by the native lane');
END;

CREATE TRIGGER native_jobs_protect_task_replace BEFORE INSERT ON tasks
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE task_id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'task is owned by the native lane');
END;

CREATE TRIGGER native_jobs_protect_task_update BEFORE UPDATE ON tasks
WHEN (OLD.id IS NOT NEW.id AND EXISTS (SELECT 1 FROM native_jobs WHERE task_id = NEW.id))
  OR (EXISTS (SELECT 1 FROM native_jobs WHERE task_id = OLD.id) AND (
       OLD.id IS NOT NEW.id OR OLD.board_slug IS NOT NEW.board_slug
    OR OLD.repo_alias IS NOT NEW.repo_alias OR OLD.status IS NOT NEW.status
    OR OLD.assignee IS NOT NEW.assignee OR OLD.workspace_path IS NOT NEW.workspace_path
    OR OLD.workspace_kind IS NOT NEW.workspace_kind OR OLD.branch_name IS NOT NEW.branch_name
    OR OLD.pr_url IS NOT NEW.pr_url OR OLD.tenant IS NOT NEW.tenant
    OR OLD.skills IS NOT NEW.skills OR OLD.tags IS NOT NEW.tags
    OR OLD.worker_pid IS NOT NEW.worker_pid OR OLD.started_at IS NOT NEW.started_at
    OR OLD.blocked_reason IS NOT NEW.blocked_reason OR OLD.metadata IS NOT NEW.metadata
    OR OLD.created_at IS NOT NEW.created_at
))
BEGIN
    SELECT RAISE(ABORT, 'task lifecycle is owned by the native lane');
END;

CREATE TRIGGER native_jobs_protect_board_delete BEFORE DELETE ON boards
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE board_slug = OLD.slug)
BEGIN
    SELECT RAISE(ABORT, 'board contains native jobs');
END;

CREATE TRIGGER native_jobs_protect_board_replace BEFORE INSERT ON boards
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE board_slug = NEW.slug)
BEGIN
    SELECT RAISE(ABORT, 'board contains native jobs');
END;

CREATE TRIGGER native_jobs_protect_board_rekey BEFORE UPDATE OF slug ON boards
WHEN OLD.slug IS NOT NEW.slug
 AND EXISTS (SELECT 1 FROM native_jobs WHERE board_slug IN (OLD.slug, NEW.slug))
BEGIN
    SELECT RAISE(ABORT, 'board contains native jobs');
END;

CREATE TRIGGER native_jobs_protect_link_insert BEFORE INSERT ON task_links
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE task_id IN (NEW.parent_id, NEW.child_id))
BEGIN
    SELECT RAISE(ABORT, 'native tasks cannot acquire legacy links');
END;

CREATE TRIGGER native_jobs_protect_link_update BEFORE UPDATE ON task_links
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE task_id IN (NEW.parent_id, NEW.child_id))
BEGIN
    SELECT RAISE(ABORT, 'native tasks cannot acquire legacy links');
END;

CREATE TRIGGER native_jobs_protect_observation_insert BEFORE INSERT ON task_pr_observations
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE task_id = NEW.task_id)
BEGIN
    SELECT RAISE(ABORT, 'native jobs cannot acquire legacy PR observations');
END;

CREATE TRIGGER native_jobs_protect_observation_update BEFORE UPDATE ON task_pr_observations
WHEN EXISTS (SELECT 1 FROM native_jobs WHERE task_id = NEW.task_id)
BEGIN
    SELECT RAISE(ABORT, 'native jobs cannot acquire legacy PR observations');
END;

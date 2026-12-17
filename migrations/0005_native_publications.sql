-- Keep the exact approved native handoff after legacy routing or process interruption.
CREATE TABLE native_publications (
    task_id TEXT PRIMARY KEY NOT NULL REFERENCES native_retired_jobs(task_id),
    board_slug TEXT NOT NULL,
    repo_alias TEXT NOT NULL,
    repository TEXT NOT NULL,
    target_branch TEXT NOT NULL,
    task_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL CHECK (length(base_sha) = 40 AND base_sha NOT GLOB '*[^0-9a-f]*'),
    head_sha TEXT NOT NULL CHECK (length(head_sha) = 40 AND head_sha NOT GLOB '*[^0-9a-f]*'),
    artifact_sha256 TEXT NOT NULL CHECK (length(artifact_sha256) = 64 AND artifact_sha256 NOT GLOB '*[^0-9a-f]*'),
    pr_url TEXT NOT NULL,
    CHECK (base_sha <> head_sha AND task_branch = 'task/' || task_id AND task_branch <> target_branch)
) WITHOUT ROWID;

CREATE TRIGGER native_publications_exact_insert BEFORE INSERT ON native_publications
WHEN EXISTS (SELECT 1 FROM native_publications WHERE task_id = NEW.task_id)
  OR NOT EXISTS (
    SELECT 1 FROM native_retired_jobs AS archive JOIN tasks AS task ON task.id = archive.task_id
    WHERE archive.task_id = NEW.task_id AND archive.board_slug = NEW.board_slug
      AND archive.phase = 'packaged' AND archive.broker_number = 3 AND archive.broker_phase = 'packaged'
      AND task.board_slug = NEW.board_slug AND task.repo_alias = NEW.repo_alias
      AND task.branch_name = NEW.task_branch AND task.pr_url = NEW.pr_url
      AND task.status = 'todo' AND task.assignee = 'zf-reviewer'
  )
BEGIN
    SELECT RAISE(ABORT, 'native publication requires the exact archived and routed task');
END;

CREATE TRIGGER native_publications_no_update BEFORE UPDATE ON native_publications
BEGIN
    SELECT RAISE(ABORT, 'native publication receipt is immutable');
END;

CREATE TRIGGER native_publications_no_delete BEFORE DELETE ON native_publications
BEGIN
    SELECT RAISE(ABORT, 'native publication receipt is immutable');
END;

-- Keep display-only PR observations separate from task audit history.
CREATE TABLE IF NOT EXISTS task_pr_observations (
    task_id TEXT PRIMARY KEY NOT NULL,
    revision INTEGER NOT NULL,
    audit_watermark INTEGER NOT NULL,
    details TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

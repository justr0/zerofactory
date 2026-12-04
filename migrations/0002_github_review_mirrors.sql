-- Record only new mirrors; historical task comments do not store upstream IDs.
CREATE TABLE IF NOT EXISTS github_review_mirrors (
    task_id TEXT NOT NULL,
    github_item_id TEXT NOT NULL,
    PRIMARY KEY (task_id, github_item_id),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
) WITHOUT ROWID;

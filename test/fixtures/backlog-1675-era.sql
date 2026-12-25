-- Apply after backlog-main-era.sql for init_db at 60aefda11bffad57d238eb512e91bc3881603f59.
CREATE TABLE tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, expected_output TEXT NOT NULL,
                working_directory TEXT NOT NULL, owner TEXT NOT NULL, assignee TEXT,
                state TEXT NOT NULL, worker_status TEXT, depends_on TEXT NOT NULL,
                done_check TEXT, check_hash TEXT, approved_by TEXT, check_result TEXT,
                check_event_id TEXT, evidence TEXT NOT NULL, correlation TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1, tenant_id TEXT, owner_id TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
CREATE TABLE task_events (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL,
                actor TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL
            );
CREATE INDEX idx_task_events_task ON task_events(task_id, created_at);
CREATE TABLE task_acceptances (
                task_id TEXT NOT NULL, who TEXT NOT NULL, channel TEXT NOT NULL,
                trust TEXT NOT NULL, created_at TEXT NOT NULL,
                PRIMARY KEY (task_id, who)
            );

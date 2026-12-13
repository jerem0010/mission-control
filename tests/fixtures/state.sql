-- Synthetic test schema. Identifiers and paths are invented.
CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE project_roots (id TEXT PRIMARY KEY, project_id TEXT, root_path TEXT);
CREATE TABLE threads (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    specialization TEXT,
    created_at TEXT
);
CREATE TABLE thread_spawn_edges (
    id TEXT PRIMARY KEY,
    parent_thread_id TEXT,
    child_thread_id TEXT,
    status TEXT
);

INSERT INTO projects VALUES ('project-demo', 'Synthetic project');
INSERT INTO project_roots VALUES ('root-demo', 'project-demo', '/synthetic/fixture-project');
INSERT INTO threads VALUES
    ('thread-root', 'project-demo', NULL, '2025-01-01T10:00:00Z'),
    ('thread-worker', 'project-demo', 'synthetic-analysis', NULL),
    ('thread-helper', 'project-demo', 'synthetic-review', NULL),
    ('thread-leaf', 'project-demo', NULL, NULL);
INSERT INTO thread_spawn_edges VALUES
    ('edge-worker', 'thread-root', 'thread-worker', 'open'),
    ('edge-helper', 'thread-worker', 'thread-helper', 'closed'),
    ('edge-leaf', 'thread-helper', 'thread-leaf', NULL);

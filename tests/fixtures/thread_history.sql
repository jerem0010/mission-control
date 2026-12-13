-- Synthetic test schema. Text from real commands and conversations is absent.
CREATE TABLE thread_turns (
    thread_id TEXT,
    id TEXT,
    status TEXT,
    started_at TEXT,
    ended_at TEXT,
    duration_ms INTEGER,
    PRIMARY KEY (thread_id, id)
);
CREATE TABLE thread_items (
    thread_id TEXT,
    turn_id TEXT,
    id TEXT,
    item_type TEXT,
    occurred_at TEXT,
    PRIMARY KEY (thread_id, id)
);

INSERT INTO thread_turns VALUES
    ('thread-worker', 'turn-a', 'completed', '2025-01-01T10:01:00Z', '2025-01-01T10:01:08Z', 8000),
    ('thread-worker', 'turn-b', 'completed', '2025-01-01T10:02:00Z', '2025-01-01T10:02:05Z', 5000),
    ('thread-helper', 'turn-a', NULL, NULL, NULL, NULL);
INSERT INTO thread_items VALUES
    ('thread-worker', 'turn-a', 'item-1', 'subAgentActivity', '2025-01-01T10:01:01Z'),
    ('thread-worker', 'turn-a', 'item-2', 'collabAgentToolCall', '2025-01-01T10:01:02Z'),
    ('thread-worker', 'turn-a', 'item-3', 'commandExecution', '2025-01-01T10:01:03Z'),
    ('thread-worker', 'turn-b', 'item-4', 'agentMessage', '2025-01-01T10:02:02Z');

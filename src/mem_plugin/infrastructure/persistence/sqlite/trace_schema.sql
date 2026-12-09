CREATE TABLE memory_traces (
    trace_id MEM_UUID_TEXT NOT NULL PRIMARY KEY, user_id TEXT NOT NULL, namespace TEXT NOT NULL,
    agent_id TEXT NOT NULL, correlation_id MEM_UUID_TEXT NOT NULL,
    operation TEXT NOT NULL, process_name TEXT NOT NULL DEFAULT 'engine',
    status TEXT NOT NULL CHECK (status IN ('running','success','failed')),
    started_at MEM_TIMESTAMP_TEXT NOT NULL, ended_at MEM_TIMESTAMP_TEXT
);

CREATE TABLE memory_trace_spans (
    span_id MEM_UUID_TEXT NOT NULL PRIMARY KEY, trace_id MEM_UUID_TEXT NOT NULL REFERENCES memory_traces(trace_id),
    parent_span_id MEM_UUID_TEXT, operation TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running','success','failed')),
    started_at MEM_TIMESTAMP_TEXT NOT NULL, ended_at MEM_TIMESTAMP_TEXT,
    duration_ms REAL, error_type TEXT,
    attributes MEM_JSON_TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX memory_spans_trace ON memory_trace_spans(trace_id,parent_span_id);

CREATE INDEX memory_traces_access ON memory_traces(user_id,namespace,started_at);

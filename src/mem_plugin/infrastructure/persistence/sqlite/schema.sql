CREATE TABLE memory_nodes (
    id MEM_UUID_TEXT NOT NULL PRIMARY KEY,
    user_id TEXT NOT NULL CHECK (trim(user_id) <> ''),
    namespace TEXT NOT NULL CHECK (trim(namespace) <> ''),
    agent_id TEXT NOT NULL CHECK (trim(agent_id) <> ''),
    scope TEXT NOT NULL CHECK (scope IN ('user_global','domain_shared','agent_private')),
    node_kind TEXT NOT NULL CHECK (node_kind IN ('atomic','derived')),
    level INTEGER NOT NULL CHECK (level BETWEEN 0 AND 3),
    memory_type TEXT NOT NULL CHECK (trim(memory_type) <> ''),
    domain TEXT NOT NULL CHECK (trim(domain) <> ''),
    content TEXT NOT NULL CHECK (trim(content) <> ''),
    context TEXT NOT NULL DEFAULT '',
    attributes MEM_JSON_TEXT NOT NULL DEFAULT '{}',
    domain_payload MEM_JSON_TEXT NOT NULL DEFAULT '{}',
    confidence REAL CHECK (confidence BETWEEN 0 AND 1),
    importance REAL CHECK (importance BETWEEN 0 AND 1),
    created_at MEM_TIMESTAMP_TEXT NOT NULL,
    updated_at MEM_TIMESTAMP_TEXT NOT NULL,
    occurred_at MEM_TIMESTAMP_TEXT,
    valid_from MEM_TIMESTAMP_TEXT,
    valid_until MEM_TIMESTAMP_TEXT,
    last_confirmed_at MEM_TIMESTAMP_TEXT,
    expires_at MEM_TIMESTAMP_TEXT,
    lifecycle_status TEXT NOT NULL DEFAULT 'active'
        CHECK (lifecycle_status IN ('active','stale','archived','deleted')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    source_ref MEM_JSON_TEXT NOT NULL DEFAULT '{}',
    embedding_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (embedding_status IN ('pending','ready','failed')),
    idempotency_key TEXT,
    request_hash TEXT,
    context_revision INTEGER NOT NULL DEFAULT 0 CHECK (context_revision>=0),
    is_dirty MEM_BOOL INTEGER NOT NULL DEFAULT false,
    dirty_revision INTEGER NOT NULL DEFAULT 0 CHECK (dirty_revision>=0),
    consolidation_key TEXT,
    consolidation_hash TEXT,
    archived_status TEXT CHECK (archived_status IN ('active','stale')),
    needs_review MEM_BOOL INTEGER NOT NULL DEFAULT false,
    last_decay_at MEM_TIMESTAMP_TEXT,
    restored_at MEM_TIMESTAMP_TEXT,
    lifecycle_revision INTEGER NOT NULL DEFAULT 0 CHECK (lifecycle_revision>=0),
    UNIQUE (user_id, namespace, id),
    CONSTRAINT memory_request_unique UNIQUE (user_id, namespace, agent_id, idempotency_key),
    CHECK ((level = 0 AND node_kind = 'atomic') OR (level > 0 AND node_kind = 'derived')),
    CHECK (valid_until IS NULL OR valid_from IS NULL OR valid_until >= valid_from)
);

CREATE INDEX memory_nodes_access ON memory_nodes(user_id,namespace,scope,agent_id);

CREATE TRIGGER memory_identity_immutable BEFORE UPDATE ON memory_nodes
WHEN NEW.id IS NOT OLD.id OR NEW.user_id IS NOT OLD.user_id
    OR NEW.namespace IS NOT OLD.namespace OR NEW.agent_id IS NOT OLD.agent_id
    OR NEW.scope IS NOT OLD.scope OR NEW.domain IS NOT OLD.domain
    OR NEW.level IS NOT OLD.level OR NEW.node_kind IS NOT OLD.node_kind
    OR (OLD.level=0 AND (NEW.content IS NOT OLD.content OR NEW.source_ref IS NOT OLD.source_ref
        OR NEW.domain_payload IS NOT OLD.domain_payload OR NEW.occurred_at IS NOT OLD.occurred_at
        OR NEW.version IS NOT OLD.version))
BEGIN
    SELECT RAISE(ABORT, 'memory identity and original facts are immutable');
END;

CREATE TABLE memory_audit_events (
    id MEM_UUID_TEXT NOT NULL PRIMARY KEY, user_id TEXT NOT NULL, namespace TEXT NOT NULL,
    memory_id MEM_UUID_TEXT NOT NULL, actor TEXT NOT NULL, actor_type TEXT NOT NULL DEFAULT 'agent',
    action TEXT NOT NULL, old_version INTEGER, new_version INTEGER,
    reason TEXT NOT NULL, trace_id MEM_UUID_TEXT NOT NULL,
    occurred_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now())
);

CREATE INDEX memory_audit_access ON memory_audit_events(user_id,namespace,memory_id);

CREATE TABLE outbox_events (
    id MEM_UUID_TEXT NOT NULL PRIMARY KEY, user_id TEXT NOT NULL, namespace TEXT NOT NULL,
    node_id MEM_UUID_TEXT NOT NULL, node_version INTEGER NOT NULL,
    event_type TEXT NOT NULL, payload MEM_JSON_TEXT NOT NULL,
    trace_id MEM_UUID_TEXT NOT NULL, parent_span_id MEM_UUID_TEXT NOT NULL, correlation_id MEM_UUID_TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','running','completed','failed')),
    created_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
    available_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
    locked_until MEM_TIMESTAMP_TEXT, locked_by TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error TEXT, completed_at MEM_TIMESTAMP_TEXT,
    agent_id TEXT NOT NULL,
    authorized_domains MEM_JSON_TEXT NOT NULL DEFAULT '[]',
    lease_token MEM_UUID_TEXT,
    applied_at MEM_TIMESTAMP_TEXT,
    generation INTEGER NOT NULL DEFAULT 0 CHECK (generation>=0),
    FOREIGN KEY (user_id,namespace,node_id) REFERENCES memory_nodes(user_id,namespace,id),
    UNIQUE (user_id,namespace,node_id,node_version,event_type,generation)
);

CREATE INDEX outbox_pending ON outbox_events(status,available_at);

CREATE TABLE memory_hierarchy_edges (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL,
    child_id MEM_UUID_TEXT NOT NULL, parent_id MEM_UUID_TEXT NOT NULL,
    relation_type TEXT NOT NULL DEFAULT 'member_of'
        CHECK (relation_type IN ('member_of','contributes_to')),
    created_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
    PRIMARY KEY (user_id,namespace,child_id,parent_id,relation_type),
    FOREIGN KEY (user_id,namespace,child_id) REFERENCES memory_nodes(user_id,namespace,id),
    FOREIGN KEY (user_id,namespace,parent_id) REFERENCES memory_nodes(user_id,namespace,id)
);

CREATE TRIGGER hierarchy_validate BEFORE INSERT ON memory_hierarchy_edges
WHEN NOT EXISTS (
    SELECT 1 FROM memory_nodes child JOIN memory_nodes parent
        ON parent.user_id=child.user_id AND parent.namespace=child.namespace
    WHERE child.user_id=NEW.user_id AND child.namespace=NEW.namespace
        AND child.id=NEW.child_id AND parent.id=NEW.parent_id
        AND parent.level=child.level+1
        AND (child.scope<>'agent_private' OR
            (parent.scope='agent_private' AND parent.agent_id=child.agent_id))
        AND (child.scope<>'domain_shared' OR
            (parent.scope<>'user_global' AND
                (parent.scope<>'domain_shared' OR parent.domain=child.domain)))
)
BEGIN
    SELECT RAISE(ABORT, 'hierarchy requires adjacent levels and compatible access scopes');
END;

CREATE TABLE memory_semantic_edges (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL,
    source_id MEM_UUID_TEXT NOT NULL, target_id MEM_UUID_TEXT NOT NULL,
    relation_type TEXT NOT NULL CHECK (relation_type IN
        ('semantic','same_entity','temporal','causal','contradicts','supersedes','related_event')),
    created_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
    confidence REAL CHECK (confidence BETWEEN 0 AND 1),
    context_note TEXT NOT NULL DEFAULT '' CHECK (length(context_note)<=300),
    created_by_event MEM_UUID_TEXT,
    CHECK (created_by_event IS NULL OR (source_id<>target_id
        AND relation_type<>'supersedes' AND confidence IS NOT NULL AND context_note<>'')),
    PRIMARY KEY (user_id,namespace,source_id,target_id,relation_type),
    FOREIGN KEY (user_id,namespace,source_id) REFERENCES memory_nodes(user_id,namespace,id),
    FOREIGN KEY (user_id,namespace,target_id) REFERENCES memory_nodes(user_id,namespace,id)
);

CREATE TABLE memory_versions (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL, node_id MEM_UUID_TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version>0), content TEXT NOT NULL,
    reason TEXT NOT NULL, created_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
    confidence REAL CHECK (confidence BETWEEN 0 AND 1),
    conflict_resolution TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_id,namespace,node_id,version),
    FOREIGN KEY (user_id,namespace,node_id) REFERENCES memory_nodes(user_id,namespace,id)
);

CREATE TABLE memory_version_sources (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL, node_id MEM_UUID_TEXT NOT NULL,
    version INTEGER NOT NULL, source_id MEM_UUID_TEXT NOT NULL, source_version INTEGER NOT NULL,
    PRIMARY KEY (user_id,namespace,node_id,version,source_id),
    FOREIGN KEY (user_id,namespace,node_id,version)
        REFERENCES memory_versions(user_id,namespace,node_id,version),
    FOREIGN KEY (user_id,namespace,source_id) REFERENCES memory_nodes(user_id,namespace,id)
);

CREATE TABLE memory_embeddings (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL, node_id MEM_UUID_TEXT NOT NULL PRIMARY KEY,
    node_version INTEGER NOT NULL CHECK (node_version>0),
    embedding_model TEXT NOT NULL CHECK (embedding_model='qwen3.7-text-embedding-flash'),
    embedding_dimension INTEGER NOT NULL CHECK (embedding_dimension=1024),
    content_hash TEXT NOT NULL, embedding TEXT NOT NULL,
    updated_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
    FOREIGN KEY (user_id,namespace,node_id) REFERENCES memory_nodes(user_id,namespace,id)
);

CREATE INDEX memory_embeddings_access ON memory_embeddings(user_id,namespace);

CREATE INDEX memory_semantic_target ON memory_semantic_edges(user_id,namespace,target_id);

CREATE INDEX memory_dirty_scan ON memory_nodes(user_id,namespace,level,is_dirty);

CREATE TABLE memory_forget_tombstones (
        user_id text NOT NULL,namespace text NOT NULL,memory_id MEM_UUID_TEXT NOT NULL,
        forgotten_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
        PRIMARY KEY(user_id,namespace,memory_id));

CREATE INDEX memory_hierarchy_parent ON memory_hierarchy_edges(user_id,namespace,parent_id);

CREATE TABLE memory_archive_manifests (
        user_id text NOT NULL,namespace text NOT NULL,node_id MEM_UUID_TEXT NOT NULL,
        storage_key text NOT NULL UNIQUE CHECK(length(storage_key)=32 AND storage_key NOT GLOB '*[^0-9a-f]*'),
        operation_id MEM_UUID_TEXT NOT NULL,checksum text NOT NULL,
        record_count integer NOT NULL CHECK(record_count>0),
        byte_count integer NOT NULL CHECK(byte_count>0),node_version integer NOT NULL,
        source_status text NOT NULL CHECK(source_status IN ('active','stale')),
        status text NOT NULL CHECK(status IN ('writing','complete','invalidated')),
        source_ids MEM_UUID_LIST_TEXT NOT NULL DEFAULT '[]',
        updated_at MEM_TIMESTAMP_TEXT NOT NULL DEFAULT (now()),
        PRIMARY KEY(user_id,namespace,node_id),
        FOREIGN KEY(user_id,namespace,node_id) REFERENCES memory_nodes(user_id,namespace,id));

CREATE INDEX memory_lifecycle_scan ON memory_nodes(user_id,namespace,lifecycle_status,valid_until,expires_at);

CREATE TABLE mcp_credentials (
    label text NOT NULL PRIMARY KEY,
    namespace text NOT NULL UNIQUE,
    token_digest BLOB NOT NULL UNIQUE CHECK (length(token_digest) = 32),
    expires_at MEM_TIMESTAMP_TEXT NOT NULL,
    revoked_at MEM_TIMESTAMP_TEXT
);

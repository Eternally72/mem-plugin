CREATE TABLE IF NOT EXISTS memory_session_cards (
    node_id MEM_UUID_TEXT PRIMARY KEY NOT NULL REFERENCES memory_nodes(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version > 0),
    session_id TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('note','user','declared')),
    signal TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS memory_cards_session ON memory_session_cards(session_id,node_id);
CREATE INDEX IF NOT EXISTS memory_cards_signals ON memory_session_cards(node_id) WHERE signal<>'';

CREATE TABLE IF NOT EXISTS memory_card_entities (
    node_id MEM_UUID_TEXT NOT NULL REFERENCES memory_session_cards(node_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('project','person','place','organization','work')),
    name TEXT NOT NULL,
    PRIMARY KEY (node_id,kind,name)
);
CREATE INDEX IF NOT EXISTS memory_card_names ON memory_card_entities(name,kind,node_id);

CREATE TABLE IF NOT EXISTS memory_profile_reviews (
    user_id TEXT NOT NULL, namespace TEXT NOT NULL, agent_id TEXT NOT NULL,
    claim TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('confirmed','rejected')),
    evidence TEXT NOT NULL,
    PRIMARY KEY (user_id,namespace,agent_id,claim)
);
